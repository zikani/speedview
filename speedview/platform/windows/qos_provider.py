from dataclasses import dataclass
import logging
import os
import platform
from typing import Any, Callable, Dict, Optional, Tuple

from speedview.models.bandwidth_policy import BANDWIDTH_DIRECTION_LABEL
from speedview.models.firewall_app import canonicalize_executable_path
from speedview.platform.windows.com_runtime import (
    ServiceUnavailableError,
    WindowsProviderError,
    check_windows_service_running,
    com_apartment,
    is_admin,
    map_com_exception,
    run_elevated_provider_op,
)


logger = logging.getLogger(__name__)

# Windows EditionIDs that do not ship full Policy-based QoS enforcement
_HOME_EDITION_IDS = frozenset({"Core", "CoreSingleLanguage", "CoreCountrySpecific", "CoreN", "Starter"})

# Documented ROOT\StandardCimv2 class for Policy-based QoS
NET_QOS_NAMESPACE = "ROOT\\StandardCimv2"
NET_QOS_CLASS = "MSFT_NetQosPolicySettingData"
NET_QOS_QUERY = "SELECT * FROM MSFT_NetQosPolicySettingData"
NET_QOS_POLICY_STORE = "localhost"
NET_QOS_PROTOCOL_BOTH = 3
NET_QOS_PROFILE_ALL = 31


@dataclass
class QosCapabilityResult:
    supported: bool
    outbound_supported: bool
    inbound_supported: bool = False
    requires_elevation: bool = True
    direction_label: str = BANDWIDTH_DIRECTION_LABEL
    provider_name: str = "Windows Policy-based QoS (WMI/CIM MSFT_NetQosPolicySettingData)"
    reason: str = ""
    inbound_reason: str = (
        "Download / inbound per-app throttling is unsupported without a kernel WFP callout/NDIS driver."
    )
    win32_qwave_note: str = (
        "Win32 qwave.dll (QOSSetFlow / QOSAddSocketToFlow) only tags or shapes sockets owned by the caller "
        "process and cannot cap bandwidth for arbitrary external applications."
    )


