---
title: 渠道连接配置面（飞书 / 企微）：从只读状态到 owner 可配置
aliases: [channel-config-surface, 渠道配置面, 飞书配置, 企微接入, 渠道应用, 渠道绑定管理, 配对码, channel_app]
status: draft
updated: 2026-12-06
tags: [domain/notification, domain/agent, doc/design]
code_anchor: [backend/app/notification/domain/channels.py, backend/app/notification/infrastructure/channel_repository.py, backend/app/notification/infrastructure/models.py, backend/app/notification/application/admin.py, backend/app/notification/application/feishu_inbound.py, backend/app/notification/application/channels.py, backend/app/notification/application/dispatch.py, backend/app/notification/api/admin_routes.py, backend/app/notification/api/channel_routes.py, backend/app/notification/infrastructure/feishu_outbound.py, backend/app/notification/infrastructure/feishu_callback.py, backend/app/core/config.py, backend/app/identity/api/user_routes.py, backend/app/agent/api/rooms_routes.py, backend/app/main.py, frontend/src/pages/admin/AdminNotificationsPage.tsx, frontend/src/lib/admin-api.ts, frontend/src/components/admin/admin-nav.ts]
---

# 渠道连接配置面（飞书 / 企微）：从只读状态到 owner 可配置

## 0. 一句话与结论

**飞书的消息链路已经通了，缺的是配置链路：凭据只能改 `.env`，绑定只能写 SQL，前端只能看到四个与飞书无关的 legacy 通道。**

本设计把「渠道应用（平台级凭据） / 渠道绑定（外部会话 ↔ 平台目标） / 渠道身份（外部用户 ↔ 平台用户）」三层配置补成 owner 可闭环的配置面，并用一套 provider 抽象让企微成为第二个实现，而不是第二套代码。

三条判断：

1. **不改消息链路。** 配置面只写 `channel_app` / `channel_binding` / `channel_identity` / `channel_link_code` 四张表；入站出站逻辑保持现状，唯一改动是把凭证来源从直接读 `settings.*` 换成 `ChannelAppResolver`。
2. **先补「可看」，再补「可写」。** 现状连真实状态都看不到——`GET /admin/notifications/channels` 根本不返回飞书（`backend/app/notification/application/admin.py:226-252`），owner 无法判断「没配好」还是「配好了但没人绑」。先做状态聚合页，再开放写。
3. **密钥只写不回读。** 但「凭据入库还是只放 env」与现有配置规范（`docs/config-and-decoupling.md:68-82`：密钥属于 ① 类，只进环境变量、不入库）直接冲突，需要 owner 拍板；建议方案见 §5.2。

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

### 1.1 凭据：平台级、只读、进程启动时决定一切

飞书四个凭据是 `Settings` 字段（`backend/app/core/config.py:319-322`），读取点有两处：

- 入站验签：`channel_routes.py:53` 的 `_adapter()` 用 `settings.feishu_app_id / verification_token / encrypt_key / signature_tolerance_seconds` 构造 `FeishuAppConfig`。未配置时抛 `ChannelNotConfigured` → 503，**不假装 401 验签过**（`backend/app/notification/domain/channels.py:169`）。
- 出站发消息：`FeishuReplySender` 从 `settings.feishu_app_id / feishu_app_secret / feishu_api_base` 构造 `FeishuClient`（`backend/app/notification/infrastructure/feishu_outbound.py:236-245`），handler 在 import 时注册（`:315`）。

`backend/app/main.py:370` 还有一道隐式开关：`if settings.feishu_app_id and settings.feishu_app_secret:` 才挂 `delivery-dispatch` 定时任务。所以「凭据不齐」的表现是**投递行停在 `delivered` 永远不发**，而不是报错——运维只能从「没收到」倒推。

结论：凭据是平台级单例、无租户维度、无热更新、无来源标识、无脱敏读取接口。

