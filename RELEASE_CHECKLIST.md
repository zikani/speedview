# SpeedView Release Checklist

## 1. Pre-Release
- [x] Update version number in `speedview/config/config.py` (`APP_VERSION`), `RELEASE_HISTORY`, and `CHANGELOG.md`
- [x] Ensure `RELEASE_SIGNING_PUBLIC_KEY_PEM` in `speedview/config/config.py` and `RELEASE_SIGNING_PRIVATE_KEY` in GitHub Actions secrets are configured before tagging releases
- [x] Ensure `README.md` and `RELEASE.md` match current telemetry (`TCP LAT` port 53, `Estimated` socket-weighted Data Usage, signed updater, dev-only noVNC isolation)
- [x] Ensure `LICENSE` file is present and correct
- [x] Check `requirements.txt` (runtime + `cryptography`, Windows markers gated to `win32`) and `requirements-dev.txt` (PyInstaller, Pillow, ruff, bandit, pip-audit, coverage)

## 2. Functionality & Branding
- [x] Application launches without error on Linux (`Xvfb` / desktop) and guards Windows-only modules (`winreg`, `win32*`, `winshell`)
- [x] Packaged (`sys.frozen`) builds never launch dev VNC/noVNC processes (`scripts/dev_server.sh` binds `x11vnc` to `127.0.0.1` only)
- [x] Main app icon (`speedview.ico`, `speedview.png`, `speedview.icns`, `speedview_icon.svg`) applied across `QApplication`, `MainWindow`, dialogs, executables, Inno Setup, and shortcuts
- [x] One-click **Create Desktop Shortcut** button in Settings + automatic Desktop / Start Menu shortcuts during GUI & Inno Setup installation
- [x] Main frameless SVG speedometer displays real-time monotonic throughput, cogwheel gear settings button, `FIREWALL` button (replacing visible `FLOAT` button while preserving `Ctrl+F` / Float mode), and live TCP latency (`#pingBadge`, `TCP LAT`)
- [x] Application Firewall widget (`Ctrl+Shift+F`) discovers desktop apps by canonical executable path and manages only SpeedView-owned Windows Defender Firewall rules via COM (`INetFwPolicy2` / `INetFwRules`, `Allow`, `Disable` block rule, `Reset`) with UAC elevation, read-back verification, and precedence notices
- [x] About & Update dialogs always show features and changelogs across **all released versions**
- [x] System tray integration works (`Show`, `Float Mode`, `Firewall`, `Data Usage`, `Settings`, `Test Network`, `Exit`) with `close_to_tray` support and tray-unavailable UI fallback
- [x] Settings dialog enforces validation, schema migration, atomic `0o600` persistence, and OS `start_on_startup` sync
- [x] Transparent compact corner Float widget (`136x40`) shows signal + speed only and anchors in the bottom-right corner on popup
- [x] Closing Main / Data Usage / Network Test opens Float gadget when `close_to_tray` is active; closing Float minimizes to tray in background; closing Firewall leaves monitoring open
- [x] Live HTTP test-file speed test streams real-time download & upload metrics (`measure_file_speed`) with partial-result reporting if upload fails
- [x] Data Usage SVG window opens and displays **Estimated** `App | Data | Date` for Daily and Monthly views backed by SQLite (`0o600`, `RESET` confirmation prompt) alongside **Upload / Outbound** per-app WMI/CIM Policy-based QoS throttling (`MSFT_NetQosPolicySettingData`, explicitly marking Home editions and Download/Inbound unsupported)

## 3. Error & Security Handling
- [x] App handles disconnected interfaces, offline endpoints, and failed speed tests without aggregate metric misattribution or UI freezes
- [x] Background GitHub Release updater enforces HTTPS + trusted host allowlists, per-hop redirect validation, Ed25519 signature + SHA-256 verification before extraction, ZIP quota guards, and transactional swap with `.bak` rollback
- [x] GUI Installer/Uninstaller validates paths against root/system directories, terminates only install-directory processes, cleans up SpeedView-owned firewall/QoS policies on uninstall, and writes `.speedview-manifest.json`
- [x] Single-instance OS lock prevents duplicate background daemons (`check_single_instance` / `release_single_instance`)

## 4. Persistence
- [x] Settings persist across sessions atomically in `network_speed_meter.conf` (`0o600`)
- [x] Release history persists offline in `releases_cache.json`
- [x] Daily and monthly traffic data persists in `data_usage.db` (`0o600`, schema v2) and QoS bandwidth policies persist atomically in `bandwidth_policies.json` (`0o600`)

## 5. Testing & CI
- [x] Bytecode check (`python -m compileall -q main.py installer.py speedview tests`) passes cleanly
- [x] Modular unit test suites under `tests/` pass (`xvfb-run -a python -m unittest discover -s tests -v`), with gated live Windows COM/WMI verification in `tests/test_windows_integration.py`
- [x] GitHub Actions CI workflow (`.github/workflows/ci.yml`) pins SHAs and covers Ubuntu (`ruff`, `bandit`, `pip-audit`, `coverage`), Windows, and macOS

## 6. Packaging & Release
- [x] Shared `speedview.spec` (`onedir`) + `speedview_installer.spec` (`SpeedView-Setup`) + `installer/windows/speedview.iss` (Inno Setup 6 with `[InstallDelete]` `_internal` cleanup) + Windows build scripts (`scripts/build_windows.bat`, `scripts/build_windows.ps1`)
- [x] Automated PyInstaller + Inno Setup GitHub Action (`.github/workflows/release.yml`) builds, smoke-tests, generates & signs `SpeedView-checksums.sha256` + `.sig`, and publishes releases on `v*` tags
- [ ] Configure `RELEASE_SIGNING_PRIVATE_KEY` + `RELEASE_SIGNING_PUBLIC_KEY_PEM` and push version tag (`git tag vX.Y.Z && git push origin vX.Y.Z`) to publish signed release binaries
