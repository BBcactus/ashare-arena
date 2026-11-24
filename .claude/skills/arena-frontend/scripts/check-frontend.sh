#!/usr/bin/env sh
# 前端静态门禁：一条命令跑完 lint / typecheck / 两个专项 lint。
#
# 用法（仓库根目录）：
#   sh .claude/skills/arena-frontend/scripts/check-frontend.sh
#
# 退出码：0 全绿；1 至少一项失败；2 环境缺失（如 node_modules 未安装）。
# 只用仓库已有依赖，不新增包；Windows 下用 Git Bash 运行。

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/../../../.." && pwd)
FRONTEND="$ROOT/frontend"

if [ ! -d "$FRONTEND" ]; then
  echo "找不到 frontend 目录：$FRONTEND" >&2
  exit 2
fi
if [ ! -d "$FRONTEND/node_modules" ]; then
  echo "frontend/node_modules 不存在，先在 frontend/ 下跑 npm install。" >&2
  exit 2
fi
if ! command -v node >/dev/null 2>&1; then
  echo "找不到 node。" >&2
  exit 2
fi

FAIL=0

run_step() {
  label=$1
  shift
  echo ""
  echo "== $label"
  ( cd "$FRONTEND" && "$@" )
  code=$?
  if [ "$code" -ne 0 ]; then
    echo "-- $label 失败（exit $code）" >&2
    FAIL=1
  fi
}

# 1) 项目统一入口：package.json 的 lint = 下面第 3、4 步。
run_step "npm run lint" npm run lint
# 2) 类型检查：按 frontend/package.json 实际脚本名（typecheck = tsc -b）。
run_step "npm run typecheck" npm run typecheck
# 3) 单独跑时间规则，失败时直接定位到这一层。
run_step "lint-time-usage" node scripts/lint-time-usage.mjs
# 4) 单独跑 UI 规则（图标按钮 aria-label / DialogFooter 文案）。
run_step "lint-ui-standards" node scripts/lint-ui-standards.mjs

echo ""
if [ "$FAIL" -ne 0 ]; then
  echo "前端门禁：有失败项，见上。"
  exit 1
fi
echo "前端门禁：全绿。"
echo "别忘了再跑参数名对拍：python .claude/skills/arena-frontend/scripts/check-wire-names.py"
exit 0
