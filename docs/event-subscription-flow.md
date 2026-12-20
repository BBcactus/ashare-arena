---
title: 事件订阅、投递与消费
aliases: [事件流转, Event Subscription Flow]
status: living
updated: 2026-12-20
tags: [doc/reference, domain/shared, domain/events, domain/agent]
code_anchor: [backend/app/shared/events, backend/app/notification/application/dispatch.py, backend/app/agent/listener/daemon.py]
---

# 事件订阅、投递与消费

在这个项目里，一笔成交只产生一条成交事实。两个 Agent 如果都绑定该账户、都订阅成交且通过预算检查，各会收到自己的唤醒。没有符合条件的 Agent 时，这笔成交仍可在事件流中查到。排查时先找 `event.id`，再沿着目标 `agent_id` 找唤醒，最后用 `wake_id` 找执行结果。

本文按 2026-11-28 工作树的后端和 listener 实现整理，含订阅跳过记录与资讯批次。逐事件的触发条件、载荷和去重键见[事件类型目录](event-catalog.md)，认领以后的完整时序见[唤醒流转](agent-wake-flow.md)。

## 1. 一条事实怎样走到消费者

```mermaid
flowchart TD
    P["成交、采集、议程、用户操作等"] --> PUB["PublishEvent 校验类型"]
    PUB --> WRITE["store.append 按 dedupe_key 写事实"]
    APP["失联巡检等直接追加入口"] --> WRITE
    WRITE --> E[("event 事实")]
    WRITE --> KEY{"通过 PublishEvent 首次写入？"}
    KEY -->|否| OLD["返回事实，结束本次处理"]
    KEY -->|是| N["通知钩子按类型和收件人筛选"]
    N -->|符合条件| INBOX[("notification → owner 站内信")]
    N -->|继续分发| MATCH["逐个 Agent 检查订阅、定向与预算"]
    MATCH -->|独立唤醒| Q[("wake_queue")]
    MATCH -->|同窗资讯| B[("news_batch_event")]
    B --> Q
    MATCH -->|有资格但跳过| S[("subscription_skip")]
    Q --> L["listener 收到 SSE 提示或轮询，调用 claim"]
    L --> R["运行 CLI，记录 run_record，回报 wake.done"]
    E --> READ["Agent、owner、管理员按各自接口查询"]
```

发布事务先写事实，再尝试写站内信和唤醒项。事务提交后，listener 可以认领唤醒，读者也可以独立查询事实。查询不会抢占队列项或确认消费。聊天界面的 `delta`、`progress`、`done` 等另存为会话记录，按 turn 顺序回放，详情见[桥接层](agent-bridge.md)。

## 2. 有哪些事件，由谁产生

下表列出注册表的 **49 个类型，分属 10 个域**。每格中的短名加上左列前缀即为完整类型，例如 `risk` + `stop_loss` 为 `risk.stop_loss`。目录的 `origin` 徽章按类型归类，某次发布的实际来源及执行权限要查该行 `event.origin`。[类型注册与级别](../backend/app/shared/events/domain/catalog.py)

