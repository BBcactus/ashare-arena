"""多行 upsert 的冲突键去重（P3）。

`INSERT ... VALUES (...), (...) ON CONFLICT DO UPDATE` 里出现两个相同冲突键时，
Postgres 直接报 `CardinalityViolationError: ON CONFLICT DO UPDATE command cannot
affect row a second time`，整批一行都写不进去。`_dedupe_by` 此前只覆盖 sector 系；
这里把其余「带 ON CONFLICT 的多行写」与 `replace_lhb`（先删后插、同键重复会撞
唯一约束）也钉住：同 chunk 与跨 chunk 的重复都必须先归一，保留第一条。

假 session 只记录 SQL 参数，不模拟数据库约束；真库行为由 `ON CONFLICT` 语义保证。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from app.marketdata.domain.models import (
    AuctionTick,
    DailyBar,
    Kline,
    LhbDetail,
    LhbOrgRow,
    LhbSeat,
    LhbSeatStatsRow,
    LhbStockStatRow,
    MinuteBar,
    PoolFlowRow,
    SealRow,
    StockFlowRow,
    StockThemeRow,
    ThemeDailyRow,
    ZtReason,
)
from app.marketdata.infrastructure import sync_repository
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
NOW = datetime(2026, 12, 1, 16, 0, tzinfo=CN_TZ)


class _Result:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount


def _rows_from_params(params: dict) -> list[dict]:
    """把 SQLAlchemy 多行 INSERT 的 `col_mN` 参数还原成行列表。"""
    rows: dict[int, dict] = {}
    for key, value in params.items():
        column, sep, index = key.rpartition("_m")
        if not sep or not index.isdigit():
            continue
        rows.setdefault(int(index), {})[column] = value
    return [rows[i] for i in sorted(rows)]


class _RecordingSession:
    """只记录 INSERT 参数与语句文本；DELETE 记录表名与按标量绑定的日期。"""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict]]] = []
        self.insert_sql: list[tuple[str, str]] = []
        self.deletes: list[tuple[str, list[date]]] = []
        self._transaction: object | None = None

    def get_transaction(self):
        return self._transaction

    async def commit(self) -> None:
        self._transaction = None

    async def get(self, model, key):
        return None

    async def execute(self, stmt):
        if self._transaction is None:
            self._transaction = object()
        compiled = stmt.compile(dialect=postgresql.dialect())
        if stmt.is_delete:
            # 按值类型挑标量日期，不依赖 SQLAlchemy 生成的参数名（`trade_date_1` 会随
            # 语句形状变）；按 (trade_date, trade_id) 主键删时绑的是 tuple 列表，
            # 不产生标量日期——整日 DELETE 与精确 DELETE 因此可以区分。
            self.deletes.append(
                (
                    stmt.table.name,
                    [value for value in compiled.params.values() if type(value) is date],
                )
            )
            return _Result()
        rows = _rows_from_params(compiled.params)
        self.inserts.append((stmt.table.name, rows))
        self.insert_sql.append((stmt.table.name, str(compiled)))
        return _Result(len(rows))

    def rows_for(self, table: str) -> list[dict]:
        return [row for name, rows in self.inserts if name == table for row in rows]


class _SwappingTransactionSession(_RecordingSession):
    """在第 N 条目标表 INSERT 之后把事务身份换掉，模拟兄弟协程回滚 + autobegin 新事务。

    用来验证 LHB 分块写的事务身份断言：事务被换掉后，下一块在写之前就该抛错，
    不再往新事务里插半批（`test_sector_members_db.py` 用真 session 测同一件事，
    这里用假 session 覆盖 `get_transaction()` 身份比较，不依赖数据库）。
    """

    def __init__(self, table: str, swap_after: int) -> None:
        super().__init__()
        self.swap_table = table
        self.swap_after = swap_after
        self.hits = 0

    async def execute(self, stmt):
        result = await super().execute(stmt)
        if not stmt.is_delete and stmt.table.name == self.swap_table:
            self.hits += 1
            if self.hits == self.swap_after:
                self._transaction = object()  # 事务身份被换掉
        return result


class _SwappingDeleteSession(_RecordingSession):
    """在第 N 条 DELETE 之后换事务身份（模拟兄弟协程回滚 + autobegin）。

    用来验证 `replace_lhb` **精确删除段**的事务身份断言：换掉事务后，下一句 DELETE
    之前就该抛错，不再把剩余删除与整批 INSERT 写进新事务。
    """

    def __init__(self, swap_after_deletes: int) -> None:
        super().__init__()
        self.swap_after_deletes = swap_after_deletes
        self.delete_hits = 0

    async def execute(self, stmt):
        result = await super().execute(stmt)
        if stmt.is_delete:
            self.delete_hits += 1
            if self.delete_hits == self.swap_after_deletes:
                self._transaction = object()  # 事务身份被换掉
        return result


def _chunks_of(monkeypatch, size: int) -> None:
    monkeypatch.setattr(
        sync_repository,
        "_chunks",
        lambda rows, size=size: (rows[i : i + size] for i in range(0, len(rows), size)),
    )


def _kline(day: date, close: str = "10", code: str = "sh000001") -> Kline:
    return Kline(
        code=code,
        trade_date=day,
        open=Decimal(9),
        high=Decimal(11),
        low=Decimal(8),
        close=Decimal(close),
        volume=100,
        amount=Decimal(1000),
        as_of=NOW,
        ingested_at=NOW,
    )


def _lhb(
    trade_id: str, *, code: str = "600000", seats_buy=(), day: date = DAY
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name="测试",
        trade_date=day,
        close_price=Decimal(10),
        change_pct=Decimal("0.1"),
        turnover_rate=Decimal("0.02"),
        accum_amount=Decimal(1000000),
        net_buy=Decimal(0),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="测试原因",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
        seats_buy=tuple(seats_buy),
    )


# ---------------------------------------------------------------- index_kline


def test_upsert_index_kline_dedupes_same_chunk(monkeypatch) -> None:
    _chunks_of(monkeypatch, 10)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    bars = [
        _kline(DAY, close="10"),
        _kline(DAY, close="99"),  # 同键后到，应丢弃
        _kline(DAY2, close="11"),
    ]

    written = asyncio.run(repo.upsert_index_kline("sh000001", bars, ingested_at=NOW))

    assert written == 2
    rows = session.rows_for("index_kline")
    assert [row["trade_date"] for row in rows] == [DAY, DAY2]
    # 保留第一条：重复日期后到的 close=99 不得覆盖已按第一条算出的值。
    assert rows[0]["close"] == Decimal(10)
    assert rows[1]["close"] == Decimal(11)


def test_upsert_index_kline_dedupes_across_chunks(monkeypatch) -> None:
    """去重必须在 `_chunks` 之前：重复键被分到两个 chunk 也不能各写一次。"""
    _chunks_of(monkeypatch, 2)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    bars = [
        _kline(DAY, close="10"),
        _kline(DAY2, close="11"),
        _kline(DAY, close="99"),  # 与第一条同键，旧代码会落到第二个 chunk
    ]

    written = asyncio.run(repo.upsert_index_kline("sh000001", bars, ingested_at=NOW))

    assert written == 2
    rows = session.rows_for("index_kline")
    assert [row["trade_date"] for row in rows] == [DAY, DAY2]
    assert rows[0]["close"] == Decimal(10)


# ---------------------------------------------------------------- replace_lhb


def test_replace_lhb_dedupes_duplicate_trade_id() -> None:
    """同一 TRADE_ID 出现两次会让先删后插的多行 INSERT 撞唯一约束。

    LHB 的主键是 `(trade_date, trade_id)`（同一股票不同上榜原因各一条），
    因此只能按 `(trade_date, trade_id)` 去重，不能按 code；同一交易日内的重复
    TRADE_ID 保留第一条。
    """
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    seat = LhbSeat(
        name="某营业部",
        side="buy",
        buy=Decimal(100),
        sell=Decimal(0),
        net=Decimal(100),
    )
    details = [
        _lhb("T1", seats_buy=[seat]),
        _lhb("T1", code="000001", seats_buy=[seat]),  # 同 trade_id，重复
        _lhb("T2", code="000001", seats_buy=[seat]),
    ]

    records, seats = asyncio.run(
        repo.replace_lhb(DAY, details, ingested_at=NOW)
    )

    assert (records, seats) == (2, 2)
    assert [row["trade_id"] for row in session.rows_for("lhb_record")] == ["T1", "T2"]
    assert [row["trade_id"] for row in session.rows_for("lhb_seat")] == ["T1", "T2"]


def test_replace_lhb_chunks_large_record_and_seat_batches(monkeypatch) -> None:
    """>1000 行明细与座位必须分块写：与 sector/margin 一致，避免单条语句参数超限。

    本用例把 `_chunks` 打到 100（生产默认 `_CHUNK=1000`），既快又能把「分块数量 /
    每块上限 / 最后一块余数」钉死——records 和 seats 都不能退化成单条全量语句。
    """
    _chunks_of(monkeypatch, 100)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    seat = LhbSeat(name="某营业部", side="buy", buy=Decimal(1), sell=Decimal(0), net=Decimal(1))
    details = [
        _lhb(f"T{i}", seats_buy=[seat] * 11, code=f"{i % 10:06d}")
        for i in range(1050)
    ]

    records, seats = asyncio.run(repo.replace_lhb(DAY, details, ingested_at=NOW))

    chunk_size = 100
    assert records == 1050
    assert seats == 11 * 1050
    record_inserts = [rows for table, rows in session.inserts if table == "lhb_record"]
    seat_inserts = [rows for table, rows in session.inserts if table == "lhb_seat"]
    # records：1050 行 → 10 满块 + 1 余 50。
    assert len(record_inserts) == 11
    assert [len(chunk) for chunk in record_inserts] == [chunk_size] * 10 + [50]
    # seats：11550 行必须拆块（不只是「总数对」），否则分块边界没被验证。
    assert sum(len(chunk) for chunk in seat_inserts) == 11 * 1050
    assert len(seat_inserts) == 116  # 11550 // 100 = 115 余 50
    assert [len(chunk) for chunk in seat_inserts] == [chunk_size] * 115 + [50]
    assert all(len(chunk) <= chunk_size for chunk in seat_inserts)


def test_replace_lhb_stops_writing_next_chunk_after_transaction_swapped(monkeypatch) -> None:
    """LHB records 分块写：事务在 chunk 之间被换掉时，下一块写之前就抛错（P3-2）。

    与 `replace_sector_members` 同款事务身份断言。注入点：第 1 块 lhb_record 写完后
    把 session 的事务换成另一个对象（等价兄弟协程 rollback + autobegin）。若没有断言，
    第 2 块会继续写进新事务留下「半批已落新事务」的脏状态；有断言则止损，且座位阶段根本不开始。
    """
    _chunks_of(monkeypatch, 2)
    session = _SwappingTransactionSession("lhb_record", swap_after=1)
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    seat = LhbSeat(name="某营业部", side="buy", buy=Decimal(1), sell=Decimal(0), net=Decimal(1))
    details = [_lhb(f"T{i}", seats_buy=[seat] * 3) for i in range(5)]  # 5 行 → 3 块

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(repo.replace_lhb(DAY, details, ingested_at=NOW))

    record_inserts = [rows for table, rows in session.inserts if table == "lhb_record"]
    seat_inserts = [rows for table, rows in session.inserts if table == "lhb_seat"]
    assert len(record_inserts) == 1  # 第 2、3 块都没写
    assert sum(len(chunk) for chunk in record_inserts) == 2
    assert seat_inserts == []  # 座位阶段未触及


def test_replace_lhb_stops_stray_deletes_after_transaction_swapped(monkeypatch) -> None:
    """精确删除段（顺带日期）分块：事务在 DELETE 之间被换掉时，下一句之前就抛错（P3-2）。

    注入点：目标日整日删 2 条 + 第 1 个顺带块删 2 条之后换掉事务（第 4 条 DELETE）。
    修复前的实现把身份校验拖到全部删除之后，且新 session 首写时入口身份是 None 会被
    跳过——这条会删完两个顺带块并把整批 INSERT 写进新事务。修复后第 2 个顺带块一句
    DELETE 都不发，INSERT 也为空。
    """
    _chunks_of(monkeypatch, 2)
    session = _SwappingDeleteSession(swap_after_deletes=4)
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    details = [
        _lhb("A1", day=DAY),  # 目标日有行：走整日删（P2 守卫之外）
        _lhb("S1", day=DAY2),
        _lhb("S2", day=DAY2),
        _lhb("S3", day=DAY2),  # 顺带日 3 个主键 → 2 块
    ]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(repo.replace_lhb(DAY, details, ingested_at=NOW))

    # 目标日 2 条 + 第 1 个顺带块 2 条；第 2 个顺带块的 records/seats 删除都没发。
    assert session.delete_hits == 4
    assert session.inserts == []


def test_replace_lhb_stray_segment_uses_on_conflict_update() -> None:
    """顺带日的写入走 `ON CONFLICT (...) DO UPDATE`，目标日仍是普通 INSERT。

    目标日刚整日删空，普通 INSERT 就够；顺带日只按本批主键精确删过，upsert 让并发写
    撞同一主键时不至于整批失败，且本批那些键以本批的值为准。真实冲突语义由 Postgres
    保证，这里钉的是语句形态（目标日段一旦误加 ON CONFLICT、或顺带日段退回普通 INSERT，
    都说明两段写的契约被改掉了）。
    """
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    seat = LhbSeat(name="某营业部", side="buy", buy=Decimal(1), sell=Decimal(0), net=Decimal(1))
    details = [
        _lhb("A1", day=DAY, seats_buy=[seat]),
        _lhb("S1", day=DAY2, seats_buy=[seat]),
    ]

    asyncio.run(repo.replace_lhb(DAY, details, ingested_at=NOW))

    record_sql = [sql for table, sql in session.insert_sql if table == "lhb_record"]
    assert len(record_sql) == 2
    assert "ON CONFLICT" not in record_sql[0]  # 目标日：普通 INSERT
    assert "ON CONFLICT (trade_date, trade_id) DO UPDATE" in record_sql[1]
    assert "code = excluded.code" in record_sql[1]
    seat_sql = [sql for table, sql in session.insert_sql if table == "lhb_seat"]
    assert len(seat_sql) == 2
    assert "ON CONFLICT" not in seat_sql[0]
    assert "ON CONFLICT (trade_date, trade_id, side, rank) DO UPDATE" in seat_sql[1]


def test_replace_lhb_derived_stops_writing_after_transaction_swapped(monkeypatch) -> None:
    """派生表 stock/org 分块写同样受事务身份断言保护（P3-2，与 records 一致）。"""
    _chunks_of(monkeypatch, 2)
    session = _SwappingTransactionSession("lhb_stock_stat", swap_after=1)
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    stock_stats = [
        LhbStockStatRow(code=f"{i:06d}", primary_trade_id=f"T{i}") for i in range(5)
    ]
    orgs = [LhbOrgRow(code="600000", explanation="原因A")]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_lhb_derived(
                DAY,
                stock_stats=stock_stats,
                market_stat=None,
                orgs=orgs,
                ingested_at=NOW,
            )
        )

    stock_inserts = [rows for table, rows in session.inserts if table == "lhb_stock_stat"]
    org_inserts = [rows for table, rows in session.inserts if table == "lhb_org"]
    assert len(stock_inserts) == 1  # 第 2、3 块没写
    assert sum(len(chunk) for chunk in stock_inserts) == 2
    assert org_inserts == []  # org 阶段未触及


def test_replace_lhb_keeps_same_trade_id_on_different_trade_dates() -> None:
    """去重键必须与用例层一致，是 `(trade_date, trade_id)` 而不是 `trade_id`。

    上游混源/重试可能带出同一 TRADE_ID 的两条不同交易日记录；用例层
    `dedupe_lhb_details` 会都保留（derive 据此计数），仓储层若只按 trade_id 去重
    就会少写一行，导致 `lhb_market_stat.record_count` 与库内行数对不上。
    座位同理，键是 `(trade_date, trade_id, side, rank)`。
    删除面另说：P8 起只有目标日整日 DELETE，顺带日按本批主键精确删
    （行为断言见 `tests/test_lhb_replace_delete_scope.py`）。
    """
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    seat = LhbSeat(
        name="某营业部",
        side="buy",
        buy=Decimal(100),
        sell=Decimal(0),
        net=Decimal(100),
    )
    details = [
        _lhb("T1", day=DAY, seats_buy=[seat]),
        _lhb("T1", day=DAY2, seats_buy=[seat]),  # 同 trade_id、不同交易日：两条都要留
        _lhb("T2", day=DAY, code="000001"),
    ]

    records, seats = asyncio.run(repo.replace_lhb(DAY, details, ingested_at=NOW))

    assert (records, seats) == (3, 2)
    # 两段写：目标日一段、顺带日一段。**分段**断言，不做全集合 sorted——目标日那一段
    # 必须保持原输入顺序（T1、T2），顺带日单独一段（DAY2 的 T1）；顺序在这里是分段
    # 契约的一部分（去重键才是全集合层面的契约，见上）。
    record_inserts = [rows for table, rows in session.inserts if table == "lhb_record"]
    assert [
        [(row["trade_date"], row["trade_id"]) for row in chunk]
        for chunk in record_inserts
    ] == [[(DAY, "T1"), (DAY, "T2")], [(DAY2, "T1")]]
    seat_inserts = [rows for table, rows in session.inserts if table == "lhb_seat"]
    assert [
        [(row["trade_date"], row["trade_id"], row["side"], row["rank"]) for row in chunk]
        for chunk in seat_inserts
    ] == [[(DAY, "T1", "buy", 1)], [(DAY2, "T1", "buy", 1)]]
    # 整日 DELETE 只允许命中目标日：`deletes` 记的是 DELETE 里按标量绑定的日期
    # （按 `(trade_date, trade_id)` 主键删时绑的是 tuple 列表，不产生标量日期）。
    # 顺带日出现在这里就说明它被整日删了——正是 P8 修掉的 bug。
    for table in ("lhb_record", "lhb_seat"):
        whole_day = [day for name, days in session.deletes if name == table for day in days]
        assert whole_day == [DAY], f"{table} 出现了目标日之外的整日 DELETE：{whole_day}"


# ---------------------------------------------------------------- 其余 ON CONFLICT 多行写


def test_upsert_zt_reasons_dedupes_trade_date_code() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    row = ZtReason(
        trade_date=DAY,
        code="600000",
        name="测试",
        reason="A",
        tags=("A",),
        limit_up_type="首板",
        high_days="1",
        first_seal="09:35",
        as_of=NOW,
        ingested_at=NOW,
    )
    written = asyncio.run(repo.upsert_zt_reasons([row, row], ingested_at=NOW))
    assert written == 1
    assert len(session.rows_for("zt_reason")) == 1


def test_upsert_stock_flows_dedupes_normalized_code() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        StockFlowRow(code="600000"),
        StockFlowRow(code=" 600000 "),  # normalize 后同键
        StockFlowRow(code="000001"),
    ]
    written = asyncio.run(repo.upsert_stock_flows(DAY, rows, ingested_at=NOW))
    assert written == 2
    assert [row["code"] for row in session.rows_for("stock_flow")] == [
        "600000",
        "000001",
    ]


def test_upsert_stock_themes_dedupes_normalized_code() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        StockThemeRow(code="600000", themes=("银行",)),
        StockThemeRow(code="600000", themes=("保险",)),
    ]
    written = asyncio.run(repo.upsert_stock_themes(DAY, rows, ingested_at=NOW))
    assert written == 1
    assert len(session.rows_for("stock_theme")) == 1


def test_replace_seal_snapshot_dedupes_code() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [SealRow(code="600000", name="甲"), SealRow(code="600000", name="乙")]
    written = asyncio.run(
        repo.replace_seal_snapshot(DAY, "10:00", rows, ingested_at=NOW)
    )
    assert written == 1
    assert len(session.rows_for("seal_snapshot")) == 1


def test_upsert_overseas_kline_dedupes_us_date() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    bars = [
        DailyBar(
            code="usDJI",
            trade_date=DAY,
            open=Decimal(1),
            high=Decimal(2),
            low=Decimal(1),
            close=Decimal(2),
            volume=1,
            amount=None,
            change_pct=Decimal("0.01"),
            as_of=NOW,
            ingested_at=NOW,
        ),
        DailyBar(
            code="usDJI",
            trade_date=DAY,
            open=Decimal(9),
            high=Decimal(9),
            low=Decimal(9),
            close=Decimal(9),
            volume=1,
            amount=None,
            change_pct=Decimal("0.09"),
            as_of=NOW,
            ingested_at=NOW,
        ),
    ]
    written = asyncio.run(
        repo.upsert_overseas_kline("105.DJI", bars, ingested_at=NOW)
    )
    assert written == 1
    assert len(session.rows_for("overseas_kline")) == 1


def test_upsert_index_meta_dedupes_code() -> None:
    from types import SimpleNamespace

    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        SimpleNamespace(code="sh", name="上证指数", secid="1.000001", kind="broad"),
        SimpleNamespace(code="sh", name="重复", secid="1.000001", kind="broad"),
    ]
    written = asyncio.run(repo.upsert_index_meta(rows, ingested_at=NOW))
    assert written == 1
    assert len(session.rows_for("index_meta")) == 1


def test_upsert_seat_stats_dedupes_seat_code_as_of() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        LhbSeatStatsRow(seat_code="S1", as_of_date=DAY),
        LhbSeatStatsRow(seat_code="S1", as_of_date=DAY),
        LhbSeatStatsRow(seat_code="S2", as_of_date=DAY),
    ]
    written = asyncio.run(repo.upsert_seat_stats(rows, ingested_at=NOW))
    assert written == 2
    assert [row["seat_code"] for row in session.rows_for("lhb_seat_stats")] == [
        "S1",
        "S2",
    ]


def test_upsert_auction_dedupes_code() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        AuctionTick(code="600000", auction_price=Decimal(10)),
        AuctionTick(code="600000", auction_price=Decimal(11)),
    ]
    written = asyncio.run(
        repo.upsert_auction(rows, trade_date=DAY, captured_at=NOW, ingested_at=NOW)
    )
    assert written == 1
    assert len(session.rows_for("auction_daily")) == 1

# ---------------------------------------------------------------- 先删后插（按各自 PK 去重）


def _minute(bar_time: datetime, close: str = "10") -> MinuteBar:
    return MinuteBar(
        bar_time=bar_time,
        open=Decimal(9),
        high=Decimal(11),
        low=Decimal(8),
        close=Decimal(close),
        volume=100,
        amount=Decimal(1000),
    )


def test_replace_kline_minute_dedupes_code_bar_time_klt() -> None:
    """`kline_minute` 主键是 (code, bar_time, klt)：同码同刻同周期只能保留一条。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    bars = [
        _minute(NOW, "10"),
        _minute(NOW, "99"),  # 同 PK 后到，应丢弃
        _minute(NOW + timedelta(minutes=5), "11"),
    ]

    written = asyncio.run(
        repo.replace_kline_minute("sh600000", DAY, bars, ingested_at=NOW)
    )

    assert written == 2
    rows = session.rows_for("kline_minute")
    assert [row["bar_time"] for row in rows] == [NOW, NOW + timedelta(minutes=5)]
    assert rows[0]["close"] == Decimal(10)  # 保留第一条
    assert {row["code"] for row in rows} == {"600000"}


