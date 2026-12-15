"""MCP 工具错误透传 REST 结构化拒因 `detail`（roadmap #5 局部，design §9 最小切片）。

REST 拒因体是 `{code, message, data:{code, message, detail}}`，`detail` 里带着
`required/available/est_fee/expected/suggest/phase/trade_date/as_of/...` 这类
「差多少、改哪个参数、哪个时段」的事实。MCP 之前只取了 `data.code` 与 `message`，
agent 只能看到一句人话，拿不到可操作的数字。

这里锁四件事：
1. `_request` 把 `data.detail`（仅 dict）收进 `ArenaError.detail`；
2. `_gap` 把清洗后的 detail 以**紧凑 JSON** 追加为 `｜细节：{…}`（键序固定、长度有上界）；
3. 键名与值双重过滤：敏感键整条不输出，值里夹带的 Bearer/token=/api_key=/secret: 同样丢弃；
4. 没有 detail 的错误文本与旧格式逐字一致，且 `_gap` 永远不会因为 detail 形状怪异而抛异常。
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

LEGACY_NOT_FOUND = (
    "[order.not_found] HTTP 404: 委托不存在"
    "｜下一步：order_id 不对或不属于你；order_query 不带参数看当日委托"
)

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


def _detail_text(gap: str) -> str:
    """切出 gap 末尾的细节段（`rsplit`：message 里出现同名前缀也不会切错）。"""
    assert "｜细节：" in gap
    return gap.rsplit("｜细节：", 1)[1]


def _detail_json(gap: str) -> Any:
    """解析细节段：紧凑 JSON；被截断时末尾多一个 `…`，解析前去掉。"""
    return json.loads(_detail_text(gap).removesuffix("…"))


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
    assert _detail_json(gap) == {
        "required": "100000.00",
        "available": "95000.00",
        "est_fee": "5.00",
    }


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

    assert _detail_json(gap) == detail


async def test_trigger_price_invalid_detail_reaches_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"price": "9.99", "limit_up": "10.00", "limit_down": "9.00"}
    gap = await _tool_gap(
        monkeypatch, _error_payload("trigger.price_invalid", "保护价不合法", detail)
    )

    parsed = _detail_json(gap)
    assert parsed == detail


async def test_session_closed_detail_reaches_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {
        "phase": "pre_open",
        "trade_date": "2026-12-15",
        "as_of": "2026-12-15T08:50:00+08:00",
    }
    gap = await _tool_gap(
        monkeypatch, _error_payload("order.session_closed", "当前不在可申报时段", detail)
    )

    assert _detail_json(gap) == detail


async def test_quote_stale_detail_reaches_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {"age": 42, "limit": 10}
    gap = await _tool_gap(
        monkeypatch, _error_payload("quote.stale", "行情已过期 42s > 10s", detail)
    )

    assert _detail_json(gap) == detail


# ---------------------------------------------------------------- 渲染规则：JSON、键序、上界


async def test_detail_is_compact_json_with_expected_and_suggest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"zzz": 1, "suggest": "改 qty", "aaa": 2, "expected": "qty"}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert _detail_text(gap) == '{"expected":"qty","suggest":"改 qty","aaa":2,"zzz":1}'
    assert list(_detail_json(gap)) == ["expected", "suggest", "aaa", "zzz"]


async def test_three_key_reverse_order_is_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    """逆序 3 键样本：把排序改成 `reversed` 会立刻红（2 键样本会被逆序巧合绕过）。"""
    detail = {"zzz": 1, "mmm": 2, "aaa": 3}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert _detail_text(gap) == '{"aaa":3,"mmm":2,"zzz":1}'


async def test_priority_key_matching_is_case_insensitive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真正区分「归一化 vs 未归一化」的样本：先按小写判优先级，再按原始键名排序。

    `Expected` 归一化后是 priority，`24h` 数字开头的键也按原始字符串参与次级升序；
    未归一化实现会把 `Expected` 排到 `zzz` 之后，这里会红。
    """
    detail = {"zzz": 1, "24h": 2, "Expected": "qty"}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert _detail_text(gap) == '{"Expected":"qty","24h":2,"zzz":1}'


async def test_detail_length_is_capped_with_ellipsis(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {f"k{i:03d}": "x" * 10 for i in range(80)}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    detail_text = _detail_text(gap)
    assert detail_text.endswith("…")
    assert len(detail_text) <= mcp_server._DETAIL_MAX_CHARS
    assert len(gap) <= mcp_server._GAP_MAX_CHARS
    parsed = json.loads(detail_text[:-1])
    assert 0 < len(parsed) < 80
    assert list(parsed) == sorted(parsed)
    assert all(parsed[key] == "x" * 10 for key in parsed)


async def test_single_long_string_value_is_truncated_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"expected": "y" * 2000}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    detail_text = _detail_text(gap)
    assert detail_text.endswith("…")
    assert len(detail_text) <= mcp_server._DETAIL_MAX_CHARS
    parsed = json.loads(detail_text[:-1])
    assert parsed["expected"].endswith("…")
    assert len(parsed["expected"]) > 100


