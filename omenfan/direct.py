"""Saved per-fan settings for motherboard headers (gigabyte.py) and NVIDIA GPUs.

The settings file is the single source of truth: the TUI and `omenfan fans`
write it, and whichever of the TUI or the `omenfan hold` boot service is running
makes the hardware match. Fans therefore keep their setting after omenfan quits.

A setting is a speed in percent or "auto". A fan with no setting is never touched.
`hold` stays running because settings do not stick by themselves: the BIOS takes
its fans back after suspend, and an NVIDIA card forgets its fan speed once
nothing has it open.
"""

import argparse
import fcntl
import json
import os
import signal
import sys
import threading
from dataclasses import dataclass

from . import gigabyte
from .gpufan import GpuFanError, Nvml

SETTINGS_PATH = "/etc/omenfan.json"
MIN_PCT = gigabyte.MIN_PCT
MAX_TRIES = 5       # then leave a misbehaving board fan to the BIOS


@dataclass
class DirectFan:
    key: str
    label: str
    is_gpu: bool
    rpm: int = -1       # -1: not reported
    pct: int = 0
    temp: int = 0
    auto: bool = True
    setting: object = None
    error: str = ""

    @property
    def mode(self):
        value = self.setting
        if value is None:
            value = "auto" if self.auto else self.pct
        return "auto" if value == "auto" else "MAX" if value == 100 else f"{value}%"


def valid(value):
    return value == "auto" or (type(value) is int and MIN_PCT <= value <= 100)


def load_settings(path=SETTINGS_PATH):
    try:
        with open(path) as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if valid(v)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as e:
        raise gigabyte.BoardFanError(f"cannot read {path}: {e}") from e


