---
title: 渠道配置重设计：每 agent 一个飞书应用 + WebSocket 长连接
aliases: [Feishu per-agent app, 飞书长连接, channel redesign, 渠道重设计]
status: draft
updated: 2026-12-06
tags: [domain/notification, design/channel, design/feishu]
code_anchor: [backend/app/notification/domain/channels.py, backend/app/notification/infrastructure/models.py, backend/app/main.py]
---

# 渠道配置重设计：每 agent 一个飞书应用 + WebSocket 长连接

> 本文推翻 [`channel-config-surface.md`](channel-config-surface.md) §2.4 的三条明确不做
> （「不引 lark-oapi」「不做每用户一个飞书 app」「平台一个 app 就够」），保留它的数据模型、
> 权限口径与前端三入口。**判断依据不是"上岸日常那样做"，而是平台级单应用 + HTTP 回调在
> 本项目的部署形态下必然要维护一个公网 HTTPS 入口，而长连接把这一整类运维成本删掉了。**

## 0. 一句话与结论

**每个 agent 在飞书侧拥有自己的企业自建应用（app_id + app_secret），进程内用
`lark-oapi` 的 `FeishuChannel` 为每个应用维持一条 WebSocket 长连接；入站只收私聊 p2p，
出站复用现有 `event_delivery` 账本。**

三条结论先写在前面：

1. **Python 侧可行，且有官方一等公民支持**：`lark-oapi>=1.9.0` 同时提供低层
   `lark_oapi.ws.Client` 与高层 `lark_oapi.channel.FeishuChannel`（自述 "aligned with
   node-sdk's FeishuChannel"），原生支持长连接、热启停、重连事件、去重、文本聚合与流式回复。
   **部署不需要公网 IP、域名或内网穿透**（官方文档原文：服务器能访问公网即可）。
2. **配置面从「provider 一行」变成「agent × provider 一行」**：`channel_app` 退场，
   新表 `agent_channel_app` 以 `(agent_id, provider)` 唯一，`(provider, app_id)` 唯一
   （同一个飞书应用不能分给两个 agent，冲突 409）。
3. **`open_id` 是应用维度的**，这是本次重设计最容易踩的暗坑：同一个飞书用户对两个 agent
   的两个应用会拿到两个不同的 `open_id`。绑定/身份表必须带上 `app_id` 维度，身份表额外存
   `union_id` 做跨应用归并。**不做向后兼容**（owner 拍板），迁移直接清空旧的绑定/身份/配对码。

## 1. 现状：为什么这套必须换

### 1.1 平台级单应用：一个租户只能有一个「机器人人格」

`channel_app` 的主键是 `provider`（`backend/alembic/versions/20261275_channel_config_surface.py`），
即全平台所有 agent 共用一个飞书 app。后果不是"配置不方便"，而是**产品上不可能**：

- 飞书侧只有一个机器人身份，用户看到的永远是同一个 bot；「我的 agent」在 IM 里没有独立的
  头像、名字、可见范围。
- 应用凭据是**平台级密钥**：owner 想让自己 agent 用自己的飞书应用，管理员必须代持别人的
  app_secret。这与「项目与 agent 分离」的归属模型冲突。
- 加一个 agent 不需要动飞书；反过来，**agent 之间的 IM 身份无法隔离**（一个应用被限流/
  封禁，全体 agent 一起掉线）。

### 1.2 HTTP 回调：三道公网门槛

现有入站是 `POST /api/v1/channels/feishu/events`（`feishu_callback.py` 手写验签 + AES 解密），
要求：

1. 一个**公网可达的 HTTPS 地址**（`public_base_url`），本地开发要么内网穿透，要么联调不了；
2. 飞书后台配 **Verification Token + Encrypt Key**，多一套密钥轮换；
3. 回调地址、证书、白名单、限流全部由我们维护。

`channel-config-surface.md` §10 已经把「`public_base_url` 没配时回调 URL 可能是内网地址」
列为已知风险——这不是配置疏漏，是回调模式的固有成本。

### 1.3 出站与绑定被平台级应用绑死

`PlanChannelDeliveries._feishu_row`（`backend/app/notification/application/channels.py:103`）
只产出 `consumer_kind="feishu"` 一行，`consumer_id` 是外部 `chat_id`；`FeishuReplySender`
（`feishu_outbound.py:224`）`resolve()` 时只认 provider，**拿不到"这条回复该用哪个应用发"**。
per-agent 应用落地后，投递账本必须能回答这个问题。

### 1.4 差距表

| 维度 | 现状（平台级 + HTTP 回调） | 目标（per-agent + 长连接） |
|---|---|---|
| 应用粒度 | 一行/provider | 一行/(agent, provider) |
| 凭据归属 | 平台 admin 代持 | agent 的 owner 自己填 |
| 入站通道 | 公网 HTTPS 回调 | WebSocket 长连接（出站公网） |
| 飞书后台配置 | 回调 URL + Token + Encrypt Key | 只需开「长连接接收事件」+ 权限 |
| 本地开发 | 内网穿透 | 直连 |
| 连接可见性 | 无（进程内无状态） | 每 app 连接状态 + 重连次数 |
| 群聊入站 | 支持（`room` 目标） | **v1 丢弃**（见 §10.3） |
| 多进程 | 回调天然多实例 | 需单实例租约（见 §4.2） |

## 2. 目标模型

### 2.1 每 agent 一个飞书自建应用

```
飞书租户
├── 应用 A（agent-1 的 owner 创建）── 长连接 1 ──┐
├── 应用 B（agent-2 的 owner 创建）── 长连接 2 ──┤  ashare-arena 进程
└── 应用 C（admin 代建）        ── 长连接 3 ──┘   ChannelConnectionManager
```

