"""MCP 工具错误透传 REST 结构化拒因 `detail`（roadmap #5 局部，design §9 最小切片）。

REST 拒因体是 `{code, message, data:{code, message, detail}}`，`detail` 里带着
`required/available/est_fee/expected/suggest/phase/trade_date/as_of/...` 这类
「差多少、改哪个参数、哪个时段」的事实。MCP 之前只取了 `data.code` 与 `message`，
agent 只能看到一句人话，拿不到可操作的数字。

这里锁三件事：
1. `_request` 把 `data.detail`（仅 dict）收进 `ArenaError.detail`；
2. `_gap` 把 detail 以稳定顺序追加为 `｜细节：k=v, …`，有长度上界，敏感键不输出；
3. 没有 detail 的错误文本与旧格式逐字一致。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Self
from uuid import UUID

import pytest

from app.agent.api import mcp_server
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import Conflict, NotFound

#: 北京时间（断言 `datetime` 落进紧凑 JSON 后的字面量用）
CST = timezone(timedelta(hours=8))

# ---------------------------------------------------------------- 假 REST


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self) -> Any:
        return self._payload


def _install_fake_rest(monkeypatch: pytest.MonkeyPatch, status_code: int, payload: Any) -> None:
    response = _FakeResponse(status_code, payload)

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def request(self, method: str, path: str, **kwargs: Any) -> _FakeResponse:
            return response

    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", FakeAsyncClient)


def _error_payload(code: str, message: str, detail: Any = None) -> dict[str, Any]:
    data: dict[str, Any] = {"code": code, "message": message}
    if detail is not None:
        data["detail"] = detail
    return {"code": 409, "message": message, "data": data}


async def _tool_gap(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], status_code: int = 409
) -> str:
    """走真实工具入口（account_query）→ `_request` → `_gap`，拿最终 gap 文本。"""
    _install_fake_rest(monkeypatch, status_code, payload)
    result = await mcp_server.account_query()
    gap = result["gap"]
    assert isinstance(gap, str)
    return gap


# ---------------------------------------------------------------- _request 透传


async def test_request_keeps_dict_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {"required": "100000.00", "available": "95000.00", "est_fee": "5.00"}
    _install_fake_rest(
        monkeypatch, 409, _error_payload("risk.insufficient_cash", "可用资金不足", detail)
    )

    with pytest.raises(mcp_server.ArenaError) as info:
        await mcp_server._request("POST", "/api/v1/order")

    assert info.value.code == "risk.insufficient_cash"
    assert info.value.detail == detail


async def test_request_ignores_non_dict_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    """detail 不是 dict 时保持旧行为（detail=None），不能让非法类型进渲染。"""
    _install_fake_rest(
        monkeypatch, 409, _error_payload("risk.insufficient_cash", "可用资金不足", ["oops"])
    )

    with pytest.raises(mcp_server.ArenaError) as info:
        await mcp_server._request("POST", "/api/v1/order")

    assert info.value.detail is None


# --------------------------------------------- 与 REST envelope 的真实契约（不是自造 JSON）


async def test_real_rest_envelope_reaches_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """用真实的 `DomainError` + `api_error()` 造响应体，锁住 REST↔MCP 的 envelope 口径。

    只拿手写 JSON 测，`api_error` 改了形状（例如 detail 换层）这里照样绿、线上照样丢字段。
    """
    exc = Conflict(
        "可用资金不足：需要 100000.00（含预估费 5.00），可用 95000.00",
        code="risk.insufficient_cash",
        detail={"required": "100000.00", "available": "95000.00", "est_fee": "5.00"},
    )
    gap = await _tool_gap(monkeypatch, api_error(exc), exc.http_status)

    assert gap.startswith(f"[risk.insufficient_cash] HTTP 409: {exc.message}")
    assert "required=100000.00" in gap
    assert "available=95000.00" in gap
    assert "est_fee=5.00" in gap


async def test_real_rest_envelope_without_detail_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`DomainError` 没带 detail 时 `to_payload()` 不产出该键，gap 也不该多出细节段。"""
    exc = NotFound("委托不存在", code="order.not_found")
    assert "detail" not in api_error(exc)["data"]

    gap = await _tool_gap(monkeypatch, api_error(exc), exc.http_status)

    assert "｜细节：" not in gap
    assert gap == (
        f"[order.not_found] HTTP 404: 委托不存在｜下一步：{mcp_server.CODE_HINT['order.not_found']}"
    )


# ---------------------------------------------------------------- 各拒码的字段透出


async def test_insufficient_cash_detail_reaches_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {"required": "100000.00", "available": "95000.00", "est_fee": "5.00"}
    gap = await _tool_gap(
        monkeypatch, _error_payload("risk.insufficient_cash", "可用资金不足", detail)
    )

    assert "｜细节：" in gap
    assert "required=100000.00" in gap
    assert "available=95000.00" in gap
    assert "est_fee=5.00" in gap


async def test_trigger_price_invalid_detail_reaches_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"price": "9.99", "limit_up": "10.00", "limit_down": "9.00"}
    gap = await _tool_gap(
        monkeypatch, _error_payload("trigger.price_invalid", "保护价不合法", detail)
    )

    assert "price=9.99" in gap
    assert "limit_up=10.00" in gap
    assert "limit_down=9.00" in gap


