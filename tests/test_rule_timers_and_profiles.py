import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from PyQt5.QtCore import QRect
from PyQt5.QtWidgets import QApplication

from speedview.models.bandwidth_policy import BandwidthPolicy, BandwidthPolicyStore
from speedview.models.firewall_app import ApplicationIdentity, BandwidthPolicyState, FirewallRuleState
from speedview.models.settings import Settings, ValidationError
from speedview.platform.windows.process_byte_accounting import ProcessByteAccountingService, WindowsEtwNetworkAccountant
from speedview.services.bandwidth_limit_service import BandwidthCapability, BandwidthLimitService
from speedview.services.quick_profile_service import (
    PROFILE_GAMING,
    PROFILE_METERED,
    PROFILE_NORMAL,
    QuickProfileService,
)
from speedview.services.rule_timer_service import RuleTimerService
from speedview.ui.firewall_window import FirewallWindow
from speedview.ui.window_geometry import clamp_position_to_screens


class _StubFwService:
    def __init__(self, apps=None, fail_remove=False):
        self.apps = list(apps or [])
        self.removed = []
        self.fail_remove = fail_remove
        self.last_status_snapshot = None

    def refresh_apps(self):
        return list(self.apps), True, "Stub FW"

    def remove_app_rule(self, executable_path):
        if self.fail_remove:
            raise RuntimeError("UAC cancelled")
        self.removed.append(executable_path)
        return ApplicationIdentity(display_name="app", executable_path=executable_path, firewall_state=FirewallRuleState.UNMANAGED)


class _StubBwService(BandwidthLimitService):
    def __init__(self, store_file):
        super().__init__(
            store=BandwidthPolicyStore(store_file=store_file),
            platform_name="Windows",
            path_exists_fn=lambda _p: True,
        )
        self.applied = []
        self.removed = []

    def probe_capabilities(self):
        return BandwidthCapability(
            supported=True,
            outbound_supported=True,
            inbound_supported=True,
            requires_elevation=False,
            reason="WinDivert stub ready",
        )

    def reconcile_policies(self):
        return self.store.all()

    def apply_limit(self, executable_path, display_name, limit_value, limit_unit="Mbps", direction="both", kill_existing_connections=False):
        pol = BandwidthPolicy.create(
            executable_path=executable_path,
            display_name=display_name,
            limit_value=limit_value,
            limit_unit=limit_unit,
            direction=direction,
            state=BandwidthPolicyState.ACTIVE,
        )
        self.store.upsert(pol)
        self.applied.append(pol)
        return pol

    def remove_limit(self, executable_path):
        self.removed.append(executable_path)
        self.store.remove(executable_path)


class TestRuleTimersAndProfiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_rule_timer_persistence_formatting_and_expiration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            timer_file = os.path.join(tmpdir, "timers.json")
            clock = [1000.0]
            svc = RuleTimerService(store_file=timer_file, wall_time_fn=lambda: clock[0])

            rec = svc.set_timer("block", "C:\\Apps\\app.exe", "app.exe", duration_minutes=30)
            self.assertIsNotNone(rec)
            self.assertEqual(svc.format_remaining(rec["expires_at"], now=1000.0), "30m")
            self.assertEqual(svc.format_remaining(rec["expires_at"], now=1000.0 + 29.5 * 60), "<1m")

            # Reload from disk
            reloaded = RuleTimerService(store_file=timer_file, wall_time_fn=lambda: clock[0])
            self.assertIsNotNone(reloaded.get_timer("block", "C:\\Apps\\app.exe"))

            # Not yet expired
            fw = _StubFwService()
            self.assertEqual(reloaded.expire_due(firewall_service=fw), [])

            # Advance clock past expiry; failure retains timer for retry
            clock[0] = 1000.0 + 31 * 60
            fw_fail = _StubFwService(fail_remove=True)
            self.assertEqual(reloaded.expire_due(firewall_service=fw_fail), [])
            self.assertEqual(len(reloaded.list_active(now=0.0)), 1)

            # Successful removal clears timer
            expired = reloaded.expire_due(firewall_service=fw)
            self.assertEqual(len(expired), 1)
            self.assertEqual(fw.removed, ["C:\\Apps\\app.exe"])
            self.assertEqual(reloaded.list_active(now=0.0), [])

    def test_quick_profile_switching_preserves_manual_rules(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bw = _StubBwService(os.path.join(tmpdir, "bw.json"))
            qp = QuickProfileService(state_file=os.path.join(tmpdir, "qp.json"))

            # User manually caps OneDrive first
            bw.apply_limit("C:\\Apps\\OneDrive.exe", "OneDrive", 5.0, "Mbps")

            apps = [
                ApplicationIdentity(display_name="OneDrive", executable_path="C:\\Apps\\OneDrive.exe"),
                ApplicationIdentity(display_name="qBittorrent", executable_path="C:\\Apps\\qBittorrent.exe"),
                ApplicationIdentity(display_name="Steam", executable_path="C:\\Apps\\Steam.exe"),
            ]

            res_game = qp.apply_profile(PROFILE_GAMING, apps, bw)
            self.assertEqual(qp.active_profile, PROFILE_GAMING)
            # Manual OneDrive rule must NOT be overwritten
            self.assertIn("qBittorrent", res_game.applied)
            self.assertNotIn("OneDrive", res_game.applied)
            policies = {p.display_name: p for p in bw.get_all_policies()}
            self.assertEqual(policies["OneDrive"].limit_value, 5.0)
            self.assertEqual(policies["qBittorrent"].limit_value, 1.0)

            res_metered = qp.apply_profile(PROFILE_METERED, apps, bw)
            self.assertIn("Steam", res_metered.applied)
            self.assertEqual(qp.active_profile, PROFILE_METERED)

            # Switching back to Normal removes profile-owned rules but keeps manual OneDrive limit
            qp.apply_profile(PROFILE_NORMAL, apps, bw)
            remaining = {p.display_name for p in bw.get_all_policies()}
            self.assertEqual(remaining, {"OneDrive"})

    def test_settings_window_positions_and_clamp_to_screen(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = os.path.join(tmpdir, "settings.conf")
            s = Settings(config_file=cfg, auto_load=False)
            s.window_positions = {"firewall": [120, 80], "data_usage": [200, 140]}
            s.active_quick_profile = "Gaming"
            s.save()

            s2 = Settings(config_file=cfg, auto_load=True)
            self.assertEqual(s2.window_positions["firewall"], [120, 80])
            self.assertEqual(s2.active_quick_profile, "Gaming")

            s2.window_positions = {"unknown_window": [10, 10]}
            with self.assertRaises(ValidationError):
                s2.validate_settings(strict=True)

            # Off-screen position gets clamped cleanly inside primary monitor bounds
            screens = [QRect(0, 0, 1920, 1080)]
            self.assertEqual(clamp_position_to_screens(5000, -500, 400, 300, screen_rects=screens), (1520, 0))

    def test_firewall_window_sort_live_rates_and_quick_profiles(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            apps = [
                ApplicationIdentity(display_name="Alpha", executable_path="C:\\Apps\\alpha.exe", firewall_state=FirewallRuleState.UNMANAGED),
                ApplicationIdentity(display_name="Zebra", executable_path="C:\\Apps\\zebra.exe", firewall_state=FirewallRuleState.BLOCKED),
            ]
            bw = _StubBwService(os.path.join(tmpdir, "bw.json"))
            fw = _StubFwService(apps=apps)
            timers = RuleTimerService(store_file=os.path.join(tmpdir, "timers.json"))
            timers.set_timer("block", "C:\\Apps\\zebra.exe", "Zebra", duration_minutes=15)
            qp = QuickProfileService(state_file=os.path.join(tmpdir, "qp.json"))
            acct = ProcessByteAccountingService(etw_accountant=WindowsEtwNetworkAccountant(platform_name="Linux"))
            acct.record_estimated_rates(10000, 2000, {"Alpha": 1}, {"Alpha": "C:\\Apps\\alpha.exe"})

            with patch.object(FirewallWindow, "refresh_apps"):
                win = FirewallWindow(
                    firewall_service=fw,
                    bandwidth_service=bw,
                    accounting_service=acct,
                    rule_timer_service=timers,
                    quick_profile_service=qp,
                    auto_refresh=False,
                )
            win.apps = list(apps)
            win._render_rows()

            # Sort by active rules puts blocked Zebra first
            win.sort_combo.setCurrentIndex(win.sort_combo.findData("rules"))
            first_row = win.list_layout.itemAt(0).widget()
            self.assertEqual(first_row.app_entry.display_name, "Zebra")
            self.assertIsNotNone(first_row.block_timer_badge)

            # Sort by download puts Alpha (higher rate) first
            win.sort_combo.setCurrentIndex(win.sort_combo.findData("down"))
            first_row_dl = win.list_layout.itemAt(0).widget()
            self.assertEqual(first_row_dl.app_entry.display_name, "Alpha")
            self.assertIn("KB/s", first_row_dl.down_rate_label.text())

            win.close()
            win.deleteLater()


if __name__ == "__main__":
    unittest.main()
