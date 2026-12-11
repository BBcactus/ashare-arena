"""`DataHealthStorePort` 的 SQL 实现：只按表名/列名拼查询。

刻意不 import 各域 ORM：23 张表分属 marketdata / analysis / identity / shared，
把它们的模型焊进来会让迁移顺序变成 import 顺序的隐式依赖。这里只声明需要读的
列与类型，SQL 在真正查询时才失败。

`table_stats_statement` 是纯函数（`UNION ALL` 一把查完 23 张表，避免 23 次往返），
测试可以拿同一批 statement 在 SQLite 上跑。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    Date,
    DateTime,
    Select,
    String,
    Text,
    column,
    exists,
    func,
    literal,
    select,
    table,
    type_coerce,
    union_all,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import TableClause

from app.shared.kernel.lhb import (
    INVESTOR_CATEGORY_BOARD_REASON_MARKER,
    INVESTOR_CATEGORY_SEAT_CODES,
    INVESTOR_CATEGORY_SEAT_NAMES,
)
from app.shared.kernel.time import CN_TZ, combine_cn
from app.system.domain.data_health import (
    TABLE_SPECS,
    AccountArchiveFacts,
    InvestorCategorySeatRecord,
    OrphanAccountRef,
    SectorFlowReconSnapshot,
    SourceGap,
    TableSpec,
    TableStat,
    TaskRunSnapshot,
)

#: 表名 -> 日期列类型。日期列必须带类型，SQLite / PostgreSQL 才会把参数和结果
#: 都当日期处理（`column()` 默认 NullType 会把 date 直接丢给驱动）。
_DATE_COLUMNS = {
    spec.table: spec.date_column
    for spec in TABLE_SPECS
    if spec.date_column in ("trade_date", "us_date")
}


#: 采集缺口行（P3，storage 在 marketdata 域）；只读未解决行，按最后出现时间排序。
_GAP_TABLE = table(
    "market_data_gap",
    column("trade_date", Date()),
    column("data_point"),
    column("code"),
    column("source"),
    column("error_type"),
    column("attempts"),
    column("first_seen_at", DateTime(timezone=True)),
    column("last_seen_at", DateTime(timezone=True)),
    column("resolved_at", DateTime(timezone=True)),
)


def health_table(name: str, *columns: str) -> TableClause:
    """按已知日期列类型拼一张轻量 `Table`（不映射 ORM）。"""
    date_column = _DATE_COLUMNS.get(name)
    mapped = []
    for column_name in columns:
        if column_name == date_column:
            mapped.append(column(column_name, Date()))
        elif column_name == "ingested_at":
            mapped.append(column(column_name, DateTime(timezone=True)))
        else:
            mapped.append(column(column_name))
    return table(name, *mapped)


def table_stats_statement(specs: Sequence[TableSpec] = TABLE_SPECS) -> Select:
    """每张表一行：`table_name / rows / latest`，`UNION ALL` 一次往返。"""
    parts = []
    for spec in specs:
        target = health_table(spec.table, spec.date_column)
        parts.append(
            select(
                literal(spec.table).label("table_name"),
                func.count().label("rows"),
                type_coerce(func.max(target.c[spec.date_column]), String).label(
                    "latest"
                ),
            ).select_from(target)
        )
    return union_all(*parts)


def count_on_statement(spec: TableSpec, day: date) -> Select:
    target = health_table(spec.table, spec.date_column)
    column_ = target.c[spec.date_column]
    if spec.date_column == "ingested_at":
        # 入库时间按**北京自然日**归日：`timestamptz = date` 会被隐式转成当天零点 UTC，
        # 「北京 12-02 00:30」（=UTC 12-01 16:30）就数不进来。与 task_run 的口径一致。
        start = combine_cn(day, time.min)
        return select(func.count()).select_from(target).where(
            column_ >= start, column_ < start + timedelta(days=1)
        )
    return select(func.count()).select_from(target).where(column_ == day)


def recent_counts_statement(
    table_name: str, date_column: str, days: Sequence[date]
) -> Select:
    target = health_table(table_name, date_column)
    column_ = target.c[date_column]
    return (
        select(column_.label("day"), func.count().label("rows"))
        .select_from(target)
        .where(column_.in_(tuple(days)))
        .group_by(column_)
    )


def count_rows_statement(table_name: str, key_column: str) -> Select:
    target = health_table(table_name, key_column)
    return select(func.count()).select_from(target)


# ---------------------------------------------------------------------------
# 时点任务：今日执行记录。用「北京时间的自然日区间」而不是 `date(started_at)`，
# 后者在 PostgreSQL 里按会话时区（UTC）取日，凌晨 00:00–08:00 北京会落到前一天。
# ---------------------------------------------------------------------------

_TASK_RUN = table(
    "task_run",
    column("task_name", String),
    column("status", String),
    column("started_at", DateTime(timezone=True)),
    column("error", Text),
)


def task_runs_statement(day: date, task_names: Sequence[str]) -> Select:
    """当天（北京时间）指定任务的执行记录，按开始时间升序。"""
    start = datetime.combine(day, datetime.min.time(), tzinfo=CN_TZ)
    end = start + timedelta(days=1)
    return (
        select(
            _TASK_RUN.c.task_name,
            _TASK_RUN.c.status,
            _TASK_RUN.c.started_at,
            _TASK_RUN.c.error,
        )
        .where(
            _TASK_RUN.c.task_name.in_(tuple(task_names)),
            _TASK_RUN.c.started_at >= start,
            _TASK_RUN.c.started_at < end,
        )
        .order_by(_TASK_RUN.c.started_at)
    )


#: 板块资金影子对拍留档（marketdata 写的表，这里只读汇总列；明细 details 不参与健康判定）。
_SECTOR_FLOW_RECON = table(
    "sector_flow_recon",
    column("trade_date", Date),
    column("kind", Text),
    column("compared"),
    column("mismatched"),
    column("max_rel_diff"),
    column("as_of", DateTime(timezone=True)),
)


def sector_flow_recon_statement(days: int) -> Select:
    """最近 N 个交易日的对拍汇总（按日期倒序，两个 kind 都在内）。"""
    recent = (
        select(_SECTOR_FLOW_RECON.c.trade_date)
        .distinct()
        .order_by(_SECTOR_FLOW_RECON.c.trade_date.desc())
        .limit(max(int(days), 1))
        .scalar_subquery()
    )
    return (
        select(
            _SECTOR_FLOW_RECON.c.trade_date,
            _SECTOR_FLOW_RECON.c.kind,
            _SECTOR_FLOW_RECON.c.compared,
            _SECTOR_FLOW_RECON.c.mismatched,
            _SECTOR_FLOW_RECON.c.max_rel_diff,
            _SECTOR_FLOW_RECON.c.as_of,
        )
        .where(_SECTOR_FLOW_RECON.c.trade_date.in_(recent))
        .order_by(_SECTOR_FLOW_RECON.c.trade_date.desc(), _SECTOR_FLOW_RECON.c.kind)
    )


# ---------------------------------------------------------------------------
# LHB 投资者分类行 code 巡检：窗口内「严重异常」榜记录的席位里是否仍有已知分类 code
# （表在 marketdata 域，这里只读判据相关的四列 + 席位两列，不 import 对端 ORM）。
# ---------------------------------------------------------------------------

_LHB_RECORD_HEALTH = table(
    "lhb_record",
    column("trade_date", Date),
    column("trade_id", Text),
    column("code", Text),
    column("reason", Text),
)
_LHB_SEAT_HEALTH = table(
    "lhb_seat",
    column("trade_date", Date),
    column("trade_id", Text),
    column("seat_code", Text),
    column("seat_name", Text),
)


def investor_category_seat_statement(lookback: int, *, until: date) -> Select:
    """最近 `lookback` 个 LHB 交易日内「严重异常」榜记录的分类行核对（每条记录一行）。

    窗口按 `lhb_record` 出现过的**交易日**倒序取（不是自然日）：LHB 不发榜的日期
    不在窗口内，稀疏事件也能回看到最近 N 次发布。

    `until` 是窗口的**上界**（调用方传最近交易日）：没有它，一条未来日期的脏行
    （如误写 2027-01-01）会把 DISTINCT trade_date 的倒序前 N 个整体锚到未来，
    窗口内真实的严重异常记录被挤出去、巡检静默不报（评审 P2，`tests/test_admin_data_health.py`
    的 `future_dirty_row_does_not_anchor_window` 锁住）。`GetDataHealth` 的 `expected`
    来自交易日历 `latest_on_or_before`，日历为空/过界会在取日历时抛 `NoTradingDayError`
    并由用例层转 `DataUnavailable`——所以生产路径上 `until` 恒为具体交易日；若将来
    把签名放宽为可空，**必须选择「跳过巡检」而不是退回无上限**，无上限就是本参数
    修掉的那个 bug。

    `reason` 用 LIKE 圈定严重异常榜——这类榜的席位按上游口径就是投资者分类行，
    是「本该出现分类 code」的记录。席位计数用相关子查询（不 GROUP BY）：一条记录
    在 `lhb_seat` 的 0 行 / 分类行数量都要如实返回，交给 domain 判。
    """
    record = _LHB_RECORD_HEALTH
    seat = _LHB_SEAT_HEALTH
    recent_days = (
        select(record.c.trade_date)
        .distinct()
        .where(record.c.trade_date <= until)
        .order_by(record.c.trade_date.desc())
        .limit(max(int(lookback), 1))
        .scalar_subquery()
    )
    same_record = (seat.c.trade_date == record.c.trade_date) & (
        seat.c.trade_id == record.c.trade_id
    )

    def _seat_count(*conditions) -> Select:
        return select(func.count()).select_from(seat).where(same_record, *conditions)

    return (
        select(
            record.c.trade_date,
            record.c.trade_id,
            record.c.code,
            _seat_count().scalar_subquery().label("seat_rows"),
            _seat_count(
                seat.c.seat_code.in_(tuple(INVESTOR_CATEGORY_SEAT_CODES))
            ).scalar_subquery().label("category_code_rows"),
            _seat_count(
                seat.c.seat_name.in_(tuple(INVESTOR_CATEGORY_SEAT_NAMES))
            ).scalar_subquery().label("category_name_rows"),
        )
        .where(
            record.c.reason.contains(INVESTOR_CATEGORY_BOARD_REASON_MARKER),
            record.c.trade_date.in_(recent_days),
        )
        .order_by(record.c.trade_date, record.c.trade_id)
    )


# ---------------------------------------------------------------------------
# 孤儿：全部 NOT EXISTS。`LEFT JOIN ... IS NULL` 在子表有重复行时会重复计数。
# ---------------------------------------------------------------------------

_PRINCIPAL = health_table("principal", "id")
_USER_ACCOUNT = health_table("user_account", "principal_id")
_AGENT = health_table("agent", "id", "principal_id")
_CAPITAL_ACCOUNT = health_table(
    "capital_account", "id", "principal_id", "cash", "archived_at"
)
_USER_CAPITAL = health_table("user_capital", "id", "principal_id")
_WAKE_POLICY = health_table("wake_policy", "agent_id")
_OMS_POSITION = health_table("oms_position", "code")
_SECURITIES = health_table("securities", "code")

_PRINCIPAL_REFERENCED = (
    exists(
        select(literal(1))
        .select_from(_USER_ACCOUNT)
        .where(_USER_ACCOUNT.c.principal_id == _PRINCIPAL.c.id)
    )
    | exists(
        select(literal(1))
        .select_from(_AGENT)
        .where(_AGENT.c.principal_id == _PRINCIPAL.c.id)
    )
)
_CAPITAL_ACCOUNT_MISSING_PRINCIPAL = ~exists(
    select(literal(1))
    .select_from(_PRINCIPAL)
    .where(_PRINCIPAL.c.id == _CAPITAL_ACCOUNT.c.principal_id)
)
_USER_CAPITAL_MISSING_PRINCIPAL = ~exists(
    select(literal(1))
    .select_from(_PRINCIPAL)
    .where(_PRINCIPAL.c.id == _USER_CAPITAL.c.principal_id)
)
_WAKE_POLICY_MISSING_AGENT = ~exists(
    select(literal(1))
    .select_from(_AGENT)
    .where(_AGENT.c.id == _WAKE_POLICY.c.agent_id)
)
_OMS_POSITION_MISSING_SECURITY = ~exists(
    select(literal(1))
    .select_from(_SECURITIES)
    .where(_SECURITIES.c.code == _OMS_POSITION.c.code)
)


def principal_orphan_statement() -> Select:
    return (
        select(func.count())
        .select_from(_PRINCIPAL)
        .where(~_PRINCIPAL_REFERENCED)
    )


def principal_total_statement() -> Select:
    return select(func.count()).select_from(_PRINCIPAL)


def capital_account_orphan_statement() -> Select:
    # 已归档的孤儿账户不再计入：归档动作只写 `archived_at`（不删行），如果这里不过滤，
    # 管理员每点一次「归档」都只是把同一批账户再标一次，异常和按钮永远挂在那儿。
    return (
        select(func.count())
        .select_from(_CAPITAL_ACCOUNT)
        .where(
            _CAPITAL_ACCOUNT_MISSING_PRINCIPAL,
            _CAPITAL_ACCOUNT.c.archived_at.is_(None),
        )
    )


def capital_account_orphan_rows_statement(limit: int) -> Select:
    return (
        select(
            _CAPITAL_ACCOUNT.c.id,
            _CAPITAL_ACCOUNT.c.principal_id,
            _CAPITAL_ACCOUNT.c.cash,
        )
        .select_from(_CAPITAL_ACCOUNT)
        .where(
            _CAPITAL_ACCOUNT_MISSING_PRINCIPAL,
            _CAPITAL_ACCOUNT.c.archived_at.is_(None),
        )
        .order_by(_CAPITAL_ACCOUNT.c.id)
        .limit(limit)
    )


def user_capital_orphan_statement() -> Select:
    return (
        select(func.count())
        .select_from(_USER_CAPITAL)
        .where(_USER_CAPITAL_MISSING_PRINCIPAL)
    )


def wake_policy_orphan_statement() -> Select:
    return (
        select(func.count())
        .select_from(_WAKE_POLICY)
        .where(_WAKE_POLICY_MISSING_AGENT)
    )


def oms_position_orphan_statement() -> Select:
    return (
        select(func.count())
        .select_from(_OMS_POSITION)
        .where(_OMS_POSITION_MISSING_SECURITY)
    )


_ORPHAN_STATEMENTS = {
    "principal": principal_orphan_statement,
    "capital_account": capital_account_orphan_statement,
    "user_capital": user_capital_orphan_statement,
    "wake_policy": wake_policy_orphan_statement,
    "oms_position": oms_position_orphan_statement,
}


# ---------------------------------------------------------------------------
# 孤儿账户归档：预览要看的账，apply 只写 `archived_at`（绝不 DELETE）
# ---------------------------------------------------------------------------
_ACCOUNT_ARCHIVE = health_table(
    "capital_account",
    "id",
    "principal_id",
    "name",
    "cash",
    "frozen_cash",
    "archived_at",
)
_ACCOUNT_POSITION = health_table("oms_position", "account_id", "code", "qty_total")
_ACCOUNT_ACTIVE = health_table("capital_account", "id", "archived_at")


def account_facts_statement(account_id: UUID) -> Select:
    """一个账户的归档前事实 + 该系统当前未归档账户数（一次往返）。"""
    return select(
        _ACCOUNT_ARCHIVE.c.id,
        _ACCOUNT_ARCHIVE.c.principal_id,
        _ACCOUNT_ARCHIVE.c.name,
        _ACCOUNT_ARCHIVE.c.cash,
        _ACCOUNT_ARCHIVE.c.frozen_cash,
        _ACCOUNT_ARCHIVE.c.archived_at,
        exists(
            select(literal(1))
            .select_from(_PRINCIPAL)
            .where(_PRINCIPAL.c.id == _ACCOUNT_ARCHIVE.c.principal_id)
        ).label("principal_exists"),
        select(func.count())
        .select_from(_ACCOUNT_ACTIVE)
        .where(_ACCOUNT_ACTIVE.c.archived_at.is_(None))
        .scalar_subquery()
        .label("active_accounts"),
    ).where(_ACCOUNT_ARCHIVE.c.id == account_id)


def open_positions_statement(account_id: UUID) -> Select:
    """还没卖光的持仓（`qty_total > 0`）：有仓位就不许归档。"""
    return (
        select(_ACCOUNT_POSITION.c.code, _ACCOUNT_POSITION.c.qty_total)
        .where(_ACCOUNT_POSITION.c.account_id == account_id)
        .where(_ACCOUNT_POSITION.c.qty_total > 0)
        .order_by(_ACCOUNT_POSITION.c.code)
    )


def archive_account_statement(account_id: UUID, at: datetime):
    """只置 `archived_at`，且只对还没归档的行生效（重复调用不会改时间戳）。"""
    return (
        update(_ACCOUNT_ARCHIVE)
        .where(_ACCOUNT_ARCHIVE.c.id == account_id)
        .where(_ACCOUNT_ARCHIVE.c.archived_at.is_(None))
        .values(archived_at=at)
    )


class SqlDataHealthRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def table_stats(self) -> tuple[TableStat, ...]:
        rows = (await self.session.execute(table_stats_statement())).all()
        return tuple(
            TableStat(
                table=str(row.table_name),
                rows=int(row.rows or 0),
                latest=_as_date(row.latest),
            )
            for row in rows
        )

    async def count_rows(self, table_name: str, key_column: str) -> int:
        value = await self.session.scalar(count_rows_statement(table_name, key_column))
        return int(value or 0)

    async def count_on(self, spec: TableSpec, day: date) -> int:
        value = await self.session.scalar(count_on_statement(spec, day))
        return int(value or 0)

    async def recent_counts(
        self, table_name: str, date_column: str, days: Sequence[date]
    ) -> Mapping[date, int]:
        rows = (
            await self.session.execute(
                recent_counts_statement(table_name, date_column, days)
            )
        ).all()
        counts: dict[date, int] = {}
        for row in rows:
            day = _as_date(row.day)
            if day is not None:
                counts[day] = int(row.rows or 0)
        return counts

    async def orphan_count(self, check: str) -> int:
        statement = _ORPHAN_STATEMENTS[check]
        value = await self.session.scalar(statement())
        return int(value or 0)

    async def principal_total(self) -> int:
        value = await self.session.scalar(principal_total_statement())
        return int(value or 0)

    async def orphan_accounts(self, limit: int) -> tuple[OrphanAccountRef, ...]:
        rows = (
            await self.session.execute(capital_account_orphan_rows_statement(limit))
        ).all()
        return tuple(
            OrphanAccountRef(
                id=row.id,
                principal_id=row.principal_id
                if row.principal_id is not None
                else None,
                cash=Decimal(str(row.cash)) if row.cash is not None else None,
            )
            for row in rows
        )

    async def account_facts(self, account_id: UUID) -> AccountArchiveFacts | None:
        """归档预览用的事实快照；账户不存在返回 None。"""
        row = (await self.session.execute(account_facts_statement(account_id))).first()
        if row is None:
            return None
        positions = (
            await self.session.execute(open_positions_statement(account_id))
        ).all()
        return AccountArchiveFacts(
            id=row.id,
            principal_id=None if row.principal_id is None else row.principal_id,
            name="" if row.name is None else str(row.name),
            cash=Decimal(str(row.cash)) if row.cash is not None else None,
            frozen_cash=(
                Decimal(str(row.frozen_cash)) if row.frozen_cash is not None else None
            ),
            archived_at=row.archived_at,
            principal_exists=bool(row.principal_exists),
            open_positions=tuple(
                (
                    str(position.code),
                    None
                    if position.qty_total is None
                    else Decimal(str(position.qty_total)),
                )
                for position in positions
            ),
            active_accounts=int(row.active_accounts or 0),
        )

    async def archive_account(self, account_id: UUID, at: datetime) -> int:
        """置 `archived_at`（只归档不删行），返回实际改动的行数。"""
        result = await self.session.execute(archive_account_statement(account_id, at))
        return int(result.rowcount or 0)

    async def task_runs_on(
        self, day: date, task_names: Sequence[str]
    ) -> tuple[TaskRunSnapshot, ...]:
        rows = (
            await self.session.execute(task_runs_statement(day, task_names))
        ).all()
        return tuple(
            TaskRunSnapshot(
                task_name=str(row.task_name),
                status=str(row.status),
                started_at=row.started_at,
                error=None if row.error is None else str(row.error),
            )
            for row in rows
        )

    async def sector_flow_recon(
        self, days: int
    ) -> tuple[SectorFlowReconSnapshot, ...]:
        rows = (await self.session.execute(sector_flow_recon_statement(days))).all()
        return tuple(
            SectorFlowReconSnapshot(
                trade_date=_as_date(row.trade_date),
                kind=str(row.kind),
                compared=int(row.compared or 0),
                mismatched=int(row.mismatched or 0),
                max_rel_diff=None
                if row.max_rel_diff is None
                else float(row.max_rel_diff),
                as_of=row.as_of,
            )
            for row in rows
            if row.trade_date is not None
        )

    async def open_source_gaps(
        self, *, since: date, until: date
    ) -> tuple[SourceGap, ...]:
        """`[since, until]` 内仍未解决的采集缺口。

        按区间而不是单日查：16:25 那次跑过收盘、或进程不在到次日才补跑时，
        当天的缺口在次日及以后仍要可见（`market_data_gap` 只有 resolved_at 才消失）。
        """
        gap = _GAP_TABLE
        statement = (
            select(
                gap.c.trade_date,
                gap.c.data_point,
                gap.c.code,
                gap.c.source,
                gap.c.error_type,
                gap.c.attempts,
                gap.c.first_seen_at,
                gap.c.last_seen_at,
            )
            .where(
                gap.c.trade_date >= since,
                gap.c.trade_date <= until,
                gap.c.resolved_at.is_(None),
            )
            .order_by(gap.c.last_seen_at.desc())
            .limit(500)
        )
        rows = (await self.session.execute(statement)).all()
        return tuple(
            SourceGap(
                trade_date=_as_date(row.trade_date) or until,
                data_point=str(row.data_point),
                code=str(row.code or ""),
                source=str(row.source or ""),
                error_type=str(row.error_type),
                attempts=int(row.attempts or 1),
                first_seen_at=row.first_seen_at,
                last_seen_at=row.last_seen_at,
            )
            for row in rows
        )


    async def investor_category_seat_records(
        self, lookback: int, *, until: date
    ) -> tuple[InvestorCategorySeatRecord, ...]:
        """窗口内严重异常榜记录的席位分类行核对事实（只读，不写任何东西）。"""
        rows = (
            await self.session.execute(
                investor_category_seat_statement(lookback, until=until)
            )
        ).all()
        return tuple(
            InvestorCategorySeatRecord(
                trade_date=_as_date(row.trade_date),
                trade_id=str(row.trade_id),
                code=str(row.code),
                seat_rows=int(row.seat_rows or 0),
                category_code_rows=int(row.category_code_rows or 0),
                category_name_rows=int(row.category_name_rows or 0),
            )
            for row in rows
            if row.trade_date is not None
        )


def _as_date(value: object) -> date | None:
    """把驱动返回的 date / datetime / 字符串统一成 `date`（入库时间按北京时间取日）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.date()
        return value.astimezone(CN_TZ).date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    return date.fromisoformat(text[:10])


__all__ = [
    "SqlDataHealthRepository",
    "account_facts_statement",
    "archive_account_statement",
    "capital_account_orphan_rows_statement",
    "capital_account_orphan_statement",
    "count_on_statement",
    "count_rows_statement",
    "health_table",
    "investor_category_seat_statement",
    "oms_position_orphan_statement",
    "open_positions_statement",
    "principal_orphan_statement",
    "principal_total_statement",
    "recent_counts_statement",
    "table_stats_statement",
    "task_runs_statement",
    "user_capital_orphan_statement",
    "wake_policy_orphan_statement",
]