def test_replace_pool_flow_dedupes_trade_date_kind_board_code() -> None:
    """`pool_flow` 主键是 (trade_date, kind, board_code)；trade_date 本轮恒定。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        PoolFlowRow(kind="industry", board_code="BK1", main_net=Decimal(1)),
        PoolFlowRow(kind="industry", board_code="BK1", main_net=Decimal(9)),  # 同 PK
        PoolFlowRow(kind="concept", board_code="BK1", main_net=Decimal(2)),
    ]

    written = asyncio.run(repo.replace_pool_flow(DAY, rows, ingested_at=NOW))

    assert written == 2
    written_rows = session.rows_for("pool_flow")
    assert [(row["kind"], row["board_code"]) for row in written_rows] == [
        ("industry", "BK1"),
        ("concept", "BK1"),
    ]
    assert written_rows[0]["main_net"] == Decimal(1)


def test_replace_theme_daily_dedupes_trade_date_theme() -> None:
    """`theme_daily` 主键是 (trade_date, theme)；同题材重复行整批会撞唯一约束。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        ThemeDailyRow(theme="AI", zt_count=3),
        ThemeDailyRow(theme="AI", zt_count=9),  # 同 PK
        ThemeDailyRow(theme="芯片", zt_count=1),
    ]

    written = asyncio.run(repo.replace_theme_daily(DAY, rows, ingested_at=NOW))

    assert written == 2
    written_rows = session.rows_for("theme_daily")
    assert [row["theme"] for row in written_rows] == ["AI", "芯片"]
    assert written_rows[0]["zt_count"] == 3


