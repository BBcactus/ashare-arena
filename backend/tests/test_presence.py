"""在线状态（切片 3）：心跳落 last_seen_at，90 秒 TTL 判在线。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.agent.listener import CAPABILITIES, __version__
from app.identity.application.presence import (
    ONLINE_TTL_SECONDS,
    _claimers,
    heartbeat,
    is_online,
    listener_capability_gap,
    note_claim_listener,
    presence_map,
)
from app.shared.kernel.time import now_utc


class FakeRepo:
    def __init__(self) -> None:
        self.seen: dict[int, object] = {}
        self.commits = 0
        self.version: str = ""
        self.capabilities: list[str] | None = None
        self.skill_version: str = ""

    async def touch_channel(
        self,
        agent_id,
        *,
        kind,
        endpoint="",
        now=None,
        version="",
        capabilities=None,
        skill_version="",
    ):
        self.seen[agent_id] = now
        self.version = version
        self.capabilities = capabilities
        self.skill_version = skill_version

    async def list_channels(self, agent_ids, *, kind):
        # 真实仓储返回通道行（有 last_seen_at / listener_version / capabilities 属性）
        return {
            a: SimpleNamespace(
                last_seen_at=self.seen[a],
                listener_version=self.version,
                capabilities=self.capabilities,
                skill_version=self.skill_version or None,
            )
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


async def test_previous_release_is_outdated_after_bump() -> None:
    """1.2.0 的机器接到 1.2.1 服务端心跳应答时，必须被判为可更新。

    更新通道就靠心跳里的 `outdated` 与 `latest_version`：版本 bump 后若不触发，
    自动更新等于没接上，owner 只能手工换包。
    """
    repo = FakeRepo()
    payload = await heartbeat(
        repo, agent_id=3, version="1.2.0", capabilities=list(CAPABILITIES)
    )
    assert payload["latest_version"] == __version__
    assert payload["outdated"] is True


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


# ------------------------------------------------ 认领方能力：静默降级要留痕（item 183）


async def test_listener_capability_gap_is_none_for_current_version() -> None:
    repo = FakeRepo()
    await heartbeat(repo, agent_id=3, version=__version__, capabilities=list(CAPABILITIES))
    assert await listener_capability_gap(repo, agent_id=3) is None


async def test_listener_capability_gap_reports_missing_token_usage() -> None:
    """0.4.0 及更早的包报不出 token 用量：服务端只能记 token_measured=false + 估算。"""
    repo = FakeRepo()
    old = [item for item in CAPABILITIES if item != "token_usage"]
    await heartbeat(repo, agent_id=3, version="0.4.0", capabilities=old)

    assert await listener_capability_gap(repo, agent_id=3) == ("0.4.0", ["token_usage"])


async def test_listener_capability_gap_ignores_agent_without_channel() -> None:
    """老 listener 不心跳：没有通道行就没有版本可比，不该刷一条假告警。"""
    assert await listener_capability_gap(FakeRepo(), agent_id=9) is None


# ------------------------------------------------ 技能包版本：落后可见（item 199）


async def test_heartbeat_reports_skill_version_and_outdated() -> None:
    from app.identity.application.skill_package import current_skill_version

    repo = FakeRepo()
    payload = await heartbeat(repo, agent_id=3, skill_version="0.6.0.deadbeef")
    assert repo.skill_version == "0.6.0.deadbeef"
    assert payload["latest_skill_version"] == current_skill_version()
    assert payload["skill_outdated"] is True


async def test_heartbeat_without_skill_version_is_unknown_not_outdated() -> None:
    """老 listener 不报 skill 版本：按「不知道」处理，别把不知道判成落后。"""
    repo = FakeRepo()
    payload = await heartbeat(repo, agent_id=3)
    assert payload["skill_outdated"] is False
    mapping = await presence_map(repo, [3])
    assert mapping[3]["skill_version"] is None
    assert mapping[3]["skill_outdated"] is False


async def test_presence_map_marks_skill_up_to_date() -> None:
    from app.identity.application.skill_package import current_skill_version

    repo = FakeRepo()
    await heartbeat(repo, agent_id=3, skill_version=current_skill_version())
    mapping = await presence_map(repo, [3])
    assert mapping[3]["skill_version"] == current_skill_version()
    assert mapping[3]["skill_outdated"] is False
    assert mapping[3]["latest_skill_version"] == current_skill_version()


def test_note_claim_listener_reports_dual_runners() -> None:
    """同一个 agent 被两个 listener 进程同时认领 = 双跑（item 183 的现场）。"""
    _claimers.clear()
    try:
        assert note_claim_listener(3, "pid100", now=1000.0) == []
        assert note_claim_listener(3, "pid100", now=1001.0) == []  # 同一个进程反复轮询不算双跑
        assert note_claim_listener(3, "pid200", now=1002.0) == ["pid100"]
        assert note_claim_listener(4, "pid300", now=1003.0) == []  # 别的 agent 互不影响
    finally:
        _claimers.clear()


def test_note_claim_listener_forgets_stale_processes() -> None:
    """窗口外的老进程不再算在场：否则一次重启会永久刷告警。"""
    _claimers.clear()
    try:
        note_claim_listener(3, "pid100", now=1000.0)
        assert note_claim_listener(3, "pid200", now=1000.0 + 301.0) == []
    finally:
        _claimers.clear()
