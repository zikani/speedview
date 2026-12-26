from contextlib import contextmanager
import ctypes
import json
import logging
import os
import platform
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional


logger = logging.getLogger(__name__)


class WindowsProviderError(RuntimeError):
    """Base error for Windows-native COM, WMI/CIM, and Win32 provider failures."""

    def __init__(self, message: str, hresult: Optional[int] = None):
        super().__init__(message)
        self.hresult = hresult


class ElevationCancelledError(WindowsProviderError):
    """Raised when the user cancels a Windows UAC elevation prompt (ERROR_CANCELLED)."""


class AccessDeniedError(WindowsProviderError):
    """Raised when Windows denies access (E_ACCESSDENIED / Group Policy restriction)."""


class ServiceUnavailableError(WindowsProviderError):
    """Raised when a required Windows service, COM class, or platform feature is unavailable."""


# Common COM / Win32 HRESULT codes
HRESULT_ACCESS_DENIED = -2147024891          # 0x80070005 E_ACCESSDENIED
HRESULT_WIN32_ACCESS_DENIED = 5
HRESULT_ERROR_CANCELLED = -2147023673        # 0x800704C7
HRESULT_SERVICE_NOT_ACTIVE = -2147023834     # 0x80070426 ERROR_SERVICE_NOT_ACTIVE
HRESULT_EPT_NOT_REGISTERED = -2147023143     # 0x800706D9 EPT_S_NOT_REGISTERED (MpsSvc stopped)
HRESULT_WBEM_ACCESS_DENIED = -2147217405     # 0x80041003 WBEM_E_ACCESS_DENIED
HRESULT_WBEM_INVALID_CLASS = -2147217392     # 0x80041010 WBEM_E_INVALID_CLASS
HRESULT_WBEM_NOT_SUPPORTED = -2147217396     # 0x8004100C WBEM_E_NOT_SUPPORTED
HRESULT_RPC_CHANGED_MODE = -2147417850       # 0x80010106 RPC_E_CHANGED_MODE


def is_windows() -> bool:
    return platform.system() == "Windows"


def is_admin() -> bool:
    """Return True if the current process already runs with Administrator privileges."""
    if is_windows():
        try:
            return bool(_get_shell32().IsUserAnAdmin())
        except Exception:
            return False
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid is not None and geteuid() == 0)


_ADVAPI32_DLL: Any = None
_SHELL32_DLL: Any = None
_KERNEL32_DLL: Any = None


def _get_advapi32() -> Any:
    """Lazily load and cache advapi32.dll with SCM function signatures configured once."""
    global _ADVAPI32_DLL
    if _ADVAPI32_DLL is None:
        dll = ctypes.WinDLL("advapi32", use_last_error=True)
        handle_type = ctypes.c_void_p
        dll.OpenSCManagerW.restype = handle_type
        dll.OpenSCManagerW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
        dll.OpenServiceW.restype = handle_type
        dll.OpenServiceW.argtypes = [handle_type, ctypes.c_wchar_p, ctypes.c_ulong]
        dll.StartServiceW.restype = ctypes.c_long
        dll.StartServiceW.argtypes = [handle_type, ctypes.c_ulong, ctypes.c_void_p]
        dll.QueryServiceStatus.restype = ctypes.c_long
        dll.QueryServiceStatus.argtypes = [handle_type, ctypes.c_void_p]
        dll.CloseServiceHandle.restype = ctypes.c_long
        dll.CloseServiceHandle.argtypes = [handle_type]
        _ADVAPI32_DLL = dll
    return _ADVAPI32_DLL


def _get_shell32() -> Any:
    """Lazily load and cache shell32.dll with 64-bit-safe function signatures."""
    global _SHELL32_DLL
    if _SHELL32_DLL is None:
        dll = ctypes.WinDLL("shell32", use_last_error=True)
        dll.IsUserAnAdmin.argtypes = []
        dll.IsUserAnAdmin.restype = ctypes.c_int
        dll.ShellExecuteExW.argtypes = [ctypes.c_void_p]
        dll.ShellExecuteExW.restype = ctypes.c_int
        _SHELL32_DLL = dll
    return _SHELL32_DLL


