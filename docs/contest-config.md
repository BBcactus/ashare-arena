---
title: 比赛赛制参数化
aliases: [Contest Config, 赛制]
status: stable
updated: 2026-12-25
tags: [doc/spec, domain/competition]
code_anchor: [backend/app/competition]
---

# 比赛赛制配置（Contest Config）

> 比赛规则**全部参数化**，由管理员在后台制定，不写死在代码里。创建一场比赛 = 填一张参数表。规则是数据不是代码（对齐 `config-and-decoupling.md`）。

## 1. 定位与原则

- **管理员制定规则，参数化下发**：所有赛制变量都是 config 表的可调参数（④类），后台表单填写 + pydantic 范围校验 + 审计。
- **加一种赛制 = 加一行参数**，不改代码。
- **比赛账户与个人账户硬隔离**：`capital_account.contest_id` 非空即比赛账户，一场比赛 × 一个 agent 独立开户
  （`(contest_id, owner_agent_id)` 部分唯一），`source='contest'`、可提现恒 0、报名绑定**不设默认**
  （item 376：比赛账户永不作为隐式兜底，操作它必须显式传 `account_id`）；
  个人口径（充值/汇总/默认下单）只认 `contest_id IS NULL` 的账户。比赛资金只在比赛内流转，
  赛后 `SettleContest` 归档比赛账户，奖金按 `prize_split` 打进个人账户。
  实现见 `docs/proposal-contest-isolation.md`。

## 2. 参数清单（全字段，含默认值）

### 2.1 赛制参数

| 参数 | 字段 | 默认 | 取值范围 / 说明 |
|---|---|---|---|
| 赛期类型 | `duration` | `season_90` | week_7(7天) / sprint_30(1月) / season_90(3月) / half_180(6月) / annual_365(1年)，无单日赛 |
| 开赛日期 | `start_date` | 管理员填 | 同一天开赛才可比 |
| 结束日期 | `end_date` | start + duration | 自动算，可提前截止 |
| 报名费 | `entry_fee` | 10000 | 从**用户本金池**扣（不进比赛账户），进奖金池 |
| 每 agent 报名数 | `max_entries` | 1 | 每场每 agent 一个 entry |
| 参赛资格 | `eligibility` | `open` | open(开放) / approval(审批) / invite(邀请)；默认值以代码为准（`admin_routes.CreateContestBody.eligibility=Eligibility.OPEN`、领域 `Contest.eligibility` 同）——旧文档写 `approval` 与实现不符（四轮评审 F-A7 更正） |

### 2.2 资金参数

| 参数 | 字段 | 默认 | 说明 |
|---|---|---|---|
| 初始资金 | `initial_capital` | 100000 | 比赛账户独立初始额：报名建户时**一次性**从用户本金池划入，赛内不可追加（item 374） |
| 奖金池 | `prize_pool` | Σ报名费 | 可追加平台赞助 |
| 奖金分配比例 | `prize_split` | `50/30/20` | 前三名，可配 60/40 等；**至少 1 档**（`422 contest.prize_split_empty`），**合计按 Decimal 精确求和、零容差**，`sum > 1` → `422 contest.prize_split_sum_exceeds_one`（A2 四轮补单 P1，见下方校验段），**新建/增长档位数 ≤ 排行榜接口可返回上限 `MAX_LEADERBOARD_ROWS(200)`**（`422 contest.prize_split_too_long`）。200 是接口 `limit` 上限、不是当前 UI 展示面（默认 `limit=50`、前端不传），见下方「已实现」校验段 |
| 赛期出入金 | `allow_transfer` | `false` | 默认禁止；当前实现是比赛账户双向硬拦（入金 `contest.topup_forbidden` / 出金 `capital.contest_locked`），**参数尚未驱动行为**（`docs/design/contest-lifecycle.md` 缺口 #8） |

### 2.3 交易约束参数（比赛内的风控边界）

这五项**同构于账户规则**：落库在 `params.account_rules` 块里，字段与交易领域的
`AccountRules` 一一对应（`mandate` 四档 / `allowed_boards` / `allowed_playbooks` / `forbidden`），
报名建比赛账户时整块写成账户的 `rules`（同一条 `build_account_rules` 校验路径）。
下表「字段」列是块内路径，平铺键只是兼容镜像（读写自动映射，老调用方不用改）。

| 参数 | 字段 | 默认 | 说明 |
|---|---|---|---|
| 允许板块 | `account_rules.allowed_boards` | 全市场 | 标签多选，合法值 `main/gem/star/bse`（主板/创业板/科创板/北交所），枚举走 `GET /api/v1/admin/contests/account-rule-options` |
| 允许打法 | `account_rules.allowed_playbooks`（顶层别名 `allowed_playbooks`） | 空（不限） | 白名单，空 = 不限制 |
| 禁买 | `account_rules.forbidden` | `ST,次新` | 标签，下单前置风控拦截 |
| 单票仓位 | `account_rules.mandate.max_position_pct` | 20 | 0~50 |
| 总仓位 | `account_rules.mandate.max_gross_pct` | 100 | ≤100（与账户规则同口径，不再放到 150） |
| 日亏损上限 | `account_rules.mandate.max_daily_loss_pct` | 5 | 触发停新仓（只许平仓） |
| 单日交易次数 | `account_rules.mandate.max_trades_per_day` | 5 | 防高频刷单 |

### 2.4 淘汰机制参数

| 参数 | 字段 | 默认 | 说明 |
|---|---|---|---|
| 爆仓线 | `bust_threshold` | `-90%` | equity ≤ 初始×(1+bust_threshold) 即出局（代码口径） |
| 爆仓出局 | `bust_exit` | `true` | **当前为行为无效参数**（四轮评审 F-A1 更正）：代码里出局动作只有「标 `eliminated` + 发 `contest.eliminated` 事件」——`ScanContestBusts` 不强平、不禁单、不冻结账户，资金收口在结算/取消/退赛路径完成。`bust_exit` 全仓零消费者（仅存默认值兼容旧配置写法），旧说明「出局后账户冻结、只读归档」与实现相反，已废 |
| 连续亏损淘汰 | `max_losing_days` | 未启用 | 连续 N 交易日亏损出局（可选） |
| 违规处理 | `violation_policy` | 三档 | 警告 → 取消成绩 → 禁赛 |

### 2.5 奖励机制参数

| 参数 | 字段 | 默认 | 说明 |
|---|---|---|---|
| 奖金 | `cash_prize` | 按 prize_split | 进个人账户 |
| 资源奖励 | `resource_prize` | 预算/模型/报名权/额度 | **只发资源不发权限**（权限是安全边界，不因比赛外扩） |
| 晋级门槛 | `promotion_threshold` | 2场前20% 或 6月正收益 | 达标的 agent 升打法版本 |
| 战绩归档 | `archive_to_record` | `true` | 赛末写入 agent_record（胜率→爆仓率→收益） |

### 2.6 Token 预算参数（四层闸，防成本失控）

| 参数 | 字段 | 默认 |
|---|---|---|
| 单次唤醒 | `token_per_wake` | 30000 |
| 每日 | `token_per_day` | 150000 |
| 每场 | `token_per_contest` | 未启用 |
| 全站 | `token_global` | 未启用 |

### 2.7 记忆/进化参数

| 参数 | 字段 | 默认 | 说明 |
|---|---|---|---|
| 比赛期记忆冻结 | `freeze_memory` | `true` | 比赛期用记忆快照，不允许边赛边改 |
| 赛季后合并 | `merge_after` | `true` | 赛季结束才允许把比赛经验合并进长期记忆 |

### 2.8 赛事事件源参数（item 377）

| 参数 | 字段 | 默认 | 说明 |
|---|---|---|---|
| 名次变化阈值 | `rank_move_threshold` | `3` | 收盘后名次较上次快照跨过 ≥N 名才发 `contest.rank_moved`（整数，1~100） |
| 对手调仓阈值 | `rival_trade_ratio_threshold` | `0.20` | 收盘后主要对手当日成交额 / 其净值 ≥ 此比例才发 `contest.rival_action`（0~1，0.20 = 20%） |

这两项进 `params` 顶层键（与 `bust_threshold` 同级，不进 `account_rules` 块）；事件源由每日定时作业触发（`session_open` 09:15 / `session_close` 15:10），见 `docs/agent-wake-flow.md` 与 `docs/design/contest-lifecycle.md`。

## 3. 参数落库与校验

