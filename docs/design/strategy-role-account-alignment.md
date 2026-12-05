---
title: 打法 / 角色 / 账户绑定 / 订阅 与安装引导对齐调研
aliases: [strategy-role-account-alignment, 打法绑定, 账户打法, 角色选择, 安装引导对齐, item 276]
status: draft
updated: 2026-12-05
tags: [domain/strategy, domain/identity, domain/trading, domain/agent, doc/design, doc/research]
code_anchor: [backend/app/strategy/domain/models.py, backend/app/strategy/infrastructure/models.py, backend/app/identity/domain/models.py, backend/app/identity/infrastructure/models.py, backend/app/identity/application/agents.py, backend/app/identity/api/user_routes.py, backend/app/identity/api/install_docs.py, backend/app/identity/application/onboarding.py, backend/app/trading/domain/models.py, backend/app/trading/domain/account_rules.py, backend/app/trading/infrastructure/models.py, backend/app/trading/infrastructure/sql_repository.py, backend/app/trading/application/orders.py, backend/app/trading/api/capital_routes.py, backend/app/trading/api/binding_routes.py, backend/app/agent/api/mcp_server.py, backend/app/agent/api/account_mcp.py, backend/app/agent/domain/tool_capabilities.py, backend/alembic/versions/20261243_rules01_account_rules.py]
---

# 打法 / 角色 / 账户绑定 / 订阅 与安装引导对齐调研

> owner 2026-11-30 18:00 原话：
>
> > 我看了打法还绑在角色上？mcp工具没有更新？支持agent给账户绑定打法，还有agent只支持创建角色，不支持选择和绑定使用哪个角色？还有初次install时，只问了角色和打法，没有订阅，账户的其他配置。需要更新install.md等数据了。先调研哪些是落后的，然后再改代码。
>
> 本文只做调研 + 方案，**不改代码、不建迁移、不动库**。所有结论都可定位到 `文件:行号`；
> 没找到入口的地方直接写「没有」。owner 的四个疑问逐条对应 §A.3–§A.6，落后点汇总在 §B。

## 0. 结论先行

1. **打法不是「绑在角色上」了，但也没真正绑到账户上。** item 275 已把 mandate / 板块 / 打法白名单的执行口径从角色移到账户（`backend/app/trading/application/orders.py:487` 读 `account.rules.mandate`）。但账户只有 `allowed_playbooks` **白名单**（黑/白名单校验），没有「这个账户用哪套打法」的正向字段；真正决定 prompt 与下单校验的仍是 **agent 级单值** `agent.playbook_id`（`backend/app/identity/domain/models.py:111`）。所以同一个 agent 绑多个账户时，所有账户共用一套主打法，无法各打各的。
2. **MCP 没有覆盖 owner 问的那几件事。** agent server 76 个工具 + 账户 server 2 个（`backend/app/agent/api/mcp_server.py`、`backend/app/agent/api/account_mcp.py`），没有 `agent_profile_update`（改自己角色/主打法）、没有 `account_bind_playbook`（给账户绑打法）、没有开户/分配资金/绑定账户工具。`role_list` / `playbook_list` / `role_create` / `playbook_create` 被 `strategy.config` 挡住，**默认交易 agent 根本看不见**（`backend/app/agent/domain/tool_capabilities.py:105,198`），但 install 第 5 步又让 agent 去调它们（`backend/app/identity/api/install_docs.py:333-335`）——这是当前最直接的「工具没更新」体感。
3. **agent 与角色是 N:1，靠角色名字符串引用，没有外键。** `agent.role TEXT NOT NULL`（`backend/app/identity/infrastructure/models.py:41`），`role.name UNIQUE`（`backend/app/strategy/infrastructure/models.py:53`）。角色改名不回写 agent、删除不检查引用，闸门查不到角色时返回 `None` 直接放行（`backend/app/trading/infrastructure/sql_repository.py:952-978`）——fail-open。
4. **install 第 5 步已经覆盖订阅/预算/静默/合并窗口，但账户段写错了，且漏了几项。** 文档说「本金与账户只有管理员能开、能绑，用户端 /me/accounts 只读」（`backend/app/identity/api/install_docs.py:328`），代码里用户自己就能开户、分配、绑定、改规则（`backend/app/trading/api/capital_routes.py:289,303,321`、`binding_routes.py:242,305,387`）。漏掉：账户级打法（能力本身不存在）、用户自助开户、web 出网总闸、记忆命名空间、auto_level、引擎绑定。
5. **文档落后 6 处硬伤**（详见 §B1）：`CLAUDE.md` 还写 85 工具（实际 76+2）；`api-reference` 写 `/my/accounts` 只读；`agent-onboarding` 写打法白名单/板块/forbidden「风控不校验」；`data-model` 写角色/打法接线「暂未改」；`mcp-tools` 与 install 对 `role_list` 可见性互相矛盾；`account-level-config` 已是实现态却仍标 `draft` 且未记录 §9.3 的剩余项。

---

## A. 现状事实

### A.1 关系图（代码事实）

```mermaid
erDiagram
    USER ||--o{ AGENT : owns
    USER ||--o{ CAPITAL_ACCOUNT : owns
    AGENT }o--|| ROLE : "role(name) 字符串引用，无 FK"
    AGENT ||--o{ AGENT_PLAYBOOK_LINK : "附加打法（仅参考）"
    AGENT }o--o| PLAYBOOK : "playbook_id 主打法（单值）"
    AGENT ||--o{ AGENT_ACCOUNT_BINDING : "可绑 0..n 户"
    CAPITAL_ACCOUNT ||--o{ AGENT_ACCOUNT_BINDING : "同一时刻最多 1 个 active agent"
    CAPITAL_ACCOUNT ||--|| ACCOUNT_RULES : "mandate/板块/打法白名单/禁买"
    ROLE ||--o{ PLAYBOOK : "allowed_playbooks 开户模板"
    ROLE ||--o{ PLAYBOOK : "preset_subscriptions 默认订阅"
```