def _get_kernel32() -> Any:
    """Lazily load and cache kernel32.dll with 64-bit-safe HANDLE signatures."""
    global _KERNEL32_DLL
    if _KERNEL32_DLL is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        handle_type = ctypes.c_void_p
        dll.WaitForSingleObject.argtypes = [handle_type, ctypes.c_uint32]
        dll.WaitForSingleObject.restype = ctypes.c_uint32
        dll.GetExitCodeProcess.argtypes = [handle_type, ctypes.POINTER(ctypes.c_ulong)]
        dll.GetExitCodeProcess.restype = ctypes.c_int
        dll.CloseHandle.argtypes = [handle_type]
        dll.CloseHandle.restype = ctypes.c_int
        _KERNEL32_DLL = dll
    return _KERNEL32_DLL


def check_windows_service_running(service_name: str) -> Optional[bool]:
    """
    Query Windows Service Control Manager via Win32 advapi32 for whether `service_name` is RUNNING.
    Returns True/False on Windows, or None on non-Windows / query error.
    """
    if not is_windows():
        return None
    SC_MANAGER_CONNECT = 0x0001
    SERVICE_QUERY_STATUS = 0x0004
    SERVICE_RUNNING = 0x00000004

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", ctypes.c_ulong),
            ("dwCurrentState", ctypes.c_ulong),
            ("dwControlsAccepted", ctypes.c_ulong),
            ("dwWin32ExitCode", ctypes.c_ulong),
            ("dwServiceSpecificExitCode", ctypes.c_ulong),
            ("dwCheckPoint", ctypes.c_ulong),
            ("dwWaitHint", ctypes.c_ulong),
        ]

    advapi32 = _get_advapi32()
    scm = advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not scm:
        return None
    svc = None
    try:
        svc = advapi32.OpenServiceW(scm, service_name, SERVICE_QUERY_STATUS)
        if not svc:
            return False
        status = SERVICE_STATUS()
        if not advapi32.QueryServiceStatus(svc, ctypes.byref(status)):
            return None
        return status.dwCurrentState == SERVICE_RUNNING
    finally:
        if svc:
            advapi32.CloseServiceHandle(svc)
        advapi32.CloseServiceHandle(scm)


def start_windows_service(service_name: str, timeout: float = 8.0) -> bool:
    """Attempt to start a Windows service via Win32 advapi32 SCM (requires elevation)."""
    if not is_windows():
        return False

    SC_MANAGER_CONNECT = 0x0001
    SERVICE_QUERY_STATUS = 0x0004
    SERVICE_START = 0x0010
    SERVICE_RUNNING = 0x00000004
    ERROR_SERVICE_ALREADY_RUNNING = 1056

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", ctypes.c_ulong),
            ("dwCurrentState", ctypes.c_ulong),
            ("dwControlsAccepted", ctypes.c_ulong),
            ("dwWin32ExitCode", ctypes.c_ulong),
            ("dwServiceSpecificExitCode", ctypes.c_ulong),
            ("dwCheckPoint", ctypes.c_ulong),
            ("dwWaitHint", ctypes.c_ulong),
        ]

    advapi32 = _get_advapi32()
    scm = advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not scm:
        err = ctypes.get_last_error()
        if err == HRESULT_WIN32_ACCESS_DENIED:
            raise AccessDeniedError("Opening Windows Service Control Manager requires Administrator privileges.", hresult=err)
        raise ServiceUnavailableError(f"Unable to open Service Control Manager (WinError {err}).", hresult=err)

    svc = None
    try:
        svc = advapi32.OpenServiceW(scm, service_name, SERVICE_START | SERVICE_QUERY_STATUS)
        if not svc:
            err = ctypes.get_last_error()
            if err == HRESULT_WIN32_ACCESS_DENIED:
                raise AccessDeniedError(f"Starting Windows service '{service_name}' requires Administrator privileges.", hresult=err)
            raise ServiceUnavailableError(f"Windows service '{service_name}' could not be opened (WinError {err}).", hresult=err)

        if not advapi32.StartServiceW(svc, 0, None):
            err = ctypes.get_last_error()
            if err != ERROR_SERVICE_ALREADY_RUNNING:
                if err == HRESULT_WIN32_ACCESS_DENIED:
                    raise AccessDeniedError(f"Access denied starting Windows service '{service_name}'.", hresult=err)
                raise ServiceUnavailableError(f"Failed to start Windows service '{service_name}' (WinError {err}).", hresult=err)

        import time

        deadline = time.monotonic() + max(1.0, float(timeout))
        status = SERVICE_STATUS()
        while time.monotonic() < deadline:
            if advapi32.QueryServiceStatus(svc, ctypes.byref(status)) and status.dwCurrentState == SERVICE_RUNNING:
                return True
            time.sleep(0.25)
        return False
    finally:
        if svc:
            advapi32.CloseServiceHandle(svc)
        advapi32.CloseServiceHandle(scm)


