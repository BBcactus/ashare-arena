"""管理端通知通道（`docs/admin-console.md` §3.4）：全站检索 / 统计 / 通道状态 / 测试消息。

不连库：`FakeRepo` 实现 `AdminNotificationPort` 的四个方法，断言的是**口径与边界**：

1. 过滤条件作用于结果（收件人 / kind / severity / 已读各一条），`total` 是筛选后的总数，
   不是当页条数；页码越界收敛到最后一页（与用户侧同一口径）。
2. 统计的 `by_kind` / `by_severity` / `by_channel` 与行数据对得上，`unread` 只数 `read_at IS NULL`。
3. `POST /test` 不传收件人 → 按管理员用户名反查 `user_account`；查不到 422，不猜。
   `kind` 只接受 `test`，且 `test` **不在**事件白名单里（防任何同名事件伪造自检消息）。
4. `channels` 现在只有站内信 enabled；邮件 / 短信 / webhook 未配置就是 false——
   这条是防回归的，接通道时要同步改断言，而不是让页面先骗人。
5. 四个端点各挂对权限点；`viewer` 读 403，`analyst` 发测试 403。
"""
from __future__ import annotations

import dataclasses
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from starlette.requests import Request

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.notification.api import admin_routes
from app.notification.application.admin import (
    RECIPIENT_UNRESOLVED,
    SEVERITY_INVALID,
    TEST_KIND_INVALID,
    ListAdminNotifications,
    ListChannels,
    NotificationStats,
    SendTestNotification,
)
from app.notification.domain.models import Notification, NotificationKind
from app.notification.infrastructure.templates import NOTIFY_EVENT_TYPES
from app.shared.kernel.errors import Forbidden, InvalidArgument

NOW = datetime(2026, 11, 22, 2, 0, tzinfo=UTC)
BEIJING = "2026-11-22 10:00:00"

READ_PERMISSION = "notification:notification:read"
WRITE_PERMISSION = "notification:notification:write"


def _row(
    row_id: int,
    *,
    recipient_user_id: int = 1,
    kind: str = NotificationKind.RISK_ALERT,
    severity: int = 0,
    read_at: datetime | None = None,
    channel: str = "inbox",
    created_at: datetime = NOW,
) -> Notification:
    return Notification(
        id=row_id,
        recipient_user_id=recipient_user_id,
        kind=kind,
        severity=severity,
        title=f"title-{row_id}",
        body=f"body-{row_id}",
        payload={"row": row_id},
        channel=channel,
        event_id=None,
        dedupe_key=None,
        read_at=read_at,
        created_at=created_at,
    )


class FakeRepo:
    """内存版管理端仓储；过滤规则与 SQL 实现保持同一份语义。"""

    def __init__(
        self,
        rows: list[Notification] | None = None,
        *,
        usernames: dict[int, str] | None = None,
        user_ids: dict[str, int] | None = None,
    ) -> None:
        self.rows = list(rows or [])
        self.username_map = usernames or {}
        self.user_id_map = user_ids or {}
        self.added: list[Notification] = []
        self.calls: list[dict] = []

    @staticmethod
    def _match(row: Notification, query: dict) -> bool:
        recipient = query.get("recipient_user_id")
        if recipient is not None and row.recipient_user_id != recipient:
            return False
        if query.get("kind") is not None and row.kind != query["kind"]:
            return False
        if query.get("severity") is not None and row.severity != query["severity"]:
            return False
        read = query.get("read")
        if read is True and row.read_at is None:
            return False
        if read is False and row.read_at is not None:
            return False
        if query.get("channel") is not None and row.channel != query["channel"]:
            return False
        if query.get("since") is not None and row.created_at < query["since"]:
            return False
        return not (query.get("until") is not None and row.created_at > query["until"])

    async def list_admin(self, **query) -> tuple[list[Notification], int]:
        self.calls.append(query)
        matched = [row for row in self.rows if self._match(row, query)]
        matched.sort(key=lambda row: row.id or 0, reverse=True)
        total = len(matched)
        start = (query["page"] - 1) * query["page_size"]
        return matched[start : start + query["page_size"]], total

    async def admin_stats(self, *, since=None, until=None) -> dict:
        query = {"since": since, "until": until}
        rows = [row for row in self.rows if self._match(row, query)]

        def grouped(attr: str) -> dict[str, int]:
            counts: dict[str, int] = {}
            for row in rows:
                key = str(getattr(row, attr))
                counts[key] = counts.get(key, 0) + 1
            return counts

        return {
            "total": len(rows),
            "unread": sum(1 for row in rows if row.read_at is None),
            "by_kind": grouped("kind"),
            "by_severity": grouped("severity"),
            "by_channel": grouped("channel"),
        }

    async def usernames(self, user_ids) -> dict[int, str]:
        return {
            user_id: self.username_map[user_id]
            for user_id in set(user_ids)
            if user_id in self.username_map
        }

    async def user_id_for_username(self, username: str) -> int | None:
        return self.user_id_map.get(username)

    async def add(self, notification: Notification) -> Notification | None:
        self.added.append(notification)
        row = dataclasses.replace(
            notification,
            id=max((row.id or 0 for row in self.rows), default=0) + 1,
            created_at=NOW,
        )
        self.rows.append(row)
        return row

    # 其余 NotificationPort 方法本片不用；显式留空避免 FutureWarning 式的「以为实现了」

    async def mark_read(self, user_id, notification_id, *, now):  # pragma: no cover
        raise NotImplementedError

    async def mark_all_read(self, user_id, *, now):  # pragma: no cover
        raise NotImplementedError

    async def list_for_user(self, user_id, **kwargs):  # pragma: no cover
        raise NotImplementedError

    async def unread_counts(self, user_id):  # pragma: no cover
        raise NotImplementedError

    async def agent_contact(self, agent_id):  # pragma: no cover
        raise NotImplementedError

    async def agent_id_for_account(self, account_id):  # pragma: no cover
        raise NotImplementedError


