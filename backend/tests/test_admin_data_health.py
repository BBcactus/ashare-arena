"""数据健康看板：SQL 口径 + 判定 + 只读语义。

SQL 用文件型 SQLite 真跑（`UNION ALL` / `NOT EXISTS` / `MAX` 都是两边通用语法），
不连 PostgreSQL；仓储只用到 session 的 execute / scalar，测试里同步执行。
交易日历是内存里固定的一段，避免依赖外部数据源。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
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
from app.shared.kernel.time import CN_TZ, now_cn
from app.system.api import admin_data_health_routes, admin_datasource_routes
from app.system.application.data_health import GetDataHealth
from app.system.domain.data_health import (
    DAY_DROP_RATIO,
    SCHEDULE_CHECKS,
    TABLE_SPECS,
    TRADE_DATE_TABLES,
    TableFreshness,
)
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

    @property
    def rowcount(self) -> int:
        return self._result.rowcount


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
        # `securities` 额外要被当基线/孤儿引用表，单独建；`lhb_record` 的分类行巡检
        # 还要 reason/trade_id/code 三列，也在下面按完整形状建。
        if spec.table in ("securities", "lhb_record"):
            continue
        column_type = Date() if spec.date_column == "trade_date" else DateTime(timezone=True)
        Table(spec.table, metadata, Column(spec.date_column, column_type))
    Table("securities", metadata, Column("code", Text), Column("ingested_at", DateTime(timezone=True)))
    Table(
        "lhb_record",
        metadata,
        Column("trade_date", Date),
        Column("trade_id", Text),
        Column("code", Text),
        Column("reason", Text),
    )
    # 席位明细：分类行巡检只读 trade_date/trade_id/seat_code/seat_name 四列
    Table(
        "lhb_seat",
        metadata,
        Column("trade_date", Date),
        Column("trade_id", Text),
        Column("seat_code", Text),
        Column("seat_name", Text),
    )
    Table("index_meta", metadata, Column("code", Text))
    Table("principal", metadata, Column("id", Integer))
    Table("user_account", metadata, Column("principal_id", Integer))
    Table("agent", metadata, Column("id", Integer), Column("principal_id", Integer))
    Table(
        "capital_account",
        metadata,
        Column("id", Integer),
        Column("principal_id", Integer),
        Column("name", Text),
        Column("cash", Numeric(20, 2)),
        Column("frozen_cash", Numeric(20, 2)),
        Column("archived_at", DateTime(timezone=True)),
    )
    Table("user_capital", metadata, Column("id", Integer), Column("principal_id", Integer))
    Table("wake_policy", metadata, Column("agent_id", Integer))
    Table(
        "oms_position",
        metadata,
        Column("id", Integer),
        Column("account_id", Integer),
        Column("code", Text),
        Column("qty_total", Numeric(20, 2)),
    )
    Table(
        "task_run",
        metadata,
        Column("task_name", Text),
        Column("status", Text),
        Column("started_at", DateTime(timezone=True)),
        Column("error", Text),
    )
    # 采集缺口（P3）：GetDataHealth 只读未解决行
    Table(
        "market_data_gap",
        metadata,
        Column("trade_date", Date),
        Column("data_point", Text),
        Column("code", Text),
        Column("source", Text),
        Column("error_type", Text),
        Column("attempts", Integer),
        Column("first_seen_at", DateTime(timezone=True)),
        Column("last_seen_at", DateTime(timezone=True)),
        Column("resolved_at", DateTime(timezone=True)),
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


async def _run(
    session: Session,
    calendar: TradingCalendar | None = None,
    now: datetime | None = None,
    *,
    schedule_at=None,
    schedule_enabled=None,
    kline_drop_ratio=DAY_DROP_RATIO,
):
    store = SqlDataHealthRepository(_SyncSession(session))
    use_case = GetDataHealth(
        store,
        _FakeCalendar(calendar or TradingCalendar(TRADING_DAYS)),
        clock=lambda: now or NOW,
        schedule_at=schedule_at,
        schedule_enabled=schedule_enabled,
        kline_drop_ratio=kline_drop_ratio,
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


async def test_archived_orphan_accounts_are_not_counted(db):
    """归档只写 `archived_at`；看板必须过滤掉，否则归档按钮永远清不掉异常。"""
    metadata, session = db
    tables = metadata.tables
    session.execute(tables["principal"].insert(), [{"id": 1}])
    session.execute(
        tables["capital_account"].insert(),
        [
            {
                "id": 1,
                "principal_id": 99,
                "cash": Decimal("0.00"),
                "archived_at": None,
            },
            {
                "id": 2,
                "principal_id": 98,
                "cash": Decimal("0.00"),
                "archived_at": datetime(2026, 11, 30, 15, 0, tzinfo=CN_TZ),
            },
        ],
    )
    session.commit()

    report = await _run(session)

    assert report.orphans["capital_account"] == 1
    messages = [item.message for item in report.anomalies]
    assert any("capital_account #1 " in message for message in messages)
    assert not any("capital_account #2 " in message for message in messages)
    assert not any("另有 1 个孤儿账户未列出" in message for message in messages)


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
# 7b. 当日 kline 入库腰斩（12-03 全市场缺 0 行的事故口径）
# ---------------------------------------------------------------------------


async def test_kline_daily_day_drop_is_reported_when_today_has_no_rows(db):
    metadata, session = db
    # 前一日 11-19 齐、当日 11-20 一行没有：新鲜度只落 stale(warn)，day_drops 才是 fail
    _insert_dates(session, metadata, "kline_daily", "trade_date", [date(2026, 11, 19)] * 100)
    session.commit()

    report = await _run(session)

    assert len(report.day_drops) == 1
    gap = report.day_drops[0]
    assert gap.table == "kline_daily"
    assert gap.trade_date == EXPECTED_TRADE_DATE
    assert gap.previous_trade_date == date(2026, 11, 19)
    assert gap.rows == 0
    assert gap.previous_rows == 100
    assert any(
        "kline_daily 2026-11-20 只入库 0 行，不足前一交易日 2026-11-19 100 行的 90%"
        in item.message
        and item.severity == "fail"
        for item in report.anomalies
    )
    assert report.to_payload()["day_drops"][0]["rows"] == 0


async def test_kline_daily_day_drop_skips_without_previous_baseline(db):
    metadata, session = db
    # 只有当日、前一日没数据：没有可比基线，安静跳过（首次回补期间不误报）
    _insert_dates(
        session, metadata, "kline_daily", "trade_date", [EXPECTED_TRADE_DATE] * 3
    )
    session.commit()

    report = await _run(session)

    assert report.day_drops == ()
    assert not any("只入库" in item.message for item in report.anomalies)


async def test_kline_daily_day_drop_respects_configured_threshold(db):
    metadata, session = db
    # 60/100 = 60%：默认 0.9 会报，配置成 0.5 就不报（阈值可调）
    _insert_dates(session, metadata, "kline_daily", "trade_date", [date(2026, 11, 19)] * 100)
    _insert_dates(
        session, metadata, "kline_daily", "trade_date", [EXPECTED_TRADE_DATE] * 60
    )
    session.commit()

    default_report = await _run(session)
    relaxed_report = await _run(session, kline_drop_ratio=0.5)

    assert len(default_report.day_drops) == 1
    assert relaxed_report.day_drops == ()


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

        async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal:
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
    assert len(TRADE_DATE_TABLES) == 20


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


def test_schedule_checks_cover_due_tasks():
    assert [spec.task_name for spec in SCHEDULE_CHECKS] == [
        "mandate-baseline",
        "auction-snapshot",
        "margin",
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

    statuses = {check.task_name: check.status for check in report.schedule}
    assert statuses["mandate-baseline"] == "ok"
    assert statuses["auction-snapshot"] == "ok"
    assert statuses["margin"] == "pending"  # 16:25 才到点，不是异常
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


# ---------------------------------------------------------------------------
# 8. 上游发布时点：龙虎榜 20:00 之前缺当日数据不算异常
# ---------------------------------------------------------------------------
def _insert_lhb(session: Session, metadata: MetaData, latest: date) -> None:
    for table in ("lhb_record", "lhb_stock_stat"):
        _insert_dates(session, metadata, table, "trade_date", [latest])
    session.commit()


def _lhb_tables(report):
    return [
        table
        for table in report.tables
        if table.table in ("lhb_record", "lhb_stock_stat")
    ]


async def test_lhb_before_publish_time_waits_instead_of_stale(db):
    """交易日 19:30、当日龙虎榜还没出（东财盘后陆续发布）→ 「等上游发布」，不是异常。"""
    metadata, session = db
    _insert_lhb(session, metadata, date(2026, 11, 19))

    report = await _run(session, now=_clock("2026-11-20", "19:30:00"))

    for table in _lhb_tables(report):
        assert table.status == "waiting", table
        assert table.to_payload()["publish_after"] == "20:00"
        # lag_days 如实显示（落后一个交易日），只是状态不判异常
        assert table.lag_days == 1
    assert not [
        item
        for item in report.anomalies
        if item.table in ("lhb_record", "lhb_stock_stat")
    ]


async def test_lhb_after_publish_time_is_stale(db):
    """同一交易日 20:01 仍没有（采集窗口已收尾）→ 照旧算落后异常。"""
    metadata, session = db
    _insert_lhb(session, metadata, date(2026, 11, 19))

    report = await _run(session, now=_clock("2026-11-20", "20:01:00"))

    for table in _lhb_tables(report):
        assert table.status == "stale", table
    messages = [item.message for item in report.anomalies]
    assert any("lhb_record 停在 2026-11-19" in message for message in messages)


async def test_lhb_missing_previous_day_is_still_stale(db):
    """到了次日 10:00 前一交易日仍缺 → 继续红，不能因为过了零点就放行。"""
    metadata, session = db
    _insert_lhb(session, metadata, date(2026, 11, 19))

    report = await _run(session, now=_clock("2026-11-21", "10:00:00"))

    for table in _lhb_tables(report):
        assert table.status == "stale", table
    assert any(item.table == "lhb_record" for item in report.anomalies)


async def test_lhb_not_reported_on_non_trading_day(db):
    """非交易日：最近交易日的数据齐了就不报异常。"""
    metadata, session = db
    _insert_lhb(session, metadata, EXPECTED_TRADE_DATE)

    report = await _run(session)  # NOW = 周日 11-23 01:20

    for table in _lhb_tables(report):
        assert table.status == "ok", table
    assert not [
        item
        for item in report.anomalies
        if item.table in ("lhb_record", "lhb_stock_stat")
    ]


def test_anomalies_carry_a_repair_advice():
    """每条异常都要能回答「能不能修」：三分类之外没有第四种。"""
    from app.system.domain.data_health import REPAIR_BY_TABLE, build_anomalies

    tables = tuple(
        TableFreshness(
            table=name,
            date_column="trade_date",
            rows=1,
            latest=date(2026, 11, 19),
            expected=EXPECTED_TRADE_DATE,
            lag_days=1,
            status="stale",
        )
        for name in ("zt_pool", "news")
    )
    anomalies = build_anomalies(
        tables,
        latest_rows={},
        baselines={},
        dirty_rows={},
        orphans={"capital_account": 1, "wake_policy": 2},
        principal_total=16,
        orphan_accounts=(),
    )
    assert {item.repair.mode for item in anomalies} <= {"auto", "manual", "none"}
    zt_pool = next(item for item in anomalies if item.table == "zt_pool")
    assert zt_pool.repair.mode == "auto"
    assert zt_pool.repair.action == REPAIR_BY_TABLE["zt_pool"].description
    news = next(item for item in anomalies if item.table == "news")
    assert news.repair.mode == "none"
    assert news.repair.reason and "上游" in news.repair.reason
    assert all(
        item.repair.mode == "auto" or item.repair.reason for item in anomalies
    )


# ---------------------------------------------------------------------------
# 9. 孤儿账户归档：只归档不删行，守卫拦「还在交易的账户」
# ---------------------------------------------------------------------------
async def _archive(session, account_id: int, *, dry_run: bool, audited=None):
    from app.system.application.orphan_account_archive import ArchiveOrphanAccount

    async def _audit_entry(entry):
        if audited is not None:
            audited.append(entry)

    return await ArchiveOrphanAccount(
        SqlDataHealthRepository(_SyncSession(session))
    ).execute(
        account_id,
        dry_run=dry_run,
        audit=_audit_entry,
        actor_id="7",
        actor_name="admin:root",
    )


def _account_row(session: Session, metadata: MetaData, account_id: int = 0) -> dict:
    table = metadata.tables["capital_account"]
    query = table.select()
    if account_id:
        query = query.where(table.c.id == account_id)
    return dict(session.execute(query).mappings().one())


async def test_orphan_archive_dry_run_previews_without_writing(db):
    metadata, session = db
    session.execute(
        metadata.tables["capital_account"].insert(),
        [
            {
                "id": 314,
                "principal_id": 999151,
                "name": "自助入账验证",
                "cash": Decimal("200000.00"),
                "frozen_cash": Decimal(0),
            },
            {
                "id": 315,
                "principal_id": 1,
                "name": "真实账户",
                "cash": Decimal(1),
                "frozen_cash": Decimal(0),
            },
        ],
    )
    session.commit()

    outcome = await _archive(session, 314, dry_run=True)

    assert outcome.applied is False
    assert outcome.dry_run is True
    assert outcome.allowed is True
    preview = outcome.preview
    assert preview["account_id"] == 314
    assert preview["deletes_rows"] is False
    assert preview["would_archive_rows"] == 1
    assert preview["active_accounts_before"] == 2
    assert preview["active_accounts_after"] == 1
    assert preview["cash"] == "200000.00"
    assert _account_row(session, metadata, 314)["archived_at"] is None  # dry_run 一行没写


async def test_orphan_archive_sets_archived_at_only(db):
    metadata, session = db
    session.execute(
        metadata.tables["capital_account"].insert(),
        {
            "id": 320,
            "principal_id": 999151,
            "name": "自助入账验证",
            "cash": Decimal("200000.00"),
            "frozen_cash": Decimal(0),
        },
    )
    session.commit()
    audited: list = []

    outcome = await _archive(session, 320, dry_run=False, audited=audited)

    assert outcome.applied is True
    # 只归档：行和钱都还在，只是多了归档时间
    row = _account_row(session, metadata, 320)
    assert row["archived_at"] is not None
    assert row["cash"] == Decimal("200000.00")
    assert len(audited) == 1
    assert audited[0].action == "admin.data_health.orphan-archive"
    assert audited[0].subject_id == "320"


async def test_orphan_archive_refuses_account_with_open_positions(db):
    metadata, session = db
    session.execute(
        metadata.tables["capital_account"].insert(),
        {"id": 1, "principal_id": 99, "name": "有仓位", "cash": Decimal(1000)},
    )
    session.execute(
        metadata.tables["oms_position"].insert(),
        {"id": 1, "account_id": 1, "code": "600000", "qty_total": Decimal(100)},
    )
    session.commit()

    outcome = await _archive(session, 1, dry_run=False)

    assert outcome.applied is False
    assert outcome.allowed is False
    assert "未平仓持仓" in (outcome.refusal or "")
    assert _account_row(session, metadata)["archived_at"] is None


async def test_orphan_archive_refuses_account_with_frozen_cash(db):
    metadata, session = db
    session.execute(
        metadata.tables["capital_account"].insert(),
        {
            "id": 2,
            "principal_id": 99,
            "name": "挂单中",
            "cash": Decimal(1000),
            "frozen_cash": Decimal(500),
        },
    )
    session.commit()

    outcome = await _archive(session, 2, dry_run=True)

    assert outcome.allowed is False
    assert "冻结资金" in (outcome.refusal or "")


async def test_orphan_archive_refuses_a_live_account(db):
    """principal 还在的账户不是孤儿，归档会误伤真实用户资产。"""
    metadata, session = db
    session.execute(metadata.tables["principal"].insert(), {"id": 1})
    session.execute(
        metadata.tables["capital_account"].insert(),
        {"id": 3, "principal_id": 1, "name": "真实账户", "cash": Decimal(1000)},
    )
    session.commit()

    outcome = await _archive(session, 3, dry_run=False)

    assert outcome.allowed is False
    assert "不是孤儿账户" in (outcome.refusal or "")
    assert _account_row(session, metadata)["archived_at"] is None


async def test_open_source_gaps_looks_back_recent_trading_days(db):
    """缺口不只看 `expected` 当天：前几个交易日未解决的仍要报，已解决/太旧的不报。"""
    metadata, session = db
    gap = metadata.tables["market_data_gap"]
    at = datetime(2026, 11, 23, 15, 10, tzinfo=CN_TZ)
    session.execute(
        gap.insert(),
        [
            # 当天未解决 → 报
            {"trade_date": EXPECTED_TRADE_DATE, "data_point": "index", "code": "sh",
             "source": "", "error_type": "all_sources_failed", "attempts": 2,
             "first_seen_at": at, "last_seen_at": at, "resolved_at": None},
            # 当天已解决 → 不报
            {"trade_date": EXPECTED_TRADE_DATE, "data_point": "pools", "code": "",
             "source": "eastmoney", "error_type": "timeout", "attempts": 1,
             "first_seen_at": at, "last_seen_at": at, "resolved_at": at},
            # 前一个交易日未解决（16:25 跑过收盘/次日才补跑的场景）→ 仍要报
            {"trade_date": date(2026, 11, 19), "data_point": "margin", "code": "",
             "source": "eastmoney", "error_type": "timeout", "attempts": 1,
             "first_seen_at": at, "last_seen_at": at, "resolved_at": None},
            # 超出回看窗口的旧缺口 → 不报
            {"trade_date": date(2026, 11, 2), "data_point": "margin", "code": "",
             "source": "eastmoney", "error_type": "timeout", "attempts": 1,
             "first_seen_at": at, "last_seen_at": at, "resolved_at": None},
        ],
    )
    session.commit()

    report = await _run(session)

    assert {(g.trade_date, g.data_point) for g in report.source_gaps} == {
        (EXPECTED_TRADE_DATE, "index"),
        (date(2026, 11, 19), "margin"),
    }
    assert any("采集缺口" in item.message for item in report.anomalies)
    by_point = {g.data_point: g for g in report.source_gaps}
    assert by_point["index"].attempts == 2


async def test_auction_process_gap_is_visible_and_filterable(db):
    """S4：`auction_process` 不需要额外注册数据点枚举——写进 gap 表就能在管理端看到。

    覆盖 `GET /admin/datasources/gaps?data_point=auction_process` 的两段：
    仓储 `open_source_gaps` 原样返回该点，路由按 `data_point` 过滤后只剩该点。
    """
    metadata, session = db
    gap = metadata.tables["market_data_gap"]
    today = now_cn().date()
    at = datetime.now(CN_TZ)
    session.execute(
        gap.insert(),
        [
            # 整帧失败写下的缺口（S3 `CollectAuctionProcess._record_gap` 的形状）→ 报
            {"trade_date": today, "data_point": "auction_process", "code": "",
             "source": "", "error_type": "timeout", "attempts": 2,
             "first_seen_at": at, "last_seen_at": at, "resolved_at": None},
            # 同时存在别家缺口，验证过滤只留下 auction_process
            {"trade_date": today, "data_point": "index", "code": "sh",
             "source": "eastmoney", "error_type": "empty", "attempts": 1,
             "first_seen_at": at, "last_seen_at": at, "resolved_at": None},
        ],
    )
    session.commit()

    store = SqlDataHealthRepository(_SyncSession(session))
    gaps = await store.open_source_gaps(since=today - timedelta(days=7), until=today)
    assert {(g.data_point, g.error_type) for g in gaps} == {
        ("auction_process", "timeout"),
        ("index", "empty"),
    }

    payload = await admin_datasource_routes.admin_source_gaps(
        _admin=None,  # type: ignore[arg-type]  # 路由体不读管理员对象，只做会话与过滤
        session=_SyncSession(session),  # type: ignore[arg-type]
        data_point="auction_process",
    )

    assert payload["data"]["count"] == 1
    assert payload["data"]["gaps"] == [
        {
            "trade_date": today.isoformat(),
            "data_point": "auction_process",
            "code": "",
            "source": "",
            "error_type": "timeout",
            "attempts": 2,
            "first_seen_at": payload["data"]["gaps"][0]["first_seen_at"],
            "last_seen_at": payload["data"]["gaps"][0]["last_seen_at"],
        }
    ]


# ---------------------------------------------------------------------------
# LHB 投资者分类行 code 巡检（item 60）
# ---------------------------------------------------------------------------

CATEGORY_CODE = "10000128629"
SEVERE_REASON = "严重异常期间日收盘价格跌幅偏离值累计达到50%的证券"
REAL_SEAT_NAMES = ("深股通投资者", "其他自然人", "中小投资者", "自然人", "机构投资者")


def _lhb_record(
    session: Session,
    metadata: MetaData,
    *,
    trade_date: date,
    trade_id: str,
    code: str = "300044",
    reason: str | None,
) -> None:
    session.execute(
        metadata.tables["lhb_record"].insert(),
        {"trade_date": trade_date, "trade_id": trade_id, "code": code, "reason": reason},
    )


def _lhb_seats(
    session: Session,
    metadata: MetaData,
    *,
    trade_date: date,
    trade_id: str,
    seat_codes: tuple[str | None, ...],
    seat_names: tuple[str, ...],
) -> None:
    session.execute(
        metadata.tables["lhb_seat"].insert(),
        [
            {
                "trade_date": trade_date,
                "trade_id": trade_id,
                "seat_code": seat_code,
                "seat_name": seat_name,
            }
            for seat_code, seat_name in zip(seat_codes, seat_names, strict=True)
        ],
    )


def _category_anomalies(report) -> list:
    return [
        item
        for item in report.anomalies
        if "投资者分类行" in item.message or "分类行" in item.message
    ]


async def test_investor_category_seat_with_known_code_is_not_reported(db):
    """严重异常榜的席位仍带已知分类 code：剔除判据生效，不应有任何分类行异常。"""
    metadata, session = db
    _lhb_record(
        session, metadata, trade_date=EXPECTED_TRADE_DATE, trade_id="100454292", reason=SEVERE_REASON
    )
    _lhb_seats(
        session,
        metadata,
        trade_date=EXPECTED_TRADE_DATE,
        trade_id="100454292",
        seat_codes=(CATEGORY_CODE,) * 5,
        seat_names=REAL_SEAT_NAMES,
    )
    session.commit()

    report = await _run(session)

    assert _category_anomalies(report) == []
    # 原始事实也核对：这条记录确实被巡检到了（不是「没查到所以不报」）
    facts = await SqlDataHealthRepository(_SyncSession(session)).investor_category_seat_records(
        20, until=EXPECTED_TRADE_DATE
    )
    assert [(f.trade_date, f.trade_id, f.seat_rows, f.category_code_rows) for f in facts] == [
        (EXPECTED_TRADE_DATE, "100454292", 5, 5)
    ]


async def test_investor_category_seat_missing_code_warns(db):
    """上游换了分类行 code（名称还在）：code 判据失效，必须报 warn 并指出名称兜底。"""
    metadata, session = db
    _lhb_record(
        session, metadata, trade_date=EXPECTED_TRADE_DATE, trade_id="100460329", reason=SEVERE_REASON
    )
    _lhb_seats(
        session,
        metadata,
        trade_date=EXPECTED_TRADE_DATE,
        trade_id="100460329",
        seat_codes=("99999999999",) * 5,
        seat_names=REAL_SEAT_NAMES,
    )
    session.commit()

    report = await _run(session)

    [anomaly] = _category_anomalies(report)
    assert anomaly.severity == "warn"
    assert str(EXPECTED_TRADE_DATE) in anomaly.message
    assert "100460329" in anomaly.message
    assert CATEGORY_CODE in anomaly.message
    assert "名称命中分类行" in anomaly.message
    assert anomaly.repair.mode == "manual"
    assert "lhb.py" in anomaly.repair.action  # 修复建议指向判据常量所在文件


async def test_investor_category_seat_missing_code_and_name_warns_total_failure(db):
    """code 与名称都不命中：剔除判据可能完全失效，同样要可见（warn，不是静默）。"""
    metadata, session = db
    _lhb_record(
        session,
        metadata,
        trade_date=EXPECTED_TRADE_DATE,
        trade_id="1001",
        code="000826",
        reason=SEVERE_REASON,
    )
    _lhb_seats(
        session,
        metadata,
        trade_date=EXPECTED_TRADE_DATE,
        trade_id="1001",
        seat_codes=("888888", "888889"),
        seat_names=("某营业部", "另一营业部"),
    )
    session.commit()

    report = await _run(session)

    [anomaly] = _category_anomalies(report)
    assert anomaly.severity == "warn"
    assert "完全失效" in anomaly.message


async def test_investor_category_seat_old_records_outside_window_are_quiet(db):
    """窗口只回看最近 N 个 LHB 交易日：窗口外的旧记录不再报（判据换码应看新数据）。

    构造 20 个更新交易日 + 1 个更早的严重异常记录（无分类 code）：旧记录落在
    lookback=20 的窗口外，巡检安静；若把窗口写死成全表扫描，本用例变红。
    """
    metadata, session = db
    old_day = date(2026, 10, 1)
    _lhb_record(session, metadata, trade_date=old_day, trade_id="OLD", reason=SEVERE_REASON)
    _lhb_seats(
        session,
        metadata,
        trade_date=old_day,
        trade_id="OLD",
        seat_codes=("999",),
        seat_names=("某营业部",),
    )
    for offset in range(20):
        day = EXPECTED_TRADE_DATE - timedelta(days=offset)
        _lhb_record(session, metadata, trade_date=day, trade_id=f"T{offset}", reason="日涨幅偏离值达到7%的前5只证券")
        _lhb_seats(
            session,
            metadata,
            trade_date=day,
            trade_id=f"T{offset}",
            seat_codes=("10000000001",),
            seat_names=("某营业部",),
        )
    session.commit()

    report = await _run(session)

    assert _category_anomalies(report) == []


async def test_investor_category_seat_record_without_seats_is_quiet(db):
    """严重异常记录一条席位都没有：属采集完整性（表新鲜度负责），这里不重复报。"""
    metadata, session = db
    _lhb_record(
        session, metadata, trade_date=EXPECTED_TRADE_DATE, trade_id="1002", reason=SEVERE_REASON
    )
    session.commit()

    report = await _run(session)

    assert _category_anomalies(report) == []


async def test_investor_category_seat_future_dirty_row_does_not_anchor_window(db):
    """未来日期的脏行不得把巡检窗口锚到未来（评审 P2 回归）。

    构造：严重异常记录（席位无已知分类 code，本应 warn）在 2026-11-01 + 之后 19 个
    正常 LHB 日（11-02~11-20，恰好凑满「≤ 最近交易日」的 20 日窗口）+ 一条
    `2027-01-01` 的未来脏行。窗口没有上界时，`DISTINCT trade_date` 倒序前 20 个 =
    2027-01-01 + 11-20~11-02，严重异常记录（11-01）被挤出窗口 → 巡检静默不报（红）；
    加上「≤ 最近交易日（2026-11-20）」上界后窗口回到 11-01~11-20，旧 code 记录仍被
    巡检到 → warn（绿）。
    """
    metadata, session = db
    severe_day = date(2026, 11, 1)
    _lhb_record(session, metadata, trade_date=severe_day, trade_id="SEV", reason=SEVERE_REASON)
    _lhb_seats(
        session,
        metadata,
        trade_date=severe_day,
        trade_id="SEV",
        seat_codes=("99999999999",),
        seat_names=("某营业部",),
    )
    for offset in range(1, 20):  # 2026-11-02 ~ 2026-11-20
        day = severe_day + timedelta(days=offset)
        _lhb_record(
            session,
            metadata,
            trade_date=day,
            trade_id=f"N{offset}",
            reason="日涨幅偏离值达到7%的前5只证券",
        )
        _lhb_seats(
            session,
            metadata,
            trade_date=day,
            trade_id=f"N{offset}",
            seat_codes=("10000000001",),
            seat_names=("某营业部",),
        )
    # 未来日期的普通榜脏行：不得占用巡检窗口
    _lhb_record(
        session,
        metadata,
        trade_date=date(2027, 1, 1),
        trade_id="FUT",
        reason="日涨幅偏离值达到7%的前5只证券",
    )
    session.commit()

    report = await _run(session)

    [anomaly] = _category_anomalies(report)
    assert anomaly.severity == "warn"
    assert str(severe_day) in anomaly.message


async def test_investor_category_seat_null_reason_record_is_invisible_and_quiet(db):
    """reason 为 NULL 的严重异常榜记录巡检看不到（当前选择的已知盲区，防回归）。

    巡检按 `reason LIKE '%严重异常%'` 圈定榜单；reason 缺失的记录不会被选中，因此
    即使席位里没有分类 code 也安静不报。这是**有意选择**：reason 是上游自由文本，
    缺失时无法判定该记录是不是分类行榜；宁可漏报这一条，也不把「所有无 reason 的
    榜」都当严重异常榜误报（换文案/换 code 的残余风险见 docs/roadmap.md 三·六 P14）。
    本用例锁住该语义——将来若改判据（如按席位名兜底圈定），这里会红，需同步设计。
    """
    metadata, session = db
    _lhb_record(
        session, metadata, trade_date=EXPECTED_TRADE_DATE, trade_id="NULLREASON", reason=None
    )
    _lhb_seats(
        session,
        metadata,
        trade_date=EXPECTED_TRADE_DATE,
        trade_id="NULLREASON",
        seat_codes=("99999999999",),
        seat_names=("某营业部",),
    )
    session.commit()

    report = await _run(session)

    assert _category_anomalies(report) == []


async def test_schedule_margin_uses_configured_at(db):
    """后台把 margin 时点改到 16:50 后，16:30 守卫应是 pending 而不是 missing。"""
    _metadata, session = db
    report = await _run(
        session,
        now=_clock("2026-11-23", "16:30:00"),
        schedule_at=lambda name, default: time(16, 50) if name == "margin" else default,
    )

    check = _schedule(report)["margin"]
    assert check.status == "pending"
    assert check.due_at == time(16, 50)
    assert not any("margin 到 16:50 仍未执行" in item.message for item in report.anomalies)


async def test_schedule_margin_disabled_is_skipped_not_missing(db):
    """后台停用 margin 后，守卫不能每天误报「到点仍未执行」。"""
    _metadata, session = db
    report = await _run(
        session,
        now=_clock("2026-11-23", "16:30:00"),
        schedule_enabled=lambda name: name != "margin",
    )

    check = _schedule(report)["margin"]
    assert check.status == "skipped"
    assert check.severity == "ok"
    assert not any("margin 到 16:25 仍未执行" in item.message for item in report.anomalies)


async def test_weekly_schedule_labels_resolve_real_tables(db):
    """09:20 / 09:25 / 16:25 三个时点检查必须落到真实表名（sector_member / securities）。

    `sector_member` / `float_shares` 是任务名，不是表名：按表名查会永远 0 行，
    守卫会把一个正常跑过的基准/股本任务误报成「成功但 0 行」。
    """
    _metadata, session = db
    await _run(session, now=_clock("2026-11-23", "09:30:00"))

    from app.system.domain.data_health import SCHEDULE_CHECKS

    for spec in SCHEDULE_CHECKS:
        if spec.table is not None:
            assert spec.table in {item.table for item in TABLE_SPECS}, spec.table
