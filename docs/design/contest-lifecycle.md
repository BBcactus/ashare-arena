---
title: 比赛生命周期调研（item 357）
aliases: [contest-lifecycle, 比赛生命周期, 比赛状态机, 比赛账户, 比赛提示词]
status: draft
updated: 2026-11-30
tags: [doc/design, domain/competition, domain/trading, domain/agent]
code_anchor: [backend/app/competition/application/contests.py, backend/app/competition/domain/contest_prompt.py, backend/app/competition/domain/models.py, backend/app/competition/infrastructure/models.py, backend/app/competition/infrastructure/adapters.py, backend/app/competition/api/routes.py, backend/app/competition/api/admin_routes.py, backend/app/trading/domain/models.py, backend/app/trading/domain/account_rules.py, backend/app/trading/application/capital.py, backend/app/trading/application/orders.py, backend/app/trading/application/binding.py, backend/app/agent/listener/prompt.py, backend/app/agent/domain/tool_capabilities.py, frontend/src/admin-v2/pages/contests/ContestsPage.tsx]
---

# 比赛生命周期调研（item 357）

> 只读调研。结论按「文件:行号 + 现状 + 差距 + 最小改动建议」组织，可直接当工单用。
> 术语对齐：本场「比赛提示词」= `contest.prompt_text`（创建时渲染并快照，见 `backend/app/competition/domain/contest_prompt.py`）。

## 0. 一句话结论

比赛主链路（建赛 → 报名 → 建户 → 开赛 → 结算 → 归档）**已通**；owner 目标流程里曾有 **5 个关键口径没落地**，其中第 1 条（item 361）、第 2 条（item 373）、第 3 条（item 374）、第 4 条（item 375）已落地（均 2026-11-30），其余 1 条仍缺：

1. ~~**「报名后账户边界锁定、无法交易，开赛才解锁」没实现**~~——**已落地（item 361，2026-11-30）**：`backend/app/trading/application/contest_gate.py::ensure_contest_trading_open` 在 `place_order` 里按 `Contest.phase` 拦开仓，`running` 才放行；口径见 `docs/risk-control.md` §五·补四。原状：账户在报名/审批通过时即建，且**立即可交易**，下单链路没有任何 contest 状态闸门（`backend/app/trading/application/orders.py:121-138` 注释明写「比赛账户可交易」）。
2. ~~**「取消报名 = 删账户、退本金」只退报名费**~~——**已落地（item 373，2026-11-30）**：`CancelEntry` 除把报名费原路退回**用户本金池**（item 371），还会对 `entry.account_id` 走 `release_contest_account`（撤在途委托 → 持仓按最新价折算 → `ArchiveAccount` 归档退绑定 → 现金全额回流本金池）。开赛后主动退赛 `WithdrawContest` 同一条路，本金按当时市值回流、报名费不退。口径见 §1.4 / §1.8 与 `docs/account-ledger.md` §五。
3. ~~**「赛中不支持增加本金」未强制**~~——**已落地（item 374，2026-11-30）**：`backend/app/trading/application/contest_gate.py::ensure_contest_topup_allowed` 在 `AllocateCapital` 里对 `account.is_contest` 一律拒绝追加本金（`contest.topup_forbidden`，detail 带 `contest_id/phase`），唯一放行的是报名建户首次注资（`initial_funding=True`，只由 `_fund_contest_account` 传）。
4. ~~**「盘中只能看昨天、收盘看实时」的可见性约束没实现**~~——**已落地（item 375，2026-11-30）**：`competition/domain/visibility.py::contest_visibility` 统一判定，盘中别人的持仓只给数量（`positions`）、收盘后给明细（`positions_detail`），排行榜始终按实时收益排名；口径表见 §1.7。
5. **「agent 全自动托管、system_prompt 明确拒绝 owner 任何要求」没注入**——比赛提示词是交易规则模板，没有「拒绝 owner 指令/全自动托管」条款（`contest_prompt.py:48-89`、`agent/listener/prompt.py:953-1028`）。

另外：**比赛提示词当前是模板自动渲染、不可编辑**（`contests.py:129-130` 创建时快照、`:846-848` 仅当为空才补；admin API 与前端均无提示词字段）。

---

## 1. owner 目标流程逐段对照

### 1.1 创建比赛（赛制编辑 + 比赛提示词）

| 落点 | 现状 | 是否符合 owner 口径 |
|---|---|---|
| `backend/app/competition/application/contests.py:84-133` `CreateContest` | 赛制全字段可配：`name/start_date/duration/end_date/entry_fee/eligibility/initial_capital/prize_pool/prize_split/params`；未给的取 `DEFAULT_PARAMS`（`domain/models.py:81-95`）。status **硬编码 APPLYING**（`:116`），不接受 draft/published 入参。 | **赛制编辑 ✅**（前端有对应表单，见 §3）；但建赛即 `applying`，`draft/published` 两态在创建路径用不上。 |
| `contests.py:129-130` | 拿到 `contest.id` 后 `prompt_version = CONTEST_PROMPT_VERSION`、`prompt_text = render_contest_prompt(created)`，**创建时一次性快照**。 | **提示词诱导 ✅ 半**：模板里会渲染「更高收益」的比赛目标（见下），但**不可编辑**（见 §4）。 |
| `backend/app/competition/domain/contest_prompt.py:18` | `CONTEST_PROMPT_VERSION = 1`。 | — |
| `contest_prompt.py:33-45` `rules_summary` | 把 `allow_boards/forbidden/max_position_pct/max_gross_pct/max_daily_loss_pct/max_trades_per_day/bust_threshold/bust_exit/allow_transfer` 转成规则要点（含「资金划转：不允许」）。 | — |
| `contest_prompt.py:48-89` `render_contest_prompt` | 模板四段：比赛信息 / 参赛标准 / 操作说明 / 风控要求；有「比赛目标」与「排名与奖励」口径，**诱导往更高收益发展**。 | **诱导 agent 往更高收益 ✅**（有目标/奖励段）；但**不含「拒绝 owner 指令、全自动托管」**。 |

### 1.2 状态机（contest status / 迁移 / 谁能触发）

- 枚举：`backend/app/competition/domain/models.py:23-33` `ContestStatus` 七态 + `cancelled`：
  `draft → published → applying → running → settling → finished → archived`；`cancelled` 是终止态。
- 迁移表：`contests.py:798-808` `ALLOWED_TRANSITIONS` 只允许顺向 + 取消。
- 触发权限：
  - **admin**（`backend/app/competition/api/admin_routes.py`）：创建、改、取消、推进状态（`TransitionContest`）、审批通过/拒绝、结算。
  - **agent**（`backend/app/competition/api/routes.py`）：报名 `join`（`:98`）、取消报名 `cancel`（`:121`）、退赛 `withdraw`（`:145`）。
  - **owner** 不直接触发状态迁移——owner 的管理动作走 admin API（`admin-console` RBAC）。
- 日期推导：`domain/models.py:155-173` `Contest.phase(today)`——人工态（draft/published/cancelled/archived/finished）不随日期变；`applying` 到 `start_date` 自动 `running`，`running` 过 `end_date` 自动 `settling`（未结算时）。
- 日期闸门：`contests.py:922-926` `TransitionContest`——`RUNNING` 要求 `today >= start_date`，`SETTLING` 要求 `today > end_date`。

**差距**：无「谁能触发」的 owner 侧特殊通道（owner 若要手动干预，与 admin 同一条 admin API）；状态机本身符合口径。

### 1.3 报名（agent 主动报名接口与校验）

- 接口：`backend/app/competition/api/routes.py:98-119` `POST /api/v1/contests/{contest_id}/join` → `contests.py:443-580` `JoinContest.execute`。
- 校验链（`JoinContest`）：
  1. 赛事存在 / 未取消 / 未结束 / 未 draft（`:457-467`）
  2. `eligibility=INVITE` 直接拒（`:468-469`，**无邀请发放机制，邀请制赛事实际等于无人能报**）
  3. 不重复报名（`:471-473`）
  4. agent 存在且 `status == active`（`:475-479`）
  5. 审批制（`eligibility=APPROVAL`）→ 先落 `PENDING_APPROVAL`，**不建户不扣费**（`:482-506`），等 admin `ApproveEntry`（`contests.py:694-765`）才建户扣费
  6. 开放制（`eligibility=OPEN`）→ 直接 `_fund_contest_account` 建户 + 扣报名费 + 建 entry（`:508-537`）
- 报名费：从**用户本金池**扣（`charge_pool_fee`，`capital_transfer.kind='fee'`，备注 `contest:{id}:entry`，item 371），**不经过比赛账户**——比赛账户起手现金 == `initial_capital`，不会一开局就带着报名费的负收益；entry 落库失败回滚退池（`refund_pool_fee`，`kind='refund'`）。
- 账户来源：**比赛账户的钱只能来自用户本金池**（`_fund_contest_account`，见 §1.4）。
- `registration` 相关表：`backend/app/competition/infrastructure/models.py` `contest_entry`（`UniqueConstraint(contest_id, agent_id)`）+ `agent_record`；字段见 `domain/models.py:208-233` `ContestEntry`、`EntryStatus`（`:59-65`）。

