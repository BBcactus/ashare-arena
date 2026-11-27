---
title: 唤醒流转与会话管理
aliases: [Agent Wake Flow, 唤醒链路, 唤醒会话]
status: implemented
updated: 2026-11-27
tags: [domain/agent, domain/events, doc/design]
code_anchor: [backend/app/shared/events, backend/app/agent/listener, backend/app/agent/application/wake.py]
---

# 唤醒流转与会话管理

这篇回答三个问题：

1. **一条事件怎么变成一次唤醒**——从 `PublishEvent.execute` 到 `run_record` 落库，每个节点指到代码；
2. **项目里四种「会话」分别是什么**——唤醒会话、DM、群聊、agent 内部对话，各自活在哪张表、谁来清；
3. **prompt 是怎么拼出来的**——每一段的数据来源、缺数据时的样子、截断规则。

> 阅读顺序建议：先看 §1 的流转图建立骨架，再看 §2 的反例理解「为什么会投错人」，
> 最后用 §3/§4 查表。术语以 [glossary](glossary.md) 为准；监听进程本身见
> [agent-listener](agent-listener.md)，桥接契约见 [agent-bridge](agent-bridge.md)，本文不重复。

## 1. 唤醒流转

### 1.1 十一步与代码位置

| # | 步骤 | 代码位置 | 关键事实 |
|---|---|---|---|
| 1 | 事件产生 | `backend/app/shared/events/application/publish.py:107` `PublishEvent.execute` | 五道关：类型注册 → dedupe → 订阅匹配 → 回灌防护 → 预算/合并 |
| 2 | 按主角收敛 | `publish.py:76` `_account_scoped_account_id` + `publish.py:154` `AccountAudiencePort.agents_for_account` | 只有 `trading.*` / `risk.*` 带 `payload.account_id` 时收敛；实现见 `backend/app/shared/events/infrastructure/directory.py:80` |
| 3 | 订阅匹配 | `backend/app/shared/events/domain/matching.py:82` `match_subscription` | `on` 通配 → `where` → `targeted_away` → `is_reflow`，顺序固定 |
| 4 | 预算与合并 | `publish.py:256-323` | P0 不受预算、不合并；其余依次过 `quiet_hours` → `max_wakes_per_day` → `max_tokens_per_day` → 同类型 pending 合并，每个跳过都记原因（§1.7） |
| 5 | 入队 | `publish.py:186` → `SqlEventStore.enqueue_wake` | `wake_queue.status=queued`，`run_after=now + coalesce_ms/1000` |
| 6 | 领取 | `backend/app/shared/events/api/routes.py:274` `POST /wakes/claim` → `ClaimWakes`（`wake.py:68`） | `claim_wakes` 先置 `claimed`，`ClaimWakes` 再置 `running` 并 `open_run`（`run_record.state=running`） |
| 7 | listener 起 CLI | `backend/app/agent/listener/daemon.py:301` `_drain`；`runner.py:268` `run_cli_streaming` | 单实例、串行；SSE 只是通知，**不认领**（`PeekWakes`） |
| 8 | prompt 拼装 | `backend/app/agent/listener/prompt.py:321` `build_prompt` | 详见 §4 |
| 9 | CLI 干活 | `backend/app/agent/api/mcp_server.py` | 统一返回 `{fact, gap, evidence, as_of}` |
| 10 | 收尾 | `routes.py:356` `POST /agent/wake/done` → `CompleteWake`（`wake.py:103`） | `outcome=acted\|noop\|blocked\|partial`；`run_record.state=ok` + `wake_queue.status=done` |
| 11 | 失败 / 超时 | `wake.py:152` `FailWake`、`wake.py:172` `ReapTimeouts`、`wake.py:226` `ReapStaleClaims` | 退避 5s/30s/120s，4 次后 `dead`；心跳 90s 无更新 / **该任务类型的分档上限**收尸（§1.5） |

> 说明：`agent.wake_done` 虽然登记在事件目录里，但当前**没有发布点**——收尾走的是
> `POST /agent/wake/done` 这个同步接口，不是事件。两者名字像，别混。

### 1.2 主链路

```mermaid
flowchart TD
  S(["平台决定叫醒某个 agent"]) --> P["① 事件产生<br/>publish.py:107 PublishEvent.execute"]
  P --> G1{"类型已注册？"}
  G1 -- 否 --> X1["InvalidArgument<br/>catalog 未登记"]
  G1 -- 是 --> G2{"dedupe_key 已存在？"}
  G2 -- 是 --> X2["created=false<br/>幂等返回，不唤醒"]
  G2 -- 否 --> A["store.append<br/>INSERT event"]
  A --> H["通知旁路<br/>notification/dispatch.py:112<br/>SAVEPOINT 内写 notification"]
  A --> C{"② 按主角收敛<br/>publish.py:76"}
  C -- "trading./risk. 且带 account_id" --> C1["AccountAudiencePort<br/>directory.py:80<br/>绑定账户且 active 的 agent"]
  C -- "agent.*（待补）" --> C2["item 86：按 payload.agent_id<br/>目前仍广播"]
  C -- "其它类型" --> C3["广播：取全部 wake_policy"]
  C1 --> M["③ 订阅匹配<br/>matching.py:82 match_subscription"]
  C2 --> M
  C3 --> M
  M --> M1{"on 通配命中<br/>且 where 命中？"}
  M1 -- 否 --> K1["skipped: unsubscribed"]
  M1 -- 是 --> M2{"payload.target_agent_id<br/>指向别人？"}
  M2 -- 是 --> K2["skipped: targeted_away"]
  M2 -- 否 --> M3{"origin=agent:<自己><br/>且 60s 内？"}
  M3 -- 是 --> K3["skipped: reflow 防自激"]
  M3 -- 否 --> B{"④ 预算与合并<br/>publish.py:282-321"}
  B -- "非 P0 且落在 quiet_hours" --> K6["skipped: quiet_hours"]
  B -- "非 P0 且当日已满<br/>max_wakes_per_day" --> K4["skipped: wake_budget"]
  B -- "非 P0 且当日 token 超预算" --> K7["skipped: token_budget"]
  B -- "非 P0 且已有同类型<br/>pending 唤醒" --> K5["skipped: coalesce"]
  B -- 通过 --> E["⑤ enqueue_wake<br/>wake_queue status=queued<br/>run_after=now+coalesce_ms"]
  E --> L["⑥ POST /wakes/claim<br/>routes.py:274 → ClaimWakes"]
  L --> R["wake_queue: claimed → running<br/>open_run: run_record state=running<br/>session_id=wake:<id>"]
  R --> D["⑦ listener daemon._drain<br/>daemon.py:301"]
  D --> CMD["runner.run_cli_streaming<br/>runner.py:268<br/>注入 prompt + ARENA_* 环境"]
  CMD --> T["⑧ prompt 拼装<br/>prompt.py:321 build_prompt"]
  T --> CLI["⑨ CLI 干活"]
  CLI --> MCP["MCP 工具<br/>mcp_server.py<br/>返回 fact/gap/evidence/as_of"]
  MCP --> HB["旁路：POST /listener/heartbeat<br/>刷新 run_record.last_heartbeat_at"]
  MCP --> W["⑩ POST /agent/wake/done<br/>CompleteWake"]
  W --> OK["run_record state=ok + outcome<br/>wake_queue status=done"]
  D -. "进程失败/超时" .-> F["⑪ FailWake / ReapTimeouts<br/>wake.py:152 / :172"]
  F --> RT{"attempts ≥ 4？"}
  RT -- 否 --> BK["5s / 30s / 120s 后<br/>status=queued"] --> L
  RT -- 是 --> DEAD["wake_queue status=dead<br/>run_record state=failed"]
  F --> TO["run_record state=timeout<br/>或 failed"]
```

