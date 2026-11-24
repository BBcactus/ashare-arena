"""数据健康看板：SQL 口径 + 判定 + 只读语义。

SQL 用文件型 SQLite 真跑（`UNION ALL` / `NOT EXISTS` / `MAX` 都是两边通用语法），
不连 PostgreSQL；仓储只用到 session 的 execute / scalar，测试里同步执行。
交易日历是内存里固定的一段，避免依赖外部数据源。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import Request
from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    create_engine,
    text,
)
from sqlalchemy.orm import Session

from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import Forbidden, Unauthorized
from app.shared.kernel.time import CN_TZ
from app.system.api import admin_data_health_routes
from app.system.application.data_health import GetDataHealth
from app.system.domain.data_health import SCHEDULE_CHECKS, TABLE_SPECS, TRADE_DATE_TABLES
from app.system.infrastructure.data_health_repository import SqlDataHealthRepository

NOW = datetime(2026, 11, 23, 1, 20, tzinfo=CN_TZ)  # 周日凌晨，最近交易日 = 11-20


def _trading_days() -> tuple[date, ...]:
    """2026-11-02（周一）到 2026-11-20（周五）的工作日，刻意不含 11-21 周六。"""
    start = date(2026, 11, 2)
    return tuple(
        day
        for offset in range(19)
        if (day := start + timedelta(days=offset)).weekday() < 5
    )


TRADING_DAYS = _trading_days()
EXPECTED_TRADE_DATE = date(2026, 11, 20)


# ---------------------------------------------------------------------------
# SQLite + 同步 session 适配：仓储只依赖 execute / scalar
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, result) -> None:
        self._result = result

    def all(self):
        return self._result.all()

    def first(self):
        return self._result.first()


class _SyncSession:
    def __init__(self, session: Session) -> None:
        self.session = session

    async def execute(self, stmt):
        return _Result(self.session.execute(stmt))

    async def scalar(self, stmt):
        return self.session.scalar(stmt)


class _FakeCalendar:
    def __init__(self, calendar: TradingCalendar) -> None:
        self.calendar = calendar

    async def get_calendar(self) -> TradingCalendar:
        return self.calendar


def _schema() -> MetaData:
    metadata = MetaData()
    for spec in TABLE_SPECS:
        if spec.table == "securities":  # 额外要被当基线/孤儿引用表，单独建
            continue
        column_type = Date() if spec.date_column == "trade_date" else DateTime(timezone=True)
        Table(spec.table, metadata, Column(spec.date_column, column_type))
    Table("securities", metadata, Column("code", Text), Column("ingested_at", DateTime(timezone=True)))
    Table("index_meta", metadata, Column("code", Text))
    Table("principal", metadata, Column("id", Integer))
    Table("user_account", metadata, Column("principal_id", Integer))
    Table("agent", metadata, Column("id", Integer), Column("principal_id", Integer))
    Table(
        "capital_account",
        metadata,
        Column("id", Integer),
        Column("principal_id", Integer),
        Column("cash", Numeric(20, 2)),
    )
    Table("user_capital", metadata, Column("id", Integer), Column("principal_id", Integer))
    Table("wake_policy", metadata, Column("agent_id", Integer))
    Table("oms_position", metadata, Column("id", Integer), Column("code", Text))
    Table(
        "task_run",
        metadata,
        Column("task_name", Text),
        Column("status", Text),
        Column("started_at", DateTime(timezone=True)),
        Column("error", Text),
    )
    # 板块资金影子对拍留档：GetDataHealth 会读它（有偏差才进 anomalies）
    Table(
        "sector_flow_recon",
        metadata,
        Column("trade_date", Date),
        Column("kind", Text),
        Column("compared", Integer),
        Column("mismatched", Integer),
        Column("max_rel_diff", Numeric(18, 10)),
        Column("as_of", DateTime(timezone=True)),
    )
    return metadata


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'data_health.db'}")
    metadata = _schema()
    metadata.create_all(engine)
    session = Session(engine)
    yield metadata, session
    session.close()
    engine.dispose()


def _insert_dates(session: Session, metadata: MetaData, table: str, column: str, days) -> None:
    target = metadata.tables[table]
    session.execute(target.insert(), [{column: day} for day in days])


async def _run(session: Session, calendar: TradingCalendar | None = None, now: datetime | None = None):
    store = SqlDataHealthRepository(_SyncSession(session))
    use_case = GetDataHealth(
        store,
        _FakeCalendar(calendar or TradingCalendar(TRADING_DAYS)),
        clock=lambda: now or NOW,
    )
    return await use_case.execute()


# ---------------------------------------------------------------------------
# 1. 空库
# ---------------------------------------------------------------------------


async def test_empty_database_marks_every_table_empty(db):
    _metadata, session = db
    report = await _run(session)

    assert report.latest_trade_date == EXPECTED_TRADE_DATE
    assert len(report.tables) == len(TABLE_SPECS)
    assert {table.status for table in report.tables} == {"empty"}
    assert report.summary["fail"] == len(TABLE_SPECS)
    assert report.summary["ok"] == 0
    assert any("没有任何数据" in item.message for item in report.anomalies)


# ---------------------------------------------------------------------------
# 2. 非交易日脏数据
# ---------------------------------------------------------------------------


async def test_non_trading_day_rows_are_dirty(db):
    metadata, session = db
    _insert_dates(
        session, metadata, "zt_pool", "trade_date", [date(2026, 11, 21)] * 28
    )
    session.commit()

    report = await _run(session)
    table = next(item for item in report.tables if item.table == "zt_pool")

    assert table.status == "dirty"
    assert table.latest == date(2026, 11, 21)
    assert table.lag_days == 0
    assert any(
        "zt_pool 有 28 行写在非交易日 2026-11-21" in item.message
        for item in report.anomalies
    )


# ---------------------------------------------------------------------------
# 3. 落后两个交易日
# ---------------------------------------------------------------------------


async def test_two_trading_days_behind_is_stale(db):
    metadata, session = db
    _insert_dates(
        session, metadata, "emotion_daily", "trade_date", [date(2026, 11, 18)]
    )
    session.commit()

    report = await _run(session)
    table = next(item for item in report.tables if item.table == "emotion_daily")

    assert table.status == "stale"
    assert table.latest == date(2026, 11, 18)
    assert table.expected == EXPECTED_TRADE_DATE
    assert table.lag_days == 2
    assert any(
        "emotion_daily 停在 2026-11-18，落后最近交易日 2026-11-20 共 2 个交易日"
        in item.message
        for item in report.anomalies
    )


# ---------------------------------------------------------------------------
# 4. 完整性：10 行 vs 基线 100
# ---------------------------------------------------------------------------


async def test_row_count_below_baseline_is_incomplete(db):
    metadata, session = db
    baseline_days = [date(2026, 11, 13), date(2026, 11, 16), date(2026, 11, 17),
                     date(2026, 11, 18), date(2026, 11, 19)]
    for day in baseline_days:
        _insert_dates(session, metadata, "sector_daily", "trade_date", [day] * 100)
    _insert_dates(
        session, metadata, "sector_daily", "trade_date", [EXPECTED_TRADE_DATE] * 10
    )
    session.commit()

    report = await _run(session)
    table = next(item for item in report.tables if item.table == "sector_daily")

    assert table.status == "incomplete"
    assert any(
        "sector_daily 2026-11-20 只有 10 行，低于基线 100 的 85%" in item.message
        for item in report.anomalies
    )


# ---------------------------------------------------------------------------
# 5. 孤儿引用
# ---------------------------------------------------------------------------


async def test_orphans_are_counted(db):
    metadata, session = db
    tables = metadata.tables
    session.execute(tables["principal"].insert(), [{"id": 1}, {"id": 2}, {"id": 3}])
    session.execute(tables["user_account"].insert(), [{"principal_id": 1}])
    session.execute(tables["agent"].insert(), [{"id": 10, "principal_id": 2}])
    session.execute(
        tables["capital_account"].insert(),
        [{"id": 1, "principal_id": 99, "cash": Decimal("997849.98")}],
    )
    session.execute(tables["user_capital"].insert(), [{"id": 1, "principal_id": 98}])
    session.execute(tables["wake_policy"].insert(), [{"agent_id": 77}])
    session.execute(tables["securities"].insert(), [{"code": "600000"}])
    session.execute(
        tables["oms_position"].insert(),
        [{"id": 1, "code": "600000"}, {"id": 2, "code": "999999"}],
    )
    session.commit()

    report = await _run(session)

    assert report.orphans == {
        "principal": 1,
        "capital_account": 1,
        "user_capital": 1,
        "wake_policy": 1,
        "oms_position": 1,
    }
    messages = [item.message for item in report.anomalies]
    assert any(
        "principal 表 3 行中 1 行没有任何 user_account/agent 引用" in message
        for message in messages
    )
    assert any(
        "capital_account #1 的 principal_id=99 在 principal 表不存在，挂 997849.98 元现金"
        in message
        for message in messages
    )
    assert any("user_capital 有 1 行" in message for message in messages)
    assert any("wake_policy 有 1 行" in message for message in messages)
    assert any("oms_position 有 1 行" in message for message in messages)


# ---------------------------------------------------------------------------
# 7. 只读：跑完各表行数不变
# ---------------------------------------------------------------------------


async def test_dashboard_is_read_only(db):
    metadata, session = db
    _insert_dates(
        session, metadata, "kline_daily", "trade_date", [EXPECTED_TRADE_DATE] * 3
    )
    session.execute(metadata.tables["principal"].insert(), [{"id": 1}])
    session.commit()

    names = [spec.table for spec in TABLE_SPECS]
    before = {
        name: session.scalar(text(f'SELECT COUNT(*) FROM "{name}"')) for name in names
    }
    await _run(session)
    after = {
        name: session.scalar(text(f'SELECT COUNT(*) FROM "{name}"')) for name in names
    }

    assert before == after


# ---------------------------------------------------------------------------
# 6. 权限：路由挂 config:param:read，未登录 401、无权限 403
# ---------------------------------------------------------------------------


def _request(cookie: str | None = None) -> Request:
    headers = []
    if cookie is not None:
        headers.append((b"cookie", f"admin_session={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/data-health",
            "headers": headers,
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )


def _principal(permissions: tuple[str, ...]) -> AdminPrincipal:
    user = AdminUser(
        id="u-1",
        username="analyst",
        display_name=None,
        role="analyst",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    role = AdminRole("analyst", "分析", permissions)
    return AdminPrincipal(user=user, role=role, session_id="s-1", permissions=permissions)


def _install_fake_auth(monkeypatch: pytest.MonkeyPatch, permissions: tuple[str, ...]) -> None:
    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    class FakeAuth:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, token, *, policy=None) -> AdminPrincipal:
            return _principal(permissions)

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", FakeAuth)


def test_every_route_is_guarded_by_config_read():
    routes = {
        route.path: {
            getattr(dependency.call, "permission", None)
            for dependency in route.dependant.dependencies
        }
        for route in admin_data_health_routes.router.routes
    }
    assert "config:param:read" in routes["/api/v1/admin/data-health"]
    assert "config:param:read" in routes["/api/v1/admin/data-health/tables"]


async def test_anonymous_request_is_unauthorized():
    with pytest.raises(Unauthorized):
        await admin_deps.require_admin("config:param:read")(_request())


async def test_role_without_permission_is_forbidden(monkeypatch: pytest.MonkeyPatch):
    _install_fake_auth(monkeypatch, ("task:job:read",))
    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin("config:param:read")(_request(cookie="tok"))
    assert exc.value.detail["permission"] == "config:param:read"


async def test_analyst_can_read_dashboard(monkeypatch: pytest.MonkeyPatch):
    _install_fake_auth(monkeypatch, ("config:param:read",))
    principal = await admin_deps.require_admin("config:param:read")(
        _request(cookie="tok")
    )
    assert "config:param:read" in principal.permissions


def test_calendar_is_the_source_of_expected_trade_date():
    """最近交易日来自日历，不是"今天减一天"：周日 11-23 也应该指到 11-20。"""
    calendar = TradingCalendar(TRADING_DAYS)
    assert calendar.latest_on_or_before(NOW.date()) == EXPECTED_TRADE_DATE
    assert not calendar.is_trading_day(date(2026, 11, 21))
    # 日期列只有三种：A 股交易日 trade_date、入库时间 ingested_at、外盘 us_date（item 115 接入）
    assert {spec.date_column for spec in TABLE_SPECS} == {
        "trade_date",
        "ingested_at",
        "us_date",
    }
    assert len(TRADE_DATE_TABLES) == 19


# ---------------------------------------------------------------------------
# 8. 时点任务到点检查：09:20 基准权益 / 09:25 集合竞价
# ---------------------------------------------------------------------------


def _clock(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=CN_TZ)


def _insert_run(
    session: Session,
    metadata: MetaData,
    task_name: str,
    *,
    status: str,
    started_at: datetime,
    error: str | None = None,
) -> None:
    session.execute(
        metadata.tables["task_run"].insert(),
        [{"task_name": task_name, "status": status, "started_at": started_at, "error": error}],
    )
    session.commit()


def _schedule(report) -> dict[str, object]:
    return {check.task_name: check for check in report.schedule}


def test_schedule_checks_cover_both_due_tasks():
    assert [spec.task_name for spec in SCHEDULE_CHECKS] == [
        "mandate-baseline",
        "auction-snapshot",
    ]


async def test_schedule_before_due_is_pending(db):
    """01:20 还没到 09:20：不是问题，不产生异常。"""
    _metadata, session = db
    report = await _run(session, now=_clock("2026-11-23", "01:20:00"))

    assert {check.status for check in report.schedule} == {"pending"}
    assert not any("仍未执行" in item.message for item in report.anomalies)


async def test_schedule_non_trading_day_is_skipped(db):
    """周日不检查：非交易日没有 09:20 基准，也不该报 fail。"""
    _metadata, session = db
    report = await _run(session, now=_clock("2026-11-22", "10:30:00"))

    assert {check.status for check in report.schedule} == {"skipped"}
    assert not any("仍未执行" in item.message for item in report.anomalies)


async def test_schedule_missing_after_due_is_fail(db):
    """交易日 10:30 还没有任何执行记录 → fail，并且进 anomalies。"""
    _metadata, session = db
    report = await _run(session, now=_clock("2026-11-23", "10:30:00"))

    schedule = _schedule(report)
    assert schedule["mandate-baseline"].status == "missing"
    assert schedule["auction-snapshot"].status == "missing"
    messages = [item.message for item in report.anomalies]
    assert any("mandate-baseline 到 09:20 仍未执行" in message for message in messages)
    assert any("auction-snapshot 到 09:25 仍未执行" in message for message in messages)
    # 排序契约：fail 在前
    assert report.anomalies[0].severity == "fail"


async def test_schedule_ok_when_tasks_ran_and_auction_has_rows(db):
    metadata, session = db
    _insert_run(
        session,
        metadata,
        "mandate-baseline",
        status="ok",
        started_at=_clock("2026-11-23", "09:20:01"),
    )
    _insert_run(
        session,
        metadata,
        "auction-snapshot",
        status="ok",
        started_at=_clock("2026-11-23", "09:25:10"),
    )
    _insert_dates(
        session, metadata, "auction_daily", "trade_date", [date(2026, 11, 23)] * 5
    )

    report = await _run(session, now=_clock("2026-11-23", "10:30:00"))

    assert {check.status for check in report.schedule} == {"ok"}
    assert not any("仍未执行" in item.message for item in report.anomalies)


async def test_schedule_ok_run_without_auction_rows_is_empty(db):
    """任务成功但 auction_daily 0 行（窗口外被跳过）等于没产出。"""
    metadata, session = db
    _insert_run(
        session,
        metadata,
        "auction-snapshot",
        status="ok",
        started_at=_clock("2026-11-23", "09:25:10"),
    )

    report = await _run(session, now=_clock("2026-11-23", "10:30:00"))

    check = _schedule(report)["auction-snapshot"]
    assert check.status == "empty"
    assert check.severity == "fail"
    assert any("auction_daily 当天 0 行" in item.message for item in report.anomalies)


async def test_schedule_failed_run_reports_error(db):
    metadata, session = db
    _insert_run(
        session,
        metadata,
        "mandate-baseline",
        status="error",
        started_at=_clock("2026-11-23", "09:20:01"),
        error="RuntimeError: 账户库连接失败",
    )

    report = await _run(session, now=_clock("2026-11-23", "10:30:00"))

    check = _schedule(report)["mandate-baseline"]
    assert check.status == "failed"
    assert any("账户库连接失败" in item.message for item in report.anomalies)


async def test_schedule_running_after_due_is_warn(db):
    metadata, session = db
    _insert_run(
        session,
        metadata,
        "mandate-baseline",
        status="running",
        started_at=_clock("2026-11-23", "09:20:01"),
    )

    report = await _run(session, now=_clock("2026-11-23", "10:30:00"))

    check = _schedule(report)["mandate-baseline"]
    assert check.status == "running"
    assert check.severity == "warn"
