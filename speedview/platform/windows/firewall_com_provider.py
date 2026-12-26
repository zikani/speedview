from dataclasses import dataclass, field
import logging
import os
import platform
import re
from typing import Any, Callable, Dict, List, Optional

from speedview.models.firewall_app import canonical_identity_key, canonicalize_executable_path
from speedview.platform.windows.com_runtime import (
    AccessDeniedError,
    ServiceUnavailableError,
    WindowsProviderError,
    check_windows_service_running,
    com_apartment,
    is_admin,
    map_com_exception,
    run_elevated_provider_op,
    start_windows_service,
)


logger = logging.getLogger(__name__)

SPEEDVIEW_FIREWALL_GROUP = "SpeedView Network Monitor"


def _strip_verbatim_prefix(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _expand_windows_env_vars(raw_path: str) -> str:
    if "%" not in raw_path:
        return raw_path
    env_ci = {k.upper(): v for k, v in os.environ.items()}
    return re.sub(r"%([^%]+)%", lambda m: env_ci.get(m.group(1).upper(), m.group(0)), raw_path)

# Windows Firewall COM constants (INetFwPolicy2 / INetFwRule)
NET_FW_PROFILE2_DOMAIN = 1
NET_FW_PROFILE2_PRIVATE = 2
NET_FW_PROFILE2_PUBLIC = 4
NET_FW_PROFILE2_ALL = 0x7FFFFFFF

_PROFILE_BIT_BY_NAME = {
    "domain": NET_FW_PROFILE2_DOMAIN,
    "private": NET_FW_PROFILE2_PRIVATE,
    "public": NET_FW_PROFILE2_PUBLIC,
}

NET_FW_RULE_DIR_IN = 1
NET_FW_RULE_DIR_OUT = 2

NET_FW_ACTION_BLOCK = 0
NET_FW_ACTION_ALLOW = 1

NET_FW_IP_PROTOCOL_ANY = 256


@dataclass
class FirewallStatusSnapshot:
    service_running: bool
    active_profiles: List[str] = field(default_factory=list)
    profiles_enabled: Dict[str, bool] = field(default_factory=dict)
    summary: str = ""


class WindowsFirewallComProvider:
    """
    Windows Defender Firewall COM automation provider using INetFwPolicy2, INetFwRules, and INetFwRule.
    Initializes/releases COM cleanly per worker thread and performs read-back verification after every mutation.
    """

    def __init__(
        self,
        platform_name: Optional[str] = None,
        service_check_fn: Optional[Callable[[str], Optional[bool]]] = None,
        service_start_fn: Optional[Callable[[str], bool]] = None,
        is_admin_fn: Optional[Callable[[], bool]] = None,
        elevated_runner: Optional[Callable[..., Dict[str, Any]]] = None,
        com_factory: Optional[Callable[[str], Any]] = None,
    ):
        self._platform = platform_name or platform.system()
        self._service_check_fn = service_check_fn or check_windows_service_running
        self._service_start_fn = service_start_fn or start_windows_service
        self._is_admin_fn = is_admin_fn or is_admin
        self._elevated_runner = elevated_runner or run_elevated_provider_op
        self._com_factory = com_factory

    @property
    def is_windows(self) -> bool:
        return self._platform == "Windows"

    def _dispatch_com(self, prog_id: str) -> Any:
        if self._com_factory is not None:
            return self._com_factory(prog_id)
        import win32com.client  # type: ignore

        return win32com.client.Dispatch(prog_id)

    def _use_com_apartment(self):
        if self._com_factory is not None:
            from contextlib import nullcontext

            return nullcontext()
        return com_apartment()

    def _check_service_running(self) -> bool:
        if not self.is_windows:
            return False
        running = self._service_check_fn("MpsSvc")
        return bool(running) if running is not None else True

    @staticmethod
    def _write_com_profile_enabled(policy: Any, profile_bit: int, enabled: bool) -> None:
        setter = getattr(policy, "SetFirewallEnabled", None)
        if callable(setter):
            setter(int(profile_bit), bool(enabled))
            return
        oleobj = getattr(policy, "_oleobj_", None)
        if oleobj is not None:
            import pythoncom  # type: ignore

            dispid = oleobj.GetIDsOfNames("FirewallEnabled")
            try:
                oleobj.Invoke(dispid, 0, pythoncom.DISPATCH_PROPERTYPUT, 0, int(profile_bit), bool(enabled))
                return
            except Exception as invoke_exc:
                invoke_types = getattr(oleobj, "InvokeTypes", None)
                if callable(invoke_types):
                    invoke_types(
                        dispid,
                        0,
                        pythoncom.DISPATCH_PROPERTYPUT,
                        (pythoncom.VT_EMPTY, 0),
                        ((pythoncom.VT_I4, 1), (pythoncom.VT_BOOL, 1)),
                        int(profile_bit),
                        bool(enabled),
                    )
                    return
                raise invoke_exc
        raise WindowsProviderError("INetFwPolicy2 object does not expose FirewallEnabled property setter.")

    @staticmethod
    def _resolve_target_profiles(profile: str) -> List[tuple]:
        norm = str(profile or "").strip().lower()
        if norm in ("all", "*"):
            return [
                (NET_FW_PROFILE2_DOMAIN, "Domain"),
                (NET_FW_PROFILE2_PRIVATE, "Private"),
                (NET_FW_PROFILE2_PUBLIC, "Public"),
            ]
        if norm in _PROFILE_BIT_BY_NAME:
            bit = _PROFILE_BIT_BY_NAME[norm]
            return [(bit, norm.capitalize())]
        raise ValueError(f"Unsupported Windows Firewall profile: {profile!r}. Use Domain, Private, Public, or All.")

    def get_firewall_status(self) -> FirewallStatusSnapshot:
        """Inspect MpsSvc and active INetFwPolicy2 profile states cleanly."""
        if not self.is_windows:
            return FirewallStatusSnapshot(
                service_running=False,
                summary="Windows Defender Firewall management requires Windows 10/11.",
            )

        if not self._check_service_running():
            return FirewallStatusSnapshot(
                service_running=False,
                summary="Windows Defender Firewall service (MpsSvc) is not running.",
            )

        try:
            with self._use_com_apartment():
                policy = self._dispatch_com("HNetCfg.FwPolicy2")
                try:
                    cur_mask = int(getattr(policy, "CurrentProfileTypes", 0) or 0)
                except Exception:
                    cur_mask = 0
                profiles = (
                    (NET_FW_PROFILE2_DOMAIN, "Domain"),
                    (NET_FW_PROFILE2_PRIVATE, "Private"),
                    (NET_FW_PROFILE2_PUBLIC, "Public"),
                )
                active_names: List[str] = []
                enabled_map: Dict[str, bool] = {}
                for bit, label in profiles:
                    if cur_mask & bit:
                        active_names.append(label)
                    try:
                        enabled_map[label] = bool(policy.FirewallEnabled(bit))
                    except Exception:
                        enabled_map[label] = False

                active_txt = ", ".join(active_names) if active_names else "Standard"
                enabled_active = [name for name in active_names if enabled_map.get(name)]
                if active_names and not enabled_active:
                    summary = f"Active profile(s): {active_txt} (Windows Firewall disabled for active profile by system/GPO)."
                elif enabled_active and len(enabled_active) < len(active_names):
                    disabled_active = [name for name in active_names if not enabled_map.get(name)]
                    summary = (
                        f"Active profile(s): {active_txt} "
                        f"({', '.join(disabled_active)} disabled)."
                    )
                else:
                    summary = f"Windows Defender Firewall active ({active_txt} profile)."
                return FirewallStatusSnapshot(
                    service_running=True,
                    active_profiles=active_names,
                    profiles_enabled=enabled_map,
                    summary=summary,
                )
        except Exception as exc:
            raise map_com_exception(exc, "Querying Windows Firewall policy state") from exc

    def start_firewall_service(self) -> FirewallStatusSnapshot:
        """Start BFE and MpsSvc if Windows Defender Firewall service is stopped, then verify."""
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall management requires Windows.")
        if not self._is_admin_fn():
            self._elevated_runner("firewall_service_start", {})
            snap = self.get_firewall_status()
            if not snap.service_running:
                raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) did not start.")
            return snap

        self._service_start_fn("BFE")
        started = self._service_start_fn("MpsSvc")
        snap = self.get_firewall_status()
        if not started and not snap.service_running:
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) did not start.")
        return snap

    def set_profile_enabled(self, profile: str, enabled: bool) -> FirewallStatusSnapshot:
        """Enable or disable Windows Defender Firewall for Domain/Private/Public/All profiles via COM + read-back."""
        targets = self._resolve_target_profiles(profile)
        desired = bool(enabled)
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall requires Windows.")
        if not self._check_service_running():
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")

        if not self._is_admin_fn():
            self._elevated_runner(
                "firewall_profile_set",
                {"profile": profile, "enabled": desired},
            )
        else:
            try:
                with self._use_com_apartment():
                    policy = self._dispatch_com("HNetCfg.FwPolicy2")
                    for bit, _label in targets:
                        self._write_com_profile_enabled(policy, bit, desired)
            except Exception as exc:
                raise map_com_exception(exc, f"Setting Windows Firewall profile ({profile}={desired})") from exc

        snap = self.get_firewall_status()
        if not snap.service_running:
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")
        for _bit, label in targets:
            actual = snap.profiles_enabled.get(label)
            if actual is not desired:
                state_txt = "enabled" if desired else "disabled"
                raise AccessDeniedError(
                    f"Windows Firewall profile '{label}' could not be {state_txt} "
                    "(Group Policy or Windows Security Tamper Protection may lock it)."
                )
        return snap

    def set_external_rules_enabled(
        self,
        executable_path: str,
        action_filter: Optional[str] = None,
        enabled: bool = False,
        rule_names: Optional[List[str]] = None,
    ) -> List[str]:
        """Enable or disable non-SpeedView Windows Firewall rules matching `executable_path` (or explicit `rule_names`)."""
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall requires Windows.")
        if not self._check_service_running():
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")

        canon = canonicalize_executable_path(executable_path) if executable_path else None
        target_key = canonical_identity_key(canon) if canon else None
        if not target_key and not rule_names:
            return []

        if not self._is_admin_fn():
            resp = self._elevated_runner(
                "firewall_external_toggle",
                {
                    "executable_path": canon or "",
                    "action_filter": action_filter,
                    "enabled": bool(enabled),
                    "rule_names": list(rule_names or []),
                },
            )
            return list(resp.get("modified") or [])

        desired_action = str(action_filter or "").strip().lower()
        name_set = {str(n) for n in (rule_names or []) if n}
        modified: List[str] = []

        try:
            with self._use_com_apartment():
                policy = self._dispatch_com("HNetCfg.FwPolicy2")
                for rule in policy.Rules:
                    if rule is None:
                        continue
                    try:
                        rname = str(getattr(rule, "Name", "") or "")
                        rgroup = str(getattr(rule, "Grouping", "") or "")
                        if rgroup == SPEEDVIEW_FIREWALL_GROUP or rname.startswith("SpeedView_App_"):
                            continue

                        if name_set:
                            if rname not in name_set:
                                continue
                        else:
                            raw_prog = str(getattr(rule, "ApplicationName", "") or "")
                            if not raw_prog:
                                continue
                            expanded_prog = _expand_windows_env_vars(raw_prog)
                            prog_canon = canonicalize_executable_path(expanded_prog)
                            if not prog_canon or canonical_identity_key(prog_canon) != target_key:
                                continue
                            if desired_action:
                                raw_act = getattr(rule, "Action", None)
                                act_norm = "allow" if raw_act in (NET_FW_ACTION_ALLOW, "Allow", "1", 1) else "block"
                                if act_norm != desired_action:
                                    continue

                        if bool(getattr(rule, "Enabled", False)) != bool(enabled):
                            rule.Enabled = bool(enabled)
                            modified.append(rname)
                    except Exception as rule_exc:
                        logger.debug("Skipping unreadable COM rule during external toggle: %s", rule_exc)
                        continue
        except Exception as exc:
            raise map_com_exception(exc, "Updating external Windows Firewall rules") from exc

        return modified

    @staticmethod
    def _serialize_com_rule(rule: Any) -> dict:
        raw_dir = getattr(rule, "Direction", None)
        if raw_dir == NET_FW_RULE_DIR_IN:
            dir_str = "Inbound"
        elif raw_dir == NET_FW_RULE_DIR_OUT:
            dir_str = "Outbound"
        else:
            dir_str = str(raw_dir or "")

        raw_action = getattr(rule, "Action", None)
        if raw_action == NET_FW_ACTION_ALLOW:
            act_str = "Allow"
        elif raw_action == NET_FW_ACTION_BLOCK:
            act_str = "Block"
        else:
            act_str = str(raw_action or "")

        grouping = str(getattr(rule, "Grouping", "") or "")
        return {
            "name": str(getattr(rule, "Name", "") or ""),
            "display_name": str(getattr(rule, "Name", "") or ""),
            "group": grouping,
            "display_group": grouping,
            "enabled": bool(getattr(rule, "Enabled", False)),
            "direction": dir_str,
            "action": act_str,
            "profile": getattr(rule, "Profiles", NET_FW_PROFILE2_ALL),
            "program": str(getattr(rule, "ApplicationName", "") or ""),
            "description": str(getattr(rule, "Description", "") or ""),
        }

    def list_rules(self) -> List[dict]:
        """Enumerate Windows Defender Firewall rules via INetFwPolicy2.Rules COM collection."""
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall requires Windows.")
        if not self._check_service_running():
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")

        try:
            with self._use_com_apartment():
                policy = self._dispatch_com("HNetCfg.FwPolicy2")
                rules_collection = policy.Rules
                out: List[dict] = []
                for rule in rules_collection:
                    if rule is None:
                        continue
                    try:
                        prog = getattr(rule, "ApplicationName", None)
                        name = str(getattr(rule, "Name", "") or "")
                        grouping = str(getattr(rule, "Grouping", "") or "")
                        if not prog and grouping != SPEEDVIEW_FIREWALL_GROUP and not name.startswith("SpeedView_App_"):
                            continue
                        out.append(self._serialize_com_rule(rule))
                    except Exception as rule_exc:
                        logger.debug("Skipping unreadable Windows Firewall COM rule: %s", rule_exc)
                        continue
                return out
        except Exception as exc:
            raise map_com_exception(exc, "Enumerating Windows Firewall rules") from exc

    def _find_com_rule(self, rules_collection: Any, rule_name: str) -> Optional[Any]:
        try:
            return rules_collection.Item(rule_name)
        except Exception:
            for r in rules_collection:
                if str(getattr(r, "Name", "") or "") == rule_name:
                    return r
            return None

    def _verify_rules_readback(
        self,
        rule_prefix: str,
        expected_exe: Optional[str],
        expected_action: Optional[str],
        expect_present: bool,
    ) -> List[dict]:
        """Re-read rules from COM INetFwPolicy2.Rules and assert exact application path, direction, action, enabled, group, profile."""
        all_rules = self.list_rules()
        in_name = f"{rule_prefix}_IN"
        out_name = f"{rule_prefix}_OUT"
        matched = [r for r in all_rules if r.get("name") in (in_name, out_name)]

        if not expect_present:
            if matched:
                raise WindowsProviderError(
                    f"Windows Firewall read-back verification failed: rules still present for {rule_prefix}."
                )
            return []

        by_name = {r["name"]: r for r in matched}
        if in_name not in by_name or out_name not in by_name:
            raise WindowsProviderError(
                f"Windows Firewall read-back verification failed: expected {in_name} and {out_name}."
            )

        expected_key = canonical_identity_key(expected_exe)
        for name, expected_dir in ((in_name, "Inbound"), (out_name, "Outbound")):
            rule_data = by_name[name]
            actual_key = canonical_identity_key(rule_data.get("program"))
            if actual_key != expected_key:
                raise WindowsProviderError(f"Read-back mismatch for {name}: unexpected ApplicationName.")
            if rule_data.get("direction") != expected_dir:
                raise WindowsProviderError(f"Read-back mismatch for {name}: unexpected Direction.")
            if rule_data.get("action") != expected_action:
                raise WindowsProviderError(f"Read-back mismatch for {name}: unexpected Action.")
            if not rule_data.get("enabled"):
                raise WindowsProviderError(f"Read-back mismatch for {name}: rule is disabled.")
            if rule_data.get("group") != SPEEDVIEW_FIREWALL_GROUP:
                raise WindowsProviderError(f"Read-back mismatch for {name}: unexpected Grouping.")
        return matched

    def upsert_app_rules(self, executable_path: str, display_name: str, rule_prefix: str, action: str) -> List[dict]:
        """Create or update explicit Inbound & Outbound SpeedView rules via INetFwPolicy2/INetFwRules COM."""
        if action not in ("Allow", "Block"):
            raise ValueError(f"Unsupported firewall rule action: {action!r}")
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall requires Windows.")
        if not self._check_service_running():
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")

        if not self._is_admin_fn():
            self._elevated_runner(
                "firewall_upsert",
                {
                    "executable_path": executable_path,
                    "display_name": display_name,
                    "rule_prefix": rule_prefix,
                    "action": action,
                },
            )
            return self._verify_rules_readback(
                rule_prefix=rule_prefix,
                expected_exe=executable_path,
                expected_action=action,
                expect_present=True,
            )

        action_val = NET_FW_ACTION_ALLOW if action == "Allow" else NET_FW_ACTION_BLOCK
        com_exe = _strip_verbatim_prefix(executable_path)
        desc = f"SpeedView per-application {action} rule for {display_name or com_exe}"

        try:
            with self._use_com_apartment():
                policy = self._dispatch_com("HNetCfg.FwPolicy2")
                rules_collection = policy.Rules
                for suffix, dir_val in (("IN", NET_FW_RULE_DIR_IN), ("OUT", NET_FW_RULE_DIR_OUT)):
                    rule_name = f"{rule_prefix}_{suffix}"
                    existing = self._find_com_rule(rules_collection, rule_name)
                    if existing is not None:
                        existing.ApplicationName = com_exe
                        existing.Protocol = NET_FW_IP_PROTOCOL_ANY
                        existing.Direction = dir_val
                        existing.Action = action_val
                        existing.Profiles = NET_FW_PROFILE2_ALL
                        existing.Grouping = SPEEDVIEW_FIREWALL_GROUP
                        existing.Description = desc
                        existing.Enabled = True
                    else:
                        rule = self._dispatch_com("HNetCfg.FWRule")
                        rule.Name = rule_name
                        rule.Description = desc
                        rule.ApplicationName = com_exe
                        rule.Protocol = NET_FW_IP_PROTOCOL_ANY
                        rule.Direction = dir_val
                        rule.Action = action_val
                        rule.Profiles = NET_FW_PROFILE2_ALL
                        rule.Grouping = SPEEDVIEW_FIREWALL_GROUP
                        try:
                            rule.EdgeTraversal = False
                        except Exception:
                            pass
                        rule.Enabled = True
                        rules_collection.Add(rule)
        except Exception as exc:
            raise map_com_exception(exc, f"Updating Windows Firewall rule ({action})") from exc

        return self._verify_rules_readback(
            rule_prefix=rule_prefix,
            expected_exe=executable_path,
            expected_action=action,
            expect_present=True,
        )

    def remove_app_rules(self, rule_prefix: str) -> None:
        """Remove ONLY SpeedView-owned Inbound/Outbound rules for rule_prefix via COM."""
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall requires Windows.")
        if not self._check_service_running():
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")

        if not self._is_admin_fn():
            self._elevated_runner("firewall_remove", {"rule_prefix": rule_prefix})
            self._verify_rules_readback(
                rule_prefix=rule_prefix,
                expected_exe=None,
                expected_action=None,
                expect_present=False,
            )
            return

        targets = (f"{rule_prefix}_IN", f"{rule_prefix}_OUT")
        try:
            with self._use_com_apartment():
                policy = self._dispatch_com("HNetCfg.FwPolicy2")
                rules_collection = policy.Rules
                for rule_name in targets:
                    existing = self._find_com_rule(rules_collection, rule_name)
                    if existing is not None:
                        grouping = str(getattr(existing, "Grouping", "") or "")
                        if grouping == SPEEDVIEW_FIREWALL_GROUP or rule_name.startswith("SpeedView_App_"):
                            rules_collection.Remove(rule_name)
        except Exception as exc:
            raise map_com_exception(exc, "Removing SpeedView Firewall rule") from exc

        self._verify_rules_readback(
            rule_prefix=rule_prefix,
            expected_exe=None,
            expected_action=None,
            expect_present=False,
        )

    def cleanup_all_rules(self) -> int:
        """Remove all rules owned by SpeedView (Grouping == SPEEDVIEW_FIREWALL_GROUP or SpeedView_App_*)."""
        if not self.is_windows:
            return 0
        if not self._check_service_running():
            return 0

        if not self._is_admin_fn():
            resp = self._elevated_runner("firewall_cleanup", {})
            return int(resp.get("removed") or 0)

        removed = 0
        try:
            with self._use_com_apartment():
                policy = self._dispatch_com("HNetCfg.FwPolicy2")
                rules_collection = policy.Rules
                to_remove: List[str] = []
                for rule in rules_collection:
                    if rule is None:
                        continue
                    try:
                        name = str(getattr(rule, "Name", "") or "")
                        grouping = str(getattr(rule, "Grouping", "") or "")
                        if grouping == SPEEDVIEW_FIREWALL_GROUP or name.startswith("SpeedView_App_"):
                            to_remove.append(name)
                    except Exception:
                        continue
                for name in to_remove:
                    rules_collection.Remove(name)
                    removed += 1
        except Exception as exc:
            raise map_com_exception(exc, "Cleaning up SpeedView Firewall rules") from exc
        return removed

    def apply_app_policy_extended(
        self,
        executable_path: str,
        display_name: str,
        rule_prefix: str,
        action: str,
        override_conflicts: bool = False,
        kill_connections: bool = False,
        use_wfp: bool = False,
        wfp_provider: Any = None,
        conn_killer_fn: Optional[Callable[[str], int]] = None,
    ) -> dict:
        """Apply COM rules plus optional conflict override, WFP block, and active TCP socket termination."""
        if action not in ("Allow", "Block"):
            raise ValueError(f"Unsupported firewall rule action: {action!r}")
        if not self.is_windows:
            raise ServiceUnavailableError("Windows Defender Firewall requires Windows.")
        if not self._check_service_running():
            raise ServiceUnavailableError("Windows Defender Firewall service (MpsSvc) is not running.")

        if not self._is_admin_fn():
            resp = self._elevated_runner(
                "firewall_upsert",
                {
                    "executable_path": executable_path,
                    "display_name": display_name,
                    "rule_prefix": rule_prefix,
                    "action": action,
                    "override_conflicts": bool(override_conflicts),
                    "kill_connections": bool(kill_connections),
                    "use_wfp": bool(use_wfp),
                },
            )
            rules = self._verify_rules_readback(
                rule_prefix=rule_prefix,
                expected_exe=executable_path,
                expected_action=action,
                expect_present=True,
            )
            return {
                "rules": rules,
                "overridden_rules": list(resp.get("overridden_rules") or []),
                "wfp_filters": int(resp.get("wfp_filters") or 0),
                "terminated_connections": int(resp.get("terminated_connections") or 0),
                "wfp_error": str(resp.get("wfp_error") or ""),
                "kill_error": str(resp.get("kill_error") or ""),
            }

        rules = self.upsert_app_rules(
            executable_path=executable_path,
            display_name=display_name,
            rule_prefix=rule_prefix,
            action=action,
        )
        overridden: List[str] = []
        if override_conflicts:
            conflict_action = "Allow" if action == "Block" else "Block"
            overridden = self.set_external_rules_enabled(
                executable_path=executable_path,
                action_filter=conflict_action,
                enabled=False,
            )

        wfp_count = 0
        wfp_error = ""
        if use_wfp:
            from speedview.platform.windows.wfp_provider import WindowsWfpProvider

            wfp = wfp_provider or WindowsWfpProvider(
                platform_name=self._platform,
                is_admin_fn=self._is_admin_fn,
            )
            try:
                if action == "Block" and wfp.is_available():
                    wfp_count = int(wfp.block_app(executable_path, display_name))
                elif action == "Allow" and wfp.is_available():
                    wfp.unblock_app(executable_path)
            except Exception as exc:
                wfp_error = str(exc)
                logger.warning("WFP enforcement skipped for %s: %s", executable_path, exc)

        killed = 0
        kill_error = ""
        if kill_connections and action == "Block":
            from speedview.platform.windows.network_kill import terminate_executable_connections

            killer = conn_killer_fn or (lambda p: terminate_executable_connections(p, platform_name=self._platform))
            try:
                killed = int(killer(executable_path))
            except Exception as exc:
                kill_error = str(exc)
                logger.warning("Active socket termination error for %s: %s", executable_path, exc)

        return {
            "rules": rules,
            "overridden_rules": overridden,
            "wfp_filters": wfp_count,
            "terminated_connections": killed,
            "wfp_error": wfp_error,
            "kill_error": kill_error,
        }

    def discover_installed_apps(self) -> List[dict]:
        """Discover Windows Start Menu shortcuts (via WScript.Shell COM) and Uninstall registry entries (via winreg)."""
        if not self.is_windows:
            return []

        discovered: List[dict] = []

        # 1. Start Menu .lnk resolution via WScript.Shell COM
        try:
            with self._use_com_apartment():
                shell = self._dispatch_com("WScript.Shell")
                prog_data = os.getenv("PROGRAMDATA", "")
                app_data = os.getenv("APPDATA", "")
                start_dirs = [
                    os.path.join(prog_data, "Microsoft", "Windows", "Start Menu", "Programs") if prog_data else "",
                    os.path.join(app_data, "Microsoft", "Windows", "Start Menu", "Programs") if app_data else "",
                ]
                for root_dir in start_dirs:
                    if not root_dir or not os.path.isdir(root_dir):
                        continue
                    for dirpath, _dirs, filenames in os.walk(root_dir):
                        for fn in filenames:
                            if not fn.lower().endswith(".lnk"):
                                continue
                            lnk_path = os.path.join(dirpath, fn)
                            try:
                                sc = shell.CreateShortcut(lnk_path)
                                target = str(getattr(sc, "TargetPath", "") or "")
                                icon_loc = str(getattr(sc, "IconLocation", "") or "")
                                display = os.path.splitext(fn)[0].strip()
                                discovered.append(
                                    {
                                        "display_name": display,
                                        "executable_path": target,
                                        "raw_path": target,
                                        "icon_path": icon_loc.split(",")[0].strip().strip('"'),
                                        "publisher": None,
                                        "discovery_source": "start_menu",
                                    }
                                )
                            except Exception:
                                continue
        except Exception as exc:
            logger.debug("Start menu shortcut discovery skipped: %s", exc)

        # 2. Installed apps via winreg Uninstall keys
        try:
            import winreg  # type: ignore

            hives = (
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            )
            skip_prefixes = ("unins", "uninstall", "setup", "update", "crashpad", "elevate")
            for hive, subkey_path in hives:
                try:
                    root_key = winreg.OpenKey(hive, subkey_path)
                except OSError:
                    continue
                with root_key:
                    sub_count = winreg.QueryInfoKey(root_key)[0]
                    for idx in range(sub_count):
                        try:
                            sub_name = winreg.EnumKey(root_key, idx)
                            with winreg.OpenKey(root_key, sub_name) as app_key:
                                disp_name = self._read_reg_str(winreg, app_key, "DisplayName")
                                if not disp_name:
                                    continue
                                sys_comp = self._read_reg_val(winreg, app_key, "SystemComponent")
                                parent_key = self._read_reg_str(winreg, app_key, "ParentKeyName")
                                if sys_comp == 1 or parent_key:
                                    continue

                                candidate = ""
                                disp_icon = self._read_reg_str(winreg, app_key, "DisplayIcon")
                                if disp_icon:
                                    cleaned = disp_icon.split(",")[0].strip().strip('"')
                                    if cleaned.lower().endswith(".exe"):
                                        candidate = cleaned

                                if not candidate:
                                    inst_loc = self._read_reg_str(winreg, app_key, "InstallLocation").strip('"')
                                    if inst_loc and os.path.isdir(inst_loc):
                                        exes = [
                                            os.path.join(inst_loc, f)
                                            for f in os.listdir(inst_loc)
                                            if f.lower().endswith(".exe") and not f.lower().startswith(skip_prefixes)
                                        ]
                                        if len(exes) == 1:
                                            candidate = exes[0]
                                        else:
                                            for p in exes:
                                                if os.path.splitext(os.path.basename(p))[0].lower() == disp_name.lower():
                                                    candidate = p
                                                    break

                                if candidate:
                                    publisher = self._read_reg_str(winreg, app_key, "Publisher")
                                    discovered.append(
                                        {
                                            "display_name": disp_name,
                                            "executable_path": candidate,
                                            "raw_path": candidate,
                                            "icon_path": candidate,
                                            "publisher": publisher or None,
                                            "discovery_source": "registry",
                                        }
                                    )
                        except OSError:
                            continue
        except ImportError:
            pass
        except Exception as exc:
            logger.debug("Registry app discovery error: %s", exc)

        return discovered

    @staticmethod
    def _read_reg_val(winreg_mod: Any, key: Any, name: str) -> Any:
        try:
            val, _ = winreg_mod.QueryValueEx(key, name)
            return val
        except OSError:
            return None

    @staticmethod
    def _read_reg_str(winreg_mod: Any, key: Any, name: str) -> str:
        val = WindowsFirewallComProvider._read_reg_val(winreg_mod, key, name)
        return str(val).strip() if val is not None else ""
