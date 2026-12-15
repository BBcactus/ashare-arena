#!/usr/bin/env bash
# arena-verify 门禁编排器：按「改了哪些文件」选 CI 同款命令，一条命令跑完交付前所有闸门。
#
# 口径来源（不要在这里另立一套）：
#   - .github/workflows/ci.yml 的 backend / frontend 两个 job
#   - scripts/check_docs.py、scripts/check_holidays.py
#   - backend/scripts/alembic_roundtrip_smoke.py（迁移降级冒烟）
#
# 为什么在 backend/ 目录跑：alembic.ini、pytest.ini、pyproject.toml 都在 backend/，
# 且 app.core.config 用相对 `.env` 加载配置。脚本会自己 `cd`，别在外面另做。
#
# 用法：
#   bash .claude/skills/arena-verify/scripts/verify.sh            # 对比 origin/develop
#   bash .claude/skills/arena-verify/scripts/verify.sh --all      # 全量跑（不按改动裁剪）
#   bash .claude/skills/arena-verify/scripts/verify.sh --base main
#
# 退出码：0 全绿；1 有门禁红；2 环境问题（找不到 python / npm）；
#         3 迁移锁被另一路 alembic 进程持有（等它结束后重跑，见 docs/deployment.md §四·补·2）。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd)"
cd "$ROOT"

BASE_REF="${ARENA_BASE:-origin/develop}"
MODE="auto"
while [ $# -gt 0 ]; do
  case "$1" in
    --all) MODE="all"; shift ;;
    --base) BASE_REF="$2"; shift 2 ;;
    -h|--help) sed -n '2,30p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

# ---------- 找 python（worktree 用主 checkout 的 venv）----------
resolve_python() {
  if [ -n "${ARENA_PYTHON:-}" ] && [ -x "${ARENA_PYTHON}" ]; then echo "$ARENA_PYTHON"; return 0; fi
  local c
  for c in "$ROOT/backend/.venv/Scripts/python.exe" "$ROOT/backend/.venv/bin/python"; do
    [ -x "$c" ] && { echo "$c"; return 0; }
  done
  local main_wt
  main_wt="$(git -C "$ROOT" worktree list --porcelain 2>/dev/null | awk '/^worktree /{print $2; exit}')"
  if [ -n "${main_wt:-}" ]; then
    for c in "$main_wt/backend/.venv/Scripts/python.exe" "$main_wt/backend/.venv/bin/python"; do
      [ -x "$c" ] && { echo "$c"; return 0; }
    done
  fi
  command -v python3 || command -v python
}

PY="$(resolve_python || true)"
if [ -z "${PY:-}" ]; then
  echo "找不到 python：设置 ARENA_PYTHON 或准备 backend/.venv" >&2
  exit 2
fi

# ---------- 按改动选门禁 ----------
if [ "$MODE" != "all" ] && ! git -C "$ROOT" rev-parse --verify --quiet "$BASE_REF" >/dev/null; then
  echo "!! 找不到基线 $BASE_REF，退化为全量" >&2
  MODE="all"
fi

changed_files() {
  if [ "$MODE" = "all" ]; then
    echo "ALL"
    return
  fi
  git -C "$ROOT" diff --name-only "$BASE_REF"
  git -C "$ROOT" ls-files --others --exclude-standard
}

FILES="$(changed_files | sort -u)"
has() { printf '%s\n' "$FILES" | grep -Eq "$1"; }

if [ "$MODE" = "all" ]; then
  BACKEND=1; MIGRATION=1; FRONTEND=1; DOCS=1
else
  BACKEND=0; MIGRATION=0; FRONTEND=0; DOCS=0
  has '^backend/(app|tests|alembic)/|^backend/pyproject\.toml|^backend/alembic\.ini' && BACKEND=1
  has '^backend/alembic/' && MIGRATION=1
  has '^frontend/' && FRONTEND=1
  has '^docs/|^scripts/|\.md$|^CLAUDE\.md$' && DOCS=1
fi

if [ "$BACKEND$MIGRATION$FRONTEND$DOCS" = "0000" ]; then
  echo "没有命中门禁的改动（$BASE_REF..工作区）。用 --all 强制全量。"
  exit 0
fi

echo "== 门禁选择 =="
echo "  backend=$BACKEND migration=$MIGRATION frontend=$FRONTEND docs=$DOCS"
echo "  python=$PY"
echo

run() { echo; echo "▶ (cd $1 && ${*:2})"; ( cd "$ROOT/$1" && shift && "$@" ); }

# ---------- 后端 ----------
if [ "$BACKEND" = "1" ]; then
  # listener 包（会被下发到用户机器）改了就必须 bump __version__，否则已安装的 agent
  # 一直跑旧包。包内注释/docstring 与资源变化同样要求提升版本；--all 没有 diff 基线时跳过。
  if [ "$MODE" = "all" ]; then
    echo "▶ 跳过 listener 版本门禁（--all 没有 diff 基线）"
  else
    run backend "$PY" -m scripts.check_listener_version_bump --base "$BASE_REF"
  fi

  run backend "$PY" -m ruff check app tests

  echo; echo "▶ (cd backend && $PY -m alembic upgrade head)"
  ( cd "$ROOT/backend" && "$PY" -m alembic upgrade head ) || {
    mig_rc=$?
    if [ "$mig_rc" -eq 3 ]; then
      echo "✗ 迁移锁被另一路 alembic 进程持有（退出码 3）；等它结束后重跑本门禁，见 docs/deployment.md §四·补·2。" >&2
      exit 3
    fi
    exit "$mig_rc"
  }
  echo "▶ (cd backend && alembic heads)"
  ( cd "$ROOT/backend" && "$PY" -m alembic heads > /tmp/arena_heads.$$ 2>&1 ) || {
    cat /tmp/arena_heads.$$ >&2; rm -f /tmp/arena_heads.$$; exit 1; }
  heads=$(wc -l < /tmp/arena_heads.$$)
  cat /tmp/arena_heads.$$
  rm -f /tmp/arena_heads.$$
  if [ "$heads" -ne 1 ]; then
    echo "alembic heads 不是单头（$heads 行）" >&2
    exit 1
  fi

  if [ "$MIGRATION" = "1" ]; then
    run backend "$PY" -m scripts.alembic_roundtrip_smoke
  fi

  run backend "$PY" -m pytest tests -q -rs
fi

# ---------- 前端 ----------
if [ "$FRONTEND" = "1" ]; then
  if ! command -v npm >/dev/null; then
    echo "改了前端但找不到 npm" >&2
    exit 2
  fi
  if [ ! -d "$ROOT/frontend/node_modules" ]; then
    echo "frontend/node_modules 缺失，先跑 npm ci（worktree 首次）"
    run frontend npm ci
  fi
  run frontend npx tsc -b --noEmit
  run frontend npm run lint
  run frontend npm run build
fi

# ---------- 文档 / 脚本 ----------
if [ "$DOCS" = "1" ]; then
  run backend "$PY" ../scripts/check_docs.py
  run backend "$PY" ../scripts/check_holidays.py
fi

echo
echo "== 全部门禁通过 =="
