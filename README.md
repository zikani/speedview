<div align="center">

<img src="docs/assets/speedview-banner.svg" alt="SpeedView Hero Banner" width="820" />

<br />
<br />

[![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![PyQt5 + QtSvg](https://img.shields.io/badge/UI-PyQt5%20%2B%20QtSvg-22D3EE?style=for-the-badge&logo=qt&logoColor=white)](https://riverbankcomputing.com/software/pyqt/)
[![CI](https://img.shields.io/github/actions/workflow/status/zikani/speedview/ci.yml?branch=main&style=for-the-badge&label=CI%20Tests)](.github/workflows/ci.yml)
[![Release Build](https://img.shields.io/github/actions/workflow/status/zikani/speedview/release.yml?style=for-the-badge&label=PyInstaller%20Release&color=8B5CF6)](.github/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-2EE6A6?style=for-the-badge)](LICENSE)

**Cross-platform desktop network monitor built with Python, PyQt5, and live hardware-accelerated SVG.**

[Features](#features) · [UI Showcase](#ui-showcase) · [Window Lifecycle](#window-lifecycle--controls) · [Installation](#installation) · [Automated Release Build](#automated-release-build-pyinstaller) · [Configuration](#configuration--storage)

</div>

---

## UI Showcase

<div align="center">
<img src="docs/assets/speedview-showcase.svg" alt="SpeedView Main Gauge, Corner Float Pill, and Data Usage Views" width="820" />
</div>

---

## Features

| Area | Capabilities |
| :--- | :--- |
| **Frameless SVG Speedometer** | Deep-navy translucent rounded card with gradient active arc (`#22D3EE → #3B82F6 → #8B5CF6`), dynamic dial scaling, Download/Upload switching, and cogwheel gear settings trigger. |
| **Real-Time TCP Latency** | Live TCP connect latency measurement (`#pingBadge`, labeled `TCP LAT` on port 53) next to the speed gauge displaying millisecond response (`ms`) with health color states (green `≤ 50 ms`, cyan `≤ 120 ms`, amber `> 120 ms`, rose `-- ms` offline). |
| **Transparent Corner Float Pill** | Ultra-compact `136×40` semi-transparent glass widget showing **only signal bars and speed**, anchored automatically in the bottom-right screen corner whenever opened, with drag support plus `+` expand and `×` close-to-tray controls. |
| **Route-Aware Interface Detection** | Automatically resolves the active default-route interface (**Ethernet**, **Wi-Fi** SSID/`2.4GHz`/`5GHz`/`6GHz`/signal%, **Virtual**, or **Loopback**) with link speed and IPv4/IPv6 addresses across Linux, Windows, and macOS, showing explicit adapter unavailability when a pinned adapter disconnects. |
| **Live File Speed Testing** | Real-time streaming download and chunked upload throughput test (`NetworkController.measure_file_speed`) against public CDN endpoints with `speedtest-cli` and `fast-cli` fallbacks and explicit partial-result reporting if upload fails. |
| **SQLite Data Usage (Estimated)** | **Estimated** per-process socket-weighted traffic attribution persisted in `data_usage.db` (`0o600`), presented in a frameless SVG window (`DAILY` / `MONTHLY`) with confirmation before `RESET` and integrated **Per-App Upload / Outbound Bandwidth Limits** via Windows-native WMI/CIM Policy-based QoS (`MSFT_NetQosPolicySettingData`) with read-back verification. |
| **Per-App Firewall Control** | Dedicated frameless **Firewall** widget (`Ctrl+Shift+F`) replacing the Float SVG button on `MainWindow`. Discovers Start Menu (`WScript.Shell` COM), uninstall registry (`winreg`), and active network executables by canonical path and creates/updates/resets only SpeedView-owned Windows Defender Firewall rules (`INetFwPolicy2` / `INetFwRules`, group `SpeedView Network Monitor`) via COM with UAC elevation and read-back verification. |
| **Modern Settings & Shortcuts** | High-contrast dark-navy Settings dialog with schema validation, interface selector (`Auto-select` or manual), OS startup sync, one-click **Create Desktop Shortcut**, units (`Mbps`, `MB/s`, `Kbps`), alerts, and HTTPS update controls. |
| **Signed GitHub Auto-Updater** | Checks trusted HTTPS GitHub Releases **once every 3 days**, merges **all released version changelogs & features**, verifies Ed25519 signatures over `SpeedView-checksums.sha256` + `SpeedView-checksums.sha256.sig` before extraction, and applies transactional swaps with automatic rollback. |
| **GUI Installer / Uninstaller (Inno Setup)** | Installs SpeedView cleanly to `C:\Program Files\SpeedView` (`onedir` layout) via Inno Setup (`SpeedView-Installer-x64.exe`) or the PyQt5 `SpeedView-Setup` wizard with install manifest checks, Desktop/Start Menu shortcuts, uninstall cleanup of SpeedView-owned firewall/QoS policies, and clean `_internal` upgrades. |
| **System Tray & Preview Isolation** | Keeps tracking continuously in the system tray (or falls back cleanly on desktop environments without a tray host), while isolating the headless noVNC preview (`scripts/dev_server.sh`) strictly to dev runs outside frozen builds. |

---

## Window Lifecycle & Controls

| Action | Resulting Behavior |
| :--- | :--- |
| **Close (`×`) on Main Window** | Hides the main speedometer and opens the **transparent corner Float widget**. |
| **Firewall (`FIREWALL`) Button** | Opens the dedicated **Firewall Control** widget without interrupting background speed monitoring. |
| **Close (`×` / `Esc`) on Firewall Widget** | Closes the Firewall window while keeping `MainWindow` and monitoring active. |
| **Close (`×` / `CLOSE` / `Esc`) on Data Usage or Network Test** | Closes the active tool window and opens the **Float widget** cleanly. |
| **Close (`×` / `Esc`) on Float Widget** | Closes Float and **minimizes to the system tray**, keeping monitoring active in the background. |
| **Minimize (`−`) on Main Window** | Minimizes directly to the **system tray**. |
| **Usage (`USAGE`) Button** | Opens the `Data Usage` SVG window with integrated **Per-App Upload Bandwidth Limits** and hides the main window cleanly. |
| **Expand (`+`) on Float Widget** | Restores and focuses the full `MainWindow` speedometer. |
| **Tray `Exit`** | Shuts down all background timers/windows and exits cleanly. |

### Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| <kbd>Ctrl</kbd> + <kbd>S</kbd> | Open **Settings** |
| <kbd>Ctrl</kbd> + <kbd>T</kbd> | Start **Network Speed Test** |
| <kbd>Ctrl</kbd> + <kbd>F</kbd> | Toggle **Floating Mode** |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>F</kbd> | Open **Application Firewall Control** |
| <kbd>Ctrl</kbd> + <kbd>U</kbd> / <kbd>Ctrl</kbd> + <kbd>H</kbd> | Open **Data Usage** (`App \| Data \| Date`) & Bandwidth Control |
| <kbd>Esc</kbd> | Close current dialog / minimize Float widget to tray |

---

## Requirements

- **Python**: `3.8+` (CI & PyInstaller builds run on **Python 3.11**)
- **Operating Systems**: Windows 10/11, Linux (X11 / XWayland), macOS
- **Runtime Packages** (`requirements.txt`): `PyQt5`, `psutil`, `requests`, `speedtest-cli`, `packaging`, `cryptography` (plus `pywin32`, `winshell` automatically gated to `win32`)
- **Build & QA Packages** (`requirements-dev.txt`): `pyinstaller`, `pyinstaller-hooks-contrib`, `Pillow`, `ruff`, `bandit`, `pip-audit`, `coverage`

On Debian/Ubuntu Linux, ensure Qt5 XCB/SVG runtime libraries are installed:
```bash
sudo apt-get update && sudo apt-get install -y --no-install-recommends \
  python3-pyqt5 python3-pyqt5.qtsvg python3-psutil python3-requests python3-packaging \
  libgl1 libxcb-xinerama0 libxkbcommon-x11-0 xvfb
```

---

## Installation

### 1. Run Installer or Prebuilt Release Packages (Recommended for End Users)
Download the latest installer or extracted bundle from the [**GitHub Releases**](https://github.com/zikani/speedview/releases) page:
- **Windows (Inno Setup Installer)**: `SpeedView-Installer-x64.exe` — installs to `C:\Program Files\SpeedView` with Desktop & Start Menu shortcuts and clean Windows Apps & Features uninstallation
- **Windows (PyQt5 Setup Wizard)**: `SpeedView-Setup.exe` — custom GUI Install / Upgrade / Uninstall wizard (`--uninstall` supported)
- **Windows (Portable `onedir` ZIP)**: `SpeedView-windows-x64.zip` (`SpeedView.exe` + `_internal/`)
- **macOS**: `SpeedView-macos.zip` (`SpeedView.app`)
- **Linux**: `SpeedView-linux-x64.zip` / `.tar.gz` / `SpeedView-linux-x64-Setup`

Verify integrity using the accompanying `.sha256` file if desired.

### 2. Run from Source

```bash
git clone https://github.com/zikani/speedview.git
cd speedview

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows:
.venv\Scripts\activate

pip install -r requirements.txt
python main.py
```

---

## Automated Release Build (PyInstaller)

SpeedView includes an automated GitHub Actions release pipeline in [`.github/workflows/release.yml`](.github/workflows/release.yml) alongside continuous integration tests in [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

### How Tag Releases Work
Whenever you push a semantic version tag matching `v*` (for example `v1.0.1`), GitHub Actions automatically:

1. **Verifies Code & Tests** on `ubuntu-latest` (under `xvfb-run`), `windows-latest`, and `macos-latest` (`QT_QPA_PLATFORM=offscreen`).
2. **Packages `onedir` App Bundles, PyQt5 Setup & Inno Setup Installer** via [`speedview.spec`](speedview.spec), [`speedview_installer.spec`](speedview_installer.spec), and [`installer/windows/speedview.iss`](installer/windows/speedview.iss):
   - Windows: `SpeedView-Installer-x64.exe`, `SpeedView-Setup.exe`, `SpeedView-windows-x64.zip` + `SpeedView-windows-x64.sha256`
   - macOS: `SpeedView-macos.zip` (`SpeedView.app`) + `SpeedView-macos.zip.sha256`
   - Linux: `SpeedView-linux-x64.zip`, `SpeedView-linux-x64.tar.gz`, `SpeedView-linux-x64-Setup` + `SpeedView-linux-x64.sha256`
3. **Publishes a GitHub Release** automatically with generated release notes and attaches all installers, `.zip` bundles, and SHA-256 checksums.

```bash
# Bump APP_VERSION & RELEASE_HISTORY in speedview/config/config.py (plus CHANGELOG.md), commit, then push a tag:
git tag v1.0.1
git push origin v1.0.1
```

You can also trigger a dry-run build manually from the GitHub **Actions → SpeedView Release Build → Run workflow** button (`workflow_dispatch`) without creating a release.

### Build Windows `onedir`, PyQt5 Setup, and Inno Setup Installer Locally

PyInstaller builds native Windows PE executables and Inno Setup 6 (`ISCC.exe`) compiles `SpeedView-Installer-x64.exe` when run on Windows (Linux/macOS cannot cross-compile native Windows installers):

```bat
:: Option 1: Double-click or run the automated Windows build script
:: Outputs dist\SpeedView\SpeedView.exe, dist\SpeedView-Setup.exe, dist\SpeedView-Installer-x64.exe (if Inno Setup 6 installed), & .zip
scripts\build_windows.bat
```

```powershell
# Option 2: PowerShell script
.\scripts\build_windows.ps1

# Option 3: Manual PyInstaller + GUI Setup build
pip install -r requirements-dev.txt
pyinstaller --noconfirm --clean speedview.spec
pyinstaller --noconfirm --clean speedview_installer.spec
```

### Local PyInstaller Build (Linux / macOS)
To package an extracted bundle and GUI Setup binary locally on Linux or macOS:

```bash
pip install -r requirements-dev.txt
pyinstaller --noconfirm --clean speedview.spec
pyinstaller --noconfirm --clean speedview_installer.spec
```

---

## Configuration & Storage

Settings persist as JSON in your OS config folder:
- **Windows**: `%APPDATA%\NetworkSpeedMeter\network_speed_meter.conf`
- **Linux / macOS**: `$XDG_CONFIG_HOME/NetworkSpeedMeter/network_speed_meter.conf` (default `~/.config/NetworkSpeedMeter/network_speed_meter.conf`)

Per-app traffic totals persist in `data_usage.db` (`0o600`), and per-application QoS bandwidth policies persist atomically in `bandwidth_policies.json` (`0o600`) in the same folder.

| Key | Default | Description |
| :--- | :--- | :--- |
| `max_speed` | `100` | Maximum Download gauge scale (Mbps) |
| `max_upload` | `50` | Maximum Upload gauge scale (Mbps) |
| `update_interval` | `1.0` | Speed sampling interval in seconds |
| `speed_unit` | `"Mbps"` | Display unit (`Mbps`, `MB/s`, `Kbps`) |
| `show_upload_speed` | `false` | Show Upload instead of Download on the primary gauge |
| `start_on_startup` | `false` | Register/unregister OS autostart (`Run` key / `.desktop` / LaunchAgent) |
| `start_minimized` | `false` | Launch directly hidden in the system tray |
| `minimize_to_tray` | `true` | Keep system tray icon active for background monitoring |
| `close_to_tray` | `true` | Keep background monitoring running when windows close |
| `auto_update` | `true` | Background check + temp `.zip` stage & helper swap on new releases |
| `last_update_check` | `0.0` | Unix timestamp of last GitHub Release check (3-day / `259200s` cooldown) |
| `enable_notifications` | `false` | Enable desktop high-speed threshold alerts (edge-triggered with hysteresis) |
| `notification_threshold` | `50` | High-speed alert threshold (Mbps) |

---

## Testing & CI

Run syntax checks and the full headless unit test suite locally:

```bash
python -m compileall -q main.py speedview tests
# Linux headless:
xvfb-run -a python -m unittest discover -s tests -v
# Windows / desktop session (unit tests):
python -m unittest discover -s tests -v
# Windows host live COM + WMI QoS integration test suite (run elevated on Pro/Enterprise):
set SPEEDVIEW_RUN_WIN_INTEGRATION=1 && python -m unittest tests/test_windows_integration.py -v
```

---

## Troubleshooting

1. **Linux headless / Wayland Qt errors**: Install `python3-pyqt5.qtsvg`, `libxcb-xinerama0`, `libxkbcommon-x11-0`, and `libgl1`, or run headless under `xvfb-run -a`.
2. **Offline or blocked speed test endpoints**: `NetworkController` tries live streaming HTTP endpoints first, then falls back cleanly to `speedtest-cli` and `fast-cli`, reporting partial results when download succeeds but upload endpoints are blocked.
3. **Estimated Data Usage attribution**: Per-process traffic totals are weighted proportionally by active TCP/UDP socket counts (`attribution_method = 'estimated_socket_count'`); inspecting other users' socket PIDs on Linux/macOS may require elevated privileges, with remaining bytes grouped safely under `System / Network`. Estimated usage is completely separate from Windows QoS enforcement.
4. **Firewall & Bandwidth Control OS Requirements (Windows 10/11 + UAC)**: Per-app Firewall rules bind directly to Windows Defender Firewall COM automation (`HNetCfg.FwPolicy2`, `INetFwRules`, `INetFwRule`) and inspect active profile/GPO states cleanly (`MpsSvc`). Per-app bandwidth throttling uses Windows-native WMI/CIM Policy-based QoS (`ROOT\StandardCimv2\MSFT_NetQosPolicySettingData` with `ThrottleRateAction` bytes/sec), requiring Windows Pro/Enterprise/Education (`EditionID` check) and the `Psched` (`pacer.sys`) packet scheduler; it enforces **Upload / Outbound traffic only** (Download / Inbound throttling is unsupported without a kernel driver). Modifying OS policies as a standard user launches SpeedView's controlled elevated COM helper (`--elevated-op`) via `ShellExecuteExW("runas")`; non-Windows systems clearly report these controls as unavailable.
5. **Remote browser dev preview**: Headless preview tooling (`scripts/dev_server.sh`) runs `x11vnc` bound strictly to `127.0.0.1:5900` behind `websockify` and is never launched inside packaged `PyInstaller` builds.

---

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE).