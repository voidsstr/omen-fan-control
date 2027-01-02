"""What this machine does for others: local AI work and its own services.

Services are the units installed by hand (real files in /etc/systemd/system and
~/.config/systemd/user), not the distribution's. Everything is read from files
(unit files, cgroups, /proc), so it works the same as root under sudo and as
the user, with no session bus. Two kinds get live detail:

  - llama.cpp's llama-server: busy slots from GET /slots, finished requests and
    speed from its journal;
  - image generation with stable-diffusion.cpp: the prompt being drawn from the
    running sd-cli, finished images from the service's journal.

All of it happens on a background thread; drawing only reads the last snapshot.
"""

import glob
import json
import os
import pwd
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request

from .theme import C_ACTIVE, C_ALERT, C_DIM, C_TITLE, C_WARN
from .widgets import format_bytes

CGROUP = "/sys/fs/cgroup"
PROC = "/proc"
SYSTEM_UNITS = "/etc/systemd/system"
SKIP_PREFIX = ("snap.", "cloud-init", "dbus-")
RATE_WINDOW = 3600

_TOTAL = re.compile(r"print_timing:.*\btotal time =")
_EVAL = re.compile(r"print_timing:.*\| +eval time = +([\d.]+) ms / +(\d+) tokens")
_IMAGE = re.compile(r"stages: .*execution completed in ([\d.]+) (ms|s)\b")


def _read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def desktop_user():
    """(uid, home) of the person at the machine, also when run through sudo."""
    uid = os.getuid()
    if uid == 0 and os.environ.get("SUDO_UID", "").isdigit():
        uid = int(os.environ["SUDO_UID"])
    try:
        return uid, pwd.getpwuid(uid).pw_dir
    except KeyError:
        return uid, os.path.expanduser("~")


class Duty:
    """One service of this machine and, for AI services, its work."""

    def __init__(self, unit, description="", user=False):
        self.unit = unit
        self.description = description
        self.user = user
        self.enabled = False
        self.pids = []
        self.since = None       # unix time the main process started
        self.memory = None
        self.ports = []
        self.cmd = []
        self.kind = ""          # "text" | "image" | ""
        self.model = ""
        self.ready = None       # None: not known
        self.busy = self.slots = 0
        self.callers = []
        self.job = ""           # what is being worked on right now
        self.job_secs = None
        self.stats = None       # JournalStats

    @property
    def name(self):
        return self.unit[:-len(".service")]

    @property
    def running(self):
        return bool(self.pids)


def list_units(home, system_dir=SYSTEM_UNITS):
    """Hand-installed service units: [Duty]."""
    out = []
    for folder, user in ((system_dir, False), (os.path.join(home, ".config/systemd/user"), True)):
        for path in sorted(glob.glob(os.path.join(folder, "*.service"))):
            unit = os.path.basename(path)
            if os.path.islink(path) or "@" in unit or unit.startswith(SKIP_PREFIX):
                continue
            m = re.search(r"^Description=(.*)$", _read(path), re.M)
            d = Duty(unit, m.group(1).strip() if m else "", user)
            d.enabled = bool(glob.glob(os.path.join(folder, "*.wants", unit)))
            out.append(d)
    return out


def _unit_cgroup(d, uid):
    if not d.user:
        return f"{CGROUP}/system.slice/{d.unit}"
    return f"{CGROUP}/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{d.unit}"


def _start_time(pid):
    """Unix time the process started, or None."""
    stat = _read(f"{PROC}/{pid}/stat")
    m = re.search(r"^btime (\d+)", _read(f"{PROC}/stat"), re.M)
    try:
        ticks = int(stat.rsplit(")", 1)[1].split()[19])
        return int(m.group(1)) + ticks / os.sysconf("SC_CLK_TCK")
    except (IndexError, ValueError, AttributeError):
        return None


def _cmdline(pid):
    return [a for a in _read(f"{PROC}/{pid}/cmdline").split("\0") if a]


def _tcp():
    """(listening {inode: (ip, port)}, established [(local port, remote ip)])."""
    listening, established = {}, []
    for fam in ("tcp", "tcp6"):
        for line in _read(f"{PROC}/net/{fam}").splitlines()[1:]:
            f = line.split()
            if len(f) < 10:
                continue
            ip, port = f[1].rsplit(":", 1)
            if f[3] == "0A":
                listening[f[9]] = (_ip(ip), int(port, 16))
            elif f[3] == "01":
                established.append((int(port, 16), _ip(f[2].rsplit(":", 1)[0])))
    return listening, established


def _ip(hexa):
    if len(hexa) == 32:
        if not hexa.startswith("0000000000000000FFFF0000"):
            return "::" if set(hexa) == {"0"} else "ipv6"
        hexa = hexa[24:]
    return ".".join(str(b) for b in reversed(bytes.fromhex(hexa)))


