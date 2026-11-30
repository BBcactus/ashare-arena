---
title: 时间与时区规范
aliases: [Time Standards, 时间规范, 时区]
status: stable
updated: 2026-11-24
tags: [doc/reference, domain/shared, domain/time, doc/standards]
code_anchor: [backend/app/shared/kernel/time.py, frontend/src/lib/time.ts, frontend/src/lib/format.ts]
---

# 时间与时区

> 一句话：**库里存 UTC，出口带 `+08:00`，前端只走 `time.ts`。**
> 违反任何一条的症状都不是报错，是**页面上的时间错了 8 小时，而所有测试都是绿的**。

## 1. 为什么要专门一份文档

时间是本项目历史上**反复出错**的一类缺陷，而且每次的形态都一样：

| 时间 | 缺陷 | 症状 | 修法 |
|---|---|---|---|
| S4（`docs/changelog.md:20`） | 后端出口是 UTC | 涨停池 `first_limit_time` 显示 `"2026-11-23T01:25:00+00:00"`；`/my/agents` 的 `last_seen_at` **早 8 小时** | 新增 `to_beijing_iso()`，出口全量改 |
| S4 后 | 出口对了，但前端还在 `iso.slice(11,16)` | 切片取的是 UTC 墙上时间，**又少 8 小时** | 新增 `frontend/src/lib/time.ts`，禁切片 |
| data-audit（`docs/data-audit-2026-11-23.md:28` 第 ③ 条） | 封板时间按 UTC 切片显示 | 显示 `01:25` 而非 `09:25` | 同 S4 后的修法 |

三次都是「**同一个 8 小时，换了三个位置出现**」。所以规范必须三层同时钉住：**存、出口、显示**。少钉一层，它就从那一层冒出来。

## 2. 库内：一律 UTC

**现状**：Postgres 列类型是 `timestamptz`（`backend/app/shared/infra/columns.py` 的 `TZ = DateTime(timezone=True)`），内部按 UTC 存储。`func.now()` 服务端默认值也是 UTC。

**所以**：

- **不要**把列类型改成 `timestamp`（无时区）。那会静默丢掉时区，之后的 8 小时错误无从追查。
- **写入**可以是 `now_cn()`（`backend/app/shared/kernel/time.py:56` 返回带 `+08:00` 的 aware datetime）——Postgres 会转成 UTC 存。**关键是 aware**，naive datetime 会被当成本地时间。
- **`trade_date` 例外**：它是 `Date` 列，存的是**交易日**这个纯日期概念，跟时区无关。不要给它加时区。

### 2.1 交易日口径：日界、上一交易日、区间归属

四条例规，全都来自「日历上的日盈亏算错了」这一类事故：

1. **日界是北京日界**：`Date` 列存的是**北京自然日**；把 `timestamptz` 归到某一天要 `to_cn(dt).date()`，
   区间查询用 `[combine_cn(start, time.min), combine_cn(end + 1 day, time.min))` 半开区间，不要拿 `date` 直接比 `timestamptz`。
2. **「上一交易日」必须倒推，不能 `- 1 day`**：
   `marketdata/domain/trading_days.previous_trading_day(day)` 从 `day - 1` 往前找到第一个「工作日且不在休市表」的日期。
   跨周末、跨长假（2026 国庆：10-09 的上一交易日是 09-30）都要对，长假期间充值不能算进交易收益。
3. **区间归属按交易日**：日终权益快照只在交易日写行（`account_equity_daily.trade_date`），非交易日没有收盘价，
   写了就是伪数据。周末/节假日发生的出入金归到**下一个交易日**的 `net_flow`，窗口是 `(上一交易日, 当日]`。
4. **日历按北京日期分桶**：UTC 16:30 的条目属于**次日**（`docs/standards/api-contract.md` 的 `at` 出口带 `+08:00`），
   前端 `date` 字段原样显示，不要 `new Date(day.date)` 再取本地日期（时区会把它挪成前一天/后一天）。

## 3. API 出口：一律带 `+08:00`

### 3.1 唯一锚点

`backend/app/shared/kernel/time.py:75`

```python
def to_beijing_iso(dt: datetime | None) -> str | None:
    """带时区的时刻 → 北京时间的 ISO 字符串（`+08:00` 结尾）。"""
```

