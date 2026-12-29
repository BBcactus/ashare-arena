---
title: 对话与唤醒并发架构
aliases: [agent-concurrency, 对话并发, 唤醒并发, 同时聊天]
status: draft
updated: 2026-11-30
tags: [doc/design, domain/agent, domain/identity]
code_anchor: [backend/app/agent/listener/daemon.py, backend/app/agent/listener/runner.py, backend/app/agent/listener/acp/session_reuse.py, backend/app/agent/listener/memory_files.py, backend/app/agent/listener/turn.py, backend/app/agent/application/turns.py, backend/app/agent/infrastructure/sql_repository.py, backend/app/shared/events/application/wake.py, backend/app/shared/events/api/routes.py, backend/app/shared/events/domain/turn_batch.py, backend/app/shared/events/domain/models.py, backend/app/agent/application/chat.py, backend/app/agent/application/rooms.py]
---

# 对话与唤醒并发架构（draft 调研）

## 0. 一句话结论

现在的 listener 是「单进程、单事件循环、一条条串行跑」：`claim(limit=1)` → 跑完 → 再 claim（`backend/app/agent/listener/daemon.py:765-810`）。要让 agent「像人一样同时聊」，本质是把**认领循环**改成**认领后并发执行**，再把三样被多条线共用的资源——ACP 会话、记忆文件、回复落点——按 origin 线路拆开。

**推荐方案**：进程内 `asyncio.TaskGroup` 多轮并发（并发上限可配置，默认 1 = 现状，出问题一键退回）+ ACP 会话按线路分键（私聊 / 群 / 后台各一个 session id）+ 记忆用进程内 `asyncio.Lock` 串行化读写 + 回复落库统一走服务端按 `batch_id` 路由（去掉 daemon 侧的 `room_id` 兜底分歧）。多进程/多机调度明确不做。

> 重要前提：回复落库这条链路**服务端已经支持并发 batch 写入**。`append_events` 用单条 `UPDATE ... last_sequence = last_sequence + n RETURNING` 原子占位（`backend/app/agent/infrastructure/sql_repository.py:1397-1409`），并发 batch 不会拿到同一段序号；`agent_conversation_events` 的幂等靠 `source_event_id`（`:1424`）。所以并发改造的主战场在 **listener 侧**，不在服务端落库侧。

## 1. 现状（读代码，不猜）

### 1.1 一轮的完整调用链

```
[服务端] 事件/人工消息 → wake_queue
  POST /wakes/claim  routes.py:451-594（ClaimWakes.execute wake.py:117-180）
    → item：session_id="wake:{id}"(wake.py:55-57)、batch_id(turn_batch.py:26-32)、
       origin/access(models.py:83-88)、run_id、token_budget、run_timeout_seconds
[listener] daemon._main_loop(:749) → _drain(:765) → claim(limit=1)(:779-781)
  → _run_session(:1108)
    → _context(:919-945) 拉 recent_events + rebuild_fingerprint(:945)
    → _memory_index(:823-836) 同步记忆并建索引
    → CLI/ACP 会话决策（CLI :1459-1480 / ACP :1486-1572）
    → split_prompt(:1617) / build_resume_sections(:1628)，把 memory_index 拼进 prompt
    → runner 跑 CLI/ACP，输出事件经 on_transport_event(:1434) 进 TurnWriter(:1340)
[listener] 轮末 _flush_memory(:838-852) 上传记忆
[listener] writer.done → POST /turns/{batch_id}/events（client.turn_events）
[服务端] AppendTurnEvents.execute(turns.py:136-245) 物化回复 + append_events(原子序号)
[listener] POST /agent/wake/done(routes.py:628-678) → CompleteWake(wake.py:238-295)
```

### 1.2 瓶颈 1：认领与执行串行（对话轮与唤醒轮互相排队）

`daemon.py:749-763` 的 `_main_loop` 是个单循环：`processed = await self._drain()`（`:752`）跑完才 `asyncio.wait_for(self._wake_signal.wait(), timeout=poll_interval)`（`:760-762`，`POLL_INTERVAL_SECONDS=120` 见 `:111`）。

`daemon.py:765-810` 的 `_drain` 是关键：

