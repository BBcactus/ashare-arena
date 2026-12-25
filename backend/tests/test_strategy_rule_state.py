"""item 641 S3：策略规则版本状态机全路径（纯领域）。"""

from __future__ import annotations

import pytest

from app.strategy.domain.rule_state import (
    ACTIVATE_SOURCES,
    AUTO_STOP_REASONS,
    S3_TRANSITIONS,
    STATUSES,
    RuleStateInvalidTransition,
    auto_stop_reason,
    can_rerun_gate,
    can_transition,
    next_status,
)


def test_status_set_has_nine_states_without_failed() -> None:
    assert len(STATUSES) == 9
    assert "failed" not in STATUSES
    assert set(STATUSES) == {
        "draft",
        "validated",
        "replay_checked",
        "shadow",
        "active",
        "paused",
        "standby",
        "auto_stopped",
        "retired",
    }


@pytest.mark.parametrize("src", ["active", "standby"])
def test_pause_from_active_or_standby(src: str) -> None:
    assert next_status(src, "pause") == "paused"
    assert ("active" if src == "active" else "standby", "paused") in S3_TRANSITIONS


@pytest.mark.parametrize("src", ["draft", "validated", "replay_checked", "shadow", "paused", "auto_stopped", "retired"])
def test_pause_rejected_from_other_states(src: str) -> None:
    with pytest.raises(RuleStateInvalidTransition):
        next_status(src, "pause")


@pytest.mark.parametrize("src", ["paused", "standby", "auto_stopped"])
def test_resume_to_active_from_three_sources(src: str) -> None:
    assert next_status(src, "resume") == "active"


@pytest.mark.parametrize("src", ["draft", "validated", "replay_checked", "shadow", "active", "retired"])
def test_resume_rejected_from_other_states(src: str) -> None:
    with pytest.raises(RuleStateInvalidTransition):
        next_status(src, "resume")


def test_standby_and_auto_stop_only_from_active() -> None:
    assert next_status("active", "standby") == "standby"
    assert next_status("active", "auto_stop") == "auto_stopped"
    for src in ("draft", "validated", "replay_checked", "shadow", "paused", "standby", "auto_stopped", "retired"):
        with pytest.raises(RuleStateInvalidTransition):
            next_status(src, "standby")
        with pytest.raises(RuleStateInvalidTransition):
            next_status(src, "auto_stop")


@pytest.mark.parametrize("src", [s for s in STATUSES if s != "retired"])
def test_retire_from_any_non_retired(src: str) -> None:
    assert next_status(src, "retire") == "retired"


def test_retire_terminal_rejected() -> None:
    with pytest.raises(RuleStateInvalidTransition):
        next_status("retired", "retire")


@pytest.mark.parametrize("src", sorted(ACTIVATE_SOURCES))
def test_activate_sources(src: str) -> None:
    assert next_status(src, "activate") == "active"


@pytest.mark.parametrize("src", ["draft", "validated", "replay_checked", "active", "retired"])
def test_activate_rejected_for_other_sources(src: str) -> None:
    with pytest.raises(RuleStateInvalidTransition):
        next_status(src, "activate")


def test_s2_actions_still_work() -> None:
    assert next_status("draft", "save_draft") == "draft"
    assert next_status("draft", "validate") == "validated"
    assert next_status("validated", "record_gate") == "replay_checked"
    assert next_status("replay_checked", "enter_shadow") == "shadow"


def test_unknown_action_raises() -> None:
    with pytest.raises(RuleStateInvalidTransition):
        next_status("active", "bogus")


def test_can_transition_default_is_s2_table() -> None:
    assert can_transition("shadow", "active") is True
    # S3 转换不在默认表里，需要显式传表
    assert can_transition("active", "paused") is False
    assert can_transition("active", "paused", transitions=S3_TRANSITIONS) is True


def test_auto_stop_reasons_cover_design_nine() -> None:
    assert AUTO_STOP_REASONS == {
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
    for reason in AUTO_STOP_REASONS:
        assert auto_stop_reason(reason) is True
    assert auto_stop_reason("fill_rejected") is False
    assert auto_stop_reason("kill_switch") is False


def test_can_rerun_gate_states() -> None:
    for status in ("validated", "replay_checked", "shadow", "paused", "auto_stopped"):
        assert can_rerun_gate(status) is True
    for status in ("draft", "active", "standby", "retired"):
        assert can_rerun_gate(status) is False
