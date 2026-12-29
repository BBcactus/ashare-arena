---
title: System prompt 构成重构（item 273）
aliases: [system-prompt-composition, prompt 构成, 环境背景段, 动态层增量发送, agent.config_changed, 比赛 system prompt, competition 段]
status: draft
updated: 2026-11-28
tags: [domain/agent, domain/prompt, doc/design, doc/wake, domain/events]
code_anchor: [backend/app/agent/listener/prompt.py, backend/app/agent/listener/daemon.py, backend/app/agent/listener/acp/session_reuse.py, backend/app/shared/events/domain/catalog.py, backend/app/shared/events/api/routes.py, backend/app/analysis/application/wake_snapshot.py, backend/app/identity/api/routes.py, backend/app/identity/application/agents.py, backend/app/agent/api/admin_agent_routes.py, backend/app/agent/api/mcp_server.py, backend/app/competition/domain/models.py, backend/app/competition/domain/contest_prompt.py, backend/app/competition/application/contests.py, backend/app/trading/domain/models.py, docs/design/wake-cost-and-dynamic-prompt.md]
---

> **2026-12-30 变更（m03990）**：`config_delta` 已退役并删除，配置以每轮 `current_config` 单轨下发；`PROMPT_BUILD_VERSION=15`、`PROMPT_CONTRACT_VERSION=2.3`、listener 最低版本 2.3.0。`tools`、角色、比赛段已压缩，下文历史章节保留作背景。

# System prompt 构成重构（item 273）

## 0. 结论

**目标：system prompt 在 `session/new` 时按「平台 + 用户信息 + 比赛 + agent 信息 + 角色 + 打法 +
能力+skill + 工具清单 + 订阅事件 + 配置信息 + 收尾」动态拼装一次，之后 session 生命周期内逐字节不变；
每次唤醒只发 user_prompt 增量。核心动机是命中前缀缓存：静态前缀不换，只换后缀。**

七条结论：

1. **system 从 3 段扩到 12 段**（11 个固定段 + 1 个参赛才出现的 `competition`），
   `role` / `playbook` 从用户消息移进 system，新增 `platform` / `owner` / `competition` /
   `subscriptions` / `config` 五段，`capabilities` 从代码 flag 变成 system 文案。
   `situation`、`market_stream`、`event_delta`、`config_delta`、`capital_delta`、`owner_notes`
   全部是 user_prompt 的增量块。
2. **重建判据从「static 文本哈希」改成「根本配置哈希 `rebuild_key`」**。现在的
   `static_fingerprint`（`prompt.py:205`）对整段 system 文本做哈希，system 里一旦有订阅/配置，
   任何配置变动都会触发 18 万 token 重建，和 owner 要的「多数走增量通知」冲突。`rebuild_key`
   只哈希根本性字段（角色 kind、trading_enabled、capabilities、mandate、本机/出网闸、owner、
   参赛关系 `competition_signature`、system 段结构、`PROMPT_BUILD_VERSION`），其余变更不重建。
3. **新增 `agent.config_changed` 事件，agent 默认订阅**。普通配置变更（订阅、打法文案、brief、
   额度、autoexec、盯盘、role/playbook 文案）统一 P2 通知（不设 P1/P0，不立即唤醒），下一轮
   以 `config_delta` 块进 user_prompt；根本性变更（角色 kind、trading_enabled 翻转、capabilities、
   mandate、本机/出网闸、owner 重绑）同样只发 P2 通知，`rebuild_required=true`，
   **下一次唤醒**按 `rebuild_key` 重新组装 system（=新会话）。**role/playbook 文案变更只通知、
   不主动重建**：等下次自然新建 session 时按动态组装拿到新文案。事件是「通知 + 可查」，不是
   「重建开关」；真正的重建判据始终是 `rebuild_key`。
4. **行情流是 user_prompt 的第三类增量来源**（与「事件增量」「情境增量」并列），
   渲染成 `## 本轮行情流（增量）` 块；垃圾行情由 agent 判断后直接 `wake_done outcome=noop`，
   不写消息、不流式回传，这就是 `silent`。`silent` 不是新 outcome。
5. **比赛是独立的 system 段**：agent 参赛了才出现，没参赛完全不占 token；只放「赛事清单表格 +
   比赛账户映射 + 一行规则摘要 + 指针」，`contest.prompt_text` 全文**不内联**（item 368 起按需
   `contest_get` 取，可执行口径看 `account_query(account_id).fact.rules`）；赛事↔比赛账户一一对应，
   支持多赛事并列。
   参赛关系变化（入赛/退赛/淘汰/结算）改变 `competition_signature`，下次唤醒重建 system；
   比赛排名/净值/资金变化不进 system，走 user_prompt 增量或事件。
6. **资金池与赛事变化单独发事件、立即提醒**：新增 `trading.capital_changed`（资金分配/撤回/
   比赛入金/报名费/奖金/退款），复用 `contest.*` 生命周期事件；agent 订阅后被唤醒，在
   `capital_delta` 里看到变化，不走「下次轮换」的惰性路径，也不塞进 `agent.config_changed`。
7. **前缀缓存的硬约束**：system 段里不能出现时间、行情、资金、持仓、排名、版本号、事件计数；
   工具列表在一个 session 内不能变（capabilities 变就重建）；user_prompt 只追加、不改写历史。
   成本：system 一次性写入约 2.4k token（含比赛段按需），之后每轮 cache_read 约 240 等效 token；
   resume 增量 400–900 token/轮；重建一次约 18 万 token（item 267 实测）。新增静态段的钱是
   **一次性**的，省的钱主要来自「不反复发角色/工具 + 不多调一次工具」。

---

## 1. 现状盘点

### 1.1 owner 清单 → 现状 7 段映射

| owner 要的 system 内容 | 现状 | 位置 | 层 | 状态 |
|---|---|---|---|---|
| 用户信息（owner、本金池、账户） | 只有 `owner_notes` 持久指令；`/agent/me` 不含 owner/资金/赛事 | — | — | **缺** |
| 比赛（参赛规则、赛事↔比赛账户） | 只有 `contest.announced` 事件 payload 带 `prompt`；无 system 段 | `competition/domain/contest_prompt.py` | — | **缺**（新增需求） |
| agent 信息（名字、编号、权限边界） | `who` `## 一、你是谁` | `prompt.py:474` | 必稳 | 有 |
| 角色（人设/买卖逻辑/风格/持有周期/禁区） | `role` `**角色设定**` | `prompt.py:1218` | 半稳 | 有 |
| 打法（这一轮怎么做） | `playbook` `## 这一轮怎么打` | `prompt.py:1227` | 半稳 | 有 |
| 平台 ashare_arena | `who` 里 inline 一句 | `prompt.py:474` | 必稳 | **缺**（无独立段） |
| 能力说明 + skill | `capabilities` 只是 `WakeContext` 的代码 flag；skill 由 SkillSyncer 同步到本机，prompt 不列 | — | — | **缺** |
| 工具清单 | `tools` `## 三、你能用什么工具` | `prompt.py:994` | 必稳 | 有 |
| 订阅事件 | 存在 `wake_policy.subscribe_on`，prompt 不渲染 | `models.py:129-130` | — | **缺** |
| 配置信息（mandate/额度/autoexec/打法） | mandate 在 `role`；额度在 `situation` 当次授权；autoexec 只在工具描述 | 分散 | — | **缺**（无统一段） |
| 事件唤醒必须 wake_done | `closing` `## 收尾（必须）` | `prompt.py:65` | 必稳 | 有 |
| 行情流可以 silent | `closing` 的「行情流可以静默」（+ noop 条目注明=静默）+ `market.watch_hit` / `agent.proactive_glance` 各一句「无操作 → 静默 noop 收尾」 | `prompt.py:87`、`:103-109`、`:131-132`、`:148-149` | 必稳 | 有（S4，2026-11-28） |

### 1.2 通道与层（现状）

- `PROMPT_SECTION_KEYS`（`prompt.py:146`）= `who/role/playbook/situation/tools/owner_notes/closing`。
- `STATIC_SECTION_KEYS`（`:158`）= `who/tools/closing`；`HALF_STABLE_SECTION_KEYS`（`:163`）=
  `role/playbook`，**除 `:21` docstring 外无代码引用**。
- `split_prompt`（`:1327`）把 static 段给 system、其余拼成用户消息；`static + dynamic ≠ full`
  （段顺序交错），只有 full 能当正文。
- 续用轮 `build_resume_sections`（`:1045`）只发「新的一轮唤醒」delta + `owner_notes` + `closing`，
  不重发 `who/role/playbook/tools`。
- 轮换轮 `SessionRecord.static_hash`（`session_reuse.py:120-124`，JSON 键 `"sh"`）记录写入时的
  system 文本指纹；`reuse_reason`（`:242-261`）在 `record.static_hash != static_hash` 时返回
  `system 段变更（old→new）`，强制新会话。

### 1.3 一次唤醒的数据流

| 内容 | 来源 | 时点 |
|---|---|---|
| `who/role/playbook/tools` | `/agent/me`（`daemon.py:870-930` 每轮 `_context`）+ 代码模板 | 每轮拉，内容基本不变 |
| `situation` | 认领回执（`shared/events/api/routes.py:450-560`）：origin/access/event_payload/token_budget + 可选 `quote_snapshot` | 每轮 |
| 行情快照 | `GetWakeQuoteSnapshot`（`analysis/application/wake_snapshot.py:40-100`）在认领时装配，一轮一次；失败降级 gap 不抛 | 每轮 |
| `owner_notes` | listener 读本机 notes 文件 | 每轮 |
| `closing` | 代码常量 | 静态 |

### 1.4 现在的重建判据为什么不行

`static_fingerprint` 的输入是**整段静态文本**。本方案要把订阅、配置、owner 放进 system，
而这些字段会变：

```text
订阅加一个 risk.*  →  system 文本变  →  static_hash 变  →  重建  →  18 万 token
autoexec 开关翻转  →  system 文本变  →  static_hash 变  →  重建
```

owner 要的是「多数变更下一轮增量通知，只有根本性变更才重建」。所以必须把
「system 文本是否变化」与「是否需要重建」解耦：文本变不一定重建，只有 `rebuild_key` 变才重建。
详见 §5。

### 1.5 六个缺口

1. **用户信息**没有结构化来源：`/agent/me` 只有 agent 自身；资金池/账户/赛事分别在
   `trading`、`competition` 两个领域。
2. **平台说明**混在 `who` 里，身份、权限、平台规则三件事挤在一段。
3. **能力说明**：`capabilities` 只用于工具过滤（`shared/kernel/capabilities.py` 的 `can_trade`），
   从未变成文案；skill 包已在本机，prompt 不给入口。
4. **订阅/配置**不渲染：订阅存在 `wake_policy`，mandate 只在 `role` 一行，额度只在当次授权块。
5. **比赛**没有 system 段：参赛规则只以 `contest.announced` 事件出现，新 session 不会重新注入；
   赛事↔比赛账户的映射也没有固定位置。
6. ~~**silent**：全仓没有「行情流可以静默」的措辞；`market.watch_hit` 的 playbook 明确要求
   「不成立就在 note 里记一笔假信号」，等于强制产出。~~ **已由 S4 关闭（2026-11-28）**：
   `closing` 加「行情流可以静默」、noop 条目注明「就是静默 silent，是常态不是异常」，
   `market.watch_hit` / `agent.proactive_glance` 各补一句「无操作 → 静默 noop 收尾」。

> 注：六项缺口里，第 5 项「比赛」是 owner 2026-11-27 新增的需求，其余五项来自第一轮盘点。

---

## 2. 目标结构

### 2.1 system：12 段，session 内冻结

| # | key | 标题 | 内容 | 来源 | 为什么进 system |
|---|---|---|---|---|---|
| 1 | `platform` | `## 平台：A股模拟盘竞技场` | 平台是什么、交易时段、撮合/费用口径、数据 gap 原则 | 代码常量 | 跨角色跨唤醒不变 |
| 2 | `who` | `## 你是谁` | 名字、编号、身份、权限边界声明 | `/agent/me` name/id/role_kind | 身份骨架 |
| 3 | `owner` | `## 你的 owner 与账户` | owner 显示名、本金池、账户数与类型 | 新 `/agent/environment`（会话组装时取一次） | 用户背景，session 内可固定 |
| 4 | `competition` | `## 比赛` | 赛事清单表格（比赛名 / 比赛账户 / 赛期 / 状态 / 一行规则摘要）+ 规则指针 | `/agent/environment` 读 `ContestEntry` + `Contest` + `Account`；摘要取 `Contest.params`；全文**不内联**，按需 `contest_get` | 参赛关系与账户映射在本 session 内固定；没参赛不渲染 |
| 5 | `role` | `**角色设定**` | 人设、买卖逻辑、风格、持有周期、允许/禁止打法 | `/agent/me` brief/style/horizon/forbidden/allowed_playbooks | 角色不变则不换 |
| 6 | `playbook` | `## 这一轮怎么打` | 打法流程；按事件类给模板 | `EVENT_PLAYBOOKS` + 角色覆盖 | 打法在 session 内固定 |
| 7 | `capabilities` | `## 你能做什么` | 能读/能记/能排/能不能交易、本机与出网、skill 入口、什么时候主动用盯盘/计划/议程 | `/agent/me` capabilities/trading_enabled/local_tools_allowed/allow_web | 权限形状；变了必须换会话 |
| 8 | `workspace` | `## 工作区与长期记忆` | 工作区文件用途、必读 / 按需、什么条件读、记忆写在哪里 | 代码常量 + `local_tools_allowed` | 长期工作方式，session 内不变；变了要换会话 |
| 9 | `tools` | `## 你能用什么工具` | 分类 + 工具名（**不内联描述**）、返回协议 `{fact,gap,evidence,as_of}` | `mcp_server.registered_tools()` 目录按能力过滤 | 工具列表随会话固定；详细用法在 skill `references/tools-index.md` |
| 10 | `subscriptions` | `## 你的订阅` | 订阅的事件 pattern、过滤条件、优先级 | `/agent/environment`（读 `wake_policy`） | 订阅决定唤醒；session 内可冻结 |
| 11 | `config` | `## 当前配置` | 角色、mandate 四档、每日额度、autoexec、当前打法、盯盘数 | `/agent/me` + `/agent/environment` | 配置快照；变更靠事件通知 |
| 12 | `closing` | `## 收尾（必须）` | 必须 wake_done；noop 规则；行情流可静默 | 代码常量 | 行为契约 |

```python
# system 段（顺序即注入顺序）
PROMPT_SECTION_KEYS = (
    "platform", "who", "owner", "competition", "role", "playbook",
    "capabilities", "workspace", "tools", "subscriptions", "config", "closing",
)
STATIC_SECTION_KEYS = frozenset(PROMPT_SECTION_KEYS)

# user_prompt 增量块（顺序即拼接顺序）
DYNAMIC_SECTION_KEYS = (
    "situation", "market_stream", "event_delta", "config_delta",
    "capital_delta", "owner_notes", "handoff",
)
# build_prompt_sections / prompt_profile 用全集；split_prompt 按 STATIC 分流
ALL_SECTION_KEYS = PROMPT_SECTION_KEYS + DYNAMIC_SECTION_KEYS
```

`competition` 是**条件段**：没有 `ContestEntry.status=active` 的参赛记录时，`_competition()`
返回空字符串，`build_prompt_sections` 直接跳过该段（不产生标题、不占 token）。它仍在
`PROMPT_SECTION_KEYS` 里，因为 key 是结构契约，不是「本轮一定渲染」的承诺；`rebuild_key`
把「空 → 非空 / 非空 → 空」当作参赛关系变化（见 §5.2）。

`resolve_prompt_profile` 的 `sections` 从 `ALL_SECTION_KEYS` 里选，但
`REQUIRED_SECTION_KEYS = STATIC_SECTION_KEYS`（system 段不可裁掉，否则 system 不完整、
`rebuild_key` 的段结构也没有意义）。`handoff` 不是常规段，只在轮换轮由
`build_handoff_summary` 追加。

> `HALF_STABLE_SECTION_KEYS` 可以删掉：本方案里没有「半稳层」了。要么进 system（session 内冻结），
> 要么进 user_prompt 增量。保留这个词只会让下一个人以为还有第三条通道。

### 2.2 user_prompt：7 个动态块，增量发送

| key | 标题 | 内容 | 发送策略 |
|---|---|---|---|
| `situation` | `## 现在什么情况` | 唤醒来源、触发事件、会话号、现在（含市场时段语境）、指令、记忆索引、当次授权 | 每轮必发（时间/授权/事件必发） |
| `market_stream` | `## 本轮行情流（增量）` | 自上次唤醒以来的行情流条目（指数/自选命中/板块/涨跌停/持仓异动），带阈值与时间窗 | 有行情流才发；无条目时发一行「无越过阈值的行情流」或整块省略 |
| `event_delta` | `## 事件增量` | 新增事件条数与按域计数（trading 成交/撤单等）、`event_list` 入口 | 有新增才发 |
| `config_delta` | `## 配置变更（增量）` | `agent.config_changed` 的变更项：字段、旧值→新值、以本条为准 | 有变更才发 |
| `capital_delta` | `## 资金与比赛变化（增量）` | `trading.capital_changed`、`contest.status_changed` 等：账户、金额、时间、来源 | 有事件才发；金额必须带 as_of |
| `owner_notes` | `## owner 的持久指令（只读，不许改）` | 本机 notes 文件 | 内容哈希变了才发；全量轮必发 |
| `handoff` | `## 交接卡…` | 上一会话最小交接 | 仅换会话轮 |

```python
DYNAMIC_SECTION_KEYS = (
    "situation", "market_stream", "event_delta", "config_delta",
    "capital_delta", "owner_notes", "handoff",
)
```

### 2.3 两个通道最终长什么样

**system（`session/new` 注入一次）**：

```markdown
## 平台：A股模拟盘竞技场
...
## 你是谁
...
## 你的 owner 与账户
...
## 比赛
...（没参赛时整段不出现）
**角色设定**
...
## 这一轮怎么打
...
## 你能做什么
...
## 工作区与长期记忆
...
## 你能用什么工具
...
## 你的订阅
...
## 当前配置
...
## 收尾（必须）
...
```

**user_prompt（每轮，续用只发增量）**：

```markdown
## 现在什么情况
...
## 本轮行情流（增量）
...
## 事件增量
...
## 配置变更（增量）
...
## 资金与比赛变化（增量）
...
## owner 的持久指令（只读，不许改）
...
```

### 2.4 单一事实来源（防止段间重复）

| 事实 | 只写在哪 | 其它段怎么提 |
|---|---|---|
| 平台规则、交易时段、撮合/费用口径 | `platform` | 其它段不重复 |
| 我是谁、权限边界 | `who` | `role` 只写性格与打法 |
| owner 是谁、本金池、账户数与类型 | `owner` | `config` 只写额度；`competition` 只写比赛账户与赛事的关系；`situation` 不重复 |
| 参赛赛事、赛事↔比赛账户、一行规则摘要 | `competition` | 规则全文只在 `contest_get` / `account_query(account_id).fact.rules`，不进 system；`owner` 只说有几个比赛账户；`situation` 只写当轮比赛状态/净值；`capital_delta` 只写变化 |
| 角色性格/买卖逻辑/风格/持有周期/禁区 | `role` | `playbook` 只写本轮流程 |
| mandate 四档 | `config`（**从 `role` 移出**） | `platform` 只说「受 mandate 硬约束」；`situation` 只说当次额度 |
| 工具名与返回协议 | `tools` | `capabilities` 只用动词，不列工具名 |
| 能做什么（读/记/排/交易/本机/出网/技能包）+ 主动用机制 | `capabilities` | `tools` 不解释边界；`workspace` 只说文件与记忆 |
| 工作区文件用途、必读 / 按需、记忆写在哪里 | `workspace` | `capabilities` 只说「主动用机制」，不展开文件；`memory` 只放当轮索引 |
| 订阅的 pattern/过滤/优先级 | `subscriptions` | `situation` 只说本轮触发事件 |
| 每日唤醒/额度/autoexec/当前打法/盯盘数 | `config` | `situation` 只说当次授权 |
| 当次授权、触发事件、时间、快照 | `situation` | 其它段不写实时值 |
| 行情流增量（含唤醒行情快照） | `market_stream` | 快照只在 `market_stream`；两边不重复同一条 |
| 事件计数/成交撤单计数 | `event_delta` | 不摊 payload |
| 配置变更项 | `config_delta` | 不改写 system 快照，只声明「以本条为准」 |
| 资金分配/撤回、比赛入金/报名费/奖金/退款、比赛名次/状态变化 | `capital_delta` | `competition` 只写固定规则；`situation` 只写当轮账户快照；不重复金额 |

### 2.5 标题去编号

现有标题带中文序号（一、二、三、四），新增段后必然错位；而且 `prompt_profile.sections`
可裁剪，序号会随裁剪说谎。**owner 已拍板接受：一次性去掉所有中文序号，只留语义标题**（见 §2.1）。
这次改 system 构成本来就要重建一次会话，顺手改成本最低；S1 一并改测试与 golden。

---

## 3. 新增/调整的 system 段

### 3.1 `platform`：平台说明

正文（约 200 字，常量 `PLATFORM_SECTION`）：

```markdown
## 平台：A股模拟盘竞技场

你在 ashare-arena 的 **A 股模拟盘**里交易：资金是虚拟的，委托进撮合队列（每 3 秒扫一次），
成交按盘口价，规则对齐真实市场（涨跌停、T+1、100 股整数倍、佣金/印花税/过户费）。
交易日 09:15–15:00：集合竞价 09:15–09:25 / 14:57–15:00，连续竞价 09:30–11:30 / 13:00–14:57。
所有委托受 mandate 硬约束（数字见「当前配置」），越权/超限直接被风控拒单，拒单不入队。
数据以工具返回为准；拿不到会给 `gap`，不要当成 0。
```

不写：具体涨跌停比例、mandate 数字、工具数量、当前时段、当前资金/持仓。
这些分别属于 `config`、`tools`、`situation`。

### 3.2 `capabilities`：能力 + skill

#### 3.2.1 flag → 文案

| flag（`/agent/me`） | 文案 |
|---|---|
| `is_trader = trading_enabled and can_trade(capabilities)` | `可下单，受 mandate 与当次授权约束` / `只读，不能下单` |
| `CAP_MARKET_READ` | 看行情/K 线/涨跌停池/龙虎榜/板块资金/资讯 |
| `CAP_ACCOUNT_READ` | 看账户、持仓、委托、成交 |
| `CAP_STRATEGY_WRITE` | 记笔记、改桌面、建/改计划 |
| `wake_schedule` | 给自己排下一次唤醒 |
| `event_create` | 建事件提醒（每天最多 3 条） |
| `local_tools_allowed` | 可读写工作区、执行命令 / 本机工具已关闭 |
| `allow_web` | 可出网 / 不可出网 |
| 技能包 | `ashare-arena` 已安装，给路径与读取顺序 |

#### 3.2.2 正文

```markdown
## 你能做什么

- **看**：行情、K 线、涨跌停池、龙虎榜、板块资金、资讯；自己的账户、持仓、委托、成交。
- **记**：笔记、桌面、计划、自选与订阅。笔记要带证据，别写无法复核的结论。
- **排**：给自己排下一次唤醒，或建一条事件提醒（每天最多 3 条）。
- **主动**：把「等」和「记」交给机制，不要空转。平台没有条件单，也不会替你自动下单或砍仓：
  等行情条件就设盯盘条件（触发只是唤醒你），等时点就在议程里写清到时要回答什么，只想到点叫醒
  就排下一次唤醒；动手前把设想写进计划（触发 / 仓位 / 止损 / 失效）——止损和失效是判断线，
  条件到了由你决定执行；owner 开了自动执行时，平台事件唤醒可在连续竞价按额度自主下单（总开关
  在 owner 手上），被拒就提醒 owner，不要重试。
- **交易**：{可下单，受 mandate 与当次授权约束 | 只读，不能下单}。
- **本机**：{可读写工作区、执行命令 | 本机工具已关闭}；{可出网 | 不可出网}。
- **技能包**：`ashare-arena` 已安装（`~/.claude/skills/ashare-arena/`）。先读 `SKILL.md`
  的场景速查，再按需打开 `references/` 里的单篇；不要一次全读进上下文。
```

> item 392（2026-12-02）：owner 反馈「agent 不知道工作区文件怎么用、记忆往哪写」，本段补
> 「主动」一条；`capabilities` 仍然只写动词、不列工具名。文件与记忆的细节拆到新增的
> `workspace` 段（§3.8），避免把两种契约混在一个段里。

#### 3.2.3 skill：只给入口，不列清单

- 不列 13 个 reference 文件名。`SKILL.md` 自己就是索引，prompt 再列一遍是第二份索引，必漂。
- 不写 `skill_version` 进 system：技能包升级会改指纹、触发全员重建。版本/过期放 `situation`
  一行（仅 `skill_outdated=true` 时）：
  `- 技能包有新版本（本机 v{skill_version} → 服务端 v{latest_skill_version}），下次重启 listener 会自动同步。`
- 与 `tools` 分工：`capabilities` 说「能做什么」，`tools` 说「叫什么、怎么读、返回什么」。

### 3.3 `owner`：用户信息

#### 3.3.1 数据来源：完整 `/agent/environment` 只在组装 system 时取；重建签名每轮取

**完整快照不塞 `/agent/me`**：`/agent/me` 是 MCP 工具热路径（每轮多次，`agent_whoami` 也走它）。
新增一个只在 `session/new` 调用的完整端点：

```text
GET /api/v1/agent/environment            （apikey 认证，agent 自己；只在组装 system 时调）
GET /api/v1/agent/environment/rebuild-key（每轮唤醒调一次；只返回比赛签名，不返回规则全文）
```

`/agent/environment/rebuild-key` 返回：

```json
{"competition_signature": "a1b2c3d4e5f6", "contest_count": 2, "as_of": "2026-11-27T15:05:00+08:00"}
```

它只做 `contest_entries ⋈ contests ⋈ accounts` 的一次轻查询，不读资金池、不读规则全文；
`rebuild_key` 里的 owner/role/capabilities/mandate 等来自每轮已有的 `/agent/me`。
这样每次唤醒至少能和上一次的 `rebuild_key` 比较，不依赖「配置事件一定到达」。
`prompt_text` 不参与每轮查询——`competition_signature` 用 `prompt_version` 代替规则全文，
规则快照变化时发布方（若允许改赛制）同时递增 `prompt_version`。

返回：

