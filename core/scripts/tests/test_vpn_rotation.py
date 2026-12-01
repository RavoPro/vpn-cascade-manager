import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vpn_rotation import advance, base_order, tick, validate_settings


class RotationTests(unittest.TestCase):
    def test_cycle(self):
        order = ["a", "b", "c"]
        self.assertEqual(advance(order, 0), (["b", "c", "a"], 1))
        self.assertEqual(advance(order, 2), (order, 0))

    def test_auto_only(self):
        servers = {"a": {"auto": True, "priority": 2},
                   "b": {"auto": False, "priority": 1},
                   "c": {"auto": True, "priority": 3}}
        self.assertEqual(base_order(servers), ["a", "c"])

    def test_deadline(self):
        order = ["a", "b"]
        self.assertEqual(tick(order, 0, None, 100, 2, True, "AUTO"),
                         (order, 0, 7300))
        self.assertEqual(tick(order, 0, 7300, 7299, 2, True, "AUTO"),
                         (order, 0, 7300))
        self.assertEqual(tick(order, 0, 7300, 7300, 2, True, "AUTO"),
                         (["b", "a"], 1, 14500))

    def test_no_replay(self):
        self.assertEqual(tick(["a", "b", "c"], 0, 100, 100000, 2, True, "AUTO"),
                         (["b", "c", "a"], 1, 107200))

    def test_disabled_or_manual(self):
        for enabled, mode in [(False, "AUTO"), (True, "MANUAL"), (True, "OFF")]:
            self.assertEqual(tick(["a", "b"], 1, 100, 200, 2, enabled, mode),
                             (["a", "b"], 0, None))

    def test_invalid_interval(self):
        for value in [0, 169, True, 2.5, "2"]:
            with self.assertRaises(ValueError):
                validate_settings(True, value)


if __name__ == "__main__":
    unittest.main()
