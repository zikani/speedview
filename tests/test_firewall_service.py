import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from speedview.models.firewall_app import FirewallRuleState
from speedview.platform.windows.com_runtime import (
    AccessDeniedError,
    ElevationCancelledError,
    HRESULT_ACCESS_DENIED,
    HRESULT_EPT_NOT_REGISTERED,
    HRESULT_ERROR_CANCELLED,
    ServiceUnavailableError,
    WindowsProviderError,
    map_com_exception,
)
from speedview.platform.windows.firewall_com_provider import (
    NET_FW_ACTION_ALLOW,
    NET_FW_ACTION_BLOCK,
    NET_FW_PROFILE2_ALL,
    NET_FW_PROFILE2_DOMAIN,
    NET_FW_PROFILE2_PRIVATE,
    NET_FW_PROFILE2_PUBLIC,
    NET_FW_RULE_DIR_IN,
    NET_FW_RULE_DIR_OUT,
    SPEEDVIEW_FIREWALL_GROUP,
    WindowsFirewallComProvider,
)
from speedview.platform.windows.network_kill import terminate_executable_connections
from speedview.platform.windows.wfp_provider import WindowsWfpProvider, build_wfp_filter_uuids
from speedview.services.firewall_service import FirewallOverrideStore, FirewallService
from speedview.services.win_ops import InvalidExecutableError


class _FakeFwRule:
    """In-memory INetFwRule COM object."""

    def __init__(self, **kwargs):
        self.Name = kwargs.get("Name", "")
        self.Description = kwargs.get("Description", "")
        self.ApplicationName = kwargs.get("ApplicationName", "")
        self.Protocol = kwargs.get("Protocol", 256)
        self.Direction = kwargs.get("Direction", NET_FW_RULE_DIR_OUT)
        self.Action = kwargs.get("Action", NET_FW_ACTION_ALLOW)
        self.Profiles = kwargs.get("Profiles", NET_FW_PROFILE2_ALL)
        self.Grouping = kwargs.get("Grouping", "")
        self.EdgeTraversal = kwargs.get("EdgeTraversal", False)
        self.Enabled = kwargs.get("Enabled", True)


class _FakeFwRulesCollection:
    """In-memory INetFwRules COM collection supporting Item/Add/Remove and iteration."""

    def __init__(self, rules=None):
        self._rules = list(rules or [])
        self.corrupt_next_write = False
        self.drop_next_write = False

    def __iter__(self):
        return iter(list(self._rules))

    def Item(self, name):
        for r in self._rules:
            if r.Name == name:
                return r
        raise KeyError(name)

    def Add(self, rule):
        if self.drop_next_write:
            return
        if self.corrupt_next_write:
            rule.Action = NET_FW_ACTION_ALLOW if rule.Action == NET_FW_ACTION_BLOCK else NET_FW_ACTION_BLOCK
        self._rules = [r for r in self._rules if r.Name != rule.Name]
        self._rules.append(rule)

    def Remove(self, name):
        self._rules = [r for r in self._rules if r.Name != name]


class _FakeFwPolicy2:
    """In-memory INetFwPolicy2 COM object."""

    def __init__(self, rules=None, active_mask=NET_FW_PROFILE2_PRIVATE, profiles_enabled=None):
        self.Rules = _FakeFwRulesCollection(rules)
        self.CurrentProfileTypes = active_mask
        self._profiles_enabled = dict(
            profiles_enabled
            or {
                1: True,
                2: True,
                4: True,
            }
        )
        self.gpo_locked_profiles = set()

    def FirewallEnabled(self, profile_bit):
        return bool(self._profiles_enabled.get(profile_bit, False))

    def SetFirewallEnabled(self, profile_bit, enabled):
        if profile_bit in self.gpo_locked_profiles:
            return
        self._profiles_enabled[profile_bit] = bool(enabled)


class _FakeShortcut:
    def __init__(self, target_path, icon_location=""):
        self.TargetPath = target_path
        self.IconLocation = icon_location


class _FakeWScriptShell:
    def __init__(self, lnk_map=None):
        self.lnk_map = dict(lnk_map or {})

    def CreateShortcut(self, lnk_path):
        info = self.lnk_map.get(lnk_path)
        if info is None:
            return _FakeShortcut("", "")
        return _FakeShortcut(info.get("target", ""), info.get("icon", ""))


