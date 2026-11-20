"""在线状态（切片 3）：心跳落 last_seen_at，90 秒 TTL 判在线。"""

from __future__ import annotations

from datetime import timedelta

from app.identity.application.presence import ONLINE_TTL_SECONDS, heartbeat, is_online, presence_map
from app.shared.kernel.time import now_utc


class FakeRepo:
    def __init__(self) -> None:
        self.seen: dict[int, object] = {}
        self.commits = 0

    async def touch_channel(self, agent_id, *, kind, endpoint="", now=None):
        self.seen[agent_id] = now

    async def list_channels(self, agent_ids, *, kind):
        return {a: self.seen[a] for a in agent_ids if a in self.seen}

    async def commit(self) -> None:
        self.commits += 1


async def test_heartbeat_marks_online_and_commits() -> None:
    repo = FakeRepo()
    payload = await heartbeat(repo, agent_id=3)
    assert payload["online"] is True
    assert payload["agent_id"] == 3
    assert repo.commits == 1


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
    assert mapping[2] == {"online": False, "last_seen_at": None}