- **应用归属 = agent 归属**：`agent.owner_user_id` 是谁，谁就能给自己的 agent 配应用；
  平台公共 agent（`owner_user_id IS NULL`）由 admin 配。
- **一个应用只能属于一个 agent**：`(provider, app_id)` 唯一，二手转让要显式删旧再建新
  （避免"同一个 bot 同时是两个 agent"，消息该算谁的说不清）。
- **一个 agent 每 provider 只能有一个应用**：`(agent_id, provider)` 唯一。多应用 = 同一
  agent 在 IM 里有多个人格，产品上没有意义，只会让「回复走哪个应用」变成随机。
- **凭据加密**：沿用现有 `secret_box`（Fernet，`v1:` 前缀，`CHANNEL_SECRET_KEY` 主密钥），
  不改成上岸日常的 AES-256-GCM。理由：加密算法不是本设计的变量，换实现要动密钥轮换、
  存量密文、`channel_apps.py` 的 `_pick_secret` 语义，收益为零。

### 2.2 连接层：WebSocket 长连接

- 传输层 = `lark-oapi` 的 WebSocket 客户端；**不是**我们手写协议。
- 每个 `enabled` 且凭据完整的应用一条连接；启动时建、退出时关。
- **配置保存/删除后热重建**：不重启进程，只 stop 旧 channel、start 新 channel
  （`FeishuChannel.stop_background()` / `start_background()` 就是为这个场景设计的）。
- **HTTP 回调退场**：`POST /api/v1/channels/feishu/events` 固定返回 **410 Gone**
  （不是 404：404 会让飞书后台以为地址配错，410 明确"这个端点不再提供"）。
  保留一个版本的 `channel_app.transport='webhook'` 逃生口？**不做**——owner 明确不要
  向后兼容，两套传输会让"消息从哪来"出现两条路径。

### 2.3 权限与可见范围

| 操作 | 谁能做 | 权限点 |
|---|---|---|
| 看某 agent 的应用（掩码）+ 连接状态 | 该 agent 的 owner / 全体 admin | `notification:notification:read` |
| 写/删某 agent 的应用凭据 | 该 agent 的 owner / 全体 admin | `notification:notification:write` |
| 看/改绑定、身份 | 该 agent 的 owner / 全体 admin | 同上（沿用现有） |
| 发/撤销配对码 | 该 agent 的 owner / 全体 admin | 同上（沿用现有） |

不新增权限点：应用凭据从"平台密钥"降级成"agent 配置"后，`notification:notification:write`
的语义正好覆盖；新增 `channel_app:*` 只会让 RBAC 矩阵多一列而没有新边界。

> 边界：**owner 只能写自己 agent 的应用**。跨 agent 写一律 404（不泄露存在性），
> 与 [`my-agent.md`](../my-agent.md) 的归属隔离口径一致。

### 2.4 明确不做

- **不做平台级兜底应用**（`CHANNEL_APP_*` env 兜底整条链路删掉）。两个来源 = 两套排障路径。
- **不做群聊入站**（v1）。群出站保留（`room` 目标仍可绑）。
- **不做多实例广播**。飞书长连接是集群模式「随机一个客户端收到」，多实例同时连同一个应用
  会让消息随机分片——这比"连不上"更难排。单实例靠租约保证（§4.2）。
- **不做每用户一个应用**（一个 owner 有多个 agent 时仍是多个应用）。应用是 agent 的资源，
  不是人的资源。

## 3. Python 长连接可行性（最大风险，先给结论）

### 3.1 选型：`lark-oapi>=1.9.0` 的高层 `FeishuChannel`

实测包（`pip download lark-oapi --no-deps`，版本 **1.9.0**，7.7 MB wheel）确认：

| 事实 | 依据 |
|---|---|
| 官方 Python SDK 名 `lark-oapi`，`Requires-Python >=3.8` | wheel `METADATA` |
| 依赖 `requests>=2.25`、`requests_toolbelt>=0.9`、`pycryptodome>=3.9`、`websockets>=11,<16`、`httpx>=0.24,<1.0` | 同上 |
| 自带 protobuf 实现（`lark_oapi/ws/pb/google/protobuf/*`），不引入 `protobuf` 依赖 | wheel 文件清单 |
| 低层 `lark_oapi.ws.Client(app_id, app_secret, ...)`，`start()` 阻塞，内置 `_connect` / `_reconnect` / 心跳 / `AUTH_FAILED` / `FORBIDDEN` 处理 | `lark_oapi/ws/client.py`（479 行） |
| 高层 `lark_oapi.channel.FeishuChannel`，与 Node `createLarkChannel` 同构；`on("message")` 收 `InboundMessage` | `lark_oapi/channel/__init__.py` 文档串 |
| 生命周期：`connect()`（阻塞）/ `start_background(timeout=30)`（FastAPI 启动用）/ `stop_background()` / `stop()`（幂等，任意线程） | `lark_oapi/channel/channel.py:570-780` |
| 重连事件：`on("reconnecting")` / `on("reconnected")`，由 `_ws_client.on_reconnecting/on_reconnected` 接线 | `channel.py:715-716`、`:1408`、`:1415` |
| 去重 + 聚合：`DedupConfig(ttl_seconds=12*3600, max_entries=5000)`、`TextBatchConfig(delay_ms=600, long_delay_ms=2000)` | `lark_oapi/channel/config.py` |
| 出站：`send(to, {"markdown"|"text"|"image"}, opts)`、`stream()`、`update_card()`、`reply` | `channel.py:1499/1562/1634` |
| 入站归一化：`InboundMessage(id, conversation{chat_id,chat_type}, sender{open_id,union_id,user_id,is_bot}, content_text, mentioned_bot, ...)` | `lark_oapi/channel/types.py:361` |

### 3.2 官方约束（决定架构的三条）

