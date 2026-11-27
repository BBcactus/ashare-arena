"""prompt 分层（item 267-S1）：静态指纹只认角色骨架，不认事件 / access / 角色文本。

这里锁死三件事，任何一条破了都会让在线会话无谓重建（每次约 18 万 token，见
`docs/design/wake-cost-and-dynamic-prompt.md` §1）：

1. **必稳段**（`who` / `tools` / `closing`）的 `static_fingerprint` 在同一角色下，
   与唤醒来源、事件类型、`access`、brief / 风格 / mandate 全都无关；
2. **半稳段**（角色设定 / 打法模板）随角色和事件类型变，但不进指纹；
3. **必留段**不因角色档位 `sections` 配置而消失，半稳段截断只截半稳段。

不连库：全部走 `WakeContext` 直造，CI 空库可跑。
"""
from __future__ import annotations

import itertools

import pytest

from app.agent.listener.prompt import (
    PROMPT_SECTION_KEYS,
    STATIC_SECTION_KEYS,
    WakeContext,
    resolve_prompt_profile,
    split_prompt,
    static_fingerprint,
)
from app.strategy.domain.role_profile import (
    ROLE_KINDS,
    default_lite_profile,
    default_prompt_profile,
)

MANDATE = {
    "max_position_pct": 0.2,
    "max_gross_pct": 0.6,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}
BRIEF = {
    "persona": "龙虎榜猎手，只做首板与二板衔接",
    "buy_logic": "第一次回踩不破分时均线才买",
    "sell_logic": "次日竞价弱开就走",
    "risk_discipline": "单票不超过两成，亏 3% 无条件走",
    "notes": "不做 ST、不做北交",
}


def _ctx(**overrides) -> WakeContext:
    base: dict[str, object] = {
        "agent_id": 7,
        "agent_name": "龙虎猎手",
        "session_id": "wake:1234",
        "origin": "rule:limit_up",
        "access": "held",
        "event_type": "market.limit_up_pool",
        "event_payload": {"batch_id": "turn-run-12"},
        "mandate": MANDATE,
        "max_held_orders_per_day": 5,
        "now_text": "2026-11-25 09:40 (Asia/Shanghai)",
        "brief": BRIEF,
        "style": "激进短线",
        "horizon": "1-3 天",
        "allowed_playbooks": ["dragon_head"],
        "forbidden": ["averaging_down"],
    }
    base.update(overrides)
    return WakeContext(**base)


def _static(ctx: WakeContext) -> str:
    return split_prompt(ctx).static


def _fingerprint(ctx: WakeContext) -> str:
    return static_fingerprint(_static(ctx))


#: 两种唤醒来源 × 两种 access 的四种组合（外加规则唤醒/人类指令两种事件类型）。
WAKE_MATRIX = [
    ("rule:limit_up", "market.limit_up_pool", "held"),
    ("human:12", "human.directive", "full"),
    ("agent.proactive_glance", "agent.proactive_glance", "held"),
    ("scheduler", "schedule.pre_plan", "full"),
]


def test_static_fingerprint_is_stable_across_event_types_and_access() -> None:
    """同角色：两种事件类型 × 两种 access → static 逐字节相同、指纹相同。"""
    contexts = [_ctx(origin=origin, event_type=event, access=access) for origin, event, access in WAKE_MATRIX]
    statics = {_static(ctx) for ctx in contexts}
    fingerprints = {_fingerprint(ctx) for ctx in contexts}

    assert len(statics) == 1, statics
    assert len(fingerprints) == 1, fingerprints
    # 逐对比较，失败时报出是哪一对（集合相等已经能表达，这里保留可读性）。
    for left, right in itertools.combinations(contexts, 2):
        assert _static(left) == _static(right)


