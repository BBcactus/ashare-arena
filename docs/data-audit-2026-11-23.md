---
title: 用户端数据核查（2026-11-23）
aliases: [Data Audit 2026-11-23, 前端数据核查]
status: draft
updated: 2026-11-23
tags: [doc/audit, domain/marketdata, domain/frontend]
code_anchor: [frontend/src/lib/format.ts, frontend/src/pages/IndexDetailPage.tsx, backend/app/marketdata/infrastructure/db_snapshot.py]
---

# 用户端数据核查

> 触发：owner 2026-11-23 看到「指数盘中是实时的，盘后变成昨天的数据」，要求全面核查用户端前端数据。
> 本片**只查不改**：没有动 `backend/app/**`、`frontend/src/**`，没有写库，没有重启后端（`run.py` 进程仍在跑采集）。
> 核查方式：每个接口真调一次（16:35–16:45 盘后），每个数字跟开发库对一次；前端字段映射逐处看 `frontend/src/lib/{format,time,queries,*types}.ts`。
> 术语按 [glossary](glossary.md)：双时间戳 `as_of` + `ingested_at`，「缺数据写 gap 不当 0」。

## 一、结论摘要

### 严重（用户看到的就是错的）

| # | 现象 | 影响页面 | 根因 | 严重度 |
|---|---|---|---|---|
| S1 | 指数价格/涨跌幅是 11-20 收盘，页面却只写「行情 db · 15:00」不写日期 | 顶栏指数条、`/market` 指数卡、`/market/index/:key` | `index_kline` 11-23 共 0 行（同步自读自库，另一 worker 在修 `sync_runner.py:148`）；前端不渲染 `trade_date`/`as_of` 日期 | 严重 |
| S2 | 板块资金流每个板块净流入都是 ¥0、涨幅 0.00% | `/market`「板块资金流」 | `db_snapshot.get_sector_flow` 当日无 flow 行时填 `Decimal(0)` 而非 gap | 严重 |
| S3 | 板块榜「涨跌幅 / 主力净额」是 11-20 的数，日期却标 11-23 | `/market/sectors`、板块详情 | `sector_board_rows` 用 `sector_daily` 的最新日 + `sector_flow_daily` 的上一日拼一行 | 严重 |
| S4 | 封板时间显示 01:25 / 06:54（应为 09:25 / 14:54） | 涨停池、连板梯队、炸板池、个股详情「首次/最后封板」 | 后端 `isoformat()` 输出 UTC `+00:00`，前端 `formatTime` 直接切字符串 | 严重 |
| S5 | 对话里的行情卡片涨跌幅少 100 倍（+0.10% 而不是 +9.99%） | `/chat` 消息卡片 | listener 把 ratio 原值塞进 block，前端 `fmtPct` 当百分数直接拼 `%` | 严重 |
| S6 | agent 列表「最近在线」早 8 小时 | `/me/agents` | `last_seen_at` 是 UTC，页面用 `slice` 渲染 | 严重 |
| S7 | 下单面板的「可用资金」永远是默认账户的，切账户不变 | `/me/accounts/:id` 下单面板 | `GET /portfolio/account` 根本不接受 `account_id`，永远走默认账户 | 严重 |
| S8 | 非默认账户的持仓/委托/成交 tab 空白，且不显示错误 | `/me/accounts/:id` | 这三个接口按 `X-Arena-Agent` 作用域，页面拿 `?? []` 吞掉了 404 | 严重 |

### 中等（数据缺 / 口径不一致，用户会困惑）

| # | 现象 | 影响页面 | 根因 | 严重度 |
|---|---|---|---|---|
| M1 | `GET /market/dragon-tiger` 恒 500 | 无（前端未用；MCP/接口层坏） | `LockedFirstSnapshot` 没有 `get_dragon_tiger` 方法，用例直接 AttributeError | 中等 |
| M2 | 个股日线停在 11-20，今天没有日 K | 个股详情、任何用 `kline_daily` 的地方 | `kline-daily` 任务今日 16:40 起卡在 `running`；`kline_daily` 11-23 只有 1 行（600000） | 中等 |
| M3 | 竞价页停在 11-20 | `/market/auction` | `auction_daily` 11-23 共 0 行；`auction-snapshot` 报 `ok` 但空跑（09:25 窗口外不补） | 中等 |
| M4 | 历史日「隔日溢价」显示 -340.00% / 141.20% | 涨停页切历史日期时的情绪卡 | `emotion_daily.premium_avg` 历史行是百分数（-3.4、1.412），11-23 是新引擎的 ratio（0.0769） | 中等 |
| M5 | 板块数量从 1205 掉到 996，sw1/sw2 板块整体消失 | `/market/sectors`、板块资金 | `sector_daily` 11-20 起不再写 `sw1`(31)/`sw2`(124)，concept 也从 554 掉到 500 | 中等 |
| M6 | 收盘后冲刺池仍标「盘中快照」 | `/market/limit-up` 冲刺池 | `/market/sprint-pool` 16:39 仍 `is_final:false`（15:05 后没定格） | 中等 |
| M7 | 龙虎榜 11-23 为空（页面空态文案是对的） | `/market/dragon-tiger` | `lhb_record`/`lhb_market_stat` 最新 11-20；16:00 后没采 | 中等 |
| M8 | 个股资金流覆盖从 5573 只掉到 146/199 只 | MCP 工具（前端暂未用） | `stock_flow` 11-20 只有 146 行、11-23 只有 199 行；`pool_flow` 停在 11-19 | 中等 |
| M9 | 资讯「总数」两个口径对不上（19480 vs 16777），同标题重复最多 22 条 | `/market/news` | `/market/news/stats` 统计原始行，列表做了去重/过滤；同一标题多来源/多次推送未合并 | 中等 |

