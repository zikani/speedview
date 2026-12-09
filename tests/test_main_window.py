import unittest
from unittest.mock import patch

import speedview.ui.main_window
from speedview.ui.main_window import MainWindow
from speedview.models.settings import Settings
from speedview.controllers.network_controller import NetworkController
from PyQt5.QtWidgets import QApplication
import sys

class DummySignal:
    def connect(self, slot):
        # Accept connections but do nothing
        self._slot = slot

class DummySpeedController:
    def __init__(self):
        self.last_download_speed = 10.0
        self.last_upload_speed = 5.0
        self.speed_updated = DummySignal()
        self.test_completed = DummySignal()
    def get_current_speeds(self):
        return (self.last_download_speed, self.last_upload_speed)

class DummyNetworkController(NetworkController):
    def __init__(self):
        super().__init__()
        self.connection_status = "Connected"
        self._signal_strength = 3
        self.connection_updated = DummySignal()
        self.signal_strength_updated = DummySignal()
    @property
    def signal_strength(self):
        return self._signal_strength
    @signal_strength.setter
    def signal_strength(self, value):
        self._signal_strength = value
    def get_connection_info(self):
        return ("WiFi", "5GHz")

class DummySystemTray:
    def __init__(self, *args, **kwargs):
        self.messages = []
    def show(self):
        pass
    def update_icon(self, *args, **kwargs):
        pass
    def show_message(self, title, message, *args, **kwargs):
        self.messages.append((title, message))