```json
{
  "as_of": "2026-11-27T15:05:00+08:00",
  "owner": {"display_name": "张三", "is_platform": false, "user_id": 12},
  "accounts": {"active": 2, "limit": 5, "contest": 1},
  "capital": {"has_pool": true, "total": 1000000.0, "allocated": 400000.0, "available": 600000.0},
  "contests": [
    {"contest_id": 3, "name": "11 月月赛", "status": "active", "account_id": 42,
     "account_name": "11 月月赛专用", "entry_fee": 10000.0, "initial_capital": 100000.0,
     "prompt_version": 1, "prompt_text": "# 比赛提示词 · 11 月月赛（v1）…"}
  ],
  "subscriptions": {
    "on": ["market.*", "risk.*", "trading.order_filled", "..."],
    "where": {"subject_id": ["600519", "000001"]},
    "priority": 0
  },
  "config": {
    "role": "trader", "role_kind": "trading", "trading_enabled": true,
    "mandate": {"max_position_pct": 0.2, "max_gross_pct": 0.8,
                "max_daily_loss_pct": 0.03, "max_trades_per_day": 5},
    "max_held_orders_per_day": 10,
    "autoexec_enabled": false,
    "auto_level": "manual", "can_write": true,
    "playbook": {"id": 4, "key": "trend", "name": "趋势"},
    "watch_count": 3
  }
}
```

实现：组合三个领域已有的读用例/仓储（跨域只读用 `table()` 投影，不 import 对方 ORM）：

| 块 | 来源 |
|---|---|
| owner | `identity`：`agents.owner_user_id` → `user_accounts.display_name`；`NULL` = 平台公共 |
| 资金池/账户 | `trading`：复用 `/agent/capital` 的读逻辑（`trading/api/capital_routes.py:120-165`）或抽 `GetAgentCapital` |
| 赛事/比赛账户 | `competition`：`ContestEntry` join `Contest`，`agent_id` 取 `status=active` 且 `account_id` 非空；账户名取 `trading.accounts.name`；规则快照取 `contest.prompt_text`（只读） |
| 订阅 | `shared/events`：`WakePolicyRecord`（`models.py:129-130`，表 `wake_policy` JSONB） |
| 配置 | `/agent/me` 已有字段（role/role_kind/trading_enabled/mandate/max_held_orders_per_day/autoexec/auto_level/can_write/playbook） |

降级：

- 任一子查询失败 → 该块省略或给 `gap`，不抛；整块失败返回 `owner` + `config`，其余省略。
- 平台公共 agent（`owner_user_id is None`）→ `owner.is_platform=true`，不查资金池，不渲染比赛段。
- 排名盘后才准：比赛段不写排名；`situation` / `capital_delta` 引用排名时写「上次结算第 N」+ `rank_as_of`。
- 隐私：只给 `display_name`，不给 username/email/principal_id。

#### 3.3.2 正文模板

```markdown
## 你的 owner 与账户

- owner：{display_name}；{active} 个可用账户（上限 {limit}，其中比赛账户 {contest} 个，见「比赛」段）。
- 本金池：总额 ¥{total:,.0f}，已分配 ¥{allocated:,.0f}，可用 ¥{available:,.0f}。
- 实时权益、可用资金、持仓以 `account_query` / `position_query` 为准；这里只是背景。
```

变体：没有本金池→「未建（owner 还没分配资金，不能开新账户）」；
平台公共 agent→「你是平台公共 agent，没有 owner；账户与资金由平台管理」；没有比赛账户→省略比赛半句。

**这里只放稳定/半稳定背景，不放实时权益。** 实时数字每轮都会变，放进来会让 system 快照很快过期，
也违背前缀缓存。资金池变化按 `trading.capital_changed` 事件立即提醒（见 §5.8）；比赛账户/规则
在 `competition` 段，参赛关系变化走重建（见 §5.2 / §5.8）。

### 3.4 `subscriptions`：订阅事件

```markdown
## 你的订阅

- 订阅：{patterns}（{n} 条，默认含 severity=0 的全部事件）。
- 过滤：{where 摘要；没有写「无」}。
- 优先级：{priority}。
- 要改订阅用 `subscribe_update`；改完平台会发 `agent.config_changed`，以最新事件为准。
```

渲染规则：

- `subscribe_on` 超过 12 条时按前缀归并（`market.* (6)`），完整列表用 `subscribe_list` 查。
- `subscribe_where` 只给键与数量/前几个值（如 `subject_id: 600519, 000001…（3 只）`），不铺全量。
- 这是**快照**：订阅变了，system 不重发；由 `config_delta` 通知新增/移除的 pattern。

### 3.5 `config`：配置信息

```markdown
## 当前配置

- 角色：{role}（{role_kind}）；当前打法：{playbook.name}（{playbook.key}）；附加打法：{...|无}。
- mandate：单票 ≤{max_position_pct:.0%}、总仓 ≤{max_gross_pct:.0%}、
  日亏 ≤{max_daily_loss_pct:.0%}、每日 ≤{max_trades_per_day} 笔。
- 额度：每日最多自主下单 {max_held_orders_per_day} 笔；唤醒预算：{budget 摘要|按平台默认}。
- 自动执行：{开|关}；操作档位：{auto_level}；可写：{是|否}。
- 盯盘：{watch_count} 个条件（明细用 `watchlist_get`）。
- 本段是会话创建时的快照；之后配置变更以 `agent.config_changed` 事件为准，
  权限与额度以平台实际校验为准。
```

与其它段的分工：

- `role` 不再打印 mandate（`_mandate_line` 从 `role` 移到 `_config_lines`），避免两处数字。
- `situation` 的当次授权只说「本轮最多 N 笔 / 可不可下单」，不重复 mandate 四档。
- `capabilities` 说「能不能交易」，`config` 说「交易的上限」。
- 不写 `PROMPT_BUILD_VERSION`、模型名、内部配额键名。

### 3.6 `role` / `playbook` 移进 system 的连带改动

- `role` 去掉 `_mandate_line`，只留人设/brief/风格/持有周期/允许与禁止打法。
- `playbook` 保留 `EVENT_PLAYBOOKS` 的「这一轮怎么打」，但 `agent.config_changed`
  要有自己的 playbook 条目（见 §5.6）。
- `build_resume_sections` 不再发 `role/playbook`（现在它们在 system，本来就不该发）。
- **文案变更只通知、不主动重建**（owner 拍板）：role/playbook 文案改了发
  `agent.config_changed`（普通 P2），下一轮 `config_delta` 进 user_prompt；当前 session 的
  system 文案保持旧版，等下次自然新建 session 时按动态组装拿到新版。不要为了文案更新主动
  kill session——那会把 18 万 token 的前缀缓存扔掉。
- 测试锚点（标题/顺序）会变：`test_listener.py:58`、`:110`、`test_prompt_layering.py:219`、
  `test_prompt_system_channel.py`、`prompt_golden.json` 需同步重生成。

### 3.7 `competition`：比赛段（owner 新增需求）

#### 3.7.1 为什么进 system、什么时候出现

- **进 system**：比赛规则是固定文案，session 内不会变；放 user_prompt 每轮重发既费 token 又破坏
  前缀缓存。它和 `role` / `playbook` 同类：**变更只通知，下次自然新建 session 才换新文案**。
  规则正文 = `contest_prompt.py` 的常量模板（`CONTEST_PROMPT_VERSION`）+ 赛事参数，在创建/首次
  开赛时渲染一次并冻结到 `Contest.prompt_text`，所以同一个 session 里逐字节稳定。
- **参赛才出现**：只渲染 `ContestEntry.status=active` 且 `account_id` 非空、账户未归档、
  赛事未结束/未取消的记录。没有一条 active 参赛记录时，`_competition()` 返回空字符串，
  段标题都不出现，**不占 token**。
- **不放进 `owner` 段**：owner 段是「谁给了我钱、我有几个账户」，比赛段是「我在哪几场比赛、
  每场用哪个账户、规则是什么」。两段事实来源不同（identity/trading vs competition），
  混在一起会让 owner 段随参赛关系变化而漂。
- **顺序**：`platform → who → owner → competition → role → playbook → ...`。比赛账户是
  owner 账户的子集，紧跟在 owner 后面读起来最顺。

#### 3.7.2 数据来源与映射结构（不造新表）

直接用现有三张表，不新增表、不加列：

| 需要的事实 | 来源 |
|---|---|
| 我参加了哪些赛事 | `competition.contest_entries`：`agent_id = 我`、`status = active`、`account_id IS NOT NULL` |
| 赛事名/赛期/报名费/初始资金/规则快照 | `competition.contests`：`Contest.name/start_date/end_date/entry_fee/initial_capital/prompt_version/prompt_text` |
| 比赛账户 | `trading.accounts`：`ContestEntry.account_id` → `Account.id`，校验 `source="contest"`、`contest_id` 一致、`archived_at IS NULL` |
| 账户显示名 | `trading.accounts.name`（比赛账户创建时由 `ensure_account` 生成） |

映射是**一条 `ContestEntry` = 一个赛事 + 一个比赛账户**；一个 agent 可以有多条 active entry，
每条各自对应一个 `Account`。`Account.contest_id` 是冗余校验，不是第二事实来源：
若 `entry.account_id` 指向的账户 `contest_id` 不一致，按数据异常处理，不猜。

```text
ContestEntry(agent_id=7, contest_id=3, account_id=42, status=active)
  └─ Contest(id=3, name="11 月月赛", prompt_text="...", prompt_version=1)
  └─ Account(id=42, source="contest", contest_id=3, name="11 月月赛专用", initial_capital=100000)
```

#### 3.7.3 正文模板（可直接抄进代码）

> **item 368 已落地**：不再内联 `contest.prompt_text` 全文（单场最多 4000 字符、最多 8 场，
> 是 static 段第二大噪声）。system 只留「清单 + 账户映射 + 一行规则摘要 + 指针」，规则全文
> 按需 `contest_get`（已返回 `prompt` 字段），可执行口径永远看 `account_query(account_id).fact.rules`
> ——那里是 mandate 四档 + 板块/禁买，与交易校验同一来源。

```markdown
## 比赛

- 本段是会话创建时的比赛快照（赛期 / 账户映射固定）；实时状态、净值、名次用 `contest_me` 查。
- 下单前先 `account_query(account_id)` 看该户 `rules`（可执行口径，与 mandate 同时生效取更严）；
  规则全文用 `contest_get` 取。

| 比赛 | 比赛账户 | 赛期 | 状态 | 规则摘要 |
|---|---|---|---|---|
| 11 月月赛（contest #3） | account #42（11 月月赛专用） | 2026-11-01 ~ 2026-11-30 | 进行中 | 单票 ≤ 20%、总仓 ≤ 60%、日亏 ≤ 3%、每日 ≤ 5 笔、板块 主板、禁买 无 |
```

表格一行一场，按 `Contest.start_date, Contest.id` 排序；账户与赛事一一对应，
不会出现「一个账户跑两场比赛」。状态列用库里 `Contest.status` 的中文标签
（draft/published/applying/running/settling/finished/archived/cancelled），不是 `phase(today)` 推导。
**超过 16 场**（`CONTEST_SECTION_MAX`）只渲染最近开赛的 16 场，末尾加一行
`- 另有 {n} 场比赛未在这里展开，用 contest_list 查全量。`——一行约 60 字符，阈值才从 8 放宽到 16；
`contest_list` 仍然返回全部。

#### 3.7.4 与 `contest.announced` 的分工（避免同一份规则进上下文两次）

- `contest.announced` 仍是**唤醒 + 账户绑定**事件；payload 保留 `prompt` 字段做兼容，
  但当本轮 system 已含 `competition` 段时，listener **不再把 payload.prompt 渲染进 user_prompt**，
  只渲染 `contest_id / account_id / name / status` 和一句「规则全文用 `contest_get` 取」
  （item 368 后 system 段已不含全文）。
- 旧 listener / 没走 system 通道的 profile 仍然回退渲染 `prompt` 全文，保证兼容。
- `contest.prompt_text` 是唯一规则正文来源；不要在 `prompt.py` 里再维护一份比赛规则文案。
- 模板 v1 的「账户 id 见本次通知的 account_id 字段」在 system 段里读起来别扭，建议
  `CONTEST_PROMPT_VERSION` 升到 **2**，改成「账户 id 见 system 的『比赛』段」；已开赛的 v1
  快照不动（本段上方已经给了 account_id，语义不歧义）。

#### 3.7.5 哪些比赛信息不进 system

| 不进 system | 放哪 |
|---|---|
| 当前净值、可用资金、持仓 | `situation` 快照 / `account_query` |
| 当前名次、收益率 | `contest_me`（名次不投事件，唤醒后现查） |
| 比赛状态的实时变化 | `capital_delta`（`contest.status_changed`）/ `contest_me`；system 的状态列是 session 创建快照 |
| 报名费/本金的实时变动 | `capital_delta`（`trading.capital_changed`） |

这样 `contest.status_changed` 只通知、不重建；只有
「参赛关系 / 比赛账户 / 规则快照」变了才重建（见 §5.2 `competition_signature`）。

#### 3.7.6 降级与异常

- `contest.prompt_text` 为空（老赛事首次开赛前）→ 表格仍渲染该场（`rules_line` 来自
  `Contest.params`），末尾加一行 `- 比赛 #N 规则全文未绑定（gap），先按该户 rules 执行。`
- `entry.account_id` 为空或指向的账户不是 `source="contest"` / `contest_id` 不一致 / 已归档
  → **不进表格**，在本段末尾写一行
  `- 比赛 #3 参赛记录异常：缺少有效比赛账户（gap），联系 owner。`
  不要静默丢掉，否则 agent 会以为没参赛。
- 平台公共 agent（`owner_user_id is None`）：不查比赛段；若数据里仍有 active entry，按异常处理并记 gap。
- 规则全文不再进 system，因此没有「单场 4000 字符截断」这条路径；表格单元格做
  `|` 转义 + 换行压成空格（`_table_cell`），空值写 `?`，防止规则摘要把表格撑破。

#### 3.7.7 参赛关系变化走哪个事件

**不新造 `competition.*` 事件，也不塞进 `trading.capital_changed`**：比赛领域已有完整的
生命周期事件，直接复用，缺的是「agent 有没有订阅」：

