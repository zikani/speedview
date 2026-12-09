import atexit
import logging
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
import tempfile
from typing import Optional

_DISPLAY_PROCS = []
_TEMP_PREVIEW_DIRS = []
_DEV_BOOTSTRAP_STATUS = {
    "degraded": False,
    "error": None,
}
_DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 240


def _is_port_open(port: int, host: str = '127.0.0.1') -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.05)
        return sock.connect_ex((host, port)) == 0


def _cleanup_display_procs():
    for proc in reversed(_DISPLAY_PROCS):
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + 1.0
    for proc in reversed(_DISPLAY_PROCS):
        if proc.poll() is None:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
    _DISPLAY_PROCS.clear()

    for web_dir in reversed(_TEMP_PREVIEW_DIRS):
        try:
            if web_dir and os.path.isdir(web_dir):
                shutil.rmtree(web_dir, ignore_errors=True)
        except OSError:
            pass
    _TEMP_PREVIEW_DIRS.clear()


def _cleanup_stale_x_lock(display_num: str = '99'):
    temp_dir = tempfile.gettempdir()
    lock_file = os.path.join(temp_dir, f'.X{display_num}-lock')
    sock_file = os.path.join(temp_dir, '.X11-unix', f'X{display_num}')
    if os.path.exists(lock_file):
        alive = False
        try:
            with open(lock_file, 'r', encoding='utf-8') as f:
                pid_str = f.read().strip()
            if pid_str.isdigit() and os.path.exists(f'/proc/{pid_str}'):
                alive = True
        except OSError:
            pass
        if not alive:
            for path in (lock_file, sock_file):
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _is_dev_preview_enabled() -> bool:
    """Enable virtual display noVNC preview strictly for uncompiled Linux dev runs with PORT set."""
    if getattr(sys, "frozen", False):
        return False
    if os.environ.get("SPEEDVIEW_DISABLE_DEV_VNC") == "1":
        return False
    port_str = os.environ.get("PORT", "").strip()
    if not port_str.isdigit():
        return False
    port = int(port_str)
    return 1 <= port <= 65535


