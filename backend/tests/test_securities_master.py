"""证券主数据落库（item 193）：上市日来源、只补空、新代码入库、兜底不重复造。

契约点：
1. 上市日只认东财 clist `f26`；上游没给就留 NULL——**不用 kline 首日或「今天」顶替**，
   缺口兜底仍只在 `infrastructure/listing.py`（securities → kline → F10）；
2. 已有非空 `listed_date` 一律不覆盖（上游不一致只报告）；
3. 新代码拿到真实上市日才 INSERT，待上市/申购中的代码不入库，进 gap；
4. 股本只在上游有值时才刷，NULL 不覆盖已有值；跑两遍结果一致。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql

from app.marketdata.application.sync_securities import SyncSecurities
from app.marketdata.domain.models import SecurityMaster, SecuritySyncResult
from app.marketdata.domain.turnover import turnover_rate
from app.marketdata.infrastructure import sync_repository
from app.marketdata.infrastructure.eastmoney import parse_listed_date, parse_security_master
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.errors import DataUnavailable

AS_OF = datetime(2026, 11, 24, 7, 35, tzinfo=UTC)


# ------------------------------------------------------------------ 换手率口径
def test_turnover_rate_is_volume_over_float_shares() -> None:
    # 1234.56 万股 / 8.23 亿股 = 1.50%
    assert turnover_rate(12_345_600, 823_040_000) == Decimal("0.0150")


def test_turnover_rate_keeps_four_decimals() -> None:
    # 0.012345 → 0.0123（与 RATIO Numeric(7,4)、上游两位小数百分数同粒度）
    assert turnover_rate(123_450, 10_000_000) == Decimal("0.0123")


def test_turnover_rate_missing_side_is_none_not_zero() -> None:
    assert turnover_rate(None, 823_040_000) is None
    assert turnover_rate(12_345_600, None) is None
    assert turnover_rate(None, None) is None


def test_turnover_rate_rejects_non_positive_denominator() -> None:
    # 股本 0 是坏数据（不是「换手率 0」），停牌成交量 0 也不该显示成 0%
    assert turnover_rate(12_345_600, 0) is None
    assert turnover_rate(12_345_600, -1) is None
    assert turnover_rate(0, 823_040_000) is None


# --------------------------------------------------- 板块成分读库：换手率接线
class _Rows:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class _Session:
    def __init__(self, rows: list[tuple] | None = None) -> None:
        self._rows = rows or []
        self.statements: list[object] = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Rows(self._rows)


async def test_sector_member_rows_uses_turnover_rate_on_own_bar() -> None:
    """板块成分行的换手率 = 该股自己最后一根日线的量 ÷ 流通股本；缺股本 → None。"""
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    day = date(2026, 11, 24)
    rows = [
        # code, board_name, name, trade_date, close, change_pct, amount, volume, float_shares
        ("000001", "银行", "平安银行", day, Decimal("12.30"), Decimal("-0.0032"),
         Decimal("2053290902.85"), 12_345_600, 823_040_000),
        ("000002", "银行", "万科A", day, Decimal("8.00"), Decimal("0.0100"),
         Decimal(1000000), 1_000_000, None),
    ]
    repo = SqlSyncRepository(_Session(rows))  # type: ignore[arg-type]

    out = await repo.sector_member_rows("bk0475")

    assert out[0]["turnover_pct"] == Decimal("0.0150")
    assert out[1]["turnover_pct"] is None
    # 行情列仍是该股自己的那根日线
    assert out[0]["trade_date"] == day
    assert out[0]["sector_code"] == "BK0475"


# ------------------------------------------------- 东财 clist → 证券主数据
def test_parse_security_master_reads_listed_date_and_market() -> None:
    row = {
        "f12": "688827",
        "f14": "瑞立科密",
        "f26": 20261110,  # 东财给的是 YYYYMMDD 整数
        "f100": "汽车零部件",
        "f2": 0.0,
        "f21": 0.0,
    }
    parsed = parse_security_master(row, as_of=AS_OF)
    assert parsed is not None
    assert parsed.code == "688827"
    assert parsed.market == "科创板"
    assert parsed.board == "汽车零部件"
    assert parsed.listed_date == date(2026, 11, 10)
    # 待上市/停牌：没有价和市值 → 股本 NULL，但上市日照样要写进去
    assert parsed.float_shares is None


def test_parse_security_master_keeps_listed_date_null_when_upstream_missing() -> None:
    # 待上市/申购中：f26 是 "-"，绝不拿 kline 首日或今天顶替
    parsed = parse_security_master(
        {"f12": "301661", "f14": "待上市股", "f26": "-", "f2": "-", "f21": "-"}, as_of=AS_OF
    )
    assert parsed is not None
    assert parsed.listed_date is None
    assert parsed.float_shares is None
    assert parsed.board is None


def test_parse_listed_date_accepts_only_yyyymmdd() -> None:
    assert parse_listed_date(20261110) == date(2026, 11, 10)
    assert parse_listed_date("20261110") == date(2026, 11, 10)
    for bad in ("-", "", None, 0, "2026-11-10", "20261310", 2026111):
        assert parse_listed_date(bad) is None


def test_parse_security_master_rejects_rows_without_code_or_name() -> None:
    assert parse_security_master({"f12": "-", "f14": "x", "f26": 20260101}, as_of=AS_OF) is None
    assert parse_security_master({"f12": "000001", "f26": 20260101}, as_of=AS_OF) is None


def test_parse_security_master_divides_float_cap_by_price() -> None:
    row = {"f12": "000001", "f14": "平安银行", "f2": 12.3, "f21": 238_689_925_389.3,
           "f26": 19910403, "f100": "银行"}
    parsed = parse_security_master(row, as_of=AS_OF)
    assert parsed is not None
    # 平安银行：与 stock/get 的 f85（19,405,684,991）逐位一致
    assert parsed.float_shares == 19_405_684_991
    assert parsed.float_cap == Decimal("238689925389.3")
    assert parsed.listed_date == date(1991, 4, 3)


# ------------------------------------------------- 分批 INSERT（asyncpg 32767 上限）
class _All:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _ChunkSession:
    """假 session：记录每条 insert 的行数与绑定参数数，RETURNING 把代码全回传。

    行数/参数数都从编译结果里取（`code_m0`、`code_m1`… 的行后缀 + `len(params)`），
    不碰 SQLAlchemy 私有结构；`len(params)` 正是 asyncpg 32767 上限在数的那个东西。
    """

    def __init__(self, existing: list[tuple[str, date | None]] | None = None) -> None:
        self._existing = existing or []
        self.chunk_rows: list[int] = []
        self.chunk_params: list[int] = []

    async def execute(self, stmt):
        return _All(self._existing)

    async def scalars(self, stmt):
        params = stmt.compile(dialect=postgresql.dialect()).params
        self.chunk_params.append(len(params))
        codes = [value for key, value in params.items() if key.startswith("code_m")]
        self.chunk_rows.append(len(codes))
        return _All(codes)


def _chunk_result(session: _ChunkSession, rows: list[SecurityMaster]) -> SecuritySyncResult:
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    return asyncio.run(
        repo.sync_security_master(
            rows, as_of_date=date(2026, 11, 24), ingested_at=AS_OF
        )
    )


def test_full_market_insert_splits_under_bind_param_limit() -> None:
    # 首次全量：5928 只 × 12 列 = 71,136 个绑定参数，单语句必炸 asyncpg
    codes = [f"{i:06d}" for i in range(1, 5929)]
    rows = [_master(code, listed=date(2026, 11, 10)) for code in codes]
    session = _ChunkSession()

    result = _chunk_result(session, rows)

    assert len(session.chunk_rows) > 1
    assert max(session.chunk_params) <= 32767
    # 列数 × 行数 = 参数数：证明「按列数反推块大小」真的生效
    assert all(params == count * 12 for count, params in zip(session.chunk_rows, session.chunk_params))
    assert sum(session.chunk_rows) == len(rows)
    # RETURNING 必须取并集：只留最后一块的话这里会少掉前面所有代码
    assert result.inserted == tuple((code, date(2026, 11, 10)) for code in codes)


def test_chunk_size_is_derived_from_column_count(monkeypatch: pytest.MonkeyPatch) -> None:
    # 预算 24 个参数 / 12 列 = 每块 2 行；5 只 → 2 + 2 + 1
    monkeypatch.setattr(sync_repository, "_MAX_BIND_PARAMS", 24)
    rows = [_master(f"{i:06d}", listed=date(2026, 11, 10)) for i in range(1, 6)]
    session = _ChunkSession()

    result = _chunk_result(session, rows)

    assert session.chunk_rows == [2, 2, 1]
    assert session.chunk_params == [24, 24, 12]
    assert len(result.inserted) == 5


def test_new_insert_rows_count_toward_float_updated() -> None:
    """空库首次全量全是 INSERT：带股本的行走新行也必须计入覆盖率分子。"""
    rows = [_master(f"{i:06d}", listed=date(2026, 11, 10), shares=100) for i in range(1, 6)]
    session = _ChunkSession()

    result = _chunk_result(session, rows)

    assert len(result.inserted) == 5
    assert result.float_updated == 5


def test_insert_rows_without_float_shares_do_not_count() -> None:
    rows = [
        _master("600001", listed=date(2026, 11, 10), shares=100),
        _master("600002", listed=date(2026, 11, 10)),  # 停牌/无价 → 股本 NULL
    ]
    session = _ChunkSession()

    result = _chunk_result(session, rows)

    assert len(result.inserted) == 2
    assert result.float_updated == 1


# ------------------------------------------------------------------ 落库用例
class _Port:
    def __init__(self, rows: list[SecurityMaster] | Exception) -> None:
        self._rows = rows

    async def get_security_master(self) -> list[SecurityMaster]:
        if isinstance(self._rows, Exception):
            raise self._rows
        return self._rows


class _Repo:
    def __init__(self, result: SecuritySyncResult) -> None:
        self.result = result
        self.calls: list[tuple[list[SecurityMaster], date, datetime]] = []
        self.commits = 0

    async def sync_security_master(self, rows, *, as_of_date, ingested_at):
        self.calls.append((list(rows), as_of_date, ingested_at))
        return self.result

    async def apply_stock_status_history(self, observations, **kwargs):
        from app.marketdata.domain.models import StockStatusHistoryResult

        return StockStatusHistoryResult()

    async def commit(self) -> None:
        self.commits += 1


def _master(
    code: str, *, listed: date | None, shares: int | None = None, name: str = "测试股"
) -> SecurityMaster:
    return SecurityMaster(
        code=code,
        name=name,
        market="主板",
        board=None,
        is_st=False,
        listed_date=listed,
        float_shares=shares,
        as_of=AS_OF,
    )


async def test_sync_securities_reports_insert_fill_and_skip() -> None:
    rows = [
        _master("000001", listed=date(1991, 4, 3), shares=19_405_684_991),
        _master("688827", listed=date(2026, 11, 10)),
        _master("301661", listed=None),
    ]
    repo = _Repo(
        SecuritySyncResult(
            upstream=3,
            inserted=(("920067", date(2026, 11, 23)),),
            float_updated=1,
            listed_filled=(("688827", date(2026, 11, 10)),),
            skipped_no_date=("301661",),
            listed_null_before=1,
        )
    )
    result = await SyncSecurities(_Port(rows), repo).execute(trade_date=date(2026, 11, 24))

    # 有 gap（待上市代码 / 覆盖率）时 `ok` 为 False，这里只看事实字段
    assert result.fact["upstream"] == 3
    assert result.fact["updated"] == 1  # 旧字段名保留，运维看的是它
    assert result.fact["inserted"] == 1
    assert result.fact["inserted_codes"] == ["920067"]
    assert result.fact["listed_filled"] == ["688827"]
    assert result.fact["listed_null_before"] == 1
    assert result.fact["listed_null_after"] == 0
    assert repo.calls[0][1] == date(2026, 11, 24)
    assert repo.commits == 1
    assert result.gap is not None and "301661" in result.gap and "待上市" in result.gap


async def test_pending_listing_is_normal_and_not_partial() -> None:
    """待上市/申购中的票每周都会有几只：只报 gap，不能算 partial（否则周更天天重拉全市场）。"""
    rows = [_master(f"6000{i:02d}", listed=date(2026, 11, 10), shares=100) for i in range(10)]
    repo = _Repo(
        SecuritySyncResult(
            upstream=10,
            float_updated=10,  # 股本覆盖齐
            skipped_no_date=("301661",),
            listed_null_before=1,
        )
    )
    result = await SyncSecurities(_Port(rows), repo).execute(trade_date=date(2026, 11, 24))

    assert result.fact["partial"] is False
    assert result.gap is not None and "待上市" in result.gap
    # 预期内跳过：标出来，让 `_record_gaps` 不把它落成每天一条的异常。
    from app.marketdata.domain.gap import EXPECTED_SKIP_GAP_KIND

    assert result.extra["gap_kind"] == EXPECTED_SKIP_GAP_KIND
    assert "error_type" not in result.extra


async def test_float_coverage_shortfall_is_partial() -> None:
    """流通股本覆盖不足是真实失败：周更调度应在本周内重试。"""
    rows = [_master(f"6000{i:02d}", listed=date(2026, 11, 10), shares=100) for i in range(10)]
    repo = _Repo(
        SecuritySyncResult(upstream=10, float_updated=2, listed_null_before=0)
    )
    result = await SyncSecurities(_Port(rows), repo).execute(trade_date=date(2026, 11, 24))

    assert result.fact["partial"] is True
    assert result.gap is not None and "流通股本" in result.gap
    # 真实失败按行数不足记（warn），不要兜底成全源失败（fail）。
    assert result.extra["error_type"] == "insufficient_rows"


async def test_sync_securities_reports_conflict_without_overwriting() -> None:
    rows = [_master("000001", listed=date(1991, 4, 4))]
    repo = _Repo(
        SecuritySyncResult(
            upstream=1,
            listed_conflicts=(("000001", date(1991, 4, 3), date(1991, 4, 4)),),
            listed_null_before=0,
        )
    )
    result = await SyncSecurities(_Port(rows), repo).execute(trade_date=date(2026, 11, 24))

    assert result.fact["listed_conflicts"] == ["000001"]
    assert result.gap is not None and "不覆盖" in result.gap


async def test_sync_securities_missing_when_upstream_fails() -> None:
    repo = _Repo(SecuritySyncResult())
    result = await SyncSecurities(_Port(DataUnavailable("clist 超时")), repo).execute(
        trade_date=date(2026, 11, 24)
    )

    assert not result.ok
    assert "clist 超时" in (result.gap or "")
    assert repo.calls == [] and repo.commits == 0


async def test_sync_securities_missing_on_empty_response() -> None:
    repo = _Repo(SecuritySyncResult())
    result = await SyncSecurities(_Port([]), repo).execute(trade_date=date(2026, 11, 24))

    assert not result.ok
    assert repo.calls == []


# --------------------------------------------------------------- 真库：只补空
SCHEMA = "test_securities_master"


class LiveSchema:
    """真库 + 隔离 schema（连不上就 skip，与 `tests/conftest.py` 同口径）。"""
    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034 - 只当上下文用
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.core.config import settings
        from app.marketdata.infrastructure.models import Security, StockStatusHistory
        from app.shared.infra.db import Base

        self.engine = create_async_engine(settings.database_url)
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            await self.engine.dispose()
            pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
            await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
            await conn.execute(text(f"SET search_path TO {SCHEMA}"))
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[Security.__table__, StockStatusHistory.__table__],
                )
            )
        self.session = AsyncSession(self.engine)
        await self.session.execute(text(f"SET search_path TO {SCHEMA}"))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.session.close()
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await self.engine.dispose()


class _LiveRepo:
    """把真仓储包成用例注入的 repo（用例只依赖 `sync_security_master` + `commit`）。"""

    def __init__(self, session: Any) -> None:
        from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

        self._repo = SqlSyncRepository(session)

    async def sync_security_master(self, rows, *, as_of_date, ingested_at):
        return await self._repo.sync_security_master(
            rows, as_of_date=as_of_date, ingested_at=ingested_at
        )

    async def apply_stock_status_history(self, observations, **kwargs):
        return await self._repo.apply_stock_status_history(observations, **kwargs)

    async def commit(self) -> None:
        await self._repo.commit()


@pytest.mark.asyncio(loop_scope="session")
async def test_security_master_backfills_only_null_and_is_idempotent() -> None:
    from app.marketdata.infrastructure.models import Security
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    ingested = datetime(2026, 11, 24, 15, 15, tzinfo=UTC)
    async with LiveSchema() as live:
        await live.session.execute(
            text(
                "INSERT INTO securities (code, name, market, listed_date, float_shares, ingested_at) "
                "VALUES ('600000','浦发银行','主板','1999-11-10',1,now()),"
                "       ('688827','瑞立科密','科创板',NULL,NULL,now()),"
                "       ('920309','中诚咨询','北交所',NULL,NULL,now())"
            )
        )
        await live.session.commit()

        rows = [
            # 库内非空 + 上游不同 → 不覆盖，报 conflict
            _master("600000", listed=date(1999, 11, 11), shares=29_352_180_419, name="浦发银行"),
            # 库内空 + 上游有 → 补
            _master("688827", listed=date(2026, 11, 10), name="瑞立科密"),
            _master("920309", listed=date(2026, 11, 17), shares=100, name="中诚咨询"),
            # 库内没有 + 上游有 → 插
            _master("920067", listed=date(2026, 11, 23), shares=7, name="海圣医疗"),
            # 库内没有 + 上游没上市日 → 不插
            _master("301661", listed=None, name="待上市股"),
        ]
        repo = SqlSyncRepository(live.session)
        first = await repo.sync_security_master(
            rows, as_of_date=date(2026, 11, 24), ingested_at=ingested
        )
        await live.session.commit()

        assert first.inserted == (("920067", date(2026, 11, 23)),)
        assert first.listed_filled == (
            ("688827", date(2026, 11, 10)),
            ("920309", date(2026, 11, 17)),
        )
        assert first.listed_conflicts == (("600000", date(1999, 11, 10), date(1999, 11, 11)),)
        assert first.skipped_no_date == ("301661",)
        assert first.listed_null_before == 2

        db = {
            row.code: row
            for row in (await live.session.scalars(select(Security))).all()
        }
        assert set(db) == {"600000", "688827", "920309", "920067"}
        # 非空值不覆盖，其他列不动
        assert db["600000"].listed_date == date(1999, 11, 10)
        assert db["600000"].name == "浦发银行"
        assert db["600000"].float_shares == 29_352_180_419
        # 空值补上
        assert db["688827"].listed_date == date(2026, 11, 10)
        assert db["920309"].listed_date == date(2026, 11, 17)
        # 新代码：主数据字段齐，上市日真实
        assert db["920067"].listed_date == date(2026, 11, 23)
        assert db["920067"].market == "主板"  # 测试用的 _master 固定主板
        assert db["920067"].status == "active"
        assert db["920067"].name_initials == "hsyl"
        # 待上市代码不入库
        assert "301661" not in db

        # 幂等：第二遍不该再插/再补/再漂移
        second = await repo.sync_security_master(
            rows, as_of_date=date(2026, 11, 24), ingested_at=ingested
        )
        await live.session.commit()
        assert second.inserted == ()
        assert second.listed_filled == ()
        assert second.listed_null_before == 0
        assert (await live.session.scalar(select(Security).where(Security.code == "600000"))).listed_date == date(1999, 11, 10)
        count = await live.session.scalar(text("SELECT count(*) FROM securities"))
        assert count == 4


@pytest.mark.asyncio(loop_scope="session")
async def test_empty_db_first_full_sync_is_complete_not_partial() -> None:
    """真库空表首次全量：10 只全新且都有股本 → coverage=1.0、partial=False。

    旧实现 `float_updated` 只数 UPDATE 行，空库全是 INSERT → coverage=0 → 误判 partial，
    周更当天反复重拉全市场。
    """
    rows = [
        _master(f"6000{i:02d}", listed=date(2026, 11, 10), shares=100)
        for i in range(10)
    ]

    async with LiveSchema() as live:
        repo = _LiveRepo(live.session)
        result = await SyncSecurities(_Port(rows), repo).execute(
            trade_date=date(2026, 11, 24)
        )
        await live.session.commit()

    assert result.fact["inserted"] == 10
    assert result.fact["updated"] == 10
    assert result.fact["coverage"] == 1.0
    assert result.fact["partial"] is False


@pytest.mark.asyncio(loop_scope="session")
async def test_empty_db_first_sync_with_missing_float_shares_is_partial() -> None:
    """10 只全新里只有 5 只有股本：coverage=0.5、partial=True（真实失败，周内重试）。"""
    rows = [
        _master(f"6000{i:02d}", listed=date(2026, 11, 10), shares=100 if i < 5 else None)
        for i in range(10)
    ]

    async with LiveSchema() as live:
        repo = _LiveRepo(live.session)
        result = await SyncSecurities(_Port(rows), repo).execute(
            trade_date=date(2026, 11, 24)
        )
        await live.session.commit()

    assert result.fact["inserted"] == 10
    assert result.fact["coverage"] == 0.5
    assert result.fact["partial"] is True


@pytest.mark.asyncio(loop_scope="session")
async def test_security_master_bulk_insert_stays_under_asyncpg_param_limit() -> None:
    """真库：3500 只（4.2 万参数）一次性落库不炸 asyncpg。

    单测用假 session 数的是「语句里有多少个参数」，只有这条真库用例能证明
    asyncpg 侧真的接受——没库时 LiveSchema 自动 skip。
    """
    ingested = datetime(2026, 11, 24, 15, 15, tzinfo=UTC)
    async with LiveSchema() as live:
        rows = [_master(f"{i:06d}", listed=date(2026, 11, 10)) for i in range(1, 3501)]
        repo = SqlSyncRepository(live.session)

        result = await repo.sync_security_master(
            rows, as_of_date=date(2026, 11, 24), ingested_at=ingested
        )
        await live.session.commit()

        assert len(result.inserted) == 3500
        assert await live.session.scalar(text("SELECT count(*) FROM securities")) == 3500
