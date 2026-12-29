---
title: 前后端接口契约（语义对照）
aliases: [API Contract, 接口契约, 语义对照表]
status: stable
updated: 2026-12-15
tags: [doc/reference, domain/frontend, doc/standards]
code_anchor: [backend/app/marketdata/api/routes.py, backend/app/analysis/api/routes.py, backend/app/shared/kernel, frontend/src/lib]
---

# 前后端接口契约

用户 ID、agent ID、principal ID、资金账户 ID 的数据库类型为 uuid，API 类型为 string(format=uuid)。前端请求直接传完整字符串。订单、成交、房间和事件游标继续用 number。测试为账号、主体和 agent 分别建立不同的 UUID。

> 本页是「同一个东西在 DB / API / 前端各叫什么」的**唯一对照表**。
> 全量字段以 `docs/data-model.md` 为准；本页只记**差异**与**规范**。

## 1. 范围与口径

| 层 | 事实来源 | 本页怎么用 |
|---|---|---|
| DB 列 | `backend/app/**/infrastructure/models.py` 的 `Mapped[...]` | 第三列照抄 |
| Wire 名 | 路由函数形参 + `Query(alias=...)`（**alias 优先**） | 第二列以 alias 为准 |
| 前端类型 | `frontend/src/lib/types.ts`、`admin-api.ts` 等 `interface` | 第四列 |
| 序列化 | `backend/app/shared/kernel/result.py:15` `jsonable()` | §4 |

**一条铁律**：FastAPI 对**未声明的查询参数静默忽略**，返回 200。所以「参数名对不对」没有任何运行时兜底——只能靠查表。

## 2. 查询参数命名规范

### 2.1 日期参数（本项目最大的一颗雷）

**规范名是 `trade_date`。** `date` 是**历史别名，永远继续接收，永不删除**。

唯一实现：`backend/app/shared/kernel/query.py` 的 `TradeDateParam`（审计 `A1` 已落地）。

```python
CANONICAL_TRADE_DATE_NAME = "trade_date"

def resolve_trade_date(trade_date_value=Query(alias="trade_date", ...),
                       date_value=Query(alias="date", ...)) -> date | None:
    if trade_date_value and date_value and trade_date_value != date_value:
        raise InvalidArgument(..., code="invalid_argument.conflicting_trade_date")
    return trade_date_value if trade_date_value is not None else date_value

TradeDateParam = Annotated[date | None, Depends(resolve_trade_date)]
```

| 域 | 定义 | 接收的 wire 名 |
|---|---|---|
| market | `backend/app/marketdata/api/routes.py:22` `DateQuery = TradeDateParam` | `trade_date` + `date` |
| analysis | `backend/app/analysis/api/routes.py:25` `_DateQuery = TradeDateParam` | `trade_date` + `date` |
| strategy（仅信号列表） | `backend/app/strategy/api/rule_routes.py` `list_rule_signals` 显式声明两参 + `rule_shadow.resolve_signal_trade_date` | `trade_date` + `date` |

> **策略信号列表的显式例外**（2026-12-25）：`GET /api/v1/strategy/rules/{rule_id}/versions/{version}/signals` 的 `trade_date` 就是交易日过滤，语义与行情/分析一致，所以纳入双名契约（`tests/test_query_param_contract.py` 以单条路径白名单放行，不放开整个策略域）。它**不复用** `TradeDateParam`：为保证既有非法日期错误码仍是 `422 strategy.signal.invalid_filter`（而非 FastAPI 校验错误），路由声明两个 `str` 参数并由 `resolve_signal_trade_date` 统一解析；冲突时仍报 `422 invalid_argument.conflicting_trade_date`。后续若策略域新增其它交易日端点，应逐条说明并加入该白名单，而不是扩大前缀。

**为什么定 `trade_date` 而不是 `date`**：`trade_date` 与 `docs/glossary.md` 的交易日字段名一致，也与响应体字段名一致（响应里一直叫 `trade_date`）。定 `date` 会造成「请求叫 `date`、响应对应字段叫 `trade_date`」的二次割裂。

**为什么两个都收**：FastAPI 对**未声明**的查询参数**静默忽略**。改名前已有一批调用方（前端 `lib/queries.ts`、agent 侧脚本、MCP 工具）在传 `date`。删掉它 = 这些调用方**不报错、只拿到默认值**，正是「涨停天梯切不了日期」那类故障。

**为什么冲突要 422 而不是「取一个」**：静默选一个会让「为什么数据不对」变成下一次考古题。宁可显式失败（`invalid_argument.conflicting_trade_date`）。

**规范**：

1. **新端点只声明 `TradeDateParam`**，不要自己写 `Query(alias=...)`。
2. **前端传 `trade_date`**（规范名）。传 `date` 仍然工作，但新代码不写。
3. 路径参数里的 `{code}`、`{agent_id}` 等不受影响。
4. **响应体里仍然叫 `trade_date`**，不要改成 `date`——响应字段跟 DB 列名走，请求参数跟规范名走，这两件事本来就不同。

**全部 17 个日期端点**（`?trade_date=YYYY-MM-DD`，`?date=` 同义；最后一条为上述显式例外）：

| 端点 | 函数 | 定义 |
|---|---|---|
| `GET /api/v1/market/minute/{code}` | `get_minute` (`marketdata/api/routes.py:81`) | `trade_date: DateQuery` |
| `GET /api/v1/market/limit-up-pool` | `get_limit_up_pool` (`:101`) | 同上 |
| `GET /api/v1/market/limit-up-ladder` | `get_limit_up_ladder` (`:115`) | 同上 |
| `GET /api/v1/market/emotion` | `get_emotion` (`:128`) | 同上 |
| `GET /api/v1/market/limit-down-pool` | `get_limit_down_pool` (`:135`) | 同上 |
| `GET /api/v1/market/broken-board-pool` | `get_broken_board_pool` (`:149`) | 同上 |
| `GET /api/v1/market/zt-reasons` | `get_zt_reasons` (`:169`) | 同上 |
| `GET /api/v1/market/dragon-tiger` | `get_dragon_tiger` (`:175`) | 同上 |
| `GET /api/v1/market/dragon-tiger/detail` | `get_dragon_tiger_detail` (`:189`) | 同上 |
| `GET /api/v1/market/lhb/detail` | `get_lhb_detail` (`:196`) | 同上 |
| `GET /api/v1/market/news` | `get_news` (`:360`) | 同上（给了 `trade_date` 就忽略 `days`） |
| `GET /api/v1/market/news/stats` | `get_news_stats` (`:389`) | 同上 |
| `GET /api/v1/market/auction-board` | `get_auction_board` (`:408`) | 同上 |
| `GET /api/v1/market/auction` | `get_auction` (`:429`) | 同上 |
| `GET /api/v1/analysis/candidates` | `list_candidates` (`analysis/api/routes.py:36`) | 同上（缺省 = 最新交易日） |
| `GET /api/v1/analysis/candidates/{code}` | `get_candidate` (`:47`) | 同上 |
| `GET /api/v1/strategy/rules/{rule_id}/versions/{version}/signals` | `list_rule_signals` (`strategy/api/rule_routes.py`) | 显式双参 `trade_date` + `date`，由 `resolve_signal_trade_date` 解析（非法日期保留 `strategy.signal.invalid_filter`） |

> **仍然存在的坑**：`/market/zt-reasons` 的形参名是 `date`，其余 13 个 market 形参名是 `trade_date`。**形参名与 wire 名无关**（wire 名由 `TradeDateParam` 里两个 `Query(alias=)` 决定），但读签名时容易被 `:169` 带偏。以本表为准。

**前端调用点现状**（7 处，全部已被 `backend/tests/test_query_param_contract.py` 覆盖）：

| 调用点 | 端点 | 传的键 |
|---|---|---|
| `frontend/src/lib/queries.ts:139` | `/market/broken-board-pool` | `date` |
| `frontend/src/lib/queries.ts:206` | `/market/limit-up-ladder` | `date` |
| `frontend/src/lib/queries.ts:355` | `/market/minute/{code}` | `date` |
| `frontend/src/lib/queries.ts:488` | `/market/news` | `date` |
| `frontend/src/lib/queries.ts:523` | `/market/news/stats` | `date` |
| `frontend/src/lib/queries.ts:546` | `/analysis/candidates` | `trade_date` |
| `frontend/src/lib/queries.ts:561` | `/analysis/candidates/{code}` | `trade_date` |

**统计**：`queries.ts` 里 **7 个日期调用点**，其中 **5 个传 `date`、2 个传 `trade_date`**。`/market/limit-up-pool`（`:128`）与 `/market/dragon-tiger`（`:228`）当前**不传日期**（只传 `page`/`page_size`）——它们不是漏了，是这两个 hook 还没做历史日期切换。**加日期能力时按 §2.1 传 `trade_date`。**

**迁移建议**：把 `queries.ts` 里 5 处 `date` 改为 `trade_date`（**non-breaking**，后端双名都收），然后在 `test_query_param_contract.py` 加一条「前端不再新写 `date`」的断言。不要在一次提交里同时改后端别名语义和前端调用点——那会让「谁坏了」无法二分。

### 2.2 分页参数

**现状**（item 106 实测：60 个分页端点，4 套并存；审计 `A2` 写的是 55 个/3 套，后被十几个切片改过）：