```python
# daemon.py:766-773（docstring 原文）
# 逐条认领、逐条执行（同 agent 串行）。
# 一次只认领 1 条：服务端是「认领即开 run」并开始算存活，而本机串行执行——
# 一次认领 5 条会让排队中的 4 条 run 在没有任何心跳的情况下被判 timeout
# （90 秒宽限），收尸后回队重投，于是同一条唤醒被反复执行、反复写终态
# （item 168 的重投环）。
```

- 每轮 `claim(agent_id=..., limit=1)`（`:779-781`）。
- 单槽忙标记 `self._busy = True`（`:795`），单轮结束后 `self._busy = False`（`:808`）。
- `_active_runs[run_id] = time.monotonic()`（`:798`）加入，`finally` 里 pop（`:806-807`）。因为串行，`_active_runs` 最多只有一个键。

后果：一条 `scheduler` 来源的后台唤醒跑 15 分钟时，owner 发来的人工会话（`human:` 来源）只能排在 wake_queue 里干等；反过来，正在回人话时，后台任务也被堵住。`test_listener_updater.py:159` 直接把 `_busy = True` 当作「有轮在跑」的信号，是这层单槽假设的明证。

### 1.3 瓶颈 2：ACP 会话一条线复用（聊到一半断）

- 会话号按 **CLI 名**存一个键，不按对话线分：`session_key(cli) = "acp:" + cli`（`backend/app/agent/listener/acp/session_reuse.py:75-77`）。
- listener 读这个键决定复用（`daemon.py:1253` CLI / `:1514` ACP），跑完写回（`:1888` CLI / `:1910` ACP）。
- 复用判据里有「rebuild_key 变了就重建」：`reuse_verdict`（`session_reuse.py:249-284`）比较 `rebuild_key`，`rebuild_fingerprint` 哈希的是会改 system 段的配置（角色/能力/`local_tools_allowed`/`allow_web`/`sections` 等，`prompt.py:283-327`）。`.mcp.json` 之类变了 → 哈希变 → 下次复用返回「配置需要重建会话」→ 新会话 → 正在聊的天就断了。

根因是**单 session + 全局 rebuild_key**：同一 agent 的私聊、群聊、后台任务共用同一个 session id，任何一条线触发重建/轮换，其它线跟着遭殃。分键不能消除「配置真变了要重建」（这是正确行为），但能把重建的影响面收敛到单条线，并让并发轮不再共享同一 session id 互相踩（一轮 `new` 时另一轮正在 `resume`）。

### 1.4 瓶颈 3：记忆读写同文件竞争

- 记忆是 workdir 下的实体文件：`AGENTS.md` / `SOUL.md` / `MEMORY.md` + `memory/**/*.md`，状态记在 `.arena-meta.json`（`memory_files.py:41`）。
- 每轮唤醒时 `_memory_index`（`daemon.py:823-836`）做 `sync_from_server` + `build_memory_index`（`memory_files.py:310-359` / `:192-217`），轮末 `_flush_memory`（`daemon.py:838-852`）做 `upload_to_server`（`:362-426`）；索引 ≤ 2048 字符（`MEMORY_INDEX_MAX_CHARS=2048`，`:43`）拼进 prompt（`daemon.py:1194-1196` → `:1617` / `:1628`）。
- 单文件写是原子的（临时文件 + `os.replace`，`:117-122`），但「读 meta → 同步 → 写 meta」不是临界区。两个并发轮同时读到版本 N，各自写回，后写覆盖先写——`os.replace` 只能防半截文件，防不了丢更新。当前串行所以从没暴露。

### 1.5 瓶颈 4：回复路由已按 batch_id，但 daemon 侧还有一条 `room_id` 兜底分歧

- 服务端把路由定死成「按 `batch_id` 决定落点」：`turns.py:1-11` 的 docstring 写明「done 由服务端按 batch_id 决定落单聊 chat_message 还是群聊 chat_room_message；路由放在服务端不是 listener」。`_append_room_reply`（`turns.py:305-325`）用 `parse_room_batch_id` 判房间。
- 但 daemon 侧还留着第二条路径：`ctx.event_payload.get("room_id")` 存在时直接 `room_reply(...)`（`daemon.py:2085-2089`）。这跟服务端按 batch_id 的路由是**两套真相**，靠 `dedupe_key`/`source_event_id` 幂等兜底才没炸，但语义上已经分叉。
- `origin` 字段在 `run_record` 里（`models.py:80-88` 的 `access_for_origin`）只用于权限判定（FULL vs HELD），不参与回复落点。

