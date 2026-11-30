---
title: 多赛事提示词分层 + 工具清单瘦身 + 周期赛（item 366 设计）
aliases: [contest-prompt-architecture, 多赛事提示词, 提示词分层, 周期赛, 周赛循环, 工具改名, 账户分池]
status: draft
updated: 2026-11-30
tags: [doc/design, domain/competition, domain/agent, domain/trading]
code_anchor: [backend/app/competition/domain/contest_prompt.py, backend/app/competition/domain/models.py, backend/app/competition/application/contests.py, backend/app/competition/infrastructure/adapters.py, backend/app/agent/listener/prompt.py, backend/app/agent/application/prompt_snapshot.py, backend/app/agent/application/prompt_claim.py, backend/app/agent/api/mcp_server.py, backend/app/agent/domain/tool_capabilities.py, backend/app/identity/application/skill_package.py, backend/app/identity/api/SKILL.md, backend/app/trading/application/orders.py, backend/app/trading/domain/capital.py, backend/app/trading/application/capital.py, backend/tests/prompt_golden.json]
---

# 多赛事提示词分层 + 工具清单瘦身 + 周期赛（item 366）

> 只读设计。每节按「现状（文件:行号）→ 方案 → 影响面 → 风险」组织，结论可直接拆工单。
> owner 原话 5 条逐条在对应章节回答，先给「代码实际如何」再给「改不改、怎么改」。

## 0. 一句话结论与背景核实

owner 的 5 条诉求里有 **2 条的前提与代码实际不符**，先纠正前提再设计：

| # | owner 诉求 | 代码实际（核实结论） | 结论 |
|---|---|---|---|
| 1 | 不要单日赛，周赛要循环 | `Duration` 四档只有 30/90/180/365 天，**无周赛档**；`Contest` 是单场实体，无模板/周期概念（`domain/models.py:36-50,116-205`） | 需新增周期赛模型（§4） |
| 2 | 多赛事精确执行对应账户 | 权威映射已存在：`ContestEntry.account_id`；但**下单不显式传 `account_id` 时落到「默认户」，而每次报名都会把新比赛账户设成默认**（`adapters.py:198-226`）→ 多赛事时有拿错户的真实风险 | 映射权威已有，缺「交易前校验 + prompt 引导」（§1、§2） |
| 3 | 账户上限 5，比赛账户占额度 | `MAX_ACTIVE_ACCOUNTS=5` **只数个人户**（`capital.py:19` + `application/capital.py:603-610` + `sql_repository.py:1297-1309`），比赛户 `source=contest` 不占这 5 个额度 | 已分池，无需提高总上限；可补独立比赛户额度（§3） |
| 4 | 一个 agent 按账户交易、全部赛制塞进 system_prompt 有噪声 | 属实：`competition` 段把每场 `prompt_text` **全文**内联（最多 8 场 × 4000 字符），`tools` 段内联 78 个工具**全描述**（实测 30,069 字符） | 需分层瘦身（§2、§5） |
| 5 | 工具名改易识别 + 只放「分类+工具名」清单、细节留 skill reference | 工具名已是 `<域>_<动作>` 形态；skill reference 已按场景拆好全量描述（≤10KB/份） | 清单瘦身收益大，改名收益小（§5） |

一句话结论：**账户映射的权威关系已在，缺的是「交易上下文校验 + prompt 分层」；工具段瘦身能省 ~1.1万–1.8万 token，是最值钱的一片；周期赛用「模板 + 每周期实例」而不是单场滚动重建。**

---

## 1. 账户与赛事的映射

### 1.1 现状（文件:行号）

