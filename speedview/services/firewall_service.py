import json
import logging
import ntpath
import os
import platform
import re
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import psutil

from speedview.config.config import FIREWALL_OVERRIDES_FILE
from speedview.models.firewall_app import (
    ApplicationIdentity,
    FirewallRuleState,
    build_app_rule_prefix,
    canonical_identity_key,
    canonicalize_executable_path,
    is_windows_style_path,
    merge_application_records,
)
from speedview.platform.windows.com_runtime import ServiceUnavailableError, WindowsProviderError, is_admin
from speedview.platform.windows.firewall_com_provider import (
    SPEEDVIEW_FIREWALL_GROUP,
    FirewallStatusSnapshot,
    WindowsFirewallComProvider,
)
from speedview.platform.windows.network_kill import terminate_executable_connections
from speedview.platform.windows.wfp_provider import WindowsWfpProvider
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


class FirewallOverrideStore:
    """Atomic JSON store tracking external rule names temporarily disabled by aggressive mode."""

    def __init__(self, store_file: Optional[str] = None):
        self.store_file = store_file or FIREWALL_OVERRIDES_FILE

    def load(self) -> Dict[str, dict]:
        if not self.store_file or not os.path.isfile(self.store_file):
            return {}
        try:
            with open(self.store_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save(self, data: Dict[str, dict]) -> None:
        if not self.store_file:
            return
        parent = os.path.dirname(os.path.abspath(self.store_file))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".fw_overrides_", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            for attempt in range(4):
                try:
                    os.replace(tmp_path, self.store_file)
                    tmp_path = None
                    break
                except PermissionError:
                    if attempt < 3:
                        time.sleep(0.015 * (attempt + 1))
                        continue
                    raise
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def record_overridden(self, executable_path: str, rule_names: List[str]) -> None:
        if not rule_names:
            return
        key = canonical_identity_key(executable_path)
        data = self.load()
        entry = data.get(key) or {"executable_path": executable_path, "rule_names": []}
        existing = list(entry.get("rule_names") or [])
        for name in rule_names:
            if name and name not in existing:
                existing.append(name)
        entry["executable_path"] = executable_path
        entry["rule_names"] = existing
        data[key] = entry
        self.save(data)

    def pop_overridden(self, executable_path: str) -> List[str]:
        key = canonical_identity_key(executable_path)
        data = self.load()
        entry = data.pop(key, None)
        if entry is None:
            return []
        self.save(data)
        return [str(n) for n in (entry.get("rule_names") or []) if n]

    def pop_all(self) -> List[dict]:
        data = self.load()
        if not data:
            return []
        entries = list(data.values())
        self.save({})
        return entries


class FirewallService:
    """Service layer managing desktop app discovery, Windows Firewall profiles, and SpeedView-owned COM/WFP rules."""

    def __init__(
        self,
        provider: Optional[WindowsFirewallComProvider] = None,
        platform_name: Optional[str] = None,
        path_exists_fn: Optional[Callable[[str], bool]] = None,
        net_connections_fn: Optional[Callable[..., List[Any]]] = None,
        process_factory: Optional[Callable[[int], Any]] = None,
        wfp_provider: Optional[WindowsWfpProvider] = None,
        override_store: Optional[FirewallOverrideStore] = None,
        conn_killer_fn: Optional[Callable[[str], int]] = None,
    ):
        self._platform = platform_name or (provider._platform if provider is not None else platform.system())
        self.provider = provider or WindowsFirewallComProvider(platform_name=self._platform)
        self._path_exists_fn = path_exists_fn or os.path.isfile
        self._net_connections_fn = net_connections_fn or psutil.net_connections
        self._process_factory = process_factory or psutil.Process
        self.wfp_provider = wfp_provider or WindowsWfpProvider(
            platform_name=self._platform,
            is_admin_fn=getattr(self.provider, "_is_admin_fn", is_admin),
        )
        self.override_store = override_store or FirewallOverrideStore()
        self._conn_killer_fn = conn_killer_fn
        self.last_profile_summary: str = ""
        self.last_status_snapshot: Optional[FirewallStatusSnapshot] = None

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

    def get_firewall_status(self) -> FirewallStatusSnapshot:
        """Query Windows Defender Firewall service & Domain/Private/Public profile states."""
        snap = self.provider.get_firewall_status()
        self.last_status_snapshot = snap
        self.last_profile_summary = snap.summary
        return snap

    def set_firewall_profile_enabled(self, profile: str, enabled: bool) -> FirewallStatusSnapshot:
        """Enable or disable Windows Defender Firewall profile(s): Domain, Private, Public, or All."""
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall profiles can only be modified on Windows.")
        snap = self.provider.set_profile_enabled(profile, enabled)
        self.last_status_snapshot = snap
        self.last_profile_summary = snap.summary
        return snap

    def start_firewall_service(self) -> FirewallStatusSnapshot:
        """Attempt to start Windows Defender Firewall (BFE / MpsSvc) when stopped."""
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall service can only be started on Windows.")
        snap = self.provider.start_firewall_service()
        self.last_status_snapshot = snap
        self.last_profile_summary = snap.summary
        return snap

    def terminate_app_connections(self, executable_path: str) -> int:
        """Immediately close active IPv4 TCP connections owned by processes running `executable_path`."""
        canon = validate_existing_executable(executable_path, path_exists_fn=self._path_exists_fn)
        if not self.is_windows:
            return 0
        if self._conn_killer_fn is not None:
            return int(self._conn_killer_fn(canon))
        if not getattr(self.provider, "_is_admin_fn", is_admin)():
            resp = self.provider._elevated_runner("terminate_app_connections", {"executable_path": canon})
            return int(resp.get("terminated") or 0)
        return terminate_executable_connections(
            canon,
            platform_name=self._platform,
            net_connections_fn=self._net_connections_fn,
            process_factory=self._process_factory,
        )

    def query_firewall_rules(self) -> Tuple[bool, List[dict], Optional[str]]:
        """
        Freshly query Windows Defender Firewall policy & rules via COM provider.
        Returns (service_available, rule_dicts, status_or_error_message).
        """
        if not self.is_windows:
            msg = "Windows Defender Firewall management requires Windows 10/11."
            self.last_profile_summary = msg
            self.last_status_snapshot = FirewallStatusSnapshot(service_running=False, summary=msg)
            return False, [], msg

        try:
            status = self.provider.get_firewall_status()
            self.last_status_snapshot = status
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

    def _apply_app_rule(
        self,
        executable_path: str,
        display_name: str,
        action: str,
        aggressive: bool = False,
        kill_connections: Optional[bool] = None,
        override_conflicts: Optional[bool] = None,
        use_wfp: Optional[bool] = None,
    ) -> ApplicationIdentity:
        if action not in ("Allow", "Block"):
            raise ValueError(f"Unsupported firewall rule action: {action!r}")

        canon = validate_existing_executable(executable_path, path_exists_fn=self._path_exists_fn)
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall rules can only be changed on Windows.")

        prefix = build_app_rule_prefix(canon)
        label = (display_name or _friendly_name_from_exe(canon)).strip()

        do_kill = bool(aggressive if kill_connections is None else kill_connections)
        do_override = bool(aggressive if override_conflicts is None else override_conflicts)
        do_wfp = bool(aggressive if use_wfp is None else use_wfp)

        overridden_names: List[str] = []
        wfp_count = 0
        killed_count = 0
        substep_errors: List[str] = []

        if not (do_kill or do_override or do_wfp):
            self.provider.upsert_app_rules(
                executable_path=canon,
                display_name=label,
                rule_prefix=prefix,
                action=action,
            )
        else:
            res = self.provider.apply_app_policy_extended(
                executable_path=canon,
                display_name=label,
                rule_prefix=prefix,
                action=action,
                override_conflicts=do_override,
                kill_connections=do_kill,
                use_wfp=do_wfp,
                wfp_provider=self.wfp_provider,
                conn_killer_fn=self._conn_killer_fn,
            )
            overridden_names = list(res.get("overridden_rules") or [])
            wfp_count = int(res.get("wfp_filters") or 0)
            killed_count = int(res.get("terminated_connections") or 0)
            if res.get("wfp_error"):
                substep_errors.append(f"Kernel filter warning: {res['wfp_error']}")
            if res.get("kill_error"):
                substep_errors.append(f"Disconnect warning: {res['kill_error']}")
            if overridden_names:
                self.override_store.record_overridden(canon, overridden_names)

        # Ensure WFP block filters are cleared when explicitly allowing an app
        if action == "Allow" and not do_wfp:
            try:
                self.wfp_provider.unblock_app(canon)
            except Exception:
                pass

        verified = self._verify_app_state(canon)
        expected = FirewallRuleState.ALLOWED if action == "Allow" else FirewallRuleState.BLOCKED
        if verified.firewall_state != expected:
            raise WindowsProviderError(
                f"Windows Firewall COM query did not confirm {expected.value} rule for {canon}."
            )
        verified.terminated_connections = killed_count
        verified.wfp_blocked = wfp_count > 0 or (
            action == "Block" and do_wfp and bool(getattr(self.wfp_provider, "is_app_blocked", lambda _p: False)(canon))
        )
        verified.external_rules_overridden = len(overridden_names)
        verified.last_error = "; ".join(substep_errors) if substep_errors else None
        return verified

    def allow_app(
        self,
        executable_path: str,
        display_name: str = "",
        aggressive: bool = False,
        override_conflicts: Optional[bool] = None,
    ) -> ApplicationIdentity:
        """Create or update SpeedView-owned inbound/outbound Allow rules (with optional aggressive conflict override)."""
        return self._apply_app_rule(
            executable_path,
            display_name,
            action="Allow",
            aggressive=aggressive,
            kill_connections=False,
            override_conflicts=override_conflicts,
            use_wfp=aggressive,
        )

    def block_app(
        self,
        executable_path: str,
        display_name: str = "",
        aggressive: bool = False,
        kill_connections: Optional[bool] = None,
        override_conflicts: Optional[bool] = None,
        use_wfp: Optional[bool] = None,
    ) -> ApplicationIdentity:
        """Create or update SpeedView-owned inbound/outbound Block rules (+ optional socket kill, WFP block, conflict override)."""
        return self._apply_app_rule(
            executable_path,
            display_name,
            action="Block",
            aggressive=aggressive,
            kill_connections=kill_connections,
            override_conflicts=override_conflicts,
            use_wfp=use_wfp,
        )

    def remove_app_rule(self, executable_path: str) -> ApplicationIdentity:
        """Remove SpeedView COM/WFP rules for `executable_path` and restore any SpeedView-disabled external rules."""
        canon = canonicalize_executable_path(executable_path)
        if not canon:
            raise InvalidExecutableError("A canonical executable path is required to remove SpeedView rules.")
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall rules can only be removed on Windows.")

        prefix = build_app_rule_prefix(canon)
        restore_names = self.override_store.pop_overridden(canon)

        if not getattr(self.provider, "_is_admin_fn", is_admin)() and restore_names:
            self.provider._elevated_runner(
                "firewall_remove",
                {
                    "rule_prefix": prefix,
                    "executable_path": canon,
                    "restore_rules": restore_names,
                },
            )
            self.provider._verify_rules_readback(
                rule_prefix=prefix,
                expected_exe=None,
                expected_action=None,
                expect_present=False,
            )
        else:
            self.provider.remove_app_rules(prefix)
            try:
                self.wfp_provider.unblock_app(canon)
            except Exception:
                pass
            if restore_names:
                try:
                    self.provider.set_external_rules_enabled(
                        executable_path=canon,
                        enabled=True,
                        rule_names=restore_names,
                    )
                except Exception as exc:
                    logger.warning("Failed to restore external rules for %s: %s", canon, exc)

        verified = self._verify_app_state(canon)
        if verified.firewall_state in (FirewallRuleState.ALLOWED, FirewallRuleState.BLOCKED):
            raise WindowsProviderError(f"SpeedView firewall rule is still active for {canon}.")
        return verified

    def cleanup_all_rules(self) -> int:
        """Remove all SpeedView-owned firewall rules and restore any overridden external rules cleanly."""
        if not self.is_windows:
            return 0
        restore_entries = self.override_store.pop_all()
        if not getattr(self.provider, "_is_admin_fn", is_admin)() and restore_entries:
            resp = self.provider._elevated_runner(
                "firewall_cleanup",
                {"restore_entries": restore_entries},
            )
            return int(resp.get("removed") or 0)

        removed = int(self.provider.cleanup_all_rules())
        exes_to_clear = [str(e.get("executable_path") or "") for e in restore_entries if e.get("executable_path")]
        if exes_to_clear:
            clear_fn = getattr(self.wfp_provider, "clear_app_filters", None)
            if callable(clear_fn):
                try:
                    clear_fn(exes_to_clear)
                except Exception:
                    pass
            else:
                for exe in exes_to_clear:
                    try:
                        self.wfp_provider.unblock_app(exe)
                    except Exception:
                        pass
        for entry in restore_entries:
            exe = str(entry.get("executable_path") or "")
            rule_names = [str(n) for n in (entry.get("rule_names") or []) if n]
            if exe and rule_names:
                try:
                    self.provider.set_external_rules_enabled(
                        executable_path=exe,
                        enabled=True,
                        rule_names=rule_names,
                    )
                except Exception:
                    pass
        return removed