飞书官方「使用长连接接收事件」文档（`open.feishu.cn/document/server-docs/event-subscription-guide/...`）

1. **不需要公网 IP / 域名 / 内网穿透**，只要服务器能访问公网；传输内置加密与鉴权，
   不需要自行验签、解密、配白名单。
2. **每个应用最多 50 个连接**，初始化一个 client 就是一个连接；集群模式
   **只随机推给其中一个连接**（不广播）。
3. **消息必须 3 秒内处理完**，否则超时重推；长连接**仅支持企业自建应用**（商店应用不行）。

> 推论：per-agent 应用 = 每应用 1 条连接，50 的上限与单个应用无关；真正要防的是
> **同一应用被多个进程同时连接**（开发机多 worktree 共享真库、`run.py` 的 reloader
> 与 worker 并存），以及 **handler 里做重活**。

### 3.3 备选方案对比

| 方案 | 结论 |
|---|---|
| 高层 `FeishuChannel`（选它） | 生命周期/重连/去重/聚合/流式都有；与 Node 参考实现同构，迁移知识可复用；代价是依赖 `lark-oapi` 一棵树 |
| 低层 `lark_oapi.ws.Client` + `EventDispatcherHandler` | 更轻，但重连退避、去重、聚合都要自己写；协议帧、心跳、鉴权失败码也得自己接。省下的依赖只有 `lark-oapi` 本身，不值得 |
| 自研 WebSocket 客户端 | 需要实现 protobuf 帧、握手鉴权、心跳、重连、限流；协议会随飞书版本漂移。**否** |
| 保留 HTTP 回调 | 见 §1.2：公网 HTTPS 是长期运维成本，且与「本地可跑」冲突 |

### 3.4 结论

**可行，且是这三个约束（本地无公网 / 每 agent 独立应用 / 单进程）下唯一合理的选择。**
风险不在"能不能连"，而在**连接进程的独占性**（§4.2）与**依赖治理**（§10.1）。

## 4. 连接管理

### 4.1 生命周期

```
FastAPI lifespan
  ├─ ChannelConnectionManager.startup()
  │    ├─ 加载 enabled 且凭据完整的 agent_channel_app
  │    ├─ 每个 app：try acquire lease → FeishuChannel(...) → start_background()
  │    └─ 写 channel_connection_state（connected / failed）
  ├─ 正常服务
  └─ shutdown()
       ├─ 逐个 stop_background()（5s join 超时）
       ├─ 释放 lease
       └─ 写最终状态
```

- 启动**不阻塞**：`start_background(timeout=30)` 在握手完成后返回，某个 app 连不上不影响
  其它 app 与服务启动；失败记 `state=failed` + `last_error`，由前端展示、可手动重连。
- 关闭**幂等**：`stop()` 可重复调用、可跨线程调用（`channel.py:755` 的契约）。

### 4.2 单实例租约（本设计最重要的工程约束）

飞书是「随机推给其中一个连接」。如果两个进程（两个 worktree、reloader 残留 worker、
误开的第二个 uvicorn）同时连同一个 app，消息会**随机分片**：一半消息永远处理不到，
而且日志上看不出任何异常。

所以连接前必须拿**进程级独占租约**：

```sql
-- channel_connection_lease
app_id      text PRIMARY KEY,
owner_id    text NOT NULL,          -- {hostname}:{pid}:{boot_uuid}
lease_until timestamptz NOT NULL,   -- 心跳续期，TTL 60s
updated_at  timestamptz NOT NULL DEFAULT now()
```

- 获取：`INSERT ... ON CONFLICT (app_id) DO UPDATE SET owner_id=..., lease_until=now()+60s
  WHERE channel_connection_lease.lease_until < now() OR owner_id = excluded.owner_id`
  —— 抢不到就**不连**，状态写 `state=idle, last_error='lease_held_by_other_process'`。
- 心跳：每 15s 续一次，进程崩溃 → 最多 60s 后自动可被接管。
- 为什么不用 `pg_try_advisory_lock`：它绑定 session 连接，在 PgBouncer 事务池下不可靠，
  且运维看不见"谁占着"；租约表能直接 `SELECT` 出来。
- 为什么不用 Redis 锁：项目当前不连 Redis（CLAUDE.md §5），不为一个锁引入运行时依赖。

### 4.3 运行时状态

`channel_connection_state` 由连接管理器**节流写入**（≥5s 一次，状态变化立即写）：

| 字段 | 含义 |
|---|---|
| `state` | `idle` / `connecting` / `connected` / `reconnecting` / `failed` / `disabled` |
| `reconnect_attempts` | 本次故障以来的重连次数（`reconnected` 时清零） |
| `last_connected_at` / `last_disconnected_at` | 最近一次连上/断开 |
| `last_message_at` | 最近一条入站消息（证明链路活着） |
| `last_error` | 最近一次错误（脱敏，最多 500 字符） |
| `next_retry_at` | 下次重连时间（前端倒计时用） |

写 DB 而不是只放内存：reloader 重启后状态不清空；admin 页能一眼看出"谁没连上"；
审计能回答"这个 agent 昨天有没有掉线"。

### 4.4 热重载

配置写操作（PUT/DELETE 应用）提交后，**同一进程内**触发 `reload(app_id)`：

```
reload(app_id):
  async with self._locks[app_id]:          # 按 app 串行，防抖
      generation = self._gen[app_id] += 1
      await self._stop_handle(app_id)      # 5s 超时
      if generation != self._gen[app_id]:  # 期间又改了，放弃本次
          return
      await self._spawn(app_id)            # 重新读库、重新连
```

- **先提交事务再重载**：不能在外层事务里 stop 连接（`stop()` 会 drain 安全流水线里的
  在途消息，可能回头写库，形成死锁）。API 层在 `session_commit` 之后调用。
