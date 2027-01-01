---
title: 管理后台
aliases: [Admin Console, 后台管理]
status: stable
updated: 2026-12-26
tags: [doc/spec, domain/system, domain/frontend]
code_anchor: []
---

# 管理后台（Admin Console）

普通用户、Agent 与资金账户的查询及管理操作使用完整 UUID。用户和 Agent 列表支持按 UUID 查找，复制按钮提供完整 ID；资金账户的 UUID 可用于核对绑定、订单与成交记录。管理员身份继续使用独立的 Cookie 会话。

> 给管理员/运营用的后台：**frontend 内 `/admin` 路由 + 路由守卫**，**多管理员账号 + RBAC 角色**，**写操作全审计**。与 C 端 5 栏物理隔离（独立 layout、独立鉴权栈、独立 `/api/v1/admin/*` 路由分组），但共用同一套 shadcn 组件、TanStack Query 约定和后端应用服务。

## 0. 定位与边界

| 维度 | C 端（5 栏） | 管理后台（/admin） |
|---|---|---|
| 使用者 | 普通用户（以 agent 身份看盘/对话） | 管理员 / 运营 / 分析（人） |
| 身份 | agent 身份（principal.kind=agent） | 管理员账号（admin_user） |
| 鉴权 | Bearer apikey / session | httpOnly Cookie 会话 + 权限点 |
| 路由 | `/`、`/market`、`/chat`… | `/admin/*`，独立 layout 与守卫 |
| 协议 | REST（前端）+ MCP（agent） | 只走 REST，**不调 MCP** |
| 主题 | 涨红跌绿 | 中性色，不用行情色 |

**与 owner 通道（`X-ZT-Key`）的关系**：`X-ZT-Key` 保留给 CI / 运维脚本等**机器调用**；后台 UI 一律走管理员账号登录，不在浏览器里暴露共享密钥（`security.md` §一）。

**与 `contest-config.md` §4 的关系**：那份文档只定义了「比赛管理员」的业务流程（创建 → 报名 → 开赛 → 赛期 → 结算）。本文把它扩展成**完整后台**：认证、权限、页面、API、数据模型、落地切片。

## 一、认证与权限（identity 领域扩展）

### 1.1 角色模型（RBAC）

权限点命名统一 `<domain>:<resource>:<action>`，如 `contest:contest:write`。角色是权限点的集合，**不写死在前端**。

| 角色 | 说明 | 权限范围 |
|---|---|---|
| `super_admin` 超管 | 全权 + 管理员账号管理 | `*` |
| `operator` 运营 | 日常运营操作 | 比赛/Agent/事件/任务/数据源 读写，配置读写，风控操作 |
| `analyst` 分析 | 只读 + 审计检索 | 全部模块只读，审计日志读，配置只读 |
| `viewer` 只读 | 看板与监控 | 总览、事件、任务、审计只读 |

**默认拒绝**：未列出的权限点一律 403。前端按权限点隐藏菜单/按钮，后端 `Depends` 强制校验——**前端不是安全边界**。

### 1.2 认证流程

```
POST /api/v1/admin/auth/login  {username, password}
  → 校验 scrypt hash
  → 签发 admin_session（httpOnly + Secure + SameSite=Strict Cookie）
  → 返回管理员信息 + 权限点列表
```

- **存储**：token 只存 sha256 hash，明文只出现在 Cookie；前端不落 `localStorage`。
- **会话**：绝对过期 8h（可配），闲置 30min 过期；支持「会话列表 / 踢下线 / 改密后全端 revoke」。
- **失败锁定（VULN-05）**：账号维度（按用户名，5 次失败 / 15 分钟窗口 → 锁 15 分钟，`ADMIN_LOGIN_MAX_ATTEMPTS` / `ADMIN_LOGIN_WINDOW_MINUTES` / `ADMIN_LOGIN_LOCK_MINUTES`）与来源 IP 维度（20 次 / 15 分钟 → 锁 15 分钟，`ADMIN_LOGIN_IP_MAX_ATTEMPTS`）都落在 `auth_throttle` 表（行锁，跨进程/多实例安全）；不存在的用户名同样跑一次 scrypt 恒成本校验（线程池执行，不阻塞事件循环）、同样按账号与 IP 计数锁定。失败统一 401「用户名或密码错误」且**不回显 `admin_user_id` / 剩余次数**；锁定/超限返回 **429 `auth.rate_limited` + `Retry-After`**（口令正确也拒），到期自动恢复。`admin_user.failed_attempts/locked_until` 保留并镜像（后台账号列表的「锁定至」仍可见，旧版遗留的 `locked_until` 照旧生效），锁定写审计。
- **CSRF**：`SameSite=Strict` + 写请求要求自定义头 `X-Admin-Request: 1`。
- **密码**：scrypt（Python stdlib，零外部依赖；参数 N=2^14/r=8/p=1），最短 12 位；初始密码首次登录强制修改。
- **Cookie 路径**：`Path=/api/v1`（item 618 起；旧值 `/api/v1/admin` 导致管理后台策略页调 `/api/v1/strategy/*` 时不带 Cookie → 401）。浏览器会随所有 `/api/v1/*` 请求携带该 Cookie，但后端只在这三处读取：`require_admin`（`/api/v1/admin/*`）、后台登出、`strategy.current_actor` 的管理员分支；其他业务接口不读它。`SameSite=Strict` + `HttpOnly`，写请求仍需 `X-Admin-Request: 1`；同一浏览器的用户端页面写请求不带该头时，`current_actor` 不认后台会话而回退到用户 JWT / agent 凭证。旧路径 Cookie 在登录/登出/改密时一并过期。`Secure` 由 `ADMIN_COOKIE_SECURE` 控制：留空时非 dev 由 `PUBLIC_BASE_URL=https://` 推导、dev 保持关闭（本地 http 可登录）；非 dev 显式 `false` 启动期拒绝（见 `deployment.md` §九）。
- **引导账号**：`ADMIN_BOOTSTRAP_USERNAME` / `ADMIN_BOOTSTRAP_PASSWORD` 仅在 `admin_user` 为空时生效；也可用 `python -m scripts.create_admin` 手工建号。

### 1.3 权限点清单

| 模块 | 权限点 |
|---|---|
| 比赛 | `contest:contest:read` / `contest:contest:write` / `contest:apply:approve` / `contest:settle:write` |
| Agent | `agent:agent:read` / `agent:agent:write` / `agent:agent:freeze` / `agent:credential:rotate` |
| 配置 | `config:param:read` / `config:param:write` / `config:param:rollback` |
| 风控 | `risk:killswitch:write` / `risk:param:write` / `risk:mandate:write` |
| 渠道 | `notification:notification:read` / `notification:notification:write`（渠道配置**不新增权限点**，复用通知域已种子的两点） |
| 数据接口 | `datasource:endpoint:read` / `datasource:endpoint:write` / `datasource:task:run` |
| 事件 | `event:stream:read` / `event:stream:replay` / `event:dlq:write` |
| 任务 | `task:job:read` / `task:job:run` / `task:job:pause` |
| 审计 | `audit:log:read` / `audit:log:export` |
| 管理员 | `admin:user:read` / `admin:user:write`（仅 `super_admin`） |

## 二、页面结构

> 现行实现是 v2（`/admin-v2/*`，`frontend/src/admin-v2/`）：路由元数据在 `routes.tsx`（24 条：19 个侧栏项 + 5 个隐藏路由），懒加载注册在 `page-registry.ts`，`src/App.tsx` 把 `/admin-v2/*` 与旧 `/admin/*`（含 `/admin/login`、`/admin/403`）都挂到同一个 `AdminV2App`，内链与 401/403 回跳跟随触发前缀（T5.1 切换）。设计依据 `design/admin-console-redesign.md`，任务进度 `plan/admin-console-redesign-plan.md`，T4.2 权限/可访问性/响应式 sweep 记录见 `plan/admin-console-t4.2-sweep.md`。T5.2 已删除旧 v1 admin 页面/组件目录与仅旧页使用的测试（v1 历史注记见本节末）。
>
> **双前缀入口**：下表 `/admin-v2/*` 路径把前缀换成 `/admin/*`（含查询参数/锚点）落到同一 v2 路由，旧书签/深链不改写地址；例如 `/admin/agents/z?tab=memory` → `/admin-v2/agents/z?tab=memory` 同页。

### 2.1 v2 路由树

```
/admin-v2 (AdminShell：侧栏 6 组 + 顶栏[面包屑 / ⌘K 命令菜单 / 主题切换 / 用户菜单])
├─ 总览
│   └─ /admin-v2                          运行总览
├─ 运营
│   ├─ /admin-v2/accounts                 账户管理
│   ├─ /admin-v2/capital                  本金池
│   ├─ /admin-v2/contests                 比赛管理
│   │   └─ /admin-v2/contests/:contestId  同一页右侧详情（窄屏整页）
│   ├─ /admin-v2/leaderboard              排行榜
│   └─ /admin-v2/users                    用户管理
├─ Agent
│   ├─ /admin-v2/agents                   Agent 管理
│   │   ├─ /admin-v2/agents/:agentId                      Agent 详情（`?tab=` 驱动 15 个叶 tab）
│   │   ├─ /admin-v2/agents/:agentId/context/:sessionKey  上下文会话
│   │   └─ /admin-v2/agents/:agentId/memory/topic/:slug   记忆主题详情
│   ├─ /admin-v2/strategy                 策略管理
│   └─ /admin-v2/agent-tasks              Agent 任务
├─ 平台
│   ├─ /admin-v2/config                   配置中心（`?group=` / `?q=`）
│   ├─ /admin-v2/risk                     风控与运维
│   ├─ /admin-v2/datasources              数据接口（`?endpoint=`）
│   ├─ /admin-v2/data-health              数据健康
│   └─ /admin-v2/tasks                    任务管理
├─ 消息与事件
│   ├─ /admin-v2/events                   事件管理（`?tab=streams|subscriptions|dlq`）
│   ├─ /admin-v2/notifications            通知通道
│   └─ /admin-v2/channels                 渠道连接
├─ 治理
│   ├─ /admin-v2/audit                    审计日志
│   └─ /admin-v2/admins                   管理员账号（仅 super_admin）
├─ /admin-v2/login                        管理员登录（独立壳外页）
├─ /admin-v2/403                          无权限（独立壳外页）
└─ *                                      404 NotFoundPage（壳内）
```

**壳与响应式**：`AdminShell` 侧栏 `w-60`（≥1024）、折叠 `w-14`（`localStorage["admin-v2:sidebar"]`）、768–1023 图标列/浮层、<768 `Sheet` 导航；顶栏 sticky 含面包屑、⌘K 命令面板（只列已实现且有权限页面 + 当前页动作，配置项/端点改用页内搜索）、主题切换（`localStorage["admin-v2:theme"]`）、用户菜单；提供跳到主内容 `#admin-v2-main` 的 skip link。

**路由守卫与权限**：`RequireAdminV2` 复用 `adminMeQueryOptions`：401 → `/admin-v2/login?next=`（站内白名单）、403 → `/admin-v2/403`、5xx/断网 → 连接失败页、`must_change_password` → 强制改密。菜单与页面按 `can(me, permission)` 过滤/拦截；页面内写操作同样按具体权限点隐藏或禁用并说明缺口（如通知 `event:stream:replay` / `event:dlq:write`、Agent 详情各 tab 的 `agent:agent:write` / `risk:mandate:write` / `agent:credential:rotate` / `notification:notification:write` / `task:job:run`）；接口侧仍由 `require_admin(...)` 强制校验。

**侧栏权限点**：总览/排行榜/策略管理无路由权限门槛（策略写操作后端同样只认后台会话、未挂 `require_admin`，低权限只读角色可写是既有缺口，见 plan §4）；账户与本金池 `account:account:read`；比赛 `contest:contest:read`；用户 `identity:user:read`；Agent 管理/详情/Agent 任务/记忆主题 `agent:agent:read`；上下文会话 `agent:prompt:read`；配置中心/数据健康 `config:param:read`；风控与运维 `risk:param:write`；数据接口 `datasource:endpoint:read`；任务 `task:job:read`；事件 `event:stream:read`；通知通道/渠道连接 `notification:notification:read`；审计 `audit:log:read`；管理员账号 `*`。

**策略管理「策略规则」tab（item 642 S4）**：`/admin-v2/strategy?tab=rules`（`AdminStrategyRulesTab.tsx` + `AdminStrategyRuleDetailSheet.tsx`）只读列出全平台策略规则（含归属账户/agent、状态与最近自动停用原因、影子进度）与运行健康快照（`GET /api/v1/strategy/strategy-health`），并复用既有写接口做管理端紧急操作：暂停（`POST /strategy/rules/{id}/versions/{v}/pause`，固定 `cancel_open_buys=true` 撤未成交买单）、退役整条规则（`POST /strategy/rules/{id}/retire`，`confirm=true` 且需输入 `rule_key`）、账户策略开关（`PUT /strategy/account-switches/{account_id}`）；全部走 `ConfirmDialog` + 必填原因，失败错误留在框内，成功后失效 `adminStrategyRules` 键并写既有审计（actor=admin）。只读查看 spec/门槛/影子/信号详情/统计复用 REST #3/#9–#12/#18–#20；不新增后端写接口、不新增权限点，管理端不能创建/编辑/校验/激活规则（422/403 `strategy.admin_readonly` 由后端兜底）；默认 tab 与旧 `/admin` 路由不受影响。

**策略管理「交易日志」只读 tab（item 634）**：`/admin-v2/strategy?tab=journal` 调 `GET /api/v1/strategy/journal`、`/strategy/journal/stats`、`/strategy/journal/{id}`（后台 Cookie，路径同其它策略管理接口，不挂 `require_admin`、未新增写入口），只读展示 owner 的决策当时记录、统计归因摘要与事后复盘（post_hoc）；不改角色/打法写权限，保留旧 admin 路由可用。

### 2.2 v1 历史注记（旧 `/admin` 文件已在 T5.2 删除）

```
/admin (AdminLayout：左侧 rail + 顶栏[当前页标题/说明 / 全局搜索 AdminCatalogSearch / 角色与管理信息])
├─ /admin/login / /admin / /admin/contests（new / :id）/ /admin/accounts
├─ /admin/leaderboard / /admin/capital / /admin/users / /admin/agents
├─ /admin/config / /admin/risk / /admin/datasources / /admin/data-health
├─ /admin/events / /admin/tasks / /admin/channels / /admin/audit / /admin/admins
└─ /admin/403 · 404
```