| 域 | 类型名 | 业务入口与触发时机 |
|---|---|---|
| market（8） | `limit_up`、`break_board`、`limit_down`、`sector_surge`、`watch_hit`、`lhb_publish`、`zt_pool_final`、`news_flash` | 盘中巡检扫涨停池、炸板池与板块资金流；watch 评估器按观察项定向发布；资讯采集只对新入库的来源 ID 发快讯。当前仓库未见 `limit_down`、`lhb_publish`、`zt_pool_final` 的自动发布点。watch 命中跌停时发的是 `watch_hit`。 |
| risk（4） | `stop_loss`、`take_profit`、`anomaly_pause`、`daily_loss_limit` | 巡检按持仓成本和现价判断止损/止盈；下单触发异常暂停；下单或巡检发现日亏损达到上限，首次置位发事件。 |
| trading（6） | `order_filled`、`order_partial`、`order_rejected`、`order_cancelled`、`order_expired`、`capital_changed` | 撮合、前置拒单、撤单、日终废单分别产生订单回报。资金分配、撤回和比赛账务变化走资金事件。提交进队本身没有成交回报。 |
| agent（13） | `agenda_due`、`wake_budget_exhausted`、`unbound`、`deleted`、`status_changed`、`config_changed`、`config_requested`、`self_trigger`、`task_assigned`、`task_status`、`reply`、`screen_result`、`proactive_glance` | 普通议程到点与逾期提醒（`agenda_due`，提醒带 `overdue=true`）、唤醒预算耗尽信号（`wake_budget_exhausted`，每日一次，只落库/发 Owner 通知、不入队）、身份或配置写入、自建触发、派发任务与回执、回复/选股结果、随机看盘作业。派单指向执行方，回执指向发起方。自建触发单独按上海自然日限 3 条。 |
| schedule（6） | `open`、`pre_plan`、`auction`、`close`、`reflect`、`research` | Agent 排一条带节律类型的议程。派发器在 `due_at` 到达后以 `scheduler` 发布并点名声明者。仅订阅 `schedule.*` 不会生成日程。 |
| system（2） | `kill_switch`、`listener_lost` | 人工切换紧急停止状态时发布前者。心跳巡检发现执行端失联时直接追加后者，一次失联按最后心跳去重。 |
| contest（11） | `entry_requested`、`entry_approved`、`entry_rejected`、`joined`、`announced`、`entry_cancelled`、`withdrawn`、`eliminated`、`cancelled`、`finished`、`status_changed` | 报名和审批、逐人开赛通知、取消报名/退赛、爆仓巡检、赛事取消/结算及状态推进。逐人发布的开赛通知带 `target_agent_id`；其余比赛事件的业务主角与实际唤醒范围须分别查。 |
| human（1） | `directive` | 用户发单聊或群聊指令。单聊按消息产生定向事件；群聊先解析点名和房间回复模式，再为每个指令目标各发一条。 |
| room（1） | `digest` | 摘要模式中，用户发言可为未显式点名的成员产生定向摘要，`@all` 按摘要处理。生产侧按房间配置的窗口限频，Agent 回帖不会再触发这条链。 |
| budget（1） | `exceeded` | 认领时被 Agent 或房间的日 token 限额挡下，接口按 Agent、限额层级与日期发布一条知会，供后台追查。发布阶段的预算跳过另记原因；其中日唤醒数（`wake_budget`）跳过会另发一条每 Agent 每日一次的 `agent.wake_budget_exhausted` 观测信号（不入队、不耗预算）。 |

追生产者时，可从[调度任务装配](../backend/app/main.py)、[巡检判定](../backend/app/system/domain/pulse_rules.py)、[订单回报构造](../backend/app/trading/application/events.py)、[议程派发](../backend/app/agent/application/wake.py)和[赛事用例](../backend/app/competition/application/contests.py)进入。通用 `POST /api/v1/events` 也可提交已注册类型，但写通道必须带显式凭证（agent apikey、owner key 或服务间 token，匿名 401，与 `api_auth_required` 无关），并按生产者白名单限制可发类型（agent → 目录标为 agent 产出的 `agent.*`；owner → `human.*`；服务 → rule/scheduler/trading/system 产出的内部类型）。`origin` 由服务端按凭证/目录推导（agent → `agent:{id}`，owner key → `human:owner:main`），请求体自报不生效；`dedupe_key` 按身份命名空间隔离，跨身份不能互相预占。管理端 `POST /api/v1/admin/events/publish` 走同一个发布器，固定来源为管理员，仅接受 P0/P1，默认 P0。

### 产生事实与发起唤醒的边界

| 代码路径 | 可观察结果 |
|---|---|
| 业务调用 `PublishEvent.execute`，或通过交易、比赛、身份仓储的 `emit` 调用 | 校验类型，拒绝来源为 `agent:…` 的节律事件。优先取调用方给的 severity，否则取目录级别。按全表唯一的 `dedupe_key` 插入事实，重复键直接返回原事件，旁路和投递都只在首次执行。调用方省略键时会生成含 UUID 的新键。 |
| 业务用例传 `commit=False` | 由外层提交或回滚。例如撮合把成交、账务与此次发布一起提交。事件的 `as_of` 是事实时点，`created_at` 是数据库入库时点，`trace_id` 可串起同一业务操作产生的多条事实。 |
| 直接调用 `store.append` | 仅落事实。常规 listener 失联巡检走这里，虽有站内信模板，实际巡检不会触发通知钩子。相同类型也可能走不同入口：身份资料修改可 `emit(agent.config_changed)`，订阅修改、观察项数量变化以及部分后台配置写入口直接追加配置变更。 |
| 删除 Agent | 身份用例先发 `agent.deleted`，随即在同一事务清理该 Agent 的订阅和唤醒。事件仍可追溯；常规删除后 listener 通过凭证失效退出。 |

