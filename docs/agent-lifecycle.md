---
title: Agent 生命周期
aliases: [Agent Lifecycle, 生命周期]
status: stable
updated: 2026-12-14
tags: [doc/reference, domain/agent]
code_anchor: [backend/app/agent]
---

# Agent 生命周期与对话交互 —— 引擎绑定 / 管理 / 消息状态 / 富卡片 / 群聊

> 本文回答一个核心问题：**agent 是一个「长期存在、可换代、可下线」的身份，不是一个一次性的接入配置。**
> 用户换引擎（codex → claude）时，**记忆、笔记、计划、交割单全保留**，只换执行端；删除 agent 时，平台与本地 listener 必须同时清干净。

## 1. 现状与问题

| # | 现象 | 根因 | 影响 |
|---|---|---|---|
| 1 | 前端 agent 只能新建，不能改名/删除 | `/my/agents` 只有 `GET` / `POST` | 建错了只能留着 |
| 2 | 删除没下发到 listener | 没有 `agent.deleted` 事件 | 本地还在轮询一个已不存在的 agent |
| 3 | 换引擎只能再建一个 agent | 绑定信息（apikey）与 agent 身份绑死 | 换引擎 = 丢记忆 |
| 4 | 不知道 agent 跑的是哪个 CLI | `agent` 表没有 `engine` 字段 | 页面上分不清 codex / claude |
| 5 | 消息只有「正在输出」，没有中断 | turn 只有 delta/progress/done/error，没有 cancel | 挂住只能干等超时 |
| 6 | 活动流只有流水，没有分类/详情/关联 | `/agent/activity` 只回平铺事件 | 找不到「这条成交对应哪笔单」 |
| 7 | 对话只有纯文本 | 没有结构化消息块 | 思考链、行情卡、K 线、交割单都塞不进去 |
| 8 | 没有群聊 | — | 多个 agent 与用户无法同场对话 |

## 2. 设计原则

1. **身份与执行端分离**：`agent`（身份/记忆/mandate）≠ `engine`（CLI 类型 + 本机凭据）。换引擎只换执行端，身份不动。
2. **解绑 = 吊销凭据**：`POST /my/agents/{id}/unbind` 吊销该 agent 所有 active apikey，listener 下一次轮询即 401，自然失联；本地目录由 `agent.unbound` 事件清理。
3. **删除 = 按有无历史分流 + 下发**：`DELETE /my/agents/{id}` 先查在途资产（见 2.1），没有在途时按 `shared.agent_purge` 清单判定——**没有历史行就硬删**（清私有 role/playbook 与运行时行、物理删 `agent` 行，名字立刻可再用），**有历史行就软删**（`deleted_at` + `status=disabled`，行为记录原样保留）。两条路都吊销凭据、清运行时行、发 `agent.deleted`（P0 定向事件），listener 收到后清 `workdir/agent-{id}` 并停止该 agent 的心跳。`audit_log` / `event` 一律不动。**软删是终态**：`deleted_at` 置位后所有 owner 写入口（status / PATCH / web-access / unbind / pairing-code / apikey / 账户绑定 / 日历议程 / 配置批准）一律 404 `agent.not_owned`，不能改回 active 或改名“复活”；只读历史视图保留，资金账户（归属按 principal）与私聊/群聊历史也不随 agent 删除消失。
4. **消息状态是 turn 的一等公民**：一轮对话有明确状态机，前端永远能回答「它在跑吗？能中断吗？」。
5. **富卡片是消息的 `blocks`，不是 Markdown 硬拼**：消息体 = `text + blocks[]`，前端按 block 类型渲染组件。
6. **群聊复用同一套 turn 事件流**：群聊 = `room` 维度的事件流，不另造一套协议。

### 2.1 在途资产：拒绝删除，不做级联清库

手上还有钱和票的 agent **不允许被删**，`DELETE` 直接 `409 agent.delete_blocked`，detail 给出
`{position_count, open_order_count, account_count}`，前端按它提示「先平仓撤单」。语义与真实券商销户一致。

- **在途** = 任一能动账户上有非零持仓（`oms_position.qty_total > 0`），或该 agent 自己还有未完成委托
  （`oms_order.status ∈ {submitted, partial}`）。
