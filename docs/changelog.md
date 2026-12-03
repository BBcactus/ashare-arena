---
title: 落地日志
aliases: [Changelog, 变更日志]
status: living
updated: 2026-12-04
tags: [doc/log, domain/planning]
code_anchor: []
---

# 落地日志（Changelog）

> 记录每片已落地的实现与验证，append-only。路线图与缺口见 `docs/roadmap.md`。

### ✅ 已落地：群聊轮独立会话线（断点 9 / item 426）（2026-12-04 报）

- **为什么**：room 轮的 `room_sig` 已进 `rebuild_key`，但 room 与 DM 共用 `acp:<cli>` 一条会话记录——
  交替唤醒时互相把对方判成「配置需要重建」，每次切换全量重灌 prompt 且 DM 上下文丢失；
  这就是设计文档 §2.8 断点 9 在当前代码里的真实伤害。owner 定调：session 只是执行队列，记忆跟 agent 走。
- **线路键**：`session_reuse.line_key(room_id)`（`None`/`""` → `""`，否则 `room:{id}`，判据与
  `prompt.room_context_from_payload` 一致）；`session_key` / `cli_session_key` / `cli_rebuild_key`
  三个键都接受可选 `line`，**默认线（空串）与改造前逐字节相同**，DM / 交易 / competition / 后台轮零改动。
- **daemon**：`_run_session` 开头算一次 `line`，candidate 读、CLI resume/写回、ACP candidate/写回/清空、
  续用失败清键、`session_info["key"]`、`archive_rotated_session`（含历史键 `history_key(cli_session_key(cli, line))`）
  全部带线；room 历史落 `acp:<cli>:room:{id}:history`，与 DM 历史互不影响。
- **不做 / 未做**：不做并发 lane——墙钟串行属 `docs/design/agent-concurrency.md` 阶段 2
  （TaskGroup + claim 按 origin 过滤 + 心跳 <90s 证明），需要单独风险预算；本片只消除会话互相重建。
  `agent.unbound` 仍只清默认线；`/new` / `/resume` / 历史列表只操作默认线（已在 agent-listener §13.8 记录）。
- **改动落点**：`backend/app/agent/listener/acp/session_reuse.py`（`line_key` + 三键 `line` 参数）、
  `backend/app/agent/listener/daemon.py`（全部会话读写带 line、轮换归档带 line）、
  `backend/tests/test_acp_session_reuse.py`（纯函数 3 条 + room/DM 隔离 3 条）、
  `backend/tests/test_acp_sessions.py`（room 历史隔离 1 条）、
  `docs/design/agent-room-event-hub.md`（§2.8 / §3.3 / §5.1）、
  `docs/design/agent-concurrency.md`（§3.2 / 阶段 3）、`docs/agent-listener.md`（§13.8 键表）。
- **验证**：`ruff check` 改动文件全绿；`mypy` 改动源文件与 HEAD 基线逐条比对零新增（存量 90 条未动）；
  `pytest tests/test_acp_session_reuse.py tests/test_acp_sessions.py tests/test_acp_session_rotation.py
  tests/test_prompt_room.py tests/test_prompt_rebuild_key.py tests/test_listener.py tests/test_listener_concurrency.py`
  210 passed；`python scripts/check_docs.py` 0 error 0 warning；changelog 单调门禁通过。

### ✅ 已落地：飞书接入 S4 通知派生飞书行（2026-12-04 报）

- **为什么**：S3 的 dispatcher 只消费 `agent.reply` 的卡片行，S1 的账本里也只有 `notification` 记账行——
  通知（7 类白名单）能落站内信却出不了门。本片把「通知」接到同一条出站账本上：站内信照旧同事务同步写，
  外部推送另派生一行 `consumer_kind=feishu` 交给 dispatcher 异步发，不占事件发布事务（设计 §4.8）。
- **通知派生路径**：`dispatch_on_event` → `notify_owner` / `notify_operators` 写站内信 → `_record_notification_deliveries`
  在 savepoint 外一次 `add_deliveries`：①每封站内信一行 `consumer_kind=notification, status=acked,
  external_ref=notification.id`（记账「已写过」，dispatcher 不处理）；②同一收件人查
  `channel_binding(external_type=user, target_kind=user, notify=true, enabled=true, direction 含出站)`，命中则为
  `open_id` 写一行 `consumer_kind=feishu, status=delivered, payload={receive_id_type:"open_id", title, body}`。
  同一批里同一 `open_id` 去重（owner 兼任运营者时一条事件只推一次）；绑定查询失败只丢外部行，
  已写好的站内信账本行照常落。
- **绑定查询**：`ChannelPort.notification_binding(*, channel, user_id)` + `SqlChannelRepository` 实现，
  `target_id` 按 `str(uuid)` 比较；`notify=false` / `enabled=false` / direction 只入站在 SQL 层就被排除，
  与 `outbound_binding` 共用 `ux_channel_binding_active_outbound` 的单选激活约束（至多一条）。
- **feishu 通知文本分支**：`FeishuReplySender` 先认 `payload.card`（回复，卡片+降级），没有 card 但有
  `title`/`body` 时拼 `标题\n\n正文` 发 `msg_type=text`（`receive_id_type` 默认 `open_id`）；
  两者都没有才回 failure，不发空消息。发送失败回 failure，退避/死信复用 dispatcher 现有机制。
  回复与通知仍是同一个 `feishu` handler，不新增 consumer_kind、不动绑定模型与入站。
- **不做 / 未验证**：不扩大通知白名单（仍 7 类），「agent 回复」继续走 `agent.reply` 独立路径；
  真实飞书联调未做（本片只用假适配器验证派生、文本拼装与失败重试）。
- **改动落点**：`notification/application/dispatch.py`（派生 + `_channel_repo_factory` 测试注入口）、
  `notification/domain/ports.py`、`notification/infrastructure/channel_repository.py`、
  `notification/infrastructure/feishu_outbound.py`（`notification_text` + 分支）、
  `tests/test_event_delivery.py`（命中/未命中/notify=false/查询失败/同 open_id 去重/SQL 条件 6 条）、
  `tests/test_feishu_outbound.py`（通知文本成功/失败/未知载荷 3 条）、`docs/event-catalog.md`。
- **验证**：`ruff check` 改动文件全绿；`mypy` 改动源文件零新增（既有存量错误未动）；
  `pytest tests/test_event_delivery.py tests/test_feishu_outbound.py` 36 passed, 1 skipped（skip 为真库幂等用例）；
  `python scripts/check_docs.py` 0 error 0 warning。

### ✅ 已落地：飞书接入 S3 出站回写（dispatcher + 折叠卡片档2）（2026-12-04 报）

- **为什么**：S1 已把 `agent.reply` 写进 `event_delivery`（`consumer_kind=feishu`），S2 已建好
  `channel_binding`，但**没有进程去真正发出这些行**。本片补上出站那一段：dispatcher 轮询认领账本行 →
  调飞书发消息 → 写回执并退避重试。边界照设计 §4：外部 HTTP **只在 dispatcher**，事件 hook 只写 DB；
  dispatcher 反过来只改 `event_delivery` 回执列，不碰业务表。
- **账本队列下沉到 shared**：`EventStorePort` 增 `claim_deliveries()` / `finish_delivery()`，
  `SqlEventStore` 用与 `claim_wakes` 同一套 `FOR UPDATE SKIP LOCKED` + `ORDER BY id LIMIT n` 范式实现
  （认领即提交、租约 60s、`attempts+1`；回执更新带 `WHERE status='claimed'` 租约栅栏，重复认领时旧持有者写不进去）。
  dispatcher 本身放 `notification/application/outbound.py`，handler 按 `consumer_kind` 注册，
  飞书实现在 `notification/infrastructure/feishu_outbound.py`（import 即注册）。
- **退避与死信**：`5s/30s/2min/10min/30min`（`domain/delivery.py::RETRY_DELAYS_SECONDS`），
  `attempts >= max_attempts(5)` 时 `status=failed, outcome=expired, next_attempt_at=NULL`；
  `skipped`（闸门未过）是旁路终态。每次出站落 `channel.outbound` 审计（成功/失败/降级/耗尽）。
- **折叠卡片档2**：`msg_type=interactive`，card 2.0；最终回复 markdown 展开，思考/工具两个
  `collapsible_panel` 默认收起，分别只放 500 字摘要与 20 条工具摘要（全文只在控制台）。
  卡片载荷在 planner 里快照成 `payload.card`，dispatcher 只做纯拼装，不再读业务表。
- **reply_mode 闸门**：`mirror` 全回 / `mention_only` 仅在 `payload.mentions` 非空时回 / `off` 不回；
  未过的行写 `status=skipped` + `gate`（`binding_off` / `mention_only` / `binding_disabled`），不发 HTTP。
  `channel_binding` 领域模型补 `reply_mode` / `notify`，并新增 `ChannelPort.outbound_binding()` 按 target 查激活出站绑定。
- **凭证与降级**：`FeishuClient` 用 `app_id/app_secret` 换 `tenant_access_token`（进程内缓存，
  提前 300s 刷新），`im/v1/messages` 发送；卡片被飞书 schema 拒（400/422 或 230xxx）时降级纯文本只发最终回复，
  记 `degraded` 审计，不丢整条回复；token/权限/频控错误不降级，按失败退避。
- **改动落点**：新建 `notification/{domain/delivery.py, application/outbound.py,
  infrastructure/feishu_outbound.py}`；`notification/domain/{channels,ports}.py`；
  `notification/application/channels.py`（feishu 行 + 绑定查询容错，查询失败只丢外部行、内部行照常记账）；
  `notification/infrastructure/channel_repository.py`；`shared/events/domain/{models,ports}.py`；
  `shared/events/infrastructure/sql_store.py`；`core/config.py`（`feishu_api_base`、调度间隔/批量）；
  `main.py`（凭证齐全才挂 `delivery-dispatch`，默认 3s/50 条）；`shared/audit/actions.py` 新增
  `channel.outbound` 中文名；测试 `tests/test_feishu_outbound.py` 18 条。
- **范围外两处（本片必须动，原因记录在此）**：`tests/test_migrations.py` 与
  `tests/test_migrations_execution_chain.py` 的「单头」断言仍停在 S1 的 `20261268_event_delivery`，
  S2 加了 `20261269_channel_binding` 后基线一直红；本片要让 `pytest` 全绿，把期望头改成
  `20261269_channel_binding` 并补一条 `20261269 → 20261268` 的父链断言，未改任何迁移文件。
- **不做 / 未验证**：通知事件派生飞书行（S4）；真实飞书联调（本片只用假适配器验证拼装、token 缓存、
  降级与重试状态机）；card 2.0 / `collapsible_panel` 的准确 schema 以飞书文档为准，上线前需一次真机发送验证。
- **验证**：`ruff check` 全绿；`mypy` 改动文件零新增（既有存量错误未动）；
  `pytest tests/test_feishu_outbound.py` 18 passed，`tests/test_event_delivery.py tests/test_notifications.py
  tests/test_feishu_inbound.py tests/test_labels_inventory.py` 74 passed；`python scripts/check_docs.py` 0 error 0 warning。

### ✅ 已落地：飞书接入 S2 入站适配器（origin=feishu 复用 human.directive）（2026-12-04 报）

- **为什么**：飞书用户要能在私聊/群聊里直接给平台 agent 发指令，但**不能新开一条投递链路**
  ——指令只有一条事实路径（`chat_message` + `human.directive`），否则会出现「同一条指令两条审计、
  两种权限」。所以入站只做协议层（验签/解密/归一化）与判定（身份/绑定/归属），投递原样复用
  `SendDirective` / `SendRoomMessage`，只把 `origin` 从 `human:*` 换成 `feishu:{open_id}`。
- **SDK vs 手写验签（结论：手写）**：飞书 v2.0 事件订阅协议只有两段稳定公开的算法——
  验签 `sha256(timestamp + nonce + encrypt_key + raw_body)`（与 lark-oapi
  `EventDispatcherHandler._verify_signature` 同一段拼接、无分隔符），解密 `key=sha256(encrypt_key)` +
  AES-256-CBC + `iv=密文前 16 字节` + PKCS#7。合计约 40 行、可完全单测；引 lark-oapi 会连带
  requests/websockets 一整条依赖树，而本仓只需要「收事件」这一侧（出站是 S3）。落地为
  `notification/infrastructure/feishu_callback.py`，只新增依赖 `cryptography`（pyproject 显式声明）。
- **入站五步**（`channel_routes.py` → `HandleFeishuInbound`）：①原文验签 + 可选解密 +
  `type=url_verification` 回 challenge（不落库）②`im.message.receive_v1` 归一化：`@_user_N`
  换回 `@名字`、`@_all` 记 `is_all_mention`，bot/非文本/空文本回 200 ignored ③身份映射
  `channel_identity.open_id → user_account`，未映射或 `trusted=false` → 403 ④绑定
  `channel_binding(chat_id)` → agent/room，并**二次校验绑定 owner == 目标 owner**（防串号），
  未绑定 → 403（绝不回落到 owner）⑤按「私聊/群聊」分叉调用例，回 `{status, message_id, deduped,
  woken_agents}`。幂等：`client_message_id = feishu:{message_id}`，同一条飞书消息重投不产生第二条消息。
- **群聊 @ 的结构化映射**（设计 §3.4）：飞书给的是 open_id，先经 `channel_identity` 换成平台用户，
  再取「该用户拥有且在本房间」的 agent，作为 `target_agent_ids` 传给 `SendRoomMessage`；
  `@all` 只有 `binding.metadata.allow_all_mention=true` 才展开，否则落空（不唤醒）；
  无 @ 时不传 `target_agent_ids`，保持 digest / 不唤醒的老语义。
- **安全边界**：`shared/events/domain/models.py` 的 `_FULL_ORIGIN_PREFIXES` 加 `feishu:`；
  唯一构造点是 `notification/domain/channels.py::feishu_origin()`，`tests/test_feishu_inbound.py`
  用字面量扫描兜住「`app/` 下除四个通道文件外不许出现 `feishu_origin(` 或手拼 `f"feishu:`」。
  审计保留 origin 原文。
- **改动落点**：`notification/{domain/channels.py, application/feishu_inbound.py,
  infrastructure/{models,channel_repository,feishu_callback}.py, api/channel_routes.py}`；
  `agent/application/chat.py`（`SendDirective` 加可选 `origin`/`event_meta` + `checked_origin()` 共用校验）、
  `agent/application/rooms.py`（`SendRoomMessage` 加 `target_agent_ids`/`origin`/`event_meta`，
  `_resolve_targets()` 抽成纯函数）；`shared/events/domain/models.py`；`core/config.py`（`FEISHU_*` 五项）；
  `main.py` 挂路由；迁移 `20261269_channel_binding`（`channel_binding` / `channel_identity`）；
  `shared/audit/actions.py` 三个 action 中文名。
- **范围外的两处（本片必须动，原因记录在此）**：①`tests/test_schema.py` 补登记
  `event_delivery`（S1 遗漏，基线已红）与两张新表；②`frontend/src/lib/event-catalog.ts` 补
  `agent.reply` 条目（S1 只加了后端 catalog，前端目录一致性门禁 `test_frontend_event_catalog_matches_backend`
  一直红）。两处都是既有红门禁，不补则本片门禁无法全绿。
- **不做**：出站回写（S3）、通知通道（S4）、附件/富文本/线程/撤回（Phase 2）、管理后台绑定配置页。
- **验证**：见下方门禁输出（ruff / mypy 新文件零新增 / `pytest tests/test_feishu_inbound.py`
  21 条 + 相邻用例 / `check_docs.py`）。

### ✅ 已落地：事件中心 P1 未投递原因重算（不落表）（2026-12-03 报）

- **为什么**：P0 的投递矩阵对「没叫醒」只会写「无投递记录」，把四种静态过滤原因
  （未订阅 / 定向排除 / 级别上限 / 赛内收敛）和「压根没订阅这类事件」混成一片。这四类
  是**按当前订阅随时可重算**的，落表会让 `subscription_skip` 按「事件 × 每个不匹配 agent」
  膨胀，所以选择不落表、详情页重算，规则只复用 `matching.py` 一份。
- **重算范围（最终定义）**：候选 = ①当前 `on` **类型级**覆盖事件类型的 agent
  （`subscription_covers`，抹掉 where / max_severity）∪ ②该事件有唤醒项或
  `subscription_skip` 记录的 agent。完全没订阅相关类型的 agent **不列**——否则一条
  `market.limit_up` 会把全平台 agent 拖进矩阵，而「没订阅这类事件」对管理员没有信息量。
  因此 `unsubscribed` 只展示两种有意义的行：订了类型但 `where` 不匹配；历史有投递/跳过、
  当前已退订（历史行不能凭空消失）。
- **业务判断下沉 domain**：`domain/admin.py` 新增 `is_delivery_candidate()`（复用
  `subscription_covers`）、`delivery_gate_reason()`（与发布同序：未订阅/定向/级别结论先于
  赛内收敛，策略已删则退回落表原因）、`GATE_SCOPED_OUT`；
  应用层 `GetAdminEventDelivery` 只编排：候选集合、唤醒/跳过历史并集、批量补目录/运行/产出。
- **赛内收敛复用发布侧**：`publish.py` 的 `_scoped_agent_ids` 提为公开
  `scoped_agent_ids(event, audience)`，`SKIP_SCOPED_OUT` 改引用 domain 常量，避免两份词表；
  路由给用例注入 `SqlAccountAudience`，未装配受众时与发布侧同口径退化为广播（宁可不报原因，
  不凭空说被排除）。
- **命中列口径**：`matched.covered` 从「有命中结论」改为「类型级候选」，
  `pattern` 仍用 `matched_pattern`；where / 级别 / 定向 / 收敛一律进 `gate.reason`，
  前端现有渲染（`GateCell` + `GATE_REASON_LABEL`）无需改动即显示四种中文原因。
- **不做**：不改表、不改 `event_delivery`、不动 owner 侧（仍不披露 `scoped_out`）。
- **验证**：
  - `pytest tests/test_admin_events.py -q` → 36 passed（新增 4 条：未订阅/级别/定向、
    agent 事件收敛、账户事件收敛含未装配受众退化、退订后历史行仍可见）。
  - `pytest tests/test_admin_events.py tests/test_event_audience.py tests/test_event_hub.py
    tests/test_admin_event_subscriptions.py tests/test_my_agent_workspace.py
    tests/test_event_delivery.py -q` → 136 passed, 1 skipped。
  - `ruff check` 改动文件 + 测试 → All checks passed；`mypy` 改动文件仅剩未触碰行的存量告警。
  - 前端：`npm run typecheck` 通过；`npm test` 324 pass / 0 fail；`npm run lint` 退出 0
    （存量 13 处，新增 0）；`npm run build` 通过（2,590.21 kB，9.97s）。
  - `python scripts/check_docs.py` → 0 error(s), 0 warning(s)。

### ✅ 已落地：事件中心闭环视图 P0（不改表）（2026-12-03 报）

- **痛点**：事件详情停在队列——只看得到 `#<uuid>` 和 `queued`，看不到「这条事件投给了谁、
  谁被叫醒、醒来干了啥、为什么没投」；徽章把「预算拦 / 静默 / 冷却 / 死信」揉成「失/待」；
  空态写「没有 agent 订阅这条事件」把三种完全不同的情况混成一句撒谎。设计见
  `docs/design/event-hub-layered-closed-loop.md` §4 / §6（P0 五子项）。
- **P0.1 聚合用例**：`GetAdminEventDelivery`（`shared/events/application/admin.py`）+
  `GET /api/v1/admin/events/{event_id}/delivery?limit=50`。已投递行来自 `list_wakes_for_event`；
  闸门来自 `subscription_skip`；`wake → run` 走 `session_id="wake:{id}"` 跳
  `get_run_by_session`（新增批量 `list_runs_by_session_ids`，避免 N+1）；产出按该轮时间窗
  近似归属（新增 `list_agent_outputs`，跨域用 `table()` 投影 note/plan/agenda，不 import 对方 ORM）；
  事件级回执读 `news_batch_event`（新增 `receipts_for_event`）。宿命：`list_policies()` 全量
  重算候选，`matched.source` 恒为 `current_policy`，UI 列头写明「按当前订阅重算」。
- **P0.2 详情三段式**：`AdminEventsPage.tsx` 的 EventDetail 改成「事实 / 投递 / 处理」：
  每个候选 agent 一行（名字 + owner / 命中 pattern / 闸门 code + 秒数 / 投递状态 + 重试 /
  结果与耗时），底部处理段只列有回执或有产出的 agent，产出措辞「该轮时间窗内」。
- **P0.3 徽章与空态**：`delivery_summary` 拆出 `skipped` 桶（`DELIVERY_KEYS` 新增），
  `delivered` 语义收敛为「已收尾（done/coalesced）」；列表徽章改「已收尾 / 跳过 / 死信」；
  空态改「这条事件没有叫醒任何 agent」+「看谁订阅了这个类型」按钮。
- **P0.4 从动态回到事件**：agent 动态展开行的「触发 <事件类型>」改成按钮，点开闭环抽屉
  （事件事实 + payload + 同 trace 链路，走 agent 通道 `/events/{id}`，owner 只读自己 agent）。
- **P0.5 未叫醒并入动态流**：`AgentActionPort.page_skips` 读 `subscription_skip`（只取最近 20 条，
  只在前端第一页带），`ListAgentActions` 的 fact 增 `skips`；前端合流成一行两态
  「未叫醒 · 原因」，已醒过的事件不再出该行，档位过滤对 skip 同样生效。
- **状态词表单点**：新增 `frontend/src/lib/wake-labels.ts`（闸门原因 + 投递桶，中文只此一份），
  `subscription-detail.tsx` 删掉自己那套 `SKIP_REASON` 改用 `gateReasonLabel`；后端
  `matching.py` 增 `matched_pattern()` 供命中列复用同一套通配匹配。
- **诚实边界（写进 UI）**：未订阅 / 定向排除 / 超出级别上限 / 赛内收敛这四类发布时**不落表**，
  P0 只能在投递表里标「无投递记录」并计入 `summary.no_wake`，不假装知道原因；
  产出的时间窗归属是近似（`summary.no_wake` / 回执同样可能缺）。
- **不做**：不改表、不建表、不加事件类型、不碰 `event_delivery`（P1）；owner 侧仍不披露
  `scoped_out`（两级接口各自取值，不复用 DTO）。
- **验证**：`pytest tests/test_admin_events.py tests/test_admin_event_subscriptions.py
  tests/test_event_hub.py tests/test_my_agent_workspace.py` 107 passed；ruff 改动文件全绿；
  mypy 新代码零新增告警（存量 `rowcount` / `activity.py` 等不动）；前端 `typecheck` +
  `node --test`（324 passed，新增 2 条 skip 合流用例）+ `lint`（新增 0）+ `build` 全绿；
  `check_docs.py` 0 error 0 warning。

### ✅ 已落地：event_delivery 投递账本 + agent.reply 回复事件（S1）（2026-12-03 报）

- **为什么**：事件驱动通道（控制台/飞书）缺一张「谁收到了、走到哪一态」的事实表；
  单聊 agent 回复此前完全不产事件，外部通道只能拿 `room.mention` 当源，群里 @ 三人就会
  推三条重复消息。设计见 `docs/design/event-driven-channels-feishu.md` §4.1–§4.4 / §6 S1。
- **迁移 `20261268_event_delivery`**：建 `event_delivery`（22 列 + 唯一键
  `(event_id, consumer_kind, consumer_id, mode)` + 三个索引），down_revision 接
  `20261267_mention_subscription`。只建文件，不在共享库跑 upgrade。
- **事件中枢**：`EventStorePort.add_deliveries(items)`；SQL 实现批量
  `INSERT ... ON CONFLICT DO NOTHING`，内部通道写终态 `acked` 并补
  `consumed_at/acked_at`，返回新插入行数（重放幂等）。
- **新事件 `agent.reply`**（P2，`origin=agent:{id}`，`dedupe_key=reply:{agent_id}:{batch_id}`）：
  `AppendTurnEvents` 物化单聊 `chat_message` / 群聊 `chat_room_message` 后，同事务
  （`commit=False`）、`wake_agents=False` 发布；payload 带截断正文（16k）、
  `thinking_summary`（首尾约 500 字）与 `tool_summary`（`{name,status,count}`），
  空正文不物化也不发。`_append_room_reply` 一并返回 `room_name` 供载荷使用。
- **投递规划**：新增 `notification/application/channels.py` 的 `PlanChannelDeliveries`，
  `register_event_hook` 注册，只认 `agent.reply`——单聊有 owner 写 `user` 行，群聊写 `room` 行，
  均 `status=acked`、`external_ref` 指回控制台消息 id；显式忽略 `room.message` / `room.mention`。
  平台公共 agent（无 owner）不写 user 行。
- **通知补账本**：`dispatch_on_event` 写完站内信后补
  `event_delivery(consumer_kind=notification, status=acked, external_ref=notification.id)`；
  写账本放在 savepoint 外，失败只告警，不回滚站内信。
- **不做**：飞书入站/出站 dispatcher、`channel_binding` / `channel_identity` 迁移、
  通知派生飞书行（S2/S3）。
- **验证**：见本片提交说明（ruff / mypy / pytest / `check_docs.py` / `alembic heads`）。

### ✅ 已落地：存量 agent 补订 room.mention（2026-12-03 报）

- **痛点**：`room.mention` 是 P0，靠 `DEFAULT_SUBSCRIPTIONS`（按 `EVENT_SEVERITY == 0`
  动态收集）只让**新注册** agent 自动订；存量 agent 的 `wake_policy."on"` 在注册时固化，
  不含这条——群里被 @ 时事件照常落库，agent 却不会被叫醒，owner 实测 alpha@beta 卡在这。
- **迁移 `20261267_mention_subscription`**：只对 `wake_policy` 做
  `"on" || '["room.mention"]'::jsonb`（`@>` 判重，只加不覆盖，不动存量已有订阅）；
  downgrade 反向 `- 'room.mention'`。不建表、不加列、不改 `DEFAULT_SUBSCRIPTIONS`。
- **验证**：`alembic heads` 单头 `20261267_mention_subscription`；迁移链契约测试与
  `test_room_mention.py` 绿；`check_docs.py` / `check_changelog_monotonic` 绿。
- **剩余**：共享开发库需自行 `alembic upgrade head` 后生效，存量 agent 才会开始被 @ 唤醒。

### ✅ 已落地：agent 回复产事件 + 群聊 @ 定向投递（room.message / room.mention）（2026-12-03 报）

- **痛点**：owner 实测「alpha 在群里 @beta 只落一条文本，beta 的事件流里什么都没有」——
  `AppendRoomAgentReply` 写完 `chat_room_message` 就结束，agent 这条生产者链路对事件中枢
  是断的（`docs/design/agent-room-event-hub.md` §2.8 断点 1/2）。
- **新增两个事件类型**（`catalog.py` 三张表都登记）：`room.mention`（P0，定向）、
  `room.message`（P1，只落库）。`origin=agent:{发送者}`，`subject_type=room`。
- **回复产事件**：`AppendRoomAgentReply` 落消息后解析正文里的 `@房内成员`（`@all` 也走这里，
  但发送者自己剔除）。
  - `@` 到了 → 每人一条 `room.mention`，payload 带 `target_agent_id/room_id/message_id/
    from_agent_id/to_agent_ids/content/batch_id`；`batch_id` 解析回来就是「(房间, 被 @ 者)」，
    对方回帖直接落同一房间。
  - 没 `@` → 一条 `room.message`，发布时 `wake_agents=False`：只落库，不广播叫醒全房
    （全广播的成本论证见设计文档 §6 开放问题 1）。
  - listener 的兜底重投（同 `batch_id` 第二次回灌）命中 dedupe 后**不重复产事件**。
- **主动 @ 通道**：`event_create` 增加 `room_id` + `content`，走新的 `CreateRoomMention`
  （`POST /api/v1/events/self-trigger` 同一个端点分派），在房间里留下那条消息并定向投递；
  这条通道不占 `agent.self_trigger` 每天 3 条的自激额度，改按社交配额。
- **自激防护**：`is_reflow`（同 agent 60 秒回灌）不动；新增 `settings.room_mentions_per_hour`
  （默认 20，0 = 不限）按「每 agent 每房间每小时」计数，为此 `EventStorePort.count_events`
  增加 `room_id` 过滤（`payload.room_id` 文本比较）。回复路径撞配额**只落库不投递**
  （回执里 `mention_skipped`），主动 `event_create` 撞配额回 429
  `room.mention_quota_exceeded`（先查配额再落库，不留半截消息）。
- **装配**：`rooms_routes.append_room_agent_reply` 与 `turns.AppendTurnEvents` 都注入
  `PublishEvent(SqlEventStore)` + `SqlAgentDirectory`（`@名字` 解析用 `AgentDirectoryPort`
  的只读批量投影，不 import identity ORM）；`AppendRoomAgentReply` 的 `events`/`directory`
  是可选参数，不传时行为与改动前逐字一致（老调用点与单测不用改）。
- **验证**：`tests/test_room_mention.py` 13 例——含真 `PublishEvent` + 订阅的定向投递
  （只唤醒被 @ 的 beta，发送者被 `targeted_away` 挡掉）、配额撞满、滑窗过期、按房间隔离、
  dedupe 不双投；`pytest` 全绿，`ruff` 干净，`check_docs.py` 0 error。
- **未做（下一片）**：`event_delivery` 五态回执、noop 通道（S2）、`room_system_prompt` /
  独立 session（S4）、前端改动；存量 agent 的 `wake_policy` 不会自动补订新 P0
  `room.mention`（本片不带迁移），需 owner 补订阅或后续统一回填。

### ✅ 已落地：第 4 轮修复（尝试账本取时 / 快照事务守卫 / margin 单位缺口 / next_run 对齐 / edge 配置语义）（2026-12-03 报）

- **周更尝试账本按同一次尝试去重（P2-1）**：`tick` 的内存账本记 `moment`、`_record_start`
  另取 `now_cn()` 写 `task_run.started_at`，两次取时相差微秒级，`_ensure_week_history`
  按精确时间戳去重失效，降级窗口内同一次尝试计两次（退避少算一档）。现在把同一个
  `started_at` 贯穿 `_record_start`（`tick` / `run_now` 都显式传入），内存账本与
  `task_run.started_at` 在生产路径里完全相等；`_merge_attempt_times` 以该时刻作为
  唯一 attempt key 做**精确等值配对**（不再按 ±1s 容忍：两次真实尝试即使只隔 500ms
  也各计一次，避免并成一次后少算退避档位、多放行每日上限）；DB 同刻多条真实尝试
  仍保留条数。
- **板块成分快照纳入事务守卫**：成员 chunk 之后、`snapshot_sector_members` 之前补一次
  事务身份校验，快照段（batch upsert / 明细 DELETE / 明细 INSERT）每步写前写后同样校验；
  兄弟协程在快照前回滚时不再把快照单独写进新事务。删除不可达的 `transaction is None`
  死防御：入口不要求已有事务，进入函数前已回滚不再拒绝（DELETE 会 autobegin 新事务），
  安全依赖写串行；入口已有事务时仍按身份校验 DELETE 期间是否被回滚。
- **margin 单位守卫拒收不再冒充全源失败**：`market_data_gap.error_type` 新增
  `unit_mismatch`，`classify_error` 识别单位守卫文案；数据健康 / 数据新鲜度对它判
  `warn`（原 `all_sources_failed` 会判 `fail`），测试同步覆盖分类与严重度。
- **`next_run` 与 gate 在 `at` 前手动尝试时一致**：周更任务今天 `at` 未过且是交易日时，
  展示值取 `max(退避到点, 今天 at)`；否则显示退避到点（`scheduler.tick` 在 `at` 前不放行）。
- **edge 配置语义显式化**：`null` = 回落默认钉子、`[]` = 关闭该域名钉子（走正常 DNS，
  恢复旧能力）；`configure` 清空 `_state` / `_state_ip` 探活缓存；自定义钉子全部探不通时
  先回落 `DEFAULT_PINS` 同域名的边缘，再试 DoH 候选、最后走 DNS。
- **文档与测试清理**：kline 回补文案从 `ON CONFLICT DO NOTHING` 改为实际的
  `DO UPDATE SET amount ... WHERE amount IS NULL`（`docs/data-bootstrap.md`、
  `scripts/bootstrap_history.py`）；`rejected_dates` detail 的适用前提写清（只在任务返回
  fact 时可达）；`test_sector_members_db` 清理探针时补删两张快照表；新增 chunk 间
  `commit` / `session.close()` 的守卫用例（预期：抛错止损，后续 chunk 与快照都不写）。
- **`--refresh-current` CLI 已移除**：`bootstrap_history` 不再暴露该开关（收盘后走快照
  分支时静默无效），回补一律用默认 `--force`；上一轮条目保留原文，移除记录见本条。
- 测试：`test_scheduler.py`（精确 attempt key 去重、相隔 500ms 的两次尝试仍计两次、
  tick/run_now 同一 started_at、at 前手动尝试的
  next_run）、`test_gap_domain.py` + `test_data_freshness.py` + `test_margin_gap_alert.py`
  （unit_mismatch）、`test_sector_upsert_dedupe.py`（chunk 间 commit/close、快照守卫）、
  `test_sector_members_db.py`（快照清理）、`test_edge_pins.py`（null/[] 语义、缓存清理、
  默认钉子回落）。未 commit / push / PR；无迁移、无部署配置改动。

### ✅ 已落地：剩余可优化项第 2 轮（weekly 多键 / 事务守卫 / margin T+1 / next_run / upsert 去重 / 空成分保护）（2026-12-03 报）

- **weekly 结果按 job 取键**：`run_sync(["members"])` 会额外返回辅助键
  `sector-local-history`，旧实现要求「结果恰好单键」，多键时把 members 的
  `fact=None + gap` 洗成成功、写 `_week_done` 锁死整周。`_payload_of(result, name)`
  优先取同名 payload（含 `sprint-pool`→`sprint`、`seal:10:00`→`seal` 别名回退），
  多键且无匹配时按「任一失败即未完成」保守判定；辅助键失败不阻塞周更。
  本轮补强：内存尝试账本只并**当天**条目、按时间戳与 DB 去重（DB 同刻多条仍保留条数），
  避免跨天累积把周一失败算进周二；`_ensure_history` 两键恢复路径补直接用例。
- **板块成分写入的事务守卫**：共享 `AsyncSession` 上先删后插，若兄弟协程中途 `rollback`，
  后续 `execute` 会 autobegin 新事务，`in_transaction()` 恒为 True——旧守卫在真 session
  上是死代码。改为在 DELETE 后捕获 `get_transaction()` 身份，每个 chunk 写前/写后比较身份
  （变更即抛 `RuntimeError`，后续 chunk 不写）。真库用例用真实 `rollback()+begin()`
  模拟 chunk 间回滚，证明守卫可达且第 2 个 chunk 未被写入；mock 用例同步改成事务身份语义。
  空成分早退保护保留：上游偶发空页时不再先删光旧成员、再写 0 行。
- **margin T+1 的缺口语义**：`written_dates` 不含目标日（T+1 正常）时，不再给目标日
  凭空记缺口；整轮零写入才给目标日记一条（detail 带 `rejected_dates`）。混合场景
  （有 valid 行 + 某些日期被单位守卫拒绝）此前整条 detail 被吞掉，现在对每个被拒日期
  各记一条结构化缺口；显式 `--date` 的目标日被拒、其它日期有效时同样按被拒日期记，
  口径写入 `docs/data-bootstrap.md` §6。
- **`next_run` 展示与 gate 一致**：周更任务当天 `at` 已过且今天 0 次尝试时返回 `now`
  （下一 tick 即放行），不再显示下一交易日；与 `_weekly_can_retry` 共用同一判定。
- **upsert 冲突键去重**：三池 / 强势股池 / 板块资金流 / 板块成员在进 `_chunks` 之前按
  冲突键去重（`(code, trade_date)`、`(board_code, trade_date)`、`(board_code, code)`），
  避免同一 `INSERT ... ON CONFLICT DO UPDATE` 里重复键触发 Postgres
  `CardinalityViolationError` 导致整批 0 行。
- **`EM_EDGE_PINS` 按域名合并**：自定义钉子只覆盖声明的域名，默认表里的
  `datacenter-web` 等不被整表挤掉；某域名值为 `null` 时跳过覆盖保留默认，
  不再抛 `TypeError`。
  （注：`[]` 的语义在第 4 轮修复中改为「关闭该域名的钉子、走正常 DNS」，见本文件顶部
  「第 4 轮修复」条目；上句原本的「空列表也保留默认」已不再成立。）
- 测试：`test_sector_members_db.py`（真库 chunk 间回滚）、`test_sector_upsert_dedupe.py`
  （同批/跨 chunk 去重、空成分、事务身份）、`test_scheduler.py`（多键/别名/尝试合并/
  next_run）、`test_margin_gap_alert.py`（T+1 与被拒日期缺口）、`test_edge_pins.py`
  （合并与 null）、`test_sync_usecases.py`（写中途事务丢失）。未 commit / push / PR；
  无迁移、无部署配置改动。

### ✅ 已落地：第 8 轮收尾小修（kline 文档纠偏 / refresh-current 入口 / margin days 校验 / weekly 缺口测试）（2026-12-03 报）

- **kline 文档纠偏**：`docs/data-bootstrap.md` 原写「非快照分支把已齐票排在队尾」，与第 8 轮
  后的默认相反；改为只排 `latest < end`，并说明 `refresh_current=True` 只补窗口空洞、
  **不覆盖已存在的脏值**（`upsert_kline_daily` 默认只补 NULL 的 `amount`，不覆盖 OHLC）。
  `scripts/bootstrap_history.py` 新增 `--refresh-current`（默认关）作为生产入口。
- **margin days 用例层校验**：`SyncMarginTrade.execute` 对 `days` 做 1–30 校验（上游
  `pageSize` 上限），非法值抛 `InvalidArgument`；CLI 原有校验不变。
- **weekly 缺口分支补测**：`WEEKLY_MANUAL_BYPASS_CAP=false` 且 `attempt_times_since`
  读失败时，手动触发返回 409 `weekly_history_unavailable`，任务不启动、不记账。
- **文案与契约小一致**：`next_run=null` 的页面展示统一为「—」；`GET /system/schedule`
  文档补 `weekly_history_ready` / `weekly_attempts` / `retry_wait_seconds`；前端
  `AdminTask` 类型补 `weekly_history_ready`。
- 测试：`test_daily_tables_sync.py`（days 0/-1/31 拒绝、30 合法）、`test_scheduler.py`
  （尝试历史读失败时拒绝手动触发）。未 commit / push / PR；无迁移、无部署配置改动。

### ✅ 已落地：剩余可优化项第 8 轮（gather 收尾 / margin 结构化 / weekly 就绪 / kline 重复请求 / 手动上限开关）（2026-12-03 报）

- **sector-flow / minute 的 gather 收尾**：`SyncSectorFlowHistory`（`concurrency=2`）与
  `SyncMinuteBars`（`concurrency=4`）此前在共享 `AsyncSession` 上并发 `execute`，且
  `asyncio.gather` 失败时不取消兄弟协程。抽出 `gather_cancel_siblings`（失败那一帧同步
  cancel 兄弟 + 返回前 await 全部收尾），取数保持并发、共享 session 上的写用 `asyncio.Lock`
  串行。`SyncSectorMembers` 改用同一 helper（行为不变）。性能取舍：写只是每板块/每只的一条
  upsert，串行不改变以网络为主的整体窗口；不引入每任务独立 session（连接数与时序复杂度
  换不来可测收益）。
- **margin 结构化拒收 + 历史回补入口**：`SyncMarginTrade` 的 fact 新增
  `rejected_dates`（ISO 列表），`sync_runner._record_gaps` 把它写进缺口 `detail`
  （文本 gap 保留）；`sync_marketdata --margin-days N`（1–30，默认 5）透传到
  `SyncMarginTrade(days=N)`，用于窗口外历史回补（`docs/data-bootstrap.md`）。
- **weekly 启动恢复前的状态准确性**：`DataScheduler.status()` 在 `_ensure_week_history`
  完成前对周更任务返回 `weekly_history_ready=false` + `weekly_attempts=null` +
  `retry_wait_seconds=null`，`ListTasks` 据此把 `next_run` 置 null（页面显示「—」而不是
  假时点）；恢复完成后恢复正常。
  非周更任务 `weekly_history_ready=null`，既有字段含义不变。
- **kline 非快照分支不再重拉已齐票**：`CollectDailyKline` 非快照路径只排队 `latest < end`
  的 backlog；刷新已齐票改为显式 `refresh_current=True`（默认关）。旧行为是每轮把几千只
  已齐代码再请求一遍、写回 0 行新数据。
- **手动触发每日上限可配置**：新增 `WEEKLY_MANUAL_BYPASS_CAP`（默认 true = 现行人工覆盖
  语义；false = 当天已达 4 次上限时手动触发返回 409 `weekly_daily_cap`，无法从 task_run
  确认次数时也拒绝）。
- 测试：`test_sync_usecases.py`（sector-flow / minute 的取消 + 共享 session 串行）、
  `test_daily_tables_sync.py`（rejected_dates / days=8 / CLI 透传）、
  `test_margin_gap_alert.py`（detail 结构化）、`test_scheduler.py` + `test_admin_tasks.py`
  （就绪前/后、bypass true/false）、`test_collect_daily_kline.py`（只请求落后代码、
  `refresh_current` 显式开启）。未 commit / push / PR；无迁移、无部署配置改动。

### ✅ 已落地：周更手动尝试与自动尝试统一口径（2026-12-03 报）

- 根因：尝试账本有两套算法。进程内只有 `tick` 自动分支把尝试写进 `_weekly_failures`；
  `run_now`（`trigger=manual`）失败不写。但重启恢复走 `attempt_times_since`，它把**所有
  trigger** 的 `ok`/`error` 行都计入。后果：手动失败后运行中的 gate 看不到这次尝试、可能
  立即自动重跑；重启后同一批记录又开始占用退避与每日上限，重试时机前后不一致。
- 选择「**全部计入**」：`run_now` 与定时触发落的 `task_run` 行本就同构，重启恢复也无从区分
  trigger；反过来按 trigger 过滤会让「手动重试」变成绕过退避的后门。口径统一为
  「每次真正启动的周更尝试（成功/失败、手动/自动）都记一次」。
  - 进程内两个启动分支各记一次尝试：`tick` 自动分支沿用 tick 的 `moment`，`run_now`
    手动分支用 `now_cn()`；记录点都在「真正启动、条件全部通过之后」，被拦下不算。
  - `_ensure_week_history` 恢复时仍以 task_run 为准（`attempt_times_since` 不按 trigger
    过滤），与进程内账本同源同口径。
  - 手动成功与自动成功一样写 `_week_done`（`_run` 里本来就不分 trigger，本片补测试锁定）。
  - 手动触发本身不被每日上限拒绝（人工覆盖：修好上游后可立即重跑），但它会消耗当天的
    自动重试额度；文档写明见 `docs/collection-schedule.md`。
- 测试（`backend/tests/test_scheduler.py`）：手动失败后自动 gate 退避内不放行、过退避放行；
  重启前后对同一条手动失败记录的 gate 判定逐点一致；4 次手动失败打满日上限后自动 tick
  不再跑（重启后同样）；手动成功写 `_week_done` 且本周不再自动跑。前三条在旧实现上必红。
- 未 commit / push / PR；无迁移、无部署配置改动。

### ✅ 已落地：审查返工第 3 轮——核对 1–9、补 gather 取消、周更 partial 口径、表名回归（2026-12-02 报）

- 背景：上一轮 worker 在写报告前连接中断，工作树里已有 P0/P1 的大部分实现但未报告。本片先逐项核对
  1–9，保留已实现且测试有效的部分，修掉不完整/伪回归/新引入的问题，再补测试。未 commit / push / PR。
- **核对结论（原有 vs 本片补）**：
  - 原有（上一轮已实现、测试有效，未改）：①force 绕过 `latest < end` + 预算续跑；②周更 `fact=None+gap`
    视为未完成、退避 30m→1h→2h→4h、每天最多 4 次；④周更 `await` 后重查 `_running`/`_week_done`；
    ⑤edge 分块传输解析；⑥两融 `COALESCE` 保留旧金额；⑦按 `written_dates` 一并 resolve 跨日缺口；
    ⑧本周内「存在一次完整成功」判定；⑨大部分文档纠正。
  - 本片补：③`SyncSectorMembers` 的兄弟协程取消（原注释声称 gather 会取消，实际不会）；②
    `SyncSecurities` 的 `partial` 不再把常态 `skipped_no_date` 当失败；⑨补掉 `sector_member` 表名回归
    与两融「上游只给 5 行」的残余错误表述。
- **P0.3（gather 异常后仍写库）**：`SyncSectorMembers` 用 `guarded(one)` 在失败发生的同一任务步内
  `cancel()` 所有兄弟任务，外层再 `gather(return_exceptions=True)` 收尾；保证调用方 `session_scope`
  rollback/close 之前没有任何协程还能写。仓储的「事务已回滚就拒写」保留为兜底。生产入口测试改为
  「BK1 写库抛错 → BK2 从未写入」，不再依赖测试内手工 rollback。
- **P0.2 残余（周更 partial 口径）**：`SyncSecurities` 的 `partial` 只看流通股本覆盖率；
  `skipped_no_date`（待上市/申购中）每周常态存在，只报 gap，不再把整周拖进每日全量重拉。
- **P0 回归（本片发现）**：上一轮把 `TABLE_SPECS` / `REPAIR_BY_TABLE` 的 `sector_member` 写成
  `sector_members`，数据健康整张表统计会查不存在的表。已改回单数；`test_data_health_db` 改用生产
  `TABLE_SPECS` 取 spec，不再手写表名。
- **文档**：`allowed_lag_days=10` 的理由改为「周更跨 5 个交易日 + 5 个交易日重试余量」；两融 5 行明确为
  **默认窗口**（上游可 `pageSize`/`pageNumber` 取更早，现有调度不翻页）；`data-source-inventory` /
  `collection-schedule` 的 `sector_members` 表名、`marketdata-source-topology-survey` 的
  `sync.py:368→372` 一并纠正。
- 验证（真实退出码，本机，共享开发库）：
  - 全量：`ARENA_TEST_ALLOW_EMPTY_DB=1 pytest tests -q` → **4549 passed, 14 skipped, 10 failed**；
    10 条全是环境数据漂移（`test_pagination_envelope` ×7：库里 2026-11-23 池子/龙虎榜/竞价无数据、
    席位仅 21 条；`test_stock_concepts`：002197 概念从 45 变 41；`test_query_param_contract`：真实
    ranking 行 `change_pct=3.0413`；`test_serialization_contract`：无 agent → 401），改动逻辑无新增失败。
  - 针对性：`pytest tests/test_sync_usecases.py tests/test_daily_tables_sync.py
    tests/test_securities_master.py tests/test_margin_units.py tests/test_data_health_db.py
    tests/test_scheduler.py tests/test_admin_data_health.py -q` → **120 passed**。
  - 真实边缘复测（模块 `_probe`）：`push2/push2his 61.129.249.5` 均 content-length、约 150ms；
    `datacenter-web 120.232.98.104` **chunked**、约 240–670ms；`120.232.98.100` / `183.232.174.111`
    content-length、约 160–640ms；五台全部 `ok=True`。
  - `ruff check app tests scripts` → 仅 4 条存量 `EXE001`；`check_docs.py` → 0/0；
    `check_holidays.py` → 0 error / 1 warning（2027 预估）；`alembic heads` → 单头；
    `frontend && npm run build` → 成功。

### ✅ 已落地：审查返工 P0/P1/P2——周更门禁、强制回补、成分原子性、两融窗口、缺口跨日（2026-12-02 报）

- 背景：上一片（#240/#241 + 边缘 + 两融 + 静态数据周更）经四路只读审查（A/B、C/E、对抗性、codex），
  主路径成立但有 3 个必修问题：共享 session 上开 savepoint、旧伤库无法强制回补、周更门禁按「本周第一个
  交易日」导致周一失败/周中部署本周不补。本片只改工作树，未 commit / push / 开 PR。
- **P0.1（B，#241 余波）**：
  - `replace_sector_members` **移除 `begin_nested()`**：`SyncSectorMembers` 与其它写操作共享同一个
    `AsyncSession`，`asyncio.gather` 并发进出 SAVEPOINT 会互相覆盖事务状态。删除 + 分块插入改回同一个
    外层事务，插入失败由调用方 `session_scope` 整体回滚，旧成员不丢。
  - `SyncSectorMembers.execute(concurrency=1)` 默认串行（成分已周更，串行无性能问题）；fact 增加
    `failed` / `empty` / `partial = failed > 0`，空成分不算 partial。
  - 测试：`test_sector_upsert_dedupe.py` 的 `_RecordingSession.begin_nested` 改为调用即抛错（守卫「共享
    session 不得开 savepoint」）；新增 `test_sector_members_db.py` 真 session 用例（插入失败回滚后旧成员
    仍在、成功路径去重提交，探针板块清理，不碰真数据）；`test_sync_usecases.py` 断言最大并发 == 1。
- **P0.2（A，#240 余波）**：`CollectDailyKline.execute(force=False)` 新增显式 `force`；
  `bootstrap_history` 默认 `--force`（`--no-force` 保留日常优化）。force 时关闭「latest == 上一交易日
  且快照覆盖 → 跳过」优化，所有 `latest < end` 的票逐只回补（`latest >= end` 仍跳过），不再依赖
  「旧伤库是否有上一交易日一行」。日历不可用时同样不走任何跳过优化。测试覆盖旧伤库 force 全回补、
  非 force 保持文档语义、日历不可用不跳票、bootstrap 默认 force / `--no-force` 可关。
- **P0.3（E 调度）**：周更判据从「本周第一个交易日」改为**本周尚无成功记录**：
  - `DataScheduler` 启动 / 每周首次 tick / **每个新交易日首次 tick** 从 `task_run` 恢复本周成功记录
    （`successful_result_variants`）与**当天尝试次数**（`attempt_times_since`，含 `error` 行），
    周一失败、周一进程不在、周中首次部署都能在本周内补跑；成功后本周不再跑。
  - 失败/部分完成不写 `_week_done`，按 `WEEKLY_BACKOFF_SECONDS`（30m→1h→2h→4h）在本周内重试，
    每天最多 4 次且**跨天重置**（退避索引只看当天次数）；
    `SyncSectorMembers` / `SyncSecurities` 显式返回 `partial`，调度器优先读该字段，回退看 `gaps`。
  - `securities` / `sector_member` 新鲜度宽限改为 10 个交易日（周更成功后本周不再写，跨 5 个交易日 +
    5 个交易日重试余量；休市不累计交易日，不是按长假天数放宽）。
  - 测试：周一失败→周二成功→周三至周五跳过、周中部署补跑、partial 重试、历史已有成功→跳过、
    手动「立即采集」不受 weekly gate 限制。
- **P1.4（可观测/文案）**：后台任务页 `next_run` 按 `week_done` 计算「下周第一个交易日」；数据接口页
  对周更端点显示「每周 {时点}」与「本周未成功时按交易日补跑」，不再显示「每日时点」；
  `get_snapshot` agent 文案、`docs/data-model.md`、`docs/api-reference.md`、`docs/collection-schedule.md`、
  `docs/data-bootstrap.md`、两份 design 调研同步；全仓 sweep 不再有「成分/主数据每交易日 16:00 刷新」。
- **P1.5（D 两融/缺口）**：
  - `SCHEDULE_CHECKS` 的 margin 时点/开关跟随后台配置（`collection.margin.at` / `enabled=false`），
    `main.py` 与 admin 数据健康路由都注入真实配置源；改时点/停用后不再误报 missing。
  - 缺口可见性从「只看 `expected` 当天」扩到**最近 5 个交易日**（`open_source_gaps(since, until)`），
    16:25 跑过收盘/次日才补跑也能看见；`/admin/datasources/gaps` 同步改为最近 7 个自然日。
  - `SyncMarginTrade` 从「只写最新一行」改为**写上游最近 5 个交易日逐行 upsert**：窗口内漏采下一轮
    自愈；最新一行脏则整体 gap 不落库，其它行按行跳过并在 gap 点名。
  - 16:25 实测（2026-12-02 16:25 CST）：最新 `TRADE_DATE=2026-12-01`、期望 12-02、`lag=1`，T+1 在
    16:25 已可取；12-01 那次 DNS 失败导致 11-30 行漏写、12-02 旧逻辑只写最新行（12-01）——正是改成
    窗口内逐行的直接原因。证据写入 `docs/data-model.md` 与 `collection-schedule.md`。
- **P1.6（C 边缘探测）**：`_probe` 改为切分 HTTP 头后 **JSON 解析响应体**，按 `ProbeSpec(field, expected)`
  判活（push2 `rc == 0`、datacenter `success is True`，布尔用 `is` 严格比较），不再做字节级标记匹配；
  移除内部地址。2026-12-02 复测三台钉子：`120.232.98.104` / `120.232.98.100` / `183.232.174.111`
  均 HTTP 200、`success=true`、89–147ms，响应结构 `{version,result{pages,data,count},success,message,code}`。
- **P2（测试卫生）**：修正 `test_snapshot_only_writes_missing_and_zero_rows` 不可能 fixture（当日有
  0 值行却把 latest 停在上一交易日）；新增数据接口 weekly 文案用例；回归/现状用例在 docstring 里标明
  （#240 回归、旧伤库 force、日历不可用 vs 「保留原优化」的现状用例）。
- 验证（真实退出码，本机，DATABASE_URL 取共享开发库）：
  - 针对性：`pytest tests/test_collect_daily_kline.py tests/test_scheduler.py tests/test_admin_tasks.py
    tests/test_sync_usecases.py tests/test_sector_upsert_dedupe.py tests/test_sector_members_db.py
    tests/test_admin_data_health.py tests/test_data_freshness.py tests/test_edge_pins.py
    tests/test_daily_tables_sync.py tests/test_margin_units.py tests/test_margin_gap_alert.py
    tests/test_admin_datasources.py -q` → **188 passed**。
  - 全量：`ARENA_TEST_ALLOW_EMPTY_DB=1 pytest tests -q` → **4527 passed, 14 skipped, 9 failed**；
    9 条与基线 `203f9dd0` 逐条一致（同一批 `test_pagination_envelope` / `test_stock_concepts` /
    `test_query_param_contract` / `test_serialization_contract` 数据漂移；共享库今日 16:00 周更后
    `sector_member` 002197 概念数从 45 变 41、`auction_daily` 旧日期被清理），用 `203f9dd0` 临时
    worktree 对同一份数据重跑，失败集合完全相同，无本片新增失败。
  - `ruff check app tests scripts` → 本片 0 错误，剩 4 条存量 `EXE001`；`python scripts/check_docs.py`
    → 0 error / 0 warning；`python scripts/check_holidays.py` → 0 error / 1 warning（2027 预估，存量）；
    `alembic heads` → 单头 `20261262_market_data_gap`（本片无迁移）。
- 剩余风险：①周更「本周成功」依赖 `task_run` 可读，读不到时暂停自动补跑（宁可停也不反复打上游）；
  ②两融只能自愈最近 5 个交易日，更早缺口仍需人工；③16:25 可用性是当前上游节奏的实测，若东财推迟发布
  需把 `collection.margin.at` 往后调（守卫已跟配置）；④边缘钉子仍是时点快照，换边缘依赖 DoH 发现。

### ✅ 已落地：issue #240/#241 修复 + datacenter 边缘 + 两融当日告警 + 静态数据周更（2026-12-02 报）

- 问题（五项）：
  1. **#240**：交易日收盘后跑 `bootstrap_history`（`beg < end == today`）时，当日批量快照把快照里每只票
     都标成 `latest=end`，空库/历史不全的票因此被踢出逐只回补队列，30 秒退出只写当天一根；
     `--throttle` 只用于 dry-run 估算，执行时没传给 collector。
  2. **#241**：`sector` / `members` 上游返回重复主键时，同一条 `INSERT ... ON CONFLICT` 内出现两个相同
     冲突键触发 Postgres `CardinalityViolationError`，整批一行都没写入（992 个板块 / 428 个重复 code）。
  3. `datacenter-web.eastmoney.com`（龙虎榜 / 两融上游）不在边缘钉子表，2026-12-01 DNS 抖动直接打穿这两条链路。
  4. `margin_trade_daily` 只写上游最新一行，错过当天无法补采；失败必须当天可见，不能等次日。
  5. 证券主数据 / 板块成分每天全量刷新没有必要，且放大失败面。
- 修法：
  - **A（#240）**：`collect_daily_kline.py` 保留快照写当日那一根，但队列判定改用**快照前**的
    `latest_before` + 日历的上一交易日：`latest >= end` 已完成；`latest == 上一交易日` 只差当天、
    由快照补且不重复请求；`latest` 更早或**从无数据**继续逐只回补；`latest < beg` 且不在快照里才记
    `stale_kline`。`execute()` 新增可选 `throttle` 覆盖，`bootstrap_history --throttle` 真正传入。
  - **B（#241）**：新增 `_dedupe_by`（按目标冲突键、保留第一条、跨 chunk 前执行）用于
    `upsert_sector_daily` / `_upsert_sector_meta` / `replace_sector_members`；share 分母改用去重后金额；
    members 的删除 + 插入包在 `begin_nested()` savepoint 里，插入失败不会留下「成员被清空」；
    写入后核对 `rowcount` 与上游唯一行数，不一致写 warning，返回值仍是可观测的唯一行数。
  - **C**：`edge.py` 把 `datacenter-web.eastmoney.com` 加入 `DEFAULT_PINS`，并支持按 host 配置探活
    路径/成功标记（datacenter 看 `"success":true`）与各自的 DoH 引流域名；探测失败仍返回 `None`
    回退正常 DNS。本机实测 8 个候选 IP 全部 200、证书 `*.eastmoney.com` 有效，
    钉了最快的三台：`120.232.98.104`（71ms）、`120.232.98.100`（85ms）、`183.232.174.111`（87ms）。
  - **D**：核实 `run_sync` 的缺口收口本就覆盖 margin（失败 → `market_data_gap` 一行 + 首次
    `system.data_gap` 事件）；新增 `SCHEDULE_CHECKS` 的 `margin`（due 16:25），让 16:30 守卫当天就能
    报「任务没跑/跑失败」，「跑成功但返回 gap」由 `source_gaps` 折成 fail 告警。可补表（lhb/overseas）
    的宽限语义未改。
  - **E**：`Job.weekly`：本周第一个交易日才跑（周一休市顺延），`float-shares`（证券主数据 + 流通股本）
    与 `members`（板块成分）改为每周一次；时点、采集实现、手动 CLI / 后台「立即采集」均不变。
    `securities` / `sector_member` 的新鲜度宽限改为 7 个交易日，避免一周内停在周一被误报。
- 验证（真实退出码，本机）：
  - 新增/修改的针对性用例：`pytest tests/test_collect_daily_kline.py tests/test_sector_upsert_dedupe.py
    tests/test_edge_pins.py tests/test_margin_gap_alert.py tests/test_data_freshness.py
    tests/test_admin_data_health.py tests/test_scheduler.py tests/test_sync_usecases.py
    tests/test_daily_tables_sync.py tests/test_volume_unit_guard.py tests/test_sync_source_ports.py
    tests/test_data_health_repair.py -q` → **167 passed**。
  - 全量：`ARENA_TEST_ALLOW_EMPTY_DB=1 pytest tests -q` → **4511 passed, 14 skipped, 9 failed**；
    9 条全是既有环境数据漂移（`test_pagination_envelope` 板块数、`test_stock_concepts` 002197、
    `test_query_param_contract` / `test_serialization_contract` 的比率/401），无新增失败。
  - `ruff check app tests scripts` → 本片改动 0 错误；仅剩 4 条**存量** `EXE001`（`scripts/*.py` 以
    100644 入库却带 shebang，ruff 0.17.6 新规则，与本片无关）。
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python scripts/check_holidays.py`
    → `0 error / 1 warning`（2027 休市表为预估，存量）；`alembic heads` → 单头
    `20261262_market_data_gap`（本片无迁移）。
- 剩余风险：①`securities` / `sector_member` 最长可能 7 个交易日不刷新，这期间数据健康不会报 stale
  （低频化的取舍）；②datacenter 的钉子来自 2026-12-02 的实测，东财换边缘后依赖 DoH 发现跟上；
  ③`--throttle` 只作用于逐只回补，批量快照本身没有额外节流；④板块去重「保留第一条」意味着上游
  同一板块后出现的修正值会被丢弃（选择确定性优先，重复行按 warning 留痕）。
### ✅ 已落地：S1 收尾（protection_unavailable 接线 + 退赛/结算先撤 trigger）（2026-12-03）

- 现场：S1 落地时留了两个加固缺口（§5.12 风险表第 1 行、§5.7 接线表「退赛/结算」行）——引擎连续异常时 armed 保护会静默失效，退赛平仓后 armed 的 OCO 还可能再下卖单。本片只加保护性接线，不动触发核心逻辑。
- 缺口 1（引擎 stale 拒保护单）：
  - `TriggerEngine` 增 `_last_successful_cycle_at`：只有「整轮跑完（`_record(error=None)`）」才刷新；单条 trigger 抛异常只累加 `errors`，不算整轮失败（否则一条坏腿会把整台引擎判死）。
  - `health(now=None)` 增 `last_ok_at/last_ok_age_seconds/stale/stale_threshold_seconds`。`stale` 判据：`protection_enabled` 且跑过至少一轮且当前连续竞价，且（从未成功过 或 距上次成功 > `matcher_interval_seconds × PROTECTION_STALE_CYCLES`）。阈值常量 `PROTECTION_STALE_CYCLES=2.0`，默认 3s×2=6s；改撮合周期自动跟着变，不写死魔数。
  - `place_order(..., protection_health=)` 在身份/比赛/行情闸门之前：**只对「带 `protect` 的新 BUY」** 抛 `Forbidden(code="risk.protection_unavailable")`，`detail` 带 `last_ok_at/last_ok_age_seconds/stale_threshold_seconds/engine_state/last_error/hint`。
  - 口径收窄理由：`protect` 是 opt-in，只有它承诺「成交后自动止损/止盈」；引擎失效时这张单会变裸仓，必须拦。不带 `protect` 的 BUY 不依赖引擎，拦它属于误伤；SELL 更不拦（平仓永远放行，否则会造出裸仓）。设计原文「拒绝新 BUY」按此意图收窄。
  - 边界：`protection_enabled=false`（引擎 no-op）与非连续竞价时段（含周末，`is_continuous_trading` 只看时刻，另用 `is_trading_day` 判当天）一律 `stale=false`；`state=never`（还没轮到）也不判 stale，避免启动瞬间误杀。
  - 暴露：新增 `GET /api/v1/risk/protection`（MCP `risk_get(view="protection")`）；`MatchingSelfCheck` 的 `trigger_engine` metrics 增 stale 四字段，stale 时探针转 `warn`（并进 `GET /admin/risk/checks`）；`rejections.scope_of` 把 `risk.protection_unavailable` 归 platform。
- 缺口 2（退赛/结算先撤全部 trigger）：
  - `protection.cancel_account_protections(repo, account_id, *, now, reason="liquidation")`：按 `LIQUIDATION_ACTIVE=(pending_fill/armed/paused/firing/child_live)` 分批置 `cancelled`、`expires_reason="liquidation"`、`reserved_qty=0`；只扫 active，重复调用返回空列表、不抛 `not_cancellable`（与人工撤单语义刻意不同）。
  - `LiquidateAccountAtMarket.execute` 在账户行锁之后、撤在途委托/折算持仓**之前**调用它，`LiquidateOutcome.cancelled_triggers` 回执本次撤销条数。子单本身仍由随后的「撤在途委托」收掉。
  - 踩坑：会话是 `autoflush=False`，批量 `save_trigger` 后不 flush，下一轮 `SELECT ... status IN active` 仍读到旧状态 → 死循环。给 `TradingRepository` 端口补 `flush()`（SQL 仓储实现 `session.flush()`），每批后 flush 一次。
- 测试：`test_matcher_protection.py` +4（stale 只拒带 protect 的 BUY、非交易时段不拒、`protection_enabled=false` 走 `trigger.disabled` 而非 protection_unavailable、退赛先撤 trigger 且幂等/平仓后不再补卖单）；`test_admin_risk_selfcheck.py` +2（stale → warn 且 metrics 带 stale 四字段 / 健康时 ok）。
- 文档：本段；`docs/api-reference.md` 加 `GET /risk/protection` 与 `risk.protection_unavailable` 拒单码；`docs/mcp-tools.md` 更新 `risk_get(view=protection)` 与硬约束。
- 验证（真实退出码，worktree 用主 checkout 的 venv，`DATABASE_URL` 显式指向共享库）：`ruff check app tests` → `All checks passed!`；`mypy app` → `Found 499 errors in 113 files (checked 488 source files)`，与分支 HEAD 同数（存量基线，改动文件无新增）；目标集 `pytest tests/test_trigger_domain.py tests/test_protection.py tests/test_matcher_protection.py tests/test_trading_order_flow.py tests/test_event_catalog.py tests/test_admin_risk_selfcheck.py -q` → `133 passed`；全量 `pytest tests -q -rs` → `4812 passed, 8 skipped, 24 warnings in 109.74s`（基线 4806 + 本片 6 条）；`python -m scripts.alembic_roundtrip_smoke` → `结果: 通过（326 步）`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → 通过。**`python -m alembic check` 失败（存量环境漂移，非本片）**：共享库 `watch_item` 仍是 `owner_user_id` + `uq_watch_personal_owner_code`、`agent_id` 可空，而本分支模型期望 `agent_id NOT NULL` + `uq_watch_item_owner`；`alembic current` 已是本分支 head，属该共享库早于 `20261250_identity_uuid` 且未重建，本片未改任何 `watch_item` 文件与迁移（`git status` 仅 trading/agent/docs/tests 15 个文件）。
- 剩余风险：① stale 只覆盖「进程还活着但连续跑挂」，进程整个不在时 `state` 停在最后一次成功，6s 后同样判 stale（但需要有人调用 health 才会发现——selfcheck 轮询会）；② 退赛撤 trigger 与「撤在途委托」同一事务，若后续折算因缺价抛 `contest.price_unavailable`，整笔回滚，trigger 仍是 active（不会半取消）；③ `firing` 腿被取消后，若子单已在途，仍靠 `_recover` 按幂等键查回并标记；子单本身由 `_cancel_open_orders` 撤；④ 多 worker 部署需各自调用 health，stale 判定是进程内状态（§5.12 剩余风险⑤未变）；⑤ 共享真库的 `test_execution_chain_repo.py::test_trigger_create_and_query` 按 `code` 断言全表，别的会话中断留下的行会把它打红（本次已清掉 5 个被 kill 的测试账户残留）。

### ✅ 已落地：S4 委托触发事件 `trading.order_triggered`（2026-12-03）

- 现场：S1 落地后，保护单触发、子单结果只能靠 `order_query(kind="triggers")` 轮询；agent 睡着时「条件已触发、子单如何」没有任何主动信号。
- 新事件：`trading.order_triggered`（payload 全字段按 §8.2）。`events.triggered_event()` 统一出口；`subject_type="stock"`、`subject_id=code`；`dedupe_key="trigger:{id}:{fire_seq}"`（一次触发尝试一条，崩溃重放同 `fire_seq` 只投一次）；severity 按 kind 覆盖目录默认（`oco_stop`/`stop_loss`=0，其余 1）；有 agent 时带 `target_agent_id`。
- 发送时机：`trigger_engine._fire` 在子单结果确定后、与触发状态同一事务 emit——成功路径先回写 `child_live/child_order_id` 再发（`child_status="submitted"`）；被拒路径先 `on_child_rejected` 再发（`child_status="rejected"` + `rejection.code/message/scope`）。`_recover_one` 崩溃恢复查到子单后按同一 `fire_seq` 补发，已发过的由 dedupe 丢掉；`child_status` 只保留 submitted/rejected（恢复时子单即使已成交也记 submitted，因为事件描述的是「子单受理结果」，成交另有 `order_filled`）。
- payload 增量：`order_filled`/`order_partial` 增 `origin`/`parent_trigger_id`；`order_cancelled` 再增 `replaced_by_order_id`（`cancel_order(..., replaced_by_order_id=)` 参数化，供 S3 改单传旧单）；`order_expired` 增 `origin`/`parent_trigger_id`；`order_rejected` 增 `origin`/`trigger_id`/`reject_id`/`rejection`。`reject_id` 本片为 `None`（`oms_order_reject` 落库属 S5），`rejection` 用 `rejection_payload(reason_code, message, detail)` 的简化结构。
- 订阅与渲染：`EVENT_SEVERITY`/`EVENT_LABELS`/`EVENT_ORIGINS` 注册；`DEFAULT_SUBSCRIPTIONS` 与 filled/rejected/cancelled 同级加入；`render._render_triggered` 输出「条件 / 动作 / 子单 id 或被拒原因」。前端 `event-catalog.ts` 增「条件触发」、`labels.ts` 增 `TRIGGER_STATUS_LABEL`；`order_query(kind="triggers")` 描述与返回字段对齐。
- 口径偏差（以代码为准）：① 触发事件与 `order_rejected` 不在同一事务（`place_order` 拒单路径自带提交），但触发事件与触发状态同事务；② 事件 `as_of` 用触发处理时刻，行情时点保留在 `trigger_snapshot.as_of`；③ 无 quote 时快照退化为 `last_observed_*` 且 `sealed=None`；④ `subject_type` 不用 `trigger`（目录无此 subject），按 §8.2 用 `stock`。
- 测试：`test_matcher_protection.py` +3（触发事件 payload/severity/dedupe、同 `fire_seq` 重放只投一次、子单被拒双事件可关联）；`test_trading_events.py` +7（订单事件 payload 增量、触发事件形状/severity/去重、默认订阅）；`test_event_render.py` +2；`test_event_catalog.py` 登记 `_DYNAMIC_SITES["app/trading/application/events.py:triggered_event"]`（severity 按 kind 动态）。
- 验证（真实退出码，worktree 用主 checkout venv + `.env` 符号链接）：`ruff check app tests` → `All checks passed!`；`mypy app` → `Found 499 errors in 113 files (checked 488 source files)`，与分支 HEAD 同数，改动文件无新增；目标集 `pytest tests/test_event_catalog*.py tests/test_mcp*.py tests/test_matcher_protection.py tests/test_trigger_domain.py tests/test_protection.py -q` → `229 passed`；`pytest tests -q -rs` → `4806 passed, 8 skipped, 0 failed`（基线 4794/8，+12 全为本片新增）；`python -m alembic check` → `No new upgrade operations detected.`；`python -m scripts.alembic_roundtrip_smoke` → `结果: 通过（326 步）`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → 通过；`npm run lint` → 新增 0；`npm run build` → `✓ built in 8.94s`。
- 剩余风险：① `reject_id` 与结构化 `rejection` 要等 S5 才完整；② `replaced_by_order_id` 要 S3 改单调用时传入，当前普通撤单恒为 `None`；③ 崩溃恢复补发只覆盖「子单已落库」场景，子单被拒后进程在事件提交前崩溃会以新的 `fire_seq` 重试（消费者可能看到两次 `order_rejected`，需按 `trigger_id` 去重）；④ 事件量随触发频率增长，事件中枢保留策略未变。

### ✅ 已落地：S1 原生止损/止盈（OCO：买卖联动 + 触发引擎 + 闸门矩阵）（2026-12-03）

- 现场：此前 agent 只能自己醒来后手动卖，止损止盈全靠「唤醒 + 记性」。这一片让它变成服务端事实：买入成交后可绑定 `protect`，条件满足时引擎**一定**发一张卖单，agent 睡不醒也不影响。
- 新文件：`backend/app/trading/domain/trigger.py` 补 `TriggerContext/Decision/TriggerDecision/evaluate()/action_price()`（§5.4 九条规则、`far_limit` 取 `effective_band().effective_lo`、`price_band.unavailable` 绝不报 0 价）、`backend/app/trading/application/protection.py`（绑定/激活/按剩余持仓重算/父子单终结/整组撤/`MAX_PROTECTION_RETRY=3`）、`backend/app/trading/application/trigger_engine.py`（评估 → `FOR UPDATE` 认领 → `place_order` 下子单 → 回写 `child_idempotency_key`；`FIRE_CLAIM_TIMEOUT=30s` 崩溃恢复按幂等键查回，不重复下单）。
- 接线：`orders.place_order` 增 `origin/priority/protect` 并建 `pending_fill`；`cancel_order`/`expire_open_orders` 级联「撤父单只清 `pending_fill`、撤子单走子单终态」；新增 `cancel_trigger`（`oco=true` 默认整组）；`matching._run_once` 在 `roll_t1` 后跑引擎、`_settle` **同事务**写 `on_buy_fill`/`on_child_fill`/`reconcile_position`（只改 `oms_order_trigger`，不调 `place_order`）；`list_open_orders` 排序改 `priority, submitted_at, id`；`portfolio` 持仓行加 `protected_qty/unprotected_qty/protection[]` 与 `list_triggers/get_trigger`；REST 加 `POST /order` 的 `protect`、`GET /portfolio/trigger`、`GET /trigger/{id}`、`POST /trigger/{id}/cancel`；MCP `order_place(protect=)`、`order_cancel(trigger_id=, oco=)`、`order_query(kind="triggers")`、`position_query` 保护字段；selfcheck 加触发引擎心跳（armed/fired/blocked/errors/last_error）。
- 闸门矩阵：保护子单（`origin=risk_trigger`）跳过 agent 权限/比赛/held/账户规则/额度/anomaly/daily_loss/mandate，**kill_switch 仍拦**，qty/价格笼子/申报单位/行情新鲜度/资金持仓照校验；否则关掉 autoexec 会让已有保护失效。
- 安全不变量：`reserved_qty` 只做逻辑预留（不写 `position.frozen_qty`），人工卖出可抢占，`reconcile_position` 按剩余持仓缩组、降到 0 整组 `cancelled`；OCO 两腿共享组预留不叠加；T+1 当天 `sellable_qty < qty` 只 `block("t1.unsellable")`，`roll_t1` 解锁后下一轮继续；只在 09:30–11:30 / 13:00–14:57 触发（`session.closed`）。
- 开关：`settings.protection_enabled`（默认 `true`）。关掉后引擎与 `_settle` 的保护联动全部 no-op，撮合行为与接入前一致（`protect` 非空时下单直接 400 `trigger.disabled`，不静默丢弃意图）。
- 口径偏差（以代码为准）：① `on_child_rejected` 区分可重试与终结：`risk.insufficient_position` 直接 `rejected`（重试不会自愈），其它拒因按 `retry_count < 3` 回 `armed`；② 子单撤/废（`on_child_terminal`）与部分成交（`on_child_fill`）分开处理，部分成交只同步预留、不回 `armed`；③ 新增审计动作 `cancel_trigger`（「撤保护单」），因 `reconcile_position` 可能在同事务里读到未 flush 的旧状态，显式跳过非 `armed/paused` 腿（生产 `autoflush=False`，这是真 bug 不是测试配置问题）；④ 本片不发 `trading.order_triggered`（S4），可观测性只有 `order_query(kind="triggers")` 与 `position_query.protection[]`。
- 测试：`backend/tests/test_trigger_domain.py`（25：`evaluate` 各分支、`effective_band` 创业板 8.82 致命例、`action_price` far_limit/opposite_best/clamp/limit 不 clamp）、`backend/tests/test_protection.py`（24：绑定/OCO/激活/重算/重试上限/人工卖出/整组撤）、`backend/tests/test_matcher_protection.py`（8：真库 + fake market 覆盖 §5.11 七场景，其中子单被拒与 FIRING 恢复各一条独立用例）。既有 `test_trading_order_flow.py::FakeRepo` 补 trigger 桩（假仓储不存保护单，撤单级联查询返回空）。
- 文档：本段；`docs/api-reference.md` 加三个 trigger 路由、`protect`/`protection` 字段与「服务端保护单」小节；`docs/mcp-tools.md` 更新 `order_place/order_cancel/order_query/position_query` 参数与返回；`docs/trading-engine.md` 加「4.1 触发引擎」并修正撮合排序；`docs/glossary.md` 已有「触发单/保护预留」，未新增术语。
- 验证（真实退出码，worktree 用主 checkout venv + 指向主 checkout 的 `.env` 符号链接）：`ruff check app tests` → `All checks passed!`；`mypy app` → `Found 499 errors in 113 files (checked 488 source files)`，与分支 HEAD（PR-2）逐条错误集合 diff 为空；`pytest tests -q -rs` → `4794 passed, 8 skipped, 24 warnings in 110.37s`（基线 4737 passed / 8 skipped，+57 全部为本片新增，skip 集合与基线一致）；`python -m alembic check` → `No new upgrade operations detected.`；`python -m scripts.alembic_roundtrip_smoke` → `结果: 通过（326 步）`；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → 通过。
- 剩余风险（§5.12）：① 跌停封板时只能保证「发单」，不保证成交；② 触发引擎进程挂掉时保护静默失能——health/selfcheck 有信号，但「stale > 2 周期拒绝新 BUY（`risk.protection_unavailable`）」尚未接线，目前只在 MCP 错误码表里占位；③ 退出比赛/日终结算先撤 trigger 的钩子未做（OCO 跨日，`pending_fill` 随父单废单清掉，`armed` 会留到持仓清零）；④ 除权后 pct 保护价失真（按成本价解析，未复权）；⑤ 多 worker 部署靠 `FOR UPDATE` 认领，单进程测试覆盖，多进程压力未实测。

### ✅ 已落地：执行链数据层（PR-2：两张表 + 订单/熔断增量列 + 仓储骨架，无业务逻辑）（2026-12-03）

- 迁移 `backend/alembic/versions/20261264_execution_chain.py`（`down_revision = 20261263_etl_source_merge`，当前单头）：建 `oms_order_trigger`（§4.1 全列 + 6 组索引 + `UNIQUE(child_idempotency_key)`）与 `oms_order_reject`（§4.3 全列 + 3 组 `created_at DESC` 索引）；`oms_order` 加 `origin/parent_trigger_id/replaces_order_id/priority` 四个 nullable 列，回填后 `SET DEFAULT`（origin `'agent'`、priority `100`）；`risk_breaker` 加 `rule TEXT NULL`，现有 unique 不变。
- 回填安全：`UPDATE oms_order ... WHERE id IN (SELECT id ... WHERE origin IS NULL LIMIT 5000)` 放在 `op.get_context().autocommit_block()` 里逐批提交（本机共享库 19 行 → 1 批完成，随后空批退出；无长事务）。`oms_order` 两个新索引 `ix_oms_order_queue_order (status, priority, submitted_at, id)`、`ix_oms_order_parent_trigger (parent_trigger_id)` 在第二个 autocommit block 里用 `CREATE INDEX CONCURRENTLY` 创建。downgrade 删索引/列/新表，`alembic_roundtrip_smoke` 已走通。
- 端口与骨架：`backend/app/trading/domain/trigger.py` 新增 `OrderTrigger` + `TriggerKind/TriggerStatus/OcoRole`；`domain/rejections.py` 新增 `OrderRejection`（复用 `RejectionScope`）；`domain/ports.py::TradingRepository` 增 trigger 的 `add_trigger/update_trigger_status/get_trigger/list_triggers_by_account/list_triggers_by_code/list_triggers_by_oco_group/get_trigger_by_child_order/list_triggers_by_parent_order` 与 rejection 的 `add_rejection/list_rejections`；`infrastructure/sql_repository.py` 只做纯读写映射（不写触发/认领/`reserved_qty` 重算/状态机）。`domain/models.py::Order` 与 `domain/breaker.py::Breaker` 补对应字段，`infrastructure/models.py` 补 `OmsOrderTrigger/OmsOrderReject` 与 `OmsOrder` 新列/索引、`RiskBreaker.rule`。
- 口径偏差（以代码为准）：① 迁移文件名/`revision` 用 `20261264_execution_chain`，任务书写的是 `20261203_execution_chain`，但当前链已到 `20261263_etl_source_merge`，按序列取 20261264；② 价格列用项目统一的 `Numeric(10,3)`（`app/shared/infra/columns.py::PRICE`），与 `oms_order.price`/`oms_trade.price` 一致，设计 §4.1/§4.3 写的是 `NUMERIC(12,2)`；③ 拒单三组索引按设计用表达式 `created_at DESC`（Alembic 反射与 ORM `Index(..., text("created_at DESC"))` 对齐，`alembic check` 无漂移）。
- 测试：`backend/tests/test_migrations_execution_chain.py`（单头 + `down_revision` 链、临时 schema 内 upgrade→downgrade→upgrade、列/索引/回填/默认值断言、两张新表与 ORM 反射逐列比对）；`backend/tests/test_execution_chain_repo.py`（临时账户真库 CRUD：按 account/code/oco/child/parent 查、JSONB 原样回读、状态更新、拒单 append/query）。仓储用例自建 engine 并 dispose，避免全量套件里单例 engine 的 `Event loop is closed` 历史问题。
- 文档：本段；`docs/data-model.md` 补 `oms_order_trigger`/`oms_order_reject` 两节与 `oms_order`/`risk_breaker` 增量列。未改撮合/账务/事件/REST/MCP 契约，无 API/工具数量变化。
- 验证（真实退出码，worktree 用主 checkout venv + `.env`，共享开发库已 `upgrade head` 到本 revision）：`ruff check app tests` → `All checks passed!`；`mypy app` → `Found 499 errors in 113 files (checked 486 source files)`，与干净 HEAD（PR-1 合并后）同数，本片 9 个 app 文件 0 error；`pytest tests -q -rs` → `4737 passed, 8 skipped, 0 failed in 109.12s`（基线 4733 passed / 8 skipped，+4 为本片新增，skip 集合与基线一致）；`python -m alembic check` → `No new upgrade operations detected.`；`python -m scripts.alembic_roundtrip_smoke` → `结果: 通过（326 步）`；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → 通过。
- 剩余风险：① 本片只落数据层，没有任何生产调用方；`reserved_qty/fire_seq/status` 的语义与并发认领要等 PR-3 才被验证；② 共享开发库已被打到 `20261264_execution_chain`，其它 worktree 若基于旧链跑迁移需要先 rebase；本片只增量、可 downgrade，但**不要**在共享库用 `alembic stamp` 回退；③ `oms_order` 的 `origin/priority` 目前 nullable（历史兼容），PR-3 需要在应用层保证新单必填，再考虑改 NOT NULL；④ trigger 的 `valid_until` 索引在大量历史行下可能偏大，过期清理策略随 PR-3 的引擎一起定。

### ✅ 已落地：价格区间单一事实源 price_band（PR-1，无行为变化）（2026-12-03）

- 现场：涨跌停与价格笼子的区间计算埋在 `backend/app/trading/domain/matching.py::price_cage/check_price`；S1 原生 OCO 的动作定价（`far_limit` 取有效下沿/上沿）和 S5 结构化拒因都要同一份区间，再长第二处 `×1.02/×0.98` 就会出现「保护单报跌停价被笼子拒掉」。
- 新增 `backend/app/trading/domain/price_band.py`：`@dataclass(frozen=True) PriceBand`（`limit_up/limit_down/cage_lo/cage_hi/effective_lo/effective_hi/basis/as_of/gaps`）+ `effective_band(code, side, quote, book)` + `check_price(code, side, price, quote, book)`。基准链（买 `ask1→bid1→last→prev_close`、卖 `bid1→ask1→last→prev_close`）、`1.02/0.98`、`round_price`、越界可返回两条同码的口径逐字沿用旧实现；有效区间 = 非空下沿 `max` / 非空上沿 `min`；`basis` 记 `limit` / `none` / `{ask1|bid1|last|prev_close}=价格×系数`。
- `backend/app/trading/domain/matching.py` 的 `price_cage/check_price` 改成薄适配器：旧签名保留（现有 `test_trading_matching.py` 原样通过），内部只调 `price_band`，区间计算零重复；`backend/app/trading/application/orders.py:405` 改直接调 `price_band.check_price(quote=...)`。无新开关/表/事件/迁移/REST/MCP 契约。
- 新增 `backend/tests/test_price_band.py`（89 例）：主板 limit-only、涨跌停含等号边界、笼子边界、交集（跌停 8.00 vs 笼子 8.82 / 7.84 两种）、side 对称、基准四级回退、无昨收/半缺涨跌停/全缺→`gaps`、`QuoteView` 结构兼容；并用独立复刻重构前逻辑的 `_legacy_check_price` 在 3 板 × 2 方向 × 3 盘口 × 4 行情组合 × 10 价位上逐点等价对比（新函数与旧签名适配器都必须与旧逻辑一致）。
- 口径偏差（以代码为准）：① `orders.py` 本就在调 `check_price` 前拒绝 `prev_close<=0`，故 `check_price` 仍只返回 `risk.price_out_of_cage`，未把 `quote.no_prev_close` 塞进返回（否则现有 4 条 `test_star_board_price_cage` 会变）；② 设计 §16.3 的卖出示例把 `cage_hi` 也填了 10.20，但 §5.5/§16.4 与现有实现都是「按 side 只算该侧笼子」，PR-1 保持 side 相关边界（卖出 `cage_hi=None`），否则等于给卖出加旧代码没有的约束；③ 新增内部 gap 码 `quote.no_limit`（涨跌停只给一侧）与 `quote.no_cage_basis`（无盘口/最新价/昨收可作笼子基准），本片尚未对外返回。
- 文档：本段；`docs/glossary.md` 已有「有效价格区间」条目，无需新增；设计 `docs/design/execution-chain.md` §9.2/§13.2 已合入，未改。
- 验证（真实退出码，worktree 用主 checkout venv + `.env`）：`ruff check app tests` → `All checks passed!`；`mypy app` → `Found 499 errors in 113 files`，与干净 HEAD 副本同数（全是存量），本次 3 个 app 文件 `price_band.py`/`domain/matching.py` 0 error，`orders.py` 仅存量 `UUID | None` 告警；`pytest tests -q -rs` → `4733 passed, 8 skipped, 24 warnings in 111.75s`（rebase 到最新 develop `583e08d0` 后；其中 +89 全部来自新文件，其余用例与 develop 一致，0 failed）；`python -m alembic check` → `No new upgrade operations detected.`（本机共享库先补了 develop 已合入的 `20261263_etl_source_merge`，无 schema 变更）；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → 通过。
- 剩余风险：① 本片没有消费 `PriceBand` 的生产调用方，`basis/gaps` 仅单测覆盖，S5 序列化进 `rejection.price_band` 时要定 Decimal→str 与 `as_of` 格式契约；② 两侧都无约束时 `effective_lo/hi` 为 `None`，S1 定价需按设计 `block("price_band.unavailable")`，不能把 `None` 当 0；③ `matching.price_cage/check_price` 现在只是兼容壳，新代码别再从这里长；④ `alembic check` 对本机共享库版本敏感（本次因库落后一版先做了 upgrade），CI 用干净库不受影响。

### ✅ 已落地：行情观测 MCP 补齐（depth 五档 / auction 单票 / 个股与板块涨速）（2026-12-02）

- 现场（agent 实测）：`quote_get` 只有 14 个报价字段、**没有买卖五档**，而五档数据其实早就在（REST `/market/depth/{code}` 走腾讯 `GetDepth`），只是没包成 MCP；`auction_get` 只有全市场竞价榜且描述写「仅 09:25–09:31 有效」，agent 既查不了单票、窗口外也不知道当日已落库结果可读；「涨速」完全无源。
- `depth_get(code)`：MCP 转发 `GET /api/v1/market/depth/{code}`，复用 `TencentQuoteAdapter.get_depth`（1s 防抖缓存），不改 adapter、不新增源。返回 `bids[]`/`asks[]` 各 5 档（买一→五 / 卖一→五，`price` 价、`qty` **股数**）、`ts`/`source`；停牌或集合竞价前空档返回空数组或 `gap`，不填 0。顺手把 `quote_get` 描述里「返回 bids/asks」的谎报改成指向 `depth_get`。
- `auction_get` 加 `code`：`GetAuction.execute(*, trade_date, page, page_size, code=None)`（`backend/app/marketdata/application/board_history.py:488`）有 code 时走新 `_execute_one` → `SqlSyncRepository.auction_one(*, code, trade_date)`（`backend/app/marketdata/infrastructure/sync_repository.py`，单行 select，行映射复用新抽的 `_auction_row`）；命中返回 `fact.code/rows[0]`，无记录 `gap=auction.empty:<code>`，不报错。REST `/market/auction` 加可选 `code`。**窗口外只读 `auction_daily`，09:30 后不再抓源**（那是连续竞价价，会污染竞价语义）。
- 个股涨速 `speed_get(code, window_seconds=60)`：新用例 `GetStockSpeed`（`backend/app/marketdata/application/get_speed.py`）读 `MinutePort.get_minute_bars(klt=1)`，`speed = P_t / P_{t-window} - 1`，同时给 `speed_per_min_pct`、`price/base_price`、`bar_time/base_bar_time`；`window_seconds` 回显**实际跨度**（停牌/午休缺口会更长），只留最新 bar 所属交易日，最后一根不是今天 → `gap=speed.stale`（仍回 fact）。窗口不足/无数据 → `speed.window_short` / `speed.no_data`。**实时算、不落库、不建表**。
- 板块涨速 `sector_speed_get(code=BKxxxx, window_seconds=120)`：新用例 `GetSectorSpeed` 读 `sector_flow_tick` 最近一拍与 `window` 之前那一拍（新 `sector_flow_capture_at_or_before` + `sector_tick_level`：`avg(change_pct)/count()/sum(amount)` join `sector_member`），成分股涨跌幅**算术平均**（与 `sector_flow_local` 本地板块同口径）求差；动态板块（每日重算成分）不给值 `sector_speed.dynamic_members`，无快照/过期 `sector_speed.empty`/`sector_speed.stale`。板块没有分钟 K 线源，2 分钟采样是现状上限，`window_seconds` 如实回显实际跨度。
- 新增 REST：`GET /market/speed/{code}?window_seconds=`、`GET /market/sector-speed/{code}?window_seconds=`（30–600，`backend/app/marketdata/api/routes.py`，容器装配 `GetStockSpeed(self.primary)` / `GetSectorSpeed(market_repo_scope)`）。三个新工具都进 `MARKET_READ_TOOLS`；`mcp_arguments` 给 `sector_speed_get` 加 `board_code/sector_code → code` 别名；工具数 78 → 81。
- 文档：`docs/mcp-tools.md` 行情类新增 20–22 并把原 20–78 整体 +3 重编号、§八计数改「行情 15 / 合计 81 / 默认可见 64」、`auction_get` 与 `quote_get` 行与参数边界同步；`docs/api-reference.md` 补三个 REST 与 auction `code`；根 `CLAUDE.md` 工具总数 80 → 83。skill 包 `tools-market.md` 因新增内容顶到 10KB 预算，压缩了 dragon_tiger/sector_flow/sector_water/auction/分页几条既有参数边界文案（事实未删，只压表述），`tools-market.md` 回到预算内。
- 验证（真实退出码，worktree 用主 checkout venv + `.env`）：全量 `pytest -q` → **4631 passed / 8 skipped / 0 failed**（基线 4622 passed / 8 skipped，+9 为本片新增用例）；`ruff check app tests` → All checks passed；`mypy` 改过的 8 个文件 → 147 errors 全是既有 union-attr 存量，**新增行 0 error**（新容器属性用非 Optional 注解，没有引入同款告警）；`python scripts/check_docs.py` → 0 error 0 warning。单测覆盖：五档结构、auction 单票命中（断言 `auction_top` 未被调用）/未命中/窗口外语义、个股斜率与实际窗口/缺口/跨日 stale、板块均值差/not_found/dynamic/stale。
- `prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重生成：三个 trading case 的 `full` 多出 `depth_get/speed_get/sector_speed_get` 三行，**`resume` 与两个非交易 case 逐字节未变**（工具段只进 full）。
- 剩余风险：① `depth_get` 是实时上游，腾讯不可达时只有 `gap`，没有库内盘口兜底（`quote_book` 仅部分落库，未接）；② 个股涨速依赖东财 1 分钟实时线，**历史日不能算**，且重启/断连后没有历史窗口；③ 板块涨速受 `sector_flow_tick` 120s 采样限制，请求 30–119s 会落到同一拍（`window_seconds` 如实回显，但分辨率骗不了）；④ 三者都不落库，不产生审计与事件，回看只能靠 agent 自己记笔记；⑤ auction 仍依赖 09:25 那一次采集，错过就整天无数据（失败可见性由同日上一条 changelog 覆盖）。

### ✅ 已落地：执行链现状调研 + 设计（原生止损 / 条件单 / 改单 / 状态机 / 自成交）（2026-12-02）

- 现场：agent 实测反馈 `order_place` 只有 `(code, side, price, qty, reason, confirmed, account_id, idempotency_key)`，没有条件单；止损止盈只是 `system` 的 `risk.stop_loss/take_profit` 提醒链，agent 不醒就没人砍仓；只有单笔 `order_cancel`；委托无 `rejected` 状态、拒码散在 message；breakers 只有 `daily_loss/anomaly_pause/kill_switch`；自成交零实现。本片只做调研 + 设计，**未改任何业务代码**。
- 调研：新增 `docs/design/execution-chain-research.md`，按 `orders.py → matching.py → events.py → risk/breaker/pulse → MCP → docs` 逐段取证，给出执行链现状图、逐项代码锚点、7 条断点、7 条不能动的边界（拒单不入队、成交价=盘口价、T+1、缺数据不填 0、事件同事务等），并记录 `backend/CLAUDE.md` 的 `freeze_all/deleverage/flatten` 属文档承诺未实现。
- 设计：新增 `docs/design/execution-chain.md`，按保命优先排 7 片——S1 原生 OCO、S2 条件单、S3 replace/cancel_all、S4 `order_triggered` 事件、S5 结构化拒因、S6 breakers 枚举/解除、S7 自成交；每片含改动点（文件/模块）、依赖、验收（单元/集成/门禁）、风险。核心决定：触发引擎挂在 `OrderMatcher._run_once` 开头、触发后只调 `place_order`；保护单不写 `position.frozen_qty`，用 `oms_order_trigger.reserved_qty` 逻辑预留；OCO 跨日、按剩余持仓重算；止损默认 `far_limit`，卖价必须用 `effective_band()`（创业板笼子下沿不是跌停价）；只新增 `trading.order_triggered` 一个事件，熔断复用 `risk_breaker` + `risk.anomaly_pause`；kill_switch/撤单/时段/发布窗口的单列。
- 验证：`python scripts/check_docs.py` → **0 error 0 warning**（含新文档 frontmatter、code_anchor 存在性、README 链接）。本片无迁移、无 pytest 变更；设计文档中的测试命令是给实现片的验收清单，未执行。
- 文档：`docs/README.md` 任务路由 + 交易段 + Agent 段登记两篇；`docs/roadmap.md` 增「三·五 执行链待实现」表；`docs/glossary.md` 增「设计拟引入（状态 draft）」术语节（保护单/触发单/条件单/改单/批量撤单/自成交/保护预留/有效价格区间）。
- 剩余风险：①设计中的新表/字段/事件/工具/路由均为拟新增，落地时必须同步 data-model/event-catalog/mcp-tools/api-reference，未同步会被 `check_docs.py` 拦；②创业板笼子、封单量口径、触发时点未做历史回放，需 PR-3 用 `quote_book` 快照验证；③多 worker 下触发认领未压测，当前按单 worker 设计；④`freeze_all` 作用域、条件单能否买、OCO 是否自动扩展保护等 10 个决策待 owner 拍板（design §15）；⑤保护失败/自成交的站内信通道未定，当前走事件订阅。

### ✅ 已落地：唤醒小项——glance 日上限可配 + 订阅 max_severity 过滤（2026-12-02，次日修正语义）

- 现场（agent 实测）：`proactive_glance` 的 `daily_cap=3` 只写在代码常量与事件 payload 里，持仓日想更高频巡检只能改代码发版；订阅只能按类型 / `where` / 静默 / 预算过滤，同一类型里的低级别事件压不住。
- 改法 1（频率归 owner）：`backend/app/core/config.py` 新增 `proactive_glance_daily_cap: int = Field(default=3, ge=1)`（env `PROACTIVE_GLANCE_DAILY_CAP`），`backend/app/main.py:359` 注入 `ProactiveGlance(daily_cap=...)`；`backend/app/identity/application/proactive_glance.py` 的 `__init__` 增加 `daily_cap`（`<1` 启动即 `ValueError`，避免 0 让节律静默失效），`execute()` 的闸、日志与事件 payload `daily_cap` 都改读实际值。均值 `PROACTIVE_GLANCE_MEAN_INTERVAL_MINUTES` 原就有，本片补齐日上限；两者都**不进 budget**——budget 是 agent 自己能写的，防刷不能交给被限流方，最小间隔 `MIN_GAP_MINUTES=30` 仍是常量。默认 3 次 / 90min 不变。
- 改法 2（订阅噪音闸）：`wake_policy.budget.max_severity`（0/1/2，缺省不过滤）。`backend/app/shared/events/domain/matching.py` 新增 `severity_cap()` 与 `MatchOutcome.SEVERITY_CAPPED`，在 `on` / `where` 之后、`targeted_away` 之前比较 severity：只有 `severity <= max_severity` 才放行，P0（0）对任何合法上限都放行、永远保留；设 1 留 P0+P1、丢 P2，设 0 只留 P0。`publish.py` 与 `where` 不匹配同口径直接跳过、不写 `subscription_skip`（事件照旧落库）；`admin.py` 重放记 `skipped` 原因 `severity_capped`；`subscription_covers()` 的探针抹掉该键，避免清单页把已订阅类型误报成未订阅。脏值（字符串 / 越界 / bool）按「不过滤」降级。
- 契约：`SubscriptionBudgetBody` 加 `max_severity: StrictInt | None`（0–2，显式 `null` 删键），`_validate_budget` 同口径校验；MCP `subscribe_update` 描述、`install_docs` 接入文档同步。无迁移、无表结构变更。
- 测试：新增 glance 配置生效 / 非法上限、severity 超上限丢弃 / 上限内放行 / 只留 P0 / 脏值降级、`max_severity` 校验与探针等用例。相关 7 文件 `pytest` → **158 passed**；全量（带主 checkout `.env` 真库）→ **4644 passed / 8 skipped / 0 failed**；`ruff check` 改动文件通过；`mypy` 改动文件无新增错误（存量 38 errors 不变）；`check_docs.py` → 0 error 0 warning；前端 `tsc -b` 通过。
- 文档：`event-catalog` / `event-subscription-flow` / `api-reference` / `mcp-tools` / `data-model` / `agent-onboarding` / `agent-wake-flow` / `collection-schedule` / `design/random-proactive-wake` 与前端事件目录描述同步。
- 语义修正（2026-12-03）：初版按任务字面实现成 `min_severity` **数值下限**，而本仓库 severity 数值越小越紧急（0=P0 / 2=P2），导致「设 2 只留 P2、设 1 丢 P0」，与「过滤噪音」的直觉相反。已改为 `max_severity` **上限**语义：设 1 留 P0+P1、丢 P2，设 0 只留 P0，P0 永远保留；`MatchOutcome` 原因码同步改为 `severity_capped`，未合并前无兼容负担。
- 剩余风险：①owner 前端预算编辑器还没暴露 `max_severity`，目前只能走 REST `PATCH …/subscription/budget` 或 MCP `subscribe_update`。②`daily_cap` 只由服务端 env 调，agent 不能自助改频（与既有防刷口径一致）。③`max_severity` 按数值上限实现、不区分「急」与「吵」，若将来 P0/P1 都算「必须叫醒」而 P2 是噪音，本语义已符合；若要更细的分级过滤需另做策略。

### ✅ 已落地：竞价采集失败可见性（task_run error + gap 落表 + 事件）（2026-12-02）

- 现场：137 上 09:25 竞价采集因东财被封失败，`task_run` 仍记 `ok`、`market_data_gap` 无行、无事件，agent 直到人肉核对才发现当天缺竞价。
- 改法 1（末次失败判定在用例内）：`backend/app/marketdata/application/collect_auction.py` 新增 `AUCTION_DATA_POINT="auction"`、结果字段 `failure`；09:31 之后的新轮次先判交易日，再 `has_auction(trade_date)`：当天已有行 → 仍 `outside_auction_window`（不误报），无行 → `skipped="window_missed"` + `failure` 文案，并**不调用源**（09:30 后重抓是连续竞价价，不能回填）。窗口内瞬时失败（`fetch_failed`/`empty`）保持可重试、不记缺口；`auction_source=None` 视为确定性失败（`reason="source_unavailable"`），因为重试不会恢复配置。
- 改法 2（调度器认 failure）：`backend/app/system/application/scheduler.py` 新增 `_terminal_failure(fact)`；`_run` 在记录 `_done` 后若 fact 带非空 `failure` 就 `_record_end(ok=False, error=failure)`，确定性失败不重试（与 `_needs_another_round` 的分工：那个管窗口内重试，这个管窗口外的终局）。
- 改法 3（gap 落表）：`CollectAuction._record_gap` 复用 `GapRecorderPort.record`，写 `data_point="auction"`、`error_type="all_sources_failed"`、`source=''`、`detail={reason, endpoint_id, window, served_from:"scheduled_sync", note:"竞价窗口过期不可回填…"}`。事件类型**复用 `system.data_gap`**（`backend/app/shared/events/domain/catalog.py` 已有，语义正是「调度数据点全源失败首次入缺口表」，`SqlGapRecorder` 在 `attempts==1` 时发），未新建同义类型（铁律）；`error_type` 选 `all_sources_failed` 而非 `empty`：竞价只有东财一源、到窗口关都没拿到等价全源失败，且数据健康对 `all_sources_failed` 判 fail、对 `empty` 只判 warn。
- 契约改动：`AuctionRepositoryPort` 增加 `has_auction(*, trade_date)`（`backend/app/marketdata/domain/ports.py`），`SqlSyncRepository` 用 `SELECT EXISTS` 走 `ix_auction_daily_date_amount` 日期前缀，`TemplateAdapter` 补 stub；`main.py:673` 注入 `gap_recorder`。无迁移、无表结构变更。
- 测试（真实退出码）：`pytest tests/test_collect_auction.py tests/test_scheduler.py -q` → **32 passed**。新增用例：窗口关后无数据 → `window_missed` + failure + gap（且 `source.calls==0`）、窗口关后已有数据 → 不误报、09:25 前 → 不记缺口、窗口关后非交易日 → 不算失败、源未配置 → 终局失败 + gap、调度器对带 `failure` 的 fact 记 error 且不重试。`ruff check app tests` → All checks passed；`mypy` 改动文件 → 与基线同为存量错误（`sync_repository.py`/`main.py` 老行），改动处 0 新错；全量 `pytest -q`（带主 checkout `backend/.env` 的真实库连接）→ **4616 passed / 8 skipped / 0 failed**（基线 4611 passed / 8 skipped，+5 为本片新增用例）。
- 文档：`docs/collection-schedule.md` 竞价节补「失败可见性 / 为什么不能回填」，`docs/data-model.md` 与 `docs/event-catalog.md` 补竞价缺口口径（`data_point=auction` 的例外与事件去重）。
- 剩余风险：①进程在 09:31 后重启时，error 的 `task_run` 不会恢复 `_done`，会再跑一次终局（attempts+1、再记一条 error；事件由 `dedupe_key` 去重，agent 不会重复收到）；②竞价缺口行永不放 `resolved_at`（不可回填），管理端/日终守卫只看当日未解决行，不会误报历史，但该行会保留到 30 天 `gap-purge` 之外——`gap-purge` 只删已解决的，这条会一直留着，属预期；③本次未改「空源/空表」以外的失败分类（`fetch_failed` 仍不细分 `blocked`/`timeout`），窗口内瞬时失败依旧只在 `gaps` 明细里可见。

### ✅ 已落地：事件主体 `datasource` 补中文标签（2026-12-02）

- 现场：`test_labels_inventory::test_event_subject_labels_cover_real_database` 红——真库 `event.subject_type` 出现 `datasource`（`system.data_gap` / `system.source_recovered`），`frontend/src/lib/labels.ts` 只有 `datasource_endpoint`。
- 判断：不是脏数据。`subject_type="datasource"` 由 P2 起在 `backend/app/marketdata/infrastructure/container.py` / `gap_recorder.py` 写入，属代码级契约缺口（后端先加值、前端标签没跟上），测试只是在数据出现后变红。
- 改法：`EventSubjectType` 加 `datasource`，`EVENT_SUBJECT_LABEL` 加「数据源」。
- 验证：前端 `npm run typecheck` 通过；全量 `pytest -q` 中该测试转绿。

### ✅ 已落地：develop 8 条既存 pytest 失败分诊，测试侧修 7 条（2026-12-02）

- 现场：`origin/develop`（74a2ffa8）全量 `pytest -q` = **4604 passed / 8 failed / 7 skipped**。逐条复现后确认没有交易/采集逻辑回归，7 条是测试自身假设问题：
  - `test_datasource_registry` 3 条 + `test_sync_source_ports` 1 条：`Settings()` 会读 `backend/.env`，本机把 `SOURCE_ROUTING_MODE` 设成 `routed`，而这几条守的是「代码默认装配与 P1 一致」。测试显式钉 `source_routing_mode="legacy"`，不再受运行环境影响。
  - `test_etl_source_merge_migration`：单独跑绿、全量跑偶发 `Event loop is closed`。全局 `get_engine()` 池里留着别的用例 `asyncio.run()` 建在已关闭 loop 上的连接。测试改用专用 `NullPool` engine + `dispose()`。
  - `test_query_param_contract::test_ratio_fields_stay_within_unit_range`：688845 于 2026-12-02 上市，`change_pct=3.0413`（+304%）是无涨跌幅限制期的合法 ratio；`securities` 主数据不带交易所 `N`/`C` 前缀，原判据只看名称会误报。改为按「最新交易日前 7 个自然日内上市」的代码集合豁免上界，名称前缀仍保留兼容。
  - `test_skill_package::test_every_reference_stays_within_the_size_budget`：`wake-flow.md` 10421 字节超 10KB。`_section` 按同级标题截断，子节本来就没进包；包内状态流转的 mermaid 图对 agent 无动作价值，渲染时剔除（8714 字节），原文仍留在 `docs/agent-wake-flow.md`。
- 验证：全量 `pytest -q` → **4611 passed / 8 skipped / 0 failed**；改动文件 `ruff check` 通过；`mypy` 无新增错误；前端 `npm run typecheck` 通过；`check_docs.py` 0 error 0 warning。
- 剩余：`datasource` 事件主体缺中文标签是代码级契约缺口，单独 PR 修（见同日前一条记录）。

### ✅ 已落地：修「发布版本只出现一次」被示例 IP 误报（2026-12-02）

- 现场：listener 版本 bump 门禁之后，后端全量 `1 failed / 544 passed`，唯一红的是 `tests/test_listener_distribution.py::test_release_version_has_single_source`——它拿 `__version__`（`1.2.3`）在 `backend/app/**/*.py` 里做裸子串扫描，命中了 `core/config.py` 与 `shared/net/edge.py` 注释里的示例 IP `1.2.3.4`。测试写得窄，不是代码 bug。
- 改法选 (a) 词边界匹配，不改示例 IP：测试应该精确匹配「版本号 token」而不是让合法示例 IP 迁就断言。新增 `_release_version_hits()`：`(?<![\d.]){re.escape(__version__)}(?!\d|\.\d)`——前面不能是数字或点，后面不能紧跟数字或 `.数字`，于是 `1.2.3.4`、`1.2.30` 都不算，`__version__ = "1.2.3"` 仍被抓到。
- 验证（真实退出码）：`pytest tests/test_listener_distribution.py -k release_version -q` → **2 passed**（新增 `test_release_version_scan_ignores_dotted_quad_examples` 覆盖 `1.2.3.4`/`1.2.30` 不命中）；`ruff check app tests` → All checks passed；`mypy tests/test_listener_distribution.py` → Success；`check_docs.py` → 0 error 0 warning。
- 后端全量 `pytest -q`（`EXIT:1`）：**4604 passed / 8 failed / 7 skipped**。8 条全在未改动模块且与版本断言无关，属 develop 既存失败：`test_datasource_registry` 3 条（期望 `LegacyQuoteFailover`，实际 `RoutedQuotePort`）、`test_sync_source_ports` 1 条（同上容器装配）、`test_etl_source_merge_migration` 1 条、`test_labels_inventory` 1 条（共享真库里别的会话写入 `datasource` 枚举）、`test_query_param_contract::ratio` 1 条（真库 ranking 数据口径）、`test_skill_package` 1 条（`wake-flow.md` 10421 字节超 10KB 预算）。本改动只动一个测试文件与文档，不可能影响这些断言。

### ✅ 已落地：agent 工具参考文档 4 处口径修复（2026-12-02）

- 背景：agent 读技能包 `references/tools-*.md` 与 `trading-discipline.md` 形成下单/风控判断，原文与代码、线上不一致会直接误导。这一片只改文档源头（`docs/risk-control.md`、`docs/mcp-tools.md`、`docs/architecture.md`），技能包在构建期重新切片即生效。
- ① **mandate 统一 ratio**：`docs/risk-control.md` §三 表默认值由百分数 20/100/3 改为 `0.20（20%）`/`1.00（100%）`/`0.03（3%）`，并加注三档 `*_pct` 传小数比例、`max_trades_per_day` 是整数笔数；`docs/mcp-tools.md` 的 `account_query` 行回显 `rules.mandate` ratio + 百分数双口径，§二之一 配置表同步。依据：`backend/app/core/config.py:262-265` 默认 `0.20/1.00/0.03/5`，`/agent/me` 与账户 rules 均原样回显 ratio，`backend/app/identity/api/install_docs.py:401-407` 早有正确口径。playbook `sizing_pct` 是百分数（`backend/app/strategy/domain/models.py:187-192`，20 = 两成仓），未动。
- ② **删过时段落**：`docs/mcp-tools.md` 交易类硬约束里「幂等键属于 REST 层（Idempotency-Key 请求头），MCP 不暴露该参数」删除——`order_place` 实际已收 `idempotency_key`（`backend/app/agent/api/mcp_server.py:514`，有值即塞 body）。
- ③ **委托状态枚举**：`docs/mcp-tools.md` 补「`status` 只有 5 种」及与 `trading.order_*` 事件的对应；据代码明确 `rejected` 是前置拒单**事件**不是委托状态（无 order_id），`accepted` 不存在（`submitted` 即已受理）。依据：`backend/app/trading/domain/models.py:36-50`、`backend/app/shared/events/domain/catalog.py:36-40`、`docs/event-catalog.md` 订单事件表。`docs/architecture.md` 原「订单只有 4 种状态」同步为 5 种（补 `expired`）。
- ④ **`auction_get` 描述**：标清当日数据只在交易日 09:25–09:31 竞价窗口采集一次、历史交易日可查、当日未采到（窗口开始前或采集失败）返回 gap `auction.empty`。依据：`backend/app/marketdata/application/collect_auction.py` 窗口常量与 `backend/app/main.py:685` 的 09:25:05 调度；`GetAuction` 在 `total==0` 时返回 `auction.empty`。注意 09:31 之后当天数据已落库可查，不能写成「窗口外取当日一律 gap」。
- 验证：`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**。纯文档改动，无代码、迁移、数据变更。
- 与任务单的偏差：任务单要求补 7 态（含 `accepted`/`rejected`），代码与事件目录只有 5 态且无 `accepted`；按「事实以代码为准」写成 5 态 + 拒单事件，未虚构状态。`quote_get` / `pool_get` 两处按计划留待盘中复验后另做。

### ✅ 已落地：LHB 席位收益在 adj_close 缺失时回退 close（2026-12-02）

- 现场（#251 后续）：`seat_events_with_returns` 算出的 `ret1/ret3` 恒 NULL，导致 `lhb_seat_stats` 的 `ret1_mean/ret3_mean/win1` 全是 NULL，收益补齐无从生效。
- 根因：计算侧只对**基准日**做了 `adj_close` 缺失回退 `close`，**后续日**仍写死只读 `adj_close`（`backend/app/marketdata/application/lhb_stats.py` 旧 374-387 行）；而 `kline_daily.adj_close` 全库 0 非空值——采集链 `CollectDailyKline` 只落原价主列，`upsert_kline_daily` 的 rows 与 `DailyBar` 都没有 adj 字段，迁移 `20261119_cffde048cd01` 只加列不写值，东财 `get_daily_kline` 固定 `fqt=0`、腾讯固定 `fq=""`。所以「下一根 bar 的 adj 为 NULL 就放弃」必然命中。
- 取舍：**选 b（计算侧回退），不落 adj_close**。理由：①源侧确有 fqt=1/qfq 能力，但 qfq 锚定抓取当日，存量行在下次除权后就过期，新旧行混用会算出假收益；②只给未来行写 adj 仍需回填才修历史，而回填要 owner 点头；③原价是唯一事实，docs/data-model.md §kline_daily 已定「raw 主存、adj 派生」；④docstring 与文档本来就承诺「缺失回退 close」，属实现漏了半截。**不做一端 adj 一端 close 的混算**：`_return_basis()` 要求基准日与后续日都有 `adj_close` 才用复权价，否则两端统一 `close`，避免回填到一半时把除权跳空算成涨跌。
- 改法（`backend/app/marketdata/application/lhb_stats.py`）：新增 `_return_basis` / `_pair_return`，`ret1`/`ret3` 各按同一口径取价；`next_lianban` 不变（本来就只用未复权 close）；`refresh_seat_stats` 的 evidence 改为「adj_close，缺失回退 close」。契约文档 `docs/data-model.md` §席位刷新口径补「单笔两端同口径」判定。**无迁移、无采集改动、未动任何真实数据。**
- 测试（真实退出码）：`pytest tests/test_lhb_stats.py tests/test_lhb_alias.py tests/test_lhb_payload.py tests/test_lhb_seat_tags.py tests/test_lhb_seed.py tests/test_lhb_sync_window.py -q` → **56 passed, 1 skipped**（skip 是写库用例，需 `ARENA_TEST_WRITE_DB=1` 一次性库）。新增 5 条：全 NULL 用 close 算 T+1/T+3、两端有 adj 用复权价、基准日有 adj/后续无时统一回退 close（防混算）、无可用价保持 None、基准价 0 保持 None。`ruff check` 改动 3 文件 → All checks passed；`mypy` 改动源文件与 HEAD 基线 worktree 逐行 diff → 两侧均 9 errors（存量，行号平移），**0 新增**。
- 历史回填步骤（**留给 owner 决定，未执行**）：①确认本 PR 已合入并部署；②在目标库上先 `cd backend && python -m scripts.backfill_lhb_seat_stats --dry-run` 核对窗口/席位数与收益非空；③确认后 `--apply` 重算 `lhb_seat_stats`，随后 `seat-stats` 每日 20:05 任务自然接棒。前置：`lhb_seat` 与 `kline_daily` 覆盖同一窗口（90 个日历日），且只写 `n_buy>=8` 的 active 席位。
- 剩余风险：①回退到 close 后，除权除息日（送转/分红落在 D→D+3 内）的收益会偏，LHB 事件股窗口短、概率低但非零；②真实复权口径要等采集侧落 adj 且历史回填完成，届时同一函数会自动切到 adj（两端齐才切）；③写库用例与 `test_lhb_seed` 依赖可连的 PG，本次 seed 用例在外层事务回滚、未留脏数据。

### ✅ 已落地：`sync_runner --what kline` gap 分支重复 as_of 关键字崩溃（2026-12-02）

- 现场：137 上 `--what kline` 在「gaps 非空且 inserted==0」（重复跑 / 周末 / 上游挂）时抛 `TypeError: got multiple values for keyword argument 'as_of'`，gap 分支整段记账中断。137 当时热修（`{**payload, "as_of": ...}`，备份 `.bak-asof-20261202`）但不在 git。
- 根因：`DailyKlineCollectResult.to_payload()`（`backend/app/marketdata/application/collect_daily_kline.py`）已经带 `"as_of"`（北京时间 ISO 串），`sync_runner.py` 的 `missing(gap, ..., as_of=collected.as_of, **payload)` 又显式传同名关键字，Python 直接拒绝。
- 改法（与 137 热修语义一致）：`gap_extra = {**payload, "as_of": collected.as_of}`，用 `collected.as_of`（datetime）覆盖 payload 里的字符串；其余 payload 字段照常进 `extra`。`ok` 分支 payload 是位置参数（fact），没有冲突。
- 验证（真实退出码）：新增 `tests/test_sync_kline_gap_path.py` 两例（gap 路径不抛 + `gap_recorder.record` 记账 + payload 字段完整；ok 路径对照）→ 2 passed；`pytest tests/test_sync_kline_gap_path.py tests/test_batch_routed_ports.py tests/test_sync_source_ports.py tests/test_seal_snapshot_slot.py tests/test_sync_extras_dirty_codes.py -q` → 35 passed / 3 skipped；`tests/test_collect_daily_kline.py tests/test_tencent_daily_kline.py` → 49 passed；`ruff check` 改动文件 → 通过；`mypy` 检查的两个文件无任何报错（存量 137 errors / 25 files 均在未改动文件）。
- 同类隐患：全仓 `missing()/ok()/ToolResult(... **payload)` 仅此一处；AST 扫「dict 字面量展开 + 显式同名 kw」0 命中；`_request(**kwargs)`、`body.model_dump(...)` 两处人工核对无关键字重叠。
- 剩余风险：137 生产热修与 develop 修复语义相同但不在 git，需在下次发布/重启时用 git 版本替换。

### ✅ 已落地：wake.done 过期回执按 run 幂等拒绝（item 398 后续，2026-12-02）

- 背景（item 398 / PR #250）：`/api/v1/agent/wake/done` 的过期回执当时报两种错——普通轮带 `expected_run_id` → 409 `wake.run_replaced`，批次轮带 `run_id` → 422「此回执的运行编号已失效」，listener 只能吞日志刷屏。更糟的是**不带 run 身份**的老回执按 `session_id` 收尾，会把平台已重投后正在跑的新一轮事件流关掉、把 wake 落 `done`。owner 拍板：按 run_id 幂等拒绝 + 旧包丢回执。
- 服务端（`backend/app/shared/events/api/routes.py` + `application/wake.py`）：
  1. `wake_done` 先做 agent 归属校验（403 `wake.not_owned` 保留，跨 agent 是审计事件，不静默吞）→ 锁 wake 行 → 重读当前 run → 用 `expected_run_id`（普通轮）或 `run_id`（批次）比对。判据 `expired = current is None or current.id != receipt_run_id or (wake is not None and wake.status != "done" and current.state != "running")`，命中即回 200 `{run_closed: false, idempotent: true, run_expired: true, reason: "expired"}` 并提前返回——**不进 `record_results`、不进 `CompleteWake`**，当前 run 与 wake 一个字节都不动。三态与 item 398 的 batch 口径一致：owned 正常收尾 / expired 幂等拒绝 / foreign 403。
  2. 新增 `expired_receipt_fact()` 作为唯一过期回执形状；`CompleteWake.execute` / `RequeueUnexecutedWake.execute` 增 `expected_run_id` 参数与同款守卫（防御纵深：否则旧 listener 一句「上游拒绝」就能把新一轮重新塞回队列）。
  3. 重复 done（run 已终态、wake 已 `done`）仍走原幂等分支，保留实测 token 用量的补写（item 224）。
  4. 不带 run 身份的回执仍按 session 收尾（老包没有这个信号，兼容不能断），风险见下。
- listener（`backend/app/agent/listener/client.py` + `daemon.py`，版本 1.2.3）：`ArenaClient.done` 把「过期回执」归一成已丢弃——新平台 200 + `run_expired`，旧平台 409 `wake.run_replaced` / 422 那句文案（错误信封的机器码在 `data.code`，文案只在兜底时看 `message`/`detail`），返回 `{"run_closed": false, "run_expired": true, "idempotent": true}` 且不上抛、不重试；`done()` 改用 `_shared()` 复用连接（也便于测试注入）。批次轮拿到 `run_expired` 后不写 `done`/`error`，不替新一轮发言。
- 契约文档：`docs/agent-wake-flow.md` 新增 §1.4.2（三态表 + 判定顺序 + listener 策略 + 遗留风险），§1.4 末句改为「带 run 身份的回执按 run 判归属」；`docs/api-reference.md` `/agent/wake/done` 补过期语义；`docs/agent-listener.md` §8 补「过期回执不发言」。
- 验证（真实退出码）：
  - `pytest tests/test_event_hub.py tests/test_wake_untried.py tests/test_wake_timeout_retry.py tests/test_subscription_delivery_history.py tests/test_argument_guard.py tests/test_listener.py tests/test_listener_version_bump_gate.py -q` → **186 passed**（改前同一组合曾 185 passed + 1 failed：`test_subscription_delivery_history` 断言过期回执 422，已按新口径改为 200 + `run_expired`）。
  - 新增用例：`test_event_hub.py::test_expired_done_receipt_never_closes_the_current_run`（过期回执返回过期事实、新 run 仍 running、wake 仍 running，再用新 run_id 正常落终态）、`::test_expired_unexecuted_receipt_cannot_requeue_the_new_round`；`test_wake_untried.py::test_expired_batch_receipt_is_idempotent_and_spares_new_round`（真库：批次过期 200 幂等 + retry run/wake 不受影响 + retry 正常收尾）；`test_server_prompt_snapshot.py` 的 409 断言改 200 并查库断言新 run 仍 running；`test_listener.py` 三条（错误分类、409/200/422 三种回执的丢弃、批次轮不写 done/error）。
  - `ruff check` 改动 10 个文件 → `All checks passed!`；`mypy` 4 个源文件与 HEAD 基线 worktree 逐行 diff → **0 新增**（两侧均 150 errors / 23 files，存量）。
  - `python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_listener_version_bump` → 通过（1.2.2 → 1.2.3）。
- 剩余风险：
  1. 不带 run 身份的回执（老 listener、无 `prompt_protocol`/`requires_snapshot` 的纯文本轮）仍无法与当前轮区分，按 session 收尾的老路径还在；彻底关掉要等老包升级后统一带 `expected_run_id`，再加最小 listener 版本门禁把更老的包判 `outdated`。
  2. listener 仍会为过期回执发一次请求（旧平台的 200 可能只是幂等空转），只能事后丢弃，事前无法知道平台是否换过 run。
  3. `get_run_by_session` 语义未改（优先最新 running，否则最新一条），MCP 的 `wake_done` 工具仍不带 `expected_run_id`；若 agent 在过期轮里直接调 MCP `wake_done`，按 `run_id` 判也走同一条过期守卫，但没有普通轮的 `expected_run_id` 通道。

### ✅ 已落地：聊天正文在「思考/工具调用结束」后消失（流式→落库交接）（2026-12-02）

- 现场（owner）：「思考，和工具调用结束后，本来显示正文的，突然消失看不到正文，刷新一下才出现正文」，怀疑是之前做的 outcome 参数。
- 先排除 owner 的怀疑：**不是 outcome**。聊天正文显隐链路（`frontend/src/lib/turn-events.ts` / `components/chat/agent-chat.tsx` / `message-bubble.tsx`）根本没有 `outcome` 字段；`outcome` 只用于 `wake_done` 的 noop 判定（`backend/app/agent/listener/daemon.py:2428-2442`），且 `ctx.origin.startswith("human:")` 明确排除人工对话轮。实库核对（`agent_conversation_events` 最近批次）：reset 只在轮次开头 / 复用失败降级 / noop 收尾出现，人工轮没有中途 reset——唯一会「清空已渲染正文」的事件也没有落在人工轮上。
- 真实根因：**交棒时机错在「状态」而不是「数据」**。正文在绝大多数轮次里只存在于 `done.payload.text`（服务端没有 `text`/`delta` 事件；实库 turn-run-6246 是少数有 delta 的长轮，done 与 delta 拼出的正文都是 771 字），而旧 `showStream` 在 `done`（且非 partial）那一刻就把整块流式气泡摘掉，落库消息又要等 `/chat/messages` 下一跳才进 `items`——中间那段页面上既没有流式气泡也没有落库气泡，正文连同思考块、工具卡整块消失；刷新时首屏直接读 `/chat/messages`，所以「刷新一下就有了」。下面是让这段空白从「一闪」变成「不刷新看不到」的三个同源缺口：① `useTurnStream` 在 `batchId` 变 null（规则唤醒轮 `/chat/active-turn` 结束即回 null）时 `setState(IDLE_TURN)`，交接前把 `stream.text` 抹掉；② `activeBatchId` 变空后 `activeStream` 为 null，状态还在也渲染不出来；③ 全局 `refetchOnWindowFocus: false` + TanStack 默认失焦即停 `refetchInterval`：正常情况 `done` 会主动 invalidate `/chat/messages` 拉回落库消息，但只要 SSE 断流没收到 `done`（`turn-stream.ts` 收到 `end` 就收尾、没有续传），失焦页面上就再没有下一次轮询，正文要等回焦或刷新才回来。
- 改法（只动前端，不动任何接口契约）：
  1. 新增 `frontend/src/lib/chat-stream-handover.ts` 的 `streamTail()`：交接看数据不看状态——本轮 agent 气泡没落库前，流式气泡一直顶着（`done` 也算，`error` 让位给 `TurnFailureRow`），落库那一刻才退场；`activeBatchId` 为空且 `done` 时允许沿用 stream 自己的 batchId 收尾。
  2. `frontend/src/components/chat/agent-chat.tsx`：`showStream` 改由 `streamTail(...)` 决定（旧的 `status === "done" && partial` 特例被自然覆盖），`hasContent` 覆盖正文/思考/工具卡/blocks/未知事件。
  3. `frontend/src/lib/agent-queries.ts`：`useTurnStream` 在 `batchId` 变 null 时**不再清屏**（终态留着等交接），换成换 `agentId` 时清；`useChatMessages` 加 `refetchIntervalInBackground: true`。
- 验证（真实输出）：
  - `frontend/src/lib/chat-stream-handover.test.ts`：13 条纯函数用例（done 未落库仍可见 / 落库后交棒 / 规则唤醒轮 active-turn 先回 null / error 让位 / 换 batch 不串味 …）全绿。
  - `frontend/src/lib/chat-stream-handover-render.test.ts`：SSR 直接渲染 `AgentChat`（气泡组件换空壳），5 条接线用例全绿；**把 `showStream` 临时改回旧表达式后其中 2 条立刻红**（done 未落库、规则唤醒轮），确认是真回归测试。
  - `npm test` → **299 passed / 0 failed**；`npm run lint` → 存量 14、**新增 0**；`npm run typecheck` 绿；`npm run build` → `✓ built in 9.37s`。
- 剩余风险：① 正文落库前若 `/chat/messages` 连续失败，流式气泡会一直挂着（比一块空白好，但会挡住输入框上方的提示）；② 流式正文与落库正文仍有 ≤1 个轮询周期的「同一段话先流式、后落库」的两次渲染，视觉上只是替换不是重复；③ `done.payload.text` 被截到 4000 字时，超长回复的落库正文比流式短，属后端既有口径，本次未动。

### ✅ 已落地：龙虎榜别名覆盖扩充 + 收益字段补齐 + 标签阈值校准（2026-12-02）

- 背景（真实库，2026-12-02）：近 90 天 `seat_type=normal` 活跃席位 3,224 个，`lhb_seat_alias` 只覆盖 182 个（5.6%）；头部 top50 覆盖 22、top100 覆盖 40。别名断链导致席位归一/资金画像在头部活跃席位上大面积缺失。
- 别名覆盖：
  1. 新增 `backend/app/marketdata/application/lhb_alias.py`：`derive_seat_alias()` 从营业部全名剥「券商简称 + 营业部地名」（去「(中国)」、营业部/营业厅后缀、`分公司`→`分`），`alias_candidates()` 按 `(事件数 desc, 买入额 desc, seat_code)` 取头部未映射席位——**先截 top100 再过滤已映射**，保证「top100 全覆盖」可核对。
  2. 新增只读巡检 `backend/scripts/lhb_alias_coverage.py`：打印活跃席位覆盖、top50/100/200 缺口与候选；`--write-seed` 把候选追加进 `lhb_seed.json`（不写数据库）。
  3. `lhb_seed.json` 升 version 2，新增 60 条 `lhb_seat_alias` + 60 条 `lhb_alias_seat`（286→346 / 287→347），top100 缺口在种子里清零。新增行统一 `source=auto:seat_name`、`confidence=0.3`、`style=null`、note 写明「非游资身份，待人工确认」；**不生成** `lhb_alias_profile`，curated 画像仍是 93 个，避免营业部名稀释游资画像。
  4. 为什么不自动补 profile：`alias_profiles()` 只更新 `existing` 里已有的别名，自动生成的画像没有行为统计与人工描述，进 `/lhb/profiles` 会被误读成「游资」。
- `ret1/ret3/win1`：查库确认三列自迁移 `20261119_e4764879e186` 起已存在，`seat_stats()` 按 `adj_close` 算 T+1/T+3、`win1=ret1>0` 占比，`upsert_seat_stats`/`latest_seat_stats`/`alias_profiles` 均已写入与输出（别名级按成员 `n_buy` 加权）。真实缺口只有 `LhbSeatStatsRow.to_payload()` 漏了 `win1`，已补；新增 `alias_profiles()` 加权聚合单测（ret1 0.025 / ret3 0.05 / win1 0.55 的 10:30 加权案例）。**无迁移**。
- 标签阈值（184 行实测）：
  - 席位「高连板」`_TAG_LIANBAN` 0.08→0.12：旧阈值命中 69 家（37.5%），而 `lianban_hit` p75 才 10.7%，8% 已不构成「高」；12% 命中 42 家（22.8%），接近旧版 48/184（26%），p90=16.7% 才落在头部。
  - 别名 grade 切分 70/60/50→65/55/45：旧切分下 92 个有分画像最高 69.8，**A 级不可达**；新切分 A6/B12/C25/D50，与席位 S3/A16/B38 的头部比例同量级。`_alias_grade` 提为公开 `alias_grade()` 以便直接测边界。
  - 未改：高溢价 1.6%（40 家，22%，p75 1.4%/p90 3.1%）、单票型 hhi 0.5（5 家）、出货型 `n_sell>=n_buy`（37 家）、别名高胜率 0.53（15 家）、大资金 200 亿（9 家），命中率都在合理区间。
- 验证（真实退出码）：
  - `python -m scripts.lhb_alias_coverage --head 100` → `截至 2026-12-02 … 活跃席位 3224，已映射 182；top50 缺 28 / top100 缺 60 / top200 缺 148；可派生别名缺口 60`；`--write-seed` → `lhb_seat_alias=60 / lhb_alias_seat=60`，二次执行 → `0 / 0`。把种子里的 auto code 并进已映射集合后再算 top100 → **仍缺 0**。
  - `pytest tests/test_lhb_alias.py tests/test_lhb_stats.py -q` → **39 passed, 1 skipped**；再加 `tests/test_lhb_seed.py`（需 `DATABASE_URL`）→ **41 passed, 1 skipped**（跳过的是需要 `ARENA_TEST_WRITE_DB=1` 的写库用例）。
  - `ruff check` 改动 8 个文件 → `All checks passed!`。
  - `mypy` 改动文件无新增错误：`lhb_stats.py` 9 处、`test_lhb_stats.py` 1 处存量错误与 `HEAD` 临时 worktree 基线逐行一致（`rows` 重定义、`_avg_weighted` 的 int 权重等未改动行）。
  - `python -m scripts.check_source_catalog` → 未改数据源目录，仍绿（6 sources / 28 endpoints / 25 capabilities）。
- 剩余风险（需 owner 拍板）：
  1. 60 个新别名是**展示别名**，不是游资身份；哪些营业部值得升级成「章盟主」这类真名号、需要人工补 `lhb_alias_profile`，得 owner 定。
  2. 新别名在 `lhb_seed.json` 里，共享库要等下次启动 `seed_lhb_reference()` 才插入（ON CONFLICT DO NOTHING）；本片未直接写共享 DB，所以线上覆盖率在重启前仍是 182。
  3. top200 仍有 147 个未映射（本次只补 top100）；继续扩会稀释人工复核价值。
  4. 阈值调整是口径决策：高连板 12%、别名 grade 65/55/45 若 owner 认为偏松/偏紧，改常量即可，测试会盯边界。

### ✅ 已落地：20261263 etl_source→source 搬值迁移 + amount 存量补空扩范围（2026-12-02）

- 问题：①137 侧手工列 `etl_source` 换到 develop 的 `source` 列时只做了 DDL 改名，值丢了——11-30 / 12-01 两天共 11147 行的 `source` 落 NULL；②P5.4 的「只补成交额」upgrade 是 `ON CONFLICT ... DO UPDATE SET amount=excluded.amount WHERE amount IS NULL`，只在「同一行被重新回补」时生效，混源回补先写进来的存量腾讯行（amount 恒 NULL）永远补不到。
- 修法：
  1. 新迁移 `backend/alembic/versions/20261263_etl_source_merge.py`（`down_revision = "20261262_market_data_gap"`，develop 当前单头）：`upgrade` 对 `kline_daily` / `index_kline` **先搬值再删列**——若 `etl_source` 存在，`UPDATE ... SET source = etl_source WHERE source IS NULL AND etl_source IS NOT NULL`，再 `DROP COLUMN etl_source`；没有该列的环境（develop / 新库 / 隔离 smoke schema）no-op。`downgrade` 重建 `etl_source` 并从 `source` 回填。列探测走 `sa.inspect(bind)` 且不传 `schema="public"`，兼容 `scripts/alembic_roundtrip_smoke.py` 的隔离 schema。
  2. `CollectDailyKline` 快照分支拆成两批：坏占位（`_zero_placeholder`）走 `repair_zero=True` 整行修复；「行正常、只缺 amount」走新增 `_amount_gap`，按默认 upsert 只补 amount。判据 `amount IS NULL AND volume > 0 AND close > 0`，腾讯行不再因为 `amount IS NULL` 被当成坏占位。
  3. 新增 `backend/scripts/backfill_kline_amount.py` + `SqlSyncRepository.kline_amount_gap_dates(beg, end, codes)`：扫历史存量空洞，按代码取 `[min, max]` 区间只把命中空洞的 bar 交给默认 upsert；`--dry-run` 只统计，单只失败记 `failed` 继续。
- 触发条件与幂等：补过的行 `amount` 非空，`WHERE amount IS NULL` 不再命中；`OHLC / volume / change_pct / source` 都不动。`source` 语义不变——补 amount 是跨源混合，但 `source` 记整行主列真实来源，`mixed-backfill` 只作历史坏行兜底标记，新数据仍写真实源（eastmoney / tencent / sina）。口径已写进 `docs/data-model.md` kline_daily 段。
- 验证（真实退出码）：
  - `ruff check` 7 个改动/新增文件 → `All checks passed!`
  - `mypy scripts/backfill_kline_amount.py app/marketdata/application/collect_daily_kline.py` → `Success: no issues found in 2 source files`（`sync_repository.py` 的存量错误与本次改动无关，未新增）。
  - `pytest tests/test_collect_daily_kline.py tests/test_etl_source_merge_migration.py tests/test_migrations.py -q` → **71 passed**
  - `python -m scripts.alembic_roundtrip_smoke` → `结果: 通过（323 步）`（隔离 schema 内 upgrade 到 `20261263` 再逐级 downgrade 回 `20261262`，`public.alembic_version` 未动）
  - `alembic heads` → `20261263_etl_source_merge (head)`；`alembic current` → `20261262_market_data_gap`（共享开发库**故意不推进**：develop 还没有 20261263，推进会让其它 worktree 的 `alembic upgrade head` 找不到 revision；合并后由正常流程升级）
- 剩余风险：①共享开发库当前没有 `etl_source` 列，迁移在本库是 no-op，搬值正确性由临时表单测覆盖，137 回流时要再核一次真实行数（11-30 / 12-01 各 11147 行预期恢复 `source`）；②补 amount 依赖上游返回非空 `amount`，腾讯单源区间补不出来（只能等东财/新浪）；③`kline_amount_gap_dates` 是全表扫描，量大时靠 `(trade_date)` 过滤 + 分批脚本跑，未加专用索引。

### ✅ 已落地：过期 batch 的回执/轮询幂等忽略，越权仍 409（2026-12-02）

- 问题：`POST/GET /turns/{batch_id}/cancel` 的归属校验只有 bool（`batch_belongs_to_agent`）：只要查不到凭据就 409 `turn.batch_mismatch`（「batch 不属于该 agent」）。但「查不到」有两种来源——**batch 在别的 agent 名下**（真越权，2026-11-24 串台事故），和**库里一条凭据都没有**（轮次已轮换后旧 listener 还在拿上一轮的 batch 发回执/轮询；平台规则唤醒的 `turn-run-{run_id}` 在 listener 写出第一条事件前本来就没有归属凭据）。后一类是正常时序，却被记成域错误，旧 listener 包每轮都在刷 409。
- 修法（只动回执/轮询的边界语义，batch 轮换与事件流不变）：
  1. 端口 `ConversationRepositoryPort.batch_belongs_to_agent -> bool` 换成 `batch_scope -> Literal["owned","foreign","expired"]`（`BatchScope`）。`SqlConversationRepository` 一次 SQL 查出该 batch 的所有者（事件经 `agent_conversation` 的并集 + `chat_message`），再判三分；一次查询也顺手消掉两次查询之间的 TOCTOU（平台唤醒可能刚写出第一条事件）。
  2. `turns.py` 的 `_ensure_batch_belongs_to_agent` 换成 `_batch_scope`：只有 `foreign` 抛 409 `turn.batch_mismatch`；`expired` 由用例幂等处理——`RequestTurnCancel` 返回 `{batch_id, cancelled:false, reason:"expired"}`（debug 日志，不写事件、不建会话、不落审计），`GetTurnCancel` 返回 `{batch_id, cancelled:false, finished:false}`。
  3. GET 这一支**不能**返回 `finished:true`：listener 用 `finished` 做「重投幂等跳过」，报 true 会把刚认领的新一轮直接跳过；也不能 `get_or_create_conversation`（会给过期 batch 留空壳会话）。
  4. `cancel_turn` 路由的 `evidence` 按 `reason` 分档（requested / already_requested / finished / expired），不再统一写「已写入 cancel」。
- 怎么拆「过期」与「越权」：判据是**库里该 batch 有没有别的主人**，不是「我不认识它」。有主人且不是我 → 409；没主人 → 幂等忽略。历史脏数据（同一 batch 两边都有事件，如 id 946 那条）判 `owned`，不因别人的脏行挡住本 agent 的轮次。
- 验证（真实退出码）：
  - `ruff check`（4 个改动源文件 + 2 个测试文件）→ `All checks passed!`
  - `mypy` 同 4 个源文件 → 132 errors；逐条核对，改动行（`turns.py:384-483`、`ports.py:43-46/443`、`sql_repository.py:1525-1537`、`routes.py:1706-1712`）**0 新错**，存量错误都在未改动行。
  - `pytest tests/test_turn_stream.py tests/test_active_turn.py -q` → **31 passed**（新增 `test_cancel_expired_batch_is_noop`、`test_get_turn_cancel_expired_batch_is_not_finished`；跨 agent 的两个 409 用例保留未改）。
  - `pytest tests/test_room_turn_routing.py tests/test_chat_recall.py tests/test_chat_attachments.py tests/test_chat_watchlist.py -q` → **40 passed**。
  - `pytest tests/test_turn_batch_scope_db.py -q`（真库）→ **5 passed**：事件 / `chat_message` 两条凭据各自判归、无凭据判 expired、脏数据判 owned、过期 batch 的 cancel+轮询不写事件不建会话。
  - `pytest tests -q -k "batch or turn_cancel or turns"`（除 `test_turn_stream.py`，避免与上一条重复）→ **171 passed, 1 skipped**，batch 相关既有用例无回归。
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- 剩余风险：①未知 batch（从未有过凭据的伪造 id）与过期 batch 不可区分，按幂等处理——攻击面是「本来就没东西可写」，不产生事件；②`expired` 的 cancel 请求不会在库里留痕（只有 debug 日志），排查时以 `turn.cancel 忽略过期 batch` 日志为准；③`/agent/wake/done` 的过期回执（`wake.run_replaced` / 「此回执的运行编号已失效」）语义未动：那条路径的 `done` 会关掉正在跑的新一轮事件流，静默成功反而更危险，需要单独设计。

### ✅ 已落地：listener 版本 bump 门禁（2026-12-02）

- 问题：`backend/app/agent/listener/` 是下发到用户机器的运行包，但仓库没有机械门禁要求「改包内代码必须 bump `__version__`」。同一坑已漏 4 次（0.4.0 的 token 上报；2026-12-02 的 `ff1313ad` 新增 `installer.py`、`9a0e23d9` / `96a01dc2` 改 `prompt.py`），版本一直是 1.2.1，打板（.73）/ 巴菲特（.89）等已安装 agent 仍在跑旧包：心跳 `latest_version` 与服务端版本相同，自动更新永远不会触发。
- 修法：
  1. 新增 `backend/scripts/check_listener_version_bump.py`：取基线（默认 `origin/develop`，不存在时退本地 `develop`/`main`）与 `HEAD` 的 merge-base，列出 `backend/app/agent/listener/**/*.py` 的改动；用 `ast.parse` 去掉 module/class/function 首条 docstring 后比较 `ast.dump`，**只改注释/docstring/空白不算实质改动**；有实质改动（含新增/删除文件、prompt 字符串变化）而 `__version__` 没有严格变高时非 0 退出。支持 `--base`、`--staged`（pre-commit 只看暂存区）、`--root`（测试用），退出码 0/1，错误走 stderr。
  2. `listener/__init__.py` 的 `__version__` 1.2.1 → **1.2.2**，补上这批未 bump 的 listener 改动；`docs/agent-listener.md` 的「当前发布版本」同步。
  3. 接入三处：`ci.yml` backend job（checkout `fetch-depth: 0`；PR 用 `origin/<base_ref>`，push 用 `github.event.before`，新分支零 SHA 跳过）、`.claude/skills/arena-verify/scripts/verify.sh`（backend 块，`--all` 无 diff 基线时跳过）、`.claude/skills/arena-git/scripts/pre-commit.sh`（`--staged`，工作区 bump 但没 `git add` 也会红）。同步更新 `CONTRIBUTING.md`、`docs/testing.md`、`docs/agent-listener.md`、`.claude/skills/arena-verify/reference/gates.md`、`.claude/skills/arena-git/reference/pr.md`。
- 为什么用 AST 而不是 diff 行：行级 diff 分不清「只改注释」与「改常量」，而 prompt 正文存在字符串字面量里（字符串改动必须 bump）；AST 比较同时满足「注释/docstring 不误报」与「prompt 改动必触发」。
- 验证（真实退出码）：
  - `ruff check scripts tests/test_listener_version_bump_gate.py app/agent/listener/__init__.py` → `All checks passed!`
  - `mypy scripts/check_listener_version_bump.py` → `Success: no issues found in 1 source file`
  - `pytest tests/test_listener_version_bump_gate.py -q` → **13 passed**（临时 git 仓跑真实进程：改代码不 bump 红 / bump 绿 / 纯注释绿 / docstring 绿 / 新增红 / 删除红 / 版本回退红 / 非 listener 绿 / 暂存区版本号未 add 红 / 基线缺失红）
  - `pytest tests/test_listener_version_bump_gate.py tests/test_listener_distribution.py -q` → **37 passed**
  - 真实仓自测：`python -m scripts.check_listener_version_bump` → 1.2.1 → 1.2.2，exit 0；临时改 `prompt.py` 不改版本 → exit 1；恢复 1.2.2 → exit 0；仅追加注释 → exit 0（「仅注释/docstring 1」）。
- 剩余风险：①门禁只盯 `listener/` 包；`_runtime_sources` 还会随包带上 `shared/kernel/`，kernel 改动目前不触发 bump（留待确认是否需要收窄/扩大）；②基线是 merge-base，同一 PR 先 bump 后再改 listener 不再要求第二次 bump（一个 PR 一个发布版本，符合预期）；③非纯数字版本号（如 `1.3.0rc1`）退化为「不同即视为 bump」，不校验语义化顺序。

### ✅ 已落地：P5.5 批量按能力换 Routed 端口 + 无备源健康记账（2026-12-02）

- 问题：`run_sync` 除 seal/index/kline 外仍把 `container.eastmoney` 直接塞给各同步用例，P2 的健康路由与 P4a/P4b 的等价源只服务交互读路径——批量 EOD 一断东财就整段失败，失败也不进健康表，路由器下次还会先挑东财（`design/marketdata-batch-path-reconcile.md` §5 P5.5）。
- 修法（不新增能力类型/布尔开关，开关仍是 `SOURCE_ROUTING_MODE` + `SOURCE_ROUTED_CAPABILITIES`）：
  1. `infrastructure/routed_ports.py` 新增 `RoutedMinutePort.get_minute_bars(code, *, klt=5, count=240)`→`MINUTE`、`RoutedOverseasPort.get_overseas_kline(secid, *, count=520)`→`OVERSEAS_KLINE`，补上批量路径缺的两个能力端口。
  2. `infrastructure/container.py` 装配 `source_minute_port` / `source_overseas_port`：routed 用上面两个 Routed 端口，legacy 用 `self.primary`（与 `source_snapshot_port` 同口径）；`__init__` 先声明为 `None`，保持 `_FakeContainer` 类测试可用。
  3. `application/sync_runner.py` 逐条换端口：pools/sprint/sector/sector-flow/members/seal → `source_snapshot_port`（分别落 `POOL_SNAPSHOT` / `SECTOR_LIST` / `SECTOR_FLOW` / `SECTOR_MEMBERS`），minute → `source_minute_port`（`MINUTE`），overseas → `source_overseas_port`（`OVERSEAS_KLINE`）。新增 `_batch_port(container, attr)`：routed 原样返回（路由器自己 `note_source` + 记健康），legacy 套 `SourceTaggedPort(primary_name)` 保持 P3 provenance，且不改 container 的公开端口身份（`test_container_exposes_unwrapped_source_ports` 仍绿）。
  4. 无等价源的 lhb/margin/flows/themes/float-shares 继续直连东财，但包 `HealthTaggedPort("eastmoney", primary, capability, health)`（`infrastructure/provenance.py` 新增）：成功/`DataUnavailable` 写 `InMemorySourceHealthStore`，其它异常（参数错误等）不记；**不做 flush**，落库仍由 `main.py` 的 `source-health-flush` 每 `source_health_flush_seconds`（15s）批量完成，避免 3 秒轮询放大成写热点（§7 风险 5）。能力映射：flows→`STOCK_FLOW`、themes→`SECTOR_MEMBERS`、lhb→`LHB`、margin→`MARGIN`、float-shares→`SECURITY_MASTER`。
  5. `core/config.py` 的 `SOURCE_ROUTED_CAPABILITIES` 默认串追加 `pool_snapshot,sector_list,sector_members,minute,overseas_kline`（7 → 12 条）。只在 `SOURCE_ROUTING_MODE=routed` 时生效；legacy 行为逐字节不变。
  6. 顺手修 provenance 文案：`SyncPools` / `SyncSprintPool` / `SyncSectorDaily` / `SyncMinuteBars` / `SyncOverseasKline` 的 `evidence` 不再写死「东财 push2…」——换端口后备源出数时 `source=` 与文案会自相矛盾；缺省源也从 `eastmoney` 改为 `unknown`（不把没记到的源当成东财）。
- 为什么 themes 记在 `SECTOR_MEMBERS` 而不是新造能力：`get_stock_themes` 在目录里本来就被东财声明为 `SECTOR_MEMBERS` 的方法，记同一能力才能让「东财题材接口刚被封」被交互读的路由器看到；新增能力会违反 D3。
- 逐能力行数比对（真实上游，2026-12-01，脚本直连 adapter 各打一次；东财 vs 备源）：

  | 能力 / 方法 | 东财 | 备源 | 差异说明 |
  |---|---|---|---|
  | `POOL_SNAPSHOT.get_zt_pool` | 65 | ths 64 | 同花顺少 1 只（口径/时点差） |
  | `POOL_SNAPSHOT.get_zb_pool` | 38 | ths 37 | 同上 |
  | `POOL_SNAPSHOT.get_dt_pool` | 16 | ths 16 | 一致 |
  | `POOL_SNAPSHOT.get_sprint_pool` | 226 | ths 无（`SourceNotApplicable`） | 强势股池无等价源，断东财时该任务单独失败，不拼装 |
  | `SECTOR_LIST.get_sector_flow` | 496 | sina 49 | 新浪只有行业板块、无概念/涨停家数/主力净流入，整组降级（少而真） |
  | `SECTOR_FLOW.get_sector_flow_history` | 5 | 无 | 新浪只声明 `get_sector_flow`，没有历史方法；该能力实际仍单源 |
  | `SECTOR_MEMBERS.get_sector_members(BK0475)` | 42 | ths 42 / sina `SourceNotApplicable` | 新浪用自家板块代码，东财 `BK*` 映射未覆盖；路由跳过新浪后由 ths 出数 |
  | `MINUTE.get_minute_bars(600000,5,48)` | 48 | sina 48 | 精确等价 |
  | `OVERSEAS_KLINE.get_overseas_kline(100.NDX,5)` | 5 | tencent 5 | 腾讯仅美/港 5 指数 |

  结论：换端口前后的行数差**只来自目录里已声明的 partial 覆盖**（sina 板块 49 vs 496、ths 三池 ±1、sprint 无备源），不是新代码丢数；单源仍是一次调用只认一个源（D1）。
- 验证（真实退出码）：
  - `ruff check app/marketdata/application/sync_runner.py app/marketdata/infrastructure/{provenance,routed_ports,container}.py app/core/config.py tests/test_batch_routed_ports.py` → `All checks passed!`
  - `mypy` 同 5 个源文件 → 137 errors；在 `HEAD` 的临时 worktree 跑同一命令同样 137 errors，**0 新错**（存量错误全部落在未改动的 `container.py:614-649` 等行）。
  - `pytest tests/test_batch_routed_ports.py -q` → **9 passed**（新增：routed/legacy 端口选择、五点健康记账、不 flush、3 次失败冷却、断东财 minute→sina / overseas→腾讯 / 三池→ths 且 provenance 正确、lhb 失败落 gap）。
  - `pytest tests/test_batch_routed_ports.py tests/test_sync_source_ports.py tests/test_seal_snapshot_slot.py tests/test_source_router.py tests/test_source_health.py tests/test_source_catalog.py tests/test_sync_usecases.py tests/test_daily_tables_sync.py tests/test_sync_stock_flows.py tests/test_sync_extras_dirty_codes.py tests/test_source_catalog_admin.py tests/test_provenance.py tests/test_marketdata_fallbacks.py tests/test_adapter_conformance.py -q` → **140 passed, 3 skipped**
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`，exit 0
- 剩余风险：①`SECTOR_FLOW` 仍无历史备源（新浪只有当日 `get_sector_flow`），断东财时板块资金流历史照旧失败；②新浪板块成员用自编码，东财 `BK*` 需映射才能用（当前靠 ths 兜底）；③`SECTOR_LIST` 降级后只有 49 行、无概念板块，页面会明显变窄（接受「少而真」）；④`sprint` 无等价源，断东财时 `sprint` 任务单独失败并落 `market_data_gap`；⑤健康记账只覆盖批量路径的**直连**能力，`flows` 的 `kline_codes_on` 等仓储读不记源健康（它们不是上游请求）。


### ✅ 已落地：P5.6 日终新鲜度 fail 发汇总事件并定向通知 owner/管理员（2026-12-02）

- 问题：16:30 的 `CheckDataFreshness` 只在 `alert_count>0` 时打 `logger.warning`，事件中枢和站内信都没接上——采集整段失败时页面停在旧日期，只有翻后台任务日志才看得见（`design/marketdata-batch-path-reconcile.md` §4 S6）。
- 修法（复用 `system.data_gap`，不新增事件类型）：
  1. `CheckDataFreshness` 增加可选 publisher：`alert_count>0` 且存在 `severity=="fail"` 时发一条汇总事件，`payload={scope:"freshness", trade_date, alert_count, fail_count, tables, first_alert}`，`dedupe_key=freshness:{trade_date}`（同日重跑/重启幂等），`origin=scheduler`；warn 不发事件、只留在返回值与看板。
  2. `PublishEvent.execute` 新增 `wake_agents` 开关：`False` 时事件照常落库并跑旁路钩子，但**不读 `wake_policy`、不入 `wake_queue`**——把「system.* 不唤醒 agent」从目录约定变成代码闸。
  3. notification 域新增 `notify_operators`：只认 `system.data_gap` + `scope=="freshness"`，收件人 = 全部 active `user_account`（owner/管理员），`kind=system_alert`，`dedupe_key` 复用事件键按收件人幂等；新增 `NotificationKind.SYSTEM_ALERT`（中文名「数据告警」）与模板；`dispatch_on_event` 拆成两个 SAVEPOINT，运营通知写失败不回滚 owner 的风控告警。
  4. `main.py` 的 16:30 job 装配 `SqlEventStore(session)` + `PublishEvent`，`commit=False` 交给 `session_scope` 与体检结果同事务提交。
- 为什么不是「新增一条 owner 的 wake 策略」：`wake_policy` / `wake_queue` 只有 `agent_id` 维度，没有角色列；owner 侧唯一通道是站内信。把「只针对 owner/管理员的唤醒」落在通知旁路，既不碰 agent 订阅，也不用为了角色维度改事件中枢的表结构。
- 验证（真实退出码）：
  - `ruff check app tests` → `All checks passed!`
  - `mypy` 改动 8 个文件 → 改动行 0 新错；扫出的存量错误均落在未改动行（`publish.py:328/329/486`、`notification/domain/models.py:114`、`repository.py:373` 等）。
  - `pytest tests/test_data_freshness.py tests/test_notifications.py tests/test_admin_notifications.py tests/test_labels_inventory.py tests/test_event_catalog.py -q` → **76 passed, 1 skipped**
  - `pytest tests/test_publish_wake_budgets.py tests/test_event_hub.py tests/test_event_audience.py tests/test_agent_events_scope.py tests/test_schedule_events.py tests/test_event_catalog.py tests/test_event_render.py tests/test_notifications.py -q` → **114 passed**
  - `pytest tests/test_query_param_contract.py tests/test_labels_inventory.py -q` → **19 passed, 2 skipped**（前端 `labels.ts` 补 `system_alert: "数据告警"`，否则枚举-标签契约红）；`cd frontend && npm run typecheck` → 通过
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`
- 剩余风险：①收件人是**全部 active `user_account`**——多 owner 部署时每条日终告警会发给所有人，管理员走后台通知页看全站，暂不做按角色细分；②通知仍是同事务旁路，没有重试队列，写信失败只记 warning（事件与看板仍在）；③汇总按天去重，同日第二次体检发现**新的** fail 表不会补发第二条，取舍是「每天最多打扰一次」；④warn 级别只进看板，运营需要主动打开数据健康页才能看到。
### ✅ 已落地：P5.4 日线混源（腾讯声明 DAILY_KLINE + 条件升级 amount，2026-12-02 报）

- 问题：`DAILY_KLINE` 目录只有东财一个候选——腾讯有个股日线但没实现区间语义、没声明能力，`daily_kline` 也没在路由放行清单里；同时 `kline_daily` 的 `ON CONFLICT DO NOTHING` 会让「腾讯先写、东财后到」的 `amount` 永久 NULL（`design/marketdata-batch-path-reconcile.md` §3 S2、§7 风险 2）。
- 修法：
  1. `infrastructure/tencent.py`：新增 `get_daily_kline(code, beg, end)` + `parse_daily_bar`。复用 `_fetch_kline_rows` 以 `end+1` 为游标向前翻页（单页 640、封顶 40 页），`fq=""` 显式不复权；返回 `DailyBar`，`amount=None`（D5：缺失不派生）、`change_pct=None`（不从相邻收盘价反推）。
  2. `domain/source_catalog.py`：腾讯声明 `DAILY_KLINE`，`equivalence="partial"`，limitations 写明「无成交额 / 单页 640 / 不复权」。
  3. `core/config.py`：`SOURCE_ROUTED_CAPABILITIES` 默认串加入 `daily_kline`（6 条 → 7 条）。
  4. `infrastructure/sync_repository.py`：默认写入从 `DO NOTHING` 改为 `ON CONFLICT (code, trade_date) DO UPDATE SET amount=excluded.amount WHERE kline_daily.amount IS NULL AND excluded.amount IS NOT NULL`——只补 NULL→有值，不覆盖 OHLC/volume/change_pct/source；`repair_zero=True` 路径不变。
  5. `docs/data-model.md`：`kline_daily.amount` 字段说明补升级策略与幂等口径。
- 为什么选「有条件 upgrade」：`index_kline` 已是 DO UPDATE，两条链路对齐；东财 `amount` 是官方口径，补腾讯行的 NULL 不属于 D5 禁止的「派生」；混源 OHLC 口径一致，差异只在成交额。
- 验证（真实退出码，本机）：
  - `ruff check`（5 个源文件 + 3 个测试文件）→ `All checks passed!`
  - `mypy`（主 checkout venv，5 个改动源文件）→ 28 个存量错误，`tencent.py` 0 错；新增代码无错误。
  - `pytest tests/test_tencent_daily_kline.py tests/test_source_catalog.py tests/test_collect_daily_kline.py -q` → **58 passed**
  - `pytest tests/test_adapter_conformance.py tests/test_source_router.py tests/test_provenance.py tests/test_marketdata_fallbacks.py tests/test_volume_unit_guard.py tests/test_sync_source_ports.py tests/test_source_catalog.py -q` → **84 passed**
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`
- 新增单测：腾讯区间/翻页/`amount is None`/不复权参数/非法区间，目录 partial 声明，路由「东财挂 → 腾讯」回落，仓储 SQL 只补 `amount` 且不碰其它列。
- 剩余风险：①腾讯单页约 640 根，长区间靠翻页（40 页上限 ≈ 100 年，足够）；②腾讯只给不复权价，`adj_*` 派生列仍不由本链路写；③升级只发生在「同一段日期被再次回补」时——日常增量窗口之外的旧 NULL 行不会被主动重扫。

### ✅ 已落地：P5.2 日历回退（日历从单源 primary 改挂 source_kline_port，2026-12-02 报）

- 问题：`container.py` 里日历构造为 `EastmoneyCalendarAdapter(self.primary, cache=self.cache)`，`refresh()` 只调东财 `get_index_kline("hs300")`（`eastmoney.py:2136`）。东财指数日线被封 → `DataUnavailable` → 日历整链失败，把「日历不可用」放大成当日快照与多个依赖日历的任务一起退化（`design/marketdata-batch-path-reconcile.md` §3 H2）。
- 修法：把日历构造挪到 `source_kline_port` 装配之后，注入 `self.source_kline_port`：
  - routed 模式 → `RoutedKlinePort`，`get_index_kline` 走 `KLINE_INDEX`，东财挂了按健康/优先级切腾讯/新浪；
  - legacy 模式 → `LegacyKlineFailover(eastmoney, tencent, sina)`，与 P1 的 K 线降级链同一实例。
  `EastmoneyCalendarAdapter` 仅历史命名，构造参数本就是 `KlinePort`，本片不改类名、不新增能力类型。
- 验证（真实退出码，本机）：
  - `ruff check app tests` 对标改动文件 → `All checks passed!`
  - `mypy`（临时 venv 装 mypy 2.4.1，`--python-executable` 指向主 checkout venv）改动文件 0 新错；存量 `union-attr` 告警未增加（新增断言前先 `assert container.calendar is not None` 收窄）。
  - `pytest tests/test_trading_days.py tests/test_datasource_registry.py tests/test_sync_source_ports.py tests/test_scheduler.py -q` → **65 passed**
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`（本片未动目录）
- 新增单测：`test_calendar_survives_primary_index_kline_outage`（主源 `get_index_kline` 抛 `DataUnavailable`，`LegacyKlineFailover` 切备源后 `get_calendar()` 仍返回交易日集合）；`test_default_wiring_matches_previous_types` / `test_routed_mode_swaps_in_capability_routers` 增加 `container.calendar._kline is container.source_kline_port` 装配断言。
- 剩余风险：①备源指数覆盖不同（新浪/腾讯仅 6 个指数，但日历只取 `hs300`，不受影响）；②routed 模式的实际切换依赖目录中 `KLINE_INDEX` 的健康状态与 `SOURCE_ROUTED_CAPABILITIES` 放行（`kline_index` 已在默认清单内）；③legacy 模式下备源顺序取决于 `marketdata_fallback_sources` 配置，未配置备源时行为与改造前一致（仍单源）。

### ✅ 已落地：P5.3 指数备源（腾讯声明 INDEX_QUOTE，2026-12-02 报）

- 问题：`INDEX_QUOTE` 在 routed 模式下只有东财一个候选——腾讯已有 `get_index_quotes`（6 个指数）但 `SourceSpec` 没声明该能力，`SOURCE_ROUTED_CAPABILITIES` 也没放行 `index_quote`。东财 push2 一旦不可达，`/market/indexes` 的盘中叠加整段回落日线（`design/marketdata-batch-path-reconcile.md` §3 H1）。
- 修法（只做「整组切腾讯」，不做跨源补缺，设计稿 D1）：
  1. `domain/source_catalog.py`：腾讯增声明 `INDEX_QUOTE`，methods `("get_index_quotes","fetch_index_quotes")`、`equivalence="partial"`、`limitations=("仅 6 个指数",)`、`probe_method="index_quotes"`。
  2. `infrastructure/tencent.py`：补 `fetch_index_quotes`（委托 `get_index_quotes`）。**目录不能只声明 `get_*`**：`IndexQuoteCache` 走的是 batch 方法，`RouteSelector.order()` 按 `hasattr(port, method)` 过滤，腾讯缺这个方法会在选路时被静默跳过。
  3. `core/config.py`：`SOURCE_ROUTED_CAPABILITIES` 默认串加入 `index_quote`（5 条 → 6 条）。
  4. `application/get_indexes.py`：`live_missing` 补覆盖范围——整批报价都来自腾讯时返回「实时源无该指数报价（备源腾讯仅覆盖 6 个指数：上证/深成/创业板/科创50/北证50/沪深300）」；主源个别缺报价仍是原文案，不误导成备源问题。
- 为什么不做「东财缺哪个腾讯补哪个」：一次调用只认一个源；逐字段拼装会破坏 provenance 与源健康语义。若产品坚持，必须在 `GetIndexes` 用例层显式 merge 并标 `partial`，不能塞进 `SourceRouter`。
- 生效方式：`seed_source_catalog` 启动时把腾讯缺的 `market_source_capability` 行补插（`enabled=true`），本片无迁移。要真正切到腾讯，还需目标环境 `SOURCE_ROUTING_MODE=routed`（默认仍是 `legacy`）且该环境的 `SOURCE_ROUTED_CAPABILITIES` 没有整体覆盖默认值。
- 验证（真实退出码，本机）：
  - `ruff check app tests scripts` → `All checks passed!`
  - `mypy app/marketdata/domain/source_catalog.py app/marketdata/infrastructure/tencent.py app/core/config.py app/marketdata/application/get_indexes.py` → 9 个**存量**错误；HEAD 基线 worktree 同 9 个（`sector_flow_local.py:1082`×2、`board_history.py:330/581`、`get_overseas.py:145`、`get_indexes.py` 4 处），本片 0 新错。
  - `pytest tests/test_source_catalog.py tests/test_source_catalog_seed.py tests/test_source_router.py tests/test_index_live.py tests/test_index_open_price.py tests/test_marketdata_fallbacks.py tests/test_datasource_registry.py tests/test_adapter_conformance.py tests/test_source_catalog_admin.py -q` → **127 passed**
  - 全量 `pytest tests -q` → **4506 passed, 2 failed, 8 skipped**（112s）。2 个失败在未改动的 HEAD worktree 用同一共享库原样复现：`test_labels_inventory::test_event_subject_labels_cover_real_database`（库里 `event.subject_type=datasource` 没登记标签）与 `test_query_param_contract::test_ratio_fields_stay_within_unit_range`（`/market/ranking` 的 `change_pct=3.0413` 越界），均为共享真库脏数据，与本片无关。
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → OK（358 段，0 缺失）
- 剩余风险：①切到腾讯后 `/market/indexes` 的实时覆盖从「东财全目录」降到 6 个国内指数，其余国内指数与外盘全部 `live_missing`（前端仍显示日线，不伪造盘中价）；②腾讯快照不提供成交额/昨收/开高低，`equivalence="partial"` 说的就是这件事；③`index_quote` 放行后，腾讯探活失败会与东财一样进冷却，需在 `market_source_health` 观察两源同时不可用的窗口。

### ✅ 已落地：P4b 等价源接入第二批（三池 / 板块成分 + 板块代码映射表，2026-12-02 报）

- 问题：P4a 把「上游直接给 JSON/文本」的三条能力接了备源，剩下的两个点都是**部分等价、换源可做但要本地补字段**（`design/marketdata-alt-source-feasibility.md` §0 结论）：①三池（涨停/炸板/跌停）只有东财 `push2ex` 一条链路，东财 push2 持续 TLS 断连时当日池子整段采空；②板块成分（`push2 clist fs=b:BKxxxx`）同样不可达，而它是自选/板块页的基础数据。换源的第一笔成本不是解析，是**板块代码体系**：东财 `BKxxxx`、同花顺 `881xxx`/`885xxx`、雪球 `BKxxxx`（同名不同义：东财 `BK0475=银行Ⅱ`、雪球 `BK0475=白酒概念`）、新浪 `new_*` 是四套互不兼容的命名空间。
- 修法（严格按 `design/marketdata-multisource-architecture.md` §7 六件套，**只新增 adapter + 目录条目 + 映射数据 + 测试**）：
  1. **三池 → 同花顺**（`infrastructure/ths_pool.py`，`ThsPoolAdapter`）：`dataapi/limit_up/{limit_up_pool|open_limit_pool|lower_limit_pool}` 是 JSON，按 `data.page.count` 翻页（`limit=200` 是上游上限）。`high_days_value` 是**位编码**不是连板数：低 16 位=统计天数、高 16 位=连板数（`196612=0x30004` → 4 日 3 板），`high_days_value` 为 `null`（炸板/跌停）时回退 `high_days` 文本。上游缺三个字段，由**可注入的补字段钩子**填：成交额→腾讯 `get_quotes` 批量（50 只/批，`amount` 已是元）、行业→`securities.board`、跌停连跌天数→本地 `dt_pool` 历史沿交易日历回溯累计。补字段失败只丢该字段（`None`）并记 warning，不让整池失败。
  2. **行业成分 → 新浪**（`infrastructure/sina_sector_members.py`，`SinaSectorMemberAdapter`）：`Market_Center.getHQNodeData` 是 JSON、每页 100 只，`trade`/`changepercent`/`turnoverratio`/`amount` 全部原始单位（元、百分数），无「亿/万」后缀。**只有行业没有概念**；`get_sector_flow("industry")` 委托 `SinaSectorAdapter`（探活要一份行业清单），`kind="concept"` 抛 `DataUnavailable`。
  3. **概念成分 → 同花顺**（`infrastructure/ths_sector_members.py`，`ThsSectorMemberAdapter`）：`q.10jqka.com.cn/thshy|gn/detail/code/{code}/[page/{n}/]` 是 **GBK HTML 表格**，每页 20 行、14 列，成交额带「亿/万」后缀（`amount_yuan` 换算成元）、缺失值是 `--`。**这是本批唯一的 HTML 点，解析脆弱性写在模块 docstring 与目录 `limitations` 里**：表头列位、分页 `page_info`、反爬任一改版就失配 → 解析不出单元格时抛 `DataUnavailable`（不返回空列表冒充「板块没有成分」）。
  4. **板块代码映射表**（`infrastructure/sector_code_map.py` + `sector_code_map.json` + `scripts/export_sector_code_map.py`）：东财 `BKxxxx` → 候选源 `(source, code, name)` 的只读映射，**按名称对齐、禁止按代码直连**。生成器从 `sector_meta` 拉东财板块、从新浪行业列表与同花顺行业/概念列表拉候选，做 NFKC + 去「行业/板块/概念/Ⅱ/Ⅲ」后缀后逐字匹配。当前覆盖 `eastmoney_sectors=1058 / sina_industries=49 / ths_industries=140 / ths_concepts=361 → mapped_entries=322`（industry 82、concept 240）。**同码不同义显式留档**：`conflicts` 里的代码（`BK0475` 雪球=白酒概念、`BK0428` 雪球=食品安全）**只出现在冲突记录里、不进 `candidates`**，调用方无法「按代码直连」误用；`same_name_eastmoney_codes` 记录归一化后同名的兄弟代码（`银行Ⅱ`/`银行` 都指向同花顺 `881155`）。`--check` 模式做名称漂移检测（东财改名后重跑生成器）。
  5. **目录声明**（`domain/source_catalog.py`，纯新增）：`THS_POOL` / `SINA_SECTOR_MEMBERS` / `THS_SECTOR_MEMBERS` 三个 adapter 常量；ths 增 `POOL_SNAPSHOT`（`("get_zt_pool","get_zb_pool","get_dt_pool")`，`equivalence="partial"`，`allow_empty=True`，`probe_tier="critical"`）与 `SECTOR_MEMBERS`，sina 增 `SECTOR_MEMBERS`。能力名全部复用 `DataCapability` 已有枚举（`pool_snapshot` / `sector_members`），**没有改枚举**。同花顺没有强势股池，`get_sprint_pool` 显式抛 `SourceNotApplicable`（本批不覆盖，不是上游故障），且**不写进 `methods`**。
  6. **默认关闭上线**：与 P4a 一致——`seed_source_catalog` 对新插入能力行写 `enabled=true`（P1「目录声明即启用」语义），放量 SQL 见下；`SOURCE_ROUTING_MODE` 仍默认 `legacy`，装配逻辑零改动，合并后线上行为逐字节等价。
- **单位口径（硬性，来自 `design/marketdata-alt-source-feasibility.md` §0.1.5）**：
  - 同花顺 `latest` = **原始价**（东财三池才是 `×1000`）、`order_volume` = **股**（东财才是手）→ 两处**不能互相抄**；`turnover_rate`/`change_rate` 是百分数，统一 ÷100 落 `RATIO`。
  - 同花顺板块成分页成交额带「亿」「万」→ `amount_yuan` 换算成元；新浪成分 `amount` 已是元、`changepercent`/`turnoverratio` 是百分数。
  - 炸板池 `open_num` = 炸板次数（不是开盘次数）、`order_amount` 恒 `0`；跌停池 `high_days` 为 `null` → 连跌天数必须由本地历史补，不能写 0。
- 为什么三池的补字段做成**可注入钩子**而不是硬编码：本地补字段的口径依赖 DB（`securities` / `dt_pool`）与另一个源（腾讯），把它们写在 `__init__` 默认值里、测试传假实现，既保证线上默认行为完整，又让契约测试不碰网络与库。
- **放量动作（运维，不进代码）**：`seed_source_catalog` 跑完后执行
  `UPDATE market_source_capability SET enabled = false WHERE (source, capability) IN (('ths','pool_snapshot'), ('sina','sector_members'), ('ths','sector_members'));`
  再开 `SOURCE_ROUTING_MODE=routed` + `SOURCE_ROUTED_CAPABILITIES` 追加这两条能力，用 `probe` 影子观察 24h（连续 ok 再开 `enabled`）。
- 验证（真实退出码，本机）：
  - `ruff check app tests scripts` → `All checks passed!`
  - `mypy app/marketdata/infrastructure/ths_pool.py app/marketdata/infrastructure/sina_sector_members.py app/marketdata/infrastructure/ths_sector_members.py app/marketdata/infrastructure/sector_code_map.py app/marketdata/domain/source_catalog.py scripts/export_sector_code_map.py` → 改动文件 0 新错；唯一报错是**存量** `app/marketdata/infrastructure/ths.py:116` 的 `params: dict[str, object]`（P4a 已存在，本片未改该文件）。
  - `pytest tests/test_ths_pool_contract.py tests/test_sector_members_contract.py tests/test_sector_code_map.py -q` → **56 passed**
  - `pytest tests -q` → **4503 passed, 9 skipped, 1 error**；该 error 是 `tests/test_contest_autonomy.py` / `test_contest_account_binding_db.py` 一类**比赛域**用例在共享真库上的残留数据冲突（`capital_account` / `oms_roll` 外键），**与 marketdata 无关**：同一批用例单独跑必过，且 HEAD 基线 worktree 跑全量同样报 1 error（`4447 passed, 9 skipped`），逐次报错的用例还不固定。清库后应归零。
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`
  - `alembic current` == `alembic heads` == `20261262_market_data_gap`（本片无迁移）
- 剩余风险：①**同花顺 HTML 是最脆弱的一环**——详情页表头列位（14 列）、分页 `page_info`、GBK 编码任一改版即失配，失配时抛 `DataUnavailable` 让路由回落东财（东财 push2 若同时不可达，该能力当日仍是缺口，只是缺口可见）；②映射表是**名称匹配**的一次性快照（`generated_at=2026-12-02`），东财/同花顺任一方改名都会静默失配，需按 `drift_warnings` 定期重跑生成器；③概念板块只映射到 240/361 个同花顺概念（其余名称对不上东财），行业 82 条（东财 1058 个板块里大量细分/主题板块无对应源）；④三池的**成交额靠腾讯补**，腾讯限流时字段为 `None`，而东财是原生 `amount`——`equivalence="partial"` 说的就是这件事；⑤跌停连跌天数依赖本地 `dt_pool` 历史，若历史上没采过跌停，天数会从 1 起算，**不能当真实连跌天数**；⑥`routed` 未开、`enabled` 未关，本片只保证「适配器 + 目录 + 映射 + 契约」正确，换源收益要等放量动作执行后才生效。

### ✅ 已落地：P4a 等价源接入第一批（分时 / 外盘美港 / 竞价，2026-12-02 报）

- 问题：P1–P3 把「哪个源能做哪条能力」「源现在健不健康」「这次是谁采的」都做成了事实，但**能力表里三条最痛的链路仍只有东财一个源**：①竞价 `push2` 持续 TLS 断连，09:25 一到就整段采空；②分时（`get_minute_bars`）没有备源，东财一挂当日分时全缺；③外盘美/港指数只有东财 `push2his`。这三条恰好是等价源调研里**上游直接给 JSON/文本、口径干净**的点（见 `design/marketdata-alt-source-feasibility.md` §0 结论），先接这一批。
- 修法（严格按 `design/marketdata-multisource-architecture.md` §7 六件套，**只新增 adapter + 目录条目 + 测试**）：
  1. **分时 → 新浪**（`infrastructure/sina_minute.py`，`SinaMinuteAdapter.get_minute_bars(code, *, klt=5, count=240)`）：`CN_MarketDataService.getKLineData` JSONP，`scale=1|5` 两档、`datalen` 硬上限 1023 根（约 21 个交易日）。`day` 是区间**结束**时刻（13:50 那根覆盖 13:45–13:50），与东财 `klt=5` 的 11:30 对齐，**不减 5 分钟**；`klt` 不在 `(1, 5)` 抛 `SourceNotApplicable`（不是空列表），`count` 越界抛 `InvalidArgument`。
  2. **外盘美/港 → 腾讯**（`infrastructure/tencent_overseas.py`，`TencentOverseasAdapter.get_overseas_kline(secid, *, count=520)`）：`usfqkline/get`（港股 `hkfqkline/get`），单请求最多 1000 根，覆盖 `100.DJIA/usDJI`、`100.NDX/usNDX`、`100.SPX/usINX`、`100.HSI/hkHSI`、`100.HSCEI/hkHSCEI` 五个目录 secid；日经/韩国/德国/英国腾讯无此能力 → `SourceNotApplicable` 回落东财。主备 host 粘滞（成功的 host 记 600s 内优先），避免每个请求先撞一次 501。
  3. **竞价 → 新浪**（`infrastructure/sina_auction.py`，`SinaAuctionAdapter.fetch_auction()`）：`hq.sinajs.cn/list=` 批量快照，**单次 120 只**（实测传 150 只只回 120 行）、全市场约 5400 只 → 约 45 个请求，`Semaphore(6)` 压进 09:25–09:30；`parse_auction_line` 取现价/昨收/量/额，用 `limit_prices(prev_close, code, name)[0]` 本地补 `limit_up`、`is_limit=price>=limit_up-0.005`，与东财 `parse_auction_row` 口径逐字一致；停牌（现价 ≤ 0 / 状态 `-3`）与脏行**跳过**，全跳或全批失败抛 `DataUnavailable`。
  4. **目录声明**（`domain/source_catalog.py`，唯一改动既有文件，纯新增 38 行）：`TENCENT_OVERSEAS` / `SINA_MINUTE` / `SINA_AUCTION` 三个 adapter 常量；tencent 增 `OVERSEAS_KLINE`（`equivalence="partial"`，`probe_tier="slow"`），sina 增 `MINUTE`（`exact`）与 `AUCTION`（`exact`，`probe_tier="critical"`）。能力名全部复用 `DataCapability` 已有枚举（`minute` / `overseas_kline` / `auction`），**没有改枚举**。
  5. **探活不改代码**：`infrastructure/probe.py` 已经是「按能力查表 → 调同名方法」的通用实现（`_probe_minute` / `_probe_auction` / `_probe_overseas_kline` 早于本片就位），新 adapter 方法名对齐即自动被 `probe-only` 的影子采集覆盖。
  6. **默认关闭上线**：`BUILTIN_SOURCES` 的 priority 决定 seed 出来的 `market_source_capability.priority`（tencent 20 / sina 30），但 `seed_source_catalog` 对**新插入**能力行写 `enabled=true`——这是 P1 定下的「目录声明即启用」语义。P4a 的「probe-only 影子」是**上线动作**不是代码默认，放量 SQL 见下。
- **单位口径（硬性，来自 `design/marketdata-alt-source-feasibility.md` §0.1.5）**：
  - 新浪分时 `volume` = **股**、`amount` = **元** → 直接入库，**不 ×100**（东财 `parse_minute_bar` 的 `*100` 是因为上游给「手」，两处不能互相抄）。
  - 新浪竞价 `8` = 成交量（**股**）、`9` = 成交额（**元**） → 同样不 ×100。
  - 腾讯外盘：美股指数行 `index5` = 成交量（**股**，如 DJI `307790890`）→ `volume=int(index5)`、`amount=None`；港股指数行 `index5` = **成交额（元）**（如 HSI `204099907482.00`）且**没有成交量字段** → `volume=None`、`amount=index5`。上游 `index8` 在美股是 `volume×点位×1000` 的合成量（不是货币额），在港股是 `index5/10000`（万元），两处都不当成交额用。
- 为什么港股指数 `volume` 写 `None` 而不是 `0`：`0` 是「当天零成交」这个事实，而上游根本不给这个字段，写 0 就是把「不知道」说成「没有」（违反铁律「缺数据不当 0」）。`overseas_kline.volume` 列可空（`infrastructure/models.py:709`），REST `GetOverseas` 也不返回 volume，影响面可控；代价是 `domain.models.Kline.volume` 类型是必填 `int`，此处用一处 `# type: ignore[arg-type]` 标注，并在目录 `limitations` 里写明。
- 为什么这几条不改 `container.py` / `registry.py` / `source_router.py` / `routed_ports.py`：P4 只做「等价源落地」，不改变线上取数路径——`SOURCE_ROUTING_MODE` 仍默认 `legacy`，新 adapter 只有被 seed 进能力表、且在 `routed` 模式下被 `SOURCE_ROUTED_CAPABILITIES` 放行时才会被选中。装配逻辑零改动 = 合并后线上行为逐字节等价，这是本片能安全先合的前提。
- **放量动作（运维，不进代码）**：`seed_source_catalog` 跑完后执行
  `UPDATE market_source_capability SET enabled = false WHERE (source, capability) IN (('sina','minute'), ('sina','auction'), ('tencent','overseas_kline'));`
  再开 `SOURCE_ROUTING_MODE=routed` + `SOURCE_ROUTED_CAPABILITIES` 追加这三条能力，用 `probe` 影子观察 24h（连续 ok 再开 `enabled`）。
- 验证（真实退出码，本机）：
  - `ruff check app tests` → `All checks passed!`
  - `ruff format --check` 六个新增文件 → `6 files already formatted`
  - `mypy app/marketdata/infrastructure/sina_minute.py app/marketdata/infrastructure/tencent_overseas.py app/marketdata/infrastructure/sina_auction.py app/marketdata/domain/source_catalog.py` → `Success: no issues found in 4 source files`
  - `pytest tests/test_sina_minute_contract.py tests/test_tencent_overseas_contract.py tests/test_sina_auction_contract.py -q` → **36 passed**
  - `pytest tests/test_adapter_conformance.py tests/test_source_router.py tests/test_source_catalog.py tests/test_source_catalog_seed.py -q` → **79 passed**（P1–P3 既有契约未回归）
  - `pytest tests -q`（全量）→ **4446 passed, 9 skipped, 1 error**；唯一的 error 是 `test_contest_entry_fee_pool.py::test_cancel_entry_before_start_returns_fee_and_capital_to_pool` 在共享开发库上的 teardown 顺序性 flake（P3 条目已记为存量），单跑该文件 → 10 passed，与本片无关。
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`
  - `alembic current` == `alembic heads` == `20261262_market_data_gap`（本片无迁移）
- 剩余风险：①**竞价 09:25 语义未实盘验证**——非交易时段只能覆盖解析/单位/分批/并发/契约形状，「09:25 之后 `现价` 就是竞价成交价、`量/额` 就是撮合量额」这条假设由调研文档给出，需在真实交易日 09:25–09:30 跑一轮 `collect_auction` 对拍东财（东财 TLS 断连时正好用它兜底）；②`usIXIC`（纳斯达克综合）没有对应目录 secid，本批未接，`100.NDX` 走的是 `usNDX`；③港股指数上游只给成交额，`volume` 为 `None`，若将来有下游需要港指成交量，得另找源；④北交所竞价返回 **39 字段**（多 4 个尾部字段，含涨跌幅/换手），本批只按前 34 位解析，尾部字段未用；⑤`routed` 未开、`enabled` 未关，本片只保证「适配器 + 目录 + 契约」正确，**换源收益要等放量动作执行后才生效**；⑥新浪分时 `datalen` 上限 1023 意味着 5 分钟线最多 21 个交易日，更长历史仍只能靠东财。

### ✅ 已落地：P3 失败可见性（来源标记 + 采集缺口 + 四链路收尾，2026-12-02 报）

- 问题：P1/P2 让「哪个源能做哪条能力」「源现在健不健康」变成可查的事实，但**采集结果本身没有来源**——库里一行涨停池到底是东财采的还是腾讯兜底采的，事后无法回答；更关键的是「所有源都失败了」只表现为日志里一句 warning 和一条空结果，表停在旧日期，没人把它当成一件事记下来。降级逻辑还有第二套（`Fallback*`）绕过了能力路由，`index_quote` 更是直连东财的旁路，P2 的健康/优先级管不到它。
- 修法（按 `design/marketdata-multisource-architecture.md` §6 的 P3.1–P3.5）：
  1. **来源标记（P3.1）**：迁移 `20261261_market_data_provenance` 给 17 张采集结果表各加可空 `source TEXT`，只加列、不回填、不改自然键。`infrastructure/provenance.py` 复用 `domain/source_health.py` 已有的 `source_scope` / `current_source`，新增 `note_source` / `resolve_source` / `SourceTaggedPort`；仓储写方法统一收 `source: str | None = None`，显式传值优先、否则读 contextvar、再否则写 NULL；upsert 只在新 source 非空时覆盖旧值（`repair_zero` 也一样），避免「补数据把已知来源抹成 NULL」。历史行补数走 `backend/scripts/backfill_source_provenance.py`（白名单 + 只更新 `source IS NULL` + 分批 + `--dry-run`），不在迁移里跑。
  2. **采集/实时写库传源（P3.2）**：`SourceRouter.call` 成功即 `note_source(handle.name)`，`LegacyQuoteFailover` / `LegacyKlineFailover` 成功也记源；实时行情/五档/日线快照按批次把 `current_source()` 写进 `TickRow` / `BookRow`，调度采集传给仓储；派生表（`pool_flow` / `emotion_daily` / 主题 / 席位统计）显式写 `derived`；`get_quote` / `get_kline_daily` 等工具的 `evidence` 追加 `source=<name>`，routed 下不再固定写「东财」。
  3. **采集缺口表（P3.3）**：迁移 `20261262_market_data_gap` 建 `market_data_gap`（`UNIQUE(trade_date,data_point,code,source)` + `WHERE resolved_at IS NULL` 部分索引）。`GapRecorderPort` / `SqlGapRecorder` 用独立 session 写：同一缺口重复失败只累加 `attempts`、刷新 `last_seen_at`；首次写入发 `system.data_gap`（`origin=scheduler`，按「交易日×数据点×代码」去重）；成功回填按 `(trade_date,data_point,code)` 置 `resolved_at`。`run_sync` 每个任务成功/失败都记账，调度器捕获的异常也记；04:20 `gap-purge` 只删已解决且超过 `MARKETDATA_GAP_RETENTION_DAYS`（默认 30）的行。
  4. **四链路收尾（P3.4）**：删除 `fallback.py`，`legacy` 模式改用行为等价的 `legacy_failover.py`（主源+固定顺序降级，成功记源），不再是另一套隐藏路由；新增 `RoutedIndexQuotePort`，`IndexQuoteCache` 改吃能力路由，`market_feed` 删除腾讯直连分支；腾讯补 `get_index_quotes(secids)`（映射 secid、缺字段留 NULL 不填 0），腾讯/新浪不支持的指数统一抛 `SourceNotApplicable`——「不适用」不记源失败、不进冷却，`AllSourcesUnavailable` 文案带能力、已尝试源与最后成功时间。
  5. **管理端与守卫（P3.5）**：`GET /api/v1/admin/datasources/gaps` 查当日未解决缺口（可按 `data_point` / `trade_date` 过滤）；`GET /api/v1/admin/datasources/health` 增加 `source_health[]`；`GetDataHealth` 只读投影 `market_data_gap`，报告加 `source_gaps`，`CheckDataFreshness` 把缺口折进 16:30 告警清单（全源失败 fail、其余 warn）。
- **合并后默认行为（安全红线）**：`SOURCE_ROUTING_MODE` 仍默认 **`legacy`**。合并后线上采集走「主源（默认东财）+ 固定顺序降级（腾讯→新浪）」，与 P3 前逐字节等价，只是降级成功时会记录真实来源；能力路由、健康排序、回切仍只在显式设置 `SOURCE_ROUTING_MODE=routed` 后生效（可用 `SOURCE_ROUTED_CAPABILITIES` 控制放行能力）。切换到 routed 是**一次配置变更**（环境变量/部署配置），不需要迁移或重启外的额外步骤；切换前建议按 P2 的演练清单在演练环境验证 `quote/kline_* /index_quote/sector_flow` 的降级与回切。
- 为什么缺口只记调度数据点、不记实时读失败：agent 一次读请求失败会立刻重试或换标的，把它写成「缺口行」会让表被读流量刷屏，且 `trade_date` 语义不成立；实时失败已经由源健康（冷却/回切）与降级链覆盖，缺口表只回答「今天这份数据到底采到了没有」。
- 为什么 `source` 用可空列 + 不回填：17 张表里 `kline_daily`/`quote_tick` 是千万行级，迁移里做全表 UPDATE 会长时间锁表；历史行 NULL 是诚实的「不知道」，需要时可离线分批回填，不把猜测写成事实。
- 验证（真实退出码）：
  - `ruff check app tests scripts/backfill_source_provenance.py` → All checks passed。
  - `mypy app` → 499 errors；与 `HEAD` 导出快照（`git archive HEAD` → `C:/Users/Administrator/tmp_p3_head`）的 511 errors 做 `(文件, 错误文本)` 集合差：**新增 0 条、减少 12 条**（sync_runner 的 `Any | None` 参数错误因显式类型标注消失）。改动文件内无新增错误。
  - `pytest tests -q` → **4411 passed, 9 skipped**；另有 1 个 teardown error（`test_contest_entry_fee_pool.py` 清 `capital_account` 时外键冲突），单跑该用例通过，属共享开发库残留、与 P3 无关。P3 涉及的 15 个测试文件（provenance/gap/fallback/collect_*/sync_*/market_feed/admin_datasources/data_freshness/migrations/schema/labels/query-contract/volume-unit）单独跑全绿。
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`。
  - `alembic current` == `alembic heads` == `20261262_market_data_gap`（单头）。
- 剩余风险：①「4 条链路逐条关源演练」需要真实停源环境，本片只做了单测级覆盖（quote/kline 降级、新浪/腾讯不支持指数、routed INDEX_QUOTE 走能力路由），**需演练环境实跑**；②`legacy` 仍是默认，来源标记在 legacy 下只能覆盖「主源成功 / 固定降级成功」两种，能力路由的完整收益要切 `routed` 才体现；③缺口 `detail.sources_tried` 目前由 `AllSourcesUnavailable.attempts` 与工具 gap 文本拼装，未逐源记录延迟（P4 等价源接入时再补）；④历史行 `source` 仍为 NULL，需要按表离线回填；⑤`market_data_gap` 无外键、按日保留，跨月复盘依赖 `task_run` 与事件表，不在本表长期留档。

### ✅ 已落地：P2 源级健康持久化 + 能力级路由（item 394，2026-12-02 报）

- 问题：P1 把「哪个源能做哪条能力」搬进了目录，但**源是死是活没人记**。`marketdata_fallback_sources` 是一条写死的降级链：东财挂了切腾讯，东财恢复了也不会切回来（要么一直用备源，要么重启）；健康态只活在一次探活的返回值里，进程重启就清零；管理后台看不到「这条能力现在实际会打到哪个源」。路由器要做的判断（谁健康、谁冷却、该不该回切）没有任何持久化的事实可依赖。
- 修法（按 `design/marketdata-multisource-architecture.md` §5 的 P2.1–P2.5）：
  1. **健康表**：迁移 `20261260_market_source_health` 建 `market_source_health`（`(source, capability)` 复合主键，外键 → `market_source_capability` CASCADE；`status` 五态 CHECK `ok/degraded/cooling/unknown/disabled`；连续失败/连续成功/EWMA 延迟/冷却截止/`switches_24h`/`detail`；部分索引 `ix_msh_status(status, cooldown_until)`）。只建表、不写数据、不导入 app 代码。
  2. **状态机（domain 纯内存）**：`marketdata/domain/source_health.py` 的 `InMemorySourceHealthStore` 是唯一写入口。`record_failure` 按连续失败计数 → `degraded` → 达 `SOURCE_FAILURE_THRESHOLD` 进 `cooling` 并置 `cooldown_until`；`record_success` 要连续 `SOURCE_RECOVER_SUCCESSES` 次才回 `ok`（单次成功不翻状态，防抖动）；`rate_limited` 只降 `degraded` 不直接冷却；`effective_status` 把「冷却到期」「TTL 过期」折算成路由可见状态（到期转 `unknown` 半开）。只有**状态迁移**和定期 flush 才落库，正常请求不写 DB。
  3. **探活按能力**：`marketdata/infrastructure/probe.py` 的 `MarketSourceProber` 把 P1 探活里按端点写的方法体拆成 25 个 `_probe_<capability>`，`marketdata/application/source_health.py` 的 `ProbeSourceHealth` 只探「DB 启用且目录声明」的 `(source, capability)`，按 `probe_tier` 分频（critical 每 tick / standard 每 5 tick / slow 每 15 tick），并发受 `SOURCE_PROBE_CONCURRENCY` 限制；调度任务 `source-health`（`SOURCE_PROBE_INTERVAL_SECONDS`）+ `source-health-flush`（`SOURCE_HEALTH_FLUSH_SECONDS`）在 `main.py` 接线。冷却中的源仍被探活（half-open），这是它唯一能恢复的路径。
  4. **路由器**：`marketdata/application/source_router.py` 的 `RouteSelector` 按 `(status_rank, priority, latency_ewma, -last_ok_at)` 排候选（`ok` < `unknown` < `degraded`，冷却/禁用直接排除），5 秒缓存；`SourceRouter.call(capability, method, ...)` 逐源 `source_scope` 调用，**只对 `DataUnavailable` 换源**，`SourceNotApplicable`（源不覆盖该标的）跳过且不记失败，全失败抛 `AllSourcesUnavailable`（带每个源的失败原因）。回切滞回：`SOURCE_MIN_DWELL_SECONDS` 内不切回，且要求候选源 priority 优于当前粘滞源。`Routed*Port`（quote/kline/snapshot/sector_flow/auction/daily_snapshot）把能力名钉死到方法上。
  5. **资讯是 fanout 不是 failover**：`CollectNews` 并发拉所有源再合并，一个源冷却不能让它少一条主源。`RoutedNewsSource` 给每个源套一层健康代理——冷却中抛 `SourceNotApplicable`（`CollectNews._fetch` 记 gap 不崩），成功/失败回写健康。
  6. **开关与默认值**：`SOURCE_ROUTING_MODE` 默认 **`legacy`**——合并后线上路由与 P1 逐字节一致（`FallbackQuotePort` / `FallbackKlinePort` 装配不变），要显式设 `routed` 才启用能力路由；`SOURCE_ROUTED_CAPABILITIES` 默认只放行 `quote,kline_stock,kline_index,kline_index_all,sector_flow` 五条已充分验证的链路。这样 P2 可以先合、先看健康数据、再逐步放量，而不是一合并就改变线上行为。
  7. **事件与管理端**：健康迁移发 `system.source_degraded` / `system.source_recovered`（`origin=scheduler`、`subject_type=datasource`、按 `source:capability:trade_date` 去重）；`GET /admin/datasources` 每项新增 `source_health`，`GET /admin/datasources/sources` 每能力带健康快照。
- 为什么健康是「内存权威 + 定期落库」而不是每次请求写库：一次 `get_quote` 写一行健康，行情高峰就是几百 QPS 的 upsert 打在同一行上，锁竞争比数据源本身还慢。内存里算，15 秒 flush 一次，进程崩了最多丢 15 秒健康数据——源的真实状态下一轮探活就回来了，不需要精确到毫秒。
- 为什么 `deep`/`index_quote` 不在默认放行列表：腾讯没有 `get_index_quotes`（P3 补），五档只有腾讯一家有备源，放行等于「路由到唯一源」，没有收益只有风险。
- 验证（真实退出码）：
  - `ruff check app tests scripts` → All checks passed。
  - `mypy app` → **511 errors，与 `HEAD` 导出快照（`git archive HEAD` → `C:/Users/Administrator/tmp_p2_head`）逐条 diff 完全一致**（新增代码 0 error；存量条目仅因新增代码行号平移）。
  - `pytest tests -q` → **4393 passed, 9 skipped, 0 failed, 1 error**（合并 `develop` 的去脆化提交 `dcf4900a` 之后）。唯一的 error 是 `test_contest_entry_fee_pool::test_settle_releases_account_of_withdrawn_entry` 在共享开发库上的顺序性 flake——单独跑 `pytest tests/test_contest_entry_fee_pool.py -q` → 10 passed，与 `HEAD` 快照同源（`HEAD` 全量：4365 passed / 6 failed / 1 error），非本片引入。
  - `python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
  - `PYTHONPATH=. python scripts/check_source_catalog.py` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`。
  - `alembic current` == `alembic heads` == `20261260_market_source_health`（单头）。
- 剩余风险：①`SOURCE_ROUTING_MODE` 默认 `legacy`，能力路由的收益要等显式切 `routed` 才生效——P3 放量前需要在演练环境跑一轮「关东财 QUOTE → 60s 内 cooling → 走腾讯」的验收；②`index_quote` 仍是旁路（`IndexQuoteCache` 直连东财），P3 补腾讯 `get_index_quotes` 后一并接入；③健康表在请求路径上的写放大只做了「迁移才写 + 15s flush」，1000 次 `get_quote` 的写次数属估算（≤2 次迁移写 + 1 次 flush），未做压测；④P1 遗留的两条契约门禁（`test_migrations::test_single_head`、`test_schema::test_all_tables_registered`）在本片一并补上 `market_source*` 三张表与 20261259/20261260 两个 revision。

### ✅ 已落地：两个共享真库数据断言去脆化（2026-12-02 报）

- 问题：`test_pagination_envelope.py::test_lhb_seats_and_profiles_return_all` 写死 `lhb_seat_stats` 184 行，item 390 重新导出后是 183（seed `lhb_seat_stats: 183`），真库一换快照就红；`test_query_param_contract.py::test_ratio_fields_stay_within_unit_range` 用 `abs(ratio) <= 1` 当单位判据，盘中走东财实时源时撞上 `688845 N…`（科创板上市首日无涨跌幅限制，+285.04% → ratio 2.8504）——这不是库里的脏数据（`kline_daily` 最新日越界行 0），是合法行情。
- 修法：席位/画像总数从响应里取，只断「>50（测得出旧 limit=50 截断）/ ≤200（默认页一次取全）/ 信封与翻页自洽」；比例校验对 `N`（上市首日）/`C`（创业·科创板第 2–5 日）行的 `change_pct` 只守下界 `≥ -1`（跌不可能超过 -100%），其余行仍守 `[-1,1]`。
- 验证（真实退出码）：`pytest tests/test_pagination_envelope.py tests/test_query_param_contract.py -q` → 22 passed；`ruff check` 两文件 → All checks passed；mypy 两个改动文件 0 error（全项目存量 459 条未变）；`python scripts/check_docs.py` → 0 error(s) 0 warning(s)。

### ✅ 已落地：P1 合一源注册表（item 393，2026-12-02 报）

- 问题：行情源定义散在三处——`registry.py` 的 `SOURCE_FACTORIES` / `CAPABILITY_FACTORIES` / `PRIMARY_METHODS` 字典、`system/domain/datasource.py` 里每个端点的 `degradation_options`、以及调度器/探活里对各 adapter 方法的直接约定。加一个源或改一条降级链要同步改多处，漏一处就静默少一条备份。
- 修法（按 `design/marketdata-multisource-architecture.md` §4 的 P1.1–P1.6）：
  1. **能力枚举**：`shared/kernel/data_capability.py` 新增 `DataCapability(StrEnum)` 25 个成员（`quote` / `depth` / `kline_stock` / `kline_index` / `kline_index_all` / `pool_snapshot` / `news` …），值是稳定字符串，路由键从此是能力不是端点。
  2. **代码目录**：`marketdata/domain/source_catalog.py` 定义 `SourceCapabilitySpec` / `SourceSpec` / `BUILTIN_SOURCES`（6 源 × 能力 × adapter 方法 × mode/equivalence/limitations/min_rows）。补了两处设计稿没写的字段：`SourceSpec.priority`（承载 seed 默认优先级）与 `SourceCapabilitySpec.adapter`（同源不同用途要换适配器：竞价/日快照/日历、新浪 K 线、同花顺资讯）。
  3. **registry 读目录**：删掉三个字典与 `PRIMARY_METHODS`，改为 `sources_for` / `methods_for` / `validate_adapter` / `primary_surface_methods`；`build` / `adapter_spec` / `resolve` 签名不变。
  4. **端点带能力**：`EndpointSpec` 加 `capability` + `extra_capabilities`，28 个端点全部映射（`pool_flow` / `seat-stats` 本地派生不声明）；删除静态 `degradation` / `degradation_options`，降级选项改由能力反查源目录（`application/datasources.py` 的 `validate_degradation`），`GET /admin/datasources` 每项新增 `capability` / `extra_capabilities` / `routing`。
  5. **物化与门禁**：迁移 `20261259_market_source_catalog` 建 `market_source` / `market_source_capability`（只建表、不写数据、不导入 app 代码）；`infrastructure/source_catalog_seed.py` 启动 seed（目录新增→插、目录删除→只置 `enabled=false` 并留「catalog 已移除」、两边都有→只刷 label，管理员改的 `enabled`/`priority` 不覆盖）；`scripts/check_source_catalog.py` 校验「端点→能力→源→adapter 方法」链路与每个能力至少一个源；`main.py` 在 `seed_lhb_reference` 之后接线，表不存在只记日志。
  6. **管理 API**：`GET /admin/datasources/sources`（源×能力矩阵 + 每能力路由顺序）、`PATCH /admin/datasources/sources/{source}`、`PATCH /admin/datasources/sources/{source}/capabilities/{capability}`；读写权限沿用 `datasource:endpoint:read|write`，写操作落 `audit_log`（`datasource.source_update` / `datasource.route_update`）；表未迁移返回 503 `datasource.catalog_unavailable` 而不是空列表。
- 为什么 DB 只存开关与优先级：`methods` / `mode` / `adapter` 是代码事实，改了要发版，写进 DB 就会出现「库里说东财能做五档、代码里抛 DataUnavailable」这类谎言；能力声明必须跟着代码走。
- 验证（真实退出码）：
  - `ruff check app scripts tests` → All checks passed。
  - `mypy`（改动 12 个源文件 + 1 个脚本，与 `HEAD^` 导出快照逐条对比）→ 全项目 459 errors 集合前后**完全一致**（新增代码 0 error；改动文件内 17 条存量：`container.py` 9 条 `LockedFirstSnapshot` vs `MarketSnapshotPort`、`main.py` 8 条 `Any | None` / union-attr / `TradingAccountPort`，仅行号因新增代码平移）。
  - `pytest tests/test_source_catalog.py tests/test_source_catalog_admin.py tests/test_source_catalog_seed.py tests/test_datasource_registry.py tests/test_adapter_conformance.py tests/test_admin_datasources.py -q` → **94 passed, 3 skipped**（skipped 是真库未跑本迁移，按约定不在共享库升到未发布 revision；seed 幂等在临时 schema 单独验证：首次 6 源/35 能力，第二次全 0，改优先级后 seed 不覆盖，目录删源只停用不删行）。
  - `pytest tests -q -k "datasource or source or collector or container or marketdata or admin_datasources"` → **188 passed, 3 skipped**。
  - `python -m scripts.check_source_catalog` → `source catalog ok: 6 sources, 28 endpoints, 25 capabilities`，exit 0。
  - `python -m alembic heads` → 单头 `20261259_market_source_catalog`；`alembic upgrade ... --sql` 可离线渲染。
- 剩余风险：①迁移 DDL 已在隔离 schema（`p1_verify`，用完即删）真实执行通过：2 表 + 主键/外键/CHECK（`ck_market_source_capability_equivalence`）+ 部分索引 `ix_msc_cap_priority`，重复执行按预期报 `DuplicateTableError`；但共享开发库的 `alembic current` 仍是 `20261258_leaderboard_snapshot`（按约定不把共享库升到未发布 revision），`current == heads` 要等合并后由 CI/发布流程完成；②`market_source_health`、按能力的真实路由（RouteSelector）属 P2，管理页 `health` 目前固定 `null` 并带 `health_note`；③P1 容器仍按 `marketdata_source` 单主源装配，目录能力校验替代了 `PRIMARY_METHODS`，行为与之前一致；④管理端 PATCH 改优先级后，P1 的端点 `routing` 立刻反映，但采集线程仍走固定降级链，要等 P2 才真正按路由执行。

### ✅ 已落地：listener 配对即落盘（配对码换 apikey 不再二次导入，item 391，2026-12-02 报）

- 问题：首次接入时 `POST /api/v1/pairing/exchange` 只把 apikey 回给调用方，**key 不落盘**。用户得先 `curl` 换码、再把明文粘进安装命令（`-ApiKey <apikey>`），装完 MCP 配置还得再粘一遍——这就是「二次导入」；明文还留在终端历史、`ps` / WMI 的进程参数和模型上下文里。新环境按 install.md 走，配对之后本机没有任何一份 key。
- 修法（换码与落盘绑成同一步）：
  1. **分发脚本**（`backend/app/agent/listener/install_scripts.py`）：新增 `-Action pair -PairCode <码>`（PS1）/ `--action pair --pair-code <码>`（SH）。调 exchange 拿 `data.apikey` + `data.agent_id`，直接 `Write-KeyFile` / `write_key_file` 写进 `~/.arena-runs/agent-<id>/api-key`（Windows `icacls` 去继承，POSIX `umask 077` + `chmod 600`），并打印 agent id 与「MCP 配置从文件读 key」的写法。`pair` 是 `switch` / `case` **之前**的独立分支：首次接入时本机还没有 key，agent id 正是换码响应带回来的，顺序反了就成了「必须先有 key 才能换 key」。
  2. **开发用安装器**（`backend/app/agent/listener/installer.py`）：`python -m app.agent.listener.installer pair --pair-code <码>`，核心是 `exchange_pairing_code(spec, code)` → `PairResult`（`--json` 出 `{ok,message,agent_id,agent_name,key_path,mcp_server}`）。本机开发与单测走这条，语义与分发脚本逐条对拍。
  3. **install.md**（`backend/app/identity/api/install_docs.py`）：第 1 步改成「换码和落盘是同一步」；第 2 步标题改「记住 apikey（已经自动落盘）」并删掉「手工复制 key 进安装命令」的要求；第 4 步两条安装命令去掉 `-ApiKey <apikey>` / `--api-key <apikey>`；第 6 步轮换改为「重新生成配对码再 pair」；同机多 agent 段改为各自 pair 再 install。运行包 `bundle.py` 的 README 同步。
- 为什么不做成「只回 key，让 agent 自己写」：那等于把落盘交给每个接入方各实现一遍，漏一个就回到二次导入；分发脚本是新环境唯一一定会跑的入口。为什么不把 `installer.py` 打进运行包让脚本调用它：运行包刻意不含安装器（`test_zip_is_self_contained` 守着），首次接入的机器上没有本仓库。
- 测试：`tests/test_listener_installer.py` 5 条（落盘路径与 600、`launch_args` 只传 `--api-key-file`、轮换覆盖旧 key、配对失败不落空文件、缺码报错、CLI 只打印路径不打印明文）；`tests/test_listener_distribution.py` 2 条（两段脚本的 pair 分支必须早于 agent id 解析且换码即写 key；sh 真跑连不上服务端时 exit 2 且不留空 key 文件）；`tests/test_install_docs.py` 1 条（文档不再要求手工传明文，第 1 步在第 2 步之前）。
- 文档：`docs/agent-listener.md` §13.1（五种用法，加 `pair`）、§13.3（配对即落盘 / 轮换改走配对码）、装 listener 的两平台示例。
- 验证（真实退出码，rebase 到 `origin/develop`@`4c2704f9` 之后）：`cd backend && python -m pytest tests -q` → **4334 passed, 7 skipped, 2 failed**（两个失败都在共享开发库的数据断言上、与本次改动无关：`test_pagination_envelope.py::test_lhb_seats_and_profiles_return_all` 硬编码 184 而库里 `lhb_seat_stats` 是 item 390 导出的 183；`test_query_param_contract.py::test_ratio_fields_stay_within_unit_range` 撞到 `market/ranking[0].change_pct = 2.8504` 这条脏数据）；改动面 `pytest tests/test_listener_installer.py tests/test_listener_distribution.py tests/test_install_docs.py tests/test_skill_package.py tests/test_listener.py -q` → **216 passed, 1 skipped**；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s) 0 warning(s)；`python -m scripts.check_changelog_monotonic` → [OK]（350 → 351 段）。mypy 全项目存量债务未变，本次新增代码 0 error。
- 环境备注：本 worktree 原本没有 `backend/.env`，DB 依赖用例全报 `password authentication failed for user "postgres"`（17 failed / 18 errors）；从主 checkout 拷一份 `.env`（gitignore 内、不入库）后只剩上面两个数据断言失败。
- 剩余：不改 `POST /api/v1/pairing/exchange` 的响应形状（仍是 `{code,message,data}`）；不做向后兼容——`-ApiKey` 仍可用但不再出现在 install.md 主链路。

### ✅ 已落地：system prompt 引导工作区/记忆/自动化机制（item 392，2026-12-02 报）

- 问题：owner 的测试 agent 工作区里已经有 `AGENTS.md` / `SOUL.md` / `MEMORY.md` / `memory/` / `outputs/`，但 system prompt 只在动态 `memory` 段写了一句「阅读 AGENTS.md 和 SOUL.md 恢复长期协作约定」——没说其它文件是干什么的、什么时候该读、判断和结论该写到哪个文件。结果是绝大多数文件从不被使用，`MEMORY.md` 长期只有一行标题；`note_add` / `desk_set` / `plan_create` / `agenda_add` / `wake_schedule` / `output_write` 这些机制也没有「什么场景该用哪个」的引导。另外两处具体错误：`config` 段的盯盘明细写成不存在的工具 `watch_list`（实际是 `watchlist_get`）；「你是谁」段没有要求 agent 先核对身份。
- 修法（只动 prompt 与文档，不动交易/采集链路）：
  1. **新增第 12 个 system 段 `workspace`**（`## 工作区与长期记忆`，`prompt.py` 的 `_workspace_section`，位于 `capabilities` 与 `tools` 之间）：①文件与目录逐项说明用途，标清必读（`AGENTS.md` / `SOUL.md` / `MEMORY.md` 索引）与按需（`memory/<topic>.md` / `outputs/`），并写明 `runs/`、`.arena-meta.json`、`.greeted`、`outbox.db`、`api-key` 是平台文件不要动、`api-key` 绝不进记忆，`CLAUDE.md` 只是 CLI 转发入口；②「什么时候读」——新会话读 AGENTS+SOUL+MEMORY 索引，之后每轮先看 `memory` 动态段的索引，按需 Read，判断前先用 desk/note/plan/agenda 读工具；文件缺失就跳过；③「记忆写在哪里」——跨会话事实→`MEMORY.md`，主题证据→`memory/<topic>.md`，一次判断→`note_add`（append-only），当前立场→`desk_set`，可执行设想→`plan_create/plan_update`，未来时点→`agenda_add`（只到点叫醒用 `wake_schedule`），留档报告→`output_write`；密钥、流水、易过期盘口数字不写。本机工具关闭时只保留「工作区文件不可读写」的降级说明。
  2. **`capabilities` 补「主动」一条**：等行情条件就设盯盘、等时点就写议程/排唤醒、动手前把设想写进计划（触发/仓位/止损/失效），并写明「平台没有条件单、不会自动砍仓，止损和失效是判断线」；owner 开自动执行时，平台事件唤醒可在连续竞价按额度自主下单，被拒提醒 owner 不重试。不写比赛/打法规则条文，只写机制与时机。
  3. **身份核对前移**：`_who` / `_who_non_trader` 都加「先用 `agent_whoami` 核对 `agent_id` 与名字，和记录或 owner 说的不一致就停下来问，不要用错身份继续」。
  4. **修错误工具名**：`config` 段 `watch_list` → `watchlist_get`；`docs/design/system-prompt-composition.md`、`docs/plan/273-s1-implementation-report.md`、`agent_environment.py` docstring 同步。
  5. `PROMPT_SECTION_KEYS` 11 → 12（`workspace` 自动进入 `REQUIRED_SECTION_KEYS`），`PROMPT_BUILD_VERSION` 4 → 5：system 文本和段结构都变了，存量会话必须重建一次才能拿到新契约；`strategy/domain/role_profile.py` 的 `_PROMPT_SECTIONS` 同步加 `workspace`（`/agent/me` 下发的角色档位清单不能漏）。
- 为什么单开一段而不是塞进 `capabilities`：`capabilities` 的契约是「能做什么、不列工具名」，文件用途与记忆落点是另一种契约；混在一起会让能力段重新长出工具名和操作细节。放在静态段而不是动态 `memory` 段，是因为「文件怎么用、记忆写哪里」跨会话不变；记忆内容和索引仍由动态段每轮补。
- 测试：新增 `backend/tests/test_prompt_workspace_guide.py` 5 条（文件清单/必读按需/触发、记忆落点全覆盖、本机工具关闭降级、`watchlist_get` 且无 `watch_list`、静态段含 `agent_whoami`）；`test_prompt_section_keys_sync.py`、`test_prompt_environment_sections.py`、`test_prompt_layering.py`、`test_memory_files.py`、`test_prompt_memory_cap.py`、`test_prompt_system_channel.py` 同步 12 段；`prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重新生成。
- 验证（真实退出码）：
  - `ruff check app tests` → All checks passed。
  - `pytest tests/test_prompt_workspace_guide.py tests/test_prompt_memory_cap.py tests/test_prompt_section_keys_sync.py tests/test_prompt_layering.py tests/test_memory_files.py tests/test_prompt_environment_sections.py tests/test_prompt_system_channel.py tests/test_agent_prompt_audit.py tests/test_install_docs.py tests/test_skill_package.py -q` → **238 passed**，exit 0。
  - `mypy`（改动 4 个源文件）→ 3 errors，与 `HEAD` 副本逐行一致（`prompt.py:1893 _CONTEST_STATUS_LABELS no-redef`、`agent_environment.py:302`、`context_audit.py:204`），本次未新增类型错误；全项目存量 459 errors 债务不变。
  - `python scripts/check_docs.py` → 0 error(s), 0 warning(s)。
  - `python -m scripts.check_changelog_monotonic` → [OK]。
- 剩余风险：①存量会话在下次唤醒各重建一次（`PROMPT_BUILD_VERSION` 4→5），一次性成本；②system 字数增加约 1k（样例 full prompt 6008 字符），换来的是文件与记忆的长期契约；③`runs/`、`.greeted`、`outbox.db` 仍是 agent 不读的「平台文件」——这是有意为之，prompt 已明确告诉 agent 不要动，不再算「死文件」误导；④`watch_create` / `watch_cancel` 的用法仍只在工具描述里，prompt 只写「设盯盘条件」的时机，未列条件语法（避免把规则条文搬进 system）。
### ✅ 已落地：安装文档与技能包补齐自动化交易引导（2026-12-02 报）

- 问题：`/api/v1/install.md` 讲到「和 owner 确认初始化配置」就结束了，没有说怎么打开自动执行、mandate 的单位是什么、条件单/原生止损到底能不能自动成交；agent 侧 `SKILL.md` 也只讲下单工具，容易把「提醒链」误当成「服务端自动单」。
- 改法（纯文档，不改交易/风控行为）：
  1. `backend/app/identity/api/install_docs.py` 第 5 步新增 `### 5.4 自动化交易`：`auto_level` / `autoexec_enabled` / 账户 mandate 三件事；`max_position_pct`/`max_gross_pct`/`max_daily_loss_pct` 明确为 ratio（`0.03=3%`），运行时以 `account_query(...).fact.rules.mandate` 为准；连续竞价时段与 `max_held_orders_per_day` 额度；三闸顺序；能力边界（无条件单/触发价，原生止损止盈只发 `risk.stop_loss`/`risk.take_profit` 提醒，watch 只发 `market.watch_hit`）；`watch_create` 的 metric/op/ratio 语法与 30 秒评估口径。原 5.4 顺延为 5.5。
  2. 第 6 步新增 `### 6.1 装完先自证`：`/health`（进程）、`/api/v1/market/index-snapshot`（数据库）、`/api/v1/listener/status` 四字段（`online` / `last_seen_at` / `listener_version` / `missing_capabilities`）；原更新内容归入 6.2。
  3. `backend/app/identity/api/SKILL.md` 增加「自动化交易（自动执行 / 边界 / 盯盘）」一节，与 install.md 同一口径，明确 agent 不能自己开总开关、改 mandate。
  4. `backend/tests/test_install_docs.py` 新增 3 条断言，钉住上述边界，防止后续文档漂移成「已支持条件单」。
- 为什么不写「条件单」：当前 `order_place` 只有限价单，没有 trigger；原生止损止盈是 `pulse_rules` 生成的提醒事件，不是服务端代平仓。文档只写代码已有能力（owner 硬性要求）。
- 验证（本 worktree 实跑）：`cd backend && python -m pytest tests/test_install_docs.py tests/test_skill_package.py -q` → **52 passed**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**；`python -m scripts.check_changelog_monotonic` → **[OK]**（origin/develop 349 段 → HEAD 349 段，未少段）；`ruff check app/identity/api/install_docs.py tests/test_install_docs.py` → **All checks passed**。

### ✅ 已落地：龙虎榜别名/画像参考数据导出入库（item 390，2026-12-02 报）

- 问题：`lhb_seat_alias`（286）/ `lhb_alias_seat`（287）/ `lhb_alias_profile`（93）是人工维护的参考数据，**没有任何代码路径能从东财重建**；`lhb_seat_stats` 虽可重算，但新环境没有 `lhb_record` + `lhb_seat` 原始历史。换一台机器/新库启动后，`dragon_tiger_get(view=seats)` 只剩营业部全名，`/api/v1/market/lhb/seats` 返回 `lhb.seats_empty`、`/lhb/profiles` 返回 `lhb.profiles_empty`，游资别名与 grade 全丢。数据只长在本地开发库里，属于「本地有、别处拿不到」。
- 修法（三件套，不改 schema、不改采集/派生逻辑、不改读路径）：
  1. **导出脚本** `backend/scripts/export_lhb_seed.py`：只读三张别名表全量 + 最新 `as_of_date` 的 `lhb_seat_stats` 整批，写成 `backend/app/marketdata/infrastructure/lhb_seed.json`（与 `holidays.json` 同目录同范式，437 KB / 849 行，LF 行尾）。**不导出** `lhb_record` / `lhb_seat`（可重采、体量大）；`created_at/updated_at/ingested_at` 也不导出，灌入时由 `server_default now()` 重新生成——归档数据在目标环境的 `ingested_at` 应是「灌进来的时刻」。数值用字符串保精度（`Decimal`→`str`），日期用 ISO。支持 `--out` / `--dry-run`；stats 为空直接报错（避免导出一份没有评级的文件还以为成功）。
  2. **启动幂等 seed** `backend/app/marketdata/infrastructure/lhb_seed.py` 的 `seed_lhb_reference(session)`：`pg_insert(...).on_conflict_do_nothing(index_elements=<各自 PK>)`，四表 PK 分别是 `seat_code` / `(alias,seat_code)` / `alias` / `(seat_code,as_of_date)`；反序列化按列类型把字符串转回 `Decimal` / `date`，JSONB 的 `tags/top_seats/top_codes` 原样传。`main.py` lifespan 在 strategy 预设之后用 `try/except` 调用（表不存在/库没起只记日志，不拖垮启动）。
  3. **为什么选启动 seed 而不是 Alembic 数据迁移**：这份数据要能随开发库继续演进后**重导重灌**，迁移只能跑一次且回滚语义重；seed 是「缺了才补」，控制台改过的别名与 `lhb_alias_profile` 的 `tags/style/description` 不会被重启冲回导出时的旧值。仓库已有 `seed_presets()` 这个启动 seed 范式，保持一致。对已有数据的库（含共享开发库）跑是 no-op。
- 已知口径：`lhb_seat_stats` 只种导出当日那一批快照；新环境在采集 + `backfill_lhb_seat_stats.py` 跑起来之前，`/lhb/seats` 的评级会停在 2026-12-01；一旦有更新的批次，`latest_seat_stats()` 按 `max(as_of_date)` 自然切走，种子不挡路。别名表是人工数据，导出后新增的别名需要重跑脚本才会进文件。
- 测试：`backend/tests/test_lhb_seed.py` 两条（`pytestmark = pytest.mark.asyncio(loop_scope="session")`，外层事务 + `join_transaction_mode="create_savepoint"`，跑完整体回滚，不往库里留行）——①按种子主键逐表核对行数与文件一致、第二次 seed 四表均插 0 行；②把某条画像的 `style/description/tags` 改成哨兵值后再 seed，断言哨兵值原样保留。
- 验证（真实退出码）：
  - 导出：`python -m scripts.export_lhb_seed` → `lhb_seat_alias=286 / lhb_alias_seat=287 / lhb_alias_profile=93 / lhb_seat_stats=183（as_of=2026-12-01）`，与开发库 `select count(*)` 逐表一致（exit 0）。
  - 共享开发库 `ashare_arena_uuid_v1`：seed 连跑两次四表均 `0` 行（no-op），别名表行数与统计日期行数不变，哨兵行 0。
  - 空库（WSL PG16 新建 `arena_item390`，`alembic upgrade head` 后）：seed 第一次 `286/287/93/183`、第二次全 `0`；`TRUNCATE` 四表后起后端（uvicorn 8717，`DATABASE_URL` 指向该库），lifespan 日志 `龙虎榜参考数据种子写入：{'lhb_seat_alias': 286, 'lhb_alias_seat': 287, 'lhb_alias_profile': 93, 'lhb_seat_stats': 183}`，随后 `GET /api/v1/market/lhb/profiles` → `count=93`（首条「量化打板」带 `style/grade=B/tags`）、`GET /api/v1/market/lhb/seats` → `count=183`（首条国泰海通总部 `grade=S`），均 HTTP 200。
  - 门禁：`ruff check app tests scripts/export_lhb_seed.py` → All checks passed；新文件 `mypy --follow-imports=skip` → Success: no issues found in 3 source files（全项目存量 459 errors 债务未变，`app/main.py` 报错行均在本次改动之外）；`pytest tests -q -rs`（一次性空库 `arena_item390` + `ARENA_TEST_ALLOW_EMPTY_DB=1`）→ **4288 passed, 44 skipped, 0 failed**，exit 0（skip 全是需要真实采集数据的 `env_data` 用例）；`scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → [OK]。
- 剩余风险：①新环境的 `/lhb/seats` 评级停在导出快照（2026-12-01），要等 `sync --what lhb` + `backfill_lhb_seat_stats.py` 跑出更新批次才会往前切；②别名表继续人工增长后必须重跑导出脚本并提交 JSON，否则新别名仍只在本地；③文件 437 KB 随包进入镜像/仓库，若以后画像字段继续变大，可考虑拆成按表分文件（当前 849 行按单文件一次提交可接受）；④本片只在 WSL PG16 一次性空库与共享开发库验证过，共享库未写入任何行。

### ✅ 已落地：日亏损熔断误触发（item 385，2026-12-02 报）

- 现象：owner 在 `/me/accounts` 收到横幅「[风控] awu-alpha 触发 日亏损熔断；当日亏损 +100.00%，阈值 +20.00%；权益 0.00（日初 99000.00）」，但该 agent 已空仓多日；横幅不写账户，读起来像整个 agent 被熔断；「需人工解除」却没有用户可用的入口。
- 根因（只读诊断，开发库 `ashare_arena_uuid_v1`）：`scan_daily_loss` 遍历 `repo.list_accounts()` 时**不排除已归档账户**，且只检查 `day_start_equity` 非空非正、**不校验 `day_start_date == today`**。2026-12-01 00:55 归档清零的两个比赛账户（`ea2fe31b` 账户 #17、`89e3bc08` 账户 #8）还挂着 11-30 的基准 99000 / 99965.99；09:20 的 `record_day_start_equity` 对 `equity<=0` 只记 gap、**保留旧基准**，于是 09:31 巡检每天算出「0 权益 vs 99000 = 亏 100%」并置位一次。置位后事件 `subject_type=agent`、通知模板只印 agent 名 → 看起来是 agent 级熔断；事件 dedupe 也用 `agent_key`，同 agent 第二个账户的事件会被吞。
- 修法（三片）：
  1. **巡检守卫**：`scan_daily_loss` 跳过 `account.archived`（报告里计数 + gap）；`day_start_date != today` → gap `account:{id}.baseline.stale`；`snapshot.equity <= 0` → gap `account:{id}.equity.not_positive`，都不判亏损。`trip_daily_loss` 同步加「基准必须是当日」「权益必须为正」两道短路。`record_day_start_equity` 跳过归档账户；权益非正时**清空旧基准**（`day_start_equity/day_start_date = NULL`）而不是留着。日终 `SnapshotDailyEquity` 也不再给归档账户续写快照。
  2. **账户级事件与通知**：`risk.daily_loss_limit` 的 dedupe 改 `dailyloss:{account_id}:{day}`，payload 增 `account_name`；通知标题改为 `[风控] <agent> · <账户名>（<id 前 8 位>…） 触发 …`，亏损用负号（`-100.00%`），阈值不带符号（`20.00%`）；「处置」行默认给自助解除入口，不再依赖 payload 是否带 `hint`。`/my/accounts` 与详情新增 `breaker` 字段（当日生效熔断的 `to_payload()`，无则 `null`）。拒单 detail 增 `account_id/account_name/resume`。
  3. **用户自助解除**：`POST /api/v1/my/accounts/{account_id}/breaker/clear`（JWT，`UserDep`）——只解自己账户（他人 404 `account.not_found`）、只解当日生效熔断（无 → 409 `risk.breaker.not_active`）、审计 `risk.breaker.clear`（`cleared_by=user:<name>`，不删行）。解除只解熔断闸门：当日亏损 mandate 独立判定，权益仍在阈值下方时开新仓仍被 `risk.mandate.daily_loss` 拒；owner 通道与管理员通道保持原样。
  4. **前端标签**：`frontend/src/lib/labels.ts` 的 `LedgerType` 加 `writeoff: "运维清零"`（`test_query_param_contract` 会校验每个后端枚举都有前端标签）。
  5. **账本口径**：`writeoff_orphan_contest_accounts.py` 清零时同事务补一条 `oms_ledger(type='writeoff', delta_cash=-cash, balance_after=0)`（dedupe `writeoff:{account_id}`），`FLOW_LEDGER_TYPES` 纳入 `writeoff`，日终 `net_flow` 才算得平——否则 `89e3bc08` 12-01 清零 99,930.99 会永久留在日历上冒充当日亏损。历史数据未回填（待 owner 批）。
- 文档：`docs/risk-control.md` §五 M、`docs/event-catalog.md` risk 段、`docs/api-reference.md`（新路由 + `breaker` 字段 + 拒单 detail）、`docs/notification.md` §五、`docs/data-model.md`（`oms_ledger.type` 与 `net_flow` 通道）。
- 测试：`tests/test_breaker.py`（归档 / 日初过期 / 零权益 / 日初缺失 / 按账户 dedupe）、新增 `tests/test_mandate_baseline.py`（09:20 四边界）、`tests/test_my_breaker_clear.py`（自助解除：成功 / 无生效熔断 409 / 他人账户 404）、`tests/test_notifications.py`（账户标题 + 负号 + 无 hint 兜底）、`tests/test_equity_daily.py`（归档账户不写快照、`writeoff` 计入净出入金）。
- 数据修正（解除今天两条误熔断、修 `89e3bc08` 的日历假亏）**未动**，等 owner 批准后单独执行。
- 验证（真实退出码）：一次性空库 `arena_item385`（WSL PG16，`alembic upgrade head` + `ARENA_TEST_ALLOW_EMPTY_DB=1`）跑 `pytest -q` → **4286 passed, 44 skipped, 0 failed**；`ruff check app scripts tests` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → [OK]；前端 `npx tsc -b` / `npm run lint` → exit 0。（共享开发库 `ashare_arena_uuid_v1` 未写入；临时库跑完即弃。）


### ✅ 已落地：金额/持仓序列化契约用例自造数据、空库真跑（item 384，2026-12-01 报）

- 问题：`tests/test_serialization_contract.py` 的 `test_account_money_fields_are_strings` / `test_position_price_fields_are_strings` 读的是「库里现成的那个 agent/账户」——CI 空库报 401 `尚未创建 agent` 被 `@env_data` skip 掉，开发库上报 404 `account.not_bound`（默认 agent 已无 active 绑定），两条契约长期没有任何门禁在实跑（main@`e2966490` / 基线 d3e2b08d 均如此）。
- 修法：两条用例改吃 `bound_account` 夹具（`pytest_asyncio`，`loop_scope="session"`，与 `api_client` 同环）。夹具自造完整链路：用户 principal + `user_account` → agent principal + `agent` + `wake_policy` → `capital_account`（落在用户 principal 上，与用户端开户同口径，金额 `200000.00 / 180000.50 / 1500.25 / 178500.25`、`day_start_equity=181000.00`、`day_start_date=今天`）→ `agent_account_binding(is_default=true)` → `oms_position(600519, 100 股, cost_price=12.3456, last_price=13.500)` → `IssueApiKey` 签 `zt_` 凭证；用例结束按外键反向删除，不写任何既有数据。`market` 在夹具里换成只回空表的 `_NoQuoteMarket`：契约验的是出口类型，不该跟着上游行情源飘。
- 断言加强（原来只断言「是 str」）：金额列一律匹配 `^-?\d+\.\d{2}$`（`Numeric(18,2)` 的标度不能被出口抹掉）、价格/成本匹配十进制字符串、`id/account_id/principal_id` 解析回 UUID 且**等于夹具造的那几个 id**、`available_cash=178500.25`、持仓 `market_value=1350.00` 与 `pnl=115.44`（价差 × 数量手算值）、`as_of` 显式以 `+08:00` 结尾。`@env_data` 从这两条上摘掉（它们不需要任何采集数据）。
- 注入验证（还原后 `git diff -- backend/app` 为空）：
  - `portfolio._account_payload` 的 `equity` 改 `str(...)` → `float(...)`：`test_account_money_fields_are_strings` 红（`AssertionError: equity = 181350.5（float）`），持仓用例仍绿。
  - `Position.to_payload` 的 `last_price` 改 `float(self.last_price)`：`test_position_price_fields_are_strings` 红（`AssertionError: last_price = 13.5（float）`），账户用例仍绿。
- 验证（WSL `Ubuntu-24.04` 上自建一次性 PG16 集群 `127.0.0.1:55433`，`arena_item384` 库只跑 `alembic upgrade head`，`ARENA_TEST_ALLOW_EMPTY_DB=1`）：
  - `pytest -q tests/test_serialization_contract.py -k "account_money or position_price" -rs` → `2 passed, 8 deselected`，**0 skipped / 0 failed**。
  - `pytest -q tests/test_serialization_contract.py -rs` → `3 passed, 7 skipped`；7 条 skip 全是同文件里依赖真行情数据的 `env_data` 用例（candidates / sector-flow / 涨停池 / 龙虎榜 / 角色 / 订阅），不属本片范围。
  - `ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → `[OK]`。
- 口径沉淀：`docs/testing.md` §六 新增「CI 空库口径：哪些用例自造数据、哪些仍需 seed」——记账数据（身份/账户/绑定/持仓/流水）用例自己 INSERT，不打 `env_data`；采集来的市场事实（日线/涨停池/龙虎榜/竞价）才打。并写明「不要读库里现成的第一个 agent/账户」，就是这次踩的坑。

### ✅ 已落地：`/my/accounts` 500 修复（账户锁投影覆盖主键，item 385，2026-12-01 报）

- 现象：owner 在 `/capital` 看到「读不到账户：服务内部错误：TypeError」，`GET /api/v1/my/accounts` 返回 500。真实栈（开发库 `ashare_arena_uuid_v1`，默认 secret 本地签 JWT 复现）：
  ```
  File ".../app/trading/api/binding_routes.py", line 306, in my_accounts
    items.sort(key=lambda item: (bool(item["archived"]), item["account_id"]))
  TypeError: '<' not supported between instances of 'str' and 'asyncpg.pgproto.pgproto.UUID'
  ```
- 根因：`contest_binding_lock` 的只读投影多带了一份 `"account_id": str(account_id)`；`_account_payload` 用 `payload.update(contest_lock)` 合并时把账户主键 UUID 覆盖成 str。个人户仍是 UUID、比赛户是 str，列表按 `account_id` 排序时混型直接 TypeError（不是 Decimal，也不是打法字段）。
- 修法：锁投影只描述比赛状态，不再返回/接收 `account_id`（账户身份归 `_account_payload`）；`ensure_contest_binding_unlockable` 的 409 `detail` 原本就先剔除再自己补 `account_id`，去掉参数后等价简化。前端契约不变（响应里仍只有一个 `account_id`，类型统一为字符串）。
- 回归：`tests/test_contest_account_binding_db.py::test_my_accounts_lists_personal_and_contest_accounts`（真库 + 真 app：owner 个人户 + 报名比赛户并存，`GET /my/accounts` 200、两户齐全、比赛户带 `contest_phase/binding_locked`）。已在修复前代码上确认该用例以同一条 TypeError 变红。`tests/test_contest_binding_lock.py::test_contest_binding_lock_projection_shape` 增断言「锁投影不含 account_id」。
- 验证：`ruff check app tests` → `All checks passed!`；`pytest -q tests/test_contest_binding_lock.py tests/test_contest_account_binding_db.py` → `20 passed`（真实退出码 0，共用开发库，临时行由 `_drop` 清干净）。

### ✅ 已落地：孤儿比赛账户余额清零 + 审计留痕（item 379 续二，2026-12-01 报）

- 背景（owner 2026-12-01 01:02 原话）：「清零并记审计（开发库测试残留）」。item 379 归档 9 个比赛账户（回池 19.9 万）后，还剩 7 个账户合计 **700,596.99** 现金无处可退——它们的 `principal` 行已不存在，或 principal 是 agent 且 `agent.owner_user_id` 为空，`refund_archived_account` 解不出归属用户本金池，于是 `cash` / `initial_capital` 一直挂在已归档账户上。
- 新脚本 `backend/scripts/writeoff_orphan_contest_accounts.py`（默认只读，`--apply` 才写；`--backup-file` 强制；`--account-id` 可重复，把一次执行精确限定在被点名的账户上，给的不在候选里就整次中止）。候选口径 = 已归档 + 比赛来源（`contest_id` 非空或 `source='contest'`）+ 余额字段非零 + 归属本金池不可达，与 `TradingRepository.resolve_user_principal` 同口径；`FOR UPDATE OF ca` 在事务内重读并与只读清单比对，`frozen_cash≠0` 或影响行数≠1 都中止。
- 写 `cash` / `initial_capital` / **`withdrawable_cash`** 三列为 0，账户保持归档、不删行、`user_capital` 不动（这些钱本来就没有归属池，回池等于凭空造钱）。连 `withdrawable_cash` 一起清是因为比赛账户该字段恒 0（`trading/domain/models.py`），其中 `89e3bc08…` 残留 99,930.99，只清 `cash` 会留下自相矛盾的资金三态。
- 审计：新增 action `trading.account.balance_writeoff`（`backend/app/shared/audit/actions.py` 加中文名「账户余额清零（运维脚本）」），`actor_type=system`、`actor_id=script:writeoff-orphan-contest-accounts`，`detail` 带原值/原因/备份文件路径/contest 与 principal，与余额更新**同一事务**（`shared.audit.record()`，append-only）。
- 执行结果（开发库 `ashare_arena_uuid_v1`，备份 `reports/item379-backup-orphans-20261201.dump`，`capital_account`+`audit_log` 656,425 字节）：7 个账户全零，审计 7 条（audit_id 56255–56261），已归档比赛账户里归属不可达者的 `cash` 合计 0.00、`withdrawable` 合计 0.00，`user_capital` 两行未变（999,000/599,000、1,600,000/1,300,000），`capital_account` 仍 32 行未删。
- 已知遗留：同类账户 `f6e830bb-0577-45f5-b1f7-78fdb0c348fd`（#106，contest 1329）`initial_capital = -2,000.00`（负数异常）、`cash` 已为 0，不在本次点名的 7 个之内故未动，待 owner 定是一并清零还是先查 -2000 来源。报告：`C:/Users/Administrator/.orca/bots/alawn/reports/item379-writeoff-report-20261201.md`。
- 验证：`ruff check` / `ruff format --check` 干净；`pytest backend/tests/test_labels_inventory.py` → `13 passed, 1 skipped`；复核 SQL 见报告 §4（真实退出码，共用开发库）。

### ✅ 已落地：比赛账户强绑定 + 报名自动订阅比赛事件 + 比赛账户自动命名（item 378，2026-12-01 报）

- 背景：比赛账户（`source="contest"`）原来只是「带 `contest_id` 的普通账户」——用户能在控制台把参赛 agent 与比赛账户解绑（`DELETE /my/agents/{id}/accounts/{account_id}`），钱还在比赛账户里、agent 却下不了单，榜单成绩与账户归属脱节；报名时平台只代订了 6 条生命周期事件，`contest.announced`/`entry_rejected`/`entry_cancelled` 等要用户自己订，漏订就「被淘汰了还以为在赛」；比赛账户名是空的（兜底 `账户 #<id>`），控制台里分不清哪笔是比赛用的。
- 三条口径（都只加判据、不改既有账务）：
  1. **强绑定**：赛期内（`applying`/`running`/`settling`）用户通道解绑直接 409 `account.contest_locked`，message 固定「比赛账户在赛期内与参赛 agent 强绑定，不可解绑」，`detail` 带 `contest_id/contest/contest_phase/status/start_date/end_date/account_id/binding_locked/binding_lock_reason`。**系统通道不受限**：结算归档（`release_contest_account`）、管理员 `DELETE /admin/accounts/{id}/bind`、agent 删除/退赛收口都传 `by_system=True`。
  2. **自动订阅**：报名成功（entry `active`）时替 agent 订阅 14 个比赛事件（`CONTEST_SUBSCRIPTION_EVENTS`：报名转折点与生命周期 10 个 joined/entry_requested/entry_approved/entry_rejected/entry_cancelled/announced/withdrawn/eliminated/cancelled/finished + item 377 的赛事事件源 4 个 session_open/session_close/rank_moved/rival_action；锁的清单必须是「实际订了什么」的超集，否则赛期内能把这四类退掉、自主循环静默停摆），赛期内这三处取消入口（`PUT /my/agents/{id}/subscription`、`PUT .../types/{event_type}`、`PATCH /agent/subscription`＝MCP `subscribe_update`）一律 409 `subscription.contest_locked`。**赛后选择：订阅行保留、锁解除**（不自动删——`wake_policy` 没有「谁加的」的记录，删行会把用户自己加的那条一起删掉），理由写进 `live_contest_subscription_locks` docstring。
  3. **自动命名**：`{赛事名}·{YYYYMMDD}-{YYYYMMDD}`，例 `周赛·20261201-20261208`。owner 原话「xx赛账户_开始-结束」里的「赛账户」后缀去掉（赛事名多含「赛」、账户名上限 32 字、`contest_id` 已表达账户性质），日期用 `YYYYMMDD` 排序友好且与横线区间不歧义；超 32 字只截赛事名（日期区间与期次后缀必须留全）；同户再建追加 `·第N期`。**历史账户不改名**。
- 为什么不订 `contest.status_changed`：订阅按类型匹配、无法按 `contest_id` 过滤，订了会让「别的赛事状态推进」也叫醒这个 agent；这层筛选留给 `where`。
- 实现落点：`competition/domain/account_name.py`（纯函数命名，含截断与期次）、`competition/domain/subscription.py`（类型白名单 14 条 = 生命周期 10 + `CONTEST_AUTONOMY_EVENTS`，加错误码/message）、`competition/infrastructure/subscription_lock.py`（`live_contest_subscription_locks`：join `contest_entry`+`contest`，只认 `active`，用 `contest_phase()` 过滤赛期相位）、`competition/application/agent_exit.py`（`ReleaseContestAccountsOnAgentExit`：active→归档解绑+withdrawn，pending→cancelled，不发 `contest.withdrawn` 事件的理由写在 docstring）、`trading/application/contest_gate.py`（`contest_binding_lock` 只读投影 + `ensure_contest_binding_unlockable` 判定，gate 读不到时 fail-closed 视为锁定）、`trading/application/binding.py`（`UnbindAccount(..., by_system=False)`）、`trading/api/binding_routes.py`（账户 payload 增 `contest_id/is_contest/contest_phase/binding_locked/binding_lock_reason`，三处读接口都带）、`shared/events/application/subscription.py`（`LockedSubscription` + `_require_locked`，用 `match_type` 与 `where_matches` 双重判定——把赛事从 `where` 里筛掉等于不投递，同样拒）、`shared/events/api/subscription_routes.py`（三个改订阅入口注入锁，GET 回 `locked_event_types`——**一条类型一项** `contest_id/contest/contest_phase/event_type/code/message`，前端按 `event_type` 禁用、`message` 当禁用原因，不抄第二份文案）、`identity/api/user_routes.py::delete_my_agent`（先跑比赛收口再删 agent）、`competition/application/contests.py`（报名传名字、`CONTEST_LIFECYCLE_EVENTS` 指向同一份清单（含赛事事件源四类））、`competition/infrastructure/adapters.py`（`ensure_account(..., name=)`＋`_contest_account_name` 期次）。
- 边界：账户名后缀是安全网——`uq_capital_account_contest_agent`（`contest_id`,`owner_agent_id`，无 `archived_at` 条件）让同一场比赛的同一 agent 永远只有一个比赛账户，真正区分多期的是赛事名+日期区间；索引若放宽（按赛期分户），期次后缀立刻生效。MCP 侧**没有**账户解绑工具（`account_mcp.py` 只有 `account_rules_get/update`），订阅侧的 MCP 出口 `subscribe_update` 走 `PATCH /agent/subscription`，已在同一处拦；前端只补类型字段（`MyAccount.binding_locked` 等五个可选字段），未做 UI。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`，已 rebase 到 origin/develop `94c3ac07`，含 item 377/379/380/379续二）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests -q` → `4308 passed, 6 skipped, 2 failed` EXIT=1（两条失败 `test_serialization_contract.py::test_account_money_fields_are_strings` / `::test_position_price_fields_are_strings`，在**基线 d3e2b08d 的干净 worktree 上同样失败**，原因是共享开发库里默认 agent 已无 active 绑定 → 404 `account.not_bound`，与本片无关）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0；前端 `tsc -b` / `vite build` / `lint`（含 `lint-ui-standards`：新增 0）/ `node --test src/**/*.test.ts`（276 passed）全部 EXIT=0。新增用例 41 条：`tests/test_contest_account_name.py`（14，命名与期次纯函数 + adapter 期次）、`tests/test_contest_binding_lock.py`（11，三档锁定相位/系统放行/个人账户放行/fail-closed/投影形状）、`tests/test_contest_subscription_lock.py`（10，保留放行/去类型拒/通配放行/换 contest_id 拒/`update_type` 拒/budget 不受影响）、`tests/test_contest_account_binding_db.py`（8：报名命名与重复报名单户、DB 唯一索引、赛期解绑 409 与 `by_system` 放行、报名自动订阅与赛后解锁、agent 退场归档+本金回池、pending 退场置 cancelled，外加 **2 条真 app HTTP 链路**——`DELETE /my/agents/{id}/accounts/{account_id}` 赛期内 409→赛后 200，`GET/PUT /my/agents/{id}/subscription` 的 `locked_event_types` 与 409→赛后放行；只用用例层测不出「路由有没有把 `by_system`/`locked` 传错、错误信封被包成别的形状」）。
- 与已合并条目的关系：`account.contest_locked` 这个码 item 380 已用于「比赛账户自助归档/删除」，本片复用它做「赛期内解绑」，三个入口在 `docs/api-reference.md` 的错误码表里合并成一行说明；订阅清单在本片 rebase 后并入 item 377 的 `CONTEST_AUTONOMY_EVENTS` 四项（锁的清单必须是「实际订了什么」的超集）。
- 未做：前端未做「比赛专用·赛期内锁定」的徽标与禁用态（只给字段与文档）；历史比赛账户未清洗改名；`contest.status_changed` 若要订需要在订阅层支持按 `contest_id` 过滤（当前靠 `where`）。
### ✅ 已落地：比赛不靠「塞规则」，靠「给输入 + 逼自驱」——赛事事件源 + 自主研究闭环（item 377，2026-12-01 报）

- 背景（owner 2026-11-30 原话）：「比赛规则 prompt 如果我加入 system_prompt 我担心 agent 偷懒，不主动。我希望的 agent 自己能够添加事件唤醒自己偷偷研究，把其他 agent 比下去……要做到主动就是定时器 + 原因/事件进行唤醒。」结论：比赛规则**不是**让 agent 背下来的条文，而是驱动他主动干活的外力 = 持续给有意义的输入（名次/差距/对手动作）+ 要求他自己排研究计划。与此前 item 368（比赛段瘦身成清单表）方向一致：规则细节按需 `contest_get`，常驻 prompt 只放「处境 + 要求」。
- 赛事事件源（四类，全部 `origin=scheduler`、payload 带 `target_agent_id` 定向投递，落 `backend/app/shared/events/domain/catalog.py` 三 dict + 前端 `event-catalog.ts`）：
  - `contest.session_open`（P1，每交易日 09:15）：盘前唤醒，带昨日名次/收益率/与前后名差距 + 今日日程提示；首日 `first_day=True` 无昨日名次。
  - `contest.session_close`（P1，每交易日 15:10）：盘后唤醒，带今日名次/收益率 + 复盘提示（写 note + 排明天议程）。
  - `contest.rank_moved`（P1）：收盘后名次较上次快照跨过阈值（默认 ±3 名，`rank_move_threshold` 可配）才发，带 current/previous/delta/gap。
  - `contest.rival_action`（P2）：收盘后主要对手（名次差 ≤ 阈值）当日成交额占其净值 ≥ 阈值（默认 20%，`rival_trade_ratio_threshold` 可配）才发，每人每天 ≤3 条；**只在收盘后发**，遵守「盘中只喂昨日、对手动作收盘后才给」的可见性口径。
- 名次基线：新增 `leaderboard_snapshot` 表（迁移 `20261258_leaderboard_snapshot`，`UNIQUE(contest_id, agent_id, trade_date)` + 两个 index）。收盘作业算完当日名次后逐人落一行（rank/return_pct/equity 三个 derived 值），`rank_moved` 的基线取同一 agent `max(id)` 最近一行；首日无基线 → 不发名次变化。此前 data-model 里的「规划中 `leaderboard_snapshot`」按此实现落表。
- 用例与调度：`backend/app/competition/application/contest_autonomy.py` 新增 `ContestSessionOpen` / `ContestSessionClose`；`backend/app/main.py` 注册两个 daily job（`contest-session-open` 09:15 / `contest-session-close` 15:10，`trading_day_only=True` 自动跳非交易日）。`_running_contests` 对齐 `ScanContestBusts` 口径：`list_contests(limit=200)` + 跳过 `settled_at`，覆盖「报名中已到期自动开赛」。对手成交额走 `TradingAccountPort.sum_turnover`（`func.sum(OmsTrade.amount)` 半开区间）。订阅：`CONTEST_AUTONOMY_EVENTS` 并入 `contests.py::_ensure_lifecycle_subscriptions`（参赛/开赛即订阅四类，幂等只加不删）。
- prompt 改写（`backend/app/agent/listener/prompt.py`）：`_competition` 段保持 368 的清单表不变，追加三行——**处境**（名次/收益/差距在每次赛事唤醒的事件内容里，实时用 `contest_me`、议程用 `agenda_list`）、**要求**（赛期内必须维护研究计划：`agenda_add` 登记 3–5 条带理由与假设的议程，每次研究唤醒后用 `note_add` 记假设与验证）、**赢才有意义**（情绪跟随/板块轮动/龙头打板都是可选打法，但要有假设与验证）。`EVENT_PLAYBOOKS` 加四类精确键；新增 `contest_autonomy_lines()` 渲染四类事件的「处境」（首日/常规/上升/下降分支），接进 `_directive_lines`，避免落到 dict repr 机器话。`PROMPT_BUILD_VERSION` 3→4，`prompt_golden.json` 重生成（差异：仅 `contest_slim_layers` 新增三行 + 赛事事件渲染行）。
- 自驱可观测（后端口径，前端另做）：`task_run.result` 记 `contests/entries/created/gaps`（开盘）与 `session_close/rank_moved/rival_action/snapshots/gaps`（收盘）；研究 note/agenda 按时间窗 + `agent_id` 过滤归集（`note`/`agenda_item` 表无 `contest_id` 列，跨场归集只能按赛期时间窗近似——局限已写进 docstring 与本节，未新增列以免动 agent 域）。
- 测试：新增真库 `backend/tests/test_contest_autonomy.py` 4 条（session_open 首日逐人定向 / rank_moved 跨阈值只发跨过的人 / rival_action 只通知名次差 ≤ 阈值的对手且带 turnover / 报名即订阅四类）。`test_competition.py` 订阅断言补 autonomy 四类；`test_schema.py` 表注册补 `leaderboard_snapshot`；`test_migrations.py` 单头更新为 `20261258_leaderboard_snapshot`。
- 文档：`docs/event-catalog.md`（contest 11→15 类 + 4 行 + 订阅/定向说明）、`docs/contest-config.md`（§2.8 两个新参数）、`docs/agent-wake-flow.md`（§1.9b 赛事事件源）、`docs/design/contest-lifecycle.md`（✅ 第 11 行 + §1.7 可见性口径）、`docs/data-model.md`（`leaderboard_snapshot` 落表）。
- 边界：`rival_action` 的「成交额/净值」是当日 15:10 的近似（`equity-close` 15:40 才落 `account_equity_daily`），阈值判断用收盘作业算出的当刻净值；研究指标只做「按时间窗 + agent 过滤」的最小口径，不新增 note/agenda 的 contest 标签列。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`，分支 `BBcactus/feat-contest-autonomy` 基于 origin/develop `77ac2d1a`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests -q` → `4265 passed, 6 skipped` EXIT=0；`scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → 通过。

### ✅ 已落地：用户自助归档 / 删除账户 + 本金回流（item 380，2026-12-01 报）

- 背景（owner 2026-12-01）：前端只能开户/改规则/绑 agent，不能归档或删除；agent 退赛后账户仍占着本金池，钱一直拿不回来。后端只有管理员通道（`/admin/accounts/{id}/archive|DELETE`）和比赛系统的 `release_contest_account`，用户通道没有出口。
- 新增接口（用户通道，`backend/app/trading/api/binding_routes.py`）：
  - `POST /api/v1/my/accounts/{id}/archive` → 用 `ArchivePersonalAccount`（`backend/app/trading/application/binding.py`）：先校验**比赛账户 409 `account.contest_locked`**、**有持仓/未成交委托 409 `account.has_open_exposure`**（detail `{positions, open_orders}`），再复用 `ArchiveAccount`——撤全部 active 绑定、写 `archived_at`、`refund_archived_account` 把可用现金全额退回本金池（`refund` 流水 + `capital_out` 账，盈亏记 `pool.total_capital`）、发 `account_archived` 事件。返回账户字段 + `capital_returned`（重复归档为 `"0"`），记 `account.archive` 审计。
  - `DELETE /api/v1/my/accounts/{id}` → 用 `DeletePersonalAccount`：比赛账户 409 `account.contest_locked`；未归档 409 `account.not_archived`；归档后仍有未退现金 409 `account.has_balance`；`count_account_activity` 任一非 0 → 409 `account.has_records`（detail 四类条数）。只有「已归档 + 零流水 + 零持仓」才物理删除，绑定行（归档后已撤销、外键 RESTRICT）随账户一起清。返回 `{account_id, deleted:true}`，记 `account.delete` 审计。
- 为什么加闸在用例层而不是路由：`_owned_account` 只管归属（别人的账户一律 404 `account.not_found`，不暴露存在性），业务判据（比赛户、持仓/在途、已归档、流水）属于用例，MCP 或后台将来复用同一份口径。**资金口径零新增**：归档复用 item 373 的 `refund_archived_account`，没有新的 ledger/transfer 类型。
- 为什么不给自助归档自动折算持仓：折算要取行情、写 `liquidate` 流水、撤在途单（`LiquidateAccountAtMarket`），那是退赛/赛后结算的语义；个人自助让用户先平仓/撤单，退回金额就等于他看到的可用现金，不会出现「钱退了但撮合又成交」。
- 为什么删除要求先归档：归档是唯一的资金回流路径；先归档再删保证「账户占用的本金已经退回池子」，否则删行会把 `initial_capital` 一起删掉、池子对不上。
- MCP：`/mcp/account` 只暴露 `account_rules_get` / `account_rules_update`（`backend/app/agent/api/account_mcp.py`），**未新增归档/删除工具**——破坏性资金操作留在 owner 的页面（用户通道 JWT），与「MCP 只做配置」的边界一致；agent 侧退赛仍走 `contest_withdraw`。
- 测试：新增 `backend/tests/test_my_account_archive_db.py`（真库 + 真 app，6 条）：归档→池恢复 100 万、账户现金 0、`refund` 流水 + `capital_out` 账、active 绑定 0、`account.archive` 审计、再 allocate → 409 `account.archived`、重复归档幂等不退钱；有持仓 / 有 `submitted` 委托 → 409 `account.has_open_exposure` 且账户/池子都不动；删除未归档 → `account.not_archived`，归档后有流水 → `account.has_records` 且行还在；纯空归档账户删除成功 + `account.delete` 审计；比赛账户（`contest_id` 非空）两条路径都 409 `account.contest_locked` 且现金/归档位不变；别人的账户两条路径都 404 `account.not_found`。
- 文档：`docs/api-reference.md`（用户账户表两行 + 关系语义 + 全部错误码）；`docs/account-ledger.md`（自助归档的两道闸与删除口径）；`docs/data-model.md`（归档/删除语义补 item 380）；`docs/shared/audit/actions.py` 登记 `account.archive` / `account.delete` 中文名。
- 前端需要的字段（下一步接）：归档响应里 `archived` / `archived_at` / `capital_returned`（字符串金额），错误 body 的 `data.code` 按上面五个码分支提示（先平仓/撤单、比赛户不可操作、先归档、改用归档、账户有未退资金）；列表继续用 `GET /my/accounts?include_archived=true` 的 `archived` 过滤。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests -q` → `4261 passed, 6 skipped` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0。
- 未做：前端归档/删除入口（本片只到接口）；MCP 未加工具；自助归档不自动折算持仓（按上面的理由要求先平仓/撤单）。
### ✅ 已落地：退赛后比赛账户归档与本金回池的遗留缺口（item 379，2026-12-01 报）

- 背景（owner 2026-12-01 实测「agent 退赛没有归档账户也没删除，本金一直占用着」）：item 373（584b3342，PR #211）已把 `WithdrawContest`/`CancelEntry`/`CancelContest`/`SettleContest` 接到 `release_contest_account`，但旧代码退赛只改报名状态、不动账户；且 develop 的收口范围仍有两个洞：①`CancelContest` 只处理 `EntryStatus.ACTIVE`，已退赛/已淘汰的报名账户永远不归档；②`SettleContest` 的 `released_accounts` 从榜单 items 收集，而 `GetLeaderboard` 跳过 `WITHDRAWN`，退赛账户结算时也不会被收口。开发库实证：contest 2（cancelled）下 `contest_entry=withdrawn`、账户 `1bb5e0c1-bb55-4368-bfb9-3751480437bd` 未归档、`initial_capital=100000`、现金 100000 一直占池；另有 8 个比赛账户的 contest 行已不存在、entry 也无、账户仍 active（共 80 万）。
- owner 现象与版本：**按 develop 代码走同一条链路无法复现**（新增真库用例证明新建的退赛账户会归档、解绑、回池）；开发库里的僵尸账户是 584b3342 之前的旧代码（退赛不调 release + 整场取消只看 ACTIVE）留下的存量，不是当前代码的新行为。新代码的两处遗留路径（整场取消、结算时取榜单）已在本片一并修掉。
- 实现：
  1. `backend/app/competition/application/contests.py::CancelContest`：跳过 `CANCELLED`/`REJECTED`，其余**所有带 `account_id` 的报名**都走 `release_contest_account`（含 `WITHDRAWN`/`ELIMINATED`）；报名费仍只退 `ACTIVE`（`refunded` 只统计 ACTIVE），非 ACTIVE 保留原状态，不被整场取消覆盖成 `cancelled`。
  2. `contests.py::SettleContest`：`released_accounts` 改为遍历 `repo.list_entries(contest_id)`，不再从榜单 items 收集——榜单跳过 `WITHDRAWN`，但结算收口必须覆盖全部报名；发奖/淘汰口径不变。
  3. 新增 `backend/scripts/diagnose_contest_accounts.py`：只读列出未归档比赛账户（`archived_at IS NULL AND (contest_id IS NOT NULL OR source='contest')`），按 `orphan_contest`（赛事行已删）/`terminal_contest`（赛事结束·取消·已结算）/`inactive_entry`（报名 withdrawn·eliminated·cancelled·rejected）/`orphan_entry`（报名行没了）/`ended_unsettled`（赛期已过未结算）/`ok` 分类，给出账户、agent、owner、占用本金、现金/持仓/快照市值、在用绑定数；`--apply` 才对可修三类调 `release_contest_account`（幂等前缀 `reconcile:contest:{id}:{agent}`），`ended_unsettled` 只报告、不动账户。修复入口需 owner 授权，本次只跑只读。
- 为什么对非 ACTIVE 报名也收口而不改状态：状态机已经记录「这个报名退出了」，整场取消再改写成 `cancelled` 会让审计/榜单口径失真；账户收口与报名状态是两件事，前者是资金正确性、后者是历史事实。
- 测试：`backend/tests/test_contest_entry_fee_pool.py` 新增两条真库用例——①`test_cancel_contest_releases_account_of_withdrawn_entry`（旧代码遗留的 withdrawn+未归档账户，整场取消后 `refunded=0`、账户清零、`archived_at` 非空、绑定 0、本金回池 `INITIAL`、报名仍 withdrawn）；②`test_settle_releases_account_of_withdrawn_entry`（赛期已过、报名 withdrawn，结算后 `released` 1 条、账户归档解绑、本金回池、无奖金）。原有退赛用例补齐了归档/回池断言。
- 文档：`docs/contest-config.md`（取消赛事改为「所有带账户的报名收口」、赛后改为「全部报名」、补对账脚本口径）；`docs/design/contest-lifecycle.md` §1.8 第 5 步与差距列表（新增 item 379 条目）。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests/test_contest_entry_fee_pool.py -q` → `10 passed` EXIT=0；相关 11 个比赛/数据健康测试文件 → `127 passed` EXIT=0；`pytest tests -q`（rebase 到 origin/develop `77ac2d1a` 后）→ `4263 passed, 6 skipped`（96.63s）EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0。
- 只读诊断输出（开发库，未 `--apply`）：未归档比赛账户 11 个、池账占用 1,100,000.00；`orphan_contest` 8 个占 800,000.00（contest 1325/1332/1333/1340/1347/1354 及两个无 contest_id 账户，均 agent 已删/无 owner、绑定仍 active）；`terminal_contest` 1 个占 100,000.00（contest 2，owner awu / agent awu-alpha）；`ok` 2 个（contest 1、1518 报名中）。这些存量需 owner 确认后跑 `--apply` 清理，本片不代为修复。
- 未做：旧存量账户的 `--apply` 收口（等 owner 授权）；`ended_unsettled` 赛事仍需管理员手动结算。

### ✅ 已落地：赛中/收盘后的持仓与榜单可见性（item 375，2026-11-30 报）

- 背景（`docs/design/contest-lifecycle.md` 缺口 ④）：排行榜/持仓没有盘中-收盘约束——`GetLeaderboard` 永远按实时行情重估，`positions` 只有数量、没有任何「什么时候能给谁看什么」的判据。盘中能看到别人买了什么，就能照着买（抄作业）。
- 选定口径（三条，服务端出口统一，REST + MCP 同源）：
  1. **自己的**持仓/成交：任何时刻**实时可见**。账户读路径本来就按 principal/agent 绑定解析（`trading/application/orders.py::resolve_account`），别人的账户压根查不出来（404），不需要再加一道。
  2. **别人的**持仓：**盘中只给数量（`positions`），收盘后给明细（`positions_detail`）**。选「盘中给数量」而不是「盘中完全不可见」，是因为数量只暴露仓位轻重、不暴露标的，榜单的「谁重仓谁轻仓」在盘中仍有信息价值；选「收盘后给明细」是因为收盘后持仓已定格，公开不产生任何交易优势。
  3. **排行榜**：**始终按实时收益排名，不做延迟口径**。收益率是标量，本身不泄露持仓结构；延迟排名会让榜单在盘中失去意义（agent 靠它判名次与爆仓线）。
- 实现：新增 `backend/app/competition/domain/visibility.py`——`contest_visibility(contest, now)` 纯函数（now 可注入），`is_intraday()` 用「交易日 09:15–15:00」判定（边界引用 `shared/kernel/time.py` 的 `PRE_MARKET_END`/`MARKET_CLOSE`，不另立一套）；赛事 `finished/archived/cancelled` 时不受交易时段约束，一律给明细。`AccountSnapshot` 新增 `positions_detail: tuple[PositionSnapshot, ...]`（code/name/qty/cost_price/last_price/market_value），由 `infrastructure/adapters.py::TradingAccountAdapter.snapshot(account_id, *, now=...)` 填充（顺带把「今日成交笔数」的 `trade_date` 改成同一个注入时点）。`GetLeaderboard.execute(..., now=...)` 按判定裁剪明细并把 `fact.visibility = {others_positions_visible, reason}` 下发；`GetContest` 同样带 `visibility`，agent 开赛前就知道此刻口径。`TradingAccountPort.snapshot` 加 `now` 关键字参数。
- 为什么放在 domain 而不是 adapter：可见性是**业务口径**（什么时候算盘中、赛事定格算不算收盘），不是数据源细节；放 domain 才能被 REST、MCP、结算三处共用同一份判定，且可以用注入的 now 做纯单测。
- 边界：MCP 的 `contest_leaderboard` 走同一个 REST 出口，所以 agent 看到的也是「盘中数量、收盘明细」；agent 自己的持仓走 `position_query`/`account_query`，实时可见不受影响。前端未新增展示（`LeaderboardRow` 补可选 `positions_detail`/`visibility` 类型），榜单仍只显示数量。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`，已 rebase 到 origin/develop `4ab3d21b`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests -q` → `4255 passed, 6 skipped` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0。新增用例：可见性纯单测 4 组（盘中 10:00 隐藏 / 收盘 15:30 给明细 / 周六与盘前给明细 / 赛事 finished·archived·cancelled 给明细）、榜单盘中隐藏明细、收盘后给明细（含 `snapshot_calls` 断言 now 一路透传）、`GetContest` 带 `visibility`。
- 未做：他人**交割单**（委托/成交历史）仍未实现，需单独接口（缺口 ⑤ 剩余部分）；前端未做「持仓明细」展示入口。
### ✅ 已落地：比赛账户禁止追加本金——入金只认报名首次注资（item 374，2026-11-30 报）

- 背景（`docs/design/contest-lifecycle.md` 缺口 ③）：比赛比的是同一笔 `initial_capital` 下的收益率，但 `AllocateCapital` 只校验归档/池余额/单账户上限，**没有任何比赛账户判据**——owner 自助、agent 或管理员都能在赛中给比赛账户加钱翻本。
- 判据：新增 `backend/app/trading/application/contest_gate.py::ensure_contest_topup_allowed(repo, account, *, today)`，与 `ensure_contest_trading_open` 同模块（比赛账户闸门只此一处）。对 `account.is_contest` 一律抛 409 `contest.topup_forbidden`，message 固定「比赛账户在赛期内不可追加本金」，detail 带 `contest_id / contest / status / phase / account_id / start_date / end_date / hint`；比赛行读不到时 fail-closed 抛 `contest.not_found`（detail 带 contest_id/account_id）。
- 接入点：`backend/app/trading/application/capital.py::AllocateCapital.execute` 在 `account.archived` 之后、额度校验之前调用；`initial_funding: bool = False` 是本片新增的唯一放行开关，`True` 只由 `backend/app/competition/application/contests.py::_fund_contest_account` 传（报名/审批通过建户的首次注资），并经 `TradingAccountPort.allocate_capital`（competition domain）与 `TradingAccountAdapter.allocate_capital`（infrastructure）透传。API 层不暴露该参数。
- 为什么按 `is_contest` 全阶段拦、不看 `allow_transfer` / phase：比赛期间随时能加钱等于允许翻本，破坏同一起跑线；`allow_transfer` 目前没有执行点（缺口 #8），若按它放行等于给「配置了 true 的赛事」开后门。因此从报名（applying）到结算/归档一律拒，phase 只进 detail 供调用方定位，不参与放行。
- 入口核查（owner 要求的三条）：①**owner 自助分配**存在（`POST /api/v1/my/accounts/{id}/allocate` → `AllocateCapital`），已拦；②**agent 分配**没有入口——MCP 挪本金工具已移除（`backend/app/identity/api/install_docs.py:393-395`），agent 只有只读 `capital_pool_get`（`backend/app/agent/domain/tool_capabilities.py:125,149`），无代码可拦；③**管理员充值**只有池级 `AdminGrantCapital`（`POST /api/v1/admin/capital/{principal_id}/grant`，`account_id` 恒空，不进账户），管理端没有账户级充值/改现金的接口（`PATCH /admin/accounts/{id}` 只改名）。池里的钱要进比赛账户仍只能走 `AllocateCapital`，因此三条入口在同一个判据收口。
- 不受影响：出金方向不动——`WithdrawCapital` 原有 `capital.contest_locked` 保留；赛后归档 `refund_archived_account` 全额回流本金池；成交卖出回款（`matching.py`）是赛内资金流转，不是追加本金。与 item 371 的衔接：报名费改从**本金池**扣（`charge_pool_fee`）后，`_fund_contest_account` 里的 `allocate_capital(initial_capital, initial_funding=True)` 仍是比赛账户唯一入金，池级扣费不经过本闸。
- 测试：`backend/tests/test_capital_pool.py` 新增 5 条（running / applying / finished 三阶段拒 + detail 断言、比赛行缺失 fail-closed、`initial_funding=True` 放行），并给假仓储补 `contest_gates` / `contest_trade_gate`；`test_withdraw_rejects_contest_account` 的注资改为走 `initial_funding=True`（原先直接分配，加闸后会被拒）。新增真库用例 `backend/tests/test_contest_no_topup_db.py`：临时 `contest` + `capital_account` 行，用真 `SqlTradingRepository` 跑 `AllocateCapital`，断言 `contest.topup_forbidden` / phase=running、账户现金与本金池一分未动、无流水残留；另一条断言首次注资在真库链路照常扣池（100000 → 池 900000）。`test_competition.py` 的假 `TradingAccountPort` 补 `initial_funding` 形参。
- 文档：`docs/design/contest-lifecycle.md`（§0 结论、§1.6 `allow_transfer` 行、§2 缺口 3 标已落地 + 新增已实现 10）；`docs/account-ledger.md`（`contest_id` 字段口径 + 防跑偏铁律 2 改为「双向锁死」）；`docs/contest-config.md`（`initial_capital` / `allow_transfer` 两行）；`docs/api-reference.md`（`/my/accounts/{id}/allocate` 错误码）。
- 边界：`allow_transfer` 仍未参数化（`docs/design/contest-lifecycle.md` 缺口 #8），当前口径是比赛账户一律禁双向划转；`CreateAccount` 虽带 `source` 形参，但唯一调用方（管理端建户）不暴露该参数，且不写 `contest_id`，不构成绕过路径。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`，已 rebase 到 origin/develop `e9336643`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests -q` → `4232 passed, 6 skipped`（含本片新增 7 条）EXIT=0；`scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`scripts.check_changelog_monotonic` → `[OK]` EXIT=0。
### ✅ 已落地：取消报名 / 退赛的本金回流（item 373，2026-11-30 报）

- 背景（owner 2026-11-30「取消报名退本金」+ `docs/design/contest-lifecycle.md` 缺口②）：报名后本金已从用户本金池分配进比赛账户，但取消报名只把报名费退池、本金仍锁在账户上；开赛后主动退赛更是只改状态——钱和持仓一起搁在那里，直到赛末结算才归档。结算归档也只退**可用现金**，持仓市值直接蒸发（同一处缺口）。
- 资金流向（改前 → 改后）：
  - 开赛前取消报名：改前 `refund_pool_fee(fee)` 回池 + 本金留在比赛账户；改后 `refund_pool_fee(fee)` 回池 + `release_contest_account(account)` → 可用现金（开赛前=纯现金=全额本金）经 `refund_archived_account` 回池，账户归档、绑定撤销。
  - 开赛后主动退赛：改前只置 `WITHDRAWN`；改后先撤在途委托、持仓按最新价折成现金，再归档回池——**本金按当时市值回流，报名费不退**（已进奖金池）。
  - 管理员取消赛事 / 赛末结算：同一收口；结算回执新增 `released`（逐 agent 退回金额）。
- 做了什么：
  - 新用例 `backend/app/trading/application/liquidation.py::LiquidateAccountAtMarket`：先取行情（拿锁前，不持锁发网络请求）→ 锁账户 → 撤 `submitted/partial` 在途单（买解冻 `frozen_cash`、卖解冻 `position.frozen_qty`，与 `orders.cancel_order` 同一套账）→ 逐票 `qty × 最新价` 写 `cash` 与流水 → 持仓清零 → 提交。返回 `LiquidateOutcome(converted, cash_after, cancelled_orders, positions, gaps)`。
  - `LedgerType.LIQUIDATE = "liquidate"`（「退赛折算」）：`delta_cash>0 / delta_qty<0`，dedupe `{prefix}:{code}`。**不塞进 `FLOW_LEDGER_TYPES`**——现金↔持仓的内部转换不算出入金，否则退赛当天会被算成「净流入」。
  - `backend/app/competition/domain/ports.py`：`TradingAccountPort.archive_account` 换成 `release_contest_account(account_id, *, note, dedupe_prefix) -> ContestAccountRelease | None`（`refunded/converted/cancelled_orders/positions/gaps`），把「先折算再归档」收成**一个**端口动作，避免调用方自己拼两步又拼错顺序。
  - `backend/app/competition/application/contests.py`：`CancelEntry`、`WithdrawContest`（构造签名改为 `(repo, trading)`，`routes.py` 同步传 `_trading(request)`）、`CancelContest`、`SettleContest` 四处接上收口；四处 dedupe 前缀 `contest:{id}:cancel|withdraw|cancelled|settle:{agent}`，事件与回执带 `capital_returned`。
  - `backend/app/trading/application/capital.py::refund_archived_account`：**修根因**——原来只 `pool.available_capital += amount`，盈利归档会让 `total - available` 变负、打破 `selfcheck/capital_pool.py` 的不变式（`total - available == Σ 未归档账户 initial_capital`）。现在 `total_capital += (amount - initial_capital)` 并把账户 `initial_capital` 清零。
  - 前端 `frontend/src/lib/labels.ts`：`LedgerType` 与 `LEDGER_TYPE_LABEL` 补 `liquidate: "退赛折算"`（`labelOf` 对未知值原样显示，不补的话页面上直接露英文）。
- 为什么这么定：
  - **按最新价折算，不强制平仓**：强制平仓要过「下单 → 队列 → matcher 每 3 秒扫描」，而账户归档后撮合结果落不回去（成交了钱已退回池子，`cash` 会被打成负数）；A 股 T+1 让当天买入的票当天卖不掉，退赛会卡住；榜单 net value 本来就是「现金 + 最新价 × 持仓」，用同口径折算才能让玩家看到的净值与退回的钱一致。折算不计佣金/印花税/过户费——没有真实成交对手方。代价：用 `liquidate` 而非 `sell`，因为 `sell` 必须对应真实成交回报，否则 agent 读流水会被误导。
  - **缺价就拒**：行情拿不到退回 `position.last_price`，两者都没有直接 `contest.price_unavailable` 失败。折算是「拿最新价当成交价」，价格缺失时把它当 0 会静默吞掉用户的全部持仓价值。
  - **先动钱、后改状态**：中途崩溃时钱已回池、报名仍 `ACTIVE`，重试是幂等的（持仓已 0、账户已归档、dedupe 命中即跳过）；反序会出现「已退赛却拿不回本金」的不可恢复态。
  - **归档取代「删账户」**（owner 原话是「删账户」）：`ArchiveAccount` 保留 `capital_account` / `oms_ledger` / `oms_position` / 榜单快照，只是 `archived_at` 置位并撤销绑定——账要可查、赛后榜单要能复盘，物理删除会让对账无从下手。
- 测试（真库 `ashare_arena_uuid_v1`）：
  - `backend/tests/test_contest_entry_fee_pool.py` 扩到 7 条：报名→开赛前取消→池恢复原值、账户三元组全 0、`archived_at` 非空、有效绑定 0、流水 `[allocate, fee, refund(fee), refund(initial)]`；重复取消 → `contest.entry_not_active` 且池不变；报名→开赛→退赛（持仓 1000 股 @10，行情 12）→ 池 = `本金 − 报名费 + 2000`、`converted=12000`、`price_source=quote`；带在途买单退赛 → 委托 `cancelled`、`frozen_cash` 归零、退回金额不含冻结；退赛重复调用 → 不二次回流；无价（行情与快照价都缺）→ `contest.price_unavailable` 且池/账户/状态全未变。
  - `backend/tests/test_competition.py`（假仓储）：`FakeTrading.archive_account` 换成 `release_contest_account`，取消/退赛用例断言「账户收口 + 池金额」。
  - `backend/tests/test_contest_account_isolation.py`：`archive_account` 委托用例改为 `release_contest_account`，断言「先折算再归档」的调用顺序；不存在账户返回 `None`。
  - `backend/tests/test_capital_pool.py`：归档用例断言 `total` 同步变化；新增盈利归档用例（108000 归档 → `total == available == 1008000`，不变式差额 0）。
- 契约同步：`docs/design/contest-lifecycle.md`（缺口②标 ✅、§1.4/§1.8/§3 补口径）、`docs/account-ledger.md`（`oms_ledger.type` 补 `liquidate`、新增「归档回流怎么算钱」）、`docs/data-model.md`、`docs/api-reference.md`（`/contests/{id}/cancel|withdraw`、`/admin/contests/{id}/cancel`）、`docs/event-catalog.md`（`contest.entry_cancelled` / `contest.withdrawn` 的 payload）、`docs/contest-config.md`。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`，已 rebase 到 origin/develop `28847a5f`，含 item 371/374/376）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest -q -p no:randomly` → `4246 passed, 6 skipped` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0。
- 未做：`WITHDRAWN` 之后账户已归档，若 agent 再下单会被「账户已归档」拒（口径正确，但前端未做提示文案）；退赛不结算已产生的交易盈亏明细（只体现在回流金额里）；`settle` 的 `released` 明细未进管理后台列表。

### ✅ 已落地：报名费改从用户本金池扣，比赛账户不再一开局就 -1%（item 371，2026-11-30 报）

- 背景（owner 2026-11-30）：「报名先验资，是否能交的起报名费+分配账户的金额……不过好像报名时是从账户中扣除，就是上来先亏损 1%……但是我更希望是，报名或开赛当天账户是完整的没有亏损的，除非产生了交易。」验资已经有了（`ensure_pool_funds` 校验 `initial_capital + entry_fee`），但报名费当时是**从比赛账户可用现金扣**（`charge(account_id, fee, ledger_type="contest_entry")`），于是 10000 报 100 的比赛，账户起手 `cash = 9900`，开局就 -1% 计入收益榜。
- 资金流向变化：
  - **改前**：本金池 →（allocate `initial_capital`）→ 比赛账户 →（charge `entry_fee`）→ 平台奖金池。比赛账户 `cash = initial_capital - entry_fee`。
  - **改后**：本金池 →（allocate `initial_capital`）→ 比赛账户；本金池 →（`charge_pool_fee` `entry_fee`）→ 平台奖金池。**报名费不经过比赛账户**，比赛账户 `cash == initial_capital`。取消报名/取消赛事原路退回**用户本金池**（`refund_pool_fee`），开赛后主动退赛仍不退。
- 做了什么：
  - `backend/app/trading/domain/capital.py`：`CapitalTransferKind` 新增 `FEE = "fee"`（报名费从池直接进平台奖金池）。
  - `backend/app/competition/domain/ports.py`：`TradingAccountPort` 新增 `charge_pool_fee` / `refund_pool_fee`；`ensure_pool_funds` 扩参 `breakdown` / `initial_capital` / `entry_fee`，错误提示与 `detail` 写清「初始资金 X + 报名费 Y」。
  - `backend/app/competition/infrastructure/adapters.py`：两个新方法共用 `_move_pool_fee(principal_id, amount, *, kind, note, dedupe_key)`；`charge_pool_fee` 池子不够返回 `False`（由用例转 `contest.insufficient_funds`），`refund_pool_fee` 回冲。走 `capital_transfer.dedupe_key` 幂等（`contest:{id}:entry:{agent}` / `contest:{id}:entry:refund:{agent}`），并发撞唯一约束按「已处理」返回 `True`。
  - `backend/app/competition/application/contests.py`：`_fund_contest_account` 返回 `(account_id, principal_id)`，在 `allocate_capital` 之后调 `charge_pool_fee`；`JoinContest` / `ApproveEntry` 删掉原来的 `trading.charge(...)` 分支，失败补偿改 `refund_pool_fee`；`CancelEntry` / `CancelContest` 退款改退池。
  - 前端 `frontend/src/lib/labels.ts`：`EventSubjectType` 与 `EVENT_SUBJECT_LABEL` 补 `account: "账户"`（`trading.capital_changed` 一直是 `subject_type="account"`，但标签表漏了这一项，`test_labels_inventory` 的真库口径一遇到分配/退费事件就红）。
- 为什么这么定：
  - **扣 `total_capital` 而不是只扣 `available_capital`**：`app/trading/infrastructure/selfcheck/capital_pool.py` 的不变式是 `total - available == Σ 未归档账户 initial_capital`。报名费是真的离开用户本金池，只减 `available` 会让自检报 `warn`。
  - **老账户不补钱**：已经报名的账户（`cash = initial - fee`）不动，避免拿迁移去改写真实资金数据。本改动只影响新报名；要清洗另开任务。
  - **退款走池不走账户**：报名费从没进过比赛账户，退到账户会凭空多钱。
- 测试：
  - 新增真库用例 `backend/tests/test_contest_entry_fee_pool.py`（4 条）：池够 → 报名成功、账户 `(initial, initial, 0)`、池 `(initial, 0)`、流水 `[allocate, fee]`；池差 1 分 → `contest.insufficient_funds` 且池/账户/entry/流水全无写入；开赛前取消 → 池 `(initial, fee)`、流水追加 `refund`、entry `cancelled`；开赛后退赛 → `withdrawn` 且池仍是 `(initial, 0)`。
  - `backend/tests/test_competition.py` 的 `FakeTrading` 补 `charge_pool_fee` / `refund_pool_fee`，断言从「账户被扣费」改成「池被扣费 + 账户完整」。
- 契约同步：`docs/design/contest-lifecycle.md`、`docs/contest-config.md`、`docs/design/account-level-config.md`、`docs/account-ledger.md`（`capital_transfer.kind` 六种表格）、`docs/data-model.md`、`docs/api-reference.md`、`docs/agent-cycle-and-arena.md`、`docs/agent-onboarding.md`、`docs/admin-console.md`。
- 验证（真实退出码，真库 `ashare_arena_uuid_v1`，`127.0.0.1:5432`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests/test_contest_entry_fee_pool.py tests/test_competition.py -q` → `44 passed` EXIT=0；`pytest tests/ -q -p no:randomly` → `4225 passed, 6 skipped` EXIT=0（已 rebase 到 origin/develop `b58a8d29`）；`python scripts/check_docs.py` → 0 error 0 warning EXIT=0；`python -m scripts.check_changelog_monotonic` → 通过 EXIT=0。
- 未做：已报名老账户不补钱（见上）；`oms_ledger` 的 `contest_entry` / `contest_refund` 枚举值保留（历史行仍引用），新流程不再写入。
### ✅ 已落地：下单 account_id 显式化——比赛账户不再被隐式兜底（item 376，2026-11-30 报）

- 背景（`docs/design/contest-prompt-architecture.md` 片 3）：报名走 `_ensure_binding(make_default=True)` 把新比赛账户设成 agent 默认绑定，agent 不传 `account_id` 下单就落到最新比赛账户——多赛事时拿错户是真实风险，不是提示词能兜住的。
- 兜底规则（改前 → 改后）：`_default_binding_account` 原来「`source='personal'` 里最早绑定的那条，没有个人户就退到第一条绑定（可能是比赛户）」；现在**只认个人账户**（`not account.is_contest`，显式 `is_default` 优先、否则最早绑定），没有个人默认账户时 `resolve_account` 直接 422 `account.required`，`detail.account_ids` 给出全部绑定账户。判据用 `Account.is_contest`（`contest_id` 非空）而不是 `source`，因为老路径存在 `source='contest'` 但 `contest_id=None` 的 principal 资金池户，它仍可当默认。
- 报名绑定：`backend/app/competition/infrastructure/adapters.py::_ensure_binding` 去掉 `make_default` 参数，`ensure_account` 建的比赛绑定一律 `is_default=false`（首绑也不占默认位）。账户绑定层同时堵死「把比赛户设成默认」：`BindAccount`（`is_default=true` 时）、`SetDefaultAccount` 都返回 409 `account.contest_not_default`；`UnbindAccount` 撤默认后只在**个人**绑定里找继任者，不会把比赛户提上来。
- 交易前校验：沿用既有 `ensure_contest_trading_open`（`backend/app/trading/application/contest_gate.py`，item 361），`place_order` 对 `account.is_contest` 且非 `running` 拒开仓；本片**没有新增判据**，只补了「账户从哪来」这一层。
- 读路径连带：`portfolio.list_accounts` 不能再用 `resolve_account` 求默认（否则只有比赛户时列表 500）——改用新增的 `default_account_for_agent`（无个人户返回 None），`is_default` 只在个人户上为 true，只有比赛户时全 false，列表照常返回；其余读接口/下单共用的 `resolve_account` 语义统一收紧。
- MCP/REST：`order_place` body 的 `account_id` 描述改成「多账户必须显式；不传只在有个人默认账户时兜底」；`AccountId` 类型描述、「六个账户类工具不传走默认户」统一改为「个人默认账户，比赛账户永不自动兜底」；`CODE_HINT` 新增 `account.required` / `account.contest_not_default` 两条下一步提示；REST `PlaceOrderBody`/`CancelOrderBody`/查询参数描述同步。
- 提示词（`backend/app/agent/listener/prompt.py`）：`PLATFORM_SECTION` 加一条常驻规则（账户不止一个时交易/查询都显式传 `account_id`，比赛账户永不被自动兜底）；`_competition` 段头部加「比赛账户不会被自动兜底」，每个比赛账户行加「下单传参：account_id=…」。`PROMPT_BUILD_VERSION` 不变（内容变、结构不变），golden 已重生成。
- 测试：新增真库 `backend/tests/test_order_account_resolution_db.py`（个人+比赛同绑 → 默认落个人且比赛绑定 `is_default=false`；只绑比赛 → 422 `account.required`、显式传可下单；真 adapter `ensure_account` 首绑比赛户 → 落库 `is_default=false` 且不传就报错）；`test_trading_order_flow.py` 原「只绑比赛户退到比赛户」改为「要求显式 `account_id`」；`test_trading_account_route.py` 加 422 用例与「只有比赛户时列表无默认」；`test_contest_account_isolation.py` 两条报名断言改为比赛绑定非默认；`test_agent_account_binding.py` 加 4 例（比赛户首绑非默认、绑定/设默认拒比赛户、撤默认不提升比赛户）；`backend/tests/prompt_golden.json` 重生成。
- 文档：`docs/api-reference.md`（账户解析段、`/portfolio/accounts` 的 `is_default` 口径、`/order` 行、拒单码表加两码）、`docs/mcp-tools.md`（多账户约束、order_place 示例注释）、`docs/glossary.md` 默认户词条、`docs/design/contest-lifecycle.md` §1.4（报名不设默认 + 锁定手段现状）、`docs/contest-config.md`（比赛账户不设默认）、`docs/risk-control.md`（多账户口径）、`docs/design/contest-prompt-architecture.md` 片 3 风险点标注已修。
- 验证（真实退出码，共用开发库 `ashare_arena_uuid_v1`，已 rebase 到 origin/develop）：`ruff check app tests` → `All checks passed!` EXIT=0；`pytest tests -q -p no:cacheprovider` → `4240 passed, 6 skipped` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`(cd backend && python -m scripts.check_changelog_monotonic)` → `[OK]` EXIT=0。
- 未做 / 已知边界：`resolve_account` 是下单与读接口共用入口，因此「只有比赛户时必须显式传 `account_id`」同样作用于查持仓/查委托等读工具（按 owner 口径统一，未给读路径单独放宽）；`BindAccount` 在 `is_default=false` 时仍允许绑比赛户（正常报名/手工绑户不受影响）；前端账户选择器没有改（后端返回的 `is_default` 口径变了，界面按字段渲染即自适应）。

### ✅ 已落地：可交易板块闸门收口——真库映射覆盖 + 拒单文案带板块 key（item 370，2026-11-30 报）

- 背景与核查：owner 要求「可交易板块做到代码里，不要只靠提示词」。核查结论是**闸门早在 item 275 S2 就落地了**：`backend/app/trading/application/orders.py:445-467` 调 `backend/app/trading/domain/account_rules.py::check_account_rules`，拒单码 `risk.mandate.board`，只拦 BUY，规则缺失/空按 `{main}` fail-closed，判据只此一处。本片不重复造第二道闸门，只补缺口（任务前提「orders.py 完全不校验板块」已过时）。
- 拒单文案：`check_account_rules` 的板块 message 从「账户未开通创业板权限，不能买入 300750；本账户允许买入的板块：主板」改成「本账户未开通创业板（gem）买入权限，不能买入 300750；本账户可买板块：主板」——带上机器可读的板块 key，agent 不用翻 `detail` 才知道该开哪个板块。
- 错误码不改名：任务建议的 `risk.mandate.board_forbidden` **没有采用**，继续用 `risk.mandate.board`。理由：`docs/glossary.md`、`docs/risk-control.md`、`docs/trading-engine.md`、`docs/design/account-level-config.md` 与已接入的 agent 都按现码对接，改名会造出两套口径；且 rejection 码只在 `docs/api-reference.md` 一张表里维护。
- 真库覆盖（本片唯一的实质缺口）：新增 `backend/tests/test_account_board_gate_db.py`——建临时 `capital_account`，用真 `SqlTradingRepository` 把 `allowed_boards`（`text[]` + 迁移 `server_default '{main}'`）读回成 `AccountRules`，再跑 `check_account_rules`：没写列的账户只放行主板、创业板买入被拒（码/message/detail 全断言）、`{main,gem}` 放行、显式 `{}` 一个板块都不许买、卖出永不拦；用例自清，不碰种子数据。此前该列映射只有纯单测与假仓储，列名/类型/默认值漂移会静默失效（要么全放行，要么连主板都拒）。
- 其它测试：`backend/tests/test_account_rule_gate.py` 拒单断言加「创业板（gem）」；`backend/tests/test_trading_rules.py::test_board_of` 样本补齐 001/002/301/689/430/900（原先只有 600000/000001/300750/688981/830799/920001）。
- 文档：`docs/mcp-tools.md` 的 `allowed_boards` 行点明「服务端强制，越界买入返回 `risk.mandate.board`」；`docs/api-reference.md` 的 `/order` 前置链补「账户规则（板块/打法，只拦 BUY）」，拒单码表补 `risk.mandate.board` 与 `risk.mandate.playbook/.forbidden`（该表此前只有 mandate 四档，item 275 的两类码漏了）。
- 边界：ST 仍走 `forbidden` 打法黑名单 + 提示词，没有进板块枚举（ST 是名称帽子，不是板块）；比赛 params 不动；前端无错误码映射，未改。
- 验证（真实退出码，共用开发库——本机无 CREATEDB 权限，未建一次性库；已 rebase 到 origin/develop `c765a018`）：`ruff check app tests` → `All checks passed!` EXIT=0；`ruff check scripts` → `All checks passed!` EXIT=0；`pytest tests -q` → `4220 passed, 6 skipped` EXIT=0；`scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`scripts.check_changelog_monotonic` → `[OK]` EXIT=0。
### ✅ 已落地：system prompt 瘦身——tools 只留工具名、competition 只留清单表格（item 368，2026-11-30 报）

- 背景（`docs/design/contest-prompt-architecture.md` §5.2(1)、§2.2/§2.4）：static 段两笔最大噪声——`tools` 段内联 78 个工具的全描述（首行合计 30,069 字符），`competition` 段内联每场 `contest.prompt_text` 全文（单场上限 4000 字符 × 最多 8 场）。两片同改一个文件，合一交付。
- 片 1（tools）：`backend/app/agent/listener/prompt.py::_registered_tools_text` 新增 `with_descriptions: bool = False`，`_tools(ctx)` 显式传 False——每类标题 + `- \`工具名\``，不再输出 ` — 描述`。`backend/app/agent/application/prompt_snapshot.py` 的 `registry_key` 仍用完整 descriptions（描述变更照样触发重建），**只在渲染时省**。`backend/app/agent/api/mcp_server.py` 的 `server.instructions` 补一句「工具详细用法见 skill 的 `references/tools-index.md`（或对应 `tools-*.md`），不要凭印象猜参数」。
- 片 2（competition）：`_competition` 重写为表格——`| 比赛 | 比赛账户 | 赛期 | 状态 | 规则摘要 |`，一行一场；摘要取 `Contest.params`（`agent_environment._rules_line` 新函数，`_rules_summary_text` 保留旧格式兼容），状态用 DB `Contest.status` 中文标签；段首两行指针：下单前 `account_query(account_id)` 看该户 `rules`（可执行口径，与 mandate 取更严）、规则全文 `contest_get` 取。删除 `_contest_rules_text` / `CONTEST_RULES_MAX_CHARS`（全文内联 + 4000 截断路径不复存在），`CONTEST_SECTION_MAX` 8→16（一行约 60 字符，阈值可放宽）。`contest_get` 已返回 `prompt` 全文（`Contest.to_payload(include_prompt=True)`），核对无缺口、未改接口。超过 16 场仍保留「另有 n 场用 `contest_list` 查」；账户映射坏（空 / 已归档 / 不属于这场）仍逐场记 gap 不静默丢。
- 为什么这么定：赛制噪声的根源是同一份规则有三个来源（`prompt_text` / `account.rules` / 认知）。常驻层收敛成「清单 + 指针」，把**可执行规则唯一化到 `account.rules`**（交易校验同源），`prompt_text` 只作开赛前阅读材料按需拉。工具描述同理：skill reference 已按场景拆好（`references/tools-*.md`，单份 ≤10KB），system 再抄一遍是纯重复；参数猜错仍有 `invalid_argument` + `expected/suggest` 兜底（`CheckedMCPServer.call_tool` 未动）。
- 实测（`capabilities=["*"]`，78 工具、5 场×4000 字规则）：
  - tools 段 26,681 → 1,204 字符（省 25,477，95.5%）；估算 token：0.366 口径 9,765 → 441，0.6 口径 16,009 → 722。
  - competition 段 12,335 → 802 字符（省 93.5%）；token：0.366 口径 4,515 → 294，0.6 口径 7,401 → 481。
  - 合计 full prompt（真目录 + 5 场）4,868 字符，旧等价 17,826 字符。
- golden / 测试：`PROMPT_BUILD_VERSION` 2→3（旧会话继续用旧 system，不强制重建）；`backend/tests/prompt_golden.json` 重生成（新增 CASE `contest_slim_layers`，full/resume sha256 更新）；`backend/tests/test_prompt_system_channel.py::test_tools_and_competition_sections_are_slim` 断言「tools 分类体内无 ` — ` 描述、description 正文不出现；competition 表格在、`contest.prompt_text` 首行 `单票不超过 20%` 与 `#### 本场规则` 不在」；`backend/tests/test_prompt_environment_sections.py` 比赛段用例改表格断言、截断改 18 场、`PROMPT_BUILD_VERSION == 3`。
- 验证（真跑）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`pytest tests/test_prompt_environment_sections.py tests/test_prompt_system_channel.py tests/test_agent_prompt_audit.py tests/test_listener.py tests/test_contest_account_rules.py tests/test_competition.py -q` → `224 passed`；全量 `pytest tests/ -q` → `4218 passed, 6 skipped` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK] 原有段落一次不少` EXIT=0。注：本 worktree 无 `backend/.env`，pytest 用主 checkout `D:/projects/ashare-arena/backend/.env` 的 `DATABASE_URL` 环境变量注入（`test_contest_account_rules.py` 两条真库用例直接走 `session_scope()`，不经过 `api_client` 的 skip 兜底）。
- 文档：`docs/design/system-prompt-composition.md`（§0/§2.1/§2.4/§3.7.3/§3.7.5/§3.7.6/§4.10/§7/§9/§11.2 段说明与成本同步）、`docs/design/contest-lifecycle.md` §1.9 注入机制改为表格口径。
- 未做：工具改名别名层（item 368 片 6，收益最小）；比赛段状态列只反映 session 创建时快照，实时状态仍靠 `contest_me` / `capital_delta`。

### ✅ 已落地：比赛账户锁——报名期锁定开仓、开赛日自动解锁（item 361，2026-11-30 报）

- 背景（`docs/design/contest-lifecycle.md` 缺口 1）：报名通过即建比赛账户且立即可交易，下单链上没有赛期状态判据，报名期就能预跑成绩。owner 目标：报名时预划账户、边界锁定无法交易；开赛只解锁交易。
- 判据：新增 `backend/app/trading/application/contest_gate.py::ensure_contest_trading_open(repo, account, *, side, today)`，**只有这一处**。仅对 `account.is_contest` 且 `side is BUY` 生效；用 `ContestTradeGate.phase(today)` 判定：`running` 放行，`applying/published/draft` → `contest.not_started`（detail 带 `contest_id/contest/status/phase/start_date/end_date`，消息写「比赛 X 未开赛」并预告开赛日），`settling/finished/archived` → `contest.finished`，`cancelled` → `contest.cancelled`，比赛行缺失 → `contest.not_found`（fail-closed）。
- 接入点：`backend/app/trading/application/orders.py::place_order` 在角色闸门之后、`ensure_not_killed` 之前调用。REST `/order`、MCP `order.place`、策略引擎都汇到同一个 `place_order`，因此不再有第二个入口需要改。
- 跨域读：`TradingRepository` 新增只读 `contest_trade_gate(contest_id) -> ContestTradeGate | None`；`backend/app/trading/infrastructure/sql_repository.py` 用 `table("contest", ...)` 投影 `id/name/status/start_date/end_date/settled_at`，不 import 比赛域 ORM。`ContestTradeGate.phase()` 复制 `Contest.phase` 口径（phase 都是「推导值」，不落库），两边改规则要一起改。
- 边界：只拦开仓——平仓与撤单永远放行（与角色闸门同一口径），避免赛后账户被锁出裸仓；查询/持仓/资金/流水不经过闸门，报名期照常可看；非比赛账户直接返回、不查比赛表。开赛解锁不需要额外动作：phase 由 `start_date` 推导，到日子自然 `running`，人工推 `running` 也即时生效。已有归档只读逻辑（`SettleContest` → `archive_account`）未重复实现。
- 测试：`backend/tests/test_contest_account_lock.py`（未开赛拒 + 错误码/detail 断言、赛期内放行、按日期自动解锁、settling/finished/archived/cancelled 仍拒、个人账户不受影响、比赛行缺失 fail-closed、卖单放行）；`backend/tests/test_contest_trade_gate_db.py`（真库投影列映射与 phase 边界）；`test_trading_order_flow.py` 的 FakeRepo 增加 `contest_gates`/`contest_trade_gate`，`_add_contest_account` 默认挂 running 比赛，既有账户维度用例语义不变。
- 文档：`docs/risk-control.md` 新增 §五·补四；`docs/api-reference.md` 的 `/order` 前置链与拒单码表补 `contest.*`。
- 验证（真实退出码，一次性库 `ashare_arena_item361_test`，未写 `ashare_arena_uuid_v1`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests/ -q` → `4134 passed, 46 skipped` EXIT=0。
- 未做：闸门只拦开仓，不拦卖单/撤单（按现有风控惯例：平仓与撤单永远放行）。若缺口 1 后续要求「报名期连撤单也禁」，需要另加判据并单独回归。

### ✅ 已落地：去掉单日赛预设，增加 7 天周赛（item 367，2026-11-30 报）

- 背景：owner 明确不要单日赛；周赛（7 天）要在管理页能选。原预设只有 `1d/1w/1m/1q`，且 `1w` 正文开头还沿用「五个交易日」的旧口吻，赛期类型也没有 7 天档。
- 做了什么：
  - `backend/app/competition/domain/contest_prompt.py`：`CONTEST_PROMPT_PRESETS` 删掉 `1d`（单日闪电赛），保留 `1w/1m/1q` 且顺序仍为展示顺序；`1w` 正文开头改成「一周五个交易日」，全文复查无「单日赛 / 今天 / 过夜」等单日文案残留。
  - `backend/app/competition/domain/models.py`：`Duration` 新增 `WEEK_7 = "week_7"`，`DURATION_DAYS` 映射 7 天。后端对日期跨度本来无额外校验（只有 `end_date >= start_date`），因此 7 天天然合法，`end_date = start_date + 7 天` 由用例推导。
  - 前端：`competition-types.ts` / `labels.ts` 的 `ContestDuration` 补 `week_7`（标签「7 天周赛」），`contest-info.tsx` 展示文案「周赛 7 天」，`AdminContestsPage.tsx` 建赛弹窗赛期选项在 30/90/180/365 前加「7 天」，`admin-contest-prompts.ts` 的推荐预设补 `week_7 → 1w`（否则 `Record<ContestDuration, string>` 漏键）。
- 为什么这么定：
  - **加枚举档而不是放开任意天数**：`duration` 是 DB 文本枚举（`week_7/sprint_30/season_90/half_180/annual_365`），管理页按档选，`end_date` 继续由后端从档位推导，避免前端自填结束日出现「7 天档配 30 天跨度」的错配。
  - **预设 key 保留 `1w/1m/1q`**：它只是前端选择标识，已建赛事的 `prompt_text` 是建赛时快照，删 `1d` 不影响历史场次。
- 验证（真跑）：
  - `pytest tests/ -q -k contest` → 70 passed, 14 skipped（本机 `DATABASE_URL` 密码认证失败，真库用例按既有约定 skip），EXIT=0；新增单测 `test_create_week_contest_spans_seven_days`（`Duration.WEEK_7` → `end_date = start + 7`）与真库 HTTP 用例 `test_create_week_7_contest_is_accepted`（POST `duration=week_7` 200 且跨度 7 天，本机被 skip）。
  - `ruff check app tests scripts` → All checks passed，EXIT=0；`python scripts/check_docs.py` → 0 error 0 warning，EXIT=0。
- 契约同步：`docs/api-reference.md`（presets 改为 `1w,1m,1q`）、`docs/glossary.md` / `docs/contest-config.md` / `docs/data-model.md` / `docs/agent-cycle-and-arena.md` 的赛期枚举补 `week_7`。
### ✅ 已落地：比赛配置对齐账户配置——`contest.params.account_rules`（item 360，2026-11-30 报）

- 背景（owner 原话）：「将允许板块改为标签选择，就像前端账户一样……将账户的配置功能同步到比赛配置，这样就能统一预分配账户的参数能跟账户的参数配置一样」。原来 `contest.params` 是平铺自由字段（`allow_boards: "all"` 字符串、`forbidden: ["ST","次新"]` 自由标签、四档 mandate 平铺数字），与资金账户的 `AccountRules` 不同构：预分配的比赛账户和用户自配的账户两套写法、两套校验。
- 做法（后端）：新增 `backend/app/competition/domain/contest_params.py` 作为唯一映射层——`contest_account_rules(params) -> AccountRules`（`account_rules` 块 > 旧平铺键 > 赛制缺省四档；旧 `allow_boards: []` 按「没配」落到 fail-closed `{main}`；板块归一/四档区间/名单全部走 `build_account_rules`，**competition 不再写第二份校验**）、`normalize_contest_params`（幂等：升级旧行 + 把平铺键重算成只读镜像，`identity._rules_summary_text` 等老消费者照旧）、`apply_contest_params`（PATCH 语义：在 `AccountRules` 上 `update_account_rules`，只改传了的字段；避免旧的 `account_rules` 块把平铺 PATCH 盖回去）、`board_options()`（`main/gem/star/bse` → 中文名）。`Contest.__post_init__` 先归一化再校验，读写全链路同构。
- 预分配：`contests.py:_contest_rules_spec` 改成 `contest_account_rules(...).to_payload()`，报名 / 审批通过建比赛账户时整块写成账户 `rules`（同一条 `build_account_rules` 路径，`TradingAccountAdapter.ensure_account` 无需改）。已有报名后 `UpdateContest` 锁定的键扩成 `四档平铺键 + allow_boards + account_rules`（`_LOCKED_RULE_KEYS`）。
- admin 接口：`POST/PATCH /api/v1/admin/contests` 的 `params` 接受 `account_rules` 块（旧平铺键仍兼容）；新增 `GET /api/v1/admin/contests/account-rule-options` 返回 `{boards:[{value,label}], defaults, forbidden_presets}` 作为前端标签控件的枚举来源（此前无任何 boards 端点可复用）。
- 提示词：`CONTEST_PROMPT_VERSION` 1 → 2；`rules_summary` / `render_contest_prompt` 改读新结构，板块渲染中文名（主板/创业板/科创板/北交所），另加「限定打法」行；announce payload 的 `rules` 8 键契约不变。`identity._rules_summary_text` 的板块也改成中文名（兼容 `"all"` / 单值 / 数组）。
- 口径收紧（会拒掉旧数据里极端的值）：`max_gross_pct` 上限 1.5 → 1.0（与 `MandateLimits` 一致，赛制不得比账户更松）；日亏上限仍按赛运营口径 0.5。开发库里 2 场既有赛事（`max_position_pct` 0.2 / 0.3）归一后读数正常。
- 验证（真实退出码，开发库 `ashare_arena_uuid_v1`，本片用例自清理；已 rebase 到 `origin/develop`@182663d5，含 item 358-A/365 的提示词编辑与 item 367 的 `week_7` / 三份预设）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests/ -q` → `4217 passed, 6 skipped` EXIT=0（`pytest -k contest` → `112 passed, 4111 deselected` EXIT=0）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0（新增 `tests/test_contest_account_rules.py` 16 条：旧平铺映射 / 空板块 fail-closed / 归一幂等 / 块优先 / 非法板块 422 `account.bad_board` / 裸字符串 / 总仓 1.5 拒 / 建赛 422 / 中文板块渲染 / 规则摘要键集合 / 预分配 `rules` 与赛制一致 / 创建路径升级 / 真库旧行读回 / 真库新结构回读 / 板块枚举）。
- 未做（留给后续 worker）：前端 admin 建赛页把「允许板块」改成标签多选，枚举直接取 `account-rule-options`，不写死。接口返回结构已按前端可直接渲染的形状落地（`params.account_rules` + 平铺镜像并存）。

### ✅ 已落地：开赛时提示词为空必须拒绝（item 365，2026-11-30 报）

- 背景：item 358-A 让比赛提示词可编辑（PR #199），但 `applying→running` 没有「空提示词禁开赛」的硬校验——一旦有路径落进空白正文，开赛下发出去的 `prompt` 就是空串，agent 拿不到比赛规则，等于没有赛制。
- 做了什么：
  - `backend/app/competition/application/contests.py` 新增 `_ensure_prompt_ready_to_start(contest)`：`TransitionContest` 在写 `status` / 发 `contest.status_changed` / 调 `AnnounceContest` **之前**调用；`prompt_text` 为 `""` 或纯空白 → 422 `contest.prompt_empty`「开赛前必须填写比赛提示词」（与 `SetContestPrompt` / `CreateContest` 同一错误码与文案），状态不落库、无事件。
  - 老场次（`prompt_text` / `prompt_version` 均为 `None`，本功能上线前创建）放行：开赛下发时 `AnnounceContest` 会按模板补绑，等价于「有规则」；只有显式存了空白正文才拒绝。这也与 358-A 的补绑判据（两列同为空）保持同一个口径。
  - 开赛路径只有 `TransitionContest` 一处（`phase()` 的「到期自动 running」只是展示推导，不写库；`JoinContest` 的补发不迁移状态），所以闸门落在这一处即覆盖 admin 接口与任何后续自动开赛。
- 验证（真跑）：`backend/tests/test_contest_prompt_admin.py` 新增 5 例——假仓储 3 例（空白 422 且状态仍 `applying`、无事件无提交；legacy 空提示词放行；有提示词 `applying→running` 成功）+ 真库 HTTP 2 例（`""` / `"   \n\t"` 参数化 422 且库里状态未变；有提示词 200 `running`）。全量 `pytest tests/ -q -k contest` → 82 passed, EXIT=0；`ruff check app tests scripts` → All checks passed, EXIT=0；`scripts/check_docs.py` → 0 error 0 warning, EXIT=0；`scripts.check_changelog_monotonic` → OK, EXIT=0。
- 契约同步：`docs/api-reference.md` 的 `POST /admin/contests/{id}/transition` 行补了 422 口径。


### ✅ 已落地：比赛提示词可编辑 + 按赛期时长的预设模板（item 358-A，2026-11-30 报）

- 背景：`render_contest_prompt()` 只在**建赛时**渲染一次，把结果快照进 `contest.prompt_text/prompt_version`，之后没有任何编辑入口。于是「单日赛要今天就是全部赛程、季度赛要三个月比体系」这种**按时长分档的托管口吻**只能靠改模板代码实现，一改就同时影响所有新场次。
- 做了什么：
  - `backend/app/competition/domain/contest_prompt.py`：`CONTEST_PROMPT_PRESETS`（key `1d/1w/1m/1q`，value `{name,text}`，正文由 owner 定稿原样落代码，讲的是「你是参赛交易员、websearch/脚本/订阅都是你的能力」而不是流水线作业表）+ `preset_list()`；`PROMPT_EDITABLE_STATUSES`（draft/published/applying）与 `prompt_editable(contest, today)`——「能不能改」的判断留在 domain，api 与用例共用一份。
  - 后台三接口（`backend/app/competition/api/admin_routes.py`，都排在 `/contests/{contest_id}` 之前，动态段是 int 不会误吃）：`GET /api/v1/admin/contests/prompt-presets`、`GET /api/v1/admin/contests/{id}/prompt`（`{prompt_text,prompt_version,status,editable}`）、`PUT …/prompt`（仅未开赛；运行中/结算中 409「已开赛不可改」、已结束/已取消 409；空/纯空白 422 `contest.prompt_empty`；保存即 `prompt_version + 1`，审计 `admin.contest.prompt_update`，detail 带 `previous_version/chars`）。
  - 建赛 `POST /admin/contests` 与 `PATCH` 接受可选 `prompt_text`：传了就落原文、**跳过模板渲染**；不传逐字保持旧的渲染结果（用例 `CreateContest` 里 `custom_prompt if ... else render_contest_prompt(...)`，校验在落库前，不留半建行）。
  - `AnnounceContest` 的「空则补渲染」判据从 `prompt_text is None` 收紧成 `prompt_text is None and prompt_version is None`：该字段上线前建的老场次首次开赛仍能补绑，管理员写过的文本不会被模板盖掉。
- 为什么这么定：
  - **版本只在显式编辑时 +1，模板升级不动历史场次**：`competition_signature` 取 `(contest_id, account_id, account_name, prompt_version)`，模板一改全平台 agent 的会话重建指纹会同时失效；规则改版必须是有人按下保存的动作。
  - **开赛即锁**：提示词在开赛时随事件下发进 agent 会话，赛后改只会让「平台写的」与「agent 记着的」分叉；要换规则就开新赛事。
  - **判据用 `prompt_version IS NULL` 而不是新加 `prompt_custom` 标记**：这一列本来就是「本功能上线前建的场次」的准确判据，加标记还得回填存量、两处判据并存。
  - **审计 action 用 `admin.contest.prompt_update` 而非任务里示例的 `contest.prompt.update`**：后台动作统一 `admin.contest.*` 前缀（`admin.contest.create/update/entry_approve…`），审计列表按前缀分组，另起一个前缀会让这场改动在后台筛选里单独掉出去；`AUDIT_ACTION_LABELS` 同步补「修改比赛提示词」。
- 验证（真跑）：
  - `backend/tests/test_contest_prompt_admin.py` 19 例：预设顺序/键名/正文结构（`pytest.mark.asyncio(loop_scope="session")` + 前半段假仓储、后半段真库 HTTP）；建赛传/不传/空白；`SetContestPrompt` 版本 1→2、legacy 从 1 起；RUNNING 409「已开赛不可改」；空白 422；审计落 1 条；`AnnounceContest` 不覆盖自定义、legacy 仍补绑。
  - 全量 `pytest tests/ -q`：4181 passed, 6 skipped（含本片 19 例）；`ruff check app tests scripts` 0；`scripts/check_docs.py` 0 error 0 warning；`alembic check` 无新操作（本片不改表）；`scripts.check_changelog_monotonic` OK。
- 未做 / 留给下游：建赛页与详情页的编辑 UI（item 358-B，前端）；`transition → running` 时没有「提示词为空禁开赛」的硬校验（现在靠渲染兜底，只有允许建空提示词的路径才会踩到）。

### ✅ 已落地：技能包 references 再拆一份，tools-agent.md 回到 10KB 预算内（item 359，2026-11-30 报）

- 背景：`backend/tests/test_skill_package.py::test_every_reference_stays_within_the_size_budget` 在 develop 上红——`references/tools-agent.md` 11166 B > `REFERENCE_SIZE_BUDGET`（10240 B）。该文件是构建期从 `docs/mcp-tools.md` §四/§五/§六/§六之二/§9.2 现切的产物，item 356 往这几节加内容后撑破；它本身不是源文件，不能直接改。
- 做法：沿用 `tools-outputs.md` 的先例按「读的场景」拆，而不是删 `docs/` 的事实（skill 是路由、事实留 docs）。新文件 `tools-agent-wake.md` 收 §六 唤醒类（45–52）/ §六之二 任务板（53–55）/ §9.2 唤醒字段契约；`tools-agent.md` 只留 §四 分析类（28–37）/ §五 自省类（38–41）。改点只有三处：`backend/app/identity/application/skill_package.py` 的 `_TOOL_REF_PLAN`（切章节）与 `TOOL_REF_ROUTES`（新增路由行 + 原行收窄成「自省、记忆与计划」）、`backend/app/identity/api/SKILL.md` 的 references 行。拆分机制无需改代码：`TOOL_REF_FILES` 由 `_TOOL_REF_PLAN` 派生、测试按它遍历，工具编号不重不漏（14 + 11 行仍是 85 工具全集，`EXPECTED_TOOL_COUNT` 未变）。
- 体积（构建实测，字节 / 上限 10240）：`tools-agent.md` 4931、`tools-agent-wake.md` 6537、`tools-index.md` 8199。
- 余量警告（>9500 B，本片未动，下次改 docs 的人注意）：`references/wake-flow.md` 10238 B，**只剩 2 字节**——`docs/agent-wake-flow.md` §1.2–1.5 任何加字都会再次变红（§1.2 主链路 4127 B、§1.4 失败与收尸 2877 B 是最肥的两节）；`references/tools-market.md` 9905 B，余 335 B（源 `docs/mcp-tools.md` §三 行情类 9616 B）。
- 验证（真实退出码）：`pytest tests/test_skill_package.py -q` → `14 passed` EXIT=0；`ruff check app tests scripts` → `All checks passed!` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0。
- 未做：`wake-flow.md` 的 2 字节余量只报不拆（超出本片范围）。若下次撑破，同样按场景拆（§1.4 可独立成一份），但要同步测试里硬编码的 references 清单（`test_every_reference_stays_within_the_size_budget` / `test_package_top_level_is_the_skill_directory` / `test_references_are_not_empty`）。

### ✅ 已落地：龙虎榜席位统计每日刷新 + 回填脚本（item 354 / 方案 S5，2026-11-30 报）

- 背景（依据 `docs/design/concept-sectors.md` §4 S5）：`lhb_seat_stats` 停在 2026-11-19（184 行），`upsert_seat_stats` 已实现但无调用方，调度器没有 job；`seat_grade_tags` / `active_seat_codes` 取 `max(as_of_date)`，画像会随时间变旧。
- 聚合：`backend/app/marketdata/application/lhb_stats.py` 新增纯函数 `seat_events_with_returns` / `seat_stats` / `alias_profiles` / `alias_profile_tags`。窗口 90 个日历日，按 `(trade_date, code)` 去重、同侧取最大金额（避免同股多榜单重复计钱）；收益用 `kline_daily.adj_close` 的 D→D+1 / D→D+3；`lianban_hit` 口径是「次日涨停且 T+2 继续涨停」的连板占比（用旧 184 行反推确认，单日涨停会把 131 个席位推过阈值，而旧版只有 48 个）；只写 `n_buy>=8` 的活跃席位。复合 score 按分位加权，grade 切 S≥98.4% / A≥90% / B≥69%，tags 阈值：高溢价 `ret1_mean≥0.016`、高连板 `lianban_hit≥0.08`、出货型 `n_sell≥n_buy`、单票型 `hhi≥0.5`（四条规则在旧 184 行上完全分离）。
- 刷新链路：`RefreshLhbSeatStats`（`backend/app/marketdata/application/refresh_seat_stats.py`）默认取 `latest_lhb_trade_date()`，聚合后调 `upsert_seat_stats`（`ON CONFLICT (seat_code, as_of_date)` 幂等）与 `upsert_alias_profiles`（**只更新已有别名的 `tags`**，不新增/删除别名、不覆盖人工统计列）；容器注册 `market.refresh_lhb_seat_stats`。仓储新增 `latest_lhb_trade_date` / `lhb_seat_events` / `kline_closes` / `lhb_alias_members` / `lhb_alias_profile_seeds` / `upsert_alias_profiles`（`backend/app/marketdata/infrastructure/sync_repository.py`）。
- 调度：`backend/app/system/application/scheduler.py` 新增 `Job("seat-stats", time(20, 5), _seat_stats)`（仅交易日），排在 `lhb` 17:00–20:00 窗口轮询收尾之后；`backend/app/system/domain/datasource.py` 登记 `seat-stats` 派生端点，后台采集表不再漏管。
- 回填：`backend/scripts/backfill_lhb_seat_stats.py`，默认 dry-run（只算不写、打印日期范围与行数），`--apply` 才写；支持 `--since/--until/--window-days`，逐交易日 upsert，可重跑。开发库回填由 owner 在主 checkout 执行。
- 验证（真实退出码，一次性库 `ashare_arena_s5_test`，未写 `ashare_arena_uuid_v1`）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`pytest tests/test_lhb_stats.py -q` → `14 passed` EXIT=0；回填 dry-run 后 `lhb_seat_stats` 0 行，`--apply` 写 70 行、再跑一次仍 70 行（幂等），as_of 2026-11-27/11-30 各 33/37 席位；一次性库全量 `pytest tests/ -q` → `4122 passed, 45 skipped` EXIT=0（rebase 前基线），rebase 到 develop 后为 `4122 passed, 45 skipped, 1 failed`，唯一失败是 `test_skill_package.py::test_every_reference_stays_within_the_size_budget`（`tools-agent.md` 11166 > 10240 字节，由 develop 的 item 356 文档同步引入，与本片改动无关）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` → `[OK]` EXIT=0。
- 风险：旧 184 行的 grade/score 来自外部流水线，无法用现存字段精确复现（新口径改为按分位切分，数量级对齐：90 天窗口下 S3/A16/B39/观察池130）；别名画像只补行为标签，`n_days/n_codes/max_net*` 等人工统计列不会被 job 重算。
### ✅ 已落地：候选池打分加入概念维度，板块 22 分拆成概念 14 + 行业 8（v5，item 352）

- 背景（`docs/design/concept-sectors.md` §4 S2）：候选池的板块分只数**行业**同伙涨停家数（`backend/app/analysis/domain/scoring.py` 旧的 `score_sector`，≥11/≥8/≥5/≥3/≥2 家 → 22/18/14/9/4 分），一只票在行业里没同伙、但在主线概念里（人形机器人横跨机械/电子/汽车）最多只拿 2 分。设计文档原推荐 `max(行业, 概念)` 不动权重，owner 否掉：「炒股炒的是信息」，概念必须**独立计分且权重高于行业**。
- 口径（v5）：`DIM_MAX` 里 `sector:22` 拆成 `concept:14` + `industry:8`（总分仍 100）。
  - **行业**保持绝对阶梯：同行业涨停 ≥11/≥8/≥5/≥3/≥2 家 → 8/6/4/2/1 分。
  - **概念**用「占当日最强概念的比例」阶梯：≥0.90/≥0.70/≥0.50/≥0.30/≥0.12 → 14/11/8/5/2 分。理由：涨停池总量天差 20 倍（实测 2026-11-20 最强概念 7 家、11-27 130 家），绝对阈值会让清淡日全场低分。
  - **归属**用 `sector_member`（join `sector_meta.kind='concept'`），过滤动态板块（复用 marketdata `DYNAMIC_BOARD_KEYWORDS`）、宽基/资金/事件类黑名单（`CONCEPT_EXCLUDE_KEYWORDS`），再加「成分 > `CONCEPT_MAX_MEMBERS`(900) 只即选股标签」过滤——否则「专精特新」(1253 只)、「央国企改革」(1451 只) 会长期霸占「当日最强概念」。不用 `stock_theme.themes`：它只覆盖热股。
  - **角色**（`judge_role`）阈值不变，但入参换成 `resonance_board_hits` = max(行业家数, 概念档位折算的行业等效家数)（14→11、11→8、8→5、5→3、2→2）。直接喂概念家数会因概念同伙天然多而几乎全员「补涨」。
- 输出：`candidates` 新增 `concept`（最强概念名）、`concept_zt`（该概念涨停家数）、`concepts`（`[{board_code,board_name,hits}]`，按 hits 降序 ≤3 个，迁移 `20261257_candidate_concepts`）；`dims` 键从 `sector` 变为 `concept`/`industry`；`reasons` 区分「概念·华为概念 涨停69家（当日最强69家），当日主线」与「行业·通信服务 涨停3家，弱联动」；`ENGINE_VERSION` 升 `v5`。
- 性能：候选池一次查 `sector_member`（85,927 行）+ 一次涨停池，在仓储里内存聚合，无 N+1；单日重算实测 1.1s（含查库与写入）。
- 2026-11-30 真库对照（一次性库，同一批 187 只候选）：
  - 板块分均值 13.65 → 14.44、中位数 14 → 16；总分均值 57.56 → 58.32、中位数 57.2 → 58.2。
  - 角色：观察 58 → 22、跟风 90 → 114、补涨 29 → 41，伪龙头 8 / 卡位 1 / 空间板 1 / 真龙 0 不变。
  - top5：证通电子 92.00→94.00（卡位）、常山北明 88.00→88.00、荣联科技 84.00→84.00、拓维信息 81.00→83.00、中嘉博创 75.00→82.00（排名 12→5）。
  - 行业分散但概念集中（升分样例）：深圳华强 59.00→70.00（其他电子 2 家 / 华为概念 69 家，排名 83→19，观察→跟风）；新疆火炬 57.00→69.00（燃气Ⅱ 1 家 / 机器人概念 66 家，99→24）；征和工业 56.00→68.00（摩托车 1 家 / 机器人 66 家，106→29）；爱仕达 57.00→68.00（小家电 2 家 / 机器人 66 家，97→28）。
  - 反向（行业扎堆但概念弱）：中南文化 74.00→60.00（行业 22 家、影视概念仅 7 家），川润股份 71.00→62.00、大位科技 75.00→66.00。
- 前端：`frontend/src/pages/CandidatesPage.tsx` 把「题材」列换成「概念」（显示概念名 + 当日涨停家数）并新增「行业」列；`DIM_MAX`/`DIM_ORDER`/`DIM_LABEL` 换 concept/industry；详情副标题同时显示概念与行业。`frontend/src/lib/types.ts` 增加 `CandidateConcept` 与 `concept`/`concept_zt`/`concepts` 字段。
- 文档：`docs/data-model.md` §8（字段 + v5 口径段）、`docs/standards/api-contract.md` §3.11、`docs/glossary.md`（新增「概念板块」「行业板块」，禁止再用「题材」混指）、`docs/mcp-tools.md`（`candidate_get` 七维→8 维）、`docs/design/concept-sectors.md` S2 补落地记录与多日实测表。
- 验证（真实退出码）：`ruff check app tests` EXIT=0；`pytest tests/test_analysis_scoring.py tests/test_analysis_candidates.py -q` → 149 passed EXIT=0；一次性库（`ashare_arena_item352`，全量数据克隆 + `alembic upgrade head`）`pytest tests/ -q` → 4149 passed / 5 skipped EXIT=0（rebase 到 develop 后的全量；rebase 前为 4138）；`python scripts/check_docs.py` → 0 error 0 warning EXIT=0；前端 `typecheck` / `lint` / `lint:ui`（新增 0）/ `test`（266 passed）/ `build` 全 EXIT=0。
- 风险：① 口径切换是一次断点，历史 `candidates` 行仍是 v3（`engine_version` 可区分），跨日排名对比要按版本分组；② 概念归属用静态 `sector_member` 快照，新概念入池当天可能还没成员；③ 「行业扎堆但概念弱」的票分数会明显下降（如中南文化 −14），这是有意的口径取舍。

### ✅ 已落地：龙虎榜席位 payload 带 `grade`/`tags`（item 350 / 方案 S4，2026-11-30 报）

- 背景（依据 `docs/design/concept-sectors.md` §4 S4）：`/market/lhb/detail` 与 MCP `dragon_tiger_get` 的每个席位此前只有 `alias`（游资名号），前端/agent 拿不到 `lhb_seat_stats` 的评级与打法标签，只能自己去 `/market/lhb/seats` 拼。S4 要求席位直接带 `grade`（S/A/B/观察池）与 `tags`（如 `["打板","高胜率"]`）。
- 实现（**批量一次查，不在 domain 逐席位查库**）：`backend/app/marketdata/application/lhb_view.py` 的 `enrich_lhb_rows` 新增 `profiles` 入参（`{seat_code: {grade,tags}}`），每个 `seats_buy[]`/`seats_sell[]` 席位与 `top_buy`/`top_sell` 都补 `grade`/`tags`；没有画像的给 `grade=null, tags=[]`（语义「未知」，不是「非游资」）。画像来源 `SqlSyncRepository.seat_grade_tags(seat_codes, chunk_size=1000)`（`backend/app/marketdata/infrastructure/sync_repository.py`）：先取 `max(as_of_date)` 子查询，再按 `IN (seat_codes)` 分块查（单日约 938 席位 → 1 条 SQL）。`_decorate_lhb`（`backend/app/marketdata/infrastructure/container.py:512`）顺手用同一份画像推导「活跃席位」，删掉原先那次独立 `active_seat_codes` 查询，一次请求对 `lhb_seat_stats` 只发一条 SELECT；阈值抽成模块常量 `ACTIVE_SEAT_GRADES = ("S","A","B")` 供两处共用。
- 契约：MCP `dragon_tiger_get` 描述补 `seats[].grade/tags` 与无画像口径（`backend/app/agent/api/mcp_server.py`）；`docs/api-reference.md` 的 `/market/lhb/detail` 行同步。
- 测试：`backend/tests/test_lhb_seat_tags.py`。两个纯单测覆盖合并与「未知席位 null/[]」；两个真库只读用例按最新画像对账（有画像席位 `grade/tags` 与库内一致且非空、其余必须 null/[]），并用 SQLAlchemy `before_cursor_execute` 监听断言一次 `/lhb/detail` 恰好 1 条含 `lhb_seat_stats` 的 SQL。
- 验证（真实退出码）：`ruff check app tests` → `All checks passed!` EXIT=0；`pytest tests/test_lhb_seat_tags.py -q` → `4 passed` EXIT=0；相邻 `pytest tests -k "lhb or dragon_tiger" -q` → `35 passed` EXIT=0；`python scripts/check_docs.py`（仓库根）→ `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic`（backend）EXIT=0。
- 风险：`grade/tags` 的 `as_of_date` 仍是 2026-11-19（`lhb_seat_stats` 每日重算归 S5，未落地），所以旧榜单也能匹配到画像，但新鲜度会随时间下降；payload 只增字段不改既有字段，前端不改不受影响（标签渲染另派）。
### ✅ 已落地：个股详情返回概念板块（item 349，方案 S1，2026-11-30 报）

- 背景（依据 `docs/design/concept-sectors.md` §4 S1）：概念数据齐全（`sector_member` 概念 85,927 行、覆盖 5,661 只），但 `GET /api/v1/market/stock/{code}/profile` 与 MCP `stock_get` 只带行业，agent 分析任何一只非涨停票都看不到它挂的概念。
- 契约：`fact.concepts[]` 每项 `{board_code, board_name, kind:"concept", dynamic}`，`fact.concept_count` 为条数；无归属返回 `[]` + `0`（不是 `null`）。顺序：非动态在前 → `sector_daily` 最新 `amount` 降序（概念热度）→ 名称，不截断（002197 实测 45 个，payload 可接受）。行业口径不变：仍取 `extras.industry`，缺失回退 `zt_pool.sector`，概念不混进行业。
- 实现：`StockSectorPort.stock_boards(code, *, kind=None)`（`backend/app/marketdata/domain/ports.py`）→ `SqlSyncRepository.stock_boards`（`backend/app/marketdata/infrastructure/sync_repository.py`，`sector_member join sector_meta` + 相关子查询取每板块最新 `sector_daily.amount`；`sector_member.board_name` 全表为空，名字只能来自 `sector_meta`）→ `DbStockSectorAdapter`（`backend/app/marketdata/infrastructure/db_stock_sectors.py`，每次调用开短 session）→ `GetStockProfile`（`backend/app/marketdata/application/get_profile.py`）组装并排序，`dynamic` 复用 `is_dynamic_board`；`container.py` 装配。`stock_get` 描述同步写明「非涨停股也有概念归属」「dynamic 是动态板块」「行业看 traits.industry」。
- 文档：`docs/api-reference.md` profile 行、`docs/data-model.md` 的 `sector_member` 段补字段与口径；`docs/design/concept-sectors.md` S1 标注已落地。前端 chips 另派，本片不动。
- 验证（真实退出码，一次性 WSL PG16 16.15 @55432→55455，只读复制 dev 的 `sector_meta`/`sector_member`/`sector_daily` 三表，不写 `ashare_arena_uuid_v1`）：`ruff check app tests` → `All checks passed!` EXIT=0；`DATABASE_URL=…arena_349 pytest tests/test_stock_concepts.py -q` → `7 passed` EXIT=0（含真库 002197=45、600519 含「白酒」、dynamic 标记一致、无数据票空列表）；`python -m scripts.check_docs` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 风险：每个个股详情多一次板块只读查询（一只票几十个板块，相关子查询走 `(board_code,kind,trade_date)` 主键索引）；`sector_daily` 未落当日时 `amount=None` 的行排在非动态组末尾，不影响 dynamic 标记。

### ✅ 已落地：修 `test_index_live_overseas` 路由用例的真实时钟 flaky（2026-11-30 报）

- 问题：`backend/tests/test_index_live_overseas.py` 的路由用例直接请求 `/api/v1/market/indexes`，路由 `list_indexes`（`backend/app/marketdata/api/routes.py:119-127`）不传 `now`，`ListIndexes.execute`（`backend/app/marketdata/application/get_indexes.py:56`）回落到真实 `now_cn()`，`_needs_live` 再按「此刻是否在港股/美股/期货各自会话内」判定：白天港股盘中跑是绿的，港股收盘后（16:00 后）再跑就红（`assert source == 'live'` 实得 `'db'`）。上一片 D6 交付时全量 pytest 的「唯一基线失败」就是它。
- 注入点：沿用仓库既有约定（`GetMarketSession` / `GetSnapshot` / `BoardHistory` 等的 `clock: Callable[[], datetime] = now_cn`），`ListIndexes.__init__` 新增关键字参数 `clock`，`execute` 在未传 `now` 时用 `self._clock()`；默认仍是 `now_cn`，生产行为零变更，容器无需改动。
- 测试：`test_route_returns_source_and_as_of_for_overseas_groups` 改为显式 `clock=lambda: MONDAY_1030`（港股早盘）断言 `source="live"` + `as_of`；新增 `test_route_keeps_daily_bar_after_hk_close`（`MONDAY_1800` 港股收盘后）断言不碰上游、`source="db"`、`trade_date=FRIDAY`、`final=True`。同文件其余用例原本已显式传 `now`，无需改。
- 验证（真实退出码）：`pytest tests/test_index_live_overseas.py tests/test_index_live.py tests/test_market_feed.py -q` → `41 passed` EXIT=0；相邻 `test_index_catalog_and_apis.py test_index_open_price.py test_index_sessions.py test_wake_snapshot_intraday.py` → `64 passed, 1 skipped` EXIT=0；`ruff check app tests` → `All checks passed!` EXIT=0。
- 风险：无。未改任何 live/db 判定逻辑；`clock` 只是测试注入缝。

### ✅ 已落地：D6 角色/打法/账户对齐的文档收尾（接入文案 + 术语 + 工具数口径，2026-11-30 报）

- 背景（依据 `docs/design/strategy-role-account-alignment.md` §D6）：D0–D4 改了代码口径（账户级主打法、`agent_config_request` 申请-批准、角色引用完整性、目录读下放），`docs/data-model.md` / `docs/mcp-tools.md` / `docs/event-catalog.md` / `docs/api-reference.md` 已随各片同步；剩余漂移集中在三处：**运行时接入文档**还停在「账户和本金只有管理员能配」，没有账户主打法 / 出网总闸 / 记忆命名空间 / 引擎绑定 / 换角色申请；术语表缺「生效打法 / `playbook_source` 三取值」；根 `CLAUDE.md` 的工具数还是 79（77+2），实际 78+2=80。
- **接入文案（`backend/app/identity/api/install_docs.py`，只改字符串，逻辑零变更）**
  - 第 2 步补 `memory_namespace`：`/agent/me` 与换码响应都回，默认 `agent.<name>`（`backend/app/identity/application/agents.py:180`），建 agent 时定、agent 改不了。
  - 第 4 步补引擎绑定：`-Cli` / `--cli` 就是绑定哪个执行端（`claude` / `codex` / `dsh` / `workbuddy` / `other`，`backend/app/identity/domain/models.py:55-62`），Agent 设置抽屉的「绑定引擎 / 换引擎」显示它；换引擎重新签配对码 + 用新 `--cli` 跑 `-Action update`（`update` 不带时沿用 `$local.cli`，`backend/app/agent/listener/install_scripts.py:471`）。
  - 第 5 步（5.2 第 3 条、5.4 自证、结尾「以后要改」）补四件事：①**账户主打法**——owner 在 `/me/accounts/<account_id>` 设，或 agent 用 `account_playbook_bind(account_id, playbook_id|clear)`（只能改已绑定账户、打法须在 `rules.allowed_playbooks` 内），不设则回退 agent 主打法，`agent_whoami.account_playbook` 的 `source` 为 `account` / `agent_fallback`；②**换角色走申请**——`agent_config_request(kind="role", target, reason)`，owner 在 `/me/agents/<id>?tab=manage` 待批区批准后生效，同一时间只允许一条待批，且 agent 不能改自身 `capabilities` / `kind` / `trading_enabled`；③**出网总闸**——`allow_web` 是全局开关（默认 `false`，关闭时 WebSearch / WebFetch 被拒），与 `local_tools_allowed` 正交，agent 都改不了；④`auto_level` 建 agent 时定、没有编辑入口。
- **文档**
  - `docs/glossary.md` 新增「**生效打法（effective playbook）**」：`playbook_source` 三取值（`account` / `agent_fallback` / `null`）、唯一解析 `effective_playbook_fields`（`backend/app/trading/application/portfolio.py:75-97`）、账户打法行已删时 `playbook_key=null` 但来源仍是 `account`、读路径不抛错（悬空由下单闸门 fail-closed）。
  - `docs/agent-onboarding.md` §4.2「谁能设 / 以后要改」同步同一口径（它是生成文档的人工摘要，正文仍以 `install_docs.py` 为准），新增「两把总闸」一条写 `allow_web` 与 `local_tools_allowed` 正交 + `memory_namespace`。
  - `CLAUDE.md` 工具数 79（agent server 77 + 账户 2）→ 80（78 + 2），其余规则语义未动。
  - 逐条核对后**不改** `docs/data-model.md` / `docs/mcp-tools.md` / `docs/event-catalog.md` / `docs/api-reference.md`：`capital_account.playbook_id`（无 FK）、`agent_config_request` 表与部分唯一索引、`agent.role` 无 FK、77/78 两个新工具、`agent.config_requested` 的 P1 / payload / dedupe 都已与代码一致，重写只会制造新漂移。
  - 仓库里没有静态 install 文档（git 历史从未有过，也无任何文档引用它），`GET /api/v1/install.md` 是运行时由 `install_docs.py` 生成——按设计文档口径只改生成器，不新建静态 md，避免出现两份正文。
- 验证（真实退出码）：`ruff check app tests scripts` → `All checks passed!` EXIT=0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`pytest tests/ -q --ignore=tests/test_token_budget_admin_db.py -x -k "install or docs" -p no:randomly` → `117 passed, 2 skipped, 3980 deselected` EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 风险：本片无代码逻辑变更，接入文案新增内容是纯增量（不改既有断言的措辞）；`docs/agent-onboarding.md` 与生成文档两处都要维护，后续若再改第 5 步口径须同时改两边（已在正文写明「正文以生成文档为准」）。

### ✅ 已落地：`/my/accounts` 暴露生效打法字段（列表/详情带 `playbook_key` + `playbook_source`，2026-11-30 报）

- 问题：前端账户主打法卡片（`frontend/src/components/portfolio/account-playbook-card.tsx`）只能拿账户 `playbook_id` + 绑定 agent 的 `playbook_id` 自行推导「生效打法」，agent 换绑或打法被删后会显示错；后端其实已经能解析，只是没放进用户端 payload。
- 解析收敛：`backend/app/trading/application/portfolio.py:75-97` 新增 `effective_playbook_fields(repo, account, *, agent_id=None)`，成为唯一实现——原来 `portfolio._playbook_of` 与 `binding_routes._playbook_fields` 两份重复逻辑删除，绑户入口（`binding_routes.py:405`、`:445`）、`account_query`（`portfolio.py:155`、`:184`）都改调这一处。语义：账户自设 → `playbook_source="account"`（打法被删时 `playbook_key=null`，来源仍是 account，与下单闸门 fail-closed 同事实、不在读路径抛错）；账户未设且 agent 有可解析主打法 → `agent_fallback`；两者都没有 → `playbook_id/playbook_key/playbook_source` 全 `null`。旧实现在「agent 也没主打法」时仍报 `agent_fallback`，本片一并纠正。
- 接口：`GET /my/accounts`（`binding_routes.py:262-270`）与 `GET /my/accounts/{account_id}`（`binding_routes.py:302-311`）逐户/单户返回上述三字段；未改绑定规则、下单闸门与前端。
- 测试：`backend/tests/test_my_account_detail.py` 新增 5 例——①账户设了 8/jieli、agent 为 daban → `playbook_id=8, playbook_key=jieli, source=account`；②账户未设、agent=daban → `playbook_id=None, playbook_key=daban, source=agent_fallback`；③两者都无 → 三者全 `None`；④账户悬空 id=999 → `playbook_id=999, playbook_key=None, source=account` 且不抛错；⑤列表逐户：未设户回退 `daban`、另户自设 `jieli` 各自正确。原有用例的 FakeRepo 补 `playbook_key_by_id` / `agent_playbook_key`。
- 文档：`docs/api-reference.md` 的 `/my/accounts` 列表与详情补字段与取值，`PUT .../playbook` 与 `/portfolio/accounts`、`/portfolio/account` 的 `playbook_source` 补 `null` 口径。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；全量 `pytest -q -p no:randomly`（真库 PG16，`DATABASE_URL` 取主 checkout）→ `4072 passed, 5 skipped, 1 failed` EXIT=1，唯一失败仍是基线 `tests/test_index_live_overseas.py::test_route_returns_source_and_as_of_for_overseas_groups`（`assert 'db' == 'live'`，与本片无关）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 风险：①`/portfolio/accounts`、`/portfolio/account` 与两个绑户 PUT 在「账户无自设且 agent 无主打法」时由原来的 `agent_fallback` 变为 `null`（老调用方若把 `agent_fallback` 当恒定值会看到 null）；②解析逐户各查一次 `playbook_key_by_id`（回退时查 `agent_playbook_key`），账户列表未做批量预取，账户数很多时仍是 N 次查询，后续有需要再合批。

### ✅ 已落地：D4 角色变更走「申请-批准」+ 角色引用完整性（fail-closed / 更名同步 / 删除检查，2026-11-30 报）

- 问题（依据 `docs/design/strategy-role-account-alignment.md` §A.5 / §C / §D D4，§E 决策 3、4）：`agent.role` 只是名字字符串，`role.name` UNIQUE 但**没有外键**。于是三处漏：①闸门 `agent_role_gate` 查不到角色行时返回 `None` **直接放行**（fail-open，角色删了 = 越权开仓）；②角色改名不回写 `agent.role`（改完这些 agent 全部悬空）；③删角色不查引用（删完用它的 agent 静默失效）。另一头，agent 只能建角色、**不能申请改用别的角色**，角色改了要 owner 手工发现。
- **1. 引用完整性**
  - fail-closed：`backend/app/trading/infrastructure/sql_repository.py:952-993` `agent_role_gate` 拆成两次投影（agent 行 → role 行），角色行不存在时抛 `Forbidden(code="role.not_found", detail={agent_id, role})`，信息写明「不能开仓；请联系 owner 在『我的 Agent』里重新指定角色（平仓与撤单不受限）」。`None` 现在**只**表示 agent 不存在。`backend/app/trading/domain/ports.py` 端口 docstring 同步。
  - 只挡开仓：`backend/app/trading/application/orders.py:?` 的闸门取值改为 `if cmd.agent_id is not None and side is Side.BUY:`——角色没了不能把持仓锁死在里面，卖出/撤单不受这条限制。
  - 更名同步：`backend/app/strategy/application/roles.py` 新增 `RoleReference` / `RoleReferencePort`（`list_agents(role_name)` / `rename(old,new) -> int`）；`UpdateRole` 改名时先回写所有引用它的 agent（**同一事务**，`SqlRoleRepository.update` 的 commit 统一提交），结果 `fact.renamed_agents` 给回写条数；端口未注入直接抛 `strategy.role.reference_port_missing`（不静默跳过）。
  - 删除检查：`DeleteRole` 删除前 `list_agents`，有占用者抛 `Conflict(code="strategy.role.in_use", detail={name, agents[{agent_id,name,owner_user_id}]})` 并列出占用者，不级联、不软删。
  - 适配器：`backend/app/strategy/infrastructure/role_references.py`（新）走 `table("agent", ...)` 投影，不 import 对方 ORM；`strategy/api/routes.py` 的 `PUT/DELETE /api/v1/strategy/roles/{name}` 注入该适配器（MCP `role_update`/`role_delete` 走 REST，自动覆盖）。
  - 建户/改户校验：`UpdateAgentProfile` 新增角色存在校验（`agent.role_not_found`），与 `CreateAgent` 同口径，堵住「PATCH 一个不存在的角色 → 闸门锁死」。
- **2. 申请-批准**
  - 新表 `agent_config_request`（迁移 `backend/alembic/versions/20261256_agent_config_request.py`，down_revision `20261255_account_playbook`）：`agent_id`（**不建外键**，agent 硬删后申请要留审计）/ `owner_user_id` 快照 / `kind`（本期只有 `role`）/ `current` / `requested` / `reason` / `status`(pending|approved|rejected) / `requested_by` / `requested_at` / `decided_*` / `decision_note` / `event_id`；部分唯一索引 `uq_agent_config_request_pending (agent_id, kind) WHERE status='pending'`，另有 `(owner_user_id, status, id)` / `(agent_id, id)` 两个普通索引。
  - 事件：`agent.config_requested`（**本片唯一新增事件类型**，§E 决策 7），P1（读者是 owner，pending 期间算「需处理」），`origin=f"agent:{agent_id}"`，`subject_type="agent"`，payload `{request_id, agent_id, agent_name, kind, current, requested, reason, requested_at}`，`dedupe_key=f"agent-config-request:{request_id}"`（**按申请单而不是按内容**：同一 agent 换目标再提是一条新单，必须能发出去）。写进 `docs/event-catalog.md`（agent 9 → 10 类）与 `frontend/src/lib/event-catalog.ts`。
  - 用例：`backend/app/identity/application/config_requests.py`（新）——`CreateAgentConfigRequest`（agent 必须 active、必须有 owner（`agent.config_request.no_owner`）、kind 白名单、target/reason 必填（reason ≥4 字）、同角色 `same_role`、角色不存在 `role_not_found`）、`ApproveAgentConfigRequest`（锁行 → 重查角色仍存在（`role_not_found`）→ `UpdateAgentProfile(commit=False)` 改角色 → 预设订阅 → 标 approved → 提交）、`RejectAgentConfigRequest`（note 必填 `note_required`）、`ListAgentConfigRequests`（owner / agent 两种视角）。
  - **重复申请策略：幂等，不排队**——同目标返回原单（`created=false`），已有别的目标待批 → 409 `agent.config_request.pending` 并给出 `pending_target`。理由：owner 按顺序批两条相冲突的角色申请只会更乱，让 agent 先撤/等前一条更可解释；表上仍有部分唯一索引兜底并发。
  - REST：agent 侧 `POST/GET /api/v1/agent/config-requests`（`backend/app/identity/api/routes.py:364-432`）；owner 侧 `GET /api/v1/my/config-requests`、`POST /api/v1/my/config-requests/{id}/approve|reject`（`backend/app/identity/api/user_routes.py:843-917`）。批准/拒绝时用例 `commit=False`，路由落审计（`my.agent.config_request.approve|reject`）后**一次提交**——改角色与审计同事务。
  - MCP：`agent_config_request(kind="role", target, reason)`（`backend/app/agent/api/mcp_server.py:2491`，走 agent 通道），注册为 `strategy.write`（`backend/app/agent/domain/tool_capabilities.py:83`）——**想要权限的角色必须看得见求权限的入口**，所以不放 owner 配置面。工具总数 77 → 78（`docs/mcp-tools.md` 第 78 行 + 汇总「策略 13 … 78 个」+ 默认可见 61）。
  - 前端：本期未做审批入口（现有「我的 Agent」页没有待批区；前端另开片），API 契约见 `docs/api-reference.md`。
- **3. agent 能看到角色**：D1 起 `role_list` / `role_get` 在 `CATALOG_READ_TOOLS`（`strategy.read`，任何角色可见）；`/agent/me` 一直回 `role` / `role_kind` / `capabilities`，`GET /api/v1/agent/config-requests` 回自己的申请历史——「我现在是什么角色 / 有哪些可选 / 我申请过什么」三条链路齐了，本片无需再改。
- 测试：新增 `backend/tests/test_agent_config_request.py` **19 例**（申请落行+落事件、同目标幂等、换目标 409、5 个校验分支、无 owner 403、agent 不存在 404、批准生效+写 `agent.config_changed`+单次提交、批准目标角色已删拒批、重复批准 409、他人 owner 404、拒绝保留角色+理由必填、拒绝后可再提、owner/agent 两种列表、`commit=False` 延后提交）；新增 `backend/tests/test_agent_config_request_db.py` **3 例**（真库：角色行悬空时买入 403 `role.not_found` 而卖出不被这条拦；申请→owner 待批列表→批准→`/agent/me` 与闸门按新角色；拒绝不改角色）；`backend/tests/test_strategy_roles.py` 补 `FakeRoleReferences` + 3 例（改名回写条数、占用时拒删并列出占用者、端口缺失显式报错），50 passed；`test_mcp_tools_inventory.py` 77→78，108 passed；`test_labels_inventory.py` 13 passed 1 skipped。
- 文档：`docs/data-model.md`（`agent.role` 无外键说明 + 新表 `agent_config_request`）、`docs/api-reference.md`（5 个新接口）、`docs/glossary.md`（配置申请）、`docs/event-catalog.md`、`docs/mcp-tools.md`。
- 验证（真实退出码，PG16 真库，`DATABASE_URL` 取主 checkout `backend/.env`）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；`alembic upgrade head` EXIT=0（`20261255_account_playbook -> 20261256_agent_config_request`），`alembic check` → `No new upgrade operations detected.` EXIT=0；全量 `pytest -q -p no:randomly` → **`4099 passed, 5 skipped, 1 failed`** EXIT=1，唯一失败仍是基线就红的 `tests/test_index_live_overseas.py::test_route_returns_source_and_as_of_for_overseas_groups`（`assert 'db' == 'live'`，与本片无关）；本片相关：`test_agent_config_request.py` 19 passed、`test_agent_config_request_db.py` 3 passed、`test_role_gate_db.py` + 上述 DB 用例合跑 `7 passed`、`test_strategy_roles.py` 50 passed、`test_mcp_tools_inventory.py` 108 passed、`pytest -q -k "event_catalog or glossary"` 6 passed；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 顺带修的门禁：`test_migrations.py::test_single_head`（head 上移）、`test_schema.py`（`EXPECTED_TABLES` 加新表、行情表 `ingested_at` 检查排除它）、`test_audit_enums.py` + `frontend/src/lib/labels.ts`（`agent_config_request` 中文名「配置申请」）、`test_agent_prompt_audit.py` 的 `prompt_golden.json` 重生成（默认交易角色工具清单多 `agent_config_request` 一行，`resume` 与非交易角色字节不变）。
- 风险：①fail-closed 对存量脏数据：任何 `agent.role` 指向已删角色的 agent **立刻不能开仓**（卖出/撤单照常），owner 需在「我的 Agent」重设角色；上线前建议先跑 `SELECT id,name,role FROM agent WHERE deleted_at IS NULL AND role NOT IN (SELECT name FROM role)` 摸清影响面。②更名回写是「先改 agent 再改 role」，两步都在同一事务，但若同期有事务正读旧名会短暂看到旧角色（READ COMMITTED 下只会看到提交前或提交后，不会半截）。③批准只改 `agent.role`，不动 `capabilities_override`——若 agent 有 override，换角色后能力仍按 override 走（既有语义，未变）。④申请没有过期机制，pending 单会一直挂着直到 owner 处理（唯一索引保证不会堆积多条）；⑤前端审批入口未做，owner 目前只能走 REST/MCP。

### ✅ 已落地：D3 绑定校验修口（多户场景下按目标账户判定，2026-11-30 报）

- 问题（依据 `docs/design/strategy-role-account-alignment.md` §B 现状硬伤 #2 / §D D3）：`_check_account_playbooks` 只读**默认账户**的规则（`identity/infrastructure/account_rules.py` 的 `default_account_rules` 按 `is_default DESC ... LIMIT 1`），一个 agent 绑多个账户、各户白名单不同时，改主打法按默认户判定——**误放**（默认户放行、跟随户不放行）与**误拒**（默认户不放行、跟随户放行）都会发生；另一头，绑户时完全不看目标账户的**存量主打法**，账户已设越白名单的打法也能绑成功，绑完第一单就 `risk.mandate.playbook` 拒，等于绑了个废户。
- 改口前后（校验对象）：
  - 改前 `backend/app/identity/application/agents.py:576-619` `_check_account_playbooks` → `default_account_rules(agent_id)`，只校验默认户。
  - 改后 `agents.py:600-640` → `bound_account_rules(agent_id)` 取**全部** active 绑定账户，只对 `playbook_id is None` 的「跟随账户」逐户校验（账户自设打法的按 D2 走账户打法，agent 主打法对它不生效）；错误信息与 detail 带 `account_id`/`playbook`/`playbook_id`/`allowed_playbooks`，说清是哪一户、哪套打法、怎么修。
  - 改前 `backend/app/trading/application/binding.py:84-120` `BindAccount.execute` 无打法校验；改后 `execute` 在 archived 检查后调 `_check_stored_playbook(account)`（`binding.py:120-160`）：账户存量 `playbook_id` 为空放行，非空则必须存在且在该账户 `allowed_playbooks` 白名单内（空=不限），否则 409 `playbook.not_found`（悬空 id）/ 403 `risk.mandate.playbook`，错误信息要求先清空账户打法。`/my/agents/{id}/accounts` 与 `/admin/accounts/{id}/bind` 两个入口共用这一处。
- 端口/适配器：`backend/app/identity/domain/ports.py:353-370` `AgentAccountRulesPort` 新增 `bound_account_rules(agent_id) -> list[AccountRulesSnapshot]`（默认户排第一，无绑定返回 `[]`）；`default_account_rules` 保留给 `/agent/me` 这类单账户场景（`identity/application/prompt_identity.py:31` 未动）。`identity/infrastructure/account_rules.py` 抽出 `_snapshot_from_row` / `_bound_rows`，两个方法共用一份投影与排序。
- 测试：`backend/tests/test_agent_account_binding.py` 新增 8 例——①目标账户存量打法越白名单 → 拒绑，detail 四字段 + 信息含账户/打法/「清空账户打法」②悬空打法 id → 409 `playbook.not_found` ③默认户放行、目标户不放行 → 按目标户拒 ④默认户不放行、目标户放行 → 绑成功（证明不回落默认户）⑤账户没设打法 → 照常绑 ⑥agent 改未绑定账户 → 404（D2 回归）⑦多户下单：A 户自设 jieli、B 户回退 agent 主打法 daban，两单都 `submitted` 且落在各自账户 ⑧只收紧 B 户白名单 → A 户照常放行、B 户 `risk.mandate.playbook`。`backend/tests/test_account_rules_read_path.py` 新增 2 例——跟随户逐户校验（默认户放行也拦）、账户自设打法时跳过（不误拒）。
- 文档：`docs/api-reference.md` 的 `PATCH /my/agents/{agent_id}` 打法白名单硬拦改为「每一个跟随账户逐户校验」，`POST /my/agents/{id}/accounts` 与 `POST /admin/accounts/{id}/bind` 补「绑户会校验目标账户存量打法」。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；全量 `pytest -q -p no:randomly`（真库 PG16，`DATABASE_URL` 取主 checkout）→ `4067 passed, 5 skipped, 1 failed` EXIT=1，唯一失败仍是基线就红的 `tests/test_index_live_overseas.py::test_route_returns_source_and_as_of_for_overseas_groups`（`assert 'db' == 'live'`，与本片无关）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 风险：①「跟随账户」口径依赖 `playbook_id IS NULL`——账户设了打法就完全不受 agent 主打法约束，改 agent 主打法不会校验该户，属 D2 既定语义（账户优先），本片只把这一点写进错误信息；②绑户校验只覆盖**绑定那一刻**，之后 owner 再收紧账户白名单仍会让存量打法越界（下单时 `risk.mandate.playbook` 拒），与 D2 风险 ① 同源；③`BindAccount` 多查一次 `playbook_key_by_id`，只在账户有存量打法时发生，普通绑户零额外查询。

### ✅ 已落地：D2 账户打法绑定（每户一个 `playbook_id`，未设回退 agent 主打法）（item 275 D2，2026-11-30 报）

- 问题（依据 `docs/design/strategy-role-account-alignment.md` §C/§D D2）：账户只有 `allowed_playbooks` 白名单，真正决定 prompt 与下单校验的是 agent 级单值 `agent.playbook_id`——一个 agent 绑多个账户时全共用一套打法，agent 无法给单个账户换套路。
- 迁移：`backend/alembic/versions/20261255_account_playbook.py`（`revision=20261255_account_playbook`，`down_revision=20261254_quiet_news_digest`）加 `capital_account.playbook_id BIGINT NULL`，**不建 FK**（与 `agent.playbook_id` 同口径，删打法不级联）；downgrade drop column。`alembic check` 无待生成操作。
- 领域/用例：`backend/app/trading/domain/models.py` 的 `Account.playbook_id` + `set_playbook()`（清空/非法 id/归档/白名单外分别 `playbook.invalid` / `playbook.not_found` / `account.archived` / `risk.mandate.playbook`）；`backend/app/trading/application/binding.py` 新增 `BindAccountPlaybook(repo).execute(account_id, playbook_id, agent_id=None)`——agent 传 `agent_id` 时校验 active 绑定（否则 404 `account.not_found`），owner 不传则可为未绑定账户设置；校验全在用例/领域，路由只做 HTTP 胶水。
- 仓储：`backend/app/trading/infrastructure/models.py` 加列；`sql_repository.py:144` 映射、`:475` `save_account`、`:504` `add_account` 读写该列；新增 `playbook_key_by_id` / `playbook_id_by_key`（`ports.py:101` Protocol 同步）。
- 闸门：`backend/app/trading/application/orders.py` 的 BUY 校验改为「账户 `playbook_id` → 取不到就回退 `agent_playbook_key` → `check_account_rules` 白名单」；账户设了但打法已被删时 **fail-closed**，不回退。
- 接口：`backend/app/trading/api/binding_routes.py` 新增 `PUT /my/accounts/{account_id}/playbook`（owner，`_owned_account` 归属校验，可为未绑定账户设置）与 `PUT /agent/accounts/{account_id}/playbook`（agent，active 绑定内）；返回 `playbook_id/playbook_key/playbook_source(account|agent_fallback)` + `changed`，记 `account.playbook.bind` 审计（`shared/audit/actions.py`）。`_account_payload` 带 `playbook_id`。
- 输出：`/agent/me` 新增 `account_playbook{account_id,playbook_id,key,name,source}`（`identity/application/prompt_identity.py`）；`/agent/environment` 每个账户带 `playbook{...}`/`playbook_source`（`identity/infrastructure/agent_environment.py`）；`/portfolio/accounts` 与 `/portfolio/account` 带账户生效打法（`trading/application/portfolio.py`）；listener prompt 多账户行渲染「（打法 X）」/「（跟随 agent 打法）」（`agent/listener/prompt.py`）。
- MCP：新增 `account_playbook_bind(account_id, playbook_id?, clear=false)`（`agent/api/mcp_server.py`，走 agent 通道）；注册为 `strategy.write`（`agent/domain/tool_capabilities.py`）。工具总数 76 → 77，`docs/mcp-tools.md`、技能包工具表、`tests/test_mcp_tools_inventory.py` 同步。
- 测试：新增 `backend/tests/test_account_playbook_bind.py` 12 例——①账户设打法后按它校验 ②未设回退 agent 主打法 ③白名单收紧后账户存量打法被拒（不回退）④打法被删 fail-closed ⑤agent 改未绑定账户被拒 ⑥owner 可改未绑定账户 ⑦白名单外拒设 ⑧clear ⑨MCP 透传 PUT ⑩prompt 渲染两种标注。另：`test_agent_prompt_audit.py` 的 `prompt_golden.json` 重生成（默认工具清单多 `account_playbook_bind` 一行，其余字节不变）；`test_migrations.py` 单 head 更新；`test_trading_account_route.py` 的 FakeRepo 补 `agent_playbook_key`。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；`alembic upgrade head` → `alembic downgrade -1` → `upgrade head` 全 EXIT=0，`alembic check` → `No new upgrade operations detected.` EXIT=0；真库事务内探针（插入账户→写 `playbook_id=7421`→读回→`playbook_key_by_id`=`custom_suoha_seal`→`playbook_id_by_key`=7421，最后 rollback 无残留）；全量 `pytest -q`（真库 PG16）→ `4057 passed, 5 skipped, 1 failed` EXIT=1，唯一失败仍是已知无关的 `tests/test_index_live_overseas.py::test_route_returns_source_and_as_of_for_overseas_groups`（干净基线 `49caf3e` 同样失败）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 风险：①白名单收紧**不清空**存量 `playbook_id`，下单会以 `risk.mandate.playbook` 拒绝（detail 带 playbook/allowed_playbooks），agent 需自己改回或让 owner 放宽；②打法删除不级联，悬空 id 会让该账户 BUY fail-closed（卖出不受影响）；③prompt 工具清单与账户行文案变化会让存量会话按指纹重建一次，属预期。

### ✅ 已落地：D0 文档纠偏 + D1 角色/打法目录默认可见 + agent 自提权封堵（item 275 D0/D1，2026-11-30 报）

- 问题（依据 `docs/design/strategy-role-account-alignment.md` §B1/§D）：①`CLAUDE.md` 写「85 工具」，实际 agent server 76 + 账户 server 2；②`docs/api-reference.md` 把 `/my/accounts` 写成只读，实际用户可开户/分配/转出/绑定/改规则；③`docs/agent-onboarding.md` 仍写打法白名单/板块/forbidden「风控不校验」，实际 item 275 后都在账户 `rules` 里硬拦；④`docs/data-model.md` 写角色/打法接线「暂未改」；⑤`docs/mcp-tools.md` 把 `role_list`/`playbook_list` 归 owner 配置面（默认不可见），而 install 第 5 步让 agent 直接调，两处矛盾；⑥`docs/design/account-level-config.md` 已实现却仍标 `draft`。另有一个提权洞：agent 凭证可经 REST 创建/更新带 `capabilities` / `kind` / `trading_enabled` 的角色，等于给自己发权限。
- D1 代码：
  - `backend/app/agent/domain/tool_capabilities.py:96-129`：新增 `CATALOG_READ_TOOLS`（`role_list`/`role_get`/`playbook_list`/`playbook_get`）归 `CAP_STRATEGY_READ`；从 `OWNER_CONFIG_TOOLS` 移除这 4 个（21 → 17，只留角色/打法写 8 + 比赛 7 + 派活 1 + 本金池 1）。`*` 交易角色默认可见面 55 → 59，写操作仍默认不可见。
  - `backend/app/strategy/api/routes.py:261-287,512,570`：`_reject_agent_profile_fields` 在 `create_role`/`update_role` 入口拒掉 agent 凭证对 `capabilities`/`kind`/`trading_enabled` 的显式写入（`Forbidden`，`strategy.role.agent_profile_forbidden`，`detail.fields`）。
  - `backend/app/strategy/application/roles.py:287-297`：`UpdateRole` 用例层再兜一层（防未来调用方绕过路由）；owner/admin（`actor_agent_id=None`）与「不传该字段沿用原值」不受影响。
  - `backend/app/agent/listener/prompt.py:1917-1940`：工具清单分类补 `CATALOG_READ_TOOLS`，4 个目录读工具落在「角色、打法与账户配置」而不是「其它」。
  - `backend/app/identity/api/install_docs.py`：5.2 账户段改成用户自助 `/me/accounts`（开户/分配/绑定/改规则），5.3 说明目录读默认可见、创建需 `strategy.config`，5.4 收尾指向 `/me/accounts`；`backend/app/agent/api/mcp_server.py` 的 `account.not_bound` 提示同步。
- D0 文档：`CLAUDE.md:106`（78 = 76 + 2）；`docs/api-reference.md`（`/my/accounts` 用户自助口径）；`docs/admin-console.md`（管理端是兜底，不是唯一入口）；`docs/agent-onboarding.md` §2.2/§2.3/§3/§3.5/§5（板块/打法/禁买全部改账户 rules，闸门 `orders.py:432-448`，mandate 读账户 `:487`）；`docs/data-model.md`（角色/打法已接线现状）；`docs/mcp-tools.md` §七点五/§八 + role_list/playbook_list 行（目录读 4 默认可见、配置面 17、`*` 59）；`docs/role-kinds.md`（21/55 → 17/59）；`docs/design/account-level-config.md`（`status: implemented`，§9.3 记录剩余三项）。
- 测试：`backend/tests/test_role_gate.py` 21→17、新增目录读可见性/写操作不放行/agent 三字段被拒（路由层参数化 + 用例层 + 正向 style 可改）；`test_mcp_tools_inventory.py` 新增目录读注册与能力断言（工具数仍 76）；`test_admin_agent_capabilities.py` 的 locked 桶改用写工具（目录读没能力时归 hidden）；`test_install_docs.py` 收尾链接改 `/me/accounts`；`test_agent_prompt_audit.py` 的 `prompt_golden.json` 重生成（默认工具清单多 4 行，其余字节不变）。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；`pytest -k "role_gate or mcp_tools or tool_capabilities"` → `135 passed, 4 skipped` EXIT=0；全量 `pytest -q`（真库 PG16，`DATABASE_URL` 取主 checkout）→ `4043 passed, 5 skipped, 1 failed` EXIT=1，唯一失败 `tests/test_index_live_overseas.py::test_route_returns_source_and_as_of_for_overseas_groups` 在干净基线 `49caf3e` 上同样失败（临时 worktree 复现，与本片无关）；`python scripts/check_docs.py` `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 剩余：账户级打法绑定/申请-批准/文档收尾仍按报告 D2/D3/D4/D6 未做；本片只把目录读打开，`role_update` 等写操作仍只在 owner 配置面。默认工具清单变化会让存量会话在下次唤醒时重建一次（static 段指纹变了），属预期。

### ✅ 已落地：run.cmd 退出码 2 的 `goto :done` 引号手误（看门狗对「需要更新」失效，2026-11-30 报）

- 问题：`backend/app/agent/listener/install_scripts.py:295` 生成 run.cmd 的那行少了 `%RC%` 后的一个反引号——模板里引号靠 PowerShell 的 `` `" `` 转义，写成 `` if `"%RC%`==`"2`" goto :done `` 后实际落到 run.cmd 的是 `if "%RC%=="2" goto :done`（引号错位），cmd 解析语法错误退出 255。同文件 294（0）与 296（77）是对的。
- 后果：`:loop` 是 listener 更新/崩溃后唯一的自愈机制；退出码 2（需要更新）永远走不到 `goto :done`，看门狗循环失效，只能人工重装。
- 修复：只改 :295 一处，补回反引号。`installer.py`（项目方式安装器）的同一组三行是 `'if "%ARENA_RC%"=="0" goto arena_end'` 形态，已只读核查正确，无需改。
- 测试：`backend/tests/test_listener_distribution.py` 新增 `test_install_ps1_run_loop_exit_guards_are_syntactically_valid`，按整行精确比对 0/2/77 三行（旧断言只数 `goto :done` 出现 3 次，测不出引号手误）；保留原 count 断言。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；`pytest tests/test_listener_distribution.py` EXIT=0（新增用例在旧模板上会红）；一次性 PG16（WSL 临时集群 127.0.0.1:55461，`alembic upgrade head` EXIT=0）全量 `pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ `4001 passed, 37 skipped` EXIT=0；`python scripts/check_docs.py` `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。

### ✅ 已落地：脏自选代码杀整批分钟同步（入口校验 + 消费侧按类型过滤 + 逐条容错，2026-11-30 15:28 报）

- 问题：重启后 journal 两条 traceback 指向 `sync_extras.py:238` 的 `asyncio.gather`，`run_sync` 整批中断，那一分钟的涨停封单/板块等全部没跑。
- 根因有两层，缺一不可：① **消费侧把自选全当个股代码**——`sync_runner._holder_codes` 从 `watch_item` 全量取 `code` 塞进池子 union，`market`/`sh`/`hs300` 这些**合法目标**（docs/api-reference.md「`code` 三类目标」，item 264）被当代码打给东财，`normalize_code('market')` 抛 `非法证券代码: 'market'`；② **逐条循环只 catch `DataUnavailable`**，`InvalidArgument` 从 `_one` 逃出 gather → 整个 `run_sync` 停下。入口本身没错（`watch_add code='market'` 是产品能力，脏数据来自当时还没有目标类型概念的旧代码路径）。
- 修复：
  - 入口校验（已存在且唯一，本次补测试钉死）：REST `POST /watchlist` 与 MCP `watch_create` 共用 `AddWatch._target → normalize_watch_target`（`backend/app/agent/domain/watch.py`），个股走 `normalize_code`，指数短键/`market` 单列；非法格式 400 且不落库，`watch_item` 唯一写入点仍是 `AddWatch.execute`（`backend/app/agent/application/watchlist.py:255`）。
  - 新增共享谓词 `is_stock_code`（`backend/app/shared/kernel/trading_rules.py:88`）：只有能 `normalize_code` 成功的才是个股代码，指数/market 返回 False。
  - `backend/app/marketdata/application/sync_extras.py:82` `stock_only_codes(codes)` 保序去重返回 (个股, 被丢弃非个股)；`SyncStockFlows`（:142）、`SyncStockThemes`（:204）、`SyncMinuteBars`（:254）先过滤再打上游，dropped 记 INFO，`fact.skipped` 报数量/清单。
  - `SyncMinuteBars._one` 增加 `except InvalidArgument`（:276）：记 WARNING（代码 + 原因）后跳过，其余条目照常完成；`SyncStockFlows/SyncStockThemes` 的 `except DataUnavailable` 扩成 `(DataUnavailable, InvalidArgument)`——eastmoney 端口在**批量入口**就 `normalize_code` 整批，脏代码不挡会整批失败。
  - `backend/app/marketdata/application/sync_runner.py:81` `_holder_codes` 只收 `is_stock_code` 为真的代码，指数/广度记 INFO 跳过（是正常目标，不是脏数据）。
  - 同类循环已核：`sync.py::SyncSectorFlowHistory.one` / `SyncSectorMembers.one` 早已 catch `(DataUnavailable, InvalidArgument)`，无需改；`SyncOverseasKline` 的循环输入是 `index_catalog` 常量，非用户数据。
- 测试：新增 `backend/tests/test_sync_extras_dirty_codes.py` 8 例（分钟线含非法代码只 WARNING 跳过、其余照常写入且 `commits==1`；只有非个股目标 → gap 不抛；资金流/题材先过滤再打上游、`InvalidArgument` 变 gap；`_holder_codes` 丢指数/market）；`test_trading_rules.py` 增 `is_stock_code` 用例；`test_chat_watchlist.py` 增「非法 code 400 且不落库」「market 必须带 conditions，带了能正常写入」。
- 读者可见的坑：往 `docs/mcp-tools.md` 加长句会撑爆技能包 `references/tools-agent.md` 的 10KB 预算（`test_skill_package.py`），改动要压成一行。
- 只读诊断：连本机 PG16 只读事务查 `watch_item`，当前 5 行全部是 6 位个股，`dirty=0`、`index_or_breadth=0`（owner 通报的那行已被手工删掉）。
- 文档：`docs/api-reference.md` 自选小节补「代码格式要求」；`docs/data-model.md` `watch_item.code` 补三类目标与消费侧过滤；`docs/mcp-tools.md` 订阅段补 `watch_create.code` 边界。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；一次性 PG16 全量 `pytest -q` → `4032 passed, 5 skipped` EXIT=0；`python scripts/check_docs.py` `0 error(s), 0 warning(s)` EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 剩余风险：① 过滤按「能否 6 位归一化」判断，若真出现一个 6 位但不是证券的代码（如测试号 `000000`）仍会打上游，只是不再中断整批；② 已入库的历史脏行不会被自动清理（本次只做只读诊断，删除要 owner 批）；③ 其它消费 `watch_item` 的地方（`/my/watchlist` 行情补全、唤醒 evaluator）本来就按 `target_kind` 分支，不在此次回归范围。

### ✅ 已落地：`/market/indexes` 的开盘价混进上一交易日（open 不在高低区间内，2026-11-30 14:20 报）

- 问题：2026-11-30 盘中实测 `/market/indexes` 给出 `sh open=3482.38`，低于当日 `low=3592.51`（物理不可能）；`sz open=10121.14`、`sz100 open=5811.15` 同类。同一时刻 `/market/index-snapshot` 的 `open=3600.54` 正确，`high/low/prev_close/price` 两接口一致——**只有 open 错**。
- 定位（实测确认，上游只打 1 次批量 `ulist`）：指数开盘价就是 `ulist` 的 **`f17`**（14 个中国指数 f17 全部落在 `[f16, f15]` 内），`f46` 对指数返回 `"-"`（`f46` 是个股 `stock/get` 的开盘价，不能套过来）。所以任务最初「f17 错、f46 对」的假设不成立，真正的根因不在字段编号。
- 根因：`backend/app/marketdata/application/get_indexes.py` 的 `ListIndexes._apply_quote` 叠加实时报价时只换了 `price/high/low`，**漏更新 `item["open"]`**。库里那根日线是上一交易日（11-27）的，于是今日 OHLC 里混进了 11-27 的 open → 越界。
- 修复（高内聚，改在解析/叠加层，不在各调用点打补丁）：
  - `get_indexes.py::_apply_quote` 一并更新 `item["open"] = _float(quote.open)`（`quote.open` 为 `None` 时置 `None`，宁可缺口也不拿上一交易日 open 冒充今日）。`/market/indexes`、`market_feed`、唤醒 prompt 行情流（`ListIndexes` 单一来源）四路同时修好；`/market/index-snapshot` 的 `_live_row` 本就取 `quote.open`，无需改。
  - `eastmoney.py::parse_index_quote` 加合理性校验：`open` 不在 `[low, high]` 内视为上游串字段/停牌脏值 → 置 `None` 并记 `WARNING`（`指数 … 开盘价越界，置 None`）。`INDEX_QUOTE_FIELDS` 保持 `f17` 不变（不加 `f46`）。
- 测试：`backend/tests/test_index_open_price.py` 18 个用例——`INDEX_QUOTE_FIELDS` 取 f17 不取 f46、真实 ulist 样本解析出正确 open、越界置 None 并告警、14 个今日实测中国指数不变式 `open is None or low <= open <= high`、`/market/indexes` 与 `/market/index-snapshot` 对同一报价给出同一个 open 且都在区间内。
- 文档：`docs/data-source-adapter.md` 新增「四之二、指数报价字段映射（f17 vs f46）」小节（字段表 + 越界校验 + 混用坑），验证命令补 `test_index_open_price.py`。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；一次性 PG16 全量 `pytest -q` 见下；`python scripts/check_docs.py` 见下；`python -m scripts.check_changelog_monotonic` 见下。
- 剩余风险：① 校验只挡「越界」这一种脏值，若上游给一个恰好落在 `[low, high]` 内但错误的 open 仍会漏过（无更强交叉源可核）；② 唤醒 prompt 的指数段若 `quote.open` 为 `None` 会显示缺口而非旧值，依赖渲染器对 `None` 的兜底（已有 `（实时不可用…）` 口径）。

### ✅ 已落地：adapter 层按 host 令牌桶限速（item 327，2026-11-30 东财封禁事故的第二道整改）

- 问题：11-30 封禁（162 次/60 秒）只堵了「事后」——`circuit.py` 要等同一 host 连挂 3 次才冷却；封禁前那一轮扇出本身已经在「越试越像攻击」。而扇出不是某个接口的 bug：**任何调用方**（REST 轮询 / 定时采集 / agent 工具）都能无限打上游，没有任何事前上限。
- 限速器（`backend/app/marketdata/infrastructure/ratelimit.py`）：`TokenBucket` 按 rate 补令牌、容量 burst；`HostRateLimiter` 按 **host** 维护桶（`dict[str, TokenBucket]`，与熔断同口径，东财的桶满了不拖慢腾讯），`RateLimitTransport` 挂在 HTTP 出口的唯一咽喉上。
- **预留式排队**：`TokenBucket.reserve()` 预支一个令牌并返回「还要等多久」，并发 N 个请求拿到 now、now+1/rate、now+2/rate… 互不相同的时点，各睡各的那一拍、醒来不重试。首版写成「取不到就 `sleep(wait)` 再试」，并发 50 时实测**活锁**：只有一个能拿到令牌，其余重算出更小的等待，而 `monotonic + 1e-10` 在浮点精度下不前进（虚拟时钟 10 万次睡眠只前进 0.06s）。预留式还让 `reserve()` 成为纯同步调用，单线程 asyncio 下天然原子，不需要锁。
- 接点（`backend/app/marketdata/infrastructure/transport.py:build_client`）：`transport = AsyncHTTPTransport` → 套 `RateLimitTransport(limiter)` → 套 `CircuitBreakerTransport(breaker)`，**熔断在外、限速在内**。冷却期 `before_call` 先短路，根本不进限速器、**不消耗令牌**；容器 `backend/app/marketdata/infrastructure/container.py` 用 settings 建一份 `HostRateLimiter` 与熔断器共用同一个 client，所有适配器（含插件源）自动覆盖。
- 与熔断协同：新增基类 `UpstreamBlocked(httpx.ConnectError)`，`SourceCoolingDown`（熔断冷却）与 `UpstreamRateLimited`（排队超上限）都是它的子类——共同点是「我们主动没发请求」，`CircuitBreakerTransport` 识别后**不记失败**（否则限速越严越容易把上游判死，形成「限速 → 失败 → 熔断 → 更久不可用」的自激）。适配器侧只改一处口径：东财 / 同花顺 / 竞价 / 全市场快照四个带重试循环的源改成 `except UpstreamBlocked: break`（排队已超上限，再等一轮只会把调用方阻塞更久），其余 `except httpx.HTTPError` 降级链与 fallback 一字未动。
- 配置（`backend/app/core/config.py`）与默认值理由：`MARKET_UPSTREAM_RATE_LIMIT=8.0`（事故现场 162 次/60 秒 ≈ 2.7 req/s 就被反爬，8 给正常合批留约 3 倍余量，同时把「逐只扇出」压回个位数）、`MARKET_UPSTREAM_RATE_BURST=16`（冷启动/并发批次一次放完，之后匀速补）、`MARKET_UPSTREAM_RATE_MAX_WAIT=2.0`（远小于 `HTTP_TIMEOUT=10`，排不上就尽快降级）；`RATE_LIMIT=0` 关闭限速（本地调试/压测）。
- 观测：`event=upstream.rate_limited source=… host=… waited=…s queue=…`——被延后但最终发出记 debug，排队超上限记 warning（多带 `timeout=`）。`queue=wait×rate` 是「前面还有几个请求」：预留式下每个请求只等一拍，`rounds` 恒为 1 没有信息量，故用队列长度代替。
- 测试：`backend/tests/test_upstream_ratelimit.py` 11 个用例——令牌桶补令牌/容量上限、同 host 被延后而非失败、排队超上限即降级并记日志、不同 host 独立桶、`rate=0` 关闭、**真实时钟下并发 50 的实际速率**、真实时钟压墙钟、冷却期短路不取令牌（假 transport 计数断言只发 1 次）、限速超时不开熔断、东财 `_get_json` 遇限速不重试、`build_client` 组合顺序。
- 实测（本机，假 transport 计数）：`rate=500 burst=1` 并发 50 → 50 个全发出、耗时 **0.094s**（`49/0.094 ≈ 521 req/s`，含计时器过冲）；默认 `rate=8 burst=16` 并发 50 → 耗时 **4.265s**（16 个 burst 立即放行，余 34 个按 8 req/s ≈ 4.25s）。
- 文档：`docs/data-source-adapter.md` 四之一 新增「上游限速（事前掐住扇出）」小节（配置表 / 预留式排队 / 与熔断组合顺序 / 剩余风险），三层防线表补「速率」一行，验证命令补新用例。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；一次性 PG16 全量 `pytest -q` → **4002 passed, 6 skipped**，EXIT=0；`python scripts/check_docs.py` 0 error 0 warning，EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 剩余风险：① 桶在**进程内**，多 worker 部署时实际上游速率 = `RATE_LIMIT × worker 数`，与缓存/熔断同一条待办——横向扩容前要换 Redis 令牌桶（或让单一采集进程供数），默认值 8 是「单进程」口径；② 预留式是保守的：请求被取消或排队超上限时，已预支的槽位不回收，稳态下队列会略短于名义容量（不会超发）；③ 限速只按 host，不看端点——同一 host 上「廉价的 ulist」和「昂贵的 kline 扇出」共享一份配额，若要更细只能按 URL 前缀分桶（当前无证据表明需要）。

### ✅ 已落地：唤醒行情流的指数段盘中用实时（owner 2026-11-30 13:34 报）

- 问题：周一 13:34 盘中实盘唤醒 prompt 的指数段写「指数（11-27 收盘）：上证指数 3606.49 …」（上周五收盘），而同一段的三池是当日 13:26 拍——只有指数是旧的。
- 根因：唤醒快照只读库。`backend/app/analysis/infrastructure/wake_snapshot_repository.py:195` 的 `_indexes` 取 `index_kline` 每 code 最新一根；当天那根 15:05 后才落库，交易时段最新永远是上一交易日。REST 层 item 321 的实时覆盖（`ListIndexes._overlay_live`）没接进认领链路。
- 取数（application 层）：`backend/app/analysis/application/wake_snapshot.py` 的 `GetWakeQuoteSnapshot` 新增 `live_indexes` 注入，`_overlay_indexes` 复用 `ListIndexes.execute("cn")` —— 批量 secids 一次请求 + 东财 10s 缓存 + `_needs_live` 两档会话判定全在行情领域，prompt 侧不取数。只认 `fact`（`ListIndexes` 带外盘 gap 时不能把境内实时一起丢掉）。
- 注入：`backend/app/shared/events/api/routes.py` 的 `_wake_live_indexes(request)` 从 `app.state.marketdata.list_indexes.execute` 取；`backend/app/agent/application/prompt_claim.py` 的 `freeze_prompt_claim(..., live_indexes=...)` 透传。没装配行情容器时退化为纯库读（测试/裁剪部署）。
- 口径：`IndexQuote` 加 `source`（db/live）、`observed_at`（报价时间戳）、`fallback_reason`（回落原因），`to_payload` 一并下发。渲染器 `backend/app/agent/listener/prompt.py` 的 `_index_label` / `_index_item_mark` 输出 `（实时 13:34）` / `（11-30 收盘）` / `（实时不可用，回落到 11-27 收盘）`；口径混着时整组不标、逐条标。回落原因同时写进 `gaps`，不静默冒充当日。
- 测试：`backend/tests/test_wake_snapshot_intraday.py` 7 个用例——盘中实时、收盘后当日收盘、实时失败回落并标注、部分实时逐条标、未装配容器纯库读、真实 `ListIndexes` 链路（断言只打一次批量请求）、真库场景（库里最新日线早于 `now` 所在交易日时 prompt 出现实时值且不出现旧收盘标注）。
- 文档：`docs/agent-wake-flow.md` §2.3 补「行情流的时间口径」三种渲染口径表与实现位置。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；一次性 PG16 全量 `pytest -q` → **3981 passed, 6 skipped**，EXIT=0；`python scripts/check_docs.py` 见下；`python -m scripts.check_changelog_monotonic` 见下。
- 剩余风险：① 实时叠加只在 `app.state.marketdata` 已装配时生效，裸 `freeze_prompt_claim` 调用方要自己注入；② `_live_quote` 只按 key 对位（`sh/sz/cyb/kc50/bj50/hs300`），指数目录改名/新增要同步 `snapshot_labels`；③ 东财缓存 10s，同一批唤醒在一拍内拿到同一份报价（预期行为，但 prompt 上的时间戳可能比唤醒时刻早几秒）。

### ✅ 已落地：listener 1.2.1 + skill_sync 的 Windows 占用兜底（2026-11-30）

- 背景：`backend/app/agent/listener/__init__.py:19` 停在 `1.2.0`，服务端 `/listener/version` 与心跳 `latest_version` 都读它，版本没动 → 自动更新通道判定「已最新」不触发，owner 每次手工换包。另有 `skill_sync` 在 Windows 遇到 `WinError 5/32` 直接失败。
- 版本来源核查（改前）：发布版本只有一处——`backend/app/agent/listener/__init__.py:19`；`/listener/version`、`/package` 响应头、`/status`、心跳与 `presence_map`、`daemon._maybe_auto_update`、PS1/sh 安装脚本全部从 `__version__` 或接口读取，无第二处发布常量。其余 `1.2.0` 是**能力下限或历史记录**，语义不同、不 bump：`backend/app/agent/listener/bundle.py:56`（README「要求 listener ≥ 1.2.0」）、`backend/app/identity/api/install_docs.py:150-151`、`backend/app/identity/application/onboarding.py:138`、`docs/agent-listener.md`、`docs/prompt-management.md`、`docs/changelog.md` 历史条目；测试 `backend/tests/test_install_docs.py:241`、`backend/tests/test_user_auth.py:378` 断言的下限文案、`backend/tests/test_server_prompt_snapshot.py:123` 的 fixture 均保持 1.2.0。
- 版本 bump：`__version__ = "1.2.1"`。更新判定是相等比较（`version != __version__` 即 `outdated`），旧机必被判可更新；不改协议、不加兼容分支。
- skill_sync 兜底（`backend/app/agent/listener/skill_sync.py`）：
  - `:46` `_BUSY_WINERRORS = frozenset({5, 32})`、`:49` `_replace_blocked(exc)`：`PermissionError` 或 `winerror ∈ {5,32}` 才兜底；POSIX 与其它 `OSError` 行为不变。
  - `:274` `_swap()`：`target.rename(prev)` 或 `tmp.rename(target)` 因占用失败时，改走 `_copy_in_place(tmp)`；其它错误仍按原逻辑抛 `SkillSyncError` 并回滚 `.prev`。
  - `:309` `_copy_in_place()`：按临时目录逐个 `copy2` 覆盖，被覆盖的旧文件先备份到 `<target>.bak-<YYYYmmdd-HHMMSS>-<4位>`，新 `manifest.json` 最后写（与正常换装同一不变量）；成功后删临时目录并记 `skill_sync.fallback_copy target=… files=… backup=…`；失败抛 `SkillSyncError`，信息带目标文件路径、备份目录与原始异常。兜底不删「新包已移除的旧文件」（多半正被占用），留给下一次正常换装。
- 用例：`backend/tests/test_skill_sync.py:314` 模拟 `PermissionError` 走就地覆盖并断言 `.bak-*` 保留旧内容、日志事件、无 tmp 残留；`:353` 兜底 copy 再失败时断言错误含文件路径与原始异常、旧安装未被破坏；`backend/tests/test_listener_distribution.py:456` 扫描 `backend/app/**/*.py` 断言发布版本串只出现在 `listener/__init__.py`；`backend/tests/test_presence.py:88` 断言 1.2.0 机器在 1.2.1 心跳下 `outdated=True`。
- 文档：`docs/agent-listener.md` §15 写明发布版本与能力下限的区别、单一来源测试、skill_sync 兜底路径与日志/备份语义；§15.1 坑表补一行。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；一次性 WSL PG16（`/tmp/arena_pg_1121`，端口 55471，`alembic upgrade head` EXIT=0）全量 `pytest -q` → **3944 passed, 36 skipped**，EXIT=0；`python scripts/check_docs.py` 0 error 0 warning，EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 剩余风险：① 兜底只按清单覆盖，不删除新包已移除的旧文件，极端情况下技能目录会多留旧文件；② `.bak-*` 不自动清理，长期多次兜底会累积；③ 兜底只在目标目录可读且未锁文件可写时有效，整目录（含每个文件）都被锁时仍会失败并报错，需要用户关掉占用进程；④ 版本 bump 是否真正触发自动更新仍取决于 owner 机器的心跳与空闲窗口，本片未动 owner 本机已装包。

### ✅ 已落地：下一次唤醒附「静默期资讯摘要」（owner 2026-11-30）

- 问题：静默期资讯按 item 323 累计到窗口结束再投，但**修复前**被 `quiet_hours` 跳过的事件只在 `subscription_skip` 里留了一行 `reason='quiet_hours'`，从没进过任何资讯批——agent 永远不知道昨晚发生了什么。
- 行为：静默窗口结束后**第一次**唤醒附一份摘要——时间范围（`min/max as_of`）+ 总条数 + 按 `severity` 升序（0=P0 先）、同档 `as_of` 正序的前 N 条「时间 + 标题（来源 #news_id）」，其余只给计数；段标题写明「历史，非实时」并提醒用 `news_get` 拉全文。N 由 `quiet_news_digest_max_items` 配（默认 10，0 = 只给计数）。
- 只附一次：认领时把**全部**待补行的 `digest_delivered_at` 置为认领时刻，第二次唤醒查不到待补行；静默窗口内（`quiet_until(now)` 非空）不认领——窗口没结束不给半份摘要。没有待补资讯时不写回执键，prompt 一个字不加（与改造前逐字节一致）。
- 分层：能力在 application（`ClaimQuietNewsDigest`），端口在 domain（`EventStorePort.claim_quiet_news_digest`），实现在 infrastructure（`SqlEventStore`，走部分索引 `ix_subscription_skip_quiet_pending`）；回执里是 **item 顶层字段** `quiet_news_digest`（照 `quote_snapshot`，**不进** `event_payload`——载荷会原样进 prompt）。listener 侧只新增 `WakeContext.quiet_news_digest` 与全量/续用两条渲染路径，协议之外没动。
- 迁移：`20261254_quiet_news_digest`（`subscription_skip.digest_delivered_at TIMESTAMPTZ NULL` + 部分索引 `WHERE reason='quiet_hours' AND digest_delivered_at IS NULL`），挂在 `20261253_index_catalog_seed` 之后。
- 用例：新增 `backend/tests/test_quiet_news_digest.py`（5 个）——无摘要时上下文逐字节一致；113 条 → 计数/前 10 条/时间范围/「历史非实时」标注；续用轮同样渲染；`max_items=0` 只给计数；一次性 PG16 真库：静默期（23:30）不认领且待补 115 条不变、窗口后（次日 10:00）摘要 113 条且 `severity` 升序取前 10、非资讯类型跳过行不进摘要、第二次唤醒返回 `None`。`tests/test_migrations.py` 的 head 断言同步到 `20261254_quiet_news_digest`。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；`alembic heads` 单头 `20261254_quiet_news_digest`、`alembic upgrade head` EXIT=0、`alembic check`「No new upgrade operations detected」EXIT=0；本机 PG16 全量 `pytest -q` → **3969 passed, 6 skipped**（首轮唯一失败是 head 断言，已同步）；`python scripts/check_docs.py` 0 error 0 warning、`python -m scripts.check_changelog_monotonic` EXIT=0。
- 文档：`docs/event-subscription-flow.md` 新增「静默期资讯摘要」小节（数据源 / 触发时机 / 只附一次 / 内容 / 上限 / 落地位置），`docs/data-model.md` 的 `subscription_skip` 补 `digest_delivered_at`。
- 剩余风险：① 路由层「把摘要挂到回执 item 上」这 3 行没有独立的路由级用例（需要一次性库 + 建 agent 的集成夹具），靠 application 层用例 + prompt 层用例覆盖两端；② 摘要只覆盖 `market.news_flash`，其它类型静默跳过的事件仍靠 `event_list`；③ 历史待补行一次性消化，若 agent 长期不唤醒，窗口时间范围会跨多个静默窗口（如实展示，不编造窗口边界）。

### ✅ 已落地：止住指数快照的未缓存上游扇出 + 源级熔断（2026-11-30）

- 现场：owner 通报东财按 IP 反爬封禁（11 时 10098 条 `Server disconnected`、12 时 8240、13 时 7602，10 点前每小时个位数），起点≈10:46 指数卡上线后；`push2his` 的 `kline/get`、`stock/get` 全被 reset，`ulist` 还活着。
- 诊断（假上游回放，一台浏览器顶栏 + 行情页各 10s 一拍，60 秒，`backend/probe_fanout.py` 跑完即删）：**owner 说的「每指数分别打 ulist」在当前代码不成立**——`EastmoneyAdapter.get_index_quotes` 早就 `secids` 逗号合批 + 10s 缓存，一次 `ulist.np/get` 取全 6 个；真凶是 `GetIndexSnapshot._live_index` 逐指数拉 `kline/get count=2`（6 指数 × 20s 缓存）、每次失败 ×3 重试、失败不缓存、腾讯 501 兜底仍逐指数打。上游正常 24 次/分；**上游全 reset 时 162 次/分**（kline/get 108 + ulist 18 + 腾讯 36），越试越像攻击。
- 改法（四层，职责不重叠）：
  1. **不再逐只拉 K 线**：`GetIndexSnapshot` 去掉 kline 依赖，改 `GetIndexSnapshot(repo_scope, live=...)`，盘中缺口用**一次批量 `ulist`** 补；live 行追加在库内那根之后，`change` 仍按库内前一根算、`change_pct` 优先用上游比例，`open` 取东财 `f17`（`IndexQuote.open`，带默认值放末尾）。`execute(*, now=None)` 供测试注入时点。
  2. **进程级合批缓存**：新增 `backend/app/marketdata/infrastructure/index_quotes.py` 的 `IndexQuoteCache`，键是**单个 secid**、`prefetch` 在任一次刷新时按整张指数目录（`index_catalog.all_indexes()`）补齐，所以顶栏要 6 个、行情页要 14 个共享同一份 10s 快照；`asyncio.Lock` 双检 single-flight；刷新失败时 `grace_seconds=120` 内继续返回旧报价（超期才退回日线）。容器注入 `EastmoneyAdapter.fetch_index_quotes`（**不读**适配器缓存，10s 策略只有一层主人），`ListIndexes` 与 `GetIndexSnapshot` 共用同一个 `index_quotes.get`。
  3. **源级熔断**：新增 `backend/app/marketdata/infrastructure/circuit.py`——`SourceCircuitBreaker` 按 **host** 计连续失败（`MARKETDATA_CIRCUIT_FAILURES=3` / `MARKETDATA_CIRCUIT_COOLDOWN=60`），冷却期内 `before_call` 抛 `SourceCoolingDown`（`httpx.ConnectError` 子类，现有降级链自动生效）、**一个字节都不发**，期满只放一个探针（失败立即重新冷却）；`CircuitBreakerTransport` 套在 `build_client` 的共享 client 上，所有适配器共用一份计数，`push2` 与 `push2his` 两个边缘不互相连坐；429 与**所有 5xx（含 501）**都算源不可用。`EastmoneyAdapter._get_json` 识别 `SourceCoolingDown` 立即 `break`（退避改到「上一次真发过」之后），冷却期不再空转重试。
  4. **腾讯日线主备 host**：`TENCENT_KLINE_HOSTS = (web.ifzq.gtimg.cn, proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get)`，主失败自动切备并粘住 `TENCENT_HOST_STICKY=600s`，到期回头探主；日志 `event=upstream.host_switched` / `host_failed`。
- 实测（同一假上游、同一轮询节奏）：上游正常 **24 → 6 次/分**（只剩一次 `ulist`）；上游全 reset（封禁现场）**162 次/分 → 3 次/60 秒**（3 次失败即熔断，其余 11 拍被拦，日志 `upstream.cooling_down source=eastmoney host=push2.eastmoney.com failures=3`）。
- 用例：新增 `backend/tests/test_upstream_guard.py`（10 passed）——顶栏+行情页同拍只打一次上游且按 prefetch 取全集、TTL 到期只重取一次、刷新失败宽限期内用旧值/超期丢弃、熔断按 host 隔离且冷却期拦截、期满单探针+探针失败重开、transport 对 501 记失败并短路、`_get_json` 冷却期不再发请求、腾讯主 host 501 切备并粘住、主备全挂抛「主备均不可用」、快照一次批量 6 个 secid 且 `open` 来自 `f17`；`tests/test_sync_source_ports.py` 的快照构造改新签名。
- 文档：`docs/data-source-adapter.md` 新增「§四之一 上游缓存与熔断」（三层防线表 / 事故根因 / 实测量 / 多进程注意）与两条排障行；本条目。
- 验证（真实退出码）：`ruff check app tests` / `ruff check scripts` → All checks passed，EXIT=0；一次性 PG16（WSL `initdb -A trust /tmp/dg_eelpout`，端口 55461，`alembic upgrade head` EXIT=0，`alembic heads` 单头 `20261253_index_catalog_seed`，`alembic check` No new upgrade operations）全量 `pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ **3954 passed, 36 skipped**（rebase 到 `9da7963` 后），EXIT=0；`python scripts/check_docs.py` 0 error 0 warning，EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 剩余风险：① 缓存与熔断计数都是进程内的，多 worker 部署时上游次数按 worker 数线性放大，需换 Redis 或单一采集进程供数；② `ulist` 只有东财一个源，它整段不可用时顶栏回落日线（无备用实时源）；③ 熔断阈值 3/60s 是经验值，封禁判据变化时要重估；④ 前端 10s 轮询未动，服务端缓存生效后如需再压仍需另评估。



### ✅ 已落地：静默时段资讯累计到窗口结束 + 盘中与行情批互斥（item 323/325，2026-11-30）

- 背景：`quiet_hours` 命中的事件在 `publish.py` 里直接 `skip(SKIP_QUIET_HOURS) + continue`——事件落库但既不叫醒也不累计，窗口结束后没人补投；同时开启实时行情的 agent 在盘中会被资讯批和 `market.minute` 批各叫一次。
- 累计规则：静默期资讯批的 `run_after` 取 `max(常规窗口到期, quiet_until(now))`，同一静默窗口共用一个 `due`，窗口结束一个 wake 带走全部成员（`append_to_news_batch` 复用滑动批）。`merge_pending=True` 时为静默路径额外接受 `run_after <= due` 的待领批——静默开始前那个窗口的资讯批还没被领走时直接并入，避免窗口结束投两次。非资讯事件静默行为不变（只落库、不叫醒），P0 不受静默与预算限制。
- 额度：静默累计跳过发布侧的当日唤醒笔数与 token 闸（日界线按自然日，今天耗尽的额度不能吞掉明早才投的资讯）；认领侧 token 硬闸照旧生效。
- 互斥投递（item 325）：`market.news_flash` 与 `market.minute` 是同一条资讯的两条通道，同一事件只有一条批次成员、一条回执。盘中且订阅了 `MARKET_FEED` 时资讯优先并入待领的行情唤醒（`attach_ready_market_event`），没有行情批时先建资讯批由行情 tick 并入；收盘后 / 行情时段外（`session_window` 为空）恢复独立资讯批，静默累计照旧。只订资讯的 agent 不受影响。
- 可观测：静默累计打 `reason=quiet_queued`（不进 `subscription_skip`，否则订阅历史会同时出现 `wake_id` 与 `skip_reason`），窗口结束与认领投递各打一条批次条数日志；`quiet_hours` 只表示静默丢弃。
- 用例：新增 `backend/tests/test_quiet_news_accumulation.py`（8 个，一次性 PG16 事务）覆盖——静默 3 条→一个 08:00 wake 带 3 条且静默期不可认领；`[0,0]` 恢复即时；静默×`coalesce_ms` 取较晚者且跨静默窗口并入；行情 agent 静默期资讯累计而行情只落库；静默结束同刻行情并入资讯批；盘中资讯并入行情唤醒（一个 wake 两类成员）；收盘后回到独立批；只订资讯保持独立批。
- 验证（真实退出码）：`ruff check app tests` EXIT=0、`ruff check scripts` EXIT=0；一次性 WSL PG16（`/tmp/vody_pg`，端口 55461，`alembic upgrade head` EXIT=0）全量 `pytest -q` → **3920 passed, 36 skipped**，EXIT=0；`python scripts/check_docs.py` 0 error 0 warning，EXIT=0；`python -m scripts.check_changelog_monotonic` EXIT=0。
- 文档：`docs/event-subscription-flow.md` 新增「静默时段的资讯累计」（due 表 + 额度/跳过表规则 + 跨窗口合并）与「实时行情开着时，资讯与行情同批」（四条切换规则），§4 表第 4 行补资讯例外，行情段落补互斥指针。
- 缺口：静默累计期间 `ClaimWakes` 在窗口结束前被触发仍按原逻辑顺延（已有覆盖）；79 条历史事件回补不在本片重放，由 owner 另定。

### ✅ 已落地：指数盘中实时扩到港股 / 外盘 / 期货外汇（四类市场各按自己的会话判定，2026-11-30）

- 问题：上一片 `1aa9f23` 的实时叠加只覆盖 A 股——`ListIndexes._needs_live` 里 `if defn.series != "index_kline": return False` 把港股、外盘、期货外汇整类挡在门外（注释理由「A 股休市表判不了它们会话」），于是 HSI/DJIA/N225/GDAXI/GC00Y/CN00Y/美元指数在盘中仍显示上一交易日收盘。
- 判定顺序（每次请求逐指数）：① 行未定格（`final=false`）或本地缺数 → 直接进 want-list（没有可信日线可回落）；② 行已定格 → A 股仍走交易日历（`next_trading_day` + `close_moment`），其余品种走**自己的会话窗口**（`index_catalog.is_session_open`）；③ want-list 非空 → 一次 `ulist.np` 批量取报价，逐只过两道采信闸：`quote.as_of > 日线 as_of`（日线那根收盘时刻；拦缓存/延迟/停更/节假日休市）**且** `session_trade_date(quote.as_of) >= session_trade_date(now)`（拦「上游冻结在上一会话收盘后几分钟」——它比日线新，但仍属于上一会话）；④ 采信 → `source="live"`、`final=false`、`stale=false`、`as_of=报价时间`、`trade_date` 按标的所在时区；⑤ 上游异常只 warning 整批回落日线，HTTP 仍 200。
- 会话表（`backend/app/marketdata/domain/index_catalog.py` 的 `MarketSession` + `_SESSION_SPECS`，`IndexDef.session` 按 `market` 缺省、N225/KS11/GDAXI/FTSE/TWII/XIN9 显式覆盖）：cn 上海 09:30–11:30 / 13:00–15:00；hk 香港 09:30–12:00 / 13:00–16:00；us 纽约 09:30–16:00（夏令北京 21:30–04:00、冬令 22:30–05:00，由 `ZoneInfo` 自动切，不写两套常量、不判月份）；jp 东京 09:00–11:30 / 12:30–15:00；kr 首尔 09:00–15:30；tw 台北 09:00–13:30；de 柏林 09:00–17:30；uk 伦敦 08:00–16:30；continuous 用「周一 05:00 – 周六 05:00」（`CONTINUOUS_OPEN_BIAS`）近似 24h。`close_at`（日线定格）与 `is_session_open`（要不要打上游）是两件事，新增 secid 两处都从目录派生。
- 跨日：`trade_date` 一律按标的时区取（`session_trade_date`）——北京周二 03:00 的 SPX 记纽约周一，北京 23:00 的 DJIA 记纽约周一，不再出现「今天 04:00 收的算昨天」；连续品种（期货/汇率）取北京日期，夜盘跨零点归新一天，与东财日线按交易日标注、`overseas_kline.us_date` 现有写法一致。
- 代码落点：`index_catalog.py` 新增 `MarketSession` / `_SESSION_SPECS` / `_DEFAULT_SESSION` / `CONTINUOUS_OPEN_BIAS` / `session_spec()` / `is_session_open()` / `session_trade_date()` 与 `IndexDef.session`（未知会话名抛 `InvalidArgument`）；`get_indexes.py` 的 `_needs_live` 按会话分叉、`_apply_quote(defn, item, quote, now)` 加两道采信闸、新增 `_is_newer_than_bar()` / `_parse_moment()`，gap/evidence 文案改成「按各市场自己的交易时段叠加东财实时报价」。
- 用例：新增 `backend/tests/test_index_sessions.py`（27 passed，四类会话窗口 / 夏令冬令边界 / 跨日 `trade_date` / 未知会话拒绝 / A50 午休仍交易）与 `backend/tests/test_index_live_overseas.py`（15 passed）——港股盘中 live / 收盘后日线、美股北京 23:00 live（`trade_date` 为纽约 11-30）、北京 08:00 回落上一交易日、北京周二 03:00 仍是纽约周一、夏令北京 22:00 live、`f124` 比日线旧 / 正好等于日线收盘 / 周末停更报价都不标 live（但仍会问一次上游）、期货周六凌晨 live 且周日晚上不打上游、日股午休不打上游、上游失败回落日线、`f124` 缺失的退化行为、路由对 `hk` 也返回 `source`/`as_of`；`test_index_live.py`（14 passed）的 `_quote` 补 `as_of` / `change_pct` 参数以便复用，并新增三条锁深市：`f13=0` 能解析出 `0.399001`、脏市场号 `"-"` 仍抛 `DataUnavailable`、cn 组 14 个盘中缺一不可（任一回落日线即失败）+ 走真实批量解析链路的深市 live 用例。
- 文档：`docs/design/market-indexes.md` 新增 §4.2.1（判定顺序 / 会话表 / 跨日 / `f124` 缺失的退化行为）并改写 §4.2 的 want-list 口径；`docs/api-reference.md` 的 `/market/indexes` 行同步。
- 同片附带修复（现场报障，2026-11-30 11:33 盘中）：`/market/indexes` 里只有沪市 `1.` 前缀指数是 `source=live`，深市 `0.` 前缀（sz 0.399001 / cyb 0.399006 / bj50 0.899050 / cyb50 0.399673 / sz100 0.399330 / zx100 0.399005）全部停在 11-27。只读核对东财 `ulist.np`：14 个 secid 一次批量请求上游 `total=14`、`rows=14`（不是前缀被拒、也不是字段缺失），差别在响应里的市场号——沪市 `f13=1`、中证A50 `f13=2`、**深市/北交 `f13=0`（整数）**。根因在 `parse_index_quote` 的 `market = str(data.get("f13") or "").strip()`：整数 `0` 是 falsy，`0 or ""` 得空串，于是抛 `DataUnavailable("指数报价缺 secid")`，`_fetch_index_quotes` 按设计跳过该行 → 深市整类拿不到 live。改成 `is None` 判空 + `market.isdigit()` 校验（顺手挡住停牌行的 `"-"`），上游字段一个没动。
- 会话归属修正：`100.XIN9` 富时中国A50 从 `cn` 改 `continuous`——它是期货合约，A 股午休（11:30–13:00）与 15:00 之后上游报价仍在走（实测 `f124` 就是 11:30:01），套 A 股窗口会在午休把盘中价丢掉；`close_at` 仍保留 `(0, 16:30)` 用于日线定格。
- 真实链路验证（只读，2026-11-30 11:35 北京，`ListIndexes` + 真适配器 + 假库）：cn 组 14 个**全部** `source=live` 且 `trade_date=2026-11-30`（修前只有 8 个）；hk 组 6 个全 live；global 组 N225/KS11/TWII/HSI live、DJIA/NDX/SPX/GDAXI/FTSE 回落日线（当时确实都不在盘）；futures_fx 组 7 个全 live（含 XIN9）。`get_index_quotes` 返回 14/14 个 secid（修前 8 个）。
- 验证（真实退出码）：`ruff check app tests` → 0；`ruff check scripts` → 0；一次性 WSL PG16 库（`initdb -A trust`，端口 55441，`alembic upgrade head` 到 `20261253_index_catalog_seed`）`pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ **3912 passed, 36 skipped, EXIT=0**；`python scripts/check_docs.py` → 0 error 0 warning；`python scripts/check_changelog_monotonic.py` → EXIT=0。
- 剩余风险：① 只有东财 `ulist.np` 一个源，它整段失败时整批回落日线（无备用源）；② 各市场节假日没有日历，靠 `f124` 采信闸兜（节假日期间上游停在上一收盘，报价不新 → 不标 live，但每次请求仍会打一次上游）；③ `f124` 缺失时退化为采集时刻 + 会话窗口（已写明是有意的，见 §4.2.1 退化行为）；④ 连续品种的 `trade_date` 取北京日期，与交易所「交易日」口径在夜盘跨零点后可能差一天（与 `overseas_kline.us_date` 现有写法一致，属历史债）。

### ✅ 已落地：上游故障不再烧唤醒重试额度（item 318，2026-11-30）

- 问题：2026-11-30 08:00–08:50 本机出口 IP 不在上游 API Key 白名单 → 403 → claude CLI 报 `Authentication required`；listener 把「根本没跑」当成「跑了没交回执」，16 个秒败 run（2736–2751，p50 7.4s）全记「缺少逐事件回执」，4 个新闻批各重试 4 次进 `dead`，79 条新闻事件无回执。
- 判据：`backend/app/agent/listener/daemon.py` 新增 `unexecuted_upstream_reason(result, streamed)`——`exit_code == 127`，或 `not ok and error_code in ("auth","crash") and not streamed and token_usage.total == 0` 视为本轮未执行；跑到一半才有产出/用量的失败仍算 agent 违约。
- listener 上报：未执行时回执轮与普通轮都按 `outcome=blocked` 收尾，summary 写「上游拒绝：<原因>；本轮未执行」，且**不传 `run_id`**（回执轮改传 `attempt_executed=false`）。`client.done` 新增 `attempt_executed`，仅在 `False` 时出现在 body 里（兼容旧假客户端/旧服务端）。
- 服务端：`backend/app/shared/events/api/routes.py` 的 `wake_done` 识别 `attempt_executed=false`，调新增的 `RequeueUnexecutedWake`（`backend/app/shared/events/application/wake.py`）——run 关成 `failed/blocked` 并记真实原因、`token_billed=0`（`TokenUsage(measured=True)`，不按未计量估 5 万），wake 回 `queued`、`attempts` 回退一次、`run_after=now+120s`（与 `CLAIM_LEASE_SECONDS` 同节奏）；未执行收尾带 `run_id` 直接 422。`FailWake` 的 reason 改为优先 `summary[:200]`，空才回落「缺少逐事件回执」。
- 降级：`backend/app/agent/listener/transport.py` 的 `ACP_FALLBACK_ERROR_CODES` 去掉 `auth`（adapter 与 CLI 共用凭据/上游，无条件降级只是把 7 秒错误演两遍）；`crash`/`protocol` 仍降级。
- 诊断：`backend/app/agent/listener/runner.py` 的 `resolve_command` 前后各一行 debug，`FileNotFoundError`/`WinError` 不再只落「命令不存在」——stderr 带命令与异常原文（含 `WinError N`）。
- 用例：`backend/tests/test_wake_untried.py`（一次性库，5 条）覆盖未执行→wake 回队 `attempts` 回 0、120s 后可再认领且新 run、未执行带 run_id 422、真跑缺回执仍耗额度且原因带原话、原因截 200 字、空 summary 回落；`backend/tests/test_listener.py` 新增判据纯函数 6 档 + auth/127 两条 daemon 收尾 + 「缺回执仍带 run_id」回归；`backend/tests/test_transport_conformance.py` 断言集合改为 `{"crash","protocol"}` 并新增 auth 不降级用例。
- 文档：`docs/agent-wake-flow.md` 新增 §1.10「上游故障 ≠ agent 违约」（状态图分支不写进 §1.4，技能包摘录已顶到 10KB 预算）；`docs/agent-listener.md` §13.8 交叉引用。
- 验证（真实退出码）：`ruff check app tests` 0；`ruff check scripts` 0；一次性 WSL PG16 库 `arena_untried_1130`（owner `ashare_arena_app`，`alembic upgrade head`）全量 `pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`，rebase 到 `c5a4e73` 后重跑）→ **3935 passed, 36 skipped**，EXIT=0；`python scripts/check_docs.py` 0 error 0 warning；`python -m scripts.check_changelog_monotonic` EXIT=0（308 段，新增 1 段）。
- 风险：判据靠「零输出 + 零 token + auth/crash」识别未执行，CLI 若把「二进制损坏」报成 auth 会被当成未执行——代价是多等 120 秒回队列，不丢事件；本轮未重放那 79 条历史事件（产品决定另开）。

### ✅ 已落地：对话流式气泡补「第 N 轮」（2026-11-30）

- 背景：`eee51c9` 已给 `/chat/active-turn` 的 fact 补上 `turn_index`（1 起算，失败/超时轮也占号），但前端上一片只能显示「agent 正在处理（已跑 X）」，用户看不出这是本对话的第几轮。
- 改法：`frontend/src/lib/chat-turn-status.ts` 新增 `turnOrdinal`——`turn_index` 为正整数时把「第 N 轮」拼进已认领状态行，轮次与耗时按「，」拼在全角括号内（「agent 正在处理（第 3 轮，已跑 12 秒）」）；静默满 60 秒的「无新输出，可能卡住」与「正在中断…」共用同一 label，同样带轮次。`turn_index` 缺失、`null`、0 / 负数 / 小数时整段退化为不带轮次，不会出现「第 undefined 轮」；时长仍走 `lib/time.ts` 的 `formatDurationSeconds`。
- 用例：`frontend/src/lib/chat-turn-status.test.ts` 覆盖 `turn_index=1`、`7`、缺字段、非正整数四档，以及静默 60 秒与用户中断两支；`frontend/src/lib/chat-turn-status-render.test.ts` 用真实 `StreamingBubble` SSR 断言渲染出「第 7 轮」，缺字段时整段不含「第」。
- 验证（真实退出码）：`npm ci` EXIT=0；`npm run typecheck`、`npm run lint`、`npm run lint:ui`、`npm run build`、`npm test` 均 EXIT=0（255 passed / 0 failed）；`python scripts/check_docs.py` 0 error 0 warning，EXIT=0。
- 文档：`docs/chat-ui.md` §7「轮次序号」行补前端文案格式与「缺失/非法值退化」口径。

### ✅ 已落地：`/chat/active-turn` 补轮次序号（item 316，2026-11-30）

- 背景：上一片前端改造让流式气泡按「是否命中 `/chat/active-turn` 同 batch」显示未认领 / 处理中（已跑 Xs）/ 静默 60s 可能卡住，但接口没有轮次序号，只能显示耗时，无法显示「第 N 轮」。
- 字段：`ActiveTurn.turn_index`（`backend/app/agent/domain/models.py`），语义是「该 agent 在**当前对话**里的第几轮」，1 起算；`GET /api/v1/chat/active-turn` 的 `data.fact` 原样透出，没有在跑的轮时为 `null`（`batch_id` 等其余字段口径不变）。
- 口径：同一 `agent_id`、同一对话内**本轮 run 之前已有的 `run_record` 行数 + 1**（`id < 当前 run.id`）。对话按 run 的 `room_id` 分域：DM / 自主唤醒数 `room_id IS NULL`，群聊轮数同一 `room_id`。失败 / 超时（含被用户中断）的轮同样有一行 run，**照算一轮**——用户看得到那一轮，序号不倒退、不跳号。
- SQL：`_turn_count_stmt` 一条 `select count(*)`（`backend/app/agent/infrastructure/sql_repository.py`），`agent_id =` 走 `ix_run_record_agent_started`、群聊走 `ix_run_record_room_started` 先把范围收窄到一个 agent / 房间，`id <` 与 `room_id` 在行内过滤；不拉历史 run 回 Python、不扫全表（前端高频轮询）。
- 用例：`backend/tests/test_active_turn.py` 锁用例透出与 SQL 形状（DM 有 `room_id IS NULL`、群聊只有 `room_id =`）；`backend/tests/test_active_turn_index_db.py` 真库覆盖第一轮=1、完成+失败+超时后=5、群聊按房间计数、无在跑轮时 `turn_index=null`。
- 验证（真实退出码）：`ruff check app tests` / `ruff check scripts` 0；一次性 WSL PG16 库 `ashare_arena_test_turnidx`（owner `ashare_arena_app`）`alembic upgrade head` 后全量 `pytest -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ **3861 passed, 36 skipped**，EXIT=0；`python scripts/check_docs.py` 0 error 0 warning；`python -m scripts.check_changelog_monotonic` EXIT=0；前端 `npm run typecheck` EXIT=0（只加类型字段，未改 UI）。
- 文档：`docs/api-reference.md` 的 `/chat/active-turn` 行、`docs/chat-ui.md` §7「轮次序号」行。
- 缺口：前端气泡还没把 `turn_index` 画进「第 N 轮」文案（本片只补后端与类型），留给前端下一片。

### ✅ 已落地：人类消息高优旁路（`human.directive` 不再被行情批饿住，2026-11-30）

- 问题：人在前端发消息后常「等待 agent 认领」好几分钟，排在后面的行情/定时批先跑完。人发消息的时延直接等于当前 run 的剩余墙钟时间。
- 根因：`wake_queue.priority` 有两套相反的刻度被混用——`wake_policy.priority` 是 P 级（0 最急），入队写 `min(policy.priority, event.severity)`（P0→0 最小），而 `claim_wakes` 按 `priority` **升序**取，于是 P0 反而排最后；`human.directive` 也没有任何抬权，与 P2 行情批同档靠 `created_at` 排队。
- 队列刻度收口：新增 `backend/app/shared/events/domain/priority.py` 的 `wake_priority(policy_priority, severity) = clamp(2 - min(policy.priority, severity), 0, 2)` 与 `MAX_WAKE_PRIORITY = 2`、`HUMAN_DIRECTIVE`。`wake_policy.priority` 的 P 级语义**不动**（订阅页/`prompt.py` 仍按 P0/P1/P2 展示），只改入队时的换算；`human.directive` 入队固定 `priority=2`，不经 policy/severity。
- 认领排序：`SqlEventStore.claim_wakes` 改 `order_by(urgent.desc(), WakeQueue.priority.desc(), WakeQueue.created_at, WakeQueue.id)`，`ix_wake_queue_status_run_after (status, priority, run_after)` 仍能被命中（无新迁移）。`attach_ready_market_event` 与 `batch_delivery` 的资讯批候选合并从 `min` 改 `max`（抬上去的档位不会被后来的低档事件降回来），候选排序同步改降序；`list_wakes_for_events` 展示也改降序，与认领顺序一致。
- 入队即唤醒：新增 `backend/app/shared/events/application/wake_signal.py`（进程内广播，每次 `wait` 现建 future，规避 `asyncio.Event` 在 3.12 上绑死首个 loop）；`human.directive` 入队成功后 `notify_wake_queued()`，`stream_events` 的 `await asyncio.sleep(SSE_TICK_SECONDS)` 换成 `await wait_wake_queued(SSE_TICK_SECONDS)`——有人类消息落队立刻 peek 推送，不等 2 秒轮询。
- 忙碌场景的实际行为：`busy`（本 Agent 有 claimed/running 项）只挡资讯批次（`or_(~news, ~busy)`），所以**当前 run 结束后下一个认领的一定是人类消息**；人类消息仍不会插进正在跑的那一轮——「对话与后台真并发」留给 `docs/design/agent-concurrency.md` 阶段 2（TaskGroup + `max_concurrent_runs`），本片是它的止血片。
- 用例：新增 `backend/tests/test_wake_priority.py`（15 passed）——`wake_priority` 换算边界（含负数/越界夹取）、`human.directive` 入队最高档、抬权不依赖目录 severity、合并保档；真库认领排序（2→1→0 逐条认领）、severity 0 快车道仍最前、同档 FIFO、**有 running 行情批时人类消息仍被先认领**（`RETURNING` 无序，故按 `limit=1` 一条条断言）。既有用例同步换算口径：`test_event_hub.py`（P0→2）、`test_admin_events.py`（重放/手动发布→1/2，假 `update_wake` 加 `priority` 形参）、`test_identity_agent_events.py`（config_changed→0）、`test_prompt_subscriptions.py`（2-min）。
- 验证（真实退出码）：`ruff check app tests` → 0；`ruff check scripts` → 0；一次性 WSL PG16 库 `ashare_arena_test`（`initdb -A trust`，端口 55441）`alembic upgrade head` 后 `pytest -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ 见下方门禁记录；`alembic check` → EXIT=0（无新迁移）；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 文档：`docs/agent-wake-flow.md` §1.2/§1.3（通知/并发/忙碌时/入队优先级）、`docs/event-catalog.md`（去重与级别）、`docs/event-subscription-flow.md`（`priority` 行）、`docs/data-model.md`（`wake_queue.priority` / `wake_policy.priority` 两列语义分开写）、`docs/design/agent-concurrency.md`（方向 B 已落地与遗留风险）。
- 剩余风险：① 后台唤醒可能被连续的人类消息饿死（没有防饿死配额）；② 单轮 run 的最坏等待仍等于一轮 run 的墙钟时长（`run_timeout_seconds`）；③ 「入队即唤醒」是进程内信号，多进程部署退化为 2 秒轮询（与改造前等价）；④ 人类消息仍串行在同一个 listener 上，真并发需阶段 2。

### ✅ 已落地：非对话轮软超时 300s（先礼后兵，2026-11-30）

- 问题：PR #144 把「对话轮 240s 硬超时」拆掉、统一成平台 `run_timeout_seconds` 后，**非对话轮（行情批 / 定时批 / 规则轮）没有任何上限**——一个卡住的长轮会把单轮串行的队列饿死，人类消息只能干等。硬超时（6h 档）是「防丢收尾」的兜底，不是「防饿死」。
- 软超时（`runner.py`）：新增 `DEFAULT_SOFT_TIMEOUT_SECONDS=300.0` 与 `SOFT_WRAPUP_GRACE_SECONDS=10.0`；`run_cli_streaming` / `run_acp_streaming` 各加一个 `soft_timeout` 参数和一个 `watch_soft_timeout` 协程。到点**先礼**（CLI `terminate()` / ACP `notify("session/cancel")`）、给 10s 宽限；**软成功** → `RunResult(soft_timed_out=True, timed_out=False)`（进程正常退出，`ok=False`）；**软收尾失败**（10s 内不响应）→ `soft_wrapup_failed=True` 且 `timed_out=True`，**回落既有硬超时路径**（`_kill_tree` 整棵进程树 + 断点续跑 + partial），不叠第二套逻辑。
- 软/硬分界（`daemon.py`）：`_run_session` 里 `origin` 以 `human` 开头的轮次 `soft_timeout=None`（对话轮不受影响）；非对话轮取 `ListenerConfig.non_chat_soft_timeout`，且**必须严格小于硬超时**，配反了就关掉并 warning（别静默失效）。`TurnRequest` / `CliTransport` / `AcpTransport` 透传 `soft_timeout`。软收尾成功 → `outcome=partial`、摘要「本轮软超时（300s）…已完成的部分已落库，未完成的可续跑」、**不续跑**；软收尾失败 → 走原来的「跑到 <run_timeout>s 超时」硬超时文案 + 续跑。
- 可观测：软超时打一行 `turn.soft_timeout 收尾 session=… run=… origin=… elapsed=…s soft=…s wrapup=成功|失败→硬杀`；硬超时仍是 `CLI 超时（…）：…终止，不再续跑`。投递审计（`/wakes/delivery`）的 `outcome` 只有 `completed/failed/timeout/cancelled/token_cutoff` 几档，软/硬都记 `timeout`（避免改服务端 `Literal`），细分靠上面的日志与 `run_record.summary`。
- 配置：`--non-chat-soft-timeout`（`__main__.py`）> `ARENA_NON_CHAT_SOFT_TIMEOUT` > 默认 300；`0` = 关闭；负数按 0；非数字 `SystemExit`。
- 用例：`tests/test_listener.py` 三条（非 chat 轮软超时 → 收尾 + `partial`；human 轮不带软超时、正常 `acted`；软收尾失败回落硬超时 → `partial` + 硬超时文案）+ `tests/test_listener_run_profile.py` 一条（writer 路径：软收尾成功的正文按 `done(partial=True, timed_out=True, checkpoint=True)` 落库，**不能**掉进 `error` 分支被整段丢弃）+ `tests/test_listener_usage.py` 一条真进程（1s 软超时、30s 硬超时，1.16s 收尾，`soft_timed_out=True` / `timed_out=False`）+ `tests/test_acp_transport.py` 一条真 ACP fake adapter（`session/cancel` 收尾，`cancelled=False`）。`test_listener.py` / `test_prompt_rebuild_key.py` 的 12 个显式 fake 签名补 `soft_timeout=None`。
- 验证（真实退出码）：`ruff check app tests` → EXIT=0；`ruff check scripts` → EXIT=0；一次性 WSL PG16（`ashare_arena_uuid_v1`，`alembic current` 已在 head `20261253_index_catalog_seed`）全量 `pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ **3895 passed, 3 skipped，EXIT=0**；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 剩余风险：软超时依赖 CLI 响应 `terminate`（POSIX=SIGTERM / Windows=TerminateProcess）；若 CLI 忽略 SIGTERM 且 10s 内不退，会多等 10s 再硬杀（可接受的「先礼后兵」代价）。ACP 软收尾走 `session/cancel`，adapter 不回包时同样 10s 后硬杀。首轮全量 pytest 曾出现 `test_agent_delete_db.py::test_delete_blocked_by_position[bound]` 一次 FK residue 失败（共享库残留，单跑与次轮全量均通过），与本改动无关。

### ✅ 已落地：listener 被停止/超时时不丢回复（partial 落库 + 重启窗口语义，2026-11-30）

- 现象：11-30 10:13 两条人类对话轮开跑后 listener 被重启，消息侧既没有回复也没有 partial 徽标；PR #149 的前端 partial marker 是好的，缺的是后端「被停止」路径根本不落终态。
- 根因：`Listener.stop()` 只置 `_stop`/`_wake_signal`，不碰正在跑的 CLI；`_main_loop` 要等当前 `_run_session` 返回才退出，而 CLI 可能要跑满档位上限。系统等不及就整棵树 `kill`，`streamed` 里已产出的正文随进程消失——它只到过事件流，没有 `done` 就物化不成消息。窗口期（`SIGTERM`/`SIGINT`/`Ctrl+C`/关闭控制台）与硬杀（`kill -9`/`Stop-Process`）要分开处理。
- 优雅停止：`cancel_requested`（`daemon.py`）改成 stop-aware（`_stop` 置位即返回 true，否则才问平台 cancel），runner 1s 内杀 CLI 进程树；`run_cli_streaming` 补 `except asyncio.CancelledError` 先 `_kill_tree` 再 `raise`（否则任务被取消时子进程留孤儿）；`_run_session` 在取消路径上调 `_finalize_stopped_turn`，把 `streamed` 按 `done(partial=True, stopped=True)` 落库；正常返回但 `result.cancelled and stop_requested` 走同一语义（`writer.done(text, partial=True, stopped=True)`）。**没有正文时不写空 partial**（空 `done` 会让 `turn_state.finished=true`、把重投挡掉），落 `error`「listener 停止（本轮还没有产出）」；用户主动取消仍走原 `error(cancelled=True)`，两者靠 `stop_requested` 区分。断点只在超时时写，停止不写（这一轮已收尾、不再续跑）。
- 未回执终态不重跑：`Outbox.has_terminal(batch_id)` 在认领时先查本地 `outbox.db` 有没有该 batch 的 `done`/`error`——有就先 `flush_once()` 补发再按「已有终态」ack `blocked` 返回，避免进程崩在「终态入队」与「补发」之间时白烧一轮（且同 batch 只物化第一条回复，重跑改不了正文）。`run()` 的 finally 在退出前再 flush 一次（5s 上限，失败不影响退出）。幂等两层不变：`conversation_event (batch_id, source_event_id)` 唯一、`chat_message (agent_id, batch_id)` 唯一且不更新内容。
- 消息标 partial：`_interruption_marks` 补 `stopped`，`meta` 里 `partial`/`timed_out`/`stopped` 一并可由 `/chat/messages` 带出（`GetActiveTurn` 只看 `run_record.state=running`，无需改）；前端 `partial-message-marker` 已按 `meta.partial` 渲染。
- 用例（新增 6 条，`backend/tests/`）：`test_listener_stop_persists_partial_output`（stop 置位 → `done` 带正文/`partial`/`stopped`，ack `partial`）、`test_listener_stop_without_output_reports_error_not_empty_partial`（空轮无 `done`、只有 `error(stopped)`）、`test_user_cancel_still_reports_cancelled_error`（用户取消仍是 `cancelled` error）、`test_cancelled_task_finalises_produced_text_as_partial`（`task.cancel()` 路径仍落 partial）、`test_pending_outbox_terminal_blocks_rerun`（outbox 预置终态 → 不跑 CLI、补发后 ack `blocked`、outbox 清空）、`test_cancelled_run_cli_kills_child_process`（取消后子进程被 `_kill_tree` 干掉，marker 文件不出现）；`test_turn_stream.py` 补 `stopped` → `meta.stopped`。
- 验证（真实退出码）：`ruff check app tests` → 0；`ruff check scripts` → 0；一次性 WSL PG16 库 `arena_pt_110831`（owner `ashare_arena_app`）`alembic upgrade head` 到 `20261253_index_catalog_seed` 后 `pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ **3833 passed, 36 skipped, 20 warnings，EXIT=0**；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 文档：`docs/agent-wake-flow.md` 新增 §1.4.1「进程被停止 / 崩溃时，这一轮留下什么（重启窗口的语义）」——正常/超时/优雅停止/`kill -9` 四种结局的语义矩阵、为什么不能用 error 收尾、空轮为什么不写空 partial、`kill -9` 后 90s 心跳过期重投（5/30/120s，第 4 次 `dead`）与人工轮同 batch 重跑规则；`docs/agent-listener.md` §8 加一条指向该节。
- 剩余风险：`kill -9`/断电没有收尾，重投 4 次全进死信时消息侧仍为空（只能在管理端死信重投）；旧链路（无 turn 事件、`writer is None`）只在 `_finalize_stopped_turn` 里早退，停止时不补 `finish_message`（现网人工轮都走 batch 链路）；ACP 事件回执链路的停收回执以服务端 `public_summary` 为准，本地不拼正文。

### ✅ 已落地：对话流式气泡按认领事实显示三态（2026-11-30）

- 根因：`StreamingBubble` 只读取 turn 事件里的 `progress`，旧的「已投递，等待 agent 认领」回执可能在 agent 已运行后继续显示；「可能卡住」又只按本地事件静默计时，没有先确认 `/chat/active-turn` 的同 batch 运行事实。
- 修法：`useAgentChat` 把 `/chat/active-turn` fact 传入原有 `StreamingBubble`；同 batch 未命中保持「等待 agent 认领」，命中且 60 秒内仍有事件显示「agent 正在处理（已跑 X）」并以 active-turn 的 `started_at` 计时，命中且事件静默满 60 秒才追加「无新输出，可能卡住」。时长解析与中文格式化统一收口到 `lib/time.ts`，秒级刷新沿用流式气泡现有定时器。
- 用例：`frontend/src/lib/chat-turn-status.test.ts` 覆盖未认领、已认领且事件流在动、已认领且静默满 60 秒三态，并锁住旧 ack 不得覆盖已认领事实。
- 接口缺口：`/chat/active-turn` 目前没有轮次序号字段，所以前端只能显示耗时，不能可靠显示「第 N 轮」；没有从 `session_id` 或 batch 名猜序号。
- 验证（真实退出码）：`npm run typecheck`、`npm run lint`、`npm run lint:ui`、`npm run build`、`npm test` 均 EXIT=0（231 passed / 0 failed）；`check-wire-names.py` 0 新增，`check_docs.py` 0 error / 0 warning，`arena-verify verify.sh` EXIT=0。Vite 浏览器冒烟正常跳转登录页且控制台 0 错误；无本地登录态，三态可视内容由真实 `StreamingBubble` SSR 用例覆盖。
### ✅ 已落地：agent 设置抽屉补回「运行预算」+ 新增「主动 web 访问」只读行（2026-11-30）

- 问题（owner 报缺项）：agent 详情页齿轮抽屉里看不到运行预算（每日唤醒上限 / 每日 token 上限 / 静默时段 / 合并窗口），也没有 web 访问状态。**预算是回归**：`48ed504`（#123「agent 详情页只读工具 tab + 设置抽屉精简」，2026-11-28）把 `<AgentSubscriptionPanel>` 整块从抽屉里摘掉（面板组件至今零引用成了孤儿），订阅页只剩 `DailyWakeLimit` 一个「次/天」输入，token 上限与静默时段在详情页任何地方都改不了。**web 访问是从未落地**：全仓 `git log -S` 查不到用户端任何 web 开关，出网闸一直是全局配置。
- 前端（设置抽屉现有区块，顺序即渲染顺序）：启停用 / 执行设置（改名字与角色、自动执行、每日自主下单、会话复用、**主动 web 访问**、账户级配置移交通知）/ 接入 / 换引擎 / 管理账户绑定 / **运行预算** / 危险操作↓
- 运行预算（可显示可编辑可保存）：`components/agents/agent-wake-budget.tsx` 四字段与 `wake_policy.budget` 一一对应——`max_wakes_per_day`（次/天，没配时回显服务端 `effective_max_wakes_per_day` 实际生效值）、`max_tokens_per_day`（token/天，留空即回落平台默认）、`quiet_hours`（两个 0–23 整点，清空 = 不限）、`coalesce_ms`（毫秒）。改动 diff 走新纯函数 `lib/agent-budget.ts` 的 `diffBudget`：只提交改过的键，清空发显式 `null` 表示「删键回落默认」而不是改成 0；非法值就地报错并禁用保存。`budget` 里其它键（`cooldown_seconds_by_type` / `market_feed`）由后端原样保留，不动。
- web 访问（只读，故意不做开关）：`components/agents/agent-web-access.tsx` 显示开/关/未知 + 一句「由管理员在配置中心统一调整」。出网是 `agent.allow_web`（`app/agent/domain/web_gate.py`，全局、默认关）——全局的部署/安全边界而不是角色能力，用户端没有写接口，给个点了不生效的开关比没有更糟。`GET /my/agents/{id}` 新增 `allow_web` 字段（复用 `is_web_allowed`，与 `/agent/me` 同一判定）。
- 后端：`UpdateAgentSubscription.update_budget(agent_id, changes, by)`（`app/shared/events/application/subscription.py`）做部分更新——只并传了的键、`None` 删除该键、无策略行时按 P0 安全底线建行；`PATCH /my/agents/{id}/subscription/budget` 从只认 `max_wakes_per_day` 放开到四个键（`extra="forbid"`，空体 422 `agent.subscription_invalid`），`update_daily_limit` 改为它的一行委托，旧调用方语义不变。
- 用例：`backend/tests/test_agent_subscription.py` +4（合并只改传的键且保留未知键 / `None` 删键 / 无策略行建行 / 四组非法值不落库）；`backend/tests/test_web_gate_db.py` +1（`GET /my/agents/{id}` 的 `allow_web` 随全局配置 false/true 变化，配 owner 作用域的 `AsyncClient` 夹具）；前端 `lib/agent-budget.test.ts`（6）、`lib/agent-wake-budget-render.test.ts`（4：回显、没改不发请求、空态不画 0、PATCH 只带 diff 出的键）、`lib/agent-wake-budget-states.test.ts`（2：骨架、ErrorState）、`lib/agent-web-access-render.test.ts`（4：开/关/未知、整行无 `<button|<input|role="switch"`）、`lib/agent-settings-sheet-wiring.test.ts`（2：SSR 整个抽屉断言两块真的挂上了、状态跟 `agent.allow_web` 走——这次回归就是组件没坏但被从抽屉摘掉，单测组件挡不住）。
- 验证（真实退出码）：`ruff check app tests` → 0；`pytest tests/test_agent_subscription.py tests/test_web_gate_db.py tests/test_subscription_delivery_history.py -q` → **54 passed, EXIT=0**（复用 `backend/.env` 指向的库，未另起一次性库）；前端 `npm ci` / `npm run typecheck` / `npm run lint` / `npm run lint:ui` / `npm run build` / `npm test` → **全部 EXIT=0**，`npm test` **249 passed / 0 failed**（新增 18 条）；`python scripts/check_docs.py` → 0 error 0 warning，EXIT=0；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 文档：`docs/api-reference.md` 的 `PATCH .../subscription/budget` 行改写为部分更新口径、`GET /my/agents/{id}` 行补 `allow_web`。
- 剩余风险：`npm test` 里「保存」断言的是 mutation 层发出的请求（仓库没有 DOM 测试基建，SSR 里点不动输入框），未做浏览器里逐字段点选验证；`quiet_hours` 两个整点相等时后端按「不静默」处理，前端没有额外提示，用户填 `[8, 8]` 会以为静默了其实没有；`allow_web` 只验到接口层（真库用例覆盖 false/true 两种取值），未在跑起来的前端页面里肉眼确认过徽章。

### ✅ 已落地：对话流式气泡按认领事实显示三态（2026-11-30）

### ✅ 已落地：行情页指数盘中实时叠加（`/market/indexes` 实时层，2026-11-30）

- 问题：`/market/indexes` 只读 `index_kline` 快照，国内大盘指数在盘中停在上一交易日（周一停在 11-27）；顶栏走 `get_quotes` 另一条通道所以是实时，同一页面两套时点。
- 实时层：`EastmoneyAdapter.get_index_quotes(secids)` 一次 `ulist.np/get` 批量取 `f2,f3,f4,f6,f12,f13,f14,f15,f16,f17,f18,f124`，`secid` 由 `f13.f12` 还原，`f3/100` 还原涨跌幅，无现价（停牌）跳过该行、不当 0；解析结果按请求集合进进程内 `TTLCache`，**独立 10s TTL**（`INDEX_QUOTE_TTL`，与前端 10s 轮询同频，不动全局 `quote_ttl=20s`）。新增 `IndexQuote` 领域模型（secid/code/name/price/change_pct/prev_close/high/low/amount/as_of/ingested_at）。`ListIndexes` 注入 `live`，`_overlay_live` 只覆盖 `price/change/change_pct/prev_close`（及净价 high/low）并标 `source="live"`、`final=false`、`as_of=报价时间`；上游异常只 `warning` 回落日线，HTTP 仍 200。
- want-list（本次踩坑点）：① 行未定格（`final=false`，含当日半截日线/自有指数）或本地缺数 → 必打；② 行已定格 → 仅当「下一交易会话存在、日期 ≤ 今天且该会话尚未收盘」才打，交易日历用 `is_trading_day()` + `holidays.json` 的 `next_trading_day()`。**不能用「全 final 就整组跳过」**：上周五的行在周一盘中仍 `final=true`，137 上 v1 因此周一全天定格 11-27；周五收盘后/周末/节假日 want 为空，一次上游都不打。外盘/港股/期货不走第 ② 段（本地休市表只排 A 股，硬套会把上周五收盘标成 live），半截日线仍走 ① 段。
- MCP/agent feed 同源：`market_feed.py` 的 `indexes` 模块改读同一个 `ListIndexes` 快照（本地日线 + 东财盘中实时），不再单独走腾讯 `index_quotes`；模块只保留 `key/name/price/change_pct/as_of/source/final`，覆盖不足 6 个写 `gap=指数报价覆盖 N/6`，`source="本地日线 + 东财盘中实时"`。
- 用例：新增 `backend/tests/test_index_live.py`（11 passed）覆盖周一盘中「上周五已 final」回归、周末/收盘后/节假日上游 0 调用、未定格必打、上游抛错回落、停牌行跳过、字段与 `f3/100` 解析、10s 缓存、路由失败仍 200；`test_market_feed.py` 新增同源用例（腾讯路径断言不被调用）。
- 验证（真实退出码）：`ruff check app tests` → 0；`ruff check scripts` → 0；一次性 WSL PG16 库 `ashare_arena_test_live`（owner `ashare_arena_app`）`alembic upgrade head` 后 `pytest -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）→ **3826 passed, 36 skipped，EXIT=0**；`alembic check` → EXIT=0（无新迁移）；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 文档：`docs/api-reference.md` 的 `/market/indexes` 行补实时叠加与 want-list 口径；`docs/design/market-indexes.md` §4.2 把原设想的 `live=true` 查询参数改为「自动 want-list」（实际实现不新增参数）。
- 剩余风险：实时报价依赖东财 `ulist.np` 可用性（失败即回落日线，页面会看到 `source=db`）；`source="live"` 时 `open` 仍是日线值，前端若展示开盘价需另取；全量 pytest 的 skipped 是需要外网/环境数据的用例，未覆盖。

### ✅ 已落地：并发阶段 1 —— 记忆读写加锁 + 多 run 状态底座（`docs/design/agent-concurrency.md` 阶段 1，item 309，2026-11-30）

- 目标：只换地基、不改并发行为——默认上限 1，跑起来与改造前严格等价；阶段 2 的 TaskGroup 才有地方落。
- 记忆锁：`Listener._memory_lock`（`asyncio.Lock`，`daemon.py:534`）整段包住 `_memory_index`（`daemon.py:872-891`）与 `_flush_memory`（`daemon.py:893-910`）。锁范围覆盖「读 `.arena-meta.json` → 网络下发/逐文件上传 → 写回 meta」整条读-改-写链，不只是写一次；`_memory_index` 里的 `build_memory_index` 也留在锁内，避免读到另一轮上传的中间态。根因：`upload_to_server` 在 `load_meta` 与 `save_meta` 之间 `await client.upload_memory_file`（`memory_files.py:369/394/425`），两轮各读到同一版本再各写回，后写覆盖先写；`_write_atomic` 的 `os.replace` 只防写半截，不防丢版本。
- 多 run 状态底座：`_active_runs: dict[int, float]` / `_active_tokens: dict[int, int]` 保持按 `run_id` 键控，登记/摘除收口到 `Listener._begin_run`（`daemon.py:837`）/ `_end_run`（`daemon.py:854`）；`_busy` 从单 bool 改成只读 property `bool(self._active_runs)`（`daemon.py:734`），自更新闸语义不变。并发上限配置项 `ListenerConfig.max_concurrent_runs: int = 1`（`daemon.py:295`，env `ARENA_MAX_CONCURRENT_RUNS`，CLI `--max-concurrent-runs`，`__main__.py:201` 收敛下限 1）；阶段 1 的 `_drain` 仍固定 `claim(limit=1)` 逐条 await，超限只 warning 不拦（已认领的 run 没心跳会被判死重投，比多跑一轮更糟）。
- 不改：`claim(limit=1)` 批大小、ACP session 键、回复路由、`wake_done` 语义；无迁移、无新表。
- 用例（`backend/tests/test_listener_concurrency.py`，7 passed）：①`test_memory_lock_keeps_updates_from_both_turns`——上传卡在网络等待时并发下发，两轮的 `memory/a.md` 与 `SOUL.md` 版本记录都保留；对照 `test_memory_race_reproduces_without_lock` 把锁换成空壳，同一时序下 `SOUL.md` 被旧 meta 覆盖（旧代码丢更新的实证）。②`test_default_limit_one_keeps_drain_serial`——默认上限 1 时 `peak == 1`、`_active_runs` 永远只有当前 run、claim 序列 `[1,1,1,1]`；`test_limit_is_clamped_to_at_least_one` 覆盖 0/负数收敛。③`test_limit_above_one_holds_multiple_runs`——上限 2 时容器同时持有 run 11/22，`_heartbeat_args()` 报 `([11, 22], {11: 120, 22: 340})`，逐个摘除互不影响；`test_max_concurrent_runs_from_env_and_cli` / `test_max_concurrent_runs_rejects_non_integer` 覆盖配置接线。
- 验证（真实退出码）：`ruff check app tests` → 0；`ruff check scripts` → 0；一次性 WSL PG16（`/tmp/arena_phase1_pg`，`initdb --locale=C -E UTF8`，端口 **55441**）`alembic upgrade head` 后 `pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1`）→ **3798 passed, 39 skipped**，EXIT=0；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 文档：`docs/design/agent-concurrency.md` 阶段 1 补「已落地」状态；阶段 2 的 `max_concurrent_runs` 说明改为「阶段 1 已接入配置与状态底座」。

### ✅ 已落地：行情页全量指数后端（目录收敛 + 读接口，item 310，2026-11-30）

- A0 目录收敛：新增 `backend/app/marketdata/domain/index_catalog.py`（35 个标的：国内 14 + 外盘 21；`IndexDef` 带 key/显示名/分组/secid/币种/收盘判定/是否连续合约/是否进旧快照），替换 `INDEX_SECIDS`、`DEFAULT_INDEXES`（`sync_runner.py` 与 `scheduler.py` 两处）、`INDEX_LABELS`、`OVERSEAS_SECIDS`、`OVERSEAS_LABELS` 六处硬编码；`index_meta` 补迁移 `20261253_index_catalog_seed`（静态 14 行，`ON CONFLICT` 幂等），并让 `SyncIndexKline` 同步时顺带 upsert 元数据（`index_meta` 是 `index_kline` 的父表，数据健康按它算覆盖）。
- A1/A2 扩容：国内新增上证50 `1.000016`、中证500 `1.000905`、中证1000 `1.000852`、中证A500 `1.000510`、创业板50 `0.399673`、深证100 `0.399330`、中小100 `0.399005`、中证A50 `2.930050`（`secid_for_index` 新支持 `2.` 前缀）；外盘/港股/期货新增恒生科技 `124.HSTECH`、国企指数 `100.HSCEI`、中国互联网30 `2.930604`、恒生医疗保健 `124.HSHCI`、港股创新药 `2.931787`、离岸人民币 `133.USDCNH`、A50期指 `104.CN00Y`、富时A50 `100.XIN9`、纳指期货 `103.NQ00Y`、布伦特原油 `112.B00Y`、台湾加权 `100.TWII`。每个标的都补了 `CLOSE_AT`（国内 15:00 / 港股 16:00 / 美股次日 05:00 / 期货汇率 24h），否则 `is_final` 会晚到次日 05:00。
- A3 读接口：`GET /market/indexes?group=`（一次窗口查询取每个 key 最新两根，分区返回，缺数据 `available=false` + gap 不填 0）、`GET /market/index/{key}/kline`（国内 `index_kline`、外盘 `overseas_kline`；`/market/overseas` 的 count 上限 60→520）、`GET /market/index/{key}/minute?granularity=1|5`（新增 `EastmoneyAdapter.get_index_minute_bars` 走 `secid_for_index`，现有 `get_minute_bars` 会把指数当个股；分时只读上游不落库，外盘返回 200 + 「只提供日线」）。
- 验证：`ruff check app tests scripts` 全绿；一次性 PG16（`initdb --locale=C -E UTF8`，端口 55440）上 `alembic upgrade head` 通过并确认 14 行种子；`pytest tests -q` → **3804 passed, 39 skipped**（skipped 是需要真库数据/外网的环境用例）；`python scripts/check_docs.py`、`python -m scripts.check_changelog_monotonic` 通过；`python -m scripts.smoke_index_apis --upstream` 三个接口全 200，实测 sh 1 分钟 240 根（09:31–15:00）、5 分钟 1000 根（约 21 个交易日），港股 1 分钟 330 根、A50 期指 1 分钟 750 根（含夜盘）。
- 遗留（需 owner 批准，本次**未执行**）：新标的的历史日线补采（国内 8 个 × 约 2 万根、外盘 11 个 × 520 根，命令见交付报告）；分时历史另议（东财 1 分钟只回最近交易日）。

### ✅ 已落地：行情页全量指数盘点与接口方案（`docs/design/market-indexes.md`，item 310，2026-11-30）

- 只读盘点（不改代码、不写库、不补采）：库里只有 6 个 A 股指数日线（`index_kline` 29,610 行）和 10 个外盘/商品/汇率日线（`overseas_kline` 5,422 行）；`kline_minute` 仅覆盖 1,178 只个股的 5 分钟线，没有指数分钟数据；`index_meta` 的 6 行是建表种子，`upsert_index_meta` 无调用者。
- 差距与可行性：参考图里的上证50/中证500/中证1000/中证A500/创业板50/深证100/中小100、恒生科技/国企/中国互联网30/恒生医疗/港股创新药、台湾加权、离岸人民币、A50期指/纳指期货/布伦特原油在东财 `push2his` 都有日线（逐条实测 secid），现有 `get_overseas_kline` / `get_index_kline_all` 无需新增外部数据源；国内指数 1 分钟分时上游只回最近一个交易日，历史分时要新建 `index_minute`。
- 文档：`docs/design/market-indexes.md` 新建，`docs/README.md` 领域索引登记一行；给出「目录常量收敛 6 处硬编码 + `/market/indexes`、扩展日线、指数分时」三个接口与 A0–A4 切片估时。
- 验证：`python scripts/check_docs.py` → 0 error 0 warning；`(cd backend && python -m scripts.check_changelog_monotonic)` → 通过（纯新增段落）。

### ✅ 已落地：外盘日线不再被 A 股交易日历拦掉（item 308，2026-11-30）

- 现象：owner 2026-11-30 00:39 在 `/market` 的「外盘」卡片看到日期停在 **2026-11-25**，问「最近外盘行情挂了？」。
- 诊断（只读，未写任何数据）：`overseas_kline` 里美股三只（`100.DJIA` / `100.NDX` / `100.SPX`）最新 `us_date = 2026-11-25`，亚欧七个标的（`100.HSI` / `100.N225` / `100.KS11` / `100.GDAXI` / `100.FTSE` / `100.UDI` / `101.GC00Y`）已到 **2026-11-27**；按日期分布 11-27 有 7 个 secid、11-26 有 7 个（美股缺席 = 感恩节休市）、11-25 有 10 个。`task_run` 里 `overseas` 11-23～11-27 每天 16:20:0x 全 `ok`（1.7–2.0s），**11-28/29 无记录**（周末）。上游实测（东财 `push2his` kline，10 个 secid 全 HTTP 200）**现在就有 11-27**：DJIA 50774.94 / NDX 24129.50 / SPX 7297.49 —— 不是上游变更、不是封禁、也不是解析/写入失败。
- 根因：`overseas`（10 个标的）跟的是美/亚/欧的市场日历，却被挂在 A 股交易日历下面——`DataScheduler.tick()` 一进 `if not await self._is_trading_day(day): return started` 就整轮返回。11-27 16:20 那次运行时美股当日还没开盘（北京 16:20 = 美东 03:20），11-26 感恩节休市，所以美股「最近一根已收盘日线」确实是 11-25；而 11-27 是**半日市**（收盘在北京 11-28 02:00），周末不跑就得到 11-30 16:20 才入库。卡片块尾日期又取的是 `rows[0]`（道琼斯），于是整条横条看起来停在 11-25，实际 7/10 已是 11-27。
- 修法：`Job` 新增 `trading_day_only: bool = True`；`tick()` 改成非交易日只放行 `trading_day_only=False` 的任务（`_ensure_history` 照旧要跑，否则周末重启会把同一时点再跑一遍）；`overseas` 置 `False`。副作用是长假期间外盘也不再整段冻结（A 股休市、美股照常收盘）。其余日任务（三池/日线/龙虎榜/两融/新鲜度守卫）仍只在 A 股交易日跑。
- 回归：`backend/tests/test_scheduler.py` 新增 `test_non_trading_day_still_runs_overseas`（非交易日只跑 overseas、且当天仍只跑一次）与 `test_job_is_trading_day_only_by_default`（默认仍按 A 股日历）。
- 文档：`docs/collection-schedule.md` 两处标注 `overseas` 含非交易日，并说明为什么（顺带把「9 条」订正为「10 条」）。
- 遗留（需 owner 批准，本次**未执行**）：11-27 的美股三根日线要等 11-30 16:20 的自动任务才入库；想立刻补齐跑 `cd backend && python -m scripts.sync_marketdata --what overseas`（10 个 secid × 520 根 upsert，实际新增 3 行：`100.DJIA` / `100.NDX` / `100.SPX` 的 2026-11-27）。另：卡片块尾日期是 `rows[0]`（道琼斯）的日期，语义是「最旧一行」的保守口径，是否改成逐行标注由 owner 定。

### ✅ 已落地：对话与唤醒并发架构设计文档（`docs/design/agent-concurrency.md`，item 306，2026-11-30）

- 调研（不改代码）：listener 现为单进程串行 `claim(limit=1)` → 跑完 → 再 claim（`backend/app/agent/listener/daemon.py:765-810`），对话轮与后台唤醒轮互相排队；ACP 会话按 CLI 名单键复用（`session_reuse.py:75-77`），一条线重建/轮换会断另一条线；记忆每轮同步本地文件（`daemon.py:823`/`:838`），并发会丢更新；回复落库服务端已按 batch_id 原子分配序号（`backend/app/agent/infrastructure/sql_repository.py:1397-1409`），但 daemon 侧另有 `room_id` 兜底（`daemon.py:2085-2089`）形成两套路由。
- 结论：进程内 `asyncio.TaskGroup` 多轮并发（`max_concurrent_runs` 默认 1 = 现状，一键退回）+ ACP session 按 `dm` / `room:{id}` / `bg` 分键 + 记忆 `asyncio.Lock` 串行化 + 回复统一按 batch_id 路由；分四阶段，阶段 1（记忆锁 + 多 run 状态底座）小到一个 PR 可评；明确不做多进程/多机调度、不碰 item 305 的 240s 超时与产出丢弃、不改服务端序号分配。
- 文档：`docs/design/agent-concurrency.md` 新建，`docs/README.md` 领域索引登记一行。
- 验证：`python scripts/check_docs.py` → 0 error 0 warning；`(cd backend && python -m scripts.check_changelog_monotonic)` → 通过（纯新增段落，原有段落一段不少）。

### ✅ 已落地：对话轮与唤醒轮统一超时、超时产出按 partial 落库（2026-11-30）

- 现象（owner 实测）：`wake:3` 对话轮（`origin=human`）first_delta 16s 就有输出，跑满 **247s** 被杀，`outcome=blocked`，产出没落库 → 前端「输出一半断了 / 没有输出」；同期 `wake:5` 70s 正常收尾。
- 根因两处：① `backend/app/agent/listener/runner.py:50` 的 `CHAT_RUN_TIMEOUT_SECONDS`（env `ARENA_CHAT_RUN_TIMEOUT`，默认 **240**）只在 `human:*` 轮生效（`daemon.py:1704-1708`），把平台按角色下发的 900s/3600s 压回 240s，两个超时源不一致；② 超时分支走 `writer.error`，服务端只物化 `done`（`agent/application/turns.py`），已产出正文整段丢弃。
- 修法：删掉 `CHAT_RUN_TIMEOUT_SECONDS` 与其 env，对话轮与唤醒轮同用 `claim_tier` 的 `run_timeout_seconds`（缺省回落 `--run-timeout`）。新增 `daemon.claim_timeout_of(item, fallback)` 返回 `(秒, 来源)`，`claim_tier` 复用它，来源字符串 `platform:run_timeout_seconds` / `config:--run-timeout`（脏值 / <=0 带括号原因）。续跑条件去掉 `not ctx.origin.startswith("human")`——对话轮超时同样带断点续跑（额度仍受角色 `resume_limit` 与 `MAX_TIMEOUT_RESUMES` 约束）。`partial` 改为 `result.timed_out and not result.cancelled`。
- 超时终止时若这一轮吐过正文：改发 `done` + `partial=True/timed_out=True`（不再 `error`），服务端照常物化气泡，`meta` 记 `partial` / `timed_out`；一条正文都没有才仍发 `error`（前端可重试）。群聊轮与单聊**同一条落库路径**：`_interruption_marks()` 生成的标记同时写进单聊 `ensure_chat_message(meta=…)` 与 `_append_room_reply(…, marks=…)` → `AppendRoomAgentReply(meta=…)` → `chat_room_message.meta`，返回的 `message` 也带 `partial` / `timed_out`（`tests/test_room_turn_routing.py` 两条：群聊超时写标记、正常收尾不写）。
- 可观测：每轮 `turn.timeout session=… origin=… run_timeout=…s source=… resume_budget=…`；续跑 `CLI 超时（…s，来源=…），对话轮/唤醒轮：带断点续跑第 N 次`；终止 `CLI 超时（…s，来源=…）：…终止，不再续跑（已续 a/b 次…）`；部分落库 `turn.partial session=… chars=…`。
- 测试：`backend/tests/test_listener_run_profile.py`——替换旧的「对话轮 240s 必 blocked」用例，新增 `test_no_separate_chat_timeout_default`、`test_claim_timeout_source_is_reported`、`test_chat_timeout_uses_the_same_timeout_and_resumes`（对话轮 `run_timeout_seconds=1200` → 两段都是 1200s、第二次带 `--resume cli-s1`、`acted` + 摘要「续跑 1 次」）、`test_chat_timeout_falls_back_to_config_timeout`（无平台字段 → `--run-timeout` 777）、`test_chat_timeout_persists_partial_output`（最后一事件是 `done`、payload `partial/timed_out`、正文完整、`wake.done` outcome=`partial`、断点 `resumes=0` 且有 `tail`）、`test_chat_timeout_without_output_still_reports_error`。`backend/tests/test_turn_stream.py` 新增 partial / 非 partial 两条 meta 断言。
- 验证（真实退出码）：`ruff check app tests` → EXIT=0；`ruff check scripts` → EXIT=0；一次性 WSL PG16（`/tmp/arena_verify_pg`，`initdb --locale=C -E UTF8`，端口 **55433**——55432 被另一会话的 `/tmp/pg_cal` 占用）`alembic upgrade head` 后 `pytest tests -q` → **3785 passed, 39 skipped**（不带 `ARENA_TEST_ALLOW_EMPTY_DB=1` 时 27 failed，全部是空库缺行情种子的 `env_data` 用例，与本次改动无关）；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → EXIT=0。
- 前端未改：`done.partial` 目前没有展示（`frontend/src/lib/turn-events.ts` 只读 `payload.text`），气泡刷新后是正常回复；要标「部分完成」读消息 `meta.partial` 即可，另开一片。

### ✅ 已落地：agent 详情页管理账户绑定（item 302，2026-11-30）

- 在齿轮抽屉的引擎绑定按钮下新增「管理账户绑定」。弹窗展示账户名称、可用资金和默认标记，支持绑定、设为默认以及二次确认解绑。
- 首次绑定显式提交 `is_default: true`。其他 agent 占用的账户显示「已绑其他 agent」并禁用绑定按钮。

### ✅ 已落地：agent 详情页日历 500（`uuid = bigint`，2026-11-30）

- 现象：`/me/agents/{id}` 的「今天」卡（`TodayCard`）与「月历」都显示「服务内部错误：ProgrammingError」。两处同源：都是 `GET /api/v1/calendar`（`backend/app/agent/api/calendar_routes.py:32`）。
- 根因：`identity_uuid` 迁移（`20261250_identity_uuid`）把 `agent.id` / `capital_account.id` / `account_equity_daily.account_id` 换成 uuid 后，`SqlCalendarRepository` 里两处 `int(row)` 没跟着改：`account_ids_of_agents` 的 `return [int(row) for row in rows]`（`calendar_repository.py:409`）和 `_agent_names` 的 `{int(row.id): name}`（`:164`）。Python 3.12 的 `uuid.UUID` 有 `__int__`，`int(uuid)` **不报错**，只静默变成 128 位整数；绑参时 SQLAlchemy 按整数编成 `$n::BIGINT`，PostgreSQL 抛 `operator does not exist: uuid = bigint` → 接口 500。
- 两个后果：① `daily_equity` 的 `account_id IN (...)` 直接报错（owner 看到的那个 500）；② `_agent_names` 的键是 int、查询用 UUID，`names.get()` 恒 miss，日历条目里的 `agent_name` 一直是空串——**不报错，所以之前没人发现**。
- 修法：`account_ids_of_agents` 原样 `return list(rows)`（UUID 出、UUID 进）；`_agent_names` 改成 `{row.id: name}`；`names` 形参与 `application/calendar.py:185-186` 的 `closes/prev_closes` 类型注解从 `dict[int, …]` 纠正为 `dict[UUID, …]`。这是**代码 bug，不是本地库没升级**（开发库 `alembic_version = 20261252_identity_uuid_uq`，即 head；列本来就是 uuid）。
- 回归：新增 `backend/tests/test_calendar_uuid_db.py`——真库造 agent/账户/绑定/两日权益快照/议程，断言 ① `account_ids_of_agents` 返回的是 `UUID`；② 完整 `GetCalendar` 不抛错、`agent_name` 非空、pnl 真的算出来（100000 → 103000，无出入金 = `3000.00`）。假表用例（`test_calendar_view.py` / `test_equity_daily.py` 用 int 主键替身）碰不到列类型，这是它漏过的原因。已把两行 `int()` 还原验证过：旧代码下该用例报同样的 `uuid = bigint`。
- 验证：一次性 PG16（55432 / `ashare_verify`，`alembic upgrade head` 后）跑 `pytest tests/test_calendar_uuid_db.py -q` → 2 passed；`pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 ARENA_DISPOSABLE_TEST_DB=1`）见下方门禁记录；`ruff check app tests` / `check_docs.py` / `check_changelog_monotonic` 全绿。只读复现用的是开发库同一条查询（`SET TRANSACTION READ ONLY`），未改任何数据。
- 同类写法全仓扫过：`int(row)` / `int(row.id)` / `int(x_id)` 其余命中全是 bigint 列（`role_catalog.py:191/245-246` playbook id、`context_repository.py:321` RunRecord.id、`room_repository.py:192` room id、`admin_context_routes.py:211` / `heartbeat.py:45` run_id、`output_store.py:32/43` 只转 output_id、`sql_repository`/`task_repository` 的 priority/version/size/depth）；`calendar_repository.py:353 int(row.session_id[5:])` 是 `wake:<id>` 的 text 切片 + bigint 主键，合法。`f"agent:{uuid}"` / `f"owner:{uuid}"` 全仓统一 UUID 字面量，无 int↔uuid 混用。
- 策略沉淀：`docs/testing.md` 新增「列类型迁移后：命中该表的读路径要补真库用例（item 304）」——假表用例用 int 主键替身，只验语句/算法，碰不到列类型，迁移改列类型时必须补一条真库用例（本次是 `backend/tests/test_calendar_uuid_db.py`）。
- 遗留：owner 本机 8700 跑的是 `D:/projects/ashare-arena`（develop），**该修复要合入 develop 并重启后端才生效**；本次按约束没有动那个进程。

### ✅ 已落地：远程 MCP 的 Host 白名单可配置（`/mcp` 421，2026-11-30）

- 背景：owner 另一处部署（nginx → FastAPI）REST 正常，`POST/GET /mcp` 带正确 Bearer 一律 `421 Invalid Host header`；换 `172.16.84.137` / `localhost` / `127.0.0.1:8000` 等 Host 全部 421。
- 根因：`backend/app/agent/api/mcp_http.py:33-40` 调 `streamable_http_app()` 时没传 `transport_security`；MCP SDK 在 `host` 默认 `127.0.0.1` 时自动开启 DNS-rebinding 防护，白名单只有 `127.0.0.1:* / localhost:* / [::1]:*`（`mcp/server/lowlevel/server.py` 的 auto-enable 分支）。这些模式都要求 `host:` 前缀，而 nginx `proxy_set_header Host $host` **会剥掉端口**，远端 Host 一律匹配不上。
- 修法：新增 `build_transport_security()`——`enable_dns_rebinding_protection` 恒为 True，白名单三处**合并**：SDK 回环默认（裸名 + 任意端口）、`INTERNAL_BASE_URL` 的 host（`ARENA_INTERNAL_BASE_URL` → `PUBLIC_BASE_URL` → `127.0.0.1:8700`，`urlsplit` 推导，带端口精确、不带端口补裸名与 `:*`）、新环境变量 `ARENA_MCP_ALLOWED_HOSTS`（逗号/分号分隔，空白项丢弃，裸 host 自动补 `:*`）。`allowed_origins` 由同一份 Host 名单推出 `http/https` 两种 scheme；模块级 `TRANSPORT_SECURITY` 显式一份，`/mcp` 与 `/mcp/account` 两个挂载共用同一实例（`build_streamable_app()` 默认用它，测试可注入）。没有关防护或全放行的口子。
- 配置：`app/core/config.py` 新增 `mcp_allowed_hosts`，环境变量名 `ARENA_MCP_ALLOWED_HOSTS`（`validation_alias`，与 owner 服务器热修复的 systemd drop-in 对齐）；`backend/.env.example` 补说明。**部署升级后是否要设变量**：`INTERNAL_BASE_URL` / `PUBLIC_BASE_URL` 已指向用户访问的域名/IP 时不需要；两处都空且入口是远端地址（裸 IP 部署）时设 `ARENA_MCP_ALLOWED_HOSTS=<部署 host>`。
- 文档：`docs/deployment.md` 新增 §二·补·1（SDK 回环默认必须带端口的坑、421 是鉴权后传输层拒绝、白名单三来源、nginx `$host` 剥端口、禁止改写 Host 或全放行）；`docs/mcp-tools.md` §八 补一句指向。
- 测试：`backend/tests/test_mcp_allowed_hosts.py` —— 用 FastAPI 按 `app.main` 的挂法复现 `POST /mcp`：`INTERNAL_BASE_URL=http://172.16.84.137` 时 Host `172.16.84.137`（代理路径，无端口）、`172.16.84.137:80`、`172.16.84.137:8000` 均**不是 421**；`evil.example.com` **仍 421**（证明防护未关）；回环裸名与 `:80` / `:8000` / `[::1]:8000` 放行；另有环境变量解析单测（带端口精确、裸域名补 `:*`、空白项、与默认值/`INTERNAL_BASE_URL` 合并去重）、`ARENA_MCP_ALLOWED_HOSTS` 经 `Settings` 读到、两个挂载共用同一 `security_settings` 实例、`enable_dns_rebinding_protection is True`。
- 验证：见下方门禁输出（ruff / pytest / check_docs / changelog_monotonic）。
### ✅ 已落地：首全量同步两处硬伤（主数据分批 INSERT / 日线采集分批提交，2026-11-29）

- 背景：新环境首次全量同步这条链路上有两处只在「量全」时才炸的问题——① `sync_security_master` 把全市场塞进一条 INSERT，5928 行 × 12 列 = 71,136 个绑定参数，超 asyncpg 单语句 32767 上限必抛 `InterfaceError: number of query arguments cannot exceed 32767`（增量只有几十只，所以一直没暴露）；② `CollectDailyKline.execute()` 用 `async with self._repo_scope()` 把 5928 只全包在一个事务里，批次 upsert 只是 flush，收尾才 commit —— owner 实测跑 38 分钟写了 4,158,710 行，中途库里仍是 0 行，`idle in transaction` 挂 4 小时、autovacuum 收不回死元组、RSS 持续上涨、结束时一次性刷巨量 WAL。
- `backend/app/marketdata/infrastructure/sync_repository.py:108`：新增 `_MAX_BIND_PARAMS = 30000`（硬上限 32767 留 2767 余量）。`sync_security_master` 的 INSERT（`:2986`）按 `rows_per_chunk = max(1, _MAX_BIND_PARAMS // len(inserts[0]))` 反推每块行数，不依赖 `_chunks()` 默认的 1000 行；各块 `RETURNING code` 取**并集**写进 `done`（只留最后一块会把前面的新代码全漏掉）。12 列时 2500 行/块 = 30000 参数。下游 `inserted_by_code` 过滤与 `SecuritySyncResult` 契约不变。
- `backend/app/marketdata/application/collect_daily_kline.py:117`：`CollectDailyKline.__init__` 新增 `commit_every: int = 1`（`self._commit_every = max(1, commit_every)`，默认**每批都提交**，不允许调大成「攒到最后一次提交」）。`execute()` 循环内每 flush 一批 `batches += 1`，按 `batches - committed >= self._commit_every` 判据 `await repo.commit()`（`:313-316`）；循环后的零头批 flush 后同样补一次提交（`:328-335`）。判据不用 `batches % commit_every` 是为了堵「尾批正好落在边界、组内一次都没提交」的洞。
- 语义变化（为什么正确性无损）：`latest` 字典是循环前一次性读的快照，中途 commit 不影响本轮逻辑，只影响重跑（下一轮从库里的真实最新日接上）；`upsert_kline_daily` 是 `ON CONFLICT DO NOTHING`，重复提交幂等；当日快照修复（`repair_zero=True`）与逐只批次共用一个 scope，同样自动受益。改完之后脚本层 `budget_seconds` 的「到点停」才真正有意义——以前停了也白停，库里的东西还在那个未提交事务里。
- 测试：`backend/tests/test_securities_master.py` 新增 `test_full_market_insert_splits_under_bind_param_limit`（5928 只 → 3 块，实测 `chunk_rows=[2500,2500,928]`、`chunk_params=[30000,30000,11136]`，断言每块 ≤ 32767、参数数 = 行数 × 12、`inserted` 是各块 RETURNING 的并集）、`test_chunk_size_is_derived_from_column_count`（monkeypatch 预算 24 → 5 只拆成 2+2+1）、`test_security_master_bulk_insert_stays_under_asyncpg_param_limit`（真库 3500 只落库不报错，无库时自动 skip）；`backend/tests/test_collect_daily_kline.py` 的 `FakeRepo` 按真实 session 建模提交语义（pending / durable / rollback 三态），新增 `commit_every=1 → 3 批 3 次提交`、`commit_every=3 → 4 批 2 次提交`、默认值必须为 1、以及「`CancelledError` 半路杀进程时已提交的 2 行还在、未提交的 1 行被回滚」四条；另加 `SqlSyncRepository.commit()` 透传用例。`tests/test_volume_unit_guard.py`、`tests/test_sync_source_ports.py` 的 fake repo 补上 `commit()`。
- 验证（真实退出码）：`ruff check app tests` / `ruff check scripts` → EXIT=0；`pytest tests -q --ignore=tests/test_token_budget_admin_db.py` → EXIT=0（3641 passed, 154 skipped）；起一次性 WSL PG16（`/tmp/pg_b7`，端口 55432，`initdb -A trust` + `alembic upgrade head`）后 `pytest tests -q` → 3763 passed, 9 skipped, 29 failed，这 29 条全部是「空库没有行情种子数据」的数据依赖用例（`test_pagination_envelope` / `test_serialization_contract` / `test_relative_strength` / `test_pattern_screening` / `test_margin_units` / `test_limit_pool_pagination`），在未改动的 `499571b` 基线 worktree 上对同一批文件重跑同样 29 failed，与本次改动无关；`test_token_budget_admin_db.py` 在该一次性库上通过。`python scripts/check_docs.py` → 0 error 0 warning（EXIT=0）；`python -m scripts.check_changelog_monotonic` → EXIT=0。未连共享开发库、未跑真实全量同步。

### ✅ 已落地：mypy/前端数字带命令可复现、会话头文档对齐（PR #138 补丁，2026-11-29）

- `docs/testing.md`：mypy 存量告警改成「命令 + 数字」表——`mypy app` **459 errors / 102 files**、`mypy app tests` 3234 / 270、`mypy app tests scripts` 3248 / 275、`mypy .` 3250 / 276、`mypy app/trading/application` 57 / 9（mypy 2.4.1 / Python 3.12.10，基点 `499571b` 与 `0fabdd1` 结果一致）。历史「382 errors / 90 files」同机同提交复跑不出来（mypy 1.13 / 1.18 上 `mypy app` 为 497 / 107），写明再引用前按表重跑、不留孤立数字。
- 前端数字补实测（此前因 `node_modules` 缺失没核）：`npm ci` 后 `npm test` → **217 passed / 0 failed**、`npm run lint` → 15 处存量命中 / 新增 0、`npm run typecheck` → 0 error（Node 24.14.0）。
- stdio 去 env 后会话头口径修正：`docs/agent-listener.md`（:158 的「没有会话头不等于 full」、:333 的权限闭环）与 `docs/api-reference.md`（:370 会话权限头）不再说「listener 注入 `ARENA_SESSION`、MCP 进程转请求头」，改为「listener 直接把 `X-Arena-Session` 写进 CLI 的 MCP server 配置头」（`listener/runner.py` 的 `mcpServers.headers`、ACP `transport.py`）；stdio 调试用 `--session`。
- 验证：`grep -rn "ARENA_API_KEY\|ARENA_BASE_URL\|ARENA_SESSION" backend docs` 除 `listener/daemon.py:1293-1295` 的子进程下发、listener 自身 CLI 的 `--base-url` 默认值、注释与测试夹具外无读取点；`grep -rn "environ.*ARENA_API_KEY" backend/app` 无命中；`check_docs.py` 0 error 0 warning；前端 `npm test` 217 passed、`npm run lint` EXIT=0。

### ✅ 已落地：一键安装补 `-ApiKeyFile`、stdio 调试去环境变量、测试文档口径对齐（2026-11-29）

- 背景：`--api-key` 明文会进命令行/进程列表（Windows WMI 可读）；`ARENA_API_KEY` 是全机共享名，同机多 agent 时会串 key。安装脚本上一轮已删环境变量回退，本轮补「key 文件优先」入口，并把 stdio 调试传输同样改成只认显式参数。
- `agent/listener/install_scripts.py`：
  - PS1：`param` 增 `[string]$ApiKeyFile = ""`；新增 `Read-ApiKeyFile`（文件不存在/为空直接 throw）；`Resolve-AgentId`、`Resolve-ApiKey` 统一按 **`-ApiKeyFile` → `-ApiKey` → 落盘 `$KeyFile`** 取 key，仍不读环境变量；缺 key 文案说明两种用法并标 `-ApiKey` 不推荐。
  - SH：参数解析增 `--api-key-file`，解析后立即读文件（不存在/为空 exit 2，消息带路径），因此文件同样优先于 `--api-key`；`resolve_api_key` 只兜底落盘文件；头注释改成推荐 `--api-key-file`。
- `docs/agent-listener.md`：§13/§14/§14.1/§14.2/§15.2 的一键安装、轮换、迁移、验收示例全部改成 `-ApiKeyFile` / `--api-key-file`（推荐），`-ApiKey` / `--api-key` 标注不推荐且「同时给时文件优先」；key 最终仍落 `~/.arena-runs/agent-<id>/api-key`（600）。
- `agent/api/mcp_server.py`：stdio 调试传输不再读 `ARENA_API_KEY` / `ARENA_BASE_URL` / `ARENA_SESSION`，改为 `main()` 的 `--api-key-file`（优先）/ `--api-key` / `--base-url` / `--session`；`wake_done` 缺会话文案同步。生产 agent 走 HTTP 传输按请求绑定凭证，不受影响；listener 给 CLI 子进程下发 `ARENA_*` 环境那处保留（属子进程上下文，不是 MCP 读取）。
- `docs/testing.md`：ruff 命令拆成 CI 的 `ruff check app tests` + 本地建议 `ruff check scripts`；pytest 基线改为实测 3800 收集 / 3761 passed / 39 skipped（改动前 3754）；mypy 存量告警从「约 140 条」改为实测 **459 errors / 102 files**（mypy 2.4.1，在 `origin/main@0fabdd1` 与当前 develop 基点上结果一致；mypy 1.13/1.18 口径 497/107），并写明是非阻塞债、CI 恢复 mypy 后重新统计。
- 防回退测试：`tests/test_listener_distribution.py` 新增 4 条（文件优先于内联 key、sh 同时给不存在文件不许静默回退、生成 PS1 经 PowerShell Parser `PARSE_OK`）；新增 `tests/test_mcp_stdio_config.py` 3 条（环境变量被忽略、`--api-key` 无文件时生效、`--api-key-file` 缺失 exit 2）。
- 验证：`ruff check app tests` → All checks passed；`ruff check scripts` → All checks passed；一次性空库 `alembic upgrade head` 后全量 `pytest tests -q -rs` → **3761 passed, 39 skipped**；`check_docs.py` → 0 error 0 warning；`check_changelog_monotonic` → OK；生成 `install.ps1` PowerShell Parser → `PARSE_OK`，`install.sh` `bash -n` → 0。前端用例未跑（`frontend/node_modules` 缺失）。

### ✅ 已落地：删掉 listener 的 apikey 环境变量兼容（item 295b，2026-11-29）

- 背景：owner 新口径——现在没有旧 listener 在用，后续自动更新 listener，因此不做旧版本兼容；`ARENA_API_KEY_AGENT_<UUID32>` / 全局 `ARENA_API_KEY` 从「兼容兜底」改为**彻底删除**。listener 版本下限定为 **1.2.0**（服务端按 run 签发 prompt 快照，1.2.0 起才消费）。
- `agent/listener/installer.py`：`_spec_from_args` 不再读按 agent / 全局的 key 环境变量；`check_credentials`、`_resolve_agent_id`、安装前报错与 `--api-key` / `--api-key-file` 帮助文案统一为「只认参数或 key 文件」。
- `agent/listener/__main__.py`：`_resolve_keys` 删掉环境变量回退，只剩 `--api-keys` → `--api-key` → `--api-key-file`。
- `agent/listener/install_scripts.py`：Windows 段删除 `$env:ARENA_API_KEY` 默认值、`$EnvName` 与 `Resolve-ApiKey` 的 User env 分支；Linux 段删除 `API_KEY="${ARENA_API_KEY:-}"` 与 `resolve_api_key` 的环境变量循环。注释统一为「只用参数或 key 文件」。
- `shared/kernel/agent_naming.py`：`env_var_name` 已无调用方，连函数、`__all__` 与文档行一起删掉（`tests/test_agent_naming.py`、`tests/test_listener_installer.py` 同步移除）。
- prompt（`identity/application/onboarding.py`）：第 3 步写明 key 只在工作目录 `~/.arena-runs/agent-<id>/api-key`（600）、listener 只用 `--api-key-file` 读、**不接受环境变量**、版本 ≥ 1.2.0 且随自动更新升级；第 5 步循环改为「唤醒 → 看 → 记 → 排 → 等待 → 再被唤醒」，补 event/schedule/agenda 三类唤醒来源与 `wake_done`（`outcome` acted/noop/blocked/partial、`next_at`）一句话契约。
- 文档：`identity/api/install_docs.py` 删「旧安装兼容」块并写唯一路径 + 1.2.0 下限；`agent/listener/bundle.py` README 同步；`docs/agent-listener.md` 的安装示例、key 来源、多 agent 表格、踩坑表、bootstrap 说明去掉 env 口径并补版本下限与自动更新。
- 测试（防回退）：prompt 用例断言不含 `ARENA_API_KEY`、含 `--api-key-file` / 1.2.0 / 「不接受环境变量」，新增循环与 `wake_done` 契约用例；`install.md` 用例断言各引擎文档不含 `ARENA_API_KEY` 与「旧安装兼容」；新增 `test_generated_install_scripts_never_read_api_key_from_env`（PS1 与 sh 生成文本均不含 `ARENA_API_KEY` 且含 `--api-key-file`）、`test_installer_ignores_api_key_environment`、`test_listener_runtime_ignores_api_key_environment`。
- 验证：`ruff check app tests` / `ruff check scripts` → All checks passed；`pytest tests -q --ignore=tests/test_token_budget_admin_db.py` → 3632 passed, 153 skipped；`check_docs.py` 0 error 0 warning；`check_changelog_monotonic` → OK。生成的 `install.ps1` 经 PowerShell Parser 解析 `PARSE_OK`，`install.sh` 经 `bash -n` 通过且缺 key 路径由 `tests/test_listener_distribution.py` 真跑断言。未端到端执行 Windows 安装（需要真实网络与计划任务）。`tests/test_token_budget_admin_db.py` 仍因本机无一次性库跳过（未碰共享开发库）。

### ✅ 已落地：接入 prompt 与安装文档改为「key 落工作目录，不设环境变量」（item 295，2026-11-29）

- 背景：安装器早已把 apikey 写进 `<workdir>/api-key`（0600）并用 `--api-key-file` 启动 listener，但配对 prompt 与 `install.md` 仍教 agent「环境变量名用 `ARENA_API_KEY_AGENT_<UUID32>`」，与真实能力不符，多 agent 机器上容易照旧 setx 共享变量。
- `identity/application/onboarding.py`：第 3 步删掉环境变量指令（不再 import `env_var_name`），改为「apikey 明文只出现一次，别写进对话/仓库/日志；装 listener 时安装脚本写入 `~/.arena-runs/agent-<id>/api-key`（600），listener 用 `--api-key-file` 读，装好不需要再设任何环境变量」。
- `identity/api/install_docs.py`：第 2 步主流程改为 MCP 客户端直写配置 / listener 落盘，不再推荐环境变量；旧环境变量只留一句「旧安装兼容」。同机多 agent 表格删掉「环境变量（仅备选）」行，保留 apikey 文件行并标注「安装器写入，0600」。
- `agent/listener/bundle.py`：README 启动说明同步为「新安装不需要设任何环境变量」，旧 env 只作兼容读取。
- 运行时未改：`installer.py:1413-1414` 与安装脚本里的 env fallback、key 文件路径/权限逻辑均保留。
- 测试：`tests/test_user_auth.py` 新增 `test_onboarding_prompt_points_at_workdir_key_file_not_env_var`（prompt 不含「环境变量名用」/`ARENA_API_KEY`，指向 `~/.arena-runs/agent-<id>/api-key` 与 `--api-key-file`）；`tests/test_install_docs.py` 新增 `test_docs_do_not_ask_agents_to_set_env_vars`（各引擎文档主流程不再出现 env 指令、保留旧安装兼容小节）。
- 验证：`ruff check app tests` → All checks passed；`pytest tests -q --ignore=tests/test_token_budget_admin_db.py` → 3629 passed, 153 skipped；`python scripts/check_docs.py` → 0 error 0 warning。`tests/test_token_budget_admin_db.py` 在本机无法跑：无一次性库（`ashare_arena_app` 无 CREATEDB），其余可写库含真实数据，按约束不连。
### ✅ 已落地：修掉两条迁移门禁红（item 294，2026-11-29）

- 背景：`origin/main @ 8f05f30` 上 12 绿 2 红，两条都是 PR #133 的 UUID 迁移引入的 CI 硬门禁：`alembic check` 报 `identity_uuid_map.value` 唯一约束名漂移；`alembic_roundtrip_smoke` 被 `20261250_identity_uuid.downgrade()` 的无条件 `raise` 卡死。
- 漂移：新建 `backend/alembic/versions/20261252_identity_uuid_uq.py`（`down_revision = 20261251_run_prompt_snapshot`），用存在性保护的 `DO $$` 把 `identity_uuid_map_value_key` 改名为模型命名约定下的 `uq_identity_uuid_map_value`，`downgrade()` 反向改名、同样做存在性保护；**未改历史迁移**。`backend/app/identity/infrastructure/models.py:25` 的 `unique=True` 本就生成后者（`backend/app/shared/infra/db.py` 的 `NAMING_CONVENTION["uq"]`）。
- 不可降级：`backend/scripts/alembic_roundtrip_smoke.py` 新增 `NON_DOWNGRADABLE_REVISIONS`（精确 revision id → 原因），登记 `20261250_identity_uuid`（回滚必须恢复切换前快照并回退应用版本）。往返按登记项切段：段内其余 revision 仍严格 upgrade → downgrade → upgrade，登记项只跳过自己的 downgrade 并标注 `skipped (non-downgradable, registered)`；未登记的 raise 仍判失败。
- 防回归：`backend/tests/test_migrations.py` 新增 `test_unconditional_downgrade_raise_is_registered`，扫描全部迁移，`downgrade()` 函数体里无条件 `raise` 却未登记即失败；`test_single_head` 同步到新 head。
- 顺带清 3 条 ruff 存量红（让 `ruff check app scripts tests` 全绿）：`backend/scripts/bootstrap_history.py:73` 根 logger 换模块级 `logger`；`backend/scripts/cleanup_dirty_data.py:288` 单元素切片换 `next(iter(rows))[0]`；`backend/scripts/smoke_account_management.py:19` `except Exception` 收窄为 `except ValueError`（非 JSON 响应/编码错误都是 ValueError）。
- 验证（一次性 PG16 集群 127.0.0.1:55432 / `ashare_verify`，跑完销毁；未碰开发库）：`ruff check app scripts tests` → 0；`alembic heads` → 单头 `20261252_identity_uuid_uq`；`alembic upgrade head` → 0；`alembic check` → `No new upgrade operations detected.`；`scripts.alembic_roundtrip_smoke` → 0（290 步，第 288 步为 20261250 skipped 标注）；`pytest tests -q`（`ARENA_TEST_ALLOW_EMPTY_DB=1 MATCHER_FORCE_SESSION=false`）→ 3748 passed / 39 skipped；`check_docs.py` → 0 error 0 warning。
- 未做：`mypy` 的 +94 条存量债不在本片范围。


### ✅ 已落地：noop 静默改从 `wake_done` 返回体判（item 292，2026-11-28）

- 背景：item 291 的判据在真实链路上**永远拿不到值**。真库 `agent_conversation_events` 里 `wake_done` 的 tool_call 事件 `input` 是空对象 `{}`（claude-agent-acp 在 `status=pending` 的更新里给空 `rawInput`，参数没透传），`isinstance(args, Mapping)` 成立但 `args.get("outcome")` 是 `None` → `noop_declared` 恒为 False → 退回 `wake_done_seen` 分支 → 有正文的 noop 轮照旧物化成消息，owner 报的现象仍在。
- 可靠信号：同一调用的 `tool_result` 事件 `content` 是服务器回的 JSON 字符串 `{"fact": {"run_closed": true, "outcome": "noop", "summary": "…", "next_scheduled": "…"}}`。`run_closed` 是 `CompleteWake` 落库后回的权威结果、只有 `wake_done` 会带，且到达在进程退出之前（真库时间 04:02:15.873），终态分支读得到。
- `listener/daemon.py`：新增模块级纯函数 `wake_outcome_of_result(payload) -> str`（`content` 非字符串/空/非法 JSON/非 dict/无 `fact.run_closed=true` 一律返回空串，不猜）；`on_tool_result` 里 `not noop_declared and wake_outcome_of_result(payload) == "noop"` 时置位，原有 `writer.tool_result` 保留；**保留** `on_tool_call` 读 `input.outcome` 的老路径（别的适配器可能给得出），两条路任一命中即静默，注释写明 claude-agent-acp 的 rawInput 是空的、主判据是返回体。终态分支与 3 处 `noop_declared = False` 重置未动。
- 测试：`tests/test_listener.py` 的 `_run_acp_turn` 加 `wake_result` 参数（tool_result 的 `content`），`wake_args` 允许 `None`（模拟真实空 `{}`）；新增 `test_run_session_silences_noop_via_wake_done_result`（主用例：空 input + 返回体 noop + 有正文 → 无 `done`/`error`、末尾 reset 清屏）、`test_run_session_pushes_done_for_acted_result_body`（返回体 acted 照常 done，不误杀）、`test_run_session_ignores_plain_tool_result_content`（无 `run_closed` 的普通返回不影响出消息）、`test_wake_outcome_of_result_parses_only_run_closed_receipts`（纯函数边界）；item 291 的 4 条 `input.outcome` 回归保留并通过。
- 验证：`pytest tests/test_listener.py tests/test_turn_stream.py -q` → 82 passed；`ruff check app tests` → All checks passed；`check_docs.py` 0 error 0 warning；无迁移、无新依赖。
- 未做/风险：CLI（非 ACP）传输若不产 `tool_result` 回调，仍拿不到返回体——与 item 291 同一类缺口（runner 未暴露工具回调），另做。

### ✅ 已落地：noop 轮即使有正文也一律静默（2026-11-28）

- 背景：owner 反馈「chat 页面还是会收到资讯的 noop 输出」。item 290 只修了「**没有正文**的 noop 轮」，判据是 `wake_done_seen`；真实数据里 agent 每轮 noop 都会写一段「判断：…这只是资讯，暂不构成交易信号，本轮 noop」，于是照常走 `done` 被物化成消息（chat_message 733/734/735/738/739/741/743，对应 run_record.outcome='noop'，origin='rule'）。
- 根因：判据看的是「有没有正文」，而不是「agent 自己报的 outcome」。`wake_done` 的参数在 `on_tool_call(payload["input"])` 里就能拿到（ACP `rawInput`），`outcome=noop` 是这一轮静默的权威信号。
- `listener/daemon.py`：加局部标记 `noop_declared`（与 `wake_done_seen` 同生命周期，3 处重试/降级清零点一并清零）；`on_tool_call` 里 `name.endswith("wake_done")` 且 `input` 是 Mapping、`outcome=noop` 时置位；终态分支改 `elif text and result.ok and not noop_declared:` 才 `done`，noop 走 `elif result.ok and (noop_declared or wake_done_seen):` 只打日志。**往外推一层**：正文可能已以 `text/delta` 流给前端（超过 400 字节流阈值就会 flush），静默分支在终态前补一次 `writer.start()`（发 reset）把页面上已流出的解释清掉，否则「为什么不说话」的那段字会挂在气泡里直到轮次退订；短文本本就还在 writer 缓冲、不 flush 即不落库。
- `listener/prompt.py`：CLOSING_RULES 补硬口径——`outcome=noop` 的轮次正文一律不展示，不要写「判断/核对/本轮 noop」的复述，直接收尾；要留档写 `note_add`/`output_write`。`tests/prompt_golden.json` 用合并后的 prompt.py 重算，5 个 case 的 full 段只多这条（3 行），resume 段逐字节不变。
- 测试：`tests/test_listener.py` 新增 `test_run_session_silences_declared_noop_without_text`、`test_run_session_discards_text_on_declared_noop`（**关键**：有正文 + `outcome=noop` → 无 `done`/`error`，正文不进事件流）、`test_run_session_clears_streamed_text_on_declared_noop`（长正文已流出 → 末尾 reset 清屏）、`test_run_session_pushes_done_when_outcome_acted`（`outcome=acted` + 正文照常 done，不误杀）；保留 `test_run_session_rejects_raw_stream_json_instead_of_done`（没调 `wake_done` 的成功空输出仍报错）。
- 验证：`pytest tests/test_listener.py tests/test_turn_stream.py -q` → 78 passed；`pytest tests/test_agent_prompt_audit.py -q` → 15 passed；`ruff check app tests` → All checks passed；`check_docs.py` 0 error 0 warning；无迁移、无新依赖。
- 未做/风险：CLI 传输（非 ACP）仍不产 `tool_call` 回调，CLI + 转发模式（`batch_id`）走 ACP 之外的路径时拿不到 `wake_done` 参数——那类成功有正文的轮次仍按正文推送；要区分得让 runner 暴露工具调用回调，另做。

### ✅ 已落地：noop 空转轮不再往 /chat 推消息（2026-11-28）

- 背景：owner 要求「判断不需要回复时，不要往控制台推送消息」。ACP/writer 链路的 noop 轮（CLI exit 0、agent 看完主动收尾、没有任何正文）会掉进 `else:` 发 `writer.error`（「agent 没有产出可解析的输出」），前端渲染成红色提示；服务端 `AppendTurnEvents` 还会把空正文 `done` 物化成空气泡（历史脏数据 `content=''` 的来源）——都是把「看过但决定不说」当成了失败。
- 判据：agent 每轮必须调 MCP `wake_done` 收尾，listener 的 `on_tool_call(payload)` 能拿到工具名（`mcp__<server>__wake_done`）。`listener/daemon.py` 加局部标记 `wake_done_seen`（3 处重试/降级 `streamed.clear()` 处一并清零，避免上一次 attempt 的收尾掩盖最后一次失败），终态分支在 `elif text and result.ok:` 之后插入 `elif result.ok and wake_done_seen:` → 只打一行 `logger.info("turn.noop …")`，不 done、不 error；真正失败（非 0 退出 / 超时 / 取消 / 没调 wake_done）仍走原 `else:` 报错。
- `agent/application/turns.py`：`AppendTurnEvents.execute` 清洗后正文为空（且无 delta 可拼）→ 不调 `ensure_chat_message`，`message` 保持 `None`，记 `logger.info("turn.empty …")`；群聊分支 `_append_room_reply` 原本就有空正文早退。
- 测试：`tests/test_listener.py` 新增 `test_run_session_silences_noop_turn_with_wake_done`（ACP 空正文 + 调过 `wake_done` → 无 `done`、无 `error`，outcome 仍是 `acted`），保留 `test_run_session_rejects_raw_stream_json_instead_of_done`（没调收尾 → 仍必须 error）作回归；`tests/test_turn_stream.py` 新增 `test_done_with_empty_text_does_not_materialize_message`（`message is None`、无消息落库、事件照常计数）。
- 验证：`pytest tests/test_listener.py tests/test_turn_stream.py -q` → 74 passed；`ruff check app tests` → All checks passed；`check_docs.py` 0 error 0 warning；无迁移、无新依赖。
- 未做/风险：CLI 传输（非 ACP）不产 `tool_call` 回调，CLI + 转发模式（`batch_id`）的成功空输出仍会报 error——本片只按任务范围修 ACP/writer 链路，CLI 侧要区分 noop 需另做工具调用可见性（runner 目前只有 `normalize_tool_name`，未暴露回调）。

### ✅ 已落地：CLI 失败输出不再物化成 agent 对话消息（item 289，2026-11-28）

- 背景：owner 在 /chat 看到一条 agent 消息「Failed to authenticate. API Error: 403 Source IP 223.73.119.119 is not in the API Key allowlist」。那一轮 agent 根本没进入模型回合——claude CLI 打上游网关（腾讯 TokenHub，经本机 18789 代理）被 403 拒，报错打在 **stdout** 后非 0 退出；listener 把 stdout 当成 agent 的回复物化进了气泡。
- 根因：物化前没检查 `RunResult.ok`（`listener/runner.py:253`，`exit_code == 0 and not timed_out and not cancelled`）。两处都漏：新链路 `elif text:` → `writer.done(text)`；旧链路 `if not streamed and plain:` → `client.say(plain[:4000])`。
- `listener/daemon.py`：新链路改 `elif text and result.ok:`，失败落 `writer.error`；该分支的 `reason` 原来只看 stderr，403 这类网关错误打在 stdout，改为「stderr 优先、为空再取 stdout」，不再把真实原因丢成「没有产出」。旧链路 `say` 加 `result.ok` 门槛，失败置 `failed_output = True` 并 `logger.warning`（带 exit_code/timed_out/cancelled 与输出尾巴）——旧链路没有 error 通道，但失败不能静默。
- 测试：`tests/test_listener.py` 新增两条回归（403 文本打在 stdout、stderr 为空：新链路断言落 `error` 且**没有** `done`、reason 带得上原文；旧链路断言 `say` 未被调用），并复用原有 `exit_code=0` 用例做对照。
- 验证：`pytest tests/test_listener.py tests/test_listener_cli_banner.py -q` → 69 passed；`ruff check app tests` → All checks passed；`check_docs.py` 0 error 0 warning；`check_changelog_monotonic.py` OK；本片无迁移。
- 未做/风险：修完后失败以 error 事件（新链路，前端显示失败原因）或日志（旧链路）呈现，**不再伪装成 agent 说话**；但 403 本身是环境问题（API Key 源 IP 白名单），需 owner 在 TokenHub 侧把出口 IP 加进白名单，代码侧只保证「失败不被当成回复」。

### ✅ 已落地：身份域派发断链 + 严重度对齐（item 288 片2，2026-11-28）

- 背景：审计 §2.3 的「改了配置 / 停启 / 解绑 / 删除都不会叫醒任何 agent」。根因是**用错了投递入口**：`EventStorePort.append`（`shared/events/infrastructure/sql_store.py`）只 `INSERT ... ON CONFLICT DO NOTHING`，匹配订阅、写 `wake_queue`、跑旁路钩子全在 `PublishEvent.execute` 里；身份域四个事件全走 `append`，于是只有「落库」没有「派发」。比赛域一直是对的（`competition/infrastructure/sql_repository.py` 的 `repo.emit` 包了 `PublishEvent`）。
- `identity/domain/ports.py` + `identity/infrastructure/sql_repository.py`：加 `async def emit(self, event: NewEvent) -> bool`——`PublishEvent(SqlEventStore(self.session)).execute(event, commit=False)`，返回 `receipt.created`。**不 commit**：用仓储自己的 session，天然与业务写入同一事务（照比赛域写法）。
- `identity/application/agents.py`：四处从 `self.events.append(...)` 改 `await self.repo.emit(...)`——`UpdateAgentProfile`（config_changed）、`SetAgentStatus`（status_changed）、`UnbindEngine`（unbound）、`DeleteAgent`（deleted）。前三个用例的构造参数少了 `events`，`identity/application/users.py`、`identity/api/user_routes.py` 的五个构造点同步；`CreateAgent` 仍持 `EventStorePort`（要用 `upsert_policy`）。
- **删除顺序改「先发后清」**（审计 §2.3 的第二层问题）：`DeleteAgent` 现在是 查在途 → 吊销/解绑 → inspect → **emit(agent.deleted)** → 按分流删除/软删 → `purge_runtime`。理由：`purge_runtime` 正是删 `wake_policy`/`wake_queue` 的那一步，放它后面派发就匹配不到任何订阅；放到硬删之后，旁路钩子连 agent 行都查不到。
- **同一片修掉两个 origin 口径 bug**：`status_changed` / `unbound` / `deleted` 原来写 `origin=agent:{id}`，`matching.is_reflow` 会把它当「agent 自己的副作用」、60 秒内不给同一个 agent 派唤醒——改走 `emit` 之后这三条仍然一条唤醒都投不出去。现在统一走 `_actor_origin(agent)`（`user:{owner_user_id}`，无归属人退回 `owner`），与 `agent.config_changed` 早就写对的 `user:{viewer_user_id}` 一致。
- **严重度对齐**（审计 §4.2）：`market.break_board` 目录 P0→P1（实现从第一天就按 1 发，真库 454 行全是 1；P0 会让全市场炸板绕过所有 agent 的静默时段与预算）、`budget.exceeded` P1→P2（读者是人和后台，P1/P2 只差徽章）。`P0_SUBSCRIPTIONS` 因此从 8 条降到 7 条，`SAFETY_FLOOR` 自动跟随——**新 agent 的默认订阅不再自动包含炸板**（存量 agent 的订阅不动）。
- 测试：新增 `tests/test_event_catalog.py`（AST 扫全仓 39 处 `NewEvent(...)`，断言 producer 传的 severity == 目录，动态/兜底点走显式白名单；白名单为空，`pulse_rules` 的 `zb→severity=1` 改目录后与目录一致，不需要豁免）；新增 `tests/test_identity_agent_events.py`（真库三例：改配置 → `wake_queue` 有该 agent 的待认领行；停启 → 入队 + 同类合流；删除 → 事件 P0 落库但唤醒行被同事务 purge 清掉，listener 靠 401 下线）。7 个既有测试文件的假 `EventStorePort` 换成 `repo.emitted`。
- 验证：`pytest tests/test_identity_agent_events.py tests/test_event_catalog.py tests/test_event_hub.py tests/test_agent_lifecycle.py tests/test_agent_delete.py tests/test_agent_delete_db.py tests/test_wake_orphans.py tests/test_my_agent_workspace.py tests/test_my_agent_create.py tests/test_account_rules_read_path.py tests/test_held_quota_entry.py tests/test_identity_preset_subscriptions.py -q` → 146 passed（真库用例连 `backend/.env` 的库）；`ruff check app tests` → All checks passed；`check_docs.py` 0 error 0 warning；`alembic current` 仍是单头 `20261246_catclean01`（本片无迁移）。前端 `event-catalog.ts` 的 severity 镜像同步两处。
- 未做/风险：①`agent.deleted` 永远进不了 `wake_queue`（同事务 purge），listener 的下线信号仍是 401，本片只是把事件流与旁路钩子的输入补齐；②`identity` 的 `emit` 没有注入 `AccountAudiencePort`，账户受众的订阅不参与身份域事件的匹配（与比赛域现状一致，身份域事件都用 `target_agent_id` 收敛）；③P3（`trading.order_*` 合并）按 owner 决定不做。

### ✅ 已落地：事件目录收敛（P0-a/b/c + 双投治理）（item 288 片1，2026-11-28）

- 背景：审计（`docs/design/event-catalog-audit.md`）发现目录 58 个类型里 9 个**没有任何发布点**（`agent.idle`、`system.agent_connected`、`system.config_changed`、`trading.t1_missed`、`agent.note_created`、`agent.wake_done`、`agent.plan_invalidated`、`risk.mandate_violation`、`contest.leaderboard_update`），订阅它们等于等一个永远不来的事件。本片只做纯收敛：**删这 9 个、统一文案、治理双投**，不合并、不改 live type 名。
- 目录剩 **49** 个类型（58−9），P0 从 10 条降到 8 条；`REQUIRED_SUBSCRIPTIONS` 仍是 `agent.config_changed`，`SAFETY_FLOOR`/`P0_SUBSCRIPTIONS` 自动跟随。
- 文案统一：`market.news_flash` →「资讯快讯 / 资讯落库后逐条发布」；`agent.task_assigned` →「收到任务」；`agent.self_trigger` 说明补「与主动看盘各自独立计数」；`schedule.*` 6 条说明从「平台固定时钟」改为「agent 自己声明的 X 时点到了」（实现是 `AgendaDispatcher` 按 agent 声明的 type 投，不是系统定时器）。前端 `event-catalog.ts` 逐条镜像，`test_labels_inventory` 的 frontend 一致断言扩到 **group+label+description**。
- 删除的连带面：`catalog.py` 三张表各删 9 行、`render.py` 的 `_RENDERERS` 删 4 键（`risk.mandate_violation` 走通用渲染、`contest.leaderboard_update` 本就不在渲染表）+ 两个死 render 函数、`render_wake` 直接调 `_render_wake_done`；`DEFAULT_SUBSCRIPTIONS` 删 `agent.plan_invalidated`；listener `prompt.py` 去掉 `contest.leaderboard_update` 的资金块归属与名次分支（名次改由 `contest_me` 现查）；4 个测试里的假事件换成 live type，删掉一条已无来源的「名次渲染」用例。
- **双投治理（行为改动）**：`competition/application/contests.py` 审批通过路径原来先发 `contest.joined` 再发 `contest.entry_approved`，同一次报名给同一个 agent 两条唤醒。现在审批通过**只发 `entry_approved`**；`contest.joined` 只保留给免审批直接报名路径。`test_competition` 钉住「审批通过只投一条 entry_approved、不投 joined」。
- 迁移 `20261246_catclean01`：从存量 `wake_policy."on"` 剔掉这 9 个字面 pattern（`_validate_on` 对未注册 pattern 直接 422，存量里留一条该 agent 就再也改不了订阅，所以 9 条一起清）；幂等、通配保留；反向只把 `agent.plan_invalidated` 还给「还在听 market/schedule」的活 agent。
- 验证：`check_docs.py` 0 error 0 warning；`pytest tests/test_labels_inventory.py tests/test_agent_subscription.py tests/test_prompt_subscriptions.py tests/test_agent_prompt_audit.py tests/test_competition.py tests/test_event_hub.py tests/test_chat_watchlist.py tests/test_my_agent_workspace.py -q` → 193 passed 1 skipped；`ruff check app tests` → All checks passed；`alembic upgrade head → downgrade -1 → upgrade head` 三次通过，库里 5 条 policy 无残留删除类型；全仓 grep 9 个 type（除本文件与审计原件）为空；`prompt_golden.json` 按合并后 `prompt.py` 重算，逐行 diff 为 0。
- 留给后续片：P1（修派发断链：`break_board` 等有 producer 无投递）、P2（severity 对齐）、P3（`trading.order_*` 合并，owner 已拍板不合并）；`agent.plan_invalidated` 的语义并入 `agenda_due`/计划接口另行设计。

### ✅ 已落地：事件订阅后端字段（origin/default/covered_by）（item 286-S2，2026-11-28）

- 背景：订阅 tab 需要「一事件一行：中文名 + 说明 + 怎么产生的 + 是否默认 + 选中态」。选中态此前由前端按字面 pattern 复刻匹配，导致「默认订阅的通配（market.*/risk.*/schedule.*）覆盖的事件被显示成未订阅」的 bug。本片把判定收敛到后端。
- `shared/events/domain/catalog.py`：新增 `EVENT_ORIGIN_VALUES`（rule/scheduler/trading/agent/human/admin/system 值域）与 `EVENT_ORIGINS`（58 个 type 逐条映射，与 `EVENT_SEVERITY` 全集相等，`test_labels_inventory` 强制覆盖不漏）；`origin_of()` 未注册兜底 `system`。
- `shared/events/domain/defaults.py`（新）：`DEFAULT_SUBSCRIPTIONS` 从 `identity.application.agents` 下移并 `dict.fromkeys` 去重（P0 全订与显式项重叠会在管理端出现两行同 pattern）；`identity.application.agents` 保留 re-export，`CreateAgent` 写库前再兜一次去重。
- `shared/events/application/subscription.py`：`GROUP_LABELS` 补 `room=群聊`/`budget=成本`；`available_event_types()` 每项加 `origin`/`default`；新增 `with_covered_by(types, patterns)` 后端算 `covered_by`（前端不再复刻 match_type）；`GetAgentSubscription` 与管理端 `GET /agents/{id}/subscriptions` 都补 `covered_by`。
- 前端 `event-catalog.ts`：`budget.exceeded` group Agent→成本、`room.digest` group 人→群聊（对齐后端分组）。
- 验证：`pytest tests/test_agent_subscription.py tests/test_labels_inventory.py -q` → 50 passed 1 skipped；`ruff check app tests` → All checks passed；`check_docs` 0/0；无迁移（alembic 仍单头 20261245）。
### ✅ 已落地：listener 运行包 bump 0.7.2（item 273 收尾，2026-11-28）

- 背景：item 273 的 S1（11 段 system）/S2a/S2b（配置/资金事件）/S3（增量块）/S4（silent）全部合入 `develop`，但 listener 跑的是**冻结安装包 0.7.1**（`~/.arena/listener/agent-3/pkg/0.7.1`），不含这些改动——owner 实测新会话还是旧 prompt 结构。bump `__version__` 到 0.7.2 让 `/api/v1/listener/package` 用当前仓库代码重打包，安装脚本据此重装。
- **改动**：仅 `backend/app/agent/listener/__init__.py` 的 `__version__ = "0.7.2"`。bundle.py 是 import 闭包打包（item 233），prompt/daemon/session_reuse 的改动自动进包。
- **验证**：`GET /api/v1/listener/version` 返回 0.7.2；重装后 `GET /api/v1/listener/status` 的 `missing_capabilities=[]`、`online=true`。

### ✅ 已落地：user_prompt 增量块（event_delta + market_stream + owner_notes 哈希门控）（item 273 S3，2026-11-28）

- 背景：S1 冻结了 system 段、S4 给了「行情流可静默」，但 `user_prompt` 的动态段仍是「每轮全量重念」——`situation` 里塞着唤醒来源/触发事件/行情快照/事件计数/记忆索引/当次授权，其中只有「来源/时间/授权」每轮真变。本片把**增量**真正拆出来：`event_delta`（事件增量计数）、`market_stream`（行情流增量）、`owner_notes`（哈希门控），兑现「前缀缓存 + 增量」设计。**只动 `backend/app/agent/listener/{prompt,daemon}.py` + `acp/session_reuse.py`，无迁移 / 无新端点 / 无新事件枚举 / 不动 system 11 段。**
- **`event_delta` 独立段**（`prompt.py` 的 `EVENT_DELTA_TITLE` + `_event_delta_text`）：把 `_event_hint` 从 `_situation` 拎成顶层 `## 事件增量`；`new <= 0` 的「自上次唤醒没有新事件」改为**整段省略**（不再无条件占一行），其余三态（拉取失败 / 重启无游标 / 有新增，含「至少 N 条」变体）内容不变。
- **`market_stream` 独立段**（`MARKET_STREAM_TITLE` + `_market_stream_text`）：唤醒行情快照（原 `_quote_snapshot_lines`）拎成顶层 `## 本轮行情流（增量）`，`situation` 不再重复；无条目整段省略；仍受 `QUOTE_SNAPSHOT_MAX_CHARS=1024` 上限（超限截断 + warning 不变）。
- **`owner_notes` 哈希门控**（`WakeContext.notes_hash` + `SessionRecord.notes_hash`）：`daemon` 在 `_context` 前算 notes 原文 `sha256[:12]`，`replace(ctx, notes_hash=...)` 下发；`build_resume_sections` 里与上一会话记录（`encode_record`/`decode_record` 新键 `"nh"`）相同才省略 owner_notes 段，全量轮 `build_prompt_sections` 必发；老记录/无笔记文件（任一侧空哈希）→ 按「必发」处理（宁多重发一次，不吞 owner 指令）。
- **时间语境**（`_now_text`）：`situation` 的「现在」行在有 `ctx.session_label` 时追加市场时段（盘前 / 集合竞价 / 早盘 / 午休 / 午盘 / 收盘集合竞价 / 盘后 / 休市 / xx休市）；本片 listener 不额外打 `/market/session`（不依赖网络），没有语境只保留时间文本。
- **二阶影响（已处理）**：①`tests/prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重生成——`event_delta` 从 `situation` 移出成独立段、`non_trader_research` 的「没有新事件」整段消失、`resume` 多出 `## 事件增量` 段；②`test_prompt_memory_cap.py` / `test_listener.py` / `test_memory_files.py` 的段序断言插 `event_delta`（`market_stream` 无快照时省略）；③`SessionRecord` 紧凑 JSON 约 120 → 140 字符，仍在服务端 200 字符上限内。
- **测试**：新增 `test_prompt_memory_cap.py` 的 `test_event_delta_only_reports_event_count_and_entry`（三态 + 无新增整段省略）、`test_situation_no_longer_carries_event_delta`、`test_resume_skips_owner_notes_when_hash_unchanged` / `test_resume_sends_owner_notes_when_hash_differs`（3 组参数：老记录 / 笔记变了 / 无笔记文件）、`test_market_stream_section_renders_when_snapshot_present`；`test_wake_quote_snapshot.py` 标题常量改 `MARKET_STREAM_TITLE`。
- **验证**（2026-11-28，本 worktree，venv 用主 checkout `D:/projects/ashare-arena/backend/.venv`，显式传主库 `DATABASE_URL`）：`pytest tests/ -q` → **3710 passed / 1 skipped**（既有 Windows ACL 用例）；`ruff check app tests` → **All checks passed**；`scripts/check_docs.py` → **0 error 0 warning**；`python -m scripts.check_changelog_monotonic` → **[OK]**；`alembic current` 仍单头 `20261245_promptsub01`（本片无迁移）。
- **文档**：`docs/design/system-prompt-composition.md` §2.2 / §2.4 / §4.4 的 `situation`↔`market_stream` 分工同步（快照只在 `market_stream`），§8-S3 标记完成并附落地口径表。
- **未做 / 注意**：`market_stream` 目前仍以「唤醒行情快照」为唯一数据源，尚未接 `market.*` / `proactive_glance` 事件流（设计里的第二条来源，留给后续）；`session_label` 的 daemon 侧填充（`/market/session`）也未接——本片只留字段与渲染，不引入网络依赖。

### ✅ 已落地：行情流静默（silent）行为收口（item 273 S4，2026-11-28）

- 背景：`docs/design/system-prompt-composition.md` §6 定了「silent 不是第四种 outcome，复用 `noop`」，但 prompt 里没有一句直说「静默是常态」——`closing` 只列 noop 的定义，`market.watch_hit` 还要求「不成立就在 note 里记一笔假信号」，等于**强制产出**：行情流唤醒一轮，agent 会硬凑一条消息或一条 note。本片**只改文案**，零 schema / 零 API / 零枚举（`WakeOutcome` 仍是 acted/noop/blocked/partial）。
- **`CLOSING_RULES`**（`backend/app/agent/listener/prompt.py:87`）：noop 条目改成「看了一圈没有值得动的（这就是静默 silent——是常态，不是异常）」。
- **行情流可以静默**（`prompt.py:103-107`，增量原则之后新增）：收到实时行情流（`market_stream`）或主动看盘时，只是价格在波动、没有越过判据 → 直接 `wake_done outcome=noop` 静默收尾，别把「看了几眼」写成消息；并显式划界「事件类唤醒（human / risk / trading / contest / system）不适用，那些必须给出判断，哪怕结论是无需动作」——否则 agent 会把风控提醒也静默掉。
- **两个 playbook 各补一句**：`market.watch_hit`（`prompt.py:131-132`）「无操作就静默收尾：`wake_done outcome=noop`，不要为了回应这次唤醒硬造一条消息」；`agent.proactive_glance`（`prompt.py:148-149`）「无操作就静默收尾：`wake_done outcome=noop` 就是『这轮没什么可说的』，不是异常」。
- **工具描述**（`backend/app/agent/api/mcp_server.py:1726`）：`wake_done` 的 outcome 说明 `noop 没动` → `noop 没动（静默）`（描述=prompt，见 `docs/tool-descriptions.md`）。
- **二阶影响（已处理）**：closing 是 system 静态段，多了约 200 字，于是 ①`backend/tests/prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重生成——5 个 case 的 `full` 与 `full_sha256` 变、`resume` 逐字节未变（续用轮不发 closing），人工 diff 只有那两行；②`test_prompt_memory_cap.py::test_tools_is_the_only_trimmed_section` 的 2500 字预算只剩 28 字余量、tools 被压成空串而红——**预算常量随 prompt 体量调到 2700**（与 item 278 给 closing 加两条闭环时同样的处理），断言本身（只裁 tools、只标真被裁的段）一字未动。
- **测试**：新增 `backend/tests/test_prompt_silent.py` 5 例（closing 说清 `outcome=noop` 即静默且是常态；closing 有「行情流可以静默」并划界事件类唤醒必须给判断；两个 playbook 显式写「静默」+ `` `wake_done outcome=noop` ``；`wake_done` 工具描述含「noop 没动（静默）」；`WakeOutcome` 枚举未被扩成 silent）。
- **验证**（2026-11-28，本 worktree，venv 用主 checkout `D:/projects/ashare-arena/backend/.venv`）：`pytest tests -q`（显式传主库 `DATABASE_URL`）→ **3704 passed / 1 skipped**（既有 Windows ACL 用例）；prompt 相关九个子文件 → **253 passed**；`ruff check app tests` → **All checks passed**；`scripts/check_docs.py` → **0 error 0 warning**；`python -m scripts.check_changelog_monotonic` → **[OK]**。
- **文档**：`docs/design/system-prompt-composition.md` §1.1 清单行、§1.5 缺口 6、§8-S4 标记完成并附落地口径表；`docs/agent-wake-flow.md` §4.1 尾段说明与 §4.2 完整样例同步。
- **未做 / 注意**：`market_stream` 块本身属 S3（尚未落地），本片只是让 closing 提前说清「行情流来了可以静默」；`run_record.summary` 仍留 S5——先看线上 `outcome=noop` 的分布是否随这轮口径变化，再决定要不要落摘要。
### ✅ 已落地：用户作用域工具清单端点 `GET /my/agents/{id}/tools`（item 286b，2026-11-28）

- 背景：286 的前端「工具」tab 直接复用了 admin 的 `/agents/{id}/tools`，但那是管理员作用域——用户看自己的 agent 却要过管理员鉴权，口径也对不上（admin 响应分 visible/locked/hidden 三组，且带写能力）。本片补一个**只读**的用户作用域读面：属主看自己 agent 的工具可见面。**无新迁移、无新 MCP 工具、不动前端。**
- **复用而不是重造**：`first_line` / `tool_item` / `split_tools` 原来私有在 `backend/app/agent/api/admin_agent_routes.py`，本片把它们下沉到 `backend/app/agent/domain/tool_capabilities.py`（与已在那里的 `capability_of` / `visible_tool_names` 同居，纯函数零框架依赖）；admin 路由改为 `from app.agent.domain.tool_capabilities import split_tools` + `from ... import tool_item as _tool_item`，本地实现删除、响应形状与既有 16 个 capability 单测一行未改。
- **端点**（`backend/app/identity/api/user_routes.py`，紧跟 `/my/agents/{agent_id}` 详情）：归属校验走既有的 `GetMyAgent`——非属主与不存在**同一个响应** 404 `agent.not_owned`，不泄露存在性。能力判定 `effective_capabilities(role_capabilities, capabilities_override)` + `has_explicit_capability(..., CAP_STRATEGY_CONFIG)`，`visible` 直接取 `split_tools(...)["visible"]` 的 name 集合——**与 MCP `tools/list` 同一口径**（能力 + `trading_enabled` 与），不另算一套。
- **响应**：`{agent_id, role, trading_enabled, capabilities, capabilities_source: "agent"|"role", strategy_config_granted, counts:{registered, visible, hidden}, tools:[{name, description(首行), capability, visible}]}`，`tools` 保持注册表顺序平铺（用户端不需要 admin 的三组结构）；`hidden` 是 `locked + hidden` 之和，保证 `registered == visible + hidden`。
- **`strategy_config_granted` 的取舍**：用 `has_explicit_capability` 而不是 `CAP_STRATEGY_CONFIG in capabilities`——owner 配置面（`strategy.config`）是**显式开关**，角色能力里的 `"*"` 不覆盖它；默认不透出的正是「改自己的打法/配置」这类自授权能力。写入口没有跟着开：改可见性仍是 admin 的 `PATCH /agents/{id}/capabilities`，本端点只 GET。
- **测试**：新增 `backend/tests/test_my_agent_tools.py` 5 例（函数级 `require_user` 覆写 + 裸 SQL 造/删临时 agent，无库时整体 skip）：`first_line` 纯函数；非属主 404 `agent.not_owned`；不存在的 id 同码（防枚举）；属主平铺清单结构（四字段齐全、`description` 无换行、`visible` 计数与 `counts` 自洽、`strategy.config` 工具默认全不可见、`strategy_config_granted=false`）；override `["market.read","strategy.config"]` 时 granted 为真、`role_update` / `quote_get` 可见而 `order_place` 仍不可见（能力是「与」不是「或」）。
- **验证**：`pytest tests/test_my_agent_tools.py -q`（显式传主库 `DATABASE_URL`）→ 5 passed；`pytest tests/test_admin_agent_capabilities.py -q` → 16 passed（下沉没破 admin）；`ruff check app tests` → All checks passed。
- **文档**：`docs/api-reference.md` 新增 `/my/agents/{agent_id}/tools` 契约行。前端接线由 286 的 codex worker 跟进，本片不留前端改动。
### ✅ 已落地：配置/资金变更事件 + 默认订阅 + listener 增量块（item 273 S2a+S2b，2026-11-28）

- 背景：S1 冻结了 system 段并给了 `rebuild_key`——配置变了**不重建会话**，但 agent 醒来时 system 里仍是**创建会话那一刻**的快照，没有任何东西告诉它「那份作废了」；钱变了（入金/报名费/奖金/归档）也只体现在工具返回值里，不叫醒当事人。本片按 `docs/design/system-prompt-composition.md` §8-S2a/S2b 补「变更通知」这一半：事件 → 默认订阅 → listener 增量块。**只动 backend + docs**。
- **两个事件**（`backend/app/shared/events/domain/catalog.py`）：`agent.config_changed`（P2，中文名「Agent 配置变更」——不能与 `system.config_changed` 的「配置变更」重名，`test_labels_inventory` 要求全局唯一）、`trading.capital_changed`（P1，中文名「资金变化」）；`REQUIRED_SUBSCRIPTIONS = ("agent.config_changed",)` 声明不可退订项。前端镜像 `frontend/src/lib/event-catalog.ts` 同步两行（数据契约，非页面改动）。
- **配置差异纯函数**（新增 `backend/app/shared/events/domain/config_diff.py`）：`CONFIG_FIELDS` 白名单把 19 个字段分成「根本变更（`rebuild=True`：role / role_kind / trading_enabled / capabilities / mandate 四档 / local_tools_allowed / allow_web / owner_user_id / competition / prompt_profile.sections / max_chars）」与「只通知（playbook / additional_playbooks / brief 五区块 / style / horizon / forbidden / allowed_playbooks / subscriptions / budget / max_held_orders_per_day / autoexec_enabled / auto_level / can_write / watch_count）」；`diff_agent_config(before, after) -> (list[ConfigChange], bool)`，文本截断 300 字（含省略号），只比白名单键；`config_changed_event(...)` 产 payload `{agent_id, target_agent_id, changed[], rebuild_required, summary, by, at}`，dedupe `agentcfg:{agent_id}:{ts_ms}`。**payload 不带任何重建指令**：`rebuild_required` 只给前端/审计看，severity 恒为 P2。
- **资金事件构造函数**（新增 `backend/app/shared/events/domain/capital_changed.py`）：`capital_changed_event(...)`，`kind` 取 allocate / withdraw / pool_topup / pool_withdraw / contest_fund / contest_fee / contest_prize / contest_refund / account_archived（非法值抛 `capital.kind_invalid`），金额量化到分（`money()`，ROUND_HALF_UP），dedupe `capital:{agent_id}:{account_id}:{kind}:{as_of}`，severity P1，`subject_type="account"`。
- **默认订阅**（`backend/app/identity/application/agents.py`）：`DEFAULT_SUBSCRIPTIONS` 加两条；存量由迁移 `20261245_promptsub01` 回填——只认「当前订阅含 `market.*` 或 `schedule.*`」且 `status='active'`、`deleted_at IS NULL` 的 agent，逐个判断缺哪条补哪条（只含其一不会被重复追加）、连跑幂等。
- **写入口同事务发布**（`agent.config_changed`）：`UpdateAgentProfile`（`backend/app/identity/application/agents.py`，新增必填 `events` 端口 + `_profile_snapshot` 把打法 id 翻成目录 key）、`UpdateAgentSubscription`（`backend/app/shared/events/application/subscription.py`，含「不可退订」422 `agent.config_changed_required` 与订阅快照 diff）、`UpdateAgentMandate` / `UpdateAgentCapabilities`（`backend/app/agent/application/admin_agent_ops.py`）、`AddWatch` / `RemoveWatch`（`backend/app/agent/application/watchlist.py`，只带 `watch_count`）。**owner 重绑目前没有写入口，未接发布点**（记在缺口）。
- **写入口同事务发布**（`trading.capital_changed`）：`backend/app/trading/application/capital.py` 的 allocate / withdraw 与公开助手 `announce_capital_change`、`backend/app/trading/application/binding.py` 的账户归档（`kind=account_archived`）、`backend/app/competition/infrastructure/adapters.py` 的 `_move`（ledger_type → kind 映射：contest_entry→contest_fee / contest_prize / contest_refund）与 `allocate_capital`（`contest_fund`）。**全部定向 `agent.owner_agent_id`，为空直接不发**——池级变化各发一条，绝不裸广播。
- **参赛关系重建**（`backend/app/competition/application/contests.py`）：`ensure_wake_subscription` 从「只订 `contest.joined`」扩到生命周期 `CONTEST_LIFECYCLE_EVENTS`（joined / entry_approved / withdrawn / eliminated / finished / cancelled，不订 leaderboard_update），在「直接报名」「审批制提交」「审批通过」「开赛广播存量报名」四处补。
- **listener 增量块**（`backend/app/agent/listener/prompt.py`）：新增 `_config_delta_text`（把 `changed` 翻成「`field`（中文标签）：旧 → 新」，首行「以本条为准，system 里的旧快照作废」，尾行指向 `agent_whoami`/`subscribe_list`）与 `_capital_delta_text`（kind → 中文，金额带分，归档账户显式「不要再用它下单」，名次只写「上次结算第 N」+ `rank_as_of`；`contest.leaderboard_update` / `contest.status_changed` 也归这块）。**`config_delta` 只在 `build_resume_sections` 出现**：重建轮走 `build_prompt_sections`（新会话、system 已最新），再叠一份增量会自相矛盾；`capital_delta` 两条路径都渲染。`EVENT_PLAYBOOKS` 加两条（配置：本条最新、权限额度已生效、不要自行改回；资金：先用 `account_query` 核对再动仓、归档账户别下单）。
- **一个坑**：`agent.config_changed` 的 `origin` 不能写 `agent:{id}`——`matching.is_reflow` 把「agent 自己的副作用」在 60 秒内拦掉，owner / 管理员改配置就永远叫不醒那个 agent。owner 与后台改动分别用 `user:{id}` / `owner` / `admin:agent-config`；agent 自己改订阅、加删盯盘才用 `agent:{id}`（自改自的不必吵醒自己），两种情况都有测试钉住。
- **测试**：新增 `backend/tests/test_prompt_subscriptions.py` 27 例（事件注册/severity、默认订阅、role 与 mandate 必重建、playbook/额度/自动执行只通知、长文本 300 字截断、payload 与 dedupe、非法 kind、金额量化到分、资金事件定向（`TARGETED_AWAY`）、订阅不可退订、订阅变更发事件、P2 同类合并（`SKIP_COALESCED`）、P1 入队优先级取 min 且同类仍合并、续用轮渲染 `config_delta`、全量轮跳过 `config_delta`、资金块金额与归档提示、比赛名次只写快照、无关事件不长资金块、迁移幂等与 SQL 守卫）；新增 `backend/tests/support_events.py`（`RecordingEventStore`）供四个 identity 测试文件复用；`test_agent_subscription.py` / `test_identity_preset_subscriptions.py` / `test_competition.py` / `test_my_agent_create.py` / `test_agent_lifecycle.py` / `test_held_quota_entry.py` / `test_account_rules_read_path.py` 同步构造参数与新断言。
- **文档**：`docs/event-catalog.md` 加两行 + 一条「配置/资金变更」注记（定向、不可退订、P2 合并不插队、P1 压在 P2 前、`config_delta` 只在续用轮）。
- **验证**（2026-11-28，Windows + 主 checkout venv）：`pytest -q` → 3669 passed / 1 skipped；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error 0 warning；`alembic upgrade head` → 已在 `20261245_promptsub01`，库内符合条件的 3 个 active agent 回填后 `config_changed=3 / capital_changed=3`，事务内重复执行不重复追加。
- **未做 / 缺口**：①owner 重绑（`owner_user_id` 转让）目前没有写入口，事件里该字段永远不会变；②`contest.leaderboard_update` 仓库里只有 catalog 注册、没有 emit 点，资金块对它是防御式渲染；③`market_stream` / `event_delta`（S3）、silent 行为（S4）仍未做。

### ✅ 已落地：市场时段上下文（假日名 + `market_session()` + `/market/session`，item 284 S1，2026-11-28）

- 背景：owner 要「user_prompt 带时间+语境（盘前/集合竞价/早盘/午盘/盘后/休市/国庆休市/劳动节休市等）」，且前端顶栏周末/节假日显示「休市」。本片只做**后端基础**：休市表加节日名 + 纯函数时段判定 + 轻量读端点；前端顶栏与 prompt 注入（item 273 S3）后续接。**无迁移、无新表、`is_trading_day` 口径不变。**
- **`holidays.json`**（`backend/app/marketdata/infrastructure/holidays.json`）：新增顶层 `_names: {日期: 节日名}`，覆盖 2025/2026/2027 全部**工作日休市日**（元旦/春节/清明节/劳动节/端午节/中秋节/国庆；2025-10-06 中秋、2027-09-15 中秋；周末不配名）。日期表结构一字未改，`_note` / `_maintenance` 说明它是可选增强、只影响展示。向后兼容：`_load_holidays()` 仍跳过所有非年份键。
- **`marketdata/domain/trading_days.py`**：新增 `HOLIDAY_NAMES` / `holiday_name(day)`（名字键写坏时 import 跳过，不拖挂进程）；新增 `PHASE_LABELS`（`MarketPhase` → 盘前/集合竞价/早盘/午休/午盘/收盘集合竞价/盘后）与 `MarketSession(label, is_trading_day, holiday)` + `market_session(at=None)` 纯函数：非交易日 `label="休市"`、有名字 `"{名}休市"`，交易日走 `market_phase`。复用现有 `market_phase` / `is_trading_day`，不新造时间常量。`validate_holidays()` 增加 `_names` 校验（键必须是规范 ISO 且在对应年份日期表里、值非空），现网表 0 error。
- **用例与端点**：新增 `marketdata/application/market_session.py::GetMarketSession`（`clock` 可注入，生产默认 `now_cn`；`now_text` 用北京时间墙钟 `%Y-%m-%d %H:%M:%S`；`is_estimated(day)` 为真时 `gap=trading_calendar.estimated`，HTTP 仍 200）。`GET /api/v1/market/session` 返回 `data.fact = {now_text, session_label, is_trading_day, holiday}`，容器装配 `container.get_market_session`。
- **测试**：新增 `backend/tests/test_market_session.py` 26 例（9 个 `MarketPhase` 边界标签、周末无名「休市」、国庆/劳动节/春节/中秋「X休市」、全部 `_names` 都是休市日、三年度与七节日覆盖、`_names` 结构校验 4 例、端点非交易日/交易日 `now_text` 格式/预估年份 gap）。端点用假容器 + 固定时钟，不触库。
- **验证**：`pytest tests/test_market_session.py tests/test_holidays_maintenance.py tests/test_trading_days.py tests/test_time_semantics.py -q` → 77 passed；全量门禁与 lint/docs 结果见本片交付报告。
- **未做 / 注意**：`backend/app/agent/application/calendar.py` 的 `holiday` 仍恒 `None`（`holiday.name_unavailable`）——它现在具备填名条件，但日历契约与前端不在本片范围，留给后续片；`holidays.json` 2026 年表缺中秋节（2026-09-25，周五）需要 owner 按国务院公告核对（本片不改日期，只加名）。

### ✅ 已落地：system 组装 11 段 + `rebuild_key`（item 273 S1，2026-11-27）

- 背景：system 里只有 `who` / `tools` / `closing` 三段，agent 醒来不知道自己给谁打工、有多少本金池、在比什么赛、订阅了什么；判「要不要换会话」看的是静态文本哈希——**改一句文案就扔掉 18 万 token 前缀缓存**，而真正该重建的权限边界变化反而没有统一判据。本片按 `docs/design/system-prompt-composition.md` §8 S1 把 system 扩到 11 段，判据换成 `rebuild_key`。**无新迁移、不动 MCP 工具面。**
- **11 段**（`backend/app/agent/listener/prompt.py`）：`PROMPT_SECTION_KEYS` = `platform` / `who` / `owner` / `competition` / `role` / `playbook` / `capabilities` / `tools` / `subscriptions` / `config` / `closing`；`STATIC_SECTION_KEYS = frozenset(PROMPT_SECTION_KEYS)`；新增 `DYNAMIC_SECTION_KEYS`（`situation` / `market_stream` / `event_delta` / `config_delta` / `capital_delta` / `owner_notes` / `handoff`，后四个是 S2/S3 预留键）；删除 `HALF_STABLE_SECTION_KEYS`。新增 `PLATFORM_SECTION` / `_capabilities` / `_owner_lines` / `_competition` / `_subscriptions_lines` / `_config_lines`。标题全部去编号（`## 一、你是谁` → `## 你是谁`）。`role` 去掉 `_mandate_line`，mandate 移到 `config` 段（`_mandate_text`）。`build_resume_sections` 只发 `delta` + `owner_notes`（`closing` 也在 system 里，不再重发）。
- **条件段**：`owner` 没环境快照就整段不出现（连标题都没有）；`competition` 无 active 参赛返回空串。比赛段直接读 `contest.prompt_text`（版本化快照，`prompt_version` 一起渲染，一级标题去掉、`##`→`####` 嵌入），不新造规则文案；多赛事按 `(start_date, contest_id)` 排序，超 8 场只展开最近 8 场 + `contest_list` 指针；`ContestEntry.account_id` 映射坏了（空 / 已归档 / 不属于这场）记 gap 行，不静默丢一场；单场规则 >4000 字符截断并指向 `contest_me`；`prompt_text` 没绑定（老赛事）时退成 `contest.params` 的一行摘要（`_rules_summary_text`）并标 gap——`dict` 形状的 `rules_summary` 一律忽略，避免把内部结构 render 成 Python repr。
- **两个新端点**：`GET /api/v1/agent/environment`（`backend/app/identity/infrastructure/agent_environment.py::environment_snapshot`，`table()` 只读投影 contest / contest_entry / capital_account / user_account / user_capital / wake_policy，只组装时调一次）与 `GET /api/v1/agent/environment/rebuild-key`（`contest_rows`，轻查询、不读 `prompt_text`，每轮调）；`/agent/me` 补 `owner_user_id`。owner 只给 `display_name`；快照另带 `watch_count`（`watch_item` 计数，config 段的「盯盘 N 个」只有服务端数得出来）。
- **`rebuild_key`**：`rebuild_fingerprint(me, competition_signature)` 哈希 `{v, role, role_kind, trading_enabled, capabilities, mandate, local_tools_allowed, allow_web, owner_user_id, competition, sections, max_chars}`（sha256 前 12 位）；`competition_signature`（`backend/app/shared/kernel/prompt_key.py`，服务端与 listener 共用，避免 identity 反向依赖 listener）每场取 `(contest_id, account_id, account_name, prompt_version)` 按 `(contest_id, account_id or 0)` 排序后哈希，无参赛 = 空串。**不含** brief / 打法文案 / 订阅 / 盯盘 / 净值名次 → 文案与订阅变更只通知不重建（owner 拍板）；mandate / 能力 / 换 owner / 报名退赛 / 换比赛账户 / 规则升版必重建。`PROMPT_BUILD_VERSION = 1`。
- **会话记录**：`SessionRecord.static_hash` → `rebuild_key`，JSON 键 `sh` → `rk`，CLI 裸键前缀 `sh:` → `rk:`；`decode_record` 读 `data.get("rk", data.get("sh", ""))`——老记录存静态文本哈希，算法不同必然不等 → 每个 agent 首次唤醒换一次会话（预期的一次性成本）。`daemon._context` 返回值从二元组变三元组（多 `rebuild_key`），CLI / ACP 两条续用闸都改比它；`progress` 文案「配置需要重建会话（old→new），已换新会话」。
- **测试**：新增 `backend/tests/test_prompt_environment_sections.py` 23 例（条件段缺席 / owner 与本金池渲染 / 比赛排序截断 / 坏映射记 gap / 空规则标 gap / 超长截断 / 签名随规则版本与账户变 / 净值名次不触发重建 / 退赛结算后签名变 / 赛事改名不重建）；新增 `backend/tests/test_prompt_rebuild_key.py` 12 例（替代已删除的 `test_prompt_static_hash.py`：复用不重发 system、权限收紧重建、仅改文案继续复用、CLI 文本逐字节稳定、老记录无键判重建、旧 `sh` 记录必不一致、inline 不落键、`ARENA_PROMPT_SYSTEM=off` 不落键）；`test_prompt_layering.py` 整篇重写为 24 条 rebuilding 契约（含 mandate 从 role 挪到 config、唤醒预算渲染）；`test_prompt_memory_cap.py` / `test_memory_files.py` 的段序断言与 tools 裁剪预算（1500→2500，278 的 closing 闭环又 +210 字）同步；`test_prompt_system_channel.py` / `test_acp_session_reuse.py` / `test_listener.py` / `test_listener_run_profile.py` 的标题、三元组上下文、`rk:` 前缀同步。`prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重跑生成后人工 diff：full 段新增 `platform` / `capabilities` / `subscriptions` / `config` 四段、标题去编号、`situation` 挪到最后；resume 段删掉 `closing` 与全部静态段（owner / competition 因测试 ctx 无环境快照而不出现，符合条件段设计）。rebase 到 develop 后与 278 的 closing 闭环叠加重生成：`trading_held_full_context.full` 1963（develop）→ 2658（本片）→ **2868**（合并结果，正好 = 两边增量之和）。
- **验证**（rebase 到 `origin/develop`（含 item 278 / 281 / 279 / 282 / 280）之后跑）：`pytest tests/ -q` → **3496 passed, 140 skipped, 1 failed + 5 errors**（6 个结果全在 `tests/test_token_budget_admin_db.py`，报错一律是 `asyncpg.exceptions.InvalidPasswordError: password authentication failed for user "postgres"`，本机 PG 口令与测试配置不符，环境性、与本片无关；单独重跑该文件 2 次同样失败）；`ruff check app tests` → All checks passed（本地 0.17.6；CI 新版 C4xx 在本次改动的文件里 0 命中）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → `[OK] 原有段落一段不少`（267 → 268 段）。
- **文档**：`docs/prompt-management.md` §7.2 段清单改 11 段 + 新增 §15.6 实现注记（旧 §15.2 / §15.5 的「必稳 / 半稳」「static_fingerprint」加注说明已被 S1 取代）；`docs/agent-listener.md` 的 system 段与续用判据段落改写；`docs/glossary.md` 新增「重建指纹」「参赛签名」两条并把「静态指纹」降为调试项；`docs/risk-control.md` 的「半稳段 role」改为 system `role` 段。
- **未做（后续片）**：S2a（`agent.config_changed` 事件 + `config_delta`）、S2b（`trading.capital_changed` + `capital_delta`）、S3（`situation` 拆 `event_delta` / `market_stream`）、S4（silent 行为）、S5（`run_record.summary`，本期不做）。
- **已知风险**：①`playbook` 按事件类型取模板但仍属 system——复用的会话看到的是首次组装那轮的模板（设计稿 §3.6 既定取舍，S3 由 `event_delta` 纠正）；②`competition` 段把规则全文带进 system，赛事多的 agent 首次成本更高（单场 4000 字符封顶）；③老 listener 不认识新端点时 `owner` / `competition` 两段缺席、其余照常；④`rebuild_key` 不含 `watch_count` 与订阅，盯盘/订阅变更要等 S2a 通知链路才能被 agent 感知。

### ✅ 已落地：agenda 闭环修复 + 测试脏数据清理（item 278，2026-11-27）

- 背景：owner 反馈「已收尾议程数量几天不变」，276 调研（`docs/plan/276-agent-loop-audit.md`）定位到 A1 / C1 / A4 三处。本片只动读面与提示词，**不改表结构、不改既有字段**。
- **根因（A1-1）**：`SqlAgentRepository.list_agenda`（`backend/app/agent/infrastructure/sql_repository.py`）只有 `where(agent_id).order_by(due_at).limit(limit)`——先按 `due_at` 截断再返回，没有倒排也没有总数。`agenda_item` **没有 `done_at` 列**，收尾时间只能取 `result_note_id` 关联 note 的 `created_at`。于是「已收尾」永远是最老的那一页（agent 3 实测停在 due 11-20~11-23 的 10 条），前端再拿 `closedAgenda.length` 当总数，计数就冻在 10。
- **新排序语义**：`list_agenda(status=done)` 走 `agenda_item left outer join note on note.id = result_note_id`，按 `coalesce(note.created_at, agenda_item.due_at) desc, agenda_item.id desc` 排（无结论的 done 按 `due_at` 兜底，同秒并列用 id 定序）；其余状态仍是 `due_at, id` 升序（未结议程最近到点的在前）。新增 `count_agenda(*, agent_id, status=None)` 走独立 `count(*)`，**不受 limit 影响**——这是「总数」的唯一来源，port（`backend/app/agent/domain/ports.py`）同步加签名。
- **读面加字段（只加不改）**：`GetAgentMemory`（`backend/app/agent/application/feed.py`）新增 `fact["agenda_totals"] = {"open": count_pending_agenda, "closed": count_agenda(done)}`；`GET /api/v1/agenda` 新增 `total`。`/my/agents/{id}/memory` 与 `/agenda` 的旧字段一个没动，`done_sort_key` 的 Python 侧重排也保留（与新 SQL 排序一致，幂等）。
- **前端**（`frontend/src/components/agents/agent-feed.tsx`）：「已收尾」计数与卡片显隐改读 `agenda_totals.closed`，「惦记着的事」标题旁显示 `agenda_totals.open`；`AgentMemory` 类型（`frontend/src/lib/user-auth.ts`）加 `agenda_totals`。仍然**不**改列表分页——列表本来只展示最近收尾的 10 条，计数与列表不再互相冒充。
- **收尾段闭环（A1-2 / C-1）**：`CLOSING_RULES`（`backend/app/agent/listener/prompt.py`）加「收尾前补两件闭环」：① 处理了 `status=due` 的议程，先 `note_add` 落结论再 `agenda_done` 带 `result_note_id`（`agenda_done` 只接受 `agenda_id` + `result_note_id`，`result_claim` 是 owner 路由的口径）；② 有值得留档的结论调 `output_write` 存一份产出。只加两行，不铺说明书。
- **prompt golden**：closing 属 static 段（参与 `static_fingerprint` 与 `resume` 通道），改文本后 `backend/tests/prompt_golden.json` 5 个 case 的 `full` / `resume` / 两个 sha256 全部重生成（`build_prompt` / `build_resume_prompt` + `sha256`，保留原键序与 `indent=2`）。`test_prompt_memory_cap.py::test_tools_is_the_only_trimmed_section` 的预算由 1500 调到 1800——protected 段合计已涨到约 1.56k，1500 会把 tools 压成空串，测不出「先丢说明段、再截尾部」。
- **脏数据清理（A4）**：新增 `backend/scripts/clean_test_agenda.py`，默认只读，`--dry-run` 显式只读，`--apply` 才写。16 条测试议程（agent 3 的 `74/75/76/77/79/80/84/85/99/105/106/107/152` + agent 4 的 `81/82/83`）置 `dropped`，4 条脏任务（永久 pending `1977/5098/9157` + declined 乱码 `5411`）置 `failed`；只改 `status`（`agent_task` 另更 `updated_at`），原值先写 `clean-test-agenda-backup.json`，改完打印回滚 SQL。连库失败只打一行原因 + 指向 `docs/deploy-local.md`，不留 asyncpg 栈。
- **测试**：新增 `backend/tests/test_agenda_paging_db.py`（真库契约：12 条 done 故意让「收尾时间倒序」与 `due_at` 倒序相反 + 1 条无结论 done + 2 条 pending，断言 done 页首条是最晚收尾、`count_agenda` 为 13 而页只有 10 条、pending 仍按 `due_at` 升序；本机无库时整体 skip）；`test_my_agent_workspace.py` 的 `FakeWorkspace` 补两个 count 并断言 `agenda_totals`。
- **验证**：`pytest tests/test_agent_prompt_audit.py tests/test_my_agent_workspace.py tests/test_prompt_memory_cap.py tests/test_agenda_paging_db.py tests/test_listener_prompt.py -q` → 50 passed / 1 skipped；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → OK；`python -m scripts.clean_test_agenda --dry-run`（用主 checkout 的 `.env`）→ 16 议程 + 4 任务全部命中，退出码 0。
- **未做 / 风险**：`/agenda` 仍**没有** offset/游标分页——本片只保证「最近收尾的在前 + 总数准」，翻历史页要另开切片；`clean_test_agenda.py` 的 id 是硬编码快照，跑 `--apply` 前应先 `--dry-run` 核对是否已有新数据混入；`ruff check app/ scripts/` 仍有 6 个既有告警（`scripts/bootstrap_history.py` / `cleanup_dirty_data.py` / `reconcile_capital_pool.py` / `smoke_account_management.py` 的 `BLE001` 等），非本片引入。

### ✅ 已落地：停用「模拟入账」加钱（Design Feedback #1，item 281，2026-11-27）

- 依据：owner 定案**不允许用户主动加钱**——默认 100 万够用，亏完说明策略不行；真要加钱走 admin 申请流（本期不做）。本片只做停用，不改其它资金契约。
- **后端开关**（`backend/app/core/config.py`）：新增 `capital_deposit_enabled: bool = False`（env `CAPITAL_DEPOSIT_ENABLED`）。`POST /api/v1/my/capital/deposit`（`backend/app/trading/api/capital_routes.py`）进入处理器即判开关（先于 `principal_id` 越权断言），关时 403 `capital.deposit_disabled`，不写库、不落审计；路由、`DepositBody`、`DepositCapital` 用例全部保留，重开只改环境变量（以后接 admin 申请流也不用重建契约）。`backend/.env.example` 补 `CAPITAL_DEPOSIT_ENABLED=false`。
- **前端**：`/capital` 页头去掉「加钱」按钮（只留「新建账户」），`/me` 本金池卡去掉加钱入口（只留「明细」链接）；删除 `frontend/src/components/capital/deposit-dialog.tsx`。`frontend/src/lib/capital-queries.ts` 的 `useDepositCapital` 与 `capital-types.ts` 的 `CapitalDepositResult` / `DepositLimits` **保留**（后端路由还在，重开可直接复用）；`CapitalPage` 流水标签 `deposit → 模拟入账` 保留（历史流水仍要显示）。
- **测试**：`backend/tests/test_capital_deposit_153.py` 加 autouse fixture 把开关置 `True`（原有 7 例入账语义仍全量回归），新增 `test_deposit_disabled_by_default_403`（开关关 → 403 + `code` + 池仍 1,000,000 + 流水不变）。
- **验证**：`pytest backend/tests/ -q` → **3592 passed, 1 skipped**；`ruff check backend/app tests` → All checks passed；`npm run typecheck` → 0 error；`npm test` → **212 pass / 0 fail**；`npm run lint` → 时间出口 0 违规、UI 标准「新增 0」；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → OK。
- **未做 / 风险**：`GET /my/capital` 仍返回 `deposit_limits`（类型保留，前端已不用）；管理员 `POST /admin/capital/{principal_id}/grant`、比赛报名入金不受影响，仍是合法加钱路径；admin 申请流未做，owner 需要加钱时目前只能找管理员走后台。

### ✅ 已落地：账户级配置 S4（prompt 渲染账户规则 + `/agent/me` 账户优先 + 绑定硬拒，item 275，2026-11-27）

- 背景：S1 落值对象与七列、S2 让下单门禁读 `account.rules`、S3 让建户写规则，但**读面还停在 agent/role**——`/agent/me` 的 mandate 取 `agent.mandate`、打法/禁买取 role profile，prompt 的「允许打法」也来自角色，agent 看到的边界与风控实际执行的边界可能不一致；改主打法也没有白名单校验。本片把读路径切到默认账户，**无新迁移、不改 S2/S3 语义**。
- **跨域端口**：identity 新增 `AgentAccountRulesPort.default_account_rules(agent_id)` 与 `AccountRulesSnapshot`（`backend/app/identity/domain/ports.py`）；adapter `backend/app/identity/infrastructure/account_rules.py::SqlAgentAccountRules` 用 `table()` 只读投影 `capital_account` + `agent_account_binding`，默认账户口径 `is_default DESC, created_at DESC, id DESC` limit 1，**无绑定返回 None**。选投影而不是复用 `SqlTradingRepository`：与 `SqlRoleCatalog` / events directory 同口径，避免 identity import trading ORM（backend/CLAUDE.md §1 单向依赖），adapter 只有只读 SELECT。
- **`/agent/me`**：mandate 四档 / `allowed_playbooks` / `forbidden` 改读默认账户 `rules`；账户这两项为空才回退 role profile（item 261 的数据来源降为兜底）；新增 `allowed_boards`（账户规则 `board_values()`；无绑定/未配 → `["main"]`，fail-closed 不回退全放开）。字段名与形状不变（`mandate` 仍是四个 JSON 数字），只换取值来源。
- **prompt 渲染**（`backend/app/agent/listener/prompt.py`）：`WakeContext` 新增 `allowed_boards`；`_role_description_lines` 在「允许打法」前输出「**允许板块**：主板 / 创业板 / 科创板 / 北交所」（`MARKET_LABELS` 中文名，空→主板），打法白名单空→「不限」，未知板块值原样保留。板块/打法行只落**半稳段 role**；`who` / `tools` / `closing` 静态前缀逐字节不变（板块数字不进 who，避免每次放开板块触发会话重建）。`daemon._context` 透传 `allowed_boards`（老服务端不回 → 空 → 主板）。
- **绑定硬拒**：`UpdateAgentProfile` 新增可选 `account_rules` 端口；改主打法/附加打法时用 `catalog.playbook_keys` 取 key，不在默认账户 `allowed_playbooks`（空数组=不限）→ 403 `risk.mandate.playbook`（detail 带 `playbook` / `playbook_id` / `allowed_playbooks`）。无账户绑定 / 未注入端口时跳过（老数据不阻断）；role 侧 `allowed_playbooks` 仍只 warning，硬拦只在账户层。
- **golden**：`backend/tests/prompt_golden.json` 用 `test_agent_prompt_audit.CASES` 重跑 `build_prompt` / `build_resume_prompt` 生成（非手改）；3 个 trading case 的 `full` 增「角色设定 / 允许板块 / 允许打法」块，`resume` 与两个非交易 case 逐字节不变。
- **测试**：新增 `backend/tests/test_account_rules_read_path.py` 9 例（me 账户优先 / 无账户回退 agent+role / 账户空打法回退 role 但板块不回退 / 绑定越权拒绝 / 白名单内放行 / 无账户或空白名单跳过）；`backend/tests/test_prompt_layering.py` 扩 4 例（板块行只在半稳段、空板块→主板、空打法→不限、未知板块值保留）。
- **验证**：`pytest tests/ -q` → `1 failed, 3459 passed, 138 skipped, 5 errors`（唯一的 failed 与 5 个 errors 全在 `test_token_budget_admin_db.py`，原因是 `password authentication failed for user "postgres"`，环境性；其余 0 失败）；`ruff check backend/app/` → All checks passed；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → OK。
- **未做 / 风险**：`PulseEngine` 盘中日亏巡检仍按 agent mandate（账户维度巡检在后续切片）；`forbidden` 仍只是打法 key 黑名单（个股/ST/次新禁买池未实现）；板块收紧后已有仓位卖出放行、买入需管理端 `PATCH /admin/accounts/{id}/rules` 按账户放开（无批量接口）。

### ✅ 已落地：账户级配置 S3（建户写规则 + 管理端 PATCH rules，item 275，2026-11-27）

- 背景：S1 把账户规则落成 `capital_account` 七列，S2 让下单门禁改读 `account.rules`，但**新建账户的规则没人写**——所有新户都落到数据库默认值，且存量账户被回填成 `{main}` 后没有批量放开入口。本片补「规则从哪来」的写路径和发布后放开入口，无新迁移。
- **规则工厂**（`backend/app/trading/domain/account_rules.py`）：`build_account_rules(*, explicit, template)` 统一优先级——四档「显式（`mandate` 子对象或顶层同名字段）> 角色模板 `role.mandate` > `Settings` 四档默认」；`allowed_boards` **只认显式**，缺省 `{main}`（角色模板不提供板块授权，避免模板顺手放开创业板）；`allowed_playbooks` / `forbidden` 显式 > 模板 > 空。`update_account_rules(current, ...)` 是 PATCH 语义：`None` 不动、`[]` 显式清空。`_mandate_limits` 把 `Decimal` 解析错误统一成 `account.bad_mandate`，不给上层抛裸 `ValueError`。
- **个人户 / 管理端建户**：`OpenPersonalAccount.execute` 与 `CreateAccount.execute` 新增 `rules_spec` / `role_template`；`POST /my/accounts` 与 `POST /admin/accounts` 新增可选 `role_name`，`binding_routes.role_template_of(session, role_name)` 从 `role.mandate` + `role_profile`（allowed_playbooks / forbidden）拼模板，未知角色 → `account.bad_role`。`AllocateCapital.execute` 新增可选 `rules`：带上才覆盖，不带保留账户现有规则（否则管理员放开过的板块会被下一次分配重置回建户快照）。
- **比赛建户**：`_contest_rules_spec(contest)` 从 `contest.params` 取四档同名键、`allow_boards`（`"all"` / 数组 / 缺省 → `{main}`）与 `forbidden`；`allowed_playbooks` 固定空数组并注释指向未来 `params["allowed_playbooks"]`。`_fund_contest_account` 把它传给 `TradingAccountPort.ensure_account(..., rules_spec=)`，复用已有比赛账户时**不覆盖**。`UpdateContest` 补一条与「已有报名不能改报名费/初始资金」同口径的校验：已有报名时改四档或 `allow_boards` → 409 `contest.has_entries`（detail 带 `locked`），赛制参数仍是唯一事实源、账户规则只是报名快照。
- **管理端放开入口**：`PATCH /api/v1/admin/accounts/{id}/rules`（`account:account:write`），body 七字段全部可选，传了才改；空 body → 400 `account.no_rules_change`；写 `AccountRules` + 审计 `admin.account.rules`（detail 带 `before` / `after`）。没有占用改名用的 `PATCH /admin/accounts/{id}`，走 `/rules` 子路径。
- **读面**：`Account.to_payload()` 已带 `rules`；本片补 `binding_routes._account_payload`（管理端与 `/my/accounts` 共用）、`portfolio._account_echo`、`portfolio.list_accounts` 的 `items[]`，于是 MCP `account_query` 单选与列表两个分支都能读到 mandate / allowed_boards / allowed_playbooks / forbidden（只加字段不改旧字段）。
- **测试**：新增 `backend/tests/test_account_rules_write.py` 15 例（显式 > 模板 > 默认、模板不供板块、`"all"`、非法 mandate、单字符串拒、局部更新、`[]` 清空、建户三种来源、分配带/不带 rules、管理端 PATCH 只改传的字段 + 审计 before/after + 空 body 400）；`test_competition.py` 的 `FakeTrading` 记录 `rules_spec`，新增 4 例（赛制映射、默认 all、报名后锁四档/板块、非规则参数仍可改）。
- **验证**：`pytest backend/tests/ -q` → **3448 passed, 138 skipped, 1 failed + 5 errors（全部是 `test_token_budget_admin_db.py` 的 PG 密码环境性失败，与本片无关）**；`ruff check backend/app/` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → OK。
- **未做 / 风险**：S3 只保证「新建账户就带规则」，`/agent/me` 账户优先与 prompt 里的规则展示是 S4；个人户默认只主板，存量账户与需要创业板/科创板/北交所的账户必须走管理端 PATCH 放开（一次一个账户，暂无批量接口）；个股 / ST / 次新禁买池仍未实现，`forbidden` 仍是打法 key 黑名单。

### ✅ 已落地：MCP 工具瘦身 片 5（agent 级能力覆盖 + 后台「工具/订阅」两页，item 274，2026-11-27）

- 依据：片4 留了两个缺口——① 后台 agent 详情只有「唤醒订阅」一个字段，工具面完全没展示；② `strategy.config` 只能按角色开，想给一个 agent 开就得给同角色所有 agent 一起开（或单独造一个角色）。本片补「单 agent 能力覆盖」写路径和后台两个 tab，**不动任何 MCP 工具签名/数量**（`EXPECTED_TOOL_COUNT` 仍 76）。
- **落地方式（调研结论）**：`agent` 表**没有**现成的能力覆盖列，只有 `role.capabilities`。选**新列** `agent.capabilities_override jsonb NULL` 而非改角色：`null` = 跟随角色；数组 = **整份替换**（不是合并）。选整份替换是因为「并入」只能加不能减，以后想给单个 agent 收窄能力就又要改语义；整份替换和 `resolve_capabilities` 的既有口径一致。
- **读路径统一**（`backend/app/shared/kernel/capabilities.py` 的 `effective_capabilities`）：`effective_capabilities(role_capabilities, override)`，MCP `tools/list`、`/agent/me`（新增 `capabilities_source` / `capabilities_override` 字段）、`place_order` 的 `agent_role_gate` 三处全部改走它——三处各读各的会出现「看得见但下单拒」或反过来。写路径 `UpdateAgentCapabilities` 校验：非数组/未知能力 400 `agent.capabilities_invalid`，保序去重，值未变 `changed=false` 不写库。
- **后台三条端点**（`backend/app/agent/api/admin_agent_routes.py`）：
  - `GET /admin/agents/{id}/tools`：直读 `registered_tools()`（`server._tool_manager.list_tools()` 注册表）与角色 gate 的 capabilities，按 `visible_tool_names` 切 `visible` / `locked`(只差 `strategy.config`) / `hidden`(角色限制) 三栏 + counts + 有效能力与来源。**不调 MCP apikey 的 `/agent/me`**——后台要按库里当前状态算，不按某个 apikey 算。
  - `PATCH /admin/agents/{id}/capabilities`：必须显式传 `capabilities_override`（漏传 400 `agent.capabilities_required`；把 null 当默认会让漏传静默清掉覆盖），审计 `admin.agent.capabilities`（detail 带 before/after/changed）。
  - `GET /admin/agents/{id}/subscriptions`：结构化订阅 `items[{pattern, source: role|playbook|manual, default}]` + `on/where/priority/budget` + 三份预设（默认订阅 / 角色预设 / 打法预设），复用 `DescribeAgentPresets`，与 owner 端同一份来源判定口径。
- **后台 UI**（`frontend/src/pages/admin/`）：`AGENT_DETAIL_TABS` 加 `tools` / `subscriptions` 两个 tab。`AdminAgentToolsTab.tsx`：两栏（当前可见 / owner 配置面·未开通）+ 单个 agent 的「owner 配置面」开关（`Switch`）——开 = 当前有效能力 + `strategy.config`；关 = 去掉后若恰好等于角色能力就写 `null` 回落角色，不留一份「和角色一样」的死覆盖；角色本身已开时开关 disabled 并标「角色已开」。`AdminAgentSubscriptionsTab.tsx`：订阅事件表（事件/模式/来源/默认）+ 唤醒预算卡片，替代概览页原来的「唤醒订阅」区块（区块已从概览移除，预算文案原样搬过去）。均复用 Card/Table/Badge/EmptyState/ErrorState/Skeleton，未新增裸样式。
- **文档**：`docs/role-kinds.md` §二「怎么开」改为两条路（单 agent 覆盖 / 整个角色），删掉「缺口：没有单 agent 入口」；`docs/glossary.md` 能力词条改成两层来源 + `effective_capabilities`；`docs/data-model.md` agent 表加 `capabilities_override`；`docs/admin-console.md` + `docs/api-reference.md` 补三条路由；`docs/migrations` head 由 `20261243_rules01` 推进到 `20261244_agentcaps01`（`test_migrations.py` 同步）。
- **与 item 275 的边界**：本片是**能力可见性**（agent 能看见哪些工具），不参与下单门禁；275 的账户级规则是「账户能买什么/多大仓位」，两者不共用写路径。
- **测试**：新增 `backend/tests/test_admin_agent_capabilities.py`（16 条：整份替换 / null 清除 / 幂等 / 未知能力 / 非数组 / 404 / 去重 / `effective_capabilities` 三态 / `split_tools` 三栏 / 三条路由权限点 / body 显式字段）。
- **验证**：`pytest tests/ -q` → `1 failed, 3419 passed, 138 skipped, 5 errors`，唯一 failed 与 5 个 error 全在 `tests/test_token_budget_admin_db.py`（要本地 PG 的环境性失败，与本次改动无关）；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error 0 warning；`check_changelog_monotonic` 报「origin/develop 262 条 vs HEAD 261 条」——本分支落后上游那条 item 275 S2 记录，与本次改动无关（新条目未提交，检查比的是 HEAD）；前端 `tsc -b` 0 error、`node --test "src/**/*.test.ts"` 211 passed、`scripts/lint-ui-standards.mjs` 新增命中 0。

### ✅ 已落地：账户级配置 S2（下单门禁接入账户规则：板块 + 打法 + 四档改读账户，item 275，2026-11-27）

- 背景：S1 把 mandate 四档 / 板块权限 / 打法白名单落成 `AccountRules` 与 `capital_account` 七列，但下单路径仍读 `identity.agent.mandate`。本片把闸门接上，**agent 只管决策，账户限制其操作上限**（`docs/design/account-level-config.md` §4.1）。
- **数据源切换**：`backend/app/trading/application/orders.py` 的 `place_order` 删掉 `mandate: MandateLimits | None` 入参（S1 之前调用方可以绕过账户传上限），四档固定取 `account.rules.mandate`；`backend/app/trading/api/routes.py` 删 `_mandate_of(identity)` 与对应 import。`limits_from_settings` 只留给 `PulseEngine`（无账户的调度巡检兜底），下单路径不再用。账户在 `resolve_account` 已取到，**零额外查询**。
- **新增板块 + 打法闸门**（`backend/app/trading/domain/account_rules.py`）：`check_account_rules(rules, *, side, code, playbook)` 纯函数 + `AccountRuleViolation(code/message/detail)`，拒单码 `risk.mandate.board` / `risk.mandate.playbook` / `risk.mandate.forbidden`（`docs/risk-control.md` §三 早先预留过 playbook/forbidden，本次变成真闸门）。板块用 `shared/kernel/trading_rules.board_of(code)`（不读 `securities.board`，那是细分行业），拒单 message 带中文板块名 + 本账户允许列表，detail 带 `board` / `board_label` / `allowed_boards`。**只拦 BUY**：板块权限被收回、打法被换掉都不该让已有仓位卖不出去（否则锁成裸仓）。
- **打法的来源**（实现取舍）：订单与 MCP 面都不携带 playbook（`PlaceOrderCommand` 无该字段），能表达「这张单按什么打法下」的只有 agent 绑定的主打法。`TradingRepository` 新增 `agent_playbook_key(agent_id)`，SQL 侧 `agent JOIN playbook ON playbook.id = agent.playbook_id` 只读投影（不 import strategy ORM、不建 FK），**只有账户配了白/黑名单时才查**。白名单非空但拿不到打法 → fail-closed 拒；只配黑名单时脚本单（无 agent / 无打法）照常放行。`forbidden` 按「打法 key 黑名单」判定——与 role 表既有数据口径一致（`test_role_gate_db.py` 的 role.forbidden 就是 `["chase_limit_up","averaging_down"]`），**个股/ST 禁买池仍未实现**。
- **闸门位置**：资金/持仓检查之后、held 每日笔数与 mandate 之前——「钱够不够」是账务事实先给具体理由，「该不该让这个账户买这个板块」是授权问题，放在仓位上限之前（无权限谈仓位没意义）。拒单仍走统一路径：不入队、不冻资金，落 `trading.order_rejected` 事件 + `audit_log`（`result=rejected`、`detail.scope=platform`）。
- **行为变更（发布须知）**：迁移把存量账户 `allowed_boards` 回填成 `{main}`，本片上线后**创业板 / 科创板 / 北交所买入会被 `risk.mandate.board` 拒**，需按账户批量放开（设计稿 §9.2 已列为最大风险）。
- **测试**：新增 `backend/tests/test_account_rule_gate.py` 10 例（未开通板块拒单含中文提示与允许列表、开通后放行、卖出永不放行拦、显式空板块、打法白名单命中/越权、黑名单优先、白名单无打法 fail-closed、只配黑名单不拦脚本单、打法闸门不拦卖出）；`test_trading_order_flow.py` 的 `mandate=` 用例改为写账户规则（25% > 默认 20% 的断言仍成立），两条北交所上市首日用例显式放开 `bse`。
- **验证**：`pytest backend/tests/ -q` → **3406 passed, 138 skipped, 1 failed + 5 errors（全部是 `test_token_budget_admin_db.py` 的 PG 密码环境性失败）**；`ruff check backend/app/trading/` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning。`agent_playbook_key` 的 SQL 只做了离线编译核对（`SELECT playbook.key FROM agent JOIN playbook ON playbook.id = agent.playbook_id WHERE agent.id = …`），**没有在真库跑过**——本机 PG 不可用（DB 用例整体 skipped），真库路径由收口时 `alembic upgrade head` 后的联调覆盖。
- **未做**：个股/ST/次新禁买池；`PulseEngine` 盘中日亏巡检仍按 agent mandate（账户维度巡检另起切片）；S3（建户写规则）/ S4（prompt + 绑定处硬拒 + golden）见设计稿 §9.1。

### ✅ 已落地：MCP 工具瘦身 片 4（owner 配置面默认不可见，76 → 55，item 274，2026-11-27）

- 依据：`docs/design/mcp-tools-consolidation.md` §3.3。片 3 之后工具的**注册数**已经压到 76，但**可见性**仍是按域一刀切：只要角色有 `strategy.write`，32 个策略写工具（含角色/打法/比赛/派活这些 owner 配置面）全挂在每个 agent 的工具清单里。本片把配置面收进新能力 `strategy.config`，**默认谁都不挂**，零改名、不动任何工具签名（`EXPECTED_TOOL_COUNT` 仍 76）。
- **新能力 `strategy.config`**（`backend/app/shared/kernel/capabilities.py`）：`CAPABILITIES` 追加该词；新增 `CAPABILITIES_NOT_IMPLIED_BY_ALL = frozenset({CAP_STRATEGY_CONFIG})` 与 `has_explicit_capability()`。**`*` 不覆盖它**——交易角色的默认能力就是 `*`，配置面若被 `*` 通则分层永远不生效。`resolve_capabilities()` 同步改成「归一化保留例外」：`["*", "strategy.config"]` 不会被压成 `["*"]`（其余细项照旧被 `*` 压掉），否则 owner 写了也白开。
- **21 个 owner 配置面工具**（`backend/app/agent/domain/tool_capabilities.py` 的 `OWNER_CONFIG_TOOLS`，映射到 `CAP_STRATEGY_CONFIG`）：角色模板 6（`role_list`/`role_get`/`role_create`/`role_update`/`role_delete`/`role_share`）、打法模板 6（`playbook_list`/`playbook_get`/`playbook_create`/`playbook_update`/`playbook_delete`/`playbook_share`）、比赛 7（`contest_list`/`contest_get`/`contest_me`/`contest_leaderboard`/`contest_join`/`contest_cancel`/`contest_withdraw`）、`task_assign`、`capital_pool_get`。判据优先级：`ALWAYS_VISIBLE_TOOLS` → `OWNER_CONFIG_TOOLS` → 域能力，所以生命线工具永远藏不掉。
  - `role_update` 能改自己角色的 `capabilities`（提权路径）；mandate 与 `allowed_playbooks` 已在首包与 `/agent/me` 里，看不到 `role_get` 不丢信息。
  - `task_list` / `task_update` **保留**：收活与回执是 agent 该做的事，跟 `task_assign`（派活）不是一回事。`capital_pool_get` 是 owner 分配面，agent 看钱走 `account_query`。
  - **`session_rotate` 不隐藏**（与 §3.3 清单的唯一偏离）：它在 `ALWAYS_VISIBLE_TOOLS` 里，是会话生命线（`docs/changelog.md` item 203 的原判：「任何角色都该能轮换自己的上下文」），只影响自己的会话、没有提权面。设计稿预估的「约 45」把 `session_rotate` 等一并算进配置面，实际可见面是 76 − 21 = 55。
- **提示词同步**（`backend/app/agent/api/mcp_server.py` 的 `server.instructions`）：原来有两段点名「比赛：`contest_list`→`contest_me`→`contest_join`」「策略：`role_list`…没有合适的就 `playbook_create`/`role_create` 自己生成」，配置面一藏就全指向看不见的工具——改成一段说明「比赛/角色/打法/派活是 owner 配置面、默认不在清单里、mandate 与允许打法已在首包」，并给出「需要就请 owner 在角色 capabilities 里加 `strategy.config`」的指路。`CODE_HINT` 保留（只有对应工具可见时才触发）。`backend/app/identity/application/skill_package.py` 的「怎么选」段落补同一口径（默认没有这些工具时直接用 `agent_whoami` 里挂好的 `playbook`），`playbook_create` 那条注明需开通。
- **测试**（`backend/tests/test_role_gate.py`）：`test_mcp_tools_list_full_for_trading_role` 改名 `test_mcp_tools_list_for_trading_role_hides_owner_config`（断言 55 = 76 − 21）；新增 `test_mcp_tools_list_shows_owner_config_when_granted`（`["*","strategy.config"]` → 76）；另加 5 条纯函数回归：配置面工具统一映射 `strategy.config` 且与生命线不相交、`*`/非交易能力/空能力都看不见、显式开通才可见（含 `has_capability` 与 `has_explicit_capability` 的语义对照）、`task_list`/`task_update` 不受牵连、`resolve_capabilities` 保留显式 `strategy.config`。
- **测试基建修正**（`backend/tests/test_mcp_tools_inventory.py`）：`_tool_names()` 从 `await server.list_tools()`（会真的读 `/api/v1/agent/me`，本机起了后端时计数随角色能力变）改为直读 `server._tool_manager.list_tools()` 注册表。这里测的是**注册完整性**，可见性归 `test_role_gate.py`——原来本机后端在跑时 4 条用例会跟着变红（`assert 76 == 55`）。
- **文档**：`docs/role-kinds.md` §二能力词表加 `strategy.config` 行 + 新小节「owner 配置面」（为什么不被 `*` 覆盖 / 归一化例外 / **怎么开** / 默认可见面）、§三第 1 道闸补配置面；`docs/mcp-tools.md` 新增 §七点五可见性分层（21 个工具分组清单）+ §八补「76 是注册总数、默认可见 55」；`docs/glossary.md` 能力词条同步。
- **owner 开关入口现状（缺口）**：能力只来自 `role.capabilities`，**没有「只给某一个 agent 加能力」的入口**——要给单个 agent 开 `strategy.config` 就得给它单独一个角色。唯一写入面是角色编辑（`PUT /api/v1/strategy/roles/{name}`，body 的 `capabilities`，`*`=全量、整组替换）；MCP 的 `role_update` 也能改，但它本身是配置面工具，**第一次开通只能走 REST**。
- **验证**：`pytest tests/ -q`（从 `backend/`，共享 venv）→ **3402 passed, 138 skipped, 1 failed + 5 errors**，失败/报错**全部**在 `tests/test_token_budget_admin_db.py`（`password authentication failed for user "postgres"`——本机 PG 认证的环境性问题，与本片无关）；定向 `pytest tests/test_role_gate.py tests/test_mcp_tools_inventory.py tests/test_skill_package.py tests/test_overseas_contract.py -q` → **152 passed**；`ruff check app/agent/` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → OK。实测 `*` 交易角色 `tools/list` = 55 个、开通 `strategy.config` 后 = 76 个。
- **未做**：admin 后台「工具/订阅」两页拆分（下一片）；§3.1 第 9 组合并（`kline_get` + `minute_get`）；§3.2 其余 P2 合并。

### ✅ 已落地：MCP 工具瘦身 片 3（同形族合并 8 组，87 → 76，item 274，2026-11-27）

- 依据：`docs/design/mcp-tools-consolidation.md` §3.1。判据三条（参数形状同构 + 返回结构同构 + 描述已互相重复）全部满足才合并；**第 9 组（`kline_get` + `minute_get`，period 加 `1min`）押后不做**（唯一有风险的合并），§3.2 其他 P2 合并与 §3.3 可见性分层同样不做。
- **合并方式统一**：一个工具 + 一个判别参数（`kind` / `view` / `action`），MCP 层 dispatch 到多条 REST，**后端路由一个没动**（§2.3 发现 1：不存在两个工具共用同一路由，所以合并只发生在 MCP 层）。每个合并工具的描述里都写了「什么时候用哪个 kind/view/action」。
- **8 组**（−11）：
  1. `limit_up_pool_get` + `limit_down_pool_get` + `broken_board_pool_get` + `sprint_pool_get` → **`pool_get(kind=zt|dt|broken|sprint, trade_date?, page=1, page_size=200)`**（−3；`sprint` 上游只支持当日，`trade_date` 对它不生效）
  2. `account_list` + `account_query` → **`account_query(account_id?)`**（−1；无 `account_id` 即 `GET /portfolio/accounts` 列全部户）
  3. `order_query` + `trade_query` → **`order_query(kind=orders|trades, order_id?, account_id?)`**（−1；`kind=trades` 走 `/portfolio/trade`）
  4. `risk_status_get` + `risk_breakers_get` → **`risk_get(view=switch|breakers, status?, limit?)`**（−1；「能不能下单」与「撞了哪条线」两个视角）
  5. `dragon_tiger_get` + `lhb_seats_get` → **`dragon_tiger_get(trade_date?, view=board|seats, code?)`**（−1；`view=seats` 是同一份龙虎榜的席位切面，`code` 在 MCP 层过滤并保留「该日没上榜」的 gap 口径）
  6. `candidate_list` + `candidate_get` → **`candidate_get(code?, trade_date?, role?)`**（−1；无 `code` 即列表）
  7. `stock_profile_get` + `resolve_code_get` → **`stock_get(code?, q?, limit=5)`**（−1；二选一，都不给返回 `gap` 指路；「名字→代码→资料」从此走同一套消歧）
  8. `task_accept` + `task_decline` + `task_complete` → **`task_update(task_id, action=accept|decline|complete, note?)`**（−2；同一状态机的三个迁移，`note` 按 action 映射到 `reason`/`result`）
- **同步位置**（每组都改，漏一个门禁就红）：`backend/app/agent/api/mcp_server.py`（新工具 + 删旧工具 + `server.instructions` + `CODE_HINT` + 各描述里的交叉引用）；`backend/app/agent/api/mcp_arguments.py`（per-tool 别名表键名跟着改）；`backend/app/agent/domain/tool_capabilities.py`（`ACCOUNT_READ_TOOLS` / `STRATEGY_WRITE_TOOLS` / `MARKET_READ_TOOLS`）；`backend/app/identity/application/skill_package.py`（`TOOL_REF_ROUTES` 代表工具；`_TOOL_REF_PLAN` 章节前缀未变）；`backend/app/identity/api/SKILL.md`；`backend/app/agent/listener/prompt.py`（交易/非交易两段工具清单）+ `backend/tests/prompt_golden.json`（整份重生成，`trading_held_full_context` 的 `resume` 段 sha256 未变，符合「工具段只进 full」）；`backend/app/agent/listener/runner.py`、`backend/app/agent/application/tasks.py`、`backend/app/marketdata/application/{board_history,get_snapshot}.py` 的 docstring/gap 指路；`backend/tests/test_mcp_tools_inventory.py`（`EXPECTED_TOOL_COUNT` 87 → 76、`NEW_TOOLS`、`REQUIRED_ARGS`、`test_default_params`、lhb 两条用例）、`test_argument_guard.py`、`test_mcp_order_contract.py`（`TRADING_PATHS` 改为 tool→(path, 额外 kwargs)，`order_query[kind=trades]` 单列）、`test_sector_members_seal_series.py`、`test_trading_account_route.py`（REST 用例改名 `test_accounts_route_*`）；`docs/mcp-tools.md` 全表重编号 1..76 + §八计数句 + §9.1/§9.3 字段示例。
- **验证**：`pytest backend/tests/test_mcp_tools_inventory.py backend/tests/test_argument_guard.py backend/tests/test_mcp_order_contract.py backend/tests/test_role_gate.py -q` → **174 passed, 1 skipped**；`pytest test_agent_prompt_audit.py test_sector_members_seal_series.py test_trading_account_route.py -q` → **36 passed**；`ruff check backend/app/agent/ backend/tests/ backend/app/identity/ backend/app/marketdata/` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → OK。`EXPECTED_TOOL_COUNT` 现值 **76**。
- **未做**：§3.1 第 9 组（`kline_get` + `minute_get`）、§3.2 其他 P2 合并（比赛/角色/产出）、§3.3 可见性分层。

### ✅ 已落地：MCP 工具瘦身 P0（参数别名 + 签名放宽 + 说明改写 + 移除资本工具，item 274，2026-11-27）

- 依据：`docs/design/mcp-tools-consolidation.md`。实测 35 次工具调用失败里 **32 次（91%）是参数层**：参数名靠猜 13、schema 未加载 13、缺必填 6。P0 只修参数层与 2 个结构性死工具，**不做合并（§3.1）、不做可见性分层（§3.3）、不改 K 线+分时（§3.1 #9）**。
- **片 0：per-tool 别名 + suggest 兜底**（`backend/app/agent/api/mcp_arguments.py`）：新增 `TOOL_ARGUMENT_ALIASES`。分页按各工具 canonical 统一：`kline_get` 的 `limit/page_size/size → count`；`ledger_get`/`risk_breakers_get`/`news_get`/`sector_water_get`/`sector_pool_get`/`resolve_code_get`/`event_list`/`task_list`/`plan_list`/`note_list`/`agenda_list`/`contest_list`/`contest_leaderboard`/`output_list` 的 `limit/page_size/size → limit`；`limit_up_pool_get`/`sector_flow_get`/`sprint_pool_get`/`broken_board_pool_get`/`limit_down_pool_get`/`ranking_get`/`sector_board_get` 的 `limit/count/size → page_size`。另：`wake_schedule.at→due_at`、`question/prompt→reason`；`sector_members_get.board_code/sector_code→code`（并接分页别名）；`playbook_get.playbook_id→key`；`role_get`/`role_update.role_id→name`；`watch_cancel.watch_item_id→code`；`quote_get.symbols→codes`。同名参数在不同工具含义不同，所以**不进 `shared/kernel/query.py` 的全局表**，只按 `tool.name` 查。`suggest_argument()` 增加 per-tool 别名参数：未知参数时先查别名、再查全局同义词、最后 `difflib.get_close_matches(cutoff=0.6)`，`detail.suggest` 不再实测为 `null`。
- **片 1：三个签名放宽**：① `wake_done.session_id` 改可选，缺省取 `bind_request` 绑进 `_CTX_SESSION` 的 `x-arena-session`（stdio 再退 `ARENA_SESSION`），都没有才回 `invalid_argument.missing_session` 的 gap，**不拿空串打上游**；② `note_add.subject` 改可选，缺省取 `claim.strip()[:24]`；③ `quote_get` 支持 `codes`（逗号分隔批量，上游本就是 `GET /api/v1/market/quotes?codes=`），保留单只兼容（`code` → `fact=items[0]`，`codes` → `fact={items,count,as_of}`），同码消歧按只逐个判断：纯指数/带指数市场前缀只进 gap，裸 `000001`/`000688` 仍回个股 + `code.ambiguous` 提示；`code` 与 `codes` 同给报冲突。
- **片 2：说明改写**（只改会引发失败的几条）：`mcp_server.server.description` 去掉「85 工具」数字（数量由 `docs/mcp-tools.md` 与 `test_mcp_tools_inventory.py` 守）；`quote_get` 首行写明「单只 code，多只 codes」，撞码表挪到 `index_snapshot_get` 的 gap 指路；`note_add`/`wake_done` 同步新签名；`agenda_add`/`plan_create`/`plan_update`/`wake_schedule` 补「何时用/失败后」，`plan_update` 明写**只改 status、不改正文**；`kline_get` 写清 period 只收 `1d/1w/1m`、count 上限 2000 截断、只收个股/指数代码（板块走 `sector_members_get`）。
- **片 Q3：移除资本工具**：删 `capital_allocate` / `capital_withdraw`（描述自己就写着 owner 操作、apikey 身份永远 403 `auth.forbidden`），保留只读 `capital_pool_get`。同步 8 处：`mcp_server.py` 两个 `@server.tool`；`tool_capabilities.py` 的 `STRATEGY_WRITE_TOOLS`；`identity/api/install_docs.py` 本金段改写为「MCP 不提供挪本金工具，owner 在 `/me/accounts` 或管理后台操作」；`docs/mcp-tools.md` 删表格两行、计数 `89 → 87`（资金池 3 → 1）并把 81–89 重编号为 79–87（技能包 `tools-*.md` 按该表生成，`test_mcp_tools_inventory.py` 要求编号连续 1..87）；`test_mcp_tools_inventory.py` 的 `EXPECTED_TOOL_COUNT 89 → 87`（`NEW_TOOLS`/`REQUIRED_ARGS` 本来就没有这两个工具，不虚构条目）；`README.md` 的 85 → 87；`arena-backend` skill 参考去掉写死数字；`docs/changelog.md` 本段。
- **验证**：`pytest backend/tests/test_argument_guard.py backend/tests/test_mcp_tools_inventory.py backend/tests/test_mcp_order_contract.py backend/tests/test_role_gate.py -q` → **184 passed, 1 skipped**；`ruff check` 改动文件全过；`python scripts/check_docs.py` → 0 error 0 warning；`python -m scripts.check_changelog_monotonic` → OK。新增回归：7 条 per-tool 别名透传、difflib suggest、缺 `session_id` 用绑定会话 / 无上下文回 gap、`subject` 自动截取、`codes` 逗号批量、单只兼容、`code`+`codes` 冲突。
- **未做**：工具合并、可见性分层、K 线+分时合并，均留给后续片（见设计稿 §3.1/§3.3）。

### ✅ 已落地：账户级配置 S1（capital_account 加规则 7 列 + AccountRules 值对象，item 275，2026-11-27）

- 背景：mandate 四档 / 板块权限 / 打法白名单原挂在 `role` 与 `agent` 上，同一赛制里所有 agent 被同一套上限框住；`docs/design/account-level-config.md` 定稿把它们下沉到**证券账户**。S1 只做「加列 + 回填 + 领域值对象 + 仓储映射」，**不改任何读路径与下单门禁**（S2 才切换），因此本片可独立合、随时回滚。
- **迁移** `backend/alembic/versions/20261243_rules01_account_rules.py`（`down_revision = 20261242_water01`）：`capital_account` 加 7 列（`max_position_pct` / `max_gross_pct` / `max_daily_loss_pct` 各 `numeric(6,4)`、`max_trades_per_day integer`、`allowed_boards text[]`、`allowed_playbooks jsonb`、`forbidden jsonb`），回填优先级 **比赛账户 `contest.params` > active 绑定 agent 的四档 > `Settings` 默认**，最后 `SET DEFAULT` + `SET NOT NULL`。`ADD COLUMN` 不带默认值（PG11+ 只改目录不重写表）；回填全部 `COALESCE(现值, 新值)`，重跑幂等。比赛参数的板块名只收 `main/gem/star/bse`（历史脏值不进 `text[]`，否则读路径归一化会抛错）。`downgrade()` 只删 7 列。
- **领域** `backend/app/trading/domain/account_rules.py`：`AccountRules`（frozen dataclass，字段 `mandate: MandateLimits` / `allowed_boards: frozenset[Board]` / `allowed_playbooks: tuple[str,...]` / `forbidden: tuple[str,...]`，带 `board_values()` / `allows_board()` / `to_payload()`）；`normalize_allowed_boards(value)` 接受 `"all"` / 板块数组 / `None`（→`{main}`），裸板块名与未知板块抛 `InvalidArgument`，**不静默补全**。`Account` 新增 `rules` 字段（缺省工厂延迟 import，避开 `models → account_rules → mandate → models` 循环），`Account.to_payload()` 多输出 `rules`。
- **仓储** `backend/app/trading/infrastructure/sql_repository.py`：`_account_rules(row)` 组装值对象（旧行全 NULL → 缺省规则兜底，板块 `{main}` fail-closed），`add_account` / `save_account` 拆列写回。
- **验证**：`pytest backend/tests/ -q -k "account_rule or mandate or board"` → 182 passed, 5 skipped；`ruff check backend/app/trading/` 与新增测试/迁移文件全过；`python scripts/check_docs.py` 0 error 0 warning；迁移用 `alembic upgrade 20261242_water01:20261243_rules01 --sql` 离线生成核对 SQL。
- **未做**：迁移**未在共享开发库执行**（共享库会被打到 develop 还没有的 revision），由主 checkout 收口时 `alembic upgrade head` + 往返验证；S2（下单门禁改读账户规则）/ S3（建户写规则）/ S4（prompt + golden）见设计稿 §9.1。

### ✅ 已落地：板块水位实时化（盘中 2 分钟全市场快照落库 + 水位实时聚合，item 270，2026-11-27）

- 背景：`sector_water` 一直只读收盘 15:25 落库的 `sector_daily`，盘中 agent 看不到「截至当前」的水位；而 `sector-flow-live`（item 170）本来就在连续竞价每拍抓全市场 `ulist` 的 `amount`/`main_net`/`change_pct`，只是只放内存、不算水位。本片**不新增任何上游请求**：把已有的一拍逐只值落库，水位从这张表实时聚合。
- **口径结论（先核实再实现）**：`sector_daily.share` 的分母是 `Σ 同 kind 全部板块的 amount`（`upsert_sector_daily` 里 `total = sum(amount)`），不是全市场个股成交额总和——11-27 实测全市场 2.02 万亿 vs 行业板块之和 6.05 万亿，差 3 倍是因为板块 amount 是成分股加总、个股在多个板块（申万一级/二级/三级）里重复计。与 ztlab 的「share = 板块成交额 ÷ 所有行业板块成交额之和」一致。盘中实时 share 用同一分母（含动态板块进分母），11-27 实测实时/收盘对同一板块 `BK1201` 都是 0.0880。
- **落库粒度（owner 2026-11-27 拍板：个股级全落）**：新表 `sector_flow_tick`（`backend/app/marketdata/infrastructure/models.py`，PK `(captured_at, code)`，列 `trade_date/price/change_pct/amount/main_net/ingested_at`，索引 `(trade_date, captured_at)`），迁移 `backend/alembic/versions/20261242_water01_sector_flow_tick.py`（`down_revision = 20261241_glance01`）。一拍约 5570 行，**owner 定 2 分钟一拍 → 一天约 120 拍 ≈ 67 万行**，保留 5 天（`SECTOR_FLOW_TICK_RETENTION_DAYS`），16:36 `sector-flow-tick-purge`（`backend/app/marketdata/application/purge_sector_flow_ticks.py`）删 `trade_date < 今天 − 5`。板块级可由个股级聚合，反过来不行，所以只落个股级。
- **采集**：`PollSectorFlow.execute`（`backend/app/marketdata/application/sector_flow_local.py`）在 `store_snapshot` 之后调 `port.persist_ticks(...)`；`LocalSectorFlowAdapter.persist_ticks`（`backend/app/marketdata/infrastructure/sector_flow_local.py`）走 `SqlSyncRepository.persist_sector_flow_ticks`（1000 行一批 `on_conflict_do_update`，同拍重跑不产生重复行）。落库失败不抛穿调度器：`except SQLAlchemyError` → `logger.warning` + 返回 0 → `PollResult.gaps += "sector_flow.tick_not_persisted"`，资金流读路径照旧吃内存快照。`FlowTick` 顺带补 `price`（`f2`），随同一批请求返回，不新增请求。
- **频率（owner 2026-11-27：5 → 2 分钟）**：`sector_live_interval_seconds` 默认 `300 → 120`，`DEFAULT_POLL_SECONDS = 120.0`；「新鲜」窗口跟着收紧到两拍（`max(interval × 2, 240)` 秒），`LocalSectorFlowAdapter` 与 `GetSectorWater` 用同一个值。
- **水位算法**（`live_sector_water(...)`，纯函数）：`share = 板块 amount ÷ Σ 同 kind 板块 amount`（4 位）；`crowd = share ÷ 前 5 个交易日收盘 share 均值`（3 位），历史**必须**满 5 天才算，不足 `crowd=null` + `crowd_gap=sector_water.history_short`（不外推）；动态/风格板块（`DYNAMIC_BOARD_KEYWORDS`）照旧不给值，进 `falling[]` 带 `gap=sector_water.dynamic_members`，但**进分母**（与收盘同口径）。
- **读路径**（`backend/app/marketdata/application/board_history.py` 的 `GetSectorWater`）：当 `sector_daily` 已有当天数据（收盘 15:25 后）→ 走收盘定格，`fact.source="sector_daily"`、`as_of = 当天 15:25`；否则看 `latest_sector_flow_capture(today)` 并过 `live_capture_usable`（同日、不过期：盘中 ≤ 两拍、午休 ≤ 90 分钟、15:00 后 ≤ 30 分钟快照 TTL）→ `fact.source="local"` + `data_source="sector_flow_tick"` + `as_of = captured_at`；都不满足 → 回退最近一个收盘定格并带 `live_gap=sector_water.live_unavailable`。**读路径只读库，不打上游**，MCP `sector_water_get` 与 `GET /api/v1/market/sector-water` 同源。
- **验证**：
  - 纯函数/读路径：`backend/tests/test_sector_water_live.py` 16 例（share 分母含动态板块、精度、动态板块 gap、crowd 满 5 日 1.5、历史 4 天 null、limit 与 board_count、`live_capture_usable` 10 组参数含跨日/未来拍/午休/盘后、四个读路径分支）；`test_sector_flow_local.py` 加 2 例（每拍落库计数、落库失败落 gap）与 `f2` 解析断言。
  - 真库：`alembic upgrade head` → `20261240_output01 → 20261241_glance01 → 20261242_water01`；盘后 force 跑一拍 `PollSectorFlow.execute(force=True)` → `persisted_ticks=5576`、`requested/received=5576`、`failed_batches=0`、`elapsed_seconds=2.794`。
  - 真库聚合自证：`sector_flow_tick ⋈ sector_member` 独立 SQL 的总计 `6,051,846,540,598.77`、首位板块 `BK1201 532,376,713,550.10`、share `0.088` 与 `live_sector_water` 输出逐位一致；与同板块收盘定格 `(0.0880, 532,391,793,249.00)` 差 0.005%（实时拍就在收盘后，理论上应相等）。
  - 接口：`TestClient` 打 `GET /api/v1/market/sector-water?kind=industry|concept&limit=2` → 200，盘后 `source="sector_daily"`、`as_of="2026-11-27T15:25:00+08:00"`；模拟「15:25 前」（只把 `sector_daily_latest` 减一天、其余走真库）→ `source="local"`、`data_source="sector_flow_tick"`、`as_of` 等于那一拍 `captured_at`、`crowd_days=5`、`skipped_dynamic=0`。
  - 门禁：`pytest tests -q`（见下）／`ruff check app tests` 全过。
- **未做**：①`rank_pct`（60 日分位）盘中没算——它要 60 日收盘序列，盘中按「截至昨天的 60 日 + 今天的实时 share」插进去会与收盘口径错位，等 owner 要了再做；②动态板块盘中仍不给值（本片只让它进分母）；③前端不显示实时水位徽标（本片只动后端）。
### ✅ 已落地：唤醒预置行情快照 + 常驻行情流调研（item 269，2026-11-27）

- 背景：agent 拿行情是「请求-响应」——醒了才调 `quote_get` / `index_snapshot_get` / `position_get`，中间发生了什么它不知道。本片（owner 拍板「AB 都做」）A 部分实现「唤醒即拿到最新行情面（零工具调用）」，B 部分只出调研文档。**不动 frontend**。
- **A 的接缝选在认领回执，不是 `/agent/me`**：`/agent/me` 被 MCP 工具每轮都调（`backend/app/agent/api/mcp_server.py`），在热路径上加五次库查询会给所有工具调用加延迟；`POST /api/v1/wakes/claim` 是「真的要醒了」那一刻，一轮一次。`backend/app/agent/listener/client.py:392` 的 `claim` 只返回 `data["items"]`，顶层字段会被丢掉，所以快照挂在**每个 item** 的 `quote_snapshot` 键上。
- **纯库读**（owner 2026-11-27 e2053）：所有字段都来自已落库的采集结果，唤醒时**绝不打上游**——多 agent 接入时每个 agent 各打一次实时接口会按 agent 数放大上游压力。五组分别落 `index_kline`（指数点位+涨跌幅）、`market_intraday`（三池家数+炸板率+最高板）、`oms_position` + `capital_account`（持仓市值/浮盈亏/净值占比）、`event` 的 `market.watch_hit`（自选异动命中）、`sector_member`→`sector_daily`(名) + `sector_flow_daily`(涨跌幅)（关注板块）。
- **新增文件**：domain `backend/app/analysis/domain/wake_snapshot.py`（`WakeSnapshot` / `IndexQuote` / `PoolCounts` / `PositionSummary` / `WatchHit` / `SectorMove` + `WakeSnapshotPort` + `expected_trade_date`）；application `backend/app/analysis/application/wake_snapshot.py`（`GetWakeQuoteSnapshot.execute → ToolResult`、`is_empty_payload`、`payload_or_none`）；infrastructure `backend/app/analysis/infrastructure/wake_snapshot_repository.py`（`SqlWakeSnapshotRepository`，跨域只读全走 `table()/column()` 投影，不 import 对方 ORM）。
- **逐组降级**：每组包在自己的 `begin_nested()` savepoint 里，某一组失败只回滚这一组并把原因写进 `gaps`——没有 savepoint 的话一次失败会让整个事务 aborted，后面四组全部连带失败。port 抛异常时用例返回 `missing(gap)` 并 `logger.warning`，**绝不向上抛**：快照是锦上添花，不能因为它把一次唤醒搞崩。
- **陈旧是显式的**：三池 > 600 秒、持仓估值 > 900 秒、日线/板块不是「当天或之前最近交易日」→ 该组 `stale=True`，prompt 渲染成「**陈旧**」/「（11-26 收盘）」而不是让旧值看起来像现价。空仓返回 `count=0` 的汇总（渲染「- 持仓：空仓」），`None` 只留给查询失败——「空仓」和「没采到」不能混。
- **prompt 段**（`backend/app/agent/listener/prompt.py`）：`WakeContext` 加 `quote_snapshot` 字段；`_quote_snapshot_lines` 插在 situation 段的「指令」之后、「事件增量」之前，**属动态层、不进静态指纹**（`split_prompt().static` 与改造前逐字节相同，item 267-S1 的前缀缓存不受影响）；`build_resume_sections` 的续用轮同样带快照（上一轮那份已经过期）。
- **开关**：`AGENT_QUOTE_SNAPSHOT_ENABLED`（`backend/app/core/config.py` 的 `agent_quote_snapshot_enabled`，默认 `True`）。关掉时认领回执**连 `quote_snapshot` 键都没有** → `item.get(...)` 是 `None` → prompt 与改造前逐字节一致（有测试钉死）。
- **B 文档**：`docs/design/wake-quote-stream.md`。核心结论：① 复用 `GET /agent/events/stream` 加 `event: quote`，不新开端点、不用 `chat/stream`；② **3 秒级全市场做不到**（东财 `ulist` 56 批实测 2.8 秒 > 3 秒窗口），目标频率应是「3 秒 × 有敞口子集 + 30 秒 × 关注面全量」；③ `quote_tick` 本来就是 append-only，B 的增量是提频率+放范围+补消费端，**硬前置是 `quote_tick` 日分区与保留期**（roadmap 已记）；④ 与 A 是「快照 vs 胶片」——唤醒间隔 ≤ 30 秒 A 就够，静默轮（item 265，最小间隔 30 分钟）必须有 B；⑤ **推送 ≠ 唤醒**，B 不产生事件、不占唤醒预算、不动 265 的任何硬顶。
- 文档：`docs/README.md`（design 索引加一行）、`docs/changelog.md`（本段）。`docs/mcp-tools.md`、`docs/data-model.md`、`docs/event-catalog.md` 未动（无新工具、无表/列、无新事件）。
- 验证（本 worktree，venv 与 `.env` 用主 checkout `D:/projects/ashare-arena/backend/.venv`）：`pytest tests -q` 见下；`ruff check app tests` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**；`python -m scripts.check_changelog_monotonic` → **[OK]**。新测试 `backend/tests/test_wake_quote_snapshot.py` **15 passed**，三组不变式：开关关→prompt 逐字节一致且不含「行情快照」、数据缺失→渲染 `—` 和 `**陈旧**` 不写 0、取数失败→`missing` 降级且 prompt 照常生成；另钉死「快照不进静态指纹」「续用轮也带快照」「`_group` savepoint 单组失败不连坐」。
- **真库自证**（agent_id=3，2026-11-27 18:02）：快照段 **309 字符**，整份 prompt 1839 → 2148 字符（+16.8%），远低于 1KB 上限。真实输出：`上证指数 3606.49 +3.73% ｜ 深证成指 …`、`三池：涨停 300 / 炸板 31 / 跌停 —，炸板率 9.37%，最高 6 板（14:54 拍） **陈旧**`、`持仓：空仓`、`自选命中：中京电子（涨停） +9.98% ｜ 崇达技术（自定义阈值） +5.18%`、`板块：5G概念 +10.06% ｜ 昨日高换手 +4.35% ｜ 昨日高振幅 +6.82%`。
- 真库自证顺带修掉两个坑：① `to_payload()` 直接 `isoformat()` 会把 UTC 的 `captured_at` 渲染成 `06:54`（差 8 小时）→ 统一 `to_cn(...)`；② `sector_member.board_name` 在真库里是 **NULL 空列**，板块名得从 `sector_daily.board_name` 取（`sector_daily` 没有 `change_pct`，涨跌幅仍在 `sector_flow_daily`）。
- 未做 / 边界：B 只出文档不落代码（分期 P0–P2 与前置依赖见该文档 §7）；`quote_tick` 分区/保留期是 B 的硬前置，本片未做；未跑 `npm run typecheck`（frontend 无改动）。

### ✅ 已落地：资讯事件驱动 + 采集 3 分钟 + 修华尔街见闻（item 271，2026-11-27）

- 背景（owner 2026-11-27 实损）：国家队稳市消息 12:30 就有电报，agent 没消费到，长期跌的票到位 + 放量本是大利好，结果踏空。根因不是 agent 判断错，是**链路缺一段**：`CollectNews` 只 `upsert_news` 落库、从不发事件，而 `market.news_flash` 早在 `catalog.py` 注册、`seed.py` 里 5 位基金经理角色也订阅了它——订阅了却永远收不到推送。
- **落库即发事件**（`backend/app/marketdata/application/collect_news.py`）：`NewsRepositoryPort.upsert_news` 返回值从 `int` 改为 `list[str]`（`sync_repository.py` 用 `insert(...).on_conflict_do_nothing(index_elements=["id"]).returning(News.id)`，`RETURNING` 是唯一不与并发写撞车的「哪几条是新的」口径），用例对本轮真正新增的每条发 `market.news_flash`：payload `{news_id, title, topics, source, published_at, summary}`（`summary` 截 200 字，agent 不用再查一次就能判断要不要跟）、`dedupe_key=news:{id}`、`origin="rule"`、`as_of=published_at`，`commit=False` 攒到最后统一提交，和落库同一个事务（避免「资讯写进去了、事件没发」的半截状态）。发布一律过 `PublishEvent` 全流程，不绕过事件表。
- **三源都发、不按题材过滤**：只有 cls 带 A 股 `subjects`，wscn 是宏观/海外主源（国家队稳市这类消息正是它最快），ths 题材稀疏。按题材筛会把宏观消息整段剪掉，所以题材为空照发，让 agent 自己判断。
- **唤醒冷却**（`backend/app/shared/events/application/publish.py`）：`PublishEvent(wake_cooldowns={type: 秒})` 新增第 5.5 道关 + 原因码 `wake_cooldown`。判据是 `find_events(agent_id=…)`（按 `wake_queue` 反查「真入过队」），不是 `has_pending_wake` 的 `queued` 单态——agent 一认领，窗口就失效，3 分钟一轮照样次次叫醒。P0 不受冷却约束。为什么要它：三源 3 分钟一轮 ≈ 1000–1500 条/日，条条叫醒会在开盘两小时吃穿 100 次/日的唤醒预算，超限后 P1 只落库不唤醒，还会把额度从别的 P1 事件那里抢走。配置 `NEWS_WAKE_COOLDOWN_SECONDS=900`（15 分钟 ≤ 60 次/日资讯唤醒）。
- **频率 20 分钟 → 3 分钟**（`app/core/config.py` `news_interval_seconds=180`）：源站不翻页、单页 50 条 ≈ 覆盖 2 小时，20 分钟一轮虽然「不漏」但「发现得太晚」；去重靠主键、事件靠 `dedupe_key`，提高频率不会重复推送（真机连跑两轮第二轮 `written=0 / published=0` 已验证）。
- **修华尔街见闻**：旧域 `api-one.wallstcn.com` 已退役——公共 DNS 返回 NXDOMAIN、TLS 握手断开、HTTP 明文空响应；官方站点改用 `*-wscn.awtmt.com` 一族，快讯走 `api-one-wscn.awtmt.com/apiv1/content/lives`（实测 HTTP 200，`data.items` 字段与旧解析器逐一对应）。`news_source.py` 改为 `WSCN_NEWS_URLS` 顺序尝试（多域时每域只试一次：换域不是瞬时抖动，下一轮即天然重试；空页也换域），`WSCN_NEWS_URL` 保留为主域别名。
- **唤醒卡片按来源显示**（`shared/events/domain/render.py`）：`_render_news_flash` 不再硬编码「财联社快讯」，按 `payload.source` 显示 财联社快讯 / 华尔街见闻 / 同花顺快讯，摘要补 `发布 <published_at>`。
- 文档：`docs/event-catalog.md`（payload 与触发时机）、`docs/collection-schedule.md`（频率、事件发布、唤醒冷却三行 + 时间轴）、`docs/agent-wake-flow.md` §1.7（唤醒冷却）、`docs/data-source-inventory.md`（资讯源新域 + 坑 20）、`backend/.env.example`。
- 验证（本 worktree，venv 与 `.env` 用主 checkout `D:/projects/ashare-arena/backend/.venv`）：`pytest tests -q` → **3482 passed, 1 skipped**（skip 是既有的 Windows ACL 用例）。注意本 worktree 没有 `.env`，跑库相关用例要先 `set -a && . /d/projects/ashare-arena/backend/.env && set +a`，否则 `test_token_budget_admin_db.py` 会因空密码认证失败红一片（不是改动引起的）；`ruff check app tests` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**；`python -m scripts.check_changelog_monotonic` → **[OK]**。新增用例钉死：落库后逐条发事件（payload 自解释、dedupe_key 形如 `news:<id>`、三源都发）、同一条不重复发、冷却窗口内只叫醒一次且窗口过期后恢复、未配冷却时行为不变、P0 不被冷却吞、wscn 主域失败切旧域、两域都空才 `DataUnavailable`、频率默认值 180s / 冷却 900s。
- 真机自证（真库 + 真上游，`NoWakeEventStore` 只把「入队叫醒」换成 no-op，避免收盘后真的拉起 5 个 agent CLI）：`market.news_flash` 落库 **51 条**（`fetched=150, written=51, published=51, gaps=[]`），事件表样例 `51642 news:wscn-3206997 | wscn | 我国发布地球大模型引擎SUICE V0.1版 | topics={'level':'1','stocks':[],'sectors':[]}`、`51641 news:ths-5775043 | ths | 东微半导：完成受让慧能泰5.3231%股权…`；紧接第二轮 `written=0 / published=0`，全表 `count(*)=54 = count(distinct dedupe_key)=54`（无重复推送）；wscn 实时拉到 `wscn-3206994 全国信息通信监管工作座谈会在合肥召开`、`wscn-3206991 俄罗斯考虑对来自"不友好国家"的海产品进口征收关税`。
- **前端只动两行（必须在报告里点明）**：事件 `subject_type="news"` 是新值域，`tests/test_labels_inventory.py` 会拿真库的 `distinct subject_type` 去比前端的 `EVENT_SUBJECT_LABEL`，少一个就红（而且是「别人写进共享真库的脏数据让这个门禁随机红」的老坑，自己再制造一遍不合适）。所以 `frontend/src/lib/labels.ts` 的 `EventSubjectType` union 与 `EVENT_SUBJECT_LABEL` 各加一行 `news: "资讯"`——纯契约同步，无 UI/逻辑改动（消费方 `agent-record-sheet.tsx` 只 `labelOf` 展示）。本片其余一律没碰前端。
- 未做 / 边界：`catalog.py` 的 `EventLabel("财联社快讯", "财联社快讯落库")` 与前端 `frontend/src/lib/event-catalog.ts:28` 的 label 仍是旧文案（事件类型/名称不变，只是展示名过时，下一片和事件页标签一起改）；冷却阈值之外没有再按板块/重要度过滤（`score>=2` 之类），要不要加看 owner 用一周后的唤醒统计再定。

### ✅ 已落地：prompt 三层分层 + 按角色组装（item 267-S1，2026-11-27）

- 背景：设计稿 `docs/design/wake-cost-and-dynamic-prompt.md` §2 实测，一次 Claude Code 唤醒的固定地板约 2.6 万 token，靠前缀缓存压到 0.1 倍，**命中的前提是前缀逐字节稳定**；而当前 `who` 段混着 brief / mandate，改一次角色就是一次约 18 万 token 的会话重建（`role.brief` 在必稳段里）。本片把段按「必稳 / 半稳 / 动态」重新归位，不改任何 agent 行为语义。
- **归位**（`backend/app/agent/listener/prompt.py`）：必稳 `who` / `tools` / `closing`（仍走 system 通道、参与 `static_fingerprint`）→ `who` 只留身份句 + 权限口径；半稳 `role`（`**角色设定**`，brief / 风格 / 持有周期 / 打法约束 + mandate 硬边界）与 `playbook`（`## 这一轮怎么打`）跟用户消息走、不进指纹；动态 `situation`（含 held/full 授权块）/ `owner_notes`。段顺序固定 `who → role → playbook → situation → tools → owner_notes → closing`，`## 一/二/三/四` 与 `## 收尾（必须）` 的既有标题编号一律不动（历史快照、页面分段与既有测试都按它对齐）。
- **`EVENT_PLAYBOOKS`**：8 类事件各一段打法模板（`human.directive` / `market.watch_hit` / `agent.proactive_glance` / `risk.*` / `trading.*` / `competition.*` / `schedule.*` / `default`），按 `event_type` 精确匹配 → 域前缀 → 默认。模板是常量，同类事件逐字节相同。
- **角色档位**（`backend/app/strategy/domain/role_profile.py`）：新增 `default_prompt_profile(kind)` = `{sections, max_chars, playbooks, lite}` 与 `default_lite_profile(kind)` = `{enabled, event_types, max_per_day, max_output_chars}`（默认只接 `agent.proactive_glance`，复盘角色默认关）。`role` 表没有这一列，**S1 不写迁移**，只由 `/agent/me` 下发代码默认值；未改 `default_profile()`（它被 `seed.py` 直接展开成 `RoleRow(**row)`，多键会炸）。
- **组装**：`resolve_prompt_profile` 把 `who` / `tools` / `closing` 强制放回（收尾契约与权限口径不可被配置掉），`sections` 只筛可选段；`max_chars`（默认 4000，0 = 不限）只截半稳两段——先截角色设定、再截打法模板，截断处留说明标记，必稳段与动态段一字不动。
- **下发链路**：`/agent/me`（`backend/app/identity/api/routes.py`，设计稿写的 `agent/api/routes.py` 是旧位置）新增 `prompt_profile` 与平铺副本 `lite_profile`；`daemon._context` 读进 `WakeContext.prompt_profile`，随 `split_prompt` 生效。老服务端不回这两个键 → 七段全开，信息量与改造前一致（只是段位置变了）。
- **不变量**：同角色、同事件、同 `access` 下信息量不减少——brief / mandate / 授权 / 事件增量全部保留，只是换了段。新增默认打法模板是唯一「多出来」的内容（约 100 字，属半稳层，不进指纹、不需要重建会话时重发 system）。
- 文档：`docs/glossary.md`（新增「唤醒槽 / 静态指纹 / 静默轮 / 轻唤醒（lite 轮）」）、`docs/prompt-management.md`（§7.2 段清单重写——顺带修掉 S4 之后仍写着 `memory` / `recent` 两段的旧表，新增 §15.5 实现注记）。`docs/mcp-tools.md`、`docs/data-model.md` 未动（无新工具、无表/列）。
- 验证（本 worktree，venv 与 `.env` 用主 checkout `D:/projects/ashare-arena/backend/.venv`）：`pytest tests -q` → **3471 passed, 1 skipped, 16 warnings in 64.68s**（skip 是既有的 Windows ACL 用例）；`ruff check app tests` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**；`python -m scripts.check_changelog_monotonic` → **[OK]**。核心指纹测试：`pytest tests/test_prompt_layering.py -q` → **15 passed**，钉死「同角色 ×（`rule:limit_up`/held、`human.directive`/full、`agent.proactive_glance`/held、`schedule.pre_plan`/full）四组 static 逐字节相同且 `static_fingerprint` 相同」「改 brief / 风格 / 打法 / mandate 后指纹不变、动态段变」「`who`/`tools`/`closing` 里不含 access、角色文本、mandate 数字」。`backend/tests/prompt_golden.json` 五个 case 的 `full` 已重生成，**`resume` 五个 case 一字未变**（半稳段不进 resume）。
- **行为变更（合并后必读）**：段结构与静态段字节变了 → 重启 listener 后每个 agent 换一次会话（`session/new` + 全量，约 18 万 token/agent）。选收盘后重启，重启后第一次唤醒完成重建，之后续用照常命中。
- 未做 / 边界：lite 执行路径（0 工具、单次调用、`SILENT`/`WAKE` 单行）与批量投递、预算池都不在本片（S2–S4）；`role` 表加 `prompt_profile` 列留到 S4；未跑 `npm run typecheck`（frontend 无改动，worktree 也没有 `node_modules`）。

### ✅ 已落地：随机主动唤醒 `agent.proactive_glance`（item 265，2026-11-27）

- 背景：此前 agent 只有三类唤醒来源——`event`（市场规则反射）、`schedule`（自己排的节律）、`agenda`（惦记）。没有「非静默时段平台偶尔叫我起来看盘」这一路，agent 只能等异动或自己准确排议程。本片按设计稿 `docs/design/random-proactive-wake.md` 加第四类：**平台随机**，服务端抽签投 P2 事件。**不加新字段、不加新工具、不加新表**，静默复用现成的 `quiet_hours` + 退订。
- **事件注册**（`backend/app/shared/events/domain/catalog.py`）：`EVENT_SEVERITY` 加 `agent.proactive_glance` = P2，`EVENT_LABELS` 加 `EventLabel("主动看盘", …)`；与 `docs/event-catalog.md` 双向一致（checker 校验）。
- **用例**（新文件 `backend/app/identity/application/proactive_glance.py`）：`ProactiveGlance(agents, store, publish, *, salt, interval_seconds, mean_interval_minutes, now)`。判交易日 → 判连续竞价 → 判抽签窗口（09:50–11:20 / 13:00–14:50，给 `schedule.open` 与收盘留白）→ 每个在册 agent 独立伯努利抽签 `p = 1 − exp(−Δt/mean)`（60s/90min → ≈1.1%/人/分钟，期望 ≈2.4 次/交易日）→ 三道闸（日上限 `MAX_PER_DAY=3` → 最小间隔 `MIN_GAP_MINUTES=30`，比当日最近一条 `created_at` → `has_any_pending_wake`，已经在醒着就跳过）→ `publish.execute(event, now=at)`。种子 `sha256(salt|交易日|agent_id|slot)`：无状态、按 slot 派生，重启不会因为换进程多叫一次；**salt 不进 payload、不打日志、无读口**。单 agent 抛异常只计入 `failed` 并 `logger.warning`，不打断同拍其余 agent。
- **三道闸为什么在代码里而不是 budget**：`wake_policy.budget` 是 agent 自己能写的（`subscribe_update`），把防刷放进被限流方可写的字段等于没有防刷。agent 唯一能做的是**减少**自己被叫（退订 / `quiet_hours`），这是设计意图。
- **连续竞价判定复用 `is_continuous_trading`**（`backend/app/shared/kernel/time.py`，09:30–11:30 / 13:00–14:57），抽签窗口（09:50–11:20 / 13:00–14:50）比它更窄，所以盘前/午休/收盘后一律不出事件；`trade_date_of` 取自然日，交易日再用 `is_trading_day` 兜一层。
- **存量通道**：`backend/app/shared/events/domain/ports.py` 加 `has_any_pending_wake(agent_id)`（`queued/claimed/running` 任一即真，与按 type 收窄的 `has_pending_wake` 互补），`backend/app/shared/events/infrastructure/sql_store.py` 实现；`ProactiveGlanceAgentsPort` 由 `backend/app/identity/infrastructure/sql_repository.py` 的 `list_active_agents()` 满足（`status='active'` 且未软删）。
- **节律**：`backend/app/main.py` 的 `DataScheduler` 新增 interval job `proactive-glance`（默认 60s，`if settings.proactive_glance_enabled`），闭包 `_proactive_glance` 自带 `session_scope`、显式传 `as_of`/`origin="scheduler"`、`publish.execute(event, now=at)`；返回值落 `task_run.result`，健康看板读 `scheduler.health()["proactive-glance"]`。4 个配置项在 `backend/app/core/config.py` 的 `watch_eval_*` 组之后：`proactive_glance_enabled` / `proactive_glance_interval_seconds` / `proactive_glance_mean_interval_minutes` / `proactive_glance_salt`。
- **订阅口径**：`backend/app/identity/application/agents.py` 的 `DEFAULT_SUBSCRIPTIONS` 加 `agent.proactive_glance`（新 agent 默认订）；存量由迁移 `backend/alembic/versions/20261241_glance01_proactive_glance.py`（`revision=20261241_glance01`，`down_revision=20261240_output01`）回填：**只给 `on` 里已有 `market.*` 或 `schedule.*` 且 `status='active'` 未软删的 agent 补**，已经完全退订市场/节律的不复活；`downgrade` 用 `jsonb_agg` 反向剔除自己加的那一条。无 DDL。
- **payload 不泄露种子**：只给 `{agent_id, target_agent_id, kind, reason, as_of, daily_used, daily_cap, mean_interval_minutes}`——salt / slot / p / seed 一律不进事件。`dedupe_key` = `proactive_glance:{agent_id}:{as_of:%Y%m%dT%H%M%S}`（同拍重投幂等）。
- **文档**：`docs/event-catalog.md`（agent 段新行 + 脚注 + 预设段注明「不进预设」）、`docs/collection-schedule.md`（常驻进程表加 `glance` 行）、`docs/agent-wake-flow.md` §1.9（第四类来源的完整口径表：谁产出/节奏/窗口/种子/三道闸/权限/静默/订阅/可观测 + 为什么上限是代码常量）。`docs/mcp-tools.md`、`docs/data-model.md` 未动（无新工具、无表/列）。
- 验证（本 worktree，venv 用主 checkout 的 `D:/projects/ashare-arena/backend/.venv`，`DATABASE_URL` 取自主 checkout `backend/.env`）：`pytest tests -q` → **3399 passed, 1 skipped**（skip 是既有的 Windows ACL 用例；不设 `DATABASE_URL` 时 DB 用例会因连不上库而红，属环境问题）；`pytest tests/test_proactive_glance.py -q` → **13 passed**；`ruff check app tests` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**。迁移 SQL 在隔离 schema（`glance_chk_*`，跑完 `DROP SCHEMA CASCADE`）用真 jsonb 验证：upgrade 只补「active 且未软删 且 `on` 含 `market.*`/`schedule.*`」，另有仅 `risk.*` / `paused` / 已软删三种行**未被改**；重跑 upgrade 幂等（不重复追加）；downgrade 逐字还原原数组；只剩自己那一条时回滚成 `[]` 而不是 NULL。
- 未做 / 存疑：① 迁移只手工执行了两段 SQL，没跑 `alembic upgrade head` 全链路（本 worktree 无 `backend/.env`）；② 迁移回填只覆盖「已有 `wake_policy` 行」的 agent（没有策略行的走 `DEFAULT_SUBSCRIPTIONS`，首次物化订阅时带上）；③ `frontend/src/lib/event-catalog.ts` 已同步新事件行（`tests/test_labels_inventory.py` 双向校验通过），但 worktree 没有 `node_modules`，未跑 `npm run typecheck`；④ 设计稿 `docs/design/random-proactive-wake.md` 已在本地 develop（e14e6c3）但未 push，本 worktree 从主 checkout 复制了一份用于文档链接校验，提交前请确认与 develop 版本一致。
### ✅ 已落地：指数 / 全市场涨跌家数异动订阅（item 264，2026-11-27）

- 背景：事件目录里没有任何「指数 / 涨跌家数」异动，agent 一旦关掉订阅就只能干等；自选条件也只能盯个股。owner 要求「xx 指数上涨 x%」这类条件可自定义，让 agent 像人一样偶尔看盘时能主动发现异动。
- **复用而非新造事件**：命中继续投 `market.watch_hit`（已有 `target_agent_id` 定向、`dedupe_key` 防自激、`on_trigger=once` 自过期语义），payload 增加 `subject_kind=stock|index|breadth` 与 `metrics`（命中时的指标快照）；**不新增事件类型**，事件目录只补语义，避免同义事件。
- **目标写法**（`backend/app/agent/domain/watch.py`）：`WatchItem.code` 从「个股 6 位码」扩为三类——个股（兼容 `sh600000`/`600000.SH`）、指数短键 `sh|sz|cyb|kc50|bj50|hs300`（复用 `INDEX_LABELS` 同口径）、`market`（别名 `breadth`，落库统一 `market`）。新增 `WatchTargetKind`、`normalize_watch_target`、`watch_target_kind`、`watch_target_name`；metric 词表按目标分：个股四项不变、指数 `price|change_pct`、广度 `advancing_count|declining_count|limit_up_count|limit_down_count|broken_board_count`（值 = 家数）。指数 / 广度没有「客观涨跌停」可退，`conditions` 必填（空条件直接 400，否则每次评估都会命中）；`WatchSubject` 统一承载个股 / 指数 / 广度，`evaluate_watch` 保留原语义并委托 `evaluate_subject`。
- **广度数据（新用例，不开新上游）**：`backend/app/marketdata/application/breadth.py` 的 `GetMarketBreadth` 复用 `LocalSectorFlowAdapter`（`load_reference` + `fetch_ticks`，即 sector-flow 全市场逐只快照）现算上涨 / 下跌 / 平盘家数；涨停 / 跌停 / 炸板家数复用 `GetZtPool`/`GetZbPool`/`GetDtPool` 计数（不调 `GetEmotion`，因为它还会算昨涨停溢价、对 30s 评估太重）。结果带 `coverage{requested,quoted,failed_batches}`，取不到写 `gap` 不当 0；进程内 60s 缓存，盘后最多 1 次/分钟的全市场抓取。
- **评估器接线**：`EvaluateWatches` 增加可选 `indexes`/`breadth` 端口（默认 `None`，旧测试与旧装配不受影响），按目标类型分桶：个股走原 `WatchQuotePort`，指数一次性取 `GetIndexSnapshot`（`stale=true` / `price<=0` 不判定，`as_of` 用评估时刻），广度取一次 `GetMarketBreadth`；缺端口 / 缺快照 / 行情超过 300s 分别记 `watch.index:*` / `watch.breadth:*` gap。`main.py` 装配 `MarketWatchIndexAdapter` / `MarketWatchBreadthAdapter`（`backend/app/agent/infrastructure/watch_subjects.py`）。
- **写入与展示**：`AddWatch`/`RemoveWatch` 走 `normalize_watch_target`，列表每条新增 `target_kind`；非个股不取创建时行情快照（`add_price`/`add_change_pct`/`add_quote_at` 为 `null`），名字缺省自动补「上证指数 / 全市场」等。`render.py` 补五类家数标签，广度标题不写伪代码、摘要给家数事实，指数标题不写 `sh`。MCP `watch_create` 描述同步目标写法、metric 词表与「指数/广度 conditions 必填」。前端自选表单尚未暴露指数 / 广度入口（下一片）。
- 文档：`docs/event-catalog.md`（watch_hit 段落与清单行补 `subject_kind`/`metrics` 与指数/广度语义）、`docs/api-reference.md`（三类 `code`、按目标分 metric、`target_kind` 返回字段）、`docs/glossary.md`（新增「涨跌家数（市场广度）」并更新 watch 词表）、`docs/roadmap.md` item #1。无迁移（沿用 `watch_item.conditions` jsonb）。
- 验证（本 worktree，`DATABASE_URL` 取自主 checkout `backend/.env`）：`pytest tests/ -q` → **3430 passed, 1 skipped, 16 warnings in 69.68s**；`ruff check app tests` → **All checks passed!**（`ruff check .` 仍有 62 条仓库既有的 scripts/alembic 告警，与本次改动无关）；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**。新增 `backend/tests/test_watch_subjects.py` **40 条**（目标归一化、按目标校验 metric、指数/广度 AND 命中与缺数据不判、评估器 `subject_kind`/`metrics`/定向去重/gap、AddWatch 落库与拒绝、三种渲染）与 `backend/tests/test_market_breadth.py` **5 条**（涨跌平计数、三池只数、coverage、60s 缓存、上游缺失写 gap 不当 0）。
- 未做 / 边界：前端自选表单的指数 / 涨跌家数入口与 metric 选项；广度统计依赖 sector_live 全市场快照（上游整批失败时本轮不判定，已有 60s 缓存与 gap）；指数历史涨跌幅仍是当日口径（不做分钟级阈值窗口）。

### ✅ 已落地：涨停池翻页取全（「涨停 300 家」截断，item 265，2026-11-27）

- 现象（owner）：`/market/limit-up` 顶部「涨停 300 家 · 炸板 41 · 最高 6 板」，当天实际 400+。300 是整数，像某个 `limit=300`。
- 根因（数据没落全，不是查询/显示截断）：`backend/app/marketdata/infrastructure/eastmoney.py` 的 `_fetch_pool_items` 打 `getTopic{ZT,ZB,DT}Pool` 时写死 `"pagesize": "300"`、`"Pageindex": "0"`，只取第一页。上游不报错、也不封顶——`pagesize=300` 时 `tc`（总条数）=419 只回 300 条，采集原样落库，于是 `zt_pool` 当天只有 300 行，页面/情绪/连板天梯全按 300 算。查询侧（`db_snapshot.get_zt_pool` 无 `LIMIT`、`/market/limit-up-ladder` 不分页）和显示侧（`LimitUpPage` 的 `counts.zt` 取 `emotionFact.zt_count`）都是全量，没有第二个截断点。
- 修复：`_fetch_pool_items` 改成按 `Pageindex` 翻页，直到拿满上游 `tc` 或遇到空页（`POOL_PAGE_SIZE=500`，`POOL_MAX_PAGES=20` 兜底防死循环），按代码去重（盘中列表会整体后移，跨页可能重复）；首页 `data=null` 仍抛 `DataUnavailable`，非交易日口径不变。三池（涨/炸/跌停）共用这个函数，一次修全。
- 验证：`python -m scripts.sync_marketdata --what pools --date 2026-11-27` → `written.zt=418`；真库 `zt_pool` 2026-11-27 从 **300 → 418** 行；`GET /api/v1/market/emotion` → `zt_count=418`、`max_board=6`；`GET /api/v1/market/limit-up-pool` → `count=418`、`pagination.total=418`（`items` 仍按 `MAX_PAGE_SIZE=200` 分页，`truncated=true` 自报截断）；连板天梯 1+3+3+22+389=418 对得上。新增 `tests/test_eastmoney_pool_paging.py` 4 条（多页拼齐 / 跨页去重 / 短页提前结束 / 首页空抛 gap）。`pytest tests` + `ruff check` 见 PR。
- 未做（同类别硬编码，**未改，待批准**）：`_fetch_sprint_pool`（`eastmoney.py` `pagesize: "300"`，强势股池，当日 tc=99 未触发）、`emotion.py` 打板溢价 `codes[:300]`（昨日涨停超过 300 只时均值只按前 300 算）、`ths.py` 涨停原因 `_PAGE_SIZE=200 × _MAX_PAGES=6`（>1200 只才截断，A 股正常到不了）；`MAX_PAGE_SIZE=200` 是 MCP/REST 的**分页信封**而非数据截断（带 `truncated`/`total`），不改。历史日不回填（2026-11-26 及以前仍是旧口径），要回填需单独批准。

### ✅ 已落地：指数代码带市场前缀不再被查成同码个股（item 263 回归，2026-11-27）

- 现象（owner）：`/chat` 里 agent alpha 13:16 的大盘播报，「上证 3551.26 +2.14%」这条下面挂了一张「000001 平安银行 12.26」的行情卡，读起来是指数名渲染错。**正文本身是对的**（`index_snapshot_get` 给的六指数全对），错的是卡。
- 根因：该轮 agent 先 `ToolSearch` 没找到指数工具，猜着调 `quote_get(code="sh000001")`。`backend/app/shared/kernel/trading_rules.py` 的 `normalize_code` 会剥掉 `SH` 前缀 → `000001`，marketdata 于是查回深市平安银行；而 `backend/app/agent/api/mcp_server.py` 的 `_INDEX_CODE_DISAMBIGUATION` 只按**原始字符串精确匹配** 6 位裸码，`sh000001` 不命中 → `gap=null`、无任何提示。item 238 修的是裸 `000001`，带市场前缀的写法从没覆盖过，所以不是代码被回退，是漏了一种写法。卡片由 `backend/app/agent/listener/runner.py` 的 `block_from_tool_result` 从 `fact` 生成（`_parse_envelope` 只取 fact、丢弃 gap），同名卡就挂到了指数行下面。
- 修复：`mcp_server.py` 新增 `_split_market_code`（认 `sh000001` / `000001.SH` / `SH.000001` / `sz000001`）与 `_index_code_gap`：**市场写成指数所在市场**或纯指数码时返回 `fact=null` + `gap=index.code:<指数代码>`（附 `index_snapshot_get` 的 `key`），不查个股；`sz000001` / `sh600000` 这类写明个股市场的正常查、不加歧义提示；裸 `000001`/`000688` 保留 item 238 契约（个股 fact + `code.ambiguous`）。`runner.py` 出卡层兜底：信封 `gap` 以 `code.ambiguous:` / `index.code:` 开头时不出行情卡（卡片只有一个名字，写不下消歧提示），`_parse_envelope` 改为返回 `{fact, gap}`。
- 验证（本 worktree）：`pytest tests/test_mcp_tools_inventory.py tests/test_listener.py tests/test_turn_stream.py -q` → **183 passed**；`ruff check` 改动四个文件 → **All checks passed!**。新增回归用例：`tests/test_mcp_tools_inventory.py` 四条（`sh000001`/`SH.000001`/`000001.SH`/`sh.000001` 恒不查个股 + 纯指数码带市场 + `sh600000`/`sz000001` 正常查个股），`tests/test_listener.py` 一条（歧义 gap 不出卡）。
- 未做：线上 8700 跑的是主 checkout 的旧代码，**没重启**（盘中不动），改动要等收盘合并后重启才在 live 生效；`normalize_code` 本身仍会剥市场前缀（交易链路依赖这个语义，没动），只在 MCP 入口做指数识别。


### ✅ 已落地：角色描述注入 prompt「你是谁」段（2026-11-27）

- 背景：owner 2026-11-27 反馈，角色的 brief（人设/买入逻辑/卖出逻辑/风控纪律/注意事项）、style、horizon、allowed_playbooks/forbidden **一条都没进 agent 的 system_prompt**——listener 的「你是谁」段只有 agent_name + mandate 四个硬数字，agent 不知道自己是怎样的人、该按什么打法出手。`role` 表列本来就有（`docs/data-model.md`），缺的是下游投影与渲染。
- **identity 投影**：`backend/app/identity/infrastructure/role_catalog.py` 的 `_ROLES` 补 `brief`/`style`/`horizon`/`forbidden` 四列；新增 `role_profile(name)`（口径同 `role_gate`：角色行不存在返 `None`，缺列/脏数据原样缺着，不替角色编默认值；`allowed_playbooks` 空数组=不限）。`backend/app/identity/domain/ports.py` 的 `RoleCatalogPort` 同步登记。
- **REST**：`GET /api/v1/agent/me`（`backend/app/identity/api/routes.py`）新增 `brief/style/horizon/forbidden/allowed_playbooks` 五个键；`profile is None` 时给空默认，老 listener 不读新键不受影响（只加字段兼容）。`docs/api-reference.md` 同步。
- **listener**：`backend/app/agent/listener/prompt.py` 的 `WakeContext` 加同名 5 字段（全部空默认 = 老服务端不回这些键也不会崩）；`daemon.py` 的 `_context()` 从 `me` 映射。`_who()` 在身份句之后、mandate 硬边界之前渲染「**角色设定**」块（brief 五区块 + 风格 + 持有周期 + 允许打法 / 禁止，` / ` 连接），只渲染非空字段、空字段整块跳过；`_who_non_trader()` 只渲染 brief/style/horizon（非交易角色不能下单，打法约束无意义）。`who` 是静态段，static 指纹会随角色描述变一次，属预期。
- 验证（本 worktree，`DATABASE_URL` 取自主 checkout `backend/.env`）：`pytest tests -q` → **3384 passed, 2 skipped, 16 warnings in 79.33s**；`ruff check app/agent/listener app/identity` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**。新增用例：`tests/test_listener_prompt.py` 5 条（完整渲染 / 在 mandate 之前 / 全空不出标题 / 部分字段只出有值的 / 非交易角色不渲染打法），`tests/test_role_gate_db.py` 1 条真库（role 表 → `role_profile` → `/agent/me` 五个键原样）。
- 未做：前端「区分 system vs user prompt」展示（另一片）；`bundle.py` 白名单未动（本次改的都在源码路径，安装包从源码 build）。

### ✅ 已落地：agent 产出模块——表 + MCP 三工具 + REST 四条（item 243 S5，2026-11-27）

- 背景：产出（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记）此前只是 workdir 里的散文件，没有索引、前端看不到、换机器就丢、也分享不出去。本片按 `docs/design/agent-capabilities.md` §3.7 落地「workdir 草稿 + 服务端索引/快照」，**前端 tab 不在本片**（下一片做）。
- **表**：新表 `agent_output`（迁移 `20261240_output01`，`down_revision=20261239_memfile01`）：`id/agent_id/kind/title/slug/content_md/content_sha256/content_path/source_path/visibility/room_id/as_of/trace_id/version/size_bytes/created_at/updated_at/deleted_at`，`(agent_id, slug)` 唯一，`version>=1`、`size_bytes>=0`，`INDEX (agent_id, created_at)`。正文 ≤256KB 存 `content_md`；更大的落 `data/outputs/<agent_id>/<output_id>/content.md`（`content_path` 存相对路径，`content_md` 为空串）——**不存 workdir**，因为 `_retire` 会删 workdir。
- **分层**：`backend/app/agent/domain/outputs.py`（数据类 + 五种 kind / 三种可见性 / 256KB 上限 / `normalize_slug` / `normalize_output_path` / `ensure_visibility_allowed` / `OutputContentStorePort`）、`backend/app/agent/domain/ports.py`（`AgentRepositoryPort` 加五个方法）、`backend/app/agent/infrastructure/models.py`（`AgentOutput` ORM）、`backend/app/agent/infrastructure/sql_repository.py`（`list_outputs/get_output/write_output/set_output_content_path/delete_output`，写用 `SELECT … FOR UPDATE` 判变化，软删除）、`backend/app/agent/infrastructure/output_store.py`（`OutputFileStore`：`tempfile.mkstemp` + `os.replace` 原子写、路径形状校验防越界、删文件后向上清空目录）、`backend/app/agent/application/outputs.py`（`WriteOutput` / `ListOutputs` / `ReadOutput` / `DeleteOutput`）。
- **MCP**：`output_write(path, kind, title, content, visibility="private", as_of?)` / `output_list(kind?, since?, limit=50)` / `output_read(slug)`（`slug` 给纯数字时按 id 取）。工具作用于当前 apikey 对应的 agent（`_my_agent_id()`：上下文里没有就调 `GET /api/v1/agent/me` 拿一次并缓存）。工具总数 **86 → 89**。
- **REST**（`backend/app/agent/api/routes.py`）：`GET /api/v1/agents/{agent_id}/outputs`（`kind`/`since`/`q`/`limit`，`as_of` 倒序、只给摘要）、`GET …/outputs/{slug}`（全文）、`POST …/outputs`、`DELETE …/outputs/{slug}`。新增 `AgentScopeDep`（`backend/app/identity/api/deps.py`）：**apikey 与用户 JWT 双通道**，`{agent_id}` 必须是自己的 agent / 自己名下的 agent，否则 404 `agent.not_owned`。
- **权限取舍（owner 2026-11-26 口径「room 内共享」的落法）**：agent 侧只能写 `private` / `owner`，**传 `room` 直接 403 `output.visibility_forbidden`，不静默回落**——回落会让 agent 以为已经分享出去；room 内共享由 owner 用用户 JWT 在用户端设。`kind=research` 设为 `owner`/`room` 时需 owner 侧 `confirm_share=true`（403 `output.share_confirmation_required`），agent 传了也不认：确认必须是一次真实的人为动作。没有单独的 `output_share` 工具，可见性直接走 REST 写入体。
- **slug 口径与设计稿不同**：保留日期前缀（`outputs/diary/2026-11-26-盘后复盘.md` → `2026-11-26-盘后复盘`）。去掉日期会让每天同名的日记挤成同一行互相覆盖；同一天重传才是同一份产出（`version+1`）。
- **审计**：写入/删除各落一条（`action=output.write|output.delete`，`subject_type=agent_output`）；**被拒的写入也落一条 `result=rejected`**，owner 能在审计里看到 agent 试过设 room。`frontend/src/lib/labels.ts` 的 `AuditSubjectType` / `AUDIT_SUBJECT_LABEL` 各加一行 `agent_output`（契约需要，不是 UI 改动）。
- **文档**：`docs/mcp-tools.md` 新增「五之二、产出」章节并把总数改成 89；`docs/api-reference.md` 新增「agent 产出」四条端点与请求体/错误码；`docs/data-model.md` 新增 `agent_output` 段与「为什么要有这张表」；`docs/design/agent-capabilities.md` §3.7 标已落地并写清三处差异。技能包 references 多切一份 `tools-outputs.md`（§五之二 单独成篇，`tools-agent.md` 已 9815B，塞进去会超 10KB 预算），`SKILL.md` 的 references 行与 `TOOL_REF_ROUTES` 同步；工具可见性（`domain/tool_capabilities.py`：写归 `strategy.write`、读归 `strategy.read`）与审计动作中文名（`shared/audit/actions.py`）也一并登记。
- 验证（本 worktree 原文，`DATABASE_URL` 取自主 checkout `backend/.env`）：`pytest -q` → **3377 passed, 1 skipped, 16 warnings in 67.97s**（skip 是既有的 Windows ACL 用例）；`ruff check app tests` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**；迁移在隔离 schema（`CREATE SCHEMA outtest_*` + asyncpg `search_path`，走 `alembic/env.py` 的 `config.attributes["connection"]` 复用连接那一支，不动 `public`）里 `alembic upgrade head` + `command.current` + `command.check` → `20261240_output01 (head)` / `No new upgrade operations detected.` / `alembic check: no drift`，约束为 `ck_agent_output_version_positive` / `ck_agent_output_size_bytes_non_negative` / `pk_agent_output` / `uq_agent_output_agent_slug`，索引 `ix_agent_output_agent_created`，跑完 `DROP SCHEMA … CASCADE`。新增用例 `backend/tests/test_agent_outputs.py` **13 passed**（写/读/列、同 slug 不涨版本、agent 隔离、room 拒绝、owner 可设 room、research 确认钩子、>256KB 落盘与缩回行内删文件、软删除可复活、路径/slug/kind/visibility 规范化）。
- 未做 / 存疑：前端「产出」tab（下一片）；listener 轮末兜底扫 `outputs/**` 自动上传（当前只支持 MCP 显式上传）；比赛期 `freeze_memory` 对产出的只读约束；`q` 只搜标题与**行内正文**，>256KB 的产出只按标题命中（已在 `gap` 里说明）；软删除不删盘上正文，也没有保留期清理（与 `tool_result` 清理是两套）。

### ✅ 已落地：记忆本地文件 + 服务端快照双份（item 243 S4，2026-11-27）

- 背景：owner 2026-11-26 定口径「记忆**文件为准** + 服务端快照，冲突**保留两份**」。此前记忆全在服务端四张表（`desk`/`note`/`plan`/`agenda_item`），换机器不丢但 agent 只能一条条调工具写；长文/清单类内容既没地方放也装不下。本片在**文件层**加「本地一份 + 服务端快照」，四张表职责不变（不重造语义）。
- **为什么不是「唤醒注入整段」**：设计稿 `docs/design/agent-capabilities.md` §3.6 原文是「唤醒时注入记忆」，但 item 243（c100427）已经把记忆/事件从 `system_prompt` 里拿掉、改成工具按需拉。所以本片只在 prompt 里注入 **≤2KB 索引**（`MEMORY.md` 的标题与每节第一行 + `memory/` 文件清单 + 冲突/超限提示），全文让 agent 用 Read 看——与 item 243 同向，不把刚省下的 token 又塞回去。
- **表**：新表 `agent_memory_file`（迁移 `20261239_memfile01`，`down_revision=20261238_ctxsession01`）：`id/agent_id/path/content/sha256/version/size/updated_at`，`(agent_id, path)` 唯一，`version>=1`、`size>=0`；单文件 ≤256KB、单 agent 总量 ≤2MB。定义在 `backend/app/agent/domain/memory_files.py`（数据类 + 上限 + 路径校验）、`backend/app/agent/infrastructure/models.py`、`backend/app/agent/infrastructure/sql_repository.py`（`list_memory_files/get_memory_file/memory_files_size/write_memory_file`，写用 `SELECT … FOR UPDATE` 比 `base_version`，内容相同返 `unchanged` 不涨版本）。
- **REST**：`GET/POST /api/v1/agents/{agent_id}/memory/files`（`backend/app/agent/api/routes.py`，agent 通道）。路径必须命中白名单（`MEMORY.md` 或 `memory/**/*.md`），非法 422 `memory.invalid_path`；超限 422 `memory.too_large`；`base_version` 对不上 409 `memory.conflict`，`detail.current` 带服务端当前全文；成功写入落审计 `action=memory.write`、`subject_type=agent_memory_file`（含 409 的 `result=rejected`）。`{agent_id}` 必须等于调用者自己，否则 404（不泄露别人 agent 是否存在）。
- **listener**：新模块 `backend/app/agent/listener/memory_files.py`。唤醒时 `sync_from_server` 拉清单 → 本地缺失 / 版本更高 / 内容不同才 `os.replace` 原子写，`.arena-meta.json` 记 `{version, sha256}`；**本地有未上传改动就不覆盖**（例外：本地内容与服务端一致但没记过版本，直接认领版本号，否则每轮都从 base 0 起步白吃 409）。轮末 `upload_to_server` 只传内容变化的文件，409 时把服务端正文写成 `<path>.server.md` 并记 `{at, server_version, local_sha, server_copy}`；下一轮索引里多一行「记忆冲突，已保留两份」，agent 自己合；本地改过或删了副本 → 以记录的 `server_version` 为 base 重传；两边都没动 → 跳过不重复撞。接线在 `daemon.py` 的 `_memory_index`（唤醒前）、`_flush_memory`（轮末 `wake/done` 之前）、`_retire`（`rmtree(agent_dir)` 之前 best-effort 传一次）。开关 `ARENA_MEMORY_SYNC=0` 一键回退。
- **prompt**：`_situation` 段末尾追加索引（`prompt.py`），resume 增量段同样带；索引为空时不加段，prompt 与旧版**逐字节一致**（`prompt_golden.json`、`test_prompt_static_hash.py` 不受影响）。
- **文档**：`docs/agent-memory.md` 整篇改写口径（「本地只留 prompt/日志」→「文件为准 + 服务端快照 + 四张结构化表」），新增 §7 冲突口径与 §8 已知缺口；`docs/api-reference.md` 加两条端点；`docs/data-model.md` 加表与「为什么不替代四表」；`docs/design/agent-capabilities.md` §3.6 标已落地并写清三处差异。
- **一处跨界（契约需要，不是 UI）**：`frontend/src/lib/labels.ts` 的 `AuditSubjectType` / `AUDIT_SUBJECT_LABEL` 各加一行 `agent_memory_file: "记忆文件"`——不登记审计门禁（`test_audit_enums.py` / `test_labels_inventory.py`）会红；页面渲染不动。
- 验证（本 worktree 原文，`DATABASE_URL` 取自主 checkout `backend/.env`）：`pytest -q` → **3296 passed, 1 skipped, 16 warnings in 76.39s**；`ruff check app tests` → **All checks passed!**；`python scripts/check_docs.py` → **0 error(s), 0 warning(s)**；迁移在隔离 schema（`CREATE SCHEMA memtest_*` + `SET search_path`，不动 `public`）里 `alembic upgrade head` + `command.check` → `heads=['20261239_memfile01']`、`current=20261239_memfile01`、`alembic check = no drift`、约束为 `ck_agent_memory_file_version_positive` / `ck_agent_memory_file_size_non_negative` / `uq_agent_memory_file_agent_path`，`RESULT=PASS`。新增用例 `backend/tests/test_memory_files.py` **40 passed in 0.48s**（首下发 / 版本更新 / 本地未上传不被覆盖 / 清单失败不动本地 / 轮末上传 / 409 两份保留 / 不在同一条上重复撞 / 删副本后以 server_version 重传 / 单文件与总量超限拒绝 / 非法路径 / 索引标题+首行与 ≤2048 截断 / `ARENA_MEMORY_SYNC` 开关 / 空索引时 prompt 不变）。
- 未做 / 存疑：**删除不传播**（本地删文件，下次唤醒会被快照补回；要「彻底忘掉」得等删除接口/墓碑）；`freeze_memory`（比赛期只读 + 赛后合并）按设计稿属 S4 之后；两个 listener 抢同一个 agent 会持续产生 `.server.md` 冲突副本（不丢数据，但需人收拾）；本地改过但进程被杀的那一轮会丢（上传在 `wake/done` 之前，窗口已压到最小）。以上都写进 `docs/agent-memory.md` §8。

### ✅ 已落地：agent 出网总闸 `agent.allow_web` + 出口审计 + WebFetch SSRF 防护（S3，2026-11-27）

- 背景：item 242（2026-11-26）把本地能力「直接全放行」了，但 **web 是唯一能把 workspace 内容送出去的通道**，owner 当时的口径是「WebSearch 默认关、安装时显式开」。之前 web 只是跟着 `agent.local_tools_allowed` 一起放行，既没独立开关，也没有任何出口记录。
- **独立一把闸**：配置中心新增 `agent.allow_web`（`scope=global`，JSON 布尔，**缺行 = `false`**），不并进 `local_tools_allowed`——「用不用本机能力」与「能不能把内容发出去」是两个语义。全局而不是 per-agent 的理由同 item 242：出网是部署/安全边界，不是角色能力。
- **配置读写**：`backend/app/agent/domain/web_gate.py`（键名/默认值/工具名/拒绝文案的唯一来源）、`backend/app/agent/infrastructure/web_gate.py`（`is_web_allowed` / `ensure_web_entry`，照 `local_tools.py` 的 `ON CONFLICT DO NOTHING` 幂等补默认行）；`backend/app/main.py` lifespan 补 `ensure_web_entry()`，DB 未起只 warning 不拖垮启动。
- **下发链路**：`/api/v1/agent/me` 新增 `allow_web` → `WakeContext.allow_web`（默认 `False`，与本地工具闸的「老服务端不回就放行」相反）→ `TurnRequest.allow_web` → ACP 权限闸与 CLI 参数。
- **两条执行路径都收紧**：ACP 在 `session/request_permission` 里对 `WebSearch`/`WebFetch` 回 `reject_once` 并推 `WEB_DISABLED_HINT`；CLI（claude）通过 `disallowed_claude_tools()` 把两个工具名拼进 `--disallowedTools`（与本地工具全禁同一机制，不重复写入）；codex 显式传 `-c tools.web_search="disabled"`，打开时传 `"cached"`——**不给 `"live"`**，因为 live 会实时抓任意 URL，绕过 SSRF 判定；参数插在末尾 `-`（stdin 占位符）之前。
- **SSRF 防护**（`backend/app/shared/net/ssrf.py`）：WebFetch 的目标 URL 在放行前过两道——字面检查（`localhost`/单标签主机/内网后缀/`127.0.0.0/8`、`10/8`、`172.16/12`、`192.168/16`、`169.254/16`、`::1`、`0.0.0.0`、保留段）与 DNS 复核（域名解析到内网同样拒，解析失败按拒绝）。**例外**：`198.18.0.0/15`（Clash/TUN 的 fake-IP 段）不当内网——本机代理常把公网域名解析到这里，拒掉等于全平台出网瘫痪，而该段不可路由、不构成 SSRF 目标。
- **出口审计**：`POST /api/v1/agent/turns/{batch_id}/events` 写完事件后，对每个 web `tool_call` 落一条 `agent.web.fetch` / `agent.web.search`，字段 `tool`、`target`（脱敏）、`call_id`、`status`、`result`、`trace_id`，`detail.note` 写明理由：**出网是安全事件，不是业务读**（「纯读不记审计」的唯一例外）。脱敏在 `backend/app/shared/security/redact.py`：URL query 的 `api_key/token/secret/…` 与 userinfo 密码打码，其余参数保留可读（审计要能看出「查了什么」）。提取逻辑 `web_egress_calls()` 放在 application 层（`backend/app/agent/application/turns.py`），按工具名判定而不是 `payload.kind`——ACP mapper 把 `fetch`/`search` 都归一成了 `other`。
- 文档：`docs/design/agent-capabilities.md` 顶部决策记录补一条 + §3.5 整节从「建议」改「已落地」；`docs/agent-listener.md` 新增 §6.2（配置项表 / 读取链路 / 两条闸正交 / SSRF 例外 / 审计口径 / 风险）；`docs/mcp-tools.md` 未改（WebSearch/WebFetch 是 CLI 自带能力，不是平台 MCP 工具，拒绝文案不是工具描述）。
- 验证（本 worktree 原文，基线 `origin/develop` e857cc3；本 worktree 缺 `.env`，已按惯例用主 checkout 的 `backend/.env`，真库用例不 skip）：新增用例单跑 `pytest -q tests/test_web_gate.py tests/test_web_gate_db.py` → **58 passed** + **3 passed**；全量 `pytest -q` → **3316 passed, 1 skipped, 16 warnings in 72.76s**（skip 是既有的 Windows ACL 用例）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)。前端无改动，未跑 npm。
- 新增用例：`backend/tests/test_web_gate.py`（58 条，不连库）覆盖 `is_web_allowed` 缺行/显式 false/显式 true/非布尔回落 + warning、`ensure_web_entry` 的 upsert 参数、SSRF 的字面判定（14 个拒 / 3 个放 / 3 个非 http scheme）与 DNS 复核（转内网拒、公网放、解析失败拒、`198.18.x` 放）、ACP 在 `allow_web=false` 时对 WebFetch/WebSearch 回 `reject_once`、MCP 工具恒放行、`claude_session_args` 的 deny 集合恰为 `{WebSearch, WebFetch}` 且不含 Bash、`codex_command` 的 `disabled`/`cached` 与末尾 `-`、`web_egress_calls` 的去重与脱敏；`backend/tests/test_web_gate_db.py`（3 条，真库）走 `/api/v1/agent/me`：配置 false → `allow_web=false`、配置 true → `true`（且 `local_tools_allowed` 不受影响）、缺行 → `false`，配置行 teardown 恢复原值。
- 调整的既有用例：`backend/tests/test_acp_transport.py::test_permission_allows_builtin_tools_by_default` 原先把 `WebFetch` 也列进「默认放行」，与本次决策冲突，改为只覆盖本地工具（联网断言搬到 `tests/test_web_gate.py`），并在 docstring 里写明为什么。
- 未做 / 存疑：**「WebFetch deny 是否真的让工具从 claude 的工具目录消失」没有在本机实测**——只确认了 `claude --help` 有 `--disallowedTools`（item 242 走的就是这条参数），ACP 路径的拒绝是运行时判定、不依赖它；codex `web_search` 同理只写了参数，没跑一次真实 codex 会话验证工具列表；`codex exec` 的 `network_access`（命令任意出网）不在本片范围，仍是缺口；WebFetch 的重定向是否被复查未验证，按「不复查」设计；使用代理（fake-IP）的机器上 SSRF 的 DNS 复核实际看到的是代理地址，字面检查仍有效但域名层防护是纵深而非硬边界。

### ✅ 已落地：上下文管理不再展示「老分组」（2026-11-26）

- 背景：`context-sessions` 列表把 `context_session_id IS NULL` 的行聚成一个 `session_key="__ungrouped__"` 桶。它既不是会话（没有可追的 id），点进去还是不同 CLI 会话的轮次按时间混在一起，admin 页上没有任何可用动作。
- 桶里不全是历史数据：**老 listener、CLI 新开会话的首轮快照（先于 spawn 上报，那时还没有会话号）、会话无关的运行**都会落成 NULL。所以这次是「不展示这个聚合桶」而不是「删掉历史数据」——单轮上下文仍可按 `GET /api/v1/admin/runs/{run_id}/context` 看，404 的 `detail.hint` 也把这条路写在响应里。
- 产生位置：`backend/app/agent/infrastructure/context_repository.py` 的 `SqlContextReader.sessions()` 只拼时间/CLI/transport 过滤，`_session_items()` 直接 `GROUP BY run_prompt.context_session_id`——Postgres 把全部 NULL 当一个分区，没会话号的行天然成桶；`context_audit.session_key(None)` 再把它命名成 `__ungrouped__`。
- **默认过滤，另留显式参数**：`sessions(..., include_ungrouped=False)` 默认加 `context_session_id IS NOT NULL`；路由新增 `GET /context-sessions?include_ungrouped=true`（默认 false），`total` 跟着同一套过滤。选参数而不是删能力：页面不需要这个桶，但排查「库里还剩哪些没会话号的行」仍需要一个入口，用 curl 传参数即可，不必为它保留 UI。
- **详情 404 而不是空结果**：`get_context_session` 对 `__ungrouped__` 直接 `NotFound("老分组已不再展示", detail.reason="ungrouped_retired")`，`detail.hint` 指向按 run 查的接口。理由：返回空结果要伪造一个没有 `session` 头的响应形状（`session` 字段无意义），而 404 才是「这个资源不再提供」的语义，也不会把几十轮不同会话的历史拼进一次响应。
- **前端**：列表 `SessionCell` 去掉「老 listener 未上报 CLI 会话 id」灰字分支（后端不再下发这类行）；详情页对旧深链 `/admin/agents/:id/context/__ungrouped__` 在发请求前给「该分组已不再展示」空态（`contextEmptyState("ungrouped-retired")`），不白屏也不弹 404 错误。
- **数据零改动**：没有删行、没有回填、无迁移（`run_prompt` 一行没动）。
- 文档：`docs/api-reference.md` 两个端点的参数与 404 说明、`docs/prompt-management.md` §9 口径与 §10 页面、`docs/data-model.md` 的 `context_session_id` 注、`docs/design/agent-context-management.md` §5.1/§6.2/§8.2/§8.3。
- 验证（本 worktree 原文，基线 `origin/develop` ac8e147）：`pytest -q tests/test_agent_context_read.py tests/test_agent_context_read_db.py`（已 source 主 checkout 的 `backend/.env`，真库用例不 skip）→ **27 passed in 0.96s**；全量 `pytest -q` → **3255 passed, 1 skipped, 16 warnings in 63.67s**（skip 是既有的 Windows ACL 用例；第一次跑出现 `test_event_store_conformance.py::TestWakeQueueSemantics::test_failed_wake_is_requeued_not_lost[sql]` 一条红，单跑该用例 1 passed、重跑全量全绿，判断是共享 PG 上其它 worktree 并发写造成的抖动）；`ruff check app tests` → All checks passed；`npm run typecheck` → 通过；`npm test` → 198 pass / 0 fail；`npm run lint` → 0 处违规；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)。
- 新增/调整用例：`backend/tests/test_agent_context_read.py` 增加 `test_detail_route_rejects_retired_ungrouped_key`（不连库，断言 `code=not_found` 与 `detail.reason=ungrouped_retired`）；`backend/tests/test_agent_context_read_db.py` 把分组用例改成「默认不含老分组 / `include_ungrouped=True` 才含」（默认 total=2、显式 total=3 且 `session_key=__ungrouped__`），游标翻页用例两种口径都覆盖，路由信封用例加了一条 NULL 行并断言默认 total=1、显式 total=2；前端 `context-audit.test.ts` 的空态用例扩成四种并钉住「该分组已不再展示」。
- 未做 / 存疑：仓库里没有暴露 `include_ungrouped` 的前端开关（仅供 curl/脚本排查）；admin 页暂时没有「按 run 看上下文」的独立入口，没会话号的行（含 CLI 新会话首轮）只能从接口查——已记进 `docs/roadmap.md` 缺口表。

### ✅ 已落地：`wake_schedule` / `agenda_add` 的无时区 `due_at` 不再 500（2026-11-26）

- 背景：MCP `wake_schedule(due_at="2026-11-26T21:07:00")`（ISO 但不带时区）实测 500：`TypeError: can't compare offset-naive and offset-aware datetimes`，抛在 `backend/app/agent/application/workspace.py` 的 `if due_at <= now:`。工具描述只要求「ISO 且必须是未来」，agent 很容易漏 `+08:00`；同一个坑对 `agenda_add` 同样成立。
- **入口规范化（逐个字段）**：`AgendaBody.due_at`（`POST /api/v1/agenda`）、`ScheduleWakeBody.due_at`（`POST /api/v1/wake/schedule`）、`WakeDoneBody.next_at`（`POST /api/v1/agent/wake/done`）改用新类型 `AwareDateTime`（`backend/app/shared/kernel/schemas.py`，`AfterValidator(to_cn)`）。MCP 的 `agenda_add` / `wake_schedule` / `wake_done` 都只是把字符串转给这三个 REST 接口，所以一处规范化同时覆盖 REST 与 MCP。
- **naive 按哪个时区**：Asia/Shanghai（`+08:00`）。依据是 `to_cn` 的既有唯一约定（`backend/app/shared/kernel/time.py`：naive 视为「上海墙上时间」），与 `watch_create.expires_at`（`_expires_at`）同口径；aware 输入只做同瞬转换（`astimezone`），时刻不变。所以 `2026-12-01T09:30:00` 与 `2026-12-01T09:30:00+08:00` 落库是同一个 `timestamptz`。
- **用例兜底**：`AddAgenda.execute` 在比较前 `now = to_cn(now or now_utc())` / `due_at = to_cn(due_at)`——即使调度器/测试绕过 HTTP 直接调用例，也不会再抛 TypeError；过去时间照旧是领域异常 `InvalidArgument`（HTTP 422，不再是 500）。`AddOwnerAgenda` 的 `owner_due_at` **保持严格**（owner 页面必须带时区），本次不放宽。
- 文档：`docs/standards/time.md` §3.1 补「入口用 `AwareDateTime`」；`docs/mcp-tools.md` 参数边界写明「省略时区按北京时间解释、过去仍是 422 不是 500」；MCP 三个工具的描述同步。
- 验证（本 worktree 原文，基线 `origin/develop` 1e29add）：`pytest -q tests/test_wake_due_at_tz.py` → **8 passed**；`pytest -q tests/test_schedule_events.py tests/test_owner_agenda.py tests/test_owner_agenda_db.py tests/test_wake_due_at_tz.py` → **34 passed**；全量 `pytest -q` → **3254 passed, 1 skipped**（skip 是既有的 Windows ACL 用例）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)。
- 新增用例（`backend/tests/test_wake_due_at_tz.py`）：naive/aware 三种 body 等价（`WakeDoneBody.next_at=None` 仍为 None）；`AddAgenda` 直接收 naive 未来成功且落库为上海时间；naive/aware 过去都是 `InvalidArgument`；REST 层 naive 过去 422（断言无 TypeError）、naive 未来 200 且读回的 `due_at` 与传入时刻相等（用例自清 `agenda_item`，假身份 agent id 取大值避开真实 agent）。
- 未做 / 存疑：其它带时间入参的接口（`note_add.as_of`、`plan_create/plan_update.expiry`、`event_publish.as_of`）目前不参与 `now` 比较或已由各自用例兜底，本次未改；`watch_create.expires_at` 早已按上海口径解析，未动。历史库里若已有 naive 写入的 `agenda_item`（本次之前理论上进不来，除非绕过 HTTP），未做数据清理。

### ✅ 已落地：上下文保留期清理（默认 30 天 + dry-run，item 243 S5，2026-11-26）

- 背景：设计稿 `docs/design/agent-context-management.md` §5.4 只写了保留期，**代码里没有任何清理任务**——`run_prompt` 每轮最多 2 份正文、`agent_conversation_events` 的 `tool_result` 可能几十 KB，会话页越全库越大。本片补上调度，并严守 §9 的边界：**只清大字段、不删数据行**；`chat_message`（owner 对话）不动；不改 `user_purge.py`。
- **配置**（`backend/app/core/config.py`，enU 变量同名大写）：`AGENT_CONTEXT_RETENTION_DAYS=30`（保留天数）、`AGENT_CONTEXT_CLEANUP_DRY_RUN=true`（默认干跑：只统计 + 写审计，不改数据；`.env` 里写 `false` 才真清）、`AGENT_CONTEXT_CLEANUP_BATCH_SIZE=500`（单批行数）、`AGENT_CONTEXT_TOOL_RESULT_MAX_BYTES=8192`（tool_result 保留字节）。
- **run_prompt 语义**：一条 `UPDATE` 把 `ingested_at < cutoff` 且 `content <> ''` 的行 `content=''`、`truncated=true`；`sections` 只留 `key/title/source`（`start/end` 指向空正文，留着会误导），清理时间写在现有 `session` JSONB 的 `purged_at`（**不新加列**，共享开发库无迁移也能跑）。元数据 `content_chars/content_sha256/session`（token/verdict/`batch_id/run_id`）全留，统计与「这轮为什么全量」的回看不受影响；读侧 `prompt_audit._prompt_brief` 把 `purged_at` 提成顶层字段，前端可显示「正文已清理」而不是「正文为空」。
- **tool_result 语义（选截断而非置空）**：`kind='tool_result'` 且 `payload.content` 超 8KB 的，超 30 天后按 UTF-8 字节截到 8KB（SQL 切不干净多字节字符，取回 Python 截完再写回），payload 记 `truncated=true` + `purged_at` + `purged_chars`；`call_id/status/bytes` 与事件行原样。理由：事件流是 SSE 回放的唯一来源，置空后连「调了什么、返回什么形状、报错头是什么」都看不到。
- **调度与幂等**：`app/main.py` 用现有 `scheduler.add_daily_job("agent-context-cleanup", time(4, 10), ...)`，与 `intraday-purge` 同模式（只在交易日跑，长假后补跑即可，扫描按 `ingested_at/created_at < cutoff` 不依赖「昨天」）。扫描谓词排除「正文已空 / 已截断」的行，keyset 按 id 前移、每批独立事务提交；`batch_size` 同时是单批扫描与 UPDATE 上限，重跑两张表 `hit` 都是 0。
- **可观测**：每次运行一条 `logger.info` + 一条审计 `system.agent_context.cleanup`（`app/shared/audit/actions.py` 已登记中文名），detail 含 `retention_days/cutoff/dry_run/batch_size/tool_result_max_bytes` 与每张表的 `scanned/hit/processed/batches/skipped_batches`；dry-run 时 `processed=0`、`skipped_batches=batches`。
- **无迁移**：清理时间复用 `session` JSONB，表结构零变更，`alembic heads` 仍是单头 `20261238_ctxsession01`；共享开发库不需要 `upgrade`。
- **真库估算（2026-11-26，只读 count，未执行清理）**：`run_prompt` 共 64 行、最老 2026-11-25 → 30 天命中 **0**；`agent_conversation_events` 共 4722 行、最老 2026-11-20 → 30 天命中 **0**；其中 `tool_result` 945 条、正文超 8KB 的 **15** 条（满 30 天后会被截断）。当前库龄不足 30 天，dry-run 计数全 0 属预期。
- 文档：`docs/prompt-management.md` §5.3 保留策略改写（30 天口径 + dry-run 开关 + 两表语义）、§11 保留表、§13 路线图、新增 §15.4 实现注记；`docs/data-model.md` 的 `run_prompt` / `agent_conversation_events` 各加一段保留期说明（顺带补全 events 的 `kind` 白名单）；`docs/collection-schedule.md` 加 04:10 一行与说明。
- 验证（本 worktree 原文，已 rebase 到 S4 合入后的 `develop` c100427）：`pytest -q` → **3246 passed, 1 skipped**（skip 是既有的 Windows ACL 用例）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)；`python -m scripts.check_changelog_monotonic` → `[OK] 原有段落一段不少`；`alembic heads` → 单头 `20261238_ctxsession01`（本片无迁移）。新增用例：`backend/tests/test_agent_context_cleanup.py`（10 条：dry-run 不调写方法、游标分批、重跑幂等、非法配置拒绝、UTF-8 截断不切半个汉字、报告字段）；`backend/tests/test_agent_context_cleanup_db.py`（3 条真库：dry-run 只统计不改数据、超期正文真空了且 sections 去区间/元数据全留、tool_result 截到 8KB 且未超期不动、重跑 0 行、`batch_size=2` 时 5 行分 3 批）。真库用例用探针 agent `993711` + 固定 `now` 限定范围，不碰共享库真数据。
- 未做 / 存疑：行级物理删除（设计稿 §5.3 的 180 天）按 §9 另拍板，本片不做；`chat_message` 不在清理范围；前端「正文已清理」的展示等 S3/S4 页面落地时接 `purged_at`；每日任务只交易日跑（非交易日不补，不影响按时间窗口的结果）。

### ✅ 已落地：admin「上下文管理」页——按 CLI 会话看（item 243 S3，2026-11-26）

- 背景：S2 把「按 CLI 会话聚合」的读接口做齐了，但管理后台还是「一行 prompt」视角（`Prompt` tab 只是 `run_prompt` 平铺），24/63 行是**没发送**的 full 备选，看的人把「拼了 24 次全量」当成「换了 24 次会话」。本片按设计稿 `docs/design/agent-context-management.md` §6 把页面改成会话视角，**只动 `frontend/src/**`**，后端一行未改。
- **tab 改名 + 旧链接兼容**：`AGENT_DETAIL_TABS` 的 `prompts` 换 `context`，标签「Prompt」→「上下文」；`AdminAgentDetailPage` 里 `?tab=prompts` 重定向到 `context`（老书签/外链不 404）。旧的 `AdminPromptTab.tsx` 保留（`PromptDiffPane` 被会话详情复用），新页面稳一轮再删。
- **新增三处路由**：`/admin/agents/:agentId?tab=context`（`ContextTab`）、`/admin/agents/:agentId/context/:sessionKey`（`AdminContextSessionPage`）、单轮深链 `?turn=<run_id>`（同组件，`↑`/`↓` 换轮，跳过没有 `run_id` 的老数据行）。
- **纯逻辑抽到 `frontend/src/lib/context-audit.ts`**（页面组件只渲染）：会话行每列（短 id / 是否老数据 / 区间 / 时长 / 注入计数 / verdict 截断 / token / 来源徽章 / 端口是否标灰）、变体徽章（**「未发送」独立一档**，不是灰色全量）、`partitionPrompts`（`sent && used` 才算发送）、static 段变更计数（只认 verdict 前缀 `system 段变更`，其它换会话原因不算）、会话内对比配对、键盘换轮、静态三段排序、工具耗时三档、空态五档（三种业务空态标题必须不同）。
- **列表列 → 字段**：会话 `context_session_id`（`null` → 「未分组」且**不给复制**）/ 起止 `first_at→last_at` + `duration_seconds` / 轮数 `turns` / 注入 `full_used`+`resume_used`（`unused_full` 单列「N 条未发送」，**不进**注入计数）/ 换会话原因 `last_verdict`（截 24 字 + `title`）/ token `tokens.total`+`tokens.delta`（`null` 显示 `—` 不当 0）/ 来源 `origins{}` / 端口 `transport`+`cli`+`listener_version`（`reported=false` 或没版本整行标灰）。分页是**游标**（`limit=20` + `next_cursor` 压栈），不是 page/page_size。
- **「实际发送」与「未发送」的 UI 区分**（这次要修的核心误读）：轮次表里 `used=null` 的变体列写「未发送」；单轮详情把 **① 实际发送**（`used=true`，默认展开，胶囊标 `system_channel`：新会话 / 沿用 / inline）与 **② 未发送的备选**（`used=false`，默认折叠，徽章写死「未发送」+「生成了但没有发送」）做成两块独立卡片。
- **大字段默认不拉**：进页面只拉摘要（不传 `include`），点「加载正文」才 `include=content`；工具结果全文走 `GET /admin/runs/{run_id}/events?kind=tool_result&include=content&limit=20`；原始事件 JSON 默认折叠。
- 筛选：`from`/`to`（`datetime-local` → UTC ISO）、`cli`、`transport`、只看新会话（`full_used > 0`，**前端过滤**——后端没有这个参数，已在报告里记为缺口）。
- 文档：`docs/prompt-management.md` §10 重写成「三个页面 / 每列字段来源 / 未发送怎么标 / 其余交互」，`code_anchor` 补三个新前端文件。
- 验证（本 worktree 原文）：`npm run typecheck`（`tsc -b`）通过；`npm test` → **198 passed, 0 failed**（其中 `src/lib/context-audit.test.ts` 19 条：会话行每列、老数据兜底、注入计数不含 `unused_full`、未发送标记、`partitionPrompts`、static 变更计数、相邻轮配对、键盘越界、静态段排序、时长三档、工具结果未上报、来源排序、查询串不带 `page`、空态三标题互不相同、截断）；`npm run lint` → 时间出口 0 处违规、UI 标准 55 个图标按钮 0 处违规；`python scripts/check_docs.py` → 0 error 0 warning。
- 未做（有意）：不加后端参数；不做「按 agent 批量导出」；不删 `AdminPromptTab`（diff 组件还在用）；不做 session 头里没有的 static hash 值（后端没给，页面用 verdict 前缀计「static 段变更次数」）。

### ✅ 已落地：按 CLI 会话看上下文的读接口（item 243 S2，2026-11-26）

- 背景：S1b 已把「本轮实际用的 CLI 会话 id」落进 `run_prompt.context_session_id`，但读侧只有「一行 prompt」视角（§9.2 的四个端点），回答不了「这个会话一共醒了多少轮、几次全量几次续用、token 涨了多少」。设计稿 `docs/design/agent-context-management.md` §5.5 / §6.3 / §6.4 定了页面要什么，本片只补后端接口，不动 `frontend/`。
- **四个新端点**（`backend/app/agent/api/admin_context_routes.py`，`tags=["admin-context"]`，权限沿用 `agent:prompt:read`，不新造权限点）：
  - `GET /api/v1/admin/agents/{agent_id}/context-sessions`：`GROUP BY run_prompt.context_session_id`，一个 CLI 会话一行。**游标分页**（`cursor` + `limit`，默认 20）而不是 page/page_size——聚合列表按 offset 翻页会随新写入漂移；`total` 是会话数。每行给起止（`min/max(ingested_at)`）、`turns`（`count(distinct coalesce(run_id, session_id))`）、`full_used`/`resume_used`（只数 `used=true`）、`unused_full`（未发送的 full 备选，单独一列）、`tokens{total,delta,samples}`（`session->>'total_tokens'` 的末值/末−首/样本数）、`origins{origin:轮数}`、`load_failed`（`session->>'load_failed'='true'` 的行数）、`last_verdict`（最近一条 `used=true` 的 full 的 verdict）、`cli/transport/listener_version`（该组最新一行）。
  - `GET /api/v1/admin/agents/{agent_id}/context-sessions/{session_key}`：聚合头 + `turns[]`。每轮按 `run_id` 认（老数据没有 run 退回 `session_id`），给 `used`（实际发送的变体，重试取最后一条 `used=true`）、`variants[]`（全部 attempt，含 `used=false`）、`unused_full`、`run_record` 的 state/outcome/failure_reason、`tool_calls`（该 batch 的 `tool_call` 去重计数）。
  - `GET /api/v1/admin/runs/{run_id}/context`：单轮完整上下文。**`sent[]` 只放 `used=true`，`alternates[]` 放 `used=false` 的 full 备选**（`sent=false`），绝不混一列；`messages{user,assistant}` 来自 `chat_message`；`tools` 按 `call_id` 配对 `tool_call`/`tool_result` 并按 `tool_page`/`tool_page_size` 分页；`gap` 明说缺什么（没有 `used=true` / 没分段 / 平台唤醒轮没有用户消息）。分段按 `sections` 的 start/end 现切，`segment` 按 `who/tools/closing` 标静态、其余标动态。
  - `GET /api/v1/admin/runs/{run_id}/events`：一轮的原始事件流（`agent_conversation_events`，`sequence` 游标，`kind` 白名单校验），给「看某次 tool_result 全文」用。设计稿 §5.5 只列了前三个；加这个是因为单轮详情默认把 tool_result 截到 600 字符，没有按需取全文的入口，前端就得再要一个「大字段接口」。
- **老数据不伪造分组**：`context_session_id IS NULL` 的行统一归到 `session_key="__ungrouped__"` 一行（`reported=false`），不按 8 位 prefix 猜会话（S1b 已定：前缀当 id 会让两个会话看起来是同一个）。SQL 侧 `partition by context_session_id` 天然把全部 NULL 当一个分区。
- **大字段默认摘要**：prompt 正文、user/assistant 消息（8K）、tool_result（600）、事件 payload 都要 `include=content` 才给全文（硬上限 200KB）；`payload` 里的 `content` 被移到独立字段，避免同一段正文出现两遍。
- **审计**：新增 3 个 action `admin.context.session.read` / `admin.context.run.read` / `admin.context.events.read`（`backend/app/shared/audit/actions.py` 已登记中文名），`subject_type=agent`（复用已登记枚举，`prompt`/`context_session` 还没进前端审计枚举），**detail 只放 id/计数/参数，不放正文**。列表不写审计——翻页会把审计刷成噪音，且列表响应没有任何正文（与 §9.2 的 prompt 列表同口径）。
- **无迁移**：S1b 的 `context_session_id`/`run_prompt` 索引已够用；`context_repository.py` 用窗口函数 `row_number() over (partition by context_session_id order by ingested_at desc, id desc)` 而不是 `DISTINCT ON`（后者在 SQLAlchemy 2.0 已弃用，`row_number` 的 NULL 分区语义也正好是未分组桶）。
- 文档：`docs/api-reference.md` 新增「管理端上下文读接口（item 243 S2，只读）」表；`docs/prompt-management.md` 新增 §9.4（口径与「为什么这样分组」）。
- 验证（本 worktree 原文）：`pytest -q` → **3224 passed, 1 skipped**（skip 是既有的 Windows ACL 用例；worktree 不带 `.env`，先 `load_dotenv('D:/projects/ashare-arena/backend/.env')`）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)；`python -m scripts.check_changelog_monotonic` → ok。新增用例：`backend/tests/test_agent_context_read.py`（18 条纯函数：同一轮 full没用/resume已用的拆分、重试不算两轮、无 run 退回 session_id、未分组桶、token delta、分段静态/动态、工具配对与分页/截断、游标 roundtrip 与非法值、`include` 非法值 422、四条新路由的权限点）；`backend/tests/test_agent_context_read_db.py`（6 条真库：三组会话分组与 `unused_full`/`load_failed`/`origins`/token 差值、NULL 老数据单独一组、会话详情与轮次倒序、游标翻页不重不漏、路由信封 + 审计落库 + 404/422）。
- **Codex review（P2×2，已修）**：① `turns_total` 原来取 `len(prompts)`，续用轮有 full+resume 两行会虚报轮数 → 改成 `len(turns)`；② `_sanitize_payload` 原样保留 `payload["text"]`，4000 字正文能绕过 600 字符预览闸 → `text` 提升为统一的 `content` 字段（跟 600 字符 / `include=content` 同一道闸），`thinking`/`delta` 也改成预览 + `<key>_chars`/`<key>_truncated`。两条都补了用例。
- 未做（有意）：不碰 `frontend/`（S3 的上下文页面另开一片）；不改造 §9.2 的四个老端点（`/prompts/{id}` 仍写 `admin.prompt.read`，两套读法并存，S3 之后再决定是否合并）；不做 `run_prompt`/`agent_conversation_events` 保留期清理（设计稿 §9 列为不做）；不新建 `tool` 表，工具调用继续从事件流配对。
### ✅ 已落地：记忆与事件不再注入 prompt，改由工具按需拉（item 243 S4，2026-11-26）

- 背景：设计稿 `docs/design/agent-context-management.md` §4 O1（PR #66）。S1a/S1b（#67）修好了「静态指纹随 access 翻转」的根因，续用已经能连续命中；S4 是在此之上**再砍一轮体积**——每轮不再全量重发 desk / 最近 3 条笔记 / 最近 10 条事件，改由 agent 自己用 `desk_get` / `note_list` / `event_list` 拉。
- **删两段**：`backend/app/agent/listener/prompt.py` 的 `build_prompt_sections()` 去掉 `memory`（原「## 四、上次你留了什么」，desk + 笔记）与 `recent`（原「## 最近事件」，最近 10 条 + 「还有 N 条」）两段；`_recent()`、`_last_time()`、`PROMPT_FOLDED_NOTES`、`PROMPT_FOLDED_EVENTS`、`SECTION_SOURCES` 里的 `desk+note` / `event.recent` 一并删除。`build_resume_sections()` 本来就没有这两段（核对过），只是补上同样的计数提示。`STATIC_SECTION_KEYS`（`who` / `tools` / `closing`）不动；`owner_notes` 仍全量 + 续用都发（只读契约）。段序变成 who / situation / tools / owner_notes / closing，owner 指令从「五」改回「四」（删段后不留缺号）。
- **只留一行计数**：新增 `EVENT_INCREMENT_WINDOW = 10`、`EventDelta(window, new, since_last_wake)` 与 `_event_hint(delta)`，插在 `situation` 的 `_directive_lines` 之后、授权块之前，原文：
  - 有增量（窗口没顶满）：`- 自上次唤醒新增 2 条事件，用 \`event_list\` 查`
  - 窗口顶到 10 条：`- 自上次唤醒新增至少 2 条事件（最近 10 条里 2 条是新的），用 \`event_list\` 查`——更早的位置可能还有新增，条数只给下界；**窗口条数不是新增条数**
  - 没有：`- 自上次唤醒没有新事件`
  - 重启后第一轮（没有游标）：`- 事件增量用 \`event_list\` 查（\`after_id\` 传上次看到的最大事件 id；本轮是重启后第一轮，没有上次的游标）`
  - 拉取失败：`- 事件增量用 \`event_list\` 查（\`since\` 传上次的时间、\`after_id\` 传上次看到的最大事件 id）`
  - **增量怎么算**：`daemon._context()` 调一次 `client.recent_events(limit=10)`（`GET /events?limit=10`，与删掉的 `recent` 段同一份数据），`listener._event_delta()` 用**进程内游标 `_last_event_id`**（上一次唤醒看到的**最大事件 id**）算 `new = #{id > 游标}`，然后把游标推到窗口最大值（只前进不后退）。只看 `len(recent)` 会把「最近 10 条历史」说成「新增 10 条」，让 agent 去处理早就看过的事件——review 里被指出来，已改成真游标；游标只在进程内，listener 重启后第一轮没有游标，prompt 如实说「没有上次的游标、先拉一次」，不冒充增量。`client.recent_events()` 的失败返回值由 `[]` 改成 `None`（「0 条」是事实、「拉不到」是未知，不能混），所以 `_context()` 返回 `(WakeContext, EventDelta | None)`。顺带省掉每轮两次 HTTP（`desk()` / `notes()`，两个 client 方法已成死代码、删除）。
- **`event_list` 加增量参数**：`backend/app/agent/api/mcp_server.py` 的 `event_list` 新增 `since`（ISO 字符串，含边界）与 `after_id`（int，`id >`），与 `types` / `subject_id` / `limit` 共存，空值不传给 REST；描述写明「拿自上次以来的增量用」。`backend/app/shared/events/api/routes.py` 的 `GET /events` 与 `SqlEventStore.list_events()` / `EventStorePort.list_events()` 同步加 `since` / `after_id`（store 里 `Event.created_at >= since`、`Event.id > after_id`）。**两个同时给是交集**（SQL 两个 where 都生效）；一般只给 `after_id`——不受时钟偏差影响；只知道时间、不知道 id 时用 `since`。
- **预算裁剪退化**：记忆/事件段删掉后，`_trim_prompt_sections()` 只剩 tools 两种裁法（先丢说明段，再截尾部），`who` / `situation` / `owner_notes` / `closing` 照旧永不裁；参数 `desk` / `notes` / `recent` 随之删除。
- **行为变更（合并后必读）**：段结构与静态段不变量变了 → `static_fingerprint` 变，**重启 listener 后每个 agent 会换一次会话**（`session/new` + 全量），这是预期的一次性成本，之后续用照常命中。
- **A/B 判据**（合并后看 2–3 天，基线 = 合并前一周）：
  1. `run_prompt` 的 `context_sessions`：每会话轮数应上升（全量占比下降），`verdict=system 段变更` 应只剩一次性那一批。
  2. 每轮 MCP 调用数（`tool_result` 计数 / 事件流）：每轮 +1~3 次属预期（`desk_get` / `note_list` / `event_list`）；连续多轮 0 次说明 agent 根本没拉 → 这是要回滚的信号。
  3. `wake_done` 的 `acted` / `noop` 比例：acted 率明显下滑、或出现「不知道最近事件」类的重复劳动，视为漏事件。
  4. `event_list` 调用里带 `after_id` / `since` 的比例：长期 0 说明 agent 没用增量、在反复拉全量。
  **回滚方式**：把 `memory` / `recent` 两段注回 `build_prompt_sections()`（`_recent` / `_last_time` 从 git 历史取回），计数提示留着也无害；**无数据迁移、无 schema 变更**，重启 listener 即生效。`event_list` 的 `since` / `after_id` 是纯新增参数，回滚后可继续留着。
- 文档：`docs/agent-listener.md`（§5 prompt 分段 + §18.1 静态/动态段清单 + 新增「记忆与事件不自注入」条）、`docs/mcp-tools.md`（`event_list` 行 + 参数边界）、`docs/design/agent-context-management.md`（S4 分片表标 ✅）、本篇。
- 验证（本 worktree 原文）：`pytest -q` → **3233 passed, 1 skipped**（已并入 develop 的 S2 后）（skip 是既有的 Windows ACL 用例；worktree 不带 `.env`，先 `cp D:/projects/ashare-arena/backend/.env backend/.env`，否则真库用例连 `postgres` 会认证失败）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)；`python -m scripts.check_changelog_monotonic` → ok。新增/改写用例：`tests/test_prompt_memory_cap.py`（整份重写：新 prompt 段集合 = who/situation/tools/owner_notes/closing、不含 `## 四、上次你留了什么` / `## 最近事件`、`situation` 五种文案（含重启首轮/拉取失败）、续用轮也带计数、超预算只裁 tools、`who`/`situation`/`owner_notes`/`closing` 永不裁、`=0` 关闭裁剪）、`tests/test_listener.py`（旧 memory/recent 断言改成「不含这两段 + 有计数与 `event_list` 入口」；段序标记改用 `## 收尾（必须）`）、`tests/test_mcp_event_list.py`（新增：默认参数逐字不变、`since` / `after_id` 透传、与 `types` / `subject_id` 共存）、`tests/test_listener.py::test_event_delta_counts_only_events_after_last_wake`（新增：游标只数上次以后的新增、旧事件不算、游标只前进、拉取失败返回 None、重启后如实说没有游标）、`tests/test_agent_events_scope.py`（新增：`after_id` 只回更新的、`since` 含边界、两个同时给是交集）、`tests/test_agent_prompt_audit.py` + `tests/prompt_golden.json`（golden 按新实现整体重生成，`trading_held_full_context` 的 full sha256 `90a1d8cd…` → `d1dcb57d…`、resume `be675de5…` → `50811530…`）、`tests/test_acp_session_reuse.py` / `tests/test_acp_session_rotation.py` / `tests/test_listener_run_profile.py` / `tests/test_prompt_static_hash.py`（`_context` 假实现返回值改成二元组；「全量标记」从 `## 四、` 改成 `## 一、你是谁` / `## 收尾（必须）`）。
- 未做（有意）：不碰 `frontend/`；不新增迁移（`since` / `after_id` 只走已有 `Event.created_at` / `Event.id` 索引）；`owner_notes` 不改成工具（只读契约，见设计稿 §4）；`prompt_audit.py` / `prompt_report.py` 对分段 key 是通用透传，无需改；真机 A/B 要 owner 合并、重启 listener 后积 2–3 天数据再判。


### ✅ 已落地：prompt 静态段去授权依赖 + CLI 会话 id 落库（item 243 S1a/S1b，2026-11-26）

- 背景：设计稿 `docs/design/agent-context-management.md`（PR #66）实测，同一 agent 每 2 轮就有一次全量重发——63 行 `run_prompt` 里 15 次全量，其中 **10 次**的 verdict 是「system 段变更」。根因是 `backend/app/agent/listener/prompt.py:417` 的 `_tools()` 里混了一句随 `access` 变的 `order_place` 说明（`held` 时 75 字、`full` 时 6 字），于是 `static_fingerprint` 每换一次唤醒来源就翻转 → `session_reuse.reuse_verdict` 判「system 段变更」→ 放弃复用、`session/new` 重发全量。
- **S1a（修根因）**：`_tools()` 的 `blocked` 变量与 f-string 一起删掉，动作行固定为 ``- 动作：`order_place` `order_cancel` `watch_create` `watch_cancel` ``；那句 held 限制挪进 `_situation()` 的 `elif ctx.access == "held":` 分支末尾（该分支本来就在讲「当次授权」）。**静态段从此只由角色 / mandate / 工具表 / 收尾契约决定**，与 `access` 完全无关。**一次性成本**：static 变了，部署后每个 agent 第一次唤醒会换一次会话（`session/new` + 全量），这是预期行为；`backend/tests/prompt_golden.json` 里 `trading_held_full_context.full` 的 sha256 由 `aac9c618…` 变为 `90a1d8cd…`，其余四个 case 逐字节不变。
- **续用轮也要带这句限制**（Codex review on #67 抓到的 P2）：那句 autoexec 限制原来只活在 `_situation()`（全量 prompt），而续用轮发的是 `build_resume_sections()` 的 delta——`full` 开起来的会话被 `held` 唤醒复用时，delta 里只有泛化的「当次授权：held」，`_tools` 也不再兜底，agent 会照旧去撞 `risk.autoexec_disabled`。改法：把这句抽成模块级 `HELD_AUTOEXEC_LIMIT`，`_situation()` 与 `build_resume_sections()` 各引一次（后者只在 `is_trader(ctx)` 时加——非交易角色的 held 走的是「角色：…（不交易）」那条，加进来是噪音），两处共用一份文案，避免下次再漂移。`prompt_golden.json` 里只有 `trading_held_full_context.resume` 变（`non_trader_research` 逐字节不变，正好验证了 `is_trader` 闸）。
- **S1b（可观测）**：`run_prompt` 加 `context_session_id text NULL`（本轮**实际使用**的 CLI 会话 id：ACP 是 `session/new` 返回或 `session/load` 复用的 id，CLI 是 `--resume` 的 id，没有会话就是 NULL），加索引 `(agent_id, context_session_id, ingested_at DESC)` 与 `(batch_id)`；`session_info` 加 `load_failed`（`session/load` 失败回退新开会话时置真，`session/load` 超时那条路径不置——它 kill 进程重跑，走另一条分支）。数据来源是传输层回调：`SystemPromptSink` 的入参从 `channel: str` 换成 `SystemPromptState(channel, context_session_id, load_failed)`（`listener/transport.py` 与 `listener/acp/transport.py` 各自声明同形别名，`listener → acp` 单向不反向导入），daemon 的 `_prompt_reporter` 把三个值一起塞进 `run_prompt` 快照。顺带修掉 `TurnRequest.resume_session_id` 一直只传 ACP 那份、CLI 的 `resume_id` 根本没进传输层的错（现在 `acp_reuse_id if use_acp else resume_id`）。
- **老行不回填**：历史行只有 8 位 `session->>'prefix'`，凑不出完整 id；拿前缀当 id 会让两个不同会话看起来是同一个，比「不知道」更坏。读侧 NULL 统一显示「未分组（老 listener）」。
- **迁移**：`backend/alembic/versions/20261238_ctxsession01_run_prompt_context_session.py`，`revision="20261238_ctxsession01"`、`down_revision="20261237_watchprice01"`，只加 nullable 列 + 两个索引（不重写表）。
- 文档：`docs/data-model.md`（run_prompt 列 + 两个索引 + 「为什么不回填」）、`docs/prompt-management.md` 新增 §15.3、`docs/agent-listener.md` §18 审计段补 `context_session_id` / `load_failed` 与「静态段不许随授权变」。
- 验证（本 worktree 原文）：`pytest -q` → **3198 passed, 1 skipped**（skip 是既有的 Windows ACL 用例；worktree 不带 `.env`，先 `load_dotenv('D:/projects/ashare-arena/backend/.env')`，否则真库用例连 `postgres` 会认证失败）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)；`python -m scripts.check_changelog_monotonic` → ok；`alembic heads` → 单头 `20261238_ctxsession01 (head)`；`alembic upgrade --sql 20261237_watchprice01:20261238_ctxsession01` → 生成 `ALTER TABLE run_prompt ADD COLUMN context_session_id TEXT` + 两条 `CREATE INDEX`。**共享开发库没跑 `alembic upgrade head`**（那会把库打到 develop 还没有的 revision）：`tests/test_prompt_report_db.py` 两条真库用例是**临时应用**这三个 DDL（`alembic_version` 不动）、跑完 `finally` 里 drop 回原状——跑完复核 `alembic_version` 仍是 `20261237_watchprice01`、列与索引集合与改前逐项相同。新增/改写用例：`tests/test_prompt_static_hash.py`（human/full 与平台/held 的静态段逐字节相同且授权差异仍在 dynamic、`context_session_id` 有会话时两轮同一 id、inline 轮落 NULL）、`tests/test_prompt_system_channel.py`（复用轮与 load 失败回退轮各断言 `context_session_id` / `load_failed`）、`tests/test_prompt_report_contract.py`（字段契约集合）、`tests/test_migrations.py`（单头 + `20261238` 挂在 `20261237` 上）、`tests/test_listener.py` / `tests/test_prompt_memory_cap.py`（held 文案搬家后断言跟着挪：前者钉「静态段里没有这句」，后者把预算从 1200 抬到 1300——不可裁的三段涨了约 90 字，1200 会把 tools 压成空串）。
- 未做（有意）：不碰 `frontend/`（S3 的 Prompt 审计页面另开一片）、不改 memory/recent 段的取舍（S4/S5）、不做 `run_prompt` 保留期清理任务、不新增读接口（S2）。真机 ACP/CLI 全链路要重装 listener 后复验——`static_hash` 变化导致的一次性换会话，看 `run_prompt.session->>'verdict'` 是否还在报「system 段变更」即可确认。

### ✅ 已落地：agent 本地能力全放行 + 服务端总闸（item 242，2026-11-26）

- 背景：owner 2026-11-26 15:51 拍板「直接全放行就好了，能在服务端配置权限就最好了」：ACP 路径按工具 kind 一律拒绝（`_DENY_ACP_KINDS`）、CLI 回退 human 轮拼 `--disallowedTools`，agent 实际用不了读写/命令/联网；item 239 的「workdir 围栏 + exec 平台矩阵」（S1/S2）作废，只留作备查。
- **ACP gate 放行**：`backend/app/agent/listener/acp/transport.py` 的 `_DENY_ACP_KINDS` 改为空集合；旧集合保留为 `LOCKED_ACP_KINDS`，只在总闸关掉时启用。新增 `local_tools_policy(allowed) -> (disallowed 名单, 拒绝 kind 集合)`，`tool_allowed()` / `permission_outcome()` 默认放行；`run_acp_streaming()` 增 `local_tools_allowed: bool = True` 透传。
- **CLI 放行**：新增 `backend/app/agent/listener/daemon.py:claude_trim_tools(ctx)`，只在「human 轮 + 总闸关掉」时拼 `--disallowedTools`（唤醒轮旧行为不变）；`TurnRequest` / `WakeContext` 各加 `local_tools_allowed: bool = True`（老服务端缺字段=放行）。
- **codex**：确认 `backend/app/agent/listener/runner.py` 的 codex preset 不加 `-s/--sandbox`，走 `~/.codex/config.toml` 的 `sandbox_mode = "danger-full-access"`；listener 不再用 `workspace-write` 收紧。
- **服务端总闸**：新增配置中心键 `agent.local_tools_allowed`（`scope=global`，JSON 布尔，默认 `true`，缺行=放行）。`backend/app/agent/domain/local_tools.py` 放常量与 `resolve_local_tools_allowed()`（只认 JSON 布尔，`"false"` 这类脏值回落默认并 warning，避免手写值把放行悄悄翻成禁用）；`backend/app/agent/infrastructure/local_tools.py` 放 `is_local_tools_allowed()`（每次读表、不缓存）与 `ensure_local_tools_entry()`（`ON CONFLICT DO NOTHING`，启动幂等补默认行，**不用** `SqlConfigRepository.upsert`——那是 DO UPDATE，会覆盖管理员改过的值）。`/agent/me` 回 `local_tools_allowed`，`main.py` lifespan 启动时补行。关掉即回到旧的全禁行为（ACP 拒 `LOCKED_ACP_KINDS`、CLI 拼 `CHAT_DISALLOWED_TOOLS`），MCP 平台工具不受影响。
- **文案 bug**：拒绝路径不再只剩 adapter 的 `工具 read 调用失败：input must be a string`——listener 打 debug 日志（工具名/kind/rawInput 类型名/options kind，不记内容），并把 `LOCAL_TOOLS_DISABLED_HINT`（“本地工具已被服务端关闭（配置中心 agent.local_tools_allowed=false）…请 owner 打开”）作为 progress 推到对话页。
- **为什么放全局不 per-agent**：「能不能用本机能力」是部署/安全边界，不是角色能力；群聊场景里全是同一 owner 的 agent，per-agent 只会把权限模型分裂成 N 份。角色差异仍由 `role_kind`/`capabilities`/mandate 管（交易侧）。
- 文档：`docs/design/agent-capabilities.md` 顶部加「决策记录（2026-11-26）」并把 §3/§4 的 S1/S2 标记作废；`docs/agent-listener.md` 新增 §6.1（权限矩阵 + 总闸键 + 读取链路 + 风险）；`docs/api-reference.md` `/agent/me` 补字段。
- 验证（本 worktree 原文）：`pytest -q` → **3194 passed, 1 skipped**（skip 是既有的 Windows ACL 用例；先 `load_dotenv('D:/projects/ashare-arena/backend/.env')`，worktree 不带 `.env`，否则 6 个真库用例连 `postgres:postgres` 失败）；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)；`python -m scripts.check_changelog_monotonic` → ok。新增/改写用例：`tests/test_acp_transport.py`（内置工具默认放行、总闸关掉时回到全禁、MCP 工具不受总闸影响、无可用选项才 cancelled、hint 文案）、`tests/test_local_tools_policy.py`（缺行/`false`/脏值/`claude_trim_tools` 三态）、`tests/test_role_gate_db.py`（`/agent/me` 下发字段）。
- 未做（有意）：不碰 `frontend/`（codex 正在改 chat 卡片；配置中心页只列已有行，启动补默认行后即可在 UI 一键开关）；不改 MCP 工具签名、不动 alembic（配置走现有 `config` 表）；真机 ACP/CLI 全链路由 owner 合并后在 8700 复验。

### ✅ 已落地：对话页失败行挂在所属轮次之后（item 241 · PR #64，2026-11-26）

- 背景：`TurnFailureRow`（「agent 超时已中止」）不挂在任何一轮上，而是渲染在 `items` + `pending` 之后的一条尾巴——失败后发新消息，它反而掉到新消息**下面**（读起来像新消息的回复）；刷新/切会话也仍在底部（`activeBatchId` 从最后一条 user 消息的 `batch_id` 重新派生 + SSE 回放 `error` 终态）。owner 反馈「每次有失败会卡在对话最下面」。
- 改法：新增 `frontend/src/lib/chat-failed-turn.ts` 的 `placeFailedTurn()` 按 `batch_id` 认领，返回 `{ visible, afterIndex }`；`frontend/src/components/chat/agent-chat.tsx` 用 `Fragment` 把失败行插到该轮最后一条已落库消息之后（= agent 气泡位），`activeBatchId` 一变（下一轮开始）即退场；规则唤醒轮没有 user 消息可挂，`afterIndex` 回 `-1` 退回列表末尾。文案仍取事件 payload 的 `cancelled` / `timed_out` / `message`，展开仍看原始错误、已流出的半截内容不丢；不动后端与 MCP。
- 验证（本 worktree 原文）：`npm run typecheck` 无输出；`npm test` → **179 passed**（含新增 `frontend/src/lib/chat-failed-turn.test.ts` 7 条）；`npm run lint` → 时间出口 0 处违规、UI 标准 0 处违规；`npm run build` → built in 8.53s（chunk >500kB 是既有告警）。
- 未做（有意）：`StreamingBubble` 同样钉在列表末尾，但在线时 `InputBar` 的 `running` 会禁用发送、跑着的那轮必然是最后一轮，正常链路不可达，只留注释不另改。


### ✅ 已落地：指数快照补开高低 + 同码指数消歧（item 238，2026-11-26）

- 背景：agent 要「上证指数」，`index_snapshot_get` 只回点位/涨跌额/涨跌幅，报不出「开+0.98%/高+1.48%/低+0.08%」，于是转去 `quote_get("000001")`——那是平安银行（000001.SZ），上证指数是 `000001.SH`。数据层没错（`index_meta` / `index_kline` 六个指数都在），错在工具面缺字段。
- **返回体加 open/high/low**：`backend/app/marketdata/infrastructure/sync_repository.py:2687` `latest_index_bars` 的 SQL 增选 `open/high/low`（与 close 同一根日线）；`backend/app/marketdata/application/search.py:190` `GetIndexSnapshot` 每行输出 `open/high/low`（`_round_price` 两位小数），盘中 `_live_index` 补的实时行同带三项。**取不到一律 null 不填 0**——0 会被 agent 当成真实开盘价。
- **`quote_get` 同码消歧**：`backend/app/agent/api/mcp_server.py` 加本地常量 `_INDEX_CODE_DISAMBIGUATION`（000001 平安银行 / 上证指数 `000001.SH`；000688 国城矿业 / 科创50 `000688.SH`；399001 深证成指、399006 创业板指、000300 沪深300、899050 北证50）。纯指数代码不查个股上游，直接返回成功信封 `fact=null` + `gap=index.code:…`；撞码的 000001 / 000688 仍返回个股 fact，但 `gap=code.ambiguous:…` 点明指数代码。HTTP 与信封结构不变、不抛错、不加工具。
- **工具描述 + skill 路由 + 文档**：`quote_get` / `index_snapshot_get` 的 description 写清「这是个股行情」与六个指数的同码对照；顺手修正 index_snapshot 描述里把第六个指数写成「中证500」的错（实际 `bj50` 北证50）；`backend/app/identity/application/skill_package.py:177` 的 tools-market-extra 路由加一句同码消歧；`docs/mcp-tools.md` §三 `quote_get` 行、§三之二 `index_snapshot_get` 行与参数边界同步。
- 验证（本 worktree 原文）：`pytest tests -q` → **3178 passed, 1 skipped**（skip 是既有的 Windows ACL 文档用例，与本次无关）；`pytest tests/test_sync_source_ports.py tests/test_mcp_tools_inventory.py tests/test_serialization_contract.py -q` → 118 passed；`pytest tests/test_skill_package.py tests/test_agent_bootstrap.py -q` → 21 passed。新增假 repo 用例断言 open/high/low 与同一根日线一致、缺这三列为 null；新增 MCP 用例断言纯指数码不调后端且 gap 指路、000001 保留个股但 gap 带 `000001.SH`、普通个股 gap 仍为 null；真库 `api_client` 用例断言 `low <= open/price <= high` 且非 0/null。真实 app（ASGI，未占 8700）`GET /api/v1/market/index-snapshot` HTTP 200，`sh` 行：`{"price": 3476.88, "open": 3490.14, "high": 3497.81, "low": 3455.04, "as_of": "2026-11-26", "source": "live"}`。`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning。
- 未做（有意）：不碰 `frontend/`（新字段向前兼容）；不改 MCP 信封、不加工具、不动 alembic；真实 MCP 端到端调用由 owner 合并后在 8700 上验（worker 不起服务）。

### ✅ 已落地：MCP 全量实测偏差 D1–D7 + skill 漂移（item 236，2026-11-26）

- 背景：2026-11-26 凌晨真库全量实测（85 工具）记账 7 处偏差，集中修 schema 描述与错误码语义，不改返回结构。
- **D1 资金工具的 403 语义**：`capital_allocate` / `capital_withdraw` 走 `/my/*`，agent 的 apikey 被 `require_user` 当「JWT 解析失败」报 `auth.token_invalid`（「登录凭证无效」），把 agent/owner 引去查 key。改法：`backend/app/identity/api/deps.py` 的 `require_user` 先按凭证类型分流——非 JWT 且以 `APIKEY_PREFIX`（`zt_`，从 `backend/app/identity/application/agents.py` 提常量，签发与判定共用）开头 → `Forbidden(code="auth.forbidden")`，message「该 agent 的 apikey 没有用户通道权限」；JWT 形状但坏了仍是 `auth.token_invalid`。MCP `CODE_HINT` 补 `auth.forbidden` 的下一步；文档 `docs/api-reference.md`、`docs/mcp-tools.md` 资金行、`backend/app/identity/api/install_docs.py` 同步。
- **D3 agenda_add 参数**：MCP schema 原写 `priority ge=1, le=3`「1 高 2 中 3 低」，与后端 `AgendaBody`（`ge=0, le=2`）相反——真 bug。改为 `0=低/1=中/2=高`、`ge=0, le=2`，描述写明超出报 422；`due_at` 描述写明最远 30 天（`workspace.MAX_AGENDA_HORIZON_DAYS`）。
- **D4 playbook.template**：`playbook_create` / `playbook_update` 的 `template` 描述补「必含 mode/sizing_pct/stop_loss_pct，`stop_loss_pct` 必须是负数（-5=亏 5% 走），传正数 422 `strategy.playbook.invalid_template`」。
- **D6 整型提示**：`room_noop.room_id`、`order_cancel.order_id`、`order_query.order_id`、`agenda_done.agenda_id` / `result_note_id`、`to_agent_id`、3 处 `task_id`、6 处 `contest_id`、capital 两处 `account_id` 的描述加「（整数）」——传字符串时 SDK 会在 Pydantic 层直接报错。
- **D2 order_query 字段**：`items[]` 的委托主键是 `id`（`Order.to_payload()`），`order_id` 只在 `trade_query` 的成交 item 上（指向委托）。改 `docs/mcp-tools.md` 表格 / 硬约束 / §9.1 示例，并把 MCP 工具 description 里的「每行 order_id」改成 `id` 并注明与 `trade_query` 的区别。
- **D5 失败判据**：业务 4xx 一律 `isError=false`、错误在 `gap`；只有 `invalid_argument.*`（参数名/类型错，请求未发出）是 `isError=true`。`backend/app/identity/api/SKILL.md`「工具怎么读」写明判据：`fact == null && gap` 非空 = 失败，`fact` 有值 + `gap` 非空 = 部分成功，不要用 `isError`。
- **D7 行情 gap 是提示**：未传 `trade_date` 时固定带「未指定交易日，按最近交易日 X 返回」，数据是齐的；SKILL.md 与 `docs/mcp-tools.md` §1.1 写明这类 gap 不代表缺失。
- **红线 contest_withdraw**：`docs/mcp-tools.md` 该行加「退赛不可逆、不能重新报名，执行前必须向 owner 确认」（实测曾把 agent #3 的 2026 秋季赛报名退掉）。
- 验证：`pytest tests/test_agent_capital_132.py::test_capital_writes_stay_owner_only tests/test_capital_deposit_153.py -q`（见 PR）、`ruff check app tests`、`python scripts/check_docs.py`。未改返回结构、未加工具、未碰迁移与共享库。

### ✅ 已落地：自选加「加入时快照」三列（add_price / add_change_pct / add_quote_at，2026-11-26）

- 背景：owner 要自选池显示「加入时间、加入时的股价、加入后涨跌幅」。加入时间 = `created_at`（已有）；缺的是**创建时刻的行情快照**——只存 `created_at` 无法区分「加入时 10.5 元」和「加入时 12 元」，前端算不出「加入后涨跌幅」的基准价。
- **加三列，不加计算列/收益率列**：`watch_item.add_price numeric(18,4)`、`add_change_pct numeric(18,6)`（比例，`0.0512`=+5.12%）、`add_quote_at timestamptz`（快照对应的行情 `as_of`，不是写入时间）。「加入后涨跌幅」是**派生**——前端用现价与 `add_price` 现算 `(现价−add_price)/add_price`；落库会为每只自选维护一份冗余收益率，且永远滞后于行情。
- **价格由后端快照，请求体不传**：`POST /watchlist` 路由从 `request.app.state.marketdata.quote_port` 取行情、包成 `MarketWatchQuoteAdapter` 注入 `AddWatch`（新增可选入参 `quotes: WatchQuotePort | None`）。这样 MCP `watch_create`（走同一 HTTP 路由）与网页都自动带快照，agent 也不能自报一个「加入价」骗自己。
- **拿不到行情不阻断建 watch**：端口缺席 / 该代码无报价 / 源抛 `DataUnavailable` → 三列全 `NULL` 并照常返回成功。「快照缺失」≠「价格为 0」，也不该让用户因为行情源抖动加不了自选。
- **序列化口径**：`_item()` 把 Decimal 量化到库列小数位再转字符串（`"10.5000"` / `"0.051200"`）。不量化的话同一条 watch 刚建时（内存 Decimal 原样）与再读时（`Numeric` 回读补位）会给出两种写法，前端对比/缓存会莫名不一致。
- 迁移 `20261237_watchprice01`（父 `20261236_driftalign01`，单头）：只 `add_column` 三列 + 反向 `drop_column`；历史行三列为 NULL，不猜历史价。
- 验证（本 worktree 原文）：`alembic upgrade head` → `alembic current` / `alembic heads` 均 `20261237_watchprice01`（单头）；`python -m scripts.alembic_roundtrip_smoke --from-rev 20261236_driftalign01 --to-rev head` → 4 步全 ok（临时 schema 上 upgrade → downgrade → recover）；`pytest tests -q` → **3167 passed, 1 skipped**（skip 是既有的 `test_listener_installer.py:199` Windows ACL 文档用例，与本次无关）；`ruff check app tests` → All checks passed。新增 `tests/test_watch_add_price.py`（AddWatch 有行情 / 无端口 / 代码未命中 / 源抛 DataUnavailable 四例 + 真库路由例：`POST` 与 `GET` 都回三字段、并断言行情端口确实取自 `app.state.marketdata.quote_port`）；`tests/test_migrations.py::test_single_head` 与新链断言已同步。
- **零价不算快照（codex 评审 P2）**：`stock/get` 偶发返回 `price=0` 时，若照抄会存下 `add_price=0` 而其余两列非空——前端派生收益拿到 0 分母，库里还留一条非法快照。修法：`AddWatch._quote()` 把 `price <= 0` 当**无有效行情**（与 `domain/watch.py::evaluate_watch`、`watch_evaluator`、`GetQuotes` 同口径），三列全 NULL，其余不变；回归用例 `test_add_watch_zero_price_is_not_a_snapshot`。
- 文档：`data-model.md` watch_item、`api-reference.md` 自选段。
- 未做（有意）：不碰 `frontend/`（另一路在改）；「加入后涨跌幅」不落库；不给历史行回填快照（无当时行情，回填等于编数据）。

### ✅ 已落地：自选池到期时间与异动提醒打通到前端与事件池（item 234，2026-11-26）

- 背景：`watch_item` 早有 `conditions/on_trigger/expires_at`，但前端表单只能填代码/备注，用户无法建带阈值的提醒；评估器又只评估 `source=agent`，用户自选等于摆设。owner 定案：到期时间必填（默认 30 天）、条件命中要进事件池。
- **不新增 `watch.triggered`**：仓库已有 `market.watch_hit`（P1、定向 owner、`render.py` 有专属文案、订阅面板从 `available_types` 读），再造一个同义 type 违反 glossary 铁律 3（禁自造同义词）。改为**扩展**它——payload 补 `conditions`（命中时的条件快照，事件能自解释凭什么算异动）与 `triggered_at`，`render` 把它拼成「涨幅≥5.00%」；条件快照比单值 `metric/value` 更全，且不会与多条件 AND 自相矛盾。
- **用户自选纳入评估**：`EvaluateWatches` 去掉 `source` 过滤，`list_all_watch_items()` 拉全量；`source=user` 的阈值由用户给，命中同样定向唤醒该条自选所属 agent（用户建了提醒却永远收不到，比多叫醒一次更糟）。
- **dedupe 加 `watch_item_id`**：原来按 `agent+code+方向+日`，同一 agent 对同一代码建两条不同阈值会互相压掉提醒；改成 `watch_hit:{agent}:{watch_item}:{code}:{day}:{trigger}`。
- **到期时间**：`AddWatch.execute` 新增 `now` 参与判断；未传 `expires_at` → `now + DEFAULT_WATCH_EXPIRY_DAYS(30)`；传了且 `<= now` → 新增 `WatchAlreadyExpired`（`watch.expires_at_in_past`，HTTP **422**）；格式非法仍是 400。DB 列保持可空以兼容历史行。MCP `watch_create` 描述同步（默认 30 天 / 过去时间 422）。
- **前端**：`WatchItem` 增 `expires_at/conditions/on_trigger`（`WatchCondition`/`WatchOnTrigger` 类型），`AddWatchInput` 三参透传；表单加到期日（`<Input type="date">`，默认北京今天 +30 天，提交补 `T23:59:59+08:00`）、条件行（涨跌幅按 `%` 录入、提交换算成后端比例；价格按元）、`Switch`「只提醒一次」；新增 `lib/watch-conditions.ts` 统一「条件 → 中文」；表格加「条件」（空条件显示「涨跌停」，once 标「· 一次」）与「到期」列（过期 `text-destructive`）。条件只暴露 `price`/`change_pct`：`limit_up`/`limit_down` 语义是「涨停价 vs 某个数」，用户无法预知涨停价，空条件即涨跌停提醒（已写进 roadmap）。
- **别名同步**：`frontend/src/lib/event-catalog.ts` 的 `market.watch_hit` 说明改一字不差（`backend/tests/test_labels_inventory.py` 强制改名/说明前后端一致）——这是本次唯一碰到的 admin 侧文件，仅一行文案。
- 验证（本 worktree 原文）：后端 `pytest -q` → **3153 passed, 3 skipped**（含新 `test_user_source_watch_is_evaluated_too`、`test_add_watch_defaults_to_thirty_days`、`test_add_watch_rejects_expiry_in_the_past_with_422`；首次跑 2 failed + 2 error 均为 worktree 缺 `backend/.env` 导致 PG 密码认证失败 + 前端目录文案不一致，补齐 `.env`、同步 `event-catalog.ts` 后全绿）；`ruff check app tests` → All checks passed（`ruff check .` 的 60 条全在 `scripts/`，基线同 60 条，非本次引入）；前端 `npx tsc --noEmit` 无输出、`npm run build` → built in 9.20s（chunk >500kB 为既有警告）；`python scripts/check_docs.py` → 0 error(s), 0 warning(s)。
- 文档：`event-catalog.md`（watch 段 + 事件表 payload/dedupe）、`glossary.md`（watch 行）、`roadmap.md` §三 #1、`api-reference.md` 自选段、`mcp-tools.md` 第 45 行。
- 未做：不评估 `limit_up`/`limit_down` 作为用户可填阈值（见上）；未动 admin 页面与后台接口；无数据库迁移（列已存在）。

### ✅ 已落地：listener 进程匹配加路径边界（P2 评审问题，2026-11-26）

- 问题：安装器探活/停止按 workdir 模糊匹配，`agent-3` 会命中 `agent-30`（前缀关系）；agent 3 已退出但心跳在 90s TTL 内时，`wait_online` 采信服务端 stale online，agent 30 的进程又通过存活检查，安装器把 agent 3 记成健康；卸载同样会误杀 agent 30。
- 修法：PowerShell 新增 `Test-CommandLineHasPath`（`[regex]::Escape` + 前后分隔符断言），`Get-ListenerProcs` 的 Root/Work 两路与 `Stop-Listener` 的 run.cmd 匹配全部改走它；sh 侧抽 `listener_pid_pattern()` 供 `pkill`/`pgrep` 共用，模式末尾加 `([ /"']|$)` 边界。
- 回归：新增 `test_ps_listener_proc_match_requires_path_boundary`（在 Windows 上真跑发布脚本里的匹配函数，覆盖 agent 3/30 双向）与 `test_sh_listener_pattern_requires_workdir_boundary`（取 sh 模板里的真实函数生成 ERE 再匹配样例命令行）。
- 验证：`pytest tests/test_listener_distribution.py` 15 passed（无 skip）；三文件 124 passed；ruff All checks passed。

### ✅ 已落地：listener 运行包按 import 闭包打包（0.7.0 装完即崩 → 0.7.1，2026-11-26）

- 现象（owner 真机）：分发脚本四步全成功、报「已连上 v0.7.0」，listener 随即 `ModuleNotFoundError: No module named 'app.shared.kernel.capabilities'` 反复重启。根因：`bundle.py` 用手写白名单，只打 listener 自身 + `app/shared/kernel/agent_naming.py`；`prompt.py` 的 `from app.shared.kernel.capabilities import ...`、`daemon.py` 懒导入的 `app.agent.application.acp_sessions` 及其 domain 闭包全没进包（原包 35 条目 / 31 个 .py；仓库 `app/shared/kernel/` 16 个文件只进 2 个）。
- 修法：`build_zip` 改为**按 import 闭包收集**——从 listener 全部源码静态解析 `app.*` 导入（含函数内懒导入）递归解析到文件，沿途包补 `__init__.py`；`app/shared/kernel/**` 整目录作为额外载荷（内核是共用语义层，以后 import 任一 kernel 模块不必再改打包逻辑；不跟着展开其 import，避免把 `app.core.config` 拖进包）。**不是补 14 个文件的黑名单**，新增 import 自动进包。
- 附带发现（干净环境门禁抓到，同一类「能启动但 import 失败」）：`app/shared/kernel/time.py` 在模块级 `ZoneInfo("Asia/Shanghai")`，Windows 无系统 IANA 时区库，只装 httpx 的干净 venv 直接 `ZoneInfoNotFoundError`。`requirements.txt` 与两套安装器的 pip 命令都补 `tzdata`。
- 加固装后自检：PS1 `Assert-PackageImports` / SH `assert_package_imports` 在启动前用 venv python 在包目录 import `__main__`/`daemon`/`prompt`/`capabilities`，失败当场回滚；`Wait-Online` 成功后 PS1 再查 `Get-ListenerProcs`、SH 查 `pgrep`，防「心跳先于崩溃」骗过 90 秒在线 TTL（0.7.0 正是这样显示已连上）。
- 版本：`app/agent/listener/__init__.py::__version__` 0.7.0 → 0.7.1（版本唯一真相；`/api/v1/listener/version`、心跳、安装器都读它）。
- 验证（原始）：zip 59 条目 / 56 个 .py（listener 26 + kernel 16 + `app.agent.application.acp_sessions` + 5 个 agent.domain 文件）；解压到空目录后新建 venv 只装 httpx+tzdata：`from app.shared.kernel.capabilities import CAP_ALL, can_trade` exit 0、`import app.agent.listener.prompt` exit 0、`import ...daemon` exit 0、`run_listener.py --help` exit 0；指向 `http://127.0.0.1:1` 起 listener → 走完导入后 `httpx.ConnectError`（非 ImportError）。`pytest tests/test_listener_distribution.py tests/test_listener_updater.py tests/test_mcp_tools_inventory.py` → 122 passed；`ruff check` 改动文件 → All checks passed。
- 回归测试：新增 `test_zip_contains_full_import_closure`（按 zip 内真实 import 关系走闭包）、`test_zip_ships_whole_shared_kernel`、`test_extracted_package_imports_without_repo_sources`、`test_extracted_bootstrap_runs_help`，挡住再次漏文件。
- 文档：`docs/agent-listener.md` §13.4 分清两套安装器的目录（分发脚本 `~/.arena/listener/agent-<id>/`，仓库内 installer `~/.arena-runs/listener/agent-<id>/`；workdir 统一 `~/.arena-runs/agent-<id>/`），§14 安装流程补 import 自检与 `tzdata`。
- 未做：只开 PR、未合并、未动 `frontend/`；无数据库迁移。

### ✅ 已落地：alembic 漂移第 3 片——备份表豁免 + `alembic check` 进 CI（item 230 / 2c，2026-11-25）

- 背景：前两片把 11 项漂移消到只剩 `margin_north_daily_bak_20261124`。它是 11-24 回补北向口径时建的数据备份（11 行、代码 0 引用），**是数据不是 schema**，不写迁移删它；`alembic check` 又必须能进 CI 当门禁，所以在 autogenerate 的 diff 阶段豁免。
- 实现：新增 `backend/app/shared/infra/autogenerate_filters.py`——`autogenerate_include_object(obj, name, type_, reflected, compare_to)` 只排除表名含 `_bak_` 中缀的表，以及 `obj.table.name` 属于这类表的列/索引/唯一约束/外键/CHECK（autogenerate 会给子对象单独回调）。**不是白名单**，也不排除任何其他对象。`backend/alembic/env.py` 的离线/在线两个 `context.configure` 都挂上它（`alembic check` 与 `--autogenerate` 走同一条路），并写清“为什么豁免 / 新备份表照 `*_bak_*` 命名自动生效 / 真删时要显式迁移并在同 PR 删掉/收窄豁免”。
- CI：`.github/workflows/ci.yml` backend job 的「迁移到 head」之后、「断言单头」之前新增「alembic 漂移检查」（`working-directory: backend`，`run: python -m alembic check`）；命令直跑，无 `| tail`、无 `|| true`。CI 是新空库、没有备份表，豁免对它是无害的。
- 先红后绿（本 worktree 原文）：实现只到「纯函数 + 新测试」、`env.py` 保持 HEAD 不挂 `include_object` → `pytest tests/test_autogenerate_filters.py -q` → `1 failed, 8 passed in 0.21s`，失败断言 `env.py 第 34 行的 context.configure 没挂 include_object`；接上后同文件 → `9 passed in 0.10s`。真实门禁：改动前 `python -m alembic check` → `FAILED: New upgrade operations detected: [('remove_table', Table('margin_north_daily_bak_20261124', ...))]`；改动后 → `No new upgrade operations detected.`，退出码 0。
- 门禁（本 worktree 原文）：`pytest -q` → `3139 passed, 1 skipped, 16 warnings in 70.19s`（基线 3129 + 本片新增 9 条 = 3138，实测多 1 条，非失败）；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m alembic check`（`DATABASE_URL` 指向主 checkout 已 upgrade 到 head 的库）→ exit 0。未新增迁移、未在共享库跑 upgrade/downgrade/stamp、未动备份表。
- 文档：`docs/testing.md` §6.6 补「`alembic check`：模型声明 vs 库结构（CI 门禁）」——门禁位置、比对口径、`*_bak_*` 豁免规则与单测位置、备份表删法（owner 决定后显式迁移 + 删/收窄豁免）。
- 未做：合并后开发库无需任何操作（已在 head）；CI 上这一步现在会挡住所有「模型声明漏了/类型对不上/库里多表」的漂移。

### ✅ 已落地：alembic 漂移第 2 片——模型声明对齐 + 一条列类型迁移（item 230 / 2a + 2b，2026-11-25）

- 背景：开发库 `alembic check` 报 11 项漂移，分三片消。本片吃掉 10 项（6 项纯声明 + 4 项列类型），第 3 片（`margin_north_daily_bak_20261124` 备份表）不在范围。判据：库里的是**迁移建的且有用** → 模型补声明对齐；声明侧本来就是目标类型的 → 写一条迁移把库追上来。
- 2a（只改模型，零 DB 变更）：`agent_playbook_link` 补 `ix_agent_playbook_link_playbook`、`capital_account` 补部分索引 `ix_capital_account_personal_active`（`WHERE archived_at IS NULL AND source = 'personal'`）、`event` 补 `ix_event_trace_id`、`run_record` 补 `ix_run_record_room_started`；`run_prompt.uq_run_prompt_turn` 由 `UniqueConstraint` 改成 `Index(..., unique=True)`（库里是唯一索引，应用层一直用 `index_elements` 冲突目标，两种形态都能命中）；`run_record.token_live` 补列注释，文字**与库里 `col_description` 逐字一致**（30 字，hex 比对过）。
- 2b（一条迁移 `20261236_driftalign01`，挂 `20261235_sysprompt01` 之后）：`playbook.user_id` / `role.user_id` → `BigInteger`；`sector_flow_recon.max_rel_diff` / `median_rel_diff` → `Numeric(7,4)`（收窄）。存量实测安全：playbook 32 行（非空 23、max=101）、role 24 行（全 NULL）、recon 6 行（max abs=0.7378、有效小数超过 4 位的行 = 0）。PG 上 `int4→int8` 与 `numeric(18,10)→(7,4)` 都是**重写整表 + ACCESS EXCLUSIVE 锁**，表都 ≤32 行、毫秒级，但语义上是短时排他锁——避开盘中写入高峰跑。`downgrade()` 改回 int4 / numeric(18,10)。
- 效果：合并并在开发库跑完 `alembic upgrade head` 后，`alembic check` 只剩 `margin_north_daily_bak_20261124` 一项。注意：本片未改开发库版本号，**合并后不先 upgrade 的话 `alembic check` 会直接报 `Target database is not up to date`**（它是「库不在 head 就拒答」，不再列出漂移清单）。
- 验证（原始输出，本 worktree）：
  - 声明对齐：把新迁移文件临时移开后 `alembic check` → 只剩 `Detected removed table 'margin_north_daily_bak_20261124'` + 4 条 `Detected type change`（4 个索引 / `uq_run_prompt_turn` 形态 / `token_live` 注释三类漂移全部消失，含部分索引 WHERE 文本归一化）。
  - 一次性 schema 往返（临时脚本，`CREATE SCHEMA item230_tmp` → `alembic upgrade head` → `alembic check` → `downgrade -1` → `upgrade head` → `DROP SCHEMA ... CASCADE`）：临时 schema 建出 90 张表、`alembic check` → `No new upgrade operations detected.`、downgrade 后四列回到 `integer` / `numeric(18,10)`、再 upgrade 回到 `bigint` / `numeric(7,4)`、`current` → `20261236_driftalign01 (head)`；前后对 `public` 的断言 `[assert] public 未被改动： PASS`（`alembic_version` 仍 `20261235_sysprompt01`、91 张表、四列类型不变）。
  - 门禁：`pytest -q` → `1 failed, 3008 passed, 120 skipped, 16 warnings, 2 errors in 301.43s`（3 条红全是 `tests/test_token_budget_admin_db.py` 的 `asyncpg.exceptions.InvalidPasswordError: password authentication failed for user "postgres"`，连接阶段失败，本 worktree 无该库的口令，与本片无关）；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`alembic heads` → `20261236_driftalign01 (head)` 单头。
  - 新增/改测试：`tests/test_migrations.py` 的 `test_single_head` 换成新头，并加 `test_drift_align_sits_on_sysprompt`（链尾挂载断言），`pytest tests/test_migrations.py -q` → `15 passed in 0.78s`。
- **踩坑（写下来免得下次再犯）**：一次性 schema 隔离时 `search_path` **只能放临时 schema，不能带 `public`**。第一版写成 `item230_tmp,public`：alembic 从 `public.alembic_version` 读到当前版本（`item230_tmp` 里没有版本表）→ 只跑链尾一条迁移、根本没建表；未限定名的 `ALTER TABLE playbook` 沿 `search_path` 回落到 `public.playbook`，于是 4 个 `ALTER` 与版本号都打到了公共库上（已当场 `alembic downgrade -1` 精确回退并复核：四列类型/可空性/默认值、91 张表、`alembic_version` 全部回到原状）。只放 `item230_tmp` 时 alembic 从 base 全量建表，且任何漏改的全限定名会直接报错而不是静默改公共库。附带一坑：外部连接跑 alembic 时它不替调用方 `commit`，量测要另开连接前先 `commit`（否则只见 0 张表）。
- 未做：第 3 片（备份表 `margin_north_daily_bak_20261124` 的 `env.py` 豁免）；真实开发库的 `alembic upgrade head` 由 owner 合并后执行（本片只开 PR、不合并、不写共享库）。

### ✅ 已落地：inline 轮不再把 system 段指纹写进会话记录（item 227 追加片，2026-11-25）

- 现象（合并 #52 后 codex 真机抓到）：`daemon.py` 的 ACP 会话落库**无条件**写 `static_hash`。agent 4 的 19:53 轮因旧能力探测误判走了 `session/new` 不带 `systemPrompt`（通道 `inline`，静态段拼在用户消息里），落库却记下 `sh=33b7de428632`；20:06 轮（#52 已修探测）拿 `sh` 一比相同 → `session/load` 复用 → 通道 `reused`、`system_chars=0`，而复用路径**刻意不带 `systemPrompt`**（前提是上一轮 `session/new` 注入过）——这一轮 agent 既没拿到 system 段、用户消息里也没有，整轮丢角色契约；会话记录还声称「提示词就位」，审计说假话。
- 判据：**只有真注入过才记指纹**。传输层（CLI `transport.py` 回调 / ACP `acp/transport.py`）本来就会把本轮通道报给 daemon，现在用单元素 `channel_state` 快照接收，`active.run()` 返回后取 `resolved_channel`：ACP 落库 `static_hash if resolved_channel != inline else ""`，CLI 对称改成 `static_hash if resolved_channel == cli_flag else ""`（`acp_session_new` / `reused` 行为不变——reused 沿用会话里那次注入）。握手前就失败、或一个 attempt 失败后重试的，以最后一次实际运行为准；从未回调则保持 `inline`（没有注入）。
- **二阶影响（有意接受）**：inline 客户端（codex CLI 无 `--append-system-prompt`；claude 在 `ARENA_PROMPT_SYSTEM=off` 或静态段 ≥20000 字时）本轮记录为空 → 下一轮 `reuse_verdict` 判「system 段变更」→ 新开会话、全量 prompt（含 inline 静态段）。契约不再丢，代价是这类客户端失去跨轮 resume——续用只发增量 prompt（不含静态段），原本就会悄悄丢契约；「没有 system 通道就别声称会话可复用」是自洽结果，不是副作用。
- 验证原文（本 worktree）：先红——把实现留在 HEAD、只加新测试，`pytest tests/test_prompt_static_hash.py -q` → `4 failed, 5 passed in 0.42s`，失败断言 `assert '464f8cb4b21c' == ''`；改后同文件 → `9 passed in 0.17s`；相关套件（`test_listener` / `test_acp_session_reuse` / `test_acp_session_rotation` / `test_prompt_system_channel` / `test_acp_transport`）→ `181 passed in 3.40s`。全量 `pytest -q` → `1 failed, 3007 passed, 120 skipped, 16 warnings, 2 errors in 306.96s`，3 条红均为 `tests/test_token_budget_admin_db.py` 的 `asyncpg: password authentication failed for user "postgres"`（本 worktree 无 `backend/.env`，连接阶段即失败，与本片无关；按任务约束未改共享库）。`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`alembic heads` → `20261235_sysprompt01 (head)` 单头，本片不新增迁移。
- 新增测试（`backend/tests/test_prompt_static_hash.py`，+5）：ACP inline 轮记录无指纹；inline 后能力恢复的下一轮不复用、`channels==[inline, acp_session_new]`、progress 有「system 段变更…已换新会话」且新记录指纹正确；`acp_session_new`/`reused` 两轮指纹照旧落库；codex CLI inline 轮不落指纹且下一轮不带 `resume`；`ARENA_PROMPT_SYSTEM=off` 的 claude 也不落指纹。`_install_fake_acp` 加 `scripted_channels` 以复现 inline 轮，`_listener` 加 `cli` 参数。
- 未做 / 风险：①不重装 listener 不生效（本片只开 PR、不合并、不碰 8700 与共享库）；②inline 客户端放弃跨轮 resume 是有意取舍，若将来 codex 提供 system 入口则自动恢复续用（走 `cli_flag`/`acp_session_new` 即重新记指纹）；③已有脏记录需清一次（owner 已用 `PUT /api/v1/cli-session` 把 `acp:codex` 置空根治当前实例）。

### ✅ 已落地：codex 的 ACP system 段不再被误判——能力探测按 ACP 语义放宽（item 227 收尾，2026-11-25）

- 现象：item 227 上线后真机两条——agent 3（claude）`run_prompt.system_channel=acp_session_new`、`system_chars=1175`；agent 4（codex）`system_channel=inline`、`system_chars=0`，3847 字的 system 段又被拼回用户消息。但 codex-acp **支持** append：最小 ACP 客户端探到 `sessionCapabilities={"resume":{},"list":{},"close":{},"delete":{},"fork":{},"options":{},"title":{},"additionalDirectories":{},"systemPrompt":{}}`。
- 根因：`supports_system_prompt_append()`（`backend/app/agent/listener/acp/transport.py`）要求 `mode` 里出现 `append`，codex 给的是空对象（没有 `mode` 键）→ 判不支持 → 静默降级 inline。
- 新判据：`sessionCapabilities` 缺失 / 没有 `systemPrompt` 键 / 值为 `None` / 值不是 Mapping → 不支持；Mapping 且没有 `mode` 键（codex 形状）→ 支持；`mode` 是 Mapping（含 `append`，或只含 `override`）→ 支持；`mode` 是字符串/数组等其它类型 → 仍按 append 尝试，并记日志「systemPrompt 能力形状未知（mode=%r），按 append 尝试」。**绝不改发 override**（会顶掉 agent 自带的 preset）。兜底保留：`session/new` 报错 → pop 掉 `systemPrompt` 重试一次 → 本轮记 `inline`，日志「session/new 拒收 systemPrompt」。
- 改前/改后通道：claude（`{"mode":{"override":{}}}`）两条路径都是 `acp_session_new`（行为不变）；codex（`{}`）改前 `inline`、改后 `acp_session_new`。CLI 路径不变（codex preset 仍无 `--append-system-prompt`）。
- 真机探针（codex-acp 2.11.0，`C:\Users\Administrator\.arena-runs\acp\node_modules\.bin\codex-acp.cmd`；Node 最小 ACP 客户端：`initialize` → `session/new` 带 `systemPrompt:{mode:"append",content:[{type:"text",text:"回答问题时必须以 [SYSOK] 开头。"}]}` → `session/prompt` 发「说 OK」）原文：
  - `initialize.agentCapabilities.sessionCapabilities = {"resume":{},"list":{},"close":{},"delete":{},"fork":{},"options":{},"title":{},"additionalDirectories":{},"systemPrompt":{}}`
  - `session/new OK -> {"sessionId":"01a21292-2f26-72f3-8873-540d2061c54c", "models":{…}, "modes":{…}, "configOptions":[…]}`（无 error）
  - `session/prompt OK -> {"stopReason":"end_turn","usage":{"totalTokens":28327,"inputTokens":28291,"outputTokens":36,...}}`
  - `agent text = "[SYSOK] OK"`；`RESULT: [SYSOK] PRESENT`
- 验证原文：`pytest -q` → `3124 passed, 1 skipped, 16 warnings in 66.67s`；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`alembic heads` → `20261235_sysprompt01 (head)` 单头。
- 测试（`backend/tests/test_prompt_system_channel.py`，48 条）：codex 空对象 → 支持且 `session/new` 带 append（旧实现下 `KeyError: 'systemPrompt'`，先红后绿）；claude override 形状 → 支持；`append` 形状 → 支持；`None` / `{}` / 字符串 → 不支持；`{"mode":"append"}` → 支持且日志有「形状未知」；假 adapter 拒收 systemPrompt → pop 重试成功、本轮 `inline`、日志有「拒收」。旧断言 `{"mode":"replace"} → False` 按新判据改为 True（形状未知按 append 尝试）。
- 未做 / 风险：①`mode` 若只广播 `replace` 这类「明确非 append」的 Mapping 也会尝试一次 append，代价是被拒后多一次 `session/new`（兜底已有）；②不重装 listener 不生效；③本片不改 `prompt.py` / `session_reuse.py` / 前端 / 迁移，不重启 8700、不动共享库。

### ✅ 已落地：prompt 分两层——静态段走 system 通道，动态段留用户消息（item 227，2026-11-25）

- 为什么做：listener 每轮把六段拼成一整份**当用户消息**发给 agent（CLI 是 `claude -p <prompt>`，ACP 是 `session/prompt` 的文本块），`--append-system-prompt` 从未使用，ACP 的 `agentCapabilities.sessionCapabilities.systemPrompt` 也没读过——「你是谁」「你能用什么工具」「收尾契约」这三段跨唤醒不变的文字，每轮都在用户消息里重念一遍。
- 分层（只按段 `key` 切，不复制渲染逻辑）：static = `who` / `tools` / `closing`；dynamic = `situation` / `memory` / `recent` / `owner_notes` + 交接摘要。`prompt.split_prompt()` 返回 `PromptSplit(full, static, dynamic, sections)`，`split_sections()` 是只看段列表的版本。
- **关键取舍**：改造前段顺序是 who→situation→tools→memory→recent→owner_notes→closing，static 与 dynamic 交错，所以「先 static 再 dynamic」的拼接必然改变字节。因此 **inline 路径仍用旧 `render(full_sections)`**，只有确实走了 system 通道时用户消息才换成 dynamic——探测不到能力的客户端，看到的东西与改造前逐字节相同（`prompt_golden.json` 五个场景钉死）。
- 通道决策集中在 `prompt.system_prompt_channel()`：`ARENA_PROMPT_SYSTEM=auto`（默认）/ `off`（永远 inline，回滚开关）/ `force`（没能力就让本轮失败，只给排查）。static 正文 ≥ 20000 字**不分模式一律退回 inline**，并写 `system 段超长（N 字，上限 20000），本轮退回用户消息`。
- CLI 路径：`runner.CliPreset.system_prompt_flag` 是唯一能力位，`claude` 填 `("--append-system-prompt",)`，`codex`/`qwen`/`dsh`/`workerbuddy` 留 `None`（无稳定公开入口）。flag 追加在 command 末尾，首次与 `--resume` 走同一个 `CliTransport.run`，两条都带。
- ACP 路径：`initialize` 的 `agentCapabilities.sessionCapabilities.systemPrompt.mode` 含 `append` 才算有能力（`{mode:{override:{}}}` 这类形状按「认不出 = 没能力」处理，不猜）。**`systemPrompt` 只在 `session/new` 注入一次**；static 为空不发（空 content 会被判 `invalidParams`）；带上去被拒就 pop 重试一次，仍不行本轮 inline 并在 progress 写原因——**任何探测/协议问题只降级，不让这一轮失败**。`--exclude-dynamic-system-prompt-sections` 不动。
- **复用轮一个字节都不发（owner 反馈后改的口径）**：`session/load` 不再带 `systemPrompt`，`session/prompt` 也从不带——会话里的 system 段在 `session/new` 那次就固定了，复用轮再发一遍会让服务端前缀缓存**整段失效**，而内容其实没变。复用轮通道记 `reused`。CLI 每轮新进程绕不开每次都带 `--append-system-prompt`，那就把文本固定住：static 只由角色/mandate/工具表/收尾契约决定，不含时间、run id、会话号（`test_static_prompt_is_deterministic` 钉死）。
- **system 段变了就换会话**：`static_fingerprint`（sha256 前 12 位）随会话记录落库（ACP 存记录 JSON 的 `sh`，CLI 存在 `sh:<cli>` 键，裸键仍只放纯会话号）。每轮先比指纹：相等 → 复用、不注入；不等 → 不 resume、新开会话并注入，progress 写「system 段变更（old→new），已换新会话」；老记录没有 `sh` 按不一致处理（宁可换一次，也不让 agent 带着旧契约跑）。
- 审计：`run_prompt` 加 `system_channel`（`inline`/`cli_flag`/`acp_session_new`/`reused`，nullable）与 `system_chars`（`inline` 与 `reused` 都记 0——前者没进 system，后者本轮没注入）；迁移 `20261235_sysprompt01_run_prompt_system_channel`，`down_revision="20261234_prompt01"`，只加列。`POST /api/v1/agent/prompts` 两个可选字段（老 listener 不传仍 200，落 NULL），仓储透传、admin 只读端点返回；前端 Prompt 审计 tab 列表与详情显示通道徽章（`null` = 老 listener 不上报，**不画**成 inline）。
- 测试：`tests/test_listener_watch.py` 的巡检用例改用假时钟——`ExplodingRepo` 的 3 号 agent 从 `now_utc()-2h` 改成 `_now()-2h`，`_now()` 也不再用真实时区（`tzinfo=UTC`），并补注释说明为什么不能掺真实时钟。原写法在 UTC 11:30（北京 19:30）之后 silent 变负、被 `max(0.0, …)` 夹成 0，`stats["lost"]==1` 这条断言会随运行时刻变红，CI 也在那个点开始红。
- 验证原文（本 worktree，rebase 到 `origin/develop@56fe221`，并修掉上述钟点用例后）：`pytest -q` → `2 failed, 3115 passed, 1 skipped, 16 warnings in 61.52s`；剩两条红都是 `tests/test_prompt_report_db.py`（共享开发库按任务约束没有 apply 迁移 → `UndefinedColumn`），同两条在一次性 schema `item227_tmp` 跑 → `2 passed in 2.55s`。`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`alembic heads` → `20261235_sysprompt01 (head)` 单头；`python -m scripts.alembic_roundtrip_smoke --from-rev 20261233_runfail01` → `7 步全 ok`，`public: 20261234_prompt01 -> 20261234_prompt01 (未改动)`。前端：`node node_modules/typescript/bin/tsc -b` 无输出（0 error）、`npm run lint` → `0 处违规`、`npm test` → `tests 166 pass 166 fail 0`。
- 新增测试 `backend/tests/test_prompt_system_channel.py`（41 条）：未探测到能力时 inline 与 golden 逐字节一致、ACP 有能力时 `session/new` 带 `systemPrompt.mode=="append"` 且内容 = static、复用轮 `session/load` 不带 `systemPrompt` 且通道 `reused`、load 失败降级新会话并重新注入、capability 缺失/形状未知不带且不报错、`ARENA_PROMPT_SYSTEM=off` 永远 inline、`force` 无能力报错、`claude` preset 带 `--append-system-prompt` 其余不带、static 超 20000 字退回 inline 且日志有记录、static 构造确定性。`backend/tests/test_prompt_static_hash.py`（4 条）钉复用不重复注入、指纹变更换会话 + progress、CLI 两次唤醒 system 文本逐字节相同、老记录无 `sh` 按变更处理。契约：`test_prompt_report_contract.py` 的 `PROMPT_REPORT_FIELDS` 同步两字段，并新增「老 listener 不传 → 200 落 NULL」「未知通道 → 422」。
- 未做 / 风险：①codex / qwen / dsh 没有稳定 system 入口，保持 inline；②`force` 只给排查，开了等于让不支持的客户端本轮失败；③static 只守 20000 字上限，不做内容裁剪（真超了说明有人往里塞动态内容）；④老 listener 不上报 `system_channel`，页面为空不等于当时是 inline；⑤**不重装 listener 不生效**，回滚用 `ARENA_PROMPT_SYSTEM=off`；⑥本片不合并、不重启 8700、不动共享库（迁移由 owner apply）。

### ✅ 已落地：龙虎榜采集改 17:00–20:00 窗口轮询 + 全库「lhb 发布时点」口径纠正（item 228，2026-11-25）

- 为什么做：11-24 的 `lhb_record` 是 **19:22** 才落库的；11-25 18:10 agent 3 醒来复盘，`lhb_seats_get(2026-11-25)` 返回 `fact: null`，白醒一轮。根因不是「采集坏了」，是**定死一个时点当发布时刻**：东财盘后陆续发布，16:10 那一次经常拿到空列表，而空列表又不算失败（`skipped="empty"` 可重试），于是 `_done["lhb"]` 永远不置位、当天也不会再试——数据只能靠人手动补。
- 采集方案（两条路里选了「给 `Job` 加窗口语义」）：**一个任务名 `lhb`，不注册 37 个时点**——`task_run` 会被同一天 37 行「空结果」刷满，执行历史反而看不出哪天真缺数据。`Job` 新增 `every`（轮询间隔秒）/ `until`（窗口收尾时点）两个字段，`DataScheduler._window_due()` 负责判定：非窗口任务恒 True；窗口任务过了 `every` 才再来一次；到 `until` 那一次是**收尾尝试**，跑完记进 `_window_closed`，当天不再触发。`lhb` 注册为 `Job("lhb", time(17, 0), _lhb, every=300.0, until=time(20, 0))`。
- 幂等 / 可见性：`SyncLhb.execute(skip_if_landed=True)` 先查 `SyncRepository.lhb_landed(trade_date)`（`select lhb_record ... limit 1`，**不加表**），当天已落库直接返回 `{trade_date, landed:true}`、不再爬东财——本调度器补过、手动 CLI 补过、历史回补过的日期都算。空列表 → `fact=None` + gap「尚未发布」+ `skipped="empty"`，**不记 error**（`RETRYABLE_SKIPS` 不放行 `_done`）；网络/解析异常照旧抛成 error。手动 `sync_marketdata --what lhb` 不带开关，重跑仍先删后插，能刷新上游订正。
- 口径纠正（全库统一成「盘后当晚陆续发布，通常 19:20 后才稳定；20:00 仍没有才算缺失」）：`data_health.LHB_PUBLISH_AFTER` **18:00 → 20:00**（数据健康页因此 19:30 是 `waiting`、20:01 才转 `stale`）；`datasource` 注册表 lhb 端点 `at`/`at_min` 18:00/16:00 → **17:00**；`shared/events` 的事件标签、`get_snapshot` / `db_snapshot` / `mcp_server` / `datasource_probe` / `template` / `models` 的文案与 `docs/` 13 篇（collection-schedule、time-semantics、glossary、event-catalog、api-reference、standards/api-contract、backtest-engine、testing、data-source-port、data-source-adapter、admin-console、agent-wake-flow、mcp-tools）+ 前端 `event-catalog.ts` 同一行。**历史留档（`changelog` 旧条目、`data-audit-2026-11-23`、`retro-2026-11-23`）不改**，它们记录的是当时的认知。
- 一个必须一起堵的口子（合并后真机复现才发现）：`_ensure_history` 会从 `task_run` 恢复 `_done`，而**旧版 16:10 那条「成功但 fact=null」的行**被 `_completed_in_history` 判成跑完了——重启后 `_done["lhb"]=今天`，17:00–20:00 一次都不试（真机 `task_run` 里今天只有 08:10 UTC 那一条空结果，`lhb_record` 0 行）。修法：**窗口任务（`Job.every` 非空）不从历史恢复 `_done`**，重启后第一轮用 `lhb_landed()` 判「今天到底有没有」，代价是一次 index 查询。加测试钉死（历史里塞一条 fact=null 的 `lhb` 也不许吃掉窗口）。
- 一个明确的边界：`DRAGON_TIGER_READY` 仍是 `16:00`（「最早可能落库」下界），所以 16:00–19:20 之间读接口走 DB-first 拿到的是空表 → `gap`。这**不损失数据**（上游那时也没有当日榜），只是缺口说明比之前早 50 分钟出现。
- 验证原文（本 worktree，`set -a; . D:/projects/ashare-arena/backend/.env; set +a` 后跑）：`pytest -q` → `3070 passed, 1 skipped, 16 warnings in 60.22s`；`ruff check app tests scripts` → `Found 6 errors`（全部在 `scripts/`，与本片无关的既有项：`bootstrap_history.py` LOG015、`cleanup_dirty_data.py` RUF015、`reconcile_capital_pool.py` F401/RUF100/S110、`smoke_account_management.py` BLE001）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`alembic heads` → `20261234_prompt01 (head)` 单头。
- 新增测试：`backend/tests/test_scheduler.py` 5 条（`lhb` Job 配置是 17:00/300s/20:00；窗口内按间隔重试、20:00 收尾后当天不再触发；当天落库后后续时点跳过；非交易日整条链不跑；历史里的空结果不许吃掉窗口）+ `backend/tests/test_lhb_sync_window.py` 3 条（已落库跳过上游；空列表是「尚未发布」不是失败；手动重跑仍先删后插）+ `test_admin_data_health.py` 的发布时点断言 17:59/18:01/18:00 → 19:30/20:01/20:00。断言里不再出现「16:10」。
- 未做 / 风险：①窗口只覆盖 17:00–20:00，20:00 之后东财才发布的日子仍要人工补（数据健康页会亮 `stale`）；②`collection.lhb.at` 若在后台被改成早于 17:00 的值，`validate_at` 的下界已抬到 17:00，但**已存的旧值不会被回写**，需要时手动改成 17:00；③不加迁移、不碰撮合/交易/前端逻辑（只同步了事件目录一行文案）。

### ✅ 已落地：规则唤醒不再复述——prompt 收尾写「增量原则」+ 整份 100k 预算兜底（item 219，2026-11-25）

- 为什么做：真库 `run_prompt` 快照（agent 3）显示 `## 四、上次你留了什么` 段 run 1130 = 2450 字 / run 1131 = 2891 字，占整份 4544 / 4975 字的一半以上；agent 每轮把 memory 里已有的判断、持仓、盯的标的再写进聊天消息（`noop` 的 run 1062 仍发 456 字持仓/委托表格复述）。相邻两条 agent 消息文本相似度只有 0.01–0.09，**不是近重复**，平台侧按相似度吞消息已否决——重复是 agent 每轮重抄常驻状态，只能在 prompt 收尾约束。
- prompt 收尾 v2（静态段，所有 agent 同时生效）：`backend/app/agent/listener/prompt.py:67` `CLOSING_RULES` 加「**增量原则（开口前先判断）**」——只有新发现 / 新动作 / 状态变化 / 被证伪的判断才写消息；没有新东西就**不发消息**、直接 `wake_done outcome=noop`，禁止「核对完毕，持仓 0 只，委托全部终结」这类复述；真要写只写增量，已写过的判断/持仓/标的交代一句「不变」，不重排持仓/委托表。
- 整份预算兜底：`ARENA_PROMPT_MAX_CHARS`（默认 `100000`，`0` = 关闭），`build_prompt_sections` 末尾 `_trim_prompt_sections` 只在总长超预算时动手，顺序 memory（从最旧笔记折起，保留「还挂着的疑问」与「主线判断」）→ recent（最旧事件往前丢）→ tools（先丢「返回统一 `{fact, gap, evidence, as_of}`」说明段）。`who` / `situation` / `closing` 永不裁（会话号、当次授权、收尾契约运行必需）。被裁段正文写 `……（已按 100k 预算折叠更早的笔记 N 条）` / `……（已按 100k 预算折叠更早的事件 M 条）`，`PromptSection.truncated` 只标实际被裁的段，`section_spans` 照它上报。**原「memory 段 2400 字上限」按 owner 口径作废**（一轮正常 prompt 已 4.5–5k，2400 太紧）。
- 真机口径：run 1130 full 4544（memory 2450）→ run 1131 full 4975（memory 2891，+441），memory 每轮在涨但离 100k 很远。所以本片真正削掉的是「每轮抄一遍」的行为，预算只防爆；未超预算时 prompt 与改动前逐字节相同（有测试钉死）。
- 黄金快照：重写 `backend/tests/prompt_golden.json`。5 个 case **只有收尾段变化**（212 → 459 字，+247），其余各段逐字节一致（脚本断言截掉收尾段后前缀完全相同）。full 段总长：2291→2538 / 1123→1370 / 1219→1466 / 1430→1677 / 1462→1709；resume 同样 +247。
- 验证原文（本 worktree，`set -a; . D:/projects/ashare-arena/backend/.env; set +a` 后跑）：`pytest -q` → `3062 passed, 1 skipped, 16 warnings in 61.62s`；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → `[OK]`（原有序未变，只在顶部插入一段）。
- 新增测试 `backend/tests/test_prompt_memory_cap.py` 9 条：CLOSING_RULES 关键字（新东西 / 没有新东西就不发消息 / 只写增量 / 不要重抄，不抄整段文本）；未超预算时全段不裁、无「预算折叠」标记、memory 逐字节等于旧输出；默认 100k 触发时标记是「100k」；memory 折叠保留疑问与主线判断；recent 其次折叠；tools 最后裁且只标自己；who/situation/closing 永不裁（含 section_spans 复验）；`ARENA_PROMPT_MAX_CHARS=0` 关闭裁剪；非法值回落默认。
- 未做 / 风险：①100k 对单个 agent 日常轮次基本不会触发（memory 每轮约 +440 字），它是兜底不是瘦身手段；②段内上限仍是硬编码 5/10/3 条；③prompt 在 listener 侧拼，**不重装 listener 不生效**；④不碰 `daemon.py` / `acp/` / `runner.py`、交易 / 行情 / 前端，无迁移、无表结构变化。

### ✅ 已落地：prompt 上报不再 500——`ON CONFLICT` 撞的是唯一索引不是唯一约束（item 221 收尾·第二片，2026-11-25）

- 为什么做：上一片修掉 422 之后，真机 `POST /api/v1/agent/prompts` 每轮变 **500**——`run_prompt` 仍然一行不落。
- 根因（两种东西长得像但不是一回事）：迁移 `backend/alembic/versions/20261234_prompt01_run_prompt.py:77` 用 `op.create_index("uq_run_prompt_turn", ..., unique=True)` 建的是**唯一索引**，而 `backend/app/agent/infrastructure/prompt_repository.py:63` 用的是 `.on_conflict_do_nothing(constraint="uq_run_prompt_turn")`——`ON CONFLICT ON CONSTRAINT` 只认 `pg_constraint` 里的真约束，开发库 `pg_constraint` 只有 `pk_run_prompt`（`uq_run_prompt_turn` 在 `pg_indexes` 里），于是每次上报 `constraint "uq_run_prompt_turn" for table "run_prompt" does not exist`。修法：改 `index_elements=["agent_id", "session_id", "variant", "attempt"]`（按列推断，唯一索引/唯一约束两种形态都能用，不再依赖名字）。**不加迁移、不改表结构**。
- 为什么 3039 条测试没拦住：上一片的 `tests/test_prompt_report_contract.py` 把 `SqlPromptStore` 整个换成了假 store，那条「200 且落库」的契约用例**一次数据库都没碰**——CI 的 backend job 明明有 Postgres 服务，却永远绿。
- 补真库契约：新增 `tests/test_prompt_report_db.py` 2 条（不 monkeypatch 存储层，真 `session_scope()` + 真 `SqlPromptStore` + 真 `ReportPrompt` + 真 HTTP 路由）：①同一 `(agent_id, session_id, variant, attempt)` 连插两次 → `created=True` / `created=False` 且共用同一 id；②真路由两次上报都 200（第二次 `created=false`），库里只有一行。探针 `session_id` 用 `wake:probe-<uuid>` 并在 `finally` 删行，不污染统计。
- 同类写法体检（全仓）：`on_conflict_do_nothing` / `do_update` 只剩 `app/agent/infrastructure/sql_repository.py`（chat_message 两条部分唯一索引）、`app/marketdata/infrastructure/sync_repository.py`（kline_daily）、`app/notification/infrastructure/repository.py`（notification dedupe）、`app/trading/infrastructure/sql_repository.py`（account_equity_daily）——除最后一条用的是**真唯一约束**（`pg_constraint` 里确有 `uq_account_equity_daily_account_date`，`constraint=` 正确）外，其余本来就写的是 `index_elements`。**没有第二处不匹配**。
- 遗留（本次不动，等 owner 定）：`app/agent/infrastructure/models.py:416` 的 `UniqueConstraint(..., name="uq_run_prompt_turn")` 与实际库形态（唯一索引）不一致，`alembic check` 会报「remove_index + add_constraint」；要统一需另开一条迁移（`ALTER TABLE ... ADD CONSTRAINT ... UNIQUE USING INDEX ...`，重建同名索引与约束不能同时存在）。`alembic check` 另有 8 处历史漂移（`sector_flow_recon` 数值精度、`playbook/role.user_id` 类型、若干未建索引、`margin_north_daily_bak_20261124` 备份表），均与本片无关，未处理。
- 验证原文（本 worktree）：`pytest -q` → `3053 passed, 1 skipped, 16 warnings in 62.03s`；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。**回滚验证**：把 `prompt_repository.py` 恢复成 `constraint=` 后，新加的 2 条真库用例全红，报的正是真机那条 `constraint "uq_run_prompt_turn" for table "run_prompt" does not exist`；改回 `index_elements` 后全绿。
- 未做 / 风险：不改表结构、不加迁移、不碰交易/行情/前端。本 PR **不自行合并**（owner 要亲自验证真机一轮 `run_prompt` 落行）。

### ✅ 已落地：prompt 上报不再 422——两个 Pydantic 模型被粘在一起的收尾（item 221 收尾，2026-11-25）

- 为什么做：item 221 上线后 listener 每轮都打 `POST /api/v1/agent/prompts` → `422 Unprocessable Entity`（`WARNING app.agent.listener.daemon prompt 上报失败 run=1075 variant=full`），`run_prompt` 表**一行数据都没有**，后台 prompt 审计页必然空白。
- 根因（两处，同一刀切出来的）：`backend/app/agent/api/routes.py` 的 `PromptReportBody` 里混进了 `SelfTriggerBody` 的 `subject_id` / `payload` / `reason`——`subject_id` 是**必填**，而 listener 的 body（`build_prompt_report_base`）里没有它，校验必 422；即使校验放行，路由 `report_prompt` 走 `ReportPrompt(...).execute(agent_id=..., **body.model_dump())`，`ReportPrompt.execute` 不接收这三个参数，也会 `TypeError: unexpected keyword argument`。修法是把三行移回 `SelfTriggerBody`，`PromptReportBody` 只留 `docs/prompt-management.md` §6.2 定义的字段。
- 同类粘连排查（全仓 98 个 `BaseModel`）：①「同文件重复必填签名」只剩 `identity/api/user_routes.py` 的 `RegisterBody`/`LoginBody` 共用 `username`/`password`、`trading/api/capital_routes.py` 的 `OpenAccountBody`/`AmountBody`/`DepositBody` 共用 `amount`，都是合法同形；②「handler 没用到的 body 字段」只剩 `update_my_agent`（`exclude_unset=True` 全量透传 `UpdateAgentProfile.execute`，签名收得下）、`wake_done`（`WakeDoneBody.to_usage()` 消费）、`report_prompt`（已修）；③MCP 侧 `WakeContext` 构造与各 body 模型无缺字段。**没有第二个被切断的模型**。
- 可测性：把 listener 上报 body 的「与变体无关」半边提成模块级 `build_prompt_report_base(...)`（`backend/app/agent/listener/daemon.py`），`_report_prompts` 与契约测试共用同一份构造——手抄 body 正是上一版漏掉 422 的原因。
- 验证原文（本 worktree）：`pytest -q` → `3039 passed, 1 skipped, 15 warnings in 60.44s`（0 failed）；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。新增 `backend/tests/test_prompt_report_contract.py` 4 条：两个模型的字段集合钉死（`PromptReportBody` / `SelfTriggerBody` 各一份白名单）、listener 真实 body 打 `POST /api/v1/agent/prompts` 必须 200 且落一行、`POST /api/v1/events/self-trigger` 四字段透传、缺 `subject_id` 仍 422。**回滚验证**：把 `routes.py` 恢复成修复前，上述 4 条全红（422 / `'SelfTriggerBody' object has no attribute 'subject_id'`）；修复后全绿。
- 未做 / 风险：不动表结构、不动 listener 逻辑；`docs/prompt-management.md` §6.2 的契约本来就对，无需改。

### ✅ 已落地：数据健康两条反馈——龙虎榜按 18:00 判异常 + 修复能力透明化（item 225，2026-11-25）

- 为什么做：owner 两句话——「检查数据健康的问题，能不能修复」「lhb 龙虎榜数据发布的时间不确定，异常判断应该是 18 点后没有 lhb 算异常」。改前看板 8 条异常里，龙虎榜两条其实是「今天还没到发布时点」，噪音盖住了真问题；而「能不能修」也没有答案，页面只有一个修复按钮，修不了的行什么都不说。
- A 发布时点：`TableSpec.publish_after: time | None` + `LHB_PUBLISH_AFTER = time(18, 0)` / `LHB_TABLES = {lhb_record, lhb_stock_stat}`，`_trade_date_spec()` 统一构造，`waits_for_publish()` 只在「期望交易日 == 今天」时生效；状态加 `waiting`（`STATUS_SEVERITY` 归 `ok`，不进 anomalies）。口径：交易日 17:59 当日缺 → `waiting` 不报；18:01 缺 → `stale`；次日 10:00 前一交易日仍缺 → `stale`（不因跨过零点放行）；非交易日最近交易日有数据 → 不报。`lag_days` 照实显示（仍是 1），`margin_trade_daily` 的 `allowed_lag_days=1` 未动。**以后哪张表要加时点**：改 `_trade_date_spec()` 一处，页面与 SQL 都不按表名特判。
- B 三类修复能力：每条 anomaly 带 `repair={mode, action, reason}`——表级缺口（`REPAIR_BY_TABLE.kind` 非 `manual`/`none`）→ `auto`；孤儿账户（`capital_account` / `user_capital` / `principal`）、时点任务（09:20 / 09:25）、板块资金对拍 → `manual`；`wake_policy` 与没有采集入口的表 → `none`。`POST /admin/data-health/repair-all` 服务端重新体检，只跑 `auto` 的表，其余原样进 `skipped`（带 `anomaly` + `reason`）；一条能修的都没有时不触发采集。
- 孤儿账户受控动作 `POST /admin/data-health/orphan-accounts/{id}/archive`：只写 `capital_account.archived_at`，**永不删行**；`dry_run`（默认）回预览（现金 / 冻结 / 未平仓持仓 / 有效账户 before→after / 删除行数恒 0），`apply` 才写并落审计 `admin.data_health.orphan-archive`。四道守卫：已归档 / `principal` 还在（不是孤儿，会误伤真实账户）/ 有未平仓持仓 / 有非零冻结资金。
- 前端：`AdminDataHealthPage` 状态列 `waiting` 显示「等发布 · 18:00 后才有」并禁用该行修复按钮；异常行加「能自动修 / 需要你决定 / 只能知道」徽章（`reason` 在 tooltip）、`capital_account` 孤儿行给「归档该账户」（dry_run 预览 → 二次确认）；「修复全部」改走 repair-all，对话框里单列「需要你决定 · N」。
- 真实库只读复核（2026-11-25 17:00，同一份 DB；改前 = HEAD `544c3cd`，改后 = 本分支）：改前 8 条 anomalies、`summary {ok:22, warn:2, fail:0}`（其中 `lhb_record` / `lhb_stock_stat` 停在 11-24、落后 1 个交易日 → warn）；改后 6 条、`summary {ok:24, warn:0, fail:0}`，lhb 两张转 `waiting` 且 `publish_after=18:00`、`lag_days` 仍为 1。剩下 6 条＝2 条自助入账验证留下的孤儿 `capital_account`（#314 / #320，`principal_id=999151`）+ principal 无引用 + 3 条板块资金对拍，全部 `manual`，**没有归档任何真实数据**。
- 验证原文（本 worktree）：`pytest -q` → `3043 passed, 1 skipped, 16 warnings in 59.69s`；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；前端 `tsc -b` 无输出、`npm run lint` 0 处违规、`npm test` 165 pass / 0 fail、`npm run build` → `✓ built in 9.09s`。新增用例：`tests/test_admin_data_health.py` 的 §8（龙虎榜四个时间点 + 异常带 repair 建议）与 §9（孤儿归档 dry_run / apply / 三种拒绝），`tests/test_data_health_repair.py` 的 repair-all 两条（只跑 auto、全 manual 不采集）。
- 未做 / 风险：①`waiting` 计入 summary 的 `ok` 桶（页面用「等发布」区分），汇总口径不单列；②归档只写 `archived_at`，恢复要人工清该列，没有反向端点；③板块资金对拍仍是 `manual`，工具只给对拍明细不替人判断；④18:00 是代码常量（不是每环境可配），不同环境不该有不同答案。

### ✅ 已落地：/chat 两条——原始 CLI JSON 不再进气泡 + 向上滚动加载历史（item 223，2026-11-25）

- 为什么做：owner 在 /chat 看到一条 4000 字的 Claude Code hook JSON 撑破气泡，且历史只能在首屏那一条里看，更早的翻不到。
- 根因（到文件行号）：老 listener 的 stdout 兜底把整行事件当正文——`backend/app/agent/listener/daemon.py:1599-1602` 的 `plain = parseable_output(result.stdout)`（全空时仍取原文）+ `client.say(plain[:4000])`；`[:4000]` 把收尾的 `}` 切掉，而前端 `frontend/src/components/chat/message-bubble.tsx` 当时的判据要求 `trim` 后 `endsWith("}")`，于是原文直通 Markdown。源头已在 `4c5668a` 去掉（`parseable_output` 全空则走 `writer.error` 不物化）；库里历史脏数据只有 1 条（`chat_message` id=455，`batch_id=NULL`，length=4000）。本片补的是「以后再漏」与「老数据怎么渲染」。
- 落库侧：`backend/app/agent/application/content_guard.py` 新增 `fold_cli_event_text`（判据：整段每行都是一个 dict 且带 `type` + `subtype`/`hook_name`，或被 `[:4000]` 截断后仍能认出起始 `{"type":…`），折成「系统钩子 SessionStart:resume（原始事件已省略／已截断）」；`application/turns.py` 在物化 chat_message 前调用并 `logger.warning` 留痕，不删除、不静默。
- 渲染侧：新增 `frontend/src/lib/event-json.ts`（`parseCliEventJson` 认完整对象 / 被截断 / JSONL 批量；`summarizeLongToken` 把无空白且 ≥200 字的串折成「超长文本 · N 字」）；`message-bubble.tsx` 的 agent/user/system 三条分支统一走它，默认一行摘要、点击展开原文；`components/ui/markdown.tsx` 加 `overflow-wrap:anywhere`（正文与行内 code），任何内容都不再撑破容器。正常回复里贴的 JSON 代码块不误伤（判据要 `type` + `subtype`/`hook_name`）。
- 分页接口：`GET /api/v1/chat/messages` 增加 `before_id`，信封改 `{items,count,has_more}`（对齐 `/rooms/{room_id}/messages`），`limit` 默认 30、上限 50；`after_id` 与 `before_id` 同传 422 `invalid_argument`；`ListMessages` 多取一条判 `has_more`。listener 交接摘要的 `MAX_HANDOFF_TURNS` 与 `ArenaClient.chat_messages` 的 clamp 一并从 200 收到 50——否则配置调大就会撞 400、静默拿空。
- 前端：`frontend/src/lib/chat-history.ts`（`mergeChatHistory` 按 id 去重且 live 优先、`shouldLoadOlder` 距顶 160px、`OLDER_PAGE_SIZE=30`、`INITIAL_PAGE_SIZE=50`）；`useAgentChat` 增加 `loadOlder` / `hasOlder` / `loadingOlder` / `olderError`；`agent-chat.tsx` 加载前记 `scrollHeight`、插入后按差值补 `scrollTop` 保持视口，自动滚底改按「最新一条 id」而非 `items.length`（否则翻页在前插消息会跳到底），顶部给加载中 / 没有更早 / 失败重试（失败后不自动重试，避免死循环）。首次进入从 200 条改为服务端上限 50 条。
- 验证原文（本 worktree）：`pytest -q` → `3028 passed, 1 skipped, 15 warnings in 66.35s`；`ruff check app tests` → `All checks passed!`；`npx tsc -b` 无输出（通过）；`npm run lint` → 时间出口 0 处违规、UI 标准 51 个图标按钮 0 处违规；`npm test -- --run` → `pass 143, fail 0`；`npm run build` → `✓ built in 10.65s`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。新增测试：`backend/tests/test_content_guard.py`（CLI 事件折叠正反例、截断、JSONL、正常 JSON 不误伤、物化路径）、`backend/tests/test_chat_watchlist.py`（`before_id` 首页/末页/空页、游标互斥、limit 上限）、`frontend/src/lib/event-json.test.ts`（6 条）、`frontend/src/lib/chat-history.test.ts`（8 条）。
- 未做 / 风险：①滚动保位只有纯函数单测，DOM 行为靠浏览器手验（仓库未装 jsdom）；②`/chat/stream` 的 limit 仍是 200（SSE 全量回放场景，未动）；③历史那条脏数据没删也没回填，靠渲染层折叠，原文仍可展开查证。
> 按写入顺序排列，非严格时间序。

### ✅ 已落地：自动唤醒轮的 token 记账不再被 5 万估算顶替（item 224，2026-11-25）

- 为什么做：owner 实测两条自动唤醒轮（`run_record.id=1024` agent 4 codex / `id=1029` agent 3 claude，都是 `origin=scheduler`）跑完是 `token_measured=false` + `token_billed=50000` + 四个计数全 0 + `usage_source='unmeasured'`，但**同一轮的 SSE 里明明有 `usage` 事件**（`turn-run-1029` 两条、`turn-run-1024` 一条，`measured:true` / `source:"acp"`）。人工对话轮正常。listener 日志也证明 listener 侧拿对了：`turn.tokens session=wake:1645 cli=claude measured=True total=1345038`、`wake:1642 cli=codex measured=True total=2649987`——**真值在服务端被丢弃**。
- 根因（一条链）：自动唤醒轮 agent 会在轮内自己调 MCP `wake_done`（`backend/app/agent/api/mcp_server.py` 的 `wake_done`，只发 `session_id/outcome/summary`，**没有 token 数**）→ `WakeDoneBody.to_usage()` 四个计数全 `None` → `TokenUsage.unmeasured("unmeasured")` → `close_run` 落 `token_measured=false` + `token_billed=DEFAULT_UNMEASURED_RUN_TOKENS=50000`。listener 进程退出时 `client.done(..., usage=usage.wire())` 带着实测用量再回调，命中 `CompleteWake` 的 `run.state != RUNNING` 幂等分支直接 return（`backend/app/shared/events/application/wake.py`），真实用量被丢掉。真机佐证：`turn-run-1029` 的 `ended_at=08:04:24.563` **早于**该轮 text/usage/done 事件（08:04:27–08:04:31）。人工轮 agent 不调 `wake_done`，由 listener 一次收尾，所以从来没出问题——差别只在「谁先关账」。
- 修法（服务端补写，不是让 `wake_done` 别关账）：`SqlEventStore.close_run` 命中终态守卫（`rowcount==0`）时转新方法 `backfill_run_usage`——只改 `token_*` / `usage_source`，`state/outcome/ended_at` 保持第一次的值；只接受 `usage.measured=True` 且 `WHERE token_measured=false`（重投不累加，先到的实测快照为准，未计量回调不许把实测值覆盖回估算）。`CompleteWake` 的幂等分支负责调它，回执新增 `usage_backfilled`。为什么不让 `wake_done` 只标记 outcome 等 listener 关账：listener 进程卡死/崩掉时 run 会一直 `running`，`ReapTimeouts` 会把 agent 已经报过 `acted` 的轮记成 `timeout`，并把真实用量彻底丢掉——补写更小也更符合「at-least-once 迟到回调」的既有契约。
- 两种 transport 的口径（listener 侧早已归一，本片只钉契约）：ACP 的 `usage_update` 是**累计快照**（`TokenUsage.grown` 逐项取大，不累加；`session/prompt` 响应里的分项再 `grown` 一次，claude-agent-acp 0.110.1 的 `usage_update` 通知只带上下文窗口与 cost）；CLI 的 `result` usage 走 `StreamParser` 的「同调用内取大、跨调用相加」。未计量时只带 `usage_source`，绝不写 0 也不写 5 万当真实值。
- 契约同步：`docs/agent-wake-flow.md` §1.8 表格加「终态 run 的 token 账允许且只允许补写一次」一行 + 新增 §1.8.1 说明两条上报路径的时序；`EventStorePort.backfill_run_usage` 进 port 文档；4 个 fake store（`tests/test_event_hub.py` / `test_run_liveness.py` / `test_task_timeouts.py` / `test_wake_timeout_retry.py`）补齐方法；MCP `wake_done` 工具描述写明「token 用量不在这里报，别自己编数」。**未改表结构**（列已够用）、**未改历史数据**（不回填）。
- 验证（本 worktree 原文）：`pytest -q` → `3019 passed, 1 skipped, 15 warnings in 70.66s`；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。新增 4 条：`test_scheduler_agent_wake_done_then_listener_usage_backfills_tokens`（scheduler 轮两条路径先后收尾 → `token_measured=true` / `token_billed=1345038` / state 与 ended_at 不变）、`test_late_unmeasured_callback_never_overwrites_measured_usage`、`test_repeated_measured_snapshots_are_not_summed`（真库 `test_token_budget_db.py`）、`test_usage_update_snapshots_are_maxed_not_summed`（ACP 快照取大口径，`test_acp_transport.py`）。
- 真机：合入 develop 后给 agent 排一次自动唤醒，`run_record.token_*` 与 `usage` 事件数值对照见 PR 正文。
- 未做 / 风险：①`token_billed` 对已在生产库里的自动轮历史行仍是 5 万估算（不回填，owner 未要求）；②同一 run 若两条**不同**的实测快照先后到达，先到的为准（不取大）——listener 侧已按轮归一，正常情况下不会发生；③`total_cost_usd` 来自 ACP 的 `usage_update.cost`（claude 有、codex 无），与 token 计数**同源不同字段**，本片未动。

### ✅ 已落地：prompt 只读审计 P0——每轮快照上报 + 后台按轮查看（item 221，2026-11-25）

- 为什么做：owner 想确认 agent 那轮到底收到什么，只能登机器翻 `.arena-runs/.../prompt.md`；本片把「实际组装的 prompt」按轮落库，并给管理后台只读查询。设计见 `docs/prompt-management.md` §5–§9。
- 数据：新表 `run_prompt`（迁移 `20261234_prompt01_run_prompt`，down_revision `20261233_runfail01`），唯一键 `(agent_id, session_id, variant, attempt)`；正文、sha256、字符数、分段区间、会话事实（复用判定/轮换原因/prefix/turns/tokens）都留档；正文上限 65536 字符，超限截断。
- 上报：`POST /api/v1/agent/prompts`（agent key，`require_agent`）幂等写入，重复上报 200 + `created=false`；服务端重算哈希、擦洗 `ARENA_*KEY` / `sk-*` / `X-ZT-Key`，不信任客户端长度；分段区间非法时丢分段保正文并回 `sections_ok=false`。listener 在拼好 prompt、spawn CLI 之前上报，3s 超时、失败重试 1 次、仍失败只 `logger.warning`，不阻断交易；`attempt>0` 带重试序号，full/resume 分别上报。新增能力位 `prompt_audit`（listener 0.7.0），老 listener 不上报时读侧显示「本轮无 prompt 记录」。
- 分段：`build_prompt` 拆成 `build_prompt_sections` / `build_resume_sections` + `render()`，`PromptSection{key,title,source,text}`；轮换轮的 handoff 由 daemon 追加。**拼出的字符串与改造前逐字节一致**：`backend/tests/prompt_golden.json` 存 5 个场景的原文与 sha256，`render(sections) == build_prompt(...)` 全等。为保 handoff 前原有的 4 个换行，daemon 仍先 render 再拼摘要，分段用 `section_spans()` 按 `content.find` 重新定位。
- 读侧：`GET /api/v1/admin/agents/{id}/prompts`（列表不含正文）、`/admin/prompts/{id}`（详情，写 `admin.prompt.read` 审计）、`/admin/prompts/diff?left=&right=`（文本 diff + 按段 key 对齐 same/changed/missing）、`/admin/agents/{id}/prompt-sessions`（每轮 + 有无快照 + reuse/new_session + `/new` `/resume` 审计）。权限点 `agent:prompt:read` 授予 super_admin / analyst，operator 无权限 403；只读，无写接口。
- 契约同步（任务目录外但门禁要求）：`shared/audit/actions.py` 加 `admin.prompt.read` 标签；`tests/test_migrations.py` 单头、`tests/test_schema.py` 表清单各补一项。**未改 frontend**：审计 `subject_type` 暂用已登记的 `agent`（`detail.prompt_id`），待前端补 `prompt` 枚举后可切回。
- 迁移验证（未碰共享库）：共享账号无 CREATEDB 权限，故在同库建一次性 schema `item221_tmp` + 桩 `admin_role`，`alembic stamp 20261233_runfail01` → `upgrade head` → 校验 24 列 / 5 索引 → `downgrade 20261233_runfail01` → drop schema；`AFTER_DOWNGRADE_TABLE 0`，公共表数据未动。
- 验证原文（本 worktree）：`pytest -q` → `3015 passed, 1 skipped, 15 warnings in 58.36s`；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。新增 `backend/tests/test_agent_prompt_audit.py` 15 条：幂等、失败不阻断、黄金逐字节、四端点权限 403、擦洗/截断/非法分段、diff 对齐。
- 未做 / 风险：①正文上限 65536 是拍的值，P0 上线后需看分布；②`fallback` 回写要等 P1.5 transport 回调，当前 `used` 只是「listener 选择执行的变体」；③老 listener 无记录是正常态，前端需按 `listener.can_report_prompts` / `prompt.reported` 展示；④prompt 正文含持仓与笔记，仅 `agent:prompt:read` 可见，日志只记长度与哈希。

### ✅ 已落地：admin 后台 Prompt 审计只读页（item 222，2026-11-25）

- 为什么做：`prompt-management.md` §8–§10 定了「每轮 prompt 落库 + 分段上报」，但没有页面能看——出问题时只能翻库。本片把审计面补上，**只读，不改后端**（写侧 item 221 已先行合入）。
- 落点：按设计文档不新建页面壳，`AdminAgentsPage` 详情新增 `Prompt` tab（`frontend/src/pages/admin/AdminPromptTab.tsx`），列表 → 详情 → 两轮 diff 三层。API 客户端在 `admin-api.ts` 新增 `listAdminAgentPrompts` / `getAdminPrompt` / `getAdminPromptDiff`；纯逻辑（过滤参数、分段切块、diff 选择与结论、空态文案、变体徽章）抽到 `lib/prompt-audit.ts`，用 Node 原生 `node:test` 钉住，不依赖 DOM。
- 契约对齐（以 221 实际代码为准，与设计文档 §9.2 有三处出入）：①列表项给 `section_count` / `has_sections`，**不返回分段区间**，区间与每段 `text` 只在详情里拿；②详情用 `sections_reported` 区分「没报分段」与「分段被丢」，段区间字段是 `start` / `end`；③列表顶层有 `listener{version,capabilities,can_report_prompts}`，空态据此区分「老 listener 未上报」与「有上报能力但这轮没快照（可能上报失败）」；④`origin` 后端按**整串** `==` 匹配，页面因此用输入框 + 候选（`rule` / `human:room` / `scheduler` / `system`），固定按钮会把 `rule:limit_up` 静默筛空。
- 长文本：正文按 `sections` 切块，**一块一个 DOM 节点**（没有分段时按空行聚合、单块 ≤2000 字），首屏 5 块 + 「展开其余 N 段」；diff 首屏 400 行。分段区间必须有序、不重叠、落在正文内，任何一条不满足就整份退化成段落切块（徽章写「分段区间不可用」）——宁可少高亮，不能错位高亮。
- 三态与权限：权限点 `agent:prompt:read`（`*` 直通），tab 与请求都先看权限，无权限给说明卡而不是 403 白屏；`truncated` 时加「正文已截断」；正文为空时写「正文为空」。
- 文档：`docs/admin-console.md` §3.2 补 Prompt 审计行与五条口径；`docs/api-reference.md` 补 3 个只读端点与列表顶层 `listener` 字段。
- 验证原文：`cd frontend && npm run typecheck`（`tsc -b`）→ 0 error；`npm run lint` → 「时间出口 lint：0 处违规」「UI 标准 lint：52 个图标按钮 / 0 处违规」；`npm test -- --run` → **150 passed / 0 failed**（新增 `lib/prompt-audit.test.ts` 20 条）；`npm run build` → `✓ built in 8.68s`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- 未做 / 风险：①「是否有 thinking / 工具调用」列**没做**——221 的列表/详情契约里没有这两个字段（要 turn 事件流，得后端补），列删掉而不是拿 `—` 糊过去；②会话时间线接口（`/prompt-sessions`）本片未接，详情页只用行上的会话事实；③`fallback` 回写要等 P1.5，徽章文案写「选中的变体」而非「实际发送」；④分段 diff 只有段 key 与字数变化，没有段标题（后端不解析），页面不替它编中文名。

### ✅ 已落地：自动唤醒轮次也能看到思考 / 工具调用流（item 219，2026-11-25）

- 为什么做：规则唤醒（`origin=rule`，没有用户消息）在 /chat 里只看到最后那条消息，看不到该轮的工具调用与（若数据源提供）思考。
- 根因（比「前端没订阅」更深一层）：平台**根本没给规则唤醒分配 batch_id**。`shared/events` 全域只把 batch 写进 `human.directive` 的载荷（`turn-{client_message_id}`），规则唤醒的 `event_payload` 里没有；listener `daemon.py` 只在 `batch_id` 非空时建 `TurnWriter`，其余回调一律 `if writer is not None` 才发事件 → 思考 / `tool_call` / `tool_result` / 正文 delta 全被丢弃，直接走老链路写一条最终消息。所以单改前端派生不可能看到流。
- 做法（服务端）：`POST /wakes/claim` 回执新增**顶层** `batch_id`——载荷里已有（人工指令）就沿用，否则 `turn-run-{run_id}`（新增 `app/shared/events/domain/turn_batch.py`：`wake_turn_batch` / `turn_batch_for_wake`）。**不写进 `event_payload`**：payload 会原样进 prompt 的「事件内容」，塞进去会污染 prompt。listener 侧 `turn_batch_of(item)` 保持载荷优先、顶层兜底，人工指令语义不变。幂等靠 `run.id` 唯一（重投同一 run 复用同一 batch）+ 事件 `source_event_id` 唯一索引 `uq_conversation_event_source`。
- 做法（「还在跑」的服务端依据）：新增 `GET /api/v1/chat/active-turn`（agent 凭证，只读自己的）：`{batch_id, session_id, origin, started_at}` ← `run_record.state=running` 的最新一条 + 唤醒载荷，`batch_id` 与 claim 同源。没有在跑的轮次回 `batch_id=null`。`RunState` 只有 `running/ok/failed/timeout`，没有 queued，所以不存在「排队中也算在跑」的歧义。
- 做法（前端）：`deriveChatTurns(turns, items, agentId, activeTurnBatchId)` 新增第 4 参；用户轮 batch 优先，没有用户轮时用 active-turn 的 batch。`useActiveTurn` 3s 轮询、事件流 `done/error` 与 `cancel` 成功时主动 invalidate，跑完立刻退订 → 历史轮次不重放、进页面不重拉旧流。渲染仍走 `AgentChat` + `message-block` 的同一条路径，没有为 rule 轮次另做一套。
- codex 的思考是数据源缺，不是前端缺：真库 `agent_conversation_events` 里 agent 3（claude ACP）每个 batch 都有 `thinking`（turn-cb7b211f：thinking×16 / text×19 / tool_call×9 / tool_result×9），agent 4（codex ACP）三个 batch（turn-f3e4f739 / turn-fd09d8b6 / turn-fe99e571）**都没有 thinking**；`acp/transport.py` 的 `map_update` 对 `agent_thought_chunk` 有明确映射（claude 能出即证明映射可用），而 `@agentclientprotocol/codex-acp@2.11.0` 的 dist 里 `agent_thought_chunk` 只出现在 schema / guard / 排除列表，没有发出的路径。**不做前端假思考气泡**，记为已知缺口（数据源）。
- prompt 不变：`app/agent/listener/prompt.py` 中 `batch_id` 命中 0 处，`WakeContext` 逐字段取名、不整包透传回执；两轮规则唤醒的 `~/.arena-runs/agent-4/agent-4/runs/wake-1554|1555/prompt.md` 差集只有 `触发事件 / 会话号 / 事件内容` 三项，`batch_id` 命中 0 行；同一 item 加上 `batch_id` 顶层字段后 `build_prompt` 输出逐字节相同（1410B，`prompt identical: True`）。
- 验证：后端 `pytest -q` → **2967 passed, 1 skipped**（新增 `tests/test_active_turn.py` 5 条：`turn-run-{id}` 生成、载荷优先、`batch_id` 缺失、`GetActiveTurn` running / None）；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error 0 warning。前端 `tsc -b` 干净、`npm run lint` 0 违规、`npm test -- --run` **130 passed / 0 failed**（`chat-turns.test.ts` 新增 4 条）、`npm run build` 成功。
- 文档：`docs/api-reference.md` 补 `GET /chat/active-turn` 与 `/wakes/claim` 的 `batch_id`；`docs/chat-ui.md` §7 加「自动唤醒轮」一行。
- 未做：codex 侧的 reasoning 要等 adapter 发 `agent_thought_chunk`（`item/reasoning/*Delta` 已有，但 2.11 未映射成 ACP 更新）；规则唤醒的「noop 轮要不要发 chat 消息」另议（本片不碰）。


### ✅ 已落地：ACP 会话动态轮换——按累计吞吐自动换新 + agent 主动请求，轮次边界执行并带交接摘要（item 203，2026-11-25）

- 为什么做：item 200 已经把「累计吞吐（含缓存输入）」和 `ra`/`rr` 两个轮换标记写进会话记录，但没有任何地方读它们——一个 agent 的 ACP 会话可以无限续用，`session/load` 越拖越慢、上下文越滚越长，而 agent 自己也没法说「这轮之后换个新会话」。本片把判据、执行、交接摘要和 agent 入口补齐。
- 判据（owner 定死，未改）：`c`（`total_tokens`，`input + cache_read + output` 逐轮累加）`>= ARENA_ACP_ROTATE_TOKENS`，默认 **200,000,000**，`0`＝关闭自动轮换。**这是保险丝不是日常策略**——30~100M 都算小对话，不按 context 窗口做文章。优先级：**agent 主动请求（`ra > 0`）> 阈值**。纯函数 `rotate_verdict(record, *, threshold, now)`（`backend/app/agent/listener/acp/session_reuse.py`）返回空串＝继续复用，否则返回给人看的原因（`agent 请求：<rr>` / `累计 2.1e8 ≥ 阈值 2.0e8`）；**脏记录不轮换**（`now` 非有限/≤0、`t`/`ra` 非有限、`ra<0`、`ra>now+60`、`n`/`c` 为负）只落一行 warning——轮换是省上下文，不能因为一条坏记录把会话切掉。
- 执行（`backend/app/agent/listener/daemon.py`）：判断点就在每轮 `active.run()` **之前**的复用闸，`reuse_verdict` 放行后先问 `rotate_verdict`；命中时 `archive_rotated_session()` 把旧记录归档进 `acp:<cli>:history`（**复用 item 202 的 `upsert_history`**：上限 10、同 session_id 去重，不另写一套）→ 清 `acp:<cli>` → 写一条 progress `会话轮换：<原因>` → 按新开会话走（`resume_session_id=""`、全量 `build_prompt`）。**硬约束未变**：只在这一处判断，本轮所有会话操作都在 `run_acp_streaming` 返回之后才落库，**不取消/不打断进行中的轮次**。归档失败不拦轮换（留一条超大旧会话比丢历史更糟），只 warning。
- 交接摘要（纯函数 `build_handoff_summary`，参数 `limit`/`char_limit`）：新会话第一轮的全量 prompt 末尾追加一段——为什么换、上一会话跑了多少轮/累计多少 tokens/结束原因，再加最近 K 条对话（`ARENA_ACP_HANDOFF_TURNS`，默认 **8**，0＝不带；超过服务端上限 200 按 200 截断；单条截到 500 字；只留 `user`/`agent` 两种角色）。数据从**服务端 REST** `GET /api/v1/chat/messages` 取（listener 新增 `ArenaClient.chat_messages`），不读本地 sqlite/文件；触发本轮的那条用户消息按 `event_payload.message_id` 过滤掉（它还没被处理，不该在「上一会话」里出现两遍）。摘要取不到就只带前三行，不阻断轮次。
- agent 入口：MCP 新增 `session_rotate(reason="")`（第 86 个工具，唤醒类）→ `POST /api/v1/agent/session/rotate`（agent key 鉴权，`AgentIdentityDep`）→ `RequestSessionRotate`（`agent/application/acp_sessions.py`）只把 `ra`/`rr` 写进 `acp:<cli>` 记录，**不清理会话、不投事件、不打断当前轮**；非 ACP 传输 / 复用已关 / 没有记录时返回 `{applied:false, reason}`（对 agent 不是错误，别重试），落审计 `chat.session_rotate`。记录写坏的保护：`rr` 截 24 字符、整条压缩 JSON 超 200 字符先丢 `rr` 再超就拒绝写入。
- 顺手修的一条边界：`SetCliSession` 的「ACP 记录写回时归档历史」分支原来对 `acp:<cli>:history` 也成立，会凭空多写一个 `acp:<cli>:history:history` 空键；加 `not cli.endswith(":history")` 守卫。
- 可观测：`GET /api/v1/agent/chat/acp-reuse` 的 `fact.current` 给当前会话快照（`session_id` / `turns` / `context_tokens` / `total_tokens` / `rotate_requested` / `rotate_requested_at` / `rotate_reason` / `ended_at` / `stop_reason`，`null`＝当前没有可复用会话）。没动 `/my/agents`（该目录在任务禁改范围内，`current` 与开关同接口返回，前端要展示直接读这个字段）。
- 两处注册表补齐（任务目录外，属契约同步）：`backend/app/agent/domain/tool_capabilities.py` 把 `session_rotate` 归 `strategy.write` 并加入 `ALWAYS_VISIBLE_TOOLS`（会话生命线，任何角色都该能轮换自己的上下文）；`backend/app/shared/audit/actions.py` 加 `chat.session_rotate` 中文标签。不同步这两处 `test_role_gate` / `test_labels_inventory` 会红。
- 验证（本 worktree 原文）：`pytest -q` → `2994 passed, 2 skipped, 15 warnings in 64.63s`（2 条 skip 与本片无关：停牌样本、Windows ACL 的 POSIX mode）；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`python -m scripts.check_changelog_monotonic` → `[OK] 原有段落一字不差，顺序变化干净`；`alembic heads` → `20261233_runfail01 (head)` 单头（**本片无迁移**，`ra`/`rr` 复用既有 `cli_sessions` 字段位置）。新增 `backend/tests/test_acp_session_rotation.py` 30 条：阈值/环境变量/格式化/脏记录等纯函数八类、交接摘要（角色过滤/last K/500 字截断/无消息）、daemon 四类（agent 请求→归档+清键+progress+摘要+新记录从零；阈值命中；阈值 0 继续复用；脏记录不轮换）、服务端（applied 与四种 applied=false、`current` 快照、`:history` 不嵌套）。改了 3 处既有测试：`test_acp_session_reuse.py` 的复用用例不再种 `ra`/`rr`（那两条断言是 item 203 之前的占位语义，现由轮换用例覆盖）、`test_listener.py` 的 `FakeTurnClient` 补 `chat_messages`、`test_mcp_tools_inventory.py` 总数 85→86 并登记新工具的 REST 端点。
- 未做 / 风险：①**阈值只有 env 单源**（`ARENA_ACP_ROTATE_TOKENS` 只能在本机 listener 上配），服务端没有独立配置项——owner 没要求管理员页可调，且加配置要动 `app/core/config.py`（任务范围外），先留 env；②可观测只到 `acp-reuse.current`，前端未展示（本片不做前端）；③轮换后第一轮的交接摘要会占用新会话上下文（约 8 条对话，单条 ≤500 字），如果 owner 觉得重就把 `ARENA_ACP_HANDOFF_TURNS` 调小；④`session_rotate` 在非 ACP 传输上返回 `applied=false` 而不是隐藏工具（能力过滤按角色，不按传输），描述里已写明。


### ✅ 已落地：listener 在 Windows 上静默运行（隐藏计划任务 + 无控制台子进程，2026-11-25）

- 为什么做（owner 原话）：「经常弹出 cmd 窗口」。根因两层：① `schtasks /Create /TR 'cmd.exe /c run.cmd'` 注册的登录任务常驻一个**可见** `cmd.exe`（user32 枚举到 `PseudoConsoleWindow`）；② listener 每轮拉起 CLI / ACP adapter / `taskkill` 都没抑制控制台分配，唤醒一次闪一次。仓库里 `CREATE_NO_WINDOW|creationflags|startupinfo|SW_HIDE` 在 listener 下零命中。
- 注册：`installer.py` 改为 `schtasks /Create /TN <task> /XML task.xml /F`。`task.xml` 保持 `InteractiveToken` + `LeastPrivilege`（原 `/RL LIMITED`）、`LogonTrigger`（原 `/SC ONLOGON`）、`IgnoreNew`，加 `<Hidden>true</Hidden>`，Action 改为 `wscript.exe //B //Nologo launch.vbs`；`launch.vbs` 以 `SW_HIDE` 拉起 `cmd.exe /c run.cmd` 并等待结束、回传退出码（`WScript.Quit rc`），所以任务仍算 Running、失败重启语义不变，`run.cmd` 的 `>> listener.log 2>&1` 照常。分发包 PS1 同构（`Write-LauncherScript` + `-Hidden`）。
  - 实测否定了一个看似够用的方案：只加 `<Hidden>true</Hidden>`（cmd 直启）任务拉起的 cmd 仍有可见窗口；`schtasks` 命令行也没有隐藏开关。
  - 踩坑：`rc = sh.Run "..."` 是非法 VBScript（必须 `sh.Run(...)`，否则 cscript 报 `(5, 13) 语句未结束`）；VBS/XML 必须 UTF-16 带 BOM。
- 停止/卸载：`schtasks /End` 只结束 wscript，run.cmd 的守护循环（item 204）与 python 会残留、5 秒后还把 python 拉回来。`_find_listener_processes` 扩为同时匹配 python（workdir）、`cmd.exe`（run.cmd 路径）、`wscript.exe`（launch.vbs 路径），`taskkill /F /T` 整树杀；真机验证停止前后 3 个进程 → 0。
- 子进程：新增 `backend/app/agent/listener/windowless.py` 的 `no_window_kwargs()`（仅 nt → `creationflags=CREATE_NO_WINDOW`，其它平台空），接入 `runner.py`（`run_cli` / `run_cli_streaming` / `_kill_tree` 的 taskkill）、`acp/transport.py`（ACP spawn）、`acp/detect.py`（`--version` 探测）、`win_console.py`（`run_win`）。`CREATE_NO_WINDOW` 只影响控制台窗口，不影响管道，ACP/CLI 传输语义不变。
- 验证（本 worktree 原文）：新增 `backend/tests/test_listener_windowless.py`（8 条：平台映射 + 每个转发点 monkeypatch 捕获 kwargs）；`test_listener_installer.py` 新增 3 条并改 1 条断言（XML 含 Hidden/触发器/权限、两个文件 UTF-16、VBS 用 `sh.Run(...)`、卸载/回滚不留垫片）。`pytest tests -q -k "listener or install or transport"` → **289 passed, 1 skipped**；`ruff check app tests` → All checks passed；`python scripts/check_docs.py` → 0 error 0 warning。
- 真机验收（agent-id 97，未碰 agent-3/-4/Watchdog）：`Export-ScheduledTask` 见 `<Hidden>true</Hidden>`、`wscript.exe` + `//B //Nologo ...\launch.vbs`；`schtasks /Run` 后 State=Running，任务进程树 `wscript 48508 → cmd 26772`，`EnumWindows` 可见窗口为空；对照组 `ArenaAgentListener-3` 的 `cmd.exe (6600)` 能枚举到 `PseudoConsoleWindow`（检测有效）。随后 `uninstall --agent-id 97` 卸载，任务与脚本清零，agent-3/-4 仍 Running。
- 未做：`ArenaListenerWatchdog` 由仓库外脚本注册，本片未改（其若仍用 cmd 直启会继续有窗口，需 owner 侧同一套 XML/VBS 重注册）；Windows 上若用 `pythonw.exe` 包装则不在本片范围。
- 文档：`docs/agent-listener.md` 新增 §19「Windows 静默运行」，§13.4 产物表补 `launch.vbs` / `task.xml`。

### ✅ 已落地：补齐事件存储的两条真缺口——终态守卫 + 失败原因落库（item 215，2026-11-25）

- 为什么做：S5 conformance（`backend/tests/test_event_store_conformance.py`，item 193 那片）加断言时发现两条存储层语义**只是写着**、实现没跟上，当时只加测试、用 `@pytest.mark.xfail(strict=True)` 钉住（见本文件下方 S5 条目）。`strict=True` 的意义就是修好后报 XPASS，这一片把它兑现掉，断言原样保留、标记摘掉。
- 缺口 1（终态守卫）：`SqlEventStore.close_run`（`backend/app/shared/events/infrastructure/sql_store.py`）原来是 `UPDATE ... WHERE id = ?`，无条件覆盖 `state`——已 `ok` 的 run 再被 `close_run(state="running")` 会真的回到 running 并重置 `ended_at`，迟到/重复的收尾回调能改写已结束的账。改法：`WHERE(..., RunRecordRow.state == RunState.RUNNING.value)`，命中 0 行即**幂等空操作**（不抛、不改 state、不重置 ended_at）。选「忽略」而不是「抛异常」：at-least-once 下迟到回调是正常现象（重投、`ReapTimeouts` 与 listener 回调撞车），拒绝会让正常链路冒出假失败。没加 DB 约束——`close_run` 是全仓唯一写 `run_record.state` 的地方（3 个调用点全在 `wake.py`），守卫放在语句里比放约束里好排错。
- 缺口 2（失败原因）：`FailWake.execute(reason=...)` 收了 `reason` 却没用，`close_run(outcome=None)`，三张表都没地方放失败原因。改法：新列 `run_record.failure_reason`（TEXT，可空，迁移 `20261233_runfail01`，`down_revision` 直接写当时 head `20261232_limitqueue01`，`alembic heads` 复核单头）+ `EventStorePort.close_run` 加可选参数 `failure_reason`；`FailWake` 传 `reason or None`，`ReapTimeouts` 顺手把 `describe_stale(item)`（类型 / 实际时长 / 上限档 / 来源）落进同一列。**没复用 `outcome`**：那是 acted/noop/blocked/partial 枚举、被结果统计复用，塞自由文本会把「结果分布」搞脏。空串转 NULL：不把「没给原因」和「原因为空」写成一样。
- `FailWake` 仍然**没有生产调用点，且这是有意的**：listener 的失败分支统一 `wake.done(outcome="blocked")`（`backend/app/agent/listener/daemon.py` 的 `result.ok and not failed_output` 三目），服务端拿不到「这一轮失败了」这个事实；系统侧卡死由 `ReapTimeouts` 按心跳活性判。真接上要先在 listener 侧区分退出码并新增一次上报（另一片）。生造一条「随时会失败」的服务端路径只会制造假失败，故只修落库语义，判断理由写进 `FailWake` docstring 与 `docs/agent-wake-flow.md` §1.8。
- 改到的测试（都是**跟着 port 走**，没有删断言）：conformance 两条摘掉 xfail；4 个测试替身（`test_event_hub.py` / `test_run_liveness.py` / `test_wake_timeout_retry.py` / `test_task_timeouts.py`）的 `close_run` 补上 `failure_reason` 并落进记录，前三个同 `SqlEventStore` 一样加了终态守卫（替身不照 port 走就是在给旧宽松行为续命）；2 处手写 sqlite `CREATE TABLE run_record`（`test_wake_replay_loop.py` / `test_held_session_access.py`）补列；`test_migrations.py::test_single_head` 的期望 head 从 `20261232_limitqueue01` 改成 `20261233_runfail01`（这条断言的本意是「只有一个头」，字面量必须随迁移走）。新增断言：`test_task_timeouts.py` 校验超时收尾把 `describe_stale` 判据落成原因，`test_wake_timeout_retry.py` 校验 `FailWake(reason=...)` 事后可查。
- 前后对比（同一台机器、同一份测试）：修复前 `pytest tests/test_event_store_conformance.py -q --runxfail -k "terminal_run_cannot_return_to_running or failure_reason_is_retained"` → `2 failed`（`assert 'running' == 'ok'` / `assert None == 'CLI 退出码 3：上游 429'`）；修复后同文件 `-q` → `10 passed`。
- 验证：`pytest tests -q` → `2948 passed, 2 skipped`（2 条 skip 与本片无关：停牌样本、Windows ACL 的 POSIX mode；本机 `test_token_budget_admin_db.py` 这次也过了——worktree 缺 `.env`，补上主 checkout 的 `backend/.env` 后 PG 认证正常）；`ruff check app tests` 全绿；`python scripts/check_docs.py` 0 error 0 warning；共享库已 `alembic upgrade head`（`20261232_limitqueue01 -> 20261233_runfail01`），`alembic heads` 单头 `20261233_runfail01`。
- 未做 / 风险：listener 侧没改（不区分退出码，所以 `failure_reason` 目前只会由 `ReapTimeouts` 写入真实流量，`FailWake` 那条靠 conformance 与单测守住）；前端运行账页面还没展示 `failure_reason`（列已可读，先不动前端）。风险面：唯一可能依赖旧宽松行为的是「同一 run 被第二次 `close_run` 覆盖」——全仓只有 `CompleteWake` / `FailWake` / `ReapTimeouts` 三个调用点，`CompleteWake` 本来就有「只在 running 时收尾」的幂等分支，另两个是重投/收尸，都不会故意二次收尾。

### ✅ 已落地：listener 离线兜底——断连期间 turn 事件先落本地 outbox，重连后幂等补发（item 208，2026-11-25）

- 为什么做（owner 原话）：「能不能在 listener 中做消息队列。如果服务端断了，agent 还有消息没回复上来的，可以先存到队列中，等连上服务器后进行发送。」之前 `TurnWriter._send` 是 `except Exception: # noqa: BLE001 - 事件流写失败不该打断 CLI 执行`，只加一个失败计数——服务端重启/断网那几分钟，agent 已经把活干完（该下的单已经下了），但 `thinking`/`tool_call`/`tool_result`/`delta`/`done`/`error` **全部静默丢失**，平台侧那一轮永远停在「思考中」，日志里只有一条 warning。
- 实现（`backend/app/agent/listener/outbox.py`，新增）：`Outbox`（sqlite3，`<workdir>/outbox.db`，表 `outbox` + 唯一索引 `(batch_id, source_event_id)` + `outbox_meta` 丢弃记账；**懒连接**，从没断连过的进程不留空库）+ `OutboxFlusher`（后台协程，挂在心跳旁，`asyncio.create_task(..., name="listener-outbox")`，每 2s 补发一轮）。
- 写入路径：在线直连不写 outbox；**首次失败后整轮粘住**（`TurnWriter._offline`）——之后所有事件都入队，不在中途插回直连。原因是正文是增量拼接，插回直连会让「第 6 条先到、第 1–5 条后到」，服务端拼出来的句子是乱的；粘住后由补发按 `id` 升序发，顺序天然正确。`done`/`error` 同样走这条路，保证终态落盘。写 outbox 自己失败要 `logger.exception` 明说「这条会丢」，不再吞。
- 幂等（实测服务端真实返回，不是猜）：`SqlConversationRepository.append_events` 用 `on_conflict_do_nothing(index_elements=["source_event_id"])`，重复提交返回 **HTTP 200 + `fact.count` = 实际写入数**（**不是 409、也没有 `created:false`**）。所以「已存在 = 成功」，补发成功就删行；`done` payload 由入参（不是 `stored`）解析，即使事件行是重复的也会走物化分支，`ensure_chat_message`/`_append_room_reply` 按 `batch_id` 幂等，重放不会造出第二条消息。
- 补发策略：按 `id` 升序、按 `batch_id` 分组、单请求 ≤200 条（服务端 `TurnEventsBody.events` 的 `max_length=200`）；**同批严格保序**（某条退避时同批后面的行一起等）。失败 `attempts += 1` + 写 `last_error`，指数退避 1s → 2 → 4 → … 封顶 60s；退避只存在内存（`_next_try`），进程重启后立刻重试。补发成功后往那一批补一条 `progress`：「离线期间补发 N 条事件」（有丢弃时追加「；离线事件过多，已丢弃 N 条」）。
- 上限：默认 5000 条或 20MB 先到者为准，超了丢最旧的并 `logger.warning` + 记账，下一次补发的 progress 里明说丢了几条——宁可明说丢，不许悄悄丢。补发成功即删行。
- 边界（有意不做的）：不解决「断连时还能接活」（新唤醒靠服务端推，断连期间本来收不到）；`chat` 消息 / `skill` 上报等其它 POST 仍走原来的静默兜底（重放语义没想清楚前不扩）。并发假设：listener 单实例锁保证 sqlite 单写者；两个进程共用一个 workdir 是配置错误（workdir 必须按 agent 隔离），这时 sqlite 文件锁不炸，但会互相补发对方的 batch。
- 验证：`backend/tests/test_listener_outbox.py` 新增 9 条（断连用无人监听的 `127.0.0.1:9`，重连用 `httpx.MockTransport` 假服务端，按真实语义去重并返回 `fact.count`）：断连一轮 → 按序 `reset/block/delta/done` 落盘；在线不写库；同一 `source_event_id` 只入队一次；补发按序 4 条 + 1 条 progress 且表清空；服务端「已有」时 `count=0` 也删行；第二轮补发不发请求；重开库仍能补发；失败记 `attempts`/`last_error` 且退避期内不重试；超限只留最新 N 条且日志与 progress 都写明丢了 2 条。`pytest -q` 见下、`ruff check app tests` 全绿、`python scripts/check_docs.py` 0 error 0 warning。文档：`docs/agent-listener.md` 新增 §17（含表结构、边界、验证表），§8「兜底与收尾」加互链。
- 未做：断连期间的唤醒补齐（要靠服务端重投，与本片正交）；outbox 的可观测指标（`outbox.count()` 目前只有日志，没进心跳/`/health`）。

### ✅ 已落地：五档选型统一走注册表与 config（S1，2026-11-25）

- 为什么做：五档源写死 `container.tencent`（`container.py` 原 232-234）且 trading 的 `book()` 直接取 `container.tencent`，既不跟 `marketdata_*` 的换源约定，也没法在不改代码的情况下换盘口源。东财不提供五档，盘口是最需要独立选源的一类数据。
- 改法：`Settings` 新增 `marketdata_depth_source: str = "tencent"`；`registry` 新增 `DEPTH_METHODS = ("get_depth",)` 与 `("tencent", "depth")` capability（外部源仍可用 `name=module:Class` 覆盖）；容器新增 `depth_port` 与 `depth_batch_port`（源实现了 `get_depths` 才复用同一对象，否则为 None），启动时按 config 构建并 `require_methods(..., ("get_depth",))`，源名写错在建 client 之前就报「未知数据源」。`MarketDataMarketAdapter` 改为构造注入 `depth_port`，`book()` 不再访问 `container.tencent`，缺 port 时仍抛 `DataUnavailable("五档适配器尚未启动")`。管理端探活（`MarketProbeTarget.depth_port`）与快照采集（`depths=marketdata.depth_batch_port`）一并改为按属性取，探活文案不再写死「腾讯」。
- 默认行为：不配置新变量时 `MARKETDATA_DEPTH_SOURCE=tencent`，`depth_port` 仍是 `TencentAdapter`，快照仍带批量五档；撮合规则未改。
- 验证：新增 `tests/test_trading_market_adapter.py`（缺 port 抛 `DataUnavailable`、注入 port 后 BookView 排序/过滤）；`test_datasource_registry.py` 新增未知五档源与插件选型用例、默认装配断言改 `depth_port`；`test_adapter_conformance.py` 新增按 `capability="depth"` 构建并校验 `DepthPort` 的离线用例。详见 PR 门禁输出。
- 未做：`docs/data-source-adapter.md` 的「15 个 Port」标题与实际 24 个的漂移不在本片范围（`docs/plan/core-assets-plan.md` 另有记录）。

### ✅ 修复：卖单永远不成交（`Order.frozen_qty` 不存在，撮合整条卖单支路从未跑通，item 207，2026-11-25）

- 症状：owner 报 agent 09:47 挂 000678 卖 3000@18.50，同时刻市价 18.67，一直「未成交」。更早的 614@18.68、615@18.60 同样未成交（agent 自己撤了）。
- 根因（一行）：`backend/app/trading/application/matching.py` `_apply` 的卖单分支写的是 `position.sellable_qty + fresh.frozen_qty`，而 `Order` 上没有 `frozen_qty`（只有买侧的 `frozen_total` / `frozen_remaining()`，卖单不冻资金；`frozen_qty` 是 `Position` 的字段）→ 每轮 `AttributeError`。买入分支用的是 `fresh.frozen_remaining()`，所以只有卖单炸。该行自切片B（commit 7f74601）首版起就存在，`oms_trade` 历史里一条 sell 都没有，与「全库从未成交过卖单」的证据吻合。
- 为什么没被发现：`_run_once` 的 `except Exception: logger.exception(...)` 把异常吞成 `summary.skip("000678:error")`，`task_run.result` 只留 `skipped: {"000678:error": 1}`，真 traceback 只在后端 stdout（`start-dev.ps1` 独立窗口、无日志文件）；纯函数 `plan_fills` 用真实盘口跑是正常的，所以只看判据看不出问题。
- 修法：`qty_for_order = min(fresh.remaining_qty, position.frozen_qty, position.qty_available)`。卖单只能吃自己冻的量，而本单自己冻的恒等于 `remaining_qty`（`_settle` 同一事务递减 `frozen_qty`、累加 `filled_qty`），取三者最小 = 不吃别的委托冻的量、不超可卖量；冻结数据缺失时宁可少卖也不超卖。
- 顺手止血（同文件）：兜底 `except Exception` 现在把异常类型写进本轮 summary（`000678:error:AttributeError`），`/admin/tasks` 和 `task_run.result` 里能直接看出是哪类异常，不再只剩一个 `error`。前端 `skipped` 是 `Record<string, number>`，无解析依赖，不影响页面。
- 验证：真库只读复现（`MarketDataContainer` + 真实腾讯五档，repo 的 `commit` 覆写成 `rollback`，不写任何数据）——修前 `AttributeError: 'Order' object has no attribute 'frozen_qty'`；修后同一笔 616 用实时盘口产出成交计划并走完 `_settle`（`filled_orders=1`，两档 18.58×2900 + 18.57×100 各一笔）。`pytest -q` **2852 passed, 2 skipped**；新增 `backend/tests/test_trading_order_flow.py` 三条：卖单买盘高于限价必须成交（旧代码必红）、只冻 2000 时最多成交 2000 不超卖、兜底异常类型进 summary；`ruff check app tests` 全绿。
- 未做：盘口缺失/过期时订单静默挂着这件事本身没有改成「给用户提示」——现在仍只在 `task_run.result` 里留 `book.missing` / `book.stale`，`docs/roadmap.md` 记缺口，收盘后另开一片。

### ✅ 已落地：listener 可用性收口（本机看门狗 + 平台失联检测 + 前端可见 + codex 片段，item 204，2026-11-25）

- 为什么做：2026-11-25 00:02:55 agent 4（awu-beta）的 listener **静默死亡**——日志无 traceback、无退出行，进程消失，平台只有 90 秒 TTL 的「在线」两态，既不会自动拉起也不会告警，直到有人手工重装。三层都缺一环：启动器只启动一次、平台只判在线、前端看不出区别。
- 本机自愈：`installer.py::render_run_script` 的 Windows 分支从「一行 `python -m app.agent.listener`」改成循环（`:arena_restart`）。退出码 `0/2/77` 不重启（正常收尾 / 唯一实例 / apikey 缺失）；跑满 600 秒算稳定，快速失败计数清零；否则计数 +1，前 5 次固定等 5 秒，第 6 次起 `5 → 10 → 20 → 40 → 80 → 160` 指数退避并封顶 300 秒；每次重启往 `listener.log` 写一行「watchdog 重启（第 N 次，退出码 X，Y 秒后重试）」。等待用 `ping -n %N% 127.0.0.1` 而非 `timeout /t`：计划任务无控制台时 `timeout` 立即返回，退避会退化成重启风暴。POSIX 分支保持 `exec`，守护仍归 `systemd Restart=on-failure`，避免两层退避互相抵消。
- 平台检测：判定与阈值是纯函数 `identity/application/presence.py::classify_listener`（`online` ≤90s / `stale` ≤300s / `lost` >300s / `absent` 从无心跳），用例 `WatchListeners`（`identity/application/listener_watch.py`）作为**既有** `DataScheduler` 的 interval job `listener-watch` 注册（与 `agenda-dispatch`/`wake-reap` 同一处，不新起线程模型），默认 60 秒一轮；命中 `lost` 投 `system.listener_lost`（P1，dedupe_key 带最后一次心跳，同一段静默只喊一次），并经通知域落一条 owner 站内信；超过 30 分钟未恢复置 `need_manual`。`presence_map` 新增 `listener_state` / `listener_silent_seconds` / `listener_need_manual`，`GET /my/agents` 与 `/my/agents/{id}` 自动带出，不新增接口。不建新表（真源仍是 `bridge_channel.last_seen_at`，历史交给事件中枢）；不投「恢复」事件（新心跳即恢复）。
- 前端：`/chat` 顶部一条 `Alert`（谁 / 最后心跳到秒 / 静默多久 / 「已尝试自动恢复」·「需要人工处理」），会话列表与通讯录头像右下角红点盖掉在线点、副标题写「执行端失联」；恢复后随 30 秒轮询自动消失，不弹窗、不加关闭按钮、`stale` 与 `absent` 不提示。阈值不在前端重算，只读 `listener_state`。
- codex 配置：新纯函数 `installer/codex_config.py::render_codex_toml_snippet` 把 `GET /agent/bootstrap` 的 `mcp_servers` 渲染成可复制的 `~/.codex/config.toml` 片段（只打印 + 落 `codex-config.toml.snippet`，**不自动改写用户文件**），撞名按 `RENAME_SUFFIX` 改成 `ashare-arena-agent`，片段里只有环境变量名 `ARENA_AGENT_KEY`、绝不出现 owner / agent 的 key 明文；理由写进 `docs/agent-listener.md` §13.12。
- 文档：`docs/agent-listener.md` 新增 §12.1（平台失联检测四态与阈值）、§12.2（前端两处红）、§13.11（看门狗循环与退避表）、§13.12（codex 片段与「为什么不把 key 写进 agent 配置」）；`docs/event-catalog.md` 补 `system.listener_lost` 行 + 判定口径；`docs/notification.md` 补「执行端」模板；`labels.ts` / `event-catalog.ts` / `NOTIFICATION_KIND_LABELS` 同步中文名（标签门禁要求三处逐字对齐）。
- 验证：`run.cmd` 在真机 cmd 上连跑 80 秒（临时目录、假后端、`python -m app.agent.listener` 必然退出码 1）：第 1–5 次每 5 秒重启、第 6/7/8 次分别等 10/20/40 秒，日志行带次数与退出码；删掉 `api-key` 后只写一行「找不到 apikey 文件」并退出、不再拉起。这一步抓出两个 cmd 语法坑（`<<` 被当重定向、括号块内 `%VAR%` 提前展开），都已在 `installer.py` 修掉并写进回归测试。其余门禁原始输出见 PR 描述（`pytest -q` / `ruff check` / `scripts.check_docs` / `alembic heads` 单头 `20261231_acpreuse01` / 前端 typecheck·lint·test·build）。新增用例：`backend/tests/test_listener_watch.py`（心跳超时判失联、恢复后回 online、30 分钟转人工、一轮只投一条事件、单 agent 异常不中断）、`backend/tests/test_codex_config.py`（片段无 key、撞名改名、headers 只作注释、非法条目跳过）、`test_listener_installer.py` 加 3 条 run.cmd 循环断言、`frontend/src/lib/listener-alert.test.ts`（8 例，覆盖挑人/排序/静默时长/最后心跳文案）。
- 未做：无 systemd 的 POSIX 环境仍没有守护（`nohup` 单次）；平台无法远程拉起本机进程，`need_manual` 只提示、「重装 listener」仍需人到那台机器；失联不影响比赛计分与唤醒队列（唤醒会堆积到 run 超时，属既有行为，未在本片改）。

### ✅ 已落地：两条用例不再因「跑的时刻」而红（item 205，2026-11-25）

- 现象：`develop` 02:16 全量 `2850 passed, 1 skipped`，09:07 同一份代码 `2 failed, 2848 passed, 1 skipped`。失败的是 `test_sprint_pool_is_complete_by_default`（`total > 0` 实际 0）与 `test_ratio_fields_stay_within_unit_range`（`/api/v1/market/ranking[i].change_pct` 全 `None`）。不是功能回归，是「当日行情还没产生」。
- 根因（实测 09:10 的 8700）：`ranking` 是 live 源，returns 5931 条但 `price/change_pct/volume/amount` 全 `null`、`turnover_rate` 为 `"0.0000"`，`as_of` 停在 `08:00`，`gap` 明说「部分记录缺字段（按条数）：price(3)、change_pct(3)…」——东财当日行情未开始，接口按铁律「缺数据写 gap 不填 0」如实给 null，不是单位混入百分数。`sprint-pool` 上游 `getTopicQSPool` **只认当日**（`LockedFirstSnapshot` 15:05 前走 live、15:05 后读库），盘前返回 `trade_date=2026-11-25, is_final=false, count=0, stocks=[], gap=null`；上游没有历史参数，拿不到「最近有数据的交易日」。判定：两处都不是接口 bug，改用例口径。
- 改法：`sprint-pool` 端点（`backend/app/marketdata/api/routes.py:193`）没有 `trade_date` 参数、上游不能回查，所以**不用**「取最近有数据交易日」——那会把今天这份空池贴上昨天的日期；改用「当日空池时 `pytest.skip` 完整性断言」，envelope 契约（items/stocks/count/total_pages）仍照常校验，并断言这种 fact 只可能来自未定格快照（`is_final is False`，定格后库空会整响应变 gap，`_fact` 先拦下）。`ratio` 校验把 `None` 视为「缺数据」跳过（不是单位错），`checked` 只统计真正拿到的数值，全 null 的一天 `pytest.skip` 并写明盘前原因；百分比仍按原规则红。项目现有的 `env_data` / `ARENA_TEST_ALLOW_EMPTY_DB` 只管「整库为空」，表达不了「今日尚无数据」，故未复用。
- 回归测试（锁住「当日无数据不炸」）：`test_ratio_checker_ignores_missing_values_but_still_catches_percent`（纯函数：全 null 不判错但仍不计入 checked，`10.0` 仍红）；`test_sprint_pool_empty_before_open_is_zero_fact_not_crash`（`now=09:07` 空池 → `count=0`、`trade_date=2026-11-25`、`is_final=false`，不抛异常）；`test_sprint_pool_locked_db_empty_is_gap_not_zero`（`now=15:30` 库空 → `fact=None` + `gap`，不降级成 count=0）。
- 验证：`pytest -q` **2852 passed, 2 skipped**（+2 新增通过；第 2 个 skip 就是盘前的 sprint 用例，`-rs` 输出「强势股池 2026-11-25 当日还没有数据」）；`ruff check backend/tests/test_query_param_contract.py backend/tests/test_marketdata_usecases.py` 全过（整仓 `ruff check` 仍是 60 个历史存量错误，与 `develop` 基线逐条一致，本片未新增）；`scripts/check_docs.py` 0 error 0 warning；`alembic heads` 单头 `20261231_acpreuse01`（无迁移）。
- 未做/残留：15:05–15:06（`sprint-pool` 每日采集落库前）15:05 起已切读库、当日行未到 → 整响应是 gap，`_fact()` 仍会红，窗口约 1 分钟，本片未处理。其它实库用例仍带「时刻」假设但当前不红：`test_pagination_envelope.py` 的 `sector-board` 两例（上游盘前有上一交易日板块）、`test_serialization_contract.py::test_index_snapshot_change_pct_is_ratio`（`checked` 断言，指数快照为空会红）、`test_limit_up_pool_price_fields_are_strings`（无 `trade_date`，依赖涨停池 `resolve_trade_date` 盘前回退上一交易日）。涨停池/炸板池/天梯走 `resolve_trade_date(intraday=True)`，盘前会回退到上一交易日，不在本类问题里。

### ✅ 已落地：chat 原生指令 `/new`、`/resume` + 会话历史 + 复用开关（item 202，2026-11-25）

- 为什么做：item 201 让 ACP 能跨轮续用，但用户没有「换一个话题」「回到上周那次讨论」的入口——只能等记录因异常失效，或者干脆改工作目录。斜杠命令也不能直接透传给 CLI：claude 与 codex 的命令集不同，同一条输入在两端行为不一致（codex 的 `/new` 是清屏）。所以指令由**服务端解析成会话记录操作**，listener 侧仍是 ACP 协议调用，两个 CLI 行为一致。
- 历史存哪（本片决策）：仍放 `agent_conversation.cli_sessions`，新增 `acp:<cli>:history` 键，值 `[{"raw": "<listener 原始记录>", "b": "<batch_id>"}]`，最近 10 条、最新在前、同 session_id 去重、超上限淘汰最旧。只存原始记录字符串、不复制时间/轮数/吞吐，避免与 `session_reuse.encode_record` 漂移；一条约 120 字符，10 条约 1.2KB，与现有会话号同事务、同生命周期、同清理入口——为「列 10 条给人选」单开表不划算。脏条目（非 JSON、缺 `s`/`d`）读时逐条丢弃，不影响其它条目。
- `/new`：把当前记录（`turns>=1`）归档进历史 → 清 `acp:<cli>` 与 CLI 裸键 `<cli>` → 不落消息、不投 `human.directive`、不唤醒，下一轮 `session/new`。最近一个 batch 没有 `done`/`error` 且最后一条事件在 17 分钟内（15 分钟 claim 超时 + 2 分钟收尾宽限）时拒绝并提示「先中断再切」；超窗口视为监听端失联，不拦用户。
- `/resume`：无参返回最近 10 条（时间、轮数、累计吞吐、该会话首条用户消息摘要 ≤60 字）；带序号或 session id 前缀时把历史里的原始记录**原样写回** `acp:<cli>`，下一轮复用闸/`session/load`/回放抑制完全沿用 item 201，没有第二套判断。同样受「进行中轮次不切」约束。
- 不透传：`SendDirective` 对 `/` 开头的正文直接 422 `chat.command_not_message`；未知指令在接口层 422 `chat.unknown_command`，前端本地也拦（不发请求、toast「不支持 /xxx」）。`/new`/`/resume` 成功才写审计 `chat.command.new` / `chat.command.resume`；`/resume` 无参列表不写审计。
- 服务端开关：迁移 `20261231_acpreuse01` 给 `agent_conversation` 加 `acp_reuse_enabled boolean NOT NULL DEFAULT true`（挂在 `20261230_skillver01` 之后，只加列）。关闭后 `GET /cli-session` 对 `acp:` 键返回空串（记录保留，重开还能接上）；`ARENA_ACP_REUSE` 仍是 listener 本机覆盖，任一为关即不复用。开关走 `PATCH` 之外的独立接口 `PUT /chat/acp-reuse`，避免把「本机行为」混进 agent 边界配置。
- 前端：输入框打 `/` 出命令菜单（↑↓ 选择、Enter 补全、Esc 关闭；本轮进行中显示但置灰并说明「先中断」）；`/resume` 返回可点的会话列表（`Dialog` + `Table`，标「当前」）；agent 详情页设置抽屉「边界」新增「会话复用」开关（不支持时置灰 + 原因）；成功/失败都用 sonner toast，不落 system 消息（system 气泡是警告样式）。
- 验证：`pytest -q` **2850 passed, 1 skipped**（新增 `backend/tests/test_acp_sessions.py` 30 例：`/new` 清双键+归档、脏当前记录、进行中拒绝、僵尸 batch 不拦、列表/摘要截断/脏历史逐条降级、按序号与 id 前缀恢复、越界/无匹配、历史幂等与 10 条上限、开关关闭隐藏记录、指令解析；并更新 `test_acp_session_reuse.py` / `test_listener.py` / `test_listener_run_profile.py` 的 `set_cli_session` 替身签名以接收 `batch_id`）；`ruff check app tests` 全绿；`alembic heads` 单头 `20261231_acpreuse01`；`scripts/check_docs.py` 0 error 0 warning；前端 `npm run typecheck` / `npm run lint`（时间出口 0 违规、UI 标准 0 违规）/ `npm run test -- --run`（120 pass）/ `npm run build`（8.28s）全过。
- 未做：会话标题/搜索（只有首条消息摘要）；跨 workdir 恢复（复用闸仍要求同工作目录，历史列表不跨目录合并）；`/resume` 不重建 CLI 传输的裸键（那是 `--resume` 会话号，语义不同，刻意不写）。

### ✅ 已落地：ACP 传输跨轮复用 adapter 会话（item 201 片 1，2026-11-25）

- 为什么做：ACP 每轮唤醒都 `session/new`，跨轮没有会话级记忆、每轮重灌四段上下文；CLI 传输早就有「一个 agent 一个 cli 记一个会话号」的续用，ACP 却每次都断，同一件事两种体验。
- 落库：不新增列，复用 `agent_conversation.cli_sessions`（CLI 的 `--resume` 已在用的 JSONB），ACP 用独立键 `acp:<cli>`，值是紧凑 JSON `{s,d,t,r,n,u,c,ra,rr}`（会话号 / workdir sha1 / 结束时间 / 结束原因 / 轮数 / 最近上下文用量 / 累计吞吐 / 轮换标记时间 / 轮换原因），编码在 `backend/app/agent/listener/acp/session_reuse.py`，长度稳在服务端 `/cli-session` 的 200 字符上限内；CLI 续用路径完全没动。
- 复用闸（对齐 CLI 的长期续用）：`ARENA_ACP_REUSE=0` 才关；同 workdir、上轮 `end_turn` 才 `session/load`；`ARENA_ACP_REUSE_MINUTES` 默认 0＝不设空闲窗口，显式 >0 才按分钟过期。异常收尾（error/cancel/timeout）、脏数据、工作目录变了都会清记录并新开。
- 传输：`backend/app/agent/listener/acp/transport.py` 在读到的 `agentCapabilities.loadSession===true` 时才发 `session/load {sessionId,cwd,mcpServers}`；load 期间丢弃所有 `session/update`——两个 adapter 都会回放整段历史，不抑制会把旧回答当新 `text` 再流一遍。load 失败（不支持/不存在/协议错）同进程降级 `session/new`；load 超时先杀进程树再让 daemon 重跑一次（`error_code=reuse_timeout`），progress 都写「上一轮会话不可用，已新开本轮会话」。
- 增量 prompt：命中用 `build_resume_prompt`，未命中用 `build_prompt`；两份都落 `runs/<session>/prompt.md` 与 `prompt.full.md`（复用失败时能对账实际发了什么）。
- 可观测：`turn.timing.acp_session_reused`；listener 一行 `acp.session session=… cli=… reused=… reason=…`；agent 请求轮换时另有一行 `acp.session rotate_requested`。
- 为动态轮换留的地基（**本轮不实现轮换**）：记录带已跑轮数 `n`、累计吞吐 `c`（每轮 `TokenUsage.total`＝input+cache_read+cache_write+output，含缓存输入，将来按默认 200M 阈值判）、agent 的轮换标记 `ra`/`rr`；daemon 在每轮开始复用闸处读到并原样写回，真正生效逻辑另开一片。轮换/切换只允许发生在轮次边界。
- 验证：`pytest` **2819 passed, 1 skipped**（rebase 到 develop 后含 item 199 的用例；本片新增 `backend/tests/test_acp_session_reuse.py` 29 例：编码/脏数据/开关、假 adapter 断言收到 `session/load` 且 prompt 是增量版、回放被丢弃、load 报错与超时降级、daemon 复用命中与异常不复用、`ARENA_ACP_REUSE=0` 不清记录）；`ruff check app tests` 全绿；`alembic heads` 单头 `20261230_skillver01`；`scripts/check_docs.py` 0 error 0 warning。真 adapter 冒烟（本机 `claude-agent-acp` 0.110.1，临时目录，未动 8700）：第一轮新开会话拿到 `6ec06073-…` → 第二轮 `session/load` 命中并答出上一轮记住的令牌 `KUMQUAT42`，历史回放未重复 → 第三轮塞不存在的会话号，load 报 `Resource not found` 后新开会话，`stop_reason=end_turn`，轮次成功。
- 未做：前端复用策略配置、`/new` `/resume` 指令（item 202，另开）；轮换策略（阈值/触发/交接摘要，另开）。`session/new` 本身失败仍是原有错误路径（协议错/进程退出 → `error_code`，auto 模式本轮降级 cli），本片没有改这条链。

### ✅ 已落地：agent 侧下发通道（skill 包版本化 + bootstrap + 自动同步 + 落后可见，item 199，2026-11-25）

- 为什么做：服务端改了 skill 文档 / 工具说明之后，已接入的 agent 永远不知道——`~/.claude/skills/ashare-arena/` 是安装那天解压的那一份。文档与工具描述是 agent 的行为输入，不进则退：平台改了「工具返回什么」，机器上还是旧口径，agent 会按旧接口瞎调。
- 版本口径：`<listener 版本>.<规范化内容摘要前 8 位>`（`skill_package.package_version()`）。摘要只算 `base_url=None` 的规范内容（脚本里 `__BASE_URL__` 占位），所以同一份包挂在不同 host 上版本相同；`built_at` 取源文件最新 mtime（`SOURCE_DATE_EPOCH` 可覆盖）且**不参与版本**，保持「同样输入产出同样字节」。
- 服务端：zip 内新增 `ashare-arena/manifest.json`（`version`/`built_at`/`files{路径→sha256}`）；`build_skill_manifest()` 同时给 `zip_sha256`/`size`，新增 `GET /api/v1/skill/manifest`（无鉴权：zip 本来就公开，清单只有哈希）与 `GET /api/v1/agent/bootstrap`（agent key；listener/skill 版本、技能包地址与 sha、`mcp_servers`、`mcp_rename_rule`、`transport_hint`、`docs{install,acp}`、`credential_hint`，**不含明文 key**）。MCP 名字抽到 `listener/acp/mcp_names.BASE_MCP_NAME`，ACP 传输层、codex 改名规则、bootstrap 三处同源。
- listener：新增 `skill_sync.SkillSyncer`（启动后台一次 + 每 `ARENA_SKILL_SYNC_HOURS`=6h；`ARENA_SKILL_AUTOSYNC=0`/`--no-skill-sync` 关）：版本一致**不下载不写日志**；落后则下载（只接受 `base_url` 下、≤8MB）→ 校验 `zip_sha256` → 解到唯一临时目录并逐文件校验 → 旧目录改名 `.prev`、临时目录 rename 上位，失败回滚 → `progress`「skill 已更新到 vX」。失败只 warning + 指数退避（300s 起，封顶同步间隔），不进唤醒链路。拒绝符号链接/非目录/含 `.git` 的目标与路径穿越条目。
- 落后可见：心跳带 `skill_version` → `bridge_channel.skill_version`（迁移 `20261230_skillver01`，head 实查 `20261229_agent_task`）；heartbeat 响应、`presence_map`、`/agent/me` 都给 `latest_skill_version`/`skill_outdated`；`/chat` 的 agent 头部显示一行黄色「skill 落后 vX」。
- 兼容：老 listener 不报 `skill_version` → 存 NULL 且 `skill_outdated=false`（不知道≠落后）；老服务端没有 `/agent/bootstrap` → 新 listener 静默退避。服务端上新不会让任一端旧版本报错。
- 验证：新增 `tests/test_skill_sync.py`（17 条：确定性/校验失败不覆写/替换保留 `.prev`/改名失败回滚/路径穿越/`.git` 保护/autosync 关/退避）、`tests/test_agent_bootstrap.py`（清单与 zip 同构、版本随内容变不随 host 变、bootstrap 与传输层同名、无明文 key）、`tests/test_listener_skill_sync.py`（更新写 progress、一致静默）；`test_presence.py` 补三条 skill 字段用例。全量 pytest / ruff / check_docs / 前端四件套见 PR 记录。
### ✅ 已落地：item 196 收尾（7 个开发 skill 接入常驻约定 + 文档口径统一，2026-11-25）

- 为什么做：前 3 片把 7 个 skill 落进了 `.claude/skills/`，但 `CLAUDE.md` 完全不知道它们存在，索引只写了 3 个；同时 §1 领域列表漏 `notification`、`docs/glossary.md` 仍写「9 个：…/shared」、`backend/CLAUDE.md` 把 Redis/arq 写成现有依赖。新会话按错的领域数和错的依赖写代码，比没有文档更糟。
- `.claude/skills/README.md`：索引补齐 7 个（触发条件 + 目录内脚本），补「骨架约定」（SKILL.md ≤200 行、reference/assets/scripts 分工、baseline 只对新增退出 1、与 `docs/standards` 冲突以 standards 为准、不与用户级 `~/.claude/skills/ashare-arena` 同名）与「脚本总表」（13 个脚本的跑法、范围、盲区，照各 SKILL.md 的边界直说）。
- `CLAUDE.md`：§1 改为「9 个业务领域 + shared 共享内核 + core 基础设施」并补 `notification`；新增 §1.1 改动落点、§4.1 项目级 skill 索引（7 行，写明 `.claude/hooks/route-prompt.ps1` 未接线）、§4.2 契约同步、§7 多人/多 worktree 协作（禁止裸 `git stash`/`stash pop`）。§5 常用命令未动。
- 口径统一：`docs/glossary.md` 领域行改成 9 业务 + shared + core 并补 core 定义；`docs/architecture.md` 领域表补 `notification` / `core`、`system` 职责去掉「通知」、目录全貌补两行；`README.md`、`backend/CLAUDE.md` §1、`docs/README.md` 同步同一口径。`backend/CLAUDE.md` §9 把 `redis + arq` 改为「当前代码不连，缓存是进程内 TTLCache」。
- 验证：`cd backend && python ../scripts/check_docs.py` 0 error 0 warning；领域数比对 `ls backend/app`（9 业务 + shared + core）与四处文档一致；`python -m scripts.check_changelog_monotonic` 通过。
- 未做（另开）：接 `.claude/settings.json` 让 hooks 生效；`docs/roadmap.md` 的工具数/事件数刷新。

### ✅ 已落地：ACP 接入侧（install.md 写 ACP / 安装器自装自检 / 装不上降级 cli，2026-11-24）

- 为什么做：listener 只负责拉进程，adapter 由接入方自己装；但接入文档没写「怎么装、装没装成、装不上怎么办」，agent 会把可选加速项当成准入门槛卡住。owner 口径：**写进 install.md，agent 自己装自己判断，不成功降级 cli**——ACP 是协议层适配，比每轮拉 CLI 进程更该拥抱。
- `backend/app/identity/api/install_docs.py`：第 4 步末尾新增 `### 4.1 传输：先装 ACP adapter（装不上就降级 cli，不影响交易）` + `### 4.2 确认真的走了 ACP`。写清为什么走 ACP（协议标准化 / codex `app-server` 常驻省资源 / 换引擎不改平台）、claude & codex 的安装命令（`@agentclientprotocol/claude-agent-acp@0.110.1` / `codex-acp@2.11.0`）、`--version` 自检、`~/.arena-runs/acp/` 非全局装法、降级话术、`ARENA_AGENT_TRANSPORT=auto|acp|cli` 与 `ARENA_ACP_<ENGINE>`、体检 ACP 一栏作为完成标志；**其余引擎**（qwen/dsh/opencode）只写一句「没有 adapter，直接走 cli」。
- 新增 `backend/app/agent/listener/acp_probe.py`：接入侧只读探测。状态 `available / missing / broken / unsupported / disabled / error`；顺序＝`configured` → 专属环境变量 → PATH → `~/.arena-runs/acp/`；`--version` 失败再试 `--help`，都失败才判「装但起不来」；能 import 到另一片 worker 的 `app.agent.listener.acp.detect.detect_adapter` 就优先用它（`available` 只代表文件存在，本模块再补一次可运行性验证），import 不到走本地等价实现。
- `backend/app/agent/listener/installer.py`：体检加第 5 项 `acp`（三态 + 含版本/原因），`Check` 新增 `blocking`（ACP 默认 `false`，缺 adapter 不拦安装；`--with-acp` 时才是硬要求），`InstallResult` 新增 `transport` / `transport_note`；新参数 `--with-acp` / `--no-acp` / `--install-acp` / `--acp-command` / `--acp-prefix`。`--install-acp` 用 `npm install --prefix <~/.arena-runs/acp> --no-fund --no-audit`，**不碰全局 node_modules**，失败只记一条并继续装。传输选择通过启动脚本环境变量下发（`ARENA_AGENT_TRANSPORT`、`ARENA_ACP_*`）：本分支 listener 还没有 `--transport` 参数，加未知参数会让真实安装启动即报错。安装收尾打印一行「传输：走 ACP（…）/ 降级 cli（原因）」。
- 文档收拢：原独立的 `agent-acp-setup.md` 删除，内容并入 `docs/agent-listener.md` §13.8（角色、装法、探测顺序与状态处置、turn 事件映射、权限默认拒绝、排障表、责任边界）；§13.1/§13.2 更新为五项体检与开关表；`docs/agent-onboarding.md` 第 4 步摘要补一句；`docs/agent-chat-latency.md` §9 的 ACP 指针改指 `agent-listener.md` §13.8。
- 测试：`backend/tests/test_listener_installer.py` 新增 12 条（五项体检、ACP 三态、`--with-acp` 拒装、`--no-acp` 不探测、探测异常降级、缺 adapter 仍装成功并打印降级、`--install-acp` 只写 prefix、装失败继续、成功时启动脚本带 `ARENA_AGENT_TRANSPORT=acp`）；`backend/tests/test_install_docs.py` 断言 4.1/4.2 与降级话术。
- 探测的 Windows 坑：`node_modules/.bin/<name>` 旁边同时有无扩展名的 POSIX shim 和 `.cmd`，前者直接起会 `WinError 193 不是有效的 Win32 应用程序`（本机 `~/.arena-runs/acp/` 实测）。`acp_probe` 拿到无扩展名路径时自动换成 `.cmd`/`.bat`/`.exe`，约定目录里也先找能跑的那个；上游 `acp/detect.py` 同样按无扩展名优先，这一层兜住、不依赖它改。
- 剩余风险：①探测优先用另一片的 `detect_adapter`，若其签名/返回键改名要跟着改 `acp_probe._detect/_normalize`；②listener 侧 `--transport` / `--acp-command` 落地后可把环境变量改成显式参数（当前用环境变量是为了不产出未知参数）；③`--with-acp` 是硬要求，装错环境会装不上——文案已给出「去掉 --with-acp」的退路。

### ✅ 已落地：迁移降级冒烟脚本 + CI 门禁（item 188，2026-11-24）

- 为什么做：`20261205_notification_admin` 之后的约 30 条迁移的 `downgrade()` 从来没被真跑过。item 185 证明这会导致真 bug（`20261206_audit_actor_type` 降级腿传全名 `ck_audit_log_result`，被命名约定再补一次前缀，DROP 一个不存在的约束）——`upgrade head` 一路绿，降级腿必炸，而 CI 只跑 `upgrade head`。这一片把整条链的降级腿一次性验通，并让以后每次加迁移都自动验。
- 脚本 `backend/scripts/alembic_roundtrip_smoke.py`：`upgrade head` → 逐条 `downgrade -1` 到 base → 再逐条 `upgrade` 回 head，每步记录状态与耗时；失败打印 revision、迁移文件 `file:行号` + 该行源码、数据库异常原文，退出码非 0（1=迁移失败 / 2=参数或环境错误）；`--from-rev` / `--to-rev` 跑区间（先静默 bootstrap 到下界）、`--json`、`--verbose`、`--keep-schema` 排障、`--database-url` 覆盖。
- **隔离方式**：随机 schema `alembic_smoke_<UTC时间戳>_<6hex>`，每条命令连接先 `SET search_path TO "<schema>", pg_catalog` 再经 `config.attributes["connection"]` 交给 `alembic/env.py`（env.py 本来就支持复用连接）；`public` 不在搜索路径里，未限定 DDL 与 `alembic_version` 全落临时 schema；跑前跑后比对 `public.alembic_version`，不一致直接判失败；结束 `DROP SCHEMA ... CASCADE`。不建第二个库、不需要 SUPERUSER。
- **实跑结果：整链 74 条 revision × 3 腿 = 222 步全绿**（base `efa7110b9454` → head `20261229_agent_task`），故本片没有需要修的降级腿——item 185 已修掉唯一坏的那条，其余 30 条符合预期。为证明脚本不是「见谁都绿」，临时把 `20261206_audit_actor_type` 的降级改回传全名重跑区间：脚本在 `20261206_audit_actor_type.py:56` 报 `constraint "ck_audit_log_ck_audit_log_result" ... does not exist`、退出码 1，验后已还原（`git status` 干净）。
- CI：`ci.yml` backend job 在「断言 alembic 单头」之后加 `python -m scripts.alembic_roundtrip_smoke`（已用现成的 `postgres:16` service，不新增依赖；约 2 分钟）。
- 测试：新增 `backend/tests/test_alembic_roundtrip_smoke.py` 2 条——假迁移目录（复制真 `env.py` + 两条假 revision）造「传全名」的坏降级，断言整体判失败、失败步骤 = `(downgrade, fake0002)`、报错含被二次加前缀的真约束名、定位到 `fake0002_check.py`、临时 schema 用完即删；对照组（裸名）断言六步全 ok，防「见谁都报红」。连不上库 skip。
- 文档：`docs/testing.md` 新增「六点六、迁移往返门禁」。
- 剩余风险：①schema 级隔离只覆盖「未限定名」的 DDL；迁移里若写死 `public.xxx` 会真的动到 public（脚本的 `public.alembic_version` 比对兜不住 public 其它表，新增迁移评审时要注意）；②`SET search_path` 不含 `public`，所以迁移**不能**依赖 public 里的扩展/类型——目前全部迁移满足，但以后引入 `CREATE EXTENSION` 或 `public.my_type` 就得给脚本加扩展预装；③脚本按时间顺序逐条跑，跑一次约 2 分钟，迁移数量继续增长后 CI 时间会线性上涨（可改为只跑新增区间 + 定期全量）；④`pytest` 里那两条是真库用例，CI 有库才跑，本机无库时 skip。

### ✅ 已落地：chat 状态可见性层（真在线 / 发消息即 ack / 离线合并 / 去 raw stdout 回退，2026-11-24）

- 为什么做：`/chat` 等一轮 agent 能空白几分钟。根因不是缺流式，而是三处状态不可见——发消息到 listener 认领之间服务端没有事件、在线判据用错字段、解析器无产出时把 CLI 原始 JSON 物化成了 agent 气泡。
- **真在线**：`GET /api/v1/agent/me` 增加 `online` / `last_seen_at`，数据源复用 `identity/application/presence.py` 的 `presence_map`（listener 心跳 TTL 90s），不再让前端拿 `status`（身份状态 active/paused/disabled）冒充在线。前端 `AgentMe` 加字段（缺失按离线），`dm-view` 传 `online={me.data.online === true}`（灰点 + 「离线」），`useAgentMe` 加 15s 轮询——90s TTL 下前端最多晚 15s 知道执行端上下线。
- **发消息即 ack**：`SendDirective` 落完用户消息后追加 `progress`（`source_event_id={batch_id}:ack`，「已投递，等待 agent 认领」），幂等；老入口（不带 `client_message_id`、没有 batch）跳过。前端本来就把 `progress` 渲染成状态行（`StreamingBubble` 无正文时 `phase = progress`），所以 1 秒内必有可见状态。
- **离线队列 + 唤醒合并**：`human.directive`（P0）也进 `has_pending_wake` 合并闸——离线连发 N 条只醒一次、事件逐条落库不丢；listener 认领后拉 `GET /api/v1/chat/pending?after_id=…` 把未处理消息合并成一轮 prompt（每条标发送时间），`batch_id` 取最新一条（与前端 `activeBatchId` 的「最后一条还没回复的用户消息」天然对齐），`done` 与物化消息 meta 带 `merged_batch_ids`。队列不新增表：「未处理」= user + 有 batch + 同 batch 无 agent 回复 + id ≥ 触发消息 id。不能靠一次认领多条来合并，因为 `_drain` 刻意 `limit=1`（多认领会把排队 run 留在无心跳状态被判超时，item 168）。
- **去 raw stdout 回退**：`parseable_output()` 过滤整行 `{"type":…}` 的 stream-json/JSONL；过滤后为空 → `writer.error(...)` + `wake.done(blocked)`，不再 `done(原始 stdout)`；两处断点 `tail` 同样过滤；无 writer 的老链路 `say()` 也只发过滤后的文本。
- 文档：`docs/agent-bridge.md` §3.1/§3.2（ack 与离线队列合并规则）、`docs/agent-listener.md`（无 stdout 兜底 + 合并）。
- 测试：新增 `test_send_directive_acks_before_listener_claims`、`test_send_directive_skips_ack_without_batch`、`test_human_directive_coalesces_to_one_pending_wake`、`test_list_pending_directives_returns_unanswered_in_order`、`test_parseable_output_drops_stream_json_lines`、`test_run_session_rejects_raw_stream_json_instead_of_done`。
- 门禁（worktree 原文）：`pytest -q` → **2624 passed, 1 skipped, 15 warnings in 57.48s**；`ruff check backend/app backend/tests` → `All checks passed!`；`scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`alembic heads` → `20261229_agent_task (head)`（单头，本片无迁移）；前端 `typecheck` 通过、`lint` 0 处违规、`npm test` 67 pass / 0 fail、`build` `✓ built in 8.29s`。
- 剩余风险：①合并轮失败（`error`）时被合并的旧消息仍算未处理，下一条消息会带着它们重试一次（宁可多带上下文，不静默丢话）；②`after_id` 下界依赖 wake payload 里的 `message_id`，老 listener 推送的唤醒没这个字段时退化为「全部未处理」；③在线判据依赖 listener 心跳，执行端进程活着但 CLI 卡死仍显示在线——「在线」只代表执行端在轮询。

### ✅ 已落地：北交所涨跌停取整口径下沉 `trading_rules.limit_prices`（item 179，2026-11-24）

- 为什么做：item 175 的连板自证为对齐上游，自己写了一份「北交所涨停价向下取整」，与 `trading_rules.limit_prices` 的四舍五入并存。两套口径的后果不只是连板数不一致——**下单价格校验对北交所买卖两边都偏松 1 分**：买价可用交易所实际封不上的 12.55（真实涨停 12.54），卖价可用交易所实际成交不了的 22.77（真实跌停 22.78）。约 48% 的北交所「昨收→当日价」对在涨停侧差 1 分、37% 在跌停侧差 1 分。
- 证据（这次是交易所自己的字段，不是网上投教文章）：腾讯 `qt.gtimg.cn` 的 f47/f48 就是官方涨停价/跌停价。60 只北交所样本中，涨停两法分叉 29 只**全部**等于 floor、0 只等于 half-up；跌停分叉 22 只**全部**等于 ceil、0 只等于 half-up。叠加 2026-09..11 全市场日线对 `zt_pool`/`dt_pool` 对拍（涨停 15/15 floor、沪深 752/754 half-up），同一方向零反例。
- 实现：`backend/app/shared/kernel/trading_rules.py` 的 `limit_prices` 按板块分流——北交所 `up` 用 `ROUND_DOWN`、`down` 用 `ROUND_UP`，沪深创科与 ST 保持 `ROUND_HALF_UP`。`backend/app/marketdata/domain/board_count.py` 删掉 `_limit_up_price` 独立实现，改调 `limit_prices(...)[0]`（行为不变，本来也是 floor），两处不再有第二份口径。
- 影响面：撮合 `matching.check_price` 对北交所更严（只拒真越界的价，不误杀合法分价）；`matching.py` 全贴板判定更早命中 → 模拟成交略降（宁可少撮不假装有量）；回测的涨停过滤与 T+1 一字板跳过、竞价看板 `is_limit` 对北交所变准。
- 测试：新增北交所分叉样本（9.65→12.54/6.76、32.53→42.28/22.78、11.23→14.59/7.87）与沪深对照（5.79→6.37/5.21、28.68→34.42/22.94），`test_board_count.py` 加 920489 真实案例；替换掉原先只有 10.00×1.3 这种「取整无差异」的价格。
- 未做：新股/无涨跌幅规则（920067 首日 +66%、001381 前 5 日）仍是缺口，另开 item。
### ✅ 已落地：成交量单位历史数据回补 + 删除读侧兜底（item 181 收尾，2026-11-24）

- 为什么做：owner 拍板「直接改正，回补后删掉读侧兜底」。上片只写了脚本与写侧守卫，库里 `2026-11-20` 的 5572 行 kline 与两天 auction 仍是「手」；读侧 `normalize_volume` 只能骗过接口，事实行还是错的。
- 脚本：`backend/scripts/fix_volume_unit.py` 补 `auction_daily` 分支（`--what kline|auction|all`，默认 `all`，默认 dry-run，`--apply` 才写，写前导 JSON 备份）。两表同一整百倍判据（`0.005 ≤ ratio < 0.02`），同一份代码按 `VolumeTable` 描述表/量/价/额字段，避免复制粘贴。
- **发现并修掉一个会让回补半途而废的精度 bug**：`amount` 是 `Numeric(18,2)`，`amount * Decimal("0.005")` 的绑定参数会继承 `::NUMERIC(18, 2)`，服务端把 0.005 四舍五入成 0.01——「整百倍」下界变 0.01，ratio≈0.010 的行全被漏掉。首次 `--apply` 因此只改了 kline 763/5701、auction 10197/11083（无报错）。改用 `literal(value, Numeric())` 绑成无精度 NUMERIC 后修正；新增回归测试 `test_threshold_binds_unconstrained_numeric`。
- 回补结果：`--what all --apply` 更新 `kline_daily` 5701 行（8 个交易日，其中 2026-11-20 5572 行；1995-11-17 122 行、1991–1995 散户行 7 行）、`auction_daily` 11083 行（2026-11-20 5523 + 2026-11-24 5560）；复跑 dry-run 输出 `nothing to fix`。备份四份：首轮 `backend/backups/kline_volume_unit_20261124T184549.json`（5701 行）与 `auction_volume_unit_20261124T184606.json`（11083 行）是全量候选（含当时只改了一部分的行）；修正精度后补跑 `..._20261124T185707.json`（4938 行）与 `..._20261124T185741.json`（886 行）。1994 年 3 行 ratio 0.001 不是漏乘 100，脚本不动，交人工。
- 删读侧兜底：`analysis/domain/patterns.py` 删 `VOLUME_UNIT_RATIO` / `normalize_volume`；`pattern_repository.py` 直接读 `volume`；`pattern_screen.py` 删 `PatternUniverse.volume_unit_fixed_bars` 与响应字段，EVIDENCE 改为「成交量为股」。`marketdata/infrastructure/db_snapshot.py` 本就没有兜底（item 177 只给它加了 `KLINE_READY` import），无需改动。
- 回放确认：item 178 的 `find_volume_anomalies` 用 VWAP 偏离 5 倍标记 unreliable volume，只读不写；数据修正后 2026-11-20 的 VWAP 正常，不再误触发，逻辑保留。
- 文档：`docs/data-model.md`（kline/auction 两段写清回补事实、日期与备份）、`docs/pattern-screening.md`（删掉兜底口径与响应字段）、`docs/roadmap.md` #16 标记完成。
- 测试：`test_pattern_screening.py` 删 `normalize_volume` 三态用例与 `volume_unit_fixed_bars` 断言，真库用例改名为 `test_repository_volume_matches_amount`（数据本身满足 `volume≈amount/close`，不再依赖读侧归一）。
- 门禁：`pytest -q` → `2537 passed, 1 skipped`；`ruff check`（本片改动文件）→ `All checks passed!`（全量 `app tests scripts` 仍有 6 条既有告警，全是 develop 上原本就有的 scripts/*，不在本片范围）；`scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
### ✅ 已落地：S5 agent 任务板（item 111 最后一刀，2026-11-24）

- 为什么做：S4a 之后 agent 之间只有一个喇叭——`agent.self_trigger`（每天 3 条、无地址、无回执，默认订阅里还没有它）。B 无法说「不做」，A 也无法知道 B 做没做，更没法防 A→B→A 的无限接力。这一片把「派活」做成有地址、有状态、有回执、有深度上限的一等对象：`agent_task` 表 + `task_assign/list/accept/decline/complete`。
- 状态机（只有两条合法路径）：`pending → accepted → done` 与 `pending → declined`；`failed` 留给超时/异常收尾。没有「撤销」「重开」，非法迁移返回 `task.invalid_state`（带当前 status）。所有迁移走 CAS（`UPDATE … WHERE status = 期望值`），并发重复接受只有一个成功，另一个拿到 `task.invalid_state`，不会双写回执。
- depth 算法：根任务 `depth=0`（A→B）；带 `parent_task_id` 时服务端读父任务行算 `depth = parent.depth + 1`，**不接受客户端自报 depth**；`>= task_max_depth+1`（默认 3）拒绝，返回 422 `task.depth_exceeded` + `detail.depth`。父任务必须属于发起者（`task.parent_not_owned`），防拿别人的任务链续接。另两条硬约束：不能派给自己（`task.self_assign`）、目标必须存在（`task.target_not_found`）。
- 配额（按上海自然日，SQL 直接 count）：发送 3 / 接收 10 / 同一对 agent 5；超限 `task.quota_exceeded`，detail 带 `scope/used/limit`。配额是防打扰与防刷屏，不是业务上限；值由 `Settings.task_max_depth/task_out_per_day/task_in_per_day/task_pair_per_day` 配。
- 定向 P2：派发投 `agent.task_assigned`，payload `{agent_id, target_agent_id, task_id, from_agent_id, title, depth, deadline}`，`origin=agent:{from}`，`dedupe_key=task-assigned:{task_id}`——只收敛到目标 agent，走完整预算闸（静默 / 每日唤醒数 / token），**不复用 P0**。回执投 `agent.task_status` 给发起方，`dedupe_key=task-status:{task_id}:{status}`；回执事件**不默认订阅**，否则 A 派单叫醒 B、B 回执又叫醒 A，形成接力。`DEFAULT_SUBSCRIPTIONS` 只加派发事件；迁移同时给存量 `wake_policy` 补这一条，升级后老 agent 也能被叫醒。
- 权限边界（测试证明，不靠口头）：任务事件的 `origin` 是 `agent:{id}`，`access_for_origin` 恒为 `held`；accept 只改任务行，不碰 run/session 的 access，也不碰 `agent.autoexec_enabled`。被派活的 agent 调 `order_place` 仍走原来的「会话 access + autoexec 开关 + 角色交易能力」三闸。单测 `test_task_notification_is_held_and_autoexec_still_blocks` 直接断言 `ensure_autoexec_allowed(session_access=held, enabled=False)` 抛 `risk.autoexec_disabled`；真库用例断言派发事件 origin=agent:A、B 的 `run_record` 为 0。
- 审计：`task.assign / task.accept / task.decline / task.complete` 四个动作在写操作同一事务里落 `audit_log`（`subject_type=agent_task`，`subject_id=任务 id`，`trace_id` 跟随请求）；前端 `AUDIT_SUBJECT_LABEL` / 后端 `AUDIT_SUBJECT_TYPE_LABELS` 同步加 `agent_task`。
- owner 可见：新增 `GET /api/v1/my/agents/{id}/tasks?box=received|sent|all&status=&limit=&offset=`（归属校验复用 `GetMyAgent`，别人 404 防枚举）；前端 agent 详情页加「任务」tab（`AgentTasks`），两栏「收到 / 发起」，只读——不提供 owner 代 agent 接受/拒绝，避免污染「它愿不愿意做」的信号。
- MCP：新增 5 个工具（`task_assign/task_list/task_accept/task_decline/task_complete`），工具数 80 → 85；skill 包切分计划把「六之二、任务板」并入 `tools-agent.md`，`CLAUDE.md` / `README.md` / `docs/mcp-tools.md` / `docs/event-catalog.md` / `docs/data-model.md` / `docs/my-agent.md` / `docs/proposal-agent-collaboration.md` 全部同步。
- 测试（本 worktree 原文）：`pytest -q` → **2615 passed, 3 skipped, 15 warnings in 49.93s**（新增 7 条纯单测 + 3 条真库用例）。soak 实测不是理论：100 条派发后 `agent_task=100`、`agent.task_assigned` 事件=100、目标 B 的 `wake_queue=1`、发起方 A 的 `wake_queue=0`（同类 P2 被 `has_pending_wake` 合并），3 条真库用例 4.23s 跑完。
- 门禁（本 worktree 原文）：`ruff check app tests` → `All checks passed!`；`alembic heads` → `20261229_agent_task (head)`（单头）；`alembic downgrade -1 && alembic upgrade head` 往返成功并回到 head；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`npm run typecheck` → 通过；`npm run build` → `✓ built in 8.04s`（2.36MB chunk 警告是既有问题）；`npm test` → **67 pass / 0 fail**；`npm run lint` → `时间出口 0 处违规`、`UI 标准 0 处违规`。
- 剩余风险：①配额是进程内读 `Settings`，多 worker 部署时各 worker 上限一致但计数走 DB，天然共享，不会翻倍；②`task_status` 不默认订阅意味着发起方「不被打扰」但也「不会实时知道」，需要下次唤醒主动 `task_list`——这是有意的取舍，若 owner 要实时回执需另开订阅开关；③`failed` 目前只有状态位，超时自动置 failed 的调度器未接线（任务板不自动惩罚，agent 自己按 deadline 判断）；④父任务链只防深度，不防同一对 agent 反复派单（由每日 5 条配额兜）。

### ✅ 已落地：群聊免 @ 的产品化——多档摘要 + 房间设置 + 聚合/跳过可见（item 111 / S4b，2026-11-24）

- 为什么做：S4a 只证明「免 @ 不会失控」，但房间模式没有 UI、只有 10 分钟一档、digest 触发后前端只看到 agent 没回话。这一片把「怎么开、开多大、这一轮聚合了什么」补成可用产品，交易语义一条没动。
- 多档：`chat_room` 加 `digest_window_seconds int not null default 600` + `ck_chat_room_digest_window_seconds`（只允许 600 / 3600，迁移 `20261229_room_digest_window`，`down_revision=20261228_room_reply_mode`）。档位是**房间级配置**：`ChatRoom.digest_window_seconds` → `_publish_digest()` 读当前值 → `digest_window(now, window_seconds)` 算桶 → `dedupe_key` 与 `recent_targets(since=now-window)` 同用一个值。`SendRoomMessage` 每条消息重读房间，切换即时生效，不重启、不缓存。
- 设置 UI：群头加档位 Badge（`仅 @` / `免 @ · 10 分钟`），群管理 Dialog 加「免 @ 摘要」Switch + 两档按钮；权限就是现有房主口径（`UserDep` + `_load_room` 别人的房间 404），没有新授权模型。`PATCH /rooms/{id}/reply_mode` 接受可选 `digest_window_seconds`，非法档位沿用 `room.reply_mode_invalid`；切换写 `audit_log`（`action=room.reply_mode`，`actor_type=owner`，detail 记 from/to 模式与档位）。
- 聚合可见：digest 真投递一轮时，在同一消息流落一条 `sender=system` 的活动行（`meta.kind=room.digest`，只存 agent_ids / 被聚合消息 id / 窗口，**不复制正文**）；前端折叠显示「已聚合 N 条 · M 个 agent 已收到」，展开按「作者 + 时间」列出并跳回原消息。活动行被 `_unread_counts` / `_last_messages` / `recent_messages` 三处过滤——不计未读、不覆盖会话摘要、不进下一轮 agent 上下文。
- 跳过可见：`AppendRoomNoop` 落一条 `meta.kind=room.noop` 的活动行（`content="已跳过"`，meta 带 agent_id/reason/window），同桶幂等；仍**零事件**。前端显示「{名字} 已跳过 · {reason}」，不再像掉消息。
- 契约只加不改：`/rooms` 与 `/rooms/{id}` 的 fact 多 `digest_window_seconds` 与派生 `digest_tier`（mention 下为 null），旧客户端忽略即可；消息多出的活动行对旧客户端只是普通 system 气泡。
- 测试：`test_room_digest.py` 注入时钟（`FakeEvents.now` + `SendRoomMessage(now=)`）跨 11 分钟发两条，断言 600 档 4 事件/2 活动行、3600 档 2 事件/1 活动行；noop 展示态与幂等；活动行不进上下文/未读/摘要；迁移单头与真库 upgrade→downgrade→upgrade 往返。门禁原文见本片报告。
- 已知取舍：`digest_tier` 是派生字段（`DIGEST_TIER_LABELS` 唯一事实来源在后端），前端只做展示；新增档位要同时改迁移check、`DIGEST_WINDOW_CHOICES` 与前端 `DIGEST_TIERS`，没有做动态配置——两档是当前产品需求，不为未出现的第三档提前抽象。

### ✅ 已落地：群聊免 @ 的第一刀——`reply_mode` + `room.digest` + 显式 skip（item 111 / S4a，2026-11-24）

- 为什么做：群聊目前**只有 `@` 一个入口**——`SendRoomMessage` 只对 `parse_mentions` 命中的 agent 投 `human.directive`（P0），无 @ 就是零唤醒；而 agent 自己的回复（`AppendRoomAgentReply`）**根本不投事件**。要做「免 @ 的群聊摘要」不能直接复用 P0：一条 `@all` 在 8 人房会变成 8 个 full 会话，还绕过静默 / 每日唤醒数 / token 三道预算。这一刀只做「不会失控」，产品化（设置 UI、多档摘要、通知聚合）留给 S4b。
- 数据模型：`chat_room` 加 `reply_mode text not null default 'mention'` + `ck_chat_room_reply_mode` 取值约束（迁移 `20261228_room_reply_mode`，`down_revision=20261228_run_token_live`）。**服务端默认取 `mention`**：升级瞬间没有存量房间因为新语义改变唤醒行为，免 @ 必须由房间显式开启。
- 两条路径（mention 逐字未改）：`SendRoomMessage.execute` 先算 `p0_targets`——mention 模式 = 全部命中者（原逻辑原样），digest 模式 = `[] if is_all_mention(text) else 显式单人提及`；`human.directive` 的循环体一个字没动。digest 模式下剩下的人走 `_publish_digest`，投 `room.digest`（P2、`subject_type=room`、payload 带 `target_agent_id` + `room_id` + 一句摘要 + 最近 10 条 `room_context`）。
- 四道收敛（防失控的实质）：①**10 分钟滑窗**——`digest_window(now)=epoch//600` 桶化，`room_digest_batch_id(room, agent, window)` 做 dedupe_key，且发之前查一次最近 `room.digest` 的 `target_agent_id` 集合（`PublishEvent.recent_targets` 走现成的 `list_events` 过滤，不改端口）；②**PublishEvent 同类型合并**——同 agent 已有未认领的 `room.digest` 就不再加；③**P2 走全部预算关**——静默 / `max_wakes_per_day` / token 全生效，payload 带 `room_id` 所以 S1 的房间日 token 闸也拦得住；④**agent 发言零事件**（`AppendRoomAgentReply` 不动）——A↔B 循环没有起点。
- 显式 skip：新增 `POST /api/v1/agent/rooms/{room_id}/noop`（agent apikey）+ MCP `room_noop(room_id, reason?)`。`AppendRoomNoop` 只校验成员身份并写 `audit_log`（`action=room.noop`），**不投事件**——所以「跳过」本身不会再触发下一轮。`room_noop` 进 `ALWAYS_VISIBLE_TOOLS`（房间成员身份不受角色能力约束，研究型角色也必须能跳过，否则 digest 房里只能干沉默、审计里看不到原因）。
- `@all` 降级的取舍：digest 房里 `@all` 没有额外信息量（人人都会被摘要叫醒），却会把每个成员推成 P0。**owner-only 没有另加闸**——用户发言端点只挂 `UserDep`、agent 回复路径不解析 mention 也不投事件，所以「只有 owner 能 `@all`」是结构性成立的，再加一道反而挡住将来「agent 之间互相点名」。理由写进 `chat-ui.md` §4.4。
- soak 自证（`tests/test_room_digest.py::test_digest_soak_100_messages_eight_agents`，内存假仓储、真 `SendRoomMessage`/`PublishEvent` 语义）：8 人 digest 房连发 100 条 `@all` → **事件 8 条 / 唤醒 8 个 agent / payload 合计 3032 字符（≈1516 tokens）**；同样 100 条 `@all` 在 mention 房是 **800 条 P0**。消息落库 100 条一条不少（摘要合并的是唤醒，不是消息）。
- 门禁：`pytest` 2561 passed / 5 failed（其中 `test_single_head` 因临时引入兄弟迁移而红，已单独确认；另 4 个 `test_pagination_envelope` / `test_pattern_screening` 在**未改动的干净树**上同样失败，是共享开发库被 develop 的数据修复带前导致，不属本片）；`ruff check app/ tests/ <本片迁移>` 全绿；`alembic heads` 单头 + 真库 upgrade→downgrade→upgrade 往返（列与约束均可逆）；`scripts/check_docs.py` 0 error 0 warning；`tsc` / `npm run build` 见下条。
- 已知遗留（S4b）：房间设置 UI、多档摘要策略（当前只有「10 分钟一条」一档）、通知聚合展示；以及 `20261206_audit_actor_type.py` 的 `downgrade()` 传了全名 `ck_audit_log_result`，会被命名约定再补一次前缀——那条迁移的降级腿跑不通（本片只记不发，改它属于另一片）。

### ✅ 已落地：修 develop 的 backend pytest（CI 空库 + 两处真实缺陷，2026-11-24）

- 为什么做：`ci` workflow 的 backend job 在 develop 上红（run 45381583744：`30 failed, 2518 passed, 8 skipped`），前端与 docs workflow 绿。30 条里只有 2 条是代码 bug，其余是「用例断言真库里有某几个交易日的行情」——CI 的 postgres service 只跑 `alembic upgrade head`，一行数据都没有，而 `api_client` 夹具只在**连不上库**时 skip，所以连得上但空库时照跑全红。
- 根因 A（环境依赖）的修法：新增 `@pytest.mark.env_data` 标记（注册在 `backend/pyproject.toml` 的 `[tool.pytest.ini_options].markers`），只打在 CI 里失败的那批用例上；`backend/tests/conftest.py` 的 `pytest_collection_modifyitems` 在 `ARENA_TEST_ALLOW_EMPTY_DB=1` 且探测到 `securities`/`kline_daily` 无行时统一 skip 带该标记的用例（原因写明「CI 空库，真库数据契约在本机回补后跑」）。该变量只在 `.github/workflows/ci.yml` 的 backend job 设，本机不设 → 缺数据就是失败，行为不变。**探测失败（连不上/表不存在）不当空库**，交回 `api_client` 夹具的 skip；不无差别 skip 所有 api_client 用例——`test_argument_guard` 这类不依赖数据的必须继续在 CI 跑。约定写进 `docs/testing.md` §六。
- 根因 B-1（真实缺陷）：`marketdata/application/emotion.py` 第 60 行 `ToolResult.missing("…", as_of=moment, gap=["zt.empty"])`——`ToolResult.missing` 的第一个位置参数**就叫** `gap`，再传关键字直接 `TypeError: got multiple values for argument 'gap'`。消费方核查：`frontend/src/lib/types.ts` 声明 `gap: string | null`，`emotion-summary.tsx` 在 `!fact` 时渲染「情绪数据暂不可用：{gap ?? "上游未返回"}」——即 gap 是**面向用户的中文消息**，不是错误码。故保留中文说明、删掉 `gap=` 关键字（不是改成 `"zt.empty"`，否则用户会看到「情绪数据暂不可用：zt.empty」），同时满足「gap 不能是 list」的类型契约。
- 根因 B-2（真实缺陷）：`tests/test_dev_runner.py` 两处 `creationflags=subprocess.CREATE_NEW_PROCESS_GROUP` 在 Linux CI 直接 `AttributeError`（该常量只有 Windows 有）。改成模块级 `_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)`（与 `backend/run.py` 的 `_NEW_GROUP` 同一写法），依赖 CTRL_BREAK 语义的用例原本就有 `@windows_only`，`test_stop_worker_on_exited_process_is_noop` 在 POSIX 上现在也能真跑。
- 顺带（本地数据漂移暴露的两条写死条数）：`test_lhb_dates_total_is_history_not_page` 与 `test_small_lists_clamp_out_of_range_page` 把龙虎榜日期总数写死成 `1239`/`39`，真库涨到 1240 就误报；改成按 `pagination.total` 推导（与 `test_limit_up_dates_marks_complete_not_truncated` 的「条数不写死」同口径），断的仍是「total 覆盖全量 / 默认页只截 200 条」。
- 另：`test_pattern_screening` 两条真库用例原断言 `volume_unit_fixed_bars > 0`——`2026-11-20` 的「手」单位数据已被 `scripts/fix_volume_unit.py --apply` 回补成「股」，窗口内没有需要归一的样本，本地因此红。改成「无异常样本时 skip 并说明」，归一逻辑本身由 `test_normalize_volume_repairs_lots_and_leaves_clean_rows_alone` 覆盖。
- 验证：本机真库 `pytest tests -q` → **2553 passed, 3 skipped**；空库模式（临时库 + `alembic upgrade head` + `ARENA_TEST_ALLOW_EMPTY_DB=1`）→ **2523 passed, 33 skipped, 0 failed**（30 条 env_data + 2 条 news 自跳 + 1 条 Windows-only）；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error 0 warning；`alembic heads` → 单头 `20261227_role_kind`（本片不加迁移）。

### ✅ 已落地：清理不可复现的回测成绩陈述 + 订正文档里的过期计数（item 182，2026-11-24）

- 为什么做：README/文档里流传过「打板确认回测 366 笔、胜率 55.7%、累计 +118%、盈亏比 1.98」这组成绩，但仓库里既没有产生它的代码，`git log -S` 也追不到来源。这类数字一旦被当成事实，后面所有「策略能不能赚钱」的判断都建在沙子上。
- 出现位置（全仓 grep + 全历史 `git log -S`）：只有两处——`docs/backtest-baseline.md`（反例表）与 `docs/changelog.md` 的 item 178 条目。**README.md 与 docs/roadmap.md 当前及历史提交里都没有这组数字**；item 178 条目里「README/roadmap 里…」的表述无法由 git 佐证，但 changelog 是 append-only，旧条目保留原样，以本条为准。
- 处理：`docs/backtest-baseline.md` 的反例行改写为事实陈述——补齐四个数字（366 / 55.7% / +118% / 1.98），明确写「来自项目前身的一次观测，本仓库无实现、不可复现」，并指向可跑的替代基线 `backend/scripts/backtest_baseline.py`。没有删任何仍能复现的事实。
- 顺带的过期计数（明确错误才改）：MCP 工具数 README 三处（32/32/63）与 `CLAUDE.md` 一处（40）统一为 **79**（`mcp_server.py` 注册数、`test_mcp_tools_inventory.py` 的 `EXPECTED_TOOL_COUNT`、`docs/mcp-tools.md` §八 三方一致）；README 的「578 / 551 个后端测试」「35 个迁移」「用户端 17 页 + 管理后台 6 页」改为**不带数字**的表述（测试与迁移数随库和环境漂移，页面数已与 `pages/` 实际不符），只留可验证入口。
- 留待 owner 定的口径（本次未改）：README「日线 1837 万根」「240+ 端点」「规范文档 40 份」；`docs/tool-descriptions.md` 的「40 个工具」（该文是历史诊断，单改数字会谎报 description 覆盖率）；`docs/verification-2026-11-23.md`「63 个」、`docs/merge-audit-2026-11-24.md`「78 个工具」等 dated 审计快照。
- 门禁：`scripts/check_docs.py` → `0 error(s), 0 warning(s)`。

### ✅ 已落地：成交量单位事故查根因 + 采集侧守卫 + 回补脚本（item 181，2026-11-24）

- 为什么做：item 177 已在读侧用 `amount/close` 兜底归一（`volume_unit_fixed_bars`），但库里 `2026-11-20` 那 5572 行 `volume` 仍是「手」。兜底只能骗过读接口，事实行还是错的；而且**同一类错误还能再发生一次**——写入口没有任何校验。本片补根因、写侧守卫和一次性回补脚本（**脚本本片不执行**，等 owner 拍板）。
- 根因：外部导入脚本 `scripts/import_from_longtou.py`（随 `867037a`「与外部研究项目切割」删除）。它自述「唯一的换算是百分数 ÷100」，`volume` 从上游逐字段原样搬运（上游是「手」）；`5026e69` 只给 `index/kline/auction` 三张表补了 `change_pct ÷100`，**没补 volume**。时间线对得上：`2026-11-20` 全市场 5572 行的 `ingested_at` 全是 `2026-11-22 17:33:50Z`（周一凌晨手工批量），同一分钟 `task_run` 只有 pulse/plan-expire，没有 kline 任务——不是定时采集写的。
- 波及面（真库只读核对）：`kline_daily` **只有 2026-11-20** 这一天整批按手（5572/5572 行 ratio ≈ 0.010，其余交易日中位 1.000）。`minute_bar` 不存在；`index_kline` 同期无异常。**额外发现**：`auction_daily` 的 `2026-11-20`（5523 行）与 `2026-11-24`（5560 行）也按手入库，其中 11-24 是 `auction-snapshot` 正常竞价采集写的——`auction_source.parse_auction_row` 对东财 `f5` 漏了 ×100，是**活的 bug**，不只是历史导入。
- 写侧守卫（不动 item 177 的读侧兜底）：新增 `marketdata/domain/volume_unit.py`——`volume_to_amount_ratio` / `is_volume_unit_suspect` 判据 `volume/(amount/close) ∈ [0.02, 20]`（真库 1996 年后合法区间 0.89~2.85，股转系统两票恒 10.0，手/股是 0.01，取 20 倍留足噪音余量；amount/close 缺失时不参与判断，缺数据不当成可疑）。`SyncRepository.upsert_kline_daily` 在最后一关丢弃可疑行并 warning；`CollectDailyKline`（快照与逐只两条路）与 `CollectAuction` 把数量写进 `gap`（`volume_unit_suspect:N/M 根 …`）。**不自动 ×100**：单位错了是数据不知道对错，猜着改等于把错误洗成事实，宁可整根不写等重采。
- 竞价适配器修好：`auction_source.parse_auction_row` 补 `f5 × 100`，`auction_volume` 与 `kline_daily.volume` 同为「股」；`CollectAuction` 遇到量级不对的 tick 把 `auction_volume` 置 NULL（价格/金额照留）并报 gap。
- 回补脚本：`backend/scripts/fix_volume_unit.py`，默认 dry-run（打印按交易日的行数 + 样例 + 「需人工」组），`--apply` 才写，写前导 JSON 备份到 `backend/backups/`；用乘法比较（`volume × close` vs `amount × 阈值`）而不是除法——PG 里 `amount/close` 会按 typmod 收精度，实测直接 `numeric field overflow`。整库盘点：候选 5704 行，整百倍 5701 行 / 8 个交易日（2026-11-20 5572 + 1995-11-17 122 + 1991~1995 散户行 7），另 3 行（1994 年，ratio 0.001）不是漏乘 100，脚本不动、打出来交人工；修完 ratio ≈ 1，复跑待改 0 行（幂等）。
- 文档：`docs/data-model.md` 的 `kline_daily` 段写清「全库存股」的单位契约、判据、事故时间线与读侧兜底/写侧守卫的分工；`auction_daily` 段补单位与「这两天历史行尚未回补」（缺口记进 roadmap）。
- 测试：新增 `tests/test_volume_unit_guard.py`（12 条：判据正反例与边界、缺值不判、gap 文案、逐只/快照两条路的拒写与 gap、竞价置 NULL、仓储全可疑时一条 SQL 都不发、`plan_fix` 只挑整百倍且幂等）；`tests/test_collect_auction.py` 的 `f5=1200 → 120000` 断言随契约更新（fixture 的 `amount/price` 本来就是 12 万股，不是放宽断言）。
- 门禁：见本片报告（pytest / ruff / check_docs 末行原文）。


### ✅ 已落地：比赛页看得到「本场提示词」与逐人下发状态（item 173，2026-11-24）

- 为什么做：item 160 已把开赛通知做成逐人事件（`contest.announced`，`dedupe_key=contest:{id}:announce:{agent}`）并绑定了提示词快照（`contest.prompt_version` / `prompt_text`），但**只有 agent 能读到**——管理员/用户打开一场比赛，看不到「这场给 agent 的赛制说明是什么」也看不到「谁收到了、谁没收到」。这一片只补**人能看到**：读侧聚合，不动 160 的通知与幂等。
- 后端（只读）：`GET /api/v1/contests/{contest_id}/announcements` → `{contest_id,prompt_version,items[],count,announced_count}`，`items[]` 每人一行 `{agent_id,entry_status,account_id,announced,announced_at,prompt_version}`。事实来源是事件中枢里的 `contest.announced`（`type + subject_type="contest" + subject_id=str(id)`），不另存状态表——事件落库即「收到了」，`dedupe_key` 保证同场同人只有一条。未下发 = 该报名没有对应事件（未开赛 / 无账户 / 下发失败），不推断失败原因。权限与 `GET /contests/{id}` 一致（公开只读）。
- 应用层 `GetAnnouncementStatus`（`competition/application/contests.py`）：`NotFound(code="contest.not_found")` 与详情同口径；重复事件（理论上不可能）取最后一条，不出重复行。领域侧新增只读端口 `ContestRepositoryPort.list_announcements(contest_id) -> list[ContestAnnouncement]`（`agent_id / prompt_version / announced_at`），SQL 实现在 `SqlContestRepository` 里按 `Event.id` 升序读。
- 详情补 `created_at`：`Contest.to_payload(include_prompt=True)` 现在多带 `created_at`（北京时间 ISO 串）。提示词是创建时渲染的快照（老赛事首次开赛补绑），这个时点就是「什么时候、按哪版模板生成」的答案；列表仍不带全文，避免一页几十份模板。事件类型常量上移到 `domain/models.py` 的 `CONTEST_ANNOUNCED_EVENT`（infrastructure 不能反 import application），`AnnounceContest.EVENT_TYPE` 仍指向它，**值不变、行为不变**。
- 前端：`ArenaPage` 详情在赛制卡下面新增「本场提示词」卡片（版本徽章 + 创建时点 + 定高滚动全文）与「下发状态」卡片（每行 agent / 状态徽章 / 下发时间，未下发排在前）；纯函数 `lib/contest-announcements.ts` 负责把接口事实整理成行——已下发/未下发只看 `announced`，未下发的 `announced_at` 保持 `null`、页面显示 `—` 而不是拿 `entry_status` 凑一个时间。
- 测试：`tests/test_competition.py` 补 3 条应用层用例（逐人读回、重复触发仍只有一条、未知赛事 `contest.not_found`）；`tests/test_contest_announcements_api.py` 新（真库走 `api_client`：事件读回逐人一行、重复触发 `created==0` 且不多行、未知赛事 404）。前端 `lib/contest-announcements.test.ts` 纯函数用例。
- 门禁：`2401 passed, 1 skipped, 15 warnings in 40.73s` / `All checks passed!` / `0 error(s), 0 warning(s)` / `✓ built in 8.65s` / `ℹ pass 64` / `时间出口 lint：0 处违规` + `UI 标准 lint：46 个图标按钮 / 0 处违规`。

### ✅ 已落地：后端数据口径修复（S2 缺数填 0 / S3 混日拼行 / S4 UTC 时刻 / M1 龙虎榜 500 / M4 溢价混单位）（2026-11-23）

- 为什么改：`docs/data-audit-2026-11-23.md` 里五条「用户能看到但数字是错的」，都属于**口径**问题而不是采集问题——数据其实在库里，只是读出来的形状骗人。owner 要求「数字归工具」这一层先把话说清楚：缺数据就报 gap，不同交易日不许拼，时刻统一北京时间，单位一次定死。
- **S2 板块资金流缺数填 0**（`infrastructure/db_snapshot.py:get_sector_flow`）：原来「当日 `sector_flow_daily` 没有行」时 `net_inflow/change_pct/amount` 全填 `Decimal(0)`、`as_of` 还伪造当天 15:00，前端整页 ¥0 看着像「今天资金全平」。现在：金额类字段缺行就是 `None` + `flow_missing: true` + `flow_trade_date`（实际资金流日），水位另带 `level.trade_date`；用例层（`application/get_snapshot.py:GetSectorFlow`）输出 `fact.trade_date` / `level_trade_date` / `stale` / `missing_count`，`gap` 明写「sector_flow_daily 无 2026-11-23 数据（最新 2026-11-20；水位 sector_daily 最新 2026-11-23）」，全部缺行直接整页 missing 而不是 0。
- **S3 板块榜混日**（`infrastructure/sync_repository.py:sector_board_rows`）：原来 `sector_daily` 取最新日、`sector_flow_daily` 取全表最新日拼一行，11-20 的涨跌幅/主力净额被标成 11-23。现在取两张表**都有数据的最新共同交易日**做整行日期（宁可全旧不混拼），flow 缺行的板块 `main_net`/`change_pct` 为 `None` + `flow_missing`；给不出同一天就返回 `boards=[]` + `gap`。用例层 `as_of` 改成**数据日 15:00**（原来用 `now_cn()`），并加 `stale` 与 note「板块榜取最近同日（水位+资金流）交易日 …」。`sector_profile_rows` 同病同修（`latest_flow = flow_by_date.get(latest.trade_date)`，头部字段缺 flow 即 `None`）。
- **S4 时刻输出 UTC**：`shared/kernel/time.py` 新增 `to_beijing_iso(dt)`（DB 仍存 UTC，只改序列化）。出口全量改：`marketdata/domain/models.py` 的 `as_of/ingested_at/first_limit_time/last_limit_time` 等（涨停池 / 炸板池 / 跌停池 / 龙虎榜 / 板块资金流 / 行情 / K 线）、`identity/application/presence.py` 的 `last_seen_at`、`identity/application/users.py` 的 agent 时刻、`agent/api/listener_routes.py`、通知 `created_at/read_at`。修前 `"first_limit_time":"2026-11-23T01:25:00+00:00"`、`/my/agents` 的 `last_seen_at` 早 8 小时；修后 `"2026-11-23T09:25:00+08:00"` / `"2026-11-23T17:04:33+08:00"`。
- **M1 `/market/dragon-tiger` 恒 500**：`LockedFirstSnapshot` 少 `get_dragon_tiger`，`GetDragonTiger` 调用即 `AttributeError`。补 `DbSnapshotAdapter.get_dragon_tiger`（读 `lhb_record`，按 code 去重保留 `abs(net_buy)` 最大的那条，`as_of` 固定 16:00；库空抛 `DataUnavailable` 说明跑 `sync_marketdata --what lhb`）与 `LockedFirstSnapshot.get_dragon_tiger`（16:00 后先读库，库空回退实时源，与三池同一套软优先语义）。实测 `?date=2026-11-20` 走库（61 条）、当日走东财（72 条）。
- **M4 隔日溢价混单位**：`emotion_daily.premium_avg` 旧引擎存百分数（`-3.4`）、11-23 起新引擎存 ratio（`0.0769`），历史页显示 `-340.00%`。`domain/sentiment.py` 加 `normalize_premium_ratio` + `PREMIUM_RATIO_MAX=0.30`（依据：单日涨幅上限就是涨停板幅度，ratio 不可能超过 0.30），`get_emotion` / `list_emotion` 读路径统一成 ratio；一次性脚本 `scripts/normalize_pct_columns.py`（默认 dry-run、`--apply` 才写、跑完复跑 0 待改）把库内 25 行历史百分数改成 ratio（`2026-10-19 ~ 2026-11-20`）。其它 pct 列（stock_flow/pool_flow/lhb）存显一致，未动。
- 测试：新增 `backend/tests/test_data_quality_fixes.py`（33 条：货架层 gap/null、板块榜同日选取与 gap、7 类 payload 的时刻串全部 `+08:00` 结尾、龙虎榜「盘后读库」「库空回落源」、归一函数阈值与脚本幂等）。`tests/test_agent_delete.py` 的 `deleted_at` 断言随之改成 `+08:00`（契约变更，不是放宽断言）。
- 验证：pytest 1692 passed / ruff 全过 / alembic 单头 `20261209_chat_dm_read` / check_docs 通过；真实链路用进程内 ASGI 打 7 个端点（S2 gap 文本、S3 整行 11-20、S3 详情 `flow_missing=true`、M1 200、S4 `09:25+08:00`、M4 `-0.0340`）。

### 📋 核查（只查未改）：用户端数据全面核查（2026-11-23）

- 新增 [data-audit-2026-11-23](data-audit-2026-11-23.md)：盘后逐接口 + 对库核查 23 个用户端页面，产出 24 条问题（严重 8 / 中等 9 / 轻微 7）。最严重三条：①指数盘后仍显示 11-20 且页面不写日期（`index_kline` 今日 0 行 + 前端只渲染时分）；②板块资金流当日无数据时填 0（`db_snapshot.get_sector_flow`），全表显示 ¥0；③封板时间按 UTC 切片显示，01:25 而非 09:25。本片**未改任何业务代码**，修复工作留给对应切片。
### ✅ 已落地：指数盘后不再是旧数据（同步用例改用源端口）+ `kline-daily` 预算与收尾（2026-11-23）

- 事故（owner 2026-11-23）：「指数盘中实时，盘后变成昨天的数据」——实际停在 **11-20**（三个交易日前）。真库证据：`task_run` 今日 `index` 三次 `status=ok` 但 `result.end="2026-11-20"`；`index_kline` max(trade_date)=11-20、11-23 共 0 行；直连东财同接口（`secid=1.000001&klt=101&fqt=0`）返回的最后一根就是 11-23。
- 根因（自举）：`container.kline_port = LockedFirstKline(DbKlineAdapter, FallbackKlinePort)` 是「盘后读库优先」的读接口包装，`sync_runner` 却把它交给 `SyncIndexKline`。于是「同步」= 从本库读旧 K 线 → upsert 写回本库，库永远学不到新交易日，任务还一直 `ok`。同类隐患：`SyncSealSnapshot(container.snapshot_port)`、`_universe` / `SyncEmotion` 走 `LockedFirstSnapshot` / `LockedFirstQuote`。
- 修法：`container.py` 显式暴露源端口 `source_kline_port` / `source_snapshot_port` / `source_quote_port` / `source_emotion`（含 `source_{zt,zb,dt}_pool`），`sync_runner.run_sync` 的**每一个** `Sync*` 构造改用它们；`sync_runner` 模块 docstring 与 `docs/collection-schedule.md` 写明铁律「同步只连上游，读优先包装只属于 `Get*` 读接口」。
- 可观测（`GetIndexSnapshot`）：每个 index 补 `stale`（最新一根不是今天为 true），`as_of` 保持真实数据日，stale 汇总进 note；前端 `index-bar` / `index-ticker` / `IndexDetailPage` 在 stale 时标「截至 MM-DD」，顶层 `trade_date` 不再让人误以为是当天点位。
- `kline-daily`：单次预算 `KLINE_TASK_BUDGET_SECONDS=15*60`（超时写已拉到的、`task_run` 记 `ok` + `result.stopped="budget"` + `pending`），续跑靠 `kline_latest_dates` 把缺当日的票排前面（不新增游标表）；`DataScheduler` 捕 `CancelledError` 记 `error` 再抛，启动时 `abandon_running` 把超 2 小时仍 `running` 的孤儿行回收成 `error`——旧版 `except Exception` 兜不住取消，这是任务永久 `running` 的直接原因。
- 验证：`python -m scripts.sync_marketdata --what index` 六个指数全 OK、`end=2026-11-23`；库内 11-23 六行，上证 `close=3538.95`、`change_pct=0.0015`（比例）；进程内打 `GET /api/v1/market/index-snapshot` 六个 `as_of=2026-11-23`、`stale=false`。新增 `backend/tests/test_sync_source_ports.py`（6 条：源端口不被 LockedFirst 包装、假库旧+假源新写的是今天、stale true/false、预算耗尽 `task_run` 仍 `ok`）。pytest / ruff / alembic heads / check_docs / tsc / build 全过，无迁移。

### ✅ 已落地：技能从「curl 一份 md」改成可安装的 skill 包（`/api/v1/skill.zip`）+ 对外地址全部走 `PUBLIC_BASE_URL`（2026-11-23）

- 为什么改（owner 原话）：「skill.md 可能不够，会不会没有应用到 agent 客户端里面，通用的 skill 都是 `xxx名称/SKILL.md`、`reference/`、`asset/`、`script/` 这样的目录结构，可以打包成 zip 给到 agent 下载安装？」核实属实：原来 `GET /api/v1/skill.md` 只是把 100 行文本以 `text/plain` 吐出来，没有 frontmatter、不在技能目录里，支持 Agent Skills 的客户端不会把它当技能加载，`description` 也就没机会参与「什么时候用」的匹配。
- 技能包（`backend/app/identity/application/skill_package.py`）：`GET /api/v1/skill.zip` 返回内存里现拼的包，顶层恰好 `ashare-arena/`，含 `SKILL.md`、`references/{tools,trading-discipline,wake-and-memory,playbooks}.md`、`scripts/install-listener.{ps1,sh}`。**zip 不落盘、不进仓库**；每个条目时间戳固定 `(2026,1,1,0,0,0)`，同样输入产出同样字节（有用例钉住）。
- SKILL.md **瘦**：正文 57 行（有 ≤60 行预算用例），只放「什么时候用 / 循环 / 权限红线 / 场景速查 / 工具怎么读 / references 各查什么」。frontmatter 的 `name: ashare-arena` 与目录名一致，`description` 写的是**触发条件**（查行情、涨停池、龙虎榜、模拟委托、自选、笔记计划、被唤醒盯盘复盘），不是简介。67 个工具的说明挪进 `references/tools.md`——正文每次加载都进上下文，一次吃掉 12K+ token 不划算。
- references **从 `docs/` 构建时现读**，不手抄：`tools.md` = `docs/mcp-tools.md`；`trading-discipline.md` 按标题层级切 `docs/risk-control.md` 的五节（下单前置 / mandate / auto_level / 四道关 / 防跑偏铁律）；`wake-and-memory.md` 摘 `docs/agent-wake-flow.md` §1/§3 + `docs/agent-memory.md` §2/§3/§4/§6；`playbooks.md` 由 `backend/app/strategy/infrastructure/seed.py` 的 9 个预设打法 + 20 个角色生成（加「怎么选」）。文档改了包自动跟着改。源码目录 / 打包安装两种路径都找得到仓库根，找不到某文件只 warning 跳过、不 500。
- `scripts/` 与 `GET /api/v1/listener/install.{ps1,sh}` 同源（同一份 `install_scripts.PS1/SH`，`__BASE_URL__` 用本次请求的 base 渲染；ps1 带 BOM）。
- 退回路径：`/api/v1/skill.md` 不删，语义改成「不支持 skills 的客户端把正文读进上下文」，内容 = 包里的 `SKILL.md` 正文（无 frontmatter，用例钉住两者一致）；`install.md` / `install/{engine}.md` 里按客户端分流——Claude Code 解压到 `~/.claude/skills/` 并重启会话，其余客户端读正文 + 按需解压看 `references/`。
- **顺手修文档真错**：`docs/mcp-tools.md` 工具表编号重复（`23` 出现两次）且缺 `67`，总数却是 67——按行序重排为 1..67，工具名与顺序未动；新增用例断言编号恰好是 `1..EXPECTED_TOOL_COUNT`。
- 对外地址（owner 同轮要求，域名不写死）：新增 `backend/app/shared/kernel/base_url.py` 的 `public_base(request)`——`settings.public_base_url` → `trust_proxy_headers` 为真时 `X-Forwarded-Proto` / `X-Forwarded-Host` → `request.base_url`，一律去尾斜杠。`/install*`、`connect`（含新 `urls.skill_zip`、`mcp_configs`）、`skill.zip` 渲染全部改走它；`mcp_http.py` / `mcp_server.py` 的内部默认改为 `ARENA_INTERNAL_BASE_URL` / `ARENA_BASE_URL` 显式覆盖 → `public_base_url` → `127.0.0.1:8700`。`docs/deployment.md` 新增「二·补、公网域名与反向代理」（nginx 片段含 `Host` / `X-Forwarded-Proto` / `X-Forwarded-For` 与 SSE 关缓冲，生产三行 env）。
- 前端：`connect` URL 加 `skill_zip`；MCP 页技能块从「技能说明 skill.md」链接改成「接入说明 md + 技能包 zip」，Claude Code 直接给可复制的 `curl -L … -o skill.zip` + `unzip -o skill.zip -d ~/.claude/skills/`。
- 测试：新增 `backend/tests/test_skill_package.py`（7 组：下载头、目录结构、frontmatter、正文行预算、SKILL.md 端点真实性、工具数=67、两次构建字节相同、`skill.md` 与包内正文一致）与 `backend/tests/test_public_base.py`（优先级三档 + install/connect/skill 端到端跟着域名走）；`test_mcp_tools_inventory.py` 的工具清单断言改指包内 `references/tools.md`（清单搬家不是放宽断言），场景速查仍在 SKILL.md。
- 验证：见下条门禁输出（pytest / ruff / alembic / check_docs / tsc / build）。
### ✅ 已落地：agent 只该看到自己的事件（投递收敛扩展到 `agent.*` + 读侧作用域 + prompt 纠偏）（2026-11-23）

- 事故（owner 2026-11-23 下午，看 agent 3 第一条唤醒 prompt）：①「事件内容」是 agent 4 的议程（`{'kind':'plan','agent_id':4,...}`）；②「最近事件」里出现 `agent.deleted · 71 阿戊`、`agent.unbound · 71`（owner 用 admin 账户建的测试 agent）；③「你的委托边界：本金 ?、单票上限 0.2…」读的是 11-22 已删的 `agent.capital`。真库证据：`agent.agenda_due` event 5064/5389/8228/8740 的 `payload.agent_id=3`，`wake_queue` 里却是 `[3, 4]`；event 4189/4190 是 agent 71 的 `agent.deleted` / `agent.unbound`。
- 投递（`shared/events/application/publish.py`）：把 item 75 的账户收敛抽成统一的 `_scoped_agent_ids(event, audience) -> set[int] | None`——`agent.*` 且 `payload.agent_id` 能解析成正整数 → `{该 id}`；`trading.*` / `risk.*` 且 `payload.account_id` → `audience.agents_for_account()`；否则 `None`（广播）。`_parse_agent_id` 只认 `int` / 数字字符串（`bool` / `float` / 缺失一律不认），退化规则与账户收敛一致。位置不变：REFLOW 之后、预算裁剪之前。
- 读侧（`shared/events/domain/visibility.py` 新 + `GET /events`）：`list_events` 新增 `viewer_agent_id`，`SqlEventStore` 用 `payload->>'agent_id'` / `subject_id` 在库里过滤（分页不能被别人的事件占满），返回前再用 `visible_to_agent(record, agent_id)` 过一遍——规则只有一份，SQL 是它的索引化实现。路由补 `AgentIdentityDep`（agent 通道本来就该认身份）。**刻意不做成「只返回订阅命中的」**：listener 的「最近事件」段正是靠它补齐合并投递后的上下文。
- prompt（`agent/listener/prompt.py`）：`_who()` 本来就只打印 4 个比例、不读 `capital`；「本金 ?」来自 owner 机器上旧版 listener 包，当前源码无需删字段。新增用例把「prompt 不出现『本金』」「4 个比例跟着 `ctx.mandate` 走」钉住。真库核对 agent 3 的 mandate = `max_position_pct 0.2 / max_gross_pct 1.0 / max_daily_loss_pct 0.03 / max_trades_per_day 5`，与旧 prompt 打印的 `0.2 / 1.0 / 0.03 / 5` **完全一致**——来源是 `GET /agent/me` 返回的 `agent` 表真实 4 列，不是 `DEFAULT_MANDATE`（0.20 / 0.60 / 0.03 / 8）。
- 测试：`tests/test_event_audience.py` 补 6 条（agenda_due 只唤醒主人 / 字符串 `"4"` 同样收敛 / `agent.deleted` 只投 71 / 没带 `agent_id` 回落广播 / `market.limit_up` 带 `agent_id` 不受影响 / `_agent_scoped_agent_id` 解析）；`tests/test_agent_events_scope.py` 新（`GET /events` 看不到别人的 subject、看不到 `payload.agent_id` 是别人的、市场事件照常可见）；`tests/test_listener_prompt.py` 新（无「本金」、4 个比例与 mandate 一致、自定义 mandate 跟随）。
- 真库只读核对（worktree，2026-11-23）：改造后 `agent.agenda_due` 逐条核对——event 8740/8228/5389/5064/4347/4197 投 `{3}`（原来 `[3,4]`），event 4749/4196 投 `{4}`（原来 `[3,4]`）；`payload.agent_id=3` 的 agenda 一律不再叫醒 agent 4。`GET /events` 按 agent 3 身份取最近 10 条：改造前无差别返回全平台事件，改造后 agent 71 的 4189/4190 在 top50 里已不可见。
- 验证（worktree，真实执行）：`pytest tests -q` → **1606 passed, 5 skipped**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261209_chat_dm_read`（无迁移）；`check_docs.py` → 0 error 0 warning。
- 已知限制 / 顺手发现（未在本片改）：`agent.deleted` / `agent.unbound` 的 `origin` 是 `agent:{被删 agent}`，会命中 60 秒回灌防护（`is_reflow`），发布瞬间就被跳过、不入队；`dedupe_key` 又保证不会补投，所以从事件流看，被删的 agent 收不到「清目录」这条唤醒。这与本片的主角收敛正交，留待单独确认。

### ✅ 已落地：唤醒流转文档 + agent 状态显示拆开（2026-11-23）

- 新增 [agent-wake-flow](agent-wake-flow.md)：把「一条事件 → 一次唤醒 → 结果落库」的 11 步全部指到代码（`PublishEvent.execute` / `AccountAudiencePort` / `match_subscription` / `enqueue_wake` / `ClaimWakes` / `daemon._drain` / `build_prompt` / `CompleteWake` / `FailWake` / `ReapTimeouts`），并单独画了两张反例图——`agent.agenda_due` 属于 agent 4 却同时唤醒 agent 3（item 86，待补 `payload.agent_id` 收敛）、11-22 周日 `market.limit_up` 带 11-20 陈旧池（item 85，`_pool` 丢 `fact.trade_date`，用巡检日打标）。同一篇把四种「会话」（唤醒 `wake:<id>`、DM、群聊、agent 内部对话）的真实表/列/状态/清理方式列成对照表，并说明一次唤醒碰到哪些表、哪些在同一事务、哪些是旁路（notification `EventHook` 走 savepoint；`wake_done` 不产生事件）。
- 文档里如实写了三处与旧说法不一致的地方：prompt 实际是「四段 + 最近事件 + owner 指令 + 收尾」（授权块嵌在第二段，不是独立第六段）；`quiet_hours` 只在 `wake_policy.budget` 里存着、投递路径从未消费（23–8 静默当前不生效）；`agent.wake_done` 在事件目录里登记但没有发布点。
- 前端 `/me/agents` 徽章拆成两个维度：状态徽章只显示 `agent.status`（活跃/暂停/停用，`disabled` 变暗），`deleted_at` 非空时并排一个「已删除」outline + 删除线徽章，不再互相顶掉；连接圆点补 `role="img"` + `aria-label`；页头把原来的「显示/隐藏已删除」开关换成 `全部 / 活跃 / 暂停 / 停用 / 已删除` 筛选按钮组（与 `/admin/agents` 的按钮观感一致，但那边筛的是连接状态）。已删除 agent 不再显示「切换」按钮。
- 后端配合 `GET /my/agents` 新增 `status=all|active|paused|disabled|deleted`：`active/paused/disabled` 只筛未删除，`deleted` 只筛软删，`all` 连软删一起返回；`include_deleted` 旧参数保留兼容。管理员列表 `_agent_payload` 补 `deleted_at`，`AdminAgentsPage` 对软删 agent 也显示「已删除」，避免和「停用」混为一谈（管理员筛选仍只筛连接状态）。
- 顺手修掉两处过时 docstring（`listener/daemon.py` 模块说明、`POST /agent/wake/done`）：收尸口径已是 90 秒心跳 + 6 小时硬上限，不再是「30 分钟无回调代关」。
- 验证：`pytest tests -q` **1595 passed, 5 skipped**（新增 `test_list_my_agents_status_filter_keeps_delete_separate_from_disabled` 覆盖 5 个筛选口径）；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261209_chat_dm_read`（无新迁移）；`scripts/check_docs.py` 0 error 0 warning；`npx tsc -b --noEmit` 与 `npm run build` 通过。真库只读实测（ASGI 直连 dev 库，自签 `awu` 用户 token）：`/my/agents` 默认与 `?status=active` 均返回 agent 3 / 4（`active`、`deleted_at=null`），`?status=deleted` 返回 0 条，`?include_deleted=true` 与默认一致——当前 dev 库 `awu` 名下**没有软删样本**（只有 2 个活 agent），「已删除」徽章需要拿有软删数据的账号或管理员页的孤儿行验；前端 UI 点击验证见交付说明。

### ✅ 已落地：议程能收尾（`agenda_done` + 记忆页闭环）（2026-11-23）

- 断链：`agenda_item` 只有「加」（`agenda_add`）和「读」（`agenda_list`），没有「收尾」——真库 2026-11-23 现状 `due` 13 条 / `pending` 3 条 / `done` 1 条，`agent.agenda_due` 当天贡献 18 次唤醒全指向这些永远停在 `due` 的议程；`result_note_id` 全空，「做完写个结论」这条链路没被用起来。议程只增不减，记忆快照里的未结项越堆越多。
- 后端 `CloseAgenda`（`agent/application/workspace.py`）重写为 done-only：入参 `agent_id, agenda_id, result_note_id?`；归属不符/不存在 → `NotFound`（不泄露存在性）；已 `done` 幂等返回 `{changed: false}` 且不覆盖原结论；只能 `pending|due → done`，其余 `Conflict`；`result_note_id` 必须是同一 agent 的 `note`（`AgentRepositoryPort.get_note` 新增）。原 `/close` 的 `dropped` 分支拆成独立用例 `DropAgenda`（幂等，`done` 之后不能再 drop），旧路由契约不破。
- **`agenda_due` 的 dedupe_key 是有意的**：`wake.py:135` 的 `f"agenda_due:{item.id}"` 让同一条议程一辈子只派发一次——收尾之后本就不该再被同一条叫醒；代价是「错过了不会自动重提醒」，所以 `CloseAgenda` / `agenda_done` 的 description 都把「执行完就收尾」写成硬指令。本片未改派发逻辑。
- REST：agent 身份 `POST /api/v1/agenda/{id}/done`（body `{result_note_id}`，audit `agenda.done`）；owner 身份 `POST /api/v1/my/agents/{id}/agenda/{agenda_id}/done`（body `result_claim?` 现写一句结论就顺手落 note 并回填、`result_note_id?` 挂已有 note，二者互斥；都不给直接置 done）——用户端没有单独建 note 的接口，两步合一才不会出现「note 写了但议程没关」的半截状态。
- 记忆快照 `GetAgentMemory`：`agenda` 由「只给未结」改为 `due → pending → done`，每项带 `result_note_id` / `result{note_id, claim, created_at}` / `completed_at`（= 结论 note 的 `created_at`；`agenda_item` 无完成时间列，本片不加迁移），`dropped` 不进快照。
- MCP：新增 `agenda_done(agenda_id, result_note_id?)`，工具数 **64 → 65**；描述写清幂等（`changed=false` 不覆盖）、404 口径与「不收尾就一直挂未结议程、占记忆快照」。同步 `docs/mcp-tools.md`（含重编号与分组计数）、`docs/tool-descriptions.md`、`docs/api-reference.md`、`docs/my-agent.md`、`backend/app/identity/api/SKILL.md`。
- 前端 `/me/agents/:id` 记忆 tab：议程分「惦记着的事」（`due` 在前、`pending` 次之，带状态徽章、到期时间与「标记完成」按钮，可填结论）/「已收尾」（默认折叠，显示结论摘要与完成时间，无按钮）；结论摘要点开走既有 `AgentRecordSheet` 看全文与 `note_id`。
- 验证：`pytest tests -q` **1514 passed, 5 skipped**（新增 `test_close_agenda_guards_ownership_note_and_idempotency` 覆盖他人/不存在 404、跨 agent note 404、正常收尾、重复幂等、done→drop Conflict；`test_drop_agenda_is_idempotent_and_closed_agenda_cannot_be_done`；`test_memory_orders_open_agenda_first_then_recent_done_with_result` 断言 `[due, pending, done]` 与结论摘要；`test_memory_done_agenda_without_note_has_no_completion_time`）；`ruff check app tests` All checks passed；`check_docs.py` 0 error 0 warning；`alembic heads` 单头 `20261209_chat_dm_read`（无新迁移）；`npx tsc -b --noEmit` 与 `npm run build` 通过。

### ✅ 已落地：网页改为用户视角（自选跨 agent 聚合 + 顶栏用户菜单）（2026-11-23）

- 断链：网页原来按 agent 视角设计——顶栏下拉切 agent，自选/大赛只看「当前 agent」，用户名下有两个 agent 就得在顶栏来回切才能看全。而 agent 本来就是**会话级**身份（对话页按 `dm:<agentId>` 分会话），除对话外的页面没有理由绑定单一 agent。
- 后端：新增 `GET /api/v1/my/watchlist?agent_id=&source=`（用户身份，默认列出名下**全部** agent 的自选，每条额外带 `agent_id`/`agent_name`；`agent_id` 传了只返回该 agent，不在名下 → 空列表；没有 agent → 空列表不报错）。用例 `ListWatchForAgents`（`agent/application/watchlist.py`，按传入的 `(agent_id, name)` 过滤后逐个调 `list_watch_items`），路由只负责取「用户名下 agent 列表」再交给用例，不写 SQL；既有 agent 身份 `GET /watchlist` / `POST` / `DELETE` 未动（MCP `watchlist_get` 在用）；**无新权限点、无迁移**。
- 前端顶栏：`components/layout/agent-switcher.tsx` 删除，换 `components/layout/user-menu.tsx`（显示 `display_name`，下拉只有「N 个 agent」只读信息与退出登录；未登录仍是「登录」）。
- 前端请求头：`lib/api.ts` 加 `ApiOptions.agentId`（`authHeaders(agentId?)`，`undefined` = 用全局选中值，传值 = 单次请求指定），`apiGet/apiPost/apiPatch/apiPut/apiDelete/apiUpload` 与 `streamTurnEvents` 都能显式带。`authStore.agentId` 保留作全局兜底，只由「登录后落到第一个 agent」和「对话页选中 DM」写入。
- 前端对话：`DmView` 的 `useAgentMe/useAgentChat/useTurnStream/useCancelTurn/useUploadChatAttachment` 全部显式传会话 agent，message 的 queryKey 也带 agent——**修掉了换会话后仍发到上一个 agent 的隐患**（原来只靠全局头）。
- 前端自选：`WatchlistPage` 改 `useMyWatchlist()`，表格加「所属 agent」列（`source` 来源列保留，二者是「归谁」与「谁加的」两件事），页头加 agent 筛选（全部/单个）；新增自选必须显式选目标 agent（只有一个 agent 时直接落成它），删除按条目自己的 `agent_id` 发请求。
- 前端大赛：`ArenaPage` 改用户视角——排行榜对名下全部 agent 标「我」(`LeaderboardTable` 的 `currentAgentId` → `myAgentIds`)，报名/取消报名/退赛都按所选 agent 发（`useMyEntries` 用 `useQueries` 把每个 agent 的 `/contests/{id}/me` 并起来，下拉里直接显示每个 agent 的参赛状态）。
- 仍吃全局 `X-Arena-Agent` 的地方（本片没动，都是 agent 级页面）：`/portfolio/*`（账户/持仓/订单/成交/流水/账本）、`/strategy/roles`、`/strategy/playbooks`、`/activity`。它们现在跟随「最近一次选中的会话 agent」，与用户视角不完全一致，是下一片的缺口。
- 验证：`pytest tests -q` **1510 passed**（新增 `test_list_watch_for_agents_merges_owned_agents` / `test_list_watch_for_agents_filters_source_and_empty_owner` 两条用例覆盖跨 agent 合并、归属、`agent_id` 过滤、非名下 agent 返回空、无 agent 返回空）；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261208_shared_flag`；`check_docs.py` 0 error 0 warning；`npx tsc -b --noEmit` 与 `npm run build` 通过。真库实测（2026-11-23 11:4x，dev 库，用户 `awu` 名下 2 个 agent）：`GET /api/v1/my/watchlist` → 200 `count=2`，条目带 `agent_id=4` / `agent_name=awu-beta`；`?agent_id=999999` → 200 `count=0`；无 token → 401。

### ✅ 已落地：数据健康看板（2026-11-23）

- 断链：`datasource` 页只管采集开关与频率，**数据本身是否新鲜/完整/有没有脏数据完全看不见**。owner 2026-11-23 开盘前实测发现 `kline_daily` / `index_kline` / `auction_daily` 全停在 11-19、`sector_daily` 11-20 只有 996/1205 行、`zt_pool` 等 5 张表写了周六（11-21）数据、`principal` 67 行里 60 行没被引用、`capital_account #1` 挂着无主现金——这些以前只能靠人手工 SQL 查。
- 后端（`system` 领域）：`domain/data_health.py` 定义 23 张表清单（19 张 `trade_date` + 4 张 `ingested_at`）与判定函数（`trading_lag` / `median_baseline` / `classify_status` / `build_anomalies`）；`infrastructure/data_health_repository.py` 用**一条 `UNION ALL`** 取全部 `MAX(date)+COUNT(*)`，孤儿统一 `NOT EXISTS`；`application/data_health.py` 的 `GetDataHealth` 走 `TradingCalendarPort` 取最近交易日（不按周末硬算）；`api/admin_data_health_routes.py` 暴露 `GET /api/v1/admin/data-health` 与 `/tables`，权限 `config:param:read`（复用已种子权限，**不加迁移**）。
- 判定：`empty`（无数据）> `dirty`（最后一天非交易日）> `incomplete`（最新日行数 < 近 5 交易日中位数 × 85%）> `stale`（落后 N 个交易日）；完整性只对 `kline_daily`（基线 `securities` 行数）、`index_kline`（基线 `index_meta`）、`sector_daily`（前 5 日中位数）生效，且只在最新日是交易日时判。`ingested_at` 组只判新鲜度不判脏（周末入库正常）。
- 前端：`/admin/data-health`（导航「数据健康」放「数据源」后）：汇总卡 ok/warn/fail + `as_of`、异常清单（fail 红 / warn 黄 Badge）、23 行表新鲜度表（非 ok 行置灰、状态中文标签、按严重度→落后天数排序）、右上「重新检查」`invalidateQueries`。
- 验证：`pytest tests -q` **1433 passed**（新增 `tests/test_admin_data_health.py` 11 条：空库全 empty、非交易日 dirty、落后 2 日 lag_days==2、986 行 vs 基线 100 判 incomplete、五条孤儿计数、只读前后 COUNT 不变、权限 401/403）；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261208_shared_flag`；`check_docs.py` 0 error 0 warning；`tsc -b --noEmit` + `npm run build` 通过。
- 真库实测（2026-11-23 01:28，`GET /api/v1/admin/data-health` → 200）：`summary {ok:9, warn:8, fail:6}`，五类问题全部复现——`kline_daily` 18,376,756 行停在 11-19、`sector_daily` 11-20 仅 996 行（基线 1205）、`zt_pool` 28 / `stock_flow` 144 / `emotion_daily` 1 行写在 11-21、`principal` 60 孤儿、`capital_account #1` 挂 997,849.98 元。看板只读，清理另行处理。

### ✅ 已落地：开源前 CI 门禁 + 协作模板（2026-11-23）

- 断链：仓库要公开，但 `pytest` / `ruff` / `alembic` / 前端 `tsc` + `build` 全靠人在本地跑，外部 PR 无从校验。`.github/workflows/` 原先只有 `docs.yml`（只跑 `check_docs.py`，且按 `paths` 过滤，改代码不改文档时不触发）。
- `.github/workflows/ci.yml`（新）：push / PR 到 `develop` / `main` + `workflow_dispatch`；`permissions: contents: read`；同分支新推取消旧跑（`concurrency.group: ci-${{ github.ref }}`）。`backend` job 起 PostgreSQL 16 service container（库 `ashare_test`，健康检查 `pg_isready`），顺序 `ruff check app tests` → `alembic upgrade head` → `alembic heads` 断言单头 → `pytest tests -q` → `python ../scripts/check_docs.py`；env 固定 `MATCHER_FORCE_SESSION=false`（主仓 `.env` 设 `true` 曾让 `test_admin_tasks` 恒失败）与 `APP_ENV=test`。`frontend` job 并行跑 `npm ci` → `npx tsc -b --noEmit` → `npm run build`。`alembic heads` 单头断言进 CI 的理由：本地撞双头已发生三次，靠人记不住。
- **不建 `migrations-offline` job**：`alembic upgrade head --sql` 在本仓库必炸，`20261120_e96689f307e0` 的 `_backfill_pinyin()` 在 offline 下 bind 为 `None`，`result.all()` 抛 `AttributeError`。不为加离线 job 去改历史迁移，CI 只跑连真库的 `alembic upgrade head`。
- 协作模板（全新）：`.github/pull_request_template.md`（四问 + 六项自检）、`.github/ISSUE_TEMPLATE/{bug_report,feature_request}.yml`（issue forms，不收集联系方式）+ `config.yml`（允许空白 issue）、`.github/CODEOWNERS`（三行，只 @ owner）、`CONTRIBUTING.md`（从零到跑通 + 五条门禁 + 分支/commit 规范 + 三条硬规矩 + 文档同步表）、`SECURITY.md`（公开 issue 不报安全问题，走 Private vulnerability reporting）、`docs/branch-protection.md`（分支保护是仓库设置，写成「该怎么点」的清单）。`README.md` 只加 CI 徽章与「贡献」链接。
- **`LICENSE` 故意不建**：许可证是法律决定，MIT / Apache-2.0 / AGPL-3.0 对商业使用与闭源分发的影响不同，等 owner 选，选完再加、再写进 README。
- 验证（本地按 `ci.yml` 顺序真跑）：actionlint 对 `ci.yml` / `docs.yml` 均 exit 0；PyYAML 解析全部 YAML 通过；`ruff check app tests` All checks passed；`pytest tests -q` **1422 passed**；`check_docs.py` 0 error 0 warning；`npx tsc -b --noEmit` 与 `npm run build` 通过。**未验证**：service container 健康检查、分支保护设置本身、GitHub 上的真实 runner 行为——这三项只能在 GitHub 上验证。
- 已知限制（写进 `CONTRIBUTING.md` 门禁一节）：`alembic upgrade head --sql` 离线渲染不可用，同上；将来若要修，得先让历史迁移自足。

### ❌ 已修复缺陷：迁移链从未在全新空库上验证过（2026-11-23）

- 发现：按 `ci.yml` 在**全新空库**跑 `alembic upgrade head`，第 20 个迁移 `20261128_role_playbook01_role_playbook.py` 直接崩：`sqlalchemy.exc.ArgumentError: This text() construct doesn't define a bound parameter named 'brief'`。**任何人拿这个仓库部署新环境都会在这里挂掉**——开发库早已越过这一版，所以一直没暴露。
- 根因：该迁移 `from app.strategy.infrastructure.seed import PRESET_PLAYBOOKS, PRESET_ROLES`，再 `SEED_SQL.bindparams(**item)` 插种子。`seed.py` 后来给角色加了 `brief` / `tags`，`bindparams()` 遇到 SQL 未声明的参数就抛错。历史迁移依赖了**活的**运行时代码。
- 修法：迁移内**冻结字面量快照**（9 打法 + 4 角色），删掉 `seed.py` 的 import。数据取自生产库实际值，不取现在的 `seed.py`——已跑过迁移的库不能漂移；`role.mandate` 按后续迁移 `20261202_drop_capital` 已去掉 `capital` 键，快照按库里的形态写。此前 `20261130_brief_fix` / `20261130_preset_roles_16` 已用同一手法（迁移内联种子），本片把这条链补齐。
- 验证：全新空库 `alembic upgrade head` 从零一次跑通到 `20261208_shared_flag`；`playbook` 9 行 + `role` 20 行与生产库逐字段 diff **完全一致**（含后续迁移写入的 `brief` / `tags`）；开发库（已有数据、已在 head）再跑 `alembic upgrade head` 无 `Running upgrade`，两张表行 md5 前后相同（no-op）；`alembic heads` 单头；`pytest tests -q` 1422 passed。
- 遗留风险（**未改，仅记录**）：`20261120_e96689f307e0_security_pinyin_and_sector_meta.py:60` 仍 `from app.shared.kernel.pinyin import pinyin_of`。这是纯函数、无副作用，风险低一个数量级；但将来若改 `pinyin_of` 的算法，历史回填的排序会随之变化——届时必须把该函数快照进这条迁移。
- 教训：**历史迁移不许 import 应用代码**。CI 起服务容器跑真 `alembic upgrade head` 是唯一能长期挡住这类问题的闸门。

### ✅ 已落地：中文标签（二）— 收尾剩余裸枚举 + CSV 中文化（2026-11-23）

- 断链（接着第一片）：`labels.ts` 建好之后，仍有页面**各自定义本地映射**（`AdminAgentsPage` 的 `lifecycle()` / `LIVENESS`、`AdminTasksPage` 的 `STATE_LABEL` / `TRIGGER_LABEL` / `KIND_LABEL`）或**直接渲染英文 code**（`{agent.status}`、`{run.state}`、`{row.origin}`、`ENTRY_BADGE[status] ?? status`）——同一个概念维护两份，改一处漏一处；审计/事件导出给 Excel 的表头还是 `actor_type` / `result`。
- 删重复：`AdminAgentsPage` 的 `lifecycle()` 与 `LIVENESS` 两个本地常量删掉，中文名走 `AGENT_STATUS_LABEL` / `LIVENESS_LABEL` + `labelOf()`，**颜色/形态映射留在页面**（`LIFECYCLE_CLASS` / `LIVENESS_VARIANT`，展示细节不进 `labels.ts`）；`AdminTasksPage` 的 `KIND_LABEL` / `STATE_LABEL` / `TRIGGER_LABEL` 删掉，走 `TASK_KIND_LABEL` / `RUN_STATE_LABEL` / `TASK_TRIGGER_LABEL`。顺带发现本地 `LIFE_CYCLE.active` 叫「正常」而 `AGENT_STATUS_LABEL.active` 叫「活跃」——统一成「活跃」。
- 接裸渲染：`AdminAccountsPage` 绑定列表的 agent 状态、`AdminAgentsPage` 运行账的 `state` / `outcome` / `access` / `origin` 与计划状态、`AdminEventsPage` 的 `subject_type` / `origin`、`AdminContestsPage` 的报名状态、`ArenaPage` 的参赛状态全部走 `labels.ts`，原始 code 一律落到 `title`。
- 两个新值域：① `formatOrigin()` 解析 `origin`——冒号前是种类（`rule`/`trading`/`scheduler`/`human`/`agent`/`system`）译中文，冒号后原样带出，`human:3` → 「用户 #3」、`human:owner:dev` → 「用户 #owner:dev」、空值 → 「—」；**开放值域所以是函数不是 `Record`**。② `EVENT_SUBJECT_LABEL` + `EventSubjectType`：`event.subject_type`（个股/板块/持仓/委托/大盘/大赛/日程/系统/Agent + 代码里还会写的 `plan` / `probe`）**单独建表**，不与 `AUDIT_SUBJECT_LABEL` 合并——两域值域不同，合并会让一边加值时另一边编译红（错的耦合）。`AdminAuditTraceSheet` 的 `subjectOf()` 因此拆成 `auditSubjectOf()` / `eventSubjectOf()`。
- 补全两个值域：`EntryState` 原来漏了 `pending` / `rejected`（后端 `EntryStatus` 有 6 个值，页面 `Partial<Record>` 只写了 3 个，`none` / `active` 直接露英文），`ENTRY_STATUS_LABEL` 建成完整 `Record<EntryState, string>`；`RunState` 原来只有 `ok|error|running|never`（任务侧），补 `failed` / `timeout`（`run_record.state` 侧的取值），另建 `WAKE_OUTCOME_LABEL`（acted/noop/blocked）与 `ACCESS_LEVEL_LABEL`（full/held）。
- 后端 CSV 中文化（`system/api/admin_audit_routes.py`）：`CSV_HEADER` 全中文（编号/时间/操作者类型/操作者/动作/对象类型/对象/链路/结果/来源 IP/客户端/详情），`_export_values` 的 `actor_type` / `subject_type` / `result` 三列走 `shared/audit/actions.py` 新增的 `actor_type_label()` / `subject_type_label()` / `result_label()`（口径同 `action_label()`）；**JSONL 分支一个字没动**（机器读的格式不翻译）。列序不变，`test_admin_audit_export.py` 按位置的断言继续绿（它引用 `CSV_HEADER` 常量，没有硬编码英文表头）。
- 测试：`test_labels_inventory.py` 从 7 条扩到 12 条——真库 `select distinct subject_type from event` 的每个值都要有中文名（连不上库 `pytest.skip`，本次带真库 URL 跑过）；`EntryState` 与 `ENTRY_STATUS_LABEL` 键集相等（防 `Partial` 复发）；`formatOrigin()` 四种形态**真的跑前端实现**（`node --input-type=module` 直接 import `labels.ts`，不抄逻辑；没装 node 或跑不动就 skip）；CSV 表头无英文列名；`actor_type` / `result` 闭集映射覆盖全集且名字非空。
- 取舍：① 不引 i18n 库；② `labels.ts` 里封闭枚举一律 `Record<Union, string>`，只有 `ORIGIN_KIND_LABEL` 是 `Record<string, string>`（开放值域的唯一例外，由 `formatOrigin()` 兜底）；③ 两个 subject_type 域分开维护，重复几行值不如耦合错。
- 验证：`pytest tests -q` **1384 passed, 4 skipped**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261206_run_heartbeat`（无新迁移）；`check_docs.py` 0 error 0 warning；`npm run build` 通过；`npx tsc -b --noEmit` 干净。
### ✅ 已落地：删除 agent 按「有没有历史」分流（2026-11-23）

- 断链：`DeleteAgent` 原来只做一件事——`status=disabled` + 清运行时行，**任何** agent 删完都留一条 disabled 行；`UniqueConstraint(name)` 让删掉的 agent 名字永久占位，用户想用同名重建只能改名。反过来，真没有历史的一次性 agent 也留着空行，删不干净。
- 口径：**有没有历史**决定怎么删。有历史（`HISTORY_TABLES` 13 张：复盘/运行/委托/笔记/计划/自选/比赛/议程/工作台/消息/群成员/对话/风控记录）→ 软删：`deleted_at` + `disabled`，历史原样保留，列表默认不列、`include_deleted=true` 可查；没历史 → 硬删：行消失、私有 `role`/`playbook`（`agent_id` 非空）与运行时行一起清，名字释放。
- **两条路都不碰 `audit_log` / `event`**：审计与事件流是 append-only，`shared/agent_purge/domain.py` 的三张清单里不含它们，`test_runtime_cleanup_never_touches_audit_or_event` 从 SQL 层钉住。
- 幂等键是 `deleted_at` 而不是 `status`：管理员手动停用的 agent（`status=disabled`、`deleted_at` NULL）没被删过，仍可硬删、名字仍可再用——否则「停用」会把删除这条路堵死。
- 跨域清理下沉到 `shared/agent_purge`（`AgentPurgePort` + `SqlAgentPurge`）：identity 不得逐张表 delete 别人的 domain 表，清单集中一处，加表只改清单。`inspect` 用一条 `UNION ALL` 出各表计数，`purge_*`/`hard_delete` 用清单生成的 statement，SQL 层测试（sqlite）与真库同一批语句。
- 名字唯一改成部分唯一索引：迁移 `20261207_agent_deleted_at` 加 `deleted_at`、`DROP CONSTRAINT uq_agent_name`、建 `uq_agent_name_active (name) WHERE deleted_at IS NULL`。**不回填** status=disabled 行的 `deleted_at`——停用不是删除，回填等于把管理员的手动停用当成已删。
- 前端：列表页右上角眼睛按钮切换「显示已删除」，软删行显示「已删除」徽章（划掉、压过 status）；删除确认框按 `GET /my/agents/{id}/delete-preview` 写后果——有历史列出保留了什么（「笔记 3 · 委托 12」），没历史写「彻底移除，名字可以再用」。详情页「已停用（删除的终态）」那句改掉，停用不再是删除的终态。
- 真库核验：`alembic upgrade head` 实跑，`alembic_version=20261207_agent_deleted_at`；`pg_indexes` 里 `uq_agent_name_active ... WHERE (deleted_at IS NULL)`，`pg_constraint` 只剩 `pk_agent` / `uq_agent_principal_id`。`SqlAgentPurge.inspect(71)` 返回 `{has_history: false, counts: {}}`（该 agent 确实没有历史，会走硬删）。
- 测试：新增 `backend/tests/test_agent_delete.py` 10 条（硬删/软删/二次删除幂等/手动停用仍可删/列表默认不列软删/sqlite 层名字复用与私有配置清理与审计不动与预检计数）；`test_agent_lifecycle.py` 与 `test_wake_orphans.py` 的旧删除断言按新语义改写。
- 验证：`pytest tests -q` **1396 passed, 3 skipped**（worktree 无 `.env`，跳过的 3 条是要真库的审计枚举用例；临时补 `.env` 跑全量是 **1399 passed**，迁移已在真库实跑）；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261207_agent_deleted_at`；`check_docs.py` 0 error 0 warning；`tsc -b --noEmit` 与 `npm run build` 通过。

### ✅ 已落地：用户建 agent 时选角色 + 打法（2026-11-23）

- 断链：创建弹窗的「角色」原来是自由文本框（placeholder 写「稳健打板手」），打法根本没有入口；`CreateAgent` 也不校验角色是否存在、不收 `playbook_id`。手打一个不存在的角色照样建成功，20 个预设角色与 9 套打法在用户侧等于不存在。后台 `PATCH /admin/agents/{id}` 早就能绑角色与打法，本片把用户侧创建补齐到同一口径。
- `MyAgentBody.role` 改成**必填**（不给默认角色，让用户明确选）；`POST /my/agents` 新增 `playbook_id`。角色不存在 → 409 `agent.role_not_found`，打法不存在 → 409 `agent.playbook_not_found`。
- **先校验、后写**：`CreateAgent.execute` 在建 principal 之前完成角色/打法校验，失败时一条记录都不留（建 principal 是写操作，校验后置会留下半条链）。
- 跨域只读端口 `RoleCatalogPort`（`role_mandate` / `playbook_exists` / `allowed_playbooks`），实现 `identity/infrastructure/role_catalog.py` 用 `table()` 投影 `role` / `playbook`，**不 import strategy 的 ORM**——否则 identity 建 agent 这条链路就把两个域焊死。`allowed_playbooks` 的 `[]` 与 `None` 都归一成「不限制」，口径与 `mcp_server.py` 的 `role_create` 描述一致（**空=不限**）；列是 `NOT NULL DEFAULT '[]'`，按「`[]` = 什么都不允许」实现的话，新建一个不指定打法的角色就再也绑不上任何打法，而「不限」反而无法表达。想全禁请用 `mandate.forbidden`。
- 四个比例的解析顺序收敛到用例层：**显式值 → 角色 `mandate` → `settings.default_*`**，写成 `explicit if explicit is not None else mandate.get(field) or settings.default_x`。`or` 是刻意的：角色 mandate 里写 0 等于没写（风控不接受 0 上限），`dict.get(field, default)` 在「键存在但值是 None」时不会兜底。`CreateAgent` 签名上的硬编码默认值（settings 的复制品）删掉，默认值 single source 回到 settings；`DEFAULT_MANDATE`（新建**角色**的兜底）是另一件事，没有动。
- `GET /strategy/roles` / `/playbooks` 新增 `current_viewer`：`require_agent` 对「账号下还没有 agent」的用户会以 `agent.none` 拒绝，而新建 agent 的第一步就是选角色——不放行的话角色下拉永远是空的。只放行 GET（可见性过滤仍是 `viewer_agent_id=None` → 只看公开条目），写接口继续走 `current_actor`。
- 前端：创建弹窗抽成 `components/agent-create-dialog.tsx`（AgentsPage 与对话页首次接入复用）。角色用 Popover + Command 选，每项显示名字、风格与标签；选中后四个比例按角色 mandate 带出**百分数**（20 = 20%），提交时 /100，用户改了以用户为准；打法按 `allowed_playbooks` 过滤（`null` / `[]` 都全列、非空只列允许的），可不绑定。角色未选时创建按钮禁用。
- **存量不动**：真库现有 5 个 agent 中有 `role=smoke`（`role` 表里不存在）。本片只校验**新创建**的，历史行不迁移、不改写；它们继续按原 mandate 运行。
- 测试：新增 `backend/tests/test_my_agent_create.py` 六条（角色不存在 409 且未建 principal / 打法不存在 409 / 比例取角色 mandate / mandate 缺字段或为 0 回落 settings / 显式覆盖 / playbook_id 落库）。既有 `test_identity_workspace.py` 的 `CreateAgent` 调用补 fake catalog。
- 验证：`pytest tests -q` **1386 passed, 3 skipped**（跳过的 3 条需要真库，worktree 无 `.env`）；`ruff check app tests` All checks passed；`alembic heads` 仍是单头 `20261206_run_heartbeat`（本片不加迁移）；`check_docs.py` 0 error 0 warning；`tsc -b --noEmit` 与 `npm run build` 通过。

### ✅ 已落地：唤醒存活判定 — 用 listener 心跳代替盲定时器（2026-12-06）

- 断链：原来「agent 卡死」的判据是**纯时间**的——`run_record.started_at` 超过 30 分钟没人调 `wake.done` 就由 `ReapTimeouts` 代关。平台分不清「还在跑」和「已经死了」，只能用时间赌：真跑 40 分钟的长任务被误杀；真死的要等 30 分钟才发现；`POST /wakes/reap` 的手动 `timeout_seconds` 默认 **300**（5 分钟）而调度侧 1800，差 6 倍——管理员点一下就会把只跑了 5 分钟的活 agent 判超时并**重新投递**，等于让它收重复唤醒。
- 一条判据取代一个定时器：listener 每 30 秒都在心跳，**信息就在它手里，只是没告诉平台「我在跑哪个 run」**。心跳 body 加 `active_runs`，服务端给这些 run 打 `run_record.last_heartbeat_at`，reaper 收「`last_heartbeat_at` 早于 90 秒」的 run。**一条判据覆盖三种情况**：①run 真的在跑 → 心跳持续报这个 `run_id` → 跑多久都不收；②listener 死了 → 心跳停了 → 自然过期 → 90 秒后收；③CLI 退了但回调丢了 → 心跳在、只是不报这个 `run_id` → 同样过期 → 90 秒后收。不需要单独判 `bridge_channel.last_seen_at`——listener 死了心跳自然停，少一个条件就少一处能写错的地方。
- 30 分钟定时器**降级为 6 小时硬上限**（`RUN_HARD_CAP_SECONDS`），只防「listener 活着但一直不报这个 run」的极端情况；不能删，删了就少一层保险。老 listener 兼容靠能力标记 `capabilities @> '["run_liveness"]'` 分流：没这条的通道只走硬上限，行为与改造前一致，**升级服务端不会把老 listener 的 run 90 秒杀掉**。
- 迁移 `20261206_run_heartbeat`：`run_record.last_heartbeat_at timestamptz`；存量 running 行补成 `started_at`（否则升级瞬间全部落进硬上限）；部分索引 `ix_run_record_running_heartbeat ON run_record (last_heartbeat_at) WHERE state = 'running'`（reaper 只查 running 行，全表索引是浪费）。
- 收尸口径一个字没改：仍走 `_retry_or_dead`（5s/30s/2min 退避），run 仍记 `TIMEOUT` 不记 `FAILED`。本片只换「谁该被收」，不换「收了之后怎么办」。
- 服务端：`EventStorePort.list_running_runs` → `list_reapable_runs(*, now, grace_before, hard_cap_before)`；新增 `RunHeartbeatPort` + `SqlRunHeartbeat`（`agent_id` 防越权 / `state == "running"` 防给已收尾行打时间戳 / `id.in_()` 本体，三个条件一个都不能少）；`POST /agent/heartbeat` 与 `touch_runs` 在**同一个事务**里（拆开会有一半成功一半失败的窗口），响应加 `touched_runs`。
- **LATERAL 而不是普通 JOIN**：`bridge_channel` 的 `(agent_id, kind)` 没有唯一约束（`agent-listener.md` §15.1 记过并发首次心跳插出重复行），普通 JOIN 会让一个 run 变成多行、reaper 重复处理同一个 run；取 `ORDER BY id DESC LIMIT 1` 才是对的。心跳判据写成 `coalesce(last_heartbeat_at, started_at) < grace_before`：认领后还没打上第一次心跳就死掉的 listener 列是 NULL，直接比较会让这个 run 一直等到 6 小时硬上限。
- `POST /wakes/reap` 的 `timeout_seconds` 默认从 `300` 改成 `None`：不传 = 按真实存活判断（**这是默认，也是正确行为**），传了 = 强制按时间收（运维手段）。这就是上一条遗留的修法。
- 自检：`event_stream` 探针加 `stale_runs`（当前判据下该收的 run 数）与 warn 条件——**不能再按 30 分钟**，否则一个正常跑 40 分钟的 run 会一直报 warn。判据常量下沉到 `shared/events/domain/liveness.py`，让 `ReapTimeouts` 与自检探针共用一份，避免两处魔数漂移（infrastructure 不能反向依赖 application）。
- 测试：新增 `backend/tests/test_run_liveness.py`——活着不杀 / listener 死了收 / 回调丢了收 / 没打上第一次心跳的按 `started_at` 算 / 老 listener 走硬上限 / 硬上限永远赢 / 越权返回 0 / 已收尾行不被打时间戳 / 空列表 no-op，另加两条 SQL 形状断言（LATERAL、能力标记、`coalesce`、`started_at <` 不能被顺手删掉还全绿）。既有 `test_wake_timeout_retry.py` 9 条与 `test_event_hub.py` 全部继续绿（两个 `FakeStore` 补 `list_reapable_runs`，默认 `capabilities` 为空 = 老 listener，阈值改到 6 小时）。
- 验证：`pytest tests -q` **1376 passed**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261206_run_heartbeat`；`check_docs.py` 0 error 0 warning；`npm run build` 通过。

### ✅ 已落地：中文标签 — 后端唯一事实来源 + 三个 code 泄漏页（2026-11-22）

- 断链：界面上到处是英文 code，而且同一概念在不同页面写法不同、有的页面干脆漏英文——事件类型直接显示 `market.limit_up`、审计动作直接显示 `admin.agent.update`（筛选框 `placeholder="action"`）、唤醒状态徽章 `{status}`、`AdminTasksPage` 的 `STATE_LABEL[row.status] ?? row.status` 兜底回英文。owner 的原话是「全部将功能与事件等增加中文描述，不然看不懂是什么作用，整个项目以中文语境为主」。根因不是缺文案，是**没有唯一事实来源**：四份 ad-hoc 映射散在各页，加一个 code 谁也不会想起去补。
- 收敛口径：**后端定义的 code 由后端给中文**（`*_label` 随 API 返回，CSV 导出直接用中文、JSONL 保持原样给机器读），**纯前端枚举进 `frontend/src/lib/labels.ts`**，且一律 `Record<Union, string>`——漏一个状态 `tsc` 就红，比写测试更早发现问题。
- 后端新增：`catalog.py` 的 `EventLabel` / `EVENT_LABELS` / `label_of`（49 条，覆盖 `EVENT_SEVERITY` 全集）、`shared/audit/actions.py` 的 `AUDIT_ACTION_LABELS` / `action_label`（80 个 action 字面量 + 10 个常量形式的动作码）、`notification/domain/models.py` 的 `NOTIFICATION_KIND_LABELS`、`identity/domain/permissions.py` 的 `PERMISSION_LABELS`（30 个权限点）/ `permission_label`。
- 后端契约只加不改：审计列表与 trace 响应加 `action_label`，事件列表 / 详情 / 死信摘要加 `type_label` + `type_description`，通知 `to_fact()` 加 `kind_label`、`/stats` 加 `kind_labels`（全量，前端拿它渲染筛选按钮，删掉页面里的 `KIND_OPTIONS`），管理员响应加 `role_permission_labels` / 角色加 `permission_labels`。老字段一个没动。
- `activity.py` 的 32 条手写 `_TYPE_TITLE` 改为从 `EVENT_LABELS` 派生——同一类型两处中文名就是 bug（铁律 3）。副作用：聊天气泡「被唤醒 · X」的短标题跟着统一（快讯→财联社快讯、拒单→委托被拒、T+1 错过→T+1 冻结异常、比赛淘汰→爆仓出局 等），`test_chat_watchlist.py` 断言不变。
- 前端：`event-catalog.ts` 的 `EventTypeOption` 加 `label` / `description`（49 条与后端一字不差，有测试兜着）+ `eventTypeLabel()` / `eventTypeDescription()`；`labels.ts` 集中 `AGENT_STATUS_LABEL` / `WAKE_STATUS_LABEL` / `RUN_STATE_LABEL` / `TASK_KIND_LABEL` / `TASK_TRIGGER_LABEL` / `SEVERITY_LABEL` / `AUDIT_ACTOR_LABEL` / `AUDIT_RESULT_LABEL` / `LIVENESS_LABEL` / `APIKEY_STATUS_LABEL` / `PLAN_STATUS_LABEL` / `CONTEST_STATUS_LABEL` 与 `labelOf()`（未知值原样返回，不显示「未知」——新 code 一眼可见）。
- 三个 code 泄漏页接通：`AdminEventsPage`（事件表 type 列中文 + 原始 code 小字、类型单选/多选显示中文名但仍按 code 搜索、订阅 `matched_event_types` 徽章中文、死信与丢弃确认中文、唤醒状态走 `WAKE_STATUS_LABEL`、手动发事件 datalist 显示中文名）、`AdminAuditPage` + `AdminAuditTraceSheet`（动作列 `action_label` + code 小字、筛选框占位改成「动作（如 agent.status_changed）」、trace 事件类型中文、actor/result 走 labels.ts）、`AdminNotificationsPage`（后端 `kind_label` / `kind_labels` 替掉页面内的映射）。
- 防漏测试：`backend/tests/test_labels_inventory.py` 7 条——事件标签全集相等、名字/说明非空且不重名、前端 `event-catalog.ts` 与后端逐条一致、扫 `app/**/*.py` 的 `action="..."` 与 `"域:资源:动作"` 字面量断言都有中文名（`app/` 之外不扫，测试里的假 action 不该逼产品登记）、通知 kind 全集相等。以后新加 code 忘了写中文名，CI 直接红。
- 文档：`event-catalog.md` 8 张表全部加「中文名」列并声明它是界面/CSV/MCP 的唯一显示名（顺带补了漏掉的 `trading.t1_missed` 行）；`data-model.md` 所有状态枚举补中文（并把 plan 的取值改成与 `PlanStatus` 一致的 `invalidated` / `expired`）；`admin-console.md` §六加一条「界面上出现的每个 code 都要有中文名，原始 code 以小字或 `title` 保留」。
- 取舍：① 不引 i18n 库——单语言项目，一个常量字典就够，引库是负债；② 原始 code 一律保留（小字或 `title`），排查时要 `grep` 日志；③ 事件类型实际 49 个（本片任务书写的 46 是旧数字），以 `EVENT_SEVERITY` 为准。
- 验证：`pytest tests -q` **1363 passed**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261205_notification_admin`（无新迁移）；`check_docs.py` 0 error 0 warning；`npm run build` 通过（`tsc -b` + vite）。

### ✅ 已落地：唤醒超时走重试退避，不再直接进死信（2026-11-22）

- 断链：`ReapTimeouts`（`backend/app/shared/events/application/wake.py`）超时代关 run 后直接把 `wake_queue` 写成 `status="dead"`，绕过了 `FailWake` 那套 5s/30s/2min 的重试退避。后果：agent 因重启 / 部署 / OOM 挂一次 30 分钟，唤醒就永久进死信；可恢复故障和逻辑死循环被同等对待。真库 23 条死信的 `attempts` 全是 1（从没被重试过），是最直接的证据。`docs/agent-bridge.md` 的租约条款也只说「记 `timeout`」，没说进死信——代码把两件事绑死了。
- 抽出 `_retry_or_dead(store, *, wake_id, attempts, now)`：`attempts >= MAX_ATTEMPTS` → `dead`，否则按 `RETRY_BACKOFF_SECONDS[min(attempts-1, len-1)]` 回 `queued` 并写 `run_after`。`FailWake` 与 `ReapTimeouts` 共用这一份收尾口径——agent 主动报错会重试、系统判卡死必须同口径，否则排查时会被不对称骗。
- `ReapTimeouts.execute`：run 仍关成 `RunState.TIMEOUT`（**不是** `FAILED`，超时率统计不能失真），再用 `get_wake(wake_id)` 取当前 `attempts` 交给 `_retry_or_dead`；返回值仍是 `list[RunRecord]`（`POST /wakes/reap` 的 `reaped` 语义＝「代关了哪几个 run」，与唤醒最终去哪无关）。
- 注释纠偏：`wake.py` 模块 docstring / 常量注释 / 类 docstring 的「超时 5 分钟」全部改成 30 分钟（`WAKE_TIMEOUT_SECONDS = 1800` 本来就是 30 分钟，只有注释是旧的）；顺带全局清了 `mcp_server.py` 的 `wake_done` 工具描述、`listener/daemon.py`、`listener/runner.py`、`identity/api/SKILL.md`、`events/api/routes.py` 与 `glossary.md` / `mcp-tools.md` / `notification.md` / `tool-descriptions.md` 的同款旧口径。`docs/changelog.md` 里的历史条目按 append-only 不改。
- 文档：`agent-bridge.md` §3 与 §5 租约行补「超时的唤醒不直接进死信，走跟 `wake.failure` 相同的重试退避（5s/30s/2min，4 次尝试后死信）」；投递失败行同步改成「4 次尝试（首次 + 3 次重试）」。
- 测试：新增 `backend/tests/test_wake_timeout_retry.py` 9 条——`attempts=1/2/3` 分别回队 `now+5s/30s/120s`、`attempts=4(MAX)` 进 dead、run state 始终 `timeout`、返回值是超时 run 的 `list[RunRecord]` 且不碰未超时的 run（含非 `wake:` 会话只代关不动唤醒）、自定义 `timeout_seconds` 平移 deadline、`FailWake` 仍返回 `failed` 且同退避。既有 `test_event_hub.py::test_reap_timeouts_closes_stale_runs` 断言的「超时 → dead」是行为变更点，改名 `..._and_requeues` 并改断言为 `queued` + `run_after`；同文件 `FakeStore` 补 `get_wake`。
- 取舍：统一 4 次重试后，真挂死的 agent 会让同一条唤醒反复触发 4 次、每次 30 分钟超时，**烧 4 倍 token**。这是有意的：可恢复故障（部署 / 重启 / OOM）能自己好，比一条 P0 唤醒被静默丢弃强。若 token 成本不可接受，收敛方向是按 severity 分档（P0 重试 4 次、P2 只重试 1 次），不是回到「超时即死信」。
- 已知不一致（本片未改，避免扩大行为面）：`POST /wakes/reap` 的手动 `timeout_seconds` 默认值仍是 `300`，与调度侧 `WAKE_TIMEOUT_SECONDS=1800` 不一致；手动触发时会把还在跑的 5 分钟以上 run 也代关并回队。后续要么改成默认 `WAKE_TIMEOUT_SECONDS`，要么在文档里写明它只给运维应急用。
- 验证：`pytest tests -q` **1356 passed**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261205_notification_admin`（无新迁移、无新权限点）；`check_docs.py` 0 error 0 warning；前端未改，`npm run build` 通过。

### ✅ 已落地：通知通道 — 管理端（2026-11-22）

- 断链：item 55 只做了投递侧（`notification` 表 + 事件→站内信 + 用户侧四端点 + 铃铛），管理端一个页面都没有。管理员看不到全站发了多少通知、发给了谁、卡在哪个通道，也没法在没事件时自证「通知链路是通的」——只能等真事件触发。
- 四个端点（`backend/app/notification/api/admin_routes.py`，`prefix=/api/v1/admin/notifications`）：`GET ""`（收件人 / kind / severity / 已读 / 通道 / 时间范围 + 分页）、`GET /stats`（total / unread + 按 kind / severity / channel 分组）、`POST /test`（写一条 `kind=test` 的站内信）、`GET /channels`（四通道状态）。端口径复用 `shared/kernel/pagination.py` 的 `clamp` / `page_meta`，与用户侧一样越界收敛到最后一页。
- **管理员用户 id 的来源**：`AdminPrincipal` 只有 `admin_user`（id 是字符串主键），**没有**指向 `user_account` 的列，全库也没有外键。所以 `POST /test` 不传收件人时，按 `admin.user.username` 反查 `user_account.username`（同名即同一人）；查不到直接 422 `notification.recipient_unresolved`，**不猜、不硬编、不静默发给 1 号用户**。显式传 `recipient_user_id` 则原样使用。
- **`test` 是 kind 不是事件**：`NotificationKind.TEST` 与模板 `[测试] 通知链路自检` 只服务管理端手动发送，**不进 `NOTIFY_EVENT_TYPES`**——否则任何同名事件都能伪造「自检消息」。测试正文写明这是测试消息、不是真实事件，带发送人与北京时间；收到即证明表可写、用户侧可读。发送落审计 `action=notification.test.send`。
- **`channels` 不粉饰**：只有 `inbox` 的 `enabled` 为 true；`webhook` / `email` / `sms` 一律 false，`configured` 读 `Settings` 里对应键（`webhook_url`/`agent_webhook_url`、`smtp_host`/`smtp_user`/`smtp_from`、`sms_provider`/`sms_access_key`/`sms_sign`，**这些键现在都不存在**，所以一律 false；不新增配置）。这条写成防回归测试：接了通道要同时改 `CHANNEL_SPECS` 与断言。
- 权限与迁移：读 `notification:notification:read`（operator / analyst / super_admin），写 `notification:notification:write`（operator / super_admin）；`viewer` 不给（只读角色不需要看全站通知）。迁移 `20261205_notification_admin`（`down_revision=20261204_notification`）逐条判断后追加，**幂等**：
  `UPDATE admin_role SET permissions = permissions || CAST(:grant AS jsonb) WHERE name = :role_name AND NOT permissions @> CAST(:grant AS jsonb)`；downgrade `permissions - CAST(:permission AS text) WHERE name = :role_name AND permissions @> CAST(:single AS jsonb)`。
- 前端：`/admin/notifications`（`AdminNotificationsPage.tsx`，观测组「通知通道」）——统计卡、通道状态、检索表格（收件人显示 `user_account.username`，查不到才回落 `#id`）、行点击 Sheet 看完整 body + `<pre>` JSON（React 转义，无 `dangerouslySetInnerHTML`）、发送测试通知弹窗（收件人可选，默认自己，级别默认 P2）。时间统一 `formatBeijingTime`。
- 取舍：① 不新增表、不新增列、不改用户侧端点——管理端只读写同一张 `notification`；② 列表的用户名是批量投影（`usernames()` 一次查 `user_account`），不是 N+1 也不是 JOIN 到分页 SQL 里，跨域引用保持无 FK 的既有约定；③ `severity` 校验在应用层做（`{0,1,2}`），因为该列是 smallint 不是枚举，DB 拦不住。
- 验证：`pytest tests -q` **1318 passed**（新增 `test_admin_notifications.py` 27 条：四过滤 / 分页 total / 越界收敛 / stats 计数 / 发给自己与指定用户 / 反查不到 422 / `"test" not in NOTIFY_EVENT_TYPES` / channels 只有 inbox / 四端点权限点 + viewer 403 + analyst 写 403）；`ruff check app tests` 全过；`alembic heads` 单头 `20261205_notification_admin`；`check_docs.py` 0 error 0 warning；`npm run build` 通过。真库只读：`notification` 0 行（`alembic_version=20261204_notification`，本片迁移未在开发库执行）。
- 遗留：邮件 / 短信 / webhook 三个通道仍未接（`enabled=false` 是事实，不是占位）；管理端暂不能重发 / 删除单条通知（append-only，暂不需要）。

### ✅ 已落地：brief 只保留在角色（打法移除 + 4 默认角色补长文本，2026-11-22）

- 断链：owner 在 `/admin/strategy` 的「打板」编辑弹窗里又看到「人设/买入逻辑/卖出逻辑/风控纪律/注意事项」5 区块——上一片（item 37）把 brief 同时挂给了 role 和 playbook，口径重复：打法的买入/卖出条件本来就写在 `template` 里，再存一份 5 区块必然与之漂移。brief 只该属于角色。
- 移除打法侧：`playbook.brief` 从 domain（`Playbook` / `PlaybookRow` / `_to_playbook` / `create` / `update`）、application（`CreatePlaybook` / `UpdatePlaybook` 及只服务它的 `_UNSET` 哨兵）、API（`PlaybookCreateBody` / `PlaybookUpdateBody` 与两处传参）、前端（`PlaybookForm.brief`、mutation 输入类型、打法弹窗里的 `BriefFields`）整条删掉。`BRIEF_SECTIONS` / `validate_brief` / `BRIEF_SECTION_MAX_LENGTH` 保留，只服务角色；role 侧 brief 一行未动。
- 补内容：4 个预设角色（稳健打板手 / 接力选手 / 低吸潜伏 / 趋势跟随）在 `seed.py PRESET_ROLES` 里带上 5 区块原文。设计取舍：`seed_presets()` 是 `ON CONFLICT DO NOTHING`，补不了老库里的空值行，所以回填放进迁移 `20261130_brief_fix`（down_revision=`20261129_brief01`）：先 `drop_column("playbook","brief")`，再按 `name` 执行 `UPDATE "role" SET brief = CAST(:brief AS jsonb) WHERE name = :name AND brief IS NULL`——只填空值行，不覆盖 owner 写过的内容；downgrade 只清「等于回填值」的行再补回 playbook 列。
- 口径守卫（防两处漂移）：`test_playbook_payload_has_no_brief`（列表摘要 / 详情 / 创建结果都不含 brief）、`test_preset_roles_have_full_brief`（4 角色 5 键齐全且非空）、`test_brief_fix_migration_backfills_same_brief_as_seed`（用 importlib 载入迁移模块，断言 `PRESET_ROLE_BRIEFS` 与 seed 的 brief 逐字相同）。
- 文档：`docs/data-model.md` §9 role 表补 `brief` 列与「brief 只属于角色」的判据（打法用 template 表达买卖条件）。
- 验证：`pytest tests -q` 1078 passed；`ruff check app tests` 全过；`alembic heads` 单头 `20261130_brief_fix`；`check_docs.py` 0 error 0 warning；`npm run build` 通过。迁移 SQL 另用 `literal_binds` 渲染核对过（本 worktree 连不上开发库，未在库上实跑 upgrade）。

### ✅ 已落地：涨停全景历史（三池历史 + 情绪迁移，历史日期读库，2026-11-22）

- 断链：`/market/limit-up` 日期切到 15 天前，天梯/三池看着「没变化」。两层原因：① 东财 push2ex 只回溯约 15 个交易日，更早的日期上游直接空；② 更隐蔽的一层——本地 `zt_pool/zb_pool/dt_pool` 里 10-16..11-18 共 1402/684/524 行是早期 shell 导入脚本搬的，只 COPY 了 `code/trade_date/first_limit_time/limit_days/seal_amount/status/ingested_at` 7 列，`name/price/change_pct/turnover_pct/sector/float_cap/seal_ratio` 全 NULL，接口回落 `name=code`。读路径其实早已是「历史读库」，坏在库里的数据。
- 迁移（早期导入脚本，增强不新建）：① 新增 `--dry-run`，只报源/目标行数、日期范围、`(trade_date, code)` 键重叠、目标残缺行数、按日差异，不写入；② 三池 + 情绪的 `Mapping` 加 `update_cols`，冲突时 DO UPDATE 补齐字段（其余表仍 DO NOTHING，不覆盖本项目实时采集）；③ **补上单位换算**——源库 `change_pct/turnover` 是百分数（10.004），本项目 RATIO 存小数（0.1000），SELECT 里统一 `÷100`；④ `zb_pool` 的 `break_count` 同时写 `open_times`。
- dry-run 结论（迁移前）：`zt_pool` 源 1453 行/26 交易日 10-16..11-20，目标 1481/27 天，键重叠 1453、新增 0、残缺 1402；`zb_pool` 715→722，残缺 684；`dt_pool` 646→710，残缺 524；`emotion_daily` 32→33，无残缺。按日差异只有最新日（源库停在 11-20，11-21 是本项目实时采集）。
- 实跑结果：三池残缺行清零（`name/price/change_pct` 无非空行），行数不变（幂等：连跑两次 1481/722/710/33 不变），历史行 `source=db` 且 `name/price/sector/涨跌幅` 完整。
- 读路径：`LockedFirstSnapshot`（`infrastructure/db_snapshot.py`）三池加**软优先**——历史日期先读库，库内缺该日（`DataUnavailable`）才回退上游；上游也拿不到（超过 15 日）由用例转 gap。不在这里假装「没有数据」。
- 日期选择器：`GetLimitUpDates` 改调新仓储方法 `SqlSyncRepository.list_limit_up_dates(limit)`（`emotion_daily` × `zt_pool` 都有数据的交易日，DESC 取最近 N 个再翻升序），用例再倒成最新在前。目的：不再给出 10-08..10-15 这种有情绪、没三池的日期（选出来是半个空页）。真实库返回 27 个日期，最早 10-16。
- 验证：`pytest tests -q` 1058 passed（新增 `test_historical_pool_read.py`：历史日读库不回退、库缺回退上游、历史天梯按连板分桶且字段完整；`test_limit_up_dates.py` 改假仓储并补 limit 夹取）；`ruff check app tests` 干净；runbook `--dry-run` 输出与 `--what pools,zb,dt,emotion` 两次实跑幂等；8700 实测 `limit-up-ladder / limit-up-pool / broken-board-pool / limit-down-pool?date=2026-10-20|11-02|11-10` 均从库出数，天梯 54/125/93 只各不相同。
- 遗留：① 源库三池最早只到 2026-10-16，`emotion_daily` 的 10-08..10-15 没有三池可迁（日期选择器已过滤掉）；② 源库 `dt_pool` 缺 11-10/11-11 等 4 个交易日，这些日期跌停池为空是上游缺口，不是迁移漏行；③ 早期导入脚本已删除，历史残缺行需按 `docs/data-bootstrap.md` 重新采集补齐。

### ✅ 已落地：后台三页 UI 反馈修复（accounts / users / datasources，2026-11-22）

- accounts 归属列：`AdminAccount` 只回 `principal_id`，页面加 `listPlatformUsers()` + `listAdminAgents()` 做客户端 join——个人主体显示 `username`，agent 主体显示 `agent <编号> · <名字>`，join 不到回落 `#<principal_id>`。没改后端；代价是账号页额外依赖 `identity:user:read` / `agent:agent:read`，缺权限时回落旧展示。
- users：「重置口令」→「修改密码」，弹窗两模式（自动生成 / 自定义 ≥ 8 位，与后端 `MIN_PASSWORD_LEN` 对齐），`resetPlatformUserPassword(userId, password?)` 原本就支持空密码自动生成，前端只是把 `password` 透传；页面文案「口令 → 密码」统一。
- datasources：点行（含 Enter / Space）开端点详情弹窗（全字段 + 参数 生效/覆盖/默认 + 最近一次 + 配置键）；列加「功能模块」= 注册表 `kind`；单元格 nowrap + truncate + `title`，操作列 `stopPropagation` 不误触发详情；`NaNms` 根因是 `duration_ms !== null` 对 `undefined` 也成立（`Math.round(undefined)` → NaN），统一改走 `formatMilliseconds` / `formatCount`，非数一律「—」。
- 缺口（需后端补字段，本轮未动后端）：① 注册表 `EndpointSpec` 没有上游 url，`GET /admin/datasources` 不返回接口地址，需求里的「接口 url」要后端补 `url` 后才好展示；② 「所属模块」目前用 `kind`（中文端点功能名）承担，若要更粗的行情/涨停/资讯分类同样需后端字段；③ 后端报错文案仍是「口令至少 8 位」，与前端口径不一致。
- 验证：`cd frontend && npm run build` ✓（`tsc -b` + `vite build` 13.8s）；环境里 `frontend/node_modules` 缺失时先 `npm install`（本片遇到）。

### ✅ 已落地：strategy 域 Role / Playbook + 6 个 MCP 工具（切片 2，2026-11-22）

- 断链：`docs/agent-cycle-and-arena.md` §二 把 Role（授权对象）与 Playbook（打法模板）定义成一等概念，代码里 `backend/app/strategy/` 只有空 `__init__.py`——用户没法「选预设角色 / 自定义角色」，agent 也没法自己生成打法，`identity.agent.playbook_id` 一直是个裸 id。
- 数据（新迁移 `20261128_role_playbook01`，单头）：`playbook`（key/name/version/template jsonb/description/source/agent_id/status，`uq_playbook_key`）与 `role`（name/mandate/allowed_playbooks/forbidden/style/horizon/source/status，`uq_role_name`）。打法**是数据不是代码**：agent 生成的新打法走 `source=agent` + `custom_*` / `agent_*` key，改模板 `version+1`。
- 种子：`app/strategy/infrastructure/seed.py` 单一数据源，9 个预设打法（key/中文名与 `docs/glossary.md:63` 逐字对齐）+ 4 个预设角色；迁移与启动期 `seed_presets()` 都用 `INSERT ... ON CONFLICT DO NOTHING`，重复跑不重复插、不覆盖 owner 改过的行。迁移里的种子改成 `text + CAST(:x AS jsonb)`：JSONB 在 `--sql` 离线模式没有 literal renderer，这是为了 `alembic upgrade --sql` 能渲染（已实测）。
- domain：`models.py` 纯 dataclass + 校验（key 格式、模板必填 `mode`/`sizing_pct`/`stop_loss_pct`、比例 (0,1]）；mandate 直接复用 `identity.domain.models.Mandate`，不建第二套区间。`allowed_playbooks` 里未知 key 是**软校验**——保留原值并返回 `warnings`，不硬拦（预设之外的打法可能还没入库）。
- application / infrastructure / api：8 个用例（List/Get/Create/Update × Playbook/Role）、`SqlPlaybookRepository` / `SqlRoleRepository`、REST `/api/v1/strategy/{playbooks,roles}`（前缀跟全仓 `/api/v1/<domain>` 一致，不是 spec 字面的 `/strategy`）。权限沿用现有依赖：admin cookie（写操作校验 `X-Admin-Request`）或 agent apikey；agent 创建时 source 由后端强制为 `agent`/`user`，不自报。预设行只有 admin 能改，agent 只能改自己生成的打法。
- **所有权与可见性（owner 追加要求）**：`role` 也加 `agent_id`（可空，无 FK），`source=agent` 的 role/playbook 是**创建者私有**——列表只返回 preset/user 公开条目 + 自己的私有条目，读他人私有条目 404（不泄露存在性），改/删只限自己（admin 例外）；归属一律从 apikey 解析，请求体里的 `agent_id` 只有 admin 能用。agent 调用 `role_create` 时 source 固定 `agent`（不再落成公共 `user` 角色）。
- MCP：新增 `role_list` / `role_get` / `role_create` / `role_update` / `role_delete` / `playbook_list` / `playbook_get` / `playbook_create` 共 8 个（薄封装转 REST，返回 `{fact,gap,evidence,as_of}`，失败走 `_gap` 带「下一步」），`CODE_HINT` 补 `strategy.*` 错误码；`server.description` 与 `docs/mcp-tools.md`（§六、§七）、`docs/tool-descriptions.md`、根 `CLAUDE.md` 的工具数统一改成 **40**。
- 验证：`pytest tests -q` 全绿（新增 `test_strategy_playbooks.py` / `test_strategy_roles.py` / `test_strategy_seed.py` / `test_mcp_strategy_tools.py`，覆盖 CRUD、mandate 非法值拒、key/name 冲突 409、预设保护、**私有可见性/改删权限**、种子幂等、MCP 转发路径）；`ruff check app tests` 干净；`alembic heads` 单头；`alembic upgrade 20261128_candidates01:head --sql` 渲染出两表 + 三索引 + 13 条种子；`check_docs.py` 0 error 0 warning。本地 PG 未启动，迁移**未在真实库执行**。
- **未做（后续切片）**：`agent.role` / `agent.playbook_id` 接线与「挂到 agent 上」；风控按 `allowed_playbooks` / `forbidden` 拒单（`risk.mandate.playbook` 码仍只是预留）；前端角色/打法选择页。

### ✅ 已落地：analysis 域龙头候选池（切片 1，2026-11-22）

- 断链：`analysis` 域一直是空壳，外部研究库里的「龙头识别打分卡」进不来，ashare-arena 的涨停池数据无法转成 agent 可研判的候选池。
- domain：`backend/app/analysis/domain/scoring.py` 纯函数打分器（`score_sector/seal/time/height/break/turnover/cap/flow`、`judge_role`、`score_rows`），阈值/权重照搬参考实现；7 维满分 100 + 资金流附加分 ≤6，伪龙头总分 ×0.8。**两处工程适配**：① 缺封单比/换手/流通市值时该维度记 0 并写理由，不拿 0 去命中低分档（backend/CLAUDE.md §3「缺数据不当 0」）；② `seal_ratio`/`turnover_pct`/`main_pct` 采集侧已是小数，统一 ×100，不做「<1.5 才当小数」的启发式。只收主板 60/00、过滤 ST；09:25:45 前首封且未炸板标 `uniboard`（只标注不剔除）。
- 编排：`application/scoring.py` 的 `RefreshCandidates` 读 `zt_pool`+`emotion_daily.max_board`+`stock_flow`+`stock_theme`+`lhb_stock_stat` 一次装配 → 打分 → 当日覆盖写；`emotion_daily` 未就绪（盘中/未采集）返回 gap 且不写库。`GetCandidates`/`GetCandidateDetail` 为只读用例。
- 持久化：新表 `candidates`（迁移 `20261128_candidates01`，head 单头），`dims`/`reasons` JSONB、`engine_version` 可追溯；索引 `(trade_date, score DESC)`、`(trade_date, role)`。
- API：`GET /api/v1/analysis/candidates?trade_date=&role=`、`GET /api/v1/analysis/candidates/{code}?trade_date=`；日期缺省取最近一个已打分交易日，非法 role 回 422，单只不存在回 404。
- 调度：`main.py` 注册每日任务 `candidate-score`（15:35，等 15:20 资金流 / 15:21 题材就绪后跑），走既有 `DataScheduler`，可在 `/admin/tasks` 暂停/立即执行；`emotion_daily` 缺失时任务结果为 gap，不写脏数据。
- **已知缺口**：龙虎榜修正默认关（`lhb_stock_stat` 缺参考实现所需的 `net_amt`/`amount`，`score_lhb` 里写明）；未做前端候选池页（留切片 2）。
- 验证：`pytest tests -q` 987 passed；`ruff check app tests` 干净；`alembic heads` 单头 `20261128_candidates01`；`alembic upgrade 20261127_taskrun01:head --sql` 渲染出建表+两索引。本地 PG 未启动，迁移**未在真实库执行**，真实链路（打分落库）待有库环境补验。

### ✅ 已落地：后台管理员账号管理 `/admin/admins`（切片 F 前半，2026-11-22）

- 断链：`docs/admin-console.md` §3.9 的增删改查 / 角色分配 / 启停用 / 重置密码 / 强制登出一直没有落地面——`/admin/admins` 是 `AdminPlaceholderPage`，加一个运营只能改库或复用 bootstrap 账号，停用离职管理员、找回密码都没有出口。
- 后端（identity 域，**无新表、无新迁移、无新权限点**）：
  - `application/admin_accounts.py`（新）：`ListAdmins` / `ListAdminRoles` / `UpdateAdmin` / `DeleteAdmin` / `ResetAdminPassword` / `ForceLogoutAdmin`。两条硬约束在用例内判定并返回 409：`target.id == actor_id` → `admin.cannot_delete_self`；目标是最后一个 `role=super_admin 且 status=active` 的账号时，删除 / 降级 / 禁用一律 `admin.last_super_admin`（`disabled` 的超管不算备份）。改角色前用 `list_roles()` 校验角色名存在。
  - `domain/admin_ports.py` + `infrastructure/admin_repository.py`：补 `update_user`（None 表示不改）/ `delete_user` / `count_active_super_admins`，没有把「数超管」的逻辑复制到用例侧。
  - 重置密码复用 `generate_temporary_password` / `hash_password` / `update_password` / `revoke_user_sessions`：生成 ≥12 位一次性口令，置 `must_change_password=True` 并撤销该管理员全部未撤销会话；明文只在那一次响应出现，库里仍只有 scrypt 哈希。
  - `api/admin_admin_routes.py`（新）：`GET/POST /api/v1/admin/admins`、`PUT/DELETE /{id}`、`POST /{id}/password`、`POST /{id}/logout`，全部 `SuperAdminDep`（= `require_admin("*")`）。响应 `admin_payload` 绝不含 `password_hash`；角色描述与权限点随列表一起返回。审计动作 `admin.admin.create/update/delete/password.reset/sessions.revoke`，**约束触发的拒绝也落 `result="failure"`**（先回滚半截写入再单独提交这条审计）。
  - `main.py` 注册 `admin_admin_router`（tag `admin-admin`）。
- 前端：`AdminAdminsPage` 替换占位路由——管理员表（角色中文映射 + 描述、状态徽标、锁定时间、最近登录、创建时间）、新建（角色 Button 选择、密码留空自动生成）、编辑（最后超管时锁死降级/停用）、重置密码一次性明文可复制、强制登出回显撤销会话数、删除输入用户名二次确认；「自己」与「最后一个启用中的超管」先禁用删除按钮，但以后端 409 为准。
- 权限口径：§四原写 `admin:user:*`，该权限点从未种进 `admin_role`；本片不新增权限点，用 `super_admin` 的 `*` 通配覆盖（比新授权点更窄）。
- 验证：`pytest backend/tests`（新增 `test_admin_admins.py` 13 条：删自己、删/降级/禁用最后超管、disabled 超管不算备份、有备份放行、未知角色、重置口令强制改密与撤销会话、强制登出计数）、`ruff check` 干净、`check_docs.py` 通过、`alembic heads` 仍单头、`npm run build` 通过。
- **未做**：切片 F 的审计导出与 trace 视图；管理员账号列表未做服务端分页（账号量级是十位，前端过滤足够）。


### ✅ 已落地：后台任务管理 `/admin/tasks`（切片 E 前半，2026-11-22）

- 断链：`docs/admin-console.md` §3.8 的任务列表 / 立即执行 / 暂停恢复 / 执行历史一直是占位页；内存 `scheduler.health()` 重启即丢，任务跑没跑、跑多久、为什么失败只存在于进程里，运维只能翻日志。
- 后端（`system` 域四层 + `trading` 最小扩展，**无新权限点**）：
  - `domain/task.py`（新）：任务三类的视图口径（`schedule_label` / `next_run_at`）、暂停语义（`config_key` = `task.<slug>.enabled`，任务名里的 `:`/`-` 归一成 `_`，因为配置键正则不允许）、审计常量。
  - `application/tasks.py`（新）：`ListTasks` / `RunTask` / `PauseTask` / `ResumeTask` / `ListTaskHistory`。暂停复用切片 C 的 `SetConfig`（乐观锁 + `config.update` 审计），再落 `task.pause`/`task.resume`；`RunTask` 对未注册任务 404、在跑 409，错误都不写审计（没发生的事不记账）。
  - `infrastructure/models.py` + `task_run_repository.py`（新）：`task_run` 表一次执行一行，先插 `running` 再原地改 `ok`/`error`；`SqlTaskRunRecorder` 自吞写库异常，历史写失败不拖垮任务。
  - `scheduler.py`：`_record_start`/`_record_end` 改 async 并同步写 `task_run`，health 增 `trigger`；`enabled()` 的判定在 `main.py` 组合成「采集开关 ∧ 任务开关」。
  - `matching.py`：`OrderMatcher` 补 `enabled/set_enabled/status/health/trigger`，`run_once` 加防重入（409）与历史记录；3s 循环只在交易时段且未被暂停时跑（否则非时段每 3 秒写一行空账）。
  - `api/admin_tasks_routes.py`（新）：`GET /admin/tasks`、`POST /{name}/run`、`POST /{name}/pause|resume`、`GET /admin/tasks/history`。
  - 迁移 `20261127_taskrun01_task_run.py`：新表 `task_run` + `ix_task_run_name_started (task_name, started_at DESC)` + 两个 CHECK。
- 前端：`AdminTasksPage`（Tabs：任务表 / 执行历史；行内执行/暂停/恢复走二次确认，失败行高亮 + 重跑），`App.tsx` 去掉 `tasks` 占位路由，`admin-api.ts` 加 5 个方法。
- **未做（下一片）**：`POST /admin/tasks/locks/{name}/release`。§3.8 的「锁持有者与租约」是 `collection-schedule.md` §三 的多实例调度锁，当前单进程部署且代码里没有 `collection_lease` / `pg_try_advisory_lock`，先不建一套不会生效的强杀入口。
- 验证：`pytest backend/tests` 861 passed（新增 `test_admin_tasks.py` 17 条）、`ruff check` 干净、`check_docs.py` 通过、`npm run build` 通过。

### ✅ 已落地：后台事件管理 `/admin/events`（切片 D，2026-11-22）

- 断链：`docs/admin-console.md` §3.6 要求的事件检索 / 详情 / 重放 / 死信队列 / 手动发事件一直没有落地面——后台 `/admin/events` 是 `AdminPlaceholderPage`，事件中枢出问题（某 agent 没被唤醒、事件发错了想再投一次、死信堆着没人管）只能连库查 `event` / `wake_queue` 表。
- 后端（`shared/events` 域四层，**无新表、无新迁移、无新权限点、无新事件类型**）：
  - `domain/matching.py`（新）：把发布侧原本私有的匹配算法抽出来共用——`match_type` + `where`（等值 / `in` / `gte,lte,gt,lt`）+ 定向 `payload.target_agent_id` + 60s 回灌防护（`origin=agent:{id}`），返回 `MatchOutcome(match/unsubscribed/targeted_away/reflow)`。`application/publish.py` 改为调它，行为不变（既有 `test_event_hub.py` 全绿）。
  - `domain/admin.py`（新）：投递三档唯一判定（`pending=queued/claimed/running`、`delivered=done/coalesced`、`failed=dead`，另加 `discarded`，未知状态落 `unknown`）、手动发事件 `severity ∈ {0,1}` 校验、丢弃 reason 必填与长度校验、审计动作常量（`event.replay` / `event.dlq_requeue` / `event.dlq_discard` / `event.publish`）。
  - `application/admin.py`（新）：`ListAdminEvents / GetAdminEvent / ReplayEvent / ListDeadLetters / RequeueDeadLetter / DiscardDeadLetter / PublishAdminEvent` 七个用例。重放**不调 `PublishEvent`**（它在 dedupe 命中时提前返回），而是用同一份匹配规则复位既有唤醒项或新建；不套每日预算与合并（人的显式决定不该被预算裁掉），保留回灌防护。手动发事件走 `PublishEvent` 全流程但强制 `origin=admin:{id}`。
  - `domain/ports.py` + `infrastructure/sql_store.py`：`EventStorePort` 加 `find_events`（一次 where 同时算 count 与数据页）/ `get_wake` / `list_wakes_for_event` / `list_wakes_for_events`（列表页批量算投递徽标，避免 N+1）/ `list_dead_letters`；`SqlEventStore.add_audit` 委托 `shared/audit/store.record`，随调用方事务提交。agent 过滤走 `event.id IN (SELECT event_id FROM wake_queue WHERE agent_id=?)` 子查询，不对 `event` join。
  - `api/admin_events_routes.py`（新）：`GET /api/v1/admin/events`、`GET /{id}`、`POST /{id}/replay`、`GET /dead-letters`、`POST /dead-letters/{id}/requeue`、`POST /dead-letters/{id}/discard`、`POST /publish`；权限复用已种子的 `event:stream:read` / `event:stream:replay` / `event:dlq:write`。过滤值是枚举（`severity` 仅 0/1/2、`type` 必须在 `event-catalog.md` 注册），非法值 **400**（`event.invalid_filter`）而不是 200 空列表。
  - `main.py` 注册 `admin_events_router`。
- 前端：`AdminEventsPage` 替换占位页——检索条（类型多选 / severity / agent / trace_id / dedupe_key / 时间范围）、事件表（severity 徽标 / 投递三档徽标）、行展开详情（payload 只读 `<pre>` + 订阅命中列表 + 三档计数）、重放二次确认、死信标签页（列表 / 重投 / 丢弃带 reason 弹窗）、手动发事件弹窗（仅 P0/P1 + 二次确认）；`frontend/src/lib/admin-api.ts` 增 8 个方法。
- 验证：`pytest` 844 passed（新增 `test_admin_events.py` 27 条：多过滤检索 + 分页越界收敛、agent 过滤走 `wake_queue`、投递三档聚合含未知状态、重放不新建事件且复位/新建唤醒 + 重复重放幂等、回灌防护跳过、DLQ 排序与重投/丢弃（reason 必填）、手动发事件 P2 拒绝 / 未注册类型拒绝 / `origin=admin:<id>` / 审计落库、路由过滤值 400）、`ruff check` 干净、`scripts/check_docs.py` 0 error 0 warning、`alembic heads` 单头 `20261126_watch01`、`tsc -b` + `vite build` 通过。
- **未做 / 风险**：§3.6「订阅查看」（`wake_policy` 只读列表，修改跳 Agent 详情）留到下一片；事件检索按 `created_at` 排序、无 `order` 参数（回溯场景总要看最近的）；DLQ 丢弃是 `status='discarded'`（TEXT 列，无迁移），`ReapTimeouts` / `ClaimWakes` 只认 `queued` / `claimed`，不会把 `discarded` 捡回来。

### ✅ 已落地：后台数据接口管理 `/admin/datasources`（切片 C 后半，2026-11-22）

- 断链：`docs/admin-console.md` §3.5 要求的「东财/腾讯抓取频率、降级链、手动探活」一直没有落地面；页面是 `AdminPlaceholderPage`，采集参数只能在 env var 里改、改完要重启，`DataScheduler` 也没有任何「最近一次采集结果」的记录——出问题只能翻日志。
- 后端（`system` 域四层，**无新表、无新迁移、无新权限点**）：
  - `domain/datasource.py`：**端点注册表**，17 项（13 盘后 daily：竞价/封单/涨停池/原因/情绪/分钟线/资金流/题材/板块/指数/板块资金流历史/成分股/龙虎榜 + 2 周期：行情快照/资讯 + 3 按需：行情/五档/K 线），每项含来源、类型、时点、默认参数、降级链、限流下限；`validate_interval` 是「频率下调保护」的唯一实现（低于下限抛 `datasource.interval_below_floor`，高于上限抛 `..._above_ceiling`），端点身份（时点/来源/任务名）不在可调参数里，改它直接报错而不是静默忽略。
  - `application/datasources.py`：`ListDatasources / UpdateDatasource / ProbeDatasource / RunDatasource / GetDatasourceHealth` 五个用例 + `CollectionSwitch`（进程内开关缓存，启动时从 `config` 表灌一次，PUT 后立即生效）。改参数逐键走切片 C 的 `SetConfig`（自带 `old_value` 乐观锁、`action=config.update` 审计、回滚），未变更的键不发写、不产生空审计。
  - `infrastructure/datasource_probe.py`：探活按端点调一次真实适配器（东财 tick / 腾讯五档 / 同花顺原因 / 三源资讯并发…），超时取该端点当前 `timeout_ms`；**不写库、不推进游标**，跨上下文的具体适配器由 `main.py` 注入（system 域不 import marketdata）。
  - `application/scheduler.py`：加 `health()`（每任务最近一次 result/error/耗时/最近成功，内存级）+ `run_now(name)`（手动触发，未注册 404、在跑 409）+ 注入式 `is_enabled` / `interval_of`；周期任务冷却按配置的新间隔算，`status()` 也按新值回显。`tick()` / `_tick_intervals()` 对 `enabled=false` 的任务直接跳过——**暂停是真的停手，不是页面上画个开关**。
  - `api/admin_datasource_routes.py`：`GET /api/v1/admin/datasources`、`PUT /{id}`、`GET /health`、`POST /{id}/probe`、`POST /{id}/run`（权限点复用已种子的 `datasource:endpoint:{read,write}` / `datasource:task:run`）。
- 前端：`AdminDatasourcesPage`（按数据源分组的端点表：时点/间隔/超时·重试/降级链/最近一次健康/探活·触发·暂停恢复·编辑），编辑弹窗是旧值 vs 新值 diff + 二次确认，频率低于下限就地报错并禁存；健康列标注「基础版」。
- 验证：`pytest` 817 passed（新增 `test_admin_datasources.py` 20 条：注册表覆盖全部调度任务、config 覆盖默认、频率下限拒绝后配置与审计都不动、端点身份不可改、乐观锁冲突、探活不落库只落审计、`enabled=false` 调度器不跑、间隔覆盖生效、手动触发未到时点 409）、`ruff check` 干净、`scripts/check_docs.py` 0 error 0 warning、`alembic heads` 单头 `20261126_watch01`、`tsc -b` + `vite build` 通过。
- **未做 / 风险**：健康只到「最近一次」，没有成功率 / P95 / 限流命中率的时间序列（需全链路打点 + 存储，属优化阶段）；注册表里三个按需端点（行情/五档/K 线）只提供探活、没有可触发的调度任务；`CollectionSwitch` 是进程内缓存，多 worker 部署时各 worker 各自持有（单实例运行前提，与调度器一致）；`seal` 的 15:00 时点仍只在文档里、代码未注册（与本次无关，另记于 roadmap）。
### ✅ 已落地：修复前端 dev 启动找不到 vite（2026-11-22）

- 现象：在 `frontend` 执行 `npm run dev` 报 `'vite' 不是内部或外部命令`，但 `node_modules/vite` 目录在、`npm ls --depth=0` 也正常。
- 根因：`npm run dev` 不会自己装依赖——它只是把 `frontend/node_modules/.bin` 临时加进 PATH 再执行 `vite`。本机 `node_modules` 残缺（只有包目录，缺 `.bin` 命令垫片，`.package-lock.json` 也不在）时 npm 找不到 `vite.cmd`；`start-dev.ps1` 与 README 都假设依赖已装好，没有任何环节兜底。
- 改动：
  - 新增 `frontend/scripts/ensure-deps.mjs`：以 `node_modules/.bin/vite(.cmd)` 是否存在判定依赖完整，缺了就在 `frontend` 下执行 `npm install --no-audit --no-fund`；不做全局安装。Windows 用单条固定命令串走 shell 调 `npm.cmd`（避免 Node DEP0190），POSIX 直接 spawn `npm`。
  - `frontend/package.json` 加 `predev`，`cd frontend && npm run dev` 也会先补依赖。
  - `start-dev.ps1` 加 `[3/5] 检查前端依赖`（复用同一脚本，失败即 `exit 1`），后端/前端步骤编号改为 `[4/5]`/`[5/5]`。
  - README / CLAUDE.md 同步说明自动补依赖。
- 验证：干净 worktree（无 `node_modules`）复现 `'vite' is not recognized`；修复后删除 `.bin` 模拟「有包无链接」，`npm run dev` 的 `predev` 自动 `npm install`，Vite 5.4.21 起在 5173、HTTP 200；同样残缺状态下执行 `start-dev.ps1` 的 `[3/5]` 段同样恢复 `.bin`；`npm run typecheck`、`npm run build` 通过。
- **未做**：不处理安全软件/同步工具反复删 `.bin` 这类外部损坏；`npm run build` / `typecheck` 前未加同样的自动补依赖，仍按文档先 `npm install`。
### ✅ 已落地：后台配置中心 `/admin/config`（切片 C，2026-11-22）

- 断链：`config-and-decoupling.md` §六要求的「配置服务统一入口」一直没落地，代码里只有 `trading/infrastructure/sql_repository.py` 直查 `config` 表（kill_switch 一行）；后台 `/admin/config` 只是 `AdminPlaceholderPage`。
- 后端（`system` 域四层）：
  - `domain/config.py`：配置实体 + 值类型（`int/float/bool/str/list/dict/json`）校验 + 保留键（`risk.kill_switch` 由风控页维护，配置中心只读）+ ②③类写死配置只读说明。`None` 不当合法值（配置没有「空值」语义）。
  - `application/config.py`：`ConfigRepositoryPort` + `ListConfig / SetConfig / ConfigHistory / RollbackConfig`。写路径统一 `old_value` 乐观锁（不一致 409）、保留键 403、每次变更落 `audit_log`（`action=config.update`、`detail={key,scope,old,new,value_type,description,reason}`）；回滚额外带 `rollback_from`，且本身也写一条新审计。
  - `infrastructure/config_repository.py`：`SqlConfigRepository`（`config` 表 `(key,scope)` upsert；历史直接读 `audit_log` 的 `config.update` 链，版本号 = 审计行 id，**不另建历史表**）。
  - `api/admin_config_routes.py`：`GET /api/v1/admin/config?group=`、`PUT /api/v1/admin/config/{key}`、`GET .../{key}/history`、`POST .../{key}/rollback`；权限点复用迁移 `20261120_b7c1d2e3f4a5` 已种子的 `config:param:{read,write,rollback}`，无新迁移。
- 前端：`AdminConfigPage` 替换占位页——分组筛选、值 / 类型 / 说明 / 更新人表格、编辑弹窗（旧值 vs 新值 JSON diff + 类型选择）、版本历史与回滚二次确认（原因必填）；三态（骨架 / 空 / 错误）；按权限点隐藏编辑 / 回滚。
- 验证：`pytest` 797 passed（新增 `test_admin_config.py` 37 条）、`ruff check backend/app backend/tests` 干净、`scripts/check_docs.py` 0 error 0 warning、`alembic heads` 单头 `20261126_watch01`、`tsc -b` + `vite build` 通过。
- **未做 / 风险**：除 `risk.kill_switch` 外暂无模块写入 `config` 表，页面当前以空态 + 只读说明呈现；各模块（trading / risk / collection / notification）把硬编码策略迁到配置服务后，条目才会出现——本次只交付管理面，不改各域读口径。

### ✅ 已落地：资讯页题材榜随来源统计 + 默认定位当天（2026-11-22）

- 断链：`news/stats` 的 `by_topic` 用 `source=None`，切媒体题材榜不动；前端 `useNewsStats` 又把 `source` 从类型里 Omit 掉，参数永远传不下去。资讯页入口处 `days`/`date` 都缺省为空，进来是「全部」而不是当天。
- 后端（`infrastructure/sync_repository.py` `news_stats`）：两个口径拆开——`total` / `by_source` / `by_day` 用 `source=None` 的全量 filters（统计条切来源不归零，保留 m01513 修好的行为）；`by_topic` 改用带 `source` 的 filters，题材榜随所选媒体变化。路由与用例 docstring 同步。
- 前端：`useNewsStats` 重新接收并透传 `source`（queryKey 加 source 段），仍不接受 `topic`（题材榜本身是聚合，选题材不该把它自己筛掉）；`NewsPage` 改为 `useNewsStats({ q, source, days, date })`。
- 默认当天：`NewsPage` 用 `params.has("days")` 区分「入口默认」与「显式全部」——两者都为空时 `date` 缺省 `todayCN()`（不写回 URL）；`selectDays` 总是显式写 `days`（「全部」也写 `days=0`），`selectDate("")` 清空日期时同时写 `days=0`，避免退回入口默认；日期范围 chip 的禁用条件改用显式 `dateParam`，入口默认下仍可点范围。
- 验证：`pytest` 760 passed（新增 `test_stats_by_topic_switches_with_source`，改 `test_stats_by_topic_follows_source_while_summary_stays_global`）、ruff 干净、`tsc -b` + `npm run build` 通过、`check_docs.py` 0 error 0 warning。

### ✅ 已落地：涨停页按天查看历史（2026-11-22）

- 断链：四个池子接口早就吃 `trade_date`，但前端永远不传，涨停页只能看最新一天；日期选择器还缺一份「哪些交易日有完整数据」的清单。
- 后端：`application/board_history.py` 新增 `GetLimitUpDates(repo_scope)`，走 `list_emotion(days)` 的 `trade_date`（`emotion_daily` 与三池同节奏落库），反转为倒序、`limit` 夹在 1–365；空库返回空列表 + `notes=["emotion_daily.empty"]`，不拿自然日兜底。容器挂 `get_limit_up_dates`，路由 `GET /market/limit-up/dates?limit=90`。
- 前端：`useLimitUpLadder/useEmotion/useBrokenBoardPool/useLimitDownPool` 加可选 `tradeDate`，queryKey 用 `tradeDate ?? "latest"` 分段（`useLimitUpLadder()` 无参调用方不受影响，仍与行情页共享最新日缓存）；新增 `useLimitUpDates(limit)`。`LimitUpPage` 日期走 URL `?date=`（空 = 最新），原生 date 输入 + 前后交易日 + 「最新」，上下限取接口首尾；历史日三池全带 `trade_date`，`useSprintPool` 仍取当日并标注「强势股仅展示当日实时，无历史」且不显示家数（不与历史口径混排）；历史日一律显示「已定格」（后端 `resolve_trade_date` 对历史日已返回 `is_final=True`，前端再兜一层），空态给「该日无数据」不清页。
- 验证：`pytest` 759 passed、ruff 干净、`tsc -b` + `npm run build` 通过、`check_docs.py` 0 error 0 warning。

### ✅ 已落地：`start-dev.ps1` 启动前自动执行数据库迁移（2026-11-22）

- 断链：开发库 `alembic_version` 落后代码时启动照常成功，新字段缺列要等到请求才炸（`GET /api/v1/watchlist` 因 `watch_item.conditions` 不存在 500）。
- 改动（仅 `start-dev.ps1`）：中间件检查之后、启动后端之前加一步 `backend\.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head`；步骤编号改为 `[n/4]`。
  - 用项目 venv 的 python（系统 Python312 没装依赖）；venv 不存在直接报错退出。
  - 迁移失败（非 0 退出码）打印退出码并 `exit 1`，不启动后端/前端。
  - 必须在 `backend/` 目录下执行：`alembic.ini` 的 `script_location = alembic` 按当前目录解析，从仓库根用 `-c backend\alembic.ini` 会报 `Path doesn't exist: alembic`；`env.py` 也从 cwd 下的 `.env` 读连接串。
  - 放在清理旧进程之前：迁移失败时不先把还在正常服务的旧后端杀掉。
- 验证：开发库（已在 head `20261126_watch01`）连跑两次 `upgrade head` 均无 `Running upgrade`、退出码 0；`start-dev.ps1` 连跑两次均退出码 0，第二次清理旧进程后重新拉起，后端 `:8700/docs` 200、`GET /api/v1/watchlist` 200、前端 `:5173` 200；把 `DATABASE_URL` 指向错误口令模拟失败，脚本在迁移步打印 traceback + `数据库迁移失败（alembic 退出码 1）` 并 `exit 1`，未启动任何服务。
- **未做**：`run.py` 不加迁移（单一入口仍由启动脚本负责）；「落后库自动补迁移」只做了离线 `--sql` 生成（前 11 个迁移）与开发库幂等验证，全新建库实测被开发角色 `ashare_arena_app` 无 `CREATEDB` 权限挡住。

### ✅ 已落地：资讯三源采集 + 同题去重（2026-11-22）

- 断链：`news-collect` 只有同花顺 7×24 单源，缺财联社的 A 股题材标签与华尔街见闻的隔夜海外宏观；同一事件多源都报时前端会刷屏（`roadmap.md` §三 #5 遗留项）。
- 适配器（`backend/app/marketdata/infrastructure/news_source.py`）：
  - 新增 `ClsNewsAdapter`：`https://www.cls.cn/v1/roll/get_roll_list`，`params={app,os,sv,rn}`，`cls_sign()` 本地现算 `md5(sha1(按 key 升序拼的 query))`；`errno` 非 `"0"/"None"`（如 10012 换算法）直接抛 `DataUnavailable`、**不重试**；`parse_cls_news` 把 `subjects.subject_name` 映射为 `sectors`（过滤 `情报|速递|动态|观察|直播|雷达|聚焦|点评|异动|周报|日报|早报|午评|收评|前瞻|公告速递|盘面` 及 11 个固定栏目名）、`stock_list.StockID` 取 6 位码；标题缺失时回退正文 `【标题】`；`published_at=ctime`。不支持翻页，`rn` 上限 50。
  - 新增 `WscnNewsAdapter`：`https://api-one.wallstcn.com/apiv1/content/lives`，`params={channel:global-channel,client:pc,limit}`；`content_text/title/highlight_title` 取正文与标题、`related_themes+tags` 去重后进 `sectors`（海外宏观常为空，属预期）、`symbols.code` 取 6 位码、`score` 进 `level`；`published_at=display_time`。
  - `ThsNewsAdapter` 行为不变，抽公共 `_get_json()`（重试 + 超时 + JSON 解析失败重试）；三者都带 `source_name`，单条缺 id/时间戳只跳过该条不弃整页。
- 用例（`backend/app/marketdata/application/collect_news.py`）：`CollectNews(sources: Sequence[NewsSourcePort | None], repository, *, page_size)`，`asyncio.gather` **并发**拉三源；单源异常隔离为 `news:fetch_failed:<source>:<异常名>` gap（`ran=True` 继续落库），三源全失败才 `skipped=fetch_failed`；`None` 源视为缺席，一个都没有时 `source_unavailable`；汇总后按 id 去重一次 upsert（`id=cls-/wscn-/ths-<源 id>`，三源共存不冲突）。
- 读路径同题去重（`backend/app/marketdata/application/board_history.py`）：新增 `merge_same_title(rows, limit)`，key=`re.sub(r"\s+","",title)[:40]`，同 key 只留主源（`cls>wscn>ths`）那条、按 `published_at` 倒序截断；`GetNews` 无 `source` 时先取 `limit×10`（封顶 1000）候选再归并再截断，指定 `source` 时不归并。**不动表结构、不加 `alsoFrom`**，库内原始记录保留（去重是展示口径）。
- 调度（`backend/app/marketdata/infrastructure/container.py` + `backend/app/main.py`）：容器新增 `cls_news` / `wscn_news` / `news_sources`，`_collect_news` 传三源；任务频率/配置不变。
- 测试：改写 `backend/tests/test_collect_news.py`（32 条：三源 parse/字段映射/栏目名过滤/6 位码/sign/errno 不重试/脏条跳过/空返回/多源并发/部分失败/全失败/None 源/id 去重）+ 新增 `backend/tests/test_news_merge.py`（9 条：主源优先、不同标题不合并、归并后再截断、空标题回退 id、`GetNews` 先取候选不提前截断、指定 source 不归并）。
- 验证：`pytest` 735 passed、`ruff check app tests` 干净。**未新增迁移**（`news` 表与 `topics` 形状不变）。**未做**：情感分析、`news` 保留期清理。

### ✅ 已落地：watch 自定义条件（thresholds / on_trigger / expires_at）（2026-11-22）

- 断链：`watch_create` 契约里写着 `conditions[] / on_trigger / expires_at`，`watch_item` 表一列都没有，评估器只能判客观涨跌停 → 「涨 5% 提醒我」这类阈值无处存、永不触发（`roadmap.md` §三 #1 剩余项）。
- 迁移 `backend/alembic/versions/20261126_watch01_custom_conditions.py`（`down_revision="20261125_userperm01"`）：`watch_item` 加 `conditions jsonb NOT NULL DEFAULT '[]'::jsonb`、`on_trigger text NOT NULL DEFAULT 'every'` + `CHECK on_trigger in ('every','once')`、`expires_at timestamptz NULL`。三列都有默认值 → 历史行自动落「客观涨跌停 + every + 不过期」，无需回填；downgrade 先 drop CHECK 再逆序 drop 三列，可逆。
- 领域（`app/agent/domain/watch.py`）：新增 `WatchTrigger.CUSTOM="custom"`、`normalize_conditions()`（metric/op 白名单、value 转 `Decimal` 后存字符串，非法抛 `InvalidWatchCondition`）、`is_expired()`；**判定优先级写进 docstring**——`conditions` 非空只判自定义阈值（AND，全部满足），trigger 恒 `custom`（覆盖客观判定，避免同一事实唤两次）；为空退回 `price>=limit_up` / `price<=limit_down`。条件值比较全程 `Decimal`（jsonb 存字符串就是为了不丢精度），条件取不到对应指标 → 未满足（宁可漏报不凭空报警）。`price<=0` / 缺行情 / `expires_at<=评估时刻` 均不判。
- 领域模型（`app/agent/domain/models.py`）：`WatchItem` 增 `conditions/on_trigger/expires_at`（默认 `[]` / `every` / `None`），新增 `WatchOnTrigger` StrEnum。
- 用例：
  - `app/agent/application/watchlist.py` —— `AddWatch.execute` 收 `conditions/on_trigger/expires_at` 并校验（非法抛 `WatchBadRequest(DomainError, http_status=400)`，不静默丢条件）；`_expires_at` 用 `datetime.fromisoformat` + `to_utc`（naive 按上海墙上时间）；`_item()` 返回三字段，前端/agent 能看到自己设了什么。
  - `app/agent/application/watch_evaluator.py` —— 评估前过滤 `is_expired`（`WatchEvaluationResult` 新增 `expired` 计数，`evaluated` 只算未过期的）；`evaluate_watches(..., at=as_of)`；`on_trigger=once` 命中后调 `repo.mark_watch_fired(id, as_of)`（`expires_at=命中时刻`），与命中事件同一事务提交，不会「事件发了没标记」。
- 仓储：`AgentRepositoryPort.create_watch_item` 扩三参 + 新增 `mark_watch_fired`；`SqlAgentRepository` 对应实现（`_watch` 映射新列，`mark_watch_fired` 只 flush 不 commit，交给 `events.commit()`）。
- API / MCP：`WatchBody` 加 `conditions/ on_trigger / expires_at`；`POST /watchlist` 透传并把三者写进审计 `detail`；`watch_create` MCP 工具加三参数、描述同步（metric/op 取值、比例口径、AND 语义、失败回 400）。
- 测试：新增 `backend/tests/test_watch_conditions.py`（21 条）——归一化与精度、非法条件/op/metric/value/形状、AND 语义、自定义覆盖涨跌停、缺指标不命中、过期跳过、`custom` 事件与 dedupe key、`once` 自过期（`mark_watch_fired` 调用 + 下一轮 `expired`）、`every` 不标记、过期不取行情、`AddWatch` 三参数落库/默认值/400 校验。既有 `test_watch_evaluator.py`（fake 补 `mark_watch_fired`）与 `test_chat_watchlist.py`（fake 补新 kwarg）判定语义未改。
- 验证：`pytest` 713 passed（基线 684 + 29）、`ruff check app tests` 干净、`scripts/check_docs.py` 0 error / 0 warning。**未做**：`source=user` 自选的条件评估（另一切片）、前端自选表单暴露三参数（本切片只通 API / MCP）、per-agent 阈值配置。

### ✅ 已落地：资讯周期采集 + 集合竞价每日落库（2026-11-22）

- 断链：`news_get`（MCP）→ `GET /market/news` 读本地 `news` 表，但表当时只有一次性导入脚本写入，没跑导入就恒空；`auction_daily` 同样停在最后一次导入（`roadmap.md` §三 #5/#6）。
- 资讯源选型：调研三源（财联社 / 东财快讯 / 同花顺 7×24）后选**同花顺 7×24** 作单一原生源——接口返回干净 JSON（title/digest/ctime/tags/stock），无需财联社那套「本地现算 sign、算法一换就报 10012」的脆弱签名，也不像东财快讯只给正文没有题材/个股。**不做三源聚合**（缺的不是源的数量，是持续性）。
- 领域（`app/marketdata/domain/models.py`）：新增 `NewsItem`（id/source/title/content/topics/published_at）与 `AuctionTick`（code/auction_price/prev_close/change_pct/auction_volume/auction_amount/limit_up/is_limit/match_ratio，后 7 个带默认值，`match_ratio` 留空）。
- 端口（`app/marketdata/domain/ports.py`）：新增 `NewsSourcePort` / `NewsRepositoryPort` / `AuctionSourcePort` / `AuctionRepositoryPort` 四个 Protocol。
- 适配器：
  - `app/marketdata/infrastructure/news_source.py` —— `ThsNewsAdapter.get_latest` 调 `news.10jqka.com.cn/tapp/news/push/stock/`（每 20 分钟一次），`parse_ths_news` 过滤市场标签（A股/港股/…）、6 位数字股票代码、空标题回退摘要，脏条跳过，全空抛 `DataUnavailable`。
  - `app/marketdata/infrastructure/auction_source.py` —— `EastmoneyAuctionAdapter.fetch_auction` 滚东财全市场 `clist`（`f6` 成交额降序，`PAGE_SIZE=100`，`MAX_PAGES=80`），`parse_auction_row` 把 `f3` 百分数 `/100` 转比例、涨停价复用 `shared.kernel.trading_rules.limit_prices`（不抄早期的 float 实现）、6 位 code + 价格 > 0 才收；单页失败 `continue`。
- 用例：
  - `app/marketdata/application/collect_news.py` —— `CollectNews.execute(now=)` 24×7 采（资讯决策价值在盘前/隔夜/盘后，不只盘中），按 id 去重后 `upsert_news`，空页/源失败记 `news:fetch_failed:<异常名>` / `news:empty` 不崩。
  - `app/marketdata/application/collect_auction.py` —— `CollectAuction.execute(now=, force=False)` 硬门：09:25–09:31 窗口 + 交易日（`force` 可绕过窗口，日历不可用按交易日处理并记 `auction:calendar_unavailable`），按 code 去重 + 价格 ≤ 0 过滤后 `upsert_auction`，`captured_at/ingested_at = 采集时刻`（不拿 `now()` 冒充行情时点）。
- 仓储（`app/marketdata/infrastructure/sync_repository.py`）：`upsert_news` 用 `ON CONFLICT (id) DO NOTHING`（跨轮同一条新闻不重复写）；`upsert_auction` 用 `ON CONFLICT (code, trade_date) DO UPDATE ... WHERE auction_price/auction_amount IS DISTINCT FROM excluded`（补跑不重复插、值没变不写新版本）。
- 调度（`app/main.py` + `app/core/config.py`）：`news-collect` 周期任务（`NEWS_ENABLED` / `NEWS_INTERVAL_SECONDS=1200` / `NEWS_PAGE_SIZE=50`）、`auction-snapshot` 每日任务（`AUCTION_ENABLED`，09:25:05）；容器 `start()` 装配 `news_source` / `auction_source`。
- 测试：`backend/tests/test_collect_news.py`（14 条）与 `backend/tests/test_collect_auction.py`（11 条）——解析字段口径、脏条跳过、去重 / 不重插、空返回、源失败记 gap、窗口 / 交易日 / force、仓储编译 SQL 幂等断言。
- 验证：`pytest` 684 passed、`ruff check app tests` 干净、`scripts/check_docs.py` 0 error / 0 warning、`python -c "import app.main"` 通过。**未新增迁移**（`news` / `auction_daily` 表已存在，列全复用）。**未做**：`match_ratio` 现算、多源聚合、保留期清理（均记 `roadmap.md` §三剩余项）。


### ✅ 已落地：审计读取（`GET /admin/audit` + 后台 `/admin/audit` 页）（2026-11-22）

- 断链：`shared/audit` 一直有人写（下单、风控、后台写操作），但没人能读——没有查询端点，出事只能连库（`roadmap.md` §三 #4）。
- 存储层（`backend/app/shared/audit/store.py`）：抽 `audit_where()` 把查询维度拼成**一条** where，`list_audit()` 与新增 `list_audit_page()` 共用；`list_audit_page()` 返回 `{items, total, page, page_size, total_pages}`，先 `count(*)` 再按收敛后的页取 `OFFSET/LIMIT`——`total` 与数据页同一条件，首尾页永不空转。新增 `result` / `trace_id` / `until` 三维过滤。`AuditLog` 行到 dict 的映射抽成 `_row_dict()`，避免两处漂移。
- 分页口径：`shared/kernel/pagination.py` 把私有 `_meta` 提为公开 `page_meta()`（`page` 越界收敛、`total_pages` 至少 1），仓储自己写 `OFFSET` 时也用它，别在别处重写一份 ceil。
- 端点（`backend/app/system/api/admin_audit_routes.py`，`GET /api/v1/admin/audit`）：过滤 `action`（精确）/`actor_type`/`actor_id`/`subject_type`/`subject_id`/`trace_id`/`result`/`since`/`until`，分页 `page`/`page_size`（默认 50、上限 200）。`actor_type` 与 `result` 是**枚举**，非法值回 400 `audit.invalid_filter`（`DomainError` 默认 400，不是 `InvalidArgument` 的 422）——拼错一个字母就悄悄返回空列表是审计查询最坏的失败模式；`since`/`until` 收 ISO，无时区按上海墙上时间经 `to_utc` 归一。`detail` jsonb 原样返回。**只读**：路由只有一条 GET，`test_admin_audit_read.py` 盯着，加 PUT/DELETE 会红。
- 权限：复用 `audit:log:read`（§1.3 已声明、迁移 `20261120_b7c1d2e3f4a5_admin_auth` 已授予 `analyst`/`operator`），**不新增权限点、不新增迁移**；理由与代价写进 `admin-console.md` §四（导出仍独立 `audit:log:export`）。
- 前端：`pages/admin/AdminAuditPage.tsx` 替换占位——action 输入 + 起止时间 `datetime-local` + actor_type/result 按钮组 + 重置，表格（时间 / 来源 / 动作 / 对象 / 结果 / trace）行点击展开 `detail` JSON，底部统一 `Pagination`（含 20/50/100 每页切换）。`lib/admin-api.ts` 增 `listAdminAudit()` + `AdminAuditPage` 类型（`AdminAuditRow` 补 `subject_type`/`subject_id`），`App.tsx` 换路由；`admin-nav.ts` 里该项原本就在。
- 测试：`backend/tests/test_admin_audit_read.py`（15 条）——count 与数据页同一 where（逐个谓词断言编译后的 SQL + 绑定参数）、无过滤时不带 where、`total_pages`/`OFFSET` 计算、越界页收敛、`detail` 原样、`since` 时区归一（`+08:00` 与 naive 两条）、四类非法过滤值 400、未登录 401、角色无权限 403、路由只读且挂对权限点。不连库（`FakeSession` 记录语句）。
- 验证：`pytest` 661 passed、`ruff check app tests` 干净（alembic/scripts 的历史 I001 与本片无关）、`scripts/check_docs.py` 0 error / 0 warning、`tsc -b` + `npm run build` 通过。


- 断链：kill-switch / breakers 只有 owner 通道 API、后台无操作页；`anomaly_pause` 在事件目录与文档里被反复引用，代码里没有实现（`roadmap.md` §三 #3）。
- 领域：`app/trading/domain/anomaly.py` —— `AnomalyRule`（`order_notional` / `order_rate` / `daily_orders`）、`AnomalyThresholds`（20 万 / 20 笔每小时 / 100 笔每日，写死，后台只读）、`AnomalyTrip`（命中证据：规则 + 实际值 + 阈值）、`detect_anomaly`（固定优先级，笔数用「本单之前」存量）、拒单码 `risk.breaker.anomaly_pause`。`BreakerKind` 增加 `ANOMALY_PAUSE`（复用 `risk_breaker` 表，`kind` 是 TEXT 列，**不需要迁移**）。
- 应用：`app/trading/application/anomaly.py` —— `active_anomaly`（当日有效、跨日失效、解除后不再返回）、`trip_anomaly`（置位 + 投 P0，已置位返回既有记录不重复投）、`anomaly_event`（dedupe `anomaly:{agent_key}:{rule}:{day}`）、`detect_order_anomaly`（读 `count_orders_since` 判三条规则）。
- 下单链路：`place_order` 买入分支在锁账户后、持仓快照**之前**先判「已暂停」与「本单是否异常」；命中即拒本单（`detail` 带 `breaker_id` 与解除路径），置位与拒单审计由既有 `except DomainError` 分支同事务提交。放在快照之前是因为异常判定只看下单行为，账户被暂停时不该报「持仓估值缺失」这种误导性理由。卖出与撤单不受影响。
- 后台 API：`app/trading/api/admin_risk_routes.py` —— `GET /api/v1/admin/risk/status?status=active|cleared|all`、`POST /api/v1/admin/risk/kill-switch`、`POST /api/v1/admin/risk/breakers/{id}/clear`；读 `risk:param:write`（沿用既有权限点，不新增读权限点=不新增迁移），写 `risk:killswitch:write`；写操作落审计 `admin.risk.kill_switch` / `admin.risk.breaker.clear`。原计划的 `anomaly-pause/{id}/resume` 并入 `breakers/{id}/clear`——解除在所有熔断种类上是同一个动作。
- 前端：`pages/admin/AdminRiskPage.tsx`（替换 `/admin/risk` 占位）——紧急停止卡片（状态徽章 + 置位/解除对话框，写明「置位后所有新委托被拒、撤单照常」）、熔断表（生效中/已解除/全部、种类/亏损比/原因/解除人、行内解除）、异常暂停三阈值只读；API 封装在 `lib/admin-api.ts` 的「风控闸门」段。
- 测试：`backend/tests/test_anomaly_pause.py` 11 条——规则边界（> 阈值而非 ≥、笔数报第几笔、优先级）、置位/事件 P0/dedupe/幂等、跨日失效与解除、下单链路（超限单被拒+置位、之后小单买不进、卖出放行、解除后可再买、拒单审计 `scope=platform`）、后台依赖（缺 `X-Admin-Request` 403 / 无会话 401 / 三路由权限点断言 / analyst 无 risk 权限）。顺带修了 `tests/test_trading_order_flow.py` 假仓储两处失真（`get_breaker` 忽略 `kind`、`clear_breaker` 不写回），并给 `require_admin` 的依赖函数挂上 `.permission` 供测试断言。
- 验证：`pytest -q` 646 passed；`ruff check app tests` 通过；`scripts/check_docs.py` 通过；`npm run build` 通过。

### ✅ 已落地：盘中行情快照落库（`quote_tick` / `quote_book`）（2026-11-22）

- 断链：两张表只有模型，全项目 0 引用，没有 collector 消费行情端口（`roadmap.md` §三 #2）。
- 领域：新增 `app/marketdata/domain/snapshot.py` —— 采集范围/计划（`plan_symbols`，合并来源、归一化、去重保序、按「持仓→观察→配置→强势股」优先、上限截断与 `invalid`/`dropped` 计数）、`SnapshotScopePort` / `QuoteSnapshotRepositoryPort`、`TickRow` / `BookRow`。新增 `DepthBatchPort`（`domain/ports.py`）。
- 应用：新增 `app/marketdata/application/collect_snapshot.py` —— `CollectQuoteSnapshot.execute(now, force)`：非连续竞价 / 非交易日跳过（与 pulse、watch 评估器同口径）→ 读范围 → 分批取行情（50/批，`quote_missing` / `quote_stale` / `quote_batch_failed` 记 gap）→ 前 N 只取五档（`depth_source_unavailable` / `depth_batch_failed` 降级只落 tick）→ 落库。tick 的 `ts` 取 `quote.as_of`，book 的 `ts` 取 `depth.ts`，都不拿采集时刻冒充。
- 基础设施：`TencentAdapter.get_depths(codes)` 批量五档（复用 `qt.gtimg.cn` 同一份响应，50 只/请求；`_fetch_text` 抽出共用请求逻辑）；`SqlQuoteSnapshotRepository` 两表 `ON CONFLICT (code, ts) DO NOTHING` 只插不改；`CompositeSnapshotScope` 组合持仓/观察池/强势股三个来源，单来源失败记 gap 不影响其它来源。
- 调度：`main.py` 注册 `quote-snapshot` interval 任务（默认 30s）；配置 `SNAPSHOT_ENABLED / SNAPSHOT_INTERVAL_SECONDS / SNAPSHOT_MAX_SYMBOLS=200 / SNAPSHOT_BOOK_MAX_SYMBOLS=50 / SNAPSHOT_SYMBOLS`。
- 范围取舍（写进 `collection-schedule.md`）：不采全市场——5000+ 只 ×30s ≈ 240 万 tick/天、60 万 book/天，且上游单请求只吃 ~50 只；只采「有敞口或有判断」的标的，tick 上限 200 / 五档上限 50。
- 口径：缺五档不伪造五档；腾讯 0.00/0 占位档从第一档起截断、其余列写 NULL；无 Alembic 迁移（两表字段够用）。
- 验证：`backend/tests/test_collect_snapshot.py` 16 条（范围优先级/去重/截断、tick 字段与 `ts`、占位档截断、时段/交易日跳过、force、缺行情/旧行情/缺五档降级、book 上限、单来源失败隔离、腾讯批量五档解析与坏行跳过、仓储 SQL 的 `ON CONFLICT DO NOTHING`）；`pytest` 635 passed、`ruff check app tests` 干净、`scripts/check_docs.py` 通过。

### ✅ 已落地：watch 评估器（观察池命中 → 定向唤醒 agent）（2026-11-22）

- 断链：`watch_create` 只写 `watch_item` 表，`main.py` 周期任务只有 agenda-dispatch / wake-reap / plan-expire，watch 永不触发（`roadmap.md` §三 #1）。
- 领域：新增 `app/agent/domain/watch.py` —— `WatchTrigger`（limit_up/limit_down）、`WatchQuote`、`WatchHit`、`evaluate_watch(es)`；只判客观事实 `price >= limit_up` / `price <= limit_down`，`price <= 0` 或行情缺失不判定。
- 用例：新增 `app/agent/application/watch_evaluator.py` —— 读 `source=agent` 的观察池（用户自选不构成 agent 的判断承诺）→ 分批（50/批）取实时行情 → 命中投 `market.watch_hit`（P1，payload 带 `target_agent_id` 定向唤醒 owner，dedupe `watch_hit:{agent}:{code}:{day}:{trigger}` 同日同向只投一次）；非连续竞价时段跳过（`force=True` 可手工补跑）；行情 `as_of` 超 300 秒记 `gap` 不判定。
- 基础设施：`SqlAgentRepository.list_all_watch_items`（跨 agent 一次读全量）、`MarketWatchQuoteAdapter`（`marketdata.QuotePort` → agent 域 `WatchQuote`，跨领域转换只此一层）；`catalog.py` 登记 `market.watch_hit`（P1），复用现有 agent 的 `market.*` 订阅，无需改 `wake_policy`。
- 调度：`main.py` 注册 `watch-evaluate` 周期任务（`WATCH_EVAL_ENABLED` 默认开、`WATCH_EVAL_INTERVAL_SECONDS` 默认 30s）。
- 口径（写进文档）：`watch_item` 目前只有 code/source/note，**没有** `conditions[]/on_trigger/expires_at`；评估器不发明阈值，自定义条件需加列（已记 `roadmap.md` §三 #1 剩余项）。
- 文档：`event-catalog.md` 新增 `market.watch_hit` 行与 watch 生产者段；`roadmap.md` §三 #1 改已落地；`collection-schedule.md` evaluator 行、`glossary.md` watch 行、`tool-descriptions.md` §3.1 同步。
- 验证：`backend/tests/test_watch_evaluator.py` 18 条（命中/未命中/无 watch/双 agent 定向/同日去重/非交易时段/缺行情/过期行情/分批/用户自选不评估）；pytest、ruff、`scripts/check_docs.py` 全绿。

### ✅ 已落地：群聊 @agent 回复落点与 @mention 可读性（2026-11-22）

- 背景（owner 报的两个 bug）：① 群聊里 `@agent` 的回复没进「@ 它的那个群」；② 前端 @mention 的字色和气泡底色同色，等于看不见。
- 根因 ①：`done` 物化路径无视轮的性质——`AppendTurnEvents` 把所有轮都写成单聊 `chat_message`，而「回复进群」只靠 listener 侧尽力 `client.room_reply(...)`（`except Exception: return None` 静默失败，旧版 listener 更没有这段调用）。于是群聊轮的答复只在单聊出现，群里一直空着。
- 改法 ①：把落点判定收回服务端。新增 `parse_room_batch_id(batch_id)`（`app/agent/application/rooms.py`）从 `room{room_id}-{cmid}-{agent_id}` 解析房间与 agent（cmid 自带 `-` 也不误判；单聊 `turn-{cmid}` 返回 `None`）；`AppendTurnEvents` 注入 `RoomRepositoryPort`，群聊轮走 `AppendRoomAgentReply` 写 `chat_room_message` 并**跳过**单聊物化，房间已解散 / agent 已被移出时退回单聊（回复不丢、不越权写别人的群）；`api/routes.py` 的 `append_turn_events` 接上 `SqlRoomRepository`。listener 回灌保留为兜底（同 `room-agent:{batch_id}` 幂等）。
- 根因 ②：`room-thread.tsx` 的 `MentionText` chip 是 `bg-primary/10 text-primary`，而用户气泡本身是 `bg-primary text-primary-foreground`——同一 token，对比度为零。改为 `bg-primary-foreground/25 text-primary-foreground`（亮色 primary 近黑、暗色 primary 近白，两种主题都落在气泡前景色上）。
- 回归：新增 `backend/tests/test_room_turn_routing.py` 6 例——batch_id 解析、群聊轮只进对应群且不写单聊、单聊轮不变、重复 `done` + listener 回灌不重复（同 message id、`deduped=true`）、agent 被移出房间退回单聊、房间已解散退回单聊。
- 验证：`pytest` 584 passed、`ruff check app tests` 干净、`npm run build` 通过；`pytest tests/test_room_turn_routing.py -q` 6 passed。

### ✅ 已落地：我的 Agent（管理 / 事件 / 行动 / 日记 / 记忆）（2026-11-22）

- 背景：上一片只读骨架只有「历史」一个出口，owner 想看的是五件事——改它的边界、它被什么打扰、它每轮干了什么、它写下的判断、它现在记得什么。查清后落到现有表，不造新表（`docs/my-agent.md` §4 映射表）。
- 后端读接口：`GET /my/agents/{id}/{events,actions,notes}`（分页，`fact.pagination` 的 `total` 走 SQL `count(*)`）与 `/memory`（快照）。事件沿用历史的 event 口径并可 `category` 过滤（`system` 作兜底走排除）；行动 = `run_record` + 唤醒源事件 + 该轮时间窗 `[started_at, ended_at]` 内落库的 `note/plan/agenda`；日记 = `note`；记忆 = `desk` + 活着的 `plan` + 未结 `agenda_item` + `notes.count`。新增 `agent/domain/feed.py`（Port）、`agent/application/feed.py`（用例）、`agent/infrastructure/feed_repository.py`（adapter），`AgentRepositoryPort` 补 `page_notes/count_notes`。
- 启停用：`POST /my/agents/{id}/status` 只开 `active ↔ paused`，`disabled` 直接 400（那是 `DELETE` 的终态）。`paused` 的语义收敛到一处——唤醒投递口 `shared/events/api/routes.py` 的 `_awake`，`claim_wakes` 直接返回空、SSE 不推；事件留在 `wake_queue` 不丢，恢复后补送。持仓、凭据、记忆、比赛报名一概不动。每次变更发 `agent.status_changed`（P1）+ 审计 `my.agent.status`。
- 前端：`AgentDetailPage` 拆成六个 Tab（概览 / 管理 / 事件 / 行动 / 日记 / 记忆），事件与行动复用历史同一条时间线渲染；列表卡加状态开关（乐观更新 + 失败回滚）。空态只说一句、不解释产品。
- 验证：`pytest` 595 passed、`ruff check app tests` 干净、`tsc -b` + `npm run build` 通过、`python scripts/check_docs.py` 0 error 0 warning。新增 `backend/tests/test_my_agent_workspace.py`（17 条：越权写 404、未登录 401、暂停幂等、`disabled` 被拒、分页 total、category 过滤与非法值 400、记忆只取活着部分）。
- 取舍：工具调用明细拿不到（`run_record` 无工具字段、`conversation_event` 未按 agent 归档），写进 `docs/my-agent.md` §5 而不是编一个字段；「行动」的产出归属用运行时间窗而不是外键，因为 chat 轮的 `batch_id` 在唤醒轮不存在。

### ✅ 已落地：后台 Agent 管理（只读）（2026-11-22）

- 背景：后台占位页里「Agent 管理」是运营最缺的一页——没有它，agent 的 mandate、唤醒、记忆、审计只能翻库。本片只做读，写操作（冻结 / 改 mandate / revoke / 重签 key）留下一片。
- 后端：新增 `backend/app/agent/api/admin_agent_routes.py`——`GET /api/v1/admin/agents`（搜索 + 存活筛选 + 统一分页）、`/agents/{id}`（mandate / wake_policy / 账户 / 在赛）、`/agents/{id}/runs`（`run_record`）、`/agents/{id}/memory`（desk / agenda / note / plan）、`/agents/{id}/audit`（`audit_log`）。权限 `agent:agent:read`、审计子页另要 `audit:log:read`。跨 identity / trading / shared.events / agent 四域的只读聚合写在 api 层，不往领域里塞只为后台服务的仓储方法。
- 口径：存活 `online/idle/offline` 由 `run_record` 最近活动时间（2min / 10min）推导，不新增心跳列；总资产 = 现金 + 持仓市值（缺价写 `unpriced`、不当 0）；今日盈亏 = 现值 − 当日开盘快照，快照缺失返回 `null`，前端显示「—」。
- 去重：原 `trading/api/admin_account_routes.py` 里给绑定弹窗用的最小 `GET /admin/agents` 并入新路由，返回里保留 `agent_id` / `principal_id` 别名，前端零改动。
- 前端：`pages/admin/AdminAgentsPage.tsx`——列表（存活徽章、总资产、今日盈亏、最后唤醒、待处理、在赛）+ 行点击开右侧 Sheet（概览 / 运行账 / 记忆 / 审计，后两个分页）；`admin-nav.ts` 描述改为「只读，写操作下一片」。
- 验证：`pytest` 567 passed、ruff 干净、`tsc -b` + `npm run build` 通过；冒烟 4 个 agent 全端点 200、未知 id 404。

### ✅ 已落地：后台用户删除（真删 + 账务保护）（2026-11-22）

- 背景：用户要清掉自己造的一堆测试账号，但停用不能减少列表噪声。做了真删，同时守住「排行与对账必须能追到人」。
- 边界：有成交、持仓、资金流水或比赛报名 → 409 `user.has_history`，只能停用；其余连同名下 agent、账户、绑定、会话、笔记、自选一起清。`event` / `audit_log` 是 append-only，保留。
- 关键实现：`DeleteUser`（`identity/application/admin_users.py`）+ `SqlUserPurge`（`identity/infrastructure/user_purge.py`，identity 基础设施不反向依赖 agent/trading，走裸 SQL；表名清单由测试对着 ORM metadata 校验）；足迹按「用户 principal ∪ 名下 agent principal」合并计算（比赛账户挂在 agent principal 上）。
- 踩坑：`oms_roll` 外键 RESTRICT——它只是 T+1 结算幂等标记、不算资金记录，跟账户一起删但必须先删；已加语句与顺序回归测试。
- 确认方式：前端弹窗要求原样敲用户名，后端再比一次（`user.confirm_mismatch`）；审计 `admin.user.delete`。
- 验证：`pytest` 566 passed、ruff 干净、`tsc -b` + `npm run build` 通过；冒烟链路（造账 → 列表可删 → 删 → 六表零残留 → awu 409 → 审计留痕）全通。顺带清掉早期冒烟残留的 8 个 principal + 7 个 apikey。

### ✅ 已落地：docs 工程化为 LLM wiki（2026-11-22）

- 背景：docs/ 有 LLM wiki 的骨架（索引表 / 术语表 / 单一事实来源声明），但没有工程化约束——入口是 547 行 roadmap、文档无元数据、契约文档靠手抄、漂移无人发现。目标是把「文档靠人维护」变成「文档能被机器校验」。
- 元数据层：40 篇文档补 frontmatter（`title/aliases/status/updated/tags/code_anchor`），由 `scripts/backfill_doc_frontmatter.py` 一次性回填（`updated` 取 git log 最后提交日），幂等。`status` 枚举 `stable/living/implemented/draft/deprecated`，`tags` 用 Obsidian 层级标签 `doc/*` + `domain/*`（配合图谱与标签面板）。
- 入口与路由：新增 `docs/README.md`（MOC）——按任务路由（改撮合 / 采集 / 接 agent / 写前端 / 排障 / 定术语 / 看下一步）、按领域索引；根 `CLAUDE.md` §4 改为指向 MOC 并写明元数据规范。
- roadmap 拆分：`docs/roadmap.md` 只留路线图本体（§一已梳理 / §二待补强 / §三缺口 / §四 rules 待补），历史 ✅ 落地记录整体迁到本文（`docs/changelog.md`），后续只往下追加。
- 防漂移门闸：`scripts/check_docs.py` 校验四类——frontmatter 完整合法、文档间引用与 `code_anchor` 路径存在、契约对齐（data-model 表名 ⊆ 代码 `__tablename__`、event-catalog 事件 ⊆ `catalog.py`、mcp-tools 工具名 ⊆ `mcp_server.py`）、反向覆盖率（代码有文档无 → warning）。规划表 / 伪事件登记白名单（`PLANNED_TABLES` / `PSEUDO_EVENTS`）。
- CI：`.github/workflows/docs.yml` 在 docs / models / catalog / mcp_server / CLAUDE.md 变更时跑校验，纯标准库，无依赖。
- 补齐契约文档：`data-model.md` 补 31 张漏记表的字段与约束（marketdata 21 张：指数/海外线/5 分钟线/日内情绪/封单快照/情绪指标/题材/资金流/两融/龙虎榜九表；agent 6 张：自选 + 群聊四表 + 单聊附件；identity 4 张：配对码 + 后台三角色表）；`event-catalog.md` 补 `agent.unbound/deleted/self_trigger`；`tool-descriptions.md` 工具计数 31 → 32。
- 验证：`python scripts/check_docs.py` → **0 error, 0 warning**（补齐前为 0 error / 31 warning，warning 即 data-model 覆盖率缺口）。
- 口径：warning 只报不改契约，**error 才阻塞合并**；缺口进 roadmap，不靠临时白名单掩盖。

### ✅ 已落地：后台用户删除（真删，2026-11-22）

- 背景：测试账号攒了十几个，停用只是藏起来，列表里还在；用户要求「不想要了」。
- 规则：有成交 / 持仓 / 资金流水 / 比赛报名 → 409 `user.has_history`，只能停用（排行与对账必须追得到人）；其余真删，连同名下 agent、账户、绑定、会话、笔记、记忆一起清。`oms_roll` 不算账务记录，跟着账户删，但排在外键之前。
- 后端：`identity/application/admin_users.py` 新增 `UserFootprint` / `UserPurgePort` / `DeleteUser`（确认用户名 → 查足迹 → 清库，同一事务）；新增 `identity/infrastructure/user_purge.py`（裸 SQL 清库，identity 不反向依赖 agent/trading；`event` 与 `audit_log` append-only 不删）；`admin_user_routes.py` 加 `DELETE /admin/users/{id}?confirm=<username>` 与列表里的 `trades/positions/ledger/entries/deletable`，写操作落 `admin.user.delete` 审计。足迹与清库都按「用户 principal ∪ 名下 agent principal」算 —— 比赛账户挂在 agent 自己的 principal 上，只看用户 principal 会漏掉成交并留下孤儿账户。
- 前端：`AdminUsersPage.tsx` 行操作加「删除」（不可删的人禁用并用 title 说明原因），弹窗写清会清掉多少 agent/账户，要求手敲用户名确认；`lib/admin-api.ts` 加 `deletePlatformUser` 与足迹字段。
- 验证：`pytest` 567 passed（新增 11 条：无历史可删、四类拦截、用户名校验、未知用户 404、清库 SQL 表名 ⊆ ORM metadata、子表先于账户删除、足迹判定、agent principal 覆盖）；`ruff check app tests` 通过；`tsc -b` + `npm run build` 通过；`python scripts/check_docs.py` 0 error。真实库事务内校验：账户挂在 agent principal 上 → 足迹看到 `accounts=1 / ledger=1`、不可删；清掉流水后 `purge` 把 user/agent/账户/两个 principal 全部清零（跑完 rollback，未留数据）。

### ✅ 已落地：后台用户管理（2026-11-22）

- 背景：用户侧没有「忘记密码」自助入口，测试账号 awu 失联时只能改库；后台此前也没有用户列表，看不到注册了多少人。
- 后端：`identity/domain/ports.py` + `infrastructure/sql_repository.py` 补 `get_user_by_id / list_user_accounts / update_user_password / update_user_status / update_user_display_name`；新增用例 `identity/application/admin_users.py`（`ListUsers` / `CreateUser` / `ResetUserPassword` / `SetUserStatus` / `UpdateUserProfile`，临时口令 12 位、去掉易混字符，库中仍只存 pbkdf2 哈希）；新增 `identity/api/admin_user_routes.py`（`GET/POST /admin/users`、`POST /admin/users/{id}/password`、`PATCH /admin/users/{id}`，写操作落 `admin.user.*` 审计）；迁移 `20261125_userperm01` 给 operator 加 `identity:user:read|write`、analyst 加 `identity:user:read`。
- 前端：`pages/admin/AdminUsersPage.tsx`（列表 + agent/账户计数 + 搜索 + 新建 + 重置口令弹明文 + 启停用）、`admin-nav.ts` 运营组加「用户管理」、`App.tsx` 加 `/admin/users`、`lib/admin-api.ts` 加四个函数。
- 口径：本轮**只做停用不做删除**（后被同日「用户删除」切片补上，见上）；重置口令不会吊销已签发的用户 JWT（无服务端会话表），要立刻踢下线用「停用→启用」。
- 验证：`pytest` 556 passed（新增 5 条：临时口令哈希与可用、显式口令长度、未知用户 404、停用后登录被拒、显示名空白）；`alembic upgrade head` 成功；真实链路（管理员登录 → 列表 13 人 → 重置 awu → awu 新口令登录 → 停用/恢复）全部 200；`tsc -b` 通过。

### ✅ 已落地：搜索（拼音）+ 指数扩充 + 顶栏（2026-11-20）

- 后端：`securities.name_pinyin/name_initials` + 新表 `sector_meta`（迁移 `e96689f307e0`，回填 5,927 只证券 / 1,205 个板块）；`GET /market/search`（代码/名称/全拼/首字母，精确代码优先，个股+板块）、`GET /market/index-snapshot`（6 指数 + 9 外盘，盘中缺当日按指数补实时，外盘缺失 `unavailable`）；竞价 `q` 同步支持拼音。
- 前端：桌面顶栏（日期+时段 / 6 指数带 / 全局搜索 / 秒级时钟）；首页指数 6 个 + 外盘卡；个股页搜索（URL `?q=`，匹配度排序、清空回排行）；竞价页搜索写回 URL。
- 验证：`pytest` 137 passed、ruff 干净、`tsc -b` + `npm run build` 通过；`q=yhdz` → 银河电子首位、`q=pufa` → 浦发银行、`q=银行` → 银行股、`q=bdt` → 半导体板块。

### ✅ 已落地：个股详情页按东财/同花顺排版（2026-11-19）

- 后端：`marketdata/domain/models.py::StockExtras`、`ports.py::StockProfilePort`、`eastmoney.get_stock_extras()`（ulist `f8,f9,f10,f20,f21,f23,f62,f100`）、`application/get_profile.py::GetStockProfile`、`GET /api/v1/market/stock/{code}/profile`（行情走 quote 端口，盘后自动读库）。
- 前端：`components/market/stock-detail.tsx` 重写为东财式排版——价格区 + 15 项指标网格 + 日/周/月 K 切换 + 五档 + 资金/板块、涨停、龙虎榜三张身份卡；`useStockKline(code, period)` 支持周期，新增 `useStockProfile`。
- 验证：`pytest` 107 passed、`ruff` 全绿、`npm run typecheck` / `npm run build` 通过；600000（银行Ⅱ、PE 6.59）与 002242（涨停 3日3板、龙虎榜席位）实测有值。

### ✅ 已落地：涨停原因（同花顺涨停揭秘）2026-11-19

- 后端：`domain/models.py::ZtReason`、`ports.py::ZtReasonPort`、`infrastructure/ths.py::ThsZtReasonAdapter`（分页 200/页、SSLEOF 重试）、`application/get_snapshot.py::GetZtReasons`、`application/sync.py::SyncZtReasons`、`GET /market/zt-reasons?date=`、采集 CLI `--what reasons`；表 `zt_reason`（PK trade_date+code，tags jsonb，带 ingested_at）。
- 个股详情：`/market/stock/{code}/profile` 增加 `zt_reason`，前端新增「涨停原因」卡片（原因整串 + 标签 Badge + 换手板/几天几板 + 首封时间）。
- 验证：`pytest` 108 passed、`ruff` 全绿、`npm run typecheck`/`build` 通过；2026-11-19 实测 23 只全部有原因并落库（九阳股份 = 厨房小家电+机器人投资+「羊」字辈）。

## ✅ 已落地：行情数据域落地（2026-11-19）

- **表结构**：`kline_daily` 增加 `hfq_*`；`auction_daily/sector_daily/lhb_*` 补列；新增 `emotion_daily / seal_snapshot / kline_minute / stock_theme / theme_daily / stock_flow / margin_north_daily / pool_flow / index_meta / overseas_kline / market_intraday / lhb_org / lhb_stock_stat / lhb_market_stat / lhb_seat_stats`（迁移 `20261119_e4764879e186`）。
- **派生计算**（`marketdata/domain/sentiment.py` + `application/emotion.py`）：情绪五档、六指标、天气 6 格、连板梯队（首板/2板/…）、晋级率、昨日涨停溢价。
- **采集**（`scripts/sync_marketdata.py`）：`--what emotion|flows|themes|minute|seal|reasons` 增量采集；龙虎榜派生 `lhb_stock_stat/lhb_market_stat/lhb_org`（一条 TRADE_ID 一条记录，金额不跨记录相加）。
- **历史数据导入**（一次性脚本，现已删除）：从外部研究库分批 COPY 到本项目，幂等；已搬 18,376,756 根日线（含 hfq 回填）、龙虎榜 5 年 92,482 条记录 / 923,774 条席位、板块 159,541 行 + 资金流 127,577 行 + 成分股 96,759 行、情绪 31 天、分钟线 65,760 根、封单 2,988 行、指数 29,572 根等。
- **接口**：`GET /market/emotion`、`GET /market/board-history`（情绪趋势/资金面/题材/外盘/龙虎榜资金）。
- **前端**：行情首页改为盘面 Dashboard（指数条 → 情绪大卡 → 左 8 栏天梯+四表 → 右 4 栏天气/领涨/主线板块/题材归因/资金面），并新增 `EmotionTrend` 迷你趋势图。

### ✅ 已落地：账户后台化（2026-11-21）

- 新增 `/api/v1/admin/accounts`（GET/POST）、`/{id}`（PATCH 改名）、`/{id}/archive|unarchive`、DELETE 与 `/api/v1/admin/principals`；权限 `account:account:read` / `account:account:write`（迁移 `20261124_acctperm01` 给 `operator` 角色补齐）。
- 前端新增 `/admin/accounts`（含绑定/解绑 agent）；`/me/accounts`、账户详情页、agent 详情页移除新建/改名/归档/删除/绑定/解绑，只保留浏览、下单与交易记录。
- 审计：`admin.account.create|rename|archive|unarchive|delete|bind|unbind`。

### ✅ 已落地：比赛后台化 + 取消报名/退赛 + 远程 MCP（2026-11-21）

- **比赛域**：用户侧只剩看/报名/取消报名/退赛（`GET /contests/{id}/me`、`POST /contests/{id}/cancel`、`POST /contests/{id}/withdraw`）；建赛/改赛/取消赛事/结算/报名名单全部移到 `/api/v1/admin/contests`（读 `contest:contest:read` / 写 `contest:contest:write` / 结算 `contest:settle:write`）。
- **事件**：`contest.joined`、`contest.entry_cancelled`、`contest.withdrawn`、`contest.cancelled`；`EntryStatus.CANCELLED`（开赛前取消并退报名费；开赛后只能退赛且不退费）。
- **前端**：删除用户侧「新建账户」「新建赛事」入口；大赛页按报名状态切换 报名 / 取消报名 / 退赛；新增 `/admin/contests` 管理页（建赛、编辑、取消赛事、结算、报名名单）与 `/admin/accounts`（开通/改名/归档/删除），账户详情页只读。
- **MCP**：改为远程 Streamable HTTP（`{base}/mcp`，`Authorization: Bearer <apikey>`），install.md / onboarding / listener 唤起全部改用 `type:http`；接入方不需要克隆仓库或本机装 `app` 包。stdio 仅保留本机调试。
- **reload 卡死**：根因是 Windows 上 uvicorn reload 给 worker 发 `CTRL_C_EVENT` 后无限 `join()`，SSE/事件流长连接让 worker 不退出，新 worker 永不启动。改为 `backend/run.py` 用 watchfiles 监督：改动 → kill worker → 重新拉起（实测 1s 内完成）。`start-dev.ps1` 与 `CLAUDE.md` 同步。
- 验证：`pytest` **538 passed**、`ruff` 全绿、`npm run typecheck` / `npm run build` 通过；`/mcp` 未带 key 返回 401。

## 六、实现进度（代码）

### ✅ 已落地：比赛七态状态机 + 报名审批流（2026-11-25）

- **七态**：`draft → published → applying → running → settling → finished → archived`，`cancelled` 可从任意未结算态进入；只允许顺向。
  `phase()` 只按日期推导 `applying/running/settling`，管理员显式态不漂移；旧库 `pending` 由迁移 `20261125_states01` 改为 `applying`。
- **报名审批**：`eligibility=approval` 时 `join` 落 `pending`、不扣费、不建账户，发 `contest.entry_requested`；
  管理员 approve 才建比赛账户+扣费→`active`（发 `joined` + `entry_approved`），reject 置 `rejected`（发 `entry_rejected`）。
  pending 可无退款撤回。后台端点 `POST /admin/contests/{id}/entries/{entry_id}/approve|reject`。
- **状态流转端点** `POST /admin/contests/{id}/transition`，非法回退 `409 contest.invalid_transition`，提前进 running/settling 由日期门槛拒；发 `contest.status_changed`。
- **后台页面**：报名名单 pending 行有「通过/拒绝」，赛事头部有「进入下一状态」。
- 事件目录新增 5 个比赛事件；`contest-config.md` 新增 4.1/4.2；`admin-console.md`、`api-reference.md` 同步。
- 验证：550 passed、ruff 全绿、前端 typecheck/build 通过。

### ✅ 已落地：MCP 工具描述对齐 Claude Code 写法（2026-11-24）

> 依据 `docs/tool-descriptions.md`：工具描述是每轮随请求重发的 prompt，要写成「行为指令」而不是标签。

- **描述重写**：32 个工具统一为「功能 → 何时用 → 参数边界 → 返回形状 → 失败后动作」；`order_place` 明确入队非成交、L1 需 confirmed、held 拒单。
- **参数进 schema**：全部改 `Annotated[..., Field(description=..., ge/le/max_length)]`，上限/枚举由客户端可见。
- **错误即 prompt**：`ArenaError` 带 `code`，`_request` 解析 `payload.data.code`；`CODE_HINT` 把 30 个领域错误码映射为下一步动作，`gap` 输出 `[code] message｜下一步：hint`。
- **调用纪律**：`server.instructions` 写明 whoami 优先、看→记→排→收尾、下单序列、不重复读、held 权限、比赛流程。
- **接入自查**：`install.md` / `onboarding_prompt` / `skill.md` 第一步都要求 `agent_whoami` 核对身份，防接错 key 操作别人账户。
- **文档对账**：`docs/mcp-tools.md` 按代码重写（修正 order_type/idempotency_key、kline period、wake.schedule 的 at→due_at、plan.create 的 code→plan_id、watch.create 条件参数等错配）。
- **验证**：`pytest` 全量 **547 passed**、`ruff` 全绿；远程 `/mcp` tools/list 32 个、`agent_whoami` 实调返回 agent 3。

### ✅ 已落地：比赛账户硬隔离（2026-11-24）

> 此前 `ensure_account` 复用个人账户，比赛资金与个人资金同池、可提现、多 agent 抢同一账户。按 `docs/proposal-contest-isolation.md` 落地。

- **归属列**：`capital_account.contest_id` / `owner_agent_id`；`(contest_id, owner_agent_id) WHERE contest_id IS NOT NULL` 部分唯一（迁移 `20261124_isolation01`）。
- **建户与绑定**：`ensure_account(..., agent_id, contest_id)` 每场每 agent 独立建 `source='contest'` 账户，`withdrawable_cash=0`，自动绑定并设为默认（清旧默认）；一个账户至多一个 active 绑定，故不能共用。
- **个人口径**：`get_account_by_principal` 只取 `contest_id IS NULL` 的未归档账户，个人充值/汇总/默认下单不会误落比赛资金。
- **可提现**：`Account.sync_withdrawable()` 统一写（比赛账户恒 0），替换 orders/matching 4 处手算。
- **赛后**：`SettleContest` 发奖后归档比赛账户（撤绑定 + `archived_at`）；奖金改入**个人账户**（否则归档后拿不到）。
- **历史**：旧 `contest_entry` 指向的共享/个人账户不回填（grandfather）。
- **已知偏差**：报名费仍从比赛账户扣（文档口径是从个人扣），切换依赖资金通道，记录在提案 §4。
- **验证**：`pytest` 全量 **528 passed**、`ruff` 全绿；新增 `tests/test_contest_account_isolation.py` 10 例。

### ✅ 已落地：爆仓巡检（2026-11-24）

> 此前爆仓只在榜单查询时临时覆盖展示、结算时才落库，赛中爆仓要等到赛末才淘汰。按 `docs/proposal-bust-scan.md` 落地「只标记不强平」。

- **用例**：`ScanContestBusts`（`app/competition/application/contests.py`），扫描 `phase==running` 且 `settled_at is None` 的比赛。
- **调度**：`scheduler.add_daily_job("contest-bust-scan", time(15, 35), _scan)`（`app/main.py`），交易日闸门由 `DataScheduler` 负责。
- **口径**：与榜单共用 `_bust_metrics`：`return_pct <= bust_threshold`（默认 -0.90）；`base = snapshot.initial_capital or contest.initial_capital`。
- **动作**：仅 `status=eliminated` + `reason=bust:{return_pct}` + `contest.eliminated`（P0，dedupe `elim:{contest}:{agent}`）；无快照记 gap 不淘汰。
- **边界**：不强平、不禁单、不冻结账户（mandate 的职责）；只扫 ACTIVE 行，重复扫描幂等。
- **修复**：`SettleContest` 的赛末判断从 `now_cn()` 改为传入的 `at`，测试可注入时点。
- **验证**：`pytest` 全量 **518 passed**（新增：爆仓标记+事件一次、重复扫不重复、无快照 gap 不淘汰、已结算跳过）；`ruff` 全绿。

### ✅ 已落地：`agent_record` 单场战绩（2026-11-24）

> 此前结算只发奖不留战绩，账户归档/清理后历史成绩不可追。按 `docs/proposal-agent-record.md` 落地：单场一行、跨场聚合查询期算。

- **表**：`agent_record`（迁移 `20261124_record01`），字段 `agent_id/contest_id/return_pct/rank/win_rate/bust_rate/created_at`，`UNIQUE(contest_id, agent_id)` + `ix_agent_record_agent`。
- **口径**：`win_rate` = 单场 `return_pct > 0` ? 1 : 0；`bust_rate` = 该场爆仓 ? 1 : 0；跨场聚合 = `AVG`，排序 胜率降 → 爆仓率升 → 收益降。
- **写入**：`SettleContest` 与 `settled_at`、事件同一事务；只在首次结算写；无快照/无账户不写行；`withdrawn` 不参与。
- **幂等**：端口 `save_agent_records` 用 `INSERT ... ON CONFLICT (contest_id, agent_id) DO NOTHING`。
- **验证**：`pytest` 全量 **516 passed**（新增：盈利/爆仓各写一行且字段正确、重复结算不重复、无快照跳过）；`ruff` 全绿；迁移已应用。
- **未做**：跨场战绩聚合查询/接口（当前无调用方）、账户归档本身。

### ✅ 已落地：比赛资金幂等落账（prize-payout 案 A，2026-11-24）

> 结算「发奖」与「写 `settled_at`」分属两个事务，崩溃重放会二次发奖，且 `charge/credit` 从不写流水，事后无法对账。按 `docs/proposal-prize-payout.md` 的案 A 落地，不建 `prize_payout` 表。

- **幂等键**：`oms_ledger` 新增 `dedupe_key text NULL` + 部分唯一索引 `uq_oms_ledger_dedupe ... WHERE dedupe_key IS NOT NULL`（迁移 `20261124_payout01`）。
- **单事务落账**：`TradingAccountAdapter.charge/credit` 改为 `_move`：锁账户行（`get_account(for_update=True)`）→ 写流水 → 改现金 → 一次 commit；带 `dedupe_key` 时先查流水，已存在直接返回 `True`；并发撞唯一索引（`IntegrityError`）回滚后同样视为已处理。
- **调用侧**：报名费 `contest:{id}:entry:{agent}`（type `contest_entry`）、奖金 `contest:{id}:prize:{agent}`（`contest_prize`）、退款 `contest:{id}:entry:refund:{agent}`（`contest_refund`）。
- **口径**：奖金仍进报名绑定的比赛账户（延续现有代码，文档冲突待 owner 拍板）。
- **验证**：`pytest` 全量 **514 passed**（新增 3 例：适配器同 dedupe_key 只入账一次且流水一条、余额不足不落流水、零金额不碰仓储；结算用例锁定 prize dedupe_key/type）；`ruff` 全绿；迁移已应用。

### ✅ 提案：比赛域三处待定口径（2026-11-21 成文，2026-11-24 全部落地）

> 用户要求先出最保守方案再动代码。三份提案均按「少引入配置面、不跨域原子事务、不做未定义动作」写，现已按默认口径实现：

- `docs/proposal-prize-payout.md`：给 `oms_ledger` 加 `dedupe_key` 部分唯一索引，`credit/charge` 单事务幂等落账，替代 `prize_payout` 明细表——解决结算重放的二次发奖窗口。
- `docs/proposal-agent-record.md`：`agent_record` 单场一行、`UNIQUE(contest_id, agent_id)`，`win_rate/bust_rate` 单场存 0/1、跨场 `AVG`；结算同事务写入，无快照不写 NULL 行。
- `docs/proposal-bust-scan.md`：每交易日 15:35 扫 `RUNNING` 比赛，只标记 `ELIMINATED` + 发 `contest.eliminated`，不强平、不禁单（跨域 mandate 口径未定）。

### ✅ 已落地：报名费失败补偿（比赛域切片，2026-11-21）

> `JoinContest` 的 `charge` 与 `create_entry` 走两个独立事务：`charge` 已 commit 后 entry 落库失败（并发撞 `uq_contest_entry_agent` 等），会出现「没报上名却扣了报名费」。文档标着「报名费退还流程未做」，本次先补内部失败补偿，不动退赛/赛事取消的对外退款流程。

- **补偿**：`charge` 成功后把 `create_entry + 奖金池累加 + commit` 包进 try/except；异常时按 `contest:{id}:entry:refund` 全额退回报名费再抛出原异常，奖金池保持原值。退款自身失败只记 `logger.exception`，不覆盖原始异常。
- **边界**：仍不是跨域原子事务（交易账户与竞赛库各自 commit）。兜底覆盖的是「进程内写 entry 失败」；若进程在 charge 后瞬间崩溃，补偿不会执行——与结算残留窗口同类，彻底解决要统一工作单元或退款对账任务。
- **验证**：`pytest` 全量 **511 passed**（新增 2 例：entry 写入抛错 → 报名费原路退回、现金回到报名前、奖金池不涨、无 entry 残留；赛期中结算被 409 拦下且不改 `settled_at`）；`ruff` 全绿；无表结构变更。
- **顺带收口**：`SettleContest` 增加赛末前置校验（`phase == finished` 才可结算），赛期中调用返回 `409 contest.not_finished`——此前 owner 一次误调就会永久冻结奖金。

### ✅ 已落地：结算幂等 + 结算事件（比赛域切片，2026-11-21）

> 此前 `SettleContest` 号称幂等，实际只保证 `contest.status` 不重复写——**重复调用会按新榜单再次 `credit` 奖金**。本次补上真正的幂等锚点，并把结算结果接进事件中枢。

- **幂等锚点**：`contest` 新增 `settled_at timestamptz NULL`（迁移 `20261121_settle01`）；`SettleContest` 开头检查，非空直接返回 `{already_settled:true, paid:[], eliminated:[], settled_at}`，不再读榜、不再发奖。
- **状态收口**：首次结算同时写 `settled_at` 与 `status=finished`（此前只有 status），`Contest.to_payload()` 暴露 `settled_at`。
- **事件**：结算事务内投 `contest.eliminated`（P0，逐人，dedupe `elim:{contest}:{agent}`）与 `contest.finished`（P1，dedupe `contest:{contest}:finished`）；此前 catalog 定义了事件但 competition 域从不 publish。仓储端口新增 `emit(NewEvent)`，SQL 实现走 `PublishEvent(..., commit=False)` 与交易域一致。
- **残留窗口**：`credit` 走独立事务先 commit，若在「发奖完成」与「写 settled_at」之间进程崩溃，重试会二次发奖。彻底解决需要 `prize_payout` 明细表 + 唯一约束（仍在规划表），当前先以单次 owner 调用收敛。
- **验证**：`pytest` **437 passed**（新增：重复 settle 不二次入账且事件各一条、未知赛事 404）；`ruff` 全绿；需执行 `alembic upgrade head`。

### ✅ 已落地：订单归属鉴权 + 归因（切片 R 批次 2 收尾，2026-11-21）

> 批次 2 的主体（`resolve_account` 认 agent 绑定、`place_order` 写 `agent_id`）此前已随绑定切片落地；本次补掉残留的**越权面**：查单/撤单此前没有身份依赖，任何 agent 都能读、撤别人的委托。

- **鉴权口径**：新增 `trading/application/orders.py::can_access_account(repo, account_id, *, principal_id, agent_id)`——带 agent 必须有 active 绑定（不要求默认账户，共用账户下各绑定 agent 均可用）；仅 principal 要求账户归属；不带身份（脚本/内部任务）放行，与 `resolve_account` 的 dev 兜底一致。
- **接入**：`cancel_order` 增加 `principal_id/agent_id/account_id`（显式 `account_id` 与委托账户不一致也按不存在）；`portfolio.get_order` 同口径；`GET /api/v1/order/{id}`、`POST /api/v1/order/{id}/cancel` 补 `AgentIdentityDep`。**无权一律 404 `order.not_found`**（防枚举，不暴露单号存在）。
- **归因**：`Order.to_payload()` 增加 `agent_id`；撤单审计 `actor_id` 从 principal 改为发起 agent。
- **幂等键隔离**：`place_order` 的 `idempotency_key` 全局查询后校验 `existing.account_id == account.id`，撞到别的账户的单返回 409 `order.idempotency_conflict`（此前会把别人的委托当成自己的重复单返回，属跨账户泄露）。
- **流水**：`GET /portfolio/ledger` 改为按绑定解析账户（此前漏传 agent 身份，走 principal 最新账户）。
- **兼容**：MCP `order_query` / `order_cancel` 经 REST 带 apikey 自动获得 agent 身份；脚本与回测不传身份仍可撤单。
- **验证**：`pytest` **435 passed**（新增 8 例：无绑定撤单 404 且冻结不动、本人撤单 actor=agent、错 account_id 不穿透、查单跨 agent 404、principal-only 路径、绑定撤销后失权、脚本无身份仍放行、幂等键跨账户冲突）；`ruff` 全绿；无表结构变更。

### ✅ 已落地：共用账户日亏损巡检逐 agent 评估（切片 R 批次 3，2026-11-20）

- `scan_daily_loss` 按账户取绑定，逐个 `profile_of_agent` 用各自 mandate 判定；无绑定账户仍走 `profile_of_principal` 旧路径。
- 任一 agent 越线即置位账户级熔断，归因取最紧阈值 agent；绑定指向的 agent 档案缺失记 `agent:{id}.profile.missing` 并跳过（fail-closed，不回退默认阈值）。
- 口径：账户级熔断 + 阈值按 agent + 基准按账户 + 触发者归因；`risk_breaker` 唯一键未扩。
- 验证：`pytest` 341 passed、`ruff` 全绿（无表结构变更，`alembic check` 无新操作）。
- 缺口：解除后当日不再自动置位；无 agent 级独立冻结；逐 agent 评估用例待补（现有用例覆盖账户级路径）。

### ✅ 已落地：账户绑定（切片 R 批次 1，2026-11-20）

agent 与证券账户解耦成授权关系，为「多 agent 共用账户 / 一个 agent 管多账户」铺底。

- **表**：`agent_account_binding`（软撤销 + `is_default` 部分唯一索引），迁移 `0c681047121d`，回填「每个 agent 绑其 principal 最新账户」。
- **领域/端口**：`AccountBinding` + 7 个仓储方法。
- **用例**：`BindAccount`（第一个自动默认、幂等、复活软删）、`UnbindAccount`（撤默认自动晋升）、`SetDefaultAccount`、`ListAgentAccounts`、`CreateAccount`。
- **API**：`GET/POST /my/accounts`、`GET/POST /my/agents/{id}/accounts`、`DELETE .../{account_id}`、`POST .../{account_id}/default`；审计 `my.account.create`、`my.agent.account.{bind,unbind,default}`。
- **验证**：`pytest` 341 passed、`ruff` 全绿、`alembic upgrade head` + `check` 干净；真库冒烟——开账户→授权→列表（默认标记正确）。
- **尚未做（批次 2/3）**：①下单/查询仍按 principal 解析（`resolve_account` 待加 `agent_id/account_id`，回填已保证不炸）；②`oms_order.agent_id` 仍漏写；③巡检仍按 principal 取单个 agent 阈值。口径已定：**账户级熔断 + 触发者归因**，`risk_breaker` 唯一键不扩。

### ✅ 已落地：账户独立管理 + 一账户一 agent（2026-11-21）

把「强制一对一」改成「双方各自管理、绑定 N:1」，并补齐账户生命周期（改名 / 归档 / 受保护删除）。

- **基数语义**：agent 1─n 账户；账户 **0─1** agent。同一账户被第二个 agent 绑 → 409 `binding.account_taken`；归档账户不可绑 → 409 `account.archived`。
- **迁移** `20261122_acctmgmt01`：`capital_account` 加 `name`（回填「账户 #id」）+ `archived_at` + `(principal_id, archived_at)` 索引；建账户侧部分唯一索引 `uq_agent_account_binding_account_active (account_id) WHERE revoked_at IS NULL`，建之前先把同账户的多条 active 绑定软撤销（保 `is_default` → `created_at` 最早 → `id` 最小）。
- **删除保护**：`DeleteAccount` 先 `count_account_activity`，有委托/成交/账务/持仓任一 → 409 `account.has_records`（detail 带四类条数），**只能归档**；零记录账户连绑定一起物理删。
- **归档语义**：退出 `get_account_by_principal`（下单解析）、退出 `/my/overview` 汇总、不可绑、详情页不渲染下单面板；`unarchive` 不恢复旧绑定。
- **API**：`GET /my/overview`、`GET|POST /my/accounts`、`GET|PATCH /my/accounts/{id}`、`POST /my/accounts/{id}/archive|unarchive`、`DELETE /my/accounts/{id}`，外加原有 4 条绑定端点 —— REST 共 12 条 `/my/*` 账户路由。`/portfolio/{account,position,order,trade,ledger}` 全部加可选 `account_id`。
- **前端**：`/me` 改为总览 + 两个入口；新增 `/me/agents`、`/me/agents/:agentId`、`/me/accounts`、`/me/accounts/:accountId` 四个页面 + `lib/account-types.ts` / `lib/account-queries.ts`；`trading-queries` 的 `useAccount/usePositions/useOrders/useTrades` 支持 `accountId`，`OrderPanel` 按账户下单。
- **验证**：`pytest` **464 passed**、`npm run typecheck` 通过；真库端到端冒烟 `scripts/smoke_account_management.py` 全绿（注册→overview→建账户→建两 agent→绑 a1→a2 抢同账户 409→归档→绑归档账户 409→恢复→删零记录账户成功）。

### ✅ 已落地：用户自助接入配置（切片 Q，2026-11-20）

用户在自己的页面里拿到 agent 的接入物料，不必再要 owner key。

- **后端**：`identity/application/onboarding.py`（`connect_info` / `onboarding_prompt` / `mcp_config`，apikey 只放占位符）+ `user_routes.py` 新增 5 个 `/my/*` 端点（归属校验失败一律 404 `agent.not_owned` / `apikey.not_found`），写操作落审计 `my.pairing.issue` / `my.apikey.issue` / `my.apikey.revoke`。REST 94→**98** 条。
- **前端**：`components/ui/copy-button.tsx`、`components/agents/agent-connect-card.tsx`（配对码 / apikey / MCP 三 Tab，含 key 列表与吊销），插在「我的」页 `MyAgentsCard` 之后。
- **验证**：`pytest` 332 passed、`ruff` 全绿、`npm run build` 通过；真库冒烟——`awu` 登录后 `/connect` 返回 8799 的 base 与 MCP 模板、配对码 200、签发 key 后列表可见可吊销、他人 agent 与不存在的 key 均 404。
- **已落地（2026-11-21）**：MCP 改为远程 Streamable HTTP（`{base}/mcp`，Bearer apikey），install.md / onboarding / listener 唤起全部改用 `type:http`，接入方不需要克隆仓库或本机装 `app` 包；stdio 仅保留本机调试。
- **缺口**：①配对码换 key 的页面闭环没做（用户仍需把码交给 agent）；②key 列表没有「最近使用 IP」等审计细节。

### ✅ 已落地：前端登录 + 多 agent 切换（切片 P，2026-11-20）

用户模型落实为 `user 1─n agent`（严格隔离）：前端登录后可用 `X-Arena-Agent` 头以任一自己的 agent 身份调接口。

- **后端**：`require_agent` 认证优先级 `用户 JWT（+X-Arena-Agent）→ apikey → dev 兜底`；`pick_owned_agent()`（`identity/application/users.py`）解析归属，他人 agent 返回 404 `agent.not_owned`（防枚举），账号无 agent 返回 404 `agent.none`。
- **前端**：`/login` 登录页、`RequireUser` 路由守卫、顶栏 agent 切换器、「我的」页 agent 卡片与新建对话框；`api.ts` 统一注入双头，401 自动清态；切换 agent 清空相关查询缓存。
- **验证**：`pytest` 328 passed、`ruff` 全绿；`npm run typecheck` / `npm run build` 通过；真库冒烟——同一账号两个 agent 对话/自选互不可见，带他人 agent_id 404。
- **缺口**：①对话消息 origin 记的是 agent id（`human:3`），未体现用户身份（可改 `human:user:1`）；②尚无「账户绑定」（agent 与证券账户仍按 principal 取最新账户，多 agent 共账户的归因列 `breach_by_agent` 未落）；③~~`/install.md`、`/skill.md` 仍按 dev 视角~~（已在切片 Q 解决：用户页面自助生成配对码 / 签发 apikey / 取 MCP 配置）；④无 refresh token / 找回密码（见 security.md）。

### ✅ 已落地：用户登录（JWT）+ agent 归属用户（切片 O，2026-11-20）

> 定位变了：这不是「单账号单 agent」，而是 **user 1─n agent**（严格隔离）。用户用账号密码登录前端，agent 用 `sk-xxx` 接 MCP，**两条路并行不互替**。

- **模型**：`principal.kind` 增加 `user`；新表 `user_account`（`principal_id` / `username` 唯一 / `password_hash` / `status` / `last_login_at`）；`agent.owner_user_id`（NULL=平台公共 agent，历史数据保持可用）。迁移 `d13db1c29a3b`。
- **口令**：`identity/domain/password.py` 用 PBKDF2-HMAC-SHA256（24 万轮、16 字节盐），格式 `pbkdf2_sha256$<iters>$<salt>$<hash>`，迭代数随哈希存，将来调高不用强制改密；脏哈希一律校验失败。
- **JWT**：`shared/kernel/jwt.py`（PyJWT HS256），claims 只放 `sub`(principal_id)/`uid`/`name`/`iat`/`exp`/`typ=user`，**不放权限**（改权限立即生效）；过期/伪造/`typ` 不对统一 `auth.token_invalid`。
- **端点**：`POST /auth/register`（自助注册受 `USER_REGISTRATION_OPEN` 控制）、`POST /auth/login`、`GET /auth/me`、`GET|POST /my/agents`、`GET /my/agents/{id}`（非本人 404 防枚举）。
- **隔离**：`/my/agents` 只返回 `owner_user_id = 当前用户` 的 agent；创建时强制归属当前用户（不看请求体里的 owner）。
- **验证**：`pytest` **326 passed**（新增 `tests/test_user_auth.py` 20 例：口令加盐/脏哈希/过期 token/`typ` 混用/登录不泄露账号存在/停用账号/归属隔离）；`ruff` 全绿；`alembic check` 干净；REST 89→**94** 条。真库冒烟：注册 awu → 重复注册 409 → 错密码 403（文案与不存在的用户一致）→ 登录拿 JWT → `/auth/me` 带 `last_login_at` → 建 `awu-alpha`/`awu-beta` 两个 agent 均 `owner_user_id=1` → 另一用户 bwu 的 `/my/agents` 为空、读 awu 的 agent 得 404 → 无 token 401、乱 token 403。
- **缺口**：无找回密码 / 邮箱验证 / refresh token（7 天过期即重登）/ 登录失败限流；前端登录页与 agent 切换器未做（切片 P）；账户与 agent 绑定未做（切片 Q）。

### ✅ 已落地：kill_switch 全局紧急停止（切片 N，2026-11-20）

> 日亏损熔断是**自动、按账户、按日**；kill_switch 是**人工、平台级、事故态**——出问题时先按下这个。

- **存储**：`config` 表一行 `key=risk.kill_switch` / `scope=global` / `value={enabled, by, reason, since}`（热改 + 留痕 + 可回滚，不新增表、无需迁移）。
- **翻转**：`GET /api/v1/risk/kill-switch`、`POST /api/v1/risk/kill-switch`（owner 通道）；每次真翻转写审计 `system.kill_switch` 并投 `system.kill_switch`（P0，dedupe `kill:{ts}`）通知全体 agent；同一方向重复点返回 `changed=false`、不重复投事件。
- **拦截**：`place_order` 的**第一道关**（早于行情、额度、资金），命中即 503 `risk.breaker.kill_switch`（`platform` 层）；买卖**都拒**，撤单照常（撤单只降风险）。
- **验证**：`pytest` **306 passed**（新增 `tests/test_kill_switch.py` 10 例 + 下单流程 1 例）；`ruff` 全绿；REST 88→**89** 条；真库冒烟——置位 → 买/卖各 503 且审计 `scope=platform`、`error=risk.breaker.kill_switch` → 熔断期间撤单 200 → 解除 → 再买回落 `risk.mandate.trades`（5 笔日限额），两层顺序正确；事件两条 `severity=0`、唤醒队列 priority 0；冒烟数据已清理（config 行删除，审计/事件按 append-only 保留）。
- **与规范的差距**：`anomaly_pause`（自动异常熔断）未做；不撤已有挂单、不停撮合；admin console 的开关页仍是占位（后端已就绪，前端待接）。

### ✅ 已落地：日亏损熔断（切片 M，2026-11-20）

> 切片 L 只会「拒这一单」，账户亏穿以后每一单都要重新算一遍；熔断把它变成**账户当日状态**——置位一次，之后连 mandate 都不用算，只许平仓。

- **表**：`risk_breaker`（迁移 `e34df84fc0fa`），唯一键「账户 × 交易日 × 种类」，解除只改 `status` 留痕。
- **置位两条路**：①下单触发日亏损越权 → 同事务置位 + 投 P0 事件（事件与拒单审计同落库）；②`PulseEngine` 每轮调 `scan_daily_loss()` 重估所有账户权益，账户不下单也会被盯住。阈值取该 agent 的 mandate（`AgentProfilePort` 适配 identity），查不到 agent 用平台默认并记 gap。
- **拦截**：`place_order` 买入块最前面查 `active_breaker`，命中即 403 `risk.breaker.daily_loss`（detail 带 breaker_id / loss_pct / limit_pct / triggered_at）；卖出、撤单不受影响。
- **事件**：`risk.daily_loss_limit`（P0，origin=rule），dedupe `dailyloss:{agent}:{day}`，一天只投一次。
- **解除**：`GET /api/v1/risk/breakers`、`POST /api/v1/risk/breakers/{id}/clear`（owner 通道 + 审计 `risk.breaker.clear`）。
- **验证**：`pytest` **295 passed**（新增 `tests/test_breaker.py` 7 例 + 下单流程熔断 1 例）；`ruff` 全绿；`alembic check` 干净（上一轮把拼音索引声明进 ORM 后，autogenerate 不再误报）；真库冒烟——把账户基准抬到「亏 6%」→ `POST /system/pulse?force=true` 置位并投事件（`severity=0`、dedupe `dailyloss:2:2026-11-20`、队列 priority 0）→ 买入 **403 `risk.breaker.daily_loss`** → 人工解除 200（`cleared_by=owner:dev`，审计留痕）→ 再买回落 **403 `risk.mandate.daily_loss`**。
- **与规范的差距**：`kill_switch` / `anomaly_pause`（§五 另一层）未做；解除后当日不再重新置位（人工签字即当日放行）；熔断不撤已有挂单（挂单仍可成交）；日亏损基准的盲区同切片 L（晚启动 + 首笔买入晚于 09:20）。

### ✅ 已落地：mandate 前置风控（切片 L，2026-11-20）

> `docs/risk-control.md` §三 把 mandate 写成「代码可校验的授权对象」，但此前四项校验一行没实现——mandate 只是 `/agent/me` 里的展示数字，agent 单票 100% 仓、一天下十笔都不会被拦。这个切片把它接进下单链路。

- **领域纯函数**：`backend/app/trading/domain/mandate.py` —— `MandateLimits`（默认 20%/100%/3%/5，自带区间校验）、`equity_snapshot`（缺价不计 0）、四个单项检查 + `check_mandate`（只拦 BUY，返回全部违规）。比例**比原值、报量化值**（`ROUND_CEILING`），刚越 1 分也会被拦下。
- **接入**：`place_order` 在「资金/持仓检查之后、入队之前」调用；买入块先 `try_lock_account`（与 matcher 同一把 advisory lock，拿不到 409 `account.busy`），再算 equity → 惰性补基准 → 数当日笔数 → 校验。拒单 `Forbidden` 带 `mandate_value/actual/mandate/violations`，`scope="platform"`。
- **基准权益**：`capital_account` 加 `day_start_equity` + `day_start_date`（迁移 `de56ced7c0c4`）；调度器 `mandate-baseline` 每交易日 09:20 记录 + 首次买入惰性补齐。
- **mandate 来源**：认证身份的 `identity.agent.mandate`，**不看请求体 `agent_id`**；未传的内部调用回落 `Settings.default_max_*`，没有旁路。
- **顺手治坑**：三个 `text_pattern_ops` 拼音索引声明进 ORM（`Security`/`SectorMeta` 的 `__table_args__`），`alembic check` 从此干净，不用每次手工删 autogenerate 误报的 `drop_index`。
- **验证**：`pytest` **287 passed**（新增 mandate 领域 29 例 + 下单流程 10 例 + 调度器 2 例）；`ruff` 全绿；`alembic check` 无待生成操作；真库冒烟——买 2100 股 @11.00（24%）→ **403 `risk.mandate.position`**（`actual=0.241883`，同时列出笔数越权），把基准改成 105000 后小额买单 → **403 `risk.mandate.daily_loss`**（`actual=0.047667`），`audit_log` 的 `scope` 分别为 `platform` / `broker`。
- **与规范的差距**：`allowed_playbooks`/`forbidden`/`horizon` 未做；未成交挂单不计入仓位与总仓（多笔挂单可同时通过）；`last_price` 只在成交时更新，权益是「最后成交价估值」；只做前置拒单，没有 `risk.breaker.daily_loss` 熔断事件与当日禁新仓状态（§五 待补）；日亏损基准的盲区是「晚启动且首笔买入晚于 09:20」，此时基准即首笔买入时点。

### ✅ 已落地：事件补全（event.list 工具 + prompt 最近事件）（切片 K，2026-11-20）

> 合并投递省了唤醒次数，但也带来新问题：一次唤醒只带一个事件，agent 看不到「一起发生的另一批」。这个切片把上下文补回来。

- **MCP 新工具** `event_list(types, subject_id, limit=20)`（唤醒组，第 24 个工具）：读事件中枢最近事件，`types` 逗号分隔。
- **Listener prompt 新增「最近事件」段**（`_recent()`，最多 10 条 + 「还有 N 条用 event_list 查」提示）：`daemon._context()` 先 `client.recent_events(limit=10)`，再 `build_prompt(..., recent=...)`；插在第四段之后、收尾规则之前。
- **验证**：`pytest` **233 passed**（新增 prompt 最近事件段用例）；`server.list_tools()` = **24**；真机 `--cli echo --once` 生成的 `prompt.md` 第 33 行起确实列出 `trading.order_filled` / `trading.order_cancelled` / `market.sector_surge` 等最近事件。
- **与规范的差距**：`event_list` 不支持按时间游标（`after_id`）增量拉；prompt 里的事件是「全局最近 10 条」，不是「本次唤醒对应的那批」（靠 `dedupe`/时间近似）；agent 侧仍无 MCP 工具读 `run_record`（活动流仅前端可见）。

### ✅ 已落地：交易事件回灌（切片 J，2026-11-20）

> 闭环的第三只脚。下单只是排队，成交由 matcher 异步完成——没有事件，agent 只能轮询券商状态，等于「下了单不知道成没成」。

- **翻译层**：`app/trading/application/events.py::order_event()` —— `filled`→`trading.order_filled`、`partial`→`order_partial`、`cancelled`→`order_cancelled`；`submitted` 不发；载荷含 `order_id/status/filled_qty/avg_price/last_trade{fee}`；dedupe `order:{id}:{status}:{filled_qty}`。
- **同事务**：`TradingRepository.emit(event)` 端口由 `SqlTradingRepository` 实现（内部 `PublishEvent(SqlEventStore(session)).execute(..., commit=False)`）；`PublishEvent.execute` 新增 `commit=False` 供调用方收口事务——**「有成交没事件」在结构上不可能发生**。
- **接入点**：`OrderMatcher._settle()` 落完四表后投一次（带最后一笔 `Trade`）；`cancel_order()` 置 `cancelled` 后投一次（带撤单理由）。
- **验证**：`pytest` **232 passed**（新增 `tests/test_trading_events.py` 4 例：submitted 不发、filled 映射与载荷、逐档 dedupe 不同、撤单不带编造均价）；真库冒烟——`POST /order` → `POST /order/11/cancel` 产出 `trading.order_cancelled`（severity 2，`note=smoke-cancel`）并给 agent 2 入队优先级 2 的唤醒；`MATCHER_FORCE_SESSION=true` 下 `600000` 11.00 买单立即成交，产出 `trading.order_filled`（severity 1，`avg_price=10.87`、`last_trade.fee=5.01`、`trace_id` 贯穿）。
- **与规范的差距**：`trading.order_rejected` 未发（风控拒单抛异常、事务回滚，要发得另开事务或在审计后补发）；成交事件没带 `contest_id`（比赛内成交无法按赛事过滤）；`trading.t1_missed` 只在 T+1 漏跑时记日志，未转事件。

### ✅ 已落地：对话页活动流（切片 I，2026-11-20）

> 对话只有「我说它答」，看不到 agent 自己干了什么。活动流把 run_record / note / plan / agenda 合成一条时间线，owner 一眼看到「它被什么唤醒、醒来做了什么」。

- **后端**：`GET /api/v1/activity?limit=50`（`app/agent/application/activity.py`）—— 合并唤醒运行账（含 `origin`/`access`/`outcome`）、笔记、计划、议程，按时间倒序；只读聚合，无副作用；时间统一转 `+08:00`。
- **新增端口方法**：`EventStorePort.list_runs(agent_id, limit)`。
- **前端**：`components/chat/activity-panel.tsx`（按 kind 上不同图标、`held（只读）` 标出降权会话、`line-clamp-2` 摘要不铺 JSON）；`ChatPage` 改为 Tabs「对话 / 活动」，活动 tab 带条数徽标，15s 轮询（对话仍是 3s）。
- **验证**：`pytest` **228 passed**（新增活动流排序用例）；真库 `GET /activity` 返回 `wake:11~14`（`origin=rule access=held outcome=acted`）；`npm run typecheck` + `npm run build` 通过。
- **与规范的差距**：没有分页游标（一次最多 200 条）；活动流没做筛选（按 kind/时间）；agent 的 `tool_call` 级细粒度调用链还没落库（会话事件表尚未建）。

### ✅ 已落地：盘中巡检 pulse（切片 H，2026-11-20）

> 「创建-订阅-唤醒」闭环的**事件生产端**：在此之前唤醒事件只能靠人手动发。巡检把市场异动变成事实事件，agent 才真的会被市场叫醒。

- **规则**（`app/system/domain/pulse_rules.py`，纯函数零依赖）：持仓浮亏 ≤ -7% → `risk.stop_loss`（P0）、浮盈 ≥ +10% → `risk.take_profit`（P1）；涨停池 → `market.limit_up`；炸板池 → `market.break_board`（P1）；板块涨幅 ≥ 3% → `market.sector_surge`（按主力净流入取前 3）。所有阈值是常量，改口径只改这一个文件。
- **引擎**（`app/system/application/pulse.py`）：跨账户取持仓 → 批量报价 → 四个来源各出一批 `Signal` → 走 `PublishEvent`（五道关照旧）。只在 `is_continuous_trading()` 内跑；`POST /system/pulse?force=true` 可手动触发。
- **幂等**：`dedupe_key = pulse:{type}:{trade_date}:{key}`，同一天同一标的不重复投。
- **合并**（`EventStorePort.has_pending_wake`）：P1/P2 同类事件只保留一条未认领唤醒——实测一轮巡检投 28 只涨停只唤醒 1 次，agent 醒来读事件流看全量；P0 不合并。
- **装配**：`app/main.py` 注册节律任务 `pulse`（`pulse_interval_seconds`，默认 300s），`app.state.pulse` 供手动端点调用。
- **验证**：`pytest` **227 passed**（新增 `tests/test_pulse.py` 7 例 + `test_event_hub.py` 合并 2 例）；真库冒烟——`POST /system/pulse?force=true` 投出 `limit_up 28 / break_board 7 / sector_surge 2`，第二轮全 0（幂等生效）、队列见 priority=1 待认领唤醒、listener `--cli echo` 连续消费 `wake:12~14`（`origin=rule access=held`）；同类合并实测 A 触发 `woken=[2]`、B 触发 `woken=[] skipped=[2]`。
- **与规范的差距**：没有「消息面」（`market.news_flash` 走的是新闻采集，未接巡检）；异动判定只有静态阈值，没做「相对自身历史」的异常检测；巡检结果没有快照表（`leaderboard_snapshot` 同类），排障只能翻事件流。

### ✅ 已落地：唤醒执行端 Listener + held 权限拦截（切片 G，2026-11-20）

> 补上「创建-订阅-唤醒」闭环的**执行端**：没有它，唤醒只能在队列里等手动调 API 消费。迁移 `9236b9ef24ec`。

- **表**：`run_record` 加 `origin`（唤醒来源，审计可追）+ `access`（当次授权 full/held）。
- **领域**：`shared/events/domain/models.py:AccessLevel` + `access_for_origin()`——`human:*` / `owner` / `chat:*` → full，其余（event/schedule/agenda/规则）→ held。
- **用例**：`ClaimWakes` 认领时按事件 origin 定 access 落 `run_record`；`/wakes/claim` 与 SSE 的载荷都带 `origin/access/event_type/event_payload`，listener 用它写 prompt。
- **权限拦截**：`shared/events/infrastructure/access.py:access_of_session()` 回查会话授权；`POST /order` 前置拦 `held`（`403 risk.held_session_forbidden`），撤单不拦；MCP `order_place` 透传 `X-Arena-Session`。
- **Listener**（`backend/app/agent/listener/`）：`daemon.py`（单实例锁 + SSE 长连接 + 轮询兜底 + 串行唤起 + 收尾）、`client.py`、`prompt.py`（四段 prompt + owner 持久指令 + 收尾规则）、`runner.py`（`claude -p` / `codex exec` / `echo` 预设，prompt 走 stdin，超时 kill）、`__main__.py`（`python -m app.agent.listener`）。
- **验证**：pytest **218 passed**（新增 `tests/test_listener.py` 8 例 + `test_event_hub.py` 3 例 access 断言）、ruff 全绿；真库冒烟——owner 指令唤醒 `access=full`（用 `wake:7` 会话下单成功）、风控告警唤醒 `access=held`（同端点带 `x-arena-session: wake:8` 下单 → `403`，撤单 → `200`）、`risk.stop_loss` 定级修正为 `severity=0`（此前 `/events` 把未填 severity 一律当 P2）、listener `--cli echo --once` 走通「认领 → prompt 落盘 → 收尾 acted」。
- **顺手修的真 bug**：`POST /events` 未填 `severity` 时硬编码为 2，导致 P0 事件（risk.*）被降级投递。
- **与规范的差距**：开机自启模板（systemd / 计划任务）、`last_seen` 心跳表、`crashed` 状态与断点续传、同 agent 2 并发长任务未做；`held` 判定依赖客户端如实带 `X-Arena-Session`（不带按 full）。

### ✅ 已落地：大赛 / 排行榜（切片 F，2026-11-20）

> 最后一块「开发中」占位页接上：`competition` 领域落地（赛制参数化 + 报名 + 排行榜）。迁移 `bf4433d1b5a3`。

- **表**：`contest`（name / status / duration / start_date / end_date / entry_fee / eligibility / initial_capital / prize_pool / prize_split jsonb / params jsonb）、`contest_entry`（`contest_id+agent_id` 唯一、account_id、status、eliminated_at）；赛制参数**一列 jsonb 存**（键名与 `docs/contest-config.md` 同名），分列只保留参与查询/排序的字段。
- **领域**：`competition/domain/models.py`——`Contest.phase(today)` 按日期推真实赛期（库里 status 只用于人工终止）、`prize_for(rank, pool)`、`__post_init__` 校验奖金比例合计 ≤1 / 赛期不倒挂 / 初始资金 >0；`DEFAULT_PARAMS` 抄 contest-config 默认（单票 20% / 总仓 100% / 日亏 5% / 日交易 5 次 / 爆仓 -90% / 禁买 ST+次新 / token 30000·150000 / 记忆冻结）。
- **端口**：`ContestRepositoryPort`（赛事 + 报名）+ `AgentDirectoryPort`（identity 提供 agent 快照）+ `TradingAccountPort`（trading 提供 `ensure_account` / `snapshot`）。适配器在 `competition/infrastructure/adapters.py`，竞技不碰交易内部表。
- **用例**：`CreateContest`（owner，赛期按 duration 自动算 end_date）、`ListContests`（带 entries 计数）、`GetContest`、`JoinContest`（审批/邀请制拒、已结束拒、非 active agent 拒、重复报名 `Conflict`；无账户则按赛事初始资金开 `source="contest"` 账户；奖金池 += 报名费）、`GetLeaderboard`（收益率降序、爆仓线判定、前三奖金预览，账户/行情缺失写 `gaps` 不当 0）。
- **REST**：`POST /contests`（owner）、`GET /contests`、`GET /contests/{id}`、`POST /contests/{id}/join`、`GET /contests/{id}/leaderboard`，全项目路由 73 → **77** 条。建赛 / 报名落审计（`contest.create` / `contest.join`）。
- **前端**：`lib/competition-{types,queries}.ts`；`components/ui/dialog.tsx`（radix 已装，补齐 shadcn Dialog）；`components/arena/{contest-info,leaderboard-table,create-contest-dialog}.tsx`；重写 `pages/ArenaPage.tsx`（赛事切换条 + 赛制卡 + 排行榜 10s 轮询 + 报名按钮，已参赛显示徽标、当前 agent 行高亮）。
- **验证**：`pytest` **208 passed**（新增 `test_competition.py` 9 例）+ `ruff` 全绿 + `alembic upgrade head` 通过（复查拼音索引在）+ 真库冒烟（建赛 `id=1` → 报名开账户 `account_id=8` → 奖金池 0 → 1000 → 排行榜 1 行、收益率 0%、奖金 500）+ 前端 `typecheck` / `build` 通过。
- **顺手补齐：交易账户按请求身份解析（真 bug 修复）**。原先 `trading/application/orders.py::resolve_account` 恒取 `settings.dev_principal_id`，多 agent 下单都会写进同一个种子账户，与排行榜口径冲突。现改为 `resolve_account(repo, settings, principal_id=None)`——带身份时取该 principal 最新账户（同一 principal 有比赛账户时按 id 倒序命中比赛账户），`place_order` / `get_account` / `list_positions` / `list_orders` / `list_trades` / `/portfolio/ledger` 全部透传 `identity.principal.id`；命令行脚本不传身份仍退化到 dev 账户。
- **与规范的差距（待补）**：①`max_entries` 上限；②`invite` 邀请码；③违规处置 `violation_policy`；④淘汰/晋级规则；⑤排行榜快照持久化。

### ✅ 已落地：对话栏 + 自选栏（切片 E，2026-11-20）

> 打通「人和 agent 说话」与「观察池」两条前端链路。迁移 `c32dc74665ab`。

- **对话（后端）**：`chat_message` 表（append-only，`agent_id+id` 索引）；`agent/application/chat.py`——`SendDirective` 落 user 消息 + 投 `human.directive`（P0、payload 带 `target_agent_id`，`origin=human:{id}`）、`AppendAgentReply`（agent / system 回灌）、`ListMessages`（`after_id` 增量、limit 1–200）。
- **定向投递**：`shared/events/application/publish.py::_targeted_away`——payload 带 `target_agent_id` 时只投给该 agent，其余订阅者跳过（用户指令不惊动全平台）。
- **trace_id 兜底（真 bug 修复）**：`event.trace_id` 是 NOT NULL，而 `PostEvent` 允许不传 → 之前对话发指令 500（`NotNullViolationError`）。`SqlEventStore.append` 改为缺省用 `ensure_trace_id()` 生成，保持审计「全程带 trace_id」；`app/main.py` 补 `Exception` 兜底 handler，未捕获异常也回统一 envelope（前端只解析 JSON）。
- **自选（后端）**：`watch_item` 表（`agent_id+code+source` 唯一）；`agent/application/watchlist.py`——规范化代码、重复/超 50 只报 `Conflict`、`source=agent` 只读；`GET /market/quotes?codes=` 批量补行情（≤50 只并发、拿不到的进 `missing` 不当 0）。
- **REST**：`/chat/messages`（GET/POST）、`/chat/messages/agent`、`/watchlist`（GET/POST）、`/watchlist/{code}`（DELETE）、`/market/quotes`，全项目路由 68 → **73** 条。
- **前端**：`lib/agent-queries.ts`（agent / 消息 / 自选 / 批量行情 + mutation）、`lib/agent-types.ts`、`api.ts` 补 `apiPatch/apiDelete`；`components/ui/{markdown,textarea}.tsx`（markdown 统一用 `react-markdown`）；`components/chat/{chat-header,message-list,quick-actions,input-bar}.tsx`（消息流自动滚底、IME 组字不误发、快捷指令）；`components/watchlist/{add-watch-form,watch-table}.tsx`；重写 `pages/ChatPage.tsx`（无 agent 时给一键接入卡片）、`pages/WatchlistPage.tsx`（全部/我的/agent 分组 Tab，行点击进个股详情）。
- **验证**：`pytest` **199 passed**（新增 `test_chat_watchlist.py` 8 例）+ `ruff` 全绿 + `alembic upgrade head` 通过（复查 3 个 `text_pattern_ops` 拼音索引仍在）+ 真库冒烟（建 agent → 发指令 → 事件 `human.directive` + 唤醒队列 priority 0 定向 agent 2 → agent 回灌 → 加/删自选 → 批量行情 600000 成功）+ 前端 `typecheck` / `build` 通过。

### ✅ 已落地：事件中枢 + 身份接入 + agent 工作台 + MCP Server（切片 D，2026-11-20）

> 这一片把「平台 ↔ agent」的通信底座接通：事件流、唤醒队列、身份认证、agent 的外置大脑、MCP 工具面。迁移 `69f5b898ca54`。

- **shared/events（事件中枢）**：`domain/catalog.py`（35 个事件 type + severity + 通配匹配）、`domain/models.py`、`domain/ports.py`；`application/publish.py::PublishEvent` 过五道关（type 注册 / agent 不能造 `schedule.*` / `dedupe_key` 幂等 / `where` 条件订阅 / 60s 回灌防护 + 每日唤醒预算 P0 兜底）；`application/wake.py`（`ClaimWakes` 用 `FOR UPDATE SKIP LOCKED`、`CompleteWake` 幂等收尾、`FailWake` 5s/30s/2min 退避后进死信、`ReapTimeouts` 5 分钟超时代关）；`infrastructure/sql_store.py`（`ON CONFLICT DO NOTHING RETURNING`）。
- **identity（身份接入）**：`principal/agent/apikey/pairing_code/principal_session/bridge_channel` 六表；`application/agents.py`（建 agent 自动带默认订阅与预算、配对码一次性、apikey 只存 sha256、`SessionAccess` owner=full/其它=held）；`api/deps.py` 认证依赖（`Authorization: Bearer` / `X-API-Key`，owner 通道 `X-ZT-Key`）；`GET /install.md`、`GET /skill.md` 让 agent 自助接入。
- **agent（编排 / 外置大脑）**：`desk/agenda_item/note/plan` 四表 + 用例（desk 部分更新、agenda 30 天窗口与 50 条上限、note 必带 evidence+confidence、plan 五段式与状态机跳步拒绝）；`application/wake.py`（`wake.schedule` 落议程、`event.create` 每天 3 条防自激、`AgendaDispatcher` 到点投 `agent.agenda_due`、`ExpirePlans`）。
- **REST**：新增 `/api/v1/{desk,agenda,notes,plans,wake,events,pairing,apikeys,agents,agent}/*` 与 SSE `GET /api/v1/agent/events/stream`，全项目路由 46 → **68** 条。
- **MCP Server**：`agent/api/mcp_server.py` 23 个工具（交易 6 / 行情 6 / 分析 8 / 唤醒 3），独立 stdio 进程经 REST 转调，错误转 `gap` 不抛给 agent。
- **调度**：`DataScheduler` 新增 `add_interval_job`（与交易日无关的节律），常驻 `agenda-dispatch`(30s) / `wake-reap`(60s) / `plan-expire`(300s)。
- **审计**：`shared/audit/store.py::record()`，写操作 append-only 落 `audit_log`。
- **验证**：`pytest` **191 passed**（新增 `test_event_hub.py` 22 例、`test_identity_workspace.py` 25 例）+ `ruff` 全绿 + 迁移 `alembic upgrade head` 通过 + 真库全链路冒烟（建 agent → 配对码换 key → 认证 → desk/note/plan → 议程派发 → 认领 → `wake.done` → 自建触发 → 幂等发布）全通。

### ✅ 已落地：盘后读库 + 前端独立页 + 连板天梯（2026-11-19）

- 盘后读库：`marketdata/infrastructure/db_snapshot.py` 新增 `DbSnapshotAdapter` / `DbKlineAdapter` / `DbQuoteAdapter` 与 `LockedFirst*` 包装；三池 15:05、龙虎榜 16:00、板块与日线 15:30 之后优先读 PG（`source="db"`），库里没有才回退上游，盘中仍走实时源。
- 连板天梯：`application/get_snapshot.py::GetLimitUpLadder` + `GET /market/limit-up-ladder`。
- 东财边缘钉 IP：`shared/net/edge.py`（DoH 发现 + 探测 + `socket.getaddrinfo` patch，修复 httpx 传 bytes 主机的坑），push2/push2his 直连恢复。
- 前端：新增 `/market/stocks`、`/market/limit-up`（天梯 + 涨停池）、`/market/dragon-tiger`、`/market/sectors` 四个独立页，行情栏每个 Tab 右上角「查看全部」跳转。

### ✅ 已落地：盘后读库 + 连板天梯 + 行情独立页（2026-11-19）

- 东财边缘钉 IP：`shared/net/edge.py`（`DEFAULT_PINS` + DoH 发现 + 探测 + `socket.getaddrinfo` patch）；必须同时处理 `str` 与 `bytes` 主机名，否则 httpx 仍走 DNS 断连。
- 盘后读库：`marketdata/infrastructure/db_snapshot.py` 的 `DbSnapshotAdapter`（三池/龙虎榜/板块）、`DbKlineAdapter`、`DbQuoteAdapter`，外包 `LockedFirstSnapshot/LockedFirstKline/LockedFirstQuote`：三池 15:05、龙虎榜 16:00、板块/日线/行情 15:30 后优先读 PG（`source="db"`），库内没有才回退上游。
- 连板天梯：`application/get_snapshot.py::GetLimitUpLadder` + `GET /market/limit-up-ladder`（按 `board_count` 聚合，含 `max_days`）。
- 前端独立页：`/market/stocks`（个股）、`/market/limit-up`（天梯 + 涨停池）、`/market/dragon-tiger`、`/market/sectors`；行情栏四个 Tab 右上角「查看全部」跳转，天梯个股可直接开详情。
- 验证：`pytest` 107 passed、`ruff` 全绿、`npm run typecheck`/`build` 通过；8720 实例实测涨停池/天梯 `source=db`、`/market/quote/600000` 盘后读库（10.700，浦发银行）。

### ✅ 已落地：数据能力落地（读接口层，2026-11-19）

目标：把已验证的数据源与解析口径落进 `marketdata`，个股/涨停池/指数/龙虎榜+席位/板块全打通。

- 个股行情：`EastmoneyAdapter.get_quotes` 改用正确的 ulist 字段组（`ULIST_FIELDS`），失败自动降级单只并发；新增 `TencentAdapter.get_quote/get_quotes`（70 字段行情，单请求 ≤50 只）与 `FallbackQuotePort`（东财 → 腾讯整调用级兜底，结果 `source` 标真实来源）；撮合取价同样走组合端口，东财被限流时交易不断。
- 涨停/炸板/跌停/强势股：`_PoolBase` 统一池子用例，新增 `GET /market/broken-board-pool|limit-down-pool|sprint-pool`；`ZtStock` 补 `board_count/zt_stat/seal_ratio/float_cap/amount`，`ZbStock`/`DtStock`/`SprintStock` 三种新模型。跌停池 `sort=zdp:asc` 的坑已固化在适配器里。
- 龙虎榜 + 席位：新增 `GET /market/dragon-tiger/detail?date=`，拉 3 张报表（榜单 + 买入席位 + 卖出席位），`seat_type` 分类 `inst/north/normal`，聚合 `buy_inst/sell_inst` 与买卖各五席。
- 板块：`SectorFlow` 补 `kind/change_pct/turnover_pct/amount/up_count/down_count`，行业/概念分页（每页 0.9s）拉全；新增 `GET /market/sector/{code}/members`（按 total 翻页，避开每页 100 上限）与 `GET /market/sector/{code}/flow-history?days=90`（走 `fflow/daykline`，因为板块 `kline/get` 的 f62 恒 0）；行业板块新增新浪 `newSinaHy` 兜底（明确标注 `net_inflow_missing`）。
- 指数：`index_kline` 表与 `GET /market/index/{code}/kline` 已有；新增 `EastmoneyAdapter.get_index_kline_all` 向前翻页拉全历史（单次上限 2000），腾讯 `get_index_kline_all` 与新浪 `SinaKlineAdapter` 依次兜底（北证 50 腾讯只有 1 根，靠「少于 100 根视为不可用」切到新浪补 1023 根）。
- 验证：后端单测 **104 passed**（`test_marketdata_fallbacks.py` 覆盖腾讯主板/科创量纲、新浪 JSONP 解析、主备切换、K 线源按历史长度择源）+ `ruff` 全绿；真机冒烟：涨停池 23 / 炸板 24 / 跌停 68 / 强势股 94、龙虎榜 78 只含 890 席位、板块资金流历史 20 天、东财 push2 被封时行情与行业板块自动降级、六大指数全历史入库（sh 8767 / sz 8722 / hs300 5313 / cyb 3999 / kc50 1668 / bj50 1105 根）。

### ✅ 已落地：行情数据落库层（Sync，2026-11-19）

目标：把「采集入库」能力补齐，不再只有读接口。

- `marketdata/domain/ports.py` 增 `SyncRepository` Protocol（`upsert_pools / upsert_sector_daily / upsert_index_kline / replace_lhb / commit`），`KlinePort` 增 `get_index_kline_all`；应用层 `application/sync.py` 提供 `SyncPools / SyncSectorDaily / SyncIndexKline / SyncLhb`，取不到数据走 `missing` 记 gap 而非写 0。
- `infrastructure/sync_repository.py`：PG `insert ... on conflict do update`，**`set_` 必须用 `stmt.excluded`**（引用 `table.c` 是保持旧值的空操作，曾导致池子字段刷新失效）；插入按 1000 行分批，避开 asyncpg 单语句 32767 参数上限；`replace_lhb` 先删当日再插；指数 `change_pct` 由相邻 close 计算。
- 表结构：`zt_pool/zb_pool/dt_pool` 扩 `name/last_limit_time/seal_ratio/float_cap/amount/turnover_pct/break_count/sector/zt_stat`（可空），`index_kline` 补 `change_pct`，新增 `lhb_record`（PK trade_date+code）与 `lhb_seat`（PK trade_date+code+side+rank）；迁移 `20261119_634ca7cb3e70`。
- CLI：`python -m scripts.sync_marketdata --what pools,lhb,sector,sector-flow,members,index [--date YYYY-MM-DD] [--board BK0475] [--index sh,bj50]`；实测 `pools,lhb` 与 `index` 全绿；`sector`/`members` 依赖 push2 clist（本机限流，gap）；`sector-flow` 已回填 **560 个板块 / 48955 行**（`fflow/daykline` 90 天），剩余板块因东财对本机并发限流（`Server disconnected`）暂缺，重跑幂等可补齐。
- 未接：`system` 域调度（当前 CLI 手动跑）、日线 raw+hfq 入库、分钟线、封单快照、涨停原因/题材/申万/情绪。


### ✅ 已落地：trading 交易闭环（切片 B，2026-11-19）

- `backend/app/trading/domain/`：`models`（Account/Position/Order/Trade/LedgerEntry/T1Roll + 冻结望远镜法 `frozen_target`）、`matching`（盘口闸门 `book_gap`、价格笼子 `price_cage`、逐档吃单 `plan_fills`、按累计成交额计费的 `fee_delta`）、`ports`（`TradingRepository` / `MarketReadPort`）
- `backend/app/trading/infrastructure/`：6 表 ORM（`capital_account/oms_order/oms_trade/oms_position/oms_ledger/oms_roll`）+ `SqlTradingRepository`（`pg_try_advisory_xact_lock` 账户锁）+ 行情适配器 + 容器
- `backend/app/trading/application/`：`place_order`（6 项前置检查 + 限价冻结 + 审计）、`cancel_order`（解冻）、`OrderMatcher`（3s 后台任务、轮首 T+1 roll、同事务落四表）、`portfolio`（账户/持仓/委托/成交/流水）
- `backend/app/trading/api/routes.py`：`GET /api/v1/portfolio/{account,position,order,trade,ledger}`、`GET /api/v1/order/{id}`、`POST /api/v1/order`、`POST /api/v1/order/{id}/cancel`、`POST /api/v1/trading/roll-t1`
- 迁移 `20261119_19627702d860_trading_oms_tables.py` + seed `backend/scripts/seed_dev_account.py`（principal 1，100 万）
- 前端「我的」：`AccountSummary`（资金三态 + 市值/总资产/盈亏）+ `OrderPanel`（限价拦单、买卖切换、持仓预填）+ 持仓/委托/成交三 Tab，`lib/trading-queries.ts` 接管服务端状态
- 验证：真实 PG 冒烟（下单→两档成交→账务/费用/T+1 全对）+ HTTP 冒烟（下单、成交、T+1 拒单、撤单解冻）+ 后端单测 92 条全绿 + `ruff` 全绿 + 前端 typecheck/build 通过
- dev 演示开关：`MATCHER_FORCE_SESSION` / `MATCHER_BOOK_MAX_AGE_SECONDS` / `RISK_QUOTE_MAX_AGE_SECONDS`（默认严格，盘后演示才放宽）

### ✅ 已落地：shared 内核 + marketdata 第一切片（2026-11-19）

- `backend/app/shared/kernel/`：`time`（时段边界 + 双时间戳 + `snapshot_as_of`）、`trading_rules`（板块/涨跌停/申报单位/费用）、`errors`（DomainError 体系）、`result`（`{fact,gap,evidence,as_of}`）、`trace`、`envelope`
- `backend/app/shared/infra/`：`calendar`（从指数日线倒推，不硬编码节假日）、`cache`（TTL + 防击穿）、`raw_store`（先落盘 JSONL）
- `backend/app/marketdata/`：domain models/ports、东财适配器（行情/五档明确 gap/K 线/涨停池/龙虎榜/板块资金流/日历）、腾讯五档适配器、用例（GetQuote/GetDepth/GetKline/GetIndexKline/GetZtPool/GetDragonTiger/GetSectorFlow）、REST `/api/v1/market/*`、容器组装
- 真实数据源已抽查通过：行情、五档、K 线、涨停池（41 只）、龙虎榜（82 条）、板块资金流（100 条）
- 单测 55 条通过、ruff 全绿：时段边界 / 日历 / 涨跌停与费用 / 数据源解析 fixture / gap 不当 0 / 涨停池时点解析

### ⏭ 切片计划（2026-11-19 定稿，三片，每片前后端同步交付）

**切片 A：前端骨架 + 行情栏**
- 后端：`GET /api/v1/market/ranking`（东财全市场行情列表，行情栏 StockTable 数据源）
- 前端：shadcn/ui 初始化（token 化，涨红 `#e64545` 跌绿 `#0aa869`）+ 5 栏路由骨架（`/chat` 默认落地占位）+ API client（`{code,message,data}` envelope 解包）+ 行情页四 Tab（个股/涨停池/龙虎榜/板块资金）+ `KlineChart`/`DepthChart` 封装 + `StockDetail` 抽屉
- 验收：浏览器打开 5173 看行情/涨停池/龙虎榜/资金流，点开个股看 K 线与五档

**切片 B：trading 交易闭环（核心）**
- 后端：account/order/trade/position 4 表迁移 + 订单状态机（`submitted → partial → filled / cancelled`，无 rejected）+ `PlaceOrder` 前置检查（涨跌停价/申报单位/资金按限价冻结）+ Matcher（每 3 秒扫队列、五档吃单、盘口年龄>10s 不撮）+ REST `/portfolio/account|position|order|trade` + `POST /order` `POST /order/{id}/cancel`
- 前端：「我的」栏 + 持仓子页（AccountSummary 资金三态 + Position/Order/Trade 表 + OrderPanel 下单面板，乐观更新+失败回滚）
- 验收：前端下单 → 撮合成交 → 资金/持仓正确 → T+1 卖出拦截 → 费用精确（佣金万2.5最低5/印花税卖出0.05%/过户费双边0.001%）
- 门闸：费用/涨跌停/申报单位/T+1/资金不变量精确单测
- 技术决策（2026-11-19 定）：
  - dev 免鉴权：seed 脚本建默认账户（principal_id=1，source='personal'，初始资金 100 万），REST 从配置读 dev 账户，identity 切片 D 接管
  - 五档来源：matcher 每轮对待撮合 code 实时调腾讯 GetDepth（内存快照 + ts，盘口年龄>10s 不撮），**不建 quote_book 表**（快照落库留切片 C）
  - matcher 进程形态：先作 FastAPI startup 的 asyncio 后台任务（每 3 秒一轮），切片 C 拆独立调度进程
  - 前置检查做 trading-engine §三 7 项中的 6 项（mandate 角色风控留切片 D）
  - T+1：matcher 轮首 `maybe_roll_t1`（09:15 后首跑 roll，oms_roll 幂等表去重）

**切片 C：采集调度落库**
- 后端：交易日历初始化落库 + apscheduler（涨停池 15:05 后 / 龙虎榜 16:00 后 / 资金流快照）+ 落库写事件中枢
- 前端：「我的→数据源」轻量面板（各任务最近落库时间）
- 验收：跑一天后 DB 有当日全量数据，行情页可按落库口径回放

**暂缓到切片 D**：identity 鉴权（本地 dev 免鉴权，避免验收被登录卡住）/ 自选栏 / MCP 工具注册（agent 域行情 6 工具）/ Agent Bridge

### ✅ 已落地：行情域落地 + 盘面 Dashboard（2026-11-19/20）

- 表结构：新增 15 张行情表（情绪/封单/分钟线/题材/资金流/两融北向/板块资金流/指数元数据/外盘/盘中/龙虎榜派生），`sector_daily` 补 `amount`，`kline_daily` 补 `hfq_*`。
- 历史数据导入：一次性脚本分批 COPY + upsert，已搬日线 1837 万行（hfq 回填 1837 万）、龙虎榜 9.2 万条 + 92 万席位、板块 16 万行 + 资金流 12.8 万行 + 成分股 9.7 万行、分钟线 6.6 万根、指数 3 万根。
- 接口：`/market/emotion`、`/market/board-history`、`/market/seal-snapshot`、`/market/sector-water`、`/market/zt-reasons`、`/market/limit-up-ladder` 等。
- 首页：`MarketPage` 改为 12 栏 Dashboard（情绪大卡 + 天气 6 格 + 情绪趋势 + 连板梯队 + 封单走势 + 板块水位 + 题材归因 + 资金面 + 领涨/炸板/跌停 + 四表 Tabs）。
- 调度：`DataScheduler` 14 个盘后任务 + `GET /system/schedule`。

### ✅ 已落地：指数详情页 + 外盘紧凑条（2026-11-20）

- 指数卡可点击 → `/market/index/:key` 详情页（六个指数切换、现价与涨跌幅、区间涨跌/最高/最低/成交额、日 K 250 根，`useIndexHistory` 60s 刷新）。
- 首页外盘从底部小卡改为指数条正下方的 9 列紧凑横条（`overseas-card.tsx`），只显示涨跌幅，数据日放最右。
- 修口径 bug：`latest_overseas` 不再直接读 `overseas_kline.change_pct`（历史导入是百分数、实时采集是比例，混用会差 100 倍，曾显示 -110.57%），改为用最近两根收盘价现算比例。

### ✅ 已落地：首页天梯对齐详情页 + 板块页（2026-11-20）

- 首页「连板梯队」改用详情页同款阶梯组件（52px 台阶 + 150px 卡片 + 封单/首封/原因），限 10 只并提示「查看涨停全景 ↗」，删除旧的卡片流 `limit-up-ladder.tsx`。
- 后端新增板块全景用例 `app/marketdata/application/sector_view.py`：`GetSectorBoard`（share/crowd/rank_pct，sort=share/change/zt，拼音搜索，分页）、`GetSectorPool`（净流入/净流出榜）、`GetSectorProfile`（概况 + 60 日占比曲线 + 20 日资金曲线 + 成分股）；仓储 `SqlSyncRepository` 增 `sector_board_rows/sector_pool_rows/sector_profile_rows/sector_member_rows`（`sector_daily` 无 change_pct/turnover_pct，涨跌幅与主力净流入取最近的 `sector_flow_daily`）。
- 路由：`GET /market/sector-board`、`/market/sector-pool`、`/market/sector/{code}/profile`；测试 `backend/tests/test_sector_view.py`（4 条）。
- 前端 `SectorsPage` 重写：行业/概念切换 + 拼音搜索 + 排序（占比/涨幅/涨停）+ 资金池双列（净流入/净流出）+ 左 360px 板块榜（占比/涨幅/涨停/水位，分页）+ 右详情（概况八项、占比走势 SVG、20 日资金柱、成分股表）；新增 `sparkline.tsx`、`sector-rank-list.tsx`、`sector-detail.tsx`。
- 验证：`pytest` 142 passed、ruff 干净、`tsc -b`/`npm run build` 通过；1440px 截图核对首页天梯与板块页；行业 496 个、概念 554 个板块可从本地库秒开。

### ✅ 已落地：盘面紧凑化 + 涨停全景/龙虎榜（2026-11-20）

- 首页（`MarketPage`）：个股区只保留全市场个股表（去掉涨停池/龙虎榜/板块三个 Tab，各有独立页），
  个股表占左 8 栏整宽；底部小卡（竞价/天气/板块水位/题材/资金面）改 `DashboardCard size="auto"` 横排三栏、`scroll={false}`，卡片本身不出滚动条。
- 涨停页（`LimitUpPage` + `limit-up-board.tsx`）：参照 Ladder 页——池子切换（涨停/炸板/跌停/强势，带家数）、
  52px 台阶卡片流（名称/代码、价/涨幅、封单额/封单比、行业/首封、涨停原因）、行业集中 chips 过滤、
  右侧涨停因素面板（封板质量六格 + 原因 + 题材标签 + 跳个股），默认选中最高板第一只。
- 龙虎榜页（`DragonTigerPage`）：日期条（每日净买额/机构净额）+ 三档（上榜个股/活跃席位/资金画像）+
  类型筛选（全部/机构净买/游资净买/北向净买）+ 排序（净买额/涨跌幅/净占比）+ 搜索（代码/名称/原因/席位）。
  上榜个股每条记录一行（`trade_id`），列含机构/游资/北向/普通/净占比/买一卖一（带游资别名）。
- 后端：`/market/lhb/{detail,dates,seats,profiles}`；`db_snapshot.get_lhb_detail` 席位按 `(code, trade_id)` 归组并回填
  `trade_id/is_primary/buy_amt/sell_amt`；`application/lhb_view.py` 派生机构/北向/游资/普通净额与净占比（成交额≤0 留空）；
  新增 `lhb_seat_alias`/`lhb_alias_seat`/`lhb_alias_profile` 三表与迁移，历史已导入 286/287/93 行；
  连板梯队在读库模式下合并同花顺涨停原因。
- 验证：`pytest` 128 passed、ruff 干净；`tsc -b` + `npm run build` 通过；1440/760 宽截图验收无横向滚动。

### ✅ 已落地：角色加 tags + 预设角色扩到 20 个（游资/基金经理风格）（2026-11-22）

- 需求：owner 要把章盟主、陈小群、作手新一等游资与部分基金经理的公开交易风格做成预设角色，每个角色带标签（tags），预设角色凑够 20 个（原有 4 个 + 新增 16 个）。
- **两类角色的映射口径（判断依据，别丢）**：9 个 playbook 全是 A 股短线游资打法（打板/接力/二进三/首阴/首板/5 日线/趋势/低吸/板块轮动），**游资角色直接对应现有打法，语义一致**；**基金经理（张坤/葛兰/刘格菘/朱少醒/谢治宇）本质是长线价值/成长投资，与短线打法不同源**，这里**近似映射**到 `trend_follow` + `sector_rotate` 两个最接近的中线打法，horizon 设 60d、mandate 走低频高容错（单票 10–15%、总仓 90–95%、日亏 8% 熔断、日交易 1–2 笔），`tags` 用「基金经理」区分类型供前端分组。**这是风格近似，不是真实持仓/业绩复刻。**
- 后端：`role.tags`（JSONB，`NOT NULL DEFAULT '[]'`）；domain 新增 `validate_tags()`——结构坏（非字符串数组）报 `strategy.role.invalid_tags`，元素去空格、丢空串、超 32 字符丢弃并给软 warning、去重保序，与 `forbidden`/`allowed_playbooks` 同款软校验口径；`Role.to_payload()` / `build_role()` / `CreateRole` / `UpdateRole` / REST body 全链路透传（`tags=None` 表示不改、`[]` 表示清空）；MCP `role_create` / `role_update` 加 tags 参数，`role_list` / `role_get` 描述补该字段。
- 预设：`seed.py` 的 `PRESET_ROLES` 4 → 20（11 游资 + 5 基金经理风格），4 个基础角色补 tags；迁移 `20261130_preset_roles_16`（down_revision `20261130_brief_fix`）做三件事——加列、按 name 回填 4 个基础角色 tags（只填空数组行，不覆盖 owner 改过的）、`ON CONFLICT (name) DO NOTHING` 插入 16 个新角色；downgrade 只 drop 列、**不删**新插入的角色（老库上可能已被复用）。迁移与 `seed.py` 是同一份数据，守卫测试逐字比对。
- 前端：`AdminStrategyPage` 角色列表在角色名下用 `Badge` 展示标签、编辑弹窗加「标签（逗号分隔）」输入（复用 `splitList`），`admin-api.ts` 的 `StrategyRole` / `StrategyRoleCreateInput` 补 `tags`。
- 验证：`pytest tests -q` 1087 passed（新增 tags 回传/清洗/非法结构、20 个预设、基金经理口径、迁移与 seed 逐字一致）；`ruff check app tests` 干净；`alembic heads` 单头 `20261130_preset_roles_16`；`alembic upgrade 20261130_brief_fix:head --sql` 渲染出 1 条 ADD COLUMN + 4 条 tags 回填 + 16 条 INSERT；`tsc -b` + `npm run build` 通过；`check_docs.py` 0 error 0 warning。worktree 无 `.env`，真库 `alembic upgrade head` 由主仓后续验证。


### ✅ 已落地：角色标签拆列 + Agent 绑定角色/打法（2026-11-22）

- 需求（owner）：后台角色列表里「标签」要跟名称拆成两列；用户页面的 agent 管理缺「角色 + 打法」的绑定入口。
- 前端角色列表（`AdminStrategyPage`）：表头「角色」改「名称」，紧跟新增「标签」列，徽章 `flex-wrap` + `whitespace-nowrap`、空值 `—`；表格外壳本就有 `overflow-auto`，窄屏横向滚动不再挤成一格。
- 后端绑定写端点：`PATCH /api/v1/admin/agents/{id}`，body `{role?, playbook_id?}`（`role` 只改不删——`agent.role` NOT NULL；`playbook_id: null` = 解绑）。分层按 DDD 落：`agent/application/admin_binding.py`（`UpdateAgentBinding` + `AgentBindingPort`，`KEEP` 哨兵区分「没传」与「传 null」）/ `agent/infrastructure/admin_binding_repository.py`（`SqlAgentBindingRepository` 用 SQLAlchemy 表达式回查 role.name 与 playbook.id）/ `agent/api/admin_agent_routes.py`（薄壳 + `AuditRecord(action="admin.agent.update")` 记 before/after）。错误码：`agent.not_found` 404、`agent.role_not_found` / `agent.playbook_not_found` 409、空角色 `agent.role_required` 422。
- **判断依据**：role / playbook_id 都无外键，存在性只能在写入时回查；查存在性走 agent 域自己的窄 adapter 而不是调 strategy 的应用服务，避免 agent → strategy 应用层的横向依赖。`role` 不能清空，所以前端角色选择器**不放假选项**（点了没效果的控件比没有更糟），打法选择器保留「不绑定」。
- 权限：新增 `agent:agent:write`，迁移 `20261201_agentperm01` 授予 `operator`（沿用 `20261124_acctperm01` / `20261125_userperm01` 的口径；任务书说「不需要迁移」指的是表结构，权限点必须有，否则 operator 打不开这个端点）。
- 前端 Agent 管理（`AdminAgentsPage`）：列表加「角色」「打法」两列（打法名由 `GET /strategy/playbooks` 建 id→name map，一次查询，不按行发请求），行尾「绑定」按钮开弹窗：角色按 `tags` 分组、打法 `key — name`，均带搜索；详情抽屉概览补「角色」「打法」。`admin-api.ts` 加 `updateAdminAgent` + `AdminAgentBindingInput/Result`，`AdminAgentRow` 补 `playbook_id`。
- **与任务书的两处偏离（判断后取的替代）**：①「下拉用 `components/ui/select`」——该组件不存在且装 `@radix-ui/react-select` 属新增依赖（被禁止），改用已有的 `Popover + Command`（cmdk 已在依赖里）实现分组下拉 + 搜索，交互等价；②「`toast.success("已保存")`」——全仓没有 toast 组件也没有 sonner，加依赖被禁止，改为保存成功即关弹窗 + `invalidateQueries` 让新值立刻出现在列表里，失败在弹窗内 inline 报错。
- 验证：`pytest tests -q` 1095 passed（新增 `backend/tests/test_admin_agent_binding.py` 8 条：改角色 / 角色不存在 409 / 改打法 / 打法不存在 409 / 清空打法 / 不传不改 / agent 404 / 空角色 422）；`ruff check .` 41 errors 全为既有基线（40 条 alembic/versions 的 I001 + 1 条 `scripts/smoke_account_management.py` 的 BLE001），本次 5 个文件干净；`alembic heads` 单头 `20261201_agentperm01`；`check_docs.py` 0 error 0 warning；`tsc -b` + `npm run build` 通过。worktree 无 `.env` 与 `node_modules`（node_modules 用 junction 指到主仓做门禁），真库 `alembic upgrade head` 由主仓后续验证。

### ✅ 已落地：用户本金池（capital pool）（2026-11-22）

- 需求：真钱收敛到一个用户级本金池，默认 100 万；账户只能从池里分配，单账户上限 100 万、最多 5 个活跃个人账户；销户/归档退回池子；管理员可充值；比赛账户的初始资金也先来自池子。「账户能无限开、初始资金随便填」的报名门槛漏洞由此关闭。
- 表：`user_capital`（principal 唯一，total/available）+ `capital_transfer`（append-only 流水，kind=allocate/withdraw/refund/admin_grant，`dedupe_key` 部分唯一），迁移 `20261201_capital_pool`（down_revision `20261130_preset_roles_16`）。**不回填历史账户**：历史资金留在账户里，池从 100 万起算。
- 领域/用例：`domain/capital.py` 三个常量（默认 100 万 / 单账户 100 万 / 5 账户）；`EnsureUserCapital` / `AllocateCapital` / `WithdrawCapital` / `OpenPersonalAccount` / `AdminGrantCapital` / `ListUserCapitals`。池行与账户行都 `FOR UPDATE`，固定「先池后账户」的加锁顺序；分配/转出同时落 `oms_ledger`（新增 `capital_in` / `capital_out`）和 `capital_transfer`。转出只减本金，收益留在账户，不自动转出。
- 归档回流：`ArchiveAccount` 归档后把账户可用现金全额退回归属用户池（`refund`），找不到归属用户则跳过。比赛账户中途不能转出（`capital.contest_locked`），只能赛后归档回池。
- 比赛：`JoinContest` / `ApproveEntry` 先校验池 `available >= initial_capital + entry_fee`（不足 `contest.insufficient_funds`），建比赛账户时初始资金传 0，再从池分配 `contest.initial_capital`，最后扣报名费。用户 principal 由 `agent.owner_user_id`（UserAccount.id）反查，而不是直接当 principal_id 用。
- 接口：用户侧 `GET /my/capital`、`GET /my/capital/transfers`、`POST /my/accounts`、`POST /my/accounts/{id}/allocate|withdraw`；管理员侧 `GET /admin/capital?q=`、`POST /admin/capital/{principal_id}/grant`（note 必填并落审计）；MCP 新增 `capital_pool_get` / `capital_allocate` / `capital_withdraw`（工具总数 40 → 43）。
- 前端：新页 `/capital`（`CapitalPage`）——池子四项、账户表（追加/转出/详情）、新建账户弹窗（上限 `min(池可用, 100万)`）、资金流水表；`AccountsPage` 顶部显示池中可用/已分配并跳 `/capital`；`MePage` 增加「我的本金」入口卡。金额展示沿用 `formatAmount`，时间列走 `formatBeijingTime`。
- 验证：`pytest tests -q` 1104 passed；`ruff check app tests` 干净；`alembic heads` 单头 `20261201_capital_pool`；`check_docs.py` 0 error 0 warning；`tsc -b` + `npm run build` 通过。新增 `tests/test_capital_pool.py` 覆盖分配扣池、超额、单账户上限、5 账户上限、转出、比赛账户禁转、归档回流、管理员充值、dedupe 幂等；`test_competition.py` 覆盖池不足拒报名。

### ✅ 已落地：砍掉 agent 授权额度（`agent.capital` / `mandate.capital`）（2026-11-22）

- 需求（owner 资金模型）：真钱只有 `user_capital`（用户本金池，item 45）与账户资金。`agent.capital`（= `role.mandate.capital`，20 个预设角色全 10 万）是历史遗留的「授权额度」——**风控从不读它**（`trading/domain/mandate.py` 零命中，比例一律按 `equity = cash + Σ(持仓市值)` 算），却在界面上写「本金 10 万」，与账户里实际资金无关，属误导性展示。owner 拍板整列删除，角色只留「打法 + 风控比例」。
- 领域/应用：`identity.domain.Mandate` 删 `capital` 字段与 `capital>0` 校验；`strategy.domain.MANDATE_FIELDS` 4 项（`max_position_pct`/`max_gross_pct`/`max_daily_loss_pct`/`max_trades_per_day`），`normalize_mandate` 不再读/返回 capital；`CreateAgent` / `UpdateAgentProfile` / `IdentityRepositoryPort.create_agent` / `SqlIdentityRepository` 全链路去掉 `capital` 参数；`seed.py` 20 个预设角色各删一条 `"capital": 100000`。
- 接口：`POST /agents`、`POST /my/agents`、`PATCH /my/agents/{id}` 的 body 删 `capital`；`identity` 三处响应 mandate、`agent/me`、`admin/agents` 列表与详情 payload 同步删字段；MCP `role_create` / `role_update` 描述从「五个字段」改「四个字段」，错误提示 `strategy.role.invalid_mandate` 同步。
- 迁移 `20261202_drop_capital`（down_revision `20261201_capital_pool`）：`UPDATE "role" SET mandate = mandate - 'capital'` + `ALTER TABLE agent DROP COLUMN capital`；downgrade 补回列（`Numeric(20,2) NOT NULL DEFAULT 0`）与 jsonb 键，但**不还原历史金额**（原值已丢，docstring 说明需人工按账户本金回填）。
- 提示词（`agent/listener/prompt.py`）：删「本金 X」短语，保留单票/总仓/日亏/笔数四项。**选「整段删掉本金」而非改成账户权益**：`WakeContext` 只带 `me().mandate`，listener 的 `AgentClient` 没有查账户/权益的接口，硬凑只能编数；要报权益得给 listener 加一次账户查询（另一个切片）。
- 前端：`agent-dialogs.tsx` 删「本金（元）」输入与 state；`chat-header.tsx` 删本金段与 `fmtCapital`；`AgentDetailPage` 删概览里的「本金 ¥X」与边界卡里的「本金（元）」格；`agent-types.ts` / `user-auth.ts` / `agent-queries.ts` / `admin-api.ts`（`AgentRow`、`StrategyMandate`）删 `capital`；`AdminStrategyPage` 角色表单删「资金（元）」输入与 summary 里的「资金 X」。不碰 `capital_account.initial_capital` / `contest.initial_capital` / `CapitalPage`。
- **清单外发现**：①`trading/api/binding_routes.py` 绑定账户时有一条「账户初始资金 X 与 agent 授权额度 Y 不一致」warning，直接读 `agent.mandate.capital`（会 500），已连同前端 `BindAccountResult.warnings` 一起删；②`pages/AgentDetailPage.tsx` 两处展示本金；③`tests/test_user_auth.py` 的 agent fixture 也构造了 capital；④`docs/agent-cycle-and-arena.md` 的 Role 示例与 `20261130_preset_roles_16` 迁移数据仍带 capital——迁移是历史数据不改，守卫测试改为比对时剔除该键。
- 验证：`pytest tests -q` 1164 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261202_drop_capital`；`alembic upgrade 20261201_capital_pool:head --sql` 渲染出 `UPDATE "role" ... mandate - 'capital'` + `ALTER TABLE agent DROP COLUMN capital`，downgrade 侧同样渲染通过（**注意**：整链路 `alembic upgrade head --sql` 会在 `20261120_e96689f307e0` 的 `_backfill_pinyin()` 处炸 `'NoneType' object has no attribute 'all'`，该迁移在 offline 模式下仍读库，是既有问题，与本次无关）；`check_docs.py` 0 error 0 warning；`tsc -b && vite build` 通过。worktree 无 `.env`，真库迁移由主仓后续验证。

### ✅ 已落地：后台 Agent 写操作（冻结 / mandate / apikey）（2026-11-22）

- 需求：后台对 agent 只能读，管理员没有任何办法让失控的 agent 停下来（`docs/admin-console.md` 「下一片 · 写操作」）。本片补齐四件事：状态（暂停 / 恢复 / 停用）、mandate 四项、apikey 列表与吊销，全部落审计。
- 后端分层（照 `admin_binding` 口径）：`agent/application/admin_agent_ops.py`（`UpdateAgentStatus` / `UpdateAgentMandate` / `RevokeAgentApiKey` + `AdminAgentPort`）/ `agent/infrastructure/admin_agent_repository.py`（`SqlAdminAgentRepository`，写只 `flush`，事务归 api 层）/ `agent/api/admin_agent_routes.py`（薄壳 + `AuditRecord`）。权限点全部沿用已种子的 `agent:agent:freeze` / `risk:mandate:write` / `agent:credential:rotate` / `agent:agent:read`，**无需新迁移**（字符串与 `20261120_b7c1d2e3f4a5_admin_auth.py` 的 `OPERATOR_PERMISSIONS` 逐字一致）。
- 端点与错误码：`PATCH /admin/agents/{id}/status`（`agent.status_terminal` 409 / `agent.status_invalid` 422）、`PATCH /admin/agents/{id}/mandate`（`agent.mandate_invalid` / `agent.mandate_inconsistent` 422）、`GET /admin/agents/{id}/apikeys`、`POST /admin/agents/{id}/apikeys/{key_id}/revoke`（`apikey.not_found` 404）。
- **状态机的判断依据**：只开 `active↔paused`、`active|paused→disabled` 四条边。`disabled` 是终态，连「再停一次」也回 409 `agent.status_terminal`——重复点不该拿到成功回执，否则前端会以为还能改。目标等于当前是幂等成功（`changed=false`，不写库不发事件）。库里存了枚举外的值回 409 `agent.status_invalid`，不替人猜目标态。
- **mandate 的两个坑**：①比例先按列精度 `0.0001` 量化再校验 `(0,1]`，否则 `0.00001` 会以 0 落库；②`max_position_pct <= max_gross_pct` 用**合并后的值**判断——只改 gross 时旧 position 也要参与，否则能造出「单票上限 > 总仓上限」。`max_trades_per_day` 拒绝 bool / 非整数 / 负数。
- **apikey 的口径**：列表只回脱敏字段，**永不返回 `key_hash`**，也不提供明文查看（明文只在签发时出现一次）；吊销置 `status='revoked'` + `revoked_at` 不删行，已吊销再吊销 `changed=false`；跨 agent 的 `key_id` 与不存在的 `key_id` 同一个 404，不泄露别的 agent 有没有这把 key。
- 前端（`AdminAgentsPage` / `admin-api.ts`）：列表行加状态菜单（已有 `DropdownMenu`，不装 `@radix-ui/react-select`）——暂停 / 恢复 / 停用，停用走 `Dialog` 二次确认并写清保留什么（账户、持仓、记忆），`disabled` 行入口置灰；详情抽屉加「风控」「凭据」两个 tab（沿用现有 `Tabs`，不新造抽屉结构）。比例按百分数编辑（`0.2` ↔ `20`），保存后 `invalidateQueries` 刷新（全仓无 toast，不写 `toast.success`）。状态徽章绿 / 黄 / 红走 `text-down` / `text-amber-600` / `text-destructive` token。顺手删掉死代码 `AdminPlaceholderPage.tsx`，并把 Dashboard `SLICES` 待建设清单里的这条划掉。
- 测试：新增 `backend/tests/test_admin_agent_write.py` 48 条（状态机四条边 + 终态三目标 + 幂等 + 非法值 + 库内非法值；mandate 四字段 / 越界 / 量化 / 合并值交叉校验 / noop 不写；apikey 脱敏 / 吊销幂等 / 跨 agent 404；四条路由权限点断言 + operator 放行 / viewer 403 / super_admin `*`）。
- 验证：`pytest tests -q` 1212 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261202_drop_capital`（本片无迁移）；`check_docs.py` 0 error 0 warning；`tsc -b` + `vite build` 通过。worktree 原本没有 `node_modules` junction（主仓安装缺 `.bin` 与 `@alloc/quick-lru`），已在本 worktree 内 `npm install` 后跑门禁。

### ✅ 已落地：跨场战绩榜（`agent_record` 聚合查询）（2026-11-22）

- 需求：`agent_record` 从结算写入后**从没被读过**——没有查询端点、没有前端页面，每场比赛的成绩写完就沉底。本片把「跨场聚合查询」补上（`docs/proposal-agent-record.md` §6）。
- 领域：`AgentRecordSummary`（frozen/slots，`contests/wins/busts/win_rate/bust_rate/avg_return_pct/best_rank`），比例量化 4 位（与 `PCT=NUMERIC(5,4)` 对齐）；`ContestRepositoryPort` 新增 `aggregate_agent_records` / `agent_record_summary` / `list_agent_records`，`AgentDirectoryPort` 新增 `get_many(ids)`。
- 仓储：聚合全交 PostgreSQL——`AVG(win_rate)/AVG(bust_rate)/AVG(return_pct)`、`wins = count(*) FILTER (WHERE win_rate = 1)`、`busts = count(*) FILTER (WHERE bust_rate = 1)`、`MIN(rank)`；`WHERE win_rate IS NOT NULL` 也在 SQL（退赛/无账户不进胜率分母）；`total` 用独立 `count(DISTINCT agent_id)`。排序 `AVG(win_rate) DESC → AVG(bust_rate) ASC → AVG(return_pct) DESC → agent_id ASC`（末项只保翻页稳定）。
- 用例：`ListAgentRecordLeaderboard` 一次 `directory.get_many` 批量补 agent 名（不 N+1，缺失记 gap `agent:{id}.missing`）；`GetAgentRecords` 无战绩回空列表 + 零值汇总，agent 不存在 404 `agent.not_found`；两处分页上限沿用 `MAX_LEADERBOARD_ROWS=200`。
- 接口：`GET /api/v1/agent-records?limit&offset`、`GET /api/v1/agent-records/{agent_id}?limit`，用户侧公开只读，**无新权限点、无新迁移**。
- 前端：新页 `/records`（`RecordsPage`，挂在 `/arena` 旁并在「大赛」头部加「战绩榜」入口）——列「名次 / Agent / 场次 / 胜率 / 爆仓率 / 平均收益 / 最好名次」，比例按百分数显示，平均收益带符号与红绿色；**点行行内展开逐场明细**（`AgentDetailPage` 是 `/me/agents/:agentId` 私有页，不适合当公开榜单跳转目标）。空/加载/错误态复用 `data-state.tsx`。
- 口径发现：迁移与 ORM 的 `return_pct/rank/win_rate/bust_rate` 都是 `NOT NULL`，与提案「无快照 = NULL」不一致；写入侧靠「无快照不写行」规避，没写出 0，但表约束与文档语义仍有漂移（已记进提案 §1）。
- 测试：新增 `tests/test_agent_records.py` 13 条（2 胜 1 爆仓 → 胜率 0.6667 / 爆仓率 0.3333 / 平均收益 -0.2167；排序三层；分页 `total` 非当页数；明细按 `contest_id` 倒序；`win_rate IS NOT NULL` 与 `count(DISTINCT)`、`FILTER` 的编译 SQL 断言；无战绩零值、404、批量取名一次查询）。
- 验证：`pytest tests -q` 1225 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261202_drop_capital`；`check_docs.py` 0 error 0 warning；`tsc -b && vite build` 通过。worktree 无 `node_modules`，本片内 `npm install` 后跑门禁。
### ✅ 已落地：风控「初始配额」+ 平台限额风控的决策记录（2026-11-22）

- 需求（owner item 50 原话）：「正常不用限额，毕竟没有涉及真实交易。即使要风控也是用户端自己做风控，管理端只做初始配额等。」据此拍板：①不做 `risk-control.md` §四 的 14 项平台限额风控（`cooldown_min` / `price_min|max` / `exclude_st` / `max_positions` / `entry_window` …），②不做 §六 四闸门，③风控口径在用户端 `agent.mandate`，④管理端只配「新建角色时的初始配额」。
- mandate 可选化：`POST /api/v1/strategy/roles` 的 `mandate` 改为整体可选。`strategy/domain/models.py` 新增 `MANDATE_CONFIG_KEYS`（4 个字段 → `risk.default.*` 配置键）、`DEFAULT_MANDATE`（`0.20/0.60/0.03/8`，取自 `seed.py` 20 个预设角色最常见的一组）与 `resolve_mandate_defaults(overrides)`；`normalize_mandate(payload, *, defaults=None)` 在 `defaults` 非空时把缺失字段补齐（显式 `null` 视同缺字段），`defaults=None` 仍是「缺字段报错」——**POST / PATCH 的差别只由调用方传不传 defaults 决定**，`UpdateRole` 永远不传。
- 配置默认值的读取路径：新增 `strategy/infrastructure/mandate_defaults.py` 的 `SqlMandateDefaults`（实现 application 层 `MandateDefaultsPort`），一条 `select ... where key in (...) and scope='global'` 读 `config` 表，**不缓存**（新建角色低频，改配置下次即生效；配置中心本身也没有缓存层）；空表返回 `{}`，由 `resolve_mandate_defaults` 兜到 `DEFAULT_MANDATE`。port 可缺省——`CreateRole` 不注 port 时也套兜底常量，单测无需数据库。
- 校验口径不变，另补一条交叉校验：`max_position_pct <= max_gross_pct`（与 `agent/application/admin_agent_ops.py` 的 mandate 编辑同口径）。越界仍是 `strategy.role.invalid_mandate`，HTTP 实际是 **422**（`InvalidArgument.http_status` 既有口径），与任务书写的 400 不符，按既有错误映射走，不改全局。
- 前端：`AdminRiskPage` 加「初始配额」卡（4 个数值输入，比例按百分数 `0.20→20`，`placeholder` 显示兜底默认），保存走**既有** `PUT /api/v1/admin/config/{key}`（`updateAdminConfig`，逐键带 `old_value` 乐观锁），成功后 `invalidateQueries(["admin","config"])`；卡底一行说明写清「平台不做实时限额风控…」。`anomaly_pause` 规则卡加「只读」徽章（阈值写死，改口径=改事故定义）。`AdminDashboardPage` 的待建设清单去掉「风控参数编辑」，保留「自检」。
- 文档：`risk-control.md` §四 改为「**不建设**」决策记录（保留原 13 行早期口径表并标「参考，本平台不实现」，新增 `risk.default.*` 四键表与 POST/PATCH 语义），§六 同样标不建设，§一 三层表与 §八 铁律第 8 条同步；`admin-console.md` §3.4「风控参数」改 ❌ 不做并新增「初始配额」✅；`data-model.md` config 表补四键；`glossary.md` 新增「初始配额」词条（明确「只是默认值不是平台限额」）；`README.md` MOC 描述同步。
- 测试（`backend/tests/test_strategy_roles.py`）：新增 `FakeMandateDefaults`，6 条用例——不传 mandate 用默认、空表走兜底常量、配置改 `0.15` 生效、部分字段补齐、越界值仍拒、`position > gross` 拒；原 `test_create_rejects_missing_mandate_field` 改为 `test_update_rejects_missing_mandate_field`（新语义下只有 PATCH 会因缺字段报错）。
- 验证：`pytest tests -q` 1217 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261202_drop_capital`（本片无迁移，配置中心是键值数据）；`check_docs.py` 0 error 0 warning；`tsc -b && vite build` 通过（`node_modules` 用 junction 指到另一 worktree 后跑）。未实现任何实时风控拦截（冷却 / 股价区间 / 排除 ST / 持仓只数 / 开仓时段）。
### ✅ 已落地：后台自检 `GET /api/v1/admin/risk/checks`（2026-11-22）

- 需求：`docs/admin-console.md` §3.4「自检」与 §八 `/admin/risk/checks` 一直是 ❌。本片补**运维自检**：管理员点一下，看数据库 / 事件流 / 采集链路 / 撮合 / 调度器各自活没活着。**不是风控**——owner 2026-11-22 已定平台不碰实时限额风控（`risk-control.md` §四），挂在 `/admin/risk` 只是历史命名。
- 分层：`trading/domain/selfcheck.py`（`CheckResult` / `SelfCheckReport`，严重度 `fail > warn > ok` 由领域内 `worst_status` 算，路由不做 `max()`）；`trading/domain/ports.py` 加 `SelfCheckPort`；`trading/application/selfcheck.py` 的 `RunSelfCheck` 用 `asyncio.gather(..., return_exceptions=True)` 隔离探针，`latency_ms` 统一在用例里 `perf_counter` 计时，单探针异常只变一条 `fail`（`detail` 只留异常类型名，不带堆栈）。
- 五个只读探针（`trading/infrastructure/selfcheck/`，阈值全为模块级常量并注释理由）：`database`（`SELECT 1` + `alembic_version.version_num` + 连接池 `size()/checkedout()`；池统计拿不到就 `metrics={}`，**不因此 fail**）；`event_stream`（`wake_queue` 积压 > 100 或死信 > 10 → warn）；`collection`（超过 2×interval 没跑过的数据源 1–2 个 → warn，≥3 → fail）；`matching`（最近一次撮合超 24h 或从没跑过 → warn）；`scheduler`（`DataScheduler.health()` 里有任务最近一轮 error → warn）。**只读**：不清理死信、不重试任务、不写审计。
- 接口/装配：`GET /api/v1/admin/risk/checks`，权限沿用 `risk:param:write`（不加新权限点 = 不加迁移），返回 `api_ok(report.to_payload())`；探针在 `main.py` 装配成 `app.state.selfcheck`（注入 `scheduler` 与 `trading.matcher`），路由从 `request.app.state.selfcheck` 取。
- 前端：`AdminRiskPage` 初始配额卡下面加「自检」卡——运行按钮（pending 转圈）、总览（全部正常 / N 项告警 / N 项失败）、五项 icon/label/detail/latency，`metrics` 用 `<details>` 折叠；颜色沿用页内 token `text-down` / `text-amber-600` / `text-destructive`；`AdminDashboardPage` 待建设清单去掉「自检」。
- 测试：新增 `backend/tests/test_admin_risk_selfcheck.py`（严重度取最高、探针异常隔离且其余结果仍在、`latency_ms` 非 None、`event_stream` 阈值参数化 100→ok / 101→warn、路由权限放行 / 403、响应 envelope），并给 `tests/test_anomaly_pause.py` 的路由→权限映射补 `/api/v1/admin/risk/checks`。
- 验证：`pytest tests -q` 1244 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261202_drop_capital`（本片无迁移）；`check_docs.py` 0 error 0 warning；`tsc -b && vite build` 通过。真库跑一遍：`database` ok（迁移 `20261202_drop_capital`，pool 10/1），`event_stream` warn（积压 185、死信 23），未 `start()` 的调度器/撮合按「还没跑过」如实报 warn/ok。
### ✅ 已落地：`wake_queue` 孤儿唤醒清理（2026-11-22）

- 需求：后台自检上线第一天 `event_stream` 探针就报 warn，查真库发现 `wake_queue` 185 条积压里 **148 条是孤儿**——`agent_id` 指向的 agent 行早就不存在（`agent` 表 4 行，队列涉及 46 个 agent_id），且 80% 的 queued 都是 `run_after <= now()`，不是「在等时间窗」而是**永远不会被消费**。
- 根因：`WakeQueue.agent_id` 是裸 `ID` 列，跨域刻意不加外键；`DeleteAgent` 只做「软删 + 吊销凭据 + 发 `agent.deleted`」，不清 `wake_queue`。于是任何 agent 硬删 / 库还原 / 测试清理都会留下永久孤儿行，`reap` 只处理超时和超租约，管不到它们。后果是自检的积压指标长期挂 warn（真积压淹在噪声里）、队列表无界增长、按 `status + priority + run_after` 的索引查询扫死行。
- 端口（`shared/events/domain/ports.py` 的 `EventStorePort`，`SqlEventStore` 实现）：`async def purge_agent_wakes(self, agent_id: int) -> int`（删该 agent 全部状态的唤醒项，返回行数）、`async def inspect_orphan_wakes(self, *, top_agents: int = 10) -> OrphanWakes`（只读盘点：`total` / `by_status` / `agent_ids`）、`async def purge_orphan_wakes(self) -> int`。identity 域照 `DeleteAgent` 发 `agent.deleted` 的既有口子走端口，**不 import events 的 ORM、不直接写别人的表**。
- 孤儿判据（`sql_store._orphan_wake_where()`，SQL 只此一处）：`NOT EXISTS (SELECT 1 FROM agent WHERE agent.id = wake_queue.agent_id)`，`agent` 表按 `table("agent", column("id"))` 引用表名。**不看 `status='disabled'`/`deleted_at`**——软删的 agent 行还在，它的唤醒仍可能被 listener 认领后自己发现「agent 已删」再走 `agent.deleted` 流程；只有行真的没了才是孤儿。
- 用例：`shared/events/application/wake.py` 新增 `ReapOrphanWakes.execute() -> int`（一次 DELETE + commit）。`POST /api/v1/wakes/reap` 响应**加** `orphans` 字段，`reaped`/`requeued` 语义不变；`main.py` 的 60s `wake-reap` 定时任务也顺带跑一遍（数量并入返回值，仅用于日志）。
- 删除即清理：`DeleteAgent` 在软删 + 吊销凭据 + 发事件之后、`commit()` 之前调 `purge_agent_wakes`，**同一事务**失败一起回滚；`status=disabled` 的幂等早退分支也清一次（不发事件、不重复吊销），兜住「库还原后残留」。
- 自检探针（`trading/infrastructure/selfcheck/event_stream.py`）：`evaluate_event_stream(*, backlog, dead, orphan_wakes=0)` 改用 `backlog - orphan_wakes > 100` 才 warn，`detail` 在孤儿 > 0 时补一句「其中 N 条是孤儿（agent 已删），可跑 POST /wakes/reap 清理」；`metrics` 从 `{backlog, dead}` 变为 `{backlog, backlog_effective, orphan_wakes, dead}`（+ 原有 `latest_event_at`/`idle_minutes`）。
- 一次性脚本 `backend/scripts/purge_orphan_wakes.py`：默认**只读**（孤儿条数 + 按状态分布 + 前 10 个 agent_id），`--apply` 才删且删前删后都打印行数；清理走 `ReapOrphanWakes`，脚本里不重写 SQL。
- 真库只读跑一遍：`orphan wakes: 148` / `by status: queued=148` / `agent ids (top 10): 29, 31, 33, 35, 19, 22, 30, 32, 34, 36`；未 `--apply`。探针改完后 `event_stream` = warn，`metrics.backlog=185, backlog_effective=37, orphan_wakes=148, dead=23`（这次 warn 只剩死信 23 条这条真实原因，积压 37 条不再误报）。
- 测试：新增 `backend/tests/test_wake_orphans.py` 10 条——删 agent 清掉 queued/done/dead 三状态且不动别的 agent、重复删除幂等仍清、`NOT EXISTS` 判据在 sqlite 上跑真实语句（软删 agent 的行保留、孤儿删掉、rowcount=2）、判据文案守卫（不含 `deleted_at`/`status`）、`purge_agent_wakes` 只删目标 agent、`ReapOrphanWakes` 返回条数且幂等、积压排除孤儿（100 正常 + 50 孤儿 → ok）、真积压仍 warn、孤儿多于积压不算负、`/wakes/reap` 响应带 `orphans` 且 `reaped`/`requeued` 不变。`tests/test_agent_lifecycle.py` 的 `FakeEvents` 补 `purge_agent_wakes`。
- 验证：`pytest tests -q` 1254 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261202_drop_capital`（本片**无新迁移**，跨域 FK 仍刻意不加）；`check_docs.py` 0 error 0 warning；`tsc -b && vite build` 通过（node_modules 用 junction 指到 `fix-vite-startup` worktree，package.json/lock 逐字相同）。
### ✅ 已落地：审计三件套（trace 视图 / 导出 / 来源 IP+UA）（2026-11-22）

- 需求：`docs/admin-console.md` §3.7 表格里「详情缺 IP/UA」「trace 视图」「导出」三行一直是 ❌，出事故时审计只能一条条翻，拿不到「这条下单链路上一共发生了什么」。本片是功能开发，不是优化。
- 来源 IP/UA（`shared/audit/context.py` 新增）：`record()` 被几十处调用、全都没有 `Request`，所以用 contextvar 承载——`ClientMeta`（frozen slots）+ `_current: ContextVar[ClientMeta | None]`（默认 None 而非 `ClientMeta()`：ruff B039 禁止可变默认值对象；`current_client_meta()` 在库里判空）。`main.py` 在 CORS 之后注册 `@app.middleware("http") _audit_client_middleware`，**最后注册 = 最外层**，`token = set_client_meta(...)` / `await call_next` / `finally: reset_client_meta(token)`（用 `reset(token)` 而不是 `set(ClientMeta())`——set 在并发请求下会漏）。`record()` 签名一字未改：`entry.client_ip or meta.ip`、`entry.user_agent or meta.user_agent`，取不到写 NULL 不报错（定时任务、事件重放、测试）。
- IP 信任边界：`Settings.trust_proxy_headers` 新增，**默认 `False`**——只有部署在 nginx / SLB 后面、且由它覆写 `X-Forwarded-For` 时才该置 True；默认为真等于让任何客户端自报 IP 冒充别人。为真时取 XFF **最左**一项，否则 `request.client.host`，都没有则 None。UA 截断 512 字符。
- trace 视图：`GET /api/v1/admin/audit/trace/{trace_id}`（`audit:log:read`，不加新权限点）。审计走 `store.list_audit_by_trace`（id 升序，多取一条判截断），事件走既有 `SqlEventStore.list_events_by_trace`；`summary` 含 `audit_count/event_count/actions/first_at/last_at/duration_ms/truncated`。`audit` 空才 404 `audit.trace_not_found`；`events` 空是正常情况（不是每条审计都有对应事件），回 200 且 `event_count=0`。上限审计 500 / 事件 200，超了标 `truncated` 而不是静默截断。
- 导出：`GET /api/v1/admin/audit/export?format=csv|jsonl` + 检索同款过滤，权限 `audit:log:export`。**同步流式**（`StreamingResponse`），不做异步任务队列——异步导出要引入任务表 + worker + 结果存储 + 下载链接，是另一个子系统；审计表在真库 850 行的规模下同步流式足够，配合 **50 000 行硬上限**（超出 400 `audit.export_too_large`，`detail={matched,limit}` 让用户先缩时间范围）。CSV 用 `csv` 模块逐格写（`detail` 走 `json.dumps(ensure_ascii=False)`），带 UTF-8 BOM，`created_at` 统一北京时间 ISO。
- CSV 注入防护：`_csv_cell` 里 `if text.startswith(_FORMULA_PREFIXES): text = "'" + text`（`_FORMULA_PREFIXES = ("=", "+", "-", "@")`）——`actor_id` 与 `detail` 是用户可控字段，导出文件被 Excel 打开会执行公式。
- 权限种子：`audit:log:export` **原先没有种子**（`20261120_b7c1d2e3f4a5_admin_auth` 只种了 `audit:log:read`，授 analyst/operator/viewer；super_admin 为 `*`）。迁移 `20261203_audit_client` 里用一条幂等 UPDATE 把它追加给 `operator` / `super_admin`，**不另开迁移**——门禁要求 `alembic heads` 单头就是 `20261203_audit_client`。
- 索引：`event.trace_id` 原先没有索引，trace 视图按它过滤，本片补 `ix_event_trace_id`（同一条迁移）；`audit_log` 的两个新列不建索引（不按 IP 检索）。
- 迁移 `20261203_audit_client`：`audit_log.client_ip` / `user_agent`（`Text` nullable，历史行与 system 来源本来就没有请求）+ `ix_event_trace_id` + export 授权，downgrade 逐项反向。
- 前端：`AdminAuditPage` 的行内展开加一行来源（Globe 图标 + `client_ip · user_agent`，UA 加 `title` + truncate）；`trace_id` 变可点链接，打开 `AdminAuditTraceSheet`（右侧 Sheet，不新开路由，检索条件与页码不丢）——审计与事件按时间交错、竖线 + 圆点，同毫秒审计在前，事件行显示 `P{severity}` 与 payload 单行预览；工具栏加导出下拉（CSV / JSONL），无 `audit:log:export` 的角色不渲染按钮，下载走 `fetch` + `blob` 而不是 `window.open`（400/403 要能显示人话错误）；`AdminDashboardPage` 的待建设清单去掉「审计 trace/导出/IP+UA」，切片 F 明细补上。
- 测试：新增 `backend/tests/test_admin_audit_export.py`（CSV 表头/行数/引号逗号往返/CSV 注入前缀/北京时间/JSONL 不转义中文/超限 400/非法 format/无权限 403/keyset 分页/无上下文落 None/上下文兜底/显式值优先/XFF 在开关关闭时被忽略/UA 截断/中间件落库并复位）；`test_admin_audit_read.py` 补 trace 四项（升序与 summary、audit 空 404、events 空 200、超 500 截断）并把「只读」守卫扩成三条 GET + 两个权限点，仍禁止任何写方法。
- 真库只读核对（`DATABASE_URL` 指向本地真库，只 `select`）：`audit_log` **850 行**，其中带 `trace_id` 的 **39 行**（37 条不同 trace）；`alembic_version = 20261202_drop_capital`（本片迁移**未**应用，真库保持原样），`pg_indexes` 里没有任何 trace 相关索引。`client_ip`/`user_agent` 两列上线后历史行均为 NULL——不回填，也没有能回填的数据源。
- 验证：`pytest tests -q` 全绿；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261203_audit_client`；`check_docs.py` 0 error 0 warning；`tsc -b && vite build` 通过。

### ✅ 已落地：通知通道 — 人侧站内信（2026-11-22）

- 需求：`docs/notification.md` 的三方向里，「平台 → 人（owner）」一直是零代码——`grep -rn "notification" backend/app` 一个文件都没有，风控预警 / 爆仓 / 赛况 / 异常这些**该推给人的消息全沉在 `event` 表里没人看**。本片只做站内信；邮件 / 短信要配 SMTP / 服务商密钥，属外部集成，表里留 `channel` 字段（`inbox`/`email`/`sms`）以后接，不改表。
- 新域 `backend/app/notification/`（四层）：`domain/models.py`（`Notification` / `AgentContact` / `NotificationKind` / `Channel`，severity 直接复用 `shared.events.Severity`，不造第二套）、`domain/ports.py`（`NotificationPort`）、`infrastructure/models.py`（`NotificationRow`）、`infrastructure/repository.py`（`SqlNotificationRepository`，跨域读 `agent` / `capital_account` / `agent_account_binding` 走只读 `table()` 投影，同 `sql_store._AGENT_IDS` 口径）、`infrastructure/templates.py`、`application/notifications.py`、`application/dispatch.py`、`api/routes.py`。`shared/infra/db.py:import_all_models()` 登记新域。
- 表 `notification`（迁移 `20261204_notification`，down_revision=`20261203_audit_client`）：`recipient_user_id`（→ `user_account.id`，**不是** `principal.id`）、`kind`、`severity smallint`、`channel`（默认 `inbox`）、`title`/`body`（渲染好的文案，前端不再拼）、`payload jsonb`、`event_id`、`dedupe_key`、`read_at`、`created_at`；索引 `(recipient_user_id, read_at, id)` / `(created_at)` / **部分唯一** `(recipient_user_id, dedupe_key) WHERE dedupe_key IS NOT NULL`。**不加外键**（跨域一致，同 `wake_queue.agent_id`）。
- 分发挂在事件中枢：`shared/events/application/publish.py` 新增 `register_event_hook(hook)`（模块级注册表，`shared` 不反向 import 任何域），`PublishEvent.execute` 在事件落库后、提交前 `await _run_hooks(...)`；`notification/application/dispatch.py` 在 import 时把自己注册上去（`main.py` 引入 router 即生效）。**SAVEPOINT 隔离**：`try: async with session.begin_nested(): await notify_owner(session, event) except Exception: logger.warning("notification dispatch failed for event %s", event.id, exc_info=True)`——失败只回滚这个 savepoint，事件照常提交。
- 白名单写死在 `templates.NOTIFY_EVENT_TYPES`，**不用前缀通配**（`risk.*` 会把资讯类 P2 也捞进来）：`risk.stop_loss`/`risk.take_profit`/`risk.daily_loss_limit` → `risk_alert`，`risk.anomaly_pause` → `anomaly`，`contest.eliminated` → `bust`，`contest.finished` → `contest`。**与派发单原始清单的三处出入**（按 `catalog.py` 实际改名）：`risk.breaker_tripped` 不存在 → 实际是 `risk.daily_loss_limit`；`trading.busted` 不是事件（是 Conflict code）→ 实际是 `contest.eliminated`；`contest.settled` 不存在 → 实际是 `contest.finished`。
- 收件人解析（`dispatch._agent_id_for`）：先取 payload 的 `agent_id`（权威），再退回 `subject_type=="agent"` 的 `subject_id`，最后按 `account_id` 反查 `capital_account.owner_agent_id` → 未撤销的 `agent_account_binding.agent_id`。**这一步是必要的**：`risk.stop_loss`/`risk.take_profit` 的 `subject_type` 是 `"position"`、`contest.eliminated` 是 `"contest"`，若只认 `subject_type=="agent"`，止损止盈和爆仓通知一条都发不出来。owner 为空（真库 `agent=2 awu`）直接跳过、不报错；反查不到归属也不投——宁可少发一条，不发给错的人。
- 模板（`templates.render(kind, payload) -> (title, body)`）：四类按 `notification.md` §6.2 的标题前缀；未知 kind 兜底 `title=kind` + `body=json.dumps(payload)` 并写 `payload["_unrendered"]=true`；缺字段写「暂无」不补 0。**两处文案修正**（载荷不支持原文案，见报告）：标题括号里放的是**事件类型**而不是 `payload.code`（`risk.stop_loss.code` 是股票代码，撞名但语义不同）；`contest.finished` 报的是结算结果不是榜单，标题渲染成「已结算」。P2 合并窗口未实现，在模块 docstring 里注明（去重只靠唯一索引）。
- 用户侧 API（不加新权限点，走 `UserDep`）：`GET /my/notifications`（`unread_only` / `kind` / 分页，扁平分页口径，越界页收敛到最后一页并重取该页）、`GET /my/notifications/unread-count`（`{total, by_severity:{"0","1","2"}}`）、`POST /my/notifications/{id}/read`（幂等，返回原 `read_at`）、`POST /my/notifications/read-all`（只影响自己）。别人的 id 与不存在的 id 都是 404 `notification.not_found`，不 403、不泄露存在性。
- 前端：`components/layout/notification-bell.tsx` 插在 `app-layout.tsx` 的**桌面与移动两个 header** 的右侧组里（放这里是因为它跟 `GlobalSearch`/`AgentSwitcher`/`MarketClock` 同属「当前用户视角」的常驻全局动作，进任何页面都能看到；未登录直接不渲染）；红点有 P0 未读用 `bg-destructive`、否则 `bg-primary`；点击开 `Sheet` 显示最近 20 条 + 「查看全部」。`pages/NotificationsPage.tsx`（路由 `/notifications`，`RequireUser` 组内）列表 + 未读/全部 + 四类 kind 筛选 + 「全部已读」+ 分页；行左边框 P0 `border-destructive`、P1 `border-amber-500`、P2 无。`lib/notification-types.ts` / `lib/notification-queries.ts`（未读数轮询 30s，已读 mutation 失效 `['notification']`）。`AdminDashboardPage` 切片表加「通知通道（站内信 ✅ / 邮件短信待做）」。
- 测试 `backend/tests/test_notifications.py` 18 条：四模板标题前缀与 agent 名、未知 kind 兜底、白名单无通配、分发（持仓级事件按账户反查 owner）、owner 空跳过、非白名单不投、反查不到账户不投、**通知抛异常不影响事件落库**（monkeypatch + 假 session 断言 savepoint 执行且 event 行仍在）、同 `dedupe_key` 只一条、分页与越界收敛、unread/kind 过滤、未读分组、他人 id 404、read 幂等、read-all 只动自己的行。`tests/test_schema.py` 的 `EXPECTED_TABLES` / `MARKETDATA_TABLES` 补 `notification`（站内信用 `created_at`，无 `ingested_at`）。
- 文档：`notification.md` §五 标「已实现：站内信」并补分发口径与事件→模板映射表、§七 加第 6 条铁律「分发失败不能拖垮事件中枢」；`data-model.md` 新增 §11 `notification`；`api-reference.md` 新增「用户通道（通知 / 站内信）」四端点；`README.md` 领域索引描述更新。
- 真库只读核对：`agent` 表 4 行，`owner_user_id IS NULL` **1 行**（`id=2, name=awu`），这行收不到通知；`notification` 表尚未创建（`alembic_version = 20261203_audit_client`，本片迁移**未**应用）。
- 验证：`pytest tests -q` 1291 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261204_notification`；`check_docs.py` 0 error 0 warning；`npm run build`（`tsc -b && vite build`）通过。

### ✅ 已落地：事件管理 — 订阅查看（跨 agent 反查）（2026-11-22）

- 需求：`docs/admin-console.md` §3.6 表格最后一行「订阅查看」一直是 ❌。单个 agent 的 `wake_policy` 早就能在 Agent 详情里看（`admin_agent_routes.py` 的 `session.get(WakePolicy, agent_id)`），缺的是**反过来的问题**——排查「这条事件为什么没唤醒任何人」时，管理员要问的是「**谁**订阅了 `market.limit_up`」，而原来只能一个个 agent 点进去翻。
- 后端：`shared/events/domain/ports.py` 新增 `AgentSummary` + `AgentDirectoryPort`（最小接口 `get_many(ids) -> dict[int, AgentSummary]`）；`shared/events/infrastructure/directory.py` 新建 `SqlAgentDirectory`（`table("agent", column("id"), column("name"), column("status"))` 只读投影，**不 import identity 的 ORM**，同 `sql_store._AGENT_IDS` 口径）；`domain/matching.py` 新增 `subscription_covers(policy, event_type, *, now)` 与 `expand_patterns(patterns)`；`application/admin.py` 新增 `ListSubscriptions` / `GetSubscription` 两个用例；`api/admin_events_routes.py` 新增 `GET /admin/events/subscriptions`、`GET /admin/events/subscriptions/{agent_id}`（声明在 `/{event_id}` 之前，避开路径参数吞掉）。
- **命中判定只有一份**：`subscription_covers` 构造一条只含类型的探针事件（`payload={}`、`origin="admin:subscription-probe"`）交给 `match_subscription`，**不在 SQL 里 `on @> '["x"]'`**——`wake_policy.on` 支持 `market.*` 通配，精确匹配会把通配订阅漏掉，而「这类事件没人订阅」恰恰是排查唤醒失败时最容易被信以为真的错误答案。真库实测：48 行订阅全含 `market.*`，传 `event_type=market.limit_up` 走 `match_subscription` 命中 48 条，精确匹配会是 0 条。
- **探针刻意抹掉 `where`**：`where` 的条件落在**具体事件的 payload** 上（`change_pct >= 9.5` 之类），清单页只有「类型」没有「那条事件」。抹掉 `where` 让带条件的订阅照样出现、条件原样随行返回给人判断；**不抹掉就会让它们静默消失**，比多显示一行危险得多。定向 / 回灌防护靠探针的空 payload 与固定 origin 恒为 False。
- **清单口径**：没有 `wake_policy` 行的 agent 不出现——这是「订阅清单」不是「agent 清单」，「没配过订阅」和「配了空列表」是两件事。详情端点则对没有 `wake_policy` 行的 agent 回 **404 `subscription.not_found`**（`detail={agent_id}`），因为「这个 agent 没配订阅」和「没这个 agent」必须分得开。
- **`subscribed_to_event_type` 是三态**：传了 `event_type` 是 `true`、没传是 `null`。**不编 `false`**——那会把「没筛选」显示成「不订阅」。
- **`agent_name` 可以为 `null`**：`agent` 行已不存在（软删残留）时给 `null`，不拿 id 冒充名字；一页一次 `IN (...)` 批量查（`AgentDirectoryPort.get_many`），不逐行 `session.get`（每页 50 行会放大成 51 次往返）。
- **`matched_event_types` 在后端展开**：`market.*` 覆盖哪些类型只有 `domain/catalog.py` 的 `EVENT_SEVERITY` 知道，`expand_patterns` 按注册表顺序展开给前端看，前端不硬编 46 个类型——订阅 tab 的事件类型下拉直接复用 `lib/event-catalog.ts` 的 `EVENT_TYPES` 镜像。
- **未注册的类型回 400**（`event.invalid_filter`，`detail={types:[raw]}`）：拼错一个字母就「悄悄查出空列表」是排查最坏的失败模式。
- 前端：`AdminEventsPage` 加第三个 tab「订阅」——`type EventsTabKey = "events" | "dlq" | "subscriptions"`，`SubscriptionsTab` 表格列 Agent / 状态 / 订阅（通配用实心 badge、精确类型用描边）/ 优先级 / 预算 / 条件，顶部 `EventTypeSelect`（Popover + Command，按 `EVENT_TYPES` 的 group 分组，**前端无 select 组件**）+「有预算」toggle；行点击开右侧 `Sheet` 看 `matched_event_types` 展开列表 + `recent_wakes` 表；空态按是否过滤分「没有 agent 订阅这组条件」/「还没有任何 agent 配置订阅」。`EventsTab` / `EventDetail` 各加 `onInspectSubscribers`，事件详情头部的「查看订阅者」切到订阅 tab 并带上该事件类型做过滤——把「这条事件投给了谁」和「谁订阅了这类事件」连成一条路径。`lib/admin-api.ts` 新增 `AdminEventSubscriptionRow/Page/Query/Detail` 类型 + `listAdminEventSubscriptions` / `getAdminEventSubscription`。
- 真库只读核对（直连 `postgresql+asyncpg://ashare_arena_app@127.0.0.1:5432/ashare_arena`，只 `select`）：`wake_policy` **48 行**，`agent` 表只有 **4 行**（`awu` / `awu-alpha` / `awu-beta` / `smoke-tmp-25431-renamed`），所以 **44 行 `agent_name` 为 `null`**（页面显示 `#<id>`）——软删残留的极端样本。每行 `on` 20 个元素（含重复），含 `schedule.*` / `market.*` / `risk.*` 三条通配，`where` 全 `{}`，`priority` 全 2，`budget = {coalesce_ms:0, quiet_hours:[23,8], max_wakes_per_day:100, max_tokens_per_day:800000}`；`wake_queue` 127 行；`alembic_version = 20261205_notification_admin`（本片**无新迁移**）。直连跑用例：`event_type=market.limit_up` → 48 命中、`subscribed_to_event_type=true`；`GetSubscription(agent_id=2)` → name `awu`、展开 **28** 个类型、`recent_wakes` 10 条 id 倒序 `[64,53,52,51,50,49,48,47,46,45]`。
- 测试：新增 `backend/tests/test_admin_event_subscriptions.py` 24 条——列表全返回、按 `agent_id` 稳定排序翻页、**`event_type` 过滤走通配**（`["market.limit_up"]` 与 `["market.*"]` 传 `market.limit_up` 都返回，核心防退化成 SQL 精确匹配）、`risk.stop_loss` 不误伤、带 `where` 的订阅不被静默藏起来、`subscribed_to_event_type` 三态、无 `wake_policy` 的 agent 不出现、**`directory.calls` 只有 1 次**（不 N+1）、`agent` 行不存在 → `agent_name: null`、`has_budget` 过滤、越界页收敛、详情通配展开（含精确订阅只展开成自身）、`recent_wakes` 倒序且 10 条、只返回本 agent 的 wake、无订阅 404 `subscription.not_found`、未注册类型 400、两个端点都挂 `event:stream:read`、`viewer`/`analyst` 可读、无该权限的角色 403。
- 文档：`admin-console.md` §3.6 的「订阅查看」改 ✅ 并补端点与决策；`api-reference.md` 新增「管理端事件（/admin/events）」两行；`event-catalog.md` 的「订阅关系速查」补「跨 agent 查看」。
- 验证：`pytest tests -q` 1342 passed；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261205_notification_admin`；`check_docs.py` 0 error 0 warning；`npm run build`（`tsc -b && vite build`）通过。

### ✅ 已落地：`wake_policy` / `run_record` 孤儿行（item 53 只清了 `wake_queue`）（2026-11-22）

- 断链：item 53 修孤儿唤醒只处理了 `wake_queue`。同一个 `DeleteAgent` 删除路径下，`wake_policy`（PK `agent_id`）与 `run_record`（`agent_id` 列）都不清，真库实测 `wake_policy` 48 行 / `agent` 4 行 → **44 条孤儿**、`run_record` 1 条。后果直接打脸 item 59：后台问「谁订阅了 `market.limit_up`」返回 48 条，44 条是幽灵，管理员数不出真有几个 agent 在订阅；更糟的是残留 `wake_policy` 仍参与 `match_subscription`，事件照常入队、再长成新的 `wake_queue` 孤儿。
- 端口（`shared/events/domain/ports.py`）：新增 `purge_agent_policy(agent_id) -> int` / `purge_agent_runs(agent_id) -> int`，`purge_agent_wakes` 保留；`inspect_orphan_wakes()` / `purge_orphan_wakes()` 返回值从 `OrphanWakes` / `int` 改成按表分组 `{"wake_queue", "wake_policy", "run_record", "total"}`（`total` 由实现给出，自检和路由不自己加）。`OrphanWakes` dataclass 随之删除。
- 判据只有一份：`sql_store._orphan_wake_where()` 泛化为 `_orphan_where(model, agent_column)`，`_ORPHAN_TABLES` 三行共用：`NOT EXISTS (SELECT 1 FROM agent WHERE agent.id = <table>.agent_id)`。**不是 `deleted_at IS NULL` / `status != 'disabled'`**——软删的 agent 行还在，它的唤醒仍可能被 listener 认领后走 `agent.deleted` 流程；只有行真的没了才是孤儿。
- `DeleteAgent`（`identity/application/agents.py`）同事务顺序 `purge_agent_runs` → `purge_agent_wakes` → `purge_agent_policy`，**policy 最后清**：先清队列再清订阅的话，中间若有并发发布事件会按残留 policy 入队新的 wake（同事务回滚能兜住，但「先断源再清积」的顺序更稳）；`status=disabled` 的幂等早退分支同样清三张表。理由写进了方法 docstring。
- 自检探针（`trading/infrastructure/selfcheck/event_stream.py`）：`metrics` 加 `orphan_policy` / `orphan_runs`（`orphan_wakes` 语义仍是 `wake_queue` 条数）；`backlog_effective` 只扣 `wake_queue` 孤儿（订阅与运行记录不占队列）；三类孤儿任意一类 > 0，`detail` 都补一句「可跑 `POST /wakes/reap` 清理」。
- 订阅列表（`shared/events/application/admin.py` 的 `ListSubscriptions`）：加 `include_orphans: bool = False`，默认 `wake_policy LEFT JOIN agent` 里 agent 不存在的行不返回；响应加 `orphan_count`（**隐藏但告知**，否则 48 变 4 会让人以为丢数据）。`GET /admin/events/subscriptions` 加 query `include_orphans=false`。前端 `SubscriptionsTab` 加「含已删除 agent」开关，翻开才传 `true`，幽灵行整行 `opacity-60` + 标的 `agent 已删除`。`GetSubscription` 不改——按 id 直接取，孤儿 agent 本来就该 404。
- 一次性脚本 `backend/scripts/purge_orphan_wakes.py` 改成清三张表：默认只读按表打印 + total，`--apply` 才真删并按表打印实删；脚本名不改（已进文档），docstring 改「孤儿唤醒与订阅」；清理走 `ReapOrphanWakes`，脚本内不重写 SQL。
- 真库只读跑（2026-11-22，`DATABASE_URL` 指向开发库，未 `--apply`）：`wake_queue: 0 / wake_policy: 44 / run_record: 1 / total: 45`。`ListSubscriptions` 直连实测：默认 `total=4`、`orphan_count=44`、items 4（`awu` / `awu-alpha` / `awu-beta` / `smoke-tmp-25431-renamed`）；`include_orphans=True` → `total=48`、`orphan_count=44`，其余 44 条 `agent_name=None`。item 59 的「48 条命中」现在是「4 个真 agent + 44 条被挡掉的幽灵」。
- 测试：`tests/test_wake_orphans.py` 扩到三表——DeleteAgent 清三表且顺序为 run→queue→policy、幂等分支同样清、只删自己的 agent、软删 agent 的行保留、`inspect_orphan_wakes` 分组且 `total` 等于各项之和、`purge_orphan_wakes` 只删孤儿（正常行不动）、三表判据编译后只有一份 `NOT EXISTS`（count 与 delete 的 WHERE 一致、不含 `status`/`deleted_at`）、`orphan_policy`/`orphan_runs` 不影响积压且 detail 提 `POST /wakes/reap`、reap 路由返回分组 `orphans`。sqlite 夹具只建 `wake_queue` 真 DDL，另三张表手写最小列（`wake_policy` 真 DDL 的 `'[]'::jsonb` sqlite 不认）。`tests/test_admin_event_subscriptions.py`：默认排除孤儿、`include_orphans=true` 含且 `agent_name=None`、`orphan_count` 只数被挡掉的、真 agent + 孤儿默认只返回 1 条、路由 query 透传。
- 文档：`agent-bridge.md` 容错表孤儿行改三表 + 删除顺序；`api-reference.md` 的 `/wakes/reap` 响应说明改分组；`admin-console.md` §3.6 订阅查看补「孤儿默认排除、隐藏但告知」。
- 验证：`pytest tests -q` **1348 passed**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261205_notification_admin`（本片无迁移、无新权限点）；`check_docs.py` 0 error 0 warning；`npm run build`（`tsc -b && vite build`）通过。

### ✅ 已落地：用户端「我的角色」+「我的打法」（2026-11-23）

- 需求：owner 问「用户端选择角色和打法的页面做了吗？之前说过用户可以自建私有角色和打法」。核实结论：后端 `strategy` 域 10 个端点早就是 `current_actor`（不是 admin-only），私有归属靠 `X-Arena-Agent` 头解析成 `source='agent' + agent_id`，**本片零后端改动、零迁移**；缺的只是用户侧页面。
- `frontend/src/lib/strategy-types.ts`（新）：用户侧 Role / Playbook / Brief / Mandate 与 Create/Update 请求体。与 `admin-api.ts` 的同名类型是两套视图——用户侧**请求体里没有 `source` / `agent_id`**，类型上就传不出去。
- `frontend/src/lib/strategy-api.ts`（新）：`listRoles` / `getRole` / `createRole` / `updateRole` / `deleteRole` + playbook 同构五条，走 `lib/api.ts`（自动带 JWT 与 `X-Arena-Agent`）。`lib/api.ts` 顺带补了缺失的 `apiPut`（原先只有 GET/POST/PATCH/DELETE）——`PUT /strategy/roles/{name}` 与 `PUT /strategy/playbooks/{key}` 没有它就得在业务层手搓 fetch。
- `frontend/src/pages/RolesPage.tsx`（新，路由 `/me/roles`）：表格列 角色（含 mandate 摘要）/ 标签 / 打法数 / 来源 / 状态 / 操作。**只有 `source='agent'` 的行渲染编辑/删除**，预设行渲染「只读」并带 `title`——后端会 403，前端不让人点了才报错。新建/编辑弹窗：角色名、mandate 四值（百分数输入，提交时 /100，越界 0–100 前端先拦）、允许打法多选（候选来自 `GET /strategy/playbooks?status=active`）、禁用项、风格、持有周期、标签（逗号分隔）、brief 5 区块、状态。
- `frontend/src/pages/PlaybooksPage.tsx`（新，路由 `/me/playbooks`）：表格列 key / 名称 / 版本 / 来源 / 状态 / 操作。预设只读。弹窗用 `Textarea` 编 JSON 模板，前端只做「合法 JSON + 对象 + 含 `mode`/`sizing_pct`/`stop_loss_pct`」的校验（后端 `TEMPLATE_REQUIRED_KEYS` 的镜像），不引可视化编辑器；key 前端先按 `^[a-z][a-z0-9_]{1,63}$` 拦（与 `PLAYBOOK_KEY_RE` 一致），编辑时 key 禁改。编辑前先用 `GET /strategy/playbooks/{key}` 补 `template`（列表行只有 summary）。
- 导航 `app-layout.tsx` 的 `NAV_ITEMS` 加「角色」「打法」两项（`Users` / `BookOpen`，lucide-react），`MePage` 加两张入口卡（可选 / 预设 / 我建的，统计来自 `listRoles` / `listPlaybooks`）。`labels.ts` 新增 `STRATEGY_SOURCE_LABEL`（preset=预设 / user=公共 / agent=我的）与 `STRATEGY_STATUS_LABEL`（active=启用 / draft=草稿），管理员页的私有同名常量没动。
- **刻意不做的事**：不传 `source` / `agent_id`（传 `source='user'` + 空 agent_id 会让条目对所有人可见，跟「私有」正好相反）；不给 `role` / `playbook` 加 `user_id` 列（归属已有 `agent_id`，迁移纯属多余）。
- 验证：`npx tsc -b --noEmit` 通过；`npm run build`（tsc -b && vite build）通过；`pytest tests -q` 1384 passed / 4 skipped；`ruff check app tests` All checks passed；`alembic heads` 单头；`check_docs.py` 0 error 0 warning。

### ✅ 已落地：角色/打法「分享」+ 私有条目只读保护（2026-11-23）

- 需求（owner 原话）：「用户如果觉得自己的角色和打法好的话，可以支持分享的。但是我们后端是可以随便获取的，最好是只查看，不修改用户私有的角色和打法。」核实：**「不能修改」本来就成立且更严**——他人私有条目连列表都看不到（`is_visible` 过滤），按名字取直接 404 不泄露存在性；缺的只是「分享」。
- 分享是独立维度，不塞进 `source`：`role.shared` / `playbook.shared`（`boolean NOT NULL DEFAULT false`，迁移 `20261208_shared_flag`）。理由——`source` 三值的语义是「谁生成的」，加个 `shared` 会逼着所有 `source='preset'` 的判断跟着改，而预设/用户条目本来就公共，分享对其无意义。
- 可见性（`strategy/domain/models.py:376` `is_visible`）：加 `shared` 参数 → admin 全可见；`source != 'agent'` 全可见；`shared` 为真全可见；否则仅创建者。两个 repository 的 `list()` 同步改成 `or_(source != 'agent', shared, agent_id = viewer)`。**改/删守卫一个字没改**：`shared` 只放宽可见，别人拿到分享条目后 `PUT` / `DELETE` 仍是 403——「只查看不修改」不因分享而破。
- 新端点：`PUT /api/v1/strategy/roles/{name}/share`、`PUT /api/v1/strategy/playbooks/{key}/share`，body `{shared: bool}`。口径：看不到的条目 404（不泄露名字）→ 非 `source='agent'` 422 `strategy.share.not_private`（预设/用户条目本来就公共，分享无意义）→ 非作者 403 → 幂等（已是目标值返回 `changed: false`，不白写库）。审计 `strategy.role.share` / `strategy.playbook.share`，`detail={shared, changed}`；`shared/audit/actions.py` 补两个中文标签（`test_labels_inventory` 会扫）。
- MCP：`role_share(name, shared)` / `playbook_share(key, shared)`，工具数 61 → **63**（`docs/mcp-tools.md` 全表重编号，策略组 10 → 12；`SKILL.md` 清单 + 场景速查第 12 条并入分享；`test_mcp_tools_inventory.py` 的 `EXPECTED_TOOL_COUNT` / `NEW_TOOLS` / `REQUIRED_ARGS` 同步）。
- 前端：`RolesPage` / `PlaybooksPage` 加「共享」列（已共享 / 私有）与「分享 / 取消分享」按钮，确认弹窗写明「分享后其他 Agent 可以看到并使用，但只有你能修改」。**来源列改成按 `agent_id` 判「我的 / 他人」**——别人的分享条目 `source` 同样是 `agent`，只看 source 会把他人条目显示成「我的」并渲染出编辑按钮（点了才吃 403）。他人分享条目只渲染「查看」：角色直接展示全量字段，打法用 `GET /strategy/playbooks/{key}` 拉 `template` 后只读展示。`Playbook.to_summary()` 因此补了 `agent_id`（列表行才能判归属）。`labels.ts` 加 `SHARED_BADGE` / `PRIVATE_BADGE` / `STRATEGY_AGENT_MINE_LABEL` / `STRATEGY_AGENT_OTHERS_LABEL`，`STRATEGY_SOURCE_LABEL.agent` 由「我的」改「Agent」（归属不再由 source 决定）。
- 迁移链：`develop` 上已有 `20261207_agent_deleted_at`（agent 删除分流），真库也停在那——本片先 `chore: 合入 develop` 再把自己的迁移接在 `20261207` 之后，`alembic heads` 保持单头。合入的 `05209d1`（`allowed_playbooks` 空数组=不限）不改本片口径。
- 已知不对称（沿用既有口径，本片不动）：删他人的**私有**角色回 404（不泄露存在性），删他人的**私有**打法仍回 403（`test_strategy_playbooks.py::test_delete_others_agent_playbook_forbidden` 已固化这个判据）；要统一得单独一片改测试与文档，不夹在分享里。分享之后的条目本来就可见，两者都是 403。
- 验证：真库 `alembic upgrade head` 已跑（`20261207_agent_deleted_at → 20261208_shared_flag`），`information_schema.columns` 实测 `role.shared` / `playbook.shared` 都是 `boolean NOT NULL DEFAULT false`（`role` 20 行、`playbook` 9 行未受影响）；`pytest tests -q` **1422 passed**；`ruff check app tests` All checks passed；`check_docs.py` 0 error 0 warning；前端 `npx tsc -b --noEmit` 与 `npm run build` 通过。
- 新增测试 `backend/tests/test_strategy_share.py`（18 条）：私有他人 404、分享后他人 200 且内容全、列表只见 shared、作者分享→可见→撤回→再 404、幂等 `changed=false`、他人对分享条目改/删仍 403、他人对私有条目开分享得 404、预设开分享得 422 `strategy.share.not_private`、playbook 同构、MCP 两个工具的 method/path/body。

### ✅ 已落地：外部数据源隔离（配置驱动选源）+ 接入指南（2026-11-23）

- 需求：让别人能替换/适配数据源而不改业务代码，并给出从零接入说明。核实后真正的洞：`container.py` 硬编码 `EastmoneyAdapter`/`TencentAdapter`/三家资讯源，换源只能改源码重打包；东财专属的 `edge.configure/install`（进程内 DNS monkey-patch）和写死的 `User-Agent`/`Referer` 放在容器里，污染所有源；没有适配器模板与接入指南；`ENDPOINTS` 漏了 `sina`、`wscn`。
- 选源（`core/config.py`）：新增 `MARKETDATA_SOURCE`（默认 `eastmoney`）、`MARKETDATA_NEWS_SOURCES=cls,wscn,ths`、`MARKETDATA_FALLBACK_SOURCES=tencent,sina`、`MARKETDATA_SOURCE_PLUGINS`（`a=module:Class;b=...` 或 JSON）。值都是**源名**，不是类路径。
- 注册表（`marketdata/infrastructure/registry.py`）：`SOURCE_FACTORIES` 六个内置源 → `module:Class`；`CAPABILITY_FACTORIES` 表达同源多能力（`("ths","news")` → `ThsNewsAdapter`、`("sina","kline")` → `SinaKlineAdapter`）；`resolve` 报清楚是哪个 spec 坏了；未知源抛 `未知数据源 'x'，可用：[...]`；`build()` 按参数名注入 `raw_store/cache/timeout`，东财额外注入 edge 开关与 TTL。插件可追加或覆盖同名源。**没用 `importlib.metadata.entry_points`**：还没到「pip 装包即用」的场景，`module:Class` 可调试。
- 请求头与 edge 收口：新增 `transport.build_client(headers=, timeout=)` 统一 limits/retries；`EastmoneyAdapter` 持有 `DEFAULT_HEADERS`（`_EM_HEADERS`）并在自己 `__init__` 里按 `settings.em_edge_enabled` 装 edge；`container.py` 删除 `edge` import 与全局 headers，只留「解析 → 组装 → 生命周期」；`main.py` 删除重复的 edge 安装。别的源（腾讯/新浪/资讯）本来每次请求自带 headers，不受影响。
- 装配语义（`container.py`）：主源按 `MARKETDATA_SOURCE` 解析，**必须覆盖 `PRIMARY_METHODS` 的 16 个读方法**，缺一个启动即报错并列出缺口（宁可启动失败，不在请求时 AttributeError）；降级链按顺序、同名跳过、不支持该能力的源自动不参与，K 线按 `(源名,"kline")` 换类；行情链单源不套 `FallbackQuotePort`。默认配置装配结果与改造前逐类型一致（有测试固化）。
- 模板与文档：新增 `marketdata/infrastructure/template.py`（全 15 个 Port 方法桩，每个 docstring 写返回/单位/口径与「不实现时上层落 gap」）；新增 `docs/data-source-adapter.md`（三层理由 / 六步接入 / 15 Port 字段契约 / 三条写死口径 ratio、时点、复权 / 降级链 / 验证 / 常见错误）；`docs/data-source-port.md` 同步更新（15 Port 表替换过时示意代码、字段补 `ingested_at/source`、适配器清单扩全、互链）；`docs/README.md` 登记。
- 数据源治理：`ENDPOINTS` 18 → 21，补 `sina_kline`、`sina_sector`、`wscn_news`，`sector` 的 `degradation_options` 补 `sina`；`datasource_probe.py` 同步加三个 `_probe_*`（后台探活不覆盖新端点会 RuntimeError）。
- 测试：`tests/test_datasource_registry.py`（内置源全可解析、未知源报错列可用源、插件追加/覆盖/坏条目、`ENDPOINTS` 的 source 与 degradation_options 都已登记、`TemplateAdapter` 实现全部 15 个 Protocol、`MarketDataContainer.start()` 未知源报错且 `quote_port` 不半成品、默认装配类型与原实现一致、主源不可配满时启动报错、插件源可当主源）；`tests/test_adapter_conformance.py`（方法名/必填参数与 Port 一致、全 async、空结果 `[]`/`{}`、网络失败收敛为 `DataUnavailable`，`httpx.MockTransport` 不联网）。
- 验证：`pytest tests -q` **1451 passed, 4 skipped**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261208_shared_flag`；`check_docs.py` 0 error 0 warning；前端 `npx tsc -b --noEmit` + `npm run build` 通过（built in 8.46s）。
- 行为不变的实证：同一开发库、同一份缓存，改造前（develop @ 8294efb，8700）与改造后（本分支，8799）各抓 `/api/v1/market/quote/600000`、`/limit-up-pool`、`/kline/600000`，除实时采集的 `ingested_at` 外**逐字段完全一致**（limit-up-pool 连字节都一致）。故意把 `MARKETDATA_SOURCE` 配成 `no_such_source`，启动抛 `ValueError: 未知数据源 'no_such_source'，可用：['cls', 'eastmoney', 'sina', 'tencent', 'ths', 'wscn']`，不静默回退东财。
- 已知限制：主源不是东财时 `market.eastmoney` 为 `None`，后台数据源探活里仍指向东财的端点会失败；要让探活也跟随选源，需要把探活目标改成按注册表解析，另开一片。

### ✅ 已落地：数据健康闭环修复（2026-11-23）

- 断链（owner 原话）：「刚才看了数据健康，只有检查没有下一步处理动作，无法做到闭环。我们有数据接口，可以执行？为什么不能做到闭环的。除非有些不能重新跑的，就像竞价，是9:25的快照，不是全天都能获取的。」——上一片的看板只诊断不下手，缺口要人手工跑脚本。
- 搬家（行为零变化）：`run_sync()` / `_universe()` + 三个 what 常量从 `backend/scripts/sync_marketdata.py` 原样搬到 `backend/app/marketdata/application/sync_runner.py`（**API 不能 import `scripts`**），脚本改成从 app 层 import、只留 `_parse_args` / `_run` / `main`。`python -m scripts.sync_marketdata --help` 搬前搬后一致。
- 可修性判定（`system/domain/data_health.py`）：新增 `RepairKind = Literal["sync","kline","recompute","manual","none"]` 与 `RepairSpec(kind, what, supports_date, description)`，两张映射 `REPAIR_BY_TABLE` / `UNREPAIRABLE_REASON` **覆盖全部 23 张表**；`TableFreshness.to_payload()` 增 `repair` / `unrepairable_reason`，**互斥且必有一个非空**（测试钉住）。
- 分类（判据是「上游还提不提供」，不是「我们想不想修」）：`sync` 可回补 = 三池→`pools`、`zt_reason`→`reasons`、龙虎榜→`lhb`、`emotion_daily`→`emotion`、`sector_daily`/`sector_meta`→`sector`、`stock_flow`→`flows`、`theme_daily`→`themes`、`seal_snapshot`→`seal`；`sync` 整体重刷 = `index_kline`→`index`、`sector_flow_daily`/`pool_flow`→`sector-flow`、`sector_member`→`members`；`kline` = `kline_daily`（本项目自采集，支持按日回补）；`none` = `auction_daily`、`margin_north_daily`、`market_intraday`、`news`（时点快照，上游不提供历史）；`recompute` = `candidates`（走 `RefreshCandidates.execute(trade_date)`）；`manual` = 五个孤儿表（指到 `scripts/cleanup_dirty_data.py`）；`none` = `securities`（app 内没有任何采集入口）。
- **对任务分类表的四处纠正**：① `sector_meta` 不是 `members` 驱动，是 `SyncSectorDaily._upsert_sector_meta` 写的 → 归 `sector` 且支持日期；② `securities` 在 app 内只被读、没有采集写入，`members` 不成立 → 归 `none` 并写清原因；③ `market_intraday` / `news` 是时点快照、上游不提供历史，归 `none`；④ 早期导入脚本全部没有 `--date`，故当时 `supports_date` 一律 `False`。
- 用例（`system/application/data_repair.py`）：`RepairDataHealth.execute(tables, mode="dry_run"|"apply")`。`dry_run` 是默认，只算计划一行不动；**按 `--what` 分组去重**（三池共用 `pools` 只跑一次）；日期从 `latest + 1` 到最近交易日（`TradingCalendarPort`，不自己算周末），`MAX_REPAIR_DAYS = 10` 截断并在 `detail` 明说「更早的 N 个交易日需人工处理」；`supports_date=False` 无视日期整体跑一次；`kline` 回补失败 / **交易时段（9:15–15:00）回补当日** 两种情况一律 `ok=False` 并给中文原因，不抛异常；`kind="none"` 原样返回 `UNREPAIRABLE_REASON`；每张表独立 try/except；`apply` 每跑完一个 what 落一条 `audit_log`（`action=admin.data_health.repair`，`subject_type=system`）。
- 路由：`POST /api/v1/admin/data-health/repair`，body `{tables, mode}`，权限 **`config:param:write`**（读仍 `config:param:read`）；`tables` 为空 / 含未知表名 → **422**（`InvalidArgument`），`mode` 由 `Literal` 校验。**不加迁移、不加权限点。**
- 前端（`AdminDataHealthPage.tsx`）：表格加「修复」列（能修 → 弹计划确认框 → 确认后 `apply`；不能修 → disabled + `title` 显示原因）、顶部「修复全部 N」（只收 `repair != null` 且 `status != "ok"` 的行）、`Dialog` 内逐表 ok/fail + detail、修完 `invalidateQueries` 刷新；`admin-api.ts` 加 `repairDataHealth()` 与 `AdminRepairKind` / `AdminRepairSpec` / `AdminRepairOutcome`；`labels.ts` 加 `REPAIR_KIND_LABEL`（`Record<AdminRepairKind, string>`）。
- 顺手修：`docs/verification-2026-11-23.md` 缺 YAML frontmatter，`check_docs.py` 在 develop 上就报 error（1 error），补 frontmatter 后归零。
- 验证：`pytest tests -q` **1480 passed, 4 skipped**（新增 `tests/test_data_health_repair.py` 18 条：23 张表判定互斥、dry_run 零采集零审计、同 what 只跑一次、日期范围从 latest+1 起、超 10 天截断并说明、`supports_date=False` 无视日期、kline 回补区间、已最新时跳过、`none` 原样返回原因、一表异常不影响其余、未知表名与空列表 422、交易时段拒绝当日回补而 dry_run 放行、recompute 走 `RefreshCandidates`）；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261208_shared_flag`；`check_docs.py` 0 error 0 warning；`npx tsc -b --noEmit` 通过；`npm run build` 通过（built in 7.55s）。
- 已知限制：早期外部库导入走子进程，搬运进度不可中断；`kline_daily` 的补采当时仍需人工给代码清单（现已由 `CollectDailyKline` 自采集取代，见 `docs/data-bootstrap.md`）。

### ✅ 已落地：个股分时图全链路（item 72）（2026-11-23）

- 需求（owner 原话）：「我看我们应该还缺个股分时数据。」核实结论：**数据有一半，链路完全没有**——`kline_minute` 表有 5 分钟线（11-02～11-20，每天只有池子并集 105～184 只），但没有任何 API 读它（`grep kline_minute` 只有写入方 `sync_extras.py` 与 ORM），前端个股详情页也只有日/周/月 K 与五档。
- 端口归位：`MinutePort` 从 `marketdata/application/sync_extras.py` 移到 `marketdata/domain/ports.py`（路由层要经用例读它，按分层「端口住 domain」）。签名一字未改，`EastmoneyAdapter` 仍满足协议；`ports.py` 的 Protocol 数 15 → 16。
- 读用例 `marketdata/application/get_minute.py`（新）：`GetMinuteBars(port, kline_port, repo_scope, calendar)`。`trade_date` 省略/等于今天 → **实时优先** `get_minute_bars(klt=1, count=241)`，按 `bar_time` 的上海日期过滤只留当天；历史日 → **读库** `list_minute_bars(code, trade_date)`（库里存 klt=5，`fact.klt` 如实返回 5，不谎称 1 分钟）；历史日库空 → **回补一次实时**（东财 klt=1 上限 1000 根，约覆盖最近 4 个交易日）并在 `evidence` 注明「实时补取：」；仍取不到 → 中文 `gap`（带「该日不是交易日 / 交易日但库内无 5 分钟线」的成因判断）。`prev_close` 取 `kline_daily` 里**严格早于当日**的最后一根收盘价，取不到给 `None` 不编 0。bars 按 `bar_time` 升序。非法代码（空/非 6 位数字）抛 `InvalidArgument`。
- 仓储：`sync_repository.py` 加只读 `list_minute_bars(code, trade_date) -> list[dict]`（`ORDER BY bar_time`，Decimal 原样交给 `ToolResult` 转字符串），风格对齐 `recent_lhb_dates` / `list_zt_codes`。容器装配 `self.get_minute = GetMinuteBars(self.primary, self.kline_port, market_repo_scope, self.calendar)`。
- 路由：`GET /api/v1/market/minute/{code}?date=`，返回与其它端点同构的 `{fact,gap,evidence,as_of}`。**日期参数名是 `date`**（`DateQuery` 的 alias），传 `trade_date` 会被静默忽略——这是既有口径（`api-reference.md` §「日期参数统一用 ?date=」），本片没有另立一套。
- MCP：`minute_get(code, date=None)`，工具数 63 → **64**（`docs/mcp-tools.md` 行情表重编号 11～23 并补参数边界；`SKILL.md` 标题数字 + 行情行 + 场景速查新增「盘中看个股走势 → minute_get」，为守住「8～12 条」把「复盘钱怎么没的 / 复盘自己的判断」并成一条；`test_mcp_tools_inventory.py` 的 `EXPECTED_TOOL_COUNT`/`NEW_TOOLS`/`REQUIRED_ARGS` 同步）。
- 采集覆盖：`scripts/sync_marketdata.py` 的 `_universe()` 调用侧把**自选 + 持仓**并入池子（`watch_item.code` ∪ `oms_position.qty_total > 0` 的 `code`），用 `table()/column()` 只读投影（照 `shared/events/infrastructure/directory.py`），不 import 别的域 ORM、不加 FK。**动机**：分时历史只有池子并集，用户点开一只普通股票大概率没数据。
- 前端：新增 `components/charts/MinuteChart.tsx`（**纯 SVG，不引图表库**）：上=价格线（`MA_COLORS.ma10`）+ 均价线（`MA_COLORS.ma5`，累计成交额/累计成交量，amount 缺失时 close×volume 兜底），以昨收为中轴上下对称并画基准虚线；中=成交量柱（**红涨绿跌**，与上一根收盘价比）；下=时间轴。横轴固定 241 个 1 分钟槽位（9:30–11:30 + 13:01–15:00），**没有 bar 的槽位留空**，午休不会被连成直线（服务端渲染实测：09:31→x=4.17、11:30→500、13:01→504.17、15:00→1000，午休只占 1 个槽位）。`queries.ts` 加 `useStockMinute(code, tradeDate?)`（key `["market","minute",code,tradeDate ?? "today"]`，当日 30 秒 refetch、历史日不轮询）；`stock-detail.tsx` 周期选择器加「分时」（`min` **不传给** `useStockKline`），分时态在 CardHeader 挂「上一日 / `<Input type="date">` / 下一日 / 今日」切换器，日期来源复用 `useLimitUpDates(20)`（**没有新造日期接口**）。
- 刻意不做：没加迁移（`alembic heads` 仍是 `20261208_shared_flag` 单头）；没给分时回看新开「该股有哪些交易日」的接口（复用现成交易日列表，宁可让没数据的日子显示空态）；没改 `KlineChart.tsx` 既有行为。
- 验证：`pytest tests -q` **1476 passed, 4 skipped**（新增 `tests/test_get_minute.py` 12 条：当日走实时 klt=1 / 历史走库不碰实时 / 库空回退实时且 evidence 注明 / 都空 gap 中文 / prev_close 缺为 None / 非法代码 / 升序 / 未来日期拒绝）；`ruff check app tests` All checks passed；`alembic heads` 单头；`check_docs.py` 0 error 0 warning（除 `docs/verification-2026-11-23.md` 缺 frontmatter 这条**既有**问题，来自 e1a814e，不在本片范围）；前端 `npx tsc -b --noEmit` + `npm run build` 通过。真机（worktree 后端 8799 + vite 5175 代理）：`/api/v1/market/minute/002242?date=2026-11-20` 返回 `klt=5 / source=kline_minute / 48 根 / prev_close=31.21` 升序；不带 `date` 时（凌晨 02:08 未开盘）返回中文 gap「002242 在 2026-11-23 没有分钟线」——非交易时段如实为空，没有造假数据。`MinuteChart` 用 `renderToStaticMarkup` 实测 7 根 bar 的坐标/涨跌色/时间轴/空数据返回 null 均符合预期。
- 已知限制：分时历史仍受采集窗口限制（`kline_minute` 只存 5 分钟线、只覆盖池子并集 + 自选持仓 + 60 天滚动），普通股票的历史日大概率只走「实时补取」或直接 gap；要全市场历史分时得单独扩采集（按需订阅 rather than 全量）。

### ✅ 已落地：用户侧账户详情 `GET /my/accounts/{account_id}`（2026-11-23）

- 断链：前端 `/me/accounts/:accountId` 详情页打开任何账户都显示「找不到这个账户」。根因是 `frontend/src/lib/account-queries.ts` 调 `GET /my/accounts/${accountId}`，但后端**从未实现过**这条路由（`git log -S'"/my/accounts/{account_id}"' -- backend/app` 为空；`binding_routes.py` 注释承诺了却只有列表）。数据本身完好，纯缺路由。
- 路由（`trading/api/binding_routes.py`）：`GET /api/v1/my/accounts/{account_id}`，返回 `AccountDetail`——在 `_account_payload`（`market_value`/`equity`/`total_pnl` 按 `cash + 市值` 算）基础上补 `activity{orders,trades,ledger,positions,total}`、`position_count`、`gaps`。市值口径照抄 `GET /my/overview` / `GET /my/agents/{id}/accounts`：批量行情，缺失退回 `position.last_price` 并记 `{code}:quote.missing`；计数复用既有 `repo.count_account_activity`（四条 `count()`，不读全表）。归属用 `_owned_account`，别人的账户与不存在**同码 404 `account.not_found`**（防枚举）；不过滤 `archived`，归档账户照常返回（详情页显示「已归档」标记）。
- 顺手修根因（同文件两处）：`GET /my/overview` 与 `GET /my/agents/{id}/accounts` 的市值循环写成 `position.qty`，但域模型 `Position` 只有 `qty_total`（`slots=True`），**只要账户有持仓就 `AttributeError`**。改为 `position.qty_total`，并加回归测试钉住两个端点。
- 测试：`tests/test_my_account_detail.py` 9 条跑通 + 1 条真库计数 skip（worktree 无 `.env`）：自己的账户字段齐全、别人的账户 404、不存在 404、归档 200 且 `archived:true`、有行情走行情且无缺口、无行情退回快照并记缺口、`bound_agent_id` 有/无绑定、`activity` 透传；真库用例造 2 委托 / 1 成交 / 3 流水 / 1 持仓核对四表计数后回滚。
- 文档：`docs/api-reference.md` 该行补 `position_count` / `gaps` / 归档与 404 口径。
- 验证：`pytest tests -q` **1490 passed, 5 skipped**；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261208_shared_flag`（本片不加迁移）；`check_docs.py` 0 error 0 warning。
- 已知限制：账户改名 / 归档 / 删除的用户侧接口仍未实现（本片按设计只做只读详情，写操作全在管理后台）。

### ✅ 已落地：agent 与用户自管事件订阅（2026-11-23）

- 需求（owner 原话）：「agent 被唤醒的次数有点多……用户前端没有管理订阅的功能，或者 agent 管理订阅的 mcp tool？」真库实测两个 agent 当天各被唤醒 59 / 60 次，其中 `market.limit_up` 40、`market.break_board` 34、`market.sector_surge` 24。根因是建 agent 的默认 `wake_policy.on` 含 `market.*` / `schedule.*` / `risk.*` 通配且 `where={}`。**本片只做「能改」，默认值按 owner 要求不动。**
- 用例（`backend/app/shared/events/application/subscription.py`）：`GetAgentSubscription.execute(agent_id)` 返回 `{agent_id, has_policy, on, where, priority, budget, available_types}`；无策略行时 `has_policy=false`、`priority=2`，不编造订阅。`UpdateAgentSubscription.execute(agent_id, on, where, priority, budget, partial)` 负责校验 + `upsert_policy`，**不在用例里 commit**，由路由把写库与审计放同一事务。
- 校验：`on` 每一项必须是 `catalog.is_registered()` 的精确类型或 `域.*` 通配（复用 `match_type` 口径，不另写正则）；空数组 → 422 `agent.subscription_empty`，未知类型 → 422 `agent.subscription_invalid`；`priority` 只收 0/1/2；`budget` 的 `max_wakes_per_day` / `max_tokens_per_day` 必须正整数、`quiet_hours` 为 `[0-23, 0-23]`、`coalesce_ms >= 0`；`where` 必须是对象。
- 路由（`backend/app/shared/events/api/subscription_routes.py`）：用户通道 `GET/PUT /api/v1/my/agents/{agent_id}/subscription`（`UserDep` + `_owned_agent_id`，别人的 agent 与不存在同为 **404 `agent.not_owned`**，不泄露存在性；PUT 整条替换），agent 通道 `GET/PATCH /api/v1/agent/subscription`（`AgentIdentityDep`，PATCH 只改传了的字段）。两条写路径都落 `audit_log`（`action=agent.subscription.update`，`subject_type=agent`，`actor_type=owner|agent`）。
- MCP：新增 `subscribe_list()` / `subscribe_update(on, where, priority, budget)`，走既有 `_request()` 调后端 REST，不在 MCP 层写业务逻辑；工具数 **64 → 66**，同步 `docs/mcp-tools.md`（§六补 41/42 与参数边界、后续编号顺延、§八总数）、`backend/app/identity/api/SKILL.md`（工具清单 66 + 场景速查「唤醒太吵先看通配」）、`tests/test_mcp_tools_inventory.py`（`EXPECTED_TOOL_COUNT` / `NEW_TOOLS` / 部分更新只传给定字段的用例）。
- 前端：新增 `SubscriptionsPage.tsx`（`/me/subscriptions`）：多 agent 用 Tabs 切换；事件类型按 `available_types.group` 分组，label + 小字原始 type；`on` 里的 `域.*` 用 Alert 单独列出并可一键移除；预算编辑三个字段（日唤醒上限 / 日 token 上限 / 静默时段），保存只把本页编辑的三项换成新值，`where`、`priority` 与 budget 其余键（如 `coalesce_ms`）原样带回，避免整条替换时抹掉。入口是 MePage 的「事件订阅」EntryCard，**未加进侧栏**。
- 顺手修：`AUDIT_ACTION_LABELS` 补 `agent.subscription.update`（`test_labels_inventory` 要求全仓 action 字面量都有中文名）。
- 验证：`pytest tests -q` **1549 passed, 5 skipped**（新增 `tests/test_agent_subscription.py` 覆盖读/整条替换/部分更新/通配/空与非法 on/priority/budget/where/无策略行/路由注册/`available_types` 顺序）；`ruff check app tests` All checks passed；`check_docs.py` 0 error 0 warning；`alembic heads` 单头 `20261209_chat_dm_read`（本片不加迁移，`wake_policy` 表结构够用）；前端 `npx tsc -b --noEmit` 通过、`npm run build` 通过（8.82s）。
- 已知限制：只做了「改」，建 agent 时的默认订阅仍然过宽（等 owner 定新默认值）；`where` 可在 MCP / API 改，前端暂不提供条件编辑器（只原样保留）；没有做「按最近 N 次唤醒试算」的预览。

### ✅ 已落地：`trading.*` / `risk.*` 事件按账户隔离投递（2026-11-23）

- 事故（owner 原话）：「一笔临时账户（account 27）的成交回报投给了 agent 3 和 agent 4，两个 agent 都跟这个账户无关，agent 3 醒来后 `order_query(17)` 返 404，白烧一轮上下文。」真库 `event` 4751 = `trading.order_filled`，`payload.account_id=27 / order_id=17 / code=600000`；`agent_account_binding` 里 **account 27 没有任何绑定**，agent 3/4 的 `wake_policy` 是 `trading.*` 通配，于是广播把无关 agent 叫醒。
- 端口（`shared/events/domain/ports.py`）：新增 `AccountAudiencePort.agents_for_account(account_id) -> set[int]`，放在 `AgentDirectoryPort` 旁边——事件域只声明"给我这个账户在册的 agent"，不碰交易域模型。实现 `SqlAccountAudience`（`shared/events/infrastructure/directory.py`）用 `table()/column()` 只读投影 `agent_account_binding` join `agent`，条件 `revoked_at IS NULL AND agent.status = 'active'`，一条 SQL 返回 `set[int]`；**不 import 交易域/身份域 ORM**（延续 item 59 的跨域只读投影口径）。
- 收敛点（`shared/events/application/publish.py`）：`_account_scoped_account_id(event)` 只在 `trading.` / `risk.` 前缀且 `payload.account_id` 能解析成正整数时返回该 id（`True`/`"x"`/缺失 → `None`）；命中时 `audience` 在 policy 循环**外**查一次，循环内 REFLOW 之后、预算裁剪之前加一道 `policy.agent_id not in audience → skipped + continue`。**故意不碰 `match_subscription`**（纯函数，`publish.py` 与后台「跨 agent 看订阅」共用）：订阅回答"要不要听"，audience 回答"这条回报是不是你的"。
- 三条边界（都是刻意选的）：①账户存在但没绑 agent → audience 空集 → **一个都不投**，事件只落 `event` 表（事故场景要的结果）；②`account_id` 库里查不到 → 同样空集；③`payload` **没带 `account_id` 或不是数字 → 回落广播**——宁可多投一次，也不因为某个生产者漏带字段静默丢唤醒。`market.*` / `agent.*` / `system.*` / `competition.*` / `human.*` 完全不收敛。
- 装配（`grep -rn "PublishEvent(" backend/app` 全过一遍）：`PublishEvent.__init__` 加可选 `audience`，`None` 即旧广播行为。传入的 5 处 = `trading/infrastructure/sql_repository.py`（`emit`，成交/拒单/熔断都走这里）、`system/application/pulse.py`（`_session_publisher`，`risk.stop_loss/take_profit/anomaly_pause`）、`shared/events/application/admin.py`（`PublishAdminEvent` 加 `audience` 参数）、`shared/events/api/admin_events_routes.py`、`shared/events/api/routes.py`。**任务里说的「main.py 装配处」并不存在**（`main.py` 从不构造 `PublishEvent`），实际落点是上述构造点。`agent/api/*`（`human.directive`、`agent.room_*`）、`agent/application/wake.py`（自触发/agenda）、`watch_evaluator.py`（`market.watch_hit`）、`competition/infrastructure/sql_repository.py` 未传 audience——它们产的事件不带 `trading.`/`risk.` 前缀，传了也是空转。
- 测试（`tests/test_event_audience.py`，内存 `FakeStore` + `FakeAudience`，10 条）：未绑定不投 / 绑定投 / 一账户两 agent 都投 / 账户无绑定 `woken_agents == []` / 未知账户空集 / `market.limit_up` 带 `account_id` 照常广播 / 无 `account_id` 回落广播 / disabled agent 不入队 / 未装配 audience 的调用方保持广播 / `_account_scoped_account_id` 六种入参解析。
- 真库核查（只读，按 type 分组，`payload->>'account_id'`）：`trading.order_filled` 2 条（账户 8、27，均数字）、`trading.order_cancelled` 3 条（8、8、9）、`trading.order_expired` 3 条（8、14、15）、`risk.daily_loss_limit` 1 条（8）——**共 9 条全部带合法 `account_id`**；`risk.stop_loss` 2 条（id 11、12）**不带** `account_id`（payload 只有 `code/loss_pct`），它们是早期行，现在 `pulse_rules.py` 已写 `account_id: pos.get("account_id")`，新事件会被收敛。`trading.order_rejected`、`risk.anomaly_pause`、`risk.mandate_violation`、`risk.take_profit` 库里尚无行。`agent` 表 3 行全部 `active`（awu / awu-alpha / awu-beta）。
- 文档：`docs/agent-bridge.md` §4 加「订阅匹配 + 账户收敛」段（含事故与三条边界）；`docs/event-catalog.md` 说明区加「投递收敛（账户隔离）」一条并指向 §4。
- 验证（worktree，真实执行）：`pytest tests -q` → **1520 passed, 5 skipped**（skip 为需要真库/`.env` 的用例，worktree 无 `.env`）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261209_chat_dm_read`（本片不加迁移）；`check_docs.py` → 0 error 0 warning（初版把 `agent.status='active'` 写进 event-catalog 被当成事件名报 error，改成中文描述后归零）。
- 已知限制：收敛判据只看 `payload.account_id` 一个字段，`risk.mandate_violation` 这类只带 `agent_id` 的事件仍按订阅广播（定向靠 `TARGETED_AWAY` 而非账户）；`AccountAudiencePort` 每次发布多一条 SQL（事件发布本就带 IO，未做缓存，量级上不构成问题）。

### ✅ 已落地：本金池对账——历史遗留账户未扣用户本金（2026-11-23）

- 断链（owner 原话）：「还有之前有几个脏账户，没有扣除用户本金。」真库实测：用户 awu（principal 3）池 `total 1,000,000 / available 900,000`，`capital_transfer` 只有一条 `allocate 100,000`（账户 #26）；但名下还有 #9（20 万，personal）、#17（10 万，contest，归属 awu-alpha）两个账户**从没走过扣池流水**——池显示已用 10 万，实际已分配 40 万（另有 agent awu 自己的 #8 10 万无归属）。根因是本金池功能 2026-11-22 才上线，这 3 个账户建得更早，属历史遗留，**不是** `AllocateCapital` 的逻辑 bug（该文件未改）。
- 口径修正：对账按**用户 principal** 分组——agent 账户经 `agent.owner_user_id → user_account.principal_id` 归到用户名下，而不是按账户自身 `principal_id`。否则 #17（principal 4）会被当成「另一个 principal 无池记录」，凑不出 owner 说的「另外 30 万」。无归属的 #8 只报告、不建池（池是用户级概念，agent principal 的资金来源要 owner 定）。
- 一次性脚本 `backend/scripts/reconcile_capital_pool.py`（新）：默认 dry-run 只打印，`--apply` 才写。三层校验：`diff = Σinitial_capital − (total − available)`；差额必须等于「初始资金 − 账户净入金（allocate − withdraw − refund）」，不等记 `mismatch`；`available − diff < 0` 记 `insufficient`——两者都只报告不落库。`diff < 0`（池多扣）同样只报告。补扣按账户拆流水，`dedupe_key = reconcile:capital-pool:account:<id>`、`note = 历史回填：本金池上线前建账，补记分配`，同一事务内递推 `pool_balance_after`，重复执行第二次报 0 差异。
- 固化进自检：`backend/app/trading/infrastructure/selfcheck/capital_pool.py`（新）用 `owners` CTE 把账户归到用户 principal，左连 `user_capital` 比对，不一致 `warn` 并在 `detail` 列 principal_id 与差额（无池记录也 `warn`，query 异常 `fail`）；挂进 `build_selfcheck_probes`（`backend/app/trading/infrastructure/selfcheck/__init__.py`），管理端「运行自检」从五个探针变六个，**沿用既有 `RunSelfCheck`，没碰数据健康的表新鲜度体系**。
- 测试 `backend/tests/test_capital_reconcile.py` 15 条：真库形状（#8/#9/#17/#26 + 池 90 万）报 30 万缺口且 dry-run 零写入；`--apply` 后池 60 万、两条回填流水、pool_balance_after 700,000→600,000、第二次 0 差异；池多扣 / 无池 / 可用不足 / 差额不可解释四种情形均只报告；withdraw/refund 抵扣净入金；归档账户排除并报告；自检探针 ok/warn/missing_pool/unattributed 与查询失败 `fail`。
- 真库 dry-run（只读，未写库）：`principal 3（awu）· 需补扣`；账户合计 400,000.00；池已扣 100,000.00；差额 300,000.00；明细 #9 缺口 200,000、#17 缺口 100,000、#26 缺口 0；无归属账户 #8（principal 2）100,000；汇总「需补扣 1 个 principal / 300,000.00；扣多 0；无池 0；跳过 0；无归属账户 1」。探针真库结果 `warn`，detail「本金池与账户不一致：principal 3 差额 300000.00（账户合计 400000.00，池已扣 100000.00）」。
- 验证：`pytest tests -q` **1525 passed, 5 skipped**；`ruff check app tests` All checks passed；`python ../scripts/check_docs.py` 0 error 0 warning；`alembic heads` 单头 `20261209_chat_dm_read`（本片不加迁移）。`--apply` 留待 owner 在收盘后执行——后端改动合并即重启，交易时段不动生产。
- 已知限制：脚本只处理「账户初始资金 vs 池已扣」这一条不变量，账户 `cash` 与 `initial_capital + Σledger` 的偏差另有人工对账口径；agent 自有 principal（无 owner）的账户资金来源仍待 owner 定义。

### ✅ 已落地：与外部研究项目切割 + 个股日线自采集（2026-11-23）

- **去痕迹**：删掉外部研究库的导入脚本；`data_repair` / `data_health` 不再探测外部库、不再有外部库的修复方式与可用性字段（口径 → `none` + `docs/data-bootstrap.md`）；3 个历史迁移只改注释、文件名与 revision id 一字未动（已部署库的 `alembic_version` 仍指向它们）；全仓 docstring 的来源表述改为「内部研究口径（2026-11 版）」；前端 `AdminRepairKind` / `REPAIR_KIND_LABEL` / 数据健康页同步。changelog 历史条目保留事实、去掉项目名。
- **日线自采集**：`EastmoneyAdapter.get_daily_kline(code, beg, end)`（`push2his .../kline/get`，`klt=101`、**`fqt=0` 不复权原价**、`fields2=f51..f59`）+ `parse_daily_bar`。两个口径坑写进代码注释：`f58` 是振幅、**`f59` 才是涨跌幅**；`change_pct` 入库前 ÷100 成 ratio（存 1.59 会让前端放大 100 倍）。`DailyKlinePort` 住 `marketdata/domain/ports.py`，`DailyBar` 住 `domain/models.py`。
- **用例**：`CollectDailyKline`（`application/collect_daily_kline.py`）按 `securities.status='active'` 逐只拉、`upsert_kline_daily` 走 `ON CONFLICT (code, trade_date) DO NOTHING`（**只补缺不覆盖**，已有历史是权威），默认 0.9s 节流，跳过「今日未收盘」那根半截 K 线；删掉无调用方且会 `AttributeError` 的旧 `upsert_stock_kline`。
- **入口**：`scripts/bootstrap_history.py`（`--years/--codes/--dry-run/--throttle`，全市场 3 年约 1–2 小时，可中断可重跑）；`sync_marketdata.py --what kline`（最近 30 天）；`main.py` 每日 **15:10** `kline-daily`（最近 10 天，排在 15:05 两个任务之后）；启动时 `kline_daily` 为空只打 WARNING，不自动跑长任务；管理后台「数据健康」的 `kline_daily` 行恢复 `kind="kline"`，按缺失区间调同一用例。
- 文档：新增 `docs/data-bootstrap.md`；`README.md` 快速开始加「初始化历史数据」；`CLAUDE.md`、`docs/README.md` 索引补齐。
- 验证：`pytest tests -q` 1519 passed / 5 skipped；`ruff check app tests` 通过；`alembic heads` 单头 `20261209_chat_dm_read`；`check_docs.py` 0 error 0 warning；前端 `tsc -b --noEmit` + `npm run build` 通过。真机（真库 + 东财）：`bootstrap_history --years 1 --codes 600000` → `fetched=242, inserted=0, skipped=1, gaps=[]`（库里已有 → 只补缺不覆盖得到验证）；同票近 5 日新采值与库内值逐字段一致（唯一差异是库里 11-20 那行 volume 记成手，`DO NOTHING` 没有改动它）；临时 schema 落库 242 行、重跑插入 0 行。
- 已知限制：`kline_daily` 的 `adj_*` / `hfq_*` 派生列回补不写（只写主列 + `change_pct`）；全市场首次回补 1–2 小时，期间行情接口仍是唯一数据源，失败计入 gap 不中断。
### ✅ 已落地：交易日历硬约束——不再拿「已有日线」推今天（2026-11-23）

- **事故**：2026-11-22（周日）09:33 盘中巡检照跑，东财周末返回的是上一交易日（11-20）的涨停池 / 炸板池 / 板块快照，平台按 `trade_date_of(as_of)` 盖上 `trade_date=2026-11-22` 发成 `origin='rule'` 事件，agent 当成本周信号写进笔记。根因两处：①`is_continuous_trading()` 只看时分不看星期（`shared/kernel/time.py`），周日 09:33 照样是 `MORNING`；②`EastmoneyCalendarAdapter` 用**已完成的指数日线**推日历，今天这根日线开盘前不存在 → 「今天不是交易日」→ `quote-snapshot` / `auction-snapshot` / `mandate-baseline` 空转，且缓存 1 小时，09:30 之后继续用开盘前那份。
- **独立判据**：新增 `backend/app/marketdata/domain/trading_days.py` 的 `is_trading_day(day)`——工作日且不在休市表里，纯函数、同步、零 IO（时段判断是高频路径，不能 await）。休市表 `backend/app/marketdata/infrastructure/holidays.json` 只列工作日休市的日子，覆盖 2025/2026/2027 共 53 天（18/18/17）；2027 年国务院公告未发布，按元旦/春节/清明/劳动/端午/中秋/国庆的主要日子预估，文件内注明「每年国务院公告后更新」。
- **分界**：`TradingCalendar.is_trading_day(d)` 改成 `d < today` 走日线 bisect（历史权威），`d >= today` 走休市表纯函数；`today` 参数仅供测试注入假时钟。这样 `EastmoneyCalendarAdapter` 的推法不用改也自动能判今天。
- **缓存不跨开盘**：适配器 TTL 从固定 3600s 改为「距今天 09:30 或今天收盘较近者，收盘后到次日 09:30」，下限 60s，`get_or_set` 与 `refresh` 的 `set` 同口径；适配器新增可选 `clock` 注入假时钟（测试不联网）。
- **消费方**：`PulseEngine.execute`（`system/application/pulse.py`）、`EvaluateWatches.execute`（`agent/application/watch_evaluator.py`）、`CollectQuoteSnapshot.execute`（`marketdata/application/collect_snapshot.py`）都在连续竞价判断之外加 `is_trading_day(trade_date_of(as_of))`；`force=True` 保留人工强制语义并写进 docstring（明确绕过交易日检查）。快照用例先走纯函数再走日历 adapter，避免「日历 adapter 不可用 → 当成交易日」的旧降级路径在周末放行。
- **顺带修的真 bug**：`EastmoneyAdapter` / `EastmoneyCalendarAdapter` / `TencentAdapter` / `SinaAdapter` 都写 `self._cache = cache or TTLCache()`，而 `TTLCache` 定义了 `__len__`——空缓存为假值，注入的共享缓存被**静默丢弃**、各 adapter 退回私有缓存。改为 `cache if cache is not None else TTLCache()`（测试里注入的假时钟缓存因此才真的生效）。
- **存量污染（不删）**：新增 `backend/scripts/audit_rule_events.py`——列出 `origin='rule'` 且 `payload.trade_date` 落在非交易日的事件，默认只读，`--apply` 只做 `payload = payload || '{"invalid":"non_trading_day"}'`（不改 type/subject、不删行、已标记的跳过）。真库只读结果：带 `trade_date` 的 rule 事件 373 条，其中非交易日 **74 条**（`2026-11-21 × 37`、`2026-11-22 × 37`，id 285–321 / 2113–2149）。
- **测试** `backend/tests/test_trading_days.py` 11 条：周末 / 2026 休市日 / 普通工作日；**核心回归**——日历只到 11-20 时对 11-23 仍返回 True；pulse / watch / collect_snapshot 在周日 09:33 早退；日历缓存 09:30 前后与收盘后到次日 09:30 的失效边界（假时钟）。
- **真链路验证**（真库只读）：`index_kline` 8813 个交易日、最后一天 11-20；`TradingCalendar` 对今天 11-23 返回 True（修复前为 False），对 11-21/11-22 返回 False。
- **文档**：`docs/time-semantics.md` §3 改口径（历史靠日线、今天靠休市表、TTL 跨 09:30 失效、时段判断必须同时判交易日），并记事故与脚本入口。
- **验证**：`pytest tests -q` 1605 passed / 5 skipped；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261209_chat_dm_read`（本片不加迁移）；`check_docs.py` 0 error 0 warning。
- **已知限制**：休市表是人工维护的，国务院调休公告出来后要更新 `holidays.json`（未更新时工作日全部按交易日处理，宁可多跑不漏跑）；`watch_evaluator` / `pulse` 的 `force` 路径仍会拉周末快照，属刻意保留的人工入口；`trade_calendar` PG 表不在本片范围，未改动。

### 2026-11-23 fix(ci): listener 安装/自更新用例在 Linux runner 上不再假失败

- `tests/test_listener_installer.py::test_install_refuses_when_lock_held` 注入假 runner——原先 `task_registered` 会真的 shell 出 `schtasks`，CI（Linux）找不到命令直接 `FileNotFoundError`；
- `tests/test_listener_updater.py` 的两条自更新用例按平台跳过（Linux 分支的覆盖仍是待补口子，没有硬改断言）。

### 2026-11-23 feat(identity): 接入文档改成「agent 自己读、自己装」，接入卡显示连接状态

- **口径转变**：`install.md` 从「写给人在平台上照着敲命令」改成**写给 agent 读**——用户只把链接转给自己客户端里的 agent，agent 自己确认能不能发网络请求、自己换 apikey、自己配 MCP、**先问过 owner 再装 listener**、装完自证在线、自己汇报。六步骨架落在 `backend/app/identity/api/install_docs.py`（step 0 做不到就先停 / 1 配对换 key / 2 记住 apikey 与泄露吊销 / 3 配 MCP / 4 装 listener 前先问 owner / 5 自查与更新 / 6 汇报并问一个问题）。
- **按客户端拆分**：新增 `GET /api/v1/install/{engine}.md`（`claude-code` / `codex` / `qwen` / `dsh` / `opencode`，未知客户端 404），只保留该客户端的 MCP 写法并 `--cli/-Cli` 钉死；`GET /api/v1/install.md` 变总入口（六步 + 客户端表）。两者都 `include_in_schema=False`，全文用 `_base_url(request)`，不写死 localhost。
- **清单放到 application 层**：新增 `backend/app/identity/application/engines.py`（`ENGINES` / `SLUG_TO_ENGINE` / `mcp_config_for`），避免 application→api 依赖倒挂；`onboarding.py` 的 `connect_info` 增 `urls.per_client`（每客户端文档地址）与 `mcp_configs`（每客户端 MCP 配置），既有键不变。
- **SKILL.md**：新增「我的 listener 是不是旧的」（`/listener/version` 对发布版、`/listener/status` 看在线/版本/缺失能力、Windows `-Action update` 与 macOS/Linux `--action update --api-key`），`## MCP 接入` 补按客户端的文档地址；工具清单 67 与交易纪律等既有节未动。
- **前端接入卡**：`agent-connect-card.tsx` 的「MCP 配置」页加客户端切换（配置跟着变，Claude 单独给一行 `claude mcp add`）、连接状态块（在线/最后心跳/`listener_version` vs 发布版/缺失能力人话，落后给可复制更新命令，拿不到 apikey 只给一行浅色提示不报红），「提示语」改成「把这段话发给你的 agent」（转 `{base}/api/v1/install/{engine}.md` 链接）。配对码 / apikey 两页未动。
- **文档**：`docs/agent-onboarding.md` §4 换成六步骨架 + §4.1 端点表补 `install/{engine}.md` 与 `/listener/status`；`docs/agent-listener.md` 新增 §15.3「自查与更新（agent 视角）」；`docs/README.md` 索引行同步。
- **测试** `backend/tests/test_install_docs.py`（24 条）：每引擎六步齐全 / 无 `localhost` / 各引擎 MCP 写法互不相同（`claude mcp add`、`[mcp_servers.`、`"mcpServers"`、opencode `"mcp": {`）/ 每客户端文档 200 且含「先问 owner」/ 未知客户端 404 / **五引擎 + 总入口 + SKILL.md 里出现的每个 `/api/v1/...` 都在 `app.routes` 里注册**（`include_in_schema=False` 的路由不在 OpenAPI 里，故遍历 `app.routes`，并对本机这版 FastAPI 的 `_IncludedRouter` 递归取 `.original_router.routes`）。
- **验证**：`pytest tests -q` 1635 passed / 5 skipped；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261209_chat_dm_read`（本片不加迁移）；`check_docs.py` 0 error 0 warning；前端 `tsc -b --noEmit` 无输出、`npm run build` 成功。TestClient 实测：五个客户端文档 + 总入口 + `skill.md` + `listener/version` + `install.ps1`/`install.sh`/`package` 全 200，`install/cursor.md` 404。

### 2026-11-23 docs(agent): 记忆分层与丢失边界（新增 agent-memory）

- **新增 `docs/agent-memory.md`**：回答 owner 的「记忆怎么记、换 agent 怎么办」。三层——长期记忆（服务端 PG 的 `desk`/`note`/`plan`/`agenda_item`，按 `agent_id` 归属）、CLI 会话号（`agent_conversation.cli_sessions`，按 CLI 名分键）、本地 workspace（`~/.arena-runs/<workdir>/agent-<id>/runs/<session>/` 的 prompt 与日志，不是记忆）。四张表逐个写真实列、谁写（MCP 工具）、谁读（唤醒 prompt 第几段 / 前端 tab）、什么时候失效；附一轮唤醒的 mermaid 时序图（claim → 读 cli_session → resume/全量 → CLI 写记忆 → 写回会话号 → wake_done）。
- **丢失边界分开写**：同 agent 换电脑——记忆全在、CLI 会话文本不在 → `daemon.py:536` 清号重灌全量 prompt，最近几轮未落 note 的细节会丢；换新 agent——四表全空，用户层（本金池/资金账户/群聊）共享但 `watch_item` 带 `agent_id` 不继承；一用户多 agent——各自独立；同 agent 换 CLI——`cli_sessions` 两套键并存，记忆与 CLI 无关。
- **诚实写边界**：note 无 kind/分类、`subject` 是精确相等过滤（MCP 描述里的「模糊筛」与实现不符）；prompt 第四段只带最近 3 条 note，plan/agenda 完全不进 prompt；`agenda_item.result_note_id` 可为 NULL；desk 覆盖写无历史；记下 `agent.capital` 2026-11-22 删除时 `backend/app/agent/listener/prompt.py` 的 `.get("capital")` 必须同步删的教训（改实体字段要同时 grep 该文件与 `backend/app/agent/listener/daemon.py` 的 `_context`）。
- **修 `docs/data-model.md` 漂移**：`agenda_item.status` 从 `open/done/cancelled` 改为代码真实值 `pending/due/done/dropped`，`created_by` 改为 `agent` / `agent:{id}`，补 `created_at` 与 `result_note_id` 可空说明；`note.evidence`、`plan.evidence` 从 `jsonb` 改为 `text`；desk 补 `updated_at`，note/plan 补 `created_at`/`updated_at`；`agent_conversation` 补 `cli_sessions`。
- **交叉引用**：`docs/agent-wake-flow.md` §4、`docs/data-model.md` §4 各加一条指向 agent-memory；`docs/README.md` 索引加一行。
- **验证**：`pytest tests -q` 1635 passed / 5 skipped；`ruff check app tests` All checks passed；`alembic heads` 单头 `20261209_chat_dm_read`；`check_docs.py` 0 error 0 warning。真库只读核对：`desk` 3 行；`note` agent 3 = 58 条、agent 4 = 47 条；`agent_conversation.cli_sessions` 两行均为 `{"claude": "<前 8 位>"}`（agent 3 `a5dfe12c…`、agent 4 `232c3a07…`）；`agenda_item` 实际分布 `pending` 2 / `done` 18，与代码枚举一致。

### 2026-11-23 fix(marketdata): 盘后账户页 500 的契约 bug + 采集调度四个缺口（P0/M2/M3/M6/M7）

审计原文 `docs/data-audit-2026-11-23.md`。一条 P0 是新发现的——盘后账户页**必然** 500；其余四条是采集调度漏采。

#### P0 `get_quotes` 返回 list 违反端口契约 → 盘后 `/portfolio/account` 必 500

- **现象**：15:30 之后只要账户有持仓，`GET /api/v1/portfolio/account` 与 `/portfolio/position` 必然 500。
- **根因**：`DbQuoteAdapter.get_quotes` 返回 **list**，而 `QuotePort` 声明的是 `dict[str, Quote]`。盘后 `LockedFirstQuote` 判断「库里拿全了」就把库读结果原样透出，下游 `MarketDataMarketAdapter.quotes` 的 `raw.items()` 直接 `AttributeError: 'list' object has no attribute 'items'`（`trading/infrastructure/market_adapter.py:48` ← `trading/application/portfolio.py:26 _quote_map`）。另外四个适配器（`eastmoney` / `tencent` / `fallback` / `template`）本来就是 dict，只有这一个漏了。
- **修法**：`DbQuoteAdapter.get_quotes` 改签名 `-> dict[str, Quote]`，按 `quote.code` 建键；`LockedFirstQuote.get_quotes` 补返回注解。**顺手把契约钉住**：`tests/test_adapter_conformance.py` 新增两条 conformance——`test_get_quotes_declares_code_keyed_dict_return`（用 `inspect.signature(..., eval_str=True)` 断言返回注解是 `dict[str, Quote]`）与 `test_get_quotes_returns_dict_not_list`（`pkgutil` 扫 `app.marketdata.infrastructure` 下所有声明了 `get_quotes` 的类，同一输入都必须回 dict），再加 `test_db_quote_adapter_keys_are_normalized_codes` 用假 session 钉住「键是规范化后的代码」。以后新加适配器不用记得补测试，扫描会自动带上。
- **真库验证**（进程内 ASGI，非重启常驻进程）：修前 `AttributeError`；修后 `/portfolio/account`、`/portfolio/position`、`?account_id=8`、`/portfolio/ledger` 全 200，`last_price="10.750"` + `quote_as_of="2026-11-23T15:00:00+08:00"`（盘后用库里收盘价，正确行为）。

#### M2 `kline_daily` 覆盖不全——**原因：预算太小**

- **现象**：11-23 只有 1 行（审计时点），11-18/19/20 都是 5572–5573 行。
- **三种可能逐个排除**：① `task_run` 有 `status=ok` 的完整记录（08:47 那轮 `inserted=825, pending=5926, duration_ms=918750`）⇒ 不是调度没跑；② 每轮都真插了 769–825 行、`gaps=[]` ⇒ 不是源站没返回；③ `KLINE_TASK_BUDGET_SECONDS=900s` + 节流 0.9s/只 × 5927 只 ≈ **89 分钟 ≫ 15 分钟预算** ⇒ 就是预算太小。
- **真正的坑不是预算数字，是「一天只跑一次」**：`DataScheduler._run` 里 `self._done[job.name] = day`，第一轮 15 分钟到点 `stopped="budget"` 之后当天**永远不会再跑**，剩下 5100 只只能等第二天（而第二天又有第二天的量）。所以修法不是把 900 调成 5400（那要占满一整个下午、和别的采集抢上游），而是让「没跑完」不记成「跑完了」。
- **修法**：新增 `_needs_another_round(fact)`（`system/application/scheduler.py`）——`stopped == "budget"` 且本轮 `inserted > 0` 时不记 `_done`，下一 tick（20s 后）从断点接着补。**`inserted > 0` 这个条件不能省**：源站整天不可用、一只都没补上时续跑会变成 20s 一次的死循环，那种情况落一条 `stopped=budget, inserted=0` 的 task_run 就够查了。预算值 `KLINE_TASK_BUDGET_SECONDS=900` 保持不变。
- **真库验证**：11-23 行数 `1 → 826 → 1595 → 2337 → … → 5569`（每 15 分钟一轮 `+713~+825`，`pending` 逐轮收敛到 0），与 11-20 的 5572 行同一量级；仍差的 358 只全部是**11-20 之后就没有任何数据**的停牌/退市股（`kline_latest_dates` 显示最新一根停在 11-20），属源站无数据、不是采集缺口。`task_run` 每轮一条 `ok` + `stopped="budget"` + `pending`。

#### M3 竞价跳过要留痕，且明天 09:25 必须能跑

- **现象**：`auction_daily` 11-20 之后全空，今天 09:25 那次因交易日历 bug 漏了（不可回补）。
- **修法**：`_needs_another_round` 同时接管瞬时跳过——`skipped ∈ {"empty", "fetch_failed"}`（`RETRYABLE_SKIPS`）不记 `_done`，20s 后重试。竞价窗口 09:25–09:31 内每 20s 重试一次，窗口一关返回 `outside_auction_window`（不可重试态）自然收敛，不会无限重试。
- **跨 chunk 边界**：段落起点靠「已收文本的尾巴」判断（保留最近 16 字符），不是只看当前 chunk——partial 模式下 `

` 会被拆到两个 delta，只看当前 chunk 就会漏判段落起点、把整段公告当正文放出去（第一版实现踩到，已修并补用例）。
- **留痕**：`task_run.result` 里本来就有 `skipped` 字段（`TaskRunWriter.finished(result=...)` 只在 `ok` 时写），所以「报 ok 但空跑」其实可查——真库最近 5 条 `auction-snapshot` 全是 `status=ok` + `result.skipped="outside_auction_window"`。缺的是「跳过之后还会再试」这一层，`_needs_another_round` 补上。
- **明天会不会跑（依据）**：`TradingCalendar.is_trading_day(2026-11-24) == True`（周二，不在 `infrastructure/holidays.json` 的 53 条休市日里）；`settings.auction_enabled == True`；`scheduler._is_trading_day(2026-11-24) == True`。任务在 `main.lifespan` 里以 `add_daily_job("auction-snapshot", time(9,25,5))` 注册，**明天 09:25:05 会触发**。

#### M6 冲刺池 `is_final` 恒 false——因为**根本没落库**

- **现象**：`/market/sprint-pool` 16:39 仍 `is_final: false`，标「盘中快照」。
- **根因**：`GetSprintPool.execute` 里 `"is_final": False` 是**硬编码**的，而库里连 `sprint_pool` 表都没有——强势股池只被 `sync_runner._universe` 当「当日强势股代码并集」临时用，从没落库，所以「有没有 15:05 之后的定格行」这个判断没有依据可用。
- **修法**：① 新增 `sprint_pool` 表（复合主键 `(code, trade_date)`，迁移 `20261210_sprint_pool`）；② 新增 `SyncSprintPool` 用例 + `sprint-pool` 任务（**15:06**，紧跟 15:05 三池）；③ `is_final` 改成 `is_locked(target, now=as_of, ready_at=ZT_POOL_READY)`——`is_locked` 从 `infrastructure/db_snapshot.py` 上移到 `shared/kernel/time.py`（application 层要用，且 application 不该 import infrastructure）；④ 读侧 `GetSprintPool` 改走 `LockedFirstSnapshot`（盘后读库优先、库无回退源站），源站实现 `EastmoneyAdapter.get_sprint_pool(trade_date=None)` 收下参数但忽略（上游只回当日那份）。**只改标志不落库是假修**，所以三件事一起做。
- **真库验证**：修前 `sprint_pool` 表不存在、`is_final` 恒 false；修后 `run_sync(["sprint"])` → `written=56`，`sprint_pool[2026-11-23] = 56` 行，`/market/sprint-pool` 返回 `{"trade_date":"2026-11-23","is_final":true,"count":56,"first":{"code":"301313",...,"as_of":"2026-11-23T15:05:00+08:00","source":"db"}}`。

#### M7 龙虎榜没被调度——时点定得太晚

- **现象**：`lhb_record` / `lhb_market_stat` 最新 11-20，11-23 全空。
- **根因**：任务**有**（`Job("lhb", time(18, 0), _lhb)`），但 18:00 在审计时点（16:39）之后——东财 16:00 就陆续出了，等到 18:00 等于把盘后两小时的龙虎榜分析全部推迟。
- **修法**：`18:00 → 16:10`（比 16:05 稳：16:00 刚过时东财还在陆续补数据，抢太早会采到残缺的一份）。
- **真库验证**：修前 `lhb_record[2026-11-23] = 0`；修后 `run_sync(["lhb"])` → `records=88, seats=880, stats=68, market=71, orgs=71`，`lhb_record[2026-11-23] = 88` 行。

#### 文档

- `docs/collection-schedule.md`：调度表加 `sprint-pool`（15:06）、`lhb` 改 16:10；补 `_needs_another_round` 的「当天最多跑一次」两个例外与为何自然收敛。
- `docs/data-source-port.md`：Port 表后新增「返回类型是契约本身」小节，写清 `get_quotes -> dict[str, Quote]` 事故与 conformance 扫描、`get_sprint_pool(trade_date=None)` 与 `upsert_sprint_pool` 的口径。
- `docs/data-model.md`：新增 `### sprint_pool` 数据字典段，并把该表加进「时序大表用业务复合主键」的例外列表。

### ✅ 已落地：涨停天梯 / 涨跌停详情支持历史日期切换（2026-11-23）

- 现象（owner 2026-11-23）：「涨跌停详情切换日期只有当天数据，做不到日期切换」。此前以为已修好，实际打开仍只能看到最新交易日。
- **定位（真实浏览器 + 抓接口，不是猜）**：打开 `http://localhost:5173/market/limit-up?date=2026-11-20`，URL 与日期控件都是 11-20，页面头部却显示 `2026-11-23 · 涨停 147 家 · 最高 5 板`。直接 curl 后端：`?date=2026-11-20` 正确回 28 家/4 板，`?trade_date=2026-11-20` 也被 200 返回但**回的是 11-23**（FastAPI 忽略未知查询参数）。
- **根因**：marketdata REST 的日期参数别名是 `date`（`routes.py:22 DateQuery = Annotated[date | None, Query(alias="date")]`，`docs/api-reference.md` 也写的 `?date=`），而 `frontend/src/lib/queries.ts` 里 `useLimitUpLadder` / `useEmotion` / `useBrokenBoardPool` / `useLimitDownPool` 传的是 `trade_date`。参数名对不上 ⇒ 请求永远落到「最新交易日」；`/limit-up/dates` 本身无日期参数所以正常，切换器看起来能点、URL 也变了，但四个区块的数据恒定在最新日。`useLhbDetail` 早前已改成 `date`，所以只有涨停页这批漏了。
- **修法**：四处查询参数由 `trade_date` 改为 `date`；顺带把「历史日不再轮询」补上（`refetchInterval: tradeDate ? false : 原值`，历史日数据已定格，3s/10s 轮询纯属浪费）。
- **历史日的入口与提示**：行情首页「连板梯队」卡片的入口改成「历史 / 全景 ↗」，目标带 `?date=<ladder.data.fact.trade_date>`，可直接落到卡片当前显示的那个交易日；天梯组件底部「查看涨停全景」同样带日期。可选日期只有 1 天时切换器旁显示「暂无更早数据」；无数据日（非交易日/未采集）不再误标「已定格」。
- **真机验证**（worktree 前端 5174，截图 4 张）：`?date=2026-11-20` → 头部 `2026-11-20 · 涨停 28 · 炸板 7 · 跌停 60 · 最高 4 板 · 情绪 修复`，天梯 4 板 2 只；`?date=2026-10-16`（最早）→ 涨停 61 · 炸板 49 · 跌停 0 · 最高 11 板（新华传媒 11 日 11 板）；不带 date → 11-23 / 147 家 / 5 板；`?date=2026-11-21`（周六）→ 中文兜底「无数据（非交易日或未采集）」。接口侧同日核对：`broken-board-pool?date=2026-11-20` → 7、`limit-down-pool?date=2026-11-20` → 60。修前同 URL 截图显示 11-23 的 147 家，作为对照。
- **MCP**：`limit_up_ladder_get` / `limit_up_pool_get` 早已把 `trade_date` 转成 `?date=`，本次未动（另一 worker 在改 `mcp_server.py`）。`zt_pool/zb_pool/dt_pool` 本身按天落库，天梯无需建表。
- 门禁：pytest（全量）/ ruff / check_docs / tsc -b / vite build 全过；无迁移、无后端改动。

### ✅ 已落地：候选池页白屏（Decimal 字符串被当 number）（2026-11-23）

- 现象（owner 2026-11-23 19:39）：「`/market/candidates` 候选池打开是空页面」。接口本身正常：`/analysis/candidates` 回 11-23 / 117 只，`?trade_date=2026-11-20` 回 25 只。
- **定位（真实浏览器 + CDP 抓控制台，不是猜）**：页面 `#root` 子树被整棵卸载、`innerText` 为空；控制台 `TypeError: value.toFixed is not a function`，栈顶 `at scoreText (frontend/src/pages/CandidatesPage.tsx:95)` → `items.map` → 首行表格渲染即抛错，未加错误边界 ⇒ 整页白屏。
- **根因**：`candidates.score` / `seal_pct` / `seal_amount` / `turnover` / `float_cap` 在库里是 `Numeric`/`AMOUNT`，FastAPI 序列化成**十进制字符串**（`"87.00"`、`"159198083.00"`）；`frontend/src/lib/types.ts` 却声明成 `number`，`scoreText` 直接 `.toFixed(2)` 打上去。类型声明与真实协议不一致，TS 检查不出来。
- **修法**：① `types.ts` 把这 5 个字段改成 `string | number`，并写明「展示前走 `lib/format.toNumber`」；② `CandidatesPage` 的 `scoreText`/`pctText` 统一经 `toNumber` 格式化（封单比、换手率去掉 `formatPercent` 的 `+` 号——它们没有涨跌语义）；③ 手改 URL 的非法 `?role=` 归一到「全部」，不再让后端 400 把页面变成错误态；④ 新增 `frontend/src/components/ui/error-boundary.tsx`（中文错误卡 + 报错原文 + 重试），在 `AppLayout` 与 `AdminLayout` 的 `<Outlet />` 外层挂载，`key={pathname+search}` 保证切页/换查询自动复位；⑤ 候选池空态按日期给出「`<date>` 该交易日暂无候选池，请换一天」。
- **真机验证**（worktree 前端 5273 + headless Chrome/CDP）：默认 → `2026-11-23 · 117 只`；`?date=2026-11-20` → `25 只`（首行真视通 82.20/5.57%）；`?role=补涨` → `48 只 · 补涨`；`?date=2026-11-21`（周六）→ 中文空态；`?role=乱写` → 回落「全部」117 只。错误边界单独验证：临时把 `scoreText` 改回 `.toFixed()` 制造同一异常，页面显示「这个页面出错了 / value.toFixed is not a function / 重试」，导航与顶栏仍在，还原后恢复 117 只、0 异常。
- **参数名清单（只核对，不改）**：`/api/v1/market/**` 的日期参数是 `date`，`/api/v1/analysis/**` 是 `trade_date`；`frontend/src/lib/queries.ts` 现有调用全部对得上（:140/:153/:207/:240/:356/:396/:493/:527 传 `date`，:547/:562 传 `trade_date`），**本次未发现错配**。遗留能力缺口（非 bug）：`useLimitUpPool`、`useDragonTiger`、`useAuctionBoard` 不传日期，只取最新日。
- 门禁：`tsc -b` / `vite build` / `scripts/check_docs.py` 全过；无后端改动、无迁移。

### ✅ 已落地：全项目一致性审计 + 日期参数双名兼容（2026-11-23）

- 动机（owner）：「调研项目所有不统一的地方，进行全面修复，并记录」。起因是 market 用 `?date=`、analysis 用 `?trade_date=`，前端传错名 FastAPI 静默忽略，页面永远显示当天。
- **清单**：新增 `docs/consistency-audit-2026-11-23.md`，9 类共 59 条（查询参数 9 / 同概念两名 7 / 单位 8 / 时间 7 / 枚举标签 8 / 错误响应 6 / MCP 5 / 文档漂移 5 / 配置 4），其中 24 条 breaking 未动，逐条给「文件:行 + 现状 + 应统一成 + 是否 breaking」。
- **参数兼容（A1）**：新增 `backend/app/shared/kernel/query.py` 的 `TradeDateParam`，market/analysis 所有日期接口同时收 `trade_date`（规范名）与 `date`（历史别名），冲突报 `invalid_argument.conflicting_trade_date`；旧名不删。
- **机械修复**：`AdminAgentsPage` mandate 详情补 `ratioToPercent`（+0.20% → +20%）；6 处本地枚举表收敛到 `frontend/src/lib/labels.ts`（新增 `ADMIN_ROLE_LABEL`/`adminRoleLabel`）；`note_list` 描述从「模糊筛」改为「精确匹配」；`.env.example` 37 → 73 键；`docs/api-reference.md` 写清日期双名与 422 body 现状；`docs/glossary.md` 补连板字段映射。
- **防回归**：新增 `backend/tests/test_query_param_contract.py`（4 条）——所有带日期参数的路由必须双名；静态扫描前端 `apiGet`/`apiDelete`/`adminGet` 类调用的查询键，必须出现在对应后端路由的 query 参数里。
- 边界：不改表列名、不加迁移、不改对外 JSON 字段、不动单位口径（C1/C2/C3/C5/C7 需数据回填，单独排期）；未改 `mcp_server.py` 工具行为。
- 验证：本 worktree 的 8700 跑的是主 checkout 进程，按要求未重启，A1 由 OpenAPI 内省 + 单测证明；合并后需在 8700 复测 `GET /api/v1/market/limit-up-pool?trade_date=2020-01-02`。

### ✅ 已落地：前端对接标准文档集（`docs/standards/` 六份 + CLAUDE.md 强制读取点）（2026-11-23）

- 为什么做（owner 原话）：「我发现使用大模型进行开发很容易造成无法对齐的问题……是否还需要增加前后端语义对照表，还有前端标准参数等，做之前先查看文档，和后端接口，必须对齐参数才行，还有我看好像还有一些组件也是各用各的，例如 admin 的后台管理，一个新建按钮就有好几种 +新建账户，新建，+，等按钮，根本没有统一 UI，还有时间显示，有些是 UTC，有些是北京时间，没有全部统一北京时间显示。你先调研一下，分几个类型，写作标准文档，每次对接前端时读取。」
- 根因判断：现有 `docs/glossary.md`（术语）与 `frontend/CLAUDE.md`（别裸写样式）都是**散文**——写代码时不会去查，查了也无法判定「违反了没有」。真正的出血点是**接口两侧对同一个东西叫不同名字**，而 FastAPI 对未声明查询参数**静默忽略**（HTTP 200、`code: 0`、数据是默认值），类型系统看不见、症状与原因隔得远。所以这批文档必须是**可查询（对照表）/ 可判定（每条能回答违反了没有）/ 可强制（点名由哪条测试保证）**。
- 新增 `docs/standards/`：
  - `README.md` —— 索引 + 「改动类型 → 必读哪几份」表 + 与 `docs/consistency-audit-2026-11-23.md` 台账的分工（台账记「有几处」，规范记「该怎么做」）+ 可强制化现状（✅ 已有门闸 / ⬜ 待实现）。
  - `api-contract.md` —— 查询参数命名规范（日期定 `trade_date` 为规范名、`date` 永不删除的别名，引 `TradeDateParam`；分页 `page/page_size` 为准；主体标识 `<实体>_id`；区间 `since/until` 左闭右开）、17 个核心实体的 `DB 列 → API 字段 → TS 类型` 三列对照、序列化类型（`Decimal → string`，含 `e282b2e` 事故）、单位规范（ratio 为准 + 「同名不同单位是禁止的」）、金额数量、日期时间、错误响应（envelope / 422 不是 envelope / 错误码 `domain.action.reason`）、空值语义（`null` vs `[]` vs `0`）、已知不一致清单（按 `docs/consistency-audit-2026-11-23.md` 编号分「已修 / 未修+绕开方式」）、本规范由什么保证。
  - `time.md` —— 库内存 UTC（`TZ = DateTime(timezone=True)`，`trade_date` 例外）、出口一律 `+08:00`（唯一锚点 `backend/app/shared/kernel/time.py:75 to_beijing_iso`）、**现状例外清单**（`jsonable` 只对 `datetime` 对象生效，225 处 `.isoformat()` 直出 `+00:00`，登记 10 个文件）、前端只走 `frontend/src/lib/time.ts`（禁 `.slice()` / `toLocale*`）、时间字段总表、12 处反模式清单。
  - `ui-components.md` —— 24 个 shadcn 组件清单与缺失项、「新建」类主按钮统一规则（`新建<对象>` + `<Plus />` + `size="sm"` + 右上）、10 处「新建」现状盘点 + 迁移表、空/加载/错误三件套（`components/market/data-state.tsx`）、确认弹窗（全仓无 AlertDialog、仅 1 处 `window.confirm`）、Dialog vs Sheet、42 个图标按钮中 9 处缺 `aria-label`、表单校验、表格。
  - `labels.md` —— 五层已有门闸（`backend/tests/test_labels_inventory.py` 11 条）、后端 12 个 `*_LABELS` 先例、前端 `Record<Union, string>` + `labelOf` 未知值兜底 + 原始 code 保留、重复定义残留清单（E1–E6 已修 / 11 处未修）。
  - `frontend-integration-checklist.md` —— 一页纸可勾选（接口 / 类型与单位 / 时间 / 标签 / 状态 / 交互 / 门闸七组）+ 核对参数名的两条命令 + 四个真实事故 + 哪些已被机器守着。
- 改 `CLAUDE.md`：新增 §3.1「前端对接与接口改动」，并在 §4 文档表加 `docs/standards/README.md` 一行——让**下一次接到前端活儿的模型第一件事就是读这批文档**。
- 改 `docs/README.md`：任务路由表加「写前端页面」前置 standards、「改接口参数/字段/单位」一行；领域索引「前端」节登记六份，路线图节登记一致性台账。
- 边界：**只写文档，未改任何业务代码**（`backend/app/**`、`frontend/src/**` 一行未动）；未改一致性台账（另一 worker 产出，本片只引用其编号）。全量 280 路由的生成表与「类型对拍测试」留给后续切片。
- 验证：`python ../scripts/check_docs.py` 0 error / 0 warning。

### ✅ 已落地：standards 三条规范变成会失败的断言（时间出口 / Decimal 契约 / 单位与枚举）（2026-11-23）

- 动机：`docs/standards/` 六份规范落地后仍是散文，违反者不会被拦。本片把「时间出口」「Decimal 必须是字符串」「ratio 不得混进百分数」「后端枚举必须有中文名」「前端禁 toLocale*/时间切片」写成测试或脚本，并修掉已确认的真错。
- **任务一 时间出口**：全仓 `.isoformat()` 243 处，逐条分类 —— **A 类（进 HTTP 响应）93 处全部改成 `to_beijing_iso`**；B 类（日志/审计 payload/DB 写入/事件 payload 落库/去重键/测试断言）不动；C 类（已 `to_cn(...)` / `now_cn()` / `date.isoformat()`）不动。新增 `backend/app/shared/kernel/schemas.py` 的 `BeijingDateTime`（`PlainSerializer(to_beijing_iso)`）作为以后 Pydantic 响应模型的标准字段类型——放 `schemas.py` 而不是 `time.py`，因为 domain 会 import `time.py`，不能带 pydantic。
  - B 类豁免理由模板：「该 `.isoformat()` 不出 HTTP 响应体：用于 <日志/审计 detail/DB 列/事件 payload 持久化/dedupe_key/测试断言>；前端读不到，序列化格式不影响契约。若它以后进了响应，改成 `to_beijing_iso` 或响应模型用 `BeijingDateTime`。」
  - 误判修正：`desk.last_review` 是 `date`，4 处改成 `to_beijing_iso` 会 `AttributeError`，已回退成 `.isoformat()`（api-contract §4：`date → "YYYY-MM-DD"`）。
- **任务二 Decimal 契约**：新增 `backend/tests/conftest.py`（session 级 `api_client`，`httpx.ASGITransport` 直打 app，真库连不上 `pytest.skip`）与 `backend/tests/test_serialization_contract.py`（6 条）：`candidates` 的 score/seal_pct/seal_amount/turnover/float_cap、`limit-up-pool` 的价格类字段、`portfolio/account` 的金额字段、`portfolio/position` 的 cost_price/last_price、`strategy/roles` 的 `created_at` 全部断言为 `str`，计数类（`board_count`/`qty_total`/`id`）显式断言为 `int`；另加「整包任何 `YYYY-MM-DDThh` 字符串必须以 `+08:00` 结尾」。**实测所有被覆盖端点都已是字符串，没有发现返回 number 的字段**（`Decimal` 经 `jsonable` 转 str）。
- **任务三 前端**：`AdminContestsPage.tsx:158` 的 `new Date().toISOString().slice(0, 10)` 改成 `beijingToday()`（新增于 `frontend/src/lib/time.ts`）；新增零依赖 lint `frontend/scripts/lint-time-usage.mjs` + `npm run lint`，禁 `toLocale*` 渲染时间与时间串切片，`src/lib/time.ts` 豁免（文件头注明理由）。现状 **0 error / 11 warn**（11 处 `toLocale*` 登记为后续切片）。偏差说明：仓库没有 eslint 依赖/配置/node_modules，装 eslint 会违反「不引新依赖」，所以用 Node 脚本实现同一规则。
- **任务四 参数契约扩两条**：`test_ratio_fields_stay_within_unit_range`（真库跑 limit-up-pool 与 candidates，`*_pct`/`*_rate` 必须 `abs<=1`；candidates 的 `seal_pct`/`turnover` 按 §5.2 例外豁免）；`test_every_backend_enum_value_has_frontend_label`（静态扫 `backend/app/.../domain/models.py` 里 27 个 `StrEnum` 成员与 `labels.ts` 键集合比差集）。为了变绿，`labels.ts` 补了 10 组中文名（WatchOnTrigger / ConversationEventKind / Duration / Eligibility / AutoLevel / SessionKind / AgentEngine / NotificationKind / Channel / LedgerType）与 `OrderStatus`/`OrderSide`，并给 `ApiKeyStatus` 补 `expired`。
- 门禁：`pytest tests -q` → 1715 passed；`ruff check app tests` → All checks passed；`alembic heads` → `20261210_sprint_pool (head)`；`check_docs.py` → 0 error / 0 warning；`tsc -b --noEmit` / `npm run build` / `npm run lint` → 通过（lint 0 error / 11 warn）。
- 边界：不加迁移、不改表结构、不改 DB 存储时区（库内仍 UTC）；未动 `CandidatesPage.tsx` / `queries.ts` / `types.ts`。

### ✅ 已落地：设计反馈 6 条（订阅归位 / 连接卡客户端化 / 编辑弹窗拆角色与打法 / AI 生成模板 / 角色用户私有 / 可见性）（2026-11-23）

- **订阅归位**：`/me/subscriptions` 不再是一级页，改为跳转到选中 agent 的 `/me/agents/:id?tab=subscription`；`AgentSubscriptionPanel` 从旧页抽出，保留「有 N 个通配订阅」告警，可逐个移除；`MePage` 的入口同步指向 agent 详情。后端订阅本来就是按 agent 存取（`/my/agents/{id}/subscription`），未改数据模型。
- **连接卡**：后端新增客户端清单 `identity/application/clients.py`（Claude Code / Codex / DSH / OpenCode / Qwen Code / Cursor / Cline / 通用 MCP JSON）；`connect_info` 返回 `clients[]`，配对码与 apikey 接口都接受 `client`，返回对应的 `config_path` 与 `mcp_config`。签发 apikey 时直接把明文 key 渲染进 MCP 配置（`Authorization: Bearer <key>`），前端「apikey 与配置」合并为一个分区，生成后即可整段复制；配对码按客户端分别签发、分别展示。
- **编辑弹窗**：`EditAgentDialog` 的「打法 / 角色」单输入拆成「角色」「打法」两个下拉（角色来自用户角色列表，打法来自 playbook 列表），各带「新建」按钮，在弹窗内打开 `RoleCreateDialog` / `PlaybookCreateDialog`，创建成功后刷新并自动选中，不跳页、不关弹窗。后端 `UpdateAgentProfile` / `PATCH /my/agents/{id}` 增加 `playbook_id`，显式 `null` 表示解绑。
- **角色归属**：角色从「agent 私有」改为「用户私有」——`role.user_id` 记录创建者，`agent_id` 降级为来源标记；同一用户的所有 agent 都能选用，换用户看不到。迁移 `20261123_role_owner` 从 `agent.owner_user_id` 反推历史数据，并写出可逆 downgrade。旧 `shared` 列保留为兼容，与 `visibility` 同步。
- **角色可见性**：新增 `role.visibility`（默认 `private`）；列表返回「自己创建的全部 + 他人 public」；编辑/删除按创建者校验，他人公开角色只读；前端角色列表/详情显示「私有 / 公开」，新建与编辑表单可切换，默认私有。
- **AI 生成模板（反馈 4）**：新增 `shared/llm` OpenAI-compatible 客户端（`llm_base_url` / `llm_api_key` / `llm_model` / `llm_timeout_seconds`，未配置时返回 503 `strategy.ai.unavailable`）与 `strategy/application/ai_templates.py`；`POST /strategy/roles/ai-draft`、`/strategy/playbooks/ai-draft` 走 Pydantic + domain 双层校验，连续两次不合规才失败，超时不重试；前端角色页、打法页与两个新建弹窗都接了「AI 生成」，失败不覆盖已填内容。
- **打法**：沿用现有 playbook 实体与 `template` JSONB，自定义规则（模式 / 买入 / 卖出 / 时间窗 / 仓位 / 止损止盈 / 场景 / 风控 / 说明）全部落在 `template`，未知键原样保留。当时已知缺口「playbook 无 `user_id`、自建打法必须挂在自己名下的 agent」已由后续切片（item 105 第二片，迁移 `20261124_playbook_owner`）补上。
- **验证**：后端全量 `1720 passed, 5 skipped`；`alembic upgrade head → downgrade -1 → upgrade head` 往返通过；前端 `tsc -b` 与 `vite build` 通过；接口手验覆盖按客户端配对码/apikey 配置、playbook 绑定解绑、私有/公开角色跨用户可见性与 403、AI 未配置 503。真浏览器 UI 未验证（worktree 未合并、5173 跑的是主 checkout）。

### ✅ 已落地：用户视角只读日历月视图（`GET /api/v1/calendar` 聚合读模型，零迁移）（2026-11-23）

- **为什么这样**：日历不是新表，是把已有时间语义聚合成「一天」——agenda 排的、note 写的、plan 立的、wake 跑的。所以是纯读模型：不建表、不写库、不落审计（铁律 6 管的是写操作）。
- **后端**：`agent/domain/calendar.py` 新增 `CalendarEntryKind` / `CalendarEntry` / `CalendarDay` 值对象；`agent/domain/ports.py` 新增 `CalendarRepositoryPort.collect_entries`；`agent/infrastructure/calendar_repository.py` 一条 SQL 拿齐 note / agenda_item / plan / run_record 四源再补 agent 名；`agent/application/calendar.py` 的 `GetCalendar` 做区间校验（≤62 自然日，超了 422 `invalid_argument`）、北京日期分桶；`GET /api/v1/calendar?from=&to=&agent_id=` 走 `UserDep`，别人的 agent → 404 `agent.not_owned`（不暴露存在性）。
- **口径**：note 归 `created_at` 北京日期（`as_of` 是「说的哪天的市场」，不进日历）；agenda 归 `due_at`；plan 归 `created_at`；wake 只取「有信息量」的 run_record（`state != 'ok'` / `outcome = 'acted'` / `origin LIKE 'human%'`）与 agent 自己排的 agenda（`created_by LIKE 'agent:%'`）。**`pnl` 恒 `null`** + gap `pnl.history_unavailable`：`capital_account.day_start_equity` 每日 09:20 被覆盖、无 `leaderboard_snapshot` 表，给 0 会被误读成「那天没赚没亏」。`holiday` 恒 `null` + `holiday.name_unavailable`（休市表只有日期，没有节日名）。
- **交易日**：`marketdata/domain/trading_days.py` 新增 `day_flags()` / `is_estimated()`；未来日期不能走 `TradingCalendar.trading_days_between`（从历史日线倒推，未来为空），按休市表 `is_trading_day` 自迭代；2027 起为预估年份（`holidays.json` 的 `_note` 写明），标 `estimated=true`。`docs/time-semantics.md` 补了这条坑。
- **前端**：新增 `/calendar` 月视图页（`CalendarPage`，顶部「全部 agent / 某 agent」切换）、agent 详情页「日历」tab、「我的」页入口卡片（统计本月记录数 / 有记录天 / 交易天数）；`lib/calendar-month.ts` 用 `Date.UTC` 分量做 42 格算术，不依赖本机时区；`pnl === null` 显示「暂无历史盈亏（待快照表）」而不是 0；`estimated` 只渲染 `≈`，不复制休市表。
- **文档漂移**：`frontend-pages.md` 的「日历 = 事件中枢时间轴」改成已落地的月视图口径；`data-model.md` 四张规划表（contest_application / leaderboard_snapshot / violation / prize_payout）逐块标 `❌ 规划中，未建表`；`time-semantics.md` 删掉不存在的 PG 表 `trade_calendar`、补未来日期坑；`api-reference.md` 的 `GET /calendar` 从「规划中」改为已实现（参数 / 404 口径 / DTO / 三个 gap 码）。
- **验证**：`backend/tests/test_calendar_view.py` 9 条（日界 / 区间 / gaps / estimated / 路由分支）；真 app + 真库实测 20 agent 一个月 7 项（别人 agent 404、未登录 401、非交易日不空格、跨 agent 并集条数与直插 DB 一致、pnl/gaps、单 agent 过滤、>62 天 422），P95 15.6ms；`ruff check` / `pytest` / `alembic heads` 单头 / `check_docs` 0 error 0 warning / `tsc -b` / `vite build` / 时间出口 lint 全过。**本片零迁移**。浏览器手点未做（本机无浏览器工具）。

### ✅ 已落地：单位口径统一到 ratio（审计 B3/B4/C1/C2/C3/C5）（2026-12-11）

- 动机：`docs/consistency-audit-2026-11-23.md` 里 C 类 5 条 + B3/B4 全部是「同一个字段名，两层含义差 100 倍」，且**不报错、只显示成 500% 或 0.05%**。之前两片（`967a6fc`、standards 契约断言）都明确把它排期推后，本片一次收口。
- **B3/B4/C2 候选池单位**：`candidates.seal_pct` / `candidates.turnover` 从裸 `Numeric(9,2)` 百分数原值改成 `RATIO`（`Numeric(7,4)`）。① 列类型 `backend/app/analysis/infrastructure/models.py`；② 迁移 `backend/alembic/versions/20261211_candidates_ratio.py`（`down_revision = "20261123_role_owner"`——合并进 develop 时按当时真实 head 改，原 `20261210_sprint_pool` 是分叉点，`USING (col/100)::numeric(7,4)`，同时把历史行 `engine_version` 置 `v3`，downgrade 反向 `*100` 回 `numeric(9,2)` + `engine_version='v2'`）；③ 回填 `backend/scripts/backfill_candidates_ratio.py`（按交易日 `RefreshCandidates` 重算，`--apply` 才写，`LEGACY_PCT_BEFORE=date(2026,12,11)` 兜底复核）；④ 出口 `backend/app/analysis/domain/scoring.py` 新增 `_pct_to_ratio(v) = round(v/100.0, 4)`，`ENGINE_VERSION` 由 `v2` 升 `v3`（引擎口径变了，版本必须升）。
- **C5 `/market/search` 单一单位**：`backend/app/marketdata/application/search.py` 的 `indexes[].change_pct` / `overseas[].change_pct` 去掉 `*100`，改 `round(v/100, 4)`；`/market/index-snapshot` 同源。前端 5 处 `formatPercent(... * 100)` 全部收口成 `formatRatioPct`：`components/layout/global-search.tsx:134,165`（顺带去掉 `?? 0` 兜底——缺数据不当 0）、`components/market/sector-rank-list.tsx:162`、`pages/AuctionPage.tsx:150`、`pages/admin/AdminAgentsPage.tsx:599-601,726`（`confidence` 是 `CONFIDENCE` ratio，原写法显示 0.75% 而非 75%，是**真 100 倍 bug**）。
- **C1 `emotion_daily.premium_avg`**：读路径 `normalize_premium_ratio`（阈值 `PREMIUM_RATIO_MAX=0.30`，`|v| > 0.30` 判为历史百分数并 ÷100），一次性回填脚本 `backend/scripts/normalize_pct_columns.py`（`RATIO_SINCE=date(2026,11,23)`、`ALREADY_NORMALIZED_MAX=0.05`，幂等，dry-run 默认）。
- **C3 `SectorFlow.level` 两条产线分叉（本片新发现，比审计描述更严重）**：审计原话是「`net_inflow_pct` 直接存上游百分数」，实际是**两条产线键名都不一样**——东财实时（`eastmoney.py:1069`）发 `net_inflow_pct`，本地库（`db_snapshot.py:351`）发 `main_pct`。`sector-flow-board.tsx:89,92` 按 `net_inflow_pct` 读，**DB 路径下恒为 `undefined` → 页面永远显示「-」**（不是差 100 倍，是根本没有值）。修法：`db_snapshot.py` 的 `level` 键改名 `net_inflow_pct`（`SectorFlowDaily.main_pct` 本身是 `RATIO`，原样透出），两条产线对齐。改名安全性已核：`SectorFlow.level["main_pct"]` 零消费点（其它 `main_pct` 都是 `SectorFlowDaily` ORM 行或 analysis 候选行，走另一条路径）。
- **C7 不可修**：历史导入器只剩 `import_from_longtou.cpython-312.pyc`，无源可改；库内受影响行需另行盘点，本片只记状态。
- **防回归断言**：`backend/tests/test_serialization_contract.py` 新增 `test_market_sector_flow_level_emits_net_inflow_pct` / `test_market_search_change_pct_is_ratio` / `test_index_snapshot_change_pct_is_ratio`（3 条，真库跑 `abs(v) <= 1`）；`test_query_param_contract.py` 的 ratio 值域门禁把 candidates 的豁免清空，并新增 `/market/index-snapshot` 的 `indexes`/`overseas`。
- **真库值域实测**（`httpx.ASGITransport` 直打 worktree 的 app，**不是 8700 上主 checkout 的进程**）：`/analysis/candidates` → `seal_pct='0.0419'`、`turnover='0.0092'`、`engine_version='v3'`；`/market/search?q=600` → `stocks[600017].change_pct='0.0075'`、`sectors[BK1600].change_pct='-0.0562'`；`/market/sector-flow` → `level.net_inflow_pct` 50/50 非空；`/market/emotion` → `premium_avg='0.0769'`；`/market/index-snapshot` → `indexes[].change_pct` 0.0015/0.0193/0.0308、`overseas[].change_pct` -0.0111/0.0042/-0.0023。
- 门禁：`pytest tests -q` → 1715 passed；`ruff check app tests` → All checks passed；`alembic heads` → **单头** `20261211_candidates_ratio (head)`；迁移往返在独立 schema `mig_gate` 里跑（`upgrade head` → `downgrade -2` → `upgrade head`），因共享库 `alembic current` 被并行 worktree 写进的分叉 revision `20261123_role_owner` 卡住、且 app 角色无 `CREATE DATABASE` 权限；`check_docs.py` → 0 error / 0 warning；`tsc -b` / `npm run build`（2720 modules）/ `npm run lint`（0 error / 11 warn 存量）→ 通过。
- 文档：`docs/standards/api-contract.md`（§3.11 字段表、§4 清单、§5.1.1、§5.2、§5.4、§10.1/§10.2/§10.3、§11 门禁表）、`docs/consistency-audit-2026-11-23.md`（B3/B4/C1/C2/C3/C5/C7 状态 + 新增 §13 门禁实录）、`docs/data-model.md`（`candidates` 列类型与单位口径）、`docs/data-audit-2026-11-23.md`（新增 §五「单位口径变更」对照表）。
- 边界：不改撮合与采集核心算法（只动序列化出口与单位换算）；未提交、未推送。

### ✅ 已落地：打法改为用户私有 + private/public 可见性（item 105 第二片）（2026-11-23）

- 为什么改：上一片把角色做成「用户私有 + 可见性」，打法还停在 agent 维度——用户自建打法必须挂在自己名下的某个 agent，同一用户其它 agent 用不上，换 agent 就得重建一份；列表也只按「自己 agent 建的 + 别人 shared 的」筛。owner 要求两者同一套语义，不再让用户理解「角色看用户、打法看 agent」两套规则。
- **数据**：`playbook` 加 `user_id bigint NULL`、`visibility text NOT NULL DEFAULT 'private'`、索引 `ix_playbook_user`；`shared` 保留为兼容列并与 `visibility` 双向同步（`public` ⇔ `shared=true`）。迁移 `20261124_playbook_owner`（`down_revision=20261211_candidates_ratio`；并行分支的单位统一迁移 `20261211_candidates_ratio` 先落地，本迁移接在它后面保持单头）：从 `playbook.agent_id → agent.owner_user_id` 反推 `user_id`；对不上的 agent 行保持 `NULL` 且维持 `private`（仅 admin 可见，不放大可见性，与角色迁移同口径）；`source=preset` 与历史 `source=user` 行的 `NULL` 表示公共基线，靠 `source` 规则对所有人可见；`shared=true` 的历史行迁成 `visibility='public'`。
- **领域/用例**：`domain/models.py` 把 `ROLE_VISIBILITIES`→`VISIBILITIES`、`is_role_visible`→`is_visible_to_user`（角色/打法共用，删掉旧 agent 维度的 `is_visible`）、新增 `validate_visibility`；`application/playbooks.py` 整篇改成 user 维度——`playbook_payload(..., can_edit=)`、`List/Get/Create/Update/Delete/SetShared` 全部按 `user_id` 判定（他人私有 404、他人 public 改删 403、预设删 409 `playbook.preset_protected`、预设 share 422 `strategy.share.not_private`），`source=agent` 仍要求 `agent_id`，`visibility` 非法报 `strategy.playbook.invalid_visibility`。
- **路由**：`POST /strategy/playbooks` **不再要求先有自己名下的 agent**——纯用户 JWT 也能建，归属落 `actor.user_id`；`agent` 凭证仍记 `source=agent` + `agent_id`。列表/详情传 `viewer_user_id` 并返回 `can_edit`；`PUT/DELETE/share` 传 `actor_user_id`，删掉 `_playbook_owner_agent_id` 这套「拿 agent 归属当凭证」的旁路。
- **前端**：打法列表的「共享」列改成「可见性」（私有/公开徽章），来源列按 `can_edit` 显示「我的 / 他人」，操作按钮改「公开 / 设为私有」，归属判定从 `currentAgentId() === agent_id` 换成后端给的 `can_edit`；新建与编辑表单加「可见性」单选（默认私有，与角色表单同一控件）；新建弹窗文案与角色页一致（「打法归当前用户私有；同一用户名下所有 agent 都能用，换用户登录看不到。」）；agent 编辑弹窗的打法下拉本来就是 `listPlaybooks({status:'active'})`，后端过滤后自然只列可见项；`MePage` 的「我建的」统计改用 `can_edit`。
- **测试**：新增 `backend/tests/test_migrations.py`（迁移图无悬空父版本、单头断言、playbook 迁移接在 role 迁移之后）；`test_strategy_playbooks.py` 重写为可见性矩阵（本人 private/public、他人 public 只读、他人 private 404、预设不可改不可删、纯用户无 agent 建打法、非法 visibility、列表不含 template、can_edit 断言）；`test_strategy_share.py` / `test_strategy_roles.py` 跟随新语义。
- **验证**：`pytest -q` → 1736 passed；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261124_playbook_owner`；迁移往返 `upgrade head → downgrade -1 → upgrade head` 三跳 rc=0，临时行回填实测（有主 agent 行 → `user_id=1`、`shared=true` 行 → `visibility='public'`、无主 agent 行 → `user_id=NULL` 且 `private`）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `npm run typecheck` / `npm run build` / `npm run lint`（0 error / 11 存量 warn）通过。真浏览器 UI 未验证（worktree 未合并、5173 跑的是主 checkout）。
- **口径说明**：任务书里写的 api-contract 在本仓库是 `docs/standards/api-contract.md`（没有 docs 根目录下那份），接口契约同时写在 `docs/api-reference.md` §策略 与 standards 版 §3.9/§3.10，两处都已同步；`docs/glossary.md` 的「分享 / 私有条目」与 `docs/agent-cycle-and-arena.md` §二 一并改到用户私有口径（上一片漏掉的漂移）。
### ✅ 已落地：复盘遗留 7 条风险收口（冒烟守卫 / 到点告警 / 封单槽位 / 孤儿回收 / 休市表 / 文档口径）（2026-11-23）

- 为什么做：11-23 复盘列出的七条「不会报错但会静默出错」的风险——守卫缺失让冒烟脚本在盘中发了真实事件、封单快照整点槽一行没有、孤儿任务要等两小时、休市表靠人记得改。逐条按「先复现、再修根因、再钉测试」处理，**不回改任何测试断言**。
- **① 冒烟脚本默认 dry-run**（`backend/scripts/dev_smoke_trading.py`）：新增 `SESSION_START=09:15` / `SESSION_END=15:00` 与纯函数 `session_guard(now, *, is_trading_day, allow_during_session=False)`（UTC→北京、非交易日放行、`[09:15,15:00)` 默认拒绝、`--allow-during-session` 放行并打印醒目警告）；`main()` 先守卫再连库，`--execute` 才真跑，默认 `dry_run()` 只读预检。午休不单独放行的理由写进注释（午休下的单 13:00 开盘即成交）。顺手修了 dry-run 在 GBK 控制台打 `−`（U+2212）崩 `UnicodeEncodeError` 的问题。新增 `backend/tests/test_dev_smoke_guard.py` 20 条。
- **② 09:20 基准 / 09:25 竞价到点告警**：`system/domain/data_health.py` 新增「时点任务到点检查」——`ScheduleCheckSpec` / `SCHEDULE_CHECKS`（`mandate-baseline` 09:20、`auction-snapshot` 09:25:05 + `auction_daily` 行数）/ `TaskRunSnapshot` / `evaluate_schedule`（非交易日 skipped、未到点 pending、有 ok run 看行数、running→warn、failed/missing→fail）/ `schedule_anomalies`；`GetDataHealth` 新端口 `task_runs_on(day, task_names)`（`data_health_repository` 按**北京时间自然日**区间查 `task_run`），报告新增 `schedule` 段进 `/api/v1/admin/data-health`。真库验证即复现今日事故：`auction-snapshot=empty/fail（任务执行成功但 auction_daily 当天 0 行）`。
- **③ 封单快照槽位 + 幂等**：根因是 `seal` 只有一个任务一个闭包、靠 `now` 反推时点——10:29 补跑早已过 10:00 的 6 分钟窗口，27 次全 `gap=当前 HH:MM 不在封单快照时点`，15:05 三个槽又同时解析成 `15:00` 撞主键。修法：`Job` 加 `slot` 字段、每槽一个任务（`seal:10:00/11:00/14:30/15:00`，**新增 15:00**）、`_sync` 透传 `seal_slot`；`replace_seal_snapshot` 由「先删后插」改 `ON CONFLICT DO UPDATE` + 按本轮代码集精确删除（`_SEAL_UPDATE_COLUMNS`），补跑以 `late=True` 落库不冒充准时。`system/domain/datasource.py` 的 seal 端点登记同步到四个时点。新增 `backend/tests/test_seal_snapshot_slot.py` 8 条（含真库重复写幂等、并发两 writer 不撞唯一约束）。
- **④ task_run 孤儿回收**：两个根因——启动时也带 2 小时阈值；`cutoff = finished_at - (older_than or ORPHAN_RUN_AFTER)` 把 `timedelta(0)` 当没传（falsy）。修法：启动 `abandon_running(older_than=timedelta(0))`（那一刻没有别的实例，running 都是孤儿）+ 周期兜底 `ORPHAN_SWEEP_SECONDS=1800` 走默认 2 小时阈值（对付「进程活着、任务被静默取消」）。新增 `backend/tests/test_task_run_orphans.py` 6 条（含真库阈值语义）。
- **⑤ 休市表维护机制**：`marketdata/domain/trading_days.py` 新增 `validate_holidays(payload)` / `holiday_issues(today)` / `HOLIDAY_YEARS` / `ESTIMATED_YEARS` / `MIN_HOLIDAYS_PER_YEAR`——结构（年份键四位数字、日期 `YYYY-MM-DD` 且年份与键一致、无重复、不许列周末、每年 ≥10 天）+ 覆盖（**当年 + 下一年**必须有）+ 预估（当年仍在预估 = error，次年预估 = warning）。新增门闸 `scripts/check_holidays.py`（CI 的「休市表校验」步、PR 模板与 CONTRIBUTING 同步）。`holidays.json` 只加 `_estimated_years` / `_maintenance`，**没编 2027 数据**（仍标注为预估）。`docs/time-semantics.md` §3 新增「休市表维护（谁在什么时候补哪一年）」。新增 `backend/tests/test_holidays_maintenance.py` 27 条。
- **⑥ 文档口径修正**：`docs/verification-2026-11-23.md` 的「83 张表」改 **23 张**（19 张按 `trade_date` + 4 张按 `ingested_at`，取自 `TABLE_SPECS`），并说明 83 是 `public` schema 的表总数（含 `alembic_version`、账户/权限/事件等），不是看板检查的表数；健康端点改 `curl :8700/health`（根路径，`/api/v1` 只挂业务路由）。`system/application/scheduler.py` 模块 docstring 的旧口径「走日线倒推、不硬编码节假日」改成「历史走指数日线、今天/未来走离线休市表」，并写清为什么。
- 门禁（本片分支）：`pytest tests -q` → **1784 passed**（真库用例在 dev PG 真跑，无 skip）；`ruff check app tests` → All checks passed；`alembic heads` → `20261210_sprint_pool (head)` 单头（本片零迁移）；`check_docs.py` → 0 error / 0 warning；`check_holidays.py` → 0 error / 1 warning（2027 预估，符合预期）。**合入 develop 后重跑**（含 playbook 用户私有等 9 个新提交）：`pytest -q` → **1820 passed, 1 warning**；`ruff` All checks passed；`alembic heads` → `20261124_playbook_owner (head)` 单头（本片未加迁移，链尾是 playbook 迁移）；`check_docs.py` 0 error / 0 warning；`check_holidays.py` 0 error / 1 warning。未改前端，未跑前端门禁。
- 边界：不加迁移、不改表结构、不动 item 103 的时间出口与单位口径；`docs/changelog.md` 之外的文档只改与这七条直接相关的段落。

### ✅ 已落地：板块资金流停在 11-20 的根因修复 + 盘后数据新鲜度守卫（2026-11-23）

- 现象（owner）：「`/market/sectors` 板块列表（电子 8.36% / −5.76% / 0.96x 那一列）停在 11月20日」，而 11-23 是交易日、盘中还做过全链路验证。
- 定位（逐段实查，不猜）：
  - **采集**：`sector-flow` 任务今天跑了、状态 `ok`，但 `result = {"boards": 0, "rows": 0, "skipped": 1050, "stopped": false}`，`evidence` 写「东财 push2his fflow/daykline（全部板块已回填到最新交易日，跳过）」；同时 `sector` 任务 `ok` 且 `written.concept=500/industry=496`。
  - **落库**：`sector_daily` 有 11-23 的 996 行；`sector_flow_daily` 11-18/19/20 各 1050 行、**11-23 零行**（11-21 周六、11-22 周日，本不该有）。
  - **读取**：`sector_board_rows` 取「sector_daily ∩ sector_flow_daily 的共同最新日」＝11-20，读路径正确，不是写死日期也不是前端缓存。
  - **交易日判断**：`is_trading_day(2026-11-23)=True`（holidays.json 无误），调度器当天把全部 daily job 都跑了 → 排除。
  - **上游**：直连东财 `push2his .../fflow/daykline/get`（secid=90.BK0475）返回 200，最后一行 `2026-11-23,...` → 上游已就绪，断点 100% 在本地跳过逻辑。
- 根因（`backend/app/marketdata/application/sync.py` 的 `SyncSectorFlowHistory.execute`）：跳过基准取「本地各板块资金流最新日的最大值」`max(latest.values())`。全库停在 11-20 时这个值就是 11-20，于是 1050 个板块全被判成「已回填到最新」跳过，任务天天 `ok`、库永远停在 11-20——一个自我确认的死循环。
- 修复：
  - `SyncSectorFlowHistory.execute` 新增 `trade_date: date | None = None`，目标交易日 = `latest_trading_day(trade_date or trade_date_of(now_cn()))`（非交易日逐日回退，最多 10 天，`MAX_HOLIDAY_LOOKBACK`）；只跳过 `latest >= target` 的板块；`fact` 回显 `trade_date`，`evidence` 改说「已回填到目标交易日」。
  - `sync_runner.py` 把 `trade_date` 透传给 `SyncSectorFlowHistory`（原来只传 `board_codes`）。
  - 新增 `backend/app/system/application/data_freshness.py`（`CheckDataFreshness`）+ `backend/app/main.py` 注册 `data-freshness` daily job（16:30，晚于最晚采集 `lhb` 16:10）：复用数据健康看板跑一遍 23 张表 **+ 108 片的 09:20 基准 / 09:25 竞价时点检查**（`report.schedule`，任务跑了但 0 行也算 fail），非 ok 的项逐条 `warning` 日志并写进 `task_run.result.alerts`（`kind=table|schedule`）；`system/domain/data_health.py` 抽公共 `freshness_message()`，看板与守卫共用一处文案。合并时两套守卫都保留：`evaluate_schedule` / `schedule_anomalies` 原样留在 `/admin/data-health`，16:30 守卫只是把它们一并收进 task_run。
- 防回归：`tests/test_sync_usecases.py` 两条旧用例改为显式传 `trade_date`（旧断言等于把 bug 语义钉住），新增「本地全停 11-20、目标 11-23 → 必须重采」与「周六触发回退到周五、不发请求」；新增 `tests/test_data_freshness.py`（stale 上报 / 全 ok / fail 排 warn 前 / `ingested_at` 表文案）。
- 实跑守卫（真库只读）：`alert_count=7` —— `sector_flow_daily` 停在 11-20、`auction_daily` 停在 11-20（后端今天 14:56 才起，09:25 竞价窗口内进程不在）、`market_intraday` 11-19、`margin_north_daily` 11-18、`pool_flow` 11-19、`securities` 最后入库 11-19、`sector_daily` 11-23 行数 996 低于基线 1205（11-20 起不再采申万 kind，基线窗口内会自愈）。
- 门禁（本片分支）：`pytest -q` 1721 passed；`ruff check`（改动文件）All checks passed（`scripts/` 里 6 条为历史遗留，未动）；`alembic heads` 单头 `20261210_sprint_pool`；`check_docs.py` 0 error / 0 warning。**合入 develop 后重跑**（链尾已是 playbook 用户私有迁移）：`pytest -q` → **1827 passed, 1 warning**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261124_playbook_owner`；`check_holidays.py` → 0 error / 1 warning（2027 预估）；`check_docs.py` → 0 error / 0 warning。
- 边界：未加迁移、未改数据口径与读接口、未动前端；未对生产库做任何补写（补跑方案见交付报告）。已知缺口（非本片修）：`pool_flow` / `market_intraday` / `margin_north_daily` / `overseas_kline` 没有日更生产者（最后一次写入都是 11-19 bootstrap），`pool_flow` 在 `REPAIR_BY_TABLE` 里映射到 `sector-flow` 但该采集并不写它，属口径错配。

### ✅ 已落地：唤醒分布诊断 + token 日预算提到 100M（item 110）（2026-11-23）

- 动机（owner）：「今天唤醒全集中在开盘，盘后几乎没有唤醒」「要做复盘/调研/挖掘这类长活，怕被超时掐断」「token 现在都是百万起步，800k 太低，至少要 100M / agent / 日」。
- **诊断工具**：新增 `backend/scripts/diagnose_wakes.py`（只读、可重复跑、文本表）：小时分布、盘后明细、事件源、订阅通配、预算消耗、run 时长六节。用法 `python -m scripts.diagnose_wakes [--days 7]`。2026-11-23 实测：alpha/beta 各 85/86 次开跑，09 点 27、10 点 30、11 点 24、13 点 51、14 点 36、**15 点后仅 2 次**；单 agent 单日最高 84 次，未撞 100 上限；`run_record.token_used` 全表为 0。
- **根因（只记录，不改代码）**：盘后无唤醒是**事件源缺失**——`catalog.py` 登记的 `schedule.open/pre_plan/auction/close/reflect/research` 在 app 内没有任何发布点，15:05 后的 daily job 只采数不发事件；订阅和预算都不是瓶颈（3 个 agent 都订了 `schedule.*`）。另发现 `main.py:214` 给 `ReapTimeouts` 传死 1800s，跑满 30 分钟的心跳正常 run 也会被收成 `timeout`（当日 5 条），是「长活被掐断」的实际原因。两条都写进 `docs/agent-wake-flow.md` §6，属于另一片。
- **配置**：`backend/app/identity/application/agents.py:56 DEFAULT_BUDGET.max_tokens_per_day` 800_000 → **100_000_000**；`max_wakes_per_day` 维持 100（诊断未见撞线，不盲改）。无环境变量覆盖；前端与错误文案没有写死 800k（`SubscriptionsPage` 空串=不设上限），无需改。
- **存量数据**：新增 `backend/scripts/bump_wake_budget.py`（默认 dry-run 只读事务、`--apply` 才写、只改正好等于 `--from-value` 的行、`jsonb_set` 只替换一个键、幂等）。本机 dry-run 命中 3 行（awu/awu-alpha/awu-beta）。
- **文档**：`docs/agent-wake-flow.md` 新增 §1.5「注意力预算（默认值与执行现状）」，写清 `max_tokens_per_day` 当前**没有执行点**、`quiet_hours` 不生效；§1.4 写清 30 分钟收尸的现状与两层超时；`docs/data-model.md` 的 wake_policy 默认值同步。
- 测试：`tests/test_bump_wake_budget.py`（默认值 / merge 只替换一个键 / 真库 dry-run 不写 / apply 只改目标行且保留其它键 / 二次 apply 匹配 0 行）与 `test_create_agent_bootstraps_wake_policy` 补 token 默认值断言。
- 门禁（合入 develop 后重跑）：`pytest -q` → **1831 passed, 1 warning**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261124_playbook_owner`；`check_holidays.py` → 0 error / 1 warning（2027 预估）；`check_docs.py` → 0 error / 0 warning。开发库 `wake_policy` 三个 agent 的 `max_tokens_per_day` 已是 100_000_000，`alembic_version` 压在 `20261211_candidates_ratio`（未 upgrade 到 playbook 迁移，符合本机暂定口径）。
- 边界：本片**零 alembic 迁移**（避免与 develop 上排队的分支撞双头，`alembic heads` 保持 `20261124_playbook_owner` 单头）；未改调度器与订阅模型；未动主 checkout、未跑 dev server。合入 develop 时与 113（16:30 数据新鲜度守卫）/ 108（09:20 基准 / 09:25 竞价时点检查）共存，`main.py` 的 `ReapTimeouts` 仍走 `WAKE_TIMEOUT_SECONDS` 常量单一来源。
- 剩余风险：token 预算仍无执行点（listener 不上报 `token_used`），100M 只是护栏口径；盘后唤醒与 30 分钟收尸需另片修。
### ✅ 已落地：长任务超时按类型分档 + 盘后调度改为 agent 自决（item 114）（2026-11-23）

- 动机（owner 两个决定）：「长任务超时**按任务类型分档**，不是一刀切放宽」；「盘后调度现在做，但**需不需要盘后调度由 agent 自己决定，不是固定的**」。改前 `backend/app/main.py:214` 给 `ReapTimeouts` 传死 `1800` 秒，当天有 5 条 timeout 落在 1814–1824s（长会话被 30 分钟线误杀）；且 `schedule.*` 在 catalog 里有名字，全项目**没有任何发布点**。
- **分档**：新增 `backend/app/shared/events/domain/timeouts.py`（`TaskKind` / `task_kind_of(session_id)` / `parse_tiers` / `TimeoutPolicy` / `StaleRun` / `find_stale_runs` / `describe_stale`）。上限唯一来源是 `backend/app/core/config.py` 的 `task_timeout_tiers`（默认 `agent_wake=21600,model_call=3600,task_run=1800`）与 `task_timeout_default_seconds`（默认 21600）；按 `run_record.session_id` 前缀（`wake:` / `chat:` / `task_run:`）认类型，认不出落默认档且日志/返回值标 `limit_source=default`。`ReapTimeouts.execute()` 现在返回 `list[StaleRun]`（`run / kind / limit_seconds / limit_source / elapsed_seconds`），每个不同上限各问一次 `list_reapable_runs`，心跳宽限仍是 90s；`/wakes/reap` 的 `runs` 透出这四个新字段；运维强收 `?timeout_seconds=N` 保留（`limit_source=override`）。
- **采集任务同一套档位**：`system/infrastructure/task_run_repository.py` 的孤儿回收从写死 `timedelta(hours=2)` 改为 `orphan_run_after_for(policy)` = `task_run` 档，`abandon_running` 改为先查后改、逐条 warning 带 `kind / 实际 / 上限`，error 文案也带类型与上限；`selfcheck/event_stream.py` 的 stale 计数改为复用 `find_stale_runs`，不再自带一套阈值。
- **盘后调度**：`wake_schedule` 增加可选 `event_type`（必须是 catalog 已注册的 `schedule.*`，否则 422 且不留半条议程），声明时把 `;schedule=<type>` 编码进 `agenda_item.created_by`（新模块 `backend/app/agent/domain/agenda_origin.py`，**零迁移**）。发布点是 `backend/app/agent/application/wake.py` 的 `AgendaDispatcher.execute`：解析到标记就发那条 `schedule.*`（`origin="scheduler"`、`subject=agent`、payload 带 `target_agent_id`、dedupe `schedule.xxx:{agent_id}:{yyyymmddThhmm}`），不再发 `agent.agenda_due`；没有标记的议程行为完全不变。只唤醒声明者靠 `match_subscription` 的 `targeted_away`，所以「默认订阅 `schedule.*`」不等于「每天被拉起来」。幂等三层：议程 `pending→due` 与发事件同事务 + dedupe_key 唯一每日同时点 + 重启只捞 `pending`。事件类型被移出 catalog 时降级发 `agent.agenda_due` 并 warning，不静默丢唤醒。
- 测试：新增 `backend/tests/test_task_timeouts.py`（11 条：每类上限、前缀映射、未知类型落默认档、坏配置降级、配置单一来源、按各自档独立收尸、心跳判活与分档并存、回收记录字段与日志、运维覆盖、采集任务阈值来自 `task_run` 档）与 `backend/tests/test_schedule_events.py`（9 条：编码往返、REST body、dedupe 键、非法 event_type、声明者收到/未声明收不到、同日同时点只发一次、重启不重发、普通议程回归、catalog 移除后降级）；`test_run_liveness.py` / `test_event_hub.py` / `test_wake_timeout_retry.py` / `test_wake_orphans.py` 按新契约更新（返回 `StaleRun`、分档多次查询、`chat:` 归 `model_call`），是契约变更不是放宽断言。
- 文档：`docs/agent-wake-flow.md` 新增 §1.5（分档表与回收记录）与 §1.6（`schedule.*` 由 agent 声明、发布点、幂等、降级）；`docs/event-catalog.md` 的 schedule 表改为「agent 自己声明的时点 + `target_agent_id` 定向 + 按 agent/分钟的 dedupe」；`docs/data-model.md` 的 `agenda_item.created_by` 写明 `;schedule=` 后缀语义。
- 验证：`pytest -q` → 1724 passed, 11 skipped；`ruff check app tests` → 全过；`alembic heads` → 单头 `20261210_sprint_pool`（未加迁移）；`scripts/check_docs.py` → 0 error / 0 warning。未动前端、未动 `system/**/scheduler.py` 的采集调度、未做 token 计量。
### ✅ 已落地：四张「停在 11-19」的表接上日更生产者（item 115，2026-11-23）

- 动机（owner 2026-11-23 决定）：「这四张表**接上日更**，而不是登记成已知空表」。113 全表盘点的结论是它们没有日更生产者 —— 最后一次写入是 11-19 的 bootstrap，之后无人续写，于是「表存在、数据停在一周前」。
- **逐表上游与挂载点**：
  - `market_intraday` → 复用 `container.source_zt_pool/source_zb_pool/source_dt_pool`（东财 push2ex 三池，盘中 `is_final=false`），新用例 `SyncMarketIntraday`（`app/marketdata/application/sync_daily_tables.py`），挂 `intraday-snapshot` 周期任务（180 秒，端点 `market_intraday`，只在 `is_continuous_trading` 落库）。
  - `margin_north_daily` → **新写**适配方法 `EastmoneyAdapter.get_margin_trades`（`eastmoney.py`，东财 datacenter `RPTA_RZRQ_LSHJ`，单位元、T+1 发布），用例 `SyncMarginNorth`，挂 `margin` 日任务 16:25（端点 `margin`，探活键 `margin`；排在 16:30 的 `data-freshness` 只读守卫之前，避免同点触发时守卫读不到刚落的两融行）。
  - `pool_flow` → 不打上游：`SyncPoolFlow` 按同交易日已落库的 `zt/zb/dt_pool` × `sector_member` × `sector_flow_daily.main_net` × `stock_flow.main_net` 聚合，挂 `pool-flow` 日任务 16:15（端点 `pool_flow`）。
  - `overseas_kline` → 复用已有的 `SyncOverseasKline`（9 条指数 × 520 根，`(secid, us_date)` 幂等），这次只是把它**接进** `sync_runner`（`what="overseas"`）与 `overseas` 日任务 16:20（端点 `overseas`）。
- **幂等**：`market_intraday` 按 `(trade_date, captured_at)`（`captured_at` 按分钟取整，同一分钟重跑撞同一主键）、`margin_north_daily` 按 `trade_date`、`overseas_kline` 按 `(secid, us_date)`，全是 `on_conflict_do_update`；`pool_flow` 照 `lhb` 的「按日先删后插」保证同日重跑不留残行。
- **交易日守卫与痕迹**：调度器本身只在交易日跑日任务；数据没出来时 → 调度器 `_record_end` 落 `task_run`（失败为 `status=error` + `error` 文本），`SyncMarginNorth` 另把 `lag_trading_days`/`expected_trade_date` 写进结果，`SyncMarketIntraday` 把三池 gaps 写进 `payload.gaps`。新鲜度守卫侧：`overseas_kline` 此前**不在** `TABLE_SPECS` 里（守卫覆盖不到），本次补成 `US_DATE_TABLES`（日期列 `us_date`，`TableSpec.allowed_lag_days=1`）；`margin_north_daily` 也补 `allowed_lag_days=1`（T+1 发布本身慢一天，否则天天报 stale）。`pool_flow` 的修复方式从错配的 `sector-flow` 改为它自己的 `pool-flow`（可按日指定），`overseas_kline` 补 `overseas` 修复项。
- **不吞取消**：三个用例的取数都 `except asyncio.CancelledError: raise`，单测逐个钉住。
- **实测上游（2026-11-23 真实请求）**：`RPTA_RZRQ_LSHJ` 有 11-20 行（融资余额 2.1508 万亿 / 融券余额 289.34 亿，元）；北向确认**拿不到** —— `RPT_MUTUAL_DEAL_HISTORY` 里 `001/003`（沪/深股通）的 `NET_DEAL_AMT` 与 `QUOTA_BALANCE` 恒 null（净买入 2024-08 停发、额度上限取消），`DEAL_AMT` 有值但单位无法用项目内任何口径验证，`margin_stock_count` 不在报表内 → 三列按 NULL 落库并在 `fact.gap_fields` 说明，**没有硬造**。
- **测试**：`backend/tests/test_daily_tables_sync.py` 12 条 —— 每张表「mock 一条 → 写一次 → 再跑一次行数不变」、非交易日/上游日期不对时 gap 不落库、部分失败时不写 0、三处 `CancelledError` 继续抛、`pool-flow` 交集为空时不写空行、`share_pct` 在板块资金流缺失时留空、以及「新任务确实挂在调度器 + 端点注册表上」。
- 门禁：`pytest -q` → 1716 passed / 11 skipped；`ruff check app tests` → All checks passed；`alembic heads` → `20261210_sprint_pool (head)`（单头）；`check_docs.py` → 0 error / 0 warning。**无迁移**（四张表已在 `20261119_e4764879e186` 建好）。
- 剩余风险 / 待决：①`pool_flow` 历史行（≤11-19）由已删除的 `scripts/import_from_longtou.py` 写入，口径无法追溯，新行与旧行可能不同口径且无法验证（本机无库、docker 未起）；②`share_pct`/`zt_main_net` 全仓无读路径，这张表的价值待确认；③`market_intraday` 无保留期清理（每 3 分钟一行 × 全历史）；④`margin_north_daily` 的北向两列永久为空，建议瘦身（见 roadmap #7）。

### ✅ 已落地：日权益快照表 + 日历两种盈亏口径（item 109 切片 2）（2026-11-23）

- 动机：切片 1 的 `/calendar` 里 `pnl` 恒 `null`（gap `pnl.history_unavailable`），根因是 `capital_account.day_start_equity` 只存「今天」、每天 09:20 被 `mandate-baseline` 覆盖，日与日之间没有可回溯的权益序列；`docs/data-model.md` 里承诺的 `leaderboard_snapshot` 代码里并不存在。owner 在切片 1 拍板：**两种口径都要显示**——含出入金净值 + 剔除出入金。
- **新表 `account_equity_daily`**（迁移 `20261212_account_equity_daily`，`down_revision=20261124_playbook_owner`）：`id / account_id(FK CASCADE) / trade_date / equity_close / cash_close / net_flow / created_at / updated_at`，`UNIQUE (account_id, trade_date)`（`uq_account_equity_daily_account_date`）同时充当区间查询索引，不重复建同列普通索引。FK 用 `ON DELETE CASCADE`：快照是派生数据，不该让「只有快照行的账户」删不掉（`DeleteAccount` 的 `has_records` 判据仍只看委托/成交/账务/持仓）。
- **写入**：新用例 `backend/app/trading/application/equity_daily.py` 的 `SnapshotDailyEquity`，挂 `backend/app/main.py` 的日任务 **`equity-close` 15:40**（结算 15:05、采集 15:10–16:25 之后；调度器自带「仅交易日」闸门）。收盘权益按**行情 port 重估**（`oms_position.last_price` 只在撮合时更新，直接读会把早上最后一笔成交价当收盘价）；缺行情的账户记 `gap=unpriced:<codes>` 且**这一天不写行**（不填 0、不写半截快照）。**幂等**靠 `INSERT … ON CONFLICT (account_id, trade_date) DO UPDATE`（`SqlTradingRepository.save_equity_daily`），同日重跑只更新不新增。**失败处理**：逐账户 `commit()`，单账户异常先 `rollback()` 再继续下一个（持仓批量预取也按账户隔离失败）；`except asyncio.CancelledError: raise` 单独放在前面，取消照旧上抛。
- **净出入金口径**：`oms_ledger` 里五个**资金通道**的 `delta_cash` 之和（`capital_in` / `capital_out` / `contest_entry` / `contest_prize` / `contest_refund`），窗口 `(上一交易日, 当日]`（周末节假日充值归到下一个交易日）。买卖成交与手续费不算出入金——它们是现金↔持仓的内部转换。数据链路已验证：`capital.py` 的划转写 `CAPITAL_IN`/`CAPITAL_OUT`（`dedupe_key=capital:{transfer.id}`），比赛报名/奖金/退款写 `contest_entry`/`contest_prize`/`contest_refund`（`competition/application/contests.py`）。**没有口径缺口**，不需要造数据。
- **读**：`GetCalendar` 新增可选端口 `CalendarEquityPort`（`agent/domain/ports.py`），`SqlCalendarRepository` 一并实现（`account_ids_of_agents` 取 `revoked_at IS NULL` 的绑定账户、`daily_equity` 按区间读快照），路由把同一个仓储当两个只读端口注入。某天的 `pnl` 只有「所有绑定账户当日与上一交易日都有快照」才给（聚合求和后再算两口径，半截汇总比没有更误导）；`amount_net = equity_close(D) − equity_close(上一交易日)`，`amount_ex_flow = amount_net − net_flow`，`pct_*` 分母是**上一交易日聚合权益**、值域 ratio、分母 `<= 0` 给 `null`。没有快照的交易日仍 `null` + `pnl.history_unavailable`；名下无可用账户另给 `pnl.account_unbound`（「还没开始」与「历史丢了」分开报）。「今天/未来」还没收盘所以没快照不算缺口。`previous_trading_day` 新增在 `marketdata/domain/trading_days.py`（倒推到工作日且不在休市表，最多回看 30 天）。
- **前端**：`frontend/src/components/calendar/calendar-day-panel.tsx` 详情面板加两行「含出入金 / 剔除出入金」（`formatSignedAmount` + `formatRatioPct`，红涨绿跌走 `text-up`/`text-down`，`pct` 为 null 显示「-」），没有快照仍显示「这天没有权益快照」；`frontend/src/lib/calendar-api.ts` 的 `pct_net`/`pct_ex_flow` 改为 `number | null`。
- **迁移往复实测**（本机真库，共享 Postgres）：`alembic current 20261124_playbook_owner` → `upgrade head` → `20261212_account_equity_daily (head)` → `downgrade -1` → `20261124_playbook_owner` → `upgrade head` → `20261212_account_equity_daily (head)`，四跳全成功；`alembic heads` 单头（无分叉，未另开 schema 跑）。
- 测试：新增 `backend/tests/test_equity_daily.py` 23 条 —— 净出入金方向（0/正/负、买卖与手续费不计）、两种口径（纯充值 `ex_flow=0`、负收益、6 位小数）、除零与负分母（`pct=null`）、`previous_trading_day` 跨周末/跨国庆/跨春节、收盘价按行情重估、同日两跑只一行且值更新（**外加一条打真库的 `ON CONFLICT` 幂等用例**，约束名对不上时 PG 直接报错，假仓储测不出来）、非交易日 skipped 不写、缺行情记 gap 不写、单账户失败不连坐、`CancelledError` 必抛、日历跨周末（周五→周一）首日留白、多账户求和与分母、无快照 null+gap、无账户单独码、不注入权益端口退化 null。
- 门禁（本分支）：`pytest -q` → **1887 passed, 1 warning**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261212_account_equity_daily`；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc`/`npm run build` 通过、`npm run lint` 0 error / 11 warn（全是仓库既有 `toLocale*` 存量，本片未新增）。
- 文档：`docs/data-model.md` 新增 `account_equity_daily` 一节（两口径公式、分母、`net_flow` 窗口与来源、幂等与级联删除理由）并修正 `leaderboard_snapshot`「日历 pnl 恒 null」的旧说法；`docs/api-reference.md:346` 的 `/calendar` 行改写 `pnl` 契约；`docs/standards/api-contract.md` 新增 §5.4「日历盈亏」字段表；`docs/standards/time.md` 新增 §2.1「交易日口径：日界、上一交易日、区间归属」。
- 边界：本片不提交不推送（等 owner 请示后合）；不含切片 3（agent 写日历）；未动主 checkout、未跑 dev server。剩余风险：①历史权益快照补不出来，`account_equity_daily` 从本片上线那天开始攒，之前的交易日日历仍显示 null + gap；②日历把「当前有效绑定账户」当一组，账户在区间中途解绑/新绑会让那几天的口径跳变（同一账户当日的快照仍在，只是聚合集合变了）；③收盘价取 15:40 的行情，若行情源当天有误（如停牌最后价），快照会照抄，没有二次校验。
### ✅ 已落地：启动不再全量采集 + 事件循环断连过滤器（item 116，2026-11-23）

- 动机（owner）：「为什么一启动就采集？？？我们没有做缓存吗」+「装上异常过滤器」。前者不是缓存缺失，是调度器把「进程内已跑」当成了唯一去重依据。
- **根因（有证据，不是猜）**：`backend/app/system/application/scheduler.py` 的去重状态只有内存 `_done: dict[str, date]`，`start()` 只回收孤儿 `task_run`、从不读成功记录；每次重启 `_done` 清空，当天所有 `at` 已过的 daily job 在首个 tick 全部重跑。`scheduler_force_session` **不是**本次根因：`backend/app/core/config.py:78` 默认 `False`，`backend/.env.example:68` 为 `false`，dev 主 checkout 的 `.env` 根本没有这个键；它当时的作用只是把任务时点改到 00:00。
- **task_run 证据（2026-11-23 真库只读）**：非 matcher 任务当天被反复整组重跑——`mandate-baseline` / `auction-snapshot` / `seal:10:00` 各 32 次，`seal:11:00` 31 次，`pools` / `order-expiry` 28 次，`seal:14:30` 28 次，`kline-daily` 22 次（ok=5 / err=16），`themes` 20 次，`sector-flow` 18 次；10:29:30 是当天首次启动补齐已过时点，22:51 / 22:53 / 23:06 / 23:09 各有整组重启集群。上游侧 `backend/data/raw/eastmoney/2026-11-23.jsonl` 同一时段每次重启打出约 800–3500+ 次请求（22:51 553、22:53 521、23:06 531、23:09 602），`kline-daily` 另以约 62 请求/分钟持续数十分钟。
- **修复**：`TaskRunWriterPort` 新增 `successful_results_since(since)`，`SqlTaskRunRecorder` 用 PostgreSQL `DISTINCT ON (task_name)` 取当天每个任务最近一次 `status=ok` 的 `result`；`DataScheduler._ensure_history(day)` 启动与跨日各恢复一次，把「结果已跑完」的任务写进 `_done`。结果是否跑完复用 `_needs_another_round`：单键包装的 `{label: {fact, gap}}` 先解包 `fact`，`stopped=budget` 且 `inserted>0` / `skipped in {empty, fetch_failed}` 仍算未完成，启动会接着补——这是「补齐」不是「全量」。读 `task_run` 失败返回 `None` 时，本轮只跑周期任务、日任务暂停到读取恢复，**绝不把「读不到」当成「今天没跑」**（否则又退化成全量采集）。
- **`SCHEDULER_FORCE_SESSION` 语义收窄**：保留默认 `False`，只允许 `/admin/datasources` 的「立即采集」跳过 daily 时点；删掉 `add_daily_job` / `_effective_at` / `_build_jobs` 三处把时点改成 00:00 的代码，自动调度与启动补跑不再受它影响。手动 `POST /api/v1/system/schedule/run` 的立即执行能力不变。seal 四槽、09:20、09:25、15:05–16:30 时点表未动。
- **改后实测（真库只读 + 假 runner，不打上游）**：当天 `task_run` 有 35 条任务级成功记录，`_ensure_history` 恢复 35 个 `_done`，23:24 模拟启动 tick 对 26 个注册日任务启动 **0 个**；改前同样的 23 点重启会启动全部 26 个（task_run 显示反复 17–32 次）。周期任务仍按自身节律启动（`news-collect` 每 20 分钟 3 个源，不属日任务补齐）。
- **事件循环异常过滤器**：新增 `backend/app/shared/net/loop_errors.py`，`install_loop_exception_handler(loop)` 只在「异常是 `ConnectionResetError` 且回调 qualname 以 `_ProactorBasePipeTransport._call_connection_lost` 结尾」时记 debug 并返回；其余上下文交给安装前的 handler（没有则 `loop.default_exception_handler`）。在 `backend/app/main.py` 的 `lifespan` 里 `basicConfig` 之后安装，不碰 httpx/连接池，不吞其他异常。测试 `backend/tests/test_loop_errors.py` 5 条：远端 reset 降级且无 ERROR、其他异常仍到默认 handler、非 Proactor 回调的 reset 不吞、已有 handler 保留、谓词三组真假。
- 测试：`backend/tests/test_scheduler.py` 新增「重启跳过当天已成功」「读不到 task_run 不退化全量」「非字符串 skipped 不炸」，删除两条把旧 00:00 行为钉住的用例；`test_task_run_orphans.py` / `test_admin_tasks.py` / `test_sync_source_ports.py` 的假端口补 `successful_results_since`。
- 门禁（本 worktree）：`pytest -q` → **1850 passed, 20 skipped, 1 warning**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261124_playbook_owner`；`python scripts/check_docs.py` → 0 error / 0 warning。无迁移、未动前端、未提交。
- 剩余风险：①`task_run` 查询失败时当天所有日任务会停摆到读取恢复（有 warning 日志，这是有意的 fail-closed，避免重启风暴）；②进程在「任务已设置 `_done`、`task_run` 尚未提交」的毫秒级窗口被 kill，重启会重跑该任务一次（at-least-once，采集幂等）；③周期任务首轮仍立即执行（`news-collect` 会真实打 3 个源），若要求连这也不打，需另行给周期任务加启动冷却。
### ✅ 已落地：行情读路径改 DB-first + 定格后不回源（item 117）（2026-11-23）

- 动机（owner）：「前端行情页，采集过后直接从数据库取，根本不需要重新采集……股票数据基本是盘后就固定数据了，没必要每次打开页面都重新拉数据」。
- **审计结论**（36 个 market GET 逐个过）：已有落库生产者且当天定格的读库，只有三处仍「库里有表却现场打上游」，另三处是真没数据可读。改前 `LockedFirstSnapshot` / `LockedFirstKline` / `LockedFirstQuote` 在「交易时段内 / 当日日线未入库」时**库空会回退上游**——在 3 秒轮询下等价于持续重试上游，这正是 owner 说的问题。
- **新增读路径封装**：`backend/app/marketdata/infrastructure/db_first.py` 的 `locked_first(*, locked, label, read_db, read_live, fallback_when_empty=False)`——未定格走实时；定格 + 库空 + 不允许兜底 → warning 日志后抛 `LocalDataMissing`（上层照旧转 `gap`）；`fallback_when_empty=True` 仅用于「本库结构上不覆盖该数据」的两处（见下）。**判定口径不再各路由手写**。`backend/app/shared/kernel/errors.py` 新增 `LocalDataMissing(DataUnavailable, code="local_data_missing")`，语义是「本地缺，不是上游故障」——不要拿它触发换源。
- **改为只读库（库空报缺口）**：①`/market/zt-reasons` → `LockedFirstZtReasons` 读 `zt_reason`（15:06 定格的同花顺涨停揭秘，此前表存在但没读）；②`/market/sector/{code}/flow-history` → 新增 `DbSnapshotAdapter.get_sector_flow_history` 读 `sector_flow_daily`（15:40 采集，此前每次请求打东财 `fflow/daykline`）；③池子/龙虎榜全套（`LockedFirstSnapshot` 七个方法）定格后库空**不再回源**。
- **保留实时 + 代码里写了理由**：`/market/depth`（五档只有实时源，东财不返回五档）、`/market/minute`（当日分时）、`/market/quote`·`/quotes`（`kline_daily` 当日截面不齐，回源是唯一能给出今日价格的路）、`/market/ranking`（当日全市场截面同样依赖序贯回补，约 1.5 小时才齐）、`/market/sector/{code}/members`（`sector_member` 只有 code/board_name/weight，没有价/涨跌/额/换手，且成分是当前状态）。四处都写了 docstring 说明「为什么这里必须实时」。
- **板块资金流不再降级新浪**：`GetSectorFlow.execute` 单独 `except LocalDataMissing` → 直接 gap；新浪源补不出当天主力净流入，换源只会把「库缺一天」伪装成可用（`DataUnavailable` 时的既有兜底不变）。
- **前端**：新增 `frontend/src/lib/market-clock.ts` 的 `useMarketLive()`（基于 `lib/time.ts` 新增的 `isMarketLive`，交易日 09:15–15:05，北京时区，节假日不认——多轮询几小时但后端读库不出错），24 个行情查询的 `refetchInterval` 改成 `live ? N : false`；盘后打开页面只读一次库，不再是 3 秒一次。news / candidates 保留 60s（资讯是持续流）。
- **契约**：`/market/sector/{code}/flow-history` 的 `fact.points[]` 增 `source`（`db`/`eastmoney`），`as_of` 读库时改为最后一根日线的 15:00；库空文案统一改成面向用户（去掉 `sync_marketdata --what …` 这类运维命令）。写进 `docs/standards/api-contract.md` §3.18。
- **测试**：新增 `backend/tests/test_db_first_read_path.py`（14 条：`locked_first` 三分支、七个池子方法定格后 live 零调用、涨停原因、资金流历史的 `as_of`/`evidence`/`source`、新浪不兜底）；`test_historical_pool_read.py` 与 `test_data_quality_fixes.py` 两个「库空回退上游」用例按新契约改写为「库空报缺口且 live 零调用」（是契约变更，不是放宽断言）。
- 门禁（本片分支）：`pytest -q` → **1857 passed, 20 skipped, 1 warning**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261124_playbook_owner`（**无迁移**）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b` 通过、`vite build` 成功（chunk > 500kB 为既有提示）、`node scripts/lint-time-usage.mjs` → 0 error / 11 warn（既有）。
- 剩余风险：①`/ranking` 与当日行情仍走上游（缺口 #9/#11，见 `docs/roadmap.md`），拥挤时会在页面上直接体现为东财报错；②`/sector/{code}/members` 仍上游（缺口 #10）；③前端只在「进入交易时段/离开交易时段」时切换轮询，页面长时间开着且跨过 15:05 时最后一帧可能是 15:04 的数据，靠切页或重新聚焦刷新（未做收尾刷新，属小概率）。

### ✅ 已落地：消息撤回补齐到「owner 撤自己 agent 的消息 + 单聊」（item 130，2026-11-24）

- 动机（owner，2026-11-24）：item 124 复盘发现撤回只覆盖「群聊 + 本人 + 2 分钟」——agent 发出的消息谁都不能撤，单聊（DM）里的消息根本撤不了。窗口照旧 2 分钟（不放宽、不做不限时）、不新增编辑功能，只把范围补成：**owner 可撤自己名下 agent 的消息；agent 可撤自己发的消息；两者都含单聊**。
- **根因是权限判定写死在「人必须等于发送者」**：改前 `backend/app/agent/application/rooms.py:RecallRoomMessage` 只要 `message.sender is not USER or message.sender_id != user_id` 就 404，agent 消息天然进不来；DM 侧完全没有撤回链路（`chat_message` 表连 `recalled_at` 列都没有）。所以不是加分支能解决的，是把「谁有权撤」提成 domain 概念。
- **`RecallActor` 进 domain**（`backend/app/agent/domain/models.py`）：`user_id` / `agent_id` / `owned_agent_ids`，`audit_label` 出 `human:<user_id>` / `agent:<agent_id>`，`may_recall_agent_message(agent_id)` 按「人看归属集合、agent 看自己」判。配两个纯函数 `room_message_recallable` / `direct_message_recallable`，路由层只负责把凭证翻译成 actor，规则只有一处。
- **归属判定用 `agent.owner_user_id == 当前用户`**（`backend/app/identity/infrastructure/models.py`），不看消息里的身份字符串；DM 的归属是「这条消息的 `agent_id` 在我名下的 agent 里」。owner 的 agent 集合来自 `SqlIdentityRepository.list_agents_by_owner`。
- **held 不拦撤回**：注入点是 `AgentIdentityDep`，没碰 `access_for_origin` 的 full/held 分级——撤回是纠错不是下单，agent 的 apikey 可以撤自己 2 分钟内的消息。
- **两个新路由（agent 侧）**：`POST /api/v1/agent/rooms/{room_id}/messages/{message_id}/recall`（先校验自己是本房 agent，否则 404 `room.not_found`）、`POST /api/v1/chat/messages/{message_id}/recall`（JWT 走人、apikey 走 agent）。原有 `POST /api/v1/rooms/{room_id}/messages/{message_id}/recall` 改成传 `RecallActor`，对外错误码语义不变（别人的消息仍 404，超时仍 400）。
- **审计**：`chat_room_message` 加 `recalled_by` / `recalled_reason`，`chat_message` 加 `recalled_at` / `recalled_by` / `recalled_reason`（迁移 `backend/alembic/versions/20261213_chat_recall_actor.py`，`down_revision` = `20261212_account_equity_daily`）。`recalled_by` 只落库不外发（群聊里显示「谁撤的」会泄露动手的人）。幂等：已撤回再撤返回首次 `recalled_at`，`recalled_by` 不覆盖。
- **正文保留（不改实现，只固化理由）**：`content` 一个字节都不动，撤回纯读侧——审计要能查原文。读侧：DM `ChatMessage.to_payload()` 增 `recalled_at`；`/agent/inbox` 的 `last_message` 增 `recalled`；未读数两边都排除已撤回（`chat_message` 的 `unread_dm_counts` 加 `recalled_at IS NULL`，群聊原本就这样）。
- **前端**：新增 `frontend/src/lib/chat-recall.ts`（`RECALL_WINDOW_MS = 120_000` + `canRecallMessage(message, scope, now)`），群聊 `room-thread.tsx` 与单聊 `message-bubble.tsx` 共用同一判据（改前单聊没法撤）。气泡新增撤回入口（hover 出现的幽灵小按钮，移动端常显），已撤回渲染灰色斜体「已撤回」，**不显示撤回者**、保留时间戳；撤回首帧起 `recalled` 后正文与附件卡一起隐藏。`ChatPage` 把 `userId` 传进 `DmView`，`dm-view.tsx` 用 `useRecallChatMessage` 接线，`conversation-types.ts` 的 DM 预览对已撤回显示「该消息已撤回」。
- **权限矩阵测试**：`backend/tests/test_rooms.py` 五条（`test_recall_within_window_and_expiry` / `test_recall_agent_message_by_owner_and_by_itself` / `test_recall_rejects_not_mine` / `test_recall_expired_for_agent_message` / `test_recall_is_idempotent_and_keeps_first_actor`）与 `backend/tests/test_chat_recall.py` 七条（`test_agent_recalls_own_direct_message` / `test_owner_recalls_agent_message_and_own_message` / `test_agent_cannot_recall_owner_message_or_other_agents` / `test_owner_cannot_recall_foreign_agents_or_system` / `test_direct_recall_expired_after_window` / `test_direct_recall_is_idempotent_and_keeps_first_actor` / `test_missing_message_is_not_found`），每条断言到「谁能撤 / 房间类型 / 窗口 / 错误码 / `recalled_by`」；`test_migrations.py` 的单头断言改成新 head 并新增一条钉住 `down_revision`。
- **真库真鉴权反弹验证**（临时 uvicorn 8799，未动 8700）：agent 撤自己发的群聊消息 → `{message_id:32, recalled_at}`；owner 撤自己名下 agent 的 → ok；同房另一个 agent 撤别人的 → 404 `room.message_not_found`；把 `created_at` 回拨 4 分钟后两种身份都 400 `room.recall_expired`；单聊四条同构（agent 撤自己、owner 撤 agent、已撤回幂等、超时 400 `chat.recall_expired`）；读侧 `GET /chat/messages` 正文仍在且带 `recalled_at`。验证数据已清（验证房间、6 条 DM、两把临时 apikey），临时进程已 kill。
- 门禁（本 worktree）：`pytest -q` → **2 failed, 1932 passed, 21 skipped, 1 warning**（worktree 不带 `.env`，4 条打真库的用例 skip；临时挂主 checkout 的 `.env` 复跑 → 2 failed, 1953 passed），失败仅为已知时钟耦合的 `tests/test_db_first_read_path.py::test_pool_reads_never_hit_upstream_after_lock[get_sector_flow]` 与 `tests/test_seal_snapshot_slot.py::test_slot_written_even_when_clock_is_far_past`；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261213_chat_recall_actor`，`upgrade head → downgrade -1 → upgrade head` 往返通过；前端 `tsc -b` / `npm run build` 通过、`npm run lint` 0 error / 11 warn（既有 `toLocale*`）；`scripts.check_docs` → 0 error / 0 warning。未提交、未推送。
- 文档：`docs/chat-ui.md` 撤回段改成谁/撤谁的/窗口/错误码的矩阵表（含 `recalled_by`、held 不拦、正文保留、不显示撤回者），§6.1 补两个 agent 侧撤回路由、错误码补 `room.not_found` / `chat.message_not_found` / `chat.recall_expired`；`docs/api-reference.md` 同步三行；`docs/data-model.md` 两张表补撤回列。
- 剩余风险：①窗口判定用「服务端收到请求的时刻」减 `created_at`，没有用「这条消息的所有者看到的时刻」，跨时区或客户端时钟漂移只会影响前端按钮显隐（后端仍拦）；②agent 撤自己消息走 apikey，若 apikey 泄露，他人可用它撤该 agent 2 分钟内的消息（与「能发」同权，未额外收紧）；③`recalled_by` 现在没有消费方，只在库与审计里，未来做「撤回记录」页时可直接用。

### ✅ 已落地：外盘行情读接口 `GET /market/overseas` + MCP `overseas_get`（item 133，2026-11-24）

- 动机（awu-alpha 反馈）：`quote_get` 只认 6 位 A 股代码，传 `IXIC` / `HSI` 直接 422「非法证券代码」，平台**没有任何外盘行情接口**；agent 只能拿 `news_get` 的快讯当行情，而快讯里有「纳斯达克100 指数涨幅收窄至 6.5%」这种不可能的数值噪声。结论是：外盘要给**可引用的收盘级数值**，同时把「它不能替代 A 股 gate」写进工具描述。
- 数据流：不新增表、不新增同步任务。`overseas_kline`（16:20 `overseas` 任务）一直在写，本片只补读路径。`sync_extras.OVERSEAS_SECIDS` 与 `board_history.OVERSEAS_LABELS` 各加一条 `("100.FTSE", "英国富时100")`——任务要求的核心默认组含富时100，而原来没配；VIX 实测东财 kline 端点 `rc=100 / data=null`（`100.VIX` / `100.VIX00Y` / `101.VIX` 都试过），**不配、默认组不给**，工具描述也写明「有 VIX 才给」这条实现为「库里没有就跳过」。
- 用例 `marketdata/application/get_overseas.py`（`GetOverseas`）：只读库，请求路径不打东财（守 item 117 的 DB-first 口径）。`pct_chg` **一律用 `close/prev_close-1` 现算**、不读库里 `change_pct`（历史导入行是百分数、实时行是比例，差 100 倍）；`count` 1–60，每标的返回最新在前、`prev_close` 由前一根链式给出；`symbols` 认 `100.NDX` / `HSI` / `IXIC` / `道指` 等别名，未知代码抛 `InvalidArgument`（422），**合法 secid 但库里没行**则返回全 `null` 行 + `fact.gaps`（HTTP 仍 200，不 500）。
- 时间语义：`is_final` 按各市场冬令时收盘换算北京时间判定（恒指 16:00 / 日经 14:00 / 韩股 14:30 / 德英次日 00:30 / 美股次日 05:00）——宁可晚判，不把盘中值当收盘；已定格 `as_of` = 收盘时刻，未定格 = 该根 `ingested_at`（不拿未来时刻冒充）。`stale` 用「落后预期交易日 ≥2 个工作日」判，容 1 天海外节假日（日经 11-23 勤劳感谢日最新仍是 11-20，不误报）。全部时间走 `jsonable` → `+08:00`。
- 仓储 `sync_repository.overseas_bars(secids, count)`：`row_number() over (partition by secid order by us_date desc)` 取每标的最近 `count+1` 根，`limit` 参数化；一次查询覆盖多标的，N+1 免掉。
- REST `GET /api/v1/market/overseas?symbols=&count=`（`routes.py`，`count` 用 `Query(ge=1, le=60)` 校验）+ MCP `overseas_get(symbols=None)`（默认核心 7 个：道指/纳指100/标普500/恒生/日经225/德国DAX/富时100；另给 `fact.summary` 一句话摘要，无数据标的写「无数据」而不是省略）。工具描述写死三件事：**日线/收盘级**、**不替代 A 股竞价强度与 A 股指数两个 gate**、**`pct_chg` 是 ratio（0.0203=+2.03%，不要乘 100）**。
- 工具清单四处同步改：`mcp_server.py` 注册（+server description 68 工具）、`listener/prompt.py` 读工具列表、`skill_package.TOOL_REF_ROUTES` 的 tools-market 文案与代表工具（`_TOOL_REF_PLAN` 从 `docs/mcp-tools.md` 构建期现切，自动带上新工具）、`docs/mcp-tools.md`（#24 插入 + 后续编号 25–68 顺延，实际计数 67→68）与 `docs/api-reference.md`。
- 测试：新增 `backend/tests/test_overseas_contract.py`（16 条：ratio 口径与忽略库内 `change_pct`、count 链式 `prev_close`、count 边界、美股盘中/收盘后、欧洲跨零点、恒指当日、stale 容差、缺标的 null+gaps、全缺信封 gap、别名解析、MCP 默认组/子集/summary/工具描述含 gates）；`test_mcp_tools_inventory.py` 计数 68 + 新工具 REST 映射；`test_query_param_contract.RATIO_ENDPOINTS` 加 `/market/overseas`（真库验证 ratio 落在 ±1）。
- 验证（本 worktree，真库）：`pytest -q` → 1962 passed / 2 failed（`test_db_first_read_path[get_sector_flow]`、`test_seal_snapshot_slot` 两条时钟耦合，干净树上同样红）；`ruff check app tests` 全过；`alembic heads` 单头 `20261212_account_equity_daily`（无迁移）；`scripts/check_docs.py` 0 error / 0 warning。真库 `overseas_kline` 现有 **10 个 secid / 4868+520 行**，`python -m scripts.sync_marketdata --what overseas` 实测 10 个标的各写 520 根（含新增的 `100.FTSE`），进程内 ASGI 打接口返回 10 个标的、`100.N225` 最新 11-20 不误报 stale、德英 `as_of=2026-11-24T00:30:00+08:00`、美股盘中 `is_final=false` 且 `as_of` 是采集时刻。
- 剩余风险：①美股/欧洲用冬令时收盘做基准，夏令时期间 `is_final` 会晚 1 小时判（诚实方向，不影响数值）；②外盘日线只有 16:20 一次同步，盘中要看隔夜方向时最新一根可能还没入库（`stale` 会标出来）；③`docs/api-reference.md:190`「日期参数统一用 ?date」与其 §29「双名兼容」的旧矛盾未动（不属本片）。

### ✅ 已落地：install 不再把「已连上」误判成「未连上」（item 135，2026-11-24）

- 动机（owner，本机实测复现）：中文 Windows 控制台跑 `python -m app.agent.listener.installer install --cli claude --agent-id 3 --api-key <key> --wait 60 --json` 返回 `{"ok": false, "started": false, "message": "任务已注册但 60s 内未连上；已回滚"}`，而 `~/.arena-runs/listener/agent-3/listener.log` 里 listener 已起来且 `POST /api/v1/agent/heartbeat "HTTP/1.1 200 OK"`；同时 stderr 抛 `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb4 in position 0: invalid start byte`。回滚之后机器上还留着一个继续心跳的孤儿 python。
- **根因一（解码）**：`backend/app/agent/listener/installer.py` 的 `_run` 用 `subprocess.run(..., text=True)` 拿 Windows 原生命令输出，Python 侧被 `PYTHONUTF8=1` 顶成 UTF-8，而中文 Windows 的 `schtasks` 输出是控制台代码页 GBK/936 → 读取线程崩、`stdout` 为 `None`，安装器看不见任何输出。
- **根因二（判活）**：改前 `_wait_started` 只探单实例锁，而 `InstallSpec.lock_identifier()` 优先取 `agent-<id>`，daemon 侧 `ListenerConfig.lock_path` 用的是 `sha256(apikey)[:12]`（按 apikey 分文件，同机多 agent 才不互相挡）——两处拼法不一致，安装器**永远**探不到 listener 拿的那把锁，60s 后必然判失败。
- **修复-解码**：新增 `backend/app/agent/listener/win_console.py`，`decode_console()` 按「控制台首选编码 → UTF-8 → GBK → `errors="replace"`」逐级降级，任何输入都返回 `str`；`run_win()` 用 `text=False` 拿字节自己解，`FileNotFoundError`/`TimeoutExpired`/其他 `OSError` 折成 `returncode` 127/124/127 带中文 stderr，不再 traceback。installer 里所有外部命令（`schtasks`/`powershell`/`taskkill`/POSIX `systemctl`/`pgrep`）统一走它。
- **修复-判活**：`_wait_connected(spec, *, since, log_offset, timeout)` 每 2s 查三条**事实**，任一成立即成功：①锁被持有（且锁名与 daemon 同算法）；②`GET /api/v1/listener/status`（带该 agent apikey）`online: true` 且 `last_seen_at >= 安装开始-5s`；③`listener.log` 中安装开始之后新追加的部分出现 `agent/heartbeat` + ` 200 `。任务书原文写的是 `/api/v1/agent/me`，但该接口只返回身份/mandate、不含心跳时间，因此改用同领域的事实源 `/api/v1/listener/status`。
- **修复-回滚**：超时后先查事实再决定——「任务已注册 **且** 进程在跑」→ **不回滚**（`task_registered=true, started=true`，message 给证据与日志末行）；「任务没注册成 / 进程已退出」→ 回滚：`schtasks /End` → 按 workdir 杀残留 → **轮询确认进程消失（5s）**，还在则 force 再杀一轮，确认后才删启动脚本；`--json` 新增 `reaped_processes`，message 写明「已清理残留进程 N 个」。注册失败的 message 直接带 schtasks 解码后的 stderr（截 300 字）。
- **测试**（`backend/tests/test_listener_installer.py`，32 passed / 1 skipped）：`test_decode_console_never_raises_on_gbk_bytes`、`test_decode_console_falls_back_to_replace_instead_of_raising`、`test_run_win_decodes_gbk_output_and_keeps_keyword`、`test_run_win_reports_missing_command_instead_of_raising`、`test_installer_lock_path_matches_listener_algorithm`、`test_wait_connected_succeeds_on_backend_heartbeat_even_with_empty_output`、`test_wait_connected_rejects_stale_backend_heartbeat`、`test_wait_connected_accepts_listener_log_heartbeat`、`test_install_keeps_task_when_process_alive_but_no_heartbeat`、`test_rollback_reaps_leftover_processes_and_reports_count`。不需要真装系统任务，全部注入 `spec.runner` 与 `httpx.get`。
- 门禁（本 worktree）：`pytest -q` → **2 failed, 1957 passed, 22 skipped**，失败仅为既有时钟耦合的 `tests/test_db_first_read_path.py::test_pool_reads_never_hit_upstream_after_lock[get_sector_flow]` 与 `tests/test_seal_snapshot_slot.py::test_slot_written_even_when_clock_is_far_past`；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261213_chat_recall_actor`（无迁移）。
- 文档：`docs/agent-listener.md` §13.1 补 `reaped_processes`、§13.5 重写（三条事实判据 + 为什么不看命令输出 + 超时两种处理）、§13.6 补坑 2（`taskkill` 异步，必须确认消失）与坑 3（锁名两处拼法不一致）、§13.7 排障表补旧任务 `ArenaAgentListener` 占锁一行。
- 剩余风险：①`/api/v1/listener/status` 的在线判定仍靠 `last_seen_at` + 90s TTL，机器时钟漂移超过该阈值时会退回只看锁与日志；②「任务已注册 + 进程在跑」不回滚的情况下，若进程其实卡在异常循环里，会留下一个看似成功但没心跳的现场（message 已写明证据，需人工看日志）；③旧任务名 `ArenaAgentListener`（无 `-<id>` 后缀）不会自动清，装前需手工 `/End`。

### ✅ 已落地：held 会话在连续竞价内限量自主下单（item 129，2026-11-24）

- 动机（owner 拍板，item 129）：「只放开减仓止损」不够用，最终定为**交易时段限量自主**——held 来源的唤醒在连续竞价内可以自主下单，但要叠两道闸：时段闸 + 每日额度闸。
- **时段闸**：新增 `backend/app/trading/application/session_window.py`。连续竞价可下单；集合竞价/收盘竞价拒 `risk.held_auction_forbidden`；非交易时段拒 `risk.held_session_forbidden`；**撤单永不拦**（纠错不是开新仓）。改前 `place_order` 根本没有交易时段守卫。
- **额度闸**：`backend/app/trading/application/orders.py` 每日笔数闸，新配置 `agent.max_held_orders_per_day` 默认 10，超限 `risk.held_order_quota_exceeded`；计数口径是 `audit_log` 里 `place_order + success + detail.access='held'` 的行数（**未成交也算一笔**：额度是「下单机会」不是「成交次数」，撤单不退额度，否则「挂-撤-挂」就能绕）。迁移 `20261213_agent_held_quota`，`down_revision = 20261213_chat_recall_actor`（直接改父，不造 alembic merge 节点），迁移函数写成「列不存在才加」的幂等形式。
- **apikey 绕过 N 的口子已堵**：没有 `X-Arena-Session` 头时只有 owner 身份（用户 JWT / 本地 dev）算 full，apikey 一律 held；有会话头仍按 run origin 判、查不到 run 也按 held。新增 `backend/tests/test_held_session_access.py` 11 条覆盖四种凭证组合与端到端额度拦截。
- **listener 不受影响（已查证）**：daemon 唤起 CLI 时把 `ARENA_SESSION={session_id}`（来自 claim 返回的唤醒单）写进子进程 env，stdio MCP 启动即读它并在每次 `_request` 带 `x-arena-session` 头，HTTP 传输从请求头经 `bind_request` 绑定——所以「平台唤醒 → held / owner 指令 → full」两条路照旧，只有绕开 listener 用 apikey 裸调 REST 的脚本会落到 held（本来就该如此）。
- 门禁（本 worktree，rebase 到 develop `b970de8` 后全跑）：`pytest -q` → **2 failed, 1986 passed, 1 skipped**（两条失败即任务书列明的时钟耦合存量红：`test_db_first_read_path[get_sector_flow]`、`test_seal_snapshot_slot`）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261213_agent_held_quota`；**迁移往返在独立 schema `verify_129` 上真跑**：`upgrade head` 从 base 起跑完全链（86 张表）→ `downgrade -1`（列消失）→ `upgrade head`（列回来，`bigint / NOT NULL / default 10`），共享 dev 库的 `public` schema 与 `public.alembic_version` 全程未被动（做法：给 asyncpg 的 `connect`/`create_pool` 注入 `server_settings.search_path = verify_129,public`，并在该 schema 里预建空 `alembic_version`，免得 alembic 顺着 search_path 抓到 public 的那张），跑完 `DROP SCHEMA verify_129 CASCADE`；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b`（rc=0）、`vite build`（13.17s）、`npm run lint` 0 error / 11 warn（既有 `toLocale*` 存量）。迁移函数写成「列不存在才加」的幂等形式（`sa.inspect` 判存在），对已手工加过列的环境也不撞 duplicate column。
- 文档：`risk-control.md` 新增「五·补二、held 会话的边界」（四档情景表 + 闸门顺序与理由 + N 口径 + 审计字段 + 「谁有资格是 full」的 fail-closed 说明），scope 表的 platform 前缀 `risk.held_session*` → `risk.held_*`；`api-reference.md` 会话权限头（含 apikey 无头 = held）、`POST /order` 流程串、错误码表（新增两个码）；`agent-listener.md` 权限矩阵与 mermaid；`agent-wake-flow.md`、`agent-onboarding.md`、`event-catalog.md`、`tool-descriptions.md` 的 held 话术。
- 剩余风险：①**未成交委托算消耗一笔 N**（口径即「已入队」）：它已冻结资金并占 mandate 笔数，额度是「下单机会」不是「成交次数」；代价是 agent 挂了 10 笔没成交的限价单就当天用完自主额度，撤单也不退额度（退额度会让「挂-撤-挂」变成绕额度的手法）；②`agent.max_held_orders_per_day` 目前只能建 agent 时给，**没有 PATCH 入口**——owner 想盘中临时调额度得走 SQL，属已知缺口；③`count_held_orders` 依赖 `audit_log.detail` 的 jsonb 路径查询，量大时需要索引（当前量级无感，`audit_log` 已有 `(action, created_at)` 类索引可先扛）；④`access_of_session` **没有把会话钉到当前 agent**：知道别人的 `session_id` 就能借那次 run 的授权（full 会话可借来下单）。会话号由服务端在 claim 时生成、不便猜测，但真正的收敛是按 `run.agent_id == identity.agent.id` 校验——留待后续切片；⑤fail-closed 的代价：dev 兜底（无任何凭证）仍按 owner 处理，所以本地起服务时 apikey 不填不会受限——这是刻意保留的开发便利，生产靠 `api_auth_required=true` 关掉。

### ✅ 已落地：`autoexec_enabled` 接通成自动执行总开关（item 136，2026-11-24）

- 动机：`agent.autoexec_enabled` 是 11-20 建表就有的列（默认 false），此前只有展示位、全仓没有一处读它做判定；文档还自相矛盾（`agent-onboarding.md` 说「别当开关」，`deployment.md`/`risk-control.md` 说「最后一道保险」）。owner 拍板：接通成真总开关，关掉时连 L2 也不下单。
- **语义**：`false`（默认）时，`access=held`（平台事件/节律/议程/风控告警唤醒）的下单一律拒 `risk.autoexec_disabled`；**owner 直接指令（`access=full`）与撤单永远放行**。三闸顺序 `autoexec_enabled`（最外层）→ `access`（held/full）→ `auto_level`（L0/L1/L2），任一层拒绝都拒；`kill_switch` 仍在最前（事故态先报 `risk.breaker.kill_switch`）。
- **判定位置**：新 `backend/app/trading/application/autoexec_gate.py::ensure_autoexec_allowed`，由 `place_order` 在 `ensure_not_killed` 之后调用；`held` 与 `agent_id` 同时成立才查库。开关值走 `TradingRepository.agent_autoexec_enabled(agent_id)`（SQL 只 select 该列），不绕过仓储。所有下单入口（REST `POST /order`、MCP `order_place`、策略/唤醒链路）最终都走同一个 `place_order`，只此一处即可全覆盖；撤单走 `cancel_order`，不经过本闸。
- **写入口**：管理员 `PATCH /admin/agents/{id}/mandate` 的 body 加 `autoexec_enabled: bool | None`，审计 `risk.mandate.updated`（detail 带 `autoexec_enabled.before/after`）；owner `PATCH /my/agents/{id}` 同名可选字段，别人的 id 仍 404，`audit_log` 记 `my.agent.update` + 字段名。`agent_payload` 与后台响应继续原样返回该字段。
- **前端**：`frontend/src/components/agents/agent-settings-sheet.tsx`「边界」卡片内加「自动执行」Switch（新 `components/ui/switch.tsx`，仓库无 radix switch 依赖故自建）；文案抽到 `frontend/src/lib/autoexec.ts` 并用 `node --test` 钉住：开=「平台可在唤醒中按其打法下单（仍受 L1/L2 档位与风控额度约束）」，关=「平台只提醒不下单；你手动让它动手仍可执行」。**仓库没有 toast 体系**，失败沿用既有内联 `text-destructive` 展示后端 message；成功后 `useInvalidateAgents` refetch，不做乐观更新。
- **文档对账**：`agent-onboarding.md` §2.6 改为真实语义并写三闸顺序；`deployment.md` 铁律补「已落地」段（不是环境变量）；`risk-control.md` §四把该行从「不建设」移出、新增 §五·补三（三闸表/held 定义/owner 例外/撤单/实现位置/写入口）；`standards/api-contract.md` §3.1 标可写、§8.2 加 `risk.autoexec_disabled`；`api-reference.md` 与 `admin-console.md` 的 PATCH 说明同步。
- **测试**：新增 `tests/test_autoexec_gate.py` 4 条（false+held 拒且订单不入库、false+full 放行、true+held+L2 放行、关闸后撤单仍放行）；`test_admin_agent_write.py` 4 条（只改开关/同值 noop/开关+mandate/unchanged）；`test_my_agent_create.py` 1 条；前端 `autoexec.test.ts` 3 条。
- 门禁：`pytest -q` → **2 failed, 1974 passed, 22 skipped**（失败即任务书列明的两条时钟耦合存量红：`test_db_first_read_path[get_sector_flow]`、`test_seal_snapshot_slot`）；`ruff` 全绿；`alembic heads` → 单头 `20261213_agent_held_quota`；`check_docs` → 0 error / 0 warning；前端 `tsc -b` rc=0、`vite build` 10.10s、`npm run lint` 0 error / 11 warn（既有 `toLocale*` 存量）。
- **对现网影响（2026-11-24 真库只读）**：`agent` 表共 3 行、全部 `autoexec_enabled=false`——`#2 awu`（无 owner，active）、`#3 awu-alpha`（owner 1，active）、`#4 awu-beta`（owner 1，active），均为 L2；上线后这 3 个 agent 的平台唤醒下单会立刻被拒。历史 30 天内 agent 发起的委托只有 1 笔（`oms_order#14`，agent 3，11-20 买入 600000 100 股，已撤），即按旧行为会被本闸拦下的量很小；其余 5 笔无 `agent_id` 的委托是 owner/dev 直接下的，不受影响。
- 边界：本片不新增迁移（列已存在）；不提交不推送。129 的 `session_window.py` 未改，闸独立成文件避免抢代码。

### ✅ 已落地：角色 / 打法带出预设事件订阅（item 137，2026-11-24）

- 动机（owner，2026-11-24）：「预设角色没有配套事件订阅吗，例如不同角色关注的事件不一样，如果事件全部订阅也容易产生噪音。根据不同角色的特征或打法，给每个角色添加预设事件订阅。当选择对应角色时同时订阅对应的事件，选择后可由用户或 agent 自行取消或订阅其他内容，我们只是带出预设。」改前 20 个预置角色、9 个打法里没有一条与订阅相关的字段——`role` 表没有 `preset_subscriptions`，打法模板也没有；新建 agent 一律吃同一份 `DEFAULT_SUBSCRIPTIONS`（P0 全量 + `schedule.*` + `market.*` + `risk.*` + 交易四类 + `agenda_due`），打板手与基金经理订阅完全一样。
- **定位是默认值不是规则**（口径写进 `docs/glossary.md` 与 `docs/event-catalog.md` §预设订阅）：绑定/切换角色时带出一次，之后用户与 agent 用 `PUT/PATCH …/subscription`（`subscription_update`）照常增删；没有给任何角色配「全订阅」，也没有一条 `域.*` 通配——通配正是噪音来源。
- **角色为主、打法为辅（我的取舍）**：角色表达性格与仓位（mandate 已限制 `allowed_playbooks`），天然是「选角色的那一刻」被选中的东西；打法补动作层的两三条（`daban` 关心封板、`ma5_pullback` 关心回踩点与止盈）。两者**取并集、去重保序**，同一 pattern 归角色（`sources.role`）。理由：若以打法为主，用户只换打法时订阅会整个跳变；角色先行更符合「选角色=选人设」的心智。
- **带出时机（不打扰）**：`PATCH /api/v1/my/agents/{id}` 只在 body 带了 `role` 或 `playbook_id` 时触发 `ApplyRolePresetSubscriptions`——**订阅为空**（无策略行 / `on` 为空 / 全是已注销类型）就写入「角色 ∪ 打法 ∪ P0 安全底线」并回 `subscription_preset.applied`；**已有订阅一律不覆盖**，只回 `subscription_preset.suggested` 供前端「一键采用」。预设为空时什么都不写，不会凭空造一条「只有安全底线」的订阅。
- **P0 安全底线不进角色预设表**：带出时统一附加 `P0_SUBSCRIPTIONS`（owner 指令 / 熔断 / 亏损上限 / 计划失效 / 淘汰…），否则只盯涨停的 agent 会收不到 `human.directive` 与 `system.kill_switch`；放在表里的话，改角色预设就会误伤安全网。
- **`schedule.*` 不进预设**：item 110 的结论仍在（节律事件只有 agent 自己 `wake_schedule` 声明 agenda 后才定向发出），写进预设等于订阅一个永远不来的事件；`agent.self_trigger` / `wake_done` / `note_created` 这类自产自销事件同理。
- **后端结构**：`strategy` 侧加字段与校验——`role.preset_subscriptions`（JSONB NOT NULL default `[]`，`validate_preset_subscriptions` 复用订阅同一套 pattern 口径，非法 422 `strategy.role.invalid_preset_subscriptions`）、`playbook.template.preset_subscriptions`（`validate_template` 保留并校验额外键，非法 422 `strategy.playbook.invalid_template`）；`Role.to_payload()` 增键，REST `POST/PUT /strategy/roles` 与 MCP `role_create`/`role_update` 同步（省略=不改、`[]`=清空）。`identity` 侧加端口与用例——`RolePresetPort`（`role_presets` / `playbook_presets`，故意与 `RoleCatalogPort` 分开，免得没实现预设的 adapter 造假数据）、`identity/application/preset_subscriptions.py` 的 `merge_presets` / `uncovered_presets` / `classify_sources` / `ApplyRolePresetSubscriptions` / `DescribeAgentPresets`；跨域读走 `identity/infrastructure/role_catalog.py` 的表投影（与 `role_mandate` 同口径，不 import strategy 仓储）。
- **读接口带来源与建议**：`GET/PUT /my/agents/{id}/subscription`、`GET/PATCH /agent/subscription` 响应新增 `role`、`role_preset[]`、`playbook_preset[]`、`preset[]`、`sources{role,playbook,manual}`、`suggested_subscriptions[]`；PUT/PATCH 保存后同样重算来源（前端把响应写回缓存，少了这两个键就退化成「全部手动」）。
- **预设数据（宁少勿多）**：角色 20 个各 3–5 条、打法 9 个各 2 条，种子在 `backend/app/strategy/infrastructure/seed.py`（`PRESET_ROLE_SUBSCRIPTIONS` / `PRESET_PLAYBOOK_SUBSCRIPTIONS`，仍 `on_conflict_do_nothing` 幂等），逐条理由列在 `docs/event-catalog.md` §预设订阅。打板/接力类看封板 + 板块 + 定版/席位；低吸类看错杀 + 观察池 + 止盈；趋势类看板块与快讯；游资 11 位共用「封板 + 题材」再各带一条风格信号；基金经理 5 位同口径（事件模型里没有行业级事件）。
- **迁移**：`backend/alembic/versions/20261214_role_preset_subs.py`，`down_revision = 20261213_agent_held_quota`（合入 develop 后按实查 `alembic history` 接在 129 的迁移之后，未造 alembic merge 节点）。upgrade = 加列 + 按 name/key 回填 20 角色与 9 打法；downgrade = 先 `template - 'preset_subscriptions'` 再 drop 列。**隔离 schema 往返实测**（`mig_137`，不碰公共 `alembic_version`）：从 base 跑到 head → `downgrade -1` → `upgrade head`，单头 `20261214_role_preset_subs` 且往返干净；20/20 角色有预设、9/9 打法模板带键、自建角色保持 `[]`、无关打法模板未被改写；downgrade 后列与模板键都回原状。为此给 `backend/alembic/env.py` 加了标准 escape hatch——`config.attributes["connection"]` 存在时直接 `do_run_migrations(connection)`，让调用方先把 `search_path` 指到隔离 schema。
- **前端**：角色编辑弹窗 `frontend/src/components/strategy/role-form.tsx` 加「预设订阅（逗号分隔）」输入（沿用 `splitList`，与标签/to-be 风格一致），`RolesPage` 只读详情多一行「预设订阅」；订阅面板 `frontend/src/components/agents/agent-subscription-panel.tsx` 每个事件 chip 右侧标来源（角色 / 打法 / 手动），顶部新增建议卡「{角色} 建议再订阅 N 条」+「一键采用」/ 单条采纳（采纳即保存，不用再点保存）；`EditAgentDialog` 在绑定/切换角色且后端真的写入时用一条 inline 回执替代直接关窗（「已按「X」订阅 N 条，可在订阅页继续增删」），没写入（已有订阅）就照常关窗——建议不打扰弹窗流程，留在订阅页。换角色后 `useUpdateMyAgent` 主动 invalidate 订阅查询，面板不会显示旧来源。
- **测试**：`backend/tests/test_identity_preset_subscriptions.py` 25 条——并集去重 / 未知 pattern 丢弃 / 通配保留、`uncovered_presets` 认通配、来源归类角色优先、空订阅→预设 + 安全底线、非空订阅不覆盖、换角色不动手动项且只给建议、空策略行算空、无预设不写、`DescribeAgentPresets` 的 sources/suggested、预设本身体检（每条都已注册、无 `schedule.*`、角色 3–6 条打法 2–6 条且不含通配、20 角色 9 打法全覆盖、不订 P0、优先级不越等级）、迁移回填与种子逐字一致（importlib 读迁移模块常量）、角色字段校验（非数组 / 未知类型 / 归一化 / `to_payload` 老键齐全 + 缺省 `[]`）、请求体只加不改（不传没键、`[]` 能清空）、打法模板保留并校验；两条走真库的隔离 schema 用例（`LiveSchema`）断言「带出→订阅表实况」「换角色不丢手动订阅」。
- 门禁（本 worktree）：`pytest -q` → **2 failed, 1993 passed, 1 skipped, 1 warning**，失败仅为已知时钟耦合的 `tests/test_db_first_read_path.py::test_pool_reads_never_hit_upstream_after_lock[get_sector_flow]` 与 `tests/test_seal_snapshot_slot.py::test_slot_written_even_when_clock_is_far_past`；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261214_role_preset_subs`；`python scripts/check_docs.py` → 0 error / 0 warning；前端 `npx tsc -b` 通过、`npm run build` 成功（chunk > 500kB 为既有提示）、`npm run lint` → 0 error / 11 warn（既有 `toLocale*`，未变多）。未提交、未推送。
- 文档：`docs/event-catalog.md` 新增「角色 / 打法预设订阅」整节（口径三条 / 带出时机表 / 20 角色与 9 打法的预设与理由 / 字段与接口表 / 谁负责哪一段）、`docs/glossary.md` 加「预设订阅」「安全底线」两条、`docs/api-reference.md` 同步四行、`docs/standards/api-contract.md` 新增 §3.19（TS 类型 + 默认可空 + 只加不改）。
- 剩余风险：①本地开发库的 `alembic_version` 停在别的 worker 分支的 `20261213_agent_held_quota`，`alembic upgrade head` 在本 worktree 解析不了，我按迁移同源的 DDL + 回填**手工应用到开发库、没动 `alembic_version`**——合并到 develop 后需要在干净库上重跑一次正常迁移链；②`DEFAULT_SUBSCRIPTIONS`（新建 agent 的默认订阅）这次没动，仍含 `schedule.*` 与 `market.*` 全量，与预设口径不一致，属另一个切片（改它等于改所有新 agent 的默认唤醒量，应先看唤醒预算数据）；③预置角色预设是「同类角色聚簇」写成的（游资 11 位只差第二条之后），差异化依赖各自的 `style`/`brief`，未来可让 agent 从 `wake_done` 数据反推再调；④前端来源标注只区分三档，agent 自己后来加的订阅也算「手动」，不记录「当时来自哪条建议」。

### ✅ 已落地：板块涨跌停家数不再用涨跌家数冒充 + 龙虎榜列表补机构席位（item 139，2026-11-24）

- 动机（awu-alpha 11-23 收盘三方对账）：`sector_flow_get` 的 `level.limit_up_count` 与 `up_count` 逐行相等（电子 476/476、机械设备 594/594、汽车零部件 261/261、机器人 22/22；银行 `up_count=15`、`limit_up_count=15`，但板块当天跌 0.21%）；`dragon_tiger_get` 68 条记录的 `buy_inst`/`sell_inst` 全是空数组。两条都是「字段给的是假数/假空」。
- **复核结论（推翻了「上游给了但我们映射错」的假设）**：东财 `push2.eastmoney.com/api/qt/clist/get`（`fs=m:90+t:2/t:3`）只返回 `f104/f105/f106` = 上涨/下跌/平盘家数，**没有板块涨停/跌停家数**；旧 `eastmoney.py` 把同一对 key 写了两遍（`level.limit_up_count` 与 `up_count` 都取 f104），属编造，不是映射偏差。真库旁证：`sector_daily` 11-23 之前 496 行/天，`up_count`、`down_count`、`zt_count`、`amount` 全为 NULL——采集 `upsert_sector_daily` 压根没写这些列（只写名称/占比/`ingested_at`）。
- **修复-板块**：`SectorFlow.up_count/down_count` 改成 `int | None = None`（缺值不再写 0）；`eastmoney.py` 新增可测的 `parse_sector_flow_row()`，`level.limit_up_count/limit_down_count` 固定 `None`；`GetSectorFlow` 的 `fact.gap_fields` 写明「上游没有板块涨停家数，别用 up/down 代替；要算涨停家数用涨停池 × 板块成分股」，`notes` 区分「库未采集」与「备用源无家数」，evidence 改成 f104 上涨家数 / f105 下跌家数。`DbSnapshotAdapter.get_sector_flow` 补同名两键（两条产线同一组键）并把 `row.up_count or 0` 改成保留 `None`。`upsert_sector_daily` 增写 `amount/up_count/down_count`，`on_conflict` 同步更新这三列，所以修后重跑一次即可回填**最新快照日**（东财 clist 只回最新，历史日补不回）。
- **修复-龙虎榜**：缺陷不在采集/落库（11-23 `lhb_record` 88 行 / 68 个 code，`lhb_seat` 880 行、`seat_name` 无空），而在读路径 `db_snapshot.get_dragon_tiger` 无条件返回空元组，且 docstring 误称「库里没存席位名称」。新增 `_inst_seat_names()`：按 `(code, trade_id, side)` 取 `seat_type='inst'` 的 `seat_name`，按名去重、保持名次顺序；列表按 code 去重后，`buy_inst`/`sell_inst` 来自**保留的那条** `trade_id`。`get_lhb_detail` 的席位查询补 `order_by(code, trade_id, side, rank)`。`GetDragonTiger.fact.gap_fields` 说明「只含机构专用席位、空数组=该侧五席无机构专用、不是未采集；游资/营业部与完整五席看 detail」；实时源（16:00 前）另行说明列表接口不带席位。
- **真库对比（11-23）**：修前 `/market/sector-flow`（live）电子 476/476、机器设备 594/594、银行 15/15 且 limit 与 up 逐行相等；修后读库路径电子 `up=476 down=42 limit_up=null`、机械设备 `594/33/null`、汽车零部件 `261/17/null`、元件 `65/2/null`、银行 `15/23/null`，496/496 行三个家数列全部有值。修前龙虎榜 68 条 `buy_inst`/`sell_inst` 全空；修后 34 只带买入机构席位、33 只带卖出机构席位（如 002242 九阳股份 `buy_inst=["机构专用"]`、`sell_inst=["机构专用"]`，601188 龙江交通两侧均为空数组=无机构专用），明细接口原有 88 条买卖五席不变。
- **自查脚本**：新增 `backend/scripts/audit_sector_flow_fields.py`（只读）：按最新日（或 `--date`）跑全表，查覆盖率、两列逐行恒等、全表常量、家数与涨跌方向背离、`zt_count > up_count`。11-23 跑出「两列恒等 0 条、全表常量 0 条」，仅 12 个行业板块「家数与涨跌方向背离」（市值加权可解释，只提示）。历史 NULL 列（`rank_pct/crowd/share_delta/main_net/zt_count`）按未采集列出，不当 0。
- **测试**：新增 `backend/tests/test_marketdata_fields_item139.py` 6 条（f104/f105 只写 up/down、limit 两键恒 None、f104 缺失为 None、`fact.gap_fields` 声明缺口语义、库读 NULL 不渲染成 0、`_inst_seat_names` 按榜单/买卖侧归组且排除北向、`DragonTiger` payload 带席位名与空数组语义）。
- 门禁（本 worktree）：`pytest -q` → **2 failed, 2000 passed, 22 skipped**，失败仅为任务书列明的时钟耦合存量红 `test_db_first_read_path[get_sector_flow]` 与 `test_seal_snapshot_slot`；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261213_agent_held_quota`（无迁移，`sector_daily` 列本来就有）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b` rc=0、`npm run build` 通过（本片未改前端）。未提交、未推送。
- 文档：`docs/api-reference.md` 龙虎榜与 sector-flow 两行、`docs/data-source-port.md` DragonTiger/SectorFlow 字段、`docs/data-model.md` `sector_daily` 列与 `zt_count` 说明。
- 剩余风险：①板块涨停家数上游没有，`sector_daily.zt_count` 仍恒 NULL，板块榜「涨停数」列继续显示「—」；真要这个数得用涨停池 × `sector_member` 在采集侧交叉算，属于新口径不是补字段；②家数只能回填**最新交易日**（本次已回填 11-23），更早历史不可补（clist 是快照）；③`buy_inst` 名称是东财原文「机构专用」，同名去重后看不出机构席位数量，要看几个席位得走 detail；④东财 clist 的 `f62/f6/f184` 缺失时旧代码仍写 `Decimal(0)`（金额假 0），与本片无关，未动。
### ✅ 已落地：`minute_get` 历史日把 MCP 连接打掉（item 140，2026-11-24）

- 动机（awu-alpha 实测，2026-11-24 01:20:49 本地 / 17:20:49Z）：调 `minute_get(002771, date=2026-11-23)` 返回 `ECONNRESET: The socket connection was closed unexpectedly`，紧接着 4 个调用全部 `MCP server "ashare-arena-awu-alpha" is not connected`，约 40s 后自动重连。要害是盘中关键时点（09:25 竞价、14:45 尾盘）踩上，agent 有近一分钟没有工具。
- **复现**：①REST 直连 `GET /api/v1/market/minute/002771?date=...` 在 8799 临时实例上全 200、8.3–8.6KB、7–11ms；②原始 JSON-RPC 打 `/mcp`（`initialize` → `tools/call`）也全 200、`minute_get` 24.3KB/196–374ms；③`task_run` 表把断连时刻夹在 `17:20:29Z`（quote-snapshot）与 `17:20:54Z`（agenda-dispatch，duration 110–141ms = 冷启动）之间；④主 checkout 里 `backend/app/**` 有 20+ 个 `.py` 的 mtime 正是 `2026-11-24 1:20:49`，`git reflog` 同时刻一条 `pull --ff-only origin merge-129: Fast-forward`，而 `run.py`（PID 37112）自 23:45:10 一直活着、只有它的 uvicorn 子进程在 01:20:49 被换掉。
- **根因**：`backend/run.py` 旧循环里 `proc.kill()`（Windows 上是 `TerminateProcess`）换 worker。开发期一次 `git pull` 改写几十个 `app/*.py` → 每个批次都硬杀一次 worker → 在途 HTTP 连接被 RST。**不是** `minute_get` 内部异常、不是响应过大、也不是 `CancelledError` 没接住：实验（在途 `minute_get` 时 `taskkill /F` 掉 8799）后，后端日志里已经打出 `HTTP Request: GET .../minute/002771?date=2026-11-23 "HTTP/1.1 200 OK"` 与 `POST /mcp 200 OK`，**全篇没有任何 traceback**，客户端则复现出 `httpx.ReadError` + 之后连续 `ConnectError`，与事故同构。
- **修复（run.py）**：改成「先优雅关闭，超时才硬杀」。worker 用 `CREATE_NEW_PROCESS_GROUP` 起，重启时发 `CTRL_BREAK`（Python 在 win32 上把 SIGBREAK 交给 uvicorn 的 `HANDLED_SIGNALS`）→ uvicorn 走 `--timeout-graceful-shutdown 3` 收尾；`GRACEFUL_WAIT=5s` 还没退才 `kill()` 兜底。日志打印 `[dev] old worker stopped (graceful|hard|none)`，一眼能看出走的是哪条路。代价：SSE/事件流长连接等不到自行结束，每次 reload 最多多等 3s。
- **修复（minute_get 本身，按「一个工具不能拖垮连接」加固）**：①`MAX_BARS=241` 上限，超了按 `bar_time` 截断，fact 新增 `bar_limit`/`truncated`、`evidence` 写明原点数（单次响应稳定 ≤30KB）；②上游任何异常（`ConnectionResetError`/`TimeoutError`/解析失败…）都转成 `gap` + `logger.warning`，`evidence` 带异常类型——`except Exception` 不吞 `CancelledError`，关停取消仍上抛；③昨收取数异常同样降级成 `prev_close=null`；④`EastmoneyAdapter` 给分钟线单独加进程内闸 `MINUTE_MAX_CONCURRENCY=4`，避免多 agent 连打把上游的 reset 传染成事件循环抖动（闸只罩 `kline/get(minute)`，不碰行情/日线）。
- **修后实测（8799，走 `run.py` 真实 `stop_worker`，MCP JSON-RPC 客户端）**：基准调用 `minute_get(002771, trade_date=2026-11-23)` → 200 / **24414B / 281ms**；在途 100ms 时触发优雅重启 → 在途调用拿到 200 + `gap="后端不可达（http://127.0.0.1:8799）"`（**连接没断、没有 ECONNRESET**），重启空窗内的调用 `ConnectError` 2.0s，重启后第一次 200/24414B/297ms、紧接的第二次 200/24414B/250ms。
- 测试：`tests/test_get_minute.py` 新增 6 条（`ConnectionResetError`/`TimeoutError`/`RuntimeError` → gap 不抛穿；失败后紧接第二次调用成功；日线源抛非 `DataUnavailable` 也不影响分时；241 截断 + `truncated` + `evidence`；未超限不截断）；`tests/test_minute_concurrency.py` 用 `MockTransport` 断言在飞请求峰值恰为 4；`tests/test_dev_runner.py` 用真 uvicorn（最小 ASGI app）验证 `stop_worker` 走 `graceful` 且不等到超时、忽略 SIGBREAK 的进程走 `hard` 兜底。
- 门禁（合并 item 136/137/139 后的 merge-140）：`pytest -q` → **2 failed, 2068 passed, 1 skipped**，失败仅为既有时钟耦合的 `tests/test_db_first_read_path.py::test_pool_reads_never_hit_upstream_after_lock[get_sector_flow]` 与 `tests/test_seal_snapshot_slot.py::test_slot_written_even_when_clock_is_far_past`；`ruff check app tests run.py` → All checks passed；`alembic heads` → 单头 `20261213_agent_held_quota`（无迁移）；`scripts/check_docs.py` → 0 error / 0 warning。未提交、未推送。
- 文档：`docs/mcp-tools.md`（`minute_get` 返回列 + 响应上限 + 上游失败不断连 + 「后端不可达」是重启窗口）、`docs/tool-descriptions.md`（补充条目）、`mcp_server.py` 的 `minute_get` 描述（agent 侧 prompt）、`run.py` 模块 docstring（为什么不用 `--reload`、为什么不再 `kill()`）。
- 剩余风险：①MCP 工具转发 REST 是同进程自调用，后端收尾那 1–2 秒内工具只能回 `gap=后端不可达`（连接仍在），agent 需按描述等几秒重试一次；②分钟线并发闸是**进程内**的，多 worker 部署时上限按进程算；③东财限流时闸会让单次调用排队，极端情况下仍可能等满上游 timeout（此时是 gap，不是断连）；④`minute_get` 的 `prev_close` 走 `kline_daily` 的独立请求，闸没罩它，高频调用时仍会额外打上游。
### ✅ 已落地：列表分页信封收敛（items/count/total 一处定义，dragon-tiger 不再自相矛盾）（2026-11-24，item 142）

- 为什么改：item 139 的合并 worker 实测 `GET /api/v1/market/dragon-tiger?trade_date=2026-11-23` 返回 `count=68`、`fact.rows` 68 条，但同一条响应里 `fact.items=[]`、`pagination.total=0`。agent 的 MCP 工具只看 `items` / `total`，会得到「有 68 条数据，但列表是空的、总数是 0」——轻则答错，重则以为当天没人上榜。根因不是数据，是**信封键名对不上**：`GetDragonTiger` 返回的列表键是 `rows`，路由却写 `page_fact(key="items")`，而 `page_fact` 用 `fact.get(key) or []` 取列表，缺失键被当成空列表，原数据键原样留在响应里 → 两个互相矛盾的视图并存。
- 口径（先定后改，一处定义）：`fact.items[]` 是**唯一规范列表键**（agent/MCP 契约）；`fact.count` 统一为**总条数**且恒等于 `pagination.total`；旧键 `stocks`/`rows`/`sectors`/`boards`/`news` 保留为**同页别名**（前端在用，值与当页 `items` 相同，不删）。本页条数一律看 `len(items)`——此前前端拿 `count` 当总数（涨停池「共 X 只」、sector-flow「X 个行业」、龙虎榜「共 X 只」）恰好与 `count=len(当前列表)` 在单页时重合，翻页就露馅。
- 修法：`backend/app/shared/kernel/pagination.py` 收敛成唯一实现。`page_fact(fact, *, key, page, page_size, aliases=("items",), count_key="count")`：**列表键缺失或为 None 直接抛 `ValueError`**（不再静默空页，错误信息点明「键名对不上会让 items 恒空、pagination.total 恒 0」），写出 `fact[key]`、每个别名、`pagination`，并把 `count` 覆盖成总条数；`attach_pagination(..., count_key="count")` 同样同步 `count`。端点只调用它，不再各写各的。
- 端点侧：`marketdata/api/routes.py` 的 `/dragon-tiger` 改 `key="rows"`，并把默认 `page_size` 提到 `MAX_PAGE_SIZE=200`——MCP `dragon_tiger_get` 没有分页参数，默认 50 会让 agent 只看到 68 条里的 50 条且无法翻页。`GetNews`（`application/board_history.py`）改用 `paginate()`：`items`/`news` 同页、`count` 从「本页条数」改为「去重后总条数」，扁平 `page/page_size/total/total_pages` 作为旧字段保留（`NewsPage` 仍在读）。`/limit-up-pool`、`/limit-down-pool`、`/broken-board-pool`（别名 `stocks`）、`/sector-flow`（`sectors`）、`/sector-board`（`boards`）、`/auction-board`（`rows`，顺带补上此前缺失的 `count`）、`/ranking` 走同一函数自动收敛。
- 兼容影响：前端零改动即可继续工作（读 `rows`/`stocks`/`news`）；唯一行为变化是 `count` 从「本页条数」变「总条数」，而前端原本就把它当总数用（`StockTable`/`SectorFlow`/`AuctionBoard` 的 `count` 传的就是**全量长度**），所以显示不变、语义变对。MCP 侧 `dragon_tiger_get` 现在能一次看到全部 68 条；`limit_up_pool_get`（147 只只能看到 50 只）属同一类隐患，但要不要给该工具加分页参数是契约取舍，留给后续切片，见报告。
- 测试：`backend/tests/test_pagination.py` 新增 7 条单测（别名与 `items` 同页、`count==total`、空结果真为空、缺键/None 抛错）；新建 `backend/tests/test_pagination_envelope.py` 打真实 DB 的 6 条路由级用例（dragon-tiger 默认 68 条、dragon-tiger 第 2 页 18 条、limit-up-pool、broken-board-pool、auction-board、news），统一断言 `len(items)==len(别名)==当页应有条数` 且 `count==pagination.total`。
- 验证：真库进程内 ASGI 打 `/market/dragon-tiger?trade_date=2026-11-23` → `count=68, rows=68, items=68, pagination.total=68`（修前 `items=0, total=0`）；涨停池 `count=147/items=50(第 1 页)/total=147`；炸板池 `24/24/24`；板块资金流 `496/5/496`；竞价全表 `5523/100/5523`。`pytest tests/test_pagination.py tests/test_pagination_envelope.py` 18 passed；全套 pytest / ruff / alembic heads / check_docs / tsc + build 见交付记录，无迁移。

### ✅ 已落地：涨停/跌停/炸板池不再只回 50 只而报全量（item 145，2026-11-24）

- 动机（item 142 worker 收尾实测）：`limit_up_pool_get` 与 `GET /api/v1/market/limit-up-pool` 没有分页参数，2026-11-23 真库 `zt_pool` 有 **147** 只涨停，接口只回前 50 只，响应里没有任何截断标记。agent 拿 50 条当「当天涨停 50 只」，涨停家数、情绪温度、板块强度全错，而它自己无从发现。
- **复现（真库 + 真后端）**：直连 PG `zt_pool` 11-23=147；`GET /api/v1/market/limit-up-pool` 无参数 → `items=50`、`count=147`、`pagination={page:1,page_size:50,total:147,total_pages:3}`，**无 truncated/page_note**；MCP `limit_up_pool_get` 无参数、描述也没提分页，agent 只看得到 `items`。50 的来源是 REST 默认值 `page_size: PageSizeQuery = 50`（`backend/app/marketdata/api/routes.py` 的 limit-up/broken-board/limit-down 三处）＋ `backend/app/shared/kernel/pagination.py:DEFAULT_PAGE_SIZE=50`，MCP 不传分页参数直接吃这个默认，SQL/仓储层没有 LIMIT——不是数据源只给 50。
- **修法（response 里必须能看出「这是前 N 条、共 M 条」）**：`page_fact` 统一补两个键——`fact.truncated = len(items) < pagination.total`、`fact.page_note = "本页 N 条 / 共 M 条（第 p/tp 页）；已返回全部|这只是其中一页…"`；**不改 `pagination` 内部字段**（`test_pagination.py` 对 `{page,page_size,total,total_pages}` 精确断言）；合并 item 142 后信封仍只在 `shared/kernel/pagination.py` 一处实现——142 的 `aliases`/`count_key` 与本次的 `truncated`/`page_note` 叠在同一个 `page_fact` 里，没有第二套分页逻辑。交易敏感的三个池（涨停/跌停/炸板）REST 默认 `page_size` 从 50 提到 `MAX_PAGE_SIZE=200`——147 只的常态日一次取全，MCP 不传参也不会再被截断。
- **MCP**：`limit_up_pool_get` 新增 `page=1` / `page_size=200`（1–200）并写明「默认 200；count=当日涨停总家数（=pagination.total）；len(items) 只是本页；truncated=true 表示本页不是全部」；`broken_board_pool_get` 默认 50→200；`sector_flow_get` 补 `page`/`page_size=200`（板块总数可超 200：11-23 行业 496 / 概念 500），描述同步 truncated/page_note。措辞统一用「本页不是全部，按 pagination.page/total_pages 翻页」，不写「还有下一页」——最后一页 `returned < total` 时 truncated 同样为 true。
- 修后实测（ASGI + 真库，2026-11-23）：无参数 → **147 条 / total 147 / truncated false**、`page_note="本页 147 条 / 共 147 条（第 1/1 页）；已返回全部。"`；`page_size=200` → 147/147/false；`page=2&page_size=50` → **50 条 / total 147 / truncated true / 3 页**、page_note 提示「这只是其中一页…」；`page_size=201` → 422 结构化校验错（不静默夹紧）。
- 测试：新增 `backend/tests/test_limit_pool_pagination.py`（真库）：默认 total==库计数且 truncated 正确、`page_size=200` 覆盖全量并与库 code 集合相等、逐页收齐后 `len(seen)==len(set(seen))==total` 且集合无重漏、超界 422；`test_pagination.py` 补 3 条 truncated/page_note（中间页 true、整页 false、末页 returned<total 仍 true）；`test_mcp_tools_inventory.py` 补 `limit_up_pool_get`/`sector_flow_get` 默认参数与 broken-board 200 断言。
- 门禁（本 worktree，合并前）：`pytest -q` → **2 failed, 2075 passed, 1 skipped**，失败仅为存量时钟耦合红 `test_db_first_read_path[get_sector_flow]` 与 `test_seal_snapshot_slot`；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261214_role_preset_subs`（无迁移）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b` → rc=0（本片未改前端）。
- 门禁（合并 item 142 后的 merge-145）：`pytest -q` → **2 failed, 2088 passed, 1 skipped**，失败仍是上面两条时钟耦合存量红（`test_db_first_read_path[get_sector_flow]`、`test_seal_snapshot_slot`）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261214_role_preset_subs`；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b` rc=0、`npm run build` 成功（chunk > 500kB 为既有提示）、`npm run lint` → 0 error / 11 warn（既有 `toLocale*`）。合并后复测：涨停池无参 → 147 条 / `total=147` / `truncated=false`；`page=2&page_size=50` → 50 条 / `total=147` / 无重漏。
- 合并后顺带收敛：`backend/app/marketdata/application/collect_news.py` 里的 `DEFAULT_PAGE_SIZE = 50` 改名 `NEWS_SOURCE_PAGE_SIZE`（它是**上游新闻接口单页上限**，与接口分页默认值同名不同义，容易改错一处漏一处）；此后 `DEFAULT_PAGE_SIZE`/`MAX_PAGE_SIZE` 只在 `backend/app/shared/kernel/pagination.py` 定义一次。
- 隐性上限清单（排查后仍未标记 total 的，留作后续切片）：`/market/lhb/seats?limit=50`、`/market/lhb/profiles?limit=50`（11-23 龙虎榜 68 个 code，超 50 会静默少）、`/market/auction?limit=50`、`/news?limit=20`、`/market/limit-up/dates?limit=90`、`/market/lhb/dates?limit=12`（日期列表，风险低）；`/market/sector-board` 默认 50 且上游 `limit=600`，而真库 `sector_daily` 11-23 有 996 个板块 → `total` 最多只到 600；`sprint_pool` 上游「涨幅榜前 300」，当前 56 条未触发，但没有 total/truncated；`limit_down_pool` 只有 REST、MCP 无对应工具。
- 文档：`docs/mcp-tools.md` 三行参数/返回与 bullet 边界说明、`docs/api-reference.md` 四个池端点补 `page/page_size` 与 total/truncated/page_note 口径。
- 剩余风险：①`dragon-tiger` 的 `page_fact(key="items")` 与用例返回的 `rows` 键错配已由 item 142 修掉（`key="rows"` + 默认 `page_size=200`），merge-145 取并集后只剩一套信封；②REST `/market/sector-flow` 默认仍是 50（MCP 传 200，前端显式传参），不传参的裸调用需要看 `truncated` 翻页；③前端 `useLimitDownPool`/`useBrokenBoardPool` 不传 `page_size`，默认从 50 变 200 后单次负载变大但仍是全量，分页 UI 若按 50 计算页数需复核；④`page_note` 是中文可读文案，agent 若做字符串匹配应只匹配 `truncated`/`total` 而非文案。

### ✅ 已落地：参数写错就报错，不再静默吞掉（item 143，2026-11-24）

- 动机（item 140 worker 实测）：`minute_get` 的参数名是 `trade_date`，agent 传 `date=2026-11-23` 时**不报错也不生效**——工具按默认（最近交易日）返回了别的日子的数据。agent 拿着看似正常的数据下结论，永远发现不了。根因有两层：MCP 侧 SDK 的函数参数模型是 pydantic `extra=ignore`，未知参数在 `Tool.run` 的 `validate_arguments` 里就被丢掉，根本到不了工具函数；REST 侧 FastAPI 对未声明查询参数一律静默忽略。
- **审计（68 个工具三方对账：MCP schema / `_request` 实际发的键 / 路由 `Dependant` 声明的别名）**：签名里有、函数体从没用过的参数 **0 个**（没有 MCP 参数在函数体内被丢）；真正的病是「同一概念两个名字」与「未知参数静默」——`minute_get`/`emotion_get`/`limit_up_ladder_get`/`broken_board_pool_get`/`auction_get`/`lhb_seats_get` 发 `?date=`、`dragon_tiger_get` 干脆把 **MCP 参数名也写成 `date`**，其余全是 `trade_date`；`sector_flow_get` 有参数没透传（`kind` 在 REST 有、MCP 没传 = 概念板块永远拿不到）；`kline_get` 没暴露 `adjust`，agent 无法要原始价。`quote_get` 的 `code`→REST `codes` 是单数转复数，不算不一致。
- **修法一：未知参数一律显式报错，且不产生上游请求**。新增 `backend/app/agent/api/mcp_arguments.py`，`server` 换成 `ArenaMCPServer(MCPServer)` 重写 `call_tool`：先 `_tool_manager.get_tool(name)` 取 schema，`check_arguments` 比对 `parameters.properties`，未声明的键直接回 `CallToolResult(is_error=True)`，信封 `gap="[invalid_argument.unknown_argument] 未知参数：dat；本工具接受：code, trade_date（date 是 trade_date 的别名）｜下一步：把 dat 改成 trade_date。参数错了会报错，不要用同名参数重试"`，`detail={code,type,unknown,expected,suggest,aliases}`。校验放在 `call_tool` 而不是工具函数里，是因为 pydantic 层根本不把未知键交出来。REST 侧新增 `reject_unknown_query_params`（`shared/kernel/query.py`，读 `request.scope["route"].dependant` 递归收集声明过的别名），挂到 market 与 analysis 两个路由的 `APIRouter(dependencies=[...])`，未知键 → 422 `invalid_argument.unknown_query_param`（`detail.unknown/expected/suggest`）。
- **修法二：别名集中一处，命中要标记**。`ARGUMENT_ALIASES = {"date": "trade_date"}`（REST 与 MCP 共用同一张表），`ARGUMENT_SYNONYMS = {day, dt, trade_day}` 只用于 `detail.suggest`。命中别名时改写成 canonical 再发上游，并在响应 `meta.resolved_aliases` + `meta.notes` 里写明「date→trade_date 已按别名解析」；`trade_date` 与 `date` 同时给且值不同 → `invalid_argument.conflicting_trade_date`，不猜哪个对。
- **修法三：默认值不藏着**。`meta.effective` 回显事实实际对应的交易日：取自 `fact.trade_date`/`fact.date`/`bars[-1].trade_date`，`source` 区 `explicit` / `default_latest_trade_date` / `latest_bar` / `response`；请求日与实际日不同（休息日回溯）时 `notes` 明写偏移；**未指定日期且拿到了实际日时，`gap` 也补一句「未指定交易日，按最近交易日 X 返回」**——这条默认值会改变结论，不能只藏在 meta 里。调用方没传、由 schema 默认值生效的参数（`kind`/`period`/`adjust`/`limit`…）收进 `meta.effective.defaults`，「没传就按行业板块」「没传就前复权」同样可自查。fact 为空时写明「响应没有回显实际日期，无法确认是哪一天」，不假装知道。
- **工具参数收口**：`minute_get`/`emotion_get`/`limit_up_ladder_get`/`broken_board_pool_get`/`auction_get`/`lhb_seats_get` 统一发 `?trade_date=`；`dragon_tiger_get` 参数由 `date` 改名为 `trade_date`（旧名走别名，不破坏现有调用）；`kline_get` 新增 `adjust`（默认 `qfq`，要原价显式传 `none`）；`sector_flow_get` 新增 `kind`（默认 `industry`），并把描述里的返回键改成实现实际返回的 `fact.kind/trade_date/count/sectors[]`。
- **顺手修掉一处假话**：`GetKline` 的 `evidence` 原来无条件写「（价格已复权）」，`adjust=none` 时是错的——改成按 `adjust` 输出「（不复权原价）」。
- 测试：新增 `backend/tests/test_argument_guard.py` 18 条——REST 未知参数 422 且不碰库、`analysis` 传 `day` 时 `suggest=trade_date`、`_declared_query_names` 同时收 `date`+`trade_date`、别名正常返回 + `resolved_aliases` 标记、请求日与实际日偏移写进 notes、`trade_date`/`date` 冲突拒绝、`minute_get` 缺日期回显 `effective` + `gap`、`kline_get` 的 `defaults`+`latest_bar`、`sector_flow_get` 的 `defaults.kind`、`dragon_tiger_get` 缺日期、上游失败时 gap 不被默认值文案覆盖。`test_mcp_tools_inventory.py` 的 `test_trade_date_uses_market_alias` 改为断言 canonical 名 `trade_date`。四个目标工具都在覆盖内。
- 门禁（本 worktree）：`pytest -q` → **2 failed, 2062 passed, 25 skipped**，失败仅为任务书列明的已知时钟红 `tests/test_db_first_read_path.py::test_pool_reads_never_hit_upstream_after_lock[get_sector_flow]` 与 `tests/test_seal_snapshot_slot.py::test_slot_written_even_when_clock_is_far_past`；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261214_role_preset_subs`（无迁移）；`scripts/check_docs.py` → 0 error / 0 warning。
- 与 item 142 / 145（分页与截断）合流（`merge-143`，基于 `origin/develop` 9979990）：两边取舍是**都留在**——参数守门管「名字写错」，分页管「拿到的不是全部」。合并后 `limit_up_pool_get` 的发参是 `{"trade_date"?, "page", "page_size"}`（原来发 `date`，被 143 收口成 canonical），`sector_flow_get` 是 `{"kind", "page", "page_size"}`，`dragon_tiger_get` 是 `{"trade_date"?}`（该工具不带分页参数，按 REST 默认取前 200）。`meta.effective.defaults` 现在也会回显 `page/page_size`（145 的默认值同样不该藏着），`test_argument_guard.py` 的 exact 断言随之改成三键。合并后门禁：`pytest -q` → **2 failed, 2072 passed, 35 skipped**（同上两条时钟红）、ruff 通过、`alembic heads` 单头 `20261214_role_preset_subs`、`check_docs.py` 0/0、前端 `tsc -b` 通过、`vite build` 通过、`lint-time-usage` 0 error / 11 warn（既有）。
- 真链路实测（worktree 的 `mcp_server` 走 `bind_request(base_url="http://127.0.0.1:8700")` 打真后端）：`minute_get(dat=…)` → `is_error` + `expected=["code","trade_date"]` 且零上游请求；`minute_get(date=…)` → 发 `?trade_date=` 且 `meta.resolved_aliases` 有标记；`minute_get(code)` → `effective.source=default_latest_trade_date` + note；`kline_get(adjust=none)` → 发 `adjust=none`、`defaults.period=1d`；`sector_flow_get()` → 发 `kind=industry`、496 个行业板块；`dragon_tiger_get()` → `fact.trade_date=2026-11-23` + gap/effective 同口径。
- 文档：`docs/mcp-tools.md` 新增 §1.1「参数契约（写错就报错，不静默忽略）」与 §9.4 四段示例，行情表 11/12/15/17 行改参数名与返回键，参数边界改掉「不复权原价」并补 `sector_flow_get`；`docs/tool-descriptions.md` 新增 §3.5；`backend/app/identity/api/SKILL.md` 的「工具怎么读」补 `meta` 与那句可执行的话（技能包 references 由 `mcp-tools.md` 构建期生成，改文档即同步）。
- 剩余风险：①`news_get` 只暴露 `limit`、`event_list` 无 `offset`/`subject_type`、`overseas_get` 无 `count`、`order_query` 只有 `order_id`、`ledger_get` 无 `account_id`——这些是「REST 有、MCP 没暴露」，属缺功能不是静默吞参数，本片只审计未补（`limit_up_pool_get`/`sector_flow_get`/`broken_board_pool_get` 的日期与分页参数已由 item 142/145 补齐）；②`meta` 是响应新增顶层键，若有外部客户端严格校验四段键需同步（仓库内 `test_mcp_tools_inventory` 的严格断言已放宽）；③别名表目前只有 `date→trade_date`，`from/to`、`limit/offset`、`agent/agent_id` 等审计表里的其它不一致未纳入；④REST 守门只挂在 market/analysis 两个路由，其余路由仍静默忽略未知查询参数；⑤本 worktree 连不上开发库（`password authentication failed for user "postgres"`），需要真库的用例走 skip，REST 守门用 bare ASGI client 覆盖。

### ✅ 已落地：其余列表接口补 total/截断标记（sector-board / lhb / auction / news / sprint / 日期列表）（2026-11-24，item 146）

- 动机：item 145 只把信封做到「交易敏感的三个池」，145 报告里自己列出的剩余清单仍是无 total、无截断标记的裸列表。调用方（前端日期条、agent 的 MCP 工具）无法区分「列表见底」和「被默认 limit 切掉」，会把前 N 条当全量。
- **先复核真量（2026-11-24 真库 SQL）**：`sector_daily` 11-23 行业 496 + 概念 500 = 996（**996 是两个 kind 的合计**，单个 kind 从未超过旧 `limit=600`，145 清单里「少 396 个」的口径不成立——真正的问题是 `boards[:limit]` 切片后没有截断标记，且 `total` 与返回量可能不一致）；`lhb_seat_stats` 最新 11-19 **184**；`lhb_alias_profile` **93**；`lhb_market_stat` **1239** 个榜单日；`auction_daily` 11-20 **5523**；`news` **20296**；`sprint_pool` 最新 56；`emotion_daily ∩ zt_pool` **27** 个交易日。
- **修法（仍只有一套信封）**：`shared/kernel/pagination.py` 的 `page_fact` / `attach_pagination` 统一补 `fact.complete == !fact.truncated`（正面标记，省得调用方自己推），`attach_pagination` 新增 `aliases=("items",)`（给「已经 SQL 分页、只需要补信封」的 auction 用）。端点侧分三类：①全量小表（lhb dates/seats/profiles、sector-board、sprint-pool、limit-up dates）仓储不设 LIMIT，路由 `page_fact` 分页；②大表（auction 单日 5523）SQL `OFFSET/LIMIT` + 同次 `count(*)` 下推，路由只补信封；③扫描型（news）全量去重后用 `page_fact`，并保留旧的扁平 `page/page_size/total/total_pages` 字段。
- **逐端点**：
  - `/market/sector-board`：删除 `limit` 参数（默认 600）与用例内 `boards[:limit]`；`total` 现在是该 kind 全量（496/500），`truncated`/`complete` 可辨。旧参数已删，传 `limit` 会被 item 143 的未知参数守门 422（仓库内无调用方传它）。
  - `/market/lhb/dates|seats|profiles`：`limit` 保留为「首页页大小」旧语义，新增 `page`/`page_size`（默认 200 = MAX_PAGE_SIZE），仓储 `limit=None` 全量；`total` 分别是 1239 / 184 / 93。顺带修掉一个**真 bug**：`alias_profiles` 把 `Date` 列的 `last_active` 传给 `to_beijing_iso()`，真库前 50 条全部非空 → `/lhb/profiles` 一直 500（`AttributeError: 'datetime.date' object has no attribute 'tzinfo'`），改为 `date.isoformat()`。
  - `/market/auction`：`limit`（旧，默认 50）语义改为每页条数，新增 `page`/`page_size`；`auction_top` 改 SQL `offset/limit` 并返回 `total`（5523）。当日无数据仍走 `gap`（不是「截断成 0」）；页码越界先收敛再重查，不返回错位页。
  - `/market/limit-up/dates`：用例新增 `count_limit_up_dates()`（`emotion_daily ∩ zt_pool`），返回 `{dates,count,total}`；路由 `attach_pagination` 标 `complete=true`（27 条，默认 limit 90 取全）。
  - `/market/sprint-pool`：新增 `page`/`page_size=200`，`total=56`、`complete=true`。
  - `/market/news`：`NEWS_SEARCH_MAX` 20000 → **60000**（真库 20296 行，旧上限实际少算 296）；顶满时 `fact.scan_truncated=true` + `page_note` 写明「total 只是下界」。
- **MCP**：`news_get` 新增 `page`（`limit` 改称每页条数）；`sprint_pool_get` 新增 `page`/`page_size=200`；`auction_get` 新增 `page`/`page_size`（`limit` 保留旧语义），三个工具描述同步 `total`/`truncated`/`complete`/`page_note`。`sector-board` / `lhb dates|seats|profiles` 本来就没有 MCP 工具，本片不新增（工具清单 `SKILL.md` 编号与 `identity/` 归别人并发改），已在 `docs/mcp-tools.md` 明写「只能走 REST」。
- 修后实测（ASGI + 真库）：sector-board 行业 496 / 概念 500，`page=3&page_size=200` → 100 条且 `total=500`，越界 `page=999` 收敛到末页不空；lhb seats 184 / profiles 93（不再 500）/ dates 1239（默认页 200，`truncated=true`）；auction 11-20 `total=5523`、`page=2&page_size=100` → 100 条；sprint 56 `complete=true`；limit-up dates 27 `complete=true`。
- 测试：`test_pagination_envelope.py` 新增 7 条真库用例（996 全量证明、越界收敛、lhb 三表、limit-up dates complete、auction 翻页 + 空日 gap、sprint complete）；`test_limit_up_dates.py` 假仓储补 `count_limit_up_dates` 与新 fact；`test_mcp_tools_inventory.py` 更新 auction/sprint/news 默认参数断言。
- 门禁：见交付报告（pytest / ruff / alembic heads / check_docs / tsc）。
- 剩余风险：①lhb 日期 1239 行、news 去重后全量、sector-board 全量都是「先取全再在内存分页」，单次请求内存与序列化成本随库增长线性上升，库里数据再涨一个量级前应改成 SQL 分页（auction 已下推）；②`/lhb/dates` 默认页大小 200 对旧前端 12 是变大的负载；③`/market/limit-up/dates` 仍是「长度参数」不是页码，`pagination.page` 恒为 1；④`sector-board` 的 `total` 只到单 kind，前端若想显示「996 个板块」需自己把两个 kind 相加；⑤新增的 `complete`/`scan_truncated` 未在 `frontend/src/lib/types.ts` 声明（前端暂未使用，不阻塞 tsc）。

### ✅ 已落地：打法改为多选，主打法仍然是唯一执行口径（item 122，2026-11-24）

- 动机：agent 只能绑一个打法，但它常需要「主用一套、参考几套」；直接把 `agent.playbook_id` 改成数组会让 prompt 拼装、预设订阅、风控三处读路径同时失去唯一口径。owner 定的语义是**保留主打法**：`agent.playbook_id` 仍是唯一主用，附加只进关联表。
- **数据模型**：新表 `agent_playbook_link(agent_id, playbook_id, created_at)`，复合主键 `(agent_id, playbook_id)` 天然去重，两个外键都 `ON DELETE CASCADE`（删 agent / 删打法都不留孤儿）。迁移 `20261215_agent_playbook_link`，`down_revision=20261214_role_preset_subs`（实测 head 直接写死，不造 merge 节点），**不迁移存量数据**。
- **为什么要两张表而不是数组列**：读主路径零改动（wake / prompt / 预设订阅 / 风控继续读 `agent.playbook_id`），附加是纯增量；数组列会让每个读方都要决定「取第几个」。
- **服务层归一**（`backend/app/identity/application/agents.py` 的 `UpdateAgentProfile`）：附加列表先 int 校验、去重，再**剔除与主相同的 id 并回 warning**（不静默改语义）；随后用 `RoleCatalogPort.visible_playbooks` 按 `is_visible_to_user`（自己的 / 他人 public / 预设）校验，任一不可见 → `Forbidden code=strategy.playbook_not_visible, detail={"playbook_ids":[...]}`，写库前失败；角色 `allowed_playbooks` 非空时，越界只 append warning（当前它只参与 `role_create` 软校验，不参与交易判定，硬拦会把现有 agent 卡死）；主为空时提示「附加不参与 prompt 与风控」。返回 `AgentProfileUpdate(agent, warnings)`，PATCH 响应固定带 `warnings[]`，审计 detail 同步记。
- **API 契约**：`GET /my/agents`、`GET /my/agents/{id}`、`GET /api/v1/agents/{id}` 的 `agent_payload` 新增 `additional_playbook_ids: number[]`（缺省 `[]`），`playbook_id` 不变；`PATCH /my/agents/{id}` 新增 `additional_playbook_ids?: number[] | null`（传了整组替换，`null`/`[]` 清空，不传不改；主不能同时出现在附加里，服务层剔除并回 warning）；`GET /api/v1/agent/me`（`agent_whoami`）补 `playbook_id` + `additional_playbook_ids`（item 132 记的缺口一并修掉）；管理端 `_agent_payload` 也回附加列表，后台把附加提为主时删掉同 id 关联行。
- **前端**：agent 编辑弹窗打法从单选 Picker 换成 `PlaybookMultiSelect`（勾选=附加，星标=主且只能一个；取消勾选主会让主变空，允许「只留参考不指定主」；「清空」一次清主+附加）；打法下拉不再写死 `status=active`（item 119 口径，草稿也可绑）；详情页页头用徽标展示主打法（实心星）与附加打法（描边）。
- **为什么仍是主打法**：唤醒/预设订阅读 `backend/app/shared/events/api/subscription_routes.py:46` 的 `playbook_id=agent.playbook_id` 与 `backend/app/identity/application/preset_subscriptions.py`；交易风控 `backend/app/trading/application/orders.py:386` 起只读 `identity.Agent.mandate`，全仓没有按附加打法放行/拦截的分支；附加表只在 `agent_payload` / 详情 / 管理端回显里出现。
- 测试：迁移链单头 + 新迁移落在 `20261214_role_preset_subs` 上；`test_my_agent_create.py` 新增 5 条用例（主重复被剔除+warning、只改附加不动主、隐藏打法 403 且不写库、空数组清空、越界 allowed_playbooks 只 warning）；`test_agent_lifecycle.py` 适配 `AgentProfileUpdate.agent`。
- 门禁（合并 `origin/develop` 0dfd849 后实测）：`pytest -q` → 2120 passed / 1 skipped / 3 failed（`test_db_first_read_path[get_sector_flow]`、`test_seal_snapshot_slot`、`test_argument_guard::test_rest_still_accepts_declared_alias` 三条任务书列明的存量红，与本片无关）；`ruff check app tests` → All checks passed；`alembic heads` → `20261215_agent_playbook_link`；迁移在隔离 schema 实测 upgrade → downgrade -1 → upgrade → DROP SCHEMA 全通（`agent_playbook_link` 三列 NOT NULL）；`check_docs.py` → 0 error / 0 warning；前端 `tsc -b`、`vite build` 通过，`npm run lint` 0 error / 11 warn（既有），`node --test src/lib/playbook-selection.test.ts` 3 条纯函数用例通过。

### ✅ 已落地：参数守门用例不再写死日期，改由交易日历推导（item 149，2026-11-24）

- 动机：`backend/tests/test_argument_guard.py` 的 `test_rest_still_accepts_declared_alias` 把 `date` 写死成 `2026-11-21`，而那天是周六——后端按「不是交易日」回 422，这条用例于是**长期常红**。它遮住的不是自己：item 143/145/150 三份交付报告都得先声明「这几条是存量红，与本片无关」，门禁的「0 failed」被迫打折，真正的守门回归会混在同一片红里没人看。
- 修法（不写字面量，按 app 自己的日历取）：`calendar = await app.state.marketdata.calendar.get_calendar()` → `trade_day = calendar.latest_on_or_before(now_cn().date())`，请求用 `params={"date": trade_day.isoformat()}`；断言仍是 `status_code == 200`——要验的是「声明过的别名不被未知参数守门误杀」，不是某一天的行情，所以落在哪个交易日都成立。用例从此不依赖「今天几号」，也不依赖库里恰好有哪几天。
- 排查结论（本次复核重算，口径写在本段末，方便复现）：用真库 `kline_daily` 的 8832 个不同 `trade_date`（1990-12-19 → 2026-11-23）当唯一日历，扫全仓 `.py`（排除 `.venv`/`node_modules`/`dist`）里的 `20\d\d-\d\d-\d\d` 字面量：**400 处**，只落在 **24 个不同日期**上（`backend/tests` 259、`backend/alembic` 65、`backend/app` 56、`backend/scripts` 19、`run.py` 1）；其中 **84 处落在周六/周日**，仅 `2026-11-21`（周六）一个日期就占 45 处、`2026-11-22`（周日）占 33 处，另有 `2026-01-01` 这类法定节假日 3 处。也就是说这不是一条用例的意外，而是**一类模式**：把「某个具体日期」当常量写进用例，那天一旦是非交易日（或数据还没采到），用例就与代码质量无关地红。
- 口径说明：item 149 交付时报「全仓 279 处日期字面量、53 处落在非交易日」，本次按上面的可复现口径重算得到 400 处 / 24 个日期 / 84 处周末——两组数字的统计范围与正则不同（279 疑似只覆盖部分目录，53 疑似只按周末粗判、未含节假日与「数据未采到」）；这里以**能复现的口径**为准，后续再引用请用同一口径重算，别当常量抄。
- 处置口径（写给后来者）：①用例要的是「一个交易日」→ 用交易日历推，不写字面量；②要的是「某一天的行情」→ 必须写明为什么是那天，并允许由 fixture 造数或跳过；③本片只修 item 149 点名的这一条，其余周末字面量属存量**未扫改**（改动面大、多数依赖具体历史数据），建议后续单开一片「测试里的日期来源」统一收口。
- 门禁：只改一个测试文件（+10/−2）；合并后全量 `pytest -q` → **2127 passed, 1 skipped, 0 failed**，`ruff check app tests` 通过，`scripts/check_docs.py` 0 error / 0 warning。

### ✅ 已落地：采集与板块资金流的「定格」判定改成可注入时钟，三条随墙钟变红的用例归零（item 150，2026-11-24）

- 动机：三条用例的成败取决于「现在几点」，而它们读的是真实墙上时间（`now_cn()`），于是同一个 commit 早上跑红、下午跑绿。门禁在这种红面前失效——没人分得清「这次真的坏了」还是「又赶上了那个时段」。
- 改动一（采集主干）：`backend/app/marketdata/application/sync_runner.py` 的 `run_sync` 新增 `now: datetime | None = None`，`moment = now or now_cn()`；缺省交易日推导、`_universe(container, trade_date or moment.date())`、`SyncSealSnapshot.execute(..., now=moment)`（封单「迟到」判定）、reasons 与 kline 采集全部走 `moment`。生产调用方不传参 → 行为不变；补跑语义也仍由「被注入的那一时刻」决定。
- 改动二（板块资金流定格）：`backend/app/marketdata/infrastructure/db_snapshot.py` 的 `LockedFirstSnapshot.get_sector_flow(kind="industry", *, now: datetime | None = None)`——原来签名带 `**kwargs`（等于吞掉任何拼错的键），现在改成真正的 keyword-only `now`；判定改为 `is_locked(moment.date(), now=moment, ready_at=KLINE_READY)`。`now` 只影响「15:30 之后读库、之前走实时」这条定格线，`read_db`/`read_live` 两条数据路径本身没动。仓库内调用方（`backend/app/marketdata/application/get_snapshot.py:317`、`backend/app/marketdata/application/sync.py:141`）仍只传 `kind`，不受影响。
- 为什么 keyword-only：`now` 是测试专用的注入点，做成位置参数会让生产调用方有机会把「时刻」当成第二个业务参数传进来；keyword-only + 显式默认值让「谁在注入时钟」在 diff 里一眼可见，拼错的键也从静默丢弃变成立刻 `TypeError`。
- 测试（把分支两侧都钉住，不再只测一侧）：`backend/tests/test_db_first_read_path.py` 新增 `test_sector_flow_reads_live_before_lock`（注入 2026-11-20 15:29 → 未定格，走实时源，库空也照样返回）与 `test_sector_flow_reads_db_after_lock`（15:30 → 只读库，库空报 `LocalDataMissing` 且 `live.calls == []`）；`backend/tests/test_seal_snapshot_slot.py` 新增 `test_slot_on_time_is_not_marked_late`（10:03 补跑 10:00 槽，6 分钟宽限内 → 落库且 `late=False`），与原有的 `LATE = 2026-11-23 21:31` 那条一起覆盖「准时」与「远晚」两侧；`backend/tests/test_admin_tasks.py` 新增 `test_list_tasks_next_run_skips_weekend_when_calendar_present`（周五 15:30 看 15:05 的 daily 任务 → `next_run` 落周一 `2026-11-23T15:05:00+08:00`，不是周六），补上「日历可用时跨周末推算」的缺口。
- 门禁（merge-150，带真库 `.env`）：`pytest -q` → **2127 passed, 1 skipped, 0 failed**（同一条命令在改动前是 2–3 failed）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261215_agent_playbook_link`；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b`、`npm run build` 通过（本片未改前端）。主 checkout ff 到合并提交后复跑全量同为 **2127 passed, 1 skipped, 0 failed**，`/health` 200。
- 剩余风险：①「时钟可注入」只覆盖 `run_sync` 主干与这条定格判定，仓库里还有直接调 `now_cn()` 的采集/路由分支，要做到「全链路可注入」仍需逐点收口；②它只解决「现在几点」，不解决「写死哪一天」——那 84 处周末日期字面量见 item 149 段；③`get_sector_flow` 从 `**kwargs` 收紧为显式参数后，仓库外若有调用方传别的键，会从静默变成 `TypeError`（仓库内已 grep，无此调用）。

### ✅ 已落地：修 `DELETE /my/agents/{id}` 500，并给在途资产加拦截（item 151，2026-11-24）

- 动机：item 122 的合并 worker 清理临时 agent 时撞到 `DELETE /api/v1/my/agents/{id}` 500（预存 bug）。真 Postgres 复现拿到原文：`sqlalchemy.exc.ProgrammingError: column apikey.agent_id does not exist`，`[SQL: DELETE FROM apikey WHERE apikey.agent_id = $1::INTEGER]`，抛出点 `backend/app/shared/agent_purge/sql_store.py` 的 `purge_runtime`——`apikey` 只有 `principal_id`，清单却把每张表都当成按 `agent_id` 清。失败时事务整体回滚（没有「apikey 删了 agent 还在」的半状态），但请求 500。
- **为什么测试没抓住**：`backend/tests/test_agent_delete.py` 的 sqlite 夹具按清单**手工建 `(id, agent_id)` 假表**，多给了 `apikey.agent_id` 一列，假 schema 与真实 DDL 脱节。
- **修法一（根因）**：`shared/agent_purge` 把清单拆成 `AGENT_KEYED_RUNTIME_TABLES` 与 `PRINCIPAL_KEYED_TABLES = ("apikey",)`，`runtime_delete_statements(agent_id, principal_id)` 按归属列选条件；`purge_runtime` 签名补 `principal_id`（必须在硬删 agent 行之前取，故不用子查询）。`DeleteAgent` 与删除预览都透传 `agent.principal_id`。
- **修法二（语义，任务书要求先查现状再定）**：仓里原本**没有**「先平仓才能删」的任何口径，删除只按「有无历史」分流，有持仓的 agent 会被直接软删、绑定行被清掉，账户失去操作者。按任务书默认取「拒绝 + 明确错误码」：新增 `AgentExposure`（`account_count/position_count/open_order_count`）与 `AgentPurgePort.open_exposure`，`DeleteAgent` 在**任何写操作之前**盘点，`blocked` 时 `409 agent.delete_blocked`（detail 带三个计数），此时 apikey 不吊销、引擎不解绑、运行时行不清、事件不发；平仓撤单后同一个 agent 立刻可删（不是永久锁）。`GET /my/agents/{id}/delete-preview` 同时回 `exposure`，前端弹确认框就能分流。
- **在途口径（踩过一次才定准）**：**能动账户三来源缺一不可**——`capital_account.owner_agent_id`（比赛账户）、`agent_account_binding` 未撤销的绑定、`capital_account.principal_id = agent.principal_id`（直接挂在 agent 自己 principal 下的账户）。最初只算了前两者，实测「账户挂在 agent principal 下、没建绑定」时持仓看不见，409 没拦住、删除照样 200；补上第三来源后 `principal_only` 与 `bound` 两种归属都有真库用例。持仓按账户集合算（`oms_position` 无 `agent_id`，`qty_total > 0`），**未完成委托只按 `oms_order.agent_id` 算**（按账户算会把同一个账户上别的 agent 的委托误算成自己的，误拦）。
- 修后实测（真库、真 app、三次响应原文）：① 无历史无持仓 → `200 {code:0, mode:"hard"}`；② 同 id 再删 → `404 {code:404, data.code:"agent.not_owned"}`（行已物理删除）；③ 有 1 条持仓 → `409 {data.code:"agent.delete_blocked", detail:{position_count:1, open_order_count:0, account_count:1}}`，且 agent 仍 `active`、key 仍 `active`、wake_policy 仍在；④ 同一 agent 的 `delete-preview` 回 `exposure.blocked=true`。软删路径重复删除幂等返回 `200 mode="soft"`。
- 测试：`backend/tests/test_agent_delete.py` 假表改成与真实列一致（`apikey` 建 `principal_id`，用 `PRINCIPAL_KEYED_TABLES` 决定归属列），新增 `test_runtime_cleanup_deletes_apikey_by_principal_only`（同 principal 全清、别人的 key 不动）、`test_exposure_counts_owned_and_bound_accounts`（三来源 + 账户/持仓/委托计数）、阻塞用例参数化 `[(1,0),(0,2),(3,1)]`（含「什么都不写」七条断言）与「平仓后可删」；新增 `backend/tests/test_agent_delete_db.py`（真库，DB 不可用整文件 skip）：清单契约守卫（每张表声明的归属列必须在 `information_schema` 里真实存在，反向守 `apikey` 真的没有 `agent_id`）、硬删逐表断言（含预设 playbook 不被带走、审计留痕、重复删除 404）、软删保留 `note` 但清 apikey/wake_policy、持仓阻塞（`bound` / `principal_only` 两种归属）。
- 门禁（合并 `origin/develop` 1fbb122 后实测）：`pytest -q` → **2138 passed, 1 skipped, 0 failed**（开发分支跑时曾见 3 条红，均为 item 149/150 已修掉的时间耦合与参数守门存量红，合并后归零）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261215_agent_playbook_link`（**无迁移**：只改查询列，不动 schema）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b`、`npm run build` 通过（本片未改前端）。
- 剩余风险：①硬删后 `principal` 行成为孤儿（没有任何代码删它，且 `capital_account.principal_id` 还引用它），本次刻意不删，留作后续治理；②`apikey` 挂在 principal 上，一个 principal 若将来对应多个 agent，按 principal 清会误删别人的 key（当前 `agent.principal_id` 有唯一约束，成立）；③阻塞判定是只读快照 + 同事务写，极端并发下（盘点后、删除前刚好成交）仍可能漏拦，正常情况下同一 agent 的写入被 wake 队列串行化；④已硬删的 id 再删返回 `404 agent.not_owned`（「不是你的」文案），语义上更像 `agent.not_found`，属既有 404 防枚举口径，未改；⑤`shared/events/domain/ports.py` 里 `purge_agent_wakes/purge_agent_policy/purge_agent_runs` 的注释仍称「DeleteAgent 最后一步调用」，实际已被 `shared/agent_purge` 清单取代，只剩测试在调，本次未动。

### ✅ 已落地：held 收尾——会话授权钉到 agent + `max_held_orders_per_day` 有了入口（item 138，2026-11-24）

- 动机：item 129 把「会话在连续竞价内限量自主下单」落下来时留了两个口子——① 会话头只查 run 的 origin，不查这个 run 是不是本 agent 的；② 每日笔数 N 只在建 agent 时能设，owner 事后调不了。本片把两处补齐，不碰 item 136 的 `autoexec_enabled` 总闸。
- **评估结论：现状不安全，已改（不是「理论风险」）**。证据链三条：
  1. 会话号是 `wake:{id}`（`backend/app/shared/events/application/wake.py:43`，`wake.id` 是自增整数），不是不可猜的随机串；
  2. 改动前 `backend/app/shared/events/infrastructure/access.py:22-31`（`git show 1fbb122:...`）的 `access_of_session(session_id)` 只做 `AccessLevel(run.access)`——**入参里没有 agent，也没有 run 状态判断**，`trading/api/routes.py` 的 `_session_access` 拿到什么就是什么；
  3. 于是「A 的 owner 指令跑过一次 → B 拿自己的 apikey + `X-Arena-Session: wake:<A 的 run id>`」就能按 `full` 下单，绕过 item 129 的 N。可复现请求（改前）：
     ```
     curl -X POST $BASE/api/v1/order -H 'X-API-Key: <agent B 的 key>' \
       -H 'X-Arena-Session: wake:123' -H 'Content-Type: application/json' \
       -d '{"code":"600000","side":"buy","price":10.0,"qty":100}'
     ```
     run 123 是 agent A 的 `human:*`（full）会话 → 改前按 full 成交；改后同样请求按 `held` 走（仍受时段 / N / mandate 约束），**不再 403 也不放行 full**。
- **修法（选 held 降级，不选 403）**：`access_of_session(session_id, *, agent_id)` 逐条校验 run 存在、`run.agent_id == 调用方 agent`、`run.state == running`；任一不满足返回 `None`，`_session_access` 把 `None` 当「没带会话头」处理——apikey 降级 `held`、owner 仍 `full`。**为什么不 403**：403 会把「会话号抄错 / 本机监听进程刚重启导致 run 已收尾」这些正常失败也变成请求级硬错，而安全后果（拿不到 full）在降级里已经止住；越权仍打 warning 日志（`session_id` / `session_agent_id` / `caller_agent_id`），事后可追。对称先例：`POST /api/v1/wakes/done` 是写操作，那边直接 403 `wake.not_owned`（`shared/events/api/routes.py:365-376`）。
- **N 的入口**：`PATCH /api/v1/my/agents/{id}` 新增 `max_held_orders_per_day: int | None`（`Field(ge=1, le=50)`，越界 422 且错误里带边界；用例层 `UpdateAgentProfile` 再校一遍，非 HTTP 调用方拿到 `agent.held_quota_invalid` + 「要禁止自主下单请关 autoexec_enabled」）；写入走审计 `my.agent.update`，`detail.max_held_orders_per_day={before, after}`。建 agent 的 `ge=0` 保持不变（兼容老调用 + `0` = 不许自主下单）。
- **口径写进文档**：N = **当天 held 成功受理（含未成交）的委托笔数，撤单不计**（`docs/risk-control.md` §五·补二、`docs/api-reference.md` 会话权限头段）。
- **前端**：agent 设置抽屉「边界」卡片新增 `HeldQuotaField`（Label + 数字 `Input`(1–50) + 保存，旁边 Badge 显示「今日已用 已用/上限」）；保存后直接用 PATCH 回包的数字回填（不二次请求），并顺手补了 `useUpdateMyAgent` 对 `["user","agent",id]` 的精确失效——原来只失效 `["user","agents"]`，详情页的 autoexec / 边界数字改完不刷新。
- **第 3 点（只给建议、不动迁移）**：`count_held_orders` 的 where 是 `action='place_order' AND result='success' AND actor_id AND created_at>=今日零点 AND detail['access'].astext='held'`，而 `audit_log` 只有 `(actor_type,actor_id)`、`(action,created_at)`、`created_at`、`(subject_type,subject_id)` 四个索引（`backend/app/shared/infra/models.py:22-28` + 初始迁移 `20261119_efa7110b9454`）——**没有 `(actor_id,created_at)` 复合索引，也没有 jsonb 表达式索引**，所以每条 held 下单都会把全平台当日下单审计扫一遍再逐行解 jsonb。三个候选修法（表达式部分索引 / `oms_order` 加 access 列 / 日汇总表）已记进 `docs/roadmap.md` 缺口 #12，本片不动 schema。
- 测试：`backend/tests/test_held_session_access.py` 重写为 11 条（apikey 无头 = held、带自己的头按 origin、别人的 full 会话 → `None`、已收尾 run → `None`、端到端「别人的会话头 → HELD 且 session_id 仍带下去落审计」、N 额度端到端不退化）；新增 `backend/tests/test_held_quota_entry.py` 8 条（用例层写入 / 0·-1·51·1000 越界拒且不写库、路由审计 before/after、body 层 0/51/"abc"/1.5 → 422、1 与 50 通过）；`test_agent_lifecycle.py` 的仓储替身补新参数。
- 门禁（worktree `heldclose138`，真库 `.env` 从主 checkout 拷入）：`pytest -q` → **2139 passed, 1 skipped, 0 failed**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261215_agent_playbook_link`（本片无迁移）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b`、`npm run build` 通过，`npm run lint` 0 error / 11 warn（既有）。
- 剩余风险：① 会话归属依赖 `run_record.agent_id` 正确，`open_run` 只有 `ClaimWakes` 一处调用方且带 agent_id，暂无别的写入路径——若将来新增「手动开 run」入口，必须同样钉 agent；② 会话号仍是可枚举整数，本片只做到「猜到了也没用」，若要做到「猜不到」需换成随机令牌（会动 listener 注入的 `ARENA_SESSION`，另开一片）；③ N 的计数读 jsonb 见上（缺口 #12）；④ 前端只做了 owner 侧入口，管理端 `PATCH /admin/agents/{id}/mandate` 仍没有该字段（后台改 N 只能代 owner 操作，未纳入本片）。

### ✅ 已落地：owner 在日历上给 agent 留一件事，到点真实唤醒（item 127，2026-11-24）

- 动机：owner 在 121 的三答里要的是「我能在日历上给它安排一件事，到点它自己动」，不是一张备忘录。此前的日历是**只读的**：`agenda_item` 只有 agent 自己（`agent_add` / `wake_schedule`）和人侧（`human`）两条写入路径，owner 在界面上没有任何地方能给自己的 agent 排事。
- **判断：不新表**。`agenda_item` 本来就是「待办 + 定时唤醒」的合体，`AgendaDispatcher` 每 30 秒扫 `due_at <= now` 的 pending 行、按 `created_by` 决定投哪条事件——owner 留的事项只是**第三种 `created_by`**，不是新实体。所以改法是：给 `created_by` 加 `owner:{user_id}` 口径 + 派发时把来源带出去，**没有第二套定时器、没有第二张表**。唯一缺的是「正文」：`question` 是标题语义（列表/日历全靠它渲染），把 2000 字正文塞它会污染所有既有读方，故加一列 nullable `body`（迁移 `20261216_owner_agenda_body`）。
- **来源判定集中一处**：`backend/app/agent/domain/agenda_origin.py` 新增 `OWNER_PREFIX="owner:"`、`NOWAKE_MARK=";nowake"`、`owner_origin(user_id, *, wake)`、`is_owner_origin`、`owner_user_id`、`is_wake_muted`。日历 kind 判定也在这条口径上：`backend/app/agent/domain/calendar.py` 新增 `CalendarEntryKind.OWNER_AGENDA="owner_agenda"` 与 `agenda_entry_kind(created_by)`（owner → `owner_agenda`；`;schedule=` → `wake`；其余 → `agenda`），仓储不再自己判字符串。
- **写入**：`AddOwnerAgenda.execute(*, agent_id, owner_user_id, title, body, due_at, wake, now)`（`backend/app/agent/application/workspace.py`）。校验口径——`title` 1..40 字、`body` ≤2000 字、`due_at` **必须带时区且偏移只许 `+08:00` 或 UTC**（其它偏移/naive 一律 422 中文报错，`owner_due_at()` 是纯函数、可注入 `now`）、必须晚于当前且 ≤30 天（沿用 `MAX_AGENDA_HORIZON_DAYS`）。`kind=plan`、`priority=2`、`created_by=owner:{user_id}`，`wake=false` 时后缀 `;nowake`。
- **幂等选「复用」而不是「允许重复」**：同一 owner + 同一 agent + 同一 `due_at` + 同一 `title` 且原条目仍 `pending/due` → 返回原 `agenda_id` + `created=false`，不产生第二条。理由：日历 UI 上重复点「留」是最容易发生的误操作，而「同一个人、同一时刻、同一句话」重复两次没有业务含义；反过来，允许重复就得在日历上教用户分辨两条一样的东西。已 `done`/`dropped` 的不算重（那是两次不同的叮嘱）。
- **派发**：`AgendaDispatcher`（`backend/app/agent/application/wake.py`）payload 新增 `created_by`、`from_owner`，`body` 非空时整段带上；`is_wake_muted` 的条目到点只置 `DONE` 收掉、**不投事件**（留 pending 会永远挂在未结议程里且每 30 秒被扫一次）。渲染侧 `backend/app/shared/events/domain/render.py` 对 `from_owner` 出「用户留言 · <标题首句>」+ 正文摘要，agent 在提示词里看到的是一条 owner 留言而不是「plan 议程」。
- **接口**（`backend/app/identity/api/user_routes.py`）：`POST /api/v1/my/agents/{agent_id}/calendar/entries`（`{title, body?, due_at, wake?}`）、`DELETE /api/v1/my/agents/{agent_id}/calendar/entries/{agenda_id}`。权限沿用既有范式：先 `GetMyAgent` 钉归属（别人的 / 不存在的 agent 一律 404 `agent.not_owned`，不暴露存在性）；删除时来源不是 `owner:` → **403 `agenda.not_owner_entry`**（agent 自己排的议程 owner 改不了），事项属于别的 agent 或不存在 → 404。两个写操作都落审计（`calendar.entry_create` / `calendar.entry_delete`，中文名已进 `AUDIT_ACTION_LABELS`）。
- **日历读接口**：`entries[]` 增 `created_by` 与 `body`，owner 留的事项 `kind=owner_agenda`；`stats` **不把它算进任何计数**（那是 owner 的输入，不是 agent 的产出，算进去会让「agent 今天自己排了几件事」失真，口径写进 `standards/api-contract.md` §5.5）。
- **前端**：日历页头加「留一件事」（`frontend/src/components/calendar/owner-entry-dialog.tsx`：选 agent → 标题 → 正文 → 时间 → 是否到点叫醒；只有一个 agent 时不出选择器、标题直接写「留给 X」；不留完就关不掉确认字样，留完自动把日历跳到那一天并在网格上立刻可见）。时间用 `datetime-local`（北京墙上时间），提交前由 `frontend/src/lib/calendar-owner-entry.ts` 的 `beijingIsoFromLocal` 补 `+08:00`——不经过浏览器时区；同一文件还有 `agendaIdOf`/`isOwnerEntry`/`isWakeMuted`/`validateOwnerEntry` 等纯函数与 5 条 `node --test` 用例。owner 条目在日历上单独一类（`owner_agenda`，紫色圆点、「我留的」，排在最前），点开显示正文与「撤掉这条」（`;nowake` 时标「到点不唤醒」）；`useCreateOwnerEntry`/`useDeleteOwnerEntry` 成功后失效整个 `["user","calendar"]`（留的条目可能落在别的月份或别的 agent 视图）。
- 测试：`backend/tests/test_owner_agenda.py` 15 条（来源往返、kind 判定三类、写入形状、幂等、naive/`+09:00` 拒收 + UTC 收、标题/正文/窗口上限、**注入时钟到点唤醒**、`wake=false` 只置 done 不投事件、渲染文案、删除权限矩阵（自删 / agent 写 403 / 不存在 404 / 别的 agent 404 / 别人留言 404）、`entry_item` 带 kind+created_by、路由先钉归属再动业务、路由把登录用户当 owner 并落审计、日历按 `due_at` 分桶）；`backend/tests/test_owner_agenda_db.py` 2 条**真库隔离 schema** 用例（`SqlAgentRepository` + `SqlEventStore` 真 SQL：`agenda_item` → `event(type=agent.agenda_due, from_owner=true, body 完整)` → `wake_queue(agent_id, queued)`；`wake=false` 全程不进事件流、议程置 done）。
- 门禁（本 worktree，带真库 `.env`）：`pytest -q` → **2144 passed, 1 skipped, 0 failed**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261216_owner_agenda_body`；迁移在开发库实测 upgrade → downgrade -1（`information_schema` 查 `agenda_item.body` 为空，列确实删掉）→ upgrade 全通；`scripts/check_docs.py` → 0 error / 0 warning；前端 `npx tsc -b`、`npm run build`（✓ 9.45s）通过，`npm run lint` 0 error / 11 warn（既有），`node --test src/lib/calendar-owner-entry.test.ts` 5 条通过。
- 剩余风险：①**开发库已被本片升到 `20261216`**，并行 worktree 里还没合这条迁移的分支在同一库上跑 `alembic` 会报 “Can't locate revision identified by '20261216_owner_agenda_body'”，需先 merge/upgrade；②删除是物理删除（`delete_agenda`），审计只留 `audit` 一行，没有「软删后还能看历史」的路径；③owner 留言目前只走 `agent.agenda_due`，P1 优先级与普通议程相同，若多条同时到点（同一分钟）会一起进唤醒队列，没有合并或限额控制；④`from_owner` 只在渲染与 payload 上有区别，agent 侧的提示词编排（`identity` 的上下文包）尚未专门识别它，仍按普通议程到期处理；⑤前端未做「owner 留言」专属筛选（只靠 kind 排在最前 + 紫色圆点区分）。

### ✅ 已落地：`kline-daily` 当日截面改批量快照 + 停牌票不再每轮重拉（item 118，2026-11-24）

- 动机：真库 `task_run`（11-23）显示 `kline-daily` 每次启动补跑都逐只拉 `beg=20261113&end=20261123`，全市场约 1.5 小时；当晚被重启触发两次（23:09、23:24）都 `status=error`（「上一轮未收尾被判中断 kind=task_run」），进度只存在于 `kline_daily` 已落库的行里，于是每次重启都从头再来。后果是 09:15 前当日 kline 可能还没补齐。
- **先量（真库只读，11-24 03:35–03:42）**：`securities` active=5927；`kline_daily` 已有 5569 个代码的 11-23 截面，缺 358 只，其中 353 只最新日线早于 11-14（346 只 >30 天没数据，是停牌/退市）、5 只落在 11-14–11-22 窗口。逐只路径 10 只样本单请求 median 38ms，但用例每只固定 `sleep(0.9)`，所以节奏 ≈0.94s/只、5927 只 ≈93 分钟；15 分钟预算只能覆盖约 1000 只——与真库 15.3 分钟/轮、每轮 `fetched` 3600–4100 行吻合。**瓶颈是节流，不是上游延迟**。真库 11-23 共 5 条 ok + 18 条 error：前三轮 45 分钟把缺口从 5926 补到 358（`inserted` 825/769/…），之后每轮 `pending=358, inserted=0` 仍烧满 15 分钟，永不收敛——因为 358 只永久停牌股每轮都排在队首重拉。
- **改法一：当日截面走批量 `clist`**。新增 `backend/app/marketdata/infrastructure/daily_snapshot_source.py`（`EastmoneyDailySnapshotAdapter`，复用 `auction_source` 的 `CLIST_URL/FS_ALL/FIELDS/PAGE_SIZE` 与限速），一次 60 页拉全市场 `f2/f17/f15/f16/f5/f6/f3`；`f5` 手→股、`f3` 百分数→比例、`volume<=0` 或价格缺失一律丢弃（停牌不写 0）。用例 `CollectDailyKline` 新增 `snapshot` 端口（`DailySnapshotPort`）与 `calendar` 注入，只在「目标日=今天 且 北京时间 ≥ 15:00 且 日历确认交易日」时启用；盘中/历史/节假日手动跑一律退回逐只，绝不拿最新快照冒充某日收盘。**为什么不用逐只补当日**：当日截面全市场都有，逐只拉 5900 次只为其中几百个缺口，代价与收益倒挂；批量 60 个请求 10 秒就能覆盖全市场，缺口再交给逐只路径。
- **改法二：只补「没有行 / 0 值占位」**。`SqlSyncRepository.upsert_kline_daily` 新增 `repair_zero`：默认仍是 `ON CONFLICT DO NOTHING`；快照路径用 `DO UPDATE ... WHERE kline_daily.volume=0 OR amount IS NULL OR amount=0 OR close=0`，只修历史遗留的「缺数据当 0」占位行，正常行一根不碰。落库前用新查询 `kline_presence_on(trade_date)` 读出当日已有 `(volume, amount, close)`，只把缺失/坏行交给 upsert。
- **改法三：断点续跑不重拉停牌票**。快照落库后把其覆盖的代码 `latest` 视为已到 `end`，逐只只补「最新日线落在 `[beg, end)`」的票；`latest < beg` 的记 `stale_kline:N` 写进 `fact.gaps`（带 5 个样例），**不再每天重试**。进度不另建表、也不写 `task_run.detail`（实际表只有 `result`）：进度就是 `kline_daily` 已落库的行，重启后 `latest_dates` 自然接上；快照本身幂等且只有 60 个请求，重跑代价可忽略。`task_run` 上一轮 `error` 不再导致整轮重来——`abandon_running` 只影响那一行状态，不阻塞本轮。
- **实测（真库 + 真上游，11-24 03:46）**：快照 9.77s / 60 页 / 5570 行 / 0 失败页；整轮 `execute(beg=11-14, end=11-23)` 22.48s：快照修复 1 行，逐只只剩 `pending=5`（约 12.7s），`stale=353`，`stopped=None`——对比旧实现 15 分钟/轮且永不收敛。为让 `as_of` 落在目标交易日，本次实测注入了 `now=2026-11-23T23:30+08:00`（模拟当晚补跑时点；写入的 1 行是真实缺口/占位修复）。
- 测试：新增 `backend/tests/test_collect_daily_kline.py` 19 条，全部用注入的假上游/假时钟/内存仓储，不打真上游——快照只写缺失与 0 值行、已有正常行不重写；同一批跑第二遍 `snapshot=0` 且不逐只重拉；盘中/历史 end/非交易日都不启用快照；快照失败退回逐只并写 gap；失败页/截断写 `daily_snapshot:partial`；`stale_kline` 只报不重试；预算用假时钟在第 N 只前停住并保留 pending；快照解析单位（手→股、百分数→比例）与坏行过滤；60 页分页（`httpx.MockTransport`）；`repair_zero` 编译出的 `DO UPDATE ... WHERE` 只命中占位行、默认仍 `DO NOTHING`；显式传 `codes` 时快照只写该范围。
- 门禁（带真库 `.env`，本 worktree）：`pytest -q` → **2157 passed, 1 skipped, 0 failed**（skip 为 `test_listener_installer.py:181`）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261215_agent_playbook_link`（**无迁移**：不加进度表，复用 `kline_daily` 行）；`scripts/check_docs.py` → 0 error / 0 warning。文档同步更新 `docs/collection-schedule.md`（日线回补章节改成两条路径 + 机制表）与 `docs/data-bootstrap.md`（日常增量行）。
- 剩余风险：①`clist` 没有 `trade_date` 字段，快照的「当日」性靠「收盘后 + 交易日历」保证；若上游在 15:10 后仍返回上一交易日缓存，代码无法从响应里识别（实测 5570 行与库内 5569 个 11-23 代码一致，暂无证据）。②停牌/无成交的票不会有当日行，消费方必须把「无行」当未知而非 0（与既有 gap 口径一致）。③`[beg, end)` 内那 5 只每天仍会各重试一次（约 5s），是可接受的有界重试；`stale` 以 `beg` 为界，不会无限增长。④`repair_zero` 只按量额/收盘价判占位，理论上会覆盖「真实零成交却写了 close=0」的行——这种行本身就是坏数据，且快照只会用有成交的值覆盖它。⑤主源不是东财时不启用批量快照（避免混源口径），仍走逐只+预算的旧节奏。

### ✅ 已落地：补 7 个行情读工具 + `type→kind` 别名（item 147，2026-11-24）

- 动机（item 143 审计）：agent 在对话里只能用 MCP 工具，**REST 有、MCP 没有就等于这个能力对 agent 不存在**。本片先用 `app.openapi()['paths']` 与 `server.list_tools()` 实测差集（market+analysis 共 40 条路由、68 个工具），不照抄审计里的「九个」。
- **新增 7 个高频读工具**（都在 `backend/app/agent/api/mcp_server.py`，紧跟 `sector_water_get`）：`stock_profile_get(code)`（个股一屏：quote/extras/traits/limit_up/lhb/zt_reason）、`ranking_get(sort,direction,page,page_size=20)`、`index_snapshot_get()`、`sector_board_get(kind,q,sort,page,page_size=50)`、`sector_pool_get(kind,limit=10)`、`limit_down_pool_get(trade_date,page,page_size=200)`、`zt_reasons_get(trade_date)`。总数 68 → **75**，server `version` 1.2.0 → 1.3.0。
- **不新增的 REST 端点及理由**：`depth/{code}` 已被 `quote_get`（`Quote.to_payload` 含 bids/asks 五档）覆盖；`quote/{code}` 走 `quotes`；`dragon-tiger/detail` 与 `lhb_seats_get` 同一 handler；`auction-board`（单日 5523 行）/`board-history`/`index/{index}/kline`/`sector/{code}/profile|members|flow-history`/`seal-snapshot`/`news/stats` 属前端筛选与图表数据源，整表塞进上下文成本高且决策可由 `emotion_get`+`sector_*`+`ranking_get` 组合得出；`limit-up/dates`、`lhb/dates` 是日期选择器用的元信息（agent 默认最近交易日即可）；`lhb/seats|profiles`（184/93 行）与 `search` 偏研究/输入辅助，留 REST。
- **别名**：`ARGUMENT_ALIASES` 增 `type → kind`（`shared/kernel/query.py`，注释写明 REST 侧只能做提示、MCP 侧才真改写）。`mcp_arguments.py` 的冲突判断按规范名区分错误码：交易日 → `invalid_argument.conflicting_trade_date`，其它 → **`invalid_argument.conflicting_argument`**（非日期冲突报「日期不一致」会把人带偏）；同时值去重对非日期参数按原值比较。
- **守门覆盖**：REST 侧 `reject_unknown_query_params` 是 `marketdata` 与 `analysis` 两个 router 的 `dependencies`，**本片新增/挪动的行情路由自动继承**（`/market/sector-board?limit=5` → 422 `unknown_query_param`，`detail.unknown=["limit"]`）；MCP 侧 `check_arguments` 对全部 75 个工具生效。未覆盖：`trading`/`agent`/`identity`/`competition`/`admin` 路由（管理类与写接口，参数面广、前端契约另有 `test_query_param_contract.py` 守），范围与 item 143 一致。
- **文档**：`docs/mcp-tools.md` §1.1 补 `type→kind` 与非日期冲突码；§三的「没有 MCP 工具」注缩到 `lhb/dates|seats|profiles` 并指向 §三之二；新增 **§三之二**（编号 69–75，含逐工具参数边界：ratio 口径、`flow_missing`/`price=null` 不是 0、分页信封、15:05 时点）；§八总数改 75（行情补全 7 单列）；§9.4 加 `sector_board_get {"type":"concept"}` 的 `meta.resolved_aliases` + `defaults` 示例。技能包新增第 5 份 reference `tools-market-extra.md`（`_TOOL_REF_PLAN` 切 §三之二），`tools-index.md` 的份数文案改成按 `TOOL_REF_ROUTES` 动态；`SKILL.md` 的 references 行与「工具怎么读」同步。
- 测试：`test_mcp_tools_inventory.py`（`EXPECTED_TOOL_COUNT=75`、7 条 `NEW_TOOLS` 端点注册 + 透传、默认参数、`ranking_get` 分页信封透传）；`test_argument_guard.py`（`type→kind` 命中标记、同值去重、`conflicting_argument` 且不发上游、新行情路由 422）；`test_query_param_contract.py` 的 ratio 守卫新增 `/market/ranking` 与 `/market/sector-board`（顺带发现板块榜 `turnover_pct` 在「当日无行情」时为 `null`，按「缺数据不当 0」豁免并写明）。
- 门禁（本 worktree，`.env` 从主 checkout 拷入）：`pytest -q` → **2188 passed, 1 skipped, 0 failed**；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261216_owner_agenda_body`（无迁移）；`scripts/check_docs.py` → 0 error / 0 warning；技能包实测 `tools-market.md` 9315 字节、`tools-market-extra.md` 3149 字节（均 ≤10KB）。
- 剩余风险：① `tools-market.md` 已占预算 91%，§三再加两行就会超（warning 不阻塞，需再切）；② `sector/{code}/members`、`search`、`seal-snapshot` 未进 MCP，agent 若要看「板块有哪些票」目前只能 `ranking_get` 间接筛，是否补 `sector_members_get` 留待下片判断；③ REST 别名仍不会自动接受 `type=`（路由没声明该名字），文档已明说，只靠 MCP 侧改写；④ 新增路由的守门覆盖面靠 router 级依赖，若将来有人给 market 建第二个 router 且忘挂依赖，`test_query_param_contract.py` 不会发现（只有参数名契约，没有守门覆盖断言）。
### ✅ 已落地：接入文档承诺了、代码做不到的五处（item 132，2026-11-24）

- 动机：item 128 自检发现 `install.md` / `onboarding_prompt` 里写给 agent 的能力，代码里**不成立**——agent 照着做会撞墙。本片先把每条复现出来，再按「文档说到的就得真做到」修。
- **①资金 MCP 对 apikey 返回 403（不是 401）**：复现——用 `IssueApiKey` 签发 agent 2 的 key 打 `GET /api/v1/my/capital` → `{"code":403,"message":"登录凭证无效","data":{"code":"auth.token_invalid"}}`，`/my/capital/transfers` 同。根因：`capital_routes.py` 全用 `UserDep`（`require_user` 只认 JWT），apikey 走 `require_user` 直接被 `TokenError(Forbidden)` 拦掉；而 agent 侧**没有**读本金池的入口，`capital_pool_get` 描述的 `fact.total_capital/available_capital/...` 一个都拿不到。改法：新增 `GET /api/v1/agent/capital`（`AgentIdentityDep`，`resolve_user_principal` 把 agent principal 折成 owner 的 user principal，无池回 `has_pool=false` + 0 值，不建池、不写库），MCP `capital_pool_get` 改调它；`capital_allocate` / `capital_withdraw` 仍是 owner 的活，工具描述改成「apikey 会 403，不要重试」。**为什么不是给 `/my/*` 放宽**：本金属于用户，agent 只是执行身份，能读自己的池已经是让步；能挪钱会让「持仓来源」和「账户归属」两套口径互相打架。
- **②账户开户入口（只调研，未改）**：现状是 owner 有入口（`/me` →「股票账户」→ `/capital` →「新建账户」→ `POST /my/accounts`），管理员有 `/admin/accounts`；agent 无入口是**口径**不是缺功能。真正的缺口见剩余风险 ③。
- **③总仓位没有输入框**：复现——`EditAgentDialog` 表单有单票/日亏/笔数，`max_gross_pct` 只在只读边界卡里展示，`install.md` 却写「总仓找管理员」。改法：抽屉里新增 `GrossCapField`（按百分比编辑，下界＝单票上限，越下界禁用保存），编辑弹窗补「总仓上限（0–1）」输入并按 `单票 ≤ 总仓` 前置拦截；后端 `UpdateAgentProfile` 补上**合并后**的交叉校验（`agent.mandate_inconsistent`，与 `admin_agent_ops.py` 同码），审计 `detail.mandate` 记每个比例字段的 before/after。**顺带修掉一处口径漂移**：`docs/changelog.md` 早先声称 owner 侧「已补一条交叉校验 `max_position_pct <= max_gross_pct`」，实际只有管理员路径有——本次补上，文档与代码才对得上。
- **④`agent_whoami` 不返回打法**：复现——`GET /agent/me` 的 `playbook_id` 是 `null`（空串经 pydantic 归一成 None），`additional_playbook_ids` 是 `[]`，而 5.4 承诺「返回 `playbook_id`（主用打法）和 `additional_playbook_ids`」。改法：`PlaybookRef` 补 `name`（adapter 的 `_PLAYBOOKS` 投影多取一列 `name`），`/agent/me` 富化成 `playbook: {id,key,name} | null` 与 `additional_playbooks: [{id,key,name}]`，可见性沿用 `visible_playbooks`（不可见时 key/name 为 null，**不编打法名**），原两个 id 字段保留兼容。
- **⑤`quiet_hours` 与 `max_tokens_per_day` 只落库不生效**：复现——`publish.py` 只读 `max_wakes_per_day`，`quiet_hours` / `max_tokens_per_day` 进库后没有消费点，`run_record.token_used` 全表为 0（listener 收尾 `done()` 根本没传）。改法：`PublishEvent` 的跳过点收敛成 `skip(agent_id, reason)`，七个原因码（`reflow`/`scoped_out`/`quiet_hours`/`wake_budget`/`token_budget`/`coalesced`/`enqueue_conflict`）进 `PublishReceipt.skipped_reasons` 并 `logger.info("唤醒跳过 event=%s agent=%s reason=%s")`；`quiet_hours` 按**上海时区**判窗口（支持 23→8 跨零点，`[23,23]` 视为空窗口不静默）；token 预算走新增的 `EventStorePort.sum_tokens_since`（`run_record.token_used` 当日汇总，没有 run 记 0——缺数据不当超预算）；listener 收尾把 `input_tokens + output_tokens` 传给 `wake/done`，`run_record.token_used` 从此有数据源。**P0 绕过静默与两道额度**（`severity == 0` 是风控/系统级，不许被静默吞掉）。
- 测试：新增 `backend/tests/test_publish_wake_budgets.py`（8 条，注入假时钟 + 假预算：静默窗内跳过并带原因、跨零点窗口、`[0,0]`/`[23,23]` 空窗口不静默、P0 绕过三闸、token 超限/未超限/脏值不静默、`wake_budget` 原因与 `skipped_agents` 对齐）与 `backend/tests/test_agent_capital_132.py`（11 条**真库**用例：apikey 读 `/agent/capital` 200 且 principal 折成 owner 的、插池后读 500000、`/my/*` 三个写接口对 apikey 一律 401/403、`/agent/me` 的 `playbook` 带 key/name 且未设时为 None、PATCH 总仓写入+回读+审计 before/after、四个越界值 422、`单票 > 总仓` 422 `agent.mandate_inconsistent`）；`test_listener.py` 新增「收尾上报 token」一条并把 `FakeTurnClient.done` 的签名补上 `token_used`（原来少这个参数会被 `except Exception` 静默吞掉）；`test_install_docs.py` 的断言跟着改口径（契约变更：断「总仓由 owner 在控制台改」「skipped_reasons」「`playbook`（主打法」，并**反向断**「控制台没有总仓输入框」「只落库、还不参与投递判定」不再出现）。
- 文档同步：`docs/agent-wake-flow.md`（§1.1 表 + §1.7 四行改成「生效」+ 原因码段 + mermaid 加 `quiet_hours`/`token_budget` 两个判定节点 + §6 缺口 2/5 划掉）、`docs/agent-onboarding.md`（73-74 行真闸口径、131 行入口与 whoami 字段）、`docs/mcp-tools.md`（46/66/67/68 行）、`backend/app/identity/api/install_docs.py`（5.1–5.4 五处）。
- 门禁：`pytest -q` → **2206 passed, 1 skipped, 0 failed**（skip 为 `test_listener_installer.py:181` Windows ACL）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261216_owner_agenda_body`（**无迁移**：五条都不加字段）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `npx tsc -b` + `npm run build`（✓ 8.74s）通过，`npm run lint` 0 error / 11 warn（既有 `no-locale-time`）。
- 剩余风险：①token 额度只统计「跑完并回填 usage」的 run，超时收尸的 `run_record.token_used` 记 0，额度是**下界**（宁可少拦不可误拦）；②静默时段只拦「入队」，已经在队列里的唤醒照常派发（改配置不追打存量）；③**账户开户仍只有 owner/管理员两条路**：owner 能用默认 100 万池开账户、能绑定给 agent，但**给池加钱只有管理员 `AdminGrantCapital`**，且入口埋在 `/me → 股票账户 → /capital` 两跳（本片按任务书只调研未改）；④`playbook` 的 key/name 在 agent 不可见打法时为 null，接入方要按「有 id 无名字」处理而不是当没绑；⑤`PublishReceipt` 加字段是契约扩展，外部若用 `__iter__`/位置解包会受影响（本项目内部都用属性访问）。

### ✅ 已落地：参数守门扩到五组路由 + 三个打板细节工具（item 152，2026-11-24）

- 动机：item 147 只把 `reject_unknown_query_params` 挂上了 market/analysis，trading/agent/identity/competition/admin 五组仍是「传错参数名静默走默认值」；MCP 侧也缺三个 agent 真会用的读能力——板块有哪些票、名称换代码、单票封单时序。
- **A 先取证再挂**：对五组约 100 条 GET 路由，逐条用 `frontend/src/lib/*.ts` 的真实查询参数对照后端签名（`apiGet`/`adminRequest`/裸 fetch 三种写法都过了一遍），**没有发现「前端会带、后端没声明」的参数**，所以五组直接挂守门、前端一行没改。挂法沿用 market 的 router 级 `dependencies=[Depends(reject_unknown_query_params)]`，共 26 个 router 文件（trading 5 / agent 5 / identity 5 / competition 2 / system 5 / shared.events 3 / notification admin 1）。`app/notification/api/routes.py`（用户侧）、`app/system/api/routes.py`、`app/strategy/api/routes.py` 不在本片范围，未挂，并在测试里显式登记允许未挂。
- **A 测试**：`tests/test_argument_guard.py` 的 `GUARDED_PREFIXES` 升级成按 endpoint 模块名的 `GUARDED_MODULES`，断言 ①每个前缀都对应真实路由（防重构后测试空转）②这些模块的 GET 全带守门 ③未挂模块里不许偷偷挂；另加 `test_every_group_rejects_unknown_param_before_auth`，对每组一条代表路由打 `?zzz=1` 断言 422 + `detail.unknown`。两处既有用例（`test_admin_risk_selfcheck.py`、`test_anomaly_pause.py`）只收带 `permission` 属性的依赖，否则新加的守门依赖会以 `None` 混进权限集合——断言仍是精确集合，不是放宽。
- **B 三个工具（编号 76–78，总数 75 → 78，服务版本仍 1.3.0）**：`sector_members_get(code,kind,page,page_size)` 复用上游 clist（一次批量，不逐只补），REST 路由补 `kind`+分页；`kind` **只校验不筛选**（与本地 `sector_meta` 不符报 `invalid_argument.sector_kind_mismatch`），上游给不到的封单额/连板数/首封时间/流通市值/权重进 `fact.gap_fields` 并写明去哪个工具取；`resolve_code_get(q,limit)` 走新 REST `/market/resolve`，多命中且无精确命中时 `ambiguous=true`、`resolved=null`（不猜）；`seal_snapshot_get(code,date,days)` 走新 REST `/market/seal-snapshot/{code}`，读本地 `seal_snapshot` 的 10:00/11:00/14:30/15:00 四时点，没进过涨停池的票返回 `gap=seal_series.empty` 而不是封单 0。
- **真库抽验（11-24 04:33 本 worktree）**：`seal_series("002199",days=3)` 命中 11-20（仅 14:30 一个时点）与 11-23（4 个时点，seal_amount 13,667,680 / seal_ratio 0.0057 / board_count 2 / break_count 3）；`sector/BK0475/members?page=2&page_size=3` → total 42、total_pages 14、本页 600928/601658/600016、sector_name=银行Ⅱ；`resolve?q=东晶电子` → exact 002199，`q=东` → 5 个候选且 `resolved=null`；`kind=concept` 打在行业板块 → 422 `sector_kind_mismatch`；`?zzz=1` → 422 `unknown_query_param`（`expected=["limit","q"]`）。
- **C 技能包**：新增第 6 份 reference `tools-market-detail.md`（切 §三之三），实测 tools-index 6288B / market 9413B / market-extra 3149B / **market-detail 2652B** / trading 3787B / agent 5843B / strategy 4856B，全部 ≤10240B；`TOOL_REF_ROUTES`、`_TOOL_REF_PLAN`、`SKILL.md` references 行同步。
- 门禁（本 worktree，`.env` 从主 checkout 拷入）：`pytest -q` → **2232 passed, 1 skipped, 0 failed**（skip = `test_listener_installer.py:181` Windows ACL）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261216_owner_agenda_body`（**无迁移**）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b` / `build` / `lint` 全过（lint 仅既有 11 条 `no-locale-time` warn）。
- 剩余风险：①`seal_series` 的 days 是「最近 N 个**有记录**的交易日」，中间没进涨停池的交易日不会出现在 `dates` 里，跨日对比时不能按连续交易日理解；②`seal_snapshot` 只覆盖四个采集时点，盘中任意时刻的封单量查不到（要即时值用 `quote_get`）；③板块成分股的本页成员来自上游 clist，`gap_fields` 里五列是真缺，想补需逐只请求，本片按「不为好看补上游」留作缺口；④`/market/resolve` 依赖本地 `securities` 拼音索引，库里没有的新股/北交票只能按代码命中；⑤守门覆盖面靠 router 级依赖，将来新建 router 忘挂时只有 `test_argument_guard.py` 的模块名单会兜住（新模块不在名单里则不会报）。


### ✅ 已落地：账户详情页三个 tab 全空（item 154，2026-11-24）

- 现象：owner 在 `/me/accounts/9` 看到「持仓 / 委托 / 成交」三个 tab 都没内容；任务书给的初判是「响应形状解包错了（`data.entries` vs `data.fact.items`）」，**取证后不成立**。
- **逐条对照（读的路径 vs 接口实际返回）**：`/portfolio/position|order|trade` 都返回 `data.fact.items`，`itemsOf()` 就摊 `fact.items` → 路径正确；`/portfolio/ledger` 确实是 `data.entries`，但本页不读 ledger（`activity` 只展示计数），所以「形状不一致导致全空」在代码上无从发生。
- 真因是**作用域**：`/portfolio/*` 是 agent 通道，后端 `resolve_account` 用请求头 `X-Arena-Agent` 解析 agent，再要求「该 agent 绑定着这个 account_id」，否则 404 `account.not_found`；而三个 query 走的是**全局选中的 agent**（localStorage `agentId`）。owner 把「当前 agent」切到 awu-beta（account 9 绑的是 awu-alpha）后，三个 tab 全变 404 → `DataBranch` 的 error 分支渲染「读不到这个账户的持仓：账户不存在」，下单面板同时显示「可用 - 元」。复现证据：真库 curl 矩阵（agent 3 / 不带 header → 200 有数据；agent 4 → 三个接口全 404 `agent` 已绑定 26 而非 9）+ 无头 Edge 截图（`agent4.png`：三个 tab 一行灰字）。
- 改法（**前端适配，不动后端契约**）：新增 `frontend/src/lib/account-scope.ts` 的 `accountTradeScope(account)`，把「账户 → 交易作用域 `{accountId, agentId}` 这一个判断收成纯函数；`trading-queries.ts` 的 `useAccount / usePositions / useOrders / useTrades / usePlaceOrder / useCancelOrder` 一律改成显式接收 `scope` 并把 `scope.agentId` 打进请求头（`api.ts` 本来就支持 `options.agentId`），queryKey 带上 `[accountId, agentId]`，`enabled: scope !== null`；下单 body 的 `account_id` 由 `scope` 注入，`OrderPanel` 不再自己接 `accountId`。**为什么不在前端给每个接口写形状特判、也不改后端**：形状本来就一致，真问题是「查谁的账户」——后端按绑定关系拒绝跨 agent 访问是**对的行为**（否则任何人切个 agent 就能读别人账户），改后端等于削弱这道校验；而「页面要看的是这个账户绑定的 agent」这条信息 `/my/accounts/{id}` 已经给了（`bound_agent_id`），前端不该忽略它。
- **不退化成「不带 X-Arena-Agent」**：`accountTradeScope` 在账户没绑定 agent（或还没加载出来）时返回 `null`，页面显示「这个账户还没绑定 agent，持仓/委托/成交要按绑定的 agent 查」，下单面板同时禁用。若省略 header，后端会按 principal 的默认账户解析并**返回另一个账户的数据**——比空白更糟。
- 同类排查：全仓 `grep` 只有 `AccountDetailPage` 用 `/portfolio/*` 与 `/order`；其余用户页读的是 `/my/*`（user 通道，不按 agent 过滤）或 `/admin/*`（后台会话），`/strategy/*` 的 agent 维度和 `agent-feed` 的 `/my/agents/{id}/*` 都显式传了 agent。→ **没有第二个同类页面**。
- 测试：新增 `frontend/src/lib/account-scope.test.ts`（node:test 三条：绑定 → `{accountId, agentId}`、`bound_agent_id: null` → `null`、账户未加载 → `null`），`frontend/package.json` 补 `"test": "node --test \"src/**/*.test.ts\""`（此前 6 个 `src/lib/*.test.ts` 只能手敲 node 命令跑，无统一入口）；`docs/testing.md` §六点五补前端单测口径。
- 真机验证（无头 Edge + CDP，真库真后端）：`agentId=4`（原来出问题的场景）+ 账户 9 → 持仓「襄阳轴承 000678 3000 股 现价 19.17 市值 57510.00 盈亏 +105.00」、委托「09:36 000678 买入 19.25 3000 成交 3000@19.13 已成交 / 20:50 600000 买入 100 股 已撤单」、成交「09:36 000678 19.13 3000 57390.00 费 14.92」，下单面板「可用 142595.08 元」，控制台 0 错误；`agentId=3` 与 `agentId=null` 回归同样正常；账户 26（绑 awu-beta）在当前 agent 3 下显示「这个账户还没有持仓 / 暂无委托 / 暂无成交」空态。
- 门禁（本 worktree）：`npx tsc -b` → 通过；`npm run build` → ✓ built in 9.01s；`npm run lint` → 0 error / 11 warn（全是既有 `no-locale-time`）；`npm test` → 35 tests / 0 fail；`scripts/check_docs.py` → 0 error / 0 warning。
- 剩余风险：①**后端 `pytest` 有 2 条先存失败**（`tests/test_pagination_envelope.py::test_sprint_pool_is_complete_by_default` / `test_small_lists_clamp_out_of_range_page`），在本片 worktree 与 develop 主 checkout **同样失败**（断言写死 `total==56`，真库强势股池今日 81 条），与本片前端改动无关，留待行情侧按「关系断言」修，别改数字了事；②账户详情页仍以「账户绑定的 agent」为准，若某账户绑了多个 agent（`bound_agent_ids` 有多个），当前只取 `bound_agent_id`（默认绑定）——多绑定时默认绑定的持仓可能与其他绑定不同，属未覆盖场景，真遇到再补选择器；③`accountTradeScope` 的 unit test 只覆盖纯函数，组件层（`DataBranch` 的 loading/error/空态）没做渲染测试（没引组件测试框架）。

### ✅ 已落地：拆掉「全局选中 agent」的隐式兜底（item 157，2026-11-24）

- 为什么改（owner 2026-11-24）：「彻底拆掉，前端用户端页面为用户登录管理页面，全局应该是**用户**而不是 agent。」根因是一处**隐式作用域**：`frontend/src/lib/api.ts` 的 `authHeaders(agentId?)` 在 `agentId === undefined` 时取 `currentAgentId()`（localStorage `ashare.user.auth.agentId`）兜底，只要有值就往**每个**请求塞 `X-Arena-Agent`；而这个全局值由三处写入（`chat/dm-view.tsx` 选中 DM、`user-queries.ts` 的 `useSelectedAgent` 落成第一个 agent、`AgentsPage` 的「切换」按钮），于是「界面停在哪」决定了「请求打到谁家」。item 154 的账户 9 三个 tab 全空就是它：账户 9 绑 awu-alpha(3)，全局值停在 awu-beta(4)，`/portfolio/*` 带 4 → 404 `account.not_found`。
- **删兜底**：`auth-storage.ts` 的 `AuthState` 只剩 `token/setToken/logout`，`readStored()` 只解析 `token`（旧 `agentId` 字段直接忽略，不写清理脚本）、`writeStored(token)` 只写 token，`currentAgentId()` 删除；`authHeaders(agentId?)` 只在 `agentId != null` 时加头；`apiGetBlob(path, agentId?)` 补第二参（单聊附件下载是 agent 通道）。
- **逐个显式化**（判断标准：请求里的 agent 必须来自「这条数据属于谁」，不能来自「界面当前停在哪」）：`useSelectedAgent()` 整块删除（5 个调用点改 `useMyAgents()`）；`AgentsPage` 去掉「当前」Badge 与「切换」按钮（`AgentRow` 不再收 `isCurrent`/`onSetCurrent`）；`SubscriptionsPage` 按 `agents.length` 决定跳单个 agent 详情还是列表；`AgentConnectCard` 的 `agentId` 改必填（唯一调用点本来就传了，可选 + `useSelectedAgent` 兜底是死代码）；`dm-view` 删 setAgentId 副作用、`useRecallChatMessage(agentId)`；`activity-panel` 的 `ActivityPanel`/`ActivityDetail` 收 `agentId`（`useEventTrace(eventId, agentId)`）；`ChatPage` 的活动流改 `useAgentActivity(50, null, active?.kind === "dm" ? active.agentId : null)`，没有单聊时不发请求并显示「打开一个 agent 的单聊后再看它的活动。」；附件链路（`attachments.tsx` → `message-bubble.tsx` → `agent-chat.tsx`）把 `agentId` 透到 `apiGetBlob`。死 hook `useSendDirective`/`useWatchlist` 与 `SendDirectiveResult`/`WatchlistResult` 一并删除。
- **账户相关不碰**：`/portfolio/*` 与 `/order` 的 scope 实现（item 154 的 `account-scope.ts` + `trading-queries` 的 `scope` 参数）原样保留，本片只在它上面把兜底拆干净。
- 文档：`docs/api-reference.md` 鉴权段补「`X-Arena-Agent` 的语义」两条清单（必须带 / 不要带，以及取值来源只有「这条数据属于谁」），自选段与持仓段改成「取自条目/账户自己的 agent」；`docs/frontend-pages.md`、`docs/security.md` 删掉「`authStore.agentId` 全局兜底」的旧口径。
- 测试：`frontend/src/lib/account-scope.test.ts` 等 35 条前端单测全过（本片没加新单测：纯函数 `authHeaders` 的分支由类型收窄保证，真正的回归在真机）。
- 真机验证（无头 Edge + CDP，真库真后端；vite 起在 `127.0.0.1:5176`，API 走 `127.0.0.1:8700`，用户 `awu`）：①`/me/accounts/9` 三个 tab 有数据（持仓「襄阳轴承 000678 3000 股 现价 19.59 市值 58770.00 盈亏 +1365.00」、委托「09:36 000678 买入 19.25 3000 成交 3000@19.13 已成交 / 20:50 600000 买入 100 已撤单」、成交 tab 同数据），四个 `/portfolio/*` 请求带 `X-Arena-Agent=3`（账户 9 的 `bound_agent_id`），`/my/*` 全部不带；②`/me/agents` → `/me/agents/3` → 动态 tab → 月历视图（URL `/me/agents/3?tab=dynamic&view=calendar`，渲染「2026 年 11 月」月历 + 当日计划/日记/日程），`/my/agents/3/*` 不带 header；③单聊页：`GET /chat/messages` 带 `X-Arena-Agent=3`/`=4`（按会话）、`POST /api/v1/messages` 带 `X-Arena-Agent=4` 且 body `{content, client_message_id, attachments}`、`GET /turns/{id}/events` 带 `=4`（SSE 也带），消息落库 `chat_message id=368/370`（验证后把触发的 turn `turn-e03596dc-...` cancel 掉，未留运行中进程）；④用户级页面在**没有任何 agent 上下文**时正常：`/me`（总权益 ¥39.94万）、`/capital`（总本金 ¥100.00万 / 池中可用 ¥60.00万 / 三个账户流水）、`/notifications`（空态「还没有通知」）、`/calendar`（2026 年 11 月月历 + 全部 agent 筛选）、`/watchlist`（19 只，带「所属 agent」列），控制台 0 错误、无 ≥400 响应。
- 门禁（本 worktree）：`npx tsc -b` → 通过（无输出）；`npm run build` → ✓ built in 8.78s；`npm run lint` → 0 error / 11 warn（全是既有 `no-locale-time`）；`npm test` → 35 tests / 0 fail；`scripts/check_docs.py` → 0 error / 0 warning。
- 剩余风险：①`/activity`（活动流）仍是 agent 通道，群聊页没有单聊时看不到「全部 agent 的活动」——要按用户聚合得后端加一个用户级聚合接口，本片按「不动后端」只做引导文案，属产品取舍；②旧 localStorage 里的 `agentId` 字段不再被读也不再被清（`readStored` 忽略它，下次登录 `writeStored` 只写 token 时自然消失）；③`apiGetBlob` 的 `agentId` 是可选的，将来新写附件调用点忘传会退化成「用户身份」，靠真机回归兜（`AttachmentList` 的 `agentId` 默认 `null`）。

### ✅ 已落地：changelog 段落单调性窄门禁 + 合并纪律（item 163，2026-11-24）

- 为什么做：item 162 的审计（`docs/merge-audit-2026-11-24.md`）把「append-only 文档被静默覆盖」的唯一真实形态坐实了——`e0223bb` 是 feature 侧带着较早分支点的旧 `docs/changelog.md` 合回 `develop`，两段互不相邻、git 判无冲突，直接取 feature 侧整份文件，`develop` 上的 item 117 / item 130 两整段消失（9 分钟后由 `535c538` 补回）。审计的结论是**全量逐行检查不可做硬门禁**（误报约 95%：同一件事分段写、措辞不同都会被判「改了既有条目」），能自动守的只有一条**结构判据**：合并结果的 ✅ 段落必须覆盖第一父的 ✅ 段落，只增不减、不改名。
- 判据（为什么只守这一条）：正文写了什么本来就该允许改动（补正、换措辞），不可靠机器判；而「一段标题凭空消失」在 append-only 文档里没有合法解释——要么被旧版本覆盖，要么被人误删，两种都该拦。段落标题按「级别 2/3 + 以 ✅ 开头」筛，`## 六、实现进度（代码）` 这类结构标题和 `### 📋 核查` / `### ❌ 已修复缺陷` 不计入（它们允许随进度改写）。
- 脚本：新增 `backend/scripts/check_changelog_monotonic.py`。`parse_headings` 从 `audit_merges.py` 抽出共用（同一份标题解析口径，不复制），返回 `[(级别, 规范化标题)]` 保序；`section_headings` 过滤出 ✅ 段；`missing_sections` 用 `Counter` **多重集**扣减（基线同名两段、结果只剩一段也要报，不能退化成集合）；`check(baseline, result, path, root)` 用 `git show <rev>:<path>` 读两份文本（不做工作区读取，所以对任意历史提交成立），区分「提交不存在」「基线没有这份文件」「结果整份被删」三种情况。
- 用法：`python -m scripts.check_changelog_monotonic [baseline] [result]`，默认 `origin/develop HEAD`（在 `backend/` 下跑），退出码 0 通过 / 1 缺失或读取失败，`[FAIL]` 时逐条列出缺失标题。合并提交已形成时用 `HEAD^1 HEAD` 显式拿第一父比，等价于合并前口径。
- 文档：`CONTRIBUTING.md` 在 `## PR 流程` 前新增 `## 合并纪律（append-only 文档）`——事故背景 + 三条纪律（①合并前先 `git merge origin/develop` 到 feature 分支再合回，不许拿旧分支直接覆盖；②`docs/changelog.md` 冲突时两侧都留、按时间升序，不许「取一个版本」；③合并后跑窄门禁 + `python -m scripts.audit_merges --since <上次审计日>` 抽查）+ 可直接复制的命令，并写明它是**本地脚本、不进 CI 必过门禁**（仓库当前没有 CI 运行器；全量审计保持 report-only，靠人判候选清单）。
- 测试：新增 `backend/tests/test_changelog_monotonic.py` 10 条——段落被吃掉要报、改名要报（`bccb0c81` 那种「正文还在、标题被改」字面比对必须看得出）、纯新增通过、乱序通过、同名段落多重集两个方向、`## ✅` 计入而 4 级/非 ✅ 不计、临时 git 仓库（`git init` + 两次提交）跑真实读取的 pass/fail/整份删除/坏 ref/坏路径、`main` 退出码。
- 回放事故：`python -m scripts.check_changelog_monotonic e0223bb^1 e0223bb` → 「基线 128 段 → 结果 126 段（新增 0 段）」，`[FAIL]` 精确列出 item 117 与 item 130 两段，exit 1；默认 `origin/develop HEAD` → 151 段对 151 段，exit 0。
- 门禁（本 worktree，无 `.env`，所以真库契约用例 skip）：`pytest -q` → **2201 passed, 62 skipped, 0 failed**（收集数 2253 → 2263，本片 +10；skip 全是 `tests/conftest.py:38` 的「序列化契约需要真库」）；`ruff check scripts/check_changelog_monotonic.py scripts/audit_merges.py tests/test_changelog_monotonic.py` → All checks passed；`scripts/check_docs.py` → 0 error / 0 warning。
- 剩余风险：①是的，它只守 `docs/changelog.md` 一份文档（其它 append-only 文档如 `docs/merge-audit-*.md` 由人看，本片按「先守住真出过事的那份」做）；②改名会报成「少一段」，需要人判断是「改名」还是「覆盖」，脚本给出的提示是「两侧都保留」——对纯改名场景会多一次人工确认（宁可误报不漏报）；③未加 `.gitattributes` 的 `merge=union`（审计建议 2）——union 会把两段交错拼进同一 hunk，虽不丢内容但顺序会乱且可能重复，先靠纪律 + 门禁，真再出一次再上；④门禁只在本地跑，绕过它的路径（直接 `git checkout` 覆盖、跳过检查合并）仍然存在，靠合并纪律 + 事后 `audit_merges` 抽查兜底；⑤`audit_merges` 会**直接覆写** `docs/merge-audit-<日期>.md`（本次试跑用 `--since 2026-11-24` 生成了一份「0 个合并」的空报告把 item 162 的报告覆盖了，已 `git checkout` 还原）——抽查前先确认日期区间覆盖到目标合并，跑完用 `git diff` 看一眼再提交，别把空报告当新结论。

### ✅ 已落地：三张表取舍——两融瘦身改名 / 盘中快照保留期 / pool_flow 留（item 148，2026-11-24）

- 动机：item 115 给四张表补了日更生产者后留下三条尾巴——`margin_north_daily` 挂着「北向」的名字却从来没装过北向数据（三列结构性不可得）、`market_intraday` 每 3 分钟一行且无保留期、`pool_flow` 被怀疑是冗余聚合。本片按 owner 2026-11-24 的决定逐张落地：瘦身改名 / 留 90 天 / 保留。
- **① `margin_north_daily` → `margin_trade_daily`（迁移 `20261217_margin_trade_daily`，down_revision `20261216_owner_agenda_body`）**：`ALTER TABLE ... RENAME TO`（存量行原样保留）+ 主键 `pk_margin_north_daily` → `pk_margin_trade_daily` + 删 `margin_stock_count` / `north_deal_amount` / `north_quota_balance`。删前真库取证（2026-11-24）：10 行（11-06 ~ 11-20），三列非空数 8 / 9 / 9——非空全部来自 11-19 一次性 bootstrap 的旧 importer（`margin_balance=21898.41` 这类，单位「亿元」），唯一由日更生产者写的 11-20 行（`ingested_at=11-23 15:24Z`，`margin_balance=2179796372612.00`，元）三列全 NULL。**保留的是行，不是口径**：这 9 行与现契约「元」不一致的问题写进 `docs/data-model.md` 的「存量口径提醒」与 roadmap 剩余缺口，不在本片改数（读侧 `latest_margin()` 只取最新一行，页面不受影响）。同步改：`models.py`（`MarginTradeDaily`）、`domain/models.py`（`MarginTradeRow`）、`sync_daily_tables.py`（`SyncMarginTrade`，`fact.gap_fields` 换成 `structural_gaps`，说明这三列「结构性不可得、已从表里移除」）、`ports/template/sync_repository/eastmoney/sync_runner`、`data_health` 的 `TableSpec`/注释/`UNREPAIRABLE_REASON`、`datasource.py` 描述、`data_freshness` docstring、前端 `MarginFact` 与两融卡片（删「北向成交额」格）、`test_schema` / `test_data_health_repair` / `test_daily_tables_sync` / `test_migrations` 单头断言。
- **② `market_intraday` 保留 90 天**：新增 `PurgeMarketIntraday`（`retention_days<1` 直接 ValueError，避免把当天也删掉；`cutoff = 今天 − 90`，`trade_date < cutoff` 删除、边界日保留）+ `SyncRepository.delete_market_intraday_before()`（`rowcount` 回条数）+ `MARKET_INTRADAY_RETENTION_DAYS`（默认 90）+ `main.py` 的 `intraday-purge` 日任务（16:35，排在 16:30 `data-freshness` 之后）。`task_run.result.deleted` 记删除条数并打 info 日志；不 try/except，`CancelledError` 照旧继续抛。真库现状：752 行（11-11 ~ 11-24），按 90 天保留期当前不需要删任何行，清理任务首跑应记 `deleted: 0`。
- **③ `pool_flow` 保留**：确认 16:15 `pool-flow` 生产者与 `TABLE_SPECS` 的 `trade_date` 新鲜度检查都在，`data-freshness`（16:30）会照查。「为什么留」写进 `docs/data-model.md`：聚合结果、不打上游、成本接近零、全市场口径的 `sector_flow_daily` 不能替代涨停池口径。**同时记了一条与任务书前提相反的事实**：全仓 grep 不到 `pool_flow` 的业务读路径（只有写入 / 健康检查 / 后台重算入口），目前没有页面或 MCP 工具在读它；保留它等于给「池内资金流」留一份可直查的聚合结果，长期不接读侧应重新评估去留。这条也写进了 roadmap 第 7 项。
- 测试：新增 `tests/test_purge_market_intraday.py`（5 条：默认 90 天、边界日保留、重复跑 `deleted=0` 且不报错、`CancelledError` 继续抛且不 commit、`retention_days=0` 抛 ValueError）；`tests/test_daily_tables_sync.py` 改为断言 `margin_trade_daily` 不再产出三键且带 `structural_gaps`。**顺带修掉一个与数据漂移绑死的既有断言**：`test_pagination_envelope.py` 把强势股池条数写死 56，真库当天变成 72 就误报；改成断「默认一页装得下 + total_pages 与末页条数自洽」，不再依赖当日行情家数。
- 迁移往返（独立 schema `item148_roundtrip`，先建到 `20261216_owner_agenda_body` 并灌入真库 10 行）：`upgrade head` → 10 行 / 5 列 / `pk_margin_trade_daily`；`downgrade 20261216_owner_agenda_body` → 10 行 / 8 列（三列回加，值全 NULL）/ `pk_margin_north_daily`；再 `upgrade head` → 10 行 / 5 列 / 新主键。往返还抓出迁移自身一个 bug（改名后仍用改名前的表名集合判断，导致删列/改主键被跳过），已修。另补离线 SQL 分支（`op.get_context().as_sql` 时按规范前态直出 RENAME/DROP/ADD 语句），`alembic upgrade 20261216_owner_agenda_body:head --sql` 与 `downgrade ... --sql` 均可出语句；**整链 `upgrade head --sql` 仍会在 `20261120_e96689f307e0` 的拼音回填处失败**（那条迁移在离线模式没有连接可查，属既有问题，develop 上同文件一致，未在本片改）。
- 文档：`docs/data-model.md`（两融小节重写 + 存量单位提醒 + `market_intraday` 保留期 + `pool_flow` 保留理由与诚实备注）、`docs/collection-schedule.md`（16:25 表名、新增 16:35、item 148 注）、`docs/roadmap.md`（第 7 项收尾与仍缺）、`docs/data-bootstrap.md` / `docs/admin-console.md`（表名）。`margin_north_daily` 只保留在 changelog 历史条目与「原名/曾用名」说明里。
- 门禁（本 worktree，`.env` 从主 checkout 拷入；合并时 develop 已前进到 item 163，故计数为合并后口径）：`pytest -q` → **2267 passed, 1 skipped, 0 failed**（唯一 skip = `test_listener_installer.py:181` Windows ACL；`test_limit_pool_pagination.py:72` 在收盘后已有当日 `zt_pool`，会真跑并通过）；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261217_margin_trade_daily`；`scripts/check_docs.py` → 0 error / 0 warning；`scripts/check_holidays.py` → 0 error / 1 warning（2027 预测年）。
- 剩余风险：① 9 行 bootstrap 两融历史值仍是「亿元」，与现契约「元」不一致，做历史对比/画长序列前必须先 ×1e8 归一或重导；② 改名对历史报表/外部脚本的影响面无法穷尽——本仓已全改，仓库外若有人按 `margin_north_daily` 裸查库会断，需要在合并说明里点名；③ `pool_flow` 无业务读路径，保留是基于低成本与将来读侧的判断，不是现存消费者；④ 16:35 清理任务只在交易日跑（沿用调度器日任务守卫），周末不会补跑，但保留期本身按自然日算，周一跑一次会把跨周末的过期行一起删掉，口径可接受；⑤ 保留期是 env 配置，页面暂不提供后台调整入口。

### ✅ 已落地：本金池自助「模拟入账」+ 加钱入口提级（item 153，2026-11-24）

- 为什么改：模拟盘之前只有管理员能给人加本金（`POST /admin/capital/{principal_id}/grant`），owner 自己加钱既没有入口、也没有审计与上限；开户入口还埋在 `/me` → 股票账户 → `/capital` 两跳。owner 定案：让 owner 自己「页面上直接加（模拟入账）」。
- **新端点 `POST /api/v1/my/capital/deposit`**（`app/trading/api/capital_routes.py`，用例 `application/capital.py:DepositCapital`）：body `{amount, note?, request_id?, principal_id?}`。只进本金池（`total_capital` 与 `available_capital` 同步加），**不自动分配**到账户；账户的钱仍必须显式 `allocate`。与 `AdminGrantCapital` 的差别是语义：审计 actor 是 `owner`、`operator=user:<principal_id>`、备注可空，不是管理员代操作。
- 上限（配置项，`core/config.py`）：`capital_deposit_max_per_request=1_000_000`（= `MAX_ACCOUNT_CASH`，一次加满一个账户）、`capital_deposit_daily_limit=5_000_000`（= 5 个账户 × 单账户上限，与 `MAX_ACTIVE_ACCOUNTS` 对齐；再多也没有账户能装）。每日按**北京时间自然日**累计（`deposit_used_today` 走 `sum_capital_transfers(kind=deposit, since=当日 0 点)`，仓储新增 `sum_capital_transfers`）。超单次/超每日 → 422 `capital.deposit_over_request_limit` / `capital.deposit_over_daily_limit`，余额不变。
- 幂等：`Idempotency-Key` 头或 body `request_id`（头优先，≤64 字）→ `dedupe_key=capital:deposit:<principal_id>:<key>`，命中已有流水直接返回同一笔（`duplicate=true`），复用 `uq_capital_transfer_dedupe` 部分唯一索引；前端弹窗打开时生成 `crypto.randomUUID()` 作为 `request_id`，重试沿用，关掉再开才换新键。
- 权限：只认用户 JWT（apikey → 403 `auth.token_invalid`，item 132 口径不变）；body 的 `principal_id` 只做越权断言，与登录身份不一致 → 403 `capital.not_owner`（身份不取 body）。
- 流水与审计：`CapitalTransferKind` 新增 `deposit`（DB `kind` 是裸 text，**无迁移**）；`/my/capital/transfers` 照常可见，`operator=user:<principal_id>`、`account_id=NULL`。每次真实入账写 `audit_log`（action `my.capital.deposit`、actor `owner`、`subject_type=principal`，detail 带 amount/total_before/total_after/available_before/available_after/note/idempotency_key）；重复提交不写审计。
- `/my/capital` 增 `deposit_limits{max_per_request, daily_limit, daily_used, daily_remaining}`，前端输入框据此提示上限（`deposit_used_today` 与校验同一函数，口径不会漂）。
- 前端：`DepositButton`（`components/capital/deposit-dialog.tsx`）一份实现两处用——`/me` 概览把「我的本金」入口卡换成「本金池」卡（池中可用 + 总本金/已分配 + 加钱按钮 + 「模拟盘，不涉及真实资金」），`/capital` 页头加「加钱」按钮（少一跳）。弹窗校验金额 > 0 且 ≤ min(单次上限, 今日剩余)，成功 toast 回显新余额，重复提交提示「这笔已入账，没有重复加钱」。toast 用 shadcn 风格 `components/ui/sonner.tsx`（只吃主题 token，`main.tsx` 挂 `<Toaster />`）。
- 测试：`backend/tests/test_capital_deposit_153.py`（7 条，真库 + 真 app）——正常入账池/流水/审计一致；超单次与超每日 422 且余额、流水不变；`Idempotency-Key` 与 body `request_id` 两种重复提交只加一次且返回同一 `transfer_id`；apikey 403 `auth.token_invalid`；别人的 `principal_id` 403 `capital.not_owner`、未登录 401；入账后账户现金不变、`allocate` 仍须显式调用。
- 验证（rebase 到 item 148 后的 develop 再跑）：全量 `pytest -q` **2274 passed / 1 skipped / 0 failed**（唯一 skip = `test_listener_installer.py:181` Windows ACL）；本片开发时曾见 2 条 `test_pagination_envelope.py` 失败（断言写死当日 sprint-pool=56，属既有数据漂移），item 148 已把该断言改成关系断言，合并后不再复现；`ruff check app tests` → All checks passed（`ruff check ... scripts` 仍有 6 条既有告警，均在未改动的 `backend/scripts/*`）；`alembic heads` 单头 `20261217_margin_trade_daily`（本片**无迁移**）；`scripts/check_docs.py` 0 error；前端 `npx tsc -b` / `npm run build` / `npm run lint` 通过（lint 仅既有 11 条 no-locale-time warn）。真链路：进程内 ASGI 用临时 principal 打 `GET /my/capital`（100 万，limits 500 万）→ `POST deposit 200000`（200，total/available 120 万，transfer 62，审计 `my.capital.deposit`）→ 同 `Idempotency-Key` 重放（200 `duplicate=true`，同一 transfer_id，余额不再加）→ `amount=1000001`（422 `capital.deposit_over_request_limit`）→ 流水 1 行、账户 0 个。
- 附带修：`tests/test_agent_delete_db.py` 的 `delete_client` 从 session 级改函数级——它把 `require_user` 覆盖成「冒充 999151」挂在进程唯一的 `app` 上，session 级会泄漏到后面所有模块（本片真库用例首次暴露：请求全落到不存在的 999151）。

### ✅ 已落地：计划状态变更留痕 + 执行轮次可追溯（item 156，2026-11-24）

- 动机：owner 在 `/me/agents/3`「记忆」tab 反馈「这些计划没有闭环？仅显示到期没有执行过程？和状态修改？」。查实：计划有完整状态机（`backend/app/agent/domain/models.py:37 PlanStatus` + `PLAN_TRANSITIONS`）和到期自动收口（`backend/app/agent/application/wake.py:242 ExpirePlans`），但 `UpdatePlan.execute` 只写 `plan.status`，**不留任何痕迹**——「为什么从 active 变 invalidated」「谁在什么时候改的」无从查起，前端也只渲染当前状态与到期时间。
- **留痕落 `audit_log`，不建历史表**：`docs/observability.md` 已把「改计划」列为必须审计的写操作，审计自带 `subject_type/subject_id/detail/created_at` 且按月可查。再建 `plan_history` 会让同一事实有两个来源（审计说 A、历史表说 B 时无从裁决），且当前 head 的迁移是 `20261216_owner_agenda_body`，为本能力单开一张表不划算。代价：历史查询是「按 subject 查审计 + JSONB 取 detail」，需在应用层过滤老格式（只有 `fields` 没有 `from/to` 的审计）。
- 写侧三条路径：①**创建**：`POST /plans` 的审计 `detail` 补 `"to": "draft"`，时间线有起点；②**agent 改**：`PATCH /plans/{id}` 在状态真正变化时写 `detail={"from","to","reason","session_id"}`（纯字段编辑仍只记 `fields`，不产生假历史；跳步 409 在审计前就抛，**不留痕**）；③**到期收口**：`SqlAgentRepository.expire_plans` 先取出待过期行再做 UPDATE，逐条写 `actor_type="system", actor_id="plan-expiry", reason="到期自动收口"`（放在仓储里是因为该路径同时被调度器和 REST 调用，application 层拿不到 session，而仓储内写审计在 `system/infrastructure/config_repository.py:142` 已有先例）。
- **触发者识别**：`X-Arena-Session` 头由 listener 注入（`wake:{run_id}`），REST 在写审计前用 `SqlEventStore.get_run_by_session` 校验该 run 属于当前 agent，防止串号/伪造；校验不过就丢 session 而不是记错的 run。`plan_update` 新增可选 `reason`（≤500 字，optional，老调用不带照常工作）。
- 读侧：`AgentRepositoryPort.list_plan_status_changes(plan_ids, limit_per_plan=50)` 一次查多计划；新 `backend/app/agent/application/plan_history.py` 把审计行翻成 `{from,to,at(+08:00),reason,actor_type,actor_id,session_id,run}`；`GET /plans` 与 `GET /my/agents/{id}/memory` 的每条计划**新增 `history` 数组**（升序，`from=null` 表示创建），现有字段一律不变。
- 前端：`agent-feed.tsx` 计划详情加「状态变化」时间线（时间 + `from → to` + 触发者 + reason，空态说明「本功能上线前的变更没有记录」）；列表项状态徽标保留，命中「24 小时内变过」加一个小圆点（`frontend/src/lib/plan-history.ts` 纯函数，配 `node:test` 3 条）。
- **「执行过程」调研结论**：计划表**没有** `run_id`/`trace_id` 字段，但不需要新模型也能串——listener 每次唤醒会把 `X-Arena-Session: wake:{run_id}` 注入 MCP 配置并透传到 REST，这条 session 就是精确的轮次关联键，本片已把它写进审计并在 `history[*].run` 里带出 `{session_id,state,outcome,origin,access,started_at,ended_at}`。**局限**：只有「agent 改计划」能拿到 session；到期收口是系统任务（`run: null` 但 `actor_type=system` 已说明来源）；历史里已有的老变更 session 字段为空。**没有**做「按时间窗猜 run」——猜出来的归属比空着更误导。
- 测试：新增真库用例 `backend/tests/test_plan_status_history.py` 3 条（合法变更留痕且升序、跳步 409 前后历史不变、到期收口记 system 且 reason=到期自动收口），自带临时 principal/agent/apikey 并全清；前端 `frontend/src/lib/plan-history.test.ts` 3 条。两个 Fake 仓储补 `list_plan_status_changes` 空实现。
- 真库实测（agent 3，in-process ASGI 打真库，不动 8700 常驻进程）：建 `plan-item156-verify-timeline` → `draft → active（验收：模拟 agent 决定按计划执行）→ invalidated（验收：模拟标的走坏，计划作废）`，`GET /plans` 的 `history` 三条按时间升序、`at` 带 `+08:00`、`reason` 原样；`audit_log` 落 3 行（`actor_type=agent`、`actor_id=3`）。验收计划状态为终态 `invalidated`，不出现在「活着的计划」里，owner 可忽略或删除。
- 门禁（rebase 到 `origin/develop=9c6a886` 后重跑，本 worktree，DATABASE_URL 取自主 checkout `.env`）：`pytest -q` → **2277 passed, 1 skipped, 0 failed**（唯一 skip = `test_listener_installer.py:181` Windows 无 ACL；开发中曾见 2 条 `test_pagination_envelope.py` 失败，是断言写死当日 sprint-pool=56 的既有数据漂移，item 148 已改成关系断言，rebase 后不复现）。`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261217_margin_trade_daily`（**无迁移**）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `npm run build`（`tsc -b` + vite，✓ built in 9.06s；本 worktree 的 `node_modules` 是指向主 checkout 的软链接且缺 item 153 引入的 `sonner`，已在本 worktree 内 `npm install` 落成真实目录，未动主 checkout）。
- 剩余风险：①「记忆」tab 的列表只列 open 状态计划，invalidated/executed 的计划在那里看不到时间线（要在 `plan_list` / REST 里看）——要不要把「最近关闭的计划」也带进记忆快照，是产品取舍，本片未改；②老变更没有历史（功能上线前的 `active → invalidated` 无法补），空态已明说；③`expire_plans` 的 SELECT + UPDATE 不在同一行锁里，并发调用可能重复写 system 审计（幂等上无害：时间线会多一条同 from/to 的记录，但 count 只对一次；调度器 5 分钟一次、REST 手动调用极少，暂不加锁）；④`list_plan_history` 每个计划取审计上限 50 条，超过的旧记录不返回（时间线够用，不是全量导出）。
### ✅ 已落地：agent 打开「账户维度」（item 159，2026-11-24）

- 动机：owner 定「比赛账户本来就是给 agent 参赛用的」——比赛户对 agent **可交易**，但 agent 之前根本不知道自己绑了两个户。六个账户类 MCP 工具都没有 `account_id`，后端 `resolve_account` 在「带 agent 身份但没指定账户」时直接取 `bindings[0]`，agent 永远只看到最先命中的那个户（实测 #9，20 万），在 #17（10 万比赛户）上下单是不可能的，且日志里也看不出它想动哪个户。
- **默认户口径改成「个人户优先」**（`backend/app/trading/application/orders.py` 的 `_default_binding_account`）：在所有未撤销绑定里挑 `source='personal'` 中**最早绑定**的那个（`created_at` 升序、缺失排最后、同刻按 `id` 升序），没有个人户才退到第一条绑定（比赛户可交易）。原来 `bindings[0]` 恰好是个人户只是数据巧合，不写死在代码里。
- **新路由 `GET /api/v1/portfolio/accounts`**（`trading/api/routes.py` → `portfolio.list_accounts`）：只列该 agent 全部未撤销绑定的账户，每项 `account_id/name/source/contest_id/cash/equity/position_count/is_default`；别人的账户压根不出现（不是 403）；一个都没绑返回 404 `account.not_bound`（空列表会被 agent 误读成「我没有账户」）。
- **六个工具加可选 `account_id`**：`account_query` / `position_query` / `order_query` / `trade_query` / `order_cancel` / `order_place`，不传走默认户、传了没绑过 404 `account.not_found`；另加 `account_list`（总数 78 → 79）。不传时**不拼 `account_id=None` 参数**（那会 422，默认户逻辑根本走不到）。
- **响应回显账户维度**：资金/持仓/委托/成交的 fact 顶层带 `account_id/account_name/source/contest_id`；下单/撤单的 fact 顶层带 `account_name/source`（嵌套 `account` 原样保留）。这是本片最重要的一条——agent 不能「以为是 20 万的户、实际在动 10 万的户」。
- **比赛户可交易**：确认 `order_place` 链路对 `source='contest'` 无额外拦截（唯一命中是 `capital.py:169` 的转出限制，与本片无关），未新增任何限制；`withdrawable_cash` 恒 0 的规则保留不动。`capital_pool_get` 的 `accounts.active` 只数个人户，返回里**只加** `counting="source=personal"` 标清口径，计数逻辑未动。
- 文档：`docs/mcp-tools.md`（交易表 9→10 行、全局重新编号 1..79、总数 78→79、多账户硬约束、9.1 字段契约补账户回显）、`docs/api-reference.md`（持仓/交易段改为绑定口径 + 新路由 + 各路由 `account_id`）、`docs/risk-control.md`（多账户仓位/日亏**按账户各自算不合并**）、技能包 `tools-trading.md`（代表工具加 `account_list`，切分来自 mcp-tools.md）。
- 门禁：见下方「验证」（本轮实测数字）。
- **发现的脏数据（未改，留给数据侧）**：账户 `#17` 的 `source='contest'` 但 `contest_id IS NULL`，因此 `Account.is_contest`（按 `contest_id is not None` 判定）为假——它的 `withdrawable_cash` 不是 0，下单时被同步成 `cash - frozen`（实测 100000 → 99000）。对照 `#26`（`source='contest'` + `contest_id=1`）`withdrawable_cash` 恒 0。也就是说「比赛户资金锁定」这条规则实际按 `contest_id` 生效，`source` 只是标签；两者不一致时以 `contest_id` 为准。本片按要求只报不改。
- **另一处数据巧合**：仓库 `list_bindings_by_agent` 排序是 `is_default desc, created_at desc, id desc`，所以 `bindings[0]` 之前恰好是 #9 是因为它是 `is_default`，而不是「最早绑定」——旧注释的说法与实现不符，已随本片一起改掉。

### ✅ 已落地：行情首页加载慢（item 158，2026-11-24）

- 现象（owner 2026-11-24 11:15 盘中实测，本机 8700）：`/market/sector-water` 1.392s / `auction-board` 1.203s / `ranking` 0.953s / `news` 0.897s，其余 ≤0.28s；`MarketPage` 一次渲染 ~15 张卡各自发请求，首屏全并发 **2.2s**。
- **复现口径**：写 `bench_home.py`（ASGITransport 打真 app、真库、不起端口），同一交易日同一参数，先预热再取 3 次中位数；改前数字在 develop(605f634) 主 checkout 上跑，改后在 item 158 worktree 上跑（`PYTHONPATH` 指向 worktree，否则 editable install 会加载主 checkout 旧代码——第一轮数字没变就是这么踩的）。
- 三个真根因（都不是「上游慢」，也都不需要缓存）：
  1. **sector-water 全表物化**：`SyncRepository.sector_water()` 用 `select(SectorDaily).where(kind==…).order_by(trade_date.desc())` 把 kind 下 **69,936 行**（`sector_daily` 全表 161,533 行 / 147 天）全拉进内存再在 Python 里挑最近 6 个交易日 → 1204ms。改成两步 SQL：`select distinct trade_date ... order by desc limit 6` 再 `where trade_date in (...)`，**38ms**（32×）。
  2. **auction-board 逐行反查 K 线**：`SyncRepository.auction_board()` 的 `left join lateral (… from kline_daily … limit 1) on true` 对当日 5,560 行**逐行**做索引反查，冷缓存 `EXPLAIN ANALYZE` 5,403ms（loops=5560）；把 `a.prev_close is null` 写进**子查询 where**（写进 `on` 仍 99.7ms）后 warm **118ms**、冷启 `kline_daily` 索引扫描 "never executed"。响应体 63.4KB 与改前逐字节一致。
  3. **news 全表物化去重分页**：`GetNews` 无 `source` 时把最多 `NEWS_SEARCH_MAX=60000` 行（含 `content`）拉进内存，再 `merge_same_title` 去重、再 Python 切片 → 705ms。新增 `SyncRepository.search_news_dedup_page()`：`count(distinct title_key)` 出总数 → `page_meta` 收敛页号 → `select(distinct on (title_key))` 只取当页 id（排序 = 主源优先级 `cls<wscn<ths` → `published_at desc nulls last` → `id`）→ join 回 `News` 取本页正文，**131ms**（5.4×），`total=17929` 与旧口径一致，`scan_truncated` 不再可能为 true。
      - `title_key` 用 `coalesce(nullif(left(regexp_replace(title, <NEWS_TITLE_SPACE_RE>, '', 'g'), 40), ''), id)`；那个正则字符类是 Python `re.sub(r"\s+")` 的**完整 Unicode 空白口径**——PG 的 `\s` 只认 ASCII，全角空格/U+3000 会让同题分叉（实测 total 会变 17930，加上该集合后与 17929 对齐）。
  4. **ranking 的 0.9s 是自伤**：`eastmoney.py:_fetch_ranking_window` 在 `collected` 已够 `skip+need` 后仍先 `pn += 1; await asyncio.sleep(0.9)` 再回到 while 条件退出——首页 20 条白等 0.9s（缓存命中时 fetchcalls 仍为 1，证明不是上游）。加 `if len(collected) >= skip + need: break`，**909ms → 2.6ms**（命中）/ 冷启 375ms。
- **不改契约**：四个端点响应体与改前 **逐字节一致**（`as_of` 时间戳除外），没有删字段、没有截断（`auction-board` 63.4KB / `news` 130.6KB / `sector-water` 1.1KB / news 带 `q` 第 2 页 31.7KB 全同）。
- 前端去重复请求：`main.tsx` 的 QueryClient 默认 `staleTime: 0 → 5000`（同一 queryKey 的第二个观察者挂载时会再拉一次；刷新节奏仍由各 hook 的 `refetchInterval` 决定），并给首页几个 hook 补显式 `staleTime`（ranking 盘中 2s/盘后 60s、auction-board 15s、seal-snapshot 15s、sector-water 30s、sector-board 30s、sector-flow 5s）。
- 测试：`test_news_merge.py` / `test_news_api.py` 的 fake repo 补 `search_news_dedup_page` 同契约（并把「先取候选再归并」的断言改成「归并在 SQL 里，不再调 `search_news`」）；`merge_same_title` 保留为**等价性 oracle**（生产已不调用，docstring 写明两处必须同步改）；`tests/test_pagination_envelope.py` 两条**先存失败**（写死真库强势股池 56 只，今日 83 只，develop 同样红）改成数据无关断言（`total>=1`、`complete is (total<=200)`、越界页 `page==total_pages` 且本页条数自洽），不是改测试迁就今天的数据。
- 实测（同一 bench、同一交易日）：
  | 端点 | 改前 | 改后 |
  |---|---|---|
  | sector-water | 1204ms | **38ms** |
  | ranking | 909ms | **2.6ms**（冷启 375ms） |
  | news | 705ms | **131ms** |
  | auction-board | 156ms | **118ms**（冷启 5403ms → 子查询剪枝） |
  | limit-up-ladder | 215ms | 141ms（上游抖动，未改） |
  | 首屏 11 请求全并发 wall | **2196ms** | **293ms** |
- 门禁（本 worktree）：`pytest -q` → 2250 passed / 2 skipped / 0 failed；`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261216_owner_agenda_body`（**无迁移**：sector_water/auction_board 走既有索引，news 的 `distinct on` 在 20,713 行上 <140ms）；`scripts/check_docs.py` → 0 error / 0 warning；前端 `tsc -b` / `npm run build` / `npm run lint`（0 error，11 条既有 `no-locale-time` warn）/ `npm test` 全过。
- **未做（有意）**：①首页接口合并（`sector-water` + `sector-flow` + `sector-board` + `sector-pool` → 一个 `/market/sectors`）只给方案：合并后首屏请求数 11 → 8、少 3 次 HTTP 往返（本机 ~1ms/次，收益主要在浏览器连接数与前端渲染次数，不在后端耗时），代价是四个 hook 全要改、`/market/sector-board` 的分页/搜索会变成可选参数；等首页其余端点也降到 ms 级再谈，别先合并不准的接口。②ranking 读库仍缺 `securities` 流通股本（roadmap 缺口 #10 未动，采集中枢另排）。③`search_news_dedup_page` 未加 `(title_key)` 表达式索引：20k 行全表 count 已经 <140ms，等 `news` 上量再加。
- 剩余风险：①`distinct on` 的排序键与 `merge_same_title` 必须始终一致，改归并规则时两处同改（已写进 docstring，测试用 oracle 兜）；②`sector_water` 的「最近 6 个交易日」现在按 `distinct trade_date` 取，某天整类板块没采到会**顺延到更早的一天**（与旧行为一致，不是新引入）；③`auction_board` 的 lateral 剪枝依赖 `kline_daily(code, trade_date)` 索引，若将来换表结构要重跑 `EXPLAIN` 确认 "never executed"；④bench 是 ASGITransport 进程内口径，比 owner 的本机 HTTP 实测少 ~100–300ms 网络/序列化开销，首屏真实值应在 400–600ms 区间——**收盘后请在 8700 复测确认 <500ms**。
### ✅ 已落地：终态流式气泡不再常驻单聊（item 164，2026-11-24）

- 为什么改（owner 2026-11-24）：`/chat` 的 DmView 里 `StreamingBubble` 反复出现「已中断（用户取消）」并且**一直占着视图**，刷新即重现。查下来不是用户点的取消，而是**旧轮次的终态被当成「还在跑」**：`activeBatchId` 只在 agent 消息落库时才前进，失败/被杀的轮次永远不落库；`useTurnStream` 一回放到 `error` 就把 status 置 `error`，而 `AgentChat` 的 `showStream` 判据是 `status !== "idle"`，于是一个几小时前就结束的轮次被每帧当实时气泡渲染。
- 前端（本片只改前端，后端由后续切片统一处理）：
  - `TurnStreamState` 增两个字段：`batchId`（这份状态属于哪一轮）与 `timedOut`（`payload.timed_out`，与 `cancelled` 分开）。`batchId` 是为了挡住「换 batch 的那一帧 effect 还没重跑、stream 里还是上一轮终态」的闪烁。
  - `AgentChat`：`activeStream = stream.batchId === activeBatchId ? stream : null`；`showStream` 只在 `streaming / cancelling` 为真（运行中、取消中行为不变）；`status === "error"` 改走新的 `TurnFailureRow`。
  - `TurnFailureRow`（`components/chat/message-bubble.tsx`）：一行小字 `已中断` / `超时已中止` / `本轮失败`，文案全部取自事件 payload（`cancelled / timed_out / message`），**前端不替后端编「用户取消」这类归因**；`title` 与点开后都显示原始 `error`，已流出的半截内容用 Markdown 保留。
- 不改后端：粘性 cancel（`GetTurnCancel` 按 batch 永久为真）与唤醒重投环（`get_run_by_session` 取最早一条 run、`CompleteWake` 幂等空转、一次 claim 5 条同时开 run）都在共享事件中枢，另开切片统一改；本片只保证即使重投还在，前端也不会被一个已结束的轮次长期占版面。
- 文档：`docs/agent-lifecycle.md` §S2 补 `timedOut / batchId` 字段与「终态折叠」口径。
- 真机验证（无头 Edge + CDP，真库真后端；worktree 的 vite 起在 `127.0.0.1:5175`，API 走 `127.0.0.1:8700`，用户 `awu`，出问题的 agent 4 / batch `turn-e03596dc-...`）：改前 `/chat` 一进来就请求 `GET /api/v1/turns/turn-e03596dc-.../events`，底部红框气泡「已中断 / 已中断（用户取消）/ 已中断」；改后同一 URL 只剩 `agent ⚠ 已中断` 一行小字，`p.text-destructive` 数量为 0，点击该行后 `已中断（用户取消）` 才出现在正文（CDP 探针返回 `false|true`），控制台 0 错误。
- 门禁（本 worktree）：`npx tsc -b` → 通过；`npm run build` → ✓ built in 8.44s；`npm run lint` → 0 error / 11 warn（全是既有 `no-locale-time`）；`npm test` → 35 tests / 0 fail；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error / 0 warning；`pytest -q`（带真库 `.env`）→ **2259 passed, 2 failed, 2 skipped**，两条失败是既有问题（`tests/test_pagination_envelope.py` 断言写死 `total==56` / `total_pages==6`，实际 83 / 9，item 154 已记录，与前端无关）。
- 剩余风险：①折叠行只对「当前 activeBatchId」生效，用户接着发下一条后上一轮的失败行不再显示（它本来就不落库，历史里查不到）——要保留得让后端把终态写进 `chat_message`；②「已中断」仍无法区分「用户点的」与「系统重投被杀」，要等后端 cancel 语义（按 run 而非按 batch）改了才有真实来源；③没做重试按钮：重试要重发原始用户消息，属另一片。
### ✅ 已落地：/chat 会话列表溢出修复 + 未读角标 + 群聊入侧栏 + 长消息折叠（item 165，2026-11-24）

- 为什么改（owner 2026-11-24 在 `/chat` 一次提 4 条，都在「会话列表 / 左侧栏」这条链路上）：①预览文本「已完成 wake:541 炸板复核。志特新材截至 11:53:54 报 9.96 元…」整段铺开撑破列表；②会话行看不到未读角标；③群聊只在别处、左侧栏只有单聊；④一屏只看得到一两条长消息。
- **根因一条**：Radix ScrollArea 在 `@radix-ui/react-scroll-area` 的 viewport 内容层注入 `style: { display: "table", minWidth: "100%" }`（dist/index.mjs:199-210），内容按 max-content 撑开，于是 `truncate` / `min-w-0` 全线失效——实测 288px 的列表里行宽 1199.1px、预览 `span` 1109px、未读角标右缘在 x≈1178（早就被裁在容器外）。「文本溢出」和「看不到未读角标」是同一个 bug 的两个面。320px 下列表自身被父 flex 项撑到 1216px，父级 `overflow-hidden` 只是把溢出藏掉了。
- 改法①（溢出）：`conversation-list.tsx` 新增 `const SCROLL_VIEWPORT_CLASS = "h-full [&_[data-radix-scroll-area-viewport]>div]:!block"`，两个 `ScrollArea`（聊天 / 通讯录）共用，把内容层压回 `block`，宽度才跟随容器；行 `button` 补 `min-w-0`；列表根从互相冲突的 `w-[288px] shrink-0 max-md:w-full` 改成 `w-full min-w-0 md:w-[288px] md:shrink-0`；`ChatPage.tsx` 列表外层 flex 项补 `min-w-0`（修 320px 被内容撑宽）。
- 改法②（未读角标）：**不改后端契约**——未读数服务端早就给了：单聊 `GET /agent/inbox` 的 `unread`（`room-types.ts:114-125`，10s 轮询）、群聊 `GET /rooms?with=preview` 的 `unread`（`room-types.ts:74-88`，按 `owner_last_read_seq` 算）。原实现 `UnreadBadge` 已经 `count<=0 return null`、`>99` 显示 `99+`，缺的只是被上面那条 `display: table` 裁出视野。本片只补 `aria-label={`${count} 条未读`}`。
- 改法③（群聊入侧栏）：`chats` tab 的过滤条件本来就是 `c.kind === "dm" || !c.archived`（群聊与单聊同列、按最后消息倒序），群聊点击走 `ChatPage` 的 `room:` 分支进入现有群聊视图；旧入口（`ChatPage` 里的群聊 tab / 路由）**未删**。视觉区分：`Row` 新增 `cornerBadge` / `cornerBadgeLabel`，头像容器改 `relative`，群聊在右下角显示成员数小角标（`aria-label="N 个成员"`），头像用 `Users` 图标，单聊仍是 bot/引擎图标。
- 改法④（长消息折叠）：新增 `frontend/src/components/chat/collapsible-content.tsx`——`COLLAPSE_MAX_HEIGHT = 320`（约 14 行 text-sm），`useLayoutEffect` + `ResizeObserver` 量未裁剪内层的 `scrollHeight`（阈值 `maxHeight + 8`，避免亚像素抖动），超过才折叠；折叠态 `max-height: 320px; overflow: hidden`，底部 32px 渐隐（`pointer-events-none`），按钮 `data-collapse-toggle` + `aria-expanded`，文案「展开全文」/「收起」+ `ChevronDown/Up`。**裁的是显示不是数据**：正文整段始终在 DOM 里（实测折叠态 `textLength` 与展开态一致），复制/引用/`@` 都不受影响。接在 `message-bubble.tsx`（单聊）与 `room-thread.tsx`（群聊）的气泡正文上，用户气泡渐隐色跟 `bg-primary` 走；撤回占位不折叠。选了「折叠」而不是「紧凑模式」：折叠是默认生效、零配置，符合 `frontend/CLAUDE.md` §0.2「能靠默认值免掉的选择就不给选择」；紧凑模式会多一个常驻开关加一层字号密度，收益只有折叠已经覆盖的那部分。
- 为什么不是「数据层截断」：`conversation-types.ts` 的 `dmPreview` 原来 `last.content.slice(0, 80)`，列表短是短了但数据被砍（复制/搜索/将来的摘要预览都拿不全）。改成全文下发，省略号交给 `truncate`；这也让 `ChatPage` 的 DM 与 `room.last_message_preview` 两条预览口径一致。
- 证据（无头 Chrome + CDP，临时 harness 渲染真实 `ConversationList` / `MessageBubble`，vite 5237）：①320px：列表 318 / scrollWidth 317、行 301 / 301、预览 clientWidth 211 / scrollWidth 1077（单行 ellipsis）、未读角标右缘 300 在容器内；②768px / 1440px：列表 288 / scrollWidth 287、行 271、预览 181 / 1077、角标右缘 270；三档三行实测：阿戊（bot，未读 12）/ 早盘作战室（users，未读 3，成员角标 5）/ 小乙（bot，未读 0 不显示）；③折叠：长消息 `data-collapse=clamped` 高 320、按钮「展开全文」，点击后 `expanded=true` 高 1539、按钮「收起」；短消息 `data-collapse=full` 高 40、无按钮。harness 与测量脚本交付前已删除，未进仓库。
- 测试：新增 `frontend/src/lib/conversation-types.test.ts`（`node --test`，4 条：群聊与单聊同列表且成员数/未读正确、未读取服务端值且 0 保留为 0、长预览原样带出不截断、按 `last_message_at` 倒序）。
- 文档：`docs/chat-ui.md` 更新「会话列表」摘要口径（数据不截断、渲染层单行 truncate）、群聊成员数角标、未读徽章数据来源与 `aria-label`、ScrollArea 内容层 `display: table` 这条坑、长消息折叠规则；`frontmatter.updated` 改 2026-11-24。
- 门禁（本 worktree）：`npm run typecheck`（`tsc -b`）通过；`npm run build` → ✓ built in 8.71s；`npm run lint` → 0 error / 11 warn（全是既有 `no-locale-time`，本片未新增）；`npm test` → 39 tests / 0 fail；`scripts/check_docs.py` → 0 error / 0 warning。
- 剩余风险：①`SCROLL_VIEWPORT_CLASS` 依赖 Radix 的 `data-radix-scroll-area-viewport` 属性与「内容层是直接子 div」这两个实现细节，升级 Radix 大版本要重新跑一遍三档宽度（没有自动化守卫，`npm test` 只看纯函数）；②折叠阈值 320px 是固定像素，暗色/缩放/将来加大字号时「约 14 行」会漂，且 `ResizeObserver` 在首次渲染前有一帧未折叠（内容极长时可能闪一下）；③未读角标依赖服务端 10s 轮询，当前打开的会话靠本地清零，没有 `last_read_at` 推送，切回列表最多延迟 10s；④群聊成员数来自 `room.memberCount`（`agent_ids.length`），只包含 agent 成员不含 owner；⑤真实页面验证用 harness 复刻 `ChatPage` 的容器结构（`ChatPage` 需要登录与真库），未在盘中打开 5173 做端到端点击验证——留给合并后的回归。

### ✅ 已落地：/chat 未读角标统一挂到头像 + 删掉会话列表多余的 @ 按钮（item 166，2026-11-24）

- 为什么改（owner 2026-11-24）：「这里agent头像不显示角标。我之前的需求是在对话框里显示角标。」（指身份栏 agent 头像）「删除这个按钮」（指会话列表底部那个孤零零的 `@`）。
- **「之前的角标需求」查证结论：是 DM 未读角标，不是在线/运行中**。证据是 `86c2ffc feat(chat): DM 未读角标——已读游标 + 打开会话推进`（2026-11-23）的提交正文：「群聊未读早已可用（`chat_room.owner_last_read_seq`），DM 侧却硬编码 `"unread": 0`，前端 `UnreadBadge` 永远不亮。补上 DM 这一半」，配套表 `chat_dm_read(principal_id, agent_id, last_read_id, updated_at)`；口径写在 `docs/chat-ui.md:196`（1–99 显示数字，>99 显示 99+，切进会话即清零）与 `docs/agent-wake-flow.md:257`（未读红点按 `chat_dm_read.last_read_id` 算）。→ 角标本体早就存在（`identity-rail.tsx` 里就有），owner 看不到的不是功能缺失，是**渲染**问题。
- 根因（headless Chrome 实测，不是推测）：身份栏滚动容器 `flex min-h-0 flex-1 flex-col items-center overflow-y-auto` 在 `items-center` 下宽度收缩成按钮的 40px，而 `overflow-y:auto` 按 CSS 规则把 `overflow-x` 也算成 `auto`，于是 `-right-1 -top-1` 的角标被裁——量到容器 `width=40 / overflow-x=auto`，角标 `top=73` 对容器 `top=77`（**顶端裁 4px**）、`right=59.5` 对容器 `right=55.5`（**右沿裁 4px**），红块只剩大半个并贴着按钮边，观感就是「没显示」。
- 改法（一处实现、两处共用）：
  - 新增 `frontend/src/components/chat/unread-badge.tsx`：`UnreadBadge({count, className})`，>0 才渲染、>99 显示 `99+`，全项目唯一实现。
  - 新增 `frontend/src/components/chat/agent-avatar.tsx`：`AgentAvatar({name, icon, online, unread, size})` = 头像 + 在线点 + 角标。角标挂在**头像外层的 `relative` 容器**上——不能放进 Radix `Avatar` root，它自身带 `overflow-hidden`，放里面同样会被裁；`size="md"`（36px）给身份栏、`"sm"`（32px）给会话列表。
  - `frontend/src/components/chat/identity-rail.tsx:98` 滚动容器补 `w-full px-2 py-1.5`（撑满 + 给角标留出裁剪区之外的余量）；`:118` 原先内联的「首字头像 + 在线点 + 角标」三段 JSX 换成 `<AgentAvatar size="md" />`。
  - `frontend/src/components/chat/conversation-list.tsx:53` 行头像换成 `<AgentAvatar unread />`，副标题行里原来那个未读徽章删掉（同一条会话不再出现两处红点）。
  - `conversation-list.tsx` 底部 `@` 按钮连同 `div.mt-1.5.flex.px-1` 整块、以及随之不再使用的 `Tooltip/TooltipContent/TooltipTrigger/Badge` 导入一并删除。删前确认无外部依赖：`ConversationList` 的唯一调用点是 `frontend/src/pages/ChatPage.tsx:146`，`onCreateRoom` 仍被「建群」按钮使用；`UnreadBadge` 是文件内局部函数（已抽出）；`@` 的说明文案在 `frontend/src/components/chat/room-view.tsx:249`（群头成员徽章 tooltip）已有同一句，删掉列表底部这个不丢信息。
- 文档：`docs/chat-ui.md` 会话列表「未读徽章」一行补「挂在会话头像右上角（与身份栏同一个 `AgentAvatar`）」；§六 P3 行把「DM 未读恒 0，游标待补」更正为「DM 未读按 `chat_dm_read.last_read_id` 算」（86c2ffc 之后该行已过时）。
- 验证（worktree 内、真组件渲染）：临时入口 `.tmp/badge-harness/live`（mock 三条会话，vite 起在 5179，跑完已 `taskkill /F /T` 释放端口；`.tmp` 不入库）截图——身份栏两条会话头像右上角红色 `3` / `12`、会话列表三行头像右上角 `3` / `12` / `5` 全部完整显示；修前同结构 harness 的截图里角标顶端与右沿是被切平的。
- 门禁（本 worktree）：`npx tsc -b` → 通过（无输出）；`npm run build` → ✓ built in 8.71s（chunk>500kB 为既有警告）；`npm run lint` → 0 error / 11 warn（全是既有 `no-locale-time`）；`npm test` → 35 tests / 0 fail；`scripts/check_docs.py` → 0 error / 0 warning。
- 剩余风险：①没用真库真后端跑「agent 回一条 → 未读变 1 → 打开即清零」的端到端（本片只动渲染层，`unread` 仍来自 `/agent/inbox` 的 `items[].unread`，口径未变）；②`99+` 角标比头像宽，最窄的 `compact` 身份栏（56px）下约贴边 6px，建议真机瞄一眼；③会话列表「通讯录」Tab 仍不显示未读（原行为：名录不是收件箱），若 owner 要求统一再改。

### ✅ 已落地：/chat「接入 agent」接入管理页那套提示词 + 群管理「添加成员」（item 167，2026-11-24）

- 为什么改（owner 2026-11-24 原话）：「这里支持添加 agent，**将 agent 管理那一套绑定的提示词添加过来**。」「增加在这个窗口增加添加成员的快捷按钮，修改一下添加 agent 的提示词，**复制到 claude/codex 等粘贴**，支持在添加成员的同时让他进入群聊。」
- 根因：`ChatPage` 的「接入 agent」和「建群」共用同一个 `createOpen` 状态，点身份栏的 `+ 接入`（`frontend/src/components/chat/identity-rail.tsx` 的 `aria-label="接入 agent"`）弹出来的其实是**建群**弹窗；会话列表底部只有「建群」，没有接入入口；群管理弹窗只能从「可添加」里勾已有 agent，没有一条「接入 / 新建 agent」的路。
- **抽共用组件（不写第二份接入流程）**：`frontend/src/components/agents/agent-connect-card.tsx` 新增导出 `AgentConnectPanel({agentId, defaultTab})`——把原 `Card` 内部的 Tabs（配对码 / apikey 与配置）连同 `PairingTab` / `ApiKeyAndConfigTab` 一起暴露，`AgentConnectCard` 退化成 `Card` 外框 + 这个 panel（agent 详情页设置抽屉照旧用它）。新增 `frontend/src/components/agents/agent-connect-dialog.tsx` 的 `AgentConnectDialog`：选 agent（`Picker`）/ 现场 `CreateAgentDialog` 新建 / 可选「加入「群名」」+ `AgentConnectPanel`；对话页与群管理共用这一个弹窗。
- **接入入口两个，都开同一个弹窗**：`frontend/src/components/chat/conversation-list.tsx` 底部新增 `+ 接入 agent`（必填 prop `onConnectAgent`，`PlugZap` 图标，与「建群」上下排）；`frontend/src/pages/ChatPage.tsx` 把 `IdentityRail` 的 `onConnectAgent` 从 `setCreateOpen(true)` 改成 `setConnectOpen(true)`，并渲染 `<AgentConnectDialog agents={agents}/>`。原来那个「点接入弹建群」的 bug 就此消失。
- **「添加成员」+ 同时入群**：群管理弹窗「成员」标题右侧加 `Button`「添加成员」→ 打开同一个 `AgentConnectDialog`，传 `onJoinRoom={(id) => addMembers.mutateAsync([id])}`、`memberIds={room.agent_ids}`、`initialAgentId` = 第一个还没进群的 agent；弹窗里选中 agent 出「加入「群名」」按钮（已在群里显示 `已在群里` 徽章），点「新建」建完自动入群（省一次点击）。
- **入群接口结论（不动后端）**：`POST /api/v1/rooms/{room_id}/members`（`backend/app/agent/api/rooms_routes.py:213`，body `{agent_ids: [int]}`，`AddRoomMembers` 限 8 人、只能加自己的 agent）**已经存在**，前端 `useAddRoomMembers` 也早就有——「添加成员同时入群」直接调它，不需要新接口。反过来 **agent 侧没有「自助入群」接口**（`backend/app/agent/api/mcp_server.py` 没有群聊工具，agent 只能回灌已加入房间的消息），所以也不存在「把入群指令写进提示词」这条路：成员关系一律由 owner 这一侧建立，提示语保持 onboarding 那 5 步（读接入说明 → 配对码换 apikey → 写 MCP 配置 → `agent_whoami` 核对 → 读技能说明）。
- **提示词可复制 + toast**：`frontend/src/components/ui/copy-button.tsx` 加可选 `onCopied`；`CopyButton` 已用于「配对码 / 提示语 / apikey / MCP 配置」四处，现在复制成功会 `toast.success("已复制提示语")`。toast 用**已在用的 sonner**（`frontend/src/main.tsx` 挂的 `<Toaster />`，与 `frontend/src/components/capital/deposit-dialog.tsx` 同一套），本片不新增第二套机制（分支上原写的 `components/ui/toast.tsx` 自建实现已在合入 develop 时删除）。
- **新建后列表立刻出现**：`useCreateMyAgent` 本来就 invalidate `["user","agents"]`，`ChatPage` 的 `useMyAgents` 自动重取；弹窗内部还把新建但**尚未进缓存**的 agent 并进选项头（`created` 状态），新建那一刻就能直接生成配对码，不用等列表刷新。同时 `ChatPage` 改成 `useMyAgents(1, 200)`：对话页的 agent 列表是「全量名录」（通讯录 / 建群成员 / 接入都从它取），默认 20 条会让第 21 个 agent 静默消失，正好违反本条验收；后端 `MAX_PAGE_SIZE = 200`（`backend/app/shared/kernel/pagination.py:32`）是硬上限，取满即可。
- `frontend/src/components/agent-create-dialog.tsx` 加 `onCreated?: (agent: MyAgent) => void`（唯一的组件签名改动，超出 `components/chat|agents` 边界）：接入弹窗要知道「刚建的是谁」才能立刻选中并入群。
- 文档：`docs/chat-ui.md` §2.1 补「接入 agent 两处共用一套」与「为什么入群不写进提示词」两条。
- 门禁（本 worktree，`frontend/node_modules` 是指向主 checkout 的 junction）：`npx tsc -b` → 通过；`npm run build` → ✓ built in 10.20s；`npm run lint` → 0 error / 11 warn（全是既有 `no-locale-time`）；`npm test` → 35 tests / 0 fail；`scripts/check_docs.py` → 0 error / 0 warning。
- 剩余风险：①**没做真机浏览器验证**（owner 要求盘中不重启 8700，本片只本地提交）：群管理弹窗内部再开接入弹窗是 Radix 嵌套 modal，层栈上支持，但焦点与 `aria-hidden` 恢复没在浏览器里点过——第一件事应该是打开群管理点「添加成员」确认能正常输入、关闭后成员列表可继续操作；②「加入本群」失败态只显示后端 message（如成员已满 8 人），没做文案映射；③`useMyAgents(1, 200)` 只覆盖 200 个 agent，单账号远达不到，真要超了得另加分页/搜索；④`CreateAgentDialog` 只把新建的 `MyAgent` 透出来，没透「打开哪个 tab」，接入弹窗固定停在「配对码」。

### ✅ 已落地：共享事件中枢的重试环——一条唤醒被反复重投、反复判超时、反复写「已中断」（item 168，2026-11-24）

- 现象：agent 4（awu-beta / codex）24 小时内 `run_record` 攒出 `timeout 50 / ok 55（16 acted + 39 noop）`；`/chat` 里同一条「已中断（用户取消）」回放 4 次；`session_id='wake:529'` 有 4 条 run（331/335/339/342 全 `timeout`）。
- 真库取证（只读，未改任何历史行）：`wake:529` 的 `event_id=10192` 是 02:39:41 落库的 `human.directive`（batch `turn-e03596dc-…`），用户 02:40:00 点过一次中断（cancel 事件 id 643, sequence 177）；同 batch 的四条 error（02:56:03 / 03:00:22 / 03:04:56 / 03:08:55）`payload` 全是 `{cancelled:true, message:"已中断（用户取消）", run_ms≈1400}`，`source_event_id` 分别是 `331:error3`/`335:error3`/`339:error3`/`342:error3`。每个 run 的 `started_at` 正好等于 `wake_queue.claimed_at`，而 `created_at → claimed_at` 隔 4–5 分钟；527/528/529 的 `claimed_at` 是同一微秒 03:04:56.649（535/536 同样同秒）。→ **认领即开 run + 一次认领 5 条 + 本机串行**：排在队里的 run 从「开账」那一刻就在算存活，轮到它执行时早就被 90 秒宽限收成 timeout，但它照样把 CLI 跑起来、1.4 秒被那条旧 cancel 杀掉写 error；`wake.done` 打到 `get_run_by_session` 返回的**最早那条**（早已 timeout）→ `idempotent:true` 200，正在跑的那条永远关不掉，再被收尸回队，attempts 一路加到 4 进 `dead`。
- 三处根因与改法：
  1. **`wake.done` 关错 run**：`backend/app/shared/events/infrastructure/sql_store.py` 的 `get_run_by_session` 原来 `select(RunRecordRow).where(session_id==…)` + `.first()`，无 order、无 state 过滤。改为 `order_by((state=="running").desc(), id.desc()).limit(1)`——优先当前 running，没有 running 才给最新一条。历史 run 一条不删（超时率/重投次数统计要用）。
  2. **认领并发 ≠ 执行并发**：`backend/app/agent/listener/daemon.py` 的 `_drain` 原来 `claim(limit=5)` 后串行跑，改为**逐条认领**（`limit=1`，认领到空为止，最多 `MAX_DRAIN_CLAIMS=20` 条防服务端一直返回同一条时空转）。为什么不在服务端把 `limit` 卡成 1：并发度是执行端的事实，只有 listener 自己知道（将来做并行执行时它自己会调大），服务端硬编码反而把两端绑死。
  3. **粘性 cancel**：`backend/app/agent/application/turns.py` 的 `GetTurnCancel` 原来只查「这个 batch 有没有 CANCEL 事件」，永久为真。改为先看 `has_terminal_event`——batch 一旦落过终态（done/error），那条 cancel 已经消费过，返回 `{cancelled:false, finished:true}`；listener 侧 `client.py` 新增 `turn_state(batch_id)`（一次请求拿 `cancelled+finished`），`turn_cancel_requested` 复用它。
- 新增的同一条链路上的第 4 处护栏：`_run_session` 在 mkdir / 取上下文**之前**先查 `finished`——已有终态就说明这一轮收尾过，本次投递只是 at-least-once 的重复：不跑 CLI、不写 `reset`、不写 `error`，直接 `wake.done(blocked)`（done-means 的「一条唤醒最多执行一次」）。放在前面是为了「重复投递零副作用」。
- 测试：新增 `backend/tests/test_wake_replay_loop.py` 7 条——sqlite 跑 `SqlEventStore` 的**真语句**构造 `wake:529` 那 4 条 run：`get_run_by_session` 必须返回 running 的 342（不是最早的 331）、没有 running 时回落最新、`CompleteWake` 只关当前 run（历史行 state/outcome/ended_at 一个字不动）且唤醒转 `done`、重复 done 幂等且回真实 outcome、未知 session 仍 `NotFound`；listener 侧用假 client 断言「已 finished 的 batch 不跑 CLI / 不建 runs 目录 / ack `blocked`」，以及 `_drain` 的认领限流 `[1,1,1,1]`。`tests/test_turn_stream.py` 补「cancel 后有终态 → `cancelled=false`」一条；`test_event_hub.py` 补一条端到端复盘（认领开 run → 判超时回队 → 重投开新 run → `wake.done` 只关当前那条、历史行不动、唤醒转 `done` 且不再被认领），它的 FakeStore 与 `test_listener.py` 的 FakeTurnClient 同步新语义（fake 与真实现判据必须一致，否则单测守的是假的）。
- 门禁：`pytest -q`（带真库 `DATABASE_URL`）→ **2268 passed, 2 skipped, 2 failed**；两条失败是**先存**的 `tests/test_pagination_envelope.py::test_sprint_pool_is_complete_by_default` / `test_small_lists_clamp_out_of_range_page`（断言写死强势股池 `total==56`，真库今日 83 条），已用 `git stash` 在**未含本片改动**的工作区复跑确认同样失败，与本次改动无关（item 154 段落里已记过同一对）。无 `.env` 时 → 2209 passed / 62 skipped（真库契约用例 skip），0 failed。`ruff check app tests` → All checks passed；`alembic heads` → 单头 `20261216_owner_agenda_body`（无迁移，本片不动 schema）；`scripts/check_docs.py` → 0 error / 0 warning。
- 文档：`docs/agent-bridge.md` §3 补 `wake.done` 只关「当前 run」的口径；`docs/agent-listener.md` §11.1 补「开跑前查终态 + cancel 不是永久标记」两条，§13.7 排障表加两行（重投环、一次中断回放多条）。
- 剩余风险：①重投还有别的源头，本片只堵了「认领即开 run + 串行」这一条主因：`ReapTimeouts` 仍可能在 listener 活着但心跳没报这个 run 时收掉活 run（`active_runs` 依赖 `_tracked_run_id` 解析出 int，解析失败就不报活——已按「解析失败宁可不报」保留），`ReapStaleClaims` 的 `attempts-1` 会让 attempts 在同一条唤醒上反复震荡，`POST /wakes/{id}/retry` 之类的手工重排也能把已收尾的唤醒再放回队列；②rule/origin 唤醒没有 `batch_id`，第 4 道护栏对它们不生效，幂等只靠「run 关掉 → wake 转 done → 不再排队」这条主路径；③`turn_state` 多了一次每轮开跑前的 GET（一次轮询开销，换来「重复投递零副作用」）；④历史数据一律未动：已回放的 4 条「已中断」事件与 4 条 timeout run 都还在库里，需要清理得另开脚本并先报。

### ✅ 已落地：板块资金本地实时（后端：全市场个股流 + 5 分钟轮询 + 本地聚合 + 影子对拍，item 170，2026-11-24）

- 为什么做（owner 2026-11-24 14:08）：「收盘做吧，明天验证打开前端能看到实时的板块数据。行业板块和概念板块一起是吧。采集可以 5 分钟采集一次，相当于板块也是 5 分钟计算一次？」背景是上游板块资金（`sector_flow_daily`）**一天只有一个数**（15:40 采），盘中板块页的资金列永远是昨天/上一个交易日的值；而板块成分股（`sector_member`，1050 个板块）与逐只资金流都在本地，Σ 一下就能自己算。前置调研是 item 169 的 PoC（`proposal-sector-flow-local.md`，与并行前端片同批产出，本片只引用结论：998/1050 板块与上游对得上，误差中位数 3.8e-8）。
- **根因不是算法，是数据源**：`flows` 任务（15:20）的 universe 是 `sync_runner._universe()` = 三池 ∪ 强势股池 ∪ 持仓自选（`sync_runner.py:159`），再被 `pool_universe(limit=800)` 截断 → 11-20 起 `stock_flow` 每天只有 146/199 行（`kline_daily` 是 5570-5573 行），**板块聚合只有 3.5% 的成分股有资金流**，Σ 出来当然对不上。改成「目标交易日 `kline_daily` 全体代码」（`repo.kline_codes_on(target)`，缺当日清单时才回退三池），分批 100 只 = 56 批。
- **采集（日频）**：`SyncStockFlows` 新增 `coverage = written/requested` 进 `fact`，覆盖率 <90% 时 `gap` 明说「上游 ulist 未返回的代码通常是退市/停牌」——**缺数据不当事成 0**。幂等不变（`upsert_stock_flows` 按 `(code, trade_date)` on conflict update），`TradeDate` 语义不变，失败只记 gap 不抛穿，`asyncio.CancelledError` 继续抛。11-20..11-23 这四天**补不回来**（`ulist.f62` 是当日累计，隔日归零），不伪造。
- **采集（盘中，新）**：`app/marketdata/application/sector_flow_local.py` 的 `PollSectorFlow`（job 名 `sector-flow-live`，默认 300s，`SECTOR_LIVE_ENABLED` / `SECTOR_LIVE_INTERVAL_SECONDS` 可配）：09:30–11:30 / 13:00–15:00 每拍拉一次全市场 `f62`（累计主力净额）+ `f6`（成交额）+ `f3`（涨跌幅），外加 15:00 后**一轮收尾**（`_is_closing_round`：`close_at < moment <= close_at + interval`，当天只做一次）；非交易日（`is_trading_day`）与非盘中时段直接 skip 并回显原因，不请求上游。一拍只**进内存** `SectorLiveCache`（TTL 1800s，`get()` 过期就地清掉，不清就一直读到隔夜值），不落库、不新增无限增长的表。单批失败用上一拍该批的值兜底并计入 `stale_codes`，整轮失败沿用上一拍并记 warning；跨交易日不继承上一拍。与 `pulse`（`app/main.py:326`）各占自己的 interval job 名，不抢它的阈值也不改它。
- **聚合（新用例）**：`aggregate_sector_flow` 纯函数，Σ成分股 `main_net` 按 `sector_member` 聚到 `board_code`，同时给 `amount`、`change_pct`、`net_flow_ratio = Σmain_net/Σamount`。**`change_pct` 用成分股等权平均**（不是成交额加权）：11-19 实测上游 `sector_flow_daily.change_pct` 就是等权均值（|diff| 中位 3.2e-5，p90 6.9e-4），而成交额加权中位偏 0.66pp——等权才能与上游无缝衔接，这条判断写进了模块注释与 roadmap。**动态/风格板块按名字关键词识别（70 个）标 gap 硬不算**（昨日连板、东方财富热股、反转股、破发股、权重股…东财每天重算成分），`sw1/sw2` 无成分标 `sector_flow.no_members`，成分全是 B 股/停牌标 `sector_flow.no_tradeable_members`（11-19 实测 30 个行业板块被 B 股拖到 89.9% 覆盖率、整块被判「没算全」，覆盖率分母改成「当日 `kline_daily` 里有行情的成分股」后恢复正常）。
- **读路径（只加不改）**：`GetSectorFlow.execute` 新增 `local` 与 `clock`，盘中把本地快照**并进上游行**（`source="local"`、`net_inflow/change_pct/amount/as_of` 换成本地值、`level.flow_derived=true` + `net_flow_ratio`/`member_count`/`member_flow_coverage`），算不出的板块保留上游值并标 `level.flow_derived=false` + `level.local_gap`；`fact` 新增 `source`（`local`/`upstream`）与 `local`（`as_of`/`boards`/`derived_boards`/`requested_codes`/`received_codes`/`code_coverage`/`stale_codes`/`failed_batches`/`elapsed_seconds`），旧的 `data_source`（eastmoney/db/sina）语义不变；收盘后 `fact.reconcile` 给对拍摘要（`compared`/`mismatched`/`max_rel_diff`/`clean_ratio`/`kinds`/最近 5 天 `history`）。本地快照过期（>2×轮询间隔、且 `DEFAULT_MAX_AGE_SECONDS=600`）或跨交易日就**自动回退上游**，不会拿 20 分钟前的值当实时。MCP `sector_flow_get` 同步暴露这些字段，工具说明写清「盘中为本地聚合、收盘后为上游核对值」与每个 gap 码的含义。
- **影子对拍（新）**：15:45 `sector-flow-recon`（在上游 15:40 `sector-flow` 之后）跑 `ReconcileSectorFlow`：本地 Σ 成分股 `stock_flow` vs 上游 `sector_flow_daily`，逐板块算相对误差与符号；误差 >5% 且上游绝对值 ≥5000 万、或符号相反、或本地有成分但一只都没采到 → 记为 mismatch。留档到新表 `sector_flow_recon`（迁移 `20261224_sector_flow_recon`，pk `(trade_date, kind)`，**只存摘要 + 最多 20 条明细**，`prune` 只留 5 个交易日）。`GetDataHealth` 读最近 5 天写 anomaly（全部对不上 → fail「本地口径疑似失效」，有板块超 5% → warn），所以对拍结果同时是数据健康信号。**不改上游值、不改读路径**：干净占比 <99% 时 `gap` 明说「先别切换」。
- **11-19 真实对拍（今天现网跑，只读）**：industry 496 个板块全部可比，**2 个超 5%**（疫苗 16.8%、血液制品 11.9%），`clean_ratio=99.6%`，中位相对误差 **4e-8**；concept 483 可比，**2 个超 5%**（汽车电子 8.3%、光刻机 5.5%），`clean_ratio=99.59%`，中位 **4e-8**；另有 70 个动态板块、1 个无 A 股成分（B股板块）按设计跳过。超 5% 的那几个是**成分漂移**（`sector_member` 只有 11-24 的快照，没有 11-19 的历史），不是算法问题——同一份成分当天入库后对拍会回到 float 级。
- **一拍真实耗时（2026-11-24 14:33 现网实测）**：`requested_codes=5570`，`received_codes=5570`（`code_coverage=1.0`），`failed_batches=0`，`stale_codes=0`，**`elapsed_seconds=2.83`**（含 56 个 HTTP 批次的解析与聚合），`load_ratio=1.03%`（2.83s / 300s）。1050 个板块里 **979 个有本地实时值**（70 动态 + 1 无 A 股成分保留上游）。**结论：5 分钟一拍完全装得下**，即使按 PoC 最悲观 20–45s 也有 10 倍余量。
- **一次性审计脚本**：`backend/scripts/sector_flow_audit.py`（只读，不写库）——①按交易日打印 `stock_flow` / `kline_daily` 覆盖率，缺口自己说话（11-12..11-19 全部 1.0，11-20 = 0.0262、11-23 = 0.0357）；②指定日期做一次 dry-run 对拍（与 15:45 任务同口径，但不落库）；③`--live-round` 现网跑一拍并打印耗时/请求规模，用于回答「5 分钟够不够」。退出码 1 = 有缺口或对拍不干净。
- **门禁（本 worktree）**：`pytest -q` → **2295 passed, 2 skipped, 2 failed**（基线 2268；两条失败是 `tests/test_pagination_envelope.py` 的 `test_sprint_pool_is_complete_by_default` / `test_small_lists_clamp_out_of_range_page`，断言写死 `total==56` 而今日强势股池 83/9 页，**在 develop 主 checkout 同样失败**，与本片无关）；新增 `tests/test_sector_flow_local.py` 36 条（聚合口径 / 缺数据不当 0 / B 股不拉低覆盖率 / 动态板块 / 快照缓存过期 / 轮询时段与收尾轮 / 对拍阈值与分类 / 合并读路径 / `f62·f6·f3` 解析）；`ruff check app scripts tests` 对本片文件 All checks passed（其余 41 条为既有脚本与既有 alembic import 顺序，主 checkout 同样存在）；`alembic heads` → 单头 `20261224_sector_flow_recon`；`scripts/check_docs.py` → **0 error / 0 warning**。
- 剩余风险：①11-20..11-23 的全市场个股资金流**永久缺失**（只报缺口不编数），这几天的板块本地值只能是上游值；②`sw1/sw2`（155 个申万板块）+ 70 个动态板块永远没有本地实时值，前端要按 `level.flow_derived=false` 显示上游；③`sector_member` 没有历史快照，**历史日期对拍只能近似**（成分按今天算）；④盘中聚合口径的代码清单在 15:10 之前来自上一交易日 `kline_daily`（差几只新股），15:10 之后强制用当日清单（`exact_day=True` 只在读路径快照与对拍用，轮询仍用回退清单以避免每拍两次查询）；⑤单轮失败沿用上一拍会让板块值最多旧 5 分钟（`stale_codes`/`stale` 有标记，前端可在意时降级）；⑥本片只做后端，前端板块页读 `source`/`level.flow_derived` 的改造由并行 worker 负责。

### ✅ 已落地：板块页显示「本地实时」资金（来源徽标 / 上游行标注 / 5 分钟节奏 / 对拍行）（item 171，2026-11-24）

- 为什么做：后端 item 169（`3c87fb3`）已经把 `GET /market/sector-flow` 改成「盘中本地聚合 + 该行是否由本地算出」的契约（`fact.source` / `fact.local` / `fact.reconcile` / `level.flow_derived` / `level.local_gap`），但前端两头都没接：板块页的资金池还读 `/market/sector-pool`（停在**上一个资金流日**），`SectorFlowBoard` 的轮询还是 **10s**（后端快照 300s 一拍，前端 10s 等于同一拍拉 30 次）。owner 的要求是「明天开盘打开前端能看到实时板块数据」——数字已经在后端算好了，前端只是没说清「这是本地算的、几点算的、哪几只没算出来」。
- 契约只读，前端不造字段：所有新字段都按可选处理（`SectorFlowFact.source/local/reconcile`、`SectorFlowItem.change_pct/flow_missing`、`SectorFlowLevel.flow_derived/local_gap/net_flow_ratio`）。**8700 还是老代码，今天跑起来不会返回这些键**，所以判定集中在 `frontend/src/lib/sector-flow.ts`：只有 `fact.source === "local"` 才算本地口径，`fact.trade_date` 有值算「上游日频」，都没有算「上游实时」（老后端盘中直连东财的口径），字段缺失时页面照常渲染成上游，不抛错、不显示 0。
- 页面改动（`frontend/src/pages/SectorsPage.tsx`）：资金池从 `/market/sector-pool` 换成 `useSectorFlowEnds(kind, 6)`——后端按 `net_inflow` 降序返回、缺数据的沉底，所以「净流入靠前」取第 1 页、「净流出靠前」取最后一页（尾页留 2N 余量，尾部缺资金流的行被过滤掉仍凑得齐）。页头新增一行来源条（`SectorFlowSource`）：`本地实时 · 14:35` + `本地计算 1770/1996 个板块` + `与上游对拍：误差 >5% 的板块 46 个`（`reconcile` 只有收盘后 15:45 对拍留档才出现）；时点走 `formatBeijingTime`，不做字符串切片。来源条只挂在**资金**上，因为同页的板块榜 / 详情卡仍读 DB 上一资金流日，不能给整页贴「实时」。
- 行级标注：`level.flow_derived === false` 的行（申万 `sw1/sw2` 无成分股、70 个动态板块成分每日重算、全 B 股）资金列显示**上游原值**并在板块名后加「上游」小标签，`title` 用人话解释原因（`SECTOR_LOCAL_GAP_LABELS`）；`net_inflow === null` 的行显示 `—`，**不再被 `toNumber(...) ?? 0` 补成 0万**——这是 `PoolRows` 里原本就存在的「缺数据显示成 0」缺陷（`frontend/src/components/market/sector-rank-list.tsx`），按铁律「缺数据写 gap 不当 0」一并修掉，条形也不画。
- 节奏（`frontend/src/lib/queries.ts`）：`useSectorFlow` 的 `refetchInterval` 10s → **300s**，盘后 `useMarketLive()` 关轮询；新增 `enabled` 参数给尾页用——尾页要等首页拿到 `count` 才知道是第几页，否则会先按「总数未知的第 1 页」多拉一次并留下一个常驻轮询的空查询。
- 首页板块卡片（`frontend/src/components/market/sector-flow-board.tsx`，`MarketPage` 的「主线板块」卡）：同一个组件加 `kind` prop 与来源徽标，`compact` 模式只出来源徽标、不出覆盖/对拍小字；`MarketPage` 本身不用改。
- 测试与证据：新增 `frontend/src/lib/sector-flow.test.ts` 9 条（来源判定 / 时点 / 标题 / 覆盖行 / 对拍行 / 上游行判定 / 缺数据提示 / gap 翻译 / 占比取值优先级），`npm test` **44 pass / 0 fail**（原 35 + 9）。真机证据用「本地桩只伪造 `/sector-flow`（新契约）、其余转发真 8700」的方式取：1440 / 768 / 390 三档截图 + DOM 文本（`本地实时 · 14:35`、`本地计算 1770/1996 个板块`、`与上游对拍：误差 >5% 的板块 46 个`、`行业021 上游`）；轮询实测由桩的访问日志确认 300s 一轮。
- 门禁：`tsc -b` 通过；`npm run build` 通过（2.3MB bundle 的既有体积告警）；`npm run lint` **0 error / 11 warn**（warn 全是既有的 `toLocale*`，本片文件 0 条）；`npm test` 44 pass；`python scripts/check_docs.py` 0 error。
- 剩余风险：①8700 仍是老代码，**要等后端片合并并重启**页面才会真正显示「本地实时」；在那之前页面显示「上游实时」+ 响应 `as_of`（已在本机真实 8700 上验证降级路径）；②净流出取尾页，若尾部缺资金流的行超过 2N 会凑不满 6 条（当前 `industry` 496 / `concept` 500 个板块，2N=12 有富余）；③板块榜与详情卡仍读 DB 上一资金流日（本片未动，属后端 sector-board 口径）；④390 宽度整页有横向溢出，来自工具栏固定的 260px 搜索框，**改动前就有**（已用 `git stash` 前后对比确认），不在本片范围。

### ✅ 已落地：按用户聚合的活动流 `GET /my/activity`（item 158，2026-11-24）

- 为什么做：item 157 收尾时留下的唯一产品缺口——`/activity` 是 **agent 通道**（按 `X-Arena-Agent` 只看当前这个 agent），群聊 / 空会话时用户没有「我名下全部 agent」的视角，当时按「盘中不动后端」只放了一句引导文案「打开一个 agent 的单聊后再看它的活动。」。本片补的正是这个视角。
- 后端（只加不改）：`app/agent/application/activity.py` 把原 `GetActivity.execute` 的取数拼装抽成模块级 `_collect_activity(agents, events, agent_id, limit, wanted)`，新增 `ListMyActivity` 用例——**复用**同一套取数（`list_wakes` / `list_runs` / `list_events_by_ids` + note/plan/agenda），按「owner 名下 agent」循环聚合、合并后统一时间倒序，每条补 `agent_id` / `agent_name` 归属字段，再走 `page_fact` 统一分页信封。**没有新写跨表查询**：端口本来就是 per-agent 的，跨 agent 只能循环。`GetActivity` 的返回结构逐字不变（agent 侧仍只看自己，铁律「agent 通道语义不动」）。
- 路由：`identity/api/user_routes.py` 的 `GET /my/activity?page=&page_size=&agent_id=&category=`（用户 JWT 通道，`api_ok(result.fact)`，与 `/my/agents/{id}/history` 同信封）。越权口径按既有约定：`agent_id` 不在名下 → **404 `agent.not_owned`**（与「不存在」同码，防枚举）；未登录 → 401 `auth.missing_token`。`category` 非法值退化为全量（同 `/activity`）。
- 计数口径说清：`pagination.total` 是**下界**——每个 agent 最多取 `MAX_ACTIVITY_ITEMS=200` 条，页内顺序与页级正确、全局精确计数不保证；`truncated` 表示「本页不是全部」（第 2 页只有 1 条时它也是 `true`，别当前端「还有下一页」用）。要精确总数得在 `EventStorePort` 上补跨表 count，属另一件事，已记进 `docs/my-agent.md`。
- 前端：新增 `lib/activity-feed.ts`（纯函数：`filterActivity` 分类 + agent 双维度、`itemAgentId` 归属回落、`itemAgentLabel` 空名回落 `#id`、`agentFilterValue`/`agentFilterOptions`），`useMyActivity(agentId, page, pageSize, enabled)` 写在 `lib/user-queries.ts`（`enabled` 让面板关着时不发请求）。`components/chat/activity-panel.tsx` 的 `ActivityPanel` 收 `MyActivityItem[]` + 可选 `agentFilter`（agent 下拉用既有 shadcn `DropdownMenu`，`components/ui/` 没有 `select.tsx`，不为一个下拉新建组件），每条带 agent 名 chip、详情按**条目自身**的 `agent_id` 拉 trace（单聊时回落到面板的 `agentId`）。`pages/ChatPage.tsx` 把那段引导文案换成真正的活动流：单聊仍走 `/activity`（只看自己），群聊 / 空会话走 `/my/activity`（名下全部 + agent 下拉 + 空/加载/错误三态）。
- 测试：新增 `backend/tests/test_my_activity.py` 9 条（归属合并与倒序 / agent 通道无归属字段 / 按 agent 筛选 / 分类筛选与非法值退化 / 下界分页与 `truncated` / 空作用域不当 gap / 未登录 401 / 越权 404 / 真库落 `note` 后带归属返回），`frontend/src/lib/activity-feed.test.ts` 9 条（双维度筛选 / 顺序不变 / 归属回落 / 下拉取值边界 / 计数）。
- 门禁（本 worktree）：`pytest -q` → **2357 passed, 1 skipped, 15 warnings in 43.64s**（基线 2348 + 9）；`ruff check app tests` → All checks passed!；`scripts/check_docs.py` → **0 error(s), 0 warning(s)**；`npm run build` → `✓ built in 8.29s`（仅既有 chunk >500 kB 告警）；`npm test` → `tests 60 / pass 60 / fail 0`（原 51 + 9）。
- 剩余风险：①`/my/activity` 的全局 `total` 只是下界（见上），前端目前只取第 1 页 50 条、靠 15s 轮询刷新，没做「加载更多」；②每个 agent 一次最多扫 200 条 wake/run，agent 很多且活动极密时单页数据量受这个上限约束（`truncated` 会告诉你是被截断的）；③`/activity`（agent 通道）与 `/my/activity`（用户通道）并存，前端靠「当前是不是单聊」二选一，若将来做「全部 agent」的常驻入口要注意 `X-Arena-Agent` 不能带（带了就退化成单个 agent）。
### ✅ 已落地：开赛给参赛 agent 下发比赛通知 + 本场提示词（item 160，2026-11-24）

- 为什么做：比赛域原来只有「状态变了」和「报名成功」两条事件，agent 开赛后拿不到赛制、专用账户和操作要求——它得自己猜该看哪场比赛、用哪个账户、按什么风控参数做。owner 要求创建/开始时把「比赛通知 + 一版提示词」送到参赛 agent，口径对齐 item 159 的比赛户（contest source 账户）。
- 通知走**既有**事件中枢：新增 `contest.announced`（P1，origin=rule），逐人一条，`payload` 带 `target_agent_id`，定向投递只进该 agent 的 `wake_queue`；listener 认领唤醒时把 payload 原样铺进提示词（`agent/listener/prompt.py::_situation`），不需要新通道、新 MCP 工具。`payload` 含 `contest_id / name / start_date / end_date / account_id / entry_fee / initial_capital / rules / prompt_version / prompt`。
- **参赛即订阅**：agent 默认订阅只有 P0 + market/risk/交易/agent 几类，不含 `contest.*`；`AnnounceContest` 下发前调 `ContestRepositoryPort.ensure_wake_subscription`，把 `contest.announced` 并进该 agent 的 `wake_policy`（只加 pattern，保留原 `where`/`priority`/`budget`）。否则事件会落库但不会进唤醒队列——这是本片最容易漏的一环。
- 触发点两处：`TransitionContest` 目标 `RUNNING`（管理员开赛）时对全部 active 且已绑账户的报名下发；开赛后 `JoinContest` 成功时给晚报名的人补发（他不在开赛那一刻的名单里）。
- 幂等：`dedupe_key = contest:{id}:announce:{agent}`，同场同人只一条；管理员重试开赛、晚报名补发都只命中已存在事件、不再入队（沿用 item 168 的 dedupe 语义，未改事件中枢的重投/超时逻辑）。
- 提示词版本：模板放 `backend/app/competition/domain/contest_prompt.py`（`CONTEST_PROMPT_VERSION = 1` + `render_contest_prompt`），**创建比赛时**渲染并快照进 `contest.prompt_text` / `prompt_version`；agent 读到的是本场那一版，模板升级只影响新赛事。选「代码模板 + 行内快照」而不是「模板表」：文案跟代码一起 review/测试/回滚，git 就是版本历史，一份纯文本不值得多建一张表。存量赛事两列为 `NULL`（未绑定），首次开赛下发时补绑，不冒充最新版。
- `contest_get` 返回 `prompt_version` / `prompt`（MCP 工具描述同步），agent 可主动查；`GetContest` 带全文，`ListContests` 不带，避免一页几十份模板。
- 迁移 `20261225_contest_prompt`：`contest` 加两列（均可空），单头；`alembic upgrade 20261224_sector_flow_recon:20261225_contest_prompt --sql` 能出 `ALTER TABLE contest ADD COLUMN ...`。**未对真库 upgrade**。
- 测试（`backend/tests/test_competition.py` 新增 4 条，Fake 补 dedupe + 订阅记录）：创建后版本/全文绑定且详情可读、列表不带全文；开赛两名参赛者各一条且字段齐、账户对、提示词与本场快照一致、订阅已补；重复触发 `created=0` 不新增；开赛后报名补发且老参赛者不重复；老赛事首次开赛补绑。
- 门禁：pytest 全绿（见末行原文）、ruff 通过、`check_docs.py` 0/0、alembic 单头与离线 SQL 通过。

### ✅ 已落地：前端标准统一（分页 / 弹窗文案 / 图标按钮 aria-label / 时间 lint 清零）（item 106，2026-11-24）

- 为什么做：`docs/consistency-audit-2026-11-23.md` 里 24 条 breaking 拆片后留下的一类「不是 bug 但不统一」的账——四套分页参数、弹窗提交按钮四种说法、图标按钮靠自觉加 `aria-label`、时间出口 lint 报 11 条 warn 却一直没人清。这类账不修不会坏，但每加一个页面就多一份抄错的机会，所以按切片一次性收口，并且把能机器查的部分接进 CI。
- **数字先说清（审计写的 vs 实测）**：分页 审计 55 个端点 / 3 套 → 实测 **60 个 / 4 套**（`page`31、`limit+offset`3、只有`limit`23、消息游标3）；弹窗提交文案 审计 20 处 4 种 → 实测 4 种、**违规只剩 1 处**（`AdminAccountsPage` 新建弹窗写「新建」）；图标按钮 审计「42 个缺 9 个」→ 实测 **46 个、真实缺失 0 个**（审计的正则被 `onClick={() => …}` 的 `>` 截断，属假阳性，5 处是 `asChild` 把标签挂在子 `<Link>` 上）；时间 lint 审计 11 条 → 实测 **11 条**。
- **分页（`f053e38`）**：`backend/app/shared/kernel/pagination.py` 新增 `resolve_page_window(page, page_size, limit, offset)`，把规范参数与历史参数收敛成 `(page, page_size, offset)`；**两套同时传直接 422 `pagination.mixed_params`**，不让一套静默胜出（fastapi 静默忽略是这类 bug 的老家）。竞技 `/agent-records` 与 `/agent-records/{agent_id}` 收 `page/page_size`，`limit/offset` 留作过渡别名，fact 补统一信封。5 个管理端列表（事件检索 / 死信 / 订阅 / 审计 / 通知）原来返回**扁平页**，现在扁平字段原样保留、**追加** `pagination`/`truncated`/`page_note`——信封只有一份，老读法不断。前端战绩榜改发 `page/page_size`，`total` 读后端给的信封，不再自己按 offset 推算（顺手修掉一处编译不过的 `total` 引用）。
- **不统一的三类（写进 `docs/standards/api-contract.md` §2.2 例外表）**：`GET /events`（agent 通道 + listener 的 SSE 依赖 `{events,count}` 形状）、消息三端点（`after_id`/`before_id` 是游标不是页码）、23 个 Top-N（规范本来就只允许 `limit`）。改这三类的收益是「整齐」，代价是动 agent 运行时，不划算。
- **文案与 aria-label（`a376afd`）**：`AdminAccountsPage` 新建弹窗提交按钮「新建」→「创建」（补 pending「创建中…」），四种说法收口为新建→创建 / 编辑→保存 / 确认类→确认。5 个返回按钮的 `aria-label` 从 `asChild` 的子 `<Link>` 上移到 `<Button>` 本体（Slot 透传，渲染不变），从此 46/46 都能静态校验。
- **时间 lint（`9cc6b59`）**：`frontend/scripts/lint-time-usage.mjs` 的 11 条 warn 全部清零——`activity-panel` / `message-bubble` / `market-clock` / `limit-up-board` / `stock-detail` / `ArenaPage` / `LimitUpPage` / `NewsPage` 改走 `time.ts`；`conversation-types` 的「今天/昨天」改为按北京时间日界判（比较 `YYYY-MM-DD`，不再用本地 `getDate()`），因为该模块被 `node --test` 直接跑（没有 vite 别名），导入必须写成相对路径 `./time.ts`。脚本本身删掉 `ERROR_FILES`/warn 这一档，**任何违规都退出码 1**——「先记 warn 以后再说」正是这 11 条躺了一个月的原因（已用探针文件验证退出码）。
- **CI 方案（结论）**：能做的做了——新增 `frontend/scripts/lint-ui-standards.mjs`（零依赖，120 行），查两条：`<Button size="icon">` 必须有 `aria-label`（`asChild` 也必须写在 `<Button>` 上）、`<DialogFooter>` 里不许出现「新建/添加/新增」；`npm run lint` 串起时间与 UI 两个脚本，`.github/workflows/ci.yml` 的 frontend job 加一步「前端标准 lint」（Node 20 可跑）。**没有新增任何 npm 依赖**：本仓库不装 eslint，为两条结构检查引入 `eslint` + `eslint-plugin-jsx-a11y` 不划算；`npm test` 仍没进 CI——它要 Node ≥22.18 的类型剥离，而 CI 钉在 Node 20，要么升 Node 要么等，属另一件事。
- **没做的两件**：①审计 §3.3 的 `<Plus />` 去 `className`（5 处，图标尺寸/间距要上眼验，先定「尺寸谁说了算」再上规则）；②`EmptyState` / `window.confirm` / 空态句号三条扫描规则（同样是零依赖脚本能做的，缺的是先修存量）。
- 测试：`backend/tests/test_pagination.py` 新增 3 条覆盖 `resolve_page_window`（规范参数 / 历史参数 / 混传 422）。
- 门禁（本 worktree，末行原文）：pytest → `2364 passed, 1 skipped, 15 warnings in 37.81s`（基线 2361 + 3 条新增）；ruff → `All checks passed!`；check_docs → `0 error(s), 0 warning(s)`；`npm run build` → `✓ built in 8.33s`；`npm test` → `tests 60 / pass 60 / fail 0`；`npm run lint` → 时间 0 处违规 + UI 46 个图标按钮 0 处违规。
- 契约变更（要 review 的只有这一条）：管理端 5 个列表的响应**多了** `pagination`/`truncated`/`page_note` 三个键，扁平字段一个没少；`tests/test_admin_audit_read.py` 的原断言「集合恰好等于扁平 5 键」随之改成「扁平 5 键仍在 + `pagination` 值正确」。竞技 `/agent-records` 的 `limit`/`offset` 仍在，只是也让收 `page`/`page_size`。
### ✅ 已落地：换手率落库（`securities.float_shares` + 排行读库 + 板块成分换手率）（item 172，2026-11-24）

- 为什么做：`/market/ranking` 是 DB-first 改造里**唯一还在整表打上游**的行情接口（roadmap #10/#11 记的缺口），卡点不是日线——`kline_daily` 当日截面已经有 5575-5576 只（roadmap #9 的顾虑 11-24 复测已不成立）——而是 `securities` 没有流通股本，换手率的分母算不出来。本片补上这一列，把读路径切到库。
- **采集（15:15 `float-shares`）**：东财 `clist/get` 全市场翻页取 `f2`（最新价）+ `f21`（流通市值），`float_shares = f21 ÷ f2`。**为什么不用 `f84`**：`stock/get`（单只）里 `f84`=总股本、`f85`=流通股本，但 `clist`（列表）里 `f84`=小单净流入、`f85`=小单净占比——列表端点根本没有股本字段，逐只 5900 次请求不现实。`f21÷f2` 与 `stock/get` 的 `f85` 逐位一致（平安银行 238,689,925,389.3 / 12.3 = 19,405,684,991；中芯国际得到 2,000,593,909 是科创板 **A 股**流通股本）。停牌/无价时 `f2` 返回 `"-"`，整条丢弃、库里保持 NULL（不填 0）。
- **落库是「只 UPDATE 不 INSERT」**（`SqlSyncRepository.update_float_shares`）：股本列不构成主数据，缺的代码进 `gap`（「N 只不在 securities 主数据里…」）等人工补，而不是插 `market/board/listed_date` 全空的半成品行——那会让日线采集把它当成「已知代码」进而误判。`coverage < 90%` 另记一条 gap。快照日 `float_shares_as_of` = 目标交易日（补跑 11-24 不会标成今天采的）。
- **换手率不存列，读出时算**（`domain/turnover.py`）：`turnover_rate = 当日 volume(股) / float_shares(股)`，返回 RATIO（0.0150 = 1.50%），量化 4 位，**任一侧缺失或 ≤0 → None**（不是 0）。理由写在模块 docstring：存成百分数会和 `candidates.turnover`（ratio）重演 B3 那类同名不同单位事故。已知偏差：`float_shares_as_of` 早于日线日时换手率会成倍偏大，读侧只透出快照日，不做单位换算。
- **排行读库（`infrastructure/db_ranking.py`）**：`kline_daily` 最新交易日截面 inner join `securities`，排序在 SQL 侧（换手率按 `volume / nullif(float_shares, 0)`），换手率在 Python 侧用同一个纯函数算（SQL 只负责排序，避免两套除法口径）。`LockedFirstRanking` 用 `KLINE_READY=15:30` 定格：定格后读库、盘中走东财、**库空仍回源一次**（首次部署当日日线还没采，宁可慢一次也别返回空列表）。`GetRanking` 的 `evidence` 改成跟着实际路径走（端口暴露 `source_note`，没有该属性时退回上游文案），每行 `source` 是 `db`/`upstream`。
- **板块成分页**：`sector_member_rows` 补换手率（`kline_daily` join `securities.float_shares`，同一条查询，无 N+1）；前端 `sector-detail.tsx` 的成分表加一列「换手」，缺值显示「—」而不是 0。个股详情的换手率本来就走 `stock_profile` 的 `f8`，一行没改。（item 174 起改为**每只成分股自己最后一根日线**的成交量，不再用全市场当日截面，见下条。）
- **真机落库一次（2026-11-24 17:2x，本机库）**：`python -m scripts.sync_marketdata --what float-shares` → `{"trade_date":"2026-11-24","upstream":5578,"updated":5577,"coverage":0.9998,"unknown":["920067"]}`，gap 无；随后当日截面 5575 行**全部**有股本（0 行 NULL），换手率最高的是真视通 0.6344（63.44%），库内计算与 `stock/get` 口径一致。踩坑记一笔：ORM 实体的 `Session.execute(update(Model).where(...), [params])` 会被 SQLAlchemy 当成「按主键批量 UPDATE」直接抛 `InvalidRequestError`（要么补 `synchronize_session=False`，要么像这里一样走 `Security.__table__` 的 Core update），单测用 fake repo 盖不到这层，必须真跑一次才知道。
- **实测覆盖率（2026-11-24 现网只读）**：`clist` 采到 **5578 只**有值（0 只 ≤0），与库内 `securities`（5927 行）交集 **5577**（`920067` 是新上市、主数据还没补）；当日 `kline_daily` 截面 5575 只**全部**有流通股本 → **当日可交易股票的换手率 100% 可算**。库里 350 只有 `securities` 无股本，多为长期停牌/退市整理，它们的日线通常也没有、排行里不出现。全市场一趟 60 页 × 0.9s 节流实测 **56.8 秒**。
- **门禁**：`pytest -q` → **2372 passed, 1 skipped**（基线 2352 + 本片 20 条）；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error / 0 warning；`alembic heads` → 单头 `20261225_security_float_shares`（rebase 到 develop 的 `10e3bf6` 之后，本片迁移的 `down_revision` 改指向 `20261225_contest_prompt`，不再与 item 160 撞头）；`alembic upgrade head` 已在**本机 docker 库**执行，`alembic current` → `20261225_security_float_shares (head)`；离线 `--sql` 能出两条 `ALTER TABLE securities ADD COLUMN`（全量 `upgrade head --sql` 仍在 `20261120_e96689f307e0` 那条既有迁移上炸，与本次无关）；前端 `npm run build` 通过、`npm test` 51 pass / 0 fail。
- 新增测试：`tests/test_share_capital.py`（10 条：换手率口径含 None/0/负分母、`f21÷f2` 派生与停牌跳过、落库用例的 commit/gap/失败不写）、`tests/test_ranking_db_first.py`（10 条：库内算换手率、缺股本为 None、无日线/空截面报 gap、定格前后走哪条路、库空回源、evidence 跟端口走）。
- 剩余风险：①**部署顺序**必须是「先 `alembic upgrade head`，再起新代码」——列不存在时排行会 500 而不是退回上游（本机库已升级，故门禁全绿）；②`securities` 主数据仍然没有采集入口（`data_health` 里那条 UNREPAIRABLE 文案不变）——本片只刷股本列，不建行；③约 350 只长期停牌股永远没有股本值，复牌当天才有；④`float_shares_as_of` 与日线日不一致时换手率会偏大（只透出快照日，不做校正）。

### ✅ 已落地：板块成分页行情列改读库（item 174，2026-11-24）

- 为什么做：`/market/sector/{code}/members` 要价/涨跌幅/成交额/换手率，而 `sector_member` 只有成分关系，整页一直打东财 clist。全市场 `kline_daily` 已经在采，够回答「每只成分股最近一根日线」，没必要为一列行情在盘中依赖上游。本片只改读路径，不加行情列、不加迁移、不改采集。
- **一次查询取全板块**：`sync_repository.sector_member_rows` 改成 `LEFT JOIN LATERAL (SELECT ... FROM kline_daily WHERE code = sm.code ORDER BY trade_date DESC LIMIT 1)`，每只成分股各走一次主键 `(code, trade_date)` 倒序索引。**先写的 `DISTINCT ON` 被 EXPLAIN 否掉**：PG 把 1800 万行 `kline_daily` 全表 hash join 后外部排序（temp 96MB），最大板块 BK0596（2000 只）实测 10.4–22 秒；LATERAL 同板块热缓存 30ms、冷缓存 466ms。代码注释写明了原因，别改回去。
- 口径（也写进 `docs/api-reference.md`、`docs/mcp-tools.md`、`docs/data-model.md`）：**「最新」是每只股票自己的最后一根日线**，不强行对齐全市场同一交易日；盘中调用拿到的也是最近一根日线（通常上一交易日收盘），**不是实时价**；`stale=true` 只说明比板块内最新日早，**可能是停牌，也可能是 `kline-daily` 尚未采到（roadmap #9），不能据此断停牌**；无日线（B 股/新股/退市）`price/change_pct/amount=null` + `quote_missing=true`，不填 0；价格用 `close` 原价不复权，`change_pct` 是比例，`amount` 单位元；`turnover_pct` 用 item 172 的 `turnover_rate`（该股最后一根日线的 `volume ÷ securities.float_shares`，比例 4 位），缺股本或当日无成交为 `null` 并计入 `turnover_missing_count`，仍列进 `gap_fields` 说明不要当 0。
- 结构：新增纯函数 `application/sector_member_quotes.py`（`latest_quote_date` / `member_quote_payload` / `build_member_quote_rows`，无框架依赖）统一 members 整形与计数；`GetSectorMembers` **移除 `MarketSnapshotPort` 依赖**，构造只收 repo scope，结构上不可能再打上游，空成分报 `gap=sector_members.empty`；`/profile` 的 members 复用同一整形函数，补 `member_trade_date`/`member_missing_quote_count`/`member_stale_count`。`as_of` 用数据日 15:00，无日线时为 `null`（不拿 now 冒充）。
- 接口前后（BK0475，真实调用）：改造前上游 `{"sector_code":"BK0475","code":"601988","name":"中国银行","price":"7.51","change_pct":"0.0162","amount":"2183215956.0","turnover_pct":"0.0014"}`；改造后 `{"code":"000001","name":"平安银行","price":"12.300","change_pct":"-0.0032","amount":"2053290902.85","turnover_pct":"0.0086","trade_date":"2026-11-24","quote_missing":false,"stale":false}`（换手率在 item 172 合入后接上），`fact` 另带 `trade_date=2026-11-24`/`missing_quote_count=0`/`stale_count=0`/`turnover_missing_count=0`。前端本期未改，仍读 `/profile`。
- 覆盖率实测（只读真库）：`sector_member` 98368 行 / 1050 板块 / 5662 个去重成分；全板块 `missing=343（0.35%）`、`stale=103（0.10%）`；去重成分有任意日线 5581/5662（98.57%），缺的 81 个代码里 78 个是 B 股（900/200 开头）。最大板块查询耗时见上。
- 测试：新增 `backend/tests/test_sector_member_quotes.py` 6 条纯函数用例；`test_sector_members_seal_series.py` 改为 Fake repo 并断言 `calls == [("meta",...),("members",...)]`、无 `_port` 属性、缺数据 null/`quote_missing`、stale 计数、gap_fields 含 `turnover_pct`、有股本出换手率/无股本 null 并计入 `turnover_missing_count`；`test_sector_view.py` 断言 profile 成员行情与 `member_trade_date`；`test_share_capital.py` 加一条仓储行转换用例（`volume` + `float_shares` → `turnover_rate`，缺股本 None）。
- **item 172 合入后的接线**（rebase 到 `b75848f`）：`sector_member_rows` 的 LATERAL 子查询补 `KlineDaily.volume`，行里直接调 `turnover_rate(volume, float_shares)`，**不另写除法**；换手率用该股自己最后一根日线的量，而不是全市场最新日截面（停牌股不会把旧量对到新一天）。纯函数层透传 `turnover_pct` 并统计 `turnover_missing_count`，`gap_fields.turnover_pct` 文案改成「有股本出数、缺股本 null、不要当 0」，仍在缺口清单里。
- 门禁：`pytest -q` → **2392 passed, 1 skipped**（develop 基线 2381 + 本片 11 条）；`ruff check app tests` → All checks passed!；`scripts/check_docs.py` → **0 error(s), 0 warning(s)**。
- 剩余风险：① `kline-daily` 当日截面不齐（roadmap #9）会让盘中/盘后早期的成分行情停在上一交易日，`stale` 只能提示不能修复；② 全库 98368 行成分里 419 行换手率为 `null`（0.43%，其中 343 行根本没有日线、主要 B 股；76 行有日线但无流通股本），计入 `turnover_missing_count`；③ 前端成分页仍读 `/profile` 只显示代码/名称，行情列是下一片。

### ✅ 已落地：个股相对强度 RS（vs 一级行业 / vs 指数，含榜单）（item 176，2026-11-24）

- 为什么做：`kline_daily` 全市场全量、`sector_member` 成分齐、`index_kline` 有 6 个指数日线之后，「个股跑赢还是跑输」只差一层算数。涨幅本身不可比——上证 +2% 那天 +3% 是跑赢，创业板 +4% 那天 +3% 是跑输；agent 要判断强弱就得先拿到**相对**值，而不是自己拿 raw 涨幅去心算。本片只加读路径 + 纯函数，不采数据、不迁移、不加 MCP 工具。
- **口径（写完才动手，全文见 `docs/relative-strength.md`）**：`window` 是**交易日数**（默认 20，另常用 60，允许 1–250）；锚点 = 从最新交易日 T 往前数第 window 个交易日（11-24 的 20 日锚点 = 10-27，60 日 = 08-24），T 之后不参与，防未来函数。个股收益 `close_T / close_anchor − 1`（`kline_daily.close` 原价不复权，与 `change_pct` 同源）；板块基准 = **成分股收益算术平均**（等权，剔除窗口内无收益的成员，不摊 0）；指数基准读 `index_kline` 同窗口收益；`rs = stock_return − benchmark_return`（**差值**，0.05 = 跑赢 5 个百分点）。配套 `rs_percentile`（同口径有效样本经验 CDF，5,570 只里 0.94 = 跑赢 94%）与 `rank`（RS 降序名次，同值按 code）。
- **为什么不选比值**：比值在基准接近 0 时爆炸（基准 +0.1%、个股 +10% 会算出 100 倍），且不可加、不可跨窗口比较；分位数只描述位置不描述幅度，所以做成两个字段并存，`rs` 排序、`rs_percentile` 定位。
- **一级行业怎么判**：一只票在 `sector_member` 里同时属于 3 个 `kind=industry` 板块（申万一级/二级/三级，实测 5,662 只全部 3 条）。默认取**成分数最多**的那个（= 一级行业），并列取 board_code 升序。理由是最细行业可能只有 1–2 只成分（BK1342 房地产综合服务只有 1 只），拿它当基准会退化成「自己跟自己比」，RS 恒 0；`sector=` 可显式指定任意行业/概念板块并以它为基准，单票要求成分归属（否则 422）。
- **接口**：`GET /market/relative-strength/{code}?window=&benchmark=&sector=` 与 `GET /market/relative-strength-ranking?window=&benchmark=&sector=&direction=&page=&page_size=`。`benchmark` ∈ `hs300`(默认)/`sh`/`sz`/`cyb`/`kc50`/`bj50`/`sector`（`Literal` 正则约束，非法值 422）；榜单服务端分页（`page_size` 默认 50/上限 200），`items[]` 与单票同结构，`count == pagination.total == universe_count`，无 RS 的票沉底（`rs=null`，不参与 rank/分位）。真实响应（本机库 2026-11-24，`/relative-strength/600519?window=20`）：
  `{"code":"600519","name":"贵州茅台","window":20,"trade_date":"2026-11-24","anchor_date":"2026-10-27","close":"1460.000","anchor_close":"1355.900","stock_return":"0.0768","benchmark":"hs300","benchmark_label":"沪深300","benchmark_return":"-0.0212","benchmark_sample":null,"benchmark_missing":null,"sector_code":null,"sector_name":null,"rs":"0.0980","rs_percentile":"0.9377","rank":348,"population":5570,"stale":false,"benchmark_trade_date":"2026-11-24","benchmark_anchor_date":"2026-10-27"}`
  同一只票换板块基准（`benchmark=sector`）：`BK0438 食品饮料`、`benchmark_return="-0.0449"`、`benchmark_sample=129`、`benchmark_missing=3`、`rs="0.1217"`、`rs_percentile="0.8962"`、`rank=579`——行业比大盘更弱，所以 RS 更高，这正是「相对行业」与「相对大盘」两个口径要分开给的原因。
- **性能（全市场 5,575 只 × 20/60 两档，一次查询，无 N+1）**：`market_window_closes` 66–71ms（一条 SQL：当日截面做驱动表 + 每窗口一个锚点 CTE `left join`，`coalesce(锚点收盘, 早于锚点的最后一根)`；只有停牌票才真正执行回退子查询）；`industry_memberships` 44ms（16,986 行）；指数 2–4ms；Python 侧收益/等权/超额/分位/位次 5–45ms。端到端（ASGI 测试客户端，不含网络）：20 日榜单 **121ms**、60 日榜单 **682ms**（首次触达新锚点，页缓存冷）、单票 258ms（指数）/330ms（板块，进程内首跑）。分位与位次用一次排序 + `bisect` 批量算（`percentile_ranks` / `rank_positions`），不是逐行扫全市场。
- **被否掉的两条 SQL**（都写进 `db_relative_strength.py` 注释，别改回去）：①`distinct on (code) ... order by code, trade_date desc` 取全市场锚点——PG 退化成全表扫描，实测 **120 秒不返回**；②`where trade_date >= 锚点 group by code + array_agg(close) filter`——34 万行聚合热跑 ~400ms，比现方案慢 3–10 倍。另有交易日历坑：`select distinct trade_date from kline_daily where <= T order by desc limit 61` 实测 120–173ms，成为链路最慢一步；改成优先读 `index_kline` 的 `sh` 序列（主键倒序扫，**0.6–4ms**），只在指数没采到 T 当天时退回 `kline_daily`，并保证「指数最新日 == T」才用。
- **边界（全部 `null` + `gap`，不填 0）**：停牌/当日无成交 → 不在 T 截面里，用它**自己最后一根日线**当 T 反推窗口，`stale=true` 且 `rank`/`rs_percentile` 为 `null`（`gap=relative_strength.stale`；不给它和今天的票抢名次，也不当 0% 让它沉底污染分位）；新股/上市不足窗口 → `rs=null`（`.insufficient_history`）；无行业归属（非 A 股/退市/未覆盖）→ `benchmark=sector` 时 `rs=null`，换指数基准仍可用（`.no_benchmark`）；本地无日线 → `fact=null`（`.no_data`）；交易日历不足 window 天、或板块筛完无可比样本 → `fact=null`（`.insufficient_history` / `.empty`）。
- 结构：纯函数 `backend/app/marketdata/domain/relative_strength.py`（收益/等权/超额/批量分位/位次/一级行业判定，零框架依赖）；端口 `RelativeStrengthPort`（`domain/ports.py`，6 个只读方法）；适配器 `infrastructure/db_relative_strength.py`（裸 `session_scope`，每方法自开短事务）；用例 `application/relative_strength.py`（`GetRelativeStrength` / `GetRelativeStrengthRanking`，单票也复用全市场一次取数，同时得到板块成分收益与全市场分位）；`container.py` 装配；`api/routes.py` 两个路由（**榜单必须定义在 `{code}` 动态段之前**）。
- 测试：`backend/tests/test_relative_strength.py` 共 **24 条**——7 条纯函数（量化/缺值不算 0/等权剔除缺样本/超额双缺/分位与位次/一级行业挑选/窗口校验）、13 条假 port 用例（指数基准、板块基准剔除停牌成员并计数、分位与位次、窗口不足、无行业、停牌按自己最后一根算、未知代码、日历不足、显式板块校验、榜单排序与 direction 无关、板块限定、参数校验、无锚点）、4 条真库接口契约（单票字段与序列化、榜单信封与排序、板块基准、未知/非法参数 422）。
- 门禁（本 worktree，末行原文）：`pytest -q` → `2418 passed, 2 skipped, 15 warnings in 44.76s`（新增 24 条；另两条 skip 是平台门控：本机没有 `sh`、Windows 用 ACL 而非 POSIX mode）；`ruff check app tests` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- 剩余风险/已知局限（不改就是不改）：①**不复权**——窗口内送转/除权的票收益会失真，`kline_daily` 有 `adj_*`/`hfq_*` 但混用会让 RS 与排行/`change_pct` 口径不一致，要改就整体换；②**等权板块基准**容易被小票带偏，流通市值加权未实现；③**概念板块不作默认基准**（可重叠、轮动快），只支持显式 `sector=`；④**极端值照实输出**：模拟盘种子数据里 002242 九阳股份 8.21 → 35.05（60 日 `rs=3.4005`）排第一，RS 不做缩尾，是不是脏数据由调用方看 `close`/`anchor_close` 自行判断；⑤未做行业中性化（RS 已经是对行业超额，再中性化会变成「对行业超额的超额」）。
### ✅ 已落地：连板数自证（用日线自己数 + 与 `zt_pool.limit_days` 全量对拍）（item 175，2026-11-24）

- 为什么做：`zt_pool.limit_days`（对外 `board_count`）一直全信上游东财 `lbc`，没有任何交叉校验。`kline_daily` 已经全市场全量，收盘价 + 涨跌停规则足够自己数一遍；这一片只做「自证 + 对拍 + 出报告」，**不改上游采集、不改 `zt_pool` 写入、不改读路径、不加迁移**。
- 纯函数 `backend/app/marketdata/domain/board_count.py`（零框架依赖）：`count_consecutive_limit_up(code, bars, *, as_of, name, market_dates)` 返回 `BoardCountResult{count, days, break_reason, break_detail, suspected_corporate_action}`，每天带 `matched_by`（`price` / `change_pct`）、`limit_price`、`skipped_sessions`；`guess_mismatch_cause()` 把不一致归到「除权除息 / 涨停口径差异 / 历史不足 / 当日无日线 / 上游偏低」。涨跌幅限制直接复用 `shared.kernel.trading_rules.limit_pct`（主板 10% / ST 5% / 创业科创 20% / 北交 30%），不另写一份。
- 对拍脚本 `backend/scripts/board_count_audit.py`（只读，`--date/--days/--limit/--json/--fail-on-mismatch`）：`python -m scripts.board_count_audit --days 40`。逐日汇总一致率 + 不一致明细 + 成因分布 + 兜底/停牌统计。
- **对拍结果（2026-11-24，库内 `zt_pool` 全量）**：28 个交易日 / 1654 行（`limit_days` 无 NULL，最大 11）→ **一致 1654、不一致 0（100%）**；3 天靠 `change_pct` 兜底（2 只）、17 处连板段跨停牌日（8 只）。首轮（简单实现：市场日历相邻 + 全板块四舍五入）先后报过 7 条不一致，逐条查下来全部是**口径**不是数据错：002122 / 002872 是停牌缺 bar（市场日历相邻假设错），603040 / 002827 是除权除息（原始价算的涨停价对不上），920489 / 920096 / 920896 是北交所取整（见下）。
- **四条口径结论**（已写进 `docs/data-model.md`「连板数口径」+ `docs/glossary.md` 连板行）：① 涨停判定 `close == 涨停价`；② 取整分板块——沪深创科四舍五入到分，**北交所向下取整到分**（全市场 2026-09..11 日线验证：北交所 12 个涨停日全部等于向下取整值、0 个等于四舍五入值；沪深创科 836 vs 0）；③ 除权除息日按上游 `change_pct` 兜底（原始涨幅与 `change_pct` 差 > 0.05pp 且 `change_pct` 触及限制）；④ **停牌不打断连板**，按该股自己的相邻日线回溯，跳过的市场交易日只记 `skipped_sessions` 做说明。
- 结论与建议：自算值可作为独立校验/回补手段，但**暂不替代上游**——历史 ST 名称变更不可回溯（只拿得到目标日名称）、除权日依赖上游 `change_pct`（不是纯本地推导），替代前要先补这两块。北交所取整差异已记入 `docs/roadmap.md` 缺口 #15（`trading_rules.limit_prices` 仍按四舍五入；向下取整的涨停价更严，不会放过越界单，故下单链路不动）。
- 测试：新增 `backend/tests/test_board_count.py` 13 条（三板/ST/GEM/BSE 幅度、四舍五入与北交所向下取整、非涨停断板、停牌不断板、除权兜底与除权日不误判、`as_of` 无 bar、历史不足、乱序去重截断、成因分类）。
- 门禁：`pytest -q` → **2408 passed, 1 skipped**（基线 2395 + 13）；`ruff check app tests` → All checks passed!；`scripts/check_docs.py` → 0 error(s), 0 warning(s)；无迁移、无前端改动、未重启 8700。
### ✅ 已落地：剩余的 agent 级页面改用户视角（账户 / 持仓 / 订单 / 流水、角色、打法、活动）（item 78，2026-11-24）

- 为什么做：item 78 要收掉「页面隐式跟随最近选中的会话 agent」的尾巴。盘点下来主体工作其实已被前三片吃掉：item 154 把账户详情改成按账户绑定的 agent 取数（`accountTradeScope`），item 157 删了全局选中 agent 与 `X-Arena-Agent` 的隐式兜底，item 158 加了按用户聚合的 `/my/activity`；角色/打法从用户通道上线起就是 user JWT + `can_edit`。本片做的是逐页核实、把三处仍在「猜归属」的漂移收口，并把口径写进文档。
- **逐页选型（全部 A：用户视角；没有页面需要 B 的「当前 agent：X」切换器）**：`/me/accounts` 账户列表走 `/my/accounts`（用户通道），`bound_agent_id` 只当展示字段；`/me/accounts/:id` 的持仓/委托/成交数据主体是**账户**，agent 由 `account.bound_agent_id` 决定（`accountTradeScope`），未绑定就明说查不了，页面上「绑定的 agent」卡把这条关系显示出来；`/me/roles` 与 `/me/playbooks` 走用户 JWT 的 `/strategy/*`，后端按当前用户落 `user_id`，归属只看 `can_edit`；活动抽屉群聊/空会话走 `/my/activity`（可再按 agent 筛），单聊走 `/activity` + 会话 `agentId`（对话对象本身就是明示）。**不加切换器**的理由：item 157 已删全局选中状态，加回来会让用户以为网页有一个全局 agent 身份。
- **修掉的五处漂移**：①「我的」页角色卡「我建的」原来数 `source === "agent"`——网页建的角色是 `source="user"`，只有 agent 经 MCP 建的才计，自己建一半不计；改为统一口径（非预设且 `can_edit`）。②`AccountsPage` 缺错误分支，`useMyAccounts` 失败会掉进空态写「账户由管理员开通」，把「读不到」说成「没有」；补 `ErrorState` + 重试，计数显示「—」。③同页本金池读不到时显示 `¥0.00`，改为「—」（缺数据不是零余额）。④`AccountDetailPage` 的 agent 名单查询失败时，已绑定账户会显示「未绑定」；改为回落 `agent #id` + 重试。⑤`CapitalPage` 的本金池 / 账户 / 资金流水三块同样只有加载与空态，查询失败会说成「没有」；补错误态与重试。
- **口径收口成一个纯函数**：新增 `frontend/src/lib/strategy-ownership.ts`（`strategyOwnership` / `strategyOwnershipLabel` / `isOwnStrategy`）：预设优先于 `can_edit`（管理员可改预设也不等于他建的），其余只认后端按 `user_id` 算好的 `can_edit`，`source`/`agent_id` 只作来源标记。角色页、打法页、我的页、agent 新建弹窗的角色提示都改调它；顺带把角色页的「内置」统一成 glossary 口径「预设」。
- **活动页核实**：`ChatPage` 的群聊/空会话走 `useMyActivity`（`/my/activity`，带 agent 下拉筛选），单聊走 `useAgentActivity`（会话 `agentId`），加载/错误/空三态齐全；item 158 的通道已接上，本片未改其行为（`lib/activity-feed.ts` 与 `components/chat/activity-panel.tsx` 一行没动）。
- **需要的新接口：无**。没有为这五类页面造后端：账户/活动已有 `/my/*` 用户通道，角色/打法本来就按用户归属，持仓/委托/成交继续用账户绑定的 agent 作用域；唯一缺的「用户级持仓/订单/成交只读接口」只在报告里列出，等决定后再派，不在本片新建。
- 测试：`frontend/src/lib/strategy-ownership.test.ts` 3 条（预设优先于 can_edit / user 与 agent 来源都算我的 / 别人公开条目是他人）。
- 门禁（本 worktree，末行原文）：`npm run build` → `✓ built in 9.59s`；`npm test` → `tests 63 / pass 63 / fail 0`（基线 60 + 3 条新增）；`npm run lint` → `时间出口 lint：0 处违规` + `UI 标准 lint：46 个图标按钮 / 0 处违规`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。后端未改，未跑 pytest（本 worktree 无 `backend/.venv`）。
- 剩余风险：①本片只跑了构建与纯函数用例，没起 8700 真库在浏览器手点五类页面（任务要求不重启 8700）；②「用户级持仓/订单/成交只读接口」仍缺，账户未绑定 agent 时这三张表按设计查不了；③`MePage` 的「预设」计数仍按 `source === "preset"`，若后端将来给预设换 source 值要同步。


### ✅ 已落地：S1 成本计量与三级硬闸（item 111 切片 1，2026-11-24）

- 为什么做：调研报告 `proposal-agent-collaboration.md` 的 S1。完成前先补了三条「查不到」的采样，结论改变了方案：①agent 3（claude）`token_used` 一直为 0 **不是解析器的问题**——本机装的 `~/.arena/listener/pkg/0.4.0/app/agent/listener/daemon.py` 全文没有 `token_used`，收尾只发 `session_id/outcome/summary`，上报是 item 132（同日更早）才进仓库的；②claude 真输出有 usage（`result.usage={input_tokens:22115, cache_creation_input_tokens:0, cache_read_input_tokens:10240, output_tokens:22}`、`total_cost_usd=0.1224`），但**Anthropic 的 `input_tokens` 不含缓存**（resume 轮实测 `input=198 / cache_read=32256`），原解析只加 input+output 会把命中缓存的三万 token 记成 0；③codex 现预设 `codex exec -` 的 usage 只以人类可读 `tokens used\n14,482` 打到 stderr、无拆分，**换 `--json` 才有结构化 usage**（`turn.completed.usage={input_tokens:18189, cached_input_tokens:3712, output_tokens:5}`，且 `cached_input_tokens` 是 input 子集，`turn.completed` 还是累计快照）；④`wake_policy.max_tokens_per_day` 名义存在但 agent 3 的 budget 里**根本没这个键**，而投递闸写成「policy 有该键才查」，于是它连名义上限都没生效。
- **计量**：新增 `backend/app/agent/listener/usage.py`（自包含，随包发布）+ 服务端 `shared/events/domain/usage.py`（只认线格式）。总量公式两条 CLI 统一为「四项相加」，claude 四项原样、codex 先把 cached 从 input 扣出再计入 cache_read；流式 `message_start/message_delta` 先于 `result` 到达，所以同一次调用内逐项取大（`grown`）、跨调用才相加（`plus`）。codex 预设改 `codex exec --json -`（resume 加 `--json`），新增 `PARSER_CODEX` 解析 `thread.started/item.completed/turn.completed`。`run_record` 加 8 列（`token_measured/token_input/token_output/token_cache_read/token_cache_write/token_billed/usage_source/room_id`），`wake.done` 线格式加四个计数与 `usage_source`：**拿不到 usage 时不写 0**，只回 `usage_source=unmeasured`，服务端按 `budget_unmeasured_run_tokens`（5 万）估算入账并置 `token_measured=false`。
- **三级硬闸**：单 run 在 listener 流式解析里掐（`run_cli_streaming(token_limit=…)`，读 `StreamParser.observed`——**含还没结算的那次调用**，否则闸门要等这轮结束才生效），掐断时 outcome 记 `blocked`、照实上报已烧量、`usage_source` 前缀 `cutoff:`、不因「会话续用失败」重跑；单 agent 日在投递闸（默认 1 亿对**所有** agent 生效，不再「policy 有键才查」）与 `/wakes/claim` 双判；单 room 日在 claim 按 `event_payload.room_id` 汇总。超限=先知会再拒绝：claim 回执带 `rejected[{wake_id, code:"token_budget", level, limit, used, remaining}]`，wake 落新状态 `skipped`（不是 failed/dead），并发一条 `budget.exceeded`（P1，同 agent×level×天一条）。P0 白名单（`human.directive` / `system.kill_switch` / `contest.eliminated` / `risk.*`）只绕过 agent 日档，不绕 run 档与 room 档；`agent.self_trigger`、pulse 一律进闸。
- **可观测**：`GET /admin/agents/{id}/cost?days=7`、`GET /admin/cost`（按当日消耗倒序），今日分「实测 / 未计量估算」两栏 + 四档上限 + 剩余 + 被拦次数 + 近 N 天；`/admin/agents/{id}/runs` 加 8 个字段（加而不删）；前端 Agent 详情抽屉加「成本」折页。
- 文档：新增 [cost-budget](cost-budget.md)（口径/闸位/白名单/边界的判断理由）；`data-model` 补 run_record 8 列与 `skipped`；`event-catalog` 新增 `budget` 域与 `budget.exceeded`；`agent-listener` 加 §7.1；`admin-console`/`api-reference` 补两个端点；`scripts/check_docs.py` 的 `EVENT_RE` 加上 `budget` 域（否则新事件域不受漂移门禁约束）。
- 测试：`test_token_budget_db.py`（真库隔离 schema，8 条：超 agent 日档拒下一轮而 P0 放行 / 未超放行 / 超 room 日档连人都拦 / 未计量按估算入账不写 0 / 未计量累积也能撞上限 / summarize 分栏 / 线格式列落值 / room_id 让房间求和生效）、`test_token_budget_admin_db.py`（真库，3 条：成本视图口径与 404）、`test_listener_usage.py`（10 条，断言全部来自真实 CLI 采样值：claude 32377 与 32540、同调用取大、跨调用相加、codex 18194 与 36408、raw 未计量只回来源、真子进程掐断 `token_cutoff=True` 且 `duration_s<20`）、`test_listener.py` 加 `test_run_session_reports_cutoff_usage_as_blocked`。**测试抓到真 bug**：claude 流式用量在结算前只存在于 `_call_usage`，闸门读 `token_usage` 会漏掉正在跑的那一轮 → 加 `StreamParser.observed`。
- 门禁（本 worktree 原文）：`pytest tests -q` → `2419 passed, 1 skipped, 15 warnings in 41.89s`；`ruff check app tests` → `All checks passed!`；`alembic heads` → `20261226_run_token_usage (head)`（单头，且已在开发库实跑 upgrade）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；前端 `npm run typecheck` → 通过、`npm test` → `pass 63 / fail 0`、`npm run build` → `✓ built in 8.27s`、`npm run lint` → 时间出口 0 / UI 标准 0。
- 真 CLI 实测（不是测试桩）：新解析器跑真 claude，`{"measured":true,"input":5334,"output":70,"cache_read":27392,"total":32796,"source":"claude-result","duration_s":13.1}`；同一命令给 `token_limit=2000` → `{"exit_code":1,"token_cutoff":true,"total":32771,"source":"claude-stream","duration_s":7.3}`，进程树被真实杀掉。
- 剩余风险：①本机跑着的 listener 仍是 0.4.0 旧包，**必须 `install-listener.ps1 -Action update` 才会开始计量**，否则服务端只会看到「未计量」并按 5 万/次估算；②`budget.exceeded` 只有事件流 + 后台接口，没有站内信（要动 `NotificationKind` 枚举，留给 S2）；③默认 agent 日档 1 亿对所有 agent 生效，之前「没配该键就无限」的 agent 现在有上限——若某 agent 真被拦，调的是 `wake_policy.budget.max_tokens_per_day` 而不是关闸；④按 role / 按 room 的成本视图只有后端聚合，没有页面（S4 群聊 digest 依赖）。
### ✅ 已落地：选股 / 形态筛选（站上均线、放量新高、首阴、回踩）（item 177，2026-11-24）

- 为什么做：此前 agent 要判断「站上 20 日线 / 放量新高 / 首阴 / 回踩」只能自己翻日线，一次几百只、口径各写一遍，容易漏前视和单位坑。本片把常见形态做成**可组合条件 + 一个只读 REST**：数字归工具，选不选仍归 agent。
- **为什么是纯函数而不是 SQL**：所有条件共享同一份「每票最近 N 根日线」窗口，一次装进内存后逐票求值；不动态拼 WHERE（无注入面、无参数组合爆炸），谓词是纯函数可精确单测，新条件只需实现函数并注册。代价是内存与 Python 遍历（全市场 0.6–2.6s），批量扫全历史应下沉 SQL/列存，而不是调大窗口硬扛。
- **条件注册表**：`backend/app/analysis/domain/patterns.py` 的 `CONDITION_SPECS` 注册 `above_ma5/above_ma10/above_ma20`（收盘 ≥ N 日简单均线，等号算站上）、`volume_breakout`（量 ≥ 前 N 日均量 × M 且收盘 > 前 W 日最高收盘；默认 N=5、M=2、W=20，均量/新高都不含当日）、`first_yin`（前一交易日 `zt_pool.limit_days ≥ min_limit_days` 且当日 close < open；默认 1 板，严格二板传 2）、`pullback_to_ma`（最近 N 个交易日内有涨停，当日最低 ≤ M 日均线 ≤ 收盘；默认 10 日 / MA5）。每个 spec 带 `title/definition/required_bars/evaluate`，路由、分页、排序、命中原因自动复用。
- **接口**：`GET /api/v1/analysis/patterns?conditions=above_ma5,volume_breakout&match=all&sort=change_pct&page=1&page_size=50`（analysis 域，复用 `TradeDateParam` 与统一信封）。返回 `{fact,gap,evidence,as_of}`，每条含 `code/name/market/board/close/change_pct/volume_ratio/amount/hit_count/hits[{condition,reason}]`；`match=all|any`、排序 6 字段、分页 `page_fact` 信封、窗口不足计入 `insufficient_history_count` 且不当成「不满足」，指定日无日线走 `gap` 并给出库内最新交易日。
- **防未来函数**：窗口只取 `trade_date ≤ as_of`，`bars[0]` 必须等于所筛日；均线按该票最近 N 根（停牌日自然跳过）；放量基准与新高窗口都排除当日；首阴只看前一日涨停，回踩的涨停事实截至前一日。`as_of` 用 `KLINE_READY=15:30`（新增于 `shared/kernel/time.py`，`db_snapshot.py` 改为引用，避免两处定义漂移）。
- **发现并兜底的真实数据缺陷**：2026-11-20 全市场 `kline_daily.volume` 被按「手」入库（其余日为股；Σvolume 约 1.08B vs 正常约 100B，5572 根满足 `volume*close < amount*0.02`）。读路径 `normalize_volume` 仅对明显单位错的行 ×100，`amount` 缺失不猜，响应 `volume_unit_fixed_bars` 给出修复根数（11-24 窗口含 11-20 时 5,572）。**未改上游采集**，根因修复需另开切片；这是读侧可观测兜底，不静默改数。
- 文档：新增 `docs/pattern-screening.md`（设计取舍 / 条件口径与默认值 / 防未来函数 / 参数与响应 / 新增条件步骤 / 已知限制）；同步 `docs/glossary.md`（形态筛选、站上均线、放量新高、回踩）、`docs/README.md`（任务路由 + 市场索引）、`docs/api-reference.md`（接口小节）。
- 测试：新增 `backend/tests/test_pattern_screening.py` 33 条——6 个条件正例/反例、等号边界（MA 等号命中、量比等号命中、收盘持平前高不算新高）、新股窗口不足、停牌导致前一根不是上一交易日、回踩最低未触均线不算、`normalize_volume` 三态、组合 all/any + 排序空值最后 + 分页信封 + 未知条件/参数 422 + gap 两分支，以及两条真库用例（归一后 `0.5 ≤ volume/(amount/close) ≤ 2.0` 不变量、REST 契约与真库命中数 >1000）。
- 全市场实测（2026-11-24，universe 5,575；含装窗口+计算，未含序列化）：`above_ma5` 1,416（不足 3，0.70s）、`above_ma10` 531（11，1.02s）、`above_ma20` 540（23，2.14s）、`volume_breakout` 14（24，2.08s）、`first_yin` 67（6，0.64s）、`pullback_to_ma` 10日/MA5 66（2，1.05s）；`first_yin` 严格 2 板 5 只、3 板 2 只，回踩 MA10 45 只、MA20 28 只；`above_ma20,volume_breakout` all 14 只 / any 544 只。ASGI 端到端 0.80–2.62s，30 根窗口冷装 2.84s。
- 门禁（末行原文）：`pytest -q` → **2441 passed, 1 skipped, 15 warnings in 46.64s**；`ruff check app tests` → `All checks passed!`；`scripts/check_docs.py` → `0 error(s), 0 warning(s)`。无迁移、无前端改动、未重启 8700、只读查库未写库。
- 剩余风险：①不复权价在除权日附近会让均线跳变，等 `adj_close` 当日可用后再改双口径；②2026-11-20 的 volume 单位问题只做了读路径归一，采集根因与历史回补未修；③默认不排除 ST/退市/低流动性，需要时应加显式参数而不是在谓词里偷偷改 universe。
### ✅ 已落地：修 `SqlContestRepository.get_entry_by_id` 引用不存在的 `self._entry`（item 180，2026-11-24）

- 为什么做：item 173 盘点时发现既有 bug——`get_entry_by_id` 写成 `self._entry(row)`，而 `_entry` 是模块级函数、类上并无该属性，走到就 `AttributeError`。同类 `get_entry` / `list_entries` 一直用模块级 `_entry`，这里是笔误。
- **调用方盘点（2 条，都是活代码）**：`ApproveEntry.execute`（`application/contests.py:635`）与 `RejectEntry.execute`（`:710`）；两者唯一上层入口是后台报名审批 `POST /api/v1/admin/contests/{contest_id}/entries/{entry_id}/approve` / `.../reject`（`api/admin_routes.py:254` / `:278`）。路由层只多包一层 `audit_record`，没有其它分支或早退能绕过这两次 `get_entry_by_id` 调用。结论：**不是死代码**，后台点「拒绝/通过待审批报名」必崩。
- 修法：`self._entry(row)` → `_entry(row)`（`infrastructure/sql_repository.py:207`），与同文件 `get_entry` / `list_entries` 的写法一致；不新增依赖、不改端口签名、不动 160/173 行为。
- 为什么没被测试挡住：`tests/test_competition.py` 的 `FakeContestRepo` 自带 `get_entry_by_id` 实现，审批用例全部走 Fake，SQL 实现这一行从未执行过。新增 `tests/test_contest_entry_by_id_db.py` 2 条真库用例：直接按 id 取（含不存在 id 返回 `None`），以及 `RejectEntry` + 真仓储走完整链路（取数 → 置 `rejected` → 发 `contest.entry_rejected` → 落库）；临时回退该行验证过两条用例会以 `AttributeError: 'SqlContestRepository' object has no attribute '_entry'` 失败。未走 HTTP 的原因是后台路由要管理员会话 Cookie + CSRF，而路由与用例之间只差审计写库，覆盖用例层即覆盖该行。
- 门禁（本 worktree，末行原文）：`pytest -q` → **2416 passed, 1 skipped**（基线 2414 + 本片 2 条）；`ruff check app tests` → `All checks passed!`；`scripts/check_docs.py` → `0 error(s), 0 warning(s)`。无迁移、无前端改动、未重启 8700。
- 剩余风险：后台审批仍没有 HTTP 级用例（管理员会话/CSRF 装配成本高），路由到用例的胶水代码（审计记录字段）不在本片覆盖范围。

### ✅ 已落地：S2 角色 kind + 非交易硬闸（item 111 切片 2，2026-11-24）

- 为什么做：`Role` 原来是纯交易授权模板（20 个预设全是交易风格），非交易角色只加标签等于只改提示词——agent 照样能下单。本片把「这个角色能不能交易」变成库里可判定的事实，并在**工具清单 / 用例最外层 / 提示词**三处用同一份判据生效。
- **数据模型**：`role` 加 6 列——`kind`（trading/research/risk/review）、`capabilities`（`*`/market.read/account.read/trading.write/strategy.read/strategy.write）、`trading_enabled`、`budget`、`run_profile`、`output_contract`；迁移 `20261227_role_kind`（down_revision `20261226_run_token_usage`）把存量行一律回填交易档案，**升级不改变任何已有 agent 的行为**。迁移在开发库实跑 upgrade → downgrade → upgrade 往返。
- **判据只有一份**：`shared/kernel/capabilities.py` 的 `can_trade(capabilities, trading_enabled)`（词表放 shared 而不是 strategy，因为 strategy 写、identity 透传、trading 判定三方共用；任一方自建词表，拼写漂移就会让闸门静默失效）。
- **硬闸**：`place_order` 最外层（`ensure_not_killed` 之前）读 `agent.role → role`，非交易角色开仓 → `403 role.trading_disabled`，**owner full 也拒**。只拦 `side=buy`：**平仓与撤单放行**——撤单只减小敞口，平仓被拦会在行情崩时把持仓焊死，「不留裸仓」优先。角色行缺失/被删按历史行为放行（不是 fail closed），真正的禁交易只有显式 `trading_enabled=false`。
- **工具过滤**：MCP `tools/list` 按 capability 过滤，非交易角色看不到 `order_place`/`order_cancel`（`order_query` 是只读，保留）；映射表 `agent/domain/tool_capabilities.py` 登记全部 79 个工具，有单测盯住「注册集合 == 映射表集合」。`/agent/me` 读不到时回退全量，不因后端抖动裁工具。REST 与 MCP 走同一用例，换掉 MCP 直接打 REST 一样被拒。
- **提示词**：listener `WakeContext` 带 `role_kind/trading_enabled/capabilities/output_contract`，非交易 agent 不再自称交易 agent，不写 held/full 下单话术、不列 `order_*`，改为声明「角色不参与交易 + `role.trading_disabled`」并带上产出契约。`/agent/me` 与 `daemon` 同步透传。
- **3 个非交易预设**（走既有 seed）：研报挖掘（research）/ 风控调研（risk）/ 盘后复盘（review），都不绑打法、不给交易能力；预设订阅只订 P1+（P0 由平台安全底线统一附加，风控调研原先误订 P0 已改正）。`UpdateRole` 换 kind 且未显式传档案时走新 kind 默认值，防止 `trading → research` 把 `["*"]` 和 `trading_enabled=true` 带过去。
- **run_profile 形状（S3 的输入）**：`{run_timeout_seconds, max_wakes_per_day, max_run_tokens, checkpoint_required, resume_limit, model}`，已知键校验、未知键保留、缺失补默认；交易 900s/96 次，研究 3600s/24 次，风控 1800s/24 次，复盘 7200s/12 次且 `checkpoint_required=true`。`budget` 交易角色留空（沿用 S1 的 agent/room 三级硬闸），研究/风控/复盘给日 token 预算；`output_contract` = `{deliverable, format, sections, requires_evidence}`。
- 文档：新增 [role-kinds](role-kinds.md)（类型/能力/三道闸/撤单平仓理由/档案形状/已知限制）；同步 `data-model` role 节、`glossary`（角色类型/能力/运行档案/产出契约）、`README` 任务路由与索引、`proposal-agent-collaboration` S2 标 ✅。
- 测试：`test_role_gate.py` 14 条（owner full 买单被拒且落 rejected 审计 + 事件 / 卖单与撤单放行 / 交易角色与无 gate 行为不变 / 默认档案 / tools-list 过滤在三态 / prompt 分支 / 映射表覆盖 79 工具）；`test_role_gate_db.py` 3 条真库（`/agent/me` 回 role_kind=research、**REST `POST /api/v1/order` 返回 403 且 `data.code=role.trading_disabled`**、换交易角色不被角色闸门拦）。另更新 `test_migrations`（单头）、`test_strategy_seed` / `test_identity_preset_subscriptions`（23 预设、迁移覆盖 20 + 新增 3）。
- 门禁（本 worktree 原文）：`pytest -q` → **2526 passed, 1 skipped, 2 failed**——两条失败都在 `tests/test_pattern_screening.py`，依赖 2026-11-20 的 volume 单位异常数据；该日数据已被 item 181 的回补修好（`volume*close < amount*0.02` 的行 0/5572），**在基线 386cba5 的独立 worktree 上同样失败**，与本片无关；`pytest tests/test_role_gate.py tests/test_role_gate_db.py -q` → 17 passed in 3.17s；`ruff check app tests` → All checks passed；`alembic heads` → 20261227_role_kind（单头）；`scripts/check_docs.py` → 0 error(s), 0 warning(s)；前端 `npm run typecheck` 通过、`npm run build` → ✓ built in 10.38s。
- 剩余风险：①`run_profile`/`budget`/`output_contract` 只是数据，listener 还没按它执行（S3）；②前端只加了响应字段，没做按 kind 分组与「禁交易」徽标；③旧版 listener 仍会自称交易 agent（下单仍被用例层拒）；④`test_pattern_screening` 的两条断言绑定了「坏数据存在」，数据修好后会红，应改为构造数据或删掉该断言（另开切片）；⑤角色按 `name` 字符串绑定，改名不同步 agent（既有问题，本片未动）。
### ✅ 已落地：回测基线（市场快照回放 + 策略接口 + MA20 放量实测）（item 178，2026-11-24）

- 为什么做：`docs/backtest-engine.md` 只有口径规范、没有一行实现，README/roadmap 里「打板回测 366 笔胜率 55.7%」在仓库内 grep 不到、`git log -S` 也没有，**不可复现**。这一片给「策略能不能赚钱」一把可复现的尺子：还原任意交易日 T 的决策快照 + 一条最简单、可逐笔人工核对的基线。只加读路径 + 纯函数 + 脚本，不改上游采集、不写实盘/模拟盘、不下单、不碰 trading 撮合、不加 MCP 工具、不做前端。
- 分层（DDD 四层，domain 零 IO）：`backend/app/strategy/domain/backtest.py`（`Bar` / `MarketSnapshot` / `Strategy` 协议 / `Ma20VolumeBreakout` / `Trade` / `simulate_trade` / `max_drawdown` / `compound` / `BacktestReport`）→ `application/backtest.py`（`MarketReplay` 只读 SQL → 快照；`replay_strategy` 按日重放 + 结算）→ `scripts/backtest_baseline.py`（`--days 20` / `--start --end` / `--json` / `--show-snapshot`）。涨停价、费用、ST 判定、交易日历全部复用 `shared/kernel/trading_rules` 与 `shared/infra/calendar`，不复制第二份。
- 快照回放：一次 `kline_daily between window_start and window_end` 查询 + 每票游标切片（**严格 ≤ T**）；涨停池（T 日 15:05 后最终口径，连板高度取 `limit_days`）、情绪（`emotion_daily`）、板块强度（`sector_daily` `kind='industry'` 按成交额份额前 10）、证券名称（`securities`）各一条查询；执行价（T+1/T+2 开盘）**不进快照**，由 `ReplayData.opens` 单独存，策略返回之后才查。缺失/异常写 `gaps` 不填 0。实测 2026-11-24 快照：5585 只有 bar、涨停 54、最高 4 板、炸板 69、跌停 2、情绪「退潮」。
- **防未来函数（四道闸，5 条测试钉住）**：①`_load_bars` SQL 上界到 `max(signal_dates)`；②`MarketSnapshot.__post_init__` 遇到 `bar.trade_date > trade_date` 抛 `FutureDataError`（`code="future_data"`，HTTP 422），不静默截断；③`MarketReplay._validate` 对晚于行情最后一天的日期直接报错（「回测不能用未来数据」）、非交易日抛 `NoTradingDayError`；④`Strategy.select(self, snapshot)` 只接快照，`inspect.signature` 断言参数恰好 `["self", "snapshot"]`——谁加 `session` / `opens` 参数，`test_strategy_signature_only_takes_snapshot` 立刻红。
- 基线（MA20 + 放量 1.5× + 成交额 ≥ 5000 万 + 非 ST/退 + 当日非涨停，按量比取前 5 等权，T 收盘出信号 → T+1 开盘买 → T+2 开盘卖，费用按 `calc_fee`）：**最近 20 个交易日（2026-10-28..2026-11-24）85 笔、胜 30 负 55、胜率 35.29%、平均净收益 −1.517%/笔（毛 −1.416%、费用 −0.101%）、中位 −1.452%、累计 −23.467%、最大回撤 −25.626%、等权基准 −8.699%（日均 −0.471%）、日均超额 −1.046%**。最好 002685 +13.80%、最差 920489 −16.22%；17 个有成交日里 5 正 12 负。**为负是合理的**——窗口是退潮市（等权基准 −8.7%），日线「放量突破」在退潮期买的是最后一波接盘；它的价值是基准线：以后任何策略跑同一窗口都要先证明显著优于 −23.5% / −1.5% 每笔。
- 数据口径事故（写进 `gaps`，不当 0）：**2026-11-20 全市场成交量口径异常**——`volume` 合计仅 1.08e9 股（正常 ~9e10）、`amount` 正常 1.43e12、VWAP 中位数 1155 元（正常 ~12），只有「手」混进「股」能解释。当日 5572 只票被 `find_volume_anomalies`（VWAP 偏离前 5 日中位数 5 倍）剔除，0 个信号；2026-11-23 另有 4 只票同样处理。
- 已知偏差（写进 `docs/backtest-baseline.md` §五）：按开盘价全额成交无滑点 / 无成交量占比、T+1 开盘涨停后回落的票仍按开盘价成交、`securities` 只有 active 的 5927 只（已退市不在池 = 幸存者偏差）、不复权原价（`adj_*` 约 46% NULL、`hfq_close` 在 11-23/24 全 NULL，不能当复权源）——前四条偏乐观；剔除当日涨停票、停牌直接跳过偏悲观。
- 测试：新增 `backend/tests/test_strategy_backtest.py` **27 条**（快照拒绝未来 bar / 乱序 / 停牌无 bar、`_validate` 未来日期与非交易日与空日历、策略签名与 `isinstance(Strategy)`、选股正例 + 跌破均线/量比不足/成交额不足/涨停/ST/量能异常五条过滤反例、top_n 截断、量能异常检测三条、费用与非法价、最大回撤、重放的 T+1→T+2 结算 / 一字板跳过 / 停牌跳过 / 窗口末端无法结算）。
- 门禁（本 worktree，末行原文）：`pytest -q` → `2467 passed, 1 skipped, 15 warnings in 41.82s`（基线 2440 + 27 条）；`ruff check app tests scripts/backtest_baseline.py` → `All checks passed!`；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。无迁移、无前端改动、未重启 8700、未写库。
- 剩余风险：①五档快照撮合 / 滑点 / 封单模拟未做（`docs/backtest-engine.md` §五档吃单）；②除权修正待 `adj_*` 回补后接上；③样本只有 20 个交易日 / 85 笔，统计上不足以下结论，只能当管道连通性证明 + 基准线（`--days 250` 可跑）；④`kline_daily.volume` 的「手/股」口径问题应在采集侧修（本片只在消费侧识别并跳过）。

### ✅ 已落地：`token_measured=false` 的根因是「锁按 apikey 分文件 → 重装后新旧 listener 双跑」（item 183，2026-11-24）

- 为什么查：19:06 重装到 0.5.0 后，agent 4 的 run 461（`session_id=wake:676`，对应 `/chat` 的 `turn-26a73f5f`）跑完是 `state=ok / token_used=50000 / token_measured=false / usage_source='unmeasured' / token_input=output=0`——估算兜底生效了（不是写 0），但真实计量没拿到。先怀疑「对话 turn 与唤醒 run 走了两条路径」，**不是**：`daemon._run_session` 两条来源共用同一个 `run_cli_streaming`，`done()` 也只发一次 `usage.wire()`。
- **排除解析器**（真命令、真日志，不是测试桩）：`codex --version` = `codex-cli 0.171.0`，`printf 'Reply with exactly: pong\n' | codex exec --json --skip-git-repo-check -` 原始行含 `{"type":"turn.completed","usage":{"input_tokens":18178,"cached_input_tokens":3712,"cache_write_input_tokens":0,"output_tokens":5,"reasoning_output_tokens":0}}`——`--json` 本来就输出结构化 usage。把 run 461 的**真实 `stdout.log`**（`~/.arena-runs/agent-4/agent-4/runs/wake-676/stdout.log`，末行 `input_tokens=259151 / cached_input_tokens=193857 / output_tokens=1521 / reasoning_output_tokens=55`）喂给 worktree 的 `StreamParser(PARSER_CODEX)`，得到 `TokenUsage(input=65294, output=1521, cache_read=193857, measured=True, source='codex-turn')`、`total=260672`。两条通道在 7b14065 上都是对的。
- **根因（8 秒倒挂 + 创建时间锁死）**：`wake-676\stdout.log` 的 `CreationTime=19:07:51`，而 run 461 的 `ended_at=19:07:43`；`daemon._run_session` 里写日志（行 598）在 `wake.done`（行 724）之前，单进程不可能倒挂 → **wake:676 至少被两个进程跑过**，上报 unmeasured 的那个从没写过 `stdout.log`（原始用量永久丢失）。认领是原子的（`FOR UPDATE SKIP LOCKED`），所以不是「同一 wake 被抢两次」，而是**两个 listener 同时轮询同一个 agent**：`ListenerConfig.lock_path` 用 `sha256(apikey)[:12]` 当锁标识，而**重装会补发新 apikey**（`agent-3/api-key`、`agent-4/api-key` 的 mtime 都是 19:06）→ 旧进程握旧指纹锁、新进程握新指纹锁，两把锁互不相干；旧版 listener（59bfe0c 之前，压根没有 usage 字段）抢到唤醒后按老代码收尾，服务端只能 fallback 成 `unmeasured` + 估算 50000（`DEFAULT_UNMEASURED_RUN_TOKENS`）。`installer.lock_held` 同样只看新指纹锁，于是判「没在跑」，装完也发现不了。
- **修法（三条，缺一不可）**：①`ListenerConfig.lock_identifier` 改按 **agent 身份**（`agent-<id>`，`agent_id` 为 0 才退回 apikey 指纹），锁的语义本来就是「一个 agent 只能有一个 listener」，重装换 key 都撞同一把；②`lock_paths` / `InstallSpec.lock_paths()` 同时抢**旧指纹锁**（`legacy_lock_path`），0.5.0 及更早的残留进程只认它，抢不到就退出并把持有者 PID 写进日志；③服务端认领时留痕两条：`presence.note_claim_listener()` 按 `x-arena-listener`（默认 `pid<pid>`）在 5 分钟窗口内统计「同一 agent 有几个 listener 进程在认领」，多于一个就 `logger.warning("同一 agent 有多个 listener 在认领 …")`——这是**不依赖锁**的检测（不同 apikey 的两个进程各握各的锁、互相看不见），进程内内存够用且只做观测；`presence.listener_capability_gap()` 再比对心跳自报的 `listener_version`/`capabilities` 与 `app.agent.listener.__version__`/`CAPABILITIES`，落后就告警。`daemon.run()` 顺序改为**先解析身份再抢锁**（锁按 agent 分文件，没身份定位不到锁）；listener 版本 `0.5.0 → 0.5.1`，让机器上的 0.5.0 通过自更新（`GET /listener/package` 由服务端现算）拿到修复。
- **两条通道真机复验**（发真实 `POST /api/v1/chat/messages`，不是测试桩）：run 466（agent 4, codex, `wake:708`）`token_measured=True / input=72158 / output=1577 / cache_read=232831 / token_used=token_billed=306566 / usage_source='codex-turn'`，原始末行 `input_tokens=304989, cached_input_tokens=232831, output_tokens=1577`（304989−232831=72158 ✓，四项和 306566 ✓）；run 467（agent 3, claude, `wake:707`）`token_measured=True / input=361943 / output=179 / cache_read=0 / token_used=362122 / usage_source='claude-result'`，原始 `result.usage={input_tokens:361943, cache_creation_input_tokens:0, cache_read_input_tokens:0, output_tokens:179}`（四项和 362122 ✓）。
- 文档：`docs/agent-listener.md` §13.6 新增「坑 4：锁标识不能取 apikey 指纹」（含三条修法与单测名），§13.5 判活三条件与 `daemon.py` 行同步改成 `listener-{agent-<id>}.lock`。
- 测试：`test_listener.py` 加 `test_listener_lock_is_keyed_by_agent_not_api_key`（同 agent 换 key 撞同一把锁、`lock_paths` 含旧指纹锁）、`test_listener_exits_when_legacy_lock_is_held`（旧锁被占时退出且**放掉自己的身份锁**）；`test_listener_installer.py` 加 `test_installer_lock_identifier_ignores_api_key_rotation`、`test_lock_held_treats_legacy_lock_as_running`；`test_presence.py` 加 3 条 `listener_capability_gap`（当前版本无告警 / 0.4.0 缺 `token_usage` 告警 / 无通道行不刷假告警）。
- 门禁（本 worktree 原文）：`pytest -q` → **2542 passed, 1 skipped, 15 warnings in 44.60s**（本片新增 8 条：listener 2 / 安装器 2 / presence 4；另 4 条失败见下）；`ruff check app tests` → `All checks passed!`；`alembic heads` → `20261226_run_token_usage (head)`（单头，无新迁移）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。未动前端、未重启 8700、未提交远端。
- 4 条失败（`test_pagination_envelope` ×2、`test_pattern_screening` ×2）是**数据漂移**，不是本片引入：`test_lhb_dates_total_is_history_not_page` 期望 `1239` 实得 `1240`、`test_repository_normalizes_lots_and_matches_amount` 期望 `volume_unit_fixed_bars > 0` 实得 `0`（2026-11-20 的 volume 单位已被 item 181 回补修好，断言写死了修好前的现象）。在干净的 `D:\projects\ashare-arena`（develop，b808763）上同样 4 条红，已复现确认。
- 剩余风险：①**机器上还跑着 4 个 19:06 启动的 listener 进程**（2 个 agent × 2 进程），必须 `taskkill /F /T` 全部停掉再重装，否则新代码会因为「旧指纹锁被占」以退出码 2 拒绝启动（这是有意的：宁可起不来，也不要双跑静默降级）；②`~/.arena-runs/listener-<旧指纹>.lock` 这类残留文件不影响启动（OS 锁随进程退出释放），但会让 `lock_held` 在**旧进程真的还活着**时判「在跑」，属于期望行为；③不同 apikey 的老进程抢不到同一把锁，只能靠服务端 capability 告警暴露，根治要靠装完直接 `taskkill` 清场；④`legacy_lock_path` 是过渡逻辑，等机器上不再有 0.5.0 及更早的 listener 后连同 `lock_paths` 的旧指纹分支一起删。
### ✅ 已落地：S3 深度运行档位（claim 下发超时 + 断点续跑 + 心跳进度）（item 111 切片 3，2026-11-24）

- 为什么做：S2 把 `role.run_profile` 写进了库，但**没有任何执行端读它**——listener 一律 900s，研究类 20 分钟任务被腰斩，而平台要 6 小时才判超时，于是「job 被砍」和「run 还活着」同时发生。这一片把档位从角色一路接到 CLI 进程：`role.run_profile → /wakes/claim 回执 → listener → run_cli_streaming(timeout)`。
- 平台侧（下发）：`/wakes/claim` 回执新增 `run_timeout_seconds / resume_limit / checkpoint_required`，由 `SqlRoleCatalog.run_profile_of_agent`（agent.role join role.name，**不补默认值**）取角色档案、`strategy.domain.role_profile.resolve_run_profile` 补默认、`routes.run_limits` 夹上限。三条定死的口径：①没有角色/没配/老数据 `{}` → 900s（交易档），**交易不会被顺带放宽**；②超过平台 `agent_wake` 分档（默认 6h）按上限下发并 warning——下发值必须 ≤ reaper 上限，否则超时重投与续跑撞车；③`resume_limit` 平台夹到 ≤1。脏值（手工改库写进非整数）不连坐认领：捕获 `InvalidArgument` 回落交易档 + warning（原来会从这个 agent 每次 claim 抛出，等于永远唤醒不了）。
- listener 侧（执行）：`claim_tier` 读回执，脏/缺失回落 `--run-timeout`（默认 900）；超时记 **`partial`**（不是 blocked——跑不完是正常结果，不能污染失败率），同时写 `runs/<session>/checkpoint.json`（`session_id / cli / resumes / tokens / run_timeout_seconds / checkpoint_required / tail`），带 CLI 会话号（`--resume`）**续跑最多 1 次**，输出接在已流出的内容后面（不 reset writer）；续跑把活干完 → `acted`，摘要里注明「期间超时续跑 N 次」；仍超时 → `partial`，断点留盘，同 session 重投时 `resume_budget = resume_limit - 已续次数` **继续封顶**。**cancel 优先**：`result.cancelled` 显式排除在续跑条件外，不续跑、不留断点、断点清空。交易档 `resume_limit=0`，行为与改造前一致；对话轮（`human:*`）不适用这套语义：仍 240s、超时记 `blocked`、不续跑不留断点。
- 安装脚本：PS1 加 `-RunTimeout`、SH 加 `--run-timeout`（默认 900，落 `run.cmd`/`run.sh` 与 `install.json`）；`update` 不传时沿用 `install.json` 里的旧值。**默认值的解释**：900s 是交易档，正常由平台按角色下发覆盖，改角色档位不用重装；该参数只作老平台/离线排查兜底。
- 心跳进度：`POST /agent/heartbeat` 新增 `run_tokens: {run_id: 累计 token}`（只增不减，来自 `run_cli_streaming` 新增的 `on_usage` 回调，含进行中那次调用），落新列 `run_record.token_live`（`CASE WHEN id IN (…)` 逐条写）。**进度列不参与预算**——预算读 `token_billed`，否则跑到一半就提前撞日档。历史/后台接口（`/agent/history`、`/admin/agents`）带出 `token_live`。
- 契约（只加不改）：`WakeOutcome` 加 `partial`、`RunRecord` 加 `token_live`；迁移 `20261228_run_token_live`（down_revision 实查为 `20261227_role_kind`，单头）。前端 `WAKE_OUTCOME_LABEL` 加 `partial: 没跑完`。
- 装到本机要做什么：`-Action update` / `--action update` 换新版运行包即可；两个计划任务不动（由 owner 装）。
- 测试：`test_listener_run_profile.py` 8 条（平台下发 1200s / 脏值回落 900 / 研究档跑满 1200s 记 acted / 交易档仍 900 / 超时→续跑成功→acted / 两轮都超时→partial 且断点封顶、重投不再续 / cancel 不续跑且不留断点 / 心跳 token 只增不减）；`test_run_limits.py` 6 条（交易默认不移、研究 3600 与复盘 7200 原样、8h 夹到 6h、resume 夹 1、脏值回落）；`test_run_profile_db.py` 3 条真库（agent→role join 出档位、未知 agent 为 None、`touch_runs(tokens=)` 只写自己的 run 且不带 tokens 时不回 0）。
- 剩余风险：①续跑的「断点」是会话号 + 已产出尾巴，不是中间产物快照——CLI 必须支持 `--resume`，不支持续跑的 preset（echo 等）直接 partial；②`max_wakes_per_day` / `max_run_tokens` / `model` 仍未接线（见 role-kinds §九）；③listener 串行执行，长研究档会推迟同 agent 的 tick 唤醒（`_drain` 一次只领 1 条，不会超领）；④`token_live` 是心跳快照，进程被杀会停在最后值（收尾写 `token_billed`，视图以 `ended` 后的 `token_used` 为准）。

### ✅ 已落地：新股 / 无涨跌幅标的的涨跌停价（item 190，2026-11-24）

- **为什么做**：`limit_prices` 只按板块固定比例算涨跌停价，不看上市天数。北交所首日（920067 2026-11-23 收 39.10、+66.24%）和新股前 5 个交易日（001381 2026-11-03 收 84.55、+397.94%）本来没有涨跌幅，代码却按 30%/10% 算出涨停价，导致下单风控把真实成交价判成越界拒单，回测涨停过滤、竞价看板 `is_limit`、连板自证一起误判。规则原本就写在 `docs/trading-rules-reference.md` §2，只是从未实现。
- **上市日来源（实证，三级兜底）**：①`securities.listed_date`（库内 5925/5927 有值）；②为空时取 `kline_daily` 最早交易日（5908/5925 与上市日完全相同；13 只老股更晚，方向只会「当成老股」，安全）；③仍为空回源东财 F10 `CompanySurvey` 的 `LISTING_DATE`。**push2 `stock/get` 的 f26 根本不返回上市日期**（请求了也没有该键），腾讯 f47/f48 在无涨跌幅日的行为无法实测，两者都没有采用。最新三只新股 920067 / 920309 / 688827 的 `listed_date` 都是空，所以第 ②/③ 级不是摆设。
- **契约变化（只加不改）**：`trading_rules.limit_prices(prev_close, code, name, *, listing_trade_index=None, listed_date=None) -> PriceLimits(up, down)`，无涨跌幅返回 `(None, None)`；新增 `ListingPosition` / `has_price_limit` / `no_limit_sessions`。板块比例、ST 5%、北交所 floor/ceil（item 179 口径）一字未改；`up, down = limit_prices(...)` 的旧解包写法继续可用。
- **安全默认**：拿不到上市日 → 按板块比例算，**绝不把「未知」当首日**。测试 `test_plain_regression_ordinary_stocks_unchanged` 逐条钉住 6 只普通股票的涨跌停价等于改动前。
- **接线**（10 处调用方 + 下游）：`container.quote_port` 最外层加 `ListingAwareQuotePort`（agent 工具 / 监控评估 / 交易适配器一次覆盖）；下单风控 `check_price` 在 `limit_up/down` 为 `None` 时跳过涨跌停、价格笼子照旧；撮合 `plan_fills` 本就以 `is not None` 守卫；竞价采集 `CollectAuction._apply_listing_limits` 与读接口 `GetAuctionBoard` 都重算（历史行读时纠正）；`board_count` 无涨跌幅日不计涨停并给出说明；回测信号日过滤与 T+1 一字板按**执行日**的上市位置判断；前端 `stock-detail` / 对话行情块显示「无涨跌幅」而不是 0 / `-`。
- **测试**：新增 `tests/test_new_listing_limits.py`（15 条：北交所首日、创业板第 5 日无限制 / 第 6 日恢复 20%、科创板、主板注册制新股前 5 日、2023 年前老股与 2020 年改革前创业板不受影响、未知回落板块比例、普通股票回归矩阵）；`test_board_count` +3（首日不算涨停、第 6 日恢复后算首板、未知时旧口径保留）；`test_auction_board` +2；`test_trading_order_flow` +2（首日不拒单 / 有涨跌幅仍拒单）；`test_strategy_backtest` +2（涨停过滤跳过 / 回归仍过滤）。
- **门禁（本 worktree 原文）**：`pytest -q` → **2645 passed, 1 skipped, 15 warnings in 50.55s**；`ruff check app scripts tests` → 6 errors 全部是 develop 上已有的（`git stash` 后同样 6 条），本片新增 0；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`；前端 `npm run typecheck` 通过。
- **真机验证**：用真库跑 `ListingIndexResolver`：920067 2026-11-23 → `trade_index=1`（走 kline 兜底，securities 无该行）、001381 → 15、600000 → 6551；`ListingAwareQuotePort` 对 920067 首日行情输出 `(None, None)`，600000 仍为 `11.00 / 9.00`。
- **未覆盖**：主板注册制前的「首日 +44%/−36%、盘中±20% 停牌」、价格笼子、停牌、ST 摘帽、退市整理期都不在本次范围；`securities` 表仍无新股写入路径（靠 kline / F10 兜底），长期应把上市日纳入主数据同步。

### ✅ 已落地：证券主数据补上市日写入路径（item 193，2026-11-24）

- **为什么做**：item 190 的新股无涨跌幅判断要「上市第几个交易日」，三级来源里最便宜的第①级 `securities.listed_date` 却**没有写入路径**——5927 行里 5925 个值来自已删除的 `scripts/import_longtou.sh`（第 42-53 行把外部研究库的 `list_date` 整表 `copy_table` 进来，commit 867037a 删除），此后 688827 / 920309 两只真新股上市即空白，靠第③级逐只打东财 F10 兜着。本片把「上市日」接进已有的 15:15 主数据同步，兜底顺序一字未改。
- **来源实证（2026-11-24 实跑）**：东财 `clist/get` 的 `f26` 就是上市日（YYYYMMDD 整数），`ulist.np/get` 同字段；逐只与 F10 `CompanySurvey.LISTING_DATE` 对拍一致（688827→2026-11-10、920309→2026-11-17、920067→2026-11-23、600000→1999-11-10、001381→2026-11-03）。**`stock/get` 的 f26 仍不返回**——item 190 只验了 `stock/get`，漏了列表接口。腾讯报价 88 个字段没有上市日；东财 datacenter 的 `RPT_IPO_*` 报表全部 `code 9501 报表配置不存在`。选 `f26` 因为它搭在本来就跑的 60 页日更 sweep 上，**零额外请求**；同步代码不调 F10，第③级仍只在 `infrastructure/listing.py` 里。
- **全量对拍**：`clist` 5931 行 vs 库内 5927 行——库里有、clist 没有 0 只；clist 有、库里没有 4 只，其中 301661 / 688845 / 920319 的 `f2`/`f21`/`f26` 全是 `-`、F10 也无上市日（待上市/申购中），920067 已上市（2026-11-23）却缺主数据行；两边都有的 5925 只上市日**逐只相同，0 冲突**。
- **写入规则（只加不改）**：新代码**拿到真实上市日才 INSERT**（待上市的不插半成品行，进 gap 等上市后再同步）；已有行只在 `listed_date IS NULL` 时补，SQL 里再兜一道 `listed_date IS NULL`，非空一律不覆盖（与上游不一致只 warning 并计入 `listed_conflicts`）；股本仍只在上游有值时刷。拿不到就留 NULL，绝不用 kline 首日或「今天」顶替。端口/仓储改名：`ShareCapitalPort.get_share_capital` → `SecurityMasterPort.get_security_master`、`SqlSyncRepository.update_float_shares` → `sync_security_master`、`SyncShareCapital` → `SyncSecurities`；调度任务名保留 `float-shares`（换名会让当晚健康检查误报），CLI 增 `--what securities` 别名，两者只跑一次。
- **回填（owner 授权，只补空值）**：执行 `--what securities` 前 `securities` 5927 行、`listed_date IS NULL` **2** 行；执行后 5928 行、NULL **0** 行。`('688827','2026-11-10')`、`('920309','2026-11-17')` 补上；新增 `920067` = 2026-11-23（市场=北交所、细分行业=自动化设备）；301661 / 688845 / 920319 未入库（上游无上市日）。首日判定会变的只有这三只，全部是真新股；`600000` 等 5925 个已有值一个没动（实查 `600000.listed_date` 仍为 1999-11-10）。第二次跑：`inserted 0 / listed_filled 0 / listed_null_before 0 / conflicts 0`，股本刷新 5578 行，幂等。
- **测试**：`tests/test_securities_master.py`（15 条）：`f26` 解析（只认 8 位、非法→NULL）、缺价时上市日仍写、缺名称/代码丢弃、上游缺失保持 NULL、用例层 insert/fill/skip/conflict 的 fact 与 gap、上游失败/空返回走 `missing`；真库隔离 schema 用例证明「非空上市日不被覆盖、NULL 才补、待上市不插、跑两遍结果一致、行数不变」。
- **门禁（本 worktree 原文）**：`pytest -q` → **2657 passed, 1 skipped, 15 warnings in 58.86s**；`ruff check app scripts tests` → 6 errors，全部在未改动的 `scripts/bootstrap_history.py` / `cleanup_dirty_data.py` / `reconcile_capital_pool.py` / `smoke_account_management.py`（与 item 190 同一批存量，本片新增 0）；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- **未覆盖**：已退市/不在 `clist` 的代码不会被本轮刷新（保留原值）；不在库也不在 `clist` 的历史证券没有回补；F10 第③级兜底原样保留（仅当主数据与 kline 都为空时用）；主板注册制前老股、停牌、退市整理期等涨跌幅口径不在本片范围。

### ✅ 已落地：安装器在中文 Windows（GBK 控制台）不再编码崩溃（2026-11-24）

- **为什么做**：`python -m app.agent.listener.installer check` 在 cp936 控制台上以 `UnicodeEncodeError: 'gbk' codec can't encode character '✓'` 直接 traceback 退出。接入流程的设计是**用户自己的 agent 跑安装器、按退出码判断成败，失败就降级 cli**，所以崩一次会被读成「装失败」，等于平台接入不可用——不是终端难看的问题。
- **根因**：体检与安装结果用 `✓`/`✗` 做标记（`installer.py` 原来的 `mark = "✓" if check.ok else "✗"` 与最后一行 `"✓ " / "✗ "`），而 GBK 里没有 U+2713/U+2717。`print` 编码失败抛异常，冒到 `main()` 外，进程非 0 退出且没有任何可用输出。
- **改法**（新模块 `app/agent/listener/console_output.py`，入口 `configure_stdout_and_stderr()`，全部输出改走 `emit()`）：①流已经是 UTF-8 → 直接用 `✓`/`✗`；②否则探测能否**安全**切 UTF-8：重定向到文件/管道直接切；Windows 真控制台必须先 `SetConsoleOutputCP(65001)` 并读回确认，切不成就把代码页回滚、不换编码——否则 UTF-8 字节打进 936 控制台是乱码；③换不了就保留原编码、`errors="replace"`，符号退化成 `[OK]`/`[!!]`。**为什么按「消费者能不能按 UTF-8 解读」而不是无脑 `reconfigure`**：只改 Python 侧编码、不改控制台代码页，等于把乱码换了个来源；GBK 中文本来就写得出来，真正缺的只有 ✓/✗，所以退化只换符号、不换正文语义。`emit()` 是最后一道保险：连 `reconfigure` 都没有的自定义流也不抛编码异常。
- **覆盖范围**：`check` / `install` / `status` / `uninstall` 的全部 stdout 与 stderr（含 `--json` 的 `ensure_ascii=False` 中文输出）。`install_scripts.py` 生成的 PS1 顶部已有 `try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}`，服务端返回时带 UTF-8 BOM；`run.cmd` 有 `chcp 65001` + `PYTHONUTF8/PYTHONIOENCODING`，两个脚本正文里**没有** ✓/✗ 这类 GBK 缺字符，因此不改。已知现状（与本 bug 无关、本次不动）：PS1 用 `Set-Content -Encoding ascii` 写 `run.cmd`，其中文日志行会落成 `?`——改成 utf8 会带 BOM 破坏 cmd 解析，属显式取舍。
- **测试**：`tests/test_listener_console_output.py` 6 条：GBK 流切成 UTF-8 并写出 `✓`、已是 UTF-8 不动、Windows 控制台切代码页失败时退 `[OK]` 且 GBK 字节可读、无 `reconfigure` 的 ascii 流不抛异常、`main(["check", …])` 在 GBK stdout 下退出码 1 且输出 `✓ platform` / `✗ credentials`、`main(["uninstall", …])` 在 GBK stdout 下输出 `✓ 已卸载`。全部不依赖真控制台，Linux CI 可跑。
- **门禁（本 worktree 原文）**：`ruff check app tests` → `All checks passed!`；`PYTHONIOENCODING=gbk … installer check --cli claude --agent-id 3` → 退出码 0，五行 `✓` 全可读（`platform` / `credentials: agent 3 awu-alpha` / `cli` / `backend` / `acp: 可用（…）→ 传输走 ACP`）；`PYTHONIOENCODING=utf-8 …` 输出同上、退出码 0；`pytest tests/test_listener_updater.py tests/test_listener_distribution.py tests/test_listener.py tests/test_listener_installer.py -q` → **113 passed, 1 skipped**；`pytest -q` → **2724 passed, 1 skipped, 15 warnings in 55.29s**；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- **未覆盖**：非 GBK 的西欧代码页（cp437 等）下中文本身无处可写，`errors="replace"` 会显示 `?`——那里无法既「不抛异常」又「不乱码」，取舍是优先不崩；`.ps1` / `run.cmd` 的正文编码按上面现状不动；不改 ACP 传输、事件 kind 与 `__version__`。

### ✅ 已落地：切会话不会再把上一个 agent 的乐观回合带过来（2026-11-24）

- **为什么做**：owner 在 `/chat` 给 **awu-beta（agent 4）** 发「【链路自检】请只回复 OK」→ 服务端正常（`chat_message` 474 / wake `wake:1081` / turn `turn-aa7d058b-4021-48a4-ba10-7a827a30cdff` done / 回复 475）；切到 **awu-alpha（agent 3）** 面板后，同一个「我」气泡又出现一次（无时间戳），下面挂着「agent 思考中… 已等待 55s」永不结束。服务端事实：agent 3 既无新 user 消息也无新唤醒（最新 `wake:896`），**它根本没被唤醒**，界面上的「思考中」是假的。23:39:16 还落下一条脏事件 `agent_conversation_events` 946：`conversation_id=1`(agent 3) + `batch_id=turn-aa7d058b…`(agent 4) + `kind=cancel`。
- **根因**（三处叠起来）：①`frontend/src/pages/ChatPage.tsx` 渲染 `<DmView agentId=…/>` 没给 `key`，切会话时组件实例被复用（隔壁 `RoomView` 有 `key={active.roomId}`，DmView 漏了）；②`useAgentChat` 的 `turns` 状态不随 `agentId` 重置；③`pending` 用**当前 agent** 的服务端消息集算 `serverClientIds`，上一个 agent 的 `clientMessageId` 自然不在里面 → 气泡被当成「还没落库」重复渲染；`activeBatchId` 直接取上一个 agent 的 `turn-…`，于是 `useTurnStream(agent4 的 batch, agent3 的身份)` 永远等不到事件；中断按钮同理，把 agent 4 的 batch 以 agent 3 身份取消。后端 `POST /turns/{batch_id}/cancel` 只按 `AgentIdentityDep` 取 agent、**不校验 batch 归属**，所以脏事件能落库。
- **改法（前端两重保险）**：`ChatPage.tsx` 给 `DmView` 补 `key={`dm-${active.agentId}`}`（真正重挂载，语义与 `RoomView` 一致）；`OptimisticTurn` 增 `agentId`（**发起时**捕获，`send` 请求也用这个值，切走后再发/重试不会打到错误的 agent）；`useAgentChat` 增 `useEffect(() => setTurns([]), [agentId])`；派生逻辑抽成纯函数 `frontend/src/lib/chat-turns.ts` 的 `deriveChatTurns(turns, items, agentId)`，只认 `entry.agentId === agentId` 的回合，`activeBatchId` 也只从当前 agent 的回合/消息里取，归属不明一律 `null`（不订阅、不当中断目标）；`dm-view.tsx` 的中断再加一道 `turnRunning &&` 守卫。既 remount 又自愈——以后别的调用点漏 `key` 也不会串。
- **改法（后端兜底）**：`ConversationRepositoryPort` 增 `batch_belongs_to_agent(*, agent_id, batch_id) -> bool`（`SqlConversationRepository` 两条来源：事件落在该 agent 的会话里，或 `chat_message` 有 `(agent_id, batch_id)`）；`RequestTurnCancel` / `GetTurnCancel` 都先校验，不属该 agent → `Conflict` 409 **`turn.batch_mismatch`**（沿用 `DomainError(code, http_status)` 现有风格），**不写事件**。`GetTurnCancel` 先校验再 `get_or_create_conversation`，避免给外来 batch 建会话；listener 侧 `client.turn_state` 本就捕获异常当「未取消」，所以 409 不会打断它。
- **历史数据**：id 946 那条脏事件**不改**（事件表 append-only，改历史等于伪造审计），在这里留档说明归属。
- **测试**：新增 `frontend/src/lib/chat-turns.test.ts`（4 条，`node --test`）：切 agent 后上一轮不进 `pending` / `activeBatchId`；回到原 agent 时它自己的回合仍可用且 `sending` 不冒充 active；已落库的回合让位给服务端消息；最后一条未回复 user 消息的 batch 能接上。后端 `tests/test_turn_stream.py`：`FakeConversationRepo` 补 `batch_belongs_to_agent` + `claim_batch()` helper，新增 `test_cancel_rejects_batch_of_another_agent` / `test_cancel_rejects_unknown_batch` / `test_get_turn_cancel_rejects_batch_of_another_agent`（断言 `turn.batch_mismatch` / 409 / 无 CANCEL 事件），既有 cancel 用例先 claim 再断言。
- **门禁（本 worktree 原文）**：`npm run typecheck` 无输出（通过）；`npm run lint` → `时间出口 lint：0 处违规`、`UI 标准 lint：46 个图标按钮 / 0 处违规`；`npm run test -- --run` → **94 pass, 0 fail**；`npm run build` → `✓ built in 8.52s`；`ruff check app tests` → `All checks passed!`；`pytest -q tests/test_agent*` → **92 passed, 19 skipped**；`pytest -q` → **2620 passed, 105 skipped, 1 failed, 2 errors**，失败全在 `tests/test_token_budget_admin_db.py`，本地 Postgres 口令不匹配（`asyncpg.exceptions.InvalidPasswordError: password authentication failed for user "postgres"`，Docker Desktop 未启动），`git stash` 后同样这 3 条 → 环境问题、与本次改动无关；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- **未覆盖**：没在真机走查切会话（本机 8700 挂着真 listener，按约束不重启，前端新逻辑靠单测钉住）；不改 ACP 传输与 turn 收尾补终态（另一片在改，避免撞车）。
### ✅ 已落地：工具卡片不再停在「进行中」（首帧终态补结果 + turn 收尾兜底，2026-11-24）

- **为什么做**：2026-11-24 23:36 一轮真实 codex ACP turn（`turn-aa7d058b-…`，agent 4 awu-beta）里只有一条 `tool_call`：`{kind:"mcp", name:"mcp__ashare-arena__startup", status:"pending", call_id:"mcp_startup.ashare-arena.9e4f42a3-…"}`，之后**没有任何** `tool_call_update`/`tool_result`，`done` 之后查 `?after_sequence=338` 也没有迟到事件。前端按 `call_id` 配对（`frontend/src/lib/turn-events.ts` + `message-blocks.tsx`），这张卡就永远停在「进行中」并转圈；同时 adapter 给出的失败原因被整条吞掉。
- **根因（不是「adapter 没吐」，是我们把它吐的东西扔了）**：ACP 允许 `tool_call` **首帧就带终态**且此后不再发 `tool_call_update`——`@agentclientprotocol/codex-acp@2.11.0` 的 `McpStartupReporter.failure2` 就是这么发的（`toolCallId: "mcp_startup.<server>.<uuid>"`、`title: "mcp__<server>__startup"`、`status: "failed"`，成功不发声）；看图（`completed`）、上下文压缩、生成图片同样是单帧终态。`backend/app/agent/listener/acp/transport.py` 的 `AcpMapper._tool_call` 原来写的是 `"running" if status in ("in_progress","running") else "pending"`，`failed`/`completed` 全落成 `pending`，`content` 直接丢弃。现场那条 `status:"pending"` 的事件正是 `failed` 被映射后的样子，`call_id`/`name` 与 reporter 的字段逐字对得上。
- **三层修法**：
  ①**adapter 映射层（根因）**：`_tool_call` 新增 `_tool_status_of`（`completed`→`ok`、`failed`→`error`、`in_progress/running`→`running`、其余→`pending`），首帧终态时同一拍再发一条 `tool_result`（抽出 `AcpMapper._result_event`，与 `_tool_call_update` 终态分支共用同一套截断/`blocks` 逻辑，native id `{call_id}:{seq}` 不与 update 撞）。非终态路径一字未改。
  ②**事件层（服务端收尾兜底，主修法）**：`AppendTurnEvents._close_unfinished_tool_calls`（`backend/app/agent/application/turns.py`）在 `done`/`error` 落库前扫该 batch 的事件流，凡「最后一次 `reset` 之后建了卡、却没有配对 `tool_result`」的调用，补
  `{"call_id", "status":"error", "unreported":true, "content":"本轮结束时仍未收到这个工具调用的结果（adapter 未回传）"}`，
  `source_event_id = {run_id}:tool_result:{call_id}:turn_end`（沿用既有 `"{run_id}:{kind}:{native_id}"` 口径，同一 run 只补一次）。**必须插在终态之前**：SSE 一发出 `done`/`error` 就 `event: end` 关流（`api/routes.py`），补在后面 live 连接永远收不到。状态给 `error` 而不是 `ok`——没见过结果不能算成功。
  ③**前端兜底**：`turn-events.ts` 新增 `TurnToolCard.unreported` 与 `closeOpenToolCards`，`done`/`error` 到达时把仍 `pending`/`running` 的卡收成 `status:"error" + unreported:true`；`ToolCallCard` 对 `unreported` 显示「未回传」（muted 色，不当作工具失败报红），展开区直接给一句「本轮结束时仍未收到这个工具调用的结果」，不再转圈。迟到结果到达仍会正常覆盖（`unreported` 清回 false）。
- **契约（只加不改）**：事件 `kind` 名与既有字段一律不动，只新增 `tool_result.payload.unreported`（`bool`）；`tool_call.payload.status` 的取值范围仍是 `pending/running/ok/error`（首帧终态现在会取到 `ok`/`error`）。文档同步：`docs/agent-listener.md` §13.8 映射表加「首帧终态」一行 + 收尾兜底说明，排障表「工具卡『运行中』」改成按两层兜底描述。
- **测试**：`backend/tests/test_turn_stream.py` +3（只发 `tool_call` 的轮次收尾后补出 `unreported` 的 `tool_result` 且在 `done` 之前、重投 done 不重复补；正常 `tool_result` 路径一条都不补；`reset` 之前那次执行的卡不算数）；`backend/tests/test_acp_transport.py` +1（首帧 `failed`→`tool_call`+`tool_result(status=error)`、首帧 `completed`→`ok`，native id `…:1`）；`frontend/src/lib/turn-events.test.ts` +3（done 后仍 pending 的卡收成未回传、服务端补的终态不重复开卡、迟到结果清掉 `unreported`）。
- **门禁（本 worktree 原文）**：`ruff check app tests` → `All checks passed!`；`pytest tests/test_turn_stream.py tests/test_acp_transport.py -q` → **41 passed**；`pytest -q`（真库）→ **2726 passed, 1 skipped, 2 failed** —— 两条失败是 `test_audit_enums.py::test_subject_type_labels_cover_real_db` 与 `test_labels_inventory.py::test_event_subject_labels_cover_real_database`，原因是**共享真库里残留了别的 worktree 的测试数据**（`audit_log`/`event` 里 2026-11-24 15:23 UTC 的 `subject_type='self_check'`，来自并行分支的 `agent.self_trigger` 用例），与本片改动无关：`self_check` 在 `grep` 全仓代码里 0 处命中，本片没动任何 label/审计代码。前端 `npm run test -- --run` → **94 passed**、`typecheck` / `lint`（时间出口 0 违规、UI 标准 0 违规）/ `build`（`✓ built in 8.50s`）全过；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- **顺带修的 CI 红（同一 PR，与本片无关但挡住门禁）**：CI `backend` job 在 2026-11-24T16:03Z（东八区 00:03）红在 `tests/test_competition.py::test_update_contest_only_before_start` 与 `::test_approval_contest_join_is_pending_then_approve_charges`。根因是测试基准日期用 `date.today()`（跟随宿主时区，CI 是 UTC），而赛程相位按 `now_cn()`（东八区）判：16:00–24:00 UTC 之间两者差一天，`start_date=today+1` 变成「今天开赛」→ `contest.already_started`。改法：该文件统一走 `_today_cn()`（= `now_cn().date()`），并在 `docs/testing.md` 铁律补第 6 条。验证：`TZ=UTC pytest tests/test_competition.py -q` 改前 **2 failed, 34 passed**、改后 **36 passed**。
- **未覆盖**：`_shutdown` 里 `reader.cancel()` 仍会丢掉 prompt 结果之后才写入的帧（本轮没证据表明命中，属次要风险，根因是上表那条单帧终态）；CLI 传输的 `tool_call` source id 是 `{run}:tool_call{seq}`，取不到 run 前缀时兜底事件落到 `{batch_id}:tool_result:…:turn_end` 命名空间；tool_result 的 source id 仍是 `{run}:tool_result:{call_id}:result`（同一 call 的重复结果本来就被 source_event_id 去重，只留第一条）。

### ✅ 已落地：本地快速开始与跨平台启动器（item 196 片 1，2026-11-25）

- **为什么做**：README / `CONTRIBUTING.md` / `CLAUDE.md` 的本地启动口径与代码脱节，且首次部署链条**漏了两步会静默失败的前置**——照文档跑 `bootstrap_history` 只会拿到 0 条，不报错。owner 本轮拍板不做纯 Docker 全栈，只把「本地跑起来」这一层写对、写全。
- **根因（两处）**：①`bootstrap_history` 的股票池来自 `securities` 表，表空时 universe 为空，`collect_daily_kline` 直接返回 gap（`backend/app/marketdata/application/collect_daily_kline.py:148-151`）；而 `securities` 只能由 `python -m scripts.sync_marketdata --what float-shares` 写入（`float-shares` 是历史任务名，`securities` 是规范别名，见 `sync_runner.py` 的 `DAILY_TABLE_WHAT`）。交易日历又来自 `index_kline`（`backend/app/shared/infra/calendar.py:3`），指数日线没采就没有交易日。②Redis 在文档里被写成「后端启动会连」，实际 `grep -rn redis backend --include=*.py` 只命中 `backend/app/core/config.py`，缓存是 `backend/app/shared/infra/cache.py` 的进程内 TTLCache。
- **改法**：README「快速开始」重写成两条主路径（Windows+WSL / Windows+Docker 中间件）＋链到新文档，整节 44 行；`docs/data-bootstrap.md` §3 从「三步」改成五步并写清顺序为什么不能换、§6 里 `securities` 从「❌ 无采集入口」改为 `--what float-shares`；新增 `docs/deploy-local.md`（五平台矩阵 + 可复制命令 + 验证门 + 坑表 + 未验证清单），进 `docs/README.md` 的任务路由与领域索引；`start-dev.ps1` 的中间件检查改成从 `backend/.env` 的 `DATABASE_URL` / `REDIS_URL` 解析 host/port（解析不到才退回 5432/6379），新增 `-SkipMiddlewareCheck`，Redis 不可达从 `exit 1` 降为 warning，缺 `.venv` 的报错写清怎么建且明说不会退回系统 python；新增 `start-dev.sh`（macOS/Linux，后端前台 + 前端后台 + 退出收尾）；`CONTRIBUTING.md` 与 `CLAUDE.md` §5 同步口径。
- **验证**：`python ../scripts/check_docs.py` → `0 error(s), 0 warning(s)`；`bash -n start-dev.sh` 通过（shellcheck 本机未装）；`start-dev.sh --help` / 未知参数退出码 0 / 2，`.env` 解析与端口探测函数用抽取出的真函数手测（CRLF、带引号、缺键回退、无端口 URL）；`powershell -File start-dev.ps1` 三个分支实跑——PG 可达 + Redis 不可达 → Redis 只 WARNING、继续跑迁移；PG 不可达 → 退出 1；`-SkipMiddlewareCheck` → 打印跳过；删掉 `.venv` → 可读报错。（测试用的临时 `.env` 与 venv junction 已删。）
- **未覆盖**：macOS / Linux 端到端、Windows 原生 PG16、Windows+Docker 中间件从零走通都**没实测**，`docs/deploy-local.md` §2 与 §7 逐条标了「未验证」；`start-dev.sh` 只做了静态验证。

### ✅ 已落地：剥掉 CLI 自带公告（`> **Warning:**` auto mode 计费提示不再进对话正文，2026-11-25）

- **根因**：Claude Code 会把「auto mode 计费变更」公告写进 assistant 文本流，`claude-agent-acp` 原样转成 `agent_message_chunk`，listener 的 `on_text` 直接 `writer.delta`，`text` 事件与 `done.text` 都带上它，前端当 agent 正文渲染。真库证据：`agent_conversation_events` 的 `turn-2c6b21f3-6b2f-4512-b3f7-b6719c1cd7b4` sequence 504（`kind=text` 整段公告）与同 batch sequence 722（`done.text` 以公告开头），`turn-824f2952-fa8c-4cfe-9ba3-4ebd72e7dfbb` sequence 489/493（公告在正文之后到达）。公告不是我们发起的：本机请求走 `127.0.0.1:18789` 代理，所以提示说本 session 不适用。
- **收口层**：新增 `backend/app/agent/listener/banner.py` 的 `CliBannerFilter`（流式状态机）；**listener 两条传输各一个入口、共用一套判定**——ACP 在 `AcpMapper.map_update`（`agent_message_chunk` → 事件之前），CLI 在 `StreamParser.feed`（`_clean_deltas`，所有 delta 的唯一出口）。不放服务端 `turns.py`：那是事后清洗，`text` 事件的 payload（用户实时看到的）与库里原文仍带公告；两条传输本来各有唯一入口，不算同一路径削两刀。每轮一个实例，跨 chunk 保留状态（partial 模式会把公告拆成多个 delta）。
- **判定（保守）**：`_WARNING_START_RE = re.compile(r"(?i)[ \t]*(?:>[ \t]*)?(?:\*\*)?warning:(?:\*\*)?")` 命中段首 **且** 段落 lower 里含 `("claude code", "auto mode")` 之一才整段丢弃。按段落缓冲、到空行再判；判定不命中原样交还，不丢字节；1200 字符内没出现公告特征就放行，不卡流式。`daemon.py` 的 stdout 兜底（`parseable_output`）也过 `strip_cli_banners`，CLI 只吐公告时不会把公告当正文物化。
- **留痕**：剥掉时产出一条 `progress`（`已忽略 CLI 公告：Warning: …`，单行、截断 120 字符）走 `TurnWriter.progress` 落库，日志另有一条 `已忽略 CLI 自带公告`。收尾 `parser.flush()` / `mapper.flush()` 把还压着的候选段落倒出来，避免最后一段正文被吞。
- **测试**：新增 `backend/tests/test_listener_cli_banner.py` 17 条——带公告留正文、公告在正文后、整段只有公告（正文为空不报错）、公告跨 chunk 拆分（含 `

` 被拆到两个 delta、关键字被截断后同 chunk 还有正文）、正常文本一字不动、无公告特征的 `Warning:` 不动、`is_cli_banner_paragraph` / `banner_notice` 单行、四种段首变体、ACP 假 chunk（`agent_message_chunk`）、CLI stream-json delta、stdout 兜底。
- **文档**：`docs/agent-listener.md` 新增 §13.9（收口层选择与判定口径）＋ §13.8 排障表加一行「回复里夹着 `> **Warning:**`」。
- **未覆盖**：历史库里已落库的旧事件不追溯清洗（只影响新产生的轮次）；判定是段落级的——若公告与正文挤在**同一段**（中间没有空行），整段会被当成公告丢弃（实测公告总是独立段落，且比「吃掉真回复」的代价小，刻意如此）。

### ✅ 已落地：codex 同名 MCP 改名避让 + adapter 内部步骤中性化（2026-11-25）

- **根因（本机实证）**：codex **不允许配置里出现两个同名 MCP**。用户 `~/.codex/config.toml` 里已有 `[mcp_servers.ashare-arena]`（本机实测声明了 `ashare-arena`、`ashare-arena-awu-beta`、`bili`、`node_repl`），`session/new` 传来的那份就被 codex 整轮丢掉，只回一句 `[codex-acp] MCP server ashare-arena was not started, because the Codex config already defines an MCP server with this name.`；agent 这一轮**没有任何交易/行情工具**，对话里还多一张红色失败卡（`mcp_startup.ashare-arena.<uuid>` 首帧 `failed` 被映射成 `tool_result.status=error`）。
- **改法 1（改名避让，`backend/app/agent/listener/acp/codex_mcp.py`）**：`run_acp_streaming` 在 `session/new` **之前**调 `avoid_mcp_name_conflict(servers, cli=cli)`——读 `CODEX_HOME` 或 `~/.codex/config.toml` 已声明的名字（`tomllib`），撞名就把我们的 server 改成 `<name>-agent`（`ashare-arena-agent`）照传，`headers`（Bearer apikey + `X-Arena-Session`）跟着走；新名字也已存在时退化为「本轮不挂 MCP」。两种情况各发一行 `progress`：`检测到 codex 自带同名 MCP ashare-arena，本轮改用 ashare-arena-agent 以带上本 agent 的凭据` / `检测到 codex 自带同名 MCP（ashare-arena、ashare-arena-agent），本轮不挂竞技场工具`。只 codex、只改本轮传的这份，不动用户配置。读配置全程容错：文件不存在 / TOML 语法错 / 没有 `tomllib` 一律按「无冲突」原样返回——判不准只会漏改名（回到今天之前的现状），不会误改。
- **改法 2（内部步骤中性化，`transport.py`）**：`AcpMapper._tool_call` / `_tool_call_update` 把 `call_id` / 名字以 `mcp_startup` 开头的调用交给 `_internal_step_events`：**不建工具卡**，只发一条 `progress`（失败 `MCP 启动未完成（adapter 内部步骤，已忽略）：<标题>：<原因>`、成功 `MCP 已连接：…`，单行、截断 160 字符，同一 `call_id` 只发一次）。不产 `tool_result` 的理由是硬约束：它的 `status` 只有 `ok`/`error`，第三态前端 `ToolCallStatus`（`pending|running|ok|error`）认不出来，卡会一直停在「运行中」。**真正的工具失败不受影响**，仍是 `tool_result.status=error` 的红卡（既有用例 `test_mapper_maps_tool_call_and_result` 守住）。
- **测试**：新增 `backend/tests/test_acp_codex_mcp.py` 8 条（撞名→改名且 headers 不丢；无冲突→原样；新名也撞→不挂 + 文案；文件缺失 / TOML 非法 / 无 `tomllib`→按无冲突且不抛；claude 不改名；`CODEX_HOME` / 显式 `home` 路径；两条接线用例用假 adapter 落盘 `session/new` 收到的 `mcpServers`，断言改名发生在起会话之前）；`test_acp_transport.py` 把原「`mcp_startup` 首帧 `failed` → 红卡」用例换成 `test_mapper_neutralizes_adapter_internal_mcp_startup`（progress 中性 + 同 call_id 不重复）。
- **门禁（本 worktree 原文）**：`ruff check app tests` → `All checks passed!`；`pytest -q`（真库，`DATABASE_URL` 取自主 checkout `.env`）→ **2757 passed, 1 skipped, 15 warnings in 56.90s**；`python scripts/check_docs.py` → `0 error(s), 0 warning(s)`。
- **文档**：`docs/agent-listener.md` 新增 §13.10（改名规则 + progress 文案 + 内部步骤为何不建卡），§13.8 排障表加一行「每轮一句 `[codex-acp] MCP server … was not started`」。
- **未覆盖**：没在本机真 codex adapter 上端到端跑一轮（按约束不重启 8700；接线已由假 adapter 用例钉住）；`ashare-arena-agent` 是所有 agent 共用名，同机多 listener 并发也不冲突（各会话各传自己的那份），但若用户配置里已有该名则退化为「不挂 MCP」。

### ✅ 已落地：打板排队撮合 + 贴板成交概率（涨停贴板按队列推进，item 209，2026-11-25）

- 为什么做：贴板（涨停买 / 跌停卖）原来只有两条极端路径——五档空时 `book.empty_asks` 永不成交，五档有零星卖量全贴涨停价时又按涨停价硬撮（假成交、过度乐观）。打板策略在这个平台里要么买不进、要么成交得像有无限流动性；跌停时同样跑不掉。owner 明确否决「写进产品声明说我们不模拟排队」，要求真做队列，并补一层成交概率。
- 队列口径（唯一事实源：`backend/app/trading/domain/matching.py` 的 `plan_seal_queue`，文档 `docs/trading-engine.md` §5.1）：首次贴板 `queue_ahead = 涨停价那一档封单量`（我们排最后）；之后每轮 `V = 累计成交量_now − 累计成交量_prev` 先补撤单让位（`MATCH_LIMIT_UP_LET_RATIO`，默认 0）、再消耗队列，排到队首且本轮还有余量才以板价成交；开板立刻清状态回普通五档，拿不到封单量不入队（保持 `book.limit_up` 不成交）。队列状态随订单落 `oms_order.queue_ahead / queued_at / queue_ref_volume / queue_ref_seal`（迁移 `20261232_limitqueue01`，挂在 `20261231_acpreuse01` 之后，只加列），与成交同事务提交。
- 成交概率（`backend/app/trading/domain/fill_probability.py`，文档 §5.2）：队首可成交那一轮再抽一次骰子，骰子 = `sha256(order_id | 快照时间)`，同一订单同一快照重放结果一致；特征为 `seal_ratio`（`seal_snapshot` → 次选 `zt_pool`）、已封板时长、开板次数、当日封单量分位（`quote_book.bid1_vol`）、距收盘分钟数，映射成 0~1 概率后夹逼到 `[0.02, 0.9]`。挡下时队列位置保持 0、本轮成交量作废，下一轮重抽。`MATCH_FILL_PROBABILITY_ENABLED=false` 退回纯确定性队列；`seal_ratio` 拿不到 → 不给概率、按确定性队列走。
- 概率档位的来源（**不是拍脑袋公式**）：`backend/scripts/calibrate_fill_probability.py` 用最近 5 天 77 只贴板票、模拟 100 股、`let_ratio=0` 的**结构可成交率**分档——封单量/流通股本 ≤1%（19 票）42%、1%~3%（30 票）7%、3%~8%（18 票）0%、>8%（10 票）0%，方向单调符合「封单越厚越难成交」。先验据此取 0.35 / 0.08 / 0.03 / 0.02，低于结构上限（结构上限只回答「有没有机会」，不回答「机会来了能不能抢到」）。样本量小、只覆盖采集范围，调档必须重跑脚本并更新样本量。
- 采集范围补洞：`main.py` 的 `CompositeSnapshotScope` 新增 `order` 源（`oms_order.status in (submitted, partial)` 的代码，优先级排在持仓之后、观察之前）。之前挂了个不在观察池/持仓里的板，封单量根本没采到，队列无从推进——这是「采不到所以永远排不到」的死角，本片堵上。
- 接口与语义：贴板不再一律 `book.limit_up`——在队列中记 `book.limit_up_queued` / `book.limit_down_queued`，`summary.queue_progress` 带 `queue_ahead`、本轮推进量、封单量、`fill_probability`、`fill_gated`；`book.limit_up` / `book.limit_down` 保留给「贴板但无法入队」。
- 回测（只读，`backend/scripts/backtest_limit_queue.py`）：最近 2 天 30 只贴板票、模拟 100 股，`let_ratio=0/0.5/1.0` 三档成交率都是 4/30（13%），成交中位耗时 24 / 19 / 19 分钟——只有小封单票能排到（002242、603040、603324、605488），大封单（6071 万股、1.09 亿股）三档都不成交；`let_ratio` 只影响剩余队列与耗时，样本内没改变成交票数。局限：30 秒快照、只覆盖采集范围、封单补单不可见。
- 边界：未改 `market_adapter.py` 的 `book()`、未改 `marketdata/infrastructure/container.py`（另一 worktree 在做五档数据源插件化）；只给 `market_adapter.quote()/quotes()` 各加 `volume=quote.volume`（队列需要当日累计成交量）。
- 验证：`pytest -q` **2783 passed, 105 skipped**；仅剩 `tests/test_token_budget_admin_db.py` 的 1 failed + 2 errors，原因是本机 PG 用户 `postgres` 没有密码（`password authentication failed for user "postgres"`），与本片无关。新增 `backend/tests/test_trading_queue_matching.py` 20 例（入队/推进/让位/队首成交/开板/跌停对称/数据缺失）、`backend/tests/test_fill_probability.py` 12 例（分档单调、夹逼、稳定哈希可复现、概率 0/1、挡下后位置不丢）、`test_trading_order_flow.py` 新增 6 例（队列状态落库、排到后成交、无累计量不推进、关闸回旧口径、概率挡下、概率关闸）；`ruff check app tests` 全绿；`scripts/check_docs.py` 0 error 0 warning；`alembic heads` 单头 `20261232_limitqueue01`。
- 未做 / 已知局限：`seal_snapshot` 只有 10:00 / 11:00 / 14:30 / 15:00 四个时点，10:00 前没有当日封单强度 → 那段时间等价于确定性队列；概率档位样本只有 77 票，只保证方向；队列推进精度到 30 秒快照，不是逐笔队列。

### ✅ 已落地：事件存储三类语义 conformance 断言（S5，2026-11-25）

- 为什么做：`EventStorePort` 将来要换库/换队列，但现在「持久化、只消费一次、状态机」这些承诺只散落在 `SqlEventStore` 的实现细节和若干 FakeStore 用例里，没有一份换实现可直接跑的验收标准。S5 不拆 port，只把语义钉住（`docs/plan/core-assets-plan.md` §5.1）。
- 新增 `backend/tests/test_event_store_conformance.py`：三类语义各一个 `Test*` 类、各取独立命名空间，一组红不影响另两组定位。断言只走 `EventStorePort` 公开方法，不 import 实现内部。①事件日志——提交后换会话读得到、按追加序回放（`as_of` 故意乱序，验证按 id）、同 `dedupe_key` 返回首条 `created=False` 且不覆盖；②唤醒队列——`(event_id, agent_id)` 重复入队返回 `False`、一条唤醒只能被认领一次、失败回队复用同一行且 `attempts` 累计；③运行账——`open_run/close_run` 状态与 `ended_at` 事后可查、终态不回 running、失败原因可查。
- 换实现接口：`STORE_IMPLEMENTATIONS` 注册 harness（`open()` 返回 `EventStorePort`、`cleanup()` 清本次写入），三类断言原样复用；真库不可用时整组 `skip`，不会因环境缺失整文件红。
- **发现两条真缺口**（只加测试、不改生产代码，均标 `@pytest.mark.xfail(strict=True)`）：①`SqlEventStore.close_run` 无条件覆盖 `state`，已 `ok` 的 run 被 `close_run(state="running")` 会真的回到 running 并重置 `ended_at`；②`FailWake.execute(reason=...)` 收了 reason 却没用，`run_record`/`wake_queue` 都没有该列，失败原因直接丢（`FailWake` 当前无生产调用点，属休眠破口）。复现：`.venv/Scripts/python.exe -m pytest tests/test_event_store_conformance.py -q --runxfail -k "terminal or failure_reason"` → 分别 `assert 'running' == 'ok'`、`assert None == 'CLI 退出码 3：上游 429'`。修好实现时 strict xfail 会以 XPASS 报红，提醒摘标记。
- 安全边界：`backend/app/**` 一行未改（`run.py` watchfiles 监看，盘中重启会打断采集），未碰 `marketdata/**`、`trading/**`、`agent/listener/**`；测试写入用随机 `agent_id`（远离真实区间）与 `conf-<token>` trace 前缀，结束按这两者自清，所有 `claim_wakes` 都带 `agent_id`，不会认领共享真库里真实 agent 的唤醒。
- 文档：`docs/architecture.md` 新增 §4.6、`docs/agent-wake-flow.md` 新增 §1.8（都标注「由 `test_event_store_conformance.py` 固化」），S5 行标注已落地。
- 验证（本 worktree 原文）：`pytest tests/test_event_store_conformance.py -q` → **8 passed, 2 xfailed in 1.73s**；`ruff check app tests` → `All checks passed!`；`python ../scripts/check_docs.py` → `0 error(s), 0 warning(s)`；全量 `pytest tests -q` → **2906 passed, 2 skipped, 2 xfailed, 15 warnings in 71.75s**（本轮 `test_token_budget_admin_db.py` 未复现既知的 PG 密码认证失败）。
- 未覆盖：两条缺口未修（本片只固化契约）；conformance 目前只有 `SqlEventStore` 一个实现；未做 multirun 级并发隔离（同一文件并发跑两次靠各自随机命名空间，互不踩，但不会替对方清理）。

### ✅ 已落地：S2 listener 传输边界——CLI/ACP 收进 `AgentTransport`，为长连接机器人留位（2026-11-25）

- 为什么做：一轮活怎么送到 agent（CLI 每轮一进程 / ACP 常驻 adapter）原来分派在 `daemon.py` 的 `if use_acp or transport_error` 里，auto 探测、降级、显式 acp 失败三套语义和运行分支缠在一起。两条真实传输已稳定，符合「两个实现才抽」的判据；后续接长连接机器人时不该再往 daemon 里加第三条 `elif`（`docs/plan/core-assets-plan.md` §5.1 S2）。
- 边界（新增 `backend/app/agent/listener/transport.py`）：`TurnRequest`（prompt/command/cwd/env/timeout/token_limit/session/resume/mcp_servers/turn_id）→ `AgentTransport.run(request, sink, cancel_check=...) -> RunResult`；事件为 `TurnEvent(kind, payload, seq, ts, turn_id)`，kind 只用 `text/thinking/thinking_delta/tool_call/tool_result/usage/token_usage/progress/block`，**终态仍由 daemon 依据 `RunResult` 落唯一一条 `done`/`error`**。`TurnEmitter` 统一分配递增 seq 并拒绝未知 kind。
- 三个实现：`CliTransport`（包 `run_cli_streaming`，`delta` + 递增 id）、`AcpTransport`（包 `run_acp_streaming`，`text` + 原生 id）、`FailedTransport`（显式 ACP 不可用/配置非法的一轮，返回 127 错误且不发事件）；测试内 `FakeRobotTransport` 只实现 Protocol、不接网络。outbox 的落盘/补发仍由 `TurnWriter` 负责（item 208），传输层只交付事件。
- 工厂与等价性：`select_transport()` 搬走原 `daemon.py:842-870` 的探测/降级（`auto` 探测不到 → Cli + `fallback_reason` 进 progress；显式 `acp` 不可用 → `FailedTransport` + 该轮 error；运行期 `crash/auth/protocol` 只有 auto+ACP 才 `fallback_after_failure()` 降回 CLI）。daemon 只持有 `active: AgentTransport` 与 `selection`，不再有 runner/ACP 的具体分派；工厂由 daemon 以模块全局名注入 `run_cli_streaming`/`run_acp_streaming`/`detect_adapter`，既有测试的 monkeypatch 点保持有效，断言零改动。
- 验证：新增 `backend/tests/test_transport_conformance.py` 13 条——CLI/ACP/假 robot 跑同一组断言（kind 合法、`seq` 连续、`turn_id` 一致、无 done/error 重复终态、`tool_call`/`tool_result` 按 `call_id` 配对、用量归一化为 `TokenUsage`），另含工厂/降级/显式 ACP 失败归因；`pytest tests/test_acp_transport.py tests/test_listener_*.py tests/test_acp_*.py -q` → **237 passed, 1 skipped**；`ruff check app tests` → All checks passed；`scripts/check_docs.py` → 0 error 0 warning。
- 未做：真机长连接机器人实现（本片只留 Protocol 与假实现）；每 agent 独立的 transport 配置（当前仍是 listener 级 `auto|cli|acp`）。

### ✅ 已落地：两融历史行单位归一成「元」（item 155，2026-11-24）

- 问题：`margin_trade_daily`（原名 `margin_north_daily`）的金额契约是**元**，但 2026-11-19 的旧 importer（`backend/scripts/import_from_longtou.py`，已删除）把源库的「亿元」原样写进 11-06 ~ 11-18 的历史行（`margin_balance=21898.41`，新行是 `2179796372612.00`，差 1e8）。读侧只有 `latest_margin()`（取最新一行），页面看不出问题；历史对比 / 回测会直接差 1e8 倍。
- 真库核实（只读盘点）：两融表共 11 行——9 行是 2026-11-19 15:45:42Z 的 bootstrap 行，其中 **8 行三列有值（亿元）**，**11-09 三列全 NULL**（源库缺数），另 2 行（11-20 / 11-23）本来就是元。所以实际换算 8 行，11-09 没有值可换、保持 NULL，不造数。
- 修数据：新增一次性脚本 `backend/scripts/fix_margin_history_units.py`（默认 dry-run，`--apply` 才写；自动识别 148 改名前后两张表名；把每行分成「待换算 / 已合口径 / 可疑」；换算后重读复核，幂等）。已对真库执行 `--apply`：8 行 ×1e8 → `updated 8 rows` / `verify: 剩余待换算 0 行`；再跑 dry-run 是 `nothing to convert`。**没有塞进 alembic 迁移**：数据订正不是 schema 变更，迁移会在已经修过的库上重放、再乘一次。
- 修产生脏数据的路径：旧 importer 已从仓库删除（`git ls-files` 无此文件），现生产者 `EastmoneyAdapter.get_margin_trades` 本来就写元；新增两道守卫挡住「以后再有人塞亿元」——①`SyncMarginTrade.execute` 落库前判量级，不像元就返回 `missing` 并带具体数值与阈值，不写库；②`SqlSyncRepository.upsert_margin_trade` 是所有两融写入的收口点，量级不对直接 `ValueError` 拒写（走仓储的一次性 importer 也拦得住）。
- 判据：`margin_amounts_look_yuan()`（`backend/app/marketdata/domain/models.py`）+ `MARGIN_YUAN_FLOOR=1e9`（10 亿元）。元口径单日两融余额是万亿量级（≈2e12），亿元口径只有万量级（≈2e4），中间没有灰区；三列全 NULL 视为「没有值」而非「单位错」。
- 测试：新增 `backend/tests/test_margin_units.py` 9 条——量级判据（元 / 亿元 / 混列 / 全 NULL / 阈值位置）、`SyncMarginTrade` 遇亿元返回 gap 且零写入、元行正常写入、仓储收口拒写、`plan_margin_fix` 只换亿元且换算后幂等、可疑值（0 / 超 100 万亿）不动只报、真库整表断言「不存在亿元行」（连不上库 skip）。全量 `pytest -q` → **2357 passed, 1 skipped**（基线 2348 + 9 条新增，0 failed）。
- 文档：`docs/data-model.md` §margin_trade_daily 的「存量口径提醒」改成「已归一（8 行换算 + 11-09 全 NULL 保留）+ 判据 + 三处守卫 + 历史对比直接用」。
- 门禁：`pytest -q` **2357 passed, 1 skipped**；`ruff check app tests` → **All checks passed**；`scripts/check_docs.py` → **0 error(s), 0 warning(s)**；无迁移，`alembic heads` 仍是单头 `20261224_sector_flow_recon`。
- CI 收尾（2026-11-25）：真库整表断言用例挂 `@pytest.mark.env_data`。CI 是 `alembic upgrade head` 后的空库，`margin_trade_daily` 一行没有，原先「表里必须有行」的断言在空库下必红（PR #56 backend job：`tests/test_margin_units.py:189: AssertionError: margin_trade_daily 没有行，无法验证口径`）。标记后由 `tests/conftest.py` 的 `pytest_collection_modifyitems` 在 `ARENA_TEST_ALLOW_EMPTY_DB=1` 且 `securities` / `kline_daily` 无行时带原因 skip；本机默认模式照跑（9 passed，不许因标记跳过），空库模式 8 passed / 1 skipped（`-rs` 显示 conftest 的 skip 原因）。纯函数与构造数据用例不挂标记。
- 剩余风险：①dev 库的 `alembic_version` 已是 `20261224_sector_flow_recon`（声称 head），但实际没有 `margin_trade_daily`、仍是 `margin_north_daily` 且北向三列未删——item 148 的重命名迁移在这台库上没有真正生效（环境漂移；按任务要求未对真库执行 upgrade，脚本与真库测试对两种表名都兼容，修后的行在 RENAME 后会原样带过去）；②11-09 那一行仍是全 NULL（源库缺数，不是单位问题），历史序列会缺一天；③守卫是数量级判断，若哪天全市场两融余额真的跌破 10 亿元会误拒（A 股不可能，届时调 `MARGIN_YUAN_FLOOR`）；④脚本按 `[1e9, 1e14]` 圈定「像元」的区间，恰好落在这个区间外的脏值只报不改。


### 2026-11-25 · 管理后台 Agent 运行详情、记忆阅读与成本分项

- 运行账支持点击或键盘打开详情，展示会话、状态、授权、起止时间、耗时、失败原因、心跳和单次 Token 分项。
- 记忆页按立场、议程、判断和计划分区显示摘要；点击阅读完整 Markdown、证据和计划条件。
- 成本接口按北京时间运行开始日汇总实测输入、输出、缓存读写；页面展示今日与逐日明细和缓存命中率。未计量运行不参与分项及命中率，无明细显示占位。
- 验证：后端成本与运行接口真库测试 5 项、前端测试 168 项通过；ruff、前端 lint、typecheck 与 build 通过；本地页面核对运行详情、记忆与成本视图。


### 2026-11-26 · 后台 Agent 在线状态改用 listener 心跳

- 根因：后台 Agent 列表和总览将最近唤醒时间当作在线状态；空闲但持续发送心跳的 listener 会被误报离线。检查 dev 库时，awu-alpha / awu-beta 的心跳均在 90 秒 TTL 内。
- 修正：Agent 聚合优先按 `bridge_channel.last_seen_at` 的 90 秒 TTL 判在线，只有没有 listener 通道记录的旧 agent 才回退到唤醒时间；响应追加最近 listener 心跳时间。
- 验证：新增三条在线判定测试（新鲜、超时、无心跳回退），后端测试与 ruff 通过；直接读取后台 Agent 列表接口确认两只测试 agent 均返回 online。


### 2026-11-26 · 事件订阅清单改为响应式摘要卡片

- 订阅页从多列挤压表格改成响应式 Agent 卡片，事件优先显示中文名并保留代码，过长订阅折叠为数量提示；优先级固定单行。
- 预算字段翻译成人话并格式化静默时段、合并窗口和 Token 上限；条件摘要限宽显示，点击卡片仍可查看完整详情。
- 验证：本地 933px 页面核对；前端 typecheck、lint、168 项测试与生产构建通过。


### 2026-11-26 · 后台 Agent 详情改为独立页面

- Agent 列表行导航到 `/admin/agents/{id}`，保留原有概览、风控、凭据、运行账、成本、Prompt、记忆、审计标签与操作；标签状态写入查询参数，链接可直达。
- 运行账关联 `wake_queue` 与原事件，预览显示事件中文类型和完整日期时间；列表、审计、凭据与 Prompt 时间统一补日期。
- 验证：后台页面实际点开 awu-beta 并检查运行账；前端 typecheck/lint/build 与后端关联类型用例通过。


### 2026-11-26 · 顶栏搜索与自选表格交互

- 全局搜索收起为图标，点击展开，选择结果后收起；顶栏指数带移除可见日期。
- 加自选输入支持代码、名称和拼音模糊搜索，选择建议只填代码，不自动提交。
- 自选表新增加入时间（复用 `watch_item.created_at`）；数据列支持升序 → 降序 → 取消排序，备注悬停显示全文。
- 显示列菜单支持列勾选与拖动排序；表头边缘可拖动调宽，表格本体可横向拖动。列显示、顺序、宽度和排序保存在浏览器本地，刷新后保留。
- 验证：本地检查全局搜索、`pfyh` 联想、排序循环、列配置持久化和列宽拖动；前端 typecheck、lint、168 项测试、生产构建与文档检查通过。


### 2026-11-26 · 聊天交易决策 JSON 卡片

- 交易角色的方向/仓位/理由/止损 JSON 输出可识别为阅读卡片，证据与扩展字段完整保留，提供原文展开和复制；仓位不做单位推断。
- 单聊、群聊、流式正文复用同一组件，完整格式才识别，普通文本/错误或截断 JSON 走原 Markdown。气泡补宽度约束，长字段自动换行。
- 验证：浏览器确认 awu-alpha 10:35 消息已转卡；前端 172 项测试、typecheck、lint、build 通过。

### 2026-11-27 · 日历条目完整详情（spec 282）

- 所有日历条目支持点击、Enter / 空格打开详情，紧凑唤醒和短标题同样可达，保留全文与更多条目入口。
- 日历投影补齐日记正文/依据、事项关联结果、唤醒结果/来源/事件名/摘要、完整计划论点及五段式内容；计划原因复用现有状态审计批量读取，缺原因时保留失效条件。
- 计划到期仍按显式 expiry 自然日展示，不改交易日语义或计划状态机，不新增计划删除。


### 2026-11-28 · 将交易硬限制配置迁到股票账户

- Agent 编辑只保留名字和角色，Agent 概览不再显示其 mandate 数字；自动执行和平台唤醒每日额度仍属于 agent。
- 账户详情增加单票/总仓/日亏/每日笔数及允许打法配置；新增 owner-only `PATCH /my/accounts/{id}/rules`，保存账户执行规则并记录 before/after 审计。
- 语义：四档 mandate 是下单硬限制；账户打法白名单非空时下单硬校验，空白名单表示不限。角色 mandate / allowed_playbooks 仅作为开户模板或 agent 决策提示，不替代账户规则。
- 验证：账户规则测试 17 项、后端 ruff、前端 typecheck/lint/build、文档检查通过。当前 dev 用户认证接口返回 HTTP 500，因此无法在浏览器进入账户页做视觉验收。

### 2026-11-28 · 补齐账户板块买入权限编辑

- 账户执行边界卡增加主板、创业板、科创板、北交所多选，读取账户已有 `allowed_boards`；保存显式空数组表示禁止所有板块买入，卖出仍允许，不修改账户默认权限。
- 用户账户规则 PATCH 补 `allowed_boards`，复用后端已有板块归一与买入门禁；未传字段不动，保存结果和审计包含实际权限。
- 验证：新增全板块/全部取消两种更新测试，账户规则写路径与买入门禁共 29 项通过，ruff、前端类型检查/构建/lint 通过。浏览器仍被用户认证 HTTP 500 阻挡，无法完成页面实测。

### 2026-11-28 · 股票账户配置 MCP 与技能包

- 账户所有者通过 Streamable HTTP `/mcp/account` 和用户 JWT 查询、局部更新自己的个人账户规则。Agent 的账户查询仍通过绑定关系读取交易规则。比赛户由赛制管理。
- 角色与打法工具、安装指引和分发技能区分开户模板、主打法和逐账户买入规则。技能包新增账户配置调用示例，并恢复风控参考中的账户 mandate 字段表。

### 2026-11-29 · 用户、Agent、主体与资金账户 UUID 切换

- 20261250_identity_uuid 迁移身份与资金账户主键和引用。资金账户按原创建次序选择，委托、成交和事件游标沿用整数。admin 支持按 UUID 检索历史审计。
- Listener 1.0 以服务端 agent UUID 命名工作目录与任务，单 key / 多 key 的归属一致。清理测试副本的旧 listener 会话、原始 CLI 正文与孤儿测试业务数据。
- [实施与回滚方案](plan/identity-uuid-cutover.md)包含停写、行情保护与端到端验收范围。

### 2026-12-03 · 指数分时跨日分隔与盘中日 K

- 5 日分时在交易日边界增加上下对齐的竖虚线，日期逐日显示，均价按日重置。
- 全历史指数日线保留本地历史，盘中通过现有行情端口叠加当天一根，缺失时保留历史并返回 gap；日线标识是否收盘，页面定时刷新。
- K 线最新窗口跟随新增日期，历史浏览保持原区间。增加跨日分组、窗口跟随及盘中合并/去重/缺口/休市回归测试；浏览器实测上证日线包含 2026-12-03，共 8777 根，5 日图显示 4 条分隔线。

### 2026-12-03 · 两行持仓表与个股收益指标

- 持仓采用统一可排序、可选列的表格，股票名/市值、金额/盈亏率、持仓/可用、成本/现价按上下两行显示，补充个股当日盈亏、仓位、现有止盈止损、证券代码、持股天数与回本涨幅。
- 当日盈亏基于昨收库存、完整当日买卖和费用计算；持股天数跟随本轮建仓，历史记录不足时留空。新增仓储按账户和当前代码读取完整成交历史，不使用成交列表的分页上限。
- 单测覆盖当日买入、隔夜持仓、加仓/部分卖出、清仓重入、历史与行情缺口；API 测试校验比例/金额序列化及作用域。浏览器在 826px 宽度核对上下两行、全部指标、T+1 禁售和横向滚动。
- 表格最后一列为买入时间，来自本轮首次买入成交的 `opened_at`，显示 `YY-MM-DD HH:mm`；加仓保留首笔时间，清仓重入后重新计时。

### 2026-12-03 · 统一个股与指数盘中 K 线更新

- 个股全历史补上当天 K 线并恢复盘中 30 秒刷新；与指数共用历史合并函数和 `KlineChart` 未收盘提示，周/月/年聚合保留当天的状态与时点。
- 复权口径通过重叠日校验，历史与当天基准不一致时返回 gap；完整历史保留不被最近两根的回源覆盖。
- 增加个股/指数合并一致性、当日替换去重、复权差异、行情缺失、盘前/收盘/休市及聚合状态回归测试。浏览器验证方正科技日 K 与周 K 包含 2026-12-03，上证指数日 K 保持正常。


### 2026-12-03 · QA 数据恢复与表格对齐

- 全站表格正文统一右对齐，表头保留居中，两行持仓指标同步。
- 修复半开探针被内部限速拦截后不归还、导致持续短路的问题。冷却日志按源每分钟汇总，保留抑制次数与实际错误/恢复日志；东财 HTTP 200 的非零 rc 空响应明确返回来源拒绝缺口。
- 指数快照当日半截日线继续叠加实时价，缺失开高低只回退到同日 `index_kline`；拒绝将前日宽限缓存标成实时，并保持涨跌额按前收计算。
- 迁移 20261266 新增每日成分快照和独立本地板块历史；同日成分与个股日线补算、完整性校验、默认只预览的 CLI，以及详情曲线来源标识。历史观测缺失时不倒填、不生成官方板块指数 OHLC。
- Listener 包内所有文件变化纳入版本门禁，版本提升至 1.2.4。执行链测试清理补 `oms_roll` 外键顺序，封单序列采用含 13:30 的五点契约，订阅预算 0 的 PATCH 契约明确为 200/不限制。
- QA 内网无 VPN，未连接远端。验证记录与部署核对步骤见 [QA 核对记录](qa-2026-12-03.md)。
- 最终验证：后端全量 4880 passed / 13 skipped；前端 318 测试、typecheck、lint、build 通过；新增迁移往返与 alembic check、文档检查通过。分页测试改为按数据库全集验证，避免把旧 500 截断当作正确契约。


### 2026-12-03 · 记忆文件服务端预览

- “记忆”卡片按工作区文件（SOUL 长期职责 / AGENTS 协作约定 / MEMORY 索引）与 memory/ 主题记忆分组，保留嵌套相对路径，整行支持鼠标与键盘预览。
- Owner 清单保持不含正文，新增按路径只读快照接口，先验证 agent 归属再读文件。详情抽屉展示完整 Markdown、原文、复制全文及版本/时间/SHA256，明确是最近上传快照；不与“产出”的报告和分享语义混用。
- 无数据库迁移与 Listener 变更。回归覆盖路径校验、未登录/跨 agent 隔离、文件缺失、Markdown/原文转义、空正文、加载/错误态与分组展示。
- 验证：后端记忆与接口契约 59 项、前端全部 321 项测试通过，typecheck/lint/build 与文档检查通过；浏览器实测完整快照、Markdown/原文切换、键盘打开与 390px 布局。
- 主题记忆区域在尚无上传文件时也显示；补充递归扫描、上传、服务端清单与全文读取的串联回归，覆盖 memory/ 的中文路径和多级子目录。

### 2026-12-04 · 群聊 room 语境进 prompt（@ 能力 + 成员）

- 群聊轮新增条件静态段 `room`（`prompt.py` 的 `ROOM_SECTION_KEY`）：房间名 + room_id、自己的身份、房内其他成员显示名、@ 的唤醒语义（@ 谁就定向唤醒谁、不 @ 只落库）、群聊规则（说结论、不替别人下单）。它紧跟 `owner` 段，`STATIC_SECTION_KEYS` 含它但 `PROMPT_SECTION_KEYS` 不含——room 层不是角色档位可配的 12 段人设；payload 没有 `room_id` 时整段不出现，DM / 交易轮 prompt 逐字节不变。
- 为什么这只解决 owner 实测的问题：alpha 被 @ 能醒，但让它 @beta 时它不 @——prompt 层从没告诉它「@ = 唤醒能力」「房里都有谁」。成员名单原先只在 `human.directive` / `room.digest` 的 payload 里，`room.mention` 只有 UUID；这次给 `room.mention` 补 `members` 与 `from_agent_name`，被 @ 的 agent 才可能把「@小北」和 beta 对上。
- 注入时机：room 段跨轮稳定（成员进出才变）→ 进静态层吃前缀缓存；会变的部分（本轮消息、谁 @ 了我、要不要 `room_noop`）走动态层 `_room_event_lines`，`_directive_lines` 对三类 room 事件渲染人话，不再以 dict repr 打印 payload。
- 重建键：`room_prompt_signature(payload)` 哈希 `(room_id, room_name, sorted(members))`，进 `rebuild_fingerprint(me, competition_sig, room_sig)`；daemon `_context` 与 `prompt_snapshot.issue_prompt` 用同一个派生函数。换房间 / 改名 / 成员进出触发重建，成员顺序变化不触发。`PROMPT_BUILD_VERSION` 5 → 6，存量会话（含 DM）下次唤醒各重建一次，一次性成本。
- 范围外改动（原因）：`room.mention` payload 加两个字段（room 语境的唯一来源），同步 `docs/event-catalog.md`；`docs/design/agent-room-event-hub.md` §3.3 / §5.1 记落地状态；`docs/prompt-management.md`、`docs/agent-listener.md` 的段清单与 `rebuild_key` 口径同步（否则文档说「STATIC 与 PROMPT_SECTION_KEYS 相等」与代码矛盾）。独立 room session（设计断点 9）**不在本片**。
- 验证：新增 `backend/tests/test_prompt_room.py` 9 条（成员与 @ 规则、DM/行情轮无 room 段、静态段不含消息内容、mention/digest 动态渲染、签名对房间/成员/顺序的敏感度、指纹含 room、认领回执链路）；`test_prompt_section_keys_sync.py` / `test_prompt_environment_sections.py` / `test_prompt_layering.py` / `test_room_mention.py` 按新契约更新断言；相关 7 个文件 138 passed，`test_server_prompt_snapshot.py` 等 6 个文件 164 passed / 4 skipped；ruff、mypy、`scripts/check_docs.py` 通过。
