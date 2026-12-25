"""盘中行情快照采集单测（不连库不联网）。

覆盖：范围优先级/去重/截断、tick 字段与时间戳、五档缺档截断、幂等 SQL、
非交易时段与节假日跳过、缺行情/旧行情/缺五档的降级 gap、单来源失败隔离。
连库语义（`ON CONFLICT DO NOTHING` 真实执行）由仓储编译 SQL + 迁移冒烟覆盖。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.dialects import postgresql

from app.marketdata.application.collect_snapshot import CollectQuoteSnapshot
from app.marketdata.domain.models import Depth, DepthLevel, Quote
from app.marketdata.domain.snapshot import (
    SCOPE_ACTIVE,
    SCOPE_POSITION,
    SCOPE_WATCH,
    BookRow,
    ScopeResult,
    SymbolGroup,
    TickRow,
    plan_symbols,
)
from app.marketdata.infrastructure.quote_snapshot_repository import (
    SqlQuoteSnapshotRepository,
    _book_values,
)
from app.marketdata.infrastructure.snapshot_scope import CompositeSnapshotScope
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)  # 周五上午连续竞价


def _quote(
    code: str = "600000",
    *,
    price: str = "10.50",
    change_pct: str = "0.01",
    volume: int = 1000,
    amount: str = "10500",
    as_of: datetime = NOW,
) -> Quote:
    return Quote(
        code=code,
        name="测试股",
        price=Decimal(price),
        change_pct=Decimal(change_pct),
        prev_close=Decimal("10.40"),
        limit_up=Decimal("11.44"),
        limit_down=Decimal("9.36"),
        volume=volume,
        amount=Decimal(amount),
        as_of=as_of,
        ingested_at=as_of,
    )


def _depth(code: str = "600000", *, ts: datetime = NOW) -> Depth:
    return Depth(
        code=code,
        bids=(
            DepthLevel(price=Decimal("10.49"), qty=100),
            DepthLevel(price=Decimal("10.48"), qty=200),
        ),
        asks=(
            DepthLevel(price=Decimal("10.50"), qty=300),
            DepthLevel(price=Decimal("10.51"), qty=400),
        ),
        ts=ts,
        ingested_at=ts,
    )


class FakeQuotes:
    def __init__(self, quotes: dict[str, Quote] | None = None, *, fail: bool = False) -> None:
        self.quotes = quotes or {}
        self.fail = fail
        self.calls: list[list[str]] = []

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        self.calls.append(list(codes))
        if self.fail:
            raise DataUnavailable("行情源挂了")
        return {code: self.quotes[code] for code in codes if code in self.quotes}


class FakeDepths:
    def __init__(self, depths: dict[str, Depth] | None = None, *, fail: bool = False) -> None:
        self.depths = depths or {}
        self.fail = fail
        self.calls: list[list[str]] = []

    async def get_depths(self, codes: list[str]) -> dict[str, Depth]:
        self.calls.append(list(codes))
        if self.fail:
            raise DataUnavailable("盘口源挂了")
        return {code: self.depths[code] for code in codes if code in self.depths}


class FakeRepo:
    def __init__(self) -> None:
        self.ticks = []
        self.books = []

    async def save_ticks(self, rows) -> int:
        self.ticks.extend(rows)
        return len(rows)

    async def save_books(self, rows) -> int:
        self.books.extend(rows)
        return len(rows)


class FakeScope:
    def __init__(self, groups: list[SymbolGroup] | None = None, *, gaps=(), fail=False) -> None:
        self.result = ScopeResult(groups=tuple(groups or []), gaps=tuple(gaps))
        self.fail = fail

    async def list_groups(self) -> ScopeResult:
        if self.fail:
            raise RuntimeError("范围源挂了")
        return self.result


class _Calendar:
    def __init__(self, trading: bool) -> None:
        self.trading = trading

    def is_trading_day(self, _day) -> bool:
        return self.trading


class FakeCalendar:
    def __init__(self, trading: bool = True) -> None:
        self.trading = trading

    async def get_calendar(self) -> _Calendar:
        return _Calendar(self.trading)

    async def refresh(self) -> _Calendar:
        return _Calendar(self.trading)


def _use_case(
    scope: FakeScope,
    quotes: FakeQuotes,
    repo: FakeRepo,
    *,
    depths: FakeDepths | None = None,
    calendar: FakeCalendar | None = None,
    extra_codes=(),
    max_symbols: int = 200,
    book_max_symbols: int = 50,
) -> CollectQuoteSnapshot:
    return CollectQuoteSnapshot(
        quotes,
        repo,
        scope=scope,
        depths=depths,
        calendar=calendar,
        extra_codes=extra_codes,
        max_symbols=max_symbols,
        book_max_symbols=book_max_symbols,
    )


# ---------------------------------------------------------------- 范围计划


def test_plan_symbols_prioritizes_dedupes_and_truncates():
    scope = ScopeResult(
        groups=(
            SymbolGroup(SCOPE_ACTIVE, ("000001", "600000")),
            SymbolGroup(SCOPE_POSITION, ("600000", "300750")),
            SymbolGroup(SCOPE_WATCH, ("000002",)),
        )
    )

    plan = plan_symbols(scope, extra=("600519", "bad"), limit=4, book_limit=2)

    # 持仓 → 观察 → 配置 → 活跃；600000 在持仓已出现，活跃里的重复被丢掉
    assert plan.codes == ("600000", "300750", "000002", "600519")
    assert plan.book_codes == ("600000", "300750")
    assert plan.by_source == {SCOPE_POSITION: 2, SCOPE_WATCH: 1, "config": 1}
    assert plan.dropped == 1  # 000001 被上限挤出
    assert plan.invalid == ("bad",)


def test_plan_symbols_zero_limit_collects_nothing():
    scope = ScopeResult(groups=(SymbolGroup(SCOPE_POSITION, ("600000",)),))

    plan = plan_symbols(scope, limit=0, book_limit=0)

    assert plan.codes == ()
    assert plan.book_codes == ()
    assert plan.dropped == 1


# ---------------------------------------------------------------- 正常落库


def test_collect_writes_tick_fields_and_book_ts_from_source():
    quote = _quote(as_of=NOW - timedelta(seconds=2))
    depth = _depth(ts=NOW - timedelta(seconds=1))
    repo = FakeRepo()
    quotes = FakeQuotes({"600000": quote})
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        quotes,
        repo,
        depths=FakeDepths({"600000": depth}),
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran and result.codes == 1
    assert (result.ticks, result.books) == (1, 1)
    tick = repo.ticks[0]
    assert tick.code == "600000"
    assert tick.ts == quote.as_of  # ts 用行情事实时点，不用采集时刻
    assert tick.price == quote.price
    assert tick.change_pct == quote.change_pct
    assert tick.volume == quote.volume
    assert tick.amount == quote.amount
    assert repo.books[0].ts == depth.ts
    assert repo.books[0].bids[0] == DepthLevel(price=Decimal("10.49"), qty=100)


def test_collect_truncates_placeholder_zero_levels():
    depth = Depth(
        code="600000",
        bids=(DepthLevel(Decimal("10.49"), 100), DepthLevel(Decimal(0), 0), DepthLevel(Decimal("10.47"), 300)),
        asks=(DepthLevel(Decimal("10.50"), 200),),
        ts=NOW,
        ingested_at=NOW,
    )
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        FakeQuotes({"600000": _quote()}),
        repo,
        depths=FakeDepths({"600000": depth}),
        calendar=FakeCalendar(True),
    )

    asyncio.run(use_case.execute(now=NOW))

    assert repo.books[0].bids == (DepthLevel(Decimal("10.49"), 100),)
    values = _book_values(repo.books[0])
    assert values["bid2_price"] is None and values["bid2_vol"] is None
    assert values["ask1_price"] == Decimal("10.50")
    assert values["ask2_price"] is None


# ---------------------------------------------------------------- 时段 / 交易日


def test_collect_skips_outside_continuous_trading():
    repo = FakeRepo()
    quotes = FakeQuotes({"600000": _quote()})
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        quotes,
        repo,
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW.replace(hour=12)))

    assert result.ran is False
    assert result.skipped == "outside_continuous_trading"
    assert quotes.calls == []
    assert repo.ticks == []


def test_collect_skips_non_trading_day():
    repo = FakeRepo()
    quotes = FakeQuotes({"600000": _quote()})
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        quotes,
        repo,
        calendar=FakeCalendar(False),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "non_trading_day"
    assert quotes.calls == []


def test_force_collects_outside_session():
    noon = NOW.replace(hour=12)
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        FakeQuotes({"600000": _quote(as_of=noon)}),
        repo,
        calendar=FakeCalendar(False),
    )

    result = asyncio.run(use_case.execute(now=noon, force=True))

    assert result.ran is True
    assert len(repo.ticks) == 1


# ---------------------------------------------------------------- 缺数据降级


def test_missing_quote_records_gap_without_fabricated_row():
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000", "000001"))]),
        FakeQuotes({"600000": _quote()}),
        repo,
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ticks == 1
    assert "snapshot:quote_missing:000001" in result.gaps
    assert [row.code for row in repo.ticks] == ["600000"]


def test_stale_quote_is_skipped():
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        FakeQuotes({"600000": _quote(as_of=NOW - timedelta(minutes=10))}),
        repo,
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ticks == 0
    assert "snapshot:quote_stale:600000" in result.gaps
    assert repo.ticks == []


def test_missing_depth_source_degrades_to_ticks_only():
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        FakeQuotes({"600000": _quote()}),
        repo,
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ticks == 1 and result.books == 0
    assert "snapshot:depth_source_unavailable" in result.gaps


def test_depth_batch_failure_keeps_ticks():
    depth_port = FakeDepths(fail=True)
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, ("600000",))]),
        FakeQuotes({"600000": _quote()}),
        repo,
        depths=depth_port,
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ticks == 1 and result.books == 0
    assert "snapshot:depth_batch_failed:DataUnavailable" in result.gaps


def test_book_scope_is_capped_and_uses_prefix_order():
    repo = FakeRepo()
    codes = ("600000", "000001", "300750")
    depths = FakeDepths({code: _depth(code) for code in codes})
    use_case = _use_case(
        FakeScope([SymbolGroup(SCOPE_POSITION, codes)]),
        FakeQuotes({code: _quote(code) for code in codes}),
        repo,
        depths=depths,
        calendar=FakeCalendar(True),
        book_max_symbols=2,
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ticks == 3
    assert result.books == 2
    assert depths.calls == [["600000", "000001"]]


def test_scope_failure_is_recorded_and_cycle_continues():
    repo = FakeRepo()
    use_case = _use_case(
        FakeScope(fail=True),
        FakeQuotes({"600519": _quote("600519")}),
        repo,
        extra_codes=("600519",),
        calendar=FakeCalendar(True),
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ticks == 1
    assert "snapshot:scope_failed:RuntimeError" in result.gaps


def test_composite_scope_isolates_failing_source():
    async def _positions():
        return ["600000"]

    async def _watch():
        raise RuntimeError("agent 库挂了")

    scope = CompositeSnapshotScope([(SCOPE_POSITION, _positions), (SCOPE_WATCH, _watch)])

    result = asyncio.run(scope.list_groups())

    assert [group.codes for group in result.groups] == [("600000",)]
    assert result.gaps == ("snapshot:scope_failed:watch",)


# ---------------------------------------------------------------- 仓储幂等


class _FakeExecuteResult:
    rowcount = 1

    def scalar(self) -> bool:
        # 分区存在性探测：返回 True 让假会话走只读快路径、不实际执行 CREATE TABLE。
        return True


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.savepoints = 0

    def begin_nested(self):
        session = self

        class _Nested:
            async def __aenter__(self):
                session.savepoints += 1
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        return _Nested()

    async def execute(self, stmt, params=None):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _FakeExecuteResult()


def test_repository_is_append_only_via_on_conflict_do_nothing():
    session = _RecordingSession()
    repo = SqlQuoteSnapshotRepository(session)  # type: ignore[arg-type]

    created = asyncio.run(
        repo.save_ticks([TickRow("600000", NOW, Decimal("10.5"), None, None, None)])
    )
    assert created == 1
    # 写入前先检查该日分区存在（快路径只读），再 INSERT ... ON CONFLICT DO NOTHING
    assert "pg_inherits" in session.statements[0]
    assert "ON CONFLICT (code, ts) DO NOTHING" in session.statements[1]
    assert "INSERT INTO quote_tick" in session.statements[1]

    created = asyncio.run(repo.save_books([BookRow("600000", NOW, bids=(), asks=())]))
    assert created == 1
    assert "pg_inherits" in session.statements[2]
    assert "ON CONFLICT (code, ts) DO NOTHING" in session.statements[3]
    assert "INSERT INTO quote_book" in session.statements[3]
    assert session.savepoints == 2  # 每次写各自包在 SAVEPOINT 内


# ---------------------------------------------------------------- 腾讯批量五档


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.content = text.encode("gbk")

    def raise_for_status(self) -> None:
        return None


class _FakeHttpClient:
    def __init__(self, text: str) -> None:
        self.text = text
        self.urls: list[str] = []

    async def get(self, url, headers=None, timeout=None):
        self.urls.append(url)
        return _FakeResponse(self.text)


def _tencent_depth_line(symbol: str, code: str) -> str:
    parts = ["1", "浦发银行", code, "10.50", "10.40", "10.45", "1234", "", ""]
    for i in range(5):  # 买一→买五：价格、手数
        parts += [f"{Decimal('10.49') - Decimal(i) / 100}", str(100 - i)]
    for i in range(5):  # 卖一→卖五
        parts += [f"{Decimal('10.50') + Decimal(i) / 100}", str(200 - i)]
    parts += ["", "20261120100000", "", "1.28", "", "", ""]
    return f'v_{symbol}="{"~".join(parts)}";'


def test_get_depths_parses_batch_response_and_skips_bad_lines():
    from app.marketdata.infrastructure.tencent import TencentAdapter

    text = (
        _tencent_depth_line("sh600000", "600000")
        + _tencent_depth_line("sz000001", "000001")
        + "garbage;"
    )
    client = _FakeHttpClient(text)
    adapter = TencentAdapter(client)  # type: ignore[arg-type]

    depths = asyncio.run(adapter.get_depths(["600000", "000001", "600000"]))

    assert set(depths) == {"600000", "000001"}
    assert len(client.urls) == 1  # 去重后单请求
    depth = depths["600000"]
    assert depth.asks[0] == DepthLevel(price=Decimal("10.50"), qty=20000)  # 手 → 股
    assert depth.bids[0] == DepthLevel(price=Decimal("10.49"), qty=10000)
    assert depth.ts == datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)
