# 一键启动 A股竞技场 开发环境（后端 8700 + 前端 5173）
# 用法：项目根目录下执行  .\start-dev.ps1
# 中间件（PG16 / Redis7）默认已在 WSL 里跑，本脚本只检查端口可达性，不启动 docker。

$ErrorActionPreference = "Stop"
# 控制台按 UTF-8 显示（本文件须保存为 UTF-8 with BOM，否则 PowerShell 5.1 会把中文当 GBK 读成乱码）
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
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
Write-Host "[1/5] 检查中间件 (WSL: PG 5432 / Redis 6379)..." -ForegroundColor Cyan
if (-not (Test-Port 5432)) {
    Write-Warning "PostgreSQL 5432 不可达 —— 请先在 WSL 里启动 PostgreSQL"
    exit 1
}
if (-not (Test-Port 6379)) {
    Write-Warning "Redis 6379 不可达 —— 请先在 WSL 里启动 Redis"
    exit 1
}
Write-Host "      中间件 OK" -ForegroundColor Green

# 2. 数据库迁移（开发库 alembic_version 落后于代码会让新字段缺列，接口 500）
# 幂等：库已是最新时 alembic 直接通过、不产生变更，所以每次启动跑一遍没副作用。
# 迁移失败必须停止启动——带病起来的服务只会在请求时才炸，比直接失败更难查。
# 放在清理旧进程之前：迁移失败时不会先杀掉还在正常服务的旧后端，脚本直接退出即可。
Write-Host "[2/5] 执行数据库迁移 (alembic upgrade head)..." -ForegroundColor Cyan
$py = Join-Path $root "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Warning "找不到 $py —— 请先在 backend 下创建 venv 并安装依赖"
    exit 1
}
# 必须在 backend 目录下执行：alembic.ini 的 script_location = alembic 是按「当前目录」解析的，
# env.py 也从 cwd 下的 .env 读数据库连接串，从仓库根用 -c backend\alembic.ini 会报 Path doesn't exist。
Push-Location (Join-Path $root "backend")
try {
    & $py -m alembic -c alembic.ini upgrade head
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "数据库迁移失败（alembic 退出码 $LASTEXITCODE），已停止启动。修好迁移或连接串再重试。"
        exit 1
    }
} finally {
    Pop-Location
}
Write-Host "      迁移 OK（已是最新或已升级到 head）" -ForegroundColor Green

# 3. 前端依赖
# 与 `npm run dev` 的 predev 共用同一份检查（frontend\scripts\ensure-deps.mjs）：
# 依赖没装或 node_modules 残缺（有包目录、缺 .bin 链接）时，npm run dev 报的是
# 「'vite' 不是内部或外部命令」。这里先补依赖再启动，失败就不往下走。
Write-Host "[3/5] 检查前端依赖..." -ForegroundColor Cyan
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Warning "找不到 node —— 请先安装 Node.js LTS（https://nodejs.org/），再重试"
    exit 1
}
& node (Join-Path $root "frontend\scripts\ensure-deps.mjs")
if ($LASTEXITCODE -ne 0) {
    Write-Warning "前端依赖检查失败（退出码 $LASTEXITCODE），已停止启动。"
    exit 1
}
Write-Host "      前端依赖 OK" -ForegroundColor Green

# 4. 后端

function Get-PortOwners {
    param([int]$port)
    $owners = @()
    $owners += @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess)
    foreach ($line in (netstat -ano | Select-String -Pattern ":$port\s+\S+\s+LISTENING\s+(\d+)")) {
        $owners += [int]$line.Matches[0].Groups[1].Value
    }
    return @($owners | Where-Object { $_ -gt 0 } | Sort-Object -Unique)
}