**差距**：
- **「agent 主动报名」被能力闸门挡住**：`backend/app/agent/domain/tool_capabilities.py:126-151` 把**全部 `contest_*` 工具**（含 `contest_join`）列进 `OWNER_CONFIG_TOOLS`，要求 `strategy.config` 能力且 `tool_visible`（`:205-225`）走 `has_explicit_capability`（`*` 不覆盖）。即 **owner 不给角色开 `strategy.config`，agent 根本看不到报名工具**。符合 owner 想要的「agent 主动」，但「主动」的前提是要 owner 先授权能力，需在文档/onboarding 里讲清。
- 邀请制没有发放/准入实现。

### 1.4 比赛账户（何时建、source=contest、锁定、取消报名回收）

- **何时建**：报名时（open）或审批通过时（approval），不是独立的「预划分」步骤。
  - `contests.py:440-516` `_fund_contest_account`：`user_principal` → `ensure_pool_funds(initial_capital + fee)` → `ensure_account(..., contest_id=...)` → `allocate_capital(initial_capital)` → `charge_pool_fee(fee)`（item 371，报名费从池子扣、不进账户）。
  - `backend/app/competition/infrastructure/adapters.py:86-152` `ensure_account`：建户 `source="contest"`、`contest_id=contest_id`、`owner_agent_id=agent_id`、`rules=build_account_rules(rules_spec)`（赛制四档转账户规则快照）、`withdrawable_cash=0`；`_ensure_binding(...)` **不设默认**（item 376 前是 `make_default=True`）——报名绑定 `is_default=false`，比赛账户永不成为隐式兜底；下单/查持仓操作比赛户必须显式传 `account_id`，把比赛户设默认会被账户绑定层直接拒（`account.contest_not_default`）。
- **锁定手段（能否交易的真实闸门）**：**已补上（item 361）**——`ensure_contest_trading_open` 在 `place_order` 里对 `account.is_contest` 且 `phase != running` 拒开仓（`contest.not_started` / `contest.finished` / `contest.cancelled`），平仓与撤单放行。以下是缺口期的原状：
  - 缺口期（item 361 前）下单链路没有 contest 状态检查，`_default_binding_account` 还可能把比赛户当默认；**item 376 起**默认解析只认个人账户（比赛户不传 `account_id` 就 422 `account.required`），比赛户的「能否开仓」统一由 `ensure_contest_trading_open` 按 `Contest.phase(today)` 判定。
  - 单票/总仓/日亏约束经 `account.rules.mandate`（`backend/app/trading/domain/account_rules.py` `build_account_rules` / `check_account_rules:158-211`，只拦 BUY 的板块/打法/禁买）落实，这是「边界锁定」的**真实形态**——但锁的是**交易边界**，不是「能否交易」。
  - 真正「锁死」的只有**资金转出**：`backend/app/trading/application/capital.py:194-283` `WithdrawCapital` 里 `:228-232` `if account.is_contest: raise Conflict("比赛账户资金锁定到赛后结算，不能转出", code="capital.contest_locked")`。
- **取消报名回收**：**已落地（item 373）**——`contests.py` `CancelEntry` 两步走：
  1. 报名费原路退回**用户本金池**（`refund_pool_fee`，`capital_transfer.kind='refund'`，dedupe `contest:{id}:entry:refund:{agent}`，item 371）；
  2. 比赛本金回流：`trading.release_contest_account(entry.account_id, dedupe_prefix=f"contest:{id}:cancel:{agent}")` —— 撤在途委托 → 持仓按最新价折算成现金（`trading/application/liquidation.py`）→ `ArchiveAccount` 解绑+归档+可用现金全额回池。开赛前账户正常是「纯现金」，收口等价于原样退回；有持仓/委托的脏状态也被清掉。
  账户归档事件 `capital_changed(kind=account_archived)` 随归档发出；回执与 `contest.entry_cancelled` 事件都带 `capital_returned`（`refunded`/`converted`/`cancelled_orders`/`positions`）。