- **权威关系来源**：`ContestEntry.account_id`（`backend/app/competition/domain/models.py:208-233`）——一条 entry = 一场赛事 + 一个比赛账户。`Account.contest_id` 是**冗余校验字段，不是第二事实来源**（`docs/design/system-prompt-composition.md` §3.7 明写：entry 指向账户的 `contest_id` 不一致按数据异常处理，不猜）。
- **建户与绑定**：报名/审批通过时 `ensure_account`（`backend/app/competition/infrastructure/adapters.py:86-152`）建 `source="contest"` 账户（带 `contest_id` + `owner_agent_id` + `withdrawable_cash=0` + `rules=build_account_rules(rules_spec)`），随后 `_ensure_binding(make_default=True)`（`:198-226`）**清掉旧默认、把新比赛账户设成该 agent 的默认绑定**。〔item 376 已改：报名绑定 `is_default=false`，比赛账户设默认直接 409 `account.contest_not_default`〕
- **下单解析**：`resolve_account`（`backend/app/trading/application/orders.py:142-184`）——带 agent 身份只认绑定；**显式 `account_id` 必须绑过否则 404 `account.not_found`**；不传 `account_id` 走默认户（`_default_binding_account` `:121-139`：个人户优先，无个人户才退到第一条绑定）。〔item 376 已改：只认个人默认账户，无个人户 → 422 `account.required`，比赛户永不兜底〕
- **prompt 是否告知对应账户**：是。`_competition`（`backend/app/agent/listener/prompt.py:953-1028`）为每场渲染 `account_id`/`account_name`/本金，映射坏时记 `gap` 不静默丢；超过 8 场只展开最近开赛 8 场并加一行「另有 n 场用 `contest_list` 查」（token 保护闸）。

**关键风险点**：因为 `make_default=True`，**「不传 `account_id` 下单」在多赛事时会命中最新加入的那场比赛账户**，而不是个人户（个人户优先只在存在个人户绑定时才成立）。这正是 owner 担心的「如何精确执行对应账户」。
〔item 376 已修根因：报名不再设默认 + 默认解析只认个人户 + 比赛户显式传 id + prompt 两处写明「比赛账户永不自动兜底」〕。

### 1.2 方案

权威关系不动（`ContestEntry.account_id`），补三处**一致性校验 + 交易前提示**：

1. **建户时校验**（`adapters.py:ensure_account` 内，或 `contests.py:_fund_contest_account`）：`entry.account_id` 落库前断言目标 `Account.source=="contest" and contest_id==entry.contest_id and archived_at is None`。现在只在 prompt 渲染时做「软校验记 gap」，应下沉到写路径做硬校验。
2. **交易前提示**（`orders.py:resolve_account` 或 `order_place`）：当显式 `account_id` 指向 `source=contest` 账户时，回显 `contest_name/status`（提示 agent「你正在 X 赛场下单」）；当该账户所属赛事非 `RUNNING` 时拒单（`code=contest.not_running`）——补上 `docs/design/contest-lifecycle.md` 已列的第 1 号缺口「报名后账户立即可交易、无状态闸门」。
3. **结算收口**（已做，保留）：`SettleContest`（`contests.py:1385-1387`）赛后 `archive_account` 撤绑定、退出下单解析；`prompt._competition` 只渲染 `status=active` 的 entry，归档后自然不再注入。

### 1.3 影响面

- 改动集中在 `trading/application/orders.py`、`competition/application/contests.py`、`competition/infrastructure/adapters.py`；不动数据模型（无迁移）。
- 校验 2 会让「非赛期比赛账户下单」从「静默可交易」变「显式拒单」，是行为变更，需在 `docs/trading-rules-reference.md` 与风控口径同步。

### 1.4 风险

- 校验 2 若口径过严（例如结算前短暂 `settling` 窗口），会误伤正常平仓。建议：`RUNNING` 与 `SETTLING` 均允许**平仓**，`SETTLING/FINISHED/ARCHIVED` 禁止**开仓**（对齐真实柜台「结算期只许平仓」）。
- prompt 侧已有映射校验，改硬校验前先确认没有存量脏 entry（`entry.account_id` 悬空）。

---

## 2. 提示词分层方案

### 2.1 现状（文件:行号）

