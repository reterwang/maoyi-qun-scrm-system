[CmdletBinding()]
param(
    [string]$WeilingPath = "",
    [int]$WaitSeconds = 3
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    RelativeWeilingPath = "weiling\Weiling.exe"
    WaitSeconds = 3
}
# ========================================================================

$ErrorActionPreference = "Stop"
# The source script lives under scripts\, while the build copies it to the
# portable package root. Resolve both layouts so StartWeiling.bat works from
# the repository and from an extracted package.
$rootCandidate = if ((Split-Path -Leaf $PSScriptRoot) -ieq "scripts") {
    Join-Path $PSScriptRoot ".."
} else {
    $PSScriptRoot
}
$root = (Resolve-Path -LiteralPath $rootCandidate).Path
if (-not $WeilingPath) { $WeilingPath = Join-Path $root $USER_CONFIG.RelativeWeilingPath }
if (-not $PSBoundParameters.ContainsKey("WaitSeconds")) { $WaitSeconds = [int]$USER_CONFIG.WaitSeconds }
$resolved = (Resolve-Path -LiteralPath $WeilingPath -ErrorAction Stop).Path
$workingDirectory = Split-Path -Parent $resolved
$process = Start-Process -FilePath $resolved -WorkingDirectory $workingDirectory -Verb RunAs -PassThru
Start-Sleep -Seconds ([Math]::Max(1, $WaitSeconds))
if ($process.HasExited) {
    Write-Error ("Weiling exited immediately; check weiling\logs or the Windows Application event log. Path: {0}" -f $resolved)
    exit 1
}
Write-Output ("Weiling started: {0}" -f $resolved)
