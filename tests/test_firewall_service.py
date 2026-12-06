import base64
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from speedview.models.firewall_app import FirewallRuleState, build_app_rule_prefix
from speedview.services.firewall_service import SPEEDVIEW_FIREWALL_GROUP, FirewallService
from speedview.services.win_ops import (
    ElevationCancelledError,
    InvalidExecutableError,
    ServiceUnavailableError,
    build_encoded_powershell_args,
)


class _FakePsBackend:
    """In-memory Windows Defender Firewall & App Registry simulator for unit tests."""

    def __init__(self, installed_apps=None, external_rules=None, service_running=True):
        self.installed_apps = list(installed_apps or [])
        self.rules = list(external_rules or [])
        self.service_running = service_running
        self.raise_on_write = None
        self.drop_after_write = False
        self.calls = []

    def __call__(self, script_body, payload=None, timeout=20.0, elevated=False):
        payload = dict(payload or {})
        self.calls.append((script_body, payload, elevated))

        # Check Windows app discovery script
        if "Get-ChildItem -LiteralPath $root -Filter '*.lnk'" in script_body:
            return {"ok": True, "apps": list(self.installed_apps)}

        # Check firewall query script
        if "Get-NetFirewallApplicationFilter" in script_body:
            if not self.service_running:
                return {
                    "ok": False,
                    "unavailable": True,
                    "error": "Windows Defender Firewall service (MpsSvc) is not running.",
                }
            return {"ok": True, "service_running": True, "rules": list(self.rules)}

        # Write / modify rule script
        if "New-NetFirewallRule" in script_body:
            if self.raise_on_write is not None:
                raise self.raise_on_write
            if not self.service_running:
                raise ServiceUnavailableError("MpsSvc unavailable")
            if self.drop_after_write:
                return {"ok": True}

            prefix = payload["rule_prefix"]
            exe = payload["executable_path"]
            action = payload["action"]
            group = payload["group"]
            label = payload["display_name"]

            for suffix, direction in (("IN", "Inbound"), ("OUT", "Outbound")):
                rname = f"{prefix}_{suffix}"
                existing = next((r for r in self.rules if r["name"] == rname), None)
                rule_obj = {
                    "name": rname,
                    "display_name": f"SpeedView ({action}): {label} [{direction}]",
                    "group": group,
                    "display_group": group,
                    "enabled": True,
                    "direction": direction,
                    "action": action,
                    "profile": "Any",
                    "program": exe,
                }
                if existing is not None:
                    existing.update(rule_obj)
                else:
                    self.rules.append(rule_obj)
            return {"ok": True}

        # Remove single app SpeedView rules
        if 'foreach ($suffix in @(\'IN\', \'OUT\'))' in script_body:
            if self.raise_on_write is not None:
                raise self.raise_on_write
            prefix = payload["rule_prefix"]
            targets = {f"{prefix}_IN", f"{prefix}_OUT"}
            self.rules = [
                r
                for r in self.rules
                if not (r["name"] in targets and r.get("group") == SPEEDVIEW_FIREWALL_GROUP)
            ]
            return {"ok": True}

        # Uninstall cleanup all SpeedView rules
        if "Where-Object" in script_body and "SpeedView_App_*" in script_body:
            before = len(self.rules)
            self.rules = [
                r
                for r in self.rules
                if not (
                    r.get("group") == SPEEDVIEW_FIREWALL_GROUP
                    or str(r.get("name", "")).startswith("SpeedView_App_")
                )
            ]
            return {"ok": True, "removed": before - len(self.rules)}

        return {"ok": True}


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

        installed = [
            {
                "display_name": "My Browser",
                "executable_path": f'"{space_path}"',
                "icon_path": space_path,
                "discovery_source": "start_menu",
            },
            {
                "display_name": "My Browser (Uninstall)",
                "executable_path": "c:/program files/my browser/../my browser/browser.exe",
                "icon_path": f"{space_path},0",
                "publisher": "Browser Corp",
                "discovery_source": "registry",
            },
            {
                "display_name": "Chät Messenger",
                "executable_path": unicode_path,
                "discovery_source": "start_menu",
            },
            {
                "display_name": "Long Path Tool",
                "executable_path": long_path,
                "discovery_source": "registry",
            },
            {
                "display_name": "Broken Shortcut",
                "executable_path": "C:\\Missing\\ghost.exe",
                "raw_path": "C:\\Missing\\ghost.exe",
                "discovery_source": "start_menu",
            },
        ]

        backend = _FakePsBackend(installed_apps=installed)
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

        valid_lower = {p.lower() for p in valid_paths}
        svc = FirewallService(
            ps_runner=backend,
            platform_name="Windows",
            path_exists_fn=lambda p: p.lower() in valid_lower,
            net_connections_fn=lambda kind="inet": conns,
            process_factory=proc_factory,
        )

        apps, fw_available, err = svc.refresh_apps()
        self.assertTrue(fw_available)
        self.assertIsNone(err)

        resolvable = [a for a in apps if a.is_resolvable]
        ambiguous = [a for a in apps if not a.is_resolvable]

        # 4 unique canonical executables: browser, Chät, Long Path Tool, Portable nettool
        self.assertEqual(len(resolvable), 4)
        self.assertEqual(len(ambiguous), 2)  # Broken Shortcut + protected_svc

        browser = next(a for a in resolvable if "browser.exe" in a.executable_path.lower())
        self.assertEqual(browser.pids, [101])
        self.assertEqual(set(browser.discovery_sources), {"start_menu", "registry", "active_network"})

        for amb in ambiguous:
            self.assertEqual(amb.firewall_state, FirewallRuleState.AMBIGUOUS)

    def test_unresolvable_missing_and_malformed_paths_cannot_receive_rules(self):
        backend = _FakePsBackend()
        svc = FirewallService(
            ps_runner=backend,
            platform_name="Windows",
            path_exists_fn=lambda _p: False,
        )

        for bad in ("", "   ", "relative.exe", "C:\\bad|pipe.exe", "C:\\missing.exe", "C:\\dir\\app.exe;whoami"):
            with self.assertRaises(InvalidExecutableError):
                svc.allow_app(bad, "Bad")
            with self.assertRaises(InvalidExecutableError):
                svc.block_app(bad, "Bad")

        self.assertEqual(backend.calls, [])

    def test_allow_block_reset_idempotency_and_external_rule_preservation(self):
        app_exe = "C:\\Program Files\\Vendor App\\app.exe"
        other_exe = "C:\\Program Files\\Other\\other.exe"
        external_rules = [
            {
                "name": "{WIN-DEFENDER-RULE-1}",
                "display_name": "Windows Core Rule",
                "group": "Core Networking",
                "display_group": "Core Networking",
                "enabled": True,
                "direction": "Outbound",
                "action": "Allow",
                "profile": "Any",
                "program": app_exe,
            },
            {
                "name": "ThirdParty_Guard",
                "display_name": "AV Guard",
                "group": "Security Suite",
                "display_group": "Security Suite",
                "enabled": True,
                "direction": "Inbound",
                "action": "Block",
                "profile": "Any",
                "program": other_exe,
            },
        ]
        backend = _FakePsBackend(
            installed_apps=[{"display_name": "Vendor App", "executable_path": app_exe, "discovery_source": "registry"}],
            external_rules=external_rules,
        )
        svc = FirewallService(
            ps_runner=backend,
            platform_name="Windows",
            path_exists_fn=lambda p: p == app_exe,
            net_connections_fn=lambda kind="inet": [],
        )

        # Initial refresh sees conflicting external rule notice & UNMANAGED SpeedView state
        apps, available, _ = svc.refresh_apps()
        self.assertTrue(available)
        self.assertEqual(apps[0].firewall_state, FirewallRuleState.UNMANAGED)
        self.assertTrue(apps[0].has_external_rules)
        self.assertIn("Windows Core Rule", apps[0].external_rule_summary)

        # Allow twice -> idempotent, exactly 2 SpeedView rules (_IN + _OUT)
        verified1 = svc.allow_app(app_exe, "Vendor App")
        verified2 = svc.allow_app(app_exe, "Vendor App")
        self.assertEqual(verified1.firewall_state, FirewallRuleState.ALLOWED)
        self.assertEqual(verified2.firewall_state, FirewallRuleState.ALLOWED)
        sv_rules = [r for r in backend.rules if r.get("group") == SPEEDVIEW_FIREWALL_GROUP]
        self.assertEqual(len(sv_rules), 2)

        # Disable (block) updates those same 2 rules in-place instead of adding duplicates
        blocked = svc.block_app(app_exe, "Vendor App")
        self.assertEqual(blocked.firewall_state, FirewallRuleState.BLOCKED)
        sv_rules = [r for r in backend.rules if r.get("group") == SPEEDVIEW_FIREWALL_GROUP]
        self.assertEqual(len(sv_rules), 2)
        self.assertTrue(all(r["action"] == "Block" for r in sv_rules))

        # Reset removes ONLY SpeedView rules; external rules remain intact!
        reset_res = svc.remove_app_rule(app_exe)
        self.assertEqual(reset_res.firewall_state, FirewallRuleState.UNMANAGED)
        sv_rules_after = [r for r in backend.rules if r.get("group") == SPEEDVIEW_FIREWALL_GROUP]
        self.assertEqual(len(sv_rules_after), 0)
        self.assertEqual(len(backend.rules), 2)

        # Cleanup all rules removes only SpeedView rules even if some remain
        svc.block_app(app_exe, "Vendor App")
        removed = svc.cleanup_all_rules()
        self.assertEqual(removed, 2)
        self.assertEqual(len(backend.rules), 2)

    def test_uac_cancel_service_down_and_missing_os_verification_do_not_fake_success(self):
        app_exe = "C:\\Apps\\sample.exe"
        backend = _FakePsBackend(
            installed_apps=[{"display_name": "Sample", "executable_path": app_exe, "discovery_source": "registry"}],
        )
        svc = FirewallService(
            ps_runner=backend,
            platform_name="Windows",
            path_exists_fn=lambda p: p == app_exe,
            net_connections_fn=lambda kind="inet": [],
        )

        backend.raise_on_write = ElevationCancelledError("UAC cancelled")
        with self.assertRaises(ElevationCancelledError):
            svc.allow_app(app_exe, "Sample")

        # Fresh OS query verification must catch cases where OS didn't retain rule
        backend.raise_on_write = None
        backend.drop_after_write = True
        with self.assertRaises(Exception):
            svc.block_app(app_exe, "Sample")

        # Firewall service down
        backend.drop_after_write = False
        backend.service_running = False
        apps, available, err = svc.refresh_apps()
        self.assertFalse(available)
        self.assertIn("MpsSvc", err)
        self.assertEqual(apps[0].firewall_state, FirewallRuleState.UNAVAILABLE)

    def test_powershell_encoded_command_never_interpolates_raw_path(self):
        tricky_exe = "C:\\Program Files (x86)\\Test & Dir\\app name.exe"
        args = build_encoded_powershell_args(
            "$x = $SpeedViewPayload.executable_path",
            {"executable_path": tricky_exe},
        )
        self.assertEqual(args[0], "powershell.exe")
        self.assertIn("-EncodedCommand", args)
        self.assertNotIn(tricky_exe, " ".join(args))
        decoded = base64.b64decode(args[-1]).decode("utf-16-le")
        self.assertNotIn(tricky_exe, decoded)
        self.assertIn("FromBase64String", decoded)

    def test_non_windows_host_reports_unavailable_without_faking_rules(self):
        svc = FirewallService(platform_name="Linux", net_connections_fn=lambda kind="inet": [])
        apps, available, err = svc.refresh_apps()
        self.assertFalse(available)
        self.assertIn("Windows", err)
        self.assertEqual(apps, [])
        with tempfile.NamedTemporaryFile(suffix=".exe") as tmp:
            with self.assertRaises(ServiceUnavailableError):
                svc.allow_app(tmp.name, "Tmp")


if __name__ == "__main__":
    unittest.main()