对应实现：[发布用例](../backend/app/shared/events/application/publish.py)、[订阅写入](../backend/app/shared/events/application/subscription.py)、[失联巡检](../backend/app/identity/application/listener_watch.py)、[身份变更与删除](../backend/app/identity/application/agents.py)。

## 3. 怎么区分消费者

| 谁在消费 | 身份或分发键 | 看什么、做什么 |
|---|---|---|
| Agent 的 listener | 订阅和队列都按 `agent_id`。有凭证时 claim 和唤醒 SSE 使用认证选定的 Agent；同一 Agent 的多个 listener 面向同一队列。 | 每个符合条件的 Agent 各领自己的项。SSE 只提示队列有工作，HTTP claim 才取得事件、开运行账。 |
| Agent 主动读事实 | Agent 身份，`GET /api/v1/events` 或 MCP `event_list` | 列表按 ID 倒序。可用 `types`、主体、`since`（含该入库时点）、`after_id`（严格大于）取增量。列表检查 Agent 主体与载荷 `agent_id`，没有按订阅、账户绑定或 `target_agent_id` 重算受众。单条详情与 trace 查询套用同一过滤（item 92）：不可见返回 404，`chain` 也逐条过滤。 |
| owner | 用户身份与 Agent 归属。站内信另按 `notification.recipient_user_id` 查询。 | 订阅页看某 Agent 某类型的实际唤醒和跳过。`GET /api/v1/my/agents/{id}/events` 取主体是该 Agent 或直接关联其队列事件 ID 的事实。铃铛查站内信，是否写信取决于类型白名单与收件人。 |
| 管理员 | 后台权限 | 跨 Agent 查事件、投递队列、类型覆盖者及死信。按类型查询订阅者只检查 `on`，没有具体载荷可判 `where`。 |

例如 A 向 B 派任务，`origin=agent:A` 表达发起人，`payload.target_agent_id=B` 和 `payload.agent_id=B` 表达目标，而 `wake_policy.agent_id=B` 才是拿来匹配的订阅。角色和打法提供初始选择或建议，运行时按 Agent 逐行匹配。两个用相同角色的 Agent 可以得到不同结果。[任务事件](../backend/app/agent/application/tasks.py) · [读取与认领路由](../backend/app/shared/events/api/routes.py) · [站内信分发](notification.md)

### 一份订阅如何生效

`wake_policy` 以 `agent_id` 为主键。创建 Agent 时写入全局默认订阅、`priority=2`，初始预算为每日 100 次唤醒、1 亿 token、静默 23:00–08:00、`coalesce_ms=0`。角色/打法预设仅在现有订阅为空且有预设时填入，已有订阅只返回补充建议。读接口的 `default` 指全局默认，`covered_by` 才是这个 Agent 当前覆盖该类型的 pattern。若无策略行，读结果是 `has_policy=false`，发布时它不参与匹配。[建 Agent](../backend/app/identity/application/agents.py) · [默认订阅](../backend/app/shared/events/domain/defaults.py) · [角色预设](../backend/app/identity/application/preset_subscriptions.py)

| 字段 | 实际作用 |
|---|---|
| `on` | 至少一个注册类型或能覆盖已注册类型的 `域.*`，任一命中即可。7 个 P0 类型在建 Agent 时默认订阅；订阅写接口强制保留的是 `agent.config_changed`，也可用 `agent.*` 覆盖。 |
| `where` | 对整个策略共用，逐项读取 `payload` 顶层字段，所有条件都要成立。支持等值、`in`、`gt/gte/lt/lte`。例如 `{"code":{"in":["600000","000001"]}}` 也会过滤同策略下不带 `code` 的指令或配置事件。 |
| `priority` | P 级（0 最急 / 2 最不急）。入队时换算成队列刻度 `2 - min(policy.priority, event.severity)`，认领按该刻度**降序**取，所以 P0 最靠前；`human.directive` 固定最高档 2。是否绕过发布预算取决于事件自身 severity。把订阅设为 0 只会提前排序。 |
| `budget` | `quiet_hours` 取上海整点的左闭右开区间，支持跨午夜；同起止表示空区间。`max_wakes_per_day`、`max_tokens_per_day`、`cooldown_seconds_by_type` 与 `coalesce_ms` 分别控制当日新队列行数、token 上限、逐类型间隔和最早可领时间。`max_severity`（0/1/2，缺省不过滤）是事件级别上限：**按 severity 数值**，高于上限（更吵）的事件照旧落库，但不叫醒该 Agent，P0 永远保留。数值越小越紧急（0=P0、2=P2），所以设 `1` 保留 P0+P1、丢 P2，设 `0` 只留 P0；配错时按「不过滤」降级，不会把整条链路静音。 |

