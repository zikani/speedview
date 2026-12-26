import json
import os
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from speedview.models.bandwidth_policy import BandwidthPolicy
from speedview.models.firewall_app import canonical_identity_key
from speedview.platform.windows.windivert_engine import (
    PROTOCOL_TCP,
    TokenBucket,
    WindivertEngine,
    _ConnectionTable,
    _norm_ip,
    _protocol_number,
)
from speedview.platform.windows.windivert_provider import WindowsWindivertProvider


def _make_policy(exe="C:\\Apps\\demo.exe", kbps=8000):
    return BandwidthPolicy.create(
        executable_path=exe,
        display_name="demo",
        limit_value=kbps / 1000.0,
        limit_unit="Mbps",
    )


def _make_packet(outbound=True, proto=6, size=1400):
    return SimpleNamespace(
        is_outbound=outbound,
        protocol=proto,
        src_addr="192.168.1.10",
        src_port=50000,
        dst_addr="93.184.216.34",
        dst_port=443,
        raw=b"\x00" * size,
    )


class _FakeDivert:
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, packet, recalculate_checksum=True):
        self.sent.append(packet)
        return len(packet.raw)

    def recv(self, timeout=None):
        raise TimeoutError()

    def close(self):
        self.closed = True


class _FakeStore:
    def __init__(self, policies):
        self._policies = policies

    def load(self):
        return dict(self._policies)

    def all(self):
        return list(self._policies.values())

    def save(self, policies):
        self._policies = dict(policies)


class TestTokenBucket(unittest.TestCase):
    def test_allows_within_rate_and_blocks_burst_over_capacity(self):
        bucket = TokenBucket(1000.0)
        self.assertTrue(bucket.allow(500, now=bucket.updated))
        self.assertTrue(bucket.allow(500, now=bucket.updated))
        self.assertFalse(bucket.allow(1, now=bucket.updated))

    def test_refills_over_time(self):
        bucket = TokenBucket(1000.0)
        bucket.allow(1000, now=bucket.updated)
        self.assertFalse(bucket.allow(1, now=bucket.updated))
        later = bucket.updated + 0.5
        self.assertTrue(bucket.allow(400, now=later))
        self.assertFalse(bucket.allow(200, now=later))