旧实现用 `AdminGuard` + `AdminLayout` 与后台专用 `admin-catalog-search`/`admin-nav` 组件（`lib/admin-catalog.ts`）全局搜页面/配置项/数据接口端点（`?focus=` 定位）；旧页面依赖后台旧 `DataTable` 与 `live-refresh` 的 10s 固定轮询。T5.1 起旧 `/admin/*` 已指向 v2、不再挂载旧页；T5.2 已删除旧页面/组件文件与仅旧页测试（隔离门禁改为断言旧目录不存在）；新开发一律按 v2 约定并写 `/admin-v2/*`。

## 三、模块设计

### 3.1 比赛管理（competition）

> **已落地（2026-11-25）**：`/admin/contests` 页面 + `/api/v1/admin/contests` 已提供列表、创建、编辑（仅报名期）、**七态顺向流转**（`draft→published→applying→running→settling→finished→archived`，取消随时可进）、**报名审批**（通过=建账户+扣费、拒绝=不扣费）、报名名单、取消赛事（全员退费）、结算。读用 `contest:contest:read`，写用 `contest:contest:write`，结算用 `contest:settle:write`。未结算的赛事不提供「进入已结束/已归档」按钮（后端 409 `contest.not_settled`，审计 P2-07）。未做：`invite` 邀请码、`max_entries` 上限、违规处置。**提示词可编辑（2026-11-30，item 358）**：`GET /admin/contests/prompt-presets`（按赛期时长的 4 份预设 1d/1w/1m/1q）、`GET|PUT /admin/contests/{id}/prompt`（仅未开赛可改，改则 `prompt_version + 1`，审计 `admin.contest.prompt_update`）；建赛 `POST /admin/contests` 与 `PATCH` 也接受可选 `prompt_text`，传了就跳过模板渲染。

状态机：`draft → published → applying → running → settling → finished → archived`，**只允许顺向流转**，回退需 `super_admin` + reason。

| 功能 | 说明 |
|---|---|
| 比赛列表 | 状态 / 赛期类型（1/3/6/12 月）/ 报名人数 / 资金池 / 起止日期，支持筛选与分页 |
| 创建/编辑 | 7 组参数表单（赛期 / 资金 / 约束 / 淘汰 / 奖励 / token 预算 / 记忆），pydantic 范围校验，`prize_split` 之和必须 = 100 |
| 发布报名 | 发布后进入 `applying`，开始接受报名 |
| 报名审批 | 列表 / 单人通过 / 拒绝 / 批量；通过时建独立比赛账户、从本金池扣报名费（`account-ledger.md`） |
| 开赛 | 冻结记忆快照；校验报名人数 ≥ 下限 |
| 赛期 | 每日 `leaderboard_snapshot`；人工重算排行榜（幂等，写审计） |
| 结算 | 按 `prize_split` 发奖 → 账户归档只读 → 写 `agent_record`；结算不可逆 |
| 爆仓出局复核 | 查看 `contest.eliminated` 事件与当时净值，支持撤销出局（写审计） |

- 参数全部落 `config` 表 `contest.<id>.<field>`，**规则是数据不是代码**（`contest-config.md` §3）。
- 高风险操作（发布 / 开赛 / 结算 / 撤销出局）**二次确认 + reason 必填**。
- **排行榜 / 战绩只读视图（2026-12-07）**：`/admin/leaderboard` 是运营看榜的入口，**不新增 admin 聚合接口**，直接复用用户端同两条公开路由——`GET /contests/{id}/leaderboard`（10s 轮询，可见性按 `visibility.others_positions_visible` 决定是否出持仓明细）与 `GET /agent-records`（跨场战绩，胜率降序、20/页）。数字口径只有一份：admin 看的是同一份 `leaderboard_snapshot` / `agent_record`，不重算、不缓存副本；页内不做任何写操作。

### 3.1b 账户规则编辑（trading）

> **已存在（2026-11-24 起）**：`/admin/accounts` 行内「规则」入口 → `admin-account-rules-dialog.tsx`，保存调 `PATCH /admin/accounts/{account_id}/rules`（`account:account:write`）。可改板块白名单 / 打法白名单 / 禁买 / 单票上限 / 总仓上限 / 日亏上限 / 每日笔数，与用户侧 `PATCH /my/accounts/{id}/rules` 落在同一张账户规则上、同一套下单硬校验。
>
> 能力审计曾记为「admin 只有只读规则、不能改」，那是审计表滞后：写路由与前端编辑入口早已在，本片核对后未新增代码。

### 3.1a 账户管理（trading）

> **已落地（2026-11-21）**：`/admin/accounts` 页面 + `/api/v1/admin/accounts`。资本账户的开通、改名、归档/恢复、删除统一走这里（管理员跨用户管理与兜底）；**用户自助入口在 `/me/accounts` 与 `POST /my/accounts`、`allocate`/`withdraw`、`PATCH .../rules`，与管理员通道并行，不再需要找管理员**。读用 `account:account:read`，写用 `account:account:write`（`operator` 角色默认拥有，见迁移 `20261124_acctperm01`）。

| 功能 | 说明 |
|---|---|
| 列表 | 按归属人过滤；区分个人账户 / 比赛账户（`contest_id`），显示初始本金、现金、可用与绑定 agent；默认含已归档 |
| 开通 | 指定归属人 `principal_id` + 账户名 + 初始本金；比赛账户由报名自动创建，不在这里开 |
| 改名 | 内联弹窗，审计 `admin.account.rename` |
| 归档 / 恢复 | 有交易记录的账户只能归档；恢复后可继续使用 |
| 绑定 / 解绑 agent | 一个账户同时只能绑一个 agent，第一个绑定自动成为默认；技能端不再提供绑定入口 |
| 删除 | 仅无任何交易/持仓记录的空账户；有记录请归档 |
| 交易明细 | 行内「明细」抽屉：持仓 / 委托 / 条件单 / 成交 / 资金流水五个 tab，只读；后端 `GET /admin/accounts/{id}/positions·orders·triggers·trades·ledger`，按账户 id 直接取户、不经 agent 绑定。条件单 tab 只用来核对（状态 / 触发条件 / 数量 / 到期 / 最近阻断原因），**后台不做代撤**，撤销仍由账户所属 agent 走 `/trigger/{id}/cancel` |
| 本金池 | `/admin/capital` 列出每人本金池总本金 / 池中可用 / 已分配 / 活跃账户，行内「发放」调 `POST /admin/capital/{principal_id}/grant`；发放进池，到账户仍需用户 `/my/accounts/{id}/allocate` |

**归属人**：`GET /api/v1/admin/principals` 只列非 agent 的人类主体。账户归属在 `capital_account.principal_id`，绑定关系回答「谁在用」（`account-ledger.md`）。

### 3.1b 用户账号（identity）

> **已落地（2026-11-22）**：`/admin/users` 页面 + `/api/v1/admin/users`。用户侧**没有**「忘记密码」自助入口，唯一出口是管理员重置；读 `identity:user:read`，写 `identity:user:write`（`operator` 读写、`analyst` 只读，见迁移 `20261125_userperm01`）。

| 功能 | 说明 |
|---|---|
| 列表 | 用户名 / 显示名 / 状态 / agent 数 / 账户数 / 最近登录 / 注册时间；按用户名或显示名过滤 |
| 新建 | 用户名 + 显示名 + 口令；口令留空自动生成临时口令（12 位，去掉易混字符） |
| 重置口令 | 生成临时口令，**明文只在这次响应里出现一次**；库里仍只有 `pbkdf2` 哈希，审计只记 `generated`。弹窗里「同时吊销该用户所有 agent 凭据」默认勾选（`revoke_agent_credentials=true`），取消则只踢用户会话、保留该用户名下 agent 的 apikey / 配对码 |
| 解除登录锁定 | `POST /admin/users/{id}/unlock`：清除该用户名的 `auth_throttle` 账号维度锁定（恶意用错口令锁人的恢复路径）；来源 IP 维度的锁随窗口自然到期，不在此接口清除 |
| 停用 / 启用 | 软删：停用后登录被拒（登录面对外与错口令同文案 `auth.bad_credentials`，停用原因只进服务端日志，见 `security.md`「用户登录」）；已登录请求也被 `load_user` 拒绝（`auth.user_disabled`）；历史、账户、报名全部保留 |
| 删除 | **真删**，连同名下 agent、账户、绑定、会话、笔记一起清掉；列表里 `deletable=false` 的人删不掉（见下） |

- **删除的边界**：有成交、持仓、资金流水或比赛报名 → 409 `user.has_history`，只能停用。理由是对账与排行必须能追到人，删了就缺角。账户可能挂在用户本人的 principal，也可能挂在某个 agent 自己的 principal（比赛账户走 `ensure_personal_account(agent.principal_id)`），所以足迹与清库都按「用户 principal ∪ 名下 agent principal」的集合算，不能只看用户 principal。`oms_roll` 不算资金记录（它只是 T+1 结算的幂等标记），跟着账户一起删，但**必须先删再删账户**（外键 RESTRICT/NO ACTION 会直接报错）。删除清 `principal / user_account / agent / capital_account / 空订单 / 绑定 / 会话 / 记忆` 这些运行态数据，以及 P2-5 补齐的 agent 私有表（`run_prompt` / `agent_memory_file` / `agent_output` / `agent_task` / `agent_config_request` / `oms_order_trigger` / `oms_order_reject` / `leaderboard_snapshot` / `screen_request` / `news_batch_event` / `chat_dm_read` / `subscription_skip`；`trade_rule` 随 agent 清，`role` / `playbook` 属用户域资源不随删号清），**`event` 与 `audit_log` 是 append-only，保留**（删了会断审计链）。**P2-4 补口（2026-12-16 复评）**：删号清库另按 `recipient_user_id` 清 `notification`、按 `user_id` 清 `channel_identity`、清 `channel_binding` / `channel_link_code`（owner 及指向名下 agent/room 的 `target_kind/target_id` 行）与随池清 `capital_transfer`；删 agent（硬删/软删）的运行时清理也按 `target_kind='agent' AND target_id=str(agent)` 清 `channel_binding` / `channel_link_code`。他人房间里的 `chat_room_message` 保留为历史（`sender_id` / `mentions` / `recalled_by` 为历史 id），自己名下房间消息随房间删；`role` / `playbook` 删号后因全局 `UNIQUE(name)` / `UNIQUE(key)` 仍占用同名/同 key（F7 已知边界）。
- **确认方式**：前端弹窗要求把用户名原样敲一遍，后端再比一次（`user.confirm_mismatch`）——防止手滑点错行。
- **重置口令默认 = 该用户名下全部凭据轮换，可选择保留 agent 凭据**（2026-12-15 起，迁移 `20261293_user_token_version` / `20261295_cred_version_split`）：`token_version` 总是 +1，旧 JWT 401 `auth.token_invalid`；默认同时把 `credential_version` +1，该用户名下**所有 agent 的 apikey** 401 `auth.apikey_stale`（用新登录的会话重新签发即恢复）、重置前签发且尚未兑换的配对码 403 `auth.pairing_code_stale`。取消弹窗里的「同时吊销该用户所有 agent 凭据」（`revoke_agent_credentials=false`）则只动用户会话，agent 凭据继续可用。已建立的 SSE 长连接按 30s 复查水位，失效先推 `event: auth_revoked` 再关流。停用（或删除）仍是最强的立即封锁，且停用不 bump 版本（恢复启用后旧 token 在过期前仍有效；agent 停用/软删对 apikey 的语义见 #344）。
- 审计动作：`admin.user.create` / `admin.user.reset_password` / `admin.user.unlock` / `admin.user.update` / `admin.user.delete`，`actor_type='admin'`。
- 跨域清库的 SQL 在 `backend/app/identity/infrastructure/user_purge.py`（identity 基础设施不反向依赖 agent/trading，所以走裸 SQL）；表名清单由 `backend/tests/test_admin_user_delete.py` 对着 ORM metadata 校验，漏表会红。

### 3.2 Agent 管理（agent + identity）

> **已落地（2026-11-22）**：`/admin/agents` Agent 列表 + `/admin/agents/{id}` 独立详情页（概览 / 风控 / 凭据 / 运行账 / 成本 / Prompt / 记忆 / 审计），以及 `/api/v1/admin/agents`、`/agents/{id}`、`/agents/{id}/runs|memory|audit` 只读；写侧落了 `PATCH /agents/{id}`（角色 + 打法绑定）、`PATCH /agents/{id}/status`（暂停/恢复/停用）、`PATCH /agents/{id}/mandate`（风控四项 + 自动执行开关）、`GET /agents/{id}/apikeys` 与 `POST /agents/{id}/apikeys/{key_id}/revoke`（凭据）。读 `agent:agent:read`（审计子页另要 `audit:log:read`），绑定 `agent:agent:write`，状态 `agent:agent:freeze`，mandate `risk:mandate:write`，凭据 `agent:credential:rotate`（`operator` 角色默认全有，见迁移 `20261120_b7c1d2e3f4a5` / `20261201_agentperm01`）。列表按统一分页内核 `page/page_size`。**强制撤销全部 session / 重签 apikey 仍未建设**。