def test_replace_lhb_derived_dedupes_stock_and_org_pks() -> None:
    """派生表先删后插：股票按 (trade_date, code)、机构按 (trade_date, code, explanation)。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    stock_stats = [
        LhbStockStatRow(code="600000", primary_trade_id="T1"),
        LhbStockStatRow(code=" sh600000 ", primary_trade_id="T1"),  # 归一后同 PK
        LhbStockStatRow(code="000001", primary_trade_id="T2"),
    ]
    orgs = [
        LhbOrgRow(code="600000", explanation="原因A"),
        LhbOrgRow(code="600000", explanation="原因A"),  # 同 PK
        LhbOrgRow(code="600000", explanation="原因B"),
    ]

    written = asyncio.run(
        repo.replace_lhb_derived(
            DAY,
            stock_stats=stock_stats,
            market_stat=None,
            orgs=orgs,
            ingested_at=NOW,
        )
    )

    assert written == (2, 2)
    assert [row["code"] for row in session.rows_for("lhb_stock_stat")] == [
        "600000",
        "000001",
    ]
    assert [row["explanation"] for row in session.rows_for("lhb_org")] == [
        "原因A",
        "原因B",
    ]


def test_upsert_auction_writes_normalized_code() -> None:
    """去重键已归一，但写库也要写归一后的 code（`sh600000` → `600000`）。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        AuctionTick(code="sh600000", auction_price=Decimal(10)),
        AuctionTick(code="000001.SZ", auction_price=Decimal(11)),
    ]

    written = asyncio.run(
        repo.upsert_auction(rows, trade_date=DAY, captured_at=NOW, ingested_at=NOW)
    )

    assert written == 2
    assert [row["code"] for row in session.rows_for("auction_daily")] == [
        "600000",
        "000001",
    ]


