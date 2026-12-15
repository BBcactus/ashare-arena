"""Agent 生命周期单测：换引擎 / 解绑 / 删除（`docs/agent-lifecycle.md` §3–§5）。

要守住的口径：
1. **换引擎不丢记忆**：`agent.engine` 变了，agent 本身（id/name/mandate）不动；
2. **解绑/删除 = 吊销凭据**：该 principal 名下 active 的 apikey 全部 revoked，
   本地 listener 下一次轮询就 401；
3. **删除必须派发 `agent.deleted`（P0 定向）**：事件流里留痕，owner 收站内信。
   注意它**不会**变成 listener 的唤醒项：同一事务里 `purge_runtime` 就清掉了
   `wake_policy`/`wake_queue`，listener 的真实信号是下一次轮询的 401。

`FakeIdentityRepo.emit` 是派发口径的替身：真实实现走 `PublishEvent`（匹配订阅 →
写 wake_queue → 跑 hooks），桩只记录，断言「事件被派发了」。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.identity.application.agents import (
    DeleteAgent,
    ExchangePairingCode,
    IssuePairingCode,
    UnbindEngine,
    UpdateAgentProfile,
    hash_secret,
)
from app.identity.domain.models import (
    Agent,
    AgentEngine,
    AgentStatus,
    ApiKey,
    ApiKeyStatus,
    AutoLevel,
    Mandate,
    PairingCode,
    Principal,
    PrincipalKind,
)
from app.shared.events.domain.catalog import severity_of
from app.shared.events.domain.models import NewEvent

NOW = datetime(2026, 11, 21, 9, 30, tzinfo=UTC)


class FakeIdentityRepo:
    def __init__(self) -> None:
        self.agents: dict[int, Agent] = {}
        self.principals: dict[int, Principal] = {}
        self.keys: dict[int, ApiKey] = {}
        self.pairings: dict[int, PairingCode] = {}
        self.commits = 0
        self.emitted: list[NewEvent] = []

    # -- 造数 -----------------------------------------------------------

    def seed(self, *, agent_id: int = 1, engine: AgentEngine | None = None) -> Agent:
        principal = Principal(
            id=100 + agent_id,
            kind=PrincipalKind.AGENT,
            display_name=f"a{agent_id}",
            created_at=NOW,
        )
        self.principals[principal.id] = principal
        agent = Agent(
            id=agent_id,
            principal_id=principal.id,
            name=f"a{agent_id}",
            role="稳健打板手",
            mandate=Mandate(
                max_position_pct=0.2,
                max_gross_pct=1.0,
                max_daily_loss_pct=0.03,
                max_trades_per_day=5,
            ),
            status=AgentStatus.ACTIVE,
            auto_level=AutoLevel.L2,
            autoexec_enabled=True,
            memory_namespace=f"agent.a{agent_id}",
            engine=engine,
            engine_bound_at=NOW if engine is not None else None,
        )
        self.agents[agent_id] = agent
        return agent

    def seed_key(self, agent: Agent, *, status: ApiKeyStatus = ApiKeyStatus.ACTIVE) -> ApiKey:
        key = ApiKey(
            id=len(self.keys) + 1,
            principal_id=agent.principal_id,
            name="default",
            status=status,
            expires_at=None,
            last_used_at=None,
            created_at=NOW,
        )
        self.keys[key.id] = key
        return key

    # -- port -----------------------------------------------------------

    async def get_agent(self, agent_id: int) -> Agent | None:
        return self.agents.get(agent_id)

    async def get_agent_for_update(self, agent_id: int) -> Agent | None:
        """桩里没有真实行锁，语义等同 `get_agent`（并发由真库用例覆盖）。"""
        return self.agents.get(agent_id)

    async def get_agent_by_principal(self, principal_id: int) -> Agent | None:
        return next((a for a in self.agents.values() if a.principal_id == principal_id), None)

    async def get_principal(self, principal_id: int) -> Principal | None:
        return self.principals.get(principal_id)

    async def update_agent_profile(
        self,
        agent_id: int,
        *,
        name: str | None = None,
        role: str | None = None,
        mandate: Mandate | None = None,
        autoexec_enabled: bool | None = None,
    ) -> Agent | None:
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        agent = replace(
            agent,
            name=agent.name if name is None else name,
            role=agent.role if role is None else role,
            mandate=agent.mandate if mandate is None else mandate,
            autoexec_enabled=(
                agent.autoexec_enabled
                if autoexec_enabled is None
                else autoexec_enabled
            ),
        )
        self.agents[agent_id] = agent
        return agent

    async def set_agent_engine(
        self, agent_id: int, engine: AgentEngine | None, bound_at: datetime | None
    ) -> Agent | None:
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        agent = replace(agent, engine=engine, engine_bound_at=bound_at)
        self.agents[agent_id] = agent
        return agent

    async def set_agent_status(self, agent_id: int, status: AgentStatus) -> Agent | None:
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        agent = replace(agent, status=status)
        self.agents[agent_id] = agent
        return agent

    async def mark_agent_deleted(self, agent_id: int, at: datetime) -> Agent | None:
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        agent = replace(agent, status=AgentStatus.DISABLED, deleted_at=at)
        self.agents[agent_id] = agent
        return agent

    async def list_api_keys(self, principal_id: int) -> list[ApiKey]:
        return [k for k in self.keys.values() if k.principal_id == principal_id]

    async def revoke_api_key(self, key_id: int, at: datetime) -> None:
        self.keys[key_id] = replace(
            self.keys[key_id], status=ApiKeyStatus.REVOKED, revoked_at=at
        )

    async def create_api_key(
        self,
        *,
        principal_id: int,
        key_hash: str,
        name: str,
        expires_at: datetime | None,
        user_credential_version: int = 0,
    ) -> ApiKey:
        key = ApiKey(
            id=len(self.keys) + 1,
            principal_id=principal_id,
            name=name,
            status=ApiKeyStatus.ACTIVE,
            expires_at=expires_at,
            last_used_at=None,
            created_at=NOW,
            user_credential_version=user_credential_version,
        )
        self.keys[key.id] = key
        return key

    async def create_pairing_code(
        self,
        *,
        principal_id: int,
        agent_id: int | None,
        code_hash: str,
        expires_at: datetime,
        engine: str | None = None,
        user_credential_version: int = 0,
    ) -> PairingCode:
        pairing = PairingCode(
            id=len(self.pairings) + 1,
            principal_id=principal_id,
            agent_id=agent_id,
            code_hash=code_hash,
            expires_at=expires_at,
            used_at=None,
            created_at=NOW,
            engine=AgentEngine.parse(engine),
            user_credential_version=user_credential_version,
        )
        self.pairings[pairing.id] = pairing
        return pairing

    async def get_pairing_by_hash(self, code_hash: str) -> PairingCode | None:
        return next((p for p in self.pairings.values() if p.code_hash == code_hash), None)

    async def claim_pairing_code(self, pairing_id: int, at: datetime) -> bool:
        code = self.pairings.get(pairing_id)
        if code is None or code.used_at is not None:
            return False
        self.pairings[pairing_id] = replace(code, used_at=at)
        return True

    async def invalidate_pairing_codes(self, agent_id: int, at: datetime) -> int:
        count = 0
        for pairing_id, code in list(self.pairings.items()):
            if code.agent_id == agent_id and code.used_at is None:
                self.pairings[pairing_id] = replace(code, used_at=at)
                count += 1
        return count

    async def commit(self) -> None:
        self.commits += 1

    async def emit(self, event: NewEvent) -> bool:
        """派发口径的桩：真实现是 `PublishEvent.execute`（订阅 → wake_queue → hooks）。"""
        self.emitted.append(event)
        return True


class FakePurge:
    """`AgentPurgePort` 的桩：`has_history` 决定删除走哪条路，`exposure_*` 决定是否被拦。"""

    def __init__(
        self,
        *,
        has_history: bool = True,
        counts: dict[str, int] | None = None,
        positions: int = 0,
        open_orders: int = 0,
        accounts: int = 0,
    ) -> None:
        self.has_history = has_history
        self.counts = counts if counts is not None else ({"note": 1} if has_history else {})
        self.positions = positions
        self.open_orders = open_orders
        self.accounts = accounts
        self.runtime_purged: list[tuple[int, int]] = []
        self.owned_purged: list[int] = []
        self.hard_deleted: list[int] = []

    async def inspect(self, agent_id: int):
        from app.shared.agent_purge.domain import AgentPurgeReport

        return AgentPurgeReport(has_history=self.has_history, counts=self.counts)

    async def open_exposure(self, agent_id: int, principal_id: int):
        from app.shared.agent_purge.domain import AgentExposure

        return AgentExposure(
            account_count=self.accounts,
            position_count=self.positions,
            open_order_count=self.open_orders,
        )

    async def purge_runtime(self, agent_id: int, principal_id: int) -> int:
        self.runtime_purged.append((agent_id, principal_id))
        return 0

    async def purge_owned(self, agent_id: int) -> int:
        self.owned_purged.append(agent_id)
        return 0

    async def hard_delete(self, agent_id: int) -> None:
        self.hard_deleted.append(agent_id)


@pytest.mark.asyncio
async def test_update_profile_merges_mandate_and_keeps_memory():
    repo = FakeIdentityRepo()
    repo.seed()
    result = await UpdateAgentProfile(repo).execute(
        agent_id=1, name="  新名字  ", max_position_pct=0.05
    )
    updated = result.agent
    assert updated.name == "新名字"
    # 只改传了的那一项，其余 mandate 保持原值
    assert float(updated.mandate.max_position_pct) == pytest.approx(0.05)
    assert updated.mandate.max_gross_pct == pytest.approx(1.0)
    assert updated.memory_namespace == "agent.a1"


@pytest.mark.asyncio
async def test_update_profile_rejects_blank_name():
    repo = FakeIdentityRepo()
    repo.seed()
    from app.shared.kernel.errors import InvalidArgument

    with pytest.raises(InvalidArgument):
        await UpdateAgentProfile(repo).execute(agent_id=1, name="   ")


@pytest.mark.asyncio
async def test_unbind_revokes_keys_and_clears_engine():
    repo = FakeIdentityRepo()
    agent = repo.seed(engine=AgentEngine.CLAUDE)
    active = repo.seed_key(agent)
    revoked = repo.seed_key(agent, status=ApiKeyStatus.REVOKED)

    updated, count = await UnbindEngine(repo).execute(agent_id=1, now=NOW)

    assert count == 1
    assert updated.engine is None
    assert updated.engine_bound_at is None
    assert repo.keys[active.id].status is ApiKeyStatus.REVOKED
    # 已经是 revoked 的不重复计数
    assert repo.keys[revoked.id].status is ApiKeyStatus.REVOKED
    (event,) = repo.emitted
    assert event.type == "agent.unbound"
    assert event.payload["target_agent_id"] == 1
    assert event.payload["engine"] == "claude"


@pytest.mark.asyncio
async def test_delete_with_history_soft_deletes_and_emits_p0_event():
    repo = FakeIdentityRepo()
    purge = FakePurge(has_history=True)
    agent = repo.seed(engine=AgentEngine.CODEX)
    key = repo.seed_key(agent)
    _plain, pairing = await IssuePairingCode(repo).execute(agent_id=1, now=NOW)

    result = await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)

    assert result.mode == "soft"
    assert result.agent.status is AgentStatus.DISABLED
    assert repo.agents[1].deleted_at == NOW
    assert repo.keys[key.id].status is ApiKeyStatus.REVOKED
    # 未兑换的配对码一并作废：软删是终态，旧码不能再换出 apikey 复活 agent。
    assert repo.pairings[pairing.id].used_at == NOW
    assert purge.hard_deleted == []
    (event,) = repo.emitted
    assert event.type == "agent.deleted"
    assert severity_of("agent.deleted") == 0
    assert event.payload["target_agent_id"] == 1
    assert event.payload["engine"] == "codex"
    assert event.payload["mode"] == "soft"
    # 幂等：再删一次不再发事件、不再清行
    purge.runtime_purged.clear()
    again = await DeleteAgent(repo, purge).execute(agent_id=1, now=NOW)
    assert again.mode == "soft"
    assert len(repo.emitted) == 1
    assert purge.runtime_purged == []


@pytest.mark.asyncio
async def test_exchange_new_engine_revokes_old_key_and_rebinds():
    repo = FakeIdentityRepo()
    agent = repo.seed(engine=AgentEngine.CODEX)
    old_key = repo.seed_key(agent)
    plain, _ = await IssuePairingCode(repo).execute(
        agent_id=1, engine="claude", now=NOW
    )

    new_plain, new_key, updated = await ExchangePairingCode(repo).execute(
        code=plain, now=NOW + timedelta(minutes=1)
    )

    assert new_plain.startswith("zt_")
    assert repo.keys[old_key.id].status is ApiKeyStatus.REVOKED
    assert new_key.status is ApiKeyStatus.ACTIVE
    assert updated.engine is AgentEngine.CLAUDE
    assert updated.engine_bound_at is not None
    # agent 身份本身没变（记忆挂 agent_id，不受换引擎影响）
    assert updated.id == agent.id
    assert updated.name == agent.name


@pytest.mark.asyncio
async def test_pairing_code_hashes_secret_and_records_engine():
    repo = FakeIdentityRepo()
    repo.seed()
    plain, code = await IssuePairingCode(repo).execute(agent_id=1, engine="dsh", now=NOW)
    assert code.engine is AgentEngine.DSH
    assert code.code_hash == hash_secret(plain)
    assert plain not in {p.code_hash for p in repo.pairings.values()}


@pytest.mark.asyncio
async def test_soft_deleted_agent_rejects_issue_and_exchange():
    """软删是终态：既不能再签新码，旧码也不能把 agent 换回来（不依赖 purge 删行）。"""
    from app.shared.kernel.errors import NotFound

    repo = FakeIdentityRepo()
    agent = repo.seed()
    plain, _pairing = await IssuePairingCode(repo).execute(agent_id=agent.id, now=NOW)
    # 模拟「配对码行还在、agent 已软删」：DeleteAgent 的 purge 也会删行，但
    # 用例层端口的不变量不能靠别的组件兜底。
    await repo.mark_agent_deleted(agent.id, NOW)

    with pytest.raises(NotFound):
        await IssuePairingCode(repo).execute(agent_id=agent.id, now=NOW)
    with pytest.raises(NotFound):
        await ExchangePairingCode(repo).execute(
            code=plain, now=NOW + timedelta(minutes=1)
        )
