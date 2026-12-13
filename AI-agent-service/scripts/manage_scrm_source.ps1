[CmdletBinding()]
param(
    [ValidateSet("start", "restart", "stop", "open")]
    [string]$Action = "start",
    [switch]$NoPause
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    DefaultListenPort = 8080
    DashboardPath = "/dashboard"
    PythonCommand = "python"
    AppScript = "wecom_customer_service_demo.py"
    ReadyTimeoutSeconds = 10
}
# ========================================================================

$ErrorActionPreference = "Stop"
$appDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$configPath = Join-Path $appDir "customer_service_config.json"

function Get-ListenPort {
    $port = [int]$USER_CONFIG.DefaultListenPort
    if (Test-Path -LiteralPath $configPath) {
        try {
            $config = Get-Content -Raw -Encoding UTF8 -LiteralPath $configPath | ConvertFrom-Json
            $candidate = 0
            if ($null -ne $config.listen_port) {
                $candidate = [int]$config.listen_port
            }
            if ($candidate -ge 1 -and $candidate -le 65535) {
                $port = $candidate
            }
        } catch {
            Write-Host "Warning: could not read listen_port from customer_service_config.json; using $port."
        }
    }
    return $port
}

function Get-ScrmProcesses {
    try {
        return @(Get-CimInstance Win32_Process -Filter "name = 'python.exe'" |
            Where-Object { $_.CommandLine -like "*$($USER_CONFIG.AppScript)*" })
    } catch {
        return @()
    }
}

function Stop-ScrmProcesses {
    $processes = Get-ScrmProcesses
    foreach ($process in $processes) {
        Stop-Process -Id ([int]$process.ProcessId) -Force
    }
    if ($processes.Count -gt 0) {
        Start-Sleep -Seconds 1
    }
}

function Open-Dashboard {
    $port = Get-ListenPort
    $url = "http://127.0.0.1:$port$($USER_CONFIG.DashboardPath)"
    Start-Process $url | Out-Null
    Write-Host "Dashboard: $url"
}

function Wait-ForService {
    $port = Get-ListenPort
    $url = "http://127.0.0.1:$port/api/auth/status"
    $deadline = (Get-Date).AddSeconds([int]$USER_CONFIG.ReadyTimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 1
            if ($response.StatusCode -ge 200 -and $response.StatusCode -lt 500) {
                return $true
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    return $false
}

function Show-Failure([string]$Message) {
    Write-Host "SCRM start failed: $Message" -ForegroundColor Red
    Write-Host "Directory: $appDir"
    Write-Host "Config: $configPath"
    if (-not $NoPause) {
        Read-Host "Press Enter to close"
    }
}

try {
    if ($Action -eq "stop" -or $Action -eq "restart") {
        Stop-ScrmProcesses
        if ($Action -eq "stop") {
            exit 0
        }
    }

    if ($Action -eq "open") {
        Open-Dashboard
        exit 0
    }

    if ($Action -eq "start" -and (Get-ScrmProcesses).Count -gt 0) {
        Open-Dashboard
        exit 0
    }

    $python = Get-Command $USER_CONFIG.PythonCommand -ErrorAction Stop
    $aiToken = [Environment]::GetEnvironmentVariable("AI_TOKEN", "User")
    if (-not $aiToken) {
        $aiToken = [Environment]::GetEnvironmentVariable("AI_TOKEN", "Machine")
    }
    if ($aiToken) {
        $env:AI_TOKEN = $aiToken
    }
    Start-Process -FilePath $python.Source `
        -ArgumentList @($USER_CONFIG.AppScript) `
        -WorkingDirectory $appDir `
        -WindowStyle Hidden | Out-Null

    if (-not (Wait-ForService)) {
        throw "SCRM did not become ready on port $(Get-ListenPort) within $($USER_CONFIG.ReadyTimeoutSeconds) seconds."
    }
    Open-Dashboard
} catch {
    Show-Failure $_.Exception.Message
    exit 1
}
