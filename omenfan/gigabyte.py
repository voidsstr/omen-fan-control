"""Direct fan control for Gigabyte boards whose ITE chip has no mainline driver.

Ubuntu's it87 module does not know the IT8686E, so these boards expose no fans
under /sys/class/hwmon. This talks to the chip's Environment Controller (EC)
through /dev/port instead. Pure stdlib, no kernel module.

Register facts were checked against two independent open source projects:
github.com/frankcrawford/it87 (it87.c) and LibreHardwareMonitor
(IT87XX.cs, SuperIOHardware.cs). No code was copied from either.

Safety rules, each for a known hazard:
  * Never enter Super I/O configuration mode (ports 0x2E/0x4E). With an IT8792E
    as second chip, entering or leaving it can hang the machine. The EC base
    address therefore comes from the board table, not from the chip.
  * Only boards in BOARDS are touched, matched on the exact DMI name, and the
    chip must answer as an ITE part before anything is written.
  * Index and data are written with one pwrite(), so firmware using the same
    port pair has the smallest possible window to redirect a write.
  * The register bank is never changed; if firmware has another bank selected,
    wait for bank 0 or give up.
  * Every write is read back, and a fan that stops is handed back to the BIOS.
"""

import argparse
import fcntl
import glob
import json
import os
import sys
import time

REG_CONFIG, REG_BANK, REG_VENDOR = 0x00, 0x06, 0x58
ITE_VENDOR = 0x90
#             tach low, tach high, control, duty
CHANNELS = [(0x0D, 0x18, 0x15, 0x63), (0x0E, 0x19, 0x16, 0x6B),
            (0x0F, 0x1A, 0x17, 0x73), (0x80, 0x81, 0x7F, 0x7B),
            (0x82, 0x83, 0xA7, 0xA3)]
AUTO_BIT = 0x80      # control register: set = BIOS curve, clear = manual duty
MIN_PCT = 40         # never slow a fan below this by hand

BOARDS = {
    "Z370 AORUS Gaming 5-CF": {
        "chip": "IT8686E", "base": 0xA40,
        # Headers on the second chip (SYS_FAN4, SYS_FAN5, HPWR) are not
        # reachable without the configuration mode ruled out above.
        "fans": {"cpu": (0, "CPU_FAN"), "sys1": (1, "SYS_FAN1"),
                 "sys2": (2, "SYS_FAN2"), "sys3": (3, "SYS_FAN3"),
                 "cpu_opt": (4, "CPU_OPT")},
    },
}

STATE_PATH = "/run/omenfan-gigabyte.json"   # tmpfs: gone after a reboot, like the setting
LOCK_PATH = "/run/omenfan-gigabyte.lock"


class BoardFanError(Exception):
    pass


class DevPort:
    def __init__(self, path="/dev/port"):
        self.fd = os.open(path, os.O_RDWR)

    def out(self, port, data):
        if os.pwrite(self.fd, data, port) != len(data):
            raise BoardFanError(f"short write to port 0x{port:X}")

    def inb(self, port):
        return os.pread(self.fd, 1, port)[0]

    def close(self):
        os.close(self.fd)


class BoardFans:
    def __init__(self, io, board, state_path=STATE_PATH, sleep=time.sleep):
        self.io, self.board, self.state_path, self.sleep = io, board, state_path, sleep
        self.addr = board["base"] + 5

    # --- registers -------------------------------------------------------
    def _raw(self, reg):
        self.io.out(self.addr, bytes([reg]))
        return self.io.inb(self.addr + 1)

    def _bank0(self):
        for _ in range(20):
            if not self._raw(REG_BANK) & 0x60:
                return
            self.sleep(0.01)
        raise BoardFanError("firmware is holding another register bank; try again")

    def read(self, reg):
        """Read until two consecutive reads agree (firmware shares the port)."""
        self._bank0()
        last = self._raw(reg)
        for _ in range(20):
            value = self._raw(reg)
            if value == last:
                return value
            last = value
        raise BoardFanError(f"register 0x{reg:02X} does not read back steadily")

    def write(self, reg, value, verify=True):
        for _ in range(3):
            self._bank0()
            self.io.out(self.addr, bytes([reg, value]))
            if not verify or self.read(reg) == value:
                return
        raise BoardFanError(f"register 0x{reg:02X} did not accept 0x{value:02X}")

    # --- chip ------------------------------------------------------------
    def check_chip(self):
        vendor, config = self._raw(REG_VENDOR), self._raw(REG_CONFIG)
        if vendor != ITE_VENDOR or config == 0xFF or not config & 0x10:
            raise BoardFanError(
                f"no running ITE fan controller at 0x{self.board['base']:X} "
                f"(vendor 0x{vendor:02X}, config 0x{config:02X}); nothing was changed")

    def rpm(self, ch):
        low, high = CHANNELS[ch][:2]
        for _ in range(10):         # the two halves must belong together
            h1, l, h2 = self._raw(high), self._raw(low), self._raw(high)
            if h1 == h2:
                count = h1 << 8 | l
                return 0 if count in (0, 0xFFFF) else 1350000 // (count * 2)
        raise BoardFanError("fan speed does not read back steadily")

    def status(self, ch):
        control, duty = self.read(CHANNELS[ch][2]), self.read(CHANNELS[ch][3])
        return {"rpm": self.rpm(ch), "auto": bool(control & AUTO_BIT),
                "pct": round(duty / 255 * 100), "control": control, "duty": duty}

    # --- saved BIOS settings ----------------------------------------------
    def _load(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as e:
            raise BoardFanError(f"{self.state_path} is damaged ({e}); reboot to reset the fans")

    def _save(self, state):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, self.state_path)

    def set_manual(self, ch, pct):
        if not MIN_PCT <= pct <= 100:
            raise BoardFanError(f"speed must be {MIN_PCT}-100%")
        _, _, control_reg, duty_reg = CHANNELS[ch]
        before = self.status(ch)
        state = self._load()
        if str(ch) not in state:    # keep the BIOS values, not our own
            state[str(ch)] = [before["control"], before["duty"]]
            self._save(state)
        duty = round(pct / 100 * 255)
        try:
            self.write(control_reg, before["control"] & ~AUTO_BIT & 0xFF)
            self.write(duty_reg, duty)
            self.sleep(4)
            now = self.status(ch)
            if now["auto"] or now["duty"] != duty:
                raise BoardFanError("the firmware took the fan back")
            if before["rpm"] and not now["rpm"]:
                raise BoardFanError("the fan stopped")
        except BaseException as e:
            self.restore(ch)
            if isinstance(e, BoardFanError):
                raise BoardFanError(f"{e}; BIOS control restored") from e
            raise
        return before, now

    def restore(self, ch):
        """Give one fan back to the BIOS. False if we never changed it."""
        state = self._load()
        if str(ch) not in state:
            return False
        control, duty = state[str(ch)]
        _, _, control_reg, duty_reg = CHANNELS[ch]
        # The duty register doubles as the BIOS curve's start value, and in
        # automatic mode it may read back as the live duty: so write it while
        # still manual (verified), then switch mode, then write it once more.
        self.write(control_reg, control & ~AUTO_BIT & 0xFF)
        self.write(duty_reg, duty)
        self.write(control_reg, control)
        self.write(duty_reg, duty, verify=not control & AUTO_BIT)
        del state[str(ch)]
        self._save(state)
        return True


