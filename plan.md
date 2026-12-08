# SpeedView — Product Feature & Implementation Plan

**Repository:** `zikani/speedview`  
**Target:** Windows desktop application (PyQt5)  
**Planning focus:** Improve the existing SpeedView network monitor without turning it into an enterprise network-management platform.

## Product direction

SpeedView remains a lightweight desktop network monitor with practical controls and troubleshooting tools. The existing compact MainWindow, system-tray behavior, speed display, network test, settings, and Data Usage experience remain the foundation.

This plan covers two requested UI changes:

1. Replace the **Float** button in the MainWindow with a **Firewall** button. The button opens a dedicated Firewall widget window.
2. Extend **Data Usage** with per-application bandwidth controls so a user can select an app and apply a speed limit.

Do not add enterprise device management, remote agents, SNMP infrastructure, multi-site management, router/switch administration, topology mapping, or QoS policy management across a network.

## Existing application baseline

The current implementation already has:

- A compact, frameless SVG-based MainWindow in `speedview/ui/main_window.py`.
- SVG click-region handling for Test Network, Settings, Float, and Data Usage.
- A separate `FloatingWindow` launched by `toggle_float_mode()`.
- A system-tray lifecycle and support for minimized/background operation.
- A Data Usage window in `speedview/ui/data_usage_dialog.py`.
- A SQLite-backed `DataUsageTracker` in `speedview/models/data_usage.py`.
- Daily and monthly usage summaries with app-name rows.
- Network speed sampling and selected-interface support through the existing controllers.

The current Data Usage attribution algorithm distributes aggregate interface byte deltas among processes based on active socket counts. It is an estimate, not true per-process byte accounting. This limitation must be visible in the UI and must not be hidden by the new controls.

## Windows-native integration requirement (applies to both controls)

The Firewall and bandwidth controls must integrate with Windows through documented Windows management interfaces rather than treating PowerShell scripts as the primary implementation/API.

### Provider architecture

- Add a narrow Windows provider layer beneath the existing services. UI code continues to call `FirewallService` and `BandwidthLimitService`; it must not call COM, WMI/CIM, PowerShell, netsh, or Win32 APIs directly.
- Prefer documented Windows APIs and COM interfaces with explicit HRESULT/error handling, typed inputs, and read-back verification.
- Keep provider imports lazy and platform-gated so SpeedView can start and its non-Windows unit tests can run without Windows-only modules.
- Use a small adapter boundary so Windows integration tests can substitute fake providers.
- Do not build a custom kernel driver, packet filter, VPN, or traffic proxy as part of this work.
- PowerShell may be retained only as a documented fallback/diagnostic path if a required supported Windows operation has no practical documented user-mode binding. It must not be the default execution path, and any fallback must be separately tested and clearly logged.

### Firewall: bind to Windows Defender Firewall

Primary integration target: Windows Firewall COM automation interfaces exposed by the Windows Firewall API, especially `INetFwPolicy2`, `INetFwRules`, and `INetFwRule`.

Implementation requirements:

1. Implement a Windows COM provider (for example, using pywin32 or comtypes) that initializes COM correctly on each worker thread and releases COM objects safely.
2. Use `INetFwPolicy2` to inspect firewall profile state and `INetFwRules` to enumerate, add, update, and remove rules.
3. Create app-scoped rules by setting the executable application name/path, direction, action, enabled state, profile scope, and a stable SpeedView-owned group/name. Create inbound and outbound rules explicitly; never use a broad all-program rule.
4. Enumerate existing rules and distinguish SpeedView-owned rules from Windows and third-party rules. Never modify/delete rules outside SpeedView's ownership marker.
5. Verify every mutation by re-reading the exact rule collection and checking its application path, direction, action, profile, enabled state, and group. Do not report success based only on a successful COM method return.
6. Model COM HRESULTs and access-denied/UAC failures as typed service errors. Do not silently fall back to a weaker or broader rule.
7. Run COM operations off the Qt GUI thread. Initialize/uninitialize COM per worker thread as required by the chosen COM apartment model.
8. Use Windows Firewall's actual policy/profile state when describing availability. Do not confuse a rule existing with the effective result when other policy, Group Policy, profile settings, or higher-precedence/conflicting rules apply.
9. Default behavior must preserve existing system rules. "Allow" means create a SpeedView app-specific allow rule; "Disable" means create a SpeedView app-specific block rule; "Reset" removes only SpeedView-owned rules for that executable and returns control to the remaining Windows policy.
10. Test on supported Windows versions, including standard user, elevated, UAC-cancelled, firewall service unavailable, domain/Group Policy-managed, and multiple active profiles.

