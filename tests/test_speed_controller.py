import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from speedview.controllers.speed_controller import SpeedController
from speedview.models.settings import Settings


class TestSpeedController(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def _make_controller(self, interval=1.0, selected_interface=None):
        settings = Settings(auto_load=False)
        settings.update_interval = interval
        settings.selected_interface = selected_interface
        ctrl = SpeedController(settings)
        ctrl.timer.stop()
        return ctrl

    def test_first_sample_is_baseline_only(self):
        ctrl = self._make_controller()
        emitted_speeds = []
        emitted_bytes = []
        ctrl.speed_updated.connect(lambda d, u: emitted_speeds.append((d, u)))
        ctrl.bytes_transferred.connect(lambda r, s: emitted_bytes.append((r, s)))

        sample = SimpleNamespace(bytes_recv=5_000_000, bytes_sent=1_000_000)
        with patch("speedview.controllers.speed_controller.psutil.net_io_counters", return_value=sample), \
             patch("speedview.controllers.speed_controller.time.monotonic", return_value=100.0):
            ctrl.update_speed()

        self.assertEqual(emitted_speeds, [])
        self.assertEqual(emitted_bytes, [])
        self.assertEqual(ctrl.prev_bytes_recv, 5_000_000)
        self.assertTrue(ctrl._has_baseline)
        ctrl.stop()

    def test_uses_monotonic_elapsed_time_for_delayed_timer(self):
        ctrl = self._make_controller(interval=1.0)
        emitted_speeds = []
        ctrl.speed_updated.connect(lambda d, u: emitted_speeds.append((d, u)))

        s1 = SimpleNamespace(bytes_recv=1_048_576, bytes_sent=524_288)
        # +4 MiB recv, +2 MiB sent over 4.0 actual seconds (despite update_interval=1.0)
        s2 = SimpleNamespace(bytes_recv=1_048_576 + 4 * 1024 * 1024, bytes_sent=524_288 + 2 * 1024 * 1024)

        with patch("speedview.controllers.speed_controller.psutil.net_io_counters", side_effect=[s1, s2]), \
             patch("speedview.controllers.speed_controller.time.monotonic", side_effect=[10.0, 14.0]):
            ctrl.update_speed()
            ctrl.update_speed()

        self.assertEqual(len(emitted_speeds), 1)
        dl_mbps, ul_mbps = emitted_speeds[0]
        # 4 MiB * 8 bits / 4.0s = 8.0 Mbps; 2 MiB * 8 / 4.0s = 4.0 Mbps
        self.assertAlmostEqual(dl_mbps, 8.0, places=3)
        self.assertAlmostEqual(ul_mbps, 4.0, places=3)
        ctrl.stop()

    def test_counter_reset_rebaselines_without_spike(self):
        ctrl = self._make_controller()
        emitted_speeds = []
        ctrl.speed_updated.connect(lambda d, u: emitted_speeds.append((d, u)))

        samples = [
            SimpleNamespace(bytes_recv=10_000_000, bytes_sent=5_000_000),
            SimpleNamespace(bytes_recv=1_000, bytes_sent=500),  # Counter reset / wrap
            SimpleNamespace(bytes_recv=1_000 + 1_048_576, bytes_sent=500),
        ]
        with patch("speedview.controllers.speed_controller.psutil.net_io_counters", side_effect=samples), \
             patch("speedview.controllers.speed_controller.time.monotonic", side_effect=[1.0, 2.0, 3.0]):
            ctrl.update_speed()
            ctrl.update_speed()
            ctrl.update_speed()

        self.assertEqual(len(emitted_speeds), 1)
        self.assertAlmostEqual(emitted_speeds[0][0], 8.0, places=3)
        ctrl.stop()

    def test_missing_selected_adapter_never_falls_back_to_aggregate(self):
        ctrl = self._make_controller(selected_interface="wlan0")
        emitted_speeds = []
        adapter_events = []
        ctrl.speed_updated.connect(lambda d, u: emitted_speeds.append((d, u)))
        ctrl.adapter_status.connect(lambda iface, avail: adapter_events.append((iface, avail)))

        pernic_present = {"wlan0": SimpleNamespace(bytes_recv=1000, bytes_sent=500)}
        pernic_missing = {"eth0": SimpleNamespace(bytes_recv=999_999_999, bytes_sent=999_999_999)}
        aggregate_should_not_be_used = SimpleNamespace(bytes_recv=888_888_888, bytes_sent=888_888_888)

        def _fake_counters(pernic=False):
            if not pernic:
                return aggregate_should_not_be_used
            return next_map

        next_map = pernic_present
        with patch("speedview.controllers.speed_controller.psutil.net_io_counters", side_effect=_fake_counters), \
             patch("speedview.controllers.speed_controller.time.monotonic", side_effect=[10.0, 11.0]):
            ctrl.update_speed()
            next_map = pernic_missing
            ctrl.update_speed()

        self.assertFalse(ctrl.last_adapter_available)
        self.assertEqual(ctrl.last_adapter_status, "unavailable")
        self.assertEqual(emitted_speeds, [(0.0, 0.0)])
        self.assertIn(("wlan0", False), adapter_events)
        self.assertEqual(ctrl.get_current_speeds(), (0.0, 0.0))
        ctrl.stop()

    def test_interface_switch_resets_baseline(self):
        ctrl = self._make_controller(selected_interface="eth0")
        emitted_speeds = []
        ctrl.speed_updated.connect(lambda d, u: emitted_speeds.append((d, u)))

        stats = {
            "eth0": SimpleNamespace(bytes_recv=10_000_000, bytes_sent=5_000_000),
            "wlan0": SimpleNamespace(bytes_recv=200_000, bytes_sent=100_000),
        }
        with patch("speedview.controllers.speed_controller.psutil.net_io_counters", return_value=stats), \
             patch("speedview.controllers.speed_controller.time.monotonic", side_effect=[1.0, 2.0, 3.0]):
            ctrl.update_speed()
            ctrl.settings.selected_interface = "wlan0"
            ctrl.update_speed()  # Switching adapter must only establish new baseline
            stats["wlan0"] = SimpleNamespace(bytes_recv=200_000 + 262_144, bytes_sent=100_000)
            ctrl.update_speed()

        self.assertEqual(len(emitted_speeds), 1)
        self.assertAlmostEqual(emitted_speeds[0][0], 2.0, places=3)
        ctrl.stop()


if __name__ == "__main__":
    unittest.main()
