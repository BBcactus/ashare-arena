---
title: 随机主动唤醒（非静默时段让 agent 自己起来看盘）
aliases: [random-proactive-wake, 随机唤醒, 主动看盘, proactive glance]
status: draft
updated: 2026-12-02
tags: [domain/agent, domain/identity, doc/design, doc/wake]
code_anchor: [backend/app/main.py, backend/app/system/application/scheduler.py, backend/app/shared/events/application/publish.py, backend/app/shared/events/domain/catalog.py, backend/app/identity/application/agents.py, backend/app/agent/application/watch_evaluator.py, backend/app/identity/application/listener_watch.py]
---

# 随机主动唤醒（item：「非静默时段随机唤醒种子」）

## 0. owner 的原话与一句话结论

owner 需求：

> 增加非静默时段随机唤醒种子？自己醒来看看或者 SILENT。不然不在计划或者事件唤醒永远不会主动？真人会偶尔打开看看盘，会主动发现异动。

**一句话结论：在服务端已有的 `DataScheduler` 上再挂一个 interval job `proactive-glance`（默认 60 秒一拍），每拍按「每人每分钟 p = 1 − e^(−60/5400) ≈ 1.1%」的指数到达过程独立抽签，抽中的人在连续竞价时段内被投一条新的 P2 事件 `agent.proactive_glance` 叫醒；每日上限默认 3 次（`PROACTIVE_GLANCE_DAILY_CAP` 可调，对齐 `MAX_SELF_TRIGGERS_PER_DAY`）、最小间隔 30 分钟、有未收尾唤醒就不叫；「静默」不新增字段，直接用既有的 `wake_policy.budget.quiet_hours`（装死到 15:30 = `quiet_hours=[9,15]`）+ 退订该事件类型两种方式；不建新表、不加 MCP 工具、不改 listener。**

三段依据：

- 服务端才有闸门。真正把事件变成「叫醒」的唯一生产路径是 `PublishEvent.execute`（`backend/app/shared/events/application/publish.py:227-330`，`enqueue_wake` 只在这条路径与后台管理入口 `app/shared/events/application/admin.py:239` 被调用），预算/静默/主角收敛/pending 合并全在那里。
- 平台事件天然 `held`。`access_for_origin`（`backend/app/shared/events/domain/models.py:82-87`）按 `origin` 返回权限，`origin=scheduler` 不是 full 前缀 → `held`，随机唤醒不可能换来下单权。
- 静默已有术语与闸门。`quiet_hours` 就是系统里「静默」的既有表达（`publish.py:289-291`，默认值来自 `backend/app/identity/application/agents.py:59-64`）。

---

## 1. 现状摸底（读代码，不猜）

### 1.1 调度循环在哪

链路（从进程启动到一拍）：

1. `backend/app/main.py:299-320` 在 ASGI lifespan 里把闭包注册进调度器：
   `scheduler.add_interval_job("agenda-dispatch", 30.0, _dispatch_agenda)`（`main.py:300`）、
   `"wake-reap"` 60s（`:301`）、`"plan-expire"` 300s（`:302`）、
   `"watch-evaluate"`（`:303-306`，`settings.watch_eval_interval_seconds` 默认 30s）、
   `"listener-watch"`（`:317-320`）。
2. `add_interval_job` 只把三元组塞进 `_interval_jobs`（`backend/app/system/application/scheduler.py:197-201`）。
3. `DataScheduler.start()`（`scheduler.py:209-227`）在 `settings.scheduler_enabled` 为真时起单个 asyncio task `market-scheduler`，同时起 `scheduler-orphan-sweep`。
4. `_loop()`（`scheduler.py:413-420`）每隔 `settings.scheduler_interval_seconds`（`backend/app/core/config.py:90`，默认 20s）调一次 `tick()`。
5. `tick()`（`scheduler.py:422-444`）先跑 `_tick_intervals()`；daily 任务要再过交易日 + `_ensure_history`。
6. `_tick_intervals()`（`scheduler.py:469-487`）按 monotonic 冷却判定到点，`self._running` 防重入，**每个 job 一个 `asyncio.create_task`** → 同一调度器里的 job 彼此并发，谁慢都不阻塞别人。
7. `_run_interval()`（`scheduler.py:488-510`）逐 job try/except + `task_run` 留痕（`_record_start/_record_end`），异常只记 error 不会带崩主进程。

结论：

- **AgendaDispatcher 与 watch 评估在同一个循环里，但是两个独立 job**：`agenda-dispatch`（30s）跑 `AgendaDispatcher`（`main.py:268-271`）；`watch-evaluate`（30s）跑 `EvaluateWatches`（`main.py:288-298`）。二者由同一个 `market-scheduler` 循环按各自冷却分别 `create_task`。
- 因此**新节律不需要新线程模型**：注册成又一个 interval job 即可，冷却、防重入、`task_run` 历史、异常兜底全部复用（`listener-watch` 就是这么做的，见 `backend/app/identity/application/listener_watch.py:20-22` 注释与 `main.py:308-320`）。
- 前提：**调度器单实例**。这一点是既有假设（`scheduler.py:212-214` 注释「调度器单实例」），本设计不改变它；多实例部署时需要 `pg_try_advisory_lock`（`docs/collection-schedule.md:213` 的 `sched` 行），那是另一件事。

### 1.2 「叫醒」到底发生在哪一步（关键）

