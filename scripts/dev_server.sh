#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"

PORT="${PORT:-3000}"
PIDS=()
NOVNC_WEB_DIR=""
cleanup() {
  for pid in "${PIDS[@]:-}"; do
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
  if [ -n "$NOVNC_WEB_DIR" ] && [ -d "$NOVNC_WEB_DIR" ]; then
    rm -rf "$NOVNC_WEB_DIR"
  fi
  rm -f /tmp/.X99-lock
}
trap cleanup EXIT INT TERM

if ! command -v Xvfb >/dev/null 2>&1 || ! command -v x11vnc >/dev/null 2>&1 || ! command -v websockify >/dev/null 2>&1 || ! python3 -c "import PyQt5, PyQt5.QtSvg, psutil, requests, packaging" >/dev/null 2>&1; then
  echo "Installing SpeedView Python & virtual display dependencies..."
  timeout 120 apt-get update -qq </dev/null
  DEBIAN_FRONTEND=noninteractive timeout 180 apt-get install -y -qq --no-install-recommends -o Dpkg::Options::="--force-confold" \
    python3-venv python3-pyqt5 python3-pyqt5.qtsvg python3-psutil python3-requests \
    python3-packaging speedtest-cli xvfb xauth x11vnc novnc websockify openbox </dev/null
  if [ ! -d "$APP_DIR/.venv" ]; then
    python3 -m venv --system-site-packages "$APP_DIR/.venv"
  fi
  timeout 180 "$APP_DIR/.venv/bin/python" -m pip install --no-cache-dir -q -r "$APP_DIR/requirements.txt"
fi

rm -f /tmp/.X99-lock
export DISPLAY=:99
export XDG_RUNTIME_DIR="/tmp/runtime-root"
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

Xvfb :99 -screen 0 900x700x24 >/tmp/xvfb.log 2>&1 &
PIDS+=($!)
sleep 1

openbox >/tmp/openbox.log 2>&1 &
PIDS+=($!)

x11vnc -display :99 -localhost -listen 127.0.0.1 -forever -nopw -shared -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
PIDS+=($!)
sleep 0.5

NOVNC_WEB_DIR="$(mktemp -d /tmp/speedview_novnc_XXXXXX)"
ln -s /usr/share/novnc/* "$NOVNC_WEB_DIR"/
rm -f "$NOVNC_WEB_DIR/index.html"
cat > "$NOVNC_WEB_DIR/index.html" <<'EOF'
<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="0; url=vnc.html?autoconnect=true&resize=scale"></head><body></body></html>
EOF

websockify --web "$NOVNC_WEB_DIR" "$PORT" 127.0.0.1:5900 >/tmp/websockify.log 2>&1 &
PIDS+=($!)
sleep 0.5

SPEEDVIEW_DISABLE_DEV_VNC=1 exec python3 -u "$APP_DIR/main.py"
