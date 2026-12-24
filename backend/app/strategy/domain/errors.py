"""strategy 域异常：`code` 是 agent/前端判断的稳定错误码（见 `docs/observability.md`）。"""

from __future__ import annotations

from app.shared.kernel.errors import Conflict, NotFound


class PlaybookNotFound(NotFound):
    code = "strategy.playbook.not_found"


class PlaybookKeyConflict(Conflict):
    code = "strategy.playbook.key_conflict"


class PresetPlaybookProtected(Conflict):
    """预设打法是公共基线：不允许删除（只能改），删了会让引用它的角色/账户失去执行规则。"""

    code = "playbook.preset_protected"


class RoleNotFound(NotFound):
    code = "strategy.role.not_found"


class RoleNameConflict(Conflict):
    code = "strategy.role.name_conflict"


class TrialBudgetNotFound(NotFound):
    """试验预算不存在，或不属于当前账户/用户/agent（不泄露存在性，统一 404）。"""

    code = "strategy.trial_budget.not_found"


class TrialBudgetIdempotencyConflict(Conflict):
    """幂等键并发写入冲突：应用层回滚后按同键重查返回既有试验（重放）。"""

    code = "strategy.trial_budget.idempotency_conflict"


class JournalNotFound(NotFound):
    """日志不存在，或不属于当前用户/agent（不泄露存在性，统一 404）。"""

    code = "strategy.journal.not_found"


__all__ = [
    "JournalNotFound",
    "PlaybookKeyConflict",
    "PlaybookNotFound",
    "PresetPlaybookProtected",
    "RoleNameConflict",
    "RoleNotFound",
    "TrialBudgetIdempotencyConflict",
    "TrialBudgetNotFound",
]
