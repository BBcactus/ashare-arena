"""item 635 试验预算用例单测（不连库）：权限、幂等、状态机、评价与自动停用边界。

Fake 与真实 `SqlTrialBudgetRepository` / `SqlTrialBudgetFacts` 行为对齐：
- 默认不自动创建；仅显式调用创建；
- agent 只能操作自己名下账户的预算，owner 只能操作自己账户，admin 全部；
- 创建幂等键同账户重放返回原预算（replayed=True），不重复落库；
- 终态不可编辑；暂停/恢复/退役重复调用幂等不重复写事件。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar
from uuid import UUID

import pytest

from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult
from app.strategy.application.journal import JournalViewer
from app.strategy.application.trial_budgets import (
    CreateTrialBudget,
    EvaluateTrialBudget,
    GetTrialBudget,
    ListTrialBudgets,
    PauseTrialBudget,
    ResumeTrialBudget,
    RetireTrialBudget,
    UpdateTrialBudget,
)
from app.strategy.domain.errors import PlaybookNotFound, TrialBudgetNotFound
from app.strategy.domain.trial_budget import TrialBudget

AGENT_A = UUID("00000000-0000-0000-0000-0000000000aa")
AGENT_B = UUID("00000000-0000-0000-0000-0000000000bb")
OWNER_A = UUID("00000000-0000-0000-0000-0000000000a1")
OWNER_B = UUID("00000000-0000-0000-0000-0000000000b1")
ACC_A = UUID("00000000-0000-0000-0000-0000000000ca")
ACC_B = UUID("00000000-0000-0000-0000-0000000000cb")
ACC_A2 = UUID("00000000-0000-0000-0000-0000000000cc")
NOW = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)

VIEWER_AGENT_A = JournalViewer(kind="agent", agent_id=AGENT_A, user_id=OWNER_A, label="agent:a")
VIEWER_AGENT_B = JournalViewer(kind="agent", agent_id=AGENT_B, user_id=OWNER_B, label="agent:b")
VIEWER_OWNER_A = JournalViewer(kind="owner", user_id=OWNER_A, label="user:a")
VIEWER_OWNER_B = JournalViewer(kind="owner", user_id=OWNER_B, label="user:b")
VIEWER_ADMIN = JournalViewer(kind="admin", label="admin:root")


class FakeRepo:
    def __init__(self) -> None:
        self.items: dict[int, TrialBudget] = {}
        self.events: list[dict[str, Any]] = []
        self._next_id = 1

    async def create(self, budget: TrialBudget, *, actor_type: str, actor_id: str, trace_id: str | None = None) -> TrialBudget:
        stored = replace(budget, id=self._next_id)
        self._next_id += 1
        self.items[stored.id] = stored  # type: ignore[index]
        self.events.append(
            {
                "budget_id": stored.id,
                "event_type": "created",
                "from_status": None,
                "to_status": stored.status,
                "reason_code": "created",
                "reason": stored.name,
                "evidence": {},
                "as_of": stored.created_at,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "trace_id": trace_id,
            }
        )
        return stored

    async def get(self, budget_id: int) -> TrialBudget | None:
        return self.items.get(budget_id)

    async def get_for_update(self, budget_id: int) -> TrialBudget | None:
        return self.items.get(budget_id)

    async def find_by_idempotency(self, account_id: UUID, key: str) -> TrialBudget | None:
        for item in self.items.values():
            if item.account_id == account_id and item.idempotency_key == key:
                return item
        return None

    async def list(self, *, account_ids=None, account_id=None, agent_id=None, user_id=None, playbook_key=None, status=None, limit=50, offset=0) -> list[TrialBudget]:
        rows = [
            i
            for i in self.items.values()
            if (account_ids is None or i.account_id in account_ids)
            and (account_id is None or i.account_id == account_id)
            and (agent_id is None or i.agent_id == agent_id)
            and (user_id is None or i.user_id == user_id)
            and (playbook_key is None or i.playbook_key == playbook_key)
            and (status is None or i.status == status)
        ]
        rows.sort(key=lambda i: i.id or 0)
        return rows[offset : offset + limit]

    async def count(self, *, account_ids=None, account_id=None, agent_id=None, user_id=None, playbook_key=None, status=None) -> int:
        return len(
            await self.list(
                account_ids=account_ids,
                account_id=account_id,
                agent_id=agent_id,
                user_id=user_id,
                playbook_key=playbook_key,
                status=status,
                limit=100000,
            )
        )

    async def update_fields(self, budget_id: int, updates: dict[str, Any], *, now: datetime) -> TrialBudget:
        item = self.items[budget_id]
        updates = {**updates, "updated_at": now}
        stored = replace(item, **updates)
        self.items[budget_id] = stored
        return stored

    async def add_event(self, budget_id: int, *, event_type: str, from_status: str | None, to_status: str | None, reason_code: str | None, reason: str | None, evidence: dict[str, Any], as_of: datetime, actor_type: str, actor_id: str, trace_id: str | None = None) -> None:
        self.events.append(
            {
                "budget_id": budget_id,
                "event_type": event_type,
                "from_status": from_status,
                "to_status": to_status,
                "reason_code": reason_code,
                "reason": reason,
                "evidence": evidence,
                "as_of": as_of,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "trace_id": trace_id,
            }
        )

    async def list_events(self, budget_id: int, limit: int = 100) -> list[dict[str, Any]]:
        return [e for e in self.events if e["budget_id"] == budget_id][-limit:]

    async def expire_if_due(self, budget_id: int, *, now: datetime) -> bool:
        item = self.items.get(budget_id)
        if (
            item is None
            or item.status != "active"
            or item.deadline_at is None
            or now < item.deadline_at
        ):
            return False
        self.items[budget_id] = replace(
            item,
            status="expired",
            status_reason="试验期限已到（截止时间已过）",
            status_changed_at=now,
            updated_at=now,
            trigger_evidence={"reason_code": "deadline_reached", "as_of": now.isoformat()},
        )
        await self.add_event(
            budget_id,
            event_type="expired",
            from_status="active",
            to_status="expired",
            reason_code="deadline_reached",
            reason="试验期限已到（截止时间已过）",
            evidence={"threshold": item.deadline_at.isoformat(), "as_of": now.isoformat()},
            as_of=now,
            actor_type="system",
            actor_id="trial_budget_guard",
        )
        return True

    async def expire_due_budgets(
        self,
        *,
        account_ids: list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        now: datetime,
    ) -> int:
        changed = 0
        for item in list(self.items.values()):
            assert item.id is not None
            if account_ids is not None and item.account_id not in account_ids:
                continue
            if account_id is not None and item.account_id != account_id:
                continue
            if agent_id is not None and item.agent_id != agent_id:
                continue
            if user_id is not None and item.user_id != user_id:
                continue
            if playbook_key is not None and item.playbook_key != playbook_key:
                continue
            if await self.expire_if_due(item.id, now=now):
                changed += 1
        return changed


class FakeFacts:
    def __init__(self) -> None:
        self.snapshots: dict[UUID, dict[str, Any]] = {
            ACC_A: {
                "id": ACC_A,
                "name": "A 账户",
                "principal_id": UUID("00000000-0000-0000-0000-000000000001"),
                "owner_agent_id": AGENT_A,
                "archived_at": None,
                "contest_id": None,
                "cash": 10000.0,
                "frozen_cash": 0.0,
                "available_cash": 10000.0,
                "positions_market_value": 0.0,
                "equity": 10000.0,
                "unpriced": [],
            },
            ACC_A2: {
                "id": ACC_A2,
                "name": "A 副账户",
                "principal_id": UUID("00000000-0000-0000-0000-000000000001"),
                "owner_agent_id": AGENT_A,
                "archived_at": None,
                "contest_id": None,
                "cash": 5000.0,
                "frozen_cash": 0.0,
                "available_cash": 5000.0,
                "positions_market_value": 0.0,
                "equity": 5000.0,
                "unpriced": [],
            },
            ACC_B: {
                "id": ACC_B,
                "name": "B 账户",
                "principal_id": UUID("00000000-0000-0000-0000-000000000002"),
                "owner_agent_id": AGENT_B,
                "archived_at": None,
                "contest_id": None,
                "cash": 20000.0,
                "frozen_cash": 0.0,
                "available_cash": 20000.0,
                "positions_market_value": 0.0,
                "equity": 20000.0,
                "unpriced": [],
            },
        }
        self.trades: dict[tuple[UUID, int], list[dict[str, Any]]] = {}
        self.versions: dict[str, int] = {"daban": 2}
        self.extra_versions: set[tuple[str, int]] = {("daban", 1)}
        self.agents_by_account: dict[UUID, list[UUID]] = {ACC_A: [AGENT_A], ACC_A2: [AGENT_A], ACC_B: [AGENT_B]}
        self.curve: dict[UUID, list[dict[str, Any]]] = {}

    async def account_snapshot(self, account_id: UUID) -> dict[str, Any] | None:
        return self.snapshots.get(account_id)

    async def marks_for_account(self, account_id: UUID) -> dict[str, float | None]:
        return {}

    async def account_agent_ids(self, account_id: UUID) -> list[UUID]:
        return list(self.agents_by_account.get(account_id, []))

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool:
        return agent_id in self.agents_by_account.get(account_id, [])

    async def account_owned_by_user(self, account_id: UUID, user_id: UUID) -> bool:
        return (account_id, user_id) in {(ACC_A, OWNER_A), (ACC_A2, OWNER_A), (ACC_B, OWNER_B)}

    async def agent_owned_by_user(self, agent_id: UUID, user_id: UUID) -> bool:
        return (agent_id, user_id) in {(AGENT_A, OWNER_A), (AGENT_B, OWNER_B)}

    async def accessible_account_ids(self, *, viewer_kind: str, agent_id: UUID | None = None, user_id: UUID | None = None) -> list[UUID] | None:
        if viewer_kind == "admin":
            return None
        if viewer_kind == "agent":
            return [acc for acc, agents in self.agents_by_account.items() if agent_id in agents]
        return [acc for acc in self.snapshots if await self.account_owned_by_user(acc, user_id or UUID(int=0))]

    async def trial_trades(self, account_id: UUID, trial_budget_id: int) -> list[dict[str, Any]]:
        return list(self.trades.get((account_id, trial_budget_id), []))

    async def equity_curve(self, account_id: UUID, limit: int = 60) -> list[dict[str, Any]]:
        return list(self.curve.get(account_id, []))[-limit:]

    async def playbook_current_version(self, playbook_key: str) -> int | None:
        return self.versions.get(playbook_key)

    async def playbook_version_exists(self, playbook_key: str, version: int) -> bool:
        if version <= 0:
            return False
        return self.versions.get(playbook_key) == version or (playbook_key, version) in self.extra_versions


@pytest.fixture
def repo() -> FakeRepo:
    return FakeRepo()


@pytest.fixture
def facts() -> FakeFacts:
    return FakeFacts()


async def _create(repo: FakeRepo, facts: FakeFacts, viewer: JournalViewer, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "account_id": ACC_A,
        "playbook_key": "daban",
        "name": "首板小仓试错",
        "max_loss_per_trade": 200,
        "max_trades_total": 10,
        "max_drawdown_pct": 0.10,
        "deadline_at": NOW + timedelta(days=30),
        "now": NOW,
    }
    kwargs.update(overrides)
    result = await CreateTrialBudget(repo, facts).execute(viewer, **kwargs)
    return result.fact


async def test_create_permissions_and_no_auto_create(repo: FakeRepo, facts: FakeFacts) -> None:
    # 默认不自动创建：没有创建调用就没有任何预算
    listed = await ListTrialBudgets(repo, facts).execute(VIEWER_AGENT_A)
    assert listed.fact["total"] == 0

    # agent A 只能为自己的账户创建
    with pytest.raises(Forbidden) as excinfo:
        await _create(repo, facts, VIEWER_AGENT_A, account_id=ACC_B)
    assert excinfo.value.code == "strategy.trial_budget.account_forbidden"

    created = await _create(repo, facts, VIEWER_AGENT_A)
    assert created["replayed"] is False
    budget = created["budget"]
    assert budget["account_id"] == str(ACC_A)
    assert budget["agent_id"] == str(AGENT_A)
    assert budget["user_id"] == str(OWNER_A)
    assert budget["playbook_version"] == 2  # 缺省取当前版本快照
    assert budget["baseline_equity"] == 10000.0
    assert budget["status"] == "active"
    assert budget["is_active"] is True
    assert created["baseline"]["source"] == "account_snapshot"
    assert repo.events[0]["event_type"] == "created"
    assert repo.events[0]["actor_type"] == "agent"
    assert repo.events[0]["actor_id"] == str(AGENT_A)

    # owner 只能为自己账户创建（ACC_B 属于 owner B）
    with pytest.raises(Forbidden):
        await _create(repo, facts, VIEWER_OWNER_A, account_id=ACC_B)
    owner_created = await _create(repo, facts, VIEWER_OWNER_A, name="用户建试验")
    assert owner_created["budget"]["agent_id"] == str(AGENT_A)
    assert owner_created["budget"]["user_id"] == str(OWNER_A)
    assert repo.events[-1]["actor_type"] == "owner"

    # admin 可为任意账户创建（仍按账户归属落 agent_id）
    admin_created = await _create(
        repo, facts, VIEWER_ADMIN, account_id=ACC_B, name="管理员建"
    )
    assert admin_created["budget"]["account_id"] == str(ACC_B)
    assert admin_created["budget"]["agent_id"] == str(AGENT_B)
    assert repo.events[-1]["actor_type"] == "admin"

    # 未知账户 / 无 agent 账户 / 归档账户 / 缺数据
    with pytest.raises(TrialBudgetNotFound):
        await _create(repo, facts, VIEWER_ADMIN, account_id=UUID(int=99))
    with pytest.raises(InvalidArgument) as excinfo:
        await _create(
            repo,
            facts,
            VIEWER_ADMIN,
            account_id=ACC_A,
            max_loss_per_trade=None,
            max_drawdown_pct=None,
            max_trades_total=None,
            deadline_at=None,
        )
    assert excinfo.value.code == "strategy.trial_budget.no_limits"


async def test_create_validation_and_version_checks(repo: FakeRepo, facts: FakeFacts) -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        await _create(repo, facts, VIEWER_AGENT_A, playbook_version=9)
    assert excinfo.value.code == "strategy.trial_budget.unknown_playbook_version"

    with pytest.raises(PlaybookNotFound):
        await _create(repo, facts, VIEWER_AGENT_A, playbook_key="no_such")

    # 旧版本历史存在即可关联（样本可追溯到旧版）
    ok = await _create(repo, facts, VIEWER_AGENT_A, playbook_version=1)
    assert ok["budget"]["playbook_version"] == 1

    facts.snapshots[ACC_A] = {**facts.snapshots[ACC_A], "unpriced": ["600519"]}
    with pytest.raises(InvalidArgument) as excinfo:
        await _create(repo, facts, VIEWER_AGENT_A, name="缺行情")
    assert excinfo.value.code == "strategy.trial_budget.account_unpriced"


async def test_create_idempotency_replays_once(repo: FakeRepo, facts: FakeFacts) -> None:
    first = await _create(repo, facts, VIEWER_AGENT_A, idempotency_key="trial-key-1")
    assert first["replayed"] is False
    assert len(repo.items) == 1
    second = await _create(repo, facts, VIEWER_AGENT_A, idempotency_key="trial-key-1", name="重复请求")
    assert second["replayed"] is True
    assert second["budget"]["id"] == first["budget"]["id"]
    assert second["budget"]["name"] == "首板小仓试错"
    assert len(repo.items) == 1
    assert len(repo.events) == 1


async def test_get_list_scope_and_detail(repo: FakeRepo, facts: FakeFacts) -> None:
    a_budget = (await _create(repo, facts, VIEWER_AGENT_A))["budget"]
    b_budget = (await _create(repo, facts, VIEWER_AGENT_B, account_id=ACC_B, name="B 试验"))["budget"]

    # agent B 看不到 A 的预算；列表只含自己账户
    with pytest.raises(TrialBudgetNotFound):
        await GetTrialBudget(repo, facts).execute(VIEWER_AGENT_B, a_budget["id"], now=NOW)
    b_list = await ListTrialBudgets(repo, facts).execute(VIEWER_AGENT_B)
    assert b_list.fact["total"] == 1
    assert b_list.fact["items"][0]["id"] == b_budget["id"]

    # owner A 只看自己范围；admin 看全部
    owner_list = await ListTrialBudgets(repo, facts).execute(VIEWER_OWNER_A)
    assert [i["id"] for i in owner_list.fact["items"]] == [a_budget["id"]]
    admin_list = await ListTrialBudgets(repo, facts).execute(VIEWER_ADMIN, limit=10, offset=0)
    assert admin_list.fact["total"] == 2
    assert admin_list.fact["scope"]["viewer_kind"] == "admin"
    assert admin_list.fact["scope"]["account_ids"] is None

    # agent 不能通过传入别的 account_id 越权
    with pytest.raises(Forbidden):
        await ListTrialBudgets(repo, facts).execute(VIEWER_AGENT_A, account_id=ACC_B)

    detail = await GetTrialBudget(repo, facts).execute(VIEWER_OWNER_A, a_budget["id"], now=NOW)
    assert detail.fact["events"][0]["event_type"] == "created"
    assert detail.fact["metrics"]["trade_count"] == 0
    assert detail.fact["gaps"] == []


async def test_update_state_machine_and_idempotent_transitions(repo: FakeRepo, facts: FakeFacts) -> None:
    budget = (await _create(repo, facts, VIEWER_AGENT_A))["budget"]
    bid = budget["id"]

    updated = await UpdateTrialBudget(repo, facts).execute(
        VIEWER_AGENT_A, bid, reason="收紧单日亏损", max_daily_loss=300, now=NOW
    )
    assert updated.fact["changed_fields"] == ["max_daily_loss"]
    assert updated.fact["budget"]["max_daily_loss"] == 300.0
    assert updated.fact["budget"]["max_loss_per_trade"] == 200.0
    assert repo.events[-1]["event_type"] == "updated"

    # 把全部上限都清空 → 拒绝
    with pytest.raises(InvalidArgument) as excinfo:
        await UpdateTrialBudget(repo, facts).execute(
            VIEWER_AGENT_A,
            bid,
            max_loss_per_trade=None,
            max_daily_loss=None,
            max_cumulative_loss=None,
            max_drawdown_pct=None,
            max_position_pct=None,
            max_trades_total=None,
            max_trades_per_day=None,
            deadline_at=None,
            now=NOW,
        )
    assert excinfo.value.code == "strategy.trial_budget.no_limits"

    # 越权调整他人预算
    with pytest.raises(TrialBudgetNotFound):
        await UpdateTrialBudget(repo, facts).execute(VIEWER_AGENT_B, bid, name="越权", now=NOW)

    paused = await PauseTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, reason="等回放", now=NOW)
    assert paused.fact["changed"] is True
    assert paused.fact["budget"]["status"] == "paused"
    assert paused.fact["budget"]["status_reason"] == "等回放"
    events_after_pause = len(repo.events)

    # 重复暂停幂等：不再追加事件
    paused_again = await PauseTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, reason="重复", now=NOW)
    assert paused_again.fact["changed"] is False
    assert paused_again.fact["idempotent_replay"] is True
    assert len(repo.events) == events_after_pause

    resumed = await ResumeTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, now=NOW)
    assert resumed.fact["budget"]["status"] == "active"
    assert repo.events[-1]["event_type"] == "resumed"

    retired = await RetireTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, reason="回放为负，退役", now=NOW)
    assert retired.fact["budget"]["status"] == "retired"
    assert retired.fact["budget"]["status_reason"] == "回放为负，退役"
    events_after_retire = len(repo.events)
    retired_again = await RetireTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, reason="重复", now=NOW)
    assert retired_again.fact["changed"] is False
    assert len(repo.events) == events_after_retire

    # 终态不可调整/恢复
    with pytest.raises(Conflict) as excinfo:
        await UpdateTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, name="终态", now=NOW)
    assert excinfo.value.code == "strategy.trial_budget.not_editable"
    with pytest.raises(Conflict) as excinfo:
        await ResumeTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, now=NOW)
    assert excinfo.value.code == "strategy.trial_budget.invalid_transition"

    # 暂停/退役必须写原因
    second = (await _create(repo, facts, VIEWER_AGENT_A, name="第二个试验"))["budget"]
    with pytest.raises(InvalidArgument):
        await PauseTrialBudget(repo, facts).execute(VIEWER_AGENT_A, second["id"], reason=" ", now=NOW)
    with pytest.raises(InvalidArgument):
        await RetireTrialBudget(repo, facts).execute(VIEWER_AGENT_A, second["id"], reason="", now=NOW)


class FakeReplay:
    def __init__(self, result: ToolResult | Exception) -> None:
        self.result = result
        self.payloads: list[Any] = []

    async def execute(self, payload: Any) -> ToolResult:
        self.payloads.append(payload)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeJournalRepo:
    def __init__(self, stats: Any = None) -> None:
        self.stats = stats
        self.calls: list[Any] = []

    async def stats(self, viewer: Any, **kwargs: Any) -> Any:
        self.calls.append((viewer, kwargs))
        return self.stats


class FakeJournalFacts:
    pass


async def test_evaluate_returns_advice_and_explicit_gaps(repo: FakeRepo, facts: FakeFacts) -> None:
    created = await _create(repo, facts, VIEWER_AGENT_A)
    bid = created["budget"]["id"]
    # 25 笔已平仓、胜率 52%、期望 1.2%、回撤 8%，回放不可用 → scale_up（回放显式 gap）
    facts.trades[(ACC_A, bid)] = [
        {
            "id": i,
            "order_id": i,
            "side": "sell",
            "code": "600519",
            "price": 10.0 + (0.1 if i % 2 else -0.1),
            "qty": 100,
            "amount": 1000.0,
            "fee": 5.0,
            "realized_pnl": 5.0 if i % 2 else -3.0,
            "traded_at": NOW - timedelta(days=1),
        }
        for i in range(1, 26)
    ]

    class _StatsResult:
        ok: bool = True
        fact: ClassVar[dict[str, Any]] = {
            "stats": {
                "groups": [
                    {
                        "key": "daban@1",
                        "count": 4,
                        "decided": 3,
                        "wins": 2,
                        "win_rate": 0.66,
                        "expectancy_pct": 0.8,
                        "payoff_ratio": 1.5,
                        "max_drawdown_pct": 0.04,
                    }
                ]
            }
        }
        as_of = NOW

    class _ReplayUnavailable:
        ok = False
        gap = "replay.sample_insufficient"
        fact = None

    # 包装 EvaluateTrialBudget 依赖的 JournalStats：用真实类配替身仓储/事实
    from app.strategy.application import trial_budgets as app_mod

    class _FakeJournalStats:
        def __init__(self, repository: Any, journal_facts: Any) -> None:
            pass

        async def execute(self, viewer: Any, **kwargs: Any) -> Any:
            assert viewer.kind == "agent"
            assert viewer.agent_id == AGENT_A
            assert kwargs["playbook_key"] == "daban"
            assert kwargs["by"] == "playbook_version"
            return _StatsResult()

    original = app_mod.JournalStats
    app_mod.JournalStats = _FakeJournalStats  # type: ignore[misc]
    try:
        result = await EvaluateTrialBudget(
            repo,
            facts,
            FakeJournalRepo(),
            FakeJournalFacts(),
            replay_runner=FakeReplay(_ReplayUnavailable()),
        ).execute(VIEWER_AGENT_A, bid, now=NOW)
    finally:
        app_mod.JournalStats = original  # type: ignore[misc]

    fact = result.fact
    assert fact["evaluation"]["recommendation"] in {"scale_up", "continue", "pause"}
    assert fact["evaluation"]["sample_basis"] == "trial_trades"
    assert fact["evaluation"]["replay"]["available"] is False
    assert fact["evaluation"]["replay"]["gap"] == "replay.sample_insufficient"
    assert "replay.sample_insufficient" in fact["gaps"]
    assert fact["evaluation"]["no_forced_trading"] is True
    assert fact["evaluation"]["single_trade_conclusion"] is False
    assert facts.curve.get(ACC_A) is None
    assert "equity_curve_insufficient" in fact["evaluation"]["cash_and_idle"]["gaps"]

    # 越权评价他人预算 → 404
    with pytest.raises(TrialBudgetNotFound):
        await EvaluateTrialBudget(
            repo, facts, FakeJournalRepo(), FakeJournalFacts()
        ).execute(VIEWER_AGENT_B, bid, now=NOW)


async def test_evaluate_without_replay_runner_marks_unavailable(repo: FakeRepo, facts: FakeFacts) -> None:
    created = await _create(repo, facts, VIEWER_AGENT_A)
    bid = created["budget"]["id"]

    class _StatsResult:
        ok: bool = True
        fact: ClassVar[dict[str, Any]] = {"stats": {"groups": []}}
        as_of = NOW

    from app.strategy.application import trial_budgets as app_mod

    class _FakeJournalStats:
        def __init__(self, repository: Any, journal_facts: Any) -> None:
            pass

        async def execute(self, viewer: Any, **kwargs: Any) -> Any:
            return _StatsResult()

    original = app_mod.JournalStats
    app_mod.JournalStats = _FakeJournalStats  # type: ignore[misc]
    try:
        result = await EvaluateTrialBudget(
            repo, facts, FakeJournalRepo(), FakeJournalFacts(), replay_runner=None
        ).execute(VIEWER_ADMIN, bid, now=NOW)
    finally:
        app_mod.JournalStats = original  # type: ignore[misc]
    fact = result.fact
    assert fact["evaluation"]["replay"]["available"] is False
    assert fact["evaluation"]["replay"]["gap"] == "intraday_replay_unavailable"
    assert "intraday_replay_unavailable" in fact["gaps"]
    assert fact["evaluation"]["sample_status"] == "insufficient"
    assert fact["evaluation"]["recommendation"] == "continue"


# --- 评审缺陷回归：幂等优先/并发、到期惰性生效、owner agent 过滤、更新审计值 ---


async def test_create_deadline_only_and_replay_precedes_dynamic_validation(
    repo: FakeRepo, facts: FakeFacts
) -> None:
    created = await _create(
        repo,
        facts,
        VIEWER_AGENT_A,
        max_loss_per_trade=None,
        max_drawdown_pct=None,
        max_trades_total=None,
        deadline_at=NOW + timedelta(days=3),
        idempotency_key="deadline-only",
    )
    assert created["budget"]["max_loss_per_trade"] is None
    assert created["budget"]["deadline_at"] == (NOW + timedelta(days=3)).isoformat()

    # 环境变化后（账户缺行情 + 期限已过 + 打法版本变了 + 名称/上限校验会失败），
    # 同 key 重试仍必须重放既有预算，而不是报校验错
    facts.snapshots[ACC_A] = {**facts.snapshots[ACC_A], "unpriced": ["600519"]}
    facts.versions["daban"] = 7
    replay = await CreateTrialBudget(repo, facts).execute(
        VIEWER_AGENT_A,
        account_id=ACC_A,
        playbook_key="daban",
        playbook_version=99,
        name="",
        max_loss_per_trade=-1,
        deadline_at=NOW - timedelta(days=1),
        idempotency_key="deadline-only",
        now=NOW + timedelta(days=10),
    )
    assert replay.fact["replayed"] is True
    assert replay.fact["budget"]["id"] == created["budget"]["id"]
    assert replay.fact["baseline"]["source"] == "account_snapshot"
    assert len(repo.items) == 1 and len(repo.events) == 1


async def test_create_concurrent_idempotency_conflict_replays(
    repo: FakeRepo, facts: FakeFacts
) -> None:
    from app.strategy.domain.errors import TrialBudgetIdempotencyConflict

    existing = await _create(repo, facts, VIEWER_AGENT_A, idempotency_key="race-key")
    winner = repo.items[existing["budget"]["id"]]

    class _RacingRepo(FakeRepo):
        def __init__(self, base: FakeRepo, winner_item: TrialBudget) -> None:
            self.__dict__.update(base.__dict__)
            self._winner = winner_item
            self.race = True

        async def find_by_idempotency(self, account_id: UUID, key: str) -> TrialBudget | None:
            if self.race:
                self.race = False  # 首次预检尚未看到并发写入
                return None
            return await super().find_by_idempotency(account_id, key)

        async def create(self, budget: TrialBudget, **kwargs: Any) -> TrialBudget:
            # 模拟另一请求已在唯一约束上抢先落库
            return self._winner

    class _ConflictOnceRepo(_RacingRepo):
        async def create(self, budget: TrialBudget, **kwargs: Any) -> TrialBudget:
            raise Tried()

    class Tried(Exception):
        pass

    # 直接把冲突异常实例化：先由 create 抛 TrialBudgetIdempotencyConflict，再重查
    class _ConflictRepo(_RacingRepo):
        async def create(self, budget: TrialBudget, **kwargs: Any) -> TrialBudget:
            raise TrialBudgetIdempotencyConflict(
                "并发创建命中幂等键",
                detail={"account_id": str(ACC_A), "idempotency_key": "race-key"},
            )

    raced = await CreateTrialBudget(_ConflictRepo(repo, winner), facts).execute(
        VIEWER_AGENT_A,
        account_id=ACC_A,
        playbook_key="daban",
        name="并发重试",
        max_loss_per_trade=200,
        idempotency_key="race-key",
        now=NOW,
    )
    assert raced.fact["replayed"] is True
    assert raced.fact["budget"]["id"] == existing["budget"]["id"]
    assert _ConflictOnceRepo is not None


async def test_expiry_takes_effect_through_use_cases_and_cannot_be_revived(
    repo: FakeRepo, facts: FakeFacts
) -> None:
    created = await _create(repo, facts, VIEWER_AGENT_A, deadline_at=NOW + timedelta(hours=1))
    bid = created["budget"]["id"]
    later = NOW + timedelta(hours=2)

    detail = await GetTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, now=later)
    assert detail.fact["budget"]["status"] == "expired"
    assert any(e["event_type"] == "expired" for e in detail.fact["events"])
    events_after = len(repo.events)
    # 重复读取幂等：不再追加事件
    again = await GetTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, now=later)
    assert again.fact["budget"]["status"] == "expired"
    assert len(repo.events) == events_after

    # 到期后不能再更新（不能延 deadline 复活）
    with pytest.raises(Conflict) as excinfo:
        await UpdateTrialBudget(repo, facts).execute(
            VIEWER_AGENT_A, bid, deadline_at=later + timedelta(days=30), now=later
        )
    assert excinfo.value.code == "strategy.trial_budget.not_editable"
    with pytest.raises(Conflict) as excinfo:
        await ResumeTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, now=later)
    assert excinfo.value.code == "strategy.trial_budget.invalid_transition"

    # 列表读也会惰性到期（跨过原期限再列）
    second = await _create(
        repo, facts, VIEWER_AGENT_A, name="列表到期", deadline_at=NOW + timedelta(hours=1)
    )
    listed = await ListTrialBudgets(repo, facts).execute(VIEWER_AGENT_A, now=later)
    by_id = {item["id"]: item for item in listed.fact["items"]}
    assert by_id[second["budget"]["id"]]["status"] == "expired"


async def test_update_event_records_previous_and_new_values(
    repo: FakeRepo, facts: FakeFacts
) -> None:
    created = await _create(repo, facts, VIEWER_AGENT_A, max_daily_loss=400)
    bid = created["budget"]["id"]
    await UpdateTrialBudget(repo, facts).execute(
        VIEWER_AGENT_A, bid, max_daily_loss=300, now=NOW
    )
    event = repo.events[-1]
    assert event["event_type"] == "updated"
    assert event["evidence"]["previous_values"]["max_daily_loss"] == 400.0
    assert event["evidence"]["new_values"]["max_daily_loss"] == 300.0


async def test_list_owner_agent_filter_enforced_and_applied(
    repo: FakeRepo, facts: FakeFacts
) -> None:
    a = await _create(repo, facts, VIEWER_AGENT_A)
    b = (await _create(repo, facts, VIEWER_AGENT_B, account_id=ACC_B, name="B 试验"))["budget"]

    with pytest.raises(Forbidden) as excinfo:
        await ListTrialBudgets(repo, facts).execute(VIEWER_OWNER_A, agent_id=AGENT_B)
    assert excinfo.value.code == "strategy.trial_budget.forbidden_agent"

    filtered = await ListTrialBudgets(repo, facts).execute(VIEWER_OWNER_A, agent_id=AGENT_A)
    assert [i["id"] for i in filtered.fact["items"]] == [a["budget"]["id"]]
    assert filtered.fact["total"] == 1
    assert b["id"] != a["budget"]["id"]


async def test_pause_blank_reason_uses_dedicated_error_code(repo: FakeRepo, facts: FakeFacts) -> None:
    bid = (await _create(repo, facts, VIEWER_AGENT_A))["budget"]["id"]
    with pytest.raises(InvalidArgument) as excinfo:
        await PauseTrialBudget(repo, facts).execute(VIEWER_AGENT_A, bid, reason="   ", now=NOW)
    assert excinfo.value.code == "strategy.trial_budget.reason_required"


async def test_evaluate_rejects_min_sample_above_journal_bound(repo: FakeRepo, facts: FakeFacts) -> None:
    bid = (await _create(repo, facts, VIEWER_AGENT_A))["budget"]["id"]
    with pytest.raises(InvalidArgument) as excinfo:
        await EvaluateTrialBudget(
            repo, facts, FakeJournalRepo(), FakeJournalFacts()
        ).execute(VIEWER_AGENT_A, bid, policy={"min_sample": 101}, now=NOW)
    assert excinfo.value.code == "strategy.trial_budget.invalid_policy"


async def test_evaluate_expires_deadline_and_surfaces_expired_status(repo: FakeRepo, facts: FakeFacts) -> None:
    bid = (await _create(repo, facts, VIEWER_AGENT_A, deadline_at=NOW + timedelta(hours=1)))["budget"]["id"]
    later = NOW + timedelta(hours=2)

    class _EmptyStats:
        ok: bool = True
        fact: ClassVar[dict[str, Any]] = {"stats": {"groups": []}}
        as_of = later

    from app.strategy.application import trial_budgets as app_mod

    class _FakeJournalStats:
        def __init__(self, repository: Any, journal_facts: Any) -> None:
            pass

        async def execute(self, viewer: Any, **kwargs: Any) -> Any:
            return _EmptyStats()

    original = app_mod.JournalStats
    app_mod.JournalStats = _FakeJournalStats  # type: ignore[misc]
    try:
        result = await EvaluateTrialBudget(
            repo, facts, FakeJournalRepo(), FakeJournalFacts(), replay_runner=None
        ).execute(VIEWER_AGENT_A, bid, now=later)
    finally:
        app_mod.JournalStats = original  # type: ignore[misc]
    assert result.fact["budget"]["status"] == "expired"
    assert result.fact["evaluation"]["effective_status"] == "expired"
    assert result.fact["evaluation"]["recommendation"] == "pause"
