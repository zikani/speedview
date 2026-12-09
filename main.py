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

_DISPLAY_PROCS = []


def _is_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.05)
        return sock.connect_ex(('127.0.0.1', port)) == 0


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
    """Only enable embedded noVNC/Xvfb bridge during un-packaged AI Studio source dev runs."""
    if getattr(sys, "frozen", False):
        return False
    if os.environ.get("SPEEDVIEW_DISABLE_DEV_VNC") == "1":
        return False
    port_str = os.environ.get("PORT", "").strip()
    return port_str.isdigit()


def _ensure_dev_preview_dependencies(port: int) -> None:
    """
    If a container rootfs reset wiped system Qt5/VNC packages during an AI Studio dev preview run,
    hold `port` open with a status page while reinstalling runtime/display packages automatically.
    """
    if not _is_dev_preview_enabled() or platform.system() != "Linux":
        return

    import importlib.util

    required_mods = ("PyQt5.QtSvg", "psutil", "requests", "packaging", "cryptography")
    required_bins = ("Xvfb", "x11vnc", "websockify")
    missing_mod = any(importlib.util.find_spec(m) is None for m in required_mods)
    missing_bin = not all(shutil.which(cmd) for cmd in required_bins) or not os.path.isdir("/usr/share/novnc")
    if not missing_mod and not missing_bin:
        return

    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0 or not shutil.which("apt-get"):
        return

    import http.server
    import socketserver
    import threading

    loading_html = (
        b"<!doctype html><html><head><meta charset='utf-8'>"
        b"<meta http-equiv='refresh' content='3'><title>SpeedView</title>"
        b"<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
        b"background:#0b1220;color:#e2ecff;font-family:Inter,Segoe UI,sans-serif}"
        b"div{text-align:center}h2{color:#22d3ee;margin-bottom:8px}</style></head>"
        b"<body><div><h2>SpeedView Desktop</h2>"
        b"<p>Preparing Qt5 &amp; virtual display environment...</p></div></body></html>"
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
        if not _is_port_open(port):
            httpd = _LoaderServer(("0.0.0.0", port), _LoaderHandler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

        logging.info("Installing missing SpeedView dev display & Python packages...")
        apt_env = os.environ.copy()
        apt_env["DEBIAN_FRONTEND"] = "noninteractive"
        subprocess.run(["apt-get", "update", "-qq"], env=apt_env, check=False)
        subprocess.run(
            [
                "apt-get",
                "install",
                "-y",
                "-qq",
                "--no-install-recommends",
                "-o",
                "Dpkg::Options::=--force-confold",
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
            check=False,
        )
        req_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
        if os.path.isfile(req_file) and shutil.which("pip3"):
            if not os.path.isfile("/etc/pip.conf"):
                with open("/etc/pip.conf", "w", encoding="utf-8") as f:
                    f.write("[global]\nbreak-system-packages = true\n")
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-q", "-r", req_file],
                check=False,
            )
    except Exception as exc:
        logging.warning("Dev preview package bootstrap encountered an error: %s", exc)
    finally:
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass


def _start_virtual_display_server(port: int) -> bool:
    if getattr(sys, "frozen", False):
        return False
    if _is_port_open(port):
        return False
    required_bins = ('Xvfb', 'x11vnc', 'websockify')
    if not all(shutil.which(cmd) for cmd in required_bins) or not os.path.isdir('/usr/share/novnc'):
        return False

    _cleanup_stale_x_lock('99')
    novnc_index = '/usr/share/novnc/index.html'
    try:
        needs_redirect = True
        if os.path.isfile(novnc_index):
            with open(novnc_index, 'r', encoding='utf-8', errors='ignore') as f:
                if 'vnc_lite.html?scale=true' in f.read():
                    needs_redirect = False
        if needs_redirect:
            with open(novnc_index, 'w', encoding='utf-8') as f:
                f.write(
                    '<!doctype html><html><head><meta charset="utf-8" />'
                    '<meta http-equiv="refresh" content="0; url=vnc_lite.html?scale=true" />'
                    '<title>SpeedView Desktop</title></head><body>'
                    '<script>window.location.replace("vnc_lite.html?scale=true");</script>'
                    '</body></html>'
                )
    except OSError:
        pass
    display_env = os.environ.copy()
    display_env['DISPLAY'] = ':99'
    temp_dir = tempfile.gettempdir()
    vnc_port = 5900

    try:
        # Start websockify first so PORT binds within control-plane-api's 1.5s startup window
        with open(os.path.join(temp_dir, 'websockify.log'), 'ab') as ws_log:
            websockify = subprocess.Popen(
                ['websockify', '--web=/usr/share/novnc', str(port), f'127.0.0.1:{vnc_port}'],
                stdout=ws_log,
                stderr=subprocess.STDOUT,
            )
        _DISPLAY_PROCS.append(websockify)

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
            if _is_port_open(vnc_port):
                break
            time.sleep(0.02)
        else:
            raise TimeoutError('Timed out waiting for x11vnc')

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if websockify.poll() is not None:
                raise RuntimeError('websockify exited early')
            if _is_port_open(port):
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
        logging.info('Started dev-only virtual display server on DISPLAY=:99 (loopback VNC -> noVNC port %s)', port)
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
            _ensure_dev_preview_dependencies(port)
            if _start_virtual_display_server(port):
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