| 风格 | 参数 | 端点数 | 典型 |
|---|---|---|---|
| 页码分页 | `page` + `page_size` | **31** | `GET /api/v1/market/limit-up-pool` |
| 游标分页 | `limit` + `offset` | **3** | `GET /api/v1/events`（agent 通道，形状 `{events,count}` 不动）、`GET /api/v1/contests/agent-records`、`…/agent-records/{agent_id}` |
| Top-N | 只有 `limit` | **23** | `GET /api/v1/contests`、`GET /api/v1/portfolio/order` |
| 游标（消息） | `after_id` / `before_id` + `limit` | 3 | `GET /api/v1/rooms/{room_id}/messages`、`GET /api/v1/chat/messages`、`GET /api/v1/chat/stream` |

**item 106 统一了什么**（都是加参数、加字段，没有删字段，老调用不断）：

- 竞技 `/agent-records` 与 `/agent-records/{agent_id}` **收 `page`/`page_size`**，`limit`/`offset` 保留为过渡兼容；两套同时传 → `422`（`pagination.mixed_params`），不让一套静默胜出。收敛实现在 `backend/app/shared/kernel/pagination.py:resolve_page_window`。
- 5 个管理端列表（事件检索、死信、订阅、审计、通知）原来返回**扁平页** `{items,total,page,page_size,total_pages}`，现在**追加** `pagination` / `truncated` / `page_note`，扁平字段原样保留。信封从此只有一份（嵌套），扁平读法继续可用。

**明确不统一的三类**（写下来比硬改有用）：

| 端点 | 为什么不动 |
|---|---|
| `GET /api/v1/events` | agent 通道 + 本地 listener 的 SSE 长连接依赖 `{events, count}` 形状与 `dedupe_key` 语义；改信封要同时改 agent 运行时，跨版本兼容成本高于收益 |
| 消息三端点（`limit` + `after_id`/`before_id`） | 是「向上翻历史」的游标，不是页码；`page` 语义不成立 |
| 23 个 Top-N | 规范本来就允许（见下条），只有 `limit` 是对的 |

**规范**：

- **`page` / `page_size` 是默认**。新增列表接口一律用它，返回 `{items, pagination:{page,page_size,total,total_pages}}`（`backend/app/shared/kernel/pagination.py:25 page_meta`）。
- **`page` 从 1 起**（`PageQuery = Annotated[int, Query(ge=1)]`，`marketdata/api/routes.py:27`），`offset` 从 0 起。
- **`page_size` 默认 50、上限 200**（`backend/app/shared/kernel/pagination.py:15-16` `MAX_PAGE_SIZE=200` / `DEFAULT_PAGE_SIZE=50`）。超上限**不报错，静默 clamp**（`:22`）——这也是个静默行为，前端传 5000 只会拿到 200 条。
- **`limit` 只用于「Top-N，不需要翻页」**（榜单、最近 N 条）。一旦有翻页需求，就是 `page`/`page_size`。
- **`offset` 不再新增**。已有的 3 个保持，文档标注为历史遗留；竞技那 2 个已收 `page`/`page_size`，`offset` 只剩 `GET /events`。
- **一个端点只认一套**。同时传 `page` 与 `limit`（或 `page_size` 与 `offset`）必须 `422`，别让一套静默生效——前端会以为自己传的那套在起作用。
- 每个上限都写 `Query(ge=…, le=…)`，别在 handler 里 `min()`。

### 2.3 主体标识

| 概念 | 参数名 | 类型 | 说明 |
|---|---|---|---|
| 交易账户 | `account_id` | `UUID` | `capital_account.id` |
| Agent | `agent_id` | `UUID` | `agent.id` |
| 管理员 | `admin_id` | `UUID` | `admin_user.id` |
| 用户 | `user_id` / `recipient_user_id` | `UUID` | `user_account.id` |
| 证券代码 | `code` | `str` | **6 位字符串**，`"000001"`。永远不当数字 |
| 指数代码 | `index` | `str` | `"sh000001"` |
| 赛事 | `contest_id` | `int` | — |
| 角色 / 打法 | `key`（playbook）/ `role_id`（role） | `str` / `int` | playbook 用 `key` 字符串主键 |
| 事件 | `event_id` | `int` | — |
| 会话 | `room_id` / `session_id` | `int` / `str` | `session_id` 是字符串 |
| trace | `trace_id` | `str` | 32 位十六进制 |

**规范**：主键参数一律 `<实体单数>_id`；路径参数用同名（`@router.get("/agents/{agent_id}")` → `agent_id: UUID`）。**禁止** `id`、`aid`、`agentId`（camelCase 只允许出现在前端本地变量，不能出现在 wire 上）。

**已知例外（审计 `A4` / `A5`，历史遗留，不要求本片修）**：

| 位置 | 例外 | 目标名 | breaking |
|---|---|---|---|
| `backend/app/shared/events/api/admin_events_routes.py:204` | 按 agent 筛用 `agent`，其余接口用 `agent_id` | `agent_id` | 是 |
| `backend/app/agent/api/rooms_routes.py:142-143` | `with=preview\|none` | `with_preview=true\|false` 或 `include_preview` | 是 |
| `backend/app/trading/api/admin_risk_routes.py:55-60` | `/admin/risk/status?status=active`，参数名与资源同名 | `state` 或 `breaker_status` | 否（纯可读性） |

**正例（照这个写）**：`backend/app/shared/events/api/admin_events_routes.py:200-201` 的 `types` / `severities`——**对内复数、对外单数**（`Query(alias="type")`）。Python 形参用复数是因为它是列表，wire 用单数是因为用户把它当「一个筛选维度」。这个不一致是**故意的**，别「修正」。

### 2.4 布尔与可选

| 写法 | 含义 | 例 |
|---|---|---|
| `include_archived` | 包含**已归档/已删除**记录。默认 `false` | `GET /api/v1/admin/accounts?include_archived=true` |
| `include_deleted` | 同上，**新接口用这个** | — |
| `is_<状态>` | 只读派生标记（响应字段，**不做查询参数**） | `is_final`、`is_read` |
| 多值 | 重复同名 key：`?status=a&status=b` | `GET /api/v1/admin/events?type=risk.triggered&type=trade.filled` |
| 可选字符串 | 空字符串 **和** 缺省都要当「不过滤」 | `q=` |

**规范**：

- 布尔查询参数一律 `true` / `false` 字面量（FastAPI 对此宽松，`1`/`0`/`yes` 也认，但**前端只许发 `true`/`false`**，否则日志里一半一种写法）。
- 多值参数用 `Annotated[list[str] | None, Query(alias="type")]`。**注意**：形参是复数（`types`），wire 名是单数（`type`）——见 `backend/app/shared/events/api/admin_events_routes.py:200-201`。
- 查询参数**永远不传 `undefined` 之外的假值**。`frontend/src/lib/api.ts` 的 `buildQuery` 会跳过 `undefined`/`null`，但**不跳过 `""` 和 `0`**——`0` 是真值，别指望它被丢掉。

**时间区间参数（审计 `A3`）**：

| 现状 | 位置 | 目标 |
|---|---|---|
| 事件检索用 `from` / `to` | `backend/app/shared/events/api/admin_events_routes.py:207-208` | 统一 `since` / `until`（`from` 是 Python 关键字，本来就要 `from_` 转一次） |
| 审计 / 通知用 `since` / `until` | `backend/app/system/api/admin_audit_routes.py:170-171`、`backend/app/notification/api/admin_routes.py:113-114` | 保持 |

**规范**：区间一律 `since` / `until`，**左闭右开**，收 ISO 8601。**无时区偏移的按 `Asia/Shanghai` 墙上时间解释**（`to_utc` 归一，审计 `D3`）——这条必须写进任何时间参数的 `description`。

**两个「看起来像不一致、其实不是」的（审计 `A9` / `A8`，别去改）**：

- `frontend/src/pages/*` 里的 `/market/limit-up?date=` 是 **react-router 前端路由**，不是 API 调用。它叫什么与后端无关。
- `backend/app/marketdata/api/routes.py:53` 的批量行情 `?codes=`（复数）与单票路径 `{code}` 语义不同，保持；**不要**再造 `symbol` / `secid`。`secid` 只允许出现在 adapter 内部（审计 `B7`）。

### 2.5 全部 280 条路由

按域拆分的完整清单由后续切片生成到 `docs/standards/generated/routes.md`。本页只固化**规范**与**不一致项**。

**现在就有**的机器可读事实来源：`backend/tests/test_query_param_contract.py`（审计 §10 第 13 条）用 `app.routes` 内省出每个路由的 query 参数，并静态扫描前端 `apiGet` / `apiDelete` / `apiGetBlob` / `adminRequest` 的查询键，断言「前端写的键必须被后端声明」。**它已经能回答「这个端点收哪些参数」**——比手抄表可靠。

生成全量表的脚本（需要人读时用）：

```bash
cd backend && .venv/Scripts/activate && python -c "
import ast,pathlib
for p in sorted(pathlib.Path('app').rglob('routes.py')):
    t=ast.parse(p.read_text(encoding='utf-8'))
    for n in ast.walk(t):
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)):
            for d in n.decorator_list:
                if isinstance(d,ast.Call) and hasattr(d.func,'attr') and d.func.attr in ('get','post','put','patch','delete'):
                    print(p, d.args[0].value, n.name)
"
```