配套：

| 函数 | 位置 | 作用 |
|---|---|---|
| `CN_TZ` | `time.py:15` | `ZoneInfo("Asia/Shanghai")` |
| `now_utc()` | `time.py:49` | 当前 UTC aware |
| `now_cn()` | `time.py:56` | 当前北京时间 aware |
| `to_cn(dt)` | `time.py:59` | 任意 aware → 北京；**naive 被当上海墙上时间**（`:66` `replace(tzinfo=CN_TZ)`） |
| `to_utc(dt)` | `time.py:70` | 反向 |
| `to_beijing_iso(dt)` | `time.py:75` | **出口唯一入口** |

**入口**：要和 `now` 比较的请求字段（`due_at` / `next_at` …）用 `backend/app/shared/kernel/schemas.py` 的 `AwareDateTime`（`AfterValidator(to_cn)`）——naive 按上海墙上时间补 tzinfo，aware 只做同瞬转换。裸 `datetime` 收进来会让 `naive <= aware` 抛 `TypeError` 变成 500（2026-11-26 的 `wake_schedule` 事故）。

另有一条**半兜底**：`backend/app/shared/kernel/result.py:15-21` 的 `jsonable()` 对 `datetime` 调 `to_cn(value).isoformat()`，且**递归进 dict / list**。所以「把 `datetime` 对象原样放进 payload」确实自动得到 `+08:00`。

> ⚠️ **但它只对「`datetime` 对象」生效。**一旦 payload 里已经写成 `dt.isoformat()`，`jsonable` 看到的是 `str`，**原样放行**——`+00:00` 就这么漏出去的。这是审计 `D1` 的核心，也是本页最容易读错的一句。
>
> 判定：`grep -rn "\.isoformat()" backend/app --include=*.py | grep -v "to_beijing_iso\|to_cn"` —— **2026-11-23 切片后剩 151 处**（切片前 243 处）：93 处进 HTTP 响应的 `datetime` 已改成 `to_beijing_iso`，其余是 `date`（`trade_date.isoformat()`，无害）与日志/审计/DB/去重键等内部用途（B 类，见 `docs/changelog.md` 该切片条目）。`BeijingDateTime`（`backend/app/shared/kernel/schemas.py`）是以后响应模型的标准写法。

### 3.2 出口格式

```
2026-11-23T09:25:00+08:00
2026-11-23T17:04:33+08:00
```

- 秒**必须**有（`%S`），毫秒只有 trace 场景需要（`formatBeijingClockMs`）
- 偏移**必须**是 `+08:00`，不是 `+0800`，不是 `Z`
- 日期字段（`trade_date` / `start_date` / `end_date` / `first_seal` 的 time 部分）**不带时区**

### 3.3 已被覆盖的字段（S4 全量改过）

`docs/changelog.md:20` 记录：`marketdata/domain/models.py` 的 `as_of` / `ingested_at` / `first_limit_time` / `last_limit_time`（涨停池 / 炸板池 / 跌停池 / 龙虎榜 / 板块资金流 / 行情 / K 线）、`identity/application/presence.py` 的 `last_seen_at`、`identity/application/users.py` 的 agent 时刻、`agent/api/listener_routes.py`、通知的 `created_at` / `read_at`。

**新增字段必须同样处理**。判定方式：`grep -n "created_at\|updated_at\|_at\b" <payload builder>` 看有没有裸 `datetime` 直出。

### 3.4 现状例外清单（审计 `D1`：`+00:00` 仍在漏）

**目标态是「出口一律 `+08:00`」，现状没做到。**下面这些 payload 构造器仍在 `.isoformat()` 直出，拿到的就是 `+00:00`（早 8 小时）。**本片只登记，不改**（改代码是后续切片）：

