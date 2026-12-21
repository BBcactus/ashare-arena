---
title: 事件中心分层与联动闭环展示（设计）
aliases: [event-hub-layered, 事件中心分层, 事件闭环视图, 投递矩阵, 唤醒流水]
status: draft
updated: 2026-12-03
tags: [domain/events, domain/shared, domain/agent, doc/design]
code_anchor: [backend/app/shared/events/infrastructure/models.py, backend/app/shared/events/domain/matching.py, backend/app/shared/events/domain/admin.py, backend/app/shared/events/application/publish.py, backend/app/shared/events/application/admin.py, backend/app/shared/events/application/wake.py, backend/app/shared/events/application/subscription.py, backend/app/shared/events/infrastructure/sql_store.py, backend/app/shared/events/api/admin_events_routes.py, backend/app/shared/events/api/subscription_routes.py, backend/app/agent/infrastructure/feed_repository.py, backend/app/agent/application/history.py, backend/app/agent/api/admin_agent_routes.py, frontend/src/admin-v2/pages/events/EventsPage.tsx, frontend/src/admin-v2/pages/overview/OverviewPage.tsx, frontend/src/components/agents/subscription-detail.tsx, frontend/src/components/agents/agent-dynamic.tsx, frontend/src/admin-v2/routes.tsx, frontend/src/lib/user-queries.ts]
---

# 事件中心分层与联动闭环展示（设计）

## 0. 一句话

**现在存储里有「事件」和「结果」，缺的是「为什么」**：一条事件为什么叫醒了 A 没叫醒 B、B 是被预算拦下还是根本没订阅——这份判断在发布进程的内存里，落库的只有半边（`wake_queue` / `subscription_skip`）。所以菜单分不分层不解决问题；先把「一条事件 × 每个候选消费者」的这一行数据补齐，两层（管理端总事件中心 + agent 唤醒流水）才立得起来。

结论速览：

| 问题 | 结论 |
|---|---|
| 闭环现在能不能查出来 | **能拼，不能一屏看**。事件→入队→唤醒→处理可用 `wake_queue` + `run_record.session_id` 拼出，但后台接口只查到 `wake_queue` 为止；「未投递」的四种原因（未订阅 / 被定向排除 / 级别上限 / 主角收敛）**完全不落库** |
| 两层还是三层 | **两层**。第三层（room / 用户 / 时间线）是**视图维度**不是权限边界，做成层会造出第三个空壳导航 |
| 五态（produced→…→acked）现状缺哪几态 | `produced` 齐；`delivered` / `claimed` / `consumed` / `acked` **只有订阅路径、且只有队列状态没有时间线**；事件级 `consumed/acked` 仅资讯批有 |
| 先做什么 | 不改表：事件详情加「投递矩阵」聚合接口（事件 × agent × 状态 × 原因 × 运行结果）；再接 `event_delivery` |

## 1. 现状：存储

### 1.1 六张表的分工

```mermaid
flowchart LR
    E[("event<br/>append-only 事实")]
    P[("wake_policy<br/>agent 的订阅声明")]
    Q[("wake_queue<br/>唤醒项，可被认领")]
    B[("news_batch_event<br/>资讯批成员")]
    S[("subscription_skip<br/>发布时跳过的原因")]
    R[("run_record<br/>一轮执行账")]
    E -->|发布时按 P 匹配| Q
    E -->|资讯成批| B
    B --> Q
    E -->|有资格但没入队| S
    Q -->|session_id = wake:id| R
```

一句话分工：`event` 是「发生了什么」，`wake_policy` 是「谁想被什么叫醒」，`wake_queue` 是「叫醒这件事本身」（可调度、可重试、可死信），`news_batch_event` 是「一次唤醒带走的资讯成员」，`subscription_skip` 是「够资格但这次没叫」，`run_record` 是「叫醒之后干了什么、花了多少」。

### 1.2 逐表字段与生命周期

