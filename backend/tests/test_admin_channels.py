"""渠道配置面 S1（只读）：resolver 三态 / 凭据掩码 / 权限 / 列表分页。

不连库：resolver 只读 Settings；端点用假 `session_scope` + 假仓储，
断言的是**口径与边界**而不是 SQL：

1. resolver 三态：env 齐全 → `env` + `enabled`；部分缺失 → `missing` 只列必填且
   状态 `unconfigured`；完全未配 → `source="none"`。企微没有 env 项，恒为 `none`。
2. 凭据只出掩码：`app_id` 前 6 后 4，`secret_hint` 末 4，响应里绝不出现明文；
   `Cache-Control: no-store` 必须有。
3. 回调 URL 由 `public_base()` 推导，内网地址标记 `callback_url_is_internal`。
4. 四个端点都挂 `notification:notification:read`：viewer 一律 403。
5. 绑定/身份列表走统一分页信封（`items` + `pagination` + `truncated`）。
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.notification.api import channel_admin_routes
from app.notification.application import channel_admin, channel_apps
from app.notification.application.channel_admin import (
    ListChannelApps,
)
from app.notification.application.channel_apps import describe_app, resolve
from app.notification.domain.channels import ChannelBinding, ChannelIdentity
from app.notification.domain.delivery_ledger import (
    RETRY_RESET_STATUS,
    RETRYABLE_STATUSES,
    ChannelDelivery,
)
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import Conflict, DomainError, InvalidArgument, NotFound

READ_PERMISSION = "notification:notification:read"
NOW = datetime(2026, 12, 6, 2, 0, tzinfo=UTC)


def _config(**overrides):
    return settings.model_copy(update=overrides)


FULL_ENV = {
    "feishu_app_id": "cli_a1b2c3d4e5f6g7h8",
    "feishu_app_secret": "supersecretvalue",
    "feishu_verification_token": "vtoken-1234567890",
    "feishu_encrypt_key": "encrypt-key-1234567890",
}


def _request(path: str = "/api/v1/admin/channels/apps") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [
                (b"x-admin-request", b"1"),
                (b"cookie", f"{settings.admin_cookie_name}=tok".encode()),
            ],
            "query_string": b"",
            "scheme": "http",
            "server": ("127.0.0.1", 8700),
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


@asynccontextmanager
async def _fake_scope():
    yield object()


class EmptyAppRepo:
    """S2 起 resolver 会查 `channel_app`；不连库的用例让它恒返回「没有行」。"""

    def __init__(self, session=None) -> None:
        pass

    async def get(self, provider: str, *, for_update: bool = False):
        return None


class FakeRepo:
    """内存版渠道仓储：只要分页与 join 口径，不模拟 SQL。"""

    def __init__(
        self,
        bindings: list[ChannelBinding] | None = None,
        identities: list[ChannelIdentity] | None = None,
        *,
        last_delivery: datetime | None = NOW,
    ) -> None:
        self.bindings = bindings or []
        self.identities = identities or []
        self.last_delivery = last_delivery
        self.calls: list[dict] = []

    async def list_bindings(self, **kwargs):
        self.calls.append({"list_bindings": kwargs})
        offset, limit = kwargs["offset"], kwargs["limit"]
        return self.bindings[offset : offset + limit]

    async def count_bindings(self, **kwargs):
        self.calls.append({"count_bindings": kwargs})
        return len(self.bindings)

    async def list_identities(self, **kwargs):
        offset, limit = kwargs["offset"], kwargs["limit"]
        return self.identities[offset : offset + limit]

    async def count_identities(self, **kwargs):
        return len(self.identities)

    async def last_delivery_at(self, *, channel: str):
        self.calls.append({"last_delivery_at": channel})
        return self.last_delivery


def _binding(row_id: int = 1) -> ChannelBinding:
    return ChannelBinding(
        id=row_id,
        owner_user_id="6f1f9d0e-0000-4000-8000-000000000001",
        channel="feishu",
        external_type="chat_id",
        external_id="oc_123",
        target_kind="agent",
        target_id="6f1f9d0e-0000-4000-8000-000000000002",
        direction="both",
        enabled=True,
        external_name="测试群",
        created_at=NOW,
        owner_username="operator",
    )


def _identity(row_id: int = 1) -> ChannelIdentity:
    return ChannelIdentity(
        external_user_id="ou_123",
        user_id="6f1f9d0e-0000-4000-8000-000000000003",
        trusted=True,
        display_name="张三",
        id=row_id,
        channel="feishu",
        created_at=NOW,
        username="operator",
    )


# ---------------- resolver 三态 ----------------

async def test_resolve_env_complete():
    app = await resolve(None, "feishu", config=_config(**FULL_ENV))

    assert app.source == "env"
    assert app.missing == ()
    assert app.configured is True
    assert app.state == "enabled"
    # 明文只在进程内：adapter 要用它换 token
    assert app.secret == "supersecretvalue"
    assert app.credential_value("app_secret") == "supersecretvalue"


async def test_resolve_env_partial_reports_only_required_missing():
    app = await resolve(
        None,
        "feishu",
        config=_config(
            feishu_app_id="cli_a1b2c3d4e5f6g7h8",
            feishu_app_secret="supersecretvalue",
            feishu_verification_token="",
            feishu_encrypt_key="",
        ),
    )

    assert app.source == "env"
    # encrypt_key 不是必填：缺它不算没配好
    assert app.missing == ("verification_token",)
    assert app.configured is False
    assert app.state == "unconfigured"
    assert app.enabled is False


async def test_resolve_env_absent_is_none_not_empty_string():
    app = await resolve(
        None,
        "feishu",
        config=_config(
            feishu_app_id="",
            feishu_app_secret="",
            feishu_verification_token="",
            feishu_encrypt_key="",
        ),
    )

    assert app.source == "none"
    assert app.missing == ("app_id", "app_secret", "verification_token")
    assert app.state == "unconfigured"


async def test_resolve_wecom_has_no_env_branch_yet():
    app = await resolve(None, "wecom", config=_config())

    assert app.source == "none"
    assert app.missing == (
        "corp_id",
        "agent_id",
        "secret",
        "token",
        "encoding_aes_key",
    )


async def test_resolve_unknown_provider_raises():
    with pytest.raises(ValueError):
        await resolve(None, "slack", config=_config())


# ---------------- 掩码与回调 URL ----------------

async def test_describe_app_never_echoes_plaintext():
    app = await resolve(None, "feishu", config=_config(**FULL_ENV))
    payload = describe_app(
        app,
        callback_url="https://barb.example.com/api/v1/channels/feishu/events",
        callback_url_is_internal=False,
    )

    assert payload["app_id"] == "cli_a1…g7h8"[:6] + "…" + "g7h8"
    assert payload["app_id"] == "cli_a1…g7h8"
    assert payload["secret_hint"] == "…alue"
    assert payload["has_app_id"] is True
    assert payload["has_app_secret"] is True
    assert payload["has_encrypt_key"] is True
    assert payload["callback_url_is_internal"] is False
    dumped = json.dumps(payload, ensure_ascii=False, default=str)
    assert "supersecretvalue" not in dumped
    assert "vtoken-1234567890" not in dumped


async def test_apps_endpoint_masks_and_flags_internal_callback(monkeypatch):
    # 回调地址按「无配置的对外 base」推导；本机 .env 若配了 PUBLIC_BASE_URL 会把断言带偏。
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "public_allowed_hosts", "")
    monkeypatch.setattr(channel_admin_routes, "settings", _config(**FULL_ENV))
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)
    monkeypatch.setattr(channel_apps, "SqlChannelAppRepository", EmptyAppRepo)

    response = channel_admin_routes.Response()
    body = await channel_admin_routes.list_channel_apps(
        _request(), response, _principal("operator", (READ_PERMISSION,))
    )
    data = body["data"]
    feishu = next(item for item in data["items"] if item["provider"] == "feishu")
    wecom = next(item for item in data["items"] if item["provider"] == "wecom")

    assert response.headers["cache-control"] == "no-store"
    assert feishu["state"] == "enabled"
    assert feishu["source"] == "env"
    assert feishu["callback_url"].startswith("http://127.0.0.1:8700")
    assert feishu["callback_url"].endswith("/api/v1/channels/feishu/events")
    assert feishu["callback_url_is_internal"] is True
    assert wecom["source"] == "none"
    assert "room_inbound" not in wecom["capabilities"]
    assert "room_inbound" in feishu["capabilities"]
    assert "supersecretvalue" not in json.dumps(body, ensure_ascii=False, default=str)


# ---------------- 列表端点 ----------------

async def test_bindings_endpoint_paginates_and_forwards_filters(monkeypatch):
    repo = FakeRepo(bindings=[_binding(1), _binding(2)])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    body = await channel_admin_routes.list_channel_bindings(
        channel_admin_routes.Response(),
        _principal("operator", (READ_PERMISSION,)),
        provider="feishu",
        target_kind=None,
        target_id=None,
        user_id=None,
        enabled=True,
        page=1,
        page_size=1,
    )
    data = body["data"]

    assert data["items"][0]["provider"] == "feishu"
    assert data["items"][0]["owner_username"] == "operator"
    assert data["pagination"] == {
        "page": 1,
        "page_size": 1,
        "total": 2,
        "total_pages": 2,
    }
    assert data["truncated"] is True
    assert repo.calls[0]["list_bindings"]["channel"] == "feishu"
    assert repo.calls[0]["list_bindings"]["enabled"] is True


async def test_identities_endpoint_returns_trust_flag(monkeypatch):
    repo = FakeRepo(identities=[_identity(1)])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    body = await channel_admin_routes.list_channel_identities(
        channel_admin_routes.Response(),
        _principal("operator", (READ_PERMISSION,)),
        provider=None,
        user_id=None,
        trusted=None,
        page=1,
        page_size=50,
    )

    item = body["data"]["items"][0]
    assert item["trusted"] is True
    assert item["username"] == "operator"
    assert item["external_name"] == "张三"


async def test_unknown_provider_is_422_not_empty_page(monkeypatch):
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    with pytest.raises(InvalidArgument) as exc:
        await channel_admin_routes.list_channel_bindings(
            channel_admin_routes.Response(),
            _principal("operator", (READ_PERMISSION,)),
            provider="slack",
            target_kind=None,
            target_id=None,
            user_id=None,
            enabled=None,
            page=1,
            page_size=50,
        )

    assert exc.value.http_status == 422


async def test_status_reports_dispatch_mount_and_gap(monkeypatch):
    repo = FakeRepo()
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "settings", _config(**FULL_ENV))
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)
    monkeypatch.setattr(channel_apps, "SqlChannelAppRepository", EmptyAppRepo)

    body = await channel_admin_routes.channel_status(
        _request("/api/v1/admin/channels/status"),
        channel_admin_routes.Response(),
        _principal("operator", (READ_PERMISSION,)),
    )
    data = body["data"]

    assert data["dispatch"]["mounted"] is True
    assert data["dispatch"]["consumer"] == "feishu"
    # envelope 把 datetime 序列化成北京时间 ISO 串
    assert data["last_delivery_at"] == "2026-12-06T10:00:00+08:00"
    # 没有入站账本就给 null + gap，不拿当前时间冒充
    assert data["last_inbound_at"] is None
    assert "last_inbound_at" in data["gap"]
    assert data["counts"] == {"bindings": 0, "identities": 0}


async def test_apps_usecase_defaults_to_internal_when_public_base_missing():
    app = await ListChannelApps(
        None,
        callback_base="http://barb:8700",
        callback_base_is_internal=True,
        config=_config(**FULL_ENV),
    ).execute()
    assert all(item["callback_url_is_internal"] for item in app["items"])


# ---------------- 权限：四个端点 viewer 一律 403 ----------------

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


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    _patch_auth(monkeypatch, _principal("viewer", ()))
    app = FastAPI()
    app.include_router(channel_admin_routes.router)

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    return TestClient(app)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/admin/channels/apps",
        "/api/v1/admin/channels/bindings",
        "/api/v1/admin/channels/identities",
        "/api/v1/admin/channels/status",
    ],
)
def test_viewer_gets_403_on_every_channel_endpoint(client: TestClient, path: str):
    response = client.get(path, headers={"cookie": f"{settings.admin_cookie_name}=tok"})

    assert response.status_code == 403
    assert response.json()["data"]["code"] == "forbidden"


def test_anonymous_gets_401(client: TestClient):
    response = client.get("/api/v1/admin/channels/apps")

    assert response.status_code == 401


# ---------------- S2 写面：PUT 只回掩码、审计不含密钥 ----------------

def test_write_values_rejects_clearing_non_secret_field():
    body = channel_admin_routes.ChannelAppWriteBody(clear_secrets=["app_id"])

    with pytest.raises(InvalidArgument) as exc:
        channel_admin_routes._write_values(body, "feishu")

    assert exc.value.code == "channel.unknown_credential"


class WriteAppRepo(EmptyAppRepo):
    def __init__(self, session=None) -> None:
        self.fields: dict = {}

    async def upsert(self, provider, **fields):
        from app.notification.domain.channels import ChannelApp

        self.fields = {"provider": provider, **fields}
        return ChannelApp(provider=provider, **fields)


async def test_put_app_returns_mask_and_audits_without_secret(monkeypatch):
    repo = WriteAppRepo()

    monkeypatch.setattr(channel_apps, "SqlChannelAppRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "settings", _config(channel_secret_key="unit-key"))
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)
    records: list = []

    async def _audit(session, record):
        records.append(record)

    monkeypatch.setattr(channel_admin_routes, "audit_record", _audit)

    body = channel_admin_routes.ChannelAppWriteBody(
        app_id="cli_a1b2c3d4e5f6g7h8",
        app_secret="put-secret-value",
        verification_token="put-vtoken",
    )
    response = channel_admin_routes.Response()
    payload = await channel_admin_routes.put_channel_app(
        "feishu",
        body,
        _request("/api/v1/admin/channels/apps/feishu"),
        response,
        _principal("ops", ("notification:*",)),
    )

    feishu = payload["data"]
    assert response.headers["cache-control"] == "no-store"
    assert feishu["source"] == "database"
    assert feishu["state"] == "enabled"
    assert feishu["secret_hint"] == "…alue"
    dumped = json.dumps(payload, ensure_ascii=False, default=str)
    assert "put-secret-value" not in dumped
    assert "put-vtoken" not in dumped

    assert repo.fields["secret_enc"].startswith("v1:")
    assert "put-secret-value" not in repo.fields["secret_enc"]
    assert records[0].action == "channel.app.update"
    assert set(records[0].detail["changed_fields"]) >= {"app_id", "app_secret"}
    assert "put-secret-value" not in json.dumps(records[0].detail, default=str)


# ---------------- S6a 投递账本：列表 + 手动重投 ----------------

DELIVERY_WRITE_PERMISSION = "notification:notification:write"


class DeliveryRepo:
    """内存版投递账本仓储：只要过滤、分页与「重置一行」的口径。"""

    def __init__(self, deliveries: list[ChannelDelivery] | None = None) -> None:
        self.deliveries = {row.id: row for row in (deliveries or [])}
        self.calls: list[dict] = []

    async def list_deliveries(self, **kwargs):
        self.calls.append({"list_deliveries": kwargs})
        rows = sorted(
            self.deliveries.values(),
            key=lambda row: (row.created_at or NOW, row.id),
            reverse=True,
        )
        offset, limit = kwargs["offset"], kwargs["limit"]
        return rows[offset : offset + limit]

    async def count_deliveries(self, **kwargs):
        self.calls.append({"count_deliveries": kwargs})
        return len(self.deliveries)

    async def get_delivery(self, delivery_id: int):
        return self.deliveries.get(delivery_id)

    async def reset_delivery_for_retry(self, delivery_id: int, *, now: datetime) -> bool:
        row = self.deliveries.get(delivery_id)
        if row is None or row.status not in RETRYABLE_STATUSES:
            return False
        self.deliveries[delivery_id] = replace(
            row,
            status=RETRY_RESET_STATUS,
            attempts=0,
            next_attempt_at=None,
            outcome=None,
            delivered_at=now,
            updated_at=now,
        )
        return True


def _delivery_row(
    row_id: int = 1,
    *,
    status: str = "failed",
    consumer_kind: str = "feishu",
    consumer_id: str = "ou_abcdefghijklmnop",
    gate: str | None = None,
) -> ChannelDelivery:
    return ChannelDelivery(
        id=row_id,
        event_id=42,
        consumer_kind=consumer_kind,
        consumer_id=consumer_id,
        mode="targeted",
        status=status,
        attempts=5,
        max_attempts=5,
        event_type="agent.reply",
        subject_type="agent",
        subject_id="agent-1",
        gate=gate,
        outcome="expired" if status == "failed" else None,
        last_error="feishu 502" if status == "failed" else None,
        created_at=NOW,
        updated_at=NOW,
    )


async def test_deliveries_endpoint_masks_feishu_consumer_and_forwards_filters(monkeypatch):
    repo = DeliveryRepo([_delivery_row(1), _delivery_row(2)])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    body = await channel_admin_routes.list_channel_deliveries(
        channel_admin_routes.Response(),
        _principal("operator", (READ_PERMISSION,)),
        provider="feishu",
        status="failed",
        event_id=42,
        page=1,
        page_size=1,
    )
    data = body["data"]

    assert data["items"][0]["provider"] == "feishu"
    # 飞书 open_id/chat_id 与绑定/身份同一套掩码：前 4 后 4。
    assert data["items"][0]["consumer_id"] == "ou_a…mnop"
    assert "ou_abcdefghijklmnop" not in json.dumps(data, ensure_ascii=False)
    assert data["items"][0]["retryable"] is True
    assert data["items"][0]["last_error"] == "feishu 502"
    assert data["pagination"] == {
        "page": 1,
        "page_size": 1,
        "total": 2,
        "total_pages": 2,
    }
    assert repo.calls[0]["list_deliveries"]["channel"] == "feishu"
    assert repo.calls[0]["list_deliveries"]["status"] == "failed"
    assert repo.calls[0]["list_deliveries"]["event_id"] == 42


async def test_deliveries_internal_consumer_id_is_not_masked(monkeypatch):
    repo = DeliveryRepo([_delivery_row(1, consumer_kind="notification", consumer_id="42")])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    body = await channel_admin_routes.list_channel_deliveries(
        channel_admin_routes.Response(),
        _principal("operator", (READ_PERMISSION,)),
        provider=None,
        status=None,
        event_id=None,
        page=1,
        page_size=50,
    )

    # 平台内部消费者 id 不是秘密，短值也不该被压成「…」。
    assert body["data"]["items"][0]["consumer_id"] == "42"


@pytest.mark.parametrize(
    ("provider", "status", "code"),
    [
        ("slack", None, "channel.unknown_consumer"),
        (None, "bogus", "channel.unknown_delivery_status"),
    ],
)
async def test_deliveries_rejects_unknown_filters(monkeypatch, provider, status, code):
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    with pytest.raises(InvalidArgument) as exc:
        await channel_admin_routes.list_channel_deliveries(
            channel_admin_routes.Response(),
            _principal("operator", (READ_PERMISSION,)),
            provider=provider,
            status=status,
            event_id=None,
            page=1,
            page_size=50,
        )

    assert exc.value.http_status == 422
    assert exc.value.code == code


async def test_retry_delivery_resets_failed_row_and_audits(monkeypatch):
    repo = DeliveryRepo([_delivery_row(1, status="failed")])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)
    records: list = []

    async def _audit(session, record):
        records.append(record)

    monkeypatch.setattr(channel_admin_routes, "audit_record", _audit)
    response = channel_admin_routes.Response()

    payload = await channel_admin_routes.retry_channel_delivery(
        1,
        response,
        _principal("ops", (DELIVERY_WRITE_PERMISSION,)),
    )
    data = payload["data"]

    assert response.headers["cache-control"] == "no-store"
    assert data["status"] == "delivered"
    assert data["attempts"] == 0
    assert data["retryable"] is False
    # 重置只动账本行：无需经过 dispatcher 的认领 / 发送。
    assert records[0].action == "channel.delivery.retry"
    assert records[0].actor_type == "admin"
    assert records[0].detail["previous_status"] == "failed"


async def test_retry_delivery_rejects_already_delivered_row(monkeypatch):
    repo = DeliveryRepo([_delivery_row(1, status="acked")])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    with pytest.raises(Conflict) as exc:
        await channel_admin_routes.retry_channel_delivery(
            1,
            channel_admin_routes.Response(),
            _principal("ops", (DELIVERY_WRITE_PERMISSION,)),
        )

    assert exc.value.http_status == 409
    assert exc.value.code == "delivery_not_retryable"
    assert exc.value.detail["status"] == "acked"


async def test_retry_delivery_missing_row_is_404(monkeypatch):
    repo = DeliveryRepo([])
    monkeypatch.setattr(channel_admin, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    with pytest.raises(NotFound) as exc:
        await channel_admin_routes.retry_channel_delivery(
            99,
            channel_admin_routes.Response(),
            _principal("ops", (DELIVERY_WRITE_PERMISSION,)),
        )

    assert exc.value.http_status == 404
    assert exc.value.code == "delivery_not_found"


def test_viewer_cannot_retry_delivery(client: TestClient):
    response = client.post(
        "/api/v1/admin/channels/deliveries/1/retry",
        headers={"cookie": f"{settings.admin_cookie_name}=tok"},
    )

    assert response.status_code == 403
    assert response.json()["data"]["code"] == "forbidden"