对比 `agent.allow_web` 那套：它走配置中心 `ConfigEntry`（`backend/app/shared/infra/models.py:50-65` + `backend/app/agent/infrastructure/web_gate.py:31/59`），`(key, scope)` 唯一、热更新、审计、可回滚。飞书凭据**不能照抄这套**，因为它是 `docs/config-and-decoupling.md:68-82` 定义的 ① 类密钥（数据库连接串、端口、密钥），规范要求只进环境变量。配置面要解决的就是这个分歧，方案见 §5.2。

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

**legacy 四通道不并进来。** 它们是单向通知载体，没有入站/身份/绑定；硬并会让 `Channel` 枚举与 `CHANNEL_SPECS` 变成两种东西混在一起。前端分两块：`通知通道`（现有卡片）与 `渠道连接`（新页面）。一个 IM 渠道可以**同时**承担会话与通知（绑定行 `notify=true`，`dispatch.py:176` 已实现），但配置入口分开。

### 2.2 三层各自谁能改

| 层 | 谁配 | 权限 | 理由 |
|---|---|---|---|
| 渠道应用（凭据/启用） | 平台管理员 | 现有 `notification:*` 通配（`identity/domain/admin.py:76-84`） | 一个 app 服务所有用户，泄露影响全站 |
| 渠道绑定 | owner 自己；管理员可代配 | owner: JWT + 归属校验；admin: `notification:notification:write` | 绑定是「我的 agent 连到我的群」 |
| 渠道身份 | 配对码自动建；管理员可信任/解除 | owner: 配对码；admin: `notification:notification:write` | 防止冒名绑定别人的 open_id |

不新增权限码。凭据写入要求 `principal.can("notification:*")`——`has_permission` 已支持段级通配（`identity/domain/admin.py:76-84`，通配判定在 `:81-83`），超管 `*` 自然通过，普通运营角色默认拿不到，升级时不会把凭据写权限误发给所有人。

### 2.3 状态模型

渠道应用三态，界面上必须能区分：

- `unconfigured`：关键凭据缺失 → 入站 503、出站不挂任务（现状行为）。
- `configured`：凭据齐 → 入站可验签、出站可发；但可能 `disabled`。
- `enabled`：显式开关。`disabled` 时入站回 404（对外表现为「没有这个回调」），出站规划跳过并写 `skipped`/`gate=channel_disabled`。

绑定两态：`enabled` / `disabled`（解绑只置 false，不物删，保留审计与历史投递关联）。

### 2.4 明确不做

- **不引 `lark-oapi` / 企微 SDK**。现有手写协议层约 40 行、可完全单测（`feishu_callback.py:1-18` 的注释已写明理由）；引 SDK 会带一整条依赖树。
- **不做「每个用户一个飞书 app」**。平台一个 app、用户级绑定已经够；`channel_app.scope` 预留但不实现。
- **不做密钥回显**。没有「查看密钥」按钮，没有明文接口，没有明文日志。
- **不做「跳过验签」开关**。测试只用平台自己的 challenge 和凭据校验接口。
- **不改 `channel_binding.reply_mode` 列名**。

---

## 3. 数据模型

### 3.1 新表 `channel_app`

一个 provider 一行（未来多 app 用 `scope` 扩展）。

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

### 3.4 `channel_identity` 增量

- 加 `source varchar(16) not null default 'manual'`（`manual` / `code` / `inbound`）。
- 加 `created_at` 已有则复用；`trusted` 保持（`models.py:124-152`）。
- 唯一约束 `(channel, external_user_id)` 不变。

### 3.5 迁移

一个新迁移 `20261274_channel_config_surface.py`（只加不改）：建两张新表、给两张旧表加列与索引。数据回填不需要——现有绑定行 `created_by=''`、`source='manual'` 即可。

`channel_binding.target_id` 是文本、无外键，目标被删后绑定会悬空。设计上不做级联删除（历史审计要留），但在列表接口里解析目标名称时返回 `status: "dangling"`，出站时跳过并写 `skipped`/`gate=target_missing`。