| 表 | 关键字段（`backend/app/shared/events/infrastructure/models.py`） | 生命周期 |
|---|---|---|
| `event` | `id`、`type`、`severity`(0/1/2)、`subject_type`/`subject_id`、`payload` jsonb、`dedupe_key` UNIQUE、`origin`、`trace_id`、`as_of`、`created_at`（:39-51） | **append-only，没有 status/consumer 列**。`as_of` 是事实时点，`created_at` 是入库时点（本表没有单独的 `ingested_at`，双时间戳的第二列就是 `created_at`，见 `../data-model.md` §event）。重复 `dedupe_key` 直接返回原事件（`sql_store.py:330` `append`） |
| `wake_policy` | `agent_id` PK、`subscribe_on` jsonb（列名 `on`）、`subscribe_where` jsonb（列名 `where`）、`priority`、`budget` jsonb（:57-68）；`budget` 内含 `max_wakes_per_day` / `max_tokens_per_day` / `coalesce_ms` / `quiet_hours` / `cooldown_seconds_by_type` / `max_severity` | 每 agent **一行**，整条替换式写入（`../event-subscription-flow.md` §3）。新建 agent 默认订 7 个 P0 类型、预算 100 次/1 亿 token/静默 23–08（`backend/app/identity/application/agents.py:52-56`、`:192`）。改订阅**只影响之后的匹配**，旧队列另有状态 |
| `subscription_skip` | 主键 `(agent_id, event_id)`、`reason`、`digest_delivered_at`（:76-97） | 只在**发布时**写，且**只写 owner 可披露的可见原因**（`publish.py:444-452`）：重放防回灌 `reflow`、静默 `quiet_hours`、日唤醒数 `wake_budget`、token `token_budget`、同类冷却 `wake_cooldown`、已有排队 `coalesced`、唯一键冲突 `enqueue_conflict`。`skipped`（认领时被预算拦）**不在本表** |
| `wake_queue` | `id`、`agent_id`、`event_id`、`priority`（队列刻度，越大越急）、`status`、`attempts`、`run_after`、`claimed_at`、`created_at`、`item_receipts`（:103-122）；唯一键 `(event_id, agent_id)` | `queued → claimed → running → done / dead / discarded`，另有两种非失败终态 `coalesced`（并入资讯批）、`skipped`（认领时被 token 硬闸拦，`wake.py` ClaimWakes）。**状态是就地更新，没有历史行**：`claimed_at` 被每次重试覆盖，`attempts` 只留计数 |
| `news_batch_event` | 主键 `(agent_id, event_id)`、`wake_id`、`outcome`、`summary`（:128-140） | 资讯成批时写；认领后成员集合冻结，整批共享 `wake_queue.status`。`outcome` 是全库**唯一的事件级回执**（listener 0.8.0 逐项上报，`sql_store.py:654` `event_receipts_for`） |
| `run_record` | `id`、`agent_id`、`session_id`、`state`、`outcome`(acted/noop/blocked/partial)、`failure_reason`、`token_*`、`room_id`、`origin`、`access`、`started_at`、`ended_at`、`last_heartbeat_at`（:145-203） | 一次认领开一轮；**没有 `event_id` / `wake_id` 列**，唯一关联是 `session_id = "wake:{wake_id}"`（`wake.py` `session_of`，读取侧靠 `feed_repository.py:36-39` 字符串解析） |

### 1.3 发布那一刻的「瞬时知识」去哪了

`PublishEvent.execute` 的循环对每个 policy 得出五选一的匹配结论，然后决定入队 / 成批 / 跳过（`backend/app/shared/events/application/publish.py:205-460`）：

| 匹配结论（`matching.py:33-41` `MatchOutcome`） | 发布侧动作 | 落库位置 |
|---|---|---|
| `MATCH` 且过完所有闸 | `enqueue_wake` 或加入资讯批 | `wake_queue` / `news_batch_event` |
| `REFLOW` / 静默 / 两级预算 / 冷却 / 合并 / 键冲突 | `skip(reason)` | `subscription_skip.reason`（情报可见的那部分） |
| `UNSUBSCRIBED`（类型或 `where` 不匹配） | `continue`，**不写任何记录**（`publish.py:299-308` 明确注释「与 where 不匹配同口径——不算唤醒被跳过」） | **无** |
| `TARGETED_AWAY`（定向给了别人） | 同上 `continue` | **无** |
| `SEVERITY_CAPPED`（比订阅的 `max_severity` 更吵） | 同上 `continue` | **无** |
| `scoped_out`（交易/风控按账户绑定收敛，主角不是它） | `skip(SKIP_SCOPED_OUT)`，但**在写表前被过滤掉**（`publish.py:446-448`：不能出现在其他 owner 的订阅明细里） | **无** |

`PublishReceipt` 带着完整 `skipped_reasons` 返回（`publish.py:457-465`），但它是内存对象；通用 HTTP 回执只回 `woken_agents` / `batched_agents` / `skipped_agents` 三个 id 列表，不回原因。

**这就是散乱的根：数据库只存了「投递成功」的答卷，没存「为什么没投」的答案。**

### 1.4 闭环可查性：逐段判断

用户问的链路是「一条事件 → 匹配了哪些订阅 → 入了谁的队 → 唤醒了谁 → 干了什么」。逐段看：

| 环节 | 现状能查到什么 | 证据（file:line） | 缺什么 |
|---|---|---|---|
| ① 事实存在 | 完整 | `event` 表；后台 `GET /admin/events`（`api/admin_events_routes.py:219`） | — |
| ② 谁「应该」收（当时匹配） | **只能按当前策略重算**。匹配算法是纯函数，可对任意 policy × event 复算，但算出来的是「现在」不是「当时」 | `matching.py:96-115` `match_subscription`、`:117` `subscription_covers`；后台订阅过滤就是用它（`application/admin.py:536-606`） | 当时的匹配结果、命中的 **哪一条 `on` pattern**、`where` 哪个条件挡下的——都没存 |
| ③ 谁真的入了队 | 完整：`wake_queue(event_id, agent_id)`；资讯批成员在 `news_batch_event` | `sql_store.py:946` `list_wakes_for_event`、`:949` `list_wakes_for_events` | 合并进别人的队列（普通事件 `coalesced`）只有 `subscription_skip` 一行原因，没有指向它并入的那条队列项 |
| ④ 谁被跳过、为什么 | **半边**：7 种原因有行，4 种（未订阅 / 定向排除 / 级别上限 / 主角收敛）无行 | 同 1.3；后台事件检索的 `agent` 过滤只走「投递过的」子查询（`sql_store.py:247-285`），**筛不出「订阅了但被跳过」** | 上述四种的落库，以及「跳过发生在哪一时刻」 |
| ⑤ 唤醒是否被认领/执行 | 需要两步 join：`wake_queue.status` + `run_record`（`session_id` 解析） | `wake.py` `session_of`；`sql_store.py:1174` `get_run_by_session`；`feed_repository.py:171-198` `_triggers` 是这个 join 的现成实现 | **后台没有这个 join**：`GetAdminEvent` 只查 `list_wakes_for_event`（`application/admin.py:193-206`），返回 wake 状态就停 |
| ⑥ agent 干了什么 | 轮级：`run_record.outcome` + 该轮产出（笔记/计划/议程，**按时间窗就近归属**） | `application/history.py:36-81` `run_item`；`feed_repository.py:200-216` 时间窗 | 事件级回执只有资讯批（`news_batch_event.outcome`）；普通单事件轮的 outcome 只能当「这条事件的结果」用（一轮通常只带一条事件，多事件只在资讯批与静默摘要情形） |
| ⑦ 反向（从 agent 看「我为什么没醒」） | owner 侧 `GET /my/agents/{id}/subscription/types/{type}/events` 拼出「队列 ∪ 跳过」 | `subscription_routes.py:279`；`sql_store.py:688` `subscription_history` | 同 ④；且来源标注「旧唤醒/人工重放也可回查」——所以这一行既可能是发布投递也可能是重放，**看不出来源** |

**结论：闭环「能拼出来，不能一屏看出来」。** 拼的成本是：看事件 → 抄 `event_id` → 去订阅页找同类 → 去 agent 动态里翻触发事件 → 再猜哪一步断的。缺的不是查询能力，是「一条事件的所有消费者」这个视角。

### 1.5 与五态回执的差距

对照 `agent-room-event-hub.md` §3.5.2 的 `produced → delivered → claimed → consumed → acked`：

| 五态 | 现状落点 | 缺什么 |
|---|---|---|
| `produced` | ✅ `event` INSERT | — |
| `delivered` | ⚠️ `wake_queue` 行 = 订阅型投递；`news_batch_event` = 批量成员。**状态会被后续覆盖**（`done`/`dead`），投递事实没有独立时间线；广播/定向之外没有「未投递」行 | 一行一条「事件 × 消费者」的投递记录（含 `skipped` + reason），与调度状态解耦 |
| `claimed` | ⚠️ `wake_queue.claimed_at`，重试即覆盖，只剩最近一次 | 每次认领的时间线（现状 `attempts` 只有计数） |
| `consumed` | ⚠️ 轮级 `run_record.ended_at`；事件级仅资讯批 `news_batch_event.outcome` | 事件级 `consumed_at`，尤其「同一轮带多条事件」时逐条的结果 |
| `acked` | ⚠️ `run_record.outcome`（含 `noop`）；事件级仅资讯批 | `acked_at` 时间戳（现在只有轮级 `ended_at`），以及 noop 的事件级归属 |

五态之外还缺三个维度（现状 `wake_queue` 也答不出）：

1. **投递方式**：订阅 / 定向（`payload.target_agent_id`）/ 广播（room）/ 人工重放；
2. **命中的订阅**：`on` 里哪条 pattern、`where` 是否匹配；
3. **未投递原因**：见 1.3 的四种无记录情形。

`event_delivery` 要补的就是这三条 + 五态的时间线，不能只补五态。

## 2. 现状：展示

### 2.1 管理端（admin）

| 面 | 入口 / 组件 | 后端 | 看到什么 |
|---|---|---|---|
| 事件检索 | `frontend/src/pages/admin/AdminEventsPage.tsx:165` `EventsTab`（`/admin/events`，导航 `frontend/src/components/admin/admin-nav.ts:133-143`） | `GET /admin/events`（`api/admin_events_routes.py:219`） | 表格：时间 / 类型 / 级别 / 对象 / 来源 / **投递徽章** / 展开。筛选：类型 / 级别 / agent / trace_id / dedupe_key / 时间。列表**没有 payload，也没有结果** |
| 投递徽章 | `AdminEventsPage.tsx:1368` `DeliveryBadges` | `domain/admin.py:31-47` `delivery_summary` | 四个计数：待 `pending`(queued/claimed/running) / 投 `delivered`(done/coalesced) / 失 `failed`(dead) / 弃 `discarded`，未知落 `unknown`。**聚合掉了「为什么」**，且把 `done` 叫「已投递」（其实是「已终结」） |
| 事件详情 | `AdminEventsPage.tsx:394` `EventDetail` | `GET /admin/events/{id}`（`application/admin.py:188-206`） | DeliveryBadges + dedupe + trace + 「查看订阅者」+「重放」；wake 表：agent `#id` / 优先级 / 状态 / 重试 / 入队时间；下方原始 payload。**无 agent 名字、无命中订阅、无运行结果、无为什么** |
| 死信 | `AdminEventsPage.tsx:533` `DeadLettersTab` | `/admin/events/dead-letters*` | 重投 / 标记丢弃（丢弃必须 reason） |
| 订阅（只读） | `AdminEventsPage.tsx:789` `SubscriptionsTab` → `:972` `SubscriptionDetail` | `GET /admin/events/subscriptions`（`admin_events_routes.py:253`）、`/{agent_id}`（`:290`） | 卡片：agent + `on` 模式 + 预算 + `where`；抽屉：`matched_event_types` + 最近 10 条唤醒。**和事件页唯一的联动是按类型过滤** |
| Agent 详情 · 订阅 tab | `frontend/src/pages/admin/AdminAgentSubscriptionsTab.tsx` | `GET /admin/agents/{id}/subscriptions` | 订阅了哪些模式、来源（角色/打法/手动）、预算 |
| 首页 | `frontend/src/pages/admin/AdminDashboardPage.tsx:94,126,149` | `backend/app/agent/api/admin_agent_routes.py:314` 每 agent `pending_events` / `dead_events` | 「待处理唤醒」「死信待处理」「Agent 队列积压」三个计数。**只有数量，没有明细，也没有事件维度的入口** |

