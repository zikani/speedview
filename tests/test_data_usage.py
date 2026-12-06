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
from PyQt5.QtCore import QPoint, Qt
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


if __name__ == "__main__":
    unittest.main()