- 实体：`Playbook` `backend/app/strategy/domain/models.py:474`、`Role` `:529`；`Agent` `backend/app/identity/domain/models.py:111`；`Account` `backend/app/trading/domain/models.py:76`、`AccountBinding` `:144`。
- 表：`playbook` `backend/app/strategy/infrastructure/models.py:22`、`role` `:53`；`agent` `backend/app/identity/infrastructure/models.py:41`、`agent_playbook_link` `:99`；`capital_account` `backend/app/trading/infrastructure/models.py:36`、`agent_account_binding` `:258`。
- 账户规则值对象：`AccountRules` `backend/app/trading/domain/account_rules.py:97`（mandate 四档 + `allowed_boards` + `allowed_playbooks` + `forbidden`）。

### A.2 配置归属（谁存、谁读、谁改）

| 配置 | 存在哪 | 运行时谁读 | 写入口 |
|---|---|---|---|
| 角色（人设/风格/持有周期） | `role` 表 | prompt `_role_section`、`/agent/me` | owner 用户 JWT、admin、agent apikey（REST） |
| 角色 → mandate/打法/禁买 | `role` 表三列 | 只当开户模板；运行时仅在账户未配时回退 | `role_create` / `role_update`（owner 配置面） |
| agent 主打法 | `agent.playbook_id`（int，无 FK） | prompt、预设订阅、下单打法白名单校验 | `PATCH /my/agents/{id}`（owner）；admin 路由 |
| agent 附加打法 | `agent_playbook_link` | 只给 agent 参考，不进 prompt/风控 | 同上 |
| 账户 mandate | `capital_account` 四列 | **下单风控**（`orders.py:487`） | owner `PATCH /my/accounts/{id}/rules`；admin |
| 账户板块权限 | `capital_account.allowed_boards` | 下单闸门（`orders.py:432-448`） | 同上 |
| 账户打法白名单 | `capital_account.allowed_playbooks` | 绑定 agent 打法时校验（`agents.py:576`）；下单再校验 | 同上 |
| 订阅 / 唤醒预算 | `wake_policy`（agent 一行） | 事件中枢 / dispatcher | agent `subscribe_update`；owner `PUT /my/agents/{id}/subscription` |
| web 出网 | 配置中心 `agent.allow_web`（**片 D 后：每 agent 一行，`scope=<agent id>`**） | listener ACP 工具闸 | owner 在 `/me/agents/<id>` 设置抽屉开关（片 D 前是管理员全局，无 per-agent 开关） |
| 记忆命名空间 | `agent.memory_namespace` | listener / prompt | 只有 admin `POST /agents` 可传（`identity/api/routes.py:63-74`） |

### A.3 Q1：打法与角色的关系

**数据模型上两处「打法」，语义不同：**

1. `role.allowed_playbooks`（JSONB）——**角色模板里的建议打法**。item 275 后语义降级为开户模板；
   仍有三处被读：
   - 建账户时回填 `capital_account.allowed_playbooks`（`backend/app/trading/application/capital.py` 开户链路，`role_template_of` 见 `binding_routes.py:46`）；
   - `UpdateAgentProfile` 越出角色白名单只给 warning，不拒（`backend/app/identity/application/agents.py:373` 起）；
   - `/agent/me` 在账户没配打法/禁买（空）时回退 role profile（`identity/application/prompt_identity.py:43-60`）。
2. `capital_account.allowed_playbooks`（JSONB）——**账户级白名单**，空数组 = 不限。这是运行时硬约束：
   - 绑定主打法/附加打法时校验（`agents.py:576-617`，403 `risk.mandate.playbook`）；
   - 下单时若白名单或 `forbidden` 非空，取 agent 主打法 key 再校验（`backend/app/trading/application/orders.py:432-448`）。

**正向绑定只有 agent 级：** `agent.playbook_id`（单值）+ `agent_playbook_link`（附加，仅参考）。
`Account` / `capital_account` **没有 `playbook_id`**（`backend/app/trading/domain/models.py:76`、`trading/infrastructure/models.py:36`）。
所以「账户绑定打法」今天只有一个**否定式**的白名单，没有「这个户跑哪套」。

**下单闸门实际用的是 agent 的主打法，不是账户的：**

```python
# backend/app/trading/application/orders.py:435-448
account_rules = account.rules
playbook = None
if cmd.agent_id is not None and (
    account_rules.allowed_playbooks or account_rules.forbidden
):
    playbook = await repo.agent_playbook_key(cmd.agent_id)   # ← agent 级，不是 account 级
violation = check_account_rules(account_rules, side=side, code=code, playbook=playbook)
```

**绑定入口：**

| 通道 | 入口 | 能否绑账户打法 |
|---|---|---|
| REST（owner） | `PATCH /api/v1/my/agents/{id}` 改 `playbook_id`（`identity/api/user_routes.py:740`） | ❌ 只能绑 agent |
| REST（owner） | `PATCH /api/v1/my/accounts/{id}/rules` 改 `allowed_playbooks`（`trading/api/binding_routes.py:305`） | ❌ 只能改白名单 |
| REST（admin） | `PATCH /api/v1/admin/accounts/{id}/rules`（`trading/api/admin_account_routes.py:180`） | ❌ 同上 |
| MCP（agent） | 无 | ❌ |
| MCP（owner，`/mcp/account`） | `account_rules_update`（`backend/app/agent/api/account_mcp.py`） | ❌ 只能改白名单 |
| 前端 | `EditAgentDialog` 只改名字+角色（`frontend/src/components/agents/agent-dialogs.tsx`），账户页只改规则 | ❌ |

**结论：** 「打法还绑在角色上」是**模板层残留**（role.allowed_playbooks 仍决定新户白名单），不是运行时；
真正缺的是**账户正向绑定**，而 agent 级单值 `playbook_id` 让多账户无法分打法。

### A.4 Q2：MCP 工具清单与 REST 对齐

