# SpeedView — Security Audit & Prioritized Remediation Plan

**Repository:** `zikani/speedview`  
**Audited ref:** `main`  
**Audited commit:** `799eba2d71ef33ccf20132fa7479fe6d82f2c52a`  
**Application version declared:** `1.0.9`  
**Prepared:** 2026-12-06

## Scope and confidence

This is a source-level review of the repository tree, Python application modules, updater, installer, packaging specifications, release workflow, and existing tests. It is not a claim that the application was executed on all supported operating systems. Findings are classified as:

- **Confirmed:** directly visible defect or unsafe behavior in the inspected implementation.
- **Conditional risk:** depends on deployment configuration, attacker-controlled release metadata, permissions, or platform behavior.
- **Needs runtime validation:** credible concern requiring a platform reproduction before assigning exploitability or final severity.

No application code was changed as part of this audit. This plan is committed on a separate branch to avoid modifying `main`.

## Executive assessment

The most urgent application issues are in the updater: it trusts remote release asset names as filesystem paths and installs packages without authenticated artifact-integrity verification. The repository also contains a development-only VNC/noVNC workflow used inside Google AI Studio. The maintainer confirmed that this workflow is accessed through an authenticated AI Studio preview URL. Accordingly, VNC is not classified here as a production application vulnerability or release blocker; it remains a development-environment boundary that must stay separate from the installed desktop application.

The updater also trusts release metadata too much. In particular, `download_update()` uses the remote release asset name as a filesystem path. A malicious absolute or parent-relative asset name can escape the temporary staging directory and overwrite a file writable by the current user. Update packages are extracted and installed without verifying the SHA-256 manifests produced by the release workflow or an authenticated signature.

Other major product-correctness issues include inaccurate per-application traffic attribution, throughput calculations based on an assumed timer interval, silent fallback from a selected adapter to aggregate traffic, weak configuration validation, and incomplete updater rollback behavior.

## Findings register

| ID | Severity | Status | File(s) | Finding |
|---|---|---|---|---|
| SV-001 | Informational / conditional dev-environment risk | Intentional development configuration; external isolation not independently verified | `scripts/dev_server.sh` | Starts no-password x11vnc for AI Studio rendering. Maintainer confirms access is through an authenticated preview URL. Not a production app vulnerability; retain the dev workflow while keeping it isolated from the installed app. |
| SV-002 | High | Confirmed path handling defect | `speedview/update/updater.py` | Remote release asset name is joined directly to the staging directory. Absolute paths and `..` components are not rejected. |
| SV-003 | High | Confirmed missing protection | `speedview/update/updater.py`; `.github/workflows/release.yml` | Release checksums are generated but the updater does not verify the downloaded artifact against an authenticated checksum/signature before extraction and installation. |
| SV-004 | High | Confirmed missing limits | `speedview/update/updater.py` | ZIP extraction and download have no explicit byte, entry-count, per-file, or compression-ratio quotas. |
| SV-005 | Medium–High | Conditional risk | `speedview/ui/settings_dialog.py`; `speedview/models/settings.py`; `speedview/update/updater.py` | Custom update URL and release-provided download URL are not restricted to trusted HTTPS origins. |
| SV-006 | High reliability / local tampering | Confirmed | `speedview/models/settings.py` | Settings loader uses `hasattr()` and `setattr()` on arbitrary JSON keys, allowing values to shadow methods and internal attributes. |
| SV-007 | Medium | Needs platform reproduction | `speedview/config/windows.py`; `speedview/installer/gui_installer.py`; `speedview/utils/win_error_handler.py` | Paths and arguments are interpolated into PowerShell and batch scripts. Quoting alone is not a safe serialization strategy. |
| SV-008 | Medium | Confirmed | `speedview/controllers/speed_controller.py` | Throughput divides byte deltas by configured interval instead of measured elapsed time. Timer delays skew reported Mbps. |
| SV-009 | Medium | Confirmed | `speedview/controllers/speed_controller.py` | Missing selected interface silently falls back to aggregate counters, so the displayed adapter and measured traffic can disagree. |
| SV-010 | Medium | Confirmed | `speedview/controllers/network_controller.py` | Connection worker resets `updating` only at normal function exit. An unexpected exception can leave checks permanently disabled. |
| SV-011 | Low–Medium | Confirmed semantic mismatch | `speedview/controllers/network_controller.py`; README | Displayed latency is TCP connection setup time to DNS port 53, not ICMP ping. Label and measurement semantics must agree. |
| SV-012 | Medium | Confirmed | `speedview/controllers/network_controller.py`; `speedview/ui/main_window.py` | Upload endpoint failure can return a normal completion tuple with upload speed 0, presenting a partial test as successful. |
| SV-013 | High product correctness | Confirmed | `speedview/models/data_usage.py` | Per-app traffic is not measured per process. Aggregate interface deltas are divided among processes in proportion to active socket counts. This is an estimate, not actual per-app usage. |
| SV-014 | Medium | Confirmed | `speedview/update/updater.py` | Update replacement merges files into the existing install, does not remove stale files, lacks a complete rollback, and proceeds after bounded process-wait loops without proving the old process exited. |
| SV-015 | Medium | Confirmed | `speedview/installer/gui_installer.py` | Windows installer stop logic kills every process named `SpeedView.exe`, not just the instance under the chosen install directory. |
| SV-016 | Medium | Confirmed | `speedview/ui/main_window.py`; `speedview/models/settings.py` | `close_to_tray` is persisted and exposed in Settings but the main-window close handler always switches to Float/tray; the setting is not honored. |
| SV-017 | Medium | Confirmed lifecycle gap | `speedview/ui/main_window.py`; controllers; `speedview/models/data_usage.py` | Shutdown stops selected timers but does not coordinate/join background workers or explicitly close the SQLite tracker. |
| SV-018 | Medium | Confirmed test gap | `tests/test_speed_controller.py`; `tests/test_main_window.py`; `tests/test_settings.py` | SpeedController test module is empty; main-window tests are smoke tests; most coverage is concentrated in one large integration-test file. |
| SV-019 | Low–Medium | Confirmed repository hygiene | `index.html`; `vite.config.ts`; `public/assets/aistudio/*`; repository tree | Web/Vite scaffold is incomplete: index references `src/main.tsx`, but the inspected tree has no `src/` or `package.json`. There are also duplicated/unused UI assets and legacy helpers. |
| SV-020 | Medium | Confirmed CI hardening gap | `.github/workflows/ci.yml`; `.github/workflows/release.yml`; `requirements.txt` | CI has no lint/security/dependency audit or coverage gate; dependency constraints are lower bounds only; release workflow grants contents-write permission at workflow scope. |

