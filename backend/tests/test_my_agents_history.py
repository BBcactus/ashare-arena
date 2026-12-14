"""「我的 agent」列表 / 详情 / 历史：归属隔离 + 统一分页。

守住四条口径（`docs/my-agent.md`）：
1. 列表只出现当前用户自己的 agent，别人的一条都不出现（即使翻页）；
2. 查别人的 agent 一律 404 `agent.not_owned`，不是 403 —— 不回显存在性；
3. 未登录 401 `auth.missing_token`；
4. 历史时间线由运行账 + 事件合并，时间倒序，分页元数据来自后端真实总数。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from starlette.requests import Request

from app.agent.application.history import (
    GetAgentHistorySummary,
    ListAgentHistory,
    run_item,
)
from app.agent.domain.history import HistoryEntry, HistoryKind, HistorySummary
from app.identity.api.deps import require_user
from app.identity.application.users import GetMyAgent, ListMyAgentsPage
from app.identity.domain.models import Agent, AgentStatus, AutoLevel, Mandate
from app.shared.events.domain.models import EventRecord, RunRecord
from app.shared.kernel.errors import NotFound, Unauthorized

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def _agent(agent_id: int, owner: int) -> Agent:
    return Agent(
        id=agent_id,
        principal_id=100 + agent_id,
        name=f"a{agent_id}",
        role="稳健打板手",
        mandate=Mandate(
            max_position_pct=0.2,  # type: ignore[arg-type]
            max_gross_pct=1.0,  # type: ignore[arg-type]
            max_daily_loss_pct=0.03,  # type: ignore[arg-type]
            max_trades_per_day=5,
        ),
        status=AgentStatus.ACTIVE,
        auto_level=AutoLevel.L2,
        autoexec_enabled=False,
        memory_namespace=f"agent.a{agent_id}",
        owner_user_id=owner,
    )


class FakeAgentRepo:
    """只实现本用例用到的方法：按 owner 分页 / 按 owner 取单条。"""

    def __init__(self, agents: list[Agent]) -> None:
        self.agents = agents

    async def list_agents_by_owner_page(
        self,
        owner_user_id: int,
        *,
        offset: int,
        limit: int,
        include_deleted: bool = False,
        status: str | None = None,
    ) -> tuple[list[Agent], int]:
        owned = [a for a in self.agents if a.owner_user_id == owner_user_id]
        if status == "deleted":
            owned = [a for a in owned if a.deleted_at is not None]
        elif status in ("active", "paused", "disabled"):
            owned = [
                a
                for a in owned
                if a.deleted_at is None and a.status.value == status
            ]
        elif status != "all" and not include_deleted:
            owned = [a for a in owned if a.deleted_at is None]
        return owned[offset : offset + limit], len(owned)

    async def get_agent_by_owner(
        self, owner_user_id: int, agent_id: int, *, include_deleted: bool = False
    ) -> Agent | None:
        for agent in self.agents:
            if agent.id == agent_id and agent.owner_user_id == owner_user_id:
                if not include_deleted and agent.deleted_at is not None:
                    return None
                return agent
        return None


# ------------------------------------------------------------------ 列表


async def test_list_my_agents_only_returns_own_and_paginates():
    repo = FakeAgentRepo([_agent(1, 1), _agent(2, 1), _agent(3, 1), _agent(4, 2)])
    use_case = ListMyAgentsPage(repo)

    first = await use_case.execute(1, page=1, page_size=2)
    assert [item["agent_id"] for item in first.fact["items"]] == [1, 2]
    assert first.fact["pagination"] == {
        "page": 1,
        "page_size": 2,
        "total": 3,
        "total_pages": 2,
    }
    assert first.evidence == "identity.agent (owner_user_id 过滤)"

    second = await use_case.execute(1, page=2, page_size=2)
    assert [item["agent_id"] for item in second.fact["items"]] == [3]

    # 别人的 agent 在任何一页都不出现
    other = await use_case.execute(2, page=1, page_size=2)
    assert [item["agent_id"] for item in other.fact["items"]] == [4]
    assert other.fact["pagination"]["total"] == 1


async def test_list_my_agents_empty_is_not_an_error():
    result = await ListMyAgentsPage(FakeAgentRepo([])).execute(7)
    assert result.fact["items"] == []
    assert result.fact["pagination"] == {
        "page": 1,
        "page_size": 50,
        "total": 0,
        "total_pages": 1,
    }


async def test_list_my_agents_clamps_page_size():
    repo = FakeAgentRepo([_agent(1, 1)])
    result = await ListMyAgentsPage(repo).execute(1, page=0, page_size=999)
    assert result.fact["pagination"]["page"] == 1
    assert result.fact["pagination"]["page_size"] == 200


async def test_list_my_agents_status_filter_keeps_delete_separate_from_disabled():
    """运营状态与「是否已删除」是两个维度：筛 disabled 不该带出软删行。"""
    live_active = _agent(1, 1)
    paused = replace(_agent(2, 1), status=AgentStatus.PAUSED)
    disabled = replace(_agent(3, 1), status=AgentStatus.DISABLED)
    deleted = replace(
        _agent(4, 1), status=AgentStatus.DISABLED, deleted_at=NOW
    )
    repo = FakeAgentRepo([live_active, paused, disabled, deleted])
    use_case = ListMyAgentsPage(repo)

    async def ids(**kwargs) -> list[int]:
        result = await use_case.execute(1, page=1, page_size=10, **kwargs)
        return [item["agent_id"] for item in result.fact["items"]]

    assert await ids() == [1, 2, 3]
    assert await ids(status="active") == [1]
    assert await ids(status="paused") == [2]
    assert await ids(status="disabled") == [3]
    assert await ids(status="deleted") == [4]
    assert await ids(status="all") == [1, 2, 3, 4]


# ---------------------------------------------------------------- 详情越权


async def test_get_my_agent_other_owner_is_404_not_403():
    repo = FakeAgentRepo([_agent(1, 1), _agent(2, 2)])
    with pytest.raises(NotFound) as exc:
        await GetMyAgent(repo).execute(1, 2)
    assert exc.value.code == "agent.not_owned"
    assert exc.value.http_status == 404


async def test_get_my_agent_missing_is_404():
    with pytest.raises(NotFound):
        await GetMyAgent(FakeAgentRepo([_agent(1, 1)])).execute(1, 99)


async def test_require_user_without_token_is_401():
    request = Request({"type": "http", "headers": [], "method": "GET", "path": "/api/v1/my/agents"})
    with pytest.raises(Unauthorized) as exc:
        await require_user(request)
    assert exc.value.code == "auth.missing_token"
    assert exc.value.http_status == 401


# ---------------------------------------------------------------- 历史数据


def _event(event_id: int, event_type: str, minutes: int) -> EventRecord:
    at = NOW + timedelta(minutes=minutes)
    return EventRecord(
        id=event_id,
        type=event_type,
        severity=1,
        subject_type="agent",
        subject_id="1",
        payload={"code": "600519"},
        dedupe_key=f"k{event_id}",
        origin="event",
        trace_id=f"trace-{event_id}",
        as_of=at,
        created_at=at,
    )


def _run(run_id: int, minutes: int, *, outcome: str = "acted") -> RunRecord:
    started = NOW + timedelta(minutes=minutes)
    return RunRecord(
        id=run_id,
        agent_id=1,
        session_id=f"wake:{run_id}",
        state="ok",
        outcome=outcome,
        token_used=1234,
        started_at=started,
        ended_at=started + timedelta(seconds=8),
        origin="event",
        access="held",
    )


class FakeHistory:
    def __init__(self, entries: list[HistoryEntry]) -> None:
        self.entries = entries

    async def page(
        self, agent_id: int, *, offset: int, limit: int
    ) -> tuple[list[HistoryEntry], int]:
        return self.entries[offset : offset + limit], len(self.entries)

    async def summary(self, agent_id: int) -> HistorySummary:
        latest = max((entry.at for entry in self.entries), default=None)
        return HistorySummary(total=len(self.entries), latest_at=latest)


async def test_history_merges_runs_and_events_newest_first():
    trigger = _event(10, "trading.order_filled", 1)
    entries = [
        HistoryEntry(kind=HistoryKind.RUN, at=NOW, run=_run(1, 0), trigger=trigger),
        HistoryEntry(kind=HistoryKind.EVENT, at=NOW + timedelta(minutes=5), event=_event(11, "risk.blocked", 5)),
    ]
    result = await ListAgentHistory(FakeHistory(entries)).execute(1, page=1, page_size=10)

    assert [item["kind"] for item in result.fact["items"]] == ["run", "event"]
    run = result.fact["items"][0]
    assert run["detail"]["duration_ms"] == 8000
    assert run["detail"]["trigger"] == "trading.order_filled"
    assert run["detail"]["wake_id"] == 1
    assert run["category"] == "trade"
    assert result.fact["items"][1]["category"] == "risk"
    assert result.fact["pagination"] == {
        "page": 1,
        "page_size": 10,
        "total": 2,
        "total_pages": 1,
    }


async def test_history_pages_with_real_total():
    entries = [
        HistoryEntry(kind=HistoryKind.EVENT, at=NOW - timedelta(minutes=i), event=_event(i, "market.quote", -i))
        for i in range(5)
    ]
    result = await ListAgentHistory(FakeHistory(entries)).execute(1, page=2, page_size=2)
    assert len(result.fact["items"]) == 2
    assert result.fact["pagination"]["total"] == 5
    assert result.fact["pagination"]["total_pages"] == 3


async def test_history_empty_is_an_empty_page():
    result = await ListAgentHistory(FakeHistory([])).execute(1)
    assert result.fact["items"] == []
    assert result.fact["pagination"]["total"] == 0


async def test_history_summary_counts_and_latest():
    entries = [
        HistoryEntry(kind=HistoryKind.EVENT, at=NOW, event=_event(1, "market.quote", 0)),
        HistoryEntry(kind=HistoryKind.RUN, at=NOW + timedelta(minutes=3), run=_run(2, 3)),
    ]
    summary = await GetAgentHistorySummary(FakeHistory(entries)).execute(1)
    assert summary.total == 2
    assert summary.latest_at == NOW + timedelta(minutes=3)


def test_run_item_rejects_entry_without_run():
    # 仓储契约被破坏时宁可炸掉，也不静默造一条「未知执行」
    with pytest.raises(ValueError):
        run_item(HistoryEntry(kind=HistoryKind.RUN, at=NOW, event=_event(1, "market.quote", 0)))
