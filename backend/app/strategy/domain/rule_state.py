"""策略规则版本生命周期状态机（item 637 S1 / item 640 S2，纯领域）。

状态集合与设计 §5.1 一致（9 个，无「漂移中的 failed」）；
S1 落地 `draft → draft`（存草稿）与 `draft → validated`（两层校验通过）；
S2 追加 `validated → replay_checked`（回放门槛通过）、
`replay_checked → shadow`（进影子）、
`shadow/standby/auto_stopped/paused → active`（启用，四来源全部开放）；
其余转换（pause/resume/retire/auto_stop）由 S3 增补。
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

#: S2 落地的合法状态转换（设计 §5.2 #5/#6/#7）。
S2_TRANSITIONS: frozenset[tuple[str, str]] = S1_TRANSITIONS | frozenset(
    {
        ("validated", "replay_checked"),
        ("replay_checked", "shadow"),
        ("shadow", "active"),
        ("standby", "active"),
        ("auto_stopped", "active"),
        ("paused", "active"),
    }
)

#: S2 动作 → (from, to)。`record_gate` 仅在门槛通过时调用；门槛失败版本留在 `validated`。
S2_ACTIONS: dict[str, tuple[str, str]] = {
    **S1_ACTIONS,
    "record_gate": ("validated", "replay_checked"),
    "enter_shadow": ("replay_checked", "shadow"),
    "activate": ("shadow", "active"),
}

#: S3 执行层状态转换（设计 §5.2 #8–#11）：暂停 / 恢复 / 退役 / 自动停用 / 降级 standby。
S3_TRANSITIONS: frozenset[tuple[str, str]] = S2_TRANSITIONS | frozenset(
    {
        ("active", "paused"),
        ("standby", "paused"),
        ("paused", "active"),
        ("standby", "active"),
        ("auto_stopped", "active"),
        ("active", "auto_stopped"),
        ("active", "standby"),
        ("validated", "retired"),
        ("replay_checked", "retired"),
        ("shadow", "retired"),
        ("active", "retired"),
        ("paused", "retired"),
        ("standby", "retired"),
        ("auto_stopped", "retired"),
        ("draft", "retired"),
    }
)

#: S3 动作 → (from, to)；`pause` 同时允许 active/standby，`resume` 允许 paused/standby/auto_stopped。
S3_ACTIONS: dict[str, tuple[str, str]] = {
    **S2_ACTIONS,
    "pause": ("active", "paused"),
    "resume": ("paused", "active"),
    "standby": ("active", "standby"),
    "auto_stop": ("active", "auto_stopped"),
    "retire": ("active", "retired"),
}

#: 各动作允许的来源状态集合（一个动作对多个起点时以此为准）。
S3_ACTION_SOURCES: dict[str, frozenset[str]] = {
    "pause": frozenset({"active", "standby"}),
    "resume": frozenset({"paused", "standby", "auto_stopped"}),
    "standby": frozenset({"active"}),
    "auto_stop": frozenset({"active"}),
    "retire": frozenset(STATUSES) - {TERMINAL_STATUS},
}

#: 启用动作（§5.2 #7）允许的来源状态：shadow/standby/auto_stopped/paused → active。
ACTIVATE_SOURCES: frozenset[str] = frozenset({"shadow", "standby", "auto_stopped", "paused"})

#: 回放门槛可重跑的状态（§5.3：门槛过期后启用/恢复前需重跑；已进影子/暂停/自动停用也可重跑）。
#: 仅 `validated` 在门槛通过时转 `replay_checked`；其余状态（含 `standby`：被新版本
#: 降级的旧版本，门槛过期后需要在原地重跑才能 resume）保持原状态、只更新 replay_gate_id。
GATE_RERUN_STATUSES: frozenset[str] = frozenset(
    {"validated", "replay_checked", "shadow", "paused", "standby", "auto_stopped"}
)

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
    table = S2_TRANSITIONS if transitions is None else transitions
    return (src, dst) in table


def next_status(current: str, action: str) -> str:
    """按动作表计算目标状态；不合法抛 `RuleStateInvalidTransition`。

    `activate` 动作允许从 `shadow`/`standby`/`auto_stopped`/`paused` 进入 `active`
    （设计 §5.2 #7）；S2 用例层只开放 `shadow → active` 子集。
    """
    if action == "activate":
        if current not in ACTIVATE_SOURCES:
            raise RuleStateInvalidTransition(
                f"当前状态 {current} 不允许动作 {action}",
                detail={"action": action, "from": current, "to": "active"},
            )
        return "active"
    if action in S3_ACTION_SOURCES:
        sources = S3_ACTION_SOURCES[action]
        if current not in sources:
            raise RuleStateInvalidTransition(
                f"当前状态 {current} 不允许动作 {action}",
                detail={"action": action, "from": current, "to": S3_ACTIONS[action][1]},
            )
        return S3_ACTIONS[action][1]
    transition = S2_ACTIONS.get(action)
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


def can_rerun_gate(status: str) -> bool:
    """当前状态是否允许重跑回放门槛（draft/active/retired 拒绝）。"""
    return status in GATE_RERUN_STATUSES


__all__ = [
    "ACTIVATE_SOURCES",
    "AUTO_STOP_REASONS",
    "GATE_RERUN_STATUSES",
    "INITIAL_STATUS",
    "S1_ACTIONS",
    "S1_TRANSITIONS",
    "S2_ACTIONS",
    "S2_TRANSITIONS",
    "S3_ACTIONS",
    "S3_ACTION_SOURCES",
    "S3_TRANSITIONS",
    "STATUSES",
    "TERMINAL_STATUS",
    "RuleStateInvalidTransition",
    "auto_stop_reason",
    "can_rerun_gate",
    "can_transition",
    "is_valid_status",
    "next_status",
]
