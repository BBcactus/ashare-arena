"""资金变化事件（item 273-S2b）：`trading.capital_changed` 的唯一构造入口。

为什么放在 shared 而不是 trading：**两个领域都发它**——`trading` 的资金池分配/撤回/充值/归档，
`competition` 的入金/报名费/奖金/退款。事件契约只有一份（`docs/event-catalog.md`）、
payload 形状只有一处实现，才不会出现「trading 发的和 competition 发的字段不一样」，
让 listener 的 `capital_delta` 渲染要写两套分支。

约束（`docs/design/system-prompt-composition.md` §5.8.2）：

- **必须定向**：payload 带 `agent_id`（业务事实）+ `target_agent_id`（投递定向键），
  A 的资金变化不叫醒 B；池级变化由调用方按 agent 各发一条，这里不接受 `agent_id=None`。
- 金额按「分」量化后用字符串传（`Decimal` 不进 JSON 浮点）；
- `as_of` 用**账务发生时间**（不是事件入库时间），dedupe 也用它；
- 不携带重建指令：资金变化只进 `capital_delta`，`rebuild_key` 不含资金。
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from app.shared.events.domain.models import NewEvent, Severity
from app.shared.kernel.errors import InvalidArgument

#: 资金变化的来源（`docs/event-catalog.md` 与 §5.8.2 的枚举，改这里先改文档）。
CAPITAL_KINDS: frozenset[str] = frozenset(
    {
        "allocate",
        "withdraw",
        "pool_topup",
        "pool_withdraw",
        "contest_fund",
        "contest_fee",
        "contest_prize",
        "contest_refund",
        "account_archived",
    }
)

#: 账户类型：个人账户 / 比赛专用账户。
ACCOUNT_KIND_PERSONAL = "personal"
ACCOUNT_KIND_CONTEST = "contest"

_CENT = Decimal("0.01")


def _money_text(value: Decimal | float | str | None) -> str | None:
    """金额 → 「分」为精度的字符串；None 原样返回（表示「这次没这个数字」）。"""
    if value is None:
        return None
    amount = Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)
    return str(amount)


def capital_changed_event(
    *,
    agent_id: UUID,
    account_id: UUID,
    kind: str,
    as_of: datetime,
    amount: Decimal | float | str | None = None,
    total: Decimal | float | str | None = None,
    available: Decimal | float | str | None = None,
    account_kind: str = ACCOUNT_KIND_PERSONAL,
    contest_id: int | None = None,
    reason: str = "",
    by: str = "",
    origin: str = "trading",
) -> NewEvent:
    """构造一条定向的资金变化事件（P1：钱变了要立即提醒，不能等同类事件合并）。"""
    if kind not in CAPITAL_KINDS:
        raise InvalidArgument(
            f"未知的资金变化类型：{kind}",
            code="capital.kind_invalid",
            detail={"kind": kind, "allowed": sorted(CAPITAL_KINDS)},
        )
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        # 投递定向键：`matching.targeted_away` 只认它，别的 agent 收不到这条
        "target_agent_id": agent_id,
        "account_id": account_id,
        "account_kind": account_kind,
        "contest_id": contest_id,
        "kind": kind,
        "amount": _money_text(amount),
        "total": _money_text(total),
        "available": _money_text(available),
        "as_of": as_of.isoformat(),
        "reason": reason,
        "by": by,
    }
    return NewEvent(
        type="trading.capital_changed",
        subject_type="account",
        subject_id=str(account_id),
        payload=payload,
        dedupe_key=f"capital:{agent_id}:{account_id}:{kind}:{as_of.isoformat()}",
        origin=origin,
        severity=int(Severity.P1),
        as_of=as_of,
    )