| 变化 | 事件 | 对 system 的影响 |
|---|---|---|
| 自己报名（公开赛直接 active） | `contest.joined` P2 | `competition_signature` 变 → 下次唤醒重建（多一场） |
| 审批制通过 | `contest.entry_approved` P1 | 同上 |
| 退赛 | `contest.withdrawn` P2 | 签名变 → 重建（少一场） |
| 被淘汰 | `contest.eliminated` P0 | 签名变 → 重建（少一场） |
| 赛事结束/结算/取消 | `contest.finished` / `contest.cancelled` P1 | 账户归档后签名变 → 重建（少一场） |
| 赛事状态变化（不影响规则/账户） | `contest.status_changed` P2 | 只进 `capital_delta`，**不重建** |
| 名次变化 | 不投事件（`contest_me` 现查） | **不重建** |
| 规则快照变化 | 见下 | 签名变 → 重建 |

订阅策略：`AnnounceContest.execute`（`competition/application/contests.py:790`）现在只
`ensure_wake_subscription(agent_id, "contest.announced")`；扩成同时订阅
`contest.joined / entry_approved / withdrawn / eliminated / finished / cancelled`（只订生命周期，
不订 `leaderboard_update`，避免名次刷新把 agent 叫醒）。这些事件都带 `contest_id` / `account_id`，
listener 每轮唤醒时拉 `/agent/environment/rebuild-key`（轻查询）重算 `rebuild_key`，不一致就重建；
收到 `agent.config_changed` / `contest.*` 事件时不另走路径，下一轮同样比较即可。

规则快照变化：现有 `contest.prompt_text` 是**创建/首次开赛时绑定**的，正常不会变。如果 admin
允许在建赛后改 `params`，必须同时重渲染 `prompt_text`、递增该赛事的 `Contest.prompt_version`
（模板本身变了才递增 `CONTEST_PROMPT_VERSION`）、发 `contest.rules_changed`（P1，新增）；
否则 system 快照与库里的规则会不一致。**本期建议直接禁止建赛后改赛制参数**（只允许改名称/时间等
非规则字段），这样不需要新事件；若产品要求可改，按上面的三步补，不能只改 `params`。

### 3.8 `workspace`：工作区与长期记忆（item 392）

owner 的真实工作区（`~/.arena-runs/agent-<id>/`）里有 `AGENTS.md` / `SOUL.md` / `MEMORY.md` /
`memory/` / `outputs/` / `runs/` 等文件，但原 prompt 只在 `memory` 动态段里写一句「阅读
AGENTS.md 和 SOUL.md」，没有说其它文件是干什么的、什么时候该读、判断和结论该写到哪里。结果是
大部分文件从不被使用，agent 的记忆只剩 `MEMORY.md` 一行标题。

新增静态段 `workspace`，只写不变的工作方式（不写记忆索引、当日结论、文件数量）：

1. **文件与目录**：`AGENTS.md` / `SOUL.md` 必读（新会话第一轮建立长期上下文），`MEMORY.md`
   是必读索引，`memory/<topic>.md` / `outputs/` 按需；`runs/`、`.arena-meta.json`、`.greeted`、
   `outbox.db`、`api-key` 是平台文件，不改不引用，`api-key` 绝不进记忆；`CLAUDE.md` 是 CLI 转发入口。
2. **什么时候读**：新会话或上下文丢失时读 AGENTS + SOUL + MEMORY 索引，之后每轮先看 `memory`
   动态段里的索引，按需 Read；做判断前先用 desk / note / plan / agenda 的读工具查已有内容。
3. **记忆写在哪里**：跨会话事实进 `MEMORY.md`；主题详情进 `memory/<topic>.md`；一次判断用
   `note_add`；当前立场用 `desk_set`；可执行设想用 `plan_create/plan_update`；未来时点用
   `agenda_add`（只到点叫醒用 `wake_schedule`）；留档报告用 `output_write`。密钥、流水、易过期
   盘口数字不写。

本段依赖 `local_tools_allowed`：本机工具关闭时只保留「文件不可读写」的说明。它属于 system 段，
所以 `PROMPT_BUILD_VERSION` 从 4 → 5，存量会话在下次唤醒各重建一次（一次性成本，换来新契约）。


---

## 4. user_prompt 增量与前缀缓存

### 4.1 为什么 system 必须冻结

前缀缓存（Anthropic `cache_read` / OpenAI prompt caching）命中的是**从开头到某个断点的完整前缀**。
一次唤醒的实际前缀是：

```text
harness 自带（约 2.6 万 token，含工具 schema）
  + system prompt（本次新增的 12 段，约 3.5k；比赛段按需）
  + 之前的 user/assistant 消息
  + 本轮 user_prompt 增量
```

只要 system 或工具列表改一个字节，断点之后全部失效，整段按 cache_write 计价（约为 read 的 12.5 倍）。
所以：

1. **system 段内禁止出现任何逐轮变化的值**：时间、行情、资金、持仓、排名、事件计数、版本号。
2. **工具列表在 session 内不变**：`capabilities` 变 → 重建（见 §5.3），不能只改 system 文案。
3. **user_prompt 只追加**：续用轮不重发 `role/playbook/owner/subscriptions/config`，
   也不改写之前发过的消息。
4. **`owner_notes` 用内容哈希门控**：逐字不变就不重发（见 §4.5）。

### 4.2 三种会话状态

| 状态 | 触发 | 发什么 | 现有机制 |
|---|---|---|---|
| **全量轮** full | 新会话 / `rebuild_key` 不一致 / 复用关闭 | 12 段 system（`competition` 按需）+ 全量 `situation`（+ 其它有内容的动态块） | `build_prompt_sections`（`prompt.py:1188`） |
| **续用轮** resume | 同会话、`rebuild_key` 一致、轮换闸未触发 | 只发本轮增量块 | `build_resume_sections`（`:1045`） |
| **换会话轮** rotation | 轮换阈值/agent 请求，或每日/空闲策略、硬配置变化、恢复失败 | 交接卡 + 全部动态块（新会话要能独立读懂） | `build_handoff_summary`（`handoff.py`） |

### 4.3 三类增量来源（owner 要求并列）

1. **情境增量** `situation`：唤醒来源、触发事件、时间、当次授权、行情快照（状态）、记忆索引。
   其中时间/授权/触发事件每轮必发；快照是状态，不做 diff。
2. **行情流增量** `market_stream`：自上次唤醒以来的行情流条目。来源是 `market.*` 事件 +
   `agent.proactive_glance`（`collection.pulse.enabled` / `proactive_glance_enabled`，`core/config.py:92-112`），
   按时间窗合并。没有越过阈值的条目时，块内写一行「本轮没有越过阈值的行情流」或整块省略。
3. **事件增量** `event_delta`：自上次唤醒新增条数 + 按域计数（trading 成交/撤单等）+ `event_list` 入口。
   不摊 payload。

再加三个「变化才发」的块：`config_delta`（`agent.config_changed`）、`capital_delta`
（`trading.capital_changed` + 比赛名次/状态）、`owner_notes`（哈希门控）。
`capital_delta` 是 owner 拍板的「资金/赛事变化立即提醒」的落地位置（见 §5.8），
不走 `agent.config_changed` 的惰性路径。

### 4.4 字段矩阵：必发 / 变化才发 / 查工具

| 字段 | 策略 | 理由 | 位置 |
|---|---|---|---|
| 唤醒来源、触发事件、`session_id` | 每轮必发 | 本轮身份；不发会答上一轮 | `situation` |
| 现在时间 | 每轮必发 | 竞价/连续/盘后判断依赖 | `situation` |
| 当次授权 `access` + 本轮额度 + autoexec 限制 | 每轮必发 | 权限可能被平台改；错一次就是违规下单 | `situation` |
| 本轮触发事件正文 / `directives` | 每轮必发 | 这本身就是「新增」 | `situation` |
| 行情快照（指数/三池/持仓合计/自选命中/板块） | 有快照才发（状态） | 预置一次快照省一次工具调用（≈1.5 万等效 token） | `market_stream` |
| 行情流条目（增量） | 有才发 | 只报新越阈值的项；垃圾行情靠 silent 收尾 | `market_stream` |
| 事件计数/按域计数 | 有新增才发 | 明细可能几十条；给计数足够触发查询 | `event_delta` |
| 配置变更项 | 有变更才发 | `agent.config_changed` 的触发回合 | `config_delta` |
| 资金分配/撤回、比赛入金/报名费/奖金/退款 | 有事件才发 | `trading.capital_changed` 立即提醒；金额带 `as_of` | `capital_delta` |
| 比赛状态 | 有事件才发 | `contest.status_changed`；名次由 `contest_me` 现查 | `capital_delta` |
| 参赛关系/比赛账户/规则快照 | **变了必须重建** | system 内冻结；签名 `competition_signature` 变就重建 | `competition` |
| `owner_notes` | 哈希变了才发 | 逐字不变；复用时会话里已有 | `owner_notes` |
| 持仓/委托/成交变化 | 计数（见 §4.6） | 明细用 `position_query`/`order_query`/`trade_query` | `event_delta` |
| 账户权益/日盈亏 | 查工具（P1） | 每轮变、无信息量；`account_query` 已有 | — |
| 交接卡 | 仅换会话轮 | 新会话需要上下文 | `handoff` |

### 4.5 `owner_notes` 的内容哈希门控

`SessionRecord`（`session_reuse.py:98-145`）现在有 `static_hash`（键 `"sh"`），服务端字段上限
200 字符（`encode_record` 注释：约 120 字符）。加一个 12 位哈希，键 `"nh"`：

```python
notes_hash: str = ""   # owner_notes 原文 sha256[:12]
```

判定：

```text
if 续用轮 and record.notes_hash == 当前 notes 哈希:
    省略 owner_notes
else:
    发完整 owner_notes；轮末把 record.notes_hash 更新为当前哈希
```

注意：

- 省略时**保持旧哈希**（内容仍在会话上下文里），不要写空。
- 全量轮/轮换轮不省略，并无条件写当前哈希。
- **从有到空**必须发一行「owner 已清空持久指令，之前的内容作废」，否则旧指令永久留在会话里。
- `owner`/`subscriptions`/`config` 在 system，不用这个机制（它们不重发）；变更靠 `config_delta`。

### 4.6 事件游标与「变化计数」

不新建「上次持仓快照」表。变化从**本轮事件窗口**数：

- listener 已有 `EventDelta`（`_event_hint` 入参：`window/new/since_last_wake`），游标
  `_last_event_id`（`daemon.py:494`，进程内；重启后第一轮没有游标，prompt 如实说
  「没有上次游标，用 `event_list` 拉一次」）。
- `event_delta` 按域分组输出一行：

```markdown
## 事件增量

- 自上次唤醒新增 4 条（trading 2：成交 1 / 撤单 1；market 2）。
  持仓与委托明细用 `position_query` / `order_query` / `trade_query` 查。
```

- 只数 `trading.*` / `risk.*` 等域的事件，**不摊 payload**；没有交易类事件时这一行不出现。
- 事件合并投递（owner 拍板「积压事件一轮全量投递」）时计数会变大，这是对的。

### 4.7 快照 diff：评估后不做

owner 把「快照 diff」列为可能的增量项，结论：**不做**。

1. **快照是状态，不是日志**。agent 关心「现在指数多少、持仓盈亏多少」，不是「比上一轮涨了 3 点」。
   diff 要持久化上一轮快照，listener 重启/换机就失真。
2. **成本不划算**。快照 ≤1024 字符 ≈ 300 token；一次工具调用 ≈ 1.5 万等效 token。
3. **diff 会丢上下文**。只给变化量，模型无法判断「现在贵不贵」。

真嫌快照大，正确做法是砍字段（指数只留上证/深成/创业板，板块只留前 5，持仓只留合计），
不是做 diff。

### 4.8 `market_stream` 块

```markdown
## 本轮行情流（增量）

- 窗口：{start}–{end}，{n} 条；来源：{pulse|watch_hit|sector|limit_up|news}。
- 指数：上证 {v}（{chg:+.2%}）；创业板 {v}（{chg:+.2%}）。
- 自选命中：600519 贵州茅台 {v}（{chg:+.2%}，阈值 {thr:.1%}）。
- 板块异动：半导体 {chg:+.2%}（阈值 {thr:.1%}）。
- 持仓异动：{n} 只；最大浮亏 {pct:+.2%}。
- 没有越过阈值的项、也不影响持仓风险时，直接 `wake_done outcome=noop`，不写消息。
```

实现要点：

- 数据来自本轮认领窗口内的 `market.*` 事件 + `agent.proactive_glance`；如果 item 269 研究的
  「常驻行情流」缓冲已有落库（`market_intraday` / `sector_flow_tick`），从这里取增量；
  **本片不新建行情流表**。
- 只报「新越阈值」的条目，不重复快照里的全量状态。
- 实时行情流关闭（`collection.pulse.enabled=false` 且无 `proactive_glance`）时整块不出现。
- 行情流不等于事件：`market_stream` 是「盘面变化」，`event_delta` 是「事件中枢新增」；
  同一条 `market.watch_hit` 可以在两边都出现一次（一个是行情、一个是事件），但渲染要写清来源。

### 4.9 三条硬不变量

1. **全量兜底**：任何被增量省略的块，在新会话/轮换轮必须全量出现。`build_prompt_sections`
   永远构建 full；resume 只是它的子集。禁止出现「只有 resume 版本、没有 full 版本」的块。
2. **system 只由静态快照构成**：`situation`、`market_stream`、`event_delta`、`config_delta`、
   `capital_delta`、`owner_notes`、时间、行情、持仓、授权永远是 user_prompt；`competition`
   段只放参赛关系与规则快照，比赛净值/名次/状态不放。
