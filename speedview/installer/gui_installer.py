import argparse
import base64
import json
import logging
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import psutil
from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from speedview.config.config import APP_VERSION
from speedview.config.windows import (
    INSTALL_DIR,
    apply_startup_setting,
    create_desktop_shortcut,
    create_start_menu_shortcut,
    create_uninstall_reg_key,
    remove_desktop_shortcut,
    remove_start_menu_shortcut,
    remove_uninstall_reg_key,
)
from speedview.utils.icon_utils import get_app_icon


logger = logging.getLogger(__name__)
MANIFEST_FILENAME = ".speedview-manifest.json"


class InstallerError(Exception):
    """Typed error raised on unsafe or failed installer/uninstaller operations."""


INSTALLER_QSS = """
QDialog {
    background-color: #0B1220;
    color: #F2F6FF;
    font-family: Inter, 'Segoe UI', Roboto, Arial, sans-serif;
    font-size: 13px;
}
QFrame#installerHeader, QFrame#installerCard {
    background-color: #111B2E;
    border: 1px solid #1E2E4A;
    border-radius: 12px;
}
QLabel#titleLabel {
    color: #F2F6FF;
    font-size: 18px;
    font-weight: 700;
}
QLabel#subtitleLabel {
    color: #22D3EE;
    font-size: 12px;
    font-weight: 600;
}
QLabel#sectionHeading {
    color: #22D3EE;
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.5px;
}
QLabel {
    color: #CBD5F5;
    background: transparent;
}
QLineEdit {
    background-color: #080E1A;
    color: #F2F6FF;
    border: 1px solid #243656;
    border-radius: 8px;
    padding: 7px 10px;
}
QLineEdit:focus {
    border-color: #22D3EE;
}
QCheckBox {
    color: #E2ECFF;
    spacing: 8px;
    background: transparent;
}
QCheckBox::indicator {
    width: 17px;
    height: 17px;
    border-radius: 5px;
    border: 1.5px solid #334A70;
    background-color: #080E1A;
}
QCheckBox::indicator:checked {
    background-color: #22D3EE;
    border-color: #22D3EE;
}
QProgressBar {
    background-color: #080E1A;
    border: 1px solid #243656;
    border-radius: 6px;
    text-align: center;
    color: #F2F6FF;
    min-height: 18px;
}
QProgressBar::chunk {
    background-color: #22D3EE;
    border-radius: 5px;
}
QPushButton {
    background-color: #16233B;
    color: #E2ECFF;
    border: 1px solid #283C61;
    border-radius: 8px;
    padding: 8px 14px;
    font-weight: 600;
    font-size: 12px;
}
QPushButton:hover {
    background-color: #1E2F4E;
    border-color: #22D3EE;
    color: #FFFFFF;
}
QPushButton#primaryBtn {
    background-color: #2563EB;
    color: #FFFFFF;
    border: 1px solid #3B82F6;
    font-weight: 700;
}
QPushButton#primaryBtn:hover {
    background-color: #3B82F6;
}
QPushButton#dangerBtn {
    background-color: #7F1D1D;
    color: #FEE2E2;
    border: 1px solid #EF4444;
    font-weight: 700;
}
QPushButton#dangerBtn:hover {
    background-color: #991B1B;
}
"""


def _path_is_within(child_path, parent_path):
    """Return True if child_path resolves inside or equal to parent_path."""
    try:
        real_child = os.path.realpath(os.path.abspath(child_path))
        real_parent = os.path.realpath(os.path.abspath(parent_path))
        return os.path.commonpath([real_child, real_parent]) == real_parent
    except (ValueError, OSError):
        return False


