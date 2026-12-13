[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$Python = "",
    [string]$OutputRoot = "",
    [string]$SafeDeployHelper = "",
    [switch]$SkipWheelDownload,
    [switch]$Clean
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    Version = "0.3.0"
    Python = "python"
    OutputRoot = "dist\server"
    SafeDeployHelper = "C:\Users\admin\.codex\skills\zhuanos-server-ops\scripts\safe-compose-deploy.sh"
    LinuxPlatform = "manylinux2014_x86_64"
    PythonVersion = "312"
    Clean = $true
}
# ========================================================================

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
if (-not $Version) { $Version = $USER_CONFIG.Version }
if (-not $Python) { $Python = $USER_CONFIG.Python }
if (-not $OutputRoot) { $OutputRoot = Join-Path $repoRoot $USER_CONFIG.OutputRoot }
if (-not [System.IO.Path]::IsPathRooted($OutputRoot)) { $OutputRoot = Join-Path $repoRoot $OutputRoot }
if (-not $SafeDeployHelper) { $SafeDeployHelper = $USER_CONFIG.SafeDeployHelper }
$doClean = if ($PSBoundParameters.ContainsKey("Clean")) { $Clean.IsPresent } else { [bool]$USER_CONFIG.Clean }

$stage = Join-Path $repoRoot ".build\scrm-admin-$Version"
$appStage = Join-Path $stage "scrm_admin"
$wheelhouse = Join-Path $appStage "wheelhouse"
$archive = Join-Path $OutputRoot "scrm-admin-deploy-$Version.tar.gz"
if ($doClean -and (Test-Path -LiteralPath $stage)) {
    $resolved = [System.IO.Path]::GetFullPath($stage)
    if (-not $resolved.StartsWith($repoRoot, [System.StringComparison]::OrdinalIgnoreCase)) { throw "Unsafe stage path: $resolved" }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $appStage, $wheelhouse, $OutputRoot | Out-Null

$source = Join-Path $repoRoot "scrm_admin"
foreach ($name in @("app.py", "badcases.py", "badcase_feishu.py", "handoff_cards.py", "compose.yaml", "Dockerfile", "requirements.txt", "requirements.lock", ".dockerignore", ".env.example")) {
    Copy-Item -LiteralPath (Join-Path $source $name) -Destination $appStage -Force
}
Copy-Item -LiteralPath (Join-Path $source "static") -Destination $appStage -Recurse -Force
Copy-Item -LiteralPath (Join-Path $repoRoot "scripts\deploy_scrm_admin.sh") -Destination (Join-Path $stage "deploy_scrm_admin.sh") -Force
Copy-Item -LiteralPath $SafeDeployHelper -Destination (Join-Path $stage "safe-compose-deploy.sh") -Force

foreach ($required in @("app.py", "badcases.py", "handoff_cards.py", "compose.yaml", "Dockerfile", "requirements.lock")) {
    if (-not (Test-Path -LiteralPath (Join-Path $appStage $required) -PathType Leaf)) {
        throw "Admin bundle is missing required file: $required"
    }
}

if (-not $SkipWheelDownload) {
    & $Python -m pip download --disable-pip-version-check `
        --dest $wheelhouse `
        --platform $USER_CONFIG.LinuxPlatform `
        --python-version $USER_CONFIG.PythonVersion `
        --implementation cp `
        --only-binary=:all: `
        -r (Join-Path $source "requirements.lock")
    if ($LASTEXITCODE -ne 0) { throw "Linux wheel download failed" }
}
if (-not (Get-ChildItem -LiteralPath $wheelhouse -Filter "*.whl" -File)) { throw "Wheelhouse is empty" }

tar.exe -czf $archive -C $stage scrm_admin deploy_scrm_admin.sh safe-compose-deploy.sh
if ($LASTEXITCODE -ne 0) { throw "tar bundle creation failed" }
$hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
[ordered]@{ ok = $true; version = $Version; archive = $archive; sha256 = $hash; wheel_count = @(Get-ChildItem -LiteralPath $wheelhouse -Filter "*.whl" -File).Count } | ConvertTo-Json