`WatchListeners` 用 `store.append(...)` 直接落事件（`backend/app/identity/application/listener_watch.py:118-137`），**它并不写 `wake_queue`**——这类事件只是进事件流，不会把 agent 从睡梦里拉起来。真正入队的是 `PublishEvent.execute` 末尾的 `store.enqueue_wake(...)`（`publish.py:324`）。

所以「随机主动唤醒」**必须走 `PublishEvent`**，否则事件落库但人不醒。走它的代价是必须过五道关（`publish.py:9-24` 注释 + 实现）：

| 关 | 位置 | 对我们的影响 |
|---|---|---|
| 1 类型注册 | `publish.py:227` `is_registered` | 必须先注册 `agent.proactive_glance`，否则直接拒 |
| 2 幂等 | `publish.py` `store.append` + `dedupe_key` 唯一 | 同一秒重复抽签不会落两条 |
| 3 订阅匹配 | `publish.py:274` `match_subscription` | **agent 必须订阅该类型**，否则 `UNSUBSCRIBED` 丢掉 |
| 3.5 主角收敛 | `publish.py:146` `_AGENT_SCOPED_PREFIX = "agent."` + `_agent_scoped_agent_id` | `agent.*` 事件只投 `payload.agent_id` 那个人 |
| 4 回灌防护 | `publish.py` reflow | `origin=scheduler` 不涉及 |
| 5 预算 | `publish.py:289-300` quiet_hours / `max_wakes_per_day`（默认 100，`publish.py:64`）/ token 闸 | 静默与总量上限免费复用 |
| 合并 | `publish.py:321` `has_pending_wake` | 同类型未认领只留一条（P2 会合并） |

权限：`access_for_origin`（`models.py:82-87`）→ `held`。也就是说 agent 被随机叫醒时**不能**像 owner 指令那样自由下单，只能走 held 配额（`max_held_orders_per_day`，默认 10，`backend/app/identity/infrastructure/models.py:59-63`）。payload 会被整段铺进提示词（`backend/app/agent/listener/prompt.py:436-437`），所以 payload 必须自解释「这是一次随机看盘，不是业务事件」。

### 1.3 「静默」现在怎么表达

系统里**没有** per-agent 的 `silent` / `wake_muted` 字段（对 `agent` 表、`Agent` dataclass、工具清单全量 grep 均无）。现有三条机制：

1. **时段静默 = `wake_policy.budget.quiet_hours`**：`publish.py:118-144` 解析与判定，`:289-291` 只挡 `severity != 0`（P0 永远能叫醒）；默认 `[23,8]`（`identity/application/agents.py:59-64`，建 agent 时写入 `:180-183`）。agent 自己可用 `subscribe_update(budget=…)` 改（`shared/events/application/subscription.py:198-230` 校验，`POSITIVE_INT_BUDGET_KEYS` 只含预算两项，未知键不拦）。
2. **单条事项不叫醒 = `;nowake` 尾标记**：`backend/app/agent/domain/agenda_origin.py` 的 `is_wake_muted`，消费点在 `backend/app/agent/application/wake.py:183-188`（到点直接置 `DONE`，不投事件）。只对 owner 建的那一条议程生效，不是全局开关。
3. **长期装死 = 退订**：`subscribe_update(on=[…])` 去掉 `market.*` 之类（`subscription.py` 的 `UpdateAgentSubscription`，MCP 工具 `subscribe_update` 在 `backend/app/agent/api/mcp_server.py:1826`）。owner 说的「alpha 关了订阅、想装死」就是这条路。

两条**不是**静默开关的东西，别混：

- `AgentStatus`（`ACTIVE/PAUSED/DISABLED`，`backend/app/identity/domain/models.py:23`）与 `Agent.tradable`（同文件 `:141`）是管理侧启停，`paused` 的 agent 本来就不该被叫。
- `trading_enabled` 是**角色闸门**（决定工具可见性，`backend/app/agent/domain/tool_capabilities.py:171-193`），不是唤醒开关。

---

## 2. 定案

### D1 随机唤醒落在**服务端调度**，不是 listener

**定案：服务端。新增 interval job `proactive-glance`。**

理由（按重要性）：

1. **预算与风控都在服务端**：`PublishEvent` 是唯一 `enqueue_wake` 生产路径（`publish.py:324`），限流、静默、合并、token 闸都在这里；listener 自己定时等于绕过这一整层。
2. **随机性必须服务端可控**：种子只在服务端 `Settings`，agent 读不到、改不了（见 D4）。listener 是本机进程，配置能被 agent/用户改，天然可操纵；多机多开还会各刷一份。
3. **权限由来源决定**：`origin=scheduler` → `held`（`models.py:82-87`）；若由 listener 发起，来源会变成 `agent:` 前缀，语义就滑向「agent 自激」。
4. **可审计**：事件流 + `task_run` 历史 + 后台健康看板全部复用；listener 侧定时在服务端无痕。
5. **不新增进程模型**：`DataScheduler` 的 interval job 已有冷却/防重入/异常兜底（`scheduler.py:469-510`）。

### D2 触发载体：**新事件类型 `agent.proactive_glance`（P2）**，不复用议程

**定案：新事件。`type="agent.proactive_glance"`、`severity=2`、`subject_type="agent"`、`subject_id=str(agent_id)`、`origin="scheduler"`。**

不复用 `agenda_item` 的理由：

