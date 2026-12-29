"""资讯分级规则：把三源快讯判成 P0 / P1 / P2（平台 severity，0 最紧急）。

为什么要有：资讯采集每 3 分钟一轮，全部走「资讯批」等于 agent 15 分钟才被叫醒一次，
停牌、立案、重组这类必须先知道的消息会跟普通快讯一起排队。分级只决定**提醒强度**，
不决定对不对——判错了 agent 醒来自己再看原文，所以规则一律**宁可打高不漏**。

规则来源（可配置，见 `Settings.news_severity_rules`）：
- 默认用本模块 `DEFAULT_NEWS_SEVERITY_RULES`；
- 配置成 JSON 数组时**整体覆盖**默认，形如
  `[{"severity": 0, "keywords": ["停牌", "立案"]}, {"severity": 1, "keywords": ["减持"]}]`；
- 空串 / 解析失败 → 回落默认：不能因为写错配置把 P0 整段关掉。

命中多条时取**最紧急**的一条（severity 数值最小）；一条都没命中保持 P2（现状）。
"""
from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass

from app.shared.events.domain.models import Severity

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class NewsSeverityRule:
    """一条分级规则：命中 `keywords` 里任意一个即判为 `severity`。"""

    severity: Severity
    keywords: tuple[str, ...]


#: 内置默认规则。P0 只收「会立刻改变持仓判断」的硬事件（低频、漏了代价大）；
#: 常见但高频的词（涨停/减持/利好）放 P1，避免 P0 变成每轮都响的警报。
DEFAULT_NEWS_SEVERITY_RULES: tuple[NewsSeverityRule, ...] = (
    NewsSeverityRule(
        severity=Severity.P0,
        keywords=(
            "停牌",
            "复牌",
            "暂停交易",
            "暂停上市",
            "终止上市",
            "退市风险",
            "被实施退市风险警示",
            "撤销退市风险警示",
            "摘帽",
            "立案",
            "重大资产重组",
            "重组预案",
            "控制权变更",
            "实际控制人变更",
            "易主",
            "借壳",
            "重大合同",
            "重大利好",
            "爆雷",
            "债务违约",
            "债券违约",
            "商誉减值",
            "破产重整",
            "破产清算",
            "被st",
            # 稳市/资金面总开关：item 271 那次「国家队出手」踏空就是靠这条补上
            "国家队",
            "汇金",
            "平准基金",
            "印花税",
        ),
    ),
    NewsSeverityRule(
        severity=Severity.P1,
        keywords=(
            "利好",
            "利空",
            "增持",
            "减持",
            "回购",
            "收购",
            "中标",
            "涨停",
            "跌停",
            "大涨",
            "大跌",
            "降准",
            "降息",
            "加息",
            "关税",
            "制裁",
            "出口管制",
            "涨价",
            "提价",
            "战略合作",
            "签署",
            "业绩预增",
            "业绩预亏",
            "预增",
            "预亏",
            "业绩预告",
            "股权激励",
            "解禁",
            "定增",
            "配股",
            "分红",
            "问询函",
            "监管函",
            "关注函",
            "风险提示",
            "扭亏",
            "亏损",
            "补贴",
            "获批",
            "投产",
            "量产",
        ),
    ),
)


def parse_news_severity_rules(raw: str | None) -> tuple[NewsSeverityRule, ...]:
    """解析配置里的 JSON 规则；空 / 非法 / 全部条目无效时回落内置默认。"""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_NEWS_SEVERITY_RULES
    try:
        data = json.loads(text)
    except ValueError:
        logger.warning(
            "news_severity_rules_invalid_json", extra={"raw": text[:200]}
        )
        return DEFAULT_NEWS_SEVERITY_RULES
    if not isinstance(data, list):
        logger.warning("news_severity_rules_not_list", extra={"type": type(data).__name__})
        return DEFAULT_NEWS_SEVERITY_RULES

    rules: list[NewsSeverityRule] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        raw_severity = entry.get("severity")
        try:
            severity = Severity(int(raw_severity))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            logger.warning(
                "news_severity_rules_invalid_severity", extra={"severity": raw_severity}
            )
            continue
        raw_keywords = entry.get("keywords")
        if isinstance(raw_keywords, str):
            raw_keywords = [raw_keywords]
        if not isinstance(raw_keywords, (list, tuple)):
            continue
        keywords = tuple(str(word).strip() for word in raw_keywords if str(word).strip())
        if not keywords:
            continue
        rules.append(NewsSeverityRule(severity=severity, keywords=keywords))
    return tuple(rules) or DEFAULT_NEWS_SEVERITY_RULES


def classify_news_severity(
    title: str,
    content: str | None = None,
    rules: Sequence[NewsSeverityRule] | None = None,
) -> Severity:
    """按标题 + 正文命中的关键词判级；无命中回落 P2（不改变现状）。

    关键词与文本都做小写归一（`被ST` 与 `被st` 等价），中文不受影响。
    """
    text = f"{title or ''}\n{content or ''}".lower()
    matched = [
        rule.severity
        for rule in (rules if rules is not None else DEFAULT_NEWS_SEVERITY_RULES)
        if any(keyword.lower() in text for keyword in rule.keywords)
    ]
    return min(matched) if matched else Severity.P2