async def test_session_closed_detail_reaches_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {
        "phase": "pre_open",
        "trade_date": "2026-12-15",
        "as_of": "2026-12-15T08:50:00+08:00",
    }
    gap = await _tool_gap(
        monkeypatch, _error_payload("order.session_closed", "当前不在可申报时段", detail)
    )

    assert "phase=pre_open" in gap
    assert "trade_date=2026-12-15" in gap
    assert "as_of=2026-12-15T08:50:00+08:00" in gap


async def test_quote_stale_detail_reaches_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {"age": 42, "limit": 10}
    gap = await _tool_gap(
        monkeypatch, _error_payload("quote.stale", "行情已过期 42s > 10s", detail)
    )

    assert "age=42" in gap
    assert "limit=10" in gap


# ---------------------------------------------------------------- 渲染规则


async def test_detail_keys_are_sorted_expected_and_suggest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"zzz": 1, "suggest": "改 qty", "aaa": 2, "expected": "qty"}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert gap.endswith("｜细节：expected=qty, suggest=改 qty, aaa=2, zzz=1")


async def test_detail_length_is_capped_with_ellipsis(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {f"k{i:03d}": "x" * 10 for i in range(80)}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    detail_text = gap.split("｜细节：", 1)[1]
    assert detail_text.endswith("…")
    assert len(detail_text) <= mcp_server._DETAIL_MAX_CHARS
    assert len(gap) <= mcp_server._GAP_MAX_CHARS


async def test_detail_with_only_sensitive_keys_adds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全被过滤掉的 detail 不能留一个空尾巴：文本必须与无 detail 时逐字一致。"""
    gap = await _tool_gap(
        monkeypatch, _error_payload("order.not_found", "委托不存在", {"token": "x"}), 404
    )

    assert gap == (
        "[order.not_found] HTTP 404: 委托不存在"
        "｜下一步：order_id 不对或不属于你；order_query 不带参数看当日委托"
    )


async def test_legacy_text_wins_over_gap_cap_when_message_is_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前缀已经吃掉整段预算时不追加细节段——向后兼容优先于长度上界。"""
    long_message = "行情不可用" * 400
    gap = await _tool_gap(
        monkeypatch, _error_payload("quote.missing", long_message, {"code": "600000"})
    )

    assert "｜细节：" not in gap
    assert gap.startswith(f"[quote.missing] HTTP 409: {long_message}")


async def test_sensitive_detail_keys_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {
        "required": "100",
        "token": "super-secret-token",
        "password": "hunter2",
        "apiKey": "ak-live-xxx",
        "Authorization": "Bearer abc",
        "cookie": "sid=1",
        "note": "ok",
    }
    gap = await _tool_gap(monkeypatch, _error_payload("risk.insufficient_cash", "拒绝", detail))

    assert "required=100" in gap
    assert "note=ok" in gap
    for secret in ("super-secret-token", "hunter2", "ak-live-xxx", "Bearer abc", "sid=1"):
        assert secret not in gap
    for key in ("token", "password", "apiKey", "Authorization", "cookie"):
        assert key not in gap


async def test_sensitive_keys_are_stripped_inside_nested_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"rejection": {"token": "nested-leak", "required": "1"}}
    gap = await _tool_gap(monkeypatch, _error_payload("risk.mandate.trades", "超限", detail))

    assert 'rejection={"required":"1"}' in gap
    assert "nested-leak" not in gap


async def test_non_json_native_values_do_not_break_gap_rendering() -> None:
    """detail 里混进 `datetime`/`UUID` 时 `_gap()` 照样出文本——错误渲染不许再抛异常。"""
    exc = mcp_server.ArenaError(
        "HTTP 409: 保护单不合法",
        code="trigger.price_invalid",
        detail={
            "stop_price": Decimal("9.99"),
            "bounds": {"lo": date(2026, 12, 15), "order_id": UUID(int=7)},
            "fired_at": datetime(2026, 12, 15, 10, 30, tzinfo=CST),
        },
    )
    gap = mcp_server._gap(exc)

    assert "stop_price=9.99" in gap["gap"]
    assert "fired_at=2026-12-15 10:30:00+08:00" in gap["gap"]
    assert '"order_id":"00000000-0000-0000-0000-000000000007"' in gap["gap"]


# ---------------------------------------------------------------- 向后兼容


async def test_old_error_without_detail_keeps_legacy_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gap = await _tool_gap(
        monkeypatch,
        _error_payload("order.not_found", "委托不存在"),
        status_code=404,
    )

    assert gap == (
        "[order.not_found] HTTP 404: 委托不存在"
        "｜下一步：order_id 不对或不属于你；order_query 不带参数看当日委托"
    )
    assert "细节" not in gap


async def test_gap_without_detail_matches_old_format_exactly() -> None:
    exc = mcp_server.ArenaError("HTTP 404: 委托不存在", code="order.not_found", detail=None)
    gap = mcp_server._gap(exc)

    assert gap["gap"] == (
        "[order.not_found] HTTP 404: 委托不存在"
        "｜下一步：order_id 不对或不属于你；order_query 不带参数看当日委托"
    )
