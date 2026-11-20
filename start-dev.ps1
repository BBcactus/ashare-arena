# 一键启动 A股竞技场 开发环境（后端 8700 + 前端 5173）
# 用法：项目根目录下执行  .\start-dev.ps1
# 中间件（PG16 / Redis7）默认已在 WSL 里跑，本脚本只检查端口可达性，不启动 docker。

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Test-Port {
    param([int]$port)
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $c.BeginConnect("127.0.0.1", $port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(800)
        if ($ok) { $c.EndConnect($iar) }
        return $ok
    } catch {
        return $false
    } finally {
        $c.Close()
    }
}

Write-Host "== A股竞技场 开发环境 ==" -ForegroundColor Cyan

# 1. 中间件检查
Write-Host "[1/3] 检查中间件 (WSL: PG 5432 / Redis 6379)..." -ForegroundColor Cyan
if (-not (Test-Port 5432)) {
    Write-Warning "PostgreSQL 5432 不可达 —— 请先在 WSL 里启动 PostgreSQL"
    exit 1
}
if (-not (Test-Port 6379)) {
    Write-Warning "Redis 6379 不可达 —— 请先在 WSL 里启动 Redis"
    exit 1
}
Write-Host "      中间件 OK" -ForegroundColor Green

# 2. 后端

function Stop-StaleListener {
    param([int]$port)
    # 旧实例占着端口会很坑：新进程起不来、请求打到旧代码。启动前先按端口清理。
    $pids = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($p in $pids) {
        try {
            Stop-Process -Id $p -Force -ErrorAction Stop
            Write-Host "[clean] 已停止占用 $port 的旧进程 PID $p" -ForegroundColor Yellow
        } catch {
            Write-Host "[clean] 占用 $port 的 PID $p 停不掉（可能是 WSL/其它会话）：在 WSL 里执行 wsl -e pkill -f uvicorn" -ForegroundColor Red
        }
    }
    if ($pids) { Start-Sleep -Seconds 2 }
}
Stop-StaleListener -port 8700

Write-Host "[2/3] 启动后端 http://localhost:8700 ..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList @(
    "-NoExit", "-Command",
    "cd '$root\backend'; .\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8700"
)

# 3. 前端
Write-Host "[3/3] 启动前端 http://localhost:5173 ..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList @(
    "-NoExit", "-Command",
    "cd '$root\frontend'; npm run dev"
)

Write-Host ""
Write-Host "已启动（各开一个窗口，关窗口即停对应服务）" -ForegroundColor Green
Write-Host "   前端 http://localhost:5173" -ForegroundColor Green
Write-Host "   后端 http://localhost:8700/docs" -ForegroundColor Green