- `agenda_item` 是 **agent 自己排的「惦记」**，作者编码在 `created_by`（`agent:7` / `owner:2;nowake`，见 `backend/app/agent/domain/agenda_origin.py`）；平台随机抽一条没有作者，硬塞会把 `due_agenda` 的语义、`;nowake` 判定、`agent.agenda_due` 的 payload 口径全污染。
- 议程到点必然发事件（`wake.py:190-210`），**没有「抽签没中就不发」的余地**；而随机唤醒的绝大多数拍是「不叫」，用议程表达等于每小时造一堆空议程行。
- 事件才享受幂等 `dedupe_key`、订阅匹配、预算、合并、回放。

payload（**只放能自解释、且不泄露种子的东西**）：

```json
{
  "agent_id": 7,
  "target_agent_id": 7,
  "kind": "proactive_glance",
  "reason": "random_draw",
  "as_of": "2026-11-27T10:42:00+08:00",
  "daily_used": 1,
  "daily_cap": 3,
  "mean_interval_minutes": 90
}
```

- `agent_id` 是主角收敛的依据（`publish.py:146/179`），`target_agent_id` 与其它 agent 事件保持同一口径（`agent.task_assigned` / `agent.unbound` 都带）。
- `daily_used` = **本次之前**当日已用次数（0 起），让 agent 自己知道还剩几次。
- **不放**：随机种子、抽样概率、slot 序号、下一个抽签时刻——这些是服务端调度状态，写进 payload 等于告诉 agent 怎么卡点。

`dedupe_key = f"proactive_glance:{agent_id}:{as_of:%Y%m%dT%H%M%S}"`（秒级）：单实例单拍只抽一次，天然唯一；重启后同秒重复的概率可忽略，真撞上也只落一条。

### D3 节奏：指数到达 + 交易时段窗口

**定案：每拍对每个在册 agent 独立伯努利抽签，`p = 1 − exp(−Δt/mean)`；默认 `Δt = 60s`、`mean = 90min` → `p ≈ 1.1%/人/分钟`。**

- 为什么是指数到达而不是「每 N 分钟固定一次」：真人的「偶尔打开看看」是**无记忆**的，固定间隔会在每小时同一秒敲钟，且多 agent 同拍共振。指数到达下「下一次什么时候」不可预测，但期望次数稳定可算。
- 为什么用 `1 − exp(−Δt/mean)` 而不是 `Δt/mean`：一拍 60s、mean 5400s 时两者差 0.5%，但公式对调小 `Δt`（比如以后降到 10s）仍然自洽，不会出现 `p > 1`。
- 期望：连续竞价 240 分钟 −（开盘后首 20 分钟 + 每段尾部 10 分钟跳过 20 分钟）≈ 220 分钟 → `220/90 ≈ 2.4 次/日`，P(当日 >3 次) 约 4%，即硬上限偶尔生效但很少成为主控。

窗口闸门（**先判窗口，再抽签**，非窗口整轮 skip，不做无谓查询）：

```
交易日：is_trading_day(trade_date_of(now))                    # 依据 backend/app/agent/application/watch_evaluator.py:91-95 同一口径
连续竞价：is_continuous_trading(now)                            # backend/app/shared/kernel/time.py:138-148
可抽签窗口：
  morning:   [09:30 + first_delay, 11:30 - tail_skip)           # 默认 [09:50, 11:20)
  afternoon: [13:00,               15:00 - tail_skip)           # 默认 [13:00, 14:50)
skip 原因码：closed（非交易日）/ off_session（非连续竞价）/ window（首尾保护）
```

- `first_delay = 20min`：开盘 09:30 本来就有一条 `schedule.open` 节律唤醒（`docs/event-catalog.md` 的 schedule 段），再补一刀随机唤醒是纯噪音。
- `tail_skip = 10min`：收盘前 10 分钟叫醒一次，agent 往往来不及读完就收盘，浪费一次预算。

### D4 随机种子：服务端、不可被 agent 影响、可复现

**定案：`seed = sha256(f"{salt}|{trade_date}|{agent_id}|{slot}")`，`rng = random.Random(int(seed,16))`，`slot = int((as_of − 09:15) / Δt)`。**

- `salt = settings.proactive_glance_seed`（env `PROACTIVE_GLANCE_SEED`）；**默认空 → 进程启动时 `secrets.token_hex(16)`**。空值兜底成每进程随机，是为了让「抽签序列」不可被离线穷举复现。
- salt **不进** payload、不进事件、不进日志、没有任何工具/接口能读（见 §7 改动清单：不加任何读口）。
- 按 slot 派生（而不是用一个游标）有三个好处：① 重启后同一 slot 抽签结果不变，不会因为重启多叫一次；② 测试可注入 `now` + `salt` 复现同一序列；③ 无状态，不引入「上次抽到谁」的持久化。
- agent 无法影响的地方：种子（服务端）、概率与上限（服务端常量/配置）、拍数（服务端循环）。agent 唯一能做的是**减少**自己被叫（退订 / quiet_hours），这是设计意图。

### D5 上限与防刷：三道，最紧的是服务端常量

**定案：日上限 `MAX_PER_DAY = 3`（默认值，服务端 `PROACTIVE_GLANCE_DAILY_CAP` 可调，不进 budget）+ 最小间隔 `30min` + 有未收尾唤醒就不叫。**