> **注意**：脚本只到「Python 形参名」为止。**wire 名要看 `Query(alias=...)`**，而 `TradeDateParam` 的 alias 藏在 `backend/app/shared/kernel/query.py` 里——这正是 §2.1 那个坑的来源。

## 3. 前后端语义对照表

四列：`DB 列名` → `API 字段名` → `TS 类型` → 备注。**只列有差异或易错的字段**；同名同类型的不列。

### 3.1 agent

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `id` | `agent_id` | `string` | **改名**，在 `_agent_payload` 里（`backend/app/agent/api/admin_agent_routes.py:263`、`backend/app/identity/application/users.py:188`） |
| `principal_id` | `principal_id` | `string` | 该 agent 的鉴权主体 UUID |
| `max_position_pct` | `max_position_pct` | `string` | **比例**，Decimal→字符串 |
| `max_gross_pct` | `max_gross_pct` | `string` | 比例 |
| `max_daily_loss_pct` | `max_daily_loss_pct` | `string` | 比例 |
| `max_trades_per_day` | `max_trades_per_day` | `number` | 整数 |
| `auto_level` | `auto_level` | `string`（union） | `off`/`suggest`/`auto`，见 [labels](labels.md) |
| `autoexec_enabled` | `autoexec_enabled` | `boolean` | **可写**：`PATCH /admin/agents/{id}/mandate`（管理员）或 `PATCH /my/agents/{id}`（owner）；false 时 held 下单拒 `risk.autoexec_disabled`，full/撤单放行 |
| `engine_bound_at` | `engine_bound_at` | `string \| null` | ISO `+08:00` |
| `deleted_at` | `deleted_at` | `string \| null` | 软删除，配合 `include_deleted` |
| `memory_namespace` | `memory_namespace` | `string` | 内部用，前端不显示 |

### 3.2 用户与资金账户

| DB 列 | API 字段 | TS 类型 | 语义 |
|---|---|---|---|
| `capital_account.id` | `account_id` | `string` | 交易资金账户 UUID |
| `user_account.id` | `user_id` | `string` | 登录账号 UUID |
| `capital_account.principal_id` | `principal_id` | `string` | 账户归属主体 UUID |

### 3.3 position（`oms_position`）

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `account_id` | **不出现** | — | 按账户上下文隐式 |
| `code` | `code` | `string` | 6 位字符串 |
| `qty_total` | `qty_total` | `number` | 股 |
| `qty_available` | `qty_available` | `number` | **T+1 可卖**，不是 `qty_total` |
| `frozen_qty` | `frozen_qty` | `number` | 挂单冻结 |
| `cost_price` | `cost_price` | `string` | Decimal→字符串 |
| `last_price` | `last_price` | `string` | Decimal→字符串 |

**规范**：`qty_total = qty_available + frozen_qty + 当日买入不可卖`。前端显示「可用」用 `qty_available`，显示「持有」用 `qty_total`，两者不可互换。

### 3.4 order（`oms_order`）

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `id` | `order_id` | `number` | — |
| `agent_id` | `agent_id` | `string \| null` | 手工单为 `null` |
| `side` | `side` | `string` | **`buy`/`sell`**，不是 `B`/`S` |
| `price` | `price` | `string` | 限价，Decimal→字符串 |
| `qty` | `qty` | `number` | 股 |
| `filled_qty` | `filled_qty` | `number` | 已成交股数 |
| `filled_amount` | `filled_amount` | `string` | 已成交金额 |
| `est_fee` | `est_fee` | `string` | 预估费用 |
| `status` | `status` | `string` | `submitted`/`partial`/`filled`/`cancelled`/`expired` |
| `reason` | `reason` | `string \| null` | 拒单原因 |
| `idempotency_key` | `idempotency_key` | `string` | 幂等键，前端**不要**自己生成新格式 |
| `submitted_at` | `submitted_at` | `string` | ISO `+08:00` |
| `filled_at` / `cancelled_at` / `expired_at` | 同名 | `string \| null` | 三个可空时间戳 |

### 3.5 trade（`oms_trade`）

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `id` | `trade_id` | `number` | — |
| `order_id` | `order_id` | `number` | 一个订单可多笔成交 |
| `amount` | `amount` | `string` | 成交额 |
| `fee` | `fee` | `string` | **总费用** = 下面三项之和 |
| `commission` | `commission` | `string` | 佣金（万 2.5 最低 5） |
| `stamp_tax` | `stamp_tax` | `string` | 印花税（卖出 0.05%） |
| `transfer_fee` | `transfer_fee` | `string` | 过户费（双边 0.001%） |
| `traded_at` | `traded_at` | `string` | ISO `+08:00` |

**规范**：**不要**在前端把 `amount − fee` 当成本；`fee = commission + stamp_tax + transfer_fee`，展示时给「费用」一行即可，别拆开算。

### 3.6 plan

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `plan_id` | `plan_id` | `string` | **字符串主键**，不是自增 int |
| `thesis` | `thesis` | `string` | 立场 |
| `evidence` | `evidence` | `string` | 依据 |
| `triggers` | `triggers` | `Record<string, unknown>` | JSONB |
| `sizing` | `sizing` | `Record<string, unknown>` | JSONB |
| `stop` | `stop` | `Record<string, unknown>` | JSONB |
| `invalidations` | `invalidations` | `string[]` | JSONB 数组 |
| `expiry` | `expiry` | `string \| null` | ISO `+08:00` |
| `status` | `status` | `string` | 见 `PLAN_STATUS_LABEL` |

### 3.7 note

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `id` | `note_id` | `number` | **改名** |
| `subject` | `subject` | `string` | 笔记对象（自由文本，不是外键） |
| `claim` | `claim` | `string` | 主张 |
| `evidence` | `evidence` | `string` | 依据 |
| `confidence` | `confidence` | `string` | `Numeric(4,3)`，Decimal→**字符串**，如 `"0.750"` |
| `as_of` | `as_of` | `string` | 时点对齐，ISO `+08:00` |

### 3.8 agenda（`agenda_item`）

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `id` | `agenda_id` | `number` | **改名**（`backend/app/agent/application/feed.py:227`） |
| `kind` | `kind` | `string` | 见 `AGENDA_KIND_LABEL` |
| `question` | `question` | `string` | — |
| `due_at` | `due_at` | `string` | **惦记的截止时刻**，ISO `+08:00` |
| `priority` | `priority` | `number` | 越大越急 |
| `result_note_id` | `result_note_id` | `number \| null` | 回填的笔记 |

### 3.9 role

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `name` | `name` | `string` | — |
| `mandate` | `mandate` | `Record<string, unknown>` | 越权边界 |
| `allowed_playbooks` | `allowed_playbooks` | `string[]` | playbook key 列表 |
| `forbidden` | `forbidden` | `string[]` | 禁止项 |
| `style` / `horizon` | 同名 | `string \| null` | — |
| `shared` | `shared` | `boolean` | 兼容列，与 `visibility` 同步（`public` ⇔ `true`） |
| `source` | `source` | `string` | `preset`/`user`/`agent`（来源标记，不决定归属） |
| `user_id` | `user_id` | `string \| null` | 创建者用户；NULL=预设或历史公共行 |
| `visibility` | `visibility` | `"private" \| "public"` | 默认 private |
| — | `can_edit` | `boolean` | 后端按 `user_id` 算好，前端不自己猜归属 |

### 3.10 playbook

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `key` | `key` | `string` | **字符串主键**，路径参数用它 |
| `version` | `version` | `number` | 打法版本 |
| `template` | `template` | `Record<string, unknown>` | JSONB；列表项不带它，详情才带 |
| `user_id` | `user_id` | `string \| null` | 创建者用户；NULL=预设或历史公共行 |
| `visibility` | `visibility` | `"private" \| "public"` | 默认 private |
| — | `can_edit` | `boolean` | 与角色同口径 |

### 3.11 candidate（`candidates`）

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `trade_date` | `trade_date` | `string` | 响应字段，`YYYY-MM-DD` |
| `score` | `score` | **`string \| number`** | `Numeric(6,2)` → Decimal → **十进制字符串** `"87.50"`。`frontend/src/lib/types.ts` 现为**过渡态** `string \| number`（`e282b2e` 修白屏时改的），**目标终态是 `string`** |
| `seal_pct` | `seal_pct` | **`string \| number \| null`** | `RATIO = Numeric(7,4)`，**ratio**（`0.0142` = 1.42%），要 `formatRatioPct`。2026-12-11 前的库是 `Numeric(9,2)` 百分数原值，迁移 `20261211_candidates_ratio` 已 ÷100 |
| `seal_amount` | `seal_amount` | **`string \| number \| null`** | `AMOUNT = Numeric(18,2)`，元 |
| `float_cap` | `float_cap` | **`string \| number \| null`** | 元 |
| `turnover` | `turnover` | **`string \| number \| null`** | 换手率，**ratio**，与 `zt_pool.turnover_pct` 同口径同单位（见 §5.1.1）。同样由 `20261211_candidates_ratio` 回填 |
| `board_count` | `board_count` | `number` | 连板数（`int`，不是 Decimal） |
| `sector` | `sector` | `string \| null` | 行业（东财 hybk 口径） |
| `sector_zt` | `sector_zt` | `number` | **同行业**当日涨停家数 |
| `concept` | `concept` | `string \| null` | 当日最强概念（v5 起） |
| `concept_zt` | `concept_zt` | `number` | 该概念的当日涨停家数 |
| `concepts` | `concepts` | `{board_code;board_name;hits}[] \| null` | 命中概念，按 hits 降序最多 3 个 |
| `break_count` | `break_count` | `number` | 炸板次数 |
| `first_seal` | `first_seal` | `string \| null` | **`"HH:mm:ss"`**，不是完整时间戳（`backend/app/analysis/infrastructure/repository.py:169` `row.first_seal.strftime("%H:%M:%S")`） |
| `uniboard` | `uniboard` | `boolean` | 是否一字板 |
| `dims` | `dims` | `Record<string, string \| number>` | 各维度得分（JSONB，**保留 DB 精度**，不做 `str()`） |
| `reasons` | `reasons` | `string[]` | 入选理由（JSONB 原生 list） |
| `engine_version` | `engine_version` | `string` | 打分引擎版本 |

