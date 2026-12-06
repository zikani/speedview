import unittest
from speedview.ui.main_window import MainWindow
from speedview.models.settings import Settings
from speedview.controllers.speed_controller import SpeedController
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
        pass
    def show(self):
        pass
    def update_icon(self, *args, **kwargs):
        pass

import speedview.ui.main_window
from unittest.mock import patch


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
        self.settings = Settings()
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