### 轻微（展示瑕疵 / 潜在风险）

| # | 现象 | 影响页面 | 根因 | 严重度 |
|---|---|---|---|---|
| L1 | 顶栏指数条看不到数据日期 | 全局 | 只有 `title` tooltip 里有原始 ISO `as_of` | 轻微 |
| L2 | 页面上直接显示 `db` / `eastmoney` / `tencent` | 指数详情、个股详情 | 数据源 code 未做中文映射 | 轻微 |
| L3 | 自选页不显示行情时间 | `/watchlist` | `WatchTable` 只用 quote 的 price/change_pct | 轻微 |
| L4 | 持仓「现价/市值」不显示行情时点；缺行情时沿用旧价 | 账户详情 | 后端已返回 `quote_as_of`，前端未渲染；quote 缺失时 `replace` 不生效、旧 `last_price` 直出 | 轻微 |
| L5 | `formatTime`/`formatDate` 用 `slice` 实现，与 `time.ts` 的规范冲突 | 全站 20+ 处 | `frontend/src/lib/format.ts:90-99` 按字符串切；`time.ts` 明令禁止 | 轻微（潜在） |
| L6 | 真实的 0 被显示成 `-` | 竞价卡、炸板/跌停小卡、情绪趋势 | 三元判 falsy（`row.change_pct ? … : "-"`） | 轻微 |
| L7 | 通知列表时间格式与 `+08:00` 数据不匹配（无数据，未验证） | `/notifications` | `notification-row.tsx` 用 `formatDate/formatTime`（slice） | 轻微 |

**合计 24 条：严重 8 / 中等 9 / 轻微 7。**

指数这条（S1）不分页修不好：**数据侧的根因**（`index_kline` 今日 0 行、`sector_flow_daily`/`stock_flow` 今日大面积缺失）是「同步用例读自己的库」这一个 bug 的多个出口，另一个 worker 正在改 `sync_runner.py:148`；**展示侧的根因**是页面从不渲染 `trade_date`/`as_of` 的日期，用户无从判断新鲜度——修完数据侧之后，展示侧不修，下一次任何采集延迟都会重演「盘中实时、盘后倒退回昨天」。

## 二、逐页核对表

> 时间：2026-11-23 16:35–16:45（盘后）。「日期语义」一列写页面实际展示的数据日 vs 库里该有的最新日。