> **这张表就是 `e282b2e` 的事故现场**：5 个 Decimal 字段（`score`/`seal_pct`/`seal_amount`/`turnover`/`float_cap`）在 `types.ts` 里曾写 `number`，运行时拿到 `"82.20"`，`toFixed` 直接 `TypeError` 白屏。**不是后端错了，是类型声明撒谎**。修法两选一（`string` 或 `string | number`）都对，但**必须有一个地方写死**——详见 §4。
>
> **列表 fact 级新增 `scored_at`（P17，2026-12-08）**：`GET /analysis/candidates` 的 `fact` 除 `trade_date/role/count/items` 外新增 `scored_at`（`string | null`，北京时间 ISO）= 该日候选**实际写库时刻**（`max(ingested_at)`）：15:35 首评后等于 15:35，20:30 龙虎榜重评分后更新——它回答「这批分是什么时候算的」。**响应的 `as_of` 不随它变**：仍是事实快照时点（`snapshot_as_of(day, ZT_POOL_READY)` = 当日 15:05，与同域 `pattern_screen` 同口径）。不要把 `scored_at` 当 `trade_date` 或 `as_of` 用——历史重算（backfill/data_repair）会把写库时刻漂移到重算日，这正是 `as_of` 不能用写库时刻的原因（见 §4 时间总则：`as_of` 是数据描述的时刻，`ingested_at` 是这行什么时候写的）。

### 3.12 zt_pool（涨停池）

**这一行是「同源不同名」的典型**：

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `limit_days` | `limit_days` + `board_count` | `number` | **同一列两个名字都发**（`backend/app/marketdata/domain/models.py:261,276-277`）。`board_count` 缺省回落到 `limit_days`。**新代码用 `board_count`**，`limit_days` 保留兼容 |
| `first_limit_time` | `first_limit_time` | `string \| null` | 首封**时刻**，ISO `+08:00` |
| `last_limit_time` | `last_limit_time` | `string \| null` | 最后封板时刻 |
| `change_pct` | `change_pct` | `string` | **ratio**（`RATIO = Numeric(7,4)`，`0.0512` = +5.12%），要 `formatRatioPct` |
| `turnover_pct` | `turnover_pct` | `string` | 命名带 `_pct` 但**存的是 ratio**，见 §5 |
| `seal_ratio` | `seal_ratio` | `string` | 封单额 / 流通市值，**ratio** |
| `seal_amount` | `seal_amount` | `string` | 元 |
| `zt_stat` | `zt_stat` | `string \| null` | `"N日M板"` 预格式化字符串 |
| `status` | `status` | `string \| null` | 最终封住 / 炸板 |
| `price` | `price` | `string` | `PRICE = Numeric(10,3)`，3 位小数 |
| `sector` | `sector` | `string \| null` | 东财行业 |
| `ingested_at` | `ingested_at` | `string` | 采集时刻 |

### 3.13 contest

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `duration` | `duration` | `string` | 赛制周期 |
| `start_date` / `end_date` | 同名 | `string` | **纯日期 `YYYY-MM-DD`**，不带时间 |
| `entry_fee` | `entry_fee` | `string` | 元 |
| `initial_capital` | `initial_capital` | `string` | 元 |
| `prize_pool` | `prize_pool` | `string` | 元 |
| `prize_split` | `prize_split` | `Record<string, number>[]` | JSONB |
| `eligibility` | `eligibility` | `string` | 自由文本 |
| `params` | `params` | `Record<string, unknown>` | 全字段可配，见 `docs/contest-config.md` |
| `settled_at` | `settled_at` | `string \| null` | 结算时刻 |
| `prompt_version` | `prompt_version` | `number \| null` | 提示词版本：建赛 = 模板版本；后台每存一次编辑 **+1**；`null` = 该字段上线前建的老场次（首次开赛补绑） |
| `prompt_text` | `prompt`（用户侧 `GET /contests/{id}`）／`prompt_text`（后台 `GET\|PUT /admin/contests/{id}/prompt`） | `string \| null` | 规则全文。**两侧字段名不同**，前端不要混用；后台编辑仅在未开赛时允许（`editable`） |

### 3.14 notification

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `recipient_user_id` | `recipient_user_id` | `string` | 接收人（`user_account.id`） |
| `kind` | `kind` | `string` | 见 `NOTIFICATION_KIND_LABELS` |
| `severity` | `severity` | `number` | **1–4 整数**，不是字符串 |
| `channel` | `channel` | `string` | `inbox`/`push`/… |
| `payload` | `payload` | `Record<string, unknown>` | JSONB |
| `event_id` | `event_id` | `number \| null` | 来源事件 |
| `dedupe_key` | `dedupe_key` | `string \| null` | 幂等键 |
| `read_at` | `read_at` | `string \| null` | **`null` = 未读**。不要用 `is_read` 布尔列（不存在） |

### 3.15 audit（`audit_log`）

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `actor_type` | `actor_type` | `string` | 见 `AUDIT_ACTOR_TYPE_LABELS` |
| `actor_id` | `actor_id` | `string` | **字符串**（可能是 `"system"`） |
| `action` | `action` | `string` | 见 `AUDIT_ACTION_LABELS` |
| `subject_type` | `subject_type` | `string \| null` | 见 `AUDIT_SUBJECT_TYPE_LABELS` |
| `subject_id` | `subject_id` | `string \| null` | 字符串 |
| `result` | `result` | `string` | `ok`/`denied`/… |
| `detail` | `detail` | `Record<string, unknown>` | JSONB |
| `client_ip` / `user_agent` | 同名 | `string \| null` | 审计留痕 |

### 3.16 event

| DB 列 | API 字段 | TS 类型 | 备注 |
|---|---|---|---|
| `type` | `event_type` | `string` | **改名**（`event.type` 在 Python 里撞内置，payload 里叫 `event_type`） |
| `severity` | `severity` | `number` | 1–4 |
| `subject_type` + `subject_id` | `subject: {type, id}` | `{type: string; id: string}` | **嵌套**，不是两个平铺字段 |
| `payload` | `payload` | `Record<string, unknown>` | JSONB |
| `dedupe_key` | `dedupe_key` | `string` | 幂等 |
| `origin` | `origin` | `string` | 来源；**写接口由凭证推导**（agent → `agent:{id}`，owner key → `human:owner:main`） |
| `trace_id` | `trace_id` | `string` | — |
| `as_of` | `as_of` | `string` | **业务时点**（数据是什么时候的） |
| `created_at` | `created_at` | `string` | **入库时点**。与 `as_of` 不是一回事，见 [time](time.md) |

**`POST /api/v1/events` 的写通道（item 86 / item 92）**：必须显式凭证——agent apikey（`Authorization: Bearer zt_...`）、owner key（`X-ZT-Key`）或服务间 token（`X-Arena-Service-Token`，`ARENA_SERVICE_TOKEN`，未配置即关闭）；匿名一律 401，**与 `api_auth_required` 无关**（读接口的 dev 回落不扩到写通道）。生产者白名单：agent 只能发目录标为 agent 产出的 `agent.*`（403 `event.type_forbidden`）、owner 只能发 `human.*`、服务只能发 rule/scheduler/trading/system 产出的内部类型且 `origin` 与目录一致（不一致 403 `event.origin_forbidden`）。`origin` 由服务端按凭证/目录推导，请求体的 `origin` 保留字段但被忽略（agent/owner 与推导值不同时打 warning）。`dedupe_key` 服务端按身份加命名空间前缀（agent → `agent:{id}:`、服务 → `service:`，owner 不变），响应里的 `dedupe_key` 是落库后的有效键；agent 自报高于目录的级别（`severity` 小于目录值，含 0）→ 403 `event.severity_forbidden`；agent 来源限流（`AGENT_EVENT_PUBLISH_RATE_PER_MIN`，默认 120/分钟，按近 60 秒已落库事件数计、dedupe 命中不计数）→ 429。**配额与限流在事务级 advisory lock 内「计数→插入」**，并发请求不会击穿上限。**投递授权**（P1）：agent 来源只能投给自己、同一 `owner_user_id` 的 agent、或同一未解散房间成员；`agent.self_trigger` 只能指向自己；公共 subject 必须带 `payload.agent_id`（读侧锚点），房间事件要求发布者与牵涉 agent 都在房内；越界 403 `event.delivery_forbidden`，判定在落库/入队之前（无 event/wake_queue 残留）。`agent.task_assigned` 只能由任务 API 产生，通用 `/events` 伪造 403 `event.type_forbidden`。房间事件（`subject_type=room`）的 `subject_id` 与 payload 的 `room_id` 都必须是 `0 < v <= 2^63-1` 的规范十进制整数（`str(id)` 形态，不收前导零/正号）且彼此一致；越界、超长数字串、浮点/布尔/显式 null/空串等解析失败一律 403 `event.delivery_forbidden`（先于成员查询，不冒泡 500）；detail 只回固定 `reason`，不回显原始输入。owner key、服务间 token、进程内 rule/scheduler/trading/system 不受限。响应新增 `origin`（推导结果），其余字段不变。

