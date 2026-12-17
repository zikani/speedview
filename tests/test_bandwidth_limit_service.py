import math
import os
import platform
import stat
import tempfile
import unittest
from unittest.mock import patch

from speedview.installer.gui_installer import InstallerCore
from speedview.models.bandwidth_policy import (
    BandwidthPolicyStore,
    BandwidthValidationError,
    validate_bandwidth_limit,
)
from speedview.models.firewall_app import BandwidthPolicyState
from speedview.platform.windows.com_runtime import (
    ElevationCancelledError,
    HRESULT_WBEM_INVALID_CLASS,
    WindowsProviderError,
)
from speedview.platform.windows.elevated_helper import execute_elevated_request
from speedview.platform.windows.qos_provider import NET_QOS_CLASS, WindowsQosProvider
from speedview.services.bandwidth_limit_service import BandwidthLimitService
from speedview.services.win_ops import InvalidExecutableError


class _FakeCimPolicyInstance:
    """In-memory MSFT_NetQosPolicySettingData WMI/CIM COM instance."""

    def __init__(self, store_dict, **kwargs):
        self._store = store_dict
        self.InstanceID = kwargs.get("InstanceID", "")
        self.Name = kwargs.get("Name", "")
        self.PolicyStore = kwargs.get("PolicyStore", "localhost")
        self.AppPathNameMatchCondition = kwargs.get("AppPathNameMatchCondition", "")
        self.ThrottleRateAction = kwargs.get("ThrottleRateAction", 0)
        self.IPProtocolMatchCondition = kwargs.get("IPProtocolMatchCondition", 3)
        self.NetworkProfile = kwargs.get("NetworkProfile", 31)

    def Put_(self):
        if self._store.get("drop_next_put"):
            return
        val = int(self.ThrottleRateAction or 0)
        if self._store.get("corrupt_next_put"):
            val += 5000
        self.ThrottleRateAction = val
        self._store["instances"][self.Name] = self

    def Delete_(self):
        self._store["instances"].pop(self.Name, None)


class _FakeCimPolicyClass:
    def __init__(self, store_dict):
        self._store = store_dict

    def SpawnInstance_(self):
        return _FakeCimPolicyInstance(self._store)


class _FakeSwbemServices:
    """In-memory ROOT\\StandardCimv2 SWbemServices COM facade."""

    def __init__(self):
        self.state = {
            "instances": {
                "Corporate_VPN_QoS": None,
            },
            "drop_next_put": False,
            "corrupt_next_put": False,
        }
        self.state["instances"]["Corporate_VPN_QoS"] = _FakeCimPolicyInstance(
            self.state,
            InstanceID="localhost:Corporate_VPN_QoS",
            Name="Corporate_VPN_QoS",
            ThrottleRateAction=125_000,
        )
        self.class_available = True

    def Get(self, class_name):
        if class_name != NET_QOS_CLASS or not self.class_available:
            raise RuntimeError(HRESULT_WBEM_INVALID_CLASS, "Invalid class MSFT_NetQosPolicySettingData")
        return _FakeCimPolicyClass(self.state)

    def ExecQuery(self, query):
        if not self.class_available:
            raise RuntimeError(HRESULT_WBEM_INVALID_CLASS, "Invalid class")
        return list(self.state["instances"].values())


