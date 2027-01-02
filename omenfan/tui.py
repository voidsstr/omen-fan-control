"""Full TUI rendering and input handling."""

import curses
import struct
import time
from collections import deque

from .theme import (C_TITLE, C_BORDER, C_COOL, C_WARM, C_HOT, C_FLO, C_FMID,
                    C_FHI, C_KEY, C_ACTIVE, C_DIM, C_ALERT, C_CURVE, C_SPARK,
                    C_GPU, C_NET_RX, C_NET_TX, C_MEM, C_WARN, SPIN, init_colors)
from .widgets import (_s, _box, _bar, _spark, format_bytes, format_rate,
                      format_duration, draw_mini_bars, fan_icon)
from .fan import (FanController, FanCurve, PROFILE_NONE, PROFILE_MAX,
                  PROFILE_AGGRESSIVE, MAX_RPM, MAX_TEMP)
from .sensors import SensorCollector
from .detect import SystemCapabilities
from .direct import MIN_PCT
from .gameservers import GameServerMonitor
from . import duties as duties_mod
from . import hoststate
from . import wmi as wmi_mod


# Standard bar layout: all panels (including fans) start bars at x + BAR_COL
BAR_COL = 14


def _trunc(text, width):
    """Truncate to width, marking the cut with an ellipsis."""
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    return text[:width - 1] + "\u2026"


