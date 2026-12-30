"""Saved fan settings against a simulated chip and simulated GPUs. No hardware access."""
import os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from omenfan import detect, direct, gigabyte as g
from omenfan.gpufan import GpuFanError
from test_gigabyte import FakeChip


class FakeGpu:
    count, lo, hi = 2, 30, 100

    def __init__(self, name, uuid):
        self.name, self.uuid = name, uuid
        self.targets, self.manual, self.sets, self.broken = [30, 30], [False, False], 0, False

    def status(self):
        if self.broken:
            raise GpuFanError("GPU is lost")
        return {"pct": max(self.targets), "targets": list(self.targets),
                "manual": list(self.manual), "temp": 40}

    def clamp(self, pct):
        return max(self.lo, min(self.hi, pct))

    def set_manual(self, pct):
        self.sets += 1
        self.targets, self.manual = [self.clamp(pct)] * 2, [True, True]

    def set_auto(self):
        self.targets, self.manual = [30, 30], [False, False]


class Tests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        for f, v in (("board_vendor", "Gigabyte Technology Co., Ltd."),
                     ("board_name", "Z370 AORUS Gaming 5-CF")):
            with open(os.path.join(d.name, f), "w") as h:
                h.write(v)
        p = mock.patch.object(g, "LOCK_PATH", os.path.join(d.name, "lock"))
        p.start(); self.addCleanup(p.stop)
        self.chip = FakeChip()
        self.chip.close = lambda: None
        self.chip.r.update({0x17: 0x81, 0x73: 0x60, 0x0F: 0x50, 0x1A: 0x02})   # SYS_FAN2 spinning
        self.gpus = [FakeGpu("RTX 5090", "A"), FakeGpu("RTX 4080 SUPER", "B")]
        self.path = os.path.join(d.name, "settings.json")
        self.d = self.new()

    def new(self, root=True):
        nvml = lambda: mock.Mock(gpus=lambda: self.gpus)
        board = lambda io, b: g.BoardFans(io, b, os.path.join(self.dir, "s.json"), sleep=lambda s: None)
        return direct.DirectFans(self.path, self.dir, nvml, lambda: self.chip, board, root)

    def fan(self, key):
        return next(f for f in self.d.fans if f.key == key)

    def test_nothing_changes_without_settings(self):
        self.d.refresh()
        self.assertEqual((self.chip.writes, self.gpus[0].sets), ([], 0))

    def test_max_then_auto(self):
        keys = ("cpu", "sys2", "gpu:A", "gpu:B")
        self.d.set(dict.fromkeys(keys, 100))
        self.d.refresh()
        self.assertEqual((self.chip.r[0x63], self.chip.r[0x73], self.chip.r[0x7B]), (255, 255, 0))
        self.assertTrue(all(self.fan(k).pct == 100 and not self.fan(k).auto for k in keys))
        self.d.set(dict.fromkeys(keys, "auto"))
        self.d.refresh()
        self.assertEqual((self.chip.r[0x15], self.chip.r[0x63]), (0x82, 0x50))
        self.assertEqual((self.chip.r[0x17], self.chip.r[0x73]), (0x81, 0x60))
        self.assertFalse(any(self.gpus[0].manual))

    def test_reapplies_only_when_lost(self):
        self.d.set({"cpu": 100, "gpu:B": 100})
        self.d.refresh()
        n = len(self.chip.writes)
        self.d.refresh()
        self.assertEqual((len(self.chip.writes), self.gpus[1].sets), (n, 1))
        self.chip.r[0x15], self.chip.r[0x63] = 0x82, 0x50   # as after suspend
        self.gpus[1].set_auto()
        self.new().refresh()                                # e.g. the boot service
        self.assertEqual((self.chip.r[0x15], self.chip.r[0x63], self.gpus[1].targets), (2, 255, [100, 100]))

    def test_gives_up_on_a_misbehaving_board_fan(self):
        self.chip.stop_on_manual = True
        self.d.set({"cpu": 100, "gpu:A": 100})
        for _ in range(direct.MAX_TRIES):
            self.chip.r.update({0x0D: 0x2A, 0x18: 0x02})    # spins again under the BIOS
            self.d.refresh()
        n = len(self.chip.writes)
        self.d.refresh()
        self.assertEqual(len(self.chip.writes), n)
        self.assertIn("gave up", self.fan("cpu").error)
        self.assertEqual(self.gpus[0].targets, [100, 100])

    def test_dead_fan_is_reported(self):
        self.d.set({"sys1": 100})       # nothing connected
        self.d.refresh()
        self.assertIn("not spinning", self.fan("sys1").error)

    def test_lost_gpu_recovers_and_does_not_stop_the_board(self):
        self.d.set({"cpu": 100, "gpu:A": 100})
        self.d.refresh()
        self.gpus[0].broken = True
        self.d.refresh()
        self.assertIn("lost", self.fan("gpu:A").error)
        self.assertEqual(self.fan("cpu").error, "")
        self.gpus[0].broken = False
        self.d.refresh()
        self.assertEqual(self.fan("gpu:A").error, "")

    def test_without_root_nothing_is_written(self):
        self.d.set({"cpu": 100, "gpu:A": 100})
        d = self.new(root=False)
        d.refresh()
        self.assertEqual((self.chip.writes, self.gpus[0].sets), ([], 0))

    def test_bad_values_and_files(self):
        for value in (0, 39, 101, True, "fast", None):
            with self.assertRaises(g.BoardFanError):
                self.d.set({"cpu": value})
        with open(self.path, "w") as f:
            f.write("{broken")
        self.d.refresh()
        self.assertTrue(self.d.error)
        self.assertEqual(self.chip.writes, [])

    def test_names(self):
        fans = self.d.refresh()
        labels = lambda n: [f.label for f in direct.match(n, fans)]
        self.assertEqual(labels("4080"), ["RTX 4080 SUPER"])
        self.assertEqual(labels("sys2"), ["SYS_FAN2"])
        self.assertEqual(labels("408"), [])
        self.assertEqual(labels("all"), ["CPU_FAN", "SYS_FAN2", "RTX 5090", "RTX 4080 SUPER"])

    def test_root_on_this_board_never_probes_hp_or_superio(self):
        run = mock.Mock(return_value=mock.Mock(returncode=1, stdout=""))
        read = lambda p, default="": {"board_name": "Z370 AORUS Gaming 5-CF",
                                      "product_name": "Z370 AORUS Gaming 5"}.get(os.path.basename(p), default)
        with mock.patch.object(detect.os, "geteuid", return_value=0), \
             mock.patch.object(detect, "_read_file", read), \
             mock.patch.object(detect, "ECAccess") as mem, \
             mock.patch.object(detect, "ECPortIO") as ec, \
             mock.patch.object(detect, "try_load_acpi_call") as acpi, \
             mock.patch.object(detect, "discover_hwmon_fans", return_value=[]), \
             mock.patch.object(g, "find_board", return_value=g.BOARDS["Z370 AORUS Gaming 5-CF"]), \
             mock.patch.object(detect.subprocess, "run", run):
            caps = detect.detect()
        for probe in (mem, ec, acpi):
            probe.assert_not_called()
        self.assertNotIn("modprobe", [c.args[0][0] for c in run.call_args_list])
        self.assertEqual(caps.ec_method, "none")


if __name__ == "__main__":
    unittest.main()