**实际数量：** `mcp_server.py` 76 个 `@server.tool` + `account_mcp.py` 2 个 = **78**。
`docs/mcp-tools.md:320-321` 已写「注册 76；`*` 交易角色可见 55（76 − owner 配置面 21）」，
但根 `CLAUDE.md:106` 仍写「85工具」——过期。

**能力过滤（`backend/app/agent/domain/tool_capabilities.py`）：**

- `OWNER_CONFIG_TOOLS` 21 个（`:105-138`）：`role_*` 6、`playbook_*` 6、`contest_*` 7、`task_assign`、`capital_pool_get`；
- 只有角色 capabilities **字面写** `strategy.config` 才可见，`*` 不覆盖（`:198-199`）；
- 20 个交易预设默认 `capabilities=["*"]`（`backend/app/strategy/infrastructure/seed.py:858`），三个非交易预设是
  `["market.read","account.read","strategy.read","strategy.write"]`（`seed.py:682/715/748`）。
  **两类角色都看不见 `role_list` / `playbook_list` / `role_create` / `playbook_create`。**

**owner 点名的四类能力对照：**

| 能力 | REST | MCP | 结论 |
|---|---|---|---|
| 账户绑定打法（正向） | 无 | 无 | **没有** |
| agent 选/换角色 | owner `PATCH /my/agents/{id}`（`user_routes.py:740`）；admin 路由 | 无（`agent_whoami` 只读） | **agent 侧没有** |
| agent 选/换主打法 | owner 同上 | 无（`agent_whoami` 只读） | **agent 侧没有** |
| 订阅配置 | `PUT /my/agents/{id}/subscription`、`/budget`、`/types/{event_type}`（`shared/events/api/subscription_routes.py`） | `subscribe_list` / `subscribe_update`（`mcp_server.py:1941,1960`） | **有** |
| 账户创建 | `POST /my/accounts`（`capital_routes.py:289`） | 无 | **agent 没有，owner 有** |
| 资金分配/转出 | `POST /my/accounts/{id}/allocate`、`/withdraw`（`capital_routes.py:303,321`） | 无 | **agent 没有，owner 有** |
| 账户绑定 agent | `POST /my/agents/{id}/accounts`（`binding_routes.py:387`） | 无 | **agent 没有，owner 有** |
| 账户规则 | `PATCH /my/accounts/{id}/rules`（`binding_routes.py:305`） | `account_rules_get/update`（用户 JWT，`/mcp/account`） | **owner 有，agent 没有** |

**命名/参数落后：**
- `account_query` 一个工具兼「列表 + 详情」（`mcp_server.py:422`），没有独立 `account_list`；
- `agent_whoami` 只读，缺对应的 `agent_profile_update`；
- `role_list` 描述写「接入后选角色」（`mcp_server.py:2216`）、`playbook_list` 写「选打法」，
  但默认不可见；安装文档又让 agent 调（`install_docs.py:333-335`）——**描述与能力过滤自相矛盾**；
- `role_create`/`playbook_create` 即使在 owner 配置面里，也**只创建模板，不能挂到 agent/账户**，
  所以 agent 即便看得见，也完成不了 owner 期望的「选一个来用」。

### A.5 Q3：agent 与角色的关系

- **基数：N agents : 1 role。** `agent.role TEXT NOT NULL`（`identity/infrastructure/models.py:41`），
  `role.name UNIQUE`（`strategy/infrastructure/models.py:53`）；没有 `role_id`，没有中间表。
- **创建：角色必填。** `CreateAgent.execute(name, role, playbook_id=None, mandate...)`
  （`identity/application/agents.py:103-174`）；用户端 `POST /my/agents`（`user_routes.py`，body `MyAgentBody` 见 `:114-121`，
  只含 name/role/playbook_id + mandate 四项）。
- **修改：owner 可以换角色/主打法。** `UpdateAgentProfile.execute(role=None, playbook_id=_UNSET, additional_playbook_ids=_UNSET, ...)`
  （`identity/application/agents.py:373-460`）；`PATCH /my/agents/{id}`（`user_routes.py:740`）会顺带
  `ApplyRolePresetSubscriptions`（订阅为空才写角色∪打法预设）。
- **agent 自己不能换。** `identity/api/routes.py` 只有 `GET /agent/me`（`:339`），没有 PATCH；
  MCP 没有对应工具。**但** agent apikey 能通过 `strategy` REST 的 `current_actor` 以 `actor_type="agent"`
  身份创建/修改角色（`strategy/api/routes.py:91-124`），且 `RoleCreateBody` 暴露 `capabilities` / `kind` / `trading_enabled`
  （`:161-248`）——这是**自提权面**：agent 可以建一个 `capabilities=["strategy.config"]` 的角色。
  现在没有「换角色」入口，所以这个洞没被利用；一旦加自选角色而不加约束，就是提权路径。
- **完整性缺口：**
  - `UpdateRole` 支持 `new_name`（`strategy/application/roles.py:247,271,300`），**不回写** `agent.role`；
  - `DeleteRole`（`roles.py:365`）只校验归属，**不检查是否仍被 agent 引用**；
  - `agent_role_gate` 用 `agent.role` join `role.name`，查不到返回 `None`（`trading/infrastructure/sql_repository.py:952-978`），
    即**角色被删/改名后，交易闸门直接失效（fail-open）**。
- **前端入口：** 创建 `frontend/src/components/agent-create-dialog.tsx`（角色必选、打法按角色白名单过滤）；
  编辑 `agent-dialogs.tsx` 的 `EditAgentDialog` 只改**名字 + 角色**（无主打法）；详情页 `AgentDetailPage.tsx:229`
  只显示角色文本。角色管理页 `RolesPage.tsx` / 打法页 `PlaybooksPage.tsx` 是模板 CRUD，不是绑定。

### A.6 Q4：初次 install / 配对引导

**实际引导链路：**
- `GET /api/v1/install.md` / `GET /api/v1/install/{engine}.md`（`identity/api/routes.py:419,437`）动态渲染
  `backend/app/identity/api/install_docs.py`；**仓库 docs 目录下没有 install.md**。