def save_settings(changes, path=SETTINGS_PATH):
    data = load_settings(path)
    data.update(changes)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class DirectFans:
    def __init__(self, path=SETTINGS_PATH, dmi="/sys/class/dmi/id", nvml=Nvml,
                 port=gigabyte.DevPort, new_board=gigabyte.BoardFans, root=None):
        self.path, self._nvml_cls, self._port, self._new_board = path, nvml, port, new_board
        self.root = os.geteuid() == 0 if root is None else root
        try:
            self.board = gigabyte.find_board(dmi)
            if os.path.isdir("/sys/module/it87"):
                self.board = None       # the kernel driver owns the chip
        except gigabyte.BoardFanError:
            self.board = None
        self.fans, self.error = [], ""
        self._nvml, self._gpus, self._gpu_rows = None, [], []
        self._failed = {}               # board key -> (setting, tries, message)
        self._wake, self._stop, self._thread = threading.Event(), False, None

    # --- one pass: read everything, correct what differs ---------------------
    def refresh(self, apply=True):
        apply = apply and self.root
        try:
            settings = load_settings(self.path)
            self.error = ""
        except gigabyte.BoardFanError as e:
            settings, apply, self.error = {}, False, str(e)
        # GPUs first: they answer at once, a board fan takes seconds to verify
        gpus = self._refresh_gpus(settings, apply)
        if not self.fans:
            self.fans = gpus
        self.fans = self._refresh_board(settings, apply) + gpus
        return self.fans

    def _refresh_gpus(self, settings, apply):
        try:
            if self._nvml is None:
                self._nvml = self._nvml_cls()
                self._gpus = self._nvml.gpus()
            rows = []
            for g in self._gpus:
                fan = DirectFan("gpu:" + g.uuid, g.name, True)
                fan.setting = want = settings.get(fan.key)
                s = g.status()
                if apply:
                    try:
                        if want == "auto" and any(s["manual"]):
                            g.set_auto()
                        elif type(want) is int and (
                                not all(s["manual"])
                                or any(t != g.clamp(want) for t in s["targets"])):
                            g.set_manual(want)
                        s = g.status()
                    except GpuFanError as e:
                        fan.error = str(e)
                fan.pct, fan.temp, fan.auto = s["pct"], s["temp"], not any(s["manual"])
                rows.append(fan)
            self._gpu_rows = rows
        except GpuFanError as e:        # driver not up yet, or a card was lost
            if self._nvml is not None:
                self._nvml.close()
            self._nvml, self._gpus = None, []
            for fan in self._gpu_rows:
                fan.error = str(e)
            if any(k.startswith("gpu:") for k in settings) and not self._gpu_rows:
                self.error = str(e)
        return self._gpu_rows

    def _refresh_board(self, settings, apply):
        if not self.board:
            return []
        rows = [DirectFan(key, label, False, setting=settings.get(key))
                for key, (_, label) in self.board["fans"].items()]
        try:
            if not self.root:
                raise gigabyte.BoardFanError("needs root")
            with open(gigabyte.LOCK_PATH, "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                io = self._port()
                try:
                    chip = self._new_board(io, self.board)
                    chip.check_chip()
                    for fan in rows:
                        self._one_board_fan(chip, fan, apply)
                finally:
                    io.close()
        except (gigabyte.BoardFanError, OSError) as e:
            for fan in rows:
                fan.error = fan.error or str(e)
        return rows

    def _one_board_fan(self, chip, fan, apply):
        ch, want = self.board["fans"][fan.key][0], fan.setting
        s = chip.status(ch)
        wrong = (type(want) is int and (s["auto"] or s["duty"] != round(want / 100 * 255))
                 or want == "auto" and not s["auto"])
        if not wrong:
            self._failed.pop(fan.key, None)
        elif apply:
            setting, tries, message = self._failed.get(fan.key, (want, 0, ""))
            if setting != want:
                tries = 0
            if tries >= MAX_TRIES:
                fan.error = message + " (gave up)"
            else:
                try:
                    if want == "auto":
                        chip.restore(ch)
                    else:
                        chip.set_manual(ch, want)
                    self._failed.pop(fan.key, None)
                except gigabyte.BoardFanError as e:
                    fan.error = str(e)
                    self._failed[fan.key] = (want, tries + 1, str(e))
                s = chip.status(ch)
        fan.rpm, fan.pct, fan.auto = s["rpm"], s["pct"], s["auto"]
        if type(want) is int and not fan.auto and not fan.rpm and not fan.error:
            fan.error = f"not spinning at {fan.pct}%"

    # --- changes and background use --------------------------------------------
    def set(self, changes):
        """Save {key: percent or "auto"} and apply it soon (or on refresh())."""
        for value in changes.values():
            if not valid(value):
                raise gigabyte.BoardFanError(f'speed must be {MIN_PCT}-100, "max" or "auto"')
        save_settings(changes, self.path)
        for fan in self.fans:           # show it now; the next pass confirms it
            if fan.key in changes:
                fan.setting = changes[fan.key]
        self._wake.set()

    def loop(self, interval, on_pass=None):
        while not self._stop:
            self._wake.clear()
            try:
                self.refresh()
            except Exception as e:      # keep holding the other fans
                self.error = f"{type(e).__name__}: {e}"
            if on_pass:
                on_pass()
            if self._stop:
                break
            trouble = self.error or any(f.error for f in self.fans)
            self._wake.wait(min(interval, 5) if trouble else interval)

    def start(self, interval=3):
        self._thread = threading.Thread(target=self.loop, args=(interval,), daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        self._wake.set()
        if self._thread:
            self._thread.join(12)       # let a fan change in progress finish


def describe(fan):
    rpm = f"{fan.rpm:5} RPM" if fan.rpm >= 0 else " " * 9
    temp = f"  {fan.temp}\u00b0C" if fan.temp else ""
    return (f"{fan.label:16} {rpm}  {fan.pct:3}%  "
            f"{'auto' if fan.auto else 'manual':6}  setting: "
            f"{'none' if fan.setting is None else fan.mode}{temp}"
            + (f"  ERROR: {fan.error}" if fan.error else ""))


def match(name, fans):
    """Fans meant by a command-line name: cpu, sys2, 5090, gpu, all."""
    name = name.lower()
    if name == "all":
        return [f for f in fans if f.is_gpu or f.rpm > 0]
    if name == "gpu":
        return [f for f in fans if f.is_gpu]
    exact = [f for f in fans if f.key.lower() == name]
    return exact or [f for f in fans if f.is_gpu and name in f.label.lower().split()]


def fans_main(argv):
    p = argparse.ArgumentParser(
        prog="omenfan fans",
        description="Show motherboard and GPU fans, or set and save their speed")
    p.add_argument("setting", nargs="*",
                   help=f"FAN=max, FAN=auto or FAN={MIN_PCT}-100, where FAN is cpu, sys2, "
                        "5090, gpu, all ... Example: cpu=max 5090=80")
    a = p.parse_args(argv)
    direct = DirectFans()
    fans = direct.refresh(apply=False)
    changes = {}
    for item in a.setting:
        name, _, value = item.partition("=")
        value = 100 if value == "max" else int(value) if value.isdigit() else value
        targets = match(name, fans)
        if not targets:
            p.error(f"no fan called {name!r}; there are: "
                    + (", ".join(f.label if f.is_gpu else f.key for f in fans) or "none"))
        if not valid(value):
            p.error(f"{item}: speed must be max, auto or {MIN_PCT}-100")
        changes.update({f.key: value for f in targets})
    if changes:
        if not direct.root:
            p.error("changing fans needs root: run it with sudo")
        try:
            direct.set(changes)
        except (OSError, gigabyte.BoardFanError) as e:
            p.error(str(e))
        fans = direct.refresh()
    for fan in fans:
        print(describe(fan))
    if direct.error:
        print(f"omenfan: {direct.error}", file=sys.stderr)
    return int(bool(changes and (direct.error or any(
        f.error for f in fans if f.key in changes))))


def hold_main(argv):
    p = argparse.ArgumentParser(prog="omenfan hold",
                                description="Keep the saved fan settings applied (boot service)")
    p.add_argument("--interval", type=int, default=30, help="seconds between checks")
    a = p.parse_args(argv)
    direct = DirectFans()
    if not direct.root:
        p.error("needs root")

    def finish(signum, frame):
        direct._stop = True
        direct._wake.set()
    signal.signal(signal.SIGTERM, finish)
    signal.signal(signal.SIGINT, finish)

    last = {}

    def report():                       # log changes only
        for fan in direct.fans:
            now = (fan.auto, fan.setting, fan.error)
            if fan.setting is not None and last.get(fan.key) != now:
                last[fan.key] = now
                print(describe(fan), flush=True)
        if last.get("") != direct.error:
            last[""] = direct.error
            if direct.error:
                print(direct.error, flush=True)
    direct.loop(max(5, a.interval), report)
    return 0
