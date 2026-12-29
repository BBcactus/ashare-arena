"""板块日表 / 板块成分批量 upsert 的主键去重（issue #241）。

旧代码把上游顺序原样塞进 `INSERT ... VALUES (...), (...), ... ON CONFLICT`：
同一条语句里出现两个相同冲突键，Postgres 直接
`CardinalityViolationError: ON CONFLICT DO UPDATE command cannot affect row a second time`，
整批一行都写不进去。这里用「记录 SQL 参数」的假 session 验证：

- 同一 payload 内重复（同 chunk）与跨 chunk 重复都只写唯一行；
- 成分股 code 归一化后去重；
- 共享 session 上**不得**开 savepoint（原子性由外层事务整体回滚保证，
  真 session 的「插入失败保留原成员」用例见 `test_sector_members_db.py`）。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql

from app.marketdata.domain.models import (
    DtStock,
    SectorFlow,
    SectorFlowPoint,
    SprintStock,
)
from app.marketdata.infrastructure import sync_repository
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 12, 1)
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
    """只记录 INSERT 参数；DELETE 只记表名，不模拟状态。

    `on_member_insert(n)` 在写入第 n 个 `sector_member` chunk 后调用，用于模拟
    兄弟协程在 chunk 之间 commit / close / rollback。
    """

    def __init__(self, on_member_insert=None) -> None:
        self.inserts: list[tuple[str, list[dict]]] = []
        self.deletes: list[str] = []
        self._transaction: object | None = None
        self._member_inserts = 0
        self._on_member_insert = on_member_insert

    def get_transaction(self):
        # 与真 `AsyncSession.get_transaction()` 一致：无事务返回 None。
        return self._transaction

    async def commit(self) -> None:
        self._transaction = None

    async def get(self, model, key):
        # `snapshot_sector_members` 会读 `sector_meta` 的 kind；假 session 返回 None
        # 表示没有元数据，走 kind=None 的快照分支。
        return None

    async def execute(self, stmt):
        if self._transaction is None:
            # autobegin：新 session 的第一条 SQL 自己开事务（身份是一个新对象）。
            self._transaction = object()
        if stmt.is_delete:
            self.deletes.append(stmt.table.name)
            return _Result()
        rows = _rows_from_params(stmt.compile(dialect=postgresql.dialect()).params)
        self.inserts.append((stmt.table.name, rows))
        if stmt.table.name == "sector_member":
            self._member_inserts += 1
            if self._on_member_insert is not None:
                self._on_member_insert(self._member_inserts)
        return _Result(len(rows))

    def rows_for(self, table: str) -> list[dict]:
        return [row for name, rows in self.inserts if name == table for row in rows]

    def begin_nested(self):
        # 共享 AsyncSession 上不允许再开 savepoint（P0.1）：真被调用就直接红。
        raise AssertionError("replace_sector_members 不得在共享 session 上开 savepoint")


def _sector(code: str, name: str, amount: str = "100") -> SectorFlow:
    return SectorFlow(
        sector_code=code,
        sector_name=name,
        net_inflow=Decimal(amount),
        amount=Decimal(amount),
        up_count=1,
        down_count=2,
    )


def test_sector_daily_dedupes_same_chunk_duplicates() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    sectors = [
        _sector("BK1358", "保险Ⅲ"),
        _sector("BK1358", "保险Ⅲ"),  # 上游重复
        _sector("BK0588", "光伏概念"),
        _sector("BK0588", "光伏概念"),  # 上游重复
        _sector("BK0001", "银行"),
    ]

    written = asyncio.run(
        repo.upsert_sector_daily(DAY, "industry", sectors, ingested_at=NOW)
    )

    assert written == 3
    daily = session.rows_for("sector_daily")
    assert [row["board_code"] for row in daily] == ["BK1358", "BK0588", "BK0001"]
    meta = session.rows_for("sector_meta")
    assert [row["board_code"] for row in meta] == ["BK1358", "BK0588", "BK0001"]


def test_sector_daily_dedupes_across_chunks(monkeypatch) -> None:
    """去重必须发生在 `_chunks` 之前：重复键分到两个 chunk 时也不能各写一次。"""
    monkeypatch.setattr(
        sync_repository,
        "_chunks",
        lambda rows, size=2: (rows[i : i + 2] for i in range(0, len(rows), size)),
    )
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    sectors = [
        _sector("BK1", "甲"),
        _sector("BK2", "乙"),
        _sector("BK1", "甲"),  # 与第一个同键、旧代码会落到第二个 chunk
        _sector("BK3", "丙"),
        _sector("BK2", "乙"),  # 与第二个同键
    ]

    written = asyncio.run(
        repo.upsert_sector_daily(DAY, "industry", sectors, ingested_at=NOW)
    )

    assert written == 3
    daily = session.rows_for("sector_daily")
    assert [row["board_code"] for row in daily] == ["BK1", "BK2", "BK3"]
    meta = session.rows_for("sector_meta")
    assert [row["board_code"] for row in meta] == ["BK1", "BK2", "BK3"]


def test_replace_sector_members_dedupes_normalized_codes() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.replace_sector_members(
            "BK1",
            "银行",
            ["600000", "600000", "000001", " 600000 "],
            ingested_at=NOW,
        )
    )

    assert written == 2
    rows = session.rows_for("sector_member")
    assert [(row["board_code"], row["code"]) for row in rows] == [
        ("BK1", "600000"),
        ("BK1", "000001"),
    ]
    # 先删后插成分；随后归档当日快照（`snapshot_sector_members`）。
    assert session.deletes == ["sector_member", "sector_member_snapshot"]


def test_replace_sector_members_never_opens_savepoint_on_shared_session() -> None:
    """P0.1 守卫：共享 AsyncSession 上不得开 SAVEPOINT（并发会互相覆盖事务状态）。

    `_RecordingSession.begin_nested` 被调用即抛错；成功跑完就证明删除/插入走的是
    外层事务，插入失败由调用方 `session_scope` 整体回滚。
    """
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.replace_sector_members(
            "BK1", "银行", ["600000", "000002"], ingested_at=NOW
        )
    )

    assert written == 2
    # 先删后插成分；随后归档当日快照（`snapshot_sector_members`）。
    assert session.deletes == ["sector_member", "sector_member_snapshot"]
    assert [row["code"] for row in session.rows_for("sector_member")] == [
        "600000",
        "000002",
    ]


# ---------------------------------------------------------------- 其它 upsert 的冲突键去重


def _dt(code: str, *, name: str = "跌停股") -> DtStock:
    return DtStock(
        code=code,
        name=name,
        days=1,
        turnover_pct=Decimal("0.01"),
        as_of=NOW,
        ingested_at=NOW,
    )


def _sprint(code: str) -> SprintStock:
    return SprintStock(
        code=code,
        name="强势股",
        price=Decimal(10),
        change_pct=Decimal("0.05"),
        turnover_pct=Decimal("0.01"),
        as_of=NOW,
        ingested_at=NOW,
    )


def _flow_point(day: date, net: str = "100") -> SectorFlowPoint:
    return SectorFlowPoint(
        trade_date=day,
        main_net=Decimal(net),
        main_pct=Decimal("0.01"),
        small_net=Decimal(0),
        mid_net=Decimal(0),
        big_net=Decimal(0),
        super_net=Decimal(0),
        close=Decimal(10),
        change_pct=Decimal("0.01"),
    )


def test_upsert_pools_dedupes_same_code() -> None:
    """三池 upsert 的冲突键是 (code, trade_date)：同一 code 在一批里重复只写一次。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.upsert_pools(
            "dt",
            DAY,
            [_dt("600000"), _dt("600000"), _dt("000001")],
            ingested_at=NOW,
        )
    )

    assert written == 2
    assert [row["code"] for row in session.rows_for("dt_pool")] == [
        "600000",
        "000001",
    ]


