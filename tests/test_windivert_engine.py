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
        self.assertIsNone(
            table.exe_key_for_flow(PROTOCOL_TCP, "10.0.0.1", 1000, "10.0.0.2", 80, now=5.0)
        )


class TestEngine(unittest.TestCase):
    def _engine(self, policies, tmpdir):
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
        conn_table = _ConnectionTable(
            net_connections_fn=lambda kind="inet": conns,
            process_factory_fn=lambda pid: SimpleNamespace(exe=lambda: exe),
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

            # Unrelated packet passes through
            other = _make_packet(outbound=True)
            other.dst_port = 12345
            # still matches same conn map? port differs -> no conn -> passthrough
            allowed2 = engine._handle_packet(other, 50.0)
            self.assertTrue(allowed2)
            self.assertEqual(len(divert.sent), 1)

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


class TestHelpers(unittest.TestCase):
    def test_norm_ip(self):
        self.assertEqual(_norm_ip("FE80::1%12"), "fe80::1")
        self.assertEqual(_norm_ip("::ffff:192.168.1.1"), "192.168.1.1")
        self.assertEqual(_norm_ip("192.168.1.1"), "192.168.1.1")

    def test_protocol_number(self):
        self.assertEqual(_protocol_number(SimpleNamespace(protocol=6)), 6)
        self.assertEqual(_protocol_number(SimpleNamespace(protocol=17)), 17)
        self.assertIsNone(_protocol_number(SimpleNamespace(protocol=None)))


if __name__ == "__main__":
    unittest.main()
