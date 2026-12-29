"""Runs against a simulated chip; never opens /dev/port. python3 -m unittest discover tests"""
import contextlib, io, os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from omenfan import gigabyte as g

BOARD = g.BOARDS["Z370 AORUS Gaming 5-CF"]


class FakeChip:
    def __init__(self):
        self.r = {i: 0 for i in range(256)}
        self.r.update({0x00: 0x13, 0x58: 0x90, 0x15: 0x82, 0x63: 0x50, 0x0D: 0x2A, 0x18: 0x02,
                       0xA7: 0x83, 0xA3: 0x40})
        self.index, self.writes, self.ports = 0, [], set()
        self.stop_on_manual = self.fight = False
        self.drop = 0

    def out(self, port, data):
        self.ports.update(range(port, port + len(data)))
        self.index = data[0]
        if len(data) == 2:
            self.writes.append(tuple(data))
            if self.drop:
                self.drop -= 1
                return
            self.r[data[0]] = data[1]
            if self.fight and data[0] == 0x63:
                self.r[0x15] |= 0x80
            if self.stop_on_manual and data[0] == 0x63:
                self.r[0x0D] = self.r[0x18] = 0xFF

    def inb(self, port):
        self.ports.add(port)
        return self.r[self.index]


class Tests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.chip = FakeChip()
        self.fans = self.new()

    def new(self):
        return g.BoardFans(self.chip, BOARD, os.path.join(self.dir.name, "s.json"), sleep=lambda s: None)

    def test_rpm(self):
        self.assertEqual(self.fans.rpm(0), 1350000 // (0x22A * 2))
        self.assertEqual(self.fans.rpm(1), 0)

    def test_max_keeps_temperature_source_and_restores_exactly(self):
        self.fans.set_manual(0, 100)
        self.assertEqual((self.chip.r[0x15], self.chip.r[0x63]), (0x02, 0xFF))
        self.fans.set_manual(0, 60)             # must not overwrite the saved BIOS values
        self.assertTrue(self.new().restore(0))  # a separate run restores
        self.assertEqual((self.chip.r[0x15], self.chip.r[0x63]), (0x82, 0x50))
        self.assertFalse(self.new().restore(0))

    def test_only_expected_registers_and_ports(self):
        self.fans.check_chip()
        self.fans.set_manual(0, 100)
        self.fans.restore(0)
        self.assertEqual({r for r, _ in self.chip.writes}, {0x15, 0x63})
        self.assertEqual(self.chip.ports, {0xA45, 0xA46})   # never 0x2E / 0x4E

    def test_stopped_fan_is_given_back(self):
        self.chip.stop_on_manual = True
        with self.assertRaisesRegex(g.BoardFanError, "stopped; BIOS control restored"):
            self.fans.set_manual(0, 50)
        self.assertEqual(self.chip.r[0x15], 0x82)

    def test_firmware_taking_over_is_reported(self):
        self.chip.fight = True
        with self.assertRaisesRegex(g.BoardFanError, "took the fan back"):
            self.fans.set_manual(0, 100)

    def test_lost_write_is_retried(self):
        self.chip.drop = 1
        self.fans.set_manual(0, 100)
        self.assertEqual(self.chip.r[0x63], 0xFF)

    def test_refuses_low_speed_wrong_chip_and_other_bank(self):
        for pct in (0, 39, 101):
            with self.assertRaises(g.BoardFanError):
                self.fans.set_manual(0, pct)
        self.chip.r[0x06] = 0x20
        with self.assertRaisesRegex(g.BoardFanError, "bank"):
            self.fans.set_manual(0, 100)
        self.chip.r = {i: 0xFF for i in range(256)}
        with self.assertRaisesRegex(g.BoardFanError, "nothing was changed"):
            self.fans.check_chip()
        self.assertEqual(self.chip.writes, [])

    def test_board_match_is_exact(self):
        for vendor, name, ok in (("Gigabyte Technology Co., Ltd.", "Z370 AORUS Gaming 5-CF", True),
                                 ("Gigabyte Technology Co., Ltd.", "Z390 AORUS PRO-CF", False),
                                 ("HP", "8D2C", False)):
            for f, v in (("board_vendor", vendor), ("board_name", name)):
                with open(os.path.join(self.dir.name, f), "w") as h:
                    h.write(v + "\n")
            if ok:
                self.assertIs(g.find_board(self.dir.name), BOARD)
            else:
                with self.assertRaises(g.BoardFanError):
                    g.find_board(self.dir.name)

    def test_cli_all_skips_empty_headers(self):
        out = io.StringIO()
        args = mock.Mock(action="max", fan="all")
        with contextlib.redirect_stdout(out):
            self.assertEqual(g._run(self.fans, BOARD, args), 0)
        self.assertIn("SYS_FAN1: no fan detected, skipped", out.getvalue())
        self.assertEqual({r for r, _ in self.chip.writes}, {0x15, 0x63})


if __name__ == "__main__":
    unittest.main()
