---
title: MCP 工具瘦身方案（item 274 调研）
aliases: [mcp-tools-consolidation, 工具瘦身, 工具合并, 工具失败分析, tool consolidation]
status: draft
updated: 2026-11-27
tags: [domain/agent, doc/design, doc/research, doc/mcp]
code_anchor: [backend/app/agent/api/mcp_server.py, backend/app/agent/api/mcp_arguments.py, backend/app/agent/domain/tool_capabilities.py, backend/app/shared/kernel/query.py, backend/app/identity/application/skill_package.py, backend/tests/test_mcp_tools_inventory.py, backend/tests/prompt_golden.json, docs/tool-descriptions.md, docs/mcp-tools.md, docs/design/wake-cost-and-dynamic-prompt.md]
---

# MCP 工具瘦身方案（item 274 调研）

> owner 2026-11-27 立项：工具马上到 100 个，要梳理「哪些能合并、哪些加参数就够、说明怎么改」，
> 因为**工具调用失败**会拖慢响应、误导 agent 判断、还多烧 token。
>
> 本篇是调研 + 方案，**不改代码**。所有数字都有来源：真实调用日志（4 天、961 次 arena 调用）、
> `mcp_server.py` 静态盘点、以及 item 267 的实测口径。

## 0. 结论先行

1. **先修失败，再合并工具。** 35 次失败里 32 次（91%）发生在**参数层**——参数名靠猜（13）、
   调用时 schema 根本没进上下文（13）、必填参数记不住（6）。这些改别名/改签名/改描述就能消灭，
   一个工具都不用并。
2. **该合并的是「同形族」，不是「同域大合并」。** 只有 9 组工具是参数与返回同构、描述互相重复的
   真·重复（池 4 个、龙虎榜 2 个、候选 2 个、账户 2 个、委托/成交 2 个、风控 2 个、任务动作 3 个、
   标的资料 2 个、K线/分时 2 个），并完 **89 → 75**。
3. **工具总数的最大杠杆不在合并，在可见性。** 89 个工具里 4 天有 **36 个零调用、40 个连 schema
   都没被加载过**，Top20 覆盖 82% 的调用。按「工作阶段」分层（哪些工具属于 owner 配置面、
   agent 默认不该看见）比合并省得多，且零改名成本。
4. **「合并省 token」这个动机基本不成立**：item 267 实测挂满 89 个工具只多 195 token（Claude Code
   用 ToolSearch 按需加载）。合并的收益是**缩小选择面、去掉重复信息、少一轮重试**，token 是搭头
   （估 5–8%）。
5. 明确不做的三件事：不做万能工具（`market_get(action=...)`）、不把读工具和写工具合成一个
   （权限语义与审计轨迹会变糊）、不为数字好看删掉低频高风险工具（`order_place` 4 天 0 调用 ≠ 可删）。

## 1. 调研方法与口径

| 维度 | 做法 | 覆盖 |
|---|---|---|
| 真实调用 | `agent_conversation_events.kind='tool_call'/'tool_result'`，`COPY TO STDOUT (FORMAT csv)` 导出 1734 行 | 2026-11-21 23:36 → 11-27 18:41，3 个 agent |
| 静态盘点 | AST 解析 `backend/app/agent/api/mcp_server.py`：89 个 `@server.tool` 的名字/参数/描述长度/上游路由 | 89/89 |
| 说明质量 | 机械四段检查（何时用 / 参数 / 返回 / 失败后）+ 长度区间 | 89/89 |
| 改名影响面 | 全仓正则统计工具名在代码/文档/测试里的引用 | 25 个候选工具 |
| token 口径 | 引用 item 267 实测（`docs/design/wake-cost-and-dynamic-prompt.md` §2.6） | 全量 |

**口径与 caveat（先说不确定性）**：

- 窗口只有 4 天，活跃 agent 1–3 个，其中主力是**夜间复盘型**（不交易）。所以「零调用」只能说明
  「这 4 天没人用」，**不能推「该删」**。本方案里所有「合并/删除」的理由都不依赖零调用，只把它当
  佐证。
- `isError` 只标**本地参数拦截**与 pydantic 校验失败；业务 4xx（风控拒单、数据缺失）走 `gap`，
  `isError=false`。所以 3.6% 是「调用机制失败率」，不是「业务失败率」。业务 gap 单列在 §5.3。
- 「一次失败」在账单上的真实代价 = 一次白跑的模型往返 + 一次重试。按 item 267 的单次迭代成本
  $0.13–0.28 粗算，35 次失败 ≈ **$5–10/4 天**；比钱更贵的是**时延和误导**（agent 拿不到数据会改结论）。

## 2. 工具盘点（89 个）

### 2.1 分组规模与使用