- 第 5 步 `_step_init`（`install_docs.py:270-382`）是唯一「配置引导」段：
  - 5.1 三套套餐（角色/打法/mandate/订阅/预算/静默/合并窗口）：`:291-313`；
  - 5.2 订阅 `subscribe_update`、日程 `wake_schedule`、角色/打法/风控请 owner 改、账户本金找管理员：`:315-331`；
  - 5.3 自定义顺序：角色 `role_list`/`role_create`、打法 `playbook_list`/`playbook_create`、风控四项、
    唤醒频率、订阅、token：`:333-350`；
  - 5.4 收尾自证：`subscribe_list` / `agent_whoami` / `account_query` / `capital_pool_get`：`:358-370`。
- `onboarding_prompt`（`identity/application/onboarding.py:98`）只有 5 步：读 install → 换 apikey → 写 MCP 配置 →
  `agent_whoami` 核对 → 读 skill；**完全不提角色/打法/订阅/账户**，只在开头拼了 `agent.role`。
- 前端创建弹窗 `agent-create-dialog.tsx` 只有 name/role/playbook/mandate 四项；**没有订阅、账户、资金池、
  web 访问、记忆、autoexec**。接入弹窗 `agent-connect-dialog.tsx` 只展示配对码/apikey/MCP 配置，不问配置。

**引导覆盖 vs 真实能力：**

| 配置 | install 是否引导 | 真实入口 | 谁能设 |
|---|---|---|---|
| 角色 | ✅ 套餐/自定义 | `/me/agents/<id>?tab=manage` 编辑弹窗；`role_create` | owner / admin；agent 只能建模板（MCP 默认不可见） |
| 打法（agent 级） | ✅ 套餐/自定义 | 同上 `playbook_id` | owner / admin |
| 打法（账户级） | ❌ 不存在 | **没有** | — |
| 账户开通 | ⚠️ 错写「只有管理员」 | `POST /my/accounts`（用户 JWT） | **用户自己** |
| 资金分配/转出 | ⚠️ 同上 | `POST /my/accounts/{id}/allocate|withdraw` | 用户自己（有开关） |
| 账户绑定 agent | ⚠️ 同上 | `POST /my/agents/{id}/accounts` | 用户自己 |
| 账户执行边界 | ✅ 5.2 提到 `/me/accounts/<id>` 或 `/mcp/account` | `PATCH /my/accounts/{id}/rules` | 用户自己 / admin |
| 订阅（事件类型） | ✅ 套餐 + 自定义 | `subscribe_update` / 订阅页 | **agent 自己** / owner |
| token 预算 / 唤醒次数 / 静默 / 合并 | ✅ 套餐 + 5.3 | `budget` 整块 | **agent 自己** / owner |
| auto_level | ❌ | 只有创建时 `CreateAgentBody.auto_level`（默认 L2，admin 路由） | admin（无编辑入口） |
| autoexec_enabled | ❌ | 设置抽屉 / `PATCH /my/agents/{id}` | owner |
| 每日自主下单上限 | ❌ | 设置抽屉 / `PATCH /my/agents/{id}` | owner |
| web 出网 | ❌ | 配置中心 `agent.allow_web`（**片 D 后 `scope=<agent id>`，缺行=开**；`agent/domain/web_gate.py`） | owner（`PUT /my/agents/{id}/web-access`；片 D 前只有管理员全局开关） |
| 记忆命名空间 | ❌ | 只有 admin `POST /agents` 可传（`identity/api/routes.py:63-74`） | admin |
| 引擎/ACP 绑定 | ⚠️ 第 4 步讲安装，不讲怎么换 | 设置抽屉「绑定/换引擎」 | owner |

**结论：** 订阅其实**已经引导到了**（套餐 + `subscribe_update` + 预算/静默/合并），owner 的体感可能来自
`onboarding_prompt` 与创建弹窗都没提订阅；真正漏的是**账户（开通/绑定/资金/规则/账户打法）**、
**auto_level / autoexec / 每日额度**、**web / 记忆 / 引擎**，以及账户段写错权限。

### A.7 Q5：文档 vs 代码逐处差异

见 §B1 表。补充：`docs/glossary.md` 已正确（Role=模板 `:73`、mandate 归账户 `:81`、
打法白名单归账户 `:83`、预设订阅只是默认值 `:95`），是当前唯一与代码同步的核心文档。

---

## B. 落后 / 不一致清单

### B1 文档落后（6 条硬伤 + 3 条过期表述）