| 文件 | 行 | 字段 | 严重度 |
|---|---|---|---|
| `backend/app/agent/application/chat.py` | `:37`、`:205` | `created_at` | **高**（聊天时间戳，用户直接看） |
| `backend/app/agent/application/turns.py` | `:113`、`:312` | `created_at` | **高** |
| `backend/app/agent/application/rooms.py` | `:537`、`:544` | `recalled_at` | 中 |
| `backend/app/agent/application/watchlist.py` | `:63`、`:64` | `expires_at`、`created_at` | 中 |
| `backend/app/agent/application/workspace.py` | `:130` | `due_at` | **高**（agenda 到期时间） |
| `backend/app/agent/application/wake.py` | `:133` | `due_at` | **高** |
| `backend/app/agent/application/feed.py` | `:232`、`:249`、`:257` | `at`、`last_review`、`expiry` | 中 |
| `backend/app/agent/application/watch_evaluator.py` | `:67`、`:132` | `as_of` | **高**（`as_of` 是三对齐铁律字段） |
| `backend/app/agent/api/admin_agent_routes.py` | `:87`、`:254`、`:373`、`:671` | 多处 | 中 |
| `backend/app/agent/api/routes.py` | `:198`、`:275`、`:491` | `last_review`、`due_at`（错误 detail 内） | 中 |

**为什么记下来而不是直接改**：改法有两种（改成 `to_beijing_iso(...)`，或把 `datetime` 对象原样传给 `jsonable` 让它兜），选哪种取决于该 payload 是否还要被非 HTTP 路径消费（MCP / 内部事件）。**混改会让「有的字段带偏移、有的不带」从 10 处变成 225 处**——比分批修更糟。

**前端**：在这些字段修完之前，**`time.ts` 的 `formatBeijingTime` 用 `Intl.DateTimeFormat({timeZone:"Asia/Shanghai"})` 是安全的**——它对 `+00:00` 和 `+08:00` 都输出正确的北京时间。**这正是不许 `iso.slice(11,16)` 的原因**：切片对 `+00:00` 会切出 UTC 小时（早 8 小时），对 `+08:00` 切出北京小时，**同一个函数两种结果**。走 `time.ts` 就两种都对。

## 4. 前端：只走 `time.ts`

### 4.1 唯一入口

`frontend/src/lib/time.ts` 导出（**时间点格式全部基于 `Intl.DateTimeFormat` + `timeZone: "Asia/Shanghai"`，`hourCycle: "h23"`**）：

| 函数 | 输出 | 用在 |
|---|---|---|
| `formatBeijingTime(iso)` | `18:19` | 表格里的时刻 |
| `formatBeijingTime(iso, {date:true})` | `2026-11-22 18:19` | 详情页 |
| `formatBeijingTime(iso, {date:true, seconds:true})` | `2026-11-22 18:19:05` | 审计、事件 |
| `formatBeijingDate(iso)` | `2026-11-22` | 日期 |
| `formatBeijingMonthDay(iso)` | `11-22` | 顶栏、通知（紧凑位） |
| `formatBeijingHour(iso)` | `18` | 按小时分组 |
| `formatBeijingClockMs(iso)` | `18:19:05.123` | trace 时间线（同秒内分先后） |
| `formatDurationSeconds(seconds)` | `1 分 30 秒` | 已运行时长、会话时长 |
| `elapsedSecondsSince(iso, nowMs?)` | `90` | ISO 起点到当前时刻的整秒数 |

所有函数第二个参数（或唯一参数）是 `fallback`，默认 `"-"`。**空值/非法值返回 fallback，不抛异常，不返回 `NaN`**。

`frontend/src/lib/format.ts` 的 `formatTime(iso)` / `formatDate(iso)` 是薄封装，**新代码直接用 `time.ts`**，`format.ts` 的这两个保留兼容。

### 4.2 禁止清单

| ❌ 禁止 | 为什么 | 正确写法 |
|---|---|---|
| `iso.slice(11, 16)` | 取到的是 **UTC** 墙上时间，少 8 小时 | `formatBeijingTime(iso)` |
| `iso.slice(0, 10)` | 同上，日期可能差一天 | `formatBeijingDate(iso)` |
| `new Date(iso).toLocaleString()` | 用**浏览器时区**，用户不在东八区就错 | `formatBeijingTime(iso, {date:true})` |
| `new Date(iso).toLocaleTimeString("zh-CN")` | 同上（`zh-CN` 不改时区，只改格式） | 同上 |
| 手写 `+8` 小时 | 绕过 `Intl`，历史时区/边界情况错 | `formatBeijingTime` |
| `new Date().toLocaleDateString("en-CA", {timeZone:"Asia/Shanghai"})` 取「今天」 | 能用，但**散落各处**，时区常量重复 | 抽到 `time.ts`（⬜ 待办，见 §6） |

