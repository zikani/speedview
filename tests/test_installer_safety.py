import os
import plistlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

import speedview.config.windows as win_cfg
from speedview.installer.gui_installer import (
    MANIFEST_FILENAME,
    InstallerCore,
    InstallerError,
    InstallerWindow,
    validate_uninstall_target,
)


class TestInstallerSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_install_upgrade_removes_stale_files_and_writes_manifest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            payload_dir = os.path.join(tmpdir, "payload")
            os.makedirs(os.path.join(payload_dir, "_internal"), exist_ok=True)
            with open(os.path.join(payload_dir, "SpeedView"), "wb") as f:
                f.write(b"#!/bin/sh\necho SpeedView\n")
            with open(os.path.join(payload_dir, "_internal", "runtime.dat"), "wb") as f:
                f.write(b"RUNTIME_DATA")

            install_dir = os.path.join(tmpdir, "Program Files (x86)", "SpeedView & Monitor")
            os.makedirs(os.path.join(install_dir, "_internal"), exist_ok=True)
            with open(os.path.join(install_dir, "_internal", "stale_old.so"), "wb") as f:
                f.write(b"OLD_LIB")

            fake_home = os.path.join(tmpdir, "home")
            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = os.path.join(fake_home, ".local", "share")
            try:
                with patch("os.path.expanduser", side_effect=lambda p: p.replace("~", fake_home)), \
                     patch("speedview.config.windows.platform.system", return_value="Linux"), \
                     patch("speedview.installer.gui_installer.platform.system", return_value="Linux"):
                    core = InstallerCore(payload_dir=payload_dir)
                    res = core.install(
                        install_dir=install_dir,
                        desktop_shortcut=True,
                        start_menu_shortcut=True,
                        start_on_startup=False,
                        stop_running=False,
                    )
                    self.assertTrue(os.path.isfile(res["executable"]))
                    self.assertTrue(os.path.isfile(os.path.join(install_dir, MANIFEST_FILENAME)))
                    self.assertFalse(os.path.exists(os.path.join(install_dir, "_internal", "stale_old.so")))
                    self.assertTrue(core.is_installed(install_dir))
                    self.assertTrue(os.path.isfile(os.path.join(fake_home, "Desktop", "speedview.desktop")))
                    self.assertTrue(os.path.isfile(os.path.join(fake_home, ".local", "share", "applications", "speedview.desktop")))

                    self.assertTrue(core.uninstall(install_dir=install_dir, stop_running=False))
                    self.assertFalse(os.path.exists(install_dir))
                    self.assertFalse(os.path.exists(os.path.join(fake_home, "Desktop", "speedview.desktop")))
                    self.assertFalse(os.path.exists(os.path.join(fake_home, ".local", "share", "applications", "speedview.desktop")))
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data

    def test_uninstall_rejects_root_home_system_and_non_speedview_dirs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # Arbitrary folder without manifest/SpeedView binary must be rejected
            random_dir = os.path.join(tmpdir, "user_docs")
            os.makedirs(random_dir, exist_ok=True)
            with open(os.path.join(random_dir, "important.txt"), "w", encoding="utf-8") as f:
                f.write("keep me")

            with self.assertRaises(InstallerError):
                validate_uninstall_target("/")
            with self.assertRaises(InstallerError):
                validate_uninstall_target(os.path.expanduser("~"))
            with self.assertRaises(InstallerError):
                validate_uninstall_target(random_dir)
            self.assertTrue(os.path.isfile(os.path.join(random_dir, "important.txt")))

    def test_scoped_process_termination_leaves_unrelated_instance_running(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target_dir = os.path.join(tmpdir, "InstallA")
            other_dir = os.path.join(tmpdir, "InstallB")
            os.makedirs(target_dir, exist_ok=True)
            os.makedirs(other_dir, exist_ok=True)

            killed = []

            class FakeProc:
                def __init__(self, pid, exe):
                    self.info = {"pid": pid, "name": "SpeedView", "exe": exe}
                    self.pid = pid

                def terminate(self):
                    killed.append(self.pid)

                def wait(self, timeout=None):
                    return 0

                def kill(self):
                    killed.append(self.pid)

            p_target = FakeProc(11111, os.path.join(target_dir, "SpeedView"))
            p_other = FakeProc(22222, os.path.join(other_dir, "SpeedView"))

            with patch("psutil.process_iter", return_value=[p_target, p_other]):
                InstallerCore._stop_running_app(target_dir)

            self.assertEqual(killed, [11111])

    def test_startup_escaping_desktop_plist_and_registry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_home = os.path.join(tmpdir, "home dir")
            os.makedirs(fake_home, exist_ok=True)
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = os.path.join(tmpdir, "cfg dir")
            try:
                with patch("os.path.expanduser", side_effect=lambda p: p.replace("~", fake_home)), \
                     patch("speedview.config.windows.platform.system", return_value="Linux"):
                    self.assertTrue(win_cfg.apply_startup_setting(True))
                    desktop_path = os.path.join(tmpdir, "cfg dir", "autostart", "speedview.desktop")
                    self.assertTrue(os.path.isfile(desktop_path))
                    self.assertTrue(win_cfg.apply_startup_setting(False))
                    self.assertFalse(os.path.exists(desktop_path))

                with patch("os.path.expanduser", side_effect=lambda p: p.replace("~", fake_home)), \
                     patch("speedview.config.windows.platform.system", return_value="Darwin"):
                    self.assertTrue(win_cfg.apply_startup_setting(True))
                    plist_path = os.path.join(fake_home, "Library", "LaunchAgents", "com.speedview.app.plist")
                    self.assertTrue(os.path.isfile(plist_path))
                    with open(plist_path, "rb") as f:
                        parsed = plistlib.load(f)
                    self.assertEqual(parsed["Label"], "com.speedview.app")
                    self.assertTrue(parsed["RunAtLoad"])
                    self.assertTrue(win_cfg.apply_startup_setting(False))
                    self.assertFalse(os.path.exists(plist_path))
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

            wiz = InstallerWindow(default_dir=os.path.join(tmpdir, "SpeedView"))
            self.assertFalse(wiz.windowIcon().isNull())
            wiz.close()
            wiz.deleteLater()
            self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
