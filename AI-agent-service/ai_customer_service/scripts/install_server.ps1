[CmdletBinding()]
param(
    [string]$DeployDir,
    [string]$ManagerIp,
    [int]$RuntimePort,
    [switch]$SkipDockerInstall,
    [switch]$SkipOpenSsh,
    [switch]$SkipStart
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$logRoot = Join-Path $env:ProgramData "AIService\logs"
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$script:InstallerLog = Join-Path $logRoot ("install-{0}.log" -f (Get-Date -Format "yyyyMMdd-HHmmss"))
Start-Transcript -Path $script:InstallerLog -Append | Out-Null

trap {
    Write-Host "`nINSTALLATION FAILED" -ForegroundColor Red
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host "Log file: $script:InstallerLog" -ForegroundColor Yellow
    try { Stop-Transcript | Out-Null } catch {}
    Read-Host "Press Enter to close"
    exit 1
}

# ============================== USER_CONFIG ==============================
# Edit these defaults before moving the project folder to computer B.
$USER_CONFIG = @{
    DeployDir                    = "C:\AIService\ai_customer_service"
    ManagerIp                   = ""       # Computer A LAN IPv4; prompted when empty.
    RuntimePort                 = 18100
    RuntimeBindHost             = "0.0.0.0"
    InstallDockerDesktop        = $true
    InstallOpenSshServer        = $true
    ConfigureFirewall           = $true
    StartContainers             = $true
    DockerReadyTimeoutSeconds   = 300
    HealthReadyTimeoutSeconds   = 180
    BundledDockerInstaller      = "installers\DockerDesktopInstaller.exe"
    OfflineImageArchive         = "installers\ai-runtime-images.tar"
    ConfigureWindowsStaticIp    = $false   # Prefer a DHCP reservation on the router.
    NetworkInterfaceAlias       = ""
    StaticIpAddress             = ""
    StaticIpPrefixLength        = 24
    StaticIpGateway             = ""
    StaticDnsServers            = @()
}
# ========================================================================

function Write-Step([string]$Message) {
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Resolve-DockerCli {
    $command = Get-Command docker.exe -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }

    $candidates = @(
        "$env:ProgramFiles\Docker\Docker\resources\bin\docker.exe",
        "$env:LOCALAPPDATA\Programs\DockerDesktop\resources\bin\docker.exe"
    )
    return $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}

function Resolve-DockerDesktop {
    $candidates = @(
        "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe",
        "$env:LOCALAPPDATA\Programs\DockerDesktop\Docker Desktop.exe"
    )
    return $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}

function Set-EnvValue([string]$Path, [string]$Name, [string]$Value) {
    $lines = if (Test-Path -LiteralPath $Path) {
        @(Get-Content -LiteralPath $Path -Encoding UTF8)
    } else {
        @()
    }
    $pattern = "^$([regex]::Escape($Name))="
    $updated = $false
    for ($index = 0; $index -lt $lines.Count; $index++) {
        if ($lines[$index] -match $pattern) {
            $lines[$index] = "$Name=$Value"
            $updated = $true
            break
        }
    }
    if (-not $updated) { $lines += "$Name=$Value" }
    Set-Content -LiteralPath $Path -Value $lines -Encoding UTF8
}

function Get-EnvValue([string]$Path, [string]$Name) {
    $line = Get-Content -LiteralPath $Path -Encoding UTF8 |
        Where-Object { $_ -match "^$([regex]::Escape($Name))=" } |
        Select-Object -Last 1
    if (-not $line) { return "" }
    return ($line -split "=", 2)[1].Trim()
}

function New-RandomPassword {
    $bytes = New-Object byte[] 24
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $generator.GetBytes($bytes)
    } finally {
        $generator.Dispose()
    }
    return ([Convert]::ToBase64String($bytes) -replace '[+/=]', '')
}