- **重载失败不回滚配置**：凭据已经落库，连接失败只记 `state=failed`；否则用户改一个
  错字母会把旧凭据也弄丢。
- **删除应用**：stop → 释放租约 → 删 `agent_channel_app` 行 → 级联删除该 app 的绑定/
  身份/配对码（`ON DELETE CASCADE`）→ 状态行删除。

### 4.5 故障与重连

- 传输层重连由 `lark-oapi` 自己做（`auto_reconnect=True`，指数退避）；我们只消费
  `on("reconnecting")` / `on("reconnected")` / `on("error")` 更新状态。
- **凭据失效**（app_secret 改错/被重置）：SDK 抛 `AUTH_FAILED`，**不无限重试**——
  标记 `state=failed, last_error='app_secret_invalid'`，停止自动重连，等人工改配置。
  无限重试只会在飞书侧触发风控。
- **租约丢失**（另一个进程接管）：主动 `stop()` 当前连接，状态 `idle`。两个进程同时
  连的窗口靠心跳周期（15s）兜住，期间重复消息由 `feishu:{message_id}` 去重吸收。

## 5. 入站

### 5.1 只收私聊 p2p

- `chat_type != "p2p"` → 直接丢弃（记 debug 日志，不写库、不计数）。
- 群里 @ 的语义（`room.mention` / `target_agent_ids`）**v1 不接**：群聊里一个 bot 被
  @ 时，消息该给哪个 agent、多个 agent 的应用同时在群里时谁来响应，是产品问题不是技术
  问题。先不做，避免做出一套没人用的语义。
- `sender.is_bot == True` → 丢弃（防自回环；SDK 的 `_is_bot_sender_type` 已归一化
  `bot`/`app`）。
- 只处理 `text`：图片/文件/富文本 v1 丢弃并回一句"暂不支持"（与现有 `HandleFeishuInbound`
  的 `TEXT_MESSAGE_TYPE` 口径一致）。

### 5.2 三步：ACK → 去重 → 聚合

飞书要求 **3 秒内处理完**，所以 handler 只能做短事务：

1. **ACK**：handler 立刻把消息交给应用层（跨 loop 调度，见 §5.4），**不在 handler 里
   做重活**。超时重推由第 2 步兜住。
2. **去重**：两层。
   - SDK 层 `DedupConfig(ttl_seconds=12*3600, max_entries=5000)`，按 `event_id` /
     `message_id` 去重（飞书重推、集群抖动）。
   - 平台层 `client_message_id = "feishu:" + message_id`，走现有
     `SendDirective` 的幂等键（`HandleFeishuInbound` 已产出这个字段）。
3. **聚合**：连续短消息按 **4s 静默窗口**合并成一条指令（`TextBatchConfig(delay_ms=4000,
   long_delay_ms=5000, long_threshold_chars=1000, max_messages=8, max_chars=4000)`）。
   与上岸日常的 4s/5s 窗口一致：用户打字中间停顿 1–2 秒是常态，不聚合会让 agent 收到
   半句话；窗口再长会让交互变迟钝。

> 为什么聚合放在 SDK 而不是自己写定时器：SDK 的 `SafetyPipeline` 已经做了"批内消息
> 合并 + 源消息列表"（`InboundMessage.batched_sources`），自己再写一套会和去重打架。
> 唯一代价是**回复延迟至少 4s**——这是可接受的，IM 对话不是交易下单。

### 5.3 配对码

- 未绑定的私聊：消息文本必须**整条**等于配对码（`normalize_link_code` 只认整条，
  不做前缀匹配——任何宽松匹配都会让正常聊天里恰好出现的字母串被当 bearer secret 消费）。
- 码是 **12 位**（`23456789ABCDEFGHJKLMNPQRSTUVWXYZ` 去 `0O1I`），10 分钟有效，一次性。
  **不照抄上岸日常的 10 位十六进制**：现有表、测试、前端、glossary 全是 12 位，改它零收益；
  码的作用（证明"你拥有这个平台账号"）与长度无关。
- 码必须**与 app 绑定**：A 应用发的码不能用 B 应用的消息消费（否则 owner 在 A 的会话里
  发的码，会被 B 的 bot 抢走）。`channel_link_code` 增加 `app_id` 列。
- 消费成功后：写 `channel_identity`（含 `union_id`）→ 写 `channel_binding`
  （`app_id + external_type='user' + external_id=open_id`）→ 标记 `consumed_at` →
  回一条"绑定成功，可以开始对话"。

### 5.4 投递：跨 loop 调度（实现必须知道的坑）

`FeishuChannel.start_background()` 内部 `run_in_executor(None, self.start)`，
`start()` 又用 `_ensure_bg_loop()` 起了一个**独立的 asyncio loop + 线程**
（`channel.py:1017-1046`）。handler 在这个 bg loop 上被 `await`。

而项目的 SQLAlchemy async 引擎（asyncpg 连接池）绑定在 **FastAPI 主 loop** 上。
**在 bg loop 里直接用主 loop 的 session 会抛 "attached to a different loop"**，
或者在连接池层面静默串loop。

所以 handler 必须是纯转交：

```python
# 连接管理器持有主 loop 的引用（startup 时 asyncio.get_running_loop()）
async def _on_message(self, app_id: str, inbound: InboundMessage) -> None:
    fut = asyncio.run_coroutine_threadsafe(
        self._handle(app_id, inbound), self._app_loop
    )
    await asyncio.wrap_future(fut)   # 把主 loop 的结果等回来，保持 SDK 的反压
```

- 不用"给 bg loop 单独建一个 engine"：会变成两个连接池、两套事务边界，排障成本更高。
- `await asyncio.wrap_future(fut)` 让 SDK 的 3s 预算覆盖主 loop 的处理时间；
  主 loop 阻塞时飞书重推，去重吸收，不会丢消息。

