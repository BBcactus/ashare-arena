"""后台审计检索（`GET /api/v1/admin/audit`）：过滤、分页、时间窗、权限。

审计是 append-only 的「发生过什么」，后台只给读。这里不连库：`FakeSession` 记录
SQLAlchemy 语句，直接断言「拼出来的 where / limit / offset 是什么」——这层最容易
出的错是 count 与数据页用了两套 where（`total` 与翻页对不上），所以两边都要看。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar

import pytest
from sqlalchemy.dialects import postgresql
from starlette.requests import Request

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.audit.store import list_audit_page
from app.shared.events.domain.models import EventRecord
from app.shared.kernel.errors import DomainError, Forbidden, Unauthorized
from app.shared.kernel.time import to_beijing_iso
from app.system.api import admin_audit_routes
from app.system.api.admin_audit_routes import admin_audit_trace, admin_list_audit

SINCE = datetime(2026, 11, 1, 1, 30, tzinfo=UTC)


class FakeResult:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def scalars(self) -> list[SimpleNamespace]:
        return self._rows


class FakeSession:
    """只够 `list_audit_page` 用：先 `scalar(count)` 再 `execute(rows)`。"""

    def __init__(self, *, total: int = 0, rows: list[SimpleNamespace] | None = None) -> None:
        self.total = total
        self.rows = rows or []
        self.statements: list = []

    async def scalar(self, stmt):
        self.statements.append(stmt)
        return self.total

    async def execute(self, stmt):
        self.statements.append(stmt)
        return FakeResult(self.rows)


def _row(audit_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=audit_id,
        actor_type="admin",
        actor_id="admin-1",
        action="admin.risk.kill_switch",
        subject_type="system",
        subject_id="kill_switch",
        trace_id="trace-1",
        result="success",
        detail={"enabled": True, "reason": "事故演练"},
        created_at=datetime(2026, 11, 20, 2, 0, tzinfo=UTC),
        client_ip="10.0.0.9",
        user_agent="Mozilla/5.0",
    )


def _sql(stmt) -> tuple[str, list]:
    compiled = stmt.compile(dialect=postgresql.dialect())
    return str(compiled), list(compiled.params.values())


async def test_count_and_page_share_one_where():
    """`total` 必须和数据页同一 where——两份 where 各自拼是分页对不上的经典来源。"""
    session = FakeSession(total=3)

    await list_audit_page(
        session,
        page=1,
        page_size=10,
        action="place_order",
        actor_type="agent",
        subject_type="order",
        result="rejected",
        since=SINCE,
    )

    count_stmt, rows_stmt = session.statements
    for stmt in (count_stmt, rows_stmt):
        sql, params = _sql(stmt)
        for predicate in (
            "audit_log.action =",
            "audit_log.actor_type =",
            "audit_log.subject_type =",
            "audit_log.result =",
            "audit_log.created_at >=",
        ):
            assert predicate in sql, f"{predicate} 没进 where：{sql}"
        assert {"place_order", "agent", "order", "rejected", SINCE} <= set(params)


async def test_no_filter_means_no_where():
    session = FakeSession(total=0)

    await list_audit_page(session)

    for stmt in session.statements:
        sql, _ = _sql(stmt)
        assert "WHERE" not in sql


async def test_pagination_total_pages_and_offset():
    session = FakeSession(total=137, rows=[_row(3), _row(2)])

    paged = await list_audit_page(session, page=3, page_size=20)

    assert (paged["total"], paged["page"], paged["page_size"], paged["total_pages"]) == (
        137,
        3,
        20,
        7,
    )
    assert [item["id"] for item in paged["items"]] == [3, 2]
    _, rows_stmt = session.statements
    sql, params = _sql(rows_stmt)
    assert "LIMIT" in sql and "OFFSET" in sql
    assert {20, 40} <= set(params)  # limit=20、offset=(3-1)*20


async def test_page_beyond_last_clamps_to_last_page():
    """翻过头收敛到最后一页，别给前端一片空白。"""
    session = FakeSession(total=137)

    paged = await list_audit_page(session, page=99, page_size=20)

    assert paged["page"] == 7
    _, rows_stmt = session.statements
    _, params = _sql(rows_stmt)
    assert {20, 120} <= set(params)  # offset=(7-1)*20


async def test_detail_is_returned_verbatim():
    session = FakeSession(total=1, rows=[_row(9)])

    paged = await list_audit_page(session)

    assert paged["items"][0]["detail"] == {"enabled": True, "reason": "事故演练"}
    # HTTP 出口统一北京时间：库里 UTC 02:00 → `+08:00`（docs/standards/time.md §2）
    assert paged["items"][0]["created_at"] == to_beijing_iso(
        datetime(2026, 11, 20, 2, 0, tzinfo=UTC)
    )


async def test_endpoint_keeps_flat_paging_and_adds_envelope():
    """扁平字段保留（历史契约），另附嵌套 `pagination`（item 106 起统一信封）。

    改契约的原因：管理端这 5 个列表原来只有扁平页，而市场/agent 侧是
    `{items, pagination}`，前端得记两套。item 106 选择**加而不删**——扁平字段继续
    可读，嵌套信封作为唯一口径；删扁平字段属后续切片，届时同步前端读法。
    """
    body = await admin_list_audit(None, FakeSession(total=1, rows=[_row(1)]))

    assert body["code"] == 0
    flat = {"items", "total", "page", "page_size", "total_pages"}
    assert flat <= set(body["data"])  # 扁平字段一个都不能少
    assert body["data"]["total"] == 1
    assert body["data"]["pagination"] == {"page": 1, "page_size": 50, "total": 1, "total_pages": 1}


async def test_since_window_is_utc():
    """`+08:00` 与无时区（按上海墙上时间）都必须归一到同一 UTC 时刻。"""
    session = FakeSession()

    await admin_list_audit(None, session, since="2026-11-01T09:30:00+08:00")
    _, params = _sql(session.statements[0])
    assert SINCE in params


async def test_naive_since_is_shanghai_time():
    session = FakeSession()

    await admin_list_audit(None, session, since="2026-11-01T09:30:00")

    _, params = _sql(session.statements[0])
    assert SINCE in params


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"actor_type": "human"}, "actor_type"),
        ({"result": "ok"}, "result"),
        ({"since": "昨天"}, "since"),
        ({"until": "2026-13-01T00:00:00"}, "until"),
    ],
)
async def test_bad_filter_values_are_400(kwargs, field):
    """过滤值是枚举：拼错不能静悄悄返回空列表。"""
    with pytest.raises(DomainError) as exc:
        await admin_list_audit(None, FakeSession(), **kwargs)

    assert exc.value.http_status == 400
    assert exc.value.code == "audit.invalid_filter"
    assert field in exc.value.message


def _request(*, csrf: bool = True, cookie: str | None = None) -> Request:
    headers = []
    if csrf:
        headers.append((b"x-admin-request", b"1"))
    if cookie is not None:
        headers.append((b"cookie", f"{settings.admin_cookie_name}={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/audit",
            "headers": headers,
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )


@pytest.mark.asyncio
async def test_audit_read_requires_login():
    with pytest.raises(Unauthorized):
        await admin_deps.require_admin("audit:log:read")(_request())


@pytest.mark.asyncio
async def test_audit_read_denies_role_without_permission(monkeypatch: pytest.MonkeyPatch):
    """登录了但角色没有 `audit:log:read` → 403，detail 里带上缺的权限点。"""

    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    class FakeAuth:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal:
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
            role = AdminRole("analyst", "只读分析", ("market:data:read",))
            return AdminPrincipal(
                user=user, role=role, session_id="s-1", permissions=role.permissions
            )

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", FakeAuth)

    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin("audit:log:read")(_request(cookie="tok"))

    assert exc.value.detail["permission"] == "audit:log:read"


def test_audit_router_is_read_only_and_permission_guarded():
    """审计端点只有三条 GET 且各自挂着权限点——加 PUT/DELETE 就是破坏 append-only。"""
    routes = admin_audit_routes.router.routes

    assert [route.path for route in routes] == [
        "/api/v1/admin/audit",
        "/api/v1/admin/audit/trace/{trace_id}",
        "/api/v1/admin/audit/export",
    ]
    assert [sorted(route.methods) for route in routes] == [["GET"]] * 3
    permissions = {
        getattr(dep.call, "permission", None)
        for route in routes
        for dep in route.dependant.dependencies
    }
    # 检索与 trace 视图同权（都是「看」），导出单独授权（把数据搬出系统）
    assert permissions - {None} == {"audit:log:read", "audit:log:export"}
    assert [
        getattr(dep.call, "permission", None)
        for route in routes
        for dep in route.dependant.dependencies
        if getattr(dep.call, "permission", None)
    ] == ["audit:log:read", "audit:log:read", "audit:log:export"]


# ---- trace 视图（`GET /admin/audit/trace/{trace_id}`）---------------------


class FakeEventStore:
    """`SqlEventStore.list_events_by_trace` 的替身：trace 视图只用到这一个方法。"""

    events: ClassVar[list] = []

    def __init__(self, session) -> None:
        self.session = session

    async def list_events_by_trace(self, trace_id: str, limit: int = 100) -> list:
        return list(FakeEventStore.events[:limit])


def _event(event_id: int, minute: int, second: int) -> EventRecord:
    return EventRecord(
        id=event_id,
        type="order.placed",
        severity=2,
        subject_type="order",
        subject_id="o-1",
        payload={"code": "600519"},
        dedupe_key=f"k-{event_id}",
        origin="agent:1",
        trace_id="trace-1",
        as_of=datetime(2026, 11, 20, 2, minute, second, tzinfo=UTC),
        created_at=datetime(2026, 11, 20, 2, minute, second, tzinfo=UTC),
    )


def _audit_row(audit_id: int, action: str, second: int) -> SimpleNamespace:
    row = _row(audit_id)
    row.action = action
    row.created_at = datetime(2026, 11, 20, 2, 0, second, tzinfo=UTC)
    return row


async def test_trace_view_is_ascending_with_summary(monkeypatch: pytest.MonkeyPatch):
    """一条链路按 id 升序（业务先后），summary 的计数/动作/时长对得上。"""
    rows = [
        _audit_row(1, "order.place", 0),
        _audit_row(2, "risk.check", 10),
        _audit_row(3, "match.fill", 40),
    ]
    FakeEventStore.events = [_event(7, 0, 20), _event(8, 0, 30)]
    monkeypatch.setattr(admin_audit_routes, "SqlEventStore", FakeEventStore)

    body = await admin_audit_trace(None, FakeSession(rows=rows), "trace-1")

    data = body["data"]
    assert [item["id"] for item in data["audit"]] == [1, 2, 3]
    assert [item["id"] for item in data["events"]] == [7, 8]
    assert data["summary"] == {
        "audit_count": 3,
        "event_count": 2,
        "actions": ["order.place", "risk.check", "match.fill"],
        "first_at": to_beijing_iso(datetime(2026, 11, 20, 2, 0, tzinfo=UTC)),
        "last_at": to_beijing_iso(datetime(2026, 11, 20, 2, 0, 40, tzinfo=UTC)),
        "duration_ms": 40_000,
        "truncated": False,
    }


async def test_trace_view_without_audit_is_404(monkeypatch: pytest.MonkeyPatch):
    FakeEventStore.events = []
    monkeypatch.setattr(admin_audit_routes, "SqlEventStore", FakeEventStore)

    with pytest.raises(DomainError) as exc:
        await admin_audit_trace(None, FakeSession(rows=[]), "trace-x")

    assert exc.value.code == "audit.trace_not_found"
    assert exc.value.http_status == 404


async def test_trace_view_without_events_is_200(monkeypatch: pytest.MonkeyPatch):
    """没有对应事件是常态（不是每条审计都发事件），不能报 404。"""
    FakeEventStore.events = []
    monkeypatch.setattr(admin_audit_routes, "SqlEventStore", FakeEventStore)

    body = await admin_audit_trace(None, FakeSession(rows=[_row(1)]), "trace-1")

    assert body["data"]["events"] == []
    assert body["data"]["summary"]["event_count"] == 0


async def test_trace_view_marks_truncation(monkeypatch: pytest.MonkeyPatch):
    rows = [_audit_row(i, "order.place", i) for i in range(1, 4)]
    FakeEventStore.events = []
    monkeypatch.setattr(admin_audit_routes, "SqlEventStore", FakeEventStore)
    monkeypatch.setattr(admin_audit_routes, "TRACE_AUDIT_LIMIT", 2)

    body = await admin_audit_trace(None, FakeSession(rows=rows), "trace-1")

    assert body["data"]["summary"]["audit_count"] == 2
    assert body["data"]["summary"]["truncated"] is True
