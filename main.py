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
_OFFSCREEN_PREVIEW_SERVERS = []
_DEV_BOOTSTRAP_STATUS = {
    "degraded": False,
    "error": None,
}
_DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 240


def _activate_project_venv(project_root: Optional[str] = None) -> bool:
    """Add project-local .venv site-packages to sys.path for uncompiled runs."""
    if getattr(sys, "frozen", False):
        return False
    import glob
    import importlib
    import site

    root = project_root or os.path.dirname(os.path.abspath(__file__))
    venv_dir = os.path.join(root, ".venv")
    if not os.path.isdir(venv_dir):
        return False

    candidates = []
    if platform.system() == "Windows":
        candidates.append(os.path.join(venv_dir, "Lib", "site-packages"))
    else:
        py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
        candidates.append(os.path.join(venv_dir, "lib", py_ver, "site-packages"))
        candidates.extend(sorted(glob.glob(os.path.join(venv_dir, "lib", "python*", "site-packages"))))

    added = False
    for sp_dir in candidates:
        if os.path.isdir(sp_dir) and sp_dir not in sys.path:
            site.addsitedir(sp_dir)
            added = True
    if added:
        importlib.invalidate_caches()
    return added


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

    for srv in reversed(_OFFSCREEN_PREVIEW_SERVERS):
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
    _OFFSCREEN_PREVIEW_SERVERS.clear()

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
    has_root_apt = geteuid is not None and geteuid() == 0 and bool(shutil.which("apt-get"))

    if not has_root_apt and not missing_mods:
        # Python dependencies are already available; virtual display binaries require root apt-get,
        # so dev preview cleanly uses the embedded offscreen Qt HTTP preview instead.
        return {"ok": True, "degraded": False, "error": None}

    import http.client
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
        b"<p>Installing SpeedView dependencies...</p></div></body></html>"
    )

    class _LoaderHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(loading_html)))
            self.end_headers()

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
    tmp_get_pip = None
    try:
        if not _is_port_open(port, host="127.0.0.1"):
            httpd = _LoaderServer(("127.0.0.1", port), _LoaderHandler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

        if has_root_apt:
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
                    venv_cmd = [sys.executable, "-m", "venv", "--system-site-packages", target_venv]
                    if not has_root_apt:
                        venv_cmd = [sys.executable, "-m", "venv", "--without-pip", "--system-site-packages", target_venv]
                    run_fn(venv_cmd, check=True, timeout=command_timeout)

                check_pip = run_fn(
                    [venv_python, "-m", "pip", "--version"],
                    check=False,
                    timeout=min(15, command_timeout),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if getattr(check_pip, "returncode", 1) != 0:
                    fd, tmp_get_pip = tempfile.mkstemp(prefix="speedview_get_pip_", suffix=".py")
                    os.close(fd)
                    dl_timeout = min(30, max(5, command_timeout))
                    conn = http.client.HTTPSConnection("bootstrap.pypa.io", timeout=dl_timeout)
                    try:
                        conn.request("GET", "/get-pip.py")
                        resp = conn.getresponse()
                        if resp.status != 200:
                            raise OSError(f"HTTP {resp.status} fetching get-pip.py")
                        with open(tmp_get_pip, "wb") as gp_f:
                            gp_f.write(resp.read())
                    finally:
                        conn.close()
                    run_fn([venv_python, tmp_get_pip, "-q"], check=True, timeout=command_timeout)

                run_fn(
                    [venv_python, "-m", "pip", "install", "--no-cache-dir", "-q", "-r", req_file],
                    check=True,
                    timeout=command_timeout,
                )
                _activate_project_venv(project_root)
        return {"ok": True, "degraded": False, "error": None}
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, http.client.HTTPException, OSError) as exc:
        err = f"Dev preview dependency bootstrap failed ({exc}); falling back to offscreen mode."
        _DEV_BOOTSTRAP_STATUS.update({"degraded": True, "error": err})
        logging.error("%s", err)
        return {"ok": False, "degraded": True, "error": err}
    finally:
        if tmp_get_pip and os.path.exists(tmp_get_pip):
            try:
                os.unlink(tmp_get_pip)
            except OSError:
                pass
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


def _can_start_virtual_display() -> bool:
    return all(shutil.which(cmd) for cmd in ('Xvfb', 'x11vnc', 'websockify')) and os.path.isdir('/usr/share/novnc')


def _needs_linux_headless_preview() -> bool:
    return (
        platform.system() == 'Linux'
        and not os.environ.get('DISPLAY')
        and not os.environ.get('WAYLAND_DISPLAY')
        and not os.environ.get('QT_QPA_PLATFORM')
        and _is_dev_preview_enabled()
    )


def _stop_offscreen_preview_server(preview_handle):
    if not preview_handle:
        return
    srv = preview_handle.get("server")
    if srv is None:
        return
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass
    try:
        _OFFSCREEN_PREVIEW_SERVERS.remove(srv)
    except ValueError:
        pass


def _configure_headless_qt(preview_handle=None):
    if (
        platform.system() == 'Linux'
        and not os.environ.get('DISPLAY')
        and not os.environ.get('WAYLAND_DISPLAY')
        and not os.environ.get('QT_QPA_PLATFORM')
    ):
        if not os.environ.get('XDG_RUNTIME_DIR'):
            uid = os.getuid() if hasattr(os, 'getuid') else 'default'
            runtime_dir = os.path.join(tempfile.gettempdir(), f'runtime-{uid}')
            os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
            os.environ['XDG_RUNTIME_DIR'] = runtime_dir
        if _is_dev_preview_enabled():
            port = int(os.environ['PORT'].strip())
            if preview_handle is None:
                preview_handle = _start_offscreen_preview_server(port)
            boot = _ensure_dev_preview_dependencies(port)
            if boot.get("ok") and _can_start_virtual_display():
                _stop_offscreen_preview_server(preview_handle)
                if _start_virtual_display_server(port):
                    return None
                preview_handle = _start_offscreen_preview_server(port)
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        logging.info('No display detected on Linux; using QT_QPA_PLATFORM=offscreen')
    return preview_handle


def _start_offscreen_preview_server(port: int):
    """Start an embedded loopback HTTP live preview server for offscreen Qt dev runs."""
    if not _is_dev_preview_enabled():
        return None
    if _is_port_open(port, host="127.0.0.1"):
        return None

    import http.server
    import json
    import threading

    preview_html = (
        b"<!doctype html><html><head><meta charset='utf-8'>"
        b"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        b"<title>SpeedView Desktop Preview</title>"
        b"<style>"
        b"*{box-sizing:border-box}"
        b"body{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;"
        b"justify-content:center;gap:14px;background:#090f1a;color:#dce7f7;"
        b"font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}"
        b".stage{position:relative;display:inline-flex;align-items:center;justify-content:center;"
        b"border-radius:16px;padding:10px;background:#0e1726;box-shadow:0 20px 60px rgba(0,0,0,.55);"
        b"border:1px solid rgba(120,165,255,.16)}"
        b"#frame{display:block;max-width:94vw;max-height:84vh;cursor:pointer;border-radius:10px;"
        b"user-select:none;-webkit-user-drag:none}"
        b".meta{font-size:12px;color:#8aa0c2;display:flex;gap:16px;align-items:center}"
        b"button{background:#18263d;color:#dce7f7;border:1px solid rgba(120,165,255,.28);"
        b"border-radius:8px;padding:5px 12px;font-size:12px;cursor:pointer}"
        b"button:hover{background:#213453}"
        b"</style></head><body>"
        b"<div class='stage'><img id='frame' alt='SpeedView Live UI'></div>"
        b"<div class='meta'><span id='status'>Starting SpeedView...</span>"
        b"<button id='refreshBtn' type='button'>Refresh</button></div>"
        b"<script>"
        b"const img=document.getElementById('frame');"
        b"const statusEl=document.getElementById('status');"
        b"let pending=false;"
        b"function loadFrame(){"
        b"  if(pending)return;"
        b"  pending=true;"
        b"  const next=new Image();"
        b"  next.onload=()=>{img.src=next.src;statusEl.textContent='Live Qt offscreen preview ('+next.naturalWidth+'x'+next.naturalHeight+')';pending=false;};"
        b"  next.onerror=()=>{pending=false;};"
        b"  next.src='/frame.png?t='+Date.now();"
        b"}"
        b"img.addEventListener('click',(ev)=>{"
        b"  if(!img.naturalWidth||!img.naturalHeight)return;"
        b"  const r=img.getBoundingClientRect();"
        b"  const x=Math.round((ev.clientX-r.left)*(img.naturalWidth/r.width));"
        b"  const y=Math.round((ev.clientY-r.top)*(img.naturalHeight/r.height));"
        b"  fetch('/click',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({x,y})})"
        b"    .then(()=>setTimeout(loadFrame,120)).catch(()=>{});"
        b"});"
        b"document.getElementById('refreshBtn').addEventListener('click',loadFrame);"
        b"loadFrame();setInterval(loadFrame,750);"
        b"</script></body></html>"
    )

    state = {"capture": None, "click": None}

    class _PreviewServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    class _PreviewHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(preview_html)))
                self.end_headers()
                return
            if path == "/frame.png":
                capture_fn = state["capture"]
                png_bytes = capture_fn() if capture_fn is not None else b""
                if not png_bytes:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(preview_html)))
                self.end_headers()
                self.wfile.write(preview_html)
                return

            if path == "/frame.png":
                capture_fn = state["capture"]
                if capture_fn is None:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                png_bytes = capture_fn()
                if not png_bytes:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(png_bytes)))
                self.end_headers()
                self.wfile.write(png_bytes)
                return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/click":
                length = min(4096, max(0, int(self.headers.get("Content-Length", "0") or 0)))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    x = int(payload.get("x", 0))
                    y = int(payload.get("y", 0))
                except (ValueError, TypeError, AttributeError):
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                click_fn = state["click"]
                if click_fn is not None:
                    click_fn(x, y)
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    try:
        httpd = _PreviewServer(("127.0.0.1", port), _PreviewHandler)
    except OSError as exc:
        logging.warning("Offscreen preview server could not bind 127.0.0.1:%s (%s)", port, exc)
        return None

    _OFFSCREEN_PREVIEW_SERVERS.append(httpd)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    atexit.register(_cleanup_display_procs)
    logging.info("Started SpeedView offscreen live preview server on http://127.0.0.1:%s/", port)
    return {"server": httpd, "state": state}


