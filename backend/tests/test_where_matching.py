"""`where` 过滤的正则 / 子串能力 + 防 ReDoS 防线（item 433）。

纯领域单测：`where_matches` 是发布与重放共用的唯一匹配实现，这里直接验语义；
写入口的校验（`_validate_where`）通过 `UpdateAgentSubscription` 走真实用例。
"""

from __future__ import annotations

import time

import pytest

from app.shared.events.application.subscription import UpdateAgentSubscription
from app.shared.events.domain.matching import (
    MAX_REGEX_PATTERN_LENGTH,
    MAX_REGEX_TEXT_LENGTH,
    check_where_regex,
    where_matches,
)
from app.shared.kernel.errors import InvalidArgument
from tests.test_agent_subscription import FakeStore

# --- 向后兼容：等值 / in / 范围语义不变 -----------------------------------------


def test_equality_and_scalar_ops_unchanged() -> None:
    payload = {"code": "600000", "pct": 10, "source": "财联社"}
    assert where_matches(payload, {"code": "600000"})
    assert not where_matches(payload, {"code": "600519"})
    assert where_matches(payload, {"pct": {"gte": 9.5, "lt": 11}})
    assert not where_matches(payload, {"pct": {"gt": 10}})
    assert where_matches(payload, {"source": {"in": ["财联社", "同花顺"]}})
    assert not where_matches(payload, {"source": {"in": ["新浪"]}})


def test_string_field_ops_still_type_safe() -> None:
    # 老行为：非数值字段做范围比较 → TypeError → 不匹配，而不是抛异常。
    assert not where_matches({"title": "停牌"}, {"title": {"gte": 1}})


# --- 正则 / contains 语义 --------------------------------------------------------


def test_regex_searches_partial_match() -> None:
    payload = {"title": "关于公司股票停牌核查的公告", "source": "财联社"}
    assert where_matches(payload, {"title": {"regex": "停牌|立案"}})
    assert where_matches(payload, {"title": {"regex": "停牌核查"}})
    assert not where_matches(payload, {"title": {"regex": "重组|减持"}})


def test_regex_is_case_sensitive_by_default() -> None:
    payload = {"title": "Company Suspended Trading"}
    assert not where_matches(payload, {"title": {"regex": "suspended"}})
    assert where_matches(payload, {"title": {"regex": "suspended", "ignorecase": True}})


def test_contains_is_literal_and_ignorecase() -> None:
    payload = {"title": "公司 (ST) 停牌"}
    # 括号在 contains 里是字面量，不需要转义（这正是它比 regex 省心的地方）。
    assert where_matches(payload, {"title": {"contains": "(ST)"}})
    assert where_matches(payload, {"title": {"contains": "st)", "ignorecase": True}})
    assert not where_matches(payload, {"title": {"contains": "重组"}})


def test_regex_walks_list_and_nested_text() -> None:
    payload = {
        "title": ["停牌公告", "复牌提示"],
        "topics": {"sectors": [{"name": "半导体", "code": "BK001"}], "level": "A"},
    }
    assert where_matches(payload, {"title": {"regex": "复牌"}})
    assert where_matches(payload, {"topics": {"regex": "半导体"}})
    assert not where_matches(payload, {"topics": {"regex": "银行"}})


def test_regex_does_not_match_numbers() -> None:
    assert not where_matches({"news_id": 12345}, {"news_id": {"regex": "123"}})
    assert not where_matches({}, {"title": {"regex": ".*"}})


def test_multiple_fields_and_conditions_are_conjunctive() -> None:
    payload = {"title": "重大资产重组停牌", "source": "财联社"}
    where = {"title": {"regex": "停牌"}, "source": "财联社"}
    assert where_matches(payload, where)
    assert not where_matches(payload, {**where, "source": "新浪"})
    # 同一字段多个条件也要同时成立。
    assert where_matches(
        payload, {"title": {"regex": "停牌", "contains": "重组"}}
    )
    assert not where_matches(payload, {"title": {"regex": "停牌", "contains": "减持"}})


# --- 防 ReDoS --------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    ["(a+)+", "(a*)*", "(.+)+", "(a|aa)+$", "(?:ab|a)+", "(\\w+)\\1+", "x" * 300],
)
def test_dangerous_patterns_are_rejected(pattern: str) -> None:
    with pytest.raises(ValueError):
        check_where_regex(pattern)


def test_harmless_group_quantifier_is_allowed() -> None:
    for pattern in ["(?:停牌|立案|重组)", "停牌|立案", "\\d{6}", "[+*]{2}", "(?:ST)"]:
        check_where_regex(pattern)


def test_safe_patterns_under_length_limit_compile() -> None:
    check_where_regex("a" * MAX_REGEX_PATTERN_LENGTH)


def test_redos_pattern_in_storage_fails_closed_and_fast() -> None:
    """绕过校验写进库的高危模式：匹配时按不匹配处理，且必须快速返回。"""
    payload = {"title": "a" * MAX_REGEX_TEXT_LENGTH + "!"}
    started = time.perf_counter()
    assert not where_matches(payload, {"title": {"regex": "(a+)+$"}})
    assert time.perf_counter() - started < 0.5


def test_long_text_is_truncated_before_matching() -> None:
    # 模式本身合法；文本截断到 512 字后，落在 600 字处的关键词不再命中。
    payload = {"title": "a" * 600 + "停牌"}
    assert not where_matches(payload, {"title": {"regex": "停牌$"}})
    assert where_matches(payload, {"title": {"regex": "a{10}"}})


# --- 写入口校验：非法正则报错，不静默降级 ---------------------------------------


async def test_invalid_regex_is_rejected_on_write() -> None:
    store = FakeStore()
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(store).execute(
            agent_id=7,
            on=["market.news_flash", "agent.config_changed"],
            where={"title": {"regex": "("}},
            priority=2,
            budget={},
            partial=False,
        )
    assert info.value.code == "agent.subscription_invalid"
    assert "正则" in str(info.value)
    assert not store.upserts


async def test_redos_regex_is_rejected_on_write() -> None:
    store = FakeStore()
    with pytest.raises(InvalidArgument) as info:
        await UpdateAgentSubscription(store).execute(
            agent_id=7,
            on=["market.news_flash", "agent.config_changed"],
            where={"title": {"regex": "(a+)+"}},
            priority=2,
            budget={},
            partial=False,
        )
    assert info.value.code == "agent.subscription_invalid"
    assert not store.upserts


async def test_valid_regex_is_saved_as_is() -> None:
    store = FakeStore()
    where = {"title": {"regex": "停牌|立案", "ignorecase": True}}
    data = await UpdateAgentSubscription(store).execute(
        agent_id=7,
        on=["market.news_flash", "agent.config_changed"],
        where=where,
        priority=2,
        budget={},
        partial=False,
    )
    assert data["where"] == where


async def test_non_string_regex_and_bad_ignorecase_are_rejected() -> None:
    store = FakeStore()
    for where in (
        {"title": {"regex": 123}},
        {"title": {"regex": "停牌", "ignorecase": "yes"}},
        {"title": {"ignorecase": True}},
    ):
        with pytest.raises(InvalidArgument):
            await UpdateAgentSubscription(store).execute(
                agent_id=7,
                on=["market.news_flash", "agent.config_changed"],
                where=where,  # type: ignore[arg-type]
                priority=2,
                budget={},
                partial=False,
            )
    assert not store.upserts