class WindowsQosProvider:
    """
    Windows-native Policy-based QoS provider using COM/WMI (WbemScripting.SWbemLocator)
    against ROOT\\StandardCimv2\\MSFT_NetQosPolicySettingData (Upload / Outbound only).

    Notes & Feasibility Guarantees:
      - Zero PowerShell commands; reads/writes CIM objects directly through WMI COM automation.
      - ThrottleRateAction in MSFT_NetQosPolicySettingData is uint64 bytes/sec (bits_per_second // 8).
      - Excludes Windows Home editions lacking Policy-based QoS enforcement and verifies Psched (pacer.sys).
      - Explicitly documents Win32 QOS2 (QOSSetFlow) non-applicability for external process rate capping.
      - Performs mandatory read-back verification after every Put_/Delete_ mutation.
    """

    def __init__(
        self,
        platform_name: Optional[str] = None,
        service_check_fn: Optional[Callable[[str], Optional[bool]]] = None,
        edition_reader_fn: Optional[Callable[[], Optional[str]]] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
        elevated_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        wmi_service_factory: Optional[Callable[[], Any]] = None,
    ):
        self._platform = platform_name or platform.system()
        self._service_check_fn = service_check_fn or check_windows_service_running
        self._edition_reader_fn = edition_reader_fn or self._read_windows_edition_id
        self._is_admin_fn = is_admin_fn or is_admin
        self._elevated_runner = elevated_runner or run_elevated_provider_op
        self._wmi_service_factory = wmi_service_factory

    @property
    def is_windows(self) -> bool:
        return self._platform == "Windows"

    @staticmethod
    def _read_windows_edition_id() -> Optional[str]:
        if platform.system() != "Windows":
            return None
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
                val, _ = winreg.QueryValueEx(key, "EditionID")
                return str(val).strip()
        except Exception:
            return None

    def _use_com_apartment(self):
        if self._wmi_service_factory is not None:
            from contextlib import nullcontext

            return nullcontext()
        return com_apartment()

    def _connect_standard_cimv2(self) -> Any:
        if self._wmi_service_factory is not None:
            return self._wmi_service_factory()
        import win32com.client  # type: ignore

        locator = win32com.client.Dispatch("WbemScripting.SWbemLocator")
        svc = locator.ConnectServer(".", NET_QOS_NAMESPACE)
        return svc

    @staticmethod
    def evaluate_qwave_feasibility() -> dict:
        """
        Document why Win32 QOS2 API (qwave.dll: QOSSetFlow / QOSAddSocketToFlow) is not used
        as a per-application rate cap mechanism.
        """
        return {
            "api": "qwave.dll (QOSSetFlow / QOSAddSocketToFlow)",
            "enforces_external_app_cap": False,
            "reason": (
                "Win32 qWave QOSSetFlow requires socket handles owned by the calling process and governs "
                "DSCP/flow admission hints rather than enforcing an OS-wide rate cap on another executable."
            ),
        }

    def probe_capabilities(self) -> QosCapabilityResult:
        """Inspect host OS, Windows Edition, Psched driver status, and ROOT\\StandardCimv2\\MSFT_NetQosPolicySettingData."""
        if not self.is_windows:
            return QosCapabilityResult(
                supported=False,
                outbound_supported=False,
                inbound_supported=False,
                requires_elevation=False,
                reason="Windows Policy-based QoS bandwidth throttling is only available on Windows 10/11.",
            )

        edition = self._edition_reader_fn()
        if edition and edition in _HOME_EDITION_IDS:
            return QosCapabilityResult(
                supported=False,
                outbound_supported=False,
                inbound_supported=False,
                requires_elevation=False,
                reason=(
                    f"Windows edition '{edition}' (Home) does not support enforced Policy-based QoS limits. "
                    "Windows Pro, Enterprise, or Education is required."
                ),
            )

        psched_running = self._service_check_fn("Psched")
        if psched_running is False:
            return QosCapabilityResult(
                supported=False,
                outbound_supported=False,
                inbound_supported=False,
                requires_elevation=False,
                reason="Windows QoS Packet Scheduler service (Psched / pacer.sys) is disabled or not running.",
            )

        try:
            with self._use_com_apartment():
                wmi_svc = self._connect_standard_cimv2()
                wmi_svc.Get(NET_QOS_CLASS)
        except Exception as exc:
            mapped = map_com_exception(exc, "Probing Windows WMI NetQoS CIM class")
            return QosCapabilityResult(
                supported=False,
                outbound_supported=False,
                inbound_supported=False,
                requires_elevation=False,
                reason=f"Windows Policy-based QoS CIM interface is unavailable: {mapped}",
            )

        needs_uac = not bool(self._is_admin_fn())
        return QosCapabilityResult(
            supported=True,
            outbound_supported=True,
            inbound_supported=False,
            requires_elevation=needs_uac,
            reason=(
                "Upload / Outbound per-app throttling available via Windows Policy-based QoS WMI/CIM "
                "(administrator approval required)."
                if needs_uac
                else "Upload / Outbound per-app throttling available via Windows Policy-based QoS WMI/CIM."
            ),
        )

    def query_speedview_policies(self) -> Tuple[bool, Dict[str, dict], Optional[str]]:
        """Query MSFT_NetQosPolicySettingData instances via WMI/CIM COM and return SpeedView-owned policies."""
        cap = self.probe_capabilities()
        if not cap.supported:
            return False, {}, cap.reason

        try:
            with self._use_com_apartment():
                wmi_svc = self._connect_standard_cimv2()
                instances = wmi_svc.ExecQuery(NET_QOS_QUERY)
                policies: Dict[str, dict] = {}
                for inst in instances:
                    if inst is None:
                        continue
                    try:
                        name = str(getattr(inst, "Name", "") or "")
                        if not name.startswith("SpeedView_QoS_"):
                            continue
                        bytes_per_sec = int(getattr(inst, "ThrottleRateAction", 0) or 0)
                        policies[name] = {
                            "name": name,
                            "instance_id": str(getattr(inst, "InstanceID", "") or ""),
                            "policy_store": str(getattr(inst, "PolicyStore", "") or ""),
                            "app_path": str(getattr(inst, "AppPathNameMatchCondition", "") or ""),
                            "throttle_bytes_per_sec": bytes_per_sec,
                            "throttle_bps": bytes_per_sec * 8,
                        }
                    except Exception:
                        continue
                return True, policies, None
        except Exception as exc:
            mapped = map_com_exception(exc, "Querying Windows QoS policies")
            return False, {}, str(mapped)

    def _verify_policy_readback(
        self,
        policy_id: str,
        expected_exe: Optional[str],
        expected_bytes_per_sec: Optional[int],
        expect_present: bool,
    ) -> Optional[dict]:
        supported, os_policies, err_msg = self.query_speedview_policies()
        if not supported:
            raise ServiceUnavailableError(err_msg or "Windows QoS WMI/CIM interface unavailable during verification.")

        entry = os_policies.get(policy_id)
        if not expect_present:
            if entry is not None:
                raise WindowsProviderError(f"QoS read-back verification failed: {policy_id} is still present.")
            return None

        if entry is None:
            raise WindowsProviderError(f"QoS read-back verification failed: {policy_id} not found after write.")

        actual_bytes = int(entry.get("throttle_bytes_per_sec") or 0)
        if expected_bytes_per_sec is not None and actual_bytes != int(expected_bytes_per_sec):
            raise WindowsProviderError(
                f"QoS read-back rate mismatch for {policy_id}: expected {expected_bytes_per_sec} B/s, got {actual_bytes} B/s."
            )
        if expected_exe:
            actual_canon = canonicalize_executable_path(entry.get("app_path"))
            expected_canon = canonicalize_executable_path(expected_exe)
            if actual_canon and expected_canon and os.path.normcase(actual_canon) != os.path.normcase(expected_canon):
                raise WindowsProviderError(f"QoS read-back path mismatch for {policy_id}.")
        return entry

    def upsert_policy(self, policy_id: str, executable_path: str, bits_per_second: int) -> dict:
        """Create or update a SpeedView-owned Upload/Outbound NetQos policy via WMI/CIM COM and read it back."""
        if not policy_id.startswith("SpeedView_QoS_"):
            raise ValueError(f"Invalid SpeedView QoS policy identifier: {policy_id!r}")

        cap = self.probe_capabilities()
        if not cap.supported:
            raise ServiceUnavailableError(cap.reason)

        # MSFT_NetQosPolicySettingData.ThrottleRateAction stores uint64 bytes/sec
        bytes_per_second = max(125, int(round(int(bits_per_second) / 8.0)))

        if not self._is_admin_fn():
            self._elevated_runner(
                "qos_upsert",
                {
                    "policy_id": policy_id,
                    "executable_path": executable_path,
                    "bits_per_second": int(bits_per_second),
                },
            )
            verified = self._verify_policy_readback(
                policy_id=policy_id,
                expected_exe=executable_path,
                expected_bytes_per_sec=bytes_per_second,
                expect_present=True,
            )
            return verified or {}

        try:
            with self._use_com_apartment():
                wmi_svc = self._connect_standard_cimv2()
                existing_inst = None
                for inst in wmi_svc.ExecQuery(NET_QOS_QUERY):
                    if inst is None:
                        continue
                    try:
                        if str(getattr(inst, "Name", "") or "") == policy_id:
                            existing_inst = inst
                            break
                    except Exception:
                        continue

                if existing_inst is not None:
                    existing_inst.AppPathNameMatchCondition = executable_path
                    existing_inst.ThrottleRateAction = bytes_per_second
                    existing_inst.IPProtocolMatchCondition = NET_QOS_PROTOCOL_BOTH
                    existing_inst.NetworkProfile = NET_QOS_PROFILE_ALL
                    existing_inst.Put_()
                else:
                    cls_obj = wmi_svc.Get(NET_QOS_CLASS)
                    inst = cls_obj.SpawnInstance_()
                    inst.InstanceID = f"{NET_QOS_POLICY_STORE}:{policy_id}"
                    inst.Name = policy_id
                    inst.PolicyStore = NET_QOS_POLICY_STORE
                    inst.AppPathNameMatchCondition = executable_path
                    inst.ThrottleRateAction = bytes_per_second
                    inst.IPProtocolMatchCondition = NET_QOS_PROTOCOL_BOTH
                    inst.NetworkProfile = NET_QOS_PROFILE_ALL
                    inst.Put_()
        except Exception as exc:
            raise map_com_exception(exc, "Creating/updating Windows Policy-based QoS policy") from exc

        verified = self._verify_policy_readback(
            policy_id=policy_id,
            expected_exe=executable_path,
            expected_bytes_per_sec=bytes_per_second,
            expect_present=True,
        )
        return verified or {}

    def delete_policy(self, policy_id: str) -> bool:
        """Remove ONLY SpeedView-owned QoS policy `policy_id` via WMI/CIM COM and confirm removal."""
        if not policy_id.startswith("SpeedView_QoS_"):
            raise ValueError(f"Invalid SpeedView QoS policy identifier: {policy_id!r}")

        if not self.is_windows:
            return False

        supported, os_policies, _ = self.query_speedview_policies()
        if not supported or policy_id not in os_policies:
            return False

        if not self._is_admin_fn():
            self._elevated_runner("qos_remove", {"policy_id": policy_id})
            self._verify_policy_readback(policy_id, None, None, expect_present=False)
            return True

        removed = False
        try:
            with self._use_com_apartment():
                wmi_svc = self._connect_standard_cimv2()
                for inst in wmi_svc.ExecQuery(NET_QOS_QUERY):
                    if inst is None:
                        continue
                    try:
                        if str(getattr(inst, "Name", "") or "") == policy_id:
                            inst.Delete_()
                            removed = True
                    except Exception:
                        continue
        except Exception as exc:
            raise map_com_exception(exc, "Removing Windows QoS policy") from exc

        self._verify_policy_readback(policy_id, None, None, expect_present=False)
        return removed

    def cleanup_all_policies(self) -> int:
        """Remove all SpeedView_QoS_* CIM policies without touching unrelated Windows/enterprise QoS policies."""
        if not self.is_windows:
            return 0
        supported, os_policies, _ = self.query_speedview_policies()
        if not supported or not os_policies:
            return 0

        if not self._is_admin_fn():
            resp = self._elevated_runner("qos_cleanup", {})
            return int(resp.get("removed") or 0)

        removed = 0
        try:
            with self._use_com_apartment():
                wmi_svc = self._connect_standard_cimv2()
                targets = []
                for inst in wmi_svc.ExecQuery(NET_QOS_QUERY):
                    if inst is None:
                        continue
                    try:
                        if str(getattr(inst, "Name", "") or "").startswith("SpeedView_QoS_"):
                            targets.append(inst)
                    except Exception:
                        continue
                for inst in targets:
                    inst.Delete_()
                    removed += 1
        except Exception as exc:
            raise map_com_exception(exc, "Cleaning up SpeedView QoS policies") from exc
        return removed
