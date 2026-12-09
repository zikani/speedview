# SpeedView — Deep Source Audit & Remediation

**Audit scope:** Data-usage attribution, per-process flow mapping, WinDivert packet enforcement, bandwidth policy service, updater trust boundary and application lifecycle.  
**Safety:** No live network shaping or Windows kernel driver enforcement was run during this source review.

## Source evidence reviewed

| File | Blob SHA | Lines | Reviewed areas |
|---|---|---:|---|
| `speedview/models/data_usage.py` | current source fetched | >260 | socket attribution, allocation, SQLite persistence and disclosure metadata |
| `speedview/platform/windows/windivert_engine.py` | `22c9c0321ef687660ab42d259e9af6c2406a5ad6` | 451 | connection map, PID-to-executable cache, token bucket, packet handling and status |
| `speedview/services/bandwidth_limit_service.py` | current source fetched | >300 | capability reporting, policy application, OS read-back and WinDivert activation |
| `speedview/update/updater.py` | `e36645c8e28d05bca2135d5c1789b56a908ff576` | 1787 | origin validation, redirect handling, signature helpers and transactional install entry |
| `speedview/app.py`, `speedview/controllers/network_controller.py` | current source fetched | — | app/service wiring and network sampling (partial review) |
| `tests/test_windivert_engine.py`, `tests/test_data_usage.py`, updater tests | fetched from main | — | attribution, unknown-flow passthrough and policy tests |

## Confirmed findings

### SV-01 — Per-application data usage is an estimate, not process byte accounting
**Severity: Medium (product correctness)**  
**Location:** `speedview/models/data_usage.py:18–27, 144–204` (method names/line spans from current source)

The tracker explicitly declares `ATTRIBUTION_METHOD = "estimated_socket_count"` and labels results as estimated. It obtains interface byte deltas, counts active non-loopback sockets per process, and divides aggregate interface traffic proportionally by socket count.

**Impact:** A process with one high-throughput socket can be allocated less traffic than a process with many idle sockets. These values are not authoritative per-process byte counters and must not drive billing, quotas or hard network enforcement.

**Required fix:** Preserve the “estimated” label in all UI/export surfaces. Keep usage analytics separate from enforcement. If exact per-process accounting is required, implement an ETW/WFP or equivalent platform-specific byte-accounting source with explicit unsupported/degraded states.

**Required tests:** Simulate processes with different actual byte volumes but equal socket counts and demonstrate that the estimate remains labelled. Assert no hard-limit path consumes estimated usage.

### SV-02 — PID executable cache does not bind the cache entry to a process instance
**Severity: High**  
**Locations:** `speedview/platform/windows/windivert_engine.py:118–154, 156–171`

The connection table maps flows to PIDs at 118–150. The executable cache is keyed only by PID; a cached value is reused for up to `PID_EXE_TTL_SECONDS = 300` at 156–159. Cache eviction occurs only after a PID is absent from active connections and older than the TTL (152–154). The cache value contains executable key and timestamp, not process creation time or a process handle identity.

**Impact:** Windows can reuse PIDs. A new process may inherit a stale PID cache entry and have its traffic attributed to the prior executable's policy. That can apply a throttle to the wrong application or fail to throttle the intended one.

**Required fix:** Bind cache identity to PID plus process creation time (and, where possible, image path/file identity). Revalidate the process instance before using cached attribution. Invalidate immediately when process identity changes or process lookup fails.

**Required tests:** Simulate PID reuse within the TTL with a different executable and assert the new process never inherits the old policy. Test access-denied, process-exit and rapid connection churn.

### SV-03 — Unknown flow mappings and packet-handler exceptions intentionally fail open
**Severity: Medium (enforcement guarantee)**  
**Locations:** `speedview/platform/windows/windivert_engine.py:298–340`

If the connection table cannot resolve a flow or no rule is found, the packet is reinjected at 320–323. Any exception also attempts to reinject at 334–340. This is a connectivity-preserving fail-open policy.

**Impact:** Configured per-app limits are not guaranteed for flows that psutil cannot attribute, for races between packet capture and connection-table refresh, or during packet-handler errors. The UI must not imply every packet is shaped.

**Required fix:** Keep fail-open as an explicit availability policy if desired, but expose bypass/unknown/error counters and a degraded-enforcement state. Consider separate policies for unknown flows; do not silently claim “active enforcement” when attribution is incomplete.

**Required tests:** Force connection enumeration failure, unknown PID, access denied and packet handler exception; assert passthrough counters increase and UI status changes to degraded.

### SV-04 — Updater security controls are materially stronger than the previous audit stated
**Severity: Positive control / regression guard**  
**Locations:** `speedview/update/updater.py:159–200, 315–342, 1198–1242`

