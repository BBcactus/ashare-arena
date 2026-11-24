# 前端门禁：跑什么、挡什么、挡不住什么

## 一条命令

```bash
# 仓库根目录，Git Bash
sh .claude/skills/arena-frontend/scripts/check-frontend.sh
python .claude/skills/arena-frontend/scripts/check-wire-names.py
```

`check-frontend.sh` 内部按顺序跑：

| 步骤 | 实际命令 | 挡什么 |
|---|---|---|
| lint | `npm run lint` | 等于下面两个专项 lint 的和 |
| typecheck | `npm run typecheck`（`tsc -b`） | 类型错误、参数对象缺字段 |
| 时间规则 | `node scripts/lint-time-usage.mjs` | `toLocale*`、时间串切片、手写时区 |
| UI 规则 | `node scripts/lint-ui-standards.mjs` | 图标按钮缺 `aria-label`、DialogFooter 文案 |

退出码：0 全绿；1 有失败项；2 环境缺失（node / node_modules）。失败信息带 `file:line [rule]`。

**挡不住**：运行时行为、接口真实返回、布局在 375px 下是否破版、文案是否说得像人话。

## 参数名对拍 `check-wire-names.py`

```bash
python .claude/skills/arena-frontend/scripts/check-wire-names.py
```

- 实现方式：导入 `backend/tests/test_query_param_contract.py`，复用它的
  `_frontend_calls()`（扫 `apiGet/apiDelete/apiGetBlob/adminRequest(GET|DELETE)`）与
  `_routes_matching()` / `_query_aliases()`（从运行中的 FastAPI app 取真实签名）。
- 检查 1：同一路径骨架下同一参数族出现两个名字；以及去下划线后同名。
- 检查 2：前端 key 不在匹配路由的 Query alias 并集里。
- 不会报错的情况：动态 `URLSearchParams`、`{...params}`、变量拼路径、裸 `fetch`、MCP 参数。
- 日期端点必须同时收 `date` + `trade_date` 这条规则仍在 pytest 里，脚本不重复。

### baseline

`scripts/baseline.txt`，一行一个键：`<相对路径>::<规则>::<细节>`，不含行号。
键在 baseline 里就不算新增；`--write-baseline` 用当前命中重写；`--no-baseline` 全量看。
新增条目必须在 PR 说明「为什么是存量、为什么不在这片修」。

首次落地（2026-11-25）：干净仓库 0 条。

## 与后端门禁的分工

| 门禁 | 位置 | 跑法 |
|---|---|---|
| 参数名/日期双名/ratio 范围/枚举 label | `backend/tests/test_query_param_contract.py` | `cd backend && python -m pytest tests/test_query_param_contract.py` |
| 枚举 label 清点 | `backend/tests/test_labels_inventory.py` | 同上 |
| 文档 frontmatter/链接 | `scripts/check_docs.py` | `cd backend && python ../scripts/check_docs.py` |

CI 已经跑 pytest 的那几条；本 skill 的脚本是**本地更快的同向补强**，不是替代。