**差距（owner 口径 vs 现状）**：
- owner 说「预划分创建账户（边界锁定、无法交易）→ 开赛仅解锁交易」。**已由 item 361 落地**：`orders.py` 下单链调 `ensure_contest_trading_open`，按 `contest.phase(today)` 拦开仓，开赛日自动 `running`；只拦 BUY，平仓/撤单/查询不受限（`docs/risk-control.md` §五·补四）。
- ~~owner 说「取消报名 = 删账户、退回本金」。现状 `CancelEntry` 只退报名费（退池）、初始本金仍锁在比赛账户上，账户留存。~~ **已落地（item 373）**：见本节上一条，归档取代「删账户」（流水/持仓/委托记录保留可查），本金按账户实际到账（可用现金）全额回池。
  - 持仓口径选择：**按最新价折算，不强制平仓**。理由（写在 `backend/app/trading/application/liquidation.py` 模块头）：强制平仓要过「下单→队列→matcher 3 秒扫描」，而账户归档后撮合结果落不回去；A 股 T+1 让当天买入的票当天卖不掉；榜单 equity 本来就是「现金 + 最新价 × 持仓」口径，回流用同口径才能让玩家看到的净值与退回的钱一致；折算不计佣金/印花税（没有真实成交对手方）。
  - 缺价格就拒绝（`contest.price_unavailable`）：行情拿不到退回持仓快照价 `last_price`，两者都没有直接失败——「拿不到价格」不能当「值 0」。

### 1.5 开赛（解锁交易的确切代码点）

- **解锁动作（item 361 后）**：不需要额外代码——`ensure_contest_trading_open` 每次下单按 `Contest.phase(today)` 实时判定，`start_date` 当天自动从 `applying` 变 `running`；`TransitionContest` 人工推到 `RUNNING` 也即时生效。
- 开赛真正发生的动作：`contests.py:899-952` `TransitionContest` 把状态迁到 `RUNNING`（`:928`），随后 `:946-950` 调用 `AnnounceContest`（`commit=False`）给每个 ACTIVE 参赛者下发 `contest.announced` 事件 + 本场提示词。
- `contests.py:811-896` `AnnounceContest`：`prompt_text` 为空才补渲染（`:846-848`）；payload 含 `rules` + `prompt_version` + `prompt`（`:863-877`）；幂等 `dedupe_key=contest:{id}:announce:{agent_id}`。
- 开赛后补报名（`JoinContest` `:575-578`）也会补发 `AnnounceContest`。

### 1.6 赛中规则（单票/总仓/日亏/爆仓出局、allow_transfer、禁追加本金）

| 规则 | 落点 | 现状 | 差距 |
|---|---|---|---|
| 单票上限 / 总仓位 / 日亏上限 / 日交易次数 | `contests.py:46-51` `_MANDATE_PARAM_KEYS` + `:54-78` `_contest_rules_spec` → 建户时转 `account.rules.mandate`；下单在 `orders.py:495` mandate 闸门 | **已实现**（账户规则快照） | — |
| 爆仓出局判定 | `contests.py:955-964` `_bust_metrics`：`return_pct = (equity - base)/base`，`bust = return_pct <= bust_threshold`（默认 -0.90） | **已实现**（榜单与巡检同口径） | — |
| 爆仓后的处置 | `contests.py:1322-1398` `ScanContestBusts`：**只标 `ELIMINATED` + 发 `contest.eliminated`（P0）**，注释明写「不强平、不禁单、不冻结」（`:1323-1324`）；结算时 `SettleContest` 再统一标淘汰（`:1219-1223`） | **部分实现** | owner 说「爆仓/出局」。现状出局**不禁单**——爆仓后账户仍可交易，直到赛后归档才被锁。若「出局即停手」，最小改动是在 `ScanContestBusts` 标淘汰时同时归档/冻结账户，或下单侧按 `entry.status=ELIMINATED` 拒单。 |
| `source=contest` | `trading/domain/models.py:96` `contest_id`、`:113-114` `is_contest`；`capital.py` 用 `is_contest` 拦转出 | **已实现** | — |
| `allow_transfer`（是否禁追加本金/转出） | `domain/models.py:90` `DEFAULT_PARAMS["allow_transfer"]=False`；`contest_prompt.py:33-45` 渲染「资金划转：不允许」 | **只渲染、不执行**（参数本身仍无执行点）；但两条资金方向已各自硬拦（不依赖这个参数）：入金 `contest_gate.ensure_contest_topup_allowed`（item 374）、出金 `capital.py` `WithdrawCapital` 的 `capital.contest_locked` | 剩余缺口只有「参数化」：把 `is_contest` 硬编码改成读赛制 `allow_transfer`，让「允许划转的友谊赛」这类配置能真正生效。当前口径是**比赛账户一律禁双向划转**（owner 定调：赛内不许加钱翻本） |

### 1.7 信息可见性（排名 / 他人持仓 / 交割单、盘中 vs 收盘）

