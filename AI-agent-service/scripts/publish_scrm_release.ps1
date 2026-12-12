[CmdletBinding()]
param(
    [string]$PackagePath = "",
    [string]$Version = "",
    [string]$ServerUrl = "",
    [string]$AccessType = "",
    [string]$ReleaseNotes = "",
    [switch]$Required,
    [switch]$Overwrite,
    [string]$AdminToken = "",
    [string]$AdminUsername = "",
    [Security.SecureString]$AdminPassword,
    [string]$DeviceId = "",
    [string]$GithubToken = "",
    [string]$GithubOwner = "",
    [string]$GithubRepo = "",
    [switch]$DryRun
)

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    ServerUrl = "http://192.168.24.70:18880"
    AccessType = "github"  # compatibility field; assets are hosted by GitHub Releases
    Channel = "stable"
    GithubOwner = "reterwang"
    GithubRepo = "AI-agent-service"
    GithubApi = "https://api.github.com"
    AdminUsername = "admin"
    PublisherDevicePath = (Join-Path $env:LOCALAPPDATA "AI-SCRM\publisher-device-id.txt")
}
# ========================================================================

$ErrorActionPreference = "Stop"
if (-not $PackagePath) { throw "PackagePath is required (the scrm-update-<version>.zip produced by the build script)." }
if (-not $ServerUrl) { $ServerUrl = $USER_CONFIG.ServerUrl }
if (-not $AccessType) { $AccessType = $USER_CONFIG.AccessType }
if (-not $AdminUsername) { $AdminUsername = $USER_CONFIG.AdminUsername }
$GithubOwner = if ($GithubOwner) { $GithubOwner } else { $USER_CONFIG.GithubOwner }
$GithubRepo = if ($GithubRepo) { $GithubRepo } else { $USER_CONFIG.GithubRepo }
$GithubToken = if ($GithubToken) { $GithubToken } else { [string]$env:GITHUB_TOKEN }
$package = (Resolve-Path -LiteralPath $PackagePath).Path
if (-not $Version) { $Version = [System.IO.Path]::GetFileNameWithoutExtension($package) -replace '^scrm-update-', '' }
$hash = (Get-FileHash -LiteralPath $package -Algorithm SHA256).Hash.ToLowerInvariant()

function Assert-ScrmOnlyPackage {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::OpenRead($package)
    try {
        $names = @($archive.Entries | ForEach-Object { $_.FullName.Replace('\\','/').TrimStart('/') })
        $allowed = @('manifest.json', 'SCRM.exe')
        $unexpected = @($names | Where-Object { $_ -and ($_ -notin $allowed) })
        if ($unexpected.Count -gt 0 -or 'manifest.json' -notin $names -or 'SCRM.exe' -notin $names) {
            throw "Update package must contain only manifest.json and SCRM.exe; found: $($names -join ', ')"
        }
        $manifestEntry = $archive.GetEntry('manifest.json')
        $reader = New-Object System.IO.StreamReader($manifestEntry.Open())
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        $scope = @($manifest.update_scope | ForEach-Object { [string]$_ })
        if ([string]$manifest.product -ne 'AI-SCRM' -or $scope.Count -ne 1 -or $scope[0] -ne 'SCRM.exe') {
            throw "manifest.json must declare product=AI-SCRM and update_scope=[SCRM.exe]."
        }
    }
    finally { $archive.Dispose() }
}

Assert-ScrmOnlyPackage

function Invoke-JsonPost($uri, $body, $token) {
    $headers = @{ Authorization = "Bearer $token" }
    return Invoke-RestMethod -Uri $uri -Method Post -Headers $headers -ContentType "application/json" -Body ($body | ConvertTo-Json -Depth 8)
}

function Get-GithubHeaders {
    if (-not $GithubToken) { throw "GitHub token is required. Pass -GithubToken or set GITHUB_TOKEN." }
    return @{
        Authorization = "Bearer $GithubToken"
        Accept = "application/vnd.github+json"
        "X-GitHub-Api-Version" = "2022-11-28"
        "User-Agent" = "AI-SCRM-release-publisher"
    }
}

function Invoke-GithubJson($method, $uri, $body = $null) {
    $params = @{ Uri = $uri; Method = $method; Headers = (Get-GithubHeaders) }
    if ($null -ne $body) {
        $params.ContentType = "application/json"
        $params.Body = ($body | ConvertTo-Json -Depth 12)
    }
    return Invoke-RestMethod @params
}