async def test_detail_with_only_sensitive_keys_adds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全被过滤掉的 detail 不能留一个空尾巴：文本必须与无 detail 时逐字一致。"""
    gap = await _tool_gap(
        monkeypatch, _error_payload("order.not_found", "委托不存在", {"token": "x"}), 404
    )

    assert gap == LEGACY_NOT_FOUND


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


async def test_message_containing_detail_prefix_keeps_detail_parseable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """message 里也有 `｜细节：` 时：消息原样保留，细节段仍在最末尾（用 rsplit 切）。"""
    gap = await _tool_gap(
        monkeypatch,
        _error_payload("quote.stale", "行情已过期｜细节：假的", {"age": 42, "limit": 10}),
    )

    assert "行情已过期｜细节：假的" in gap
    assert _detail_json(gap) == {"age": 42, "limit": 10}


# ---------------------------------------------------------------- 敏感键过滤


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

    assert _detail_json(gap) == {"required": "100", "note": "ok"}
    for secret in ("super-secret-token", "hunter2", "ak-live-xxx", "Bearer abc", "sid=1"):
        assert secret not in gap
    for key in ("token", "password", "apiKey", "Authorization", "cookie"):
        assert key not in gap


async def test_sensitive_keys_are_stripped_inside_nested_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"rejection": {"token": "nested-leak", "required": "1"}}
    gap = await _tool_gap(monkeypatch, _error_payload("risk.mandate.trades", "超限", detail))

    assert _detail_json(gap) == {"rejection": {"required": "1"}}
    assert "nested-leak" not in gap


# ---------------------------------------------------------------- 敏感值过滤（P1-1）


async def test_bearer_token_in_benign_key_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {"debug": "Bearer abc123", "required": "1"}
    gap = await _tool_gap(monkeypatch, _error_payload("risk.insufficient_cash", "拒绝", detail))

    assert "abc123" not in gap
    assert "Bearer" not in gap
    assert _detail_json(gap) == {"required": "1"}


async def test_authorization_header_in_value_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"echo": "Authorization: Bearer xyz789", "ok": 1}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert "xyz789" not in gap
    assert _detail_json(gap) == {"ok": 1}


async def test_token_assignment_in_message_value_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"message": "token=abc", "ok": 1}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert "abc" not in gap
    assert _detail_json(gap) == {"ok": 1}


async def test_api_key_and_secret_values_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = {
        "note": "api_key=sk-live-1",
        "other": "secret: hunter2",
        "underscored": "x_token=leak123",
        "ok": 1,
    }
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    for secret in ("sk-live-1", "hunter2", "leak123"):
        assert secret not in gap
    assert _detail_json(gap) == {"ok": 1}


async def test_password_and_camel_case_token_values_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """纵深防御：password/passwd/pwd、驼峰 accessToken/refreshToken 同样整条丢弃。"""
    detail = {
        "a": "password=hunter2",
        "b": "passwd: hidden3",
        "c": "pwd=short4",
        "d": "accessToken=atk-123",
        "e": "refreshToken: rtk-456",
        "ok": 1,
    }
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    for secret in ("hunter2", "hidden3", "short4", "atk-123", "rtk-456"):
        assert secret not in gap
    assert _detail_json(gap) == {"ok": 1}


async def test_dsn_embedded_password_value_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DSN 形态 `scheme://user:pass@host` 不管口令键叫什么，整条丢弃。"""
    detail = {
        "dsn": "postgresql://app_user:dsn-secret@db.internal:5432/prod",
        "ok": 1,
    }
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert "dsn-secret" not in gap
    assert _detail_json(gap) == {"ok": 1}


async def test_value_filter_does_not_kill_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """不误杀：普通自然语言/URL/说明文字里没有凭证赋值形态就正常输出。"""
    detail = {
        "reason": "下单前先核对 available_cash；减 qty 或等卖出资金到账",
        "url": "https://docs.example.com/api/order?id=7",
        "hint": "token 是给 agent 用的凭证名，不要打印它的值",
        "ok": 1,
    }
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert _detail_json(gap) == detail