### 2.2 agent / owner 侧

| 入口 | 组件 | 数据 | 看到什么 |
|---|---|---|---|
| 订阅（配置 + 投递记录） | `frontend/src/components/agents/subscription-detail.tsx:74` `DeliveryHistory`（agent 详情「订阅」分区抽屉） | `useSubscriptionDeliveries`（`frontend/src/lib/user-queries.ts:606`）→ `/my/agents/{id}/subscription/types/{type}/events` | 按**事件类型**分页的「投递记录」：:46 `DeliveryRow` 一行 = 一条事件（标题 / 状态徽章 / 唤醒 #id / 入队时间 / 同批条数 / `event_receipt` 本条结果 / 认领时间 / skip_reason / payload） |
| 动态（行动） | `frontend/src/components/agents/agent-dynamic.tsx:333` `RunRow`、`:408` `RunExpanded` | `/my/agents/{id}/actions` + `/notes`（`agent-dynamic-queries.ts:21` 内存合流） | 一行 = 一轮执行：时间 + 触发事件标题 + state/outcome/时长 + 该轮产出；展开看 run_id / wake_id / token / 完整记录 |
| 事件 | `/my/agents/{id}/events`（`docs/my-agent.md` §2、§3） | `event` ∪ `wake_queue` 投递 | 事件条目（中文短标题 + payload + related） |

三者的错位很清楚：**「我订阅了什么」在一个抽屉里，「我被叫醒了没」在按类型分页的列表里，「我醒来干了什么」在另一个 tab 的按轮列表里**——三处都不以「一条事件」为主键，所以串不起来。

### 2.3 展示层的六个问题

1. **投递状态语义被压扁**（`domain/admin.py:31-47` + `AdminEventsPage.tsx:1368`）：pending/delivered/failed/discarded 四个计数，把「预算拦下」「静默」「冷却」「死信」揉成「失/待」，事件详情又只剩 wake 状态列，用户看不到「为什么没投」。
2. **事件详情停在队列**：`application/admin.py:193-206` 不查 `run_record`，也不查 agent 名字，所以看到的是 `#<uuid>` 和 `queued`，而不是「交易员A 已执行 · 有动作」。
3. **同一现象三种词**：`wake_status`（订阅抽屉，`subscription-detail.tsx:46-70`）、`run.state/outcome`（动态页，`agent-dynamic.tsx:350`）、`delivery` 三档（后台徽章）各自翻译，三处字典不共享（跳过原因的中文文案甚至只在前端 `subscription-detail.tsx:27-35`）。
4. **「没人订阅」是最坏的错误答案**：`EventDetail` 在 `wakes.length === 0` 时直接写「没有 agent 订阅这条事件」（`AdminEventsPage.tsx:458`），把「没人订阅」「订阅了但被预算/静默/定向拦下」「订阅了但被重放跳过」混成一句。这与 `admin-console.md` §3.6 里已经踩过的坑（订阅过滤必须走 `match_subscription`，不能用 SQL 精确匹配）是同一种错误：把「查不到」当成「不存在」。
5. **反查链断在人工操作**：从 agent 侧想知道「这类事件为什么没叫醒我」，得去订阅抽屉翻（只有 owner 可见的跳过）；从事件侧想知道「谁订了」，得按类型跳到订阅 tab 再自己对照 payload。没有一处是「点一下就到对面」。
6. **历史不可重放**：`wake_queue` 就地更新、`subscription_skip` 只记发布时、`run_record` 只有轮级结果，所以「三天前那条事件当时到底叫醒了谁」永远答不出——只能给「按当前订阅重算」。

## 3. 分层设计

### 3.1 划分原则：按「访问主体 + 权限边界」分层，不按「信息类型」

现在的导航是**按信息类型**切（事件 / 订阅 / agent / 死信），而用户的心智是**按主体**：「平台发生了什么」和「我那一个 agent 发生了什么」。信息类型是无权边界的正交维度，做成并列菜单只会让人在四个页面之间搬运 `event_id`。

所以层的定义是：**一层 = 一个访问主体 × 一套权限边界 × 一个纵轴主键**。

| 层 | 访问主体 | 权限边界 | 纵轴主键 | 一屏回答 |
|---|---|---|---|---|
| **L1 总事件中心**（admin） | 管理员 | 跨 owner、全量 payload、可重放/丢弃 | `event`（事实） | 平台今天发生了什么；哪条事件投递不健康 |
| **L2 agent 事件中心**（owner 视角） | agent 的 owner | 仅自己的 agent，别人的一律 404（`docs/my-agent.md` §6） | `agent`（这个 agent 的一生） | 我这个 agent 是被什么叫醒的、醒来做了什么、为什么没醒 |

