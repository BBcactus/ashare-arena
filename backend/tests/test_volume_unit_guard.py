"""成交量单位守卫单测（不连库不联网，item 181）。

覆盖：
- 判据：正常行 `volume ≈ amount/close` 不报；按「手」入库（差 100 倍）报；缺 amount /
  量价非正时**不参与判断**（缺数据不当成可疑）；
- 用例：逐只回补里单位可疑的 bar 不写、进 `volume_unit_suspect` gap；
- 竞价用例：可疑的量置 NULL（价格/金额照留），报 gap；
- 仓储：日线写入的最后一道关，可疑行直接丢，全可疑时一条 SQL 都不发；
- 回补脚本：`plan_fix` 只挑整百倍的行，非整百倍交人工。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.dialects import postgresql

from app.marketdata.application.collect_auction import CollectAuction
from app.marketdata.application.collect_daily_kline import CollectDailyKline
from app.marketdata.domain.models import AuctionTick, DailyBar, DailySnapshot
from app.marketdata.domain.volume_unit import (
    VOLUME_UNIT_RATIO_MAX,
    VOLUME_UNIT_RATIO_MIN,
    is_volume_unit_suspect,
    volume_to_amount_ratio,
    volume_unit_gap,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.time import CN_TZ
from scripts.fix_volume_unit import HUNDRED_FACTOR, SuspectRow, plan_fix

DAY = date(2026, 11, 23)
AFTER_CLOSE = datetime(2026, 11, 23, 15, 30, tzinfo=CN_TZ)


def _bar(code: str, *, volume: int, amount: str | None = "100000", close: str = "10.00") -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=DAY,
        open=Decimal("9.90"),
        high=Decimal("10.20"),
        low=Decimal("9.80"),
        close=Decimal(close),
        volume=volume,
        amount=Decimal(amount) if amount is not None else None,
        change_pct=Decimal("0.0123"),
        as_of=AFTER_CLOSE,
        ingested_at=AFTER_CLOSE,
    )


# ---------------------------------------------------------------- 判据


def test_normal_row_ratio_is_one_and_not_suspect():
    ratio = volume_to_amount_ratio(10000, Decimal("10.00"), Decimal(100000))
    assert ratio == Decimal(1)
    assert is_volume_unit_suspect(10000, Decimal("10.00"), Decimal(100000)) is False


def test_hands_instead_of_shares_is_suspect():
    # 2026-11-20 的真实形状：量按手，成交额是元 → 比值 ≈ 0.01
    assert is_volume_unit_suspect(100, Decimal("10.00"), Decimal(100000)) is True


def test_borderline_ratios():
    # 刚好卡在门槛内侧不算可疑（免得误伤北交所/股转系统的极端行）
    assert is_volume_unit_suspect(int(10000 * 0.02), Decimal("10.00"), Decimal(100000)) is False
    assert is_volume_unit_suspect(int(10000 * 0.019), Decimal("10.00"), Decimal(100000)) is True
    assert is_volume_unit_suspect(10000 * 10, Decimal("10.00"), Decimal(100000)) is False
    assert is_volume_unit_suspect(10000 * 21, Decimal("10.00"), Decimal(100000)) is True


def test_missing_parts_are_not_judged():
    # 缺成交额 / 价格为 0 / 量为 0：判不了单位，就当正常放过（缺数据走 gap，不当 0）
    assert volume_to_amount_ratio(10000, Decimal("10.00"), None) is None
    assert is_volume_unit_suspect(10000, Decimal("10.00"), None) is False
    assert is_volume_unit_suspect(0, Decimal("10.00"), Decimal(100000)) is False
    assert is_volume_unit_suspect(10000, Decimal(0), Decimal(100000)) is False
    assert is_volume_unit_suspect(10000, Decimal("10.00"), Decimal(0)) is False


def test_gap_text_names_count_and_action():
    text = volume_unit_gap(3, "600000 2026-11-20", 100)
    assert text.startswith("volume_unit_suspect:3/100 根")
    assert "已拒绝写入" in text
    assert "量已置空" in volume_unit_gap(3, "600000", action="量已置空")


# ---------------------------------------------------------------- 日线用例


class _FakeRepo:
    def __init__(self, universe: list[str], latest: dict[str, date]) -> None:
        self.universe = universe
        self.latest = dict(latest)
        self.upserts: list[list[DailyBar]] = []
        self.commits = 0

    @asynccontextmanager
    async def scope(self):
        yield self

    async def commit(self) -> None:
        self.commits += 1

    async def active_security_codes(self) -> list[str]:
        return list(self.universe)

    async def kline_latest_dates(self, codes):
        return {code: self.latest[code] for code in codes if code in self.latest}

    async def kline_presence_on(self, _trade_date):
        return {}

    async def upsert_kline_daily(self, bars, *, ingested_at, repair_zero=False, source=None) -> int:
        rows = list(bars)
        self.upserts.append(rows)
        for bar in rows:
            self.latest[bar.code] = bar.trade_date
        return len(rows)


class _FakeSource:
    def __init__(self, bars: dict[str, list[DailyBar]]) -> None:
        self.bars = bars

    async def get_daily_kline(self, code: str, _beg: date, _end: date):
        return self.bars.get(code, [])


class _Calendar:
    def __init__(self, trading: bool = True) -> None:
        self.trading = trading

    def is_trading_day(self, _day, *, today=None) -> bool:
        return self.trading


class _FakeCalendar:
    async def get_calendar(self) -> _Calendar:
        return _Calendar()


BEG = date(2026, 11, 20)


def _collect(repo, source, *, end: date = DAY):
    use_case = CollectDailyKline(source, repo.scope, throttle=0)
    return asyncio.run(use_case.execute(beg=BEG, end=end, now=AFTER_CLOSE))


def test_per_code_bar_with_hands_volume_is_rejected_and_reported():
    repo = _FakeRepo(["600000", "000001"], latest={"600000": BEG, "000001": BEG})
    source = _FakeSource(
        {
            "600000": [_bar("600000", volume=10000)],
            "000001": [_bar("000001", volume=100)],  # 按手入库
        }
    )

    result = _collect(repo, source)

    written = [bar.code for batch in repo.upserts for bar in batch]
    assert written == ["600000"]
    assert result.inserted == 1
    assert any("volume_unit_suspect:1/2 根" in gap for gap in result.gaps)


def test_snapshot_bar_with_hands_volume_is_rejected_and_reported():
    repo = _FakeRepo(["600000", "000001"], latest={})
    source = _FakeSource({})

    class _Snapshot:
        async def get_daily_snapshot(self, trade_date: date) -> DailySnapshot:
            return DailySnapshot(
                trade_date=trade_date,
                bars=(_bar("600000", volume=10000), _bar("000001", volume=100)),
                pages=1,
                failed_pages=(),
                truncated=False,
                as_of=AFTER_CLOSE,
            )

    use_case = CollectDailyKline(
        source,
        repo.scope,
        throttle=0,
        snapshot=_Snapshot(),  # type: ignore[arg-type]
        calendar=_FakeCalendar(),  # type: ignore[arg-type]
    )
    result = asyncio.run(use_case.execute(beg=BEG, end=DAY, now=AFTER_CLOSE))

    written = [bar.code for batch in repo.upserts for bar in batch]
    assert written == ["600000"]
    assert any("volume_unit_suspect:1/2 根" in gap for gap in result.gaps)


# ---------------------------------------------------------------- 竞价用例


class _AuctionRepo:
    def __init__(self) -> None:
        self.rows: list[AuctionTick] = []

    async def upsert_auction(self, rows, *, trade_date, captured_at, ingested_at, source=None) -> int:
        self.rows.extend(rows)
        return len(rows)


class _AuctionSource:
    def __init__(self, rows: list[AuctionTick]) -> None:
        self.rows = rows

    async def fetch_auction(self) -> list[AuctionTick]:
        return self.rows


def _tick(code: str, volume: int, *, price: str = "11.00", amount: str = "1100000") -> AuctionTick:
    return AuctionTick(
        code=code,
        auction_price=Decimal(price),
        prev_close=Decimal("10.00"),
        auction_volume=volume,
        auction_amount=Decimal(amount),
    )


def test_auction_keeps_row_but_nulls_hands_volume():
    now = datetime(2026, 11, 23, 9, 26, tzinfo=CN_TZ)
    repo = _AuctionRepo()
    source = _AuctionSource([_tick("600000", 100000), _tick("000001", 1000)])  # 后者是手

    result = asyncio.run(CollectAuction(source, repo).execute(now=now, force=True))

    by_code = {row.code: row for row in repo.rows}
    assert by_code["600000"].auction_volume == 100000
    assert by_code["000001"].auction_volume is None  # 量置空，价格金额照留
    assert by_code["000001"].auction_price == Decimal("11.00")
    assert result.written == 2
    assert any("量已置空" in gap for gap in result.gaps)


# ---------------------------------------------------------------- 仓储守卫


class _FakeExecuteResult:
    rowcount = 1


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, stmt):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _FakeExecuteResult()


def test_repository_drops_suspect_bars_before_upsert():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.upsert_kline_daily(
            [_bar("600000", volume=10000), _bar("000001", volume=100)],
            ingested_at=AFTER_CLOSE,
        )
    )

    assert written == 1
    assert len(session.statements) == 1
    assert "000001" not in session.statements[0]


def test_repository_skips_everything_when_all_bars_are_suspect():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.upsert_kline_daily([_bar("600000", volume=100)], ingested_at=AFTER_CLOSE)
    )

    assert written == 0
    assert session.statements == []


# ---------------------------------------------------------------- 回补脚本


def _seed(code: str, volume: int, *, close: str = "10.00", amount: str = "100000") -> SuspectRow:
    return SuspectRow(
        code=code,
        trade_date=DAY,
        volume=volume,
        price=Decimal(close),
        amount=Decimal(amount),
    )


def test_plan_fix_only_picks_whole_hundred_errors():
    fixable, manual = plan_fix(
        [
            _seed("600000", 10000),  # 正常行
            _seed("000001", 100),  # 整百倍：手→股
            _seed("000002", 1),  # ratio ≈ 0.0001：不是漏乘 100，交人工
        ]
    )

    assert [row.code for row in fixable] == ["000001"]
    assert [row.code for row in manual] == ["000002"]


def test_planned_fix_restores_ratio_and_is_idempotent():
    row = _seed("000001", 100)
    fixed = SuspectRow(
        code=row.code,
        trade_date=row.trade_date,
        volume=row.volume * HUNDRED_FACTOR,
        price=row.price,
        amount=row.amount,
    )

    fixable, manual = plan_fix([fixed])

    assert fixable == [] and manual == []  # 修完再跑不会重复改
    assert volume_to_amount_ratio(fixed.volume, fixed.price, fixed.amount) == Decimal(1)
    assert VOLUME_UNIT_RATIO_MIN < Decimal(1) < VOLUME_UNIT_RATIO_MAX


def test_threshold_binds_unconstrained_numeric():
    """阈值不能继承 `amount` 的 `Numeric(18,2)`：`0.005` 会被服务端舍成 `0.01`。

    2026-11-24 首次 `--apply` 只改了 763/5701 行，根因就是绑定成了
    `$n::NUMERIC(18, 2)`——整百倍下界 0.005 变 0.01，ratio≈0.010 的行全被漏掉。
    """
    from sqlalchemy.dialects.postgresql import asyncpg

    from scripts.fix_volume_unit import KLINE, _whole_hundred_condition

    sql = str(_whole_hundred_condition(KLINE).compile(dialect=asyncpg.dialect()))
    assert "::NUMERIC" in sql
    assert "::NUMERIC(18, 2)" not in sql