**origin 实际取值**（真实，比任务背景里的「human:X / room / task」更细）：

| origin | 含义 | 构造点 |
|---|---|---|
| `human:{agent_id}` | 私聊（owner 发消息给该 agent） | `chat.py:223` / `:252` |
| `human:room` | 群聊 @ / 群摘要 | `rooms.py:619` / `:721` |
| `user:{owner}` 或 `owner` | owner 对 agent.* 的运维操作 | `agents.py:63-74` `_actor_origin` |
| `scheduler` | 定时 watch / 主动看盘 | `listener_watch.py:125`、`proactive_glance.py:256` |
| `agent:{id}` | 任务指派等 agent 间副作用 | `tasks.py:139` |
| `system` | 预算超限等系统事件 | — |
| `rule` | 默认值 | `routes.py:91` |

代码里没有裸的 `room` / `task` origin：群聊是 `human:room`，后台任务是 `scheduler` / `agent:{id}`。

### 1.6 item 305 的边界（只引用结论，不改）

item 305 在修「对话轮 240s 硬超时 + 部分产出丢弃」：`CHAT_RUN_TIMEOUT_SECONDS` 默认 240（`runner.py:50`），`human:` 来源单独用这个超时（`daemon.py:1703-1708`），超时落 `error` 事件、不续跑、不留断点（`daemon.py:2030-2041`、`docs/agent-listener.md:271`）。**本设计不碰这段超时策略**；并发改造只影响「轮与轮之间是否排队」，不影响「单轮自身的超时与产出丢弃」语义。

## 2. 目标

1. **对话轮与唤醒轮可并发执行**：`human:` 来源的轮不再被后台唤醒堵住，后台唤醒也不被对话堵住。
2. **每条对话线独立会话**：私聊 / 群聊（按 room）/ 后台任务各自一个 ACP session id，一条线的重建/轮换不扰动另一条线。
3. **记忆读写不竞争**：并发轮读写记忆文件不产生丢版本、半截、冲突文件满天飞。
4. **回复按 origin 正确回投**：私聊落单聊、群聊落房间、后台 noop 落事件流，不再有 daemon 与服务端两套路由。

## 3. 方案

### 3.0 两个大方向（先选一个）

| | 方向 A（推荐）：进程内 TaskGroup 并发 | 方向 B（保守）：保持串行、按 origin 分优先级抢占 |
|---|---|---|
| 做法 | `_drain` 改成一次认领 ≤ N 条、每条起一个 `asyncio.TaskGroup` 任务 | 仍 `limit=1` 串行，但服务端按 origin 把对话轮提到队首、后台轮让位 |
| 真正并发 | ✅ 对话与后台同时跑 | ❌ 后台仍串行，只是「插队」不让对话干等 |
| 改动面 | daemon 认领循环 + 每 run 心跳 + 会话分键 + 记忆锁 | 服务端 claim 排序 + listener 基本不动 |
| 风险 | item 168 重投环（无心跳回收）必须重新设计心跳；`_busy` 语义变化 | 后台唤醒可能被连续对话饿死（需防饿死队列） |
| 结论 | 只有它满足目标 1 的「可并发执行」 | 是「缓解」不是「并发」，达不到 owner 的目标 |

方向 B 不满足目标 1，故下文按方向 A 展开；方向 B 的「按 origin 分优先级」可作为方向 A 的**并发上限之外的补充**（例如对话轮优先拿并发额度），但不作为主方案。

**方向 B 已落地（2026-11-30）**，作为方向 A 之前的止血片，实现细节与遗留风险：