### 1.3 时间与权限口径

- **`run_after`**：入队时按 `wake_policy.budget.coalesce_ms` 后移（默认 0）。它只决定「什么时候可领」，
  不保证「到点立刻跑」——listener 串行，前一轮没结束就继续排队。
- **`priority`**：`min(policy.priority, event.severity)`，数字越小越先领；`claim_wakes` 按
  `priority, created_at` 排序，并用 `FOR UPDATE SKIP LOCKED` 让多个 listener 不抢同一条。
- **`access`**：由 `origin` 决定（`backend/app/shared/events/domain/models.py:72` `access_for_origin`）。
  `human:` / `owner` / `chat:` 前缀 → `full`；其余（`rule` / `scheduler` / `market` / `risk` / `trading` / `agent:*`）→ `held`。
  `held` 不是 prompt 里的一句劝告：连续竞价内可限量自主下单（受 mandate +
  `agent.max_held_orders_per_day`），集合竞价与非交易时段 `order_place` 会在风控前置被拒。
- **心跳**：listener 每 30s `POST /listener/heartbeat` 上报 `active_runs` + `run_tokens`，服务端只刷新这些 run 的
  `last_heartbeat_at` 与进度列 `token_live`（认领回执下发的角色档位见 [agent-listener](agent-listener.md) §7.1.4）。CLI 退出了但回调丢了（`active_runs` 里没有该 run）也会在 90s 后被收。

### 1.4 失败与收尸（两条分支都要看）

| 场景 | 入口 | 行为 |
|---|---|---|
| agent 主动报错 | `FailWake`（`wake.py:152`） | `_retry_or_dead`：`attempts < 4` → 退避后回 `queued`；`attempts ≥ 4` → `dead`；`run_record=failed` |
| 进程死了 / 回调丢了 | `ReapTimeouts`（`wake.py:172`） | 只收 `state=running` 且（心跳早于 90s 或 `started_at` 超该任务类型的上限）的 run；`run_record=timeout` 后同样走 `_retry_or_dead` |
| 认领了但没跑起来 | `ReapStaleClaims`（`wake.py:226`） | `status=claimed` 超 120s 且没有 running run → 回 `queued`，`attempts-1`（这次不算它头上） |
| agent 行已不存在 | `ReapOrphanWakes`（`wake.py:255`） | 清孤儿 `wake_queue` / `wake_policy` / `run_record`；软删 agent 的行还在，不清 |
| 采集任务跑到一半进程重启 | `TaskRunWriterPort.abandon_running`（`system/infrastructure/task_run_repository.py`） | 启动时把 `status=running` 且超过 **`task_run` 档上限**的任务改 `error`（原因文案带类型与上限） |
| 运维强制收 | `POST /wakes/reap?timeout_seconds=N` | 显式超时优先于心跳判活，按年龄强收，只作为人工手段 |

`ReapTimeouts` 的判据有两条，缺一不可：**新 listener**（心跳 channel 带 `run_liveness`）按 90s 判；
**老 listener** 不上报能力，只能等所属类型的上限。运行中的 run 不会被误杀——只要 heartbeat 还在刷。

### 1.5 超时按任务类型分档（item 114）

owner 2026-11-23 的决定：**长任务不是一刀切放宽，而是按类型分档**。上限只有一个来源：
`backend/app/core/config.py` 的 `task_timeout_tiers`（`类型=秒` 逗号分隔）与
`task_timeout_default_seconds`；解析与判定在 `backend/app/shared/events/domain/timeouts.py`。

| 任务类型（`TaskKind`） | 怎么认出来的 | 默认上限 | 谁在用 |
|---|---|---|---|
| `agent_wake` | `run_record.session_id` 前缀 `wake:` | `21600`（6h） | 一次唤醒（含长会话、盘后复盘） |
| `model_call` | 前缀 `chat:` | `3600`（1h） | 单次模型调用 |
| `task_run` | 前缀 `task_run:`；采集任务另按 `task_run` 档收孤儿 | `1800`（30min） | 数据采集 / 定时任务 |
| `unknown` | 其它任何前缀 | 落 `task_timeout_default_seconds`（默认 6h） | 兜底 |

- **未知类型不会崩也不会被安静放过**：落到默认档，`limit_source=default`，日志里能直接看出来。
- **运维覆盖还在**：`/wakes/reap?timeout_seconds=N` 与 `ReapTimeouts(timeout_seconds=...)` 仍按年龄强收，
  日志标 `来源=override`。
- **回收记录**：`ReapTimeouts.execute()` 返回 `list[StaleRun]`，每条带
  `run / kind / limit_seconds / limit_source / elapsed_seconds`；`/wakes/reap` 的 `runs` 数组把这些字段透出，
  日志一行 `唤醒超时回收：run=… session=… agent=… kind=… 实际=…s 上限=…s 来源=tier|default|override`
  （`timeouts.py` 的 `describe_stale`）。调档时先看这一行，不要凭印象改配置。
- 上限改这里就够了，别在 `main.py` / 路由 / 采集器里再写一遍数字（`tests/test_task_timeouts.py`
  的 `test_settings_are_the_single_source_of_tiers` 守着这条）。

### 1.6 节律事件（`schedule.*`）由 agent 自己声明

owner 2026-11-23 的第二个决定：**系统不固定给所有 agent 安排盘后任务**——需不需要盘后调度由 agent 自己决定，
平台只负责「到点了把事件发出来」。

