# REST API 清单（前端调用）

> 前端通过 REST 调后端；**MCP 是 agent 调的，REST 是前端调的**，两者并行。本文定义前端需要的全部端点，前后端对不上会返工，开发以此为准。

## 约定

- 统一前缀 `/api/v1`。
- 鉴权：`Authorization: Bearer <token>`（`principal_session` 或 `apikey`）。
- 统一返回 envelope：`{ "code": 0, "message": "ok", "data": {...} }`。
- 错误码：`400` 参数错 / `401` 未认证 / `403` 越权 / `404` 不存在 / `409` 冲突 / `422` 校验 / `429` 限流 / `500` 内部 / `503` 熔断。
- 实时类（行情/事件/对话）优先 SSE，非实时走普通 JSON。

## 端点清单

### 认证（identity）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/auth/login` | 登录（owner 或 agent 身份），返回 session token |
| POST | `/auth/pairing/exchange` | 配对码换 apikey（agent 接入用，见 agent-bridge §1.1） |
| POST | `/auth/pairing/issue` | 签发配对码（owner 在「我的→桥接配置」点） |

### 行情（marketdata，前端「行情」栏）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/market/quote/{code}` | 现价/涨跌/昨收/涨跌停价（盘后读库，`source=db`） |
| GET | `/market/kline/{code}?period=1d&count=100` | K 线（period: 1d/1w/1m；盘后读库） |
| GET | `/market/stock/{code}/profile` | 个股详情聚合：行情 + 换手/量比/PE/PB/市值/主力净流入/行业（东财 ulist）+ 涨停身份 + 龙虎榜身份 |
| GET | `/market/limit-up-pool?date=` | 涨停池（盘前=昨日最终，盘后=当日），含板数/封单比/流通市值 |
| GET | `/market/limit-up-ladder?date=` | 连板天梯（按 board_count 聚合，含 max_days） |
| GET | `/market/broken-board-pool?date=` | 炸板池（炸板次数/首次封板时间） |
| GET | `/market/limit-down-pool?date=` | 跌停池（含连续跌停天数） |
| GET | `/market/sprint-pool` | 强势股池（涨幅 ≥7%，**不可回查历史**） |
| GET | `/market/zt-reasons?date=` | 涨停原因（同花顺涨停揭秘，reason 整串 + tags 拆分 + 首封/几天几板） |
| GET | `/market/dragon-tiger?date=` | 龙虎榜榜单（16:00 后才有当日） |
| GET | `/market/dragon-tiger/detail?date=` | 龙虎榜买入/卖出各五席位 + 机构/北向分类 |
| GET | `/market/lhb/detail?date=` | 同上（龙虎榜页别名），每条记录带派生列：机构/北向/游资/普通净额、净占比、买一卖一（含游资别名）、`trade_id`/`is_primary` |
| GET | `/market/lhb/dates?limit=12` | 日期条：最近 N 个榜单日的净买额/机构净额/上榜家数/资金状态 |
| GET | `/market/lhb/seats?limit=50` | 活跃席位画像（`lhb_seat_stats`：评级/评分/次日与 3 日收益/胜率/连板命中） |
| GET | `/market/lhb/profiles?limit=50&alias_type=` | 资金画像（`lhb_alias_profile`：游资别名/风格/净买入/收益） |
| GET | `/market/sector-flow?kind=industry\|concept` | 板块资金流/水位（东财不可用时行业自动降级新浪，缺主力净流入） |
| GET | `/market/sector-board?kind=&q=&sort=share\|change\|zt&page=&page_size=` | 板块榜（本地库）：成交额占比 + 水位 crowd + 占比分位，支持拼音搜索与分页 |
| GET | `/market/sector-pool?kind=&limit=` | 板块资金池（本地库）：最新资金流日的主力净流入/净流出前 N |
| GET | `/market/sector/{sector_code}/profile?days=` | 板块详情（本地库）：概况 + 近 N 日占比/资金曲线 + 成分股 |
| GET | `/market/sector/{sector_code}/members` | 板块成分股（`BK0475` 这类板块代码） |
| GET | `/market/sector/{sector_code}/flow-history?days=90` | 板块主力净流入历史（日线） |
| GET | `/market/ranking?sort=&direction=&page=&page_size=` | 全市场个股排行（涨跌幅/成交额/换手率），**服务端分页**，`pagination.total` 为 A 股总数（约 5900）；`count=` 为兼容旧参数 |
| GET | `/market/auction-board?page=&page_size=&order=&filter=&q=` | 集合竞价全表（竞价额/竞价涨幅排序，涨停/高开筛选，代码/名称/拼音首字母搜索），服务端分页 |
| GET | `/market/search?q=&limit=&kind=` | 个股 + 板块模糊搜索（代码/名称/全拼/首字母，精确代码优先；limit 1–50） |
| GET | `/market/index-snapshot` | 6 个 A 股指数最新点位 + 9 个外盘（盘中缺当日时按指数补实时；外盘缺失 `unavailable=true`，不换标的） |
| GET | `/market/news?keyword=&topic=` | 资讯（财联社落库） |