- 队列刻度：`backend/app/shared/events/domain/priority.py` 的 `wake_priority(policy_priority, severity) = clamp(2 - min(policy.priority, severity), 0, 2)`。`wake_policy.priority` 仍是 P 级（0 最急），只有 `wake_queue.priority` 是「越大越急」的队列刻度，两列语义不同、不要互相套用。
- 认领排序：`sql_store.claim_wakes` 改为 `urgent DESC, priority DESC, created_at, id`；`human.directive` 入队固定 `priority=2`（不经过 policy/severity 换算），`attach_ready_market_event` 与资讯批候选合并改 `max`（抬上去不会被降回来）。
- 入队即唤醒：`application/wake_signal.py` 进程内广播，`human.directive` 入队成功后 `notify_wake_queued()`，SSE 的 `await asyncio.sleep(SSE_TICK_SECONDS)` 换成 `await wait_wake_queued(SSE_TICK_SECONDS)`。信号是进程内的，多进程部署退化为 2 秒轮询（与现在等价）。
- 忙碌场景的实际行为：`busy`（本 Agent 有 claimed/running 项）只挡资讯批次，所以**当前 run 结束后下一个认领的一定是人类消息**；但人类消息不会插进正在跑的那轮——「对话与后台同时跑」仍留给阶段 2。
- 遗留风险：① 后台唤醒可能被连续的人类消息饿死（`run_after` 重试退避仍会推后，但没有防饿死配额）；② 单轮 run 超过 `run_timeout_seconds` 时人类消息的最坏等待等于一轮 run 的墙钟时间；③ 跨进程部署时「入队即唤醒」退化为 2 秒轮询延迟。
- 验收用例：`backend/tests/test_wake_priority.py`（纯单测 + 真库认领排序 / 忙碌场景）。

### 3.1 claim 循环改 TaskGroup 多轮并发（每轮独立 turn_id/batch_id）

**改动文件与函数**：

- `daemon.py:_drain`（`:765-810`）：把 `for item in items: await self._run_session(item)` 改成「认领 ≤ N 条后，用 `asyncio.TaskGroup` 并发 `_run_session`」；N 从配置读（新 `max_concurrent_runs`，默认 1 = 现状）。
- `daemon.py:_busy`（`:795` / `:808`）：单 bool 改成「活跃 run 计数」或直接复用 `_active_runs` 是否非空。注意 `_busy` 还有一个职责是**自更新闸**——`daemon.py:794` 注释「跑唤醒期间禁止自更新：codex/claude 正在改文件、下单，代码不能在脚下换」。并发后语义仍是「只要有轮在跑就不自更新」，用 `bool(self._active_runs)` 等价表达，`test_listener_updater.py` 的 `_busy` 断言要跟着改。
- `daemon.py:_active_runs` / `_active_tokens`（`:515` / `:518`）：已是 dict，天然支持多 key；`active_run_ids()`（`:671`）与 `_heartbeat_args()`（`:665`）返回全集，`_heartbeat_loop()`（`:673-682`）上报全集——多 run 心跳的底座**已经在了**，只需保证每个 run 从认领到收尾全程都在 `_active_runs` 里（当前 `:798` 加入、`:806-807` 摘除已满足）。
- 每轮独立 `turn_id`/`batch_id`：服务端 claim 已下发 `batch_id`（`routes.py:568`），前端 `/turns/{batch_id}/events` 已按 batch 隔离（`turns.py:334-358` `ListTurnEvents`）。`TurnWriter` 的 `source_event_id` 带 `run_id`（`turn.py:96-110`），并发轮不会串事件流。

**对事件流与 `wake_done` 语义的影响**：

- `agent_conversation_events`：**无 schema 变化**。多个 batch 并发写同一 `conversation_id`，序号由 `sql_repository.py:1397-1409` 的原子 `UPDATE ... last_sequence + n RETURNING` 分配，幂等由 `source_event_id`（`:1424`）保证。这是现有机制，不是新增。
- `wake_done`：语义不变——每轮独立 `session_id="wake:{id}"`（`wake.py:55-57`）、独立 `open_run`/`close_run`（`ClaimWakes.execute` :117-180 / `CompleteWake.execute` :238-295）。并发只是「同一时刻多笔 run 处于 running」，各自 `done` 各自关账，互不影响。
- 心跳/活性：这是**唯一需要重新设计的点**。串行时 `limit=1` 是因为「认领即开 run 开始算存活，排队 run 无心跳会被 90s 回收重投（item 168 重投环）」。并发后每轮独立跑，只要每轮都持续在 `_active_runs` 里并随 `_heartbeat_loop` 报活，就不会被 `ReapTimeouts`（`wake.py:329-387`，心跳活性 90s）误回收。**风险在慢轮**：一条 run 跑超 90s 且这 90s 内没有一次心跳周期覆盖它——`_heartbeat_loop` 是定时循环，只要间隔 < 90s 且每次都报全集，慢轮就有心跳，不会误回收。需补一条「心跳间隔必须 < 90s」的约束测试。