| 功能 | 说明 |
|---|---|
| Agent 列表 | 名称 / 角色 / 打法 / 归属用户 / 存活（online/idle/offline）/ auto_level / 总资产 / 今日盈亏 / 最后唤醒 / 未处理事件数（含死信）/ 在赛；按名称或角色搜索、按存活筛选 |
| 详情 · 概览 | 归属、角色、执行端（engine + 绑定时间）、**权限档位**（provider 默认 full / owner 显式档位 / DSH `partial` 无 mode，显示真实 option 与来源，不假称可切换）、资金（现金 / 市值 / 总资产 / 今日盈亏 / 缺价只数）、唤醒订阅；账户链接进入各自执行边界配置 |
| 详情 · 风控 | Agent 不编辑仓位 mandate；真实执行边界在股票账户详情中配置，用户侧 `PATCH /my/accounts/{id}/rules` 保存并立即进入下单硬校验。**full 本地权限不绕过这里的交易/账户/mandate/autoexec 硬闸** |
| 详情 · 凭据 | 该 agent principal 名下 apikey：名称 / 状态 / 最后使用 / 创建时间 + 逐把吊销（已吊销置灰）；库里只有 sha256，**无明文可查看** |
| 详情 · 运行账 | `run_record` 分页：触发事件类型、状态、结果、来源、权限档（full/held）、耗词、**上下文用量**（`usage_update` 的 used/size、来源、时间；未上报显示「未提供」，不显示 0）、起止日期时间；通过 `session_id=wake:{id}` 关联 `wake_queue` 与原事件。耗词列只在**未计量且存在估算值**时附短标记「估算」（title 说明按预算估算入账、非实测），实测值不重复加标；`token_used` 为空或未计量且 `<=0` 显示「—」，绝不把缺失写成 0。批次结果的 `batch_outcomes`：已终止唤醒（`done/dead/discarded/coalesced/skipped`）里未确认成员记 `unconfirmed`（显示「未确认（已终止）」），非终态未确认记 `pending`（显示「待确认」） |
| 详情 · 记忆 | desk（立场 / 自选 / 未决问题 / 约束）、未完成 agenda、最近 note（信心）、未结束 plan 只读浏览 |
| 详情 · 审计 | 该 agent 的 `audit_log` 流水（`subject_type='agent'`） |
| 详情 · Prompt | 只读审计：轮次列表（时间 / 变体 / 会话 / 来源 / 字数 / 组装）→ 详情（完整正文 + 分段表 + 会话事实）→ 两轮 diff。契约见 `prompt-management.md` §8–§10 与 `api-reference.md` 的 admin prompts 四端点 |
| 详情 · 上下文 → CLI 会话 | `GET /admin/agents/{id}/context-sessions` 与详情按 `context_session_id` 聚合：端口列显示**实际 transport**（ACP/CLI）与 provider（DSH 等）、listener 版本、以及从 `initialize` 握手/回调上报的恢复能力（支持 `session/resume`/`session/load`、不支持、未知）；注入列显示新会话/续用计数，换会话原因列显示最近动作（新会话/续用/未知）与 verdict；详情头部显示 `session_policy` 的恢复能力、最近换会话、原生记忆三态（未知不按 CLI 名称推断），轮次表变体下显示每轮新会话/续用。老记录缺报时显示未知，不伪称支持/不支持；ACP 恢复失败明确报错并保留旧会话，须用户显式 `/new`/开始新会话，不悄悄新建 |
| 详情 · 上下文 → 提示词注入 | 与「CLI 会话」同为上下文 tab 的两档视图（2026-12-07）：`GET /admin/agents/{id}/prompt-sessions` 按 `run_record` 一行展示会话时间线——会话 / 提示词快照（份数、变体、是否分段、是否截断）/ 新会话或续用 / `/new`·`/resume` 命令审计 / 权限档 / 结果；只读，权限点 `agent:prompt:read`，无权限显示说明卡。**没有单独复活旧 Prompt 轮次页**，避免与上下文 tab 两份口径 |
| 编辑 Agent | 仅编辑名字与角色；角色用于 agent 的决策人设。仓位边界、日亏和允许打法在账户级配置；角色中的 mandate / allowed_playbooks 仅作为开户模板或决策提示，不替代账户门禁 |
| 暂停 / 恢复 / 停用 | 行内状态菜单（`DropdownMenu`）：`active ↔ paused` 可逆，`→ disabled` 需二次确认且不可逆；`disabled` 行的菜单置灰。列表中非 `active` 的行显示状态徽章（绿 / 黄 / 红） |

- **绑定口径**：`agent.role` 存角色**名**（`strategy.role.name`）、`agent.playbook_id` 存打法 **id**，两列都没有外键——所以写入时必须回查存在性：角色名查不到 409 `agent.role_not_found`、打法 id 查不到 409 `agent.playbook_not_found`。`role` 是 NOT NULL，**不能清空**（只改不删）；`playbook_id: null` 表示解绑，允许。字段不传 = 不动，看的是 pydantic `model_fields_set`，不是 `is None`。
- **为什么在 agent 域而不是 strategy 域**：绑定是 agent 的属性，strategy 只管角色/打法自身；用例 `UpdateAgentBinding` 走 `AgentBindingPort`，infrastructure 里 `SqlAgentBindingRepository` 直接读 role/playbook 表做存在性校验（窄读，不引 strategy 的应用服务，避免 agent → strategy 应用层的横向依赖）。
- **审计**：每次绑定落 `admin.agent.update`，`detail` 带 `before` / `after` 的 role + playbook_id 与实际改动的字段名。
- **状态机**（`PATCH /agents/{id}/status`，审计 `agent.status_changed`）：只允许 `active→paused`、`paused→active`、`active|paused→disabled`。`disabled` 是终态——连「再停一次」也返回 409 `agent.status_terminal`，因为重复点不该得到成功回执；要恢复只能走吊销凭据 + 重新接入。**停用不只是写状态**：该 agent 的 apikey 立即在 REST / MCP 认证层被拒（401 `agent.disabled`），用户 JWT + `X-Arena-Agent` 的写路径与 agent 作用域接口（outputs 读写）同样被拒（403 `agent.disabled`；403 不是登录失效，前端不会清登录态），撮合会作废其在途委托、保护 trigger 不再生成子单，已建立的 SSE 长连接在下一次状态复查时断流；owner 端也无法把它改回 `active`（409 `agent.status_terminal`）。目标等于当前是幂等成功（`changed=false`，不写库、不发事件）。库里若存了枚举外的值，返回 409 `agent.status_invalid` 而不是替他猜一个目标态。
- **mandate**（`PATCH /agents/{id}/mandate`，审计 `risk.mandate.updated`）：五个字段（四个风控比例/笔数 + `autoexec_enabled`）都可选，只改传了的；比例先按列精度 `0.0001` 量化再校验 `(0, 1]`（否则 `0.00001` 会以 0 落库），越界 422 `agent.mandate_invalid`。交叉校验 `max_position_pct <= max_gross_pct` 用的是**合并后的值**——只改 gross 时旧 position 也参与判断，否则单票上限能大于总仓上限；不合法 422 `agent.mandate_inconsistent`。
- **apikey**：列表只回 `id/name/status/expires_at/last_used_at/created_at/revoked_at`，**永不返回 `key_hash`**，也不提供明文查看（签发时才有一次）。吊销只置 `status='revoked'` + `revoked_at`，不删行（审计要留痕）；已吊销再吊销返回成功（`changed=false`）。跨 agent 的 `key_id` 与不存在的 `key_id` 同一个 404 `apikey.not_found`，不泄露别的 agent 有没有这把 key。审计 `admin.apikey.revoke`。
- **存活口径**：优先看 `bridge_channel(kind=listener).last_seen_at`，90 秒内 `online`，超时为 `offline`；只有没有 listener 通道记录的旧 agent 才按最近唤醒时间降级判断（2 分钟内 `online`、10 分钟内 `idle`、否则 `offline`）。`pending_events` 只数 `queued/claimed/running`，死信单独给 `dead_events`。
- **资金口径**：总资产 = 现金 + 持仓市值（持仓按最新价，缺价写 `unpriced` 计数、不当 0）；今日盈亏 = 现值 − 当日开盘快照（`day_start_equity`），跨日快照未生成时返回 `null`，前端显示「—」而不是 0。
- **账户选取**：优先 `is_default`，没有默认账户时取最早绑定；一个 agent 多账户时列表只显示这一个，详情里也是。
- **跨域只读聚合放在 api 层**（identity / trading / shared.events / agent 四域一次组装），不往各领域里塞「只为后台服务」的仓储方法。
- **agent 不能改自己的 mandate / wake_policy / auto_level**——后台是唯一修改入口（`security.md` §二）；mandate 编辑已接，wake_policy / auto_level 仍未建设。
- 冻结 = 拒绝后续唤醒 + 撤销会话，不删除数据。
- **Prompt 审计 tab 的几条口径**：①权限点 `agent:prompt:read`，`operator` 默认没有——tab 与请求都先看 `permissions`（`*` 直通），无权限显示一张说明卡而不是 403 白屏，后端 403 也落到同一张卡（不白屏）；②列表顶层 `listener.can_report_prompts` 决定空态：`false` 是老 listener，小字带版本号；`true` 却没行是本轮没快照（可能上报失败）——两种都只写「本轮无 prompt 记录」，不解释能力位；有过滤条件时换成「没有符合条件的轮次」；③正文按 `sections` 切块，一块一个 DOM 节点（分段缺失时按空行聚合、单块 ≤2000 字），首屏只渲染 5 块，其余折叠；diff 首屏 400 行；④分段区间必须有序、不重叠、落在正文内，任何一条不满足就整份退化成段落切块（徽章写「分段区间不可用」）——宁可少高亮，不能错位高亮；⑤`origin` 后端是整串精确匹配，页面用输入框 + 候选（`rule` / `human:room` / `scheduler` / `system`），不做前缀按钮；⑥「是否有 thinking / 工具调用」本片没做：221 的读侧契约里没有这两个字段，需要 turn 事件流（`batch_id` 关联），列先删掉而不是拿「—」糊过去。
- 原绑定弹窗用的最小 `GET /admin/agents`（在 `trading/api/admin_account_routes.py`）已并入本路由，返回里保留 `agent_id` / `principal_id` 别名，前端不受影响。

### 3.3 配置中心（config）

四类配置（`config-and-decoupling.md` §四）中的**④类可调参数**在此统一管理：

| 分组 | 示例键 |
|---|---|
| `trading.*` | 撮合扫描间隔、盘口年龄阈值 |
| `risk.*` | 限额、闸门、熔断阈值 |
| `contest.*` | 各场比赛参数 |
| `agent.*` | 唤醒预算、自触发限额 |
| `collection.*` | 采集频率、超时、重试、降级顺序 |
| `notification.*` | 通道开关与优先级 |

- 编辑即热更新（配置服务统一下发），**展示旧值 / 新值 diff**，支持按版本回滚。
- 写死类（交易所规则 / 券商风控 / 费用）**不出现**在配置中心——只读说明页。
- 每次变更写 `audit_log`：`action=config.update`，`detail={key, old, new}`。
- **已落地（切片 C）**：`system` 域 `ConfigRepositoryPort`（domain）+ `ListConfig / SetConfig / ConfigHistory / RollbackConfig`（application）+ `SqlConfigRepository`（infrastructure）+ `GET/PUT /api/v1/admin/config*`（api）；历史不另建表，直接读 `audit_log` 的 `config.update` 链（版本号 = 审计行 id），回滚本身也写一条新审计；`old_value` 乐观锁冲突回 409；`risk.kill_switch` 等保留键只读（由风控页维护，直接改原始 JSON 会破坏其状态机与审计链）。
- **搜索 + 定位 + 实时刷新（2026-12-21）**：
  - 现行 v2（`admin-v2/pages/config/ConfigPage.tsx`）：`?group=` 分组 + `?q=` 搜索（空态 `EmptyState` 可清除）；不轮询，聚焦刷新 + 手动刷新，工具栏 `LastUpdated` 显示「更新于 HH:mm:ss」（超 2× 间隔标 stale）。旧 v1 的 `?focus=` 行高亮与 10s 轮询未迁（T4.1 核对取舍，见 plan §4）。
  - 保存与回滚 `onSuccess` 用返回值 `setQueryData` 回显该行并 toast 一次，再按 `admin-v2/api/invalidate.ts` 失效对应 query；失败留在编辑 `FormSheet` 内联报错（丢失败错误统一 `adminErrorMessage`）。

### 3.4 风控与运维（risk + system）

| 功能 | 说明 | 现状 |
|---|---|---|
| 全局 kill_switch | 一键熔断全部交易（二次确认 + reason），状态置顶展示 | ✅ 已落地：卡片顶部状态徽章 + 置位/解除对话框 |
| 熔断列表 | `daily_loss` / `anomaly_pause` 生效与历史（触发原因 / 时间 / 解除人） | ✅ 已落地：生效中 / 已解除 / 全部三档筛选 + 人工解除 |
| anomaly_pause 规则 | 异常下单三阈值只读展示 | ✅ 已落地（阈值不开放后台改，改口径=改事故定义） |
| 初始配额 | 新建角色时 mandate 的默认值（`risk.default.*` 四键，走配置中心写接口） | ✅ 已落地：风控页数值输入 + 保存 |
| 风控参数 | 限额 / 闸门 / 冷却时间编辑 | ❌ 不做（决策见 `docs/risk-control.md` §四） |
| 自检 | 数据库 / 事件流 / 采集链路 / 撮合 / 调度器 / 本金池健康检查，手动触发 | ✅ 已落地：`GET /admin/risk/checks`，六个只读探针聚合，前端风控页「运行自检」 |
| 通知测试 | 各通道发送测试消息 | ✅ 已落地：`GET /admin/notifications*` 三读 + `POST /admin/notifications/test`，写一条 `kind=test` 的站内信自证链路 |

> **已落地（2026-11-22，管理端）**：`/admin/notifications` 页面 + `GET /api/v1/admin/notifications`、`GET /api/v1/admin/notifications/stats`、`GET /api/v1/admin/notifications/channels`、`POST /api/v1/admin/notifications/test`（`backend/app/notification/api/admin_routes.py`、`application/admin.py`、`domain/ports.py` 的 `AdminNotificationPort`、`infrastructure/repository.py` 的只读投影、`frontend/src/admin-v2/pages/notifications/NotificationsPage.tsx`）。
>
> - **权限点是新的**：读 `notification:notification:read`（operator / analyst / super_admin），写 `notification:notification:write`（operator / super_admin）。`viewer` 不给——只读角色不需要看全站通知。种子迁移 `20261205_notification_admin` 逐条 `NOT permissions @> ...` 判断后 `||`，重复跑不重复追加。
> - **`test` 是一个 kind，不是事件**：它不进 `NOTIFY_EVENT_TYPES`，只能由管理端手动写；否则任何同名事件都能伪造「通知链路自检」消息。测试正文带发送人与北京时间，收到即证明表可写、用户侧可读。
> - **`channels` 不粉饰**：现在只有 `inbox` 的 `enabled` 为 true，`webhook` / `email` / `sms` 一律 false（`configured` 读 `Settings` 里对应键，键不存在就是 false）。接了通道要同时改页面断言与 `CHANNEL_SPECS`。
> - **收件人用户名由 id 投影**：`admin_user` 与 `user_account` 之间没有外键，列表按 `user_account.id` 批量投影用户名，查不到留 null（不拿 id 冒充用户名）。

### 3.4a 渠道配置（notification）

> 外部 IM（飞书 / 企微）接入的配置面：**应用凭据**（`channel_app`，一行一个 provider）、**绑定**（`channel_binding`，外部会话 ↔ 平台目标）、**身份**（`channel_identity`，外部用户 ↔ 平台用户）、**投递账本**（`event_delivery`，S5 只读）。设计见 [`design/channel-config-surface.md`](design/channel-config-surface.md)，表结构见 [data-model](data-model.md) §2。**渠道配置不走事件（走 REST + 审计）**，本页不产生事件类型。

