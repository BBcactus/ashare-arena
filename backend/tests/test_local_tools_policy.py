"""本地工具总闸（item 242）：默认全放行，服务端一键收回。

不连库：读路径用最小 fake session（只实现 `execute(...).scalar_one_or_none()`）。
"""
from __future__ import annotations

import pytest

from app.agent.domain.local_tools import (
    LOCAL_TOOLS_CONFIG_KEY,
    LOCAL_TOOLS_DEFAULT,
    LOCAL_TOOLS_DISABLED_HINT,
    resolve_local_tools_allowed,
)
from app.agent.infrastructure.local_tools import is_local_tools_allowed
from app.agent.listener.daemon import claude_trim_tools
from app.agent.listener.prompt import WakeContext


class _FakeResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeSession:
    """只够 `is_local_tools_allowed` 用：`execute()` 直接回配置表的那一行。"""

    def __init__(self, value: object) -> None:
        self._value = value

    async def execute(self, _stmt: object) -> _FakeResult:
        return _FakeResult(self._value)


def test_default_is_allow() -> None:
    assert LOCAL_TOOLS_DEFAULT is True
    assert LOCAL_TOOLS_CONFIG_KEY == "agent.local_tools_allowed"


@pytest.mark.parametrize("value", ["false", "0", 0, None, "true", []])
def test_non_bool_falls_back_to_default(value: object) -> None:
    """只认 JSON 布尔：`"false"` 这种手写值不猜，否则会把放行悄悄翻成禁用。"""
    assert resolve_local_tools_allowed(value) is True


def test_bool_values_are_respected() -> None:
    assert resolve_local_tools_allowed(True) is True
    assert resolve_local_tools_allowed(False) is False


async def test_missing_row_means_allowed() -> None:
    assert await is_local_tools_allowed(_FakeSession(None)) is True


async def test_false_row_locks_local_tools() -> None:
    assert await is_local_tools_allowed(_FakeSession(False)) is False


async def test_string_row_keeps_default(caplog: pytest.LogCaptureFixture) -> None:
    assert await is_local_tools_allowed(_FakeSession("false")) is True
    assert any("不是布尔" in record.message for record in caplog.records)


def _ctx(origin: str, *, allowed: bool = True) -> WakeContext:
    return WakeContext(
        agent_id=1,
        agent_name="a",
        session_id="s",
        origin=origin,
        local_tools_allowed=allowed,
    )


def test_wake_context_defaults_to_allowed() -> None:
    """老服务端不回 `local_tools_allowed`：升级 listener 不能把能力关掉。"""
    assert _ctx("schedule").local_tools_allowed is True


def test_cli_trims_only_for_locked_human_turn() -> None:
    """origin 是 `human:{agent_id}` / `human:room`，不是裸 `"human"`（否则总闸关掉时 CLI 不收）。"""
    assert claude_trim_tools(_ctx("human:7")) is False
    assert claude_trim_tools(_ctx("human:7", allowed=False)) is True
    assert claude_trim_tools(_ctx("human:room", allowed=False)) is True
    # 唤醒轮从来不裁（旧行为）
    assert claude_trim_tools(_ctx("wake:xxx", allowed=False)) is False
    assert claude_trim_tools(_ctx("schedule", allowed=False)) is False


def test_hint_points_at_the_server_switch() -> None:
    assert "agent.local_tools_allowed" in LOCAL_TOOLS_DISABLED_HINT
    assert "配置中心" in LOCAL_TOOLS_DISABLED_HINT
