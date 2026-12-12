[CmdletBinding()]
param(
    [string]$Version = "",
    [string]$Python = "",
    [string]$OutputRoot = "",
    [string]$BuildRoot = "",
    [string]$WeilingSource = "",
    [switch]$IncludeLocalSecrets,
    [switch]$IncludeImageModelToken,
    [switch]$SkipInstaller,
    [switch]$SkipWeiling,
    [switch]$Clean
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    Version = "1.0.75"
    Python = "python"
    OutputRoot = "dist\windows"
    BuildRoot = ".build\windows"
    WeilingSource = "weiling"
    SilkDecoderPath = ".build\tools\silk_v3_decoder.exe"
    SilkDecoderUrl = "https://raw.githubusercontent.com/kn007/silk-v3-decoder/507be6bca8ce1fb977a061481f1d79e8c610e309/windows/silk_v3_decoder.exe"
    SilkDecoderSha256 = "afe908fdf8bb5ddc3566caef224a365159a6216e517d8a915db50ce5ecf86d1b"
    Clean = $true
}
# ========================================================================

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
if (-not $Version) { $Version = $USER_CONFIG.Version }
if (-not $Python) { $Python = $USER_CONFIG.Python }
if (-not $OutputRoot) { $OutputRoot = Join-Path $repoRoot $USER_CONFIG.OutputRoot }
if (-not [System.IO.Path]::IsPathRooted($OutputRoot)) { $OutputRoot = Join-Path $repoRoot $OutputRoot }
if (-not $WeilingSource) { $WeilingSource = Join-Path $repoRoot $USER_CONFIG.WeilingSource }
if (-not [System.IO.Path]::IsPathRooted($WeilingSource)) { $WeilingSource = Join-Path $repoRoot $WeilingSource }
$doClean = if ($PSBoundParameters.ContainsKey("Clean")) { $Clean.IsPresent } else { [bool]$USER_CONFIG.Clean }

if (-not $BuildRoot) { $BuildRoot = $USER_CONFIG.BuildRoot }
if (-not [System.IO.Path]::IsPathRooted($BuildRoot)) { $BuildRoot = Join-Path $repoRoot $BuildRoot }
$buildRoot = [System.IO.Path]::GetFullPath($BuildRoot)
$pyiDist = Join-Path $buildRoot "pyinstaller-dist"
$pyiWork = Join-Path $buildRoot "pyinstaller-work"
$specRoot = Join-Path $buildRoot "spec"
$portable = Join-Path $OutputRoot "AI-SCRM-$Version"
$updateStage = Join-Path $buildRoot "update-package"
$packagedConfigSource = Join-Path $repoRoot "customer_service_config.packaged.json"
$packagedConfigBuild = Join-Path $buildRoot "customer_service_config.packaged.json"
$silkDecoder = Join-Path $repoRoot $USER_CONFIG.SilkDecoderPath
$thirdPartyNotices = Join-Path $repoRoot "THIRD_PARTY_NOTICES.txt"