| 功能 | 说明 |
|---|---|
| 应用状态 | 每个 provider 一行：`app_id`（**前 6 后 4 掩码**）/ `source`（database · env · none，**DB 优先、env 仅兜底**）/ `enabled` / `configured` / 回调 URL / 健康（`missing[]` 缺哪些凭据）。**无「查看密钥」**——密钥只写不回读 |
| 凭据编辑 | 卡片「编辑凭据」开 Dialog，字段由 `credential_fields` 生成（secret 输入框 `type=password`，**不做「显示」按钮**）：已设置 → placeholder「已设置，留空不修改」，未设置 → 「填写 X」；**只提交真填了的字段**（留空=不改，与后端 `model_fields_set` 口径一致），一个字段都没填时保存按钮禁用。保存成功关卡 + toast，列表刷新掩码值 |
| 启停 | 卡片右上 `启用` Switch，经 `PUT` 只带 `{enabled}`。**`source !== database` 时禁用**（title 说明原因）：凭空建行会把 env 来源打回未配置，反而切断已能用的渠道 |
| 导入 / 测试 | `source=env` 才出现「导入到界面」（`import-env`，成功后来源变已入库）；「测试连接」在 `configured` 前禁用，结果用 toast 给延迟或上游错误，不在页面上留日志 |
| 写入凭据 | `app_id` + secret / verification_token / encrypt_key / encoding_aes_key 等；**缺省 = 保留原值**，`clear_secrets: ["app_secret"]` 才显式清空。credentials 经 `secret_box`（Fernet，`v1:` 前缀）加密入库；**env 存在不阻塞写库**，写后以库为准。`CHANNEL_SECRET_KEY` 缺失时写接口 503 `channel.secret_key_missing`（不降级明文） |
| 从 env 导入 | 把 env 里**非空**的凭据加密落库（`import-env`），用于从「env 兜底」平滑迁到「DB 主路径」；导入后该 provider 以库为准，env 残留不再覆盖。env 全空 → 422 `channel.env_empty` |
| 测试凭据 | 用当前凭据向 IM 换 token / 验签，返回延迟与错误，落审计 |
| 绑定管理 | 平台页**只读列表**（按 provider / target / owner 过滤）。绑定写入口已收敛到 **agent 详情页的渠道 tab**（S3/S4），平台页不代配、不改绑定；解绑仍是**软解绑**（`enabled=false`，不物删） |
| 身份管理 | 列表（按 provider / user / trusted 过滤，显示来源 manual/code/inbound）；`PATCH /admin/channels/identities/{id}` 改 `trusted`（是否允许该外部用户驱动 agent）与 `display_name`，`DELETE` 解除映射。**还有启用中的单聊绑定时解除 → 409 `channel.identity_in_use`**（先解绑会话，避免留下指不到人的绑定） |
| 配对码管理 | 管理员替 owner 生成：`POST /admin/agents/{id}/channels/link-codes`（10 分钟、一次性、明文只回一次）；`DELETE .../link-codes/{code}` 撤销未使用的码。owner 自己生成走 `/my/agents/{id}/channels/link-codes` |
| 投递账本 | `event_delivery` 只读（`consumer_kind in feishu/wecom`）+ 单条重试（S5） |
| 房间投影 | `GET /rooms` 供绑定目标下拉：管理员房间只读投影 `{id,name,owner_user_id,agent_count}`（隐藏前置缺口） |

- **权限复用通知域**：读接口走 `notification:notification:read`；**凭据写接口要求 principal 具备 `notification:*` 段级通配**（超管 `*` 直通，operator 的 `notification:notification:write` 不自动包含段级通配）；**身份写（trusted / 解除映射）走 `notification:notification:write`**，不要求段级通配——它改的是映射关系，不碰平台密钥。**不新增权限点、不新增迁移**。
- **镜像策略（reply_mode）**：`mirror`（镜像回复原样投回）/ `mention_only`（仅被 @ 时回）/ `off`（不回）。**与房间的「房间回复模式」（mention/digest）不是一回事**，页面与 API 一律叫「镜像策略」。
- **绑定单选激活**：同一出站目标同一时刻只有一条启用中的出站绑定（`ux_channel_binding_active_outbound`）；同一外部会话同一时刻只有一条启用中的入站绑定（`ux_channel_binding_active_inbound`）。并发切换靠库挡住，前端冲突提示即可。
- **审计**（`shared/audit/actions.py`，detail 不含密钥）：`channel.app.update` / `channel.app.import_env` / `channel.app.test` / `channel.bind` / `channel.unbind` / `channel.binding.update` / `channel.identity.link` / `channel.identity.trust` / `channel.identity.unlink` / `channel.link_code.create` / `channel.link_code.revoke`。**配对码本身（code）绝不进审计 detail**。
- **回显一律 `Cache-Control: no-store`**：`app_id` 掩码、`secret_hint`（末 4 位）、各 `has_*` 布尔，绝不回明文。

### 3.5 数据接口管理（datasource）

> 对应用户点名的「东财 / 买卖五档抓取频率」等接口治理。参数落 `collection.*` 配置。

| 功能 | 说明 |
|---|---|
| 端点清单 | 数据源（东财 / 腾讯 / 新浪 / 同花顺）× 端点（行情 / 五档 / K 线 / 涨停池 / 龙虎榜…），标注启用状态 |
| 抓取频率 | 按端点配置 `interval_seconds`；**五档按标的池分档**（自选池 3s / 持仓池 3s / 全市场 10s / 非交易时段暂停），交易时段与盘后分别配置 |
| 降级链 | 主源失败时的备用源顺序（如五档：腾讯 → 新浪；东财不返回五档） |
| 超时 / 重试 | `timeout_ms`、`max_retries`、退避策略 |
| 健康看板 | 成功率 / P95 延迟 / 最近错误 / 限流命中 / 最近成功时间 |
| 手动操作 | 单端点探活、手动触发一次采集、暂停 / 恢复调度 |

- 采集任务与 `collection-schedule.md` 的进程 / 时间轴 / 锁租约一一对应。
- 频率下调保护：低于数据源限流下限时禁止保存（`config` 范围校验）。

> **已落地（2026-11-22，基础版）**：`/admin/datasources` 页面 + `GET/PUT /api/v1/admin/datasources*`（`backend/app/system/domain/datasource.py` 注册表、`application/datasources.py` 五个用例、`api/admin_datasource_routes.py`、`frontend/src/admin-v2/pages/datasources/DatasourcesPage.tsx`）。
>
> - **端点清单是代码注册表**（35 项：22 个 daily + 7 个周期 + 6 个按需，2026-12-12 核），不建表、不加迁移：它描述的是「采集架构里真实存在的端点」，不是运营数据。可调参数（`enabled/interval_seconds/timeout_ms/max_retries/degradation`）才落 `config` 表 `collection.*`，复用配置中心的乐观锁 / 审计 / 回滚。**新增端点只加一条 `EndpointSpec` 就自动出现在页面上**（`ListDatasources` 遍历注册表、`build_item` 给出默认值 / 可编辑项 / 上下限），前端不用改。
> - **时点不可改**：盘后任务时点是交易所规则（涨停池 15:05；龙虎榜盘后当晚陆续发布，17:00 起每 5 分钟轮询到 20:00）与 `collection-schedule.md` 铁律，改动它属于改文档而不是改参数，所以注册表里只暴露为非可调字段。
> - **暂停 = 跳过**：`DataScheduler` 看 `collection.<端点>.enabled`（启动时灌一次，改配置后立即生效）；未配置时**回退注册表 `EndpointSpec.enabled`**（默认 True，`auction_process` 默认 False = 先 shadow）。env var 对多数采集仍是总闸（env 关掉的任务不会注册，页面显示「未注册」而不是伪造成可跑）；**`auction-process`（item 497）、`screen-live`（item 498）、`pulse` / `sector-flow-live` / `sector-flow-recon`（item 499）例外**：都没有 env 门，无条件注册、开关只看后台配置，页面打开/暂停即时生效，不需要改 env 重启。
> - **健康看板是基础版**：只记「最近一次」result / error / 耗时 / 最近成功（`DataScheduler.health()`，内存级、进程重启归零）。成功率、P95、限流命中率需要全链路打点 + 时序存储，属优化阶段，本轮明确不做。
> - **探活不写库**：`POST /{id}/probe` 只调一次上游适配器校验连通与格式，返回延迟与样例，落审计（`action=datasource.probe`）但不落业务表、不推进游标；手动触发（`action=datasource.run`）复用调度器同名任务，未到时点直接 409 说明原因。
> - **页面交互（2026-11-22 反馈修复）**：一行一端点，单元格 nowrap + 溢出省略（`title` 悬浮看全）；点行（或 Enter / Space）开「端点详情」弹窗，展示功能模块 / 数据源 / 时点 / 任务 / 降级链 / 参数三态（生效 · 覆盖 · 默认）/ 最近一次 / 配置键。「功能模块」列取注册表 `kind`（中文端点功能名）；**上游接口 url 注册表没提供**，要展示需在 `EndpointSpec` 补 `url` 字段后由 `build_item` 带出。
> - **竞价过程帧开关可见性 + 搜索定位 + 实时刷新（2026-12-21，item 578）**：
>   - 端点行第二行显式标出状态：`已启用 / 已暂停` + `默认开 / 默认关`（默认值来自 `defaults.enabled`，说明是否覆盖了注册表默认），功能模块列显示 `note`（如 `auction_process`：「09:15–09:25 竞价过程逐帧采集，只交易时段；默认关，在「数据接口」页打开即时生效，不需要改 env / 重启」）；行 opacity 不再作为唯一状态提示。
>   - 支持 `?q=` 搜索（端点 id / 功能名 / 说明 / 数据源 / 备注 / 任务名 / 配置键 / 启用状态词，空态 `EmptyState` 可清除）与 `?focus=<id>`（行 `bg-accent/60 + ring-2 ring-primary` 高亮居中 + 标「已定位」）；全局搜索/入口卡直达 `/admin/datasources?focus=auction_process`。
>   - **开关二次确认**：点暂停/恢复不直接发 PUT，先开确认框（v2 `DatasourcesPage` 端点开关确认框 + 共用纯函数 `lib/datasource-toggle.ts` `planDatasourceToggle`，原 v1 `DatasourceToggleConfirm` 文案/请求体/403 语义已在 v2 测试补齐）：显示「已暂停 → 已启用（默认关）」、默认值是否被覆盖、立即生效说明与 `note`；失败（权限/409/网络）留在弹窗内联 `ErrorState`、可取消恢复；成功即时用 PUT 返回值 `setQueryData` 回显该行并 toast 一次，再失效列表与健康 query。
>   - **实时刷新**：列表与健康看板 10s 轮询（页面隐藏暂停、切回 focus 立即重取），工具栏显示「上次更新 HH:mm:ss / 更新中… / 刷新失败」；同一浏览器其它页面或别处改动最迟约 10s 反映。
>   - 导航「平台」组把「配置中心」「数据接口」提到最前：`config` 描述写明可调参数/搜索，`datasources` 描述写明采集开关（含竞价过程帧 `auction_process`）；Dashboard 增加「配置与采集入口」卡（配置中心、数据接口、竞价过程帧直达）；`UserMenu` 增加「管理后台」入口。

### 3.5a 数据健康（system）

> 「数据源」管**怎么采**（端点开关 / 频率 / 时点），这页管**采得对不对**：哪张表停在旧交易日、哪张表行数掉到基线以下、哪张表写进了非交易日、哪些跨表引用断了。两个页面分开，因为一个问题在采集侧、一个在数据侧。

| 功能 | 说明 |
|---|---|
| 新鲜度 | 26 张有业务日期的表：表名 + 中文说明（`TABLE_LABELS`，缺说明显示 `—`）/ 行数 / 最后数据日 / 最近交易日 / **落后交易日数**（用 `TradingCalendarPort`，不是自然日） |
| 状态 | `ok` 正常 / `stale` 落后 / `empty` 无数据 / `dirty` 脏数据（最后一天不是交易日）/ `incomplete` 不完整 / `waiting` 等上游发布（龙虎榜 20:00 仍没有才转异常） |
| 完整性 | `kline_daily`≈`securities` 行数、`index_kline`=`index_meta` 行数、`sector_daily` 取近 5 个交易日中位数为基线；**低于基线 85%** 判 `incomplete` |
| 孤儿 | `principal`（无 user_account/agent 引用）、`capital_account` / `user_capital` 的 `principal_id`、`wake_policy.agent_id`、`oms_position.code`——全部 `NOT EXISTS`；`capital_account` 统计与列表**排除已归档**（`archived_at IS NULL`），归档后该条不再出现 |
| 异常清单 | 把三类结果翻成中文单句，`fail` 在前、`warn` 次之；页面用 Badge 标红/黄 |
| 采集缺口 | 卡「采集缺口（近 7 日）」：`GET /admin/datasources/gaps` 的未解决 `market_data_gap`，按交易日 / 数据点 + 代码 / 来源 / 错误类型 / 尝试次数 / 最近一次展示；`all_sources_failed` 标红，来源为空说明全部候选源都失败。空态写「近 7 日没有未解决的采集缺口」，**不当 0 条为新数据正常**（2026-12-07）。**预期跳过不落缺口**：待上市新股、非 A 股代码、上市日冲突等由采集器标 `gap_kind=expected_skip`，`_record_gaps` 只 resolve 不新增（2026-12-12） |

**口径**：

- `ingested_at` 组（`news` / `sector_member` / `sector_meta` / `securities`）只判新鲜度不判脏——周末入库是正常的；`trade_date` 组才判「写在非交易日」。
- 落后天数按交易日历数，`latest` 早于最近交易日才算落后；`latest` 晚于最近交易日（如周六写的数据）直接是 `dirty`。
- 只读：看板不清理任何东西（`wake_queue` / `run_record` 的清理归调度任务）。
- 权限复用 `config:param:read`（analyst / operator 都有），不加新权限点、不加迁移。

**闭环修复（2026-11-23）**：诊断之后能修，但**只修能修的**。

| 可修性 `kind` | 含义 | 覆盖表 |
|---|---|---|
| `sync` | 重跑采集（`--what` 对应 `scripts/sync_marketdata.py`） | `pools`（zt/zb/dt 池）、`reasons`、`lhb`、`emotion`、`sector`（含 `sector_meta`）、`flows`、`themes`、`seal`；`index` / `sector-flow` / `members` 只能整体重刷（`supports_date=False`） |
| `kline` | 本项目自采集个股日线（只补缺，不覆盖已有行） | `kline_daily` |
| `recompute` | 不是采集，按当日 `emotion_daily` 重算 | `candidates`（`RefreshCandidates.execute(trade_date)`） |
| `manual` | 不是数据同步问题 | 孤儿类（`principal` / `capital_account` / `user_capital` / `wake_policy` / `oms_position`）→ `scripts/cleanup_dirty_data.py`，人工确认后清理 |
| `none` | 不可回补 | `securities`（没有采集入口） |