def find_board(dmi="/sys/class/dmi/id"):
    def field(name):
        try:
            with open(os.path.join(dmi, name)) as f:
                return f.read().strip()
        except OSError:
            return ""
    name = field("board_name")
    if not field("board_vendor").startswith("Gigabyte") or name not in BOARDS:
        raise BoardFanError(f"board {name or 'unknown'!r} is not supported "
                            f"(supported: {', '.join(BOARDS)}); nothing was touched")
    return BOARDS[name]


def is_supported():
    try:
        return bool(find_board())
    except BoardFanError:
        return False


def cpu_temp():
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            with open(h + "/name") as f:
                if f.read().strip() != "coretemp":
                    continue
            with open(h + "/temp1_input") as f:
                return int(f.read()) // 1000
        except (OSError, ValueError):
            pass
    return None


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="omenfan board",
        description="Motherboard fan headers on Gigabyte boards without a kernel fan driver")
    p.add_argument("action", nargs="?", default="status",
                   help=f"status, max, auto (back to the BIOS), or a speed {MIN_PCT}-100")
    p.add_argument("--fan", default="cpu", help="cpu (default), cpu_opt, sys1, sys2, sys3 or all")
    a = p.parse_args(argv)
    if a.action not in ("status", "max", "auto") and not (
            a.action.isdigit() and MIN_PCT <= int(a.action) <= 100):
        p.error(f"action must be status, max, auto or {MIN_PCT}-100")
    try:
        board = find_board()
        if a.fan != "all" and a.fan not in board["fans"]:
            p.error("--fan must be one of: " + ", ".join(board["fans"]) + ", all")
        if os.path.isdir("/sys/module/it87"):
            raise BoardFanError("the it87 kernel driver owns this chip; use plain omenfan")
        if os.geteuid() != 0:
            raise BoardFanError("needs root: run it with sudo")
        with open(LOCK_PATH, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            io = DevPort()
            try:
                return _run(BoardFans(io, board), board, a)
            finally:
                io.close()
    except (BoardFanError, OSError) as e:
        print(f"omenfan board: {e}", file=sys.stderr)
        return 1


def _run(fans, board, a):
    fans.check_chip()
    failed = 0
    if a.action != "status":
        for key in (board["fans"] if a.fan == "all" else [a.fan]):
            ch, label = board["fans"][key]
            try:
                if a.action == "auto":
                    done = fans.restore(ch)
                    print(f"{label}: " + ("back under BIOS control" if done else "was not changed by omenfan"))
                    continue
                if a.fan == "all" and not fans.rpm(ch):
                    print(f"{label}: no fan detected, skipped")
                    continue
                before, now = fans.set_manual(ch, 100 if a.action == "max" else int(a.action))
                print(f"{label}: {before['rpm']} -> {now['rpm']} RPM at {now['pct']}%")
            except BoardFanError as e:
                failed = 1
                print(f"{label}: FAILED: {e}", file=sys.stderr)
        if a.action == "auto":
            fans.sleep(2)
    t = cpu_temp()
    print(f"{board['chip']} at 0x{board['base']:X}" + (f", CPU {t}\u00b0C" if t is not None else ""))
    for key, (ch, label) in board["fans"].items():
        s = fans.status(ch)
        print(f"  {key:8} {label:9} {s['rpm']:5} RPM  {s['pct']:3}%  "
              + ("BIOS auto" if s["auto"] else "manual"))
    return failed


if __name__ == "__main__":
    sys.exit(main())