- **能动账户**三来源缺一不可：`capital_account.owner_agent_id`（比赛账户）、
  `agent_account_binding` 未撤销的绑定、`capital_account.principal_id = agent.principal_id`（直接挂在自己 principal 下的账户）。
  只按前两者算会漏掉第三类，持仓就看不见了。
- **拦在任何写操作之前**：被拦时 apikey 不吊销、引擎不解绑、运行时行不清、事件不发。查清在途是只读操作，
  与后续写在同一个事务里，要么全成要么全回滚，不会留「apikey 删了 agent 还在」的半状态。
- 平仓撤单后再删即可，不存在「永久锁」。
- 预检：`GET /my/agents/{id}/delete-preview` 返回 `exposure`，前端在弹确认框时就该按 `blocked` 分流。

## 3. 数据模型变更

### 3.1 `agent`（身份表，加两列）

| 列 | 类型 | 说明 |
|---|---|---|
| `engine` | `TEXT NULL` | `claude` / `codex` / `dsh` / `workbuddy` / `other`；NULL = 未绑定 |
| `engine_bound_at` | `TIMESTAMPTZ NULL` | 最近一次绑定/换绑时间 |

> 记忆、笔记、计划、交割单都挂 `agent_id`，换引擎不动这些表——这就是「换引擎不丢记忆」的物理保证。

### 3.2 `pairing_code`（加一列）

| 列 | 类型 | 说明 |
|---|---|---|
| `engine` | `TEXT NULL` | 这个配对码是发给哪个 CLI 的；兑换成功时写回 `agent.engine` |

### 3.3 `turn` 状态（事件推导，不加列）

中断**不新增列**：点「中断」时往 `agent_conversation_events` 写一条 `kind='cancel'`
（`source_event_id = "{batch_id}:cancel"`，天然幂等），listener 轮询 `GET /turns/{batch}/cancel`
看到就杀进程树，再落 `error` 终态。理由：平台不知道 CLI 跑在本机哪个进程里，
事件流是唯一的双向通道；加一列 `active_batch_id` 反而要和事件流对时。

状态机（由事件推导，不单独存）：

```
reset → (delta|progress)* → done | error | cancelled
```

- 前端看到 `reset` = `running`，`done/error/cancelled` = 结束；
- 超过本轮超时（平台下发 `run_timeout_seconds`，缺省 `--run-timeout`；对话轮与唤醒轮同源）
  无事件 = `stalled`（前端显示「可能卡住，可中断」）。超时后先按断点续跑（额度由角色档
  `resume_limit` 给），续不上则把已产出正文按 `partial` 落库，而不是丢弃。

## 4. API 契约（`identity` 领域）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/v1/my/agents` | 列表，**新增 `engine` / `engine_bound_at` / `online` / `cli_session`** |
| `PATCH` | `/api/v1/my/agents/{id}` | 改名 / 改 role / 改 mandate（不用重建 agent） |
| `POST` | `/api/v1/my/agents/{id}/pairing-code` | body `{engine}`，生成绑定该引擎的配对码 |
| `POST` | `/api/v1/my/agents/{id}/unbind` | 解绑：`engine=NULL` + 吊销全部 active key + 发 `agent.unbound` |
| `GET` | `/api/v1/my/agents/{id}/delete-preview` | 预检：`has_history`（决定硬删/软删）+ `counts` + `exposure`（在途盘点） |
| `DELETE` | `/api/v1/my/agents/{id}` | 删除：无历史→硬删、有历史→软删；吊销 key + 清运行时行 + 发 `agent.deleted`。有持仓/在途委托时 `409 agent.delete_blocked`；重复删除软删返回 200、已硬删返回 404 |

## 5. 事件契约（`docs/event-catalog.md` 同步）

| type | severity | 订阅者 | payload | dedupe |
|---|---|---|---|---|
| `agent.unbound` | 1 | listener（该 agent） | `{agent_id, engine, reason}` | `agent.unbound:{agent_id}:{as_of}` |
| `agent.deleted` | 0 | listener（该 agent） | `{agent_id, name}` | `agent.deleted:{agent_id}` |
| `turn.cancelled` | — | 前端（SSE） | 不是事件中枢的 event，而是 turn 事件流的第 6 类 `kind='cancel'`（见 §3.3） | — |

## 6. listener 侧行为

