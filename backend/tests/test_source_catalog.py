"""源目录（P1 合一源注册表）契约测试：能力枚举、目录声明、adapter 方法存在性。

这些测试是 `marketdata/domain/source_catalog.py` 的门闸：
- 能力枚举的字符串值是落库/配置口径，改动即为契约变更；
- 目录里每个声明的方法必须在对应 adapter 上真实存在（import 校验，不联网）；
- 设计稿点名的几条易错声明（东财五档、腾讯北证 50、同源双适配器）在这里钉住。
"""
from __future__ import annotations

import pytest

from app.marketdata.domain.source_catalog import (
    BUILTIN_SOURCES,
    capability_spec,
    source_spec,
    sources_for,
    supports_capability,
)
from app.marketdata.infrastructure import registry
from app.shared.kernel.data_capability import DataCapability


def test_capability_values_are_unique_and_stable() -> None:
    values = [item.value for item in DataCapability]
    assert len(values) == len(set(values)) == 26
    # 值是配置/落库口径，必须与设计稿 §3.1 逐字一致；改名等于破坏契约。
    assert DataCapability.QUOTE == "quote"
    assert DataCapability.KLINE_INDEX_ALL == "kline_index_all"
    assert DataCapability.POOL_SNAPSHOT == "pool_snapshot"
    assert DataCapability.SECURITY_MASTER == "security_master"
    assert DataCapability.AUCTION_PROCESS == "auction_process"


def test_capability_round_trips_from_string() -> None:
    for item in DataCapability:
        assert DataCapability(item.value) is item


def test_builtin_sources_are_unique() -> None:
    names = [spec.name for spec in BUILTIN_SOURCES]
    assert names == ["eastmoney", "tencent", "sina", "ths", "zzshare", "cls", "wscn"]
    for spec in BUILTIN_SOURCES:
        capabilities = [item.capability for item in spec.capabilities]
        assert len(capabilities) == len(set(capabilities)), f"{spec.name} 能力重复"


@pytest.mark.parametrize("source", BUILTIN_SOURCES, ids=lambda spec: spec.name)
def test_every_declared_method_exists_on_its_adapter(source) -> None:
    """目录声明的方法必须真实存在：改名 adapter 方法而不改目录 → 这里先红。"""
    for declared in source.capabilities:
        adapter = registry.resolve(declared.adapter or source.adapter)
        missing = [
            method for method in declared.methods if not callable(getattr(adapter, method, None))
        ]
        assert not missing, f"{source.name}/{declared.capability.value} 缺方法：{missing}"


def test_validate_adapter_reports_source_capability_and_missing_method() -> None:
    class Broken:
        def get_quote(self) -> None: ...

    with pytest.raises(ValueError) as excinfo:
        registry.validate_adapter(
            "eastmoney", Broken(), capability=DataCapability.QUOTE
        )
    message = str(excinfo.value)
    assert "eastmoney" in message
    assert "QUOTE" in message
    assert "get_quotes" in message
    assert "template.py" in message


def test_eastmoney_does_not_declare_depth() -> None:
    """东财有 get_depth 但明确抛 DataUnavailable，声明 DEPTH 会把请求发给它再失败。"""
    assert not supports_capability("eastmoney", DataCapability.DEPTH)
    with pytest.raises(ValueError, match="不提供 DEPTH"):
        capability_spec("eastmoney", DataCapability.DEPTH)


def test_tencent_index_all_is_partial_with_floor() -> None:
    declared = capability_spec("tencent", DataCapability.KLINE_INDEX_ALL)
    assert declared.equivalence == "partial"
    assert declared.min_rows == 100
    assert declared.limitations


def test_tencent_declares_partial_index_quote() -> None:
    """腾讯是 INDEX_QUOTE 的备源：只覆盖 6 个指数，必须声明 partial 而不是 exact。"""
    declared = capability_spec("tencent", DataCapability.INDEX_QUOTE)
    assert declared.equivalence == "partial"
    assert declared.limitations == ("仅 6 个指数",)
    assert sources_for(DataCapability.INDEX_QUOTE) == ["eastmoney", "tencent"]


def test_tencent_declares_partial_daily_kline() -> None:
    """P5.4：腾讯是个股日线备源，但不给成交额、单页 640、不复权，必须 partial。"""
    declared = capability_spec("tencent", DataCapability.DAILY_KLINE)
    assert declared.methods == ("get_daily_kline",)
    assert declared.equivalence == "partial"
    assert any("amount" in item for item in declared.limitations)
    assert any("640" in item for item in declared.limitations)
    assert sources_for(DataCapability.DAILY_KLINE) == ["eastmoney", "tencent", "zzshare"]


def test_same_source_uses_capability_level_adapters() -> None:
    """同花顺资讯 ≠ 涨停原因、新浪指数 K 线 ≠ 板块、东财竞价/日历各自一层。"""
    assert capability_spec("ths", DataCapability.NEWS).adapter is not None
    assert capability_spec("ths", DataCapability.ZT_REASON).adapter is None
    assert capability_spec("sina", DataCapability.KLINE_INDEX).adapter is not None
    assert capability_spec("sina", DataCapability.SECTOR_LIST).adapter is None
    assert capability_spec("eastmoney", DataCapability.AUCTION).adapter is not None
    assert capability_spec("eastmoney", DataCapability.CALENDAR).adapter is not None


def test_news_sources_are_fanout() -> None:
    for name in ("ths", "cls", "wscn"):
        declared = capability_spec(name, DataCapability.NEWS)
        assert declared.mode == "fanout"
        assert declared.allow_empty


def test_sources_for_orders_by_priority() -> None:
    assert sources_for(DataCapability.DEPTH) == ["tencent"]
    assert sources_for(DataCapability.NEWS) == ["cls", "wscn", "ths"]
    assert sources_for(DataCapability.KLINE_STOCK) == ["eastmoney", "tencent"]
    assert source_spec("eastmoney").priority == 10


def test_unknown_source_lists_available() -> None:
    with pytest.raises(ValueError, match="未知数据源"):
        source_spec("no_such_source")
