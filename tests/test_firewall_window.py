import sys
import unittest
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from speedview.controllers.network_controller import NetworkController
from speedview.models.firewall_app import ApplicationIdentity, FirewallRuleState
from speedview.models.settings import Settings
from speedview.services.win_ops import ElevationCancelledError
from speedview.ui.firewall_window import FirewallWindow
from speedview.ui.main_window import MainWindow


class _DummySignal:
    def connect(self, slot):
        self._slot = slot


class _DummySpeedController:
    def __init__(self):
        self.speed_updated = _DummySignal()
        self.test_completed = _DummySignal()

    def get_current_speeds(self):
        return (12.0, 3.0)


class _DummyNetworkController(NetworkController):
    def __init__(self):
        super().__init__()
        self.connection_status = "Connected"
        self._signal_strength = 4
        self.connection_updated = _DummySignal()
        self.signal_strength_updated = _DummySignal()

    def get_connection_info(self, *_args, **_kwargs):
        return ("WiFi", "5GHz")


class _StubFirewallService:
    def __init__(self, fail_error=None):
        self.fail_error = fail_error
        self.apps = [
            ApplicationIdentity(
                display_name="Sample Browser",
                executable_path="C:\\Apps\\browser.exe",
                discovery_source="registry",
                firewall_state=FirewallRuleState.UNMANAGED,
                has_external_rules=True,
                external_rule_summary="Existing Windows Allow rule(s): CoreRule",
                pids=[412],
            ),
            ApplicationIdentity(
                display_name="Ambiguous Shortcut",
                executable_path=None,
                raw_path="relative.exe",
                discovery_source="start_menu",
                firewall_state=FirewallRuleState.AMBIGUOUS,
            ),
        ]

    def refresh_apps(self):
        return [ApplicationIdentity(**vars(a)) for a in self.apps], True, None

    def allow_app(self, exe_path, display_name=""):
        if self.fail_error:
            raise self.fail_error
        return ApplicationIdentity(
            display_name=display_name or "Sample Browser",
            executable_path=exe_path,
            firewall_state=FirewallRuleState.ALLOWED,
            has_external_rules=True,
            external_rule_summary="Existing Windows Allow rule(s): CoreRule",
        )

    def block_app(self, exe_path, display_name=""):
        if self.fail_error:
            raise self.fail_error
        return ApplicationIdentity(
            display_name=display_name or "Sample Browser",
            executable_path=exe_path,
            firewall_state=FirewallRuleState.BLOCKED,
        )

    def remove_app_rule(self, exe_path):
        if self.fail_error:
            raise self.fail_error
        return ApplicationIdentity(
            display_name="Sample Browser",
            executable_path=exe_path,
            firewall_state=FirewallRuleState.UNMANAGED,
        )


class TestFirewallWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def _drain_events(self):
        for _ in range(25):
            self._app.processEvents()

    def test_firewall_window_renders_unresolved_warning_conflict_note_and_actions(self):
        svc = _StubFirewallService()
        win = FirewallWindow(firewall_service=svc, auto_refresh=False)
        win._on_refresh_completed(svc.apps, True, "", "")
        self._drain_events()

        self.assertEqual(len(win._row_widgets), 2)
        browser_row = win._row_widgets["c:\\apps\\browser.exe"]
        amb_row = next(r for k, r in win._row_widgets.items() if k.startswith("unresolved:"))

        # Ambiguous path cannot trigger Allow/Disable/Reset
        self.assertFalse(amb_row.allow_btn.isEnabled())
        self.assertFalse(amb_row.block_btn.isEnabled())
        self.assertFalse(amb_row.reset_btn.isEnabled())
        self.assertIn("Path unresolved", amb_row.path_label.text())

        # Conflict notice visible
        self.assertIsNotNone(browser_row.notice_label)
        self.assertIn("Higher-priority", browser_row.notice_label.text())

        # Allow action runs async worker and updates UI to verified state
        win.trigger_rule_action("allow", browser_row.app_entry)
        if win._action_worker:
            win._action_worker.wait(2000)
        self._drain_events()
        self.assertEqual(win._row_widgets["c:\\apps\\browser.exe"].app_entry.firewall_state, FirewallRuleState.ALLOWED)

        # UAC cancellation / failure preserves state unchanged and displays error
        svc.fail_error = ElevationCancelledError("User cancelled UAC.")
        win.trigger_rule_action("block", win._row_widgets["c:\\apps\\browser.exe"].app_entry)
        if win._action_worker:
            win._action_worker.wait(2000)
        self._drain_events()
        self.assertEqual(win._row_widgets["c:\\apps\\browser.exe"].app_entry.firewall_state, FirewallRuleState.ALLOWED)
        self.assertIn("Action failed", win.status_label.text())

        win.close()
        win.deleteLater()
        self._drain_events()

    def test_closing_firewall_window_keeps_mainwindow_open_and_no_duplicate_windows(self):
        settings = Settings(auto_load=False)
        with patch("speedview.ui.main_window.SystemTray"):
            mw = MainWindow(
                settings=settings,
                speed_controller=_DummySpeedController(),
                network_controller=_DummyNetworkController(),
            )
            mw.show()
            with patch("speedview.ui.firewall_window.FirewallWindow.refresh_apps"):
                mw.open_firewall()
                first = mw._firewall_window
                self.assertIsNotNone(first)
                mw.open_firewall()
                self.assertIs(mw._firewall_window, first)

                first.close()
                self._drain_events()
                # MainWindow must still be alive & visible (closing Firewall doesn't quit app or kill monitoring)
                self.assertFalse(mw._force_quit)
                self.assertTrue(mw.isVisible())

            mw._force_quit = True
            mw._suppress_child_float = True
            mw.close()
            mw.deleteLater()
            self._drain_events()

    def test_firewall_window_profile_bar_and_throttle_badge(self):
        from speedview.models.bandwidth_policy import BandwidthPolicy
        from speedview.platform.windows.firewall_com_provider import FirewallStatusSnapshot

        svc = _StubFirewallService()
        win = FirewallWindow(firewall_service=svc, auto_refresh=False)
        snap = FirewallStatusSnapshot(
            service_running=True,
            active_profiles=["Private"],
            profiles_enabled={"Domain": True, "Private": True, "Public": False},
            summary="Windows Defender Firewall active (Private profile).",
        )
        win._on_profile_completed(snap, "")
        self.assertEqual(win._profile_buttons["Private"].text(), "Private: ON *")
        self.assertEqual(win._profile_buttons["Public"].text(), "Public: OFF")

        win._on_refresh_completed(svc.apps, True, snap.summary, "")
        pol = BandwidthPolicy.create("C:\\Apps\\browser.exe", "Sample Browser", 5, "Mbps", direction="both")
        win._on_throttle_completed("apply", "C:\\Apps\\browser.exe", pol, "")
        self._drain_events()

        row = win._row_widgets["c:\\apps\\browser.exe"]
        self.assertIsNotNone(row.throttle_badge)
        self.assertIn("5 Mbps", row.throttle_badge.text())
        self.assertIn("Bandwidth limit verified", win.status_label.text())

        win.close()
        win.deleteLater()
        self._drain_events()


if __name__ == "__main__":
    unittest.main()
