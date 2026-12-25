---
title: 账户级配置（mandate / 板块权限 / 打法从角色移到账户）
aliases: [account-level-config, 账户级配置, 账户 mandate, 板块权限, 账户打法白名单, item 275]
status: implemented
updated: 2026-11-30
tags: [domain/trading, domain/strategy, domain/competition, domain/agent, doc/design]
code_anchor: [backend/app/trading/domain/models.py, backend/app/trading/infrastructure/models.py, backend/app/identity/infrastructure/models.py, backend/app/strategy/infrastructure/models.py, backend/app/trading/domain/mandate.py, backend/app/trading/application/orders.py, backend/app/trading/api/routes.py, backend/app/trading/application/capital.py, backend/app/competition/application/contests.py, backend/app/competition/domain/models.py, backend/app/agent/listener/prompt.py, backend/app/identity/api/routes.py, backend/app/shared/kernel/trading_rules.py, backend/app/agent/api/mcp_server.py]
---

# 账户级配置（mandate / 板块权限 / 打法从角色移到账户）

## 0. 一句话与 owner 定稿

**一句话：mandate（单票 / 总仓 / 日损 / 每日笔数）、板块权限、打法白名单是「资金账户的操作上限」，不是「角色的人设」；把它们从 `role` 移到 `capital_account`，角色只保留决策（人设 / 买什么 / 怎么卖 / 持有周期 / 风格），同一赛制里不同 agent 才能真正各打各的。**

owner 2026-11-27 原话（本次任务的输入）：

> - agent role 限制 mandate 和打法是不对的；mandate 和打法应该放**账户配置**而非角色配置；agent 只负责角色决策、账户限制操作上限；否则同一赛制无法做到 agent 角逐。
> - 账户 mandate 增加**购买权限（板块权限）**：像现实股票账户，默认只开通主板，无创业板/科创板/北交所权限。
> - 比赛 = 分配带规则的账户；参加比赛从**用户本金池**扣报名费（不扣比赛账户，item 371）、划分用户资金分配股票账户（股票账户上限 5 个）。

本文是 **item 275 的设计稿**，只做调研与方案，不改代码。实现按 §9 分片推进；§10 是仍需 owner 拍板的少数取舍。

> 任务里引用的两份设计稿（system-prompt-composition、mcp-tools-consolidation）在本仓库任何分支都不存在（`git log --all` 已确认），本文不依赖它们。prompt 分层的现状与定稿在 `docs/design/wake-cost-and-dynamic-prompt.md`（item 267-S1）与 `docs/prompt-management.md` §15.5，本文以它们为准。

---

## 1. 现状调查（读代码，不猜）

### 1.1 账户（Account）现在有什么

- 实体：`Account`（`backend/app/trading/domain/models.py:63`），字段 `id / principal_id / currency / initial_capital / cash / frozen_cash / withdrawable_cash / source(personal|contest) / day_start_equity / day_start_date / name / archived_at / contest_id / owner_agent_id`。
- 表：`capital_account`（`backend/app/trading/infrastructure/models.py`），字段与实体一致；**没有任何 mandate / 板块 / 打法字段**。
- 账户归属人 `principal_id`；`agent_account_binding` 回答「谁在用这个账户」：agent 1─n account，**account 0─1 个 active agent**（部分唯一索引 `uq_agent_account_binding_account_active`），`is_default` 标默认户。
- 资金三态与四表见 `docs/account-ledger.md`；比赛账户 `source='contest'`、`withdrawable_cash` 恒 0、不复用个人户。

**结论：账户今天只是「钱 + 持仓」，不承载任何操作规则。规则全部挂在角色 / agent 上，这是本次要改的根。**

### 1.2 mandate 现在在哪（两处，双份）

| 位置 | 形态 | 谁读 | 作用 |
|---|---|---|---|
| `role` 表（strategy 域，`backend/app/strategy/infrastructure/models.py:52` `RoleRow`） | `mandate JSONB`（四档）+ `allowed_playbooks JSONB` + `forbidden JSONB` | 建 agent 时当**模板**读取 | 预设角色的人设 + 初始授权 |
| `agent` 表（identity 域，`backend/app/identity/infrastructure/models.py` `Agent`） | 四个独立列 `max_position_pct`(0.20) / `max_gross_pct`(1.00) / `max_daily_loss_pct`(0.03) / `max_trades_per_day`(5) | **下单风控**、`/agent/me`、prompt | **真正执行的 mandate** |