class OmenFanTUI:
    """Main TUI class — consumes sensors and fan controller."""

    def __init__(self, stdscr, ec, caps, fan_ctl, sensors, monitor_only=False,
                 direct=None):
        self.scr = stdscr
        self.ec = ec
        self.caps = caps
        self.fan = fan_ctl
        self.sensors = sensors
        self.monitor_only = monitor_only
        self.direct = direct      # DirectFans: board headers + NVIDIA GPUs
        self.direct_sel = 0
        self.running = True
        self.rtick = 0
        self.anim = {}

        # Curve editing state
        self.selected_curve = -1
        self.selected_point = 0
        self.edit_mode = False

        # Status bar
        self.status_msg = ""
        self.status_time = 0

        # Game server monitor (polls on its own thread; empty on a machine
        # that isn't hosting any)
        self.games = GameServerMonitor()
        self.view = "dash"        # "dash" | "games" | "host" | "duties"
        self.games_scroll = 0

        # Fleet host status from retro-agent's login-screen collector, when
        # this machine runs it (absent file = every host panel stays hidden)
        self.host = hoststate.HostState()
        self.host.refresh()
        self.host_scroll = 0

        # Local AI work and this machine's own services (own thread)
        self.duties = duties_mod.DutyMonitor()

        # Cached curves
        # Map standard perf_mode (0=Quiet, 1=Balanced, 3=Performance) to
        # curve_names index: ("Balanced"=0, "Quiet"=1, "Performance"=2)
        self._mode_to_curve = {0: 1, 1: 0, 2: 0, 3: 2}
        self._curves = []
        self._active_curve = self._mode_to_curve.get(fan_ctl.perf_mode, 0)

    def set_status(self, msg):
        self.status_msg = msg
        self.status_time = time.time()

    def _ease(self, key, target):
        cur = self.anim.get(key, target)
        self.anim[key] = cur + (target - cur) * 0.35
        return self.anim[key]

    def _get_cpu_temp(self):
        """Get best available CPU temperature (EC or hwmon fallback)."""
        if self.sensors.ec and self.sensors.ec.cpu_temp > 0:
            return self.sensors.ec.cpu_temp
        return 50  # Safe default if no temp source

    def refresh_data(self):
        """Refresh all sensor data and fan keepalive."""
        self.sensors.refresh(ec=self.ec)
        self.host.refresh()
        self.rtick += 1

        # Read EC-specific fan curves
        if self.ec.method != "none" and not self.monitor_only:
            self._curves = self.fan.read_curves()
            self._active_curve = self._mode_to_curve.get(self.fan.perf_mode, 0)

        # Fan keepalive
        if not self.monitor_only and self.fan.can_control:
            self.fan.keepalive(self._get_cpu_temp())

    # ── Motherboard and GPU fan settings (saved, kept after quitting) ──

    @property
    def direct_fans(self):
        return self.direct.fans if self.direct else []

    def _set_direct(self, fans, value):
        if not fans:
            self.set_status("No fans to change")
            return
        try:
            self.direct.set({f.key: value for f in fans})
        except Exception as e:
            self.set_status(f"Error: {e}")
            return
        names = ", ".join(f.label for f in fans)
        what = {"auto": "auto", 100: "MAX"}.get(value, f"{value}%")
        self.set_status(f"{names} \u2192 {what} (saved)")

    def set_all_direct(self, value):
        self._set_direct([f for f in self.direct_fans
                          if f.is_gpu or f.rpm > 0 or f.setting is not None], value)

    def _toggle_direct(self, fans):
        """Everything to max, or back to auto when it already is."""
        on = fans and all(f.mode == "MAX" for f in fans)
        self._set_direct(fans, "auto" if on else 100)

    def _direct_input(self, key):
        """Handle a fan-settings key. True if it was one."""
        fans = self.direct_fans
        if not fans or self.edit_mode:
            return False
        self.direct_sel = min(self.direct_sel, len(fans) - 1)
        fan = fans[self.direct_sel]
        if key == curses.KEY_UP:
            self.direct_sel = max(0, self.direct_sel - 1)
        elif key == curses.KEY_DOWN:
            self.direct_sel = min(len(fans) - 1, self.direct_sel + 1)
        elif key in (ord(' '), ord('\n'), curses.KEY_ENTER):
            self._toggle_direct([fan])
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            now = fan.setting if type(fan.setting) is int else fan.pct
            step = 10 if key == curses.KEY_RIGHT else -10
            self._set_direct([fan], max(MIN_PCT, min(100, round(now / 10) * 10 + step)))
        elif key in (ord('n'), ord('N')):
            self._toggle_direct([f for f in fans if f.is_gpu])
        elif key == ord('4') and not self.fan.can_control:
            self._toggle_direct([f for f in fans
                                 if f.is_gpu or f.rpm > 0 or f.setting is not None])
        elif key == ord('5') and not self.fan.can_control:
            self.set_status("No temperature curve for these fans: use max, auto or a speed")
        else:
            return False
        return True

    def handle_input(self, key):
        # ESC backs out of a sub-view instead of quitting
        if key == 27 and self.view != "dash":
            self.view = "dash"
            return

        if key in (ord('q'), ord('Q'), ord('0'), 27):
            if not self.monitor_only:
                self.fan.cleanup()
            self.running = False
            return

        if key in (ord('g'), ord('G')):
            if not self.games.active:
                self.set_status("Scanning for game servers…"
                                if not self.games.first_pass_done
                                else "No game servers detected on this host")
                return
            self.view = "games" if self.view != "games" else "dash"
            self.games_scroll = 0
            return

        if key in (ord('f'), ord('F')):
            if not self.host.active:
                self.set_status("No fleet host status — "
                                f"{self.host.error or 'collector not running'}"
                                f" ({self.host.path})")
                return
            self.view = "host" if self.view != "host" else "dash"
            self.host_scroll = 0
            return

        if key in (ord('a'), ord('A')):
            if not self.duties.active:
                self.set_status("No AI work or other duties on this machine")
                return
            self.view = "duties" if self.view != "duties" else "dash"
            self.host_scroll = 0
            return

        if self.view in ("host", "duties"):
            if key in (curses.KEY_DOWN, ord('j')):
                self.host_scroll += 1
            elif key in (curses.KEY_UP, ord('k')):
                self.host_scroll = max(0, self.host_scroll - 1)
            elif key == curses.KEY_NPAGE:
                self.host_scroll += 10
            elif key == curses.KEY_PPAGE:
                self.host_scroll = max(0, self.host_scroll - 10)
            elif key in (curses.KEY_HOME, ord('h')):
                self.host_scroll = 0
            return

        if self.view == "games":
            if key in (curses.KEY_DOWN, ord('j')):
                self.games_scroll += 1
            elif key in (curses.KEY_UP, ord('k')):
                self.games_scroll = max(0, self.games_scroll - 1)
            elif key == curses.KEY_NPAGE:
                self.games_scroll += 10
            elif key == curses.KEY_PPAGE:
                self.games_scroll = max(0, self.games_scroll - 10)
            elif key in (curses.KEY_HOME, ord('h')):
                self.games_scroll = 0
            return

        if self.monitor_only:
            return

        if self._direct_input(key):
            return

        if key == ord('1') and self.fan._has_wmi:
            self.fan.stop_override()
            self.fan.set_perf_mode(1)
            self.set_status("Mode \u2192 Balanced")
        elif key == ord('2') and self.fan._has_wmi:
            self.fan.stop_override()
            self.fan.set_perf_mode(0)
            self.set_status("Mode \u2192 Quiet")
        elif key == ord('3') and self.fan._has_wmi:
            self.fan.stop_override()
            self.fan.set_perf_mode(3)
            self.set_status("Mode \u2192 Performance")
        elif key == ord('4'):
            try:
                if self.fan.fan_max:
                    self.fan.stop_override()
                    self.set_status("Fan max OFF")
                else:
                    self.fan.apply_max()
                    fc = self.fan.fan_count
                    self.set_status(f"FULL SPEED \u2014 all {fc} fans max")
            except Exception as e:
                self.fan.fan_max = False
                self.fan.profile = PROFILE_NONE
                self.set_status(f"Error: {e}")
        elif key == ord('5'):
            try:
                if self.fan.profile == PROFILE_AGGRESSIVE:
                    self.fan.stop_override()
                    self.set_status("Aggressive OFF")
                else:
                    self.fan.fan_max = False
                    self.fan.profile = PROFILE_AGGRESSIVE
                    self.fan.apply_aggressive(self._get_cpu_temp())
                    self.set_status("Aggressive curve ON")
            except Exception as e:
                self.fan.fan_max = False
                self.fan.profile = PROFILE_NONE
                self.set_status(f"Error: {e}")
        elif key == ord('6'):
            if not self._curves:
                self.set_status("No EC curves on this model")
                return
            if self.selected_curve == -1:
                self.selected_curve = self._active_curve
                self.selected_point = 0
                self.edit_mode = True
                self.set_status("Edit: \u2190\u2192 point, \u2191\u2193 RPM, ESC exit")
            else:
                self.selected_curve = -1
                self.edit_mode = False
                self.set_status("Edit off")
        elif self.edit_mode and self.selected_curve >= 0 and self._curves:
            curve = self._curves[self.selected_curve]
            if key == curses.KEY_LEFT:
                self.selected_point = max(0, self.selected_point - 1)
            elif key == curses.KEY_RIGHT:
                self.selected_point = min(curve.npoints - 1,
                                          self.selected_point + 1)
            elif key == curses.KEY_UP:
                nr = min(MAX_RPM, curve.rpms[self.selected_point] + 50)
                curve.set_rpm(self.ec, self.selected_point, nr)
                self.set_status(f"Point {self.selected_point}: {nr} RPM")
            elif key == curses.KEY_DOWN:
                nr = max(200, curve.rpms[self.selected_point] - 50)
                curve.set_rpm(self.ec, self.selected_point, nr)
                self.set_status(f"Point {self.selected_point}: {nr} RPM")
        elif key == ord('8'):
            if self._curves:
                curve = self._curves[self._active_curve]
                for i in range(curve.npoints):
                    curve.set_rpm(self.ec, i, min(MAX_RPM, curve.rpms[i] + 100))
                self.set_status("All fans +100 RPM")
            else:
                self.set_status("No EC curves on this model")
        elif key == ord('7'):
            if self._curves:
                curve = self._curves[self._active_curve]
                for i in range(curve.npoints):
                    curve.set_rpm(self.ec, i, max(200, curve.rpms[i] - 100))
                self.set_status("All fans -100 RPM")
            else:
                self.set_status("No EC curves on this model")

    # ── Drawing ──────────────────────────────────────────────────────

    def draw(self):
        try:
            self.scr.erase()
            h, w = self.scr.getmaxyx()
            if w < 50 or h < 15:
                _s(self.scr, 0, 0, f"Terminal too small ({w}x{h}, need 50x15)")
                self.scr.refresh()
                return

            fw = w - 2
            mx = 1
            row = 0

            row = self._draw_header(row, mx, fw)

            if self.view == "games":
                row = self._draw_games_page(row, mx, fw, h)
            elif self.view == "host":
                row = self._draw_host_page(row, mx, fw, h)
            elif self.view == "duties":
                row = self._draw_panels_page(
                    row, mx, fw, h, duties_mod.panels(self.duties.snapshot()),
                    "AI Work & Duties", "nothing running on this machine")
            else:
                # Choose layout
                if fw >= 118:
                    row = self._draw_wide(row, mx, fw, h)
                elif fw >= 78:
                    row = self._draw_medium(row, mx, fw, h)
                else:
                    row = self._draw_narrow(row, mx, fw, h)

                if not self.monitor_only and self.fan.can_control:
                    row = self._draw_curves(row, mx, fw, h)

            # Controls + status (shared)
            row = self._draw_controls(row, mx, fw, h)
            row = self._draw_status(row, mx, fw, h)

            self.scr.refresh()
        except curses.error:
            pass

    def _draw_header(self, row, mx, fw):
        """Draw the top header bar with system identity."""
        _box(self.scr, row, mx, 4, fw)

        if self.monitor_only:
            title = "SYSTEM MONITOR"
        elif self.caps.is_omen:
            title = "OMEN FAN CONTROL"
        else:
            title = "FAN CONTROL"
        _s(self.scr, row + 1, mx + 3, title,
           curses.color_pair(C_TITLE) | curses.A_BOLD)

        # Right-side info (row+1)
        sysinfo = self.sensors.sysinfo
        ec = self.sensors.ec
        spin = SPIN[self.rtick % len(SPIN)]

        info_parts = []
        if sysinfo:
            if sysinfo.cpu_model:
                model = sysinfo.cpu_model
                for rm in ("Intel(R) Core(TM) ", "(R)", "(TM)"):
                    model = model.replace(rm, "")
                info_parts.append((model.strip(), C_DIM))
                info_parts.append((" \u00b7 ", C_DIM))
            info_parts.append((f"{sysinfo.cpu_cores}C", C_DIM))
            info_parts.append((" \u00b7 ", C_DIM))
            info_parts.append((f"{sysinfo.ram_gb:.0f} GB", C_DIM))

        if not self.monitor_only:
            prof_map = {PROFILE_NONE: "Auto", PROFILE_MAX: "MAX",
                        PROFILE_AGGRESSIVE: "Aggro"}
            prof = prof_map.get(self.fan.profile, "?")
            prof_col = C_ACTIVE
            if self.fan.profile == PROFILE_MAX:
                prof_col = C_ALERT
            elif self.fan.profile == PROFILE_AGGRESSIVE:
                prof_col = C_WARM
            if not self.fan.can_control and self.direct_fans:
                active = [f for f in self.direct_fans if f.mode != "auto"]
                if active and all(f.mode == "MAX" for f in active):
                    prof, prof_col = "MAX", C_ALERT
                elif active:
                    prof, prof_col = "Manual", C_WARM

            if ec and self.ec.method != "none":
                info_parts.append((" \u00b7 ", C_DIM))
                info_parts.append((ec.perf_mode_name, C_DIM))
            info_parts.append((" \u00b7 ", C_DIM))
            info_parts.append((prof, prof_col))

        info_parts.append((" \u00b7 ", C_DIM))
        info_parts.append((time.strftime("%a %d %b %H:%M"), C_TITLE))
        info_parts.append(("  ", C_DIM))
        info_parts.append((spin, C_TITLE))

        total_len = sum(len(t) for t, _ in info_parts)
        ix = mx + fw - 2 - total_len
        for text, col in info_parts:
            attr = curses.color_pair(col)
            if col in (C_ALERT, C_WARM, C_TITLE):
                attr |= curses.A_BOLD
            _s(self.scr, row + 1, ix, text, attr)
            ix += len(text)

        # Subtitle line (row+2): distro · kernel · uptime · procs
        sub_parts = []
        if sysinfo:
            if sysinfo.hostname:
                sub_parts.append((sysinfo.hostname, C_TITLE))
            if sysinfo.distro:
                # Shorten distro name
                distro = sysinfo.distro
                for rm in ("GNU/Linux", "Linux"):
                    distro = distro.replace(rm, "").strip()
                if len(distro) > 24:
                    distro = distro[:24]
                sub_parts.append((distro, C_DIM))
            if sysinfo.kernel:
                # Just major.minor.patch
                kern = sysinfo.kernel.split("-")[0]
                if len(sysinfo.kernel.split("-")) > 1:
                    kern += "-" + sysinfo.kernel.split("-")[1]
                sub_parts.append((kern, C_DIM))
            if sysinfo.uptime_sec > 0:
                sub_parts.append(("\u2191 " + format_duration(sysinfo.uptime_sec),
                                  C_ACTIVE))
        cpu = self.sensors.cpu
        if cpu and cpu.proc_total > 0:
            sub_parts.append((f"{cpu.proc_total} procs", C_DIM))

        if self.games.active:
            up, total, players, bots = self.games.totals()
            sub_parts.append((f"▸ {up}/{total} srv",
                              C_ACTIVE if up == total else C_WARN))
            if players:
                humans = players - bots
                if bots and humans:
                    lbl = f"{humans} plr + {bots} bot"
                elif bots:
                    lbl = f"{bots} bot"
                else:
                    lbl = f"{humans} plr"
                sub_parts.append((lbl, C_TITLE))

        if self.host.active:
            fl = self.host.section("fleet")
            if fl.get("total"):
                sub_parts.append((f"fleet {fl.get('up', 0)}/{fl['total']}",
                                  C_ACTIVE if fl.get("up") else C_DIM))
            sv = self.host.section("services")
            if sv.get("total"):
                ok = sv.get("up") == sv.get("total")
                sub_parts.append((f"svc {sv.get('up', 0)}/{sv['total']}",
                                  C_ACTIVE if ok else C_ALERT))
            if self.host.stale():
                sub_parts.append((f"host data stale "
                                  f"{hoststate.age(self.host.age_sec())}",
                                  C_ALERT))

        if ec and self.ec.method != "none":
            sub_parts.append((f"HB:{ec.heartbeat:3d}", C_DIM))

        sx = mx + 3
        for i, (text, col) in enumerate(sub_parts):
            if i > 0:
                _s(self.scr, row + 2, sx, " \u00b7 ", curses.color_pair(C_DIM))
                sx += 3
            attr = curses.color_pair(col)
            if col == C_TITLE:
                attr |= curses.A_BOLD
            _s(self.scr, row + 2, sx, text, attr)
            sx += len(text)

        return row + 4

    # ── Wide layout (≥120 cols) — three columns ──────────────────

    def _draw_wide(self, row, mx, fw, max_h):
        """Three-column layout: left=CPU+Net, center=Fans+Temps+Curves, right=GPU+Mem+Disk."""
        col_w = fw // 3
        lx = mx
        cx = mx + col_w
        rx = mx + col_w * 2
        rw = fw - col_w * 2   # Right col gets remainder

        # Left column: CPU + Network
        row_l = row
        row_l = self._draw_cpu_panel(row_l, lx, col_w, max_h)
        row_l = self._draw_duties_panel(row_l, lx, col_w, max_h)
        row_l = self._draw_net_panel(row_l, lx, col_w, max_h)
        row_l = self._draw_gameservers_panel(row_l, lx, col_w, max_h)

        # Center column: Fans + Temperatures
        row_c = row
        row_c = self._draw_fans_panel(row_c, cx, col_w, max_h)
        row_c = self._draw_temps_panel(row_c, cx, col_w, max_h)

        # Right column: GPU + Memory + Disk + Battery
        row_r = row
        row_r = self._draw_gpu_panel(row_r, rx, rw, max_h)
        row_r = self._draw_mem_panel(row_r, rx, rw, max_h)
        row_r = self._draw_disk_panel(row_r, rx, rw, max_h)
        row_r = self._draw_battery_panel(row_r, rx, rw, max_h)
        row_c = self._draw_host_summary_panel(row_c, cx, col_w, max_h)

        return max(row_l, row_c, row_r)

    # ── Medium layout (≥80 cols) — two columns ───────────────────

    def _draw_medium(self, row, mx, fw, max_h):
        """Two-column layout."""
        lw = fw // 2
        rw = fw - lw
        lx = mx
        rx = mx + lw

        row_l = row
        row_l = self._draw_cpu_panel(row_l, lx, lw, max_h)
        row_l = self._draw_duties_panel(row_l, lx, lw, max_h)
        row_l = self._draw_temps_panel(row_l, lx, lw, max_h)
        row_l = self._draw_net_panel(row_l, lx, lw, max_h)
        row_l = self._draw_gameservers_panel(row_l, lx, lw, max_h)

        row_r = row
        row_r = self._draw_fans_panel(row_r, rx, rw, max_h)
        row_r = self._draw_gpu_panel(row_r, rx, rw, max_h)
        row_r = self._draw_mem_panel(row_r, rx, rw, max_h)
        row_r = self._draw_disk_panel(row_r, rx, rw, max_h)
        row_r = self._draw_battery_panel(row_r, rx, rw, max_h)
        row_r = self._draw_host_summary_panel(row_r, rx, rw, max_h)

        return max(row_l, row_r)

    # ── Narrow layout (<80 cols) — stacked ───────────────────────

    def _draw_narrow(self, row, mx, fw, max_h):
        """Single-column stacked layout."""
        row = self._draw_cpu_panel(row, mx, fw, max_h)
        row = self._draw_duties_panel(row, mx, fw, max_h)
        row = self._draw_fans_panel(row, mx, fw, max_h)
        row = self._draw_temps_panel(row, mx, fw, max_h)
        row = self._draw_gpu_panel(row, mx, fw, max_h)
        row = self._draw_mem_panel(row, mx, fw, max_h)
        row = self._draw_net_panel(row, mx, fw, max_h)
        row = self._draw_disk_panel(row, mx, fw, max_h)
        row = self._draw_battery_panel(row, mx, fw, max_h)
        row = self._draw_gameservers_panel(row, mx, fw, max_h)
        row = self._draw_host_summary_panel(row, mx, fw, max_h)
        return row

    # ── Individual panels ────────────────────────────────────────

    def _draw_cpu_panel(self, row, x, w, max_h):
        """CPU usage, frequency, load, sparkline, per-core bars."""
        cpu = self.sensors.cpu
        if not cpu:
            return self._draw_placeholder(row, x, w, "CPU", "Collecting...")
        if row + 7 > max_h - 4:
            return row

        # Height: usage + freq + load + sparklines + per-core + border
        has_cores = len(cpu.per_core_pct) > 0
        ph = 5 + (1 if has_cores else 0) + 2
        _box(self.scr, row, x, ph, w, "CPU")

        bx = x + BAR_COL
        bar_w = w - BAR_COL - 8
        y = row + 1

        # Usage
        frac = self._ease("cpu_usage", cpu.usage_pct / 100.0)
        uc = C_COOL if cpu.usage_pct < 40 else C_WARM if cpu.usage_pct < 70 else C_HOT
        _s(self.scr, y, x + 2, "Usage", curses.color_pair(C_DIM))
        _bar(self.scr, y, bx, max(4, bar_w), frac, 'temp')
        _s(self.scr, y, bx + max(4, bar_w) + 1, f"{cpu.usage_pct:4.0f}%",
           curses.color_pair(uc) | curses.A_BOLD)
        y += 1

        # Frequency with range
        if cpu.freq_mhz > 0:
            freq_ghz = cpu.freq_mhz / 1000
            max_ghz = 6.0
            frac = self._ease("cpu_freq", min(1.0, freq_ghz / max_ghz))
            _s(self.scr, y, x + 2, "Freq ", curses.color_pair(C_DIM))
            _bar(self.scr, y, bx, max(4, bar_w), frac, 'fan')
            freq_s = f"{freq_ghz:4.1f}G"
            _s(self.scr, y, bx + max(4, bar_w) + 1, freq_s,
               curses.color_pair(C_FMID) | curses.A_BOLD)
        y += 1

        # Load + process count + governor
        _s(self.scr, y, x + 2, "Load ", curses.color_pair(C_DIM))
        lc = C_COOL if cpu.load_1 < self.caps.cpu_cores * 0.5 else C_WARM if cpu.load_1 < self.caps.cpu_cores else C_HOT
        load_s = f"{cpu.load_1:.2f}  {cpu.load_5:.2f}  {cpu.load_15:.2f}"
        _s(self.scr, y, bx, load_s, curses.color_pair(lc))
        # Process count and governor right-aligned
        extra = ""
        if cpu.proc_running > 0:
            extra = f"{cpu.proc_running}/{cpu.proc_total}P"
        if cpu.governor:
            gov_short = cpu.governor[:4]
            extra = f"{extra} {gov_short}" if extra else gov_short
        if extra:
            _s(self.scr, y, x + w - len(extra) - 2, extra,
               curses.color_pair(C_DIM) | curses.A_DIM)
        y += 1

        # CPU usage sparkline
        sk_w = w - BAR_COL - 2
        if sk_w > 8 and self.sensors.hist_cpu_usage:
            _s(self.scr, y, x + 2, "use ", curses.color_pair(C_DIM) | curses.A_DIM)
            _spark(self.scr, y, bx, sk_w, self.sensors.hist_cpu_usage, 100)
        y += 1

        # EC CPU temp sparkline (if available)
        if self.sensors.hist_cpu_temp:
            _s(self.scr, y, x + 2, "tmp ", curses.color_pair(C_DIM) | curses.A_DIM)
            _spark(self.scr, y, bx, sk_w, self.sensors.hist_cpu_temp, MAX_TEMP)
            y += 1

        # Per-core mini bars
        if has_cores and w > 30:
            _s(self.scr, y, x + 2, "cores", curses.color_pair(C_DIM) | curses.A_DIM)
            draw_mini_bars(self.scr, y, bx, w - BAR_COL - 2, cpu.per_core_pct, 100)

        return row + ph

    def _draw_fans_panel(self, row, x, w, max_h):
        """Fan RPM bars with animated braille fan spinner icons."""
        ec = self.sensors.ec
        gpus = self.sensors.gpus
        hwmon_fans = self.sensors.hwmon_fans
        row = self._draw_direct_panel(row, x, w, max_h)
        if self.direct_fans and not ec and not hwmon_fans:
            return row

        if not ec and not gpus and not hwmon_fans:
            if self.monitor_only and not self.caps.is_omen:
                return row  # No fans to show
            return self._draw_placeholder(row, x, w, "Fans", "No fan data")

        fans = []
        if ec:
            labels = self.caps.ec_regmap.fan_labels
            is_laptop = self.caps.ec_regmap.chassis == "laptop"

            if is_laptop:
                # Laptop: rear_rpms has all fans, front_duty has pct for each
                for i, rpm in enumerate(ec.rear_rpms):
                    label = labels[i] if i < len(labels) else f"Fan {i+1}"
                    pct = ec.front_duty[i] if i < len(ec.front_duty) else -1
                    suffix = f"{pct}%" if pct >= 0 else ""
                    fans.append((label, rpm, suffix, False))
            else:
                # Desktop: rear fans (WMI mode) + front fans (EC duty).
                # Where the board exposes live per-channel duty, show that --
                # the front duty registers can read 100% while a fan idles.
                live = ec.fan_duty
                for i, rpm in enumerate(ec.rear_rpms):
                    label = labels[i] if i < len(labels) else f"Rear {i+1}"
                    suffix = (f"{live[i]}%" if i < len(live)
                              else ec.fan_mode_name)
                    fans.append((label, rpm, suffix, False))
                for i, rpm in enumerate(ec.front_rpms):
                    li = len(ec.rear_rpms) + i
                    label = labels[li] if li < len(labels) else f"Front {i+1}"
                    if live:
                        pct = live[li] if li < len(live) else -1
                    else:
                        pct = ec.front_duty[i] if i < len(ec.front_duty) else -1
                    suffix = f"{pct}%" if pct >= 0 else ""
                    fans.append((label, rpm, suffix, False))

        # Append hwmon fans after EC fans
        for hf in hwmon_fans:
            suffix = f"{hf.duty_pct}%" if hf.duty_pct >= 0 else ""
            fans.append((hf.label[:8], hf.rpm, suffix, False))

        if not any(f.is_gpu for f in self.direct_fans):
            for gpu in gpus:
                if gpu.fan_pct > 0:
                    fans.append((gpu.label[:8], gpu.fan_pct, "", True))

        if not fans:
            return row
        if row + len(fans) + 2 > max_h - 4:
            return row

        ph = len(fans) + 2
        _box(self.scr, row, x, ph, w, "Fans")

        bx = x + BAR_COL
        bar_w = w - BAR_COL - 8
        for i, (label, value, suffix, is_pct) in enumerate(fans):
            fy = row + 1 + i

            # Animated fan icon
            if is_pct:
                icon_rpm = int(value / 100.0 * MAX_RPM)
            else:
                icon_rpm = value
            icon = fan_icon(icon_rpm, MAX_RPM)
            fc_icon = C_FMID if icon_rpm < 1500 else C_FHI
            _s(self.scr, fy, x + 2, icon, curses.color_pair(fc_icon))

            # Label
            _s(self.scr, fy, x + 5, f"{label:<8}", curses.color_pair(C_DIM))

            # Bar
            if is_pct:
                frac = self._ease(f"f_{label}", value / 100.0)
                fc = C_FMID
                val_s = f"{value:3d}%"
            else:
                frac = self._ease(f"f_{label}", value / MAX_RPM)
                fc = C_FLO if value < 800 else C_FMID if value < 1500 else C_FHI
                val_s = f"{value:5d}"
            _bar(self.scr, fy, bx, max(4, bar_w), frac, 'fan')
            _s(self.scr, fy, bx + max(4, bar_w) + 1, val_s,
               curses.color_pair(fc) | curses.A_BOLD)

        return row + ph

    def _draw_direct_panel(self, row, x, w, max_h):
        """Board headers and GPUs: selectable, each with its own setting."""
        fans = self.direct_fans
        if not fans or row + len(fans) + 2 > max_h - 4:
            return row
        _box(self.scr, row, x, len(fans) + 2, w, "Fan Control")
        bar_w = max(4, w - 34)
        for i, fan in enumerate(fans):
            y = row + 1 + i
            selected = not self.monitor_only and i == self.direct_sel
            if selected:
                _s(self.scr, y, x + 1, "\u25b8", curses.color_pair(C_KEY) | curses.A_BOLD)
            _s(self.scr, y, x + 3, fan.label.replace("RTX ", "")[:11],
               curses.color_pair(C_KEY if selected else C_DIM))
            empty = fan.setting is None and fan.rpm == 0
            mode = "--" if empty else fan.mode
            col = C_ALERT if fan.error else C_DIM if empty or mode == "auto" else C_ACTIVE
            _s(self.scr, y, x + 15, f"[{mode:^4}]", curses.color_pair(col) | curses.A_BOLD)
            if fan.error:
                _s(self.scr, y, x + 22, fan.error[:max(0, w - 24)],
                   curses.color_pair(C_ALERT))
                continue
            _bar(self.scr, y, x + 22, bar_w, self._ease(f"d_{fan.key}", fan.pct / 100.0), 'fan')
            text = f"{fan.rpm:5} RPM" if fan.rpm >= 0 else f"{fan.pct:3}% {fan.temp:2}\u00b0C"
            _s(self.scr, y, x + 23 + bar_w, text, curses.color_pair(C_FMID) | curses.A_BOLD)
        return row + len(fans) + 2

    def _draw_temps_panel(self, row, x, w, max_h):
        """Temperature panel — EC temps if available, else hwmon."""
        ec = self.sensors.ec

        temps = []
        if ec and (ec.cpu_temp > 0 or ec.board_temp > 0):
            temps.append(("CPU", ec.cpu_temp))
            board_label = "GPU" if self.caps.ec_regmap.chassis == "laptop" else "Board"
            if ec.board_temp > 0:
                temps.append((board_label, ec.board_temp))
            if ec.vrm_temp > 0:
                temps.append(("VRM", ec.vrm_temp))
            if ec.dimm_temps:
                avg_d = sum(ec.dimm_temps) // max(1, len(ec.dimm_temps))
                if avg_d > 0:
                    temps.append(("DIMM", avg_d))
        else:
            # Fall back to hwmon thermals
            for tz in self.sensors.thermals:
                if tz.source == "hwmon" and tz.temp_c > 0:
                    # Shorten name
                    name = tz.name.split("/")[-1][:8]
                    temps.append((name, int(tz.temp_c)))
                if len(temps) >= 6:
                    break

        # NVIDIA GPU temps
        for gpu in self.sensors.gpus:
            if gpu.temp_c > 0:
                temps.append((gpu.label[:11], gpu.temp_c))

        if not temps:
            return row
        if row + len(temps) + 2 > max_h - 4:
            return row

        ph = len(temps) + 2
        _box(self.scr, row, x, ph, w, "Temperatures")

        bx = x + BAR_COL
        bar_w = w - BAR_COL - 8
        for i, (label, temp) in enumerate(temps):
            ty = row + 1 + i
            frac = self._ease(f"t_{label}", temp / MAX_TEMP)
            tc = C_COOL if temp < 50 else C_WARM if temp < 75 else C_HOT
            _s(self.scr, ty, x + 2, f"{label:<6}", curses.color_pair(C_DIM))
            _bar(self.scr, ty, bx, max(4, bar_w), frac, 'temp')
            _s(self.scr, ty, bx + max(4, bar_w) + 1, f"{temp:3d}\u00b0C",
               curses.color_pair(tc) | curses.A_BOLD)

        return row + ph

    def _draw_gpu_panel(self, row, x, w, max_h):
        """Every NVIDIA GPU: a full panel each, or one compact panel if short of rows."""
        gpus = self.sensors.gpus
        if not gpus:
            if self.caps.has_nvidia:
                return self._draw_placeholder(row, x, w, "GPU", "nvidia-smi unavailable")
            return row
        full = sum(self._gpu_height(g) for g in gpus)
        # With several cards, leave room for memory and disk below them
        if len(gpus) > 1 and row + full + 9 > max_h - 4:
            return self._draw_gpus_compact(row, x, w, max_h, gpus)
        for gpu in gpus:
            row = self._draw_one_gpu(row, x, w, max_h, gpu)
        return row

    def _draw_gpus_compact(self, row, x, w, max_h, gpus):
        """Two lines per GPU: load, power and temperature, then VRAM."""
        shown = gpus[:max(0, (max_h - 4 - row - 2) // 2)]
        if not shown:
            return row
        title = "GPUs" if len(shown) == len(gpus) else f"GPUs ({len(shown)} of {len(gpus)})"
        _box(self.scr, row, x, 2 * len(shown) + 2, w, title)
        bx, bar_w = x + BAR_COL, max(4, w - BAR_COL - 8)
        y = row + 1
        for gpu in shown:
            _s(self.scr, y, x + 2, gpu.label[:11], curses.color_pair(C_GPU) | curses.A_BOLD)
            _s(self.scr, y, bx, f"{gpu.util_pct:3d}%  {gpu.power_w:.0f}W  {gpu.temp_c}\u00b0C"
               [:max(0, w - BAR_COL - 1)], curses.color_pair(C_GPU))
            _s(self.scr, y + 1, x + 2, "VRAM", curses.color_pair(C_DIM))
            _bar(self.scr, y + 1, bx, bar_w,
                 self._ease(f"gpu_vram{gpu.index}", gpu.vram_used_pct / 100.0), 'fan')
            _s(self.scr, y + 1, bx + bar_w + 1,
               f"{gpu.vram_used_mb / 1024:.0f}/{gpu.vram_total_mb / 1024:.0f}G",
               curses.color_pair(C_FMID) | curses.A_BOLD)
            y += 2
        return y + 1

    def _gpu_height(self, gpu):
        # name + util + power + vram + clocks = 5 content rows + 2 border
        return 7 + (len(self.sensors.hist_gpu_usage.get(gpu.index, ())) > 2)

    def _draw_one_gpu(self, row, x, w, max_h, gpu):
        """One GPU — load, power, VRAM, clocks, sparkline."""
        if row + 6 > max_h - 4:
            return row

        ph = self._gpu_height(gpu)
        has_spark = ph > 7
        _box(self.scr, row, x, ph, w,
             "GPU" if len(self.sensors.gpus) == 1 else f"GPU {gpu.index}")
        y = row + 1
        bx = x + BAR_COL
        bar_w = w - BAR_COL - 8

        # Name
        name = gpu.name
        for rm in ("NVIDIA ", "GeForce "):
            name = name.replace(rm, "")
        _s(self.scr, y, x + 2, name[:w-4], curses.color_pair(C_GPU) | curses.A_BOLD)
        y += 1

        # Utilization
        frac = self._ease(f"gpu_util{gpu.index}", gpu.util_pct / 100.0)
        _s(self.scr, y, x + 2, "Util", curses.color_pair(C_DIM))
        _bar(self.scr, y, bx, max(4, bar_w), frac, 'temp')
        _s(self.scr, y, bx + max(4, bar_w) + 1, f"{gpu.util_pct:3d}%",
           curses.color_pair(C_GPU) | curses.A_BOLD)
        y += 1

        # Power
        max_power = gpu.power_limit_w or 575.0
        pfrac = self._ease(f"gpu_pwr{gpu.index}", min(1.0, gpu.power_w / max_power))
        _s(self.scr, y, x + 2, "Pwr ", curses.color_pair(C_DIM))
        _bar(self.scr, y, bx, max(4, bar_w), pfrac, 'temp')
        _s(self.scr, y, bx + max(4, bar_w) + 1, f"{gpu.power_w:5.0f}W",
           curses.color_pair(C_WARM) | curses.A_BOLD)
        y += 1

        # VRAM
        vfrac = self._ease(f"gpu_vram{gpu.index}", gpu.vram_used_pct / 100.0)
        used_gb = gpu.vram_used_mb / 1024
        total_gb = gpu.vram_total_mb / 1024
        _s(self.scr, y, x + 2, "VRAM", curses.color_pair(C_DIM))
        _bar(self.scr, y, bx, max(4, bar_w), vfrac, 'fan')
        vram_s = f"{used_gb:.0f}/{total_gb:.0f}G"
        _s(self.scr, y, bx + max(4, bar_w) + 1, vram_s,
           curses.color_pair(C_FMID) | curses.A_BOLD)
        y += 1

        # Clocks + pstate + driver
        clk_s = f"Core {gpu.clock_core_mhz}  Mem {gpu.clock_mem_mhz}  {gpu.pstate}"
        if gpu.driver_version:
            clk_s += f"  drv {gpu.driver_version}"
        _s(self.scr, y, x + 2, clk_s[:w-4], curses.color_pair(C_DIM))
        y += 1

        # GPU usage sparkline
        if has_spark:
            sk_w = w - BAR_COL - 2
            if sk_w > 8:
                _s(self.scr, y, x + 2, "use ", curses.color_pair(C_DIM) | curses.A_DIM)
                _spark(self.scr, y, bx, sk_w,
                       self.sensors.hist_gpu_usage[gpu.index], 100)

        return row + ph

    def _draw_mem_panel(self, row, x, w, max_h):
        """Memory usage — RAM + Swap + cache breakdown + sparkline."""
        mem = self.sensors.memory
        if not mem:
            return row

        has_spark = len(self.sensors.hist_mem_pct) > 2
        ph = 5 + (1 if has_spark else 0)
        if row + ph > max_h - 4:
            return row

        _box(self.scr, row, x, ph, w, "Memory")
        bx = x + BAR_COL
        bar_w = w - BAR_COL - 8
        y = row + 1

        # RAM
        frac = self._ease("mem_ram", mem.used_pct / 100.0)
        used_gb = mem.used_kb / 1048576
        total_gb = mem.total_kb / 1048576
        _s(self.scr, y, x + 2, "RAM ", curses.color_pair(C_DIM))
        _bar(self.scr, y, bx, max(4, bar_w), frac, 'temp')
        ram_s = f"{used_gb:.0f}/{total_gb:.0f}G"
        mc = C_COOL if mem.used_pct < 60 else C_WARM if mem.used_pct < 85 else C_HOT
        _s(self.scr, y, bx + max(4, bar_w) + 1, ram_s,
           curses.color_pair(mc) | curses.A_BOLD)
        y += 1

        # Swap
        if mem.swap_total_kb > 0:
            sfrac = self._ease("mem_swap", mem.swap_used_pct / 100.0)
            sused_gb = mem.swap_used_kb / 1048576
            stotal_gb = mem.swap_total_kb / 1048576
            _s(self.scr, y, x + 2, "Swap", curses.color_pair(C_DIM))
            _bar(self.scr, y, bx, max(4, bar_w), sfrac, 'fan')
            swap_s = f"{sused_gb:.1f}/{stotal_gb:.0f}G"
            sc = C_COOL if mem.swap_used_pct < 30 else C_WARN if mem.swap_used_pct < 60 else C_HOT
            _s(self.scr, y, bx + max(4, bar_w) + 1, swap_s,
               curses.color_pair(sc) | curses.A_BOLD)
        y += 1

        # Cache + Buffers + Dirty breakdown
        cached_gb = mem.cached_kb / 1048576
        buf_gb = mem.buffers_kb / 1048576
        shared_gb = mem.shared_kb / 1048576
        detail = f"Cache {cached_gb:.1f}G  Buf {buf_gb:.1f}G  Shm {shared_gb:.1f}G"
        if mem.dirty_kb > 1024:
            dirty_mb = mem.dirty_kb / 1024
            detail += f"  Dirty {dirty_mb:.0f}M"
        _s(self.scr, y, x + 2, detail[:w-4], curses.color_pair(C_DIM) | curses.A_DIM)
        y += 1

        # Memory sparkline
        if has_spark:
            sk_w = w - BAR_COL - 2
            _s(self.scr, y, x + 2, "use ", curses.color_pair(C_DIM) | curses.A_DIM)
            _spark(self.scr, y, bx, sk_w, self.sensors.hist_mem_pct, 100)

        return row + ph

    def _draw_net_panel(self, row, x, w, max_h):
        """Network interfaces — RX/TX rates + sparkline."""
        ifaces = self.sensors.net_interfaces
        if not ifaces:
            return row

        has_spark = len(self.sensors.hist_net_rx) > 2
        ph = len(ifaces) + 2 + (1 if has_spark else 0)
        if row + ph > max_h - 4:
            return row

        _box(self.scr, row, x, ph, w, "Network")

        for i, ni in enumerate(ifaces):
            ny = row + 1 + i
            rx_s = format_rate(ni.rx_bytes_sec)
            tx_s = format_rate(ni.tx_bytes_sec)
            name = ni.name[:10]
            _s(self.scr, ny, x + 2, f"{name:<10}", curses.color_pair(C_DIM))
            _s(self.scr, ny, x + 13, "\u25bc", curses.color_pair(C_NET_RX))
            _s(self.scr, ny, x + 14, f"{rx_s:>9}", curses.color_pair(C_NET_RX))
            _s(self.scr, ny, x + 24, " \u25b2", curses.color_pair(C_NET_TX))
            _s(self.scr, ny, x + 26, f"{tx_s:>9}", curses.color_pair(C_NET_TX))

        # Combined throughput sparkline
        if has_spark:
            sy = row + 1 + len(ifaces)
            bx = x + BAR_COL
            sk_w = w - BAR_COL - 2
            if sk_w > 8:
                _s(self.scr, sy, x + 2, "rx ", curses.color_pair(C_NET_RX) | curses.A_DIM)
                # Scale to max seen value
                max_rx = max(self.sensors.hist_net_rx) if self.sensors.hist_net_rx else 1
                max_rx = max(max_rx, 1024)  # at least 1KB
                _spark(self.scr, sy, bx, sk_w, self.sensors.hist_net_rx, max_rx)

        return row + ph

    def _draw_disk_panel(self, row, x, w, max_h):
        """Disk usage bars + I/O rates + temps."""
        disks = self.sensors.disks
        if not disks:
            return row
        # Limit to 4 disks
        disks = disks[:4]
        dio = self.sensors.disk_io

        has_io = dio and (dio.read_bytes_sec > 0 or dio.write_bytes_sec > 0
                          or len(self.sensors.hist_disk_read) > 2)
        ph = len(disks) + 2 + (1 if has_io else 0)
        if row + ph > max_h - 4:
            return row

        _box(self.scr, row, x, ph, w, "Disk")

        bx = x + BAR_COL
        bar_w = w - BAR_COL - 10
        for i, d in enumerate(disks):
            dy = row + 1 + i
            frac = self._ease(f"disk_{d.mount}", d.used_pct / 100.0)
            mount = d.mount if len(d.mount) <= 6 else d.mount[:6]
            _s(self.scr, dy, x + 2, f"{mount:<6}", curses.color_pair(C_DIM))
            dc = C_COOL if d.used_pct < 70 else C_WARM if d.used_pct < 90 else C_HOT
            _bar(self.scr, dy, bx, max(4, bar_w), frac, 'temp')
            size_s = f"{d.used_gb:.0f}/{d.total_gb:.0f}G"
            _s(self.scr, dy, bx + max(4, bar_w) + 1, size_s,
               curses.color_pair(dc) | curses.A_BOLD)
            # NVMe temp inline after size
            if d.temp_c > 0:
                tx = bx + max(4, bar_w) + 1 + len(size_s) + 1
                ttc = C_COOL if d.temp_c < 45 else C_WARM if d.temp_c < 65 else C_HOT
                _s(self.scr, dy, tx, f"{d.temp_c}\u00b0",
                   curses.color_pair(ttc))

        # I/O rates
        if has_io:
            iy = row + 1 + len(disks)
            _s(self.scr, iy, x + 2, "I/O ", curses.color_pair(C_DIM))
            rd_s = format_rate(dio.read_bytes_sec)
            wr_s = format_rate(dio.write_bytes_sec)
            _s(self.scr, iy, bx, f"R:", curses.color_pair(C_NET_RX) | curses.A_DIM)
            _s(self.scr, iy, bx + 2, f"{rd_s:<10}",
               curses.color_pair(C_NET_RX))
            _s(self.scr, iy, bx + 12, f"W:", curses.color_pair(C_NET_TX) | curses.A_DIM)
            _s(self.scr, iy, bx + 14, wr_s,
               curses.color_pair(C_NET_TX))

        return row + ph

    def _draw_battery_panel(self, row, x, w, max_h):
        """Battery panel — only shown when battery is present (laptops)."""
        bat = self.sensors.battery
        if not bat:
            return row
        if row + 3 > max_h - 4:
            return row

        ph = 3
        _box(self.scr, row, x, ph, w, "Battery")
        bx = x + BAR_COL
        bar_w = w - BAR_COL - 8
        y = row + 1

        frac = self._ease("bat_cap", bat.capacity_pct / 100.0)
        bc = C_HOT if bat.capacity_pct < 15 else C_WARN if bat.capacity_pct < 30 else C_COOL
        status_icon = "\u26a1" if bat.status == "Charging" else "\u2193" if bat.status == "Discharging" else "\u2713"
        _s(self.scr, y, x + 2, f"{status_icon} {bat.status[:6]}", curses.color_pair(C_DIM))
        _bar(self.scr, y, bx, max(4, bar_w), frac, 'fan')
        suf = f"{bat.capacity_pct:3d}%"
        if bat.power_w > 0:
            suf += f" {bat.power_w:.0f}W"
        _s(self.scr, y, bx + max(4, bar_w) + 1, suf[:8],
           curses.color_pair(bc) | curses.A_BOLD)

        return row + ph

    def _draw_gameservers_panel(self, row, x, w, max_h):
        """Compact fleet summary — one line per hosted game server."""
        snap = self.games.snapshot()
        if not snap:
            return row

        avail = (max_h - 4) - row
        # box borders (2) + summary line (1)
        content_max = avail - 3
        if content_max < 1 or w < 30:
            return row

        shown = snap
        truncated = 0
        if len(snap) > content_max:
            shown = snap[:content_max - 1]
            truncated = len(snap) - len(shown)

        ph = len(shown) + 3 + (1 if truncated else 0)
        _box(self.scr, row, x, ph, w, "Game Servers")

        up, total, players, bots = self.games.totals()
        sy = row + 1
        _s(self.scr, sy, x + 2, f"{up}/{total} up",
           curses.color_pair(C_ACTIVE if up == total else C_WARN)
           | curses.A_BOLD)
        detail = f"{players} playing" if players else "empty"
        if bots:
            detail += f" ({bots} bot)"
        ux = x + 2 + len(f"{up}/{total} up")
        _s(self.scr, sy, ux, " · ", curses.color_pair(C_DIM))
        _s(self.scr, sy, ux + 3, detail,
           curses.color_pair(C_TITLE if players else C_DIM))

        cnt_w = 7
        name_w = max(8, min(18, (w - 6 - cnt_w) // 2))
        map_w = max(4, w - 4 - name_w - cnt_w - 1)

        for i, (sd, st) in enumerate(shown):
            gy = row + 2 + i
            dot_col = C_ACTIVE if st.up else C_ALERT
            _s(self.scr, gy, x + 2, "●", curses.color_pair(dot_col))
            _s(self.scr, gy, x + 4, f"{_trunc(sd.label, name_w):<{name_w}}",
               curses.color_pair(C_DIM))
            mx_ = x + 4 + name_w + 1
            if st.up:
                _s(self.scr, gy, mx_, f"{_trunc(st.map, map_w):<{map_w}}",
                   curses.color_pair(C_SPARK))
                cnt = f"{st.players}/{st.max_players}"
                pc = C_ACTIVE if st.players else C_DIM
                _s(self.scr, gy, x + w - len(cnt) - 2, cnt,
                   curses.color_pair(pc) | (curses.A_BOLD if st.players else 0))
            else:
                _s(self.scr, gy, mx_, (st.error or "down")[:map_w],
                   curses.color_pair(C_ALERT))

        if truncated:
            _s(self.scr, row + 2 + len(shown), x + 4,
               f"+{truncated} more — press g",
               curses.color_pair(C_DIM) | curses.A_DIM)

        return row + ph

    # ── Full-screen game server view (key: g) ────────────────────

    def _games_render_items(self, snap):
        """Flatten the fleet into scrollable render rows."""
        items = []
        for sd, st in snap:
            items.append(("srv", sd, st, None))
            if not st.up:
                continue
            if st.player_list:
                items.append(("hdr", sd, st, None))
                for p in st.player_list:
                    items.append(("plr", sd, st, p))
            elif not st.players_known and st.players:
                # Tribes 2 reports a population but never a roster
                items.append(("note", sd, st,
                              f"{st.players} connected — this engine "
                              "reports no player list"))
        return items

    def _draw_games_page(self, row, mx, fw, max_h):
        """Full-screen live view of every hosted server and its players."""
        snap = self.games.snapshot()
        body_h = (max_h - 2) - row
        if body_h < 4:
            return row

        if not snap:
            msg = ("scanning for game servers…"
                   if not self.games.first_pass_done
                   else "no game servers responding on this host")
            _box(self.scr, row, mx, 3, fw, "Game Servers")
            _s(self.scr, row + 1, mx + 2, msg,
               curses.color_pair(C_DIM) | curses.A_DIM)
            return row + 3

        up, total, players, bots = self.games.totals()
        title = f"Game Servers — {up}/{total} up · {players} playing"
        if bots:
            title += f" ({players - bots} human · {bots} bot)"

        items = self._games_render_items(snap)
        inner = body_h - 2
        max_scroll = max(0, len(items) - inner)
        self.games_scroll = min(self.games_scroll, max_scroll)
        window = items[self.games_scroll:self.games_scroll + inner]

        _box(self.scr, row, mx, body_h, fw, title)

        # Column geometry, scaled to terminal width. Widest first to drop:
        # the advertised hostname, then the mod/mode pair.
        lbl_w = 17 if fw >= 100 else 14
        host_w = 30 if fw >= 130 else (22 if fw >= 116 else 0)
        mode_w = 24 if fw >= 96 else (18 if fw >= 86 else 0)
        map_w = 16 if fw >= 80 else 12
        cols = (lbl_w, host_w, mode_w, map_w)

        for i, item in enumerate(window):
            y = row + 1 + i
            kind, sd, st, extra = item
            if kind == "srv":
                self._draw_games_server_row(y, mx, fw, sd, st, cols)
            elif kind == "hdr":
                _s(self.scr, y, mx + 6,
                   f"{'player':<24}{'score':>6}  {'ping':>5}  {'time':>7}",
                   curses.color_pair(C_DIM) | curses.A_DIM)
            elif kind == "plr":
                self._draw_games_player_row(y, mx, fw, extra)
            elif kind == "note":
                _s(self.scr, y, mx + 6, str(extra),
                   curses.color_pair(C_DIM) | curses.A_DIM)

        if max_scroll:
            hint = f" {self.games_scroll + 1}-{self.games_scroll + len(window)}/{len(items)} ↑↓ "
            _s(self.scr, row + body_h - 1, mx + fw - len(hint) - 3, hint,
               curses.color_pair(C_DIM))

        return row + body_h

    def _draw_games_server_row(self, y, mx, fw, sd, st, cols):
        """One server headline: identity, mod/mode, map, population, port."""
        lbl_w, host_w, mode_w, map_w = cols
        dot_col = C_ACTIVE if st.up else C_ALERT
        _s(self.scr, y, mx + 2, "●", curses.color_pair(dot_col))

        # The unit label, not the engine's game string: it is what tells the
        # two CS 1.6 servers (vanilla vs no-blood) apart.
        _s(self.scr, y, mx + 4, f"{_trunc(sd.label, lbl_w):<{lbl_w}}",
           curses.color_pair(C_TITLE) | curses.A_BOLD)
        cx = mx + 4 + lbl_w + 1

        if not st.up:
            msg = st.error or "not responding"
            if st.last_ok:
                msg += f" — last seen {format_duration(time.time() - st.last_ok)} ago"
            _s(self.scr, y, cx, msg[:fw - (cx - mx) - 2],
               curses.color_pair(C_ALERT))
            return

        if host_w:
            # Hostname as advertised to the server browser
            _s(self.scr, y, cx, f"{_trunc(st.name, host_w):<{host_w}}",
               curses.color_pair(C_DIM))
            cx += host_w + 1

        if mode_w:
            # A2S carries no game mode, so the game description fills that slot
            bits = [b for b in (st.mod, st.mode or st.game) if b]
            _s(self.scr, y, cx, f"{_trunc(' · '.join(bits), mode_w):<{mode_w}}",
               curses.color_pair(C_DIM))
            cx += mode_w + 1

        _s(self.scr, y, cx, f"{st.map[:map_w]:<{map_w}}",
           curses.color_pair(C_SPARK))
        cx += map_w + 1

        cnt = f"{st.players}/{st.max_players}"
        pc = C_ACTIVE if st.players else C_DIM
        _s(self.scr, y, cx, f"{cnt:>6}",
           curses.color_pair(pc) | (curses.A_BOLD if st.players else 0))
        cx += 7

        # Population bar — how full the server is
        bar_w = 8
        if st.max_players and cx + bar_w < mx + fw - 22:
            _bar(self.scr, y, cx, bar_w, st.players / st.max_players, 'fan')
            cx += bar_w + 1

        # Right side: connect port, proxy health, query latency
        tail = f":{sd.game_port or sd.port}"
        if sd.proxy_port:
            tail += f" →{sd.proxy_port}" if sd.proxy_up else f" ✗{sd.proxy_port}"
        tail += f"  {st.rtt_ms:4.0f}ms"
        tx = mx + fw - len(tail) - 2
        if tx > cx:
            col = C_DIM if (not sd.proxy_port or sd.proxy_up) else C_WARN
            _s(self.scr, y, tx, tail, curses.color_pair(col))

    def _draw_games_player_row(self, y, mx, fw, p):
        """One connected player: name, score, ping, connected time."""
        name = p.name if p.name else "(unnamed)"
        _s(self.scr, y, mx + 6, f"{_trunc(name, 24):<24}",
           curses.color_pair(C_ACTIVE))

        _s(self.scr, y, mx + 30, f"{p.score:>6}",
           curses.color_pair(C_TITLE) | curses.A_BOLD)

        # A protocol that does not carry the field reports -1 — show that
        # honestly rather than printing a zero the server never sent.
        if p.ping < 0:
            ping_s, pcol = "  —", C_DIM
        elif p.ping == 0:
            ping_s, pcol = "  bot", C_DIM
        else:
            ping_s = f"{p.ping:>3}ms"
            pcol = C_COOL if p.ping < 60 else C_WARM if p.ping < 150 else C_HOT
        _s(self.scr, y, mx + 38, f"{ping_s:>5}", curses.color_pair(pcol))

        time_s = format_duration(p.time_s) if p.time_s >= 0 else "—"
        _s(self.scr, y, mx + 45, f"{time_s:>7}", curses.color_pair(C_DIM))

        if p.team:
            _s(self.scr, y, mx + 54, p.team[:12], curses.color_pair(C_SPARK))

    # ── Fleet host status (retro-agent login-screen collector) ───

    _SEG_FLAGS = {"": 0, "b": curses.A_BOLD, "d": curses.A_DIM}

    def _draw_segments(self, y, x, width, segs):
        """Draw a row of (text, colour, flags) segments, clipped to width."""
        cx, end = x, x + width
        for text, col, flags in segs:
            if not text:
                continue
            room = end - cx
            if room <= 0:
                break
            if len(text) > room:
                text = _trunc(text, room)
            _s(self.scr, y, cx, text,
               curses.color_pair(col) | self._SEG_FLAGS.get(flags, 0))
            cx += len(text)

    def _host_title_suffix(self):
        if self.host.stale():
            return f" · stale {hoststate.age(self.host.age_sec())}"
        return ""

    def _draw_host_summary_panel(self, row, x, w, max_h):
        """Compact fleet-host summary — one line per login-wall section."""
        if not self.host.active or w < 30:
            return row
        return self._draw_summary_panel(
            row, x, w, max_h, hoststate.summary(self.host),
            "Fleet Host" + self._host_title_suffix(), "f")

    def _draw_duties_panel(self, row, x, w, max_h):
        """Local AI work and this machine's services, one or two lines each."""
        if w < 30:
            return row
        return self._draw_summary_panel(
            row, x, w, max_h, duties_mod.summary(self.duties.snapshot()),
            "AI Work & Duties", "a")

    def _draw_summary_panel(self, row, x, w, max_h, rows, title, key):
        if not rows:
            return row
        avail = (max_h - 4) - row
        if avail < 4:
            return row
        shown = rows[:avail - 2]
        ph = len(shown) + 2
        _box(self.scr, row, x, ph, w, title)
        for i, segs in enumerate(shown):
            self._draw_segments(row + 1 + i, x + 2, w - 4, segs)
        if len(shown) < len(rows) or w >= 44:
            hint = f" {key}: details "
            _s(self.scr, row + ph - 1, x + w - len(hint) - 2, hint,
               curses.color_pair(C_DIM) | curses.A_DIM)
        return row + ph

    def _draw_host_page(self, row, mx, fw, max_h):
        """Full-screen view of every panel on the fleet login wall."""
        return self._draw_panels_page(
            row, mx, fw, max_h, hoststate.build_all(self.host), "Fleet Host",
            self.host.error or "no host status published")

    def _draw_panels_page(self, row, mx, fw, max_h, panels, name, empty):
        """Full-screen, scrollable (title, rows) panels in columns."""
        body_h = (max_h - 2) - row
        if body_h < 4:
            return row
        if not panels:
            _box(self.scr, row, mx, 3, fw, name)
            _s(self.scr, row + 1, mx + 2, empty,
               curses.color_pair(C_DIM) | curses.A_DIM)
            return row + 3

        # Masonry: each panel drops into the currently shortest column, so a
        # tall panel (fleet, watchdog) does not leave a hole beside it.
        ncols = max(1, min(3, fw // 62))
        col_w = fw // ncols
        heights = [0] * ncols
        placed = []
        for title, rows in panels:
            c = heights.index(min(heights))
            placed.append((c, heights[c], title, rows))
            heights[c] += len(rows) + 2

        total = max(heights)
        max_scroll = max(0, total - body_h)
        self.host_scroll = min(self.host_scroll, max_scroll)
        off = self.host_scroll
        top, bottom = row, row + body_h

        b = curses.color_pair(C_BORDER)
        for c, vy, title, rows in placed:
            x = mx + c * col_w
            w = col_w if c < ncols - 1 else fw - c * col_w
            ph = len(rows) + 2
            for i in range(ph):
                y = row + vy + i - off
                if y < top or y >= bottom:
                    continue
                if i == 0:
                    _s(self.scr, y, x, "\u256d" + "\u2500" * (w - 2) + "\u256e", b)
                    if title:
                        _s(self.scr, y, x + 2, f" {_trunc(title, w - 6)} ",
                           curses.color_pair(C_TITLE) | curses.A_BOLD)
                elif i == ph - 1:
                    _s(self.scr, y, x, "\u2570" + "\u2500" * (w - 2) + "\u256f", b)
                else:
                    _s(self.scr, y, x, "\u2502", b)
                    _s(self.scr, y, x + w - 1, "\u2502", b)
                    self._draw_segments(y, x + 2, w - 4, rows[i - 1])

        if max_scroll:
            hint = f" {off + 1}-{min(total, off + body_h)}/{total} \u2191\u2193 "
            _s(self.scr, bottom - 1, mx + fw - len(hint) - 3, hint,
               curses.color_pair(C_DIM))
        return bottom

    def _draw_placeholder(self, row, x, w, title, msg):
        """Draw a minimal placeholder panel for unavailable data."""
        _box(self.scr, row, x, 3, w, title)
        _s(self.scr, row + 1, x + 2, f"[{msg}]",
           curses.color_pair(C_DIM) | curses.A_DIM)
        return row + 3

    def _draw_curves(self, row, x, fw, max_h):
        """Draw fan curves: EC curves + Aggressive + Max."""
        # Build list of all displayable curves
        lines = []  # (name, points_str, is_active, ec_curve_idx)

        # EC curves (Balanced, Quiet, Performance)
        for ci, curve in enumerate(self._curves):
            is_act = (self.fan.profile == PROFILE_NONE
                      and ci == self._active_curve)
            pts = []
            for pi in range(curve.npoints):
                pts.append(f"{curve.temps[pi]}\u2192{curve.rpms[pi]}")
            lines.append((curve.name, pts, is_act, ci))

        # Aggressive curve
        from .fan import AGGRESSIVE_CURVE
        agg_active = self.fan.profile == PROFILE_AGGRESSIVE
        agg_pts = [f"{t}\u2192{d}%" for t, d, _ in AGGRESSIVE_CURVE]
        lines.append(("Aggressive", agg_pts, agg_active, -1))

        # Max
        max_active = self.fan.fan_max
        lines.append(("Max", ["100%"], max_active, -1))

        if not lines:
            return row
        cv_h = len(lines) + 2
        if row + cv_h + 6 >= max_h:
            return row

        _box(self.scr, row, x, cv_h, fw, "Fan Curves")
        for li, (name, pts, is_act, ec_idx) in enumerate(lines):
            cy = row + 1 + li
            is_ed = ec_idx >= 0 and ec_idx == self.selected_curve and self.edit_mode

            # Name: green+bold when active, dim otherwise
            if is_act:
                name_attr = curses.color_pair(C_ACTIVE) | curses.A_BOLD
            else:
                name_attr = curses.color_pair(C_DIM)
            _s(self.scr, cy, x + 2, f"{name:<12}", name_attr)

            # Points
            px = x + 15
            col = C_CURVE if is_act else C_DIM
            for pi, pt in enumerate(pts):
                if is_ed and pi == self.selected_point:
                    _s(self.scr, cy, px, f"[{pt}]",
                       curses.color_pair(C_ALERT) | curses.A_BOLD
                       | curses.A_REVERSE)
                    px += len(pt) + 3
                else:
                    _s(self.scr, cy, px, pt, curses.color_pair(col))
                    px += len(pt) + 2

        return row + cv_h

    def _draw_controls(self, row, x, fw, max_h):
        """Draw single-line controls legend."""
        if row >= max_h - 1:
            return row

        cx = x + 1
        has_wmi = self.fan._has_wmi
        items = []
        if self.view == "games":
            items += [("↑↓", "Scroll"), ("g", "Dashboard")]
        elif self.view == "host":
            items += [("↑↓", "Scroll"), ("f", "Dashboard")]
        elif self.view == "duties":
            items += [("↑↓", "Scroll"), ("a", "Dashboard")]
        elif not self.monitor_only:
            if has_wmi:
                items += [("1", "Bal"), ("2", "Qt"), ("3", "Perf")]
            if self.direct_fans and not self.edit_mode:
                items += [("\u2191\u2193", "Fan"), ("Space", "Max/Auto"),
                          ("\u2190\u2192", "Speed")]
                if any(f.is_gpu for f in self.direct_fans):
                    items.append(("n", "GPUs"))
            if self.fan.can_control:
                items += [("4", "Max"), ("5", "Aggro")]
            elif self.direct_fans:
                items.append(("4", "All"))
            if self._curves:
                items += [("6", "Edit"), ("7", "-"), ("8", "+")]
        if self.games.active and self.view != "games":
            items.append(("g", "Servers"))
        if self.host.active and self.view != "host":
            items.append(("f", "Fleet"))
        if self.duties.active and self.view != "duties":
            items.append(("a", "AI work"))
        items.append(("q", "Quit"))
        for key, desc in items:
            _s(self.scr, row, cx, key,
               curses.color_pair(C_KEY) | curses.A_BOLD)
            cx += len(key)
            _s(self.scr, row, cx, f"{desc} ", curses.color_pair(C_DIM))
            cx += len(desc) + 1

        return row + 1

    def _draw_status(self, row, x, fw, max_h):
        """Draw the status bar + warnings."""
        if row >= max_h - 1:
            return row

        # Status message
        if self.status_msg and (time.time() - self.status_time) < 5:
            _s(self.scr, row, x + 1, "\u25cf ",
               curses.color_pair(C_ACTIVE) | curses.A_BOLD)
            _s(self.scr, row, x + 3, self.status_msg,
               curses.color_pair(C_ACTIVE))
            row += 1

        # Warnings
        for warn in self.caps.warnings[:2]:
            if row >= max_h - 1:
                break
            _s(self.scr, row, x + 1, "\u26a0 ", curses.color_pair(C_WARN) | curses.A_BOLD)
            _s(self.scr, row, x + 3, warn[:fw - 4], curses.color_pair(C_WARN))
            row += 1

        return row

    def run(self):
        """Main event loop."""
        self.scr.nodelay(True)
        self.scr.timeout(100)   # 10fps for smooth animation
        curses.curs_set(0)
        init_colors()
        self.games.start()
        self.duties.start()

        last_read = 0
        while self.running:
            now = time.time()
            if now - last_read >= 1.0:
                self.refresh_data()
                last_read = now
            self.draw()
            key = self.scr.getch()
            if key != -1:
                self.handle_input(key)
                while True:
                    k2 = self.scr.getch()
                    if k2 == -1:
                        break
                    self.handle_input(k2)

        self.games.stop()
        self.duties.stop()