### 4.3 现存违反清单（本片不修，登记给后续切片）

| 位置 | 现状 | 应改成 |
|---|---|---|
| `frontend/src/components/chat/activity-panel.tsx:63` | `at.toLocaleString("zh-CN", {...})` | `formatBeijingTime(iso, {date:true})` |
| `frontend/src/components/chat/activity-panel.tsx:74` | 同上 | 同上 |
| `frontend/src/components/chat/message-bubble.tsx:17` | `date.toLocaleTimeString("zh-CN", ...)` | `formatBeijingTime(iso)` |
| `frontend/src/components/layout/market-clock.tsx:12` | `now.toLocaleTimeString("zh-CN", ...)` | 时钟本身要「当前时刻」，抽 `formatBeijingClock(now)` |
| `frontend/src/components/market/limit-up-board.tsx:18` | `parsed.toLocaleTimeString("zh-CN", ...)` | `formatBeijingTime(iso)` |
| `frontend/src/components/market/stock-detail.tsx:75` | `new Date().toLocaleDateString("en-CA", {timeZone:"Asia/Shanghai"})` | 抽 `todayInBeijing()` |
| `frontend/src/lib/conversation-types.ts:146-172` | 手写 `getMonth`/`getDate` 拼「今天 / 昨天 / M月D日」 | 用 `formatBeijingMonthDay` + 一个 `relativeDayLabel` |
| `frontend/src/lib/conversation-types.ts:149,170` | `date.toLocaleTimeString("zh-CN", {hour,minute})` | `formatBeijingTime(iso)` |
| `frontend/src/pages/AgentsPage.tsx:170` | `equity.toLocaleString("zh-CN", ...)` | 这是**金额**不是时间，应走 `formatAmount` |
| `frontend/src/pages/ArenaPage.tsx:236` | `new Date(fact.updated_at).toLocaleTimeString("zh-CN", ...)` | `formatBeijingTime(fact.updated_at)` |
| `frontend/src/pages/LimitUpPage.tsx:48` | `new Date().toLocaleDateString("en-CA", {timeZone:"Asia/Shanghai"})` | 抽 `todayInBeijing()` |
| `frontend/src/pages/NewsPage.tsx:95` | 同上 | 同上 |
| **`frontend/src/pages/admin/AdminContestsPage.tsx:158`** | **`new Date().toISOString().slice(0, 10)`** —— 取「今天」 | **这是本清单里唯一真错的**：`toISOString()` 是 UTC，北京时间 00:00–08:00 之间取到的是**昨天**。应走 `todayInBeijing()` |

> 说明：`AgentsPage.tsx:170` 是**误报类型**——它不是时间问题，是把金额当数字格式化，归 [api-contract](api-contract.md) §6 管。列在这里是为了让扫描脚本一次跑完。
>
> 但 **`AdminContestsPage.tsx:158` 不是误报**，它是真的会在早上 8 点前把赛事日期填成昨天。上面 11 处 `toLocale*` 大多只是「散落」，这一处是「错」。**修的时候先修它。**

**注意 `toLocaleString("zh-CN", {timeZone: "Asia/Shanghai"})` 本身不完全错**——它指定了时区。错在**散落**：同一个时区常量在 5 个文件里各写一遍，改一次要改五处，且没有统一 fallback。**规范仍然是：走 `time.ts`。**

## 5. 时间字段总表

四列：**字段 → 存什么 → 出口长什么样 → 前端怎么显示**。

