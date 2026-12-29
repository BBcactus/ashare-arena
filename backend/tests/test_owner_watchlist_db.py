from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.agent.infrastructure.models import WatchItem as WatchItemRow
from app.agent.infrastructure.owner_watch_repository import OwnerWatchRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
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


@pytest.mark.asyncio(loop_scope="session")
async def test_personal_watch_hides_expired_and_replaces_expired_duplicate():
    owner = uuid4()
    code = f"9{uuid4().int % 100000:05d}"
    now = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    fields = {
        "code": code,
        "name": "过期自选",
        "expires_at": now - timedelta(hours=1),
    }
    async with get_session_factory()() as session:
        repo = OwnerWatchRepository(session, owner, [])
        try:
            old = await repo.add(fields, now=now)
            assert await repo.personal_items(at=now) == []
            history = await repo.personal_items(include_expired=True, at=now)
            assert [row["code"] for row in history] == [code]
            # 过期前一小时仍是活跃项：默认可见、同码再添加视为重复
            assert [row["code"] for row in await repo.personal_items(at=now - timedelta(hours=2))] == [code]
            with pytest.raises(Conflict, match="我的自选"):
                await repo.add(fields, now=now - timedelta(hours=2))
            # 过期后同码重建：删除旧行释放唯一索引，返回新 id
            fresh = await repo.add(
                {"code": code, "name": "重新加入", "expires_at": None}, now=now
            )
            assert fresh["id"] != old["id"]
            rows = await repo.personal_items(at=now)
            assert [row["id"] for row in rows] == [fresh["id"]]
            assert [
                row["id"] for row in await repo.personal_items(include_expired=True, at=now)
            ] == [fresh["id"]]
        finally:
            await session.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_delete_expired_watch_items_includes_agent_and_personal_rows():
    owner, agent = uuid4(), uuid4()
    cutoff = datetime(2000, 1, 1, tzinfo=UTC)
    old = datetime(1999, 12, 31, tzinfo=UTC)
    recent = datetime(2000, 6, 1, tzinfo=UTC)
    future = datetime(2030, 1, 1, tzinfo=UTC)
    rows = [
        WatchItemRow(owner_user_id=owner, code="900001", expires_at=old),
        WatchItemRow(agent_id=agent, code="900002", source="agent", expires_at=old),
        WatchItemRow(owner_user_id=owner, code="900003", expires_at=recent),
        WatchItemRow(owner_user_id=owner, code="900004", expires_at=None),
        WatchItemRow(agent_id=agent, code="900005", source="agent", expires_at=future),
    ]
    async with get_session_factory()() as session:
        repo = SqlAgentRepository(session)
        try:
            session.add_all(rows)
            await session.flush()
            ids = [row.id for row in rows]
            deleted = await repo.delete_expired_watch_items(cutoff=cutoff)
            assert deleted >= 2
            left = (
                await session.execute(
                    select(WatchItemRow.id).where(WatchItemRow.id.in_(ids))
                )
            ).scalars().all()
            assert sorted(left) == sorted(ids[2:])
        finally:
            await session.rollback()