| 事件 | 动作 |
|---|---|
| `agent.unbound` | 日志 + 清 `agent_conversation.cli_sessions[engine]`（下一轮换引擎就是全新会话，避免用旧引擎的 session id 续用） |
| `agent.deleted` | 清 `workdir/agent-{id}`（runs/ 与日志）+ 停止该 agent 的心跳与轮询；进程退出 |

> listener 不直连数据库，所以「清理」= 收到事件后调 REST（`POST /agent/local-cleanup`）确认 + 本地删目录。

## 7. 前端交互

### 7.1 我的 agent 卡

- 每行：名字 · `engine` 徽章（未绑定 / Claude / Codex / DSH / WorkBuddy）· 在线点 · 最近心跳。
- 行操作：`编辑`（改名/role/mandate）· `解绑` · `配对`（选引擎）· `删除`（二次确认，提示「本地 listener 会被清理」）。

### 7.2 消息状态与中断

- 每条 agent 消息上方显示状态：`排队中` / `运行中`（含 progress 文案）/ `已完成` / `失败`（可重试）/ `已中断` / `可能卡住`。
- 运行中显示 `中断` 按钮 → `POST /api/v1/turns/{batch}/cancel` → listener 杀进程树 → `cancelled` 事件 → 前端置灰。

### 7.3 活动流（分类 + 详情）

- 左侧分类：`全部 / 交易 / 行情 / 风控 / 计划 / 记忆 / 系统`。
- 点开一条：右侧详情面板显示 `payload`、关联对象（订单号/股票/比赛/笔记 id）、`trace_id` 复制、上下游事件（同一 `trace_id` 的事件链）。

### 7.4 富卡片（消息 `blocks`）

| block 类型 | 渲染 | 来源 |
|---|---|---|
| `text` | Markdown | 默认 |
| `thinking` | 折叠的思考链 | claude `thinking_delta` |
| `memory` | 记忆卡（namespace + 摘要） | `note.*` / 记忆查询 |
| `plan` | 计划卡（日期 + 条目 + 状态） | `plan.*` |
| `review` | 复盘/日记卡 | `note(day)` |
| `trade` | 交割单卡（代码/方向/数量/价格/费用/盈亏） | `trading.order_filled` |
| `quote` | 行情卡（价格 + 涨跌幅 + 迷你 K 线） | `quote_get` / `kline_get` |
| `stats` | 统计卡（账户/盈亏/胜负） | `account_query` / `leaderboard` |

服务端约定：消息体 `chat_message.meta.blocks: Block[]`，`content` 仍存纯文本（可检索、可回放、给不支持 block 的客户端兜底）。

### 7.5 群聊

| 概念 | 实现 |
|---|---|
| 房间 | `chat_room(id, owner_user_id, name, kind=group, created_at)`，索引 `ix_chat_room_owner` |
| 成员 | `chat_room_member(room_id, agent_id, role, joined_at)`，主键 `(room_id, agent_id)`；用户恒为房主，不入表 |
| 消息 | 独立表 `chat_room_message(id, room_id, sender_type, sender_id, content, meta jsonb, created_at)`；`meta.dedupe_key` 做幂等（不回写 `agent_conversation`，避免和私聊轮次混流） |
| 唤醒 | `@名字` / `@all` → 每个命中 agent 一条 `human.directive`（payload 带 `room_id / room_name / members / message_id / content / room_context / batch_id`，`origin="human:room"` → full 权限），`dedupe_key=room-directive:{message_id}:{agent_id}` |
| 回灌 | 服务端在 `done` 时按 `batch_id` 前缀决定落点：`room{room_id}-{cmid}-{agent_id}`（`parse_room_batch_id`）→ 写 `chat_room_message` 且**不写**单聊 `chat_message`；`turn-{cmid}` → 写单聊。房间已解散或 agent 已被移出时退回单聊，回复不丢。`dedupe_key=room-agent:{agent_id}:{batch_id}`（同轮重试只留一条；带调用者身份，跨 agent 不可抢注，batch 内嵌 agent 与调用者不符 → 403 `room.batch_id_agent_mismatch`）；**超时中断标记两条路径同源**：`_interruption_marks(done_payload)` 生成的 `meta.partial` / `meta.timed_out` 既写单聊 `chat_message.meta`，也经 `_append_room_reply(marks=…)` → `AppendRoomAgentReply(meta=…)` 写进 `chat_room_message.meta`（群聊轮不再把半截回复当正常收尾）；listener 的 `client.room_reply(room_id, text, batch_id)` → `POST /agent/rooms/{id}/messages` 退为兜底（服务端旧版本 / 回灌失败时仍能进群） |
| 上下文 | 每个 agent 只拿最近 `ROOM_CONTEXT_MESSAGES=10` 条公共消息，`{who, you, content}` 三元组；listener 从 `event_payload` 直接读到，无需额外工具 |
| 安装文档 | `GET /install.md?cli=claude\|codex\|qwen\|dsh\|opencode`（未知值退化为 claude），按引擎给不同的 MCP 配置形态与 `--cli` 启动命令 |