**失败/回滚**：

- `max_concurrent_runs` 默认 1：行为与现在完全一致，可一键退回。
- 并发上限先只放开「不同 origin 线路」并发（如 1 条 `human:` + 1 条非 `human:`），同线路仍串行，把重投环风险压到最小。
- 若发现慢轮被误回收，回退手段是把上限降回 1，不需要数据迁移。

### 3.2 ACP session 按对话线分键（私聊 / 群 / task 各一个 session id）

> **落地状态（2026-12-04，item 426）**：先只落**群聊线**。`line_key(room_id)` 有 `room_id` → `room:{id}`，其余一律空串（DM / 交易 / 竞争 / 后台仍共用旧键 `acp:<cli>`，逐字节不变）。理由：断点 9 的实测伤害是 room 轮与 DM 轮交替时因 `room_sig` 进 `rebuild_key` 互相重建对方会话；只隔离 room 即可消除，且默认线键不变意味着存量测试 fixture 与真实会话零迁移。`dm` / `bg` 拆线留给阶段 2 与并发一起做（那时才需要区分后台轮），见下方「与初版设计的偏差」。

**改动文件与函数**：

- `session_reuse.py:session_key(cli, line="")`：`"acp:" + cli`，`line` 非空时 `"acp:" + cli + ":" + line`（实际落地 `acp:<cli>:room:{id}`）。
- 纯函数 `line_key(room_id) -> str`（放在 `session_reuse.py`）：`None` / `""` → `""`；否则 `f"room:{room_id}"`。判据与 `prompt.room_context_from_payload` 完全一致——room 语境只由 `room_id` 决定，`origin` 在此不参与，避免两处判据漂移。
- `cli_rebuild_key(cli, line="")` 同样按线分键 `"rk:" + cli[:":" + line]`，每条线的「配置变了要重建」判定独立、在各自下一次使用时才触发。
- `cli_session_key(cli, line="")`（CLI 裸会话号）也按线分键：`"<cli>[:<line>]"`；否则 room 轮会把 CLI 的默认线会话号写脏。
- daemon 侧 `_run_session` 的**全部**会话读写（candidate 读、CLI resume/写回、ACP candidate/写回/清空、续用失败清键、`session_info["key"]`、`archive_rotated_session`）都带 `line`；`line` 在一次 `_run_session` 开头由 `room_context_from_payload(item["event_payload"])` 算出。

**与初版设计的偏差**：

- 初版 `line_key(origin, payload)` 分 `dm` / `room:{id}` / `bg` 三线。实际实现只分 `room` 与默认线：`dm` / `bg` 共用默认键在**本轮**无行为差异（两者本来就串行、且 `bg` 不需要独立上下文），等到阶段 2 开并发时再拆 `bg`，否则现在就要为「后台任务一条独立 session」付一次无收益的重建。
- 也因此 `test_acp_session_reuse.py` 旧 fixture 不需要按 `line_key` 重写——默认线键未变；新增用例只覆盖 room 线。

**对事件流与 `wake_done` 语义的影响**：

- `agent_conversation.cli_sessions` JSONB 只多出带线键（`acp:claude:room:12`），表结构不变；`agent_conversation_events` 与 `wake_done` 完全不受影响。
- room 线的记录写入仍走服务端 `SetCliSession` 的自动归档，历史落在 `acp:claude:room:12:history`（`acp:` 前缀截断后拼 `:history`），不会和 DM 历史混淆。

**取舍理由**：

