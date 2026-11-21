"""在线状态（切片 3）：心跳落 last_seen_at，90 秒 TTL 判在线。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.agent.listener import CAPABILITIES, __version__
from app.identity.application.presence import ONLINE_TTL_SECONDS, heartbeat, is_online, presence_map
from app.shared.kernel.time import now_utc


class FakeRepo:
    def __init__(self) -> None:
        self.seen: dict[int, object] = {}
        self.commits = 0
        self.version: str = ""
        self.capabilities: list[str] | None = None

    async def touch_channel(self, agent_id, *, kind, endpoint="", now=None, version="", capabilities=None):
        self.seen[agent_id] = now
        self.version = version
        self.capabilities = capabilities

    async def list_channels(self, agent_ids, *, kind):
        # 真实仓储返回通道行（有 last_seen_at / listener_version / capabilities 属性）
        return {
            a: SimpleNamespace(last_seen_at=self.seen[a], listener_version=self.version, capabilities=self.capabilities)
            for a in agent_ids
            if a in self.seen
        }

    async def commit(self) -> None:
        self.commits += 1


async def test_heartbeat_marks_online_and_commits() -> None:
    repo = FakeRepo()
    payload = await heartbeat(repo, agent_id=3)
    assert payload["online"] is True
    assert payload["agent_id"] == 3
    assert repo.commits == 1
    assert payload["latest_version"] == __version__


async def test_heartbeat_reports_version_and_capabilities() -> None:
    repo = FakeRepo()
    payload = await heartbeat(
        repo, agent_id=3, version="0.0.1", capabilities=["turn_stream"]
    )
    assert repo.version == "0.0.1"
    assert repo.capabilities == ["turn_stream"]
    assert payload["outdated"] is True
    assert set(payload["server_capabilities"]) == set(CAPABILITIES)


async def test_heartbeat_without_version_is_not_outdated() -> None:
    repo = FakeRepo()
    payload = await heartbeat(repo, agent_id=3)
    assert payload["outdated"] is False


async def test_online_expires_after_ttl() -> None:
    at = now_utc()
    assert is_online(at, now=at)
    assert is_online(at, now=at + timedelta(seconds=ONLINE_TTL_SECONDS))
    assert not is_online(at, now=at + timedelta(seconds=ONLINE_TTL_SECONDS + 1))
    assert not is_online(None, now=at)


async def test_presence_map_flags_missing_as_offline() -> None:
    repo = FakeRepo()
    await heartbeat(repo, agent_id=1)
    mapping = await presence_map(repo, [1, 2])
    assert mapping[1]["online"] is True
    # 没连过的 agent 仍是显式 offline，只是多了版本/能力字段（前端据此显示「未安装」）
    assert mapping[2]["online"] is False
    assert mapping[2]["last_seen_at"] is None
    assert mapping[2]["listener_version"] is None