> **已落地（item 375，2026-11-30）**：口径由 `backend/app/competition/domain/visibility.py::contest_visibility` 统一判定，REST（`/contests/{id}`、`/contests/{id}/leaderboard`）与 MCP（`contest_get`、`contest_leaderboard`）走同一个出口，agent 侧没有额外通道；判定接受可注入的 `now`，测试覆盖盘中/收盘两种时刻。

| 看什么 | 谁能看 | 口径 | 理由 |
|---|---|---|---|
| **自己的**持仓 / 委托 / 成交 | 本人（principal 或绑定的 agent） | **实时可见**，任何时刻 | 账户解析只认本人绑定（`trading/application/orders.py::resolve_account`），别人的账户压根解析不出来（404，不是 403） |
| **别人的**持仓数量（`positions`） | 所有人（公开榜单） | **实时可见** | 数量只说明仓位轻重，不暴露标的 |
| **别人的**持仓明细（`positions_detail`） | 所有人 | **仅收盘后 / 赛事定格后可见**；盘中为 `null` | 盘中能看到别人买什么，就能跟着买——抄作业。收盘后持仓已定格，公开不产生任何优势 |
| **排行榜排名** | 所有人 | **始终按实时收益排名**（不延迟） | 收益率是标量，不泄露持仓结构；延迟排名会让榜单在盘中失去意义 |
| 他人交割单（委托/成交历史） | — | **仍未实现**（见 §2 未实现第 5 条） | 本 item 只做 ④ |

- 「收盘后」= 交易日 **09:15–15:00 之外**（非交易日、盘前、15:00 后都算定格）；赛事处于 `finished`/`archived`/`cancelled` 时不受交易时段约束，一律给明细。
- 返回里带 `fact.visibility = {others_positions_visible, reason}`，`reason` 取 `market.intraday` / `market.closed` / `market.pre_market` / `market.non_trading_day` / `contest.{status}`，调用方不用自己推时段。
- 链路：`domain/visibility.py`（纯函数，注入 now）→ `application/contests.py::GetLeaderboard`（行内 `positions_detail`）→ `api/routes.py::leaderboard`；明细数据来自 `infrastructure/adapters.py::TradingAccountAdapter.snapshot` 新增的 `AccountSnapshot.positions_detail`。
- 原状（缺口期）：`GetLeaderboard` 的 `updated_at=now_cn()`、`equity` 按**实时行情**重估，**没有任何时间可见性约束**；`positions` 只是数量、无明细。

- **赛事事件源的口径（item 377，已遵守）**：`rival_action` 只在**收盘后**（15:10 `session_close` 作业）才发，不发盘中调仓；`session_open` 只带**昨日**名次快照（首日无快照则 `first_day=True`）。即「盘中只喂昨日、对手动作收盘后才给」，与「盘中只能看昨天、收盘看实时」的可见性目标同向，不把实时对手动作提前泄露给盘中 agent。

### 1.8 退赛 / 结束（归档、退本金、事后可查）

- **开赛后主动退赛**：`contests.py` `WithdrawContest`（`routes.py:145`）：`status=WITHDRAWN`，**报名费不退**（钱已进奖金池）；榜单跳过 WITHDRAWN。**item 373 起本金按当时市值回流**：`release_contest_account` 撤在途委托 → 持仓按最新价折算 (`convert`) → 归档 → 可用现金全额回本金池；回执/事件带 `capital_returned`。顺序是「先动钱后改状态」：中途崩溃时钱已回、报名仍 ACTIVE，重试幂等；反序会让「已退赛却拿不回本金」不可恢复。
- **结算**：`contests.py:1162-1319` `SettleContest`（幂等锚点 `settled_at`）：
  1. 榜单取最终名次 → 爆仓标 `ELIMINATED`（`:1219-1223`）
  2. 奖金进**个人账户**（`ensure_personal_account` + `credit ledger_type="contest_prize"`，`:1234-1245`），因为「比赛账户赛后归档，钱留在里面等于拿不到」
  3. `status=FINISHED` + `settled_at`（`:1247-1249`）
  4. 写单场战绩 `agent_record`（`:1252-1270`）
  5. **赛后归档比赛账户**（item 373 起走 `release_contest_account`：撤在途委托 → 持仓按最新价折算 → 归档退绑定 → 现金回本金池；item 379 起归档对象是**全部报名**，不只榜单——榜单会跳过 `WITHDRAWN`）——撤绑定、退出下单解析，注释「流水/持仓/榜单仍可读」；回执 `released` 逐 agent 列出退回金额
  6. 发 `contest.eliminated`（P0）+ `contest.finished`（P1）
