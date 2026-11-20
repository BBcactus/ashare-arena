"""auto_level 授权关卡（docs/risk-control.md §七 第 1 关）。

三档语义（与前端展示一致）：
- L2 全自动：正常下单
- L1 半自动：下单必须显式确认（`confirmed=True`），否则拒 `risk.auto_level.needs_confirm`
- L0 只读：任何下单都拒 `risk.auto_level.readonly`

**只拦「开新仓/加仓的主动交易」也拦卖**——L0 是只读 agent，连平仓指令都要人来发；
非 L0 的平仓不受 `confirmed` 约束，避免用户被自己的半自动卡住出不来。
"""

from __future__ import annotations

from enum import StrEnum

from app.shared.kernel.errors import Forbidden

CODE_READONLY = "risk.auto_level.readonly"
CODE_NEEDS_CONFIRM = "risk.auto_level.needs_confirm"


class AutoLevel(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"


def parse_level(value: str | None) -> AutoLevel:
    """未知值一律按最严（L0）处理——授权字段脏了宁可拦，不可放。"""
    try:
        return AutoLevel(str(value))
    except ValueError:
        return AutoLevel.L0


def check_auto_level(level: str | None, *, side: str, confirmed: bool) -> None:
    """`level` 为 None/空 = 调用方没提供授权档位（脚本、巡检、内部路径），不设关卡。

    脏值（非 L0/L1/L2 的字符串）仍按 L0 拒绝：能给出错值的地方就该拦住。
    """
    if level is None or str(level).strip() == "":
        return
    parsed = parse_level(level)
    if parsed is AutoLevel.L2:
        return
    if parsed is AutoLevel.L0:
        raise Forbidden(
            "该 agent 是只读档（L0），不能下单；要交易请把 auto_level 调到 L1/L2",
            code=CODE_READONLY,
            detail={"auto_level": parsed.value},
        )
    # L1：开仓必须确认；卖出放行，保证半自动也能止损离场
    if side.lower() == "buy" and not confirmed:
        raise Forbidden(
            "该 agent 是半自动档（L1），下单需要在请求里带 confirmed=true",
            code=CODE_NEEDS_CONFIRM,
            detail={"auto_level": parsed.value, "side": side},
        )
