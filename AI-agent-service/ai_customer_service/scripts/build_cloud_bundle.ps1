[CmdletBinding()]
param(
    [string]$OutputDir,
    [string]$RuntimeImage,
    [string]$BindAddress,
    [int]$RuntimePort,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

# ============================== USER_CONFIG ==============================
$USER_CONFIG = @{
    OutputDir = "C:\Users\admin\Desktop\AI项目\AI客服与本地SCRM\work\ai_customer_runtime_cloud"
    RuntimeImage = "ai-customer-service-runtime:1.3.1"
    GraphVersion = "1.3.1"
    PostgresImage = "postgres:16-alpine"
    BindAddress = "192.168.24.70"
    RuntimePort = 18100
    RuntimeCpus = "0.50"
    RuntimeMemory = "512m"
    PostgresCpus = "0.25"
    PostgresMemory = "256m"
}
# ========================================================================

function Get-EnvMap([string]$Path) {
    $map = [ordered]@{}
    foreach ($line in Get-Content -LiteralPath $Path -Encoding UTF8) {
        if ($line -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
            $map[$matches[1]] = $matches[2]
        }
    }
    return $map
}

function New-RandomPassword {
    $bytes = New-Object byte[] 24
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return ([Convert]::ToBase64String($bytes) -replace '[^A-Za-z0-9]', '')
}

$sourceDir = Split-Path -Parent $PSScriptRoot
$resolvedOutputDir = if ($PSBoundParameters.ContainsKey('OutputDir')) { $OutputDir } else { $USER_CONFIG.OutputDir }
$resolvedRuntimeImage = if ($PSBoundParameters.ContainsKey('RuntimeImage')) { $RuntimeImage } else { $USER_CONFIG.RuntimeImage }
$resolvedBindAddress = if ($PSBoundParameters.ContainsKey('BindAddress')) { $BindAddress } else { $USER_CONFIG.BindAddress }
$resolvedRuntimePort = if ($PSBoundParameters.ContainsKey('RuntimePort')) { $RuntimePort } else { [int]$USER_CONFIG.RuntimePort }
$sourceEnv = Join-Path $sourceDir '.env'

if (-not (Test-Path -LiteralPath $sourceEnv)) { throw "Missing source .env: $sourceEnv" }
$envMap = Get-EnvMap -Path $sourceEnv
foreach ($required in @('MODEL_TOKEN', 'RAG_TOKEN')) {
    if ([string]::IsNullOrWhiteSpace($envMap[$required])) { throw "Missing required setting: $required" }
}

if (Test-Path -LiteralPath $resolvedOutputDir) {
    if (-not $Force) { throw "Output directory already exists; use -Force: $resolvedOutputDir" }
    Remove-Item -LiteralPath $resolvedOutputDir -Recurse -Force
}
New-Item -ItemType Directory -Path $resolvedOutputDir -Force | Out-Null

$dbPassword = New-RandomPassword
$envMap['POSTGRES_DB'] = 'ai_customer_service'
$envMap['POSTGRES_USER'] = 'ai_runtime'
$envMap['POSTGRES_PASSWORD'] = $dbPassword
$envMap['DATABASE_URL'] = "postgresql://ai_runtime:${dbPassword}@postgres:5432/ai_customer_service"
$envMap['RUNTIME_IMAGE'] = $resolvedRuntimeImage
$envMap['GRAPH_VERSION'] = [string]$USER_CONFIG.GraphVersion
$envMap['RUNTIME_BIND_HOST'] = $resolvedBindAddress
$envMap['RUNTIME_PORT'] = [string]$resolvedRuntimePort
$envMap['KNOWLEDGE_OUTPUT_DIR_HOST'] = './data/approved_knowledge'
$envMap['FORCE_MANUAL_REVIEW'] = 'true'

$envLines = foreach ($entry in $envMap.GetEnumerator()) { "$($entry.Key)=$($entry.Value)" }
Set-Content -LiteralPath (Join-Path $resolvedOutputDir '.env') -Value $envLines -Encoding UTF8

$compose = @"
services:
  postgres:
    image: $($USER_CONFIG.PostgresImage)
    restart: unless-stopped
    cpus: "$($USER_CONFIG.PostgresCpus)"
    mem_limit: $($USER_CONFIG.PostgresMemory)
    environment:
      POSTGRES_DB: `${POSTGRES_DB}
      POSTGRES_USER: `${POSTGRES_USER}
      POSTGRES_PASSWORD: `${POSTGRES_PASSWORD}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U `${POSTGRES_USER} -d `${POSTGRES_DB}"]
      interval: 10s
      timeout: 5s
      retries: 10
    volumes:
      - postgres_data:/var/lib/postgresql/data
    logging:
      options:
        max-size: "20m"
        max-file: "3"

  ai-runtime:
    image: `${RUNTIME_IMAGE}
    restart: unless-stopped
    cpus: "$($USER_CONFIG.RuntimeCpus)"
    mem_limit: $($USER_CONFIG.RuntimeMemory)
    env_file:
      - .env
    depends_on:
      postgres:
        condition: service_healthy
    ports:
      - "`${RUNTIME_BIND_HOST}:`${RUNTIME_PORT}:8000"
    volumes:
      - `${KNOWLEDGE_OUTPUT_DIR_HOST}:/service/approved_knowledge
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 5
      start_period: 20s
    security_opt:
      - no-new-privileges:true
    logging:
      options:
        max-size: "20m"
        max-file: "3"

volumes:
  postgres_data:
"@
Set-Content -LiteralPath (Join-Path $resolvedOutputDir 'docker-compose.yml') -Value $compose -Encoding UTF8

$baseImage = 'ai_customer_service-ai-runtime:latest'
$localRequirementsHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $sourceDir 'requirements.txt')).Hash.ToLower()
$imageRequirementsHash = (& docker.exe run --rm --entrypoint python $baseImage -c "import hashlib;print(hashlib.sha256(open('/service/requirements.txt','rb').read()).hexdigest())").Trim()
if ($LASTEXITCODE -ne 0 -or $localRequirementsHash -ne $imageRequirementsHash) {
    throw 'Validated local base image is missing or its Python dependencies do not match requirements.txt.'
}

& docker.exe build --pull=false --file (Join-Path $sourceDir 'Dockerfile.cloud') `
    --tag $resolvedRuntimeImage $sourceDir
if ($LASTEXITCODE -ne 0) { throw "Runtime image build failed with exit code $LASTEXITCODE" }

$archivePath = Join-Path $resolvedOutputDir 'images.tar'
& docker.exe save --output $archivePath $resolvedRuntimeImage $USER_CONFIG.PostgresImage
if ($LASTEXITCODE -ne 0) { throw "Docker image export failed with exit code $LASTEXITCODE" }

$wslArchive = '/mnt/' + $archivePath.Substring(0,1).ToLower() + ($archivePath.Substring(2) -replace '\\','/')
& wsl.exe -d Ubuntu -- gzip -f -6 $wslArchive
if ($LASTEXITCODE -ne 0) { throw "Image compression failed with exit code $LASTEXITCODE" }

$compressedArchive = "$archivePath.gz"
Get-FileHash -Algorithm SHA256 -LiteralPath $compressedArchive |
    ForEach-Object Hash |
    Set-Content -LiteralPath (Join-Path $resolvedOutputDir 'images.tar.gz.sha256') -Encoding ASCII

Get-ChildItem -LiteralPath $resolvedOutputDir -File | Select-Object Name, Length