if ($doClean) {
    $repoPrefix = $repoRoot.TrimEnd([char[]]@('\', '/')) + [System.IO.Path]::DirectorySeparatorChar
    foreach ($target in @($buildRoot, $portable)) {
        $full = [System.IO.Path]::GetFullPath($target)
        if (-not $full.StartsWith($repoPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Refusing to clean path outside repository: $full"
        }
        if (Test-Path -LiteralPath $full) { Remove-Item -LiteralPath $full -Recurse -Force }
    }
}
New-Item -ItemType Directory -Force -Path $pyiDist, $pyiWork, $specRoot, $portable, $updateStage | Out-Null

$silkDecoderParent = Split-Path -Parent $silkDecoder
New-Item -ItemType Directory -Force -Path $silkDecoderParent | Out-Null
if (-not (Test-Path -LiteralPath $silkDecoder)) {
    Invoke-WebRequest -UseBasicParsing -Uri $USER_CONFIG.SilkDecoderUrl -OutFile $silkDecoder
}
$silkDecoderHash = (Get-FileHash -LiteralPath $silkDecoder -Algorithm SHA256).Hash.ToLowerInvariant()
if ($silkDecoderHash -ne $USER_CONFIG.SilkDecoderSha256) {
    throw "SILK decoder hash mismatch: $silkDecoderHash"
}

$packagedConfig = [System.IO.File]::ReadAllText($packagedConfigSource, [System.Text.UTF8Encoding]::new($false)) | ConvertFrom-Json
if (-not [string]$packagedConfig.auth_server_url) {
    throw "Packaged config must define auth_server_url."
}
if (-not [string]$packagedConfig.auth_public_key) {
    throw "Packaged config must pin auth_public_key before building."
}
$runtimeSecretLines = @()
if ($IncludeImageModelToken) {
    $sourceEnv = Join-Path $repoRoot ".env"
    if (-not (Test-Path -LiteralPath $sourceEnv -PathType Leaf)) {
        throw "Runtime credentials requested but source .env was not found."
    }
    $runtimeSecretLines = @(Get-Content -LiteralPath $sourceEnv | Where-Object {
        $_ -match '^\s*(ZHUAN_AI_TOKEN|FEISHU_HANDOFF_APP_SECRET)\s*=\s*.+$'
    })
    $imageTokenLine = $runtimeSecretLines | Where-Object { $_ -match '^\s*ZHUAN_AI_TOKEN\s*=' } | Select-Object -First 1
    $feishuSecretLine = $runtimeSecretLines | Where-Object { $_ -match '^\s*FEISHU_HANDOFF_APP_SECRET\s*=' } | Select-Object -First 1
    if (-not $imageTokenLine) { throw "ZHUAN_AI_TOKEN is missing from source .env." }
    if (-not $feishuSecretLine) { throw "FEISHU_HANDOFF_APP_SECRET is missing from source .env." }
    $packagedConfig | Add-Member -NotePropertyName image_recognition_token -NotePropertyValue (($imageTokenLine -split '=', 2)[1].Trim()) -Force
    $packagedConfig | Add-Member -NotePropertyName feishu_handoff_app_secret -NotePropertyValue (($feishuSecretLine -split '=', 2)[1].Trim()) -Force
}
$packagedConfig.app_version = $Version
$packagedConfigJson = $packagedConfig | ConvertTo-Json -Depth 8
[System.IO.File]::WriteAllText($packagedConfigBuild, $packagedConfigJson, [System.Text.UTF8Encoding]::new($false))

& $Python -c "import cryptography, PyInstaller, pymysql; print('build dependencies ok')"
if ($LASTEXITCODE -ne 0) { throw "Install requirements-build.txt into the selected Python environment first." }

# PyInstaller can incorrectly classify an otherwise working Windows Tcl/Tk
# installation as broken and omit tkinter from a one-file build. Resolve the
# selected interpreter's own runtime and bundle all tkinter/Tcl/Tk pieces
# explicitly so Launcher.exe does not depend on Python being installed on the
# target computer.
$pythonRoot = (& $Python -c "import pathlib, sys; print(pathlib.Path(sys.base_prefix).resolve())").Trim()
if ($LASTEXITCODE -ne 0 -or -not $pythonRoot) { throw "Unable to resolve the selected Python runtime." }
$tkinterLib = Join-Path $pythonRoot "Lib\tkinter"
$tkinterPyd = Join-Path $pythonRoot "DLLs\_tkinter.pyd"
$tclDll = Join-Path $pythonRoot "DLLs\tcl86t.dll"
$tkDll = Join-Path $pythonRoot "DLLs\tk86t.dll"
$tclLibrary = Join-Path $pythonRoot "tcl\tcl8.6"
$tkLibrary = Join-Path $pythonRoot "tcl\tk8.6"
foreach ($tkPath in @($tkinterLib, $tkinterPyd, $tclDll, $tkDll, $tclLibrary, $tkLibrary)) {
    if (-not (Test-Path -LiteralPath $tkPath)) { throw "Required tkinter runtime component was not found: $tkPath" }
}

$common = @(
    "--noconfirm", "--clean", "--onefile", "--noconsole",
    "--distpath", $pyiDist,
    "--workpath", $pyiWork,
    "--specpath", $specRoot
)

& $Python -m PyInstaller @common `
    --name SCRM `
    --add-data "$(Join-Path $repoRoot 'customer_service_schema.sql');." `
    --add-data "$packagedConfigBuild;." `
    --add-data "$thirdPartyNotices;." `
    --add-binary "$silkDecoder;." `
    --collect-all cryptography `
    --hidden-import pymysql `
    (Join-Path $repoRoot "wecom_customer_service_demo.py")
if ($LASTEXITCODE -ne 0) { throw "SCRM.exe build failed" }

& $Python -m PyInstaller @common --name Update (Join-Path $repoRoot "scrm_updater.py")
if ($LASTEXITCODE -ne 0) { throw "Update.exe build failed" }
& $Python -m PyInstaller @common `
    --uac-admin `
    --hidden-import tkinter `
    --add-data "$tkinterLib;tkinter" `
    --add-binary "$tkinterPyd;." `
    --add-binary "$tclDll;." `
    --add-binary "$tkDll;." `
    --add-data "$tclLibrary;_tcl_data" `
    --add-data "$tkLibrary;_tk_data" `
    --runtime-hook (Join-Path $repoRoot "scripts\pyi_rth_tkinter_explicit.py") `
    --add-data "$packagedConfigBuild;." `
    --name Launcher `
    (Join-Path $repoRoot "scrm_launcher.py")
if ($LASTEXITCODE -ne 0) { throw "Launcher.exe build failed" }

Copy-Item -LiteralPath (Join-Path $pyiDist "SCRM.exe") -Destination $portable
Copy-Item -LiteralPath (Join-Path $pyiDist "Update.exe") -Destination $portable
Copy-Item -LiteralPath (Join-Path $pyiDist "Launcher.exe") -Destination $portable
Copy-Item -LiteralPath (Join-Path $repoRoot "scripts\start_weiling_manual.ps1") -Destination $portable
Copy-Item -LiteralPath (Join-Path $repoRoot "StartWeiling.bat") -Destination $portable
Copy-Item -LiteralPath (Join-Path $repoRoot ".env.example") -Destination (Join-Path $portable ".env.example")

if ($IncludeImageModelToken) {
    Set-Content -LiteralPath (Join-Path $portable ".env") -Value $runtimeSecretLines -Encoding UTF8
}

if ($IncludeLocalSecrets) {
    & $Python (Join-Path $repoRoot "scripts\export_scrm_runtime_env.py") `
        --target (Join-Path $portable ".env")
    if ($LASTEXITCODE -ne 0) { throw "Local credential env export failed" }
}

if (-not $SkipWeiling) {
    if (-not (Test-Path -LiteralPath $WeilingSource -PathType Container)) {
        throw "Weiling source directory not found: $WeilingSource"
    }
    $weilingTarget = Join-Path $portable "weiling"
    & $Python (Join-Path $repoRoot "scripts\prepare_weiling_bundle.py") --source $WeilingSource --target $weilingTarget
    if ($LASTEXITCODE -ne 0) { throw "Weiling bundle preparation failed" }
}

$manifest = [ordered]@{
    product = "AI-SCRM"
    version = $Version
    generated_at = [DateTimeOffset]::Now.ToString("o")
    update_scope = @("SCRM.exe")
    auth_server = [string]$packagedConfig.auth_server_url
}
$manifestJson = $manifest | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText((Join-Path $portable "manifest.json"), $manifestJson, [System.Text.UTF8Encoding]::new($false))

Copy-Item -LiteralPath (Join-Path $portable "SCRM.exe") -Destination $updateStage
[System.IO.File]::WriteAllText((Join-Path $updateStage "manifest.json"), $manifestJson, [System.Text.UTF8Encoding]::new($false))
$updateZip = Join-Path $OutputRoot "scrm-update-$Version.zip"
if (Test-Path -LiteralPath $updateZip) { Remove-Item -LiteralPath $updateZip -Force }
Compress-Archive -Path (Join-Path $updateStage "*") -DestinationPath $updateZip -CompressionLevel Optimal
$updateHash = (Get-FileHash -LiteralPath $updateZip -Algorithm SHA256).Hash.ToLowerInvariant()

$installer = $null
if (-not $SkipInstaller) {
    $isccCandidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
    $iscc = $isccCandidates | Select-Object -First 1
    if ($iscc) {
        & $iscc "/DMyAppVersion=$Version" "/DSourceDir=$portable" "/DOutputDir=$OutputRoot" (Join-Path $repoRoot "packaging\AI-SCRM.iss")
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed" }
        $installer = Join-Path $OutputRoot "AI-SCRM-Setup-$Version.exe"
    } else {
        Write-Warning "Inno Setup 6 not found. Portable folder and update zip were still produced."
    }
}

[ordered]@{
    ok = $true
    version = $Version
    portable_dir = $portable
    installer = $installer
    update_zip = $updateZip
    update_sha256 = $updateHash
} | ConvertTo-Json -Depth 3