class _ComHub:
    """Routes ProgID COM dispatches to fake INetFwPolicy2, INetFwRule, and WScript.Shell objects."""

    def __init__(self, external_rules=None, lnk_map=None, service_running=True, admin=True):
        self.policy = _FakeFwPolicy2(rules=external_rules)
        self.shell = _FakeWScriptShell(lnk_map=lnk_map)
        self.service_running = service_running
        self.admin = admin
        self.raise_on_mutation = None
        self.elevated_calls = []

    def dispatch(self, prog_id):
        if prog_id == "HNetCfg.FwPolicy2":
            if self.raise_on_mutation is not None:
                raise self.raise_on_mutation
            return self.policy
        if prog_id == "HNetCfg.FWRule":
            return _FakeFwRule()
        if prog_id == "WScript.Shell":
            return self.shell
        raise KeyError(prog_id)

    def elevated_runner(self, op_name, payload=None):
        self.elevated_calls.append((op_name, dict(payload or {})))
        if self.raise_on_mutation is not None:
            raise self.raise_on_mutation
        elevated_provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _svc: self.service_running,
            service_start_fn=self._start_svc,
            is_admin_fn=lambda: True,
            com_factory=self.dispatch,
        )
        if op_name == "firewall_upsert":
            p = payload or {}
            rules = elevated_provider.upsert_app_rules(
                executable_path=p["executable_path"],
                display_name=p["display_name"],
                rule_prefix=p["rule_prefix"],
                action=p["action"],
            )
            overridden = []
            if p.get("override_conflicts"):
                conflict_action = "Allow" if p["action"] == "Block" else "Block"
                overridden = elevated_provider.set_external_rules_enabled(
                    executable_path=p["executable_path"],
                    action_filter=conflict_action,
                    enabled=False,
                )
            return {
                "ok": True,
                "rules": rules,
                "overridden_rules": overridden,
                "wfp_filters": 4 if p.get("use_wfp") and p["action"] == "Block" else 0,
                "terminated_connections": 2 if p.get("kill_connections") and p["action"] == "Block" else 0,
            }
        if op_name == "firewall_remove":
            p = payload or {}
            elevated_provider.remove_app_rules(p["rule_prefix"])
            if p.get("restore_rules"):
                elevated_provider.set_external_rules_enabled(
                    executable_path=p.get("executable_path", ""),
                    enabled=True,
                    rule_names=p["restore_rules"],
                )
            return {"ok": True}
        if op_name == "firewall_cleanup":
            removed = elevated_provider.cleanup_all_rules()
            return {"ok": True, "removed": removed}
        if op_name == "firewall_profile_set":
            p = payload or {}
            snap = elevated_provider.set_profile_enabled(p["profile"], bool(p["enabled"]))
            return {"ok": True, "profiles_enabled": snap.profiles_enabled}
        if op_name == "firewall_service_start":
            snap = elevated_provider.start_firewall_service()
            return {"ok": True, "service_running": snap.service_running}
        raise ValueError(op_name)

    def _start_svc(self, _name):
        self.service_running = True
        return True


