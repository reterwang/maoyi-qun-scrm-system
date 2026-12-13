#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\windows\AI-SCRM-1.0.0"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist\windows"
#endif

[Setup]
AppId={{5E69B376-2B3D-42A7-967F-9104D982E0B1}
AppName=AI 客服与本地 SCRM
AppVersion={#MyAppVersion}
AppPublisher=Zhuan
DefaultDirName={autopf}\AI-SCRM
DefaultGroupName=AI-SCRM
OutputDir={#OutputDir}
OutputBaseFilename=AI-SCRM-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\Launcher.exe

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式："; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\AI-SCRM"; Filename: "{app}\Launcher.exe"; WorkingDir: "{app}"
Name: "{group}\手动启动微灵"; Filename: "{app}\StartWeiling.bat"; WorkingDir: "{app}"
Name: "{autodesktop}\AI-SCRM"; Filename: "{app}\Launcher.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AI-SCRM Local Network"" program=""{app}\SCRM.exe"""; Flags: runhidden; StatusMsg: "正在更新 AI-SCRM 局域网防火墙规则..."
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""AI-SCRM Local Network"" dir=in action=allow program=""{app}\SCRM.exe"" enable=yes profile=private protocol=TCP"; Flags: runhidden; StatusMsg: "正在允许 AI-SCRM 通过专用局域网访问..."
Filename: "{app}\Launcher.exe"; Description: "启动 AI-SCRM"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AI-SCRM Local Network"" program=""{app}\SCRM.exe"""; Flags: runhidden; RunOnceId: "RemoveAISCRMFirewallRule"
