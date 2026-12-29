---
title: 渠道连接配置面（飞书 / 企微）：B 口径——平台凭据入 admin，per-agent 绑定入 agent 管理页
aliases: [channel-config-surface, 渠道配置面, 渠道配置面B口径, 飞书配置, 企微接入, 渠道应用, 渠道绑定管理, 配对码, channel_app]
status: implemented
updated: 2026-12-06
tags: [domain/notification, domain/agent, doc/design]
code_anchor: [backend/app/notification/domain/channels.py, backend/app/notification/infrastructure/channel_repository.py, backend/app/notification/infrastructure/models.py, backend/app/notification/application/admin.py, backend/app/notification/application/feishu_inbound.py, backend/app/notification/application/channels.py, backend/app/notification/application/dispatch.py, backend/app/notification/api/admin_routes.py, backend/app/notification/api/channel_routes.py, backend/app/notification/infrastructure/feishu_outbound.py, backend/app/notification/infrastructure/feishu_callback.py, backend/app/core/config.py, backend/app/identity/api/user_routes.py, backend/app/agent/api/rooms_routes.py, backend/app/main.py, frontend/src/admin-v2/pages/notifications/NotificationsPage.tsx, frontend/src/lib/admin-api.ts, frontend/src/admin-v2/routes.tsx]
---

# 渠道连接配置面（飞书 / 企微）：平台凭据 + per-agent 绑定（B 口径）

> **2026-12-06 重设计（owner 拍板）**：本文 §2.4「不引 lark-oapi / 不做每 agent 一个飞书
> app / 平台一个 app 已够」三条**作废**，改为「每 agent 一个飞书自建应用 + WebSocket 长
> 连接」，见 [`channel-redesign-feishu-long-connection.md`](channel-redesign-feishu-long-connection.md)。
> 本文其余部分（数据模型、权限口径、配对码、前端三入口）仍然有效，重设计只换「应用粒度」
> 与「传输层」。

## 0. 一句话与结论（B 口径，owner 2026-12-06 定）

**渠道（飞书 / 企微）是平台级事件消费者；agent 只产消息事件，事件统一 fan-out 给 console 与绑定到的渠道。**

配置面按 B 口径拆成两个面，不再混在同一个页面：

1. **渠道应用（`channel_app`，平台级）**：一套 app 凭据，管理员在 `/admin/channels` 配置，**加密入库**（`secret_box`）。`.env` 只保留为本地开发兜底，不是主路径；此前误配在全局 `backend/.env` 的飞书凭据已撤回，不要再把「改 env 重启」当成配置流程。
2. **渠道绑定（`channel_binding`，per-agent）**：每个 agent 独立配置「绑哪个飞书用户/群 + 镜像策略 `reply_mode` + `notify`」，配置入口在 **agent 管理页**（`/admin/agents/:id` 的「渠道」tab；owner 端 `/me/agents/:id` 复用同一组件与用例），**不在** `/admin/channels` 平台页。`/admin/channels` 只保留全量绑定的只读总览（S1 已落地，保留复用）。
3. **消息链路不变，只补配置入口**：agent 的每次回复就是一个事件，`event_delivery` 底座把同一事件 fan-out 给 console 与所有命中的渠道绑定（`consumer_kind` 区分），console 永远消费，渠道按绑定消费；出站 planner 按 binding 派生 `feishu` 行（已落地，9f5e33a0），不按 env 派生。

三条判断：

1. **不改消息链路。** 配置面只写 `channel_app` / `channel_binding` / `channel_identity` / `channel_link_code` 四张表；入站出站逻辑保持现状，唯一改动是把凭据来源从直接读 `settings.*` 换成 `ChannelAppResolver`（database 优先、env 兜底）。
2. **先补「可看」，再补「可写」。** S1 已把应用状态、回调 URL、绑定/身份只读地摆上管理后台（ce4cfe38）；S2 起补写面：凭据写 admin 页，绑定写 agent 页。
3. **密钥只写不回读。** 主路径是加密入库；`CHANNEL_SECRET_KEY`（主密钥）仍只进 env，缺失时拒绝写入而不是降级明文。这与 `docs/config-and-decoupling.md:68-82` 的 ① 类密钥规范是一条例外——owner 已拍板（B 口径），S0 里「env 优先」的表述随本修订作废，S2 同步修正该文档。

> **与 S0 契约的差异（据此为准）**：a7fbf6bc 写的「env 优先 + 加密入库」、`PUT /apps/{provider}` 在 env 存在时 409 `channel.app_managed_by_env`、绑定写入口在 `/admin/channels`，均改为：**DB 优先 + env 仅兜底**、env 存在不阻塞写库（写后以库为准）、绑定写入口收敛到 agent 详情页。下游 `docs/admin-console.md` / `docs/api-reference.md` / `docs/config-and-decoupling.md` 在 S2/S3 落地时同步，不在本片改。

---

## 1. 现状：配置面元素清单

| 配置元素 | 现状落点 | 现在能改吗 | 缺口 |
|---|---|---|---|
| 飞书 app_id / app_secret | `backend/app/core/config.py:319-320` | 只能改 `.env` 并重启 | 无接口、无页面、无轮换入口 |
| 飞书 verification_token / encrypt_key | `backend/app/core/config.py:321-322` | 只能改 `.env` 并重启 | 同上；且这两个值决定入站验签 |
| 飞书 API 基址 / 签名容差 | `backend/app/core/config.py:324-326` | `.env` | 可保持 env，不需要暴露给 owner |
| 企微 corp_id / agent_id / secret | 无 | —— | 整个企微适配器不存在 |
| 渠道启用/禁用 | 无渠道级开关；出站 dispatcher 是否挂载由 env 是否齐全决定（`backend/app/main.py:370`） | 只能改 env | 无「先配好、后启用」的能力 |
| 渠道配置状态查询 | `GET /admin/notifications/channels`（`backend/app/notification/api/admin_routes.py:188`） | 只读，且只返回 inbox/webhook/email/sms | 飞书不在返回里 |
| agent ↔ 飞书会话绑定 | `channel_binding` 表（`backend/app/notification/infrastructure/models.py:58-121`） | 无任何写方法（`channel_repository.py:51` 全只读） | 只能手工 SQL |
| 飞书用户 → 平台用户身份 | `channel_identity` 表（`backend/app/notification/infrastructure/models.py:124-152`） | 无任何写方法 | 手工 SQL，且必须自己知道 open_id |
| 镜像策略 reply_mode | 绑定行字段（`backend/app/notification/domain/channels.py:110`） | 无写接口 | 只能改库 |
| 通知是否推 IM（notify） | 绑定行字段（`models.py:58-121`） | 无写接口 | 只能改库 |
| 出站投递状态 | `event_delivery` 账本 | 有表无页面 | owner/管理员都看不到「为什么没推」 |
| 回调 URL | 由部署域名推导（`backend/app/shared/kernel/base_url.py:22`）+ 固定路径 `/api/v1/channels/feishu/events`（`backend/app/notification/api/channel_routes.py:64`） | 无展示 | owner 要自己拼，容易填错内网地址 |

### 1.1 凭据：平台级、当前只读、进程启动时决定一切

飞书四个凭据现在还是 `Settings` 字段（`backend/app/core/config.py:319-322`），读取点有两处：

- 入站验签：`channel_routes.py:53` 的 `_adapter()` 用 `settings.feishu_app_id / verification_token / encrypt_key / signature_tolerance_seconds` 构造 `FeishuAppConfig`。未配置时抛 `ChannelNotConfigured` → 503，**不假装 401 验签过**（`backend/app/notification/domain/channels.py:169`）。
- 出站发消息：`FeishuReplySender` 从 `settings.feishu_app_id / feishu_app_secret / feishu_api_base` 构造 `FeishuClient`（`backend/app/notification/infrastructure/feishu_outbound.py:236-245`），handler 在 import 时注册（`:315`）。

`backend/app/main.py:371-385` 还有一道隐式开关：`if settings.feishu_app_id and settings.feishu_app_secret:` 才挂 `delivery-dispatch` 定时任务。所以「凭据不齐」的表现是**投递行停在 `delivered` 永远不发**，而不是报错——运维只能从「没收到」倒推。S2 必须把这道开关从「env 齐全」改为「resolver 解析出 `configured` 的应用」。

