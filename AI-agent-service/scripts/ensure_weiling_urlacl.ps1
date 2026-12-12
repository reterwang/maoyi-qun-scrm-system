[CmdletBinding()]
param(
    [int]$Port = 18160,
    [string]$User = "zz-20260401qtlk\admin"
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    Port = 18160
    User = "zz-20260401qtlk\admin"
}
# ========================================================================

$ErrorActionPreference = "Stop"
if (-not $PSBoundParameters.ContainsKey("Port")) { $Port = [int]$USER_CONFIG.Port }
if (-not $PSBoundParameters.ContainsKey("User")) { $User = [string]$USER_CONFIG.User }
if ($Port -lt 1 -or $Port -gt 65535) { throw "Port must be between 1 and 65535." }
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )) {
    throw "Run this script from an elevated PowerShell window."
}

$prefix = "http://+:$Port/"
& netsh http add urlacl "url=$prefix" "user=$User"
if ($LASTEXITCODE -ne 0 -and -not (netsh http show urlacl | Select-String -SimpleMatch $prefix)) {
    throw "Failed to reserve $prefix for $User."
}
Write-Output "URL ACL ready: $prefix -> $User"