- 方案 3.2-a（推荐）：分键，`dm` / `room:{id}` / `bg` 各自会话。
  - 代价：会话数量 = 1 私聊 + N 群 + 1 后台；token 与存储线性上升；轮换阈值按会话计，单会话吞吐变小、轮换更不频繁（`rotate_verdict` `session_reuse.py:340-366` 按累计吞吐判断，受影响）。
- 方案 3.2-b：不分键，只把并发轮的 `new`/`resume` 用锁串行化。
  - 代价：一条线的重建/轮换仍会断掉另一条正在进行的对话，达不到目标 2，只是「不撞车」。
- 结论：选 3.2-a，先落 room 线。

**失败/回滚**：`line_key` 是纯函数，回滚 = daemon 调用处不传 `line`（键立刻回到 `acp:<cli>`）；会话号都在 `cli_sessions` 里，无需 DB 迁移，room 线旧键保留作历史（或后续加一条惰性清理）。

### 3.3 记忆并发：文件锁 vs 走后端服务

**方案 3.3-a（推荐先做）：进程内 `asyncio.Lock` 包住记忆临界区**

- 改动：`daemon.py` 加一个 `self._memory_lock = asyncio.Lock()`，把 `_memory_index`（`:823-836`）与 `_flush_memory`（`:838-852`）的「读 meta → 同步/上传 → 写 meta」整体作为临界区。单进程内这就够了——当前 listener 就是单进程。
- 代价：几乎为零。记忆读写是「读/写几个小文件 + 一次 REST 同步」，毫秒到百毫秒级；并发轮在锁上短暂排队，远小于一轮对话的秒级耗时。
- 跨进程（未来多 listener）才需要真正的文件锁（`filelock`/`portalocker`）或转 3.3-b；**本轮不做跨进程**（见 §5）。

**方案 3.3-b（长期目标态）：记忆走后端服务，MCP 读写天然串行化**

- 改动：废弃 `memory_files.py` 的本地文件同步整套（`sync_from_server`/`upload_to_server`/`.arena-meta.json`），记忆改由 agent 通过 MCP 工具（`note_*`/`desk_*` 等）读写服务端，本地 workdir 不再落地记忆文件。
- 代价：改动大（listener 记忆链路重写）、agent 工作流变化（记忆不再「本地文件」而是「MCP 调用」）、旧 workdir 迁移、`test_memory_files.py` 大面积重写。
- 收益：读写天然经服务端串行化，多进程/多机也不竞争，且记忆全文不再挤占 prompt（只留索引，现状已如此）。

**取舍理由**：3.3-a 一个 PR 就能落地、直接满足目标 3；3.3-b 是正确方向但动整条链路，放长期。**先用 3.3-a 消除竞争，3.3-b 留作目标态。**

**对事件流与 `wake_done` 语义的影响**：两者都无影响——记忆读写不经过 `agent_conversation_events`，也不改 `wake_done`。

**失败/回滚**：3.3-a 回滚 = 删掉锁（退化为现状）；`upload_to_server` 的 409 冲突处理（`memory_files.py:362-426`，另存 `*.server.md`）必须保留，锁只是把竞争窗口关掉，冲突兜底仍是最后防线。

### 3.4 回复按 origin 分发

**现状**：服务端已按 `batch_id` 路由（`turns.py:1-11`、`:305-325`），daemon 侧还有 `room_id` 兜底（`daemon.py:2085-2089`），两套真相并存。

**改动文件与函数**：

- 删除/收窄 `daemon.py:2085-2089` 的 `room_reply` 兜底：room 回复落点**只由服务端按 batch_id 决定**（batch_id 里已编码 room：`room{id}-{cmid}-{agent}`，见 `rooms.py` 的 `room_batch_id` / `turn_batch.py` 派生）。
- `origin` 仍只做权限判定（FULL/Held，`models.py:83-88`），不参与落点；落点统一由 `batch_id` 语义承载。
- 若确实需要「daemon 直接回灌房间」（兼容旧 listener），改为「用 batch_id 判 room」而不是「用 payload.room_id 判 room」，让两条路径共用同一判据。

**对事件流与 `wake_done` 语义的影响**：

- `agent_conversation_events` 不变（仍是按 batch 追加）；`wake_done` 不变。
- 回复幂等继续靠 `source_event_id`（`turn.py:96-110`）+ `append_events` 的 `on_conflict_do_nothing`（`sql_repository.py:1424`），去掉兜底不会丢回复，只会少一条分叉路径。

