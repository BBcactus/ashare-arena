"""Phase 5 自主化 A/B 实验：分组、effective flags、注入/门禁与报告。"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from app.agent.application.autonomy_experiment import (
    EffectiveFlags,
    assign_experiment,
    list_assignments,
    resolve_autonomy_flags,
    rollback_experiment,
)
from app.agent.application.autonomy_experiment_report import GetAutonomyExperimentReport
from app.agent.infrastructure.models import (
    AgentUtteranceAction,
    RunPrompt,
)
from app.identity.application.agents import IssueApiKey
from app.identity.infrastructure.models import Agent, Principal
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.main import app
from app.shared.events.infrastructure.models import Event, RunRecord, WakeQueue
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_utc


async def _create_agent(*, with_key: bool = False) -> tuple[UUID, UUID, dict[str, str]]:
    name = f"exp-{uuid4().hex[:12]}"
    async with session_scope() as session:
        principal = Principal(kind="agent", display_name=name)
        session.add(principal)
        await session.flush()
        agent = Agent(principal_id=principal.id, name=name, role="趋势跟随", memory_namespace=name)
        session.add(agent)
        await session.flush()
        headers: dict[str, str] = {}
        if with_key:
            key, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=agent.id)
            headers = {"Authorization": f"Bearer {key}"}
        return agent.id, principal.id, headers


async def _enqueue(agent_id: UUID, origin: str = "agent") -> None:
    async with session_scope() as session:
        event = Event(
            type="agent.proactive_glance",
            subject_type="agent",
            subject_id=str(agent_id),
            payload={"content": "自主扫描"},
            dedupe_key=uuid4().hex,
            origin=origin if origin != "agent" else f"agent:{agent_id}",
            trace_id=uuid4().hex,
            as_of=now_utc(),
        )
        session.add(event)
        await session.flush()
        session.add(WakeQueue(agent_id=agent_id, event_id=event.id, run_after=now_utc()))


async def _add_open_promise(agent_id: UUID) -> None:
    async with session_scope() as session:
        session.add(
            AgentUtteranceAction(
                agent_id=agent_id,
                kind="promise",
                text="稍后核对公告",
                status="open",
                dedup_key=f"promise-{uuid4().hex}",
                created_at=datetime.now(UTC) - timedelta(seconds=30),
            )
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_assignment_upsert_idempotent_effective_flags_and_rollback() -> None:
    control_agent, _, _ = await _create_agent()
    treatment_agent, _, _ = await _create_agent()
    unassigned_agent, _, _ = await _create_agent()
    key = f"exp_test_{uuid4().hex}"
    globals_off = SimpleNamespace(
        autonomy_promise_gate_enabled=False,
        autonomy_contest_prescriptions_enabled=False,
    )

    async with session_scope() as session:
        flags = await resolve_autonomy_flags(
            session, unassigned_agent, settings=globals_off, experiment_key=key
        )
        assert flags == EffectiveFlags(False, False, "unassigned")

        rows = await assign_experiment(
            session, key, {control_agent: "control", treatment_agent: "treatment"}, "admin-a"
        )
        assert {row["arm"] for row in rows} == {"control", "treatment"}
        first_ids = {row["agent_id"]: row["id"] for row in rows}

        # 同 key+agent 再次分配是幂等 upsert（覆盖 arm，不产生重复行）
        flipped = await assign_experiment(
            session,
            key,
            [{"agent_id": control_agent, "arm": "treatment", "notes": "flip"}],
            "admin-b",
        )
        assert len(flipped) == 1
        assert flipped[0]["id"] == first_ids[str(control_agent)]
        assert flipped[0]["arm"] == "treatment"
        assert flipped[0]["assigned_by"] == "admin-b"
        assert flipped[0]["notes"] == "flip"
        all_rows = await list_assignments(session, key)
        assert len(all_rows) == 2

        flags = await resolve_autonomy_flags(
            session, control_agent, settings=globals_off, experiment_key=key
        )
        assert flags == EffectiveFlags(False, False, "treatment")
        flags = await resolve_autonomy_flags(
            session, treatment_agent, settings=globals_off, experiment_key=key
        )
        assert flags == EffectiveFlags(False, False, "treatment")

        await assign_experiment(session, key, {control_agent: "control"}, "admin-c")
        flags = await resolve_autonomy_flags(
            session, control_agent, settings=globals_off, experiment_key=key
        )
        assert flags == EffectiveFlags(True, True, "control")

        with pytest.raises(InvalidArgument):
            await assign_experiment(session, key, {control_agent: "bad"}, "admin-c")
        with pytest.raises(InvalidArgument):
            await assign_experiment(session, key, {}, "admin-c")

        result = await rollback_experiment(
            session, key, agent_ids=[control_agent], assigned_by="admin-d"
        )
        assert result["deactivated"] == 1
        flags = await resolve_autonomy_flags(
            session, control_agent, settings=globals_off, experiment_key=key
        )
        assert flags == EffectiveFlags(False, False, "unassigned")
        # 另一个仍在 treatment；全局默认 true 时 treatment 仍强制关闭
        flags = await resolve_autonomy_flags(
            session,
            treatment_agent,
            settings=SimpleNamespace(
                autonomy_promise_gate_enabled=True,
                autonomy_contest_prescriptions_enabled=True,
            ),
            experiment_key=key,
        )
        assert flags == EffectiveFlags(False, False, "treatment")

        result = await rollback_experiment(session, key, assigned_by="admin-d")
        assert result["deactivated"] == 1
        flags = await resolve_autonomy_flags(
            session,
            treatment_agent,
            settings=SimpleNamespace(
                autonomy_promise_gate_enabled=True,
                autonomy_contest_prescriptions_enabled=True,
            ),
            experiment_key=key,
        )
        assert flags == EffectiveFlags(True, True, "unassigned")

        inactive = await list_assignments(session, key, include_inactive=True)
        assert len(inactive) == 2
        assert all(item["status"] == "inactive" for item in inactive)


@pytest.mark.asyncio(loop_scope="session")
async def test_prompt_injection_and_wake_done_gate_follow_arm() -> None:
    control_agent, _, control_headers = await _create_agent(with_key=True)
    treatment_agent, _, treatment_headers = await _create_agent(with_key=True)
    key = f"exp_api_{uuid4().hex}"
    async with session_scope() as session:
        await assign_experiment(
            session,
            key,
            {control_agent: "control", treatment_agent: "treatment"},
            "tester",
        )
    # prompt_snapshot 默认使用 autonomy_v1，故 API 集成测试使用默认实验键。
    # 为避免污染其他测试，先记录/覆盖默认键分组，测试结束恢复为 inactive。
    async with session_scope() as session:
        await assign_experiment(
            session,
            "autonomy_v1",
            {control_agent: "control", treatment_agent: "treatment"},
            "tester",
        )
    try:
        await _add_open_promise(control_agent)
        await _add_open_promise(treatment_agent)
        await _enqueue(control_agent)
        await _enqueue(treatment_agent)

        base = "http://test/api/v1"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=base
        ) as client:
            results: dict[str, dict] = {}
            for arm, agent_id, headers in (
                ("control", control_agent, control_headers),
                ("treatment", treatment_agent, treatment_headers),
            ):
                claim = await client.post(
                    "wakes/claim",
                    headers={**headers, "x-arena-prompt-snapshot": "1"},
                )
                assert claim.status_code == 200, claim.text
                item = claim.json()["data"]["items"][0]
                prompt_resp = await client.post(
                    f"agent/runs/{item['run_id']}/prompt", headers=headers, json={}
                )
                assert prompt_resp.status_code == 200, prompt_resp.text
                snapshot = prompt_resp.json()["data"]
                section_keys = {s["key"] for s in snapshot["full"]["sections"]}
                results[arm] = {
                    "section_keys": section_keys,
                    "inline": snapshot["full"]["inline"],
                    "session_id": item["session_id"],
                    "headers": headers,
                }

            assert "unclosed_actions" in results["control"]["section_keys"]
            assert "未结动作与承诺" in results["control"]["inline"]
            assert "unclosed_actions" not in results["treatment"]["section_keys"]
            assert "未结动作与承诺" not in results["treatment"]["inline"]

            control_done = await client.post(
                "agent/wake/done",
                headers=results["control"]["headers"],
                json={
                    "session_id": results["control"]["session_id"],
                    "outcome": "acted",
                    "summary": "完成",
                },
            )
            assert control_done.status_code == 409, control_done.text
            assert "wake.unclosed_promises" in control_done.text

            treatment_done = await client.post(
                "agent/wake/done",
                headers=results["treatment"]["headers"],
                json={
                    "session_id": results["treatment"]["session_id"],
                    "outcome": "acted",
                    "summary": "完成",
                },
            )
            assert treatment_done.status_code == 200, treatment_done.text
    finally:
        async with session_scope() as session:
            await rollback_experiment(
                session,
                "autonomy_v1",
                agent_ids=[control_agent, treatment_agent],
                assigned_by="test-cleanup",
            )


@pytest.mark.asyncio(loop_scope="session")
async def test_report_empty_db_counts_and_script_dry_run() -> None:
    key = f"rpt_{uuid4().hex}"
    now = datetime.now(UTC)
    since = now - timedelta(hours=1)
    until = now + timedelta(hours=1)

    empty = await GetAutonomyExperimentReport().execute(
        experiment_key=key, since=since, until=until
    )
    assert empty["sample_sizes"] == {
        "control": 0,
        "treatment": 0,
        "total": 0,
        "unassigned_active_agents": empty["sample_sizes"]["unassigned_active_agents"],
    }
    assert empty["by_arm"]["control"]["sample_size"] == 0
    assert empty["by_arm"]["treatment"]["sample_size"] == 0
    assert empty["metrics"]["control"]["activity"]["runs"] == 0
    assert empty["metrics"]["control"]["trading_and_risk"]["trades"] == 0
    assert "definitions" in empty and "warnings" in empty and "generated_at" in empty

    control_agent, _, _ = await _create_agent()
    treatment_agent, _, _ = await _create_agent()
    async with session_scope() as session:
        await assign_experiment(
            session,
            key,
            {control_agent: "control", treatment_agent: "treatment"},
            "tester",
        )
        event = Event(
            type="agent.proactive_glance",
            subject_type="agent",
            subject_id=str(control_agent),
            payload={},
            dedupe_key=uuid4().hex,
            origin=f"agent:{control_agent}",
            trace_id=uuid4().hex,
            as_of=now,
        )
        session.add(event)
        await session.flush()
        session.add(
            WakeQueue(
                agent_id=control_agent,
                event_id=event.id,
                status="done",
                run_after=now,
                created_at=now,
            )
        )
        session.add(
            RunRecord(
                agent_id=control_agent,
                session_id=f"s-{uuid4().hex}",
                state="ok",
                outcome="acted",
                origin=f"agent:{control_agent}",
                started_at=now,
            )
        )
        session.add(
            RunPrompt(
                agent_id=control_agent,
                session_id=f"s-{uuid4().hex}",
                variant="full",
                used=True,
                content="## 🏁 比赛策略处方\n\n测试",
                content_chars=12,
                content_sha256="0" * 64,
                system_channel="",
                system_chars=0,
                reported_at=now,
                ingested_at=now,
            )
        )
        session.add(
            AgentUtteranceAction(
                agent_id=control_agent,
                kind="promise",
                text="还开着",
                status="open",
                dedup_key=f"promise-{uuid4().hex}",
                created_at=now,
            )
        )

    report = await GetAutonomyExperimentReport().execute(
        experiment_key=key, since=since, until=until
    )
    assert report["sample_sizes"]["control"] == 1
    assert report["sample_sizes"]["treatment"] == 1
    assert report["sample_sizes"]["total"] == 2
    c_metrics = report["metrics"]["control"]
    assert c_metrics["activity"]["runs"] == 1
    assert c_metrics["activity"]["wakes"] == 1
    assert c_metrics["activity"]["wakes_done"] == 1
    assert c_metrics["activity"]["agent_originated_events"] >= 1
    assert c_metrics["activity"]["proactive_wakes"] == 1
    assert c_metrics["platform_guidance"]["prompts_with_content"] == 1
    assert c_metrics["platform_guidance"]["prompts_with_contest_pressure"] == 1
    assert c_metrics["platform_guidance"]["platform_guidance_rate"] == 1.0
    assert c_metrics["unclosed_promises"]["open_promise_drafts"] == 1
    t_metrics = report["metrics"]["treatment"]
    assert t_metrics["activity"]["runs"] == 0
    assert t_metrics["trading_and_risk"]["trades"] == 0

    backend_root = Path(__file__).resolve().parents[1]
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "scripts.autonomy_baseline_report",
        "--experiment-key",
        key,
        "--dry-run",
        "--json",
        cwd=backend_root,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode()
    payload = json.loads(stdout)
    assert payload["dry_run"] is True
    assert payload["experiment_key"] == key