function Initialize-PostgresCredentials([string]$Path) {
    $password = Get-EnvValue -Path $Path -Name "POSTGRES_PASSWORD"
    if (-not [string]::IsNullOrWhiteSpace($password) -and $password -ne "change-me") {
        return
    }

    $password = New-RandomPassword
    $database = Get-EnvValue -Path $Path -Name "POSTGRES_DB"
    $user = Get-EnvValue -Path $Path -Name "POSTGRES_USER"
    if ([string]::IsNullOrWhiteSpace($database)) { $database = "ai_customer_service" }
    if ([string]::IsNullOrWhiteSpace($user)) { $user = "ai_runtime" }

    Set-EnvValue -Path $Path -Name "POSTGRES_DB" -Value $database
    Set-EnvValue -Path $Path -Name "POSTGRES_USER" -Value $user
    Set-EnvValue -Path $Path -Name "POSTGRES_PASSWORD" -Value $password
    Set-EnvValue -Path $Path -Name "DATABASE_URL" `
        -Value "postgresql://${user}:${password}@postgres:5432/${database}"
    Write-Host "Generated a local PostgreSQL password." -ForegroundColor Green
}

function Assert-Environment([string]$Path) {
    $missing = @()
    foreach ($name in @("MODEL_TOKEN", "RAG_TOKEN", "POSTGRES_PASSWORD")) {
        $value = Get-EnvValue -Path $Path -Name $name
        if ([string]::IsNullOrWhiteSpace($value) -or $value -eq "change-me") {
            $missing += $name
        }
    }
    if ($missing.Count -gt 0) {
        throw "Complete these values in $Path, then run the installer again: $($missing -join ', ')"
    }
}

if (-not (Test-IsAdministrator)) {
    throw "Run scripts\install_server.cmd so Windows can request administrator permission."
}

$sourceDir = Split-Path -Parent $PSScriptRoot
$bundledDockerInstaller = Join-Path $sourceDir $USER_CONFIG.BundledDockerInstaller
$offlineImageArchive = Join-Path $sourceDir $USER_CONFIG.OfflineImageArchive
$resolvedDeployDir = if ($PSBoundParameters.ContainsKey("DeployDir")) { $DeployDir } else { $USER_CONFIG.DeployDir }
$resolvedManagerIp = if ($PSBoundParameters.ContainsKey("ManagerIp")) { $ManagerIp } else { $USER_CONFIG.ManagerIp }
$resolvedRuntimePort = if ($PSBoundParameters.ContainsKey("RuntimePort")) { $RuntimePort } else { [int]$USER_CONFIG.RuntimePort }
$installDocker = [bool]$USER_CONFIG.InstallDockerDesktop -and -not $SkipDockerInstall
$installOpenSsh = [bool]$USER_CONFIG.InstallOpenSshServer -and -not $SkipOpenSsh
$startContainers = [bool]$USER_CONFIG.StartContainers -and -not $SkipStart

if ([string]::IsNullOrWhiteSpace($resolvedManagerIp)) {
    $resolvedManagerIp = Read-Host "Enter computer A LAN IPv4 (used to restrict port $resolvedRuntimePort)"
}
$resolvedManagerIp = $resolvedManagerIp.Trim()
$parsedIp = $null
if (-not [Net.IPAddress]::TryParse($resolvedManagerIp, [ref]$parsedIp) -or
    $parsedIp.AddressFamily -ne [Net.Sockets.AddressFamily]::InterNetwork) {
    throw "ManagerIp must be a valid IPv4 address, for example 192.168.1.20."
}

Write-Step "Preparing deployment directory"
New-Item -ItemType Directory -Path $resolvedDeployDir -Force | Out-Null
$sourceFull = [IO.Path]::GetFullPath($sourceDir).TrimEnd('\')
$deployFull = [IO.Path]::GetFullPath($resolvedDeployDir).TrimEnd('\')
if ($sourceFull -ne $deployFull) {
    & robocopy.exe $sourceFull $deployFull /E /R:2 /W:2 /XD .git .pytest_cache __pycache__ /XF .env | Out-Host
    if ($LASTEXITCODE -ge 8) { throw "Project copy failed with robocopy exit code $LASTEXITCODE." }
}

$targetEnv = Join-Path $deployFull ".env"
if (-not (Test-Path -LiteralPath $targetEnv)) {
    $sourceEnv = Join-Path $sourceFull ".env"
    if (Test-Path -LiteralPath $sourceEnv) {
        Copy-Item -LiteralPath $sourceEnv -Destination $targetEnv
    } else {
        Copy-Item -LiteralPath (Join-Path $deployFull ".env.example") -Destination $targetEnv
    }
}
Set-EnvValue -Path $targetEnv -Name "RUNTIME_BIND_HOST" -Value $USER_CONFIG.RuntimeBindHost
Set-EnvValue -Path $targetEnv -Name "RUNTIME_PORT" -Value ([string]$resolvedRuntimePort)
Initialize-PostgresCredentials -Path $targetEnv
Assert-Environment -Path $targetEnv

if ($USER_CONFIG.ConfigureWindowsStaticIp) {
    Write-Step "Configuring static IPv4"
    foreach ($requiredName in @("NetworkInterfaceAlias", "StaticIpAddress", "StaticIpGateway")) {
        if ([string]::IsNullOrWhiteSpace($USER_CONFIG[$requiredName])) {
            throw "$requiredName is required when ConfigureWindowsStaticIp is enabled."
        }
    }
    Get-NetIPAddress -InterfaceAlias $USER_CONFIG.NetworkInterfaceAlias -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object PrefixOrigin -eq "Dhcp" |
        Remove-NetIPAddress -Confirm:$false
    New-NetIPAddress -InterfaceAlias $USER_CONFIG.NetworkInterfaceAlias `
        -IPAddress $USER_CONFIG.StaticIpAddress `
        -PrefixLength $USER_CONFIG.StaticIpPrefixLength `
        -DefaultGateway $USER_CONFIG.StaticIpGateway | Out-Null
    if ($USER_CONFIG.StaticDnsServers.Count -gt 0) {
        Set-DnsClientServerAddress -InterfaceAlias $USER_CONFIG.NetworkInterfaceAlias `
            -ServerAddresses $USER_CONFIG.StaticDnsServers
    }
}

$dockerCli = Resolve-DockerCli
if (-not $dockerCli -and $installDocker) {
    Write-Step "Installing Docker Desktop"
    if (Test-Path -LiteralPath $bundledDockerInstaller) {
        $installer = Start-Process -FilePath $bundledDockerInstaller `
            -ArgumentList @("install", "--quiet", "--accept-license") -Wait -PassThru
        if ($installer.ExitCode -ne 0) {
            throw "Bundled Docker Desktop installation failed with exit code $($installer.ExitCode)."
        }
    } else {
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if (-not $winget) {
            throw "Neither the bundled Docker installer nor winget is available."
        }
        & $winget.Source install --id Docker.DockerDesktop --exact --accept-package-agreements --accept-source-agreements
        if ($LASTEXITCODE -ne 0) { throw "Docker Desktop installation failed with exit code $LASTEXITCODE." }
    }
    $dockerCli = Resolve-DockerCli
}
if (-not $dockerCli) { throw "Docker CLI was not found." }

