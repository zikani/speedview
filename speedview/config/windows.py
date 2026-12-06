import atexit
import base64
import json
import logging
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys

from speedview.config.config import (
    APP_VERSION,
    CONFIG_DIR as APPDATA_DIR,
    CONFIG_FILE,
    DEFAULT_UPDATE_URL as UPDATE_URL,
    UPDATE_CHECK_INTERVAL_SECONDS as UPDATE_CHECK_INTERVAL,
)

IS_WINDOWS = platform.system() == "Windows"

if IS_WINDOWS:
    import winreg
else:
    winreg = None
    try:
        import fcntl
    except ImportError:
        fcntl = None

LOG_FILE = os.path.join(APPDATA_DIR, 'app.log')
TEMP_DIR = os.path.join(APPDATA_DIR, 'temp')

# Registry settings
REG_PATH = r'Software\Microsoft\Windows\CurrentVersion\Run'
REG_AUTOSTART = 'SpeedView'

# Windows UI settings
MIN_WIDTH = 400
MIN_HEIGHT = 300
DEFAULT_WIDTH = 500
DEFAULT_HEIGHT = 500
FLOATING_WIDTH = 136
FLOATING_HEIGHT = 40

# System tray settings
TRAY_ICON_SIZE = 16
TRAY_UPDATE_INTERVAL = 1000  # milliseconds

# Installation paths
if IS_WINDOWS:
    INSTALL_DIR = os.path.join(os.getenv('PROGRAMFILES') or r'C:\Program Files', 'SpeedView')
elif platform.system() == 'Darwin':
    INSTALL_DIR = '/Applications/SpeedView.app'
else:
    INSTALL_DIR = os.path.expanduser('~/.local/share/SpeedView')
UNINSTALL_REG_PATH = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\SpeedView'

_SINGLE_INSTANCE_HANDLE = None
_SINGLE_INSTANCE_LOCK_FD = None
_SINGLE_INSTANCE_LOCK_PATH = None


def _sanitize_path_arg(value):
    text = str(value or "")
    if "\x00" in text or "\r" in text or "\n" in text:
        raise ValueError("Path or argument contains unsupported control characters")
    return text


def _escape_desktop_exec_arg(arg):
    """Quote an argument according to the FreeDesktop Desktop Entry Exec specification."""
    clean = _sanitize_path_arg(arg)
    escaped = (
        clean.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def _escape_desktop_string(value):
    """Escape general string values in a .desktop file."""
    clean = _sanitize_path_arg(value)
    return clean.replace("\\", "\\\\")


def _get_launch_command():
    """Return executable and script/arguments for launching SpeedView."""
    if getattr(sys, 'frozen', False):
        return sys.executable, []
    main_py = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'main.py'))
    return sys.executable, [main_py]


def get_desktop_shortcut_path():
    """Return the OS-appropriate desktop shortcut file path."""
    system = platform.system()
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    if system == "Windows":
        return os.path.join(desktop, "SpeedView.lnk")
    if system == "Darwin":
        return os.path.join(desktop, "SpeedView.command")
    return os.path.join(desktop, "speedview.desktop")


def _create_windows_lnk(shortcut_path, target_exe, arguments="", icon_path="", working_dir="", description="SpeedView Network Speed Meter"):
    """Create a Windows .lnk shortcut using win32com COM, or safe Base64-JSON PowerShell fallback."""
    shortcut_path = _sanitize_path_arg(shortcut_path)
    target_exe = _sanitize_path_arg(target_exe)
    arguments = _sanitize_path_arg(arguments)
    icon_path = _sanitize_path_arg(icon_path)
    working_dir = _sanitize_path_arg(working_dir)
    description = _sanitize_path_arg(description)

    os.makedirs(os.path.dirname(shortcut_path), exist_ok=True)
    try:
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        sc = shell.CreateShortcut(shortcut_path)
        sc.TargetPath = target_exe
        if arguments:
            sc.Arguments = arguments
        if working_dir:
            sc.WorkingDirectory = working_dir
        if icon_path and os.path.exists(icon_path):
            sc.IconLocation = icon_path
        sc.Description = description
        sc.save()
        return os.path.exists(shortcut_path)
    except Exception:
        payload = {
            "shortcut": shortcut_path,
            "target": target_exe,
            "arguments": arguments,
            "working_dir": working_dir,
            "description": description,
            "icon": icon_path if icon_path and os.path.exists(icon_path) else "",
        }
        payload_b64 = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
        ps_body = (
            "$ErrorActionPreference = 'Stop'\n"
            "$cfg = [System.Text.Encoding]::UTF8.GetString("
            "[System.Convert]::FromBase64String($env:SPEEDVIEW_LNK_CFG)) | ConvertFrom-Json\n"
            "$ws = New-Object -ComObject WScript.Shell\n"
            "$sc = $ws.CreateShortcut($cfg.shortcut)\n"
            "$sc.TargetPath = $cfg.target\n"
            "if ($cfg.arguments) { $sc.Arguments = $cfg.arguments }\n"
            "if ($cfg.working_dir) { $sc.WorkingDirectory = $cfg.working_dir }\n"
            "if ($cfg.description) { $sc.Description = $cfg.description }\n"
            "if ($cfg.icon) { $sc.IconLocation = $cfg.icon }\n"
            "$sc.Save()\n"
        )
        encoded_cmd = base64.b64encode(ps_body.encode("utf-16le")).decode("ascii")
        env = os.environ.copy()
        env["SPEEDVIEW_LNK_CFG"] = payload_b64
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_cmd],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return res.returncode == 0 and os.path.exists(shortcut_path)