- **归档账户的资金**：`capital.py` `refund_archived_account`（`binding.py` `ArchiveAccount` 里调用）：归档时把**可用现金**退回本金池（只退可用、不含冻结；所以归档前必须先把冻结撤掉、持仓折成现金，这就是 `LiquidateAccountAtMarket` 的职责），找不到归属用户/无可用现金则跳过。退回金额与本账户 `initial_capital` 的差额（盈亏）**记进池子 `total_capital`**，否则 `total - available == Σ 未归档账户 initial_capital` 这条自检不变式会被盈利打破。
- **事后可查**：`ArchiveAccount`（`binding.py:352-386`）撤绑定 + `archived_at` + 退款 + 发通知，但**流水/持仓/成交/撤单记录保留**。委托/成交/撤单历史能否按 `account_id` 读回，依赖 trading 账户查询接口——**没有比赛专用的「归档账户」查看页/接口**。

**差距**：
- ~~「退赛 → 账号归档可查看、退本金」~~ **已落地（item 373）**：退赛即收口归档（`WITHDRAWN` 后账户 `archived_at` 非空、绑定撤销），本金按当时市值回流，持仓/委托/流水记录保留可查。
- ~~「历史遗留的已退出报名账户不归档、本金一直占池」~~ **已落地（item 379）**：`CancelContest` 对**所有带账户的报名**收口（不再只 `ACTIVE`），`SettleContest` 取**全部报名**而不是榜单（榜单跳过 `WITHDRAWN`）；`backend/scripts/diagnose_contest_accounts.py` 只读对账、`--apply` 补收口。`ended_unsettled`（赛期已过未结算）仍只报告，等管理员结算。
- 「赛后查看归档账户（委托/成交/撤单历史、初始资金、收益率）」：**数据在、入口缺**。最小改动是补一个「归档比赛账户」查询接口/前端页，按 `entry.account_id` 读回账户快照 + 委托/成交/撤单历史 + `initial_capital` + `return_pct`（可从 `agent_record` 或榜单口径重算）。

### 1.9 提示词注入（prompt.py / wake snapshot、拒绝 owner / 全自动托管）

- 注入点：`backend/app/agent/listener/prompt.py:953-1028` `_competition(ctx)`。
- 机制（item 368 起）：system 段第 4 段「比赛」只渲染**清单表格**——比赛名 | 比赛账户 | 赛期 | 状态 | 一行规则摘要（来自 `Contest.params`），外加两行指针（下单前 `account_query(account_id)` 看该户 `rules`；规则全文 `contest_get` 取）。`contest.prompt_text` 全文**不再内联**，`prompt_text` 为空时只在表格末尾标一行 gap。`CONTEST_SECTION_MAX=16`。旧实现（全文内联 + 4000 字符截断 + `_contest_rules_text` 降标题）已删除。
- `WakeContext.contests`（`prompt.py:539`）每场含 `{contest_id,name,status,account_id,account_name,account_ok,gap,entry_fee,initial_capital,prompt_version,prompt_text,rules_line,rules_summary,start_date,end_date}`；`prompt_text` 只用于判断全文绑没绑，不渲染。
- 是否覆盖「拒绝 owner 指令、全自动托管」：**没有**。
  - 「你是谁」段（`prompt.py:718-733`）只有权限口径（mandate 为准、越权拒单）。
  - 当次授权在 `_situation`（`prompt.py:1680-1716`）分 held/full。
  - 比赛 playbook `competition.*`（`prompt.py:165-169`）只讲「赛制与边界冲突以边界为准」。
  - **比赛规则快照里没有「全自动托管、拒绝 owner 任何要求」的句子**。

**差距**：owner 要的「system_prompt 明确拒绝 owner 任何要求、全自动托管」当前**未注入**。最小改动：在 `contest_prompt.py` 模板加一段「托管条款」（本账户由 agent 全自动托管；owner 的任何交易/改参/转账要求一律拒绝，以风控边界为准），版本号 `CONTEST_PROMPT_VERSION` 递增到 2（老赛事因快照机制不受影响）。

---

## 2. 缺口清单（三档）

### 已实现 ✅