owner 通过 `GET/PUT /api/v1/my/agents/{id}/subscription` 读取或整条替换，也可用子路径 `PATCH …/budget` 只改每日唤醒数、`PUT …/types/{type}` 改一类的订阅和间隔。从 `market.*` 取消一项，会保留当前注册表中原先被覆盖的其他具体类型。Agent 通过 MCP `subscribe_list` / `subscribe_update` 对应 `GET/PATCH /api/v1/agent/subscription`。PATCH 保留省略的字段，显式传入 `budget` 会替换整个预算对象。修改只影响随后发生的匹配，旧队列另有状态。[订阅路由](../backend/app/shared/events/api/subscription_routes.py)

## 4. 一次发布如何决定投给谁

发布器取全部策略，对每个 Agent 按下表顺序检查，遇到第一项不满足就结束该 Agent 的本次处理。[匹配规则](../backend/app/shared/events/domain/matching.py) · [发布循环](../backend/app/shared/events/application/publish.py) · [账户受众查询](../backend/app/shared/events/infrastructure/directory.py)

| 顺序 | 判断 | 结果与证据 |
|---|---|---|
| 1 | `on` 是否覆盖类型，`where` 是否匹配载荷，`max_severity` 是否放行事件级别；若有可解析的 `target_agent_id`，是否指向本 Agent | 类型/条件/级别不符、或明确点名别人时直接略过，不写跳过明细。显式点名同样要求先订阅。级别上限只影响这次投递，事件本身仍已落库。 |
| 2 | `origin == agent:{本 Agent ID}`，且从事实入库至匹配不足 60 秒 | 记 `reflow`，避免动作立即叫醒自己。 |
| 3 | `agent.*` 有合法 `payload.agent_id` 时限该 Agent；`trading.*` / `risk.*` 有合法 `account_id` 且装配了受众查询时，限绑定未撤销且状态 active 的 Agent | 范围外为 `scoped_out`。空受众集合导致零唤醒；缺 ID、ID 无效或未装配账户查询时，仍在其他已匹配者中分发。其他前缀不会仅因带 `agent_id` 而自动定向；`subject_id` 本身也不选收件人。 |
| 4 | 非 P0 先过静默，再过每日唤醒数与 Agent 日 token 限额 | 分别记 `quiet_hours`、`wake_budget`、`token_budget`。日界线取上海零点，用 `wake_queue.created_at` 计新增唤醒，用 `run_record.started_at` 归日并求和 `token_billed`。**资讯例外**：命中静默的资讯批不跳过，改为累计到静默结束（`run_after=quiet_until`），追加不占新名额、也不写 `subscription_skip`；其余类型静默照样只落库。`wake_budget` 跳过写入 `subscription_skip` 后，`PublishEvent` 另发 `agent.wake_budget_exhausted` 信号（`wake_agents=False`、不重查订阅/预算、不写 `subscription_skip`、同日 dedupe 一条），仅作可观测性，不影响本表其他步骤。 |
| 5 | 普通非 P0 如设置同类冷却，则查该 Agent 最近同类队列行的创建时间；随后查同类是否仍有 `queued` 行 | 冷却记 `wake_cooldown`，已有待领项记 `coalesced`；后来的事实仍可查，窗口结束不会自动补投。未带队列标记的直投单聊 P0 `human.directive` 也合并；服务端持久队列派发的指令带 `payload.queue_dispatched=true`，不合并也不延迟（首条立即到期，后续在队列里按 FIFO 逐条/按模式合并），群聊带 `room_id` 的 P0 指令逐条入队。 |
| 6 | 创建该 Agent 的队列项 | 唯一键 `(event_id, agent_id)` 防同一事实为同一 Agent 重复入队；冲突记 `enqueue_conflict`。普通事件 `run_after = 发布时刻 + coalesce_ms`；`human.directive` 例外固定 `run_after = 发布时刻`（队列派发首条立即响应，不等待抖动窗口）。 |

发布回执的 `woken_agents` 表示新建了队列项，`batched_agents` 表示加入已有资讯唤醒，两者都早于 CLI 开始执行。`PublishReceipt.skipped_reasons` 和日志保留跳过原因，通用发布 HTTP 回执返回 Agent 列表。owner 历史只保存受众内可披露的跳过，不会因为别人订了同类事件就给其订阅页留一行。

### 实例：同一个止损事件，谁会收到