| 页面 | 数据来源接口 | 关键字段 | 日期语义 | 单位 | 空数据表现 | 是否显示数据时间 | 结论 |
|---|---|---|---|---|---|---|---|
| 行情首页 `/market` | `/market/index-snapshot`、`/market/ranking`、`/market/limit-up-pool`、`/market/emotion`、`/market/sector-board`、`/market/sector-flow`、`/market/auction-board`、`/market/news`、`/market/board-history` | index price/change_pct；ranking change_pct；pools trade_date | 指数 11-20（页面无日期）；涨停 11-23；板块 11-23（涨幅来自 11-20）；竞价 11-20 | change_pct 有两套：指数是百分数、others 是 ratio，前端分别处理 | 板块资金流全 0（未标缺）；竞价卡显示 11-20 | 否（指数、板块、竞价卡都不显示 as_of） | ❌ S1/S2/S3 |
| 指数详情 `/market/index/:key` | `/market/index/{key}/kline?count=250` + `/market/index-snapshot` | bars[].trade_date/close；quote.as_of | 区间止于 11-20，标题写「行情 db · 15:00」无日期 | `(pct*100).toFixed(2)%` 正确 | 无 | 只有时分，无日期 | ❌ S1 |
| 个股详情 `/market/stock/:code` | `/market/profile|quote|depth|kline|minute/` | quote.as_of；kline bars；分钟 bar_time | 行情 16:11（实时源）；日线止于 11-20；分时有 11-23 | `formatRatioPct` 正确 | 非池子股票分钟缺→空图，无提示 | 行情有 `formatTime`；日线无「今日缺」提示 | ⚠️ M2 + S4（封板时间） |
| 涨停页 `/market/limit-up` | `/market/limit-up-ladder`、`/market/emotion`、`/market/broken-board-pool`、`/market/limit-down-pool`、`/market/sprint-pool`、`/market/limit-up/dates` | first_limit_time、is_final、trade_date | 11-23（`is_final:true`）；冲刺池 `is_final:false` | ratio 正确 | 无 | 日期有；封板时间 UTC | ❌ S4 / M6 |
| 候选池 `/market/candidates` | `/analysis/candidates` | rank/score/seal_pct/turnover/first_seal | 11-23，117 只 | `seal_pct 4.19`、`turnover 0.92` 已是百分数，前端 `formatPercent` 正确 | 无 | 显示 trade_date | ✅（**2026-12-11 已改 ratio**，见 §五「单位口径变更」） |
| 龙虎榜 `/market/dragon-tiger` | `/market/lhb/detail`、`/lhb/dates`、`/lhb/seats`、`/lhb/profiles` | trade_date/count/stocks | 无 11-23 数据，页面 gap 文案「本地库没有 2026-11-23 的龙虎榜（16:00 后 sync_marketdata --what lhb）」 | 金额字符串原样 | 空态 + gap 正确 | 显示 trade_date | ✅（数据缺 M7） |
| 板块页 `/market/sectors` | `/market/sector-board`、`/market/sector-flow`、`/market/sector-water`、`/market/sector-pool`、`/market/sector/{code}/profile` | trade_date、change_pct、main_net、share | 板块榜标 11-23 但涨跌/资金是 11-20；资金池 11-20；水位 11-23（资金字段 null） | share ratio 正确；main_net 元 | 资金流 0；水位资金 null 显示 `-` | 有 trade_date，但没有「资金是哪天」的标注 | ❌ S2/S3 |
| 竞价页 `/market/auction` | `/market/auction-board` | trade_date、summary.avg_pct/up_ratio | 11-20（今日 0 行） | `avg_pct` ratio → `formatRatioPct` 正确；`up_ratio*100` + `formatPercent` 正确 | 无 | 显示 trade_date + 「09:25 撮合快照」 | ⚠️ M3（数据缺，页面诚实） |
| 资讯页 `/market/news` | `/market/news`、`/market/news/stats` | published_at、as_of、total | 最新 16:28（今天） | 无 | 无 | 有 as_of 日期+时间 | ✅（口径 M9） |
| 自选 `/watchlist` | `/my/watchlist`、`/market/quotes?codes=` | price、change_pct、as_of | 行情实时 | ratio 正确 | 缺行情显式标「缺」 | 否 | ⚠️ L3 |
| 大赛 `/arena` | `/contests`、`/contests/{id}/leaderboard`、`/contests/{id}/me`（逐 agent） | return_pct、equity、status | 11-23，status 由 `phase()` 推导（running） | ratio → `formatRatioPct` 正确 | 无 | 显示赛程 | ✅ |
| 战绩榜 `/records` | `/agent-records`、`/agent-records/{id}` | win_rate/bust_rate/avg_return_pct | 无场次（`agent_record` 0 行） | ratio 正确（`formatRatioPct`） | 空列表；`Number(bust_rate)===1` 判定兼容 0/1 | 无 | ✅（无数据） |
| 我的 `/me` | `/my/overview` | total_pnl_pct、equity | 实时 | `total_pnl_pct` 是**百分数**（-0.5），页面 `toFixed(2)%` 正确 | 无 | 无 | ✅ |
| 我的 agent 列表 `/me/agents` | `/my/agents` | last_seen_at、online | 实时 | — | 无 | 显示「最近在线」，但早 8 小时 | ❌ S6 |
| agent 详情 `/me/agents/:id` | `/my/agents/{id}`、`/history`、`/notes`、`/events`、`/subscription`、`/accounts` | created_at、at、as_of | `at`/`as_of` 是 `+08:00` | 无 | 无 | 有 | ✅ |
| 角色 `/me/roles` | `/strategy/roles` | mandate 比例、created_at | 非行情数据，`+08:00` | ratio 原样 | 无 | 不需要 | ✅ |
| 打法 `/me/playbooks` | `/strategy/playbooks` | key/version | 非行情数据 | — | 无 | 不需要 | ✅ |
| 订阅 `/me/subscriptions` | `/my/agents/{id}/subscription` | on[]、budget | 非行情数据 | — | 无 | 不需要 | ✅ |
| 本金池 `/capital` | `/my/capital`、`/my/capital/transfers` | total/available/allocated | 实时，transfer `at` `+08:00` | 数字 | 无 | 有（`formatBeijingTime`） | ✅ |
| 账户列表 `/me/accounts` | `/my/accounts` | equity/cash/initial_capital | 实时 | 数字（非字符串） | 无 | 无 | ✅ |
| 账户详情 `/me/accounts/:id` | `/my/accounts/{id}`、`/portfolio/account`、`/portfolio/position|order|trade` | equity、cash、last_price、quote_as_of | 账户实时；持仓按实时行情重估 | 字符串 Decimal，`formatPrice` 正确 | 非默认账户 404 → tab 空白无提示 | 否（`quote_as_of` 未渲染） | ❌ S7/S8 + L4 |
| 通知 `/notifications` | `/my/notifications`、`/my/notifications/unread-count` | created_at | 无数据（`notification` 0 行） | — | 空态 | 未验证 | ⚠️ L7（潜在） |
| 对话 `/chat` | `/rooms`、`/chat/messages`、`/activity` | created_at、last_message_at | 实时 | 时间用 `new Date().toLocaleTimeString`，无时区问题 | 无 | 有 | ✅（除 S5 行情卡） |

## 三、逐条问题

> 复现命令统一约定：
> `B=http://127.0.0.1:8700/api/v1`；`TOKEN` 为开发库用户 `awu` 的 JWT（`principal_subject=3`）；`X-Arena-Agent` 为用户选中的 agent。
> 带身份的例子用 `-H "Authorization: Bearer $TOKEN" -H "X-Arena-Agent: 3"`。

### 问题 1（S1）：指数在盘后仍显示 11-20 的价格，且页面不写日期

- 页面：顶栏指数条（全局）、`/market` 指数卡、`/market/index/:key`
- 复现：

```bash
curl -s "$B/market/index-snapshot"
curl -s "$B/market/index/sh/kline?count=3"
```

- 实际返回：

```json
{"fact":{"trade_date":"2026-11-23","session":"closed","indexes":[
 {"key":"sh","name":"上证指数","price":3533.79,"change_pct":-1.23,
  "as_of":"2026-11-20T15:00:00+08:00","source":"db"}]}}
```

`/market/index/sh/kline` 的最后一根 bar 也是 `trade_date=2026-11-20`。
- 应该是什么：盘后应显示 11-23 的收盘点位（或至少把「数据日 11-20」写在价格旁边）。
- 根因定位：
  - 数据侧：`index_kline` 11-23 共 **0 行**（库里每日 6 行，最新 11-20）。同步用例读自己的库 → 自举，另一 worker 正在修 `backend/app/marketdata/infrastructure/sync_runner.py:148`。
  - 展示侧：`frontend/src/pages/IndexDetailPage.tsx:98` 只打印 `quote.as_of.slice(11,16)`（时分），把 11-20 的 15:00 显示成「行情 db · 15:00」；`frontend/src/components/layout/index-ticker.tsx` 与 `frontend/src/components/market/index-bar.tsx` 完全不渲染 `as_of`/`trade_date`。
