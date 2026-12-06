# SpeedView Release & Auto-Updater Guide

This document explains how SpeedView packages cross-platform installers (`Program Files\SpeedView` `onedir` layout + Inno Setup `SpeedView-Installer-x64.exe` / `SpeedView-Setup.exe`) and how the built-in background auto-updater downloads, cryptographically verifies, stages, transactionally swaps, and restarts updates across Windows, macOS, and Linux.

---

## How the Auto-Updater Works

Because an active desktop application cannot reliably overwrite its own open binary or shared `_internal/` libraries while running, SpeedView uses an **`onedir` `Program Files\SpeedView` layout + 3-day rate-limited HTTPS GitHub Releases check + Ed25519 signature verification + quota-bounded `.zip` staging + transactional swap-and-rollback** flow (`speedview/update/updater.py`).

### Why Extracted `Program Files\SpeedView` (`onedir`) Replaces Standalone `.exe`
- **No manual download-and-delete step**: Replacing `C:\Program Files\SpeedView\` (both `SpeedView.exe` and `_internal\`) updates the existing installation cleanly in place.
- **Inno Setup + GUI Installer/Uninstaller**: Users install once with `SpeedView-Installer-x64.exe` (with `[InstallDelete]` `_internal` cleanup) or `SpeedView-Setup.exe` (which verifies protected path exclusions and `.speedview-manifest.json`), get Desktop and Start Menu shortcuts, and uninstall cleanly from Windows **Apps & Features**.

### End-to-End Signed Update Flow

```text
App Startup / 6h Timer
   │
   ▼  (Is auto_update=true AND >= 3 days since last_update_check?)
Trusted HTTPS GitHub Releases API (/releases/latest + /releases?per_page=30)
   │  (Every hop/redirect validated against TRUSTED_UPDATE_HOSTS)
   ├──► Caches release changelogs & features in releases_cache.json
   │    (About & Update dialogs always list ALL released versions)
   │
   ▼  (Newer semver tag found? Pick OS-matching onedir .zip asset)
Download .zip ──► Isolated Temp Staging Folder (speedview_update_*)
   │              (Download byte cap enforced; safe fixed local filename)
   ▼
Verify Ed25519 Signature on SpeedView-checksums.sha256 (.sig)
   │  (Check embedded RELEASE_SIGNING_PUBLIC_KEY_PEM + SHA-256 match BEFORE extract)
   ▼  (Quota & safety-checked extraction: ZipSlip, symlinks, duplicates, ratio caps)
Launch Detached Updater Helper (UAC elevated only if target dir requires it)
   │
   ▼
Main App Shuts Down Cleanly (timers + controllers stopped + SQLite closed)
   │
   ├──► Helper waits for PID exit (bounded timeout; aborts safely if still alive)
   ├──► Stages replacement copy, moves current install to .bak, installs new bundle
   ├──► Verifies entrypoint; rolls back to .bak cleanly on any failure
   ├──► Removes temporary staging directory only after verified swap
   └──► Restarts updated SpeedView binary / .app and cleans helper
```

### 1. Signed Release Checksum Manifest (Ed25519)
- Each GitHub release publishes consolidated `SpeedView-checksums.sha256` alongside `SpeedView-checksums.sha256.sig` signed with the CI `RELEASE_SIGNING_PRIVATE_KEY` secret and verified against `RELEASE_SIGNING_PUBLIC_KEY_PEM` before release publication and before any client extraction.
- Clients fail closed when signatures or manifests are missing, invalid, or mismatched.

### 2. Three-Day Check Cooldown & Release History Cache
- **Cooldown Constant**: `UPDATE_CHECK_INTERVAL_SECONDS = 259200` (3 days) in `speedview/config/config.py`.
- **Persisted State**: `auto_update` (`true` by default) and `last_update_check` (Unix timestamp) are stored in `network_speed_meter.conf` (`0o600`, written atomically).
- **All-Version Changelogs**: Live `/releases` payloads are merged with built-in `RELEASE_HISTORY` and cached in `releases_cache.json`.
- **Manual Override**: Clicking **Updates** in Settings or About passes `force=True` to check immediately.

### 3. Platform-Matched Release Asset Selection
| Operating System | Primary `.zip` Asset | Installer / Fallback Assets |
| :--- | :--- | :--- |
| **Windows** (`Windows`) | `*win*.zip` (`SpeedView-windows-x64.zip` `onedir`) | `SpeedView-Installer-x64.exe`, `SpeedView-Setup.exe` |
| **macOS** (`Darwin`) | `*mac*` / `*darwin*` / `*osx*.zip` (`SpeedView-macos.zip`) | `.tar.gz`, `.dmg` |
| **Linux** (`Linux`) | `*linux*.zip` (`SpeedView-linux-x64.zip` `onedir`) | `.tar.gz`, `SpeedView-linux-x64-Setup` |

---

## Publishing a New Release

1. Ensure `RELEASE_SIGNING_PUBLIC_KEY_PEM` in `speedview/config/config.py` matches the Ed25519 `RELEASE_SIGNING_PRIVATE_KEY` GitHub Actions secret.
2. Update `APP_VERSION` and prepend the new release entry to `RELEASE_HISTORY` in `speedview/config/config.py` (plus `CHANGELOG.md`).
3. Verify everything passes locally:
   ```bash
   python -m compileall -q main.py installer.py speedview tests
   xvfb-run -a python -m unittest discover -s tests -v
   ```
4. Commit your changes, create a version tag, and push:
   ```bash
   git tag v1.0.9
   git push origin v1.0.9
   ```
5. GitHub Actions (`.github/workflows/release.yml`) builds, smoke-tests, generates & signs `SpeedView-checksums.sha256` + `SpeedView-checksums.sha256.sig`, and publishes:
   - **Windows**: `SpeedView-Installer-x64.exe` (Inno Setup 6 GUI Installer), `SpeedView-Setup.exe` (PyQt5 Setup Wizard), `SpeedView-windows-x64.zip` (`onedir`), `SpeedView-windows-x64.sha256`
   - **macOS**: `SpeedView-macos.zip`, `SpeedView-macos.zip.sha256`
   - **Linux**: `SpeedView-linux-x64.zip`, `SpeedView-linux-x64.tar.gz`, `SpeedView-linux-x64-Setup`, `SpeedView-linux-x64.sha256`
   - **Signed Consolidated Checksums**: `SpeedView-checksums.sha256`, `SpeedView-checksums.sha256.sig`

To build locally on Windows, run `scripts\build_windows.bat` or `.\scripts\build_windows.ps1`. See [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md) for the pre-release checklist.
