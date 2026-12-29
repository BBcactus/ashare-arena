#!/usr/bin/env bash
# 一键启动 A股竞技场 开发环境（后端 8700 + 前端 5173）—— macOS / Linux
#
# ⚠️ 本脚本未实测：仓库维护者只有在 Windows 上跑通过 PowerShell 版 start-dev.ps1；
#    macOS / Linux 只做过静态检查（bash -n、参数解析、路径拼装、端口探测函数手测）。
#    首次在 mac / Linux 上跑若失败，请按 docs/deploy-local.md 的手动命令逐段排查。
#
# 用法：项目根目录下执行  ./start-dev.sh [--skip-middleware-check]
# 中间件地址从 backend/.env 的 DATABASE_URL / REDIS_URL 读（解析不到时用 127.0.0.1:5432 / 6379）。
# 本脚本只检查端口可达性，不启动 docker。Redis 当前代码不连（缓存走进程内 TTLCache），
# 不可达只警告、不退出；PostgreSQL 是硬依赖，不可达仍然退出。
#
# 进程布局：后端前台（Ctrl-C 停），前端后台、日志写 frontend/dev.log，退出时自动收掉前端。
# 无桌面环境下不开新窗口——这也是 ps1 与 sh 唯一的行为差异（ps1 会各开一个 PowerShell 窗口）。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$ROOT/backend/.env"
PY="$ROOT/backend/.venv/bin/python"
FE_LOG="$ROOT/frontend/dev.log"

skip_middleware=0

usage() {
    cat <<'EOF'
用法: ./start-dev.sh [--skip-middleware-check]

  --skip-middleware-check   不检查 PG / Redis 端口（中间件走远程或自己确认过时用）
  -h, --help                显示本帮助

中间件地址取自 backend/.env 的 DATABASE_URL / REDIS_URL，缺省 127.0.0.1:5432 / 6379。
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --skip-middleware-check) skip_middleware=1 ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            echo "未知参数：$1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

say() { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }

# 从 backend/.env 读一个键的值；文件/键缺失返回 1（调用方用 `|| true` 兜底）。
env_get() {
    [ -f "$ENV_FILE" ] || return 1
    local v
    v="$(awk -v k="$1" '
        BEGIN { p = "^[[:space:]]*" k "[[:space:]]*=" }
        $0 ~ p { sub(p, ""); print; exit }
    ' "$ENV_FILE")"
    [ -n "$v" ] || return 1
    v="${v%$'\r'}"
    v="${v#\"}" && v="${v%\"}"
    v="${v#\'}" && v="${v%\'}"
    printf '%s\n' "$v"
}

# postgresql+asyncpg://user:pass@127.0.0.1:15432/db → "127.0.0.1 15432"
# 解析不出 host/port 时整体退回默认地址，不猜别的。
url_host_port() {
    local url="$1" default_port="$2" rest host port
    rest="${url#*://}"
    rest="${rest%%/*}"
    rest="${rest##*@}"
    host="$rest"
    port=""
    if [[ "$rest" == *:* ]]; then
        host="${rest%%:*}"
        port="${rest##*:}"
    fi
    [[ -n "$host" ]] || host="127.0.0.1"
    [[ "$port" =~ ^[0-9]+$ ]] || port="$default_port"
    printf '%s %s\n' "$host" "$port"
}

# 端口可达性用 python3 探测（bash 的 /dev/tcp 会长时间挂住，nc 在 mac / Linux 上参数还不一样）。
port_open() {
    python3 - "$1" "$2" <<'PY'
import socket, sys
sock = socket.socket()
sock.settimeout(0.8)
try:
    sock.connect((sys.argv[1], int(sys.argv[2])))
except OSError:
    sys.exit(1)
finally:
    sock.close()
PY
}

if ! command -v python3 >/dev/null 2>&1; then
    warn "找不到 python3 —— 先装 Python 3.12（macOS: brew install python@3.12；Debian/Ubuntu: apt install python3.12-venv），再重试"
    exit 1
fi

say "== A股竞技场 开发环境 =="
# 匿名兜底默认关闭（安全整改 A / VULN-01/02/12）：本机开发若不想带凭证，在 backend/.env
# 显式设 DEV_ANONYMOUS_FALLBACK=true（且 APP_ENV=dev、API_AUTH_REQUIRED=false）。
# 1/yes/on 也按开启处理，与 pydantic 侧解析保持一致，避免「实际开着却提示没开」。
fallback_raw="$(env_get DEV_ANONYMOUS_FALLBACK || true)"
case "$(printf '%s' "$fallback_raw" | tr '[:upper:]' '[:lower:]')" in
    1 | true | yes | on) fallback_on=1 ;;
    *) fallback_on=0 ;;
esac
if [ "$fallback_on" -eq 0 ]; then
    say "提示：DEV_ANONYMOUS_FALLBACK 未开启，匿名请求会 401；本机免凭证开发见 backend/.env.example"
fi

# 1. 中间件检查（PG 硬依赖，Redis 当前代码不连只警告）
if [ "$skip_middleware" -eq 1 ]; then
    say "[1/5] 跳过中间件检查（--skip-middleware-check）"