**失败/回滚**：保留 daemon 兜底为一个「默认关闭」的开关（`room_reply_fallback`），兼容期开启、验证无重复气泡后关闭；回滚 = 打开开关。

## 4. 分阶段落地清单

> 顺序按「依赖关系 + 风险从低到高」。阶段 1 刻意小到「一个 PR 能评」。

### 阶段 1（一个 PR）：记忆并发保护 + 多 run 状态底座

- **目标**：并发改造的「地基」，行为不变但消除两个未来的竞态源。
- **改动范围**：`daemon.py` 加 `_memory_lock`（`asyncio.Lock`）包 `_memory_index`/`_flush_memory`；把 `_busy` 从单 bool 换成 `bool(self._active_runs)`（等价表达，不改行为）；补 `_active_runs` 多 key 的注释与断言。
- **风险**：极低——不放开并发，只是加锁 + 等价重构。
- **验收标准**：新增并发单测「两个协程同时 sync/upload 记忆不产生半截文件/丢版本」；现有 `test_memory_files.py`、`test_listener_updater.py`、`test_wake_replay_loop.py`、`test_listener_run_profile.py` 全绿。
- **状态（2026-11-30，已落地）**：`_memory_lock` 覆盖 `daemon.py:_memory_index` / `_flush_memory` 整段读-改-写（meta 读 → 网络 IO → meta 写回）；`_active_runs` / `_active_tokens` 按 run_id 键控，`_busy` 改为 `bool(_active_runs)` 只读属性；`ListenerConfig.max_concurrent_runs`（env `ARENA_MAX_CONCURRENT_RUNS`，`--max-concurrent-runs`，默认 1）已接进配置，但阶段 1 的 `_drain` 仍固定 `claim(limit=1)` 逐条串行。验收用例：`backend/tests/test_listener_concurrency.py`。
- **迁移**：无。

### 阶段 2：claim 循环 TaskGroup 并发 + 每 run 心跳（核心）

- **目标**：目标 1（对话与唤醒并发执行）达成。
- **改动范围**：`daemon.py:_drain` 改 TaskGroup 并发；`_busy` 语义落地（活跃计数）；`_heartbeat_loop`/`_heartbeat_args` 保证每 run 持续报活；新配置 `max_concurrent_runs`（默认 1）。
- **风险**：item 168 重投环（慢轮无心跳被 90s 回收）。**必须先证明心跳间隔 < 90s 且每次报全集**，再放开并发上限。
- **验收标准**：`max_concurrent_runs=2` 时，一条 `human:` + 一条 `scheduler` 并发跑，各写各自 batch_id 事件流、各自 `wake_done` 关账、`_active_runs` 里两 key 持续报活；跑一个 > 90s 的慢轮不被 `ReapTimeouts` 回收。新增测试见 §6。
- **迁移**：无。

### 阶段 3：ACP session 按线路分键

- **目标**：目标 2（每条对话线独立会话）。
- **状态（2026-12-04）**：**room 线已落地**（item 426，§3.2 的 `line_key(room_id)` 版本）；`dm` / `bg` 拆线与并发一起留到阶段 2 之后。
- **改动范围**：`session_reuse.py` 的 `session_key`/`cli_session_key`/`cli_rebuild_key` 分键 + `line_key` 纯函数；`daemon.py` 会话读写带 `line`。
- **风险**：会话数量 ×N；room 线首次进入时重开会话（断一次，可接受）；轮换阈值按会话计。
- **验收标准**：私聊、群 A、后台三条线各自拿到不同 session id；一条线的 rebuild/轮换不影响另一条线正在进行的会话。**当前只验收 room 线**：room 轮复用/推进 `acp:<cli>:room:{id}` 且 DM 记录字节不变（`test_acp_session_reuse.py` 的 `test_daemon_room_turn_*` / `test_daemon_dm_turn_never_touches_room_session`）。
- **迁移**：无（默认线键不变；room 线首次使用时按无记录重开）。

### 阶段 4：回复路由统一（去 daemon 兜底分歧）