def test_dynamic_side_still_reflects_access_and_event() -> None:
    """稳定性不是靠「把变化删掉」换来的：动态段照样带 access 与事件差异。"""
    held = split_prompt(_ctx(origin="rule:limit_up", event_type="market.limit_up_pool", access="held"))
    full = split_prompt(_ctx(origin="human:12", event_type="human.directive", access="full"))

    assert held.static == full.static
    assert held.dynamic != full.dynamic
    assert "`risk.autoexec_disabled`" in held.dynamic
    assert "risk.autoexec_disabled" not in full.dynamic
    assert "human.directive" in full.dynamic
    assert "market.limit_up_pool" in held.dynamic


def test_role_text_does_not_change_static_fingerprint() -> None:
    """改角色 brief / 风格 / 打法约束 / mandate：指纹不变，动态段变。

    `mandate` 单独列出来是因为它最容易被误放回 `who`——它随「调一次额度」变，
    留在必稳段就是一次会话重建。
    """
    before = _ctx()
    after = _ctx(
        brief={**BRIEF, "persona": "完全换了一个人设：低吸反转"},
        style="稳健",
        horizon="3-5 天",
        allowed_playbooks=[],
        forbidden=[],
        mandate={**MANDATE, "max_position_pct": 0.05, "max_trades_per_day": 2},
        max_held_orders_per_day=1,
    )

    assert _fingerprint(before) == _fingerprint(after)
    assert _static(before) == _static(after)
    assert split_prompt(before).dynamic != split_prompt(after).dynamic
    # 新角色文本真的出现在 prompt 里（不是被悄悄丢掉）。
    after_full = split_prompt(after).full
    assert "低吸反转" in after_full
    assert "单票上限 0.05" in after_full


def test_static_sections_are_exactly_who_tools_closing() -> None:
    split = split_prompt(_ctx())
    static_keys = {section.key for section in split.sections if section.key in STATIC_SECTION_KEYS}
    assert static_keys == {"who", "tools", "closing"}
    assert STATIC_SECTION_KEYS <= set(PROMPT_SECTION_KEYS)


def test_static_text_has_no_role_or_access_text() -> None:
    """必稳段里不许出现 access / 角色文本 / mandate 数字（曾经的 `order_place` 事故）。"""
    static = _static(_ctx())
    for leak in (
        "risk.autoexec_disabled",
        "当次授权",
        "本次 held",
        "连续竞价",
        "单票上限",
        "人设",
        "激进短线",
        "dragon_head",
    ):
        assert leak not in static, leak
    # 反过来：角色文本在 full 里，一个字段都不能少。
    full = split_prompt(_ctx()).full
    for text in ("龙虎榜猎手", "激进短线", "1-3 天", "dragon_head", "averaging_down", "单票上限 0.2"):
        assert text in full, text


def test_playbook_follows_event_type_without_touching_static() -> None:
    """打法模板按事件类型选段：动态段换模板，必稳段不变。"""
    directive = split_prompt(_ctx(origin="human:12", event_type="human.directive", access="full"))
    risk = split_prompt(_ctx(origin="risk:alert", event_type="risk.alert", access="held"))
    scheduled = split_prompt(_ctx(origin="scheduler", event_type="schedule.pre_plan", access="held"))

    assert directive.static == risk.static == scheduled.static
    playbook_texts = {
        section.text
        for split in (directive, risk, scheduled)
        for section in split.sections
        if section.key == "playbook"
    }
    assert len(playbook_texts) == 3  # 三种事件 → 三份模板


def test_required_sections_survive_minimal_profile() -> None:
    """角色档位只挑可选段；who / tools / closing 是硬保留（收尾契约不能被配掉）。"""
    profile = {"sections": ["situation"]}
    split = split_prompt(_ctx(prompt_profile=profile))
    keys = [section.key for section in split.sections]

    assert keys == ["who", "situation", "tools", "closing"]
    assert split.static == _static(_ctx())