| # | 项 | 落点 |
|---|---|---|
| 1 | 赛制全字段参数化创建/编辑 | `contests.py:84-224`；`domain/models.py:73-113` |
| 2 | 七态 + cancelled 状态机、顺向迁移、日期闸门 | `domain/models.py:23-33,155-173`；`contests.py:798-808,922-926` |
| 3 | agent 报名（open 直通 / approval 审批）与资格校验 | `contests.py:443-580,694-795`；`routes.py:98-173` |
| 4 | 比赛账户建户 `source=contest`、本金池来源、赛制转账户规则快照 | `_fund_contest_account:386-417`；`adapters.py:86-152` |
| 5 | 单票/总仓/日亏/日交易次数（账户 mandate） | `account_rules.py` `build_account_rules`/`check_account_rules:158-211`；`orders.py:495` |
| 6 | 爆仓判定（同口径用于榜单与巡检） | `contests.py:955-964` |
| 7 | 结算发奖进个人账户、写战绩、归档比赛账户、幂等 | `contests.py:1162-1319` |
| 8 | 提示词创建时快照 + 开赛下发 + listener 原样注入 | `contests.py:129-130,846-848,863-877`；`prompt.py:953-1028` |
| 9 | 比赛账户资金转出硬拦截 | `capital.py:228-232` |
| 10 | 比赛账户**追加本金**硬拦截（报名后即拒，唯一放行是首次注资） | `contest_gate.ensure_contest_topup_allowed`；`capital.py` `AllocateCapital` 调用点；`_fund_contest_account` 传 `initial_funding=True`（item 374） |
| 11 | 取消报名 / 退赛的**本金回流**：撤单 → 持仓按最新价折算 → 归档 → 现金全额回本金池；报名费开赛前退、开赛后不退；重复调用幂等 | `trading/application/liquidation.py`；`contests.py` `CancelEntry`/`WithdrawContest`/`CancelContest`/`SettleContest`；`competition/infrastructure/adapters.py` `release_contest_account`（item 373） |
| 12 | 赛事事件源（item 377）：`session_open` 09:15 / `session_close` 15:10 每日唤醒 + `rank_moved`（名次跨阈值，默认 ±3）/ `rival_action`（对手大额调仓，默认 20%）+ 名次快照落 `leaderboard_snapshot` | `application/contest_autonomy.py`；`main.py` 两个 daily job；`_ensure_lifecycle_subscriptions` 并入事件源四类 |

### 部分实现 ⚠️

| # | 项 | 落点 | 最小改动建议 |
|---|---|---|---|
| 1 | 爆仓「出局」：只标 `ELIMINATED` + 发事件，**不禁单/不冻结**，赛后归档才锁 | `contests.py:1322-1398` | `ScanContestBusts` 标淘汰时同时冻结/归档账户，或下单侧按 `entry.status=ELIMINATED` 拒单 |
| 2 | 赛后归档账户「可查看」：数据保留但无比赛专用查看入口 | `binding.py:352-386`；`contests.py:1272-1274` | 补「归档比赛账户」查询接口 + 前端页，按 `entry.account_id` 读委托/成交/撤单/初始资金/收益率 |
| 3 | 「agent 主动报名」：工具被 `strategy.config` 能力闸门挡住 | `tool_capabilities.py:126-151,205-225` | onboarding 讲清授权路径；若想默认可见需把 `contest_join` 从 `OWNER_CONFIG_TOOLS` 移到默认可读集合（但会放宽 owner 控制，需产品确认） |

### 未实现 ❌

| # | 项 | 落点 | 最小改动建议 |
|---|---|---|---|
| 1 | ~~报名后「账户锁定、无法交易」，开赛「仅解锁交易」~~ **✅ 已落地（item 361）** | `backend/app/trading/application/contest_gate.py`；`orders.py` 调用；`docs/risk-control.md` §五·补四 | 下单链按 `Contest.phase` 拦开仓：`running` 放行，报名期 `contest.not_started`，赛后 `contest.finished`，取消 `contest.cancelled`；只拦 BUY |
| 2 | ~~取消报名 = 删账户 + 退本金（现状只退报名费，且退的是本金池不是账户）~~ **✅ 已落地（item 373）** | `contests.py` `CancelEntry`；`trading/application/liquidation.py` | 本金回流改走 `release_contest_account`（撤单 → 折算 → 归档）；「删账户」改为归档，保留流水/持仓可查 |
| 3 | ~~赛中「不支持增加本金」~~ **✅ 已落地（item 374）** | `contest_gate.py::ensure_contest_topup_allowed`；`capital.py` `AllocateCapital` | `account.is_contest` 一律拒追加本金，唯一放行是报名建户的 `initial_funding=True` |
| 4 | ~~盘中只能看昨天、收盘看实时（排行榜可见性）~~ **✅ 已落地（item 375）** | `competition/domain/visibility.py`；`contests.py::GetLeaderboard/GetContest`；`adapters.py::snapshot` | 盘中他人持仓只给数量、收盘后给 `positions_detail`；排行榜始终实时收益排名；`fact.visibility` 带口径与 reason |
| 5 | 他人持仓明细已随 item 375 落地；**他人交割单（委托/成交历史）仍未实现** | `competition/infrastructure/adapters.py::TradingAccountAdapter.snapshot` | 需新增受控的「他人交割单」接口（或复用 trading 查询 + 可见性闸门），本 item 未做 |
| 6 | 邀请制赛事的邀请发放/准入 | `contests.py:468-469` 只拒 INVITE | 补邀请发放 + `JoinContest` 准入校验 |
| 7 | 「拒绝 owner 指令 / 全自动托管」提示词条款 | `contest_prompt.py:48-89`；`prompt.py:953-1028` | 模板加托管条款 + `CONTEST_PROMPT_VERSION` 递增 |
| 8 | `allow_transfer` 参数化（现只渲染；两个方向已硬拦，参数本身仍未驱动行为） | `domain/models.py:90`；`contest_gate.py`（入金）、`capital.py:228-232`（出金） | 让 `capital.py` 读 `allow_transfer`（或账户规则），把两处 `is_contest` 硬编码改成参数驱动；默认 false 的行为不变 |