def test_upsert_sprint_pool_dedupes_same_code() -> None:
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.upsert_sprint_pool(
            DAY,
            [_sprint("600000"), _sprint("600000"), _sprint("000001")],
            ingested_at=NOW,
        )
    )

    assert written == 2
    assert [row["code"] for row in session.rows_for("sprint_pool")] == [
        "600000",
        "000001",
    ]


def test_upsert_sector_flow_dedupes_same_trade_date() -> None:
    """冲突键是 (board_code, trade_date)，board_code 对本次调用恒定 → 按 trade_date 去重。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    yesterday = DAY - timedelta(days=1)

    written = asyncio.run(
        repo.upsert_sector_flow(
            "BK1",
            [
                _flow_point(DAY, "100"),
                _flow_point(DAY, "999"),  # 同键重复：保留第一条
                _flow_point(yesterday, "300"),
            ],
            ingested_at=NOW,
        )
    )

    assert written == 2
    rows = session.rows_for("sector_flow_daily")
    assert [(row["board_code"], row["trade_date"]) for row in rows] == [
        ("BK1", DAY),
        ("BK1", yesterday),
    ]
    assert rows[0]["main_net"] == Decimal(100)


# ---------------------------------------------------------------- 共享 session 的事务守卫（P2-a）
#
# 守卫按 `get_transaction()` 的**身份**判定（`in_transaction()` 在 autobegin 后恒为
# True，测不出回滚）。这里的假 session 复刻同一语义；真 `AsyncSession` 上「chunk
# 之间有兄弟协程 rollback」的用例见 `test_sector_members_db.py`。


class _LostTransactionSession(_RecordingSession):
    """模拟共享 session 被兄弟协程回滚：在 DELETE / 指定第 N 条 INSERT 之后事务消失。"""

    def __init__(self, *, lose_after_delete: bool = False, lose_after_insert: int | None = None) -> None:
        super().__init__()
        self._lose_after_delete = lose_after_delete
        self._lose_after_insert = lose_after_insert
        self._inserts_seen = 0

    async def execute(self, stmt):
        result = await super().execute(stmt)
        if stmt.is_delete:
            if self._lose_after_delete:
                self._transaction = None  # rollback：当前事务结束
        elif not stmt.table.name.endswith("_snapshot"):
            self._inserts_seen += 1
            if self._lose_after_insert == self._inserts_seen:
                self._transaction = None
        return result


def test_replace_sector_members_after_commit_does_not_false_alarm() -> None:
    """同一 session commit 后再替换成分：新事务由首条写自动开启，不能误抛。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    asyncio.run(
        repo.replace_sector_members("BK1", "银行", ["600000"], ingested_at=NOW)
    )
    asyncio.run(session.commit())
    assert session.get_transaction() is None

    written = asyncio.run(
        repo.replace_sector_members("BK1", "银行", ["600001"], ingested_at=NOW)
    )

    assert written == 1
    assert session.get_transaction() is not None


