# 一键启动 A股竞技场 开发环境（后端 8700 + 前端 5173）
# 用法：项目根目录下执行  .\start-dev.ps1 [-SkipMiddlewareCheck]
# 中间件地址从 backend\.env 的 DATABASE_URL / REDIS_URL 读（解析不到时用 127.0.0.1:5432 / 6379）；
# 本脚本只检查端口可达性，不启动 docker。Redis 当前代码不连（缓存走进程内 TTLCache），
# 不可达只警告、不退出；PostgreSQL 是硬依赖，不可达仍然退出。

param(
    [switch]$SkipMiddlewareCheck
)

$ErrorActionPreference = "Stop"
# 控制台按 UTF-8 显示（本文件须保存为 UTF-8 with BOM，否则 PowerShell 5.1 会把中文当 GBK 读成乱码）
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Test-Port {
    param([string]$hostName, [int]$port)
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $c.BeginConnect($hostName, $port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(800)
        if ($ok) { $c.EndConnect($iar) }
        return $ok
    } catch {
        return $false
    } finally {
        $c.Close()
    }
}

function Get-DotEnvValue {
    param([string]$name)
    # 只读 backend\.env（gitignored）。缺失/没有该键返回 $null，交给默认值。
    $envFile = Join-Path $root "backend\.env"
    if (-not (Test-Path $envFile)) { return $null }
    foreach ($line in (Get-Content $envFile -Encoding UTF8)) {
        if ($line -match "^\s*$name\s*=\s*(.*)$") {
            return $Matches[1].Trim().Trim('"').Trim("'")
        }
    }
    return $null
}

function Split-UrlEndpoint {
    param([string]$url, [int]$defaultPort)
    # postgresql+asyncpg://user:pass@127.0.0.1:15432/db → host=127.0.0.1, port=15432
    # 解析不出 host/port（空值、旧写法）时整体退回 $defaultPort，不猜其它地址。
    if ($url -and $url -match '^[a-zA-Z0-9+.-]+://(?:[^@/]*@)?([^/:?#]+)(?::(\d+))?') {
        $h = $Matches[1]
        $p = if ($Matches[2]) { [int]$Matches[2] } else { $defaultPort }
        return @{ Host = $h; Port = $p }
    }
    return @{ Host = "127.0.0.1"; Port = $defaultPort }
}

Write-Host "== A股竞技场 开发环境 ==" -ForegroundColor Cyan

# 匿名兜底默认关闭（安全整改 A / VULN-01/02/12）：本机开发若不想带凭证，在 backend\.env
# 显式设 DEV_ANONYMOUS_FALLBACK=true（且 APP_ENV=dev、API_AUTH_REQUIRED=false）。
# 1/yes/on 也按开启处理，与 pydantic 侧解析保持一致。
$fallbackRaw = Get-DotEnvValue "DEV_ANONYMOUS_FALLBACK"
$fallbackOn = $false
if ($fallbackRaw) {
    $fallbackOn = @("1", "true", "yes", "on") -contains $fallbackRaw.Trim().ToLower()
}
if (-not $fallbackOn) {
    Write-Host "提示：DEV_ANONYMOUS_FALLBACK 未开启，匿名请求会 401；本机免凭证开发见 backend\.env.example" -ForegroundColor Yellow
}

# 1. 拉取最新代码（develop）
# 主 checkout 不 pull 会导致重启跑旧代码（前端/后端改动都不生效），所以每次启动前先同步。
# --ff-only 保证不产生合并提交；有未提交改动/冲突时 pull 失败，只警告不退出（owner 自行处理）。
Write-Host "[1/6] 拉取最新代码 (git pull)..." -ForegroundColor Cyan
$git = (Get-Command git -ErrorAction SilentlyContinue)
if ($git) {
    Push-Location $root
    try {
        $before = & git rev-parse --short HEAD
        & git fetch --quiet origin develop
        & git pull --quiet --ff-only origin develop
        if ($LASTEXITCODE -eq 0) {
            $after = & git rev-parse --short HEAD
            if ($before -ne $after) {
                Write-Host "      已更新到 $after" -ForegroundColor Green
            } else {
                Write-Host "      已是最新 ($after)" -ForegroundColor Green
            }
        } else {
            Write-Warning "git pull 失败（可能有未提交改动或冲突），继续用当前代码启动；先 git status 看情况"
        }
    } finally {
        Pop-Location
    }
} else {
    Write-Warning "找不到 git，跳过拉取（用当前代码启动）"
}

# 2. 中间件检查（PG16 / Redis7 地址从 backend\.env 读；PG 是硬依赖，Redis 当前代码不连只警告）
$pg = Split-UrlEndpoint (Get-DotEnvValue "DATABASE_URL") 5432
$redis = Split-UrlEndpoint (Get-DotEnvValue "REDIS_URL") 6379
if ($SkipMiddlewareCheck) {
    Write-Host "[2/6] 跳过中间件检查（-SkipMiddlewareCheck）" -ForegroundColor Cyan
} else {
    Write-Host "[2/6] 检查中间件 (backend\.env: PG $($pg.Host):$($pg.Port) / Redis $($redis.Host):$($redis.Port))..." -ForegroundColor Cyan
    if (-not (Test-Port -hostName $pg.Host -port $pg.Port)) {
        Write-Warning "PostgreSQL $($pg.Host):$($pg.Port) 不可达 —— 先起 PG（WSL / 原生 / docker），或核对 backend\.env 的 DATABASE_URL；见 docs/deploy-local.md"
        exit 1
    }
    if (-not (Test-Port -hostName $redis.Host -port $redis.Port)) {
        Write-Warning "Redis $($redis.Host):$($redis.Port) 不可达 —— 当前代码不连 Redis（缓存走进程内 TTLCache），可以不启动；见 docs/deploy-local.md"
    } else {
        Write-Host "      PostgreSQL / Redis 均可达" -ForegroundColor Green
    }
}

