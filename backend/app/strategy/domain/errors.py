"""strategy 域异常：`code` 是 agent/前端判断的稳定错误码（见 `docs/observability.md`）。"""

from __future__ import annotations

from app.shared.kernel.errors import Conflict, DataUnavailable, Forbidden, InvalidArgument, NotFound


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


class RuleNotFound(NotFound):
    """策略规则不存在，或对当前调用者不可见（不泄露存在性，统一 404）。"""

    code = "strategy.rule_not_found"


class RuleVersionNotFound(NotFound):
    code = "strategy.rule_version_not_found"


class RuleKeyConflict(Conflict):
    code = "strategy.rule_key_conflict"


class SignalNotFound(NotFound):
    """策略信号不存在，或不属于该规则版本（不泄露存在性，统一 404）。"""

    code = "strategy.signal_not_found"


class RuleAdminReadonly(Forbidden):
    """管理员对策略规则只读（可紧急 pause/retire、可改账户开关，但不可创建/编辑）。"""

    code = "strategy.admin_readonly"


class RuleVersionLimitExceeded(Conflict):
    code = "strategy.rule_version_limit"


class RuleAccountNotFound(NotFound):
    code = "strategy.account_not_found"


class RuleAccountForbidden(Forbidden):
    code = "strategy.rule.account_forbidden"


class AccountSwitchForbidden(Forbidden):
    """agent 不能写账户策略开关（owner / admin 可写）。"""

    code = "strategy.account_switch_forbidden"


class RuleInvalidKey(InvalidArgument):
    code = "strategy.rule_invalid_key"


class JournalNotFound(NotFound):
    """日志不存在，或不属于当前用户/agent（不泄露存在性，统一 404）。"""

    code = "strategy.journal.not_found"


class FeatureDisabled(DataUnavailable):
    """规则执行功能未开启（`strategy_rules_enabled=false`）：影子/启用写接口 503。"""

    code = "strategy.feature_disabled"


class GateExpired(Conflict):
    """回放门槛已过期（`strategy_gate_valid_days` 自然日），需重跑门槛。"""

    code = "strategy.gate_expired"


class StateConflict(Conflict):
    """版本状态不满足动作前置（未达影子资格/状态不可启用等），409。"""

    code = "strategy.state_conflict"


class SwitchBlocked(Conflict):
    """总闸阻断（kill_switch / 账户开关 / autoexec / 预算非 active）。"""

    code = "strategy.switch_blocked"


__all__ = [
    "AccountSwitchForbidden",
    "FeatureDisabled",
    "GateExpired",
    "JournalNotFound",
    "PlaybookKeyConflict",
    "PlaybookNotFound",
    "PresetPlaybookProtected",
    "RoleNameConflict",
    "RoleNotFound",
    "RuleAccountForbidden",
    "RuleAccountNotFound",
    "RuleAdminReadonly",
    "RuleInvalidKey",
    "RuleKeyConflict",
    "RuleNotFound",
    "RuleVersionLimitExceeded",
    "RuleVersionNotFound",
    "SignalNotFound",
    "StateConflict",
    "SwitchBlocked",
    "TrialBudgetIdempotencyConflict",
    "TrialBudgetNotFound",
]
