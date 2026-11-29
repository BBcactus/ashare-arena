"""`WakeSnapshotPort` 的 PostgreSQL 实现（item 269-A）：**只读库，不打上游**。

五个数据源分属 marketdata / trading / agent 三个域，这里一律用 `table()` 投影 + 裸列名，
不 import 任何域的 ORM——跨域只读的既有约定（见 `app/shared/agent_purge/sql_store.py`、
根 CLAUDE.md §1.1）。

**逐组独立降级**：每组查询包在自己的 savepoint 里，某一组失败只回滚这一组并把原因写进
`gaps`，其余组照常返回。没有 savepoint 的话，一次失败会让整个事务进入 aborted 状态，
后面四组全部连带失败——那就成了「一个索引表没建好，整个唤醒快照消失」。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy import column, func, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.domain.wake_snapshot import (
    POOL_STALE_AFTER_SECONDS,
    POSITION_STALE_AFTER_SECONDS,
    IndexQuote,
    PoolCounts,
    PositionSummary,
    SectorMove,
    WakeSnapshot,
    WatchHit,
    expected_trade_date,
)
from app.marketdata.application.search import INDEX_LABELS
from app.shared.kernel.time import combine_cn, to_cn, trade_date_of

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: 自选异动最多回看几条——prompt 里这一段只值三行，多了就是刷屏
MAX_WATCH_HITS = 3
#: 关注板块同样只留前三个（持仓/自选最集中的行业）
MAX_SECTORS = 3

WATCH_HIT_EVENT = "market.watch_hit"

# -- 跨域只读投影（列名与 docs/data-model.md 一致，不 import 各域 ORM） ------------

_INDEX_KLINE = table(
    "index_kline",
    column("code"),
    column("trade_date"),
    column("close"),
    column("change_pct"),
)
_INTRADAY = table(
    "market_intraday",
    column("trade_date"),
    column("captured_at"),
    column("zt_count"),
    column("zb_count"),
    column("dt_count"),
    column("zb_rate"),
    column("max_board"),
)
_ACCOUNT = table(
    "capital_account",
    column("id"),
    column("owner_agent_id"),
    column("cash"),
    column("frozen_cash"),
    column("archived_at"),
)
_BINDING = table(
    "agent_account_binding",
    column("agent_id"),
    column("account_id"),
    column("revoked_at"),
)
_POSITION = table(
    "oms_position",
    column("account_id"),
    column("code"),
    column("qty_total"),
    column("cost_price"),
    column("last_price"),
    column("updated_at"),
)
_WATCH_ITEM = table(
    "watch_item",
    column("agent_id"),
    column("code"),
    column("expires_at"),
)
_EVENT = table(
    "event",
    column("type"),
    column("payload", JSONB),
    column("as_of"),
)
_SECTOR_MEMBER = table(
    "sector_member",
    column("board_code"),
    column("code"),
)
#: 板块**名称**在 `sector_daily`（`sector_member.board_name` 是空列，别用）
_SECTOR_DAILY = table(
    "sector_daily",
    column("board_code"),
    column("trade_date"),
    column("board_name"),
)
#: 板块**涨跌幅**在 `sector_flow_daily`（`sector_daily` 没有这一列）
_SECTOR_FLOW = table(
    "sector_flow_daily",
    column("board_code"),
    column("trade_date"),
    column("change_pct"),
)


def _agent_account_ids(agent_id: UUID) -> Any:
    """该 agent 能动的账户：直属（`owner_agent_id`）∪ 未撤销的绑定。"""
    owned = (
        select(_ACCOUNT.c.id)
        .where(_ACCOUNT.c.owner_agent_id == agent_id)
        .where(_ACCOUNT.c.archived_at.is_(None))
    )
    bound = (
        select(_BINDING.c.account_id)
        .where(_BINDING.c.agent_id == agent_id)
        .where(_BINDING.c.revoked_at.is_(None))
    )
    return owned.union(bound)


class SqlWakeSnapshotRepository:
    """从库装配一份唤醒快照；每组独立降级，任何异常都不向上抛。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(self, *, agent_id: UUID, now: datetime) -> WakeSnapshot:
        moment = to_cn(now)
        day = trade_date_of(moment)
        expected = expected_trade_date(moment)
        gaps: list[str] = []

        indexes = await self._group(gaps, "indexes", self._indexes, expected)
        pools = await self._group(gaps, "pools", self._pools, moment, expected)
        holdings = await self._group(gaps, "positions", self._positions, agent_id, moment)
        watch_hits = await self._group(gaps, "watch_hits", self._watch_hits, agent_id, day)
        sectors = await self._group(
            gaps,
            "sectors",
            self._sectors,
            agent_id,
            expected,
            holdings[1] if holdings else (),
        )

        return WakeSnapshot(
            as_of=moment,
            trade_date=day,
            indexes=indexes or (),
            pools=pools,
            positions=holdings[0] if holdings else None,
            watch_hits=watch_hits or (),
            sectors=sectors or (),
            gaps=tuple(gaps),
        )

    # -- 逐组降级 --------------------------------------------------------

    async def _group(
        self,
        gaps: list[str],
        name: str,
        loader: Callable[..., Awaitable[T]],
        *args: Any,
    ) -> T | None:
        """跑一组查询；失败只回滚这一组的 savepoint 并记 gap。"""
        try:
            async with self._session.begin_nested():
                return await loader(*args)
        except Exception as exc:
            logger.warning("唤醒快照取数失败 group=%s err=%s", name, exc, exc_info=True)
            gaps.append(f"{name} 取数失败（{type(exc).__name__}）")
            return None

    # -- 指数 ------------------------------------------------------------

    async def _indexes(self, expected: date) -> tuple[IndexQuote, ...]:
        stmt = (
            select(
                _INDEX_KLINE.c.code,
                _INDEX_KLINE.c.trade_date,
                _INDEX_KLINE.c.close,
                _INDEX_KLINE.c.change_pct,
            )
            .where(_INDEX_KLINE.c.code.in_(tuple(INDEX_LABELS)))
            .distinct(_INDEX_KLINE.c.code)
            .order_by(_INDEX_KLINE.c.code, _INDEX_KLINE.c.trade_date.desc())
        )
        rows = (await self._session.execute(stmt)).all()
        quotes = [
            IndexQuote(
                key=code,
                name=INDEX_LABELS.get(code, code),
                price=_dec(close),
                change_pct=_dec(change_pct),
                as_of=trade_date,
                stale=trade_date is None or trade_date < expected,
            )
            for code, trade_date, close, change_pct in rows
        ]
        # 按 INDEX_LABELS 的声明顺序渲染（上证→深证→创业板…），比字典序好读
        order = {key: idx for idx, key in enumerate(INDEX_LABELS)}
        return tuple(sorted(quotes, key=lambda item: order.get(item.key, len(order))))

    # -- 三池家数 --------------------------------------------------------

    async def _pools(self, moment: datetime, expected: date) -> PoolCounts | None:
        stmt = (
            select(
                _INTRADAY.c.trade_date,
                _INTRADAY.c.captured_at,
                _INTRADAY.c.zt_count,
                _INTRADAY.c.zb_count,
                _INTRADAY.c.dt_count,
                _INTRADAY.c.zb_rate,
                _INTRADAY.c.max_board,
            )
            .order_by(_INTRADAY.c.captured_at.desc())
            .limit(1)
        )
        row = (await self._session.execute(stmt)).first()
        if row is None:
            return None
        trade_date, captured_at, zt, zb, dt, zb_rate, max_board = row
        # 盘中「陈旧」= 拍得比两拍前还早；跨日当然是陈旧（那已经是上一交易日的家数）
        age = (moment - to_cn(captured_at)).total_seconds()
        return PoolCounts(
            trade_date=trade_date,
            captured_at=captured_at,
            limit_up_count=zt,
            broken_board_count=zb,
            limit_down_count=dt,
            broken_board_rate=_dec(zb_rate),
            max_board=max_board,
            stale=trade_date < expected or age > POOL_STALE_AFTER_SECONDS,
        )

    # -- 持仓汇总 --------------------------------------------------------

    async def _positions(
        self, agent_id: UUID, moment: datetime
    ) -> tuple[PositionSummary, tuple[str, ...]]:
        """返回 (汇总, 持仓代码)。

        查询成功但一只都没有时返回 `count=0` 的汇总，**不是 `None`**——「空仓」是事实，
        `None` 留给「查询失败」（`_group` 那条路）；两者混在一起 agent 就分不清
        「我没仓位」和「快照没采到」。
        """
        accounts = _agent_account_ids(agent_id)
        pos_stmt = (
            select(
                _POSITION.c.code,
                _POSITION.c.qty_total,
                _POSITION.c.cost_price,
                _POSITION.c.last_price,
                _POSITION.c.updated_at,
            )
            .where(_POSITION.c.account_id.in_(accounts))
            .where(_POSITION.c.qty_total > 0)
        )
        rows = (await self._session.execute(pos_stmt)).all()
        if not rows:
            return (
                PositionSummary(
                    count=0,
                    market_value=Decimal(0),
                    unrealized_pnl=Decimal(0),
                    weight=None,
                    as_of=None,
                    stale=False,
                ),
                (),
            )

        cash_stmt = select(
            func.coalesce(func.sum(_ACCOUNT.c.cash + _ACCOUNT.c.frozen_cash), 0)
        ).where(_ACCOUNT.c.id.in_(accounts))
        cash = _dec((await self._session.execute(cash_stmt)).scalar()) or Decimal(0)

        market_value = Decimal(0)
        cost = Decimal(0)
        latest: datetime | None = None
        codes: list[str] = []
        for code, qty, cost_price, last_price, updated_at in rows:
            codes.append(code)
            qty_dec = Decimal(qty)
            market_value += qty_dec * (_dec(last_price) or Decimal(0))
            cost += qty_dec * (_dec(cost_price) or Decimal(0))
            if latest is None or updated_at > latest:
                latest = updated_at

        equity = market_value + cash
        stale = (
            latest is None
            or (moment - to_cn(latest)).total_seconds() > POSITION_STALE_AFTER_SECONDS
        )
        return (
            PositionSummary(
                count=len(rows),
                market_value=market_value,
                unrealized_pnl=market_value - cost,
                weight=market_value / equity if equity > 0 else None,
                as_of=latest,
                stale=stale,
            ),
            tuple(codes),
        )

    # -- 自选异动 --------------------------------------------------------

    async def _watch_hits(self, agent_id: UUID, day: date) -> tuple[WatchHit, ...]:
        stmt = (
            select(_EVENT.c.payload, _EVENT.c.as_of)
            .where(_EVENT.c.type == WATCH_HIT_EVENT)
            .where(_EVENT.c.as_of >= combine_cn(day, time.min))
            .where(_EVENT.c.payload["agent_id"].astext == str(agent_id))
            .order_by(_EVENT.c.as_of.desc())
            .limit(MAX_WATCH_HITS)
        )
        rows = (await self._session.execute(stmt)).all()
        hits: list[WatchHit] = []
        for payload, as_of in rows:
            data = payload or {}
            code = str(data.get("code") or "")
            if not code:
                continue
            hits.append(
                WatchHit(
                    code=code,
                    name=str(data.get("name") or code),
                    subject_kind=str(data.get("subject_kind") or "stock"),
                    trigger=str(data.get("trigger") or ""),
                    change_pct=_dec(data.get("change_pct")),
                    as_of=as_of,
                )
            )
        return tuple(hits)

    # -- 关注板块 --------------------------------------------------------

    async def _sectors(
        self, agent_id: UUID, expected: date, position_codes: tuple[str, ...]
    ) -> tuple[SectorMove, ...]:
        """持仓 + 自选所属行业里**最集中**的几个板块，取它们最新一天的涨跌。"""
        watched = (
            await self._session.execute(
                select(_WATCH_ITEM.c.code)
                .where(_WATCH_ITEM.c.agent_id == agent_id)
                .where(
                    _WATCH_ITEM.c.expires_at.is_(None)
                    | (_WATCH_ITEM.c.expires_at > func.now())
                )
            )
        ).all()
        codes = sorted({*position_codes, *(row[0] for row in watched)})
        if not codes:
            return ()

        member_stmt = (
            select(_SECTOR_MEMBER.c.board_code, func.count().label("hits"))
            .where(_SECTOR_MEMBER.c.code.in_(codes))
            .group_by(_SECTOR_MEMBER.c.board_code)
            .order_by(func.count().desc(), _SECTOR_MEMBER.c.board_code)
            .limit(MAX_SECTORS)
        )
        members = (await self._session.execute(member_stmt)).all()
        if not members:
            return ()
        boards = tuple(board_code for board_code, _ in members)

        # 名称和涨跌幅分居两表：`sector_daily.board_name` + `sector_flow_daily.change_pct`。
        # 各取每板块最新一天（`sector_daily` 每天可能有行业/概念两行，DISTINCT ON 取最晚）。
        name_stmt = (
            select(_SECTOR_DAILY.c.board_code, _SECTOR_DAILY.c.board_name)
            .where(_SECTOR_DAILY.c.board_code.in_(boards))
            .distinct(_SECTOR_DAILY.c.board_code)
            .order_by(_SECTOR_DAILY.c.board_code, _SECTOR_DAILY.c.trade_date.desc())
        )
        names = {
            board_code: name
            for board_code, name in (await self._session.execute(name_stmt)).all()
            if name
        }

        flow_stmt = (
            select(
                _SECTOR_FLOW.c.board_code,
                _SECTOR_FLOW.c.trade_date,
                _SECTOR_FLOW.c.change_pct,
            )
            .where(_SECTOR_FLOW.c.board_code.in_(boards))
            .distinct(_SECTOR_FLOW.c.board_code)
            .order_by(_SECTOR_FLOW.c.board_code, _SECTOR_FLOW.c.trade_date.desc())
        )
        flows = (await self._session.execute(flow_stmt)).all()
        # 按成员集中度顺序渲染（与 members 一致），别按 board_code 字典序
        order = {board_code: idx for idx, (board_code, _) in enumerate(members)}
        moves = [
            SectorMove(
                board_code=board_code,
                board_name=names.get(board_code) or board_code,
                change_pct=_dec(change_pct),
                as_of=trade_date,
                stale=trade_date is None or trade_date < expected,
            )
            for board_code, trade_date, change_pct in flows
        ]
        return tuple(sorted(moves, key=lambda item: order.get(item.board_code, len(order))))


def _dec(value: Any) -> Decimal | None:
    """DB / 事件 payload 的数值统一转 `Decimal`；`None` 保持 `None`（不折成 0）。"""
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