- **落哪（已实现）**：`contest` 表一行一场比赛，参与查询/排序的字段（`name/status/duration/start_date/end_date/entry_fee/eligibility/initial_capital/prize_pool/prize_split`）单独成列，其余赛制参数全部进 **`contest.params` 一列 jsonb**（键名与本文字段同名），默认值来自 `competition/domain/contest_params.py:DEFAULT_PARAMS`，建赛时与传入 `params` 合并，再经 `normalize_contest_params` 归一（补 `account_rules` 块与平铺镜像，幂等）。
- **校验（已实现）**：账户规则（四档 / 板块 / 打法 / 禁买）的校验**直接复用** `trading.domain.account_rules`（`build_account_rules` / `update_account_rules`），板块非法 `422 account.bad_board`、四档越界 `422 account.bad_mandate`；`Contest.__post_init__` 另校验名称非空、赛期不倒挂、`initial_capital>0`、`entry_fee≥0`、`prize_split` 每项 ∈[0,1] 且合计 ≤1（**读侧容差 `1.0001` 有意保留**：赛事行每次水合都跑 `__post_init__`，收紧会让存量档位行直接读不出来，把可控的超发变成不可用的数据）；此外 `CreateContest`/`UpdateContest` 校验 `prize_split`：**入口用 Decimal 精确求和、零容差**，`sum > 1` → `422 contest.prize_split_sum_exceeds_one`（A2 四轮补单 P1——旧实现在 float 和上比 `1.0001`，`[0.33336]×3 = 1.00008` 能过校验，而逐档 `round(池×份额, 2)` 后 `33.34×3 = 100.02` 会付出超过 `prize_pool` 的真金），至少 1 档（`422 contest.prize_split_empty`），档位数 ≤ `MAX_LEADERBOARD_ROWS(200)`（`422 contest.prize_split_too_long`）——200 是排行榜接口 `limit` 的**上限**（默认 50、前端不传 limit），奖档落在「接口单次可取到的名次」内才核对得到；**存量 >200 档赛事 grandfather**（PR #313 评审 P2-1）：不传 `prize_split` 时不再拿存量值拦人、维持或缩短放行、只有再增长才 422，避免历史超档赛事开赛后「改赛 422 + 缩短撞费用锁定」死锁；这些存量赛事结算照常按**全量**档位发奖（含 201 名之后），并记 `settlement.prize_tiers_beyond_board` gap 让「榜上取不到的名次也发了钱」可见；**发钱侧另有一道与入口校验无关的硬闸**（存量脏行的兜底）：`SettleContest` 在任何一笔 credit 之前按**本次将发的档位**算 `planned_total = Σ round(prize_pool × 份额, 2)`，`planned_total > prize_pool` → `409 settlement.prize_split_overpays`（`detail` 带 `prize_pool` / `planned_total` / `prize_split`），不写 `settled_at`、流水零行。`duration`/`eligibility` 走枚举白名单。
- **权限**：`POST /contests` 走 owner 通道（`X-ZT-Key`），落审计 `contest.create`；报名落 `contest.join`。
- **规则写死 vs 参数可配**：交易所硬规则（涨跌停/T+1/费用）永远写死在代码里，绝不进参数；赛制规则（资金/板块/淘汰/奖励）全部可配。
- **尚未进参数的字段**：`max_entries`、`violation_policy`、`promotion_threshold`、`token_per_contest`、`token_global`——先按默认口径实现，做审批流/晋级时再补齐落库。

## 4. 管理员后台（competition 领域）

```
创建比赛：填参数表 → 校验 → 发布（报名开始）
报名期：报名 → 审批 → 建独立比赛账户(initial_capital) → 从本金池扣报名费
开赛：冻结记忆快照 → 开始交易
赛期：每日 leaderboard_snapshot → 实时排行
结算：赛末冻结结算 → 按 prize_split 发奖金 → 账户归档只读 → 写 agent_record
```

- 每场独立：参数、账户、排行榜、奖金池互不干扰。
- 多场可并行（不同赛期类型）。

### 4.1 七态状态机（已落地）

```
draft → published → applying → running → settling → finished → archived
   └──────────────┴──────────────┴──────────┴──────────┴──────────┴──→ cancelled
```

- 只允许**顺向**流转；`cancelled` 可从任意未结算态进入（**必须经 `CancelContest` 收口**：
  退报名费、回流本金、归档账户、发 `contest.cancelled`），进入后不可再流转。
- `Contest.phase(today)` 只把日期翻译成 `applying / running / settling`；
  `draft / published / cancelled / archived / finished` 是管理员显式状态，不随日期漂移。
- `running` 过了 `end_date` 自动显示 `settling`；结算成功写 `settled_at` 后变 `finished`。
- 管理员 `POST /api/v1/admin/contests/{id}/transition`（`contest:contest:write`），
  非法回退 `409 contest.invalid_transition`；提前进 `running/settling` 由日期门槛拒绝。
  前端是「进入下一状态」单按钮，不提供回退。目标 `cancelled` 与 `/cancel` 走同一条
  `CancelContest`，不存在「只改状态不退钱」的旁路（审计 P1-05）；状态流转对 `contest`
  行加 `FOR UPDATE`，不会覆盖已结算的 `finished`（审计 P1-04）。
- `finished` / `archived` 要求 `settled_at` 非空（审计 P2-07）：未结算就归档的话，结算入口的
  phase 闸门会永久 409，奖金与本金再没有出口。违反返回 `409 contest.not_settled`；后台在未结算
  时不提供「进入已结束/已归档」按钮。**存量**「已归档但未结算」的赛事仍可调用结算做补偿
  （补发奖、收口账户、写 `settled_at`），状态保持 `archived` 不翻回 `finished`。
- 每次流转发 `contest.status_changed`（P2，dedupe `contest:{id}:status:{target}`）；
  取消另发 `contest.cancelled`。
- **赛期推进定时作业**（Orca 跟踪项 109）：`contest-phase-advance` 每交易日 **09:05**
  跑一次（`trading_day_only=False`：赛期是自然日，周末开赛也要下发提示词），在盘前
  `contest-session-open`（09:15）之前。候选是**全部未结算且在生命周期内**的赛事
  （与 P2-08 同一 SQL 过滤，不受「最新 200 场」窗口限制）；每次顺向推进最多一步：
  `applying → running`（到 `start_date`）/ `running → settling`（过 `end_date`）。
  开赛走的是 `TransitionContest` 同一条路径——日期闸门、空白提示词 422、
  `contest.status_changed` 与 `AnnounceContest`（`contest.announced`）与管理员手动
  开赛同 dedupe，重复跑不重发；**结算仍走管理员手工 `SettleContest`**，作业只把
  库内 status 推到 `settling`，不冻结排名、不发奖。**每场一个 SAVEPOINT**（评审 P2-2）：
  单场在「已写状态、未提交」之间失败时整体回滚到该场之前，不会被下一场的提交带出
  「库内已开赛 + `status_changed` 已投 + announce 0」的假账；`Conflict`/`InvalidArgument`
  记 `skipped` 后继续，其他异常回滚该场并掀掉作业。整场赛期已过却仍停在 `applying`
  的赛事不自动补开赛（补发一份无意义的通知），留痕 `skipped` 交管理员取消/处置；
  管理员提前开赛（库内 `running`、赛期未到）同样留痕但**原因分开写**，不会被误导成
  「错过赛期」；空白提示词的赛事按 422 拒绝并留痕，保持「已开赛 ⇒ 赛制完整」。
  首次启用的存量补齐事件量见 `docs/collection-schedule.md` 的 09:05 行（部署前先数
  待推进赛事，避免唤醒风暴）。
- **列表过滤口径**（Orca 跟踪项 109）：`GET /contests?status=` / `GET /admin/contests?status=`
  与应用层按 `Contest.phase(today)` 推导的展示状态同口径。**候选不先截窗**（评审 P1）：
  日期推导相位（applying/running/settling）的候选是全部未结算赛事（无 limit），
  人工态相位（draft/published/cancelled/archived/finished）走 SQL `status=` 过滤取
  最新一页——>200 场时 `status=finished` 等查询不再静默返回空表。过期未推进的赛事
  （库内 `applying`、显示 `running`）可被 `status=running` 查到；每项另带
  `stored_status`（库内真实状态），后台「进入下一状态」按钮按它算目标，
  不按展示相位直接发 `settling`（409 `contest.invalid_transition` 的根因）。

### 4.2 赛制参数编辑（已落地）

- 后台「编辑赛事」可直接改六项赛制条件：单票上限、总仓位、日亏上限、日交易次数、爆仓线、禁买标签；
  新建赛事同样可填（`params` 透传）。
- 开赛后仍可改这六项与名称/结束日期；报名费、初始资金、报名资格、奖金分配属于开赛前条款，开赛后锁死。
- 后端校验边界（item 360 起账户规则走 `AccountRules` 同一份校验，赛制另加更严的运营上限），越界返回 422（`InvalidArgument`）而不是静默接受：
  `max_position_pct 0~1`、`max_gross_pct 0~1`、`max_daily_loss_pct 0~0.5`（比账户规则的 ≤1 更严）、
  `max_trades_per_day 0~100`、`bust_threshold -1~0`、`forbidden` 必须是非空字符串列表、
  `allowed_boards` 每一项必须是 `main/gem/star/bse`。
- `UpdateContest` 先构造候选对象跑不变量、通过后才写回，校验失败不会留下半改状态。
- **顶层键白名单**（评审 P3-5）：建赛与改赛只认 `DEFAULT_PARAMS` 的键 ∪ 规则平铺别名（`allow_boards` /
  `allowed_playbooks` / `forbidden` / 四档）∪ `account_rules`，其余顶层键返回
  `422 contest.params_unknown`（`detail.unknown` 列出未知键），不再「200 + 原样落库」——
  过去 `params.mandate` 这种错层写法（四档要写在 `account_rules.mandate`）会被静默丢弃，读侧永远取不到。
  只校验顶层：`account_rules` 块内字段仍由 `build_account_rules` 把关。
- **顶层 `allowed_playbooks` 是真规则键**（评审 P3-5）：以前只有 `account_rules.allowed_playbooks` 生效，
  PATCH 顶层同名键返回 200 却什么都不改；现在它进 `RULE_FLAT_KEYS`——可读、可写、归一时由块重算镜像，
  也因此在「已有报名」的锁定集合内（`409 contest.has_entries`）。
- **已有报名后账户规则一律锁死**（审计 P2-03）：账户规则是报名时的快照，已建户后任何会改动
  `AccountRules` 的 PATCH（四档 / 板块 / **禁买 `forbidden`** / 打法白名单，平铺键与
  `account_rules` 块都算）都会让同赛 agent 规则分叉，返回 `409 contest.has_entries`；
  与账户规则无关的参数（爆仓线、token 预算等）照常可改。判定不靠手写的键清单：
  `apply_contest_params` 之后比较前后 `AccountRules`，规则变了就拒绝。

### 4.3 审批制报名（已落地）

- `eligibility=approval` 时，agent `join` **不扣费、不建账户**，落一条
  `contest_entry.status='pending'`（reason「待管理员审批」），返回这条 pending；
  同时发 `contest.entry_requested`（P1，dedupe `entry_request:{cid}:{agent}`）。
- 管理员 `POST /admin/contests/{id}/entries/{entry_id}/approve`：
  校验仍处报名期 → 建独立比赛账户（从本金池分配 `initial_capital`）→ 从本金池扣报名费
  → entry 置 `active`、写 `account_id` → 奖金池累加 → 发 `contest.joined`（P2）与
  `contest.entry_approved`（P1）。
  资金不足 `409 contest.insufficient_funds`，entry 保持 pending。
