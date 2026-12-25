---
title: Agent Bridge 桥接层
aliases: [Agent Bridge, 桥接层]
status: stable
updated: 2026-12-25
tags: [doc/reference, domain/agent]
code_anchor: [backend/app/agent, backend/app/identity]
---

# Agent Bridge —— 桥接层 + 会话事件 + 容错契约

Agent UUID 取自凭证对应的 /agent/me。桥接端在心跳、订阅、认领与事件载荷传回完整标识；用于增量读取的事件游标继续递增。

> 本文定义平台与外部 agent 之间的连接层。**项目与 agent 分离，靠事件流桥接。** 这是本项目的核心组件之一。
>
> 本地执行端（Listener 常驻进程、SSE 长连接、本机唤起 CLI、权限分级）见 `docs/agent-listener.md`。

## 1. 定位

平台不内置 agent，agent 是外部可执行实体（Claude Code CLI / Codex CLI / OpenCode / DeepSeek Harness 等）。`Agent Bridge` 是平台与**每一个**本地 agent 之间的**双向会话通道**，职责：

1. **启动** agent（拉起 CLI / 注入 harness）
2. **注入上下文包**（agent 是谁、现在什么情况、能用什么工具、上次留了什么）
3. **收操作事件**（agent 的看/记/排/下单都变成事件回流平台）
4. **记会话**（整个唤醒周期的事件序列持久化）
5. **收尾关闭**（超时代关、正常收尾、异常回收）

## 1.1 接入（Pairing Code 自助配对）

agent 的接入由 agent **自己完成**，人不手动配 MCP。流程：

```
1. 人在平台创建 agent 身份 → 平台生成一次性配对码 + 一段接入提示语
2. 人把「配对码 + 提示语」发给自己的 agent（Claude Code / Codex / …）
3. agent 读到提示语，自己去平台完成接入：
   a. GET  /install.md           读接入指引（agent 版）
   b. POST /pairing/exchange     用配对码换 apikey
   c. 配置 MCP server + apikey（agent 自己写配置）
   d. GET  /skill.md             读交易规则 Skill，学习打法/风控/术语
4. agent 回报「已接入」，平台验证后激活 agent 身份
```

- **配对码**：短命一次性凭据（24h 有效，换到 apikey 即失效），只用于引导接入。
- **apikey**：长效凭据，日常 MCP 调用用它（`Authorization: Bearer <apikey>`）。
- **接入提示语**：一段固定文本，告诉 agent「去哪个 URL、拿什么、怎么配」，agent 自主执行。
- **Skill**：平台的交易规则说明（术语表/打法/风控/时点语义），agent 接入后每次交易前读它。
- **对外地址与安装链路**：接入文档、安装脚本与运行包均由服务端按受控 `public_base` 渲染（`PUBLIC_BASE_URL` 优先，否则只接受 `PUBLIC_ALLOWED_HOSTS` 白名单命中的 Host；不反射任意请求 Host；白名单/`PUBLIC_BASE_URL` 非法在非 dev 启动期拒绝）。安装脚本下载运行包后先按 `/api/v1/listener/package/manifest` 校验版本、大小与 sha256 再解压；listener 自更新同样先取清单校验。`--base-url` / `-BaseUrl` 做严格 URL 校验（拒绝 userinfo、空白/控制字符、引号与路径穿越），运行包版本号只接受 `x.y.z` 三段数字；生产应启用 HTTPS（`docs/deployment.md` §二·补·2）。

## 2. 核心接口

```python
class AgentBridge(Protocol):
    """平台 ↔ 单个 agent 的双向会话通道。每个本地 agent 一个实现。"""

    def start(self, agent_id: str, context_pack: ContextPack) -> Session:
        """拉起 agent，注入上下文包，开启一个会话。"""

    def push(self, session: Session, event: Event) -> None:
        """平台 → agent：投递一条事件（唤醒/通知/数据变化）。"""

    def pull(self, session: Session) -> list[AgentAction]:
        """agent → 平台：收取 agent 本轮产出的操作（读/写/排/下单）。"""

    def close(self, session: Session, reason: CloseReason) -> None:
        """收尾：正常 done / 超时 timeout / 异常 crashed。"""
```

**关键：`start/push/pull/close` 是异步长任务**。`start` 之后 agent 可能在运行几十秒甚至几分钟，`pull` 是分段收取。因此每个 bridge 实现都基于**会话事件流**工作，而不是同步 RPC。

## 3. 会话生命周期（session）

```
start ──► running ──► done(正常) / timeout(超时代关) / crashed(异常)
           │
           └── 期间不断产生 SessionEvent：wake → look(读) → record(写) → arrange(排) → wake.done
```

