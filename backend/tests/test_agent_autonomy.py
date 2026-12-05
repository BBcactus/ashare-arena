"""自主活动时间线：分类 / 摘要 / 禁用开关的纯函数口径。

这条线的输入是**已有**的两份记录（`audit_log` 与事件表），没有自己的表，所以
能测的只有「怎么解释它们」：

1. 分类：哪些审计动作 / 节律事件算自主活动，哪些不算（不算的返回 `None`，
   时间线里不出现——把普通问答也塞进来等于把信号淹掉）；
2. 摘要：每个 action 从 `detail` 里取哪几个键说人话；`detail` 缺键 / 类型怪
   都不能炸（历史行的 detail 是各版本拼起来的，形状不统一）；
3. 禁用开关：`strategy.write` 是**一个**能力位，关掉 = 记忆 / 计划 / 协作三类
   一起关；`*` 要展开成显式列表，否则 owner 已配的其它覆盖会被悄悄抹掉。
"""

from __future__ import annotations

import pytest

from app.agent.application.autonomy import (
    AUDIT_ACTION_CATEGORY,
    CATEGORY_LABELS,
    CATEGORY_NOTES,
    CATEGORY_SWITCH,
    GAPS,
    SCHEDULE_EVENT_CATEGORY,
    SWITCHES,
    AutonomyCategory,
    category_of_action,
    category_of_event,
    expand_capabilities,
    normalize_category,
    plan_strategy_write,
    summarize_audit,
    summarize_event,
)
from app.shared.audit.actions import AUDIT_ACTION_LABELS
from app.shared.kernel.capabilities import (
    CAP_ACCOUNT_READ,
    CAP_ALL,
    CAP_MARKET_READ,
    CAP_STRATEGY_CONFIG,
    CAP_STRATEGY_READ,
    CAP_STRATEGY_WRITE,
    CAP_TRADING_WRITE,
    CAPABILITIES,
)


def test_every_category_has_a_label() -> None:
    assert [item.value for item in AutonomyCategory] == list(CATEGORY_LABELS)


def test_every_category_says_how_it_is_disabled() -> None:
    """「关不掉哪一半」必须写在响应里——只给开关不给口径，owner 会以为点了就全停。"""
    assert [item.value for item in AutonomyCategory] == list(CATEGORY_NOTES)
    assert all(note.strip() for note in CATEGORY_NOTES.values())


def test_every_mapped_action_exists_in_the_label_table() -> None:
    """分类表里的 action 拼错就永远匹配不到行——静默空时间线最难查。"""
    unknown = sorted(set(AUDIT_ACTION_CATEGORY) - set(AUDIT_ACTION_LABELS))
    assert unknown == []


def test_schedule_events_are_the_two_autonomous_rhythms() -> None:
    assert SCHEDULE_EVENT_CATEGORY == {
        "schedule.trading_review": "review",
        "schedule.housekeeping": "memory",
    }


@pytest.mark.parametrize(
    ("event_type", "expected"),
    [
        ("schedule.trading_review", "review"),
        ("schedule.housekeeping", "memory"),
    ],
)
def test_category_of_event(event_type: str, expected: str) -> None:
    assert category_of_event(event_type) == expected


@pytest.mark.parametrize(
    "event_type",
    ["schedule.open", "schedule.auction", "market.limit_up", "room.mention", ""],
)
def test_non_autonomous_events_are_not_categorised(event_type: str) -> None:
    """开盘/竞价这类是平台节律，不是 agent 干的事——进了时间线会淹掉真信号。"""
    assert category_of_event(event_type) is None


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("memory.write", "memory"),
        ("note.write", "memory"),
        ("plan.create", "plan"),
        ("watch.add", "plan"),
        ("task.assign", "task"),
        ("agent.config.request", "config"),
        ("agent.web.fetch", "web"),
        ("agent.web.search", "web"),
    ],
)
def test_category_of_action(action: str, expected: str) -> None:
    assert category_of_action(action) == expected


@pytest.mark.parametrize(
    "action", ["chat.reply", "place_order", "admin.agent.update", "turn.events", ""]
)
def test_non_autonomous_actions_are_not_categorised(action: str) -> None:
    assert category_of_action(action) is None


def test_normalize_category_treats_blank_and_all_as_no_filter() -> None:
    assert normalize_category(None) is None
    assert normalize_category("") is None
    assert normalize_category("  ALL ") is None
    assert normalize_category(" Memory ") == "memory"


# ------------------------------------------------------------------ 摘要


@pytest.mark.parametrize(
    ("action", "detail", "needle"),
    [
        ("memory.write", {"path": "memory/2026-12.md", "version": 3}, "memory/2026-12.md"),
        ("note.write", {"subject": "止损", "confidence": 0.7}, "止损"),
        ("plan.create", {"thesis": "半导体周期见底"}, "半导体周期见底"),
        (
            "plan.update",
            {"fields": ["thesis", "watchlist"], "from": "draft", "to": "active"},
            "thesis、watchlist",
        ),
        ("desk.set", {"fields": ["thesis", "constraints"]}, "thesis、constraints"),
        ("agenda.add", {"question": "今天要不要降仓？"}, "降仓"),
        ("agenda.done", {"result_note_id": 42}, "收尾议程"),
        ("watch.add", {"source": "持仓", "conditions": ["跌破 10 日线"]}, "持仓"),
        ("watch.remove", {"removed": 2}, "移出观察池"),
        ("output.write", {"kind": "report", "slug": "2026-12-daily"}, "2026-12-daily"),
        ("output.delete", {"code": "output.not_found"}, "删除产出"),
        (
            "task.assign",
            {"to_agent_id": 9, "title": "核对龙虎榜", "depth": 1},
            "核对龙虎榜",
        ),
        ("task.decline", {"status": "declined", "reason": "手上还有活"}, "手上还有活"),
        (
            "agent.config.request",
            {"kind": "role", "current": "trader", "requested": "researcher"},
            "researcher",
        ),
        (
            "agent.web.search",
            {"tool": "websearch", "target": "宁德时代 公告"},
            "宁德时代",
        ),
        ("wake.schedule", {"due_at": "2026-12-05T09:20:00+08:00"}, "2026-12-05"),
        (
            "rule_add",
            {"rule_type": "stop_loss", "params": {"pct": 8}, "note": "别扛单"},
            "止损线",
        ),
        ("rule_remove", {"rule_type": "max_position_pct", "params": {"max_pct": 20}}, "单票仓位上限"),
    ],
)
def test_summarize_audit_reads_the_keys_each_action_writes(
    action: str, detail: dict[str, object], needle: str
) -> None:
    summary = summarize_audit(action, detail)
    assert needle in summary
    assert "\n" not in summary


