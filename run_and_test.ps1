# Run-and-test helper for webhook_receiver
# 1) Creates venv, installs requirements
# 2) Starts uvicorn in background and waits for port 8000
# 3) Sends a test webhook
# 4) Prints response and tails the server log

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# Create venv if missing or not a usable Windows venv
$venvPython = Join-Path $root 'venv\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    if (Test-Path (Join-Path $root 'venv')) {
        Write-Host "Existing 'venv' is not a Windows virtualenv - recreating it."
        Remove-Item (Join-Path $root 'venv') -Recurse -Force
    }
    py -3 -m venv venv
}

# Install dependencies using the venv interpreter directly (no activation needed)
& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { Write-Error "pip install failed"; exit 1 }

# Start server and redirect logs
$log = Join-Path $root 'webhook_server.log'
if (Test-Path $log) { Remove-Item $log -Force }

# Start uvicorn in a new process
$proc = Start-Process -FilePath $venvPython `
    -ArgumentList '-m', 'uvicorn', 'webhook_receiver:app', '--host', '127.0.0.1', '--port', '8000' `
    -WorkingDirectory $root `
    -RedirectStandardOutput $log `
    -RedirectStandardError "$log.err" `
    -NoNewWindow -PassThru

Write-Host "Started server (pid=$($proc.Id)), waiting for port 8000..."

# Wait for port to be open
$maxWait = 30
$waited = 0
$up = $false
while ($waited -lt $maxWait) {
    Start-Sleep -Seconds 1
    $waited += 1
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $client.Connect('127.0.0.1', 8000)
        $up = $client.Connected
        $client.Close()
    } catch { }
    if ($up) { break }
    if ($proc.HasExited) {
        Write-Error "Server process exited early (exit code $($proc.ExitCode))."
        break
    }
}

if (-not $up) {
    Write-Error "Server did not start within $maxWait seconds. Check webhook_server.log for details."
    if (Test-Path $log) { Get-Content $log -Tail 50 }
    if (Test-Path "$log.err") { Get-Content "$log.err" -Tail 50 }
    exit 1
}

Write-Host "Server listening, sending test webhook..."

# Run test request
try {
    # BTCUSD resolves directly to product id 84; BTCUSD.P only works via a
    # fallback lookup and BTCUSDT does not exist on testnet at all.
    $body = '{"signal":"BUY","symbol":"BTCUSD","order_type":"MARKET"}'
    $resp = Invoke-RestMethod -Uri http://127.0.0.1:8000/webhook -Method POST -ContentType 'application/json' -Body $body -ErrorAction Stop
    Write-Host "Response:`n" ($resp | ConvertTo-Json -Depth 5)
} catch {
    Write-Error "Request failed: $_"
    Write-Host "Server log tail:`n"
    if (Test-Path $log) { Get-Content $log -Tail 200 }
    if (Test-Path "$log.err") { Get-Content "$log.err" -Tail 200 }
} finally {
    # Stop the server process
    try {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    } catch {}
}

Write-Host "Done. Check webhook_server.log for full server output."
