import json
import os
import sys
from typing import Any, Dict

from speedview.platform.windows.com_runtime import WindowsProviderError
from speedview.platform.windows.firewall_com_provider import WindowsFirewallComProvider
from speedview.platform.windows.qos_provider import WindowsQosProvider
from speedview.services.win_ops import validate_existing_executable


def _write_result(out_path: str, data: Dict[str, Any]) -> None:
    if not out_path:
        return
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp_path, out_path)


def execute_elevated_request(req: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch strictly allowlisted Windows COM/WMI mutations inside an elevated process."""
    op = str(req.get("op") or "")
    payload = req.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValueError("Invalid elevated helper payload.")

    if op == "firewall_upsert":
        exe = validate_existing_executable(payload.get("executable_path"))
        rules = WindowsFirewallComProvider().upsert_app_rules(
            executable_path=exe,
            display_name=str(payload.get("display_name") or ""),
            rule_prefix=str(payload.get("rule_prefix") or ""),
            action=str(payload.get("action") or ""),
        )
        return {"ok": True, "rules": rules}

    if op == "firewall_remove":
        prefix = str(payload.get("rule_prefix") or "")
        if not prefix.startswith("SpeedView_App_"):
            raise ValueError("Refusing to remove non-SpeedView firewall rule prefix.")
        WindowsFirewallComProvider().remove_app_rules(prefix)
        return {"ok": True}

    if op == "firewall_cleanup":
        removed = WindowsFirewallComProvider().cleanup_all_rules()
        return {"ok": True, "removed": removed}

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
