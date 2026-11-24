"""item 111 / S3：claim 回执里的执行档位怎么算（纯函数，不连库）。

要守住的两条：
- **交易不能被顺带放宽**：没有角色 / 没配 run_profile / 老数据 `{}` 都回落 900s。
- **研究不能被 900s 腰斩**：研究 3600s、复盘 7200s 原样下发，只在平台 agent_wake
  分档（默认 6h）之上才夹上限——否则平台先判 timeout 再重投，续跑与重投撞车。
"""

from __future__ import annotations

from app.shared.events.api.routes import MAX_TIMEOUT_RESUMES, run_limits
from app.shared.events.domain.timeouts import DEFAULT_TIER_SECONDS, TaskKind

CAP = DEFAULT_TIER_SECONDS[TaskKind.AGENT_WAKE]  # 默认 6h


def test_trading_default_stays_900() -> None:
    """没有角色信息 / 空 profile：交易档 900s，且不续跑。"""
    assert run_limits(None, cap_seconds=CAP) == {
        "run_timeout_seconds": 900,
        "resume_limit": 0,
        "checkpoint_required": False,
    }
    assert run_limits({"kind": "trading", "run_profile": {}}, cap_seconds=CAP) == {
        "run_timeout_seconds": 900,
        "resume_limit": 0,
        "checkpoint_required": False,
    }


def test_research_profile_passes_through() -> None:
    """研究 3600s + 续 1 次：原样下发。"""
    terms = run_limits(
        {"kind": "research", "run_profile": {"run_timeout_seconds": 3600, "resume_limit": 1}},
        cap_seconds=CAP,
    )
    assert terms["run_timeout_seconds"] == 3600
    assert terms["resume_limit"] == 1


def test_review_profile_requires_checkpoint() -> None:
    terms = run_limits(
        {"kind": "review", "run_profile": {"run_timeout_seconds": 7200, "checkpoint_required": True}},
        cap_seconds=CAP,
    )
    assert terms["run_timeout_seconds"] == 7200
    assert terms["checkpoint_required"] is True


def test_profile_is_clamped_to_platform_tier() -> None:
    """超过平台 agent_wake 分档（默认 6h）就夹到上限：下发值必须 ≤ reaper 的上限。"""
    terms = run_limits(
        {"kind": "research", "run_profile": {"run_timeout_seconds": 8 * 3600}}, cap_seconds=CAP
    )
    assert terms["run_timeout_seconds"] == CAP == 6 * 3600


def test_resume_limit_is_capped_at_one() -> None:
    assert MAX_TIMEOUT_RESUMES == 1
    terms = run_limits(
        {"kind": "research", "run_profile": {"resume_limit": 5}}, cap_seconds=CAP
    )
    assert terms["resume_limit"] == 1


def test_dirty_profile_does_not_push_trading_wider() -> None:
    """脏配置（字符串 / 负数超时）回落默认档，而不是报错或放宽。"""
    terms = run_limits(
        {"kind": "trading", "run_profile": {"run_timeout_seconds": "abc"}}, cap_seconds=CAP
    )
    assert terms["run_timeout_seconds"] == 900
