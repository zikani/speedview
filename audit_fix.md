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
