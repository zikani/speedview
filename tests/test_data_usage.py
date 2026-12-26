import os
import platform
import sqlite3
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import psutil
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication, QMessageBox

from speedview.models.data_usage import DataUsageTracker, format_bytes
from speedview.ui.data_usage_dialog import DataUsageDialog
from speedview.ui.resources.svg_templates import DATA_USAGE_SVG_TEMPLATE
from speedview.utils.svg_utils import update_data_usage_svg


class TestDataUsageTracker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication(sys.argv)

    def test_attribution_method_and_estimated_rows(self):
        self.assertIn("Estimated", DataUsageTracker.get_attribution_method())
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "usage.db")
            tracker = DataUsageTracker(db_path=db_path)

            conns = [
                SimpleNamespace(pid=101, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="1.1.1.1")),
                SimpleNamespace(pid=101, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="8.8.8.8")),
                SimpleNamespace(pid=202, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="9.9.9.9")),
                SimpleNamespace(pid=303, status="LISTEN", laddr=SimpleNamespace(ip="0.0.0.0"), raddr=None),
                SimpleNamespace(pid=404, status="ESTABLISHED", laddr=SimpleNamespace(ip="127.0.0.1"), raddr=SimpleNamespace(ip="127.0.0.1")),
                SimpleNamespace(pid=505, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="4.4.4.4")),
            ]

            def _proc_factory(pid):
                if pid == 101:
                    return SimpleNamespace(name=lambda: "browser")
                if pid == 202:
                    return SimpleNamespace(name=lambda: "updater")
                if pid == 505:
                    raise psutil.NoSuchProcess(pid)
                return SimpleNamespace(name=lambda: "other")

            with patch("speedview.models.data_usage.psutil.net_connections", return_value=conns), \
                 patch("speedview.models.data_usage.psutil.Process", side_effect=_proc_factory):
                tracker.record_traffic(3000, 300)

            daily_total, daily_rows = tracker.get_daily_usage()
            self.assertEqual(daily_total, 3300)
            by_app = {r["app"]: r for r in daily_rows}
            # browser has 2/3 weight (2200), updater has 1/3 weight (1100); LISTEN, loopback, and exited PID 505 ignored
            self.assertEqual(by_app["browser"]["bytes"], 2200)
            self.assertEqual(by_app["updater"]["bytes"], 1100)
            self.assertTrue(by_app["browser"]["estimated"])
            self.assertEqual(by_app["browser"]["attribution_method"], "estimated_socket_count")

            svg = update_data_usage_svg(
                DATA_USAGE_SVG_TEMPLATE,
                format_bytes(daily_total),
                format_bytes(daily_total),
                daily_rows,
                mode="daily",
            )
            self.assertIn("Estimated", svg)
            tracker.close()

    def test_no_sockets_falls_back_to_system_network_and_handles_access_denied(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "usage.db"))
            with patch("speedview.models.data_usage.psutil.net_connections", side_effect=psutil.AccessDenied(0)):
                tracker.record_traffic(1024, 512)
            total, rows = tracker.get_daily_usage()
            self.assertEqual(total, 1536)
            self.assertEqual(rows[0]["app"], "System / Network")
            tracker.close()

    def test_schema_v1_migration_and_permissions_and_multi_instance_concurrency(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "v1.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE app_usage (
                    date TEXT NOT NULL,
                    month TEXT NOT NULL,
                    app_name TEXT NOT NULL,
                    bytes_recv INTEGER NOT NULL DEFAULT 0,
                    bytes_sent INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (date, app_name)
                )
                """
            )
            conn.execute(
                "INSERT INTO app_usage (date, month, app_name, bytes_recv, bytes_sent) VALUES ('2026-12-01', '2026-12', 'curl', 400, 100)"
            )
            conn.commit()
            conn.close()

            t1 = DataUsageTracker(db_path=db_path)
            t2 = DataUsageTracker(db_path=db_path)
            self.assertEqual(t1.get_schema_version(), 2)
            t1.record_traffic(100, 50)
            t2.record_traffic(200, 50)

            total, rows = t1.get_monthly_usage("2026-12")
            self.assertGreaterEqual(total, 500)
            self.assertTrue(any(r["app"] == "curl" and r["bytes"] == 500 for r in rows))

            if platform.system() != "Windows":
                mode = stat.S_IMODE(os.stat(db_path).st_mode)
                self.assertEqual(mode, 0o600)
                for suffix in ("-wal", "-shm"):
                    sidecar = db_path + suffix
                    if os.path.exists(sidecar):
                        self.assertEqual(stat.S_IMODE(os.stat(sidecar).st_mode), 0o600)

            t1.close()
            t2.close()

    def test_dialog_reset_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "usage.db"))
            tracker.record_traffic(4096, 1024)
            dlg = DataUsageDialog(tracker=tracker)

            # Click RESET rect (x=442, y=145 in 520x480)
            event = QMouseEvent(
                QMouseEvent.MouseButtonPress,
                QPoint(int(442 * dlg.svg_widget.width() / 520.0), int(145 * dlg.svg_widget.height() / 480.0)),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )

            with patch("speedview.ui.data_usage_dialog.QMessageBox.question", return_value=QMessageBox.No):
                dlg.handle_svg_mouse_press(event)
            total_after_no, _ = tracker.get_daily_usage()
            self.assertEqual(total_after_no, 5120)

            with patch("speedview.ui.data_usage_dialog.QMessageBox.question", return_value=QMessageBox.Yes):
                dlg.handle_svg_mouse_press(event)
            total_after_yes, _ = tracker.get_daily_usage()
            self.assertEqual(total_after_yes, 0)

            dlg.close()
            dlg.deleteLater()
            tracker.close()

    def test_dialog_bandwidth_controls_selection_validation_and_confirmation(self):
        from speedview.models.bandwidth_policy import BandwidthPolicy, BandwidthPolicyStore
        from speedview.models.firewall_app import ApplicationIdentity, BandwidthPolicyState
        from speedview.services.bandwidth_limit_service import BandwidthCapability, BandwidthLimitService

        class _StubFw:
            def discover_installed_apps(self):
                return [
                    ApplicationIdentity(
                        display_name="zero_usage_app",
                        executable_path="C:\\Apps\\zero.exe",
                        discovery_source="active_network",
                    )
                ]

        class _StubBw(BandwidthLimitService):
            def __init__(self, store_file):
                super().__init__(
                    store=BandwidthPolicyStore(store_file=store_file),
                    platform_name="Windows",
                    path_exists_fn=lambda p: p in ("C:\\Apps\\browser.exe", "C:\\Apps\\zero.exe"),
                )
                self.applied = []

            def probe_capabilities(self):
                return BandwidthCapability(
                    supported=True,
                    outbound_supported=True,
                    inbound_supported=False,
                    requires_elevation=True,
                    reason="Upload / Outbound per-app throttling available.",
                )

            def reconcile_policies(self):
                return self.store.all()

            def apply_limit(self, executable_path, display_name, limit_value, limit_unit="Mbps"):
                pol = BandwidthPolicy.create(
                    executable_path=executable_path,
                    display_name=display_name,
                    limit_value=limit_value,
                    limit_unit=limit_unit,
                    state=BandwidthPolicyState.ACTIVE,
                )
                self.store.upsert(pol)
                self.applied.append(pol)
                return pol

        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "usage.db"))
            conns = [
                SimpleNamespace(pid=101, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="1.1.1.1"))
            ]
            with patch("speedview.models.data_usage.psutil.net_connections", return_value=conns), \
                 patch("speedview.models.data_usage.psutil.Process", return_value=SimpleNamespace(name=lambda: "browser", exe=lambda: "C:\\Apps\\browser.exe")):
                tracker.record_traffic(2048, 512)

            bw_svc = _StubBw(os.path.join(tmpdir, "bw.json"))
            dlg = DataUsageDialog(tracker=tracker, bandwidth_service=bw_svc, firewall_service=_StubFw(), auto_sync=False)
            dlg.show()
            cap = bw_svc.probe_capabilities()
            dlg._on_sync_completed(cap, [], _StubFw().discover_installed_apps(), "")

            # DataUsageDialog stays compact with NO inline bandwidth limit panel and true 1:1 SVG aspect ratio
            self.assertFalse(hasattr(dlg, "control_card"))
            self.assertEqual(dlg.height(), 548)
            self.assertEqual(dlg.svg_widget.width(), 520)
            self.assertEqual(dlg.svg_widget.height(), 480)
            self.assertIn("Estimated", DATA_USAGE_SVG_TEMPLATE)
            self.assertIsNone(dlg._limit_dialog)

            # Clicking the first app row inside the SVG usage table opens the separate limit dialog
            row_pos = QPoint(int(200 * dlg.svg_widget.width() / 520.0), int(220 * dlg.svg_widget.height() / 480.0))
            row_event = QMouseEvent(
                QEvent.MouseButtonPress,
                row_pos,
                row_pos,
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            dlg.handle_svg_mouse_press(row_event)
            self.assertEqual(dlg.height(), 548)
            limit_dlg = dlg._limit_dialog
            self.assertIsNotNone(limit_dlg)
            self.assertTrue(limit_dlg.isVisible())
            self.assertEqual(limit_dlg.app_name, "browser")
            self.assertIn("estimated", limit_dlg.note_label.text().lower())
            self.assertIn("inbound", limit_dlg.note_label.text().lower())
            limit_dlg.close()

            # Opening the dialog for a 0-usage discovered app works cleanly
            zero_dlg = dlg.open_limit_dialog("zero_usage_app")
            self.assertEqual(zero_dlg.app_name, "zero_usage_app")
            self.assertEqual(zero_dlg.executable_path, "C:\\Apps\\zero.exe")

            # Invalid limits (0, negative, NaN, inf, text) must be rejected cleanly
            for bad_input in ("0", "-5", "NaN", "inf", "abc"):
                zero_dlg.limit_input.setText(bad_input)
                zero_dlg.apply_limit()
                self.assertEqual(bw_svc.applied, [])

            # Confirmation No cancels without applying
            zero_dlg.limit_input.setText("2.5")
            zero_dlg.unit_combo.setCurrentText("Mbps")
            with patch("speedview.ui.app_bandwidth_limit_dialog.QMessageBox.question", return_value=QMessageBox.No):
                zero_dlg.apply_limit()
            self.assertEqual(bw_svc.applied, [])

            # Confirmation Yes triggers async apply and verifies ACTIVE badge
            with patch("speedview.ui.app_bandwidth_limit_dialog.QMessageBox.question", return_value=QMessageBox.Yes):
                zero_dlg.apply_limit()
            if zero_dlg._action_worker:
                zero_dlg._action_worker.wait(2000)
            for _ in range(20):
                self._app.processEvents()

            self.assertEqual(len(bw_svc.applied), 1)
            self.assertEqual(zero_dlg.policy_status_badge.text(), BandwidthPolicyState.ACTIVE.value)

            # Usage tracking continues working independently of policy enforcement
            tracker.record_traffic(512, 512)
            total_now, _ = tracker.get_daily_usage()
            self.assertEqual(total_now, 3584)

            zero_dlg.close()
            dlg.close()
            dlg.deleteLater()
            tracker.close()

    def test_sv01_equal_sockets_allocation_remains_estimated_and_decoupled_from_enforcement(self):
        """SV-01: Equal socket counts allocate equally regardless of true byte volume, stay labelled Estimated, and never drive enforcement."""
        import inspect
        import speedview.services.bandwidth_limit_service as bw_mod
        import speedview.platform.windows.windivert_engine as wd_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "usage.db"))
            # Two apps each hold 1 active non-loopback socket even if one app transfers 99% of bytes
            conns = [
                SimpleNamespace(pid=11, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="1.1.1.1")),
                SimpleNamespace(pid=22, status="ESTABLISHED", laddr=SimpleNamespace(ip="192.168.1.5"), raddr=SimpleNamespace(ip="8.8.8.8")),
            ]

            def _proc_factory(pid):
                if pid == 11:
                    return SimpleNamespace(name=lambda: "heavy_downloader", exe=lambda: "C:\\Apps\\heavy.exe")
                return SimpleNamespace(name=lambda: "idle_socket_app", exe=lambda: "C:\\Apps\\idle.exe")

            with patch("speedview.models.data_usage.psutil.net_connections", return_value=conns), \
                 patch("speedview.models.data_usage.psutil.Process", side_effect=_proc_factory):
                tracker.record_traffic(10_000, 2_000)

            daily_total, daily_rows = tracker.get_daily_usage()
            self.assertEqual(daily_total, 12_000)
            by_app = {r["app"]: r for r in daily_rows}
            # 1:1 socket weight -> 50/50 split despite differing real byte rates
            self.assertEqual(by_app["heavy_downloader"]["bytes"], 6000)
            self.assertEqual(by_app["idle_socket_app"]["bytes"], 6000)
            for row in daily_rows:
                self.assertTrue(row["estimated"])
                self.assertEqual(row["attribution_method"], "estimated_socket_count")

            svg = update_data_usage_svg(
                DATA_USAGE_SVG_TEMPLATE,
                format_bytes(daily_total),
                format_bytes(daily_total),
                daily_rows,
                mode="daily",
            )
            self.assertIn("Estimated", svg)
            self.assertNotIn("Actual per-process bytes", svg)

            # Assert enforcement modules never import or consume estimated DataUsageTracker metrics
            bw_src = inspect.getsource(bw_mod)
            wd_src = inspect.getsource(wd_mod)
            self.assertNotIn("DataUsageTracker", bw_src)
            self.assertNotIn("estimated_socket_count", bw_src)
            self.assertNotIn("DataUsageTracker", wd_src)

            dlg = DataUsageDialog(tracker=tracker, auto_sync=False)
            limit_dlg = dlg.open_limit_dialog("heavy_downloader")
            self.assertIn("estimated", limit_dlg.note_label.text().lower())
            self.assertIn("est. usage", limit_dlg.usage_label.text().lower())
            limit_dlg.close()
            dlg.close()
            dlg.deleteLater()
            tracker.close()


if __name__ == "__main__":
    unittest.main()