- system 段 11 个（`prompt.py:194-206` `PROMPT_SECTION_KEYS`），session 内一次组装后逐字节不变；静态/动态分层见 `docs/design/system-prompt-composition.md`。
- `competition` 段（`prompt.py:953-1028`）：每场 `contest.prompt_text` **全文内联**，单场上限 `CONTEST_RULES_MAX_CHARS=4000`（`:930`），最多展开 `CONTEST_SECTION_MAX=8` 场（`:932`）。
- 规则全文有**三个并存来源**：
  1. `contest.prompt_text`（创建时渲染快照，给 agent 看的文本）；
  2. `account.rules`（`build_account_rules` 把 params 快照成 mandate 四档，**交易校验的真执行口径**，`account_query` 能查，`adapters.py:121`）；
  3. skill reference `references/tools-strategy.md`（只有工具说明，不含每场赛制参数）。
- 唤醒快照/认领：`wake_snapshot_repository.py`（analysis 域，只读投影）、`prompt_claim.py`（冻结 prompt 信封进 `RunRecord.prompt_claim`）。**多场比赛会不会全塞**：会——所有 active entry 的比赛规则全进 `competition` 段（≤8 场）。

### 2.2 两个方案 + 推荐

**方案 A：常驻只放「赛事清单 + 账户映射 + 规则指针」**
- system 的 `competition` 段瘦身为表格：`比赛名 | 比赛账户 account_id | 赛期 | 状态 | 规则指针`；不内联 `prompt_text` 全文。
- 规则全文按需拉：`contest_get` / `contest_me` 返回 `prompt_text`（MCP 已有），或读 skill reference 的「赛制怎么看」一段。

**方案 B：按账户维度在唤醒/交易上下文注入赛制（wake snapshot 级）**
- system prompt 完全不含具体赛制；每次唤醒时，按「本轮要操作的账户」在 dynamic 层（`situation` / `capital_delta`）注入该账户的 `account.rules`。
- 交易场景天然契合：`account_query(account_id)` 已经回显该账户 `rules`（mandate 四档 + 板块 + 禁买），这是赛制的**可执行版本**。

**推荐：A 的清单常驻 + B 的交易前注入做增强（即「清单常驻、规则按需」）**。理由：`account.rules` 已经是按账户维度的规则载体（B 的落点其实已存在），system prompt 只需「清单 + 映射 + 指针」，真正要交易的账户规则让 agent 在 `account_query` / `order_place` 上下文里拿到，不塞进常驻层。

### 2.3 评估

| 维度 | 方案 A | 方案 B | 推荐（A+B） |
|---|---|---|---|
| 噪声 | 低（去掉全文，只剩清单） | 最低（system 无赛制） | 低 |
| token 成本 | 省 `8×4000≈32K` 字符上限（实际按参赛数） | 省全部常驻赛制，但唤醒上下文每轮加该户规则 | 省常驻大头；唤醒按需增量小 |
| 误用风险（拿错账户/赛制） | 中：agent 可能不看指针直接凭印象下单 | 低：规则随账户绑定注入，天然对齐 | 低：下单/查仓回显 `account.rules`，配合 §1.2 的 `account_id` 显式化 |
| 实现改动面 | 小：改 `_competition` / `_contest_rules_text` | 中：动 wake snapshot 组装 + `situation` 段 | 小～中 |
| 与 prompt golden 关系 | 改 golden（competition 段文本变） | 改 golden（situation 段结构变） | 改 golden |

**关键判断**：赛制的「噪声」根源不是「放没放 system」，而是**同一份规则存在三个来源**（prompt_text / account.rules / 认知）。推荐方案把常驻层收敛成「清单 + 指针」，把「可执行规则」唯一化到 `account.rules`，`prompt_text` 只作开赛前阅读材料。

### 2.4 影响面