def create_desktop_shortcut(target_path=None, icon_path=None):
    """Create a SpeedView shortcut on the user's Desktop across Windows, Linux, and macOS."""
    from speedview.utils.icon_utils import get_ico_path, get_png_icon_path

    system = platform.system()
    shortcut_path = get_desktop_shortcut_path()
    os.makedirs(os.path.dirname(shortcut_path), exist_ok=True)

    if target_path:
        exe_path = os.path.abspath(target_path)
        args = []
        work_dir = os.path.dirname(exe_path)
    else:
        exe_path, args = _get_launch_command()
        work_dir = os.path.dirname(args[0]) if args else os.path.dirname(exe_path)

    if system == "Windows":
        resolved_icon = icon_path or get_ico_path()
        arg_str = subprocess.list2cmdline(args) if args else ""
        return _create_windows_lnk(
            shortcut_path=shortcut_path,
            target_exe=exe_path,
            arguments=arg_str,
            icon_path=resolved_icon,
            working_dir=work_dir,
        )

    if system == "Darwin":
        try:
            cmd_parts = [shlex.quote(_sanitize_path_arg(p)) for p in ([exe_path] + list(args))]
            cmd = " ".join(cmd_parts)
            tmp = shortcut_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(f"#!/bin/sh\nnohup {cmd} >/dev/null 2>&1 &\n")
            os.replace(tmp, shortcut_path)
            os.chmod(shortcut_path, 0o755)
            return os.path.isfile(shortcut_path)
        except (OSError, ValueError):
            return False

    try:
        resolved_icon = icon_path or get_png_icon_path()
        exec_cmd = " ".join(_escape_desktop_exec_arg(p) for p in ([exe_path] + list(args)))
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=SpeedView\n"
            "Comment=Real-time Network Speed Meter\n"
            f"Exec={exec_cmd}\n"
            f"Icon={_escape_desktop_string(resolved_icon)}\n"
            "Terminal=false\n"
            "Categories=Network;Utility;\n"
        )
        tmp = shortcut_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, shortcut_path)
        os.chmod(shortcut_path, 0o755)
        return os.path.isfile(shortcut_path)
    except (OSError, ValueError):
        return False


def remove_desktop_shortcut():
    """Remove the SpeedView desktop shortcut if it exists."""
    shortcut_path = get_desktop_shortcut_path()
    try:
        if os.path.lexists(shortcut_path):
            os.remove(shortcut_path)
        return not os.path.lexists(shortcut_path)
    except OSError:
        return False


