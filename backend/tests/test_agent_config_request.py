"""D4 申请-批准用例单测：申请落事件、批准生效、拒绝不改、幂等/排队策略（不连库）。

覆盖 `app/identity/application/config_requests.py` 的四个用例，以及它们依赖的
`UpdateAgentProfile`（批准时复用，同事务改角色）。数据库层的部分唯一索引由迁移守，
这里用假仓储把状态机与错误码钉住。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.identity.application.config_requests import (
    ApproveAgentConfigRequest,
    CreateAgentConfigRequest,
    ListAgentConfigRequests,
    RejectAgentConfigRequest,
)
from app.identity.domain.config_requests import (
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AgentConfigRequest,
)
from app.identity.domain.models import (
    Agent,
    AgentStatus,
    AutoLevel,
    Mandate,
)
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound

OWNER = UUID(int=7)
OTHER_OWNER = UUID(int=8)
AGENT_ID = UUID(int=1)

AGENT = Agent(
    id=AGENT_ID,
    principal_id=UUID(int=11),
    name="研究猿",
    role="research",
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
    owner_user_id=OWNER,
)


class FakeCatalog:
    def __init__(self, roles: set[str] | None = None) -> None:
        self.roles = set(roles if roles is not None else {"research", "trading", "aggressive"})

    async def role_mandate(self, name: str) -> dict[str, Any] | None:
        return {"name": name} if name in self.roles else None

    async def playbook_exists(self, playbook_id: int) -> bool:
        return True

    async def playbook_keys(self, ids: list[int]) -> dict[int, str]:
        return {}


class FakeIdentityRepo:
    def __init__(self, agent: Agent = AGENT) -> None:
        self.agent = agent
        self.events: list[Any] = []
        self.commits = 0

    async def get_agent(self, agent_id: UUID) -> Agent | None:
        return self.agent if agent_id == self.agent.id else None

    async def get_agent_by_owner(
        self, owner_user_id: UUID, agent_id: UUID, *, include_deleted: bool = False
    ) -> Agent | None:
        if agent_id != self.agent.id:
            return None
        if not include_deleted and self.agent.deleted_at is not None:
            return None
        return self.agent

    async def update_agent_profile(self, agent_id: UUID, **fields: Any) -> Agent:
        updates = {k: v for k, v in fields.items() if v is not None}
        self.agent = replace(self.agent, **updates)
        return self.agent

    async def replace_additional_playbooks(self, agent_id: UUID, ids: list[int]) -> None:
        self.agent = replace(self.agent, additional_playbook_ids=tuple(ids))

    async def emit(self, event: Any) -> bool:
        self.events.append(event)
        return True

    async def commit(self) -> None:
        self.commits += 1


class FakeRequestRepo:
    def __init__(self) -> None:
        self.rows: list[AgentConfigRequest] = []
        self._next_id = 1

    async def create(self, **fields: Any) -> AgentConfigRequest:
        row = AgentConfigRequest(id=self._next_id, status=STATUS_PENDING, **fields)
        self._next_id += 1
        self.rows.append(row)
        return row

    async def pending(self, agent_id: UUID, kind: str) -> AgentConfigRequest | None:
        return next(
            (
                row
                for row in self.rows
                if row.agent_id == agent_id and row.kind == kind and row.is_pending
            ),
            None,
        )

    async def lock(self, request_id: int) -> AgentConfigRequest | None:
        return next((row for row in self.rows if row.id == request_id), None)

    async def list_for_owner(
        self,
        owner_user_id: UUID,
        *,
        status: str | None = None,
        agent_id: UUID | None = None,
        limit: int = 50,
    ) -> list[AgentConfigRequest]:
        rows = [
            row
            for row in self.rows
            if row.owner_user_id == owner_user_id
            and (status is None or row.status == status)
            and (agent_id is None or row.agent_id == agent_id)
        ]
        return rows[::-1][:limit]

    async def list_for_agent(self, agent_id: UUID, *, limit: int = 20) -> list[AgentConfigRequest]:
        return [row for row in self.rows if row.agent_id == agent_id][::-1][:limit]

    async def mark(
        self,
        request_id: int,
        *,
        status: str,
        decided_by: str,
        decided_at: datetime,
        note: str | None = None,
        event_id: int | None = None,
    ) -> None:
        index = next(i for i, row in enumerate(self.rows) if row.id == request_id)
        self.rows[index] = replace(
            self.rows[index],
            status=status,
            decided_by=decided_by,
            decided_at=decided_at,
            decision_note=note,
            event_id=event_id,
        )


def _use_case(
    repo: FakeIdentityRepo | None = None,
    requests: FakeRequestRepo | None = None,
    roles: set[str] | None = None,
) -> tuple[CreateAgentConfigRequest, FakeIdentityRepo, FakeRequestRepo]:
    repo = repo or FakeIdentityRepo()
    requests = requests or FakeRequestRepo()
    return (
        CreateAgentConfigRequest(repo, requests, FakeCatalog(roles)),  # type: ignore[arg-type]
        repo,
        requests,
    )


async def test_create_lands_row_and_event() -> None:
    use_case, repo, requests = _use_case()
    request, created = await use_case.execute(
        agent_id=AGENT_ID, kind="role", target="trading", reason="研究角色需要开仓"
    )
    assert created is True
    assert request.status == STATUS_PENDING
    assert request.current == "research"
    assert request.requested == "trading"
    # 授权没动：申请只是申请
    assert repo.agent.role == "research"
    assert len(requests.rows) == 1
    [event] = repo.events
    assert event.type == "agent.config_requested"
    assert event.subject_type == "agent"
    assert event.subject_id == str(AGENT_ID)
    assert event.dedupe_key == f"agent-config-request:{request.id}"
    assert event.origin == f"agent:{AGENT_ID}"
    assert event.payload["current"] == "research"
    assert event.payload["requested"] == "trading"
    assert event.payload["reason"] == "研究角色需要开仓"
    assert repo.commits == 1


async def test_same_target_is_idempotent() -> None:
    """同一目标重复申请返回原单（不新建、不再发事件）。"""
    use_case, repo, requests = _use_case()
    first, _ = await use_case.execute(
        agent_id=AGENT_ID, kind="role", target="trading", reason="想开仓做交易"
    )
    again, created = await use_case.execute(
        agent_id=AGENT_ID, kind="role", target="trading", reason="还是想开仓"
    )
    assert created is False
    assert again.id == first.id
    assert len(requests.rows) == 1
    assert len(repo.events) == 1


async def test_different_target_while_pending_conflicts() -> None:
    """已有一条待批时换一个目标 → 409（不排队，避免 owner 按错误顺序批两件事）。"""
    use_case, _, _ = _use_case()
    await use_case.execute(agent_id=AGENT_ID, kind="role", target="trading", reason="想开仓做交易")
    with pytest.raises(Conflict) as exc:
        await use_case.execute(
            agent_id=AGENT_ID, kind="role", target="aggressive", reason="又想换回去"
        )
    assert exc.value.code == "agent.config_request.pending"
    assert exc.value.detail["pending_target"] == "trading"


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"kind": "playbook", "target": "x", "reason": "换打法"}, "agent.config_request.kind_unsupported"),
        ({"kind": "role", "target": "", "reason": "换角色"}, "agent.config_request.target_required"),
        ({"kind": "role", "target": "trading", "reason": " "}, "agent.config_request.reason_required"),
        ({"kind": "role", "target": "research", "reason": "换一下角色"}, "agent.config_request.same_role"),
        ({"kind": "role", "target": "不存在", "reason": "换角色试试"}, "agent.config_request.role_not_found"),
    ],
)
async def test_create_validation(kwargs: dict[str, Any], code: str) -> None:
    use_case, _, _ = _use_case()
    with pytest.raises(InvalidArgument) as exc:
        await use_case.execute(agent_id=AGENT_ID, **kwargs)
    assert exc.value.code == code


async def test_agent_without_owner_cannot_request() -> None:
    agent = replace(AGENT, owner_user_id=None)
    use_case, _, _ = _use_case(repo=FakeIdentityRepo(agent))
    with pytest.raises(Forbidden) as exc:
        await use_case.execute(
            agent_id=AGENT_ID, kind="role", target="trading", reason="想开仓做交易"
        )
    assert exc.value.code == "agent.config_request.no_owner"


async def test_agent_missing_is_404() -> None:
    use_case, _, _ = _use_case()
    with pytest.raises(NotFound):
        await use_case.execute(
            agent_id=uuid4(), kind="role", target="trading", reason="想开仓做交易"
        )


async def _pending(
    target: str = "trading",
) -> tuple[FakeIdentityRepo, FakeRequestRepo, AgentConfigRequest]:
    use_case, repo, requests = _use_case()
    request, _ = await use_case.execute(
        agent_id=AGENT_ID, kind="role", target=target, reason="研究角色需要开仓"
    )
    return repo, requests, request


async def test_approve_applies_role_and_marks_request() -> None:
    repo, requests, request = await _pending()
    commits_before = repo.commits
    result = await ApproveAgentConfigRequest(  # type: ignore[arg-type]
        repo, requests, FakeCatalog()
    ).execute(request.id, owner_user_id=OWNER, actor="user:owner")

    # 角色真的改了（下单闸门下次读取就按新角色判）
    assert repo.agent.role == "trading"
    assert result["agent"]["role"] == "trading"
    row = next(item for item in requests.rows if item.id == request.id)
    assert row.status == STATUS_APPROVED
    assert row.decided_by == "user:owner"
    # 改动本身仍走 agent.config_changed（owner 侧的既有信号），不是新事件
    assert any(event.type == "agent.config_changed" for event in repo.events)
    # 一次提交：改角色 + 标申请 + 审计同事务（`commit=False` 交给审批用例统一提交）
    assert repo.commits == commits_before + 1


async def test_approve_rejects_vanished_role() -> None:
    """24h 内角色被删：批进不存在的角色会把闸门锁死，宁可拒批。"""
    repo, requests, request = await _pending()
    with pytest.raises(Conflict) as exc:
        await ApproveAgentConfigRequest(  # type: ignore[arg-type]
            repo, requests, FakeCatalog(roles={"research"})
        ).execute(request.id, owner_user_id=OWNER, actor="user:owner")
    assert exc.value.code == "agent.config_request.role_not_found"
    assert repo.agent.role == "research"


async def test_approve_twice_conflicts() -> None:
    repo, requests, request = await _pending()
    use_case = ApproveAgentConfigRequest(repo, requests, FakeCatalog())  # type: ignore[arg-type]
    await use_case.execute(request.id, owner_user_id=OWNER, actor="user:owner")
    with pytest.raises(Conflict) as exc:
        await use_case.execute(request.id, owner_user_id=OWNER, actor="user:owner")
    assert exc.value.code == "agent.config_request.not_pending"


async def test_approve_other_owner_is_404() -> None:
    """agent 过户后，旧 owner 的待批不给新 owner 批；别人的申请按不存在处理。"""
    repo, requests, request = await _pending()
    with pytest.raises(NotFound) as exc:
        await ApproveAgentConfigRequest(  # type: ignore[arg-type]
            repo, requests, FakeCatalog()
        ).execute(request.id, owner_user_id=OTHER_OWNER, actor="user:other")
    assert exc.value.code == "agent.config_request.not_found"
    assert repo.agent.role == "research"


async def test_approve_soft_deleted_agent_is_404() -> None:
    """A5：已软删 agent 的 pending 申请不得被批准（写入口按不存在处理）。"""
    repo, requests, request = await _pending()
    repo.agent = replace(repo.agent, deleted_at=datetime.now())
    with pytest.raises(NotFound) as exc:
        await ApproveAgentConfigRequest(  # type: ignore[arg-type]
            repo, requests, FakeCatalog()
        ).execute(request.id, owner_user_id=OWNER, actor="user:owner")
    assert exc.value.code == "agent.not_owned"
    assert repo.agent.role == "research"
    row = next(item for item in requests.rows if item.id == request.id)
    assert row.status == STATUS_PENDING


async def test_reject_keeps_role_and_requires_note() -> None:
    repo, requests, request = await _pending()
    use_case = RejectAgentConfigRequest(repo, requests)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgument) as exc:
        await use_case.execute(
            request.id, owner_user_id=OWNER, actor="user:owner", note="  "
        )
    assert exc.value.code == "agent.config_request.note_required"

    result = await use_case.execute(
        request.id, owner_user_id=OWNER, actor="user:owner", note="先按研究角色跑两周"
    )
    assert repo.agent.role == "research"
    row = next(item for item in requests.rows if item.id == request.id)
    assert row.status == STATUS_REJECTED
    assert row.decision_note == "先按研究角色跑两周"
    assert result["request"]["status"] == STATUS_REJECTED


async def test_reject_then_request_again_is_allowed() -> None:
    """拒绝后部分唯一索引放行：可以再提（这次没有 pending 了）。"""
    repo, requests, request = await _pending()
    await RejectAgentConfigRequest(repo, requests).execute(  # type: ignore[arg-type]
        request.id, owner_user_id=OWNER, actor="user:owner", note="先不改"
    )
    again, created = await CreateAgentConfigRequest(  # type: ignore[arg-type]
        repo, requests, FakeCatalog()
    ).execute(agent_id=AGENT_ID, kind="role", target="trading", reason="业务需要")
    assert created is True
    assert again.id != request.id


async def test_owner_listing_filters_by_owner_and_status() -> None:
    _, requests, _ = await _pending()
    use_case = ListAgentConfigRequests(requests)  # type: ignore[arg-type]
    mine = await use_case.for_owner(OWNER)
    assert mine.fact["count"] == 1
    assert (await use_case.for_owner(OWNER, status="approved")).fact["count"] == 0
    assert (await use_case.for_owner(OTHER_OWNER)).fact["count"] == 0
    own = await use_case.for_agent(AGENT_ID)
    assert own.fact["requests"][0]["requested"] == "trading"
    assert status_ok(own.fact["requests"][0]["status"])


def status_ok(value: str) -> bool:
    return value == STATUS_PENDING


async def test_approve_can_defer_commit_to_route() -> None:
    """`commit=False`：路由要接着落审计，改角色与审计必须同一个提交。"""
    repo, requests, request = await _pending()
    commits_before = repo.commits
    await ApproveAgentConfigRequest(  # type: ignore[arg-type]
        repo, requests, FakeCatalog()
    ).execute(request.id, owner_user_id=OWNER, actor="user:owner", commit=False)
    assert repo.commits == commits_before
    assert repo.agent.role == "trading"


async def test_agent_name_snapshot_in_payload() -> None:
    """事件里带 agent_name：owner 收到通知不用再查一次库。"""
    use_case, repo, _ = _use_case()
    await use_case.execute(agent_id=AGENT_ID, kind="role", target="trading", reason="想开仓做交易")
    [event] = repo.events
    assert event.payload["agent_name"] == "研究猿"
    assert event.payload["requested_at"] == event.as_of.isoformat()
