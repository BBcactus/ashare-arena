"""比赛账户交易闸门（item 361）：报名后账户锁定，赛期内才允许开仓。

**只有这一处判据**：`place_order` 在角色闸门之后调用，其它入口（撤单、查询、持仓、
资金/流水读取）都不经过这里——锁的是「开新仓」，不是「看账户」。

为什么只拦 BUY：
- 未开赛的账户不可能有持仓（建户即锁定），买不了就等于「无法交易」；
- 已取消 / 已结算的账户可能还有持仓，挡住平仓会造出裸仓——与角色闸门
  （`role.trading_disabled`）同一条风控口径：闸门只约束开仓，平仓与撤单永远放行。
"""
from __future__ import annotations

from datetime import date

from app.shared.kernel.errors import Forbidden
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import Account
from app.trading.domain.ports import TradingRepository

#: 报名期（applying / published / draft）：账户已建但比赛没开，锁定开仓。
CODE_CONTEST_NOT_STARTED = "contest.not_started"
#: 赛事取消：账户保留可平仓，但不能开新仓。
CODE_CONTEST_CANCELLED = "contest.cancelled"
#: 赛期已过（settling / finished / archived）：不再放行开仓。
CODE_CONTEST_FINISHED = "contest.finished"
#: 账户挂着 contest_id 但比赛行不存在（数据不一致）：fail-closed。
CODE_CONTEST_MISSING = "contest.not_found"


async def ensure_contest_trading_open(
    repo: TradingRepository,
    account: Account,
    *,
    side: Side,
    today: date,
) -> None:
    """比赛账户只在 `phase == running` 时允许开仓；非比赛账户与卖单直接放行。

    `today` 由调用方传交易日（`trade_date_of(now)`），闸门本身不取时钟，便于测试。
    """
    if side is not Side.BUY or not account.is_contest or account.contest_id is None:
        return

    gate = await repo.contest_trade_gate(account.contest_id)
    if gate is None:
        raise Forbidden(
            f"比赛账户所属比赛 {account.contest_id} 不存在，不能开仓",
            code=CODE_CONTEST_MISSING,
            detail={"contest_id": account.contest_id, "account_id": str(account.id)},
        )

    phase = gate.phase(today)
    detail = {
        "contest_id": gate.contest_id,
        "contest": gate.name,
        "status": gate.status,
        "phase": phase,
        "side": str(side),
    }
    if phase == "running":
        return
    if phase == "cancelled":
        raise Forbidden(
            f"比赛「{gate.name}」已取消，账户不能开仓；平仓与撤单不受限",
            code=CODE_CONTEST_CANCELLED,
            detail={**detail, "hint": "赛事已取消，资金与持仓请等管理员处理"},
        )
    if phase in ("settling", "finished", "archived"):
        raise Forbidden(
            f"比赛「{gate.name}」已结束（{phase}），账户不能开仓；平仓与撤单不受限",
            code=CODE_CONTEST_FINISHED,
            detail={**detail, "hint": "比赛结算后账户只读，开仓请用个人账户或报名新赛事"},
        )
    # applying / published / draft：报名期账户已预划，等开赛日自动解锁。
    raise Forbidden(
        f"比赛「{gate.name}」未开赛（status={gate.status}），账户锁定，"
        f"开赛后自动解锁交易；开赛日 {gate.start_date.isoformat()}",
        code=CODE_CONTEST_NOT_STARTED,
        detail={
            **detail,
            "start_date": gate.start_date.isoformat(),
            "end_date": gate.end_date.isoformat(),
            "hint": "报名期只能查询与持仓查看；到 start_date 后自动允许开仓",
        },
    )