| # | 文档:行 | 文档写的 | 代码真实 | 影响 |
|---|---|---|---|---|
| 1 | `CLAUDE.md:106` | 「85工具」 | `mcp_server.py` 76 + `account_mcp.py` 2 = **78**；`docs/mcp-tools.md:320-321` 已写 76 | 派工/验收按 85 对，永远对不上 |
| 2 | `docs/api-reference.md:173` | `GET /my/accounts`「**只读**，开户/改户走管理后台」 | `POST /my/accounts`（`:206`）开户并分配、`allocate`/`withdraw`（`:207-208`）、`PATCH rules`（`:175`）、绑定/解绑（`:176-179`）全是用户通道 | 用户/agent 以为只能找管理员，实际自助入口早就有 |
| 3 | `docs/agent-onboarding.md:52,58,61,99,101` | 「`allowed_playbooks` 是角色元数据，风控不校验」「没有 agent 侧板块白名单」「`forbidden` 只是标签」「mandate 在 Role + agent」 | item 275 已落地：账户 `allowed_playbooks` / `allowed_boards` / `forbidden` 都在下单闸门里（`orders.py:432-448`），mandate 读账户（`:487`） | 指导 agent 做出错误的风险承诺 |
| 4 | `docs/agent-onboarding.md:134,158` | 「账户与本金只有管理员能开、能绑，用户端 /me/accounts 只读」「板块暂无入口」 | 用户可开户/分配/绑定/改规则；`PATCH /my/accounts/{id}/rules` 支持 `allowed_boards` | 同 #2 |
| 5 | `docs/data-model.md:1720` | Role/Playbook「接线在后续切片，`agent.role` / `agent.playbook_id` 暂未改」 | 早已接线：`agent.role` 是运行时闸门，`agent.playbook_id` 是主打法；账户规则也已落地 | 后来者按错模型改代码 |
| 6 | `docs/mcp-tools.md:284,306-321` vs `backend/app/identity/api/install_docs.py:333-335` | 工具文档说 `role_list`/`playbook_list` 归 `strategy.config`、默认谁都不挂；install 却让 agent 调 `role_list`/`role_create`、`playbook_list`/`playbook_create` | 默认交易角色 `capabilities=["*"]`，`*` 不覆盖 `strategy.config`（`tool_capabilities.py:198-199`），**实际不可见** | 安装第 5 步照做会拿到工具不存在 |
| 7 | `docs/design/account-level-config.md` frontmatter | `status: draft`，§9.3 仍列「订单携带 playbook / 规则审计 / 前端编辑器」未做 | S1–S5 大部分已落地（迁移 `20261243`、`orders.py:432-488`、`agents.py:576`、glossary） | 读者不知道哪些是已实现、哪些是剩余 |
| 8 | `docs/agent-onboarding.md:132` | 套餐 mandate 20%/60%/3%/8 笔等 | 需要与 `seed.py` 当前预设逐条核对；至少 `:134` 的权限结论已错 | 套餐值可能漂移 |
| 9 | `docs/mcp-tools.md:90` | 「账户白名单校验下单 Agent 的主打法，选择白名单不会给 Agent 自动绑定主打法」 | 这句**是对的**，但正好说明缺口：没有正向绑定入口 | 不是错误，是缺口证据 |

### B2 MCP 能力缺（按 owner 四问归类）

| 缺口 | 证据 | 影响 |
|---|---|---|
| 无「给账户绑打法」工具 | `account_mcp.py` 只有 `account_rules_get/update`；`account_rules_update` 的 `changes` 只到白名单 | agent/owner 都无法把某个户切到某套打法 |
| 无「agent 改自己角色/主打法」工具 | `mcp_server.py` 工具清单无 `agent_profile_*`；`agent_whoami` 只读（`:398`） | agent 只能看不能选，换角色必须回页面 |
| 无「账户创建/资金分配/绑定」工具 | 只有 REST（`capital_routes.py:289,303,321`；`binding_routes.py:387`） | agent 接入时无法自助把户准备好 |
| `role_list`/`playbook_list` 默认不可见 | `tool_capabilities.py:105,198`；`seed.py:858` | install 5.3 的第一步就走不通 |
| 无 `account_list`，`account_query` 兼列表/详情 | `mcp_server.py` `account_query` | 语义可接受，但文档/参数容易混 |
| `role_create`/`playbook_create` 只建模板，不能挂 | `strategy/api/routes.py:161-248`；绑定只在 `PATCH /my/agents` | 建完还要 owner 手动挂，agent 闭环断在最后一步 |
| 无 `config_options_get`（一次性拿角色/打法/账户/订阅可选项） | 无 | install 只能硬编码套餐，必然漂移 |

### B3 引导流程缺

| 缺口 | 证据 | 影响 |
|---|---|---|
| 账户开通/绑定/资金分配写错权限 | `install_docs.py:328-331` | agent 让 owner 找管理员，实际 owner 自己就能做 |
| 创建弹窗不问订阅 | `agent-create-dialog.tsx` 字段只有 name/role/playbook/mandate | 新 agent 首轮没有订阅，靠第 5 步补 |
| `onboarding_prompt` 不提任何配置 | `identity/application/onboarding.py:98-140` | agent 读完只装 MCP，不知道要确认角色/打法/账户/订阅 |
| 无账户级打法引导 | 能力不存在 | owner 以为能按户配，实际只能全局一套 |
| 无 auto_level / autoexec / 每日额度引导 | `install_docs.py` 第 5 步无这三项；`user_routes.py:114` 无 auto_level | 新 agent 默认 L2 自动执行，owner 不知道 |
| 无 web 出网 / 记忆 / 引擎切换引导 | `agent/domain/web_gate.py:17`；`identity/api/routes.py:63-74`；设置抽屉 | 装完才发现出网被关、记忆命名空间没设 |
| 前端无「未绑定账户」引导 | `AccountsPage.tsx` / `AgentDetailPage.tsx` 无创建/绑定 CTA；`useCreateAccount` 无人调用 | 新用户不知道下一步是开户 |

### B4 模型设计不合理

| # | 问题 | 证据 | 后果 |
|---|---|---|---|
| 1 | 打法正向绑定在 agent，不在账户 | `identity/domain/models.py:111` `playbook_id`；`trading/domain/models.py:76` 无 playbook | 一个 agent 多账户只能一套打法，与「同一赛制 agent 角逐」冲突 |
| 2 | 账户白名单校验的是 **默认账户** 的规则，不是目标账户 | `identity/infrastructure/account_rules.py:58-80` 按 `is_default` 取第一条 | 绑非默认户时校验错户；多户白名单不同会误拒/漏拒 |
| 3 | 下单闸门取 **agent 主打法**，不是账户打法 | `orders.py:442` `repo.agent_playbook_key(cmd.agent_id)` | 账户白名单与真正执行打法可能不是同一套 |
| 4 | 角色用名字字符串引用，无 FK | `identity/infrastructure/models.py:41`；`strategy/infrastructure/models.py:53` | 改名/删除后 agent 悬空，闸门 fail-open（`sql_repository.py:952-978`） |
| 5 | 角色删除不检查引用 | `strategy/application/roles.py:365` | 删掉在用角色 = 静默关闭交易闸门 |
| 6 | 角色模板与账户白名单双份语义 | `role.allowed_playbooks` + `account.allowed_playbooks` | owner 改角色以为收紧了权限，存量账户不跟（只影响新户） |
| 7 | 预设订阅只在「当前订阅为空」时应用 | `user_routes.py:740` 注释与 `ApplyRolePresetSubscriptions` | 先手工设过订阅的 agent，换角色后套餐不生效，只给 suggested |
| 8 | agent 可通过 REST 创建带 `capabilities`/`trading_enabled` 的角色 | `strategy/api/routes.py:91-124,161-248` | 一旦加「agent 自选角色」就是自提权；当前是潜伏洞 |
| 9 | `agent.mandate` 四列仍在，但已绑账户的 agent 不再读 | `orders.py:487` 读账户；`prompt_identity.py:43-50` 无账户才回退 agent.mandate | admin 改一个已绑户 agent 的 mandate 无效果，容易误以为生效 |

