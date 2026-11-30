"""比赛账户闸门：交易（item 361）+ 本金（item 374）+ 绑定（item 378）。

**只有这一处判据**：`place_order` 在角色闸门之后调用 `ensure_contest_trading_open`，
`AllocateCapital` 在归属校验之后调用 `ensure_contest_topup_allowed`，`UnbindAccount`
在撤销绑定之前调用 `ensure_contest_binding_unlockable`；其它入口（撤单、查询、持仓、
资金/流水读取）都不经过这里——锁的是「开新仓」「加本金」「换操作者」，不是「看账户」。

为什么只拦 BUY：
- 未开赛的账户不可能有持仓（建户即锁定），买不了就等于「无法交易」；
- 已取消 / 已结算的账户可能还有持仓，挡住平仓会造出裸仓——与角色闸门
  （`role.trading_disabled`）同一条风控口径：闸门只约束开仓，平仓与撤单永远放行。
"""
from __future__ import annotations

from datetime import date

from app.shared.kernel.errors import Conflict, Forbidden
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import Account
from app.trading.domain.ports import ContestTradeGate, TradingRepository

#: 报名期（applying / published / draft）：账户已建但比赛没开，锁定开仓。
CODE_CONTEST_NOT_STARTED = "contest.not_started"
#: 赛事取消：账户保留可平仓，但不能开新仓。
CODE_CONTEST_CANCELLED = "contest.cancelled"
#: 赛期已过（settling / finished / archived）：不再放行开仓。
CODE_CONTEST_FINISHED = "contest.finished"
#: 账户挂着 contest_id 但比赛行不存在（数据不一致）：fail-closed。
CODE_CONTEST_MISSING = "contest.not_found"
#: 比赛账户追加本金（item 374）：入金只有「报名首次注资」一条通道。
CODE_CONTEST_TOPUP_FORBIDDEN = "contest.topup_forbidden"
#: 赛期内解绑比赛账户（item 378）：用户不可解，系统动作（赛后归档 / 管理员 / agent 删除）照常。
CODE_CONTEST_BINDING_LOCKED = "account.contest_locked"
CONTEST_BINDING_LOCK_MESSAGE = "比赛账户在赛期内与参赛 agent 强绑定，不可解绑"

#: 绑定锁定的相位：口径同 `competition.domain.models.CONTEST_LOCKED_PHASES`。
#: 跨域只认字符串契约（`ContestTradeGate.phase` 的返回值），不 import 对方领域模型。
BINDING_LOCKED_PHASES: tuple[str, ...] = ("applying", "running", "settling")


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


async def ensure_contest_topup_allowed(
    repo: TradingRepository,
    account: Account,
    *,
    today: date,
) -> None:
    """比赛账户一律拒绝追加本金；首次注资由调用方显式跳过本闸。

    为什么按「账户是不是比赛账户」拦、而不看 `allow_transfer` 或当前 phase：
    比赛比的是同一笔 `initial_capital` 下的收益率，报名后随时能加钱等于允许翻本，
    破坏同一起跑线。所以从报名建户到结算归档，比赛账户只认报名时那一次注资，
    任何阶段（applying → running → settling/finished/archived）都拒。出金是另一条路
    （赛后归档回流 `refund_archived_account`），不经过这里。

    `today` 由调用方传交易日，闸门本身不取时钟；detail 里的 phase 只为让调用方
    知道账户处在哪个生命周期阶段，不参与放行判断。
    """
    if not account.is_contest or account.contest_id is None:
        return

    gate = await repo.contest_trade_gate(account.contest_id)
    if gate is None:
        # fail-closed：账户挂着 contest_id 却读不到比赛，先拒绝，别让钱进一个无主账户
        raise Conflict(
            f"比赛账户所属比赛 {account.contest_id} 不存在，不能分配本金",
            code=CODE_CONTEST_MISSING,
            detail={"contest_id": account.contest_id, "account_id": str(account.id)},
        )

    raise Conflict(
        "比赛账户在赛期内不可追加本金",
        code=CODE_CONTEST_TOPUP_FORBIDDEN,
        detail={
            "contest_id": gate.contest_id,
            "contest": gate.name,
            "status": gate.status,
            "phase": gate.phase(today),
            "account_id": str(account.id),
            "start_date": gate.start_date.isoformat(),
            "end_date": gate.end_date.isoformat(),
            "hint": "比赛账户的资金在报名时按 initial_capital 一次性划入；"
            "赛内盈亏都留在账户里，赛后按名次结算归档回流",
        },
    )


def contest_binding_lock(
    gate: ContestTradeGate | None,
    *,
    today: date,
    account_id: object | None = None,
    contest_id: int | None = None,
) -> dict[str, object]:
    """比赛账户在控制台要显示的锁定信息（item 378）。

    只读投影，不抛异常：前端要不要禁用「解绑」按钮、禁用理由是什么，都从这几个字段读，
    不必自己再算相位。`gate is None`（账户挂着 `contest_id` 但比赛行读不到）按**锁定**
    处理，与交易闸门同一条 fail-closed 口径——数据不一致时宁可拦住，也不要放一个
    没人管得住的账户跑出去。
    """
    if gate is None:
        return {
            "contest_id": contest_id,
            "contest": None,
            "contest_phase": None,
            "binding_locked": True,
            "binding_lock_reason": "账户所属比赛不存在，暂不可解绑（数据待修）",
            "account_id": str(account_id) if account_id is not None else None,
        }
    phase = gate.phase(today)
    locked = phase in BINDING_LOCKED_PHASES
    return {
        "contest_id": gate.contest_id,
        "contest": gate.name,
        "contest_phase": phase,
        "binding_locked": locked,
        "binding_lock_reason": CONTEST_BINDING_LOCK_MESSAGE if locked else None,
        "account_id": str(account_id) if account_id is not None else None,
    }


async def ensure_contest_binding_unlockable(
    repo: TradingRepository,
    account: Account,
    *,
    today: date,
) -> None:
    """赛期内禁止解绑比赛账户（item 378）；非比赛账户与赛外相位直接放行。

    为什么锁「解绑」而不是「改绑」：绑定行是账户与操作者之间唯一的授权，撤掉它之后
    比赛账户会变成没人能下单的孤岛（成绩还算它的名次），而比赛要的是「同一笔本金、
    同一个 agent 从头跑到尾」。所以赛期内只允许系统动作改绑：
    赛后归档（`ReleaseContestAccount` → `ArchiveAccount`）、管理员处置、agent 删除。

    判据只看相位，不看谁在调用——系统动作由调用方传 `by_system=True` 跳过本闸
    （`UnbindAccount` 的入参），避免在这里维护一张「允许的角色」白名单。
    """
    if not account.is_contest or account.contest_id is None:
        return

    gate = await repo.contest_trade_gate(account.contest_id)
    lock = contest_binding_lock(
        gate, today=today, account_id=account.id, contest_id=account.contest_id
    )
    if not lock["binding_locked"]:
        return
    raise Conflict(
        CONTEST_BINDING_LOCK_MESSAGE,
        code=CODE_CONTEST_BINDING_LOCKED,
        detail={
            **{k: v for k, v in lock.items() if k != "account_id"},
            "account_id": str(account.id),
            "status": gate.status if gate is not None else None,
            "start_date": gate.start_date.isoformat() if gate is not None else None,
            "end_date": gate.end_date.isoformat() if gate is not None else None,
            "agent_id": str(account.owner_agent_id) if account.owner_agent_id else None,
            "hint": "赛期内账户与参赛 agent 强绑定；赛事结算归档后自动解除，"
            "如需强制处置请联系管理员",
        },
    )
