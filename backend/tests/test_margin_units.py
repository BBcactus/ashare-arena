"""两融金额单位口径（item 155）：量级判据 / 写入守卫 / 一次性脚本 / 真库不变量。

契约是**元**（`docs/data-model.md` §margin_trade_daily）。2026-11-19 的旧 importer 把
9 行**亿元**值写进了历史表；读侧只取最新一行，所以页面看不出问题——这里把「单位混用」
钉在三处：

1. 量级判据本身（`margin_amounts_look_yuan`）对亿元 / 元 / 全 NULL 的判定；
2. 写入路径：上游给亿元时 `SyncMarginTrade` 报 gap 不落库，仓储收口点直接拒写；
3. 真库不变量：整张两融表（含读侧会取到的行）不允许存在亿元量级的金额。

第 3 组需要真库里有行，连不上就 skip（与 `tests/conftest.py` 同口径）；并标了
`@pytest.mark.env_data`，CI 空库时由 conftest 的 collection hook 带原因 skip。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.marketdata.application.sync_daily_tables import SyncMarginTrade
from app.marketdata.domain.models import (
    MARGIN_YUAN_FLOOR,
    MarginTradeRow,
    margin_amounts_look_yuan,
)
from app.marketdata.infrastructure.models import MarginTradeDaily
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from scripts.fix_margin_history_units import MARGIN_TABLES, YI, plan_margin_fix

DAY = date(2026, 11, 18)
#: 11-18 的亿元行（真实历史值）
YI_AMOUNTS = (Decimal("21453.17"), Decimal("21160.68"), Decimal("292.49"))
#: 11-23 的元行（真实新值）
YUAN_AMOUNTS = (
    Decimal("2171134719502.00"),
    Decimal("2141938042612.00"),
    Decimal("29196676890.00"),
)
INGESTED_AT = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)


class _MarginPort:
    def __init__(self, rows: list[MarginTradeRow]) -> None:
        self._rows = rows

    async def get_margin_trades(self, days: int = 5):
        return list(self._rows)


class _Repo:
    def __init__(self) -> None:
        self.written: list[MarginTradeRow] = []
        self.commits = 0

    async def upsert_margin_trade(self, row, *, ingested_at):
        self.written.append(row)
        return 1

    async def commit(self) -> None:
        self.commits += 1


def _row(amounts: tuple[Decimal, Decimal, Decimal], *, day: date = DAY) -> MarginTradeRow:
    return MarginTradeRow(
        trade_date=day,
        margin_balance=amounts[0],
        margin_finance=amounts[1],
        margin_securities=amounts[2],
    )


# ------------------------------------------------------------ 量级判据


def test_yuan_row_passes_and_yi_row_fails() -> None:
    assert margin_amounts_look_yuan(*YUAN_AMOUNTS)
    assert not margin_amounts_look_yuan(*YI_AMOUNTS)
    # 三列差 8 个数量级，混一行也要挡住
    assert not margin_amounts_look_yuan(YUAN_AMOUNTS[0], YI_AMOUNTS[1], None)


def test_null_amounts_are_not_a_unit_problem() -> None:
    # 11-09 三列全 NULL：没有值可换算，不是「亿元混进元」
    assert margin_amounts_look_yuan(None, None, None)
    assert margin_amounts_look_yuan(YUAN_AMOUNTS[0], None, None)
    assert not margin_amounts_look_yuan(None, YI_AMOUNTS[1], None)


def test_floor_sits_between_the_two_magnitudes() -> None:
    assert Decimal(20000) < MARGIN_YUAN_FLOOR < Decimal(2_000_000_000_000)


# ------------------------------------------------------------ 写入口守卫


async def test_sync_rejects_yi_amounts_as_gap_not_write() -> None:
    repo = _Repo()
    result = await SyncMarginTrade(_MarginPort([_row(YI_AMOUNTS)]), repo).execute()
    assert result.fact is None
    assert "数量级" in (result.gap or "")
    assert "亿元" in (result.gap or "")
    assert repo.written == []
    assert repo.commits == 0


async def test_sync_writes_yuan_row() -> None:
    repo = _Repo()
    result = await SyncMarginTrade(_MarginPort([_row(YUAN_AMOUNTS)]), repo).execute()
    assert result.fact is not None
    assert result.fact["written"] == 1
    assert repo.written[0].margin_balance == YUAN_AMOUNTS[0]


async def test_sync_dedupes_duplicate_trade_dates_in_window() -> None:
    """上游偶发同日重复行：按 trade_date 去重（保留最后一条），每天只写一次。"""
    older = _row(tuple(value - 1 for value in YUAN_AMOUNTS))
    newer = _row(YUAN_AMOUNTS)
    prior_day = _row(
        (Decimal("2000000000000.00"), Decimal("1900000000000.00"), Decimal("28000000000.00")),
        day=date(2026, 11, 17),
    )
    repo = _Repo()
    result = await SyncMarginTrade(
        _MarginPort([older, prior_day, newer]), repo  # DAY 出现两次，后者更新
    ).execute()

    assert result.fact is not None
    assert [row.trade_date for row in repo.written] == [date(2026, 11, 17), DAY]
    written_today = next(row for row in repo.written if row.trade_date == DAY)
    assert written_today.margin_balance == YUAN_AMOUNTS[0]
    assert result.fact["fetched"] == 2  # 去重后的窗口行数
    assert result.fact["written"] == 2


async def test_repository_choke_point_rejects_yi_amounts() -> None:
    # 构造只用到 _session 之前的守卫：任何绕过 SyncMarginTrade 的写入也拒
    repo = SqlSyncRepository(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="两融金额数量级"):
        await repo.upsert_margin_trade(_row(YI_AMOUNTS), ingested_at=INGESTED_AT)


# ------------------------------------------------------------ 一次性脚本判据


def test_margin_upsert_keeps_old_amounts_when_new_value_is_null():
    """窗口内重写历史行：上游某天金额返回 NULL 时不能把库内已有金额清空。"""
    from sqlalchemy.dialects import postgresql

    class _Session:
        def __init__(self) -> None:
            self.stmts = []

        async def execute(self, stmt):
            self.stmts.append(stmt)

    session = _Session()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]
    null_row = MarginTradeRow(
        trade_date=DAY, margin_balance=None, margin_finance=None, margin_securities=None
    )
    asyncio.run(repo.upsert_margin_trade(null_row, ingested_at=INGESTED_AT))
    compiled = session.stmts[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    params = compiled.params

    # 冲突时 update 每一列都是 COALESCE(excluded, 旧值)，不是直接覆盖成 NULL
    update_clause = sql.split("ON CONFLICT", 1)[1]
    for column in ("margin_balance", "margin_finance", "margin_securities"):
        assert (
            f"{column} = coalesce(excluded.{column}, margin_trade_daily.{column})"
            in update_clause
        )
    # NULL 值本身会写进 insert 参数，由 COALESCE 回落到旧值
    assert any(value is None for value in params.values())


PROBE_DAY = date(1998, 12, 31)  # 远早于真实数据，清理时按它精确删除


@pytest.mark.asyncio(loop_scope="session")
async def test_margin_upsert_roundtrip_preserves_old_amounts_on_null():
    """真库回放：旧行三列有值 → 新行全 NULL 保留旧值 → 新行有值正常覆盖，日期不串行。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    async def _cleanup() -> None:
        async with session_scope() as session:
            await session.execute(
                delete(MarginTradeDaily).where(MarginTradeDaily.trade_date == PROBE_DAY)
            )
            await session.commit()

    async def _stored():
        async with session_scope() as session:
            row = (
                await session.execute(
                    select(MarginTradeDaily).where(
                        MarginTradeDaily.trade_date == PROBE_DAY
                    )
                )
            ).scalar_one()
            return (
                row.trade_date,
                row.margin_balance,
                row.margin_finance,
                row.margin_securities,
            )

    await _cleanup()
    try:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_margin_trade(_row(YUAN_AMOUNTS, day=PROBE_DAY), ingested_at=INGESTED_AT)
            await session.commit()

        # 上游某天金额返回 NULL：库内已有金额必须保留，不能被清空
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_margin_trade(
                MarginTradeRow(
                    trade_date=PROBE_DAY,
                    margin_balance=None,
                    margin_finance=None,
                    margin_securities=None,
                ),
                ingested_at=INGESTED_AT,
            )
            await session.commit()
        assert await _stored() == (PROBE_DAY, *YUAN_AMOUNTS)

        # 新行有值：正常覆盖，且仍然落在同一天（trade_date 不串行）
        newer = tuple(value + Decimal(1000) for value in YUAN_AMOUNTS)
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await repo.upsert_margin_trade(_row(newer, day=PROBE_DAY), ingested_at=INGESTED_AT)
            await session.commit()
        assert await _stored() == (PROBE_DAY, *newer)
    finally:
        await _cleanup()


