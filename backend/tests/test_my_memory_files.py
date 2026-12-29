"""Owner 记忆文件：清单仅元数据，单文件预览先验归属并校验路径。"""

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

        async def execute(self, owner_id, agent_id, *, include_deleted=True):
            calls.append(("owner", owner_id, agent_id))
            if not owned:
                raise NotFound("agent not owned", code="agent.not_owned")

    class ListMemoryFiles:
        def __init__(self, repo, *, digests=None, owner_user_id=None):
            self.digests = digests
            self.owner_user_id = owner_user_id

        async def execute(self, agent_id):
            calls.append(("list", agent_id))
            return {
                "items": [
                    {
                        "path": "MEMORY.md",
                        "content": "private body",
                        "sha256": "abc",
                        "size": 12,
                        "version": 3,
                        "updated_at": "2026-11-27T12:00:00+08:00",
                    }
                ],
                "count": 1,
                "total_size": 12,
            }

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
            "items": [
                {
                    "path": "MEMORY.md",
                    "sha256": "abc",
                    "size": 12,
                    "version": 3,
                    "updated_at": "2026-11-27T12:00:00+08:00",
                    "source": "server",
                }
            ],
            "count": 1,
            "total_size": 12,
        }


async def test_owner_preview_contract_and_path_isolation(monkeypatch):
    from dataclasses import replace
    from datetime import datetime

    import httpx

    from app.agent.domain.memory_files import MemoryFile, byte_size, sha256_of
    from app.identity.api.deps import require_user
    from app.main import app
    from app.shared.kernel.time import CN_TZ
    from tests.identity_fixtures import agent_uuid, user_uuid

    owner_id, other_id = user_uuid(5), agent_uuid(8)
    own_id = agent_uuid(7)
    calls = []
    paths = ["SOUL.md", "AGENTS.md", "MEMORY.md", "memory/研究/仓位.md"]
    files = {
        path: MemoryFile(
            agent_id=own_id,
            path=path,
            content=f"# {path}\n私有正文",
            sha256=sha256_of(f"# {path}\n私有正文"),
            version=3,
            size=byte_size(f"# {path}\n私有正文"),
            updated_at=datetime(2026, 12, 3, 14, 0, tzinfo=CN_TZ),
        )
        for path in paths
    }

    @asynccontextmanager
    async def scope():
        yield object()

    class GetMyAgent:
        def __init__(self, repo):
            pass

        async def execute(self, owner, agent_id, *, include_deleted=True):
            calls.append(("owner", owner, agent_id))
            if owner != owner_id or agent_id != own_id:
                raise NotFound("agent not owned", code="agent.not_owned")

    class Repo:
        async def get_memory_file(self, agent_id, path):
            calls.append(("read", agent_id, path))
            return files.get(path) if agent_id == own_id else None

    monkeypatch.setattr(user_routes, "session_scope", scope)
    monkeypatch.setattr(user_routes, "GetMyAgent", GetMyAgent)
    monkeypatch.setattr(user_routes, "SqlIdentityRepository", lambda session: session)
    monkeypatch.setattr(user_routes, "SqlAgentRepository", lambda session: Repo())
    monkeypatch.setitem(
        app.dependency_overrides,
        require_user,
        lambda: SimpleNamespace(user=SimpleNamespace(id=owner_id)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = f"/api/v1/my/agents/{own_id}/memory/file"
        for path in paths:
            calls.clear()
            response = await client.get(url, params={"path": path})
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert data["path"] == path and data["content"] == files[path].content
            assert data["version"] == 3 and data["source"] == "server"
            assert data["updated_at"] == "2026-12-03T14:00:00+08:00"
            assert calls == [("owner", owner_id, own_id), ("read", own_id, path)]
        # 最新快照按实际路径读取，不从清单的旧版本拼出正文。
        files["MEMORY.md"] = replace(files["MEMORY.md"], content="新快照", version=4)
        assert (await client.get(url, params={"path": "MEMORY.md"})).json()["data"]["version"] == 4
        for invalid in (
            "../SOUL.md",
            "memory/../../.env",
            "memory/.hidden.md",
            "outputs/note/a.md",
            "C:\\private.md",
            "memory/a.server.md",
        ):
            calls.clear()
            assert (await client.get(url, params={"path": invalid})).status_code == 422
            assert calls == [("owner", owner_id, own_id)]
        assert (await client.get(url)).status_code == 422
        missing = await client.get(url, params={"path": "memory/missing.md"})
        assert missing.status_code == 404
        assert missing.json()["data"]["code"] == "memory.not_found"
        calls.clear()
        denied = await client.get(
            f"/api/v1/my/agents/{other_id}/memory/file", params={"path": "SOUL.md"}
        )
        assert denied.status_code == 404 and "私有正文" not in denied.text
        assert calls == [("owner", owner_id, other_id)]
        # 未登录不能读取任何文件。
        app.dependency_overrides.pop(require_user)
        assert (await client.get(url, params={"path": "SOUL.md"})).status_code == 401
