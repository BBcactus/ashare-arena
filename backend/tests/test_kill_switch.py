"""全局紧急停止（kill_switch）单测：翻转语义、事件、拒单码。

口径 `docs/risk-control.md` §五：人工置位 → 停止一切自动下单 → 人工解除。
「重复置位不重复投事件」是为了防人手抖点两下刷出两条 P0 唤醒。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.shared.events.domain.catalog import severity_of
from app.shared.kernel.errors import Frozen
from app.shared.kernel.time import CN_TZ
from app.trading.application.kill_switch import (
    EVENT_KILL_SWITCH,
    ensure_not_killed,
    read_switch,
    set_switch,
)
from app.trading.domain.kill_switch import (
    CODE_KILL_SWITCH,
    KEY_KILL_SWITCH,
    KillSwitch,
    from_value,
    to_value,
)

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)


class FakeRepo:
    def __init__(self) -> None:
        self.switch = KillSwitch()
        self.events: list = []
        self.saved: list = []

    async def get_kill_switch(self):
        return self.switch

    async def set_kill_switch(self, switch, *, by: str, now):
        self.switch = switch
        self.saved.append((switch, by, now))
        return switch

    async def emit(self, event) -> bool:
        self.events.append(event)
        return True


def test_value_round_trip():
    switch = KillSwitch(enabled=True, by="owner:dev", reason="演练", since=NOW)
    assert from_value(to_value(switch)) == switch


@pytest.mark.parametrize("value", [None, {}, "garbage", {"enabled": False}])
def test_dirty_value_means_disabled(value):
    """脏值宁可不冻——误冻比漏冻更容易让整场比赛停摆。"""
    assert from_value(value).enabled is False


@pytest.mark.asyncio
async def test_engage_publishes_p0_once():
    repo = FakeRepo()
    switch, changed = await set_switch(
        repo, enabled=True, by="owner:dev", reason="演练", now=NOW
    )
    assert changed is True
    assert switch.enabled is True
    assert switch.since == NOW

    [event] = repo.events
    assert event.type == EVENT_KILL_SWITCH
    assert severity_of(event.type) == 0  # P0：必须唤醒所有人，不能被预算裁掉
    assert event.payload["enabled"] is True
    assert event.payload["reason"] == "演练"
    assert event.origin == "human:owner:dev"
    assert event.dedupe_key == f"kill:{NOW.isoformat()}"

    # 再点一次「置位」：状态没变，不重复投事件
    _, again = await set_switch(repo, enabled=True, by="owner:dev", now=NOW)
    assert again is False
    assert len(repo.events) == 1


@pytest.mark.asyncio
async def test_release_publishes_too():
    repo = FakeRepo()
    await set_switch(repo, enabled=True, by="owner:dev", now=NOW)
    switch, changed = await set_switch(
        repo, enabled=False, by="owner:dev", reason="事故已处理", now=NOW
    )
    assert changed is True
    assert switch.enabled is False
    assert [e.payload["enabled"] for e in repo.events] == [True, False]
    assert "解除" in repo.events[-1].payload["hint"]


@pytest.mark.asyncio
async def test_ensure_not_killed_raises_with_detail():
    repo = FakeRepo()
    await ensure_not_killed(repo)  # 未置位：放行

    repo.switch = KillSwitch(enabled=True, by="owner:main", reason="演练", since=NOW)
    with pytest.raises(Frozen) as excinfo:
        await ensure_not_killed(repo)
    exc = excinfo.value
    assert exc.code == CODE_KILL_SWITCH
    assert exc.http_status == 503
    assert exc.detail["by"] == "owner:main"
    assert exc.detail["since"] == NOW.isoformat()


@pytest.mark.asyncio
async def test_read_switch_returns_stored_value():
    repo = FakeRepo()
    repo.switch = KillSwitch(enabled=True, by="owner:dev", reason="x")
    assert (await read_switch(repo)).reason == "x"


def test_storage_key_is_documented_one():
    """存 config 表的一行；改 key 等于让已有部署的开关状态失联，所以钉住。"""
    assert KEY_KILL_SWITCH == "risk.kill_switch"
