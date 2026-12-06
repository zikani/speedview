import base64
import math
import os
import platform
import stat
import tempfile
import unittest
from unittest.mock import patch

from speedview.installer.gui_installer import InstallerCore
from speedview.models.bandwidth_policy import (
    BandwidthPolicy,
    BandwidthPolicyStore,
    BandwidthValidationError,
    validate_bandwidth_limit,
)
from speedview.models.firewall_app import BandwidthPolicyState
from speedview.services.bandwidth_limit_service import BandwidthLimitService
from speedview.services.win_ops import (
    ElevationCancelledError,
    InvalidExecutableError,
    ServiceUnavailableError,
    build_encoded_powershell_args,
)


class _FakeQosBackend:
    """In-memory Windows Policy-based QoS simulator."""

    def __init__(self, supported=True):
        self.supported = supported
        self.policies = {}
        self.external_policies = {"Corporate_VPN_QoS": {"name": "Corporate_VPN_QoS", "throttle_bps": 999999}}
        self.raise_on_write = None
        self.drop_after_write = False
        self.calls = []

    def __call__(self, script_body, payload=None, timeout=20.0, elevated=False):
        payload = dict(payload or {})
        self.calls.append((script_body, payload, elevated))

        if "Get-Command -Name 'New-NetQosPolicy'" in script_body and "Get-NetQosPolicy -PolicyStore" in script_body:
            if not self.supported:
                return {"ok": True, "supported": False, "reason": "NetQosPolicy unsupported on this edition."}
            return {"ok": True, "supported": True, "policies": list(self.policies.values())}

        if "New-NetQosPolicy" in script_body and "ThrottleRateActionBitsPerSecond" in script_body:
            if self.raise_on_write:
                raise self.raise_on_write
            if not self.supported:
                raise ServiceUnavailableError("QoS unsupported")
            if self.drop_after_write:
                return {"ok": True}
            pid = payload["policy_id"]
            self.policies[pid] = {
                "name": pid,
                "app_path": payload["executable_path"],
                "throttle_bps": int(payload["bits_per_second"]),
            }
            return {"ok": True}

        if "Remove-NetQosPolicy" in script_body and "policy_id" in payload:
            if self.raise_on_write:
                raise self.raise_on_write
            existed = payload["policy_id"] in self.policies
            self.policies.pop(payload["policy_id"], None)
            return {"ok": True, "removed": existed}

        if "Remove-NetQosPolicy" in script_body and "SpeedView_QoS_*" in script_body:
            removed = len(self.policies)
            self.policies.clear()
            return {"ok": True, "removed": removed}

        return {"ok": True}


