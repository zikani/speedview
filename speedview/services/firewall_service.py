import logging
import ntpath
import os
import platform
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import psutil

from speedview.models.firewall_app import (
    ApplicationIdentity,
    FirewallRuleState,
    build_app_rule_prefix,
    canonical_identity_key,
    canonicalize_executable_path,
    is_windows_style_path,
    merge_application_records,
)
from speedview.services.win_ops import (
    InvalidExecutableError,
    ServiceUnavailableError,
    SpeedViewSecurityOpsError,
    run_powershell_json,
    validate_existing_executable,
)


logger = logging.getLogger(__name__)

SPEEDVIEW_FIREWALL_GROUP = "SpeedView Network Monitor"


_DISCOVER_WINDOWS_APPS_PS = r"""
$items = New-Object System.Collections.Generic.List[object]

# 1. Start Menu shortcuts (.lnk)
$startDirs = @(
    [Environment]::GetFolderPath('CommonPrograms'),
    [Environment]::GetFolderPath('Programs')
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -Unique

$shell = $null
try { $shell = New-Object -ComObject WScript.Shell } catch { $shell = $null }

if ($null -ne $shell) {
    foreach ($root in $startDirs) {
        Get-ChildItem -LiteralPath $root -Filter '*.lnk' -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
            try {
                $sc = $shell.CreateShortcut($_.FullName)
                $target = [string]$sc.TargetPath
                $display = [System.IO.Path]::GetFileNameWithoutExtension($_.Name)
                $iconLoc = [string]$sc.IconLocation
                $items.Add([pscustomobject]@{
                    display_name = $display
                    executable_path = $target
                    raw_path = $target
                    icon_path = ($iconLoc -split ',')[0].Trim('"')
                    publisher = $null
                    discovery_source = 'start_menu'
                })
            } catch {}
        }
    }
}

# 2. Installed desktop applications (Uninstall Registry)
$regPaths = @(
    'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKLM:\Software\Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*'
)
foreach ($rp in $regPaths) {
    Get-ItemProperty -Path $rp -ErrorAction SilentlyContinue | ForEach-Object {
        $name = [string]$_.DisplayName
        if ([string]::IsNullOrWhiteSpace($name)) { return }
        if ($_.SystemComponent -eq 1 -or $_.ParentKeyName) { return }

        $candidate = ''
        $icon = [string]$_.DisplayIcon
        if (-not [string]::IsNullOrWhiteSpace($icon)) {
            $iconClean = ($icon -split ',')[0].Trim().Trim('"')
            if ($iconClean -match '\.exe$') { $candidate = $iconClean }
        }
        if ([string]::IsNullOrWhiteSpace($candidate) -and -not [string]::IsNullOrWhiteSpace([string]$_.InstallLocation)) {
            $loc = [string]$_.InstallLocation
            $loc = $loc.Trim().Trim('"')
            if (Test-Path -LiteralPath $loc -PathType Container) {
                $exes = @(Get-ChildItem -LiteralPath $loc -Filter '*.exe' -File -ErrorAction SilentlyContinue |
                    Where-Object { $_.Name -notmatch '^(unins\d+|uninstall|setup|update|crashpad|elevate).*\.exe$' } |
                    Select-Object -First 3)
                if ($exes.Count -eq 1) {
                    $candidate = $exes[0].FullName
                } else {
                    $exact = $exes | Where-Object { $_.BaseName -eq $name } | Select-Object -First 1
                    if ($null -ne $exact) { $candidate = $exact.FullName }
                }
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($candidate)) {
            $items.Add([pscustomobject]@{
                display_name = $name.Trim()
                executable_path = $candidate
                raw_path = $candidate
                icon_path = $candidate
                publisher = ([string]$_.Publisher).Trim()
                discovery_source = 'registry'
            })
        }
    }
}

@{ ok = $true; apps = @($items) } | ConvertTo-Json -Depth 4 -Compress
"""