- 绑定关系：`CreateAgent`（`backend/app/identity/application/agents.py:103-174`）读 `catalog.role_mandate(role)`，显式值 > 角色 mandate > `settings` 兜底（角色里写 0 视为没写），**一次性复制**到 agent 四列。改 role.mandate 不会回刷已有 agent。
- mandate 的值对象：`identity.domain.models.Mandate`（`backend/app/identity/domain/models.py`），frozen dataclass，校验比例 `(0,1]`、`trades>=0`；trading 侧镜像 `MandateLimits`（`backend/app/trading/domain/mandate.py`）。
- **`max_held_orders_per_day` 不在这四档里**——它是「平台唤醒能自主下几笔」，不是账户授权（`backend/app/identity/application/agents.py:157` 有注释），**本次不挪到账户**。

**结论：真正的 mandate 在 agent 上，role.mandate 只是开户模板。要「从角色移到账户」，等于把「执行口径」从 agent 再下沉一层到账户。**

### 1.3 打法（playbook）现在在哪

- 打法模板：`Playbook`（`backend/app/strategy/domain/models.py:473`），`template` 声明式 JSON（mode/entry/entry_window/sizing_pct/stop_loss_pct/take_profit_pct/exit/notes），内置 9 种。
- 角色白名单：`role.allowed_playbooks`（`JSONB`），**软校验**——越出只 warning 不拦保存（`strategy.domain.models.check_allowed_playbooks`）；`docs/risk-control.md` §三 写的是「拒单 `risk.mandate.playbook`」，但代码里**没有**这个硬闸门。
- agent 绑定：`agent.playbook_id`（主打法）+ `additional_playbook_ids`（参考清单）；`/agent/me` 回 `playbook` / `additional_playbooks`（带 key 与名字）。
- prompt：`_role_section` 渲染「**允许打法**：a / b」，`_playbook_section` 按 `event_type` 选模板（`backend/app/agent/listener/prompt.py:447-452, 557`）。

**结论：打法白名单今天只影响 prompt 文案，没有硬约束；「越权打法」不是拒单，是提示。**

### 1.4 板块权限现在有没有实现

**完全没有。** 只有「板块判定」的纯函数，没有「账户能买哪些板块」的授权概念：

- 枚举 `Board`（`backend/app/shared/kernel/trading_rules.py:57`）：`MAIN / GEM / STAR / BSE`。
- 判定 `board_of(code)`（`:88`）：688/689→科创板，300/301→创业板，4/8/920→北交所，其余→主板；`market_of()` 给中文标签（`:101` `MARKET_LABELS`）。
- 现有用途仅两处**确定性计算**：价格笼子只对 `GEM/STAR` 生效（`trading/domain/matching.py:86`）；打分只给主板排序（`analysis/domain/scoring.py:28`）。
- `securities.board` 是**细分行业**（`marketdata/infrastructure/models.py:49`），**不是**交易所板块——板块权限必须用代码前缀 `board_of(code)` 推导，不能读 `securities.board`。
- `contest.params.allow_boards` 默认 `"all"`（`competition/domain/models.py` `DEFAULT_PARAMS`），但**只渲染进 prompt 文案**（`competition/domain/contest_prompt.py:42`），**没有任何门禁**。

**结论：板块权限是全新能力，不是改造；下单链路里没有可挂的现成闸门，需要新增一段。**

### 1.5 报名比赛怎么分配账户 / 报名费怎么扣

`JoinContest`（`backend/app/competition/application/contests.py:371`）→ `_fund_contest_account`（`:339`）：

1. 解析用户本金池 `principal_id`；要求池 ≥ `initial_capital + entry_fee`。
2. `ensure_account(..., contest_id=contest.id)` 建**比赛账户**（`source='contest'`，初始 0 资金）。
3. `allocate_capital` 从池分配 `contest.initial_capital` 进账户（`dedupe_key` 防双扣）。
4. 从**本金池**扣 `entry_fee`（`charge_pool_fee`，`capital_transfer.kind='fee'`，item 371）——**不扣比赛账户**，
   所以比赛账户起手现金 == `initial_capital`；池子不够就不报名。
5. 建 `ContestEntry`（带 `account_id`），`prize_pool += fee`；失败退费。

- 审批制先落 `pending`（`EntryStatus.PENDING_APPROVAL` 的**值**是 `pending`，枚举名才叫
  `PENDING_APPROVAL`，`domain/models.py:109`），审批通过（`ApproveEntry`，`:618`）再走扣费 + 建账户。
