"""服务端会话策略读写：脏值收口、有效值、能力三态（不推断原生记忆）。"""
from __future__ import annotations

from uuid import UUID, uuid4

from app.agent.application.session_settings import (
    GetSessionPolicy,
    SetSessionPolicy,
    normalize_policy,
)


class FakeRepo:
    def __init__(self, *, policy=None, enabled: bool = True, last_switch=None) -> None:
        self.policy = policy or {}
        self.enabled = enabled
        self.last_switch = last_switch
        self.writes: list[dict] = []

    async def get_session_settings(self, *, agent_id: UUID) -> dict:
        return {
            "policy": self.policy,
            "reuse_enabled": self.enabled,
            "last_switch": self.last_switch,
        }

    async def set_session_policy(self, *, agent_id: UUID, policy: dict) -> None:
        self.writes.append(policy)
        self.policy = policy


def test_normalize_policy_clamps_and_safe_defaults() -> None:
    assert normalize_policy({"mode": "idle", "idle_minutes": 0})["mode"] == "continuous"
    assert normalize_policy({"mode": "whenever", "idle_minutes": -3}) == {
        "mode": "continuous",
        "idle_minutes": 0,
        "rotate_tokens": 200_000_000,
        "handoff_turns": 8,
    }
    assert normalize_policy({"mode": "idle", "idle_minutes": 10**9})["idle_minutes"] == 7 * 24 * 60
    assert normalize_policy({"rotate_tokens": 10**12})["rotate_tokens"] == 1_000_000_000
    assert normalize_policy({"handoff_turns": 999})["handoff_turns"] == 50


async def test_get_policy_reports_capabilities_without_inferring_native_memory() -> None:
    repo = FakeRepo(
        policy={"mode": "daily"},
        enabled=False,
        last_switch={"transport": "acp", "reason": "每日重建"},
    )
    fact = await GetSessionPolicy(repo).execute(
        agent_id=uuid4(),
        cli="dsh",
        observed={
            "transport": "acp",
            "resume_supported": True,
            "resume_method": "session/resume",
        },
    )

    assert fact["effective"]["mode_label"] == "每日重建"
    assert fact["effective"]["reuse_enabled"] is False
    # 缺省策略不能把自动轮换/交接卡关掉：默认值与 listener 的 env 默认一致
    assert fact["policy"]["rotate_tokens"] == 200_000_000
    assert fact["policy"]["handoff_turns"] == 8
    assert fact["supported"] is True
    caps = fact["capabilities"]
    assert caps["session_recovery"] == {
        "supported": "supported",
        "enabled": "disabled",
        "observed_transport": "acp",
        "resume_method": "session/resume",
        "reason": "",
    }
    # 不是从 cli 名字推断原生记忆：没有适配器事实就三态里的 unknown
    assert caps["native_memory"]["supported"] == "unknown"
    assert caps["native_memory"]["enabled"] == "unknown"

    # 没有传输层上报时不能按 cli 名字判 supported/unsupported：只能是 unknown。
    no_report = await GetSessionPolicy(repo).execute(agent_id=uuid4(), cli="claude")
    assert no_report["supported"] is False
    recovery = no_report["capabilities"]["session_recovery"]
    assert recovery["supported"] == "unknown"
    assert recovery["observed_transport"] == "acp"
    assert recovery["resume_method"] == ""
    assert "不能按执行端名称推断" in recovery["reason"]

    # 握手明确不支持时才是 unsupported；未知 cli 与 cli 无关，只要事实为真同样 supported。
    unsupported = await GetSessionPolicy(repo).execute(
        agent_id=uuid4(),
        cli="dsh",
        observed={
            "transport": "acp",
            "resume_supported": False,
            "resume_method": "",
        },
    )
    assert unsupported["supported"] is False
    assert unsupported["capabilities"]["session_recovery"]["supported"] == "unsupported"
    assert "握手未声明" in unsupported["capabilities"]["session_recovery"]["reason"]

    other_cli = await GetSessionPolicy(repo).execute(
        agent_id=uuid4(),
        cli="future-provider",
        observed={
            "transport": "acp",
            "resume_supported": True,
            "resume_method": "session/load",
        },
    )
    assert other_cli["supported"] is True
    assert other_cli["capabilities"]["session_recovery"]["resume_method"] == "session/load"

    unknown = await GetSessionPolicy(repo).execute(agent_id=uuid4(), cli=None)
    assert unknown["capabilities"]["session_recovery"]["supported"] == "unknown"


async def test_set_policy_persists_normalized_value_and_keeps_reuse_switch() -> None:
    repo = FakeRepo(enabled=False)
    fact = await SetSessionPolicy(repo).execute(
        agent_id=uuid4(),
        payload={"mode": "idle", "idle_minutes": 90, "handoff_turns": 3},
    )

    assert repo.writes == [
        {
            "mode": "idle",
            "idle_minutes": 90,
            "rotate_tokens": 200_000_000,
            "handoff_turns": 3,
        }
    ]
    assert fact["effective"]["mode_label"] == "空闲后重建"
    assert fact["effective"]["reuse_enabled"] is False
    assert "下一轮" in fact["message"]
