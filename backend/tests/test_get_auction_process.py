"""竞价过程查询（S5）：帧序列、summary 现算、缺帧/截断 gap、REST 同信封（纯内存）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.marketdata.api.routes import router
from app.marketdata.application.get_auction_process import GetAuctionProcess
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError, InvalidArgument

CN = timezone(timedelta(hours=8))
DAY = date(2026, 12, 10)


class _Repo:
    def __init__(self, rows: list[dict], name: str | None = "浦发银行") -> None:
        self.rows = rows
        self.name = name
        self.searches: list[dict] = []
        self.lookups: list[str] = []

    async def search_frames(self, *, trade_date, code=None, start_at=None, end_at=None, limit=200):
        self.searches.append(
            {
                "trade_date": trade_date,
                "code": code,
                "start_at": start_at,
                "end_at": end_at,
                "limit": limit,
            }
        )
        rows = self.rows if code is None else [r for r in self.rows if r["code"] == code]
        return rows[:limit]

    async def stock_name(self, code: str) -> str | None:
        self.lookups.append(code)
        return self.name


def _scope(repo: _Repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


def _frame(
    hhmmss: str,
    price: str | None,
    volume: int | None = None,
    *,
    unmatched: int | None = None,
    side: str | None = None,
    prev_close: str | None = "10.00",
    bid1: tuple[str, int] | None = None,
    day: date = DAY,
) -> dict:
    h, m, s = (int(part) for part in hhmmss.split(":"))
    captured = datetime(day.year, day.month, day.day, h, m, s, tzinfo=CN)
    price_d = Decimal(price) if price is not None else None
    return {
        "code": "600000",
        "trade_date": day,
        "captured_at": captured,
        "source_ts": captured,
        "match_price": price_d,
        "match_volume": volume,
        "match_amount": price_d * volume if price_d is not None and volume else None,
        "unmatched_volume": unmatched,
        "unmatched_side": side,
        "bid1_price": Decimal(bid1[0]) if bid1 else None,
        "bid1_volume": bid1[1] if bid1 else None,
        "ask1_price": None,
        "ask1_volume": None,
        "prev_close": Decimal(prev_close) if prev_close else None,
        "change_pct": None,
        "source": "sina",
        "ingested_at": captured,
    }


def _frames() -> list[dict]:
    return [
        _frame("09:15:00", "10.00", 1000, bid1=("10.01", 500)),
        _frame("09:19:00", "10.20", 2000),
        _frame("09:20:00", "10.50", 3000, unmatched=500, side="ask"),
        _frame("09:24:00", "11.00", 8000, unmatched=900, side="ask"),
    ]


def test_frames_and_summary_arithmetic() -> None:
    repo = _Repo(_frames())
    result = asyncio.run(
        GetAuctionProcess(_scope(repo), interval_seconds=20.0).execute("600000", trade_date=DAY)
    )
    fact = result.fact
    assert fact is not None
    assert fact["code"] == "600000"
    assert fact["name"] == "浦发银行"
    assert fact["trade_date"] == "2026-12-10"
    assert fact["frame_count"] == 4
    assert fact["expected_frames"] == 30
    assert fact["frames"][0]["t"] == "09:15:00"
    assert fact["frames"][0]["bid1"] == [Decimal("10.01"), 500]
    assert fact["frames"][0]["ask1"] is None

    summary = fact["summary"]
    assert summary["first_price"] == Decimal("10.00")
    assert summary["last_price"] == Decimal("11.00")
    assert summary["high"] == Decimal("11.00")
    assert summary["low"] == Decimal("10.00")
    # 09:20 前最后一帧 10.20 → 09:20 后第一帧 10.50，delta 是 ratio
    assert summary["jump_at_0920"] == {
        "before": Decimal("10.20"),
        "after": Decimal("10.50"),
        "delta_pct": Decimal("0.029412"),
    }
    assert summary["peak_volume"] == 8000
    # 昨收 10.00、主板 10% → 涨停 11.00，最高帧摸到 11.00
    assert summary["touched_limit_up"] is True

    assert result.gap is not None
    assert "缺 26 帧" in result.gap
    assert "未匹配量源端不可得（2/4 帧）" in result.gap
    assert result.as_of == _frames()[-1]["captured_at"]
    assert repo.searches[-1]["limit"] == 201  # 多取一帧判截断
    assert repo.searches[-1]["code"] == "600000"


def test_expected_frames_follow_runtime_interval_provider() -> None:
    """item 498：期望帧数按运行时采集间隔算（后台热更即生效），不是启动时读死的 env 值。"""
    repo = _Repo(_frames())
    current = {"seconds": 20.0}
    use_case = GetAuctionProcess(_scope(repo), interval_provider=lambda: current["seconds"])

    first = asyncio.run(use_case.execute("600000", trade_date=DAY))
    assert first.fact is not None and first.fact["expected_frames"] == 30

    # 管理员在「数据接口」页把间隔改成 60s：下一次查询就按 60s 算（10 分钟 / 60s）
    current["seconds"] = 60.0
    second = asyncio.run(use_case.execute("600000", trade_date=DAY))
    assert second.fact is not None and second.fact["expected_frames"] == 10
    assert second.gap is not None
    assert "按 60s 间隔应有 10 帧，实际 4" in second.gap


def test_expected_frames_fall_back_to_registered_default_on_bad_provider() -> None:
    """provider 取到脏值（0 / 非数）只影响对照基准，退回注册默认，不让读接口报 500。"""
    repo = _Repo(_frames())

    def _zero() -> float:
        return 0.0

    def _broken() -> float:
        raise TypeError("配置表手写脏值")

    for provider in (_zero, _broken):
        result = asyncio.run(
            GetAuctionProcess(_scope(repo), interval_provider=provider).execute(
                "600000", trade_date=DAY
            )
        )
        assert result.fact is not None and result.fact["expected_frames"] == 30


def test_empty_frames_reports_gap_not_zero() -> None:
    repo = _Repo([])
    result = asyncio.run(
        GetAuctionProcess(_scope(repo)).execute(
            "600000", trade_date=DAY, now=datetime(2026, 12, 10, 10, 0, tzinfo=CN)
        )
    )
    assert result.fact is None
    assert result.gap is not None and result.gap.startswith("auction_process.empty:600000")
    assert "2026-12-10" in result.gap and "09:15–09:25" in result.gap
    assert result.evidence is not None and "auction_frame" in result.evidence


def test_limit_truncates_and_summary_only_covers_returned_frames() -> None:
    repo = _Repo(_frames())
    result = asyncio.run(GetAuctionProcess(_scope(repo)).execute("600000", trade_date=DAY, limit=2))
    fact = result.fact
    assert fact is not None
    assert fact["frame_count"] == 2
    assert [row["t"] for row in fact["frames"]] == ["09:15:00", "09:19:00"]
    assert fact["summary"]["last_price"] == Decimal("10.20")
    assert result.gap is not None and "已按 limit=2 截断" in result.gap
    assert "缺 26 帧" not in result.gap  # 截断时不再叠加「缺 X 帧」，避免双重归因
    assert repo.searches[-1]["limit"] == 3


def test_unmatched_volume_stays_null_without_estimation() -> None:
    rows = [_frame("09:16:00", "10.10", 500)]
    repo = _Repo(rows)
    result = asyncio.run(GetAuctionProcess(_scope(repo)).execute("600000", trade_date=DAY))
    fact = result.fact
    assert fact is not None
    assert fact["frames"][0]["unmatched_volume"] is None
    assert fact["frames"][0]["unmatched_side"] is None
    assert result.gap is not None and "未匹配量源端不可得（1/1 帧）" in result.gap


def test_default_trade_date_falls_back_to_latest_trading_day() -> None:
    saturday = datetime(2026, 12, 12, 9, 0, tzinfo=CN)
    assert not is_trading_day(saturday.date())
    repo = _Repo([_frame("09:16:00", "10.10", 500, day=date(2026, 12, 11))])
    asyncio.run(GetAuctionProcess(_scope(repo)).execute("600000", now=saturday))
    searched = repo.searches[-1]["trade_date"]
    assert searched == date(2026, 12, 11)
    assert is_trading_day(searched)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start_time": "09:25", "end_time": "09:15"},
        {"start_time": "9点15"},
        {"limit": 0},
        {"limit": 601},
    ],
)
def test_invalid_arguments_raise(kwargs: dict) -> None:
    with pytest.raises(InvalidArgument):
        asyncio.run(
            GetAuctionProcess(_scope(_Repo([]))).execute("600000", trade_date=DAY, **kwargs)
        )


def _rest_app(process: GetAuctionProcess) -> FastAPI:
    """最小 app：只挂 marketdata 路由 + 与生产同口径的 DomainError → HTTP 映射。"""
    app = FastAPI()
    app.include_router(router)
    app.state.marketdata = SimpleNamespace(get_quote=object(), get_auction_process=process)

    async def _domain_error(request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=jsonable_encoder(api_error(exc)))

    app.add_exception_handler(DomainError, _domain_error)
    return app


def test_rest_endpoint_returns_same_envelope() -> None:
    repo = _Repo(_frames())
    client = TestClient(_rest_app(GetAuctionProcess(_scope(repo), interval_seconds=20.0)))

    response = client.get(
        "/api/v1/market/auction/process",
        params={"code": "600000", "trade_date": "2026-12-10"},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data) == {"fact", "gap", "evidence", "as_of"}
    assert data["fact"]["frame_count"] == 4
    assert data["fact"]["frames"][0]["t"] == "09:15:00"
    assert data["fact"]["summary"]["touched_limit_up"] is True
    assert data["gap"] is not None and "缺 26 帧" in data["gap"]

    empty = client.get(
        "/api/v1/market/auction/process",
        params={"code": "600001", "trade_date": "2026-12-10"},
    )
    assert empty.status_code == 200
    assert empty.json()["data"]["fact"] is None
    assert "auction_process.empty" in empty.json()["data"]["gap"]


def test_rest_rejects_unknown_or_out_of_range_params() -> None:
    client = TestClient(_rest_app(GetAuctionProcess(_scope(_Repo([])))))
    assert (
        client.get(
            "/api/v1/market/auction/process", params={"code": "600000", "limit": 601}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/v1/market/auction/process", params={"code": "600000", "foo": 1}
        ).status_code
        == 422
    )
    # 时段非法由用例拒（不是静默当默认值）
    assert (
        client.get(
            "/api/v1/market/auction/process",
            params={"code": "600000", "start_time": "09:25", "end_time": "09:15"},
        ).status_code
        == 422
    )