class TestMainWindowButtons(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)
        cls._tray_patch = patch.object(speedview.ui.main_window, "SystemTray", DummySystemTray)
        cls._tray_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._tray_patch.stop()

    def setUp(self):
        self.settings = Settings(auto_load=False)
        self.speed_controller = DummySpeedController()
        self.network_controller = DummyNetworkController()
        self.window = MainWindow(self.settings, self.speed_controller, self.network_controller)
        self.window.show()

    def tearDown(self):
        if getattr(self, "window", None) is not None:
            self.window._force_quit = True
            self.window._suppress_child_float = True
            self.window.close()
            self.window.deleteLater()
            self.window = None

    def test_svg_buttons_exist(self):
        self.assertIsNotNone(self.window.svg_widget)

    def test_update_display_runs(self):
        self.window.update_display()

    def test_high_speed_threshold_alert_debounced_hysteresis_and_cooldown(self):
        self.window.tray = DummySystemTray()

        # Opt-in by default so normal 50+ Mbps broadband does not spam fresh installs
        self.assertFalse(self.settings.enable_notifications)
        self.assertEqual(self.settings.notification_threshold, 50)

        # Even if enabled, UI/connection refreshes and transient spikes must not alert
        self.settings.enable_notifications = True
        self.speed_controller.last_download_speed = 90.0
        self.window.update_display()
        self.window.on_connection_updated()
        self.window.on_latency_updated(12)
        self.assertEqual(self.window.tray.messages, [])

        clock = [1000.0]
        with patch("speedview.ui.main_window.time.monotonic", side_effect=lambda: clock[0]):
            # 2-sample transient spike >= 50 Mbps does NOT alert
            self.window.update_speed_display(62.0, 2.0)
            clock[0] += 1.0
            self.window.update_speed_display(58.0, 2.0)
            self.assertEqual(self.window.tray.messages, [])

            # Drop below threshold resets transient streak
            clock[0] += 1.0
            self.window.update_speed_display(12.0, 1.0)

            # Active speed test suppresses threshold alerts
            self.speed_controller.test_in_progress = True
            for _ in range(4):
                clock[0] += 1.0
                self.window.update_speed_display(85.0, 10.0)
            self.assertEqual(self.window.tray.messages, [])
            self.speed_controller.test_in_progress = False

            # Sustained 3 consecutive samples >= 50 Mbps fires ONCE (edge-triggered)
            for _ in range(3):
                clock[0] += 1.0
                self.window.update_speed_display(64.5, 4.0)
            self.assertEqual(len(self.window.tray.messages), 1)
            self.assertIn("64.50 Mbps", self.window.tray.messages[0][1])

            # Staying >= 50 Mbps even well past 60s/300s cooldown NEVER re-triggers
            for _ in range(10):
                clock[0] += 120.0
                self.window.update_speed_display(75.0, 5.0)
            self.assertEqual(len(self.window.tray.messages), 1)

            # Fluctuating between 45 and 55 Mbps (above 40 Mbps hysteresis floor) does NOT re-arm
            for spd in (45.0, 55.0, 42.0, 58.0, 59.0, 60.0):
                clock[0] += 400.0
                self.window.update_speed_display(spd, 2.0)
            self.assertEqual(len(self.window.tray.messages), 1)

            # Dropping <= 40 Mbps for 2 consecutive samples re-arms; new sustained excursion after cooldown alerts once
            self.window.update_speed_display(35.0, 1.0)
            clock[0] += 1.0
            self.window.update_speed_display(20.0, 1.0)
            clock[0] += 400.0
            for _ in range(3):
                clock[0] += 1.0
                self.window.update_speed_display(55.0, 2.0)
            self.assertEqual(len(self.window.tray.messages), 2)

    def test_threshold_alert_rapid_callbacks_settings_changes_missing_tray_and_retry(self):
        from speedview.controllers.speed_controller import SpeedController

        self.window.tray = DummySystemTray()
        self.settings.enable_notifications = True
        self.settings.notification_threshold = 50

        clock = [2000.0]
        with patch("speedview.ui.main_window.time.monotonic", side_effect=lambda: clock[0]):
            # 1. Rapid duplicate callbacks within < 2.0s must NOT trigger even with > 3 calls
            for _ in range(8):
                clock[0] += 0.1
                self.window.update_speed_display(90.0, 2.0)
            self.assertEqual(self.window.tray.messages, [])

            # Once sustained duration reaches >= 2.0s across samples, triggers once
            clock[0] += 2.0
            self.window.update_speed_display(90.0, 2.0)
            self.assertEqual(len(self.window.tray.messages), 1)

            # 2. Disable -> re-enable during cooldown resets active state/streak but still honors cooldown
            self.settings.enable_notifications = False
            self.window.update_speed_display(90.0, 2.0)
            self.settings.enable_notifications = True
            for _ in range(4):
                clock[0] += 1.0
                self.window.update_speed_display(90.0, 2.0)
            self.assertEqual(len(self.window.tray.messages), 1)

            # 3. Changing notification_threshold while active resets active latch without bypassing cooldown
            self.settings.notification_threshold = 40
            for _ in range(4):
                clock[0] += 1.0
                self.window.update_speed_display(90.0, 2.0)
            self.assertEqual(len(self.window.tray.messages), 1)

            # After cooldown expires, new sustained excursion at updated threshold alerts once
            clock[0] += 350.0
            for _ in range(3):
                clock[0] += 1.2
                self.window.update_speed_display(45.0, 2.0)
            self.assertEqual(len(self.window.tray.messages), 2)

            # 4. Missing tray support (None or object without show_message) does not raise or latch
            self.window.update_speed_display(10.0, 1.0)
            clock[0] += 1.0
            self.window.update_speed_display(10.0, 1.0)
            self.assertFalse(self.window._threshold_alert_active)
            clock[0] += 350.0
            self.window.tray = None
            for _ in range(4):
                clock[0] += 1.0
                self.window.update_speed_display(80.0, 2.0)
            self.assertFalse(self.window._threshold_alert_active)
            self.window.tray = object()
            clock[0] += 1.0
            self.window.update_speed_display(80.0, 2.0)
            self.assertFalse(self.window._threshold_alert_active)

            # 5. Tray delivery raising an exception must not consume cooldown or latch, allowing retry
            failing_tray = DummySystemTray()
            attempts = {"n": 0}

            def _flaky_show(title, message, *args, **kwargs):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("tray DBus unavailable")
                failing_tray.messages.append((title, message))

            failing_tray.show_message = _flaky_show
            self.window.tray = failing_tray
            for _ in range(3):
                clock[0] += 1.0
                self.window.update_speed_display(80.0, 2.0)
            self.assertEqual(attempts["n"], 1)
            self.assertFalse(self.window._threshold_alert_active)
            self.assertEqual(failing_tray.messages, [])

            # Immediate retry succeeds on next sample without waiting 300s cooldown
            clock[0] += 1.0
            self.window.update_speed_display(80.0, 2.0)
            self.assertEqual(attempts["n"], 2)
            self.assertTrue(self.window._threshold_alert_active)
            self.assertEqual(len(failing_tray.messages), 1)

        # 6. SpeedController interval bounds clamp sub-100ms, excessive, and NaN intervals cleanly
        sc = SpeedController(Settings(auto_load=False))
        try:
            sc.set_update_interval(0.001)
            self.assertGreaterEqual(sc.settings.update_interval, 0.1)
            self.assertGreaterEqual(sc.timer.interval(), 100)
            sc.set_update_interval(float("nan"))
            self.assertEqual(sc.settings.update_interval, 1.0)
            sc.set_update_interval(999.0)
            self.assertEqual(sc.settings.update_interval, 60.0)
        finally:
            sc.stop()

    def test_firewall_button_replaces_float_region_and_preserves_other_hit_targets(self):
        from PyQt5.QtCore import QPoint, Qt
        from PyQt5.QtGui import QMouseEvent

        def _click_at(svg_x, svg_y):
            w = max(1, self.window.svg_widget.width())
            h = max(1, self.window.svg_widget.height())
            ev = QMouseEvent(
                QMouseEvent.MouseButtonPress,
                QPoint(int(svg_x * w / 500.0), int(svg_y * h / 500.0)),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            self.window.handle_svg_click(ev)

        with patch("speedview.ui.firewall_window.FirewallWindow.refresh_apps"):
            # Former Float slot (x=100, y=420) must open Firewall and NOT open Float
            _click_at(100, 420)
            self.assertIsNotNone(self.window._firewall_window)
            self.assertIsNone(self.window.floating_window)
            self.window._firewall_window.close()

        with patch.object(self.window, "test_network") as mock_test, \
             patch.object(self.window, "open_settings") as mock_settings, \
             patch.object(self.window, "open_data_usage") as mock_usage, \
             patch.object(self.window, "minimize_to_tray") as mock_min:
            _click_at(250, 420)
            mock_test.assert_called_once()
            _click_at(450, 80)
            mock_settings.assert_called_once()
            _click_at(400, 420)
            mock_usage.assert_called_once_with(close_main=True)
            _click_at(442, 24)
            mock_min.assert_called_once()

        # Scaling MainWindow proportionally keeps hit regions accurate
        self.window.setFixedSize(250, 250)
        self.window.svg_widget.resize(250, 250)
        with patch.object(self.window, "open_firewall") as mock_fw:
            _click_at(100, 420)
            mock_fw.assert_called_once()

        # Retained Float mode still works through toggle_float_mode()
        self.window.toggle_float_mode(force=True)
        self.assertIsNotNone(self.window.floating_window)
        self.window.floating_window.close()


if __name__ == '__main__':
    unittest.main()