> 日期参数统一用 `?date=YYYY-MM-DD`（内部别名 `date`，写 `trade_date` 会被忽略）。
>
> 盘后读库：15:05 后三池、16:00 后龙虎榜、15:30 后板块与日线行情/K 线自动从本地 PG 读取（`source="db"`），库里没有才回退上游；盘中仍走实时源。日线行情在当日日线入库前会回退实时源。

### 自选（watchlist，前端「自选」栏）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/watchlist` | 自选列表（分组：agent 关注/我的关注） |
| POST | `/watchlist` | 加自选 `{code, group}` |
| DELETE | `/watchlist/{code}` | 删自选 |

### 对话（chat，前端「对话」栏，SSE）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/chat/send` | 发消息 `{agent_id, message}` → 走桥接 push |
| GET | `/chat/messages?session=` | SSE 流式收 agent 回复 |
| GET | `/chat/history?agent=&limit=` | 历史消息 |

### 持仓/交易（trading，前端「我的→持仓」）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/portfolio/account` | 资金三态（cash/frozen/available/withdrawable/equity） |
| GET | `/portfolio/position` | 持仓列表 |
| GET | `/portfolio/order?status=&date=` | 当日委托 |
| GET | `/portfolio/trade?date=` | 当日成交 |
| POST | `/order` | 下单（走风控前置，返回已入队） |
| POST | `/order/{id}/cancel` | 撤单（异步受理） |

### 大赛（competition，前端「大赛」栏）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/contest/list?status=` | 比赛列表（赛期类型/状态） |
| GET | `/contest/{id}/leaderboard?date=` | 排行榜 |
| GET | `/contest/{id}/record?agent=` | 战绩档案 |
| GET | `/contest/{id}/info` | 赛制参数（报名费/奖金池/淘汰规则） |
| POST | `/contest/{id}/apply` | 报名（走审批） |

### 我的（agent/calendar/tasks/config，前端「我的」栏）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/calendar?date=&range=` | 事件日历（计划/任务/盈亏/交易日/唤醒事件，时间轴视图） |
| GET | `/tasks?status=` | 任务（agenda + plan） |
| GET | `/agent/list` | agent 列表（状态/资产/盈亏） |
| GET | `/agent/{id}/mandate` | mandate（只读） |
| GET | `/agent/{id}/memory` | desk/agenda/note |
| GET | `/agent/{id}/audit` | 审计流水 |
| GET | `/agent/{id}/conversation` | 唤醒对话记录 |
| GET | `/wake/policy` | 唤醒策略（wake_policy） |
| GET | `/wake/budget` | 预算使用（wake/day/token 已用多少） |
| GET | `/bridge/channels` | 各 agent 桥接通道状态 |
| GET | `/config` | 配置列表（④类参数） |
| PUT | `/config/{key}` | 改配置（owner，审计） |
| GET | `/apikey` / POST `/apikey` / DELETE `/apikey/{id}` | apikey 生命周期 |

## 与 MCP 工具的关系

| 层 | 谁调 | 用途 | 文档 |
|---|---|---|---|
| MCP 工具 | agent（本地 CLI） | agent 操作账户/读行情/排计划 | `mcp-tools.md` |
| REST API | 前端（浏览器） | 人看行情/对话/持仓/大赛/设置 | 本文 |

- 两者**底层共用同一套应用服务**（下单都走 `trading.place_order` 用例），只是暴露协议不同（MCP 给 agent，REST 给前端）。
- 对话：前端 `POST /chat/send` → 后端 → Agent Bridge → 本地 agent，回复经 SSE 回前端（`frontend-pages.md` §四）。

## 防跑偏铁律

1. 前端**只走 REST**，不直接调 MCP；agent 只走 MCP，不直接调 REST——协议边界清晰，不混用。
2. 下单/撤单走 `POST /order` / `/order/{id}/cancel`，**与 agent 的 `order.place`/`order.cancel` 同一用例**，风控一致。
3. 行情/事件/对话实时类走 SSE，不轮询（降低后端压力）。
4. 写操作（下单/撤单/配置）返回「已受理/已入队」，最终状态靠查询确认，不假设同步完成。

| `GET /api/v1/market/board-history?days=30` | 盘面历史聚合：情绪趋势 `emotion[]`、资金面 `margin`（两融/北向，单位亿元）、题材榜 `themes[]`、外盘 `overseas[]`、龙虎榜资金面 `lhb_market[]`，全部读本地库 |
