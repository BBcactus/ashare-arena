"""会话策略（#362 定稿 §2.8）：三模式 / 跨日刷新 / 脏值收口。

锁的行为口径：

- `continuous`（默认）跨北京自然日也复用，但 prompt 必带「跨日刷新」；
- `daily` 北京自然日一变就重建；
- `idle` 超过窗口重建，窗口为 0 时退回 continuous，不静默变成每轮重建；
- 策略是 agent 配置，`ARENA_ACP_REUSE` 只做本机覆盖，且不能把账户已关的复用打开。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    session_reuse_decision,
)
from app.agent.listener.session_policy import (
    DEFAULT_SESSION_MODE,
    MODE_CONTINUOUS,
    MODE_DAILY,
    MODE_IDLE,
    context_refresh_text,
    parse_policy,
    policy_summary,
    policy_verdict,
)

CN = timezone(timedelta(hours=8))
# 2027-01-14 23:30 北京 → 2027-01-15 00:10 北京（同一个 UTC 日也可能跨北京日）
BEFORE_MIDNIGHT = datetime(2027, 1, 14, 23, 30, tzinfo=CN).timestamp()
AFTER_MIDNIGHT = datetime(2027, 1, 15, 0, 10, tzinfo=CN).timestamp()
SAME_DAY_LATER = datetime(2027, 1, 15, 10, 0, tzinfo=CN).timestamp()
SAME_DAY_EARLIER = datetime(2027, 1, 15, 8, 0, tzinfo=CN).timestamp()


def _record(ended_at: float, **over: object) -> SessionRecord:
    base: dict[str, object] = {
        "session_id": "sess-old",
        "workdir": "wd:test",
        "ended_at": ended_at,
        "stop_reason": "end_turn",
        "rebuild_key": "rk:same",
    }
    base.update(over)
    return SessionRecord(**base)  # type: ignore[arg-type]


def test_default_policy_is_continuous_and_never_rebuilds_by_day() -> None:
    policy = parse_policy({}, enabled=True, env={})

    assert policy.mode == DEFAULT_SESSION_MODE == MODE_CONTINUOUS
    assert policy.reuse_enabled is True
    assert policy_verdict(ended_at=BEFORE_MIDNIGHT, now=SAME_DAY_LATER, policy=policy) == ""


def test_daily_mode_rebuilds_across_beijing_day_but_not_within() -> None:
    policy = parse_policy({"mode": "daily"}, enabled=True, env={})

    assert policy.mode == MODE_DAILY
    assert policy_verdict(ended_at=BEFORE_MIDNIGHT, now=AFTER_MIDNIGHT, policy=policy)
    assert "北京自然日" in policy_verdict(
        ended_at=BEFORE_MIDNIGHT, now=AFTER_MIDNIGHT, policy=policy
    )
    assert policy_verdict(ended_at=AFTER_MIDNIGHT, now=SAME_DAY_LATER, policy=policy) == ""


def test_idle_mode_uses_window_and_zero_window_falls_back_to_continuous() -> None:
    idle = parse_policy({"mode": "idle", "idle_minutes": 30}, enabled=True, env={})
    assert idle.mode == MODE_IDLE
    assert policy_verdict(ended_at=BEFORE_MIDNIGHT, now=BEFORE_MIDNIGHT + 31 * 60, policy=idle)
    assert policy_verdict(ended_at=BEFORE_MIDNIGHT, now=BEFORE_MIDNIGHT + 29 * 60, policy=idle) == ""

    # 选了 idle 却没给窗口：没有可执行条件，不能悄悄变成每轮重建
    fallback = parse_policy({"mode": "idle", "idle_minutes": 0}, enabled=True, env={})
    assert fallback.mode == MODE_CONTINUOUS
    assert fallback.idle_minutes == 0


def test_dirty_policy_values_fall_back_safely() -> None:
    policy = parse_policy(
        {
            "mode": "whenever",
            "idle_minutes": -5,
            "rotate_tokens": "not-a-number",
            "handoff_turns": 999,
        },
        enabled=True,
        env={},
        default_rotate_tokens=1234,
        default_handoff_turns=8,
    )

    assert policy.mode == MODE_CONTINUOUS
    assert policy.idle_minutes == 0
    assert policy.rotate_tokens == 1234  # 配错按调用方默认，不把保险丝拆掉
    assert policy.handoff_turns == 50  # 服务端上限


def test_local_env_can_disable_but_never_enable_owner_disabled_reuse() -> None:
    disabled = parse_policy({}, enabled=False, env={"ARENA_ACP_REUSE": "1"})
    assert disabled.reuse_enabled is False

    overridden = parse_policy({}, enabled=True, env={"ARENA_ACP_REUSE": "0"})
    assert overridden.reuse_enabled is False

    # 没写就不覆盖账户设置
    assert parse_policy({}, enabled=True, env={}).reuse_enabled is True


def test_context_refresh_only_appears_across_days_and_mentions_both_dates() -> None:
    assert context_refresh_text(SAME_DAY_EARLIER, now=SAME_DAY_LATER) == ""

    text = context_refresh_text(BEFORE_MIDNIGHT, now=AFTER_MIDNIGHT)

    assert "跨日刷新" in text
    assert "2027-01-14 23:30" in text and "2027-01-15 00:10" in text
    # 不换会话≠不刷新事实：日期/行情/规则一律以本轮工具 as_of 为准
    assert "as_of" in text
    assert "不要沿用上一轮结论" in text


def test_policy_summary_is_stable_for_api_and_admin() -> None:
    summary = policy_summary(parse_policy({"mode": "daily", "handoff_turns": 4}, enabled=True, env={}))

    assert summary == {
        "mode": "daily",
        "mode_label": "每日重建",
        "idle_minutes": 0,
        "reuse_enabled": True,
        "rotate_tokens": 0,
        "handoff_turns": 4,
    }


def test_shared_decision_keeps_reason_and_rotation_in_sync() -> None:
    daily = parse_policy({"mode": "daily"}, enabled=True, env={})
    reason, rotate = session_reuse_decision(
        _record(BEFORE_MIDNIGHT),
        rebuild_key="rk:same",
        workdir="wd:test",
        now=AFTER_MIDNIGHT,
        policy=daily,
    )
    assert "北京自然日" in reason and rotate == ""

    # 同日且无轮换请求：真的复用，不会因为「策略是 daily」就每轮重建
    reason, rotate = session_reuse_decision(
        _record(SAME_DAY_LATER - 60),
        rebuild_key="rk:same",
        workdir="wd:test",
        now=SAME_DAY_LATER,
        policy=daily,
    )
    assert reason == "" and rotate == ""