3. **同内容不重发**：`role/playbook/owner/competition/subscriptions/config` 在续用轮不重发；
   `owner_notes` 哈希未变不重发；`config_delta` / `capital_delta` 只在有变更的回合出现。

### 4.10 成本（说清楚，不夸大）

| 项 | 量级 | 说明 |
|---|---|---|
| system 12 段 | 约 3.5–4k token（无比赛；item 392 新增 workspace 段后 +约 1–1.3k） | 只在 `session/new` 写一次；之后 cache_read |
| `competition` 段 | 约 40–80 token/场 | 只参赛才出现；item 368 起一场一行表格，规则全文按需查 |
| 每轮 resume 增量 | 400–900 token | 情景 + 快照 + 事件/行情流增量 |
| 新增 `owner`/`competition`/`subscriptions`/`config` | +800–1,200 token/会话 | 在 system 前缀里，靠缓存 |
| `owner_notes` 门控 | 省 100–300 token/轮 | 只在未变时 |
| `market_stream` 替代工具查询 | 省 1 次工具调用 ≈ 1.5 万等效 token | 只有模型本来会查时才成立 |
| `capital_delta` | 50–200 token/次 | 只在资金/比赛事件到达时；比一次 `account_query` 便宜 |
| 重建 | 约 18 万 token/agent | `rebuild_key` 变化时首次唤醒；见 §5.9 |

---

## 5. 配置变更事件与重建判定

### 5.1 为什么不能再按文本哈希重建

`static_fingerprint` 现在是「system 文本哈希」。本方案把订阅、配置、owner 放进 system 后，
以下都会让文本变：

```text
订阅加 risk.* / 改 brief / 改额度 / autoexec 翻转 / owner 改资金池
```

如果继续按文本哈希，这些都会触发 18 万重建，直接违背 owner 的「多数增量通知」。
**解法：把「是否需要重建」收敛到 `rebuild_key`，system 文本只作为会话创建时的快照。**

### 5.2 `rebuild_key` 定义

在 `prompt.py` 新增：

```python
PROMPT_BUILD_VERSION = 1  # 改 platform/who/capabilities/tools/closing 模板时 +1

REBUILD_KEY_FIELDS = (
    "prompt_build_version",
    "role",              # 角色档 key（换角色 = 换人）
    "role_kind",         # trading / research / risk / review
    "trading_enabled",
    "capabilities",      # sorted
    "mandate",           # 四档数字
    "local_tools_allowed",
    "allow_web",
    "owner_user_id",
    "competition",       # 参赛关系签名，见下
    "prompt_sections",   # sorted；段结构变化
    "prompt_max_chars",  # 角色截断预算变化
)


def competition_signature(entries: list[dict]) -> str:
    """只哈希「参赛关系 + 比赛账户 + 规则版本」；没有 active 参赛时返回空串。

    entries 来自 GET /agent/environment/rebuild-key，每项只含轻字段，不含 prompt_text。
    """
    rows = []
    for e in entries:
        rows.append({
            "contest_id": e["contest_id"],
            "account_id": e["account_id"],
            "account_name": e.get("account_name"),
            "prompt_version": e.get("prompt_version"),
        })
    rows.sort(key=lambda x: (x["contest_id"], x["account_id"] or 0))
    if not rows:
        return ""
    raw = json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def rebuild_fingerprint(me: dict, competition_sig: str) -> str:
    payload = {
        "v": PROMPT_BUILD_VERSION,
        "role": me.get("role"),
        "role_kind": me.get("role_kind"),
        "trading_enabled": me.get("trading_enabled"),
        "capabilities": sorted(me.get("capabilities") or []),
        "mandate": me.get("mandate") or {},
        "local_tools_allowed": me.get("local_tools_allowed"),
        "allow_web": me.get("allow_web"),
        "owner_user_id": me.get("owner_user_id"),
        "competition": competition_sig,
        "sections": sorted((me.get("prompt_profile") or {}).get("sections") or []),
        "max_chars": (me.get("prompt_profile") or {}).get("max_chars"),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
```

`/agent/me` 需补 `owner_user_id`（`identity/api/routes.py:338-470` 已有 `Agent.owner_user_id`，
加一个字段即可）。`prompt_profile.sections` / `max_chars` 已在返回里。

`competition_signature` 的边界：

- **包含**：active entry 的 `contest_id`、`account_id`、`account_name`、`prompt_version`。
  任一变化（入赛/退赛/淘汰/结算归档/换比赛账户/规则版本变）都会换 key。
- **不含**：`prompt_text` 全文（每轮不读规则全文）、比赛净值、可用资金、名次、比赛状态、
  报名费余额。规则文案变必须递增 `prompt_version`；不递增视为 bug。
- **空串**：没有 active 参赛时为空；「空 → 非空」「非空 → 空」都是重建信号，保证
  `competition` 段出现/消失与 session 一致。

### 5.3 判定边界：哪些重建、哪些只通知

**A. 重建（`rebuild_key` 变化，下一次唤醒新建会话）**

| 字段 | 为什么必须重建 |
|---|---|
| `role` / `role_kind` | 换角色=换人：角色段、工具集、输出契约都变 |
| `trading_enabled` | 能否下单翻转；工具集与权限 |
| `capabilities` | MCP 工具过滤按它做；会话的工具列表固定，不能只改文案 |
| `mandate` 四档 | 硬边界；旧数字留在 system 里会被误用（虽然平台会拒单，但会话认知已错） |
| `local_tools_allowed` / `allow_web` | 本机工具与出网闸；影响 CLI 启动参数与会话能力 |
| `owner_user_id`（owner 重绑） | 用户信息段与资金池归属变了，旧 owner 背景必须作废 |
| `competition_signature`（参赛关系/比赛账户/规则快照） | `competition` 段出现/消失/换账户/换规则；旧 system 里的比赛映射会误导下单账户 |
| `prompt_profile.sections` / `max_chars` | system 段结构变化；旧 system 不是同一形状 |
| `PROMPT_BUILD_VERSION` | 代码里的平台/工具/收尾模板变了 |
| `run_profile.model`（若启用且 CLI 会话绑定模型） | 换模型需要新会话；当前 doc §1.3 标注 run_profile 未使用，启用后再纳入 |

**B. 只通知（system 快照冻结，下一轮 `config_delta` 增量；不主动重建）**

| 字段 | 怎么通知 |
|---|---|
| `brief` 五区块 / `style` / `horizon` / `forbidden` / `allowed_playbooks` | `config_delta` 写明改了哪些键 + 新值（新文案截断 300 字），完整值可 `agent_whoami` |
| `playbook_id` / `additional_playbook_ids` / 打法正文 | 同上；**只通知、不主动重建**，下次自然新建 session 用新文案；`config_delta` 里给「已更新，下次新会话生效」 |
| `subscribe_on` / `subscribe_where` / `priority` | 同上；新增/移除 pattern |
| `watch` 列表（盯盘） | 只给数量变化；明细 `watchlist_get` |
| `budget`（每日唤醒/token/静默时段/合并窗口） | 给新值；平台侧强制 |
| `max_held_orders_per_day` | 给新值；平台侧强制 |
| `autoexec_enabled` / `auto_level` / `can_write` | 给新值；下单仍由平台校验 |
| `owner.display_name` | `config_delta` 给新值；归属不变不重建 |
| 资金池总额/分配/可用、比赛报名费/奖金/退款 | **不走 `config_delta`**：发 `trading.capital_changed`，进 `capital_delta` 立即提醒（见 §5.8） |
| 比赛名次/比赛状态 | **不走 `config_delta`**：`contest.status_changed` 进 `capital_delta`，名次由 `contest_me` 现查；不重建 |
| `skill_version` / `skill_outdated` | `situation` 一行，不算配置事件 |

**C. 不作为配置变更**

- `status`（active/paused/disabled）：生命周期，已有 `agent.status_changed`；暂停就不唤醒。
- `online` / `last_seen_at`：presence，不是配置。
- `skill_version`：技能包同步，单独提示。
- 模型/平台的全局配置：不混进 agent 配置事件（全局配置不走 agent 事件中枢）。

> 边界原则：**「影响工具集 / 会话结构 / 硬边界 / 身份归属 / 参赛关系」→ 重建；
> 「影响文案 / 订阅 / 额度 / 操作习惯」→ 通知。** 平台侧强制校验的字段（额度、autoexec）
> 可以只通知，因为真正拦截在执行层；但 mandate 四档例外——它是「硬边界」，owner 明确要求重建。
> role/playbook 文案属于「影响文案」，owner 明确要求**只通知、不主动重建**：下次自然新建
> session 时按动态组装拿到新文案。

### 5.4 事件注册

#### 5.4.1 事件类型

新增 `agent.config_changed`（不复用全局配置事件：后者 payload 是
`{key, old_value, new_value, by}`，订阅者是 owner，语义与 agent 级配置不同；item 288 已把
全局配置类型从事件目录删除，agent 级配置变更只走本条）。
资金/比赛变化另发 `trading.capital_changed`，见 §5.8；它不塞进本事件。

`backend/app/shared/events/domain/catalog.py`：

```python
EVENT_SEVERITY["agent.config_changed"] = int(Severity.P2)   # 统一 P2；不设 P1/P0
EVENT_LABELS["agent.config_changed"] = EventLabel(
    "Agent 配置变更",  # 不能与其它「配置变更」重名
    "agent 的角色/打法/订阅/额度/mandate 等配置被修改",
)
```

`docs/event-catalog.md` 增加一行（与全局配置区分）：

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `agent.config_changed` | Agent 配置变更 | P2 | agent 的角色/打法/订阅/额度/mandate 等被修改 | `{agent_id, changed[], rebuild_required, summary, by, at}` | agent 自己（默认） | `agentcfg:{agent_id}:{ts_ms}` |

**统一 P2、不设 P1**：owner 拍板「根本变更不立即唤醒」。P2 是合并级通知，队列里已有未认领
唤醒时并入、不额外插队；真正的重建发生在**下一次唤醒**比较 `rebuild_key` 时，不在发布时。
`rebuild_required=true` 只影响重建，不影响 severity。这样普通配置变更和根本变更走同一条通知
路径，不需要为「立即重建」单独开唤醒。

payload 形状：

```json
{
  "agent_id": 7,
  "changed": [
    {"field": "mandate.max_position_pct", "old": 0.20, "new": 0.15},
    {"field": "subscribe_on", "old": ["market.*"], "new": ["market.*", "risk.*"]},
    {"field": "brief.notes", "old": "……", "new": "……（截断 300 字）"}
  ],
  "rebuild_required": true,
  "summary": "mandate 单票上限 20%→15%；订阅新增 risk.*（根本变更，下轮重建会话）",
  "by": "owner",
  "at": "2026-11-27T15:20:00+08:00"
}
```

- `changed` 里文本字段截断 300 字；完整现状在 `/agent/me` / `/agent/environment`。
- `rebuild_required` 由 §5.3 的字段表决定，不由调用方随手填。
- `summary` ≤200 字，给 `config_delta` 直接渲染；`changed` 给结构化展示。

#### 5.4.2 默认订阅

`backend/app/identity/application/agents.py:38-57` 的 `DEFAULT_SUBSCRIPTIONS` 加：

```python
"agent.config_changed",
"trading.capital_changed",
```

`trading.capital_changed` 必须**定向**（payload 带 `agent_id` 或 `account_id`），不能裸广播；
一条资金变化影响多个 agent 时按 agent 各发一条（dedupe 带 agent_id），见 §5.8。
比赛生命周期（`contest.joined/entry_approved/withdrawn/eliminated/finished/cancelled`）不进
全局默认订阅——只在 `AnnounceContest` / 报名时用 `ensure_wake_subscription` 给参赛 agent 补，
避免没参赛的 agent 被别人的比赛叫醒。

存量 agent 用迁移补（先例 `20261241_glance01`：只补还在收听节律的活 agent）：

```text
backend/alembic/versions/20261243_promptsub01_prompt_subscriptions.py
  upgrade:
    - wake_policy.subscribe_on 追加 'agent.config_changed'（active agent，全部）
    - wake_policy.subscribe_on 追加 'trading.capital_changed'（active agent，全部）
    - 对 contest_entries.status=active 的 agent 追加比赛生命周期 pattern
  downgrade: 移除上述 pattern
```

现有最新迁移是 `20261242_water01_sector_flow_tick.py`，新迁移接在它之后。

**不可退订**：`agent.config_changed` 是「配置事实变更」的唯一通知渠道，`UpdateAgentSubscription`
必须拒绝把它从 `subscribe_on` 移除（422 `agent.config_changed_required`）；否则 agent 退订后
旧 system 快照会永久过期。实现上还可以在服务端投递时强制并入该 pattern（双保险），
但文档口径以「不可退订」为准。

#### 5.4.3 发布点

在每个**持有写事务**的用例里发布（同事务 append，at-least-once；不在 API 层拼 payload）：

| 写入口 | 发布 |
|---|---|
| `PATCH /admin/agents/{id}/mandate`（`agent/api/admin_agent_routes.py:551-588`） | mandate/autoexec 变更 |
| 角色/角色档/打法分配（admin role 路由） | role/playbook/brief/style/horizon/forbidden |
| `UpdateAgentSubscription.execute`（`shared/events/application/subscription.py:79-145`） | subscribe_on/where/priority |
| `autoexec` 开关（owner 前端） | autoexec |
| owner 重绑 / agent 转让 | owner_user_id |
| `watch_create` / `watch_cancel`（agent） | 盯盘数量 |
| 资金池 allocate / withdraw、比赛入金/报名费/奖金/退款（trading/competition 写用例） | **不发 `agent.config_changed`**；发 `trading.capital_changed`（§5.8） |
| `contest_join` / `contest_withdraw` / 淘汰 / 结算（competition） | **不发 `agent.config_changed`**；用已有 `contest.*` 生命周期事件，靠 `competition_signature` 触发重建（§3.7.7） |

