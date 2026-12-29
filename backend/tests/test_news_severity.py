"""资讯分级单测（纯函数，不连库不联网）。

口径（item 432）：分级只决定「提醒强度」不决定「对不对」——命中关键词即升级，
未命中保持 P2 进资讯批；规则宁可打高（P0 多推一条的代价是 agent 多看一眼，
漏推的代价是错过停牌/立案这类硬消息）。
"""
from __future__ import annotations

import json

from app.marketdata.domain.news_severity import (
    DEFAULT_NEWS_SEVERITY_RULES,
    NewsSeverityRule,
    classify_news_severity,
    parse_news_severity_rules,
)
from app.shared.events.domain.models import Severity


def test_default_rules_have_p0_and_p1_buckets():
    by_severity = {rule.severity for rule in DEFAULT_NEWS_SEVERITY_RULES}
    assert by_severity == {Severity.P0, Severity.P1}
    p0 = next(rule for rule in DEFAULT_NEWS_SEVERITY_RULES if rule.severity == Severity.P0)
    assert "停牌" in p0.keywords
    assert "立案" in p0.keywords


def test_classify_upgrades_on_hard_events():
    assert classify_news_severity("某公司被立案调查") == Severity.P0
    assert classify_news_severity("某公司股票停牌") == Severity.P0
    # 标题没有就查正文
    assert classify_news_severity("公司公告", "因重大资产重组停牌") == Severity.P0


def test_classify_keeps_p1_and_defaults_to_p2():
    assert classify_news_severity("某公司股东减持计划") == Severity.P1
    assert classify_news_severity("沪指高开低走") == Severity.P2
    assert classify_news_severity("") == Severity.P2


def test_classify_picks_highest_severity_when_multiple_match():
    # 「增持」（P1）+「停牌」（P0）同时命中 → 取更重的 P0
    assert classify_news_severity("大股东增持后停牌") == Severity.P0


def test_classify_accepts_custom_rules():
    rules = (
        NewsSeverityRule(severity=Severity.P0, keywords=("光刻机",)),
        NewsSeverityRule(severity=Severity.P1, keywords=("半导体",)),
    )

    assert classify_news_severity("光刻机出口管制升级", rules=rules) == Severity.P0
    assert classify_news_severity("半导体设备招标", rules=rules) == Severity.P1
    assert classify_news_severity("白酒动销", rules=rules) == Severity.P2
    # 自定义规则不吃内置关键词
    assert classify_news_severity("某公司停牌", rules=rules) == Severity.P2


def test_classify_is_case_insensitive_for_latin_keywords():
    rules = (NewsSeverityRule(severity=Severity.P0, keywords=("St",)),)

    assert classify_news_severity("某公司被ST", rules=rules) == Severity.P0


def test_parse_rules_reads_json():
    raw = json.dumps(
        [
            {"severity": 0, "keywords": ["停牌", " 立案 "]},
            {"severity": 1, "keywords": ["减持"]},
        ]
    )

    rules = parse_news_severity_rules(raw)

    assert [(rule.severity, rule.keywords) for rule in rules] == [
        (Severity.P0, ("停牌", "立案")),
        (Severity.P1, ("减持",)),
    ]


def test_parse_rules_falls_back_to_defaults_on_bad_config():
    for raw in (None, "", "  ", "not-json", "{}", "[]", '[{"severity": 9, "keywords": ["x"]}]'):
        assert parse_news_severity_rules(raw) == DEFAULT_NEWS_SEVERITY_RULES