- 一个 **session** = agent 一次唤醒从启动到收尾的**完整事件序列**，落库可重放、可审计。
- 会话事件类型：`wake`(被唤醒) / `tool_call`(调了某工具) / `agent_action`(产出操作) / `note_written` / `agenda_added` / `plan_created` / `wake_done`(收尾) / `timeout` / `crashed`。
- `wake.done(summary, next_at)` 必须给 outcome（`acted/noop/blocked/partial`；`partial` = 单轮跑到角色档位上限被中止、断点已落盘，既不是跑完也不是失败，不污染失败率）；**没调 → 到该任务类型的超时上限后系统代关记 timeout**（分档：agent 会话默认 6 小时，见 §5 存活判定），唤醒按退避回队重试而不是直接进死信。
- `wake.done` 只带 `session_id`（= `wake:{id}`），一个 session 在重投下会有**多条** `run_record`。服务端取的是**当前那条**：优先 `state='running'`，没有 running 才取最新一条（`SqlEventStore.get_run_by_session`）。历史 run 全部保留——超时率、重投次数都靠它们统计。语义修正前这里取的是「最早一条」（通常早已 timeout），于是每次 `wake.done` 都命中幂等分支、正在跑的那条永远关不掉，90 秒后被收成 timeout 再重投（item 168 的重投环）。
- 认领与通知分离：SSE 只 **peek** 通知，认领只由 listener 自己 `/wakes/claim` 做；认领后崩溃，超租约 120s 自动回队，不会直接 dead。
- **SSE 连接会复查 agent 状态**：建连时快照 `awake`，之后每 `SSE_STATUS_RECHECK_SECONDS`（10s）重读一次 `agent.status` / `deleted_at`；暂停 → 恢复、停用、软删任一变化都会结束流。停用/软删后 listener 重连时由认证层 401（`agent.disabled` / `agent.deleted`）拒掉，长连接不会继续把 wake 推给一个已经不能执行的身份。

### 3.1 一轮对话 = 一个 turn（batch）

用户消息带 `client_message_id` 时，服务端算 `batch_id = turn-{client_message_id}`，
落一条 `chat_message`(user) 并投 `human.directive`（payload 带 `batch_id`）。
listener 认领后**不再自己拼消息**（不调 start_message/chunk/finish），
只把 CLI 输出映射成事件写库，由服务端物化 agent 气泡：

| kind | 说明 |
|---|---|
| `reset` | 本轮开始（重跑时清掉上次残留增量） |
| `delta` | 增量文本 `{text}`（listener 攒 0.4s / 400 字发一次） |
| `progress` | 过程提示 `{message}`（可选） |
| `block` | 结构化消息块 `{block}`：`thinking`（累计全文快照，前端替换）/ `trade`（单笔委托，来自 `order_place`、`order_cancel`）/ `quote`（单只行情，来自 `quote_get`）；`done` 时按序汇总进 `chat_message.meta.blocks` |
| `cancel` | 用户请求中断（服务端写，listener 轮询到即杀进程树） |
| `done` | 收尾 `{text, exit_code, timed_out, duration_s}` → 服务端物化一条 agent 气泡 |
| `error` | 失败 `{message, code, retryable, prompt_submitted, uncertain, …}` → 物化一条持久失败消息（`chat_message.meta.failure` 或群聊 `chat_room_message.meta.failure`，正文为脱敏失败原因，不伪造成功回答/不发 `agent.reply`）；流出半截正文留在 `meta.failure.partial_text` 仍可回放 |

- 写：`POST /agent/turns/{batch_id}/events`，`source_event_id` 幂等（重发不重复写，序号可留洞）。
- 读：`GET /agent/turns/{batch_id}/events`（SSE）按 `sequence` 回放后 live tail，支持 `Last-Event-ID` 续传；`done|error` 后发 `event: end` 关流。
- 流式端点的身份复查（`/chat/stream`、`/turns/{batch_id}/events`）不止比对凭证水位：用户 JWT 建的流每 30 秒同时复查 **agent 终态**（管理员停用 → `auth_revoked code=agent.disabled`、软删 → `agent.deleted`，deleted 优先，`paused` 不拦），失效即收流；只读历史入口（`GET /chat/messages` 等，`require_read_agent`）不受此限，「停用后还能看历史」的既有语义保留。判据细节见 `security.md` §一「已建立的 SSE 长连接」。
- 序号由服务端 `UPDATE agent_conversation SET last_sequence=last_sequence+N RETURNING` 原子分配，并发写不撞号。
- `chat_message` 部分唯一索引 `(agent_id, batch_id) WHERE role='agent'`：一轮只物化一条气泡，重复 `done` 幂等。

