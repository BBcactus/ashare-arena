"""盘中回放 SQL 适配器集成（item 636）：隔离 schema，只用测试库。

验证 `SqlIntradayReplayMarket` 的表投影与真实表结构一致，以及
`RunIntradayReplay` → SQL 适配器 → 引擎 的端到端链路：
- `quote_tick` + `quote_book` 按 `(code, ts)` 合并成帧，盘口按价排序且过滤空档；
- 整日无 tick 的代码回退 `kline_minute`（5 分钟线，无盘口、无累计量），
  不伪造五档；`minute_fallback=False` 时不给回退帧；
- 前收来自 `kline_daily` 之前最近一个交易日；
- `playbook` 取最新 active 版本模板，缺失返回 `None`；
- 端到端：自动规则在帧时点下单，下一时点用上一帧盘口撮合（部分成交写明
  `PARTIAL`），收盘过期解冻，费用逐档 `fee_delta` 累加。

为了不碰共享测试库的 `public` 分区与数据，本文件在测试库建专用隔离 schema，
用 `LIKE public.{table} INCLUDING DEFAULTS` 复制列结构，结束 `DROP SCHEMA ... CASCADE`。
"""
from __future__ import annotations

import json
from datetime import date, datetime, time
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.analysis.application.run_intraday_replay import RunIntradayReplay
from app.analysis.infrastructure.intraday_replay_repository import (
    SqlIntradayReplayMarket,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ, combine_cn

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCHEMA = "intraday_replay_test_636"
D0 = date(2026, 11, 2)
D1 = date(2026, 11, 3)
D2 = date(2026, 11, 4)
# 600036 最后成交日：比 D1 早 75 天（旧实现 45 天回看窗口会取不到前收）
LONG_SUSPENSION_LAST_DAY = date(2026, 8, 20)
TABLES = (
    "securities",
    "kline_daily",
    "quote_tick",
    "quote_book",
    "kline_minute",
    "playbook",
)


def _at(d: date, hms: str) -> datetime:
    return combine_cn(d, time.fromisoformat(hms))


async def _use_schema(session) -> None:
    await session.execute(text(f'SET LOCAL search_path TO "{SCHEMA}", public'))


@pytest_asyncio.fixture(loop_scope="session")
async def replay_schema():
    try:
        async with session_scope() as session:
            for table in TABLES:
                exists = await session.scalar(
                    text("select to_regclass(:t) is not null"), {"t": f"public.{table}"}
                )
                if not exists:
                    raise RuntimeError(f"public.{table} 不存在（测试库未迁移）")
            await session.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
            await session.execute(text(f'CREATE SCHEMA "{SCHEMA}"'))
            for table in TABLES:
                await session.execute(
                    text(
                        f'CREATE TABLE "{SCHEMA}".{table} '
                        f"(LIKE public.{table} INCLUDING DEFAULTS)"
                    )
                )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - 测试库未起/未迁移时跳过
        pytest.skip(f"需要已迁移的测试库（{type(exc).__name__}）")

    try:
        async with session_scope() as session:
            await _use_schema(session)
            await _seed(session)
            await session.commit()
        yield
    finally:
        async with session_scope() as session:
            await session.execute(text(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE'))
            await session.commit()


async def _seed(session) -> None:
    await session.execute(
        text(
            "INSERT INTO securities (code, name, market, is_st, listed_date, status) VALUES "
            "('600000', '测试股份', 'SH', false, :listed1, 'active'), "
            "('600519', '测试茅台', 'SH', false, :listed2, 'active'), "
            "('600036', '测试长停', 'SH', false, :listed3, 'active')"
        ),
        {"listed1": date(2000, 1, 1), "listed2": date(2001, 8, 27), "listed3": date(2002, 4, 9)},
    )
    await session.execute(
        text(
            "INSERT INTO kline_daily (code, trade_date, open, high, low, close, volume) VALUES "
            "('600000', :d0, 10.00, 10.00, 10.00, 10.00, 100000), "
            "('600000', :d1, 10.20, 10.20, 10.20, 10.20, 100000), "
            "('600000', :d2, 10.20, 10.20, 10.20, 10.20, 100000), "
            "('600519', :d0, 20.00, 20.00, 20.00, 20.00, 100000), "
            "('600519', :d1, 20.20, 20.20, 20.20, 20.20, 100000), "
            "('600036', :long_ago, 12.48, 12.50, 12.45, 12.50, 80000)"
        ),
        # 600036 的最后成交日在 D1 前 75 天（>45 天窗口），用于验证前收无回溯上限
        {"d0": D0, "d1": D1, "d2": D2, "long_ago": LONG_SUSPENSION_LAST_DAY},
    )
    tick_rows = [
        # 窗口内 600000 两帧；另有 D0/D2 的帧用来验证窗口外不加载
        ("600000", _at(D1, "09:30:00"), Decimal("10.12"), Decimal("0.012"), 5000, "tencent", "2026-11-03 09:30:00.4+08:00"),
        ("600000", _at(D1, "09:30:03"), Decimal("10.13"), Decimal("0.013"), 8000, "tencent", "2026-11-03 09:30:03.4+08:00"),
        ("600000", _at(D0, "09:30:00"), Decimal("9.99"), Decimal("0.0"), 100, "tencent", "2026-11-02 09:30:00.4+08:00"),
        ("600000", _at(D2, "09:30:00"), Decimal("10.25"), Decimal("0.0"), 100, "tencent", "2026-11-04 09:30:00.4+08:00"),
    ]
    for code, ts, price, chg, vol, src, ing in tick_rows:
        await session.execute(
            text(
                "INSERT INTO quote_tick (code, ts, price, change_pct, volume, source, ingested_at) "
                "VALUES (:code, :ts, :price, :chg, :vol, :src, :ing)"
            ),
            {
                "code": code,
                "ts": ts,
                "price": price,
                "chg": chg,
                "vol": vol,
                "src": src,
                "ing": datetime.fromisoformat(ing),
            },
        )
    # 盘口：09:30:00 有完整两档；空档（price/vol=NULL）与 0 量档要过滤；09:30:03 只有一份过期前的旧档
    book_rows = [
        (
            "600000",
            _at(D1, "09:30:00"),
            Decimal("10.12"), 500, Decimal("10.14"), 300,
            Decimal("10.10"), 1000, Decimal("10.08"), 500,
            "2026-11-03 09:30:00.3+08:00",
        ),
        (
            "600000",
            _at(D1, "09:30:03"),
            None, 0, None, None,
            Decimal("10.10"), 1000, Decimal("10.08"), 500,
            "2026-11-03 09:30:03.3+08:00",
        ),
    ]
    for code, ts, a1, av1, a2, av2, b1, bv1, b2, bv2, ing in book_rows:
        await session.execute(
            text(
                "INSERT INTO quote_book (code, ts, source, ingested_at, "
                "ask1_price, ask1_vol, ask2_price, ask2_vol, "
                "bid1_price, bid1_vol, bid2_price, bid2_vol) VALUES "
                "(:code, :ts, 'tencent', :ing, "
                ":a1, :av1, :a2, :av2, :b1, :bv1, :b2, :bv2)"
            ),
            {
                "code": code,
                "ts": ts,
                "ing": datetime.fromisoformat(ing),
                "a1": a1,
                "av1": av1,
                "a2": a2,
                "av2": av2,
                "b1": b1,
                "bv1": bv1,
                "b2": b2,
                "bv2": bv2,
            },
        )
    # 600519 整日无 tick：回退 5 分钟线
    for hms, close, vol in (("09:35:00", "20.05", 1000), ("09:40:00", "20.10", 1200)):
        await session.execute(
            text(
                "INSERT INTO kline_minute (code, bar_time, klt, trade_date, open, high, low, close, "
                "volume, source, ingested_at) VALUES "
                "('600519', :bar, 5, :d1, :o, :h, :l, :c, :vol, 'eastmoney', :bar)"
            ),
            {
                "bar": _at(D1, hms),
                "d1": D1,
                "o": Decimal(close),
                "h": Decimal(close),
                "l": Decimal(close),
                "c": Decimal(close),
                "vol": vol,
            },
        )
    for key, version, template, status in (
        ("shouyin", 1, {"mode": "t", "sizing_pct": 10, "stop_loss_pct": -5}, "active"),
        ("shouyin", 2, {"mode": "t", "sizing_pct": 12, "stop_loss_pct": -4}, "active"),
        ("shouyin", 3, {"mode": "t", "sizing_pct": 99, "stop_loss_pct": -9}, "deleted"),
    ):
        await session.execute(
            text(
                "INSERT INTO playbook (key, name, version, template, source, status) "
                "VALUES (:key, :key, :version, CAST(:template AS jsonb), 'preset', :status)"
            ),
            {
                "key": key,
                "version": version,
                "template": json.dumps(template),
                "status": status,
            },
        )


async def test_sql_market_loads_days_prev_close_and_merged_frames(replay_schema):
    async with session_scope() as session:
        await _use_schema(session)
        market = SqlIntradayReplayMarket(session)
        assert await market.list_trading_days(D0, D2) == (D0, D1, D2)
        assert await market.list_trading_days(D1, D1) == (D1,)

        day = await market.load_day(D1, ("600000",), minute_fallback=True)
        assert day.trade_date == D1
        assert day.prev_closes["600000"] == Decimal("10.00")
        instrument = day.instruments["600000"]
        assert instrument.name == "测试股份"
        assert instrument.is_st is False

        assert [f.ts for f in day.frames] == [
            _at(D1, "09:30:00"),
            _at(D1, "09:30:03"),
        ]
        first, second = day.frames
        assert all(f.ts.tzinfo is CN_TZ for f in day.frames)
        # 09:30:00：有 tick 有盘口 → 合并帧
        assert first.price == Decimal("10.12")
        assert first.volume == 5000
        assert first.source == "tencent+quote_book"
        assert first.trade_date == D1
        assert first.book is not None
        assert [level.price for level in first.book.asks] == [Decimal("10.12"), Decimal("10.14")]
        assert [level.qty for level in first.book.asks] == [500, 300]
        assert [level.price for level in first.book.bids] == [Decimal("10.10"), Decimal("10.08")]
        # 09:30:03：卖盘全空（NULL / 0 量档被过滤），买盘只留两档
        assert second.price == Decimal("10.13")
        assert second.book is not None
        assert second.book.asks == ()
        assert [level.price for level in second.book.bids] == [Decimal("10.10"), Decimal("10.08")]
        assert [level.qty for level in second.book.bids] == [1000, 500]
        # 窗口外（D2）的帧不会混进来
        assert all(f.trade_date == D1 for f in day.frames)


async def test_sql_market_minute_fallback_only_for_codes_without_ticks(replay_schema):
    async with session_scope() as session:
        await _use_schema(session)
        market = SqlIntradayReplayMarket(session)

        with_fallback = await market.load_day(D1, ("600000", "600519"), minute_fallback=True)
        codes = {f.code for f in with_fallback.frames}
        assert codes == {"600000", "600519"}
        minute_frames = [f for f in with_fallback.frames if f.code == "600519"]
        assert [f.ts for f in minute_frames] == [
            _at(D1, "09:35:00"),
            _at(D1, "09:40:00"),
        ]
        assert [f.price for f in minute_frames] == [Decimal("20.05"), Decimal("20.10")]
        assert all(f.book is None for f in minute_frames)
        assert all(f.volume is None for f in minute_frames)
        assert all(f.source == "kline_minute" for f in minute_frames)
        assert with_fallback.prev_closes["600519"] == Decimal("20.00")

        without_fallback = await market.load_day(D1, ("600000", "600519"), minute_fallback=False)
        assert {f.code for f in without_fallback.frames} == {"600000"}


async def test_sql_market_prev_close_backtracks_long_suspension(replay_schema):
    """停牌 >45 自然日（75 天）仍自然回溯到最后一个成交日收盘，不报 quote.no_prev_close。"""
    async with session_scope() as session:
        await _use_schema(session)
        market = SqlIntradayReplayMarket(session)
        day = await market.load_day(D1, ("600036",), minute_fallback=False)
        assert (D1 - LONG_SUSPENSION_LAST_DAY).days > 60
        assert day.prev_closes["600036"] == Decimal("12.50")
        assert day.frames == ()


async def test_sql_market_playbook_template_latest_active(replay_schema):
    async with session_scope() as session:
        await _use_schema(session)
        market = SqlIntradayReplayMarket(session)
        template = await market.load_playbook_template("shouyin")
        assert template == {"mode": "t", "sizing_pct": 12, "stop_loss_pct": -4}
        assert await market.load_playbook_template("no_such_key") is None


async def test_run_intraday_replay_end_to_end_over_sql_adapter(replay_schema):
    async with session_scope() as session:
        await _use_schema(session)
        market = SqlIntradayReplayMarket(session)
        payload = {
            "start_date": D1.isoformat(),
            "end_date": D1.isoformat(),
            "codes": ["600000"],
            "snapshot_id": "snap-intraday-db-test",
            "strategy": {
                "kind": "playbook",
                "name": "sql-e2e",
                "template": {
                    "mode": "test",
                    "sizing_pct": 10,
                    "stop_loss_pct": 5,
                    "entry_window": ["09:30", "14:30"],
                    "exit": {"time": "14:50"},
                },
            },
        }
        result = await RunIntradayReplay(market, timeout_seconds=10.0).execute(payload)
        out = result.to_dict()
        assert set(out) == {"fact", "gap", "evidence", "as_of"}
        fact = out["fact"]
        assert fact["input"]["source"] == "db:quote_tick+quote_book"
        assert fact["input"]["snapshot_id"] == "snap-intraday-db-test"
        assert fact["input"]["data_method"] == "db"
        assert fact["input"]["granularity"] == "event_time_frames(quote_tick+5level_book)"
        # ingested_at 最大值是 09:30:03.4（last 帧来源的 ingested_at）
        assert out["as_of"] == _at(D1, "09:30:03").replace(microsecond=400000).isoformat()

        summary = fact["summary"]
        # 09:30:00 帧触发自动规则下单 @10.12（10% 仓位 → 9800 股），
        # 09:30:03 时点用 09:30:00 盘口撮合：限价 10.12 只够吃第一档 500@10.12（10.14 超限价），
        # 余 9300 股未成交；09:30:03 新盘口卖盘为空，之后没有更多时点 → 收盘过期解冻。
        assert summary["orders_submitted"] == 1
        assert summary["orders_filled"] == 0
        assert summary["partial_filled_expired"] == 1
        assert summary["fills"] == 1
        assert [(f["price"], f["qty"]) for f in fact["fills"]] == [("10.12", 500)]
        assert fact["orders"][0]["fees_total"] == "5.05"
        assert fact["orders"][0]["avg_fill_price"] == "10.12"
        assert fact["orders"][0]["status"] == "expired"
        assert fact["orders"][0]["filled_qty"] == 500
        assert summary["fees_total"] == "5.05"
        # 现金 1,000,000 - 5060 - 5.05 = 994,934.95；持仓 500 股按 09:30:03 帧价 10.13 盯市 5,065.00
        assert summary["final_equity"] == "999999.95"
        assert "盘中回放" in out["evidence"]