def _is_forbidden_root_path(path):
    """Reject filesystem roots, user profile/home directories, and OS-level parent folders."""
    real = os.path.realpath(os.path.abspath(path))
    norm = os.path.normcase(real)

    # Filesystem root (/, C:\)
    drive, tail = os.path.splitdrive(real)
    if real == os.path.dirname(real) or tail in ("", os.sep, "/"):
        return True

    # Home / user root
    home_dir = os.path.realpath(os.path.expanduser("~"))
    if norm == os.path.normcase(home_dir):
        return True

    # Common system parent roots
    forbidden = {
        "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib64",
        "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys",
        "/usr", "/usr/local", "/var", "/Applications", "/Users",
        "/Library", "/System",
    }
    forbidden.add(os.path.realpath(tempfile.gettempdir()))
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMROOT", "WINDIR", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "PROGRAMDATA"):
        val = os.getenv(env_key)
        if val:
            forbidden.add(os.path.realpath(os.path.abspath(val)))

    forbidden_norm = {os.path.normcase(os.path.realpath(p)) for p in forbidden}
    return norm in forbidden_norm


def validate_install_target(install_dir):
    if not install_dir or not isinstance(install_dir, str) or not install_dir.strip():
        raise InstallerError("Installation directory cannot be empty.")
    canonical = os.path.realpath(os.path.abspath(install_dir.strip()))
    if _is_forbidden_root_path(canonical):
        raise InstallerError(f"Refusing to install directly into protected system/root path: {canonical}")
    return canonical


def validate_uninstall_target(install_dir):
    if not install_dir or not isinstance(install_dir, str) or not install_dir.strip():
        raise InstallerError("Uninstall directory cannot be empty.")
    canonical = os.path.realpath(os.path.abspath(install_dir.strip()))
    if _is_forbidden_root_path(canonical):
        raise InstallerError(f"Refusing to uninstall protected system or root path: {canonical}")
    if not os.path.isdir(canonical):
        raise InstallerError(f"Target directory does not exist: {canonical}")
    if not InstallerCore.has_install_marker(canonical):
        raise InstallerError(
            f"Target directory does not appear to contain a valid SpeedView installation: {canonical}"
        )
    return canonical


