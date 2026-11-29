"""`list_agenda` 分页语义的真库契约：`done` 按收尾时间倒排 + 独立 `count(*)`。

为什么要真库：这条 bug 的根因在 SQL（`order_by(due_at).limit(10)` 先截断再排序），
假仓储按 Python 列表切片返回，天然「排好再截」，复现不出「已收尾冻结在最老一页」。
`agenda_item` 没有 `done_at` 列，收尾时间只能取 `result_note_id` 关联 note 的
`created_at`，所以必须用真 join 验证。

库连不上整个文件 skip（同 `test_agent_context_read_db.py`；worktree 用主 checkout 的 `.env`）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.domain.models import AgendaStatus
from app.agent.infrastructure.models import AgendaItem as AgendaRow
from app.agent.infrastructure.models import Note as NoteRow
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.shared.infra.db import session_scope
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
#: 探针 agent：不建外键，用 993 段避开真 agent（同其它 `*_db.py` 的约定）。
PROBE_AGENT_ID = agent_uuid(993278)
T0 = datetime(2026, 11, 20, 1, 0, tzinfo=UTC)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"agenda 分页真库契约需要 Postgres（backend/.env 的 DATABASE_URL）：{exc}")
    await _cleanup()
    yield
    await _cleanup()


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from agenda_item where agent_id = :aid"), {"aid": PROBE_AGENT_ID}
        )
        await session.execute(
            text("delete from note where agent_id = :aid"), {"aid": PROBE_AGENT_ID}
        )


def _note(seq: int, closed_at: datetime) -> NoteRow:
    return NoteRow(
        agent_id=PROBE_AGENT_ID,
        subject=f"probe-{seq}",
        claim=f"结论 {seq}",
        evidence="probe",
        as_of=closed_at,
        created_at=closed_at,
        confidence=0.6,
    )


def _agenda(
    *,
    seq: int,
    status: AgendaStatus,
    due_at: datetime,
    result_note_id: int | None = None,
) -> AgendaRow:
    return AgendaRow(
        agent_id=PROBE_AGENT_ID,
        kind="review",
        question=f"探针议程 {seq}",
        due_at=due_at,
        priority=2,
        status=status.value,
        result_note_id=result_note_id,
    )


async def _seed() -> dict[str, Any]:
    """12 条 done + 2 条 pending。

    故意让**收尾时间的倒序**与 `due_at` 的倒序相反：id 1 的 due 最老但收尾最晚。
    旧实现（due_at 升序 + limit）只会返回最老的 10 条，把最后收尾的 2 条截掉。
    """
    async with session_scope() as session:
        notes: list[NoteRow] = []
        for seq in range(1, 13):
            # 收尾时间：seq 越小越晚（seq=1 最新收尾）
            closed_at = T0 + timedelta(days=30 - seq)
            notes.append(_note(seq, closed_at))
        session.add_all(notes)
        await session.flush()
        note_ids = [note.id for note in notes]

        rows = [
            _agenda(
                seq=seq,
                status=AgendaStatus.DONE,
                # due 时间：seq 越小越早（与收尾时间相反）
                due_at=T0 + timedelta(days=seq),
                result_note_id=note_ids[seq - 1],
            )
            for seq in range(1, 13)
        ]
        # 没挂结论的 done：按 due_at 倒排兜底，due 设为最新，应排在最前
        rows.append(
            _agenda(
                seq=99,
                status=AgendaStatus.DONE,
                due_at=T0 + timedelta(days=60),
                result_note_id=None,
            )
        )
        rows += [
            _agenda(seq=101, status=AgendaStatus.PENDING, due_at=T0 + timedelta(days=40)),
            _agenda(seq=102, status=AgendaStatus.PENDING, due_at=T0 + timedelta(days=41)),
        ]
        session.add_all(rows)
        await session.flush()
        return {
            "done_questions": [row.question for row in rows if row.status == "done"],
        }


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_done_agenda_orders_by_closed_at_desc_and_total_ignores_limit(
    db: None,
) -> None:
    seeded = await _seed()
    done_count = len(seeded["done_questions"])  # 13 条 done

    async with session_scope() as session:
        repo = SqlAgentRepository(session)
        page = await repo.list_agenda(
            agent_id=PROBE_AGENT_ID, status=AgendaStatus.DONE, limit=10
        )
        total = await repo.count_agenda(
            agent_id=PROBE_AGENT_ID, status=AgendaStatus.DONE
        )
        pending = await repo.list_agenda(
            agent_id=PROBE_AGENT_ID, status=AgendaStatus.PENDING, limit=10
        )
        pending_total = await repo.count_agenda(
            agent_id=PROBE_AGENT_ID, status=AgendaStatus.PENDING
        )

    assert total == done_count
    assert pending_total == 2
    # 未结议程仍按 due_at 升序（最近到点的在前）
    assert [item.question for item in pending] == ["探针议程 101", "探针议程 102"]
    assert len(page) == 10
    # 收尾时间最晚的排最前：没结论的 99 按 due_at 兜底（T0+60）压过所有挂结论的
    assert [item.question for item in page][:3] == [
        "探针议程 99",
        "探针议程 1",
        "探针议程 2",
    ]
    # 旧实现会返回最老的 10 条（seq 3–12），最新收尾的两条（1、2）永远进不来
    assert "探针议程 1" in {item.question for item in page}
    assert "探针议程 12" not in {item.question for item in page}
