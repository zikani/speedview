from dataclasses import dataclass
import logging
import ntpath
import os
import platform
from typing import Any, Callable, Dict, List, Optional, Tuple

from speedview.models.bandwidth_policy import (
    BANDWIDTH_DIRECTION_LABEL,
    BandwidthPolicy,
    BandwidthPolicyStore,
    BandwidthValidationError,
    validate_bandwidth_limit,
)
from speedview.models.firewall_app import (
    BandwidthPolicyState,
    build_qos_policy_name,
    canonical_identity_key,
    canonicalize_executable_path,
    is_windows_style_path,
)
from speedview.services.win_ops import (
    InvalidExecutableError,
    ServiceUnavailableError,
    SpeedViewSecurityOpsError,
    is_admin,
    run_powershell_json,
    validate_existing_executable,
)


logger = logging.getLogger(__name__)


_PROBE_QOS_PS = r"""
$newCmd = Get-Command -Name 'New-NetQosPolicy' -ErrorAction SilentlyContinue
$getCmd = Get-Command -Name 'Get-NetQosPolicy' -ErrorAction SilentlyContinue
if ($null -eq $newCmd -or $null -eq $getCmd) {
    @{
        ok = $true
        supported = $false
        reason = 'Windows Policy-based QoS cmdlets (NetQosPolicy) are not available on this Windows edition.'
    } | ConvertTo-Json -Compress
    exit 0
}
try {
    $existing = @(Get-NetQosPolicy -PolicyStore localhost -ErrorAction Stop | Where-Object { $_.Name -like 'SpeedView_QoS_*' })
    $items = @(
        foreach ($p in $existing) {
            [pscustomobject]@{
                name = [string]$p.Name
                app_path = [string]$p.AppPathNameMatchCondition
                throttle_bps = [int64]$p.ThrottleRateActionBitsPerSecond
            }
        }
    )
    @{
        ok = $true
        supported = $true
        policies = $items
    } | ConvertTo-Json -Depth 4 -Compress
} catch {
    @{
        ok = $true
        supported = $false
        reason = $_.Exception.Message
    } | ConvertTo-Json -Compress
}
"""


_APPLY_QOS_POLICY_PS = r"""
$res = @{ ok = $true }
try {
    $newCmd = Get-Command -Name 'New-NetQosPolicy' -ErrorAction SilentlyContinue
    if ($null -eq $newCmd) {
        throw 'Windows Policy-based QoS (New-NetQosPolicy) is not available on this Windows edition.'
    }
    $exe = [string]$SpeedViewPayload.executable_path
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw "Executable does not exist: $exe"
    }
    $name = [string]$SpeedViewPayload.policy_id
    if ($name -notlike 'SpeedView_QoS_*') {
        throw "Invalid SpeedView QoS policy identifier: $name"
    }
    $bps = [int64]$SpeedViewPayload.bits_per_second
    if ($bps -lt 1000) {
        throw 'Throttle rate must be at least 1000 bits per second (1 Kbps).'
    }

    $existing = Get-NetQosPolicy -Name $name -PolicyStore localhost -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Set-NetQosPolicy -Name $name -PolicyStore localhost -AppPathNameMatchCondition $exe -ThrottleRateActionBitsPerSecond $bps -ErrorAction Stop | Out-Null
    } else {
        New-NetQosPolicy -Name $name -PolicyStore localhost -AppPathNameMatchCondition $exe -ThrottleRateActionBitsPerSecond $bps -ErrorAction Stop | Out-Null
    }
} catch {
    $res = @{ ok = $false; error = $_.Exception.Message }
}
$json = $res | ConvertTo-Json -Compress
if ($SpeedViewPayload.output_file) {
    Set-Content -LiteralPath $SpeedViewPayload.output_file -Value $json -Encoding UTF8
} else {
    Write-Output $json
}
if (-not $res.ok) { exit 1 }
"""


