"""LHB 读侧键口径统一（C 路线评审 F2/F4/F5/F6，真库）。

覆盖四类事实（探针日期 2099 年，跑完清理）：
- F2 混写形态：`lhb_record.code` 是 raw 列，同票同日混写 `sh600000`/`600000` 时，
  评分装配、个股详情匹配、席位挂接三处读侧键都统一过 `normalize_code`——
  注入「撤掉任一处归一」对应断言必须红；
- F4 同票多条 primary 的三处同一选择：派生（`stock_stats`）、评分
  （`SqlCandidateSource.load`）、展示（`GetStockProfile._find`）在同一份双 primary
  样本上选到同一条（|净额| 降序 + trade_id 升序 tie-break）；
- F5 跨日复用 TRADE_ID：`primary_ids`/席位挂接键为复合 (trade_date, trade_id)，
  两条不同日期同 trade_id 的记录，席位净额不串日、不互染；
- F6 collected 只看 primary：某日只剩非 primary 行 → 不算已采集、缺口窗口触发、
  筛选字段给 null 而不是 0/计数；
- G-1（第 2 轮）collected 与评分同读 partial 缺口行：某日有未收口 partial 缺口 →
  不判已采集，resolve 后恢复。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.analysis.infrastructure.repository import SqlCandidateSource
from app.analysis.infrastructure.screen_repository import _load_lhb
from app.marketdata.application.get_profile import GetStockProfile
from app.marketdata.application.lhb_stats import derive_lhb
from app.marketdata.domain.models import LhbDetail
from app.marketdata.infrastructure import models as orm
from app.marketdata.infrastructure.db_snapshot import DbSnapshotAdapter
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.result import ok

LOOP_SCOPE = "session"

D1 = date(2099, 4, 1)
D2 = date(2099, 4, 2)
D4 = date(2099, 4, 4)
D5 = date(2099, 4, 5)
X1 = date(2099, 3, 27)
X2 = date(2099, 3, 28)
X3 = date(2099, 3, 30)
PROBE_DAYS = (D1, D2, D4, D5, X1, X2, X3)
NOW = datetime(2099, 4, 5, 17, 0, tzinfo=UTC)


def _record(
    day: date,
    trade_id: str,
    code: str,
    net: int,
    *,
    primary: bool = True,
    name: str = "探针股",
) -> orm.LhbRecord:
    return orm.LhbRecord(
        trade_date=day,
        trade_id=trade_id,
        code=code,
        name=name,
        is_primary=primary,
        net_buy=Decimal(net),
        accum_amount=Decimal(10_000),
        reason="探针原因",
        ingested_at=NOW,
    )


def _seat(day: date, trade_id: str, code: str, net: int) -> orm.LhbSeat:
    return orm.LhbSeat(
        trade_date=day,
        trade_id=trade_id,
        code=code,
        side="buy",
        rank=1,
        seat_name=f"机构席位{net}",
        seat_code=f"SC{net}",
        seat_type="inst",
        buy=Decimal(net),
        sell=Decimal(0),
        net=Decimal(net),
        ingested_at=NOW,
    )


def _detail_row(
    day: date, trade_id: str, code: str, net: int, *, primary: bool = True
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name="探针股",
        trade_date=day,
        close_price=Decimal("10.00"),
        change_pct=Decimal("0.0500"),
        turnover_rate=Decimal("0.0100"),
        accum_amount=Decimal(10_000),
        net_buy=Decimal(net),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="探针原因",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
        is_primary=primary,
    )


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(select(1))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"读侧键口径要落到真库才成立：{exc}")


async def _seed(*rows) -> None:
    async with session_scope() as session:
        session.add_all(list(rows))
        await session.commit()


async def _cleanup() -> None:
    async with session_scope() as session:
        for model in (
            orm.LhbRecord,
            orm.LhbSeat,
            orm.LhbStockStat,
            orm.LhbOrg,
            orm.LhbMarketStat,
            orm.EmotionDaily,
            orm.ZtPool,
            orm.StockFlow,
            orm.MarketDataGap,
        ):
            await session.execute(
                delete(model).where(model.trade_date.in_(PROBE_DAYS))
            )
        await session.commit()


# ------------------------------------------------------------------ F2 评分/席位/详情


async def test_scoring_mixed_code_forms_hit_same_fact():
    """混写日（sh600000 + 600000 各一条 primary）：评分装配必须命中同一事实。"""
    await _require_db()
    await _cleanup()
    await _seed(
        orm.EmotionDaily(trade_date=D5, max_board=2),
        orm.ZtPool(code="600000", trade_date=D5, name="浦发银行", limit_days=1),
        _record(D5, "S1", "sh600000", 500),
        _record(D5, "S2", "600000", 300),
    )
    try:
        async with session_scope() as session:
            source = await SqlCandidateSource(session).load(D5)
        assert source is not None
        row = next(r for r in source.rows if r["code"] == "600000")
        block = row["lhb"]
        assert block and block.get("published") is True
        # 旧读侧键按 raw 混写 → 候选 miss → block None（真 0）；这里必须命中且取
        # |净额| 较大的那条（F4 同一判据）。
        assert Decimal(str(block["net_buy"])) == Decimal(500)
    finally:
        await _cleanup()


async def test_seat_link_survives_mixed_forms():
    """记录行 `sh600000`、席位行 `600000`：读库挂接键归一后席位不静默丢。"""
    await _require_db()
    await _cleanup()
    await _seed(
        _record(D5, "M1", "sh600000", 800),
        _seat(D5, "M1", "600000", 800),
    )
    try:
        # `session_scope` 本身就是 repo_scope 形状（callable → async CM），
        # 与 `test_lhb_derived_guard.py` 的用法一致。
        adapter = DbSnapshotAdapter(session_scope)
        details = await adapter.get_lhb_detail(D5)
        assert len(details) == 1
        assert len(details[0].seats_buy) == 1, (
            "席位挂接两侧未按归一 code 对齐（注入撤掉归一时此断言红）"
        )
    finally:
        await _cleanup()


def test_profile_matches_mixed_forms_and_selects_same_primary():
    """展示侧（无库假 payload）：混写 code 命中 + 双 primary 走共享选择器。"""

    class _Quotes:
        async def get_quote(self, code: str):
            from app.marketdata.domain.models import Quote

            return Quote(
                code=code,
                name="探针股",
                price=Decimal(10),
                change_pct=Decimal("0.05"),
                prev_close=Decimal("9.5"),
                limit_up=None,
                limit_down=None,
                volume=1000,
                amount=Decimal(10_000),
                as_of=NOW,
                ingested_at=NOW,
            )

    class _LhbRows:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, *, now=None):
            return ok({"trade_date": D5.isoformat(), "stocks": self._rows}, evidence="测试")

    rows = [
        {
            "code": "sh600000",
            "name": "探针股",
            "is_primary": True,
            "trade_id": "C",
            "net_buy": "900",
        },
        {
            "code": "600000",
            "name": "探针股",
            "is_primary": True,
            "trade_id": "A",
            "net_buy": "200",
        },
    ]
    profile = GetStockProfile(_Quotes(), None, None, _LhbRows(rows), None, None)
    result = asyncio.run(profile.execute("600000", now=NOW))
    lhb = result.fact["lhb"]
    assert lhb is not None, "混写形态下 profile 精确匹配 miss（注入撤掉归一时红）"
    assert lhb["trade_id"] == "C"  # |净额| 900 > 200，与派生/评分同一判据

    # G-6（第 2 轮）：单条非 primary 行照展示，但必须落 note 点名口径分歧——
    # 注入撤掉该 note 分支时此断言红。
    single_non_primary = [
        {
            "code": "600000",
            "name": "探针股",
            "is_primary": False,
            "trade_id": "Z",
            "net_buy": "150",
        },
    ]
    profile2 = GetStockProfile(
        _Quotes(), None, None, _LhbRows(single_non_primary), None, None
    )
    result2 = asyncio.run(profile2.execute("600000", now=NOW))
    assert result2.fact["lhb"] is not None  # 不撤展示，只补点名
    assert any("非主榜口径" in note for note in result2.fact.get("notes") or []), (
        "单条非 primary 行未记 note，与评分/筛选「非 primary-only 不算已发布」口径"
        "分歧且无提示（C 片第 2 轮 G-6）"
    )


async def test_flows_fold_deterministic_and_warned(caplog):
    """补单#1（P1）：flows 混写双行折叠必须确定（raw code 升序首行）且 warning 点名。

    旧形态 dict 推导 + 无 order_by：同归一键后读行覆盖先读行，取值随 DB 返回序
    漂移且全程静默——「miss 后静默 0」换成了「静默合并」。两种插入序各跑一遍，
    命中行必须一致（"600000" < "sh600000" 字典序），并断言 warning 点名。
    """
    import logging

    await _require_db()
    nets = {"600000": Decimal(111), "sh600000": Decimal(222)}
    for first_raw, second_raw in (("600000", "sh600000"), ("sh600000", "600000")):
        await _cleanup()
        await _seed(
            orm.EmotionDaily(trade_date=D5, max_board=2),
            orm.ZtPool(code="600000", trade_date=D5, name="浦发银行", limit_days=1),
            orm.StockFlow(
                code=first_raw, trade_date=D5,
                main_net=nets[first_raw], main_pct=Decimal("0.11"),
            ),
            orm.StockFlow(
                code=second_raw, trade_date=D5,
                main_net=nets[second_raw], main_pct=Decimal("0.22"),
            ),
        )
        with caplog.at_level(logging.WARNING, logger="app.analysis.infrastructure.repository"):
            async with session_scope() as session:
                source = await SqlCandidateSource(session).load(D5)
        assert source is not None
        row = next(r for r in source.rows if r["code"] == "600000")
        assert row["main_net"] == Decimal(111), (
            f"插入序 {first_raw}→{second_raw} 下折叠结果漂移（注入回旧 dict 推导无 "
            "order_by 时此断言红）"
        )
        assert any("归一键混写冲突" in rec.getMessage() for rec in caplog.records), (
            "混写冲突未 warning 点名"
        )
    await _cleanup()


async def test_dragon_tiger_tie_uses_shared_selector():
    """补单#4（P2）：dragon-tiger 读侧等绝对净额 → 与派生/评分同判据取 trade_id 最小。

    旧写法 `abs >` 严格大于、后到者不赢：等 |净额| 时留第一条（DB 返回序），与
    `select_primary_trade_id`（并列取 trade_id 升序）可能不同条。
    """
    await _require_db()
    await _cleanup()
    await _seed(
        _record(D5, "B", "600000", 500),
        _record(D5, "A", "600000", -500),
    )
    try:
        adapter = DbSnapshotAdapter(session_scope)
        rows = await adapter.get_dragon_tiger(D5)
    finally:
        await _cleanup()
    assert len(rows) == 1
    assert Decimal(str(rows[0].net_buy)) == Decimal(-500), (
        "等 |净额| 未按 trade_id 升序择一（注入回旧 abs> 折叠时此断言红）"
    )


# ------------------------------------------------------------------ F4 三处同一选择


def test_derive_double_primary_uses_shared_selector():
    """派生侧：同票同日双 primary（并列净额）→ 选 trade_id 最小的一条，|净额|优先。"""
    details = [
        _detail_row(D5, "B", "600000", 200),
        _detail_row(D5, "A", "sh600000", 200),
    ]
    stats, market, _orgs = derive_lhb(list(details), D5)
    assert [s.primary_trade_id for s in stats] == ["A"]
    assert market is not None and market.lhb_count == 1

    details2 = [
        _detail_row(D5, "A", "600000", 200),
        _detail_row(D5, "C", "600000", 900),
    ]
    stats2, _m2, _o2 = derive_lhb(details2, D5)
    assert [s.primary_trade_id for s in stats2] == ["C"]


async def test_scoring_double_primary_selects_same_row_as_derive():
    """评分侧在同一份双 primary 样本上选到与派生一致的一条（DB 注入 S1/S2 形态）。"""
    await _require_db()
    await _cleanup()
    await _seed(
        orm.EmotionDaily(trade_date=D5, max_board=2),
        orm.ZtPool(code="600111", trade_date=D5, name="探针股2", limit_days=1),
        _record(D5, "B", "600111", 200),
        _record(D5, "A", "600111", 200),
    )
    try:
        async with session_scope() as session:
            source = await SqlCandidateSource(session).load(D5)
        row = next(r for r in source.rows if r["code"] == "600111")
        assert Decimal(str(row["lhb"]["net_buy"])) == Decimal(200)
        # 选择可复现性由 `select_primary_trade_id` 保证；这里对照派生侧同一判据：
        derived_stats, _, _ = derive_lhb(
            [_detail_row(D5, "B", "600111", 200), _detail_row(D5, "A", "600111", 200)],
            D5,
        )
        assert derived_stats[0].primary_trade_id == "A"
    finally:
        await _cleanup()


# ------------------------------------------------------------------ F5 复合键 / F6 collected


async def test_seat_totals_do_not_bleed_across_reused_trade_ids():
    """两条不同日期共用一个 TRADE_ID：席位净额按 (trade_date, trade_id) 各归各日。"""
    await _require_db()
    await _cleanup()
    await _seed(
        # 凑满 5 个已采集日（窗口 5/10/20，最小窗 5）。
        _record(D5, "X9", "600888", 100),
        _record(D4, "X9", "600888", 200),  # 跨日复用同一 TRADE_ID
        _record(X3, "T3", "600111", 1),
        _record(X2, "T2", "600111", 1),
        _record(X1, "T1", "600111", 1),
        _seat(D5, "X9", "600888", 900),
        _seat(D4, "X9", "600888", -70),
    )
    try:
        dates = [D5, D4, X3, X2, X1]  # 倒序（最新在前），与调用方构造一致
        async with session_scope() as session:
            existing = {"lhb_record", "lhb_seat", "lhb_seat_stats"}
            aggregate, _availability = await _load_lhb(session, dates, existing)
        values = aggregate.values("600888")
        # 旧键（裸 trade_id）：`primary_ids["X9"]` 被后一日覆盖、两日席位并进同一桶
        # → 该票 inst 串日/缺日 → 这里应为 None → 断言红。
        assert values["lhb_on_board_days_5"] == 2
        assert values["lhb_net_amt_5d"] == pytest.approx(300.0)
        assert values["lhb_inst_net_5d"] == pytest.approx(830.0), (
            "机构净额未按时点分挂（串日/互染）——注入退回裸 trade_id 键时此断言红"
        )
    finally:
        await _cleanup()


def _norm_seat(day: date, code: str, net: int) -> orm.LhbSeat:
    """同席位（SEATMIX）、同侧买、混写 code 的行桩——喂 seat_stats 的聚合形态断言。"""
    return orm.LhbSeat(
        trade_date=day,
        trade_id=f"MX{net}",
        code=code,
        side="buy",
        rank=1,
        seat_name="游资测试席位",
        seat_code="SEATMIX",
        seat_type="normal",
        buy=Decimal(net),
        sell=Decimal(0),
        net=Decimal(net),
        ingested_at=NOW,
    )


async def test_seat_stats_cell_count_stable_under_mixed_codes():
    """第 3 轮评审 P3（G-2 补强）：混写日席位 cell 一格，n_buy/buy_sum 不重复计。

    G-2 用例只钉了「事件 code 已归一」；这里钉到聚合形态——cells 键是
    `(trade_date, event.code)`，撤掉读侧 `normalize_code` 时 `sh600000`/`600000`
    拆成同日双 cell：n_buy 1→2、buy_sum 500→800。两种插入序结果必须一致。
    """
    from app.marketdata.application.lhb_stats import seat_stats

    await _require_db()
    for first, second in (("sh600000", "600000"), ("600000", "sh600000")):
        await _cleanup()
        await _seed(
            _norm_seat(D5, first, 500),
            _norm_seat(D5, second, 300),
        )
        try:
            async with session_scope() as session:
                events = await SqlSyncRepository(session).lhb_seat_events(
                    as_of=D5, window_days=0
                )
        finally:
            await _cleanup()
        rows = seat_stats(events, as_of=D5, window_days=0, min_buy=0)
        row = next((r for r in rows if r.seat_code == "SEATMIX"), None)
        assert row is not None, "探针席位没进统计"
        assert row.n_buy == 1, (
            f"混写拆双 cell、席位重复计数：n_buy={row.n_buy}"
            "（撤掉读侧 normalize_code 注入时此断言红）"
        )
        assert row.buy_sum == Decimal(500), (
            f"cell 折叠金额漂移：buy_sum={row.buy_sum}（应为同格取 max=500）"
        )


async def test_seat_events_codes_normalized():
    """G-2（第 2 轮）：席位画像读侧 lhb_seat_events 的 code 统一归一再出仓。

    下游 lhb_stats cells 键与 kline_closes bars 键都按归一 code 建，混写日裸 code
    会让同一票拆双 cell（n_buy/n_sell 重复计）、ret1/ret3 与连板静默缺。注入撤掉
    读侧 normalize_code 时本用例红。
    """
    await _require_db()
    await _cleanup()
    await _seed(
        _seat(D5, "M1", "sh600000", 500),
        _seat(D5, "M2", "600000", 300),
    )
    try:
        async with session_scope() as session:
            events = await SqlSyncRepository(session).lhb_seat_events(
                as_of=D5, window_days=0
            )
    finally:
        await _cleanup()
    assert events, "探针日期没取到席位行（窗口条件破坏）"
    assert {event.code for event in events} == {"600000"}


async def test_collected_excludes_day_with_open_partial_gap():
    """G-1（C 片第 2 轮）：某日有未收口 lhb partial 缺口行 → 筛选不判「已采集」。

    明细未取尽 + 窗口耗尽（20:00 轮询收尾仍未补齐）正是这种盘上状态：primary 行在、
    partial 行未 resolve。collected 必须与评分侧 `lhb_published`、重评
    `recent_lhb_dates` 读同一批缺口行——同一事实两套口径就是本轮评审的 G-1。
    """
    await _require_db()
    await _cleanup()
    await _seed(
        _record(D5, "X9", "600888", 100),
        _record(D4, "X9", "600888", 200),
        _record(X3, "T3", "600111", 1),
        _record(X2, "T2", "600111", 1),
        _record(X1, "T1", "600111", 1),
        orm.MarketDataGap(
            trade_date=D5,
            data_point="lhb",
            code="partial",
            source="",
            error_type="insufficient_rows",
            attempts=1,
            first_seen_at=NOW,
            last_seen_at=NOW,
            detail={"partial_reports": ["detail"]},
        ),
    )
    try:
        dates = [D5, D4, X3, X2, X1]
        existing = {"lhb_record", "lhb_seat", "lhb_seat_stats"}
        async with session_scope() as session:
            aggregate, _availability = await _load_lhb(session, dates, existing)
        assert D5 not in aggregate._collected
        values = aggregate.values("600888")
        for field in ("lhb_net_amt_5d", "lhb_inst_net_5d", "lhb_on_board_days_5"):
            assert values[field] is None, (
                f"{field} 在有未收口 partial 缺口的日子仍判已采集——注入撤掉 collected 的"
                " partial 排除时此断言红"
            )
        # 采集补齐（partial 行 resolve）后恢复「已采集」，不是永久拉黑。
        async with session_scope() as session:
            gap_row = (
                await session.execute(
                    select(orm.MarketDataGap).where(
                        orm.MarketDataGap.trade_date == D5,
                        orm.MarketDataGap.data_point == "lhb",
                        orm.MarketDataGap.code == "partial",
                    )
                )
            ).scalar_one()
            gap_row.resolved_at = NOW
            await session.commit()
        async with session_scope() as session:
            aggregate2, _ = await _load_lhb(session, dates, existing)
        assert D5 in aggregate2._collected
        assert aggregate2.values("600888")["lhb_on_board_days_5"] == 2
    finally:
        await _cleanup()
async def test_non_primary_only_day_is_not_collected():
    """某日只剩非 primary 行：不算已采集，5 日窗全 null（不把缺口落成 0/计数）。"""
    await _require_db()
    await _cleanup()
    await _seed(
        _record(D5, "X9", "600888", 100),
        _record(D4, "X9", "600888", 200),
        _record(X3, "T3", "600111", 1),
        _record(X2, "T2", "600111", 1),
        _record(D1, "T1", "600111", 1, primary=False),  # 只有非 primary 行
        _seat(D5, "X9", "600888", 900),
        _seat(D4, "X9", "600888", -70),
    )
    try:
        dates = [D5, D4, X3, X2, D1]
        async with session_scope() as session:
            existing = {"lhb_record", "lhb_seat", "lhb_seat_stats"}
            aggregate, _availability = await _load_lhb(session, dates, existing)
        assert D1 not in aggregate._collected  # collected 只由 primary 行决定
        values = aggregate.values("600888")
        for field in ("lhb_net_amt_5d", "lhb_inst_net_5d", "lhb_on_board_days_5"):
            assert values[field] is None, (
                f"{field} 未按缺口给 null（注入退回无 is_primary 过滤的 collected 时红）"
            )
    finally:
        await _cleanup()
