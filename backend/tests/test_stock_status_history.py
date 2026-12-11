"""选股 S1：securities 维度刷新 + ST 历史区间（repository / 同步用例）。

契约点（设计 §4.2/§4.3）：
1. 已存在的 `securities` 行刷新 name/market/board/is_st，不重建、不改主键、
   不覆盖 `status` 与已有非空 `listed_date`；同一份上游数据重跑 0 变化；
2. 盘前 ST 快照：命中置 true；列表不完整时**不清 false**，完整时才清；
3. `dim_stock_status_history` 先关旧开放区间（end=上一交易日）再开新，同一观测日原地纠正；
4. 首次观测从部署日起 `source='bootstrap'`，不回溯上市日；状态/名称不变只刷新观测时刻。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import or_, select, text

from app.marketdata.application.sync_security_status import SyncSecurityStatus
from app.marketdata.application.sync_stock_status_history import SyncStockStatusHistory
from app.marketdata.domain.models import (
    SecurityMaster,
    SecurityStatusSnapshot,
    StockStatusHistoryResult,
    StockStatusObservation,
)
from app.marketdata.domain.trading_days import previous_trading_day
from app.marketdata.infrastructure.models import Security, StockStatusHistory
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import Base
from app.shared.kernel.errors import DataUnavailable

INGESTED = datetime(2026, 12, 9, 8, 30, tzinfo=UTC)
SCHEMA = "test_stock_status_history"


def _master(
    code: str,
    *,
    name: str,
    is_st: bool,
    market: str = "主板",
    board: str | None = "银行",
    listed: date | None = None,
    shares: int | None = None,
) -> SecurityMaster:
    return SecurityMaster(
        code=code,
        name=name,
        market=market,
        board=board,
        is_st=is_st,
        listed_date=listed,
        float_shares=shares,
        as_of=INGESTED,
    )


class LiveSchema:
    """真库 + 隔离 schema（连不上就 skip，与 `tests/conftest.py` 同口径）。"""

    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034 - 只当上下文用
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.core.config import settings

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


async def _insert_security(
    session: Any,
    code: str,
    *,
    name: str,
    is_st: bool = False,
    market: str = "主板",
    board: str | None = "银行",
    listed: date | None = date(1999, 11, 10),
    status: str = "active",
    shares: int | None = 1,
) -> None:
    await session.execute(
        text(
            "INSERT INTO securities (code, name, market, board, is_st, listed_date, status,"
            " float_shares, ingested_at) VALUES (:code,:name,:market,:board,:is_st,:listed,"
            ":status,:shares,now())"
        ),
        {
            "code": code,
            "name": name,
            "market": market,
            "board": board,
            "is_st": is_st,
            "listed": listed,
            "status": status,
            "shares": shares,
        },
    )


# ------------------------------------------------------------------ 维度刷新
@pytest.mark.asyncio(loop_scope="session")
async def test_security_master_refreshes_dimensions_without_touching_status_or_listed() -> None:
    async with LiveSchema() as live:
        await _insert_security(live.session, "600000", name="浦发银行", is_st=False, shares=1)
        await live.session.commit()
        repo = SqlSyncRepository(live.session)

        row = _master(
            "600000",
            name="ST浦发",
            is_st=True,
            board="银行",
            # 上游与库内上市日不一致：只报告，不覆盖
            listed=date(1999, 11, 11),
            shares=29_352_180_419,
        )
        result = await repo.sync_security_master(
            [row], as_of_date=date(2026, 12, 9), ingested_at=INGESTED
        )
        await live.session.commit()

        assert result.changed_name == 1
        assert result.changed_st == 1
        assert result.changed_market == 0
        assert result.changed_board == 0
        assert result.listed_conflicts == (
            ("600000", date(1999, 11, 10), date(1999, 11, 11)),
        )

        db = await live.session.scalar(select(Security).where(Security.code == "600000"))
        assert db.name == "ST浦发"
        assert db.name_pinyin == "stpufa"
        assert db.name_initials == "stpf"
        assert db.is_st is True
        assert db.status == "active"
        assert db.listed_date == date(1999, 11, 10)
        assert db.float_shares == 29_352_180_419

        # 幂等：同一份上游数据重跑，维度计数全是 0
        again = await repo.sync_security_master(
            [row], as_of_date=date(2026, 12, 9), ingested_at=INGESTED
        )
        await live.session.commit()
        assert (again.changed_name, again.changed_st) == (0, 0)
        assert again.listed_conflicts == result.listed_conflicts


@pytest.mark.asyncio(loop_scope="session")
async def test_security_master_board_none_keeps_existing_and_updates_market() -> None:
    async with LiveSchema() as live:
        await _insert_security(live.session, "600001", name="甲", board="银行", market="主板")
        await live.session.commit()
        repo = SqlSyncRepository(live.session)

        result = await repo.sync_security_master(
            [
                _master(
                    "600001",
                    name="甲",
                    is_st=False,
                    board=None,  # 上游没给：保留旧值
                    market="创业板",  # 市场变了：刷新
                    listed=None,
                )
            ],
            as_of_date=date(2026, 12, 9),
            ingested_at=INGESTED,
        )
        await live.session.commit()

        assert result.changed_market == 1
        assert result.changed_board == 0
        db = await live.session.scalar(select(Security).where(Security.code == "600001"))
        assert db.market == "创业板"
        assert db.board == "银行"


# ------------------------------------------------------------------ 盘前 ST 快照
@pytest.mark.asyncio(loop_scope="session")
async def test_security_status_incomplete_list_only_sets_true_never_clears() -> None:
    async with LiveSchema() as live:
        await _insert_security(live.session, "600010", name="ST甲", is_st=True)
        await _insert_security(live.session, "600011", name="乙", is_st=False)
        await _insert_security(live.session, "600012", name="ST丙", is_st=True)
        await live.session.commit()
        repo = SqlSyncRepository(live.session)

        result = await repo.sync_security_status(
            [
                _master("600010", name="ST甲", is_st=True),
                _master("600011", name="ST乙", is_st=True),
            ],
            complete=False,
            as_of_date=date(2026, 12, 9),
            ingested_at=INGESTED,
        )
        await live.session.commit()

        assert result.st_set_true == 1
        assert result.st_cleared == 0
        db = {
            row.code: row
            for row in (await live.session.scalars(select(Security))).all()
        }
        assert db["600011"].is_st is True
        assert db["600011"].name == "ST乙"
        assert db["600011"].name_initials == "sty"
        # 未出现的 ST 票不能被洗掉
        assert db["600012"].is_st is True


@pytest.mark.asyncio(loop_scope="session")
async def test_security_status_complete_list_clears_missing_st() -> None:
    async with LiveSchema() as live:
        await _insert_security(live.session, "600020", name="ST甲", is_st=True)
        await _insert_security(live.session, "600021", name="ST乙", is_st=True)
        await live.session.commit()
        repo = SqlSyncRepository(live.session)

        result = await repo.sync_security_status(
            [_master("600020", name="ST甲", is_st=True)],
            complete=True,
            as_of_date=date(2026, 12, 9),
            ingested_at=INGESTED,
        )
        await live.session.commit()

        assert result.st_cleared == 1
        db = await live.session.scalar(select(Security).where(Security.code == "600021"))
        assert db.is_st is False
        # ST-only 接口不返回脱帽票的新名字：保留旧名，等 15:06 全量纠正
        assert db.name == "ST乙"
        assert {item.code: item.is_st for item in result.observations}["600021"] is False


# ------------------------------------------------------------------ 历史区间
@pytest.mark.asyncio(loop_scope="session")
async def test_history_bootstraps_then_closes_on_change_and_corrects_same_day() -> None:
    async with LiveSchema() as live:
        await _insert_security(live.session, "600030", name="甲", is_st=False)
        await live.session.commit()
        repo = SqlSyncRepository(live.session)
        day1, day2, day3, day4 = (
            date(2026, 12, 7),
            date(2026, 12, 8),
            date(2026, 12, 9),
            date(2026, 12, 10),
        )

        first = await repo.apply_stock_status_history(
            [StockStatusObservation("600030", "甲", False)],
            trade_date=day1,
            previous_trade_date=previous_trading_day(day1),
            source="observed",
            observed_at=INGESTED,
            ingested_at=INGESTED,
        )
        await live.session.commit()
        assert first.bootstrapped == 1 and first.opened == 1

        # 同名同状态：不新增行，只刷新观测时刻
        same = await repo.apply_stock_status_history(
            [StockStatusObservation("600030", "甲", False)],
            trade_date=day2,
            previous_trade_date=previous_trading_day(day2),
            source="observed",
            observed_at=INGESTED,
            ingested_at=INGESTED,
        )
        await live.session.commit()
        assert same.unchanged == 1 and same.opened == 0
        assert (await live.session.scalar(text("SELECT count(*) FROM dim_stock_status_history"))) == 1

        # 戴帽改名：旧区间关到上一交易日，新区间从当天开始
        changed = await repo.apply_stock_status_history(
            [StockStatusObservation("600030", "ST甲", True)],
            trade_date=day3,
            previous_trade_date=previous_trading_day(day3),
            source="observed",
            observed_at=INGESTED,
            ingested_at=INGESTED,
        )
        await live.session.commit()
        assert changed.closed == 1 and changed.opened == 1
        rows = (
            await live.session.execute(
                select(
                    StockStatusHistory.code,
                    StockStatusHistory.start_date,
                    StockStatusHistory.end_date,
                    StockStatusHistory.is_st,
                    StockStatusHistory.name,
                ).order_by(StockStatusHistory.start_date)
            )
        ).all()
        assert [(row.start_date, row.end_date, row.is_st, row.name) for row in rows] == [
            (day1, date(2026, 12, 8), False, "甲"),
            (day3, None, True, "ST甲"),
        ]

        # 同一观测日 15:06 纠正名称：原地更新，不新增第三行
        corrected = await repo.apply_stock_status_history(
            [StockStatusObservation("600030", "*ST甲", True)],
            trade_date=day3,
            previous_trade_date=previous_trading_day(day3),
            source="observed",
            observed_at=INGESTED,
            ingested_at=INGESTED,
        )
        await live.session.commit()
        assert corrected.updated == 1 and corrected.opened == 0
        assert (await live.session.scalar(text("SELECT count(*) FROM dim_stock_status_history"))) == 2
        latest = await live.session.scalar(
            select(StockStatusHistory).where(StockStatusHistory.start_date == day3)
        )
        assert latest.name == "*ST甲"

        # 脱帽：旧 ST 区间关到上一交易日，新区间 is_st=false
        removed = await repo.apply_stock_status_history(
            [StockStatusObservation("600030", "*ST甲", False)],
            trade_date=day4,
            previous_trade_date=previous_trading_day(day4),
            source="observed",
            observed_at=INGESTED,
            ingested_at=INGESTED,
        )
        await live.session.commit()
        assert removed.closed == 1 and removed.opened == 1
        # 点查：day3 落在 ST 区间内 → true；day4 落在新区间 → false
        st_on_day3 = await live.session.scalar(
            select(StockStatusHistory.is_st).where(
                StockStatusHistory.code == "600030",
                StockStatusHistory.start_date <= day3,
                or_(
                    StockStatusHistory.end_date.is_(None),
                    StockStatusHistory.end_date >= day3,
                ),
            )
        )
        st_on_day4 = await live.session.scalar(
            select(StockStatusHistory.is_st).where(
                StockStatusHistory.code == "600030",
                StockStatusHistory.start_date <= day4,
                or_(
                    StockStatusHistory.end_date.is_(None),
                    StockStatusHistory.end_date >= day4,
                ),
            )
        )
        assert st_on_day3 is True
        assert st_on_day4 is False


@pytest.mark.asyncio(loop_scope="session")
async def test_history_skips_unknown_codes() -> None:
    async with LiveSchema() as live:
        repo = SqlSyncRepository(live.session)
        result = await repo.apply_stock_status_history(
            [StockStatusObservation("999999", "不存在", True)],
            trade_date=date(2026, 12, 9),
            previous_trade_date=date(2026, 12, 8),
            source="observed",
            observed_at=INGESTED,
            ingested_at=INGESTED,
        )
        await live.session.commit()
        assert result.skipped_unknown == ("999999",)
        assert (await live.session.scalar(text("SELECT count(*) FROM dim_stock_status_history"))) == 0


# ------------------------------------------------------------------ 用例编排
class _StatusPort:
    def __init__(self, snapshot: SecurityStatusSnapshot | Exception) -> None:
        self._snapshot = snapshot

    async def get_security_status(self) -> SecurityStatusSnapshot:
        if isinstance(self._snapshot, Exception):
            raise self._snapshot
        return self._snapshot


class _StatusRepo:
    def __init__(self, skipped_unknown: tuple[str, ...] = ()) -> None:
        self.calls: list[tuple] = []
        self.commits = 0
        self._skipped_unknown = skipped_unknown

    async def sync_security_status(self, rows, *, complete, as_of_date, ingested_at):
        from app.marketdata.domain.models import SecurityStatusSyncResult

        self.calls.append((list(rows), complete, as_of_date))
        return SecurityStatusSyncResult(
            upstream=len(rows),
            complete=complete,
            updated=1,
            st_set_true=1,
            skipped_unknown=self._skipped_unknown,
            observations=(StockStatusObservation(rows[0].code, rows[0].name, rows[0].is_st),),
        )

    async def apply_stock_status_history(self, observations, **kwargs):
        return StockStatusHistoryResult(bootstrapped=1, opened=1)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_sync_security_status_reports_incomplete_list_and_commits_once() -> None:
    rows = (_master("600040", name="ST甲", is_st=True),)
    repo = _StatusRepo()
    result = await SyncSecurityStatus(
        _StatusPort(SecurityStatusSnapshot(rows=rows, complete=False, upstream_total=300)),
        repo,
    ).execute(trade_date=date(2026, 12, 9))

    assert result.fact["complete"] is False
    assert result.fact["st_set_true"] == 1
    assert result.gap is not None and "不完整" in result.gap
    # 列表被截断是真实失败：不能落成全源失败，按行数不足记（warn）。
    assert result.extra["error_type"] == "insufficient_rows"
    assert repo.calls[0][1] is False
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_sync_security_status_marks_non_universe_codes_as_expected_skip() -> None:
    """178 只不在 securities 主表是常态，不是缺口；标 expected_skip 不落库。"""
    from app.marketdata.domain.gap import EXPECTED_SKIP_GAP_KIND

    rows = (_master("600040", name="ST甲", is_st=True),)
    repo = _StatusRepo(skipped_unknown=("200056", "430037"))
    result = await SyncSecurityStatus(
        _StatusPort(SecurityStatusSnapshot(rows=rows, complete=True)),
        repo,
    ).execute(trade_date=date(2026, 12, 9))

    assert result.gap is not None and "不在 securities" in result.gap
    assert result.extra["gap_kind"] == EXPECTED_SKIP_GAP_KIND
    assert "error_type" not in result.extra


@pytest.mark.asyncio
async def test_sync_security_status_missing_when_upstream_fails_or_empty() -> None:
    failed = await SyncSecurityStatus(
        _StatusPort(DataUnavailable("clist 超时")), _StatusRepo()
    ).execute(trade_date=date(2026, 12, 9))
    assert not failed.ok and "clist 超时" in (failed.gap or "")

    empty = await SyncSecurityStatus(
        _StatusPort(SecurityStatusSnapshot(rows=(), complete=False)), _StatusRepo()
    ).execute(trade_date=date(2026, 12, 9))
    assert not empty.ok


class _HistoryRepo:
    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}

    async def apply_stock_status_history(self, observations, **kwargs):
        self.kwargs = kwargs
        return StockStatusHistoryResult()

    async def commit(self) -> None:  # pragma: no cover - 用例不 commit
        pass


@pytest.mark.asyncio
async def test_sync_history_uses_previous_trading_day_not_minus_one() -> None:
    repo = _HistoryRepo()
    await SyncStockStatusHistory(repo).execute(
        [StockStatusObservation("600050", "甲", True)],
        trade_date=date(2026, 12, 9),
        observed_at=INGESTED,
    )
    assert repo.kwargs["trade_date"] == date(2026, 12, 9)
    assert repo.kwargs["previous_trade_date"] == date(2026, 12, 8)
    assert repo.kwargs["source"] == "observed"


# ------------------------------------------------------------------ 回填 CSV
def test_backfill_csv_parsing_and_conflict_detection(tmp_path: Path) -> None:
    from scripts.backfill_st_history import (
        ExistingInterval,
        find_conflicts,
        read_intervals,
    )

    csv_path = tmp_path / "st.csv"
    csv_path.write_text(
        "code,start_date,end_date,is_st,name,source\n"
        "600000,2025-01-01,2025-12-31,true,ST浦发,manual\n"
        "600001,2025-01-01,,是,*ST甲,manual\n",
        encoding="utf-8",
    )
    rows, errors = read_intervals(csv_path)
    assert errors == []
    assert [(row.code, row.is_st) for row in rows] == [("600000", True), ("600001", True)]

    accepted, conflicts = find_conflicts(
        rows, [ExistingInterval("600000", date(2025, 6, 1), date(2025, 7, 1))]
    )
    assert [row.code for row in accepted] == ["600001"]
    assert len(conflicts) == 1 and "库内" in conflicts[0]

    # 同一 (code, start_date) 视为更正，不算冲突
    accepted2, conflicts2 = find_conflicts(
        rows[:1], [ExistingInterval("600000", date(2025, 1, 1), date(2025, 12, 31))]
    )
    assert [row.code for row in accepted2] == ["600000"]
    assert conflicts2 == []


def test_backfill_csv_rejects_bad_rows(tmp_path: Path) -> None:
    from scripts.backfill_st_history import read_intervals

    csv_path = tmp_path / "bad.csv"
    csv_path.write_text(
        "code,start_date,end_date,is_st,name\n"
        "600000,2025-13-01,,true,甲\n"
        "abc,2025-01-01,,true,乙\n"
        "600002,2025-02-01,2025-01-01,true,丙\n",
        encoding="utf-8",
    )
    rows, errors = read_intervals(csv_path)
    assert rows == []
    assert len(errors) == 3