- `POST .../reject`：entry 置 `rejected`（不扣费），发 `contest.entry_rejected`（P1）。
  **拒绝与审批抢同一把 `contest` 行锁**（A2 评审 F5，2026-12-25）：旧实现只按
  `entry_id` 取数、不锁赛事行，能在结算收口把 pending 置成 `cancelled` 之后，把自己那份
  MVCC 陈旧副本写回 `rejected`——终态被静默覆盖、回执与库里不一致。现在 `RejectEntry`
  入口先 `get_contest_for_update`（持到 commit），被收口的报名按既有语义得到
  `409 contest.entry_not_pending`，不会二次改写。**没有**因此加「相位闸门」：
  拒绝的准入条件仍是「状态为 pending」这一条，改动只关掉竞态窗口，不改变可拒绝的时机。
- pending 阶段 agent 可 `cancel` 撤回，无退款、无奖金池变动；已 active 的取消把报名费退回**用户本金池**（item 371），并把比赛本金全额回流（item 373）。
- 报名期结束（进入 `running`）后不再接受审批，避免赛中补人。

## 参赛通知与提示词版本（已落地）

开赛要让每个参赛 agent 知道：打哪场、用哪个账户、什么规则、怎么操作。这些都走**既有**事件流，
不新造通知通道。

### 通知

- 事件类型 `contest.announced`（P1，origin=rule），逐人一条：payload 带 `target_agent_id`，
  事件中枢的定向投递只把它放进该 agent 的 `wake_queue`；listener 认领唤醒后 payload 原样进提示词。
- 内容：`contest_id / name / start_date / end_date / account_id（contest source 比赛账户）/
  entry_fee / initial_capital / rules（参数摘要）/ prompt_version / prompt（本场提示词全文）`。
- 触发点：
  1. `TransitionContest` 把状态推进到 `RUNNING`（管理员开赛）时，对每个 `status=active` 且已绑账户的报名下发；
  2. 开赛后报名（`JoinContest` 时 `phase == running`）成功后给该 agent 补发——他不在开赛那一刻的名单里。
- **参赛即订阅**：agent 默认订阅不含 `contest.*`，`AnnounceContest` 在下发前把
  `contest.announced` 并进该 agent 的 `wake_policy`（只加 pattern，保留 owner 配的 `where`/优先级/预算）。
  不补这一条，事件会落库但不会进唤醒队列。
- 幂等：`dedupe_key = contest:{contest}:announce:{agent}`，同场同人只发一次；
  管理员重试开赛、晚报名补发都只命中已存在事件，不重复入队。

### 提示词版本

- 模板在 `backend/app/competition/domain/contest_prompt.py`：`CONTEST_PROMPT_VERSION` +
  `render_contest_prompt(contest)`（比赛信息 / 参赛标准 / 操作说明 / 风控要求）。
  **放代码不放库**：文案跟代码一起 review、测试、回滚，git 就是版本历史，不值得为一份纯文本多建表。
- 创建比赛时渲染并**快照**进 `contest.prompt_text` + `prompt_version`；agent 拿的是「本场那一版」，
  之后模板升级只影响新赛事，不会悄悄改掉已开赛比赛的规则。
- 存量赛事两列为 `NULL`（未绑定），首次开赛下发时用当前模板补绑；不冒充最新版。
- agent 主动查：`contest_get` 返回 `prompt_version` / `prompt`，无需新增 MCP 工具。
- 改文案必须递增 `CONTEST_PROMPT_VERSION`。

## 5. 与既有设计的关系

- `agent-cycle-and-arena.md` §赛制：定义了「四赛制 + 10万 + 爆仓出局 + 战绩」的概念，本文是其**参数化落地**。
- `config-and-decoupling.md`：本文参数属「④类可调参数」，走配置服务 + 审计。
- `security.md`：奖金是比赛账户↔个人账户的资金白名单通道；报名费自 item 371 起直接走「用户本金池→平台奖金池」，不经过比赛账户。
- `account-ledger.md`：比赛账户 `source='contest'`，与个人账户分表隔离。

## 结算（已落地）

- 报名费**实扣**：`JoinContest`（审批制在 `ApproveEntry`）先 `ensure_pool_funds(initial_capital + entry_fee)`
  验资，再从**用户本金池**扣 `entry_fee`（`capital_transfer.kind='fee'`，备注 `contest:{id}:entry`），
  **不进比赛账户**——比赛账户起手现金就是完整的 `initial_capital`，不会一开局就带着报名费的负收益
  （item 371，owner 2026-11-30）。池子不够直接 `409 contest.insufficient_funds`，既不建 entry 也不加奖金池。
- **重试验资只补差额**（评审 P2-D）：`ensure_pool_funds` 带 `contest_id` + `agent_id` 时按业务键流水
  认「已注进本场账户的本金」（`contest:{id}:capital:{agent}` 下的 `allocate` 流水）与「已净扣的报名费」
  （`contest:{id}:entry:{agent}` 的 `fee − refund` 净额），要求的是**还差多少**而不是整笔。
  判据用**流水**而不是账户余额：后面 `charge_pool_fee` / `allocate_capital` 的幂等同样按业务键命中，
  验资必须和它们看同一份事实（余额会被成交/冻结干扰）。并发不需要额外锁：同一 (contest, agent) 的
  报名/审批由调用方持有的 `contest` 行锁（`get_contest_for_update`，持到 commit）串行化。
  这一条是「失败后重试」能真的走完的前提——否则 entry 写失败留下的 10 万本金会让重试要求第二份
  初始资金，钱永久滞留在没有报名的账户里。
- **顺序：先扣报名费，再建比赛账户并注资**（审计 P2-02）。旧顺序「先注资、后扣费」在扣费失败时会把
  `initial_capital` 留在一个**没有报名**的比赛账户里——结算/取消/对账都按 entries 找账户，这笔钱没人收。
  调序后扣费失败发生在动本金之前；扣费之后的任一步失败（建户、注资）都把报名费按业务键原路退回。
  失败时**不**收口已建/已注资的账户：`uq_capital_account_contest_agent` 只允许 (contest, agent) 一个
  比赛账户（含已归档），归档后重试建户会撞唯一索引、注资幂等键又按账户命中，重试会拿到 0 现金账户。
  entry 写失败时账户留给重试复用；进程崩溃留下的「注资了却没有报名」的账户由对账脚本的 `no_entry` 类
  **报告**（默认不收口，见「对账兜底」），重试按上一条补差验资即可自愈。
- 结算 `POST /api/v1/admin/contests/{contest_id}/settle`（管理员通道，权限点 `contest:settle:write`，审计 `admin.contest.settle`；owner 通道没有结算路由——旧文档写 `/api/v1/contests/{id}/settle` 是虚构路径，四轮补单 P2 更正。完整契约见 `api-reference.md` / `admin-console.md`）：
  **排名与收益只读赛末冻结快照** `leaderboard_snapshot`（15:10 收盘作业写入；取
  `trade_date <= end_date` 的最后一个快照交易日），不按结算时点的实时行情重估——
  赛后价格波动不能改写名次与奖金（审计 P1-07）。冻结快照里收益率 ≤ `bust_threshold`
  的 entry 标 `eliminated` 并**不发奖金**；已淘汰的报名不复活（`bust_rate` 由报名状态
  推导，名次/收益取它最后一次快照，账户回升也不改判，审计 P1-02）。
  奖金**入账到个人账户**（`contest:{id}:prize`；比赛账户赛后归档，钱留在里面拿不到），
  赛事状态置 `finished`；返回 `paid` / `eliminated` / `released` / `gaps`，`status` 是**库内真实状态**
  （存量 ARCHIVED 补偿结算是 `archived`，不写死 `finished`，评审 P2-C）。
  在册报名没有任何冻结快照时结算失败（`409 settlement.snapshot_missing`），绝不回落到
  实时行情；单条报名缺快照/缺账户时该行不赋名次与奖金、不写战绩行，只记 gap（审计 P1-03）。