---

## 3. 前端现状（admin 比赛管理页）

- 页面：`frontend/src/pages/admin/AdminContestsPage.tsx`（752 行）。
- `CreateContestDialog`（`:186-308`）可填：`name / start_date / duration(30/90/180/365) / initial_capital / entry_fee / eligibility(open/approval/invite) / params`（单票上限% / 总仓位% / 日亏上限% / 日交易次数 / 爆仓线% / 禁买）。**无提示词编辑**。
- `EditContestDialog`（`:310-397`）可改：`name / end_date / params / entry_fee`（仅 applying 可改费）。**无提示词编辑**。
- `EntriesCard`（`:399-515`）：审批制通过/拒绝。
- `NEXT_STATUS`（`:517-524`）：`draft→published→applying→running→settling→finished→archived`。
- `AdminContestsPage`（`:526-751`）：列表 + 推进状态/取消/结算按钮。

**结论**：admin 比赛管理页**能编辑赛制字段、能推进状态、能审批**，但**完全没有提示词编辑入口**。

---

## 4. 比赛提示词当前不可编辑 + 可编辑的最小改动点

现状（可编辑 = 假）：

1. `contests.py:129-130`：`CreateContest` 创建后 `prompt_text = render_contest_prompt(created)`，**创建时一次性渲染快照**，之后模板升级不影响本场（`domain/models.py:135-138` 注释）。
2. `contests.py:846-848`：`AnnounceContest` **仅当 `prompt_text is None` 才补渲染**——即老赛事首次开赛才补，**已有快照的赛事不会被重写**。
3. `contests.py:136-224` `UpdateContest` 的入参**没有 `prompt_text`/`prompt_version`**，改不了。
4. `backend/app/competition/api/admin_routes.py:49-70` `ContestBody`/`ContestPatch` **没有提示词字段**；前端 `AdminContestsPage.tsx` 两个 dialog 也没有。

因此：**提示词 = 模板自动渲染，不可编辑**。

要支持可编辑，最小改动点（按依赖顺序）：

1. **领域**：`domain/models.py` `Contest` 已是 `prompt_text: str | None`，无需改结构；若要把「编辑过的提示词」与「模板自动渲染」区分，可加 `prompt_is_custom: bool`（否则每次编辑后无法判断该不该再自动重渲染）。
2. **用例**：`contests.py` `UpdateContest` 增加 `prompt_text` 可选入参——传了就覆盖 `contest.prompt_text`（并置 `prompt_is_custom=True`），不传保持现状。
3. **admin API**：`admin_routes.py` `ContestPatch`（`:62-70`）加 `prompt_text: str | None`，透传给 `UpdateContest`。
4. **前端**：`AdminContestsPage.tsx` `EditContestDialog`（`:310-397`）加一个 textarea（提示词），提交时随 `ContestPatch` 带上。
5. **监听注入侧无需改**：`prompt.py` `_competition` 已按 `prompt_text` 原样注入，编辑后的全文会自动生效。
6. **版本号**：建议每次手动编辑 `prompt_version` 递增（或置 custom），`contest.announced`/wake snapshot 才能体现版本变化。

> 注意：owner 流程里的「比赛提示词诱导 agent 往更高收益」目前靠模板默认段实现；一旦开放编辑，**诱导与托管条款都会变成管理员可改的自由文本**，需在 §2 的「拒绝 owner / 全自动托管」条款上做一次性模板兜底，否则编辑后可能丢掉风控口径。