- 建议修法：指数卡和指数详情统一渲染「数据日」（`trade_date` 或 `as_of` 的北京日期），过期时（`trade_date < 今日交易日`）加一个「非当日」标记；顺手把 `source` code 映射成中文。

### 问题 2（S2）：板块资金流每个板块都是 0

- 页面：`/market`「板块资金流」
- 复现：`curl -s "$B/market/sector-flow?kind=industry&page_size=3"`
- 实际返回：

```json
{"fact":{"trade_date":"2026-11-23","as_of":"2026-11-23T15:00:00+08:00",
 "boards":[{"board_name":"...","net_inflow":"0","change_pct":"0","amount":"0","up_count":0}],
 "level":{"main_pct":null}}}
```

库对照：`sector_flow_daily` 最新 `trade_date=2026-11-20`（1050 行/日），11-23 无行。
- 应该是什么：当日没有资金流数据时返回 `gap="sector_flow 2026-11-23 未采集"` 且 `net_inflow=null`，前端显示「—」；不该把「没有」写成 0。
- 根因定位：`backend/app/marketdata/infrastructure/db_snapshot.py:230-280 get_sector_flow`——用 `sector_daily` 的最新日（11-23）去查同日的 `sector_flow_daily`（无行），随后把 `net_inflow/change_pct/amount` 填 `Decimal(0)`，并伪造 `as_of=_cn_at(latest, 15:00)`。
- 建议修法：查不到 flow 就返回空列表 + gap，或按「资金流自身的最新日」返回并把 `trade_date` 标成 11-20；前端 `frontend/src/components/market/sector-flow-board.tsx:84,92` 改为 null 时显示「—」。

### 问题 3（S3）：板块榜把 11-20 的涨跌幅和主力净额标成 11-23

- 页面：`/market/sectors`、板块详情 `/market/sector/:code`
- 复现：`curl -s "$B/market/sector-board?kind=industry&page_size=2"`
- 实际返回：

```json
{"fact":{"trade_date":"2026-11-23","boards":[
 {"board_code":"BK1201","board_name":"...","share":0.0861,"crowd":0.997,
  "change_pct":"-0.0576","main_net":"-13034935040.00","amount":null}]}}
```

库对照：`sector_daily` 11-23 的 `BK1201.share=0.0861`；`sector_flow_daily` 11-20 的 `change_pct=-0.0576`、`main_net=-13,034,935,040`。一行里两个日期。
- 应该是什么：`trade_date` 与实际提供涨跌幅/资金的那张表一致（11-20），或明确拆成 `board_trade_date` / `flow_trade_date` 两个字段。
- 根因定位：`backend/app/marketdata/infrastructure/sync_repository.py:1288` 起的 `sector_board_rows`：`latest`（sector_daily 最新）+ `flow_day`（sector_flow_daily 最新）拼装，输出统一 `"trade_date": latest`。板块详情 `backend/app/marketdata/infrastructure/db_snapshot.py` 的 sector profile 走的同一套 SQL（`board.trade_date` 11-23、`change_pct` 来自 11-20）。
- 建议修法：把两个日期都返回，前端分别标注；或在 flow 缺失时把 `change_pct/main_net` 置 null。

### 问题 4（S4）：封板时间显示成 UTC，差 8 小时

- 页面：涨停池 `/market/limit-up`、连板梯队、炸板池、个股详情「首次封板/最后封板」
- 复现：`curl -s "$B/market/limit-up-pool?page_size=1"`、`curl -s "$B/market/limit-up-ladder"`
- 实际返回：

```json
{"trade_date":"2026-11-23","is_final":true,"count":147,
 "stocks":[{"code":"002771","first_limit_time":"2026-11-23T01:25:00+00:00",
            "last_limit_time":"2026-11-23T06:54:33+00:00","as_of":"2026-11-23T15:05:00+08:00"}]}
```

库对照：`zt_pool.first_limit_time` 存的 timestamptz 是 `2026-11-23 01:25:00+00`（= 北京 09:25），正确；序列化丢了时区转换。
- 应该是什么：`2026-11-23T09:25:00+08:00`，页面显示 09:25 / 14:54。
- 根因定位：`backend/app/marketdata/domain/models.py:269`（`ZtStock.to_payload`）与 `:310`（`ZbStock.to_payload`）直接 `.isoformat()`；`frontend/src/lib/format.ts:90 formatTime` 用 `iso.slice(11,16)`；渲染处 `frontend/src/components/market/limit-up-pool-table.tsx:102,105`、`frontend/src/components/market/stock-detail.tsx` 的 `LimitUpCard`（首次/最后封板直接输出原始 ISO）。
- 建议修法：后端 `to_payload` 统一转 `Asia/Shanghai` 再 `isoformat()`（或前端统一走 `formatBeijingTime`）；两者选一，别一处修一处不修。

### 问题 5（S5）：对话行情卡片的涨跌幅少 100 倍

- 页面：`/chat` 消息里的行情卡
- 复现：让 agent 调一次 `quote_get`（或直接看已存在的 quote block），对比 `curl -s "$B/market/quote/600519"`（`change_pct: "-0.0315"`）。
- 实际表现：block 里是 `change_pct: "-0.0315"`，`frontend/src/components/chat/message-blocks.tsx:37-41 fmtPct` 输出 `-0.03%`。
- 应该是什么：`-3.15%`。
- 根因定位：`backend/app/agent/listener/runner.py:613` `"change_pct": payload.get("change_pct")` 把 MCP 的 ratio 原样透传；前端 `fmtPct` 假定输入是百分数（直接 `toFixed(2)` + `%`）。
- 建议修法：在 listener 组装 block 时乘 100 并标注单位（推荐，因为 block schema 没有单位字段），或前端改 `formatRatioPct`。