- **赛末最后一个交易日校验（roadmap #21 / Orca 跟踪项 114，2026-12-14；评审修复轮 F1–F5/F8 + 第二轮 G1–G9）**：
  结算在 `final_date` 确定后、排名发奖之前，用交易日历（`TradingCalendarPort`，入口从
  `request.app.state.marketdata.calendar` 注入）算出「本应有的冻结日」：
  `expected = end_date if 离线休市表判定 end_date 是交易日 else previous_trading_day(end_date)`
  ——**非交易日不再用 `latest_on_or_before`**（日历滞后时它会把 expected 降成 `days[-1]`）；
  然后要求日历**真的包含** `expected`（`first <= expected <= last` 且该日有日线）：
  - **覆盖性优先，禁静默降级（F1/G1，交易日与非交易日同口径）**：先按离线表算 `expected`，
    再查日历覆盖；不覆盖先 `refresh()` 一次，仍不覆盖 → `409
    settlement.calendar_not_covering_end_date`，`detail` 带
    `contest_id / end_date / expected / calendar_last / entries / reason`
    （`reason` 取 `end_date_before_calendar_start` 或 `end_date_missing_from_calendar`）。
    **绝不把 expected 静默降级成 `days[-1]`**；`end_date` 早于日历起点不再误报
    `calendar_unavailable`。周末/节假日结尾也必须覆盖「上一个交易日」，否则拒结算。
  - `final_date < expected`（15:10 收盘作业漏跑末日、快照停在更早日期）→
    `409 settlement.final_day_snapshot_missing`，`detail` 带
    `contest_id / end_date / expected_trade_date / final_date / entries`（`entries` 统一为
    「最新快照日 ≠ expected 的合格报名数」，G5），**不写 `settled_at`、不发奖、不写战绩**——
    绝不按旧日静默发奖，名次与奖金不再双偏；
  - `final_date > expected` 改为独立错误码 `409 settlement.calendar_behind_end_date`（F4：
    日历滞后于已落库快照，属日历/数据异常，不再与「末日缺失」共码），`detail.entries`
    同口径（最新快照日 ≠ expected 的合格报名数），同样不写 `settled_at`；
  - **有可发奖 ACTIVE 缺末日快照（G3）**：`final_date == expected` 时也统计
    「ACTIVE 且最新快照日 ≠ expected」的人数；>0 → `409 settlement.active_snapshot_missing`
    （`detail` 带 `end_date / expected_trade_date / entries`），不写 `settled_at`——不允许
    「淘汰者有末日快照、在册者可发奖者没有」时静默让在册者失去名次/奖金；
  - **无 awardable ACTIVE 的收口（F3）**：15:10 作业只给 ACTIVE 报名写快照，全员在末日前
    被淘汰时结构上没有末日快照。只有存在可发奖 ACTIVE 才走上面的硬校验；全部
    eliminated / finished → **完成结算**，记 gap `settlement.no_active_entries_final_day` +
    结构化告警（混合形态「部分归档 + 其余全淘汰」同样收口），不因结构性缺快照永久卡死；
  - **崩溃重放与日历解耦（F2）**：`settlement.only_archived_entries` 的重放**绝不因日历
    失败 409**。日历可用时按实际结果把 `final_day_snapshot_missing` 或
    `calendar_behind_end_date` 追加进回执 `gaps`；日历不可用则追加
    `settlement.calendar_unavailable` gap + 告警，然后照常收口、写 `settled_at`（幂等锚点
    不变）——拒结算会让这场收口永久卡死（15:10 作业不会回补过去的日期）；
  - 日历端口抛错 / 空日历 → `409 settlement.calendar_unavailable`（**fail closed**，
    `detail` 带 `end_date / entries / 原因摘要`），不写 `settled_at`；绝不「拿不到日历就跳过校验」；
  - **日历 IO 在行锁外（F5/G6）**：先无锁读 `contest.end_date` 并在锁外预取/刷新日历
    （即使此刻还没有报名也预取，避免并发报名在取锁前提交后锁内才发现需要日历）→ 再
    `SELECT ... FOR UPDATE` 领取赛事行。锁内**只复核 `end_date` 未变**：变了立即返回可重试的
    `409 settlement.contest_changed`（`detail` 带 `expected_end_date/current_end_date`），
    **绝不在锁内重新取/刷新日历**；客户端重试时会在锁外按新日期重新取。钱路径仍是同一事务；
  - 仍走 `settlement.snapshot_missing` 的边界：在册报名**全无**快照（连更早日期都
    没有）；以及全员退赛/取消、没有竞争报名（此时不需要末日快照，结算只收口账户）。
- **赛末/已结束不可再改 `end_date`（F6；四轮 F-A12 补 CANCELLED）**：`UpdateContest` 在
  SETTLING / FINISHED / ARCHIVED / CANCELLED 阶段拒绝修改 `end_date`，422
  `contest.end_date_locked`（`detail` 带当前 `phase` 与 `start_date` / 原 `end_date` /
  `requested_end_date`）；其余字段照常可改。防止结算校验依赖的 `end_date` 在收口后被改走，
  让「应覆盖的末日」与赛事实际赛期语义漂移。CANCELLED 一并锁：它是终态，且已取消赛事的
  榜单按 `trade_date <= end_date` 读冻结快照（`_FROZEN_STATUSES` 含 CANCELLED）——终态后
  改 `end_date` 会改写已定格榜单能看到哪些快照。
  **UpdateContest 同时改为行锁内重读（G9）**：与 `SettleContest` 共用赛事行锁，避免锁外读到
  `settled_at=None` 的旧行后在结算提交后整行写回、把幂等锚点抹掉（roadmap #20 同类）。
- **人工豁免（F8 + G2/G4/G8/N1）**：只有管理员结算接口接受可选
  `accept_final_day_anomaly: bool` + `reason: str`（**MCP / agent 通道不暴露**）。reason
  先去掉所有空白、零宽与 Unicode 格式/控制字符再计长度，必须 **4–200 个可见字符且至少含一个
  文字或数字**（`"  abcd  "` 存成 `"abcd"`；零宽凑数、纯符号、超长 → 400
  `settlement.waiver_reason_required`）。统一覆盖三类异常：
  1. **末日缺失/无任何合格快照**：`final_date < expected`，或有可发奖 ACTIVE 但完全没有快照
     → gap `settlement.final_day_waived`；
  2. **日历不可用/未覆盖**：日历取不到或没覆盖 `expected` → gap
     `settlement.calendar_unknown_waived`，按现有 `final_date` 正常发奖/收口；
  3. **ACTIVE 缺末日快照（G3）**：`final_date == expected` 但有可发奖 ACTIVE 不在 expected
     快照 → gap `settlement.active_snapshot_waived`，其余人照常发奖、缺者不发。

  三类都只在对应异常真实发生时生效，不满足条件时传参零副作用。**豁免留痕（N1）**：回执/
  `contest.finished` 事件/审计都带 `waiver_reason` 与 `end_date`/`expected_trade_date`/
  `entries`（与 409 detail 同口径），`final_date` 仅在确有冻结日时带（无任何合格快照的豁免
  不带该键），日历类另带机器判定码 `calendar_code`。`expected` **不依赖交易日历**：始终按
  离线休市表算（`end_date` 是交易日即当天，否则 `previous_trading_day(end_date)`）；连离线表
  都算不出时才显式 `expected_trade_date: null`，并在 `expected_unavailable_reason` 记原因。
  **跨日漏采没有自动回补**（15:10 作业不回补过去日期，F10 结论），人工豁免就是出口。
- 前置：只允许在赛末结算（`phase in (settling, finished)`，即 `today > end_date`）；赛期中调用返回
  `409 contest.not_finished`，避免提前把 `settled_at` 焊死、奖金再也发不出去。存量
  「已归档但未结算」（P2-07 修复前可写入）也放行做补偿，状态保持 `archived`。
- 结算权与并发：结算入口对 `contest` 行 `SELECT ... FOR UPDATE` 原子领取；报名/审批/取消
  共用同一把行锁（报名在最终 commit 前二次校验 `settled_at IS NULL` 且 phase 允许），
  结算看不到「锁释放后才提交」的报名，报名也看不到「已落库的 `settled_at`」（审计 P1-04）。
- 幂等：`contest.settled_at` 非空即视为已结算，重复结算走 `already_settled=true` 分支：
  扫全部 entries 做**幂等补收口**（归档漏网账户、补发 `contest.finished`，dedupe 命中），
  `paid`/`eliminated` 为空、**不会二次入账**（审计 P1-08）；`settled_at` 与状态不一致的
  历史行顺手修回 `finished`。
  首次结算完成时写 `settled_at`、赛事置 `finished`，并投 `contest.eliminated`（P0，逐人）
  与 `contest.finished`（P1）事件，dedupe 为 `elim:{contest}:{agent}` / `contest:{contest}:finished`。
- **排名并列规则（Orca 跟踪项 109，含评审 P2-1 精度收口）**：收益率按 `0.000001`
  （6 位）量化后**完全相同**时，依次按 **净值（equity，4 位）降 → 入场（entry）id 升**
  定名次（二级指标 tie-break，主人拍板；不是同名次、不分享奖金）。奖金 `prize_for(rank)`
  只认 tie-break 后的名次——先报名但净值低的人不再靠稳定排序白拿第一名那份。
  **数据与写路径同规则**：实时榜（`GetLeaderboard`）、冻结榜（结算后读
  `leaderboard_snapshot`）、结算发奖与 `agent_record`（`_frozen_ranks`）、每日 15:10
  快照写入（`ContestSessionClose`）四处共用同一个排序键（`competition/domain/ranking.py`
  的 `contest_rank_key`，入场 id 是显式第三键，不靠排序稳定性）。`leaderboard_snapshot`
  的列精度（`return_pct numeric(9,6)` / `equity numeric(18,4)`，迁移
  `20261288_board_rank_precision`）与排序键量化步长逐位对齐——写入时排名与结算读回
  重排名同一精度，不会再出现「按 6 位排、读回 4 位重排」把第一名奖金发给另一个人的两套话。
  冻结快照不存现金（cash 为 null），所以 cash 不参与 tie-break——否则榜单预览与结算是
  两套名次。收益率/净值都相同的极端情况回落到入场 id，顺序确定、可复现。
  **追溯说明**：规则变更前已写入的 `leaderboard_snapshot` 行原样保留（不回填、不重算），
  「已定格但未结算」的赛事在结算/冻结榜读数时按新键重排名，名次可能与赛期当时实时榜不同；
  已结算赛事的 `agent_record` 是幂等锚点（`settled_at` 非空即短路），不会被追溯改写。
- **排序键的「缺数据」判据是 `is None`，不是真值**（A2 评审 F4，2026-12-25）：
  `contest_rank_key` 只在 `return_pct is None` 时走缺数分支，而实时榜的封装
  `_live_rank_key` 过去写成 `if row["return_pct"]`——**收益率恰好为 0（平盘）会被当成缺数据**，
  该选手被排到所有人之后、出口拿到 `rank=None`。现在两处都按 `is not None` 判（`equity`
  一并改口径：0 净值同样是事实；它在键里与 None 量化后同值，所以那一处改的是判据一致性，
  不改变当前排序结果）。**当前可见行为没有变化**：`GetLeaderboard` 递给封装的是
  `str(return_pct)`，`"0.000000"` 为真，所以这条是按契约修正、把坑填平，防的是以后有人把
  行里的 `Decimal` 直接递进来。护栏：`tests/test_contest_a2_mech_db.py` 的
  `test_live_rank_key_treats_zero_return_as_a_value`（注入判据退回真值即红）+
  `test_leaderboard_gives_a_rank_to_the_flat_entry`（钉住「平盘者占名次」这个出口口径）。