| 域 | 工具数 | 4 天调用 | 零调用 | 说明评级（A/B/C） |
|---|---|---|---|---|
| 交易（账户/持仓/委托/风控） | 10 | 81 | 4（order_place/order_cancel/account_list/ledger_get） | 4/5/1 |
| 行情 | 15 | 237 | 2（limit_up_ladder_get/sprint_pool_get） | 5/8/2 |
| 行情补全 | 7 | 32 | 2（ranking_get/sector_pool_get） | 6/1/0 |
| 打板细节 | 3 | 17 | 1（resolve_code_get） | 2/1/0 |
| 分析（议程/计划/自选/候选） | 11 | 202 | 1（candidate_get） | 5/2/4 |
| 自省（桌面/笔记） | 4 | 171 | 0 | 2/2/0 |
| 唤醒 | 7 | 165 | 2（event_create/room_noop） | 2/4/1 |
| 比赛 | 7 | 0 | 7 | 1/5/1 |
| 策略（角色/打法） | 12 | 16 | 6 | 12/0/0 |
| 任务板 | 5 | 1 | 4 | 5/0/0 |
| 产出 | 3 | 0 | 3 | 2/1/0 |
| 资金池 | 3 | 0 | 3 | 0/2/1 |
| 会话 | 1 | 0 | 1 | 1/0/0 |
| 身份 | 1 | 39 | 0 | 0/1/0 |
| **合计** | **89** | **961** | **36** | **47/32/10** |

> 评级规则（机械可复现）：**A** = 描述里同时有「何时用/参数/返回/失败后」四段且 150–600 字符；
> **B** = 缺 1 段或长度越界；**C** = 缺 ≥2 段。C 级 10 个：`order_place`、`quote_get`、`kline_get`、
> `watch_cancel`、`plan_update`、`agenda_add`、`plan_create`、`wake_done`、`contest_get`、`capital_allocate`。

### 2.2 全量盘点（参数 / 描述长度 / 评级 / 4 天调用与失败）

失败列 = 该工具在窗口内的失败次数；括号里是失败类别（A1 未知参数 / A2 缺必填 / A4 调用时 schema 未加载）。

#### 交易（10）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `account_query` | account_id? | 343 | B | 27 | — |
| `position_query` | account_id? | 281 | B | 23 | — |
| `order_query` | order_id?, account_id? | 339 | A | 13 | — |
| `risk_status_get` | — | 145 | B | 13 | — |
| `trade_query` | account_id? | 265 | B | 3 | — |
| `risk_breakers_get` | status?, limit? | 267 | A | 2 | — |
| `order_place` | code, side, price, qty, reason≤200, confirmed?, account_id? | 301 | C | 0 | — |
| `order_cancel` | order_id, account_id? | 245 | B | 0 | — |
| `account_list` | — | 280 | A | 0 | — |
| `ledger_get` | limit? | 216 | A | 0 | — |

#### 行情（15）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `quote_get` | code | 450+ | C | 79 | 2（A1 `symbols`/`codes`、A4） |
| `kline_get` | code, period=1d, count=100, adjust=qfq | 281 | C | 75 | 3（A1 `limit`×3、A4×2；另 `period="day"` 422） |
| `sector_flow_get` | kind, page, page_size | 1057 | B | 21 | 2（A1 `days`/`limit`） |
| `minute_get` | code, trade_date? | 439 | B | 14 | — |
| `news_get` | limit, page | 473 | B | 11 | 2（A1 `page_size`、`code`） |
| `emotion_get` | trade_date? | 302 | A | 11 | — |
| `limit_up_pool_get` | trade_date?, page, page_size | 415 | B | 10 | 2（A1 `limit`×2、`is_final`） |
| `auction_get` | trade_date?, limit, page, page_size? | 447 | A | 4 | 2（A4×2，agent 传 `code`） |
| `sector_water_get` | kind, limit | 480 | A | 4 | — |
| `broken_board_pool_get` | trade_date?, page, page_size | 357 | B | 3 | — |
| `lhb_seats_get` | trade_date?, code? | 292 | A | 3 | — |
| `overseas_get` | symbols? | 481 | A | 1 | — |
| `dragon_tiger_get` | trade_date? | 367 | B | 1 | — |
| `limit_up_ladder_get` | trade_date? | 223 | B | 0 | — |
| `sprint_pool_get` | page, page_size | 376 | B | 0 | — |

#### 行情补全（7）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `sector_board_get` | kind, q?, sort, page, page_size | 495 | A | 15 | — |
| `index_snapshot_get` | — | 441 | B | 13 | — |
| `limit_down_pool_get` | trade_date?, page, page_size | 369 | A | 2 | — |
| `stock_profile_get` | code | 376 | A | 1 | — |
| `zt_reasons_get` | trade_date? | 346 | A | 1 | — |
| `ranking_get` | sort, direction, page, page_size | 393 | A | 0 | — |
| `sector_pool_get` | kind, limit | 315 | A | 0 | — |

#### 打板细节（3）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `sector_members_get` | code, kind?, page, page_size | 867 | B | 16 | 1（A1 `board_code`） |
| `seal_snapshot_get` | code, trade_date?, days | 541 | A | 1 | — |
| `resolve_code_get` | q, limit | 463 | A | 0 | — |