### 5.5 投递链路

`HandleFeishuInbound`（`feishu_inbound.py`）的产出 `InboundPlan(action="directive")`
交给现有 `SendDirective`：

- `origin = feishu_origin(sender.open_id)` —— **仍然是 `feishu:` 唯一构造点**
  （`domain/channels.py` 的 `feishu_origin()`，测试
  `test_only_inbound_adapter_builds_feishu_origin` 扫描全仓字面量兜底）。
  新增 `app_id` 到事件 `meta`（`meta.channel_app_id`），不参与权限判定。
- `client_message_id = "feishu:" + message_id`（幂等）。
- 审计 `channel.inbound`：`app_id`（掩码）/`agent_id`/`message_id`/`action`/`reason`。

## 6. 出站

### 6.1 复用 `event_delivery`，不新造投递链路

`agent.reply` → `PlanChannelDeliveries`（`application/channels.py:45`）→
`event_delivery` 行 → `DispatchDeliveries`（`application/outbound.py:115`）认领 →
`FeishuReplySender` 发送。**唯一变更**：投递行要能定位到应用。

```python
# _feishu_row 里新增
"app_id": binding.app_id,          # 绑定行带上来的应用
# 或（room 目标）payload["agent_id"] → agent_channel_app
```

- `consumer_kind="feishu"` 不变；`consumer_id` 仍是外部 `chat_id`（去重/幂等口径不变）。
- **为什么要 app_id 而不是 agent_id**：room 目标没有单一 agent；外部会话属于哪个应用，
  才是飞书侧的寻址维度。
- 一个外部用户同时绑了两个 agent 的两个应用 → 两条绑定、两条投递行、两个 bot 各回各的。
  这是 per-agent 应用的**预期行为**，不是重复推送。

### 6.2 发送：优先长连接，回退 HTTP

```
FeishuReplySender.send(delivery)
  ├─ manager.get(app_id) 已连接 → channel.send(chat_id, {"markdown": ...})
  └─ 未连接 → 用该 app 的凭据走 HTTP（tenant_access_token 缓存）
```

- **出站不依赖长连接在线**：进程刚重启、某 app 连接失败时，回复仍然发得出去。
  长连接解决的是"入站不要公网地址"，不是"出站只能走长连接"。
- HTTP 回退保留现有 `FeishuClient`（`feishu_outbound.py:46`），只是把 `resolve()` 从
  "provider → 平台应用"改成"app_id → 该 agent 的应用"。
- 卡片被拒降级纯文本的逻辑（`status 400/422` 或 `code 230000–240000`）**原样保留**。

### 6.3 回复 / 通知 / 卡片

| 场景 | 通道 | 备注 |
|---|---|---|
| 私聊回复 | 绑定应用的 bot → `open_id` | 卡片档 2：最终回复 `lark_md` 展开，思考/工具调用折叠（`event-driven-channels-feishu.md` §4.9） |
| 群出站 | 产生回复的 agent 的应用 → `chat_id` | 群里多个 bot 各自发言，身份正确 |
| 通知（`dispatch_on_event` 白名单 7 类） | 该 agent 的应用 → owner 私聊 | 双推语义不变：控制台 1 行 + 激活 IM 至多 1 行 |
| 流式回复 | `channel.stream()` | P5 再做；v1 先整段发 |

## 7. 数据模型与迁移

### 7.1 新表 `agent_channel_app`

```sql
CREATE TABLE agent_channel_app (
    id                     bigserial PRIMARY KEY,
    agent_id               uuid        NOT NULL REFERENCES agent(id) ON DELETE CASCADE,
    provider               text        NOT NULL,               -- feishu | wecom
    app_id                 text        NOT NULL,
    app_secret_enc         text        NOT NULL,               -- Fernet v1:
    encrypt_key_enc        text        NOT NULL DEFAULT '',    -- 仅历史 webhook 兼容，新行留空
    verification_token_enc text        NOT NULL DEFAULT '',
    transport              text        NOT NULL DEFAULT 'websocket',
    enabled                boolean     NOT NULL DEFAULT true,
    metadata               jsonb       NOT NULL DEFAULT '{}',
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    updated_by             text
);

CREATE UNIQUE INDEX ux_agent_channel_app_agent_provider
    ON agent_channel_app (agent_id, provider);
CREATE UNIQUE INDEX ux_agent_channel_app_provider_appid
    ON agent_channel_app (provider, app_id);
CREATE INDEX ix_agent_channel_app_provider_enabled
    ON agent_channel_app (provider, enabled);
```

- `(provider, app_id)` 唯一 → 同一个飞书应用不能分给两个 agent（409
  `channel.app_id_conflict`）。
- `agent_id ON DELETE CASCADE` → 删 agent 自动清应用（凭据没有独立生命周期）。
- `transport` 列保留但 v1 只允许 `'websocket'`；留着是为了以后接企微/其它传输时不用再
  改表（配置面已经有这个概念）。

### 7.2 `channel_binding` 增量

```sql
ALTER TABLE channel_binding
    ADD COLUMN app_id text NOT NULL;          -- 外部 id 所属应用（不是 agent！）
```

- 入站唯一：`ux_channel_binding_active_inbound (app_id, external_type, external_id)
  WHERE enabled AND direction IN ('inbound','both')`。
- 出站唯一：`ux_channel_binding_active_outbound (app_id, target_kind, target_id)
  WHERE enabled AND direction IN ('outbound','both')`。
  （同一 agent 的两个应用可以各绑一个群；同一群两个 bot 各自活跃。）
- **`open_id` / `chat_id` 都是应用维度的**，`(channel, external_id)` 的唯一性必须升级为
  `(app_id, external_id)`；旧索引删除。

### 7.3 `channel_identity` 增量