- 账户上限：`MAX_ACTIVE_ACCOUNTS = 5`，但 `_assert_account_quota`（`backend/app/trading/application/capital.py:530`）只数 **`count_active_personal_accounts`（个人户）**，**比赛账户不计入 5 个上限**。

**结论：比赛账户已经「从用户资金扣报名费 + 分配资金」，只差「把赛制规则写进账户 mandate / 板块权限」。**

> item 371 起报名费直接从用户本金池进平台奖金池，不经过比赛账户——比赛账户的 `cash` 与 `initial_capital` 起手相等。

### 1.6 system prompt 现在怎么渲染 mandate / 打法

`backend/app/agent/listener/prompt.py` 分五段（item 267-S1 定稿）：

| 段 | 稳定性 | 内容 |
|---|---|---|
| `who` | 必稳（进 system、进静态指纹） | 只有身份骨架 + 权限口径（「以 mandate 为准」），**不含** mandate 数字 / brief |
| `role` | 半稳（跟用户消息走） | brief / 风格 / 持有周期 / **允许打法** / **mandate 硬边界** |
| `playbook` | 半稳 | 按 `event_type` 选打法模板 |
| `situation` | 动态 | 时点 / 来源 / 持仓 / 行情 |
| `owner_notes` / `delta` | 动态 | 笔记 / 本轮新事件 |

- `_mandate_line(ctx)`（`:456`）从 `WakeContext.mandate` 渲染「你的委托边界（mandate，越权会被风控直接拒单）」。
- `_role_section`（`:527`）先软指导（brief 等）再硬边界（mandate）；`_playbook_section`（`:557`）选模板。
- 数据来源：`/agent/me`（`backend/app/identity/api/routes.py:363` 起）回 `mandate`（取 `agent.mandate`）、`allowed_playbooks` / `forbidden`（取 **role profile**）、`brief` / `style` / `horizon`（role profile）；listener `daemon._context`（`backend/app/agent/listener/daemon.py:888-914`）读进 `WakeContext`。

**结论：mandate 与打法在 prompt 里已经落在「半稳段」，改数据来源不碰静态前缀——这是本次能安全改渲染点的前提。**

### 1.7 下单执行链路（改读账户的影响面）

`POST /api/v1/order`（`backend/app/trading/api/routes.py:239`）→ `resolve_account`（`backend/app/trading/application/orders.py:141`，按 binding 取账户）→ `place_order`（`:249`）：

1. 角色闸门 `agent_role_gate`（`role.trading_disabled` / capabilities）
2. kill switch → autoexec 总开关 → held 窗口 → auto_level
3. 数量 / 价格 → 证券存在 → 行情新鲜度 → 涨跌停 / 价格笼子
4. 资金 / 持仓 → held 每日自主笔数
5. **mandate 前置风控**（`:462` 起）：`limits = mandate or limits_from_settings(settings)`，锁账户 → 异常暂停 → `equity_snapshot(account.cash, positions)` → 熔断 → `check_mandate`（**只拦 BUY**，顺序 position→gross→daily_loss→trades）
6. 入队 + 冻结

- mandate 来源：REST 层 `_mandate_of(identity)`（`backend/app/trading/api/routes.py:270`）读 `identity.agent.mandate`；MCP `order_place`（`backend/app/agent/api/mcp_server.py:455`）只是 `POST /api/v1/order` 的代理，**不单独解析 mandate**。
- 账户在第 4 步之前已经取到（`account` 变量），**所以「读账户 mandate / 板块权限」不增加查询，只是换一个字段来源**。

**结论：影响面集中在 `_mandate_of` + `place_order` 里加一段板块闸门；其余链路（MCP 代理、撤单、trades）不受影响。**

---

## 2. 目标模型

### 2.1 三层职责重划

| 层 | 承载 | 不承载 |
|---|---|---|
| **Role（角色）** | 决策：`brief`（人设 / 买卖逻辑 / 风控纪律 / 备注）、`style`、`horizon`、`tags`、`kind`、`capabilities`、`trading_enabled`、`run_profile`、`output_contract` | mandate 四档、板块权限、打法白名单、禁买池 |
| **Account（资金账户）** | 操作上限：`mandate` 四档 + `allowed_boards` + `allowed_playbooks` + `forbidden` | 人设 / 买卖逻辑 / 持有周期 |
| **Agent（执行体）** | 绑定账户、`auto_level`、`max_held_orders_per_day`（平台唤醒额度，非账户授权）、主打法引用 | mandate 四档（迁移后不再作为执行口径） |