```mermaid
flowchart LR
  A["agent 在一次唤醒里判断<br/>『今天盘后我要复盘』"] -->|wake_schedule(event_type=schedule.reflect, due_at=15:10)| B["agenda_item<br/>created_by=agent:7;schedule=schedule.reflect"]
  B -->|到点| C["AgendaDispatcher.execute<br/>agent/application/wake.py"]
  C -->|"schedule.reflect + target_agent_id=7"| D["event（origin=scheduler, dedupe=schedule.reflect:7:20261123T1510）"]
  D -->|订阅 schedule.* 且 payload.target_agent_id==7| E["只唤醒 agent 7"]
```

- **声明入口**：MCP 工具 `wake_schedule(due_at, reason, kind, event_type)`（`agent/api/mcp_server.py`）
  或 `POST /wake/schedule`（`agent/api/routes.py`）。`event_type` 可选，必须是 catalog 里已注册的
  `schedule.*`（open / pre_plan / auction / close / reflect / research）——否则 422，不会留下半条议程。
  不传 `event_type` 就是普通议程，到点照旧发 `agent.agenda_due`。
- **发布点**：`backend/app/agent/application/wake.py` 的 `AgendaDispatcher.execute`。它读 `agenda_item.created_by`
  上的 `;schedule=<type>` 标记（`agent/domain/agenda_origin.py`），命中就发那条 `schedule.*`
  （`subject_type=agent`、`subject_id=<agent>`、payload 带 `target_agent_id`、`origin="scheduler"`）。
  `PublishEvent` 禁止 agent 自建 `schedule.*`（防自激），所以发布点只能是平台这一处。
- **只叫醒声明者**：`schedule.*` 仍走订阅匹配，但 payload 带 `target_agent_id`，`match_subscription` 的
  `targeted_away` 会把别的 agent 判成 `TARGETED_AWAY` 跳过。所以「默认订阅 `schedule.*`」不等于「每天都被拉起来」，
  没声明时点的 agent 完全不受影响。
- **幂等三层**：①`agenda_item` 那条从 `pending` 改 `due` 与发事件同事务；②事件的 `dedupe_key` 是
  `事件类型 + agent + 当天该分钟`（`schedule_dedupe_key`），同日同时点重复声明只落一条事件；
  ③重启后只捞 `status=pending` 的议程，已 `due` 的不会再发。
- **降级**：若某事件类型后来从 catalog 移除，`AgendaDispatcher` 打 warning 并按普通议程发 `agent.agenda_due`，
  宁可多叫一次也不静默丢唤醒。
- **边界**：`backend/app/system/**/scheduler.py` 里既有的采集调度（涨停池 15:05、龙虎榜 17:00–20:00 窗口轮询等）不受影响，
  本机制只管「agent 的节律事件」，不新建全局盘后任务。

### 1.7 注意力预算（默认值与执行现状）

`wake_policy.budget` 四个键的默认值在 `backend/app/identity/application/agents.py:56`
`DEFAULT_BUDGET`，只在**新建 agent** 时写库；存量行用
`python -m scripts.bump_wake_budget` 幂等修正（默认 dry-run）。

| 键 | 默认 | 谁在读 | 执行现状 |
|---|---|---|---|
| `max_wakes_per_day` | 100 | `publish.py:290-297` | **生效**：P1/P2 在 `count_wakes_since >= 上限` 时丢弃（`skipped_reasons[agent]=wake_budget`），P0 永远投递；按 `wake_queue` 行数计，重跑同一条不重复计数 |
| `max_tokens_per_day` | 100_000_000 | `publish.py:298-305` → `SqlEventStore.sum_tokens_since` | **生效**（item 132）：按当日 `run_record.token_used` 汇总，超限丢弃（原因 `token_budget`）。数据源是 listener 收尾时上报的 `input_tokens + output_tokens`（`daemon.py`）；没跑过当日 run 时汇总为 0，不会误伤 |
| `coalesce_ms` | 0 | `publish.py:315-321` | 生效：`run_after = now + coalesce_ms/1000` |
| `quiet_hours` | `[23, 8]` | `publish.py`（静默闸） | **生效**（item 132）：入队前按 `CN_TZ` 小时判断，静默窗口内 P1/P2 不唤醒（原因 `quiet_hours`）；`[start, start]` 视为「不静默」，支持 `[22, 6]` 跨零点 |

**唤醒冷却（item 271，发布侧参数，不读 `wake_policy`）**：`PublishEvent(wake_cooldowns={type: 秒})`
对指定事件类型压「叫醒」频率——同一 agent 在窗口内已被同类事件叫醒过（`find_events(agent_id=…)` 按
`wake_queue` 反查，不是 `has_pending_wake` 的 `queued` 单态）就只落库不入队，原因码 `wake_cooldown`；
P0 不受冷却约束。为什么放在发布侧：这是「事件源的固有频率」，跟订阅方偏好无关，逐个 agent 配一遍
漏配就回到刷屏。当前只有 `market.news_flash` 用（`NEWS_WAKE_COOLDOWN_SECONDS=900`）——3 分钟一轮
三源资讯 ≈ 1000–1500 条/日，条条叫醒会在开盘两小时吃穿 100 次/日预算，还会把额度从别的 P1 事件那里抢走。

**跳过原因可追**（item 132）：`PublishReceipt.skipped_reasons: dict[agent_id, reason]` 与
`skipped_agents` 同序给出原因码（`reflow` / `scoped_out` / `quiet_hours` / `wake_budget` /
`token_budget` / `coalesced` / `enqueue_conflict`），同时落一条
`logger.info("唤醒跳过 event=%s agent=%s reason=%s")`——agent 问「为什么没叫醒我」时
先看这里，不要靠猜。P0（`severity=0`，安全底线）**绕过静默与两道额度**：宁可多叫一次，
也不能因为配置把止损提醒吞掉。

2026-11-23 诊断口径（`python -m scripts.diagnose_wakes`）：单 agent 单日最高 84 次，
没有撞到 100 上限，所以这次不动 `max_wakes_per_day`；token 上限从 800k 抬到 100M
是因为长会话一天百万起步，80 万会在下午把 agent 压成只读。

### 1.8 存储层语义契约（由 `backend/tests/test_event_store_conformance.py` 固化）

上面第 5 / 6 / 10 / 11 步的可靠性，全部压在三张表（`event` / `wake_queue` / `run_record`）的语义上。
这些语义不写在 `SqlEventStore` 的方法注释里，而是由 `backend/tests/test_event_store_conformance.py`
用 `EventStorePort` 的公开方法钉住——**换存储/换队列实现时照跑这组断言即可**（分片 S5，
见 `docs/plan/core-assets-plan.md` §5.1；架构层视角见 `docs/architecture.md` §4.6）。