---

## C. 目标设计建议

### C.1 账户绑定打法（owner 的核心诉求）

**最小模型改动：给 `capital_account` 加一个可空 `playbook_id`，解析时回退 agent。**

```text
capital_account
  + playbook_id integer NULL   -- 无 FK，沿用 agent.playbook_id 的口径；
                               -- 读写走 trading 仓储，strategy 只读投影取 key/name/template
```

**解析规则（唯一入口，避免多处各写一套）：**

```python
effective_playbook_id = account.playbook_id or agent.playbook_id
```

- 账户显式绑了就用账户的；没绑沿用 agent 的（存量行为不变）。
- `additional_playbook_ids` 保持「仅参考」，不参与执行。

**绑定用例（放 trading/application，账户归 trading 域）：**

`BindAccountPlaybook(agent_id, account_id, playbook_id)`：
1. 账户必须 active 且绑定到该 agent（`agent_account_binding`），否则 `account.not_bound`；
2. 打法必须对 owner 可见（复用 `strategy.is_visible_to_user`）；
3. 账户 `allowed_playbooks` 非空时，`playbook.key` 必须在白名单内，否则 403 `risk.mandate.playbook`
   （与现有绑定校验同码，不新增错误码）；
4. 写审计 `account.playbook.bind`（before/after，`source=agent|owner`）；
5. 不新建事件类型：下次唤醒由 `/agent/me` 读新值即可；若 owner 要求即时通知，再加
   `account.playbook_bound`（见 §E-7）。

**REST：**
- owner：`PUT /api/v1/my/accounts/{id}/playbook`，body `{playbook_id}`（与 `PATCH rules` 分开，
  避免把「选打法」混进「操作上限」）；
- agent：`PUT /api/v1/agent/accounts/{id}/playbook`（apikey，校验绑定关系；只能在自己被授权的户上改）；
- 前端账户详情页加一个「打法」选择器（复用 `listPlaybooks` + 账户 `allowed_playbooks` 过滤）。

**MCP：**
- `account_query` 每个账户对象加 `playbook {id,key,name}`（单个与列表分支都加，只加不改）；
- 新工具 `account_playbook_bind(account_id, playbook_id)`，归 `strategy.write`（不动钱，但改执行配置），
  agent 只能在已绑定账户上调用；返回 `{fact,gap,evidence,as_of}`，未绑户给 `account.not_bound`；
- `agent_whoami` 的 `playbook` 改成「默认账户的 effective playbook」，并加
  `accounts[]`（id/name/is_default/playbook），让 agent 知道每个户跑哪套。

**下单链路：**
- `orders.py:442` 的 `repo.agent_playbook_key(cmd.agent_id)` 改为 `repo.account_playbook_key(account.id)`
  （新仓储方法：`COALESCE(capital_account.playbook_id, agent.playbook_id)`，一次 join 取 key）；
- `_check_account_playbooks`（`identity/application/agents.py:576`）改为对**目标账户**校验；
  绑定账户时如果存量主打法越白名单，拒绝绑定并给明确错误（而不是静默放行）。

**prompt：**
- `/agent/me` 的 top-level `playbook` 取默认账户 effective；
- `_playbook_section`（`agent/listener/prompt.py:557`）在多账户且打法不同时多渲染一行
  「账户 A：打法 X；账户 B：打法 Y」，单账户时不增加 token。

**兼容性：**
- 只加可空列 + 回退，存量行为不变；
- 迁移一次 `ADD COLUMN`，无回填（NULL = 沿用 agent）；
- DDD：账户与规则都在 trading 域；strategy 只读投影（现有 `agent_playbook_key` 已是这种模式）；
- 术语沿用 glossary「主打法」「打法白名单」，不新造「策略绑定」。

### C.2 agent 选 / 换角色（不能直接放开写）

**推荐：读目录放开 + 变更走「申请-批准」，不给自己改的写权限。**

1. **目录只读可见**：把 `role_list` / `role_get` / `playbook_list` / `playbook_get`
   从 `OWNER_CONFIG_TOOLS` 移到新的 `CATALOG_READ_TOOLS`（`strategy.read` 可见；交易角色 `*` 覆盖，
   非交易预设本来就带 `strategy.read`）。`role_create`/`update`/`delete`/`share` 与
   `playbook_create`/`update`/`delete`/`share` 仍留在 owner 配置面。
   - 这样 install 5.3 的 `role_list` / `playbook_list` 才真的能调；
   - agent 能看到「有哪些角色」，但改不了。

2. **新增申请工具**：`agent_config_request(field, value, reason)`，`field ∈ {role, playbook}`：
   - 校验目标角色/打法对 owner 可见、状态 active；
   - 写事件 `agent.config_requested`（新类型，P1，payload `{field,current,requested,reason}`，
     `dedupe_key=agent:<id>:<field>:<value>`，订阅方=owner）；
   - 返回 `{fact:"已提交申请", gap:"等待 owner 批准", evidence, as_of}`；
   - **不直接改 agent**。
3. **批准**：复用现有 `PATCH /my/agents/{id}`（owner JWT），前端在 Agent 详情页加「待处理配置申请」卡片；
   批准后走 `UpdateAgentProfile` + `ApplyRolePresetSubscriptions`，审计 `my.agent.update`。
4. **安全加固（必须同片做）**：`strategy/api/routes.py` 的 `current_actor` 允许 agent；
   在 `CreateRole` / `UpdateRole` 入口对 `actor_type=="agent"` **剥掉/拒绝** `capabilities`、`kind`、
   `trading_enabled`（或直接要求 owner JWT 才能改这三项）。否则 agent 可以建一个高权角色再申请切换。