> 为什么账户是「操作上限」的正确落点：mandate 的比例基数（单票 / 总仓 / 日损）本来就是**账户权益**（`docs/risk-control.md` §三：比例基数一律是账户权益）。规则跟着账户走，一个 agent 绑多个账户时天然各自独立，同一赛制里不同账户可以有不同上限。

### 2.2 账户新增字段

`capital_account` 新增（全部可空 + 回填后设默认；见 §3）：

```
mandate 四档（与 agent 同名列，便于单测与约束直接对齐）：
  max_position_pct     numeric(6,4)  NOT NULL DEFAULT 0.20   -- 单票上限（占权益）
  max_gross_pct        numeric(6,4)  NOT NULL DEFAULT 1.00   -- 总仓上限
  max_daily_loss_pct   numeric(6,4)  NOT NULL DEFAULT 0.03   -- 日亏损熔断
  max_trades_per_day   integer       NOT NULL DEFAULT 5      -- 单日最大下单笔数
板块权限：
  allowed_boards       text[]        NOT NULL DEFAULT '{main}'  -- Board 枚举值子集
打法白名单 / 禁买池：
  allowed_playbooks    jsonb         NOT NULL DEFAULT '[]'   -- 空数组 = 不限（沿用 role 口径）
  forbidden            jsonb         NOT NULL DEFAULT '[]'   -- ["ST","次新",...]
```

- `allowed_boards` 取值只能是 `Board` 枚举（`main/gem/star/bse`），**默认只 `main`**——对应 owner 的「默认只开通主板」。
- 为什么用独立列而不是 JSONB `mandate`：下单热路径要按列做区间校验与单测断言，独立列与 agent 表一一对应，迁移与回填更直观；`role.mandate` 的 JSONB 形态保留为「开户模板」（§2.5）。
- `allowed_playbooks` 沿用「空数组 = 不限」的旧口径，避免把「没配」误判成「禁止一切」。
- 值对象：trading 域新增 `AccountRules`（frozen dataclass：四档 `MandateLimits` + `allowed_boards: frozenset[Board]` + `allowed_playbooks: tuple[str, ...]` + `forbidden: tuple[str, ...]`），账户实体持有它，`to_payload()` 一并输出。

### 2.3 板块权限（新能力）

- 判定一律用 `board_of(code)`（`backend/app/shared/kernel/trading_rules.py:88`），**不读 `securities.board`**（那是细分行业）。
- 规范化：新增纯函数 `normalize_allowed_boards(value) -> frozenset[Board]`，接受 `"all"` / `["main","gem"]` / `None`（None→`{main}`）；非法值抛 `InvalidArgument`，不静默补全。
- 语义：**只拦买入开仓**。卖出（平仓）永远放行——与 mandate「只拦 BUY」同口径，避免「越权持仓卖不掉」造成更大的风险敞口。
- 拒单码：`risk.mandate.board`（归入 mandate 家族，`docs/risk-control.md` §三 已有 `risk.mandate.playbook` / `risk.mandate.forbidden` 的预留；本次一并把 `playbook` / `forbidden` 变成真闸门，见 §4.2）。

### 2.4 打法白名单

- 账户 `allowed_playbooks` 是**硬约束**：agent 绑定主打法 / 附加打法时，`playbook.key` 必须在账户白名单里（空数组 = 不限）。
- 越权点只有「绑定」一个（订单不携带 playbook 字段），所以硬拒发生在绑定用例（`backend/app/identity/application/agents.py` 的 `UpdateAgentProfile`），**不在下单链路**；prompt 侧仍把白名单渲染给 agent 做自我约束。
- 若未来要让「同一账户下不同轮次用不同打法」，再给订单加 `playbook` 字段并在此闸门校验；本期不做。

### 2.5 Role 侧如何收口

- `role.mandate` / `role.allowed_playbooks` / `role.forbidden` **列保留**，但语义降级为「**开户模板默认值**」：新建账户（个人户 / 比赛户）时，若请求没显式给规则，就从「该用户绑定的角色」或「赛制 `params`」取模板回填。
- 运行时**不再读** role 的这三列做授权；`/agent/me` 的 mandate / 打法白名单改为读账户。
- 这样既能满足「role 只留决策」，又不破坏「选预设角色 → 开户」的现有 UX（预设角色的 mandate 仍是合理的初始值）。

---

## 3. 数据迁移

