# restart.ps1 - restart this deployment using main.py's OWN restart path.
#
# History of what did NOT work (all of it cost you a manual start):
#   * `daemon.ps1 -Status` is not a liveness probe - it reads the registration file,
#     so after a stop it still said "ready" and every wait loop built on it hung.
#   * `daemon.ps1 -Detach` only starts a watchdog loop: it sleeps 10s, then probes
#     with `python main.py --status` (which itself imports ~8.8s of the app), then
#     launches. That is ~24s of dead time before the service is even started.
#   * Starting a second `python main.py` by hand while the old supervisor was still
#     around fought over the named pipe (`PermissionError: [WinError 5]`), and
#     redirecting its output into `logs\service.out.log` blocked forever because the
#     watchdog already held that handle.
#
# What actually works: `python main.py --restart`. That is the supervisor's own
# restart - it drains the old worker generation and blocks until the new one reports
# ready. The supervisor itself never exits, so there is no pipe race at all.
# When no owner is running it falls through to a normal foreground start, which is
# why the "not running" branch below launches it detached instead.
#
# NOTE: keep this file ASCII-only. Windows PowerShell 5.1 reads a BOM-less file as
# ANSI, and non-ASCII bytes break parsing.
param(
    [int]$Port = 8790,
    [int]$TimeoutSec = 300,
    # Drain wait for the old worker (seconds). The supervisor default is 90s and the
    # drain waits for BACKGROUND JOBS too - one scheduler pass over 48 xingchi
    # accounts takes tens of seconds, so every restart used to idle ~60s. 15s lets
    # the generation swap happen promptly; in-flight requests still drain, and
    # background jobs simply reschedule after the restart.
    [int]$DrainWaitSec = 15
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$probeUrl = "http://127.0.0.1:$Port/admin"
$outLog = Join-Path $root 'logs\restart-run.out.log'
$errLog = Join-Path $root 'logs\restart-run.err.log'

function Resolve-Python {
    foreach ($candidate in @(
            (Join-Path $root '.venv\Scripts\python.exe'),
            (Join-Path $root 'venv\Scripts\python.exe'))) {
        if (Test-Path $candidate) { return $candidate }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return 'python'
}

function Test-WebUp {
    try {
        $resp = Invoke-WebRequest -Uri $probeUrl -UseBasicParsing -TimeoutSec 5
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

function Wait-Up {
    param([int]$Seconds)
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $Seconds) {
        if (Test-WebUp) { return $sw.Elapsed.TotalSeconds }
        Start-Sleep -Milliseconds 700
    }
    return -1
}

$python = Resolve-Python
$running = Test-WebUp
Write-Host "[restart] port=$Port running=$running python=$python"

if ($running) {
    # ---- A) supervisor alive: use its own restart (drain old gen, wait for new) ----
    Write-Host "[restart] python main.py --restart --port $Port --wait-timeout $DrainWaitSec"
    $proc = Start-Process -FilePath $python `
        -ArgumentList @('main.py', '--restart', '--port', "$Port", '--wait-timeout', "$DrainWaitSec") `
        -WorkingDirectory $root -NoNewWindow -PassThru `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog
    $exited = $proc.WaitForExit($TimeoutSec * 1000)
    if (-not $exited) {
        try { $proc.Kill() } catch { }
        throw "[restart] main.py --restart did not return in ${TimeoutSec}s (see $outLog)"
    }
    Write-Host "[restart] main.py --restart exited with code $($proc.ExitCode)"
    $waited = Wait-Up -Seconds 60
    if ($waited -ge 0) {
        Write-Host ("[restart] UP ({0:N1}s after command returned)" -f $waited)
        exit 0
    }
    throw "[restart] --restart returned but $probeUrl is not answering. See $outLog"
}

# ---- B) nothing running: launch detached, then probe ----
Write-Host "[restart] no owner running - launching detached"
$proc = Start-Process -FilePath $python `
    -ArgumentList @('main.py', '--port', "$Port") `
    -WorkingDirectory $root -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $outLog -RedirectStandardError $errLog
Write-Host "[restart] supervisor pid=$($proc.Id)"
$waited = Wait-Up -Seconds $TimeoutSec
if ($waited -ge 0) {
    Write-Host ("[restart] UP after {0:N1}s -> {1}" -f $waited, $probeUrl)
    exit 0
}
throw "[restart] not up after ${TimeoutSec}s. Check $outLog and logs\admin.log"