class _QosTestHarness:
    def __init__(self, edition="Professional", psched_running=True, admin=True, class_available=True):
        self.wmi = _FakeSwbemServices()
        self.wmi.class_available = class_available
        self.edition = edition
        self.psched_running = psched_running
        self.admin = admin
        self.raise_on_elevated = None
        self.elevated_calls = []

    def make_provider(self):
        return WindowsQosProvider(
            platform_name="Windows",
            service_check_fn=lambda svc: self.psched_running if svc == "Psched" else True,
            edition_reader_fn=lambda: self.edition,
            is_admin_fn=lambda: self.admin,
            elevated_runner=self.elevated_runner,
            wmi_service_factory=lambda: self.wmi,
        )

    def elevated_runner(self, op_name, payload=None):
        self.elevated_calls.append((op_name, dict(payload or {})))
        if self.raise_on_elevated is not None:
            raise self.raise_on_elevated
        elevated_provider = WindowsQosProvider(
            platform_name="Windows",
            service_check_fn=lambda svc: self.psched_running if svc == "Psched" else True,
            edition_reader_fn=lambda: self.edition,
            is_admin_fn=lambda: True,
            wmi_service_factory=lambda: self.wmi,
        )
        p = dict(payload or {})
        if op_name == "qos_upsert":
            pol = elevated_provider.upsert_policy(
                policy_id=p["policy_id"],
                executable_path=p["executable_path"],
                bits_per_second=int(p["bits_per_second"]),
            )
            return {"ok": True, "policy": pol}
        if op_name == "qos_remove":
            removed = elevated_provider.delete_policy(p["policy_id"])
            return {"ok": True, "removed": removed}
        if op_name == "qos_cleanup":
            removed = elevated_provider.cleanup_all_policies()
            return {"ok": True, "removed": removed}
        raise ValueError(op_name)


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
            (0.0005, "Kbps"),
            (100_000, "Mbps"),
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

    def test_capability_probe_editions_psched_wmi_qwave_and_inbound_unsupported(self):
        harness = _QosTestHarness(edition="Professional", psched_running=True, admin=False)
        svc = BandwidthLimitService(provider=harness.make_provider(), platform_name="Windows")
        cap = svc.probe_capabilities()
        self.assertTrue(cap.supported)
        self.assertTrue(cap.outbound_supported)
        self.assertFalse(cap.inbound_supported)
        self.assertTrue(cap.requires_elevation)
        self.assertIn("kernel", cap.inbound_reason.lower())

        # Windows Home editions must be rejected cleanly
        for home_ed in ("Core", "CoreSingleLanguage"):
            harness.edition = home_ed
            cap_home = svc.probe_capabilities()
            self.assertFalse(cap_home.supported)
            self.assertFalse(cap_home.outbound_supported)
            self.assertIn("Home", cap_home.reason)

        # Disabled Psched (pacer.sys) must be rejected cleanly
        harness.edition = "Professional"
        harness.psched_running = False
        cap_psched = svc.probe_capabilities()
        self.assertFalse(cap_psched.supported)
        self.assertIn("Psched", cap_psched.reason)

        # Missing WMI class must be rejected cleanly
        harness.psched_running = True
        harness.wmi.class_available = False
        cap_wmi = svc.probe_capabilities()
        self.assertFalse(cap_wmi.supported)

        # Win32 qwave.dll feasibility evaluation documents why QOSSetFlow is unsuitable
        qwave = WindowsQosProvider.evaluate_qwave_feasibility()
        self.assertFalse(qwave["enforces_external_app_cap"])
        self.assertIn("qwave", qwave["api"].lower())

        # Non-Windows host
        non_win = BandwidthLimitService(platform_name="Linux")
        cap_linux = non_win.probe_capabilities()
        self.assertFalse(cap_linux.supported)
        self.assertFalse(cap_linux.outbound_supported)
        self.assertFalse(cap_linux.inbound_supported)

    def test_wmi_cim_apply_bytes_conversion_reconcile_update_remove_and_cleanup(self):
        app_exe = "C:\\Program Files\\Upload App\\uploader.exe"
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = os.path.join(tmpdir, "bw.json")
            harness = _QosTestHarness(edition="Professional", psched_running=True, admin=True)
            svc = BandwidthLimitService(
                store=BandwidthPolicyStore(store_file=store_file),
                provider=harness.make_provider(),
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
            )

            with self.assertRaises(InvalidExecutableError):
                svc.apply_limit("C:\\missing.exe", "Missing", 5, "Mbps")

            # Apply 4 Mbps outbound -> stored in CIM ThrottleRateAction as 500_000 bytes/sec
            applied = svc.apply_limit(app_exe, "Uploader", 4, "Mbps")
            self.assertEqual(applied.state, BandwidthPolicyState.ACTIVE)
            self.assertEqual(applied.bits_per_second, 4_000_000)
            cim_inst = harness.wmi.state["instances"][applied.policy_id]
            self.assertEqual(cim_inst.ThrottleRateAction, 500_000)
            self.assertEqual(cim_inst.AppPathNameMatchCondition, app_exe)

            if platform.system() != "Windows":
                self.assertEqual(stat.S_IMODE(os.stat(store_file).st_mode), 0o600)

            # Update existing CIM policy to 1500 Kbps (187_500 bytes/sec)
            updated = svc.apply_limit(app_exe, "Uploader", 1500, "Kbps")
            self.assertEqual(updated.state, BandwidthPolicyState.ACTIVE)
            self.assertEqual(harness.wmi.state["instances"][updated.policy_id].ThrottleRateAction, 187_500)

            # Restart reconciliation reads live WMI/CIM instances -> ACTIVE
            svc2 = BandwidthLimitService(
                store=BandwidthPolicyStore(store_file=store_file),
                provider=harness.make_provider(),
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
            )
            reconciled = svc2.reconcile_policies()
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0].state, BandwidthPolicyState.ACTIVE)

            # Manual CIM policy deletion -> MISSING
            harness.wmi.state["instances"].pop(updated.policy_id, None)
            reconciled_missing = svc2.reconcile_policies()
            self.assertEqual(reconciled_missing[0].state, BandwidthPolicyState.MISSING)

            # Mismatched CIM rate -> CONFIGURED
            harness.wmi.state["instances"][updated.policy_id] = _FakeCimPolicyInstance(
                harness.wmi.state,
                Name=updated.policy_id,
                AppPathNameMatchCondition=app_exe,
                ThrottleRateAction=90_000,
            )
            reconciled_mismatch = svc2.reconcile_policies()
            self.assertEqual(reconciled_mismatch[0].state, BandwidthPolicyState.CONFIGURED)

            # Windows edition becomes unsupported -> UNSUPPORTED
            harness.edition = "Core"
            reconciled_unsup = svc2.reconcile_policies()
            self.assertEqual(reconciled_unsup[0].state, BandwidthPolicyState.UNSUPPORTED)

            # Cleanup deletes ONLY SpeedView_QoS_* CIM policies; external Corporate_VPN_QoS stays intact
            harness.edition = "Professional"
            svc2.apply_limit(app_exe, "Uploader", 2, "Mbps")
            removed = svc2.cleanup_all_policies()
            self.assertEqual(removed, 1)
            self.assertEqual(svc2.get_all_policies(), [])
            self.assertIn("Corporate_VPN_QoS", harness.wmi.state["instances"])

    def test_elevation_uac_cancel_readback_mismatch_and_elevated_helper_allowlist(self):
        app_exe = "C:\\Apps\\app.exe"
        with tempfile.TemporaryDirectory() as tmpdir:
            store = BandwidthPolicyStore(os.path.join(tmpdir, "bw.json"))
            harness = _QosTestHarness(admin=False)
            svc = BandwidthLimitService(
                store=store,
                provider=harness.make_provider(),
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
            )

            # Non-admin routes via controlled elevated_runner + CIM read-back
            applied = svc.apply_limit(app_exe, "App", 3, "Mbps")
            self.assertEqual(applied.state, BandwidthPolicyState.ACTIVE)
            self.assertEqual(harness.elevated_calls[0][0], "qos_upsert")

            # Remove limit
            self.assertTrue(svc.remove_limit(app_exe))
            self.assertEqual(harness.elevated_calls[1][0], "qos_remove")

            # UAC cancelled never persists or marks active
            harness.raise_on_elevated = ElevationCancelledError("Cancelled UAC")
            with self.assertRaises(ElevationCancelledError):
                svc.apply_limit(app_exe, "App", 5, "Mbps")
            self.assertEqual(store.all(), [])

            # CIM read-back drop / mismatch detection
            harness.raise_on_elevated = None
            harness.admin = True
            harness.wmi.state["drop_next_put"] = True
            with self.assertRaises(WindowsProviderError):
                svc.apply_limit(app_exe, "App", 5, "Mbps")
            self.assertEqual(store.all(), [])
            harness.wmi.state["drop_next_put"] = False

            harness.wmi.state["corrupt_next_put"] = True
            with self.assertRaises(WindowsProviderError):
                svc.apply_limit(app_exe, "App", 5, "Mbps")
            harness.wmi.state["corrupt_next_put"] = False
            self.assertEqual(store.all(), [])

            # Elevated helper rejects unknown operations or non-SpeedView prefixes
            with self.assertRaises(ValueError):
                execute_elevated_request({"op": "powershell_arbitrary", "payload": {}})
            with self.assertRaises(ValueError):
                execute_elevated_request({"op": "firewall_remove", "payload": {"rule_prefix": "CoreNetworking"}})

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

    def test_directional_policy_fallback_to_qos_startup_and_shutdown(self):
        from speedview.models.firewall_app import canonical_identity_key
        from speedview.platform.windows.com_runtime import ServiceUnavailableError
        from speedview.platform.windows.windivert_provider import WindivertCapability

        app_exe = "C:\\Apps\\media.exe"
        with tempfile.TemporaryDirectory() as td:
            store = BandwidthPolicyStore(os.path.join(td, "bw.json"))
            harness = _QosTestHarness(edition="Professional", psched_running=True, admin=True)

            class _FailingDriverWindivert:
                def __init__(self):
                    self.stopped = 0
                    self.ensured = 0

                def probe_capabilities(self):
                    return WindivertCapability(supported=True, inbound_supported=True, outbound_supported=True)

                def ensure_engine_running(self):
                    self.ensured += 1
                    raise ServiceUnavailableError("WinDivert64.sys blocked by driver signing policy.")

                def engine_status(self):
                    return None

                def stop_engine(self):
                    self.stopped += 1
                    return True

            wd = _FailingDriverWindivert()
            svc = BandwidthLimitService(
                store=store,
                provider=harness.make_provider(),
                windivert_provider=wd,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
            )

            # Requesting inbound-only when WinDivert fails must raise (QoS cannot throttle download)
            with self.assertRaises(ServiceUnavailableError):
                svc.apply_limit(app_exe, "Media", 5, "Mbps", direction="inbound")

            # Requesting "both" when WinDivert fails falls back seamlessly to Windows Policy QoS (outbound)
            pol = svc.apply_limit(app_exe, "Media", 5, "Mbps", direction="both")
            self.assertEqual(pol.state, BandwidthPolicyState.ACTIVE)
            self.assertEqual(pol.backend, "qos")
            self.assertEqual(pol.direction, "outbound")
            self.assertIn("fallback", (pol.last_error or "").lower())
            self.assertEqual(pol.effective_rates_bps(), (0, 5_000_000))

            # Startup reconciliation & clean shutdown
            reconciled = svc.reconcile_on_startup(allow_uac=False)
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0].state, BandwidthPolicyState.ACTIVE)
            svc.shutdown()
            self.assertGreaterEqual(wd.stopped, 1)

            # Elevated helper rejects invalid firewall profile
            with self.assertRaises(ValueError):
                execute_elevated_request({"op": "firewall_profile_set", "payload": {"profile": "Bogus", "enabled": False}})
            self.assertIn(canonical_identity_key(app_exe), store.load())


if __name__ == "__main__":
    unittest.main()
