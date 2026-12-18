---
title: 聊天排队与插话优先后端契约（2026-12-18）
aliases: [Chat Queue Interrupt Contract, 聊天插话契约]
status: draft
updated: 2026-12-18
tags: [doc/plan, domain/agent, domain/frontend]
code_anchor: [backend/app/agent/application/chat.py, backend/app/agent/application/turns.py, backend/app/agent/application/prompt_claim.py, backend/app/agent/listener/daemon.py]
---

> 2026-12-18 后续补记（Item #537）：已落地「当前轮完成后的优先下一项（priority follow-up）」，**不是** ACP `pause/steer/resume`：`chat_queue_item` 增 `version` / `priority_order`（部分唯一索引 `(agent_id, priority_order)`），未完成优先项按 `priority_order` FIFO 先于普通项（普通项按 `id` FIFO），每 agent 最多同时 20 条未完成优先项防无限插队，优先项永不参与 `merged` 合并；DM `POST /chat/queue/{id}/edit|promote` 与群聊 `POST /rooms/{id}/queue/{id}/edit|promote` 仅允许 `queued` 且走归属隔离 + `expected_version` CAS，编辑保留原附件/幂等键并同步源消息，提升只改领取顺序、在活动轮次期间不打断当前轮次（当前轮完成后才领取），已 `claimed/sent/failed/cancelled` 明确 409；队列 UI 的 hover/focus/触屏菜单提供编辑、立即发送、删除（软取消 `cancelled` 留审计），优先项展示为「优先 · 当前轮结束后发送」。§3 的 ACP 检查点/暂停/恢复协议仍未实现，保留为目标草案；不得把本功能实现或命名为 pause/steer/resume。
>
> 同日补记（awu 队列卡 `queued` 诊断）：交付闸门与「当前轮」判定已修正为只认真实活动工作（`wake_queue.claimed/running`、已 due 的待认领 `queued`、`run_record.state=running`、未过期 `claimed` 项）；未来/退避中的 `queued` wake 不再阻塞人类消息。服务端按 Agent 存在/未删/`active`、listener 90s 心跳与活动轮返回 `delivery:{deliverable, blocked_reason}`：`agent_missing/agent_deleted/agent_disabled/agent_paused/listener_offline/busy` 时保持 `queued` 不 claim/不发事件/不丢，UI 如实显示阻断原因，不凭在线徽章猜到可投递。心跳上线、Agent 恢复 `active`、wake 终态/reap/requeue 触发推进，3s 恢复扫描仅兜底；`autoexec_enabled`/`auto_level` 不阻挡人类指令，`held` 是事件来源权限档不是 Agent 状态，`disabled`/已删除是终态（无 `retired` 状态）。这是派发可用性与「当前轮完成后优先跟随」，仍不是 ACP `pause/steer/resume`，不暂停/恢复原任务上下文。

> 2026-12-18 后续补记：§3 原草案里的 ACP `pause/steer/resume` 真插话优先**没有实现**（当前 ACP 传输仅有 initialize/session.new/load/prompt 与 `session/cancel` 通知，缺少检查点/恢复协议，不能伪造）。本次实际落地的是安全可行子集：`chat_queue_item` 服务端持久队列（严格 FIFO、幂等键、租约/重启恢复、`queued/claimed/sent/failed/cancelled`）、DM `GET /chat/queue` + `POST /chat/queue/{id}/cancel|retry`、群聊 `GET /rooms/{id}/queue` + `POST /rooms/{id}/queue/{id}/cancel|retry`、单聊 `queue_mode="merged"` 预算内服务端合并（保留源 id/分隔、超预算不截断）、wake `done`/3 秒调度推进；前端改为提交缓冲 + 服务端真实状态/取消/重试，停止仍只 `/turns/{batch}/cancel` 且不丢队列。下面 §3 保留为未来 listener 真插话协议的目标草案，不代表当前能力。

# 聊天排队与「插话优先」后端契约

> 本文是在 2026-12-18 交易时段（15:00 前不改任何 `backend/`、`listener`）产出的设计/接口契约。前端已可独立交付的部分见 §1；§2 起是经证据确认需要后端增量的精确范围。PR #375 已落地持久队列/取消重试/恢复、PR #537 已落地编辑/当前轮完成后优先下一项/软删除（见顶部补记）；§3 的 ACP `pause/steer/resume` 检查点协议仍未实现、未部署，保留为目标草案。

## 1. 本次前端已交付的边界（不假称插话）