| 对应步骤 | 契约 | 破约的后果 |
|---|---|---|
| 5 入队 | 同一 `(event_id, agent_id)` 只入队一次，重复入队返回 `False`，不产生第二条 | 重投/重放会叫醒两次，烧双倍 token |
| 6 领取 | 一条唤醒离开 `queued` 后**不能被第二个消费者再领**（`claimed`/`running` 不是可领状态） | 两个 listener 同时跑同一轮，写操作重复 |
| 11 失败 | 失败回队必须**复用同一行**、`attempts` 累计，到上限进 `dead`；不能丢、不能复制 | 失败被静默吞掉，或死信判定永远到不了 |
| 10 收尾 | `run_record` 的 `running → ok/failed/timeout` 终态**不可回退**，`ended_at` 不被后到回调重置 | 运行时长/成功率统计被迟到回调改写 |
| 11 失败 | 失败原因（`FailWake(reason=...)`）事后可查 | 死信只剩「失败了」，排查只能靠翻日志 |
| 10 收尾 | 终态 run 的 `token_*` **允许且只允许补写一次**：迟到回调带实测用量时补齐（`token_measured` false→true），未计量回调不许覆盖 | 自动唤醒轮的真实用量被 5 万估算顶替，预算与成本视图失准（item 224） |

**上面最后两条曾经不满足，item 215 已补齐**（原来钉着 `@pytest.mark.xfail(strict=True)`，现在断言原样保留、标记已摘）：

- **终态守卫**：`SqlEventStore.close_run` 的 `UPDATE` 带 `WHERE state = 'running'`。对已收尾的 run 再调是
  幂等空操作（不抛、不改 `state`、不重置 `ended_at`）——at-least-once 下迟到的收尾回调不能被当成第二次收尾。
  没加 DB 约束：`close_run` 是 `run_record` 状态列的**唯一写者**，把守卫放在语句里比放约束里更好排错。
- **失败原因**：`run_record.failure_reason`（TEXT，可空，迁移 `20261233_runfail01`）。`FailWake` 传
  `reason or None`；`ReapTimeouts` 顺手把 `describe_stale(...)` 的判据（类型 / 实际时长 / 上限档 / 来源）
  落进同一列——两个收尾路径共用一列，事后翻一行就知道是「心跳停了」还是「撞了硬上限」。
  空串转 NULL：不把「没给原因」和「原因为空」写成一样。**没放进 `outcome`**：`outcome` 是枚举
  （acted/noop/blocked/partial）且被结果分布复用，自由文本塞进去会把统计口径搞脏。

`FailWake` 至今**没有生产调用点**，这是有意的：listener 的失败分支统一 `wake.done(outcome="blocked")`
（`backend/app/agent/listener/daemon.py` 里 `result.ok and not failed_output` 三目），服务端拿不到
「这一轮失败了」这个事实；系统侧卡死由 `ReapTimeouts` 按心跳活性判。真接上要先在 listener 侧区分退出码
并新增一次上报——生造一条「随时会失败」的服务端路径只会制造假失败。契约（重试退避 + 原因落库）由
conformance 与单测直接调 `FailWake` 钉住，接上时实现不用再动。

### 1.8.1 token 账为什么允许「补写一次」（item 224）

终态守卫（上面第 10 条）管的是 `state` / `outcome` / `ended_at`，**不管 token 列**——这两件事在同一轮里
由**两条不同的上报路径**先后来写：

| 谁 | 什么时候 | 带 token 吗 | 落到哪 |
|---|---|---|---|
| agent 轮内调 MCP `wake_done`（`backend/app/agent/api/mcp_server.py` 的 `wake_done` 工具） | 每轮收尾时 agent 自己调 | ❌ 只有 `session_id/outcome/summary` | `run_record` 先关成 `token_measured=false` + `token_billed=50000`（估算） |
| listener 进程退出时 `client.done(...)`（`backend/app/agent/listener/daemon.py` 的 `_run_session` 收尾） | 幂等收尾 | ✅ `RunResult.token_usage`（四个计数 + `source`） | 补写 `token_input/output/cache_*` / `token_billed` / `usage_source` |

人工对话轮（owner 发消息那种）agent 不调 `wake_done`，由 listener 一次收尾，所以从来不出问题；
`origin=scheduler/rule/agenda` 的自动轮两条路径都会走，先到的那条没有 token 数——**这就是 item 224 里
「`token_measured=false` 而同一轮 SSE 里明明有 `usage` 事件」的成因**。

所以 `SqlEventStore.close_run` 命中终态守卫时不是纯空操作，而是转 `backfill_run_usage`：

- 只改 token 列，`state/outcome/ended_at` 保持第一次收尾的值；
- 只接受 `usage.measured=True`，且 `WHERE token_measured = false`（重投不累加、先到的实测快照为准）；
- 未计量回调（比如服务端代关补发）一律不改：把实测值覆盖回 5 万估算等于把预算里的真实消耗抹掉。

`CompleteWake` 的幂等分支（`backend/app/shared/events/application/wake.py`）负责调这次补写，回执里带
`usage_backfilled` 便于排查。两条 transport 的归一（ACP `usage_update` 累计快照 / CLI `result` usage）
都在 listener 侧（`backend/app/agent/listener/usage.py` 的 `grown`），服务端只认归一后的四个计数。

### 1.9 随机主动唤醒（item 265，第四类来源）

前面 §1.6 说来源三分：`event`（市场规则反射）/ `schedule`（节律）/ `agenda`（惦记）。
`agent.proactive_glance` 加了**第四类：平台随机**。但它不改变创建-订阅-唤醒循环——
仍然是一条事件命中订阅 → 入队 → 唤醒，只是事件的产生者是调度器的抽签，不是市场规则，
也不是 agent 自己排的议程（不复用 `agenda_item`：议程到点必然发事件，而绝大多数拍是「不叫」）。