## Detailed remediation plan

### Development-environment note — Keep AI Studio VNC isolated

**Files:** `scripts/dev_server.sh`, `main.py`, README development instructions.

The maintainer confirmed that VNC is used only to render and interact with the PyQt application during Google AI Studio development, and that the desktop is reached through an authenticated AI Studio preview URL. This is an intentional development workflow, not a production SpeedView feature. Do not remove the VNC launcher merely because it uses `-nopw` inside this managed preview workflow.

1. Preserve `scripts/dev_server.sh` for the AI Studio development workflow.
2. Keep VNC/websockify startup out of the normal installed desktop application's startup path. Verify this directly in `main.py` and the packaged entrypoint.
3. Keep the VNC listener and websockify endpoint inside the development environment; do not independently publish port 5900 or the websockify port outside the authenticated preview boundary.
4. If the environment permits it without breaking preview rendering, bind the VNC listener to loopback and expose only the authenticated preview endpoint. Confirm the actual listener/proxy topology before changing bind flags.
5. Document that `-nopw` is acceptable only under the authenticated, isolated AI Studio preview boundary and must not be reused for a public or production deployment.

**Acceptance tests:** packaged/installed SpeedView does not launch x11vnc or websockify; the AI Studio development preview still renders correctly; no direct unauthenticated public listener is created for VNC.

### P0 — Harden updater path handling and artifact trust

**Files:** `speedview/update/updater.py`, `speedview/config/config.py`, `speedview/models/settings.py`, `speedview/ui/settings_dialog.py`, `.github/workflows/release.yml`.