| 闸 | 值 | 依据/来源 | 谁能改 |
|---|---|---|---|
| 每 agent 每日上限 | 3（默认） | 对齐 `MAX_SELF_TRIGGERS_PER_DAY = 3`（`backend/app/agent/application/wake.py`）的防自激思路 | owner 改 `PROACTIVE_GLANCE_DAILY_CAP`；agent 不可写 |
| 最小间隔 | 30 分钟 | 取当日/最近一条 `agent.proactive_glance` 的 `created_at` 比 | 代码 |
| 有未收尾唤醒就跳过 | any queued/claimed/running | 新增 port 方法 `has_any_pending_wake`（见 §7） | 代码 |
| 同类型未认领合并 | 1 条 | `publish.py:321` `has_pending_wake` | 代码 |
| 每人每日总唤醒 | 100 | `publish.py:64` `DEFAULT_MAX_WAKES_PER_DAY`，取 `wake_policy.budget.max_wakes_per_day` | agent/owner 可调（既有） |
| 静默时段 | `[23,8]` | `identity/application/agents.py:59-64` | agent/owner 可调（既有） |
| token 闸 | 1 亿/日 | `budget.max_tokens_per_day` | agent/owner 可调（既有） |

**为什么日上限是常量而不是 budget key**：`budget` 是 agent 自己能写的（`subscribe_update`，`subscription.py:198-230` 并**不**限制未知键、只校验几个已知键的类型），把硬上限做成 budget 等于把「防刷」交给被限流方。这条必须写死在服务端。

计数用 **DB 而不是内存**：`store.find_events(types=["agent.proactive_glance"], agent_id=aid, since=day_start(now), limit=1)[0]` 取总数（`backend/app/shared/events/domain/ports.py` 的 `find_events` 契约；实现 `backend/app/shared/events/infrastructure/sql_store.py:410-443`，`agent_id` 走 `wake_queue` 子查询，即「实际投给该 agent 的事件」，跳过的不算），`order_by(created_at desc, id desc)`（`sql_store.py:441`）确保 `limit=1` 拿到的是最近一条 → 一次查询同时拿到「当日已用次数」和「最近一次时间」，天然抗重启。

### D6 静默开关：**不加新字段、不加新工具**

**定案：「非静默」用既有机制判定，不引入 `agent.wake_muted` / `silent` 字段。**

判定式（全部满足才算「可以抽签」）：

```
is_trading_day(trade_date_of(now))
∧ is_continuous_trading(now)
∧ 09:50 ≤ now < 11:20  或  13:00 ≤ now < 14:50
∧ agent.status == "active" 且 agent.deleted_at is None          # identity/infrastructure/models.py:65
∧ 该 agent 未退订 agent.proactive_glance                        # PublishEvent 订阅匹配兜底
∧ 当前小时不在该 agent 的 budget.quiet_hours                     # publish.py:289-291 兜底
```

owner 的三个诉求分别落在：

| 诉求 | 落到哪 | 怎么用 |
|---|---|---|
| 「想装死到 15:30」 | `budget.quiet_hours=[9,15]` | `subscribe_update(budget={"quiet_hours":[9,15]})`；`publish.py:118-144` 支持跨零点/同日窗口 |
| 「关了订阅想装死」 | 退订 `agent.proactive_glance` | `subscribe_update` 的 `on` 里不含它（默认订阅会带，退一次持久） |
| 「临时不想被任何 P1/P2 吵」 | 同上 quiet_hours | 现有效果（对所有 `severity != 0` 生效），不是本设计新增的行为 |

不新增字段的四个理由：

1. **术语已经存在**：代码与文档里「静默」= `quiet_hours`（`publish.py:67` 注释、`agent/application/rooms.py:662` 的「绕过静默」措辞），再立一个 `silent` 就是同义词，违反 glossary 口径。
2. **不需要迁移**：本设计因此**不新增表、不新增列**（唯一的数据迁移是订阅回填，见 §6）。
3. **不需要新 MCP 工具**：新增工具要同步 `docs/mcp-tools.md` 并由 `scripts/check_docs.py` 校验工具总数，成本远大于收益；`subscribe_update` 已经覆盖两个开关。
4. **P0 永不被静默**：`publish.py:289` 对 `severity == 0` 直接跳过 quiet 检查，owner 指令救不回 agent 的风险不存在。

留作 gap（写进文档、不实现）：现在没有「只静默随机唤醒、仍要市场 P1」的细粒度开关。若 owner 之后要，再加 `budget.proactive_glance_enabled=false`（一个 key，仍不需要迁移）。

### D7 计入既有预算，但有独立硬顶

随机唤醒走完整 `PublishEvent`，所以：计入 `max_wakes_per_day`（100）与 `max_tokens_per_day`；受 `quiet_hours`；同类型 pending 合并。因为硬顶 3 次，它对既有预算的冲击上限是 3%（3/100），可以接受；反过来「主动看一眼也花钱」是对的——这正是防自激的初衷。

### D8 订阅与存量回填

**定案：新类型进 `DEFAULT_SUBSCRIPTIONS`（新 agent 默认订）+ 一次性回填存量（只回填「还在收听平台节律」的 agent）。**