agent 自己（通过 MCP / `GET /api/v1/events`）不是第三层：它读的是**自己的队列与事件**，属于 L2 的数据源，不是 UI 层。

### 3.2 L1：总事件中心（admin）

**看什么**

- 顶部三个健康指标（现有首页已有计数，`AdminDashboardPage.tsx:126-127`）：今日事件量、投递失败/死信、待处理队列——但每个都能点进**带筛选的事件流**，而不是停在数字。
- 主体：事件流（现有 `EventsTab`）+ 每行「投递」列改成**分布条**（已收 N / 跳过 M / 失败 K），点开进详情。
- 详情：**投递矩阵**（§4.1）——这一层真正的增量。
- 反向入口：从「订阅」tab 保留「谁订阅了这类事件」，但补一句「其中哪些本次没投，为什么」（P0 用当前策略重算并标注，P1 读 `event_delivery`）。

**边界**

- 可以看全量 payload、跨 owner、可重放 / 丢弃（现有权限不变）。
- 不做「编辑别人的订阅」——`admin-console.md` §3.6 已明确写入口跳 agent 详情，维持。
- 不在 L1 展示 agent 的笔记/记忆正文（那是 L2 与 agent 自己的事）；L1 只给「该轮产出的标题 + 跳转」。

### 3.3 L2：agent 事件中心（owner 视角）

**看什么**

一条以**唤醒**为主键的流水（现状是「事件 tab」与「动态 tab」两张表）：

```
12:00:03  market.limit_up 涨停   → 唤醒 #88 → 有动作 买入 600000 · 42s · 8.2k token
11:30:00  human.directive 指令   → 唤醒 #87 → 无动作（noop）
11:15:00  market.news_flash 资讯 → 未叫醒（静默 23:00–08:00 外 · 已并入 #86 批，共 3 条）
```

行内三段对应现状三个来源：事件（`/events`）、唤醒（`wake_queue`）、执行 + 产出（`/actions`）。行上挂 `event_id` / `wake_id` / `run_id` 三个可点 id，点开就是「这一轮到底发生了什么」（现成的 `RunExpanded` + 事件条目）。

**边界**

- 只看自己的 agent；归属判断在 SQL 层（`docs/my-agent.md` §6），前端不做权限判断。
- **不冒出新视角**：`docs/my-agent.md` §4 已定死「管理 / 事件 / 行动 / 日记 / 记忆 / 任务」。本设计只做两件事：把「事件」与「行动」合成一条「唤醒流水」（事件是原因、行动是结果，本来就是一件事的两面），「订阅」分区从「配置 + 投递记录」瘦身为**纯配置 + 一句「为什么没叫醒我」的入口**。日记 / 记忆 / 任务不动。
- 不显示别的 agent 的存在（跨用户场景下「这条事件也叫醒了别人」属于平台侧信息，只在 L1 出现）。

### 3.4 第三层不做：room / 用户 / 时间线是「视图维度」

| 候选第三层 | 为什么不立层 | 落地方式 |
|---|---|---|
| **room** | room 会话的归属就是 owner，没有独立权限边界；`room.*` 目前只有 `room.digest` / `room.message` / `room.mention` 三个类型（`domain/catalog.py:102-110`），且事件可见性暂时只按归属判定，做成层会是空导航 | L1 增加「按 room」过滤（`payload.room_id`，`sql_store.py:435-455` 已有按 room 计数的实现）；room 内时间线归对话页，不归事件中心 |
| **用户（owner）** | owner 层 = L2 的权限边界本身，二者完全重叠；再分一层就是把 L2 复制一遍 | L2 顶部按 agent 切换 + `/my/activity` 跨 agent 流（已存在，`docs/my-agent.md` §2） |
| **时间线** | 时间线是**视图模式**不是数据层；动态页已有 list/calendar 两种视图（`frontend/src/lib/agent-tabs.ts` `DYNAMIC_VIEWS`） | 作为 L1 / L2 共用的视图切换（列表 / 日历 / 泳道），不占导航 |

**明确建议：两层。** 第三层要等出现**真正的权限边界**再谈——即跨用户 room 里「房内可见、房外不可见」落地那天（`agent-room-event-hub.md` Phase 2）；那时 room 才有资格做层，现在做是给空功能造导航。

## 4. 联动闭环展示设计

### 4.1 主视图：事件详情 = 一屏三段

事件详情从「payload + wake 状态列」扩成三段（同一抽屉，自上而下）：

```
┌ 事实 ────────────────────────────────────────────────┐
│ 12:00:03  market.limit_up  P1  涨停  600000  origin=rule  trace=…  │
│ dedupe_key=…  重放 │ 查看订阅者 ›                                    │
├ 投递（一条事件 × 每个候选消费者一行）───────────────────────────┤
│ agent      命中订阅   闸门      投递                 唤醒#  运行#  结果       │
│ 交易员A    market.*   通过      已入队 12:00:03      #88    #901   有动作·买入 42s │
│ 交易员B    market.*   冷却30s   未唤醒（同类唤醒已排队）  —      —      —        │
│ 交易员C    risk.*     未订阅    未唤醒（按当前订阅重算）  —      —      —        │
│ 交易员D    market.*   静默      未唤醒（23:00–08:00）    —      —      —        │
├ 处理（选中行展开）──────────────────────────────────┤
│ 唤醒 #88 · 认领 12:00:05 · 收尾 12:00:47 · token 8.2k              │
│ 产出：笔记「…」/ 计划「…」         完整记录 ›（跳 agent 动态）        │
│ payload JSON（折叠）                                                │
└──────────────────────────────────────────────────────┘
```