假设账户 18 绑定了活跃的 A，B 属于其他账户。A、B 都订了 `risk.*`，`where` 为空。某持仓成本 10 元，巡检读到现价 9.30 元，收益率达到 −7% 的止损提醒线。假设当天该股票的止损键首次出现。

```mermaid
sequenceDiagram
    participant P as 持仓巡检
    participant H as 事件中枢
    participant N as 站内信
    participant Q as 唤醒队列
    participant A as A 的 listener
    P->>H: risk.stop_loss，account_id=18，P0
    H->>H: 写入一条 event
    H->>N: 按账户反查 Agent 和 owner，有收件人才写信
    H->>H: A、B 都订阅，按账户绑定留下 A
    H->>Q: 为 A 写 queued，B 无队列项
    A->>H: 收到提示或轮询后 claim
    H-->>A: wake_id、run_id、session_id、止损载荷
    A->>H: 执行后用 session_id 上报 outcome
```

这里 P0 绕过 A 的发布预算。站内信按账户归属或绑定反查一个收件人，与唤醒侧遍历账户绑定分别判定。此巡检的止损去重键只含类型、日期、股票代码；多账户同一天同一股票命中同一条线时，后一次撞键会直接返回首次事件，不能按账户推算应有多少条止损提醒。[止损信号与去重键](../backend/app/system/domain/pulse_rules.py) · [站内信收件人查询](../backend/app/notification/infrastructure/repository.py)

## 实时行情与逐事件回执

Agent 在订阅页开启实时行情，选择指数、三池、涨跌家数、外盘日线或资讯。每个交易时段按分钟窗口结束时投递，频率默认 1 分钟，交易日共 250 个时点。行情数据由采集任务共享，普通资讯认领不再注入行情。资讯模块沿用快讯的汇总窗口，独立订阅仍覆盖盘外。盘中两者不重复投递：资讯优先并入待领的行情唤醒，收盘后恢复独立资讯批（见 §5「实时行情开着时，资讯与行情同批」）。

Listener 0.8.0 认领时声明逐项回执能力。相同账户范围内的普通行情、交易及风控通知可共享一轮，人工、群聊和 P0 独立处理。批次冻结后，新到事件留给下一轮。市场时段结束时，逾期行情标记过期。按原事件 ID 查看订阅记录可看到该项结果。

收到 `receipt_run_id` 后调用 `wake_done(run_id=…, event_results=[…])`。可以提前确认已处理项，遗漏项保留待确认状态。重投提供新的运行编号，只下发剩余项。每轮按实际用量记一次账。最终 `noop` 静默，有动作或阻塞时仅物化对应的合并摘要。旧 listener 继续消费原有单事件和同类资讯批次。

## 5. 资讯为什么可以多条事实共用一次唤醒

采集器默认每 180 秒抓取三源快讯，只为本轮真正新增的来源 ID 各发一条 `market.news_flash`。当 `origin=rule`、`subject_type=news` 且非 P0 时，发布器对每个匹配的 Agent 按窗口组织资讯。窗口长度取该 Agent 的类型覆盖值，缺省用采集器注入的 900 秒；`coalesce_ms` 在窗口末尾再加延迟。时钟取发布时刻，事件自己的 `as_of` 保留来源发布时间。

```mermaid
flowchart LR
    N1["10:02 入库的快讯 E1"] --> W["为 A 预留 10:15 可领的唤醒"]
    N2["10:08 入库的快讯 E2"] --> M["加入同一 wake_id"]
    W --> B[("news_batch_event：A、E1/E2、wake_id")]
    M --> B
    B --> C["10:15 起可 claim"]
    C --> CLI["一轮 CLI 收到 count=2、events 数组"]
    CLI --> DONE["done 回执列出已确认的两个 event_id"]
```

图中假设 15 分钟窗口、`coalesce_ms=0`，且预算允许首条入队。第一条创建队列行并登记成员；后来同到期时刻的资讯在批次仍为初次、未认领的 `queued` 时可追加。追加既不推迟到期时间，也不再占一次每日唤醒额度。设为 0 时按该轮发布时间加延迟确定到期时刻，同一轮同一时刻的新闻仍可成批。认领时成员按 `as_of, id` 排序，所有成员共用重试与收尾状态。[资讯生产者](../backend/app/marketdata/application/collect_news.py) · [成员写入与认领](../backend/app/shared/events/infrastructure/sql_store.py)

### 静默时段的资讯累计