| 维度 | 事实 |
|---|---|
| 谁产出 | 服务端 `DataScheduler` 的 interval job `proactive-glance`（`backend/app/main.py`，默认 60s 一拍），用例是 `backend/app/identity/application/proactive_glance.py` 的 `ProactiveGlance` |
| 节奏 | 每人每拍独立伯努利抽签，`p = 1 − exp(−Δt/mean)`；Δt=60s、mean=90min → 约 1.1%/人/分钟，期望 ≈2.4 次/交易日 |
| 窗口 | 交易日 ∧ 连续竞价 ∧（09:50–11:20 或 13:00–14:50）。开盘后 20 分钟（`schedule.open` 刚叫过）与每段收盘前 10 分钟不抽 |
| 种子 | `sha256(salt|交易日|agent_id|slot)`，按 slot 派生，无状态可复现（重启不会因为换了进程多叫一次）；salt 不进 payload、不进日志、无读口 |
| 三道闸 | 日硬上限 `MAX_PER_DAY=3`（代码常量，**不进 budget**）→ 最小间隔 30min（比当日最近一条的 `created_at`）→ `has_any_pending_wake`（已经在醒着就跳过） |
| 权限 | `origin=scheduler` → 会话 `held`（只读/记/排 + held 下单配额），**不是 full** |
| 静默 | `wake_policy.budget.quiet_hours`（P0 不受影响）；长期静默 = 退订 `agent.proactive_glance`。**不加新字段、不加新工具** |
| 订阅 | 新 agent 走 `DEFAULT_SUBSCRIPTIONS`；存量由迁移 `20261241_glance01` 回填，**只补 `on` 含 `market.*` 或 `schedule.*` 的活 agent**（已经完全退订市场/节律的不复活） |
| 可观测 | 返回值进 `task_run.result`：`checked/drawn/sent/capped/gapped/busy/failed/skipped/as_of`；后台健康看板读 `scheduler.health()["proactive-glance"]` |

为什么上限是代码常量而不是 budget key：budget 是 agent 自己能写的（`subscribe_update`），
把防刷放进被限流方可写的字段等于没有防刷。agent 唯一能做的是**减少**自己被叫（退订 /
`quiet_hours`），这是设计意图。设计取舍与概率推导见 `docs/design/random-proactive-wake.md`。

## 2. 反例：一条事件为什么会被投给别人

订阅匹配是「**事件 → 所有订阅者**」的广播模型。没有收敛主角时，一条属于 A 的事件会叫醒所有
订了这类事件的人。下面两件都是真事。

### 2.1 `agent.agenda_due` 同时唤醒 agent 3 和 4

```mermaid
flowchart LR
  AG["agenda_item#6<br/>agent_id=4 到期"] --> AD["AgendaDispatcher<br/>wake.py:109<br/>NewEvent(type=agent.agenda_due, payload.agent_id=4)"]
  AD --> PUB["PublishEvent.execute<br/>payload 里有 agent_id<br/>但 publish 只认 account_id"]
  PUB --> POL["wake_policy 全量"]
  POL --> A3["agent 3<br/>DEFAULT_SUBSCRIPTIONS 含 agent.agenda_due"]
  POL --> A4["agent 4<br/>同一条订阅"]
  A3 --> W3["wake_queue: agent 3 被叫醒<br/>看到不属于自己的议程"]
  A4 --> W4["wake_queue: agent 4 正常"]
  style W3 stroke:#e64545,stroke-width:2px
```

- **机制**：`DEFAULT_SUBSCRIPTIONS`（`backend/app/identity/application/agents.py`）给每个 agent 都订了
  `agent.agenda_due`；`AgendaDispatcher` 的 payload 里明明有 `agent_id`，但 `PublishEvent` 的收敛
  只实现了 `trading.*` / `risk.*` 的 `account_id`（item 75，`AccountAudiencePort`）。
- **代价**：被误唤醒的 agent 会花一次完整 token 预算去读一条跟自己无关的议程；如果它按自己的
  理解去「处理」，还会写出错误的 note / plan。
- **状态**：**修复中（item 86）**。口径与 item 75 一致——`agent.*` 事件带 `payload.agent_id` 时，
  只投给该 agent（同样要校验 agent 行存在且 `status=active`），不再依赖订阅侧自觉。
  当前 develop 分支尚未合并，本文按「现有广播行为 + 待补收敛」写。

### 2.2 11-22 周日 `market.limit_up` 带 11-20 的数据

```mermaid
flowchart LR
  F["POST /system/pulse?force=true<br/>周日 11-22"] --> P["PulseEngine.execute<br/>pulse.py:81"]
  P --> DAY["day = trade_date_of(as_of)<br/>= 2026-11-22"]
  P --> Q["GetZtPool.execute(now=周日)<br/>trading_dates.py:25<br/>非交易日 → 回上一交易日 11-20"]
  Q --> DATA["读回 11-20 的涨停池<br/>is_final=true"]
  DAY --> SIG["pool_signals(stocks, day=11-22)<br/>pulse_rules.py:97"]
  DATA --> SIG
  SIG --> EV["market.limit_up<br/>payload.trade_date=11-22<br/>dedupe=pulse:market.limit_up:11-22:600xxx"]
  EV --> BAD["agent 被叫醒，以为 11-22 有 28 只涨停<br/>实际是 11-20 的池子"]
  style BAD stroke:#e64545,stroke-width:2px
```

- **机制**：`_pool`（`pulse.py:179`）只取 `fact["stocks"]`，把 `fact["trade_date"]` 丢了；
  `pool_signals` 用**巡检日** `day` 打 `payload.trade_date` 和 dedupe。`resolve_trade_date` 在
  非交易日回上一交易日是**正确**的读法，错在写事件时没有把「数据真实交易日」带出来。
- **触发条件**：`force=true` 绕过了 `is_continuous_trading`；正常定时巡检周日不跑。
- **状态**：**修复中（item 85）**。正确口径是：池数据的 `trade_date` 以 `GetZtPool` 返回的
  `fact.trade_date` 为准，事件 payload 同时带 `trade_date`（数据日）与 `as_of`（巡检时点）；
  如果数据日 ≠ 巡检日，要么不投，要么在 payload 里明确标 `stale=true`。
  **当前分支代码仍是 `day` 打标**（`backend/app/system/domain/pulse_rules.py:120`），
  合入 item 85 后请按新代码复核本节。

## 3. 会话管理

### 3.1 四种「会话」不是一回事

