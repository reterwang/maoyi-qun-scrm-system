[CmdletBinding()]
param(
    [string]$ScrmExe = "",
    [string]$WeilingExe = "",
    [string]$WeilingConfig = "",
    [int]$HttpPort = 0,
    [int]$WebSocketPort = 0,
    [string]$WebSocketPath = "",
    [int]$ScrmPort = 0,
    [string]$UrlAclUser = "",
    [int]$ReadyTimeoutSeconds = 0
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    ScrmExe = "C:\Users\admin\Desktop\wecom\dist\windows\AI-SCRM-1.0.8\SCRM.exe"
    WeilingExe = "C:\Users\admin\Desktop\wecom\dist\windows\AI-SCRM-1.0.8\weiling\Weiling.exe"
    WeilingConfig = "C:\Users\admin\Desktop\wecom\dist\windows\AI-SCRM-1.0.8\weiling\config.ini"
    HttpPort = 18160
    WebSocketPort = 9067
    WebSocketPath = "message"
    ScrmPort = 18080
    UrlAclUser = "ZZ-20260401QTLK\admin"
    ReadyTimeoutSeconds = 20
}
# ========================================================================

$ErrorActionPreference = "Stop"
if (-not $ScrmExe) { $ScrmExe = [string]$USER_CONFIG.ScrmExe }
if (-not $WeilingExe) { $WeilingExe = [string]$USER_CONFIG.WeilingExe }
if (-not $WeilingConfig) { $WeilingConfig = [string]$USER_CONFIG.WeilingConfig }
if (-not $HttpPort) { $HttpPort = [int]$USER_CONFIG.HttpPort }
if (-not $WebSocketPort) { $WebSocketPort = [int]$USER_CONFIG.WebSocketPort }
if (-not $WebSocketPath) { $WebSocketPath = [string]$USER_CONFIG.WebSocketPath }
if (-not $ScrmPort) { $ScrmPort = [int]$USER_CONFIG.ScrmPort }
if (-not $UrlAclUser) { $UrlAclUser = [string]$USER_CONFIG.UrlAclUser }
if (-not $ReadyTimeoutSeconds) { $ReadyTimeoutSeconds = [int]$USER_CONFIG.ReadyTimeoutSeconds }

$isAdministrator = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdministrator) { throw "Run this script from an elevated PowerShell window." }
foreach ($path in @($ScrmExe, $WeilingExe, $WeilingConfig)) {
    if (-not (Test-Path -LiteralPath $path)) { throw "Required path not found: $path" }
}

function Wait-ListeningPort([int]$Port, [int]$TimeoutSeconds) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

$configText = Get-Content -Raw -LiteralPath $WeilingConfig
$updatedConfig = if ($configText -match '(?m)^Port=\d+\s*$') {
    [regex]::Replace($configText, '(?m)^Port=\d+\s*$', "Port=$HttpPort")
} else {
    $configText.TrimEnd() + [Environment]::NewLine + "Port=$HttpPort" + [Environment]::NewLine
}
if ($updatedConfig -ne $configText) {
    $backup = "$WeilingConfig.pre_http_$HttpPort"
    if (-not (Test-Path -LiteralPath $backup)) { Copy-Item -LiteralPath $WeilingConfig -Destination $backup }
    Set-Content -LiteralPath $WeilingConfig -Value $updatedConfig -Encoding UTF8
}

$urlPrefix = "http://+:$HttpPort/"
$urlAcl = (& netsh http show urlacl "url=$urlPrefix" 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0 -or $urlAcl -notlike "*$urlPrefix*") {
    & netsh http add urlacl "url=$urlPrefix" "user=$UrlAclUser" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed to reserve $urlPrefix for $UrlAclUser." }
}

$webSocketPrefix = "http://*:$WebSocketPort/$($WebSocketPath.Trim('/'))/"
$webSocketUrlAcl = (& netsh http show urlacl "url=$webSocketPrefix" 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0 -or $webSocketUrlAcl -notlike "*$webSocketPrefix*") {
    & netsh http add urlacl "url=$webSocketPrefix" "user=$UrlAclUser" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed to reserve $webSocketPrefix for $UrlAclUser." }
}

Get-Process -Name SCRM -ErrorAction SilentlyContinue | Stop-Process -Force
Get-Process -Name Weiling -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 2

$scrmProcess = Start-Process -FilePath $ScrmExe -WorkingDirectory (Split-Path -Parent $ScrmExe) -WindowStyle Hidden -PassThru
if (-not (Wait-ListeningPort -Port $ScrmPort -TimeoutSeconds $ReadyTimeoutSeconds)) {
    throw "SCRM did not listen on port $ScrmPort."
}

$weilingProcess = Start-Process -FilePath $WeilingExe -WorkingDirectory (Split-Path -Parent $WeilingExe) -PassThru
if (-not (Wait-ListeningPort -Port $HttpPort -TimeoutSeconds $ReadyTimeoutSeconds)) {
    throw "Weiling did not listen on port $HttpPort."
}
if (-not (Wait-ListeningPort -Port $WebSocketPort -TimeoutSeconds $ReadyTimeoutSeconds)) {
    throw "Weiling WebSocket did not listen on port $WebSocketPort."
}

[pscustomobject]@{
    ok = $true
    scrm_pid = $scrmProcess.Id
    scrm_port = $ScrmPort
    weiling_pid = $weilingProcess.Id
    weiling_http_port = $HttpPort
    weiling_websocket_port = $WebSocketPort
    weiling_config = $WeilingConfig
} | ConvertTo-Json
