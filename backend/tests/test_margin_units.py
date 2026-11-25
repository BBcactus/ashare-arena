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

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.marketdata.application.sync_daily_tables import SyncMarginTrade
from app.marketdata.domain.models import (
    MARGIN_YUAN_FLOOR,
    MarginTradeRow,
    margin_amounts_look_yuan,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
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


async def test_repository_choke_point_rejects_yi_amounts() -> None:
    # 构造只用到 _session 之前的守卫：任何绕过 SyncMarginTrade 的写入也拒
    repo = SqlSyncRepository(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="两融金额数量级"):
        await repo.upsert_margin_trade(_row(YI_AMOUNTS), ingested_at=INGESTED_AT)


# ------------------------------------------------------------ 一次性脚本判据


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