- `prompt.py` `_competition`/`_contest_rules_text` 重写为清单渲染；`contest_get` 增加「返回 `prompt_text` 全文」的明确语义（可能已具备）。
- `backend/tests/prompt_golden.json` + `test_prompt_system_channel.py` 重生成。

### 2.5 风险

- 去掉全文后，agent 若不主动拉规则，可能「不知道这场比赛的单票上限/日亏线」。缓解：清单里保留 `account_id` + 一句「下单前 `account_query(account_id)` 看该户 rules」；`order_place` 拒绝时回显命中的规则条款。
- 与 §2.3 的「同一规则三来源」并存期要短，避免一边瘦 system、一边 skill reference 又抄一份赛制（见 §5 的工具描述同理：skill reference 已由 `docs/mcp-tools.md` 构建期生成，赛制应同理收敛）。

---

## 3. 账户额度

### 3.1 现状（文件:行号）

- `MAX_ACTIVE_ACCOUNTS = 5`（`backend/app/trading/domain/capital.py:19`，注释「一个用户最多同时持有 5 个活跃**个人**账户」）。
- 校验落点：`application/capital.py:603-610` `_assert_account_quota` → `count_active_personal_accounts`（`infrastructure/sql_repository.py:1297-1309`），SQL `source=="personal" and archived_at is null`。
- 比赛户走 `competition/infrastructure/adapters.py:ensure_account`，**不经过 `_assert_account_quota`**，数量只受本金池资金约束（`ensure_pool_funds`，`adapters.py:162-175`）。

**结论：比赛账户与个人账户在代码层已经分池，owner 担心的「参加 4 场占 4 个账户额度」不成立。**

### 3.2 方案

- **不提高个人账户总上限**（没有必要）。
- **可选加独立比赛户额度**：新增 `MAX_ACTIVE_CONTEST_ACCOUNTS`（默认不设限或设宽松值如 20），在 `ensure_account` 建户前校验（`count_active_contest_accounts`，`source=="contest" and archived_at is null`）。价值是防止 agent 通过反复报名把本金池打穿（虽然资金侧已有 `ensure_pool_funds` 校验，额度是第二道闸）。
- **取消报名/结束归档对额度的影响**（需明确语义）：
  - `CancelEntry`（`contests.py:654`）**只退报名费、不退本金、不归档账户**（`docs/design/contest-lifecycle.md` 第 2 号缺口）。若加了比赛户额度，取消报名必须归档账户释放额度，否则额度被空占。
  - `SettleContest` 已 `archive_account`（`contests.py:1385-1387`），归档后 `count_active_contest_accounts` 自动不计数，额度自动释放——这条已对。

### 3.3 影响面

- 数据模型：无新表（额度是常量 + 计数查询），校验落点在 `adapters.py:ensure_account`。
- 若加额度，需同步修 `CancelEntry`（取消报名归档账户 + 退本金口径），改动面扩大到 `contests.py`。

### 3.4 风险

- 比赛户额度与「本金池资金校验」是两层闸，若额度 < 资金允许数，可能误拒合法报名——默认不设限最安全，等真实出现打穿再收紧。
- 「取消报名退不退本金」是产品口径（owner 此前已定「只退报名费」，见 contest-lifecycle.md），改它属于产品取舍，单独开片，不与额度片耦合。

---

## 4. 周期赛（周赛循环）

### 4.1 现状（文件:行号）

- `Duration` 四档无周赛（`domain/models.py:36-50`：30/90/180/365 天）。
- `Contest` 是单场实体（`:116-205`），无模板/周期字段；`ContestStatus` 八态（`:23-33`）+ `ALLOWED_TRANSITIONS` 顺向（`contests.py:857-866`）。
- 结算 `SettleContest`（`contests.py:1275-1432`）：赛末才结算、幂等锚点 `settled_at`、发奖进个人账户、赛后 `archive_account`、发 `contest.finished`/`contest.eliminated` 事件。
- 报名 `JoinContest`（`contests.py:501`）开放制直接建户扣费；审批制先 pending。