The current updater includes Ed25519 signature verification, trusted-origin validation, explicit per-hop redirect validation, redirect-loop/limit checks, and a transactional installation helper that validates payload layout and stages replacement. These controls must be preserved. The previous blanket concern that the updater lacked signature verification is withdrawn.

**Required follow-up:** Adversarially test key rotation, missing/invalid signatures, redirect to untrusted hosts, archive traversal/symlink entries, decompression quotas, backup/rollback failure and process-wait races. A strong design is not proof every edge case is covered.

## Verified safeguards / product contracts

- Data usage exposes the estimation method and returns `estimated: True`; preserve disclosure in every view/export.
- `BandwidthLimitService.apply_limit()` validates executable path and requested rate, probes platform capability, applies the native policy, reads it back and only marks it ACTIVE after confirmation. Preserve this “never fake active” rule.
- WinDivert token buckets are separate for upload and download; unknown attribution is currently passed through.
- Updater redirect validation is per hop, not just initial URL validation.

## Priority

1. P0: SV-02 process-instance identity in PID cache.
2. P1: SV-03 observable fail-open/bypass state.
3. P1: updater adversarial rollback/redirect/archive tests.
4. P2: SV-01 keep estimated analytics out of enforcement.

## Audit limitations

This is a focused deep review of the data attribution and Windows packet-enforcement path plus updater security entry points. It does not claim every UI, installer, COM provider, Windows helper, settings model or test has been line-reviewed. Windows runtime and driver behaviour still require isolated Windows integration tests.


## Update — current-main commit review (9 Dec 2026)

**New source commit reviewed:** `edd27f2830ccea27a2b839ba48079d81f89b64b1` — `chore(main): add auto-reinstallation handler for dev preview dependencies`. It adds dependency bootstrapping and changes the headless X11/noVNC startup path in `main.py`; the existing WinDivert and updater blobs remain unchanged.

### New finding SV-05 — dev-preview VNC bridge can expose an unauthenticated desktop
**Severity: Critical when the preview port is publicly reachable**  
**Locations:** `main.py:65–70, 217–220, 254–270, 319–321`.

Preview mode is inferred from a numeric `PORT` environment variable rather than a dedicated opt-in. The startup path launches `x11vnc` with `-nopw` (line 262) and then launches websockify on the preview port without configuring authentication or an explicit loopback bind (219–220). Websockify's default listener is externally reachable on typical hosted preview environments; the local-only x11vnc listener does not protect a publicly exposed websocket proxy. A remote visitor able to reach the preview port may therefore control the desktop through noVNC.

**Required fix:** Make this bridge explicitly opt-in with a separate secret configuration; bind to loopback by default and rely on a verified authenticated tunnel/reverse proxy for remote access. If public preview is a required feature, enforce per-session authentication, strict Origin validation, connection limits and a short-lived token. Never start an unauthenticated desktop bridge merely because `PORT` is set.

**Required tests:** Verify default startup never opens a public VNC/websocket listener; verify unauthenticated websocket upgrades are rejected; verify valid short-lived credentials work; test process cleanup after startup failure and shutdown.

### New finding SV-06 — dependency probe can throw before the auto-install fallback runs
**Severity: High (bootstrap reliability)**  
**Location:** `main.py:85–88`.

The first required module is `PyQt5.QtSvg`, passed directly to `importlib.util.find_spec()`. If the parent package `PyQt5` is absent, Python can raise `ModuleNotFoundError` while resolving the dotted module name instead of returning `None`. That exception occurs before the function's installation try/except block (which begins later), so the exact missing-PyQt5 condition the bootstrap is intended to repair can abort startup before apt installation is attempted.

**Required fix:** Probe `PyQt5` first, then probe `PyQt5.QtSvg` only when the parent exists; catch `ImportError`/ `ModuleNotFoundError` per module and treat them as missing dependencies. Put the full detection and installation sequence behind explicit error handling.

**Required tests:** Mock `find_spec("PyQt5")` returning `None`; assert detection reports missing dependencies and continues to the installer path without raising. Also test a present parent with missing QtSvg.

### New finding SV-07 — root bootstrap makes unbounded global package-manager and pip changes
**Severity: High (deployment integrity / availability)**  
**Locations:** `main.py:93, 133–170`.

When running as root in preview mode, the code runs `apt-get update`, `apt-get install` and `pip install -r requirements.txt` with `check=False` and no timeout. It also writes a system-wide `/etc/pip.conf` setting `break-system-packages = true` when that file is absent. Failures are therefore not reliably surfaced, package-manager commands can stall startup indefinitely, and a per-project preview helper changes global Python package-management policy. The package set is not isolated to a project virtual environment.

**Required fix:** Prefer a prebuilt reproducible image or project virtual environment. Do not modify global pip configuration. Pin and verify dependency inputs, set command timeouts, check exit codes, and report a clear degraded startup state instead of continuing as if installation succeeded. Require explicit opt-in before any root-level package installation.

