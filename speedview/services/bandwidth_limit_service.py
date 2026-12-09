from dataclasses import dataclass
import logging
import ntpath
import os
import platform
import time
from typing import Callable, Dict, List, Optional, Tuple

from speedview.models.bandwidth_policy import (
    BANDWIDTH_DIRECTION_LABEL,
    BandwidthPolicy,
    BandwidthPolicyStore,
    validate_bandwidth_limit,
)
from speedview.models.firewall_app import (
    BandwidthPolicyState,
    build_qos_policy_name,
    canonical_identity_key,
    canonicalize_executable_path,
    is_windows_style_path,
)
from speedview.platform.windows.com_runtime import ServiceUnavailableError, WindowsProviderError
from speedview.platform.windows.qos_provider import WindowsQosProvider
from speedview.platform.windows.windivert_provider import (
    WindowsWindivertProvider,
    WindivertCapability,
)
from speedview.services.win_ops import validate_existing_executable


logger = logging.getLogger(__name__)


def _windivert_rule_bytes(status: dict, exe_key: str) -> Optional[int]:
    for rule in status.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("key") or "") != exe_key:
            continue
        if not rule.get("enabled", True):
            return None
        try:
            return int(rule.get("bytes_per_second") or 0)
        except (TypeError, ValueError):
            return None
    return None


@dataclass
class BandwidthCapability:
    supported: bool
    outbound_supported: bool
    inbound_supported: bool = False
    requires_elevation: bool = True
    direction_label: str = BANDWIDTH_DIRECTION_LABEL
    reason: str = ""
    inbound_reason: str = (
        "Download / inbound per-app throttling is unsupported without a kernel packet-filter driver."
    )


