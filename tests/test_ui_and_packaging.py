import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QWidget

from speedview.config.config import APP_FEATURES, APP_VERSION, CURRENT_CHANGELOG
from speedview.controllers.network_controller import NetworkController
from speedview.models.data_usage import DataUsageTracker
from speedview.models.settings import Settings
from speedview.ui.about_dialog import AboutDialog
from speedview.ui.main_window import MainWindow
from speedview.ui.resources.svg_templates import (
    DATA_USAGE_SVG_TEMPLATE,
    FLOATING_SVG_TEMPLATE,
    MAIN_SVG_TEMPLATE,
    TEST_NETWORK_SVG,
)
from speedview.ui.settings_dialog import SettingsDialog
from speedview.ui.system_tray import SystemTray
from speedview.ui.update_dialog import UpdateDialog
from speedview.utils.icon_utils import get_app_icon, get_ico_path, get_png_icon_path
from speedview.utils.svg_utils import (
    update_floating_svg,
    update_svg_ping,
    update_svg_speed,
    update_test_network_svg,
)


class TestUIAndPackaging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_svg_updates_and_branding_icons(self):
        self.assertIn("FIREWALL", MAIN_SVG_TEMPLATE)
        self.assertIn('id="firewallButton"', MAIN_SVG_TEMPLATE)
        self.assertNotIn("FLOAT", MAIN_SVG_TEMPLATE)
        self.assertIn("USAGE", MAIN_SVG_TEMPLATE)
        self.assertNotIn("HISTORY", MAIN_SVG_TEMPLATE)
        self.assertIn('id="pingBadge"', MAIN_SVG_TEMPLATE)
        self.assertIn("TCP LAT", MAIN_SVG_TEMPLATE)
        self.assertIn("Estimated", DATA_USAGE_SVG_TEMPLATE)
        self.assertIn("M19.4 15", MAIN_SVG_TEMPLATE)

        main_svg = update_svg_speed(MAIN_SVG_TEMPLATE, speed=25.0, max_speed=100, speed_unit="Mbps")
        self.assertIn("25.00", main_svg)
        self.assertIn("Mbps", main_svg)

        ping_svg = update_svg_ping(main_svg, 24)
        self.assertIn("24 ms", ping_svg)
        ping_off = update_svg_ping(main_svg, None)
        self.assertIn("-- ms", ping_off)

        test_svg = update_test_network_svg(TEST_NETWORK_SVG, "Test Complete!", 42.5, 11.25)
        self.assertIn("42.50 Mbps", test_svg)
        self.assertIn("11.25 Mbps", test_svg)
        self.assertIn("Test Complete!", test_svg)

        partial_svg = update_test_network_svg(TEST_NETWORK_SVG, "Partial: Upload Failed", 35.0, 0.0)
        self.assertIn("Partial Result", partial_svg)
        self.assertIn("35.00 Mbps", partial_svg)

        float_svg = update_floating_svg(FLOATING_SVG_TEMPLATE, 12.3, 100)
        self.assertIn("12.3", float_svg)
        self.assertIn('id="signalBars"', float_svg)
        self.assertNotIn('id="connectionType"', float_svg)

        self.assertTrue(os.path.isfile(get_ico_path()))
        self.assertTrue(os.path.isfile(get_png_icon_path()))
        self.assertFalse(get_app_icon().isNull())

    def test_settings_dialog_and_tray_sync(self):
        settings = Settings(auto_load=False)
        dlg = SettingsDialog(settings=settings)
        self.assertFalse(dlg.testAttribute(Qt.WA_TranslucentBackground))
        self.assertIn("#0B1220", dlg.styleSheet())
        self.assertTrue(hasattr(dlg, "start_on_startup_checkbox"))
        self.assertTrue(hasattr(dlg, "desktop_shortcut_btn"))
        dlg.close()
        dlg.deleteLater()

        class StubMain(QWidget):
            def __init__(self):
                super().__init__()
                self.settings = Settings(auto_load=False)
                self.network_controller = NetworkController(selected_interface="eth1")

            def toggle_float_mode(self): pass
            def open_data_usage(self): pass
            def open_settings(self): pass
            def test_network(self): pass

        main = StubMain()
        main.settings.show_upload_speed = True
        main.settings.speed_unit = "Mbps"
        main.settings.selected_interface = "eth1"
        main.network_controller.connection_status = "Connected"

        tray = SystemTray(main)
        tray.update_tray_icon(12.5)
        tip = tray.tray_icon.toolTip()
        self.assertIn("Upload: 12.50 Mbps", tip)
        self.assertIn("Connected (eth1)", tip)
        tray.hide()
        main.network_controller.stop()
        main.close()

    def test_window_float_and_child_transitions(self):
        class DummyTray:
            def __init__(self, *args, **kwargs):
                self.shown = False
            def show(self):
                self.shown = True
            def hide(self):
                self.shown = False
            def update_tray_icon(self, *args, **kwargs):
                pass

        with tempfile.TemporaryDirectory() as tmpdir:
            settings = Settings(config_file=os.path.join(tmpdir, "c.json"), auto_load=False)
            settings.close_to_tray = True
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "u.db"))
            mw = MainWindow(settings=settings, data_usage_tracker=tracker)
            if mw.tray is not None and hasattr(mw.tray, "hide"):
                mw.tray.hide()
            mw.tray = DummyTray()
            mw.show()

            mw.minimize_to_tray()
            self.assertFalse(mw.isVisible())
            self.assertTrue(mw.tray.shown)

            mw.show()
            mw.close()
            self.assertIsNotNone(mw.floating_window)
            self.assertEqual((mw.floating_window.width(), mw.floating_window.height()), (136, 40))
            mw.floating_window.close()
            self.assertIsNone(mw.floating_window)

            mw.force_quit()
            mw.deleteLater()
            self._app.processEvents()

    def test_about_and_update_dialogs_changelogs(self):
        settings = Settings(auto_load=False)
        about = AboutDialog(settings=settings)
        self.assertRegex(APP_VERSION, r"^\d+\.\d+\.\d+(?:[.-][0-9A-Za-z.]+)?$")
        self.assertIn(APP_VERSION, about.version_label.text())
        for feat in APP_FEATURES:
            self.assertIn(feat, about.features_view.toPlainText())
        for entry in CURRENT_CHANGELOG:
            self.assertIn(entry, about.changelog_view.toPlainText())
        about.close()
        about.deleteLater()

        upd = UpdateDialog(settings=settings, force_check=True, auto_check=False)
        with patch.object(upd.updater, "check_for_updates", return_value=False):
            upd.check_for_updates()
        self.assertFalse(upd.changelog_view.isHidden())
        self.assertIn("v0.8.0", upd.changelog_view.toPlainText())
        upd.close()
        upd.deleteLater()

    def test_packaging_icns_and_inno_setup_script(self):
        icns_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "speedview", "ui", "resources", "speedview.icns")
        )
        self.assertTrue(os.path.isfile(icns_path))
        with open(icns_path, "rb") as f:
            self.assertEqual(f.read(4), b"icns")

        win_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "installer", "windows"))
        self.assertFalse(os.path.exists(os.path.join(win_dir, "SpeedView.wxs")))
        self.assertFalse(os.path.exists(os.path.join(win_dir, "generate_files_wxs.py")))

        iss_path = os.path.join(win_dir, "speedview.iss")
        self.assertTrue(os.path.isfile(iss_path))
        with open(iss_path, "r", encoding="utf-8") as f:
            iss_content = f.read()

        for expected in (
            "[Setup]",
            "[InstallDelete]",
            "[Files]",
            "[Icons]",
            "[Tasks]",
            "[Registry]",
            "[Run]",
            "DefaultDirName={autopf}\\SpeedView",
            "OutputBaseFilename=SpeedView-Installer-x64",
        ):
            self.assertIn(expected, iss_content)

    def test_pyinstaller_specs_and_icon_utils_qtsvg_fallback(self):
        import ast

        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        for spec_name in ("speedview.spec", "speedview_installer.spec"):
            spec_path = os.path.join(root, spec_name)
            with open(spec_path, "r", encoding="utf-8") as f:
                tree = ast.parse(f.read(), filename=spec_name)
            excludes = set()
            for node in tree.body:
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "excludes"
                    and isinstance(node.value, ast.List)
                ):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            excludes.add(elt.value)
            for required_runtime_hook_mod in ("zipfile", "inspect", "pkgutil", "tempfile", "shutil"):
                self.assertNotIn(
                    required_runtime_hook_mod,
                    excludes,
                    f"{spec_name} must not exclude '{required_runtime_hook_mod}' needed by PyInstaller runtime hooks",
                )

        # Verify icon_utils can build an icon (or safely skip SVG fallback) even if PyQt5.QtSvg is absent
        with patch.dict(sys.modules, {"PyQt5.QtSvg": None}):
            icon = get_app_icon()
            self.assertFalse(icon.isNull())


if __name__ == "__main__":
    unittest.main()