def _attach_qt_offscreen_bridge(preview_handle, app, main_window):
    """Attach a thread-safe Qt main-thread bridge to the running offscreen HTTP preview server."""
    if not preview_handle:
        return

    import threading
    from PyQt5.QtCore import QBuffer, QEvent, QIODevice, QObject, QPoint, Qt, QTimer
    from PyQt5.QtGui import QMouseEvent

    _EVENT_TYPE = QEvent.Type(QEvent.registerEventType())

    class _DispatchEvent(QEvent):
        def __init__(self, fn):
            super().__init__(_EVENT_TYPE)
            self.fn = fn

    def _pick_target():
        modal = app.activeModalWidget()
        if modal is not None and modal.isVisible():
            return modal
        popup = app.activePopupWidget()
        if popup is not None and popup.isVisible():
            return popup
        for widget in reversed(app.topLevelWidgets()):
            if widget is not main_window and widget.isVisible() and widget.width() > 10 and widget.height() > 10:
                return widget
        if getattr(main_window, "floating_window", None) is not None and main_window.floating_window.isVisible() and not main_window.isVisible():
            return main_window.floating_window
        return main_window

    class _QtPreviewBridge(QObject):
        def customEvent(self, event):
            if event.type() == _EVENT_TYPE and callable(getattr(event, "fn", None)):
                event.fn()

    bridge = _QtPreviewBridge(app)
    main_window._offscreen_preview_bridge = bridge

    def capture_png() -> bytes:
        done = threading.Event()
        holder = [b""]

        def _do_grab():
            try:
                target = _pick_target()
                if target is not None:
                    pixmap = target.grab()
                    buf = QBuffer()
                    buf.open(QIODevice.WriteOnly)
                    pixmap.save(buf, "PNG")
                    holder[0] = bytes(buf.data())
            except Exception:
                pass
            finally:
                done.set()

        app.postEvent(bridge, _DispatchEvent(_do_grab))
        done.wait(timeout=2.0)
        return holder[0]

    def dispatch_click(x: int, y: int):
        def _do_click():
            try:
                target = _pick_target()
                if target is None:
                    return
                clamped_x = max(0, min(target.width() - 1, int(x)))
                clamped_y = max(0, min(target.height() - 1, int(y)))
                pt = QPoint(clamped_x, clamped_y)
                child = target.childAt(pt) or target
                global_pt = target.mapToGlobal(pt)
                local_pt = child.mapFromGlobal(global_pt)

                def _fire():
                    press = QMouseEvent(QEvent.MouseButtonPress, local_pt, global_pt, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
                    release = QMouseEvent(QEvent.MouseButtonRelease, local_pt, global_pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
                    app.sendEvent(child, press)
                    app.sendEvent(child, release)

                QTimer.singleShot(0, _fire)
            except Exception:
                pass

        app.postEvent(bridge, _DispatchEvent(_do_click))

    preview_handle["state"]["capture"] = capture_png
    preview_handle["state"]["click"] = dispatch_click


def check_updates_on_startup(settings=None, force=False):
    from speedview.update.updater import UpdateChecker
    from speedview.ui.update_dialog import UpdateDialog
    updater = UpdateChecker(settings=settings)
    if updater.check_for_updates(force=force):
        dialog = UpdateDialog(settings=settings, force_check=False)
        dialog.exec_()


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--elevated-op':
        _activate_project_venv()
        from speedview.platform.windows.elevated_helper import run_elevated_request_file

        sys.exit(run_elevated_request_file(sys.argv[2]))

    if len(sys.argv) >= 2 and sys.argv[1] == '--windivert-engine':
        _activate_project_venv()
        from speedview.platform.windows.windivert_engine import run_engine

        sys.exit(run_engine())

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        logging.info('Starting SpeedView application')
        _activate_project_venv()
        from speedview.config.windows import check_single_instance

        if os.environ.get('SPEEDVIEW_ALLOW_MULTI_INSTANCE') != '1' and not check_single_instance():
            logging.info('Another instance of SpeedView is already running; exiting.')
            sys.exit(0)

        preview_handle = None
        if _needs_linux_headless_preview():
            preview_handle = _start_offscreen_preview_server(int(os.environ['PORT'].strip()))

        preview_handle = _configure_headless_qt(preview_handle=preview_handle)

        if preview_handle is None and _is_dev_preview_enabled() and not _DISPLAY_PROCS:
            preview_handle = _start_offscreen_preview_server(int(os.environ['PORT'].strip()))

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

        if preview_handle is not None:
            _attach_qt_offscreen_bridge(preview_handle, app, window)

        sys.exit(app.exec_())
    except Exception as e:
        logging.error('Exception during application startup: %s', e)
        traceback.print_exc()
        sys.exit(1)