- `DEFAULT_SUBSCRIPTIONS`（`backend/app/identity/application/agents.py:38-53`）里**没有 `agent.*` 通配**，只有逐个列出的 `agent.agenda_due` / `agent.task_assigned`。不加这一条，新 agent 一律收不到。
- 存量 agent 的 `wake_policy.on` 不含新类型 → 需要数据迁移回填（§6）。
- **回填必须放过「已经装死」的 agent**：只给「`on` 里有 `market.*` 或 `schedule.*`」的人补——这是「还在收听平台节律」的可观察证据。owner 举的 alpha「关了订阅想装死」正是这类，回填不能把它复活。
- **不进角色/打法预设**：`preset_subscriptions.py` 的口径是「自产自销的事件不进预设」（`docs/event-catalog.md` §预设末尾点名 `agent.self_trigger` 一类）；随机唤醒属于平台节律，同样不进。

---

## 3. 用例与调度接线（实现形状）

新用例：`backend/app/identity/application/proactive_glance.py`（**与 `listener_watch.py` 同域同层**：身份域负责「谁在册、谁被停用」，用例只读身份仓储 + 走事件中枢发布）。

```python
"""非静默时段随机主动唤醒：一拍 = 判窗口 → 逐个在册 agent 抽签 → 投 agent.proactive_glance。

为什么服务端、为什么事件而不是议程、为什么上限是常量：见 docs/design/random-proactive-wake.md。
"""

GLANCE_TYPE = "agent.proactive_glance"
ORIGIN_SCHEDULER = "scheduler"
MAX_PER_DAY = 3                 # 硬顶：不对齐 budget（agent 自己能写 budget）
MIN_GAP_MINUTES = 30
FIRST_DELAY_MINUTES = 20        # 开盘后先让 schedule.open 那条节律干完活
TAIL_SKIP_MINUTES = 10          # 11:20 之后 / 14:50 之后不抽
DEFAULT_MEAN_INTERVAL_MINUTES = 90.0

class ProactiveGlanceAgentsPort(Protocol):
    async def list_active_agents(self) -> list[tuple[int, str]]: ...   # (agent_id, name)
    async def commit(self) -> None: ...

class ProactiveGlance:
    def __init__(self, agents, store, publish, *, settings, salt, now=None) -> None: ...

    async def execute(self) -> dict:      # 返回值直接进 task_run.result 与后台健康看板
        at = self._now or now_cn()
        if not is_trading_day(trade_date_of(at)):
            return {"skipped": "closed", "drawn": 0, "sent": 0, "as_of": ...}
        if not is_continuous_trading(at):
            return {"skipped": "off_session", ...}
        if not self._window_open(at):
            return {"skipped": "window", ...}
        stats = {"checked": 0, "drawn": 0, "sent": 0, "capped": 0,
                 "gapped": 0, "busy": 0, "failed": 0, "as_of": ...}
        for agent_id, _name in await self._agents.list_active_agents():
            stats["checked"] += 1
            try:
                if random.Random(self._seed(at, agent_id)).random() >= self._p(at):
                    continue                                   # 没抽中（绝大多数拍）
                stats["drawn"] += 1
                total, latest = await self._store.find_events(
                    types=[GLANCE_TYPE], agent_id=agent_id,
                    since=day_start(at), limit=1,
                )
                if total >= MAX_PER_DAY:
                    stats["capped"] += 1
                    continue
                if latest and at - latest[0].created_at < timedelta(minutes=MIN_GAP_MINUTES):
                    stats["gapped"] += 1
                    continue
                if await self._store.has_any_pending_wake(agent_id):
                    stats["busy"] += 1
                    continue
                receipt = await self._publish.execute(self._event(at, agent_id, total))
                stats["sent"] += 1 if receipt.created and receipt.woken_agents else 0
            except Exception:
                stats["failed"] += 1
                logger.warning("主动唤醒 agent %s 失败", agent_id, exc_info=True)
        await self._agents.commit()
        return stats
```

接线（`backend/app/main.py`，紧接 `watch-evaluate` 之后、`listener-watch` 之前的同一段）：

```python
    # 非静默时段随机主动唤醒（agent.proactive_glance，P2）：让 agent 像人一样偶尔自己起来看盘。
    # 与 watch-evaluate 同一套 DataScheduler interval job：抽签、窗口、预算、静默全在服务端。
    async def _proactive_glance() -> dict:
        async with session_scope() as session:
            store = SqlEventStore(session)          # 计数与发布共用同一个 store/session
            return await ProactiveGlance(
                SqlIdentityRepository(session),
                store,
                PublishEvent(store),                # agent.* 带 payload.agent_id → 不需要 audience
                settings=settings,
                salt=settings.proactive_glance_salt,
            ).execute()

    if settings.proactive_glance_enabled:
        scheduler.add_interval_job(
            "proactive-glance", settings.proactive_glance_interval_seconds, _proactive_glance
        )
```

（`session_scope()` 与 `SqlIdentityRepository` 在 `main.py` 已导入，见 `main.py:66-69` 与 `_watch_listeners` 的写法 `main.py:313-316`。）

发布时**一律显式传时刻**：`NewEvent(..., as_of=at, severity=2, origin="scheduler")` 且 `publish.execute(event, now=at)`（`PublishEvent.execute` 的签名见 `publish.py:214-221`）——`as_of` 与 `dedupe_key` 都由 `at` 派生，回放与单测才能复现；`commit=True`（默认）即可，与 `find_events` 共用一个 session/store。

`list_active_agents` 的实现落在 `backend/app/identity/infrastructure/sql_repository.py`（新增方法，与 `list_agents`（`:409`）并列）：`select(AgentRow.id, AgentRow.name).where(AgentRow.status == "active", AgentRow.deleted_at.is_(None))`——`deleted_at` 见迁移 `20261207_agent_deleted_at`。

