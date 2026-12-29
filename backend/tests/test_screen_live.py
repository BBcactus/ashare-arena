"""S1：盘中选股扫描的数据底座（解析口径 + 箱体读取 + 命中落库）。

离线部分（不连库）：`parse_live_screen_row` 的单位/缺值口径、`load` 的窗口参数校验。
真库部分：20 根窗口聚合（`HAVING count=20` 挡掉上市不足）、upsert 幂等、
事件补发标记。探针日期 1998 年、探针代码 9999xx，避免与真实数据相撞，结束时清理。

物化对拍（`test_recomputed_box_matches_materialized`）标了 `env_data`：CI 空库由
conftest 跳过；本机对真库跑最近 20 个交易日 × 抽样 50 只。
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, text

from app.analysis.domain.live_screen import LiveScreenHit
from app.analysis.infrastructure.live_screen_store import (
    BOX_BARS,
    SqlLiveScreenStore,
)
from app.marketdata.infrastructure import models as md
from app.marketdata.infrastructure.eastmoney import parse_live_screen_row
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument

TZ8 = timezone(timedelta(hours=8))
CN_TZ = TZ8

#: 探针股票：999901 有完整 20 根；999902 上市不足（窗口内只有 19 根）。
CODE_FULL = "999901"
CODE_NEW = "999902"
PROBE_CODES = (CODE_FULL, CODE_NEW)
#: 探针交易日（1998-01 起连续 21 天，不关心是否真交易日——窗口按传入日期取）。
D0 = date(1998, 1, 1)
DATES = [D0 + timedelta(days=index) for index in range(BOX_BARS + 1)]
WINDOW = DATES[1:]  # T-20..T-1，20 根
PATTERN = "box_breakout_20"
HIT_DATE = date(1998, 2, 1)


def _quote(fields: dict[str, object]) -> dict[str, object]:
    payload: dict[str, object] = {
        "f2": 10.5,
        "f3": 3.5,
        "f5": 1234,
        "f6": 1_300_000.0,
        "f10": 1.8,
        "f12": "600000",
        "f14": "浦发银行",
        "f18": 10.15,
        "f124": 1767225600,
    }
    payload.update(fields)
    return payload


def _ingested() -> datetime:
    return datetime(2026, 12, 10, 10, 0, tzinfo=CN_TZ)


# ---------------------------------------------------------------------------
# 解析口径（离线）
# ---------------------------------------------------------------------------


def test_parse_live_screen_row_units() -> None:
    row = parse_live_screen_row(_quote({}), ingested_at=_ingested())
    assert row is not None
    # f5 是「手」，落库是「股」：×100
    assert row.volume == 1234 * 100
    # f10 量比是倍数，原样
    assert row.volume_ratio == Decimal("1.8")
    # f3 是百分数，落库 ratio：3.5% → 0.035
    assert row.change_pct == Decimal("0.035")
    assert row.price == Decimal("10.5")
    assert row.prev_close == Decimal("10.15")
    assert row.amount == Decimal(1300000)
    assert row.as_of == datetime(2026, 1, 1, 8, 0, tzinfo=CN_TZ)


def test_parse_live_screen_row_missing_f10_does_not_pass_c2() -> None:
    row = parse_live_screen_row(_quote({"f10": "-"}), ingested_at=_ingested())
    assert row is not None
    assert row.volume_ratio is None

    def c2(volume_ratio: Decimal | None) -> bool:
        # S2 的 C2 判据形状：缺值不得当成 0 或 1 放行。
        return volume_ratio is not None and volume_ratio >= Decimal("1.5")

    assert c2(row.volume_ratio) is False


def test_parse_live_screen_row_missing_fields_are_none_not_zero() -> None:
    row = parse_live_screen_row(_quote({"f5": None, "f6": "-"}), ingested_at=_ingested())
    assert row is not None
    assert row.volume is None
    assert row.amount is None


def test_parse_live_screen_row_as_of_falls_back_to_ingested_at() -> None:
    row = parse_live_screen_row(
        _quote({"f124": None}), ingested_at=_ingested()
    )
    assert row is not None
    assert row.as_of == _ingested()


def test_parse_live_screen_row_rejects_bad_code_or_price() -> None:
    assert parse_live_screen_row(_quote({"f12": "abcdef"}), ingested_at=_ingested()) is None
    assert parse_live_screen_row(_quote({"f12": None}), ingested_at=_ingested()) is None
    assert parse_live_screen_row(_quote({"f2": 0}), ingested_at=_ingested()) is None


def test_parse_live_screen_row_change_pct_falls_back_to_prev_close() -> None:
    row = parse_live_screen_row(
        _quote({"f3": None, "f2": 11.0, "f18": 10.0}), ingested_at=_ingested()
    )
    assert row is not None
    assert row.change_pct == Decimal("0.1000")


async def test_load_rejects_wrong_window_size() -> None:
    store = SqlLiveScreenStore(None)  # type: ignore[arg-type]  # 校验在触库之前
    with pytest.raises(InvalidArgument):
        await store.load(WINDOW[:-1])


# ---------------------------------------------------------------------------
# 真库：20 根窗口聚合
# ---------------------------------------------------------------------------


async def _seed_bars() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(md.KlineDaily).where(md.KlineDaily.code.in_(PROBE_CODES))
        )
        await session.execute(
            delete(md.Security).where(md.Security.code.in_(PROBE_CODES))
        )
        session.add(
            md.Security(code=CODE_FULL, name="探针完整", market="主板", is_st=False)
        )
        session.add(
            md.Security(code=CODE_NEW, name="探针次新", market="主板", is_st=False)
        )
        # 完整票：21 天都有 bar；次新票：窗口内只有 19 根（D2..D20）。
        for index, day in enumerate(DATES):
            value = Decimal(10) + Decimal(index) / 10
            session.add(
                md.KlineDaily(
                    code=CODE_FULL,
                    trade_date=day,
                    open=value,
                    high=value + Decimal("0.50"),
                    low=value - Decimal("0.50"),
                    close=value,
                    volume=1000,
                    amount=Decimal(10000),
                    change_pct=Decimal("0.0100"),
                )
            )
        for index, day in enumerate(DATES[2:]):
            value = Decimal(20) + Decimal(index) / 10
            session.add(
                md.KlineDaily(
                    code=CODE_NEW,
                    trade_date=day,
                    open=value,
                    high=value + Decimal("0.50"),
                    low=value - Decimal("0.50"),
                    close=value,
                    volume=1000,
                    amount=Decimal(10000),
                    change_pct=Decimal("0.0100"),
                )
            )


async def _cleanup_probe() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(md.KlineDaily).where(md.KlineDaily.code.in_(PROBE_CODES))
        )
        await session.execute(
            delete(md.Security).where(md.Security.code.in_(PROBE_CODES))
        )
        await session.execute(
            text(
                "DELETE FROM screen_live_hit "
                "WHERE trade_date BETWEEN :start AND :end OR code = ANY(:codes)"
            ),
            {
                "start": DATES[0],
                "end": HIT_DATE,
                "codes": list(PROBE_CODES),
            },
        )


async def test_load_aggregates_20_bars_and_drops_new_stock() -> None:
    await _seed_bars()
    try:
        async with session_scope() as session:
            history = await SqlLiveScreenStore(session).load(WINDOW)
    finally:
        await _cleanup_probe()

    rows = history.by_code()
    assert CODE_FULL in rows
    # 次新票窗口内只有 19 根 → HAVING count(*) = 20 丢弃，不留半截箱体。
    assert CODE_NEW not in rows
    row = rows[CODE_FULL]
    expected_high = max(
        Decimal(10) + Decimal(index) / 10 + Decimal("0.50")
        for index in range(1, BOX_BARS + 1)
    )
    expected_low = min(
        Decimal(10) + Decimal(index) / 10 - Decimal("0.50")
        for index in range(1, BOX_BARS + 1)
    )
    assert row.bars == BOX_BARS
    assert row.box_high == expected_high
    assert row.box_low == expected_low
    assert row.box_amp == (
        (expected_high - expected_low) / expected_low
    ).quantize(Decimal("0.000001"))
    assert row.name == "探针完整"
    assert row.is_st is False
    assert list(history.trade_dates) == WINDOW


# ---------------------------------------------------------------------------
# 真库：upsert 幂等 + 事件补发
# ---------------------------------------------------------------------------


def _hit(
    *,
    seen: datetime,
    price: str = "10.800",
    break_pct: str = "0.0200",
    volume_ratio: str = "1.6000",
) -> LiveScreenHit:
    return LiveScreenHit(
        trade_date=HIT_DATE,
        pattern=PATTERN,
        code=CODE_FULL,
        name="探针完整",
        price=Decimal(price),
        box_high=Decimal("10.000"),
        first_seen_at=seen,
        last_seen_at=seen,
        as_of=seen,
        ingested_at=seen,
        change_pct=Decimal("0.0300"),
        volume_ratio=Decimal(volume_ratio),
        volume=123400,
        amount=Decimal(1300000),
        box_low=Decimal("8.000"),
        box_amp=Decimal("0.2500"),
        break_pct=Decimal(break_pct),
        is_st=False,
    )


async def test_upsert_is_idempotent_and_keeps_first_seen() -> None:
    first = datetime(2026, 12, 10, 9, 35, tzinfo=CN_TZ)
    second = datetime(2026, 12, 10, 9, 40, tzinfo=CN_TZ)
    await _cleanup_probe()
    try:
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            await store.upsert(_hit(seen=first))
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            await store.upsert(
                _hit(
                    seen=second,
                    price="11.200",
                    break_pct="0.1200",
                    volume_ratio="2.5000",
                )
            )
        async with session_scope() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT price, first_seen_at, last_seen_at, hit_count, "
                        "max_break_pct, max_volume_ratio, event_published_at "
                        "FROM screen_live_hit "
                        "WHERE trade_date = :trade_date AND pattern = :pattern "
                        "AND code = :code"
                    ),
                    {"trade_date": HIT_DATE, "pattern": PATTERN, "code": CODE_FULL},
                )
            ).one()
            count = await session.scalar(
                text(
                    "SELECT count(*) FROM screen_live_hit "
                    "WHERE trade_date = :trade_date AND code = :code"
                ),
                {"trade_date": HIT_DATE, "code": CODE_FULL},
            )
        assert count == 1
        assert row.price == Decimal("11.200")
        assert row.first_seen_at == first
        assert row.last_seen_at == second
        assert row.hit_count == 2
        assert row.max_break_pct == Decimal("0.1200")
        assert row.max_volume_ratio == Decimal("2.5000")
        assert row.event_published_at is None
    finally:
        await _cleanup_probe()


async def test_list_unpublished_and_mark_published() -> None:
    seen = datetime(2026, 12, 10, 9, 35, tzinfo=CN_TZ)
    published = datetime(2026, 12, 10, 9, 36, tzinfo=CN_TZ)
    later = datetime(2026, 12, 10, 9, 45, tzinfo=CN_TZ)
    await _cleanup_probe()
    try:
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            await store.upsert(_hit(seen=seen))
            pending = await store.list_unpublished(HIT_DATE, PATTERN)
            assert [hit.code for hit in pending] == [CODE_FULL]
            assert pending[0].hit_count == 1
            assert pending[0].volume == 123400
            assert pending[0].first_seen_at == seen
            marked = await store.mark_published(
                HIT_DATE, PATTERN, [CODE_FULL], published_at=published
            )
            assert marked == 1
            assert await store.list_unpublished(HIT_DATE, PATTERN) == []
        # 已发布后再命中：hit_count 继续涨，event_published_at 不被清掉/不改写。
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            await store.upsert(_hit(seen=later, price="11.000"))
            assert await store.list_unpublished(HIT_DATE, PATTERN) == []
        async with session_scope() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT hit_count, event_published_at FROM screen_live_hit "
                        "WHERE trade_date = :trade_date AND pattern = :pattern "
                        "AND code = :code"
                    ),
                    {"trade_date": HIT_DATE, "pattern": PATTERN, "code": CODE_FULL},
                )
            ).one()
        assert row.hit_count == 2
        assert row.event_published_at == published
    finally:
        await _cleanup_probe()


# ---------------------------------------------------------------------------
# 真库对拍：重算箱体 == 同日物化（env_data，CI 空库跳过）
# ---------------------------------------------------------------------------


@pytest.mark.env_data
async def test_recomputed_box_matches_materialized() -> None:
    """最近 20 个有物化指标的交易日 × 抽样 50 只，重算与物化逐值相等。

    样本只取「窗口内 20 天都有 bar」的票（即 `load` 的输出），停牌缺根的票本来
    就被 `HAVING count=20` 排除，不在本用例的比较范围。价格容差 1e-4、
    振幅容差 1e-6（物化列 `numeric(18,4)` / `numeric(14,6)`）。
    """
    async with session_scope() as session:
        trade_dates = list(
            (
                await session.execute(
                    text(
                        "SELECT DISTINCT trade_date FROM fact_indicator_daily "
                        "ORDER BY trade_date DESC LIMIT 60"
                    )
                )
            ).scalars()
        )
    if len(trade_dates) < BOX_BARS + 1:
        pytest.skip("fact_indicator_daily 不足以覆盖 20 天窗口")

    targets = trade_dates[:20]
    compared = 0
    mismatches: list[dict[str, object]] = []
    for target in targets:
        window = sorted(day for day in trade_dates if day < target)[-BOX_BARS:]
        if len(window) < BOX_BARS:
            continue
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            history = await store.load(window)
            materialized = (
                await session.execute(
                    text(
                        "SELECT code, box_high_20, box_low_20, box_amp_20 "
                        "FROM fact_indicator_daily WHERE trade_date = :trade_date"
                    ),
                    {"trade_date": target},
                )
            ).all()
        available = {str(code): (high, low, amp) for code, high, low, amp in materialized}
        codes = sorted(set(available) & set(history.by_code()))
        sample = sorted(
            random.Random(target.toordinal()).sample(codes, min(50, len(codes)))
        )
        for code in sample:
            row = history.by_code()[code]
            box_high, box_low, box_amp = available[code]
            compared += 1
            if (
                abs(row.box_high - box_high) > Decimal("0.0001")
                or abs(row.box_low - box_low) > Decimal("0.0001")
                or abs(row.box_amp - box_amp) > Decimal("0.000001")
            ):
                mismatches.append(
                    {
                        "trade_date": target,
                        "code": code,
                        "recomputed": (row.box_high, row.box_low, row.box_amp),
                        "materialized": (box_high, box_low, box_amp),
                    }
                )
    assert compared > 0, "最近 20 个交易日没有可对拍的股票"
    assert mismatches == [], f"箱体与物化不一致：{mismatches[:5]}"