class InstallerCore:
    """Cross-platform transactional SpeedView installer/uninstaller engine."""

    def __init__(self, payload_dir=None):
        self.payload_dir = os.path.abspath(payload_dir) if payload_dir else self.resolve_payload_dir()

    @staticmethod
    def resolve_payload_dir():
        """Locate bundled SpeedView onedir payload or local dist/SpeedView directory."""
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            bundled = os.path.join(meipass, "payload")
            if os.path.isdir(bundled) and os.listdir(bundled):
                return bundled

        if getattr(sys, "frozen", False):
            exe_dir = os.path.dirname(os.path.abspath(sys.executable))
            sibling_payload = os.path.join(exe_dir, "payload")
            if os.path.isdir(sibling_payload) and os.listdir(sibling_payload):
                return sibling_payload
            return exe_dir

        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        dist_onedir = os.path.join(project_root, "dist", "SpeedView")
        if os.path.isdir(dist_onedir) and os.listdir(dist_onedir):
            return dist_onedir
        return project_root

    @staticmethod
    def find_installed_binary(install_dir):
        """Return installed launcher binary path if present inside install_dir."""
        for candidate in ("SpeedView.exe", "SpeedView", "SpeedView-linux-x64"):
            full = os.path.join(install_dir, candidate)
            if os.path.isfile(full):
                return full
        main_py = os.path.join(install_dir, "main.py")
        pkg_init = os.path.join(install_dir, "speedview", "__init__.py")
        if os.path.isfile(main_py) and os.path.isfile(pkg_init):
            return main_py
        return None

    @staticmethod
    def has_install_marker(install_dir):
        """Return True if install_dir contains a SpeedView manifest marker or verified SpeedView entrypoint."""
        if not install_dir or not os.path.isdir(install_dir):
            return False
        manifest_path = os.path.join(install_dir, MANIFEST_FILENAME)
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("app") == "SpeedView":
                    return True
            except Exception:
                pass
        return InstallerCore.find_installed_binary(install_dir) is not None

    @staticmethod
    def is_installed(install_dir):
        return InstallerCore.has_install_marker(install_dir)

    @staticmethod
    def validate_install_target(install_dir):
        return validate_install_target(install_dir)

    @staticmethod
    def validate_uninstall_target(install_dir):
        return validate_uninstall_target(install_dir)

    @staticmethod
    def _process_belongs_to_dir(proc_info, canonical_install_dir):
        """Return True only if the process executable or script lives inside canonical_install_dir."""
        exe = proc_info.get("exe")
        if exe and _path_is_within(exe, canonical_install_dir):
            return True
        cmdline = proc_info.get("cmdline") or []
        for arg in cmdline[:2]:
            if arg and os.path.isabs(arg) and _path_is_within(arg, canonical_install_dir):
                return True
        return False

    @staticmethod
    def _stop_running_app(install_dir=None, timeout=4.0):
        """Terminate only running SpeedView processes executing from install_dir."""
        if not install_dir:
            return []
        canonical_dir = os.path.realpath(os.path.abspath(install_dir))
        current_pid = os.getpid()
        matched = []
        for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
            try:
                if proc.info.get("pid") == current_pid:
                    continue
                if InstallerCore._process_belongs_to_dir(proc.info, canonical_dir):
                    matched.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        for proc in matched:
            try:
                proc.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        gone, alive = psutil.wait_procs(matched, timeout=max(0.5, timeout / 2.0))
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        if alive:
            psutil.wait_procs(alive, timeout=max(0.5, timeout / 2.0))
        return [p.pid for p in matched]

    @staticmethod
    def _copy_source_tree(src_root, dest_dir):
        """Copy clean source runtime files when installing without a prebuilt dist/SpeedView payload."""
        os.makedirs(dest_dir, exist_ok=True)
        for rel in ("main.py", "CHANGELOG.md", "LICENSE", "README.md", "requirements.txt"):
            src = os.path.join(src_root, rel)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(dest_dir, rel))
        pkg_src = os.path.join(src_root, "speedview")
        if os.path.isdir(pkg_src):
            shutil.copytree(
                pkg_src,
                os.path.join(dest_dir, "speedview"),
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )

    @staticmethod
    def _stage_payload(payload_dir, stage_dir, progress_callback=None):
        """Stage payload into stage_dir cleanly so destination is never half-overwritten."""
        os.makedirs(stage_dir, exist_ok=True)
        is_source_layout = os.path.isfile(os.path.join(payload_dir, "main.py")) and not (
            os.path.isfile(os.path.join(payload_dir, "SpeedView.exe"))
            or os.path.isfile(os.path.join(payload_dir, "SpeedView"))
        )
        if is_source_layout:
            if progress_callback:
                progress_callback(45, "Copying SpeedView application package...")
            InstallerCore._copy_source_tree(payload_dir, stage_dir)
            if progress_callback:
                progress_callback(75, "Application files staged.")
            return

        entries = os.listdir(payload_dir)
        effective_src = payload_dir
        if len(entries) == 1 and os.path.isdir(os.path.join(payload_dir, entries[0])):
            inner = os.path.join(payload_dir, entries[0])
            if os.path.isfile(os.path.join(inner, "SpeedView.exe")) or os.path.isfile(os.path.join(inner, "SpeedView")):
                effective_src = inner

        all_items = []
        for root, _dirs, files in os.walk(effective_src):
            for f in files:
                src_file = os.path.join(root, f)
                rel = os.path.relpath(src_file, effective_src)
                all_items.append((src_file, os.path.join(stage_dir, rel)))

        if not all_items:
            raise InstallerError(f"Payload directory contains no installable files: {payload_dir}")

        total = len(all_items)
        for idx, (src_file, dst_file) in enumerate(all_items, start=1):
            os.makedirs(os.path.dirname(dst_file), exist_ok=True)
            shutil.copy2(src_file, dst_file)
            if platform.system() != "Windows" and os.path.basename(dst_file) in ("SpeedView", "SpeedView-linux-x64"):
                os.chmod(dst_file, os.stat(dst_file).st_mode | stat.S_IXUSR)
            if progress_callback and (idx % 10 == 0 or idx == total):
                pct = 20 + int((idx / total) * 55)
                progress_callback(pct, f"Staging files ({idx}/{total})...")

    @staticmethod
    def _write_install_manifest(target_dir):
        manifest_path = os.path.join(target_dir, MANIFEST_FILENAME)
        manifest = {
            "app": "SpeedView",
            "version": APP_VERSION,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        tmp_manifest = manifest_path + ".tmp"
        with open(tmp_manifest, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        os.replace(tmp_manifest, manifest_path)

    def install(
        self,
        install_dir=None,
        desktop_shortcut=True,
        start_menu_shortcut=True,
        start_on_startup=False,
        stop_running=True,
        progress_callback=None,
    ):
        """Transactionally install or upgrade SpeedView into install_dir with backup & rollback."""
        target_dir = self.validate_install_target(install_dir or INSTALL_DIR)
        if progress_callback:
            progress_callback(5, f"Preparing installation in {target_dir}...")

        if stop_running:
            self._stop_running_app(target_dir)

        same_dir_install = os.path.realpath(self.payload_dir) == target_dir
        if not same_dir_install:
            parent_dir = os.path.dirname(target_dir)
            os.makedirs(parent_dir, exist_ok=True)
            suffix = f"{os.getpid()}_{int(time.time())}"
            stage_dir = f"{target_dir}.staging_{suffix}"
            backup_dir = f"{target_dir}.backup_{suffix}"
            had_existing = os.path.exists(target_dir)

            try:
                self._stage_payload(self.payload_dir, stage_dir, progress_callback=progress_callback)
                if self.find_installed_binary(stage_dir) is None:
                    raise InstallerError("Staged SpeedView payload lacks a runnable application binary.")
                self._write_install_manifest(stage_dir)

                if had_existing:
                    if os.path.exists(backup_dir):
                        shutil.rmtree(backup_dir, ignore_errors=True)
                    shutil.move(target_dir, backup_dir)
                try:
                    shutil.move(stage_dir, target_dir)
                except Exception:
                    if had_existing and os.path.exists(backup_dir):
                        if os.path.exists(target_dir):
                            shutil.rmtree(target_dir, ignore_errors=True)
                        shutil.move(backup_dir, target_dir)
                    raise
                if os.path.exists(backup_dir):
                    shutil.rmtree(backup_dir, ignore_errors=True)
            except Exception:
                if os.path.exists(stage_dir):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                raise
        else:
            self._write_install_manifest(target_dir)

        # Copy self into install_dir as uninstaller when frozen as SpeedView-Setup
        uninstaller_path = None
        if getattr(sys, "frozen", False) and os.path.isfile(sys.executable):
            setup_name = "SpeedView-Setup.exe" if platform.system() == "Windows" else "SpeedView-Setup"
            dest_setup = os.path.join(target_dir, setup_name)
            try:
                if os.path.abspath(sys.executable) != os.path.abspath(dest_setup):
                    shutil.copy2(sys.executable, dest_setup)
                uninstaller_path = dest_setup
            except OSError:
                pass
        else:
            installer_script = os.path.abspath(__file__)
            uninstaller_path = os.path.join(target_dir, "installer.py")
            root_installer = os.path.abspath(os.path.join(os.path.dirname(installer_script), "..", "..", "installer.py"))
            if os.path.isfile(root_installer) and not os.path.exists(uninstaller_path):
                try:
                    shutil.copy2(root_installer, uninstaller_path)
                except OSError:
                    pass

        launched_target = self.find_installed_binary(target_dir)
        ico_candidate = os.path.join(target_dir, "_internal", "speedview", "ui", "resources", "speedview.ico")
        if not os.path.exists(ico_candidate):
            ico_candidate = os.path.join(target_dir, "speedview", "ui", "resources", "speedview.ico")
        png_candidate = os.path.join(target_dir, "_internal", "speedview", "ui", "resources", "speedview.png")
        if not os.path.exists(png_candidate):
            png_candidate = os.path.join(target_dir, "speedview", "ui", "resources", "speedview.png")
        chosen_icon = ico_candidate if platform.system() == "Windows" and os.path.exists(ico_candidate) else png_candidate
        if not os.path.exists(chosen_icon):
            chosen_icon = None

        shortcut_target = launched_target
        if launched_target and launched_target.endswith(".py"):
            shortcut_target = None

        if progress_callback:
            progress_callback(82, "Creating shortcuts and system registration...")

        if desktop_shortcut:
            create_desktop_shortcut(target_path=shortcut_target, icon_path=chosen_icon)

        if start_menu_shortcut:
            create_start_menu_shortcut(
                target_path=shortcut_target,
                icon_path=chosen_icon,
                uninstaller_path=uninstaller_path if (uninstaller_path and platform.system() == "Windows") else None,
            )

        if start_on_startup:
            apply_startup_setting(True)

        if platform.system() == "Windows":
            uninstall_cmd = f'"{uninstaller_path}" --uninstall --dir "{target_dir}"' if uninstaller_path else None
            create_uninstall_reg_key(
                install_dir=target_dir,
                uninstall_cmd=uninstall_cmd,
                icon_path=launched_target,
                version_str=APP_VERSION,
            )

        if progress_callback:
            progress_callback(100, "SpeedView installation complete!")

        return {
            "install_dir": target_dir,
            "executable": launched_target,
            "uninstaller": uninstaller_path,
        }

    def uninstall(
        self,
        install_dir=None,
        stop_running=True,
        allow_deferred_cleanup=True,
        cleanup_network_policies=True,
        progress_callback=None,
    ):
        """Safely remove validated SpeedView application folder, SpeedView-owned network policies, shortcuts, autostart, and uninstall registry entry."""
        target_dir = self.validate_uninstall_target(install_dir or INSTALL_DIR)
        if progress_callback:
            progress_callback(10, "Stopping SpeedView background process...")

        if stop_running:
            self._stop_running_app(target_dir)

        if cleanup_network_policies:
            if progress_callback:
                progress_callback(25, "Cleaning up SpeedView-owned firewall & bandwidth policies...")
            try:
                from speedview.services.firewall_service import FirewallService

                FirewallService().cleanup_all_rules()
            except Exception as exc:
                logger.warning("Skipping firewall cleanup during uninstall: %s", exc)
            try:
                from speedview.services.bandwidth_limit_service import BandwidthLimitService

                BandwidthLimitService().cleanup_all_policies()
            except Exception as exc:
                logger.warning("Skipping bandwidth policy cleanup during uninstall: %s", exc)

        if progress_callback:
            progress_callback(45, "Removing Desktop & Start Menu shortcuts...")
        remove_desktop_shortcut()
        remove_start_menu_shortcut()
        apply_startup_setting(False)
        remove_uninstall_reg_key()

        if progress_callback:
            progress_callback(70, f"Removing files from {target_dir}...")

        running_inside_target = (
            getattr(sys, "frozen", False)
            and _path_is_within(os.path.abspath(sys.executable), target_dir)
        )

        if os.path.isdir(target_dir):
            if running_inside_target and allow_deferred_cleanup:
                self._schedule_self_delete(target_dir)
            else:
                shutil.rmtree(target_dir)

        if progress_callback:
            progress_callback(100, "SpeedView uninstalled cleanly.")
        return True

    @staticmethod
    def _schedule_self_delete(target_dir):
        """Spawn a detached encoded helper to remove validated target_dir once uninstaller PID exits."""
        canonical_target = InstallerCore.validate_uninstall_target(target_dir)
        pid = os.getpid()
        if platform.system() == "Windows":
            cfg_b64 = base64.b64encode(
                json.dumps({"pid": pid, "target": canonical_target}).encode("utf-8")
            ).decode("ascii")
            ps_code = (
                "$ErrorActionPreference = 'Stop'\n"
                f"$cfg = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{cfg_b64}')) | ConvertFrom-Json\n"
                "$deadline = (Get-Date).AddSeconds(20)\n"
                "while ((Get-Date) -lt $deadline) {\n"
                "  if (-not (Get-Process -Id $cfg.pid -ErrorAction SilentlyContinue)) { break }\n"
                "  Start-Sleep -Milliseconds 200\n"
                "}\n"
                "if (Get-Process -Id $cfg.pid -ErrorAction SilentlyContinue) { exit 2 }\n"
                "if (Test-Path -LiteralPath $cfg.target) { Remove-Item -LiteralPath $cfg.target -Recurse -Force }\n"
            )
            encoded_cmd = base64.b64encode(ps_code.encode("utf-16-le")).decode("ascii")
            flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded_cmd],
                creationflags=flags,
                close_fds=True,
            )
        else:
            fd, sh_path = tempfile.mkstemp(prefix="speedview_uninstall_", suffix=".sh")
            q_dir = "'" + canonical_target.replace("'", "'\"'\"'") + "'"
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(
                    "#!/bin/sh\n"
                    f"PID={int(pid)}\n"
                    "TRIES=0\n"
                    'while kill -0 "$PID" 2>/dev/null && [ "$TRIES" -lt 100 ]; do\n'
                    "  sleep 0.2\n"
                    "  TRIES=$((TRIES + 1))\n"
                    "done\n"
                    'if kill -0 "$PID" 2>/dev/null; then exit 2; fi\n'
                    f"rm -rf {q_dir}\n"
                    'rm -f "$0"\n'
                )
            os.chmod(sh_path, 0o700)
            subprocess.Popen(
                ["/bin/sh", sh_path],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )


class InstallerWorker(QThread):
    progress = pyqtSignal(int, str)
    completed = pyqtSignal(bool, str, str)

    def __init__(self, core, mode, install_dir, desktop_shortcut, start_menu_shortcut, start_on_startup):
        super().__init__()
        self.core = core
        self.mode = mode
        self.install_dir = install_dir
        self.desktop_shortcut = desktop_shortcut
        self.start_menu_shortcut = start_menu_shortcut
        self.start_on_startup = start_on_startup

    def run(self):
        try:
            if self.mode == "uninstall":
                self.core.uninstall(
                    install_dir=self.install_dir,
                    progress_callback=lambda pct, msg: self.progress.emit(pct, msg),
                )
                self.completed.emit(True, "SpeedView has been uninstalled.", "")
            else:
                result = self.core.install(
                    install_dir=self.install_dir,
                    desktop_shortcut=self.desktop_shortcut,
                    start_menu_shortcut=self.start_menu_shortcut,
                    start_on_startup=self.start_on_startup,
                    progress_callback=lambda pct, msg: self.progress.emit(pct, msg),
                )
                exe = result.get("executable") or ""
                self.completed.emit(True, f"SpeedView v{APP_VERSION} installed successfully.", exe)
        except Exception as exc:
            self.completed.emit(False, str(exc), "")