### 问题 6（S6）：agent 列表「最近在线」早 8 小时

- 页面：`/me/agents`
- 复现：`curl -s -H "Authorization: Bearer $TOKEN" "$B/my/agents"`（不需要 agent 头）
- 实际返回：`"last_seen_at": "2026-11-23T08:36:59.448140+00:00"`（= 北京 16:36）
- 实际显示：`08:36`（同一天，但差 8 小时；跨日会显示成前一天）
- 应该是什么：`16:36`。
- 根因定位：`frontend/src/pages/AgentsPage.tsx:159-160` 用 `formatDate/formatTime`；`frontend/src/lib/format.ts:90-99` 是 `slice(0,10)/slice(11,16)`。
- 建议修法：这两个函数改成 `Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai"})`（`frontend/src/lib/time.ts` 已有），或后端把所有时间统一成 `+08:00` 输出。

### 问题 7（S7）：`/portfolio/account` 忽略 `account_id`，下单面板现金永远取默认账户

- 页面：`/me/accounts/:id` 右侧下单面板
- 复现：

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H "X-Arena-Agent: 4" \
  "$B/portfolio/account?account_id=8"
curl -s -H "Authorization: Bearer $TOKEN" -H "X-Arena-Agent: 4" \
  "$B/portfolio/account?account_id=9"
