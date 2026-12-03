from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.agent.infrastructure.owner_watch_repository import OwnerWatchRepository
from app.shared.infra.db import get_session_factory
from app.shared.kernel.errors import Conflict, Forbidden, NotFound


@pytest.mark.asyncio(loop_scope="session")
async def test_personal_watch_is_independent_editable_reassignable_and_scoped():
    owner, other, agent, foreign_agent = uuid4(), uuid4(), uuid4(), uuid4()
    async with get_session_factory()() as session:
        repo = OwnerWatchRepository(
            session, owner, [SimpleNamespace(id=agent, name="测试agent", deleted_at=None)]
        )
        outsider = OwnerWatchRepository(session, other, [])
        try:
            item = await repo.add(
                {
                    "code": "600000",
                    "name": "测试股票",
                    "note": "",
                    "conditions": [],
                    "on_trigger": "every",
                    "add_price": Decimal("10.0000"),
                }
            )
            item_id = item["id"]
            assert item["agent_id"] is None
            assert len(await repo.personal_items()) == 1
            assert await outsider.personal_items() == []
            with pytest.raises(NotFound):
                await outsider.patch(item_id, {"note": "不允许"})
            with pytest.raises(NotFound):
                await repo.patch(item_id, {"agent_id": foreign_agent})
            updated = await repo.patch(item_id, {"note": "表格编辑", "agent_id": agent})
            assert updated["note"] == "表格编辑" and updated["agent_name"] == "测试agent"
            assert await repo.personal_items() == []
            assert updated["add_price"] == "10.0000"
            back = await repo.patch(item_id, {"agent_id": None})
            assert back["agent_id"] is None
            with pytest.raises(Conflict):
                await repo.add({"code": "600000", "name": "重复"})
            with pytest.raises(NotFound):
                await outsider.remove(item_id)
            await repo.remove(item_id)
            assert await repo.personal_items() == []
        finally:
            await session.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_created_watch_is_read_only_to_owner():
    from app.agent.infrastructure.models import WatchItem

    owner, agent = uuid4(), uuid4()
    async with get_session_factory()() as session:
        try:
            row = WatchItem(agent_id=agent, code="600000", source="agent", note="agent判断")
            session.add(row)
            await session.flush()
            repo = OwnerWatchRepository(
                session, owner, [SimpleNamespace(id=agent, name="agent", deleted_at=None)]
            )
            for changes in ({"note": "修改"}, {"agent_id": None}, {"agent_id": agent}):
                with pytest.raises(Forbidden, match="只读"):
                    await repo.patch(row.id, changes)
            with pytest.raises(Forbidden, match="只读"):
                await repo.remove(row.id)
            assert row.note == "agent判断" and row.source == "agent" and row.agent_id == agent
        finally:
            await session.rollback()
