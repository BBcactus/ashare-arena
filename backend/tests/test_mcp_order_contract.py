"""MCP 下单工具 ↔ REST 下单契约（切片：auto_level 真正生效）。

MCP 工具是 agent 唯一的交易入口，它拼的 body 必须能被 `PlaceOrderBody` 收下：
字段名错一个（例如曾经的 `quantity` vs `qty`）agent 就会 422，且只能看到 gap。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server
from app.trading.api.routes import PlaceOrderBody
from tests.identity_fixtures import account_uuid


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

# ------------------------------------------------- 账户维度（item 159）

TRADING_PATHS: dict[str, tuple[str, dict[str, Any]]] = {
    "account_query": ("/api/v1/portfolio/account", {}),
    "position_query": ("/api/v1/portfolio/position", {}),
    "order_query": ("/api/v1/portfolio/order", {}),
    "order_query[trades]": ("/api/v1/portfolio/trade", {"kind": "trades"}),
}


@pytest.mark.parametrize(("case", "path_and_kwargs"), sorted(TRADING_PATHS.items()))
async def test_account_id_is_passed_as_query_param(
    monkeypatch: pytest.MonkeyPatch, case: str, path_and_kwargs: tuple[str, dict[str, Any]]
) -> None:
    """账户类工具都要把 `account_id` 透传到 REST（否则 agent 指定了也白指定）。"""
    tool, _, _ = case.partition("[")
    path, extra = path_and_kwargs
    captured: dict[str, Any] = {}

    async def fake_request(method: str, real_path: str, **kwargs: Any) -> dict[str, Any]:
        captured["method"] = method
        captured["path"] = real_path
        captured["params"] = kwargs.get("params")
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await getattr(mcp_server, tool)(account_id=account_uuid(17), **extra)

    assert captured["method"] == "GET"
    assert captured["path"] == path
    assert captured["params"] == {"account_id": account_uuid(17)}


@pytest.mark.parametrize(("case", "path_and_kwargs"), sorted(TRADING_PATHS.items()))
async def test_omitted_account_id_sends_no_param(
    monkeypatch: pytest.MonkeyPatch, case: str, path_and_kwargs: tuple[str, dict[str, Any]]
) -> None:
    """不传 `account_id` 时**不能**拼一个 `account_id=None`：那会 422，默认户逻辑走不到。"""
    tool, _, _ = case.partition("[")
    _, extra = path_and_kwargs
    captured: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["params"] = kwargs.get("params")
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await getattr(mcp_server, tool)(**extra)

    assert captured["params"] is None


async def test_account_query_without_id_lists_portfolio_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["method"] = method
        captured["path"] = path
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await mcp_server.account_query()

    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/portfolio/accounts"


async def test_order_place_and_cancel_carry_account_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """下单 body 与撤单 body 都要能带 `account_id`，且不传时是 None（不报 422）。"""
    captured: list[dict[str, Any]] = []

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured.append({"method": method, "path": path, **kwargs})
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await mcp_server.order_place(
        code="600000", side="buy", price=10.0, qty=100, reason="测试", account_id=account_uuid(17)
    )
    await mcp_server.order_cancel(order_id=9, account_id=account_uuid(17))
    await mcp_server.order_place(code="600000", side="buy", price=10.0, qty=100, reason="测试")
    await mcp_server.order_cancel(order_id=9)

    place_body = PlaceOrderBody(**captured[0]["json"])
    assert place_body.account_id == account_uuid(17)
    assert captured[1]["json"] == {"account_id": account_uuid(17)}
    assert PlaceOrderBody(**captured[2]["json"]).account_id is None
    assert captured[3]["json"] is None