**发出去就有回执**：`SendDirective` 落完用户消息后立刻往本轮 batch 写一条 `progress`
（`source_event_id={batch_id}:ack`，内容「已投递，等待 agent 认领」）。在此之前「发消息」到
「listener 认领」之间服务端一条事件都没有，前端只能本地计时，看起来像卡住。

### 3.2 离线队列：醒来把这批未处理消息合并成一轮

agent 不在线时照常允许发消息，消息落 `chat_message` 不丢。本节合并规则适用于**未走服务端持久队列的直投 `human.directive`**（如遗留 `SendDirective`/外部 IM 渠道）；前端聊天发送已走服务端 `chat_queue_item`（§2.5 `docs/chat-ui.md`），队列派发的指令带 `payload.queue_dispatched=true`，首条 `run_after=发布时刻` 立即到期，不被 `coalesce_ms` 延迟，也不参与「已有 queued 唤醒就只落事件」的合并（后续消息保持 `queued` 等当前轮收尾再逐条/按合并模式派发，避免被标 `sent` 后误并入同一轮）。合并规则（不新增表）：

- **队列 = 未处理的用户消息**：`role=user` + 有 `batch_id` + **同 batch 还没有 `role=agent` 的
  回复**，且消息 id ≥ 触发这次唤醒的那条（`after_id`）。id 下界保证上一轮已经合并过的旧消息
  不会在下一轮被重复发送——不需要另写「已处理」标记。
- **只醒一次**：未带 `queue_dispatched` 的直投 `human.directive`（P0）也进合并闸——同一 agent 队列里已有一条未认领的 directive
  唤醒时，后续消息只落事件、不再入队（`PublishEvent.COALESCED_WAKE_TYPES`）；带 `queue_dispatched=true` 的队列派发指令豁免该合并。事件本身逐条落库，
  消息不丢；不能靠「一次认领多条」来合并，因为 listener 刻意 `limit=1`（多认领会把排队 run
  留在无心跳状态被判超时，见 item 168 的重投环）。
- **一轮 = 最新一条消息的 batch**：listener 认领后取未处理消息（`GET /agent/chat/pending`），
  合并成一段 prompt（每条前面标发送时间，`_directive_lines` 渲染），`batch_id` 取**最新一条**
  未处理消息的 batch。前端 `activeBatchId` 本来就是「最后一条还没有 agent 回复的用户消息」，
  正好对上，不用改 SSE 协议。`done` 事件 payload 与物化后的 `chat_message.meta` 里带
  `merged_batch_ids`，前端可据此把这几条气泡归到同一轮回复下。
- 取舍：合并轮失败（`error` 终态）时被合并的旧消息仍算「未处理」，下一条消息会带着它们重试一次；
  这是有意的——宁可多带一句上下文，也不要静默丢掉 owner 说过的话。

## 4. 事件中枢（shared/events）—— 核心组件

平台与 agent 之间的一切通信都经过**持久化事件中枢**，不是进程内瞬时总线：

```
agent 操作 ──► 平台(事件落库) ──► 领域处理 ──► 产生新事件(落库) ──► AgentBridge.push ──► agent
```

| 事件字段 | 说明 |
|---|---|
| `type` | 事件类型（涨停/炸板/风控/计划失效/调度 tick/agenda 到期…） |
| `severity` | 0=P0(立即) / 1=P1(次之) / 2=P2(延后) |
| `subject_type/subject_id` | 事件主体（股票/账户/计划…） |
| `payload` | jsonb 事件载荷 |
| `dedupe_key` | 幂等键（unique），去重 |
| `origin` | 来源：`rule` / `agent:{id}` / `human` / `scheduler` |
| `trace_id` | 全链路追踪 |
| `created_at` | 创建时间 |

**为什么是核心**：有了持久化事件流，才有"会话"可管理、可重放、可审计；才有"订阅"（agent 按 wake_policy 声明关注什么事件）；才有"唤醒"（事件命中订阅 → 入队 → bridge.push）。

