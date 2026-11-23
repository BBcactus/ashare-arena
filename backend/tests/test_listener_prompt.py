"""唤醒 prompt 的字段口径（`docs/agent-listener.md` §5）。

事故背景（2026-11-23）：agent 3 的 prompt 里出现「本金 ?」——`agent.capital` 列早在
11-22 的切片里删掉（风控改读 mandate），拼装侧再读它只会得到一个 `?`。这里把
「prompt 只打印真实 mandate 的 4 个比例」钉住。
"""
from __future__ import annotations

from app.agent.listener.prompt import WakeContext, build_prompt

MANDATE = {
    "max_position_pct": 0.2,
    "max_gross_pct": 0.6,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}


def _ctx(mandate: dict | None = None) -> WakeContext:
    return WakeContext(
        agent_id=3,
        agent_name="grunt",
        session_id="s-1",
        origin="scheduler",
        access="held",
        event_type="agent.agenda_due",
        event_payload={"agent_id": 3, "agenda_id": 18},
        mandate=MANDATE if mandate is None else mandate,
        now_text="2026-11-23 13:10 (Asia/Shanghai)",
    )


def test_prompt_never_mentions_capital() -> None:
    """`agent.capital` 已删：prompt 里不该再有「本金」字段（包括占位的 `本金 ?`）。"""
    prompt = build_prompt(_ctx())

    assert "本金" not in prompt


def test_prompt_prints_the_agents_real_mandate() -> None:
    """委托边界打印的是这个 agent 的真实 mandate，不是 DEFAULT_MANDATE 的兜底值。"""
    prompt = build_prompt(_ctx())

    assert "单票上限 0.2" in prompt
    assert "总仓位上限 0.6" in prompt
    assert "日亏上限 0.03" in prompt
    assert "每日最多 8 笔" in prompt


def test_prompt_follows_a_custom_mandate() -> None:
    """数值跟着 ctx 走（不同 agent 可以有不同的 mandate），没有硬编码。"""
    prompt = build_prompt(
        _ctx(
            {
                "max_position_pct": 0.35,
                "max_gross_pct": 0.9,
                "max_daily_loss_pct": 0.05,
                "max_trades_per_day": 12,
            }
        )
    )

    assert "单票上限 0.35" in prompt
    assert "总仓位上限 0.9" in prompt
    assert "日亏上限 0.05" in prompt
    assert "每日最多 12 笔" in prompt