def test_plan_converts_only_yi_rows_and_is_idempotent() -> None:
    rows = [
        (date(2026, 11, 9), None, None, None),  # 全 NULL：不动
        (DAY, *YI_AMOUNTS),  # 亿元：换算
        (date(2026, 11, 23), *YUAN_AMOUNTS),  # 元：不动
    ]
    pending, already, suspect = plan_margin_fix(rows)
    assert [item[0] for item in pending] == [DAY]
    assert pending[0][2] == tuple(value * YI for value in YI_AMOUNTS)
    assert already == [date(2026, 11, 9), date(2026, 11, 23)]
    assert suspect == []

    # 幂等：把换算后的行再喂进去，没有待改行
    converted = [(DAY, *pending[0][2])]
    pending_again, _already, _suspect = plan_margin_fix(converted)
    assert pending_again == []


def test_plan_reports_ambiguous_amounts_instead_of_touching_them() -> None:
    rows = [
        (DAY, Decimal(0), Decimal(0), Decimal(0)),
        (date(2026, 11, 23), Decimal(2_000_000_000_000_000), None, None),
    ]
    pending, already, suspect = plan_margin_fix(rows)
    assert pending == []
    assert already == []
    assert [item[0] for item in suspect] == [DAY, date(2026, 11, 23)]