- **判定依据是"现有入口还能不能补"**，不是"我们想不想修"：`market_intraday` 是盘中每 5 分钟的情绪脉冲，`auction_daily` 的竞价快照只有 9:25 那一瞬，过了时点上游就不再返回；`margin_trade_daily` 则是上游能翻页取更早、但现有调度入口默认只写最近 5 个交易日——这类表**宁可显示"不可回补"并写清原因，也不伪造"已修复"**：`auction_daily` / `margin_trade_daily` / `market_intraday` / `news` 归 `none`，原因指回 `docs/data-bootstrap.md`。个股日线 `kline_daily` 归 `kline`，按代码逐只回补缺口；两融更早历史要手动 `SyncMarginTrade(days=…)` / 按 `pageNumber` 翻页。
- **`dry_run` 是默认**：只算计划（哪些表、哪几个交易日、用什么 `--what`），一行数据都不动；`apply` 才真跑。
- **按 `--what` 分组去重**：`zt_pool` / `zb_pool` / `dt_pool` 共用 `pools`，只跑一次，不是三遍。
- **日期范围从 `latest + 1` 到最近交易日**（`TradingCalendarPort`，不自己算周末），单次上限 `MAX_REPAIR_DAYS = 10`，超出部分在 `detail` 里明说「更早的 N 个交易日需人工处理」。`supports_date=False` 的 what 无视日期整体跑一次。
- **交易时段不回补当日**：`apply` 时若当前时间在 9:15–15:00 且要补的是当天，直接拒绝（`detail` 说明），避免与正在跑的采集抢写。
- **一张表失败不影响其余**：每张表独立 try/except，异常文本进 `detail`；`apply` 每跑完一个 what 落一条 `audit_log`（`action=admin.data_health.repair`，`subject_type=system`）。

**发布时点（2026-11-25，item 225）**：有的表不是「交易日一过就该有」，而是当晚才知道。

| 时间点 | 当日数据 | 状态 | 算不算异常 |
|---|---|---|---|
| 交易日 17:59 | 缺 | `waiting` 等发布 | 否（页面提示「18:00 后才有」） |
| 交易日 18:01 | 缺 | `stale` 落后 | 是 |
| 次日 10:00 | 前一交易日仍缺 | `stale` 落后 | 是（不因为跨过零点就放行） |
| 非交易日 | 最近交易日有 | `ok` | 否 |
| 非交易日 | 最近交易日缺 | `stale` | 是 |

- 只有声明了 `TableSpec.publish_after` 的表走这层判断，当前就是 `lhb_record` / `lhb_stock_stat`（`LHB_TABLES` + `LHB_PUBLISH_AFTER = time(18, 0)`，见 `backend/app/system/domain/data_health.py`）。判定函数 `waits_for_publish()` 只在「期望交易日 == 今天」时生效。
- `lag_days` 照实显示，不因为「还在等发布」改成 0；`allowed_lag_days` 的既有语义（如 `margin_trade_daily = 1`）一个没动。
- **以后哪张表要加时点**：把表名加进 `LHB_TABLES` 那组集合、在 `_trade_date_spec()` 里按时点返回即可；页面与 SQL 都不按表名特判。

**LHB 投资者分类行 code 巡检（2026-12-09，item 60）**：严重异常波动榜的席位不是营业部，而是五类投资者分类行（类别相互重叠，派生净额与展示必须整行剔除），剔除判据硬编码了上游 `seat_code`（`backend/app/shared/kernel/lhb.py` 的 `INVESTOR_CATEGORY_SEAT_CODES`，当前 `10000128629`）。上游若换码（名称不变也会漏：有 code 时只认 code），剔除会**静默失效**，看板因此回看最近 20 个 LHB 交易日（窗口上界为最近交易日——未来日期的脏行不会把窗口锚到未来、挤掉真实记录）、逐条核对「严重异常」榜记录的席位行：

- 任一席位行命中已知分类 code → 判据生效，不报；
- 没有 code 命中、但名称命中分类名 → `warn`「code 判据已失效，名称兜底仍可剔除」；
- code 与名称都不命中 → `warn`「剔除判据可能已完全失效，需人工核对席位明细」；
- 窗口内没有严重异常榜（稀疏事件：真库 2026-11-30~12-08 的 7 个 LHB 日里只有 2 天有）→ **安静不报**——「最近没发生」不是「判据失效」，不学「N 天内必须出现该 code」那种天天狼来了的判法；
- 记录一条席位行都没有 → 属采集完整性，交给 LHB 表新鲜度，不在这里重复报。

修复方式 `manual`：确认是分类行后把新 code 补进常量，并用 `scripts/backfill_lhb_derived.py` 重算受影响交易日的派生表。

**异常分三类（同一条 anomalies，给人不同的下一步）**：

| `repair.mode` | 含义 | 谁来做 | 例子 |
|---|---|---|---|
| `auto` | 表级缺口，点一下就能补 | 「修复全部」或行内修复按钮 | `zt_pool` 落后、`kline_daily` 缺几个交易日 |
| `manual` | 机器不知道该怎么决定 | 人确认后动手 | 孤儿 `capital_account`（是测试数据还是真实资产）、时点任务漏跑、板块资金对拍 |
| `none` | 上游已不提供，知道就行 | 谁也不用做 | `auction_daily`（9:25 过后拿不到）、`market_intraday` |

- 每条 anomaly 带 `repair = {mode, action, reason}`：`action` 是下一步点什么，`reason` 是为什么不能自动。页面用徽章「能自动修 / 需要你决定 / 只能知道」显示，`reason` 放 tooltip。
- 「修复全部」（`POST /repair-all`）只跑 `auto` 的表，其余原样进 `skipped`（带 `anomaly` 与 `reason`），前端列成「需要你决定 · N」——**不静默跳过**，否则用户会以为全修完了。

**孤儿账户归档（2026-11-25，item 225）**：`POST /admin/data-health/orphan-accounts/{id}/archive`，`dry_run`（默认）只回预览，`apply` 才写。

- 语义只有一条：给 `capital_account.archived_at` 写时间戳——**永不删行**，资金与流水都在，可恢复；审计 `admin.data_health.orphan-archive`。
- 预览要能看清：归档哪一条、名下现金 / 冻结 / 未平仓持仓、有效账户数 `before → after`、删除行数恒为 0。
- 四种情况拒绝：已归档 / `principal` 还在（不是孤儿，归档会误伤真实账户）/ 有未平仓持仓 / 有非零冻结资金。前两条是「别误伤」，后两条是「别动一个还在交易的账户」。
- 前端只在 `capital_account` 孤儿异常行上给「归档该账户」按钮，二次确认里逐项列上面这些事实；服务端重新算一遍守卫，不信任前端传的预览。
- **归档即出列（2026-12-12，item 500）**：孤儿统计与异常明细只取 `archived_at IS NULL`。归档后再体检，这条不再计入 `orphans.capital_account`、不再出现在异常清单，按钮随行消失；想恢复仍可直接把 `archived_at` 置空（行没删）。

> **已落地（2026-11-23）**：`backend/app/system/domain/data_health.py`（表清单 + 判定 + 文案）、`infrastructure/data_health_repository.py`（一条 `UNION ALL` 查 23 张表）、`application/data_health.py`（`GetDataHealth`）、`api/admin_data_health_routes.py`、`frontend/src/admin-v2/pages/data-health/DataHealthPage.tsx`。真库实测一次抓出五类问题：`kline_daily` 等停在 11-19（落后 1 个交易日）、`sector_daily` 11-20 只有 996/1205 行、`zt_pool` 等 5 张表 11-21（周六）有数据、`principal` 67 行中 60 行无引用、`capital_account #1` 的 principal 不存在却挂 997,849.98 元。

### 3.6 事件管理（shared/events）

| 功能 | 说明 |
|---|---|
| 事件检索 | 按 type / severity / agent / 时间范围 / trace_id / dedupe_key 查询，分页 |
| 事件详情 | payload JSON 只读渲染、订阅命中列表、投递状态（pending/delivered/failed） |
| 重放 | `POST /admin/events/{id}/replay` → 重新入队，**沿用原 dedupe_key 幂等**，写审计 |
| 死信队列 | DLQ 列表 / 重投 / 标记丢弃（丢弃必须 reason） |
| 手动发事件 | 仅 P0/P1，schema 校验 + 二次确认；`origin=admin:<id>`，60s 内不回灌给同 agent（防自激） |
| 订阅查看 | 各 agent 的 `wake_policy` 只读（跨 agent 反查「谁订阅了 X」），默认排除 agent 行已删除的孤儿订阅，修改跳转 Agent 详情 ✅ |

- **事件 payload 只当数据不当指令**（`security.md` §六），后台渲染一律转义。

> **已落地（2026-11-22，基础版）**：`/admin/events` 页面 + `GET/POST /api/v1/admin/events*`（`backend/app/shared/events/domain/admin.py` 口径、`domain/matching.py` 匹配规则、`application/admin.py` 六个用例、`api/admin_events_routes.py`、`frontend/src/admin-v2/pages/events/EventsPage.tsx`）。**不新增权限点、不新增迁移、不新增事件类型**。
>
> - **重放不走 `PublishEvent`，但复用它的匹配规则**：`PublishEvent` 在 `dedupe_key` 命中时会提前返回（幂等语义），而重放恰恰要绕开那条路——对既有事件重新匹配、复位/新建唤醒项。所以把 `match_type` + `where` + 定向 `target_agent_id` + 回灌防护抽到 `domain/matching.py`，发布与重放共用一份算法；重放**不套每日预算与合并**（人的显式决定不该被预算裁掉，也不该被同类事件合并掉），但保留 60s 回灌防护——它是安全边界，不是礼貌。
> - **投递三档的判定在 domain**：`pending = queued/claimed/running`、`delivered = done/coalesced`、`failed = dead`，另加 `discarded`；**没见过的状态落 `unknown` 而不是硬塞进三档**——把未知状态算成 pending，会让后台在真出事时看起来一切正常。丢弃是**状态迁移**（dead → `discarded`，`wake_queue.status` 是 TEXT，无迁移），事件与唤醒项都不删行。
> - **DLQ 丢弃端点不在 §四原表里**：原表只列了列表与重投，§3.6 却要求「标记丢弃且必须 reason」。丢弃必须落审计（`event.dlq_discard`，reason 进 detail），否则「这条为什么没投」无从回答；权限复用 `event:dlq:write`（丢弃与重投同属「对死信做决定」）。
> - **agent 过滤走 `wake_queue` 而不是事件 subject**：`agent` 问的是「投给谁了」，用 `event.id IN (SELECT event_id FROM wake_queue WHERE agent_id=?)` 子查询实现，不对 `event` 做 join（join 会让一条事件按唤醒项数重复出现）。
> - **手动发事件只放行 P0/P1**：P2 是「合并后再唤醒」的噪音级事件，人工制造它没有意义；`body.origin` 被忽略并强制 `admin:{admin_user.id}`，否则后台事件能冒充 `rule` / `agent:{id}`，回灌防护与审计口径同时失真。发布后仍走 `PublishEvent` 的类型注册 / 预算 / 合并 / 回灌全流程。
> - **未做**：订阅的**写**入口（改 `on` / `where` / `priority` / `budget` 仍跳 Agent 详情，本片只做只读）。

> **已落地（2026-11-22，订阅查看 / 跨 agent 反查）**：`/admin/events` 的「订阅」tab + `GET /api/v1/admin/events/subscriptions`、`GET /api/v1/admin/events/subscriptions/{agent_id}`（`backend/app/shared/events/application/admin.py` 的 `ListSubscriptions` / `GetSubscription`、`domain/matching.py` 的 `subscription_covers` / `expand_patterns`、`infrastructure/directory.py` 的 `SqlAgentDirectory`、`frontend/src/admin-v2/pages/events/EventsPage.tsx` 的 `SubscriptionsTab`）。**不加权限点（复用 `event:stream:read`）、不加迁移**。
>
> - **`event_type` 过滤必须走 `match_subscription`，不能落成 SQL 精确匹配**：`wake_policy.on` 支持 `market.*` 通配，`on @> '["market.limit_up"]'` 会把通配订阅漏掉——排查「这条事件为什么没唤醒任何人」时给出「没人订阅」是最坏的错误答案。`subscription_covers(policy, event_type)` 构造一条只含类型的探针事件交给同一份算法，通配规则只有 `domain/matching.py` 一处。
> - **探针刻意抹掉 `where`**：`where` 的条件要落在**具体事件的 payload** 上（`change_pct >= 9.5` 之类），清单页只有「类型」没有「那条事件」。抹掉 `where` 意味着带条件的订阅照样出现在清单里、条件原样随行返回，由管理员自己判断；**不抹掉就会让这类订阅静默消失**，比多显示一行危险得多。定向 / 回灌防护靠探针的空 payload 与 `admin:subscription-probe` origin 恒为 False。
> - **这是订阅清单，不是 agent 清单**：没有 `wake_policy` 行的 agent 不出现——「没配过订阅」和「配了空列表」是两件事，混在一起会让管理员去追一个根本不存在的 agent。详情端点则对没有 `wake_policy` 行的 agent 回 **404 `subscription.not_found`**，因为「这个 agent 没配订阅」和「没这个 agent」必须分得开。
> - **`subscribed_to_event_type` 是三态**：传了 `event_type` 是 `true`、没传是 `null`。**不编 `false`**——那会把「没筛选」显示成「不订阅」。
> - **`agent_name` 可以为 `null`**：`agent` 行已不存在（软删残留）时不给 id 冒充名字，也不逐行 `session.get`（一页一次 `IN (...)` 批量查，避免每页 50 行放大成 51 次往返）。
> - **孤儿订阅默认排除、隐藏但告知**：`agent` 行已不存在的 `wake_policy` 行不可能再唤醒任何人，默认不返回（真库 48 行里有 44 行是孤儿，不排除就等于把页面做成噪声）；响应带 `orphan_count` 告诉管理员被挡掉几条，`include_orphans=true` 才返回，前端整行置灰并标「agent 已删除」。详情端点按 id 直接取，孤儿本就不该有详情（404 `subscription.not_found`）。
> - **`matched_event_types` 在后端展开**：`market.*` 覆盖哪些类型只有 `domain/catalog.py` 的 `EVENT_SEVERITY` 知道，展开后前端不用硬编 46 个类型；前端的事件类型下拉直接复用 `lib/event-catalog.ts` 的 `EVENT_TYPES` 镜像。
> - **事件详情里的「查看订阅者」**：切到订阅 tab 并带上该事件类型做过滤，把「这条事件投给了谁」和「谁订阅了这类事件」连成一条路径。
> - 真库只读实测（2026-11-22，`ListSubscriptions` / `GetSubscription` 直连真库跑一遍）：`wake_policy` **48 行**，`agent` 表只有 **4 行**（`awu` / `awu-alpha` / `awu-beta` / `smoke-tmp-25431-renamed`），所以 **44 行的 `agent_name` 为 `null`**（显示成 `#<id>`）——软删残留的极端样本，正好验证了「不拿 id 冒充名字」这条口径。`on` 里普遍含 `schedule.*` / `market.*` / `risk.*` 三条通配，传 `event_type=market.limit_up` → **48 条全命中**；若落成 SQL 精确匹配会是 **0 条**，这就是「必须走 `match_subscription`」的实证。`GetSubscription(agent_id=2)` 展开出 **28** 个类型、`recent_wakes` 10 条且 id 倒序（64…45）。