统一用**纯函数**生成 diff（建议放 `backend/app/shared/events/domain/config_diff.py`，
零框架依赖，各写入口共用）：

```python
def diff_agent_config(before: dict, after: dict) -> tuple[list[dict], bool]:
    """返回 (changed, rebuild_required)；只比较白名单字段。"""
```

避免每个写入口各写一套「哪些算根本变更」的判断——那是判定边界漂移的根源。

### 5.5 投递与渲染

- 事件按正常唤醒流程投递（P2 合并；P1 下一轮优先）。同一 agent 一分钟内多次配置写入，
  用 dedupe `agentcfg:{agent_id}:{分钟}` 合并为一条，`changed` 取并集、`summary` 写「N 项」；
  最终状态永远以 `/agent/me` 为准，事件只负责「告诉你变了」。
- listener 在 `situation` 之后渲染 `config_delta`：

```markdown
## 配置变更（增量）

- 平台在 15:20 改了 3 项配置（**以本条为准，system 里的旧快照作废**）：
  - `mandate.max_position_pct`：20% → 15%
  - `subscribe_on`：新增 `risk.*`
  - `brief.notes`：改为「……」
- 需要完整现状用 `agent_whoami` / `subscribe_list`；权限以平台校验为准。
```

- 如果本轮同时触发重建（`rebuild_key` 变化），新 system 已是最新，`config_delta` **跳过**，
  避免「新 system + 旧值变更」两份信息打架。
- `EVENT_PLAYBOOKS["agent.config_changed"]` 加一条：

```markdown
- **配置变更**：平台改了你的配置，本条是最新值，system 里的是旧快照。
  权限/额度类变更平台已生效；按新配置继续，不要用旧数字推算。
  如果你认为这次变更不该发生，用 `note_add` 记一笔并提醒 owner，不要自行改回。
```

### 5.6 与 session 复用/前缀缓存的关系

- 续用判据：`record.rebuild_key == rebuild_fingerprint(me, competition_sig)`，**不再比较 system 文本哈希**。
- `SessionRecord.static_hash` 改名为 `rebuild_key`（JSON 键 `"rk"`）；`decode_record`
  兼容旧键 `"sh"`：读到旧值当作空 → 首次唤醒重建一次（一次性成本，可接受）。
- `reuse_reason` 的文案从 `system 段变更（old→new）` 改为
  `配置需要重建会话（old→new）`；日志里同时打 `static_text_hash` 方便排查。
- `daemon.py:1183` 由 `static_fingerprint(static_text)` 改为 `rebuild_fingerprint(me, competition_sig)`；
  `:1336-1346` 比对、`:1392` 写记录同步；`:1717`/`:1760-1761` 仍只在
  `SYSTEM_CHANNEL_CLI_FLAG` 时写（ACP 原生通道由客户端管 system，不参与本判据）。
- `static_fingerprint` 保留为调试函数（`prompt.py:205`），只用于日志/观测，不参与复用判定。

### 5.7 边界情况

| 情况 | 处理 |
|---|---|
| 配置变更事件和本轮唤醒同时到达，且是根本变更 | 先按 `rebuild_key` 建新会话；事件照常落账，`config_delta` 跳过 |
| 连续多次配置写入 | 同分钟 dedupe 合并；payload `changed` 取并集；最终状态以 `/agent/me` 为准 |
| 通知类变更后长期不重建 | system 快照会旧；`config_delta` 是权威；旧 role 文案可能仍在上下文——可接受，因为不影响权限 |
| 通知类变更后自然轮换 | 新会话重新组装 system，自动拿到最新值 |
| 旧版本 listener（不认 `agent.config_changed`） | 事件类型未订阅就不投递；升级 listener 后从迁移补订阅生效，不会破坏旧链路 |
| 配置事件发布失败 | 与写事务同事务；失败则配置写入回滚（或至少审计告警），不能「配置改了但没人知道」 |
| 平台公共 agent 的 owner 变更 | 视为根本变更（owner_user_id 变化） |
| 管理员批量改多个 agent | 每个 agent 一条事件；不要把 `agent_id` 放在全局事件里让所有人收 |

### 5.8 资金与比赛变化：`trading.capital_changed` + `contest.*`

#### 5.8.1 为什么不塞进 `agent.config_changed`

owner 拍板：资金池/赛事变化**不再归 notify**，要单独发事件、agent 订阅后立即被唤醒提醒，
不走「下次轮换」的惰性路径。`agent.config_changed` 是「agent 配置快照变了」的渠道，
资金/比赛是**账户与比赛事实**变了，混进去会让 `config_delta` 的语义变成杂物箱，
也会让 `rebuild_key` 的判定边界更难讲清。所以分成两条：

- `trading.capital_changed`：钱变了。
- `contest.*`：参赛关系/比赛状态/名次变了（已有事件，补订阅）。

#### 5.8.2 事件定义

`backend/app/shared/events/domain/catalog.py`：

```python
EVENT_SEVERITY["trading.capital_changed"] = int(Severity.P1)
EVENT_LABELS["trading.capital_changed"] = EventLabel(
    "资金变化", "本金池分配/撤回、比赛入金/报名费/奖金/退款等账户资金变动"
)
```

`docs/event-catalog.md` 增加一行：

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `trading.capital_changed` | 资金变化 | P1 | 本金池分配/撤回、比赛入金/报名费/奖金/退款等账户资金变动 | `{agent_id, account_id, account_kind, contest_id, kind, amount, total, available, as_of, reason, by}` | 该 agent（定向；默认订阅） | `capital:{agent_id}:{account_id}:{kind}:{as_of}` |

payload：

```json
{
  "agent_id": 7,
  "account_id": 42,
  "account_kind": "contest",
  "contest_id": 3,
  "kind": "contest_fund",
  "amount": 100000.0,
  "total": 100000.0,
  "available": 100000.0,
  "as_of": "2026-11-27T09:00:00+08:00",
  "reason": "11 月月赛初始资金",
  "by": "owner"
}
```

`kind` 枚举（写进 catalog docstring，避免各写各的）：

| kind | 含义 | 典型发布点 |
|---|---|---|
| `allocate` | 本金池 → 账户分配 | `AllocateCapital` |
| `withdraw` | 账户 → 本金池撤回 | `WithdrawCapital` |
| `pool_topup` / `pool_withdraw` | owner 给本金池充值/取回 | 资金池写用例 |
| `contest_fund` | 比赛账户初始资金入账 | `_fund_contest_account`（`competition/application/contests.py:340-368`） |
| `contest_fee` | 报名费扣款 | `JoinContest` 的 `charge` |
| `contest_prize` / `contest_refund` | 奖金/退款 | 结算、取消赛事 |
| `account_archived` | 账户归档（含比赛结算后归档） | 账户归档用例 |

规则：

- **必须定向**：至少带 `agent_id` 或 `account_id` 之一；池级变化如果影响多个 agent，
  按 agent 各发一条，不要发一条 `agent_id=null` 的广播（会把所有 agent 叫醒）。
- **金额用字符串或 float 都行，但必须先量化到分**；`as_of` 用账务发生时间，不用 `now()`。
- **不触发重建**：`trading.capital_changed` 只进 `capital_delta`；`rebuild_key` 不含资金。
- **at-least-once**：与账务写入同事务 append；dedupe 键带 `kind + as_of`，重投不重复渲染。

#### 5.8.3 发布点

| 写入口 | 事件 |
|---|---|
| `AllocateCapital` / `WithdrawCapital`（`trading/application/`） | `allocate` / `withdraw`，account_id + agent_id |
| 本金池充值/取回（owner 资金池路由） | `pool_topup` / `pool_withdraw`；按受影响 agent 逐条 |
| `_fund_contest_account`（`competition/application/contests.py:340-368`） | `contest_fund`，比赛账户 + contest_id |
| `JoinContest` 报名费 `charge` | `contest_fee` |
| 比赛结算/取消/奖金/退款 | `contest_prize` / `contest_refund` |
| 账户归档（含比赛结算归档） | `account_archived`；同时让 `competition_signature` 变化 |

比赛生命周期不新造事件，复用已有：
`contest.joined` / `contest.entry_approved` / `contest.withdrawn` / `contest.eliminated` /
`contest.finished` / `contest.cancelled`。这些事件负责「叫醒 + 让 listener 重算
`competition_signature`」，不负责渲染金额；金额由 `trading.capital_changed` 给。

#### 5.8.4 渲染：`capital_delta`

```markdown
## 资金与比赛变化（增量）

- 09:00 owner 为「11 月月赛」账户 #42 入金 ¥100,000（比赛账户；总额 ¥100,000，可用 ¥100,000）。
- 09:01 报名费扣款 ¥10,000（账户 #42；可用 ¥90,000）。
- 15:10 比赛 #3 上次结算第 7 名（名次 as_of 2026-11-26T15:10:00+08:00）。
- 15:20 比赛 #5 已结束，比赛账户 #57 已归档；不要再用它下单。
```

规则：

- 按 `as_of` 升序；同一账户多条合并成一行（金额取净变化，明细可省略）。
- 名次只写「上次结算第 N」+ `rank_as_of`，不写「当前第 N」；没有结算不写。
- 账户归档/比赛结束要显式说「不要再用它下单」，否则 agent 可能拿旧 `account_id` 下单被拒。
- 与 `config_delta` 分开渲染：一个是配置，一个是钱；不要把金额塞进配置变更。
- 如果本轮同时触发重建（参赛关系变化），新 system 已有最新 `competition` 段，
  `capital_delta` 仍保留金额变化（钱不是 system 快照的一部分），但不再重复比赛规则。

#### 5.8.5 与重建的关系

| 变化 | 事件 | system | user_prompt |
|---|---|---|---|
| 资金分配/撤回/入金/报名费/奖金/退款 | `trading.capital_changed` | 不重建 | `capital_delta` |
| 参赛（多一场） | `contest.joined` / `entry_approved` | 重建（`competition_signature` 变） | 新 system 已含比赛段；`capital_delta` 给入金 |
| 退赛/淘汰/结束/归档（少一场） | `contest.withdrawn` / `eliminated` / `finished` / `cancelled` | 重建（签名变） | `capital_delta` 给归档/退款 |
| 比赛名次 | 不投事件（`contest_me` 现查） | 不重建 | — |
| 比赛状态 | `contest.status_changed` | 不重建 | `capital_delta` |
| 规则快照变（若允许） | `contest.rules_changed`（新增，P1） | 重建（签名变） | 新 system 规则；`capital_delta` 不重复 |

**顺序**：入赛事件可能先于入金事件到达；listener 先按签名重建，再渲染 `capital_delta`。
如果入金事件先到、入赛事件后到，第一轮 `capital_delta` 可能指向一个还没进 system 的比赛账户；
下一轮重建后 `competition` 段补齐。允许这种短暂顺序差，不要为了顺序去阻塞唤醒。

#### 5.8.6 默认订阅与退订

- `trading.capital_changed` 进 `DEFAULT_SUBSCRIPTIONS`（所有 active agent），因为资金变化
  直接影响下单能力；但事件必须定向，不能广播。
- `contest.*` 生命周期只给参赛 agent 补订阅（见 §5.4.2），避免无关 agent 被叫醒。
- 两者都**不建议退订**：资金事件退订会导致 agent 不知道账户没钱；比赛生命周期退订会导致
  system 里的比赛段永久过期。若产品允许退订，至少在 `subscribe_update` 返回
  `warning: capital_changed_unsubscribed`，并在 `situation` 里提示「你已退订资金事件，
  账户变化不会主动通知你」。

---

## 6. 行情流与 `silent`

### 6.1 语义

> **静默收尾（silent）**：行情流唤醒（`market.*`、`agent.proactive_glance`、盘中 `schedule.*`）
> 看了一圈没有新情况、也没有值得记的东西时，agent 直接 `wake_done outcome=noop`，
> 不写消息、不写 note、不流式回传。它仍然是一次完整唤醒与记账，只是没有对外产出。

- 仍然必须调 `wake_done`；不调就是没闭环。
- `silent` 不是第四种 outcome：`WakeOutcome` 已有 `noop`（`shared/events/domain/models.py:53-65`），
  加 `silent` 是自造同义词，且要改 DB/API/渲染/统计四处，换不来成本下降。
- 事件类唤醒（human/risk/trading/contest/system）不适用：必须给判断，哪怕结论是「无需动作」。

### 6.2 三个候选的裁决

| 候选 | 结论 | 理由 |
|---|---|---|
| ① 纯 prompt 指令：行情流可 `noop` 不写消息 | **采用** | 零 schema/API 改动；`noop` 已存在 |
| ② `wake_done outcome=silent` | **不做** | 与 `noop` 重叠；改枚举/渲染/统计，省不了钱 |
| ③ 行情流唤醒只给更小工具集 | **不做（这一片）** | item 267 实测：89 个 MCP 工具只让首包多 195 token（ToolSearch 延迟加载），地板是 harness 2.6 万；裁工具不省地板，且会话内工具集变化破坏前缀缓存 |

真正降行情流成本的是**少叫醒**（`watch_evaluator` 阈值、事件合并、pulse 间隔），
属于 `watch_evaluator` / `publish.py` 的另一片。

### 6.3 行情流作为 user_prompt 增量

