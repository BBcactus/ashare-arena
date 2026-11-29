"""日历真库回归：UUID 主键上的 `int()` 转换会把查询打成 `uuid = bigint`（500）。

2026-11-30 owner 实测 agent 详情页「今天」卡与月历都报 `ProgrammingError`：
`identity_uuid` 迁移把 `agent.id` / `capital_account.id` / `account_equity_daily.account_id`
换成 uuid 后，`SqlCalendarRepository` 里两处 `int(row)` 把 UUID 压成 128 位整数
（Python 3.12 的 `uuid.UUID` 有 `__int__`，`int(uuid)` 不报错），绑参时 SQLAlchemy
按整数编成 `$n::BIGINT`，PostgreSQL 直接抛 `operator does not exist: uuid = bigint`。

假表用例（`test_calendar_view.py` / `test_equity_daily.py`）用的是 int 主键替身，
压根碰不到列的 uuid 类型，所以这类回归必须打真库。这里只断言两件事：
1. `account_ids_of_agents` 原样返回 UUID（不是 int）；
2. 走完整 `GetCalendar` 不抛错，agent 名字与两个交易日的 pnl 都真的接上了。

DB 不可用时整个文件 skip（与 `conftest.api_client`、`test_agent_delete_db.py` 同口径）。
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, time
from typing import NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.calendar import GetCalendar
from app.agent.infrastructure.calendar_repository import SqlCalendarRepository
from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ, now_cn, to_cn

module_loop = pytest.mark.asyncio(loop_scope="session")


class TempCalendarRows(NamedTuple):
    """一次用例造的临时数据：teardown 靠这些 id 清干净。"""

    agent_id: UUID
    agent_name: str
    principal_id: UUID
    account_id: UUID
    day: date
    prev_day: date


async def _spawn() -> TempCalendarRows:
    """造一个 agent + 账户 + 绑定 + 两日权益快照 + 一条议程（日历要显示的事）。"""
    tag = f"cal-uuid-{uuid.uuid4().hex[:10]}"
    # 固定用「上一交易日」：它一定早于今天，pnl 分支才会真的算（今天可能还没快照）
    day = previous_trading_day(to_cn(now_cn()).date())
    prev_day = previous_trading_day(day)
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace) "
                    "VALUES (:pid, :name, '稳健打板手', :ns) RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        account_id = (
            await session.execute(
                text(
                    "INSERT INTO capital_account (principal_id, name, source) "
                    "VALUES (:pid, :name, 'personal') RETURNING id"
                ),
                {"pid": principal_id, "name": tag},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO agent_account_binding (agent_id, account_id) "
                "VALUES (:aid, :acc)"
            ),
            {"aid": agent_id, "acc": account_id},
        )
        for trade_date, equity in ((prev_day, "100000.00"), (day, "103000.00")):
            await session.execute(
                text(
                    "INSERT INTO account_equity_daily "
                    "(account_id, trade_date, equity_close, cash_close, net_flow) "
                    "VALUES (:acc, :d, :eq, :eq, 0.00)"
                ),
                {"acc": account_id, "d": trade_date, "eq": equity},
            )
        # 北京当日 10:00 的议程：落进 [day, day] 区间，用来验证 agent_name 接上了
        # （asyncpg 只认 datetime，不认字符串）
        due_at = datetime.combine(day, time(10, 0), tzinfo=CN_TZ)
        await session.execute(
            text(
                "INSERT INTO agenda_item (agent_id, kind, question, due_at) "
                "VALUES (:aid, 'review', :q, :due)"
            ),
            {"aid": agent_id, "q": f"{tag} 收盘复盘", "due": due_at},
        )
    return TempCalendarRows(
        agent_id=agent_id,
        agent_name=tag,
        principal_id=principal_id,
        account_id=account_id,
        day=day,
        prev_day=prev_day,
    )


async def _cleanup(temp: TempCalendarRows) -> None:
    """按 FK 顺序清：权益 → 绑定 → 账户 → 议程 → agent → principal。"""
    async with session_scope() as session:
        params = {"aid": temp.agent_id, "pid": temp.principal_id, "acc": temp.account_id}
        for sql in (
            "DELETE FROM account_equity_daily WHERE account_id = :acc",
            "DELETE FROM agent_account_binding WHERE agent_id = :aid",
            "DELETE FROM capital_account WHERE id = :acc",
            "DELETE FROM agenda_item WHERE agent_id = :aid",
            "DELETE FROM agent WHERE id = :aid",
            "DELETE FROM principal WHERE id = :pid",
        ):
            await session.execute(text(sql), params)


@pytest_asyncio.fixture(loop_scope="session")
async def calendar_rows():
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"日历 UUID 真库回归需要 backend/.env 的 DATABASE_URL：{exc}")
    temp = await _spawn()
    try:
        yield temp
    finally:
        await _cleanup(temp)


@module_loop
async def test_account_ids_are_uuids_not_ints(calendar_rows: TempCalendarRows):
    """根因钉死：账户 id 必须以 UUID 出仓储，转 int 就会被编成 `::BIGINT`。"""
    async with session_scope() as session:
        repo = SqlCalendarRepository(session)
        account_ids = await repo.account_ids_of_agents([calendar_rows.agent_id])

    assert account_ids == [calendar_rows.account_id]
    assert all(isinstance(account_id, UUID) for account_id in account_ids)


@module_loop
async def test_calendar_pnl_and_agent_name_resolved(calendar_rows: TempCalendarRows):
    """整条链路不抛错，且名字/两个交易日的权益真接上了（不是静默变空）。"""
    async with session_scope() as session:
        repo = SqlCalendarRepository(session)
        result = await GetCalendar(repo, repo).execute(
            [calendar_rows.agent_id], start=calendar_rows.day, end=calendar_rows.day
        )

    day = result.fact["days"][0]
    assert day["date"] == calendar_rows.day.isoformat()
    assert day["entries"], "议程没进日历"
    # 修复前 `_agent_names` 用 int 键，`names.get(uuid)` 恒 miss，名字静默成空串
    assert [entry["agent_name"] for entry in day["entries"]] == [calendar_rows.agent_name]
    # 两个交易日的快照都在 → pnl 有值（100000 → 103000，无出入金）
    assert day["pnl"] is not None
    assert day["pnl"]["amount_net"] == "3000.00"
    assert day["pnl"]["amount_ex_flow"] == "3000.00"
    assert day["pnl"]["pct_net"] == pytest.approx(0.03)
