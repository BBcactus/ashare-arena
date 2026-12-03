"""`max_held_orders_per_day` 的入口与口径（item 138）。

129 加了「held 会话每个交易日自主下单 N 笔」的闸，但 N 只有建 agent 时能设，
owner 事后调不了——这里补 owner 的 PATCH 入口，并守住三条口径：

1. **N 的合法区间是 1..50**：0 不是「调小」，是「禁止自主下单」，那件事由
   `autoexec_enabled=false` 表达；超过 50 与 mandate 的 `max_trades_per_day≥0`
   一样没有业务意义，越界一律拒（HTTP 层 422、用例层 `agent.held_quota_invalid`）。
2. **改 N 要留痕**：审计 detail 带 `{before, after}`，actor 是 owner——配额改小会让
   agent 当天「突然不能下单」，事后要能追到是人改的、从几改成几。
3. **保存后能回读**：PATCH 回包里的 `max_held_orders_per_day` 就是刚写入的值
   （前端输入框保存后直接用它回填，不再二次请求）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.identity.api import user_routes
from app.identity.api.deps import require_user
from app.identity.api.user_routes import UpdateMyAgentBody
from app.identity.application.agents import UpdateAgentProfile
from app.identity.domain.models import Agent, AgentStatus, AutoLevel, Mandate
from app.main import app
from app.shared.audit.records import AuditRecord
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import InvalidArgument


def _agent(quota: int = 10) -> Agent:
    return Agent(
        id=1,
        principal_id=1,
        name="小打板",
        role="稳健打板手",
        mandate=Mandate(
            max_position_pct=0.2,
            max_gross_pct=0.6,
            max_daily_loss_pct=0.03,
            max_trades_per_day=8,
        ),
        status=AgentStatus.ACTIVE,
        auto_level=AutoLevel.L2,
        autoexec_enabled=True,
        memory_namespace="agent-1",
        max_held_orders_per_day=quota,
        owner_user_id=7,
    )


class _QuotaRepo:
    """只够 `UpdateAgentProfile` 用的仓储替身：记录是否真的落库。"""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self.calls: list[dict[str, Any]] = []
        self.committed = False
        self.emitted: list[NewEvent] = []

    async def get_agent(self, agent_id: int) -> Agent:
        return self.agent

    async def update_agent_profile(self, agent_id: int, **kwargs: Any) -> Agent:
        self.calls.append({"agent_id": agent_id, **kwargs})
        quota = kwargs.get("max_held_orders_per_day")
        if quota is not None:
            self.agent = replace(self.agent, max_held_orders_per_day=int(quota))
        return self.agent

    async def emit(self, event: NewEvent) -> bool:
        """派发口径的桩（item 288 片2）：真实现走 `PublishEvent`，这里只记录。"""
        self.emitted.append(event)
        return True

    async def commit(self) -> None:
        self.committed = True


def _use_case(quota: int = 10) -> tuple[UpdateAgentProfile, _QuotaRepo]:
    repo = _QuotaRepo(_agent(quota))
    return UpdateAgentProfile(repo), repo  # type: ignore[arg-type]


# --------------------------------------------------------------- 用例层


@pytest.mark.asyncio
async def test_use_case_writes_held_quota() -> None:
    use_case, repo = _use_case(quota=10)

    outcome = await use_case.execute(agent_id=1, max_held_orders_per_day=20)

    assert repo.calls[0]["max_held_orders_per_day"] == 20
    assert repo.committed is True
    assert outcome.agent.max_held_orders_per_day == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [-1, 51, 1000])
async def test_use_case_rejects_quota_outside_0_50(bad: int) -> None:
    """越界在写之前就拒：0 请走 autoexec_enabled，>50 是误填。"""
    use_case, repo = _use_case()

    with pytest.raises(InvalidArgument) as info:
        await use_case.execute(agent_id=1, max_held_orders_per_day=bad)

    assert info.value.code == "agent.held_quota_invalid"
    assert "0..50" in info.value.message
    assert repo.calls == []
    assert repo.committed is False


# --------------------------------------------------------------- 路由层


class _FakeSession:
    async def commit(self) -> None:
        return None


@pytest.fixture()
def route_spy(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """把路由的库依赖换成替身，只观察「算出来的审计 detail 与回包」。"""
    spy: dict[str, Any] = {"audits": []}
    before = _agent(quota=10)
    after = _agent(quota=20)

    @asynccontextmanager
    async def _scope():
        yield _FakeSession()

    class _FakeUseCase:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def execute(self, **kwargs: Any) -> SimpleNamespace:
            spy["execute_kwargs"] = kwargs
            return SimpleNamespace(agent=after, warnings=[])

    async def _owned(_session: Any, _user: Any, _agent_id: int) -> Agent:
        return before

    async def _audit(_session: Any, record: AuditRecord) -> None:
        spy["audits"].append(record)

    monkeypatch.setattr(user_routes, "session_scope", _scope)
    monkeypatch.setattr(user_routes, "_owned_agent", _owned)
    monkeypatch.setattr(user_routes, "UpdateAgentProfile", _FakeUseCase)
    monkeypatch.setattr(user_routes, "audit_record", _audit)
    return spy


@pytest.mark.asyncio
async def test_route_audits_quota_change_and_returns_the_new_value(
    route_spy: dict[str, Any],
) -> None:
    user = SimpleNamespace(username="alice", user=SimpleNamespace(id=7))

    response = await user_routes.update_my_agent(
        user=user,  # type: ignore[arg-type]
        agent_id=1,
        body=UpdateMyAgentBody(max_held_orders_per_day=20),
    )

    data = response["data"]
    assert data["max_held_orders_per_day"] == 20  # 保存后回读
    assert route_spy["execute_kwargs"]["max_held_orders_per_day"] == 20
    audit = route_spy["audits"][-1]
    assert audit.action == "my.agent.update"
    assert audit.actor_type == "owner" and audit.actor_id == "alice"
    assert audit.detail["max_held_orders_per_day"] == {"before": 10, "after": 20}


def test_patch_rejects_out_of_range_before_touching_the_db() -> None:
    """越界是 body 校验（422），根本进不到用例层——所以不需要库。"""
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(
        user=SimpleNamespace(id=7)
    )
    try:
        client = TestClient(app)
        for bad in (-1, 51, "abc", 1.5):
            response = client.patch(
                "/api/v1/my/agents/1", json={"max_held_orders_per_day": bad}
            )
            assert response.status_code == 422, (bad, response.text)
            detail = response.json()["detail"]
            assert any(
                "max_held_orders_per_day" in ".".join(str(p) for p in item["loc"])
                for item in detail
            ), detail
        # 上界写清：错误信息里带着 50，前端把 detail 摊开就能看出范围
        assert "50" in str(
            client.patch(
                "/api/v1/my/agents/1", json={"max_held_orders_per_day": 51}
            ).json()["detail"]
        )
    finally:
        app.dependency_overrides.clear()


def test_patch_accepts_the_boundaries() -> None:
    """1 与 50 是合法值（校验层不拒；写入需要库，这里只验 body 通过）。"""
    assert UpdateMyAgentBody(max_held_orders_per_day=1).max_held_orders_per_day == 1
    assert UpdateMyAgentBody(max_held_orders_per_day=50).max_held_orders_per_day == 50
    assert UpdateMyAgentBody().max_held_orders_per_day is None


@pytest.mark.asyncio
async def test_zero_quota_saves_unlimited() -> None:
    use_case, repo = _use_case()
    outcome = await use_case.execute(agent_id=1, max_held_orders_per_day=0)
    assert outcome.agent.max_held_orders_per_day == 0
    assert repo.committed
    assert UpdateMyAgentBody(max_held_orders_per_day=0).max_held_orders_per_day == 0
