"""Windows notification-center reminders, independent of the browser window."""
from __future__ import annotations

from collections import OrderedDict
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Callable

# ============================== USER_CONFIG ==============================
USER_CONFIG = {
    "app_id": "AI-SCRM.Workbench",
    "app_name": "AI-SCRM 工作台",
    "title": "有新消息待处理",
    "body": "收到新消息，请打开客服工作台处理。",
    "timeout_seconds": 15,
    "queue_size": 100,
    "remembered_messages": 2048,
    "coalesce_seconds": 2.0,
}
# ========================================================================


# No activator is invented here: notification clicks retain protocol activation.
# The shim only touches the explicitly supplied link; status calls Inspect only.
SHELL_LINK_CSHARP = r"""
using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

namespace ScrmNotifications {
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    struct PropertyKey {
        public Guid Format;
        public uint Id;
        public PropertyKey(Guid format, uint id) { Format = format; Id = id; }
    }
    // The second pointer preserves the PROPVARIANT union size on both x86 and x64.
    [StructLayout(LayoutKind.Sequential)]
    struct PropVariant {
        public ushort Type, Reserved1, Reserved2, Reserved3;
        public IntPtr Pointer, Extra;
    }
    [ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IPropertyStore {
        [PreserveSig] int GetCount(out uint count);
        [PreserveSig] int GetAt(uint index, out PropertyKey key);
        [PreserveSig] int GetValue(ref PropertyKey key, out PropVariant value);
        [PreserveSig] int SetValue(ref PropertyKey key, ref PropVariant value);
        [PreserveSig] int Commit();
    }
    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IShellLinkW {
        [PreserveSig] int GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, IntPtr data, uint flags);
        [PreserveSig] int GetIDList(out IntPtr idList);
        [PreserveSig] int SetIDList(IntPtr idList);
        [PreserveSig] int GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
        [PreserveSig] int SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        [PreserveSig] int GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size);
        [PreserveSig] int SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        [PreserveSig] int GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int size);
        [PreserveSig] int SetArguments([MarshalAs(UnmanagedType.LPWStr)] string text);
        [PreserveSig] int GetHotkey(out short hotkey);
        [PreserveSig] int SetHotkey(short hotkey);
        [PreserveSig] int GetShowCmd(out int command);
        [PreserveSig] int SetShowCmd(int command);
        [PreserveSig] int GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, out int index);
        [PreserveSig] int SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        [PreserveSig] int SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
        [PreserveSig] int Resolve(IntPtr window, uint flags);
        [PreserveSig] int SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    class ShellLink { }

    public sealed class SessionInfo {
        public int ProcessSessionId;
        public int? ActiveConsoleSessionId, ConnectState, ProtocolType;
        public int HResult;
    }
    public static class Native {
        static PropertyKey AppIdKey = new PropertyKey(new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5);
        [DllImport("ole32.dll")] static extern int PropVariantClear(ref PropVariant value);
        [DllImport("shell32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
        public static extern int SetCurrentProcessExplicitAppUserModelID(string appId);
        [DllImport("shell32.dll", ExactSpelling = true)]
        static extern int GetCurrentProcessExplicitAppUserModelID(out IntPtr appId);
        [DllImport("shell32.dll", ExactSpelling = true)]
        public static extern int SHQueryUserNotificationState(out int state);
        [DllImport("kernel32.dll")] static extern uint WTSGetActiveConsoleSessionId();
        [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        static extern bool WTSQuerySessionInformationW(IntPtr server, int session, int infoClass, out IntPtr buffer, out uint bytes);
        [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr buffer);

        public static int ReadProcessAppId(out string appId) {
            IntPtr value = IntPtr.Zero;
            int hr = GetCurrentProcessExplicitAppUserModelID(out value);
            try { appId = hr >= 0 && value != IntPtr.Zero ? Marshal.PtrToStringUni(value) : ""; }
            finally { if (value != IntPtr.Zero) Marshal.FreeCoTaskMem(value); }
            return hr;
        }
        public static SessionInfo ReadSession() {
            SessionInfo info = new SessionInfo();
            info.ProcessSessionId = Process.GetCurrentProcess().SessionId;
            uint console = WTSGetActiveConsoleSessionId();
            if (console != UInt32.MaxValue) info.ActiveConsoleSessionId = (int)console;
            for (int i = 0; i < 2; i++) {
                IntPtr buffer = IntPtr.Zero;
                uint bytes;
                try {
                    if (!WTSQuerySessionInformationW(IntPtr.Zero, info.ProcessSessionId, i == 0 ? 8 : 16, out buffer, out bytes)) {
                        info.HResult = Marshal.GetHRForLastWin32Error();
                    } else if (buffer != IntPtr.Zero && bytes >= (i == 0 ? 4 : 2)) {
                        if (i == 0) info.ConnectState = Marshal.ReadInt32(buffer);
                        else info.ProtocolType = (ushort)Marshal.ReadInt16(buffer);
                    }
                } finally { if (buffer != IntPtr.Zero) WTSFreeMemory(buffer); }
            }
            return info;
        }
        public static string Inspect(string file, string target, string arguments, string appId) {
            FileAttributes attributes;
            try { attributes = File.GetAttributes(file); }
            catch (FileNotFoundException) { return "missing"; }
            catch (DirectoryNotFoundException) { return "missing"; }
            if ((attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0) return "conflict";
            object link = new ShellLink();
            try {
                ((IPersistFile)link).Load(file, 0); // STGM_READ; never Resolve or launch the target.
                StringBuilder path = new StringBuilder(32768), args = new StringBuilder(32768);
                Marshal.ThrowExceptionForHR(((IShellLinkW)link).GetPath(path, path.Capacity, IntPtr.Zero, 4));
                Marshal.ThrowExceptionForHR(((IShellLinkW)link).GetArguments(args, args.Capacity));
                PropVariant value;
                Marshal.ThrowExceptionForHR(((IPropertyStore)link).GetValue(ref AppIdKey, out value));
                string stored;
                try { stored = value.Type == 31 ? Marshal.PtrToStringUni(value.Pointer) : ""; }
                finally { PropVariantClear(ref value); }
                bool own = String.Equals(stored, appId, StringComparison.Ordinal)
                    && String.Equals(path.ToString(), target, StringComparison.OrdinalIgnoreCase)
                    && String.Equals(args.ToString(), arguments, StringComparison.Ordinal);
                return own ? "ready" : "conflict";
            } catch (COMException) { return "conflict"; }
            finally { Marshal.FinalReleaseComObject(link); }
        }
        public static string Ensure(string file, string target, string arguments, string workDir, string appId) {
            string state = Inspect(file, target, arguments, appId);
            if (state != "missing") return state; // Never overwrite an existing, unrelated link.
            if (!File.Exists(target)) throw new FileNotFoundException();
            string directory = Path.GetDirectoryName(file);
            Directory.CreateDirectory(directory);
            string temporary = Path.Combine(directory, ".scrm-" + Guid.NewGuid().ToString("N") + ".lnk");
            object link = new ShellLink();
            try {
                IShellLinkW shell = (IShellLinkW)link;
                Marshal.ThrowExceptionForHR(shell.SetPath(target));
                Marshal.ThrowExceptionForHR(shell.SetArguments(arguments));
                Marshal.ThrowExceptionForHR(shell.SetWorkingDirectory(workDir));
                PropVariant value = new PropVariant();
                value.Type = 31; // VT_LPWSTR
                value.Pointer = Marshal.StringToCoTaskMemUni(appId);
                try {
                    Marshal.ThrowExceptionForHR(((IPropertyStore)link).SetValue(ref AppIdKey, ref value));
                    Marshal.ThrowExceptionForHR(((IPropertyStore)link).Commit());
                } finally { PropVariantClear(ref value); }
                ((IPersistFile)link).Save(temporary, true);
                // File.Move does not replace a destination created after the ownership check.
                File.Move(temporary, file);
            } finally {
                Marshal.FinalReleaseComObject(link);
                if (File.Exists(temporary)) File.Delete(temporary);
            }
            if (Inspect(file, target, arguments, appId) != "ready") throw new InvalidOperationException();
            return "created";
        }
    }
}
"""


