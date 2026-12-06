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
from speedview.platform.windows.com_runtime import ServiceUnavailableError, WindowsProviderError
from speedview.platform.windows.firewall_com_provider import (
    SPEEDVIEW_FIREWALL_GROUP,
    WindowsFirewallComProvider,
)
from speedview.services.win_ops import (
    InvalidExecutableError,
    validate_existing_executable,
)


logger = logging.getLogger(__name__)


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
    """Service layer managing desktop app discovery and SpeedView-owned Windows Defender Firewall rules via COM."""

    def __init__(
        self,
        provider: Optional[WindowsFirewallComProvider] = None,
        platform_name: Optional[str] = None,
        path_exists_fn: Optional[Callable[[str], bool]] = None,
        net_connections_fn: Optional[Callable[..., List[Any]]] = None,
        process_factory: Optional[Callable[[int], Any]] = None,
    ):
        self._platform = platform_name or (provider._platform if provider is not None else platform.system())
        self.provider = provider or WindowsFirewallComProvider(platform_name=self._platform)
        self._path_exists_fn = path_exists_fn or os.path.isfile
        self._net_connections_fn = net_connections_fn or psutil.net_connections
        self._process_factory = process_factory or psutil.Process
        self.last_profile_summary: str = ""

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
            raw_apps = self.provider.discover_installed_apps()
        except Exception as exc:
            logger.warning("Windows app discovery failed: %s", exc)
            return []

        results: List[ApplicationIdentity] = []
        for entry in raw_apps:
            if not isinstance(entry, dict):
                continue
            raw_path = entry.get("executable_path") or entry.get("raw_path")
            canon = canonicalize_executable_path(raw_path)
            if canon and not self._path_exists_fn(canon):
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
        Freshly query Windows Defender Firewall policy & rules via COM provider.
        Returns (service_available, rule_dicts, status_or_error_message).
        """
        if not self.is_windows:
            msg = "Windows Defender Firewall management requires Windows 10/11."
            self.last_profile_summary = msg
            return False, [], msg

        try:
            status = self.provider.get_firewall_status()
            self.last_profile_summary = status.summary
            if not status.service_running:
                return False, [], status.summary or "Windows Defender Firewall service (MpsSvc) is unavailable."
            rules = self.provider.list_rules()
            return True, [r for r in rules if isinstance(r, dict)], status.summary
        except WindowsProviderError as exc:
            self.last_profile_summary = str(exc)
            return False, [], str(exc)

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
        if val in ("allow", "1"):
            return "Allow"
        if val in ("block", "0"):
            return "Block"
        return str(raw_action or "")

    def _apply_rules_to_apps(
        self,
        apps: List[ApplicationIdentity],
        rules: List[dict],
        service_available: bool,
    ) -> List[ApplicationIdentity]:
        speedview_by_prefix: Dict[str, List[dict]] = {}
        external_by_key: Dict[str, List[dict]] = {}

        for rule in rules:
            if self._is_speedview_rule(rule):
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
        service_available, rules, note = self.query_firewall_rules()
        self._apply_rules_to_apps(apps, rules, service_available)
        return apps, service_available, note

    def _verify_app_state(self, canon_exe: str) -> ApplicationIdentity:
        """Perform a fresh COM OS query to confirm exact rule state for canon_exe (never optimistic)."""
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
        label = (display_name or _friendly_name_from_exe(canon)).strip()
        self.provider.upsert_app_rules(
            executable_path=canon,
            display_name=label,
            rule_prefix=prefix,
            action=action,
        )

        verified = self._verify_app_state(canon)
        expected = FirewallRuleState.ALLOWED if action == "Allow" else FirewallRuleState.BLOCKED
        if verified.firewall_state != expected:
            raise WindowsProviderError(
                f"Windows Firewall COM query did not confirm {expected.value} rule for {canon}."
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
        self.provider.remove_app_rules(prefix)

        verified = self._verify_app_state(canon)
        if verified.firewall_state in (FirewallRuleState.ALLOWED, FirewallRuleState.BLOCKED):
            raise WindowsProviderError(f"SpeedView firewall rule is still active for {canon}.")
        return verified

    def cleanup_all_rules(self) -> int:
        """Remove all SpeedView-owned firewall rules cleanly (e.g., on uninstall)."""
        if not self.is_windows:
            return 0
        return int(self.provider.cleanup_all_rules())
