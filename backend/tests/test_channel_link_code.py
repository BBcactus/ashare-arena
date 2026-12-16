"""配对码与身份写（S5）：channel_link_code + 入站配对分支 + /admin/channels/identities。

钉住的口径（设计 `docs/design/channel-config-surface.md` §3.2 / §4.4）：

1. **一次性 + 时效**：码只能消费一次，过期即失效；消费是原子的（仓储层用单条
   UPDATE ... WHERE consumed_at IS NULL AND expires_at > now）。
2. **归属**：agent 必须仍归生成码的 owner；外部账号已映射别的用户 → 拒绝。
3. **识别时机**：配对识别排在身份判定之前（新用户还没有 channel_identity）。
4. **固定文案 + 限流**：无效/过期/别人的码回同一句；同一 open_id 每分钟 5 次失败后限流。
5. **不泄露**：码只出现在创建响应，列表/审计都不回；身份读接口回掩码。
6. **先解绑再解除身份**：还有启用中的单聊绑定 → 409 `channel.identity_in_use`。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.identity.api.deps import require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount
from app.notification.api import channel_admin_routes, channel_agent_routes
from app.notification.application import channel_identities
from app.notification.application.channel_identities import (
    _PAIRING_FAILURES,
    DeleteIdentity,
    IssueLinkCode,
    SetIdentity,
)
from app.notification.application.feishu_inbound import HandleFeishuInbound
from app.notification.domain.channels import (
    INBOUND_ACTION_DIRECTIVE,
    INBOUND_ACTION_IGNORE,
    ChannelBinding,
    ChannelIdentity,
    ChannelLinkCode,
    InboundMessage,
    InboundRejected,
    normalize_link_code,
)
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError, NotFound
from app.shared.kernel.time import now_utc

AGENT_ID = UUID("6f1f9d0e-0000-4000-8000-000000000001")
OWNER_ID = UUID("6f1f9d0e-0000-4000-8000-000000000002")
OTHER_USER = UUID("6f1f9d0e-0000-4000-8000-000000000003")
NOW = now_utc()
CODE = "ABCD2345EFGH"


def _code(
    *,
    value: str = CODE,
    provider: str = "feishu",
    user_id: UUID = OWNER_ID,
    external_type: str = "user",
    expires_at: datetime | None = None,
    consumed_at: datetime | None = None,
) -> ChannelLinkCode:
    return ChannelLinkCode(
        code=value,
        provider=provider,
        user_id=user_id,
        target_kind="agent",
        target_id=str(AGENT_ID),
        external_type=external_type,
        # 时效在**调用时**算：模块级 `NOW` 是收集期的时间，慢机器上全量跑到本文件
        # 时可能已经超过 5 分钟，默认码会「未测先过期」。
        expires_at=expires_at or now_utc() + timedelta(minutes=5),
        consumed_at=consumed_at,
        created_at=NOW,
    )


def _message(
    text: str = CODE,
    *,
    chat_type: str = "p2p",
    chat_id: str = "oc_chat_1",
    sender: str = "ou_sender_1",
) -> InboundMessage:
    return InboundMessage(
        channel="feishu",
        external_message_id="om_1",
        chat_id=chat_id,
        chat_type=chat_type,
        sender_external_id=sender,
        sender_type="user",
        message_type="text",
        text=text,
        mentions=(),
        is_all_mention=False,
        external_created_at=NOW,
    )


class FakePairingRepo:
    """内存仓储：同时实现入站只读端口与配对写端口。"""

    def __init__(
        self,
        *,
        owner: UUID | None = OWNER_ID,
        agent_name: str = "阿尔法",
        codes: list[ChannelLinkCode] | None = None,
        identities: list[ChannelIdentity] | None = None,
        bindings: list[ChannelBinding] | None = None,
        failures: dict[str, int] | None = None,
    ) -> None:
        self.owner = owner
        self.name = agent_name
        self.codes = {row.code: row for row in codes or []}
        self.identities = {row.external_user_id: row for row in identities or []}
        self.bindings = list(bindings or [])
        self.failures = failures or {}
        self.calls: list[tuple[str, Any]] = []
        self._next_id = 50

    # -- 配对写面 --------------------------------------------------------
    async def link_code(self, code: str):
        self.calls.append(("link_code", code))
        return self.codes.get(code)

    async def consume_link_code(self, *, code: str, provider: str, now: datetime):
        self.calls.append(("consume_link_code", code))
        row = self.codes.get(code)
        if (
            row is None
            or row.provider != provider
            or row.consumed_at is not None
            or row.expires_at <= now
        ):
            return None
        consumed = replace(row, consumed_at=now)
        self.codes[code] = consumed
        return consumed

    async def set_link_code_binding(self, *, code: str, binding_id: int):
        self.codes[code] = replace(self.codes[code], binding_id=binding_id)

    async def agent_name(self, agent_id: UUID):
        return self.name

    async def trust_identity(
        self, *, channel: str, external_user_id: str, user_id: UUID, source: str
    ):
        identity = ChannelIdentity(
            id=self._next_id,
            channel=channel,
            external_user_id=external_user_id,
            user_id=user_id,
            trusted=True,
            display_name=None,
            source=source,
            created_at=NOW,
        )
        self.identities[external_user_id] = identity
        return identity

    async def create_binding(
        self,
        *,
        owner_user_id: UUID,
        channel: str,
        external_type: str,
        external_id: str,
        external_name: str | None,
        target_kind: str,
        target_id: str,
        direction: str,
        reply_mode: str,
        enabled: bool,
        created_by: str,
        source: str = "manual",
    ):
        self._next_id += 1
        binding = ChannelBinding(
            id=self._next_id,
            owner_user_id=owner_user_id,
            channel=channel,
            external_type=external_type,
            external_id=external_id,
            target_kind=target_kind,
            target_id=target_id,
            direction=direction,
            enabled=enabled,
            reply_mode=reply_mode,
            notify=False,
            external_name=external_name,
            created_at=NOW,
            updated_at=NOW,
            source=source,
        )
        self.bindings.append(binding)
        return binding

    # -- 入站只读端口 ----------------------------------------------------
    async def identity_for(self, *, channel: str, external_user_id: str):
        return self.identities.get(external_user_id)

    async def bindings_for(self, *, channel: str, external_type: str, external_id: str):
        return [
            b
            for b in self.bindings
            if b.channel == channel
            and b.external_type == external_type
            and b.external_id == external_id
        ]

    async def agent_owner(self, agent_id: UUID):
        self.calls.append(("agent_owner", agent_id))
        return self.owner

    async def enabled_external_binding(
        self, *, channel: str, external_type: str, external_id: str
    ):
        for b in self.bindings:
            if (
                b.channel == channel
                and b.external_type == external_type
                and b.external_id == external_id
                and b.enabled
                and b.direction in ("outbound", "both")
            ):
                return b
        return None

    async def outbound_binding(self, *, channel: str, target_kind: str, target_id: UUID):
        for b in self.bindings:
            if (
                b.channel == channel
                and b.target_kind == target_kind
                and b.target_id == str(target_id)
                and b.enabled
                and b.direction in ("outbound", "both")
            ):
                return b
        return None

    async def room_owner(self, room_id: int):
        return None

    async def room_agent_ids(self, room_id: int):
        return []

    async def agents_owned_in_room(self, *, room_id: int, user_ids):
        return []


@pytest.fixture(autouse=True)
def _clear_rate_limit():
    _PAIRING_FAILURES.clear()
    yield
    _PAIRING_FAILURES.clear()


# ---------------- 码格式（glossary：12 位、去 0O1I、大写） ----------------


def test_normalize_link_code_accepts_only_canonical_shape():
    assert normalize_link_code(" abcd2345efgh ") == CODE
    assert normalize_link_code("ABCD2345EFG") is None  # 11 位
    assert normalize_link_code("ABCD2345EFGHI") is None  # 13 位
    assert normalize_link_code("ABCD2345EFG0") is None  # 含 0
    assert normalize_link_code("ABCD 2345EFGH") is None  # 不是整条消息
    assert normalize_link_code("买入 600519") is None


# ---------------- 入站配对：建身份 + 建绑定 ----------------


async def test_pairing_creates_identity_and_user_binding():
    repo = FakePairingRepo(codes=[_code()])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    plan = await handler.execute(_message())

    assert plan.action == INBOUND_ACTION_IGNORE
    assert plan.reason == "paired"
    assert plan.content == "阿尔法"
    identity = repo.identities["ou_sender_1"]
    assert identity.user_id == OWNER_ID
    assert identity.trusted is True
    assert identity.source == "code"
    binding = repo.bindings[0]
    assert binding.external_type == "user"
    assert binding.external_id == "ou_sender_1"
    assert binding.target_id == str(AGENT_ID)
    assert binding.source == "code"
    assert repo.codes[CODE].consumed_at is not None
    assert repo.codes[CODE].binding_id == binding.id


async def test_paired_chat_can_then_send_commands():
    """配对后的单聊消息要能命中绑定——S4 存的是 external_type=user/open_id。"""
    repo = FakePairingRepo(codes=[_code()])
    pairing = channel_identities.PairByLinkCode(repo)
    await HandleFeishuInbound(repo, pairing=pairing).execute(_message())

    plan = await HandleFeishuInbound(repo, pairing=pairing).execute(
        _message("买入 600519", chat_id="oc_same_chat")
    )

    assert plan.action == INBOUND_ACTION_DIRECTIVE
    assert plan.agent_id == AGENT_ID


async def test_second_use_of_code_is_rejected():
    repo = FakePairingRepo(codes=[_code()])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))
    await handler.execute(_message())

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message())

    assert exc.value.detail["reason"] == "link_code_invalid"
    assert exc.value.detail["reason"] != "identity_unknown"


async def test_expired_code_is_rejected():
    repo = FakePairingRepo(codes=[_code(expires_at=NOW - timedelta(seconds=1))])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message())

    assert exc.value.detail["reason"] == "link_code_invalid"
    assert repo.bindings == []


async def test_wrong_provider_code_is_rejected():
    repo = FakePairingRepo(codes=[_code(provider="wecom")])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message())

    assert exc.value.detail["reason"] == "link_code_invalid"


async def test_chat_type_mismatch_is_rejected():
    repo = FakePairingRepo(codes=[_code(external_type="chat")])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message(chat_type="p2p"))

    assert exc.value.detail["reason"] == "link_code_chat_mismatch"
    assert repo.codes[CODE].consumed_at is None  # 没消费，码还能用


async def test_identity_bound_to_other_user_is_rejected():
    other = ChannelIdentity(
        id=1,
        channel="feishu",
        external_user_id="ou_sender_1",
        user_id=OTHER_USER,
        trusted=True,
        display_name=None,
        created_at=NOW,
    )
    repo = FakePairingRepo(codes=[_code()], identities=[other])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message())

    assert exc.value.detail["reason"] == "identity_conflict"
    assert repo.bindings == []


async def test_chat_bound_to_other_agent_is_rejected():
    other_binding = ChannelBinding(
        id=7,
        owner_user_id=OWNER_ID,
        channel="feishu",
        external_type="user",
        external_id="ou_sender_1",
        target_kind="agent",
        target_id="6f1f9d0e-0000-4000-8000-000000000099",
        direction="both",
        enabled=True,
        reply_mode="mirror",
        notify=False,
        created_at=NOW,
        updated_at=NOW,
    )
    repo = FakePairingRepo(codes=[_code()], bindings=[other_binding])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message())

    assert exc.value.detail["reason"] == "chat_bound_elsewhere"
    assert repo.codes[CODE].consumed_at is None


async def test_owner_changed_after_issue_invalidates_code():
    repo = FakePairingRepo(owner=OTHER_USER, codes=[_code()])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message())

    assert exc.value.detail["reason"] == "link_code_invalid"


async def test_failures_are_rate_limited_per_sender():
    repo = FakePairingRepo(codes=[])
    handler = HandleFeishuInbound(repo, pairing=channel_identities.PairByLinkCode(repo))

    for _ in range(5):
        with pytest.raises(InboundRejected) as exc:
            await handler.execute(_message("ZZZZ2345EFGH"))
        assert exc.value.detail["reason"] == "link_code_invalid"

    with pytest.raises(InboundRejected) as exc:
        await handler.execute(_message("ZZZZ2345EFGH"))
    assert exc.value.detail["reason"] == "link_code_rate_limited"


# ---------------- IssueLinkCode：TTL / 归属 / 返回值 ----------------


class _FakeRepo:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create_link_code(self, **kwargs):
        self.created.append(kwargs)
        return _code(value=kwargs["code"], expires_at=kwargs["expires_at"])


async def _fake_resolve(session, provider, *, config=None):
    from app.notification.application.channel_apps import ResolvedApp

    return ResolvedApp(provider=provider, app_id="cli_x", secret="s", enabled=True)


async def test_issue_link_code_returns_12_chars_and_10_minutes(monkeypatch):
    repo = _FakeRepo()
    monkeypatch.setattr(channel_identities, "SqlChannelRepository", lambda session: repo)

    async def _ensure_agent(repository, agent_id):
        return OWNER_ID

    async def _ensure_configured(*args, **kwargs):
        return None

    monkeypatch.setattr(channel_identities, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_identities, "_ensure_agent", _ensure_agent)
    monkeypatch.setattr(channel_identities, "_ensure_configured", _ensure_configured)
    monkeypatch.setattr(channel_identities, "resolve", _fake_resolve)

    started = now_utc()  # 模块级 NOW 是导入时刻，全量跑时已漂移，必须现取
    issued = await IssueLinkCode(object()).execute(
        AGENT_ID,
        provider="feishu",
        external_type="user",
        actor_id=OWNER_ID,
        owner_only_user_id=OWNER_ID,
    )

    assert len(issued.code) == 12
    assert all(ch in "23456789ABCDEFGHJKLMNPQRSTUVWXYZ" for ch in issued.code)
    assert issued.expires_at - started > timedelta(minutes=9)
    assert issued.expires_at - started <= timedelta(minutes=10, seconds=1)
    assert issued.deep_link and "applink.feishu.cn" in issued.deep_link
    assert repo.created[0]["user_id"] == OWNER_ID
    assert repo.created[0]["target_id"] == str(AGENT_ID)


async def test_issue_link_code_foreign_agent_is_404(monkeypatch):
    async def _ensure_agent(repository, agent_id):
        return OWNER_ID

    monkeypatch.setattr(channel_identities, "_ensure_agent", _ensure_agent)

    with pytest.raises(NotFound) as exc:
        await IssueLinkCode(object()).execute(
            AGENT_ID,
            provider="feishu",
            external_type="user",
            actor_id=OTHER_USER,
            owner_only_user_id=OTHER_USER,
        )

    assert exc.value.code == "agent.not_owned"


# ---------------- 路由：owner 生成/撤销、admin 身份写 ----------------


@asynccontextmanager
async def _fake_scope():
    yield object()


def _user(user_id: UUID = OWNER_ID) -> UserContext:
    return UserContext(
        user=UserAccount(
            id=user_id,
            principal_id=user_id,
            username="owner",
            display_name="Owner",
        ),
        principal_id=user_id,
    )


def _client(monkeypatch, *, owner: UUID | None = OWNER_ID) -> TestClient:
    class _Repo:
        async def agent_owner(self, agent_id: UUID):
            return owner

    monkeypatch.setattr(channel_agent_routes, "SqlChannelRepository", lambda s: _Repo())
    monkeypatch.setattr(channel_agent_routes, "session_scope", _fake_scope)

    app = FastAPI()
    app.include_router(channel_agent_routes.owner_router)
    app.dependency_overrides[require_user] = lambda: _user()

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    return TestClient(app)


def test_owner_create_link_code_returns_code_once(monkeypatch):
    audits: list[Any] = []

    class _Issue:
        def __init__(self, session):
            pass

        async def execute(self, agent_id, **kwargs):
            from app.notification.application.channel_identities import LinkCodeIssued

            return LinkCodeIssued(
                code=CODE,
                expires_at=NOW + timedelta(minutes=10),
                deep_link="https://applink.feishu.cn/client/bot/open?appId=cli_x",
                provider="feishu",
                external_type="user",
            )

    async def _audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(channel_agent_routes, "IssueLinkCode", _Issue)
    monkeypatch.setattr(channel_agent_routes, "audit_record", _audit)
    client = _client(monkeypatch)

    response = client.post(
        f"/api/v1/my/agents/{AGENT_ID}/channels/link-codes",
        json={"provider": "feishu", "external_type": "user"},
    )

    assert response.status_code == 200
    body = response.json()["data"]["link_code"]
    assert body["code"] == CODE
    assert body["deep_link"].startswith("https://applink.feishu.cn/")
    assert response.headers["cache-control"] == "no-store"
    assert audits[0].action == "channel.link_code.create"
    assert CODE not in str(audits[0].detail)


def test_owner_link_code_rejects_unknown_fields(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        f"/api/v1/my/agents/{AGENT_ID}/channels/link-codes",
        json={"provider": "feishu", "external_type": "user", "external_id": "ou_x"},
    )

    assert response.status_code == 422


def test_owner_foreign_agent_link_code_is_404(monkeypatch):
    client = _client(monkeypatch, owner=OTHER_USER)

    response = client.post(
        f"/api/v1/my/agents/{AGENT_ID}/channels/link-codes",
        json={"provider": "feishu", "external_type": "user"},
    )

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "agent.not_owned"


def test_owner_revoke_link_code(monkeypatch):
    revoked: list[tuple[str, UUID]] = []

    class _Revoke:
        def __init__(self, session):
            pass

        async def execute(self, agent_id, code, *, user_id):
            revoked.append((code, user_id))
            return code

    async def _audit(session, entry):
        return None

    monkeypatch.setattr(channel_agent_routes, "RevokeLinkCode", _Revoke)
    monkeypatch.setattr(channel_agent_routes, "audit_record", _audit)
    client = _client(monkeypatch)

    response = client.delete(f"/api/v1/my/agents/{AGENT_ID}/channels/link-codes/{CODE}")

    assert response.status_code == 200
    assert revoked == [(CODE, OWNER_ID)]


class _AdminIdentityRepo:
    def __init__(self, row: ChannelIdentity | None) -> None:
        self.row = row

    async def identity(self, identity_id: int):
        return self.row if self.row and self.row.id == identity_id else None

    async def update_identity(self, identity_id: int, **kwargs):
        if self.row is None:
            return None
        self.row = replace(
            self.row,
            trusted=kwargs["trusted"]
            if kwargs["trusted"] is not None
            else self.row.trusted,
            display_name=(
                kwargs["display_name"] if kwargs["update_name"] else self.row.display_name
            ),
        )
        return self.row

    async def delete_identity(self, identity_id: int):
        return True

    async def active_user_bindings_count(self, *, channel: str, external_id: str):
        return 0


def _identity() -> ChannelIdentity:
    return ChannelIdentity(
        id=5,
        channel="feishu",
        external_user_id="ou_abcdef1234567890",
        user_id=OWNER_ID,
        trusted=False,
        display_name="张三",
        created_at=NOW,
    )


async def test_set_identity_toggles_trust_and_returns_mask(monkeypatch):
    repo = _AdminIdentityRepo(_identity())
    monkeypatch.setattr(channel_identities, "SqlChannelRepository", lambda s: repo)

    before, after = await SetIdentity(object()).execute(5, trusted=True)

    assert before.trusted is False
    assert after.trusted is True
    dumped = channel_identities.identity_write_item(after)
    assert dumped["external_user_id_masked"] == "ou_a…7890"
    assert dumped["trusted"] is True


async def test_delete_identity_blocked_when_binding_in_use(monkeypatch):
    class _Busy(_AdminIdentityRepo):
        async def active_user_bindings_count(self, *, channel: str, external_id: str):
            return 2

    monkeypatch.setattr(
        channel_identities, "SqlChannelRepository", lambda s: _Busy(_identity())
    )

    with pytest.raises(DomainError) as exc:
        await DeleteIdentity(object()).execute(5)

    assert exc.value.code == "channel.identity_in_use"
    assert exc.value.http_status == 409


# ---------------- 仓储层：消费必须是一条原子 UPDATE ----------------


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    async def execute(self, statement: Any):
        self.statements.append(statement)

        class _Result:
            def scalar_one_or_none(self):
                return None

        return _Result()


async def test_consume_link_code_is_one_atomic_update():
    from app.notification.infrastructure.channel_repository import (
        SqlChannelRepository,
    )

    session = _RecordingSession()
    await SqlChannelRepository(session).consume_link_code(
        code=CODE, provider="feishu", now=NOW
    )

    sql = str(session.statements[0])
    assert sql.startswith("UPDATE channel_link_code")
    assert "consumed_at IS NULL" in sql
    assert "expires_at >" in sql
    assert "RETURNING" in sql


# ---------------- 管理端身份写路由 ----------------


def _admin_client(monkeypatch) -> TestClient:
    from app.core.config import settings as _settings
    from app.identity.api import admin_deps
    from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser

    principal = AdminPrincipal(
        user=AdminUser(
            id=str(OWNER_ID),
            username="operator",
            display_name=None,
            role="operator",
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
            password_hash="x",
        ),
        role=AdminRole(
            "operator", None, ("notification:notification:read", "notification:notification:write")
        ),
        session_id="s-1",
        permissions=("notification:notification:read", "notification:notification:write"),
    )

    class _FakeAuth:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, token, *, policy=None, slide=None):
            return principal

    class _FakeRepo:
        def __init__(self, session) -> None:
            pass

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", _FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _FakeAuth)
    monkeypatch.setattr(channel_admin_routes, "session_scope", _fake_scope)

    app = FastAPI()
    app.include_router(channel_admin_routes.router)

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    client = TestClient(app)
    client.headers.update(
        {
            "cookie": f"{_settings.admin_cookie_name}=tok",
            "x-admin-request": "1",
        }
    )
    return client


def test_admin_patch_identity_trusts_and_audits(monkeypatch):
    repo = _AdminIdentityRepo(_identity())
    monkeypatch.setattr(channel_identities, "SqlChannelRepository", lambda s: repo)
    audits: list[Any] = []

    async def _audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(channel_admin_routes, "audit_record", _audit)
    client = _admin_client(monkeypatch)

    response = client.patch(
        "/api/v1/admin/channels/identities/5", json={"trusted": True}
    )

    assert response.status_code == 200
    item = response.json()["data"]["identity"]
    assert item["trusted"] is True
    assert item["external_user_id_masked"] == "ou_a…7890"
    assert "ou_abcdef1234567890" not in response.text
    assert audits[0].action == "channel.identity.trust"
    assert audits[0].detail["before"]["trusted"] is False
    assert audits[0].detail["after"]["trusted"] is True


def test_admin_delete_identity_reports_in_use(monkeypatch):
    class _Busy(_AdminIdentityRepo):
        async def active_user_bindings_count(self, *, channel: str, external_id: str):
            return 1

    monkeypatch.setattr(
        channel_identities, "SqlChannelRepository", lambda s: _Busy(_identity())
    )
    client = _admin_client(monkeypatch)

    response = client.delete("/api/v1/admin/channels/identities/5")

    assert response.status_code == 409
    assert response.json()["data"]["code"] == "channel.identity_in_use"