POWERSHELL_TEMPLATE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$stage = 'request_decode'
$result = [ordered]@{supported=$true; status='available'; submitted=$false; banner_observed=$false; retry_safe=$true}
function Format-HResult([int]$code) { '0x{0:X8}' -f $code }
function Read-NotifierSetting($notifier, $report) {
    $setting = $notifier.Setting
    $report.notifier_setting = $setting.ToString()
    $report.notifier_setting_value = [int]$setting
    if ([int]$setting -ne 0) {
        $report.windows_notifications_enabled = $false
        $report.banner_block_reasons += 'notifier_' + $setting.ToString()
        $report.status = switch ([int]$setting) {
            1 {'disabled_for_app'}
            4 {'disabled_by_manifest'}
            default {'disabled_by_windows'}
        }
    }
    $report.banner_blocked = $report.banner_block_reasons.Count -gt 0
}
try {
    $request = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__PAYLOAD__')) | ConvertFrom-Json
    $appId = $request.app_id
    $stage = 'native_compile'
    Add-Type -TypeDefinition @'
__NATIVE_HELPER__
'@
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $stage = 'registry_read'
    $globalSettings = Get-ItemProperty -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\PushNotifications' -ErrorAction SilentlyContinue
    $appSettings = Get-ItemProperty -LiteralPath ('HKCU:\Software\Microsoft\Windows\CurrentVersion\Notifications\Settings\' + $appId) -ErrorAction SilentlyContinue
    $policy = Get-ItemProperty -LiteralPath 'HKCU:\Software\Policies\Microsoft\Windows\CurrentVersion\PushNotifications' -ErrorAction SilentlyContinue
    $machinePolicy = Get-ItemProperty -LiteralPath 'HKLM:\Software\Policies\Microsoft\Windows\CurrentVersion\PushNotifications' -ErrorAction SilentlyContinue
    $result.windows_notifications_enabled = $true
    $result.banner_enabled = -not ($null -ne $appSettings.ShowBanner -and $appSettings.ShowBanner -eq 0)
    $result.banner_block_reasons = @()
    if (($null -ne $globalSettings.ToastEnabled -and $globalSettings.ToastEnabled -eq 0) -or $policy.NoToastApplicationNotification -eq 1 -or $machinePolicy.NoToastApplicationNotification -eq 1) {
        $result.windows_notifications_enabled = $false; $result.status = 'disabled_by_windows'
        $result.banner_block_reasons += 'windows_notifications_disabled'
    } elseif ($null -ne $appSettings.Enabled -and $appSettings.Enabled -eq 0) {
        $result.windows_notifications_enabled = $false; $result.status = 'disabled_for_app'
        $result.banner_block_reasons += 'application_notifications_disabled'
    }
    if (-not $result.banner_enabled) { $result.banner_block_reasons += 'banner_disabled_for_app' }
    $result.banner_blocked = $result.banner_block_reasons.Count -gt 0
    $stage = 'shortcut_check'
    $programs = [Environment]::GetFolderPath([Environment+SpecialFolder]::Programs)
    if ([string]::IsNullOrEmpty($programs)) { throw [InvalidOperationException]::new() }
    $shortcut = [System.IO.Path]::Combine($programs, 'AI-SCRM.Workbench.lnk')
    $result.registration_status = [ScrmNotifications.Native]::Inspect($shortcut, $request.shortcut_target, $request.shortcut_arguments, $appId)
    $stage = 'native_diagnostics'
    $processAppId = ''
    $hr = [ScrmNotifications.Native]::ReadProcessAppId([ref]$processAppId)
    $result.process_app_id_hresult = Format-HResult $hr
    $result.process_app_id_matches = $hr -ge 0 -and $processAppId -ceq $appId
    $result.process_app_id_set = $false
    $state = 0
    $hr = [ScrmNotifications.Native]::SHQueryUserNotificationState([ref]$state)
    $result.notification_state_hresult = Format-HResult $hr
    $result.notification_state_value = $null
    $result.notification_state = 'unknown'
    $result.shell_accepts_notifications = $null
    if ($hr -eq 0 -and $state -ge 1 -and $state -le 7) {
        $result.notification_state_value = $state
        $result.notification_state = @('QUNS_NOT_PRESENT', 'QUNS_BUSY', 'QUNS_RUNNING_D3D_FULL_SCREEN', 'QUNS_PRESENTATION_MODE', 'QUNS_ACCEPTS_NOTIFICATIONS', 'QUNS_QUIET_TIME', 'QUNS_APP')[$state - 1]
        $result.shell_accepts_notifications = $state -eq 5
    }
    $session = [ScrmNotifications.Native]::ReadSession()
    $result.process_session_id = $session.ProcessSessionId
    $result.active_console_session_id = $session.ActiveConsoleSessionId
    $result.session_connect_state = $session.ConnectState
    $result.session_protocol_type = $session.ProtocolType
    $result.session_query_hresult = Format-HResult $session.HResult
    $result.interactive_session = $null
    if ($null -ne $session.ConnectState) {
        $result.interactive_session = $session.ProcessSessionId -ne 0 -and $session.ConnectState -eq 0
    }
    $result.focus_assist_status = 'unknown' # No public Windows 10 API contract is assumed.
    # Everything before this guard is read-only: no identity setter, registry or link writes.
    # Query the notifier before returning status, but register before querying on first send.
    if ($request.operation -eq 'status' -or -not $result.windows_notifications_enabled) {
        $stage = 'notifier_settings'
        $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
        Read-NotifierSetting $notifier $result
        $result | ConvertTo-Json -Compress
        exit 0
    }
    $stage = 'shortcut_register'
    $result.registration_status = [ScrmNotifications.Native]::Ensure($shortcut, $request.shortcut_target, $request.shortcut_arguments, $request.shortcut_working_directory, $appId)
    if ($result.registration_status -eq 'conflict') {
        $result.status = 'registration_conflict'
        $result | ConvertTo-Json -Compress
        exit 0
    }
    $stage = 'app_registration'
    $key = 'HKCU:\Software\Classes\AppUserModelId\' + $appId
    New-Item -Path $key -Force | Out-Null
    New-ItemProperty -Path $key -Name DisplayName -Value $request.app_name -PropertyType String -Force | Out-Null
    New-ItemProperty -Path $key -Name ShowInSettings -Value 1 -PropertyType DWord -Force | Out-Null
    $stage = 'process_identity'
    $hr = [ScrmNotifications.Native]::SetCurrentProcessExplicitAppUserModelID($appId)
    [Runtime.InteropServices.Marshal]::ThrowExceptionForHR($hr)
    $result.process_app_id_set = $true
    $hr = [ScrmNotifications.Native]::ReadProcessAppId([ref]$processAppId)
    $result.process_app_id_hresult = Format-HResult $hr
    [Runtime.InteropServices.Marshal]::ThrowExceptionForHR($hr)
    $result.process_app_id_matches = $processAppId -ceq $appId
    if (-not $result.process_app_id_matches) { throw [InvalidOperationException]::new() }
    $stage = 'notifier_settings'
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
    Read-NotifierSetting $notifier $result
    if (-not $result.windows_notifications_enabled) {
        $result | ConvertTo-Json -Compress
        exit 0
    }
    $stage = 'xml_load'
    $xml = [Windows.Data.Xml.Dom.XmlDocument]::new()
    $xml.LoadXml($request.xml)
    $stage = 'toast_create'
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $toast.Tag = $request.tag
    $toast.Group = 'scrm-messages'
    $toast.SuppressPopup = $false
    $toast.ExpirationTime = [DateTimeOffset]::Now.AddMinutes(10)
    $stage = 'toast_show'
    $result.retry_safe = $false
    $notifier.Show($toast)
    $result.submitted = $true
    $result.status = 'submitted'
    $stage = 'history_read'
    Start-Sleep -Milliseconds 150
    $history = @([Windows.UI.Notifications.ToastNotificationManager]::History.GetHistory($appId))
    $result.history_confirmed = @($history | Where-Object {$_.Tag -eq $request.tag -and $_.Group -eq 'scrm-messages'}).Count -gt 0
    $result | ConvertTo-Json -Compress
} catch {
    $errorObject = $_.Exception
    while ($null -ne $errorObject.InnerException) { $errorObject = $errorObject.InnerException }
    $result.status = 'windows_api_error'
    $result.error_type = 'WindowsApiError'
    $result.error_stage = $stage
    $result.error_hresult = Format-HResult $errorObject.HResult
    $result | ConvertTo-Json -Compress
    exit 1
}
"""


def _notification_xml(port: int, *, test: bool = False) -> str:
    """Keep user data out of XML and restrict activation to the local workbench."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("invalid local workbench port")
    title = "系统通知测试" if test else USER_CONFIG["title"]
    body = "这是 Windows 系统通知，收到新消息时会在这里提醒。" if test else USER_CONFIG["body"]
    return (
        f'<toast activationType="protocol" launch="http://127.0.0.1:{port}/notifications/open" duration="short">'
        f'<visual><binding template="ToastGeneric"><text>{title}</text><text>{body}</text></binding></visual></toast>'
    )


def _shortcut_payload() -> dict:
    """Describe the real entry point without importing or executing the application."""
    root = Path(__file__).resolve().parent
    frozen = bool(getattr(sys, "frozen", False))
    return {
        "shortcut_target": str(Path(sys.executable).resolve()),
        "shortcut_arguments": "" if frozen else subprocess.list2cmdline([str(root / "wecom_customer_service_demo.py")]),
        "shortcut_working_directory": str(Path(sys.executable).resolve().parent if frozen else root),
    }


def _encode_powershell(command: str) -> str:
    """Keep the C# shim below Windows' command-line limit; no script files needed."""
    compressed = base64.b64encode(gzip.compress(command.encode("utf-8"), mtime=0)).decode("ascii")
    bootstrap = (
        "$ErrorActionPreference='Stop';try{"
        f"$bytes=[Convert]::FromBase64String('{compressed}');"
        "$stream=[IO.MemoryStream]::new($bytes);"
        "$gzip=[IO.Compression.GZipStream]::new($stream,[IO.Compression.CompressionMode]::Decompress);"
        "$reader=[IO.StreamReader]::new($gzip,[Text.Encoding]::UTF8);"
        "$text=$reader.ReadToEnd();$reader.Dispose();"
        "& ([ScriptBlock]::Create($text))"
        "}catch{[Console]::WriteLine('{\"supported\":true,\"status\":\"windows_api_error\","
        "\"submitted\":false,\"error_stage\":\"script_bootstrap\",\"error_type\":\"WindowsApiError\"}');exit 1}"
    )
    return base64.b64encode(bootstrap.encode("utf-16-le")).decode("ascii")


_ERROR_STAGES = {
    "request_decode", "native_compile", "registry_read", "shortcut_check", "native_diagnostics",
    "notifier_settings", "shortcut_register", "app_registration", "process_identity", "xml_load",
    "toast_create", "toast_show", "history_read", "script_bootstrap", "process_start", "response_decode",
}
_SETTINGS = {"Enabled", "DisabledForApplication", "DisabledForUser", "DisabledByGroupPolicy", "DisabledByManifest"}
_STATES = {"unknown", "QUNS_NOT_PRESENT", "QUNS_BUSY", "QUNS_RUNNING_D3D_FULL_SCREEN", "QUNS_PRESENTATION_MODE",
           "QUNS_ACCEPTS_NOTIFICATIONS", "QUNS_QUIET_TIME", "QUNS_APP"}
_BLOCK_REASONS = {"windows_notifications_disabled", "application_notifications_disabled", "banner_disabled_for_app"} | {
    "notifier_" + setting for setting in _SETTINGS if setting != "Enabled"
}


def _safe_report(report: dict) -> dict:
    """Return fixed diagnostics only; never forward PowerShell errors or local paths."""
    statuses = {"available", "submitted", "windows_api_error", "disabled_by_windows", "disabled_for_app",
                "disabled_by_manifest", "registration_conflict"}
    if report.get("status") not in statuses:
        raise ValueError("invalid Windows notification response")
    safe = {"supported": True, "status": report["status"], "submitted": report.get("submitted") is True}
    boolean_fields = {
        "windows_notifications_enabled", "banner_enabled", "history_confirmed", "banner_observed",
        "banner_blocked", "shell_accepts_notifications", "process_app_id_matches", "process_app_id_set",
        "interactive_session", "retry_safe",
    }
    integer_fields = {"notifier_setting_value", "notification_state_value", "process_session_id",
                      "active_console_session_id", "session_connect_state", "session_protocol_type"}
    enums = {"notifier_setting": _SETTINGS, "notification_state": _STATES,
             "registration_status": {"missing", "ready", "created", "conflict"},
             "focus_assist_status": {"unknown"}, "error_stage": _ERROR_STAGES}
    for key, value in report.items():
        if key in boolean_fields and (isinstance(value, bool) or value is None):
            safe[key] = value
        elif key in integer_fields and (type(value) is int or value is None):
            safe[key] = value
        elif key in enums and isinstance(value, str) and value in enums[key]:
            safe[key] = value
        elif key in {"error_hresult", "process_app_id_hresult", "notification_state_hresult", "session_query_hresult"}:
            if isinstance(value, str) and len(value) == 10 and value.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in value[2:]):
                safe[key] = value
        elif key == "banner_block_reasons" and isinstance(value, list):
            safe[key] = [reason for reason in value if isinstance(reason, str) and reason in _BLOCK_REASONS]
    if "error_type" in report:
        safe["error_type"] = "WindowsApiError"
    # This transport has no event that confirms a rendered or human-observed banner.
    safe["banner_observed"] = False
    return safe