结论：凭据现在是平台级单例、无租户维度、无热更新、无来源标识、无脱敏读取接口。**目标态（B 口径）是平台级单例 + 加密入库 + admin 页可写**；env 仅当库里没有该 provider 的行时作为本地开发兜底，见 §5.2。

对比 `agent.allow_web` 那套：它走配置中心 `ConfigEntry`（`backend/app/shared/infra/models.py:50-65` + `backend/app/agent/infrastructure/web_gate.py:31/59`），`(key, scope)` 唯一、热更新、审计、可回滚。飞书凭据**不照抄这套**——凭据字段有限且需要分别加密/分别展示状态，`channel_app` 用固定列（§3.1），但沿用同样的「热更新 + 审计」目标。

### 1.2 状态：`enabled` / `configured` 与飞书无关

`ListChannels`（`backend/app/notification/application/admin.py:255-274`）遍历 `CHANNEL_SPECS`（`:226-252`），只有四个 legacy 通知通道：

```python
ChannelSpec("inbox", True, "站内信", (), always_configured=True)
ChannelSpec("webhook", False, "Webhook 推送", ("webhook_url",))
ChannelSpec("email", False, "邮件", ("smtp_host", "smtp_user", "smtp_password"))
ChannelSpec("sms", False, "短信", ("sms_provider", "sms_api_key"))
```

`configured = always_configured or any(bool(getattr(settings, key, None)) for key in config_keys)`。

这四个是**通知投递载体**，没有入站、没有身份、没有绑定；飞书是**双向会话渠道**。两者同名「通道」但语义不同，`backend/app/notification/domain/models.py:54` 的 `Channel(StrEnum)` 也只含 `inbox/email/sms`。这是 owner 在前端看到「通道」卡片却找不到飞书的直接原因。

### 1.3 绑定：表在、索引在、写方法不在

`channel_binding`（`models.py:58-121`）字段完整：`owner_user_id / channel / external_type(chat|user) / external_id / external_name / target_kind(agent|room) / target_id / direction(inbound|outbound|both) / reply_mode / notify / enabled / metadata`，带两条约束：

- `uq_channel_binding_target(channel, external_type, external_id, target_kind, target_id)`（`models.py:69`）
- 部分唯一 `ux_channel_binding_active_outbound(target_kind, target_id) WHERE enabled AND direction IN ('outbound','both')`（`models.py:84`）——**同一 agent/room 同时只能有一条启用的出站绑定**，落实「多 IM 单选激活」。

`SqlChannelRepository`（`channel_repository.py:51`）只有读：`bindings_for`（:59）、`outbound_binding`（:75）、`notification_binding`（:104）、`identity_for`（:135）、`identities_for`（:148）、`agent_owner`（:166）、`room_owner`（:176）、`room_agent_ids`（:186）、`agents_owned_in_room`（:196）。模块 docstring 自己写着「只读：S2 不提供绑定配置接口（S3/S4 才有管理端）」。

**缺口不只是「没写方法」，还有一条约束没建：** 入站要求同一会话只有一条启用绑定（`feishu_inbound.py:123-127`，0 条 `chat_unbound`、多条 `binding_ambiguous`），但库里只有出站的部分唯一索引。两条并发的 `INSERT` 可以给同一 `chat_id` 建两条 inbound 绑定，之后这个会话的每条消息都会被 `binding_ambiguous` 拒掉。配置面开放写之前必须补：

```sql
CREATE UNIQUE INDEX ux_channel_binding_active_inbound
ON channel_binding (channel, external_type, external_id)
WHERE enabled AND direction IN ('inbound', 'both');
```

### 1.4 身份：必须手工知道 open_id

`channel_identity`（`models.py:124-152`）字段：`channel / external_user_id / user_id / display_name / trusted`，唯一 `(channel, external_user_id)`。入站时 `identity_for` 必须命中且 `trusted=true`（`feishu_inbound.py:111`），否则拒 `identity_unknown` / `identity_untrusted`。

全仓库没有写这个表的代码（grep 确认），**飞书回调也不会自动建**：`HandleFeishuInbound.execute` 第一步就是 `identity_for` 查询，查不到直接拒 `identity_unknown`（`feishu_inbound.py:111-118`），没有任何 upsert 分支。这意味着今天要接一个飞书用户，步骤是：用户先在飞书给 bot 发一条消息 → 从日志/审计 `channel.inbound_rejected` 里翻出 open_id → 手工 `INSERT channel_identity` → 手工 `INSERT channel_binding`。这是 owner 说「没有配置能力」的核心体验。

### 1.5 镜像策略：字段有，配置入口没有

`ChannelBinding.reply_mode` 默认 `"mirror"`（`domain/channels.py:110`），取值语义在 `docs/design/event-driven-channels-feishu.md` §4.7：`mirror` 推所有回复 / `mention_only` 只在 `payload.mentions` 非空时推 / `off` 不推。挡下时写 `event_delivery.status="skipped"` + `gate`（`notification/application/channels.py:9`）。

**命名冲突要提前处理：** 控制台房间也有 `reply_mode`，取值是 `mention|digest`（`backend/app/agent/api/rooms_routes.py:73-82`、`backend/app/agent/domain/models.py:326-328`）。两个同名字段语义完全不同。**不动数据库列名**（迁移风险），但 API 文档和 UI 一律叫「镜像策略」，房间那个叫「房间回复模式」。

### 1.6 观测：账本有了，出口没有

投递状态在 `event_delivery`，`DispatchDeliveries` 认领→发送→回写（`notification/application/outbound.py:115`），`DeliveryResult` 带 `ok/external_ref/error/degraded/note`（:48-74），失败写审计 `channel.outbound`（`shared/audit/actions.py:130`）。但没有列表接口，也没有重试入口——owner 看不到「这条回复为什么没到飞书」。

### 1.7 四个断点，解释了 owner 的感受

1. **看不见**：`GET /admin/notifications/channels` 不返回飞书，前端 `ChannelRow`（`frontend/src/pages/admin/AdminNotificationsPage.tsx:83-107`）只显示四个 legacy 通道的徽章。
2. **改不了**：凭据在 `.env`，改完要重启；绑定/身份在库里，没有写方法。
3. **连不上**：没有配对流程，owner 不知道自己的 open_id，也不知道 bot 该拉进哪个群。
4. **查不出**：投递账本没有出口，失败只能翻日志。

---

## 2. 设计原则

### 2.1 统一「渠道」，但和 legacy 通知通道分家

**统一的是模型，不是文案。** 三层实体对所有 IM 一致：

```
渠道应用 channel_app        provider(feishu|wecom) + 凭据 + 启用开关   —— 平台级，一套
   │
渠道绑定 channel_binding    外部会话/用户 ↔ agent/room/user            —— 用户级，多条
   │
渠道身份 channel_identity   外部用户 ID ↔ 平台 user_id + trusted       —— 人级，多条
```

差异（验签算法、消息格式、token 获取、ID 类型、群能力）封装在 provider adapter 里，用 `ProviderSpec` 声明能力与凭据字段，前端表单由 spec 驱动。企微是第二个 adapter，不是第二套页面、第二套表。

**消息是事件，渠道是消费者。** 不新建一条「渠道推送」链路，而是复用 `event_delivery` 底座：

```
agent.reply / agent 消息事件
   │  planner 按事件类型 + 目标派生投递行
   ├─ consumer_kind=console    → 控制台会话（永远消费）
   └─ consumer_kind=feishu     → 命中的 channel_binding 行（0..N 条，受 reply_mode / notify 闸门）
                                  dispatcher 认领 → 发 HTTP → 回执（9f5e33a0 已落地）
```

因此「渠道配置面」只负责产生/维护**绑定**，不负责搬消息。console 与渠道是同一个事件的两个消费者，不是两套消息源；`reply_mode=off` 只挡渠道那一行，console 不受影响。

**legacy 四通道不并进来。** 它们是单向通知载体，没有入站/身份/绑定；硬并会让 `Channel` 枚举与 `CHANNEL_SPECS` 变成两种东西混在一起。前端分两块：`通知通道`（现有卡片）与 `渠道连接`（新页面）。一个 IM 渠道可以**同时**承担会话与通知（绑定行 `notify=true`，`dispatch.py:176` 已实现），但配置入口分开。