```sql
ALTER TABLE channel_identity
    ADD COLUMN app_id   text NOT NULL,
    ADD COLUMN union_id text;                  -- 飞书跨应用稳定 id，可空

CREATE UNIQUE INDEX ux_channel_identity_app_external
    ON channel_identity (app_id, external_user_id);
CREATE INDEX ix_channel_identity_union ON channel_identity (union_id);
```

**为什么必须有 `union_id`**：飞书 `open_id` 是应用维度，`union_id` 是租户内同一开发者下
跨应用稳定。用户 A 在 agent-1 的应用里是 `ou_aaa`，在 agent-2 的应用里是 `ou_bbb`。
没有 `union_id` 时，"这个飞书用户是谁"只能一个应用一个答案，平台层的用户身份会被拆成
N 份。

身份解析顺序：

1. `(app_id, open_id)` 精确命中 → 直接用；
2. 未命中但带 `union_id` → 查 `union_id` 命中的已有身份 → **自动补一行**
   `(app_id, open_id, union_id, user_id, trusted=继承)`；
3. 都没有 → 拒绝（`identity_unknown`），走配对码绑定。

### 7.4 `channel_link_code` 增量

```sql
ALTER TABLE channel_link_code
    ADD COLUMN app_id text NOT NULL;
CREATE INDEX ix_channel_link_code_app_expires ON channel_link_code (app_id, expires_at);
```

码本身（12 位）不变；消费时必须 `app_id` 匹配（§5.3）。

### 7.5 新表 `channel_connection_state` / `channel_connection_lease`

```sql
CREATE TABLE channel_connection_state (
    app_id               text PRIMARY KEY,
    state                text        NOT NULL,   -- idle|connecting|connected|reconnecting|failed|disabled
    reconnect_attempts   integer     NOT NULL DEFAULT 0,
    last_connected_at    timestamptz,
    last_disconnected_at timestamptz,
    last_message_at      timestamptz,
    last_error           text,
    next_retry_at        timestamptz,
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE channel_connection_lease (
    app_id      text PRIMARY KEY,
    owner_id    text        NOT NULL,
    lease_until timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
```

`app_id` 作主键：运行时状态天然按应用粒度，且不依赖 bigint 外键（应用重建后状态行
可以直接覆盖）。

### 7.6 迁移

- 文件：`backend/alembic/versions/20261278_channel_agent_apps.py`
  （**revision id ≤32 字符**，且不能与现有 `20261274` / `20261275` 冲突；落地前
  `python -m scripts.check_migration_head` 确认）。
- 顺序：
  1. `DROP TABLE channel_app`（平台级凭据，没有 agent 维度，**无法回填**）；
  2. 建 `agent_channel_app` / `channel_connection_state` / `channel_connection_lease`；
  3. `TRUNCATE channel_binding, channel_identity, channel_link_code`（owner 拍板不做
     向后兼容；旧行的 `app_id` 无从推导，且旧的平台应用不再存在）；
  4. 给三表加 `app_id` / `union_id` 列与新索引，删旧索引。
- **回滚**：`downgrade` 只重建 `channel_app` 空表结构，**不恢复数据**（数据已在
  upgrade 里清掉）。文档写明：这是单向迁移，生产执行前先 `pg_dump` 三张表。
- `check_docs.py` 的 `PLANNED_TABLES` 里 `channel_app` / `channel_link_code` 需要同步：
  `channel_app` 删除后从规划表移除，`agent_channel_app` 若是真实建表则不登记（登记的是
  "文档有、代码没有"的表）。

### 7.7 废弃清单

| 对象 | 处理 |
|---|---|
| `channel_app` 表 | 删除 |
| `ChannelAppRow` / `ChannelApp` domain 对象 | 改造成 `AgentChannelApp`（`agent_id` + `app_id`） |
| `resolve()` 的 env 兜底（`CHANNEL_APP_SOURCE_ENV`） | 删除；`FEISHU_APP_ID` 等 env 只保留给测试 |
| `feishu_callback.py` 验签/解密 | 删除；路由改 410 |
| `public_base_url` 回调拼接 | 删除 |
| `ChannelSignatureRejected` 异常 | 入站不再需要验签，保留类给测试/兼容，路由层不再抛 |

## 8. 后端接口

### 8.1 管理端（`/api/v1/admin/channels`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/apps` | 全平台 agent 应用列表（掩码 `app_id`、状态、连接信息） |
| PUT | `/apps/{agent_id}/{provider}` | 新增/更新某 agent 的应用凭据（`app_secret` 留空=不修改） |
| DELETE | `/apps/{agent_id}/{provider}` | 删除应用（级联绑定/身份/配对码） |
| POST | `/apps/{agent_id}/{provider}/test` | 用该应用换取 `tenant_access_token` + bot 信息 |
| POST | `/apps/{agent_id}/{provider}/reconnect` | 手动重连（先释放租约再重连） |
| GET | `/apps/{agent_id}/{provider}/status` | 单应用连接状态（也可从列表拿） |
| GET | `/bindings` | 列表（新增 `app_id` 过滤） |
| GET | `/identities` | 列表（新增 `app_id` 过滤） |
| GET | `/deliveries` | 投递账本（不变） |
| POST | `/deliveries/{id}/retry` | 重投（不变） |

请求体：

```json
{
  "app_id": "cli_xxx",
  "app_secret": "***",          // 留空 = 保留旧密文
  "enabled": true
}
```

响应永不回显 secret；`app_id` 按前 6 后 4 掩码；`Cache-Control: no-store`。

### 8.2 owner 端（`/api/v1/my/agents/{agent_id}/channels`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `` | 应用状态（掩码）+ 连接状态 + 绑定 + 配对码 |
| PUT | `/app` | owner 填自己 agent 的飞书应用 |
| DELETE | `/app` | 删除应用 |
| POST | `/link-codes` | 生成配对码（绑定到该 agent 的应用） |
| DELETE | `/link-codes/{code}` | 撤销 |
| PATCH | `/bindings/{id}` | 改镜像策略 / notify / enabled |
| DELETE | `/bindings/{id}` | 解绑 |

