"""承诺后台核验真库链路：一次扫描 → 事件中枢 → 站内信 → 审计。

只测假表测不出来的部分：
1. `VerifyCommitments` 走真实 `SqlAgentRepository` 的截止窗口查询（due_at + execution_window）
   与 `SqlCommitmentEvidenceRepository` 证据组装，没过 deadline 不通知；
2. 发的事件落 `event` 表、站内信钩子真写 `notification`（kind=commitment、收件人=owner）；
3. 不唤醒 agent：同一时刻 `wake_queue` 无新增行；
4. 重复扫描 / 重启（重建用例对象）走事件 dedupe_key，不重复写站内信；
5. 审计 `commitment.verify` 可追溯；普通承诺（无 tools/artifacts）自述完成
   `agenda_done` 不算核验成功（不伪造 FULFILLED），且创建返回带 `note`/`verification_note`。

所有写入在外层事务 + savepoint 里，结束统一 rollback（不落共享库残留）。
测试库须是隔离 PG（`ARENA_TEST_DATABASE_URL`），不会连生产库。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 站内信旁路钩子由 notification 域 import 时注册（生产由 main.py 路由装配触发）。
import app.notification.application.dispatch as _notification_dispatch  # noqa: F401
from app.agent.application.commitments import (
    CreateCommitment,
    ListCommitments,
    VerifyCommitments,
)
from app.agent.domain.commitment import Cadence, FulfillmentStatus
from app.agent.infrastructure.commitment_repository import (
    SqlCommitmentEvidenceRepository,
)
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ

OWNER_ID = UUID("22222222-3333-4444-8555-666666666666")
# 2026-12-14 周一 09:00（交易日）；12-15 周二 09:00 是可排的 due_at。
CREATE_NOW = datetime(2026, 12, 14, 9, 0, tzinfo=CN_TZ)
DUE_AT = datetime(2026, 12, 15, 9, 0, tzinfo=CN_TZ)


@asynccontextmanager
async def _session():
    """一次性 PG16：外层事务 + savepoint，退出统一回滚（不写共享库真实数据）。"""
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001 - 本机无库时跳过，而不是把用例判红
        pytest.skip(f"承诺核验真库用例需要隔离 Postgres：{exc}")
    transaction = await conn.begin()
    session = AsyncSession(
        bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await conn.close()


async def _spawn(session: AsyncSession) -> tuple[UUID, UUID]:
    tag = f"cm-verify-{uuid4().hex[:10]}"
    principal_id = (
        await session.execute(
            text(
                "insert into principal (kind, display_name) values ('agent', :tag) returning id"
            ),
            {"tag": tag},
        )
    ).scalar_one()
    agent_id = (
        await session.execute(
            text(
                "insert into agent (principal_id, name, role, memory_namespace, owner_user_id) "
                "values (:pid, :name, '稳健打板手', :ns, :owner) returning id"
            ),
            {"pid": principal_id, "name": tag, "ns": f"agent.{tag}", "owner": OWNER_ID},
        )
    ).scalar_one()
    return agent_id, principal_id


def _verify(session: AsyncSession) -> VerifyCommitments:
    return VerifyCommitments(
        agents=SqlAgentRepository(session),
        evidence=SqlCommitmentEvidenceRepository(session),
        events=SqlEventStore(session),
        audit=lambda record: audit_record(session, record),
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_unfulfilled_commitment_notifies_owner_once_and_is_audited() -> None:
    async with _session() as session:
        try:
            await session.execute(text("select 1 from agent_commitment limit 1"))
        except Exception as exc:  # noqa: BLE001 - 没有迁移时跳过而不是判红
            pytest.skip(f"需要隔离测试库 + alembic head：{exc}")
        agent_id, _principal_id = await _spawn(session)
        repo = SqlAgentRepository(session)
        created = await CreateCommitment(repo).execute(
            agent_id=agent_id,
            owner_user_id=OWNER_ID,
            room_id=None,
            title="每天收盘后帮我复盘一下情绪",
            due_at=DUE_AT,
            cadence=Cadence.ONCE,
            execution_window=timedelta(hours=1),
            source_message_id=None,
            now=CREATE_NOW,
        )
        commitment_id = created["commitment"]["commitment_id"]
        # 普通承诺（无 required_tools/artifacts）：返回值明确提示只能自述、无法证据核验
        assert "自述收尾" in created["note"]
        assert "没有可核验的执行证据" in created["note"]
        assert "自述收尾" in created["commitment"]["verification_note"]

        # 没过执行窗（deadline = 10:00）不通知
        early = await _verify(session).execute(
            now=datetime(2026, 12, 15, 9, 30, tzinfo=CN_TZ)
        )
        assert early["notified"] == 0

        wakes_before = (
            await session.execute(
                text("select count(*) from wake_queue where agent_id = :a"),
                {"a": agent_id},
            )
        ).scalar_one()

        verify_now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
        result = await _verify(session).execute(now=verify_now)
        assert result["notified"] == 1

        events = (
            await session.execute(
                text(
                    "select id, type, subject_type, subject_id, origin, severity "
                    "from event where type = 'agent.commitment_unfulfilled' "
                    "and subject_id = :cid"
                ),
                {"cid": commitment_id},
            )
        ).mappings().all()
        assert len(events) == 1
        event = events[0]
        assert event["subject_type"] == "agent_commitment"
        assert event["origin"] == "scheduler"
        assert int(event["severity"]) == 1  # P1

        notes = (
            await session.execute(
                text(
                    "select kind, severity, title, body, recipient_user_id, event_id "
                    "from notification where recipient_user_id = :owner "
                    "and event_id = :eid"
                ),
                {"owner": OWNER_ID, "eid": event["id"]},
            )
        ).mappings().all()
        assert len(notes) == 1
        note = notes[0]
        assert note["kind"] == "commitment"
        assert "[承诺核验]" in note["title"]
        assert "每天收盘后帮我复盘一下情绪" in note["title"]
        assert "原定时间" in note["body"] and "当前状态" in note["body"]
        assert "不改写历史" in note["body"]

        # 不唤醒 agent、不写 wake_queue
        wakes_after = (
            await session.execute(
                text("select count(*) from wake_queue where agent_id = :a"),
                {"a": agent_id},
            )
        ).scalar_one()
        assert wakes_after == wakes_before

        audits = (
            await session.execute(
                text(
                    "select actor_type, actor_id, result, detail from audit_log "
                    "where action = 'commitment.verify' and subject_id = :cid"
                ),
                {"cid": commitment_id},
            )
        ).mappings().all()
        assert len(audits) == 1
        audit = audits[0]
        assert audit["actor_type"] == "system"
        assert audit["actor_id"] == "commitment-verify"
        assert audit["result"] == "success"
        assert audit["detail"]["status"] == FulfillmentStatus.MISSED.value
        assert audit["detail"]["notified"] is True

        # 重复扫描（等价重启后再跑）：事件 dedupe_key 命中，不重复通知/审计
        again = await _verify(session).execute(now=verify_now + timedelta(minutes=5))
        assert again["notified"] == 0
        assert again["skipped"] >= 1
        notes_again = (
            await session.execute(
                text(
                    "select count(*) from notification where recipient_user_id = :owner "
                    "and event_id = :eid"
                ),
                {"owner": OWNER_ID, "eid": event["id"]},
            )
        ).scalar_one()
        assert notes_again == 1

        # 后续仍可如实查到状态：commitment_list 不算核验通过
        listed = await ListCommitments(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(agent_id=agent_id, owner_user_id=OWNER_ID, now=verify_now)
        latest = listed["items"][0]["occurrences"][-1]
        assert latest["status"] == FulfillmentStatus.MISSED.value
        assert latest["verified"] is False
        assert latest["status_text"] == "已错过"
        # 审计 append-only 写库仍只有 1 条（重复扫描未再写）
        audit_count = (
            await session.execute(
                text(
                    "select count(*) from audit_log where action = 'commitment.verify' "
                    "and subject_id = :cid"
                ),
                {"cid": commitment_id},
            )
        ).scalar_one()
        assert audit_count == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_declared_done_is_not_treated_as_verified() -> None:
    """普通承诺只用 agenda_done 自述：提交时不该被后台核验当成成功。"""
    async with _session() as session:
        try:
            await session.execute(text("select 1 from agent_commitment limit 1"))
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"需要隔离测试库 + alembic head：{exc}")
        agent_id, _principal_id = await _spawn(session)
        repo = SqlAgentRepository(session)
        created = await CreateCommitment(repo).execute(
            agent_id=agent_id,
            owner_user_id=OWNER_ID,
            room_id=None,
            title="有空时把自选股过一遍",
            due_at=DUE_AT,
            cadence=Cadence.ONCE,
            execution_window=timedelta(hours=1),
            required_tools=None,
            required_artifacts=None,
            now=CREATE_NOW,
        )
        agenda_id = created["agenda_id"]
        note_at = DUE_AT + timedelta(minutes=5)
        note_id = (
            await session.execute(
                text(
                    "insert into note (agent_id, subject, claim, evidence, confidence, "
                    "as_of, created_at) values (:a, '自选股', '已经过了一遍自选股', "
                    "'自述', 0.5, :at, :at) returning id"
                ),
                {"a": agent_id, "at": note_at},
            )
        ).scalar_one()
        done_at = DUE_AT + timedelta(minutes=20)
        await session.execute(
            text(
                "update agenda_item set status = 'done', result_note_id = :n, "
                "trigger_event_id = 1, dispatched_at = :due where id = :id"
            ),
            {"n": note_id, "due": DUE_AT, "id": agenda_id},
        )
        listed = await ListCommitments(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(agent_id=agent_id, owner_user_id=OWNER_ID, now=done_at)
        latest = listed["items"][0]["occurrences"][-1]
        assert latest["status"] == FulfillmentStatus.DECLARED_DONE.value
        assert latest["verified"] is False
        # 不是失败类 attention：窗内自述完成不推 owner 未核验通知
        verify_now = datetime(2026, 12, 15, 12, 0, tzinfo=CN_TZ)
        result = await _verify(session).execute(now=verify_now)
        assert result["notified"] == 0

        # 再次 append 审计记录正常（保证 AuditRecord 字段与表一致）
        await audit_record(
            session,
            AuditRecord(
                actor_type="system",
                actor_id="commitment-verify",
                action="commitment.verify",
                subject_type="agent_commitment",
                subject_id=created["commitment"]["commitment_id"],
                result="success",
                detail={"notified": False},
            ),
        )