### 2.2 三层各自谁能改

| 层 | 谁配 | 入口 | 权限 | 理由 |
|---|---|---|---|---|
| 渠道应用（凭据/启用） | 平台管理员 | `/admin/channels` 渠道应用卡片 | 现有 `notification:*` 通配（`identity/domain/admin.py:76-84`） | 一个 app 服务所有用户，泄露影响全站 |
| 渠道绑定 | owner 自己；管理员可代配 | **agent 详情页「渠道」tab**（`/admin/agents/:id`、`/me/agents/:id`），不在 `/admin/channels` | owner: JWT + 归属校验；admin: `notification:notification:write` | 绑定是「这个 agent 连到哪个群/人」，按 agent 心智组织 |
| 渠道身份 | 配对码自动建；管理员可信任/解除 | `/admin/channels` 身份 tab | owner: 配对码；admin: `notification:notification:write` | 身份是平台级映射，不属于某个 agent |

**绑定入口为什么必须跟着 agent 走**：同一 owner 可能有多个 agent，每个 agent 要连不同的群；放在平台页需要先选 agent 再绑定，且页面上混着别人的 agent，权限与归属校验只能靠参数兜。放在 agent 详情页，`agent_id` 是路由上下文，归属校验天然成立，前端也不用做「目标搜索」。

不新增权限码。凭据写入要求 `principal.can("notification:*")`——`has_permission` 已支持段级通配（`identity/domain/admin.py:76-84`，通配判定在 `:81-83`），超管 `*` 自然通过，普通运营角色默认拿不到，升级时不会把凭据写权限误发给所有人。绑定写入口对 owner 走 JWT + `agent_owner` 归属校验（`channel_repository.py:166` 已有只读投影），对 admin 走 `notification:notification:write`。

### 2.3 状态模型

渠道应用三态，界面上必须能区分：

- `unconfigured`：关键凭据缺失 → 入站 503、dispatcher 不认领该 provider 的投递行。
- `configured`：凭据齐 → 入站可验签、出站可发；但可能 `disabled`。
- `enabled`：显式开关。`disabled` 时入站回 404（对外表现为「没有这个回调」），出站规划跳过并写 `skipped`/`gate=channel_disabled`。

来源 `source` 三值：`database`（主路径）/ `env`（本地开发兜底）/ `none`。**同一 provider 库里有行时以库为准**，env 不再覆盖；状态面据此显示「界面配置 / 环境变量兜底 / 未配置」。

绑定两态：`enabled` / `disabled`（解绑只置 false，不物删，保留审计与历史投递关联）。

### 2.4 明确不做

- **不引 `lark-oapi` / 企微 SDK**。现有手写协议层约 40 行、可完全单测（`feishu_callback.py:1-18` 的注释已写明理由）；引 SDK 会带一整条依赖树。
- **不做「每个用户一个飞书 app」**。平台一个 app、per-agent 绑定已经够；`channel_app.scope` 预留但不实现。
- **不在 `/admin/channels` 平台页写绑定**。该页只做应用凭据、身份与投递；绑定写入口固定在 agent 详情页（§4.2 / §6.2）。
- **不做密钥回显**。没有「查看密钥」按钮，没有明文接口，没有明文日志。
- **不做「跳过验签」开关**。测试只用平台自己的 challenge 和凭据校验接口。
- **不改 `channel_binding.reply_mode` 列名**。

---

## 3. 数据模型

### 3.1 新表 `channel_app`

一个 provider 一行（未来多 app 用 `scope` 扩展）。**这是凭据的主存储（B 口径）**；env 只在库里没有该 provider 行时被 `resolve()` 兜底读取，见 §5.2。

| 列 | 类型 | 说明 |
|---|---|---|
| `provider` | `varchar(32) PK` | `feishu` / `wecom`；与 `FEISHU_CHANNEL` 对齐（`domain/channels.py:44`） |
| `app_id` | `varchar(128) not null default ''` | 飞书 app_id / 企微 corp_id |
| `agent_id` | `varchar(64) not null default ''` | 企微 AgentId；飞书留空 |
| `secret_enc` | `text not null default ''` | Fernet 密文，`v1:` 前缀；飞书 app_secret / 企微 secret |
| `verification_token_enc` | `text not null default ''` | 飞书 Verification Token（企微为空） |
| `encrypt_key_enc` | `text not null default ''` | 飞书 Encrypt Key |
| `encoding_aes_key_enc` | `text not null default ''` | 企微 EncodingAESKey |
| `token_enc` | `text not null default ''` | 企微回调 Token |
| `enabled` | `boolean not null default true` | 渠道级开关 |
| `callback_override` | `varchar(255) not null default ''` | 反代/多域名时覆盖推导值，留空用 `public_base()` |
| `metadata` | `jsonb not null default '{}'` | 非敏感扩展 |
| `created_at` / `updated_at` | `timestamptz` | |
| `updated_by` | `varchar(64)` | `admin:{username}` |

为什么按 provider 建列而不是 `key/value` 表：凭据字段是有限、已知、需要分别加密与分别展示状态的；`key/value` 会让「哪些算 secret」变成运行时判断，容易漏。

### 3.2 新表 `channel_link_code`

解决「owner 不知道自己的 open_id / chat_id」。

| 列 | 类型 | 说明 |
|---|---|---|
| `code` | `varchar(12) PK` | 去掉 `0O1I` 的字母数字，大小写不敏感存储（统一大写） |
| `provider` | `varchar(32)` | |
| `user_id` | `uuid not null` | 发起人 |
| `target_kind` | `varchar(16)` | `agent` / `room` |
| `target_id` | `varchar(64)` | |
| `external_type` | `varchar(16)` | `chat`（群） / `user`（单聊） |
| `binding_id` | `bigint null` | 配对成功后回填，便于撤销 |
| `expires_at` | `timestamptz not null` | 默认 10 分钟 |
| `consumed_at` | `timestamptz null` | 一次性 |
| `created_at` | `timestamptz` | |

约束：`INDEX (provider, expires_at)`；`INDEX (user_id, created_at DESC)`。**配对码是短期 bearer secret，不落日志、不回传列表接口**（只创建时返回一次）。

### 3.3 `channel_binding` 增量

- 加 `created_by varchar(64) not null default ''`（`owner:{username}` / `admin:{username}`）——列表直接展示「谁配的」，不用联查审计。
- 加 `source varchar(16) not null default 'manual'`（`manual` / `code` / `inbound`）——区分手工代配与配对码自动建。
- 加索引 `ix_channel_binding_channel_target(channel, target_kind, target_id)`——管理端按目标反查。
- **加部分唯一索引** `ux_channel_binding_active_inbound`（见 §1.3）。
- 部分唯一索引 `ux_channel_binding_active_outbound(target_kind, target_id) WHERE enabled AND direction IN ('outbound','both')` **已存在**（`models.py:84`），不用新建——它正是「一个 agent 只有一条出站渠道」的落点，B 口径直接复用。

### 3.4 `channel_identity` 增量

- 加 `source varchar(16) not null default 'manual'`（`manual` / `code` / `inbound`）。
- 加 `created_at` 已有则复用；`trusted` 保持（`models.py:124-152`）。
- 唯一约束 `(channel, external_user_id)` 不变。

### 3.5 迁移

**迁移号坑（必须改）**：本文早期写的 `20261274_channel_config_surface.py` 与已落地的 `backend/alembic/versions/20261274_trade_rule.py` **同号**，同时存在会让 Alembic 链分叉。S2 建表时改用下一个可用号——按当前链头 `20261274_trade_rule` 取 **`20261275_channel_config_surface.py`**；开工前再 `ls backend/alembic/versions/ | tail` 确认链头没有被别的分支占用，被占就顺延，不要复用。

一个新迁移（只加不改）：建两张新表、给两张旧表加列与索引。数据回填不需要——现有绑定行 `created_by=''`、`source='manual'` 即可。

`channel_binding.target_id` 是文本、无外键，目标被删后绑定会悬空。设计上不做级联删除（历史审计要留），但在列表接口里解析目标名称时返回 `status: "dangling"`，出站时跳过并写 `skipped`/`gate=target_missing`。

---

## 4. 后端接口

所有新接口归 `notification` 领域（绑定挂在 agent 路径下，但用例与仓储都在 notification，不反向 import agent 领域）：

