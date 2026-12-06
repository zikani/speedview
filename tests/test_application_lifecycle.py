import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PyQt5.QtWidgets import QApplication

import main as app_main
import speedview.config.windows as win_cfg
from speedview.models.data_usage import DataUsageTracker
from speedview.models.settings import Settings
from speedview.ui.main_window import MainWindow
from speedview.ui.update_dialog import UpdateDialog


class TestApplicationLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_close_to_tray_false_quits_and_stops_controllers_and_closes_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "conf.json")
            db = os.path.join(tmpdir, "usage.db")
            settings = Settings(config_file=cfg, auto_load=False)
            settings.close_to_tray = False
            tracker = DataUsageTracker(db_path=db)

            mw = MainWindow(settings=settings, data_usage_tracker=tracker)
            mw.show()

            with patch.object(mw.speed_controller, "stop", wraps=mw.speed_controller.stop) as sp_stop, \
                 patch.object(mw.network_controller, "stop", wraps=mw.network_controller.stop) as nc_stop, \
                 patch.object(tracker, "close", wraps=tracker.close) as db_close:
                mw.close()
                self._app.processEvents()

            sp_stop.assert_called_once()
            nc_stop.assert_called_once()
            db_close.assert_called_once()
            self.assertIsNone(mw.floating_window)
            self.assertTrue(mw._force_quit)
            mw.deleteLater()
            self._app.processEvents()

    def test_tray_unavailable_prevents_stranding_in_hidden_background(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(config_file=os.path.join(tmpdir, "c.json"), auto_load=False)
            settings.close_to_tray = True
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "u.db"))
            mw = MainWindow(settings=settings, data_usage_tracker=tracker)
            if mw.tray is not None and hasattr(mw.tray, "hide"):
                mw.tray.hide()
            mw.tray = None
            mw.show()

            with patch("speedview.ui.main_window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                # Minimize to tray when tray unavailable falls back to visible Float mode instead of hiding all UI
                mw.minimize_to_tray()
                self.assertIsNotNone(mw.floating_window)
                self.assertTrue(mw.floating_window.isVisible())

                # Closing Float when tray is unavailable restores MainWindow instead of vanishing forever
                mw.floating_window.close()
                self._app.processEvents()
                self.assertTrue(mw.isVisible())

            mw.force_quit()
            mw.deleteLater()
            self._app.processEvents()

    def test_update_dialog_close_stops_running_worker_cleanly(self):
        settings = Settings(auto_load=False)
        dlg = UpdateDialog(settings=settings, force_check=False, auto_check=False)
        fake_worker = MagicMock()
        fake_worker.isRunning.return_value = True
        dlg.worker = fake_worker

        dlg.reject()
        fake_worker.requestInterruption.assert_called_once()
        fake_worker.wait.assert_called_once()
        self.assertTrue(dlg._closing)
        dlg.deleteLater()

    def test_posix_single_instance_lock_and_cross_process_conflict(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = os.path.join(tmpdir, "speedview.instance.lock")
            win_cfg.release_single_instance()
            try:
                self.assertTrue(win_cfg.check_single_instance(lock_path=lock_path))
                # A second subprocess trying to acquire the exact same lock must fail while primary holds it
                code = (
                    "import sys, speedview.config.windows as wc\n"
                    f"sys.exit(0 if wc.check_single_instance(lock_path={lock_path!r}) else 2)\n"
                )
                proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=5)
                self.assertEqual(proc.returncode, 2)
            finally:
                win_cfg.release_single_instance()

            # After release / process exit, lock can be acquired again cleanly
            self.assertTrue(win_cfg.check_single_instance(lock_path=lock_path))
            win_cfg.release_single_instance()

    def test_frozen_binary_never_starts_dev_vnc_server(self):
        with patch.object(sys, "frozen", True, create=True), \
             patch.dict(os.environ, {"PORT": "3000"}, clear=False):
            self.assertFalse(app_main._is_dev_preview_enabled())
            self.assertFalse(app_main._start_virtual_display_server(3000))

        with patch.dict(os.environ, {"PORT": "3000", "SPEEDVIEW_DISABLE_DEV_VNC": "1"}, clear=False):
            self.assertFalse(app_main._is_dev_preview_enabled())


if __name__ == "__main__":
    unittest.main()