def extract_com_hresult(exc: Exception) -> Optional[int]:
    """Extract numeric HRESULT from pywintypes.com_error or OSError when present."""
    if hasattr(exc, "hresult") and isinstance(getattr(exc, "hresult"), int):
        return exc.hresult
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        # pywintypes.com_error stores (hresult, strerror, excepinfo, argerror)
        # If excepinfo[5] holds a specific SCODE, prefer it when outer is DISP_E_EXCEPTION
        if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) >= 6 and isinstance(args[2][5], int):
            if args[2][5] != 0:
                return args[2][5]
        return args[0]
    winerr = getattr(exc, "winerror", None)
    if isinstance(winerr, int):
        return winerr
    return None


def map_com_exception(exc: Exception, context: str = "Windows COM operation") -> WindowsProviderError:
    """Convert raw COM / Win32 exceptions into typed provider errors with HRESULT metadata."""
    if isinstance(exc, WindowsProviderError):
        return exc

    hr = extract_com_hresult(exc)
    msg = str(exc)
    low = msg.lower()

    if hr in (HRESULT_ERROR_CANCELLED, 1223) or "cancelled by the user" in low:
        return ElevationCancelledError(f"{context}: administrator prompt was cancelled.", hresult=hr)
    if hr in (HRESULT_ACCESS_DENIED, HRESULT_WIN32_ACCESS_DENIED, HRESULT_WBEM_ACCESS_DENIED) or "access is denied" in low:
        return AccessDeniedError(
            f"{context}: access denied. Run SpeedView as Administrator or approve the UAC elevation prompt.",
            hresult=hr,
        )
    if hr in (HRESULT_SERVICE_NOT_ACTIVE, HRESULT_EPT_NOT_REGISTERED, HRESULT_WBEM_INVALID_CLASS, HRESULT_WBEM_NOT_SUPPORTED):
        return ServiceUnavailableError(f"{context}: Windows service or interface unavailable (HRESULT {hr}).", hresult=hr)
    if "no more endpoints available" in low or "service has not been started" in low or "invalid class" in low:
        return ServiceUnavailableError(f"{context}: {msg}", hresult=hr)

    hr_suffix = f" (HRESULT 0x{hr & 0xFFFFFFFF:08X})" if isinstance(hr, int) else ""
    return WindowsProviderError(f"{context} failed{hr_suffix}: {msg}", hresult=hr)


@contextmanager
def com_apartment():
    """
    Initialize and release COM cleanly on the current worker thread.
    Handles RPC_E_CHANGED_MODE without leaking or mismatched CoUninitialize calls.
    """
    if not is_windows():
        raise ServiceUnavailableError("Windows COM interfaces are only available on Windows.")

    try:
        import pythoncom  # type: ignore
    except ImportError as exc:
        raise ServiceUnavailableError(
            "pywin32 (pythoncom / win32com) is required for Windows COM integration."
        ) from exc

    should_uninit = False
    try:
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
            should_uninit = True
        except Exception as exc:
            hr = extract_com_hresult(exc)
            if hr == HRESULT_RPC_CHANGED_MODE:
                should_uninit = False
            else:
                pythoncom.CoInitialize()
                should_uninit = True
        yield pythoncom
    finally:
        if should_uninit:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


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