5. **完整性**：`UpdateRole` 改名时同步 `UPDATE agent SET role=:new WHERE role=:old`（同事务）；
   `DeleteRole` 前查 `agent.role` 引用，有引用 409 `role.in_use`；`agent_role_gate` 查不到角色改成
   fail-closed（403 `role.not_found`），不再静默放行。
6. **长期**：`agent.role_id` FK + `role` 软删除；本期先用名字 + 上述守卫，避免大迁移。

### C.3 安装引导覆盖订阅与账户

**目标：一份「配置清单」由服务端生成，install/onboarding/前端共用，避免三处各写一套。**

1. **新只读接口** `GET /api/v1/agent/config-options`（agent apikey）返回：
   - `roles[]`（id/name/kind/trading_enabled/brief 摘要/是否当前角色）
   - `playbooks[]`（id/key/name/template 摘要）
   - `accounts[]`（id/name/is_default/rules/playbook/`bound`）
   - `subscription`（on/where/priority/budget/available_types）
   - `limits`（auto_level/autoexec_enabled/max_held_orders_per_day/engine）
   - `gates`（web 总闸、memory_namespace）
   - 每项带 `set_by: agent|owner|admin`、`mutable: bool`、`endpoint`。
2. **install 第 5 步改为引用这份清单**（不再硬编码套餐值），并修正权限：
   - 账户：owner 在 `/me/accounts` 直接开户/分配/绑定（`POST /my/accounts` 等），**不是管理员专属**；
   - 账户打法：`account_playbook_bind`（C.1）；
   - 订阅：事件类型 + 预算 + 静默 + 合并窗口 + 冷却，明确「预设订阅只在订阅为空时应用」；
   - 执行：auto_level（创建时定，暂无编辑入口 → 明确写）、autoexec、每日自主额度；
   - 出网：`agent.allow_web` 在本文写成时是**服务端全局总闸**；片 D（2026-12-05）已下放为**每个 agent 一行**、默认开，owner 在设置抽屉开关；
   - 记忆：`memory_namespace` 创建时由 admin 设定；
   - 引擎：listener 绑定/换引擎入口。
3. **`onboarding_prompt` 加第 6 步**：`config_options_get` → 按 `set_by` 分派：
   agent 自己能设的（订阅/日程）直接设；owner 才能设的（角色/打法/账户/额度）生成一句话请求；
   未绑账户时明确提示「先找 owner 开户并绑定，否则下不了单」。
4. **前端**：
   - 创建 agent 后弹一次 3 步 onboarding（账户 → 订阅 → 账户打法），复用现有 hooks；
   - `AgentDetailPage` 未绑账户时显示开户/绑定 CTA，而不是等 agent 报 `account.not_bound`；
   - 实现 `useCreateAccount` 的 UI（当前只有 hook，无页面调用）。
5. **契约同步**：新增接口写 `docs/api-reference.md`；install 文案改动写 `docs/changelog.md`；
   若新增 `agent.config_requested` / `account.playbook_bound`，同步 `docs/event-catalog.md`。

### C.4 订阅（已基本齐，补引导与语义）

- 现有 `subscribe_update` 已支持 `on/where/priority/budget{max_wakes_per_day,max_tokens_per_day,quiet_hours,coalesce_ms,cooldown_seconds_by_type}`，
  `subscribe_list` 返回 `available_types`（`mcp_server.py:1941,1960`；`shared/events/application/subscription.py`）。
- **不需要新模型**。要补的是：
  - install/onboarding 明确「P0 必订类型不受预算/静默限制」；
  - 明确「角色/打法切换只在订阅为空时带出预设，已有订阅只给 suggested」；
  - 前端订阅页把 `available_types` 分组展示（已有 `SubscriptionsPage`，补默认套餐一键应用）。
- 不建议把订阅做成账户级：订阅是 agent 的唤醒节律，不是账户授权。

### C.5 与 DDD 九领域 / 事件目录的兼容性

| 关注点 | 结论 |
|---|---|
| 账户打法字段归属 | trading 域（`capital_account`），strategy 只读投影；符合「跨域只读用 table() 投影」 |
| 绑定用例归属 | trading/application（账户所有），identity 只调 port；避免 identity 直接写账户表 |
| 角色申请 | identity 域（agent 生命周期），事件 `agent.config_requested` 由 identity 发；owner 批准走 identity 用例 |
| 事件目录 | 不新建同义事件：`agent.config_changed` 仍是「已变更」；`agent.config_requested` 是新的「申请」语义，确需新增则写 catalog；账户打法先只审计，不加事件 |
| MCP 契约 | 新工具同步 `docs/mcp-tools.md`（含总数）；`check_docs.py` 校验工具名与数量 |
| 术语 | 沿用「主打法」「打法白名单」「账户执行边界」，不造「策略绑定」「角色挂载」 |
| 迁移 | 只加可空列，不改历史迁移；回填 NULL = 沿用 agent，零行为变更 |

---

## D. 建议实施分片（每片可独立合并、可验证）