_QUERY_FIREWALL_RULES_PS = r"""
$svc = Get-Service -Name 'MpsSvc' -ErrorAction SilentlyContinue
if ($null -eq $svc -or $svc.Status -ne 'Running') {
    @{ ok = $false; unavailable = $true; error = 'Windows Defender Firewall service (MpsSvc) is not running.' } | ConvertTo-Json -Compress
    exit 0
}

$rules = @(Get-NetFirewallRule -All -ErrorAction SilentlyContinue)
$filters = @{}
Get-NetFirewallApplicationFilter -All -ErrorAction SilentlyContinue | ForEach-Object {
    if ($_.InstanceID) { $filters[$_.InstanceID] = [string]$_.Program }
}

$out = New-Object System.Collections.Generic.List[object]
foreach ($r in $rules) {
    $prog = $filters[$r.Name]
    if ([string]::IsNullOrWhiteSpace($prog) -and $r.Name -notlike 'SpeedView_App_*') {
        continue
    }
    $out.Add([pscustomobject]@{
        name = [string]$r.Name
        display_name = [string]$r.DisplayName
        group = [string]$r.Group
        display_group = [string]$r.DisplayGroup
        enabled = ($r.Enabled -eq 1 -or [string]$r.Enabled -eq 'True')
        direction = [string]$r.Direction
        action = [string]$r.Action
        profile = [string]$r.Profile
        program = [string]$prog
    })
}

@{ ok = $true; service_running = $true; rules = @($out) } | ConvertTo-Json -Depth 4 -Compress
"""