class TestConnectionTable(unittest.TestCase):
    def _conn(self, pid, laddr, raddr, ctype=socket.SOCK_STREAM, status="ESTABLISHED"):
        return SimpleNamespace(pid=pid, type=ctype, status=status, laddr=laddr, raddr=raddr)

    def test_maps_outbound_and_inbound_flow_to_pid_and_exe(self):
        exe = "C:\\Apps\\demo.exe"
        conns = [self._conn(4321, ("192.168.1.10", 50000), ("93.184.216.34", 443))]

        def fake_connections(kind="inet"):
            return conns

        def fake_process(pid):
            return SimpleNamespace(exe=lambda: exe)

        table = _ConnectionTable(
            net_connections_fn=fake_connections,
            process_factory_fn=fake_process,
            monotonic_fn=lambda: 1000.0,
        )
        key = table.exe_key_for_flow(
            PROTOCOL_TCP, "192.168.1.10", 50000, "93.184.216.34", 443, now=1000.0
        )
        self.assertEqual(key, canonical_identity_key(exe))

        # Inbound packets resolve to the same flow key: the local endpoint is
        # always the connection's laddr regardless of packet direction.
        key_in = table.exe_key_for_flow(
            PROTOCOL_TCP, "192.168.1.10", 50000, "93.184.216.34", 443, now=1000.0
        )
        self.assertEqual(key_in, canonical_identity_key(exe))

        # Reversed endpoints (remote treated as local) must not match.
        key_rev = table.exe_key_for_flow(
            PROTOCOL_TCP, "93.184.216.34", 443, "192.168.1.10", 50000, now=1000.0
        )
        self.assertIsNone(key_rev)

    def test_unmatched_flow_returns_none(self):
        table = _ConnectionTable(
            net_connections_fn=lambda kind="inet": [],
            process_factory_fn=lambda pid: SimpleNamespace(exe=lambda: None),
            monotonic_fn=lambda: 1.0,
        )
        self.assertIsNone(
            table.exe_key_for_flow(PROTOCOL_TCP, "10.0.0.1", 1, "10.0.0.2", 2, now=1.0)
        )

    def test_access_denied_process_yields_none(self):
        def fake_connections(kind="inet"):
            return [SimpleNamespace(pid=4, type=socket.SOCK_STREAM, status="ESTABLISHED",
                                    laddr=("10.0.0.1", 1000), raddr=("10.0.0.2", 80))]

        def fake_process(pid):
            raise PermissionError("denied")

        table = _ConnectionTable(
            net_connections_fn=fake_connections,
            process_factory_fn=fake_process,
            monotonic_fn=lambda: 5.0,
        )
        exe_key, reason = table.resolve_flow(PROTOCOL_TCP, "10.0.0.1", 1000, "10.0.0.2", 80, now=5.0)
        self.assertIsNone(exe_key)
        self.assertEqual(reason, "pid_lookup_failed")
        self.assertGreaterEqual(table.pid_lookup_errors, 1)

    def test_sv02_pid_reuse_within_ttl_invalidates_stale_exe_mapping(self):
        """SV-02: Reused PID within PID_EXE_TTL_SECONDS must never inherit prior executable's identity."""
        throttled_exe = "C:\\Apps\\throttled.exe"
        unthrottled_exe = "C:\\Apps\\browser.exe"
        proc_state = {
            4242: {"create_time": 100.0, "exe": throttled_exe},
        }
        conns = [self._conn(4242, ("192.168.1.10", 51000), ("1.1.1.1", 443))]

        def fake_process(pid):
            info = proc_state.get(pid)
            if info is None:
                raise ProcessLookupError(pid)
            return SimpleNamespace(
                exe=lambda: info["exe"],
                create_time=lambda: info["create_time"],
            )

        now_clock = {"t": 1000.0}
        table = _ConnectionTable(
            net_connections_fn=lambda kind="inet": conns,
            process_factory_fn=fake_process,
            monotonic_fn=lambda: now_clock["t"],
        )

        first_key = table.exe_key_for_flow(
            PROTOCOL_TCP, "192.168.1.10", 51000, "1.1.1.1", 443, now=now_clock["t"]
        )
        self.assertEqual(first_key, canonical_identity_key(throttled_exe))

        # OS terminates PID 4242 and immediately reuses PID 4242 for a DIFFERENT executable
        # within 2 seconds (well inside PID_EXE_TTL_SECONDS = 300s).
        now_clock["t"] = 1002.0
        proc_state[4242] = {"create_time": 200.5, "exe": unthrottled_exe}

        second_key = table.exe_key_for_flow(
            PROTOCOL_TCP, "192.168.1.10", 51000, "1.1.1.1", 443, now=now_clock["t"]
        )
        self.assertEqual(second_key, canonical_identity_key(unthrottled_exe))
        self.assertNotEqual(second_key, first_key)

    def test_sv02_process_exit_access_denied_and_rapid_churn_evict_cache(self):
        conns = [self._conn(777, ("192.168.1.10", 60000), ("8.8.8.8", 443))]
        state = {"mode": "alive", "exe": "C:\\Apps\\one.exe", "ct": 50.0}

        def fake_process(pid):
            if pid != 777:
                raise ProcessLookupError(pid)
            if state["mode"] == "exited":
                raise ProcessLookupError("process exited")
            if state["mode"] == "denied":
                raise PermissionError("access denied")
            return SimpleNamespace(exe=lambda: state["exe"], create_time=lambda: state["ct"])

        table = _ConnectionTable(
            net_connections_fn=lambda kind="inet": conns,
            process_factory_fn=fake_process,
            monotonic_fn=lambda: 100.0,
        )
        self.assertEqual(
            table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 60000, "8.8.8.8", 443, now=100.0),
            canonical_identity_key("C:\\Apps\\one.exe"),
        )
        self.assertIn(777, table._pid_exe)

        # Process exits -> cached entry must be evicted and flow yields None
        state["mode"] = "exited"
        self.assertIsNone(
            table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 60000, "8.8.8.8", 443, now=100.1)
        )
        self.assertNotIn(777, table._pid_exe)

        # Process comes back on same PID with new create_time during churn, then becomes access-denied
        state.update({"mode": "alive", "exe": "C:\\Apps\\two.exe", "ct": 99.0})
        self.assertEqual(
            table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 60000, "8.8.8.8", 443, now=100.2),
            canonical_identity_key("C:\\Apps\\two.exe"),
        )
        state["mode"] = "denied"
        self.assertIsNone(
            table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 60000, "8.8.8.8", 443, now=100.3)
        )
        self.assertNotIn(777, table._pid_exe)