**Required tests:** Simulate apt/pip non-zero exits and hangs; assert bounded startup and actionable error state. Verify `/etc/pip.conf` is never created or modified.

### New finding SV-08 — generated Ruff cache files are committed
**Severity: Low (repository hygiene)**  
**Location:** commit `edd27f2830ccea27a2b839ba48079d81f89b64b1` adds four files under `.ruff_cache/0.17.6/`.

These are machine-generated cache artifacts, not project source. Remove them from version control and ensure `.ruff_cache/` is ignored. Confirm the ignore rule is present and tracked cache files are removed from the index.

### Prior findings status

SV-01 through SV-04 remain open / regression guards as previously documented. The unchanged `speedview/platform/windows/windivert_engine.py` blob is `22c9c0321ef687660ab42d259e9af6c2406a5ad6` (451 lines); `speedview/update/updater.py` remains `e36645c8e28d05bca2135d5c1789b56a908ff576` (1,787 lines); `speedview/models/data_usage.py` is currently blob `6dc0156af9bec815e79c322b2bef9a710d86f986` (337 lines). Preserve the existing estimate disclosure, PID-instance identity remediation and fail-open telemetry requirements. The stronger updater controls previously identified remain a positive regression guard, not a reason to skip adversarial tests.

**Validation boundary:** This was static source inspection of the new preview/bootstrap path and commit contents. No public endpoint was probed, no Windows driver enforcement was run, and no tests were executed as part of this documentation update.


## Update — pushed commit review (9 Dec 2026, second pass)

**Commit reviewed:** `d6b04c1834d1b61ef0806d791f9a73a639da057b` — `refactor(notifications): opt-out high-speed alerts with streak and hysteresis`.

### Change review

- Fresh-install default for `enable_notifications` changes from true to false; the README and settings UI now describe high-speed threshold alerts as opt-in. This is a sensible noise-reduction change.
- `MainWindow._evaluate_speed_threshold_alert()` validates finite, non-negative speed and a finite positive threshold; suppresses alerts during speed tests; requires three consecutive samples above threshold; re-arms only after two samples at or below 80% of threshold; and applies a five-minute cooldown. The notification is edge-triggered rather than repeated every cooldown while speed remains high.
- The new test exercises transient spikes, speed-test suppression, sustained threshold crossing, hysteresis and re-arming. This is useful targeted coverage.

### Remaining verification items (not confirmed defects)

- The three-sample streak has no minimum elapsed-time requirement. Its meaning as “sustained” depends on the actual sampling cadence of `speed_updated`; verify the controller emits bounded, predictable samples and test rapid duplicate callbacks.
- Test settings changes while an alert is active, notification disable/re-enable during cooldown, missing tray support, and a tray notification raising an exception. In the current method the active/cooldown state is updated before calling `show_message`, so a delivery failure is not retried automatically.
- Confirm old user settings retain their explicit preference while only new installations receive the false default.

**Disposition:** No confirmed production defect was established in this commit's notification change. SV-01 through SV-08 remain as previously recorded; this commit does not address the data-attribution, PID-reuse, enforcement-degraded-state or updater findings. No test suite was run as part of this static review.


## Latest commit re-audit — 9 Dec 2026

**Commit:** `e001c992d6b807118396f8195d685ef2b8748619` — `test(tests): preserve existing pip.conf state in lifecycle tests`.

### Review

The test now snapshots the existing `/etc/pip.conf` bytes before exercising the development dependency bootstrap and compares the bytes afterwards. This corrects the earlier test's false assumption that the file must not exist at all; a pre-existing system configuration should be preserved, not treated as a failure. The test also continues to assert that the bootstrap's intercepted file opens do not target `/etc/pip.conf`.

**CI evidence:** The workflow run for this commit completed successfully. The commit also adds a 204-line transcript under `public/assets/aistudio/` whose captured run still shows the old test failing at `assertFalse(os.path.exists("/etc/pip.conf"))`. That transcript is stale relative to the changed test in this same commit and should not be presented as the latest result. Remove it from public assets and retain test output as workflow artifacts.

### New finding SV-09 — stale failing test transcript committed as public asset
**Severity: Low (release hygiene / misleading CI evidence)**  
**Location:** `public/assets/aistudio/Paste_December_09__2026_-_3_11PM_e0f0ec69`.

The committed transcript records 1 failed test and 2 skipped tests from the pre-fix assertion, while the commit changes that assertion and the actual GitHub Actions run for this commit succeeds. It can mislead reviewers and unnecessarily ships CI output. Remove the file; do not infer a current test failure from this historical transcript.

**Disposition:** The pip.conf test correction is accepted. SV-01 through SV-08 remain as previously documented; SV-09 is repository hygiene, not a runtime vulnerability. No local test suite was run during this review.