_APPLY_APP_RULE_PS = r"""
$res = @{ ok = $true }
try {
    $svc = Get-Service -Name 'MpsSvc' -ErrorAction SilentlyContinue
    if ($null -eq $svc -or $svc.Status -ne 'Running') {
        throw 'Windows Defender Firewall service (MpsSvc) is not running.'
    }
    $exe = [string]$SpeedViewPayload.executable_path
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw "Executable does not exist: $exe"
    }
    $action = [string]$SpeedViewPayload.action
    if ($action -notin @('Allow', 'Block')) {
        throw "Invalid firewall action: $action"
    }
    $group = [string]$SpeedViewPayload.group
    $prefix = [string]$SpeedViewPayload.rule_prefix
    $label = [string]$SpeedViewPayload.display_name
    if ([string]::IsNullOrWhiteSpace($label)) {
        $label = [System.IO.Path]::GetFileNameWithoutExtension($exe)
    }

    foreach ($suffixDir in @(@('IN', 'Inbound'), @('OUT', 'Outbound'))) {
        $ruleName = "${prefix}_$($suffixDir[0])"
        $dir = $suffixDir[1]
        $disp = "SpeedView ($action): $label [$dir]"
        $existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
        if ($null -ne $existing) {
            Set-NetFirewallRule -Name $ruleName -NewDisplayName $disp -Enabled True -Direction $dir -Action $action -Program $exe -Profile Any | Out-Null
        } else {
            New-NetFirewallRule -Name $ruleName -DisplayName $disp -Group $group -Enabled True -Direction $dir -Action $action -Program $exe -Profile Any -EdgeTraversalPolicy DeferToUser | Out-Null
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


_REMOVE_APP_RULE_PS = r"""
$res = @{ ok = $true }
try {
    $prefix = [string]$SpeedViewPayload.rule_prefix
    foreach ($suffix in @('IN', 'OUT')) {
        $ruleName = "${prefix}_${suffix}"
        $existing = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
        if ($null -ne $existing) {
            Remove-NetFirewallRule -Name $ruleName -ErrorAction Stop | Out-Null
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


_CLEANUP_ALL_RULES_PS = r"""
$res = @{ ok = $true; removed = 0 }
try {
    $group = [string]$SpeedViewPayload.group
    $rules = @(Get-NetFirewallRule -All -ErrorAction SilentlyContinue | Where-Object {
        $_.Group -eq $group -or $_.Name -like 'SpeedView_App_*'
    })
    foreach ($r in $rules) {
        Remove-NetFirewallRule -Name $r.Name -ErrorAction Stop | Out-Null
        $res.removed = [int]$res.removed + 1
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


def _extract_icon_or_exe(raw_val: Optional[str]) -> Optional[str]:
    if not raw_val or not isinstance(raw_val, str):
        return None
    val = raw_val.strip()
    if "," in val and not os.path.exists(val):
        val = val.rsplit(",", 1)[0].strip()
    return canonicalize_executable_path(val)


def _friendly_name_from_exe(exe_path: Optional[str], fallback: str = "") -> str:
    if exe_path:
        base = ntpath.basename(exe_path) if is_windows_style_path(exe_path) else os.path.basename(exe_path)
        stem, _ = os.path.splitext(base)
        if stem:
            return stem
    return (fallback or "Unknown Application").strip()


class FirewallService:
    """Service layer managing desktop app discovery and SpeedView-owned Windows Defender Firewall rules."""

    def __init__(
        self,
        ps_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        platform_name: Optional[str] = None,
        path_exists_fn: Optional[Callable[[str], bool]] = None,
        net_connections_fn: Optional[Callable[..., List[Any]]] = None,
        process_factory: Optional[Callable[[int], Any]] = None,
    ):
        self._ps_runner = ps_runner or run_powershell_json
        self._platform = platform_name or platform.system()
        self._path_exists_fn = path_exists_fn or os.path.isfile
        self._net_connections_fn = net_connections_fn or psutil.net_connections
        self._process_factory = process_factory or psutil.Process

    @property
    def is_windows(self) -> bool:
        return self._platform == "Windows"

    def _discover_active_network_apps(self) -> List[ApplicationIdentity]:
        """Discover currently active network processes (including portable executables)."""
        apps: List[ApplicationIdentity] = []
        try:
            conns = self._net_connections_fn(kind="inet")
        except Exception as exc:
            logger.debug("Could not enumerate network connections: %s", exc)
            conns = []

        seen_pids = set()
        for conn in conns:
            pid = getattr(conn, "pid", None)
            if not pid or pid in seen_pids:
                continue
            seen_pids.add(pid)
            try:
                proc = self._process_factory(pid)
                proc_name = proc.name()
                try:
                    proc_exe = proc.exe()
                except (psutil.AccessDenied, psutil.ZombieProcess, psutil.NoSuchProcess, OSError):
                    proc_exe = None
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                continue

            canon = canonicalize_executable_path(proc_exe)
            display = (proc_name or _friendly_name_from_exe(canon)).strip()
            if display.lower().endswith(".exe"):
                display = display[:-4]
            apps.append(
                ApplicationIdentity(
                    display_name=display or f"PID {pid}",
                    executable_path=canon,
                    raw_path=proc_exe or f"pid:{pid}",
                    icon_path=canon,
                    discovery_source="active_network",
                    pids=[pid],
                )
            )
        return apps

    def _discover_windows_installed_apps(self) -> List[ApplicationIdentity]:
        if not self.is_windows:
            return []
        try:
            resp = self._ps_runner(_DISCOVER_WINDOWS_APPS_PS, payload={}, timeout=20.0, elevated=False)
        except Exception as exc:
            logger.warning("Windows app discovery failed: %s", exc)
            return []

        raw_apps = resp.get("apps") or []
        results: List[ApplicationIdentity] = []
        for entry in raw_apps:
            if not isinstance(entry, dict):
                continue
            raw_path = entry.get("executable_path") or entry.get("raw_path")
            canon = canonicalize_executable_path(raw_path)
            if canon and not self._path_exists_fn(canon):
                # File disappeared from disk; still flag as unresolved if it was referenced
                canon = None
            display = str(entry.get("display_name") or _friendly_name_from_exe(canon)).strip()
            if not display:
                continue
            icon = _extract_icon_or_exe(entry.get("icon_path")) or canon
            results.append(
                ApplicationIdentity(
                    display_name=display,
                    executable_path=canon,
                    raw_path=str(raw_path) if raw_path else None,
                    icon_path=icon,
                    publisher=entry.get("publisher") or None,
                    discovery_source=str(entry.get("discovery_source") or "registry"),
                )
            )
        return results

    def discover_installed_apps(self) -> List[ApplicationIdentity]:
        """Discover installed desktop applications + active network processes, deduplicated by canonical path."""
        records: List[ApplicationIdentity] = []
        records.extend(self._discover_windows_installed_apps())
        records.extend(self._discover_active_network_apps())
        return merge_application_records(records)

    def query_firewall_rules(self) -> Tuple[bool, List[dict], Optional[str]]:
        """
        Freshly query Windows Defender Firewall rules.
        Returns (service_available, rule_dicts, error_message).
        """
        if not self.is_windows:
            return False, [], "Windows Defender Firewall management requires Windows 10/11."

        try:
            resp = self._ps_runner(_QUERY_FIREWALL_RULES_PS, payload={}, timeout=15.0, elevated=False)
        except ServiceUnavailableError as exc:
            return False, [], str(exc)
        except SpeedViewSecurityOpsError as exc:
            return False, [], str(exc)

        if resp.get("unavailable") or resp.get("ok") is False:
            return False, [], str(resp.get("error") or "Windows Defender Firewall service is unavailable.")

        rules = resp.get("rules") or []
        return True, [r for r in rules if isinstance(r, dict)], None

    @staticmethod
    def _is_speedview_rule(rule: dict) -> bool:
        name = str(rule.get("name") or "")
        group = str(rule.get("group") or "")
        display_group = str(rule.get("display_group") or "")
        return (
            group == SPEEDVIEW_FIREWALL_GROUP
            or display_group == SPEEDVIEW_FIREWALL_GROUP
            or name.startswith("SpeedView_App_")
        )

    @staticmethod
    def _normalize_action(raw_action: Any) -> str:
        val = str(raw_action or "").strip().lower()
        if val in ("allow", "2"):
            return "Allow"
        if val in ("block", "4"):
            return "Block"
        return str(raw_action or "")

    @staticmethod
    def _normalize_direction(raw_dir: Any) -> str:
        val = str(raw_dir or "").strip().lower()
        if val in ("inbound", "in", "1"):
            return "Inbound"
        if val in ("outbound", "out", "2"):
            return "Outbound"
        return str(raw_dir or "")

    def _apply_rules_to_apps(
        self,
        apps: List[ApplicationIdentity],
        rules: List[dict],
        service_available: bool,
    ) -> List[ApplicationIdentity]:
        speedview_by_prefix: Dict[str, List[dict]] = {}
        external_by_key: Dict[str, List[dict]] = {}

        for rule in rules:
            is_sv = self._is_speedview_rule(rule)
            if is_sv:
                name = str(rule.get("name") or "")
                prefix = re.sub(r"_(IN|OUT)$", "", name)
                speedview_by_prefix.setdefault(prefix, []).append(rule)
            else:
                prog_canon = canonicalize_executable_path(rule.get("program"))
                if prog_canon:
                    key = canonical_identity_key(prog_canon)
                    external_by_key.setdefault(key, []).append(rule)

        for app in apps:
            if not app.is_resolvable or not app.executable_path:
                app.firewall_state = FirewallRuleState.AMBIGUOUS
                continue

            if not service_available:
                app.firewall_state = FirewallRuleState.UNAVAILABLE
                continue

            key = app.identity_key
            prefix = build_app_rule_prefix(app.executable_path)

            # Match SpeedView rules primarily by canonical prefix, fallback by canonical program path
            sv_rules = list(speedview_by_prefix.get(prefix, []))
            if not sv_rules:
                for cand_rules in speedview_by_prefix.values():
                    for r in cand_rules:
                        prog_canon = canonicalize_executable_path(r.get("program"))
                        if prog_canon and canonical_identity_key(prog_canon) == key:
                            sv_rules.append(r)

            enabled_sv = [r for r in sv_rules if bool(r.get("enabled", True))]
            app.firewall_rule_names = [str(r.get("name")) for r in enabled_sv if r.get("name")]

            actions = {self._normalize_action(r.get("action")) for r in enabled_sv}
            if "Block" in actions:
                app.firewall_state = FirewallRuleState.BLOCKED
            elif "Allow" in actions:
                app.firewall_state = FirewallRuleState.ALLOWED
            else:
                app.firewall_state = FirewallRuleState.UNMANAGED

            ext_rules = [r for r in external_by_key.get(key, []) if bool(r.get("enabled", True))]
            app.has_external_rules = bool(ext_rules)
            if ext_rules:
                ext_actions = sorted({self._normalize_action(r.get("action")) or "Rule" for r in ext_rules})
                ext_names = [str(r.get("display_name") or r.get("name") or "External rule") for r in ext_rules[:2]]
                app.external_rule_summary = (
                    f"Existing Windows/3rd-party {', '.join(ext_actions)} rule(s): {', '.join(ext_names)}"
                )
            else:
                app.external_rule_summary = ""

        return apps

    def refresh_apps(self) -> Tuple[List[ApplicationIdentity], bool, Optional[str]]:
        """Discover apps and annotate them with fresh OS firewall state. Returns (apps, fw_available, note)."""
        apps = self.discover_installed_apps()
        service_available, rules, err_msg = self.query_firewall_rules()
        self._apply_rules_to_apps(apps, rules, service_available)
        return apps, service_available, err_msg

    def _verify_app_state(self, canon_exe: str) -> ApplicationIdentity:
        """Perform a fresh OS query to confirm exact rule state for canon_exe (never optimistic)."""
        service_available, rules, err_msg = self.query_firewall_rules()
        if not service_available:
            raise ServiceUnavailableError(err_msg or "Windows Defender Firewall service is unavailable.")
        app = ApplicationIdentity(
            display_name=_friendly_name_from_exe(canon_exe),
            executable_path=canon_exe,
            discovery_source="verified",
        )
        self._apply_rules_to_apps([app], rules, service_available=True)
        return app

    def _apply_app_rule(self, executable_path: str, display_name: str, action: str) -> ApplicationIdentity:
        if action not in ("Allow", "Block"):
            raise ValueError(f"Unsupported firewall rule action: {action!r}")

        canon = validate_existing_executable(executable_path, path_exists_fn=self._path_exists_fn)
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall rules can only be changed on Windows.")

        prefix = build_app_rule_prefix(canon)
        payload = {
            "executable_path": canon,
            "display_name": (display_name or _friendly_name_from_exe(canon)).strip(),
            "action": action,
            "group": SPEEDVIEW_FIREWALL_GROUP,
            "rule_prefix": prefix,
        }
        self._ps_runner(_APPLY_APP_RULE_PS, payload=payload, timeout=30.0, elevated=True)

        verified = self._verify_app_state(canon)
        expected = FirewallRuleState.ALLOWED if action == "Allow" else FirewallRuleState.BLOCKED
        if verified.firewall_state != expected:
            raise SpeedViewSecurityOpsError(
                f"Windows Firewall did not confirm {expected.value} rule for {canon}."
            )
        return verified

    def allow_app(self, executable_path: str, display_name: str = "") -> ApplicationIdentity:
        """Create or update SpeedView-owned inbound/outbound Allow rules for a validated executable."""
        return self._apply_app_rule(executable_path, display_name, action="Allow")

    def block_app(self, executable_path: str, display_name: str = "") -> ApplicationIdentity:
        """Create or update SpeedView-owned inbound/outbound Block rules (never disables Windows Firewall)."""
        return self._apply_app_rule(executable_path, display_name, action="Block")

    def remove_app_rule(self, executable_path: str) -> ApplicationIdentity:
        """Remove ONLY SpeedView-owned rules for this executable, restoring default/Windows behavior."""
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise InvalidExecutableError("A canonical executable path is required to remove SpeedView rules.")
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall rules can only be removed on Windows.")

        prefix = build_app_rule_prefix(canon)
        self._ps_runner(
            _REMOVE_APP_RULE_PS,
            payload={"rule_prefix": prefix, "group": SPEEDVIEW_FIREWALL_GROUP},
            timeout=30.0,
            elevated=True,
        )
        verified = self._verify_app_state(canon)
        if verified.firewall_state in (FirewallRuleState.ALLOWED, FirewallRuleState.BLOCKED):
            raise SpeedViewSecurityOpsError(f"SpeedView firewall rule is still active for {canon}.")
        return verified

    def cleanup_all_rules(self) -> int:
        """Remove all SpeedView-owned firewall rules cleanly (e.g., on uninstall)."""
        if not self.is_windows:
            return 0
        resp = self._ps_runner(
            _CLEANUP_ALL_RULES_PS,
            payload={"group": SPEEDVIEW_FIREWALL_GROUP},
            timeout=30.0,
            elevated=True,
        )
        return int(resp.get("removed") or 0)
