"""兜底源解析与降级链路单测（固定报文，不联网）。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from app.marketdata.infrastructure.fallback import FallbackKlinePort, FallbackQuotePort
from app.marketdata.infrastructure.sina import SinaKlineAdapter, SinaSectorAdapter
from app.marketdata.infrastructure.tencent import TencentAdapter
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

INGESTED = datetime(2026, 11, 19, 15, 30, tzinfo=CN_TZ)

_TS = "20261119150000"


def _quote_line(symbol: str, code: str, name: str, price: str, prev: str, volume: str, amount_wan: str) -> str:
    parts = ["0"] * 88
    parts[0], parts[1], parts[2] = "1", name, code
    parts[3], parts[4], parts[5] = price, prev, prev
    parts[6] = volume
    parts[30] = _TS
    parts[32] = "1.23"
    parts[33], parts[34] = "10.80", "10.50"
    parts[37] = amount_wan
    return f'v_{symbol}="{"~".join(parts)}";'


def test_parse_tencent_quote_main_board_volume_in_hands():
    quote = TencentAdapter.parse_quote(
        _quote_line("sh600000", "600000", "浦发银行", "10.70", "10.57", "677634", "72476"),
        ingested_at=INGESTED,
    )
    assert quote.code == "600000"
    assert quote.price == Decimal("10.70")
    assert quote.volume == 67763400          # 手 → 股
    assert quote.amount == Decimal(724760000)
    assert quote.change_pct == Decimal("0.0123")
    assert quote.limit_up == Decimal("11.63")
    assert quote.source == "tencent"


def test_parse_tencent_quote_star_volume_already_in_shares():
    quote = TencentAdapter.parse_quote(
        _quote_line("sh688981", "688981", "中芯国际", "122.25", "115.10", "87563311", "1049604"),
        ingested_at=INGESTED,
    )
    assert quote.volume == 87563311           # 科创板不乘 100
    assert (quote.amount / quote.volume).quantize(Decimal("0.01")) == Decimal("119.87")


def test_parse_tencent_quote_rejects_bad_price():
    with pytest.raises(DataUnavailable):
        TencentAdapter.parse_quote(
            _quote_line("sh600000", "600000", "浦发银行", "0.00", "10.57", "100", "1"),
            ingested_at=INGESTED,
        )


def test_sina_sector_flow_marks_missing_net_inflow():
    payload = (
        'var S_Finance_bankuai_sinaindustry = '
        '{"new_blhy":"new_blhy,玻璃行业,19,12.525789473684,-0.18684210526316,'
        '-1.469735861555,439409034,5743071909,sh600176,1.509,26.900,0.400,中国巨石"};'
    )
    flows = SinaSectorAdapter.parse_sector_flow(payload)
    assert len(flows) == 1
    flow = flows[0]
    assert flow.sector_code == "new_blhy"
    assert flow.sector_name == "玻璃行业"
    assert flow.change_pct == Decimal("-0.0147")
    assert flow.amount == Decimal(5743071909)
    assert flow.source == "sina"
    assert flow.level["member_count"] == 19
    assert flow.level["leader_name"] == "中国巨石"
    assert flow.level["gap"] == "net_inflow_missing"
    assert flow.to_payload()["net_inflow"] == "0"


class _Port:
    def __init__(self, *, fail: bool = False, source: str = "eastmoney") -> None:
        self.fail = fail
        self.source = source
        self.calls = 0

    async def get_quote(self, code: str):
        self.calls += 1
        if self.fail:
            raise DataUnavailable("boom")
        from app.marketdata.infrastructure.tencent import TencentAdapter as _T

        quote = _T.parse_quote(
            _quote_line("sh600000", "600000", "浦发银行", "10.70", "10.57", "100", "10"),
            ingested_at=INGESTED,
        )
        object.__setattr__(quote, "source", self.source) if hasattr(quote, "__slots__") else None
        return quote

    async def get_quotes(self, codes: list[str]):
        if self.fail:
            raise DataUnavailable("boom")
        return {code: await self.get_quote(code) for code in codes}


@pytest.mark.asyncio
async def test_fallback_quote_port_uses_secondary_on_failure():
    primary = _Port(fail=True)
    secondary = _Port(source="tencent")
    port = FallbackQuotePort(primary, secondary)
    quote = await port.get_quote("600000")
    assert quote.source == "tencent"
    assert secondary.calls == 1

    quotes = await port.get_quotes(["600000"])
    assert "600000" in quotes


@pytest.mark.asyncio
async def test_fallback_quote_port_keeps_primary_when_healthy():
    primary = _Port()
    secondary = _Port()
    port = FallbackQuotePort(primary, secondary)
    await port.get_quote("600000")
    assert primary.calls == 1
    assert secondary.calls == 0


class _KlinePort:
    def __init__(self, bars):
        self._bars = bars
        self.calls = 0

    async def get_index_kline_all(self, index, *, adjust="none"):
        self.calls += 1
        return self._bars


@pytest.mark.asyncio
async def test_fallback_kline_port_skips_sources_with_too_little_history():
    thin = _KlinePort([object()])
    full = _KlinePort([object()] * 120)
    chain = FallbackKlinePort(thin, full)
    bars = await chain.get_index_kline_all("bj50")
    assert len(bars) == 120
    assert thin.calls == 1 and full.calls == 1


def test_sina_index_kline_parses_jsonp():
    text = (
        "/*<script>location.href='//sina.com';</script>*/ var _=(["
        '{"day":"2026-11-18","open":"100.1","high":"101.2","low":"99.8","close":"100.9","volume":"12345"},'
        '{"day":"2026-11-19","open":"100.9","high":"102.0","low":"100.5","close":"101.5","volume":"22345"}'
        "]);"
    )
    bars = SinaKlineAdapter.parse_index_kline(text, code="bj50")
    assert [b.trade_date.isoformat() for b in bars] == ["2026-11-18", "2026-11-19"]
    assert bars[-1].close == Decimal("101.5")
    assert bars[-1].amount is None
    assert bars[-1].source == "sina"
    assert bars[-1].as_of.hour == 15
