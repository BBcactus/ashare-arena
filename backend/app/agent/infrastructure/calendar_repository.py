"""日历聚合仓储（adapter）：四张表一次查齐，再交给 application 按天分桶。

**不是** N+1：一天一查在 20 agent × 一个月下会变成 600 次往返。这里每个来源一条
SQL（4 条），区间过滤走各自的 `(agent_id, 时间)` 索引。

`run_record` 在 `shared/events` 域，但它是共享内核（shared），agent 基础设施读它不算
跨域越界——和 `admin_agent_repository.py` 读 identity 的 Agent 表同一个先例。

盈亏那半边（`CalendarEquityPort`）读的是 trading 域的 `agent_account_binding` +
`account_equity_daily`：日历本来就是跨域只读聚合，端口留在 agent/domain 只认值对象
（`EquityPoint`），具体表交给适配器，域层不见 trading 的模型。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.agenda_origin import scheduled_event_type
from app.agent.domain.calendar import (
    CalendarEntry,
    CalendarEntryKind,
    DayStats,
    EquityPoint,
    agenda_entry_kind,
)
from app.agent.infrastructure.models import AgendaItem, Note, Plan
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.identity.infrastructure.models import Agent as AgentRow
from app.shared.events.domain.render import first_sentence, render_event, render_wake
from app.shared.events.infrastructure.models import Event, RunRecord, WakeQueue
from app.shared.kernel.time import combine_cn, to_cn
from app.trading.infrastructure.models import (
    AccountEquityDaily,
    AgentAccountBinding,
    CapitalAccount,
    OmsPosition,
    OmsTrade,
)

#: 人直接下的指令（listener / 对话页），这种唤醒一定是值得上日历的事。
HUMAN_ORIGIN_PREFIX = "human"


def _wake_title(state: str, outcome: str | None, origin: str) -> str:
    """一次唤醒的标题：人指令 > 异常态 > 有产出 > 兜底。

    规则只有一份（`render.render_wake`），日历不再自写一套。
    """
    return render_wake(origin=origin, state=state, outcome=outcome)[0]


class SqlCalendarRepository:
    """`CalendarRepositoryPort` 的实现。只读，不 commit。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def collect_entries(
        self, *, agent_ids: list[UUID], start: datetime, end: datetime
    ) -> list[CalendarEntry]:
        if not agent_ids:
            return []
        names = await self._agent_names(agent_ids)
        entries = [
            *await self._notes(agent_ids, start, end, names),
            *await self._agenda(agent_ids, start, end, names),
            *await self._plans(agent_ids, start, end, names),
            *await self._wakes(agent_ids, start, end, names),
        ]
        entries.sort(key=lambda item: item.at)
        return entries

    async def collect_stats(
        self, *, agent_ids: list[UUID], start: datetime, end: datetime
    ) -> dict[date, DayStats]:
        """按北京日期全量计数。口径见 `CalendarDay.stats` / `DayStats`。

        为什么在适配器里数而不是从 `entries` 推：`runs` 要含**没上日历的 noop 唤醒**，
        而 `entries` 已经被过滤过。这里四张表各一条 SQL，再在 Python 里按北京日期落桶
        （与时区分桶同源，不引 SQL 方言差异）。
        """
        if not agent_ids:
            return {}
        counters: dict[date, dict[str, int]] = defaultdict(
            lambda: {"runs": 0, "notes": 0, "plans": 0, "agenda": 0, "wakes": 0}
        )

        def bump(at: datetime, field: str) -> None:
            counters[to_cn(at).date()][field] += 1

        for row in (
            await self.session.execute(
                select(
                    RunRecord.started_at,
                    RunRecord.state,
                    RunRecord.outcome,
                    RunRecord.origin,
                ).where(
                    RunRecord.agent_id.in_(agent_ids),
                    RunRecord.started_at >= start,
                    RunRecord.started_at < end,
                )
            )
        ).all():
            bump(row.started_at, "runs")
            # 与 `_wakes` 同一过滤：有产出 / 异常态 / 人指令才上日历
            if (
                str(row.state) != "ok"
                or row.outcome == "acted"
                or str(row.origin).lower().startswith(HUMAN_ORIGIN_PREFIX)
            ):
                bump(row.started_at, "wakes")

        for row in (
            await self.session.execute(
                select(Note.created_at).where(
                    Note.agent_id.in_(agent_ids),
                    Note.created_at >= start,
                    Note.created_at < end,
                )
            )
        ).all():
            bump(row.created_at, "notes")

        for row in (
            await self.session.execute(
                select(Plan.created_at, Plan.expiry).where(
                    Plan.agent_id.in_(agent_ids),
                    or_(
                        and_(Plan.created_at >= start, Plan.created_at < end),
                        and_(Plan.expiry >= start, Plan.expiry < end),
                    ),
                )
            )
        ).all():
            if start <= row.created_at < end:
                bump(row.created_at, "plans")
            if row.expiry is not None and start <= row.expiry < end:
                bump(row.expiry, "plans")

        for row in (
            await self.session.execute(
                select(AgendaItem.due_at, AgendaItem.created_by).where(
                    AgendaItem.agent_id.in_(agent_ids),
                    AgendaItem.due_at >= start,
                    AgendaItem.due_at < end,
                )
            )
        ).all():
            kind = agenda_entry_kind(str(row.created_by))
            if kind is CalendarEntryKind.OWNER_AGENDA:
                # owner 自己留的事项不进 agent 的产出统计（`agenda` 数的是 agent 自排的
                # 议程）。它照样在 `entries[]` 里，只是不冒充「agent 今天干了什么」。
                continue
            bump(row.due_at, "wakes" if kind is CalendarEntryKind.WAKE else "agenda")

        return {day: DayStats(**counts) for day, counts in counters.items()}

    async def _agent_names(self, agent_ids: list[UUID]) -> dict[UUID, str]:
        rows = (
            await self.session.execute(
                select(AgentRow.id, AgentRow.name).where(AgentRow.id.in_(agent_ids))
            )
        ).all()
        # 键必须原样用 UUID：`agent` 表主键在 identity_uuid 迁移后是 uuid，
        # `names.get(row.agent_id)` 拿 UUID 查，转成 int 会永远查不到（名字静默变空）。
        return {row.id: str(row.name) for row in rows}

    async def _notes(
        self, agent_ids: list[UUID], start: datetime, end: datetime, names: dict[UUID, str]
    ) -> list[CalendarEntry]:
        rows = (
            await self.session.execute(
                select(
                    Note.id, Note.agent_id, Note.subject, Note.claim, Note.evidence, Note.created_at
                ).where(
                    Note.agent_id.in_(agent_ids),
                    Note.created_at >= start,
                    Note.created_at < end,
                )
            )
        ).all()
        return [
            CalendarEntry(
                kind=CalendarEntryKind.NOTE,
                entry_id=f"note:{row.id}",
                agent_id=row.agent_id,
                agent_name=names.get(row.agent_id, ""),
                title=str(row.subject),
                at=row.created_at,
                status=None,
                source="note",
                body=row.claim,
                details={"evidence": row.evidence},
            )
            for row in rows
        ]

    async def _agenda(
        self, agent_ids: list[UUID], start: datetime, end: datetime, names: dict[UUID, str]
    ) -> list[CalendarEntry]:
        rows = (
            await self.session.execute(
                select(
                    AgendaItem.id,
                    AgendaItem.agent_id,
                    AgendaItem.question,
                    AgendaItem.due_at,
                    AgendaItem.status,
                    AgendaItem.created_by,
                    AgendaItem.body,
                    Note.claim.label("result"),
                ).outerjoin(
                    Note,
                    and_(Note.id == AgendaItem.result_note_id, Note.agent_id == AgendaItem.agent_id),
                ).where(
                    AgendaItem.agent_id.in_(agent_ids),
                    AgendaItem.due_at >= start,
                    AgendaItem.due_at < end,
                )
            )
        ).all()
        entries: list[CalendarEntry] = []
        for row in rows:
            created_by = str(row.created_by)
            kind = agenda_entry_kind(created_by)
            event_type = scheduled_event_type(created_by)
            entries.append(
                CalendarEntry(
                    kind=kind,
                    entry_id=f"agenda:{row.id}",
                    agent_id=row.agent_id,
                    agent_name=names.get(row.agent_id, ""),
                    title=(
                        render_event(event_type, {})[0]
                        if event_type is not None
                        else str(row.question)
                    ),
                    at=row.due_at,
                    status=str(row.status),
                    source="agenda_item",
                    created_by=created_by,
                    body=row.body,
                    details={
                        "result": row.result,
                        "origin": created_by,
                        "event_type": event_type,
                        "event_name": render_event(event_type, {})[0] if event_type else None,
                        "event_summary": str(row.question) if event_type else None,
                    },
                )
            )
        return entries

    async def _plans(
        self, agent_ids: list[UUID], start: datetime, end: datetime, names: dict[UUID, str]
    ) -> list[CalendarEntry]:
        rows = (
            await self.session.execute(
                select(
                    Plan.plan_id,
                    Plan.agent_id,
                    Plan.thesis,
                    Plan.status,
                    Plan.created_at,
                    Plan.expiry,
                    Plan.evidence,
                    Plan.triggers,
                    Plan.sizing,
                    Plan.stop,
                    Plan.invalidations,
                ).where(
                    Plan.agent_id.in_(agent_ids),
                    or_(
                        and_(Plan.created_at >= start, Plan.created_at < end),
                        and_(Plan.expiry >= start, Plan.expiry < end),
                    ),
                )
            )
        ).all()
        # Reuse the plan endpoint's audit reader; one batch for the whole range.
        changes = await SqlAgentRepository(self.session).list_plan_status_changes(
            [row.plan_id for row in rows]
        )
        latest = {change.plan_id: change for change in changes}
        entries: list[CalendarEntry] = []
        for row in rows:
            change = latest.get(row.plan_id)
            common = {
                "kind": CalendarEntryKind.PLAN,
                "agent_id": row.agent_id,
                "agent_name": names.get(row.agent_id, ""),
                "status": str(row.status),
                "source": "plan",
                "body": str(row.thesis),
                "details": {
                    "reason": change.reason if change and change.to_status == row.status else None,
                    "evidence": row.evidence,
                    "triggers": row.triggers,
                    "sizing": row.sizing,
                    "stop": row.stop,
                    "invalidations": row.invalidations,
                },
            }
            if start <= row.created_at < end:
                entries.append(
                    CalendarEntry(
                        entry_id=f"plan:{row.plan_id}",
                        title=str(row.thesis),
                        at=row.created_at,
                        **common,
                    )
                )
            if row.expiry is not None and start <= row.expiry < end:
                # 到期也是「这一天发生的事」：只按 created_at 入桶会把它整段丢掉
                entries.append(
                    CalendarEntry(
                        entry_id=f"plan:{row.plan_id}:expiry",
                        title=f"计划到期 · {first_sentence(row.thesis, 32)}",
                        at=row.expiry,
                        **common,
                    )
                )
        return entries

    async def _wakes(
        self, agent_ids: list[UUID], start: datetime, end: datetime, names: dict[UUID, str]
    ) -> list[CalendarEntry]:
        """只取值得上日历的唤醒：有产出 / 异常态 / 人指令，纯 noop 是噪声。"""
        rows = (
            await self.session.execute(
                select(
                    RunRecord.id,
                    RunRecord.agent_id,
                    RunRecord.state,
                    RunRecord.outcome,
                    RunRecord.origin,
                    RunRecord.started_at,
                    RunRecord.session_id,
                    RunRecord.failure_reason,
                ).where(
                    RunRecord.agent_id.in_(agent_ids),
                    RunRecord.started_at >= start,
                    RunRecord.started_at < end,
                    or_(
                        RunRecord.state != "ok",
                        RunRecord.outcome == "acted",
                        RunRecord.origin.like(f"{HUMAN_ORIGIN_PREFIX}%"),
                    ),
                )
            )
        ).all()
        wake_ids = [
            int(row.session_id[5:])
            for row in rows
            if row.session_id.startswith("wake:") and row.session_id[5:].isdigit()
        ]
        event_by_session = {}
        if wake_ids:
            events = (
                await self.session.execute(
                    select(WakeQueue.id, Event.type, Event.payload)
                    .join(Event, Event.id == WakeQueue.event_id)
                    .where(WakeQueue.id.in_(wake_ids), WakeQueue.agent_id.in_(agent_ids))
                )
            ).all()
            event_by_session = {f"wake:{event.id}": event for event in events}
        return [
            CalendarEntry(
                kind=CalendarEntryKind.WAKE,
                entry_id=f"run:{row.id}",
                agent_id=row.agent_id,
                agent_name=names.get(row.agent_id, ""),
                title=_wake_title(str(row.state), row.outcome, str(row.origin)),
                at=row.started_at,
                status=str(row.outcome or row.state),
                source="run_record",
                details={
                    "outcome": row.outcome,
                    "origin": row.origin,
                    "reason": row.failure_reason,
                    **self._wake_event_details(event_by_session.get(row.session_id)),
                },
            )
            for row in rows
        ]

    @staticmethod
    def _wake_event_details(event) -> dict:
        if event is None:
            return {}
        title, summary = render_event(event.type, event.payload)
        return {"event_type": event.type, "event_name": title, "event_summary": summary}

    # ------------------------------------------------ CalendarEquityPort（只读）

    async def account_ids_of_agents(self, agent_ids: list[UUID]) -> list[UUID]:
        """当前有效绑定（`revoked_at IS NULL`）的账户 id，去重升序。"""
        if not agent_ids:
            return []
        rows = (
            await self.session.execute(
                select(AgentAccountBinding.account_id)
                .where(
                    AgentAccountBinding.agent_id.in_(agent_ids),
                    AgentAccountBinding.revoked_at.is_(None),
                )
                .distinct()
                .order_by(AgentAccountBinding.account_id)
            )
        ).scalars().all()
        # 原样返回 UUID：`account_id` 是 uuid 列，`int(uuid)` 会静默变成 128 位整数，
        # 绑参时被编成 `$n::BIGINT`，PG 直接报 `operator does not exist: uuid = bigint`。
        return list(rows)

    async def daily_equity(
        self, account_ids: list[UUID], *, start: date, end: date
    ) -> list[EquityPoint]:
        """`[start, end]` 的日快照；缺的日期不出现（日历据此留白，不填 0）。"""
        if not account_ids:
            return []
        rows = (
            await self.session.execute(
                select(
                    AccountEquityDaily.account_id,
                    AccountEquityDaily.trade_date,
                    AccountEquityDaily.equity_close,
                    AccountEquityDaily.net_flow,
                ).where(
                    AccountEquityDaily.account_id.in_(account_ids),
                    AccountEquityDaily.trade_date >= start,
                    AccountEquityDaily.trade_date <= end,
                )
            )
        ).all()
        return [
            EquityPoint(
                account_id=row.account_id,
                trade_date=row.trade_date,
                equity_close=Decimal(row.equity_close),
                net_flow=Decimal(row.net_flow),
            )
            for row in rows
        ]


    async def portfolio_for_day(self, agent_ids: list[UUID], day: date) -> dict:
        from app.agent.application.calendar import pnl_payload
        from app.agent.application.calendar_portfolio import day_trade_summary, replay_holdings
        from app.marketdata.domain.trading_days import day_flags, previous_trading_day
        from app.marketdata.infrastructure.models import KlineDaily, Security
        from app.shared.kernel.time import now_cn, trade_date_of

        is_trading = day_flags(day, day)[0][1]
        valuation_day = day if is_trading else previous_trading_day(day)
        prior_day = previous_trading_day(valuation_day)
        cutoff = combine_cn(day + timedelta(days=1), time.min)
        account_ids = await self.account_ids_of_agents(agent_ids)
        if not account_ids:
            return {"date": day.isoformat(), "valuation_date": valuation_day.isoformat(), "accounts": [], "gaps": [], "source": "历史成交重放 + 日线收盘价 + 日终权益快照"}
        historical_snapshot = select(AccountEquityDaily.account_id).where(
            AccountEquityDaily.trade_date == valuation_day
        )
        accounts = (await self.session.execute(select(CapitalAccount).where(CapitalAccount.id.in_(account_ids), or_(CapitalAccount.created_at < cutoff, CapitalAccount.id.in_(historical_snapshot))).order_by(CapitalAccount.creation_order))).scalars().all()
        ids = [account.id for account in accounts]
        # 全成交仅用于重放并校验当下库存，不把当前持仓数量放到历史日期。
        trades = (await self.session.execute(select(OmsTrade).where(OmsTrade.account_id.in_(ids)).order_by(OmsTrade.traded_at, OmsTrade.id))).scalars().all()
        holdings, gaps = replay_holdings([trade for trade in trades if trade.traded_at < cutoff])
        all_holdings, _ = replay_holdings(trades)
        day_trades = day_trade_summary(trades, day)
        actual = (await self.session.execute(select(OmsPosition).where(OmsPosition.account_id.in_(ids)))).scalars().all()
        actual_qty = {(row.account_id, row.code): row.qty_total for row in actual}
        inconsistent = {key[0] for key in set(all_holdings) | set(actual_qty) if all_holdings.get(key, (0,))[0] != actual_qty.get(key, 0)}
        codes = sorted({code for (_, code), (qty, _) in holdings.items() if qty > 0})
        prices = (await self.session.execute(select(KlineDaily.code, KlineDaily.close).where(KlineDaily.code.in_(codes), KlineDaily.trade_date == valuation_day))).all() if codes else []
        price_map = dict(prices)
        named_codes = sorted(set(codes) | {row["code"] for rows in day_trades.values() for row in rows})
        names = dict((await self.session.execute(select(Security.code, Security.name).where(Security.code.in_(named_codes)))).all()) if named_codes else {}
        snapshots = (await self.session.execute(select(AccountEquityDaily).where(AccountEquityDaily.account_id.in_(ids), AccountEquityDaily.trade_date.in_([valuation_day, prior_day])))).scalars().all()
        snapshot_map = {(row.account_id, row.trade_date): row for row in snapshots}
        rows = []
        today = trade_date_of(now_cn())
        for account in accounts:
            snapshot = snapshot_map.get((account.id, valuation_day))
            before = snapshot_map.get((account.id, prior_day))
            account_gaps = []
            reliable = account.id not in inconsistent and not replay_holdings([trade for trade in trades if trade.account_id == account.id])[1]
            if not reliable:
                account_gaps.append("成交记录与库存不一致，历史持仓明细暂不可用")
            positions = []
            if reliable:
                for (account_id, code), (qty, cost) in holdings.items():
                    if account_id != account.id or qty <= 0:
                        continue
                    close = price_map.get(code)
                    market_value = (close * qty).quantize(Decimal("0.01")) if close is not None else None
                    floating = ((close - cost) * qty).quantize(Decimal("0.01")) if close is not None else None
                    positions.append({"code": code, "name": names.get(code), "qty": qty, "cost_price": str(cost), "close_price": str(close) if close is not None else None, "market_value": str(market_value) if market_value is not None else None, "unrealized_pnl": str(floating) if floating is not None else None, "unrealized_pct": float((close - cost) / cost) if close is not None and cost > 0 else None})
                    if close is None:
                        account_gaps.append(f"{code} 缺少 {valuation_day} 收盘价")
            opened = to_cn(account.created_at).date() if getattr(account, "created_at", None) else None
            opening_zero = before is None and opened is not None and prior_day < opened <= valuation_day
            pnl = pnl_payload(before.equity_close if before else Decimal(0), snapshot.equity_close, snapshot.net_flow) if snapshot and (before or opening_zero) else None
            if snapshot is None:
                account_gaps.append("当日尚未生成收盘权益快照" if day == today else "该日没有权益快照")
            elif before is None and not opening_zero:
                account_gaps.append("缺少上一交易日权益，无法计算当日收益")
            activity = [{**row, "name": names.get(row["code"])} for row in day_trades.get(account.id, [])]
            rows.append({"account_id": str(account.id), "name": account.name, "source": account.source, "equity_close": str(snapshot.equity_close) if snapshot else None, "cash_close": str(snapshot.cash_close) if snapshot else None, "market_value": str(snapshot.equity_close - snapshot.cash_close) if snapshot else None, "pnl": pnl, "positions": positions if reliable else None, "trades": activity, "gaps": account_gaps})
        return {"date": day.isoformat(), "valuation_date": valuation_day.isoformat(), "accounts": rows, "gaps": gaps, "source": "当前绑定账户；持仓按历史成交重放，价格取指定交易日不复权收盘价；收益取日终权益快照"}


    async def account_openings(self, account_ids):
        rows = (await self.session.execute(select(CapitalAccount.id, CapitalAccount.created_at).where(CapitalAccount.id.in_(account_ids)))).all()
        return {row.id: to_cn(row.created_at).date() for row in rows}