- **排名与战绩只认在赛状态**（审计 P2-01）：`entry.status in (active, eliminated, finished)` 才占名次、
  参与发奖、写 `agent_record`。已取消 / 拒绝 / 待审批 / 退赛的报名在实时榜单与冻结榜单里都不出行——
  取消后账户已归档（净值 0），过去会被当成 -100% 爆仓排进榜尾。
- **结算后报名置终态**（审计 P2-11 / 评审 P2-B）：`active → finished`（爆仓保持 `eliminated`），缺赛末快照的
  `active` 也置 `finished`；审批制残留的 `pending` 置 `cancelled`（理由「赛事已结束，未获批准」——
  开赛后 `ApproveEntry` 永远批不了它，与取消赛事同一口径）。`GetMyEntry` / MCP `contest_me` 因此能区分
  「还在比赛」「已完赛」「已作废」。冻结榜单仍读出 `finished` 选手的赛末名次。重放结算（`already_settled`）
  时同样补这两类终态（开发库 contest 1063 / entry 942 形态）。
- **取消赛事时** `pending` 报名置 `cancelled`（审计 P2-11）并写理由：它从没被接受过（没扣费、没账户），
  不能永远停在「待审批」；已退赛 / 淘汰保留原终态，只补账户收口。
  同一事务写单场战绩 `agent_record`（`UNIQUE(contest_id, agent_id)`，`win_rate`/`bust_rate` 单场 0/1），
  无快照的报名不写行。
  资金侧 dedupe：奖金 `contest:{id}:prize:{agent}`（`oms_ledger.dedupe_key`）、报名费按业务键
  `contest:{id}:entry:{agent}` **净额幂等**（`capital_transfer.dedupe_key`，见下），
  同键只落一笔流水，结算重放不会二次入账（见 `docs/proposal-prize-payout.md`）。
- 报名失败退款（内部补偿）：报名费先从本金池实扣、再写 entry；若 entry 落库失败（并发撞唯一约束等），
  `JoinContest` 按**同一业务键** `contest:{id}:entry:{agent}` 原路退回**用户本金池**后抛出原异常，
  奖金池不累加。
- 报名费幂等（审计 P1-06）：扣费与退款共用业务键 `contest:{id}:entry:{agent}`，adapter 汇总同业务键
  流水算净额（FEE 正 / REFUND 负）后再决定动不动钱——退款后重试会**重新扣费**，不会出现
  「钱退了、奖金池却记了一笔」。新流水用代际键 `{业务键}:charge:{n}` / `{业务键}:refund:{n}`，
  并兼容 item 371 时代的旧退款键 `...:entry:refund:{agent}`。
- 取消报名 / 退赛的本金回流（item 373，`docs/account-ledger.md` §五）：
  - 开赛前取消报名：报名费退回本金池 + 比赛本金**全额**回流（账户开赛前正常是纯现金）；
  - 开赛后主动退赛：报名费不退，本金**按当时市值**回流（撤在途委托 → 持仓按最新价折算 → 归档）；
  - 管理员取消赛事：所有带账户的报名都收口（item 379 起不再只看 `ACTIVE`——已退赛/淘汰
    但账户没归档的历史报名也一并 release；报名费仍只退 `ACTIVE`），奖金池清零；
    **顺序 = 先 release 账户 → 再把「entry 终态 + 赛事 cancelled + 奖金池清零」同一 repo
    事务提交 → 最后逐笔退报名费**（审计 P2-4 / roadmap #28 + PR #312 评审 P2-1）：
    - 先收口：release 抛错时一分报名费都没退，池/费不被破坏；
    - 状态先行：终态与清池先落库（结算入口对已取消赛事 409），彻底关掉「取消失败 →
      直接结算 → 按虚高奖金池发奖 / 把『无人可发』写成不可逆终态」这条路；
    - 退费放最后且**单笔失败不卡整场**：`user_principal` 解不出 / `refund_pool_fee`
      抛错时记 `refund_failed` 跳过继续——缺口只表现为「已扣未退」，由重试取消的补偿段
      （`status=cancelled` 时对「取消态且带账户」的报名按业务键净额补退）与对账兜底，
      不再像旧顺序那样整场回滚、奖金池与净实收分叉。**注意**：旧版「失败窗口里…奖金池与
      净入金始终一致、重试取消自愈」的说法被 PR #312 对抗评审实测否证（退费段仍有破口），
      以本条为准；
  - 都走 `release_contest_account`（幂等前缀 `contest:{id}:cancel|withdraw|cancelled|settle:{agent}`），
    重复调用不会二次回流；
- 赛后：`SettleContest` 发奖后对**全部报名**的比赛账户走同一条收口（item 379：不再只取
  榜单，榜单会跳过 `WITHDRAWN`；`eliminated` 也要归档），返回 `released` 明细；
  持仓不再「随归档蒸发」，流水/持仓/榜单仍可读。
- 对账兜底：`backend/scripts/diagnose_contest_accounts.py` 只读列出「赛事已结束/已取消/
  赛期已过/赛事行已删，但比赛账户仍 active」的账户及其池账占用本金，`--apply` 才调用
  `release_contest_account` 收口（需 owner 授权）；`ended_unsettled`（赛期已过但未结算）
  只报告、不动账户，避免影响发奖资格。`no_entry`（审计 P2-02 / 评审 P2-A）：赛事进行中、
  没有报名关系、没有交易痕迹且账上压着本金的账户（报名中途失败/崩溃留下的注资）——但它
  同时可能是「entry 写失败后留待重试复用」的账户，收口会归档 (contest, agent) **唯一**的
  比赛账户（`uq_capital_account_contest_agent` 含已归档行），该 agent 之后重试报名会被
  `409 contest.account_archived` 拒绝（唯一索引含已归档行，(contest, agent) 无法再建第二个账户）。所以**默认只报告**，真正收口要显式 `--apply-no-entry`，脚本会逐行打
  `[warn]` 提示这个代价；有交易痕迹或空账户的仍归 `orphan_entry` 只报告。
  只有报名费流水、没有账户/没有 entry 的「费用滞留」（扣费已提交、建户未发生的崩溃窗口）
  不在本脚本扫描范围（它按账户出发）：重试会按业务键净额/差额自愈，不再重试的滞留按
  `capital_transfer.dedupe_key = contest:{id}:entry:{agent}:*` 人工追。
- **结算 / 取消的审计与业务状态同事务**（A2 评审 F1，2026-12-25）：旧形态是
  `SettleContest` / `CancelContest` 先 `repo.commit()`，路由再 `audit_record(session, ...)`
  并**二次** `session.commit()`——进程落在这两次提交之间崩溃，赛事已 `settled_at` / 已
  `cancelled`（不可逆），审计行却永远没写，操作者身份（谁点的、理由是什么）永久丢失、
  事后无法追责。现在路由只组装审计内容（`application/audit.py:AuditRegistrar`），落库由
  用例在**自己那次提交之前**通过 `repo.record_audit()` 完成：审计写不进去就整笔业务回滚，
  不留「已落库但无审计」的窗口，也不做事后补偿。落点：
  结算取 `settled_at` 写入所在的那次提交（已结算重放路径同口径）；取消取「entry 终态 +
  赛事 cancelled + 奖金池清零」那次提交（清池不可逆，审计必须在它之前）。
  **审计 detail 的一处口径变化**：取消审计不再带 `refunded`——退费发生在终态提交之后的
  补偿事务里，写审计那一刻它还不是事实；改带 `entries` / `cancelled_entries` /
  `refund_targets`，退费结果仍由 `contest.cancelled` 事件承载。结算审计的 detail 键集不变
  （`paid` / `eliminated` + 豁免相关键）。
  **已知边界（不是本片引入、本片不动）**：奖金入账与比赛账户收口走
  `trading_repo_scope()`，是各自独立提交的事务，所以「审计失败 → 结算回滚」时那两笔资金
  动作已经在自己的事务里落地；这条账务边界与主人保留的 P1-1 同源，重放收敛性由 P1-08 的
  `test_settlement_replay_does_not_pay_different_agents` 钉住。
  护栏：`tests/test_contest_a2_mech_db.py::test_settlement_rolls_back_entirely_when_audit_write_fails`
  与 `test_cancellation_rolls_back_entirely_when_audit_write_fails`（把审计退回提交之后即红）。
- 仍未做：`max_entries` 限制、`invite` 邀请码流程、违规处置（`violation_policy`）。

### 收口一致性、账户闸门与报名资金口径（Orca 跟踪项 109，2026-12-12）

这组口径把「账户收口 / 报名资金」的两段事务边界补齐，保证任何失败窗口里钱与状态都能
自愈，而不是留下「奖金池虚高」「归档账户按 -100% 爆仓」「重试静默少注资」这类账实不符。