- 平台面：`backend/app/notification/api/channel_admin_routes.py`（S1 已有，S2 起扩展）
- per-agent 面：`backend/app/notification/api/channel_agent_routes.py`（新；管理端 `/admin/agents/{id}/channels` 与 owner 端 `/my/agents/{id}/channels` 共用用例，用两个 router 分别挂权限）
- 入站回调保持 `channel_routes.py`，只改凭据解析。

### 4.1 凭据解析器

`backend/app/notification/application/channel_apps.py` 的 `resolve()`（S1 已落地 env 分支，**保留复用**）在 S2 追加 database 分支：

```python
@dataclass(frozen=True)
class ResolvedApp:
    provider: str
    app_id: str
    agent_id: str
    secret: str                  # 明文只在进程内
    verification_token: str
    encrypt_key: str
    encoding_aes_key: str
    token: str
    enabled: bool
    source: str                  # "database" | "env" | "none"
    missing: tuple[str, ...]     # 缺哪些关键字段，用于 status 与 gap

async def resolve(session, provider) -> ResolvedApp
```

优先级 **database > env > none**（见 §5.2）：库里有该 provider 的行就用库，不再读 env；库里没有行时才读 env 兜底；两者都没有返回 `none` + `missing`。这样全局 `.env` 里的残留不会静默覆盖页面配置。`channel_routes.py:53` 的 `_adapter()`、`feishu_outbound.py:236` 与 `main.py:371-385` 的 dispatcher 挂载条件都改成调用它。

### 4.2 管理端端点

**平台面** `/api/v1/admin/channels`（需要管理员会话）：

| 方法 | 路径 | 用途 | 权限 | 分片 |
|---|---|---|---|---|
| GET | `/apps` | 列出 provider 状态（掩码、来源、回调 URL、健康） | `notification:notification:read` | S1 已落地，保留 |
| PUT | `/apps/{provider}` | 写凭据/启用；secret 字段缺省=保留 | `notification:*` | S2 |
| POST | `/apps/{provider}/import-env` | 把当前 env 值一次性加密入库（可选迁移工具） | `notification:*` | S2 |
| POST | `/apps/{provider}/test` | 校验凭据（飞书换 tenant_access_token / 企微换 access_token） | `notification:*` | S2 |
| GET | `/bindings` | 全量绑定只读总览，支持 `provider/target_kind/target_id/user_id/enabled` 过滤 | read | S1 已落地，保留 |
| GET | `/identities` | 列表，支持 `provider/user_id/trusted` | read | S1 已落地，保留 |
| PATCH | `/identities/{id}` | 改 `trusted` / `display_name` | write | S5 |
| DELETE | `/identities/{id}` | 解除身份映射 | write | S5 |
| GET | `/deliveries` | 投递列表 | read | S6 |
| POST | `/deliveries/{id}/retry` | 手动重投 | write | S6 |

**为什么绑定写接口不在这里**：`/admin/channels` 是平台面，一次操作要先选目标 agent，归属与越权校验只能靠请求体参数兜；B 口径把绑定定义为 per-agent 配置，写入口跟着 agent 详情页走（§4.3）。`GET /bindings` 保留为排障总览，行内「去配置」跳到对应 agent 详情页。

**per-agent 面**（管理端）`/api/v1/admin/agents/{agent_id}/channels`，S3/S4 落地：

| 方法 | 路径 | 用途 | 权限 |
|---|---|---|---|
| GET | `` | 该 agent 的绑定 + 可用 provider + 回调/配置状态 | `notification:notification:read` |
| POST | `/bindings` | 管理员代配：直接按 `external_id` 建绑定 | `notification:notification:write` |
| PATCH | `/bindings/{binding_id}` | 改镜像策略 / notify / 启用 / 外部名 | `notification:notification:write` |
| DELETE | `/bindings/{binding_id}` | 软解绑（`enabled=false`） | `notification:notification:write` |
| POST | `/bindings/{binding_id}/test` | 向该会话发一张测试卡片 | `notification:notification:write` |
| POST | `/link-codes` | 管理员替 owner 生成配对码 | `notification:notification:write` |

请求体关键字段（创建绑定，`agent_id` 来自路径，不再接受 `owner_user_id/target_id`）：

```jsonc
// POST /admin/agents/{agent_id}/channels/bindings
{
  "provider": "feishu",
  "external_type": "chat",          // chat | user
  "external_id": "oc_xxx",
  "external_name": "投研群",         // 可选，仅展示
  "direction": "both",
  "reply_mode": "mirror",           // mirror | mention_only | off
  "notify": false
}
```

```jsonc
// PUT /admin/channels/apps/feishu
{
  "app_id": "cli_xxx",
  "app_secret": "******",          // 省略=保留旧值；清空走 clear_secrets
  "clear_secrets": ["app_secret"],
  "verification_token": "...",
  "encrypt_key": "...",
  "enabled": true
}
```

**env 存在不再返回 409**：写库成功后以库为准，页面来源徽章显示「界面配置」；`import-env` 只是把 env 值复制进库的便利工具，不是必经步骤。

**房间绑定不在 S2–S6 范围**：B 口径的配置单位是 agent，「同一 agent 出站单选」由 `ux_channel_binding_active_outbound` 保证。`target_kind=room` 的写入入口随跨用户群聊一起做，本设计只保留表结构与只读总览；原 `GET /admin/rooms` 前置缺口随 room 写入口一起补，不阻塞 agent 绑定。

### 4.3 owner 端端点

前缀 `/api/v1/my/agents/{agent_id}/channels`，`UserDep`，全部做归属校验（`_owned_agent` 定义在 `identity/api/user_routes.py:1067`，`PUT /my/agents/{id}/web-access` 是同类 owner 写接口的现成范式，见 `:858-886`）：

| 方法 | 路径 | 用途 | 分片 |
|---|---|---|---|
| GET | `` | 该 agent 的绑定 + 可用 provider + 我的身份状态 | S4 |
| POST | `/link-codes` | 生成配对码 `{provider, external_type}` → `{code, expires_at, deep_link}` | S5 |
| DELETE | `/link-codes/{code}` | 撤销未使用的配对码 | S5 |
| PATCH | `/bindings/{binding_id}` | 改镜像策略 / notify / 启用 | S4 |
| DELETE | `/bindings/{binding_id}` | 软解绑 | S4 |

**owner 不开放「直接按 external_id 建绑定」。** 原始 `external_id` 只能由管理员在 agent 详情页代配；owner 走配对码——消息从哪个会话发来，就绑定哪个会话，不存在「填错 / 填别人的 chat_id」的路径。管理端与 owner 端复用同一套 application 用例，差别只在归属校验与「是否接受 external_id」。

### 4.4 配对流程（关键交互）

入口在 **agent 详情页的「渠道」tab**，不是平台渠道页：

```
owner 在 /me/agents/:id「渠道」tab 点「连接飞书」
  → POST /my/agents/{agent_id}/channels/link-codes  {provider, external_type}
  ← {code: "K7M4QP", expires_at, deep_link}
  → 页面显示码 + 「在飞书中打开」按钮
  → owner 在飞书里把码发给 bot（单聊或目标群）
  → 入站 HandleFeishuInbound 先做 pairing 识别：
       若文本命中未过期未消费的码
         → 校验发起人身份与该 agent 的归属
         → upsert channel_identity(trusted=true, source=code)
         → insert channel_binding(target_kind=agent, target_id={agent_id}, source=code, direction=both)
         → 回一条「已连接：<agent 名>」
       否则走现有身份/绑定判定
```

管理员在 `/admin/agents/{id}` 的同一 tab 可以做同样的事（生成码），也可以直接代配 `external_id`；两条路径写的是同一张 `channel_binding`。

约束：

- 配对码 **一次性**：消费时 `UPDATE ... WHERE consumed_at IS NULL AND expires_at > now()` 影响行数为 0 则视为无效，并发只成功一个。
- 同一个 `(provider, external_type, external_id)` 已有启用绑定 → 拒绝并回「已绑定到 <agent 名>，请先在对应 agent 详情页解绑」。一个外部会话不能同时喂两个 agent，否则入站消息归属不确定。
- 同一个 `target_kind='agent'` 的 target 已有启用出站绑定 → 再次创建返回 `ChannelBindingConflict`；页面提示「先解绑现有渠道」。agent 侧因此只有一条出站路径，`reply_mode`/`notify` 的语义不会因为多绑定而分裂。
- 配对码识别必须在现有身份判定**之前**，否则未建 identity 的消息会先被 `identity_unknown` 拒掉（`feishu_inbound.py:111`）。
- 暴力尝试限流：同一 `open_id` 每分钟最多 5 次失败，超限写审计并回固定文案。飞书回调 3 秒超时，配对码查询必须走单表主键、不联表。