Do not assume the COM API can override domain policy or guarantee effective connectivity. Show the managed rule state and report policy conflicts/unknown effective state honestly.

### Bandwidth throttling: use a Windows-native QoS provider, not firewall rules

Windows Defender Firewall COM interfaces manage filtering rules; they do not provide a per-application bandwidth-rate limiter. Do not attempt to implement throttling by adding firewall rules.

The bandwidth provider must first establish which documented Windows QoS interface can genuinely enforce the requested rate for a selected executable on supported Windows editions:

1. Investigate the Windows Policy-based QoS facilities and their documented management interfaces, including whether a supported local policy can be created/read/removed programmatically without relying on shelling out to PowerShell.
2. Separately evaluate the Windows QoS (QOS) Win32 API. Its flow/DSCP controls must not be mistaken for a bandwidth cap: `QOSSetFlow` / `QOSAddSocketToFlow` are not, by themselves, proof of per-process rate enforcement.
3. Evaluate documented WMI/CIM management classes only if they are a supported, stable interface for creating and managing the required policy. Do not use undocumented registry edits or reverse-engineered internal classes.
4. The provider must bind the executable identity to the policy and specify the supported direction, rate units, policy scope, and persistence behavior. Verify by reading the policy back from Windows.
5. If documented Windows user-mode interfaces do not expose a reliable per-application bandwidth cap, stop at a capability/feasibility result. Do not claim native throttling exists merely because a QoS API can mark or prioritize traffic.
6. Do not ship a PowerShell wrapper as "native bindings." If the only supported way to manage Policy-based QoS on the target Windows versions is through the supported NetQos/Group Policy management tooling, document that limitation and request an explicit product decision before adopting it as a fallback.
7. Do not implement a custom WFP callout or NDIS driver in this feature. Such a driver would require a separate architecture, signing, installer, security review, and maintenance decision.

**Capability gate:** bandwidth throttling is not complete until a real Windows integration test demonstrates the configured per-application rate under sustained traffic, verifies that unrelated applications are not capped, and confirms policy persistence/removal. If this gate cannot be met with documented user-mode Windows interfaces, show the control as unsupported rather than displaying a false active state.

## Feature 1 — Replace MainWindow Float button with Firewall

### User experience

- Remove the Float button from the MainWindow SVG and replace it with a **Firewall** button in the same general action area.
- Clicking Firewall opens a separate, compact, frameless Firewall widget window consistent with SpeedView's visual style.
- The MainWindow no longer uses that button to enter floating mode.
- Preserve the existing Float mode implementation and its settings/shortcuts for compatibility unless a separate cleanup is approved. The requested UI change is to replace the visible button, not silently delete the floating-window feature.
- Add a keyboard shortcut for Firewall only if it does not conflict with existing shortcuts.

### Firewall widget

The widget should show discoverable installed desktop applications and their current SpeedView-managed firewall state.

Each application row should contain:

- Application name and icon when available.
- Executable path (available in row details or tooltip).
- Current rule state: Allowed, Blocked, or No SpeedView rule / System-managed.
- An **Allow** action.
- A **Disable** action (meaning block this application's network access, not disable the Windows Firewall service).

Required behavior:

1. Discover installed applications using supported Windows sources, such as Start Menu shortcuts and uninstall registry entries. Resolve shortcuts to executable paths where possible.
2. Include currently active network processes where executable paths can be resolved, even if they are portable apps.
3. De-duplicate entries by canonical executable path, not display name alone.
4. Clearly identify entries whose executable path cannot be resolved; do not create a firewall rule for an ambiguous path.
5. Read existing Windows Defender Firewall rules and distinguish SpeedView-created rules from rules created by Windows or other software.
6. Allow creates or enables a narrowly scoped outbound and inbound allow rule for the selected executable, where supported by Windows Firewall.
7. Disable creates or enables a narrowly scoped block rule for the selected executable. It must not turn off Windows Defender Firewall globally.
8. Use stable, application-specific rule names/group identifiers so repeated actions update existing SpeedView rules instead of creating duplicates.
9. Show action progress and the actual result. If elevation is required, request administrator approval through a controlled elevated helper or clearly explain how to relaunch elevated.
10. If the user cancels UAC, the operation fails, the firewall service is unavailable, or a rule cannot be changed, show a clear error and leave the displayed state unchanged.
11. Provide a way to return an app to Windows/default behavior by removing only the rules created by SpeedView for that executable.
12. Refresh the list and rule state without freezing the UI.

### Firewall safety and precedence

- Never disable the Windows Firewall service or globally switch off firewall profiles.
- Never delete or modify rules created by Windows, security products, or other applications.
- Use application path scoping and explicit profile/direction settings; avoid broad port or IP rules.
- Explain that pre-existing higher-priority or conflicting rules may affect the effective result. Display the SpeedView rule state separately from any claim that all traffic is guaranteed to be allowed/blocked.
- Do not claim that a rule is active until Windows confirms it was created/enabled.
- Keep all privileged operations behind a narrow, validated interface. Do not interpolate untrusted app paths into shell command strings; use safe argument serialization or Windows APIs.
- Store only SpeedView rule identifiers and metadata needed to manage its own rules.

### Suggested implementation files

- New: `speedview/ui/firewall_window.py`
- New: `speedview/models/firewall_app.py` (or equivalent typed application/rule model)
- New: `speedview/services/firewall_service.py`
- Update: `speedview/ui/main_window.py`
- Update: `speedview/ui/resources/svg_templates.py` (MainWindow action button artwork/hit region)
- Tests: `tests/test_firewall_service.py`, `tests/test_firewall_window.py`, and MainWindow interaction tests

Keep Windows-specific firewall operations behind a service/provider boundary. The primary implementation must use the documented Windows Firewall COM interfaces described in the Windows-native integration section; PowerShell/netsh are not the default provider.

## Feature 2 — Per-application bandwidth throttling in Data Usage

### User experience

Extend the existing Data Usage window rather than creating a separate network-control application.

Add an application selection/action area that allows the user to:

- Select an application from the usage list.
- View its current usage and whether a limit is configured.
- Set a maximum bandwidth value and unit (for example Kbps or Mbps).
- Apply, update, or remove the selected application's limit.
- See the effective limit, traffic direction, status, and last operation result.

The action must be explicit and reversible. Require confirmation before applying a restrictive limit, and make it clear when a limit is active.

### Required behavior

1. Reuse the existing Data Usage app list as the primary selection source, while also allowing selection of a currently discovered network application when it has not yet accumulated usage.
2. Resolve the selected app to a canonical executable path and stable identity. Do not apply a policy based only on a process display name.
3. Validate the limit as a positive finite value, enforce sensible minimum/maximum values, and convert units without integer overflow or silent rounding to zero.
4. Persist the user's per-app limit configuration so it survives application restarts.
5. Apply and remove policies through a dedicated bandwidth-control service backed by a documented Windows-native provider; do not put operating-system commands in the dialog.
6. Show whether the feature is unsupported, requires elevation, is pending, active, or failed on the current Windows version.
7. Reconcile saved policies with actual OS state at startup. Do not display a saved limit as active if the operating system no longer has the policy.
8. Clean up only SpeedView-owned policies when the user removes a limit or uninstalls the application, subject to explicit uninstall behavior.
9. Keep usage collection and speed monitoring functioning even when throttling is unsupported or disabled.
10. Make clear that usage attribution and bandwidth enforcement are separate: an estimated usage row must not be presented as proof that the OS throttle is accounting bytes for that process.

### Windows enforcement constraint

Windows Defender Firewall allow/block rules do not implement bandwidth throttling. The implementation must use a separate Windows traffic-control mechanism.

- Investigate documented Windows Policy-based QoS management interfaces and native QoS APIs as a feasibility spike. Do not assume the Win32 QoS flow API provides rate limiting; use only a documented interface that can create, query, and remove an executable-scoped bandwidth cap.
- Treat outbound and inbound limits as separate capabilities. Do not promise symmetrical upload/download throttling unless a tested provider can enforce both directions for a specific application.
- If the initial Windows QoS provider supports only outbound throttling, expose that honestly as an **Upload / outbound limit**. Mark download/inbound limiting as unsupported rather than presenting a control that does nothing.
- Do not introduce a packet-filter driver or third-party traffic-shaping dependency in the first implementation. A Windows Filtering Platform callout/driver would materially increase installation, signing, compatibility, and security complexity and should require a separate product decision.
- If a reliable supported provider cannot be implemented, ship the UI as unavailable/unsupported with a clear explanation; do not simulate throttling by changing displayed speeds or pausing usage collection.

### Suggested implementation files

- New: `speedview/platform/windows/firewall_com_provider.py` (Windows Firewall COM binding)
- New: `speedview/platform/windows/qos_provider.py` (native QoS feasibility/provider boundary; only implement a real supported limiter)
- New: `speedview/platform/windows/com_runtime.py` (COM apartment lifecycle/helper, if needed)
- New: `speedview/services/bandwidth_limit_service.py`
- New: `speedview/models/bandwidth_policy.py`
- Update: `speedview/ui/data_usage_dialog.py`
- Update: `speedview/models/data_usage.py` only as needed for app identity/metadata; do not mix traffic shaping into SQLite accounting.
- Tests: `tests/test_bandwidth_limit_service.py`, Data Usage UI tests, and Windows integration tests

## Shared application identity and services

Firewall rules and bandwidth policies both need a trustworthy executable identity. Introduce a small shared application model rather than separately guessing app names in each window.

Minimum fields:

- Display name
- Canonical executable path (required before applying an OS policy)
- Optional icon/resource path
- Optional publisher/product metadata
- Discovery source
- Process ID when the app is currently running (transient only)
- Firewall rule state
- Bandwidth policy state

Do not treat PID as a permanent app identity; PIDs change between launches. Persist canonical paths and policy identifiers, and revalidate paths before applying a rule.

Keep the implementation modular and small:

```text
speedview/
├── models/
│   ├── firewall_app.py
│   └── bandwidth_policy.py
├── services/
│   ├── firewall_service.py
│   └── bandwidth_limit_service.py
└── ui/
    ├── firewall_window.py
    └── data_usage_dialog.py
```

Do not refactor the whole application into a new platform architecture for these features.

## Implementation phases

| Phase | Work | Completion criteria |
|---|---|---|
| 1 | MainWindow button replacement | Float hit region/artwork is replaced by Firewall; Firewall opens as a separate widget; existing Float mode remains available through its existing supported path; no click-region overlap |
| 2 | Firewall discovery and read-only state | Installed/active app discovery works; executable paths are canonicalized; duplicates are removed; existing firewall state is shown without modifying system rules |
| 3 | Windows Firewall COM provider | COM-based app rules can be created, updated, queried, and removed; rule read-back verification passes; elevation failures are handled; unrelated rules remain untouched |
| 4 | Data Usage app selection and limit UI | User can select an app, enter a limit, see units/direction/status, and remove a saved limit; unsupported capability is clearly reported |
| 5 | Native Windows QoS feasibility and provider | Prove a documented Windows-native user-mode interface can enforce the per-app rate; if proven, implement/read-back/reconcile it; otherwise mark throttling unsupported and request a separate decision before any fallback/driver approach |
| 6 | Regression, UX and packaging | UI remains responsive; app lifecycle and uninstall cleanup are tested; documentation accurately describes Windows/version/elevation limitations |

## Regression and acceptance tests

### MainWindow / Firewall navigation

- Firewall button occupies the former Float button action region and opens the Firewall widget.
- Clicking the former Float region no longer opens floating mode.
- Test Network, Settings, Data Usage, minimize, and close hit regions still work.
- SVG scaling does not shift hit targets.
- Firewall window can be opened repeatedly without duplicate windows or leaked workers.
- Existing Float mode still works through its retained supported path.
- Closing the Firewall widget does not close SpeedView or stop monitoring.

### Firewall service

- Discovery handles paths with spaces, Unicode, and long paths.
- Duplicate shortcuts/registry entries resolve to one executable entry.
- Unresolvable and missing executable paths cannot receive rules.
- Allow and Disable are idempotent and do not create duplicate rules.
- Removing a SpeedView rule does not touch third-party or Windows rules.
- UAC cancellation, access denied, unavailable firewall service, and malformed paths produce visible failures.
- A rule's displayed state is based on a fresh OS query, not optimistic UI state.
- Existing conflicting rules are not silently reported as guaranteed effective access.

### Data Usage / bandwidth control

- Selecting an app with and without prior usage works.
- Invalid, zero, negative, NaN, infinite, and out-of-range limits are rejected.
- Applying, updating, and removing a policy updates persistent configuration and verified OS state.
- Restart reconciliation distinguishes configured, active, missing, and failed policies.
- Unsupported inbound/download limiting is clearly identified.
- Failed or cancelled elevation never displays a false active status.
- Usage collection continues while a policy is applied, removed, or unsupported.
- Estimated per-app usage remains labelled as estimated until replaced by genuine per-process accounting.

### Cross-cutting quality

- No privileged operation runs on the Qt GUI thread.
- All worker threads are bounded, cancellable where possible, and shut down cleanly.
- Firewall operations use the Windows Firewall COM provider as the primary path; COM initialization and release are correct per worker thread.\n- No undocumented registry edits or shell-command concatenation are used for firewall or QoS policy changes.\n- Any explicitly approved fallback is isolated, logged, safely serialized, and tested separately.
- Windows integration tests run on supported Windows versions; mocked provider tests run in ordinary CI.
- No changes to updater, installer, or unrelated network-monitor behavior are bundled into these feature commits unless required and separately tested.

## Explicit non-goals

The following are outside this SpeedView feature plan:

- Enterprise network monitoring or centralized fleet management.
- SNMP polling, syslog collection, router/switch configuration, or network topology discovery.
- Remote administration agents, multi-site dashboards, and cloud control planes.
- Bandwidth shaping for other devices on the LAN.
- Kernel packet-filter drivers or a custom VPN/proxy traffic tunnel in the initial release.
- Replacing the existing SpeedView MainWindow with a large multi-page admin console.

## Definition of done

The work is complete when the MainWindow has a working Firewall entry point in place of the visible Float button; the Firewall widget uses documented Windows Firewall COM bindings to list discoverable apps and safely manage only SpeedView-owned allow/block rules; and Data Usage can configure, apply, verify, and remove a per-app bandwidth limit using a proven documented Windows-native QoS mechanism. If no supported user-mode native rate-limiting interface is available, the bandwidth control must remain explicitly unsupported until a separate fallback/driver decision is approved. Unsupported directions and permission limitations must be communicated honestly. Existing monitoring, tray, floating mode, network testing, settings, and usage history must continue to work.

## Implementation status & Windows-native findings

- **Windows Integration Layer (`speedview/platform/windows/`)**:
  - `com_runtime.py`: Thread-safe `com_apartment()` (`CoInitializeEx`/`CoUninitialize`), HRESULT mapping (`AccessDeniedError`, `ElevationCancelledError`, `ServiceUnavailableError`), `advapi32` service status inspection (`MpsSvc`, `Psched`), and controlled elevated COM helper dispatch (`main.py --elevated-op <json>` via `ShellExecuteExW("runas")`, zero shell string interpolation and zero PowerShell scripts).
  - `firewall_com_provider.py`: Uses `HNetCfg.FwPolicy2` (`INetFwPolicy2`), `INetFwRules`, `INetFwRule`, `WScript.Shell`, and `winreg` to inspect profiles/GPO state, enumerate rules, write explicit inbound/outbound SpeedView-owned rules (`Grouping = "SpeedView Network Monitor"`), and perform mandatory COM read-back verification.
  - `qos_provider.py`: Evaluates `qwave.dll` (`QOSSetFlow` / `QOSAddSocketToFlow`) and confirms it only controls caller-owned sockets / DSCP hints rather than arbitrary external app caps (`evaluate_qwave_feasibility()`). Implements `WbemScripting.SWbemLocator` against `ROOT\StandardCimv2\MSFT_NetQosPolicySettingData` (`ThrottleRateAction` uint64 bytes/sec = `bits_per_second // 8`) with Windows Home `EditionID` rejection, `Psched` packet scheduler validation, **Upload / Outbound only** enforcement (Download/Inbound explicitly unsupported without a kernel driver), and CIM read-back verification.
  - **Verification**: Mocked COM/WMI provider suites live in `tests/test_firewall_service.py` and `tests/test_bandwidth_limit_service.py`; live host COM/WMI + sustained upload throughput capability-gate tests live in `tests/test_windows_integration.py` (gated on Windows with `SPEEDVIEW_RUN_WIN_INTEGRATION=1`).
- **WinDivert bidirectional shaping (`windivert_engine.py` / `windivert_provider.py`)**:
  - `windivert_engine.py`: Persistent elevated helper (`main.py --windivert-engine`) that captures `tcp or udp` through the signed WinDivert driver bundled with `pydivert` (no custom kernel driver), attributes packets to processes via the `psutil.net_connections` 4-tuple table, resolves canonical exe identity, and enforces per-direction token buckets (drop-based shaping) for **both upload and download**. Rules hot-reload from `bandwidth_policies.json` (~1s); heartbeat/status JSON at `windivert_engine.json`; graceful stop via `windivert_engine.stop`. The WinDivert handle is closed entirely when no rules exist (zero overhead idle).
  - `windivert_provider.py`: Capability probe (Windows + pydivert + bundled `WinDivert64.dll`/`.sys`), single-UAC detached launch via `launch_elevated_detached()` (`ShellExecuteExW runas`, no request/response), heartbeat freshness + PID liveness checks, and best-effort engine stop.
  - `bandwidth_limit_service.py`: `enable_windivert=True` opt-in; when the engine path is available, `apply_limit` persists the policy, starts the engine, and confirms rule load from the heartbeat before reporting ACTIVE (direction = "both"). Policy-based QoS remains the automatic fallback for Upload/Outbound-only hosts. Reconciliation distinguishes engine-down (CONFIGURED), rule-missing (MISSING), and rate-mismatch honestly.
  - **Known limits**: shaping is drop-based (TCP retransmits absorb the cap; UDP loses packets); packets from processes whose exe path cannot be resolved (e.g. elevated/system processes) pass through unshaped; some AV/EDR products heuristically flag `WinDivert64.sys` (e.g. `Misleading:Win32/Malgent!AMTB`) and must allow-list it; the engine does not survive reboot until re-applied (one UAC prompt per session).