function Stop-PortOwner {
    param([int]$port, [string]$name)
    # 坑：uvicorn --reload 在 Windows 上是「reloader(父) + multiprocessing worker(子)」两个进程。
    # 只杀父进程时 worker 变孤儿继续抱着监听 socket，而 netstat 里显示的仍是已死的父 PID，
    # 下次 taskkill 就只会报「找不到进程」——端口却还被占着，表现为「幽灵进程」。
    # 所以：① 先按上次记录的窗口 PID 杀整棵树；② 再按端口杀掉树；③ 仍有残留才扫孤儿 worker。
    $killed = 0
    $pidFile = Join-Path $root ".dev-$name.pid"
    if (Test-Path $pidFile) {
        $old = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($old -and (Get-Process -Id $old -ErrorAction SilentlyContinue)) {
            & taskkill /F /T /PID $old 2>&1 | Out-Null
            $killed++
        }
        Remove-Item $pidFile -ErrorAction SilentlyContinue
    }
    foreach ($p in (Get-PortOwners -port $port)) {
        & taskkill /F /T /PID $p 2>&1 | Out-Null
        $killed++
    }
    if ((Get-PortOwners -port $port).Count -gt 0) {
        # 端口仍被占 = owner 是已死父 PID 留下的孤儿 worker，只能按 spawn 特征清理
        $procs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue)
        $aliveIds = @($procs | Select-Object -ExpandProperty ProcessId)
        foreach ($o in ($procs | Where-Object {
                    $_.CommandLine -like '*multiprocessing.spawn*' -and ($aliveIds -notcontains $_.ParentProcessId) })) {
            & taskkill /F /T /PID $o.ProcessId 2>&1 | Out-Null
            Write-Host "[clean] 清理孤儿 worker PID $($o.ProcessId)（父进程已退出）" -ForegroundColor Yellow
            $killed++
        }
    }
    if ($killed -gt 0) {
        Start-Sleep -Seconds 2
        Write-Host "[clean] 已清理 $killed 个占用 $port 的旧进程" -ForegroundColor Yellow
    }
    if ((Get-PortOwners -port $port).Count -gt 0) {
        $left = (Get-PortOwners -port $port) -join ","
        Write-Warning "端口 $port 仍被 PID $left 占用，先手动结束：taskkill /F /T /PID $left"
        exit 1
    }
}
Stop-PortOwner -port 8700 -name backend
# 前端 strictPort: true，5173 被上一个窗口占着就直接报「Port 5173 is already in use」退出，
# 所以起之前同样要按 pid 文件 + 端口清干净。
Stop-PortOwner -port 5173 -name frontend

Write-Host "[4/5] 启动后端 http://localhost:8700 ..." -ForegroundColor Cyan
$backendWin = Start-Process powershell -ArgumentList @(
    "-NoExit", "-Command",
    "cd '$root\backend'; .\.venv\Scripts\python.exe run.py"
) -PassThru
$backendWin.Id | Set-Content -Path (Join-Path $root ".dev-backend.pid") -Encoding ascii

# 5. 前端
Write-Host "[5/5] 启动前端 http://localhost:5173 ..." -ForegroundColor Cyan
$frontendWin = Start-Process powershell -ArgumentList @(
    "-NoExit", "-Command",
    "cd '$root\frontend'; npm run dev"
) -PassThru
$frontendWin.Id | Set-Content -Path (Join-Path $root ".dev-frontend.pid") -Encoding ascii

# 6. 访问地址
# 前后端都绑 0.0.0.0，局域网设备用本机 IPv4 访问。取「有默认网关 + DHCP」的物理网卡，
# 并排除 WSL / Tailscale / Meta(Quest Link) / Hyper-V 等虚拟网卡——它们也有默认网关，
# 但局域网里的手机连不上（本机实测：Meta 网卡 198.18.0.1 会盖过 WLAN 的 192.168.x.x）。
$virtualAlias = 'WSL|vEthernet|Loopback|Tailscale|Meta|Virtual|VMware|VirtualBox|Hyper-V|Bluetooth'
$lanIp = $null
try {
    $lanIp = (@(Get-NetIPConfiguration -ErrorAction SilentlyContinue |
        Where-Object { $_.IPv4Address -and $_.InterfaceAlias -notmatch $virtualAlias } |
        ForEach-Object {
            foreach ($a in $_.IPv4Address) {
                [pscustomobject]@{
                    IP         = $a.IPAddress
                    HasGateway = [bool]$_.IPv4DefaultGateway
                    IsDhcp     = ($a.PrefixOrigin -eq 'Dhcp')
                }
            }
        } |
        Where-Object { $_.IP -notlike '127.*' -and $_.IP -notlike '169.254.*' } |
        Sort-Object -Property @{ Expression = 'HasGateway'; Descending = $true }, @{ Expression = 'IsDhcp'; Descending = $true }) |
        Select-Object -First 1).IP
} catch {}
if (-not $lanIp) {
    $lanIp = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPAddress -notlike '127.*' -and
            $_.IPAddress -notlike '169.254.*' -and
            $_.InterfaceAlias -notmatch $virtualAlias
        } | Select-Object -First 1 -ExpandProperty IPAddress) | Select-Object -First 1
}

Write-Host ""
Write-Host "已启动（各开一个窗口，关窗口即停对应服务）" -ForegroundColor Green
Write-Host "   前端 http://localhost:5173" -ForegroundColor Green
Write-Host "   后端 http://localhost:8700/docs" -ForegroundColor Green
if ($lanIp) {
    Write-Host "   局域网其他设备：" -ForegroundColor Green
    Write-Host "     前端 http://${lanIp}:5173" -ForegroundColor Green
    Write-Host "     后端 http://${lanIp}:8700/docs" -ForegroundColor Green
    Write-Host "   连不上时检查 Windows 防火墙是否放行 5173/8700 入站" -ForegroundColor DarkGray
} else {
    Write-Warning "未找到局域网 IPv4 地址，其他设备访问请用本机实际 IPv4"
}
