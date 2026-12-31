"""prompt 分层（item 273-S1）：system 12 段一次组装冻结，重建只认 `rebuild_key`。

这里锁死四件事，任何一条破了都会让在线会话无谓重建（每次约 18 万 token，见
`docs/design/system-prompt-composition.md` §1）：

1. **system 段** = `PROMPT_SECTION_KEYS` 全部 12 段（role / playbook 也在里面），
   动态段只剩 `situation` / `owner_notes`——所以 inline 的 static + dynamic == full；
2. **重建判据换成 `rebuild_fingerprint`**：唤醒来源、事件类型、`access`、brief / 角色文案 /
   打法文案怎么变都不重建（改了只发 `agent.config_changed` 通知）；
   `mandate` / `capabilities` / `owner_user_id` / `competition` / 段配置变才重建；
3. **必留段**不因角色档位 `sections` 配置而消失，截断只截 role / playbook；
4. system 段里不许出现 `access` 相关文本（item 243 的 `order_place` 事故）。

不连库：全部走 `WakeContext` 直造，CI 空库可跑。
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from app.agent.listener.config_snapshot import (
    config_fingerprint,
    current_config_unchanged_text,
)
from app.agent.listener.prompt import (
    PROMPT_SECTION_KEYS,
    STATIC_SECTION_KEYS,
    WakeContext,
    rebuild_fingerprint,
    resolve_prompt_profile,
    split_prompt,
)
from app.shared.kernel.prompt_key import competition_signature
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
        "now_text": "2026-11-25 09:40 (Asia/Shanghai)",
        "brief": BRIEF,
        "style": "激进短线",
        "horizon": "1-3 天",
        "allowed_playbooks": ["dragon_head"],
        "forbidden": ["averaging_down"],
    }
    base.update(overrides)
    return WakeContext(**base)


def _me(ctx: WakeContext, **overrides) -> dict:
    """`/agent/me` 的字段子集——`rebuild_fingerprint` 只读这些键。"""
    me = {
        "role": ctx.role,
        "role_kind": ctx.role_kind,
        "trading_enabled": ctx.trading_enabled,
        "capabilities": list(ctx.capabilities),
        "mandate": ctx.mandate,
        "local_tools_allowed": ctx.local_tools_allowed,
        "allow_web": ctx.allow_web,
        "owner_user_id": ctx.owner_user_id,
        "prompt_profile": ctx.prompt_profile,
    }
    me.update(overrides)
    return me


def _key(ctx: WakeContext, **overrides) -> str:
    return rebuild_fingerprint(_me(ctx, **overrides), competition_signature(ctx.contests))


def _static(ctx: WakeContext) -> str:
    return split_prompt(ctx).static


#: 两种唤醒来源 × 两种 access 的四种组合（外加规则唤醒/人类指令两种事件类型）。
WAKE_MATRIX = [
    ("rule:limit_up", "market.limit_up_pool", "held"),
    ("human:12", "human.directive", "full"),
    ("agent.proactive_glance", "agent.proactive_glance", "held"),
    ("scheduler", "schedule.pre_plan", "full"),
]


def test_rebuild_key_is_stable_across_event_types_and_access() -> None:
    """同角色：两种事件类型 × 两种 access → 同一个 rebuild_key（不重建会话）。"""
    contexts = [
        _ctx(origin=origin, event_type=event, access=access)
        for origin, event, access in WAKE_MATRIX
    ]

    assert len({_key(ctx) for ctx in contexts}) == 1


def test_dynamic_side_still_reflects_access_and_event() -> None:
    """稳定性不是靠「把变化删掉」换来的：动态段照样带 access 与事件差异。"""
    held = split_prompt(
        _ctx(origin="rule:limit_up", event_type="market.limit_up_pool", access="held")
    )
    full = split_prompt(_ctx(origin="human:12", event_type="human.directive", access="full"))

    assert held.dynamic != full.dynamic
    assert "`risk.autoexec_disabled`" in held.dynamic
    assert "risk.autoexec_disabled" not in full.dynamic
    assert "human.directive" in full.dynamic
    assert "market.limit_up_pool" in held.dynamic
    # 事件不同 → 打法模板不同（system 内固定），但 rebuild_key 不因此变。
    assert held.static != full.static
    assert _key(_ctx(access="held", event_type="market.limit_up_pool")) == _key(
        _ctx(access="full", event_type="human.directive")
    )


def test_brief_and_playbook_text_change_does_not_force_rebuild() -> None:
    """role / playbook 文案变了只通知不重建（owner 拍板，§3.6）。

    system 文本会随重组装而变，但会话不重建：旧会话继续用旧文案，下次自然新建才拿到新的。
    """
    before = _ctx()
    after = _ctx(
        brief={**BRIEF, "persona": "完全换了一个人设：低吸反转"},
        style="稳健",
        horizon="3-5 天",
        allowed_playbooks=[],
        forbidden=[],
        prompt_profile={"playbooks": {"default": "## 这一轮怎么打\n\n新文案"}},
    )

    assert _key(before) == _key(after)
    # 旧 brief 文案不再进 prompt；可编辑的打法模板新文案仍然生效。
    rendered = split_prompt(after).full
    assert "低吸反转" not in rendered
    assert "新文案" in rendered


def test_mandate_and_capabilities_change_forces_rebuild() -> None:
    """权限口径变了必须重建：mandate / capabilities / trading_enabled / 本机 / 出网。"""
    base = _ctx()
    variants = [
        _ctx(mandate={**MANDATE, "max_position_pct": 0.05}),
        _ctx(capabilities=("market.read",)),
        _ctx(trading_enabled=False),
        _ctx(local_tools_allowed=False),
        _ctx(allow_web=True),
    ]

    for variant in variants:
        assert _key(variant) != _key(base)


def test_owner_and_competition_change_forces_rebuild() -> None:
    """owner 绑定了、账户换了、报名/退赛/换户 → rebuild_key 变。"""
    no_owner = _ctx()
    with_owner = _ctx(owner_user_id=42)
    entry = {
        "contest_id": 3,
        "account_id": 11,
        "account_name": "猎手-比赛",
        "prompt_version": 1,
        "prompt_text": "## 规则\n\n单场 20 个交易日",
        "name": "十一月赛",
        "start_date": "2026-11-01",
    }
    joined = _ctx(owner_user_id=42, contests=[entry])
    switched = _ctx(owner_user_id=42, contests=[{**entry, "account_id": 12}])

    assert _key(no_owner) != _key(with_owner)
    assert _key(with_owner) != _key(joined)
    assert _key(joined) != _key(switched)
    # 净值 / 名次这类实时字段不进签名：同一参赛关系，多一个字段不重建。
    assert _key(joined) == _key(
        _ctx(owner_user_id=42, contests=[{**entry, "nav": 1_234_567, "rank": 2}])
    )


def _full_ctx(**overrides) -> WakeContext:
    """12 段全出现的上下文：owner / 比赛 / 订阅都有快照（`owner`、`competition` 是条件段）。"""
    base: dict[str, object] = {
        "owner_user_id": 42,
        "owner_name": "阿草",
        "accounts": {"active": 2, "limit": 3, "contest": 1},
        "capital": {"has_pool": True, "total": 1_000_000, "allocated": 400_000, "available": 600_000},
        "contests": [
            {
                "contest_id": 3,
                "account_id": 11,
                "account_name": "猎手-比赛",
                "prompt_version": 2,
                "prompt_text": "## 十一月赛规则\n\n单场 20 个交易日。",
                "name": "十一月赛",
                "start_date": "2026-11-01",
                "end_date": "2026-11-28",
                "entry_fee": 0,
                "initial_capital": 200_000,
            }
        ],
        "subscriptions": {"on": ["market.*"], "where": {"code": ["600000"]}, "priority": 2},
        "role": "龙虎猎手",
        "playbook_name": "趋势",
        "additional_playbooks": ["低吸"],
        "autoexec_enabled": False,
        "watch_count": 3,
    }
    base.update(overrides)
    return replace(_ctx(), **base)


def test_static_sections_are_the_full_system_set() -> None:
    split = split_prompt(_full_ctx())
    static_keys = [section.key for section in split.sections if section.key in STATIC_SECTION_KEYS]

    assert static_keys == list(PROMPT_SECTION_KEYS)
    # 12 段都在静态集里；静态集还多一个条件段 `room`（群聊轮才有，本 fixture 没有）。
    assert set(PROMPT_SECTION_KEYS) <= STATIC_SECTION_KEYS
    assert STATIC_SECTION_KEYS - set(PROMPT_SECTION_KEYS) == {"room"}


def test_conditional_sections_disappear_without_environment() -> None:
    """老服务端没有 environment 快照：owner / competition 两段整段不出现（不打印空壳）。"""
    keys = [section.key for section in split_prompt(_ctx()).sections]
    assert "owner" not in keys
    assert "competition" not in keys


def test_static_text_has_no_access_text() -> None:
    """system 段里不许出现 access / 当次授权文本（曾经的 `order_place` 事故）。"""
    static = _static(_ctx())
    for leak in ("risk.autoexec_disabled", "本次 held", "当次授权来源"):
        assert leak not in static, leak
    # 旧角色设定不再进入 prompt（仅作 ROLE.md 种子）；mandate 边界仍由动态段下发。
    split = split_prompt(_ctx())
    for text in ("龙虎榜猎手", "激进短线", "1-3 天"):
        assert text not in split.full, text
    assert "单票 ≤ 20%" in split.full
    assert "单票 ≤ 20%" not in static
    assert "角色卡与打法由你维护" in static
    assert "允许打法" in static and "允许板块" in static


def test_playbook_follows_event_type() -> None:
    """打法模板按事件类型选段（session 内固定，§3.6），三种事件 → 三份模板。"""
    directive = split_prompt(
        _ctx(origin="human:12", event_type="human.directive", access="full")
    )
    risk = split_prompt(_ctx(origin="risk:alert", event_type="risk.alert", access="held"))
    scheduled = split_prompt(
        _ctx(origin="scheduler", event_type="schedule.pre_plan", access="held")
    )

    playbook_texts = {
        section.text
        for split in (directive, risk, scheduled)
        for section in split.sections
        if section.key == "playbook"
    }
    assert len(playbook_texts) == 3


def test_required_sections_survive_minimal_profile() -> None:
    """角色档位只挑动态段；system 12 段是硬保留（权限口径与收尾契约不能被配掉）。"""
    split = split_prompt(_full_ctx(prompt_profile={"sections": ["situation"]}))
    keys = [section.key for section in split.sections]

    assert keys == [*PROMPT_SECTION_KEYS, "situation", "current_config", "memory"]
    assert split.static == _static(_full_ctx())


def test_truncation_never_touches_other_system_sections() -> None:
    """超上限只截 role / playbook，其它 system 段一字不动，且同样输入 → 同样输出。"""
    profile = {"max_chars": 150}
    tight = split_prompt(_ctx(prompt_profile=profile))
    again = split_prompt(_ctx(prompt_profile=profile))

    assert tight.static == again.static
    role = next(section for section in tight.sections if section.key == "role")
    assert role.truncated is True
    assert "截断角色设定" in role.text
    for key in ("platform", "who", "capabilities", "tools", "closing"):
        section = next(item for item in tight.sections if item.key == key)
        assert not section.truncated, key
        assert section.text == next(s.text for s in split_prompt(_ctx()).sections if s.key == key)
    situation = next(section for section in tight.sections if section.key == "situation")
    assert "截断打法模板" not in situation.text


def test_zero_max_chars_means_no_role_cap() -> None:
    """0 是「不设上限」的显式写法，不是「删掉 role」。"""
    split = split_prompt(_ctx(prompt_profile={"max_chars": 0}))
    role = next(section for section in split.sections if section.key == "role")
    assert role.truncated is False
    assert "允许板块" in role.text


def test_playbook_override_from_profile_replaces_template() -> None:
    profile = {"playbooks": {"human.directive": "## 这一轮怎么打\n\n按 owner 这一句做，别扩写。"}}
    ctx = _ctx(origin="human:12", event_type="human.directive", access="full", prompt_profile=profile)
    split = split_prompt(ctx)

    assert "按 owner 这一句做，别扩写。" in split.static
    assert _static(_ctx()) != split.static


def test_resolve_prompt_profile_defaults_and_clamps() -> None:
    default = resolve_prompt_profile({})
    assert default["sections"] == list(PROMPT_SECTION_KEYS) + [
        "situation",
        "current_config",
        "memory",
        "scene_memory",
        "memory_graph",
        "contest_pressure",
        "recall",
        "market_stream",
        "event_delta",
        "capital_delta",
        "owner_notes",
        "unclosed_actions",
        "handoff",
    ]
    assert default["max_chars"] > 0
    assert default["playbooks"] == {}

    # system 段被配置掉也会被放回；未知段丢弃；负数上限退回默认。
    fixed = resolve_prompt_profile({"sections": ["situation", "unknown"], "max_chars": -1})
    assert fixed["sections"] == [*PROMPT_SECTION_KEYS, "situation", "memory"]
    assert fixed["max_chars"] == default["max_chars"]


@pytest.mark.parametrize("kind", ROLE_KINDS)
def test_role_kind_default_profiles_are_wired(kind: str) -> None:
    """每个角色类型都有 prompt 档位与 lite 档位（S3/S4 直接读这两个键）。"""
    prompt_profile = default_prompt_profile(kind)
    lite = default_lite_profile(kind)

    assert prompt_profile["sections"] == [
        *PROMPT_SECTION_KEYS,
        "situation",
        "market_stream",
        "event_delta",
        "capital_delta",
        "owner_notes",
    ]
    assert prompt_profile["lite"] == lite
    assert lite["event_types"] == ["agent.proactive_glance"]
    assert lite["enabled"] is (kind != "review")


def test_server_profile_keeps_dynamic_context_out_of_system_prompt() -> None:
    """服务端默认 profile 只列静态段时，唤醒说明、记忆索引和 owner 补充仍进 user 段。"""
    context = _ctx(prompt_profile=default_prompt_profile("trading"))
    split = split_prompt(
        context,
        owner_notes="不追高。",
        memory_index="## 记忆索引\n- 交易复盘",
    )

    assert "## 现在什么情况" not in split.static
    assert "## 现在什么情况" in split.dynamic
    assert "## 记忆索引" in split.dynamic
    assert "## owner 的持久指令" in split.dynamic


# ---- 账户板块（item 275-S4）：板块行落在 role 段 ------------------------------


def test_allowed_boards_render_in_role_section() -> None:
    """账户板块渲染成中文名，落在 role 段；动态段不重复。"""
    ctx = _ctx(allowed_boards=["main", "gem", "star", "bse"])
    split = split_prompt(ctx)

    assert "- 允许板块：主板 / 创业板 / 科创板 / 北交所" in split.full
    role = next(section for section in split.sections if section.key == "role")
    assert "允许板块：主板 / 创业板 / 科创板 / 北交所" in role.text
    # 「本轮生效配置」也会下发同一份允许板块（每轮对账权威值）。
    assert "- 允许板块：" in split.full


def test_empty_allowed_boards_default_to_main() -> None:
    """老服务端不回 / 账户未配 → 空列表 → 按主板渲染（fail-closed，不是全放开）。"""
    full = split_prompt(_ctx(allowed_boards=[])).full
    assert "- 允许板块：主板\n" in full


def test_empty_allowed_playbooks_render_unlimited() -> None:
    """账户打法白名单空数组 = 不限，明确写出来，避免 agent 以为「没有可用的」。"""
    full = split_prompt(_ctx(allowed_playbooks=[])).full
    assert "- 允许打法：不限" in full


def test_unknown_board_token_is_kept_visible() -> None:
    """不认识的板块码不吞掉（宁可显示原始值，也不悄悄少一个板块）。"""
    full = split_prompt(_ctx(allowed_boards=["main", "unknown_board"])).full
    assert "主板 / unknown_board" in full


def test_mandate_lives_in_config_not_role() -> None:
    """item 273 S1：mandate 从 role 挪到 config（role 只剩人设与允许/禁止打法）。"""
    by_key = {section.key: section for section in split_prompt(_full_ctx()).sections}

    assert "委托边界" not in by_key["role"].text
    dynamic = "\n".join(section.text for section in split_prompt(_full_ctx()).sections if section.key == "current_config")
    assert "委托边界（mandate" in dynamic
    assert "单票 ≤ 20%" in dynamic


def test_config_renders_wake_budget() -> None:
    """额度行带唤醒预算；没配就写「按平台默认」，不编数字。"""
    configured = split_prompt(
        _full_ctx(wake_budget={"max_wakes_per_day": 20, "max_tokens_per_day": 500_000})
    ).full
    assert "每日最多唤醒 20 次" in configured
    assert "500,000 tokens" in configured

    default = split_prompt(_full_ctx(wake_budget={})).full
    assert "唤醒预算：按平台默认" in default


def test_resume_current_config_accepts_compact_anchor() -> None:
    """同会话配置未变时，prompt_snapshot 传锚点：段仍在但不重发 2KB 全文。"""
    from app.agent.listener.prompt import build_resume_sections

    ctx = _ctx()
    full_sections = build_resume_sections(ctx)
    full_config = next(s for s in full_sections if s.key == "current_config")
    anchor = current_config_unchanged_text(ctx)
    assert config_fingerprint(ctx) in anchor
    assert len(anchor) < len(full_config.text) // 4

    compact = build_resume_sections(ctx, current_config=anchor)
    compact_config = next(s for s in compact if s.key == "current_config")
    assert compact_config.text == anchor


def test_scene_memory_text_ignores_unrendered_metadata() -> None:
    """scene_memory 按渲染文本哈希：未渲染字段变化不得被当成新内容重发。"""
    from app.agent.listener.prompt import scene_memory_text

    scene_a = {
        "scene": "review",
        "items": [
            {
                "id": "d-1",
                "kind": "habit",
                "title": "复盘先看竞价弱转强",
                "reason": "弱转强只在竞价确认后才参与",
            }
        ],
        "candidate_count": 3,
        "item_ids": ["d-1"],
        "source": "agent.discipline",
    }
    scene_b = {**scene_a, "candidate_count": 11, "item_ids": ["d-1", "d-x"], "source": "other"}
    text_a = scene_memory_text(scene_a)
    assert text_a and "竞价弱转强" in text_a
    assert scene_memory_text(scene_b) == text_a
    assert scene_memory_text(None) == ""


def test_empty_dynamic_sections_absent_and_contest_events_are_fact_only() -> None:
    """默认不注入比赛处方/未结动作；旧事件即使带 strategy_directive 也只渲染事实。"""
    from app.agent.listener.prompt import contest_autonomy_lines

    split = split_prompt(_ctx())
    keys = {section.key for section in split.sections}
    assert "contest_pressure" not in keys
    assert "unclosed_actions" not in keys
    for banned in ("策略处方", "不熟不做", "连续空仓", "落后必须", "平台补充（优"):
        assert banned not in split.full

    payload = {
        "contest_name": "月度赛",
        "trade_date": "2026-12-01",
        "rank": 3,
        "total_entries": 8,
        "return_pct": "0.01",
        "leader_name": "甲",
        "leader_return_pct": "0.08",
        "gap_to_leader": "-0.07",
        "days_left": 6,
        "days_to_end": 6,
        "strategy_directive": "禁止用「不熟不做」当空仓借口，今天必须进攻",
        "pressure_tier": "落后",
        "schedule_hint": "马上按策略处方行动",
    }
    text = "\n".join(contest_autonomy_lines("contest.catchup", payload))
    assert "剩余 6 个交易日" in text
    assert "与第1名收益率差" in text
    for banned in ("策略处方", "不熟不做", "必须"):
        assert banned not in text