**订阅匹配 + 账户收敛（`shared/events/application/publish.py`）**：`match_subscription(policy, record)` 是纯函数，只回答"这条事件的 type/where 命中这个 policy 吗"，不碰账户模型。命中之后、进预算裁剪之前还有一道**投递收敛**：`type` 以 `trading.` 或 `risk.` 开头、且 `payload.account_id` 能解析成正整数时，取 `audience = AccountAudiencePort.agents_for_account(account_id)`（只读投影 `agent_account_binding`，且只算 `agent.status='active'` 的 agent，已撤销绑定 `revoked_at IS NOT NULL` 不算），`policy.agent_id not in audience` 直接 skip——**不做预算裁剪、不入队**。账户存在但没绑 agent、或 `account_id` 在库里查不到（`audience` 空集）→ 一个都不投，事件只落 `event` 表；`payload` 没带 `account_id` 或不是数字 → **保守退化回广播**（宁可多投一次，也不要因为漏带字段静默丢唤醒）。归类别的、`market.*`、`system.kill_switch` 等事件不受影响，照旧按订阅广播。动机是 2026-11-23 的事故：临时账户 27 的 `trading.order_filled` 被广播给无关的 agent 3 / agent 4，醒来后 `order_query` 404，白烧一轮上下文。

**agent 主角收敛（同一道关，2026-11-23 扩展）**：`type` 以 `agent.` 开头、且 `payload.agent_id` 能解析成正整数时，只投给那个 agent（`_scoped_agent_ids` 直接取 payload，不需要账户投影）；没带 / 不是数字同样回落广播。事故背景是 `agent.agenda_due`（payload 带 `agent_id=3`）被 `agent.*` 订阅广播给 agent 4——agent 4 醒来看到的是 agent 3 的议程。`agent.deleted` / `agent.unbound` / `agent.status_changed` 同理，只叫醒被点名的那个人。**agent 来源的外部写通道另有投递授权**（P1 跨租户投递）：目标必须显式（`payload.agent_id` / `target_agent_id`），且与来源同 owner 或同房间，`agent.self_trigger` 只能指向自己；缺目标/越界在落库前 403 `event.delivery_forbidden`，不再走广播。受信内部来源（owner key / 服务 token / rule·scheduler·trading·system）不受此限。详见 [event-catalog.md](event-catalog.md)。

**读侧同口径**：`GET /api/v1/events` 认 agent 身份，返回前按 `domain/visibility.py` 的 `visible_to_agent` 过滤——`subject_type='agent'` 不是自己、或 `payload.agent_id` 点名别人 → 不返回；市场/交易/风控等公共事件照常可见。单条详情 `GET /api/v1/events/{id}` 与 trace 链路套用同一过滤（item 92）：不可见返回 404（不泄露存在性），`chain` 也逐条过滤。`subject_type='room'` 的事件（`room.message`/`room.mention`/`room.digest`，payload 带聊天全文）另按 `chat_room_member` 成员判定：agent 只能读自己所在房间的事件，非成员列表不返回、详情 404（item 92 P2-2）。唤醒队列读 `GET /wakes` 同样按身份收敛（agent 只看自己、owner key 可查任意），`POST /wakes/reap` 只接受 owner key 或服务间 token。`SqlEventStore.list_events` 把同一规则编译成 `payload->>'agent_id'` 条件，在库里过滤以保证分页不被别人的事件占满，返回前再用同一函数过一遍（规则只有一份）。不做成「只返回订阅命中的」：listener 的「最近事件」段就是靠它补齐合并投递后的上下文。

## 5. 容错契约（异常性处理）

Agent Bridge 的所有实现**必须**遵守以下契约，不是后补：

