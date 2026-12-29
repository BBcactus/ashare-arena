"""后台 Agent 写操作：冻结/恢复/停用、改 mandate、吊销 apikey（`docs/admin-console.md` §3.2）。

用例层不连库（FakeRepo 实现 `AdminAgentPort`），断言的是**状态机与校验口径**：

1. 状态机只有 4 条合法边：`active↔paused`、`active|paused→disabled`；`disabled` 是终态；
   目标 == 当前幂等（`changed=False`），且不调用写库。
2. mandate 只改传了的字段；越界 422 `agent.mandate_invalid`；交叉校验用**改完之后**的值，
   否则「只改 gross」会被旧 position 误判。
3. apikey 列表永不含 `key_hash`；吊销只置 revoked（幂等）；别的 agent 的 key_id 一律 404，
   不泄露存在性。
4. 三条端点各自挂对了权限点；`operator` 放行、`viewer` 403。
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from starlette.requests import Request

from app.agent.api import admin_agent_routes
from app.agent.application.admin_agent_ops import (
    AgentAdminState,
    RevokeAgentApiKey,
    UpdateAgentMandate,
    UpdateAgentStatus,
)
from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.identity.domain.models import ApiKey, ApiKeyStatus, Mandate
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound

NOW = datetime(2026, 11, 22, 2, 0, tzinfo=UTC)
BASE_MANDATE = Mandate(
    max_position_pct=Decimal("0.20"),
    max_gross_pct=Decimal("0.50"),
    max_daily_loss_pct=Decimal("0.03"),
    max_trades_per_day=5,
)
STATE = AgentAdminState(
    agent_id=7, principal_id=70, status="active", mandate=BASE_MANDATE
)


class FakeRepo:
    def __init__(
        self,
        state: AgentAdminState | None = STATE,
        *,
        keys: list[ApiKey] | None = None,
    ) -> None:
        self.state = state
        self.keys = {key.id: key for key in (keys or [])}
        self.status_writes: list[str] = []
        self.mandate_writes: list[Mandate] = []
        self.revoke_writes: list[tuple[int, datetime]] = []

    async def get_state(self, agent_id: int) -> AgentAdminState | None:
        if self.state is None or self.state.agent_id != agent_id:
            return None
        return self.state

    async def set_status(self, agent_id: int, status: str) -> str:
        self.status_writes.append(status)
        self.state = dataclasses.replace(self.state, status=status)
        return status

    async def set_mandate(self, agent_id: int, mandate: Mandate) -> Mandate:
        self.mandate_writes.append(mandate)
        self.state = dataclasses.replace(self.state, mandate=mandate)
        return mandate

    async def set_autoexec(self, agent_id: int, enabled: bool) -> bool:
        self.state = dataclasses.replace(self.state, autoexec_enabled=enabled)
        return enabled

    async def list_api_keys(self, principal_id: int) -> list[ApiKey]:
        return [key for key in self.keys.values() if key.principal_id == principal_id]

    async def get_api_key(self, key_id: int) -> ApiKey | None:
        return self.keys.get(key_id)

    async def revoke_api_key(self, key_id: int, at: datetime) -> ApiKey:
        self.revoke_writes.append((key_id, at))
        revoked = dataclasses.replace(
            self.keys[key_id], status=ApiKeyStatus.REVOKED, revoked_at=at
        )
        self.keys[key_id] = revoked
        return revoked


def _key(key_id: int, *, principal_id: int = 70, status=ApiKeyStatus.ACTIVE) -> ApiKey:
    return ApiKey(
        id=key_id,
        principal_id=principal_id,
        name=f"key-{key_id}",
        status=status,
        expires_at=None,
        last_used_at=None,
        created_at=NOW,
        revoked_at=None,
    )


# ---------------- 状态机 ----------------


@pytest.mark.parametrize(
    ("start", "target", "after"),
    [
        ("active", "paused", "paused"),
        ("paused", "active", "active"),
        ("active", "disabled", "disabled"),
        ("paused", "disabled", "disabled"),
    ],
)
async def test_status_transitions_are_applied(start, target, after):
    repo = FakeRepo(dataclasses.replace(STATE, status=start))

    change = await UpdateAgentStatus(repo).execute(7, target)

    assert (change.before, change.after, change.changed) == (start, after, True)
    assert repo.status_writes == [after]


@pytest.mark.parametrize("target", ["active", "paused", "disabled"])
async def test_disabled_is_terminal(target):
    """停用是不可逆终态；连「再停一次」也报 409，不给重复点留下成功错觉。"""
    repo = FakeRepo(dataclasses.replace(STATE, status="disabled"))

    with pytest.raises(Conflict) as exc:
        await UpdateAgentStatus(repo).execute(7, target)

    assert exc.value.code == "agent.status_terminal"
    assert exc.value.http_status == 409
    assert exc.value.detail["status"] == "disabled"
    assert repo.status_writes == []


@pytest.mark.parametrize(("start", "target"), [("active", "active"), ("paused", "paused")])
async def test_same_status_is_idempotent(start, target):
    repo = FakeRepo(dataclasses.replace(STATE, status=start))

    change = await UpdateAgentStatus(repo).execute(7, target)

    assert change.changed is False
    assert change.after == start
    assert repo.status_writes == []


async def test_status_unknown_agent_is_404():
    with pytest.raises(NotFound) as exc:
        await UpdateAgentStatus(FakeRepo(None)).execute(7, "paused")

    assert exc.value.code == "agent.not_found"


async def test_status_unknown_value_is_422():
    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentStatus(FakeRepo()).execute(7, "frozen")

    assert exc.value.code == "agent.status_invalid"
    assert exc.value.http_status == 422


async def test_status_unknown_db_value_is_conflict():
    """库里存了枚举外的值：宁可 409 报出来，也不猜它该变成什么。"""
    repo = FakeRepo(dataclasses.replace(STATE, status="archived"))

    with pytest.raises(Conflict) as exc:
        await UpdateAgentStatus(repo).execute(7, "paused")

    assert exc.value.code == "agent.status_invalid"
    assert exc.value.detail["status"] == "archived"


# ---------------- mandate ----------------


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("max_position_pct", Decimal("0.35"), Decimal("0.35")),
        ("max_gross_pct", Decimal("0.80"), Decimal("0.80")),
        ("max_daily_loss_pct", Decimal("0.05"), Decimal("0.05")),
        ("max_trades_per_day", 12, 12),
    ],
)
async def test_mandate_changes_one_field(field, value, expected):
    repo = FakeRepo()

    change = await UpdateAgentMandate(repo).execute(7, **{field: value})

    assert getattr(change.after, field) == expected
    # 其余三个字段保持库里的现值，不被默认值打回
    for other in ("max_position_pct", "max_gross_pct", "max_daily_loss_pct", "max_trades_per_day"):
        if other != field:
            assert getattr(change.after, other) == getattr(BASE_MANDATE, other)
    assert repo.mandate_writes == [change.after]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_position_pct", Decimal(0)),
        ("max_position_pct", Decimal("1.2")),
        ("max_gross_pct", Decimal(0)),
        ("max_gross_pct", Decimal(2)),
        ("max_daily_loss_pct", Decimal("-0.01")),
        ("max_daily_loss_pct", Decimal("1.0001")),
        ("max_trades_per_day", -1),
        ("max_trades_per_day", 2.5),
    ],
)
async def test_mandate_out_of_range_is_422(field, value):
    repo = FakeRepo()

    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentMandate(repo).execute(7, **{field: value})

    assert exc.value.code == "agent.mandate_invalid"
    assert exc.value.http_status == 422
    assert exc.value.detail["field"] == field
    assert repo.mandate_writes == []


async def test_mandate_quantizes_before_range_check():
    """0.00001 按列精度量化成 0，应判越界，而不是写进库变 0。"""
    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentMandate(FakeRepo()).execute(7, max_position_pct=Decimal("0.00001"))

    assert exc.value.code == "agent.mandate_invalid"


async def test_position_above_gross_is_inconsistent():
    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentMandate(FakeRepo()).execute(7, max_position_pct=Decimal("0.60"))

    assert exc.value.code == "agent.mandate_inconsistent"
    assert exc.value.http_status == 422


async def test_cross_check_uses_merged_values():
    """只改 gross 到 0.1 时，库里的 position=0.2 会让改完后不合法——用旧值当新值就会漏判。"""
    repo = FakeRepo()

    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentMandate(repo).execute(7, max_gross_pct=Decimal("0.10"))

    assert exc.value.code == "agent.mandate_inconsistent"
    assert repo.mandate_writes == []


async def test_cross_check_passes_when_both_move_together():
    repo = FakeRepo()

    change = await UpdateAgentMandate(repo).execute(
        7, max_position_pct=Decimal("0.30"), max_gross_pct=Decimal("0.40")
    )

    assert change.after.max_position_pct == Decimal("0.3")
    assert change.after.max_gross_pct == Decimal("0.4")


async def test_mandate_noop_is_not_written():
    repo = FakeRepo()

    change = await UpdateAgentMandate(repo).execute(7, max_position_pct=Decimal("0.20"))

    assert change.changed is False
    assert repo.mandate_writes == []


async def test_autoexec_only_change_writes_switch_not_mandate():
    """只改自动执行开关：mandate 一列都不能动，审计拿到 old/new。"""
    repo = FakeRepo()

    change = await UpdateAgentMandate(repo).execute(7, autoexec_enabled=True)

    assert change.changed is True
    assert change.autoexec_changed is True
    assert change.autoexec_before is False
    assert change.autoexec_after is True
    assert repo.state.autoexec_enabled is True
    assert repo.mandate_writes == []


async def test_autoexec_same_value_is_noop():
    repo = FakeRepo(dataclasses.replace(STATE, autoexec_enabled=True))

    change = await UpdateAgentMandate(repo).execute(7, autoexec_enabled=True)

    assert change.changed is False
    assert change.autoexec_changed is False
    assert repo.mandate_writes == []


async def test_autoexec_and_mandate_change_together():
    repo = FakeRepo()

    change = await UpdateAgentMandate(repo).execute(
        7, max_trades_per_day=9, autoexec_enabled=True
    )

    assert change.changed is True
    assert change.autoexec_changed is True
    assert change.after.max_trades_per_day == 9
    assert repo.state.autoexec_enabled is True
    assert repo.mandate_writes == [change.after]


async def test_mandate_unknown_agent_is_404():
    with pytest.raises(NotFound) as exc:
        await UpdateAgentMandate(FakeRepo(None)).execute(7, max_trades_per_day=3)

    assert exc.value.code == "agent.not_found"


# ---------------- apikey ----------------


def test_apikey_payload_hides_hash():
    payload = admin_agent_routes._apikey_payload(_key(1))

    assert set(payload) == {
        "id",
        "name",
        "status",
        "expires_at",
        "last_used_at",
        "created_at",
        "revoked_at",
    }
    assert "key_hash" not in payload
    assert payload["id"] == 1
    assert payload["status"] == "active"


async def test_revoke_sets_revoked_and_keeps_row():
    repo = FakeRepo(keys=[_key(1)])

    change = await RevokeAgentApiKey(repo).execute(agent_id=7, key_id=1, now=NOW)

    assert change.changed is True
    assert change.status == "revoked"
    assert change.name == "key-1"
    assert repo.revoke_writes == [(1, NOW)]
    assert repo.keys[1].revoked_at == NOW


async def test_revoke_is_idempotent():
    repo = FakeRepo(keys=[_key(1, status=ApiKeyStatus.REVOKED)])

    change = await RevokeAgentApiKey(repo).execute(agent_id=7, key_id=1, now=NOW)

    assert change.changed is False
    assert change.status == "revoked"
    assert repo.revoke_writes == []


async def test_revoke_other_agents_key_is_404():
    """别的 agent 的 key 与不存在的 key 同一个 404，不泄露存在性。"""
    repo = FakeRepo(keys=[_key(1, principal_id=999)])

    with pytest.raises(NotFound) as exc:
        await RevokeAgentApiKey(repo).execute(agent_id=7, key_id=1, now=NOW)

    assert exc.value.code == "apikey.not_found"
    assert exc.value.http_status == 404
    assert repo.revoke_writes == []


async def test_revoke_unknown_key_is_404():
    with pytest.raises(NotFound) as exc:
        await RevokeAgentApiKey(FakeRepo()).execute(agent_id=7, key_id=404, now=NOW)

    assert exc.value.code == "apikey.not_found"


async def test_revoke_unknown_agent_is_404():
    with pytest.raises(NotFound) as exc:
        await RevokeAgentApiKey(FakeRepo(None)).execute(agent_id=7, key_id=1, now=NOW)

    assert exc.value.code == "agent.not_found"


# ---------------- 权限 ----------------


def _route(method: str, path: str):
    for route in admin_agent_routes.router.routes:
        if route.path == path and method in route.methods:
            return route
    raise AssertionError(f"没找到 {method} {path}")


@pytest.mark.parametrize(
    ("method", "path", "permission"),
    [
        ("PATCH", "/api/v1/admin/agents/{agent_id}/status", "agent:agent:freeze"),
        ("PATCH", "/api/v1/admin/agents/{agent_id}/mandate", "risk:mandate:write"),
        ("GET", "/api/v1/admin/agents/{agent_id}/apikeys", "agent:agent:read"),
        (
            "POST",
            "/api/v1/admin/agents/{agent_id}/apikeys/{key_id}/revoke",
            "agent:credential:rotate",
        ),
    ],
)
def test_route_declares_permission(method, path, permission):
    route = _route(method, path)

    permissions = {
        getattr(dep.call, "permission", None) for dep in route.dependant.dependencies
    }
    assert permissions - {None} == {permission}


# 与 `alembic/versions/20261120_b7c1d2e3f4a5_admin_auth.py` 的种子一致（权限点在库里，不在代码里）
OPERATOR_PERMISSIONS = (
    "agent:agent:read",
    "agent:agent:write",
    "agent:agent:freeze",
    "agent:credential:rotate",
    "risk:mandate:write",
)
VIEWER_PERMISSIONS = ("event:stream:read", "task:job:read", "audit:log:read")


def _request(csrf: bool = True, cookie: str | None = "tok") -> Request:
    headers = []
    if csrf:
        headers.append((b"x-admin-request", b"1"))
    if cookie is not None:
        headers.append((b"cookie", f"{settings.admin_cookie_name}={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/agents/7/status",
            "headers": headers,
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
    role = AdminRole(role_name, None, permissions)
    return AdminPrincipal(
        user=user, role=role, session_id="s-1", permissions=permissions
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


@pytest.mark.parametrize(
    "permission",
    ["agent:agent:freeze", "risk:mandate:write", "agent:credential:rotate", "agent:agent:read"],
)
async def test_operator_is_allowed(monkeypatch, permission):
    _patch_auth(monkeypatch, _principal("operator", OPERATOR_PERMISSIONS))

    principal = await admin_deps.require_admin(permission)(_request())

    assert principal.role.name == "operator"


@pytest.mark.parametrize(
    "permission",
    ["agent:agent:freeze", "risk:mandate:write", "agent:credential:rotate"],
)
async def test_viewer_is_forbidden(monkeypatch, permission):
    _patch_auth(monkeypatch, _principal("viewer", VIEWER_PERMISSIONS))

    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin(permission)(_request())

    assert exc.value.http_status == 403
    assert exc.value.detail["permission"] == permission


async def test_super_admin_star_passes_every_gate(monkeypatch):
    _patch_auth(monkeypatch, _principal("super_admin", ("*",)))

    principal = await admin_deps.require_admin("agent:credential:rotate")(_request())

    assert principal.role.name == "super_admin"