```

- 实际返回：两次都返回账户 26（`"id":26,"cash":"99000.00"`）；换成 agent 3 请求 `?account_id=17` 返回账户 9。库对照：agent 4 名下只有账户 26，agent 3 名下有 9（默认）和 17。
- 应该是什么：传了 `account_id` 就返回该账户（属于当前用户/agent 才允许，否则 403/404）。
- 根因定位：`backend/app/trading/api/routes.py:77-88 async def get_account(request, identity)` 根本没有 `account_id` 参数；前端在 `frontend/src/lib/trading-queries.ts:31 useAccount(accountId?)` 传了 `account_id`，`frontend/src/components/portfolio/order-panel.tsx:51` 用它显示可用资金。
- 建议修法：路由补 `account_id: int | None = Query(None)` 并透传到 `get_account(...)`；用例层 `resolve_account` 已支持 account_id，只差路由。

### 问题 8（S8）：账户详情页对非默认账户静默空白

- 页面：`/me/accounts/:id` 的持仓/委托/成交 tab
- 复现：用户选 agent 4，打开账户 9；`/portfolio/position?account_id=9` 返回 404 `{"code":404,"data":{"code":"account.not_found"}}`。反过来 agent 3 打开账户 26 同理。
- 实际表现：`positions.data?.fact ?? []` → 空表「暂无持仓」，没有任何错误提示。
- 应该是什么：提示「该账户不属于当前 agent」或自动切到账户所属 agent。
- 根因定位：`frontend/src/pages/AccountDetailPage.tsx:45-49` 用 `useAccountDetail(id)`（正确，按用户域）与 `usePositions(id)/useOrders(50,id)/useTrades(50,id)`（按 agent 域）混用；`:209,:214` 用 `?? []` 吞掉错误。
- 建议修法：这三个接口在用户前端应走用户域（`/my/accounts/{id}/positions|orders|trades`），或页面先校验 `detail.bound_agent_id === 当前 agent` 再请求并给出明确提示。

### 问题 9（M1）：`GET /market/dragon-tiger` 恒 500

- 页面：无（`/market/dragon-tiger` 前端实际走 `/market/lhb/detail`）；MCP 工具/接口层受影响。
- 复现：`curl -s -o /dev/null -w "%{http_code}\n" "$B/market/dragon-tiger"`
- 实际返回：`500`，body `{"code":500,"message":"服务内部错误：AttributeError"}`
- 应该是什么：200 + `{fact,gap}`。
- 根因定位：`backend/app/marketdata/infrastructure/container.py:275` 把 `LockedFirstSnapshot` 当 port 注入 `GetDragonTiger`；`backend/app/marketdata/application/get_snapshot.py:221` 调 `self._port.get_dragon_tiger(...)`；而 `backend/app/marketdata/infrastructure/db_snapshot.py:366-421 class LockedFirstSnapshot` 只实现了 `get_zt_pool/get_zb_pool/get_dt_pool/get_sprint_pool/get_lhb_detail/get_sector_flow`，**没有 `get_dragon_tiger`，也没有 `__getattr__`** → AttributeError。
- 建议修法：给 `LockedFirstSnapshot` 补 `get_dragon_tiger`（读 `lhb_record` 汇总、缺失回退 live），或让 `GetDragonTiger` 复用 `get_lhb_detail`。

### 问题 10（M2）：个股日线停在 11-20，今日日 K 缺失

- 页面：个股详情日线图
- 复现：`curl -s "$B/market/kline/600519?count=3&adjust=qfq"`
- 实际返回：最后一根 `trade_date` 是 `2026-11-20`（close 1485.75 未复权）；`kline_daily` 11-23 只有 1 行（600000，15:09 写入）。
- 库对照：`task_run` 里 `kline-daily` 从 `2026-11-23 08:40:23+00` 起 `status=running`，`finished_at` 为空；同一批 `candidate-score`、`members` 也卡 `running`。
- 应该是什么：盘后 11-23 的全市场日线（约 5,500 行）。
- 根因定位：采集侧（任务卡住/自读自库），不是前端；已知基线「kline-daily 卡 running」。
- 建议修法：随 `sync_runner.py:148` 的修复一起验证；页面在有当日行情、但日线最后一根不是当日时，提示「日线待收盘同步」。

### 问题 11（M3）：竞价页停在 11-20

- 页面：`/market/auction`、首页竞价卡
- 复现：`curl -s "$B/market/auction-board?page_size=2"`
- 实际返回：`"trade_date":"2026-11-20"`，`"captured_at":"2026-11-23T09:25:00+08:00"`（as_of 是抓取时间，不是数据时间——容易被误读为今天）。
- 库对照：`auction_daily` 11-20 有 5523 行，11-23 共 0 行；`task_run.auction-snapshot` 16:40 那次 `status=ok` 但空跑。
- 应该是什么：11-23 的 09:25 快照，或页面明确显示「11-20 快照」并说明今日未采到。
- 根因定位：采集窗口只在 09:25 附近；已知基线「竞价只有 9:25 那一瞬，过了补不回来」。
- 建议修法：页面把「数据日」和「抓取时间」分开显示；采集侧加一个「今日竞价缺失」的 gap 标。

### 问题 12（M4）：`emotion_daily.premium_avg` 历史是百分数、今日是 ratio

- 页面：涨停页切到历史日期时的情绪卡（`formatRatioPct(fact.premium_avg, 2)`）
- 复现：`curl -s "$B/market/emotion?trade_date=2026-11-20"` 与 `curl -s "$B/market/emotion"`
- 实际返回：11-20 `"premium_avg":"-3.4000"`、11-18 `"1.4120"`；11-23 `"premium_avg":"0.0769"`（并出现在 `metrics.premium_avg`）。
- 实际显示：今天 `7.69%`（正确，ratio）；历史日 `-340.00%` / `141.20%`（错）。
- 应该是什么：全表统一 ratio（或统一百分数），前端只乘一次。
- 根因定位：`emotion_daily` 33 行 `premium_avg` 值域 `[-3.4000, 4.9100]`——历史行由旧口径写入（百分数），11-23 由新引擎写入（ratio）；读取侧 `backend/app/marketdata/application/get_snapshot.py` 的 `GetEmotion` 原样透传。
- 建议修法：写侧统一 ratio（或读取时按日期分段兼容），并加一条单测钉住「历史日显示 3.40% 而不是 340%」。

### 问题 13（M5）：板块数量从 1205 掉到 996，sw1/sw2 整体消失

- 页面：`/market/sectors`（板块数变少，用户会以为板块被删了）
- 复现：`curl -s "$B/market/sector-board?kind=industry&page_size=1"`（`count:496`）
- 库对照：

| trade_date | concept | industry | sw1 | sw2 | 合计 |
|---|---|---|---|---|---|
| 2026-11-19 | 554 | 496 | 31 | 124 | 1205 |
| 2026-11-20 | 500 | 496 | — | — | 996 |
| 2026-11-23 | 500 | 496 | — | — | 996 |

- 应该是什么：与 11-19 同口径（1205 行），或文档里明确「不再采 sw1/sw2」。
- 根因定位：`sector_daily` 写入侧（`backend/app/marketdata/infrastructure/sync_repository.py` 的 sector 写入），11-20 起少了 sw1/sw2 和 54 个 concept 板块。
- 建议修法：先确认 sw1/sw2 是否被有意下线（`docs/collection-schedule.md` 没写），再决定补采或从页面口径里删掉。

### 问题 14（M6）：冲刺池收盘后仍 `is_final:false`

- 页面：`/market/limit-up` 冲刺池
- 复现：`curl -s "$B/market/sprint-pool"`
- 实际返回：`{"trade_date":"2026-11-23","is_final":false,"count":56, ...}`（16:39，已过 15:05 定格时间）；页面因此显示「盘中快照」。
- 应该是什么：`is_final:true` 或字段语义改成「冲刺池不设最终态」。
- 根因定位：用例 `backend/app/marketdata/application/get_snapshot.py` 的 `GetSprintPool` 固定 `is_final:false`（或采集侧没写最终标记）；前端 `frontend/src/components/market/limit-up-pool-table.tsx:54-55` 直接按该字段渲染。
- 建议修法：与三池对齐——15:05 后落最终快照；或在页面上说明冲刺池的定格规则。

### 问题 15（M7）：龙虎榜 11-23 未采集（空态文案正确）

- 页面：`/market/dragon-tiger`
- 复现：`curl -s "$B/market/lhb/detail"`
- 实际返回：`{"fact":null,"gap":"本地库没有 2026-11-23 的龙虎榜（16:00 后 sync_marketdata --what lhb）","as_of":"2026-11-23T16:00:00+08:00"}`
- 库对照：`lhb_record`/`lhb_market_stat` 最新 11-20。
- 应该是什么：16:00 后应有 11-23 数据（或明确当天无龙虎榜）。
- 根因定位：采集侧 `lhb` 任务今日未落库（`task_run` 里 11-22 之后无 lhb 记录）。
- 建议修法：把页面 gap 文案升级成显式空态提示（当前 gap 只在 `fact` 为 null 时展示，用户能不能看到取决于组件）；采集侧补跑。

### 问题 16（M8）：个股资金流覆盖从 5573 只掉到 146/199 只

- 页面：暂无（前端没有用 `/market/stock-flow`）；影响 agent 工具与后续功能。
- 复现：`curl -s "$B/market/stock-flow/600519"`（或查表）
- 库对照：`stock_flow` 11-19 = 5573 行、11-20 = 146 行、11-23 = 199 行；`pool_flow` 停在 11-19（1073 行）。
- 应该是什么：全市场每日约 5500 行。
- 根因定位：`flows` 任务从 11-20 起只采到池子并集（与 `kline_minute` 199 只同源），疑似与「自读自库」同因。
- 建议修法：随同步修复一起验证每日行数；在 `docs/collection-schedule.md` 记一条巡检基线（每日行数）。

### 问题 17（M9）：资讯总数两个口径对不上，重复标题多

- 页面：`/market/news`
- 复现：`curl -s "$B/market/news?page_size=1"` 与 `curl -s "$B/market/news/stats"`
- 实际返回：列表 `total:16777`，统计 `total:19480`；同一标题在库里最多 22 行（重复推送/多来源）。
- 应该是什么：两个数字口径一致，或页面分别标注「去重后 / 原始」。
- 根因定位：列表按 `dedupe` 后的视图统计，`news/stats` 直接 `count(*)`；标题重复是采集侧重复入库（`dedupe_key` 只按 id/url，不按标题）。
- 建议修法：`news/stats` 与列表同口径；重复标题按 `(source,title,published_at±)` 合并或折叠。

### 问题 18（L1）：顶栏指数条没有可见的数据日期

- 页面：全局顶栏
- 复现：看 `frontend/src/components/layout/index-ticker.tsx`
- 实际表现：只有 `title`（hover）里有 `item.as_of` 的原始 ISO，价格旁边没有日期/时分。
- 应该是什么：至少一个「数据日 11-20」或「15:00」的可见标注。
- 根因定位：`frontend/src/components/layout/index-ticker.tsx` 只渲染 name/price/change_pct。
- 建议修法：与 S1 一并修；指数条右侧加「数据日」。

### 问题 19（L2）：页面直接显示数据源代码

- 页面：`/market/index/:key`（`行情 db · 15:00`）、个股详情（`行情源 eastmoney`）
- 复现：`frontend/src/pages/IndexDetailPage.tsx:98`、`frontend/src/components/market/stock-detail.tsx`
- 应该是什么：中文（「本地库」「东财」「腾讯」）或只显示时间。
- 建议修法：加一个 `SOURCE_LABEL` 映射。

### 问题 20（L3）：自选页不显示行情时间

- 页面：`/watchlist`
- 复现：`curl -s -H "Authorization: Bearer $TOKEN" "$B/my/watchlist"`（item 有 `created_at/expires_at`）+ `/market/quotes`（有 `as_of`）
- 实际表现：表里只有现价/涨跌幅，没有行情 as_of；`expires_at`（UTC）也没显示。
- 应该是什么：至少表头标一次行情时点（同一批 quote 的 as_of）。
- 根因定位：`frontend/src/components/watchlist/watch-table.tsx` 只渲染 price/change_pct。

### 问题 21（L4）：持仓的「现价/市值」不标行情时点，缺行情时沿用旧价

- 页面：账户详情的持仓 tab
- 复现：`curl -s -H "Authorization: Bearer $TOKEN" -H "X-Arena-Agent: 3" "$B/portfolio/position"`
- 实际返回：行里有 `"quote_as_of":"2026-11-23T..."`；渲染 `frontend/src/components/portfolio/positions-table.tsx` 只用 `last_price/market_value`。
- 应该是什么：表头标「行情时点」，缺 quote 的行标「缺」。
- 根因定位：`backend/app/trading/application/portfolio.py:37-57 _positions_with_price` 在 quote 缺失时 `replace` 不生效，旧 `last_price` 直接当现价（gaps 里有 `{code}:quote.missing`，但前端不展示 gap）。

### 问题 22（L5）：`formatTime/formatDate` 与时间规范冲突

- 位置：`frontend/src/lib/format.ts:90-99`
- 现状：`formatTime = iso.slice(11,16)`，`formatDate = iso.slice(0,10)`；`frontend/src/lib/time.ts` 的文件头明确禁止这么写（UTC 墙钟会差 8 小时）。
- 影响：所有传 UTC 的接口都会被切错（S4/S6 是已经发生的两例；`notification-row.tsx`、`agents/agent-connect-card.tsx:178`、`agent-record-sheet.tsx:49` 有同样风险）。
- 建议修法：两个函数内部改成 `Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",...})`；调用点不动。