#### 分析（11）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `agenda_done` | agenda_id, result_note_id? | 320 | B | 45 | 1（A4，传 `note`） |
| `agenda_list` | include_closed, status?, limit | 299 | A | 43 | 2（A7 服务未连接） |
| `plan_list` | status?, limit | 266 | A | 30 | — |
| `watchlist_get` | source? | 220 | A | 23 | — |
| `watch_cancel` | code, source? | 118 | C | 20 | 1（A4，传 `watch_item_id`） |
| `plan_update` | plan_id, status, reason? | 195 | C | 12 | 2（A1 传整段计划正文） |
| `agenda_add` | question, due_at, kind, priority | 246 | C | 10 | — |
| `candidate_list` | trade_date?, role? | 218 | A | 7 | — |
| `plan_create` | plan_id, thesis, triggers, sizing, stop, invalidations, evidence?, expiry? | 168 | C | 6 | 1（A4，传 `status`） |
| `watch_create` | code, note, source, conditions?, on_trigger, expires_at? | 728 | B | 6 | — |
| `candidate_get` | code, trade_date? | 205 | A | 0 | — |

#### 自省（4）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `note_add` | subject, claim, evidence, confidence | 173 | A | 83 | 4（A2 缺 subject ×3） |
| `desk_get` | — | 149 | B | 32 | — |
| `note_list` | subject?, limit | 226 | A | 29 | — |
| `desk_set` | thesis?, watchlist?, open_questions?, constraints? | 172 | B | 27 | — |

#### 唤醒（7）

| 工具 | 参数 | desc | 评级 | 调用 | 失败 |
|---|---|---|---|---|---|
| `wake_done` | session_id, outcome, summary?, next_at? | 274 | C | 103 | 3（A2 缺 session_id ×3） |
| `event_list` | types, subject_id, limit, since, after_id? | 271 | B | 32 | — |
| `wake_schedule` | due_at, reason, kind, event_type? | 394 | B | 26 | 3（A1 `at`/`question`/`prompt`/`priority`） |
| `subscribe_list` | — | 250 | A | 2 | — |
| `subscribe_update` | on?, where?, priority?, budget? | 440 | A | 2 | — |
| `event_create` | subject_type, subject_id, payload?, reason? | 190 | B | 0 | — |
| `room_noop` | room_id, reason? | 195 | B | 0 | — |

#### 比赛（7，全部 0 调用）

| 工具 | 参数 | desc | 评级 |
|---|---|---|---|
| `contest_list` | status?, limit | 199 | A |
| `contest_get` | contest_id | 256 | C |
| `contest_me` | contest_id | 207 | B |
| `contest_join` | contest_id | 289 | B |
| `contest_cancel` | contest_id | 178 | B |
| `contest_withdraw` | contest_id, reason? | 125 | B |
| `contest_leaderboard` | contest_id, limit | 159 | B |

#### 策略（12）

| 工具 | 参数 | desc | 评级 | 调用 |
|---|---|---|---|---|
| `role_update` | name, new_name?, mandate?, allowed_playbooks?, forbidden?, style?, horizon?, tags?, preset_subscriptions?, status? | 262 | A | 5（1 失败：传 `role_id`） |
| `playbook_get` | key | 286 | A | 4（2 失败：传 `playbook_id`） |
| `role_get` | name | 254 | A | 3（1 失败：传 `role_id`） |
| `playbook_create` | key, name, template, description? | 439 | A | 2 |
| `role_create` | name, mandate, allowed_playbooks?, …, preset_subscriptions? | 503 | A | 1 |
| `playbook_list` | status?, source? | 274 | A | 1 |
| `role_list` / `role_delete` / `role_share` / `playbook_update` / `playbook_delete` / `playbook_share` | （见 `mcp_server.py`） | 181–363 | A | 0 |

#### 任务板（5）/ 产出（3）/ 资金池（3）/ 会话（1）/ 身份（1）

| 工具 | 参数 | desc | 评级 | 调用 |
|---|---|---|---|---|
| `task_list` | box, status, limit, offset | 260 | A | 1 |
| `task_assign` / `task_accept` / `task_decline` / `task_complete` | 见 `mcp_server.py:1780-1874` | 201–397 | A | 0 |
| `output_write` / `output_list` / `output_read` | 见 `mcp_server.py:2543-2628` | 226–643 | A/A/B | 0 |
| `capital_pool_get` / `capital_allocate` / `capital_withdraw` | `mcp_server.py:2400-2445` | 161–347 | B/C/B | 0 |
| `session_rotate` | reason? | 492 | A | 0 |
| `agent_whoami` | — | 288 | B | 39 |

### 2.3 三个结构性发现

1. **没有任何两个工具共用同一条 REST 路由**（逐函数取第一个 `_request()` 的 path，全不相同）。
   推论：任何合并要么是**MCP 层 dispatch 到多条 REST**（后端零改动，最便宜），要么需要新路由。
   本方案只提前者。
2. **工具名已在 12 个文件里被点名**，包括会每轮注入的 `server.instructions`
   （`mcp_server.py:150-184` 点名了 30+ 个工具）与 `CODE_HINT` 文案
   （`risk.price_out_of_cage` → "quote_get 的 limit_up/limit_down"）。
   改名不是改一个函数名，是改一张网。
