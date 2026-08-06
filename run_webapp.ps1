# Local launcher for the SaaS web app (Windows / PowerShell).
#
#   .\run_webapp.ps1
#
# Does everything needed to run locally:
#   1) creates the venv if missing
#   2) installs bot + webapp dependencies
#   3) generates and PERSISTS the two crypto keys into .env (only if absent)
#   4) creates the SQLite database tables
#   5) starts the web app on http://127.0.0.1:8000
#
# The keys must persist across restarts: CREDENTIAL_ENCRYPTION_KEY is what your
# stored Delta API secrets are encrypted with. If it changes, every saved
# credential becomes permanently undecryptable.

param(
    [int]$Port = 8000,
    [switch]$NoReload,
    [switch]$SkipInstall
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$py = Join-Path $root 'venv\Scripts\python.exe'

# --- 1. venv ---------------------------------------------------------------
if (-not (Test-Path $py)) {
    Write-Host "Creating virtual environment..." -ForegroundColor Cyan
    py -3 -m venv venv
    if (-not (Test-Path $py)) { Write-Error "venv creation failed"; exit 1 }
}

# --- 2. dependencies -------------------------------------------------------
if (-not $SkipInstall) {
    Write-Host "Installing dependencies..." -ForegroundColor Cyan
    & $py -m pip install --quiet --upgrade pip
    & $py -m pip install --quiet -r requirements.txt
    if ($LASTEXITCODE -ne 0) { Write-Error "pip install (bot) failed"; exit 1 }

    $webappReq = Join-Path $root 'webapp\requirements-webapp.txt'
    if (Test-Path $webappReq) {
        & $py -m pip install --quiet -r $webappReq
        if ($LASTEXITCODE -ne 0) { Write-Error "pip install (webapp) failed"; exit 1 }
    } else {
        Write-Error "webapp\requirements-webapp.txt not found - is the webapp built yet?"
        exit 1
    }
}

# --- 2b. preflight: is the app actually built yet? -------------------------
$required = @(
    'webapp\settings.py',
    'webapp\db.py',
    'webapp\models.py',
    'webapp\security.py',
    'webapp\crypto.py',
    'webapp\deps.py',
    'webapp\main.py'
)
$missing = $required | Where-Object { -not (Test-Path (Join-Path $root $_)) }
if ($missing.Count -gt 0) {
    Write-Host ""
    Write-Host "  The web app is not fully built yet." -ForegroundColor Yellow
    Write-Host "  Still missing:" -ForegroundColor Yellow
    $missing | ForEach-Object { Write-Host "    - $_" -ForegroundColor Yellow }
    Write-Host ""
    Write-Host "  Wait for the build to finish, then run this again." -ForegroundColor Gray
    Write-Host "  (Starting now would only fail with: Could not import module 'webapp.main')" -ForegroundColor DarkGray
    Write-Host ""
    exit 1
}

# --- 3. persistent secrets in .env ----------------------------------------
$envFile = Join-Path $root '.env'
if (-not (Test-Path $envFile)) {
    if (Test-Path (Join-Path $root '.env.example')) {
        Copy-Item (Join-Path $root '.env.example') $envFile
        Write-Host "Created .env from .env.example" -ForegroundColor Yellow
    } else {
        New-Item -ItemType File -Path $envFile | Out-Null
    }
}

function Add-EnvVarIfMissing {
    param([string]$Name, [string]$Value, [string]$Comment)

    $content = Get-Content $envFile -Raw -ErrorAction SilentlyContinue
    if ($null -eq $content) { $content = "" }

    # Match a real assignment, not a commented-out one.
    if ($content -match "(?m)^\s*$([regex]::Escape($Name))\s*=\s*\S") {
        Write-Host "  $Name already set - keeping existing value" -ForegroundColor DarkGray
        return
    }

    if ($content.Length -gt 0 -and -not $content.EndsWith("`n")) {
        Add-Content -Path $envFile -Value "" -Encoding utf8
    }
    if ($Comment) { Add-Content -Path $envFile -Value $Comment -Encoding utf8 }
    Add-Content -Path $envFile -Value "$Name=$Value" -Encoding utf8
    Write-Host "  $Name generated and saved to .env" -ForegroundColor Green
}

Write-Host "Checking local secrets..." -ForegroundColor Cyan

$sessionKey = & $py -c "import secrets; print(secrets.token_urlsafe(48))"
Add-EnvVarIfMissing -Name 'WEBAPP_SECRET_KEY' -Value $sessionKey `
    -Comment '# Signs session cookies. Changing it logs everyone out.'

$fernetKey = & $py -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
Add-EnvVarIfMissing -Name 'CREDENTIAL_ENCRYPTION_KEY' -Value $fernetKey `
    -Comment '# Encrypts stored Delta API secrets. NEVER change this or lose it - stored credentials become unreadable.'

Add-EnvVarIfMissing -Name 'WEBAPP_BASE_URL' -Value "http://127.0.0.1:$Port" `
    -Comment '# Public base URL, used to render each user webhook URL.'

Add-EnvVarIfMissing -Name 'DATABASE_URL' -Value 'sqlite:///./algo_saas.db' `
    -Comment '# Local SQLite. Swap for a postgresql:// URL in production.'

# --- 4. database -----------------------------------------------------------
Write-Host "Creating database tables..." -ForegroundColor Cyan
& $py -c "from webapp.db import Base, engine; import webapp.models; Base.metadata.create_all(engine); print('tables ready')"
if ($LASTEXITCODE -ne 0) { Write-Error "database setup failed"; exit 1 }

# --- 5. run ----------------------------------------------------------------
$url = "http://127.0.0.1:$Port"
Write-Host ""
Write-Host "  Web app starting at $url" -ForegroundColor Green
Write-Host "  Register an account, then add your Delta API key under 'API Keys'." -ForegroundColor Gray
Write-Host "  Press Ctrl+C to stop." -ForegroundColor Gray
Write-Host ""

$uvicornArgs = @('-m', 'uvicorn', 'webapp.main:app', '--host', '127.0.0.1', '--port', "$Port")
if (-not $NoReload) { $uvicornArgs += '--reload' }

& $py @uvicornArgs
