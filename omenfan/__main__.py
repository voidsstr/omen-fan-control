"""Entry point for omenfan package."""

import argparse
import curses
import os
import shutil
import signal
import subprocess
import sys

from . import __version__
from .detect import detect
from .direct import DirectFans, fans_main, hold_main
from .ec import open_ec, ECDummy
from .fan import FanController, PROFILE_NONE, PROFILE_MAX, PROFILE_AGGRESSIVE
from .hwmon import restore_all_hwmon_fans
from .sensors import SensorCollector
from .tui import OmenFanTUI


def dump_ec(caps):
    """Print raw EC register dump for community contributions."""
    if caps.ec_method == "none":
        print("ERROR: No EC access available (need root + /dev/mem or ec_sys)")
        return 1

    ec = open_ec(caps.ec_method, caps.ec_base, writable=False)
    try:
        print(f"EC Register Dump — {caps.product_name} (board: {caps.board_name})")
        print(f"EC method: {caps.ec_method}, base: 0x{caps.ec_base:08X}")
        print()
        data = ec.read_bytes(0, 0x400)
        for offset in range(0, len(data), 16):
            hex_vals = " ".join(f"{data[offset+i]:02X}" for i in range(min(16, len(data) - offset)))
            ascii_vals = "".join(
                chr(data[offset+i]) if 32 <= data[offset+i] < 127 else "."
                for i in range(min(16, len(data) - offset))
            )
            print(f"  {offset:04X}: {hex_vals:<48}  {ascii_vals}")
    finally:
        ec.close()
    return 0


def main_tui(stdscr, caps, profile, monitor_only, direct):
    """Curses-wrapped main function."""
    # Open EC
    if monitor_only or caps.ec_method == "none":
        ec = ECDummy()
        ec.open()
    else:
        ec = open_ec(caps.ec_method, caps.ec_base, writable=True)

    fan_ctl = None
    direct.start()
    try:
        # Create fan controller (with hwmon fans for universal support)
        fan_ctl = FanController(
            ec, caps.ec_regmap,
            wmi_path=caps.wmi_path or None,
            hwmon_fans=caps.hwmon_fans,
        )
        if not monitor_only:
            fan_ctl.initialize()
            if profile == PROFILE_MAX and fan_ctl.can_control:
                fan_ctl.apply_max()
            elif profile == PROFILE_AGGRESSIVE and fan_ctl.can_control:
                fan_ctl.profile = PROFILE_AGGRESSIVE

        # Install signal handlers for clean fan restore on kill
        def _signal_cleanup(signum, frame):
            if fan_ctl and not monitor_only:
                fan_ctl.cleanup()
            sys.exit(128 + signum)

        signal.signal(signal.SIGTERM, _signal_cleanup)
        signal.signal(signal.SIGINT, _signal_cleanup)

        # Create sensor collector
        sensors = SensorCollector(caps)

        # Run TUI
        tui = OmenFanTUI(stdscr, ec, caps, fan_ctl, sensors, monitor_only,
                         direct=direct)
        if profile == PROFILE_MAX:
            fc = fan_ctl.fan_count
            if fan_ctl.can_control:
                tui.set_status(f"FULL SPEED \u2014 all {fc} fans max")
            elif not monitor_only:
                tui.set_all_direct(100)
        elif profile == PROFILE_AGGRESSIVE and fan_ctl.can_control:
            tui.set_status("Aggressive curve active")
        tui.run()
    finally:
        direct.stop()
        if fan_ctl and not monitor_only:
            fan_ctl.cleanup()
        ec.close()


def become_root():
    """Re-run under sudo, so plain `omenfan` can control fans.

    Returns (staying in monitor-only mode) if sudo is missing or refused.
    """
    script = os.path.abspath(sys.argv[0])
    if (os.path.basename(script) == "__main__.py" or not os.path.isfile(script)
            or not sys.stdin.isatty() or not shutil.which("sudo")):
        return
    print("omenfan needs root to control fans "
          "(use --monitor-only to skip this, Ctrl-C to only monitor)")
    try:
        if subprocess.call(["sudo", "-v"]) == 0:
            os.execvp("sudo", ["sudo", sys.executable, script] + sys.argv[1:])
    except (KeyboardInterrupt, OSError):
        print()


def entry():
    """CLI entry point."""
    if sys.argv[1:2] == ["board"]:
        from .gigabyte import main as board_main
        sys.exit(board_main(sys.argv[2:]))
    if sys.argv[1:2] == ["fans"]:
        sys.exit(fans_main(sys.argv[2:]))
    if sys.argv[1:2] == ["hold"]:
        sys.exit(hold_main(sys.argv[2:]))
    parser = argparse.ArgumentParser(
        prog="omenfan",
        description="Linux fan control and system monitoring TUI"
    )
    parser.add_argument("--version", action="version",
                        version=f"omenfan {__version__}")
    parser.add_argument("--max", action="store_true",
                        help="Start with all fans at 100%%")
    parser.add_argument("--aggressive", "--aggro", action="store_true",
                        help="Start with temp-based aggressive curve")
    parser.add_argument("--monitor-only", action="store_true",
                        help="System monitoring only, no fan control")
    parser.add_argument("--dump-ec", action="store_true",
                        help="Print raw EC register dump and exit")
    args = parser.parse_args()

    if os.geteuid() != 0 and not args.monitor_only and not args.dump_ec:
        become_root()

    # Detect hardware
    caps = detect()

    # --dump-ec mode
    if args.dump_ec:
        sys.exit(dump_ec(caps))

    # Determine profile
    profile = PROFILE_NONE
    if args.max:
        profile = PROFILE_MAX
    elif args.aggressive:
        profile = PROFILE_AGGRESSIVE

    # Auto-enable monitor-only when not root or no control available
    monitor_only = args.monitor_only
    direct = DirectFans(root=False if args.monitor_only else None)
    direct.refresh(apply=False)
    has_any_control = (caps.ec_method != "none" or caps.wmi_available
                       or any(f.can_control for f in caps.hwmon_fans)
                       or bool(direct.fans))
    if os.geteuid() != 0:
        monitor_only = True
    elif not has_any_control:
        monitor_only = True

    if monitor_only and not args.monitor_only:
        if os.geteuid() != 0:
            caps.warnings.insert(0, "Not root — running in monitor-only mode")
        elif not has_any_control:
            caps.warnings.insert(0, "No fan control available — monitor-only mode")

    curses.wrapper(lambda stdscr: main_tui(stdscr, caps, profile, monitor_only, direct))


if __name__ == "__main__":
    entry()
