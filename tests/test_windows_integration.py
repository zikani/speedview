import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from speedview.models.firewall_app import FirewallRuleState, build_qos_policy_name
from speedview.platform.windows.com_runtime import (
    AccessDeniedError,
    ElevationCancelledError,
    is_admin,
)
from speedview.platform.windows.firewall_com_provider import WindowsFirewallComProvider
from speedview.platform.windows.qos_provider import WindowsQosProvider
from speedview.services.bandwidth_limit_service import BandwidthLimitService
from speedview.services.firewall_service import FirewallService


_RUN_LIVE_WIN = (
    platform.system() == "Windows"
    and os.environ.get("SPEEDVIEW_RUN_WIN_INTEGRATION") == "1"
)


def _find_non_loopback_ipv4() -> str:
    """Resolve the active outbound local IPv4 address for Policy-based QoS verification."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


@unittest.skipUnless(
    _RUN_LIVE_WIN,
    "Live Windows COM/WMI integration tests require Windows with SPEEDVIEW_RUN_WIN_INTEGRATION=1.",
)
class TestWindowsNativeIntegration(unittest.TestCase):
    """
    Real Windows host integration tests covering:
      1. WindowsFirewallComProvider (INetFwPolicy2 / INetFwRules / INetFwRule) Allow/Block/Reset + cleanup.
      2. WindowsQosProvider (ROOT\\StandardCimv2\\MSFT_NetQosPolicySettingData) persistence, cleanup,
         and sustained upload throttling capability gate against an uncapped control executable.
    """

    def test_live_firewall_com_profile_status_and_rule_lifecycle(self):
        provider = WindowsFirewallComProvider()
        status = provider.get_firewall_status()
        self.assertTrue(status.service_running, f"MpsSvc expected running: {status.summary}")
        self.assertGreaterEqual(len(status.profiles_enabled), 3)

        svc = FirewallService(provider=provider)
        with tempfile.TemporaryDirectory() as tmpdir:
            benign_exe = os.path.join(tmpdir, "sv_fw_probe.exe")
            shutil.copy2(sys.executable, benign_exe)

            try:
                allowed = svc.allow_app(benign_exe, "SpeedView Probe")
                self.assertEqual(allowed.firewall_state, FirewallRuleState.ALLOWED)

                blocked = svc.block_app(benign_exe, "SpeedView Probe")
                self.assertEqual(blocked.firewall_state, FirewallRuleState.BLOCKED)

                reset = svc.remove_app_rule(benign_exe)
                self.assertEqual(reset.firewall_state, FirewallRuleState.UNMANAGED)
            except (AccessDeniedError, ElevationCancelledError):
                if is_admin():
                    raise
                self.skipTest("Standard-user UAC prompt not approved in unattended Windows session.")
            finally:
                try:
                    svc.remove_app_rule(benign_exe)
                except Exception:
                    pass

    def test_live_qos_wmi_persistence_and_sustained_rate_gate(self):
        provider = WindowsQosProvider()
        cap = provider.probe_capabilities()
        if not cap.supported:
            self.skipTest(f"Policy-based QoS unsupported on this Windows host: {cap.reason}")

        if not is_admin() and os.environ.get("SPEEDVIEW_ALLOW_INTERACTIVE_UAC") != "1":
            self.skipTest("Run elevated on Windows Pro/Enterprise to validate sustained QoS rate cap.")

        bind_ip = _find_non_loopback_ipv4()
        if bind_ip.startswith("127."):
            self.skipTest("Policy-based QoS requires a non-loopback adapter interface for rate enforcement tests.")

        sink_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sink_sock.bind((bind_ip, 0))
        sink_sock.listen(8)
        port = sink_sock.getsockname()[1]
        stop_flag = threading.Event()

        def _sink_loop():
            sink_sock.settimeout(0.25)
            while not stop_flag.is_set():
                try:
                    conn, _ = sink_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    while not stop_flag.is_set():
                        data = conn.recv(65536)
                        if not data:
                            break

        srv_thread = threading.Thread(target=_sink_loop, daemon=True)
        srv_thread.start()

        def _measure_upload_bps(exe_path: str, duration_s: float = 3.0) -> float:
            script = (
                "import socket, time, sys; "
                f"s = socket.create_connection(({bind_ip!r}, {port}), timeout=5); "
                "buf = b'x' * 32768; sent = 0; t0 = time.monotonic(); "
                f"end = t0 + {duration_s}; "
                "\nwhile time.monotonic() < end: sent += s.send(buf)\n"
                "dt = max(0.05, time.monotonic() - t0); s.close(); "
                "print(int((sent * 8) / dt))"
            )
            out = subprocess.check_output([exe_path, "-c", script], timeout=15, text=True).strip()
            return float(out)

        with tempfile.TemporaryDirectory() as tmpdir:
            throttled_exe = os.path.join(tmpdir, "sv_qos_throttled.exe")
            control_exe = os.path.join(tmpdir, "sv_qos_control.exe")
            shutil.copy2(sys.executable, throttled_exe)
            shutil.copy2(sys.executable, control_exe)

            svc = BandwidthLimitService(provider=provider)
            policy_id = build_qos_policy_name(throttled_exe)
            try:
                # Cap throttled_exe outbound rate at 2 Mbps (250_000 bytes/sec)
                pol = svc.apply_limit(throttled_exe, "SpeedView Throttled Probe", 2.0, "Mbps")
                self.assertEqual(pol.policy_id, policy_id)

                # Confirm persistence via fresh provider query & reconcile
                reconciled = svc.reconcile_policies()
                self.assertTrue(any(p.policy_id == policy_id for p in reconciled))

                # Allow QoS policy refresh to settle briefly, then measure sustained upload
                time.sleep(0.5)
                throttled_bps = _measure_upload_bps(throttled_exe, duration_s=3.5)
                control_bps = _measure_upload_bps(control_exe, duration_s=1.5)

                # Capped process must stay bounded near 2 Mbps (allow generous TCP burst slack up to 3.5 Mbps)
                self.assertLess(throttled_bps, 3_500_000, f"Expected <= ~2 Mbps capped rate, measured {throttled_bps:.0f} bps")
                # Uncapped control process must not be throttled down to 2 Mbps
                self.assertGreater(control_bps, 5_000_000, f"Control exe unexpectedly capped: {control_bps:.0f} bps")

                # Confirm clean removal
                self.assertTrue(svc.remove_limit(throttled_exe))
                supported, os_policies, _ = svc.query_os_policies()
                self.assertTrue(supported)
                self.assertNotIn(policy_id, os_policies)
            finally:
                stop_flag.set()
                sink_sock.close()
                try:
                    svc.remove_limit(throttled_exe)
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