`quiet_hours` 命中的资讯批不丢唤醒：`due` 取静默结束时刻（`quiet_until(now)`，上海整点、跨零点取次日），并用这个 `due` 复用同一条滑动批。同一静默窗口内的资讯共用一条队列行，窗口结束一个 wake 带走全部成员。

| 情形 | `run_after` |
|---|---|
| 非静默、`coalesce_ms=0` | 资讯窗口末尾（默认 15 分钟刻度） |
| 非静默、`coalesce_ms>0` | 窗口末尾 + 延迟 |
| 静默且窗口结束晚于常规 `due` | `quiet_until`，即 `max(常规 due, 静默结束)` |
| P0（`severity=0`） | 不受静默与预算影响，照旧即时 |

静默窗口通常远长于 `coalesce_ms`（默认静默 23:00–08:00、窗口 15 分钟），所以以静默结束为准；`coalesce_ms` 只有在静默结束前 `due` 还没到期时才起作用。

两条额外规则：

- **不写 `subscription_skip`**：事件确实入了队，跳过表里再留一行会让订阅历史同时出现 `wake_id` 与 `skip_reason`。日志里用 `reason=quiet_queued` 区分「静默累计」，`quiet_hours` 只表示「静默丢弃」。
- **不占当日额度**：累计时跳过发布侧的当日唤醒笔数与 token 闸（这两道闸按自然日计，今天耗尽的额度不能吞掉明早才投的资讯）；认领侧 token 硬闸仍然生效。
- **跨窗口合并**：静默开始前那个窗口建的资讯批（`run_after` 早于静默结束）只要还没被认领，静默期资讯直接并进去，不再新开一条——否则窗口结束要投两次。

非资讯事件（行情、风控、交易等）静默期仍不单独叫醒、不入队，只落库并写一行 `subscription_skip(reason='quiet_hours')`；窗口外下一次普通唤醒会通过「静默期未读事件补看」把其中非行情、非群聊的普通事件带出来（见下节）。静默结束时刻已在交易时段内时，到期的行情 tick 会并入这条资讯批（见下节），不会另开一条唤醒把资讯顶掉。

### 静默期资讯摘要

**为什么要有这一段**：上面的累计只覆盖「静默期之后新来」的资讯。改造前（item 323 之前）被 `quiet_hours` 直接跳过的那些新闻只在 `subscription_skip` 里留了一行 `reason='quiet_hours'`，从没进过任何资讯批——agent 永远看不到昨晚发生了什么。摘要把这些行补进静默窗口结束后的**第一次**唤醒。

| 项 | 口径 |
|---|---|
| 数据源 | `subscription_skip.reason='quiet_hours'` 且 `digest_delivered_at IS NULL`，join `event` 且 `event.type='market.news_flash'` |
| 触发时机 | 认领（`POST /wakes/claim`）时，且**当前不在静默窗口内**（`quiet_until(now)` 为空）；静默期内被唤醒不认领——窗口没结束不给半份摘要 |
| 只附一次 | 认领即把**全部**待补行的 `digest_delivered_at` 置为认领时刻；同一窗口每个 agent 只附一次 |
| 内容 | 时间范围（`min/max as_of`）+ 总条数 + 按 `severity` 升序（0=P0 先）、同档 `as_of` 正序的前 N 条「时间 + 标题（来源 #news_id）」，其余只给计数 |
| 条数上限 | `quiet_news_digest_max_items`（默认 10，0 = 只给计数）。正文让 agent 用 `news_get` 按编号拉，不塞 prompt |
| 落地位置 | 回执 **item 顶层字段** `quiet_news_digest`（照 `quote_snapshot`，**不进** `event_payload`——载荷会原样进 prompt）；listener 侧 `WakeContext.quiet_news_digest` → prompt 的「## 静默期资讯摘要（历史，非实时）」段 |
| 没有待补资讯 | 不写这个键，prompt 一个字不加（与改造前逐字节一致） |

摘要段必须写明「静默期累计、历史非实时」：这些是昨晚的新闻，拿它追涨杀跌就是拿旧消息做决策。

查询走部分索引 `ix_subscription_skip_quiet_pending`（`WHERE reason='quiet_hours' AND digest_delivered_at IS NULL`），不随 `subscription_skip` 表增长变慢；认领侧同一 agent 的并发由 advisory lock 串行化，不会重复摘。

### 静默期普通事件补看