### 问题 23（L6）：真实的 0 被渲染成 `-`

- 位置：`frontend/src/components/market/auction-card.tsx:64`、`frontend/src/components/market/pool-mini-card.tsx:55`、`frontend/src/components/market/emotion-trend.tsx:81`
- 现状：`row.change_pct ? formatRatioPct(row.change_pct) : "-"`；涨跌幅恰好为 0（平盘）时显示 `-`。
- 应该是什么：`0` 显示 `0.00%`；只有 `null/undefined` 才显示 `-`。
- 建议修法：改成 `row.change_pct === null || row.change_pct === undefined ? "-" : formatRatioPct(...)`。

### 问题 24（L7）：通知时间可能差 8 小时（无数据，未验证）

- 页面：`/notifications`
- 现状：`notification` 表 0 行，`/my/notifications` 返回空，无法用真数据验证；代码路径 `frontend/src/components/notification/notification-row.tsx:10,37` 用 `formatDate/formatTime`（slice），而通知 `created_at` 是 timestamptz（通常序列化成 UTC）。
- 应该是什么：与 S6 同因，等有数据后按 22 号问题统一修。
- 建议修法：随 L5 一起改，不需要单独动作。

## 四、核对通过的部分

这些查过、确认没问题，列出来免得下次重复查：