1. Never use a remote asset name as a path. Generate a local fixed filename from a validated platform/extension or accept only a basename matching a strict allowlist.
2. Reject absolute paths, separators, drive prefixes, `.`, `..`, NULs, and unexpected extensions.
3. Resolve the destination path and assert it remains beneath the staging root before opening it.
4. Allow only HTTPS downloads from an explicit trusted host allowlist. Revalidate the final URL after redirects; reject redirects to untrusted hosts and non-HTTPS schemes.
5. Validate the release JSON shape, tag, asset name, asset URL, and platform match before enabling installation.
6. Add artifact signing. Generate SHA-256 manifests in CI, sign the manifest with a trusted release identity, and verify the signature and artifact digest before extraction. Do not trust an unsigned checksum downloaded from the same untrusted endpoint.
7. Add bounded download and extraction quotas: maximum compressed bytes, total uncompressed bytes, individual file size, number of entries, and compression ratio. Reject encrypted, duplicate, or unsupported archive entries.
8. On any failure, remove the staging directory and report a typed error. Never leave partial downloads silently behind.

**Acceptance tests:** malicious asset names (absolute path, `../`, Windows drive path, slash/backslash, empty name); redirect to untrusted host; HTTP URL; altered checksum; missing signature; ZIP traversal; ZIP bomb; excessive entry count; truncated archive; disk-write failure.

### P0/P1 — Make installation transactional

**Files:** `speedview/update/updater.py`, `speedview/installer/gui_installer.py`, `installer/windows/speedview.iss`.

1. Stage the complete new application beside the target installation.
2. Verify required entrypoints and expected bundle layout before touching the current install.
3. Wait for the old process to exit. If the wait deadline expires, abort; do not copy over an active installation.
4. Create a backup of the current install or use a platform-appropriate atomic directory swap.
5. Replace the complete bundle rather than merging indefinitely with `dirs_exist_ok=True`; remove obsolete files safely.
6. Check every copy/rename result and exit code. Do not delete staging data or restart if replacement failed.
7. On failure, restore the backup and preserve a diagnostic log.
8. Avoid generated batch/shell commands where direct APIs are available. If scripts remain, use robust argument serialization and test paths with spaces and shell metacharacters.
9. Restrict installer uninstall targets: require an application marker/manifest, canonicalize the path, reject filesystem roots and home/profile roots, and show the exact directory before deletion.
10. Stop only the process whose executable path belongs to the selected installation, not all processes sharing the executable name.

**Acceptance tests:** process still running after wait timeout; locked executable/DLL; copy failure halfway; missing executable in payload; stale-file removal; rollback; paths containing spaces and special characters; unrelated SpeedView instance must remain running.

### P1 — Fix configuration safety and persistence

**Files:** `speedview/models/settings.py`, `speedview/ui/settings_dialog.py`, `speedview/config/config.py`.

1. Define a schema/allowlist for persisted keys. Never call `setattr` for arbitrary JSON keys.
2. Validate the top-level JSON object type and each field's type, range, enum, and URL scheme.
3. Reject or reset malformed values before the UI reads them.
4. Add settings-version migrations instead of silently loading older structures into the current object.
5. Save atomically: write a same-directory temporary file, flush/fsync, then replace the target.
6. Keep retry waits off the GUI thread or use short bounded retries.
7. Define and document one canonical configuration path; remove or clearly separate duplicate path constants.
8. Make Restore Defaults semantics explicit: either persist immediately and apply OS startup changes, or clearly require Save Settings.

**Acceptance tests:** `save`, `load`, `__dict__`, unknown keys, wrong JSON root type, wrong types, NaN/infinity, negative thresholds, invalid units, malformed update URLs, truncated JSON, read-only config directory, interrupted write, migration from prior settings version.

### P1 — Correct network measurement and interface semantics

**Files:** `speedview/controllers/speed_controller.py`, `speedview/controllers/network_controller.py`, `speedview/models/settings.py`, `speedview/ui/main_window.py`.

1. Use monotonic timestamps for each counter sample and divide deltas by actual elapsed time.
2. Treat the first sample and counter reset as baseline-only events; never emit a false spike after interface change or counter rollback.
3. Distinguish aggregate mode from a selected adapter. If the selected adapter is missing, expose an unavailable state instead of silently using aggregate counters.
4. Reset speed baselines when the selected adapter changes or disappears.
5. Protect connection-check state with a lock and put cleanup in `finally`; retain the worker handle or use a managed worker abstraction.
6. Ensure worker exceptions are reported through structured signals/logging rather than console prints.
7. Rename TCP port-53 latency to TCP connect latency, or implement a real ICMP measurement with an explicit fallback label.
8. Return separate download/upload test statuses. An upload failure must be displayed as partial/failed, not as a successful zero upload.
9. Add explicit timeouts/cancellation for the speedtest-cli fallback and all network workers.
10. Resolve the active interface using route/default-gateway evidence where possible, not only adapter name heuristics.