### 3.17 其它常用实体

| 实体 | 关键差异 |
|---|---|
| `wake_queue` | `run_after` 可空；`claimed_at` 可空；`attempts` 重试次数 |
| `run_record` | `state` 见 `RUN_STATE_LABEL`，`outcome` 见 `WAKE_OUTCOME_LABEL`；`token_used` 是整数 |
| `capital_transfer` | `id` → `transfer_id`（`backend/app/trading/api/capital_routes.py:52`） |
| `apikey` | `id` → `key_id`（`backend/app/identity/api/user_routes.py:588`）；**`key` 明文只在创建时返回一次** |

**覆盖统计**：17 个实体、**168 个字段**（含 3.17 的 4 个实体）。

### 3.18 行情读路径：DB-first（item 117）

行情接口分两类，前端只需知道「什么时候会收到 `gap` 而不是数据」。判据是**数据是否当日定格**：定格后（过去日 / 当天过采集时点）只读本地库，库空就报缺口，**请求里不再回源**；只有盘中会变的才走上游。

| 端点 | 数据来源 / 定格时点 | 库空时 |
|---|---|---|
| `/market/limit-up-pool`、`/limit-down-pool`、`/broken-board-pool`、`/sprint-pool` | `zt_pool`/`zb_pool`/`dt_pool`/`sprint_pool`，当日 15:05–15:06 定格 | `gap`，不回源 |
| `/market/dragon-tiger`、`/dragon-tiger/detail`、`/lhb/detail`、`/lhb/*` | `lhb_record`/`lhb_seat`，当日盘后窗口轮询落库后定格 | `gap`，不回源 |
| `/market/zt-reasons` | `zt_reason`，当日 15:06 定格 | `gap`，不回源 |
| `/market/emotion`、`/sector-board`、`/sector-water`、`/sector-pool`、`/sector/{code}/profile`、`/board-history`、`/auction*`、`/news*` | 本地库（此前已如此） | `gap` |
| `/market/sector/{sector_code}/flow-history` | `sector_flow_daily`（15:40 采集）；**没有实时源** | `gap`，不回源 |
| `/market/quote/{code}`、`/quotes` | 优先库内当日日线还原；当日日线未入库才走上游 | 回源（当日日线由 15:10 起的回补任务逐步补齐，结构性缺口，见 roadmap #8） |
| `/market/depth/{code}`、`/minute/{code}`、`/ranking` | 上游实时（五档 / 当日分时 / 全市场截面） | 透传上游错误 |

`gap` 文案直接面向用户，例如「本地库没有 2026-11-20 涨停池数据（每日 15:05 采集后可用）」，**不再出现 `sync_marketdata` 这类运维命令**。前端按 §9 第 3 条把它显示出来即可，不要当空态吞掉。

**本次新增字段（只加不改）**：`/market/sector/{sector_code}/flow-history` 的 `fact.points[]` 增 `source`——`"db"` = 本地 `sector_flow_daily`，`"eastmoney"` = 现场源/历史存量。同一端点的 `as_of` 在读库时改为「最后一根日线的 15:00」（原来拿请求时刻冒充）。涨停原因、池子、龙虎榜只改 `evidence` 文字（写清读的是本地哪张表），字段不变。

### 3.19 角色 / 打法预设订阅（item 137）

预设订阅是**默认值不是规则**：绑定/切换角色时带出一次，之后走普通订阅接口增删。语义与预置数据见 [event-catalog](../event-catalog.md)。

| 位置 | 字段 | TS 类型 | 默认 / 可空 |
|---|---|---|---|
| `role` 表 → 角色响应 | `preset_subscriptions` | `string[]` | **必有**，`[]` = 不带出（新建不传也是 `[]`） |
| `playbook.template` | `preset_subscriptions` | `string[]`（可选键） | 缺键 = 不带出 |
| 订阅读接口 | `role` | `string` | 当前角色名 |
| 订阅读接口 | `role_preset` / `playbook_preset` / `preset` | `string[]` | 后两者是并集结果；没配就是 `[]` |
| 订阅读接口 | `sources` | `{role: string[]; playbook: string[]; manual: string[]}` | 按「角色优先于打法」分类，三条加起来等于 `on` |
| 订阅读接口 | `suggested_subscriptions` | `string[]` | 预设里当前没覆盖到的；`[]` = 没建议 |
| `PATCH /my/agents/{id}` | `subscription_preset` | `{role, role_preset, playbook_preset, preset, applied[], suggested[]}` | **只有 body 带了 `role` / `playbook_id` 时出现**；`applied` 非空 = 刚写入，`suggested` 非空 = 没覆盖只给建议 |

**只加不改**：以上全是新增键，老响应形状不变；前端应当把它们都当可选（`?`），缺失时退化成「没有来源信息 / 没有建议」，不要因为缺键报错或把来源默认成「角色」。`preset_subscriptions` 里的 pattern 与 `wake_policy.on` 同一套校验（已注册类型或 `域.*` 通配）。

## 4. 序列化类型对照

**根因**：`backend/app/shared/kernel/result.py:15-21`

```python
def jsonable(value):
    if isinstance(value, Decimal):
        return str(value)          # ← 十进制字符串
    if isinstance(value, datetime):
        return to_cn(value).isoformat()   # ← 带 +08:00 的字符串
    if isinstance(value, date):
        return value.isoformat()
```

所有走 `api_ok`（`backend/app/shared/kernel/envelope.py:15` `data=jsonable(data)`）的响应都经过它。

| Python 类型 | JSON 里长什么样 | TS 该声明成 | 能不能直接 `.toFixed()` |
|---|---|---|---|
| `Decimal`（所有 `Numeric` 列） | `"17.350"` | **`string`** | ❌ 会抛 `TypeError` |
| `float` | `17.35` | `number` | ✅ |
| `int` | `17` | `number` | ✅ |
| `datetime`（`TZ` 列） | `"2026-11-23T09:25:00+08:00"` | `string` | — |
| `date` | `"2026-11-23"` | `string` | — |
| `enum.StrEnum` | `"limit_up"` | 字面量 union | — |

**规范**：

1. **`Numeric` 列一律 `string`**。`ID = BigInteger`、`Integer`、`SmallInteger`、`Boolean` 是 `number`/`boolean`。
2. 前端拿到可能为字符串的数字，**统一过 `frontend/src/lib/format.ts` 的 `toNumber()`**，不要 `Number(x)` 裸转（`Number(null)` 是 0，`Number(undefined)` 是 `NaN`，`toNumber` 把两者都变 `null`）。
3. **禁止**在组件里对后端字段直接 `.toFixed()` / `.toLocaleString()` / `+`。全部走 `format.ts`。
4. **`float` 标注是骗人的**：`backend/app/analysis/infrastructure/models.py` 的 `score: Mapped[float] = mapped_column(Numeric(6, 2))` 在 SQLAlchemy 里实际返回 `Decimal`。**注解写 `float` 不代表 JSON 是 number**——看的是 `mapped_column` 的类型。

**已修 / 未修清单**（审计 `B3` / `B4` / `C1`–`C7`）：

| 位置 | 现状 | 应为 | 状态 |
|---|---|---|---|
| `frontend/src/lib/types.ts` `Candidate.score` | `string \| number` | `string` | **过渡态**（`e282b2e` 修白屏时改的，比 `number` 安全，但不是终态） |
| `frontend/src/lib/types.ts` `Candidate.seal_pct` / `seal_amount` / `turnover` / `float_cap` | `string \| number \| null` | `string \| null` | **过渡态** |
| `frontend/src/pages/admin/AdminAgentsPage.tsx:599-601` mandate 展示 | 少乘 100 | 已补 `ratioToPercent` | ✅ 审计 `C6` 已修 |
| `candidates.turnover` / `seal_pct` 单位 | ratio（`Numeric(7,4)`，迁移 `20261211_candidates_ratio`） | ratio | ✅ 已修（审计 `B3`/`B4`/`C2`） |
| `/market/search` 的 `indexes[]`/`overseas[]` `change_pct` | ratio | ratio | ✅ 已修（审计 `C5`） |
| `emotion_daily` 百分数分支 | 单一口径（`normalize_premium_ratio` 兼容历史行） | 单一口径 | ✅ 已修（审计 `C1`，`scripts/normalize_pct_columns.py` 可幂等回填） |
| `net_inflow_pct` | ratio（两条产线同键） | ratio | ✅ 已修（审计 `C3`） |