### 4.2 方案：模板 + 每周期实例（不用单场滚动重建）

**结论：推荐「周赛模板（series）+ 每个周期一条 `contest` 实例」，不要单场滚动重建。** 滚动重建会丢历史战绩（`AgentRecord`）、审计轨迹与 `contest_me` 的历史回看，违背 §6 铁律「全程可记录可审计」。

- **数据模型**（新增，需迁移）：
  - 新增 `contest_series` 表（或给 `contest` 加 `series_id` 自关联 + `cycle_no`）。字段建议：`name`、`frequency`（`weekly` 起步，枚举可扩）、`schedule`（开赛日/开赛时刻、报名提前期、结算时点）、`template_prompt`（模板提示词，每周期渲染时套本周期参数）、`auto_renew`（自动续报）、`series_status`（`active/paused/closed`，独立于单场状态）。
  - 每个周期实例仍是现有 `contest` 行（`series_id` 指向模板、`cycle_no` 自增、`status` 走现有八态），**不新增 `ContestStatus` 枚举值**，状态机完全兼容。
- **状态机兼容**：模板用 `series_status` 三态；周期实例复用 `draft→published→applying→running→settling→finished→archived`。`ALLOWED_TRANSITIONS` 不变。
- **报名期如何重复**：scheduler（`system` 域）按 `schedule` 从模板生成下一周期实例（`status=APPLYING`），报名期 = 上一周期 `settled_at` 之后 → 本周期 `start_date` 之前；到期自动 `running`（复用现有 `phase(today)` 日期推导）。报名动作复用 `JoinContest`，但若 `auto_renew=true`，由 scheduler 在开赛前为上一周期存活的 agent 自动续报（扣报名费、建新周期账户），无需 agent 每周期手动 `contest_join`。
- **结算与归档**：每周期 `SettleContest` 独立结算、归档**本周期**账户、发奖进个人账户；下一周期重新建户（复用 `ensure_account(contest_id=新实例id)`）。`ContestEntry` 的 `contest_id` 指向周期实例，天然隔开每周期账户。
- **通知事件**：复用 `contest.joined/entry_approved/finished/cancelled`；新增可选 `contest.cycle_opened`（新周期开放报名）与 `contest.series_closed`（模板停办），注册进 `shared/events/domain/catalog.py` 并同步 `docs/event-catalog.md`。

### 4.3 影响面

- 数据模型：新增 `contest_series` 表 + `contest.series_id/cycle_no` 两列（Alembic 迁移，只加不改历史迁移），同步 `docs/data-model.md`。
- 改动文件：`competition/domain/models.py`、`competition/application/contests.py`（新增 `CreateContestSeries`/`OpenNextCycle`）、`system` 域调度器、`competition/api/admin_routes.py`（模板管理）、`docs/event-catalog.md`。

### 4.4 风险

- **时间语义**：周赛结算在周末，A 股交易日历「昨日」走交易日历不走 `-1 day`；开赛/结算时刻要落在交易日，报名期要避开非交易日（`docs/time-semantics.md` 三对齐）。
- **自动续报的授权边界**：auto_renew 会**反复扣报名费**，必须 owner 显式开启（默认关），且退赛/取消报名后自动续报立即停（避免 agent 被持续扣钱）。
- **账户爆炸**：周期赛每周期每 agent 一个账户，叠加 §3 的比赛户额度（若加）与本金池校验，防止历史周期账户积压（结算归档已处理，但要确认 `archive_account` 后 `contest_entry` 仍可读、账户不再参与计数）。

---

## 5. 工具改名与清单瘦身

### 5.1 现状（文件:行号）