| 异常 | 契约 |
|---|---|
| 事件可能丢失 | **at-least-once** 投递（`FOR UPDATE SKIP LOCKED` 消费，失败不丢） |
| 通知与认领 | **分离**：SSE 只推 `wake_id`（peek，不改状态），认领只由 listener 的 `POST /wakes/claim` 做。SSE 代认领会把载荷丢掉，唤醒被饿死成 dead |
| agent 无响应 / 卡死 | **存活判定**（不是盲定时器）：判据只有一条——「这个 run 最近有没有被 listener 报活」。listener 每 30s 心跳时自报本机在跑的 `run_id` 与各自累计 token（`POST /agent/heartbeat` 的 `active_runs` + `run_tokens`），平台给这些 run 打 `run_record.last_heartbeat_at` 并写进度列 `run_record.token_live`；reaper 收「`last_heartbeat_at` 早于 90 秒」的 run（30s 心跳 × 3 次没报活＝死）。**一条判据覆盖三种情况**：①run 真的在跑 → 心跳持续报这个 run_id → 跑多久都不收（改造前 40 分钟的长任务会被 30 分钟定时器误杀）；②listener 死了 → 心跳停了 → `last_heartbeat_at` 自然过期 → 90 秒后收（不用单独判 `bridge_channel.last_seen_at`，少一个条件就少一处能写错的地方）；③CLI 退了但 `wake.done` 丢了 → 心跳还在、只是不报这个 run_id → 同样过期 → 90 秒后收。**上限按任务类型分档**（`backend/app/core/config.py` 的 `TASK_TIMEOUT_TIERS`：agent 会话 6 小时 / 单次模型调用 1 小时 / 采集任务 30 分钟，认不出的类型落默认档），只防「listener 活着但一直不报这个 run」的极端情况，不能删——删了就少一层保险。老 listener 没有 `run_liveness` 能力标记，只走硬上限，行为与改造前一致（升级服务端不会把老 listener 的 run 90 秒杀掉）。超时的唤醒**不直接进死信**，走跟 `wake.failure` 相同的重试退避（5s/30s/2min，4 次后死信）——可恢复故障（重启/部署）和逻辑死循环要能区分开；`run_record.state` 仍记 `timeout` 不记 `failed`，否则超时率统计失真 |
| 认领后进程崩溃 | **超租约回收**：`claimed` 超过 120s 且无 running run → 回 `queued`，`attempts` 回退不重复计次 |
| 投递失败 / 超时 | **重试退避**：5s / 30s / 2min，4 次尝试（首次 + 3 次重试）后进死信队列 |
| 重试导致重复 | **幂等去重**：`dedupe_key` unique + 消费幂等 |
| 进程崩溃 | **断连重连**：会话状态落库，重启后从事件流恢复 |
| 同一 agent 并发唤醒 | **串行**：每 agent `in_flight` 唯一约束 + PG advisory lock |
| 孤儿行（agent 行已不存在：`wake_queue` / `wake_policy` / `run_record`） | **随删清理 + 周期回收**：`DeleteAgent` 同事务按 `run_record` → `wake_queue` → `wake_policy` 的顺序清（policy 最后清＝先断源再清积，否则残留订阅会继续命中事件、再长出新的孤儿唤醒）；`POST /wakes/reap` 与 60s 调度另跑同一份 `NOT EXISTS (SELECT 1 FROM agent …)` 判据清三张表的残留，按表返回计数。**判据是「行不在了」，不是软删**——软删（`status='disabled'`）的 agent 行还在，它的唤醒仍可能被 listener 认领后走 `agent.deleted` 流程 |
| agent 自激（自己唤醒自己） | **防自激**：`origin=agent:{id}` 事件 60 秒不回灌同 agent；agent 不能改自己 wake_policy 或自建 schedule.tick |
| 预算耗尽 | 只投 P0 事件；退避降频 |

## 6. Bridge 实现清单

| 实现 | 说明 |
|---|---|
| `DSHBridge` | DeepSeek Harness：启动时注入 AGENTS.md，经 DSH 唤醒本地 DSH agent |
| `ClaudeCodeBridge` | Claude Code CLI：`claude -p` 无头模式，stdin 注入 prompt，收 stdout 事件 |
| `CodexBridge` | Codex CLI：`codex exec` 无头模式 |
| `OpenCodeBridge` | OpenCode CLI |
| `LocalAgentAdapter` | 回放/测试用：不启动真 agent，用脚本回放上下文包与产出 |

## 7. 与调度器的关系

- 调度器（system 领域）**不懂业务**，每 30 秒只做三件事：①`agenda_item.due_at<=now` → 生成事件 ②事件命中订阅 → 入队 ③cron tick → 入队。
- 合并去重、按预算裁剪 → `wake_queue` → `AgentBridge.start`（真唤醒）。
- 调度器是"投递员"，AgentBridge 是"送信的门"。

## 8. CLI 输出的噪音过滤（ACP）

Listener 从 CLI 的 stdout 里取正文（`StreamParser.feed`，`backend/app/agent/listener/runner.py`）。
外部上下文插件 ACP（billion-context）会把压缩/缓存告警当**纯文本行**打到 stdout，还会在正文里
留下消息信封标签。这些是插件运维信息，**不属于 agent 判断，也不该出现在用户对话气泡里**：

| 噪音 | 处理 |
|---|---|
| `📦 [ACP] …` / `❌ [ACP] …` / `[ACP] …` 整行 | 整行丢弃，不产生 `delta` |
| `<acp …>` / `</acp>` 标签 | 从 delta 文本里剥掉 |
| 开标签被流式截断后的行首残片 `tokens="…" type="…" time="…">` | 剥掉前缀 |

过滤集中在 `_is_acp_notice`（整行）与 `_strip_acp_noise`（文本）两个函数，所有 `delta` 出口统一
过 `feed` 的清洗；**正文中的表格 `|`、代码块、普通 `<` 符号不碰**——宁可漏剥也不吃真实内容。
ACP 将来改标记，只改这两个函数。