设计要点（按前端规范 §0.1，不写说明书）：

- 「闸门」列只有 code 与时长（`冷却 30s` / `静默` / `未订阅`），不写「本条事件因为…所以…」的解释句；口径反直觉的只有一处必须写：**「按当前订阅重算」**——不写就是撒谎，写着是「当时 vs 现在」的分界（详见 4.3）。
- 已投递行的「结果」直接显示 `acted/noop/blocked/partial` 的中文，和 L2 用同一份词表（§8），不再出现「投递徽章」与「运行状态」两套说法。
- 没有 wake 行时，**不再打印「没有 agent 订阅这条事件」**（`AdminEventsPage.tsx:458`），改成空态一句话：「这条事件没有叫醒任何 agent」+ 一个「看谁订阅了这个类型」的按钮。

### 4.2 L2：唤醒流水的一行

```
[时间] [事件类型徽章] [标题一行截断]  →  [唤醒 #id] [状态/结果徽章] [耗时 · token]
  展开：事件 payload 摘要 / 入队·认领·收尾时间 / 该轮产出 / 完整记录 ›
```

现状 `RunRow`（`agent-dynamic.tsx:333`）已经有一半（触发事件标题 + outcome + 时长 + 产出）；缺的是把「没叫醒的事件」也放进同一条流（来源 `subscription_history` 的 skipped 部分），一行两态就够：`已唤醒` / `未叫醒（原因）`。

### 4.3 数据来源：现状能填到哪

| 列 | 现状来源 | 缺口 |
|---|---|---|
| agent 名字 / 状态 | `SqlAgentDirectory`（`backend/app/shared/events/infrastructure/directory.py`，后台订阅页已在用） | 无 |
| 命中订阅 pattern | **按当前 policy 用 `subscription_covers` / `match_subscription` 重算**（`matching.py:96-117`） | 当时命中的 pattern 未存；且 `on` 里多条 pattern 同时覆盖时，现状算法只回答「是否覆盖」不回答「哪条」 |
| 闸门 / 未投递原因 | 跳过：`subscription_skip.reason`（7 种）；主角收敛 `scoped_out` **不落表**（`publish.py:446-448`）；未订阅 / 定向排除 / 级别上限 **不落表**（`publish.py:299-308`） | 四类原因不落表，详情页按**当前**订阅重算（范围见 §4.4 P1 补记），并明确标注是重算结论 |
| 投递 / 唤醒 | `wake_queue`（`sql_store.py:946`） | `coalesced` 的普通事件只在 `subscription_skip` 有一行，没有「并入了哪个 wake」 |
| 运行结果 | `wake_queue.status` + 两跳 join：wake_id → `session_id="wake:{id}"` → `get_run_by_session`（`sql_store.py:1174`）→ `run.state/outcome/token/started/ended` | 需要新 join（后台现在没有）；`session_id` 字符串解析是全库唯一的关联方式 |
| 事件级结果（资讯批） | `news_batch_event.outcome/summary`（`sql_store.py:654`） | 普通单事件轮没有事件级回执 |
| 产出 | 时间窗归属：`run.started_at ~ ended_at`（`feed_repository.py:200-216`） | 近似口径（并发轮会串），展示要按「该轮时间窗内」措辞，不写「这轮产出了」 |

### 4.4 接口草案（P0：不改表，只加聚合）

```
GET /api/v1/admin/events/{event_id}/delivery?limit=50
→ {
    event: {...},                       // 复用 GetAdminEvent 的 _event_dict
    rows: [{
      agent: { id, name, status, owner_username },
      matched: { covered: bool, pattern: "market.*" | null, source: "current_policy" },
      gate:    { reason: null | "wake_cooldown" | "quiet_hours" | ... , detail: {seconds: 30} | null },
      delivery:{ wake_id: 88, status: "done", queued_at, claimed_at, attempts, via: "subscription" },
      run:     { run_id: 901, state: "ok", outcome: "acted", started_at, ended_at,
                 duration_ms, token_used, outputs: [{kind, id, title, at}] } | null,
      receipt: { outcome, summary } | null    // 仅资讯批成员有
    }],
    summary: { candidates, delivered, skipped, failed, no_wake }
  }
```

实现路线（`backend/app/shared/events/application/admin.py` 新增 `GetAdminEventDelivery`，`application/admin.py:65` 的 `AdminEventStorePort` 加一个 `list_policies` + `get_run_by_session` 即可，都是现有方法）：

1. `list_wakes_for_event` + `news_batch_event by event` → 已投递行；
2. `list_policies()` 全量 → 用 `match_subscription` 对**当前**策略重算候选，标 `source=current_policy`；
3. `subscription_skip` by event → 补 7 种跳过原因（覆盖重算为「候选」但没入队的行）；
4. wake → `wake:{id}` → `get_run_by_session` → 结果与耗时；资讯批成员补 `event_receipts_for`。