function Publish-GithubAsset {
    param([string]$AssetPath, [string]$Tag, [string]$ReleaseName)
    $apiRoot = $USER_CONFIG.GithubApi.TrimEnd('/')
    $repoPath = "$GithubOwner/$GithubRepo"
    $release = $null
    try { $release = Invoke-GithubJson GET "$apiRoot/repos/$repoPath/releases/tags/$Tag" } catch {
        if ($_.Exception.Response.StatusCode.value__ -ne 404) { throw }
    }
    if (-not $release) {
        $release = Invoke-GithubJson POST "$apiRoot/repos/$repoPath/releases" @{
            tag_name = $Tag; name = $ReleaseName; body = $ReleaseNotes; draft = $false; prerelease = $false
        }
    }
    $assetName = [System.IO.Path]::GetFileName($AssetPath)
    $existing = @($release.assets) | Where-Object { $_.name -eq $assetName }
    foreach ($asset in $existing) {
        Invoke-GithubJson DELETE ([string]$asset.url) | Out-Null
    }
    $bytes = [System.IO.File]::ReadAllBytes($AssetPath)
    $uploadUri = "https://uploads.github.com/repos/$repoPath/releases/$($release.id)/assets?name=$([uri]::EscapeDataString($assetName))"
    $headers = Get-GithubHeaders
    $headers.Accept = "application/vnd.github+json"
    $uploaded = Invoke-RestMethod -Uri $uploadUri -Method Post -Headers $headers -ContentType "application/zip" -Body $bytes
    return [string]$uploaded.browser_download_url
}

function Get-PublisherDeviceId {
    param([string]$RequestedDeviceId = "")

    if ($RequestedDeviceId) {
        if ($RequestedDeviceId.Length -lt 16 -or $RequestedDeviceId.Length -gt 128) {
            throw "DeviceId must be between 16 and 128 characters."
        }
        return $RequestedDeviceId
    }

    $path = [System.IO.Path]::GetFullPath([string]$USER_CONFIG.PublisherDevicePath)
    if (Test-Path -LiteralPath $path) {
        $saved = (Get-Content -Raw -LiteralPath $path).Trim()
        if ($saved.Length -lt 16 -or $saved.Length -gt 128) {
            throw "Persisted publisher device ID is invalid: $path"
        }
        return $saved
    }

    $parent = Split-Path -Parent $path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $created = "publisher-" + [guid]::NewGuid().ToString("N")
    Set-Content -LiteralPath $path -Value $created -Encoding ASCII -NoNewline
    return $created
}

function ConvertFrom-SecurePassword {
    param([Parameter(Mandatory = $true)][Security.SecureString]$SecurePassword)

    $pointer = [IntPtr]::Zero
    try {
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecurePassword)
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    }
    finally {
        if ($pointer -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        }
    }
}

if ($DryRun) {
    [ordered]@{ dry_run = $true; package = $package; version = $Version; sha256 = $hash; host = "github"; repository = "$GithubOwner/$GithubRepo"; server = $ServerUrl } | ConvertTo-Json
    exit 0
}

$tag = "v$Version"
$downloadUrl = Publish-GithubAsset -AssetPath $package -Tag $tag -ReleaseName "AI-SCRM $Version"
if (-not $AdminToken) {
        if (-not $AdminPassword) { $AdminPassword = Read-Host "SCRM admin password" -AsSecureString }
        $DeviceId = Get-PublisherDeviceId -RequestedDeviceId $DeviceId
        $plainPassword = ConvertFrom-SecurePassword -SecurePassword $AdminPassword
        try {
            $loginBody = @{
                username = $AdminUsername
                password = $plainPassword
                device_id = $DeviceId
                device_name = $env:COMPUTERNAME
            } | ConvertTo-Json
            $login = Invoke-RestMethod -Uri ($ServerUrl.TrimEnd('/') + "/api/auth/login") -Method Post -ContentType "application/json" -Body $loginBody
            $AdminToken = [string]$login.access_token
        }
        finally {
            $plainPassword = $null
            $loginBody = $null
        }
}
if (-not $AdminToken) { throw "No admin token returned." }

$release = Invoke-JsonPost ($ServerUrl.TrimEnd('/') + "/api/admin/releases") @{
        version = $Version; channel = $USER_CONFIG.Channel; download_url = $downloadUrl; sha256 = $hash; release_notes = $ReleaseNotes; required = [bool]$Required
    } $AdminToken
[ordered]@{ ok = $true; version = $Version; sha256 = $hash; download_url = $downloadUrl; host = "github"; release = $release } | ConvertTo-Json -Depth 8