# ---------------- 列表过滤 / 分页 ----------------


@pytest.mark.parametrize(
    ("filter_name", "filter_value", "expected_ids"),
    [
        ("recipient_user_id", 2, {2, 4}),
        ("kind", NotificationKind.BUST, {2, 3}),
        ("severity", 1, {3, 4}),
        ("read", True, {1, 2}),
        ("read", False, {3, 4}),
    ],
)
async def test_admin_list_applies_filters(filter_name, filter_value, expected_ids):
    rows = [
        _row(1, recipient_user_id=1, kind=NotificationKind.RISK_ALERT, severity=0, read_at=NOW),
        _row(2, recipient_user_id=2, kind=NotificationKind.BUST, severity=0, read_at=NOW),
        _row(3, recipient_user_id=1, kind=NotificationKind.BUST, severity=1),
        _row(4, recipient_user_id=2, kind=NotificationKind.CONTEST, severity=1),
    ]

    result = await ListAdminNotifications(FakeRepo(rows)).execute(**{filter_name: filter_value})

    assert {item["id"] for item in result["items"]} == expected_ids
    assert result["total"] == len(expected_ids)


async def test_admin_list_total_is_not_page_size():
    rows = [_row(index) for index in range(1, 6)]

    result = await ListAdminNotifications(FakeRepo(rows)).execute(page=1, page_size=2)

    assert result["total"] == 5
    assert result["total_pages"] == 3
    assert len(result["items"]) == 2
    assert [item["id"] for item in result["items"]] == [5, 4]


async def test_admin_list_out_of_range_page_converges():
    repo = FakeRepo([_row(index) for index in range(1, 4)])

    result = await ListAdminNotifications(repo).execute(page=9, page_size=2)

    assert result["page"] == 2
    assert [item["id"] for item in result["items"]] == [1]
    assert repo.calls[-1]["page"] == 2


async def test_admin_list_carries_recipient_username():
    rows = [_row(1, recipient_user_id=7), _row(2, recipient_user_id=8)]
    repo = FakeRepo(rows, usernames={7: "awu"})

    result = await ListAdminNotifications(repo).execute()

    assert result["items"][1]["recipient_username"] == "awu"
    # 查不到就留 null，不拿 id 冒充用户名
    assert result["items"][0]["recipient_username"] is None


# ---------------- 统计 ----------------


async def test_admin_stats_matches_rows():
    rows = [
        _row(1, kind=NotificationKind.RISK_ALERT, severity=0, channel="inbox"),
        _row(2, kind=NotificationKind.RISK_ALERT, severity=0, channel="inbox", read_at=NOW),
        _row(3, kind=NotificationKind.BUST, severity=1, channel="inbox"),
        _row(4, kind=NotificationKind.TEST, severity=2, channel="inbox"),
    ]

    fact = await NotificationStats(FakeRepo(rows)).execute()

    assert fact["total"] == 4
    assert fact["unread"] == 3
    assert fact["by_kind"] == {"risk_alert": 2, "bust": 1, "test": 1}
    assert fact["by_severity"] == {"0": 2, "1": 1, "2": 1}
    assert fact["by_channel"] == {"inbox": 4}


