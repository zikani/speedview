import base64
import ctypes
import json
import logging
import os
import platform
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Optional

from speedview.models.firewall_app import canonicalize_executable_path


logger = logging.getLogger(__name__)


class SpeedViewSecurityOpsError(RuntimeError):
    """Base error for privileged or OS network policy operations."""


class ElevationCancelledError(SpeedViewSecurityOpsError):
    """Raised when the user cancels a Windows UAC elevation prompt."""


class ServiceUnavailableError(SpeedViewSecurityOpsError):
    """Raised when the target Windows service or OS capability is unavailable."""


class InvalidExecutableError(ValueError):
    """Raised when an executable path cannot be validated as a real canonical file."""


def is_admin() -> bool:
    """Return True if the current process already holds administrator/root privileges."""
    if platform.system() == "Windows":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid is not None and geteuid() == 0)


def validate_existing_executable(
    raw_path: Optional[str],
    path_exists_fn: Optional[Callable[[str], bool]] = None,
) -> str:
    """
    Validate and return a canonical executable path that resolves to a real file.
    Raises InvalidExecutableError for empty, malformed, relative, directory, or missing paths.
    """
    canon = canonicalize_executable_path(raw_path)
    if not canon:
        raise InvalidExecutableError("Executable path could not be resolved to a valid canonical file.")
    checker = path_exists_fn or os.path.isfile
    if not checker(canon):
        raise InvalidExecutableError(f"Executable file does not exist on disk: {canon}")
    return canon


def encode_payload_b64(payload: Optional[Dict[str, Any]]) -> str:
    """Serialize payload dictionary to Base64 UTF-8 JSON for safe PowerShell transport."""
    raw = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def build_encoded_powershell_args(script_body: str, payload: Optional[Dict[str, Any]] = None) -> List[str]:
    """
    Construct a PowerShell command array using Base64-UTF8 JSON payload + UTF-16LE -EncodedCommand.
    Never interpolates file paths or untrusted strings directly into shell command text.
    """
    payload_b64 = encode_payload_b64(payload)
    wrapped = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$SpeedViewPayload = [System.Text.Encoding]::UTF8.GetString("
        f"[System.Convert]::FromBase64String('{payload_b64}')) | ConvertFrom-Json\n"
        f"{script_body}\n"
    )
    encoded_cmd = base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded_cmd,
    ]


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def _run_elevated_powershell_windows(args: List[str], out_path: str, timeout: float = 30.0) -> Dict[str, Any]:
    """Execute encoded PowerShell with UAC runas prompt and capture JSON written to out_path."""
    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    ERROR_CANCELLED = 1223
    WAIT_OBJECT_0 = 0x00000000

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # args[0] is powershell.exe; pass remaining flags safely as lpParameters
    params = " ".join(args[1:])
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.hwnd = None
    sei.lpVerb = "runas"
    sei.lpFile = args[0]
    sei.lpParameters = params
    sei.lpDirectory = None
    sei.nShow = SW_HIDE

    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err_code = ctypes.get_last_error()
        if err_code == ERROR_CANCELLED:
            raise ElevationCancelledError("Administrator permission request was cancelled (UAC).")
        raise SpeedViewSecurityOpsError(f"Unable to request administrator privileges (WinError {err_code}).")

    h_proc = sei.hProcess
    exit_code = ctypes.c_ulong(1)
    try:
        if h_proc:
            wait_ms = max(1000, int(timeout * 1000))
            wait_res = kernel32.WaitForSingleObject(h_proc, wait_ms)
            if wait_res != WAIT_OBJECT_0:
                raise SpeedViewSecurityOpsError("Elevated PowerShell operation timed out.")
            kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code))
    finally:
        if h_proc:
            kernel32.CloseHandle(h_proc)

    raw_text = ""
    if os.path.isfile(out_path):
        with open(out_path, "r", encoding="utf-8-sig") as f:
            raw_text = f.read().strip()

    if not raw_text:
        if exit_code.value != 0:
            raise SpeedViewSecurityOpsError(f"Elevated command exited with code {exit_code.value}.")
        return {"ok": True}

    try:
        parsed = json.loads(raw_text)
    except Exception as exc:
        raise SpeedViewSecurityOpsError(f"Malformed response from elevated command: {exc}") from exc

    if isinstance(parsed, dict) and parsed.get("ok") is False:
        err_msg = str(parsed.get("error") or "Elevated Windows operation failed.")
        if "access is denied" in err_msg.lower() or "unauthorized" in err_msg.lower():
            raise SpeedViewSecurityOpsError(f"Access denied: {err_msg}")
        raise SpeedViewSecurityOpsError(err_msg)
    return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}


def run_powershell_json(
    script_body: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
    elevated: bool = False,
) -> Dict[str, Any]:
    """
    Execute PowerShell with encoded JSON payload and parse JSON output.
    Automatically handles UAC elevation on Windows when elevated=True and process is not admin.
    """
    if platform.system() != "Windows":
        raise ServiceUnavailableError("Windows Firewall and QoS providers are only available on Windows.")

    full_payload = dict(payload or {})
    if elevated and not is_admin():
        fd, out_path = tempfile.mkstemp(prefix="sv_ps_", suffix=".json")
        os.close(fd)
        try:
            full_payload["output_file"] = out_path
            args = build_encoded_powershell_args(script_body, full_payload)
            return _run_elevated_powershell_windows(args, out_path=out_path, timeout=max(timeout, 30.0))
        finally:
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except OSError:
                    pass

    args = build_encoded_powershell_args(script_body, full_payload)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise SpeedViewSecurityOpsError("PowerShell operation timed out.") from exc
    except OSError as exc:
        raise ServiceUnavailableError(f"PowerShell executable could not be started: {exc}") from exc

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        msg = stderr or stdout or f"PowerShell exited with code {proc.returncode}"
        if "access is denied" in msg.lower() or "unauthorized" in msg.lower():
            raise SpeedViewSecurityOpsError(f"Access denied: {msg}")
        raise SpeedViewSecurityOpsError(msg)

    if not stdout:
        return {"ok": True}

    try:
        parsed = json.loads(stdout)
    except Exception as exc:
        raise SpeedViewSecurityOpsError(f"Invalid JSON from PowerShell: {exc}") from exc

    if isinstance(parsed, dict) and parsed.get("ok") is False:
        raise SpeedViewSecurityOpsError(str(parsed.get("error") or "Windows operation failed."))
    return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}