class InstallerWindow(QDialog):
    """GUI Installer / Uninstaller Wizard for extracting SpeedView to Program Files cleanly."""

    def __init__(self, parent=None, default_dir=None, uninstall_mode=False):
        super().__init__(parent)
        self.core = InstallerCore()
        self.default_dir = default_dir or INSTALL_DIR
        self.uninstall_mode = uninstall_mode
        self.worker = None
        self.installed_exe = None
        self.init_ui()

    def init_ui(self):
        self.setWindowTitle(f"SpeedView Setup v{APP_VERSION}")
        self.setWindowIcon(get_app_icon())
        self.setMinimumSize(520, 430)
        self.resize(540, 450)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setAutoFillBackground(True)
        self.setStyleSheet(INSTALLER_QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QFrame(self)
        header.setObjectName("installerHeader")
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(14, 12, 14, 12)
        h_layout.setSpacing(12)

        icon_lbl = QLabel(self)
        icon = get_app_icon()
        if not icon.isNull():
            icon_lbl.setPixmap(icon.pixmap(48, 48))
        icon_lbl.setFixedSize(48, 48)
        h_layout.addWidget(icon_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(3)
        self.title_label = QLabel("SpeedView Setup Wizard")
        self.title_label.setObjectName("titleLabel")
        self.subtitle_label = QLabel(
            f"v{APP_VERSION}  •  Install, Upgrade, or Uninstall in Program Files"
        )
        self.subtitle_label.setObjectName("subtitleLabel")
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.subtitle_label)
        h_layout.addLayout(title_col, 1)
        layout.addWidget(header)

        card = QFrame(self)
        card.setObjectName("installerCard")
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(14, 14, 14, 14)
        c_layout.setSpacing(10)

        path_heading = QLabel("DESTINATION FOLDER")
        path_heading.setObjectName("sectionHeading")
        c_layout.addWidget(path_heading)

        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        self.path_input = QLineEdit(self.default_dir)
        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self.choose_directory)
        path_row.addWidget(self.path_input, 1)
        path_row.addWidget(self.browse_btn)
        c_layout.addLayout(path_row)

        opts_heading = QLabel("INSTALLATION OPTIONS")
        opts_heading.setObjectName("sectionHeading")
        c_layout.addWidget(opts_heading)

        self.desktop_cb = QCheckBox("Create Desktop shortcut icon")
        self.desktop_cb.setChecked(True)
        c_layout.addWidget(self.desktop_cb)

        self.startmenu_cb = QCheckBox("Create Start Menu / Applications shortcut")
        self.startmenu_cb.setChecked(True)
        c_layout.addWidget(self.startmenu_cb)

        self.autostart_cb = QCheckBox("Start SpeedView automatically on system startup")
        self.autostart_cb.setChecked(False)
        c_layout.addWidget(self.autostart_cb)

        self.launch_cb = QCheckBox("Launch SpeedView after setup completes")
        self.launch_cb.setChecked(True)
        c_layout.addWidget(self.launch_cb)

        layout.addWidget(card)

        self.status_label = QLabel(
            "Ready to uninstall SpeedView."
            if self.uninstall_mode
            else "Ready to extract and install SpeedView."
        )
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.uninstall_btn = QPushButton("Uninstall")
        self.uninstall_btn.setObjectName("dangerBtn")
        self.uninstall_btn.clicked.connect(self.start_uninstall)
        btn_row.addWidget(self.uninstall_btn)

        btn_row.addStretch(1)

        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.close_btn)

        self.install_btn = QPushButton("Install / Update")
        self.install_btn.setObjectName("primaryBtn")
        self.install_btn.clicked.connect(self.start_install)
        btn_row.addWidget(self.install_btn)

        layout.addLayout(btn_row)

        if self.uninstall_mode:
            self.title_label.setText("Uninstall SpeedView")
            self.desktop_cb.setEnabled(False)
            self.startmenu_cb.setEnabled(False)
            self.autostart_cb.setEnabled(False)
            self.launch_cb.setEnabled(False)
            self.install_btn.hide()

    def choose_directory(self):
        chosen = QFileDialog.getExistingDirectory(
            self, "Select SpeedView Install Folder", self.path_input.text().strip() or self.default_dir
        )
        if chosen:
            self.path_input.setText(chosen)

    def _set_busy(self, busy):
        self.install_btn.setEnabled(not busy)
        self.uninstall_btn.setEnabled(not busy)
        self.browse_btn.setEnabled(not busy)
        self.path_input.setEnabled(not busy)

    def start_install(self):
        raw_dir = self.path_input.text().strip() or self.default_dir
        try:
            target_dir = self.core.validate_install_target(raw_dir)
        except InstallerError as exc:
            QMessageBox.warning(self, "Invalid Destination", str(exc))
            return

        self._set_busy(True)
        self.progress_bar.setValue(0)
        self.worker = InstallerWorker(
            self.core,
            mode="install",
            install_dir=target_dir,
            desktop_shortcut=self.desktop_cb.isChecked(),
            start_menu_shortcut=self.startmenu_cb.isChecked(),
            start_on_startup=self.autostart_cb.isChecked(),
        )
        self.worker.progress.connect(self._on_progress)
        self.worker.completed.connect(self._on_finished_install)
        self.worker.start()

    def start_uninstall(self):
        raw_dir = self.path_input.text().strip() or self.default_dir
        try:
            canonical_dir = self.core.validate_uninstall_target(raw_dir)
        except InstallerError as exc:
            QMessageBox.warning(self, "Invalid Uninstall Target", str(exc))
            return

        reply = QMessageBox.question(
            self,
            "Uninstall SpeedView",
            f"Remove SpeedView and shortcuts permanently from exact directory:\n{canonical_dir}?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self._set_busy(True)
        self.progress_bar.setValue(0)
        self.worker = InstallerWorker(
            self.core,
            mode="uninstall",
            install_dir=canonical_dir,
            desktop_shortcut=False,
            start_menu_shortcut=False,
            start_on_startup=False,
        )
        self.worker.progress.connect(self._on_progress)
        self.worker.completed.connect(self._on_finished_uninstall)
        self.worker.start()

    def _on_progress(self, pct, msg):
        self.progress_bar.setValue(max(0, min(100, int(pct))))
        self.status_label.setText(msg)

    def _on_finished_install(self, ok, message, exe_path):
        self._set_busy(False)
        if ok:
            self.installed_exe = exe_path
            self.status_label.setText(message)
            QMessageBox.information(self, "Installation Complete", message)
            if self.launch_cb.isChecked() and exe_path and os.path.exists(exe_path):
                if exe_path.endswith(".py"):
                    subprocess.Popen([sys.executable, exe_path], close_fds=True)
                else:
                    subprocess.Popen([exe_path], close_fds=True)
            self.accept()
        else:
            self.status_label.setText(f"Installation error: {message}")
            QMessageBox.critical(self, "Installation Error", message)

    def _on_finished_uninstall(self, ok, message, _exe_path):
        self._set_busy(False)
        if ok:
            self.status_label.setText(message)
            QMessageBox.information(self, "Uninstall Complete", message)
            self.accept()
        else:
            self.status_label.setText(f"Uninstall error: {message}")
            QMessageBox.critical(self, "Uninstall Error", message)


def main_installer(argv=None):
    parser = argparse.ArgumentParser(description="SpeedView GUI Installer & Uninstaller")
    parser.add_argument("--uninstall", action="store_true", help="Run in uninstall mode")
    parser.add_argument("--dir", dest="install_dir", default=INSTALL_DIR, help="Target install directory")
    parser.add_argument("--silent", action="store_true", help="Run install/uninstall silently without GUI")
    args = parser.parse_args(argv)

    if args.silent:
        core = InstallerCore()
        if args.uninstall:
            core.uninstall(install_dir=args.install_dir)
        else:
            core.install(install_dir=args.install_dir)
        return 0

    app = QApplication.instance() or QApplication(sys.argv)
    app.setWindowIcon(get_app_icon())
    win = InstallerWindow(default_dir=args.install_dir, uninstall_mode=args.uninstall)
    win.show()
    return app.exec_()