# ------------------------------------------------------------ 真库不变量


@pytest.mark.env_data
async def test_live_margin_table_has_no_yi_rows() -> None:
    """整张两融表都不许有亿元量级的金额（读侧只取最新一行，这里连历史行一起断言）。

    依赖真库里有行：CI 空库（`alembic upgrade head` 后无数据）下没有行可验，由
    `tests/conftest.py` 的 `pytest_collection_modifyitems` 按 `env_data` 标记 skip。
    """
    from app.core.config import settings

    engine = create_async_engine(settings.database_url)
    try:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("select 1"))
                table = None
                for name in MARGIN_TABLES:
                    found = await conn.scalar(
                        text("select to_regclass(:name)"), {"name": name}
                    )
                    if found is not None:
                        table = name
                        break
                if table is None:
                    pytest.skip("两融表不存在（迁移未落地？）")
                columns = "trade_date, margin_balance, margin_finance, margin_securities"
                result = await conn.execute(
                    text(f"select {columns} from {table} order by trade_date")
                )
                rows = [tuple(row) for row in result.all()]
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")
    finally:
        await engine.dispose()

    pending, _already, suspect = plan_margin_fix(rows)
    assert pending == [], f"{table} 里仍有亿元行：{[item[0] for item in pending]}"
    assert suspect == [], f"{table} 里有可疑金额：{suspect}"
    assert rows, f"{table} 没有行，无法验证口径"