def _listening_of(pids, listening):
    """Sorted (ip, port) the processes listen on."""
    found = set()
    for pid in pids:
        try:
            fds = os.listdir(f"{PROC}/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(f"{PROC}/{pid}/fd/{fd}")
            except OSError:
                continue
            if link.startswith("socket:[") and link[8:-1] in listening:
                found.add(listening[link[8:-1]])
    return sorted(found, key=lambda a: a[1])


def _arg(cmd, *names):
    for i, a in enumerate(cmd[:-1]):
        if a in names:
            return cmd[i + 1]
    return ""


def _get(addr, path):
    """(HTTP status or 0, parsed JSON or None) from one of this machine's services."""
    ip, port = addr
    host = "127.0.0.1" if ip in ("0.0.0.0", "::", "ipv6") else ip
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{port}{path}", timeout=2.5) as r:
            return r.status, json.loads(r.read(4_000_000))
    except urllib.error.HTTPError as e:
        return e.code, None
    except (OSError, ValueError):
        return 0, None


class JournalStats:
    """Finished jobs of one AI service since midnight, read from its journal."""

    def __init__(self, unit, user):
        self.field = ("_SYSTEMD_USER_UNIT=" if user else "_SYSTEMD_UNIT=") + unit
        self.cursor = ""
        self.day = None
        self._reset()

    def _reset(self):
        self.today = 0
        self.tokens = 0
        self.recent = []        # finish times within RATE_WINDOW
        self.last_done = None
        self.speed = None       # text: tokens/s of the last reply; image: seconds of the last image

    def feed(self, when, text):
        m = _EVAL.search(text)
        if m:
            ms, n = float(m.group(1)), int(m.group(2))
            self.tokens += n
            if ms > 0 and n >= 8:       # a few tokens say nothing about speed
                self.speed = n * 1000 / ms
            return
        m = _IMAGE.search(text)
        if m:
            self.speed = float(m.group(1)) / (1000 if m.group(2) == "ms" else 1)
        elif not _TOTAL.search(text):
            return
        self.today += 1
        self.last_done = when
        self.recent.append(when)

    def per_hour(self, now=None):
        now = now or time.time()
        return sum(1 for t in self.recent if now - t < RATE_WINDOW)

    def update(self):
        day = time.strftime("%Y-%m-%d")
        if day != self.day:
            self.day, self.cursor = day, ""
            self._reset()
        cmd = ["journalctl", "-q", "--no-pager", "-o", "short-unix", "--show-cursor", self.field]
        cmd.append("--after-cursor=" + self.cursor if self.cursor else "--since=today")
        try:
            out = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=30).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.TimeoutExpired):
            return
        for line in out.splitlines():
            if line.startswith("-- cursor: "):
                self.cursor = line[11:].strip()
                continue
            stamp, _, text = line.partition(" ")
            try:
                self.feed(float(stamp), text)
            except ValueError:
                continue
        cut = time.time() - RATE_WINDOW
        self.recent = [t for t in self.recent if t > cut]


class DutyMonitor:
    """Refreshes the duties on a background thread."""

    def __init__(self, interval=2.0):
        self.interval = interval
        self._lock = threading.Lock()
        self._duties = []
        self._stats = {}
        self._stop = threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._stop.set()

    @property
    def active(self):
        return bool(self.snapshot())

    def snapshot(self):
        with self._lock:
            return list(self._duties)

    def _loop(self):
        while not self._stop.is_set():
            try:
                duties = self.poll()
            except Exception:  # a monitor must not die on one odd service
                duties = None
            if duties is not None:
                with self._lock:
                    self._duties = duties
            self._stop.wait(self.interval)

    def poll(self):
        uid, home = desktop_user()
        listening, established = _tcp()
        duties = []
        for d in list_units(home):
            base = _unit_cgroup(d, uid)
            for procs in glob.glob(base + "/cgroup.procs") + glob.glob(base + "/**/cgroup.procs", recursive=True):
                d.pids += [int(p) for p in _read(procs).split() if int(p) not in d.pids]
            if not d.running and not d.enabled:
                continue            # switched off on purpose
            if d.running:
                mem = _read(base + "/memory.current").strip()
                d.memory = int(mem) if mem.isdigit() else None
                d.cmd = _cmdline(d.pids[0])
                d.since = _start_time(d.pids[0])
                d.ports = _listening_of(d.pids, listening)
                ports = {p for _, p in d.ports}
                d.callers = sorted({ip for p, ip in established if p in ports})
                self._identify(d)
            duties.append(d)
        return duties

    def _identify(self, d):
        exe = os.path.basename(d.cmd[0]) if d.cmd else ""
        if exe == "llama-server":
            d.kind = "text"
            d.model = _arg(d.cmd, "--alias", "-a") or os.path.basename(_arg(d.cmd, "-m", "--model"))
            d.ready = False
            if d.ports:
                code, slots = _get(d.ports[0], "/slots")
                d.ready = isinstance(slots, list)
                if d.ready:
                    d.slots = len(slots)
                    d.busy = sum(1 for s in slots if s.get("is_processing"))
        elif "image-gen" in d.unit or any("sdcpp" in a for a in d.cmd):
            d.kind = "image"
            d.slots = 1
            if d.ports:
                code, health = _get(d.ports[0], "/healthz")
                d.ready = code == 200
                d.model = str((health or {}).get("model") or "").rsplit("/", 1)[-1]
            for pid in d.pids:
                cmd = _cmdline(pid)
                if cmd and os.path.basename(cmd[0]) == "sd-cli":
                    d.busy = 1
                    d.job = " ".join(_arg(cmd, "-p", "--prompt").split())
                    started = _start_time(pid)
                    d.job_secs = max(0, time.time() - started) if started else None
        if d.kind:
            d.stats = self._stats.setdefault((d.user, d.unit), JournalStats(d.unit, d.user))
            d.stats.update()