### 3.7 审计日志（audit）

> **已落地（2026-11-22，只读检索 + trace 视图 + 导出 + 来源 IP）**：`/admin/audit` 页面 + `GET /api/v1/admin/audit`、`GET /api/v1/admin/audit/trace/{trace_id}`、`GET /api/v1/admin/audit/export`（`backend/app/system/api/admin_audit_routes.py` + `frontend/src/admin-v2/pages/audit/AuditPage.tsx` / `AuditTraceSheet.tsx`）。检索与 trace 读 `audit:log:read`；导出读 `audit:log:export`（本片唯一新增权限点，由迁移 `20261203_audit_client` 授予 `operator` / `super_admin`）。服务端真分页：`total` 与数据页同一条 where，`page` 越界收敛到最后一页。

| 功能 | 说明 | 现状 |
|---|---|---|
| 检索 | `action`（精确）/ `actor_type` / `actor_id` / `subject_type` / `subject_id` / `trace_id` / `result` / `since` / `until`，服务端分页（默认 50 条/页，上限 200） | ✅ |
| 详情 | 行内展开 `detail` jsonb 原文 + 结果 + trace + **来源（`client_ip` · `user_agent`）** | ✅ |
| trace 视图 | `GET /admin/audit/trace/{trace_id}`：按 `trace_id` 聚合一条业务链路上的全部审计与事件（各按 id 升序），`summary` 给 `audit_count` / `event_count` / `actions` / `first_at` / `last_at` / `duration_ms` / `truncated` | ✅ 行内 trace 可点开抽屉看时间线 |
| 导出 | `GET /admin/audit/export?format=csv\|jsonl`，同步流式（`StreamingResponse`），硬上限 **50 000 行**，超出回 400 `audit.export_too_large`（`detail: {matched, limit}`，先缩时间范围） | ✅ |

- **append-only**：后台**没有删除/修改入口**，只有查询与导出。检索端点只有 `GET`，`backend/tests/test_admin_audit_read.py` 会红着拦住新加的写方法。
- **trace 视图的上限与 404 口径**：审计最多 500 条、事件最多 200 条，超了 `summary.truncated=true` 而不是静默截断；`audit` 为空才 404 `audit.trace_not_found`，`events` 为空是正常情况（不是每条审计都有对应事件），回 200 且 `event_count=0`。事件查询走 `event.trace_id`（本片给该列补了 `ix_event_trace_id`）。
- **导出为什么是同步流式而不是异步任务**：异步导出要引入「任务表 + worker + 结果存储 + 下载链接」，是另一个子系统；审计表在本项目规模下（落地时真库 850 行）同步流式足够，50 000 行硬上限把内存与耗时都框住了。
- **CSV 注入防护**：单元格以 `=` `+` `-` `@` 开头时前面加 `'`（OWASP 建议）——`actor_id` 与 `detail` 里有用户可控字段，导出的 CSV 被 Excel 打开会执行公式。CSV 带 UTF-8 BOM、`detail` 用 `json.dumps(ensure_ascii=False)` 塞一格（`csv` 模块负责引号转义）；`created_at` 一律北京时间 ISO（`Asia/Shanghai`）。
- **CSV 中文、JSONL 原样**：CSV 是给人用 Excel 看的，表头（编号/时间/操作者类型/操作者/动作/对象类型/对象/链路/结果/来源 IP/客户端/详情）与 `actor_type`/`action`/`subject_type`/`result` 四列都译成中文，映射在 `shared/audit/actions.py`（`action_label()` / `actor_type_label()` / `result_label()` / `subject_type_label()`）；JSONL 是给机器读的，一个 code 都不译，两者靠 `test_labels_inventory.py` + `test_admin_audit_export.py` 兜着。
- **来源 IP/UA 的信任边界**：`X-Forwarded-For` 只在 `TRUST_PROXY_HEADERS=true` **且 TCP 对端命中 `TRUSTED_PROXY_CIDRS`** 时才采信（`shared/kernel/proxy_trust.py`；直连客户端的伪造值一律忽略），默认 `false`（否则任何客户端都能自报 IP 冒充别人）。审计 `client_ip` 与管理员登录 IP 锁定共用同一函数：`X-Forwarded-For` **从右往左跳过 `TRUSTED_PROXY_CIDRS` 内的代理**，取第一个非可信地址（最左可被客户端伪造，最右在前层代理追加时是所有用户共用的代理地址）；整链可信或无 XFF 时回退 TCP 对端。反代部署须设 `TRUST_PROXY_HEADERS=true` 并把反代地址加进 CIDR 列表，否则 IP 维度会塌缩成代理 IP（见 `deployment.md`）。没有请求上下文的审计（定时任务、事件重放、测试）两列为 `NULL`——`record()` 从 contextvar 兜底取，取不到不报错。
- **过滤值是枚举**：`actor_type` ∈ owner/agent/system/admin、`result` ∈ success/rejected/failed，非法值回 **400** `audit.invalid_filter`（不给 200 空列表——拼错一个字母就悄悄查空，是审计查询最坏的失败模式）；`since`/`until` 收 ISO 时间，不带时区按上海墙上时间换算成 UTC。
- 前端改任一过滤条件自动回到第 1 页；行点击/再点收起详情面板；trace_id 点开抽屉（不新开路由），导出按钮按当前检索条件下载，无 `audit:log:export` 的角色不显示该按钮。
- 管理员的每个写操作必须落 `actor_type='admin'`、`actor_id=admin_user.id`。

### 3.8 任务管理（system）

| 功能 | 说明 | 状态 |
|---|---|---|
| 任务列表 | `scheduler.status()` 的 daily/interval 任务 + `app.state.trading.matcher`，展示计划、下次执行、最近结果、耗时 | ✅ |
| 手动操作 | 立即执行（`run_now` / matcher `run_once`）/ 暂停 / 恢复 | ✅ |
| 历史 | `task_run` 表（append-only，running→ok/error 同一行），按任务筛选 + 服务端分页 | ✅ |
| 锁与租约 | 锁持有者与租约到期时间（`collection-schedule.md` §三），卡死可强制释放（reason 必填） | ❌ 下一片：当前单进程部署，代码里没有 `collector_lease`/`pg_try_advisory_lock` 调度锁 |

- **暂停落配置**：`task.<slug>.enabled`（`task` 分组，复用配置中心的乐观锁 + `config.update` 审计）；`DataScheduler.enabled()` 同时认 `collection.<endpoint>.enabled` 与 `task.<name>.enabled`，任一为 false 即停。任务名里的 `:` 与 `-` 在配置键里归一成 `_`（`config.py` 的键名规则不允许这两个字符）。
- **下次执行**：daily 走交易日历（`index_kline` 倒推）跳过周末/节假日，读不到日历就退回按日历日估算；interval/matcher 按「上次开始 + 间隔」，从未跑过则留空——不编造时间。
- **暂停不打断在跑的一轮**：只停后续触发；task_run 历史不删不改。恢复后节律任务从此刻重新冷却一个完整间隔（不补跑暂停期间欠下的轮次），daily 任务回到时点触发。
- **历史写失败不拖垮任务**：`SqlTaskRunRecorder` 自吞异常只记日志，调度循环照跑。
- **matcher 只在交易时段跑**：非时段不写 task_run（否则每 3 秒一行空账）；手动「立即执行」随时可触发，在跑返回 **409 `system.matcher_running`**（PR #465 八轮 P3 补齐：稳定码进 `data.code`，`detail` 只有 `name`——真在跑则等那一轮跑完再重试；PR #465 九轮 P1 已收掉曾把运行位卡死的早失败路径——置运行位后台账 await 抛错/被取消现无条件经 try/finally 清位、健康态落 `error`，不再产生卡死的 409）。
- **手动「立即执行」与定时共用当日重试预算**（A2 四轮补单 P2，六轮 P3 补齐机器码）：启用 `daily_retry_backoff` 的任务（三条赛事作业）被手动触发时也过同一个 `_daily_retry_can`——退避未到 → **409 `system.daily_retry_backoff`**、当天已达上限（6 次含首跑）→ **409 `system.daily_retry_cap`**（稳定码进 `data.code`，与 `detail.reason` 同名段），`detail` 带 `attempts_today` 与 `retry_after_seconds`（冷却=下一档退避秒数；封顶=距自然日重置秒数——预算按 CN 自然日计，等完退避档不放行）；两条的建议秒数与 message 同源、只算一遍。被预算拒时不写重试台账、不跑任务、不落一条假成功的 `task_run`。预算台账在调度器进程内，重启当天重新起算（已知边界）。收盘作业另有业务闸门：非交易日终局跳过 `non_trading_day`、早于 15:10 可重试跳过 `before_reflect_window`（见 `docs/collection-schedule.md`）。
- **手动「立即执行」其余三条拒绝码**（PR #465 七轮 P3）：任务正在运行中 → **409 `system.task_running`**（`detail` 只有 `name`，**无 `retry_after_seconds`**——在跑多久取决于任务本身，等它跑完即可重试，不给假秒数）；`WEEKLY_MANUAL_BYPASS_CAP=false` 的周更任务手动触发：尝试历史读不出 → **409 `system.weekly_history_unavailable`**、当天已达上限（4 次）→ **409 `system.weekly_daily_cap`**。三条稳定码都进 `data.code`，`detail.reason` 旧段位保留不动（与 `system.daily_retry_*` 同一处理方式）；两条 weekly 的「等到何时」按 CN 自然日重置（周更当日台账跨 0 点重起），历史不可读则在 `task_run` 恢复可用后重试。四轮 changelog 段按当时的旧式裸码 `weekly_daily_cap` 口径写了文档（现行码为 `system.weekly_daily_cap`）、当时代码还没这个码（`data.code` 恒为默认 `conflict`），本轮补齐即对齐。

### 3.9 管理员账号（仅 super_admin）

- 增删改查、角色分配、启用/禁用、重置密码（生成一次性临时密码）、强制登出。
- 不能删除自己、不能降级最后一个 `super_admin`。
- 所有账号操作写审计。

> **已落地（2026-11-22）**：`/admin/admins` 页面 + `GET/POST/PUT/DELETE /api/v1/admin/admins*`（`backend/app/identity/application/admin_accounts.py` 六个用例、`infrastructure/admin_repository.py` 补 `update_user` / `delete_user` / `count_active_super_admins`、`api/admin_admin_routes.py`、`frontend/src/admin-v2/pages/admins/AdminsPage.tsx`）。**不新增权限点、不新增迁移**：端点全部走 `SuperAdminDep`（`require_admin("*")`），`admin:user:*` 由 `super_admin` 的 `*` 通配覆盖。两条硬约束在域用例内判定（`admin.cannot_delete_self` / `admin.last_super_admin`），约束触发的拒绝也落 `result="failure"` 审计；重置密码强制 `must_change_password` 并撤销该管理员全部会话，临时明文只出现一次。前端对「自己」与「最后一个启用中的超管」先禁用按钮，后端校验才是准绳。角色清单随列表响应返回，前端不再单独拉一次。

### 3.10 Dashboard 总览

- 系统健康（DB / 事件流 / 采集）、当日事件量与失败数、活跃 agent 数、进行中比赛、风控告警、待审批报名、任务失败 Top。
- 只读聚合，数据源 `GET /admin/overview`，10s 轮询。
- **配置与采集入口卡（2026-12-21）**：页头下方列出「配置中心」「数据接口」快捷按钮和两行直达卡——「搜索并修改配置项」→ `/admin/config`，「竞价过程帧（09:15–09:25）」→ `/admin/datasources?focus=auction_process`（副文案标明 `auction_process`、默认关闭、打开即时生效）。均为静态链接，不新增查询。

## 四、后端 API 契约（`/api/v1/admin/*`）

统一 envelope 与错误码同 `api-reference.md`；每个端点声明所需权限点，`Depends(require_admin("..."))` 校验。

### 认证

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/admin/auth/login` | 登录，签发 httpOnly 会话。需 `X-Admin-Request: 1`；失败 401「用户名或密码错误」（不回显账号是否存在）；锁定/限流 **429 `auth.rate_limited` + `Retry-After`** |
| POST | `/admin/auth/logout` | 登出（revoke 当前会话） |
| GET | `/admin/me` | 当前管理员 + 权限点 |
| POST | `/admin/auth/password` | 改密（旧密码校验，改后全端 revoke） |
| GET | `/admin/auth/sessions` | 我的会话列表 |
| DELETE | `/admin/auth/sessions/{id}` | 踢下线 |
| GET | `/admin/health` | 后台健康检查（app/env/time），不依赖 `/health` 是否被网关放行 |

> 以上认证端点已在切片 A 落地（`backend/app/identity/api/admin_routes.py`）。

### 比赛

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/contests?status=&page=` | `contest:contest:read` |
| POST | `/admin/contests` | `contest:contest:write` |
| GET/PUT | `/admin/contests/{id}` | read / write |
| POST | `/admin/contests/{id}/publish` | `contest:contest:write` |
| GET | `/admin/contests/{id}/applications` | `contest:contest:read` |
| POST | `/admin/contests/{id}/applications/{aid}/approve` | `contest:apply:approve` |
| POST | `/admin/contests/{id}/applications/{aid}/reject` | `contest:apply:approve` |
| POST | `/admin/contests/{id}/start` | `contest:settle:write` |
| POST | `/admin/contests/{id}/recalculate` | `contest:settle:write` |
| POST | `/admin/contests/{id}/settle` | `contest:settle:write` |
| POST | `/admin/contests/{id}/eliminations/{agent_id}/revoke` | `contest:settle:write` |