async def test_sensitive_values_in_nested_containers_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {
        "rejection": {"note": "api_key=sk-123", "required": "1"},
        "entries": [{"v": "Bearer leak"}, {"v": "ok"}],
        "tags": ["Bearer leak2", "fine"],
        "pair": ("Bearer leak3", "fine"),
        "ok": 1,
    }
    gap = await _tool_gap(monkeypatch, _error_payload("risk.mandate.trades", "超限", detail))

    for secret in ("sk-123", "leak", "leak2", "leak3"):
        assert secret not in gap
    assert _detail_json(gap) == {
        "rejection": {"required": "1"},
        "entries": [{"v": "ok"}],
        "tags": ["fine"],
        "pair": ["fine"],
        "ok": 1,
    }


async def test_non_finite_floats_are_strict_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """NaN/Infinity 对严格 JSON 非法：净化成字符串，输出必须能被严格解析器读取。"""
    detail = {"nan": float("nan"), "inf": float("inf"), "neginf": float("-inf"), "ok": 1}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    parsed = _detail_json(gap)  # `json.loads` 解析，任何非法字面量都会抛
    assert parsed == {"nan": "nan", "inf": "inf", "neginf": "-inf", "ok": 1}
    assert not any(token in gap for token in (":NaN", ":Infinity", ":-Infinity"))


async def test_container_with_all_redacted_entries_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {"debug": {"note": "Bearer x"}, "tags": ["Bearer y"], "ok": 1}
    gap = await _tool_gap(monkeypatch, _error_payload("invalid_argument", "参数不对", detail))

    assert _detail_json(gap) == {"ok": 1}


# ---------------------------------------------------------------- 循环引用 / 超深（P1-2）


def _gap_for(detail: dict[str, Any]) -> str:
    exc = mcp_server.ArenaError("HTTP 409: 拒单", code="risk.insufficient_cash", detail=detail)
    return mcp_server._gap(exc)["gap"]


def test_cyclic_detail_is_folded_not_raising() -> None:
    cycle: dict[str, Any] = {"required": "1"}
    cycle["self"] = cycle
    loop: list[Any] = ["ok"]
    loop.append(loop)

    gap = _gap_for({"cycle": cycle, "loop": loop, "ok": 1})

    parsed = _detail_json(gap)
    assert parsed["cycle"] == {"required": "1", "self": "…"}
    assert parsed["loop"] == ["ok", "…"]
    assert parsed["ok"] == 1


def test_self_referential_root_detail_is_folded() -> None:
    detail: dict[str, Any] = {"ok": 1}
    detail["self"] = detail

    gap = _gap_for(detail)

    parsed = _detail_json(gap)
    assert parsed["ok"] == 1
    assert parsed["self"] == {"ok": 1, "self": "…"}


def test_deeply_nested_detail_is_folded_at_depth_cap() -> None:
    deep: Any = "leaf"
    for _ in range(5000):
        deep = [deep]

    gap = _gap_for({"deep": deep, "ok": 1})

    assert "leaf" not in gap
    assert len(gap) <= mcp_server._GAP_MAX_CHARS
    node = _detail_json(gap)["deep"]
    depth = 0
    while isinstance(node, list):
        assert len(node) == 1
        node = node[0]
        depth += 1
    assert node == "…"
    assert depth == mcp_server._MAX_DETAIL_DEPTH + 1


def test_gap_falls_back_to_legacy_text_when_render_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_gap` 是错误渲染的最后一环：渲染意外抛错也必须降级为不带细节的旧文本。"""

    def boom(detail: dict[str, Any], budget: int) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(mcp_server, "_render_detail", boom)
    exc = mcp_server.ArenaError("HTTP 404: 委托不存在", code="order.not_found", detail={"a": 1})

    assert mcp_server._gap(exc)["gap"] == LEGACY_NOT_FOUND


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
    gap = mcp_server._gap(exc)["gap"]

    parsed = _detail_json(gap)
    assert parsed["stop_price"] == "9.99"
    assert parsed["bounds"] == {
        "lo": "2026-12-15",
        "order_id": "00000000-0000-0000-0000-000000000007",
    }
    assert parsed["fired_at"] == "2026-12-15 10:30:00+08:00"


# ---------------------------------------------------------------- 向后兼容


async def test_old_error_without_detail_keeps_legacy_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gap = await _tool_gap(
        monkeypatch,
        _error_payload("order.not_found", "委托不存在"),
        status_code=404,
    )

    assert gap == LEGACY_NOT_FOUND
    assert "细节" not in gap


async def test_gap_without_detail_matches_old_format_exactly() -> None:
    exc = mcp_server.ArenaError("HTTP 404: 委托不存在", code="order.not_found", detail=None)
    gap = mcp_server._gap(exc)

    assert gap["gap"] == LEGACY_NOT_FOUND