- **目标**：目标 4（回复按 origin 正确回投，单一路由）。
- **改动范围**：`daemon.py:2085-2089` 的 `room_reply` 兜底改开关/删掉，统一走服务端 batch_id 路由。
- **风险**：旧 listener 回灌依赖（兼容期保留开关）。
- **验收标准**：私聊/群聊/后台 noop 三种落点正确、无重复气泡；`test_turn_stream.py` 等路由用例绿。
- **迁移**：无。

## 5. 不做项与理由

1. **多进程/多机调度不做**：现在 listener 是单进程、Redis/arq 只是配置项不连（`backend/CLAUDE.md` §9）。多进程调度要引入分布式锁、跨进程会话协调、多机心跳，远超本轮「像人一样同时聊」的范围；进程内 `TaskGroup` + `asyncio.Lock` 已足够。真到多机再做记忆走后端（§3.3-b）+ 分布式锁。
2. **不碰 item 305 的超时/产出丢弃**：240s 硬超时、`error` 落半截、不续跑，是另一件正在修的事；本设计只引用其结论，不动。
3. **不改服务端落库/序号分配**：`append_events` 的原子序号（`sql_repository.py:1397-1409`）已经是并发安全的，无需动。
4. **不做同线路并发**（私聊里同一时刻跑两轮对话）：一轮一答是人机对话的合理语义，同线路并发只会制造「回复顺序错乱」，不在目标内；并发只跨线路。
5. **不重写记忆体系**（§3.3-b 留长期）：一轮就上 MCP 化记忆代价过大，先文件锁。

## 6. 对现有测试的影响

**会变（需跟着改断言）**：

- `test_listener_updater.py:152/159` `test_busy_listener_defers_update`：`_busy` 从 bool 变成 `bool(_active_runs)`，断言对象要改。
- `test_listener_run_profile.py:329/337` 直接戳 `_active_runs`：仍成立，但阶段 2 后并发下可能同时有多个 key，需补多 key 用例。
- `test_wake_replay_loop.py:297` 断言 `listener._active_runs == {}`：单轮收尾后仍应为空，但阶段 2 下要明确「这轮结束后」的前置条件。
- `test_acp_session_reuse.py`（`:506`/`:546`/`:585`/`:606` 等 daemon 复用场景）：默认线键未变，**现有 fixture 不需重写**；新增 room 线用例见该文件 `_ROOM_PAYLOAD` / `test_daemon_room_turn_*`。
- `test_acp_sessions.py:147/316`（new/resume refused while turn running）、`:368`（关开关隐藏记录）：默认线行为不变；room 线历史已补 `test_set_cli_session_keeps_room_line_history_separate`。
- `test_active_turn.py:36/47/59/73`（batch 派生/claim 回执/active turn）：阶段 2 后 active turn 可能是多条，需补多轮并存的断言。

**新增（尤其并发相关）**：

- 记忆并发：两协程并发 `_memory_index`/`_flush_memory` 不丢版本、不产生半截文件（阶段 1）。
- 多 run 心跳：并发两轮时 `_heartbeat_args()` 报两条 run；慢轮（>90s）不被 `ReapTimeouts` 回收（阶段 2）。
- 并发事件流隔离：两轮并发写各自 batch_id，`agent_conversation_events` 序号不冲突、`source_event_id` 幂等（阶段 2）。
- 会话分键：`line_key` 纯函数单测（默认线空串 / `room:{id}`）；room 轮取到 room 自己的 session id、DM 记录字节不变（阶段 3 room 部分已落）。
- 回复路由：三种 origin（私聊/群/后台 noop）落点正确、daemon 兜底关闭后无重复气泡（阶段 4）。

## 7. 待确认项

- `_heartbeat_loop` 的精确间隔与 `ReapTimeouts` 的 90s 心跳宽限之间的关系：需确认慢轮在并发上限拉满时的最坏心跳空窗是否严格 < 90s（`daemon.py:673-682` vs `wake.py:329-387`）。这是并发改造**最不确定**的一个技术点。
- `run_limits`（`routes.py:416-448`）按角色下发的 `run_timeout_seconds` 与「并发上限」是否需要按线路分别配置，还是全局一个 `max_concurrent_runs` 即可——待与 owner 确认默认值。