| 片 | 内容 | 关键文件 | 验证 | 依赖 |
|---|---|---|---|---|
| **D0 文档纠偏（只文档）** | 修 §B1 的 6 条硬伤：85→76、`/my/accounts` 权限、agent-onboarding 的打法/板块/forbidden/账户结论、data-model:1720、install 与 mcp-tools 的可见性口径、account-level-config 状态与剩余项 | `CLAUDE.md`、`docs/api-reference.md`、`docs/agent-onboarding.md`、`docs/data-model.md`、`docs/mcp-tools.md`、`docs/design/account-level-config.md` | `python scripts/check_docs.py` 0/0 | 无 |
| **D1 目录可见 + 能力加固** | `role_list/get`、`playbook_list/get` 移到 `CATALOG_READ_TOOLS`；agent actor 禁止改 `capabilities/kind/trading_enabled`；补测试 | `agent/domain/tool_capabilities.py`、`strategy/api/routes.py`、`backend/tests/test_role_gate.py`、`backend/tests/test_mcp_tools_inventory.py` | `pytest -k "role_gate or mcp_tools"`；`check_docs.py` | 无 |
| **D2 账户打法绑定（核心）** | 迁移加 `capital_account.playbook_id`；`Account` 领域字段；仓储映射；`BindAccountPlaybook` 用例；`account_playbook_key` 闸门；`/agent/me` + `account_query` 输出；MCP `account_playbook_bind`；prompt 多户行；测试 | `alembic/versions/<new>`、`trading/domain/models.py`、`trading/infrastructure/{models,sql_repository}.py`、`trading/application/orders.py`、`trading/api/{binding,capital}_routes.py`、`identity/application/prompt_identity.py`、`agent/api/mcp_server.py`、`agent/listener/prompt.py`、`backend/tests/test_account_rules*.py` | `alembic upgrade head` + downgrade；`pytest -k "account_rule or account_playbook"`；prompt golden 重生成 | 无 |
| **D3 绑定校验修口** | `_check_account_playbooks` 对目标账户而非默认户；绑户时校验存量主打法；补多户用例 | `identity/application/agents.py`、`identity/infrastructure/account_rules.py`、`trading/api/binding_routes.py`、`backend/tests/test_agent_account_binding.py` | `pytest -k "account_binding or playbook"` | D2 |
| **D4 角色申请-批准** | `agent_config_request` 工具；`agent.config_requested` 事件 + catalog；owner 审批 UI/接口；角色改名同步、删除引用检查、闸门 fail-closed | `agent/api/mcp_server.py`、`identity/application/agents.py`、`identity/api/user_routes.py`、`strategy/application/roles.py`、`trading/infrastructure/sql_repository.py`、`docs/event-catalog.md`、前端详情页 | `pytest -k "role or config_request"`；事件目录测试 | D1 |
| **D6 文档与 changelog 收尾** | 新字段/新工具/新事件写 data-model、mcp-tools、api-reference、event-catalog、glossary（如新增术语）、changelog | 上述 docs | `check_docs.py` 0/0；changelog 单调门禁 | 各片 |

**进度（2026-11-30）**：D0/D1/D2/D3/D4 已落地。D4 的落点与本表略有扩展：
`UpdateAgentProfile` 补了「改角色必须存在」校验；闸门 fail-closed **只挡开仓**（卖出/撤单不受限，
否则角色被删会把持仓锁死）；重复申请策略选**幂等不排队**（同目标回原单，换目标 409）。
未做：owner 审批的前端入口（本期只有 REST，前端另开片）、`role_id` FK（§E 决策 4 坐下期）。

**建议顺序：** D0 → D1 → D2 → D3 → D4 → D5 → D6。
D2 是 owner 核心诉求，单独可合；D4 涉及权限，必须在 D1 的安全加固之后。

---

## E. 待 owner 决策

| # | 决策点 | 推荐 | 理由 / 备选 |
|---|---|---|---|
| 1 | 账户打法粒度 | **每户一个 `playbook_id`，未设回退 agent 主打法** | 最小改动、存量零变更；备选「每户一个打法列表」会让下单/ prompt 无法确定用哪套 |
| 2 | 谁能给账户绑打法 | **agent 可在自己已绑账户 + 白名单内改；owner 不受限** | agent 需要闭环；白名单已能兜底。备选「只有 owner」会让 agent 每次都找人 |
| 3 | agent 换角色方式 | **申请-批准（`agent_config_request` + `agent.config_requested`）** | 避免自提权；备选「owner 预授权角色清单」实现更快但没有审批轨迹；「完全放开」不可取 |
| 4 | 角色引用模型 | **本期保留 `role` 名字 + 改名同步/删除检查/闸门 fail-closed；下期再迁 `role_id` FK** | 迁 FK 要动 agent 主键区与全部读取点，风险大于收益 |
| 5 | 开户入口 | **用户自助（`POST /my/accounts` 已有能力，补前端 UI）** | 代码已支持，文档/install 落后；备选「维持管理员专属」只需改文档，但用户体验差 |
| 6 | web / 记忆 / auto_level | **先文档写清「谁能设」；web 已由片 D 拆成 per-agent，记忆与 auto_level 暂无编辑入口** | 当时判断「拆 per-agent 需要新配置模型」，实际配置中心本来就支持任意 scope，片 D 只加了 per-agent 读写与 owner 写入口；SSRF 与审计仍是平台底线 |
| 7 | 新事件类型 | **只加 `agent.config_requested`；账户打法变更先只审计** | 账户打法没有独立消费者，加事件会增加订阅面；若 owner 要即时提醒再加 `account.playbook_bound` |
| 8 | 预设订阅语义 | **保持「订阅为空才应用」**，在 install/UI 明说 | 避免覆盖用户已有选择；备选「总是合并 suggested」会制造重复订阅 |

---

## 附录：本报告的核对方式

```bash
# 工具数量
grep -c "@server.tool" backend/app/agent/api/mcp_server.py        # 76
grep -c "@server.tool" backend/app/agent/api/account_mcp.py       # 2

# 账户规则落地
grep -n "account.rules" backend/app/trading/application/orders.py # 435,487
grep -n "add_column\|allowed_playbooks" backend/alembic/versions/20261243_rules01_account_rules.py

# 角色引用完整性
grep -n "class UpdateRole\|class DeleteRole\|new_name" backend/app/strategy/application/roles.py
grep -n "def agent_role_gate" -A 26 backend/app/trading/infrastructure/sql_repository.py

# 文档门禁
python scripts/check_docs.py   # 0 error 0 warning
```

> 说明：仓库 docs 目录下没有 install.md；owner 说的 install.md 指运行时生成的
> `GET /api/v1/install.md`（`backend/app/identity/api/install_docs.py`）。改引导应改这个生成器，
> 不要新建一份静态 install.md，否则会和生成器二次漂移。
