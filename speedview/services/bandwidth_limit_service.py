from dataclasses import dataclass
import logging
import ntpath
import os
import platform
import time
from typing import Callable, Dict, List, Optional, Tuple

from speedview.models.bandwidth_policy import (
    BANDWIDTH_DIRECTION_BOTH,
    BANDWIDTH_DIRECTION_INBOUND,
    BANDWIDTH_DIRECTION_LABEL,
    BANDWIDTH_DIRECTION_OUTBOUND,
    BandwidthPolicy,
    BandwidthPolicyStore,
    VALID_BANDWIDTH_DIRECTIONS,
    validate_bandwidth_limit,
)
from speedview.models.firewall_app import (
    BandwidthPolicyState,
    build_qos_policy_name,
    canonical_identity_key,
    canonicalize_executable_path,
    is_windows_style_path,
)
from speedview.platform.windows.com_runtime import (
    ElevationCancelledError,
    ServiceUnavailableError,
    WindowsProviderError,
    is_admin,
)
from speedview.platform.windows.network_kill import terminate_executable_connections
from speedview.platform.windows.qos_provider import WindowsQosProvider
from speedview.platform.windows.windivert_provider import (
    WindowsWindivertProvider,
    WindivertCapability,
)
from speedview.services.win_ops import validate_existing_executable


logger = logging.getLogger(__name__)