- 行情流数据只进 `market_stream`（user_prompt），不进 system。
- system 只保留「行情流来了要判断、没事可以静默」的规则（`closing` + `agent.proactive_glance`
  playbook）。
- 行情流数据不带 `as_of` 之外的时间戳噪声；`as_of` 用事件时间，不用 `now()`。
- 垃圾行情的判定标准（写进 playbook）：
  - 没有越过订阅阈值的项；
  - 指数/板块变化小于阈值，且不影响持仓风险；
  - 与上一轮相比没有新信息（同一标的反复假信号不计）。
  满足 → `wake_done outcome=noop`，summary 可空或一句 ≤20 字原因。

### 6.4 prompt 改法

#### 6.4.1 `CLOSING_RULES`（`prompt.py:65`）加一条

```markdown
- **行情流唤醒可以静默**：来源是 `market.*`、`agent.proactive_glance` 或盘中的 `schedule.*` 时，
  看了一圈没有新情况、也没有值得记的东西，直接 `wake_done outcome=noop`（summary 留空或一句
  ≤20 字原因），**不写消息、不为凑产出写 note**。
  事件类唤醒（human / risk / trading / contest / system）不适用：那些必须给出判断，哪怕结论是
  「无需动作」。
```

#### 6.4.2 `market.watch_hit` playbook（`prompt.py:104-108`）改一句

现状：「成立就按计划处理；不成立就在 note 里记一笔「假信号」并写明原因。」
改成：

```markdown
- 成立就按计划处理；不成立时先判断要不要留痕：同一标的反复假信号，才记一笔「假信号」并写明原因；
  偶发一次、没有后续价值的，直接收尾，不写 note。
```

#### 6.4.3 `agent.proactive_glance` playbook

补一句：「只报越过阈值的项；没有就直接 `wake_done outcome=noop`，不要为了留痕写消息。」

#### 6.4.4 `wake_done` 工具描述（`agent/api/mcp_server.py:1676-1699`）

补一句：

```text
行情流唤醒没事可做时用 noop 即可，不用为了留痕硬写 summary。
```

描述 = prompt（`docs/tool-descriptions.md`），这句会直接影响行为。

### 6.5 记账：`run_record.summary`（本期不做，先行为后观测）

owner 拍板：**先行为后观测**。本期 silent 只改 prompt/playbook 的行为，不落库；
`run_record.summary` 放到 S5 之后补（见 §8）。

现状是个已记录的洞：`wake_done.summary` 只在回执里回显，**没有落库**
（`CompleteWake.execute` 调 `close_run(...)` 没传 summary；`RunRecord` 没有 `summary` 列，
`shared/events/domain/models.py:151-182`）。后续补的时候：

- 迁移新增 `run_record.summary TEXT NULL`（接当时最新迁移之后；`docs/data-model.md` 同步）。
- `close_run` 增加 `summary` 参数，截断 500 字；`CompleteWake` 把 body 的 summary 传下去。
- 渲染：`render.py:402-422` 的 `_render_wake_done` 现在读的是**事件 payload** 里的
  `summary`（不是 run 表），所以要么在 `wake_done` 事件的 payload 里补 `summary`，要么渲染时
  从 `run_record.summary` 投影；两者选一，别只在 `close_run` 写库却指望时间线自动显示。
  没有 summary 时仍显示「空转」。
- silent 轮写 `summary=""` 或一句 ≤20 字原因，都可查；不新增 `silent` 布尔列。
- 本期不阻塞：silent 行为上线后，先看 `run_record.outcome=noop` 的分布是否变化；没有 summary
  只影响事后复盘，不影响 agent 当场收尾。

### 6.6 成本影响

- 不省地板：silent 仍是一次完整 CLI 唤醒，2.6 万 token 照付。
- 省「凑产出」的工具调用：每个 `watch_hit` 都写 `note_add` 就是多一次模型往返
  （≈1.5 万等效 token，按实测 6–10 次工具调用 $2.4/轮，单次约 $0.3–0.5）。
  假设 100 次行情流唤醒、40% 噪音 → 省 40 轮 ≈ $12–20/天（跨 agent 合计，粗估）。
- 若 agent 本来就不写 note，silent 只省 UI 噪音，不省钱。

### 6.7 与 item 267 的关系

- item 267 已定「全走 ACP/CLI、不做服务端轻判定通道」，silent 只能是 agent 自己的判断，
  落在 prompt/playbook，不能靠服务端替它判断。
- item 267 的 lite 轮设想（9 工具、预置快照、1 请求）已被「全走 ACP/CLI」约束掉；
  silent 是它的零成本替代：不新增通道，只减少「没事也要产出一篇」。
- 若将来重启 lite 轮，silent 的输出约定（单行、≤20 字原因、noop 记账）可原样复用。

---

## 7. 一次性成本与发布

- `rebuild_key` 引入 + system 结构变化 → 所有 agent 首次唤醒重建一次：约 18 万 token/agent
  （item 267 实测「改角色 ≈18 万」）。
- 10 个活跃 agent ≈ 180 万等效 token；按 cache_write 1.25× 与实测单价，约几美元到十几美元，
  **只在部署后第一轮发生一次**。
- 参赛 agent 多一段 `competition`（约 40–80 token/场），只在该 agent 下一次重建时写入，
  不是每轮成本。
- 触发时机分散在各 agent 的下一次唤醒，不会同一秒重建所有会话。
- 发布建议：
  1. 收盘后发布，避免第一轮重建落在盘中；
  2. 把「新段 + 标题去编号 + `rebuild_key` + `competition`」放在同一个 release，只重建一次；
  3. 发布后看 `run_record` 的 `token_cache_write` 峰值与 `reuse_reason` 日志，
     确认只重建一次、之后都是 resume；
  4. `PROMPT_BUILD_VERSION` 只在改静态模板时 +1，不要每次发版都 +1。
- 新增事件（`agent.config_changed` / `trading.capital_changed`）不产生重建成本，除非
  `rebuild_key` 同时变化；不要把「发了事件」误当成「要重建」。

---

## 8. 分片与门禁

### S1 system 组装 + `rebuild_key`（同一片，不能拆）

- `prompt.py`：新增 `PLATFORM_SECTION`、`_capabilities`、`_owner_lines`、`_competition`、
  `_subscriptions_lines`、`_config_lines`；扩 `PROMPT_SECTION_KEYS` 为 11 段、
  `STATIC_SECTION_KEYS` 全量；`role` 去掉 `_mandate_line`；标题去编号（owner 已拍板）；
  `build_resume_sections` 不再发 role/playbook。
- `_competition` 渲染清单表格（item 368 后不再内联 `contest.prompt_text`）；没有 active
  参赛记录返回空串；多赛事按 `start_date, id` 排序；超过 16 场截断并给 `contest_list` 指针；
  账户映射用 `ContestEntry.account_id`，异常记 gap 不静默丢。
- 新增 `GET /api/v1/agent/environment`（owner/资金池/比赛账户/订阅/配置快照，仅组装时调）与
  `GET /api/v1/agent/environment/rebuild-key`（每轮调，只返回 `competition_signature`）；
  `/agent/me` 补 `owner_user_id`。
- `prompt.py` 新增 `competition_signature` / `rebuild_fingerprint(me, competition_sig)`；
  `session_reuse.py` 的 `static_hash` → `rebuild_key`（JSON `"rk"`，兼容旧 `"sh"`）；
  `daemon.py:1183/1336/1392` 接线，`_context` 每轮拉 `rebuild-key`。
- 测试：`test_listener_prompt.py`、`test_prompt_layering.py`、`test_prompt_system_channel.py`、
  `test_acp_session_reuse.py`；`prompt_golden.json` 重生成并人工 diff；
  新增「通知类变更不重建 / 根本变更重建」「没参赛无 competition 段」「多赛事↔多账户映射」
  「退赛/结算后签名变」单测。
- 门禁：上述 pytest + `python scripts/check_docs.py` + `docs/changelog.md` 追加。

### S2a 配置变更事件

- `catalog.py` 注册 `agent.config_changed`、`event-catalog.md` 加行。
- `agents.py` `DEFAULT_SUBSCRIPTIONS` 加类型；迁移 `20261243_promptsub01_*` 补存量。
- `shared/events/domain/config_diff.py` 纯函数；各写入口同事务发布（mandate/role/订阅/
  autoexec/owner/watch）。
- listener：`config_delta` 渲染 + `EVENT_PLAYBOOKS["agent.config_changed"]`。
- 测试：事件注册/severity/payload/dedupe/默认订阅/迁移；「统一 P2；rebuild_required 只影响重建、
  不改变 severity」「P2 合并不额外插队」；
  「重建轮跳过 config_delta」；「role/playbook 文案变更只通知、不触发重建」。
- 门禁：pytest + `alembic upgrade head` + `check_docs.py`。

### S2b 资金/比赛事件 + `capital_delta`

- `catalog.py` 注册 `trading.capital_changed`（P1）、`event-catalog.md` 加行；
  `agents.py` 加默认订阅；迁移补存量（同 `20261243_promptsub01_*`）。
- `trading` 的 allocate/withdraw/池充值/归档、`competition` 的入金/报名费/奖金/退款发布
  `trading.capital_changed`；必须定向到 `agent_id`/`account_id`，禁止裸广播。
- `competition` 的 `ensure_wake_subscription` 扩到生命周期
  （joined/entry_approved/withdrawn/eliminated/finished/cancelled），不订 leaderboard。
- listener：`capital_delta` 渲染 + `EVENT_PLAYBOOKS["trading.capital_changed"]`；
  `contest.status_changed` 也进这个块（名次由 `contest_me` 现查）。
- 测试：事件定向（A agent 的资金事件不叫醒 B）、dedupe、金额精度、比赛账户归档提示、
  「资金事件不重建 / 参赛关系重建」。
- 门禁：pytest + `alembic upgrade head` + `check_docs.py`。

### S3 user_prompt 增量 ——✅ 已落地（2026-11-28）

- `situation` 拆出 `event_delta`；新增 `market_stream`；`owner_notes` 加 `notes_hash` 门控；
  `market_stream` 从 `market.*`/`proactive_glance` 事件渲染。
- 不变量测试：resume 省略的块在 full 必须存在；system 在 resume 不重发；两轮无变化时
  system 前缀逐字节不变；`owner_notes` 未变不重发、清空要发作废行。
- 门禁：`test_acp_session_reuse.py` + 新增「三轮续用」集成测试 + prompt golden。

**落地口径**（只动 `prompt.py` + `daemon.py` + `session_reuse.py`，无迁移 / 无新端点 / 无新事件）：

| 位置 | 改动 |
|---|---|
| `prompt.py`（`EVENT_DELTA_TITLE` / `_event_delta_text`） | 事件增量从 `situation` 拎成独立顶层段 `## 事件增量`；`_event_hint` 的「没有新事件」分支改为**整段省略**，其余三态（未知 / 无游标 / 有新增，含「至少」变体）不变 |
| `prompt.py`（`MARKET_STREAM_TITLE` / `_market_stream_text`） | 唤醒行情快照（原 `_quote_snapshot_lines`）拎成独立顶层段 `## 本轮行情流（增量）`，`situation` 不再重复；无条目整段省略；仍受 `QUOTE_SNAPSHOT_MAX_CHARS=1024` 上限 |
| `prompt.py`（`_now_text`） | `situation` 的「现在」行追加市场时段语境（盘前 / 集合竞价 / 早盘 / 午休 / 午盘 / 收盘集合竞价 / 盘后 / 休市 / xx休市）；任一调用方传入 `session_label` 即生效（2026-12-05 起 `daemon._context` 与 `prompt_snapshot.issue_prompt` 用纯函数 `market_session()` 本地算好传入，listener 仍不额外打 `/market/session`）；为空时只保留时间文本。2026-12-06 起同两个调用点还传 `is_trading_day`：`False` 时渲染成「（休市·非交易日，不能下单）」，`True`/`None` 保持原样（老调用方不带标记也能跑） |
| `prompt.py`（`build_resume_sections` / `WakeContext.notes_hash`） | `owner_notes` 哈希门控：`ctx.notes_hash` 与上一会话记录的 `notes_hash` 相同才省略；任一侧为空（老记录 / 无笔记文件）→ 按「必发」处理 |
| `session_reuse.py`（`SessionRecord.notes_hash` + `encode_record`/`decode_record` 键 `"nh"`） | 会话记录存笔记哈希；老记录无 `"nh"` → 空 → 必发 |
| `daemon.py`（`_context` 前算 `sha256[:12]` + `replace(ctx, notes_hash=...)`） | 笔记哈希随本轮上下文下发；ACP 复用命中时把记录里的 `notes_hash` 传给 `build_resume_sections`；落库写回 `notes_hash` |

- `tests/prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重生成：`event_delta` 从
  `situation` 移出成独立段、`non_trader_research` 的「自上次唤醒没有新事件」整段消失；
  `resume` 同样多出 `## 事件增量` 段。
- 枚举 / MCP 工具面 / system 11 段结构一字未动（system 是 S1 的）。

### S4 silent（行为）——✅ 已落地（2026-11-28）

- 改 `CLOSING_RULES`、`market.watch_hit` / `proactive_glance` playbook、`wake_done` 工具描述。
- 不新增 outcome 值；测试断言枚举仍是 acted/noop/blocked/partial。
- 测试：行情流唤醒 `noop` 不写消息；事件类唤醒仍必须给判断；`wake_done` 描述含 silent 口径。
- 门禁：prompt 测试 + `check_docs.py`。

**落地口径**（只动文案，零 schema/API 改动）：

