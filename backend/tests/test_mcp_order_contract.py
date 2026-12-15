"""MCP 下单工具 ↔ REST 下单契约（item 480 起无 auto_level / confirmed）。

MCP 工具是 agent 唯一的交易入口，它拼的 body 必须能被 `PlaceOrderBody` 收下：
字段名错一个（例如曾经的 `quantity` vs `qty`）agent 就会 422，且只能看到 gap。
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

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
        code="600000", side="buy", price=10.0, qty=100, reason="测试"
    )

    assert captured["method"] == "POST"
    assert captured["path"] == "/api/v1/order"
    body = PlaceOrderBody(**captured["json"])  # 字段名/类型不匹配这里就炸
    assert body.qty == 100
    assert "confirmed" not in captured["json"]

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", None),
        ("   ", None),
        ("\t\n", None),
        ("k1", "k1"),
        ("  k1  ", "k1"),
    ],
)
def test_place_order_body_blank_idempotency_key_normalizes_to_none(
    raw: str, expected: str | None
) -> None:
    """P2-3：空串/纯空白幂等键归一为 None（等价于未提供），不再占全局唯一键。"""
    body = PlaceOrderBody(
        code="600000", side="buy", price="10.00", qty=100, idempotency_key=raw
    )
    assert body.idempotency_key == expected


def test_place_order_body_idempotency_key_max_length_still_enforced() -> None:
    """`max_length=80` 仍生效：80 字符合法，81 字符 422。"""
    ok = PlaceOrderBody(
        code="600000", side="buy", price="10.00", qty=100, idempotency_key="a" * 80
    )
    assert len(ok.idempotency_key or "") == 80
    with pytest.raises(ValidationError):
        PlaceOrderBody(
            code="600000",
            side="buy",
            price="10.00",
            qty=100,
            idempotency_key="a" * 81,
        )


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


# ------------------------------------------------- 执行链 S3：改单 / 批量撤


async def test_order_replace_body_is_accepted_by_rest_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.trading.api.routes import ReplaceOrderBody

    captured: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured["method"] = method
        captured["path"] = path
        captured["json"] = kwargs["json"]
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await mcp_server.order_replace(order_id=9, price=10.2, qty=200, reason="改价")

    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/v1/order/9"
    body = ReplaceOrderBody(**captured["json"])
    assert str(body.price) == "10.2" and body.qty == 200 and body.reason == "改价"
    assert body.account_id is None


async def test_order_cancel_all_body_is_accepted_by_rest_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.trading.api.routes import CancelAllBody

    captured: list[dict[str, Any]] = []

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        captured.append({"method": method, "path": path, **kwargs})
        return {"fact": None, "gap": None, "evidence": "stub", "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    await mcp_server.order_cancel_all()
    await mcp_server.order_cancel_all(
        account_id=account_uuid(17),
        code="600000",
        side="buy",
        include_triggers=True,
        cursor="200",
    )

    assert captured[0]["method"] == "POST"
    assert captured[0]["path"] == "/api/v1/order/cancel-all"
    default_body = CancelAllBody(**captured[0]["json"])
    assert default_body.include_triggers is False
    assert default_body.account_id is None
    body = CancelAllBody(**captured[1]["json"])
    assert body.account_id == account_uuid(17)
    assert body.code == "600000" and body.side == "buy"
    assert body.include_triggers is True and body.cursor == "200"


async def test_order_replace_error_detail_is_rendered_in_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        raise mcp_server.ArenaError(
            "HTTP 409: 改单数量 50 小于已成交数量 100",
            code="order.qty_below_filled",
            detail={"order_id": 9, "qty": 50, "filled_qty": 100, "min_qty": 100},
        )

    monkeypatch.setattr(mcp_server, "_request", fake_request)

    result = await mcp_server.order_replace(order_id=9, price=10.2, qty=50)
    assert result["fact"] is None
    gap = result["gap"]
    assert gap.startswith("[order.qty_below_filled]")
    assert "｜下一步：" in gap
    assert "｜细节：" in gap
    assert '"min_qty":100' in gap