- **候选池**：`/analysis/candidates` 11-23、117 只；`score "87.00"`、`seal_pct "4.19"`、`turnover "0.92"` 是百分数，`frontend/src/pages/CandidatesPage.tsx:152,358` 用 `formatPercent` → 4.19% / 0.92%，正确；`score` 的 9 个维度权重加总 100。**（2026-12-11 起 `seal_pct`/`turnover` 改为 ratio，`CandidatesPage.tsx` 已改 `formatRatioPct`——本节是 11-23 的现场记录，保留原文以便对照，现行口径见 `docs/standards/api-contract.md` §5.1 与本文 §五。）**
- **大赛 / 排行榜**：`/contests` 状态由 `phase()` 推导（id 1 → running，id 2 → applying），列表与详情一致；`return_pct` 是 ratio（`-0.000220`），`frontend/src/components/arena/leaderboard-table.tsx:74 formatRatioPct` → `-0.02%`；`equity 99977.99 = cash 98907.99 + market_value 1070.00` 对得上。
- **战绩榜**：`/agent-records` 是 ratio（`win_rate "0.6667"` → 66.7%），`bust_rate` 的 `Number(...)===1` 判定兼容 0/1；当前 `agent_record` 0 行，空列表正确。
- **我的**：`/my/overview` 的 `total_pnl_pct` 是百分数（`-0.5`），`frontend/src/pages/MePage.tsx` 用 `toFixed(2)%` → `-0.50%`，单位一致。
- **本金池**：`/my/capital` 的 `total 1000000 = available 600000 + allocated 400000`；划转记录时间 `+08:00`，`formatBeijingTime` 正确。
- **搜索**：`/market/search` 的 `change_pct "-0.0315"` 是 ratio，`frontend/src/components/layout/global-search.tsx:134,165` 乘 100 后 `formatPercent` → `-3.15%`，正确。
- **涨停/炸板/跌停三池的日期与定格**：`/market/limit-up-pool` 11-23、`is_final:true`、147 只；`/market/broken-board-pool` 24 只；`/market/limit-down-pool` 3 只；与 `zt_pool`/`zb_pool`/`dt_pool` 行数一致。
- **情绪指标定格的现状**：`/market/emotion` 11-23：147 涨停 / 24 炸板 / 3 跌停 / 最高 5 板 / 晋级率 57.14% / 封板率 92.9%，`zt_growth 4.25`（147/28−1，前端 `formatRatioPct` → +425.0%，正确）。这些值 15:05 后定格，盘中会随池子变化——页面没标「定格/盘中」，但数值本身与库一致。
- **板块水位**：`/market/sector-water` 的 `share 0.0861` 是 ratio，`frontend/src/components/market/sector-water-card.tsx` 乘 100 → 8.61%，正确；`main_net/amount/up_count` 为 null 时显示「—」，没有当 0。
- **指数 kline 的 key 与单位**：`/market/index/{sh|sz|cyb|kc50|bj50|hs300}/kline`（参数是 `count`，不是 `days`），`change_pct` 是 ratio，`(pct*100)` 展示正确。
- **资讯时间**：`/market/news` 按 `published_at` 倒序，最新 16:28（今天），`published_at`/`as_of` 都是 `+08:00`，`formatDate/formatTime` 切出来正好是北京时间（这批数据恰好是本地时区）。
- **对话时间**：`/rooms`、`/chat/messages` 的 `created_at` 是 UTC，但 `frontend/src/components/chat/message-bubble.tsx:13-21` 用 `new Date(...).toLocaleTimeString("zh-CN")`，浏览器本地时区换算正确（中国用户不会差 8 小时）。
- **角色 / 打法 / 订阅**：`/strategy/roles`、`/strategy/playbooks`、`/my/agents/{id}/subscription` 都 200，时间 `+08:00`，没有行情数值，不存在单位/日期问题。
- **agent 详情**：`/my/agents/{id}/history|notes|events` 的 `at`/`as_of` 是 `+08:00`，`/my/agents/3/memory`、`/connect`、`/delete-preview` 都正常。
- **账户详情头部**：`/my/accounts/{id}` 的 `equity/cash` 是数字，`/my/accounts` 列表也是数字，`equity = cash + market_value` 一致（账户 9：200000 = 200000 + 0）。

### 复现环境备忘

- 后端：`http://127.0.0.1:8700`，前缀 `/api/v1`，健康检查 `GET /health`。
- 开发库：PostgreSQL `127.0.0.1:5432/ashare_arena`；worktree 没有 `.venv`，查库用 `D:/projects/ashare-arena/backend/.venv/Scripts/python.exe`，`DATABASE_URL` 在 `D:/projects/ashare-arena/backend/.env`。
- 身份：`/my/*` 需要用户 JWT；`/portfolio/*` 需要 `X-Arena-Agent`（用户选中的 agent）。用户 `awu` 名下 agent 3（awu-alpha，账户 9/17）与 agent 4（awu-beta，账户 26）。
- `zt_pool`/`zb_pool`/`dt_pool`/`lhb_record` 是真实表名；`limit_up_pool` 之类不存在，别按猜测的表名查。

## 五、单位口径变更（2026-12-11，item 103）

本文是 **2026-11-23 的现场记录**，保留原文以便对照。此后单位口径统一过一轮，阅读时以本节为准：

| 字段 | 11-23 记录 | 现在 | 影响本文 |
|---|---|---|---|
| `candidates.seal_pct` / `candidates.turnover` | 百分数原值（`4.19` = 4.19%） | **ratio**（`0.0419` = 4.19%） | §二「候选池」行、§四「候选池」条的「`formatPercent` 正确」已作废 |
| `/market/index-snapshot` 的 `indexes[].change_pct` / `overseas[].change_pct` | 百分数原值 | **ratio** | §二「行情首页」「指数详情」行的「两套单位」描述已作废 |
| `/market/search` 的 `indexes[]` / `overseas[]` | 百分数原值（与 `stocks[]` 不一致） | **ratio**（全响应一致） | §四「搜索」条 |
| `sector_flow_daily.main_pct` 在 `SectorFlow.level` 里的键名 | `main_pct` | **`net_inflow_pct`**（与东财实时产线对齐） | §二「行情首页」「板块页」行的「板块资金流全 0」 |
| `emotion_daily.premium_avg` 历史行 | 百分数（读时 `/100` 兼容） | **ratio**（`normalize_pct_columns.py` 可幂等回填） | §四「情绪指标」条 |

现行口径与门禁见 `docs/standards/api-contract.md` §5，逐条处置见 `docs/consistency-audit-2026-11-23.md` §13。
