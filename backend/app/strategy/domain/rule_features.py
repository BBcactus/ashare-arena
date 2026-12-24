"""声明式盘中策略规则的特征目录 `strategy-features.v1`（item 637 S1）。

目录只是**白名单与口径登记**：规则 spec 只能引用这里列出的特征，真实计算在
S2/S3 的 `rule_features` 求值函数里（标签/窗口与 631 `quote_stream_signals`、633
`market_temperature` 同源）。633 概览/板块温度只有实时快照、历史 as-of 未做，因此
这里显式标 `replay=False`：登记特征存在，但不伪造历史取值（回放求值为 Unknown、
门槛报告给 `feature.replay_unavailable` warning）。

纯领域模块：零框架依赖，不读 IO。
"""

from __future__ import annotations

from dataclasses import dataclass

FEATURE_CATALOG_VERSION = "strategy-features.v1"


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """一个特征的登记项（名字、单位、来源、实时/回放可用性）。"""

    name: str
    unit: str
    source: str
    realtime: bool
    replay: bool
    description: str

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "unit": self.unit,
            "source": self.source,
            "realtime": self.realtime,
            "replay": self.replay,
            "description": self.description,
        }


#: `strategy-features.v1` 全表。名字与 631/633 已有字段/口径对齐（见设计 §4.3）。
_FEATURES: tuple[FeatureSpec, ...] = (
    FeatureSpec("price", "元", "latest tick", True, True, "最新成交价"),
    FeatureSpec("pct_chg", "%", "tick.change_pct", True, True, "当日涨跌幅（百分数）"),
    FeatureSpec("high_day", "元", "tick.high", True, True, "当日最高价"),
    FeatureSpec("low_day", "元", "tick.low", True, True, "当日最低价"),
    FeatureSpec("limit_up", "元", "tick.limit_up", True, True, "涨停价"),
    FeatureSpec("limit_down", "元", "tick.limit_down", True, True, "跌停价"),
    FeatureSpec("ret_30s", "%", "ring.series", True, True, "近 30s 收益率（百分数）"),
    FeatureSpec("ret_60s", "%", "ring.series", True, True, "近 60s 收益率（百分数）"),
    FeatureSpec("ret_180s", "%", "ring.series", True, True, "近 180s 收益率（百分数）"),
    FeatureSpec("volume_delta_60s", "股", "ring.series", True, True, "近 60s 成交量增量"),
    FeatureSpec(
        "volume_surge_ratio", "倍", "ring.series", True, True, "近 60s 均量 / 前 60s 均量"
    ),
    FeatureSpec("book_imbalance", "-1..1", "StreamBook.imbalance", True, True, "买一/卖一盘口失衡"),
    FeatureSpec("spread_bps", "bps", "StreamBook.spread_bps", True, True, "买卖价差（基点）"),
    FeatureSpec("bid1", "元", "StreamBook.bid1", True, True, "买一价（缺失为 Unknown）"),
    FeatureSpec("ask1", "元", "StreamBook.ask1", True, True, "卖一价（缺失为 Unknown）"),
    FeatureSpec(
        "market_temperature_score",
        "分",
        "633 market_temperature（实时概览）",
        True,
        False,
        "市场温度分（633 历史 as-of 未做，回放不可用）",
    ),
    FeatureSpec(
        "stock_microstructure_score",
        "分",
        "633 stock_microstructure（严格 as-of）",
        True,
        True,
        "个股微观结构分",
    ),
    FeatureSpec(
        "sector_temperature_score",
        "分",
        "633 sector_temperature（实时概览）",
        True,
        False,
        "板块温度分（633 历史 as-of 未做，回放不可用）",
    ),
)

FEATURE_CATALOG: dict[str, FeatureSpec] = {item.name: item for item in _FEATURES}

#: 回放不可用的特征（实时可用；登记但不伪造历史值）。
REPLAY_UNAVAILABLE_FEATURES: frozenset[str] = frozenset(
    name for name, spec in FEATURE_CATALOG.items() if not spec.replay
)


def is_known_feature(name: object) -> bool:
    return isinstance(name, str) and name in FEATURE_CATALOG


def feature_names() -> tuple[str, ...]:
    return tuple(FEATURE_CATALOG)


def catalog_payload() -> list[dict[str, object]]:
    return [item.to_dict() for item in _FEATURES]


__all__ = [
    "FEATURE_CATALOG",
    "FEATURE_CATALOG_VERSION",
    "REPLAY_UNAVAILABLE_FEATURES",
    "FeatureSpec",
    "catalog_payload",
    "feature_names",
    "is_known_feature",
]