- 已完成：输入栏运行中发送/停止双态、本机 outbox（`waiting/sending/failed/sent/removed`，localStorage + `client_message_id` 幂等）、队列面板（默认 3 / 展开最多 10 / 限高滚动 / 重试 / 移除 / 暂停继续）、逐条/合并模式与合并预算阻断、DM 4000 / 群聊 2000 code point + UTF-8 字节计数与 412/413/422 映射、DM/群聊显示偏好（工具/思考/Token）+ 历史 SSE 回放渲染统一。
- 未做也**不声称**：Agent 执行中的真「插话优先」（暂停当前轮、保存上下文、优先回答插话、恢复原任务）。当前前端只能：有输入时立即入队、停止当前轮、保留队列；不能抢占 listener 正在跑的模型调用或工具调用。
- 群聊停止按钮只取消 `turnStates` 里 streaming/cancelling 的第一个可归属 batch（多 agent 并发时其余仍在跑）；群聊合并模式在前端禁用。

## 2. 现有链路证据（只读核对）

| 位置 | 事实 |
|---|---|
| `backend/app/agent/domain/models.py:175` / `:327` | `MAX_CHAT_CHARS = 4000`、`MAX_ROOM_CHARS = 2000`；`ChatMessage.to_payload()` 输出 `client_message_id`，单聊 batch = `turn-{client_message_id}`（`batch_id_for`） |
| `backend/app/agent/domain/models.py:535` | `RoomMessage.to_payload()` **无顶层** `client_message_id`，用户消息的 `meta.client_message_id` 里带着；群聊 batch = `room{room_id}-{cmid}-{agent_id}`，不合并 |
| `backend/app/agent/api/routes.py`（prefix `/api/v1`） | `POST /chat/messages` 调 `SendDirective`（同 `client_message_id` 幂等 `deduped=True` 不重复投事件）；`POST /turns/{batch_id}/cancel` 写 `cancel` 事件；`GET /turns/{batch_id}/cancel` listener 轮询；`GET /turns/{batch_id}/events` SSE 回放+live，done/error 后 `event: end`；`GET /chat/pending` 仅 `AgentIdentityDep`（listener 用） |
| `backend/app/agent/application/chat.py` | `SendDirective` 校验空正文/附件、`/` 命令拒绝、`ensure_plain_text`、4000 上限；投 `human.directive` P0 payload `{target_agent_id,message_id,content,batch_id,client_message_id,attachments}`，`dedupe_key=directive:{message.id}` |
| `backend/app/agent/application/prompt_claim.py` + `listener/daemon.py` | `merged_payload` / `_merge_directives`：**非群聊**若 `pending>=2`（`chat_message.role=user`、同 batch 尚未有 agent 回复、id 升序）自动拼成 `\n\n` 分隔的 `[sent_at] content`，`batch_id` 取最新，payload 记 `merged_batch_ids`/`merged_message_ids`/`directives`；群聊不合并。前端逐条模式通过串行派发避免触发；外部端同时多条仍可能被合并 |
| `backend/app/agent/application/turns.py` | `RequestTurnCancel` 只写 `cancel` 事件；`GetTurnCancel` listener 轮询，返回 `finished`；`_batch_scope` 对别的 agent 的 batch 报 409 `turn.batch_mismatch`，过期 batch 幂等；`_collect_blocks` 落 `meta.blocks` 仅 thinking + 卡片，不含 tools/usage（由 SSE replay 补齐） |
| `backend/app/agent/listener/daemon.py` | listener 默认 `concurrency=1`；当前只在轮询中消费 `cancel`，没有 pause/resume/steer 指令，也没有保存 ACP session 中间上下文再恢复的状态机 |
| 模型上下文预算 | 仓库无模型窗口常量（`MAX_PROMPT_CHARS=2000` 只用于 strategy 模板）。合并预算只能先以单条请求硬上限（DM 4000）作保守上限；精确 token 预算需后端接入模型 tokenizer/剩余上下文 |

## 3. 需要新增的后端能力（下一片，收盘后单独 worker 实现）

目标：用户提交一条「插话」时，若目标 agent 正在处理某个 batch（含上一任务/事件轮），不丢弃原任务、不把原任务误标为完成，安全暂停到检查点、优先回答插话、再继续原任务；或者由服务端显式合并结果。**禁止**并发跑两个 LLM 工具调用循环（可能造成重复下单/重复写操作）。

### 3.1 API 契约

统一信封 `{fact, gap, evidence, as_of}`；错误体沿用 `ApiError`（`data.code` / `status`）。身份与现有接口一致：owner JWT 或 agent 凭证（agent 只能操作自己名下的 batch）。

1) **插话提交（原子：落用户消息 + 发插话事件）**

