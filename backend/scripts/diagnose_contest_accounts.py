"""比赛账户对账：找出「赛事已结束/已取消，账户却还 active」的比赛账户。

**背景**（item 379）：退赛/取消/结算都该走 `release_contest_account` 把比赛账户
收口（撤在途委托 → 持仓折算 → 归档退绑定 → 现金回本金池）。历史版本里退赛只改
报名状态、管理员取消赛事只处理 ACTIVE 报名，留下的账户会一直 `archived_at IS NULL`，
占用的本金也一直挂在池账上。本脚本把这类账户列出来；默认只读，`--apply` 才修。

用法（在 backend/ 下）：

    .venv/Scripts/python.exe -m scripts.diagnose_contest_accounts             # 只读
    .venv/Scripts/python.exe -m scripts.diagnose_contest_accounts --apply     # 真收口
    .venv/Scripts/python.exe -m scripts.diagnose_contest_accounts --apply --apply-no-entry
        # 连 no_entry（无报名、未交易、有本金）一起收口；会挡住该 agent 重试报名。
        # `--apply-no-entry` 只扩大 `--apply` 的范围，**必须与 `--apply` 同时给**；
        # 单独使用会被拒绝（评审 P3-1：不能让它隐式进入写模式）

分类（`FIXABLE` 的才受 `--apply` 影响）：

- `orphan_contest`   fixable：`contest_id` 指向的赛事行已不存在（历史测试/删赛残留）；
- `terminal_contest` fixable：赛事 cancelled/finished/archived 或已结算，账户未归档；
- `inactive_entry`   fixable：报名已 withdrawn/eliminated/cancelled/rejected，账户未归档；
- `no_entry`         **只报告（默认）**：赛事进行中、没有报名关系，账户没有交易痕迹
  （无成交、无持仓、现金 == 占用本金 > 0）。这个形态**无法区分**两种情况：
  ① 报名失败/进程崩溃留下的「注资了却没有报名」；② entry 写失败后**留待重试复用**的
  账户（重试靠同一行账户 + 注资幂等键完成，见 `_fund_contest_account`）。收口会归档
  (contest, agent) 唯一的比赛账户，之后重试建户撞 `uq_capital_account_contest_agent`，
  该 agent 之后重试报名只会被 `ensure_account` 以 409 `contest.account_archived` 拒绝（评审 P2-A）。确认不会再报名时才加 `--apply-no-entry`；
- `orphan_entry`     只报告：赛事进行中、没有报名关系但账户**有交易痕迹**（可能是报名行
  被误删，需人工确认）；或账户里已经没有钱；
- `ended_unsettled`  只报告：赛期已过但管理员还没结算，等 `SettleContest`，本脚本不动；
- `ok`               正常在用。

`--apply` 对 fixable 行调用 `TradingAccountAdapter.release_contest_account`，逐持仓
折算用真实行情（无行情时用持仓快照价）。释放本身幂等（archive 对已归档账户直接返回），
失败行会逐条列出，不影响其它账户。**先只读核对，再 `--apply`。**

不在本脚本范围：只有报名费流水、没有账户/没有 entry 的「费用滞留」（扣费已提交、
建户未发生的崩溃窗口）。`_fund_contest_account` 的验资按重试口径只补差额、
`charge_pool_fee` 按业务键净额幂等，所以**重试会自愈**；不再重试的滞留只能按
`capital_transfer.dedupe_key = contest:{id}:entry:{agent}:*` 人工追。

口径与 `app/trading/application/capital.py::refund_archived_account` 一致：占用本金
按账户 `initial_capital`（池账里「已扣」的部分）统计；退回池子的金额 = 可用现金 +
持仓按快照价折算，实际以释放回执为准（脚本输出的是估算值）。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.core.config import settings
from app.shared.kernel.time import now_cn, trade_date_of

ZERO = Decimal("0.00")

TERMINAL_CONTEST_STATUSES = frozenset({"cancelled", "finished", "archived"})
INACTIVE_ENTRY_STATUSES = frozenset({"withdrawn", "eliminated", "cancelled", "rejected"})
#: `--apply` 默认收口的分类。`no_entry` 不在此列：它也可能是「留待重试复用」的
#: 账户，收口会挡住重试（评审 P2-A），只在显式 `--apply-no-entry` 时处理。
FIXABLE = frozenset({"orphan_contest", "terminal_contest", "inactive_entry"})
#: 仅 `--apply-no-entry` 才收口的分类。
OPT_IN_FIXABLE = frozenset({"no_entry"})

STATUS_LABELS = {
    "orphan_contest": "赛事行不存在（账户成孤儿）",
    "terminal_contest": "赛事已结束/取消/结算，账户仍 active",
    "inactive_entry": "报名已退出，账户仍 active",
    "no_entry": "无报名且未交易过（可能是失败滞留，也可能是重试复用行）",
    "orphan_entry": "赛事进行中但没有报名关系（有交易痕迹或账上已无钱，需人工确认）",
    "ended_unsettled": "赛期已过但未结算（等管理员结算）",
    "ok": "正常在用",
}

ACCOUNT_SQL = text(
    """
    SELECT ca.id AS account_id,
           ca.contest_id,
           ca.owner_agent_id AS agent_id,
           ca.principal_id,
           ca.initial_capital,
           ca.cash,
           ca.frozen_cash,
           pr.kind AS principal_kind,
           pr.display_name AS principal_name,
           ag.name AS agent_name,
           ua.principal_id AS owner_principal_id,
           upr.display_name AS owner_name,
           c.status AS contest_status,
           c.start_date,
           c.end_date,
           c.settled_at,
           ce.status AS entry_status,
           (SELECT count(*) FROM oms_position p
             WHERE p.account_id = ca.id AND p.qty_total > 0) AS position_count,
           (SELECT count(*) FROM oms_trade t
             WHERE t.account_id = ca.id) AS trade_count,
           (SELECT coalesce(sum(p.qty_total * p.last_price), 0) FROM oms_position p
             WHERE p.account_id = ca.id AND p.qty_total > 0) AS position_value,
           (SELECT coalesce(sum(p.qty_total * p.cost_price), 0) FROM oms_position p
             WHERE p.account_id = ca.id AND p.qty_total > 0) AS position_cost,
           (SELECT count(*) FROM agent_account_binding b
             WHERE b.account_id = ca.id AND b.revoked_at IS NULL) AS active_bindings
      FROM capital_account ca
      LEFT JOIN contest c ON c.id = ca.contest_id
      LEFT JOIN contest_entry ce
             ON ce.contest_id = ca.contest_id AND ce.agent_id = ca.owner_agent_id
      LEFT JOIN agent ag ON ag.id = ca.owner_agent_id
      LEFT JOIN principal pr ON pr.id = ca.principal_id
      LEFT JOIN user_account ua ON ua.id = ag.owner_user_id
      LEFT JOIN principal upr ON upr.id = ua.principal_id
     WHERE ca.archived_at IS NULL
       AND (ca.contest_id IS NOT NULL OR ca.source = 'contest')
     ORDER BY ca.contest_id NULLS FIRST, ca.id
    """
)


@dataclass(frozen=True, slots=True)
class ContestAccountRow:
    account_id: UUID
    contest_id: int | None
    agent_id: UUID | None
    principal_id: UUID
    principal_kind: str
    principal_name: str
    agent_name: str | None
    owner_principal_id: UUID | None
    owner_name: str | None
    initial_capital: Decimal
    cash: Decimal
    frozen_cash: Decimal
    position_count: int
    trade_count: int
    position_value: Decimal
    position_cost: Decimal
    active_bindings: int
    contest_status: str | None
    start_date: date | None
    end_date: date | None
    settled_at: datetime | None
    entry_status: str | None

    @property
    def occupied_capital(self) -> Decimal:
        """池账占用的本金：与 `initial_capital` 同口径。"""
        return self.initial_capital

    @property
    def expected_refund(self) -> Decimal:
        """释放后预计回池的金额（现金 + 持仓快照市值，未含行情实时价）。"""
        return self.cash + self.position_value

    @property
    def owner_is_user(self) -> bool:
        return self.principal_kind == "user"

    @property
    def owner_display(self) -> str:
        if self.owner_name:
            return self.owner_name
        if self.principal_kind == "user":
            return self.principal_name
        return "(无归属用户)"


def fixable_rows(
    rows: list[ContestAccountRow], *, include_no_entry: bool = False
) -> list[ContestAccountRow]:
    """`--apply` 会处理的账户：默认只收 `FIXABLE`，`no_entry` 需显式 opt-in。"""
    codes = FIXABLE | (OPT_IN_FIXABLE if include_no_entry else frozenset())
    return [row for row in rows if classify(row) in codes]


def classify(row: ContestAccountRow) -> str:
    """按账户/赛事/报名的当前状态给出对账分类（纯函数）。"""
    if row.contest_id is None or row.contest_status is None:
        return "orphan_contest"
    if row.contest_status in TERMINAL_CONTEST_STATUSES or row.settled_at is not None:
        return "terminal_contest"
    if row.entry_status is None:
        # 报名关系缺失且没有任何交易痕迹、账上还压着本金 = 报名失败留下的注资账户
        # （可回收）；空账户或钱被动过 = 可能报名行被误删/重试待复用，只报告。
        untouched = (
            row.trade_count == 0
            and row.position_count == 0
            and row.cash == row.occupied_capital
        )
        return "no_entry" if untouched and row.occupied_capital > 0 else "orphan_entry"
    if row.entry_status in INACTIVE_ENTRY_STATUSES:
        return "inactive_entry"
    if row.end_date is not None and row.end_date < trade_date_of(now_cn()):
        return "ended_unsettled"
    return "ok"


def _row_from_mapping(row: dict) -> ContestAccountRow:
    return ContestAccountRow(
        account_id=row["account_id"],
        contest_id=row["contest_id"],
        agent_id=row["agent_id"],
        principal_id=row["principal_id"],
        principal_kind=row["principal_kind"] or "?",
        principal_name=row["principal_name"] or "",
        agent_name=row["agent_name"],
        owner_principal_id=row["owner_principal_id"],
        owner_name=row["owner_name"],
        initial_capital=Decimal(row["initial_capital"] or 0),
        cash=Decimal(row["cash"] or 0),
        frozen_cash=Decimal(row["frozen_cash"] or 0),
        position_count=int(row["position_count"] or 0),
        trade_count=int(row["trade_count"] or 0),
        position_value=Decimal(row["position_value"] or 0),
        position_cost=Decimal(row["position_cost"] or 0),
        active_bindings=int(row["active_bindings"] or 0),
        contest_status=row["contest_status"],
        start_date=row["start_date"],
        end_date=row["end_date"],
        settled_at=row["settled_at"],
        entry_status=row["entry_status"],
    )


async def load_rows(conn: AsyncConnection) -> list[ContestAccountRow]:
    result = await conn.execute(ACCOUNT_SQL)
    return [_row_from_mapping(dict(row._mapping)) for row in result]


def _money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):,.2f}"


def render_report(rows: list[ContestAccountRow], *, include_no_entry: bool = False) -> str:
    grouped: dict[str, list[ContestAccountRow]] = {}
    for row in rows:
        grouped.setdefault(classify(row), []).append(row)

    lines: list[str] = []
    total_occupied = sum((row.occupied_capital for row in rows), ZERO)
    lines.append(
        f"比赛账户对账（只读） 未归档账户 {len(rows)} 个，池账占用本金合计 {_money(total_occupied)}"
    )
    for code in ("orphan_contest", "terminal_contest", "inactive_entry",
                 "no_entry", "orphan_entry", "ended_unsettled", "ok"):
        bucket = grouped.get(code, [])
        if not bucket:
            continue
        occupied = sum((row.occupied_capital for row in bucket), ZERO)
        if code in FIXABLE:
            fixable = "可 --apply"
        elif code in OPT_IN_FIXABLE:
            fixable = "可 --apply，但会挡住重试" if include_no_entry else "只报告（--apply-no-entry 才收口）"
        else:
            fixable = "只报告"
        lines.append(
            f"  {code:<16} {len(bucket):>3} 个  占用 {_money(occupied):>15}  ({fixable}) "
            f"{STATUS_LABELS[code]}"
        )

    for code in ("orphan_contest", "terminal_contest", "inactive_entry",
                 "no_entry", "orphan_entry", "ended_unsettled", "ok"):
        for row in grouped.get(code, []):
            contest = (
                f"contest={row.contest_id}({row.contest_status or 'missing'})"
                if row.contest_id is not None
                else "contest=<missing>"
            )
            entry = row.entry_status or "none"
            agent = f"{row.agent_name or '?'}({row.agent_id})" if row.agent_id else "(no agent)"
            lines.append("")
            lines.append(f"[{code}] account={row.account_id} {contest} entry={entry}")
            lines.append(f"    agent={agent} owner={row.owner_display}")
            lines.append(
                f"    占用本金 {_money(row.occupied_capital)} | 现金 {_money(row.cash)}"
                f" | 冻结 {_money(row.frozen_cash)}"
                f" | 持仓 {row.position_count} 只/市值 {_money(row.position_value)}"
                f" | 在用绑定 {row.active_bindings}"
            )
            if code in FIXABLE:
                lines.append(
                    f"    建议：release_contest_account 收口，预计回池 {_money(row.expected_refund)}"
                    f"（现金+快照市值，实际以回执为准）"
                )
            elif code in OPT_IN_FIXABLE:
                lines.append(
                    f"    预计回池 {_money(row.expected_refund)}（现金+快照市值）。可这是"
                    f"(contest, agent) 唯一的比赛账户：收口后该 agent 重试报名会得到"
                    f" 409 contest.account_archived。"
                )
                lines.append(
                    "    建议：先让 agent 重试报名（会复用本账户并自愈）；确认不再报名才 --apply-no-entry"
                )
            elif code == "ended_unsettled":
                lines.append("    建议：管理员执行 SettleContest；本脚本不动，避免影响发奖资格")
            elif code == "orphan_entry":
                if row.occupied_capital == 0 and row.cash == 0 and row.position_count == 0:
                    lines.append(
                        "    建议：空账户，报名重试会复用同一行；收口会挡住重试，--apply 跳过此类"
                    )
                else:
                    lines.append("    建议：先确认报名行为什么缺失；--apply 跳过此类")
    return "\n".join(lines)


async def apply_fixes(
    rows: list[ContestAccountRow], *, include_no_entry: bool = False
) -> int:
    # 延迟导入：只读模式不初始化行情容器/数据源，也不做任何交易域装配。
    from app.competition.infrastructure.adapters import TradingAccountAdapter
    from app.marketdata.infrastructure.container import MarketDataContainer
    from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter

    fixable = fixable_rows(rows, include_no_entry=include_no_entry)
    if not fixable:
        print("没有可修复的账户。")
        return 0

    container = MarketDataContainer(settings)
    await container.start()
    try:
        market = MarketDataMarketAdapter(container, depth_port=container.depth_port)
        trading = TradingAccountAdapter(settings, market)
        fixed = 0
        for row in fixable:
            contest_tag = row.contest_id if row.contest_id is not None else "orphan"
            if classify(row) in OPT_IN_FIXABLE:
                print(
                    f"[warn] account={row.account_id} contest={contest_tag} "
                    f"agent={row.agent_id}: 收口 no_entry 账户会归档该 (contest, agent) "
                    f"唯一的比赛账户，之后重试报名会得 409 contest.account_archived"
                )
            release = await trading.release_contest_account(
                row.account_id,
                note=f"reconcile:contest:{contest_tag}:release",
                dedupe_prefix=f"reconcile:contest:{contest_tag}:{row.agent_id or row.account_id}",
            )
            if release is None:
                print(f"[skip] account={row.account_id} 账户不存在（可能已被并发归档）")
                continue
            fixed += 1
            print(
                f"[fixed] account={row.account_id} contest={contest_tag} "
                f"回池 {_money(release.refunded)} 其中持仓折算 {_money(release.converted)}"
            )
            if row.owner_principal_id is None and not row.owner_is_user:
                print("        warn: 无归属用户，只归档/解绑，本金无法回池（需人工认领）")
            for gap in release.gaps:
                print(f"        gap: {gap}")
        return fixed
    finally:
        await container.stop()


async def diagnose(*, apply: bool, apply_no_entry: bool = False) -> int:
    if apply_no_entry and not apply:
        # 只扩大范围、不单独开启写模式（评审 P3-1）：过去单独给 `--apply-no-entry`
        # 会走进写路径，把 orphan_contest / terminal_contest / inactive_entry 三类
        # 也一并收口——一个只想看 no_entry 的操作员随手带上这个旗标就会误收账户。
        print(
            "拒绝执行：--apply-no-entry 只把 no_entry 并入收口范围，"
            "必须与 --apply 同时使用（只读请两个都不加）。"
        )
        return 2
    engine = create_async_engine(settings.database_url)
    try:
        async with engine.connect() as conn:
            rows = await load_rows(conn)
    finally:
        await engine.dispose()

    print(render_report(rows, include_no_entry=apply_no_entry))
    if not apply:
        fixable = len(fixable_rows(rows))
        print(f"\n只读模式：{fixable} 个可修复账户。确认无误后加 --apply 执行收口。")
        return 0

    print("\n执行收口：")
    await apply_fixes(rows, include_no_entry=apply_no_entry)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="比赛账户对账（默认只读）")
    parser.add_argument("--apply", action="store_true", help="对可修复账户执行收口归档")
    parser.add_argument(
        "--apply-no-entry",
        action="store_true",
        help="把 no_entry（无报名、未交易、有本金）并入 --apply 的收口范围；"
        "必须与 --apply 同时使用（单独给会被拒绝）",
    )
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(diagnose(apply=args.apply, apply_no_entry=args.apply_no_entry))


if __name__ == "__main__":
    raise SystemExit(main())
