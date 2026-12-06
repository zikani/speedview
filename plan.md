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

Keep Windows-specific firewall operations behind a service/provider boundary so the UI does not execute PowerShell or netsh commands directly.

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
5. Apply and remove policies through a dedicated bandwidth-control service; do not put operating-system commands in the dialog.
6. Show whether the feature is unsupported, requires elevation, is pending, active, or failed on the current Windows version.
7. Reconcile saved policies with actual OS state at startup. Do not display a saved limit as active if the operating system no longer has the policy.
8. Clean up only SpeedView-owned policies when the user removes a limit or uninstalls the application, subject to explicit uninstall behavior.
9. Keep usage collection and speed monitoring functioning even when throttling is unsupported or disabled.
10. Make clear that usage attribution and bandwidth enforcement are separate: an estimated usage row must not be presented as proof that the OS throttle is accounting bytes for that process.

### Windows enforcement constraint

Windows Defender Firewall allow/block rules do not implement bandwidth throttling. The implementation must use a separate Windows traffic-control mechanism.

- Investigate Windows Policy-based QoS / Group Policy QoS as the initial no-kernel-driver option. It can apply executable-scoped throttling in supported configurations, but its enforcement characteristics and traffic direction must be verified on supported Windows editions.
- Treat outbound and inbound limits as separate capabilities. Do not promise symmetrical upload/download throttling unless a tested provider can enforce both directions for a specific application.
- If the initial Windows QoS provider supports only outbound throttling, expose that honestly as an **Upload / outbound limit**. Mark download/inbound limiting as unsupported rather than presenting a control that does nothing.
- Do not introduce a packet-filter driver or third-party traffic-shaping dependency in the first implementation. A Windows Filtering Platform callout/driver would materially increase installation, signing, compatibility, and security complexity and should require a separate product decision.
- If a reliable supported provider cannot be implemented, ship the UI as unavailable/unsupported with a clear explanation; do not simulate throttling by changing displayed speeds or pausing usage collection.

### Suggested implementation files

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
| 3 | Firewall Allow / Disable actions | SpeedView-owned per-app rules can be created, updated, queried, and removed; elevation failures are handled; unrelated firewall rules remain untouched |
| 4 | Data Usage app selection and limit UI | User can select an app, enter a limit, see units/direction/status, and remove a saved limit; unsupported capability is clearly reported |
| 5 | Windows bandwidth provider | A tested OS mechanism enforces the supported per-app direction; no fake success; policies survive restart and reconcile with OS state |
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
- OS command arguments are safely serialized; no app path is concatenated into executable shell text.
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

The work is complete when the MainWindow has a working Firewall entry point in place of the visible Float button; the Firewall widget can safely list discoverable apps and manage only SpeedView-owned allow/block rules; and Data Usage can configure, apply, verify, and remove a per-app bandwidth limit using a real supported Windows enforcement mechanism. Unsupported directions and permission limitations must be communicated honestly. Existing monitoring, tray, floating mode, network testing, settings, and usage history must continue to work.