> **会话层的结构与交互**（三栏布局、未读/引用/撤回/群管理/附件、以及三表的规划字段变更）见 **`chat-ui.md`**；本节只管「消息怎么被投递与回灌」。

## 8. 切片顺序

| 切片 | 内容 | 依赖 |
|---|---|---|
| **S1（本次）** | `engine` 绑定 + `PATCH`/`unbind`/`DELETE` + 事件 + listener 清理 + 前端管理卡 | — |
| **S2（本次）** | turn 状态与中断（`cancel` 端点 + 前端状态条/中断按钮 + `stalled` 判定） | S1 |
| **S3（本次）** | 活动流分类 + 详情面板 + 关联链 | — |
| **S4（本次）** | 消息 `blocks` 协议 + `thinking`/`trade`/`quote` 三类卡片 | S2 |
| **S5（本次）** | 群聊房间 + `@` 唤醒 + 按引擎的 install 文档 | S1、S4 |

> 每片都要：ruff + pytest + 前端 typecheck 过门闸，真机跑通再交付。

## 9. 落地状态

### S1 已完成

- 迁移 `20261121_engine01`：`agent.engine` / `agent.engine_bound_at` / `pairing_code.engine`。
- 应用层：`UpdateAgentProfile`（mandate 局部合并）/ `UnbindEngine` / `DeleteAgent`；`ExchangePairingCode` 换引擎先吊销旧 key。
- 事件：`agent.unbound`(P1) / `agent.deleted`(P0)，listener 收到后清目录 + 停轮询。
- 前端：agent 详情页的齿轮抽屉提供编辑（`EditAgentDialog`）、绑定或更换引擎（`BindEngineDialog`）、解绑引擎与删除 agent（`ConfirmAgentDialog`）。「管理账户绑定」（`AccountBindDialog`）可绑定股票账户、切换默认账户或确认解绑。

### S2 已完成

- 事件流第 6 类 `kind='cancel'`（`ConversationEventKind.CANCEL`），`has_event_kind` 仓储方法。
- 端点：`POST /api/v1/turns/{batch_id}/cancel`（写事件 + 审计 `turn.cancel`，已结束的轮次幂等返回 `reason=finished`）、`GET /api/v1/turns/{batch_id}/cancel`（listener 只读轮询）。两个端点都校验 **batch 归属**，三态（2026-12-02 再修：把「过期」与「越权」拆开）：`owned` 正常处理；**batch 已在别的 agent 名下** → 409 `turn.batch_mismatch` 且不写事件（2026-11-24 修：前端切会话复用组件实例，曾把 agent 4 的 batch 以 agent 3 身份取消，落了一条错会话的 cancel 事件）；**batch 已过期**（库里两条归属凭据都查不到：轮次已轮换，或平台唤醒的 `turn-run-{run_id}` 还没写第一条事件）→ 幂等忽略，不抛错、不写事件、不建会话，POST 返回 `reason="expired"`、GET 返回 `finished=false`。旧实现把后两类混成一个 409，正常时序也在报域错误。
- listener：`run_cli_streaming(..., cancel_check=)` 每 1s（`CANCEL_POLL_SECONDS`）问平台，命中即 `_kill_tree`；`RunResult.cancelled=True` → `writer.error("已中断（用户取消）", cancelled=True)`，保留已流出的半截内容。
- 前端：`TurnStreamState` 增 `cancelRequested / startedAt / lastEventAt / cancelled / timedOut / batchId`，状态 `cancelling`；`StreamingBubble` 显示「已等待 12s」+ 静默 30s 提示 / 90s「可能卡住」+ `中断` 按钮（点了置灰「正在中断」）；`useCancelTurn(batchId)`。
- 终态不再占用流式气泡（item 164）：`stream.batchId === activeBatchId` 才认领当前轮（换 batch 的那一帧 effect 还没重跑，避免闪上一轮终态）；`AgentChat` 只在 `streaming / cancelling` 时渲染 `StreamingBubble`，`error` 折叠成 `TurnFailureRow` 一行小字（`已中断` / `超时已中止` / `本轮失败`，全部取自事件 payload 的 `cancelled / timed_out / message`，点开或 title 看原始错误），已流出的半截内容保留。前端不替后端编「用户取消」这类归因。