### 4.5 应用层与文件落点

| 层 | 文件 | 内容 |
|---|---|---|
| domain | `notification/domain/channels.py` | S1 已加 `ProviderSpec` / `CredentialField` / 状态常量，保留；S2 追加错误 `ChannelBindingConflict`、`ChannelAppSecretMissing` |
| domain | `notification/domain/provider.py`（新，S6） | `ChannelProviderPort`：`spec` / `verify_credentials` / `send` / `decode_callback` |
| application | `notification/application/channel_apps.py` | S1 已有 `ResolvedApp` + `resolve()`（env 分支），保留并加 database 分支；S2 追加 `UpsertChannelApp`、`ImportEnvCredentials`、`TestChannelApp` |
| application | `notification/application/channel_admin.py` | S1 只读用例保留；S2 起只读面继续留在这里 |
| application | `notification/application/channel_bindings.py`（新，S3） | `CreateBinding`、`UpdateBinding`、`DisableBinding`、`ListBindings`、`IssueLinkCode`、`ConsumeLinkCode`；入参统一带 `agent_id` |
| application | `notification/application/channel_identities.py`（新，S5） | `UpsertIdentity`、`SetTrusted`、`UnlinkIdentity` |
| infrastructure | `notification/infrastructure/channel_app_repository.py`（新，S2） | 读写 `channel_app`，加解密 |
| infrastructure | `notification/infrastructure/channel_repository.py` | 追加写方法（保持现有读方法签名不变） |
| infrastructure | `notification/infrastructure/secret_box.py`（新，S2） | Fernet 封装、`v1:` 版本前缀、密钥缺失报错 |
| api | `notification/api/channel_admin_routes.py` | S1 已有 4 个只读端点，保留；S2 追加 app 写与 test |
| api | `notification/api/channel_agent_routes.py`（新，S3/S4） | `/admin/agents/{agent_id}/channels/*` 与 `/my/agents/{agent_id}/channels/*` 两组 router，共用用例 |
| api | `notification/api/channel_routes.py` | `_adapter()` 改用 resolver；新增 `/channels/wecom/events`（S6） |
| api | `notification/api/admin_routes.py` | 保留 `GET /notifications/channels`（legacy 四通道），不混入新渠道 |
| 前端 | `frontend/src/pages/admin/AdminAgentsPage.tsx` | `AdminAgentDetailPage` 的 Tabs 增加「渠道」，S3 写绑定、S5 出配对码 |
| 前端 | `frontend/src/pages/AgentDetailPage.tsx` | owner 端 `/me/agents/:id` 增加「渠道」卡片，S4 |

### 4.6 审计

新增 action（`backend/app/shared/audit/actions.py` 追加，沿用 `channel.*` 命名）：

| action | 触发 | detail（不含密钥） |
|---|---|---|
| `channel.app.update` | 凭据/启用变更 | `changed_fields: ["app_secret"]`、`before_source`、`after_source`（`database`/`env`/`none`） |
| `channel.app.import_env` | env → DB 迁移 | `fields` 列表 |
| `channel.app.test` | 凭据校验 | `ok`、`error_code` |
| `channel.bind` | 新建绑定 | `agent_id/provider/external_type/target_kind/target_id` |
| `channel.unbind` | 软解绑 | `binding_id/agent_id` |
| `channel.binding.update` | 改方向/镜像策略/notify | `before`/`after` 只含非敏感字段 |
| `channel.identity.link` | 配对码建立身份 | `provider/user_id`（**不含 open_id 明文？** 见 §5.4：审计需要可追溯，open_id 不是密钥，保留） |
| `channel.identity.trust` | 信任变更 | `before/after` |

不新增事件类型。凭据/绑定变更不需要走事件中枢；如果后续要做「渠道状态变更通知 owner」，再在 `event-catalog.md` 加类型，本设计不预埋。

---

## 5. 密钥安全

### 5.1 威胁模型

要防的是：数据库备份泄露、日志/审计泄露、接口响应被前端或代理缓存、管理员越权读取、回调伪造。不防：拥有服务器 root 的攻击者（能读进程内存与环境变量，任何方案都挡不住）。

### 5.2 存储：加密入库为主，env 只作本地兜底（B 口径，owner 已拍板）

规范冲突与裁决：`docs/config-and-decoupling.md:68-82` 把密钥归为 ① 类配置，只进环境变量、不入库。owner 2026-12-06 明确渠道凭据走「admin 页面配置 + 加密入库」，这是对「渠道 app 凭据」这一类配置的**显式例外**；`config-and-decoupling.md` 在 S2 同步补一段例外说明（写清哪一类、为什么）。主密钥 `CHANNEL_SECRET_KEY` 仍走 env，不入库。

- **DB 是主路径**：`PUT /admin/channels/apps/{provider}` 写库即生效，不需要改 `.env`、不需要重启。页面来源徽章显示「界面配置」。
- **env 只兜底**：库里没有该 provider 的行时才读 env（本地开发、未迁移的旧部署）。页面来源徽章显示「环境变量」，并给一个「导入到界面」按钮（`import-env`），导入后以库为准。
- **不静默覆盖**：库里有行时，即使 env 仍有旧值也不读 env。写库成功后行为可预期，不会出现「界面改了没生效」。
- **密钥随备份扩散**：这是入库方案的已知代价，已在 §5.1 威胁模型中列为防护目标——备份泄露时密文仍受主密钥保护，主密钥不进备份。
- **缺失不降级**：`CHANNEL_SECRET_KEY` 缺失时 `secret_box` 直接报错，`resolve()` 返回 `unconfigured` + `gap="channel secret key missing"`，不静默写明文。

`resolve()` 的优先级固定为 **database > env > none**；`import-env` 是一次性便利工具，不是必经步骤。

加密实现：

```
plaintext  → Fernet(key).encrypt()  → "v1:" + base64 token  → 存 text 列
读取        → 校验前缀 v1: → decrypt → 仅进程内使用，不缓存到全局
```

`cryptography>=43` 已在依赖里（`backend/pyproject.toml:23`），Fernet 无需新增依赖。

如果 owner 决定坚持 A（密钥绝不入库），则本设计的 S2 退化为「配置向导 + 状态检测 + 一键复制回调 URL」，写接口全部取消，owner 仍需改 `.env`。**这一点必须在开工前定，否则 S2–S4 全部返工。**

### 5.3 回显规则

接口只返回：

```jsonc
{
  "provider": "feishu",
  "app_id": "cli_a1b2****",       // 前 6 + 后 4，中间固定 4 个 *
  "has_secret": true,
  "secret_hint": "****9f2c",       // 仅末 4 位
  "has_verification_token": true,
  "has_encrypt_key": true,
  "source": "database",            // database | env | none
  "enabled": true,
  "configured": true,
  "callback_url": "https://arena.example.com/api/v1/channels/feishu/events",
  "missing": []
}
```

- 没有 `GET /apps/{provider}/secret` 这种接口，也不做「点击显示」。
- `app_id` 不是密钥，但仍掩码，避免截图泄露整套配置。
- 前端表单：secret 输入框 `type=password`、`autoComplete="new-password"`、留空表示「不修改」；保存后清空本地 state，不写 localStorage。
- 响应头加 `Cache-Control: no-store`。

### 5.4 日志与审计

- `secret_box` 只接收/返回 ciphertext 或进程内明文，不打印。
- structlog 全局 redaction 列表加 `app_secret` / `verification_token` / `encrypt_key` / `encoding_aes_key` / `token` / `secret`（键名匹配）。
- 审计 `detail` 只记字段名（`changed_fields`），不记值。
- 异常信息里不能带请求体；`ChannelAppSecretMissing` 只回「缺少主密钥」这一事实，不回 env 值。
- `open_id` / `chat_id` / `userid` 不是密钥，允许进审计与列表（排障需要）；但**配对码是 bearer secret**，不落日志、不进审计 detail。

