"""买入账户解析：被否定的账户提及不能当成点名。"""
from __future__ import annotations

from app.agent.infrastructure.account_scope import _has_affirmative_mention, _is_negated_before


def test_negated_account_mention_is_not_affirmative() -> None:
    clause = "不要用备用账户下单"
    index = clause.index("备用账户")
    assert _is_negated_before(clause, index) is True
    assert _has_affirmative_mention("不要用备用账户下单，帮我买入 600000", "a2", "备用账户") is False


def test_affirmative_mention_after_negated_clause_still_counts() -> None:
    assert _has_affirmative_mention("别用备用账户，用模拟账户买入", "a1", "模拟账户") is True
    assert _has_affirmative_mention("别用备用账户，用模拟账户买入", "a2", "备用账户") is False
    assert _has_affirmative_mention("帮我买入 600000，用备用账户", "a2", "备用账户") is True


def test_negation_after_mention_does_not_cancel_it() -> None:
    assert _has_affirmative_mention("用备用账户买入，不要满仓", "a2", "备用账户") is True