class TestBandwidthLimitService(unittest.TestCase):
    def test_limit_validation_rejects_invalid_and_preserves_units(self):
        for bad_val, bad_unit in (
            (0, "Mbps"),
            (-5, "Kbps"),
            (float("nan"), "Mbps"),
            (float("inf"), "Mbps"),
            (float("-inf"), "Kbps"),
            (True, "Mbps"),
            ("10", "Mbps"),
            (0.0005, "Kbps"),  # below 1 Kbps precision (no silent zero rounding)
            (100_000, "Mbps"),  # above 10 Gbps ceiling
            (5, "Gbps"),
        ):
            with self.assertRaises(BandwidthValidationError):
                validate_bandwidth_limit(bad_val, bad_unit)

        val, unit, kbps, bps = validate_bandwidth_limit(2.5, "Mbps")
        self.assertTrue(math.isclose(val, 2.5))
        self.assertEqual(unit, "Mbps")
        self.assertEqual(kbps, 2500)
        self.assertEqual(bps, 2_500_000)

        val2, unit2, kbps2, bps2 = validate_bandwidth_limit(512, "Kbps")
        self.assertEqual((val2, unit2, kbps2, bps2), (512.0, "Kbps", 512, 512_000))

    def test_capability_probe_marks_inbound_unsupported(self):
        backend = _FakeQosBackend(supported=True)
        svc = BandwidthLimitService(
            ps_runner=backend,
            platform_name="Windows",
            is_admin_fn=lambda: False,
        )
        cap = svc.probe_capabilities()
        self.assertTrue(cap.supported)
        self.assertTrue(cap.outbound_supported)
        self.assertFalse(cap.inbound_supported)
        self.assertTrue(cap.requires_elevation)
        self.assertIn("kernel", cap.inbound_reason.lower())

        non_win = BandwidthLimitService(platform_name="Linux")
        cap_linux = non_win.probe_capabilities()
        self.assertFalse(cap_linux.supported)
        self.assertFalse(cap_linux.outbound_supported)
        self.assertFalse(cap_linux.inbound_supported)

    def test_apply_persist_reconcile_update_remove_and_cleanup(self):
        app_exe = "C:\\Program Files\\Upload App\\uploader.exe"
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = os.path.join(tmpdir, "bw.json")
            store = BandwidthPolicyStore(store_file=store_file)
            backend = _FakeQosBackend(supported=True)
            svc = BandwidthLimitService(
                store=store,
                ps_runner=backend,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
                is_admin_fn=lambda: True,
            )

            # Invalid path rejected
            with self.assertRaises(InvalidExecutableError):
                svc.apply_limit("C:\\missing.exe", "Missing", 5, "Mbps")

            # Apply 4 Mbps outbound
            applied = svc.apply_limit(app_exe, "Uploader", 4, "Mbps")
            self.assertEqual(applied.state, BandwidthPolicyState.ACTIVE)
            self.assertEqual(applied.bits_per_second, 4_000_000)

            if platform.system() != "Windows":
                self.assertEqual(stat.S_IMODE(os.stat(store_file).st_mode), 0o600)

            # Update to 1500 Kbps
            updated = svc.apply_limit(app_exe, "Uploader", 1500, "Kbps")
            self.assertEqual(updated.state, BandwidthPolicyState.ACTIVE)
            self.assertEqual(updated.bits_per_second, 1_500_000)

            # Restart reconciliation matches ACTIVE
            svc2 = BandwidthLimitService(
                store=BandwidthPolicyStore(store_file=store_file),
                ps_runner=backend,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
            )
            reconciled = svc2.reconcile_policies()
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0].state, BandwidthPolicyState.ACTIVE)

            # Simulate OS policy manually deleted -> MISSING (never falsely ACTIVE)
            backend.policies.clear()
            reconciled_missing = svc2.reconcile_policies()
            self.assertEqual(reconciled_missing[0].state, BandwidthPolicyState.MISSING)

            # Simulate OS QoS mismatched rate -> CONFIGURED
            backend.policies[updated.policy_id] = {
                "name": updated.policy_id,
                "app_path": app_exe,
                "throttle_bps": 999_000,
            }
            reconciled_mismatch = svc2.reconcile_policies()
            self.assertEqual(reconciled_mismatch[0].state, BandwidthPolicyState.CONFIGURED)

            # Simulate Windows edition unsupported -> UNSUPPORTED
            backend.supported = False
            reconciled_unsup = svc2.reconcile_policies()
            self.assertEqual(reconciled_unsup[0].state, BandwidthPolicyState.UNSUPPORTED)

            # Re-enable OS and cleanup only SpeedView_QoS_* rules
            backend.supported = True
            svc2.apply_limit(app_exe, "Uploader", 2, "Mbps")
            removed = svc2.cleanup_all_policies()
            self.assertEqual(removed, 1)
            self.assertEqual(store.all(), [])
            self.assertIn("Corporate_VPN_QoS", backend.external_policies)

    def test_uac_cancel_or_missing_os_verify_never_marks_active(self):
        app_exe = "C:\\Apps\\app.exe"
        with tempfile.TemporaryDirectory() as tmpdir:
            store = BandwidthPolicyStore(os.path.join(tmpdir, "bw.json"))
            backend = _FakeQosBackend(supported=True)
            svc = BandwidthLimitService(
                store=store,
                ps_runner=backend,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
            )

            backend.raise_on_write = ElevationCancelledError("Cancelled UAC")
            with self.assertRaises(ElevationCancelledError):
                svc.apply_limit(app_exe, "App", 5, "Mbps")
            self.assertEqual(store.all(), [])

            backend.raise_on_write = None
            backend.drop_after_write = True
            with self.assertRaises(Exception):
                svc.apply_limit(app_exe, "App", 5, "Mbps")
            self.assertEqual(store.all(), [])

    def test_powershell_qos_uses_encoded_json_payload(self):
        exe = "C:\\Dir With Space\\tool & run.exe"
        args = build_encoded_powershell_args(
            "$SpeedViewPayload.executable_path",
            {"executable_path": exe, "bits_per_second": 2000000},
        )
        decoded = base64.b64decode(args[-1]).decode("utf-16-le")
        self.assertNotIn(exe, decoded)

    def test_uninstall_invokes_policy_cleanup(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            app_dir = os.path.join(tmpdir, "SpeedView")
            os.makedirs(app_dir, exist_ok=True)
            with open(os.path.join(app_dir, "SpeedView"), "wb") as f:
                f.write(b"#!/bin/sh\n")

            with patch("speedview.services.firewall_service.FirewallService.cleanup_all_rules", return_value=2) as fw_clean, \
                 patch("speedview.services.bandwidth_limit_service.BandwidthLimitService.cleanup_all_policies", return_value=1) as bw_clean, \
                 patch("speedview.installer.gui_installer.remove_desktop_shortcut"), \
                 patch("speedview.installer.gui_installer.remove_start_menu_shortcut"), \
                 patch("speedview.installer.gui_installer.apply_startup_setting"), \
                 patch("speedview.installer.gui_installer.remove_uninstall_reg_key"):
                core = InstallerCore(payload_dir=app_dir)
                core.uninstall(install_dir=app_dir, stop_running=False)
                fw_clean.assert_called_once()
                bw_clean.assert_called_once()


if __name__ == "__main__":
    unittest.main()