### 5.5 轮换与吊销

- 轮换：`PUT /apps/{provider}` 覆盖 `secret` 即可，写后立即生效（resolver 每次请求读库/短 TTL 缓存，不常驻进程启动时快照）。
- 吊销：`enabled=false` → 入站 404、出站跳过；再加 `DELETE /apps/{provider}`（可选）清空密文。
- 主密钥轮换：`CHANNEL_SECRET_KEY_OLD` 参与解密尝试，启动时后台任务把所有 `v1:` 重加密为 `v2:`，完成后删除旧键。第一版可只留文档流程，不做自动重加密。
- 泄露响应：停用渠道 → 在飞书/企微后台重置 secret 与 encrypt key → 平台重新写入 → 审计留痕。

### 5.6 验签不可绕过

- 入站仍严格按 `FeishuAppConfig.signature_of` 校验（`feishu_callback.py:1-18`），`configured` 要求 token 或 encrypt key 至少一个；未配置直接 503，不返回 200。
- 新增渠道级 `enabled` 不参与验签判定：`enabled=false` 在验签**之后**返回 404，避免「关掉开关等于跳过验签」的误解。
- 不提供 `skip_signature` 配置项；测试接口用平台 API 自校验，不需要伪造回调。

---

## 6. 前端

三个入口，各管一层，不重叠：**平台页配应用凭据**、**agent 管理页配这个 agent 的绑定**、**owner 端给这个 agent 配对**。

### 6.1 平台页 `/admin/channels`（应用凭据）

`frontend/src/pages/admin/AdminChannelsPage.tsx`（S1 已有只读页，**保留复用**），路由 `/admin/channels`，导航项进 `ADMIN_NAV`（`frontend/src/components/admin/admin-nav.ts`）的「运营」组。页面职责收窄为「平台级」：

```ts
{ to: "/admin/channels", label: "渠道连接", icon: Link2, slice: "渠道",
  description: "飞书 / 企微应用凭据与投递状态。绑定在 agent 详情页配置。", plans: [...] }
```

页面结构：

1. **渠道应用卡片**（每个 provider 一张）：状态点 + 启用 Switch、`app_id` 掩码、来源徽章（界面配置 / 环境变量 / 未配置）、回调 URL 复制、「编辑凭据」Dialog（`ProviderSpec.credential_fields` 驱动，secret 留空=不改）、「测试连接」。
   - env 兜底来源时多一个「导入到界面」按钮，点击后写库、刷新来源徽章。
2. **Tabs：绑定总览 / 身份 / 投递**。
   - 绑定总览：只读 Table，列 `渠道 / 外部会话 / Agent / 方向 / 镜像策略 / 状态 / 操作`；行操作只有「去配置」→ 跳 `/admin/agents/{target_id}?tab=channels`。**没有「新建绑定」按钮**。
   - 身份：Table `渠道 / 外部用户 / 平台用户 / 可信 / 来源 / 操作`；未可信行给「信任」（S5）。
   - 投递：失败重试（S6）。

### 6.2 agent 管理页「渠道」tab（绑定配置入口）

`frontend/src/pages/admin/AdminAgentsPage.tsx` 的 `AdminAgentDetailPage`（`/admin/agents/:id`）Tabs 追加 `channels`，插在 `subscriptions` 之后、`apikeys` 之前（同属「这个 agent 对外连接」的配置）。tab 内容：

1. **已绑定渠道列表**：每行 `渠道 · 外部会话名 · 镜像策略 · 通知` + 启用 Switch + 「编辑」「发测试消息」「解绑」。空态一句「尚未连接渠道」+ 主按钮「连接飞书」（渠道未配置时按钮禁用并提示「管理员尚未配置飞书」）。
2. **「连接飞书」Dialog**，两种方式二选一（Tabs）：
   - **配对码**（默认）：选外部类型（单聊 / 群）→ 生成 → 大字显示 6 位码 + 复制 + `deep_link` + 倒计时；一行小字「把码发给机器人」。
   - **直接填写**（管理员代配）：`external_id` + `external_name` + 方向 + `reply_mode` + `notify`。external_id 不给自动补全（平台没有目录接口），placeholder 写明格式（飞书 `oc_` 群 / `ou_` 用户）。
3. **编辑绑定 Dialog**：`reply_mode`（mirror / mention_only / off）、`notify` Switch、`external_name`、启用状态。**不提供改 external_id**——换会话请解绑重配。
4. 顶部一行只读状态：`飞书已配置 / 未配置`、回调 URL 摘要，配错凭据时给「去平台页配置」链接。

### 6.3 owner 端 `/me/agents/:id`「渠道」卡片

位置：`frontend/src/pages/AgentDetailPage.tsx` 增加一张「渠道」卡片（与控制台设置同级）。owner 的心智是「这个 agent 连到哪」，不是「平台有哪些渠道」。

- 已连接列表：`飞书 · 投研群 · 镜像` + 启用 Switch + 解绑。
- 「连接飞书」→ Dialog：选单聊/群 → 生成配对码（**不给填 external_id**）。
- 配对码展示：6 位码大字 + 复制 + 「在飞书中打开」`deep_link` + 倒计时；下方「把码发给机器人」——不写会做错动作的允许文案（frontend/CLAUDE.md §0.1）。
- 已配置但无绑定 → 空态一句话 + 一个按钮；渠道未配置 → 不展示入口，显示「管理员尚未配置飞书」。

### 6.4 数据获取

- 全部走 TanStack Query；`useMutation` 成功后 `invalidateQueries` 对应 key。
- 新 API 封装进 `frontend/src/lib/admin-api.ts`（管理端）与 `frontend/src/lib/channel-queries.ts`（owner 端 + 类型），不散落 `fetch`。
- 类型：`ChannelProviderStatus`、`ChannelBinding`、`ChannelIdentity`、`ChannelDelivery`、`LinkCode`，与后端字段逐字对齐（`docs/standards/` 要求）。

### 6.5 交互取舍

- **平台页不写绑定、agent 页不写凭据**：归属校验与操作心智各自收敛，避免「在平台页选了 agent A、实际写进 B」这类路径。
- **不在列表里直接编辑 external_id**：它是绑定的锚点，改它等于换绑定；要换就解绑重配（确认框写清「会停止向原会话推送」）。
- **停用是 Switch，不是删除按钮**：解绑是软删，恢复成本低；身份表的「解除映射」才需要确认框。
- **密钥表单不做「显示」**：没有 eye 图标。留空=不改写在 placeholder 里（「留空表示不修改」），不额外加说明段。
- **不显示 verification_token / encrypt_key 的值**，只显示 `已设置 / 未设置` 与末 4 位。

---

## 7. 飞书平台侧步骤（写进页面上的「配置指引」，折叠展示）

