import json
import os
import platform
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication, QMessageBox

from speedview.models.settings import SaveError, Settings
from speedview.ui.settings_dialog import SettingsDialog


class TestSettingsValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_allowlist_blocks_method_shadowing_and_unknown_keys(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "conf.json")
            poison = {
                "save": "overwritten",
                "load": "overwritten",
                "__dict__": {"evil": 1},
                "__class__": "evil",
                "arbitrary_key": 12345,
                "max_speed": 250,
            }
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump(poison, f)

            s = Settings(config_file=cfg)
            self.assertTrue(callable(s.save))
            self.assertTrue(callable(s.load))
            self.assertFalse(hasattr(s, "arbitrary_key"))
            self.assertEqual(s.max_speed, 250)

    def test_malformed_types_nan_inf_bounds_units_and_urls_reset_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "conf.json")

            # Non-dict JSON root
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump(["not", "an", "object"], f)
            s = Settings(config_file=cfg)
            self.assertEqual(s.max_speed, 100)

            # Truncated JSON
            with open(cfg, "w", encoding="utf-8") as f:
                f.write('{"max_speed": 200')
            s2 = Settings(config_file=cfg)
            self.assertEqual(s2.max_speed, 100)

            # NaN, Infinity, negative thresholds, bool pretending to be int, bad unit, HTTP/untrusted update_url
            s3 = Settings(config_file=cfg, auto_load=False)
            s3.max_speed = float("nan")
            s3.max_upload = float("inf")
            s3.update_interval = -5.0
            s3.notification_threshold = True  # bool subclass of int must be rejected!
            s3.speed_unit = "TB/s"
            s3.update_url = "http://evil.example.com/releases"
            s3.window_size = [50, 99999]
            s3.window_position = ["x", None]
            s3.validate_settings()

            self.assertEqual(s3.max_speed, 100)
            self.assertEqual(s3.max_upload, 50)
            self.assertEqual(s3.update_interval, 1.0)
            self.assertEqual(s3.notification_threshold, 50)
            self.assertEqual(s3.speed_unit, "Mbps")
            self.assertTrue(s3.update_url.startswith("https://api.github.com/"))
            self.assertGreaterEqual(s3.window_size[0], 200)
            self.assertEqual(s3.window_position, [100, 100])

    def test_v1_to_v2_migration_and_atomic_save_permissions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "sub", "conf.json")
            os.makedirs(os.path.dirname(cfg), exist_ok=True)
            v1_data = {
                "max_speed": 300,
                "speed_unit": "MB/s",
                "update_url": "http://api.github.com/repos/zikani/speedview/releases/latest",
            }
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump(v1_data, f)

            s = Settings(config_file=cfg)
            self.assertEqual(s.settings_version, 2)
            self.assertEqual(s.max_speed, 300)
            self.assertEqual(s.speed_unit, "MB/s")
            self.assertTrue(s.update_url.startswith("https://api.github.com/"))

            self.assertTrue(s.save())
            if platform.system() != "Windows":
                self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)
            leftover_tmps = [fn for fn in os.listdir(os.path.dirname(cfg)) if ".tmp" in fn]
            self.assertEqual(leftover_tmps, [])

    def test_atomic_save_handles_readonly_dir_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "conf.json")
            s = Settings(config_file=cfg, auto_load=False)
            with patch("speedview.models.settings.tempfile.mkstemp", side_effect=PermissionError("read-only")):
                with self.assertRaises(SaveError):
                    s.save()

    def test_restore_defaults_persists_and_syncs_startup_in_dialog(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "conf.json")
            s = Settings(config_file=cfg, auto_load=False)
            s.max_speed = 888
            s.speed_unit = "Kbps"
            s.start_on_startup = True
            s.close_to_tray = False

            dlg = SettingsDialog(settings=s)
            with patch("speedview.ui.settings_dialog.QMessageBox.question", return_value=QMessageBox.Yes), \
                 patch("speedview.ui.settings_dialog.QMessageBox.information"), \
                 patch("speedview.ui.settings_dialog.apply_startup_setting", return_value=True) as mock_startup:
                dlg.restore_defaults()
                mock_startup.assert_called_once_with(False)

            self.assertEqual(s.max_speed, 100)
            self.assertEqual(s.speed_unit, "Mbps")
            self.assertFalse(s.start_on_startup)
            self.assertTrue(s.close_to_tray)

            reloaded = Settings(config_file=cfg)
            self.assertEqual(reloaded.max_speed, 100)
            self.assertEqual(reloaded.speed_unit, "Mbps")
            dlg.close()
            dlg.deleteLater()

    def test_new_install_defaults_vs_existing_user_notification_preference(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fresh_cfg = os.path.join(tmpdir, "fresh.json")
            fresh = Settings(config_file=fresh_cfg)
            self.assertFalse(fresh.enable_notifications)
            self.assertEqual(fresh.notification_threshold, 50)

            existing_cfg = os.path.join(tmpdir, "existing.json")
            with open(existing_cfg, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "settings_version": 2,
                        "enable_notifications": True,
                        "notification_threshold": 75,
                    },
                    f,
                )
            loaded = Settings(config_file=existing_cfg)
            self.assertTrue(loaded.enable_notifications)
            self.assertEqual(loaded.notification_threshold, 75)


if __name__ == "__main__":
    unittest.main()