def create_start_menu_shortcut(target_path=None, icon_path=None, uninstaller_path=None):
    """Create Start Menu / Applications shortcut (plus optional Uninstall shortcut)."""
    from speedview.utils.icon_utils import get_ico_path, get_png_icon_path

    system = platform.system()
    if target_path:
        exe_path = os.path.abspath(target_path)
        args = []
        work_dir = os.path.dirname(exe_path)
    else:
        exe_path, args = _get_launch_command()
        work_dir = os.path.dirname(args[0]) if args else os.path.dirname(exe_path)

    if system == "Windows":
        programs_dir = os.path.join(
            os.getenv("APPDATA") or os.path.expanduser("~"),
            "Microsoft", "Windows", "Start Menu", "Programs", "SpeedView",
        )
        os.makedirs(programs_dir, exist_ok=True)
        resolved_icon = icon_path or get_ico_path()
        ok = _create_windows_lnk(
            shortcut_path=os.path.join(programs_dir, "SpeedView.lnk"),
            target_exe=exe_path,
            arguments=subprocess.list2cmdline(args) if args else "",
            icon_path=resolved_icon,
            working_dir=work_dir,
        )
        if uninstaller_path:
            _create_windows_lnk(
                shortcut_path=os.path.join(programs_dir, "Uninstall SpeedView.lnk"),
                target_exe=os.path.abspath(uninstaller_path),
                arguments="--uninstall",
                icon_path=resolved_icon,
                working_dir=work_dir,
                description="Uninstall SpeedView",
            )
        return ok

    if system == "Linux":
        try:
            apps_dir = os.path.join(
                os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                "applications",
            )
            os.makedirs(apps_dir, exist_ok=True)
            desktop_file = os.path.join(apps_dir, "speedview.desktop")
            resolved_icon = icon_path or get_png_icon_path()
            exec_cmd = " ".join(_escape_desktop_exec_arg(p) for p in ([exe_path] + list(args)))
            content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=SpeedView\n"
                "Comment=Real-time Network Speed Meter\n"
                f"Exec={exec_cmd}\n"
                f"Icon={_escape_desktop_string(resolved_icon)}\n"
                "Terminal=false\n"
                "Categories=Network;Utility;\n"
            )
            tmp = desktop_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp, desktop_file)
            os.chmod(desktop_file, 0o755)
            return os.path.isfile(desktop_file)
        except (OSError, ValueError):
            return False
    return True


def remove_start_menu_shortcut():
    """Remove Start Menu / Applications shortcuts."""
    system = platform.system()
    try:
        if system == "Windows":
            programs_dir = os.path.join(
                os.getenv("APPDATA") or os.path.expanduser("~"),
                "Microsoft", "Windows", "Start Menu", "Programs", "SpeedView",
            )
            if os.path.isdir(programs_dir):
                shutil.rmtree(programs_dir, ignore_errors=True)
        elif system == "Linux":
            apps_dir = os.path.join(
                os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                "applications",
            )
            desktop_file = os.path.join(apps_dir, "speedview.desktop")
            if os.path.lexists(desktop_file):
                os.remove(desktop_file)
        return True
    except OSError:
        return False


def apply_startup_setting(enable=True):
    """Enable or disable SpeedView automatic startup across Windows, Linux, and macOS."""
    system = platform.system()
    exe_path, args = _get_launch_command()

    if system == "Windows" and winreg is not None:
        try:
            key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_SET_VALUE)
            try:
                if enable:
                    cmd = subprocess.list2cmdline([exe_path] + list(args))
                    winreg.SetValueEx(key, REG_AUTOSTART, 0, winreg.REG_SZ, cmd)
                else:
                    try:
                        winreg.DeleteValue(key, REG_AUTOSTART)
                    except FileNotFoundError:
                        pass
            finally:
                if hasattr(winreg, "CloseKey"):
                    try:
                        winreg.CloseKey(key)
                    except Exception:
                        pass
            return True
        except Exception as e:
            logging.error("Error setting Windows autostart: %s", e)
            return False

    if system == "Darwin":
        try:
            agents_dir = os.path.expanduser("~/Library/LaunchAgents")
            plist_path = os.path.join(agents_dir, "com.speedview.app.plist")
            if enable:
                os.makedirs(agents_dir, exist_ok=True)
                plist_obj = {
                    "Label": "com.speedview.app",
                    "ProgramArguments": [_sanitize_path_arg(a) for a in ([exe_path] + list(args))],
                    "RunAtLoad": True,
                }
                tmp_path = plist_path + ".tmp"
                with open(tmp_path, "wb") as f:
                    plistlib.dump(plist_obj, f, sort_keys=True)
                os.replace(tmp_path, plist_path)
            elif os.path.exists(plist_path):
                os.remove(plist_path)
            return True
        except Exception as e:
            logging.error("Error setting macOS autostart: %s", e)
            return False

    # Linux / XDG desktop autostart
    try:
        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        if not xdg_config:
            xdg_config = os.path.expanduser("~/.config")
        autostart_dir = os.path.join(xdg_config, "autostart")
        desktop_file = os.path.join(autostart_dir, "speedview.desktop")

        if enable:
            os.makedirs(autostart_dir, exist_ok=True)
            exec_cmd = " ".join(_escape_desktop_exec_arg(p) for p in ([exe_path] + list(args)))
            desktop_content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=SpeedView\n"
                "Comment=Network Speed Meter\n"
                f"Exec={exec_cmd}\n"
                "Terminal=false\n"
                "Categories=Network;Utility;\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
            tmp_file = desktop_file + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                f.write(desktop_content)
            os.replace(tmp_file, desktop_file)
        elif os.path.lexists(desktop_file):
            os.remove(desktop_file)

        if enable:
            return os.path.isfile(desktop_file)
        return not os.path.lexists(desktop_file)
    except (OSError, ValueError) as e:
        logging.error("Error setting Linux autostart: %s", e)
        return False