class TestEngine(unittest.TestCase):
    def _engine(self, policies, tmpdir, conn_table=None):
        store = _FakeStore(policies)
        divert = _FakeDivert()
        exe = "C:\\Apps\\demo.exe"
        conns = [
            SimpleNamespace(
                pid=99,
                type=socket.SOCK_STREAM,
                status="ESTABLISHED",
                laddr=("192.168.1.10", 50000),
                raddr=("93.184.216.34", 443),
            )
        ]
        if conn_table is None:
            conn_table = _ConnectionTable(
                net_connections_fn=lambda kind="inet": conns,
                process_factory_fn=lambda pid: SimpleNamespace(
                    exe=lambda: exe,
                    create_time=lambda: 1234.0,
                ),
                monotonic_fn=lambda: 50.0,
            )
        engine = WindivertEngine(
            store=store,
            status_path=os.path.join(tmpdir, "status.json"),
            stop_path=os.path.join(tmpdir, "stop.flag"),
            divert_factory=lambda: divert,
            conn_table=conn_table,
            monotonic_fn=lambda: 50.0,
            wall_time_fn=lambda: 1700000000.0,
            sleep_fn=lambda s: None,
        )
        engine._divert = divert
        return engine, divert

    def test_reload_rules_builds_buckets_and_status(self):
        with tempfile.TemporaryDirectory() as td:
            pol = _make_policy()
            engine, _ = self._engine({canonical_identity_key(pol.executable_path): pol}, td)
            engine._reload_rules(50.0)
            self.assertIn(canonical_identity_key(pol.executable_path), engine._rules)
            expected_bps = max(1, pol.bits_per_second // 8)
            self.assertEqual(engine._rules[canonical_identity_key(pol.executable_path)], expected_bps)
            self.assertIn((canonical_identity_key(pol.executable_path), "up"), engine._buckets)
            self.assertIn((canonical_identity_key(pol.executable_path), "down"), engine._buckets)

            engine._write_status("running")
            with open(engine.status_path, "r", encoding="utf-8") as f:
                status = json.load(f)
            self.assertEqual(status["status"], "running")
            self.assertFalse(status["degraded"])
            self.assertEqual(len(status["rules"]), 1)
            self.assertEqual(status["rules"][0]["key"], canonical_identity_key(pol.executable_path))

    def test_shaped_packet_dropped_then_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            pol = _make_policy(kbps=8)  # 8000 bps -> 1000 B/s
            engine, divert = self._engine({canonical_identity_key(pol.executable_path): pol}, td)
            engine._reload_rules(50.0)
            # Shrink bucket so the first packet is dropped deterministically
            key = canonical_identity_key(pol.executable_path)
            engine._buckets[(key, "up")].tokens = 0.0

            pkt = _make_packet(outbound=True, size=1400)
            allowed = engine._handle_packet(pkt, 50.0)
            self.assertFalse(allowed)
            self.assertEqual(len(divert.sent), 0)
            self.assertEqual(engine._stats["packets_dropped"], 1)

            # Unrelated packet with unknown flow passes through and increments bypass counter
            other = _make_packet(outbound=True)
            other.dst_port = 12345
            allowed2 = engine._handle_packet(other, 50.0)
            self.assertTrue(allowed2)
            self.assertEqual(len(divert.sent), 1)
            self.assertEqual(engine._stats["packets_bypassed_unknown"], 1)

    def test_sv03_conn_enum_failure_and_handler_exception_report_degraded_and_fail_open_stats(self):
        with tempfile.TemporaryDirectory() as td:
            pol = _make_policy(kbps=8)

            def broken_conns(kind="inet"):
                raise OSError("net_connections failed")

            conn_table = _ConnectionTable(
                net_connections_fn=broken_conns,
                process_factory_fn=lambda pid: SimpleNamespace(exe=lambda: pol.executable_path, create_time=lambda: 1.0),
                monotonic_fn=lambda: 50.0,
            )
            engine, divert = self._engine(
                {canonical_identity_key(pol.executable_path): pol},
                td,
                conn_table=conn_table,
            )
            engine._reload_rules(50.0)

            pkt = _make_packet(outbound=True, size=100)
            self.assertTrue(engine._handle_packet(pkt, 50.0))
            self.assertEqual(engine._stats["packets_bypassed_unknown"], 1)
            self.assertEqual(engine._stats["conn_enum_errors"], 1)
            self.assertTrue(engine.is_degraded())

            # Trigger packet-handler exception to verify fail-open error counter & degraded payload
            def explode_resolve(*args, **kwargs):
                raise RuntimeError("packet table boom")

            conn_table.resolve_flow = explode_resolve
            self.assertTrue(engine._handle_packet(pkt, 50.0))
            self.assertEqual(engine._stats["packets_bypassed_error"], 1)

            engine._write_status("running")
            with open(engine.status_path, "r", encoding="utf-8") as f:
                status = json.load(f)
            self.assertEqual(status["status"], "degraded")
            self.assertTrue(status["degraded"])
            self.assertEqual(status["fail_open_policy"], "passthrough")
            self.assertGreaterEqual(status["stats"]["packets_bypassed_unknown"], 1)
            self.assertEqual(status["stats"]["packets_bypassed_error"], 1)

    def test_sv03_access_denied_pid_attribution_marks_engine_degraded(self):
        with tempfile.TemporaryDirectory() as td:
            pol = _make_policy(kbps=8)
            conns = [
                SimpleNamespace(
                    pid=44,
                    type=socket.SOCK_STREAM,
                    status="ESTABLISHED",
                    laddr=("192.168.1.10", 50000),
                    raddr=("93.184.216.34", 443),
                )
            ]

            def denied_proc(pid):
                raise PermissionError("Access is denied")

            conn_table = _ConnectionTable(
                net_connections_fn=lambda kind="inet": conns,
                process_factory_fn=denied_proc,
                monotonic_fn=lambda: 50.0,
            )
            engine, _divert = self._engine(
                {canonical_identity_key(pol.executable_path): pol},
                td,
                conn_table=conn_table,
            )
            engine._reload_rules(50.0)
            pkt = _make_packet(outbound=True, size=200)
            self.assertTrue(engine._handle_packet(pkt, 50.0))
            self.assertEqual(engine._stats["pid_lookup_errors"], 1)
            self.assertEqual(engine._stats["packets_bypassed_unknown"], 1)
            self.assertTrue(engine.is_degraded())
            self.assertEqual(engine._effective_runtime_status(), "degraded")

    def test_disabled_policy_not_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            pol = _make_policy()
            pol.enabled = False
            engine, divert = self._engine({canonical_identity_key(pol.executable_path): pol}, td)
            engine._reload_rules(50.0)
            self.assertEqual(engine._rules, {})
            pkt = _make_packet(outbound=True)
            self.assertTrue(engine._handle_packet(pkt, 50.0))
            self.assertEqual(len(divert.sent), 1)

    def test_unbound_udp_quic_socket_attribution_and_directional_rate(self):
        quic_exe = "C:\\Program Files\\Browser\\chrome.exe"
        conns = [
            SimpleNamespace(
                pid=888,
                type=socket.SOCK_DGRAM,
                status="NONE",
                laddr=("0.0.0.0", 55123),
                raddr=(),
            )
        ]
        table = _ConnectionTable(
            net_connections_fn=lambda kind="inet": conns,
            process_factory_fn=lambda pid: SimpleNamespace(exe=lambda: quic_exe, create_time=lambda: 77.0),
            monotonic_fn=lambda: 50.0,
        )
        # UDP flow to any remote IP:443 (QUIC) resolves via local endpoint fallback
        resolved = table.exe_key_for_flow(
            17, "192.168.1.10", 55123, "142.250.1.100", 443, now=50.0
        )
        self.assertEqual(resolved, canonical_identity_key(quic_exe))

        # Directional download-only policy throttles inbound ("down") and leaves outbound ("up") uncapped
        with tempfile.TemporaryDirectory() as td:
            pol = BandwidthPolicy.create(
                executable_path=quic_exe,
                display_name="Chrome",
                limit_value=8,
                limit_unit="Kbps",
                direction="inbound",
            )
            engine, divert = self._engine({canonical_identity_key(quic_exe): pol}, td, conn_table=table)
            engine._reload_rules(50.0)
            key = canonical_identity_key(quic_exe)
            self.assertIn((key, "down"), engine._buckets)
            self.assertNotIn((key, "up"), engine._buckets)
            engine._buckets[(key, "down")].tokens = 0.0

            # Inbound packet over empty bucket -> dropped
            in_pkt = SimpleNamespace(
                is_outbound=False,
                protocol=17,
                src_addr="142.250.1.100",
                src_port=443,
                dst_addr="192.168.1.10",
                dst_port=55123,
                raw=b"\x00" * 1200,
            )
            self.assertFalse(engine._handle_packet(in_pkt, 50.0))

            # Outbound packet for inbound-only rule -> passed through uncapped
            out_pkt = SimpleNamespace(
                is_outbound=True,
                protocol=17,
                src_addr="192.168.1.10",
                src_port=55123,
                dst_addr="142.250.1.100",
                dst_port=443,
                raw=b"\x00" * 1200,
            )
            self.assertTrue(engine._handle_packet(out_pkt, 50.0))
            self.assertEqual(len(divert.sent), 1)


class TestProvider(unittest.TestCase):
    def test_probe_unsupported_off_windows(self):
        prov = WindowsWindivertProvider(platform_name="Linux")
        cap = prov.probe_capabilities()
        self.assertFalse(cap.supported)
        self.assertFalse(cap.inbound_supported)

    def test_probe_supported_with_fake_module(self):
        prov = WindowsWindivertProvider(
            platform_name="Windows",
            is_admin_fn=lambda: False,
            module_probe_fn=lambda: (True, ""),
        )
        cap = prov.probe_capabilities()
        self.assertTrue(cap.supported)
        self.assertTrue(cap.inbound_supported)
        self.assertTrue(cap.outbound_supported)
        self.assertTrue(cap.requires_elevation)

    def test_engine_status_stale_file_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            status_path = os.path.join(td, "status.json")
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump({"pid": 999999, "updated_at": 1.0, "status": "running", "rules": []}, f)
            prov = WindowsWindivertProvider(
                platform_name="Windows",
                status_path=status_path,
                wall_time_fn=lambda: 10_000.0,
                pid_exists_fn=lambda pid: False,
            )
            self.assertIsNone(prov.engine_status())

    def test_ensure_engine_running_launches_and_waits(self):
        with tempfile.TemporaryDirectory() as td:
            status_path = os.path.join(td, "status.json")
            stop_path = os.path.join(td, "stop.flag")
            launched = []

            def fake_launcher(argv):
                launched.append(argv)
                # simulate engine writing a heartbeat
                with open(status_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "pid": os.getpid(),
                            "updated_at": 5000.0,
                            "status": "running",
                            "rules": [],
                        },
                        f,
                    )

            clock = {"t": 0.0}

            def fake_sleep(s):
                clock["t"] += s

            prov = WindowsWindivertProvider(
                platform_name="Windows",
                is_admin_fn=lambda: True,
                module_probe_fn=lambda: (True, ""),
                status_path=status_path,
                stop_path=stop_path,
                launcher_fn=fake_launcher,
                monotonic_fn=lambda: clock["t"],
                wall_time_fn=lambda: 5000.0,
                sleep_fn=fake_sleep,
            )
            status = prov.ensure_engine_running(timeout=5.0)
            self.assertEqual(status["status"], "running")
            self.assertEqual(len(launched), 1)
            self.assertIn("--windivert-engine", launched[0])

    def test_sv03_service_and_dialog_reflect_degraded_windivert_state(self):
        from PyQt5.QtWidgets import QApplication
        from speedview.models.bandwidth_policy import BandwidthPolicyStore
        from speedview.models.data_usage import DataUsageTracker
        from speedview.models.firewall_app import ApplicationIdentity, BandwidthPolicyState
        from speedview.services.bandwidth_limit_service import BandwidthLimitService
        from speedview.ui.data_usage_dialog import DataUsageDialog

        app_instance = QApplication.instance() or QApplication(sys.argv)
        exe = "C:\\Apps\\demo.exe"
        key = canonical_identity_key(exe)
        with tempfile.TemporaryDirectory() as td:
            store_file = os.path.join(td, "bw.json")
            status_path = os.path.join(td, "status.json")
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "updated_at": 5000.0,
                        "status": "degraded",
                        "degraded": True,
                        "degraded_reason": "Connection enumeration failed; unattributed flows fail open.",
                        "rules": [
                            {
                                "key": key,
                                "executable_path": exe,
                                "display_name": "demo",
                                "enabled": True,
                                "bytes_per_second": 250000,
                            }
                        ],
                    },
                    f,
                )

            prov = WindowsWindivertProvider(
                platform_name="Windows",
                is_admin_fn=lambda: True,
                module_probe_fn=lambda: (True, ""),
                status_path=status_path,
                wall_time_fn=lambda: 5000.0,
            )
            svc = BandwidthLimitService(
                store=BandwidthPolicyStore(store_file=store_file),
                platform_name="Windows",
                path_exists_fn=lambda p: p == exe,
                windivert_provider=prov,
            )
            applied = svc.apply_limit(exe, "demo", 2, "Mbps")
            self.assertEqual(applied.state, BandwidthPolicyState.DEGRADED)
            self.assertIn("fail open", applied.last_error.lower())

            reconciled = svc.reconcile_policies()
            self.assertEqual(reconciled[0].state, BandwidthPolicyState.DEGRADED)

            class _StubFw:
                def discover_installed_apps(self):
                    return [ApplicationIdentity(display_name="demo", executable_path=exe, discovery_source="active")]

            tracker = DataUsageTracker(db_path=os.path.join(td, "usage.db"))
            dlg = DataUsageDialog(tracker=tracker, bandwidth_service=svc, firewall_service=_StubFw(), auto_sync=False)
            dlg._on_sync_completed(svc.probe_capabilities(), reconciled, _StubFw().discover_installed_apps(), "")
            limit_dlg = dlg.open_limit_dialog("demo")
            self.assertEqual(limit_dlg.policy_status_badge.text(), BandwidthPolicyState.DEGRADED.value)
            self.assertIn("degraded", limit_dlg.status_label.text().lower())
            limit_dlg.close()
            dlg.close()
            dlg.deleteLater()
            app_instance.processEvents()
            tracker.close()