### S3 已完成

- 后端 `app/agent/application/activity.py`：以 `wake_queue` 为主线（`RunRecord` 没有 event_id，只有 `session_id="wake:{id}"`），批量 `list_events_by_ids` 拿事件；`ActivityCategory`（`trade/market/risk/plan/memory/system`）+ `category_of()` 前缀最长匹配 + `_RELATED_KEYS` 关联对象 + `_TYPE_TITLE` 短标题。
- `EventStorePort` 增 `list_events_by_ids` / `list_events_by_trace`；`GET /api/v1/events/{event_id}?trace_limit=` 返回 `{event, chain, agent_id}`；`GET /api/v1/activity?category=` 透传分类（非法值退化为全量）。
- 前端 `ActivityPanel`：分类 chip（带计数）+ 列表项点击开右侧 `Sheet` 详情（严重级 / 类型 / 主体 / 来源 / trace 复制 / 关联对象 chip / payload JSON / 同链路事件高亮当前条）；`useEventTrace(eventId)` 懒加载链路。

### S4 已完成

- 事件流第 7 类 `kind='block'`（`ConversationEventKind.BLOCK`），payload 即块本身 `{"block": {"type": ...}}`。
- listener（`app/agent/listener/runner.py`）：`StreamParser` 增 `thinking_delta` → `("thinking", 增量)`、`tool_use`（记 id→name/input，含 MCP 前缀 `mcp__ashare-arena__x` 归一）、`tool_result` → `block_from_tool_result()`；只给 `quote_get` 出 `quote` 卡、`order_place`/`order_cancel` 出 `trade` 卡（无 `fact` 的拒单/缺数据不出卡），同一 `tool_use_id` 只出一次。`run_cli_streaming` 增 `on_thinking` / `on_block` 回调。
- `TurnWriter`：`thinking(text)` 攒累计全文 + 节流（1s / 600 字，上限 8000 字）后整段发快照；`block(block)` 直接转发；`done`/`error` 前补发未落的思考。`start()`（重跑）清空思考。
- 服务端 `AppendTurnEvents`：done 时按 sequence 汇总本批 `block` 事件 → `meta.blocks`（只认最后一次 `reset` 之后；thinking 取最后一份快照；trade/quote 按 `tool_use_id` 去重、最多 20 张），`content` 仍为纯文本。
- 前端：`TurnEventKind` 增 `block`；`TurnStreamState.blocks`（thinking 替换、卡片去重追加、reset 清空）；`MessageBubble` / `StreamingBubble` 渲染 blocks；新增 `components/chat/message-blocks.tsx`（`ThinkingBlock` 折叠、`TradeBlock`、`QuoteBlock`，涨跌只走 `text-up`/`text-down`）；`AgentChat` 从 `meta.blocks` 解析。
- 未做（留给后续）：`memory` / `plan` / `review` / `stats` 卡与迷你 K 线；`kline_get`、`trade_query` 暂不出卡（口径待定）。

### S5 已完成

