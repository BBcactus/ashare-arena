"""S2 `fact_valuation`：解析/覆盖度/缺口口径单测（假端口 + 假仓储，不连库）。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.sync_valuation import SyncValuation
from app.marketdata.domain.models import ValuationBatch, ValuationRow
from app.marketdata.infrastructure.eastmoney import parse_valuation_row
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

TARGET = date(2026, 11, 19)
NOW = datetime(2026, 11, 19, 15, 18, tzinfo=CN_TZ)


def _codes(n: int) -> list[str]:
    return [f"6{i:05d}" for i in range(n)]


def _row(code: str, *, pe: str | None = "10.5") -> ValuationRow:
    return ValuationRow(
        code=code,
        pe_ttm=None if pe is None else Decimal(pe),
        pb=Decimal("1.2"),
        volume_ratio=Decimal("2.0"),
        total_cap=Decimal(1000000000),
        float_cap=Decimal(800000000),
        as_of=NOW,
    )


class _Port:
    def __init__(self, batch: ValuationBatch | None = None, *, fail: bool = False) -> None:
        self._batch = batch
        self._fail = fail
        self.requested: list[str] = []

    async def get_valuations(self, codes):
        self.requested = list(codes)
        if self._fail:
            raise DataUnavailable("估值批量取数整批缺失")
        return self._batch or ValuationBatch(
            rows=tuple(_row(code) for code in codes), requested=len(codes)
        )


class _Repo:
    def __init__(self, kline: list[str] | None = None, active: list[str] | None = None) -> None:
        self._kline = kline or []
        self._active = active or []
        self.rows: list[ValuationRow] = []
        self.commits = 0

    async def kline_codes_on(self, trade_date):
        assert trade_date == TARGET
        return list(self._kline)

    async def active_security_codes(self):
        return list(self._active)

    async def upsert_valuations(self, trade_date, rows, *, ingested_at, source=None):
        assert trade_date == TARGET
        self.rows = list(rows)
        return len(self.rows)

    async def commit(self):
        self.commits += 1


class _Gaps:
    def __init__(self) -> None:
        self.records: list[dict] = []
        self.resolved: list[dict] = []

    async def record(self, **kwargs):
        self.records.append(kwargs)
        return True

    async def resolve(self, **kwargs):
        self.resolved.append(kwargs)
        return 1


# ---------------------------------------------------------------- 解析器
def test_parse_valuation_row_keeps_negative_pe_and_yuan_caps() -> None:
    row = parse_valuation_row(
        {
            "f12": "300386",
            "f9": -57.61,
            "f23": 2.39,
            "f10": 0.67,
            "f20": 344049309639,
            "f21": 113972652359,
            "f124": 1796798498,
        },
        ingested_at=NOW,
    )
    assert row is not None
    assert row.pe_ttm == Decimal("-57.61")
    assert row.pb == Decimal("2.39")
    assert row.volume_ratio == Decimal("0.67")
    assert row.total_cap == Decimal(344049309639)
    assert row.float_cap == Decimal(113972652359)
    assert row.as_of is not None


def test_parse_valuation_row_turns_dash_into_none() -> None:
    row = parse_valuation_row(
        {"f12": "920680", "f9": "-", "f23": "-", "f10": "-", "f20": "-", "f21": "-"},
        ingested_at=NOW,
    )
    assert row is not None
    assert not row.has_any_value()
    assert row.pe_ttm is None and row.total_cap is None


def test_parse_valuation_row_rejects_bad_code_and_nonpositive_caps() -> None:
    assert parse_valuation_row({"f12": "-"}, ingested_at=NOW) is None
    row = parse_valuation_row(
        {"f12": "600000", "f9": 6.3, "f10": 0, "f20": 0, "f21": -1},
        ingested_at=NOW,
    )
    assert row is not None
    assert row.volume_ratio is None
    assert row.total_cap is None
    assert row.float_cap is None


# ---------------------------------------------------------------- 用例
@pytest.mark.asyncio
async def test_full_coverage_writes_and_resolves_gap() -> None:
    repo = _Repo(kline=_codes(3))
    gaps = _Gaps()
    result = await SyncValuation(_Port(), repo, gap_recorder=gaps).execute(now=NOW)

    assert result.ok
    assert result.fact["universe_source"] == "kline_daily"
    assert result.fact["coverage"] == 1.0
    assert result.fact["written"] == 3
    assert gaps.records == []
    assert [call["trade_date"] for call in gaps.resolved] == [TARGET]
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_partial_batch_failure_records_batch_failed_gap() -> None:
    codes = _codes(100)
    rows = [_row(code) for code in codes[:96]]
    batch = ValuationBatch(
        rows=tuple(rows),
        requested=100,
        failed_batches=1,
        failed_codes=tuple(codes[96:]),
    )
    gaps = _Gaps()
    result = await SyncValuation(
        _Port(batch), _Repo(kline=codes), gap_recorder=gaps
    ).execute(now=NOW)

    assert result.fact["coverage"] == 0.96
    assert "1 批重试后仍失败" in result.gap
    assert gaps.records[0]["error_type"] == "batch_failed"
    assert gaps.resolved == []


@pytest.mark.asyncio
async def test_coverage_below_eighty_is_fail_level_gap() -> None:
    codes = _codes(100)
    rows = [_row(code) for code in codes[:70]]
    gaps = _Gaps()
    result = await SyncValuation(
        _Port(ValuationBatch(rows=tuple(rows), requested=100)),
        _Repo(kline=codes),
        gap_recorder=gaps,
    ).execute(now=NOW)

    assert result.fact["coverage"] == 0.7
    assert gaps.records[0]["error_type"] == "all_sources_failed"
    assert gaps.records[0]["detail"]["reason"] == "coverage_below_80"


@pytest.mark.asyncio
async def test_coverage_between_80_and_95_is_warn_level_gap() -> None:
    codes = _codes(100)
    rows = [_row(code) for code in codes[:90]]
    gaps = _Gaps()
    await SyncValuation(
        _Port(ValuationBatch(rows=tuple(rows), requested=100)),
        _Repo(kline=codes),
        gap_recorder=gaps,
    ).execute(now=NOW)

    assert gaps.records[0]["error_type"] == "insufficient_rows"


@pytest.mark.asyncio
async def test_universe_falls_back_to_active_securities() -> None:
    repo = _Repo(kline=[], active=["600000"])
    result = await SyncValuation(_Port(), repo).execute(now=NOW)

    assert result.fact["universe_source"] == "securities"
    assert result.fact["requested"] == 1


@pytest.mark.asyncio
async def test_past_trade_date_is_rejected() -> None:
    repo = _Repo(kline=["600000"])
    result = await SyncValuation(_Port(), repo).execute(
        trade_date=date(2026, 11, 18), now=NOW
    )

    assert not result.ok
    assert "不能把" in result.gap
    assert repo.rows == []


@pytest.mark.asyncio
async def test_non_trading_day_is_rejected() -> None:
    """周末 ulist 返回上周五快照，写到周六就是伪造成交日。"""
    saturday = datetime(2026, 11, 21, 15, 18, tzinfo=CN_TZ)
    repo = _Repo(kline=["600000"])
    result = await SyncValuation(_Port(), repo).execute(now=saturday)

    assert not result.ok
    assert "非交易日" in result.gap
    assert repo.rows == []


@pytest.mark.asyncio
async def test_upstream_failure_records_gap_not_exception() -> None:
    gaps = _Gaps()
    repo = _Repo(kline=["600000"])
    result = await SyncValuation(_Port(fail=True), repo, gap_recorder=gaps).execute(now=NOW)

    assert not result.ok
    assert "估值取数失败" in result.gap
    assert gaps.records[0]["error_type"] == "all_sources_failed"
    assert repo.commits == 0