async def test_admin_stats_respects_time_range():
    rows = [_row(1, created_at=NOW), _row(2, created_at=datetime(2026, 11, 21, tzinfo=UTC))]

    fact = await NotificationStats(FakeRepo(rows)).execute(since=datetime(2026, 11, 22, tzinfo=UTC))

    assert fact["total"] == 1


# ---------------- 测试消息 ----------------


async def test_send_test_defaults_to_current_admin():
    repo = FakeRepo(user_ids={"operator": 9})

    fact = await SendTestNotification(repo).execute(admin_username="operator", now=NOW)

    row = repo.added[0]
    assert fact["recipient_user_id"] == 9
    assert row.recipient_user_id == 9
    assert row.kind == NotificationKind.TEST
    assert row.severity == 2
    assert row.channel == "inbox"
    assert row.title == "[测试] 通知链路自检"
    assert "这是一条测试通知" in row.body
    assert "发送人：operator" in row.body
    assert f"发送时间：{BEIJING}" in row.body
    assert row.payload["test"] is True


async def test_send_test_uses_explicit_recipient():
    repo = FakeRepo(user_ids={"operator": 9})

    fact = await SendTestNotification(repo).execute(
        admin_username="operator", recipient_user_id=42, now=NOW
    )

    assert fact["recipient_user_id"] == 42
    assert repo.added[0].recipient_user_id == 42


async def test_send_test_without_resolvable_recipient_is_422():
    repo = FakeRepo(user_ids={})

    with pytest.raises(InvalidArgument) as exc:
        await SendTestNotification(repo).execute(admin_username="operator")

    assert exc.value.http_status == 422
    assert exc.value.code == RECIPIENT_UNRESOLVED
    assert repo.added == []


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"kind": NotificationKind.RISK_ALERT}, TEST_KIND_INVALID),
        ({"severity": 3}, SEVERITY_INVALID),
    ],
)
async def test_send_test_rejects_invalid_kind_or_severity(kwargs, code):
    repo = FakeRepo(user_ids={"operator": 9})

    with pytest.raises(InvalidArgument) as exc:
        await SendTestNotification(repo).execute(
            admin_username="operator", recipient_user_id=9, **kwargs
        )

    assert exc.value.code == code
    assert repo.added == []


def test_test_kind_is_not_an_event_trigger():
    """`test` 是管理端手动的，混进白名单等于允许同名事件伪造自检消息。"""
    assert "test" not in NOTIFY_EVENT_TYPES
    assert NotificationKind.TEST.value not in NOTIFY_EVENT_TYPES.values()


# ---------------- 通道状态 ----------------


def test_channels_report_only_inbox_enabled():
    """防回归：接了邮件 / 短信 / webhook 之后要同时改这条与 `CHANNEL_SPECS`。"""
    channels = {item["name"]: item for item in ListChannels(settings).execute()["channels"]}

    assert set(channels) == {"inbox", "webhook", "email", "sms"}
    assert channels["inbox"]["enabled"] is True
    assert channels["inbox"]["configured"] is True
    for name in ("webhook", "email", "sms"):
        assert channels[name]["enabled"] is False
        assert channels[name]["configured"] is False
        assert channels[name]["description"]


# ---------------- 端点：权限点与访问控制 ----------------


def _route(method: str, path: str):
    for route in admin_routes.router.routes:
        if route.path == path and method in route.methods:
            return route
    raise AssertionError(f"没找到 {method} {path}")


@pytest.mark.parametrize(
    ("method", "path", "permission"),
    [
        ("GET", "/api/v1/admin/notifications", READ_PERMISSION),
        ("GET", "/api/v1/admin/notifications/stats", READ_PERMISSION),
        ("POST", "/api/v1/admin/notifications/test", WRITE_PERMISSION),
        ("GET", "/api/v1/admin/notifications/channels", READ_PERMISSION),
    ],
)
def test_route_declares_permission(method, path, permission):
    route = _route(method, path)

    permissions = {
        getattr(dep.call, "permission", None) for dep in route.dependant.dependencies
    }
    assert permissions - {None} == {permission}