def test_replace_sector_members_raises_when_transaction_lost_after_delete() -> None:
    session = _LostTransactionSession(lose_after_delete=True)
    # 调用方共享的 session 通常已在一个事务里（例如先读过板块清单），入口身份要保留。
    session._transaction = object()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members("BK1", "银行", ["600000"], ingested_at=NOW)
        )

    # DELETE 之后事务已失效：后续 INSERT 一条都不许写
    assert session.rows_for("sector_member") == []


def test_replace_sector_members_raises_when_transaction_lost_mid_inserts(monkeypatch) -> None:
    monkeypatch.setattr(
        sync_repository,
        "_chunks",
        lambda rows, size=1: (rows[i : i + 1] for i in range(0, len(rows), 1)),
    )
    session = _LostTransactionSession(lose_after_insert=1)
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members(
                "BK1", "银行", ["600000", "000001"], ingested_at=NOW
            )
        )

    # 第一条 chunk 写入后事务消失，第二条 chunk 不再写
    assert [row["code"] for row in session.rows_for("sector_member")] == ["600000"]


# ---------------------------------------------------------------- 事务守卫的 savepoint 层

class _NestedSession(_RecordingSession):
    """带 savepoint 身份的假 session：复刻 `get_nested_transaction()`。

    `on_delete` / `on_insert(session, n)` 用来模拟兄弟协程在 DELETE 后或第 n 个成员
    chunk 后回滚/新建 savepoint——根事务身份不变，只有 nested 身份变化。
    """

    def __init__(self, *, nested=None, on_delete=None, on_insert=None) -> None:
        super().__init__()
        self._nested = nested
        self._on_delete = on_delete
        self._on_insert = on_insert
        self._inserts_seen = 0

    def get_nested_transaction(self):
        return self._nested

    async def execute(self, stmt):
        result = await super().execute(stmt)
        if stmt.is_delete:
            if self._on_delete is not None:
                self._on_delete(self)
        elif not stmt.table.name.endswith("_snapshot"):
            self._inserts_seen += 1
            if self._on_insert is not None:
                self._on_insert(self, self._inserts_seen)
        return result


def test_savepoint_rollback_after_delete_is_detected() -> None:
    """savepoint 被回滚但根事务不变：只比较 get_transaction() 会漏报。"""
    session = _NestedSession(
        nested=object(),
        on_delete=lambda s: setattr(s, "_nested", None),
    )
    session._transaction = object()  # 调用方已在外层事务里（savepoint 的根）
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members("BK1", "银行", ["600000"], ingested_at=NOW)
        )

    assert session.rows_for("sector_member") == []