### 3.1 迁移分三步（同一支迁移，`down_revision` 接当前 head `20261242_water01`，以 `alembic heads` 为准）

1. **加列（可空）**：`capital_account` 加 `max_position_pct / max_gross_pct / max_daily_loss_pct / max_trades_per_day / allowed_boards / allowed_playbooks / forbidden`，先全部 `NULL`。
2. **回填**（`UPDATE ... FROM` 关联 `agent_account_binding` 的 active 行再 JOIN `agent`）：
   - 账户有 active 绑定 agent → 复制 `agent` 四档；`allowed_boards` 回填 `'{main}'`；`allowed_playbooks` 回填 `'[]'`；`forbidden` 回填 `'[]'`。
   - 账户无绑定（历史孤儿 / 脚本账户）→ 用 `settings.default_max_*` 四档 + `'{main}'` + `'[]'` + `'[]'`。
   - 比赛账户（`source='contest'`）→ 若 `contest.params` 有值，按参数回填；否则同上（默认只主板）。
3. **设默认 + NOT NULL**：`ALTER COLUMN ... SET DEFAULT ...`，再 `SET NOT NULL`。

> 为什么先可空再回填再 NOT NULL：线上共享真库（多 worktree）不能锁表做长事务；回填与加默认分两步，失败可重跑，且 `alembic_roundtrip_smoke` 能验证 upgrade/downgrade 对称。

### 3.2 回填规则口径（写进迁移注释与 `docs/data-model.md`）

- **一个账户只可能有一个 active agent**（部分唯一索引保证），所以「账户 ← agent」回填是确定性的，不会多源冲突。
- 四档比例沿用 agent 现值；**不改任何已有账户的上限**——迁移只做「复制」，不做「收紧」。
- 板块默认只主板：**这是行为变更**（今天所有账户都能买全板块），迁移后默认账户买创业板/科创板/北交所会被拒。需在发布说明与 `docs/changelog.md` 明确，并给 owner 一个「批量放开」的管理入口（§8）。
- `allowed_playbooks` / `forbidden` 默认空 = 不限，保持现有行为不变。

### 3.3 不迁移的东西

- `agent.mandate` 四列**保留不删**（回退口径，§7）；`max_held_orders_per_day` 留在 agent。
- `role.mandate` / `allowed_playbooks` / `forbidden` 列**保留**，降级为模板（§2.5）。
- `contest.params` 结构不变，只是从「只渲染 prompt」变成「建账户时写入账户」。

---

## 4. 交易门禁

### 4.1 门禁点（`place_order` 内，资金/持仓检查之后、入队之前）

```
... 资金/持仓检查（现有）
→ [新增] 板块权限闸门（只拦 BUY）
→ [现有] held 每日自主笔数
→ [现有] mandate 前置风控（四档，只拦 BUY）
→ 入队 + 冻结
```

- 板块闸门放在 mandate 之前：先给「这个板块你没开通」这种具体理由，再谈仓位/笔数（与现有「先资金不够、再谈额度」的排序一致）。
- 实现：`board = board_of(code)`；`if side is Side.BUY and board not in account.rules.allowed_boards: raise Forbidden(..., code="risk.mandate.board", detail={...})`。
- 卖出（`Side.SELL`）直接放行，不查板块。
- mandate 闸门：`limits = account.rules.mandate`（不再是 `_mandate_of(identity)`）；`limits_from_settings` 只保留给「无账户的内部脚本」兜底。
- 账户已在 `resolve_account` 取到，**零额外查询**。

### 4.2 拒单码（统一 mandate 家族）

| 场景 | 码 | 说明 |
|---|---|---|
| 板块未开通 | `risk.mandate.board` | detail 带 `board`（中文标签）+ `allowed_boards` |
| 打法越权（绑定用例） | `risk.mandate.playbook` | detail 带 `playbook` + `allowed_playbooks` |
| 禁买池（个股/ST/次新） | `risk.mandate.forbidden` | 本期先做 ST（按名称）+ 代码黑名单，次新按上市日 |
| 四档越权 | 现有 `risk.mandate.{position,gross,daily_loss,trades}` | 不变 |

> `risk.mandate.playbook` / `risk.mandate.forbidden` 在 `docs/risk-control.md` §三 已经写成「拒单」，但代码里一直没有实现（软校验）。本次把它们补成真闸门，顺带消除文档与代码的漂移。

### 4.3 与现有 mandate 的关系

