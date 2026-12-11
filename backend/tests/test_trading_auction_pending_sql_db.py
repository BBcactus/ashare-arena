"""item 106：竞价池查询的谓词写法契约——裸列必须与部分索引谓词逐字一致。

背景：`ix_oms_order_auction_pending`（迁移 20261279）的谓词是裸列 `WHERE
auction_pending`。PG 用部分索引要求查询谓词与索引谓词**表达式一致**：
`.is_(True)` 渲染成 `auction_pending IS true`，planner 证明不了等价，查询用不上
该索引——330k 行实测退化到 status 索引扫 3 万行再 Filter（changelog item 106 的
EXPLAIN 取证）。行为上两种写法行集相同（列 `NOT NULL DEFAULT false`，三值逻辑下
WHERE 语境等价），所以**功能差异测不出来**，这里直接守 SQL 渲染文本；真库部分只
验裸列写法的行集与清理语义正确。

为什么只测这两条仓储方法：全仓只有它们按 `auction_pending` 做 SQL 过滤
（`app/trading/infrastructure/sql_repository.py` 的 list/clear，09:25 结算与
09:30 兜底共用），其余路径是 ORM 属性读写，不经该索引。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.shared.kernel.time import CN_TZ
from app.trading.infrastructure.sql_repository import SqlTradingRepository

# 本仓库 pytest asyncio_mode=auto、默认 loop_scope=session，无需 module 级 mark；
# 标了反而给同步的渲染守卫用例刷 PytestWarning。

# 远期交易日：clear_auction_pending 只有下界没有上界，用 2099 年可把作用范围
# 严格限定在本用例自造的行内，不误清共享测试库里其它用例的当日竞价单。
DAY = datetime(2099, 1, 6, tzinfo=CN_TZ)
SINCE = DAY
BEFORE = DAY + timedelta(hours=9, minutes=25)


class _CaptureStop(Exception):
    pass


class _CapturingSession:
    """只截获语句不执行：拿仓储方法渲染出的**生产 SQL 文本**。"""

    def __init__(self) -> None:
        self.stmts: list = []

    async def execute(self, stmt, *args, **kwargs):
        self.stmts.append(stmt)
        raise _CaptureStop


def _captured_sql(build) -> str:
    repo = SqlTradingRepository.__new__(SqlTradingRepository)
    session = _CapturingSession()
    repo.session = session  # type: ignore[assignment]

    async def run() -> None:
        with suppress(_CaptureStop):
            await build(repo)

    asyncio.run(run())
    assert session.stmts, "仓储方法未构造任何语句"
    return str(
        session.stmts[0].compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _assert_bare_predicate(sql: str) -> None:
    low = " ".join(sql.lower().split())
    assert "oms_order.auction_pending and" in low, (
        f"布尔谓词不是裸列（回退 .is_(True)/= true 会丢部分索引）：{sql}"
    )
    assert "auction_pending is" not in low, f"渲染出 IS 写法：{sql}"
    assert "auction_pending =" not in low, f"渲染出 = 写法：{sql}"


def test_list_auction_pending_orders_renders_bare_predicate() -> None:
    sql = _captured_sql(
        lambda repo: repo.list_auction_pending_orders(since=SINCE, before=BEFORE)
    )
    _assert_bare_predicate(sql)


def test_clear_auction_pending_renders_bare_predicate() -> None:
    sql = _captured_sql(lambda repo: repo.clear_auction_pending(since=SINCE))
    _assert_bare_predicate(sql)
    assert "update oms_order set auction_pending=false" in " ".join(sql.lower().split())


@asynccontextmanager
async def _temp_repo() -> AsyncIterator[tuple[SqlTradingRepository, uuid.UUID]]:
    """自建 engine/session（同 `test_execution_chain_repo` 口径），临时账户自清。"""
    engine = create_async_engine(get_settings().database_url)
    session_factory = async_sessionmaker(
        engine, expire_on_commit=False, autoflush=False
    )
    try:
        async with session_factory() as session:
            await session.execute(text("select 1 from capital_account limit 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        await engine.dispose()
        pytest.skip(f"竞价池仓储用例需要真库：{exc}")

    account_id: uuid.UUID | None = None
    try:
        async with session_factory() as session:
            account_id = (
                await session.execute(
                    text(
                        "insert into capital_account (principal_id, name, cash) "
                        "values (:pid, :name, 100000.00) returning id"
                    ),
                    {"pid": uuid.uuid4(), "name": f"fix106-{uuid.uuid4().hex[:8]}"},
                )
            ).scalar_one()
            await session.commit()
            yield SqlTradingRepository(session), account_id
    finally:
        async with session_factory() as session:
            if account_id is not None:
                await session.execute(
                    text("delete from oms_order where account_id = :aid"),
                    {"aid": account_id},
                )
                await session.execute(
                    text("delete from capital_account where id = :aid"),
                    {"aid": account_id},
                )
            await session.commit()
        await engine.dispose()


async def _insert_order(
    session,
    *,
    account_id: uuid.UUID,
    code: str,
    status: str,
    submitted_at: datetime,
    auction_pending: bool,
) -> int:
    oid = (
        await session.execute(
            text(
                "insert into oms_order (account_id, code, side, price, qty, status,"
                " submitted_at, auction_pending)"
                " values (:aid, :code, 'buy', 10.00, 100, :status, :ts, :pend)"
                " returning id"
            ),
            {
                "aid": account_id,
                "code": code,
                "status": status,
                "ts": submitted_at,
                "pend": auction_pending,
            },
        )
    ).scalar_one()
    return int(oid)


async def test_list_and_clear_hit_expected_rows_on_real_db() -> None:
    """裸列写法在真库上行集正确：命中竞价池，排除 false / 终态 / 窗口外。"""
    async with _temp_repo() as (repo, aid):
        session = repo.session
        hit1 = await _insert_order(
            session, account_id=aid, code="600001",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=16),
            auction_pending=True,
        )
        hit2 = await _insert_order(
            session, account_id=aid, code="600002",
            status="partial", submitted_at=DAY + timedelta(hours=9, minutes=20),
            auction_pending=True,
        )
        miss_flag = await _insert_order(
            session, account_id=aid, code="600003",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=17),
            auction_pending=False,
        )
        miss_status = await _insert_order(
            session, account_id=aid, code="600004",
            status="filled", submitted_at=DAY + timedelta(hours=9, minutes=18),
            auction_pending=True,
        )
        in_window_late = await _insert_order(
            session, account_id=aid, code="600005",
            status="submitted", submitted_at=DAY + timedelta(hours=9, minutes=30),
            auction_pending=True,
        )
        await session.commit()

        orders = await repo.list_auction_pending_orders(since=SINCE, before=BEFORE)
        ids = {o.id for o in orders}
        assert {hit1, hit2} <= ids, "竞价池单必须命中（submitted 与 partial 都要）"
        assert not ids & {miss_flag, miss_status, in_window_late}, (
            "false / 终态 / 09:25 之后的单不应命中"
        )
        # ORDER BY submitted_at, id 的时序不能被谓词改写打乱
        mine = [o.id for o in orders if o.id in {hit1, hit2}]
        assert mine == [hit1, hit2]

        cleared = await repo.clear_auction_pending(since=SINCE)
        # 兜底清理没有 09:25 上界：hit1/hit2 与窗口外的 in_window_late 都要清掉，
        # 终态行（miss_status）不动——status 过滤是清理的业务边界。
        assert cleared >= 3, f"兜底清理应覆盖三张在途竞价单，实际 {cleared}"
        flags: dict[int, bool] = dict(
            (
                await session.execute(
                    text(
                        "select id, auction_pending from oms_order"
                        " where id = any(:ids)"
                    ),
                    {"ids": [hit1, hit2, miss_status, in_window_late]},
                )
            ).all()
        )
        assert flags[hit1] is False and flags[hit2] is False
        assert flags[in_window_late] is False
        assert flags[miss_status] is True, "终态行不应被清理改动"
        await session.commit()