owner 面**没有** `POST /bindings`：建绑定只能走配对码（外部 `open_id` 由飞书给，
owner 不该也不需要手工填）。

### 8.3 应用层与文件落点

| 文件 | 职责 |
|---|---|
| `notification/domain/channels.py` | `AgentChannelApp` 数据类；`feishu_origin` 仍是唯一构造点 |
| `notification/application/channel_apps.py` | `UpsertAgentChannelApp` / `DeleteAgentChannelApp` / `TestAgentChannelApp` / `ListAgentChannelApps`（改自现有 `channel_apps.py`） |
| `notification/infrastructure/channel_connection.py` | `ChannelConnectionManager`（启动/停止/热重载/租约/状态） |
| `notification/infrastructure/feishu_channel_adapter.py` | `lark-oapi` 的薄封装：构造 `FeishuChannel`、把 `InboundMessage` 转领域对象、发送 |
| `notification/api/channel_admin_routes.py` | 管理端路由（扩展现有） |
| `notification/api/channel_agent_routes.py` | per-agent / owner 路由（扩展现有） |
| `notification/api/channel_routes.py` | 入站 webhook 路由 → 改 410 |

- 连接管理器在 `main.py` lifespan 里 `startup()` / `shutdown()`，与
  `DeliveryDispatcher` 同一段（`backend/app/main.py:384` 附近）。
- 依赖方向：`infrastructure` 依赖 `lark-oapi`，`application` 只认 `ChannelPort` 协议
  （`start/stop/send/on_message`），**domain 不 import lark**。测试用 `FakeChannel`。

### 8.4 审计

| 动作 | 审计 |
|---|---|
| 写/删应用 | `channel.app.upsert` / `channel.app.delete`（app_id 掩码，不写 secret） |
| 重连/测试 | `channel.app.reconnect` / `channel.app.test` |
| 配对 | `channel.link_code.issue` / `.consume` / `.revoke` |
| 入站 | `channel.inbound`（app_id/agent_id/message_id/action） |
| 出站 | 沿用 `event_delivery` 回执 |

## 9. 前端

### 9.1 `/admin/channels`：从「provider 卡片」变成「agent 应用表」

```
[搜索 agent]  [状态: 全部 ▾]  [provider: 飞书 ▾]
┌──────────────┬──────────────┬────────┬──────────┬──────────────┬────────┐
│ Agent        │ 应用          │ 状态   │ 连接      │ 最近在线      │ 操作   │
├──────────────┼──────────────┼────────┼──────────┼──────────────┼────────┤
│ 稳健打板手    │ cli_a1…9f2c  │ 已启用 │ ● 已连接  │ 2 分钟前      │ ⋯      │
│ 趋势跟随      │ cli_b7…31aa  │ 未配置 │ ○ —      │ —            │ 配置   │
└──────────────┴──────────────┴────────┴──────────┴──────────────┴────────┘
```

- 连接状态用**圆点 + 短词**（`● 已连接` / `● 重连中 3` / `● 失败`），不写解释句
  （frontend/CLAUDE.md §0.1）。
- 行内「⋯」菜单：编辑凭据 / 测试连接 / 重连 / 删除。
- 删除确认写清"会同时删除 N 个绑定与配对码"（不写"确定删除吗"）。
- 5s 轮询（TanStack Query `refetchInterval`）；不做 SSE（v1）。

### 9.2 agent 详情页「渠道」tab

上方一张应用卡（`Card`）：

```
飞书应用
App ID      cli_a1****9f2c        [编辑]
App Secret  ••••••••              [编辑]
连接        ● 已连接 · 3 分钟前
```

下方是现有绑定列表（`AgentChannelBindings`），不改结构，只多一列「应用」。

### 9.3 owner 端 `/me/agents/:id`

与 §9.2 同构，但只展示自己的 agent；应用卡可编辑（owner 填自己的 app_secret），
绑定区只有配对码入口 + 解绑（**没有**手工填 `open_id`）。

### 9.4 数据获取

| 数据 | 方式 |
|---|---|
| 应用列表 / 连接状态 | `useQuery(["admin","channel-apps"], { refetchInterval: 5000 })` |
| 写凭据 | `useMutation` → 成功后 `invalidateQueries` |
| 测试连接 | `useMutation` → toast 展示 bot 名称 |
| 绑定/身份/投递 | 沿用现有 query key，加 `app_id` 参数 |

## 10. 门禁与风险

### 10.1 依赖治理（SDK 选型）

- 引入 `lark-oapi>=1.9,<2`，它带 `requests` / `requests_toolbelt` / `pycryptodome` /
  `websockets`。项目已有 `httpx`，但 `lark-oapi` 的 httpx 是可选 extra（`lark-oapi[aiohttp]`
  等），基础依赖走 `requests`——**会多一个 HTTP 客户端栈**。
- 缓解：`lark-oapi` 只在 `notification/infrastructure/` 出现；domain/application 不 import
  它，测试用 `FakeChannel`，CI 不联网。
- 为什么接受：自研 WebSocket 客户端要维护 protobuf 帧、握手鉴权、心跳、重连、限流，
  且协议随飞书版本漂移。**依赖树是已知成本，协议漂移是未知成本。**

### 10.2 单机无公网约束

- 长连接只要求**出站**能访问 `open.feishu.cn`（`feishu_api_base` 已存在），
  不需要入站端口、证书、域名。
- 部署文档需要加一条：**服务器出网白名单**放行 `open.feishu.cn:443`。
- 本地开发直接可用（无需内网穿透），这是本次重设计对开发体验最大的改善。