else
    read -r PG_HOST PG_PORT <<<"$(url_host_port "$(env_get DATABASE_URL || true)" 5432)"
    read -r REDIS_HOST REDIS_PORT <<<"$(url_host_port "$(env_get REDIS_URL || true)" 6379)"
    say "[1/5] 检查中间件 (backend/.env: PG $PG_HOST:$PG_PORT / Redis $REDIS_HOST:$REDIS_PORT)..."
    if ! port_open "$PG_HOST" "$PG_PORT"; then
        warn "  ✗ PostgreSQL $PG_HOST:$PG_PORT 不可达 —— 先起 PG（WSL / 原生 / docker），或核对 backend/.env 的 DATABASE_URL；见 docs/deploy-local.md"
        exit 1
    fi
    if ! port_open "$REDIS_HOST" "$REDIS_PORT"; then
        warn "  ⚠️ Redis $REDIS_HOST:$REDIS_PORT 不可达 —— 当前代码不连 Redis（缓存走进程内 TTLCache），可以不启动；见 docs/deploy-local.md"
    else
        say "      PostgreSQL / Redis 均可达"
    fi
fi

# 2. 数据库迁移（幂等；失败必须停止启动——带病起来的服务只会在请求时才炸）
# 迁移走 backend/alembic/env.py 里的单点 advisory lock（同库互斥、跨库无关）：
#   - 退出码 3 = 另一路 alembic 进程正持锁（不一定是 upgrade：check/current/downgrade
#     也拿锁）。此时**不能盲目跳过**——库可能还没到 head。先跑
#     `scripts.check_alembic_at_head`（不拿锁的读）比对版本：
#       已在 head → 跳过本次自动迁移继续启动；
#       未到 head → 停止启动，不起 schema 落后/半迁移的后端。
#   - 其它非 0 = 迁移真的失败（连接串错 / DDL 报错），照旧停止启动。
say "[2/5] 执行数据库迁移 (alembic upgrade head)..."
if [ ! -x "$PY" ]; then
    warn "  ✗ 找不到 $PY —— 先在 backend 下装依赖：cd backend && uv sync --frozen（按 uv.lock 装；需 uv 0.13.13+，没装见 docs/deploy-local.md）"
    warn "    （本脚本只用 venv 里的 python，不会退回系统 python）"
    exit 1
fi
# 必须在 backend 目录下跑：alembic.ini 的 script_location = alembic 按当前目录解析，
# env.py 也从 cwd 下的 .env 读连接串。
# `|| rc=$?` 是必须的写法：脚本开了 `set -e`，裸跑失败命令会直接退出，
# 那样退出码 3（另一路迁移持锁）就会被当成致命错误。
migrate_rc=0
(cd "$ROOT/backend" && "$PY" -m alembic -c alembic.ini upgrade head) || migrate_rc=$?
if [ "$migrate_rc" -eq 3 ]; then
    warn "  ⚠️ 另一路 alembic 进程正持迁移锁（退出码 3），先校验库是否已到 head..."
    head_rc=0
    (cd "$ROOT/backend" && "$PY" -m scripts.check_alembic_at_head) || head_rc=$?
    if [ "$head_rc" -eq 0 ]; then
        warn "     库已在 head，跳过本次自动迁移继续启动。"
    else
        warn "  ✗ 库未到 head（校验退出码 $head_rc）：持锁的一方可能仍在升级，或持锁者只是只读命令。"
        warn "    已停止启动，避免起一个 schema 落后/半迁移的后端。等迁移结束后重试；"
        warn "    详见 docs/deployment.md §四·补·2「并发迁移与锁」。"
        exit 1
    fi
elif [ "$migrate_rc" -ne 0 ]; then
    warn "  ✗ 数据库迁移失败（alembic 退出码 $migrate_rc），已停止启动。修好迁移或连接串再重试。"
    exit 1
else
    say "      迁移 OK（已是最新或已升级到 head）"
fi

# 3. 前端依赖（与 ps1 共用 frontend/scripts/ensure-deps.mjs）
say "[3/5] 检查前端依赖..."
if ! command -v node >/dev/null 2>&1; then
    warn "  ✗ 找不到 node —— 先装 Node 22.18+（https://nodejs.org/），再重试"
    exit 1
fi
if ! node "$ROOT/frontend/scripts/ensure-deps.mjs"; then
    warn "  ✗ 前端依赖检查失败，已停止启动。"
    exit 1
fi

# 4. 端口占用检查（不像 ps1 那样自动 kill：unix 上按端口找进程依赖 lsof，脚本里误杀代价太高）
for port in 8700 5173; do
    if port_open 127.0.0.1 "$port"; then
        warn "  ✗ 端口 $port 已被占用 —— 先停掉旧进程再重试，例如："
        warn "    lsof -ti tcp:$port | xargs -r kill   （macOS 没有 -r 时去掉它）"
        exit 1
    fi
done

# 5. 起服务：后端前台，前端后台
say "[4/5] 启动后端 http://localhost:8700 ..."
say "[5/5] 启动前端 http://localhost:5173（后台，日志 frontend/dev.log；Ctrl-C 一起停）"

(
    cd "$ROOT/frontend"
    exec npm run dev >"$FE_LOG" 2>&1
) &
FE_PID=$!
trap 'kill "$FE_PID" 2>/dev/null || true' EXIT INT TERM

# 前端 2 秒内就退出 = 启动失败（端口冲突 / 依赖坏了），把日志尾巴亮出来再退出
sleep 2
if ! kill -0 "$FE_PID" 2>/dev/null; then
    warn "  ✗ 前端启动失败，frontend/dev.log 末尾："
    tail -n 20 "$FE_LOG" >&2 || true
    exit 1
fi

cd "$ROOT/backend"
"$PY" run.py