---

## 4. 后端接口

所有新接口归 `notification` 领域，路由文件：

- 管理端：`backend/app/notification/api/channel_admin_routes.py`（新）
- owner 端：`backend/app/notification/api/channel_owner_routes.py`（新）
- 入站回调保持 `channel_routes.py`，只改凭据解析。

### 4.1 凭据解析器

新增 `ChannelAppResolver`（`backend/app/notification/application/channel_apps.py`）：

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
    source: str                  # "env" | "database" | "none"
    missing: tuple[str, ...]     # 缺哪些关键字段，用于 status 与 gap

async def resolve(session, provider) -> ResolvedApp
```

优先级 **env > database**（见 §5.2）。`channel_routes.py:53` 的 `_adapter()` 与 `feishu_outbound.py:236` 都改成调用它。

### 4.2 管理端端点

前缀 `/api/v1/admin/channels`，需要管理员会话。

为什么不复用 `/api/v1/admin/notifications/channels`：那个端点是四类**通知载体**（inbox/webhook/email/sms）的开关与配置检测，语义是「站内信之外还能往哪发」；渠道连接是**双向会话**，有入站、身份、绑定、投递账本。两者混在一个列表里，前端必然写成「飞书那一行的 enabled 到底关的是入站还是通知」这种歧义。

| 方法 | 路径 | 用途 | 权限 |
|---|---|---|---|
| GET | `/apps` | 列出 provider 状态（掩码、来源、回调 URL、健康） | `notification:notification:read` |
| PUT | `/apps/{provider}` | 写凭据/启用；secret 字段缺省=保留 | `notification:*` |
| POST | `/apps/{provider}/import-env` | 把当前 env 值一次性加密入库 | `notification:*` |
| POST | `/apps/{provider}/test` | 校验凭据（飞书换 tenant_access_token / 企微换 access_token） | `notification:*` |
| GET | `/bindings` | 列表，支持 `provider/target_kind/target_id/user_id/enabled` 过滤 | read |
| POST | `/bindings` | 新建（管理员代配） | write |
| PATCH | `/bindings/{id}` | 改方向/镜像策略/notify/启用/外部名 | write |
| DELETE | `/bindings/{id}` | 软解绑（`enabled=false`） | write |
| POST | `/bindings/{id}/test` | 向该会话发一张测试卡片 | write |
| GET | `/identities` | 列表，支持 `provider/user_id/trusted` | read |
| PATCH | `/identities/{id}` | 改 `trusted` / `display_name` | write |
| DELETE | `/identities/{id}` | 解除身份映射 | write |
| GET | `/deliveries` | 投递列表（S5） | read |
| POST | `/deliveries/{id}/retry` | 手动重投（S5） | write |
| GET | `/rooms` | 房间下拉（**新增，见下**） | read |

**`GET /admin/rooms` 是隐藏前置缺口**：管理端目前没有任何房间列表接口（`rooms_routes.py:168` 的 `GET /rooms` 走 `UserDep`，管理员 token 拿不到别人的房间）。管理员要给一个 room 建绑定时，需要一个新的只读投影接口，返回 `{id, name, owner_user_id, agent_count}`。

请求体关键字段：

```jsonc
// PUT /apps/feishu
{
  "app_id": "cli_xxx",
  "app_secret": "******",          // 省略=保留旧值；""=清空需显式 clear
  "clear_secrets": ["app_secret"], // 显式清空，避免空串歧义
  "verification_token": "...",
  "encrypt_key": "...",
  "enabled": true
}
```

```jsonc
// POST /bindings
{
  "provider": "feishu",
  "owner_user_id": "uuid",          // 管理员代配时可指定
  "external_type": "chat",
  "external_id": "oc_xxx",
  "external_name": "投研群",
  "target_kind": "agent",
  "target_id": "uuid",
  "direction": "both",
  "reply_mode": "mirror",           // mirror | mention_only | off
  "notify": false
}
```

### 4.3 owner 端端点

前缀 `/api/v1/me/channels`，`UserDep`，全部做归属校验（`_owned_agent` 定义在 `identity/api/user_routes.py:1067`，`PUT /my/agents/{id}/web-access` 是同类 owner 写接口的现成范式，见 `:858-886`）。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `` | 我的绑定 + 可用 provider + 我的身份状态 |
| POST | `/link-codes` | 生成配对码 `{provider,target_kind,target_id,external_type}` → `{code,expires_at,deep_link}` |
| DELETE | `/link-codes/{code}` | 撤销未使用的配对码 |
| PATCH | `/bindings/{id}` | 改镜像策略 / notify / 启用 |
| DELETE | `/bindings/{id}` | 软解绑 |
| POST | `/identity/unlink` | 解除自己的外部身份 |

**owner 不开放「直接按 external_id 建绑定」。** 原始 `external_id` 只能由管理员代配；owner 走配对码——消息从哪个会话发来，就绑定哪个会话，不存在「填错/填别人的 chat_id」的路径。

### 4.4 配对流程（关键交互）

```
owner 点「连接飞书」
  → POST /me/channels/link-codes  {provider, target_kind: agent, target_id}
  ← {code: "K7M4QP", expires_at, deep_link}
  → 页面显示码 + 「在飞书中打开」按钮
  → owner 在飞书里把码发给 bot（单聊或目标群）
  → 入站 HandleFeishuInbound 先做 pairing 识别：
       若文本命中未过期未消费的码
         → 校验发起人身份与绑定目标归属
         → upsert channel_identity(trusted=true, source=code)
         → insert channel_binding(source=code, direction=both)
         → 回一条「已连接：<agent 名>」
       否则走现有身份/绑定判定
