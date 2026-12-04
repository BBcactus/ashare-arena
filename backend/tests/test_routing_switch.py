"""路由模式开关与逐次择一端口（后台切源 / 保持自动转移）。"""
from __future__ import annotations

import pytest

from app.marketdata.infrastructure.routing_switch import (
    MODES,
    RoutingModeSwitch,
    SwitchablePort,
)


class _Async:
    def __init__(self, label: str) -> None:
        self.label = label
        self.calls = 0

    async def ping(self, value: int = 0) -> str:
        self.calls += 1
        return f"{self.label}:{value}"

    @property
    def name(self) -> str:
        return self.label


def test_switch_defaults_missing_env_to_legacy() -> None:
    assert MODES == ("legacy", "routed")
    assert RoutingModeSwitch().mode == "legacy"
    assert RoutingModeSwitch("no_such_mode").mode == "legacy"


def test_set_rejects_unknown_and_flips_flag() -> None:
    switch = RoutingModeSwitch("legacy")
    switch.set("routed")
    assert switch.routed is True
    switch.set("legacy")
    assert switch.routed is False
    with pytest.raises(ValueError):
        switch.set("auto")


@pytest.mark.asyncio
async def test_switchable_port_picks_implementation_per_call() -> None:
    switch = RoutingModeSwitch("legacy")
    legacy, routed = _Async("legacy"), _Async("routed")
    port = SwitchablePort("quote", switch, legacy, routed)
    assert await port.ping(1) == "legacy:1"
    switch.set("routed")
    assert await port.ping(2) == "routed:2"
    switch.set("legacy")
    assert await port.ping(3) == "legacy:3"
    assert (legacy.calls, routed.calls) == (2, 1)
    # 非方法属性仍取 legacy 一侧（两套实现协议一致）
    assert port.name == "legacy"


@pytest.mark.asyncio
async def test_switchable_port_without_routed_side_always_legacy() -> None:
    switch = RoutingModeSwitch("routed")
    legacy = _Async("legacy")
    port = SwitchablePort("minute", switch, legacy, None)
    assert await port.ping() == "legacy:0"
    with pytest.raises(AttributeError):
        port.missing  # type: ignore[attr-defined]