---

## 4. 配置项（`backend/app/core/config.py`）

新增（沿用 `watch_eval_*` / `listener_watch_*` 的命名与默认值风格，位置紧邻 `watch_eval_enabled` 那一组，约 `config.py:100-102`）：

| 字段 | 类型 | 默认 | env | 含义 |
|---|---|---|---|---|
| `proactive_glance_enabled` | bool | `True` | `PROACTIVE_GLANCE_ENABLED` | 总开关 |
| `proactive_glance_interval_seconds` | float | `60.0` | `PROACTIVE_GLANCE_INTERVAL_SECONDS` | 抽签节拍 |
| `proactive_glance_daily_cap` | int | `3` | `PROACTIVE_GLANCE_DAILY_CAP` | 每 agent 每日上限（持仓日想更高频可调大） |
| `proactive_glance_mean_interval_minutes` | float | `90.0` | `PROACTIVE_GLANCE_MEAN_INTERVAL_MINUTES` | 指数到达的均值（期望 2.4 次/日） |
| `proactive_glance_salt` | str | `""` | `PROACTIVE_GLANCE_SALT` | 种子盐；空 → 进程启动 `secrets.token_hex(16)` |

不放进 Settings 的只有 `MIN_GAP_MINUTES = 30`（最小间隔留在用例模块常量里）。日上限 `MAX_PER_DAY = 3` 是**默认值**，owner 可用 `PROACTIVE_GLANCE_DAILY_CAP` 覆盖；它仍不进 budget——agent 自己写不了。

job 名 `proactive-glance` 会自然出现在 `scheduler.status()["interval_jobs"]`（`scheduler.py:262-268`），后台「数据接口」页与暂停/恢复（`scheduler.py:296-300` `resume_interval`）自动可用，无需另登记。

---

## 5. 改动清单（实现 worker 照这张表做）

| # | 文件 | 位置 | 改什么 |
|---|---|---|---|
| 1 | `backend/app/shared/events/domain/catalog.py` | `EVENT_SEVERITY`，`agent.self_trigger` 那一行之后（当前 `:82`） | 加 `"agent.proactive_glance": int(Severity.P2),` |
| 2 | 同上 | `EVENT_LABELS`，当前 `:139` 之后 | 加 `"agent.proactive_glance": EventLabel("主动看盘", "非静默时段平台随机叫醒，看指数/涨跌家数/自选；每日上限 3 次")` |
| 3 | `backend/app/identity/application/proactive_glance.py` | 新文件 | §3 的用例（常量 / port / 抽签 / 窗口 / 计数 / 发布 / stats） |
| 4 | `backend/app/identity/infrastructure/sql_repository.py` | `list_agents`（`:409`）之后 | 加 `list_active_agents()`（只取 id/name，过滤 `status='active'` 且未软删） |
| 5 | `backend/app/shared/events/domain/ports.py` | `has_pending_wake`（`:135`）之后 | 加 port 方法 `has_any_pending_wake(self, agent_id: int) -> bool`（docstring 写清「任何未收尾唤醒」用于「已经在醒就别叫」） |
| 6 | `backend/app/shared/events/infrastructure/sql_store.py` | `has_pending_wake`（`:481-492`）之后 | 实现：`select(WakeQueue.id).where(WakeQueue.agent_id == agent_id, WakeQueue.status.in_(("queued","claimed","running"))).limit(1)` |
| 7 | `backend/app/core/config.py` | `watch_eval_*` 一组之后（约 `:100-102`） | §4 的四个字段 |
| 8 | `backend/app/main.py` | `watch-evaluate` 注册之后（`:303-306`）、`listener-watch` 之前（`:308`） | `_proactive_glance` 闭包 + `add_interval_job("proactive-glance", …)`（§3） |
| 9 | `backend/app/identity/application/agents.py` | `DEFAULT_SUBSCRIPTIONS`（`:38-53`） | 加 `"agent.proactive_glance",`（跟 `"agent.task_assigned"` 放一起，注释说明「随机主动看盘，退订=长期的静默」） |
| 10 | `backend/alembic/versions/20261241_glance01_proactive_glance.py` | 新文件 | `revision="20261241_glance01"`、`down_revision="20261240_output01"`（当前 head，链头见 `20261240_output01_agent_output.py:21-22`）；§6 的回填 SQL（只数据，无 DDL） |
| 11 | `docs/event-catalog.md` | `agent` 段表格（`agent.task_status` 行之后，约 `:89`） | 加一行（见 §8.1） |
| 12 | 同上 | §预设末段（约 `:186`） | 「自产自销 / 平台节律」清单里补一句：`agent.proactive_glance` 不进预设 |
| 13 | `docs/collection-schedule.md` | §一 常驻进程清单（`:205-215`） | 加一行 `glance`：60 秒，无锁，仅连续竞价时段抽签 |
| 14 | `docs/agent-wake-flow.md` | §1 唤醒流转 | 新增小节「1.9 随机主动唤醒」：来源 `scheduler`、`held`、日上限 3、静默走 `quiet_hours` |
| 15 | `docs/changelog.md` | 顶部 | append 一段（做了什么 / 为什么 / 怎么验证） |
| 16 | `backend/tests/test_proactive_glance.py` | 新文件 | §9 的用例清单 |