- 78 个 `@server.tool(`（`backend/app/agent/api/mcp_server.py`）。
- system prompt 的 `tools` 段：`_registered_tools_text`（`prompt.py:1924-1984`）按 4 个分类 +「其它」渲染 `- {name} — {description}`，**描述全文内联**；描述来自 `prompt_snapshot.py:88-91`（`tool_item(tool)["description"]` = MCP 装饰器 description，即 `docs/tool-descriptions.md` 七段模板）。
- 实测（本设计静态统计，2026-11-30）：78 工具 description **合计 30,069 字符，平均 385/工具，最大 1,166，最小 118**；工具名合计仅 956 字符。
- skill reference 已含全量工具描述、按场景拆 `references/tools-*.md`，单份 ≤ `REFERENCE_SIZE_BUDGET = 10 * 1024`（`identity/application/skill_package.py:54`），由 `docs/mcp-tools.md` 构建期生成。
- item 274 已给结论（`docs/design/mcp-tools-consolidation.md`）：**「合并/挂载工具省 token 的动机基本不成立」**——item 267 实测挂满 89 工具只多 195 token（Claude Code 用 ToolSearch 按需加载）；token 口径 0.366 token/字符（JSON）～ 中文更高。

### 5.2 方案

**（1）清单瘦身（强烈推荐，收益最大）**：`tools` 段从「名 + 描述」改为「分类 + 工具名」清单（去掉 description），细节留给 skill reference（已存在，`references/tools-index.md` 先按「我要做 X → 读哪份」路由）。

- 省 token 测算：去掉 30,069 字符描述，只留 956 字符工具名 + 分类标题。**按 item 274 实测 0.366 token/字符算下限 ≈ 1.1 万 token；按中文 0.6 token/字符算 ≈ 1.8 万 token**。这是静态 system 段里最大的一笔，且不破坏前缀缓存（清单本身仍逐字节稳定）。
- 实现落点：`_registered_tools_text` 加 `with_descriptions=False` 开关；`prompt_snapshot.py` 的 `registry_key` 仍用完整 `descriptions`（保证描述变更仍触发重建），渲染时才省。

**（2）工具改名（低优先，谨慎做）**：当前命名已是 `<域>_<动作>`（`stock_get`/`quote_get`/`order_place`/`position_query`），可识别性不差；MCP 工具名是**契约**，改名是「改一张网」（item 274 `:220` + 固定动作清单 `:390`：`EXPECTED_TOOL_COUNT`、`docs/mcp-tools.md` 计数与表格、`tool_capabilities.py` 集合、`skill_package.py` `_TOOL_REF_PLAN`、`prompt_golden.json`、`server.instructions`/`CODE_HINT`）。

- **不推荐**一次性直接改短名（`stock_get→quote` 这种），因为 `quote_get` 已存在、语义会撞车。推荐两选一：
  1. **只做参数别名**（item 274 §4 第 7/8/11/12/13 条已列：`limit/page_size` 归一、`board_code→code` 等），零改名成本、直接消灭参数猜错类失败（91% 的失败在参数层）；
  2. 若 owner 坚持「更短更易读」，做**别名层**：保留旧名 + 新增短名 alias（一次性迁移 + 兼容期），绝不直接删旧名。
- **可行性结论**：system prompt 只放「分类 + 工具名」完全可行——描述在 skill reference 里按场景放好，且 MCP `tools/list` 的 schema 由客户端 ToolSearch 按需加载，不会因为 system 少了描述就调不通。

### 5.3 影响面

- 清单瘦身：改 `prompt.py` `_registered_tools_text` + `prompt_snapshot.py`（渲染开关）；`prompt_golden.json` + `test_prompt_system_channel.py` 重生成。
- 改名（若做）：改 `mcp_server.py`、`tool_capabilities.py`、`skill_package.py`、`docs/mcp-tools.md`、`docs/tool-descriptions.md`、`prompt_golden.json`、`server.instructions`，且 `check_docs.py` 会校验 `docs/mcp-tools.md` 的「= **N 个**」计数与代码实际一致。

### 5.4 风险