def show_windows_notification(*, port: int = 18080, tag: str = "status", test: bool = False,
                              operation: str = "notify", runner: Callable = subprocess.run) -> dict:
    """Use Windows' native Toast API through built-in PowerShell, never a web alert."""
    if os.name != "nt":
        return {"supported": False, "status": "unsupported_platform", "submitted": False}
    if os.environ.get("SCRM_DESKTOP_NOTIFICATIONS_DISABLED") == "1":
        return {"supported": True, "status": "disabled_for_process", "submitted": False}
    if operation not in {"notify", "status"}:
        raise ValueError("unsupported notification operation")
    if len(tag) > 16 or not tag.isalnum():
        raise ValueError("invalid notification tag")
    xml = _notification_xml(port, test=test)
    payload = {"operation": operation, "app_id": USER_CONFIG["app_id"], "app_name": USER_CONFIG["app_name"],
               "xml": xml, "tag": tag, **_shortcut_payload()}
    encoded_payload = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    command = POWERSHELL_TEMPLATE.replace("__NATIVE_HELPER__", SHELL_LINK_CSHARP).replace("__PAYLOAD__", encoded_payload)
    encoded_command = _encode_powershell(command)
    executable = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    stage = "process_start"
    try:
        result = runner(
            [str(executable), "-NoProfile", "-NonInteractive", "-Sta", "-EncodedCommand", encoded_command],
            capture_output=True, text=True, encoding="utf-8-sig", errors="replace",
            timeout=USER_CONFIG["timeout_seconds"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stage = "response_decode"
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        report = json.loads(lines[-1]) if lines else {}
        if not isinstance(report, dict):
            raise ValueError("invalid Windows notification response")
        safe = _safe_report(report)
        if result.returncode:
            safe["status"] = "windows_api_error"
        return safe
    except subprocess.TimeoutExpired:
        return {"supported": True, "status": "timeout_unknown", "submitted": False, "retry_safe": False}
    except (OSError, ValueError):
        return {"supported": True, "status": "windows_api_error", "submitted": False,
                "error_type": "WindowsApiError", "error_stage": stage}


class DesktopNotificationService:
    """Bounded background delivery with per-message de-duplication and burst coalescing."""

    def __init__(self, *, sender: Callable = show_windows_notification,
                 clock: Callable[[], float] = time.monotonic):
        self._sender = sender
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._recent: dict[str, float] = {}
        self._queue: queue.Queue = queue.Queue(maxsize=USER_CONFIG["queue_size"])
        self._worker: threading.Thread | None = None
        self._closed = False
        self._last_result: dict = {}

    @staticmethod
    def _key(*parts: str) -> str:
        return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()

    def notify(self, *, account_id: str, conversation_id: str, message_id: str, port: int) -> dict:
        """Queue a reminder without blocking message storage or model processing."""
        if not all(isinstance(value, str) and value.strip() for value in (account_id, conversation_id, message_id)):
            return {"accepted": False, "status": "missing_identity"}
        _notification_xml(port)
        key = self._key(account_id, conversation_id, message_id)
        conversation_key = self._key(account_id, conversation_id)
        now = self._clock()
        with self._lock:
            if self._closed:
                return {"accepted": False, "status": "closed"}
            if key in self._seen:
                return {"accepted": False, "status": "duplicate"}
            self._seen[key] = None
            while len(self._seen) > USER_CONFIG["remembered_messages"]:
                self._seen.popitem(last=False)
            previous = self._recent.get(conversation_key)
            if previous is not None and now - previous < USER_CONFIG["coalesce_seconds"]:
                return {"accepted": True, "status": "coalesced"}
            self._recent = {name: tick for name, tick in self._recent.items() if now - tick < 60}
            try:
                self._queue.put_nowait({"port": port, "tag": key[:16]})
            except queue.Full:
                return {"accepted": False, "status": "queue_full"}
            self._recent[conversation_key] = now
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="windows-message-notifications", daemon=True)
                self._worker.start()
        return {"accepted": True, "status": "queued"}

    def _run(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=1)
            except queue.Empty:
                with self._lock:
                    if self._closed:
                        return
                continue
            try:
                result = self._sender(**job)
            except Exception as error:
                result = {"supported": os.name == "nt", "status": "sender_error", "error_type": type(error).__name__, "submitted": False}
            finally:
                self._queue.task_done()
            with self._lock:
                self._last_result = result

    def test(self, *, port: int) -> dict:
        """Submit a single generic test reminder through the same Windows transport."""
        tag = self._key("test", str(time.time_ns()), str(port))[:16]
        result = self._sender(port=port, tag=tag, test=True)
        with self._lock:
            self._last_result = result
        return {**result, "accepted": bool(result.get("submitted"))}

    def status(self) -> dict:
        """Report OS delivery settings separately from the application's switch."""
        result = self._sender(operation="status")
        with self._lock:
            return {**result, "pending": self._queue.qsize(), "last_result": dict(self._last_result)}

    def close(self) -> None:
        with self._lock:
            self._closed = True