def set_autostart(enable=True):
    """Set application to start on system boot."""
    return apply_startup_setting(enable)


def create_uninstall_reg_key(install_dir=None, uninstall_cmd=None, icon_path=None, version_str=APP_VERSION):
    """Create uninstall information in Windows registry (HKLM with HKCU fallback for non-admin)."""
    if not IS_WINDOWS or winreg is None:
        return False
    target_dir = install_dir or INSTALL_DIR
    uninstall_exe = uninstall_cmd or f'"{os.path.join(target_dir, "SpeedView-Setup.exe")}" --uninstall'
    display_icon = icon_path or os.path.join(target_dir, "SpeedView.exe")
    values = {
        'DisplayName': 'SpeedView - Network Speed Meter',
        'DisplayVersion': version_str,
        'Publisher': 'SpeedView',
        'UninstallString': uninstall_exe,
        'DisplayIcon': display_icon,
        'InstallLocation': target_dir,
        'NoModify': 1,
        'NoRepair': 1,
    }
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            key = winreg.CreateKeyEx(hive, UNINSTALL_REG_PATH, 0, winreg.KEY_SET_VALUE)
            try:
                for name, value in values.items():
                    if isinstance(value, str):
                        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
                    else:
                        winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)
            finally:
                if hasattr(winreg, "CloseKey"):
                    try:
                        winreg.CloseKey(key)
                    except Exception:
                        pass
            return True
        except Exception:
            continue
    return False


def remove_uninstall_reg_key():
    """Remove only SpeedView's own uninstall information key from Windows registry."""
    if not IS_WINDOWS or winreg is None:
        return False
    if not UNINSTALL_REG_PATH.endswith("\\SpeedView"):
        return False
    removed = False
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            winreg.DeleteKey(hive, UNINSTALL_REG_PATH)
            removed = True
        except FileNotFoundError:
            pass
        except Exception:
            pass
    return removed


def release_single_instance():
    """Release the held single-instance mutex or lockfile cleanly."""
    global _SINGLE_INSTANCE_HANDLE, _SINGLE_INSTANCE_LOCK_FD, _SINGLE_INSTANCE_LOCK_PATH
    if _SINGLE_INSTANCE_HANDLE is not None:
        try:
            import win32api
            win32api.CloseHandle(_SINGLE_INSTANCE_HANDLE)
        except Exception:
            pass
        _SINGLE_INSTANCE_HANDLE = None

    if _SINGLE_INSTANCE_LOCK_FD is not None:
        try:
            if fcntl is not None:
                fcntl.flock(_SINGLE_INSTANCE_LOCK_FD, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(_SINGLE_INSTANCE_LOCK_FD)
        except OSError:
            pass
        _SINGLE_INSTANCE_LOCK_FD = None
        if _SINGLE_INSTANCE_LOCK_PATH and os.path.exists(_SINGLE_INSTANCE_LOCK_PATH):
            try:
                os.unlink(_SINGLE_INSTANCE_LOCK_PATH)
            except OSError:
                pass
        _SINGLE_INSTANCE_LOCK_PATH = None


def check_single_instance(lock_path=None):
    """Ensure only one instance of SpeedView is running across Windows and POSIX."""
    global _SINGLE_INSTANCE_HANDLE, _SINGLE_INSTANCE_LOCK_FD, _SINGLE_INSTANCE_LOCK_PATH

    if IS_WINDOWS:
        try:
            import win32event
            import win32api
            import winerror
            if _SINGLE_INSTANCE_HANDLE is not None:
                return True
            mutex = win32event.CreateMutex(None, True, "NetworkSpeedMeter_Mutex")
            if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
                if mutex:
                    try:
                        win32api.CloseHandle(mutex)
                    except Exception:
                        pass
                return False
            _SINGLE_INSTANCE_HANDLE = mutex
            atexit.register(release_single_instance)
            return True
        except Exception as e:
            logging.warning("Error checking Windows single instance: %s", e)
            return True

    if _SINGLE_INSTANCE_LOCK_FD is not None:
        return True

    if lock_path is None:
        base_dir = os.environ.get("XDG_RUNTIME_DIR") or APPDATA_DIR
        lock_path = os.path.join(base_dir, "speedview.instance.lock")

    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError:
            os.close(fd)
            return False

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        _SINGLE_INSTANCE_LOCK_FD = fd
        _SINGLE_INSTANCE_LOCK_PATH = lock_path
        atexit.register(release_single_instance)
        return True
    except Exception as e:
        logging.warning("Error acquiring POSIX single-instance lock: %s", e)
        return True