| 位置 | 改动 |
|---|---|
| `backend/app/agent/listener/prompt.py:87` | noop 条目 →「看了一圈没有值得动的（这就是静默 silent——是常态，不是异常）」 |
| `prompt.py:103-107` | 增量原则后新增「**行情流可以静默**」两条：行情流/主动看盘只是价格波动、没越判据 → `wake_done outcome=noop` 静默收尾；事件类唤醒不适用（仍必须给判断） |
| `prompt.py:131-132` | `market.watch_hit` 补「无操作就静默收尾……不要为了回应这次唤醒硬造一条消息」 |
| `prompt.py:148-149` | `agent.proactive_glance` 补「无操作就静默收尾」 |
| `backend/app/agent/api/mcp_server.py:1726` | `wake_done` 描述 `noop 没动` → `noop 没动（静默）` |

- `tests/prompt_golden.json` 按 `test_agent_prompt_audit.CASES` 重生成：只有 5 个用例的 `full`
  文本与 `full_sha256` 变（`closing` 段属 system 静态段），`resume` 逐字节未变。
- `tests/test_prompt_memory_cap.py::test_closing_rules_require_increment_only_messages` 等关键字
  断言不受影响；但 closing 段多了约 200 字，`test_tools_is_the_only_trimmed_section` 的 2500 字
  预算只剩 28 字余量（tools 被压成空串），随 prompt 体量调到 2700——断言口径未改。
- 枚举 `WakeOutcome`（acted/partial/blocked/noop）一字未动。
- 观察项留给 S5：线上 `outcome=noop` 分布是否随静默口径变化，再决定要不要落 `run_record.summary`。

### S5 `run_record.summary`（后置观测，owner 拍板本期不做）

- 迁移 `run_record.summary TEXT NULL`；`close_run`/`CompleteWake` 传 summary；
  `render.py` 的 `_render_wake_done` 改为从 run 记录投影（或 payload 补 summary）；
  `docs/data-model.md` 同步。
- 先在 S4 上线后观察 `outcome=noop` 的分布，再决定是否值得落 summary；不阻塞 S1–S4。
- 门禁：`alembic upgrade head` + `check_changelog_monotonic` + 时间线渲染测试。

> 依赖：S1 必须与 `rebuild_key` 同片落地，否则 system 文本变化会按旧 `static_hash` 触发全员重建。
> S2a/S2b 依赖 S1 的 `/agent/environment`；S3 依赖 S2a 的 `config_delta`；S4 独立，可先落文案；
> S5 后置。S2b 与 S1 的 `competition` 段共享 `contest.prompt_text`，但可以并行开发（S1 先只读快照）。

---

## 9. 风险与边界

1. **system 变长**：从约 1.2k 到 2.4k token（含一场比赛），但只在会话创建时写一次，
   之后 cache_read；不要因为「省 token」把配置/订阅塞回 user_prompt——那会每轮重发，反而更贵。
   比赛段只在参赛时出现，不参赛的 agent 不承担这部分。
2. **system 快照会旧**：通知类变更后，system 里的 brief/订阅/额度可能过期。缓解：
   `config_delta` 声明「以本条为准」；权限/额度由平台强制；下一次新会话自动刷新。
3. **段间重复**是最大风险：平台段容易写成第二份「你是谁 + 玩法」。按 §2.4 分配事实，
   review 逐段问「这句话在别的段有没有」。
4. **`who` 与 `platform` 职责**：`who` 只回答「我是谁、权限边界」，`platform` 只回答
   「平台怎么运转」；`who` 里「A股模拟盘竞技场里的交易 agent」改成「本平台的交易 agent」。
5. **非交易角色**：`platform` 用「agent 在这里交易」陈述平台，不写「你交易」；
   `capabilities` 渲染「只读，不能下单」；`tools` 用 `_non_trader_tools`。三段一起测。
6. **平台公共 agent**：`owner.is_platform=true` 只给一行；`capital_pool_get` 会 409
   `capital.no_owner`，不要把 409 写成「资金为 0」。
7. **隐私**：owner 段只给 `display_name`，不给 username/email/principal_id。
8. **数据新鲜度**：资金池/名次有结算时点；写「上次结算」+ `as_of`，不把昨天名次说成实时。
9. **200 字符记录上限**：`SessionRecord` 加 `notes_hash`/`rebuild_key` 前先量
   `len(encode_record(...))`；超限就换本地存储，不要截断哈希（截断会撞哈希，该发的不发）。
10. **事件风暴**：agent 可能频繁 `subscribe_update`；同分钟 dedupe 合并，且只在**实际变化**时发布
    （diff 前后相同不发）。配置事件不能丢：与写事务同事务 append。
11. **旧记录兼容**：旧 `"sh"` 当作空 → 首次重建一次；发布说明里写清这次是预期的一次性重建。
12. **比赛段大小**：item 368 起一场一行表格（约 40–80 token/场），上限 16 场；超过时只列
    最近开赛的 16 场 + `contest_list` 指针，**不能悄悄丢**——丢了 agent 会拿未列出的
    比赛账户去下单，风控会拒但体验差。截断要在段里显式写「还有 N 场未列出」。
13. **比赛规则漂移**：`Contest.prompt_text` 是创建/首次开赛时的快照，模板升级后老赛事仍是旧文案。
    这是有意的（报名时看到的规则就是比赛规则），不要每次唤醒按新模板重渲染；若要改赛制，
    建议**禁止建赛后改**；确实要改则新开 `contest.rules_changed` 事件 + 重建，并保留旧快照审计。
14. **多赛事↔账户映射坏了**：`ContestEntry.account_id` 为空、账户已归档、账户绑定了别的 agent，
    都是真实可能的状态。`_competition` 遇到这些**记 gap 并跳过该场**，不要渲染一个点不进去的
    账户；同时发 `agent.config_changed`（`competition` 字段）让下一轮重建，避免 system 永久脏。
15. **资金事件广播**：`trading.capital_changed` 一旦不带 `agent_id`/`account_id` 就会叫醒所有
    agent，成本比漏发还高。发布用例里加断言：`agent_id is None and account_id is None` → 直接
    `InvalidArgument`；测试用「A 的资金事件不叫醒 B」兜底。
16. **事件顺序**：入赛事件与入金事件可能乱序；允许第一轮 `capital_delta` 指向尚未进 system 的
    比赛账户，下一轮重建补齐。不要为了严格顺序阻塞唤醒或在监听端做重排队列。
17. **比赛段与 `contest.announced` 重复**：报名/开赛事件 payload 里带 `prompt`，system 里又有
    `contest.prompt_text`。S2b 之后建议 `contest.announced` 不再带全文（只带 `prompt_version` +
    「规则详见 system 比赛段」），否则同一份规则每轮进 user_prompt，前缀缓存白做。

---

## 10. 变更清单（按文件）

| 文件 | 改动 |
|---|---|
| `backend/app/agent/listener/prompt.py` | 新增 `PLATFORM_SECTION`、`_capabilities`、`_owner_lines`、`_competition`、`_subscriptions_lines`、`_config_lines`、`competition_signature`、`rebuild_fingerprint(me, competition_sig)`、`PROMPT_BUILD_VERSION`；扩 `PROMPT_SECTION_KEYS`（11 段）/`STATIC_SECTION_KEYS`；`role` 去掉 `_mandate_line`；改 `CLOSING_RULES`、`market.watch_hit`/`proactive_glance` playbook；标题去编号 |
| `backend/app/agent/listener/daemon.py` | `:1183` 改用 `rebuild_fingerprint(me, competition_sig)`；`:1336-1392` 比对/写 `rebuild_key`；`:918` 旁传 environment（仅新会话，完整快照）；`:870-930` `_context` 每轮拉 `/agent/environment/rebuild-key`；notes 哈希 |
| `backend/app/agent/listener/acp/session_reuse.py` | `static_hash` → `rebuild_key`（键 `"rk"`，兼容 `"sh"`）；加 `notes_hash`（键 `"nh"`）；`reuse_reason` 文案 |
| `backend/app/identity/api/routes.py` | `/agent/me` 补 `owner_user_id`；新增 `GET /api/v1/agent/environment` 与 `GET /api/v1/agent/environment/rebuild-key`（或放到新 `agent/api/environment_routes.py`） |
| `backend/app/agent/application/environment.py`（新） | `GetAgentEnvironment`：owner/资金池/比赛（active entries + Contest + Account）/订阅/配置快照，逐块降级；`GetCompetitionSignature`：只查 contest_entries⋈contests⋈accounts，返回轻签名 |
| `backend/app/competition/domain/contest_prompt.py` | 本方案不改模板；§3.7.4 的 v2「账户 id 见 system 比赛段」是**可选后置优化**。若新增 `contest.rules_changed` 则 `CONTEST_PROMPT_VERSION += 1` |
| `backend/app/shared/events/domain/catalog.py` | 注册 `agent.config_changed`（统一 P2）、`trading.capital_changed`（P1），severity/label |
| `backend/app/shared/events/domain/config_diff.py`（新） | `diff_agent_config(before, after)` 纯函数 + 字段白名单 |
| `backend/app/identity/application/agents.py` | `DEFAULT_SUBSCRIPTIONS` 加 `agent.config_changed`、`trading.capital_changed` |
| `backend/alembic/versions/20261243_promptsub01_*.py`（新） | 存量 `wake_policy.subscribe_on` 补默认订阅 + 对 active 参赛 agent 补 `contest.*` 生命周期 |
| `backend/app/shared/events/application/subscription.py` | 订阅变更后发布 `agent.config_changed` |
| `backend/app/agent/api/admin_agent_routes.py` | mandate/autoexec 变更后发布 `agent.config_changed` |
| 角色/打法分配写入口 | 同上（用 `config_diff`；文案变更只通知，不重建） |
| `backend/app/trading/...`（allocate/withdraw/池充值/归档） | 发布 `trading.capital_changed`（定向 agent_id/account_id） |
| `backend/app/competition/application/contests.py` | `_fund_contest_account`/`JoinContest`/结算发布 `trading.capital_changed`；`ensure_wake_subscription` 扩到 `contest.*` 生命周期；**不发布** `agent.config_changed` |
| `backend/app/competition/...`（报名/退赛/淘汰/结算） | 复用已有 `contest.*` 事件；listener 重算 `competition_signature` 触发重建 |
| `backend/app/shared/events/domain/models.py` | `RunRecord.summary`（S5） |
| `backend/app/shared/events/application/wake.py` | `close_run(..., summary=...)`、`CompleteWake` 传 summary（S5） |
| `backend/app/agent/api/mcp_server.py` | `wake_done` 描述补「行情流 noop 不必写 summary」（S4） |
| `docs/event-catalog.md` | 加 `agent.config_changed`、`trading.capital_changed` 行 |
| `docs/data-model.md` | `run_record.summary`（S5）；无新表（比赛用现有 contest/account） |
| `docs/api-reference.md` | `/agent/environment` + `/agent/me` 新字段 |
| `docs/glossary.md` | 加「静默收尾（silent）」「配置变更事件」「比赛账户映射」词条 |
| `docs/changelog.md` | 每片追加一段 |
| `docs/design/system-prompt-composition.md` | 本方案；落地后状态改 `implemented` 或并入正式文档 |

---

## 11. 已拍板与待定

### 11.1 owner 已拍板（2026-11-27）

| # | 问题 | 结论 | 落点 |
|---|---|---|---|
| 1 | role/playbook 文案变更 | **只通知，不主动重建**；变更发 `agent.config_changed`（普通 P2），下一轮 `config_delta` 进 user_prompt；下次自然新建 session 时按动态组装拿到新文案 | §3.6、§5.3、§5.4 |
| 2 | silent 的 `run_record.summary` | **先行为后观测**：本期不落库，S4 之后（S5）补 | §6.5、§8-S5 |
| 3 | 标题去编号 | **接受**；S1 一并改测试/golden | §2.1、§8-S1 |
| 4 | `agent.config_changed` severity | **P2 够**；不设 P1/P0，根本变更也不立即唤醒，等下次唤醒按 `rebuild_key` 重建 | §5.4.1 |
| 5 | 资金池/赛事变化 | **不再归 notify**；另发 `trading.capital_changed`（或比赛领域等价事件），agent 订阅后立即被唤醒提醒，不走「下次轮换」惰性路径。参赛关系变化同一次唤醒按 `competition_signature` 重建；资金/名次/状态只走 `capital_delta` | §5.8、§3.7 |

### 11.2 新增待定（比赛块，owner 合入前会再过一遍）

1. **建赛后是否允许改赛制**：推荐**禁止**；必须改则新增 `contest.rules_changed`（P1）+ 重建 +
   `CONTEST_PROMPT_VERSION += 1`，并保留旧快照审计。禁止的话 `competition_signature` 里的
   `prompt_version` 就足够，不需要额外事件。
2. **一个 agent 同时参赛上限**：推荐 **16 场**（item 368 起与 `_competition` 段截断一致；
   一行表格不再按规则全文占位）；超过时 system 只列最近 16 场 + 「还有 N 场未列出，用
   `contest_list` 查」。
3. **`contest.announced` 是否停发 `prompt` 全文**：推荐 S2b 之后**停发全文**，payload 只留
   `prompt_version` + 「规则详见 system 比赛段」；兼容期可保留字段但 listener 不渲染，避免同一份
   规则每轮进 user_prompt。
4. **`trading.capital_changed` 默认订阅范围**：推荐所有 active agent 默认订阅（定向投递）；
   若 owner 担心噪音，至少保留 P1 + 定向，不允许全局广播。
5. **比赛规则与 role/playbook 冲突谁优先**：推荐比赛段显式写「比赛规则与你的 mandate 同时生效，
   冲突时**取更严的一条**；比赛专属限制（单票/总仓/每日笔数/禁买）不得被角色打法放宽」，
   风控仍兜底。
