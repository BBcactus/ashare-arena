"""紧急停止用例：读开关、翻转开关（置位/解除）。

只做两件事：落 `config` 一行 + 投 `system.kill_switch`（P0）。判断归 agent，
这里只是把「平台现在冻不冻」这个事实广播出去——谁收到谁自己决定撤单还是观望。
"""

from __future__ import annotations

from datetime import datetime

from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Frozen
from app.shared.kernel.time import now_cn, to_beijing_iso
from app.trading.domain.kill_switch import (
    CODE_KILL_SWITCH,
    KillSwitch,
)
from app.trading.domain.ports import TradingRepository

EVENT_KILL_SWITCH = "system.kill_switch"


def kill_switch_event(switch: KillSwitch, *, as_of: datetime) -> NewEvent:
    """每次翻转一条事件（dedupe 用时间戳，同一时刻只投一次）。"""
    return NewEvent(
        type=EVENT_KILL_SWITCH,
        subject_type="system",
        subject_id="kill_switch",
        payload={
            "enabled": switch.enabled,
            "by": switch.by,
            "reason": switch.reason,
            "hint": (
                "全局紧急停止生效中：一切新委托都被拒，撤单不受影响"
                if switch.enabled
                else "全局紧急停止已解除，可以继续下单"
            ),
        },
        dedupe_key=f"kill:{as_of.isoformat()}",
        origin=f"human:{switch.by or 'owner'}",
        as_of=as_of,
    )


async def read_switch(repo: TradingRepository) -> KillSwitch:
    return await repo.get_kill_switch()


async def set_switch(
    repo: TradingRepository,
    *,
    enabled: bool,
    by: str,
    reason: str = "",
    now: datetime | None = None,
) -> tuple[KillSwitch, bool]:
    """翻转开关并投事件。返回 (新状态, 是否真的变了) —— 重复置位不重复投事件。"""
    as_of = now or now_cn()
    current = await repo.get_kill_switch()
    if current.enabled == enabled:
        return current, False
    switch = KillSwitch(enabled=enabled, by=by, reason=reason, since=as_of)
    saved = await repo.set_kill_switch(switch, by=by, now=as_of)
    await repo.emit(kill_switch_event(saved, as_of=as_of))
    return saved, True


async def ensure_not_killed(repo: TradingRepository) -> None:
    """下单前置：置位中直接拒（买卖都拒，撤单不经过这里）。"""
    switch = await repo.get_kill_switch()
    if not switch.enabled:
        return
    raise Frozen(
        f"平台紧急停止中（{switch.reason or '管理员置位'}），一切新委托暂停；如需恢复请人工解除",
        code=CODE_KILL_SWITCH,
        detail={
            "enabled": True,
            "by": switch.by,
            "reason": switch.reason,
            "since": to_beijing_iso(switch.since) if switch.since else None,
        },
    )
