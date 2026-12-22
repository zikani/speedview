import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from speedview.models.data_usage import DataUsageTracker
from speedview.platform.windows.process_byte_accounting import (
    ESTIMATED_FALLBACK_METHOD,
    EXACT_ETW_METHOD,
    EXACT_WINDIVERT_METHOD,
    MODE_ESTIMATED_FALLBACK,
    MODE_EXACT_ETW,
    MODE_EXACT_WINDIVERT,
    ProcessByteAccountingService,
    WindowsEtwNetworkAccountant,
    format_rate_bps,
)
from speedview.platform.windows.windivert_engine import PROTOCOL_TCP, WindivertEngine
from speedview.ui.resources.svg_templates import DATA_USAGE_SVG_TEMPLATE
from speedview.utils.svg_utils import update_data_usage_svg


class _StubEtwBackend:
    available = True
    reason = "Stub ETW active"

    def __init__(self, batches):
        self._batches = list(batches)
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        return True

    def stop(self):
        self.stopped = True

    def drain_events(self):
        return self._batches.pop(0) if self._batches else []


class TestProcessByteAccounting(unittest.TestCase):
    def test_format_rate_bps(self):
        self.assertEqual(format_rate_bps(0), "0 B/s")
        self.assertEqual(format_rate_bps(512), "512 B/s")
        self.assertEqual(format_rate_bps(2048), "2.0 KB/s")
        self.assertEqual(format_rate_bps(3 * 1024 * 1024), "3.0 MB/s")

    def test_etw_accountant_binds_pid_to_create_time_and_evicts_on_reuse(self):
        procs = {
            42: SimpleNamespace(
                exe=lambda: "C:\\Apps\\browser.exe",
                name=lambda: "browser.exe",
                create_time=lambda: 100.0,
            )
        }
        backend = _StubEtwBackend(
            [
                [{"pid": 42, "recv": 4000, "sent": 1000}],
                [{"pid": 42, "recv": 2000, "sent": 500}],
            ]
        )
        etw = WindowsEtwNetworkAccountant(
            backend=backend,
            platform_name="Windows",
            process_factory_fn=lambda pid: procs[pid],
            monotonic_fn=lambda: 10.0,
        )
        svc = ProcessByteAccountingService(etw_accountant=etw, monotonic_fn=lambda: 10.0)

        mode, method, deltas = svc.sample_deltas(now=10.0)
        self.assertEqual(mode, MODE_EXACT_ETW)
        self.assertEqual(method, EXACT_ETW_METHOD)
        self.assertEqual(len(deltas), 1)
        entry = next(iter(deltas.values()))
        self.assertEqual(entry["recv"], 4000)
        self.assertEqual(entry["sent"], 1000)
        self.assertEqual(entry["display_name"], "browser.exe")

        # PID 42 reused by a different executable with new create_time
        procs[42] = SimpleNamespace(
            exe=lambda: "C:\\Apps\\updater.exe",
            name=lambda: "updater.exe",
            create_time=lambda: 200.0,
        )
        mode2, _method2, deltas2 = svc.sample_deltas(now=12.0)
        self.assertEqual(mode2, MODE_EXACT_ETW)
        entry2 = next(iter(deltas2.values()))
        self.assertEqual(entry2["display_name"], "updater.exe")
        self.assertEqual(entry2["recv"], 2000)
        rates = svc.get_rate_for_app(display_name="updater.exe")
        self.assertAlmostEqual(rates["down_bps"], 1000.0)
        self.assertFalse(rates["estimated"])

        svc.shutdown()
        self.assertTrue(backend.stopped)

    def test_windivert_status_app_bytes_deltas_restart_reset_and_stale_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = os.path.join(tmpdir, "wd.json")
            now_wall = [1000.0]

            svc = ProcessByteAccountingService(
                etw_accountant=WindowsEtwNetworkAccountant(platform_name="Linux"),
                windivert_status_path=status_path,
                monotonic_fn=lambda: now_wall[0],
                wall_time_fn=lambda: now_wall[0],
                stale_seconds=15.0,
            )

            # Missing status file -> honest fallback
            mode, method, deltas = svc.sample_deltas(now=100.0)
            self.assertEqual(mode, MODE_ESTIMATED_FALLBACK)
            self.assertEqual(method, ESTIMATED_FALLBACK_METHOD)
            self.assertEqual(deltas, {})

            # Fresh running WinDivert payload with app_bytes
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "status": "running",
                        "updated_at": 1000.0,
                        "app_bytes": {
                            "c:/apps/app.exe": {
                                "recv": 10_000,
                                "sent": 2_000,
                                "display_name": "app.exe",
                                "executable_path": "C:\\Apps\\app.exe",
                            }
                        },
                    },
                    f,
                )
            mode, method, deltas = svc.sample_deltas(now=101.0)
            self.assertEqual(mode, MODE_EXACT_WINDIVERT)
            self.assertEqual(method, EXACT_WINDIVERT_METHOD)
            self.assertEqual(deltas["c:/apps/app.exe"]["recv"], 10_000)

            # Next sample computes incremental delta
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "status": "running",
                        "updated_at": 1002.0,
                        "app_bytes": {
                            "c:/apps/app.exe": {
                                "recv": 14_000,
                                "sent": 3_000,
                                "display_name": "app.exe",
                                "executable_path": "C:\\Apps\\app.exe",
                            }
                        },
                    },
                    f,
                )
            now_wall[0] = 1002.0
            _m, _meth, deltas2 = svc.sample_deltas(now=103.0)
            self.assertEqual(deltas2["c:/apps/app.exe"]["recv"], 4_000)
            self.assertEqual(deltas2["c:/apps/app.exe"]["sent"], 1_000)

            # Engine restart resets counters downward -> report full new value as delta
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "status": "running",
                        "updated_at": 1004.0,
                        "app_bytes": {
                            "c:/apps/app.exe": {
                                "recv": 500,
                                "sent": 100,
                                "display_name": "app.exe",
                                "executable_path": "C:\\Apps\\app.exe",
                            }
                        },
                    },
                    f,
                )
            now_wall[0] = 1004.0
            _m, _meth, deltas3 = svc.sample_deltas(now=105.0)
            self.assertEqual(deltas3["c:/apps/app.exe"]["recv"], 500)

            # Stale status file falls back honestly
            now_wall[0] = 2000.0
            mode4, _m4, deltas4 = svc.sample_deltas(now=200.0)
            self.assertEqual(mode4, MODE_ESTIMATED_FALLBACK)
            self.assertEqual(deltas4, {})

    def test_data_usage_tracker_distinguishes_exact_and_estimated_rows(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tracker = DataUsageTracker(db_path=os.path.join(tmpdir, "usage.db"))
            tracker.record_exact_process_bytes(
                {
                    "c:/apps/game.exe": {
                        "recv": 5000,
                        "sent": 1000,
                        "display_name": "game.exe",
                        "executable_path": "C:\\Apps\\game.exe",
                    }
                },
                attribution_method=EXACT_ETW_METHOD,
            )
            total, rows = tracker.get_daily_usage()
            self.assertEqual(total, 6000)
            self.assertFalse(rows[0]["estimated"])
            self.assertEqual(rows[0]["attribution_method"], EXACT_ETW_METHOD)

            summary = DataUsageTracker.summarize_rows_accounting(rows)
            self.assertTrue(summary["exact"])
            self.assertEqual(summary["label"], "Exact • ETW")

            svg = update_data_usage_svg(
                DATA_USAGE_SVG_TEMPLATE,
                "6.00 KB",
                "6.00 KB",
                rows,
                mode="daily",
                live_rates={"game.exe": {"down_bps": 2048.0, "up_bps": 512.0}},
                accounting_label=summary["label"],
            )
            self.assertIn("Exact • ETW", svg)
            self.assertIn("↓2.0 KB/s ↑512 B/s", svg)
            tracker.close()

    def test_windivert_engine_exposes_app_bytes_in_status_payload(self):
        sent_packets = []

        class _StubDivert:
            def send(self, pkt, recalculate_checksum=False):
                sent_packets.append(pkt)

        class _StubConnTable:
            conn_enum_errors = 0
            pid_lookup_errors = 0
            _last_rebuild_ok = True

            def resolve_flow(self, *args, **kwargs):
                return "c:/apps/stream.exe", "matched"

            def get_exe_path(self, key):
                return "C:\\Apps\\stream.exe"

        engine = WindivertEngine(conn_table=_StubConnTable())
        engine._divert = _StubDivert()
        pkt = SimpleNamespace(
            protocol=PROTOCOL_TCP,
            is_outbound=False,
            src_addr="1.1.1.1",
            src_port=443,
            dst_addr="192.168.1.2",
            dst_port=51234,
            raw=b"x" * 1200,
        )
        engine._handle_packet(pkt, now=1.0)
        payload = engine._status_payload("running")
        self.assertIn("app_bytes", payload)
        self.assertEqual(payload["app_bytes"]["c:/apps/stream.exe"]["recv"], 1200)
        self.assertEqual(payload["app_bytes"]["c:/apps/stream.exe"]["display_name"], "stream.exe")
        self.assertEqual(len(sent_packets), 1)


if __name__ == "__main__":
    unittest.main()
