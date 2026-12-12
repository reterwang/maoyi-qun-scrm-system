[CmdletBinding()]
param(
    [string]$PackageDir,
    [string]$DockerInstallerUrl,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    PackageDir = "C:\Users\admin\Desktop\AI_Runtime_Server_Package"
    DockerInstallerUrl = "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe"
    RuntimeImage = "ai-customer-service-runtime:1.2.2"
    PostgresImage = "postgres:16-alpine"
    IncludeEnvWithSecrets = $true
}
# ========================================================================

function Write-Step([string]$Message) {
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

function Get-EnvValue([string]$Path, [string]$Name) {
    $line = Get-Content -LiteralPath $Path -Encoding UTF8 |
        Where-Object { $_ -match "^$([regex]::Escape($Name))=" } |
        Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim()
}

$sourceDir = Split-Path -Parent $PSScriptRoot
$resolvedPackageDir = if ($PSBoundParameters.ContainsKey("PackageDir")) { $PackageDir } else { $USER_CONFIG.PackageDir }
$resolvedInstallerUrl = if ($PSBoundParameters.ContainsKey("DockerInstallerUrl")) { $DockerInstallerUrl } else { $USER_CONFIG.DockerInstallerUrl }
$packageProjectDir = Join-Path $resolvedPackageDir "ai_customer_service"
$packageInstallerDir = Join-Path $packageProjectDir "installers"
$sourceEnv = Join-Path $sourceDir ".env"

if (-not (Test-Path -LiteralPath $sourceEnv)) { throw "Source .env does not exist: $sourceEnv" }
foreach ($name in @("MODEL_TOKEN", "RAG_TOKEN")) {
    if ([string]::IsNullOrWhiteSpace((Get-EnvValue -Path $sourceEnv -Name $name))) {
        throw "$name is missing from the source .env."
    }
}

& docker.exe info *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker Desktop must be running while the offline package is built." }

if (Test-Path -LiteralPath $resolvedPackageDir) {
    if (-not $Force) { throw "Package directory already exists. Use -Force to replace it: $resolvedPackageDir" }
    Remove-Item -LiteralPath $resolvedPackageDir -Recurse -Force
}
New-Item -ItemType Directory -Path $packageInstallerDir -Force | Out-Null

Write-Step "Copying Runtime project"
& robocopy.exe $sourceDir $packageProjectDir /E /R:2 /W:2 /XD .git .pytest_cache __pycache__ installers /XF .env | Out-Host
if ($LASTEXITCODE -ge 8) { throw "Project copy failed with robocopy exit code $LASTEXITCODE." }
if ($USER_CONFIG.IncludeEnvWithSecrets) {
    Copy-Item -LiteralPath $sourceEnv -Destination (Join-Path $packageProjectDir ".env")
}

Write-Step "Building the Runtime image"
Push-Location $sourceDir
try {
    & docker.exe compose build ai-runtime
    if ($LASTEXITCODE -ne 0) { throw "Runtime image build failed with exit code $LASTEXITCODE." }
} finally {
    Pop-Location
}

Write-Step "Saving Runtime and PostgreSQL images"
$imageArchive = Join-Path $packageInstallerDir "ai-runtime-images.tar"
& docker.exe image inspect $USER_CONFIG.PostgresImage *> $null
if ($LASTEXITCODE -ne 0) {
    & docker.exe pull $USER_CONFIG.PostgresImage
    if ($LASTEXITCODE -ne 0) { throw "PostgreSQL image download failed." }
}
& docker.exe save --output $imageArchive $USER_CONFIG.RuntimeImage $USER_CONFIG.PostgresImage
if ($LASTEXITCODE -ne 0) { throw "Docker image export failed with exit code $LASTEXITCODE." }

Write-Step "Downloading the full Docker Desktop installer"
$dockerInstaller = Join-Path $packageInstallerDir "DockerDesktopInstaller.exe"
& curl.exe --fail --location --retry 3 --output $dockerInstaller $resolvedInstallerUrl
if ($LASTEXITCODE -ne 0) { throw "Docker Desktop installer download failed." }
if ((Get-Item -LiteralPath $dockerInstaller).Length -lt 100MB) {
    throw "The downloaded Docker Desktop installer is unexpectedly small."
}

$entrypoint = @'
@echo off
call "%~dp0ai_customer_service\scripts\install_server.cmd"
'@
Set-Content -LiteralPath (Join-Path $resolvedPackageDir "INSTALL_ON_COMPUTER_B.cmd") -Value $entrypoint -Encoding ASCII

$readme = @'
AI Runtime offline server package

1. Copy this entire folder to computer B.
2. Double-click INSTALL_ON_COMPUTER_B.cmd.
3. Approve the administrator prompt.
4. Enter computer A's LAN IPv4 address.
5. If Docker or WSL asks for a reboot, restart Windows and run the same file again.

The package contains private API configuration. Keep it inside the company LAN.
'@
Set-Content -LiteralPath (Join-Path $resolvedPackageDir "README.txt") -Value $readme -Encoding UTF8

Write-Step "Writing checksums"
Get-FileHash -Algorithm SHA256 -LiteralPath $dockerInstaller, $imageArchive |
    ForEach-Object { "$($_.Hash) *$([IO.Path]::GetFileName($_.Path))" } |
    Set-Content -LiteralPath (Join-Path $packageInstallerDir "SHA256SUMS.txt") -Encoding ASCII

$size = (Get-ChildItem -LiteralPath $resolvedPackageDir -File -Recurse | Measure-Object Length -Sum).Sum
Write-Host "`nOffline package completed." -ForegroundColor Green
Write-Host "Path: $resolvedPackageDir"
Write-Host ("Size: {0:N2} GB" -f ($size / 1GB))