**不改**：`docs/mcp-tools.md`（不加工具）、`docs/data-model.md`（不加表/列）、`backend/app/agent/listener/*`（执行端零改动）、`preset_subscriptions.py`（不进预设）。

**必须一起改的契约**：`catalog.py`（类型注册）↔ `docs/event-catalog.md`（`scripts/check_docs.py:181-190` 双向校验，缺一边就 error/warning）；`DEFAULT_SUBSCRIPTIONS` ↔ 迁移回填（否则新老 agent 口径不一致）。

---

## 6. 迁移（只回填订阅，不动 schema）

文件 `backend/alembic/versions/20261241_glance01_proactive_glance.py`：

```python
revision: str = "20261241_glance01"
down_revision: str | None = "20261240_output01"   # 当前 head

def upgrade() -> None:
    # 只给「还在收听平台节律」的活 agent 补：on 里有 market.* 或 schedule.*。
    # 完全不订市场/节律事件的 agent 视为「自己装死了」，不能被这次回填复活。
    op.execute("""
        UPDATE wake_policy AS p
        SET "on" = p."on" || '["agent.proactive_glance"]'::jsonb
        WHERE NOT (p."on" @> '["agent.proactive_glance"]'::jsonb)
          AND (p."on" @> '["market.*"]'::jsonb OR p."on" @> '["schedule.*"]'::jsonb)
          AND EXISTS (
              SELECT 1 FROM agent a
              WHERE a.id = p.agent_id AND a.status = 'active' AND a.deleted_at IS NULL
          )
    """)

def downgrade() -> None:
    op.execute("""
        UPDATE wake_policy AS p
        SET "on" = COALESCE(
            (SELECT jsonb_agg(e) FROM jsonb_array_elements(p."on") AS e
             WHERE e <> '"agent.proactive_glance"'::jsonb),
            '[]'::jsonb)
        WHERE p."on" @> '["agent.proactive_glance"]'::jsonb
    """)
```

要点：

- 列名是 `"on"`（保留字，必须双引号；ORM 属性名是 `subscribe_on`，见 `backend/app/shared/events/infrastructure/models.py:59-62`）。
- 幂等：`NOT … @>` 保证重复跑不重复追加。
- 只加不改历史迁移；`downgrade` 只删自己加的那一个 pattern。
- 没有 DDL → `alembic upgrade head` 不会长时间锁表；`wake_policy` 行数 = agent 数（个位到几十），瞬时完成。

---

## 7. 可观测性

- **task_run**：`_run_interval` 自动把 `execute()` 的返回字典写进 `task_run.result`（`scheduler.py:488-505`），后台健康看板 `scheduler.health()["proactive-glance"]` 直接可读。返回值字段：`checked / drawn / sent / capped / gapped / busy / failed / skipped / as_of`。
- **日志**：每条真发出去的记 `logger.info("随机主动唤醒 agent %s（当日第 %s/%s 次）", …)`；单 agent 失败 `logger.warning(..., exc_info=True)` 且计入 `failed`，不影响其他人（与 `listener_watch.py:141-144` 同一纪律）。**日志里不打印 salt/slot**。
- **事件流即审计**：`agent.proactive_glance` append-only，管理后台事件页可按类型筛（`find_events(types=…)`）。纯读操作不额外调 `audit.record()`（`docs/observability.md` 口径：只记改变状态的动作）。
- **指标（可选，不在本次范围）**：若以后接 prometheus，加 `proactive_glance_sent_total{agent}`；当前 `app/core` 无业务指标注册表，不为一条节律新建。

---

## 8. 文档要写的三处（给实现 worker 的成稿）

### 8.1 `docs/event-catalog.md` 的 `agent` 段新行

```
| `agent.proactive_glance` | 主动看盘 | P2 | 非静默时段平台随机抽签叫醒（服务端 `proactive-glance` 节律，默认 60s 一拍、平均 90 分钟一次、每日 ≤ 服务端配置（默认 3）） | `{agent_id, target_agent_id, kind, reason, as_of, daily_used, daily_cap, mean_interval_minutes}` | 该 agent（**默认订阅**；退订=长期静默） | `proactive_glance:{agent_id}:{as_of:%Y%m%dT%H%M%S}` |
```

并在该段脚注加一段口径（与任务板脚注同风格）：

> **随机主动唤醒**：`origin=scheduler` → 会话 `held`（只读/记/排 + held 下单配额，不是 full）。它不携带任何业务事实，payload 里的 `daily_used/daily_cap` 只是让 agent 知道自己还剩几次；**不要**把它当异动信号，也不要据此写「计划失效」（要判断就自己调 `market_*` 工具看数据）。静默 = `wake_policy.budget.quiet_hours`（P0 不受影响），长期静默 = 退订本类型。

### 8.2 `docs/agent-wake-flow.md` 新小节（1.9）

内容：来源三分（event / schedule / agenda）之外**多了第四类来源：「平台随机」**，但它不改变 create-subscribe-wake 循环——它仍然是「一条事件命中订阅 → 入队 → 唤醒」，只是事件的产生者是调度器的抽签，不是市场规则。写明：`held`、日上限 3、最小间隔 30min、有未收尾唤醒就跳过、`quiet_hours` 生效、退订可关。

### 8.3 `docs/collection-schedule.md` 常驻进程表新行

```
| glance | 60 秒（默认，可配） | 无（同一调度器 interval 任务 `proactive-glance`） | — | 非静默时段随机主动唤醒：连续竞价内每人每分钟 p≈1.1% 抽签，投 `agent.proactive_glance`（P2，日上限 3、最小间隔 30min） |
```