**Acceptance tests:** delayed timer intervals; interface switch; adapter removed during sampling; zero counters; counter reset; no active adapter; TCP port 53 blocked while internet works; upload endpoint failure; stalled endpoint; repeated test request; worker cancellation.

### P1 — Stop claiming estimated process allocation is real per-app usage

**File:** `speedview/models/data_usage.py`; UI in `speedview/ui/data_usage_dialog.py`; README.

The current implementation is not a persistent independent collector. `MainWindow.on_bytes_transferred()` writes usage only when the speed controller emits byte deltas, coupling accounting to the UI monitor's sampling lifecycle. The dialog itself only reads SQLite every two seconds; closing it stops its refresh timer but should not stop collection. The tracker also has no dedicated background worker, baseline recovery, interface-reset handling, or explicit periodic flush policy. Its current process attribution enumerates active sockets and distributes aggregate interface byte deltas by socket count; this is an estimate, not real per-process accounting.

**Target behavior:** Data usage collection must start automatically when the SpeedView application process starts, continue while the main window is hidden, minimized, in Float mode, or the usage dialog is closed, and persist data incrementally so daily/monthly totals survive application restarts. Collection must not depend on opening the Data Usage dialog or on speedometer UI refresh signals. With the existing tray-based application lifecycle, this means running for the lifetime of the background SpeedView process. It does not mean collecting while the user explicitly exits SpeedView, logs out, or powers off the machine.

Choose one of two honest product directions:

- **Accurate per-process accounting:** implement OS-specific accounting (Windows ETW/per-process network counters, Linux eBPF/netlink or supported accounting facilities, macOS process/network telemetry) behind a common provider interface. Clearly report permission and platform limitations.
- **Estimated allocation:** retain the current approximation but label it as estimated, expose the attribution method, and do not market it as real per-app usage.

Implement a dedicated `DataUsageService` (or equivalent controller) with a clear start/stop lifecycle, separate from `DataUsageDialog` and speedometer presentation:

1. Start the collector during `MainWindow` initialization, before any window is shown or hidden. It must start in normal, start-minimized, and floating startup modes.
2. Run sampling on a managed worker thread or Qt worker object; never block the GUI thread while reading counters, enumerating processes, or writing to SQLite. Use a configurable, conservative sampling interval (initial recommendation: 1–2 seconds) and monotonic timestamps.
3. Read cumulative network counters from `psutil.net_io_counters(pernic=True)` (or a platform provider), selecting the configured interface or a clearly defined aggregate mode. Persist deltas independently of `SpeedController.bytes_transferred` so disabling/changing the speed display cannot silently stop usage accounting.
4. Keep the previous counter snapshot in memory. On first start, interface change, adapter disappearance/reappearance, OS counter reset, or resume from sleep, establish a fresh baseline and do not manufacture a negative or huge usage spike. Document that traffic during downtime cannot be reconstructed from ordinary interface counters.
5. Persist small batches frequently (e.g. every sample or bounded batch interval) and flush on graceful shutdown. Use a single-writer SQLite queue/connection, WAL, busy timeout, transaction boundaries, schema versioning, and safe recovery from database errors. Do not let a failed DB write kill the collector; expose a visible/logged degraded state and retry with bounded backoff.
6. Ensure the collector is a singleton within the application process. Prevent duplicate sampling if multiple windows/dialogs are opened. Support clean stop, bounded join, final flush, and database close on explicit Exit; closing the Data Usage dialog must not stop the service.
7. Keep the service alive while the app is hidden, minimized, in Float mode, or in the system tray. Verify `QApplication.setQuitOnLastWindowClosed(False)` and close-to-tray behavior do not terminate the process unexpectedly. Explicit Exit must stop the service.
8. Add an optional `start_on_startup` integration so tracking begins after user login when the user has enabled OS startup. Do not silently install a privileged OS daemon or Windows service. Explain that tracking is unavailable before login/startup and while the app is fully exited. A true always-on system service is a separate future feature requiring platform-specific installers, permissions, service lifecycle, and privacy controls.
9. Show collector status (Running, Paused/No interface, Recovering, Error) and last successful sample time in the Data Usage UI or tray/status view. Distinguish zero traffic from unavailable/error states.
10. Preserve history across app upgrades and restarts. Add retention/cleanup policy only with explicit product requirements; never silently clear history. Keep timezone/day-boundary behavior consistent and test daylight-saving/time changes.
11. For accurate per-process usage, implement OS-specific accounting (Windows ETW/per-process network counters, Linux eBPF/netlink or supported accounting facilities, macOS process/network telemetry) behind a provider interface. Clearly report permission and platform limitations. If that cannot be delivered in the first iteration, label current socket-weighted allocation as `Estimated` and do not present it as measured per-app usage. Prefer an `Unattributed/System` bucket when attribution is unavailable rather than inventing precision.
12. Set restrictive permissions on the SQLite database and its WAL/SHM files where supported, add schema migrations and a user confirmation before RESET.