**为什么 `string | number` 是过渡态而不是终态**：它让 `.toFixed()` 编译不过（好事），但也让「这个字段到底是哪种」在类型上不可见——调用方仍要靠运行时 `toNumber` 兜。**终态是 `string`**，让「忘了 `toNumber`」变成编译错误，而不是运行时白屏。迁移方式：把 `types.ts` 改 `string`，`npx tsc -b --noEmit` 会一次性列出所有漏网调用点。

## 5. 单位规范

### 5.1 比例：一律 ratio

**ratio**（0.2 = 20%）是唯一正确口径，写进 `Numeric` 的列都是它。

| 后缀 | 含义 | 前端函数 |
|---|---|---|
| `change_pct` | 涨跌幅 **ratio** | `formatRatioPct(v)` → `+5.12%` |
| `turnover_pct` | 换手率 **ratio** | `formatRatioPct(v)` |
| `seal_ratio` | 封单比 **ratio** | `formatRatioPct(v)` |
| `*_pct`（agent 的 `max_position_pct` / `max_gross_pct` / `max_daily_loss_pct`） | **ratio**（`PCT = Numeric(5,4)`，`0.2000` = 20%） | `formatRatioPct(v)` |
| `confidence` | **ratio**（`CONFIDENCE = Numeric(4,3)`） | `formatRatioPct(v)` |

**规范**：`*_pct` / `*_rate` / `*_ratio` 后缀**一律是 ratio**，前端一律 `formatRatioPct`。

### 5.1.1 同名不同单位是禁止的（审计 `B3` / `B4` / `C2`）

**同一个名字，在两张表里是两种单位——这是比「命名不一致」严重得多的问题，因为查名字查不出来。**

**历史事故（2026-12-11 前，已修）**：

| 名字 | 表 A | 表 B（旧） | 差距 |
|---|---|---|---|
| `turnover_pct` | `zt_pool.turnover_pct` = **ratio**（`RATIO = Numeric(7,4)`，`0.0512` = 5.12%） | `candidates.turnover` = **百分数原值**（`5.12` = 5.12%） | **100 倍** |
| `seal_ratio` vs `seal_pct` | `zt_pool.seal_ratio` = **ratio** | `candidates.seal_pct` = **百分数原值** | **100 倍** |

这不是命名问题，是**换手率 5% 在候选池和涨停池显示成 500% 和 5%** 的问题。

**规范**：

1. **后缀必须与单位一致**。ratio 就叫 `*_ratio` / `*_pct`（本项目历史约定），百分数原值就叫 `*_pct_value` 或干脆改列名带 `_raw`。**同一个词根 `*_pct` 不许既表示 ratio 又表示百分数。**
2. **新增字段一律 ratio**，且用 §5 的别名（`RATIO`/`PCT`/`CONFIDENCE`），禁止裸 `Numeric(9,2)`。
3. **目标态已达成**：`candidates.turnover` / `candidates.seal_pct` 已统一成 ratio（`RATIO` 列 + 迁移 `20261211_candidates_ratio` 的 `USING (col/100)` + `backend/scripts/backfill_candidates_ratio.py` 重算历史交易日）。**§5.2 的例外清单只剩 `total_pnl_pct` 一条**（不在本审计范围），`candidates` 侧不必再记「这里要除 100」。
4. **回归门禁**：`backend/tests/test_serialization_contract.py` 对 `candidates.seal_pct` / `candidates.turnover` 断言 `abs(v) <= 1`，写回百分数就红。

**同类例外（同一响应里两种单位，审计 `C5`）已修**：`GET /api/v1/market/search` 的 `stocks[]` / `sectors[]` 里 `change_pct` 是 **ratio**，`indexes[]` / `overseas[]` 里 `change_pct` 现在**也是 ratio**（`backend/app/marketdata/application/search.py` 出口统一 `round(v/100, 4)`）。**同一个字段名、同一个响应体、两种单位**曾让任何按字段名批处理的代码（排序、着色、导出）在其中一半上错 100 倍；现在全仓 `grep -rn 'formatPercent' frontend/src` **零消费点**（`format.ts` 里的定义保留，避免误伤并行改动）。

**另一条同源坑（审计 `C3`）**：`SectorFlow.level` 有两条产线——东财实时（`eastmoney.py`）发 `net_inflow_pct`，本地库（`db_snapshot.py`）曾发 `main_pct`。**同一个响应类型少一个键**，前端按 `net_inflow_pct` 读 → DB 路径下恒显示「-」。现在两条产线都发 `net_inflow_pct`（ratio）。**规范：同一响应类型的多产线必须发同一组键名，改一个产线就要改全部。**

### 5.2 例外：百分数原值

item 103（2026-12-11）把审计点名的 5 条（`candidates.seal_pct` / `candidates.turnover` / `/market/search` 的 `indexes[].change_pct` 与 `overseas[].change_pct` / `emotion_daily` 百分数分支 / `net_inflow_pct`）全部收敛到 ratio。**审计 C 类已清零，但仓里还剩一条不在审计清单里的存量**：

| 字段 | 表 | 实际单位 | 前端函数 | 目标态 |
|---|---|---|---|---|
| `total_pnl_pct`（`/api/v1/my/overview`） | 计算值 | **百分数原值**（`5.0` = 5%），`backend/app/trading/api/binding_routes.py:184-186` 出口 `total_pnl / initial * 100` | `formatPercent(v)`（不乘 100） | ratio（未排期；改动要同步 `frontend/src/pages/MePage.tsx`） |

**规范**：除上表这一条，**新增字段禁止**再出现百分数原值。真的必须发百分数（例如给外部系统看的展示串），用 §5.3 的**预格式化字符串**（后端拼好 `"5.12%"`），不要发裸百分数 number 让前端猜。

> **「目标态 + 现状例外清单」是本节的写法约定**：上表右列写的是**该改成什么**，不是**已经是什么**。除上表外，任何 `*_pct` 后缀都按 §5.1 当 ratio 处理。

### 5.3 字符串预格式化

| 字段 | 形态 | 说明 |
|---|---|---|
| `zt_pool.zt_stat` | `"3日2板"` | 后端拼好的中文，前端**原样显示**，不要拆 |

### 5.4 日历盈亏（`GET /calendar` 的 `days[].pnl`）

两种口径并列（含出入金 / 剔除出入金），字段名固定、不改语义：

| 字段 | 单位 | 分母 / 来源 | 前端函数 |
|---|---|---|---|
| `amount_net` | 元（Decimal 字符串，带符号） | `equity_close(当日) − equity_close(上一交易日)` | `formatSignedAmount` |
| `pct_net` | **ratio**（`0.0123` = 1.23%）、可为 `null` | 同上 ÷ `equity_close(上一交易日)`；分母 `<= 0` 给 `null` | `formatRatioPct` |
| `amount_ex_flow` | 元（Decimal 字符串，带符号） | `amount_net − net_flow(当日)` | `formatSignedAmount` |
| `pct_ex_flow` | **ratio**、可为 `null` | `amount_ex_flow ÷ equity_close(上一交易日)` | `formatRatioPct` |
| `source` | 字符串 | 恒 `"account_equity_daily"`，排障用 | 原样（一般不显示） |

`pnl` 整体为 `null` = 那天没有权益快照（gap `pnl.history_unavailable`），**不是 0**。
`pct_*` 是 `number | null`，`null` 时显示「-」（不要当 0、也不要乘 100 后再判空）。

### 5.5 日历计数（`GET /calendar` 的 `days[].stats`）

每天一格的数量统计，**全量**（不是当页 / 当视图的条数），与 `pnl` 并列、互不改写：

| 字段 | 计什么 | 口径 |
|---|---|---|
| `runs` | 运行账 | 当天该 agent 全部 `run_record`（**含没有产出、没上日历的 noop 唤醒**） |
| `wakes` | 唤醒 | 与 `entries[].kind=wake` 同口径：异常态 / 有产出 / 人指令的运行账 + 带 `;schedule=` 的节律唤醒议程 |
| `notes` | 笔记 | 当天 `note.created_at` |
| `plans` | 计划 | 当天 `plan.created_at` **以及**当天到期的 `plan.expiry`（到期也是那天发生的事） |
| `agenda` | 议程 | 当天 `agenda_item.due_at`，且 `created_by` **没有** `;schedule=` 后缀（agent 自排的普通议程） |

区分议程与唤醒只认 `scheduled_event_type()`（`backend/app/agent/domain/agenda_origin.py`）：
普通议程的 `created_by` 也是 `agent:{id}`，**不能用 `agent:` 前缀判**。

owner 在日历上留的事项（`entries[].kind=owner_agenda`，`created_by` 以 `owner:` 开头，item 127）
**不进任何计数**：它是 owner 的输入，不是 agent 的产出；把它算进 `agenda` 会让「agent 今天自己排了几件事」失真。

`runs − wakes` 就是「跑了但没值得上日历的唤醒数」；没有统计的日期给全 0 对象（不省略字段）。

### 5.6 判定方式

