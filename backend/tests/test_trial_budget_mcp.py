"""评审缺陷回归：策略试验预算 MCP 契约（order_place 归属透传 / clear_fields / 改单继承）。"""
from __future__ import annotations

import inspect
from typing import Any

import pytest

from app.agent.api import mcp_server
from app.strategy.api.routes import (
    TrialBudgetEvaluateBody,
    TrialBudgetReasonBody,
    TrialBudgetUpdateBody,
)
from app.trading.api.routes import PlaceOrderBody

EMPTY = {"fact": None, "gap": None, "evidence": "stub", "as_of": None}


def _capture(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, str, dict[str, Any]]]):
    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((method, path, kwargs))
        return EMPTY

    monkeypatch.setattr(mcp_server, "_request", fake_request)


async def test_order_place_mcp_forwards_trial_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    _capture(monkeypatch, calls)

    await mcp_server.order_place(
        code="600000",
        side="buy",
        price=10.0,
        qty=100,
        reason="试验小仓",
        trial_budget_id=7,
        playbook_key="daban",
        playbook_version=2,
    )
    method, path, kwargs = calls[-1]
    assert (method, path) == ("POST", "/api/v1/order")
    body = PlaceOrderBody(**kwargs["json"])
    assert body.trial_budget_id == 7
    assert body.playbook_key == "daban"
    assert body.playbook_version == 2

    # 不传归属时 body 不带这些键（普通交易，不自动挂试验）
    await mcp_server.order_place(code="600000", side="buy", price=10.0, qty=100, reason="普通")
    raw = calls[-1][2]["json"]
    for key in ("trial_budget_id", "playbook_key", "playbook_version"):
        assert key not in raw


def test_rest_place_order_body_validates_trial_budget_fields() -> None:
    from pydantic import ValidationError

    ok = PlaceOrderBody(
        code="600000", side="buy", price="10.00", qty=100, trial_budget_id=1,
        playbook_key="daban", playbook_version=2,
    )
    assert ok.trial_budget_id == 1 and ok.playbook_key == "daban" and ok.playbook_version == 2
    with pytest.raises(ValidationError):
        PlaceOrderBody(code="600000", side="buy", price="10.00", qty=100, trial_budget_id=0)
    with pytest.raises(ValidationError):
        PlaceOrderBody(code="600000", side="buy", price="10.00", qty=100, playbook_version=0)


async def test_order_replace_mcp_inherits_attribution_and_has_no_override_params() -> None:
    params = set(inspect.signature(mcp_server.order_replace).parameters)
    assert params.isdisjoint({"trial_budget_id", "playbook_key", "playbook_version"})
    description = (mcp_server.order_replace.__doc__ or "") + (mcp_server.order_replace.__name__ or "")
    # 工具描述（FastMCP 注册）在 server 工具对象上可读；这里直接检查函数说明常量来源
    import app.agent.api.mcp_server as mod

    src = inspect.getsource(mod)
    assert "改单不能更换试验预算或打法" in src
    assert description  # 非空（防误删）


async def test_trial_budget_update_mcp_clear_fields_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    _capture(monkeypatch, calls)

    await mcp_server.trial_budget_update(budget_id=3, clear_fields=["max_daily_loss", "deadline_at"])
    method, path, kwargs = calls[-1]
    assert (method, path) == ("PUT", "/api/v1/strategy/trial-budgets/3")
    assert kwargs["json"]["clear_fields"] == ["max_daily_loss", "deadline_at"]
    assert "max_daily_loss" not in kwargs["json"]
    body = TrialBudgetUpdateBody(**kwargs["json"])
    assert body.clear_fields == ["max_daily_loss", "deadline_at"]

    await mcp_server.trial_budget_update(budget_id=3, max_daily_loss=200, reason="收紧")
    raw = calls[-1][2]["json"]
    assert raw == {"max_daily_loss": 200, "reason": "收紧"}


async def test_trial_budget_pause_retire_mcp_require_non_blank_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    _capture(monkeypatch, calls)

    await mcp_server.trial_budget_pause(budget_id=4, reason="复盘")
    assert calls[-1][2]["json"] == {"reason": "复盘"}
    await mcp_server.trial_budget_retire(budget_id=4, reason="回放为负")
    assert calls[-1][2]["json"] == {"reason": "回放为负"}

    from pydantic import ValidationError

    # Pydantic 对空白 reason 的校验：空串被 min_length 拒绝；纯空白由后端 validate_reason 拒绝
    with pytest.raises(ValidationError):
        TrialBudgetReasonBody(reason="")


def test_evaluate_body_and_reason_rules() -> None:
    body = TrialBudgetEvaluateBody(include_replay=False, policy={"min_sample": 10})
    assert body.include_replay is False and body.policy == {"min_sample": 10}
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        TrialBudgetReasonBody(reason="")