- `check_mandate` 纯函数**完全复用**，只换 `limits` 来源（agent → account），四个单项函数与 `equity_snapshot` 不动。
- `day_start_equity` / `count_orders_since` / `active_breaker` 本来就是**按账户**算的，与本次「规则跟账户走」天然一致。
- `risk_breaker` / `active_anomaly` 的账户维度不变。

---

## 5. 比赛

### 5.1 报名 = 分配带规则的账户

`JoinContest` → `_fund_contest_account` 建账户时，**把赛制规则写进账户**：

| 账户字段 | 来源 |
|---|---|
| `max_position_pct` / `max_gross_pct` / `max_daily_loss_pct` / `max_trades_per_day` | `contest.params` 同名键（已有默认值） |
| `allowed_boards` | `normalize_allowed_boards(contest.params["allow_boards"])`（`"all"` → 四板块全开；数组 → 子集） |
| `forbidden` | `contest.params["forbidden"]` |
| `allowed_playbooks` | 赛制暂未定义 → 空数组（不限）；未来可加 `contest.params["allowed_playbooks"]` |

- `initial_capital` 仍从用户本金池分配（`contest.initial_capital`）；`entry_fee` 从**本金池**扣（`capital_transfer.kind='fee'`，item 371）——**「从用户资金扣报名费」是现状，且不经过比赛账户**。
- 报名后 `/agent/me` 与下单风控读到的就是该比赛账户的规则，不同 agent 在同一赛制下各按各的账户规则角逐。

### 5.2 账户上限 5 个的口径

- 现状：`MAX_ACTIVE_ACCOUNTS=5` 只数**个人户**，比赛户不计入。
- 建议**保持**：比赛户是「一场比赛一个」的临时户，计入 5 个会把「个人户 + 多场比赛」挤爆，且比赛户由系统创建、不可手动管理。此点在 §10 请 owner 确认。

### 5.3 赛制参数与账户规则的单一事实源

- `contest.params` 仍是「赛制定义的唯一事实源」；账户规则是**创建时的快照**（与 `contest.prompt_text` 快照同理：改赛制只影响新账户，不悄悄改已开赛账户）。
- 管理员改赛制参数（`UpdateContest`）时，若已有报名，禁止改 mandate 四档 / 板块（与现有「已有报名不能改报名费/初始资金」同口径，`backend/app/competition/application/contests.py:135`）。

---

## 6. system prompt 渲染点清单

改动集中在「数据来源」，**段结构与静态指纹不变**（item 267-S1 已把 mandate / brief 移到半稳段）：

| 文件 / 函数 | 现在 | 改成 |
|---|---|---|
| `backend/app/identity/api/routes.py` `/agent/me`（`:363` 起） | `mandate` 取 `agent.mandate`；`allowed_playbooks` / `forbidden` 取 role profile | `mandate` 取**默认账户**（或按 `account_id`）的 `rules.mandate`；`allowed_playbooks` / `forbidden` 取账户；**回退**：账户无规则时用 agent / role（§7） |
| `backend/app/agent/listener/daemon.py:888-914` `_context` | `WakeContext.mandate` / `allowed_playbooks` / `forbidden` | 字段名不变，只换值来源 |
| `backend/app/agent/listener/prompt.py:456` `_mandate_line` | 渲染四档 | 四档不变；**新增**一行「**允许板块**：主板 / 创业板…」 |
| `backend/app/agent/listener/prompt.py:447-452` `_role_section` | 「允许打法」来自 role | 来自账户（空 = 不限） |
| `backend/app/agent/listener/prompt.py:485` `who` 权限口径 | 「以 mandate 为准」 | 不改（必须保持无数字） |
| `backend/tests/prompt_golden.json` | 五个 case | 重新生成 `full`（板块行属于半稳段，`resume` 不变） |

> 与 item 273 的衔接：item 267-S1 已把「调额度不换会话」的前提做掉（mandate 在半稳段）。本片只换数据来源 + 加一行板块，**静态前缀逐字节不变**，前缀缓存与「改账户规则不重建会话」都保住。新增板块行后，同一 role 不同账户的 prompt 会不同——这是预期（账户不同就是不同授权）。

---

## 7. 兼容：双读与回退口径

### 7.1 读路径（迁移未完成 / 回滚时）

优先级：**账户规则 > agent.mandate > settings 默认**。

```
account.rules.mandate 有值（迁移回填后恒有）→ 用它
  否则 → agent.mandate（老数据 / 回滚）
    否则 → settings.default_max_*（内部脚本兜底）
```