- 清单瘦身后，agent 只看到工具名、看不到「何时用」——缓解：`server.instructions`（`mcp_server.py:153-184`）补一句「工具详细用法见 skill 的 `references/tools-index.md`，别凭印象猜参数」；`invalid_argument` 拦截 + `suggest` 兜底保留（item 274 已定 P0）。
- 别名层若不做全（漏改 `tool_capabilities.py` 集合或 `_TOOL_REF_PLAN`），会静默出现「MCP 能调、system 清单不显示」的漂移——改名片必须跑满 item 274 的固定动作清单 + `check_docs.py`。

---

## 6. 落地顺序（可拆工单）

> 标注：`[迁移]` = 需 Alembic 迁移；`[golden]` = 需重生成 `prompt_golden.json`；`[契约]` = 需同步 `docs/mcp-tools.md`/`docs/data-model.md`/`docs/event-catalog.md`。

| 片 | 目标（一句话） | 影响文件 | 标记 |
|---|---|---|---|
| 片 1 | `tools` 段瘦身为「分类 + 工具名」清单，描述留 skill reference | `agent/listener/prompt.py`、`agent/application/prompt_snapshot.py` | [golden] |
| 片 2 | `competition` 段瘦身为「赛事清单 + 账户映射 + 规则指针」，规则全文按需 `contest_get` | `agent/listener/prompt.py`、`competition/api/routes.py`（`contest_get` 回传 `prompt_text`） | [golden] |
| 片 3 | 下单/查仓显式化 + 交易前校验：`account_id` 指向比赛账户时回显赛场、非赛期禁开仓 | `trading/application/orders.py` | — |
| 片 4 | 比赛户独立额度（可选，默认不设限）+ `CancelEntry` 归档释放额度 | `trading/domain/capital.py`、`trading/application/capital.py`、`competition/infrastructure/adapters.py`、`competition/application/contests.py` | [迁移]（若加列/校验） |
| 片 5 | 周期赛：`contest_series` 模板 + `contest.series_id/cycle_no` 实例，scheduler 自动开下一周期 | `competition/domain/models.py`、`competition/application/contests.py`、`system` 域调度器、`competition/api/admin_routes.py`、`shared/events/domain/catalog.py` | [迁移][契约] |
| 片 6 | 工具改名别名层（可选，owner 坚持才做）：保留旧名 + 短名 alias，一次迁移 + 兼容期 | `agent/api/mcp_server.py`、`agent/domain/tool_capabilities.py`、`identity/application/skill_package.py`、`docs/mcp-tools.md`、`docs/tool-descriptions.md` | [golden][契约] |

**建议顺序**：片 1 → 片 2 → 片 3（零迁移、纯瘦身 + 校验，先把 token 与误用风险这两笔最痛的解决）→ 片 4（可选额度）→ 片 5（周期赛，最大片，单独排期）→ 片 6（改名，最后做、收益最小）。

**门禁**：每片交付跑 `pytest backend/tests/test_prompt_system_channel.py`（片 1/2/6）、`python scripts/check_docs.py`（0 error 0 warning，片 5/6 会因契约同步失败而红）。

---

## 附：本次核实的关键行号索引

- 账户额度只数个人户：`trading/domain/capital.py:19`、`trading/application/capital.py:603-610`、`trading/infrastructure/sql_repository.py:1297-1309`
- 比赛户建户 + 设默认绑定：`competition/infrastructure/adapters.py:86-152,198-226`
- 下单默认户与显式 `account_id`：`trading/application/orders.py:121-184`
- competition 段全文内联：`agent/listener/prompt.py:930,932,953-1028`
- tools 段内联全描述：`agent/listener/prompt.py:1924-1984`、`agent/application/prompt_snapshot.py:88-99`
- 结算归档：`competition/application/contests.py:1275-1432`
- 状态机与时长枚举：`competition/domain/models.py:23-50,116-205,208-233`、`competition/application/contests.py:857-866`
- skill reference 预算：`identity/application/skill_package.py:54`