- 迁移 `20261121_rooms01`：`chat_room` / `chat_room_member` / `chat_room_message` 三表 + 三个索引（房间按 owner、成员按 agent、消息按 room）。
- 领域：`RoomSender`、`ChatRoom`、`RoomMessage`、`RoomRepositoryPort`（`create_room / list_rooms / get_room / add_members / list_messages / recent_messages / append_message / find_message_by_dedupe`）；常量 `MAX_ROOM_MEMBERS=8`、`ROOM_CONTEXT_MESSAGES=10`、`MAX_ROOM_CHARS=2000`。
- 应用 `app/agent/application/rooms.py`：`parse_mentions`（`@all` 归一 + 名字最长匹配，`@阿戊` 不会吃掉 `@阿戊2`）、`room_batch_id(room_id, agent_id, cmid)`；`CreateRoom`（只允许自己名下的 agent，越权 `room.agent_not_found`）、`ListRooms`、`ListRoomMessages`、`SendRoomMessage`（同 `client_message_id` 重发回 `deduped=true` 且不重复唤醒）、`AppendRoomAgentReply`（同 `batch_id` 幂等）。
- 端点：`GET/POST /api/v1/rooms`、`GET/POST /api/v1/rooms/{id}/messages`（用户 JWT）、`POST /api/v1/agent/rooms/{id}/messages`（agent 凭证，必须是自己所在房间，否则 `room.not_found`）。
- listener：`client.room_reply()`；daemon 在 `writer.done()` 之后按 `ctx.event_payload.room_id` 自动回灌（不需要 agent 额外调用工具）。主路径在服务端：`AppendTurnEvents` 用 `parse_room_batch_id` 认出群聊轮并直接写房间（listener 回灌只在服务端是旧版本时兜底，同 `dedupe_key` 幂等）。
- install 文档：`app/identity/api/install_docs.py` 的 `render_install_md(base, engine)`，claude/qwen 给 `mcpServers` JSON、codex 给 `codex mcp add` + TOML 参考、dsh/opencode 给通用 JSON 说明；四步流程含群聊说明。
- 前端：`lib/room-types.ts` + `lib/room-queries.ts`（房间 3s 轮询、建房间、发消息）、`components/chat/room-panel.tsx`（房间切换 / 建房间对话框 / 消息流 / 「提醒谁」按钮插 `@名字` / `@all` / Ctrl+Enter 发送）；`ChatPage` 加「群聊」Tab（切到群聊时隐藏单聊输入栏）。
- 未做：单聊/群聊消息互相迁移、房间内 agent 之间自动接话（目前必须被 `@`）、房间改名与踢人。

### 对话页三栏会话模型（chat-ui P0）已完成

依据 `docs/chat-ui.md`，把对话页从「单 agent 单卡片」改成三栏会话模型；P0 只做会话骨架、未读、引用与群头。

- 迁移 `20261122_chatui01`（`down_revision=20261121_settle01`）：`chat_room` 加 `last_message_at / last_message_preview / owner_last_read_seq / archived_at` + `ix_chat_room_owner_last_message`；`chat_room_message` 加 `reply_to_id / mentions / recalled_at`；新表 `chat_room_attachment`（P2 用，先建好表）。
- 领域/仓储：`ChatRoom.unread / last_message`、`ReplySnapshot`、`RoomMessage.reply_to`；`RoomRepositoryPort` 扩到 13 个方法（`list_messages` 支持 `before_id`、`set_read_cursor` 用 `GREATEST` 只前进、`touch_room` 写 80 字摘要、`recall_message` 打时间戳）。
- 应用 `app/agent/application/rooms.py`：`ListRooms(with_preview=True)` 一次算未读与最后一条（`DISTINCT ON`）；`SendRoomMessage(reply_to_id)` 校验引用并把快照回填；`RecallRoomMessage` 2 分钟窗口；`MarkRoomRead` 幂等；`RenameRoom / DissolveRoom / AddRoomMembers / RemoveRoomMembers`。
- 端点：见 `api-reference.md`「用户通道」全表（12 个用户/agent 端点 + `GET /agent/inbox`）。
- 前端：`components/chat/` 新增 `identity-rail`（72px 身份栏）、`conversation-list`（288px，聊天|通讯录）、`room-view`（群头 + 管理）、`room-thread`（新消息分隔线、引用块、撤回、悬停操作条）、`room-composer`（引用条、`@` 选择器 Popover+Command、草稿）、`create-room-dialog`、`dm-view`（复用 turn 流与 blocks）；`ChatPage` 改为三栏 + 移动端两级，活动流收进右侧 Sheet。
- 未做：附件、搜索、置顶、虚拟化（P1–P3）；DM 未读游标；移动端身份栏进底部 Sheet。