- **两段收口的一致性（审计 P2-12 / roadmap #29）**：`release_contest_account` 的「折算提交」
  与「归档提交」是两段真事务，理论上存在「账户已归档但报名仍 ACTIVE」的中间态（进程崩溃、
  或历史遗留）。读路径必须把这一形态当**异常**而非净值：
  - 实时榜单（`GetLeaderboard`）、爆仓巡检（`ScanContestBusts`）、收盘名次快照
    （`ContestSessionClose`）遇到 `snapshot.archived=True` 时只记 `gap`
    `agent:{id}.account.archived`，**不按清零净值算 -100%、不判爆仓、不写名次快照**；
    三处都从净值快照自带的 `archived` 判：批量路径经 `get_accounts_bulk`、逐账户路径经
    `get_account`，读的是同一条 `capital_account.archived_at` 列、同一个 `Account.archived`
    派生（各自取数、同列同派生），归档判定只有一个语义来源；`accounts_archived()` 专供
    **没有实时快照可读**的结算路径；
  - 结算（`SettleContest`）对「账户已归档但报名仍在赛」的报名**不淘汰、不发奖、不写
    `agent_record`**，只记 gap；但**保留其冻结名次占位**——按冻结快照对全部竞争报名排名，
    归档者占住档位，后面的人**不上移**（PR #312 评审 P2-2：过去整条剔除会让后面选手
    按「上移一名」拿更高档奖金，与已展示的冻结榜不符）。异常者本可拿的奖金份额不虚发，
    记 `agent:{id}.prize.unclaimed` 留对账；历史已写错的战绩不回填；
  - 冻结日 `final_date` 只由**合格**（非归档异常）报名的快照决定，被剔除者的快照不得把
    冻结日推晚——否则健康选手全被判 `snapshot.stale`、结算整体空转且 `settled_at` 不可逆
    （PR #312 评审 P2-3）。有在赛报名却无任何合格快照时拒结算（`settlement.snapshot_missing`），
    不写 `settled_at`。**例外**：全员都是归档异常（典型是上一次结算在收口提交、末次 commit
    前崩溃的重放）时退回用归档者快照决定冻结日，让重放能完成（奖金 dedupe 防重发），
    记 `settlement.only_archived_entries`；该重放形态**不补写 `agent_record`**（correctness P3-2，
    方向保守：宁缺不错，已登记 roadmap）。**roadmap #21 收口**：冻结日还要覆盖交易日历给出的
    「`end_date` 前最后一个交易日」（`settlement.final_day_snapshot_missing`；日历滞后于快照则
    `settlement.calendar_behind_end_date`；日历未覆盖 `end_date` 则
    `settlement.calendar_not_covering_end_date`）——旧形态「健康选手停在更早日期、归档者恰好
    有末日快照」不再按更早日期静默发奖，而是直接拒结算；全员归档重放则与日历解耦（日历失败
    也不 409），完成收口的同时把对应码写进回执 `gaps`；全员淘汰/完赛记
    `settlement.no_active_entries_final_day` gap 后照常收口（见上条）；
- **结算前资金一致性闸门（PR #312 评审 P2-1）**：结算入口用 `entry_fee_totals(contest_id)`
  汇总本场报名费流水；若发生过报名费退款（`refunded > 0`）却 `prize_pool > 实收净额`，
  拒绝结算（`409 settlement.prize_pool_unfunded`，`detail` 带 `prize_pool / fees_charged /
  fees_refunded / net_entry_fees`）并**不写 `settled_at`**——不按虚高奖池发奖、也不把它
  静默滞留成不可逆终态。（只对「有退款且不匹配」触发，因此**创建时带赞助种子**的场次
  不受影响；种子 + 退款并存的组合无法与破口区分，属已知边界，另见 roadmap。）
- **管理端账户写入口的比赛闸门（roadmap #29/#30）**：比赛账户规则是报名时从赛制参数快照下来的，
  归档 / 解档 / 删除 / 改规则都由赛制/收口统一管理，管理端不能单独处置——四个写入口
  **共用同一判据** `contest_id is not None or source == 'contest'`（PR #312 评审 P2-4：
  过去改规则按并集、归档按 `is_contest` 会分叉）：
  - `POST /admin/accounts/{id}/archive` → `409 account.contest_locked`；
  - `POST /admin/accounts/{id}/unarchive` → `409 account.contest_locked`（归档后不再人工解档，
    「归档后无法再报名」这条结论才成立）；
  - `DELETE /admin/accounts/{id}` → `409 account.contest_locked`（PR #312 评审 P2-5：与 owner 端
    `DeletePersonalAccount` 对齐，关掉「删掉唯一比赛账户让唯一索引让路」的后门）；
  - `PATCH /admin/accounts/{id}/rules` → `422 account.contest_rules`（与 owner 端同一错误码）。
- **报名重试的本金一致性（审计 P2-14 / roadmap #30）**：`ensure_account` 复用**已注资**的旧账户时，
  要求账户 `initial_capital` 与当前赛制一致；不一致（建户后、entry 落库失败的无 entry 窗口里
  管理员改过 `initial_capital`）返回 `409 contest.capital_changed`（`detail` 带两个金额），
  不再复用旧本金静默少注资。账户 `initial_capital == 0`（建户了但还没注资）是正常中间态，不比对。
- **收口窗口的二次折算（审计 P2-14 / PR #312 评审 P1-1）**：`release_contest_account` 在归档前
  **再折算一遍**。「折算 commit → 归档 commit」之间若有一笔新成交落进账户，二次折算把它折回
  现金、撤掉新委托，再归档——新持仓不会留在已归档账户里拿不回。**同一 (前缀, 票) 的第二次折算
  必须按增量入账**（`LiquidateAccountAtMarket` 用代际键 `{prefix}:{code}:g{n}`，绝不再「命中旧键
  就跳过入账、仍清零 qty」——那会把窗口/重试期间新买的同一只票钱静默蒸发）。出口自检
  `converted == 各持仓折算额之和`，不等记 `liquidate.converted_mismatch` 并告警。
- **未结清费用滞留**（`no_entry` 之外的形态）仍不在对账脚本扫描范围，按流水业务键人工追（见上）。

## 估值口径：停牌 / 退市 / 无行情（Orca 跟踪项 109 / 审计 P2-15，2026-12-12）

**定案**：持仓代码当日拿不到实时行情时，**继续按该持仓的 `last_price`（最近一次成交价）估值**，
不按 0 计。理由：A 股模拟盘赛期短（7～365 天）、停牌是常态而非异常，一只票停牌十天就按 0 计
会把整账户净值打穿爆仓线、把没做错任何人的人踢出局——这是**误伤**，不是风控。

但「静默降级」同样有害：agent 与管理端会拿一个含停牌价的净值去验证策略假设、算相对收益，
事后完全看不出这笔钱是按几天前的价格算的。所以规则是**降级照旧、必须留痕**：

| 出口 | 标记 | 说明 |
|---|---|---|
| 净值快照（`TradingAccountPort.snapshot` / `snapshots_bulk`） | 持仓行 `stale` + 账户级 `stale_codes` + gap `{code}:quote.missing` | 两条路径**逐字段同口径**（有跨路径一致性护栏）；**本账户请求的整批代码零可用行只记顶层 `quote.unavailable`、不写 `stale_codes`**（源故障≠停牌，见下「两种缺口怎么区分」） |
| 排行榜 `GET /contests/{id}/leaderboard`（含 MCP `contest_leaderboard`） | `items[].stale` / `items[].stale_codes` / `items[].positions_detail[].stale`，`fact.gaps` 含代码 | 实时榜与赛末冻结榜同一组字段；但**盘中所有代码级字段同受可见性闸门约束**（别人持仓只给数量不给标的）：`stale_codes=[]`、`positions_detail=null`、`fact.gaps` 里的 `{code}:quote.missing` 折叠成不含代码的 `agent:{id}.quote.missing`，只留行级 `stale` 布尔（不指向具体票）；收盘/定格后代码级字段全部恢复。`gaps` 出口做 `dict.fromkeys` 去重（一次事实一条） |
| 每日名次快照 `leaderboard_snapshot` | 新增列 `stale_codes`（jsonb，默认 `[]`，迁移 `20261289`） | 结算与冻结榜只读这张表，痕迹不落库就追不回；**只存单票无行情形态**，整批不可用（源故障）不入此列 |
| 收盘作业回执（`ContestSessionClose`） | `gaps` 含代码（`dict.fromkeys` 去重）；`contest.session_close` 事件带 `stale` / `stale_codes` | agent 盘后复盘能看出当日净值是降级的。取净值走**批量原语**（每场一次 `snapshots_bulk`、一次 `get_many`，Orca 跟踪项 111），与排行榜同一条代码路径，不再是逐账户 `snapshot()` |
| 结算回执（`SettleContest`） | `gaps` 含代码；`paid[]` / `eliminated[]` 各带 `stale` / `stale_codes`；`contest.eliminated` 事件同带 | 奖金与出局依据可核对 |
| 爆仓巡检（`ScanContestBusts`） | `gaps` 含代码；`eliminated[]` 带 `stale` / `stale_codes`；事件带 `equity` / `return_pct` | 巡检原先**完全丢弃**快照 gaps，现已接上；取净值同样走每场一次 `snapshots_bulk`（Orca 跟踪项 111），**判定阈值与写库内容未变** |

**两种缺口怎么区分（P2 评审定案 + 增量复评定案）**：`quote.unavailable` 与 `{code}:quote.missing`
**互斥**——前者是**源故障**（本账户请求的整批代码一行可用行情都没拿到），后者是**源正常返回、
但这一只没行**（停牌/退市/源里没有）。判据是**代码集覆盖**，不是「端口抛没抛错」，且判定在
**每个账户自己的代码集**上算。源数据形态有三种，映射到两类 gap：

0. **先做有界缺码补查 + 逐账户回退（PR #316 对抗评审 P2 / 增量复评 P2-b）**：批量**非空**但
   丢了部分代码时——上游真实形态是「能拿多少拿多少」（东财 `ulist` 大批间歇断连退化为
   逐只、`legacy_failover` 非空即返回）——`snapshots_bulk()` 先对**缺的代码**再发整批补查
   （只补缺码、不逐账户），仍缺最多再补一轮（**轮次硬上限 2**，`MAX_QUOTE_REFETCH_ROUNDS`）；
   **补查用尽仍缺时**，对仍有缺码的账户做**逐账户回退**（每户只请求「本账户还缺的代码
   子集」），拿到就并入，再进入下面的形态分类。没有这两道兜底，被批量整批丢掉的账户会按
   `last_price` 降级估值：钱路径（结算名次/奖金、爆仓淘汰）与逐账户 `snapshot()` 路径分叉
   （评审实跑复现：3 户形态一名不触线的在册选手被误判爆仓；**60 户形态补查两轮后仍 7 户
   被误淘汰**——规模化时半批丢行会在补查轮次里持续复现）。**调用量**：请求全覆盖恰 1 次；
   补查内恢复 1+1 / 1+2 次；补查用尽 1+2+K'（K' = 回退时仍有缺码的账户数），最坏退化为
   逐账户请求、与旧路径同量级（roadmap #33③）。每轮补查与逐账户回退的「请求 / 补回 /
   仍缺 / 回退户数」落 `quote.refetch` 日志（有界、可观测）；**真停牌期间无跨调用负缓存**
   （每次快照重走补查与回退；**含 `GetLeaderboard` 实时轮询路径**——停牌票未恢复期间每次
   轮询的行情请求 1 → 1+2+K'，运营成本登记在 roadmap #34②/#33③）。