```
POST /api/v1/turns/{batch_id}/interject
Content-Type: application/json
Authorization: Bearer <owner JWT 或 agent 凭证>
X-Arena-Agent: <agent_id>        # agent 凭证时必填，与现有 turn 路由一致

{
  "content": "先别买了，告诉我当前浮亏",
  "client_message_id": "uuid-v4",  # 1..200，与 /chat/messages 同口径
  "attachments": []                # 可选，最多 8 个/10MB/MIME 白名单，复用现有校验
}
```

- 校验：`content` 去首尾空白后为空且无附件 → `400` `chat.empty_message`；超过 `MAX_CHAT_CHARS=4000` → `422` `chat.content_too_long`（文案「指令超过 4000 字」）；含控制字符走 `ensure_plain_text`；以 `/` 开头 → `400` `chat.command_not_message`；附件规则复用 `SendDirective`。
- 归属：`_batch_scope` 语义复用；别的 agent 的 batch → `409 turn.batch_mismatch`；`expired` → `409 turn.not_running`（`fact` 可带 `{status:"expired"}`，不落事件）；已 `finished` → `409 turn.not_running`，前端降级为普通排队发送。
- 幂等：同 `client_message_id` 重复提交返回首次 `fact`，`deduped: true`，不重复落消息/事件；`message` 与 `directive` 事件 `dedupe_key` 保持 `directive:{message.id}`，插话控制事件 `dedupe_key=interject:{batch_id}:{message_id}`。同一 batch 最多允许 1 条待处理插话（再提交返回 `409 turn.interject_pending` 并返回现有 message id，或排队为下一条）。
- 响应 `fact`：

```json
{
  "message": { "id": 123, "role": "user", "content": "…", "batch_id": "turn-…", "client_message_id": "uuid-v4" },
  "event_id": "evt-…",
  "batch_id": "turn-…",
  "interject_of_batch_id": "turn-原batch",
  "interject_message_id": 123,
  "requested_at": "2026-12-18T15:01:02+08:00",
  "deduped": false
}
```

- 只写同一事务：`chat_message`(user) + `human.directive`（P0，payload 增 `interject_of_batch_id`、`priority:"interject"`）+ 目标 batch 的 `interject` 控制事件（见 §3.2）。不直接杀 CLI 进程。

2) **控制事件轮询（listener 用，扩展现有 cancel 轮询）**

```
GET /api/v1/turns/{batch_id}/cancel        # 保留旧响应字段兼容旧 listener
→ { "batch_id", "cancelled", "finished", "interject": null | { "message_id", "client_message_id", "content", "requested_at" } }
```

- `cancel=false && interject=null` 时行为与现状完全一致；`interject` 一旦被 listener ack 后只返回当前未 ack 的最新一条；`finished=true` 时 listener 不得重投旧 batch（沿用现有 `finished` 防重放机制，见 `GetTurnCancel` 注释）。
- 完成/放弃插话后 listener 调 `POST /api/v1/turns/{batch_id}/interject/ack` body `{message_id, state:"accepted"|"delivered"|"failed", error?}`（agent 凭证，幂等），平台把控制事件记为已消费并落审计。若 listener 在超时内未 ack，事件不丢，前端队列/已发出消息仍可见。

3) **恢复原任务（服务端显式状态，不假装 done）**

- 不需要新用户 API；由 listener 在插话轮结束后以原 batch 的恢复凭据继续。平台需能表达 `run_record` 状态：`paused`（已请求、等检查点）、`suspended`（已保存上下文、等插话回答）、`resuming`（原任务继续中）。`/chat/active-turn` 在这些状态下不再把原 batch 当普通运行中或静默为 null：建议返回 `{state, batch_id, interject_of_batch_id?}` 供 UI 显示「已暂停 · 先回答插话」，且原 agent 消息不得提前写入最终 `done`。
- 插话完成后的顺序：① 先落插话答复（独立 assistant 消息，`meta.interject_of_batch_id` 指向原 batch，带 `batch_id = turn-{插话 cmid}`）；② 在 `meta.blocks` / 事件元数据中记录 `resumed_from_batch_id`；③ 原任务在**同一 ACP session** 中以「用户插话已答复，继续未完成任务」的续跑轮继续，原任务最终 done 时保留 `interrupted_by_message_id` 审计。若插话改变了交易意图，续跑前必须以最新 mandate/持仓为准，禁止把原计划订单直接重放（由 `trading` 现有幂等键与风控拦截）。
- 超时/失败：插话提交后 listener 未在 5s 内 ack → 控制事件保持 pending，前端状态显示「插话排队中」；插话执行失败写 `error` 事件并保留用户消息，原任务继续/可由用户重试；恢复最多重试 2 次，每次沿用同一幂等键；服务端租约过期后由 `reconcile` 收口，不重复落 done。

### 3.2 状态机与安全暂停点（DDD 内聚实现）