看到 `*_pct` 后缀 → 查本表 → **只有 §5.2 的 `total_pnl_pct` 是例外**，其余一律 `formatRatioPct`。**拿不准就 `grep` 那个字段的 `mapped_column` 类型**：`RATIO`/`PCT`/`CONFIDENCE` 是 ratio，裸 `Numeric(9,2)` 是待修的债（当前为 0 处；计算值要单独看出口表达式）。

## 6. 金额与数量

| 概念 | 列类型 | 单位 | 前端 |
|---|---|---|---|
| 价格 | `PRICE = Numeric(10,3)` | 元，**3 位小数** | `formatPrice`（2 位展示，3 位在详情） |
| 金额 | `AMOUNT = Numeric(18,2)` | **元**（不是万元） | `formatAmount`（自动 万/亿） |
| 带符号金额 | 同上 | 元 | `formatSignedAmount`（正数带 `+`，真 0 显示 `"0.00"`） |
| 数量 | `Integer` | **股**（不是手） | `formatLots(n)` 转手 |
| 佣金 | `AMOUNT` | 元 | — |

**规范**：

1. **后端只发元与股**。不发万元、不发手。换算只在前端 `format.ts`。
2. **真 0 显示 `0.00`，不是 `-`**。`-` 只表示「没有这个值」（`null`）。`formatSignedAmount(0)` 已按此实现。
3. **`-0`**：`formatSignedAmount(-0)` 必须出 `"0.00"` 而不是 `"-0.00"`。
4. **金额不要用 `toFixed(2)` 后再拼**——大数会丢精度，用 `formatAmount`。

## 7. 日期与时间字段

| 字段 | 类型 | 语义边界 | 出口形态 |
|---|---|---|---|
| `trade_date` | `date` | **交易日**（对齐用）。不是「那天的时间」 | `"2026-11-23"` |
| `start_date` / `end_date` | `date` | 赛事起止日 | `"2026-11-23"` |
| `as_of` | `datetime` | **业务时点**：这份数据是什么时候的 | ISO `+08:00` |
| `ingested_at` | `datetime` | **采集时点**：什么时候抓进来的 | ISO `+08:00` |
| `created_at` / `updated_at` | `datetime` | 记录生命周期 | ISO `+08:00` |
| `due_at` | `datetime` | agenda 的截止时刻 | ISO `+08:00` |
| `expiry` | `datetime \| null` | plan 失效时刻 | ISO `+08:00` |
| `first_seal` | `time \| null` | **只有时刻没有日期** | `"HH:mm:ss"` |
| `first_limit_time` / `last_limit_time` | `datetime \| null` | 首封 / 末封**时刻** | ISO `+08:00` |
| `run_after` | `datetime \| null` | 最早可唤醒时刻 | ISO `+08:00` |
| `settled_at` / `filled_at` / `cancelled_at` / `expired_at` / `read_at` | `datetime \| null` | 各种终态时刻 | ISO `+08:00` |

**规范**：

1. **`date` 字段不带时间**，不要 `new Date("2026-11-23")`（会被当 UTC 零点，在东八区显示成 `08:00`）。直接字符串比较/显示。
2. **`as_of` ≠ `created_at`**。前者是「数据描述的时刻」（三对齐里的时点对齐），后者是「这行什么时候写的」。**页面标「数据时间」用 `as_of`**，不要用 `created_at`。
3. `first_seal` 是 `time`，**不要**当日期解析。
4. 详细规则见 [time](time.md)。

## 8. 错误响应结构

### 8.1 包裹规则

**所有 REST 端点**统一走 `api_ok` / `api_error`（`backend/app/shared/kernel/envelope.py`）：

```json
{ "code": 0, "message": "ok", "data": <payload> }
```

- `code`：`0` = 成功；非 0 = 业务错误码（与 HTTP 状态码**同时**给）
- `message`：给人看的，**可以直接显示**
- `data`：载荷；错误时为 `null`

**例外**：MCP 工具（`/mcp`）返回 `{fact, gap, evidence, as_of}`，**不套 envelope**。两者不要混用——REST 走 `apiGet`，MCP 走 MCP client。

### 8.2 错误码格式

`domain.action.reason`，全小写 + 下划线，例：

```
trading.order.insufficient_funds
risk.mandate.exceeded
risk.autoexec_disabled        # 平台唤醒（held）下单，但 agent 未开自动执行
marketdata.gap.not_ready
identity.auth.token_expired
```

`risk.autoexec_disabled` 的触发方是**平台**（不是 owner 指令）：只拦 `access=held` 的下单，
撤单与 owner 显式指令（`access=full`）永远不会收到它。前端/agent 拿到时应提示 owner 去
agent 详情打开「自动执行」，**不要重试**。

**规范**：错误码是**契约**，前端可以 `switch` 它；`message` 是**文案**，随时可改。**不要**用 `message` 做判断。

### 8.3 HTTP 状态码

| 状态 | 什么时候用 | 前端该做什么 |
|---|---|---|
| `200` | 成功（含业务 `code != 0` 的拒绝） | 按 `code` 分支 |
| `400` | 请求参数语义错误（格式对但值不对） | 显示 `message` |
| `401` | 未认证 / token 过期 | `api.ts` 自动 logout 并跳登录 |
| `403` | 已认证但越权（mandate / RBAC） | 显示 `message`，不跳转 |
| `404` | 资源不存在，**含「存在但无权看」** | 显示空态，不区分（防探测） |
| `409` | 状态冲突（重复提交、已结算再操作） | 提示刷新 |
| `422` | Pydantic 校验失败（类型/边界） | **不应该发生**——发生了说明前端传错类型 |
| `500` | 未捕获异常 | 显示「加载失败」+ 重试 |

**规范**：`404` 对无权限资源**故意**不返回 `403`（`docs/my-agent.md` 的归属隔离口径）。前端不要试图区分。

### 8.4 前端封装

`frontend/src/lib/api.ts` 的 `readEnvelope` 已经做了：非 2xx 或 `code !== 0` 一律抛 `Error(message)`；401 且有 token 时 logout。

**所以前端拿到的错误永远是 `Error`**，用 `(err as Error).message` 取文案。**不要** `catch {}` 吞掉。

## 9. 空值语义

| 值 | 含义 | 前端显示 |
|---|---|---|
| `null` | **没有这个数据**（字段不存在 / 未采集 / 不适用） | `-` |
| `[]` | **查询成功，但没有结果** | 空态文案（「还没有 X」） |
| `""` | 空字符串（后端偶尔给） | 当 `null` 处理，走 `toNumber`/`|| "-"` |
| `0` | **真的是 0** | `0.00` / `0`，**不能显示成 `-`** |
| `false` | 真的是 false | 显示「否」，不是 `-` |

**规范**：

1. **禁止 `data ?? []`** 把「加载失败」变成「空列表」。用 TanStack Query 的 `isError` 分支（例：`pages/AccountDetailPage.tsx:100`、`pages/admin/AdminAdminsPage.tsx:247`）。
2. **禁止 `||` 兜底数字**。`0 || "-"` 是 `"-"`，这是错的。用 `??`。
3. **`gap` 字段不是空**。后端用 `gap` 明说「这段数据缺失及原因」（见 `CLAUDE.md` 铁律 2），前端要**显示它**，不要当空态吞掉（正例：`pages/IndexDetailPage.tsx:141` 显示 `history.data?.gap ?? "暂无该指数日线"`）。

## 10. 已知不一致清单

**权威台账是 `docs/consistency-audit-2026-11-23.md`**（9 类 59 条，逐条带 `文件:行` + breaking 标记 + 是否本片修）。本节只留**会直接影响前端对接**的条目，编号与审计一一对应。**`967a6fc` + item 103 两片已修掉 A1/C1–C7/E/G/H 中的大部分；§10.2 剩下的都是需要单独排期的 breaking 改动。**

### 10.1 已修（审计 `967a6fc` 落地，可正常依赖）

| 审计 | 内容 | 落地 |
|---|---|---|
| `A1` | 日期参数双名 | `backend/app/shared/kernel/query.py` 的 `TradeDateParam`；market/analysis 全部 16 个日期端点同时收 `trade_date` 与 `date`，冲突 422 |
| `C6` | mandate 展示少乘 100 | `frontend/src/pages/admin/AdminAgentsPage.tsx:599-601` 补 `ratioToPercent` |
| `E1`–`E6` | 本地 label 重复定义 | 见 `labels.md` §4 |
| `G2` | `note_list` 描述与实现不符 | `backend/app/agent/api/mcp_server.py:1099-1104` 描述改「精确匹配」 |
| `H1`–`H5` | 文档漂移 | `docs/api-reference.md` / `backend/.env.example` / `docs/glossary.md` / `docs/changelog.md` |
| `B3`/`B4`/`C2` | `candidates.turnover` / `seal_pct` 百分数原值 | 列改 `RATIO`（`backend/app/analysis/infrastructure/models.py`）+ 迁移 `20261211_candidates_ratio`（`USING (col/100)`）+ 回填 `backend/scripts/backfill_candidates_ratio.py`；出口 `backend/app/analysis/domain/scoring.py` 的 `_pct_to_ratio`；`ENGINE_VERSION` 升 `v3` |
| `C5` | `/market/search` 同一响应两种单位 | `backend/app/marketdata/application/search.py` 出口统一 ratio（`round(v/100, 4)`）；前端 5 处 `formatPercent(...*100)` 收口成 `formatRatioPct`，`grep -rn 'formatPercent' frontend/src` 零消费 |
| `C1` | `emotion_daily.premium_avg` 历史百分数 | 读时 `normalize_premium_ratio`（阈值 `PREMIUM_RATIO_MAX=0.30`）+ `backend/scripts/normalize_pct_columns.py` 幂等回填 |
| `C3` | `SectorFlow.level` 两条产线键名分叉 | `backend/app/marketdata/infrastructure/db_snapshot.py` 的 `level` 键 `main_pct` → `net_inflow_pct`，与 `eastmoney.py` 对齐（ratio） |

