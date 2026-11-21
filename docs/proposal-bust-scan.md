---
title: 提案：爆仓巡检
aliases: [Proposal Bust Scan]
status: implemented
updated: 2026-11-21
tags: [doc/proposal, domain/competition]
code_anchor: [backend/app/competition]
---

# 提案：爆仓巡检（收盘后定时扫描，只标记不强平）

> 状态：**已实现（2026-11-24）**。`ScanContestBusts` 挂 `add_daily_job("contest-bust-scan", 15:35)`，
> 交易日闸门由调度器负责；只标记出局 + 发事件，不强平/不禁单。原提案的 interval 方案未采用。
> 关联：`docs/contest-config.md` 风险控制节、`docs/event-catalog.md`（`contest.eliminated`）、`docs/collection-schedule.md`。

## 1. 现状

- 爆仓判定写在 `GetLeaderboard` 里（`return_pct <= bust_threshold` 时把展示状态覆盖成 `eliminated`），
  **不落库**；只有 `SettleContest` 才会真的把 `contest_entry.status` 改成 `ELIMINATED`。
- 比赛持续 30/90/180/365 天，如果中途爆仓，直到赛末才淘汰——这与
  `docs/contest-config.md`「出局后账户冻结、只读归档」的意图不符。
- 文档内部冲突：参数表写 `equity < 初始×(1+threshold)`，结算节写 `≤`。代码用 `≤`，本提案**以 `≤` 为准**并回写文档。
- 事件目录已定义 `contest.eliminated`（P0，dedupe `elim:{contest}:{agent}`），但只有结算会发。

## 2. 方案（保守）

新增用例 `ScanContestBusts`，挂在现有调度器上；**只做「标记出局 + 发事件」，不做任何交易动作**。

### 2.1 触发

- `backend/app/main.py` 用现有 `scheduler.add_daily_job("contest-bust-scan", time(15, 35), _scan)`：
  「每交易日 `at` 之后跑一次」由 `DataScheduler` 保证（`scheduler_force_session=True` 时挪到 00:00），
  函数内部不再自己判交易日/时段。
- 只扫 `phase == RUNNING` 且 `settled_at is None` 的比赛。
- 不新增「今天扫过没」的状态列：重复扫描天然幂等（见 §2.4）。

### 2.2 判定

- 复用榜单的计算路径（`GetLeaderboard` 的内部行），口径完全一致：
  `return_pct = (equity - base) / base`，`bust = return_pct <= bust_threshold`（默认 -0.90）；
  `base = snapshot.initial_capital or contest.initial_capital`。
- **无账户 / 无快照 → 记 gap，不判爆仓**（缺数据不能当 0，也不能误杀）。

### 2.3 出局动作

- 对 `status == ACTIVE` 且 `bust` 的 entry：`status=ELIMINATED`、
  `eliminated_at=now`、`reason=f"bust:{return_pct}"`，`save_entry`。
- 同一事务 emit `contest.eliminated`（P0，`origin="rule"`，`dedupe_key=f"elim:{contest_id}:{agent_id}"`）。
- **不强平**：是否卖光持仓是交易动作，文档未定义，本片不做。
- **不冻结、不禁单**：跨域 mandate 口径未定，本片不做（见 §5）。
- 不发 `contest.leaderboard_update`（榜单是查询实时算，没有缓存要失效）。

### 2.4 幂等

- 只扫 `ACTIVE` entry → 已出局的下次直接跳过；
- 事件 `dedupe_key` 唯一索引兜底，重复 emit 不会产生重复事件；
- 与结算并发：结算里同样先查 `stored.settled_at` 并置 `ELIMINATED`，两次扫描结果一致；
  `save_entry` 以 entry id 更新，不会重复扣钱（本流程不涉及钱）。

## 3. 改动清单

1. `backend/app/competition/application/contests.py`：新增 `ScanContestBusts(repo, directory, trading)`
   及其 `execute()`；抽出 `_bust_rows(contest, entries)` 供结算复用（结算当前内联同一逻辑）。
2. `backend/app/main.py`：注册 `contest-bust-scan` interval job（300s），函数内做 §2.1 三道闸门。
3. `docs/collection-schedule.md`：新增一行「15:30–16:00 每 5 分钟，比赛爆仓巡检」。
4. `docs/contest-config.md`：爆仓判定统一为 `≤`；补「巡检在收盘后，结算会兜底再判一次」。
5. 无数据库迁移（复用 `contest_entry` 现有列）。

## 4. 验收与测试

- 交易日 15:30 后运行：爆仓的 ACTIVE entry → `ELIMINATED` + `eliminated_at` + 事件 1 条；
- 连跑两次 → 状态不变、事件仍 1 条（dedupe）；
- 非交易时段 / 15:30 前 → 直接返回 `scanned:0`；
- 无快照的 agent → gap，不淘汰；
- `settled_at` 已非空的比赛 → 跳过；
- 结算时再判一次，结果与巡检一致（复用同一 helper）。

## 5. 明确不做 / 待 owner 拍板

1. **出局后是否禁止下单**：需要 trading 域按「比赛账户 + 已淘汰」拒单，属于跨域 mandate，
   文档没写死。本提案出局仅影响榜单展示与结算，账户仍可交易。**这是最大的口径缺口，建议先定。**
2. **是否强平**：文档「账户冻结、只读归档」是否包含强制平仓？未定。
3. **盘中实时巡检**：本提案只在收盘后扫一次；若要盘中实时，频率与行情新鲜度口径另议。
4. 爆仓后资金归属、是否可复活参赛（`max_entries` 未实现）。

**建议实施顺序**：先做 `prize-payout` 幂等，再做本提案（结算链路先稳），`agent_record` 可并行。