def _probe_module_present(mod_name: str, find_spec_fn) -> bool:
    try:
        return find_spec_fn(mod_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def probe_dev_preview_dependencies(find_spec_fn=None, which_fn=None, isdir_fn=None):
    """Safely probe parent packages before submodules so missing PyQt5 never raises."""
    import importlib.util

    find_spec_fn = find_spec_fn or importlib.util.find_spec
    which_fn = which_fn or shutil.which
    isdir_fn = isdir_fn or os.path.isdir

    missing_mods = []
    if not _probe_module_present("PyQt5", find_spec_fn):
        missing_mods.extend(["PyQt5", "PyQt5.QtSvg"])
    elif not _probe_module_present("PyQt5.QtSvg", find_spec_fn):
        missing_mods.append("PyQt5.QtSvg")

    for mod in ("psutil", "requests", "packaging", "cryptography"):
        if not _probe_module_present(mod, find_spec_fn):
            missing_mods.append(mod)

    required_bins = ("Xvfb", "x11vnc", "websockify")
    missing_bins = [cmd for cmd in required_bins if not which_fn(cmd)]
    if not isdir_fn("/usr/share/novnc"):
        missing_bins.append("/usr/share/novnc")

    return (len(missing_mods) == 0 and len(missing_bins) == 0), missing_mods, missing_bins


def _ensure_dev_preview_dependencies(
    port: int,
    *,
    run_fn=None,
    probe_fn=None,
    venv_dir: Optional[str] = None,
    command_timeout: int = _DEFAULT_SUBPROCESS_TIMEOUT_SECONDS,
) -> dict:
    """
    Probe dev preview dependencies and install missing packages inside an isolated venv
    with bounded timeouts when running in uncompiled Linux dev mode. Never mutates /etc/pip.conf.
    """
    _DEV_BOOTSTRAP_STATUS["degraded"] = False
    _DEV_BOOTSTRAP_STATUS["error"] = None

    if not _is_dev_preview_enabled() or platform.system() != "Linux":
        return {"ok": True, "degraded": False, "error": None}

    run_fn = run_fn or subprocess.run
    probe_fn = probe_fn or probe_dev_preview_dependencies

    try:
        deps_ok, missing_mods, missing_bins = probe_fn()
    except Exception as exc:
        err = f"Dependency detection failed cleanly: {exc}"
        _DEV_BOOTSTRAP_STATUS.update({"degraded": True, "error": err})
        logging.warning("%s", err)
        return {"ok": False, "degraded": True, "error": err}

    if deps_ok:
        return {"ok": True, "degraded": False, "error": None}

    if os.environ.get("SPEEDVIEW_ALLOW_DEV_BOOTSTRAP", "").strip().lower() in ("0", "false", "no"):
        err = f"Missing dev preview dependencies ({', '.join(missing_mods + missing_bins)})."
        _DEV_BOOTSTRAP_STATUS.update({"degraded": True, "error": err})
        logging.warning("%s", err)
        return {"ok": False, "degraded": True, "error": err}

    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0 or not shutil.which("apt-get"):
        err = "Root apt-get unavailable for dev dependency bootstrap."
        _DEV_BOOTSTRAP_STATUS.update({"degraded": True, "error": err})
        logging.warning("%s", err)
        return {"ok": False, "degraded": True, "error": err}

    import http.server
    import socketserver
    import threading

    loading_html = (
        b"<!doctype html><html><head><meta charset='utf-8'>"
        b"<meta http-equiv='refresh' content='3'>"
        b"<title>SpeedView</title></head>"
        b"<body style='margin:0;min-height:100vh;display:grid;place-items:center;"
        b"background:#0b1220;color:#e2ecff;font-family:sans-serif'>"
        b"<div style='text-align:center'><h2>SpeedView Desktop</h2>"
        b"<p>Installing virtual display dependencies...</p></div></body></html>"
    )

    class _LoaderHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(loading_html)))
            self.end_headers()
            self.wfile.write(loading_html)

        def log_message(self, *args):
            pass

    class _LoaderServer(socketserver.TCPServer):
        allow_reuse_address = True

    httpd = None
    try:
        if not _is_port_open(port, host="127.0.0.1"):
            httpd = _LoaderServer(("127.0.0.1", port), _LoaderHandler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

        apt_env = os.environ.copy()
        apt_env["DEBIAN_FRONTEND"] = "noninteractive"
        run_fn(["apt-get", "update", "-qq"], env=apt_env, check=True, timeout=command_timeout)
        run_fn(
            [
                "apt-get",
                "install",
                "-y",
                "-qq",
                "--no-install-recommends",
                "-o",
                "Dpkg::Options::=--force-confold",
                "python3-venv",
                "python3-pyqt5",
                "python3-pyqt5.qtsvg",
                "python3-psutil",
                "python3-requests",
                "python3-packaging",
                "python3-cryptography",
                "speedtest-cli",
                "xvfb",
                "xauth",
                "x11vnc",
                "novnc",
                "websockify",
                "openbox",
                "libgl1",
                "libxcb-xinerama0",
                "libxkbcommon-x11-0",
            ],
            env=apt_env,
            check=True,
            timeout=command_timeout,
        )

        deps_ok_after, missing_mods_after, _ = probe_fn()
        if not deps_ok_after and missing_mods_after:
            project_root = os.path.dirname(os.path.abspath(__file__))
            req_file = os.path.join(project_root, "requirements.txt")
            if os.path.isfile(req_file):
                target_venv = venv_dir or os.path.join(project_root, ".venv")
                venv_python = os.path.join(target_venv, "bin", "python")
                if not os.path.isfile(venv_python):
                    run_fn(
                        [sys.executable, "-m", "venv", "--system-site-packages", target_venv],
                        check=True,
                        timeout=command_timeout,
                    )
                run_fn(
                    [venv_python, "-m", "pip", "install", "--no-cache-dir", "-q", "-r", req_file],
                    check=True,
                    timeout=command_timeout,
                )
        return {"ok": True, "degraded": False, "error": None}
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as exc:
        err = f"Dev preview dependency bootstrap failed ({exc}); falling back to offscreen mode."
        _DEV_BOOTSTRAP_STATUS.update({"degraded": True, "error": err})
        logging.error("%s", err)
        return {"ok": False, "degraded": True, "error": err}
    finally:
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass


def _prepare_novnc_web_dir() -> str:
    source_dir = "/usr/share/novnc"
    web_dir = tempfile.mkdtemp(prefix="speedview_novnc_")
    _TEMP_PREVIEW_DIRS.append(web_dir)
    for name in os.listdir(source_dir):
        if name == "index.html":
            continue
        os.symlink(os.path.join(source_dir, name), os.path.join(web_dir, name))
    with open(os.path.join(web_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<meta http-equiv='refresh' content='0; url=vnc.html?autoconnect=true&resize=scale'>"
            "<title>SpeedView</title></head><body></body></html>"
        )
    return web_dir


def _start_virtual_display_server(port: int) -> bool:
    if not _is_dev_preview_enabled():
        return False

    if _is_port_open(port, host="127.0.0.1"):
        return False
    required_bins = ('Xvfb', 'x11vnc', 'websockify')
    if not all(shutil.which(cmd) for cmd in required_bins):
        return False
    if not os.path.isdir('/usr/share/novnc'):
        return False

    _cleanup_stale_x_lock('99')
    display_env = os.environ.copy()
    display_env['DISPLAY'] = ':99'
    temp_dir = tempfile.gettempdir()
    vnc_port = 5900

    try:
        with open(os.path.join(temp_dir, 'xvfb.log'), 'ab') as xvfb_log:
            xvfb = subprocess.Popen(
                ['Xvfb', ':99', '-screen', '0', '900x700x24'],
                stdout=xvfb_log,
                stderr=subprocess.STDOUT,
            )
        _DISPLAY_PROCS.append(xvfb)

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if xvfb.poll() is not None:
                raise RuntimeError('Xvfb exited early')
            if os.path.exists(os.path.join(temp_dir, '.X11-unix', 'X99')):
                break
            time.sleep(0.02)
        else:
            raise TimeoutError('Timed out waiting for Xvfb socket')

        if shutil.which('openbox'):
            with open(os.path.join(temp_dir, 'openbox.log'), 'ab') as ob_log:
                openbox = subprocess.Popen(
                    ['openbox'],
                    env=display_env,
                    stdout=ob_log,
                    stderr=subprocess.STDOUT,
                )
            _DISPLAY_PROCS.append(openbox)

        with open(os.path.join(temp_dir, 'x11vnc.log'), 'ab') as vnc_log:
            x11vnc = subprocess.Popen(
                [
                    'x11vnc',
                    '-display', ':99',
                    '-localhost',
                    '-listen', '127.0.0.1',
                    '-forever',
                    '-nopw',
                    '-shared',
                    '-rfbport', str(vnc_port),
                ],
                env=display_env,
                stdout=vnc_log,
                stderr=subprocess.STDOUT,
            )
        _DISPLAY_PROCS.append(x11vnc)

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if x11vnc.poll() is not None:
                raise RuntimeError('x11vnc exited early')
            if _is_port_open(vnc_port, host='127.0.0.1'):
                break
            time.sleep(0.02)
        else:
            raise TimeoutError('Timed out waiting for x11vnc')

        web_dir = _prepare_novnc_web_dir()
        with open(os.path.join(temp_dir, 'websockify.log'), 'ab') as ws_log:
            websockify = subprocess.Popen(
                [
                    'websockify',
                    '--web', web_dir,
                    str(port),
                    f'127.0.0.1:{vnc_port}',
                ],
                stdout=ws_log,
                stderr=subprocess.STDOUT,
            )
        _DISPLAY_PROCS.append(websockify)

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if websockify.poll() is not None:
                raise RuntimeError('websockify exited early')
            if _is_port_open(port, host='127.0.0.1'):
                break
            time.sleep(0.02)
        else:
            raise TimeoutError('Timed out waiting for websockify')

        atexit.register(_cleanup_display_procs)

        def _handle_sigterm(signum, frame):
            _cleanup_display_procs()
            sys.exit(0)

        signal.signal(signal.SIGTERM, _handle_sigterm)
        os.environ['DISPLAY'] = ':99'
        logging.info('Started dev preview noVNC server on port %s (Xvfb :99 -> 127.0.0.1:%s)', port, vnc_port)
        return True
    except Exception as exc:
        logging.warning('Virtual display server failed (%s); falling back to offscreen', exc)
        _cleanup_display_procs()
        return False


def _configure_headless_qt():
    if (
        platform.system() == 'Linux'
        and not os.environ.get('DISPLAY')
        and not os.environ.get('WAYLAND_DISPLAY')
        and not os.environ.get('QT_QPA_PLATFORM')
    ):
        if not os.environ.get('XDG_RUNTIME_DIR'):
            runtime_dir = os.path.join(tempfile.gettempdir(), f'runtime-{os.getuid()}')
            os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
            os.environ['XDG_RUNTIME_DIR'] = runtime_dir
        if _is_dev_preview_enabled():
            port = int(os.environ['PORT'].strip())
            boot = _ensure_dev_preview_dependencies(port)
            if boot.get("ok") and _start_virtual_display_server(port):
                return
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        logging.info('No display detected on Linux; using QT_QPA_PLATFORM=offscreen')


def check_updates_on_startup(settings=None, force=False):
    from speedview.update.updater import UpdateChecker
    from speedview.ui.update_dialog import UpdateDialog
    updater = UpdateChecker(settings=settings)
    if updater.check_for_updates(force=force):
        dialog = UpdateDialog(settings=settings, force_check=False)
        dialog.exec_()


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--elevated-op':
        from speedview.platform.windows.elevated_helper import run_elevated_request_file

        sys.exit(run_elevated_request_file(sys.argv[2]))

    if len(sys.argv) >= 2 and sys.argv[1] == '--windivert-engine':
        from speedview.platform.windows.windivert_engine import run_engine

        sys.exit(run_engine())

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        logging.info('Starting SpeedView application')
        from speedview.config.windows import check_single_instance

        if os.environ.get('SPEEDVIEW_ALLOW_MULTI_INSTANCE') != '1' and not check_single_instance():
            logging.info('Another instance of SpeedView is already running; exiting.')
            sys.exit(0)

        _configure_headless_qt()

        from PyQt5.QtWidgets import QApplication
        from speedview.app import NetworkSpeedMeter
        from speedview.utils.icon_utils import get_app_icon

        app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
        app.setWindowIcon(get_app_icon())

        window = NetworkSpeedMeter()
        logging.info('Background auto-updater scheduled on a 3-day check interval')

        # Honor start_minimized and is_floating before showing the main window
        if not window.settings.start_minimized and not window.settings.is_floating:
            window.show()
            logging.info('Main window created and shown')
        else:
            logging.info('Main window started minimized or in floating mode')

        sys.exit(app.exec_())
    except Exception as e:
        logging.error('Exception during application startup: %s', e)
        traceback.print_exc()
        sys.exit(1)