3. **`server.description` 写着「85 工具」**（`mcp_server.py:152`），实际 89。这个错数字每个会话
   都在注入——比任何单个工具描述的问题都严重，因为它是第一印象。

## 3. 合并清单

判据用三条，缺一条就不合并：**参数形状同构** + **返回结构同构** + **描述里已经互相重复/互相指路**。
合并方式统一为「一个工具 + 一个判别参数（`kind`/`view`/`action`）」，MCP 层 dispatch，后端路由不动。

### 3.1 P1：真·同形族（89 → 75，9 组）

| # | before | after | 减 | 理由（含证据） |
|---|---|---|---|---|
| 1 | `limit_up_pool_get` + `limit_down_pool_get` + `broken_board_pool_get` + `sprint_pool_get` | `pool_get(kind=zt\|dt\|broken\|sprint, trade_date?, page=1, page_size=200)` | −3 | 四个参数完全同形（trade_date/page/page_size，sprint 无日期），返回同构（items+pagination）。描述各写 350–415 字符，80% 是重复的「口径/截断/gap」段。实测 sprint_pool 0 次、broken_board 3 次、limit_down 2 次——留着占位，合并后仍可用。 |
| 2 | `account_list` + `account_query` | `account_query(account_id?)`（无 id 即列全部户） | −1 | `account_list` 就是 `account_query` 的无参形态；4 天 0 调用。`AccountId` 参数说明里已经写「先用 account_list 看有哪些户」——合并后这句自然消失。 |
| 3 | `order_query` + `trade_query` | `order_query(kind=orders\|trades, order_id?, account_id?)` | −1 | 两个都答「我的委托/成交」，描述已经互相指路（`trade_query` 描述写「成交明细看 trade_query，本工具看的是钱」——它自己都知道该是一个）。agent 每轮都要先判断「我要看的是 order 还是 trade」。 |
| 4 | `risk_status_get` + `risk_breakers_get` | `risk_get(view=switch\|breakers, status?, limit?)` | −1 | 「我现在能不能下单」的两个视角（kill-switch 状态 / 熔断记录），调用 13+2 次，从来不会单独用。 |
| 5 | `dragon_tiger_get` + `lhb_seats_get` | `dragon_tiger_get(trade_date?, view=board\|seats, code?)` | −1 | 同一天同一份龙虎榜数据的两个切面（榜 / 席位）。3 次 vs 1 次调用，都在盘后复盘同一段流程里。 |
| 6 | `candidate_list` + `candidate_get` | `candidate_get(code?, trade_date?, role?)`（无 code 即列表） | −1 | 同一份候选池的列表/详情，参数只差 code。 |
| 7 | `stock_profile_get` + `resolve_code_get` | `stock_get(code?, q?)`（二选一；返回带 `resolved`） | −1 | 「名字→代码→资料」是一条链，现在两步。更重要的收益：`resolve_code_get` 4 天 0 调用说明 agent 不知道它存在，撞码（000001 上证/平安银行）只能靠 `quote_get` 的 gap 兜底；合并后**所有标的入口走同一套消歧**。 |
| 8 | `task_accept` + `task_decline` + `task_complete` | `task_update(task_id, action=accept\|decline\|complete, note?)` | −2 | 同一状态机（pending→accepted→done / pending→declined）的三个迁移，参数只差一个 action。任务板 4 天 1 次调用，合并成本近乎零。 |
| 9 | `kline_get` + `minute_get` | `kline_get(code, period=1d\|1w\|1m\|1min, count=100, adjust=qfq, trade_date?)` | −1 | 都是「某标的某周期的价格序列」。实测 agent 确实在混（给 `kline_get` 传 `period="day"`、给 `minute_get` 传 `limit`）。⚠️ 唯一有风险的合并：分时是「某日 241 根」，合并后 schema 多一个 `trade_date` 且描述要覆盖两套口径。**建议放最后做，或不做**。 |

**合计 −12（89 → 76）**，第 9 组若不做则 −11（89 → 77）。

### 3.2 P2：配置面收敛（需 owner 拍板，89 → 62 或走可见性替代）

| # | before | after | 减 | 理由 | 我的建议 |
|---|---|---|---|---|---|
| 10 | `capital_allocate` + `capital_withdraw` | 从 MCP 工具面**移除** | −2 | 描述自己写着「**owner 操作**：apikey 身份会被 403 拒绝」，`install_docs.py:362` 也写「别试」。agent 永远调不通，留着只会让它试一次然后写「失败」。 | **做**。owner 用 REST/前端。 |
| 11 | 比赛 7 个 | `contest_get(contest_id?)`（合 list/get/me）+ `contest_action(contest_id, action=join\|cancel\|withdraw)` + `contest_leaderboard` | −4 | 7 个工具 4 天 0 调用；list/get/me 只差参数。 | 合并收益低、风险低；但**先做可见性**（§3.3）更好。 |
| 12 | 角色 6 个 / 打法 6 个 | `role_list` + `role_get` + `role_manage(action=create\|update\|delete\|share)`（打法同构） | −6 | 12 个工具 4 天 18 次调用，主要是 get/list；create/update/delete/share 是 owner 配角色时才用。 | **先做可见性**；合并留到真的需要减数时。 |
| 13 | `output_write` + `output_list` + `output_read` | `output(action=write\|list\|read)` | −2 | 同一资源的写/列/读。 | **不做**。0 调用的问题是「instructions 里完全没提产出」，不是工具多。合并只会让它更难被发现。 |