def _windivert_rule_matches(status: dict, exe_key: str, pol: BandwidthPolicy) -> Tuple[bool, Optional[int], Optional[int]]:
    """Return (found_enabled, actual_max_bytes, actual_dir_mismatch_flag_or_None)."""
    for rule in status.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("key") or "") != exe_key:
            continue
        if not rule.get("enabled", True):
            return False, None, None
        try:
            legacy_bytes = int(rule.get("bytes_per_second") or 0)
        except (TypeError, ValueError):
            legacy_bytes = 0

        down_bps, up_bps = pol.effective_rates_bps()
        expected_down = max(1, down_bps // 8) if down_bps > 0 else 0
        expected_up = max(1, up_bps // 8) if up_bps > 0 else 0

        if "download_bytes_per_second" in rule or "upload_bytes_per_second" in rule:
            try:
                actual_down = int(rule.get("download_bytes_per_second") or 0)
                actual_up = int(rule.get("upload_bytes_per_second") or 0)
            except (TypeError, ValueError):
                actual_down, actual_up = 0, 0
            down_ok = (expected_down == 0 and actual_down == 0) or (
                expected_down > 0 and abs(actual_down - expected_down) <= 1
            )
            up_ok = (expected_up == 0 and actual_up == 0) or (
                expected_up > 0 and abs(actual_up - expected_up) <= 1
            )
            if down_ok and up_ok:
                return True, max(actual_down, actual_up), None
            return True, max(actual_down, actual_up), max(expected_down, expected_up)

        expected_legacy = max(1, int(pol.bits_per_second) // 8)
        if abs(legacy_bytes - expected_legacy) <= 1:
            return True, legacy_bytes, None
        return True, legacy_bytes, expected_legacy
    return False, None, None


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
    Service layer for per-application bandwidth throttling integrating:
      1. WinDivert bidirectional packet shaping (Download + Upload + Unbound UDP/QUIC)
      2. Windows-native WMI/CIM Policy-based QoS fallback (Upload / Outbound via pacer.sys)

    Policies are persisted atomically, verified by OS read-back or engine heartbeat,
    reconciled at startup/refresh, and torn down cleanly on exit or uninstall.
    """

    def __init__(
        self,
        store: Optional[BandwidthPolicyStore] = None,
        provider: Optional[WindowsQosProvider] = None,
        platform_name: Optional[str] = None,
        path_exists_fn: Optional[Callable[[str], bool]] = None,
        windivert_provider: Optional[WindowsWindivertProvider] = None,
        enable_windivert: Optional[bool] = None,
        conn_killer_fn: Optional[Callable[[str], int]] = None,
    ):
        self.store = store or BandwidthPolicyStore()
        self._platform = platform_name or (provider._platform if provider is not None else platform.system())
        self.provider = provider or WindowsQosProvider(platform_name=self._platform)
        self._path_exists_fn = path_exists_fn or os.path.isfile
        self._conn_killer_fn = conn_killer_fn

        if windivert_provider is not None:
            self._windivert = windivert_provider
        elif enable_windivert is True or (enable_windivert is None and provider is None):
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
        """Inspect host OS, WinDivert bidirectional engine, and WMI NetQoS CIM support."""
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
        direction: str = "auto",
        download_limit_value=None,
        download_limit_unit: Optional[str] = None,
        upload_limit_value=None,
        upload_limit_unit: Optional[str] = None,
        kill_existing_connections: bool = False,
    ) -> BandwidthPolicy:
        """Validate path + limit, apply WinDivert bidirectional or Windows QoS CIM throttle, verify, and persist."""
        canon = validate_existing_executable(executable_path, path_exists_fn=self._path_exists_fn)
        _nv, _nu, _kbps, base_bps = validate_bandwidth_limit(limit_value, limit_unit)

        if not self.is_windows:
            raise ServiceUnavailableError(
                "Windows Policy-based QoS bandwidth throttling is only available on Windows."
            )

        cap = self.probe_capabilities()
        if not cap.supported or not (cap.outbound_supported or cap.inbound_supported):
            raise ServiceUnavailableError(cap.reason)

        norm_dir = str(direction or "auto").strip().lower()
        if norm_dir == "auto":
            norm_dir = BANDWIDTH_DIRECTION_BOTH if cap.inbound_supported else BANDWIDTH_DIRECTION_OUTBOUND
        if norm_dir not in VALID_BANDWIDTH_DIRECTIONS:
            raise ValueError(f"Unsupported bandwidth direction: {direction!r}")

        if norm_dir in (BANDWIDTH_DIRECTION_INBOUND, BANDWIDTH_DIRECTION_BOTH) and not cap.inbound_supported:
            if norm_dir == BANDWIDTH_DIRECTION_INBOUND:
                raise ServiceUnavailableError(
                    cap.inbound_reason or "Download / inbound throttling requires the WinDivert engine."
                )
            norm_dir = BANDWIDTH_DIRECTION_OUTBOUND

        down_bps = None
        up_bps = None
        if download_limit_value is not None:
            _, _, _, down_bps = validate_bandwidth_limit(download_limit_value, download_limit_unit or limit_unit)
        if upload_limit_value is not None:
            _, _, _, up_bps = validate_bandwidth_limit(upload_limit_value, upload_limit_unit or limit_unit)

        base_name = ntpath.basename(canon) if is_windows_style_path(canon) else os.path.basename(canon)
        policy = BandwidthPolicy.create(
            executable_path=canon,
            display_name=(display_name or base_name).strip(),
            limit_value=limit_value,
            limit_unit=limit_unit,
            enabled=True,
            state=BandwidthPolicyState.CONFIGURED,
            direction=norm_dir,
            upload_bits_per_second=up_bps if up_bps is not None else (base_bps if norm_dir != BANDWIDTH_DIRECTION_INBOUND else None),
            download_bits_per_second=down_bps if down_bps is not None else (base_bps if norm_dir != BANDWIDTH_DIRECTION_OUTBOUND else None),
            backend="windivert" if (cap.inbound_supported and self._windivert_capability() is not None) else "qos",
        )

        if cap.inbound_supported and self._windivert_capability() is not None:
            try:
                result = self._apply_limit_windivert(policy, canon)
            except ElevationCancelledError:
                raise
            except ServiceUnavailableError as wd_exc:
                # Graceful fallback to Windows Policy-based QoS when WinDivert driver is blocked on Pro/Enterprise
                if norm_dir == BANDWIDTH_DIRECTION_INBOUND:
                    raise
                qos_cap = self.provider.probe_capabilities()
                if not qos_cap.supported:
                    raise wd_exc
                logger.warning("WinDivert unavailable (%s); falling back to Windows Policy QoS.", wd_exc)
                policy.direction = BANDWIDTH_DIRECTION_OUTBOUND
                policy.download_bits_per_second = None
                policy.backend = "qos"
                result = self._apply_limit_qos(
                    policy,
                    canon,
                    note="WinDivert driver unavailable; fallback to Upload / Outbound via Windows Policy QoS.",
                )
        else:
            result = self._apply_limit_qos(policy, canon)

        if kill_existing_connections:
            try:
                killer = self._conn_killer_fn or (lambda p: terminate_executable_connections(p, platform_name=self._platform))
                killer(canon)
            except Exception as exc:
                logger.debug("Optional socket reset after throttle failed: %s", exc)

        return result

    def _apply_limit_qos(
        self,
        policy: BandwidthPolicy,
        canon: str,
        note: Optional[str] = None,
    ) -> BandwidthPolicy:
        effective_bps = int(policy.upload_bits_per_second or policy.bits_per_second)
        policy.direction = BANDWIDTH_DIRECTION_OUTBOUND
        policy.backend = "qos"
        self.provider.upsert_policy(
            policy_id=policy.policy_id,
            executable_path=canon,
            bits_per_second=effective_bps,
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
        if abs(os_bps - effective_bps) > 8:
            policy.state = BandwidthPolicyState.CONFIGURED
            policy.last_error = (
                f"OS throttle rate ({os_bps} bps) differs from configured ({effective_bps} bps)."
            )
            self.store.upsert(policy)
            raise WindowsProviderError(policy.last_error)

        policy.state = BandwidthPolicyState.ACTIVE
        policy.last_error = note
        self.store.upsert(policy)
        return policy

    def _apply_limit_windivert(self, policy: BandwidthPolicy, canon: str) -> BandwidthPolicy:
        """Persist the policy, start the elevated WinDivert engine, and verify rule load."""
        policy.backend = "windivert"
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
        deadline = time.monotonic() + 12.0
        confirmed_status = None
        poll_interval = 0.15
        while time.monotonic() < deadline:
            status = self._windivert.engine_status()
            if status is not None:
                found, _actual, mismatch = _windivert_rule_matches(status, exe_key, policy)
                if found and mismatch is None:
                    confirmed_status = status
                    break
            time.sleep(poll_interval)
            poll_interval = min(0.4, poll_interval + 0.05)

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
        """Remove SpeedView's QoS/WinDivert policy for `executable_path` and persist removal."""
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise ValueError("A canonical executable path is required to remove a bandwidth limit.")

        policy_id = build_qos_policy_name(canon)
        existing_in_store = self.store.get(canon)

        if self.is_windows:
            try:
                self.provider.delete_policy(policy_id)
            except Exception as exc:
                if existing_in_store and getattr(existing_in_store, "backend", "") == "qos":
                    raise
                logger.debug("QoS delete skipped/ignored: %s", exc)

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
            target_bps = int(pol.upload_bits_per_second or pol.bits_per_second)
            os_app = canonicalize_executable_path(os_entry.get("app_path"))
            app_matches = os_app is None or canonical_identity_key(os_app) == key
            if abs(os_bps - target_bps) <= 8 and app_matches:
                pol.state = BandwidthPolicyState.ACTIVE
                pol.last_error = None
            else:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "OS QoS settings differ from saved SpeedView configuration."

        self.store.save(policies)
        return list(policies.values())

    def _reconcile_policies_windivert(self, policies: Dict[str, BandwidthPolicy]) -> List[BandwidthPolicy]:
        """Reconcile policies against the live WinDivert engine heartbeat/rules (with QoS fallback check)."""
        status = self._windivert.engine_status()
        qos_supported = False
        qos_policies: Dict[str, dict] = {}
        if any(getattr(p, "backend", "") == "qos" for p in policies.values()):
            qos_supported, qos_policies, _ = self.query_os_policies()

        for key, pol in policies.items():
            if not getattr(pol, "enabled", True):
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "Policy is disabled."
                continue

            if getattr(pol, "backend", "") == "qos" and qos_supported and pol.policy_id in qos_policies:
                os_entry = qos_policies[pol.policy_id]
                os_bps = int(os_entry.get("throttle_bps") or 0)
                target_bps = int(pol.upload_bits_per_second or pol.bits_per_second)
                if abs(os_bps - target_bps) <= 8:
                    pol.state = BandwidthPolicyState.ACTIVE
                    continue

            if status is None:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "WinDivert engine is not running; re-apply the limit to start it."
                continue

            found, actual, mismatch = _windivert_rule_matches(status, key, pol)
            if not found:
                pol.state = BandwidthPolicyState.MISSING
                pol.last_error = "Rule not loaded by the WinDivert engine (re-apply to enforce)."
                continue
            if mismatch is not None:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = (
                    f"Engine rate ({actual} B/s) differs from configured ({mismatch} B/s)."
                )
                continue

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

        self.store.save(policies)
        return list(policies.values())

    def reconcile_on_startup(self, allow_uac: bool = False) -> List[BandwidthPolicy]:
        """Reconcile persisted policies at app launch; auto-starts WinDivert if elevated (or allow_uac=True)."""
        policies = self.store.load()
        if not policies:
            return []
        enabled = [p for p in policies.values() if getattr(p, "enabled", True)]
        if enabled and self._windivert_capability() is not None:
            can_start = bool(allow_uac) or bool(getattr(self._windivert, "_is_admin_fn", is_admin)())
            if can_start and self._windivert.engine_status() is None:
                try:
                    self._windivert.ensure_engine_running()
                except Exception as exc:
                    logger.warning("Startup WinDivert engine launch skipped: %s", exc)
        return self.reconcile_policies()

    def shutdown(self) -> None:
        """Stop any running SpeedView WinDivert shaping helper cleanly on application exit."""
        if self._windivert is None:
            return
        try:
            self._windivert.stop_engine()
        except Exception as exc:
            logger.debug("WinDivert engine shutdown error: %s", exc)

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
