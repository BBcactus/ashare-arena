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
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.dialects import postgresql

from app.marketdata.domain.models import SectorFlow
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
    """只记录 INSERT 参数；DELETE 只记表名，不模拟状态。"""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict]]] = []
        self.deletes: list[str] = []

    def in_transaction(self) -> bool:
        # 与真 `AsyncSession.in_transaction()` 一致：是方法，不是布尔属性。
        return True

    async def get(self, model, key):
        # `snapshot_sector_members` 会读 `sector_meta` 的 kind；假 session 返回 None
        # 表示没有元数据，走 kind=None 的快照分支。
        return None

    async def execute(self, stmt):
        if stmt.is_delete:
            self.deletes.append(stmt.table.name)
            return _Result()
        rows = _rows_from_params(stmt.compile(dialect=postgresql.dialect()).params)
        self.inserts.append((stmt.table.name, rows))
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
