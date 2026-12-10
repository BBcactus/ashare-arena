"""选股读适配器（`SqlScreenMarket`）对真表的集成测试。

写的是独立测试库（`ARENA_TEST_DATABASE_URL`，conftest 有生产库闸门），
只插自己那几只票、跑完删干净；库里有更新的行情数据时直接 skip——
`load()` 要求 `trade_date` 恰是窗口最新一天，混进真数据会让断言失真。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from app.analysis.application.screen_query import ScreenQuery, SectorScope, _indicator_meta
from app.analysis.infrastructure.screen_repository import SqlScreenMarket
from app.marketdata.infrastructure.models import (
    FactValuation,
    KlineDaily,
    LhbRecord,
    LhbSeat,
    LhbSeatStats,
    LhbStockStat,
    SectorDaily,
    SectorFlowDaily,
    SectorFlowTick,
    SectorMember,
    SectorMemberSnapshot,
    SectorMemberSnapshotBatch,
    SectorMeta,
    Security,
    StockFlow,
    StockStatusHistory,
    ZbPool,
    ZtPool,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument

TODAY = date(2019, 1, 9)
# 21 个交易日：够 LHB 20 日窗口（窗口含扫描日，desc 取 20 天）。
WINDOW = [TODAY - timedelta(days=offset) for offset in range(20, 0, -1)] + [TODAY]
A = "600951"
B = "600952"
# 只为「全市场当天有龙虎榜数据」造采集痕迹的票，不放进 universe。
LHB_MARKET_CODE = "600999"
_CN = timezone(timedelta(hours=8))
_SEAT_ACTIVE = "A00001"
_SEAT_ACTIVE_2 = "A00003"
_SEAT_OTHER = "B00002"
# 席位画像取表内最新 as_of：用远未来日期钉住，避免被库里其它日期的画像顶掉。
_SEAT_AS_OF = date(2100, 1, 1)
# 这一天故意没有任何龙虎榜记录：10/20 日窗口应判未采集。
LHB_GAP_DAY = TODAY - timedelta(days=7)
# A 的上榜日与净买额：都在近 5 日内，凑 1.8 亿。
_LHB_BOARD = {TODAY: 100_000_000, TODAY - timedelta(days=2): 50_000_000, TODAY - timedelta(days=4): 30_000_000}


@pytest.fixture
async def market_rows() -> AsyncIterator[None]:
    async with session_scope() as session:
        latest = await session.scalar(select(func.max(KlineDaily.trade_date)))
        if latest is not None and latest > TODAY:
            pytest.skip("测试库里已有更新的行情数据，跨日断言会失真")
        _insert(session)
    try:
        yield
    finally:
        async with session_scope() as session:
            await _cleanup(session)


def _insert(session) -> None:
    session.add_all(
        [
            Security(
                code=A,
                name="测试股份",
                market="主板",
                is_st=False,
                listed_date=date(2010, 1, 4),
                float_shares=1_000_000_000,
            ),
            Security(code=B, name="ST测试", market="主板", is_st=False),
            StockStatusHistory(
                code=B,
                start_date=date(2018, 1, 1),
                end_date=date(2020, 1, 1),
                is_st=True,
                name="ST测试",
                source="manual",
                observed_at=datetime(2018, 1, 1, tzinfo=_CN),
            ),
            *[
                KlineDaily(
                    code=A,
                    trade_date=day,
                    open=Decimal(10),
                    high=Decimal(11),
                    low=Decimal("9.8"),
                    close=Decimal(10) + Decimal(index) / 10,
                    volume=1_000_000 + index * 100_000,
                    amount=Decimal(20000000),
                    change_pct=Decimal("0.10") if day == TODAY else Decimal("0.01"),
                )
                for index, day in enumerate(WINDOW)
            ],
            *[
                KlineDaily(
                    code=B,
                    trade_date=day,
                    open=Decimal(20),
                    high=Decimal(21),
                    low=Decimal("19.8"),
                    close=Decimal(20) + Decimal(index) / 10,
                    volume=500_000,
                    amount=Decimal(10000000),
                    change_pct=Decimal("-0.02"),
                )
                for index, day in enumerate(WINDOW)
            ],
            FactValuation(
                code=A,
                trade_date=TODAY,
                pe_ttm=Decimal(15),
                volume_ratio=Decimal("2.5"),
                total_cap=Decimal(5000000000),
                float_cap=Decimal(4000000000),
                as_of=datetime(2019, 1, 9, 15, 10, tzinfo=_CN),
            ),
            FactValuation(
                code=B,
                trade_date=TODAY,
                pe_ttm=Decimal(-50),
                volume_ratio=Decimal("0.8"),
                as_of=datetime(2019, 1, 9, 15, 10, tzinfo=_CN),
            ),
            StockFlow(code=A, trade_date=TODAY, main_net=Decimal(100000000)),
            ZtPool(
                code=A,
                trade_date=TODAY,
                limit_days=2,
                zt_stat="2连板",
                first_limit_time=datetime(2019, 1, 9, 9, 35, tzinfo=_CN),
                last_limit_time=datetime(2019, 1, 9, 14, 20, tzinfo=_CN),
                seal_amount=Decimal(10000000),
                seal_ratio=Decimal("0.002"),
            ),
            ZbPool(code=B, trade_date=TODAY, open_times=1),
            SectorMeta(board_code="801010", board_name="银行", kind="industry"),
            SectorMember(board_code="801010", code=A),
            SectorMeta(board_code="880001", board_name="微盘股", kind="concept"),
            SectorMember(board_code="880001", code=A),
            SectorMeta(board_code="880002", board_name="高送转", kind="concept"),
            SectorMember(board_code="880002", code=B),
            # 全市场采集痕迹：除缺口日外每天一条 primary 记录（别的票）。
            *[
                LhbRecord(
                    trade_date=day,
                    trade_id=f"MK-{day.isoformat()}",
                    code=LHB_MARKET_CODE,
                    name="龙虎榜采集样本",
                    is_primary=True,
                    net_buy=Decimal(1_000_000),
                )
                for day in WINDOW
                if day != LHB_GAP_DAY
            ],
            *[
                LhbRecord(
                    trade_date=day,
                    trade_id=f"A-{day.isoformat()}",
                    code=A,
                    name="测试股份",
                    is_primary=True,
                    net_buy=Decimal(net),
                )
                for day, net in _LHB_BOARD.items()
            ],
            # 同票同日的非 primary 记录（另一上榜原因）：金额不参与聚合。
            LhbRecord(
                trade_date=TODAY,
                trade_id="A-DUP-REASON",
                code=A,
                name="测试股份",
                is_primary=False,
                net_buy=Decimal(900_000_000),
            ),
            # 机构净额取 primary 记录的 inst 席位：-2 日无机构席位是 0（有席位明细、
            # 无 inst 行），不是缺口。
            LhbSeat(
                trade_date=TODAY,
                trade_id=f"A-{TODAY.isoformat()}",
                side="buy",
                rank=3,
                code=A,
                seat_name="机构专用",
                seat_code="0",
                seat_type="inst",
                buy=Decimal(40_000_000),
                net=Decimal(40_000_000),
            ),
            LhbSeat(
                trade_date=TODAY - timedelta(days=4),
                trade_id=f"A-{(TODAY - timedelta(days=4)).isoformat()}",
                side="buy",
                rank=2,
                code=A,
                seat_name="机构专用",
                seat_code="0",
                seat_type="inst",
                buy=Decimal(20_000_000),
                net=Decimal(20_000_000),
            ),
            # 席位：A00001 在买榜/卖榜各一行且数值相同（按整行去重），A00003 卖榜为负。
            LhbSeat(
                trade_date=TODAY,
                trade_id=f"A-{TODAY.isoformat()}",
                side="buy",
                rank=1,
                code=A,
                seat_name="活跃游资一",
                seat_code=_SEAT_ACTIVE,
                seat_type="normal",
                buy=Decimal(20_000_000),
                net=Decimal(20_000_000),
            ),
            LhbSeat(
                trade_date=TODAY,
                trade_id=f"A-{TODAY.isoformat()}",
                side="sell",
                rank=2,
                code=A,
                seat_name="活跃游资一",
                seat_code=_SEAT_ACTIVE,
                seat_type="normal",
                buy=Decimal(20_000_000),
                net=Decimal(20_000_000),
            ),
            LhbSeat(
                trade_date=TODAY,
                trade_id=f"A-{TODAY.isoformat()}",
                side="sell",
                rank=1,
                code=A,
                seat_name="活跃游资二",
                seat_code=_SEAT_ACTIVE_2,
                seat_type="normal",
                sell=Decimal(5_000_000),
                net=Decimal(-5_000_000),
            ),
            LhbSeat(
                trade_date=TODAY,
                trade_id=f"A-{TODAY.isoformat()}",
                side="buy",
                rank=2,
                code=A,
                seat_name="普通营业部",
                seat_code=_SEAT_OTHER,
                seat_type="normal",
                buy=Decimal(99_000_000),
                net=Decimal(99_000_000),
            ),
            LhbSeat(
                trade_date=TODAY - timedelta(days=2),
                trade_id=f"A-{(TODAY - timedelta(days=2)).isoformat()}",
                side="buy",
                rank=1,
                code=A,
                seat_name="活跃游资一",
                seat_code=_SEAT_ACTIVE,
                seat_type="normal",
                buy=Decimal(12_000_000),
                net=Decimal(12_000_000),
            ),
            LhbSeat(
                trade_date=TODAY - timedelta(days=4),
                trade_id=f"A-{(TODAY - timedelta(days=4)).isoformat()}",
                side="buy",
                rank=1,
                code=A,
                seat_name="活跃游资二",
                seat_code=_SEAT_ACTIVE_2,
                seat_type="normal",
                buy=Decimal(4_000_000),
                net=Decimal(4_000_000),
            ),
            LhbSeatStats(seat_code=_SEAT_ACTIVE, as_of_date=_SEAT_AS_OF, grade="A"),
            LhbSeatStats(seat_code=_SEAT_ACTIVE_2, as_of_date=_SEAT_AS_OF, grade="S"),
            LhbSeatStats(seat_code=_SEAT_OTHER, as_of_date=_SEAT_AS_OF, grade="C"),
        ]
    )


async def _cleanup(session) -> None:
    codes = (A, B)
    await session.execute(delete(SectorMember).where(SectorMember.code.in_(codes)))
    await session.execute(
        delete(SectorMeta).where(SectorMeta.board_code.in_(("801010", "880001", "880002")))
    )
    for model in (ZtPool, ZbPool, StockFlow, FactValuation, KlineDaily, StockStatusHistory):
        await session.execute(delete(model).where(model.code.in_(codes)))
    lhb_codes = (*codes, LHB_MARKET_CODE)
    for model in (LhbSeat, LhbRecord, LhbStockStat):
        await session.execute(delete(model).where(model.code.in_(lhb_codes)))
    await session.execute(
        delete(LhbSeatStats).where(
            LhbSeatStats.seat_code.in_((_SEAT_ACTIVE, _SEAT_ACTIVE_2, _SEAT_OTHER))
        )
    )
    await session.execute(delete(Security).where(Security.code.in_(codes)))


async def test_screen_assembles_real_columns(market_rows: None) -> None:
    async with session_scope() as session:
        result = await ScreenQuery(SqlScreenMarket(session)).execute(
            {
                "trade_date": TODAY.isoformat(),
                "where": {"and": [{"field": "is_st", "op": "=", "value": False}]},
                "order_by": [{"field": "volume_ratio", "dir": "desc"}],
                "include": [
                    "volume_ratio",
                    "pe_ttm",
                    "pb",
                    "main_net",
                    "industry",
                    "concept",
                    "concept_count",
                    "in_dynamic_sector",
                    "turnover_rate",
                    "is_limit_up",
                    "first_seal_time",
                    "board_count",
                    "amount",
                ],
            }
        )
    fact = result.to_dict()["fact"]
    assert fact["trade_date"] == TODAY.isoformat()
    assert fact["is_exact_date"] is True
    assert [item["code"] for item in fact["items"]] == [A]
    item = fact["items"][0]
    assert item["name"] == "测试股份"
    assert item["board"] == "main"
    assert item["volume_ratio"] == pytest.approx(2.5)
    assert item["pe_ttm"] == pytest.approx(15.0)
    assert item["main_net"] == pytest.approx(100_000_000.0)
    assert item["industry"] == "银行"
    assert item["concept"] == ["微盘股"]
    assert item["concept_count"] == 1
    assert item["in_dynamic_sector"] is True
    assert item["turnover_rate"] == pytest.approx((1_000_000 + (len(WINDOW) - 1) * 100_000) / 1_000_000_000)
    assert item["is_limit_up"] is True
    assert item["first_seal_time"] == "09:35:00"
    assert item["board_count"] == 2
    # 估值只采到 pe/量比时 pb 必须是 null 而不是 0
    assert item["pb"] is None
    assert item["missing"] == []


async def test_box_days_amp_cap_recomputed_from_kline(market_rows: None) -> None:
    """自定义振幅上限按当日日线现算：A 振幅 12.2%（0.10 下不算），B 振幅 6.1%（算）。"""
    async with session_scope() as session:
        universe = await SqlScreenMarket(session).load(
            TODAY, is_exact_date=True, box_days_caps={"box_days_20": 0.10}
        )
    assert universe is not None
    values = {row["code"]: row["box_days_20#amp_cap=0.1"] for row in universe.rows}
    assert values[A] == 0
    assert values[B] == 20


async def test_st_history_overrides_securities_flag(market_rows: None) -> None:
    async with session_scope() as session:
        result = await ScreenQuery(SqlScreenMarket(session)).execute(
            {
                "trade_date": TODAY.isoformat(),
                "where": {"and": [{"field": "is_st", "op": "=", "value": True}]},
                "include": ["break_count", "concept"],
            }
        )
    fact = result.to_dict()["fact"]
    assert [item["code"] for item in fact["items"]] == [B]
    assert fact["items"][0]["break_count"] == 1


async def test_lhb_window_aggregates_with_gap(market_rows: None) -> None:
    """近 N 日龙虎榜：primary 去重、同日多席位按日计一次、缺日不补 0。"""
    async with session_scope() as session:
        result = await ScreenQuery(SqlScreenMarket(session)).execute(
            {
                "trade_date": TODAY.isoformat(),
                "include": [
                    "lhb_net_amt_5d",
                    "lhb_inst_net_5d",
                    "lhb_active_net_5d",
                    "lhb_on_board_days_5",
                    "lhb_net_amt_10d",
                    "lhb_net_amt_20d",
                    "lhb_on_board_days_20",
                ],
            }
        )
    fact = result.to_dict()["fact"]
    rows = {item["code"]: item for item in fact["items"]}
    a = rows[A]
    # 净额：仅 primary 记录求和，900m 的非 primary 重复原因不参与。
    assert a["lhb_net_amt_5d"] == pytest.approx(180_000_000)
    # 机构：40m + 0（-2 日无机构席位）+ 20m。
    assert a["lhb_inst_net_5d"] == pytest.approx(60_000_000)
    # 游资：15m（买榜/卖榜同数值行去重）+ 12m + 4m，普通席位不计。
    assert a["lhb_active_net_5d"] == pytest.approx(31_000_000)
    # 次数按日去重：TODAY 两条记录（primary + 非 primary）只算 1 天。
    assert a["lhb_on_board_days_5"] == 3
    assert a["indicators"]["lhb_net_amt_5d"]["value"] == pytest.approx(180_000_000)
    # 10/20 日窗口含缺口日：整窗 null，并标记未采集，而不是当成「没上榜」。
    assert a["lhb_net_amt_10d"] is None
    assert a["lhb_net_amt_20d"] is None
    assert a["lhb_on_board_days_20"] is None
    assert "lhb.not_collected" in a["missing"]

    b = rows[B]
    # 窗口完整、该票没上榜：净额/次数都是 0，不是 null。
    assert b["lhb_net_amt_5d"] == pytest.approx(0)
    assert b["lhb_inst_net_5d"] == pytest.approx(0)
    assert b["lhb_active_net_5d"] == pytest.approx(0)
    assert b["lhb_on_board_days_5"] == 0
    assert b["lhb_net_amt_20d"] is None
    assert "lhb.not_collected" in b["missing"]


async def test_missing_source_tables_degrade_to_unavailable(market_rows: None) -> None:
    """迁移没升到位、库里缺 fact_valuation 时，读适配要降级而不是抛 SQL 错误。"""

    async def no_optional_tables(self: SqlScreenMarket) -> set[str]:
        return set()

    original = SqlScreenMarket._existing_tables
    SqlScreenMarket._existing_tables = no_optional_tables  # type: ignore[method-assign]
    try:
        async with session_scope() as session:
            market = SqlScreenMarket(session)
            universe = await market.load(TODAY, is_exact_date=True)
            assert universe is not None
            row = next(item for item in universe.rows if item["code"] == A)
            assert row["volume_ratio"] is None
            assert row["board_count"] is None  # 表不存在 → null，而不是 0
            assert universe.availability["fact_valuation"] is False
            with pytest.raises(InvalidArgument) as caught:
                await ScreenQuery(market).execute(
                    {
                        "trade_date": TODAY.isoformat(),
                        "where": {"field": "volume_ratio", "op": ">", "value": 1},
                    }
                )
            assert caught.value.code == "screen.field_unavailable"
    finally:
        SqlScreenMarket._existing_tables = original  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# S9 板块聚合：快照成分（未来函数）、多板块取涨幅最高、锁定板块、错误码
# ---------------------------------------------------------------------------

SECTOR_TODAY = date(2019, 1, 4)
SNAP_OLD = date(2019, 1, 3)
SNAPSHOT_FLOOR = date(2018, 12, 31)
C = "600953"
BOARD_A = "880101"  # 概念甲：C 一直在
BOARD_B = "880102"  # 概念乙：C 从 SNAP_NEW 起才加入
BOARD_DYN = "880103"  # 昨日涨停（动态板块）
BOARD_IND = "801020"
_SECTOR_BOARDS = (BOARD_A, BOARD_B, BOARD_DYN, BOARD_IND)
# 拥挤度 / 自身 30 日水位窗口：今日 + 前 30 个已收盘交易日（共 31 个自然日）。
# 前 25 天 share=0.002、紧邻的 5 天 0.01、当日 0.02：
#   crowd    = 0.02 / 0.01 = 2.0
#   water_30 = 0.02 / ((25*0.002 + 5*0.01) / 30) = 6.0
_CROWD_DAYS = [SECTOR_TODAY - timedelta(days=offset) for offset in range(30, -1, -1)]


def _sector_share(day: date) -> Decimal:
    if day == SECTOR_TODAY:
        return Decimal("0.02")
    if day >= SECTOR_TODAY - timedelta(days=5):
        return Decimal("0.01")
    return Decimal("0.002")


@pytest.fixture
async def sector_rows() -> AsyncIterator[None]:
    """自己造一条 PIT 时间线：C 在 SNAP_OLD 只属概念甲，SNAP_NEW 起才加入概念乙。"""
    async with session_scope() as session:
        latest = await session.scalar(select(func.max(KlineDaily.trade_date)))
        if latest is not None and latest > SECTOR_TODAY:
            pytest.skip("测试库里已有更新的行情数据，跨日断言会失真")
        latest_sector = await session.scalar(select(func.max(SectorDaily.trade_date)))
        if latest_sector is not None and latest_sector > SECTOR_TODAY:
            pytest.skip("测试库里已有更新的板块水位数据，拥挤度窗口会失真")
        await _insert_sector(session)
    try:
        yield
    finally:
        async with session_scope() as session:
            await _cleanup_sector(session)


async def _insert_sector(session) -> None:
    as_of = datetime(2019, 1, 4, 16, 0, tzinfo=_CN)
    session.add_all(
        [
            Security(
                code=C,
                name="板块测试",
                market="主板",
                is_st=False,
                listed_date=date(2010, 1, 4),
                float_shares=500_000_000,
            ),
            KlineDaily(
                code=C,
                trade_date=SECTOR_TODAY,
                open=Decimal(10),
                high=Decimal("10.5"),
                low=Decimal("9.9"),
                close=Decimal("10.2"),
                volume=300_000,
                amount=Decimal(3000000),
                change_pct=Decimal("0.03"),
            ),
            ZtPool(code=C, trade_date=SECTOR_TODAY, limit_days=1, zt_stat="1连板"),
            SectorMeta(board_code=BOARD_A, board_name="概念甲", kind="concept"),
            SectorMeta(board_code=BOARD_B, board_name="概念乙", kind="concept"),
            SectorMeta(board_code=BOARD_DYN, board_name="昨日涨停", kind="concept"),
            SectorMeta(board_code=BOARD_IND, board_name="行业甲", kind="industry"),
            # 当前名单（fallback 日期用）：C 同时属于两个概念
            SectorMember(board_code=BOARD_A, code=C),
            SectorMember(board_code=BOARD_B, code=C),
            SectorMember(board_code=BOARD_DYN, code=C),
            *[
                SectorFlowDaily(
                    board_code=board,
                    trade_date=day,
                    change_pct=change,
                    main_net=Decimal(main_net),
                    source="test",
                )
                for day in (SNAP_OLD, SECTOR_TODAY)
                for board, change, main_net in (
                    (BOARD_A, Decimal("0.014"), 100_000_000),
                    (BOARD_B, Decimal("0.030"), 200_000_000),
                )
            ],
            *[
                SectorFlowDaily(
                    board_code=board,
                    trade_date=SECTOR_TODAY,
                    change_pct=change,
                    source="test",
                )
                for board, change in (
                    (BOARD_DYN, Decimal("0.001")),
                    (BOARD_IND, Decimal("0.020")),
                )
            ],
            # 拥挤度：前 5 天 0.01、当日 0.02 → crowd = 2.0；前 30 天均值 0.1/30 → water_30 = 6.0
            *[
                SectorDaily(
                    board_code=BOARD_A,
                    kind="concept",
                    trade_date=day,
                    board_name="概念甲",
                    share=_sector_share(day),
                )
                for day in _CROWD_DAYS
            ],
            # PIT 快照：SNAP_OLD 只有概念甲；SNAP_NEW 两个概念都有
            *[
                SectorMemberSnapshotBatch(
                    board_code=board,
                    snapshot_date=day,
                    board_name=name,
                    kind="concept",
                    member_count=1,
                    expected_boards=1,
                    as_of=as_of,
                    ingested_at=as_of,
                    source="test",
                )
                for day, board, name in (
                    (SNAP_OLD, BOARD_A, "概念甲"),
                    (SECTOR_TODAY, BOARD_A, "概念甲"),
                    (SECTOR_TODAY, BOARD_B, "概念乙"),
                    (SECTOR_TODAY, BOARD_DYN, "昨日涨停"),
                )
            ],
        ]
    )
    # 批次表没有 relationship，显式 flush 保证先落父行再落快照（FK）
    await session.flush()
    session.add_all(
        [
            SectorMemberSnapshot(
                board_code=board,
                snapshot_date=day,
                code=C,
                as_of=as_of,
                ingested_at=as_of,
            )
            for day, board in (
                (SNAP_OLD, BOARD_A),
                (SECTOR_TODAY, BOARD_A),
                (SECTOR_TODAY, BOARD_B),
                (SECTOR_TODAY, BOARD_DYN),
            )
        ]
    )


async def _cleanup_sector(session) -> None:
    await session.execute(
        delete(SectorMemberSnapshotBatch).where(
            SectorMemberSnapshotBatch.board_code.in_(_SECTOR_BOARDS)
        )
    )
    await session.execute(
        delete(SectorFlowDaily).where(SectorFlowDaily.board_code.in_(_SECTOR_BOARDS))
    )
    await session.execute(delete(SectorDaily).where(SectorDaily.board_code.in_(_SECTOR_BOARDS)))
    await session.execute(delete(SectorMember).where(SectorMember.code == C))
    await session.execute(
        delete(SectorMeta).where(SectorMeta.board_code.in_(_SECTOR_BOARDS))
    )
    for model in (ZtPool, KlineDaily):
        await session.execute(delete(model).where(model.code == C))
    await session.execute(delete(Security).where(Security.code == C))


async def test_sector_pick_uses_highest_change_board(sector_rows: None) -> None:
    async with session_scope() as session:
        result = await ScreenQuery(SqlScreenMarket(session)).execute(
            {
                "trade_date": SECTOR_TODAY.isoformat(),
                "where": {"field": "sector_change_pct", "op": ">=", "value": 0.0},
                "include": [
                    "sector_change_pct",
                    "sector_zt_count",
                    "sector_main_net",
                    "sector_crowd",
                    "sector_rank",
                ],
            }
        )
    item = result.to_dict()["fact"]["items"][0]
    # 概念甲 0.014 vs 概念乙 0.030（动态板块 0.05 不在 C 名下）→ 取概念乙
    assert item["sector_change_pct"] == pytest.approx(0.030)
    assert item["sector_main_net"] == pytest.approx(200_000_000.0)
    assert item["sector_zt_count"] == 1
    # 概念乙没有 sector_daily → 拥挤度 null，不补 0
    assert item["sector_crowd"] is None
    meta = item["indicators"]["sector_change_pct"]
    assert meta["sector_name"] == "概念乙"
    assert meta["dynamic"] is False
    # 排名按同 kind 涨幅降序：概念乙（0.03）在概念甲（0.014）之前
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        values, _fallback = await market._load_sector(
            SECTOR_TODAY, SectorScope(name="概念甲"), existing
        )
    assert values[C]["sector_crowd"] == pytest.approx(2.0)
    assert values[C]["sector_water_30"] == pytest.approx(6.0)
    assert values[C]["sector_rank"] is not None


#: 申万 kind 的两块自造板块：只用来对拍「多个读入口的 crowd 口径是否一致」。
SW_HI = "880201"
SW_LO = "880202"


async def _seed_sw_boards(session) -> None:
    days = [SECTOR_TODAY - timedelta(days=offset) for offset in range(5, -1, -1)]
    session.add_all(
        [
            SectorMeta(board_code=code, board_name=f"申万{code}", kind="sw")
            for code in (SW_HI, SW_LO)
        ]
    )
    await session.flush()
    session.add_all(
        [
            SectorDaily(
                board_code=code,
                kind="sw",
                trade_date=day,
                board_name=f"申万{code}",
                # 前 5 天 0.01 / 当日 0.02（HI），前 5 天 0.005 / 当日 0.01（LO）→ 现算 crowd 都是 2.0。
                # HI 的 crowd 列写 3.0（故意与现算不同）证明读列优先；LO 的列保持 NULL，
                # 覆盖「当天列未刷新时回落现算」。
                share=(
                    Decimal("0.02")
                    if code == SW_HI and day == SECTOR_TODAY
                    else Decimal("0.01")
                    if code == SW_HI
                    else Decimal("0.01")
                    if day == SECTOR_TODAY
                    else Decimal("0.005")
                ),
                crowd=(
                    Decimal("3.0")
                    if code == SW_HI and day == SECTOR_TODAY
                    else None
                ),
                rank_pct=(
                    Decimal("1.0")
                    if code == SW_HI and day == SECTOR_TODAY
                    else Decimal("0.0")
                    if code == SW_LO and day == SECTOR_TODAY
                    else None
                ),
            )
            for code in (SW_HI, SW_LO)
            for day in days
        ]
    )
    session.add_all(
        [
            SectorFlowDaily(
                board_code=code,
                trade_date=SECTOR_TODAY,
                change_pct=Decimal("0.01"),
                source="test",
            )
            for code in (SW_HI, SW_LO)
        ]
    )


async def _cleanup_sw_boards(session) -> None:
    codes = (SW_HI, SW_LO)
    await session.execute(delete(SectorFlowDaily).where(SectorFlowDaily.board_code.in_(codes)))
    await session.execute(delete(SectorDaily).where(SectorDaily.board_code.in_(codes)))
    await session.execute(delete(SectorMeta).where(SectorMeta.board_code.in_(codes)))


async def test_sector_readers_prefer_crowd_column_with_compute_fallback() -> None:
    """历史已收盘日读 `sector_daily.crowd` 列；列 NULL（盘中未刷新）才回落现算。

    `sector_water` / `sector_board_rows` 两个入口行为必须一致；rank_pct 是横截面名次。
    """
    async with session_scope() as session:
        latest = await session.scalar(select(func.max(SectorDaily.trade_date)))
        if latest is not None and latest > SECTOR_TODAY:
            pytest.skip("测试库里已有更新的板块水位数据，跨日断言会失真")
        await _seed_sw_boards(session)
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            water = {
                row["board_code"]: row
                for row in (await repo.sector_water(kind="sw"))["boards"]
            }
            rows = {
                row["board_code"]: row
                for row in (await repo.sector_board_rows(kind="sw"))["boards"]
            }
        # HI 读列（3.0，与现算 2.0 不同）；LO 列 NULL → 回落现算 2.0
        assert water[SW_HI]["crowd"] == pytest.approx(3.0)
        assert rows[SW_HI]["crowd"] == pytest.approx(3.0)
        assert water[SW_LO]["crowd"] == pytest.approx(2.0)
        assert rows[SW_LO]["crowd"] == pytest.approx(2.0)
        # rank_pct 是当日 share 的横截面名次归一化（1=最高），不是「自身 60 日分位」
        assert rows[SW_HI]["rank"] == 1 and rows[SW_HI]["rank_pct"] == pytest.approx(1.0)
        assert rows[SW_LO]["rank"] == 2 and rows[SW_LO]["rank_pct"] == pytest.approx(0.0)
    finally:
        async with session_scope() as session:
            await _cleanup_sw_boards(session)


async def test_sector_name_locks_specific_board(sector_rows: None) -> None:
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        locked, _ = await market._load_sector(
            SECTOR_TODAY, SectorScope(name="概念甲"), existing
        )
        dynamic, _ = await market._load_sector(
            SECTOR_TODAY, SectorScope(name="昨日涨停"), existing
        )
        industry, _ = await market._load_sector(
            SECTOR_TODAY, SectorScope(kind="industry", name="行业甲"), existing
        )
    assert locked[C]["sector_change_pct"] == pytest.approx(0.014)
    assert locked[C]["_sector_name"] == "概念甲"
    assert dynamic[C]["_sector_dynamic"] is True
    # C 不属于行业甲 → 无板块数据（不会被概念字段串味）
    assert industry.get(C) is None


async def test_unknown_sector_name_raises_ambiguous(sector_rows: None) -> None:
    async with session_scope() as session:
        with pytest.raises(InvalidArgument) as caught:
            await ScreenQuery(SqlScreenMarket(session)).execute(
                {
                    "trade_date": SECTOR_TODAY.isoformat(),
                    "sector_name": "不存在的板块",
                    "where": {"field": "sector_change_pct", "op": ">=", "value": 0},
                }
            )
    assert caught.value.code == "indicator.sector_ambiguous"


async def test_membership_is_point_in_time(sector_rows: None) -> None:
    """C 在 SNAP_OLD 尚未加入概念乙：那天的板块聚合不得命中概念乙（未来函数）。"""
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        before, fallback_before = await market._load_sector(
            SNAP_OLD, SectorScope(), existing
        )
        after, fallback_after = await market._load_sector(
            SECTOR_TODAY, SectorScope(), existing
        )
        members, _ = await market._sector_membership(
            SNAP_OLD, {BOARD_A, BOARD_B}, existing
        )
    assert fallback_before is False and fallback_after is False
    assert before[C]["_sector_name"] == "概念甲"
    assert before[C]["sector_change_pct"] == pytest.approx(0.014)
    assert after[C]["_sector_name"] == "概念乙"
    assert (BOARD_B, C) not in {(row.board_code, row.code) for row in members}


async def test_missing_snapshot_falls_back_to_current_roster(sector_rows: None) -> None:
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        values, fallback = await market._load_sector(
            SNAPSHOT_FLOOR, SectorScope(), existing
        )
    # 早期日期没有任何快照 → 用当前名单，并显式标记 fallback
    assert fallback is True
    assert values[C]["_sector_name"] == "概念甲"  # 当日无行情 → 取 board_code 最小的


# ---------------------------------------------------------------------------
# S10 板块行情的盘中回落：sector_flow_daily 未定格时用 sector_flow_tick 现算
# ---------------------------------------------------------------------------

TICK_TODAY = date(2019, 1, 5)
TICK_SNAP = date(2019, 1, 4)
TICK_AT = datetime(2019, 1, 5, 14, 30, tzinfo=_CN)
T1, T2, T3, T4, T5, T6 = ("600961", "600962", "600963", "600964", "600965", "600966")
TBOARD = "880201"  # 概念「算力」：T1/T2/T3/T6（T3 停牌、T6 退市，都没有 tick）
TBOARD2 = "880202"  # 概念「机器人」：T1/T4
TBOARD_DYN = "880203"  # 昨日涨停（动态板块）：T1
TBOARD_SUP = "880204"  # 停牌板块：只有 T3，必然算不出值
_TICK_BOARDS = (TBOARD, TBOARD2, TBOARD_DYN, TBOARD_SUP)
_TICK_CODES = (T1, T2, T3, T4, T5, T6)


@pytest.fixture
async def tick_sector_rows() -> AsyncIterator[None]:
    """盘中时间线：TICK_SNAP 有收盘定格，TICK_TODAY 只有 tick。"""
    async with session_scope() as session:
        await _insert_tick_sector(session)
    try:
        yield
    finally:
        async with session_scope() as session:
            await _cleanup_tick_sector(session)


async def _insert_tick_sector(session) -> None:
    snap_as_of = datetime(2019, 1, 4, 16, 0, tzinfo=_CN)
    session.add_all(
        [
            SectorMeta(board_code=TBOARD, board_name="算力", kind="concept"),
            SectorMeta(board_code=TBOARD2, board_name="机器人", kind="concept"),
            SectorMeta(board_code=TBOARD_DYN, board_name="昨日涨停", kind="concept"),
            SectorMeta(board_code=TBOARD_SUP, board_name="停牌板块", kind="concept"),
            # 当前名单故意与快照不同：T4 已换板到算力、T5 当日新进——PIT 下都不该算。
            SectorMember(board_code=TBOARD, code=T4),
            SectorMember(board_code=TBOARD, code=T5),
            SectorMember(board_code=TBOARD2, code=T5),
            *[
                SectorMemberSnapshotBatch(
                    board_code=board,
                    snapshot_date=TICK_SNAP,
                    board_name=name,
                    kind="concept",
                    member_count=count,
                    expected_boards=len(_TICK_BOARDS),
                    as_of=snap_as_of,
                    ingested_at=snap_as_of,
                    source="test",
                )
                for board, name, count in (
                    (TBOARD, "算力", 4),
                    (TBOARD2, "机器人", 2),
                    (TBOARD_DYN, "昨日涨停", 1),
                    (TBOARD_SUP, "停牌板块", 1),
                )
            ],
            # T3 停牌、T6 已退市：快照里有、tick 里没有，聚合时不计入也不拖累均值。
            # 盘中最后一拍：T5 有 tick 但不在快照里，不得贡献算力板块。
            *[
                SectorFlowTick(
                    captured_at=TICK_AT,
                    code=code,
                    trade_date=TICK_TODAY,
                    change_pct=change,
                    main_net=Decimal(main_net),
                )
                for code, change, main_net in (
                    (T1, Decimal("0.02"), 1_000_000),
                    (T2, Decimal("0.04"), 2_000_000),
                    (T4, Decimal("-0.01"), -500_000),
                    (T5, Decimal("0.05"), 9_000_000),
                )
            ],
            # 同日更早的收盘定格日（TICK_SNAP）：有 daily 时 tick 一律不用。
            *[
                SectorFlowTick(
                    captured_at=datetime(2019, 1, 4, 14, 30, tzinfo=_CN),
                    code=code,
                    trade_date=TICK_SNAP,
                    change_pct=Decimal("0.50"),
                    main_net=Decimal(50_000_000),
                )
                for code in (T1, T2)
            ],
            *[
                SectorFlowDaily(
                    board_code=board,
                    trade_date=TICK_SNAP,
                    change_pct=change,
                    main_net=Decimal(main_net),
                    source="test",
                )
                for board, change, main_net in (
                    (TBOARD, Decimal("0.10"), 9_000_000_000),
                    (TBOARD2, Decimal("0.08"), 8_000_000_000),
                )
            ],
        ]
    )
    await session.flush()
    # 快照行有到 batch 的复合外键，必须等 batch 落库后再插。
    session.add_all(
        [
            SectorMemberSnapshot(
                board_code=board,
                snapshot_date=TICK_SNAP,
                code=code,
                as_of=snap_as_of,
                ingested_at=snap_as_of,
            )
            for board, codes in (
                (TBOARD, (T1, T2, T3, T6)),
                (TBOARD2, (T1, T4)),
                (TBOARD_DYN, (T1,)),
                (TBOARD_SUP, (T3,)),
            )
            for code in codes
        ]
    )
    await session.flush()


async def _cleanup_tick_sector(session) -> None:
    await session.execute(
        delete(SectorFlowTick).where(SectorFlowTick.code.in_(_TICK_CODES))
    )
    await session.execute(
        delete(SectorFlowDaily).where(SectorFlowDaily.board_code.in_(_TICK_BOARDS))
    )
    await session.execute(
        delete(SectorMemberSnapshot).where(
            SectorMemberSnapshot.board_code.in_(_TICK_BOARDS)
        )
    )
    await session.execute(
        delete(SectorMemberSnapshotBatch).where(
            SectorMemberSnapshotBatch.board_code.in_(_TICK_BOARDS)
        )
    )
    await session.execute(
        delete(SectorMember).where(SectorMember.board_code.in_(_TICK_BOARDS))
    )
    await session.execute(
        delete(SectorMeta).where(SectorMeta.board_code.in_(_TICK_BOARDS))
    )


async def test_sector_falls_back_to_tick_when_daily_missing(
    tick_sector_rows: None,
) -> None:
    """TICK_TODAY 没有 sector_flow_daily：涨幅/主力净额按当日最后一拍 tick 现算。"""
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        values, fallback = await market._load_sector(
            TICK_TODAY, SectorScope(name="算力"), existing
        )
    assert fallback is False
    # 等权均值只算有 tick 的 T1/T2（T3 停牌、T6 退市不拖累）：(0.02 + 0.04) / 2
    assert values[T1]["sector_change_pct"] == pytest.approx(0.03)
    assert values[T1]["sector_main_net"] == pytest.approx(3_000_000.0)
    assert values[T1]["_sector_source"] == "tick"
    assert values[T3]["sector_change_pct"] == pytest.approx(0.03)
    # 当日新进（T5 有 tick 但不在 PIT 快照）不得混进板块
    assert values.get(T5) is None
    # T4 快照里在机器人、当前名单已换到算力：PIT 下不属算力
    assert values.get(T4) is None
    # 用户可见的来源标注
    meta = _indicator_meta("sector_change_pct", values[T1], TICK_AT.isoformat())
    assert meta["source"] == "tick"


async def test_sector_tick_uses_pit_membership_for_dynamic_board(
    tick_sector_rows: None,
) -> None:
    """PIT 快照下动态板块成分与当日一致，可以正常现算（不按当前名单整块丢弃）。"""
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        values, _ = await market._load_sector(
            TICK_TODAY, SectorScope(name="昨日涨停"), existing
        )
    assert values[T1]["sector_change_pct"] == pytest.approx(0.02)
    assert values[T1]["_sector_dynamic"] is True
    assert values[T1]["_sector_source"] == "tick"


async def test_sector_tick_without_quotes_stays_null(tick_sector_rows: None) -> None:
    """板块成分全没有 tick（停牌）：保持 null，不补 0。"""
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        values, _ = await market._load_sector(
            TICK_TODAY, SectorScope(name="停牌板块"), existing
        )
    assert values[T3]["sector_change_pct"] is None
    assert values[T3]["sector_main_net"] is None
    assert values[T3]["_sector_source"] is None


async def test_sector_daily_wins_over_tick_same_day(tick_sector_rows: None) -> None:
    """同一交易日有收盘定格就整批用 daily；没有 daily 的板块也不混入 tick。"""
    async with session_scope() as session:
        market = SqlScreenMarket(session)
        existing = await market._existing_tables()
        daily, _ = await market._load_sector(
            TICK_SNAP, SectorScope(name="算力"), existing
        )
        tick_only, _ = await market._load_sector(
            TICK_SNAP, SectorScope(name="昨日涨停"), existing
        )
    assert daily[T1]["sector_change_pct"] == pytest.approx(0.10)
    assert daily[T1]["_sector_source"] == "sector_flow_daily"
    assert tick_only[T1]["sector_change_pct"] is None
    assert tick_only[T1]["_sector_source"] is None
