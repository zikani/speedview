import json
import logging
import os
import sys
import time
from typing import Any, Dict

from speedview.platform.windows.com_runtime import WindowsProviderError
from speedview.platform.windows.firewall_com_provider import WindowsFirewallComProvider
from speedview.platform.windows.network_kill import terminate_executable_connections
from speedview.platform.windows.qos_provider import WindowsQosProvider
from speedview.platform.windows.wfp_provider import WindowsWfpProvider
from speedview.services.win_ops import validate_existing_executable

logger = logging.getLogger(__name__)


def _write_result(out_path: str, data: Dict[str, Any]) -> None:
    if not out_path:
        return
    tmp_path = f"{out_path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
        for attempt in range(4):
            try:
                os.replace(tmp_path, out_path)
                tmp_path = ""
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


def execute_elevated_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch strictly allowlisted Windows COM/WMI/WFP mutations inside an elevated process."""
    op = str(req.get("op") or "")
    payload = req.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValueError("Invalid elevated helper payload.")

    if op == "firewall_upsert":
        exe = validate_existing_executable(payload.get("executable_path"))
        action = str(payload.get("action") or "")
        display_name = str(payload.get("display_name") or "")
        fw = WindowsFirewallComProvider()
        rules = fw.upsert_app_rules(
            executable_path=exe,
            display_name=display_name,
            rule_prefix=str(payload.get("rule_prefix") or ""),
            action=action,
        )

        overridden: list = []
        if payload.get("override_conflicts"):
            conflict_action = "Allow" if action == "Block" else "Block"
            overridden = fw.set_external_rules_enabled(
                executable_path=exe,
                action_filter=conflict_action,
                enabled=False,
            )

        wfp_count = 0
        wfp_error = ""
        if payload.get("use_wfp"):
            try:
                wfp = WindowsWfpProvider()
                if action == "Block":
                    wfp_count = int(wfp.block_app(exe, display_name))
                elif action == "Allow":
                    wfp.unblock_app(exe)
            except Exception as exc:
                wfp_error = str(exc)
                logger.warning("Elevated WFP enforcement skipped for %s: %s", exe, exc)

        killed = 0
        kill_error = ""
        if payload.get("kill_connections") and action == "Block":
            try:
                killed = int(terminate_executable_connections(exe))
            except Exception as exc:
                kill_error = str(exc)
                logger.warning("Elevated socket termination skipped for %s: %s", exe, exc)

        return {
            "ok": True,
            "rules": rules,
            "overridden_rules": overridden,
            "wfp_filters": wfp_count,
            "terminated_connections": killed,
            "wfp_error": wfp_error,
            "kill_error": kill_error,
        }

    if op == "firewall_remove":
        prefix = str(payload.get("rule_prefix") or "")
        if not prefix.startswith("SpeedView_App_"):
            raise ValueError("Refusing to remove non-SpeedView firewall rule prefix.")
        fw = WindowsFirewallComProvider()
        fw.remove_app_rules(prefix)

        raw_exe = payload.get("executable_path")
        if raw_exe:
            try:
                exe = validate_existing_executable(raw_exe)
            except Exception:
                exe = ""
            if exe:
                try:
                    WindowsWfpProvider().unblock_app(exe)
                except Exception:
                    pass
                restore_names = payload.get("restore_rules") or []
                if isinstance(restore_names, list) and restore_names:
                    fw.set_external_rules_enabled(
                        executable_path=exe,
                        enabled=True,
                        rule_names=[str(r) for r in restore_names if r],
                    )
        return {"ok": True}

    if op == "firewall_cleanup":
        fw = WindowsFirewallComProvider()
        removed = fw.cleanup_all_rules()
        entries = [item for item in (payload.get("restore_entries") or []) if isinstance(item, dict)]
        exes = [str(item.get("executable_path") or "") for item in entries if item.get("executable_path")]
        if exes:
            try:
                WindowsWfpProvider().clear_app_filters(exes)
            except Exception:
                pass
        for item in entries:
            exe = str(item.get("executable_path") or "")
            restore_names = item.get("rule_names") or []
            if exe and isinstance(restore_names, list) and restore_names:
                try:
                    fw.set_external_rules_enabled(
                        executable_path=exe,
                        enabled=True,
                        rule_names=[str(r) for r in restore_names if r],
                    )
                except Exception:
                    pass
        return {"ok": True, "removed": removed}

    if op == "firewall_profile_set":
        profile = str(payload.get("profile") or "")
        if profile.strip().lower() not in ("domain", "private", "public", "all", "*"):
            raise ValueError(f"Invalid firewall profile target: {profile!r}")
        enabled = bool(payload.get("enabled"))
        snap = WindowsFirewallComProvider().set_profile_enabled(profile, enabled)
        return {
            "ok": True,
            "service_running": snap.service_running,
            "active_profiles": snap.active_profiles,
            "profiles_enabled": snap.profiles_enabled,
            "summary": snap.summary,
        }

    if op == "firewall_service_start":
        snap = WindowsFirewallComProvider().start_firewall_service()
        return {
            "ok": True,
            "service_running": snap.service_running,
            "active_profiles": snap.active_profiles,
            "profiles_enabled": snap.profiles_enabled,
            "summary": snap.summary,
        }

    if op == "firewall_external_toggle":
        raw_exe = payload.get("executable_path")
        exe = validate_existing_executable(raw_exe) if raw_exe else ""
        action_filter = payload.get("action_filter")
        enabled = bool(payload.get("enabled"))
        rule_names = [str(r) for r in (payload.get("rule_names") or []) if r]
        modified = WindowsFirewallComProvider().set_external_rules_enabled(
            executable_path=exe,
            action_filter=str(action_filter) if action_filter else None,
            enabled=enabled,
            rule_names=rule_names or None,
        )
        return {"ok": True, "modified": modified}

    if op == "terminate_app_connections":
        exe = validate_existing_executable(payload.get("executable_path"))
        killed = terminate_executable_connections(exe)
        return {"ok": True, "terminated": killed}

    if op == "qos_upsert":
        exe = validate_existing_executable(payload.get("executable_path"))
        pol = WindowsQosProvider().upsert_policy(
            policy_id=str(payload.get("policy_id") or ""),
            executable_path=exe,
            bits_per_second=int(payload.get("bits_per_second") or 0),
        )
        return {"ok": True, "policy": pol}

    if op == "qos_remove":
        removed = WindowsQosProvider().delete_policy(str(payload.get("policy_id") or ""))
        return {"ok": True, "removed": removed}

    if op == "qos_cleanup":
        removed = WindowsQosProvider().cleanup_all_policies()
        return {"ok": True, "removed": removed}

    raise ValueError(f"Unsupported elevated operation: {op!r}")


def run_elevated_request_file(request_file: str) -> int:
    out_path = ""
    try:
        with open(request_file, "r", encoding="utf-8") as f:
            req = json.load(f)
        out_path = str(req.get("output_file") or "")
        result = execute_elevated_request(req)
        _write_result(out_path, result)
        return 0
    except WindowsProviderError as exc:
        _write_result(
            out_path,
            {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "hresult": exc.hresult,
            },
        )
        return 1
    except Exception as exc:
        _write_result(
            out_path,
            {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "hresult": None,
            },
        )
        return 1


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(2)
    sys.exit(run_elevated_request_file(sys.argv[1]))
