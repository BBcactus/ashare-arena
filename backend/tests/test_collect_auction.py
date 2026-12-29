"""集合竞价每日采集单测（不连库不联网）。

覆盖：09:25 窗口判定、非交易日跳过、force 绕过窗口、窗口关后「末次失败」
置 failure + 落 gap（09:31 后无当天数据）、去重 / 非法价格过滤、
单源失败降级 gap、涨跌幅百分数转比例、涨停价复用交易规则、仓储
`ON CONFLICT (code, trade_date) DO UPDATE` 幂等 SQL。
连库语义由仓储编译 SQL + 迁移冒烟覆盖。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.dialects import postgresql

from app.marketdata.application.collect_auction import CollectAuction
from app.marketdata.domain.models import AuctionTick
from app.marketdata.infrastructure.auction_source import parse_auction_row
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 9, 26, 0, tzinfo=CN_TZ)  # 周五竞价窗口内
TRADE_DATE = NOW.date()


def _tick(code: str = "600000", *, price: str = "11.00") -> AuctionTick:
    return AuctionTick(
        code=code,
        auction_price=Decimal(price),
        prev_close=Decimal("10.00"),
        change_pct=Decimal("0.10"),
        auction_volume=100000,  # 股：与 amount/price = 1,100,000/11 一致（item 181 单位守卫）
        auction_amount=Decimal(1100000),
        limit_up=Decimal("11.00"),
        is_limit=True,
    )


class FakeSource:
    def __init__(self, rows: list[AuctionTick] | None = None, *, fail: bool = False) -> None:
        self.rows = rows if rows is not None else [_tick()]
        self.fail = fail
        self.calls = 0

    async def fetch_auction(self) -> list[AuctionTick]:
        self.calls += 1
        if self.fail:
            raise DataUnavailable("东财挂了")
        return self.rows


class FakeRepo:
    def __init__(self, *, stored: bool = False) -> None:
        self.rows: list[AuctionTick] = []
        self.trade_date = None
        self.captured_at = None
        self.ingested_at = None
        self.stored = stored

    async def upsert_auction(
        self, rows, *, trade_date, captured_at, ingested_at, source=None
    ) -> int:
        self.rows.extend(rows)
        self.trade_date = trade_date
        self.captured_at = captured_at
        self.ingested_at = ingested_at
        return len(rows)

    async def has_auction(self, *, trade_date: date) -> bool:
        return self.stored


class FakeGapRecorder:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> bool:
        self.records.append(kwargs)
        return True

    async def resolve(self, **kwargs: Any) -> int:
        return 0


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


class FakeListing:
    """上市位置查询：返回空映射，`_apply_listing_limits` 用默认位置重算涨跌停。"""

    async def positions(self, codes, trade_date):
        return {}


# ---------------------------------------------------------------- 解析


def test_parse_auction_row_converts_percent_and_limit():
    item = {
        "f12": "600000",
        "f14": "浦发银行",
        "f18": "10.00",
        "f2": "11.00",
        "f3": "10.00",  # 百分数
        "f5": "1200",
        "f6": "1320000",
    }

    tick = parse_auction_row(item)

    assert tick is not None
    assert tick.code == "600000"
    assert tick.auction_price == Decimal("11.00")
    assert tick.prev_close == Decimal("10.00")
    assert tick.change_pct == Decimal("0.1000")  # /100 转比例
    assert tick.auction_volume == 120000  # f5 是手，库里存股（×100，item 181）
    assert tick.auction_amount == Decimal(1320000)
    assert tick.limit_up == Decimal("11.00")  # 主板 10%
    assert tick.is_limit is True


def test_parse_auction_row_skips_invalid_code_and_price():
    assert parse_auction_row({"f12": "60000", "f2": "10"}) is None  # 非 6 位
    assert parse_auction_row({"f12": "600000", "f2": "-"}) is None  # 无价格
    assert parse_auction_row({"f12": "600000", "f2": "0"}) is None  # 价格 0


# ---------------------------------------------------------------- 窗口 / 交易日


def test_auction_window_closed_without_data_is_visible_failure():
    """窗口关后没有当天数据 = 末次失败：不抓数、不打 ok，交 failure + gap。"""
    source = FakeSource()
    repo = FakeRepo(stored=False)
    recorder = FakeGapRecorder()
    use_case = CollectAuction(
        source, repo, calendar=FakeCalendar(True), gap_recorder=recorder
    )

    result = asyncio.run(use_case.execute(now=NOW.replace(hour=12)))

    assert result.ran is False
    assert result.skipped == "window_missed"
    assert result.failure is not None and "不能回填" in result.failure
    assert source.calls == 0  # 09:30 后重抓是连续竞价价，绝不能补
    assert repo.rows == []
    assert len(recorder.records) == 1
    gap = recorder.records[0]
    assert gap["trade_date"] == TRADE_DATE
    assert gap["data_point"] == "auction"
    assert gap["error_type"] == "all_sources_failed"
    assert gap["detail"]["reason"] == "auction_window_missed"


def test_auction_window_closed_with_data_skips_without_failure():
    source = FakeSource()
    repo = FakeRepo(stored=True)
    recorder = FakeGapRecorder()
    use_case = CollectAuction(
        source, repo, calendar=FakeCalendar(True), gap_recorder=recorder
    )

    result = asyncio.run(use_case.execute(now=NOW.replace(hour=12)))

    assert result.ran is False
    assert result.skipped == "outside_auction_window"
    assert result.failure is None
    assert recorder.records == []


def test_auction_before_window_skips_without_failure():
    """09:25 之前没有数据是正常的，不能记缺口。"""
    source = FakeSource()
    recorder = FakeGapRecorder()
    use_case = CollectAuction(
        source, FakeRepo(), calendar=FakeCalendar(True), gap_recorder=recorder
    )

    result = asyncio.run(use_case.execute(now=NOW.replace(hour=8)))

    assert result.skipped == "outside_auction_window"
    assert result.failure is None
    assert recorder.records == []


def test_auction_window_closed_on_non_trading_day_is_not_failure():
    recorder = FakeGapRecorder()
    use_case = CollectAuction(
        FakeSource(),
        FakeRepo(stored=False),
        calendar=FakeCalendar(False),
        gap_recorder=recorder,
    )

    result = asyncio.run(use_case.execute(now=NOW.replace(hour=12)))

    assert result.skipped == "non_trading_day"
    assert result.failure is None
    assert recorder.records == []


def test_auction_missing_source_is_terminal_failure():
    recorder = FakeGapRecorder()
    result = asyncio.run(
        CollectAuction(
            None, FakeRepo(), calendar=FakeCalendar(True), gap_recorder=recorder
        ).execute(now=NOW)
    )

    assert result.ran is False
    assert result.skipped == "source_unavailable"
    assert result.failure is not None
    assert recorder.records[0]["detail"]["reason"] == "source_unavailable"


def test_auction_skips_non_trading_day():
    source = FakeSource()
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(False))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "non_trading_day"
    assert source.calls == 0


def test_auction_collects_in_window_on_trading_day():
    source = FakeSource([_tick("600000"), _tick("000001")])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True
    assert result.trade_date == TRADE_DATE
    assert result.fetched == 2
    assert result.written == 2
    assert repo.trade_date == TRADE_DATE
    assert repo.captured_at == NOW  # 记录采集时刻，不糊弄
    assert [row.code for row in repo.rows] == ["600000", "000001"]


def test_auction_force_bypasses_window():
    source = FakeSource([_tick()])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(False))

    result = asyncio.run(use_case.execute(now=NOW.replace(hour=12), force=True))

    assert result.ran is True
    assert len(repo.rows) == 1


# ---------------------------------------------------------------- 去重 / 降级


def test_auction_dedupes_codes_and_drops_invalid_price():
    source = FakeSource([_tick("600000"), _tick("600000"), _tick("000001", price="0")])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.written == 1
    assert [row.code for row in repo.rows] == ["600000"]
    # 被丢掉的行不能静默：全批无效时要能从结果里看出原因。
    assert "auction:invalid_rows:1" in result.gaps


def test_auction_all_invalid_rows_evidence_keeps_real_fetched_count():
    """全非法时 `skipped` 结果的 `fetched` 是真实抓回条数，不是 0。

    `invalid_rows` 属可重试态；调度器/审计需要区分「上游没给行」（fetched=0）
    与「给了 2 行但全脏」（fetched=2），否则抓回脏行的现场信息丢失。
    """
    source = FakeSource([_tick("600000", price="0"), _tick("000001", price="-1")])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.skipped == "invalid_rows"
    assert result.fetched == 2
    assert result.gaps == ("auction:invalid_rows:2",)


def test_auction_all_invalid_rows_reports_gap_instead_of_silent_zero():
    """全批价格非法：返回 `invalid_rows` + gap，不再静默 `written=0`。"""
    source = FakeSource([_tick("600000", price="0"), _tick("000001", price="-1")])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "invalid_rows"
    assert result.written == 0
    assert "auction:invalid_rows:2" in result.gaps
    assert repo.rows == []


def test_auction_dirty_row_does_not_shadow_later_valid_row_of_same_code():
    """同一 code 先脏行后合法行：合法行必须落库（去重只能发生在校验之后）。"""
    source = FakeSource([_tick("600000", price="0"), _tick("600000", price="11.50")])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.written == 1
    assert [row.code for row in repo.rows] == ["600000"]
    assert repo.rows[0].auction_price == Decimal("11.50")
    assert "auction:invalid_rows:1" in result.gaps


def test_auction_partial_invalid_rows_writes_valid_rows_and_reports_gap():
    """部分行非法：合法行照常落库，非法行计入 gap（不静默丢弃）。"""
    source = FakeSource([_tick("600000"), _tick("000001", price="0")])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True
    assert result.written == 1
    assert [row.code for row in repo.rows] == ["600000"]
    assert "auction:invalid_rows:1" in result.gaps


def test_auction_dedupe_uses_normalized_code():
    """用例层与仓储层按归一 code 去重：混合格式只留一条，不同股票不误并。"""
    source = FakeSource(
        [_tick("600000"), _tick("sh600000", price="11.50"), _tick("000001")]
    )
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.written == 2
    assert [row.code for row in repo.rows] == ["600000", "000001"]
    assert repo.rows[0].auction_price == Decimal("11.00")  # 保留第一条


def test_apply_listing_limits_skips_invalid_code_directly():
    """直接单测 helper：入口校验拦不住时，非法 code 仍只跳过该行、不让整批失败。

    适配器路径当前已过滤脏 code（经 `execute` 的用例测试走不到这个分支），
    所以这里不经适配器，直接给 `_apply_listing_limits` 喂混合输入。
    """
    rows = [_tick("600000"), _tick("XX"), _tick("000001")]
    use_case = CollectAuction(None, FakeRepo(), calendar=FakeCalendar(True), listing=FakeListing())

    kept, skipped = asyncio.run(use_case._apply_listing_limits(rows, TRADE_DATE))

    assert [row.code for row in kept] == ["600000", "000001"]
    assert skipped == 1


def test_auction_invalid_code_in_listing_limits_does_not_abort_batch():
    """`_apply_listing_limits` 遇到非法 code 只跳过该行，不让整批落库失败。"""
    source = FakeSource([_tick("600000"), _tick("XX"), _tick("000001")])
    repo = FakeRepo()
    use_case = CollectAuction(
        source, repo, calendar=FakeCalendar(True), listing=FakeListing()
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True
    assert result.written == 2
    assert [row.code for row in repo.rows] == ["600000", "000001"]
    assert "auction:invalid_rows:1" in result.gaps


def test_auction_all_invalid_codes_reports_invalid_rows():
    """全批都是非法 code：同样走 `invalid_rows`，不返回无信息的 empty。"""
    source = FakeSource([_tick("XX"), _tick("YY")])
    repo = FakeRepo()
    use_case = CollectAuction(
        source, repo, calendar=FakeCalendar(True), listing=FakeListing()
    )

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "invalid_rows"
    assert "auction:invalid_rows:2" in result.gaps
    assert repo.rows == []


def test_auction_records_gap_on_source_failure():
    source = FakeSource(fail=True)
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=FakeCalendar(True))

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "fetch_failed"
    assert "auction:fetch_failed:DataUnavailable" in result.gaps
    assert repo.rows == []


def test_auction_skips_without_source():
    result = asyncio.run(CollectAuction(None, FakeRepo()).execute(now=NOW, force=True))

    assert result.ran is False
    assert result.skipped == "source_unavailable"


def test_auction_calendar_failure_falls_back_to_trading():
    class _BrokenCalendar:
        async def get_calendar(self):
            raise RuntimeError("日历库挂了")

    source = FakeSource([_tick()])
    repo = FakeRepo()
    use_case = CollectAuction(source, repo, calendar=_BrokenCalendar())

    result = asyncio.run(use_case.execute(now=NOW))

    assert result.ran is True  # 与调度器同口径：日历不可用按交易日处理
    assert "auction:calendar_unavailable" in result.gaps


# ---------------------------------------------------------------- 仓储幂等


class _FakeExecuteResult:
    rowcount = 1


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, stmt):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _FakeExecuteResult()


def test_repository_upsert_auction_conflicts_on_code_and_trade_date():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.upsert_auction(
            [_tick()], trade_date=TRADE_DATE, captured_at=NOW, ingested_at=NOW
        )
    )

    assert written == 1
    statement = session.statements[0]
    assert "ON CONFLICT (code, trade_date) DO UPDATE" in statement
    assert "auction_price" in statement


def test_repository_upsert_auction_empty_is_noop():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    assert (
        asyncio.run(
            repo.upsert_auction(
                [], trade_date=TRADE_DATE, captured_at=NOW, ingested_at=NOW
            )
        )
        == 0
    )
    assert session.statements == []
