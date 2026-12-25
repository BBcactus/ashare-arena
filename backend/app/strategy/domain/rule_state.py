"""策略规则版本生命周期状态机（item 637，纯领域）。

状态集合与设计 §5.1 一致（9 个，无「漂移中的 failed」）；S1 只落地
`draft → draft`（存草稿）与 `draft → validated`（两层校验通过）；其余转换
由 S2/S3 增补。
"""

from __future__ import annotations

from app.shared.kernel.errors import Conflict

STATUSES: tuple[str, ...] = (
    "draft",
    "validated",
    "replay_checked",
    "shadow",
    "active",
    "paused",
    "standby",
    "auto_stopped",
    "retired",
)
INITIAL_STATUS = "draft"
TERMINAL_STATUS = "retired"

#: S1 落地的合法状态转换（from, to）。
S1_TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("draft", "draft"),
        ("draft", "validated"),
    }
)

#: S1 动作 → (from, to)；未列出的动作/起点一律 `state.invalid_transition`。
S1_ACTIONS: dict[str, tuple[str, str]] = {
    "save_draft": ("draft", "draft"),
    "validate": ("draft", "validated"),
}

#: 自动停用原因全集（§5.7；S3 runner 用，S1 只固化码表防止漂移）。
AUTO_STOP_REASONS: frozenset[str] = frozenset(
    {
        "rejects_limit",
        "trial_budget_inactive",
        "trial_budget_mismatch",
        "trial_budget_rejected",
        "autoexec_disabled",
        "role_trading_disabled",
        "account_archived",
        "strategy_guard_unavailable",
        "order_error",
    }
)


class RuleStateInvalidTransition(Conflict):
    """非法状态转换（409）；状态不变、不写脏数据。"""

    code = "state.invalid_transition"


def is_valid_status(status: str) -> bool:
    return status in STATUSES


def can_transition(src: str, dst: str, *, transitions: frozenset[tuple[str, str]] | None = None) -> bool:
    table = S1_TRANSITIONS if transitions is None else transitions
    return (src, dst) in table


def next_status(current: str, action: str) -> str:
    """按 S1 动作表计算目标状态；不合法抛 `RuleStateInvalidTransition`。"""
    transition = S1_ACTIONS.get(action)
    if transition is None:
        raise RuleStateInvalidTransition(
            f"未知策略状态动作：{action}",
            detail={"action": action, "status": current},
        )
    src, dst = transition
    if current != src or not can_transition(current, dst):
        raise RuleStateInvalidTransition(
            f"当前状态 {current} 不允许动作 {action}",
            detail={"action": action, "from": current, "to": dst},
        )
    return dst


def auto_stop_reason(code: str) -> bool:
    """给定停用原因码是否属于 §5.7 全集。"""
    return code in AUTO_STOP_REASONS


__all__ = [
    "AUTO_STOP_REASONS",
    "INITIAL_STATUS",
    "S1_ACTIONS",
    "S1_TRANSITIONS",
    "STATUSES",
    "TERMINAL_STATUS",
    "RuleStateInvalidTransition",
    "auto_stop_reason",
    "can_transition",
    "is_valid_status",
    "next_status",
]
