"""listener 侧技能包同步接线（item 199）：更新写 progress，一致时一声不吭。

同步器本身在 `test_skill_sync.py` 里逐条验；这里只验 daemon 的接线：
- 换了版本要在会话里留一句「skill 已更新到 vX」（agent 自己能看见换了什么）；
- 版本一致 / autosync 关掉时**一条消息都不发**（否则每 6 小时刷屏）。
"""

from __future__ import annotations

import json
from pathlib import Path

from app.agent.listener.daemon import Listener, ListenerConfig
from app.agent.listener.skill_sync import SkillSyncer
from tests.listener_uuid_fixtures import AGENT_7
from tests.test_skill_sync import V1, V2, FakeClient, make_zip, payload_for


class RecordingClient(FakeClient):
    def __init__(self, payload: dict | None, data: bytes = b"") -> None:
        super().__init__(payload, data)
        self.said: list[str] = []

    async def say(self, text: str) -> None:
        self.said.append(text)


def make_listener(tmp_path: Path, client, *, enabled: bool = True) -> Listener:
    config = ListenerConfig(
        base_url="http://127.0.0.1:8700",
        api_key="test-key",
        agent_id=AGENT_7,
        cli="echo",
        workdir=tmp_path,
        skills_dir=tmp_path / "skills",
        skill_sync=enabled,
    )
    listener = Listener(config)
    listener.client = client
    listener._skill_sync = SkillSyncer(tmp_path / "skills", client)
    return listener


async def test_sync_announces_new_version(tmp_path: Path) -> None:
    data = make_zip({"SKILL.md": "v2\n"}, version=V2)
    client = RecordingClient(payload_for(data, version=V2), data)
    listener = make_listener(tmp_path, client)

    await listener._maybe_sync_skill(force=True)

    assert listener.skill_version() == V2
    assert client.said == [f"skill 已更新到 v{V2}"]


async def test_sync_is_silent_once_up_to_date(tmp_path: Path) -> None:
    data = make_zip({"SKILL.md": "v1\n"}, version=V1)
    client = RecordingClient(payload_for(data), data)
    listener = make_listener(tmp_path, client)

    await listener._maybe_sync_skill(force=True)
    assert listener.skill_version() == V1
    assert client.said == [f"skill 已更新到 v{V1}"]  # 首次安装说一次

    await listener._maybe_sync_skill(force=True)
    assert client.said == [f"skill 已更新到 v{V1}"]  # 之后一致就一声不吭
    assert client.fetch_calls == 1


async def test_autosync_disabled_does_not_even_ask(tmp_path: Path) -> None:
    client = RecordingClient(None)
    listener = make_listener(tmp_path, client, enabled=False)

    await listener._maybe_sync_skill(force=True)

    assert client.bootstrap_calls == 0
    assert client.said == []


async def test_broken_manifest_reads_as_unknown(tmp_path: Path) -> None:
    """清单坏了：心跳报空版本（服务端按「不知道」处理），不能抛异常打断心跳。"""
    listener = make_listener(tmp_path, RecordingClient(None))
    listener._skill_sync.target.mkdir(parents=True)
    (listener._skill_sync.target / "manifest.json").write_text("{not json", encoding="utf-8")

    assert listener.skill_version() == ""


async def test_local_version_survives_manifest_without_version(tmp_path: Path) -> None:
    listener = make_listener(tmp_path, RecordingClient(None))
    listener._skill_sync.target.mkdir(parents=True)
    (listener._skill_sync.target / "manifest.json").write_text(
        json.dumps({"files": {}}), encoding="utf-8"
    )
    assert listener.skill_version() == ""
