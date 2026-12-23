# 独立定时任务进程的启停脚本。
#
# 为什么单独一个进程：定时任务（每日签到、成长任务、保活）在对话进程里跑，
# 会和 HTTP/SSE 抢同一个数据库连接池（pool_size=20/max_overflow=40），
# 一轮签到就能把连接占满，对话请求卡在"等连接"上，前端看到 SSE 首字节不动。
# 拆出去之后对话进程只管转发，定时任务崩了也不影响它。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\scheduler_service.ps1 -Start
#   powershell -ExecutionPolicy Bypass -File scripts\scheduler_service.ps1 -Stop
#   powershell -ExecutionPolicy Bypass -File scripts\scheduler_service.ps1 -Status
#   powershell -ExecutionPolicy Bypass -File scripts\scheduler_service.ps1 -Once
param(
    [switch]$Start,
    [switch]$Stop,
    [switch]$Status,
    [switch]$Once,
    [double]$RoundSleep = 0
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$pidFile = Join-Path $root '.scheduler.pid'
$logDir = Join-Path $root 'logs'
$logFile = Join-Path $logDir 'scheduler-service.log'
$outFile = Join-Path $logDir 'scheduler-service.out.log'

function Get-Python {
    $candidates = @('python', 'py')
    foreach ($candidate in $candidates) {
        $found = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($found) { return $found.Source }
    }
    throw 'Python not found in PATH'
}

function Get-RunningPid {
    if (-not (Test-Path $pidFile)) { return 0 }
    $raw = (Get-Content $pidFile -Raw -ErrorAction SilentlyContinue)
    if (-not $raw) { return 0 }
    try { $value = [int]$raw.Trim() } catch { return 0 }
    if ($value -le 0) { return 0 }
    $proc = Get-Process -Id $value -ErrorAction SilentlyContinue
    if (-not $proc) { return 0 }
    # 确认这个 pid 确实是调度进程，而不是被复用的别的进程
    $cmd = ''
    try {
        $cmd = (Get-CimInstance Win32_Process -Filter "ProcessId=$value" -ErrorAction SilentlyContinue).CommandLine
    } catch { $cmd = '' }
    if ($cmd -and $cmd -notmatch 'scheduler_service') { return 0 }
    return $value
}

function Show-Status {
    $running = Get-RunningPid
    if ($running -gt 0) {
        Write-Host "[scheduler] 独立调度进程在运行：pid $running"
        Write-Host "[scheduler]   日志：$logFile"
        Write-Host "[scheduler]   停止：powershell -ExecutionPolicy Bypass -File scripts\scheduler_service.ps1 -Stop"
        return 0
    }
    Write-Host '[scheduler] 独立调度进程未运行'
    Write-Host '[scheduler]   启动：powershell -ExecutionPolicy Bypass -File scripts\scheduler_service.ps1 -Start'
    Write-Host '[scheduler]   注意：未运行时主进程会自己跑定时任务（WB_SCHEDULER_INPROC=auto）'
    return 1
}

function Start-Service2 {
    $running = Get-RunningPid
    if ($running -gt 0) {
        Write-Host "[scheduler] 已经在运行：pid $running（不重复启动）"
        return 0
    }
    if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
    $python = Get-Python
    $argList = @('-m', 'admin.scheduler_service', '--log-file', 'logs\scheduler-service.log')
    if ($RoundSleep -gt 0) { $argList += @('--round-sleep', "$RoundSleep") }
    $proc = Start-Process -FilePath $python -ArgumentList $argList `
        -WorkingDirectory $root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $outFile -RedirectStandardError "$outFile.err"
    Set-Content -Path $pidFile -Value $proc.Id -Encoding ascii
    Start-Sleep -Seconds 2
    $alive = Get-Process -Id $proc.Id -ErrorAction SilentlyContinue
    if (-not $alive) {
        Write-Host "[scheduler] 启动失败，检查日志：$outFile"
        if (Test-Path "$outFile.err") { Get-Content "$outFile.err" -Tail 20 }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        return 1
    }
    Write-Host "[scheduler] 已启动：pid $($proc.Id)"
    Write-Host "[scheduler]   日志：$logFile"
    Write-Host '[scheduler]   主进程会读到心跳并自动让位，不再跑进程内调度'
    return 0
}

function Stop-Service2 {
    $running = Get-RunningPid
    if ($running -le 0) {
        Write-Host '[scheduler] 没有在运行'
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
        return 0
    }
    Write-Host "[scheduler] 正在停止 pid $running（等当前轮次跑完）…"
    # 先礼后兵：先请它自己退出，5 秒还没走再结束进程树
    try {
        $proc = Get-Process -Id $running -ErrorAction Stop
        $proc.CloseMainWindow() | Out-Null
    } catch { }
    for ($i = 0; $i -lt 20; $i++) {
        if (-not (Get-Process -Id $running -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 500
    }
    if (Get-Process -Id $running -ErrorAction SilentlyContinue) {
        Write-Host "[scheduler] 5 秒内没退出，结束进程树 pid $running"
        & taskkill /PID $running /T /F 2>$null | Out-Null
        Start-Sleep -Milliseconds 500
    }
    Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    Write-Host '[scheduler] 已停止（主进程下次启动会自己接管定时任务）'
    return 0
}

function Invoke-Once {
    $python = Get-Python
    Push-Location $root
    try {
        & $python -m admin.scheduler_service --once --log-level info
        return $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

if ($Stop) { exit (Stop-Service2) }
if ($Status) { exit (Show-Status) }
if ($Once) { exit (Invoke-Once) }
exit (Start-Service2)