```

约束：

- 配对码 **一次性**：消费时 `UPDATE ... WHERE consumed_at IS NULL AND expires_at > now()` 影响行数为 0 则视为无效，并发只成功一个。
- 同一个 `(provider, external_type, external_id)` 已有启用绑定 → 拒绝并回「已绑定到 X，请先在页面解绑」。
- 配对码识别必须在现有身份判定**之前**，否则未建 identity 的消息会先被 `identity_unknown` 拒掉（`feishu_inbound.py:111`）。
- 暴力尝试限流：同一 `open_id` 每分钟最多 5 次失败，超限写审计并回固定文案。飞书回调 3 秒超时，配对码查询必须走单表主键、不联表。

### 4.5 应用层与文件落点

| 层 | 文件 | 内容 |
|---|---|---|
| domain | `notification/domain/channels.py` | 追加 `ProviderSpec` / `CredentialField` / 状态常量 / 新错误 `ChannelAppManagedByEnv`、`ChannelBindingConflict` |
| domain | `notification/domain/provider.py`（新） | `ChannelProviderPort`：`spec` / `verify_credentials` / `send` / `decode_callback` |
| application | `notification/application/channel_apps.py`（新） | `ResolveChannelApp`、`UpsertChannelApp`、`ImportEnvCredentials`、`TestChannelApp` |
| application | `notification/application/channel_bindings.py`（新） | `CreateBinding`、`UpdateBinding`、`DisableBinding`、`ListBindings`、`IssueLinkCode`、`ConsumeLinkCode` |
| application | `notification/application/channel_identities.py`（新） | `UpsertIdentity`、`SetTrusted`、`UnlinkIdentity` |
| infrastructure | `notification/infrastructure/channel_app_repository.py`（新） | 读写 `channel_app`，加解密 |
| infrastructure | `notification/infrastructure/channel_repository.py` | 追加写方法（保持现有读方法签名不变） |
| infrastructure | `notification/infrastructure/secret_box.py`（新） | Fernet 封装、`v1:` 版本前缀、密钥缺失报错 |
| api | `notification/api/channel_admin_routes.py`（新） | 上表管理端端点 |
| api | `notification/api/channel_owner_routes.py`（新） | owner 端点 |
| api | `notification/api/channel_routes.py` | `_adapter()` 改用 resolver；新增 `/channels/wecom/events`（S6） |
| api | `notification/api/admin_routes.py` | 保留 `GET /notifications/channels`（legacy 四通道），不混入新渠道 |

### 4.6 审计

新增 action（`backend/app/shared/audit/actions.py` 追加，沿用 `channel.*` 命名）：

| action | 触发 | detail（不含密钥） |
|---|---|---|
| `channel.app.update` | 凭据/启用变更 | `changed_fields: ["app_secret"]`、`before_source`、`after_source` |
| `channel.app.import_env` | env → DB 迁移 | `fields` 列表 |
| `channel.app.test` | 凭据校验 | `ok`、`error_code` |
| `channel.bind` | 新建绑定 | `provider/external_type/target_kind/target_id` |
| `channel.unbind` | 软解绑 | `binding_id` |
| `channel.binding.update` | 改方向/镜像策略/notify | `before`/`after` 只含非敏感字段 |
| `channel.identity.link` | 配对码建立身份 | `provider/user_id`（**不含 open_id 明文？** 见 §5.4：审计需要可追溯，open_id 不是密钥，保留） |
| `channel.identity.trust` | 信任变更 | `before/after` |

不新增事件类型。凭据/绑定变更不需要走事件中枢；如果后续要做「渠道状态变更通知 owner」，再在 `event-catalog.md` 加类型，本设计不预埋。

---

## 5. 密钥安全

### 5.1 威胁模型

要防的是：数据库备份泄露、日志/审计泄露、接口响应被前端或代理缓存、管理员越权读取、回调伪造。不防：拥有服务器 root 的攻击者（能读进程内存与环境变量，任何方案都挡不住）。

### 5.2 存储：env 优先，加密入库兜底（**需 owner 拍板**）

现状与规范：`docs/config-and-decoupling.md:68-82` 把密钥归为 ① 类配置，只进环境变量、不入库。但「前端配置」与「密钥不入库」在物理上冲突——前端写的东西必须落到某个持久化存储。

三个选项：

| 方案 | 闭环 | 风险 | 与现有规范 |
|---|---|---|---|
| A. 只读 env，前端只做向导与检测 | ✗ 仍要改文件重启 | 最低 | 完全一致 |
| B. 全部入库加密 | ✓ | 密钥随备份扩散；主密钥仍在 env | 冲突 |
| **C. env 优先 + DB 加密兜底 + 显式迁移（推荐）** | ✓（清掉 env 后） | 同上，但行为可预期、可回滚 | 需在 `config-and-decoupling.md` 补一段例外说明 |

推荐 C 的理由：

- **不破坏现网**：已配 env 的部署行为完全不变，升级后不会因为库里没值而掉线。
- **不静默覆盖**：env 存在时，写接口返回 409 `channel.app_managed_by_env`，页面把来源标成「环境变量」，写按钮禁用并提示「当前由 .env 接管」。不会出现「界面改了没生效」的鬼故事。
- **迁移显式**：`POST /apps/{provider}/import-env` 把 env 值加密入库，页面提示「已导入，请从 `.env` 删除 `FEISHU_*` 并重启，之后由界面接管」。一步操作、一次确认、可回滚（DB 值不删，重新加回 env 即恢复 env 优先）。
- **主密钥仍不入库**：`CHANNEL_SECRET_KEY`（32 字节 urlsafe base64）走 env；缺失时 `secret_box` 直接报错，`resolve()` 返回 `unconfigured` + `gap="channel secret key missing"`，不静默降级成明文。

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
  "source": "database",            // env | database | none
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
- 异常信息里不能带请求体；`ChannelAppManagedByEnv` 只回来源，不回 env 值。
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

### 6.1 管理端页面

新页面 `frontend/src/pages/admin/AdminChannelsPage.tsx`，路由 `/admin/channels`（`frontend/src/App.tsx` 注册），导航项进 `ADMIN_NAV`（`frontend/src/components/admin/admin-nav.ts`）的「运营」组：

```ts
{ to: "/admin/channels", label: "渠道连接", icon: Link2, slice: "渠道",
  description: "飞书 / 企微应用凭据、会话绑定与投递状态。", plans: [...] }
