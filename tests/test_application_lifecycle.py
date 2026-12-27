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

            with patch("speedview.controllers.network_controller.socket.create_connection", side_effect=OSError("offline")), \
                 patch("speedview.controllers.network_controller.NetworkController.check_connection_status"), \
                 patch("speedview.ui.main_window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                mw = MainWindow(settings=settings, data_usage_tracker=tracker)
                mw.show()
                if mw.tray is not None and hasattr(mw.tray, "cleanup"):
                    mw.tray.cleanup()
                fake_tray = MagicMock()
                mw.tray = fake_tray

                with patch.object(mw.speed_controller, "stop", wraps=mw.speed_controller.stop) as sp_stop, \
                     patch.object(mw.network_controller, "stop", wraps=mw.network_controller.stop) as nc_stop, \
                     patch.object(tracker, "close", wraps=tracker.close) as db_close:
                    mw.close()
                    self._app.processEvents()

            sp_stop.assert_called_once()
            nc_stop.assert_called_once()
            db_close.assert_called_once()
            fake_tray.cleanup.assert_called_once()
            self.assertIsNone(mw.tray)
            self.assertFalse(mw._startup_update_timer.isActive())
            self.assertFalse(mw._startup_bw_timer.isActive())
            self.assertIsNone(mw.floating_window)
            self.assertTrue(mw._force_quit)
            if mw.network_controller._conn_thread is not None:
                self.assertFalse(mw.network_controller._conn_thread.is_alive())
            mw.deleteLater()
            self._app.processEvents()

    def test_tray_unavailable_prevents_stranding_in_hidden_background(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(config_file=os.path.join(tmpdir, "c.json"), auto_load=False)
            settings.close_to_tray = True
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "u.db"))
            with patch("speedview.controllers.network_controller.socket.create_connection", side_effect=OSError("offline")), \
                 patch("speedview.controllers.network_controller.NetworkController.check_connection_status"), \
                 patch("speedview.ui.main_window.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                mw = MainWindow(settings=settings, data_usage_tracker=tracker)
                if mw.tray is not None:
                    if hasattr(mw.tray, "cleanup"):
                        mw.tray.cleanup()
                    elif hasattr(mw.tray, "hide"):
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
             patch.dict(os.environ, {"PORT": "3000"}, clear=True):
            self.assertFalse(app_main._is_dev_preview_enabled())
            self.assertFalse(app_main._start_virtual_display_server(3000))
            self.assertIsNone(app_main._start_offscreen_preview_server(3000))
            self.assertFalse(app_main._activate_project_venv())

        with patch.dict(os.environ, {"PORT": "3000", "SPEEDVIEW_DISABLE_DEV_VNC": "1"}, clear=True):
            self.assertFalse(app_main._is_dev_preview_enabled())
            self.assertIsNone(app_main._start_offscreen_preview_server(3000))

    def test_dev_preview_enabled_in_unfrozen_dev_with_port_and_cleanup(self):
        with patch.dict(os.environ, {"PORT": "3000"}, clear=True):
            self.assertTrue(app_main._is_dev_preview_enabled())

        with patch.dict(os.environ, {"PORT": "3000"}, clear=True), \
             patch("main.platform.system", return_value="Linux"), \
             patch.object(os, "geteuid", create=True, return_value=1000):
            res = app_main._ensure_dev_preview_dependencies(
                3000,
                probe_fn=lambda: (False, [], ["Xvfb"]),
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["degraded"])

        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(app_main._is_dev_preview_enabled())

        fake_proc = MagicMock()
        fake_proc.poll.side_effect = [None, None, 0]
        temp_web_dir = tempfile.mkdtemp(prefix="sv_novnc_test_")
        app_main._DISPLAY_PROCS.append(fake_proc)
        app_main._TEMP_PREVIEW_DIRS.append(temp_web_dir)
        app_main._cleanup_display_procs()
        fake_proc.terminate.assert_called_once()
        self.assertFalse(os.path.exists(temp_web_dir))
        self.assertEqual(app_main._DISPLAY_PROCS, [])
        self.assertEqual(app_main._TEMP_PREVIEW_DIRS, [])

    def test_sv06_dependency_probe_handles_missing_pyqt5_and_missing_qtsvg_without_raising(self):
        # 1. Missing parent PyQt5 must not raise ModuleNotFoundError when probing PyQt5.QtSvg
        def missing_parent(name):
            if name == "PyQt5.QtSvg":
                raise ModuleNotFoundError("No module named 'PyQt5'")
            if name == "PyQt5":
                return None
            return object()

        ok, missing_mods, _missing_bins = app_main.probe_dev_preview_dependencies(
            find_spec_fn=missing_parent,
            which_fn=lambda _c: "/usr/bin/fake",
            isdir_fn=lambda _p: True,
        )
        self.assertFalse(ok)
        self.assertIn("PyQt5", missing_mods)
        self.assertIn("PyQt5.QtSvg", missing_mods)

        # 2. Present PyQt5 with missing PyQt5.QtSvg
        def missing_sub(name):
            if name == "PyQt5.QtSvg":
                return None
            return object()

        ok2, missing_mods2, _ = app_main.probe_dev_preview_dependencies(
            find_spec_fn=missing_sub,
            which_fn=lambda _c: "/usr/bin/fake",
            isdir_fn=lambda _p: True,
        )
        self.assertFalse(ok2)
        self.assertEqual(missing_mods2, ["PyQt5.QtSvg"])

    def test_sv07_bootstrap_enforces_timeouts_reports_failures_and_never_touches_pip_conf(self):
        env_base = {
            "PORT": "3000",
            "PATH": os.environ.get("PATH", ""),
        }
        # 1. Explicit opt-out via SPEEDVIEW_ALLOW_DEV_BOOTSTRAP=0 skips subprocess installs -> degraded state
        with patch.dict(os.environ, dict(env_base, SPEEDVIEW_ALLOW_DEV_BOOTSTRAP="0"), clear=True), \
             patch("main.platform.system", return_value="Linux"):
            mock_run = MagicMock()
            res = app_main._ensure_dev_preview_dependencies(
                3000,
                run_fn=mock_run,
                probe_fn=lambda: (False, ["PyQt5"], []),
            )
            mock_run.assert_not_called()
            self.assertFalse(res["ok"])
            self.assertTrue(res["degraded"])

        # 2. Dev bootstrap passes timeouts & check=True, handles TimeoutExpired and CalledProcessError,
        # and never creates/writes /etc/pip.conf
        pip_conf_before = None
        if os.path.exists("/etc/pip.conf"):
            with open("/etc/pip.conf", "rb") as pf:
                pip_conf_before = pf.read()

        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, env_base, clear=True), \
                 patch("main.platform.system", return_value="Linux"), \
                 patch.object(os, "geteuid", create=True, return_value=0), \
                 patch("main.shutil.which", return_value="/usr/bin/apt-get"), \
                 patch("main._is_port_open", return_value=True), \
                 patch("builtins.open", wraps=open) as open_spy:
                def timeout_run(cmd, **kwargs):
                    self.assertIn("timeout", kwargs)
                    self.assertTrue(kwargs.get("check"))
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

                res_to = app_main._ensure_dev_preview_dependencies(
                    3000,
                    run_fn=timeout_run,
                    probe_fn=lambda: (False, ["PyQt5"], []),
                    venv_dir=os.path.join(td, ".venv"),
                    command_timeout=15,
                )
                self.assertFalse(res_to["ok"])
                self.assertTrue(res_to["degraded"])

                def fail_run(cmd, **kwargs):
                    self.assertTrue(kwargs.get("check"))
                    raise subprocess.CalledProcessError(returncode=100, cmd=cmd)

                res_err = app_main._ensure_dev_preview_dependencies(
                    3000,
                    run_fn=fail_run,
                    probe_fn=lambda: (False, ["PyQt5"], []),
                    venv_dir=os.path.join(td, ".venv"),
                )
                self.assertFalse(res_err["ok"])
                self.assertTrue(res_err["degraded"])

                for call_args in open_spy.call_args_list:
                    self.assertNotIn("/etc/pip.conf", str(call_args.args[0]))

        pip_conf_after = None
        if os.path.exists("/etc/pip.conf"):
            with open("/etc/pip.conf", "rb") as pf:
                pip_conf_after = pf.read()
        self.assertEqual(pip_conf_after, pip_conf_before)

    def test_configure_headless_qt_keeps_preview_server_open_during_bootstrap(self):
        fake_handle = {"server": object(), "state": {"capture": None, "click": None}}
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"PORT": "3000", "XDG_RUNTIME_DIR": td}, clear=True), \
                 patch("main.platform.system", return_value="Linux"), \
                 patch("main._ensure_dev_preview_dependencies", return_value={"ok": True, "degraded": False, "error": None}) as boot_mock, \
                 patch("main._can_start_virtual_display", return_value=False), \
                 patch("main._stop_offscreen_preview_server") as stop_mock:
                returned = app_main._configure_headless_qt(preview_handle=fake_handle)
                self.assertIs(returned, fake_handle)
                self.assertEqual(os.environ.get("QT_QPA_PLATFORM"), "offscreen")
                boot_mock.assert_called_once_with(3000)
                stop_mock.assert_not_called()

            # Simulate Windows hosts where os.getuid does not exist and XDG_RUNTIME_DIR is unset
            real_hasattr = hasattr
            with patch.dict(os.environ, {"PORT": "3000"}, clear=True), \
                 patch("main.platform.system", return_value="Linux"), \
                 patch("main.tempfile.gettempdir", return_value=td), \
                 patch("main._ensure_dev_preview_dependencies", return_value={"ok": True, "degraded": False, "error": None}), \
                 patch("main._can_start_virtual_display", return_value=False), \
                 patch("builtins.hasattr", side_effect=lambda obj, name: False if obj is os and name == "getuid" else real_hasattr(obj, name)):
                returned = app_main._configure_headless_qt(preview_handle=fake_handle)
                self.assertIs(returned, fake_handle)
                self.assertTrue(os.environ.get("XDG_RUNTIME_DIR", "").endswith("runtime-default"))


if __name__ == "__main__":
    unittest.main()