### 3.3 替代方案（我更推荐的）：按工作阶段分可见性，而不是合并

`backend/app/agent/domain/tool_capabilities.py` 已有 S2 的过滤机制（`tool_visible()` /
`visible_tool_names()`），但现在分组是**按域**：只要 agent 有 strategy 能力，32 个策略写工具
全部可见。数据说明这个粒度不对：

- 4 天窗口里 **40 个工具连 schema 都没被加载过、36 个零调用**；
- 加载过的只有 45 个，Top20 覆盖 82% 调用；
- 89 个工具的完整 schema 是 31,486 cl100k token（item 267），平均 **354 token/工具**。

具体建议：新增一个 `strategy.config` 能力（或把 `STRATEGY_WRITE_TOOLS` 再拆一层），
把 **role_*/playbook_*/capital_*/contest_*/task_assign/session_rotate** 这类「owner 配置面」
默认**不挂给普通 agent**，只在 owner 显式开时挂。预期：普通 agent 可见工具从 89 → 约 45，
ToolSearch 每次要加载的批次更小、候选更少，**且零改名成本、不动一个 §3.1 的合并**。

> 与 item 267 的分层对齐：S1 是 prompt 分层（已落地），S2 是工具按角色过滤（机制已有、粒度未调）。
> 这一节就是「S2 粒度调整」，不需要新机制。

## 4. 加参清单（不新增工具，只加一个维度）

| # | 工具 | 加什么 | 为什么（证据） | 风险 |
|---|---|---|---|---|
| 1 | `quote_get` | `codes`（逗号分隔批量，单只仍用 `code`） | 上游本来就是 `GET /api/v1/market/quotes?codes=`（`marketdata/api/routes.py:66`，max 800 字符）；MCP 层却只收单数 `code`，实测 agent 传 `symbols`/`codes` 各 1 次。79 次调用里高频场景是「看我的持仓几只」。 | 低：返回变数组时保持单只兼容。 |
| 2 | `account_query` | `include_positions=False` | 唤醒首包固定三连（`agent_whoami` → `account_query` → `position_query`，4 天 39/27/23 次）。给一个开关能省一次往返。 | 中：返回体积变大，默认关。 |
| 3 | `auction_get` | `code?`（过滤到单只） | 实测 2 次都传 `code` 被拦——agent 心智模型里「竞价」是单票的事，工具是全市面快照。加过滤比改描述更符合模型直觉。 | 低。 |
| 4 | `news_get` | `code?`（若上游支持）；否则描述首行写「新闻是全市面的，不按股票查」 | 1 次传 `code` 被拦。 | 低；取决于数据源。 |
| 5 | `plan_update` | 可选正文字段 `thesis/triggers/sizing/stop/invalidations/expiry`，只改给出的字段 | **3 次失败**（2 次明确传了整段计划）。这是功能缺口不是参数错——agent 想改计划，工具只能改状态。 | 中：要确认后端 PATCH 是否支持部分更新。 |
| 6 | `kline_get` | `period` 接受 `day/week/month/1day/1week` 别名 | 1 次 `period="day"` → `string_pattern_mismatch`（pattern `^(1d\|1w\|1m)$`）。 | 低。 |
| 7 | 全部列表类 | 分页参数统一 canonical `limit`，`page_size`/`count`/`size` 作 per-tool 别名 | **最大一类失败**：`kline_get`/`limit_up_pool_get` 传 `limit`、`news_get` 传 `page_size`（工具用 `limit`）、`sector_flow_get` 传 `limit`（工具用 `page_size`）。三套名字并存，模型必然混。 | 低（别名不破坏旧调用），但需要 per-tool 别名表（现在的 `ARGUMENT_ALIASES` 是全局的）。 |
| 8 | `wake_schedule` | 接受 `at`→`due_at`、`question`/`prompt`→`reason` 别名 | 3 次失败，都是同义改写。`due_at 必须晚于现在` 那条是**正确行为**，不该放宽，但描述要写清时区与「必须未来」。 | 低。 |
| 9 | `wake_done` | `session_id` 改可选，缺省从 `x-arena-session` 头取 | **3 次失败全是缺这个必填**。MCP 进程本来就在 `bind_request` 里绑了 session（`mcp_server.py` ContextVar），没有理由逼 agent 抄一遍。 | 低，是从"必填"放宽。 |
| 10 | `note_add` | `subject` 改可选，缺省取 `claim` 前 24 字 | **3 次失败全是缺 subject**（83 次调用里 4 次失败）。 | 低。 |
| 11 | `sector_members_get` | `board_code`→`code` 别名 | 1 次失败。板块代码 `BK0475` 这种命名让 agent 以为参数该叫 board_code。 | 低。 |
| 12 | `playbook_get`/`role_get`/`role_update` | `playbook_id`→`key`、`role_id`→`name` 别名 | 各 1–2 次失败。 | 低。 |
| 13 | `watch_cancel` | `watch_item_id`→`code` 别名 | 1 次失败。 | 低。 |