```

页面结构（自上而下）：

1. **渠道应用卡片**（每个 provider 一张，目前两张：飞书 / 企微）。
   - 左侧状态点 + 名称；右侧 `Switch`（启用/禁用）。
   - 第二行：`app_id` 掩码、来源徽章（环境变量 / 界面配置 / 未配置）、`configured` 徽章。
   - 回调 URL：等宽字体 + 复制按钮；`public_base_url` 未配置时显示「按当前域名推断」的 warning 徽章（`base_url.py:22` 会从请求推，内网访问会给出内网地址）。
   - 「编辑凭据」按钮 → Dialog（字段由后端 `ProviderSpec.credential_fields` 驱动，secret 字段留空=不改）。
   - 「测试连接」→ 调 `POST /apps/{provider}/test`，就地显示成功/失败原因。
2. **Tabs：绑定 / 身份 / 投递**。
   - 绑定：Table 列 `渠道 / 外部会话 / 目标 / 方向 / 镜像策略 / 通知 / 状态 / 操作`；行操作「编辑」「停用」「发测试消息」。顶部「新建绑定」→ Dialog（provider → 目标类型 → 目标搜索选择 → external_id + 名称 → 方向/镜像策略/notify）。
   - 身份：Table 列 `渠道 / 外部用户 / 平台用户 / 可信 / 来源 / 操作`；未可信行给「信任」主操作。
   - 投递（S5）：Table 列 `事件 / 目标 / 状态 / 尝试 / 错误 / 时间 / 操作`；失败行「重试」。

### 6.2 owner 端入口

位置：`frontend/src/pages/AgentDetailPage.tsx` 增加一张「渠道连接」卡片（与控制台设置同级），或独立 `/me/channels` 页由「我的」进入。推荐前者——owner 的心智是「这个 agent 连到哪」，不是「平台有哪些渠道」。

卡片内容：

- 已连接列表：每行 `飞书 · 投研群 · 镜像` + 启用 Switch + 解绑。
- 「连接飞书」按钮 → Dialog：选目标（当前 agent 固定）→ 选单聊/群 → 生成配对码。
- 配对码展示：6 位码大字 + 复制 + 「在飞书中打开」`deep_link` + 倒计时；下方一行小字说明「把码发给机器人」——这是**不写会做错动作**的允许文案（frontend/CLAUDE.md §0.1）。
- 已配置但无绑定 → 空态一句话 + 一个按钮。
- 渠道未配置 → 不展示入口，或显示「管理员尚未配置飞书」。

### 6.3 数据获取

- 全部走 TanStack Query；`useMutation` 成功后 `invalidateQueries` 对应 key。
- 新 API 封装进 `frontend/src/lib/admin-api.ts`（管理端）与 `frontend/src/lib/channel-queries.ts`（owner 端 + 类型），不散落 `fetch`。
- 类型：`ChannelProviderStatus`、`ChannelBinding`、`ChannelIdentity`、`ChannelDelivery`、`LinkCode`，与后端字段逐字对齐（`docs/standards/` 要求）。

### 6.4 交互取舍

- **不在列表里直接编辑 external_id**：它是绑定的锚点，改它等于换绑定；要换就解绑重配（确认框写清「会停止向原会话推送」）。
- **停用是 Switch，不是删除按钮**：解绑是软删，恢复成本低；删除操作只在身份表出现（解除身份映射会影响后续消息识别）。
- **密钥表单不做「显示」**：没有 eye 图标。留空=不改的约定写在 placeholder 里（「留空表示不修改」），不额外加说明段。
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

## 9. 分片方案

每片一个 worker，可独立派工；每片结束都要过 `python scripts/check_docs.py`（0 error 0 warning）与自己那片的后端/前端门禁。

### S0 · 契约与术语（只改文档）

- 改：`docs/glossary.md`（渠道 / 渠道应用 / 渠道绑定 / 渠道身份 / 镜像策略 / 配对码）、`docs/data-model.md`（两张新表 + 索引 + 两个表的增量字段）、`docs/admin-console.md`（`/admin/channels` 模块与 `/api/v1/admin/channels/*` 契约）、`docs/api-reference.md`（owner 端 `/me/channels/*`）、`docs/event-catalog.md`（不新增事件，补一句「渠道配置不走事件」）、`docs/config-and-decoupling.md`（密钥例外的结论，依赖 §5.2 拍板）、`docs/changelog.md`（一段）。
- 门禁：`python scripts/check_docs.py`；`(cd backend && python -m scripts.check_changelog_monotonic)`。
- 依赖：无。**必须等 owner 对 §5.2 拍板后再开 S2。**

### S1 · 只读状态面（后端聚合 + 前端只读页）

- 后端：`ProviderSpec` + `ChannelAppResolver`（先只读 env）+ `GET /admin/channels/apps|bindings|identities|status`；回调 URL 推导（`public_base`）。
- 前端：`/admin/channels` 只读页 + 导航 + 复制回调 URL；绑定/身份两张表。
- 门禁：pytest（resolver env/缺失/掩码、403）、`npm run typecheck`、手工 curl 三端点。
- 依赖：S0。

### S2 · 凭据写入与加密存储

- 后端：`channel_app` 表 + `secret_box` + `UpsertChannelApp` / `ImportEnvCredentials` / `TestChannelApp`；`PUT /apps/{provider}`、`POST /import-env`、`POST /test`；env 优先 409；审计 `channel.app.*`。
- 前端：凭据 Dialog（spec 驱动、secret 掩码、留空不改）、启用 Switch、来源徽章。
- 门禁：单测（密文不含明文、缺主密钥报错、env 存在时 409、审计 detail 无值）、`pytest`、`npm run typecheck`。
- 依赖：S1 + owner 拍板 §5.2。

### S3 · 绑定与身份写接口（管理端）

- 后端：`CreateBinding` / `UpdateBinding` / `DisableBinding` / `SetTrusted` / `UnlinkIdentity`；迁移补 `ux_channel_binding_active_inbound`、`created_by`、`source`、目标反查索引；`GET /admin/rooms`；审计 `channel.bind/unbind/identity.*`。
- 前端：绑定/身份 Tab 的写操作、新建/编辑 Dialog、409 冲突提示。
- 门禁：并发建同会话绑定只成功一条（唯一索引测试）、方向/reply_mode 组合校验、目标悬空显示、越权 404、审计断言。
- 依赖：S1（S2 不阻塞，可并行；但凭据没配时「发测试消息」不可用）。

### S4 · owner 自助配对

- 后端：`channel_link_code` 表；`GET/POST /me/channels`、`POST /link-codes`、`PATCH/DELETE /bindings/{id}`；入站配对码识别（在身份判定之前）；限流；审计 `channel.identity.link`。
- 前端：Agent 详情页「渠道连接」卡片、配对码 Dialog、已连接列表、解绑确认。
- 门禁：配对码 TTL/一次性/并发消费、未归属 agent 拒绝、未配对消息仍走原拒绝路径、`npm run build`。
- 依赖：S2 + S3。

### S5 · 观测与运维

- 后端：`GET /admin/channels/deliveries`、`POST /deliveries/{id}/retry`、`/status` 增 `last_inbound_at` / `last_delivery_at` / 失败计数。
- 前端：投递 Tab、失败重试、渠道卡片健康徽章。
- 门禁：重试幂等（同一 delivery 不重复发）、越权拒绝、失败态渲染。
- 依赖：S3。

### S6 · 企微适配器

- 后端：`wecom_callback.py`（XML + 签名 + AES）、`wecom_outbound.py`（access_token 缓存 + `message/send` + `appchat/send`）、`/channels/wecom/events`、provider spec 注册。
- 前端：不改结构，凭证表单与能力位自动生效。
- 门禁：签名/解密单测（自造向量）、token 过期刷新、`supports` 驱动的表单项禁用、真实企业单聊端到端（需 owner 提供 corp）。
- 依赖：S2 + S4。

依赖图：

```
S0 ── S1 ── S2 ── S4 ── S6
            └── S3 ── S5
        S3 也可直接从 S1 起（与 S2 并行）
```

---

## 10. 风险与未决

1. **§5.2 未拍板前不能开 S2。** 这是本设计唯一的产品取舍：前端闭环 vs 密钥只进 env。选 A 则 S2–S4 的方案要整体降级。
2. **飞书端到端只能靠真实 app 验证。** 单测能覆盖验签/解密/配对码，但「飞书后台能保存回调 URL」「群里 @ 能收到」必须有一个已发布的企业自建应用。建议 S1 结束就申请一个测试 app，别等到 S4。
3. **`public_base_url` 未配置时回调 URL 可能是内网地址**（`backend/app/shared/kernel/base_url.py:22-34` 从请求推断）。管理端必须把这一点显示成 warning，否则 owner 会把 `http://127.0.0.1:8700/...` 填进飞书后台。
4. **入站唯一索引是行为变更。** 补 `ux_channel_binding_active_inbound` 之前要先查生产库有没有重复的启用 inbound 绑定；有的话迁移会失败，需要先出清理脚本（保留最早一条，其余置 `enabled=false` 并写审计）。
5. **企微群入站不是配置问题，是平台能力问题。** 不能靠适配器硬做；第一版明确不支持，UI 按 `supports` 禁用。
6. **多实例部署**：`CHANNEL_SECRET_KEY` 必须各实例一致；access_token 缓存与配对码限流目前只能进程内（Redis 未接，`backend/CLAUDE.md` §9），多 worker 下会重复换 token、限流不严格。单进程部署不受影响。
7. **管理端缺房间列表接口**（`GET /admin/rooms`），S3 必须一起补，否则管理员无法代配 room 绑定。
8. **配对码处理在 3 秒回调预算内。** 只能做单表主键查询；不要在这个路径里做审计联查或事件发布。
9. **`target_id` 是文本、无外键**：目标删除后绑定悬空，列表要能显示 `dangling`，出站要 `skipped/target_missing`，否则会反复失败重试。
10. **权限粒度**：凭据写入用 `notification:*` 通配，现有角色如果有 `notification:notification:*` 会一并获得。若 owner 要求更细，S2 再引入 `notification:channel:write` 并做角色迁移（会增加一片）。

---

## 11. 验收清单（整个配置面完成时）

- [ ] 管理员在 `/admin/channels` 填入飞书 app_id/secret/token/encrypt_key，看到 `configured=true` 与来源「界面配置」。
- [ ] 页面复制出的回调 URL 填进飞书后台，保存成功；飞书发来 challenge 时平台返回正确响应。
- [ ] 管理员给 agent 建绑定（或 owner 用配对码），在飞书单聊/群里 @ 机器人，agent 收到指令并回复。
- [ ] 改 `reply_mode=off` 后不再推送，`event_delivery` 出现 `skipped/gate=reply_mode`；改回 `mirror` 恢复。
- [ ] 停用渠道后入站 404、出站跳过；重新启用恢复。
- [ ] 所有接口响应、页面网络面板、日志、审计 detail 中都不出现 `app_secret` / `verification_token` / `encrypt_key` / `encoding_aes_key` / 配对码明文。
- [ ] 每次凭据/绑定/身份变更都能在审计日志按 `channel.*` 查到，detail 不含密钥。
- [ ] `python scripts/check_docs.py` 0 error 0 warning；`backend` pytest、`frontend` typecheck/build 通过。