def test_savepoint_rollback_between_chunks_is_detected(monkeypatch) -> None:
    """chunk 之间 savepoint 被回滚：根事务身份不变，守卫必须看 nested 身份。"""
    _chunks_of_one(monkeypatch)
    session = _NestedSession(
        nested=object(),
        on_insert=lambda s, n: setattr(s, "_nested", None) if n == 1 else None,
    )
    session._transaction = object()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members(
                "BK1", "银行", ["600000", "000001"], ingested_at=NOW
            )
        )

    assert [row["code"] for row in session.rows_for("sector_member")] == ["600000"]
    snapshot_tables = {
        name for name, _ in session.inserts if name.startswith("sector_member_snapshot")
    }
    assert snapshot_tables == set()


def test_savepoint_opened_between_chunks_is_detected(monkeypatch) -> None:
    """兄弟协程在 chunk 之间新开 savepoint：后续写会落进别人的 savepoint，必须止损。"""
    _chunks_of_one(monkeypatch)
    session = _NestedSession(
        on_insert=lambda s, n: setattr(s, "_nested", object()) if n == 1 else None,
    )
    session._transaction = object()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members(
                "BK1", "银行", ["600000", "000001"], ingested_at=NOW
            )
        )

    assert [row["code"] for row in session.rows_for("sector_member")] == ["600000"]


def test_replace_sector_members_empty_codes_does_not_delete() -> None:
    """空成分早退：不能先删光旧成员再写 0 行（P3）。"""
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(
        repo.replace_sector_members("BK1", "银行", [], ingested_at=NOW)
    )

    assert written == 0
    assert session.deletes == []
    assert session.inserts == []


# ---------------------------------------------------------------- 事务守卫在 chunk 之间的行为


def _chunks_of_one(monkeypatch) -> None:
    monkeypatch.setattr(
        sync_repository,
        "_chunks",
        lambda rows, size=1: (rows[i : i + 1] for i in range(0, len(rows), 1)),
    )


def test_commit_between_chunks_stops_before_next_chunk(monkeypatch) -> None:
    """兄弟协程在 chunk 之间 commit：再写会进入新事务（半批在外层收尾后提交）。

    预期是**抛错止损**：第 1 个 chunk 后抛，第 2 个 chunk 一个都不写，快照段也不执行。
    """
    _chunks_of_one(monkeypatch)
    session = _RecordingSession()

    def _commit_after_first(n: int) -> None:
        if n == 1:
            session._transaction = None  # commit 后没有事务，下一句 SQL 会 autobegin 新的

    session._on_member_insert = _commit_after_first
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members(
                "BK1", "银行", ["600000", "000001"], ingested_at=NOW
            )
        )

    assert [row["code"] for row in session.rows_for("sector_member")] == ["600000"]
    assert [name for name, _ in session.inserts] == ["sector_member"]


def test_session_close_between_chunks_stops_before_next_chunk(monkeypatch) -> None:
    """兄弟协程在 chunk 之间关掉 session：同样抛错，不再往死 session 写。"""
    _chunks_of_one(monkeypatch)
    session = _RecordingSession()

    def _close_after_first(n: int) -> None:
        if n == 1:
            session._transaction = None  # Session.close() 后 get_transaction() 为 None

    session._on_member_insert = _close_after_first
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members(
                "BK1", "银行", ["600000", "000001"], ingested_at=NOW
            )
        )

    assert [row["code"] for row in session.rows_for("sector_member")] == ["600000"]
    assert [name for name, _ in session.inserts] == ["sector_member"]


def test_snapshot_write_is_guarded_after_member_chunks() -> None:
    """成员写完后、快照写前事务被换：快照段也必须止损，不能把快照单独写进新事务。

    旧实现只在成员 chunk 之间比较事务身份，最后一个 chunk 之后直接进快照；
    快照的 INSERT 会 autobegin 新事务，跟着外层收尾单独提交。
    """

    class _CommitBeforeSnapshot(_RecordingSession):
        def __init__(self) -> None:
            super().__init__()
            self._snapshot_started = False

        async def get(self, model, key):
            if not self._snapshot_started:
                self._snapshot_started = True
                # `snapshot_sector_members` 的第一句就是读 sector_meta：这里模拟
                # 成员写完到快照开始之间有兄弟协程 commit / rollback。
                self._transaction = None

    session = _CommitBeforeSnapshot()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="外层事务被回滚"):
        asyncio.run(
            repo.replace_sector_members(
                "BK1", "银行", ["600000", "000001"], ingested_at=NOW
            )
        )

    # 成员行已写（由外层整体回滚），但快照一条都没写
    assert [row["code"] for row in session.rows_for("sector_member")] == [
        "600000",
        "000001",
    ]
    snapshot_tables = {
        name for name, _ in session.inserts if name.startswith("sector_member_snapshot")
    }
    assert snapshot_tables == set()
