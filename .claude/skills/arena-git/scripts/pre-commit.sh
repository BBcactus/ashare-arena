#!/usr/bin/env bash
# arena-git 提交前门禁：路径卫生 + 密钥扫描 + changelog 单调性 + listener 版本 bump。
#
# 为什么不能只靠 code review：多 worktree 并行开发时，`.env` / `node_modules` /
# 假密钥进暂存区太容易了；changelog 被旧分支整体覆盖也是真实事故（见
# CONTRIBUTING.md「合并纪律」）。这三件事都能在 commit 前机械拦住。
#
# 用法：
#   bash .claude/skills/arena-git/scripts/pre-commit.sh          # 检查暂存区
#   bash .claude/skills/arena-git/scripts/pre-commit.sh --all    # 检查工作区全部改动
#
# 退出码：0 通过；1 有违规。
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../../../.." && pwd)"
cd "$ROOT"

MODE="staged"
[ "${1:-}" = "--all" ] && MODE="all"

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
status=0

if [ "$MODE" = "all" ]; then
  FILES="$( { git diff --name-only; git ls-files --others --exclude-standard; } | sort -u )"
else
  FILES="$(git diff --cached --name-only --diff-filter=ACMRT | sort -u)"
fi

if [ -z "$FILES" ]; then
  echo "没有暂存/改动文件，跳过。"
  exit 0
fi

# ---------- 1. 路径卫生 ----------
blocked="$(printf '%s\n' "$FILES" | grep -E '(^|/)(\.env|\.venv|node_modules|__pycache__)/?(/|$)|\.pyc$' \
  | grep -vE '(^|/)\.env\.example$' || true)"
if [ -n "$blocked" ]; then
  echo "✗ 暂存了不该提交的路径（.env / .venv / node_modules / __pycache__ / *.pyc）："
  printf '    %s\n' $blocked >&2
  status=1
else
  echo "✓ 路径卫生：没有 .env / .venv / node_modules / __pycache__"
fi

# ---------- 2. 密钥扫描 ----------
# 只扫新增行（风险来自「这次加进来的」），二进制与依赖锁文件跳过。
SECRET_RE='(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(api[_-]?key|apikey|secret|token|password)[[:space:]]*[:=][[:space:]]*["'"'"']?[A-Za-z0-9_./+-]{20,})'
secret_hits=0
while IFS= read -r f; do
  [ -z "$f" ] && continue
  [ -f "$f" ] || continue
  case "$f" in
    *.example|package-lock.json|*/package-lock.json|uv.lock|*/uv.lock) continue ;;
  esac
  if [ "$MODE" = "all" ]; then
    # 全量：直接扫整份文件
    hits="$(grep -inE "$SECRET_RE" -- "$f" 2>/dev/null || true)"
  else
    # 暂存区：只扫新增行（风险来自「这次加进来的」），二进制跳过
    case "$(git diff --cached --numstat -- "$f" 2>/dev/null)" in
      -*) continue ;;
    esac
    hits="$(git diff --cached -U0 -- "$f" 2>/dev/null | grep -E '^\+' | grep -v '^+++' | grep -inE "$SECRET_RE" || true)"
  fi
  if [ -n "$hits" ]; then
    echo "✗ 疑似密钥：$f"
    printf '    %s\n' "$hits" >&2
    secret_hits=$((secret_hits + 1))
  fi
done <<< "$FILES"
if [ "$secret_hits" -eq 0 ]; then
  echo "✓ 密钥扫描：新增行没有明显密钥"
else
  status=1
fi

# ---------- 3. changelog 单调性 ----------
if printf '%s\n' "$FILES" | grep -qx "docs/changelog.md"; then
  if git rev-parse --verify --quiet origin/develop >/dev/null && [ -n "${PY:-}" ]; then
    echo "▶ (cd backend && python -m scripts.check_changelog_monotonic)"
    ( cd "$ROOT/backend" && "$PY" -m scripts.check_changelog_monotonic ) || status=1
  else
    echo "! 跳过 changelog 单调检查（缺 origin/develop 或 python）"
  fi
else
  echo "✓ changelog 未改动，跳过单调检查"
fi

# ---------- 4. listener 版本 bump ----------
# listener 包会下发到用户机器，改了代码不 bump __version__，已安装的 agent 会一直跑旧包。
# 只看暂存区（--staged）：工作区 bump 了但没 git add，提交里仍然没有新版本号。
if printf '%s\n' "$FILES" | grep -Eq '^backend/app/agent/listener/.*\.py$'; then
  if git rev-parse --verify --quiet origin/develop >/dev/null && [ -n "${PY:-}" ]; then
    STAGED_FLAG="--staged"
    [ "$MODE" = "all" ] && STAGED_FLAG=""
    echo "▶ (cd backend && python -m scripts.check_listener_version_bump $STAGED_FLAG)"
    ( cd "$ROOT/backend" && "$PY" -m scripts.check_listener_version_bump $STAGED_FLAG ) || status=1
  else
    echo "! 跳过 listener 版本检查（缺 origin/develop 或 python）"
  fi
else
  echo "✓ listener 包未改动，跳过版本检查"
fi

echo
if [ "$status" -eq 0 ]; then
  echo "== 提交前门禁通过 =="
else
  echo "== 提交前门禁失败 ==" >&2
fi
exit "$status"