- `/agent/me` 与 `_mandate_of` 都按这个顺序；账户字段可空期间不会出现「读到 0 就拒单」。
- 板块权限：账户 `allowed_boards` 为 `NULL` 时按 `{main}` 处理（fail-closed，与「默认只主板」一致）；**不要**回退成「全放开」，否则迁移窗口内越权。

### 7.2 写路径（新建账户）

- `OpenPersonalAccount` / `AllocateCapital` / 比赛建户：请求没给规则时，从「用户选择的角色模板」或「赛制 params」回填；都不给则用 `{main}` + `settings` 四档。
- 管理员提供「批量放开板块 / 调整四档」入口（REST `PATCH /api/v1/admin/accounts/{id}/rules` 或复用现有账户管理路由），保证迁移后能一键放开存量账户。

### 7.3 回滚

- 迁移 `downgrade` 只删新列，不动 agent / role 数据；回滚后 `_mandate_of` 走 agent 分支即可恢复旧行为。
- 板块闸门可通过配置中心开关（`risk.account_boards_enabled`，默认 true）临时关闭，作为发布期应急闸。

---

## 8. 影响面清单

### 8.1 代码

| 层 / 文件 | 改动 |
|---|---|
| `backend/app/trading/domain/models.py` | `Account` 加 `rules: AccountRules`；`to_payload()` 输出 |
| `backend/app/trading/domain/account_rules.py`（新） | `AccountRules` 值对象 + `normalize_allowed_boards` |
| `backend/app/trading/infrastructure/models.py` | `CapitalAccount` 加列 |
| `backend/app/trading/infrastructure/sql_repository.py` | `get_account` / `add_account` / `save_account` 映射新列 |
| `backend/app/trading/api/routes.py:270` `_mandate_of` | 读账户规则 |
| `backend/app/trading/application/orders.py:462` | 加板块闸门；mandate 取账户 |
| `backend/app/trading/application/capital.py` | 建户/分配时写规则 |
| `backend/app/competition/application/contests.py` | 比赛建户写赛制规则 |
| `backend/app/identity/api/routes.py` `/agent/me` | 账户优先、回退 agent/role |
| `backend/app/identity/application/agents.py` | 绑定打法时校验账户白名单（硬拒） |
| `backend/app/agent/listener/prompt.py` | 板块行 + 打法来源 |
| `backend/app/agent/api/mcp_server.py` | `account_query` 返回规则字段（列表分支 `/portfolio/accounts` 同时在 `items[]` 里带 `rules`；MCP 没有独立的 `account_list` 工具） |
| `backend/alembic/versions/<new>` | 加列 + 回填 + 默认 |
| `backend/tests/` | 新增账户规则单测、板块闸门单测、迁移回填测试；`prompt_golden.json` 重生成 |

### 8.2 文档（改契约必须同步，`python scripts/check_docs.py` 0 error）

- `docs/data-model.md`：`capital_account` 加七列 + 回填口径 + `agent_account_binding` 说明。
- `docs/risk-control.md` §三：mandate 来源从 agent 改为账户；补 `risk.mandate.board`。
- `docs/glossary.md`：mandate / 板块权限 / 打法白名单 的定义改成「账户」。
- `docs/trading-engine.md`：下单门禁顺序加板块闸门。
- `docs/account-ledger.md`：账户字段与「规则跟账户走」。
- `docs/contest-config.md`：赛制参数 → 账户规则快照。
- `docs/api-reference.md`：`/portfolio/account(s)` 返回规则；管理端改规则路由
  `PATCH /api/v1/admin/accounts/{id}/rules`（S3 已落地，`admin.account.rules` 审计）。
- `docs/mcp-tools.md`：`account_query` 返回字段（含列表分支的 `items[].rules`）。
- `docs/event-catalog.md`：若新增账户规则变更事件（建议 `account.rules_updated`）。
- `docs/changelog.md`：顶部追加本片（append-only）。

### 8.3 前端

- 账户详情 / 「我的」页：展示四档 + 板块权限 + 打法白名单（只读，owner 可改）。
- 管理后台：账户规则编辑（批量放开板块）。
- 比赛配置页：`allow_boards` 从「文案」变成「建户规则」，需要更明确的选项（all / 四板块多选）。

### 8.4 MCP / 对外

- `account_query` 增加 `mandate` / `allowed_boards` / `allowed_playbooks` / `forbidden` 字段（只加不改，老客户端忽略即可）；单个账户与列表分支都在各自的账户对象里带 `rules`。
- 下单失败 `risk.mandate.board` 要让 agent 能读懂（detail 带中文板块名 + 允许列表），与现有 mandate 拒单一致。