$dockerReady = $false
& $dockerCli info *> $null
if ($LASTEXITCODE -eq 0) { $dockerReady = $true }
if (-not $dockerReady) {
    Write-Step "Starting Docker Desktop Linux engine"
    $dockerDesktop = Resolve-DockerDesktop
    if (-not $dockerDesktop) { throw "Docker Desktop executable was not found." }
    Start-Process -FilePath $dockerDesktop -WindowStyle Hidden
    $deadline = (Get-Date).AddSeconds($USER_CONFIG.DockerReadyTimeoutSeconds)
    do {
        Start-Sleep -Seconds 3
        & $dockerCli info *> $null
        $dockerReady = $LASTEXITCODE -eq 0
    } while (-not $dockerReady -and (Get-Date) -lt $deadline)
}
if (-not $dockerReady) {
    throw "Docker did not become ready. Restart Windows if Docker or WSL requested it, then rerun this installer."
}

$offlineImagesLoaded = $false
if (Test-Path -LiteralPath $offlineImageArchive) {
    Write-Step "Loading bundled Runtime and PostgreSQL images"
    & $dockerCli load --input $offlineImageArchive
    if ($LASTEXITCODE -ne 0) { throw "Bundled Docker image import failed with exit code $LASTEXITCODE." }
    $offlineImagesLoaded = $true
}

if ($installOpenSsh) {
    Write-Step "Installing and enabling OpenSSH Server"
    $capability = Get-WindowsCapability -Online | Where-Object Name -like "OpenSSH.Server*"
    if ($capability.State -ne "Installed") {
        Add-WindowsCapability -Online -Name $capability.Name | Out-Null
    }
    Set-Service -Name sshd -StartupType Automatic
    Start-Service -Name sshd
    Get-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -ErrorAction SilentlyContinue |
        Enable-NetFirewallRule
}

if ($USER_CONFIG.ConfigureFirewall) {
    Write-Step "Restricting Runtime firewall access to $resolvedManagerIp"
    $ruleName = "AI-Customer-Service-Runtime-$resolvedRuntimePort"
    Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -Name $ruleName -DisplayName "AI Customer Service Runtime ($resolvedRuntimePort)" `
        -Direction Inbound -Action Allow -Protocol TCP -LocalPort $resolvedRuntimePort `
        -RemoteAddress $resolvedManagerIp -Profile Private | Out-Null
}

if ($startContainers) {
    Write-Step "Building and starting Runtime containers"
    Push-Location $deployFull
    try {
        if ($offlineImagesLoaded) {
            & $dockerCli compose up -d --no-build
        } else {
            & $dockerCli compose up -d --build
        }
        if ($LASTEXITCODE -ne 0) { throw "docker compose up failed with exit code $LASTEXITCODE." }
    } finally {
        Pop-Location
    }

    Write-Step "Waiting for Runtime health check"
    $healthUrl = "http://127.0.0.1:$resolvedRuntimePort/health"
    $healthy = $false
    $deadline = (Get-Date).AddSeconds($USER_CONFIG.HealthReadyTimeoutSeconds)
    do {
        try {
            $health = Invoke-RestMethod -Uri $healthUrl -TimeoutSec 5
            $healthy = $health.status -eq "ok"
        } catch {
            Start-Sleep -Seconds 3
        }
    } while (-not $healthy -and (Get-Date) -lt $deadline)
    if (-not $healthy) { throw "Runtime did not become healthy at $healthUrl." }
}

$lanAddresses = Get-NetIPAddress -AddressFamily IPv4 -AddressState Preferred |
    Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
    Select-Object -ExpandProperty IPAddress

Write-Host "`nInstallation completed." -ForegroundColor Green
Write-Host "Deploy directory: $deployFull"
Write-Host "Allowed manager IP: $resolvedManagerIp"
Write-Host "Installation log: $script:InstallerLog"
foreach ($address in $lanAddresses) {
    Write-Host "Test UI: http://${address}:$resolvedRuntimePort/test"
    Write-Host "Health:  http://${address}:$resolvedRuntimePort/health"
}
Write-Host "Use a router DHCP reservation to keep computer B's LAN address stable."
Stop-Transcript | Out-Null
Read-Host "Press Enter to close"