class TestFirewallService(unittest.TestCase):
    def test_discovery_handles_spaces_unicode_long_paths_dedup_and_ambiguous(self):
        long_path = "\\\\?\\C:\\Program Files (x86)\\Very Long Path Folder\\My App Tool.exe"
        unicode_path = "C:\\Users\\Jörg Dürr\\Apps\\Chät.exe"
        space_path = "C:\\Program Files\\My Browser\\browser.exe"

        valid_paths = {
            "C:\\Program Files\\My Browser\\browser.exe",
            "C:\\Users\\Jörg Dürr\\Apps\\Chät.exe",
            long_path,
            "D:\\Portable\\nettool.exe",
        }
        valid_lower = {p.lower() for p in valid_paths}

        with tempfile.TemporaryDirectory() as tmpdir:
            start_dir = os.path.join(tmpdir, "Microsoft", "Windows", "Start Menu", "Programs")
            os.makedirs(start_dir, exist_ok=True)
            lnk_browser = os.path.join(start_dir, "My Browser.lnk")
            lnk_chat = os.path.join(start_dir, "Chät Messenger.lnk")
            lnk_broken = os.path.join(start_dir, "Broken Shortcut.lnk")
            for p in (lnk_browser, lnk_chat, lnk_broken):
                with open(p, "wb") as f:
                    f.write(b"lnk")

            hub = _ComHub(
                lnk_map={
                    lnk_browser: {"target": space_path, "icon": f"{space_path},0"},
                    lnk_chat: {"target": unicode_path, "icon": unicode_path},
                    lnk_broken: {"target": "C:\\Missing\\ghost.exe", "icon": ""},
                },
                admin=True,
            )

            provider = WindowsFirewallComProvider(
                platform_name="Windows",
                service_check_fn=lambda _svc: True,
                is_admin_fn=lambda: True,
                com_factory=hub.dispatch,
            )

            # Supplement Start Menu COM discovery with extra registry/portable entries
            orig_discover = provider.discover_installed_apps

            def _combined_discover():
                # Ignore unrelated applications installed on the Windows CI host.
                # This test owns the temporary Start Menu fixture and adds registry
                # records explicitly below, so host registry contents must not leak in.
                items = [
                    item for item in orig_discover()
                    if item.get("discovery_source") == "start_menu"
                ]
                items.extend(
                    [
                        {
                            "display_name": "My Browser (Uninstall)",
                            "executable_path": "c:/program files/my browser/../my browser/browser.exe",
                            "icon_path": f"{space_path},0",
                            "publisher": "Browser Corp",
                            "discovery_source": "registry",
                        },
                        {
                            "display_name": "Long Path Tool",
                            "executable_path": long_path,
                            "discovery_source": "registry",
                        },
                    ]
                )
                return items

            conns = [
                SimpleNamespace(pid=101),
                SimpleNamespace(pid=202),
                SimpleNamespace(pid=303),
            ]

            def proc_factory(pid):
                if pid == 101:
                    return SimpleNamespace(name=lambda: "browser.exe", exe=lambda: space_path)
                if pid == 202:
                    return SimpleNamespace(name=lambda: "nettool.exe", exe=lambda: "D:\\Portable\\nettool.exe")
                return SimpleNamespace(
                    name=lambda: "protected_svc.exe",
                    exe=lambda: (_ for _ in ()).throw(PermissionError("Access denied")),
                )

            with patch.dict(os.environ, {"PROGRAMDATA": tmpdir, "APPDATA": ""}, clear=False), \
                 patch.object(provider, "discover_installed_apps", side_effect=_combined_discover):
                svc = FirewallService(
                    provider=provider,
                    platform_name="Windows",
                    path_exists_fn=lambda p: p.lower() in valid_lower,
                    net_connections_fn=lambda kind="inet": conns,
                    process_factory=proc_factory,
                )
                apps, fw_available, err = svc.refresh_apps()

            self.assertTrue(fw_available)
            self.assertIn("Private profile", err)

            resolvable = [a for a in apps if a.is_resolvable]
            ambiguous = [a for a in apps if not a.is_resolvable]

            self.assertEqual(len(resolvable), 4)
            self.assertEqual(len(ambiguous), 2)

            browser = next(a for a in resolvable if "browser.exe" in a.executable_path.lower())
            self.assertEqual(browser.pids, [101])
            self.assertEqual(set(browser.discovery_sources), {"start_menu", "registry", "active_network"})
            for amb in ambiguous:
                self.assertEqual(amb.firewall_state, FirewallRuleState.AMBIGUOUS)

    def test_unresolvable_missing_and_malformed_paths_cannot_receive_rules(self):
        hub = _ComHub()
        provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _svc: True,
            is_admin_fn=lambda: True,
            com_factory=hub.dispatch,
        )
        svc = FirewallService(
            provider=provider,
            platform_name="Windows",
            path_exists_fn=lambda _p: False,
        )

        for bad in ("", "   ", "relative.exe", "C:\\bad|pipe.exe", "C:\\missing.exe", "C:\\dir\\app.exe;whoami"):
            with self.assertRaises(InvalidExecutableError):
                svc.allow_app(bad, "Bad")
            with self.assertRaises(InvalidExecutableError):
                svc.block_app(bad, "Bad")

        self.assertEqual(list(hub.policy.Rules), [])

    def test_com_allow_block_reset_idempotency_and_external_rule_preservation(self):
        app_exe = "C:\\Program Files\\Vendor App\\app.exe"
        other_exe = "C:\\Program Files\\Other\\other.exe"
        external_rules = [
            _FakeFwRule(
                Name="Windows Core Rule",
                Grouping="Core Networking",
                Enabled=True,
                Direction=NET_FW_RULE_DIR_OUT,
                Action=NET_FW_ACTION_ALLOW,
                ApplicationName=app_exe,
            ),
            _FakeFwRule(
                Name="ThirdParty_Guard",
                Grouping="Security Suite",
                Enabled=True,
                Direction=NET_FW_RULE_DIR_IN,
                Action=NET_FW_ACTION_BLOCK,
                ApplicationName=other_exe,
            ),
        ]
        hub = _ComHub(external_rules=external_rules, admin=True)
        hub.policy.CurrentProfileTypes = NET_FW_PROFILE2_PRIVATE | NET_FW_PROFILE2_PUBLIC

        provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _svc: True,
            is_admin_fn=lambda: True,
            com_factory=hub.dispatch,
        )
        with patch.object(
            provider,
            "discover_installed_apps",
            return_value=[{"display_name": "Vendor App", "executable_path": app_exe, "discovery_source": "registry"}],
        ):
            svc = FirewallService(
                provider=provider,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
                net_connections_fn=lambda kind="inet": [],
            )

            apps, available, profile_note = svc.refresh_apps()
            self.assertTrue(available)
            self.assertIn("Private, Public", profile_note)
            self.assertEqual(apps[0].firewall_state, FirewallRuleState.UNMANAGED)
            self.assertTrue(apps[0].has_external_rules)
            self.assertIn("Windows Core Rule", apps[0].external_rule_summary)

            # Allow twice -> idempotent, exactly 2 SpeedView COM rules (Inbound + Outbound)
            verified1 = svc.allow_app(app_exe, "Vendor App")
            verified2 = svc.allow_app(app_exe, "Vendor App")
            self.assertEqual(verified1.firewall_state, FirewallRuleState.ALLOWED)
            self.assertEqual(verified2.firewall_state, FirewallRuleState.ALLOWED)

            sv_rules = [r for r in hub.policy.Rules if r.Grouping == SPEEDVIEW_FIREWALL_GROUP]
            self.assertEqual(len(sv_rules), 2)
            self.assertEqual({r.Direction for r in sv_rules}, {NET_FW_RULE_DIR_IN, NET_FW_RULE_DIR_OUT})
            self.assertTrue(all(r.Action == NET_FW_ACTION_ALLOW and r.Profiles == NET_FW_PROFILE2_ALL for r in sv_rules))

            # Disable (block) updates the same 2 COM rules in place
            blocked = svc.block_app(app_exe, "Vendor App")
            self.assertEqual(blocked.firewall_state, FirewallRuleState.BLOCKED)
            sv_rules = [r for r in hub.policy.Rules if r.Grouping == SPEEDVIEW_FIREWALL_GROUP]
            self.assertEqual(len(sv_rules), 2)
            self.assertTrue(all(r.Action == NET_FW_ACTION_BLOCK for r in sv_rules))

            # Reset removes ONLY SpeedView rules; Windows/3rd-party rules stay untouched
            reset_res = svc.remove_app_rule(app_exe)
            self.assertEqual(reset_res.firewall_state, FirewallRuleState.UNMANAGED)
            sv_rules_after = [r for r in hub.policy.Rules if r.Grouping == SPEEDVIEW_FIREWALL_GROUP]
            self.assertEqual(len(sv_rules_after), 0)
            self.assertEqual(len(list(hub.policy.Rules)), 2)

            # Cleanup all SpeedView rules
            svc.block_app(app_exe, "Vendor App")
            removed = svc.cleanup_all_rules()
            self.assertEqual(removed, 2)
            self.assertEqual(len(list(hub.policy.Rules)), 2)

    def test_gpo_disabled_profile_summary_com_readback_mismatch_and_elevation_paths(self):
        app_exe = "C:\\Apps\\sample.exe"
        hub = _ComHub(admin=False)
        # Active profile disabled by GPO
        hub.policy._profiles_enabled[NET_FW_PROFILE2_PRIVATE] = False

        provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _svc: hub.service_running,
            is_admin_fn=lambda: hub.admin,
            elevated_runner=hub.elevated_runner,
            com_factory=hub.dispatch,
        )
        with patch.object(
            provider,
            "discover_installed_apps",
            return_value=[{"display_name": "Sample", "executable_path": app_exe, "discovery_source": "registry"}],
        ):
            svc = FirewallService(
                provider=provider,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
                net_connections_fn=lambda kind="inet": [],
            )

            apps, avail, note = svc.refresh_apps()
            self.assertTrue(avail)
            self.assertIn("disabled for active profile by system/GPO", note)

            # Non-admin invokes elevated_runner with JSON op + COM read-back verification
            allowed = svc.allow_app(app_exe, "Sample")
            self.assertEqual(allowed.firewall_state, FirewallRuleState.ALLOWED)
            self.assertEqual(hub.elevated_calls[0][0], "firewall_upsert")
            self.assertEqual(hub.elevated_calls[0][1]["executable_path"], app_exe)

            # UAC cancellation stops mutation and propagates ElevationCancelledError
            hub.raise_on_mutation = ElevationCancelledError("UAC cancelled")
            with self.assertRaises(ElevationCancelledError):
                svc.block_app(app_exe, "Sample")

            # Verify COM read-back catches silent drop or corrupted rule action on new Add()
            hub.raise_on_mutation = None
            hub.admin = True
            svc.remove_app_rule(app_exe)
            hub.policy.Rules.corrupt_next_write = True
            with self.assertRaises(WindowsProviderError):
                svc.block_app(app_exe, "Sample")
            hub.policy.Rules.corrupt_next_write = False

            svc.remove_app_rule(app_exe)
            hub.policy.Rules.drop_next_write = True
            with self.assertRaises(WindowsProviderError):
                svc.allow_app(app_exe, "Sample")
            hub.policy.Rules.drop_next_write = False

            # Firewall service MpsSvc down
            hub.service_running = False
            apps, available, err = svc.refresh_apps()
            self.assertFalse(available)
            self.assertIn("MpsSvc", err)
            self.assertEqual(apps[0].firewall_state, FirewallRuleState.UNAVAILABLE)

    def test_com_hresult_exception_mapping(self):
        acc_err = map_com_exception(RuntimeError(HRESULT_ACCESS_DENIED, "Access is denied"), "Rule write")
        self.assertIsInstance(acc_err, AccessDeniedError)
        self.assertEqual(acc_err.hresult, HRESULT_ACCESS_DENIED)

        cancel_err = map_com_exception(RuntimeError(HRESULT_ERROR_CANCELLED, "The operation was cancelled by the user"), "UAC")
        self.assertIsInstance(cancel_err, ElevationCancelledError)

        svc_err = map_com_exception(RuntimeError(HRESULT_EPT_NOT_REGISTERED, "There are no more endpoints available"), "Firewall")
        self.assertIsInstance(svc_err, ServiceUnavailableError)

    def test_non_windows_host_reports_unavailable_without_faking_rules(self):
        svc = FirewallService(platform_name="Linux", net_connections_fn=lambda kind="inet": [])
        apps, available, err = svc.refresh_apps()
        self.assertFalse(available)
        self.assertIn("Windows", err)
        self.assertEqual(apps, [])
        with tempfile.NamedTemporaryFile(suffix=".exe") as tmp:
            with self.assertRaises(ServiceUnavailableError):
                svc.allow_app(tmp.name, "Tmp")

    def test_firewall_profile_enable_disable_gpo_lock_and_service_recovery(self):
        hub = _ComHub(admin=False, service_running=False)
        provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _svc: hub.service_running,
            service_start_fn=hub._start_svc,
            is_admin_fn=lambda: hub.admin,
            elevated_runner=hub.elevated_runner,
            com_factory=hub.dispatch,
        )
        svc = FirewallService(provider=provider, platform_name="Windows", net_connections_fn=lambda kind="inet": [])

        # Service down initially -> recover via start_firewall_service()
        self.assertFalse(svc.get_firewall_status().service_running)
        recovered = svc.start_firewall_service()
        self.assertTrue(recovered.service_running)

        # Disable Private profile via elevated runner + read-back verification
        snap_off = svc.set_firewall_profile_enabled("Private", False)
        self.assertFalse(snap_off.profiles_enabled["Private"])
        self.assertTrue(snap_off.profiles_enabled["Public"])

        # Disable All profiles then re-enable All
        snap_all_off = svc.set_firewall_profile_enabled("All", False)
        self.assertEqual(snap_all_off.profiles_enabled, {"Domain": False, "Private": False, "Public": False})
        snap_all_on = svc.set_firewall_profile_enabled("All", True)
        self.assertEqual(snap_all_on.profiles_enabled, {"Domain": True, "Private": True, "Public": True})

        # GPO lock prevents change -> AccessDeniedError raised after read-back check
        hub.policy.gpo_locked_profiles.add(NET_FW_PROFILE2_DOMAIN)
        with self.assertRaises(AccessDeniedError):
            svc.set_firewall_profile_enabled("Domain", False)

    def test_aggressive_block_kills_sockets_adds_wfp_overrides_conflicts_and_restores_on_reset(self):
        app_exe = "C:\\Program Files\\Streamer\\stream.exe"
        ext_allow = _FakeFwRule(
            Name="Windows_Auto_Allow_Stream",
            Grouping="User Apps",
            Enabled=True,
            Direction=NET_FW_RULE_DIR_OUT,
            Action=NET_FW_ACTION_ALLOW,
            ApplicationName=app_exe,
        )
        hub = _ComHub(external_rules=[ext_allow], admin=True)

        class _FakeWfpBackend:
            def __init__(self):
                self.blocked = set()

            def block_app(self, exe, _name=""):
                self.blocked.add(exe)
                return 4

            def unblock_app(self, exe):
                return 4 if exe in self.blocked and not self.blocked.remove(exe) else 0

        wfp_backend = _FakeWfpBackend()
        wfp = WindowsWfpProvider(
            platform_name="Windows",
            service_check_fn=lambda _s: True,
            is_admin_fn=lambda: True,
            backend=wfp_backend,
        )
        provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _s: True,
            is_admin_fn=lambda: True,
            com_factory=hub.dispatch,
        )
        killed_calls = []

        with tempfile.TemporaryDirectory() as td:
            svc = FirewallService(
                provider=provider,
                platform_name="Windows",
                path_exists_fn=lambda p: p == app_exe,
                net_connections_fn=lambda kind="inet": [],
                wfp_provider=wfp,
                override_store=FirewallOverrideStore(os.path.join(td, "overrides.json")),
                conn_killer_fn=lambda p: (killed_calls.append(p) or 3),
            )

            blocked = svc.block_app(app_exe, "Streamer", aggressive=True)
            self.assertEqual(blocked.firewall_state, FirewallRuleState.BLOCKED)
            self.assertEqual(blocked.terminated_connections, 3)
            self.assertTrue(blocked.wfp_blocked)
            self.assertEqual(blocked.external_rules_overridden, 1)
            self.assertFalse(ext_allow.Enabled)
            self.assertIn(app_exe, wfp_backend.blocked)
            self.assertEqual(killed_calls, [app_exe])

            # Reset removes SpeedView COM & WFP filters AND re-enables ext_allow
            reset = svc.remove_app_rule(app_exe)
            self.assertEqual(reset.firewall_state, FirewallRuleState.UNMANAGED)
            self.assertTrue(ext_allow.Enabled)
            self.assertNotIn(app_exe, wfp_backend.blocked)

    def test_terminate_executable_connections_and_wfp_uuids(self):
        target_exe = "C:\\Apps\\killer.exe"
        other_exe = "C:\\Apps\\safe.exe"
        conns = [
            SimpleNamespace(pid=10, status="ESTABLISHED", laddr=("192.168.1.5", 5001), raddr=("1.1.1.1", 443)),
            SimpleNamespace(pid=10, status="LISTEN", laddr=("0.0.0.0", 8080), raddr=()),
            SimpleNamespace(pid=20, status="ESTABLISHED", laddr=("192.168.1.5", 5002), raddr=("8.8.8.8", 443)),
        ]

        def _proc(pid):
            return SimpleNamespace(exe=lambda: target_exe if pid == 10 else other_exe)

        deleted = []
        count = terminate_executable_connections(
            target_exe,
            platform_name="Windows",
            net_connections_fn=lambda kind="tcp4": conns,
            process_factory=_proc,
            tcp_row_deleter=lambda lip, lp, rip, rp: (deleted.append((lip, lp, rip, rp)) or True),
        )
        self.assertEqual(count, 1)
        self.assertEqual(deleted, [("192.168.1.5", 5001, "1.1.1.1", 443)])

        uuids_a = build_wfp_filter_uuids(target_exe)
        uuids_b = build_wfp_filter_uuids(target_exe.lower())
        self.assertEqual(len(uuids_a), 4)
        self.assertEqual(uuids_a, uuids_b)

    def test_terminate_connections_dual_stack_and_pid_reuse_guard(self):
        target_exe = "C:\\Apps\\dual.exe"
        v4_conns = [
            SimpleNamespace(pid=10, status="ESTABLISHED", laddr=("192.168.1.5", 5001), raddr=("1.1.1.1", 443)),
            SimpleNamespace(pid=10, status="ESTABLISHED", laddr=("192.168.1.5", 5002), raddr=("1.0.0.1", 443)),
        ]
        v6_conns = [
            SimpleNamespace(pid=10, status="ESTABLISHED", laddr=("2001:db8::1", 6001), raddr=("2606:4700::1", 443)),
        ]
        proc_calls = {"n": 0}

        def _proc(pid):
            proc_calls["n"] += 1
            # Simulate PID 10 being reused between first and second v4 socket
            if proc_calls["n"] == 1:
                return SimpleNamespace(exe=lambda: target_exe, create_time=lambda: 100.0)
            return SimpleNamespace(exe=lambda: "C:\\Apps\\innocent.exe", create_time=lambda: 200.0)

        killed_v4 = []
        killed_v6 = []
        count = terminate_executable_connections(
            target_exe,
            platform_name="Windows",
            net_connections_fn=lambda kind="tcp4": v4_conns if kind == "tcp4" else v6_conns,
            process_factory=_proc,
            tcp_row_deleter=lambda lip, lp, rip, rp: (killed_v4.append((lip, lp, rip, rp)) or True),
            tcp6_row_deleter=lambda lip, lp, rip, rp: (killed_v6.append((lip, lp, rip, rp)) or True),
        )
        # First v4 socket killed; PID reuse detected before second v4 and v6 sockets!
        self.assertEqual(count, 1)
        self.assertEqual(killed_v4, [("192.168.1.5", 5001, "1.1.1.1", 443)])
        self.assertEqual(killed_v6, [])

        # When PID remains stable, both IPv4 and IPv6 sockets are terminated
        killed_v4.clear()
        killed_v6.clear()
        count_stable = terminate_executable_connections(
            target_exe,
            platform_name="Windows",
            net_connections_fn=lambda kind="tcp4": v4_conns if kind == "tcp4" else v6_conns,
            process_factory=lambda _pid: SimpleNamespace(exe=lambda: target_exe, create_time=lambda: 100.0),
            tcp_row_deleter=lambda lip, lp, rip, rp: (killed_v4.append((lip, lp, rip, rp)) or True),
            tcp6_row_deleter=lambda lip, lp, rip, rp: (killed_v6.append((lip, lp, rip, rp)) or True),
        )
        self.assertEqual(count_stable, 3)
        self.assertEqual(len(killed_v4), 2)
        self.assertEqual(len(killed_v6), 1)

    def test_wfp_atomic_transaction_weights_and_verification(self):
        import ctypes
        from speedview.platform.windows.wfp_provider import (
            FWPM_FILTER_FLAG_INDEXED,
            FWPM_FILTER_FLAG_PERSISTENT,
            FWP_UINT64,
            MAX_WFP_FILTER_WEIGHT,
            _FWP_BYTE_BLOB,
            _Win32WfpBackend,
        )

        class _FakeWfpDll:
            def __init__(self, fail_on_add=99):
                self.tx_begun = 0
                self.tx_committed = 0
                self.tx_aborted = 0
                self.filters_added = []
                self.filters_deleted = 0
                self.fail_on_add = fail_on_add
                self.store = set()

            def FwpmEngineOpen0(self, _srv, _authn, _auth, _sess, handle_ref):
                handle_ref._obj.value = 1234
                return 0

            def FwpmEngineClose0(self, _h):
                return 0

            def FwpmTransactionBegin0(self, _h, _flags):
                self.tx_begun += 1
                return 0

            def FwpmTransactionCommit0(self, _h):
                self.tx_committed += 1
                return 0

            def FwpmTransactionAbort0(self, _h):
                self.tx_aborted += 1
                return 0

            def FwpmSubLayerAdd0(self, _h, _sub, _sd):
                return 0

            def FwpmGetAppIdFromFileName0(self, _exe, blob_ptr_ref):
                blob = _FWP_BYTE_BLOB()
                blob_ptr_ref._obj.contents = blob
                return 0

            def FwpmFreeMemory0(self, _ptr_ref):
                return None

            def FwpmFilterDeleteByKey0(self, _h, guid_ref):
                key = bytes(ctypes.string_at(guid_ref, 16))
                if key in self.store:
                    self.store.remove(key)
                    self.filters_deleted += 1
                    return 0
                return 0x80320003

            def FwpmFilterAdd0(self, _h, filt_ref, _sd, _id_ref):
                if len(self.filters_added) == self.fail_on_add:
                    return 0x80070005
                filt = filt_ref._obj
                self.filters_added.append((
                    filt.flags,
                    filt.weight.type,
                    filt.weight.value.uint64.contents.value,
                ))
                key = bytes(ctypes.string_at(ctypes.byref(filt.filterKey), 16))
                self.store.add(key)
                return 0

            def FwpmFilterGetByKey0(self, _h, guid_ref, filt_ptr_ref):
                from speedview.platform.windows.wfp_provider import _FWPM_FILTER0

                key = bytes(ctypes.string_at(guid_ref, 16))
                if key in self.store:
                    filt_ptr_ref._obj.contents = _FWPM_FILTER0()
                    return 0
                return 0x80320003

        backend = object.__new__(_Win32WfpBackend)
        fake_dll = _FakeWfpDll()
        backend._dll = fake_dll
        exe = "C:\\Apps\\kernel.exe"
        added = backend.block_app(exe, "KernelApp")
        self.assertEqual(added, 4)
        self.assertEqual((fake_dll.tx_begun, fake_dll.tx_committed, fake_dll.tx_aborted), (1, 1, 0))
        for flags, wtype, wval in fake_dll.filters_added:
            self.assertEqual(flags, FWPM_FILTER_FLAG_PERSISTENT | FWPM_FILTER_FLAG_INDEXED)
            self.assertEqual(wtype, FWP_UINT64)
            self.assertEqual(wval, MAX_WFP_FILTER_WEIGHT)
        self.assertTrue(backend.is_app_blocked(exe))

        removed = backend.clear_app_filters([exe])
        self.assertEqual(removed, 4)
        self.assertFalse(backend.is_app_blocked(exe))

        # Transaction aborts cleanly on partial failure
        fail_dll = _FakeWfpDll(fail_on_add=2)
        backend._dll = fail_dll
        with self.assertRaises(WindowsProviderError):
            backend.block_app(exe, "KernelApp")
        self.assertEqual((fail_dll.tx_begun, fail_dll.tx_committed, fail_dll.tx_aborted), (1, 0, 1))

    def test_wfp_sdk_constants_verbatim_strip_and_invalid_flag_fallback(self):
        from speedview.platform.windows.wfp_provider import (
            FWPM_FILTER_FLAG_INDEXED,
            FWPM_FILTER_FLAG_PERSISTENT,
            FWP_BYTE_BLOB_TYPE,
            FWP_E_INVALID_FLAGS,
            _FWP_BYTE_BLOB,
            _Win32WfpBackend,
        )

        self.assertEqual(FWP_BYTE_BLOB_TYPE, 12)
        self.assertEqual(FWPM_FILTER_FLAG_INDEXED, 0x00000040)

        seen_paths = []
        seen_flags = []

        class _RetryDll:
            def FwpmEngineOpen0(self, _srv, _authn, _auth, _sess, handle_ref):
                handle_ref._obj.value = 99
                return 0

            def FwpmEngineClose0(self, _h):
                return 0

            def FwpmTransactionBegin0(self, _h, _flags):
                return 0

            def FwpmTransactionCommit0(self, _h):
                return 0

            def FwpmTransactionAbort0(self, _h):
                return 0

            def FwpmSubLayerAdd0(self, _h, _sub, _sd):
                return 0

            def FwpmGetAppIdFromFileName0(self, path, ptr_ref):
                seen_paths.append(path)
                ptr_ref._obj.contents = _FWP_BYTE_BLOB()
                return 0

            def FwpmFreeMemory0(self, _ptr_ref):
                return None

            def FwpmFilterDeleteByKey0(self, _h, _guid_ref):
                return 0x80320003

            def FwpmFilterAdd0(self, _h, filt_ref, _sd, _id_ref):
                flags = filt_ref._obj.flags
                seen_flags.append(flags)
                if flags & FWPM_FILTER_FLAG_INDEXED:
                    return FWP_E_INVALID_FLAGS
                return 0

        backend = object.__new__(_Win32WfpBackend)
        backend._dll = _RetryDll()
        added = backend.block_app("\\\\?\\C:\\Apps\\long.exe", "LongApp")
        self.assertEqual(added, 4)
        self.assertEqual(seen_paths, ["C:\\Apps\\long.exe"])
        self.assertIn(FWPM_FILTER_FLAG_PERSISTENT | FWPM_FILTER_FLAG_INDEXED, seen_flags)
        self.assertEqual(seen_flags.count(FWPM_FILTER_FLAG_PERSISTENT), 4)

    def test_elevated_helper_surfaces_wfp_and_kill_errors_without_aborting_com_rules(self):
        from speedview.platform.windows.elevated_helper import execute_elevated_request

        fake_rules = [{"name": "SpeedView_App_x_IN"}, {"name": "SpeedView_App_x_OUT"}]
        with patch("speedview.platform.windows.elevated_helper.validate_existing_executable", return_value="C:\\Apps\\a.exe"), \
             patch("speedview.platform.windows.elevated_helper.WindowsFirewallComProvider") as fw_cls, \
             patch("speedview.platform.windows.elevated_helper.WindowsWfpProvider") as wfp_cls, \
             patch("speedview.platform.windows.elevated_helper.terminate_executable_connections", side_effect=RuntimeError("kill boom")):
            fw_inst = fw_cls.return_value
            fw_inst.upsert_app_rules.return_value = fake_rules
            fw_inst.set_external_rules_enabled.return_value = ["Old_Allow"]
            wfp_cls.return_value.block_app.side_effect = WindowsProviderError("wfp denied")

            resp = execute_elevated_request(
                {
                    "op": "firewall_upsert",
                    "payload": {
                        "executable_path": "C:\\Apps\\a.exe",
                        "display_name": "AppA",
                        "rule_prefix": "SpeedView_App_x",
                        "action": "Block",
                        "override_conflicts": True,
                        "use_wfp": True,
                        "kill_connections": True,
                    },
                }
            )
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["rules"], fake_rules)
        self.assertEqual(resp["overridden_rules"], ["Old_Allow"])
        self.assertEqual(resp["wfp_filters"], 0)
        self.assertEqual(resp["terminated_connections"], 0)
        self.assertIn("wfp denied", resp["wfp_error"])
        self.assertIn("kill boom", resp["kill_error"])

    def test_com_provider_skips_malformed_rules_and_expands_env_vars(self):
        class _BrokenRule:
            @property
            def ApplicationName(self):
                raise RuntimeError("corrupt COM rule")

        good_exe = "C:\\Windows\\System32\\curl.exe"
        env_rule = _FakeFwRule(
            Name="Win_Curl_Allow",
            Grouping="Core",
            Enabled=True,
            Direction=NET_FW_RULE_DIR_OUT,
            Action=NET_FW_ACTION_ALLOW,
            ApplicationName="%SystemRoot%\\System32\\curl.exe",
        )
        hub = _ComHub(external_rules=[_BrokenRule(), env_rule], admin=True)
        provider = WindowsFirewallComProvider(
            platform_name="Windows",
            service_check_fn=lambda _s: True,
            is_admin_fn=lambda: True,
            com_factory=hub.dispatch,
        )
        with patch.dict(os.environ, {"SystemRoot": "C:\\Windows"}):
            rules = provider.list_rules()
            self.assertEqual(len(rules), 1)
            self.assertEqual(rules[0]["name"], "Win_Curl_Allow")
            modified = provider.set_external_rules_enabled(good_exe, action_filter="Allow", enabled=False)
            self.assertEqual(modified, ["Win_Curl_Allow"])
            self.assertFalse(env_rule.Enabled)


if __name__ == "__main__":
    unittest.main()