class TestHelpers(unittest.TestCase):
    def test_norm_ip(self):
        self.assertEqual(_norm_ip("FE80::1%12"), "fe80::1")
        self.assertEqual(_norm_ip("::ffff:192.168.1.1"), "192.168.1.1")
        self.assertEqual(_norm_ip("192.168.1.1"), "192.168.1.1")

    def test_protocol_number(self):
        self.assertEqual(_protocol_number(SimpleNamespace(protocol=6)), 6)
        self.assertEqual(_protocol_number(SimpleNamespace(protocol=17)), 17)
        self.assertIsNone(_protocol_number(SimpleNamespace(protocol=None)))

    def test_engine_filter_excludes_loopback(self):
        from speedview.platform.windows.windivert_engine import ENGINE_FILTER

        self.assertIn("not loopback", ENGINE_FILTER)
        self.assertIn("tcp or udp", ENGINE_FILTER)

    def test_pid_cache_skips_redundant_lookups_and_revalidates_after_interval(self):
        exe = "C:\\Apps\\fast.exe"
        conns = [
            SimpleNamespace(
                pid=5050,
                type=socket.SOCK_STREAM,
                status="ESTABLISHED",
                laddr=("192.168.1.10", 52000),
                raddr=("1.1.1.1", 443),
            )
        ]
        calls = {"count": 0, "ct": 500.0, "exe": exe}

        def fake_proc(pid):
            calls["count"] += 1
            return SimpleNamespace(exe=lambda: calls["exe"], create_time=lambda: calls["ct"])

        table = _ConnectionTable(
            net_connections_fn=lambda kind="inet": conns,
            process_factory_fn=fake_proc,
            monotonic_fn=lambda: 100.0,
        )
        # First packet resolves and caches PID 5050
        k1 = table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 52000, "1.1.1.1", 443, now=100.0)
        self.assertEqual(k1, canonical_identity_key(exe))
        self.assertEqual(calls["count"], 1)

        # Burst of packets within PID_REVALIDATE_INTERVAL_SECONDS skips Process() syscall
        for dt in (0.001, 0.01, 0.02, 0.03):
            k = table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 52000, "1.1.1.1", 443, now=100.0 + dt)
            self.assertEqual(k, k1)
        self.assertEqual(calls["count"], 1)

        # After revalidation window, PID reuse is detected and cache updates
        calls["ct"] = 999.0
        calls["exe"] = "C:\\Apps\\other.exe"
        k2 = table.exe_key_for_flow(PROTOCOL_TCP, "192.168.1.10", 52000, "1.1.1.1", 443, now=100.1)
        self.assertEqual(k2, canonical_identity_key("C:\\Apps\\other.exe"))
        self.assertEqual(calls["count"], 2)

    def test_write_status_retries_permission_error_and_cleans_temp(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            status_path = os.path.join(td, "status.json")
            engine = WindivertEngine(
                store=_FakeStore({}),
                status_path=status_path,
                stop_path=os.path.join(td, "stop.flag"),
                divert_factory=lambda: _FakeDivert(),
                sleep_fn=lambda _s: None,
            )
            real_replace = os.replace
            attempts = {"n": 0}

            def flaky_replace(src, dst):
                attempts["n"] += 1
                if attempts["n"] < 3:
                    raise PermissionError("file temporarily locked by GUI")
                return real_replace(src, dst)

            with patch("speedview.platform.windows.windivert_engine.os.replace", side_effect=flaky_replace):
                engine._write_status("running")

            self.assertEqual(attempts["n"], 3)
            self.assertTrue(os.path.isfile(status_path))
            leftovers = [f for f in os.listdir(td) if f.startswith(".wd_status_")]
            self.assertEqual(leftovers, [])

    def test_default_divert_factory_handles_inplace_open_and_filter_fallback(self):
        from unittest.mock import patch

        opened_filters = []

        class _FakeWinDivert:
            def __init__(self, filt):
                self.filt = filt
                self.opened = False
                self.closed = False
                self.params = []

            def open(self):
                opened_filters.append(self.filt)
                if "not loopback" in self.filt:
                    raise RuntimeError("unsupported filter syntax")
                self.opened = True
                return None  # standard pydivert open() mutates in place and returns None

            def set_param(self, param, value):
                self.params.append((param, value))

            def close(self):
                self.closed = True

        fake_pydivert = SimpleNamespace(
            WinDivert=_FakeWinDivert,
            Param=SimpleNamespace(QUEUE_LEN=1, QUEUE_TIME=2, QUEUE_SIZE=3),
        )
        with tempfile.TemporaryDirectory() as td:
            engine = WindivertEngine(
                store=_FakeStore({}),
                status_path=os.path.join(td, "status.json"),
                stop_path=os.path.join(td, "stop.flag"),
                divert_factory=lambda: _FakeDivert(),
                sleep_fn=lambda _s: None,
            )
            with patch.dict(sys.modules, {"pydivert": fake_pydivert}):
                handle = engine._default_divert_factory()
            self.assertIsInstance(handle, _FakeWinDivert)
            self.assertTrue(handle.opened)
            self.assertEqual(opened_filters, ["not loopback and (tcp or udp)", "tcp or udp"])
            self.assertEqual(len(handle.params), 3)

    def test_run_falls_back_when_recv_rejects_timeout_kwarg(self):
        with tempfile.TemporaryDirectory() as td:
            pol = _make_policy()
            calls = []

            class _NoTimeoutDivert(_FakeDivert):
                def recv(self, *args, **kwargs):
                    calls.append(kwargs)
                    if "timeout" in kwargs:
                        raise TypeError("recv() got an unexpected keyword argument 'timeout'")
                    # Request stop after the fallback recv succeeds
                    with open(engine.stop_path, "w", encoding="utf-8") as f:
                        f.write("stop")
                    return None

            engine = WindivertEngine(
                store=_FakeStore({canonical_identity_key(pol.executable_path): pol}),
                status_path=os.path.join(td, "status.json"),
                stop_path=os.path.join(td, "stop.flag"),
                divert_factory=lambda: _NoTimeoutDivert(),
                monotonic_fn=lambda: 50.0,
                sleep_fn=lambda _s: None,
            )
            rc = engine.run()
            self.assertEqual(rc, 0)
            self.assertEqual(calls, [{"timeout": 0.5}, {}])


if __name__ == "__main__":
    unittest.main()