def _default_helper_invocation(request_file: str) -> List[str]:
    """Build executable + args for launching SpeedView's elevated COM helper (frozen or source)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--elevated-op", request_file]
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    main_script = os.path.join(project_root, "main.py")
    return [sys.executable, main_script, "--elevated-op", request_file]


def _quote_windows_args(args: List[str]) -> str:
    return subprocess.list2cmdline(args)


def run_elevated_provider_op(
    op_name: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
    helper_cmd_builder: Optional[Callable[[str], List[str]]] = None,
) -> Dict[str, Any]:
    """
    Execute a privileged Windows COM/WMI provider operation in a controlled elevated SpeedView helper.
    Arguments are transported solely in a JSON file (never interpolated into a shell command).
    """
    if not is_windows():
        raise ServiceUnavailableError("Elevated Windows operations are only supported on Windows.")

    fd_req, req_path = tempfile.mkstemp(prefix="sv_op_req_", suffix=".json")
    fd_out, out_path = tempfile.mkstemp(prefix="sv_op_res_", suffix=".json")
    os.close(fd_out)

    try:
        request_obj = {
            "op": op_name,
            "payload": dict(payload or {}),
            "output_file": out_path,
        }
        with os.fdopen(fd_req, "w", encoding="utf-8") as f:
            json.dump(request_obj, f, ensure_ascii=False)

        cmd_parts = (helper_cmd_builder or _default_helper_invocation)(req_path)
        exe_path = cmd_parts[0]
        params = _quote_windows_args(cmd_parts[1:])

        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        SW_HIDE = 0
        ERROR_CANCELLED = 1223
        WAIT_OBJECT_0 = 0x00000000

        shell32 = _get_shell32()
        kernel32 = _get_kernel32()

        sei = _SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
        sei.fMask = SEE_MASK_NOCLOSEPROCESS
        sei.hwnd = None
        sei.lpVerb = "runas"
        sei.lpFile = exe_path
        sei.lpParameters = params
        sei.lpDirectory = None
        sei.nShow = SW_HIDE

        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            err_code = ctypes.get_last_error()
            if err_code == ERROR_CANCELLED:
                raise ElevationCancelledError("Administrator permission request was cancelled (UAC).", hresult=err_code)
            raise WindowsProviderError(f"Unable to request administrator privileges (WinError {err_code}).", hresult=err_code)

        h_proc = sei.hProcess
        exit_code = ctypes.c_ulong(1)
        try:
            if h_proc:
                wait_ms = max(1000, int(timeout * 1000))
                if kernel32.WaitForSingleObject(h_proc, wait_ms) != WAIT_OBJECT_0:
                    raise WindowsProviderError("Elevated provider operation timed out.")
                kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code))
        finally:
            if h_proc:
                kernel32.CloseHandle(h_proc)

        if not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
            raise WindowsProviderError(f"Elevated helper exited without output (code {exit_code.value}).")

        with open(out_path, "r", encoding="utf-8") as f:
            result = json.load(f)

        if not isinstance(result, dict):
            raise WindowsProviderError("Malformed response from elevated provider helper.")
        if not result.get("ok"):
            err_type = str(result.get("error_type") or "")
            err_msg = str(result.get("error") or "Elevated Windows operation failed.")
            hr = result.get("hresult")
            if err_type == "ElevationCancelledError":
                raise ElevationCancelledError(err_msg, hresult=hr)
            if err_type == "AccessDeniedError":
                raise AccessDeniedError(err_msg, hresult=hr)
            if err_type == "ServiceUnavailableError":
                raise ServiceUnavailableError(err_msg, hresult=hr)
            raise WindowsProviderError(err_msg, hresult=hr)

        return result
    finally:
        for tmp in (req_path, out_path):
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def launch_elevated_detached(argv: List[str]) -> None:
    """
    Launch a detached elevated process via ShellExecuteEx("runas") without waiting.
    Used for long-running helpers (e.g. the WinDivert shaping engine) whose
    lifecycle is tracked through files rather than the UAC request/response flow.
    """
    if not is_windows():
        raise ServiceUnavailableError("Elevated Windows operations are only supported on Windows.")
    if not argv:
        raise ValueError("argv must not be empty.")

    exe_path = argv[0]
    params = _quote_windows_args(argv[1:])

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    ERROR_CANCELLED = 1223

    shell32 = _get_shell32()
    kernel32 = _get_kernel32()

    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.hwnd = None
    sei.lpVerb = "runas"
    sei.lpFile = exe_path
    sei.lpParameters = params
    sei.lpDirectory = None
    sei.nShow = SW_HIDE

    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err_code = ctypes.get_last_error()
        if err_code == ERROR_CANCELLED:
            raise ElevationCancelledError("Administrator permission request was cancelled (UAC).", hresult=err_code)
        raise WindowsProviderError(f"Unable to request administrator privileges (WinError {err_code}).", hresult=err_code)

    h_proc = sei.hProcess
    if h_proc:
        kernel32.CloseHandle(h_proc)
