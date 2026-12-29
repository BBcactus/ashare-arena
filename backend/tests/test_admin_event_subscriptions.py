"""跨 agent 订阅查看（`docs/admin-console.md` §订阅查看）：反查「谁订阅了 X」。

不连库：`FakeAdminStore` 实现 `wake_policy` / `wake_queue` 的读接口，
`FakeDirectory` 实现 `agent` 名字查询。断言的是**口径**：

1. `event_type` 过滤走 `domain/matching.py` 的 `match_subscription`——通配
   `market.*` 必须命中 `market.limit_up`。这条是核心：退化成 SQL
   `on @> '["market.limit_up"]'` 时通配订阅会被静默漏掉，管理员会以为没人订阅。
2. 不带 `where` 的探针口径：带 `where` 的订阅照样出现在清单里（条件随行返回，
   由人判断），但会被 `where` 排除的具体事件仍命中——`where` 依赖 payload。
3. 没配 `wake_policy` 的 agent 不出现；`agent` 行已不存在的订阅**默认不出现**，
   `orphan_count` 告知被挡掉几条；`include_orphans=true` 才返回且 `agent_name: null`，
   不拿 id 冒充名字。
4. 详情把 `on` 里的通配展开成注册表里真实存在的类型，`recent_wakes` 按 id 倒序
   取 10 条；没有 `wake_policy` 行 → 404 `subscription.not_found`。
5. 两个端点只挂 `event:stream:read`：`viewer` / `analyst` 都能读。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from starlette.requests import Request

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.events.api import admin_events_routes as routes
from app.shared.events.application.admin import (
    RECENT_WAKE_LIMIT,
    GetSubscription,
    ListSubscriptions,
)
from app.shared.events.domain.catalog import EVENT_SEVERITY
from app.shared.events.domain.models import WakeItem, WakePolicyRecord, WakeStatus
from app.shared.events.domain.ports import AgentSummary
from app.shared.kernel.errors import DomainError, Forbidden, NotFound

NOW = datetime(2026, 11, 22, 2, 0, tzinfo=UTC)
READ_PERMISSION = "event:stream:read"


# --------------------------------------------------------------------- 工厂


def _policy(
    agent_id: int,
    *,
    on: list[str] | None = None,
    where: dict[str, Any] | None = None,
    priority: int = 2,
    budget: dict[str, Any] | None = None,
) -> WakePolicyRecord:
    return WakePolicyRecord(
        agent_id=agent_id,
        subscribe_on=list(on if on is not None else ["market.*"]),
        subscribe_where=dict(where or {}),
        priority=priority,
        budget=dict(budget or {}),
    )


def _wake(
    wake_id: int,
    *,
    agent_id: int = 1,
    status: WakeStatus = WakeStatus.QUEUED,
    attempts: int = 0,
) -> WakeItem:
    return WakeItem(
        id=wake_id,
        agent_id=agent_id,
        event_id=wake_id,
        priority=1,
        status=status,
        attempts=attempts,
        run_after=None,
        claimed_at=None,
        created_at=NOW - timedelta(minutes=wake_id),
    )


def _agent(agent_id: int, *, name: str | None = None, status: str = "active") -> AgentSummary:
    return AgentSummary(
        agent_id=agent_id, name=name or f"agent-{agent_id}", status=status
    )


# --------------------------------------------------------------------- Fake


class FakeAdminStore:
    """只实现订阅相关的读接口；`wake_policy` 一个 agent 一行。"""

    def __init__(
        self,
        *,
        policies: list[WakePolicyRecord] | None = None,
        wakes: list[WakeItem] | None = None,
    ) -> None:
        self.policies = list(policies or [])
        self.wakes = list(wakes or [])
        self.policy_calls: list[list[int] | None] = []
        self.wake_calls: list[dict[str, Any]] = []
        self.commits = 0

    async def list_policies(
        self, *, agent_ids: list[int] | None = None
    ) -> list[WakePolicyRecord]:
        self.policy_calls.append(None if agent_ids is None else list(agent_ids))
        if agent_ids is None:
            return list(self.policies)
        wanted = set(agent_ids)
        return [policy for policy in self.policies if policy.agent_id in wanted]

    async def list_wakes(
        self,
        *,
        agent_id: int | None = None,
        status: WakeStatus | None = None,
        limit: int = 50,
    ) -> list[WakeItem]:
        self.wake_calls.append(
            {"agent_id": agent_id, "status": status, "limit": limit}
        )
        rows = [
            wake for wake in self.wakes if agent_id is None or wake.agent_id == agent_id
        ]
        if status is not None:
            rows = [wake for wake in rows if wake.status == status]
        return sorted(rows, key=lambda wake: wake.id, reverse=True)[:limit]

    async def commit(self) -> None:
        self.commits += 1


class FakeDirectory:
    """`AgentDirectoryPort`：记录调用，证明是批量查而不是逐行。"""

    def __init__(self, agents: list[AgentSummary] | None = None) -> None:
        self.agents = {agent.agent_id: agent for agent in (agents or [])}
        self.calls: list[list[int]] = []

    async def get_many(self, agent_ids: list[int]) -> dict[int, AgentSummary]:
        self.calls.append(list(agent_ids))
        return {i: self.agents[i] for i in agent_ids if i in self.agents}


# --------------------------------------------------------------------- 列表


async def test_list_returns_every_configured_subscription():
    store = FakeAdminStore(
        policies=[_policy(1), _policy(2, on=["risk.stop_loss"])],
        wakes=[],
    )
    directory = FakeDirectory([_agent(1), _agent(2, name="risk-bot")])

    result = await ListSubscriptions(store, directory).execute(page=1, page_size=50)

    assert [item["agent_id"] for item in result["items"]] == [1, 2]
    assert [item["agent_name"] for item in result["items"]] == ["agent-1", "risk-bot"]
    assert result["total"] == 2
    assert result["page"] == 1
    assert result["page_size"] == 50
    assert result["total_pages"] == 1


async def test_list_orders_by_agent_id_so_paging_is_stable():
    store = FakeAdminStore(policies=[_policy(9), _policy(3), _policy(7)])
    directory = FakeDirectory([_agent(3), _agent(7), _agent(9)])

    result = await ListSubscriptions(store, directory).execute(page=1, page_size=2)

    assert [item["agent_id"] for item in result["items"]] == [3, 7]
    assert result["total_pages"] == 2


async def test_event_type_filter_matches_wildcard_subscriptions():
    """A 精确订阅 `market.limit_up`、B 通配 `market.*` → 传 `market.limit_up` 两个都返回。"""
    store = FakeAdminStore(
        policies=[
            _policy(1, on=["market.limit_up"]),
            _policy(2, on=["market.*"]),
            _policy(3, on=["risk.stop_loss"]),
        ]
    )
    directory = FakeDirectory([_agent(1), _agent(2), _agent(3)])

    result = await ListSubscriptions(store, directory).execute(
        event_type="market.limit_up", page=1, page_size=50
    )

    assert [item["agent_id"] for item in result["items"]] == [1, 2]
    assert result["total"] == 2


async def test_event_type_filter_excludes_non_matching_subscriptions():
    store = FakeAdminStore(
        policies=[_policy(1, on=["market.limit_up"]), _policy(3, on=["risk.stop_loss"])]
    )
    directory = FakeDirectory([_agent(1), _agent(3)])

    result = await ListSubscriptions(store, directory).execute(
        event_type="market.limit_up", page=1, page_size=50
    )

    assert [item["agent_id"] for item in result["items"]] == [1]


async def test_event_type_filter_keeps_subscription_that_has_where():
    """`where` 依赖具体事件的 payload，清单页只有类型——不能因此被静默藏起来。"""
    store = FakeAdminStore(
        policies=[_policy(1, on=["market.*"], where={"change_pct": {"gte": 9.5}})]
    )
    directory = FakeDirectory([_agent(1)])

    result = await ListSubscriptions(store, directory).execute(
        event_type="market.limit_up", page=1, page_size=50
    )

    assert [item["agent_id"] for item in result["items"]] == [1]
    # 条件本身原样返回，由人判断是否命中
    assert result["items"][0]["where"] == {"change_pct": {"gte": 9.5}}


async def test_subscribed_to_event_type_is_true_only_when_filtering():
    store = FakeAdminStore(policies=[_policy(1)])
    directory = FakeDirectory([_agent(1)])

    filtered = await ListSubscriptions(store, directory).execute(
        event_type="market.limit_up", page=1, page_size=50
    )
    unfiltered = await ListSubscriptions(store, directory).execute(page=1, page_size=50)

    # 传了类型 → true；没传 → null。不编 false
    assert filtered["items"][0]["subscribed_to_event_type"] is True
    assert unfiltered["items"][0]["subscribed_to_event_type"] is None


async def test_agents_without_policy_do_not_appear():
    """这是订阅清单，不是 agent 清单：没配过 `wake_policy` 的 agent 不出现。"""
    store = FakeAdminStore(policies=[_policy(1)])
    directory = FakeDirectory([_agent(1), _agent(3, name="never-subscribed")])

    result = await ListSubscriptions(store, directory).execute(page=1, page_size=50)

    assert [item["agent_id"] for item in result["items"]] == [1]
    assert result["total"] == 1
    assert [agent_id for ids in directory.calls for agent_id in ids] == [1]


async def test_directory_is_queried_once_for_the_whole_page():
    """N+1 会在每页 50 行时放大成 51 次往返——这里钉死只有 1 次批量查。"""
    policies = [_policy(agent_id) for agent_id in range(1, 13)]
    store = FakeAdminStore(policies=policies)
    directory = FakeDirectory([_agent(agent_id) for agent_id in range(1, 13)])

    result = await ListSubscriptions(store, directory).execute(page=1, page_size=50)

    assert len(result["items"]) == 12
    assert len(directory.calls) == 1
    assert sorted(directory.calls[0]) == list(range(1, 13))


async def test_missing_agent_row_is_hidden_by_default():
    """孤儿订阅默认被挡掉：agent 行没了，它不可能再唤醒任何人。"""
    store = FakeAdminStore(policies=[_policy(7, on=["market.limit_up"])])
    directory = FakeDirectory([])  # 没有这个 agent 行

    result = await ListSubscriptions(store, directory).execute(page=1, page_size=50)

    assert result["items"] == []
    assert result["total"] == 0
    # 隐藏但告知：管理员要知道有多少条被挡掉了
    assert result["orphan_count"] == 1


async def test_include_orphans_returns_null_agent_name():
    """`include_orphans=true` 才返回孤儿行，且不拿 id 冒充名字。"""
    store = FakeAdminStore(policies=[_policy(7, on=["market.limit_up"])])
    directory = FakeDirectory([])

    result = await ListSubscriptions(store, directory).execute(
        include_orphans=True, page=1, page_size=50
    )

    assert result["items"][0]["agent_id"] == 7
    assert result["items"][0]["agent_name"] is None
    assert result["items"][0]["agent_status"] is None
    assert result["total"] == 1
    assert result["orphan_count"] == 1


async def test_orphan_count_counts_hidden_rows_only():
    """一个真 agent + 两个孤儿：默认只返回 1 条，orphan_count 报 2。"""
    store = FakeAdminStore(
        policies=[_policy(1), _policy(8), _policy(9, on=["risk.stop_loss"])]
    )
    directory = FakeDirectory([_agent(1, name="real-bot")])

    default = await ListSubscriptions(store, directory).execute(page=1, page_size=50)
    included = await ListSubscriptions(store, directory).execute(
        include_orphans=True, page=1, page_size=50
    )

    assert [item["agent_id"] for item in default["items"]] == [1]
    assert default["total"] == 1
    assert default["orphan_count"] == 2
    assert [item["agent_id"] for item in included["items"]] == [1, 8, 9]
    assert included["total"] == 3
    assert included["orphan_count"] == 2


async def test_has_budget_filter():
    store = FakeAdminStore(
        policies=[_policy(1, budget={"per_hour": 5}), _policy(2)]
    )
    directory = FakeDirectory([_agent(1), _agent(2)])

    with_budget = await ListSubscriptions(store, directory).execute(
        has_budget=True, page=1, page_size=50
    )
    without_budget = await ListSubscriptions(store, directory).execute(
        has_budget=False, page=1, page_size=50
    )

    assert [item["agent_id"] for item in with_budget["items"]] == [1]
    assert [item["agent_id"] for item in without_budget["items"]] == [2]


async def test_page_beyond_last_clamps_to_last_page():
    store = FakeAdminStore(policies=[_policy(agent_id) for agent_id in range(1, 4)])
    directory = FakeDirectory([_agent(agent_id) for agent_id in range(1, 4)])

    result = await ListSubscriptions(store, directory).execute(page=99, page_size=2)

    assert result["page"] == 2
    assert [item["agent_id"] for item in result["items"]] == [3]


# --------------------------------------------------------------------- 详情


async def test_detail_expands_wildcards_to_registered_types():
    store = FakeAdminStore(
        policies=[_policy(5, on=["market.*", "risk.stop_loss"], priority=1)],
        wakes=[],
    )
    directory = FakeDirectory([_agent(5, name="macro-bot", status="paused")])

    result = await GetSubscription(store, directory).execute(agent_id=5)

    assert result["agent_id"] == 5
    assert result["agent_name"] == "macro-bot"
    assert result["agent_status"] == "paused"
    assert result["on"] == ["market.*", "risk.stop_loss"]
    assert result["priority"] == 1
    # 通配展开成注册表里真实存在的类型，且包含精确订阅的那条
    assert "market.limit_up" in result["matched_event_types"]
    assert "risk.stop_loss" in result["matched_event_types"]
    assert set(result["matched_event_types"]) <= set(EVENT_SEVERITY)
    # 没订阅上的类型不该混进来
    assert "trading.order_filled" not in result["matched_event_types"]


async def test_detail_exact_subscription_expands_to_itself_only():
    store = FakeAdminStore(policies=[_policy(5, on=["market.limit_up"])])
    directory = FakeDirectory([_agent(5)])

    result = await GetSubscription(store, directory).execute(agent_id=5)

    assert result["matched_event_types"] == ["market.limit_up"]


async def test_detail_recent_wakes_are_desc_and_capped():
    store = FakeAdminStore(
        policies=[_policy(5)],
        wakes=[_wake(wake_id, agent_id=5) for wake_id in range(1, 16)],
    )
    directory = FakeDirectory([_agent(5)])

    result = await GetSubscription(store, directory).execute(agent_id=5)

    wakes = result["recent_wakes"]
    assert len(wakes) == RECENT_WAKE_LIMIT
    assert [wake["id"] for wake in wakes] == list(range(15, 15 - RECENT_WAKE_LIMIT, -1))
    assert store.wake_calls == [
        {"agent_id": 5, "status": None, "limit": RECENT_WAKE_LIMIT}
    ]


async def test_detail_only_returns_own_wakes():
    store = FakeAdminStore(
        policies=[_policy(5)], wakes=[_wake(1, agent_id=5), _wake(2, agent_id=6)]
    )
    directory = FakeDirectory([_agent(5), _agent(6)])

    result = await GetSubscription(store, directory).execute(agent_id=5)

    assert [wake["id"] for wake in result["recent_wakes"]] == [1]


async def test_detail_missing_policy_raises_not_found():
    """「这个 agent 没配订阅」和「没这个 agent」要能区分开。"""
    store = FakeAdminStore(policies=[])
    directory = FakeDirectory([_agent(5)])

    with pytest.raises(NotFound) as excinfo:
        await GetSubscription(store, directory).execute(agent_id=5)

    assert excinfo.value.code == "subscription.not_found"
    assert excinfo.value.http_status == 404
    assert excinfo.value.detail == {"agent_id": 5}


# --------------------------------------------------------------------- 路由


class _Session:
    """让路由把 session 交给 Fake（`SqlEventStore(session)` 的替代）。"""

    def __init__(self, store: FakeAdminStore, directory: FakeDirectory) -> None:
        self.store = store
        self.directory = directory


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> _Session:
    fake = _Session(
        FakeAdminStore(
            policies=[
                _policy(1, on=["market.limit_up"]),
                _policy(2, on=["market.*"]),
            ],
            wakes=[_wake(1, agent_id=1)],
        ),
        FakeDirectory([_agent(1), _agent(2)]),
    )
    monkeypatch.setattr(routes, "SqlEventStore", lambda session: session.store)
    monkeypatch.setattr(routes, "SqlAgentDirectory", lambda session: session.directory)
    return fake


async def test_route_lists_subscriptions_with_filter(fakes: _Session):
    response = await routes.admin_list_event_subscriptions(
        None, fakes, event_type="market.limit_up"
    )

    assert response["code"] == 0
    assert [item["agent_id"] for item in response["data"]["items"]] == [1, 2]
    assert response["data"]["items"][0]["subscribed_to_event_type"] is True


async def test_route_excludes_orphans_unless_asked(fakes: _Session):
    fakes.directory.agents.pop(2)  # agent 2 的行没了 = 孤儿

    default = await routes.admin_list_event_subscriptions(None, fakes)
    included = await routes.admin_list_event_subscriptions(
        None, fakes, include_orphans=True
    )

    assert [item["agent_id"] for item in default["data"]["items"]] == [1]
    assert default["data"]["orphan_count"] == 1
    assert [item["agent_id"] for item in included["data"]["items"]] == [1, 2]
    assert included["data"]["items"][1]["agent_name"] is None


async def test_route_rejects_unregistered_event_type(fakes: _Session):
    """拼错一个字母就「悄悄查出空列表」是排查最坏的失败模式。"""
    with pytest.raises(DomainError) as excinfo:
        await routes.admin_list_event_subscriptions(
            None, fakes, event_type="market.limit_upX"
        )

    assert excinfo.value.code == "event.invalid_filter"
    assert excinfo.value.http_status == 400


async def test_route_returns_subscription_detail(fakes: _Session):
    response = await routes.admin_get_event_subscription(1, None, fakes)

    assert response["data"]["agent_id"] == 1
    assert response["data"]["agent_name"] == "agent-1"
    assert response["data"]["recent_wakes"][0]["id"] == 1
    assert "market.limit_up" in response["data"]["matched_event_types"]


# --------------------------------------------------------------------- 权限

SUBSCRIPTION_ROUTES = [
    ("GET", "/api/v1/admin/events/subscriptions"),
    ("GET", "/api/v1/admin/events/subscriptions/{agent_id}"),
]


def _route(method: str, path: str):
    for route in routes.router.routes:
        if route.path == path and method in route.methods:
            return route
    raise AssertionError(f"没找到 {method} {path}")


@pytest.mark.parametrize(("method", "path"), SUBSCRIPTION_ROUTES)
def test_routes_declare_stream_read_permission(method: str, path: str):
    route = _route(method, path)

    permissions = {
        getattr(dep.call, "permission", None) for dep in route.dependant.dependencies
    }
    assert permissions - {None} == {READ_PERMISSION}


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/events/subscriptions",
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


def _patch_auth(monkeypatch: pytest.MonkeyPatch, principal: AdminPrincipal | None) -> None:
    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    class FakeAuth:
        def __init__(self, principal: AdminPrincipal | None) -> None:
            self.principal = principal

        def __call__(self, repo):
            return self

        async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal | None:
            return self.principal

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", FakeAuth(principal))


VIEWER_PERMISSIONS = ("event:stream:read", "task:job:read", "audit:log:read")
ANALYST_PERMISSIONS = (
    "contest:contest:read",
    "agent:agent:read",
    "config:param:read",
    "datasource:endpoint:read",
    "event:stream:read",
    "task:job:read",
    "audit:log:read",
)


@pytest.mark.parametrize(
    ("role_name", "permissions"),
    [("viewer", VIEWER_PERMISSIONS), ("analyst", ANALYST_PERMISSIONS)],
)
async def test_read_only_roles_can_list_subscriptions(
    monkeypatch: pytest.MonkeyPatch, role_name: str, permissions: tuple[str, ...]
):
    _patch_auth(monkeypatch, _principal(role_name, permissions))

    principal = await admin_deps.require_admin(READ_PERMISSION)(_request())

    assert principal.role.name == role_name


async def test_role_without_stream_read_is_forbidden(monkeypatch: pytest.MonkeyPatch):
    _patch_auth(monkeypatch, _principal("contest_ops", ("contest:contest:read",)))

    with pytest.raises(Forbidden) as excinfo:
        await admin_deps.require_admin(READ_PERMISSION)(_request())

    assert excinfo.value.http_status == 403
    assert excinfo.value.detail["permission"] == READ_PERMISSION