| 会话 | 标识 | 表 / 关键列 | 谁开 | 谁读 | 状态取值 | 清理 |
|---|---|---|---|---|---|---|
| **唤醒会话** | `wake:<id>`（`session_of`，`wake.py:39`） | `wake_queue`：`id/agent_id/event_id/priority/status/attempts/run_after/claimed_at/created_at`；`run_record`：`id/agent_id/session_id/state/outcome/token_used/token_live/origin/access/started_at/last_heartbeat_at/ended_at` | 平台 `enqueue_wake` 入队 | prompt 第二段的「会话号」；`wake_done` 用它回填；`/me/agents/:id` 历史页读 `run_record` | `wake_queue.status`：`queued/claimed/running/done/dead/coalesced`；`run_record.state`：`running/ok/failed/timeout`；`outcome`：`acted/noop/blocked/partial` | `ReapOrphanWakes` 清 agent 行不存在的；`ReapStaleClaims` 回收超租约的；**没有按时间 TTL**，done/dead 行保留 |
| **对话（DM）** | `(principal_id, agent_id)` | `chat_message`：`id/agent_id/role/content/trace_id/batch_id/client_message_id/meta/created_at`；`chat_dm_read`：`principal_id/agent_id/last_read_id/updated_at` | 用户与 agent 私聊，用户消息落 `role=user`，agent 回合落 `role=agent` | `/chat` 左侧会话列表；未读红点按 `chat_dm_read.last_read_id` 算 | `chat_message.role`：`user/agent/system`；`chat_dm_read` 无记录 = 从未读 | append-only，无 TTL；用户注销时 `user_purge` 连附件、消息、会话一起删 |
| **群聊** | `chat_room.id` | `chat_room`：`id/owner_user_id/name/kind/last_message_at/last_message_preview/owner_last_read_seq/archived_at/created_at`；`chat_room_member`：`room_id/agent_id/role/joined_at`；`chat_room_message`：`id/room_id/sender_type/sender_id/content/reply_to_id/mentions/recalled_at/meta/created_at` | 用户建群（`kind=group`），把 agent 拉进 `chat_room_member` | `/chat` 群聊；未读角标按 `owner_last_read_seq` 算 | 房间：`archived_at` 非空 = 已归档；消息：`recalled_at` 非空 = 已撤回（内容保留）；`sender_type=user/agent/system` | 归档是软删（`archived_at`），消息不物理删；用户注销时按房间清理 |
| **agent 内部对话** | `agent_conversation.id` | `agent_conversation`：`id/agent_id/title/last_sequence/cli_sessions/created_at/updated_at`；`agent_conversation_events`：`id/conversation_id/batch_id/sequence/kind/payload/source_event_id/created_at` | agent 自己（listener 每轮把 CLI 流写进来） | listener 用 `cli_sessions[cli_name]` 做 `--resume`；`/chat` DM 的流式气泡经 turn 通道读 `agent_conversation_events` | `kind`：`delta/progress/done/error/reset`；`source_event_id` 唯一防重放 | `agent_conversation_events` 随 `agent_conversation` 级联删除；用户注销时清 |

**关于「内部对话在前端哪看」**：没有独立的「内部对话」页。用户能看到的只是 `/chat` 里 DM 的流式
回复（`delta/progress` 经 turn 通道回放到气泡）；`agent_conversation.cli_sessions` 是**续用凭据**，
不是给人读的聊天记录。`/me/agents/:id` 展示的是 `run_record` 的唤醒历史，不是这张表。

### 3.2 一次唤醒会碰到的表

按发生顺序：

| 阶段 | 表 | 读/写 | 事务边界 |
|---|---|---|---|
| 发布 | `event` | INSERT | 与下一条同一个事务（`PublishEvent` 所在 session） |
| 发布 | `wake_queue` | INSERT | 同上；`ON CONFLICT (event_id, agent_id) DO NOTHING` 幂等 |
| 发布旁路 | `notification` | INSERT | **SAVEPOINT**（`session.begin_nested()`，`notification/application/dispatch.py:118`）；失败只回滚通知，不影响事件入队 |
| 领取 | `wake_queue` | UPDATE `claimed → running` | `POST /wakes/claim` 的 session；`claim_wakes` 与 `open_run` 同事务 |
| 领取 | `run_record` | INSERT `state=running` | 同上 |
| 上下文 | `desk` / `note` / `event` / `agent` | SELECT | listener 4 个独立 HTTP 读（`/desk`、`/notes`、`/events`、`/agent/me`），**不共享事务**，各自 `as_of` |
| 干活 | 业务表（`oms_order`、`note`、`plan`、`agenda_item`…） | INSERT/UPDATE | 每次 MCP 调用一个独立请求/事务；写操作旁路 `audit_log`（同事务 append-only） |
| 心跳 | `run_record` | UPDATE `last_heartbeat_at` | `POST /listener/heartbeat`，独立事务、独立节奏 |
| 收尾 | `run_record` / `wake_queue` | UPDATE `ok/done` 或 `failed/timeout/dead` | `CompleteWake` / `FailWake` / `ReapTimeouts` 各自 session；**不写 `event`** |

两条边界容易看错：

- **通知不是核心链路**。它和事件写在同一个 PostgreSQL 事务里，但包在 savepoint 中——通知表写失败
  只会让那一条通知消失，事件与唤醒照常提交。排障时看到「有事件、没通知」先查这里。
- **`wake_done` 不产生事件**。收尾只改 `run_record` + `wake_queue`。想看「这轮干了什么」读
  `run_record.outcome` 和 agent 自己写的 `note` / `audit_log`，不要去事件流里找 `agent.wake_done`。

## 4. Prompt 拼接

> 记忆的分层、存在哪、换机器 / 换 agent 会丢什么，见 [agent-memory](agent-memory.md)。
> prompt 怎么变成可查询的平台数据（分段上报、后台按轮查看、两轮 diff），见 [prompt-management](prompt-management.md)。

### 4.1 实际结构

`build_prompt`（`backend/app/agent/listener/prompt.py:588` → `build_prompt_sections` `:552`）拼的是**四段固定内容 + 两段可选 + 收尾**，
顺序不变：

| 段 | 标题 | 数据来源 | 拿不到时 | 截断 |
|---|---|---|---|---|
| 一 | `## 一、你是谁` | `GET /agent/me` → `name` + `mandate` | mandate 缺失时各字段显示 `?`（见 §4.3 修复口径） | 无 |
| 二 | `## 二、现在什么情况` | claim 返回的 `origin/event_type/session_id/event_payload` + listener 本机时间 `now_text` + `access` | 时间缺失显示「见 MCP 工具返回的 as_of，不要凭记忆猜时间」 | 无 |
| 三 | `## 三、你能用什么工具` | `prompt.py` 静态常量 | — | 无 |
| 四 | `## 四、上次你留了什么` | `GET /desk`（`thesis/open_questions/watchlist`）+ `GET /notes?limit=3` | 全空显示「你还没有留下任何东西（desk 是空的、没有笔记）——先弄清楚再动手。」 | `open_questions` 前 5、`watchlist` 前 10、notes 前 3；超整份预算时再折叠更早的笔记 |
| 附 | `## 最近事件（倒序，最新在前）` | `GET /events?limit=10` | 无事件则整段不出现 | 10 条；超出追加「…… 还有 N 条，用 `event_list` 工具查全量」；超整份预算时从最旧的往前丢 |
| 五 | `## 五、owner 的持久指令（只读，不许改）` | listener 启动参数 `--notes` 指向的本地 markdown 文件 | 文件空/不存在则整段不出现 | 无（文件本身由 owner 控制） |
| 尾 | `## 收尾（必须）` | `CLOSING_RULES` 静态常量 | — | 无（v2 起含**增量原则**：没有新东西就不发消息、要发只写增量；item 273 S4 起含**行情流可以静默**：只是价格波动、没越判据 → `noop` 静默收尾，事件类唤醒仍需给判断） |