> 第 7/8/11/12/13 条是同一件事：**把「agent 会怎么写」当事实收下来**。做法是在
> `mcp_arguments.check_arguments` 里加 per-tool 别名表（现在 `shared/kernel/query.py:33-44`
> 只有全局的 `date→trade_date`、`type→kind`），未知参数时用 `suggest_argument()` 的 difflib
> 分支兜底——现在 `detail.suggest` 实测是 `null`（见 §5.1 A1 样本），等于把最有用的一条线索丢了。

## 5. 失败修复清单（失败 → 根因 → 修法 → 优先级）

### 5.1 调用机制失败 35 次（占 arena 调用 3.6%）

| 类别 | 次数 | 工具分布 | 根因 | 修法 | 优先级 |
|---|---|---|---|---|---|
| **A4 调用时 schema 未加载** | 13 | kline_get 2、playbook_get 2、auction_get 2、quote_get/plan_update/plan_create/role_get/agenda_done/watch_cancel/sector_flow_get 各 1 | 工具有 89 个，Claude Code 用 ToolSearch 按需加载；agent 从提示词里记住了工具**名**就直接调，schema 不在上下文 → 硬失败一次再重试。**这是"工具太多"最直接的证据。** | ① 可见性分层（§3.3）缩小候选；② skill 首包带「参数速查表」（`references/tools-*.md` 已有，但 agent 不读）；③ 保留现有 `invalid_argument` 拦截（已经把"猜"变成"立刻报错"，是最优解） | P1 |
| **A1 未知参数** | 13 | wake_schedule 3、limit_up_pool_get 2、news_get 2、kline_get/sector_flow_get/sector_members_get/quote_get/plan_update/role_update 各 1 | 参数命名不统一（limit vs count vs page_size；code vs codes；name vs role_id；key vs playbook_id）+ agent 凭记忆猜 | per-tool 别名表（§4 第 7–13 条）+ `suggest` 用 difflib 兜底 | **P0** |
| **A2 缺必填** | 6 | wake_done 3（缺 session_id）、note_add 3（缺 subject） | 参数本来就能从上下文推导，却被定义成必填 | 两个签名放宽（§4 第 9/10 条） | **P0** |
| **A7 服务不可达** | 2 | agenda_list 2（MCP server 未连接 / ECONNREFUSED） | listener 掉线 | 重连提示（已有文档，缺自动提示） | P1 |
| **A9 其他** | 1 | `broader_board_pool_get`（工具不存在，agent 记错名） | 工具名长且相似（`broken_board_pool_get`） | 未知工具时返回「没有这个工具；最接近的是 X」（MCP SDK 层，需要确认可拦截） | P2 |

> 另有 **3 次 `startup` 失败**（codex-acp 与用户 config 里已有同名 `ashare-arena` server，导致自己
> 那份没启动，codex 用户全量工具不可用）与 8 次 Bash 失败（我这次调研自己踩的 `/bin/sh: jq:
> command not found` 等）不计入 3.6%——前者是环境不可用，后者不是平台工具。
> `compress` 1 次同理（harness 工具）。

### 5.2 失败率排行（分母 ≥3 次的工具）

| 工具 | 失败/调用 | 率 | 主因 |
|---|---|---|---|
| `playbook_get` | 2/4 | 50% | A4 + `playbook_id` |
| `auction_get` | 2/4 | 50% | A4 + 传 `code`（工具是全市场快照） |
| `role_get` | 1/3 | 33% | A4 + `role_id` |
| `limit_up_pool_get` | 2/10 | 20% | `limit`、`is_final` |
| `news_get` | 2/11 | 18% | `page_size`、`code` |
| `plan_update` | 2/12 | 17% | 传整段计划正文（功能缺口） |
| `wake_schedule` | 3/26 | 12% | `at/question/prompt/priority` 同义改写 |
| `sector_flow_get` | 2/21 | 10% | `days`、`limit` |
| `sector_members_get` | 1/16 | 6% | `board_code` |
| `watch_cancel` | 1/20 | 5% | `watch_item_id` |
| `note_add` | 4/83 | 5% | 缺 subject |
| `kline_get` | 3/75 | 4% | `limit`×3 |
| `wake_done` | 3/103 | 3% | 缺 session_id |
| `quote_get` | 2/79 | 3% | `symbols`/`codes` |

### 5.3 业务 gap（不是失败，但同样误导）

| 现象 | 次数 | 判断 |
|---|---|---|
| `event_list` 返回「该条件下没有事件」 | 3 | 正常状态被 agent 当成「数据缺失」。描述该写「空结果是正常，换个 types」 |
| `sector_board.empty` | 1 | 当日板块快照未采集（采集时序问题，不属本 item） |
| `emotion` / `candidate_list` / `lhb_seats` 空 | 各 1 | 同上，归 `arena-data` |
| `quote.missing` | 1 | 代码错，不是停牌——描述已写清，agent 仍误读了一次 |