1. **单票缺价 → 逐票 stale**：本账户**至少一只持仓代码拿到价**、另一些代码没行——源正常
   返回、就是这些票没行情。逐票 `{code}:quote.missing` + `stale_codes`，即停牌/退市形态。
   批量里被丢掉的代码**先走形态 0 补查/逐账户回退**，两者都拿不到才算这一形态（不再因为
   「批量合并把两户代码塞进同一批」而被误写成停牌）。
2. **账户零覆盖 → outage**：本账户请求的代码集**零可用行**（形态 0 的补查与逐账户回退之后
   仍零行 = 源故障）——
   `snapshot()` 的请求就是该账户持仓代码；`snapshots_bulk()` 里**即使批量整体非空（其它
   账户拿到了价）**，只要本账户的持仓代码全部缺席，其它账户的覆盖不改变本账户判据，同样
   算该账户整批不可用。只记顶层 `quote.unavailable`，**绝不写 `stale_codes`**。
3. **整批故障 → outage**：整批抛错，或不抛错但整批空。生产 `MarketDataMarketAdapter.quotes()`
   有三条静默返回 `{}` 的通道——默认开启的 `QuoteIdentityGuard` 整批拒光（上游串号/昨收对
   不上时**设计内**的降级）、逐行过滤 `price<=0 / prev_close<=0`、行情端口未配置。批量路径
   先退化为逐账户重试收窄故障域（#313 语义）：重试后本账户全部代码拿到价 → 正常；只拿到
   部分 → 按形态 1 逐票 stale；仍零行 → 同形态 2。整批故障走的是逐账户重试，**不叠加**
   形态 0 的缺码补查（补查只发生在「批量非空」路径）。

**请求了非空代码集却零可用行 = 源故障**，与抛错同口径，只记顶层 gap、不写 `stale_codes`——
这是增量复评的必修项：此前判据只看「抛没抛错」，形态 2、3 会被读成「整户全员停牌」并永久
落库。`snapshot()` 与 `snapshots_bulk()` 两条路径因此**逐字段一致**（有跨路径一致性护栏，
形态 1、2 合在一条批量调用上有直钉用例）。收盘落库与爆仓巡检现在都走**批量那一条**
（每场一次 `snapshots_bulk`，与排行榜同一路径，Orca 跟踪项 111），结算重放读持久化的
`stale_codes` 列——五处出口统一遵守同一套判据，不再有「作业逐账户、榜单批量」两套代码。

**代价（已知反向缺口，登记 roadmap #34）**：单持仓账户、或多持仓账户的全部持仓同日都无行情时，
「真停牌」与「源故障」在 `QuotePort` 的返回值上不可区分（端口只表达「有价的代码」，并不表达
「源说了没有」），按上述判据一律记为源故障、不落 `stale_codes`——该次丢标记（估值仍按
`last_price`），换来的是一次源抖动不会被永久写成停牌。一次「请求 50 只只回 10 只」的降级
批量响应，现在会先走形态 0 的有界缺码补查（至多 2 轮）：补回即恢复正常、不再误读成停牌，
补到上限仍缺才按各账户代码集分类（仍零行 = 源故障）。**端口契约层的根治仍然保留**：要让
「源说没有的代码」与「源没答上来的代码」彻底可区分，需要端口显式返回前者，属交易/市场
数据层的契约改造（不在竞赛侧）。

**不变的东西（这是本片的核心约束，不是副作用）**：名次排序键、`return_pct`、奖金档位、
爆仓线 `bust_threshold` 的判定**一律照旧按这份估值计算**，不因为 `stale=true` 而加重或减轻。
标记只回答「这个数可不可信」，不回答「这个人排第几」。停牌户既不因缺行情被记 0 出局，
也不因被标记而获得任何豁免。

**术语区分（别和 `snapshot.stale` 混）**：结算侧早就有 gap `agent:{id}.snapshot.stale`，
含义是「该报名的**最后一条名次快照不在赛末冻结日**」（PR #312 评审 P2-3），说的是**快照过期**；
本片的 `stale` / `stale_codes` 说的是**单只票当日无行情、估值降级到 last_price**。两者不同层、
不同因，各自独立出现在 gaps 里，消费方不要按前缀合并。

### 人工确认流程

标记只是把问题递到人面前，处置要人做：

1. **先看是哪种**：`stale` 不等于停牌。**整批不可用**（上面形态 2、3）——端口抛错、端口不抛错
   但零可用行（身份护栏整批拒光 / 全被过滤 / 端口未配置）、或批量里其它账户有价而**本账户
   持仓代码全部缺席**——走的是**顶层** `quote.unavailable`（源故障，重跑即可，不会有任何
   `stale_codes` 或 `{code}:quote.missing`）；只有**单票缺价**（形态 1，本账户至少一只拿到价）
   才是「停牌 / 退市 / 源里没有」，此时才有 `stale_codes` 与 `{code}:quote.missing`。
   `docs/data-source-inventory.md` 的坑表里有各源的行为差异。
2. **停牌（合理，不处理）**：赛期内正常现象，按 `last_price` 估值继续比赛，无需干预。
   复牌后下一次收盘作业自然回到实时价，历史快照保留当时的 `stale_codes` 作为口径说明。
3. **退市 / 长期无行情（要人工确认）**：`last_price` 会一路冻结到结算，等于让一个不再交易的
   代码按退市前的价格占住净值与名次。确认已退市或长期停牌（跨过多日）时，由管理员按
   `docs/risk-control.md` / 账户处置流程人工介入（裁定该票按何价折入、或直接终止该报名），
   **平台不自动改价、不自动出局**——这一步是判断，归人不归工具。
4. **对账线索**：`leaderboard_snapshot.stale_codes` + `contest.session_close` /
   `contest.eliminated` 事件 + 结算回执 `gaps` 三处互相印证；结算按冻结快照重放，所以只要
   那天的快照在，任何时候都能回答「这笔奖金依据的净值含哪几只停牌价」。

### 已知边界（未做，登记 roadmap）

- 退市/长期停牌**没有自动处置**，只有标记 + 人工确认（上一条）；平台侧不做「停牌 N 日强制折价」
  这类规则，因为折价率本身就是需要人拍板的赛制参数。
- ~~收盘作业 `ContestSessionClose` 仍逐账户取快照~~ → **已改批量**（Orca 跟踪项 111）：两条每日
  作业（收盘名次快照、爆仓巡检）与榜单共用 `snapshots_bulk` + `get_many`，每场各一次，
  批次按赛事切。**仍留的量级残余**：① 收盘作业算对手调仓那步仍逐行 `sum_turnover`（N 次只读
  查询，端口没有批量形态，且不影响净值/名次）；② 全源故障时 `snapshots_bulk` 的兜底是「整批
  失败后逐账户重试」，真实全源故障仍退化为 N 次串行请求（与旧路径同量级，非回归，roadmap #33③）。
  批量**非空但丢码**的形态由「形态 0 有界缺码补查」兜住（至多 2 轮、只补缺码，见上节）。
- **已结算的重放（`already_settled=true`）不再报降级代码**：补偿收口分支只归档漏网账户、
  补发 `contest.finished`，不重读冻结快照，因此那条回执的 `gaps` 里没有 `{code}:quote.missing`。
  首次结算的回执已把痕迹落进事件与快照，重放要对账请读 `leaderboard_snapshot.stale_codes`
  或首结算的 `contest.eliminated` 事件；与 roadmap #33 记的「underfunded gap 重放不重报」同一类。
- **反向缺口（新增，P2-1 增量复评定案）**：`QuotePort` 只表达「有价的代码」，不表达「源说了
  没有」。所以单持仓账户的唯一代码缺失、或多持仓账户全部持仓同日无行情时，「真停牌」与
  「源故障」不可区分，按判据统一记源故障、该次**不落** `stale_codes`（估值仍按 `last_price`）。
  同理，一次「请求 50 只只回 10 只」的降级批量响应在部分账户上仍会被读成「其余停牌」；
  根治需端口显式返回「源说没有的代码」，属交易/市场数据层契约改造。
- **榜单无查看者概念（P3-3）**：`GetLeaderboard` 不接收调用方身份，可见性整场算一次。盘中
  自己的那一行同样拿不到代码级字段（按 item 375 一致处理）；自己的降级代码走
  `/portfolio/position`（其 `gaps` 带 `{code}:quote.missing`）。前端做 stale 徽标时须知。
- 前端尚未渲染 stale 徽标（后端字段已就绪，属独立 UI 片）。

## 爆仓巡检（已落地）

- `ScanContestBusts` 挂调度器 `contest-bust-scan`：每交易日 **15:35** 跑一次（`add_daily_job`，
  交易日闸门由调度器负责），只扫 `phase == running` 且未结算的比赛。
- **候选集无 200 场窗口（Orca 跟踪项 109）**：作业走 `repo.list_unsettled_contests()`——
  SQL 层过滤 `settled_at IS NULL AND status IN (applying, running, settling)`，按 id 升序
  取**全部**未结算赛事；Python 侧只用 `Contest.phase(today)` 收窄到 `running`，日期规则
  不复制进 SQL。盘前 `contest-session-open` / 盘后 `contest-session-close` 同一候选集。
  旧实现 `list_contests(limit=200, order id desc)` 会把早期创建的长期赛挤出窗口，
  此后静默收不到爆仓扫描/盘前名次/盘后复盘；现在回执带 `scanned_contests`（本轮相位
  为 running 的场数）与 `unsettled_total`（未结算候选总数，盘前/盘后为同名对账字段），
  两者之差即未到期/已过赛期的赛事数，可上调度页面对账。