class BandwidthLimitService:
    """
    Service layer for per-application bandwidth throttling backed by Windows-native WMI/CIM Policy-based QoS
    (WindowsQosProvider -> ROOT\\StandardCimv2\\MSFT_NetQosPolicySettingData).

    Enforcement Characteristics:
      - Upload / Outbound rates are managed via documented Windows Policy-based QoS CIM objects.
      - Download / Inbound per-app shaping is explicitly reported as unsupported without a kernel driver.
      - Policies are persisted atomically and reconciled against live OS QoS state at startup/refresh.
    """

    def __init__(
        self,
        store: Optional[BandwidthPolicyStore] = None,
        provider: Optional[WindowsQosProvider] = None,
        platform_name: Optional[str] = None,
        path_exists_fn: Optional[Callable[[str], bool]] = None,
        windivert_provider: Optional[WindowsWindivertProvider] = None,
        enable_windivert: bool = False,
    ):
        self.store = store or BandwidthPolicyStore()
        self._platform = platform_name or (provider._platform if provider is not None else platform.system())
        self.provider = provider or WindowsQosProvider(platform_name=self._platform)
        self._path_exists_fn = path_exists_fn or os.path.isfile
        if windivert_provider is not None:
            self._windivert = windivert_provider
        elif enable_windivert:
            self._windivert = WindowsWindivertProvider(platform_name=self._platform)
        else:
            self._windivert = None

    def _windivert_capability(self) -> Optional[WindivertCapability]:
        if self._windivert is None or not self.is_windows:
            return None
        try:
            cap = self._windivert.probe_capabilities()
        except Exception as exc:
            logger.debug("WinDivert capability probe failed: %s", exc)
            return None
        return cap if cap.supported else None

    @property
    def is_windows(self) -> bool:
        return self._platform == "Windows"

    def query_os_policies(self) -> Tuple[bool, Dict[str, dict], Optional[str]]:
        """Return (qos_supported, {policy_id: raw_os_policy_dict}, reason_if_unavailable)."""
        if not self.is_windows:
            return (
                False,
                {},
                "Windows Policy-based QoS bandwidth throttling is only available on Windows 10/11.",
            )
        return self.provider.query_speedview_policies()

    def probe_capabilities(self) -> BandwidthCapability:
        """Inspect host OS, edition, Psched driver, WMI NetQoS CIM, and WinDivert shaping support."""
        if not self.is_windows:
            return BandwidthCapability(
                supported=False,
                outbound_supported=False,
                inbound_supported=False,
                requires_elevation=False,
                reason="Windows bandwidth throttling is only available on Windows 10/11.",
            )

        wd_cap = self._windivert_capability()
        if wd_cap is not None:
            return BandwidthCapability(
                supported=True,
                outbound_supported=True,
                inbound_supported=True,
                requires_elevation=wd_cap.requires_elevation,
                direction_label=wd_cap.direction_label,
                reason=wd_cap.reason,
                inbound_reason="",
            )

        res = self.provider.probe_capabilities()
        return BandwidthCapability(
            supported=res.supported,
            outbound_supported=res.outbound_supported,
            inbound_supported=res.inbound_supported,
            requires_elevation=res.requires_elevation,
            direction_label=res.direction_label,
            reason=res.reason,
            inbound_reason=res.inbound_reason,
        )

    def get_saved_policy(self, executable_path: Optional[str]) -> Optional[BandwidthPolicy]:
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            return None
        return self.store.get(canon)

    def get_all_policies(self) -> List[BandwidthPolicy]:
        return self.store.all()

    def apply_limit(
        self,
        executable_path: Optional[str],
        display_name: str,
        limit_value,
        limit_unit: str = "Mbps",
    ) -> BandwidthPolicy:
        """Validate path + limit, apply Windows Policy-based QoS CIM rule (Upload/Outbound), verify read-back, and persist."""
        canon = validate_existing_executable(executable_path, path_exists_fn=self._path_exists_fn)
        validate_bandwidth_limit(limit_value, limit_unit)

        if not self.is_windows:
            raise ServiceUnavailableError(
                "Windows Policy-based QoS bandwidth throttling is only available on Windows."
            )

        cap = self.probe_capabilities()
        if not cap.supported or not (cap.outbound_supported or cap.inbound_supported):
            raise ServiceUnavailableError(cap.reason)

        base_name = ntpath.basename(canon) if is_windows_style_path(canon) else os.path.basename(canon)
        policy = BandwidthPolicy.create(
            executable_path=canon,
            display_name=(display_name or base_name).strip(),
            limit_value=limit_value,
            limit_unit=limit_unit,
            enabled=True,
            state=BandwidthPolicyState.CONFIGURED,
        )

        if cap.inbound_supported and self._windivert_capability() is not None:
            return self._apply_limit_windivert(policy, canon)

        self.provider.upsert_policy(
            policy_id=policy.policy_id,
            executable_path=canon,
            bits_per_second=int(policy.bits_per_second),
        )

        # Fresh OS verification — never claim active unless CIM read-back confirms policy & rate
        supported, os_policies, err_msg = self.query_os_policies()
        if not supported:
            raise ServiceUnavailableError(err_msg or "Unable to verify Windows QoS policy after applying.")

        os_entry = os_policies.get(policy.policy_id)
        if not os_entry:
            raise WindowsProviderError(
                f"Windows QoS did not confirm active policy {policy.policy_id} for {canon}."
            )

        os_bps = int(os_entry.get("throttle_bps") or 0)
        # Allow minor <= 7 bps integer division rounding between bits/s and WMI uint64 bytes/s
        if abs(os_bps - int(policy.bits_per_second)) > 8:
            policy.state = BandwidthPolicyState.CONFIGURED
            policy.last_error = (
                f"OS throttle rate ({os_bps} bps) differs from configured ({policy.bits_per_second} bps)."
            )
            self.store.upsert(policy)
            raise WindowsProviderError(policy.last_error)

        policy.state = BandwidthPolicyState.ACTIVE
        policy.last_error = None
        self.store.upsert(policy)
        return policy

    def _apply_limit_windivert(self, policy: BandwidthPolicy, canon: str) -> BandwidthPolicy:
        """Persist the policy, start the elevated WinDivert engine, and verify rule load."""
        policy.direction = "both"
        policy.state = BandwidthPolicyState.CONFIGURED
        policy.last_error = None
        self.store.upsert(policy)

        try:
            self._windivert.ensure_engine_running()
        except Exception as exc:
            policy.last_error = str(exc)
            self.store.upsert(policy)
            raise

        exe_key = canonical_identity_key(canon)
        expected_bytes = max(1, int(policy.bits_per_second) // 8)
        deadline = time.monotonic() + 12.0
        confirmed_status = None
        while time.monotonic() < deadline:
            status = self._windivert.engine_status()
            if status is not None:
                actual = _windivert_rule_bytes(status, exe_key)
                if actual is not None and abs(actual - expected_bytes) <= 1:
                    confirmed_status = status
                    break
            time.sleep(0.4)

        if confirmed_status is None:
            policy.state = BandwidthPolicyState.CONFIGURED
            policy.last_error = "WinDivert engine is running but has not loaded this rule yet."
            self.store.upsert(policy)
            raise ServiceUnavailableError(policy.last_error)

        if confirmed_status.get("status") == "degraded" or confirmed_status.get("degraded"):
            policy.state = BandwidthPolicyState.DEGRADED
            policy.last_error = (
                confirmed_status.get("degraded_reason")
                or confirmed_status.get("error")
                or "WinDivert engine is degraded; unattributed or errored flows fail open."
            )
            self.store.upsert(policy)
            return policy

        policy.state = BandwidthPolicyState.ACTIVE
        policy.last_error = None
        self.store.upsert(policy)
        return policy

    def _maybe_stop_windivert_engine(self) -> None:
        """Stop the shaping engine when no enabled policies remain (best-effort)."""
        if self._windivert is None:
            return
        try:
            remaining = [p for p in self.store.all() if getattr(p, "enabled", True)]
        except Exception:
            remaining = [object()]
        if remaining:
            return
        try:
            self._windivert.stop_engine()
        except Exception as exc:
            logger.debug("WinDivert engine stop failed: %s", exc)

    def remove_limit(self, executable_path: Optional[str]) -> bool:
        """Remove ONLY SpeedView's QoS policy for executable_path from Windows QoS and local config."""
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise ValueError("A canonical executable path is required to remove a bandwidth limit.")

        policy_id = build_qos_policy_name(canon)
        existing_in_store = self.store.get(canon)

        if self.is_windows:
            self.provider.delete_policy(policy_id)

        removed = self.store.remove(canon)
        self._maybe_stop_windivert_engine()
        return bool(removed or existing_in_store is not None)

    def reconcile_policies(self) -> List[BandwidthPolicy]:
        """Reconcile persisted policies against actual OS state (never fake active status)."""
        policies = self.store.load()
        if not policies:
            return []

        if self._windivert_capability() is not None:
            return self._reconcile_policies_windivert(policies)

        supported, os_policies, err_msg = self.query_os_policies()
        for key, pol in policies.items():
            if not supported:
                pol.state = BandwidthPolicyState.UNSUPPORTED
                pol.last_error = err_msg or "Windows Policy-based QoS is unavailable on this system."
                continue

            os_entry = os_policies.get(pol.policy_id)
            if os_entry is None:
                pol.state = BandwidthPolicyState.MISSING
                pol.last_error = "Policy missing from Windows QoS store (re-apply to enforce)."
                continue

            os_bps = int(os_entry.get("throttle_bps") or 0)
            os_app = canonicalize_executable_path(os_entry.get("app_path"))
            app_matches = os_app is None or canonical_identity_key(os_app) == key
            if abs(os_bps - int(pol.bits_per_second)) <= 8 and app_matches:
                pol.state = BandwidthPolicyState.ACTIVE
                pol.last_error = None
            else:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "OS QoS settings differ from saved SpeedView configuration."

        self.store.save(policies)
        return list(policies.values())

    def _reconcile_policies_windivert(self, policies: Dict[str, BandwidthPolicy]) -> List[BandwidthPolicy]:
        """Reconcile policies against the live WinDivert engine heartbeat/rules."""
        status = self._windivert.engine_status()
        rules = {}
        if status is not None:
            for rule in status.get("rules") or []:
                if isinstance(rule, dict) and rule.get("key"):
                    rules[str(rule["key"])] = rule

        for key, pol in policies.items():
            if not getattr(pol, "enabled", True):
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "Policy is disabled."
                continue
            if status is None:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "WinDivert engine is not running; re-apply the limit to start it."
                continue
            rule = rules.get(key)
            if rule is None:
                pol.state = BandwidthPolicyState.MISSING
                pol.last_error = "Rule not loaded by the WinDivert engine (re-apply to enforce)."
                continue
            if not rule.get("enabled", True):
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "Rule is disabled in the engine status."
                continue
            try:
                actual_bytes = int(rule.get("bytes_per_second") or 0)
            except (TypeError, ValueError):
                actual_bytes = 0
            expected_bytes = max(1, int(pol.bits_per_second) // 8)
            if abs(actual_bytes - expected_bytes) <= 1:
                if status.get("status") == "degraded" or status.get("degraded"):
                    pol.state = BandwidthPolicyState.DEGRADED
                    pol.last_error = (
                        status.get("degraded_reason")
                        or status.get("error")
                        or "WinDivert engine is degraded; unattributed or errored flows fail open."
                    )
                else:
                    pol.state = BandwidthPolicyState.ACTIVE
                    pol.last_error = None
            else:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = (
                    f"Engine rate ({actual_bytes} B/s) differs from configured ({expected_bytes} B/s)."
                )

        self.store.save(policies)
        return list(policies.values())

    def cleanup_all_policies(self) -> int:
        """Remove ONLY SpeedView-owned bandwidth policies (QoS CIM + WinDivert engine) and clear store."""
        removed_count = 0
        if self.is_windows:
            try:
                removed_count = int(self.provider.cleanup_all_policies())
            except Exception as exc:
                logger.warning("Failed to remove Windows QoS policies during cleanup: %s", exc)
                raise
        if self._windivert is not None:
            try:
                self._windivert.stop_engine()
            except Exception as exc:
                logger.debug("WinDivert engine stop during cleanup failed: %s", exc)
        self.store.clear()
        return removed_count