owner 侧不需要新接口：`subscription_history`（`sql_store.py:688`）已经是这个矩阵「按 agent 反向」的版本，只是缺 run 结果列。

**诚实边界**：P0 的 `matched` 是**按当前订阅重算**，不是历史真相。订阅改过、agent 被删过、策略被替换过，重算结果就会和历史不同。UI 必须在重算行上标出来（一句话：`按当前订阅重算`），否则这张表会变成「看起来很确定的历史」。

**P1 补记（2026-12-03）：四种不落表原因的重算范围**。`unsubscribed / targeted_away / severity_capped / scoped_out` 已按当前订阅（`match_subscription`）与当前账户绑定（`scoped_agent_ids`）重算进 `gate.reason`，不落表。候选刻意收窄为：

1. 当前 `on` **类型级**覆盖该事件类型的 agent（`subscription_covers`，把 where / max_severity 都抹掉）；
2. 该事件有唤醒项或 `subscription_skip` 记录的 agent（历史行不能因为现在退订就凭空消失）。

完全没订阅相关类型的 agent **不列**——否则一条 `market.limit_up` 会把全平台 agent 拖进矩阵，而「没订阅这类事件」对管理员没有信息量。由此 `unsubscribed` 只剩两种有意义的行：订了类型但 `where` 不匹配，以及历史有投递/跳过、当前已退订的 agent。`matched.covered` 也随之改为「类型级覆盖」；where / 级别 / 定向 / 收敛一律进 `gate.reason`，与发布顺序一致（订阅级结论先于主角收敛）。

### 4.5 P1：接 `event_delivery` 五态

在 §3.5.2 的五态基础上补「未投递」与「命中订阅」两轴（否则闭环永远缺负半边）：

```
event_delivery(
  event_id        bigint,        -- 事实
  consumer_kind   text,          -- agent | user | room
  consumer_id     text,
  mode            text,          -- subscription | targeted | broadcast | replay | manual
  pattern         text NULL,     -- 命中的 on pattern（订阅型才有）
  gate            text NULL,     -- NULL=通过；否则 skipped 原因码（与 publish 的 SKIP_* 同一词表）
  status          text,          -- delivered | claimed | consumed | acked | skipped | failed
  delivered_at    timestamptz,
  claimed_at      timestamptz,
  consumed_at     timestamptz,
  acked_at        timestamptz,
  outcome         text NULL,     -- acted | noop | blocked | partial | expired
  wake_id         bigint NULL,
  run_id          bigint NULL,
  PRIMARY KEY (event_id, consumer_kind, consumer_id)
)
```

写法（与 `wake_queue` 的分工见 `agent-room-event-hub.md` §3.5.2：`wake_queue` 是调度，`event_delivery` 是事实消费，**不合并**）：

- 发布：`delivered` 或 `skipped`（含未订阅 / 定向排除 / 级别上限 / 主角收敛四种现在不落表的原因）——这一条是本设计对五态的补充；
- 认领：`claimed` + `claimed_at`（重试追加一条过渡记录或用审计，不改历史行）；
- 收尾：`consumed/acked` + `outcome` + `acked_at`；资讯批逐成员写（`news_batch_event.outcome` 保留为成员回执，不删）。

Event 表、`wake_queue`、`run_record` 都不改结构；`event_delivery` 先只服务读（P1 用「发布写 + 收尾写」双写，主写仍是 `wake_queue`）。

## 5. 不直观的根因

1. **「为什么没投」不落库**（1.3）：`MatchOutcome` 拆得很细（`matching.py:33-41` 注释就写着「后台重放要能说清为什么没投」），但发布循环把 `UNSUBSCRIBED/TARGETED_AWAY/SEVERITY_CAPPED` 直接 `continue`（`publish.py:299-308`），`scoped_out` 被过滤（`:446-448`）——**判断层做了，存储层丢了**。
2. **界面按信息类型切，而不是按事件**：事件 / 订阅 / 死信 / agent 四个页面，各自只看自己那张表；没有「以一条事件为主键」的跨表视图（§2.3-5）。
3. **状态词表三套**（§2.3-3）：`wake_queue.status`、`run_record.state/outcome`、`delivery_summary` 三档，前端各自翻译，跳过原因文案甚至在前端私有。
4. **历史被就地覆盖**（§1.5）：队列状态 update 而不是 append，`claimed_at` 被重试覆盖，所以「当时」不可考，只剩「现在」。
5. **聚合粒度错配**：列表按事件聚合（`event` 一行）、徽章按 wake 聚合（`delivery_summary`）、详情按 wake 列出（`list_wakes_for_event`），三层粒度不一致，用户每点一层都要重新对齐主键。
6. **「没有」与「查不到」不分**（`AdminEventsPage.tsx:458`）：这是最伤信任的一条——它把数据缺口说成了业务结论。

## 6. 分阶段落地

### P0 · 用现有数据做闭环视图（不改表、不加事件类型）