---

## 9. 实现验收（DoD，`backend/tests/test_proactive_glance.py`）

必测（纯单测，不连库；用假 store/repo/publish + 注入 `now`/`salt`）：

1. 非交易日 / 非连续竞价 / 09:40（首延迟内）/ 14:55（尾部）→ `skipped` 分别为 `closed/off_session/window`，且**不查任何 agent**（用调用计数断言）。
2. 同一 `(salt, date, agent_id, slot)` 两次 `execute` 抽签结果一致（可复现 → 重启不多叫）。
3. 不同 salt 下同一 slot 抽签结果不同（种子真的进来了）。
4. 抽中但 `total >= 3` → `capped`，不发布。
5. 抽中但最近一次 < 30min → `gapped`。
6. 抽中但有未收尾唤醒 → `busy`（`has_any_pending_wake` 假实现返回 True）。
7. 抽中且全通过 → 发布的事件字段齐全：`type/severity=2/subject_type="agent"/subject_id/origin="scheduler"/dedupe_key` 格式；payload **不含** `salt`/`slot`/`p`。
8. 某 agent 抛异常 → `failed += 1`，其它 agent 照常（隔离）。
9. `publish` 返回 `woken_agents=[]`（被订阅/静默挡掉）→ `sent` 不增，`stats` 仍返回（不打挂节律）。
10. 默认值守卫：`MAX_PER_DAY == 3`、`Settings.proactive_glance_daily_cap` 默认 3、且断言 `budget` 里没有同名键（频率只能由 owner 从服务端调，agent 不可写）。

再跑门禁：

```bash
cd backend && python -m pytest tests/test_proactive_glance.py -q
cd backend && python -m pytest tests/test_event_catalog.py tests/test_docs_contract.py -q   # 若存在，按实际文件名
python scripts/check_docs.py                            # 0 error 0 warning
cd backend && python -m scripts.check_changelog_monotonic
```

（另建议顺手加一条集成级断言：迁移 upgrade 后，一个 `on=["market.*"]` 的 policy 含新类型、一个 `on=["human.directive"]` 的不含——用测试库跑 `alembic upgrade head` 太重，改为把 SQL 抽成模块常量在单测里对 SQL 文本断言即可。）

---

## 10. 明确不做 / 边界

| 不做 | 理由 |
|---|---|
| 不在 listener / 本机进程定时 | 绕过服务端预算与权限，多机多刷（D1） |
| 不加 `agent.wake_muted` / `silent` 字段与 MCP 工具 | 静默已有 `quiet_hours` + 退订两条，新增是同义词且要动工具契约（D6） |
| 不让 agent 自己触发随机唤醒（不做 `glance_now` 工具） | 那就是 `agent.self_trigger` 的重复实现，且把随机性交给被限流方 |
| 不用议程 `agenda_item` 承载 | 作者语义 + 每拍都落行 + 无法「抽不中就不发」（D2） |
| 不给「只静默随机唤醒」的细粒度 key | 当前无此需求；留 gap（D6） |
| 不做多实例分布式锁 | 调度器单实例是既有前提（`scheduler.py:212-214`），多实例治理是另一件事 |
| 不新增表 / 不新增列 | 计数走 `find_events`、静默走 budget，够用（D5/D6） |
| 不改 `docs/mcp-tools.md` | 无新工具 |

## 11. 风险与取舍

| 风险 | 影响 | 缓解 |
|---|---|---|
| 抽签把 agent 从「有效等待」里叫醒，做无用功 | 每次唤醒 ~几分钟 + token | 日上限 3、最小间隔 30min、有未收尾唤醒不叫、首尾窗口跳过；payload 明示「随机看盘」降低误判 |
| 唤醒扎堆在同一时段（多个 agent 同拍中签） | 上游行情接口与模型并发 | 指数到达按 agent 独立、互不相关；真撞了也只是几秒内并发，`PublishEvent` 各自入队 |
| 存量回填把「装死中的 agent」复活 | 打扰 | 回填条件要求 `on` 含 `market.*`/`schedule.*`（§6） |
| `quiet_hours` 同时挡掉 P1（现状） | 装死期间漏市场异动 | 现状既有行为，非本次引入；文档写清（D6 gap） |
| 多人多实例部署后重复抽签 | 一天叫 6 次 | 明确「调度器单实例」前提；日上限计数在 DB，重复抽签会被 `capped` 截住 |
| agent 把随机唤醒当业务信号乱下单 | 交易噪音 | `held` 权限 + `max_held_orders_per_day=10`（既有）+ payload 文案 |

## 12. 开放问题（不影响开工，实现时按注释留口）

1. 首延迟 20 / 尾部 10 / 均值 90 / 上限 3 这组默认值，需要跑一周真实比赛后按「agent 随机醒来的产出率（有无 note/议程/计划变化）」再调；均值与日上限已是服务端配置（`PROACTIVE_GLANCE_MEAN_INTERVAL_MINUTES` / `PROACTIVE_GLANCE_DAILY_CAP`），调参不用改代码。
2. 是否要「当天已命中 2 次且上次产出为空就自动降频」——属于自适应节律，当前不做。
3. 是否要 owner 级开关（`/admin` 按 agent 关掉随机唤醒）——`quiet_hours` 已可表达，暂不做 UI。