**整份 prompt 的预算（item 219）**：`build_prompt_sections` 拼完后按 `ARENA_PROMPT_MAX_CHARS`
（默认 `100000`，`0` = 关闭）检查总长度，**只有超了才裁**：

1. `memory`：从最旧的笔记开始折叠，保留「还挂着的疑问」与「主线判断」；
2. `recent`：从最旧的往前丢；
3. `tools`：先丢「返回统一 `{fact, gap, evidence, as_of}`」这段说明，仍超才截尾部。

`who` / `situation` / `closing` **永不裁**——会话号、当次授权、收尾契约是运行必需。
被裁的段正文留 `……（已按 100k 预算折叠更早的笔记 N 条）` / `……（已按 100k 预算折叠更早的事件 M 条）`，
`PromptSection.truncated=true` 只落在**实际被裁**的段上（分段上报照此展示）。100k 是上限不是目标：
正常一轮约 5k，未超预算时输出与裁剪前逐字节相同。

**更正两个常见误解**：

1. 任务/旧文档里说的「六段、授权块独立」与代码不符。**授权块（held/full）嵌在第二段里**，
   不是独立标题；「四、上次你留了什么」**不调** `plan_list` / `agenda_list`，只读 desk + 最近 3 条笔记。
   计划和议程要 agent 自己用 MCP 工具去查。
2. 续用会话（`--resume`）走的是 `build_resume_prompt`（`prompt.py:477`）：只给「这一轮新发生了什么 +
   当次授权 + owner 指令 + 收尾」，身份/desk/笔记由 CLI 会话自己带回来，避免每轮重灌约 3.6KB。

**第 9 段：交接摘要（只在轮换轮出现）**。命中会话轮换（`rotate_verdict`，item 203）时，listener 会把
`## 交接摘要（上一会话已轮换，你是接手的新会话）` 追加到**全量 prompt 末尾**——它由 `daemon.py` 在
`build_prompt` 之外拼（`backend/app/agent/listener/daemon.py:1125`，内容来自 `GET /chat/messages` 的最近 N 条），
所以不在上表、也不在 `prompt.py` 里。看到这一段说明「上一会话已归档，这是新会话接手」，不是 prompt 拼错了。
细节见 [agent-listener](agent-listener.md) 的轮换节。

### 4.2 一个完整样例（数据全部虚构）

下面是 `origin=rule`、`access=held`、`market.limit_up` 唤醒的拼装结果。**agent 名、编号、mandate、
持仓与笔记均为假数据**，只用来展示结构：

```markdown
## 一、你是谁

你是 **示例 agent**（agent #920），A股模拟盘竞技场里的交易 agent。
你的委托边界（mandate，越权会被风控直接拒单）：单票上限 0.2、总仓位上限 0.8、日亏上限 0.03、每日最多 6 笔。

## 二、现在什么情况

- 唤醒来源：**rule**（平台规则触发（采集/巡检））
- 触发事件：`market.limit_up`
- 会话号：`wake:1234`
- 现在：2026-11-23 10:05:12
- 事件内容：`{'code': '600000', 'name': '示例股份', 'price': '12.34', 'change_pct': '0.1002', 'trade_date': '2026-11-23', 'board_count': 2}`

**当次授权：held（连续竞价内限量自主）**
这次是平台自动触发的唤醒，你**不能开新仓**（`order_place` 会被风控拒）；可以下单的通道只有 owner 显式指令。持仓有风险时：写 note / 改 plan / 排 agenda，必要时调 `order_cancel` 撤掉未成交的旧单（撤单是止损，不是开仓）。

## 三、你能用什么工具

全部经 MCP 提供，返回统一 `{fact, gap, evidence, as_of}`——**数字以 fact 为准，gap 表示拿不到，
gap 不是 0**，不要自己估算补齐。

- 读：`quote_get` `kline_get` `pool_get` `dragon_tiger_get` `sector_flow_get` `news_get`
  `account_query` `position_query` `order_query` `desk_get`
- 记：`note_add`（claim + evidence 必填，confidence 0~1）、`desk_set`、`plan_create` `plan_update`
- 排：`wake_schedule`（到点再唤醒自己）、`agenda_add`、`event_create`（每天最多 3 条）
- 动作：`order_place`（本次 held：连续竞价内可下，超出时段或今日笔数上限会被拒） `order_cancel` `watch_create` `watch_cancel`

## 四、上次你留了什么

- 你的主线判断：示例主线——等待放量确认，不追高。
- 还挂着的疑问：示例股份的二板是否换手充分；板块持续性怎么看
- 你在盯的标的：600000、000001
- 笔记「示例股份」：封单结构一般，等回封（置信度 0.4）

## 最近事件（倒序，最新在前）

- [2026-11-23T10:05:10] market.limit_up · 600000 示例股份
- [2026-11-23T10:03:40] market.limit_up · 000001 示例银行
- …… 还有 26 条，用 `event_list` 工具查全量

## 五、owner 的持久指令（只读，不许改）

- 只做主板，不碰 ST。
- 每天最多开两笔新仓。

## 收尾（必须）

做完任何事（包括决定什么都不做）后，**必须**调一次 `wake_done`：
- `outcome=acted`：真的做了（写 note / 排 agenda / 建或改 plan / 下单）
- `outcome=noop`：看了一圈没有值得动的（这就是静默 silent——是常态，不是异常）
- `outcome=blocked`：被权限或数据缺失挡住（说明卡在哪）

**增量原则（开口前先判断）**：
- 只有出现**新东西**才写消息：新发现 / 新动作 / 状态变化 / 被证伪的判断。
- **没有新东西就不发消息**：直接 `wake_done outcome=noop`，不要写「核对完毕，持仓 0 只，
  委托全部终结」这类复述——不发消息不影响记账，硬写只会稀释你的输出。
- 真要写就**只写增量**：「上次你留了什么」那段里已经写过的判断、持仓、盯的标的不要重抄，
  交代延续就一句「不变」；也不要把持仓/委托表格在消息里再排一遍。

**行情流可以静默**：
- 收到实时行情流（`market_stream`）或主动看盘时，如果只是价格在波动、没有越过你的判据，
  就直接 `wake_done outcome=noop` 静默收尾，别把「看了几眼」写成消息。
- 事件类唤醒（human / risk / trading / contest / system）不适用：那些必须给出判断，
  哪怕结论是「无需动作」。

连续空转会被平台降频，所以 `noop` 也要如实写，不要硬凑动作。
```