| # | 改动 | 落点 |
|---|---|---|
| P0.1 | `GetAdminEventDelivery` 聚合用例（wake + skip + run + outputs + 名字） | `backend/app/shared/events/application/admin.py`（现有 `GetAdminEvent` 旁边）；`api/admin_events_routes.py` 加 `GET /admin/events/{id}/delivery` |
| P0.2 | 事件详情改三段式：事实 / 投递矩阵 / 处理 | `frontend/src/pages/admin/AdminEventsPage.tsx:394` `EventDetail` |
| P0.3 | 徽章语义修正：`delivered` 改叫「已收尾」，补「跳过」计数；空态改成「没有叫醒任何 agent」 | `domain/admin.py:31-47`、`AdminEventsPage.tsx:1368` / `:458` |
| P0.4 | 动态行「触发事件」可点 → 跳事件闭环抽屉；同一份状态词表前后端共用 | `agent-dynamic.tsx:408`、新增 `frontend/src/lib/wake-labels.ts`（或复用 `frontend/src/lib/labels.ts`） |
| P0.5 | L2 把「未叫醒的事件」并入动态流（读 `subscription_history` 的 skipped 段） | `backend/app/agent/application/feed.py` / `infrastructure/feed_repository.py` |

**验收**：任意一条事件，从 L1 列表点开 → 看到每个 agent 的「命中/闸门/投递/结果」；任何一格为「未唤醒」时，原因要么是 code，要么明确写「按当前订阅重算」。从 L2 的一行能一步跳到该事件的事实与 payload。

### P1 · `event_delivery` 五态（补负半边）

- 迁移 + 三处写入（发布 / 认领 / 收尾）+ 历史回填（近 N 天，可停）；
- 事件闭环视图改读 `event_delivery`，`source=current_policy` 的标注随之下线；
- 「订阅」页的「为什么没叫醒我」直接读 `gate`，前端私有 `SKIP_REASON` 字典删除（`subscription-detail.tsx:27-35`）。
- 验收：同一条事件，三天后再看，行集合与结果不变（除重试次数）；任一行 `skipped` 有原因码与时刻。

### P2 · 视图增强

- L1 加「按 room」过滤与泳道视图（条件：跨用户 room 落地后才有意义）；
- 漏斗：produced → delivered → consumed 的转化与耗时分布；
- L2 合并「事件 / 行动」两个 tab 为一条流水（本设计的 §3.3），并保留原有深链。

## 7. 风险与边界

| 风险 | 说明 | 处理 |
|---|---|---|
| 重算被当成历史 | P0 的 `matched` 是「现在」的订阅结论 | UI 强制标注；P1 落地后删除该路径 |
| 双写漂移 | `event_delivery` 与 `wake_queue` 状态可能不一致 | 单一写点（认领/收尾用例），`wake_queue` 仍是调度真身；对账用例比 `status` 与 `delivery.status` |
| owner 可见性 | `scoped_out` 是**故意不披露**给 owner 的（`publish.py:446-448`：不能出现在其他 owner 的订阅明细里） | admin 视图可显示收敛结果，但 owner 视图继续不显示；两级接口分别取值，不要复用同一 DTO |
| 事件级回执依赖 listener 版本 | 逐项回执需要 0.8.0+（`../event-subscription-flow.md` §实时行情与逐事件回执） | 老 listener 的行留空，不伪造 |
| 产出时间窗近似 | 产出按时间窗归属（`feed_repository.py:200-216`），并发轮可能串 | 文案写「该轮时间窗内」，不写「这一轮产出」 |
| 事件表体量 | 全量策略重算 × 事件详情聚合有成本 | P0 聚合接口按 `limit` 截断候选并给 `summary`；全量策略只在详情页跑一次 |

## 8. 术语与状态词表（前后端共用一份）

| 概念 | 词（`../glossary.md` 已定） | 不要用 |
|---|---|---|
| 事实 | `event` 事件 | 消息、通知、日志 |
| 订阅声明 | `wake_policy` / `on` / `where` / 预算 | 规则、过滤器 |
| 唤醒项 | `wake_queue` 唤醒 | 任务、投递记录（含混） |
| 一次执行 | `run_record` / 运行 | 会话、对话 |
| 投递结果 | `pending / delivered / failed / discarded / skipped / unknown` | 「成功/失败」两分法 |
| 处理结果 | `acted / noop / blocked / partial / expired` | 「有动作/没动作」以外的自造词 |
| 未投递原因 | `wake_cooldown / coalesced / quiet_hours / wake_budget / token_budget / reflow / enqueue_conflict / scoped_out / unsubscribed / targeted_away / severity_capped` | 「没订阅」「被过滤」（无代码） |
| 两层 | **L1 总事件中心**（管理端）/ **L2 agent 事件中心**（owner 视角） | 「总中心/分中心」「事件池/订阅池」 |

状态词表的唯一来源建议放在 `backend/app/shared/events/domain/`（和 `MatchOutcome` 同处），前端 `frontend/src/lib/labels.ts` 只保留中文映射，不允许再出现第二份原因字典。

## 9. 不在本片范围

- 不改任何前后端代码、不实现 UI、不实现 `event_delivery`（本片只出设计）。
- 不改 `event` / `wake_queue` / `run_record` 表结构；`event_delivery` 的字段是本设计的建议，落地以前以 `agent-room-event-hub.md` §3.5 为准。
- 不重写 `../event-subscription-flow.md`（机制以它为准），本文只补「怎么展示」与「展示缺什么」。
