"""nvidia-smi parsing for machines with several GPUs."""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from omenfan.sensors import _parse_gpus

LINE = "{}, NVIDIA GeForce {}, 28, 89, 5, 34.30, 575.00, 24000, 32607, 495, 405, P8, 620.85.02\n"


class Tests(unittest.TestCase):
    def test_every_gpu(self):
        a, b = _parse_gpus(LINE.format(0, "RTX 5090") + LINE.format(1, "RTX 4080 SUPER"))
        self.assertEqual((a.label, b.label, b.index), ("5090", "4080 SUPER", 1))
        self.assertEqual((a.power_limit_w, a.vram_total_mb, a.driver_version), (575.0, 32607, "620.85.02"))

    def test_identical_cards_get_distinct_labels(self):
        self.assertEqual([g.label for g in _parse_gpus(LINE.format(0, "RTX 3090") + LINE.format(1, "RTX 3090"))],
                         ["3090 #0", "3090 #1"])

    def test_missing_values_and_noise(self):
        g, = _parse_gpus("Unable to determine the device handle\n"
                         + LINE.format(0, "GTX 1070 Ti").replace("34.30", "[N/A]"))
        self.assertEqual((g.label, g.power_w), ("GTX 1070 Ti", 0.0))


if __name__ == "__main__":
    unittest.main()