### 用户

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/users?q=&status=` | `identity:user:read` |
| POST | `/admin/users` | `identity:user:write` |
| POST | `/admin/users/{id}/password` | `identity:user:write` |
| POST | `/admin/users/{id}/unlock` | `identity:user:write` |
| PATCH | `/admin/users/{id}` | `identity:user:write` |
| DELETE | `/admin/users/{id}?confirm=<username>` | `identity:user:write` |

> 列表返回 `{items, count}`，每项含 `agent_count` / `account_count`（账户只数未归档的）与 `trades` / `positions` / `ledger` / `entries` / `deletable`（前端据此禁用删除按钮）。重置口令的明文只在这一次响应里出现；body 为 `{password?, revoke_agent_credentials?}`，后者默认 `true`（全量轮换），响应带 `agent_credentials_revoked` 回显实际生效值，审计 `detail` 同样记录。删除要求 `confirm` 与用户名完全一致，有账务或比赛记录返回 409 `user.has_history`。

### Agent

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/agents` | `agent:agent:read` |
| GET | `/admin/agents/{id}` | `agent:agent:read` |
| PATCH | `/admin/agents/{id}` | `agent:agent:write`（body `{role?, playbook_id?}`，`role` 只改不删、`playbook_id: null` 解绑） |
| GET | `/admin/agents/{id}/tools` | `agent:agent:read`（工具清单：item 436 · S1 起全量直通，`tools` 每项 `visible=true`、`capability` 空串，`locked`/`hidden` 恒空、`strategy_config_enabled` 恒 true；`capabilities` 仍回显给下单闸门；字段留在原地兼容旧前端） |
| PATCH | `/admin/agents/{id}/capabilities` | `agent:agent:write`（body 必须显式带 `capabilities_override: string[] \| null`；数组=整份替换、`null`=跟随角色；未知能力 400 `agent.capabilities_invalid`；审计 `admin.agent.capabilities`） |
| GET | `/admin/agents/{id}/subscriptions` | `agent:agent:read`（唤醒订阅结构化：`items[{pattern, source: role\|playbook\|manual, default}]` + `on/where/priority/budget` + 预设来源；与 owner 端订阅同一份 `DescribeAgentPresets` 口径） |
| PATCH | `/admin/agents/{id}/status` | `agent:agent:freeze`（body `{status: active\|paused\|disabled}`；`disabled` 终态，再改 409 `agent.status_terminal`） |
| PATCH | `/admin/agents/{id}/mandate` | `risk:mandate:write`（5 字段可选：4 个风控值 + `autoexec_enabled`；越界 422 `agent.mandate_invalid`，单票>总仓 422 `agent.mandate_inconsistent`） |
| GET | `/admin/agents/{id}/apikeys` | `agent:agent:read`（脱敏，无 `key_hash`） |
| POST | `/admin/agents/{id}/apikeys/{key_id}/revoke` | `agent:credential:rotate`（置 revoked 不删行；跨 agent 404 `apikey.not_found`） |
| GET | `/admin/agents/{id}/audit` | `audit:log:read` |
| PUT | `/admin/agents/{id}/permission-mode` | `agent:agent:write`（按 provider 广告档位设置/清除逐 agent 权限档位；DSH 无 mode → 422 `agent.permission_mode.unsupported`；审计 `admin.agent.permission_mode`；不绕过风控硬闸） |
| GET | `/admin/agents/{id}/cost?days=7` | `agent:agent:read`（当日用量分实测/估算、四档上限、剩余额度、被拦次数、近 N 天曲线；口径见 [cost-budget](cost-budget.md)） |
| GET | `/admin/cost?page=&page_size=` | `agent:agent:read`（全平台按当日消耗倒序，用于「谁最贵」） |

> 强制撤销全部 session（`/sessions/revoke`）与重签 apikey（`/apikey/rotate`）尚未建设。

### 配置

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/config?group=` | `config:param:read` |
| PUT | `/admin/config/{key}` | `config:param:write`（body 含 `old_value` 乐观锁） |
| GET | `/admin/config/{key}/history` | `config:param:read` |
| POST | `/admin/config/{key}/rollback` | `config:param:rollback` |

### 风控

| 方法 | 路径 | 权限 | 返回 |
|---|---|---|---|
| GET | `/admin/risk/status?status=active\|cleared\|all` | `risk:param:write`（只读） | `{as_of,today,kill_switch,breakers[],anomaly_thresholds}` |
| POST | `/admin/risk/kill-switch` | `risk:killswitch:write` | `{enabled,by,reason,since,changed}` |
| POST | `/admin/risk/breakers/{id}/clear` | `risk:killswitch:write` | 被解除的熔断记录 |
| GET | `/admin/risk/checks` | `risk:param:write` | `{status,checked_at,checks[{name,label,status,detail,metrics,latency_ms}]}`；`status` 取最高严重度（fail > warn > ok），只读、不落审计 |

- **原计划的 `/admin/risk/anomaly-pause/{id}/resume` 并入 `breakers/{id}/clear`**：异常暂停就是一条
  `kind=anomaly_pause` 的熔断记录，「解除」在所有熔断种类上是同一个动作（人工签字 + 留痕），
  单独一个 resume 路由会让「解除」出现两套口径。
- 读用 `risk:param:write` 是沿用既有权限点的妥协（risk 域没有独立 `*:read`），**新增读权限点等于新增迁移**，
  本切片不做；写一律要求 `risk:killswitch:write`。

### 数据接口

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/datasources` | `datasource:endpoint:read` |
| PUT | `/admin/datasources/{id}` | `datasource:endpoint:write` |
| POST | `/admin/datasources/{id}/probe` | `datasource:task:run` |
| POST | `/admin/datasources/{id}/run` | `datasource:task:run` |
| GET | `/admin/datasources/health` | `datasource:endpoint:read` |
| GET | `/admin/datasources/gaps` | `datasource:endpoint:read` |

### 数据健康

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/data-health` | `config:param:read` |
| GET | `/admin/data-health/tables` | `config:param:read` |
| POST | `/admin/data-health/repair` | `config:param:write` |
| POST | `/admin/data-health/repair-all` | `config:param:write` |
| POST | `/admin/data-health/orphan-accounts/{id}/archive` | `config:param:write` |

响应 `data`：`{as_of, latest_trade_date, summary:{ok,warn,fail}, tables[], orphans{}, anomalies[]}`；日期一律 `YYYY-MM-DD`，`as_of` 为带时区 ISO。每张表另带 `repair`（`{kind,what,supports_date,description}` 或 `null`）与 `unrepairable_reason`（字符串或 `null`），两者互斥且必有一个非空。

修复请求体 `{tables: [...], mode: "dry_run" | "apply"}`（`mode` 缺省 `dry_run`），响应 `data`：`{outcomes: [{table, kind, ok, detail, missing_dates[]}], mode}`。`tables` 为空或含未知表名一律 **422**。

`POST /admin/data-health/repair-all` 不需要表清单：服务端重新体检一遍，只对 `repair.mode=auto` 的表跑修复，其余原样返回。请求体 `{mode}`，响应 `data`：`{outcomes[], skipped: [{anomaly, severity, repair:{mode,reason}, reason, table}], mode}`；一条能自动修的都没有时 `outcomes` 为空、**不触发任何采集**。

`POST /admin/data-health/orphan-accounts/{id}/archive` 请求体 `{dry_run}`（缺省 `true`），响应 `data`：`{applied, dry_run, allowed, refusal, preview:{account_id, principal_id, name, cash, frozen_cash, open_positions[], would_archive_rows, deletes_rows:false, active_accounts_before, active_accounts_after}}`。`allowed=false` 时 `refusal` 说清是哪条守卫拦下的；账户不存在 404 `not_found`。

### 事件

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/events?type=&severity=&agent=&trace_id=&dedupe_key=&from=&to=&page=&page_size=` | `event:stream:read` |
| GET | `/admin/events/{id}` | `event:stream:read` |
| POST | `/admin/events/{id}/replay` | `event:stream:replay` |
| GET | `/admin/events/dead-letters?page=&page_size=` | `event:stream:read` |
| POST | `/admin/events/dead-letters/{id}/requeue` | `event:dlq:write` |
| POST | `/admin/events/dead-letters/{id}/discard` | `event:dlq:write` |
| POST | `/admin/events/publish` | `event:stream:replay` |

**事件权限的口径（2026-11-22 定）**：三个点位 `event:stream:read` / `event:stream:replay` / `event:dlq:write` 全部复用迁移 `20261120_b7c1d2e3f4a5_admin_auth` 已种子的授权，**不新增权限点、不新增迁移**。

- 手动发事件用 `event:stream:replay`：它和重放是同一件事——「以人的身份让某个事件再发生一次」，只是来源从既有事件换成人工填的表单。给它单独开 `event:stream:write` 会把「重放」与「手工发」拆成两个词，而它们的风险面完全一样（都会唤醒 agent、都会落审计）。
- 丢弃死信用 `event:dlq:write`：重投与丢弃都是「对死信做决定」，拆成两个点位没有语义价值。
- 过滤值是**枚举**：`severity` 只收 0/1/2、`type` 只收 `event-catalog.md` 已注册的类型，非法值返回 **400**（`event.invalid_filter`）而不是 200 空列表——拼错一个字母就悄悄查出空，是事件检索最坏的失败模式。`from`/`to` 收 ISO；不带时区的按上海墙上时间换算 UTC（`time-semantics.md`）。

### 任务

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/tasks` | `task:job:read` |
| POST | `/admin/tasks/{name}/run` | `task:job:run` |
| POST | `/admin/tasks/{name}/pause` / `resume` | `task:job:pause` |
| POST | `/admin/tasks/locks/{name}/release` | `task:job:run`（下一片：当前无调度锁） |
| GET | `/admin/tasks/history?name=` | `task:job:read` |

任务端点的 `name` 是调度器注册名（如 `pools` / `seal:10:00` / `matcher`），不是配置键；配置键由后端归一成 `task.<slug>.enabled`。

### 渠道

| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/channels/apps` | `notification:notification:read` |
| PUT | `/admin/channels/apps/{provider}` | `notification:*`（写入/启用/清空密钥，缺省保留旧值） |
| POST | `/admin/channels/apps/{provider}/import-env` | `notification:*`（env → DB 的一次性迁移） |
| POST | `/admin/channels/apps/{provider}/test` | `notification:*`（换 token 探活，不写库） |
| GET | `/admin/channels/bindings?provider=&target_kind=&target_id=&user_id=&enabled=` | `notification:notification:read` |
| GET | `/admin/agents/{agent_id}/channels` | `notification:notification:read`（该 agent 的绑定（外部 id 掩码）+ 可用 provider 状态 + 可选枚举，S3） |
| POST | `/admin/agents/{agent_id}/channels/bindings` | `notification:notification:write`（管理员代配 `external_id`，S3） |
| PATCH/DELETE | `/admin/agents/{agent_id}/channels/bindings/{binding_id}` | `notification:notification:write`（改策略 / 软解绑，S3） |
| POST | `/admin/agents/{agent_id}/channels/link-codes` | `notification:notification:write`（生成配对码，S5） |
| GET | `/admin/channels/identities?provider=&user_id=&trusted=` | `notification:notification:read` |
| PATCH | `/admin/channels/identities/{id}` | `notification:notification:write`（`trusted` / `display_name`） |
| DELETE | `/admin/channels/identities/{id}` | `notification:notification:write` |
| GET | `/admin/channels/deliveries?provider=&status=&event_id=&page=&page_size=` | `notification:notification:read`（投递账本按行分页，`created_at` 倒序，S6a） |
| POST | `/admin/channels/deliveries/{id}/retry` | `notification:notification:write`（仅 `failed`/`skipped` 行可重投，S6a） |
| GET | `/admin/channels/rooms` | `notification:notification:read`（绑定目标下拉的房间只读投影） |

**应用回显 `data`**：`{provider, app_id, has_secret, secret_hint, has_verification_token, has_encrypt_key, source: env|database|none, enabled, configured, callback_url, missing[]}`，响应头 `Cache-Control: no-store`。`app_id` 前 6 后 4 掩码，`secret_hint` 只给末 4 位，**无明文回读接口**。

**写凭据请求体**：`{app_id?, agent_id?, secret?, verification_token?, encrypt_key?, encoding_aes_key?, token?, enabled?, callback_override?, clear_secrets?: ["app_secret"]}`——**缺省字段保留原值**，只有列进 `clear_secrets` 的密钥字段才清空（名字必须是该 provider 的密钥字段，否则 422 `channel.unknown_credential`）；env 已提供**不再 409**，写库成功后以库为准。

**管理员代配绑定请求体（S3）**：`{provider, target_type: user|group, target_id, reply_mode?, enabled?, external_name?}`。`agent_id` 只从路径取，`target_kind="agent"`、`owner_user_id`、`external_type(user|chat)`、`direction` 全由后端推导——请求体不接受，跨 agent 的越权只能靠路径 + 归属校验兜。**写前校验**：该 provider 的 `channel_app` 没配全 → 409 `channel.provider_unconfigured`（页面把「新增绑定」置灰并链到本页）；同一外部会话已有启用绑定 → 409 `channel.binding_conflict`；同一 agent 已有启用出站绑定时**开新关旧**（`ux_channel_binding_active_outbound`，多 IM 单选）。响应只回 `external_id_masked`，审计 `channel.bind` 的 detail 不含外部 id。owner **不开放按 `external_id` 直接建绑定**——owner 只能走配对码（见 [api-reference](api-reference.md) `/my/agents/{id}/channels/*`），管理员代配是唯一按 `external_id` 建口的入口。

**投递账本列表（S6a）**：`event_delivery` 一行一条投递，五态 `produced → delivered → claimed → consumed → acked`，另有两条终态 `skipped`（出站闸门拒绝，`gate` 记原因）与 `failed`（退避耗尽 `max_attempts`）。`items[]` 每项 `{id, event_id, event_type, subject_type, subject_id, provider(=consumer_kind), consumer_kind, consumer_id, mode, status, gate, outcome, attempts, max_attempts, next_attempt_at, external_ref, last_error, delivered_at, claimed_at, consumed_at, acked_at, created_at, updated_at, retryable}`，**不下发 `payload`**（可能含 agent 回复全文）。`provider` 只收 `feishu`/`wecom`/`user`/`room`/`notification`（`channel.unknown_consumer`），`status` 只收五态 + `skipped`/`failed`（`channel.unknown_delivery_status`），非法值 422 而不是空列表。**`consumer_id` 掩码口径**：只有 `provider=feishu` 的 open_id/chat_id 走前 4 后 4（与绑定/身份同一函数），平台内部消费者（user/room/notification 的 id）原样返回。

**手动重投（S6a）**：只允许 `status ∈ {failed, skipped}` 的行，重置为 `delivered`、`attempts=0`、`next_attempt_at`/`lease_until`/`outcome` 清空，`gate` 与 `last_error` 留作历史；下一轮 dispatcher 认领时再 `attempts+1`。**重投只重置账本行，不绕过出站闸门与绑定校验**——绑定仍停用时下一轮仍会被 `binding_disabled` 跳过（漏出的行能重复出现，但不会真发出去）。其余状态（`acked`/`delivered`/`claimed`/`consumed`/`produced`）返回 **409 `delivery_not_retryable`**（防把已成功的重复推送）；`id` 不存在返回 **404 `delivery_not_found`**；查与改之间被 dispatcher 认领走同样按 409 处理。审计 `channel.delivery.retry`（`actor_type=admin`，detail 含 `previous_status` / `gate` / `event_id`，不含外部 id）。