_REMOVE_QOS_POLICY_PS = r"""
$res = @{ ok = $true; removed = $false }
try {
    $name = [string]$SpeedViewPayload.policy_id
    if ($name -notlike 'SpeedView_QoS_*') {
        throw "Invalid SpeedView QoS policy identifier: $name"
    }
    $existing = Get-NetQosPolicy -Name $name -PolicyStore localhost -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Remove-NetQosPolicy -Name $name -PolicyStore localhost -Confirm:$false -ErrorAction Stop | Out-Null
        $res.removed = $true
    }
} catch {
    $res = @{ ok = $false; error = $_.Exception.Message }
}
$json = $res | ConvertTo-Json -Compress
if ($SpeedViewPayload.output_file) {
    Set-Content -LiteralPath $SpeedViewPayload.output_file -Value $json -Encoding UTF8
} else {
    Write-Output $json
}
if (-not $res.ok) { exit 1 }
"""


_CLEANUP_ALL_QOS_PS = r"""
$res = @{ ok = $true; removed = 0 }
try {
    $getCmd = Get-Command -Name 'Get-NetQosPolicy' -ErrorAction SilentlyContinue
    if ($null -ne $getCmd) {
        $policies = @(Get-NetQosPolicy -PolicyStore localhost -ErrorAction SilentlyContinue | Where-Object {
            $_.Name -like 'SpeedView_QoS_*'
        })
        foreach ($p in $policies) {
            Remove-NetQosPolicy -Name $p.Name -PolicyStore localhost -Confirm:$false -ErrorAction Stop | Out-Null
            $res.removed = [int]$res.removed + 1
        }
    }
} catch {
    $res = @{ ok = $false; error = $_.Exception.Message }
}
$json = $res | ConvertTo-Json -Compress
if ($SpeedViewPayload.output_file) {
    Set-Content -LiteralPath $SpeedViewPayload.output_file -Value $json -Encoding UTF8
} else {
    Write-Output $json
}
if (-not $res.ok) { exit 1 }
"""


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
    Service layer for per-application bandwidth throttling via Windows Policy-based QoS (NetQosPolicy).

    Enforcement Characteristics:
      - Windows Policy-based QoS enforces Upload / Outbound traffic rates per executable path.
      - Download / Inbound per-app shaping is explicitly reported as unsupported without a kernel driver.
      - Policies are stored persistently and reconciled against live OS QoS state at startup/refresh.
    """

    def __init__(
        self,
        store: Optional[BandwidthPolicyStore] = None,
        ps_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        platform_name: Optional[str] = None,
        path_exists_fn: Optional[Callable[[str], bool]] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
    ):
        self.store = store or BandwidthPolicyStore()
        self._ps_runner = ps_runner or run_powershell_json
        self._platform = platform_name or platform.system()
        self._path_exists_fn = path_exists_fn or os.path.isfile
        self._is_admin_fn = is_admin_fn or is_admin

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
        try:
            resp = self._ps_runner(_PROBE_QOS_PS, payload={}, timeout=15.0, elevated=False)
        except SpeedViewSecurityOpsError as exc:
            return False, {}, str(exc)

        supported = bool(resp.get("supported", False))
        if not supported:
            return (
                False,
                {},
                str(resp.get("reason") or "Windows Policy-based QoS is unavailable on this system."),
            )

        policies_by_name: Dict[str, dict] = {}
        for item in resp.get("policies") or []:
            if isinstance(item, dict) and item.get("name"):
                policies_by_name[str(item["name"])] = item
        return True, policies_by_name, None

    def probe_capabilities(self) -> BandwidthCapability:
        """Inspect host OS and edition support for per-application Upload / Outbound throttling."""
        supported, _policies, reason = self.query_os_policies()
        if not supported:
            return BandwidthCapability(
                supported=False,
                outbound_supported=False,
                inbound_supported=False,
                requires_elevation=False,
                reason=reason or "Per-app bandwidth throttling is unsupported on this platform.",
            )

        needs_uac = not bool(self._is_admin_fn())
        return BandwidthCapability(
            supported=True,
            outbound_supported=True,
            inbound_supported=False,
            requires_elevation=needs_uac,
            reason=(
                "Upload / Outbound per-app throttling supported via Windows Policy-based QoS "
                "(administrator approval required)."
                if needs_uac
                else "Upload / Outbound per-app throttling supported via Windows Policy-based QoS."
            ),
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
        """Validate path + limit, apply Windows NetQosPolicy (Upload/Outbound), verify OS state, and persist."""
        canon = validate_existing_executable(executable_path, path_exists_fn=self._path_exists_fn)
        validate_bandwidth_limit(limit_value, limit_unit)

        if not self.is_windows:
            raise ServiceUnavailableError(
                "Windows Policy-based QoS bandwidth throttling is only available on Windows."
            )

        cap = self.probe_capabilities()
        if not cap.supported or not cap.outbound_supported:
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

        payload = {
            "policy_id": policy.policy_id,
            "executable_path": canon,
            "bits_per_second": int(policy.bits_per_second),
        }
        self._ps_runner(_APPLY_QOS_POLICY_PS, payload=payload, timeout=30.0, elevated=True)

        # Fresh OS verification — never claim active unless OS confirms the policy exists
        supported, os_policies, err_msg = self.query_os_policies()
        if not supported:
            raise ServiceUnavailableError(err_msg or "Unable to verify Windows QoS policy after applying.")

        os_entry = os_policies.get(policy.policy_id)
        if not os_entry:
            raise SpeedViewSecurityOpsError(
                f"Windows QoS did not confirm active policy {policy.policy_id} for {canon}."
            )

        os_bps = int(os_entry.get("throttle_bps") or 0)
        if os_bps != int(policy.bits_per_second):
            policy.state = BandwidthPolicyState.CONFIGURED
            policy.last_error = (
                f"OS throttle rate ({os_bps} bps) differs from configured ({policy.bits_per_second} bps)."
            )
            self.store.upsert(policy)
            raise SpeedViewSecurityOpsError(policy.last_error)

        policy.state = BandwidthPolicyState.ACTIVE
        policy.last_error = None
        self.store.upsert(policy)
        return policy

    def remove_limit(self, executable_path: Optional[str]) -> bool:
        """Remove ONLY SpeedView's QoS policy for executable_path from Windows QoS and local config."""
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise InvalidExecutableError("A canonical executable path is required to remove a bandwidth limit.")

        policy_id = build_qos_policy_name(canon)
        existing_in_store = self.store.get(canon)

        if self.is_windows:
            supported, os_policies, _err = self.query_os_policies()
            if supported and policy_id in os_policies:
                self._ps_runner(
                    _REMOVE_QOS_POLICY_PS,
                    payload={"policy_id": policy_id},
                    timeout=30.0,
                    elevated=True,
                )
                supported_after, os_after, _ = self.query_os_policies()
                if supported_after and policy_id in os_after:
                    raise SpeedViewSecurityOpsError(
                        f"Windows QoS policy {policy_id} is still present after removal."
                    )

        removed = self.store.remove(canon)
        return bool(removed or existing_in_store is not None)

    def reconcile_policies(self) -> List[BandwidthPolicy]:
        """Reconcile persisted policies against actual OS NetQosPolicy state (never fake active status)."""
        policies = self.store.load()
        if not policies:
            return []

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
            if os_bps == int(pol.bits_per_second) and app_matches:
                pol.state = BandwidthPolicyState.ACTIVE
                pol.last_error = None
            else:
                pol.state = BandwidthPolicyState.CONFIGURED
                pol.last_error = "OS QoS settings differ from saved SpeedView configuration."

        self.store.save(policies)
        return list(policies.values())

    def cleanup_all_policies(self) -> int:
        """Remove ONLY SpeedView-owned QoS policies (SpeedView_QoS_*) from Windows and clear store."""
        removed_count = 0
        if self.is_windows:
            try:
                supported, os_policies, _ = self.query_os_policies()
                if supported and os_policies:
                    resp = self._ps_runner(
                        _CLEANUP_ALL_QOS_PS,
                        payload={},
                        timeout=30.0,
                        elevated=True,
                    )
                    removed_count = int(resp.get("removed") or 0)
            except Exception as exc:
                logger.warning("Failed to remove Windows QoS policies during cleanup: %s", exc)
                raise
        self.store.clear()
        return removed_count
