[CmdletBinding()]
param(
    [string]$WeilingPath = "",
    [string]$OldPrefix = "",
    [string]$NewPrefix = "",
    [switch]$DryRun,
    [switch]$Force
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    WeilingPath = "dist\windows\AI-SCRM-1.0.5\weiling\Weiling.exe"
    OldPrefix = "http://*:8061/message/"
    # Must remain the same length as the original 8061 prefix. 9067 is
    # deliberately outside the Windows/HNS reserved 8001-8655 range.
    NewPrefix = "http://*:9067/message/"
    DryRun = $false
    Force = $false
}
# ========================================================================

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
if (-not $WeilingPath) { $WeilingPath = [string]$USER_CONFIG.WeilingPath }
if (-not [IO.Path]::IsPathRooted($WeilingPath)) { $WeilingPath = Join-Path $repoRoot $WeilingPath }
if (-not $OldPrefix) { $OldPrefix = [string]$USER_CONFIG.OldPrefix }
if (-not $NewPrefix) { $NewPrefix = [string]$USER_CONFIG.NewPrefix }
if (-not $PSBoundParameters.ContainsKey("DryRun")) { $DryRun = [bool]$USER_CONFIG.DryRun }
if (-not $PSBoundParameters.ContainsKey("Force")) { $Force = [bool]$USER_CONFIG.Force }

if ($OldPrefix.Length -ne $NewPrefix.Length) {
    throw "OldPrefix and NewPrefix must have the same length for an in-place metadata patch."
}
$resolved = (Resolve-Path -LiteralPath $WeilingPath -ErrorAction Stop).Path
$bytes = [IO.File]::ReadAllBytes($resolved)
$oldBytes = [Text.Encoding]::Unicode.GetBytes($OldPrefix)
$newBytes = [Text.Encoding]::Unicode.GetBytes($NewPrefix)

function Find-BytePattern {
    param([byte[]]$Source, [byte[]]$Pattern)
    $matches = [Collections.Generic.List[int]]::new()
    $i = 0
    while ($i -le $Source.Length - $Pattern.Length) {
        $i = [Array]::IndexOf($Source, $Pattern[0], $i)
        if ($i -lt 0 -or $i -gt $Source.Length - $Pattern.Length) { break }
        $matched = $true
        for ($j = 1; $j -lt $Pattern.Length; $j++) {
            if ($Source[$i + $j] -ne $Pattern[$j]) {
                $matched = $false
                break
            }
        }
        if ($matched) { $matches.Add($i) }
        $i++
    }
    return $matches.ToArray()
}

$oldMatches = @(Find-BytePattern -Source $bytes -Pattern $oldBytes)
$newMatches = @(Find-BytePattern -Source $bytes -Pattern $newBytes)
if ($oldMatches.Count -eq 0 -and $newMatches.Count -eq 1) {
    Write-Output "Weiling WebSocket prefix already patched: $NewPrefix"
    exit 0
}
if ($oldMatches.Count -ne 1) {
    throw "Expected exactly one '$OldPrefix' occurrence, found $($oldMatches.Count)."
}
if ($newMatches.Count -gt 0 -and -not $Force) {
    throw "New prefix already exists elsewhere; rerun with -Force only after inspecting the executable."
}

Write-Output "Weiling WebSocket prefix: $OldPrefix -> $NewPrefix"
Write-Output "Executable: $resolved"
if ($DryRun) {
    Write-Output "Dry run complete; no file was changed."
    exit 0
}

$backup = "$resolved.pre_reserved_port_fix"
if (-not (Test-Path -LiteralPath $backup)) {
    Copy-Item -LiteralPath $resolved -Destination $backup
}
[Array]::Copy($newBytes, 0, $bytes, $oldMatches[0], $newBytes.Length)
[IO.File]::WriteAllBytes($resolved, $bytes)

$verifiedBytes = [IO.File]::ReadAllBytes($resolved)
$remainingOld = @(Find-BytePattern -Source $verifiedBytes -Pattern $oldBytes)
$verifiedNew = @(Find-BytePattern -Source $verifiedBytes -Pattern $newBytes)
if ($remainingOld.Count -ne 0 -or $verifiedNew.Count -ne 1) {
    Copy-Item -LiteralPath $backup -Destination $resolved -Force
    throw "Patch verification failed; the original executable was restored."
}
Write-Output "Patch complete. Backup: $backup"