### 审计 / 管理员 / 总览


| 方法 | 路径 | 权限 |
|---|---|---|
| GET | `/admin/audit?action=&actor_type=&actor_id=&subject_type=&subject_id=&trace_id=&result=&since=&until=&page=&page_size=` | `audit:log:read` |
| GET | `/admin/audit/trace/{trace_id}` | `audit:log:read` |
| GET | `/admin/audit/export?format=csv\|jsonl&<同上过滤参数>` | `audit:log:export` |
| GET | `/admin/admins` | 列表 + 角色清单（`super_admin`） |
| POST | `/admin/admins` | 新建（密码可空自动生成，`super_admin`） |
| PUT | `/admin/admins/{id}` | 改显示名 / 角色 / 启停用（`super_admin`） |
| DELETE | `/admin/admins/{id}` | 删除（`super_admin`） |
| POST | `/admin/admins/{id}/password` | 重置为一次性临时密码（`super_admin`） |
| POST | `/admin/admins/{id}/logout` | 强制登出，撤销全部会话（`super_admin`） |
| GET | `/admin/overview` | 登录即可 |

**管理员账号权限的口径（2026-11-22 定）**：§1.3 / 本节曾写 `admin:user:*`，但这组权限点从未种进 `admin_role`；**不新增权限点、不新增迁移**，六个端点统一用 `SuperAdminDep`（= `require_admin("*")`），只有 `super_admin` 能进。这比自定义权限点更窄，不会把账号管理能力误授给 `operator`。

**审计读权限的口径（2026-11-22 定）**：`GET /admin/audit` 复用既有 `audit:log:read`，**不新增 `audit:*` 权限点**。

- 理由一：`audit:log:read` 早已在 §1.3 声明、迁移 `20261120_b7c1d2e3f4a5_admin_auth` 授予 `analyst` / `operator`，语义就是「看审计」——新增一个同义点位等于把同一件事拆成两个词。
- 理由二：新增权限点必须走迁移（角色授权表要插行），而这条端点**只读**，拿不到任何写能力；为一个纯读端点加迁移，收益是零、后续角色对齐的成本是持续的。参考同一切片里的 `/admin/risk/status`：risk 域没有 `*:read`，读也复用 `risk:param:write`，同一个取舍。
- 代价：`audit:log:export` 与 `audit:log:read` 会分家——导出=把审计数据搬出系统，值得单独授权。2026-11-22 落地导出时该点仍没有种子（迁移 `20261120_b7c1d2e3f4a5_admin_auth` 只种了 `audit:log:read`），故新增迁移 `20261203_audit_client` 把 `audit:log:export` 授予 `operator` / `super_admin`（`super_admin` 本有 `*`，显式插入是为了角色清单可读、且不依赖通配口径）；`analyst` / `viewer` 仍只有 `read`。谁拿到 `audit:log:read` 就能看全部审计行（含 `detail` 里的下单金额、账户号），所以这个点只给「分析 + 运维」两类角色，不给仅看事件的 viewer。

## 五、数据模型（新增表）

```sql
-- 管理员账号
admin_user(
  id uuid pk, username text unique not null, password_hash text not null,
  display_name text, role text not null references admin_role(name),
  status text not null default 'active',          -- active | disabled
  failed_attempts int not null default 0, locked_until timestamptz,
  last_login_at timestamptz, created_at timestamptz, updated_at timestamptz
)

-- 角色 → 权限点
admin_role(name text pk, description text, permissions jsonb not null)

-- 后台会话（token 只存 hash）
admin_session(
  id uuid pk, admin_user_id uuid references admin_user(id),
  token_hash text unique not null, ip inet, user_agent text,
  expires_at timestamptz, idle_expires_at timestamptz,
  revoked_at timestamptz, created_at timestamptz
)
```

- 初始化迁移内置 4 个角色种子（`super_admin` / `operator` / `analyst` / `viewer`）。
- 审计复用 `audit_log`，`actor_type='admin'`；**不单独建后台审计表**。
- 登录失败记录复用 `failed_attempts` + `audit_log(action=admin.login.failed)`。

## 六、前端实现约定

> 现行约定针对 v2（`frontend/src/admin-v2/`）。旧 v1 `/admin` 实现约定见 §2.2 历史注记；旧页面/组件文件已在 T5.2 删除。

| 项 | 规则 |
|---|---|
| 路由 | `react-router` 嵌套路由挂 `/admin-v2/*`（`admin-v2/App.tsx`）；24 条元数据在 `admin-v2/routes.tsx`（`name`/`path`/分组/Tab/权限/面包屑/`detailPath`），页面懒加载映射在 `admin-v2/page-registry.ts`；`login`/`403` 独立壳外，其余包 `RequireAdminV2 → AdminShell`；末位 `*` 进 `NotFoundPage`。T5.1 起 `/admin/*` 同挂 `AdminV2App`（前缀感知内链/401/403 回跳）；T5.2 已删旧 v1 页面/组件文件 |
| 守卫 | `RequireAdminV2` 复用 `adminMeQueryOptions`（同一 Cookie 会话，不重复请求）：401 → `/admin-v2/login?next=`（只接受站内路径，拒 `//` 与绝对 URL）；403 → `/admin-v2/403`；5xx/断网 → 连接失败页；`must_change_password` → 强制改密（新密码 ≥12，带 `?changed=1`）。菜单用 `can(me, permission)` 过滤，页面级无权限进 403；写操作在各页/各 tab 内按具体权限点隐藏或禁用，并给出缺少的权限点 |
| 数据 | TanStack Query；query key 工厂 `admin-v2/api/query-keys.ts`，根固定 `["admin-v2", ...]`，每 resource 一命名空间，filter 进 key 前规范化（去空、键排序），与旧 `["admin", ...]` 隔离；mutation 失效映射集中在 `admin-v2/api/invalidate.ts`（测试断言每个 mutation 都有条目）；筛选变化不保留旧筛选结果（`placeholderData` 仅同筛选翻页） |
| 组件 | 只用 `components/ui` 的 shadcn 组件 + `admin-v2/ui/` 封装（`DataTable`、`PageHeader`、`FilterBar`、`StatePage`/`AsyncContent`、`StatusBadge`、`ConfirmDialog`、`FormSheet`/`DetailSheet`、`AdminMarkdown` 等）；后台通用表格/页头/筛选/弹窗不引旧 admin 目录（T5.2 已删）。`AdminMarkdown` 包装共享 `Markdown` 并把标题整体降一级（h1→h2、h2→h3、h3→h4），保证页面唯一 h1，同时保留 GFM 表格/任务列表 |
| 表单 | 页内编辑用 `FormSheet`，字段错误与后端 pydantic 对齐；提交失败错误放弹窗底部内联 `ErrorState`（`role="alert"`），409 保留输入并提示刷新，不吞错误、不回显原始 `error.message`（统一 `adminErrorMessage`） |
| 危险操作 | 二次确认统一 `ConfirmDialog`（取消 + 确认，主按钮文案说明后果，如「确认结算」）；提交中禁用；`requireText` 用于删除等高危操作；确认对象绑定打开时快照，轮询刷新不换目标 |
| 实时刷新 | 用 `useLiveQuery`（`refetchOnWindowFocus: true` + 可见时按间隔轮询，弹窗打开时暂停，隐藏暂停）：运行总览/排行榜 10s、总览数据健康 60s、任务 15s/历史 30s、数据接口/比赛/数据健康/渠道 30s；其它页（账户/用户/策略/配置/审计/管理员等）不轮询，聚焦刷新 + 手动刷新；`LastUpdated` 显示「更新于 HH:mm:ss」+ 刷新按钮，超 2× 间隔标 stale，刷新中保留旧数据 |
| 主题 | 中性色（zinc），不套涨红跌绿；`admin-v2` 挂载时给 `<html>` 加 `admin-v2` 作用域类（退出清理），`index.css` 的 `.admin-v2` / `.dark.admin-v2` / `.admin-v2:not(.dark)` 把浅色/深色 `--destructive`/`--destructive-foreground` 覆盖为可读值（浅色红 600+白字、深色 red-400+深色前景，≥4.5:1），浅色另覆盖 `--muted-foreground`（42% 对白/muted ≥5.1）与作用域内 `.text-up`/`.text-down`（深红/深绿 ≥4.9）；状态徽章浅色用 700 色、深色 400；默认跟随系统 `prefers-color-scheme`，可手动切换并持久化 `admin-v2:theme` |
| 视觉状态 | 统一 `AsyncContent` / `DataTable` 六态：首次加载骨架、刷新保留旧数据 + `UpdatingNotice`、空态、错误态（`ErrorState` + request_id）、403（`ForbiddenInline` 或 403 页）、禁用/409 原因；错误经 `adminErrorMessage` 译成中文 |
| 可访问性 | 每页唯一 h1；图标按钮必有 `aria-label` + `Tooltip`；表单控件有 `<Label htmlFor>`；可点击 `DataTable` 行 `tabIndex=0`、Enter/Space 与点击同义、`:focus-visible` 可见，打开详情 Sheet 的行声明 `aria-haspopup="dialog"`；`ConfirmDialog`/表单错误 `role="alert"`；skip link 与移动端导航 `Sheet` 支持键盘打开/Esc 关闭并还原焦点 |
| 中文名 | **界面上出现的每个 code 都要有中文名**（事件类型 / 审计动作 / 通知 kind / 权限点 / 各种 status），原始 code 以小字或 `title` 保留——排查要 `grep` 日志，只看中文对不上。中文名的唯一事实来源：后端定义的 code 落在后端（`catalog.py` 的 `EVENT_LABELS`、`shared/audit/actions.py` 的 `AUDIT_ACTION_LABELS`、`notification/domain/models.py` 的 `NOTIFICATION_KIND_LABELS`、`identity/domain/permissions.py` 的 `PERMISSION_LABELS`），由 API 以 `*_label` 字段带出；纯前端枚举落 `frontend/src/lib/labels.ts`，一律 `Record<Union, string>`（漏一个状态编译就红）。**开放值域**（如 `origin` 的 `rule` / `human:3` / `human:owner:dev`）用解析函数 `formatOrigin()` 而不是枚举表——id 由用户和 agent 自己定，穷举不了。**不同域的同名字段分开建表**：`event.subject_type`（个股/板块/大盘…）与 `audit_log.subject_type`（账户/订单/报名记录…）值域不同，合成一张表会让一边加值时另一边编译红。不引 i18n 库——单语言项目，一个常量字典就够 |

## 七、安全与审计铁律

1. **后台只走 REST，不调 MCP**；MCP 只给 agent。
2. **所有写操作落 `audit_log`**（`actor_type='admin'`），高风险操作 reason 必填。
3. **审计 append-only**：后台无删除/修改入口，只有查询与导出。
4. **前端不是安全边界**：菜单隐藏 + 按钮禁用只是体验，接口必须 `Depends(require_admin(...))` 强制校验。
5. **高风险操作二次确认**：kill_switch / 开赛 / 结算 / 撤销出局 / 事件重放 / 强制释放锁。
6. **配置变更展示旧值、支持回滚**，写死类规则（交易所/券商/费用）不出现可编辑入口。
7. **`X-ZT-Key` 只给机器调用**，浏览器端不暴露共享密钥。
8. **事件 payload 只当数据**，后台渲染一律转义，不执行。

## 八、落地切片

| 切片 | 内容 | 依赖 |
|---|---|---|
| A | identity 扩展：`admin_user` / `admin_role` / `admin_session` + 登录/登出/守卫/权限点 | 无 |
| B | 只读三件套：Dashboard 总览、Agent 列表与详情、审计检索 | A |
| C | 配置中心 + 数据接口管理（含五档频率分档） | A |
| D | 比赛管理全流程（competition 领域从空壳建起） | A、C |
| E | 事件管理 + 任务管理 + 风控运维 | A |
| F | 管理员账号管理、导出、trace 视图 | A、B |

> 每个切片完成后跑 typecheck + 迁移 + 审计落库验证；D 切片必须补交易规则对拍（`testing.md`）。
> 切片 F 进度（2026-11-22）：管理员账号管理已落地（§3.9）；审计 trace 视图、导出与来源 IP/UA 已落地（§3.7）。

## 九、与既有文档的关系

- `contest-config.md` §4：比赛管理员流程的业务来源，本文是其后台化落地。
- `security.md`：认证/授权/审计模型的约束来源；本文新增管理员账号体系。
- `api-reference.md`：C 端 REST 契约；本文的 `/admin/*` 独立分组，两者共用应用服务。
- `data-model.md`：新增三张后台表，需回写数据字典。
- `collection-schedule.md` / `data-source-port.md`：数据接口管理页面对应的调度与适配器。
- `frontend-pages.md`：C 端 5 栏；后台是独立路由树，不占 5 栏。


## 管理列表与比赛运营交互（2026-12-03）

- 所有 `Table` 统一淡色表头、居中列头、单元格留白与行悬停。正文依列语义对齐；金额/数量右对齐，状态标签不拆字。用户、账户、Agent、配置与工具目录使用固定列宽；640px 以下通过 `mobileLayout="cards"` 转为带字段标签的记录卡片。
- 用户/账户/Agent 身份列在 v2 各页按同一口径展示（长名称截断并保留完整 title，复制按钮只复制完整 ID，次要操作收进菜单）；Agent 的角色与打法、状态与自动档、资产与当日盈亏按组展示。
- 工具目录全量列出（工具全放开 · S5）：看得见不等于放得开，能不能执行由角色闸门与账户归属判定，页面不再分「可用/待开通/角色限制」。支持名称/描述搜索与业务分类筛选；完整描述在抽屉中用共享 Markdown 渲染。唯一写入口是**交易开关**（写 `capabilities_override` 的 `trading.write`），「恢复跟随角色」真正删除单 Agent 的能力覆盖。
- 配置中心中文显示参数名、分组、类型、开关和作用范围；原始键保留为次级文字，比例展示为百分数，编辑仍使用原始 JSON 值。
- 比赛页「提示词模板」提供新建、编辑、预览、另存、删除及恢复内置默认；新建赛事与未开赛的提示词编辑共用该目录。写权限控制与后端一致，支持段级通配。
- 「比赛通知」显示逐人最近下发状态；进行中的赛事可填补充说明，向有效参赛者推送本场提示词、规则和账户。请求 ID 让同次操作重试不重复投递；主动发起新一轮推送会使用新 ID。下发表示事件已入库，实际消费仍由现有唤醒流程决定。

模板版本与赛事提示词版本分别维护。切换赛事会重置未保存编辑内容与通知表单，避免将上一场草稿带到下一场。