1. 打开 [飞书开放平台](https://open.feishu.cn/) → 开发者后台 → 创建**企业自建应用**。
2. 「添加应用能力」→ 开启**机器人**。
3. 「权限管理」开通：
   - `im:message`（获取与发送单聊、群组消息）
   - `im:message.group_at_msg:readonly`（接收群里 @ 机器人的消息；只开 `im:message` 时群内 @ 可能收不到）
   - `im:message:send_as_bot`（以应用身份发消息）
   - `im:chat:readonly`（读群信息，可选）
   - `im:resource`（下载图片/文件；Phase 1 不支持附件，可不加）
4. 「事件与回调」→ 订阅方式选**将事件发送至开发者服务器** → 请求地址填页面复制出来的 `https://<public>/api/v1/channels/feishu/events`。
5. 添加事件 `im.message.receive_v1`（接收消息）。
6. 「加密策略」设置 **Verification Token** 与 **Encrypt Key**（至少一个，建议都设），填进平台配置页。
   - 平台未配置时回调返回 503，飞书侧保存 URL 会失败——**顺序是先配平台、再回飞书点保存**。
7. 「版本管理与发布」→ 创建版本 → 申请发布 → 企业管理员审核。
8. 「可用范围」选全员或指定成员。
9. 把机器人拉进目标群（群设置 → 群机器人 → 添加）；单聊直接搜应用名。
10. 在群里 **@机器人** 才会收到消息（飞书群默认只推 @ 事件）；单聊直接发。

排障要点：飞书要求 3 秒内返回 200，超时会重试（平台靠 `dedupe_key` 去重）；公网证书必须有效；企业自建应用审核可能需要管理员配合。

---

## 8. 企微侧步骤与能力边界

### 8.1 平台侧

1. 企业微信管理后台 → 应用管理 → 自建 → 创建应用。
2. 记录 **CorpID**（我的企业 → 企业信息）、**AgentId**、**Secret**（应用详情）。
3. 应用 → 接收消息 → 设置 API 接收：URL `https://<public>/api/v1/channels/wecom/events`、**Token**、**EncodingAESKey**（43 字符）。保存时企微会发 GET `echostr` 校验，平台需已配置好。
4. 「企业可信 IP」加入服务器出口 IP，否则调发送接口报 `60020`。
5. 设置应用可见范围（部门/成员）。

### 8.2 能力边界（必须在设计里说清，不能照飞书的预期承诺）

| 能力 | 飞书 | 企微自建应用 |
|---|---|---|
| 单聊入站 | ✓ | ✓（回调 `MsgType=text`，`FromUserName=userid`） |
| 群聊入站 | ✓（@机器人） | **✗** 自建应用回调不覆盖群消息；需「智能机器人」或会话存档 |
| 单聊出站 | ✓ | ✓ `message/send` |
| 群聊出站 | ✓ | ✓ `appchat/send`（需先建 chatid）或群机器人 webhook（仅发） |
| 身份 ID | `open_id` | `userid` |
| 回调协议 | JSON + sha256 签名 + AES-CBC | XML + msg_signature + AES-CBC（EncodingAESKey） |
| token | tenant_access_token（2h） | access_token（2h，需缓存） |

因此企微 v1 的范围是：**单聊双向 + 群出站**。群入站明确记为 gap，等「智能机器人」适配器（回调协议不同，作为第三个 adapter 或 wecom 的第二个 mode）。这一点如果不在设计里写死，实现片会按飞书的预期做出一个「群里 @ 没反应」的功能。

### 8.3 统一抽象是否成立

成立的部分：三层实体、配对码、凭据表单、状态展示、绑定管理、投递账本——全部与 provider 无关。

不成立、必须 adapter 化的部分：回调解码（JSON vs XML）、签名算法、token 获取与缓存、发送 API 形状、群能力差异。

`ProviderSpec` 用能力位声明差异，前端据此禁用不支持的选项：

```python
ProviderSpec(
    provider="wecom",
    label="企业微信",
    callback_path="/api/v1/channels/wecom/events",
    credential_fields=(corp_id, agent_id, secret, token, encoding_aes_key),
    supports=frozenset({"direct_inbound", "direct_outbound", "room_outbound", "notify"}),
    # 无 "room_inbound"
)
```

绑定表单在 `target_kind=room` 且 `direction` 含 `inbound` 时，按 `supports` 禁用并提示「企微暂不支持群内入站」。

---

## 9. 分片方案（B 口径）

每片一个 worker，可独立派工；每片结束都要过 `python scripts/check_docs.py`（0 error 0 warning）与自己那片的后端/前端门禁。

### S0 · 契约与术语（已落地，需按 B 口径修订）

- 已落地（a7fbf6bc）：`docs/glossary.md`、`docs/data-model.md`、`docs/admin-console.md`、`docs/api-reference.md`、`docs/event-catalog.md`、`docs/config-and-decoupling.md`、`docs/changelog.md`。
- **待修订**（不单独开片，随 S2/S3 同步）：`docs/config-and-decoupling.md` 密钥例外改成「渠道 app 凭据入库是显式例外」而不是「env 优先」；`docs/admin-console.md` 的绑定写接口从 `/admin/channels/bindings` 改到 `/admin/agents/{id}/channels/bindings`；`docs/api-reference.md` 的 owner 路径从 `/me/channels/*` 改到 `/my/agents/{id}/channels/*`；术语「渠道绑定」补一句「per-agent 配置」。
- 门禁：`python scripts/check_docs.py`；`(cd backend && python -m scripts.check_changelog_monotonic)`。

### S1 · 只读状态面（已落地，保留复用）

- 后端（ce4cfe38）：`ProviderSpec` / `CredentialField`、`ResolvedApp` + `resolve()` env 分支、`GET /admin/channels/apps|bindings|identities|status`、回调 URL 推导。
- 前端：`/admin/channels` 只读页 + 导航 + 复制回调 URL；绑定/身份两张表（绑定表 S3 改为只读总览 +「去配置」）。
- **保留复用**，不推翻。S2 只在 `resolve()` 里加 database 分支，S3 给平台页绑定表加跳转。

### S2 · 建表与凭据入库

- 迁移：`backend/alembic/versions/20261275_channel_config_surface.py`（**先确认链头，见 §3.5**）建 `channel_app`、`channel_link_code`，给 `channel_binding` 加 `created_by/source`，加索引。
- 后端：`secret_box`（Fernet + `v1:` 前缀）、`channel_app_repository`、`UpsertChannelApp` / `ImportEnvCredentials` / `TestChannelApp`；`PUT /admin/channels/apps/{provider}`、`POST .../import-env`、`POST .../test`；`resolve()` 加 database 分支（DB > env > none）；`main.py` 的 dispatcher 挂载条件从 env 非空改为 resolver `configured`。
- 前端：平台页「编辑凭据」Dialog、启用 Switch、来源徽章、导入到界面。
- 门禁：单测（密文不含明文、缺主密钥报错、DB 优先于 env、审计 detail 无值）、`pytest`、`npm run typecheck`。
- 依赖：S1。

### S3 · 绑定写接口与 agent 管理页

- 后端：`CreateBinding` / `UpdateBinding` / `DisableBinding` / `ListAgentBindings`，入参统一带 `agent_id`；`/api/v1/admin/agents/{agent_id}/channels` 的 GET/POST/PATCH/DELETE/test；平台 `GET /bindings` 改为只读总览。软删、冲突 `ChannelBindingConflict`、目标悬空标识。
- 前端：`AdminAgentDetailPage` 增加「渠道」tab（已绑定列表、连接 Dialog、编辑 Dialog、解绑）；`/admin/channels` 绑定表行加「去配置」跳转，去掉「新建绑定」。
- 门禁：并发建同会话绑定只成功一条（唯一索引）、同一 agent 只能有一条启用出站绑定、越权 404、审计断言、`npm run typecheck`。
- 依赖：S2（凭据没配时「发测试消息」置灰，但建绑定不阻塞）。
- **已落地（2026-12-06）**：`notification/application/channel_bindings.py`（四个用例 + `binding_item` 掩码）、`notification/api/channel_agent_routes.py`（GET / POST /bindings / PATCH /bindings/{id} / DELETE /bindings/{id}）、`channel_repository.py` 追加 `binding` / `enabled_external_binding` / `deactivate_outbound` / `create_binding` / `update_binding` / `agent_exists`；前端 `AdminAgentChannelsTab.tsx` + agent 详情「渠道」tab + 平台绑定表「去配置」；审计 `channel.bind` / `channel.unbind` / `channel.binding.update`。**两处与本节原口径的偏离**：① 凭据没配全时**建绑定直接 409** `channel.provider_unconfigured`（原写「不阻塞」，但那样会配出一条永远收不到消息的绑定；页面同时置灰并链到 `/admin/channels`）；② 请求体用 `target_type(user/group)`，`external_type`（user/chat）、`target_kind`、`owner_user_id`、`direction` 由后端推导，不接受前端传入（方向按 provider 能力：企微无 `room_inbound`，群绑定落 `outbound`）。`/test` 未实现（出站归 S6）。

### S4 · owner 自助配对

- 后端：`/api/v1/my/agents/{agent_id}/channels` 的 GET、`POST /link-codes`、`DELETE /link-codes/{code}`、`PATCH/DELETE /bindings/{binding_id}`；归属校验复用 `_owned_agent`；owner 不接受 external_id。
- 前端：`AgentDetailPage`「渠道」卡片、配对码 Dialog（大字 + 复制 + `deep_link` + 倒计时）、已连接列表、解绑确认。
- 门禁：未归属 agent 403/404、owner 传 external_id 被拒、`npm run build`。
- 依赖：S3。

### S5 · 配对码消费与身份

- 后端：`IssueLinkCode` / `ConsumeLinkCode`；入站 `HandleFeishuInbound` 在身份判定**之前**识别配对码；`upsert channel_identity(trusted=true, source=code)` + 建绑定；一次性消费、TTL、限流；审计 `channel.identity.link`；管理端身份信任/解除。
- 前端：无新页面；配对码成功后在 S4 卡片上刷新出绑定。
- 门禁：配对码 TTL/一次性/并发消费只成功一次、未配对消息仍走原拒绝路径、非法码限流、审计断言。
- 依赖：S4。

### S6 · 出站接 binding、观测与企微端到端

- 后端：复核 `event_delivery` fan-out——agent 消息事件同时派生 console 行与绑定渠道行，`reply_mode` / `notify` 闸门按 binding 生效（底座已实现，补 per-agent 绑定的回归测试）；`GET /admin/channels/deliveries`、`POST /deliveries/{id}/retry`；企微 `wecom_callback.py` / `wecom_outbound.py` / `/channels/wecom/events` / spec 注册。
- 前端：投递 Tab、失败重试、渠道卡片健康徽章；凭据表单与能力位自动生效。
- 门禁：fan-out 不重复投递（同一事件 console + channel 各一行）、`reply_mode=off` 产生 `skipped/gate=reply_mode`、重试幂等；企微签名/解密单测、token 刷新；飞书 + 企微真实端到端各一条（需 owner 提供 app / corp）。
- 依赖：S5（企微适配器可与 S5 并行，端到端必须在其后）。

依赖图：

```
S0 ── S1 ── S2 ── S3 ── S4 ── S5 ── S6
                        └── S6（企微适配器可提前并行）
```

---

## 10. 风险与未决

1. **S0 已落地文档与 B 口径不一致。** `docs/admin-console.md` / `api-reference.md` / `config-and-decoupling.md` 目前写的是 env 优先与平台页绑定写；S2/S3 合入时必须同步改，否则 `check_docs.py` 不红但前端会照旧契约实现。本设计文档是唯一权威，冲突以本文为准。
2. **飞书端到端只能靠真实 app 验证。** 单测能覆盖验签/解密/配对码，但「飞书后台能保存回调 URL」「群里 @ 能收到」必须有一个已发布的企业自建应用。建议 S2 结束就申请一个测试 app，别等到 S6。
3. **`public_base_url` 未配置时回调 URL 可能是内网地址**（`backend/app/shared/kernel/base_url.py:22-34` 从请求推断）。管理端必须把这一点显示成 warning，否则 owner 会把 `http://127.0.0.1:8700/...` 填进飞书后台。
4. **入站唯一索引是行为变更。** 补 `ux_channel_binding_active_inbound` 之前要先查生产库有没有重复的启用 inbound 绑定；有的话迁移会失败，需要先出清理脚本（保留最早一条，其余置 `enabled=false` 并写审计）。
5. **企微群入站不是配置问题，是平台能力问题。** 不能靠适配器硬做；第一版明确不支持，UI 按 `supports` 禁用。
6. **多实例部署**：`CHANNEL_SECRET_KEY` 必须各实例一致；access_token 缓存与配对码限流目前只能进程内（Redis 未接，`backend/CLAUDE.md` §9），多 worker 下会重复换 token、限流不严格。单进程部署不受影响。
7. **迁移号冲突**：设计早期写的 `20261274_channel_config_surface` 与 `20261274_trade_rule` 同号。S2 必须用 `20261275`（或开工时链头的下一个号），否则 Alembic 链分叉、`upgrade head` 随机选一支。
8. **房间绑定不在本设计范围**：`target_kind=room` 的写入口与 `GET /admin/rooms` 前置缺口留给跨用户群聊，不阻塞 agent 绑定；表结构保留，总览可见。
9. **配对码处理在 3 秒回调预算内。** 只能做单表主键查询；不要在这个路径里做审计联查或事件发布。
10. **`target_id` 是文本、无外键**：目标删除后绑定悬空，列表要能显示 `dangling`，出站要 `skipped/target_missing`，否则会反复失败重试。
11. **权限粒度**：凭据写入用 `notification:*` 通配，现有角色如果有 `notification:notification:*` 会一并获得。若 owner 要求更细，S2 再引入 `notification:channel:write` 并做角色迁移（会增加一片）。
12. **同一外部会话全局唯一绑定**：如果以后要「一个群同时喂多个 agent」，需要把唯一索引改成 per-agent；当前 B 口径不支持，不要在 S3 偷偷放宽。

---

## 11. 验收清单（整个配置面完成时）

- [ ] 管理员在 `/admin/channels` 填入飞书 app_id/secret/token/encrypt_key，看到 `configured=true` 与来源「界面配置」；重启后仍生效（证明读库而非 env）。
- [ ] 页面复制出的回调 URL 填进飞书后台，保存成功；飞书发来 challenge 时平台返回正确响应。
- [ ] 管理员在 `/admin/agents/{id}` 的「渠道」tab 建绑定（或 owner 在 `/me/agents/{id}` 用配对码），在飞书单聊/群里 @ 机器人，agent 收到指令并回复。
- [ ] 同一条 agent 消息事件在 `event_delivery` 同时派生 console 行与渠道行；console 不受渠道绑定状态影响。
- [ ] 改 `reply_mode=off` 后不再推送，`event_delivery` 出现 `skipped/gate=reply_mode`；改回 `mirror` 恢复。
- [ ] 停用渠道后入站 404、出站跳过；重新启用恢复。
- [ ] 所有接口响应、页面网络面板、日志、审计 detail 中都不出现 `app_secret` / `verification_token` / `encrypt_key` / `encoding_aes_key` / 配对码明文。
- [ ] 每次凭据/绑定/身份变更都能在审计日志按 `channel.*` 查到，detail 不含密钥。
- [ ] `python scripts/check_docs.py` 0 error 0 warning；`backend` pytest、`frontend` typecheck/build 通过。

---

## 12. 落地记录（S5，2026-12-06）

S5 按本文 §3.2 / §4.2–§4.6 落地，实现时定下三处与正文措辞不同、但符合本文约束的选择：

1. **码生成用 `secrets.choice`，不用 `secrets.token_urlsafe`。** §3.2 与 `docs/glossary.md` 要求「12 位、去 `0O1I`、统一大写」；
   `token_urlsafe` 的字母表含 `-`/`_` 且大小写敏感，两者不可能同时满足。改从
   `23456789ABCDEFGHJKLMNPQRSTUVWXYZ` 取 12 位（`channel_identities._generate_code`），熵约 59 bit，
   10 分钟窗口 + 5 次/分钟限流下足够。**不要为了「看起来更随机」改回 token_urlsafe**，那会让用户在 IM 里输入小写码时对不上。
2. **配对路径的拒绝一律走 `InboundRejected`（403），不回 409。** §4.4 写「已有绑定 → ChannelBindingConflict」，但这条路径的调用方是 IM 平台，
   409 会被当成「平台故障」触发重试；改成入站拒收（detail.reason 区分 `chat_bound_elsewhere` / `target_already_bound` / `identity_conflict`），
   飞书端不回执、不重试。REST 写面（S3/S4）仍用 409。
3. **单聊绑定按 `external_type=user` + `open_id` 存，入站查询补了 user 分支。** S4 建的单聊绑定就是 user/open_id，但 `HandleFeishuInbound`
   只按 `chat_id` 查，导致单聊消息永远 `chat_unbound`。S5 在 p2p 消息上追加一次 `bindings_for("user", sender_open_id)` 合并，
   是修缺口不是新增能力；配对码建的单聊绑定也走同一口径。

另外两条已知边界（不是缺陷，写进 `docs/roadmap.md` 缺口表）：

- **限流是进程内的**（`_PAIRING_FAILURES`，Redis 未接）：多 worker 部署时每个进程各自计数，最坏放大 N 倍；单进程部署（当前默认）不受影响。
- **配对成功回执是尽力而为**：`FeishuClient.send_text` 失败只记 warning，不影响配对结果；用户侧下一次发消息即可看到 agent 回复。

一次性消费靠单条 `UPDATE ... WHERE consumed_at IS NULL AND expires_at > now() RETURNING`，并发下只有一个请求能拿到行（`test_channel_link_code.py` 钉住 SQL 形状）。
