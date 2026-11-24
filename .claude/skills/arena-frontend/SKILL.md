---
name: arena-frontend
description: 在 ashare-arena 改前端时使用：页面/组件、查询参数、表单、分页、单位与时间展示。触发词：前端、页面、组件、queries.ts、apiGet、查询参数、分页、page_size、ratio、比例、时间显示、labels、shadcn、表单。
---

# arena-frontend

前端只负责展示与调用，**口径不在这里定义**。参数名、单位、时间、标签的事实来源是
`docs/standards/`；本 skill 只告诉你该读哪一节、跑哪条门禁。

## 什么时候用

- 改 `frontend/src/**` 下的页面、组件、`lib/queries.ts`、`lib/api.ts`
- 新增或修改 `/api` 调用、查询参数、筛选条件
- 分页、「加载更多」、表格/列表
- 金额、数量、比例、时间的展示
- 表单与提交按钮

不适用：纯后端改动 → `arena-backend`；纯布局与文案设计 → `arena-ui-design`。

## 必读顺序

| 先读 | 什么时候必须读 | 不读会怎样 |
|---|---|---|
| `docs/standards/api-contract.md` §2 §4 §5 | 动请求参数或展示数值 | 参数名错了 HTTP 200 静默用默认值 |
| `docs/standards/time.md` §4–§6 | 展示任何时间 | 差 8 小时或格式不一 |
| `docs/standards/labels.md` §3 §5 | 展示枚举/状态 | 页面出现裸 code |
| `docs/standards/ui-components.md` | 新建/修改组件、空态、确认框 | 裸写样式、文案说明书化 |
| `docs/standards/frontend-integration-checklist.md` | 提 PR 前 | 漏项 |
| `frontend/CLAUDE.md` §0–§5 | 每次 | 违反组件/布局铁律 |
| `docs/frontend-pages.md` | 新页面、改布局 | 5 栏与移动端结构跑偏 |

需要按任务找文档时看 `reference/00-index.md`；门禁细节看 `reference/gates.md`。

## 五条静默错误（不会报错，只会错）

| 现象 | 后果 | 正确做法 |
|---|---|---|
| 查询参数名与后端不一致（`page_no` vs `page`） | FastAPI 忽略未声明参数，永远第 1 页 | 逐字对齐 §2；跑 `check-wire-names.py` |
| 把 `Decimal` 字段当 `number` 运算 | 字符串拼接或 NaN，白屏 | TS 类型写 `string`，用 `format.ts` |
| ratio 当百分数（后端 0.2 前端显示 0.2%） | 差 100 倍 | ratio 乘 100 再带 `%`；`*_pct` 已是百分数 |
| 时间不走 `time.ts` | 差 8h / 格式不一 | 只用 `formatBeijingTime` 等出口 |
| 枚举裸 code 上屏 | 用户看到 `submitted` | `labelOf()`，见 labels.md |

## 仓库已有的门禁（先复用，别重写）

- `frontend/scripts/lint-time-usage.mjs`：禁 `toLocale*`、时间串 `.slice(11,16)`、`toISOString().slice(0,10)`。
- `frontend/scripts/lint-ui-standards.mjs`：`<Button size="icon">` 必须有 `aria-label`；`DialogFooter` 内不许「新建/添加/新增」。
- `backend/tests/test_labels_inventory.py`：11 项，枚举必须有前端 label、label 必须被页面引用。
- `backend/app/shared/kernel/pagination.py`：`resolve_page_window` 混传 `page` 与 `limit/offset` 抛 422（`pagination.mixed_params`）；`page_fact` 输出 `pagination/count/truncated/complete/page_note`，前端据此决定「加载更多」还是「已全部加载」，不要自己猜 `items.length < page_size`。
- `backend/tests/test_query_param_contract.py`：前端查询键必须在后端 Query alias 并集里；日期端点必须同时收 `date` 与 `trade_date`；`*_pct/*_rate` 必须在 [-1,1]；每个后端枚举值必须有前端 label。
- `scripts/check_docs.py`：文档 frontmatter/链接/术语漂移。

## 工作流