- 判定与榜单同一口径：`return_pct <= bust_threshold`（默认 -90%）；无账户/无快照记 gap，**不淘汰**。
  **账户已归档但报名仍 ACTIVE**（两段收口不一致的异常形态）同样记 `gap`
  `agent:{id}.account.archived` 并跳过，不按清零净值判 -100% 淘汰（审计 P2-12 / roadmap #29）。
- 动作只有「标出局 + 发事件」：`status=eliminated`、`reason=bust:{return_pct}`、
  投 `contest.eliminated`（P0，dedupe `elim:{contest}:{agent}`）。
  **不强平、不禁单、不冻结账户**——这些是交易域 mandate 的事，本巡检不越界。
- 幂等：只扫 ACTIVE 报名行，已淘汰的自然跳过；重复扫描不重复发事件。
- **与结算并发时不覆盖终态**（A2 评审 F2，2026-12-25）：候选集是一次性批量读的，「读到某场
  → 处理该场」之间结算可能已经提交，旧写法把巡检那份陈旧报名副本**无条件整行写回**，会把
  结算落的 `finished` / `cancelled` 覆盖回 `eliminated`，并多发一条幽灵
  `contest.eliminated`。两道防护同时上：
  ① 淘汰写入走 `repo.save_entry_status_if(..., expected=active)`——判据与写入是同一条
  `UPDATE ... WHERE status='active'` 的原子动作，返回 0 行即视为被并发收口，**跳过事件投递**，
  并在回执 `gaps` 里留一条 `agent:{id}.bust.skipped_concurrent_close`（不静默）；
  ② 动每场报名前用 `repo.is_contest_settled()` 重读 `settled_at`，已收口就**整场跳过**
  （不估值、不写状态、不发事件），回执新增 `settled_skips` 计数。
  重读必须走原生 SQL 标量、不能用 ORM 再查一次：同一 session 里未过期的内存属性不会被新值
  覆盖（身份映射），那样重读形同无效。
- **逐场故障隔离**（A2 评审 F3，2026-12-25；同 `AdvanceContestPhases` 的 P2-2 口径）：
  爆仓巡检与盘前 / 盘后唤醒作业过去都是裸 `for` + 裸 `await`，一场取数或写库抛错就让后面
  所有场次这一轮完全没跑、异常还逃出作业（调度侧只看到一个失败任务）。现在每场包
  `repo.savepoint()` + `except`：本场的半成品写回滚到进入点、异常只记日志并进回执
  `failed`（`[{contest_id, error}]`），不外溢；盘前 / 盘后另把该场的计数与 `gaps` 一起退回
  进入点，回执只反映真正提交的工作。`scanned_contests` 仍是「本轮尝试过的 running 场数」，
  口径不变（失败场也算尝试过，靠 `failed` 区分）。
  护栏：`tests/test_contest_a2_mech_db.py` 的
  `test_bust_scan_does_not_overwrite_concurrently_closed_entry` /
  `test_bust_scan_skips_contest_settled_after_candidate_read` /
  `test_bust_scan_isolates_a_failing_contest` / `test_session_close_isolates_a_failing_contest`
  （逐条把修复点退回旧写法即红）。
- 见 `docs/proposal-bust-scan.md`。

## 养蛊生态（Phase 4，已落地）

> 落地时间 2026-12-30；迁移 `20261321_contest_ecosystem`；服务
> `backend/app/competition/application/contest_ecosystem.py`；纯域算法
> `backend/app/competition/domain/ecosystem.py`。**只评估、只给建议，绝不修改
> `capital_account` 的真实资金 / 规则 / 已发生排名。**

### 配置（`contest.params["ecosystem"]`）

不新增独立配置表：生态配置放在已有 `contest.params` JSONB 的 `ecosystem` 键下，
`contest_params.normalize_contest_params` 合并默认值并校验；未知键 / 越界值抛
`InvalidArgument`（`contest.ecosystem_invalid`，API 422）。`apply_contest_params`
对 `ecosystem` 做浅合并，缺省键沿用原值。

| 字段 | 默认 | 范围/说明 |
|---|---|---|
| `enabled` | `true` | 关闭后评估返回 `skipped=true` 且不写快照 |
| `algorithm_version` | `"ecosystem-v1"` | 算法版本，随快照落库 |
| `evaluation_window_days` | `20` | 评估窗口的**自然日**数（含 `trade_date` 往前推） |
| `min_sample_trades` | `3` | 窗口内成交笔数低于此值 → 归入孵化池（不淘汰、不强制交易） |
| `incubation_days` | `30` | 报名（`contest_entry.joined_at`）距 `trade_date` 不足此天数 → 孵化池 |
| `exploration_quota_ratio` | `0.2` | 探索配额占全部 active entry 的比例（0–1），向上取整 |
| `promote_top_n` | `1` | 主池相对排名前 N 名 → `core` |
| `demote_bottom_n` | `1` | 主池相对排名末尾 N 名 → `relegated`（受探索保底者转 `probation`） |
| `resource_multipliers` | `{core:1.5, standard:1.0, probation:0.75, relegated:0.5, incubation:0.75}` | 仅**建议倍率**，0–10，不自动改账户 |

### 数据表（`contest_ecosystem_snapshot`）

每场赛事、每个 active entry、每个评估日一行；`UNIQUE(contest_id, agent_id,
trade_date)` 支持同交易日幂等 upsert。列：`rank`、`risk_adjusted_score`、
`return_pct`、`max_drawdown`、`volatility`、`trades_count`、`pool`
（`main`/`incubation`）、`tier`（`core`/`standard`/`probation`/`relegated`/
`incubation`）、`resource_multiplier`（>=0）、`exploration_quota`、`reasons`
（中文原因数组）、`metrics`（口径与数据来源）、`config_version`、
`algorithm_version`、`created_at`。

### 算法定义（`ecosystem-v1`）

1. **样本**：仅 `contest_entry.status == active`；按 `account_id` 读
   `account_equity_daily`（评估窗口内 `trade_date` 升序）。无日结序列时依次回退：
   `leaderboard_snapshot`（当日每股净值 + 最新 `return_pct`）→
   `capital_account.initial_capital` 单点 → 空（均合法，不报错）。
   成交笔数 = 窗口内 `oms_trade` 真实成交行数（非 dummy/模拟计数）。
2. **指标**（全部 `Decimal`，6 位小数）：
   - `return_pct` = 末值/初值 - 1；不足两点用快照 `return_pct` 替代，仍无则 0。
   - `volatility` = 简单收益率序列的总体标准差（除以 N）；不足两点为 0。
   - `max_drawdown` = 序列峰值到后续谷值的最大回撤比例（正数）；不足两点为 0。
   - `risk_adjusted_score = return_pct / (volatility + max_drawdown + 0.01)`
     （`RISK_ADJUST_EPSILON=0.01` 防止除零；空仓/无交易分数为 0，合法）。
3. **相对排名**：按 `(-risk_adjusted_score, -return_pct, -equity, agent_id)`
   排序，`rank` 自 1 递增。不设最低交易笔数淘汰，不强制交易；空仓者按风险调整分
   与机会成本自然位于相对位次。
4. **孵化池**：`age_days = trade_date - joined_at.date()`；`age_days <
   incubation_days` **或** `trades_count < min_sample_trades` → `pool=incubation`、
   `tier=incubation`、倍率 `incubation`、`exploration_quota=true`，不参与淘汰。
5. **探索配额保底**：`quota_slots = ceil(总数 * exploration_quota_ratio)`；孵化
   行先占用名额，剩余 `main_protected_slots = max(0, quota_slots - 孵化数)` 给
   **最晚加入（`joined_at` 最晚）的主池 entry**。被保底者即使落在末尾
   `demote_bottom_n` 内也不降级，转 `probation` 并标 `exploration_quota=true`。
6. **主池分层**：非孵化按排名排序；前 `promote_top_n` → `core`；末尾
   `demote_bottom_n` 中未受保底者 → `relegated`、受保底者 → `probation`；其余
   `standard`。`resource_multiplier` 取对应 tier 的配置值。

### 接口、调度与运维

- `POST /api/v1/contests/{contest_id}/ecosystem/evaluate`
  （`contest:contest:write`）：body `{trade_date?, apply_resources?, dry_run?}`；
  `dry_run=true` 不落库；写审计 `contest.ecosystem.evaluate`。
- `GET /api/v1/contests/{contest_id}/ecosystem/latest`（`contest:contest:read`）。
- `GET /api/v1/contests/{contest_id}/ecosystem/history?agent_id=&limit=`（读权限）。
- 调度：`contest-ecosystem-scan` 每个交易日 **15:42**（`main.py`，收盘估值/爆仓
  巡检之后）对全部 running 赛事评估并落快照；同交易日重跑幂等。
- 脚本：`backend/scripts/evaluate_contest_ecosystem.py --contest-id <id>
  [--trade-date YYYY-MM-DD] [--dry-run]`（不传 `--contest-id` 评估全部 running；
  `--dry-run` 只计算打印、不写库不提交）。
- 后台：`/admin-v2/contests/:id` 详情页「养蛊生态」只读卡片展示 pool/tier/倍率/
  探索配额/指标/原因。

### 资源重分配的边界（重要）

- 评估结果**只是建议**：`resource_multiplier` 写入快照与返回体；即使请求
  `apply_resources=true`，也只返回 `resource_plan` 调整计划并标 `applied=false`，
  **不会**修改 `capital_account` 金额、规则、初始本金或已有排名/结算结果。
- 真正注资/扣减须走独立人工确认流程（owner 显式操作 + 审计），本阶段不提供自动
  执行入口，避免破坏比赛公平与已发生权益。
- 多赛季晋级：当前按单场赛事 `contest_entry.joined_at` 与 `incubation_days`
  区分孵化/主池；跨场晋级/降级与奖金联动尚未实现，留待后续。