def test_half_stable_truncation_never_touches_static() -> None:
    """半稳段超上限只截角色设定/打法模板，必稳段一字不动，且同样输入 → 同样输出。"""
    profile = {"max_chars": 200}
    tight = split_prompt(_ctx(prompt_profile=profile))
    again = split_prompt(_ctx(prompt_profile=profile))

    assert tight.static == _static(_ctx())
    assert tight.static == again.static
    role = next(section for section in tight.sections if section.key == "role")
    assert role.truncated is True
    assert "截断角色设定" in role.text
    assert tight.dynamic == again.dynamic  # 同类事件：半稳段逐字节相同
    # 必稳段与动态段都不带截断标记。
    assert "截断角色设定" not in tight.static
    situation = next(section for section in tight.sections if section.key == "situation")
    assert "截断打法模板" not in situation.text


def test_zero_max_chars_means_no_half_stable_cap() -> None:
    """0 是「不设上限」的显式写法，不是「删掉半稳段」。"""
    split = split_prompt(_ctx(prompt_profile={"max_chars": 0}))
    role = next(section for section in split.sections if section.key == "role")
    assert role.truncated is False
    assert "龙虎榜猎手" in role.text


def test_playbook_override_from_profile_keeps_static() -> None:
    profile = {"playbooks": {"human.directive": "## 这一轮怎么打\n\n按 owner 这一句做，别扩写。"}}
    ctx = _ctx(origin="human:12", event_type="human.directive", access="full", prompt_profile=profile)
    split = split_prompt(ctx)

    assert split.static == _static(_ctx())
    assert "按 owner 这一句做，别扩写。" in split.dynamic


def test_resolve_prompt_profile_defaults_and_clamps() -> None:
    default = resolve_prompt_profile({})
    assert default["sections"] == list(PROMPT_SECTION_KEYS)
    assert default["max_chars"] > 0
    assert default["playbooks"] == {}

    # 必留段被配置掉也会被放回；未知段丢弃；负数上限退回默认。
    fixed = resolve_prompt_profile({"sections": ["situation", "unknown"], "max_chars": -1})
    assert fixed["sections"] == ["who", "situation", "tools", "closing"]
    assert fixed["max_chars"] == default["max_chars"]


@pytest.mark.parametrize("kind", ROLE_KINDS)
def test_role_kind_default_profiles_are_wired(kind: str) -> None:
    """每个角色类型都有 prompt 档位与 lite 档位（S3/S4 直接读这两个键）。"""
    prompt_profile = default_prompt_profile(kind)
    lite = default_lite_profile(kind)

    assert prompt_profile["sections"] == list(PROMPT_SECTION_KEYS)
    assert prompt_profile["lite"] == lite
    assert lite["event_types"] == ["agent.proactive_glance"]
    assert lite["enabled"] is (kind != "review")


# ---- 账户板块（item 275-S4）：板块行落在半稳段，必稳段仍无数字 -------------


def test_allowed_boards_render_in_role_section_only() -> None:
    """账户板块渲染成中文名，放在半稳 role 段；必稳段不出现板块字样。"""
    ctx = _ctx(allowed_boards=["main", "gem", "star", "bse"])
    split = split_prompt(ctx)

    assert "- **允许板块**：主板 / 创业板 / 科创板 / 北交所" in split.full
    assert "允许板块" in split.dynamic
    assert "允许板块" not in split.static
    assert "主板" not in split.static
    assert _static(ctx) == _static(_ctx())


def test_empty_allowed_boards_default_to_main() -> None:
    """老服务端不回 / 账户未配 → 空列表 → 按主板渲染（fail-closed，不是全放开）。"""
    full = split_prompt(_ctx(allowed_boards=[])).full
    assert "- **允许板块**：主板\n" in full


def test_empty_allowed_playbooks_render_unlimited() -> None:
    """账户打法白名单空数组 = 不限，明确写出来，避免 agent 以为「没有可用的」。"""
    full = split_prompt(_ctx(allowed_playbooks=[])).full
    assert "- **允许打法**：不限" in full


def test_unknown_board_token_is_kept_visible() -> None:
    """不认识的板块码不吞掉（宁可显示原始值，也不悄悄少一个板块）。"""
    full = split_prompt(_ctx(allowed_boards=["main", "unknown_board"])).full
    assert "主板 / unknown_board" in full