- **domain**（`backend/app/agent/domain/`，零框架）：新增纯状态机 `TurnControlState`（`running → pause_requested → suspended → interject_running → resuming → done | error | cancelled`）与事件值对象；明确规定 `interject` 只在**安全检查点**生效：
  1. 两次 LLM 调用之间（model 返回后、下一批工具调用前）；
  2. 一次完整工具调用及其结果落库/审计之后（**不打断已发出的下单/撤单等外部副作用**；若订单已提交，先收完回执并落账，再暂停）；
  3. 绝不并发启动第二个 LLM 循环；同一 agent 仍保持单飞。
- **application**（`application/turns.py` / 新 `turn_control.py`）：`RequestTurnInterject`、`AckTurnInterject`、`ResumeTurn`、`GetTurnControl`；所有写操作带 `trace_id` 与审计；复用 `_batch_scope`。Domain port 声明事件/会话仓储接口，infrastructure 实现 SQL（沿用 `agent_conversation_events`，不新增表；如需保存恢复摘要，写事件 payload 或 run 元数据字段，迁移视最终 schema 评审）。
- **listener**（`listener/client.py` + `daemon.py`）：在现有 cancel 轮询/模型步间加 `interject` 检查；收到后保存 ACP session id + 当前任务摘要/工具结果（不泄露隐藏推理，只保存平台已有结构化上下文），结束当前模型轮为 `suspended`（不写 done），先以新 `human.directive` 轮处理插话，再以续跑 prompt 恢复原任务。需要为 CLI adapter 增加「checkpoint / resume」能力位；旧 listener 不识别字段时忽略并继续原轮（向后兼容），版本 bump 按 `check_listener_version_bump`。
- **API/MCP**：`/turns/{batch_id}/interject` 与 ack 走 `agent/api/routes.py`；`docs/event-catalog.md` 增补 `turn.interject` 及 `human.directive` 的 `interject_of_batch_id`/`priority` 字段说明；若增 REST 路由同步 `docs/api-reference.md`。**不改** `/chat/pending` 的 listener 权限。
- **并发/重试/幂等**：同 `client_message_id` 重复 POST 不重复事件；listener ack 幂等；SSE 重放以 `sequence` 为准；轮询与事件投递 at-least-once + `dedupe_key`；多标签页重复提交同一 cmid 由服务端去重。工具侧沿用现有下单幂等键，避免恢复时重复下单。

### 3.3 验收（下一片 worker）

- 单元：`TurnControlState` 状态迁移（含 expired/finished/重复 interject/超时/恢复重试）；`merged_payload` 回归不被插话路径误合并。
- 集成：owner 对运行中 batch 提交 interject → 事件与消息同事务落库、幂等；listener 在工具前/后检查点暂停（不中断在途工具）、保存 session、回答插话、恢复原任务、原任务不误报 done；SSE 重放顺序为原轮 interrupted → 插话回答 → 原任务恢复 done；`/chat/active-turn` 状态准确；权限 404/409、过期 batch、超时恢复。
- 前端契约测试：`POST /turns/{batch}/interject` 在 409/412/413/422 下显示可恢复错误；插话排队中与已发送状态区分不重复；停止按钮仍只 cancel。
- 门禁：`pytest` 相关用例、`ruff`、`check_docs.py`、`check_listener_version_bump`、`check_changelog_monotonic`；文档同步 event-catalog/api-reference/changelog。

## 4. 已知边界与待办

- 前端跨标签页 outbox 无互斥锁（同 cmid 服务端幂等兜底；同一浏览器两个标签页同时打开可能各自派发不同消息，建议后续用 BroadcastChannel 或 Web Locks 合并，非阻塞）。
- DM 逐条模式仅约束本页派发；服务端在别的设备/旧客户端同时发多条时仍会按现有 `merged_payload` 合并，这是现有后端行为，未改。若要求全局严格逐条，需要后端增加显式 `delivery="single"`/队列模式并在 `prompt_claim`/`daemon` 禁止合并。
- 合并模式预算按正文 code point + 每条 40 字符时间戳前缀预留 + 空行计算，未接模型 tokenizer；模型上下文窗口未知，后续如要精确 token 预算需后端下发模型窗口/剩余 budget。
- 群聊没有 `/chat/pending` 对应的前端接口，群聊队列只靠本机 outbox + live turn 状态；群聊停止一次只取消一个可归属 batch，若要一次停多个 agent 的轮次需后端批量取消或前端串行 cancel（需先定义用户语义）。
- Admin：显示/排队模式是用户本地偏好（`ashare.chat.display`），不影响 ChatBackend/Admin 配置；不需要 Admin 改动。若未来把排队模式做成服务端全局策略，需同步 Admin 配置页 + 配置接口 + 审计。