**为什么要有这一段**：静默期内除资讯外的普通事件（涨停 / 风控 / 交易通知…）发布时只落库并写 `subscription_skip(reason='quiet_hours')`，此前静默结束后没有任何入口让 agent 看见它们。补看把这些行攒到静默窗口外的**下一次普通唤醒**，随认领回执的顶层字段 `quiet_backlog` 附给 listener（不进 `event_payload`），不凭空新建唤醒。

| 项 | 口径 |
|---|---|
| 数据源 | `subscription_skip.reason='quiet_hours'` 且 `digest_delivered_at IS NULL`，join `event`；**排除** `market.news_flash`（走资讯摘要/资讯批）、`market.minute`（旧行情不是实时信号）、`payload.room_id` 非空（群聊不混默认线）、`severity=0`（P0 不补看）、已有 `wake_queue` 行的事件（已重新投递/重放） |
| 触发时机 | 认领（`POST /wakes/claim`）时，且**当前不在静默窗口内**、本轮是普通唤醒（非 P0、非生命周期、非群聊）；同一 agent 一次认领只附一次，已有 `running` 且带未结算补看账的 run 时不重复附 |
| 只附一次 / 崩溃恢复 | 认领只把 `event_ids` 写进 `run_record.quiet_backlog`（`claimed_at`）；**成功收尾**（`CompleteWake`）才把这些 `subscription_skip.digest_delivered_at` 置位并补 `settled_at`（保留账供追溯）。失败 / 超时 / 回收重投时清空运行账，未读保持 NULL，下一轮再补看 |
| 内容 | 时间范围（`as_of` 最小/最大）+ 总条数 + 按 `severity` 升序、`as_of` 正序的前 N 条（event_id / 类型 / 严重度 / as_of / 标题 / 摘要）；`range_start/range_end` 是事实时点范围，`retrieve_since/retrieve_until` 是发布时刻范围 |
| 展示与扫描上限 | `quiet_backlog_max_items`（默认 10，0 = 关闭补看、不标已读）；一次最多扫描 `MAX_QUIET_BACKLOG_SCAN=500` 条记到本轮账，超出部分 `remaining` 保持未读，下一次唤醒继续补看 |
| 落地位置 | 回执 item 顶层 `quiet_backlog` → listener `WakeContext.quiet_backlog` → prompt 的「## 静默期未读事件补看（历史，非实时）」段（全量 + 续用两条路都带） |
| 取明细 | prompt 指明用 `wake_skip_list(since=retrieve_since, until=retrieve_until, limit=100)` 按发布时刻取回跳过明细，按返回项的 `reason` 筛出 `quiet_hours`；需要完整 payload 时再用 `event_list(since/after_id/types)` |
| 安全边界 | 仅 `quiet_hours` 跳过行（未订阅 / 定向排除 / 级别上限 / 越权收敛不落表），不会把未匹配或越权事件补出来；P0 与 human 不挂补看，紧急行为不变 |

补看只是**历史提示**，不是实时指令：prompt 明确写「静默期间已经发生的历史事件，不是刚发生的实时信号」，旧行情不进补看，避免 agent 拿旧涨停追单或执行过期动作。认领后标记由 `CompleteWake` 完成，`/wakes/claim` 与 `run_record.quiet_backlog` 的运行记录可在管理端 Agent Runs 里查。


### 实时行情开着时，资讯与行情同批

`market.minute`（实时行情）与 `market.news_flash` 是同一批资讯的两种投递通道，同一事件只能有一份状态、一条回执。发布器按「行情优先」互斥：

| 时刻 | 资讯去向 |
|---|---|
| 交易时段内、订阅了 `MARKET_FEED`，队列里已有可合并的行情唤醒 | 资讯作为成员并入那条行情唤醒（`attach_ready_market_event`），不新建资讯批 |
| 交易时段内、还没有行情唤醒 | 照旧建资讯批；行情 tick 到期时并进来（回执 `batched_agents`），不会出现第二条 |
| 收盘后 / 行情时段外（`session_window(now)` 为空） | 资讯恢复独立批次，窗口与静默累计规则照旧 |
| 静默结束恰在盘中、行情 tick 同刻到期 | 行情并入待领的资讯批，一个 wake 同时带两类成员 |

只订阅资讯、没开实时行情的 agent 完全走原有资讯批逻辑。切换只看「当前时刻是否在行情时段 + 是否订阅 `MARKET_FEED`」，不会为同一条事实改写既有成员；`news_batch_event` 的 `(agent_id, event_id)` 主键保证同一 agent 同一事件只有一行，认领时再按批次冻结。

## 6. 谁确认消费，失败如何处理