# 2. 数据库迁移（开发库 alembic_version 落后于代码会让新字段缺列，接口 500）
# 幂等：库已是最新时 alembic 直接通过、不产生变更，所以每次启动跑一遍没副作用。
# 迁移失败必须停止启动——带病起来的服务只会在请求时才炸，比直接失败更难查。
# 放在清理旧进程之前：迁移失败时不会先杀掉还在正常服务的旧后端，脚本直接退出即可。
Write-Host "[3/6] 执行数据库迁移 (alembic upgrade head)..." -ForegroundColor Cyan
$py = Join-Path $root "backend\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Warning "找不到 $py —— 先在 backend 下装依赖：cd backend; uv sync --frozen（按 uv.lock 装；需 uv 0.13.13+，没装见 docs/deploy-local.md；本脚本只用 venv 里的 python，不会退回系统 python）"
    exit 1
}
# 必须在 backend 目录下执行：alembic.ini 的 script_location = alembic 是按「当前目录」解析的，
# env.py 也从 cwd 下的 .env 读数据库连接串，从仓库根用 -c backend\alembic.ini 会报 Path doesn't exist。
Push-Location (Join-Path $root "backend")
try {
    & $py -m alembic -c alembic.ini upgrade head
    $migrateRc = $LASTEXITCODE
} finally {
    Pop-Location
}
# 退出码 3 = 另一路 alembic 进程正持迁移锁（backend/alembic/env.py 的单点 advisory
# lock，同库互斥；check/current/downgrade 也拿锁）。此时不能盲目跳过：库可能还没到
# head。先跑 scripts.check_alembic_at_head（不拿锁的读）比对版本——
#   已在 head → 跳过本次自动迁移继续启动；
#   未到 head → 停止启动，不起 schema 落后/半迁移的后端。
if ($migrateRc -eq 3) {
    Write-Warning "另一路 alembic 进程正持迁移锁（退出码 3），先校验库是否已到 head..."
    Push-Location (Join-Path $root "backend")
    try {
        & $py -m scripts.check_alembic_at_head
        $headRc = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    if ($headRc -eq 0) {
        Write-Warning "库已在 head，跳过本次自动迁移继续启动。"
    } else {
        Write-Warning "库未到 head（校验退出码 $headRc）：持锁的一方可能仍在升级，或持锁者只是只读命令。已停止启动，等迁移结束后重试；见 docs/deployment.md 四·补·2「并发迁移与锁」。"
        exit 1
    }
} elseif ($migrateRc -ne 0) {
    Write-Warning "数据库迁移失败（alembic 退出码 $migrateRc），已停止启动。修好迁移或连接串再重试。"
    exit 1
} else {
    Write-Host "      迁移 OK（已是最新或已升级到 head）" -ForegroundColor Green
}

# 3. 前端依赖
# 与 `npm run dev` 的 predev 共用同一份检查（frontend\scripts\ensure-deps.mjs）：
# 依赖没装或 node_modules 残缺（有包目录、缺 .bin 链接）时，npm run dev 报的是
# 「'vite' 不是内部或外部命令」。这里先补依赖再启动，失败就不往下走。
Write-Host "[4/6] 检查前端依赖..." -ForegroundColor Cyan
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Warning "找不到 node —— 请先安装 Node 22.18+（https://nodejs.org/），再重试"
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
            & taskkill /F /T /PID $old 2>$null
            $killed++
        }
        Remove-Item $pidFile -ErrorAction SilentlyContinue
    }
    foreach ($p in (Get-PortOwners -port $port)) {
        # netstat 拿到的 PID 可能已经退出（竞态），先确认进程还在再杀，避免 taskkill 报「找不到进程」红字
        if (Get-Process -Id $p -ErrorAction SilentlyContinue) {
            & taskkill /F /T /PID $p 2>$null
            $killed++
        }
    }
    if ((Get-PortOwners -port $port).Count -gt 0) {
        # 端口仍被占 = owner 是已死父 PID 留下的孤儿 worker，只能按 spawn 特征清理
        $procs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue)
        $aliveIds = @($procs | Select-Object -ExpandProperty ProcessId)
        foreach ($o in ($procs | Where-Object {
                    $_.CommandLine -like '*multiprocessing.spawn*' -and ($aliveIds -notcontains $_.ParentProcessId) })) {
            & taskkill /F /T /PID $o.ProcessId 2>$null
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

Write-Host "[5/6] 启动后端 http://localhost:8700 ..." -ForegroundColor Cyan
$backendWin = Start-Process powershell -ArgumentList @(
    "-NoExit", "-Command",
    "cd '$root\backend'; .\.venv\Scripts\python.exe run.py"
) -PassThru
$backendWin.Id | Set-Content -Path (Join-Path $root ".dev-backend.pid") -Encoding ascii

# 5. 前端
Write-Host "[6/6] 启动前端 http://localhost:5173 ..." -ForegroundColor Cyan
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