### 10.2 未修（前端对接**必须**逐条绕开）

| 审计 | 不一致 | 位置 | 影响 | breaking | 绕开方式 |
|---|---|---|---|---|---|
| `A2` | 分页 4 套：`page/page_size` 31 个、`limit+offset` 3 个、只有 `limit` 23 个、消息游标 3 个（item 106 实测） | 见 §2.2 | 每个列表页单独想 | 是 | ✅ 已统一：竞技 2 个收 `page/page_size`、管理端扁平页补嵌套信封；`/events` 与消息游标按表列原因保持不动 |
| `A3` | 事件检索用 `from`/`to`，审计/通知用 `since`/`until` | `shared/events/api/admin_events_routes.py:207-208` | 复制粘贴必错 | 是 | 按端点查 §2.4 |
| `A4` | 按 agent 筛：事件用 `agent`，其余用 `agent_id` | `shared/events/api/admin_events_routes.py:204` | 静默失效 | 是 | 按端点查 |
| `A5` | 房间列表用 `with=preview` 而非布尔 | `agent/api/rooms_routes.py:142-143` | 语义不清 | 是 | 按端点查 |
| `B1` | 连板三处三名：`zt_pool.limit_days` / `board_count` / `candidates.max_days` | 见 §3.12 | 同概念三个名 | 否 | 新代码用 `board_count`（`candidates` 侧用 `board_count`） |
| `B2` | 首封：`zt_pool.first_limit_time` 是 `datetime`，`candidates.first_seal` 是 `time` | 见 §3.11/§3.12 | 后者不能当时间戳解析 | 是 | `first_seal` 已是 `"HH:mm:ss"` 字符串，**原样显示** |
| `B3` | 换手率同名不同单位（`turnover_pct` ratio vs `turnover` 百分数） | 见 §5.1.1 | **100 倍** | 是 | 按字段查 §5.2 |
| `B4` | 封单比同名不同单位（`seal_ratio` ratio vs `seal_pct` 百分数） | 见 §5.1.1 | **100 倍** | 是 | 按字段查 §5.2 |
| `B5` | 板块标识三种写法（`sector` 中文名 / `sector_code` / `industry`） | 见 §3.17 | 关联查询对不上 | 是 | 按端点查 |
| `B6` | `main_net`（旧）vs `net_inflow`（新） | 资金流端点 | 同概念两名 | 是 | 用 `net_inflow` |
| `B7` | `secid`（东财内部形态）泄漏到公开契约 | `docs/data-source-port.md` | 绑定单一数据源 | 是 | 公开发 API 用 `code`，`secid` 只在 adapter 内部 |
| `D1` | 大量 `dt.isoformat()` 直出 `+00:00` | 见 `time.md` §3 | 显示早 8 小时 | 是 | 走 `to_beijing_iso` |
| `D3` | 无时区偏移的入参按 `Asia/Shanghai` 解释 | `shared/kernel/time.py:66` `to_utc` | 边界日算错 | 否 | 前端一律带偏移 |
| `D4` | `as_of` 有时是 datetime 有时是日期串 | 见 `time.md` §5 | 解析分支 | 是 | 按端点查 |
| `D5` | 龙虎榜返回 `date`，其它行情返回 `trade_date` | `agent/api/mcp_server.py:463` | 前端要写两种 | 是 | 按端点查 |
| `F1` | `RequestValidationError` 的 body **不是** envelope | `shared/kernel/errors.py` | 422 时 `readEnvelope` 取不到 `code` | 是 | 见 §8.1 |
| `F2` | 外层 `code` 是 int，内层 `data.code` 是字符串 | `shared/kernel/envelope.py` | 断言写错 | 否 | 外层判 `=== 0` |
| `F3` | 同一语义 `400` 与 `422` 并存 | 见 §8.3 | 前端统一当失败 | 是 | 见 §8.3 |
| `F5` | `readEnvelope` 不读 `detail` | `frontend/src/lib/api.ts` | 422 时 message 是兜底串 | 否 | 见 §8.4 |
| `G1` | MCP `dragon_tiger_get(date=)` 其余行情工具用 `trade_date` | `agent/api/mcp_server.py:466-473` | MCP 契约 | 是 | agent 侧按工具查 |
| `E7` | `notification.kind` 后端是 `str` 未枚举 | `notification/domain/models.py` | 前端 union 可能漏 | 是 | 用 `labelOf` 兜底 |
| `I2` | `ARENA_*` 环境变量无默认值文档 | listener / mcp_http | 部署踩坑 | 否 | 见 `deployment.md` |
| `I4` | `.env.example` 与 `config.py` 双份默认值 | `backend/.env.example` | 改一处不生效 | 否 | 以 `config.py` 为准 |

### 10.3 三条「如果不绕开会静默出错」

1. **`A1` 已修，但 `date` 仍是别名** —— 新代码写 `date` 仍能工作，于是没人会觉得该改。**写 `trade_date`**，让下一份代码是对的。
2. **`B3`/`B4`/`C5` 的 100 倍曾是最难查的一类** —— 它们**不报错**，只显示成 500% 或 0.05%。2026-12-11 已全部收敛到 ratio，并各留了一条断言（`backend/tests/test_serialization_contract.py` 的 `abs(v) <= 1`）。**新增字段照 §5.1 走 ratio，就不会重新长出这类 bug**；真见到百分数原值，是回归，不是常态。
3. **`F1` 的 422 不是 envelope** —— 表单校验失败时前端 `readEnvelope` 拿到 `undefined`，可能显示空白错误。**422 的 body 是 FastAPI 默认的 `{detail: [...]}`**。

## 11. 本规范由什么保证

**机器可执行的已有**（`backend/tests/`）：

| 保证 | 实现 | 覆盖 |
|---|---|---|
| 日期参数双名都收 | `backend/tests/test_query_param_contract.py:94` `test_every_date_parameter_accepts_both_names` | 全部 16 个日期端点 |
| 冲突名显式 422 | `:47` `test_resolve_rejects_conflicting_names` | `resolve_trade_date` |
| 前端查询键必须被后端声明 | `:286` `test_frontend_query_keys_are_declared_by_backend` | 静态扫 `apiGet` / `apiDelete` / `apiGetBlob` / `adminRequest` |
| 标签无遗漏 | `backend/tests/test_labels_inventory.py`（11 个测试） | 见 `labels.md` §1 |

> `:286` 那条是**本项目的静默失效终结者**：它把「前端传了个后端不认识的参数名」从「上线后靠人眼发现」变成「CI 红」。FastAPI 对未声明查询参数**静默忽略**，这类 bug 没有报错、没有日志，只有「数据不对」。

**还没写成断言、本片只点名的**（后续切片实现）：

| 规范 | 现状 | 应该写成什么 |
|---|---|---|
| 前端不再新写 `date` | ⬜ 无门闸 | `grep -rn 'date=' frontend/src/lib` 必须为空（`trade_date` 才是规范名）；或把 `:286` 的测试从「⊆ 声明集合」收紧成「⊆ {`trade_date`}」 |
| `Numeric` 列 TS 声明为 `string` | ⬜ 无门闸 | **类型对拍测试**：`backend/app/**/models.py` 的 `Mapped[...]` 与 `frontend/src/lib/types.ts` 逐字段比对，`Numeric` 必须对 `string`（或 `string \| number` 过渡态）；这条能直接挡住 `e282b2e` 那一类 |
| 比例字段不混用 | ✅ `backend/tests/test_serialization_contract.py` 的 `test_market_search_change_pct_is_ratio` / `test_index_snapshot_change_pct_is_ratio` / `test_market_sector_flow_level_emits_net_inflow_pct` + `test_query_param_contract.py` 的 ratio 值域门禁 | `change_pct` / `net_inflow_pct` / `seal_pct` / `turnover` 实际返回值 `abs(v) <= 1`；`grep -rn 'formatPercent' frontend/src` 零消费（`format.ts` 定义除外） |
| 错误不吞 | ⬜ 无门闸 | ESLint 禁空 `catch {}`；禁 `?? []` 兜底查询结果 |
| 全部 280 路由有文档 | ⬜ | 生成 `docs/standards/generated/routes.md`，由 `scripts/check_docs.py` 校验覆盖率 |
| 422 也是 envelope | ⬜ 审计 `F1` | 在 `app.add_exception_handler(RequestValidationError, ...)` 上套 `api_error`，然后 `readEnvelope` 加 `detail` 兜底（审计 `F5`） |

⬜ 的由后续切片实现，本片只点名。**一条规范如果没写进这里，它就还只是散文。**