1. 读上表对应章节 + 相邻实现（先看 `lib/queries.ts` 同领域写法）。
2. 数据请求改 `lib/queries.ts` 的 hook，**不在页面里手写 fetch**；参数对象用 snake_case。
3. 组件用 `components/ui/`；表格/空态/错误态用 `components/market/data-state.tsx` 三件套。
4. 单位、时间、标签分别走 `lib/format.ts`、`lib/time.ts`、`lib/labels.ts`。
5. 跑 `sh .claude/skills/arena-frontend/scripts/check-frontend.sh`。
6. 跑 `python .claude/skills/arena-frontend/scripts/check-wire-names.py`。
7. 按 `frontend-integration-checklist.md` 最后过一遍。

## 本 skill 的脚本

### `scripts/check-frontend.sh`

一条命令依次跑 `npm run lint`、`npm run typecheck`（`tsc -b`）、两个专项 lint。
缺 `node_modules` 或 node 时退出 2；任一失败退出 1。Windows 用 Git Bash 跑。

### `scripts/check-wire-names.py`

对拍前端查询参数名与后端 FastAPI 签名，**复用** `backend/tests/test_query_param_contract.py`
的扫描器与路由内省（`_frontend_calls` / `_routes_matching` / `_query_aliases`），不另写 TS 解析。

查两类：

1. 同一路径骨架下同一参数族出现两个名字（`page` 族：`page/page_no/pageNum/...`；
   `trade_date` 族：`trade_date/date`；另含 `page_size/keyword/agent_id/...`），
   以及去下划线后同名（`page_size` vs `pageSize`）。
2. 前端 key 不在匹配路由的 Query alias 并集里（含 `TradeDateParam` 等依赖注入的 alias）。

```bash
python .claude/skills/arena-frontend/scripts/check-wire-names.py
python .../check-wire-names.py --no-baseline      # 全量看
python .../check-wire-names.py --write-baseline   # 收敛存量
python .../check-wire-names.py --scan-dir /tmp/x  # 自测注入，不动业务代码
```

退出码：0 无新增；1 有新增；2 环境缺失（找不到后端依赖）。当前解释器缺 fastapi 时脚本会用
`ARENA_PYTHON`、本 worktree `backend/.venv`、或 `git worktree list` 里的主 checkout venv 重跑自己。

**覆盖范围（不夸大）**：

- 只扫 `apiGet / apiDelete / apiGetBlob / adminRequest(GET|DELETE)` 的调用。
- 只认第二参数的对象字面量键、路径模板里的 `?key=` 字面量；`${}` 归一成 `${}`。
- 不看 `URLSearchParams`、`{...params}` 展开、由变量拼出的路径、裸 `fetch`、MCP 工具参数。
- 日期双名是否「同时存在」由 `test_query_param_contract.py` 的 pytest 负责，本脚本不做。
- baseline 键不含行号：文件被重排不会误报，但也无法区分同文件多处同类问题。当前 0 条。

## 常见错误

| 写法 | 为什么错 | 改成 |
|---|---|---|
| `apiGet("/market/kline", { date })` | 应优先规范名 | `trade_date`（`date` 只是永续别名） |
| `page_no: 2` / `pagesize` | 后端不认，静默第 1 页 | `page` / `page_size` |
| `limit: 20` 当分页 | `limit` 只表示 Top-N | `page_size` |
| `value.toFixed(2)%` | ratio 未乘 100 | `formatRatio(value)` |
| `new Date(s).toLocaleString()` | 时区与格式失控 | `formatBeijingTime(s)` |
| `data?.items ?? []` | 吞掉错误 | 三件套 + `isError` |
| 页面里 `<button>` | 裸元素 | `components/ui/button` |

## 自检

- [ ] 请求参数名逐字对齐 `api-contract.md` §2，日期用 `trade_date`
- [ ] 分页只用 `page/page_size`，`truncated/page_note` 驱动「加载更多」
- [ ] 数值字段按 `string` 处理，ratio 已乘 100
- [ ] 时间只从 `lib/time.ts` 出口出
- [ ] 枚举走 `labelOf`
- [ ] `check-frontend.sh` 与 `check-wire-names.py` 都绿（或新增已进 baseline 并说明）
