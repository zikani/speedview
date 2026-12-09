# SpeedView — Audit Fix Plan

**Audit baseline:** `main` at `7383dd68f2d49bde010ad88b82054c966479f684` (8 Dec 2026)  
**Document status:** Reliability and correctness remediation plan.  
**Scope:** Data-usage attribution, per-process traffic shaping, process identity, updater and application lifecycle.

## Executive summary

SpeedView's latest CI run 54 passed. The updater has materially improved: the inspected code includes trusted HTTPS origin handling, signed SHA-256 manifests, download/extraction quotas and transactional replacement with rollback. Application lifecycle tests also cover explicit shutdown behaviour.

The main product limitation is that per-application usage is estimated by distributing interface traffic according to active socket counts. The main technical risk is that process attribution for traffic shaping relies on PID-based caching and can become stale.

## Findings and remediation

### SV-01 — Per-application usage is an estimate, not measured process traffic

**Severity:** Medium (product correctness)  
**Primary file:** `speedview/models/data_usage.py`  
**Evidence:** The inspected tracker identifies its method as `estimated_socket_count` and allocates interface-level traffic using active socket counts.

**Risk:** Applications with different traffic volumes per socket receive inaccurate allocations. The displayed values should not be treated as authoritative per-process byte counters.

**Fix**
1. Keep the estimate label visible wherever the values are displayed or exported.
2. Do not use estimated values for billing, hard data caps or enforcement.
3. Add confidence/quality metadata and identify periods where socket attribution is incomplete.
4. If exact per-process accounting is required, implement a platform-specific accounting backend and document its limits.
5. Keep interface totals authoritative and separate from estimated per-app totals.

**Acceptance tests**
- One high-volume socket versus multiple low-volume sockets demonstrates expected estimation limitations.
- Missing socket ownership is reported as unattributed traffic.
- UI, export and history preserve the estimate label.
- Totals reconcile without implying that estimated per-app values are exact.

### SV-02 — PID-to-executable cache can misattribute traffic after PID reuse

**Severity:** High  
**Primary file:** `speedview/platform/windows/windivert_engine.py` — `_exe_key_for_pid()`  
**Evidence:** The inspected cache stores executable identity by PID with a time-to-live. PID alone is not a stable process identity.

**Risk:** After a process exits and Windows reuses its PID, packets from the new process can temporarily inherit the previous process's executable identity and shaping rule.

**Fix**
1. Include process creation time or another stable process-instance identity in the cache key.
2. Revalidate the process identity before returning cached executable paths.
3. Expire cache entries immediately when the process disappears or identity changes.
4. On attribution uncertainty, pass traffic through and expose a degraded-attribution status.
5. Ensure stale policy mappings cannot be applied to a different process instance.

**Acceptance tests**
- Simulate PID reuse with different process creation times and executable paths.
- Verify the old policy is not applied to the new process.
- Test process exit during flow lookup.
- Test access denied, missing process and transient psutil failures.

### SV-03 — Traffic shaping is fail-open when process attribution or packet handling fails

**Severity:** Medium (documented enforcement limitation)  
**Primary file:** `speedview/platform/windows/windivert_engine.py` — `_handle_packet()`  
**Evidence:** Unmapped flows and exception paths reinject packets rather than dropping them. This prioritises connectivity over strict enforcement.

**Risk:** A configured per-app limit is not guaranteed to apply to packets that cannot be attributed or when the shaping engine encounters errors.

**Fix**
1. Keep fail-open as the default unless the product explicitly designs a safe fail-closed mode.
2. Expose shaping state: active, degraded, attribution unavailable or stopped.
3. Record bypass counters and reasons.
4. Make the UI distinguish configured limits from successfully enforced limits.
5. Test driver/service restart, packet parse errors and process lookup failures.
6. Do not silently claim a strict cap while packets are bypassing shaping.

**Acceptance tests**
- Unmapped packets pass through and increment bypass metrics.
- Exceptions do not crash the packet loop.
- UI shows degraded enforcement when bypasses occur.
- Driver restart restores rules or clearly reports that shaping is inactive.

### SV-04 — Updater security controls must remain regression-protected

**Severity:** High (security regression guard)  
**Primary file:** `speedview/update/updater.py`  
**Evidence:** The current implementation includes trusted HTTPS origins, signed SHA-256 manifests, download and ZIP extraction quotas, transactional replacement and backup/rollback. This is an improvement over the earlier audit baseline.

**Fix**
1. Preserve signature verification before extraction or installation.
2. Bind the artifact hash, version, platform and release channel to signed metadata.
3. Reject untrusted redirects, archive traversal, symlinks and quota violations.
4. Test rollback when the replacement starts but entrypoint verification fails.
5. Ensure backup cleanup happens only after successful verification.
6. Keep generated helper scripts constrained to the validated target and staged payload.
7. Ensure updater diagnostics do not expose secrets or sensitive tokens.

**Acceptance tests**
- Tampered manifest, invalid signature and altered artifact are rejected.
- ZIP path traversal, symlink entries and decompression bombs are rejected.
- Failed swap restores the previous installation.
- Failed entrypoint verification triggers rollback.
- Interrupted update leaves a recoverable installation.

### SV-05 — Installer process termination requires precise targeting

**Severity:** Medium  
**Primary file:** `speedview/installer/gui_installer.py`  
**Evidence:** The installer has process cleanup logic that can call `proc.kill()` on processes identified as running applications.

**Risk:** Process cleanup must never terminate an unrelated process or a different application instance based only on a loose name/path match.

**Fix**
1. Match the canonical installation path and executable identity.
2. Capture process creation time to avoid PID reuse.
3. Ask for confirmation before terminating active application processes.
4. Gracefully request shutdown before force termination.
5. Record which processes were stopped and why.

**Acceptance tests**
- Same-name executable from another directory is not terminated.
- PID reuse does not target an unrelated process.
- Graceful shutdown is attempted before forced termination.
- Installer rollback works if a process cannot be stopped.

## Implementation order

1. **P0:** SV-02 stable process identity and PID-reuse protection.
2. **P1:** SV-03 enforcement status and bypass observability.
3. **P1:** SV-04 updater adversarial regression suite.
4. **P2:** SV-01 clear usage estimates and accounting roadmap.
5. **P2:** SV-05 safe installer process targeting.

## Release gate

- [ ] Process attribution is bound to a stable process instance.
- [ ] Traffic shaping exposes bypass/degraded state.
- [ ] Per-app usage is clearly labelled as estimated unless backed by exact OS counters.
- [ ] Updater rejects invalid signatures and malicious archives.
- [ ] Failed updates reliably restore the previous installation.
- [ ] Installer never terminates unrelated processes.
- [ ] Windows integration tests run on supported Windows versions.

**Audit limitation:** This plan is based on source inspection and the latest passing CI run. It does not claim exact per-process accounting or strict packet enforcement on every Windows configuration.