def test_summarize_audit_never_raises_on_odd_details() -> None:
    """历史行的 detail 是各版本拼起来的：缺键、嵌套、None 都得能出话。"""
    assert summarize_audit("memory.write", {}) == "写入记忆文件"
    assert summarize_audit("plan.update", {"fields": None}) == "修改交易计划"
    assert summarize_audit("note.write", {"subject": None, "confidence": {"a": 1}})
    assert summarize_audit("unknown.action", {"x": 1}) == "x=1"
    assert summarize_audit("unknown.action", None) == "unknown.action"


def test_summarize_audit_truncates_long_text() -> None:
    summary = summarize_audit("note.write", {"subject": "长" * 400})
    assert len(summary) <= 121
    assert summary.endswith("…")


def test_summarize_event_uses_the_event_catalog() -> None:
    assert "复盘" in summarize_event("schedule.trading_review", {})
    assert "记忆" in summarize_event("schedule.housekeeping", {})


# ------------------------------------------------------------- 禁用开关


def test_every_category_is_either_switchable_or_documented() -> None:
    """有开关的分类必须指到一个真实存在的开关；没开关的不能假装有。"""
    keys = {spec.key for spec in SWITCHES}
    for category, key in CATEGORY_SWITCH.items():
        assert category in CATEGORY_LABELS
        assert key is None or key in keys


def test_switches_cover_the_three_write_categories_with_one_bit() -> None:
    """记忆 / 计划 / 规则 / 协作共用一个能力位——界面上必须这么说，不能假装能拆。"""
    spec = next(item for item in SWITCHES if item.key == "strategy_write")
    assert set(spec.categories) == {"memory", "plan", "rule", "task"}


def test_expand_capabilities_turns_star_into_explicit_list() -> None:
    expanded = expand_capabilities([CAP_ALL])
    assert CAP_ALL not in expanded
    assert CAP_STRATEGY_CONFIG not in expanded  # `*` 不含 owner 配置面
    assert set(CAPABILITIES) - {CAP_STRATEGY_CONFIG} == expanded


def test_expand_capabilities_keeps_explicit_config_grant() -> None:
    expanded = expand_capabilities([CAP_ALL, CAP_STRATEGY_CONFIG])
    assert CAP_STRATEGY_CONFIG in expanded


def test_disable_strategy_write_expands_star_instead_of_dropping_other_caps() -> None:
    """从 `*` 关掉一位：其它能力必须留着，只少 `strategy.write`。"""
    planned = plan_strategy_write(
        capabilities=[CAP_ALL],
        role_capabilities=[CAP_ALL],
        enabled=False,
    )
    assert planned is not None
    assert CAP_STRATEGY_WRITE not in planned
    assert CAP_STRATEGY_CONFIG not in planned
    assert {CAP_MARKET_READ, CAP_TRADING_WRITE, CAP_ACCOUNT_READ} <= set(planned)
    # 顺序稳定（按 CAPABILITIES 元组），不随 set 迭代顺序漂
    assert planned == [cap for cap in CAPABILITIES if cap in set(planned)]


def test_disable_strategy_write_on_explicit_role_keeps_other_overrides() -> None:
    planned = plan_strategy_write(
        capabilities=[CAP_STRATEGY_READ, CAP_STRATEGY_WRITE],
        role_capabilities=[CAP_TRADING_WRITE],
        enabled=False,
    )
    assert planned == [CAP_STRATEGY_READ]


def test_enable_strategy_write_adds_the_bit_back() -> None:
    planned = plan_strategy_write(
        capabilities=[CAP_STRATEGY_READ],
        role_capabilities=[CAP_STRATEGY_READ],
        enabled=True,
    )
    assert planned == [CAP_STRATEGY_READ, CAP_STRATEGY_WRITE]


@pytest.mark.parametrize("enabled", [True, False])
def test_plan_strategy_write_returns_none_when_it_matches_the_role(enabled: bool) -> None:
    """结果与角色能力语义等价时不写覆盖行（少一行配置 = 少一处漂移）。"""
    role = [CAP_ALL] if enabled else [CAP_STRATEGY_READ]
    assert (
        plan_strategy_write(capabilities=role, role_capabilities=role, enabled=enabled)
        is None
    )


def test_gaps_are_written_down_not_silently_missing() -> None:
    """覆盖不到的活动必须能在这条时间线上被看见「没记」，而不是当成「没有」。"""
    joined = " ".join(GAPS)
    assert "skill" in joined
    assert "local_tools_allowed" in joined
