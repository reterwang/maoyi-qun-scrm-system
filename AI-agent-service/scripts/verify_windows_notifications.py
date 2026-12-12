"""Synthetic notification checks; no real toast or Start Menu registration.

Run with Python -I -B. Native checks use and clean one temporary directory.
"""
from __future__ import annotations

USER_CONFIG = {
    "module": str(__file__).replace("\\", "/").rsplit("/", 2)[0] + "/scrm_desktop_notifications.py",
    "native": True,
    "timeout_seconds": 30,
}

import argparse
import base64
import gzip
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET


def load_module(path):
    spec = importlib.util.spec_from_file_location("notification_module_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def decode_command(arguments):
    bootstrap = base64.b64decode(arguments[-1]).decode("utf-16-le")
    compressed = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", bootstrap).group(1)
    return gzip.decompress(base64.b64decode(compressed)).decode("utf-8")


def run_powershell(module, script, timeout):
    executable = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    encoded = module._encode_powershell(script)
    arguments = [str(executable), "-NoProfile", "-NonInteractive", "-Sta", "-EncodedCommand", encoded]
    assert len(subprocess.list2cmdline(arguments)) < 30000, "Windows command-line limit"
    result = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8-sig", errors="replace",
                            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        # Do not print raw errors, paths, payloads or command text.
        raise AssertionError("isolated PowerShell check failed (exit %s)" % result.returncode)
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", default=USER_CONFIG["module"])
    parser.add_argument("--timeout-seconds", type=int, default=USER_CONFIG["timeout_seconds"])
    parser.add_argument("--native", action=argparse.BooleanOptionalAction, default=USER_CONFIG["native"])
    options = parser.parse_args()
    module = load_module(options.module)
    metrics = {}

    class NotificationChecks(unittest.TestCase):
        def call_fake(self, *, response=None, returncode=0, **kwargs):
            captured = {}

            def runner(arguments, **run_options):
                captured["script"] = decode_command(arguments)
                captured["length"] = len(subprocess.list2cmdline(arguments))
                self.assertIn("-Sta", arguments)
                self.assertLess(captured["length"], 30000)
                match = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", captured["script"])
                captured["payload"] = json.loads(base64.b64decode(match.group(1)))
                return SimpleNamespace(returncode=returncode, stdout=json.dumps(response or {"status": "available", "submitted": False}))

            with patch.dict(os.environ, {"SCRM_DESKTOP_NOTIFICATIONS_DISABLED": "0"}):
                result = module.show_windows_notification(runner=runner, **kwargs)
            metrics["command_characters"] = max(metrics.get("command_characters", 0), captured["length"])
            return result, captured

        def test_status_payload_and_mutation_guard(self):
            report, captured = self.call_fake(operation="status")
            payload, script = captured["payload"], captured["script"]
            self.assertEqual(payload["operation"], "status")
            self.assertEqual(payload["app_id"], "AI-SCRM.Workbench")
            guard = script.index("if ($request.operation -eq 'status'")
            stop = script.index("exit 0", guard)
            for write in ("[ScrmNotifications.Native]::Ensure(", "New-Item -Path", "New-ItemProperty -Path",
                          "[ScrmNotifications.Native]::SetCurrentProcessExplicitAppUserModelID(", "$notifier.Show("):
                self.assertGreater(script.index(write), stop)
            self.assertFalse(report["submitted"])
            self.assertNotIn("wecom_customer_service_demo", sys.modules)

        def test_source_and_frozen_entry_points(self):
            with patch.object(sys, "frozen", False, create=True):
                _, captured = self.call_fake(tag="synthetic123")
            source = captured["payload"]
            self.assertEqual(source["shortcut_target"], str(Path(sys.executable).resolve()))
            self.assertEqual(source["shortcut_arguments"], subprocess.list2cmdline([
                str(Path(options.module).resolve().parent / "wecom_customer_service_demo.py")]))
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", "C:/Synthetic Workbench/SCRM.exe"):
                _, captured = self.call_fake()
            self.assertEqual(captured["payload"]["shortcut_arguments"], "")
            self.assertTrue(captured["payload"]["shortcut_target"].endswith("SCRM.exe"))

        def test_plain_xml_and_explicit_popup(self):
            _, captured = self.call_fake(port=18090, tag="synthetic123", test=True)
            root = ET.fromstring(captured["payload"]["xml"])
            self.assertEqual(root.get("launch"), "http://127.0.0.1:18090/notifications/open")
            self.assertIsNone(root.get("scenario"))
            self.assertIn("$toast.SuppressPopup = $false", captured["script"])
            self.assertNotIn("CustomActivator", captured["script"])

        def test_safe_diagnostics_and_partial_submission(self):
            report, _ = self.call_fake(returncode=1, response={
                "status": "windows_api_error", "submitted": True, "retry_safe": False,
                "notifier_setting": "Enabled", "notification_state": "QUNS_ACCEPTS_NOTIFICATIONS",
                "registration_status": "created", "interactive_session": True,
                "error_stage": "history_read", "error_hresult": "0x80004005", "banner_observed": True,
                "error_type": "C:/private/path", "path": "private", "error_message": "private",
            })
            self.assertTrue(report["submitted"])
            self.assertFalse(report["banner_observed"])
            self.assertFalse(report["retry_safe"])
            self.assertEqual(report["error_type"], "WindowsApiError")
            self.assertEqual(report["error_stage"], "history_read")
            self.assertEqual(report["error_hresult"], "0x80004005")
            self.assertNotIn("private", json.dumps(report))
            self.assertEqual(report["registration_status"], "created")
            report, _ = self.call_fake(response={"status": "registration_conflict", "submitted": False,
                                                "registration_status": "conflict"})
            self.assertEqual(report["status"], "registration_conflict")
            self.assertFalse(report["submitted"])

        def test_background_dedup_and_coalescing(self):
            calls = []
            service = module.DesktopNotificationService(sender=lambda **job: calls.append(job) or {"submitted": True})
            try:
                first = service.notify(account_id="synthetic", conversation_id="one", message_id="m1", port=18090)
                duplicate = service.notify(account_id="synthetic", conversation_id="one", message_id="m1", port=18090)
                coalesced = service.notify(account_id="synthetic", conversation_id="one", message_id="m2", port=18090)
                service._queue.join()
                self.assertEqual(first["status"], "queued")
                self.assertEqual(duplicate["status"], "duplicate")
                self.assertEqual(coalesced["status"], "coalesced")
                self.assertEqual(len(calls), 1)
                self.assertEqual(set(calls[0]), {"port", "tag"})
            finally:
                service.close()

        @unittest.skipUnless(options.native and os.name == "nt", "Windows native checks disabled")
        def test_temp_shell_link_and_readonly_status(self):
            with tempfile.TemporaryDirectory(prefix="scrm-toast-check-") as temporary:
                arguments = {"directory": temporary, "target": sys.executable}
                payload = base64.b64encode(json.dumps(arguments).encode()).decode()
                script = "Add-Type -TypeDefinition @'\n" + module.SHELL_LINK_CSHARP + "\n'@\n" + r"""
$ErrorActionPreference = 'Stop'
$p = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DATA__')) | ConvertFrom-Json
$link = [IO.Path]::Combine($p.directory, 'Synthetic Workbench.lnk')
$id = 'Synthetic.Scrm.NotificationCheck'
$argsText = '"C:\Synthetic Space\entry.py" --synthetic'
if ([ScrmNotifications.Native]::Inspect($link, $p.target, $argsText, $id) -ne 'missing') { throw 'initial' }
if (Test-Path -LiteralPath $link) { throw 'read mutated' }
if ([ScrmNotifications.Native]::Ensure($link, $p.target, $argsText, $p.directory, $id) -ne 'created') { throw 'create' }
if ([ScrmNotifications.Native]::Inspect($link, $p.target, $argsText, $id) -ne 'ready') { throw 'readback' }
$before = [IO.File]::ReadAllBytes($link)
if ([ScrmNotifications.Native]::Ensure($link, $p.target, $argsText, $p.directory, $id) -ne 'ready') { throw 'idempotence' }
if ([ScrmNotifications.Native]::Ensure($link, $p.target, $argsText, $p.directory, 'Other.App') -ne 'conflict') { throw 'foreign app' }
if ([ScrmNotifications.Native]::Ensure($link, $p.target + '.other', $argsText, $p.directory, $id) -ne 'conflict') { throw 'foreign target' }
if ([ScrmNotifications.Native]::Ensure($link, $p.target, '--other', $p.directory, $id) -ne 'conflict') { throw 'foreign args' }
$after = [IO.File]::ReadAllBytes($link)
if ([Convert]::ToBase64String($before) -cne [Convert]::ToBase64String($after)) { throw 'overwritten' }
$foreign = [IO.Path]::Combine($p.directory, 'Unrelated.lnk')
[IO.File]::WriteAllText($foreign, 'synthetic unrelated file')
if ([ScrmNotifications.Native]::Ensure($foreign, $p.target, '', $p.directory, $id) -ne 'conflict') { throw 'foreign file' }
if ([IO.File]::ReadAllText($foreign) -cne 'synthetic unrelated file') { throw 'foreign overwritten' }
# The native diagnostics are read-only and report this helper's own session only.
$state = 0
$hr = [ScrmNotifications.Native]::SHQueryUserNotificationState([ref]$state)
$session = [ScrmNotifications.Native]::ReadSession()
$app = ''
$appHr = [ScrmNotifications.Native]::ReadProcessAppId([ref]$app)
@{native_link='passed'; session_id=$session.ProcessSessionId; notification_state_hresult=$hr} | ConvertTo-Json -Compress
""".replace("__DATA__", payload)
                started = time.perf_counter()
                native = run_powershell(module, script, options.timeout_seconds)
                metrics["cold_native_seconds"] = round(time.perf_counter() - started, 3)
                self.assertEqual(native["native_link"], "passed")
                metrics["native_link"] = "passed"

            # Execute the production status branch with fake reads and mutation traps.
            # It cannot reach real registry writes, native identity setters or Start Menu writes.
            stub = r"""
namespace ScrmNotifications {
 public enum FakeSetting { Enabled=0, DisabledForApplication=1 }
 public sealed class FakeSession {
  public int ProcessSessionId=1, ActiveConsoleSessionId=1, HResult=0;
  public int? ConnectState=0, ProtocolType=0;
 }
 public static class Native {
  public static string Inspect(string f,string t,string a,string i) { return "missing"; }
  public static string Ensure(string f,string t,string a,string w,string i) { throw new System.Exception("mutation"); }
  public static int SetCurrentProcessExplicitAppUserModelID(string i) { throw new System.Exception("mutation"); }
  public static int ReadProcessAppId(out string i) { i=""; return -2147467259; }
  public static int SHQueryUserNotificationState(out int s) { s=5; return 0; }
  public static FakeSession ReadSession() { return new FakeSession(); }
 }
}
"""
            payload = base64.b64encode(json.dumps({"operation": "status", "app_id": "Synthetic.Scrm.Status",
                                                 "shortcut_target": "synthetic", "shortcut_arguments": ""}).encode()).decode()
            template = "\n".join(line for line in module.POWERSHELL_TEMPLATE.splitlines()
                                 if not (line.lstrip().startswith("[Windows.") and "| Out-Null" in line))
            template = template.replace("__NATIVE_HELPER__", stub).replace("__PAYLOAD__", payload)
            template = template.replace("[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)",
                                        "([pscustomobject]@{Setting=[ScrmNotifications.FakeSetting]::Enabled})")
            template = """
function Get-ItemProperty { [pscustomobject]@{} }
function New-Item { throw 'registry mutation' }
function New-ItemProperty { throw 'registry mutation' }
""" + template
            status = run_powershell(module, template, options.timeout_seconds)
            self.assertEqual(status["status"], "available")
            self.assertEqual(status["registration_status"], "missing")
            self.assertEqual(status["notifier_setting"], "Enabled")
            self.assertFalse(status["process_app_id_set"])
            self.assertFalse(status["submitted"])
            self.assertTrue(status["interactive_session"])
            self.assertFalse(status["banner_blocked"])
            blocked_template = template.replace("FakeSetting]::Enabled", "FakeSetting]::DisabledForApplication")
            blocked_template = blocked_template.replace("function Get-ItemProperty { [pscustomobject]@{} }",
                                                        "function Get-ItemProperty { [pscustomobject]@{ShowBanner=0} }")
            blocked = run_powershell(module, blocked_template, options.timeout_seconds)
            self.assertEqual(blocked["status"], "disabled_for_app")
            self.assertTrue(blocked["banner_blocked"])
            self.assertFalse(blocked["banner_enabled"])
            self.assertIn("banner_disabled_for_app", blocked["banner_block_reasons"])
            self.assertIn("notifier_DisabledForApplication", blocked["banner_block_reasons"])
            # A send with an unrelated existing link must stop before any registration.
            notify_payload = base64.b64encode(json.dumps({"operation": "notify", "app_id": "Synthetic.Scrm.Status",
                                                        "shortcut_target": "synthetic", "shortcut_arguments": ""}).encode()).decode()
            conflict_template = template.replace(payload, notify_payload)
            conflict_template = conflict_template.replace('return "missing";', 'return "conflict";')
            conflict_template = conflict_template.replace('throw new System.Exception("mutation"); }\n  public static int Set',
                                                          'return "conflict"; }\n  public static int Set')
            conflict = run_powershell(module, conflict_template, options.timeout_seconds)
            self.assertEqual(conflict["status"], "registration_conflict")
            self.assertFalse(conflict["submitted"])
            self.assertFalse(conflict["process_app_id_set"])
            metrics["status_mutation_traps"] = "passed"
            metrics["blocked_setting_and_conflict"] = "passed"

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(NotificationChecks)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print(json.dumps(metrics, ensure_ascii=True, sort_keys=True))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