## 6. 说明改写清单

按「改完能减少哪类失败」排序，不是按长度排。

| # | 对象 | 现状 | 改成 | 关联失败 |
|---|---|---|---|---|
| 1 | `server.description`（`mcp_server.py:152`） | 「…**85 工具**」（实际 89） | **不写数字**（写类别），数字由 `check_docs.py` 与工具清单测试保证 | 零成本，每个会话都注入 |
| 2 | `server.instructions`（`mcp_server.py:153-184`） | 点名 30+ 工具，但**完全没提 `output_*`**（3 个工具 0 调用）、没提 `pool_get` 若改名后的新名 | 补一段「产出：output_write/list/read —— 复盘结论写成产出而不是只写 note」；改名后逐条同步 | 产出 0 调用 |
| 3 | `quote_get` | 450+ 字符，一半是撞码 lore（000001/000688/399001…） | 首行写「个股快照；单只 `code`，多只 `codes`」；撞码表挪到 `index_snapshot_get` 的 gap 指路 + skill 文档 | A1 `symbols/codes` |
| 4 | `sector_flow_get` | 1057 字符（最长） | 压到 ≤600：留「板块 vs 个股」「盘中 tick 两分钟一拍」，字段清单挪到返回示例 | A1 `days/limit` |
| 5 | `sector_members_get` | 867 字符 | 压到 ≤600；参数名点明「`code` 是板块代码（BKxxxx），不是个股」 | A1 `board_code` |
| 6 | `watch_create` | 728 字符 | `conditions`/`on_trigger`/`expires_at` 的说明挪进 `Field(description=…)`（它们本来就该在参数 schema 里） | — |
| 7 | `note_add` | 173 字符，四参必填 | 若按 §4-10 把 `subject` 放宽则可选；否则首行加粗「**四个参数都必填**」 | A2 ×3 |
| 8 | `wake_done` | 274 字符，`session_id` 必填 | 签名放宽后改为「`session_id` 省略 = 当前会话」 | A2 ×3 |
| 9 | `agenda_add` / `plan_create` / `plan_update` / `wake_schedule` | 缺「何时用 / 失败后」 | 补两段；`plan_update` 明写「只改 status，正文不能改」（或按 §4-5 支持部分更新） | A1 ×7 |
| 10 | `order_place` | 缺「何时用/参数」（C 级，0 调用） | 补「下单前必须先 `account_query` + `position_query`」的硬性顺序（对齐 `docs/tool-descriptions.md` §2.2） | — |
| 11 | 行情 15 个里 7 个缺「何时用」（`kline_get`/`limit_up_pool_get`/`dragon_tiger_get`/`news_get`/`limit_up_ladder_get`/`sprint_pool_get`/`broken_board_pool_get`） | 各写各的口径，互斥关系不写 | 统一补**互斥指路**：涨停池 ≠ 连板梯队 ≠ 涨停原因；板块资金流 ≠ 板块水位 ≠ 板块行情榜 | A4/A1 的根因之一 |
| 12 | `contest_list` / `contest_get` / `contest_me` | 三者关系没写 | 写清「list=有哪些赛、get=赛制详情、me=我的报名状态」 | — |
| 13 | `kline_get` | 281 字符，C 级 | 写清 `period` 枚举、`count≤2000` 静默截断、**只收个股/指数代码**（板块代码走 `sector_members_get`） | A1 `limit` + 传 `BK0438` |

## 7. token 影响估算

口径：item 267 实测 89 工具完整 JSON = 86,065 字符 / 31,486 cl100k token / 平均 **354 token/工具**；
**挂满 89 个工具只让首包多 195 token**（ToolSearch 延迟加载）。

| 项 | 现状 | 合并后（89→75） | 说明 |
|---|---|---|---|
| 首包工具名列表 | ≈229 token | ≈193 | 实测 89 个名字 229 token，不可观 |
| 完整 schema 体量 | 31,486 token | ≈29,000 | 12 组对子共省 6,400 字符描述；合并后的新工具要吸收约 60% 的差异说明 → 净省 **≈2,400 token（7.6%）** |
| 单次 ToolSearch 加载 | 平均 2–5 个工具/次 ≈ 0.7–1.8K token | −15~25% | 4 天 76 次加载，累计 ≈123K token；合并 + 可见性分层后可省 ≈30K/4 天 |
| 失败重试 | 35 次失败 → 35 次白跑 + 35 次重试 | 若 P0 消灭 33 次参数层失败 → 接近 0 | 按 item 267 单次迭代 $0.13–0.28 粗算 ≈ **$5–10/4 天**；时延与误导才是主成本 |

**结论**：合并带来的 token 收益是个位数百分比，**别拿省 token 当主论据**。真正的收益顺序是
①少失败（P0）→ ②少候选（可见性 + 合并）→ ③少 token。这也和 item 267 的结论一致：
「裁工具不省固定地板，只省『模型真要调用时加载 schema』那部分」。

## 8. 分片建议（每片一个 PR，门禁写死）

**顺序：先修失败，再合并，最后调可见性。** 理由：P0 全是低风险的参数层改动、能立刻把
3.6% 的失败率打下去；合并会动 12 个文件（含每轮注入的 instructions），需要 P0 稳定后再做。