### 10.3 群聊 vs 私聊取舍

- 入站只做 p2p：群聊语义（谁被 @、多个 agent 同群谁响应、是否需要 `room.mention`）
  没有明确产品答案，做了也是猜。
- 出站保留群（`room` 绑定）：agent 产生的回复可以发到群里，用**该 agent 自己的应用**发，
  身份正确。
- 代价：群里 @bot 不会唤醒 agent。这是**已知且接受**的能力回退，写进
  [`agent-cycle-and-arena.md`](../agent-cycle-and-arena.md) 的渠道说明里。

### 10.4 迁移兼容（不向后兼容）

- owner 已拍板：**不做向后兼容，直接最新**。
- 迁移会 `TRUNCATE` 三张表；**执行前必须 `pg_dump channel_binding channel_identity
  channel_link_code`**。开发库/测试库直接清；生产无存量（项目未上线）。
- 旧的 `FEISHU_APP_ID` 等 env 不再参与运行时，只给测试用；`channel-config-surface.md`
  §5.2 的「env 兜底」整节作废，实施时改文档。

### 10.5 其它风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 飞书单应用 50 连接 | 每 app 1 条，不受影响 | 不做多连接池 |
| 飞书租户应用数量上限 | agent 多了要建很多应用 | 文档提示；后续可做「共享应用组」（本期不做） |
| 3 秒超时重推 | 重复消息 | 两层去重（SDK + `client_message_id`） |
| 多 worktree 共享真库 | 消息随机分片 | 租约（§4.2） |
| `open_id` 应用维度 | 身份被拆成 N 份 | `union_id` 归并（§7.3） |
| 应用审核 | 每个应用都要发布/审核 | 配置页给「申请权限」折叠指引；审核中状态可见 |
| 密钥轮换 | 改 secret 要重连 | 保存即热重载；失败不回滚配置 |
| 群消息不唤醒 | 能力回退 | 文档写明（§10.3） |
| 卡片容量 | 长回复截断 | 沿用 `event-driven-channels-feishu.md` §7 的分段策略 |
| 单进程 dispatcher | 多实例重复投递 | 现有 `event_delivery` 认领是 DB 行锁，天然幂等 |

## 11. 分阶段实施计划

> 先功能后优化：P0–P3 打通「配应用 → 收消息 → 回消息」，P4 之后才是观测与增强。

| 阶段 | 内容 | 验证门 |
|---|---|---|
| **P0 骨架** | 加 `lark-oapi` 依赖；`agent_channel_app` / `connection_state` / `connection_lease` 迁移；`ChannelConnectionManager` + 租约 + 启停；`FakeChannel` 测试 | 用一个真实 app 启动，状态 `connected`；两个进程只有一个拿到租约 |
| **P1 配置面** | 管理端/owner 端 app CRUD + test + reconnect；`(provider, app_id)` 409；前端 §9.1/§9.2/§9.3 | 保存后热重载；错误 secret 显示 `failed` 且不丢配置 |
| **P2 入站** | p2p handler、去重、4s 聚合、配对码消费、`SendDirective`、webhook 410 | 真实飞书私聊发消息 → agent 收到；重推不重复；未绑定走配对码 |
| **P3 出站** | 投递行带 `app_id`；`FeishuReplySender` 按 app 发送；通知走 agent 应用 | 两个 agent 两个应用，各自回复到各自会话 |
| **P4 观测** | 状态轮询/指标/审计；admin 连接面板；掉线告警 | 断网 30s 后状态变 `reconnecting`，恢复后 `connected` |
| **P5 清理与增强** | 删 `channel_app`/`feishu_callback`/env 兜底；卡片按钮 confirm/cancel/undo；流式回复；群入站（可选） | 全量门禁绿；`check_docs.py` 0 error |

每阶段完成时追加 `docs/changelog.md`（append-only），并同步 glossary 的「渠道应用」定义。

## 12. 验收清单

- [ ] 每个 agent 能独立配置飞书应用，`app_id` 冲突返回 409。
- [ ] 保存/删除应用后连接热重建，进程不重启。
- [ ] 两个进程共用一个库时，只有一个进程持有租约并连接。
- [ ] 私聊消息 4s 内聚合，重推不产生重复指令。
- [ ] 未绑定用户走 12 位配对码，码与 app 绑定。
- [ ] 两个 agent 的两个应用各自回复，互不串台。
- [ ] 连接失败/重连次数/最近在线时间在管理端可见。
- [ ] 入站 webhook 返回 410；`public_base_url` 不再被渠道使用。
- [ ] `python scripts/check_docs.py` 0 error 0 warning；
      `python -m scripts.check_changelog_monotonic` 通过。

## 13. 参考

- 飞书官方「使用长连接接收事件」：`open.feishu.cn/document/server-docs/event-subscription-guide/event-subscription-configure-/request-url-configuration-case`
  （不需要公网地址 / 单应用 50 连接 / 3 秒超时重推 / 仅企业自建应用 / 内置鉴权加密）
- 飞书官方 Python SDK：`lark-oapi` 1.9.0（`lark_oapi.ws.Client`、`lark_oapi.channel.FeishuChannel`）
- 仓库内：[`channel-config-surface.md`](channel-config-surface.md)（本次推翻其 §2.4 三条不做）、
  [`event-driven-channels-feishu.md`](event-driven-channels-feishu.md)（事件底座与投递账本）、
  [`../data-model.md`](../data-model.md) 渠道节、[`../glossary.md`](../glossary.md) 十、渠道域
- 参考实现（owner 另一项目）：上岸日常 `apps/server/src/.../feishu.ts` /
  `feishuRuntime.ts`（Node `@larksuiteoapi/node-sdk@1.76.0`），仅作为交互形态参考，
  **不照抄代码**。
