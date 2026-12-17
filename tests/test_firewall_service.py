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


if __name__ == "__main__":
    unittest.main()