VIEWER_PERMISSIONS = ("event:stream:read", "task:job:read", "audit:log:read")
ANALYST_PERMISSIONS = (
    "contest:contest:read",
    "agent:agent:read",
    "config:param:read",
    "datasource:endpoint:read",
    "event:stream:read",
    "task:job:read",
    "audit:log:read",
    READ_PERMISSION,
)


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/notifications",
            "headers": [
                (b"x-admin-request", b"1"),
                (b"cookie", f"{settings.admin_cookie_name}=tok".encode()),
            ],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )


def _principal(role_name: str, permissions: tuple[str, ...]) -> AdminPrincipal:
    user = AdminUser(
        id="u-1",
        username=role_name,
        display_name=None,
        role=role_name,
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    return AdminPrincipal(
        user=user,
        role=AdminRole(role_name, None, permissions),
        session_id="s-1",
        permissions=permissions,
    )


class _FakeAuth:
    def __init__(self, principal: AdminPrincipal | None) -> None:
        self.principal = principal

    def __call__(self, repo):
        return self

    async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal | None:
        return self.principal


def _patch_auth(monkeypatch: pytest.MonkeyPatch, principal: AdminPrincipal | None) -> None:
    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _FakeAuth(principal))


async def test_viewer_cannot_read_notifications(monkeypatch):
    _patch_auth(monkeypatch, _principal("viewer", VIEWER_PERMISSIONS))

    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin(READ_PERMISSION)(_request())

    assert exc.value.http_status == 403
    assert exc.value.detail["permission"] == READ_PERMISSION


async def test_analyst_cannot_send_test_notification(monkeypatch):
    _patch_auth(monkeypatch, _principal("analyst", ANALYST_PERMISSIONS))

    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin(WRITE_PERMISSION)(_request())

    assert exc.value.http_status == 403


async def test_analyst_can_read(monkeypatch):
    _patch_auth(monkeypatch, _principal("analyst", ANALYST_PERMISSIONS))

    principal = await admin_deps.require_admin(READ_PERMISSION)(_request())

    assert principal.role.name == "analyst"


# ---------------- 端点：路由到用例的接线 ----------------


@asynccontextmanager
async def _fake_scope():
    yield object()


async def test_send_test_endpoint_uses_current_admin(monkeypatch):
    repo = FakeRepo(user_ids={"operator": 9})
    audited: list = []

    async def fake_audit(session, record):
        audited.append(record)

    monkeypatch.setattr(admin_routes, "session_scope", _fake_scope)
    monkeypatch.setattr(admin_routes, "SqlNotificationRepository", lambda session: repo)
    monkeypatch.setattr(admin_routes, "audit_record", fake_audit)

    response = await admin_routes.send_test_notification(
        admin_routes.SendTestBody(), _principal("operator", (READ_PERMISSION, WRITE_PERMISSION))
    )

    assert response["data"]["recipient_user_id"] == 9
    assert response["data"]["kind"] == "test"
    assert repo.added[0].payload["sent_by"] == "operator"
    assert audited[0].action == "notification.test.send"


async def test_list_endpoint_forwards_filters(monkeypatch):
    repo = FakeRepo([_row(1, kind=NotificationKind.BUST, severity=1)])

    monkeypatch.setattr(admin_routes, "session_scope", _fake_scope)
    monkeypatch.setattr(admin_routes, "SqlNotificationRepository", lambda session: repo)

    response = await admin_routes.list_notifications(
        _principal("operator", (READ_PERMISSION,)),
        recipient_user_id=1,
        kind=NotificationKind.BUST,
        severity=1,
        read=False,
        channel="inbox",
        since=None,
        until=None,
        page=1,
        page_size=20,
    )

    assert response["data"]["total"] == 1
    assert repo.calls[-1]["kind"] == "bust"
    assert repo.calls[-1]["read"] is False
    assert repo.calls[-1]["page_size"] == 20


async def test_list_endpoint_rejects_unknown_kind(monkeypatch):
    monkeypatch.setattr(admin_routes, "session_scope", _fake_scope)
    monkeypatch.setattr(
        admin_routes, "SqlNotificationRepository", lambda session: FakeRepo([])
    )

    with pytest.raises(InvalidArgument) as exc:
        await admin_routes.list_notifications(
            _principal("operator", (READ_PERMISSION,)),
            recipient_user_id=None,
            kind="riskk_alert",
            severity=None,
            read=None,
            channel=None,
            since=None,
            until=None,
            page=1,
            page_size=50,
        )

    assert exc.value.code == "notification.kind_invalid"