**Acceptance tests:** collector starts before any dialog opens; starts minimized; keeps sampling after main window hide/Float/dialog close; totals accumulate with speed display disabled; restart preserves totals and resumes from a fresh baseline; selected interface switch/disconnect/reconnect; counter rollback; sleep/resume; DB locked/full/read-only/corrupt; transient write failure and recovery; app exit flushes and joins worker; no duplicate collector; OS startup enabled/disabled; idle process with many sockets; inaccessible process metadata; no visible sockets; multi-instance database contention; database permission checks; reset confirmation.

### P1 — Persistent background data-usage collection and application lifecycle

**Files:** `speedview/models/data_usage.py`, new `speedview/controllers/data_usage_service.py` (or equivalent), `speedview/ui/main_window.py`, `speedview/ui/data_usage_dialog.py`, `speedview/models/settings.py`, `speedview/config/windows.py`, platform startup registration utilities.

1. Implement the dedicated persistent DataUsageService described above and start it exactly once during app initialization, independent of UI visibility.
2. Ensure it samples OS interface counters independently from the speed display signal and writes durable deltas to SQLite.
3. Keep collection active while hidden/minimized/floating/tray; closing the usage dialog must only close the view.
4. Add explicit service stop, final flush, bounded worker join, and tracker close on explicit application Exit.
5. Add an optional user-controlled OS-login startup path using existing startup registration; do not add a privileged service in this phase.
6. Add explicit stop/cancel methods to other controllers.
7. Stop timers, cancel active requests, and wait for workers with bounded deadlines during shutdown.
8. Keep worker objects alive and prevent callbacks into destroyed Qt objects.
9. Implement a real cross-platform single-instance lock. On Windows, retain the mutex handle for the application's lifetime; on Linux/macOS use a local lock/socket with safe stale-lock recovery.
10. Honor `close_to_tray` consistently, or remove the setting if closing to Float/tray is intentionally unconditional.
11. Check system tray availability and provide a visible recovery/exit path when no tray host exists.

**Acceptance tests:** data collector starts in normal/minimized/floating modes; collection continues while all windows are hidden; close/reopen Data Usage dialog does not reset or duplicate collection; totals survive restart; optional OS startup launches one collector; explicit Exit flushes and stops it; close during connection check; close during download/upload; close while update download is active; second instance launch; tray unavailable; repeated open/close of dialogs; no orphaned threads or SQLite lock errors.

### P2 — Installer, startup registration and platform integration

**Files:** `speedview/config/windows.py`, `speedview/installer/gui_installer.py`, `speedview/utils/win_error_handler.py`, `speedview/utils/shortcut_handler.py`.

1. Replace PowerShell string interpolation with COM/Win32 APIs or safely encoded arguments.
2. Replace batch-file path interpolation with direct APIs where possible.
3. Validate macOS plist values using a real plist serializer.
4. Escape Linux desktop-entry values according to the desktop-entry specification.
5. Remove obsolete shortcut code that points to `NetworkSpeedMeter.exe`, or migrate all shortcut operations to one implementation.
6. Make startup registration changes transactional with settings persistence.
7. Verify uninstall registry cleanup and avoid deleting unrelated registry keys or directories.
8. Add platform tests for install, upgrade, uninstall, shortcut creation, autostart, and failure recovery.

### P2 — Test coverage, CI and supply-chain hygiene

**Files:** `tests/*`, `.github/workflows/ci.yml`, `.github/workflows/release.yml`, `requirements.txt`.