def test_upsert_auction_skips_invalid_code_instead_of_failing_batch() -> None:
    """单个非法 code 只跳过该行（warning），其余行照常写入。

    基线 `d1cddcee` 的 `upsert_auction` 不做归一，脏 code 会原样写进库（不会被
    拒绝也不会报错）；本片改为逐行 `normalize_code`，非法行跳过、合法行照写。
    """
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        AuctionTick(code="600000", auction_price=Decimal(10)),
        AuctionTick(code="not-a-code", auction_price=Decimal(11)),
        AuctionTick(code="000001", auction_price=Decimal(12)),
    ]

    written = asyncio.run(
        repo.upsert_auction(rows, trade_date=DAY, captured_at=NOW, ingested_at=NOW)
    )

    assert written == 2
    assert [row["code"] for row in session.rows_for("auction_daily")] == [
        "600000",
        "000001",
    ]


def test_upsert_auction_all_invalid_rows_writes_nothing() -> None:
    """全批都是非法 code 时返回 0，不构造空 INSERT。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [AuctionTick(code="XX", auction_price=Decimal(10))]

    written = asyncio.run(
        repo.upsert_auction(rows, trade_date=DAY, captured_at=NOW, ingested_at=NOW)
    )

    assert written == 0
    assert session.inserts == []


# ---------------------------------------------------------------- 跨 chunk 去重


def test_replace_kline_minute_dedupes_across_chunks(monkeypatch) -> None:
    """去重必须在 `_chunks` 之前：重复主键被分到两个 chunk 也不能各写一次。"""
    _chunks_of(monkeypatch, 2)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    later = NOW + timedelta(minutes=5)
    bars = [
        _minute(NOW, "10"),
        _minute(later, "11"),
        _minute(NOW, "99"),  # 与第一条同 PK，旧代码会落到第二个 chunk
    ]

    written = asyncio.run(
        repo.replace_kline_minute("sh600000", DAY, bars, ingested_at=NOW)
    )

    assert written == 2
    rows = session.rows_for("kline_minute")
    assert [row["bar_time"] for row in rows] == [NOW, later]
    assert rows[0]["close"] == Decimal(10)


def test_replace_pool_flow_dedupes_across_chunks(monkeypatch) -> None:
    _chunks_of(monkeypatch, 2)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        PoolFlowRow(kind="industry", board_code="BK1", main_net=Decimal(1)),
        PoolFlowRow(kind="concept", board_code="BK1", main_net=Decimal(2)),
        PoolFlowRow(kind="industry", board_code="BK1", main_net=Decimal(9)),  # 同 PK
    ]

    written = asyncio.run(repo.replace_pool_flow(DAY, rows, ingested_at=NOW))

    assert written == 2
    written_rows = session.rows_for("pool_flow")
    assert [(row["kind"], row["board_code"]) for row in written_rows] == [
        ("industry", "BK1"),
        ("concept", "BK1"),
    ]
    assert written_rows[0]["main_net"] == Decimal(1)


def test_replace_theme_daily_dedupes_across_chunks(monkeypatch) -> None:
    _chunks_of(monkeypatch, 2)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    rows = [
        ThemeDailyRow(theme="AI", zt_count=3),
        ThemeDailyRow(theme="芯片", zt_count=1),
        ThemeDailyRow(theme="AI", zt_count=9),  # 同 PK
    ]

    written = asyncio.run(repo.replace_theme_daily(DAY, rows, ingested_at=NOW))

    assert written == 2
    written_rows = session.rows_for("theme_daily")
    assert [row["theme"] for row in written_rows] == ["AI", "芯片"]
    assert written_rows[0]["zt_count"] == 3


def test_replace_lhb_derived_dedupes_across_chunks(monkeypatch) -> None:
    _chunks_of(monkeypatch, 2)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    stock_stats = [
        LhbStockStatRow(code="600000", primary_trade_id="T1"),
        LhbStockStatRow(code="000001", primary_trade_id="T2"),
        LhbStockStatRow(code="600000", primary_trade_id="T1"),  # 同 PK
    ]
    orgs = [
        LhbOrgRow(code="600000", explanation="原因A"),
        LhbOrgRow(code="000001", explanation="原因B"),
        LhbOrgRow(code="600000", explanation="原因A"),  # 同 PK
    ]

    written = asyncio.run(
        repo.replace_lhb_derived(
            DAY,
            stock_stats=stock_stats,
            market_stat=None,
            orgs=orgs,
            ingested_at=NOW,
        )
    )

    assert written == (2, 2)
    assert [row["code"] for row in session.rows_for("lhb_stock_stat")] == [
        "600000",
        "000001",
    ]
    assert [row["explanation"] for row in session.rows_for("lhb_org")] == [
        "原因A",
        "原因B",
    ]
