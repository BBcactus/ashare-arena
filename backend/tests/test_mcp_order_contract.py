"""MCP 下单工具 ↔ REST 下单契约（切片：auto_level 真正生效）。

MCP 工具是 agent 唯一的交易入口，它拼的 body 必须能被 `PlaceOrderBody` 收下：
字段名错一个（例如曾经的 `quantity` vs `qty`）agent 就会 422，且只能看到 gap。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server
from app.trading.api.routes import PlaceOrderBody


async def test_order_place_body_is_accepted_by_rest_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["method"] = method
        captured["path"] = path
        captured["json"] = kwargs["json"]
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await mcp_server.order_place(
        code="600000", side="buy", price=10.0, qty=100, reason="测试", confirmed=True
    )

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/order"
    body = PlaceOrderBody(**captured["json"])  # 字段名/类型不匹配这里就炸
    assert body.qty == 100
    assert body.confirmed is True


async def test_order_place_confirmed_defaults_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """L1 agent 不显式确认时后端能看到 confirmed=False（从而拒单），而不是字段缺失。"""
    captured: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs["json"])
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await mcp_server.order_place(code="600000", side="buy", price=10.0, qty=100, reason="测试")
    assert captured["confirmed"] is False