1. Populate the empty `tests/test_speed_controller.py`.
2. Add focused test modules:
   - `test_network_controller.py`
   - `test_updater_security.py`
   - `test_updater_installation.py`
   - `test_data_usage.py`
   - `test_settings_validation.py`
   - `test_installer_safety.py`
   - `test_application_lifecycle.py`
3. Split the 800+ line `tests/test_settings.py` integration suite into feature-specific files.
4. Test against mocked network endpoints; ordinary CI must not depend on public speed-test servers.
5. Add linting (Ruff), coverage reporting and a minimum coverage gate for core logic.
6. Add dependency vulnerability scanning (for example, pip-audit) and static checks (for example, Bandit).
7. Pin GitHub Actions to full commit SHAs and grant `contents: write` only to the release-publishing job.
8. Add a macOS PR test job, or explicitly document that macOS is only build-tested on release.
9. Separate runtime dependencies from build-only dependencies; add a reproducible dependency lock/constraints strategy and periodically review pinned versions.
10. Add release artifact smoke tests and verify the published checksum/signature before publishing the release.

### P2 — Remove incomplete or duplicated project scaffolding

**Files:** `index.html`, `vite.config.ts`, `public/assets/aistudio/svg_templates_3a90248b.py`, `speedview/ui/resources/icons.py`, `speedview/utils/network_utils.py`, `speedview/utils/shortcut_handler.py`.

1. Decide whether a web UI is an active product target.
2. If yes, add the missing `package.json`, source tree, lockfile, build/test workflow, and documented deployment boundary.
3. If no, remove the incomplete Vite entrypoints and unused assets.
4. Remove empty modules or implement/document their intended public API.
5. Keep one canonical SVG template source and one shortcut implementation.

## Recommended implementation order

| Order | Work item | Primary files | Exit condition |
|---|---|---|---|
| 1 | Verify development-only VNC boundary | `main.py`, `scripts/dev_server.sh` | AI Studio preview still works; installed app never starts VNC; no direct public unauthenticated listener |
| 2 | Fix update asset path traversal | `speedview/update/updater.py` | Malicious filenames cannot write outside staging |
| 3 | Add signed artifact verification and quotas | updater + release workflow | Unverified/oversized packages are rejected |
| 4 | Make updater replacement transactional | updater + installer | Failed update preserves/restores working install |
| 5 | Harden settings schema and atomic writes | settings + settings dialog | Malformed config cannot shadow methods or crash UI |
| 6 | Correct speed sampling and interface fallback | both controllers | Measurements use real elapsed time and explicit adapter state |
| 7 | Build persistent background data-usage service | new service + data usage model + main window + startup integration | Sampling starts at app launch, survives UI hide/dialog close/restart, and flushes on Exit |
| 8 | Correct data usage attribution semantics | data usage provider + dialog + README | Per-app numbers are accurate or clearly labelled estimates |
| 9 | Fix worker shutdown and single-instance handling | main window + controllers + OS integration | No orphan workers, duplicate instances or unclosed DB |
| 10 | Harden installer and startup integration | installer + windows utilities | Safe path handling and scoped process termination |
| 11 | Expand tests and CI security gates | tests + workflows + requirements | Regression suite covers all P0/P1 fixes |

## Definition of done

A remediation is not complete merely because the application launches. Before a hardened release:

- P0 issues are fixed and have regression tests.
- No update can be downloaded/extracted/installed without origin, integrity, and archive validation.
- Update replacement is recoverable after interruption or file-lock failure.
- Selected-interface throughput is never silently replaced with aggregate throughput.
- Per-app usage is either genuinely measured or explicitly marked estimated.
- Application shutdown leaves no active workers, open database handles, or orphan remote-display processes.
- Windows, Linux and macOS packaging paths have smoke tests.
- CI runs static checks, dependency scanning and focused regression tests.
- README, feature claims and release checklist accurately describe implemented behavior.

## Audit limitations

- No live exploit was attempted against a deployed SpeedView instance.
- The maintainer reports that development VNC is accessed through an authenticated Google AI Studio preview URL. The review did not independently inspect AI Studio's ingress/proxy configuration or verify whether the underlying VNC port is reachable by any alternate route.
- Windows shell/script concerns require a Windows reproduction before being promoted to confirmed command execution vulnerabilities.
- No Windows/macOS runtime session or real network adapter matrix was available during this source review.
- Existing tests were inspected as source; this audit does not claim that CI or the complete test suite was executed during the review.

