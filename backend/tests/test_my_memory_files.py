"""Owner 记忆文件只读清单：先验归属、只回元数据、保留原 agent 接口。"""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.identity.api import user_routes
from app.shared.kernel.errors import NotFound


@pytest.mark.parametrize("owned", [True, False])
async def test_owner_memory_files_checks_ownership_before_listing(monkeypatch, owned):
    calls = []

    @asynccontextmanager
    async def session_scope():
        yield object()

    class GetMyAgent:
        def __init__(self, repo):
            pass

        async def execute(self, owner_id, agent_id):
            calls.append(("owner", owner_id, agent_id))
            if not owned:
                raise NotFound("agent not owned", code="agent.not_owned")

    class ListMemoryFiles:
        def __init__(self, repo):
            pass

        async def execute(self, agent_id):
            calls.append(("list", agent_id))
            return {"items": [{"path": "MEMORY.md", "content": "private body",
                               "sha256": "abc", "size": 12, "version": 3,
                               "updated_at": "2026-11-27T12:00:00+08:00"}],
                    "count": 1, "total_size": 12}

    monkeypatch.setattr(user_routes, "session_scope", session_scope)
    monkeypatch.setattr(user_routes, "GetMyAgent", GetMyAgent)
    monkeypatch.setattr(user_routes, "ListMemoryFiles", ListMemoryFiles)
    monkeypatch.setattr(user_routes, "SqlIdentityRepository", lambda session: session)
    monkeypatch.setattr(user_routes, "SqlAgentRepository", lambda session: session)
    user = SimpleNamespace(user=SimpleNamespace(id=5))
    if not owned:
        with pytest.raises(NotFound):
            await user_routes.my_agent_memory_files(user, 7)
        assert calls == [("owner", 5, 7)]
    else:
        result = await user_routes.my_agent_memory_files(user, 7)
        assert calls == [("owner", 5, 7), ("list", 7)]
        assert result["data"] == {
            "items": [{"path": "MEMORY.md", "sha256": "abc", "size": 12,
                       "version": 3, "updated_at": "2026-11-27T12:00:00+08:00",
                       "source": "server"}],
            "count": 1, "total_size": 12,
        }