| 字段 | 存什么 | 出口 | 前端 |
|---|---|---|---|
| `trade_date` | `Date`（交易日） | `"2026-11-23"` | **原样显示**，不要 `new Date()` |
| `start_date` / `end_date` | `Date`（赛事起止） | `"2026-11-23"` | 原样 |
| `as_of` | `timestamptz`（业务时点） | `"2026-11-23T15:00:00+08:00"` | `formatBeijingTime(v, {date:true})`；页面标「数据截至」用这个 |
| `ingested_at` | `timestamptz`（采集时刻） | 同上 | `formatBeijingTime(v, {date:true, seconds:true})` |
| `created_at` / `updated_at` | `timestamptz`（写入时刻） | 同上 | `formatBeijingTime(v, {date:true})` |
| `due_at` | `timestamptz`（agenda 截止） | 同上 | `formatBeijingTime(v, {date:true})` |
| `expiry` | `timestamptz \| null`（plan 失效） | 同上 | 空值走 fallback |
| `first_seal` | `time \| null`（**只有时刻**） | `"09:25:00"` | `formatBeijingTime("1970-01-01T" + v)` **不行**——直接原样显示 `v.slice(0,5)`？见下 |
| `first_limit_time` / `last_limit_time` | `timestamptz \| null`（首封/末封时刻） | `"2026-11-23T09:25:00+08:00"` | `formatBeijingTime(v)` → `09:25` |
| `run_after` | `timestamptz \| null`（最早可唤醒） | 同上 | `formatBeijingTime(v, {date:true})` |
| `claimed_at` / `filled_at` / `cancelled_at` / `expired_at` / `settled_at` / `read_at` / `last_login_at` / `last_seen_at` / `engine_bound_at` / `last_heartbeat_at` / `ended_at` / `started_at` | `timestamptz \| null` | 同上 | 空值 → `-` |
| `traded_at` / `submitted_at` | `timestamptz` | 同上 | 成交/委托时间 |

**`first_seal` 的特殊处理**：它是 `time` 类型，后端用 `strftime("%H:%M:%S")` 转成 `"09:25:00"`（`backend/app/analysis/infrastructure/repository.py:169`）。**它已经是北京时间字符串，不需要再做时区转换**。显示用 `v.slice(0, 5)` 得到 `09:25`——这是**唯一允许切片**的场景，因为**没有时区**。为避免歧义，`time.ts` 应加一个 `formatClock(value: string)` 函数（⬜ 待办）。

## 6. 判定与门闸

### 6.1 自查三问

1. **这个值是从后端来的 `datetime` 吗？** → 走 `time.ts`，不切片。
2. **这个值是 `date` 还是 `time`？** → `date` 原样；`time`（`first_seal`）已经是北京时间，不转换。
3. **我要显示的是「数据时间」还是「记录时间」？** → 数据时间用 `as_of`，记录时间用 `created_at`。**不要混**。

### 6.2 本规范由什么保证

| 规范 | 现状 | 应该写成什么 |
|---|---|---|
| 前端不出现 `toLocale*` 渲染时间 | ✅ `npm run lint`（`frontend/scripts/lint-time-usage.mjs`）0 违规；item 106 把 §4.3 的 11 处迁到 `time.ts` 后，脚本删掉了 `ERROR_FILES`/warn 这一档，现在任何违规都退出码 1（CI 也跑） | 保持；新增时间显示一律走 `time.ts` |
| 前端不出现 `iso.slice(11` / `toISOString().slice(0,10)` | ✅ 同上脚本强制（现存 0；`AdminContestsPage.tsx:158` 的 UTC 切片已改 `beijingToday()`） | 保持 |
| 后端所有 datetime 出口带 `+08:00` | ✅ `backend/tests/test_data_quality_fixes.py`（33 条）+ 新增 `backend/tests/test_serialization_contract.py`（5 条，走 ASGITransport 断言整包时间以 `+08:00` 结尾） | 新增 domain 时同步加断言 |
| `trade_date` 不带时间 | ✅ 靠 `Date` 列类型 | 保持 |
| 时区常量只有一处 | ⬜ 现存 5 处 `"Asia/Shanghai"` 字面量 | 抽 `todayInBeijing()` / `formatClock()` 进 `time.ts`，扫描脚本断言字面量只出现 1 次 |

**现有门闸**：后端两条（`test_data_quality_fixes.py` 盯时刻串格式、`test_serialization_contract.py` 盯端点出口）；前端一条（`scripts/lint-time-usage.mjs`，零依赖——本仓库没有 eslint 依赖/配置，装它等于新增依赖，所以用 Node 脚本实现同一规则）。item 106 之后 `toLocale*` 与时间串切片都是 0 违规，脚本对**任何**违规退出码 1，CI 的 `npm run lint` 会拦。