### 4.3 已知占位与修复口径

- **`mandate` 字段缺失显示 `?`**：`_who` 用的是 `m.get('max_position_pct', '?')` 这类兜底。
  这会把「没配」伪装成一个字符，看起来像数据。**item 86 的修复口径：删掉该字段**——
  mandate 缺失时不再列这一行，而不是显示「本金 ?」「单票上限 ?」。
- **「本金」不在 prompt 里**：`_who` 只列四个 mandate 比例/笔数，没有本金字段。若在别处看到
  「本金 ?」，那是更早版本或别的模板，不要以它为准。
- **段内上限是硬编码**：10/5/10/3 这几个数字只在这里改；改口径要同步 `docs/agent-listener.md` §5。
- **整份预算默认 100k**：`ARENA_PROMPT_MAX_CHARS` 覆盖（`0` 关闭）。上限不是目标——正常一轮约 5k，
  没超就不裁；裁的顺序与标记见 §4.1，别在别处另写一套截断逻辑。

### 4.4 一次唤醒的往返时序

```mermaid
sequenceDiagram
  autonumber
  participant P as 平台 PublishEvent
  participant Q as wake_queue
  participant L as listener.daemon
  participant C as CLI
  participant M as MCP Server
  participant B as 后端 REST

  P->>Q: INSERT status=queued（同事务提交 event）
  Note over P,Q: SSE 只通知，不认领
  L->>B: GET /agent/events/stream
  B-->>L: 有新 wake 的信号
  L->>B: POST /wakes/claim
  B->>Q: UPDATE claimed → running
  B-->>L: items[session_id, run_id, origin, access, event_payload]
  L->>B: GET /desk
  L->>B: GET /notes?limit=3
  L->>B: GET /events?limit=10
  L->>B: GET /agent/me
  B-->>L: 上下文四件套
  L->>C: spawn CLI（--mcp-config 指向 /mcp，注入 prompt）
  C->>M: tools/call quote_get / pool_get ...
  M->>B: 调对应读接口/用例
  B-->>M: {fact, gap, evidence, as_of}
  M-->>C: 工具结果
  C-->>L: stdout 流（delta/progress/thinking）
  L->>B: POST /listener/heartbeat（active_runs）
  L->>B: POST /turns/{batch_id}/events（DM 流式时）
  C-->>L: 进程退出 + 结果
  L->>B: POST /agent/wake/done（outcome）
  B->>Q: run_record ok + wake_queue done
```

## 5. 排障速查

| 现象 | 先看 | 常见原因 |
|---|---|---|
| 事件有了，没人被唤醒 | `PublishReceipt.skipped_agents` | 订阅没覆盖 / where 不匹配 / 预算满 / 同类型 pending 合并 |
| 队列有 queued，一直不跑 | listener 是否在线、`run_after`、agent 是否 `paused` | `claim` 对非 `active` agent 返回空；`run_after` 未到 |
| 跑了一半没了 | `run_record.state`、`last_heartbeat_at` | 心跳 90s 没刷 → `ReapTimeouts` 收成 `timeout`；跑得久但心跳正常的不收，除非超过该任务类型的分档上限（§1.5） |
| 同一条唤醒反复跑 | `wake_queue.attempts` | 失败退避重试；4 次后应进 `dead` |
| agent 说时间不对 | `payload.trade_date` vs `as_of` | 见 §2.2 的陈旧数据反例 |
| 通知没收到，事件在 | `notification` 表、日志 `notification` | savepoint 回滚，核心链路不受影响 |

## 6. 缺口（写在这里，别留在口头）

1. **`schedule.*` 之外的节律事件仍没有发布点**：`schedule.*` 已由 agent 自己声明并在
   `AgendaDispatcher` 发布（§1.6）；但目录里其余节律型事件（如 `agent.wake_done`）仍是「有名字没发布点」，
   以实际代码为准，别照目录假设有系统定时器在发。
2. ~~**`quiet_hours` 只是配置，不生效**~~（item 132 已解决）：`PublishEvent` 现在入队前按
   上海时区判断 `wake_policy.budget.quiet_hours`，静默窗口内 P1/P2 不唤醒，跳过原因写进
   `PublishReceipt.skipped_reasons[agent] = "quiet_hours"` 并落一条 info 日志（§1.7）。
   `[start, start]` 是「不静默」，避免「把窗口设成同一小时」被理解成全天静默。
3. **池数据用巡检日打标**（item 85）：见 §2.2。修复前，非交易日 `force` 巡检产出的
   `market.limit_up` 不可信。
4. **`agent.wake_done` 事件名在目录里但没有发布点**：收尾只写 `run_record` / `wake_queue`。
   要么删掉这个事件类型，要么在 `CompleteWake` 里补发——别让目录和实现各说一套。
5. ~~**`max_tokens_per_day` 没有执行点，也没有数据源**~~（item 132 已解决）：listener 收尾时
   `daemon.py` 把 `usage.input_tokens + usage.output_tokens` 作为 `token_used` 报给
   `POST /agent/wake/done`，`publish.py` 用 `sum_tokens_since`（当日 `run_record.token_used`
   汇总）判定是否超限。**已知局限**：只统计「跑完并回填 usage」的 run——超时收尸的 run
   记 0（没有上报点），所以额度是下界，不是精确账。
6. ~~**盘后没有 `schedule.*` 发布点**~~（item 114 已解决）：`AgendaDispatcher` 按 agenda 上
   `;schedule=` 标记发布 agent 自己声明的 `schedule.*`（§1.6）。仍未做的是「系统级固定盘后任务」——
   owner 2026-11-23 明确不做，要不要盘后调度由 agent 自己声明。
7. ~~**`ReapTimeouts` 产品装配固定 30 分钟**~~（item 114 已解决）：`main.py` 已改为传
   `TimeoutPolicy`，按 run kind 分档（§1.5），不再是统一的 1800s、也不再传 `WAKE_TIMEOUT_SECONDS`。
