# Exposes your LOCAL web app to the internet over HTTPS so TradingView can
# deliver alerts to it.
#
#   .\run_tunnel.ps1                 # tunnels http://127.0.0.1:8000
#   .\run_tunnel.ps1 -Port 8100      # different local port
#
# Uses a Cloudflare "quick tunnel": no Cloudflare account and no domain needed.
#
# IMPORTANT: a quick tunnel gets a NEW random URL every time it starts. When you
# restart it you must paste the new URL into your TradingView alerts again. For a
# stable address you need either a named tunnel with your own domain, or the VPS.
#
# Run this in a SECOND terminal, alongside .\run_webapp.ps1 in the first.

param(
    [int]$Port = 8000,
    [int]$WaitSeconds = 45
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$cloudflared = Join-Path $root 'tools\cloudflared.exe'
if (-not (Test-Path $cloudflared)) {
    Write-Host "cloudflared not found, downloading..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path (Join-Path $root 'tools') | Out-Null
    $ProgressPreference = 'SilentlyContinue'
    Invoke-WebRequest -TimeoutSec 180 `
        -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' `
        -OutFile $cloudflared
}

# Warn early if nothing is listening - the tunnel would come up pointing at a dead port.
$listening = $false
try {
    $client = New-Object System.Net.Sockets.TcpClient
    $client.Connect('127.0.0.1', $Port)
    $listening = $client.Connected
    $client.Close()
} catch { }

if (-not $listening) {
    Write-Host ""
    Write-Host "  WARNING: nothing is listening on 127.0.0.1:$Port" -ForegroundColor Yellow
    Write-Host "  Start the app first in another terminal:  .\run_webapp.ps1" -ForegroundColor Yellow
    Write-Host "  Continuing anyway - the tunnel will work once the app starts." -ForegroundColor DarkGray
    Write-Host ""
}

$log = Join-Path $root 'tunnel.log'
if (Test-Path $log) { Remove-Item $log -Force }

Write-Host "Starting Cloudflare tunnel to http://127.0.0.1:$Port ..." -ForegroundColor Cyan

$proc = Start-Process -FilePath $cloudflared `
    -ArgumentList 'tunnel', '--no-autoupdate', '--url', "http://127.0.0.1:$Port" `
    -WorkingDirectory $root `
    -RedirectStandardOutput $log `
    -RedirectStandardError "$log.err" `
    -NoNewWindow -PassThru

# cloudflared prints the assigned hostname to stderr shortly after startup.
$publicUrl = $null
$waited = 0
while ($waited -lt $WaitSeconds -and -not $publicUrl) {
    Start-Sleep -Seconds 1
    $waited++
    foreach ($f in @("$log.err", $log)) {
        if (Test-Path $f) {
            $text = Get-Content $f -Raw -ErrorAction SilentlyContinue
            if ($text -match 'https://[a-z0-9-]+\.trycloudflare\.com') {
                $publicUrl = $Matches[0]
                break
            }
        }
    }
    if ($proc.HasExited -and -not $publicUrl) {
        Write-Error "cloudflared exited early (code $($proc.ExitCode))."
        if (Test-Path "$log.err") { Get-Content "$log.err" -Tail 30 }
        exit 1
    }
}

if (-not $publicUrl) {
    Write-Error "Tunnel did not report a URL within $WaitSeconds seconds."
    if (Test-Path "$log.err") { Get-Content "$log.err" -Tail 30 }
    try { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } catch { }
    exit 1
}

Write-Host ""
Write-Host "  ============================================================" -ForegroundColor Green
Write-Host "   PUBLIC URL:  $publicUrl" -ForegroundColor Green
Write-Host "  ============================================================" -ForegroundColor Green
Write-Host ""
Write-Host "  Next steps:" -ForegroundColor Gray
Write-Host "    1. Set WEBAPP_BASE_URL=$publicUrl in .env and restart the app," -ForegroundColor Gray
Write-Host "       so the dashboard renders the correct public webhook URL." -ForegroundColor Gray
Write-Host "    2. Copy your webhook URL from the dashboard into the" -ForegroundColor Gray
Write-Host "       TradingView alert's 'Webhook URL' field." -ForegroundColor Gray
Write-Host ""
Write-Host "  This URL changes every time you restart the tunnel." -ForegroundColor Yellow
Write-Host "  Anyone with the URL can reach your app - your webhook token is" -ForegroundColor Yellow
Write-Host "  what actually protects trading. Do not share it." -ForegroundColor Yellow
Write-Host ""
Write-Host "  Press Ctrl+C to stop the tunnel." -ForegroundColor Gray
Write-Host ""

try {
    Wait-Process -Id $proc.Id
} finally {
    try { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } catch { }
    Write-Host "Tunnel stopped." -ForegroundColor Gray
}