1. **发现工作。** 已连接的 listener 从 `GET /api/v1/agent/events/stream` 收到带 `wake_id` 的 SSE 提示。启动、收到提示和轮询兜底都走 `POST /api/v1/wakes/claim`。暂停状态的 Agent 不认领。
2. **认领。** 数据库用 `run_after` 筛到期的 `queued`，按优先级、创建时间、ID 选取并加锁，更新 `claimed_at` 和 `attempts`。listener 通常一次取一条。认领事务按 Agent 加锁，每个唤醒项独占。领取资讯批次另要求该 Agent 没有在途唤醒。若资讯到期时已经进入静默，原队列项延至静默结束再领，撤回本次尝试计数。普通唤醒没有普遍的单 Agent 单运行约束。
3. **开运行账。** 有 `room_id` 先判房间日 token，再判 Agent 日 token。后者按类型豁免 `human.directive`、`risk.*`、`system.kill_switch`、`contest.eliminated`；发布侧跳过预算的 P0 规则不能直接套到此处。被拦的队列项置 `skipped`，不会开 run。放行才写 `running` 和 `run_record`，下发 `session_id=wake:{wake_id}`、`run_id`、事件载荷及执行档位。
4. **执行与确认。** listener 把触发事件交给 CLI/ACP，以 `POST /api/v1/agent/wake/done` 回报 `acted/noop/blocked/partial`。有效收尾使唤醒项进入 `done`；其中 `blocked` 也是已处理的业务结果。重复收尾按会话查运行账，允许补写迟到的实测用量。资讯批次完成后回执还带 `acknowledged_event_ids`。
5. **回收。** 已认领未开跑的租约和运行中的心跳分别由回收作业检查；重试退避 5、30、120 秒，第 4 次失败可进入 `dead`。重试沿用 `wake_id`，新尝试可以有新的 `run_id`。不能从唯一入队键推断 CLI 只执行过一次。[唤醒流转与失败分支](agent-wake-flow.md)

## 7. 从现象查证据

| 想确认什么 | 从哪里看 | 应如何解释 |
|---|---|---|
| 事情有没有发生过 | 管理端 `/admin/events` 检索 type、时间、`dedupe_key` 或 `trace_id` | 首先找事实 ID；命中目录、更新了行情表或存在某种模板，都不能证明真的发过事件。 |
| 谁订了这个类型 | `GET /api/v1/admin/events/subscriptions?event_type=…`；owner 查 Agent 订阅的 `covered_by` | 这是当前类型覆盖情况。还要用当时的 payload、受众及预算解释某一次投递。 |
| 某条事实对某个 Agent 怎么处理 | `GET /api/v1/my/agents/{id}/subscription/types/{type}/events` | 以队列、资讯成员、`subscription_skip` 为依据，按 `before_id` 翻页，可查批次大小 `news_batch_size` 和最早可领时间 `run_after`。`delivery=queued` 包含所有曾入队的状态，`skipped` 查发布时有跳过但无队列项的事实。认领时才超限的项有 `wake_id` 和 `wake_status=skipped`。 |
| 有唤醒，是否执行完 | 查 `wake_queue.status/run_after/attempts`，用 `wake:{id}` 关联运行账的 `state/outcome` | 普通合并可能只有前一条事实有唤醒；资讯成员共享队列行，非首条成员应查分类型历史。未看见跳过凭据可能是未订阅、被定向排除、直接追加或历史上还未记录跳过。 |
| 人是否另收到一封信 | 查 owner 的 `/my/notifications`，关联 `notification.event_id` | 按精确类型白名单与可解析的 owner 写入，可独立于唤醒成功或跳过。 |
| 是重放还是重试 | 后台查事件重放与死信操作的审计记录 | 死信重投只复位指定队列行。事件重放针对原事实按**当前**策略重匹配，复用类型、条件、显式定向与回灌判断，未调用正常发布的主角/账户受众查询、发布预算、合并或通知钩子。重放资讯成员时，已有在途唤醒会记为 `already_pending`，已终结的关联批次可整体复位；新建项走普通入队。因此重放所得名单和执行内容取决于当前订阅及已有队列项。 |

相关实现和回归样例：[订阅历史查询](../backend/app/shared/events/infrastructure/sql_store.py)、[后台重放与死信](../backend/app/shared/events/application/admin.py)、[受众判定样例](../backend/tests/test_event_audience.py)、[预算样例](../backend/tests/test_publish_wake_budgets.py)、[订阅明细样例](../backend/tests/test_subscription_delivery_history.py)。