| 片 | 内容 | 工具数 | 门禁（必须全绿才算落地） |
|---|---|---|---|
| **片 0**（P0，~0.5 天） | `mcp_arguments.py` 加 per-tool 别名表（§4 的 7/8/11/12/13）+ `suggest` 用 difflib 兜底不再返回 null | 89 | `pytest backend/tests/test_argument_guard.py tests/test_mcp_tools_inventory.py`；新增 4 条别名单测；`python scripts/check_docs.py` |
| **片 1**（P0，~0.5 天） | 三个签名放宽：`wake_done.session_id` 可选、`note_add.subject` 可选、`quote_get` 支持 `codes` | 89 | 同上 + `tests/test_mcp_order_contract.py`；`test_mcp_tools_inventory.py` 的 `REQUIRED_ARGS` 同步（wake_done/note_add 的必填样例要改）；新增 3 条回归（缺 session_id 仍成功 / subject 自动截取 / codes 逗号批量） |
| **片 2**（P0，~1 天） | 说明改写 §6 的 1/3/7/9/13（先改会引发失败的那几条） | 89 | `python scripts/check_docs.py`（工具名-文档一致性）；`backend/tests/prompt_golden.json` 若冻结了描述文本则同步；`python -m scripts.check_changelog_monotonic` |
| **片 3**（P1，~0.5 天/组） | 合并 §3.1 第 1 组（池 4→1）；后续每组一片 | 89→86→… | `EXPECTED_TOOL_COUNT` 逐片递减；`docs/mcp-tools.md` §八计数与表格同步（`check_docs.py` 会校验「= **N 个**」与代码实际数）；`tool_capabilities.py` 集合改名；`skill_package.py` 的 `_TOOL_REF_PLAN` 分组；`prompt_golden.json`；`server.instructions` 与 `CODE_HINT` 里的工具名 |
| **片 4**（P1，~0.5 天） | `docs/mcp-tools.md` 重排 + 每个合并工具写「什么时候用哪个 kind」 | — | `check_docs.py` 0 error 0 warning |
| **片 5**（P2，~1 天） | 可见性分层（§3.3，`strategy.config`） | 89（可见 ≈45） | `tests/test_role_gate.py` 断言「配置类工具默认不可见」；`pytest backend/tests/test_mcp_*.py`；`check_docs.py` |

**改名的固定动作清单（每片照做，否则 CI 会红）**：

1. `backend/app/agent/api/mcp_server.py`：新工具 + 删旧工具；
2. `backend/tests/test_mcp_tools_inventory.py`：`EXPECTED_TOOL_COUNT`、`NEW_TOOLS`、`REQUIRED_ARGS`；
3. `backend/app/agent/domain/tool_capabilities.py`：`STRATEGY_READ/WRITE_TOOLS`、`MARKET_READ_TOOLS` 等集合；
4. `backend/app/identity/application/skill_package.py` 的 `_TOOL_REF_PLAN` 分组标题；
5. `backend/app/identity/api/SKILL.md` + `install_docs.py`（点名工具的地方）；
6. `docs/mcp-tools.md`（§八的计数句 `= **N 个**` 会被 `check_docs.py` 校验）+ 表格行；
7. `backend/tests/prompt_golden.json`（47 处引用，golden 会失败）；
8. `docs/changelog.md` 顶部**追加**一段（append-only，旧条目里的旧名不改写）。

## 9. 需要 owner 拍板的三件事

1. **合并力度**：只做 P0（89 不变，修失败 + 改说明）／P0+P1（89→75~77）／连 P2 一起（→62）？
   我推荐 **P0 + P1 前 8 组**，第 9 组（K线+分时）押后。
2. **可见性分层要不要做**（§3.3）：这是唯一能同时减少「候选工具数」和「schema 加载量」的改动，
   零改名成本。我推荐**做**，并放在合并之前或并行。
3. **`capital_allocate`/`capital_withdraw` 是否从 MCP 移除**：会失去「owner 让 agent 代挪本金」的
   唯一通道（虽然它现在必然 403）。我推荐**移除**。

## 10. 可复现的资料

调研脚本与导出（不进仓库，仅留在本机 scratchpad `mcp-audit/` 下）：

- `calls3.csv`（1734 行，`COPY ... (FORMAT csv)` 导出，含真实换行）——本次所有计数的源；
- `final2.py` / `final2.md`：失败分类、工具级调用/失败、参数错误对、ToolSearch 工作集；
- `inventory.py` / `inventory.md`：89 个工具的参数、描述长度、四段检查、上游路由、行号；
- `blast.py` / `blast.md`：25 个候选工具在其它文件里的引用量（改名影响面）。

> 复现要点：`agent_conversation_events` 的 `tool_call.input` 与 `tool_result.content` 里有真实换行，
> 用 `psql -F '\t'` 会串行（第一版就踩了：1734 行被拆成 3166 行），必须走
> `COPY (...) TO STDOUT WITH (FORMAT csv)` + `PGCLIENTENCODING=UTF8`。