---

## 9. 风险与分片（哪些能独立合）

### 9.1 分片

| 片 | 内容 | 依赖 | 可独立合 |
|---|---|---|---|
| **S1 迁移 + 领域** | 加列 + 回填 + `AccountRules` + 仓储映射 + 单测 | — | ✅ 先合（只加列，不改读路径） |
| **S2 下单门禁** | 板块闸门 + mandate 改读账户 + 拒单码 + 单测 | S1 | ✅ |
| **S3 建户写规则** | 个人户 / 比赛户 / 管理员改规则 | S1 | ✅（与 S2 可并行） |
| **S4 prompt + 绑定校验** | `/agent/me` 账户优先、prompt 板块行、打法硬校验、golden 重生成 | S1/S3 | ✅（放最后，避免 golden 反复改） |
| **S5 文档** | §8.2 全部 | 各自代码片 | 随片 |

### 9.2 风险

1. **行为变更（最大风险）**：默认只主板会让存量账户买创业板/科创板/北交所被拒。缓解：发布说明 + 管理端批量放开 + 配置开关 `risk.account_boards_enabled`。
2. **双份 mandate 漂移**：迁移后 agent.mandate 仍在，若有人直接改 agent 列会与账户不一致。缓解：`/agent/me` 与门禁统一读账户，agent 列只作回退；文档标注「agent.mandate 已废弃，勿写」。
3. **共享真库**：多 worktree 共享库，迁移回填需幂等、可重跑；测试用探针账户，不碰真数据（参考 `docs/testing.md`）。
4. **静态前缀**：板块行属半稳段，不影响指纹；但要确认 `who` 段没有混入板块数字（`backend/tests/test_prompt_layering.py` 已有「who 不含 mandate 数字」的用例，需扩到板块）。
5. **比赛账户与 5 个上限**：若 owner 要求比赛户也计入 5 个，`_assert_account_quota` 要改口径（§10）。
6. **`forbidden` 硬闸门**：ST / 次新判定依赖名称与上市日，数据缺失时要 fail-closed 还是放行需明确（建议：ST 按名称前缀，缺名称按代码风险提示，不误杀）。

### 9.3 剩余项（S1–S5 已落地，以下仍缺）

> 现状：S1 迁移 `20261243_rules01`、S2 下单闸门（`orders.py:432-488`）、S3 建户/改规则、S4 prompt+绑定校验均已合入；
> 本文件状态改为 `implemented`。以下三项是设计时列出、目前仍未做的部分：

- 订单携带 `playbook` 字段并做单笔打法校验（本期只在绑定处硬拒 + 下单白名单校验）。
- 账户规则变更的完整审计与事件回放（目前有 `admin.account.rules` / 用户 rules 的 before-after 审计，未发事件、未做回放）。
- 前端账户规则编辑器（本期先只读展示 + 管理端/用户接口）。

---

## 10. 待 owner 拍板

1. **5 个账户上限是否含比赛户**？建议保持「只数个人户」（比赛户由系统创建、按场隔离）。
2. **存量账户默认板块**：迁移后默认只主板（安全），还是把存量账户一次性放开为全板块（少打扰）？建议默认只主板 + 管理端批量放开入口。
3. **`forbidden`（ST / 次新）是否本期一起做硬闸门**？建议做（文档早已写成拒单），但可拆到下一片。
4. **角色模板的去留**：`role.mandate` 保留为「开户模板」是否可接受？建议保留（不破坏预设角色 UX），但运行时不再读。

---

## 11. 参考

- 现有 prompt 分层定稿：[wake-cost-and-dynamic-prompt](wake-cost-and-dynamic-prompt.md)、`docs/prompt-management.md` §15.5
- 风控与 mandate：[risk-control](../risk-control.md) §三
- 交易规则与板块判定：[trading-rules-reference](../trading-rules-reference.md)
- 撮合与下单门禁：[trading-engine](../trading-engine.md)
- 账户资金模型：[account-ledger](../account-ledger.md)
- 比赛赛制：[contest-config](../contest-config.md)
- 数据字典：[data-model](../data-model.md) §capital_account / §agent_account_binding / §role
- 术语：[glossary](../glossary.md)（mandate / Role / 初始配额）
- 角色种类与闸门：[role-kinds](../role-kinds.md)
- MCP 工具：[mcp-tools](../mcp-tools.md)
