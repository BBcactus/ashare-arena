"""身份接入 + 编排工作台单测。

覆盖三块「不可退让」的规则：
1. **身份只来自绑定**：apikey → principal → agent，不看请求体；明文只出现一次；
2. **mandate 是硬约束**：越权区间直接构造失败；
3. **写出去的判断必须可复查**：note 带证据、plan 五段式、agenda 有上限。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.agent.application.wake import (
    MAX_SELF_TRIGGERS_PER_DAY,
    AgendaDispatcher,
    CreateSelfTrigger,
    ExpirePlans,
    ScheduleWake,
)
from app.agent.application.workspace import (
    MAX_AGENDA_HORIZON_DAYS,
    AddAgenda,
    CloseAgenda,
    CreatePlan,
    DropAgenda,
    GetDesk,
    ListAgenda,
    ListNotes,
    ListPlans,
    SetDesk,
    UpdatePlan,
    WriteNote,
)
from app.agent.domain.models import (
    AgendaItem,
    AgendaKind,
    AgendaStatus,
    Desk,
    Note,
    Plan,
    PlanStatus,
)
from app.identity.application.agents import (
    DEFAULT_SUBSCRIPTIONS,
    Authenticate,
    CreateAgent,
    ExchangePairingCode,
    IssueApiKey,
    IssuePairingCode,
    RevokeApiKey,
    SessionAccess,
    hash_secret,
)
from app.identity.domain.models import (
    AccessLevel,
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
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    PublishReceipt,
    Severity,
    WakePolicyRecord,
)
from app.shared.kernel.errors import (
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
    RateLimited,
    Unauthorized,
)
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


# ---------------------------------------------------------------------------
# Fake 仓储
# ---------------------------------------------------------------------------


class FakeIdentityRepo:
    def __init__(self) -> None:
        self.principals: dict[int, Principal] = {}
        self.agents: dict[int, Agent] = {}
        self.api_keys: dict[int, ApiKey] = {}
        self.pairings: dict[int, PairingCode] = {}
        self.commits = 0
        self._seq = 0

    def _id(self) -> int:
        self._seq += 1
        return self._seq

    async def create_principal(self, *, kind: str, display_name: str) -> Principal:
        principal = Principal(
            id=self._id(), kind=PrincipalKind(kind), display_name=display_name, created_at=NOW
        )
        self.principals[principal.id] = principal
        return principal

    async def get_principal(self, principal_id: int) -> Principal | None:
        return self.principals.get(principal_id)

    async def create_agent(
        self,
        *,
        principal_id: int,
        name: str,
        role: str,
        max_position_pct: float,
        max_gross_pct: float,
        max_daily_loss_pct: float,
        max_trades_per_day: int,
        auto_level: str,
        memory_namespace: str,
        playbook_id: int | None = None,
        owner_user_id: int | None = None,
    ) -> Agent:
        agent = Agent(
            id=self._id(),
            principal_id=principal_id,
            name=name,
            role=role,
            owner_user_id=owner_user_id,
            mandate=Mandate(
                max_position_pct=Decimal(str(max_position_pct)),
                max_gross_pct=Decimal(str(max_gross_pct)),
                max_daily_loss_pct=Decimal(str(max_daily_loss_pct)),
                max_trades_per_day=max_trades_per_day,
            ),
            status=AgentStatus.ACTIVE,
            auto_level=AutoLevel(auto_level),
            autoexec_enabled=False,
            memory_namespace=memory_namespace,
            playbook_id=playbook_id,
            created_at=NOW,
        )
        self.agents[agent.id] = agent
        return agent

    async def get_agent(self, agent_id: int) -> Agent | None:
        return self.agents.get(agent_id)

    async def get_agent_for_update(self, agent_id: int) -> Agent | None:
        """桩里没有真实行锁，语义等同 `get_agent`（并发由真库用例覆盖）。"""
        return self.agents.get(agent_id)

    async def get_agent_by_principal(self, principal_id: int) -> Agent | None:
        return next((a for a in self.agents.values() if a.principal_id == principal_id), None)

    async def is_agent_name_taken(self, name: str) -> bool:
        # 软删让出名字：与 uq_agent_name_active（deleted_at IS NULL）同口径。
        return any(
            agent.name == name and agent.deleted_at is None
            for agent in self.agents.values()
        )

    async def list_agents(self) -> list[Agent]:
        return list(self.agents.values())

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
            id=self._id(),
            principal_id=principal_id,
            name=name,
            status=ApiKeyStatus.ACTIVE,
            expires_at=expires_at,
            last_used_at=None,
            created_at=NOW,
            user_credential_version=user_credential_version,
        )
        self.api_keys[key.id] = key
        return key

    def _find_key(self, **match: object) -> ApiKey | None:
        for row in self.api_keys.values():
            if row.principal_id == match.get("principal_id"):
                return row
        return None

    async def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        return self._hashes.get(key_hash) if hasattr(self, "_hashes") else None

    async def get_api_key_by_id(self, key_id: int) -> ApiKey | None:
        return self.api_keys.get(key_id)

    async def touch_api_key(self, key_id: int, at: datetime) -> None:
        key = self.api_keys[key_id]
        self.api_keys[key_id] = ApiKey(
            id=key.id,
            principal_id=key.principal_id,
            name=key.name,
            status=key.status,
            expires_at=key.expires_at,
            last_used_at=at,
            created_at=key.created_at,
            revoked_at=key.revoked_at,
            user_credential_version=key.user_credential_version,
        )

    async def revoke_api_key(self, key_id: int, at: datetime) -> None:
        key = self.api_keys[key_id]
        self.api_keys[key_id] = ApiKey(
            id=key.id,
            principal_id=key.principal_id,
            name=key.name,
            status=ApiKeyStatus.REVOKED,
            expires_at=key.expires_at,
            last_used_at=key.last_used_at,
            created_at=key.created_at,
            revoked_at=at,
            user_credential_version=key.user_credential_version,
        )

    async def list_api_keys(self, principal_id: int) -> list[ApiKey]:
        return [k for k in self.api_keys.values() if k.principal_id == principal_id]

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
        code = PairingCode(
            id=self._id(),
            principal_id=principal_id,
            agent_id=agent_id,
            code_hash=code_hash,
            expires_at=expires_at,
            used_at=None,
            engine=AgentEngine.parse(engine),
            created_at=NOW,
            user_credential_version=user_credential_version,
        )
        self.pairings[code.id] = code
        self.seen_codes = getattr(self, "seen_codes", {})
        self.seen_codes[code_hash] = code
        return code

    async def get_pairing_by_hash(self, code_hash: str) -> PairingCode | None:
        return next((p for p in self.pairings.values() if p.code_hash == code_hash), None)

    async def claim_pairing_code(self, pairing_id: int, at: datetime) -> bool:
        code = self.pairings.get(pairing_id)
        if code is None or code.used_at is not None:
            return False
        self.pairings[pairing_id] = PairingCode(
            id=code.id,
            principal_id=code.principal_id,
            agent_id=code.agent_id,
            code_hash=code.code_hash,
            expires_at=code.expires_at,
            used_at=at,
            engine=code.engine,
            created_at=code.created_at,
            user_credential_version=code.user_credential_version,
        )
        return True

    async def invalidate_pairing_codes(self, agent_id: int, at: datetime) -> int:
        count = 0
        for pairing_id, code in list(self.pairings.items()):
            if code.agent_id == agent_id and code.used_at is None:
                self.pairings[pairing_id] = PairingCode(
                    id=code.id,
                    principal_id=code.principal_id,
                    agent_id=code.agent_id,
                    code_hash=code.code_hash,
                    expires_at=code.expires_at,
                    used_at=at,
                    engine=code.engine,
                    created_at=code.created_at,
                )
                count += 1
        return count

    async def commit(self) -> None:
        self.commits += 1


class FakeEventStore:
    """只实现身份/编排用到的四个方法。"""

    def __init__(self) -> None:
        self.policies: dict[int, WakePolicyRecord] = {}
        self.events: list[EventRecord] = []
        self.commits = 0

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        self.policies[policy.agent_id] = policy
        return policy

    async def list_policies(self, **_: object) -> list[WakePolicyRecord]:
        return list(self.policies.values())

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        record = EventRecord(
            id=len(self.events) + 1,
            type=event.type,
            severity=event.severity if event.severity is not None else int(Severity.P2),
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=dict(event.payload),
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self.events.append(record)
        return record, True

    async def lock_publish_quota(self, *, key: str) -> None:
        # 内存 Fake 不跑并发：真实仓储用事务级 advisory lock 串行化配额判定
        return None

    async def count_events(
        self,
        *,
        types: list[str] | None = None,
        origin: str | None = None,
        since: datetime | None = None,
    ) -> int:
        rows = self.events
        if types:
            rows = [e for e in rows if e.type in types]
        if origin:
            rows = [e for e in rows if e.origin == origin]
        if since:
            rows = [e for e in rows if e.created_at >= since]
        return len(rows)

    async def enqueue_wake(self, **_: object) -> bool:
        return True

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return 0
    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        # 测试里没有运行记录（= 0 token），token 预算不生效；要测超预算的用例自带假实现
        return 0


    async def commit(self) -> None:
        self.commits += 1


class FakeAgentRepo:
    def __init__(self) -> None:
        self.desks: dict[int, Desk] = {}
        self.agenda: dict[int, AgendaItem] = {}
        self.notes: dict[int, Note] = {}
        self.plans: dict[str, Plan] = {}
        self.commits = 0
        self._seq = 0

    def _id(self) -> int:
        self._seq += 1
        return self._seq

    async def get_desk(self, agent_id: int) -> Desk | None:
        return self.desks.get(agent_id)

    async def upsert_desk(
        self,
        *,
        agent_id: int,
        thesis: str | None = None,
        watchlist: list[str] | None = None,
        open_questions: list[str] | None = None,
        constraints: dict | None = None,
        last_review: date | None = None,
    ) -> Desk:
        current = self.desks.get(agent_id) or Desk(
            agent_id=agent_id,
            thesis="",
            watchlist=[],
            open_questions=[],
            constraints={},
            last_review=None,
        )
        desk = Desk(
            agent_id=agent_id,
            thesis=current.thesis if thesis is None else thesis,
            watchlist=current.watchlist if watchlist is None else watchlist,
            open_questions=current.open_questions if open_questions is None else open_questions,
            constraints=current.constraints if constraints is None else constraints,
            last_review=current.last_review if last_review is None else last_review,
            updated_at=NOW,
        )
        self.desks[agent_id] = desk
        return desk

    async def create_agenda(
        self,
        *,
        agent_id: int,
        kind: AgendaKind | str,
        question: str,
        due_at: datetime,
        priority: int = 2,
        created_by: str = "agent",
        body: str | None = None,
    ) -> AgendaItem:
        item = AgendaItem(
            id=self._id(),
            agent_id=agent_id,
            kind=AgendaKind(kind),
            question=question,
            due_at=due_at,
            priority=priority,
            status=AgendaStatus.PENDING,
            created_by=created_by,
            created_at=NOW,
            body=body,
        )
        self.agenda[item.id] = item
        return item

    async def get_agenda(self, agenda_id: int) -> AgendaItem | None:
        return self.agenda.get(agenda_id)

    async def mark_agenda_dispatched(
        self,
        agenda_id: int,
        *,
        trigger_event_id: int,
        dispatched_at: datetime,
    ) -> None:
        item = self.agenda.get(agenda_id)
        if item is None:
            return
        self.agenda[agenda_id] = replace(
            item,
            status=AgendaStatus.DUE,
            trigger_event_id=trigger_event_id,
            dispatched_at=dispatched_at,
        )

    async def list_agenda(
        self,
        *,
        agent_id: int,
        status: AgendaStatus | str | None = None,
        limit: int = 50,
    ) -> list[AgendaItem]:
        rows = [i for i in self.agenda.values() if i.agent_id == agent_id]
        if status is not None:
            rows = [i for i in rows if i.status.value == str(status)]
        return rows[:limit]

    async def count_pending_agenda(self, agent_id: int) -> int:
        return sum(
            1
            for i in self.agenda.values()
            if i.agent_id == agent_id and i.status == AgendaStatus.PENDING
        )

    async def update_agenda(
        self,
        agenda_id: int,
        *,
        status: AgendaStatus | str | None = None,
        result_note_id: int | None = None,
        auto_closed_at: datetime | None = None,
    ) -> None:
        item = self.agenda[agenda_id]
        self.agenda[agenda_id] = AgendaItem(
            id=item.id,
            agent_id=item.agent_id,
            kind=item.kind,
            question=item.question,
            due_at=item.due_at,
            priority=item.priority,
            status=AgendaStatus(status) if status is not None else item.status,
            created_by=item.created_by,
            result_note_id=item.result_note_id if result_note_id is None else result_note_id,
            created_at=item.created_at,
            body=item.body,
            auto_closed_at=(
                item.auto_closed_at if auto_closed_at is None else auto_closed_at
            ),
        )

    async def delete_agenda(self, agenda_id: int) -> None:
        self.agenda.pop(agenda_id, None)

    async def due_agenda(self, now: datetime) -> list[AgendaItem]:
        return [
            i
            for i in self.agenda.values()
            if i.status == AgendaStatus.PENDING and i.due_at <= now
        ]

    async def create_note(
        self,
        *,
        agent_id: int,
        subject: str,
        claim: str,
        evidence: str,
        confidence: float,
        as_of: datetime,
    ) -> Note:
        note = Note(
            id=self._id(),
            agent_id=agent_id,
            subject=subject,
            claim=claim,
            evidence=evidence,
            confidence=confidence,
            as_of=as_of,
            created_at=NOW,
        )
        self.notes[note.id] = note
        return note

    async def list_notes(
        self, *, agent_id: int, subject: str | None = None, limit: int = 50
    ) -> list[Note]:
        rows = [n for n in self.notes.values() if n.agent_id == agent_id]
        if subject:
            rows = [n for n in rows if n.subject == subject]
        return rows[:limit]

    async def get_note(self, note_id: int) -> Note | None:
        return self.notes.get(note_id)

    async def create_plan(
        self,
        *,
        plan_id: str,
        agent_id: int,
        thesis: str,
        evidence: str,
        triggers: dict,
        sizing: dict,
        stop: dict,
        invalidations: list,
        expiry: datetime | None,
        status: PlanStatus | str,
    ) -> Plan:
        plan = Plan(
            plan_id=plan_id,
            agent_id=agent_id,
            thesis=thesis,
            evidence=evidence,
            triggers=triggers,
            sizing=sizing,
            stop=stop,
            invalidations=invalidations,
            expiry=expiry,
            status=PlanStatus(status),
            created_at=NOW,
        )
        self.plans[plan_id] = plan
        return plan

    async def get_plan(self, plan_id: str) -> Plan | None:
        return self.plans.get(plan_id)

    async def list_plans(
        self,
        *,
        agent_id: int,
        status: PlanStatus | str | None = None,
        limit: int = 50,
    ) -> list[Plan]:
        rows = [p for p in self.plans.values() if p.agent_id == agent_id]
        if status is not None:
            rows = [p for p in rows if p.status.value == str(status)]
        return rows[:limit]

    async def update_plan(self, plan_id: str, fields: dict) -> Plan | None:
        plan = self.plans.get(plan_id)
        if plan is None:
            return None
        updated = Plan(
            plan_id=plan.plan_id,
            agent_id=plan.agent_id,
            thesis=fields.get("thesis", plan.thesis),
            evidence=plan.evidence,
            triggers=fields.get("triggers", plan.triggers),
            sizing=fields.get("sizing", plan.sizing),
            stop=fields.get("stop", plan.stop),
            invalidations=fields.get("invalidations", plan.invalidations),
            expiry=fields.get("expiry", plan.expiry),
            status=PlanStatus(fields["status"]) if "status" in fields else plan.status,
            created_at=plan.created_at,
            updated_at=NOW,
        )
        self.plans[plan_id] = updated
        return updated

    async def expire_plans(self, now: datetime) -> int:
        count = 0
        for plan_id, plan in list(self.plans.items()):
            if plan.expiry is not None and plan.expiry <= now and plan.status in {
                PlanStatus.DRAFT,
                PlanStatus.ACTIVE,
                PlanStatus.TRIGGERED,
            }:
                self.plans[plan_id] = Plan(
                    plan_id=plan.plan_id,
                    agent_id=plan.agent_id,
                    thesis=plan.thesis,
                    evidence=plan.evidence,
                    triggers=plan.triggers,
                    sizing=plan.sizing,
                    stop=plan.stop,
                    invalidations=plan.invalidations,
                    expiry=plan.expiry,
                    status=PlanStatus.EXPIRED,
                    created_at=plan.created_at,
                    updated_at=now,
                )
                count += 1
        return count

    async def list_plan_status_changes(self, plan_ids, *, limit_per_plan: int = 50):
        return []

    async def commit(self) -> None:
        self.commits += 1


# ---------------------------------------------------------------------------
# 身份接入
# ---------------------------------------------------------------------------


class FakeRoleCatalog:
    """本文件只测建 agent 的旁路逻辑：任何角色都存在、mandate 为空（走 settings 兜底）。"""

    async def role_mandate(self, name: str) -> dict:
        return {}

    async def playbook_exists(self, playbook_id: int) -> bool:
        return True

    async def allowed_playbooks(self, name: str) -> list[str] | None:
        return None


def test_mandate_rejects_out_of_range() -> None:
    with pytest.raises(ValueError, match="max_position_pct"):
        Mandate(
            max_position_pct=Decimal(0),
            max_gross_pct=Decimal(1),
            max_daily_loss_pct=Decimal("0.03"),
            max_trades_per_day=5,
        )
    with pytest.raises(ValueError, match="max_trades_per_day"):
        Mandate(
            max_position_pct=Decimal("0.2"),
            max_gross_pct=Decimal(1),
            max_daily_loss_pct=Decimal("0.03"),
            max_trades_per_day=-1,
        )


async def test_create_agent_bootstraps_wake_policy() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="龙头猎手", role="trader")

    assert agent.mandate.max_position_pct == Decimal("0.2")
    assert agent.auto_level == AutoLevel.L2
    assert agent.tradable and agent.can_write
    policy = events.policies[agent.id]
    assert "risk.*" in policy.subscribe_on
    assert "schedule.*" in policy.subscribe_on
    assert policy.budget["max_wakes_per_day"] == 100
    # token 上限按「长会话一天百万起步」的实测量级给，800k 会在下午把 agent 掐成只读
    assert policy.budget["max_tokens_per_day"] == 100_000_000
    # P0 全订
    assert "risk.stop_loss" in DEFAULT_SUBSCRIPTIONS


async def test_create_agent_requires_name() -> None:
    with pytest.raises(InvalidArgument, match="name"):
        await CreateAgent(FakeIdentityRepo(), FakeEventStore(), FakeRoleCatalog()).execute(
            name="  ", role="trader"
        )


async def test_pairing_code_flow_issues_key_once() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, _ = await IssuePairingCode(repo).execute(agent_id=agent.id, now=NOW)

    key_plain, api_key, bound = await ExchangePairingCode(repo).execute(code=plain, now=NOW)
    assert api_key.status == ApiKeyStatus.ACTIVE
    assert bound.id == agent.id
    assert key_plain.startswith("zt_")

    # 一条配对码只能换一次
    with pytest.raises(Forbidden, match="已使用"):
        await ExchangePairingCode(repo).execute(code=plain, now=NOW)


async def test_pairing_code_expiry() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, _ = await IssuePairingCode(repo).execute(agent_id=agent.id, ttl_hours=1, now=NOW)

    with pytest.raises(Forbidden, match="过期"):
        await ExchangePairingCode(repo).execute(code=plain, now=NOW + timedelta(hours=2))
    with pytest.raises(NotFound):
        await ExchangePairingCode(repo).execute(code="pair_不存在的码", now=NOW)


async def test_authenticate_resolves_identity_and_touches_key() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, api_key = await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    repo.seen_codes = getattr(repo, "seen_codes", {})
    repo._hashes = {hash_secret(plain): repo.api_keys[api_key.id]}

    identity = await Authenticate(repo).execute(plain, now=NOW)
    assert identity is not None
    assert identity.agent.id == agent.id
    assert identity.api_key_id == api_key.id
    assert repo.api_keys[api_key.id].last_used_at == NOW


async def test_authenticate_rejects_bad_revoked_and_expired() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, api_key = await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    repo._hashes = {hash_secret(plain): repo.api_keys[api_key.id]}

    assert await Authenticate(repo).execute("", now=NOW) is None
    assert await Authenticate(repo).execute("zt_错的", now=NOW) is None

    await RevokeApiKey(repo).execute(key_id=api_key.id, now=NOW)
    repo._hashes = {hash_secret(plain): repo.api_keys[api_key.id]}
    assert await Authenticate(repo).execute(plain, now=NOW) is None

    # 过期
    repo2, events2 = FakeIdentityRepo(), FakeEventStore()
    agent2 = await CreateAgent(repo2, events2, FakeRoleCatalog()).execute(name="b", role="trader")
    plain2, key2 = await IssueApiKey(repo2).execute(agent_id=agent2.id, ttl_days=1, now=NOW)
    repo2._hashes = {hash_secret(plain2): repo2.api_keys[key2.id]}
    assert (
        await Authenticate(repo2).execute(plain2, now=NOW + timedelta(days=2)) is None
    )


async def test_authenticate_rejects_disabled_and_soft_deleted_agents() -> None:
    """停用/删除是身份状态，不是「key 过期」：必须给可判别的错误码，且不 touch。"""
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, api_key = await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    repo._hashes = {hash_secret(plain): repo.api_keys[api_key.id]}

    repo.agents[agent.id] = replace(agent, status=AgentStatus.DISABLED)
    with pytest.raises(Unauthorized) as disabled:
        await Authenticate(repo).execute(plain, now=NOW)
    assert disabled.value.code == "agent.disabled"
    assert repo.api_keys[api_key.id].last_used_at is None

    repo.agents[agent.id] = replace(
        agent, status=AgentStatus.DISABLED, deleted_at=NOW
    )
    with pytest.raises(Unauthorized) as deleted:
        await Authenticate(repo).execute(plain, now=NOW)
    assert deleted.value.code == "agent.deleted"
    assert repo.api_keys[api_key.id].last_used_at is None


async def test_authenticate_still_allows_paused_agent() -> None:
    """暂停只停唤醒（`docs/my-agent.md` §7），凭据与工具调用不受影响。"""
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, api_key = await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    repo._hashes = {hash_secret(plain): repo.api_keys[api_key.id]}
    repo.agents[agent.id] = replace(agent, status=AgentStatus.PAUSED)

    identity = await Authenticate(repo).execute(plain, now=NOW)

    assert identity is not None and identity.agent.id == agent.id


async def test_authenticate_recovers_if_status_returns_to_active() -> None:
    """认证只拒现状、不批量吊销：状态一旦回到 active，同一把 key 立刻可用。

    产品上 `disabled` 是终态（`UpdateAgentStatus` 409 `agent.status_terminal`），
    可达的恢复只有 `paused → active`；这里直接改仓储状态，证明「认证处拒」不是靠
    吊销凭据实现的，撤销/恢复逻辑自洽。
    """
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, api_key = await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    repo._hashes = {hash_secret(plain): repo.api_keys[api_key.id]}

    repo.agents[agent.id] = replace(agent, status=AgentStatus.DISABLED)
    with pytest.raises(Unauthorized):
        await Authenticate(repo).execute(plain, now=NOW)

    repo.agents[agent.id] = replace(agent, status=AgentStatus.ACTIVE)
    identity = await Authenticate(repo).execute(plain, now=NOW)

    assert identity is not None and identity.api_key_id == api_key.id


async def test_issue_api_key_refuses_disabled_and_deleted_agents() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")

    repo.agents[agent.id] = replace(agent, status=AgentStatus.DISABLED)
    with pytest.raises(Conflict) as disabled:
        await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    assert disabled.value.code == "agent.disabled"

    repo.agents[agent.id] = replace(agent, status=AgentStatus.DISABLED, deleted_at=NOW)
    with pytest.raises(NotFound) as deleted:
        await IssueApiKey(repo).execute(agent_id=agent.id, now=NOW)
    assert deleted.value.code == "agent.not_owned"


async def test_exchange_pairing_code_refuses_disabled_agent() -> None:
    repo, events = FakeIdentityRepo(), FakeEventStore()
    agent = await CreateAgent(repo, events, FakeRoleCatalog()).execute(name="a", role="trader")
    plain, _ = await IssuePairingCode(repo).execute(agent_id=agent.id, now=NOW)
    repo.agents[agent.id] = replace(agent, status=AgentStatus.DISABLED)

    with pytest.raises(Conflict) as disabled:
        await ExchangePairingCode(repo).execute(code=plain, now=NOW)

    assert disabled.value.code == "agent.disabled"


def test_session_access_owner_full_else_held() -> None:
    assert SessionAccess.for_origin("owner") == AccessLevel.FULL
    assert SessionAccess.for_origin("agent:1") == AccessLevel.HELD
    assert SessionAccess.for_origin("scheduler") == AccessLevel.HELD


def test_api_key_hash_is_stable_and_not_plaintext() -> None:
    digest = hash_secret("zt_abc")
    assert digest == hash_secret("zt_abc")
    assert digest != "zt_abc"
    assert len(digest) == 64


# ---------------------------------------------------------------------------
# 工作台：desk / agenda / note / plan
# ---------------------------------------------------------------------------


async def test_desk_reads_empty_when_absent_and_patches_partially() -> None:
    repo = FakeAgentRepo()
    empty = await GetDesk(repo).execute(1)
    assert empty.thesis == "" and empty.watchlist == []

    await SetDesk(repo).execute(agent_id=1, thesis="看好半导体", watchlist=["600000"])
    updated = await SetDesk(repo).execute(agent_id=1, open_questions=["还能拿多久"])
    assert updated.thesis == "看好半导体"  # 没传的字段保留
    assert updated.open_questions == ["还能拿多久"]


async def test_desk_rejects_oversized_payload() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(InvalidArgument, match="thesis"):
        await SetDesk(repo).execute(agent_id=1, thesis="x" * 2001)
    with pytest.raises(InvalidArgument, match="watchlist"):
        await SetDesk(repo).execute(agent_id=1, watchlist=[f"{i}" for i in range(101)])


async def test_agenda_window_and_priority() -> None:
    repo = FakeAgentRepo()
    add = AddAgenda(repo)

    with pytest.raises(InvalidArgument, match="due_at 必须晚于"):
        await add.execute(agent_id=1, kind="plan", question="?", due_at=NOW, now=NOW)
    with pytest.raises(InvalidArgument, match="最远"):
        await add.execute(
            agent_id=1,
            kind="plan",
            question="?",
            due_at=NOW + timedelta(days=MAX_AGENDA_HORIZON_DAYS + 1),
            now=NOW,
        )
    with pytest.raises(InvalidArgument, match="priority"):
        await add.execute(agent_id=1, kind="plan", question="?", due_at=NOW + timedelta(hours=1), priority=3, now=NOW)
    with pytest.raises(InvalidArgument, match="question"):
        await add.execute(agent_id=1, kind="plan", question=" ", due_at=NOW + timedelta(hours=1), now=NOW)

    fact = await add.execute(
        agent_id=1, kind="plan", question="开盘看竞价", due_at=NOW + timedelta(hours=1), now=NOW
    )
    assert fact["kind"] == "plan"
    assert fact["status"] == "pending"


async def test_agenda_capacity_guard() -> None:
    from app.agent.domain.models import MAX_PENDING_AGENDA

    repo = FakeAgentRepo()
    add = AddAgenda(repo)
    for i in range(MAX_PENDING_AGENDA):
        await add.execute(
            agent_id=1,
            kind="plan",
            question=f"q{i}",
            due_at=NOW + timedelta(hours=1),
            now=NOW,
        )
    with pytest.raises(Conflict, match="议程已满"):
        await add.execute(
            agent_id=1, kind="plan", question="overflow", due_at=NOW + timedelta(hours=1), now=NOW
        )
    assert len(await ListAgenda(repo).execute(agent_id=1)) == MAX_PENDING_AGENDA


async def test_close_agenda_guards_ownership_note_and_idempotency() -> None:
    repo = FakeAgentRepo()
    fact = await AddAgenda(repo).execute(
        agent_id=1, kind="plan", question="?", due_at=NOW + timedelta(hours=1), now=NOW
    )
    agenda_id = fact["agenda_id"]

    # 别人的议程、不存在的 agenda_id 都是 NotFound（不泄露存在性）
    with pytest.raises(NotFound):
        await CloseAgenda(repo).execute(agent_id=2, agenda_id=agenda_id)
    with pytest.raises(NotFound):
        await CloseAgenda(repo).execute(agent_id=1, agenda_id=10_000)

    # 结论 note 必须是同一个 agent 的
    other_note = await WriteNote(repo).execute(
        agent_id=2, subject="s", claim="c", evidence="e", confidence=0.5, now=NOW
    )
    with pytest.raises(NotFound):
        await CloseAgenda(repo).execute(
            agent_id=1, agenda_id=agenda_id, result_note_id=other_note["note_id"]
        )
    with pytest.raises(NotFound):
        await CloseAgenda(repo).execute(
            agent_id=1, agenda_id=agenda_id, result_note_id=10_000
        )

    note = await WriteNote(repo).execute(
        agent_id=1, subject="s", claim="c", evidence="e", confidence=0.5, now=NOW
    )
    closed = await CloseAgenda(repo).execute(
        agent_id=1, agenda_id=agenda_id, result_note_id=note["note_id"]
    )
    assert closed["status"] == "done"
    assert closed["changed"] is True
    assert repo.agenda[agenda_id].status == AgendaStatus.DONE
    assert repo.agenda[agenda_id].result_note_id == note["note_id"]

    # 重复调用幂等：不再写库、不覆盖已有结论
    again = await CloseAgenda(repo).execute(agent_id=1, agenda_id=agenda_id)
    assert again["changed"] is False
    assert again["result_note_id"] == note["note_id"]

    # done 之后再切 dropped 是非法流转
    with pytest.raises(Conflict):
        await DropAgenda(repo).execute(agent_id=1, agenda_id=agenda_id)


async def test_drop_agenda_is_idempotent_and_closed_agenda_cannot_be_done() -> None:
    repo = FakeAgentRepo()
    fact = await AddAgenda(repo).execute(
        agent_id=1, kind="plan", question="?", due_at=NOW + timedelta(hours=1), now=NOW
    )
    agenda_id = fact["agenda_id"]

    assert (await DropAgenda(repo).execute(agent_id=1, agenda_id=agenda_id))["changed"] is True
    assert repo.agenda[agenda_id].status == AgendaStatus.DROPPED
    assert (await DropAgenda(repo).execute(agent_id=1, agenda_id=agenda_id))["changed"] is False

    with pytest.raises(Conflict):
        await CloseAgenda(repo).execute(agent_id=1, agenda_id=agenda_id)
    with pytest.raises(NotFound):
        await DropAgenda(repo).execute(agent_id=2, agenda_id=agenda_id)


async def test_write_note_requires_evidence_and_confidence() -> None:
    repo = FakeAgentRepo()
    writer = WriteNote(repo)

    with pytest.raises(InvalidArgument, match="subject"):
        await writer.execute(agent_id=1, subject=" ", claim="c", evidence="e", confidence=0.5, now=NOW)
    with pytest.raises(InvalidArgument, match="claim"):
        await writer.execute(agent_id=1, subject="s", claim=" ", evidence="e", confidence=0.5, now=NOW)
    with pytest.raises(InvalidArgument, match="evidence"):
        await writer.execute(agent_id=1, subject="s", claim="c", evidence=" ", confidence=0.5, now=NOW)
    with pytest.raises(InvalidArgument, match="confidence"):
        await writer.execute(agent_id=1, subject="s", claim="c", evidence="e", confidence=1.5, now=NOW)
    with pytest.raises(InvalidArgument, match="2000"):
        await writer.execute(
            agent_id=1, subject="s", claim="c" * 2001, evidence="e", confidence=0.5, now=NOW
        )

    fact = await writer.execute(
        agent_id=1, subject="600000", claim="二板加速", evidence="龙虎榜买一", confidence=0.7, now=NOW
    )
    assert fact["confidence"] == 0.7
    assert len(await ListNotes(repo).execute(agent_id=1)) == 1


async def _make_plan(repo: FakeAgentRepo, plan_id: str = "p1") -> None:
    await CreatePlan(repo).execute(
        agent_id=1,
        plan_id=plan_id,
        thesis="AI 主线",
        triggers={"price": 12.0},
        sizing={"pct": 0.2},
        stop={"price": 10.5},
        invalidations=["跌破 10 日线"],
        now=NOW,
    )


async def test_create_plan_requires_all_five_parts() -> None:
    repo = FakeAgentRepo()
    base = {
        "agent_id": 1,
        "plan_id": "p1",
        "thesis": "t",
        "triggers": {"a": 1},
        "sizing": {"b": 1},
        "stop": {"c": 1},
        "invalidations": ["d"],
        "now": NOW,
    }
    for missing in ("thesis", "triggers", "sizing", "stop", "invalidations"):
        kwargs = {**base, missing: "" if missing == "thesis" else None}
        kwargs[missing] = "" if missing == "thesis" else {} if missing != "invalidations" else []
        with pytest.raises(InvalidArgument):
            await CreatePlan(repo).execute(**kwargs)  # type: ignore[arg-type]

    await _make_plan(repo)
    assert (await repo.get_plan("p1")).status == PlanStatus.DRAFT


async def test_create_plan_rejects_duplicate_id_and_defaults_expiry() -> None:
    repo = FakeAgentRepo()
    await _make_plan(repo)
    with pytest.raises(Conflict, match="plan_id"):
        await _make_plan(repo)
    plan = await repo.get_plan("p1")
    assert plan.expiry == NOW + timedelta(days=5)


async def test_update_plan_state_machine_rejects_skips() -> None:
    repo = FakeAgentRepo()
    await _make_plan(repo)

    with pytest.raises(Conflict, match="不能从 draft 跳到"):
        await UpdatePlan(repo).execute(agent_id=1, plan_id="p1", status="executed")
    with pytest.raises(NotFound):
        await UpdatePlan(repo).execute(agent_id=2, plan_id="p1", status="active")

    step = await UpdatePlan(repo).execute(agent_id=1, plan_id="p1", status="active")
    assert step["status"] == "active"
    await UpdatePlan(repo).execute(agent_id=1, plan_id="p1", status="triggered")
    done = await UpdatePlan(repo).execute(agent_id=1, plan_id="p1", status="executed")
    assert done["status"] == "executed"

    # 终态不可再跳
    with pytest.raises(Conflict):
        await UpdatePlan(repo).execute(agent_id=1, plan_id="p1", status="active")


async def test_update_plan_patches_fields_without_status_change() -> None:
    repo = FakeAgentRepo()
    await _make_plan(repo)
    fact = await UpdatePlan(repo).execute(
        agent_id=1, plan_id="p1", stop={"price": 9.8}, invalidations=["跌破 20 日线"]
    )
    assert fact["updated_fields"] == ["invalidations", "stop"]
    plan = await repo.get_plan("p1")
    assert plan.stop == {"price": 9.8}
    assert plan.status == PlanStatus.DRAFT


async def test_list_plans_filters_by_status() -> None:
    repo = FakeAgentRepo()
    await _make_plan(repo, "p1")
    await _make_plan(repo, "p2")
    await UpdatePlan(repo).execute(agent_id=1, plan_id="p2", status="active")

    drafts = await ListPlans(repo).execute(agent_id=1, status="draft")
    assert [p["plan_id"] for p in drafts] == ["p1"]


async def test_expire_plans_marks_stale_plans() -> None:
    repo = FakeAgentRepo()
    await _make_plan(repo)
    assert await ExpirePlans(repo).execute(now=NOW) == 0
    assert await ExpirePlans(repo).execute(now=NOW + timedelta(days=6)) == 1
    assert (await repo.get_plan("p1")).status == PlanStatus.EXPIRED


# ---------------------------------------------------------------------------
# 唤醒排程
# ---------------------------------------------------------------------------


async def test_schedule_wake_creates_agenda() -> None:
    repo = FakeAgentRepo()
    fact = await ScheduleWake(repo).execute(
        agent_id=1, due_at=NOW + timedelta(hours=2), reason="复盘", now=NOW
    )
    assert fact["scheduled"] is True
    assert fact["kind"] == "plan"
    assert len(repo.agenda) == 1


async def test_self_trigger_quota_per_day() -> None:
    store = FakeEventStore()
    trigger = CreateSelfTrigger(store)
    payload = {"subject_type": "stock", "subject_id": "600000", "payload": {}}

    for i in range(MAX_SELF_TRIGGERS_PER_DAY):
        fact = await trigger.execute(agent_id=1, reason=f"r{i}", now=NOW, **payload)
        assert fact["remaining_today"] == MAX_SELF_TRIGGERS_PER_DAY - i - 1

    with pytest.raises(RateLimited, match="每天限 3 条"):
        await trigger.execute(agent_id=1, reason="over", now=NOW, **payload)
    # 换一天额度重置
    assert (
        await trigger.execute(agent_id=1, reason="next", now=NOW + timedelta(days=1), **payload)
    )["event_id"]


async def test_agenda_dispatcher_publishes_due_events() -> None:
    repo, store = FakeAgentRepo(), FakeEventStore()
    await AddAgenda(repo).execute(
        agent_id=1, kind="plan", question="开盘看竞价", due_at=NOW, now=NOW - timedelta(hours=1)
    )
    before = len(store.events)
    assert await AgendaDispatcher(repo, store).execute(now=NOW) == 1
    assert len(store.events) == before + 1
    published = store.events[-1]
    assert published.type == "agent.agenda_due"
    assert published.dedupe_key.startswith("agenda_due:")
    assert next(iter(repo.agenda.values())).status == AgendaStatus.DUE

    # 幂等：同一议程不会二次派发
    assert await AgendaDispatcher(repo, store).execute(now=NOW) == 0


def test_receipt_shape_is_stable() -> None:
    """发布回执字段是 agent 侧契约，不能悄悄改名。"""
    assert set(PublishReceipt.__dataclass_fields__) == {
        "event",
        "created",
        "woken_agents",
        "skipped_agents",
        # item 132：跳过原因（agent_id → 原因码），与 skipped_agents 一一对应
        "skipped_reasons",
        "batched_agents",
    }