# ── Rows for the screen: lists of (text, colour, flags) ──────────

def _ago(seconds):
    seconds = max(0, int(seconds))
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def state(d):
    """(glyph, word, colour)."""
    if not d.running:
        return "\u2715", "down", C_ALERT
    if d.kind and d.ready is False:
        return "\u25b2", "loading", C_WARN
    if d.busy:
        return "\u25d0", "working", C_ACTIVE
    return "\u25cf", "idle" if d.kind else "running", C_ACTIVE


def _now(d):
    """What an AI service is doing, in a few words."""
    if d.kind == "text":
        return f"{d.busy}/{d.slots} requests" if d.busy else ""
    if d.busy:
        return "drawing" + (f" {int(d.job_secs)}s" if d.job_secs is not None else "")
    return ""


def _done(d):
    s = d.stats
    if not s or not s.today:
        return "none finished today"
    what = "replies" if d.kind == "text" else "images"
    return f"{s.today:,} {what} today"


def _speed(d):
    if not d.stats or not d.stats.speed:
        return ""
    return f"{d.stats.speed:.0f} tok/s" if d.kind == "text" else f"{d.stats.speed:.0f}s an image"


LABEL = {"text": "AI text", "image": "AI images"}


def summary(duties):
    """Compact rows for the dashboard, AI work first."""
    rows = []
    for d in sorted(duties, key=lambda d: not d.kind):
        glyph, word, col = state(d)
        head = [(glyph + " ", col, ""), (f"{LABEL.get(d.kind, d.name)} ", C_TITLE, "b")]
        if not d.kind or not d.running:
            rows.append(head + [(word, col if word == "down" else C_DIM, "")])
            continue
        rows.append(head + [(_now(d) or word, col if d.busy or d.ready is False else C_DIM, ""),
                            (" \u00b7 " + _done(d), C_DIM, "")])
        if d.job:
            rows.append([("  " + d.job, C_DIM, "")])
    return rows


def panels(duties, now=None):
    """[(title, rows)] for the full page."""
    now = now or time.time()
    out, other = [], []
    for d in duties:
        glyph, word, col = state(d)
        up = f"up {_ago(now - d.since)}" if d.since else ""
        mem = f"{format_bytes(d.memory)} RAM" if d.memory else ""
        where = ", ".join(f":{p}" for _, p in d.ports)
        facts = " \u00b7 ".join(x for x in (where, up, mem) if x)
        if not d.kind:
            other.append([(glyph + " ", col, ""), (d.name + " ", C_TITLE, "b"), (word, col, ""),
                          (" \u00b7 " + facts if facts else "", C_DIM, "")])
            if d.description:
                other.append([("  " + d.description, C_DIM, "")])
            continue
        rows = [[(glyph + " ", col, ""), (word, col, "b"), (" " + _now(d), C_TITLE, "")]]
        if d.job:
            rows.append([("Drawing   ", C_DIM, ""), (d.job, C_TITLE, "")])
        if d.busy and d.callers:
            rows.append([("For       ", C_DIM, ""), (", ".join(d.callers), C_TITLE, "")])
        s = d.stats
        done = _done(d)
        if s and s.last_done:
            done += f" \u00b7 {s.per_hour(now)} in the last hour \u00b7 last {_ago(now - s.last_done)} ago"
        rows.append([("Finished  ", C_DIM, ""), (done, C_TITLE, "")])
        speed = _speed(d)
        if speed:
            if d.kind == "text" and s.tokens:
                speed += f" \u00b7 {s.tokens:,} tokens written today"
            rows.append([("Speed     ", C_DIM, ""), (speed, C_TITLE, "")])
        if d.model:
            rows.append([("Model     ", C_DIM, ""), (d.model, C_TITLE, "")])
        rows.append([("Service   ", C_DIM, ""), (f"{d.name} " + facts, C_DIM, "")])
        out.append((LABEL[d.kind], rows))
    if other:
        out.append(("Other Duties", other))
    return out
