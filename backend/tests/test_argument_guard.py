"""参数守门：未知参数显式报错、别名解析、默认值可自查（item 143）。

为什么值得这一组测试：FastAPI/SDK 对未声明的参数都是**静默丢弃**。`minute_get(date=...)`
曾经既不报错也不生效，agent 按默认日期拿到看似正常的数据，结论全错且永远发现不了
（item 140 实测）。所以这里守三层：

1. REST：`?limit=5` 这类未声明键 → 422 `invalid_argument.unknown_query_param`，带 expected；
2. MCP：未知键 → `is_error` 结构化结果，且**不发出任何上游请求**（`_request` 调用数为 0）；
3. MCP：别名（`date` → `trade_date`）可用但标记，省略日期时 `meta.effective` 回显实际交易日。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.agent.api import mcp_server
from app.main import app
from app.shared.kernel.query import _declared_query_names
from app.shared.kernel.time import now_cn

module_loop = pytest.mark.asyncio(loop_scope="session")


def _walk(routes: Any) -> list[Any]:
    """展平路由树：这版 FastAPI 的 include_router 会包一层 `_IncludedRouter`。"""
    found: list[Any] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
            continue
        inner = getattr(route, "original_router", None)
        sub = getattr(inner, "routes", None) or getattr(route, "routes", None)
        if sub:
            found.extend(_walk(sub))
    return found

#: 每条假响应按 path 固定形状，模拟真实 fact（日期在顶层或最后一根 bar 里）。
FACTS: dict[str, dict[str, Any]] = {
    "/api/v1/agent/wake/done": {"session_id": "sess-from-header", "status": "closed"},
    "/api/v1/notes": {"note_id": 1, "created_at": "2026-11-21T15:05:00+08:00"},
    "/api/v1/market/quotes": {
        "items": [
            {"code": "600000", "name": "浦发银行", "price": "10.00"},
            {"code": "000001", "name": "平安银行", "price": "11.00"},
        ],
        "as_of": "2026-11-21T15:05:00+08:00",
    },
    "/api/v1/market/minute/600000": {
        "code": "600000",
        "trade_date": "2026-11-21",
        "bars": [{"time": "2026-11-21 14:55", "close": "10.00"}],
    },
    "/api/v1/market/kline/600000": {
        "code": "600000",
        "period": "1d",
        "adjust": "qfq",
        "count": 100,
        "bars": [
            {"time": "2026-11-20 00:00", "close": "9.90"},
            {"time": "2026-11-21 00:00", "close": "10.00"},
        ],
    },
    "/api/v1/market/sector-flow": {
        "kind": "industry",
        "trade_date": "2026-11-21",
        "count": 1,
        "sectors": [{"name": "银行", "net_inflow": "100"}],
    },
    "/api/v1/market/dragon-tiger": {
        "trade_date": "2026-11-21",
        "count": 0,
        "rows": [],
    },
    "/api/v1/market/sector-board": {
        "kind": "concept",
        "trade_date": "2026-11-21",
        "count": 500,
        "boards": [{"board_code": "BK1", "board_name": "储能"}],
        "flow_missing_count": 0,
        "notes": [],
    },
}


class _Upstream:
    """替身 `_request`：记录调用，按 path 返回固定事实。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        fact = FACTS.get(path)
        return {
            "fact": fact,
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-11-21T15:05:00+08:00",
        }


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> _Upstream:
    recorder = _Upstream()
    monkeypatch.setattr(mcp_server, "_request", recorder)
    return recorder


async def _call(name: str, arguments: dict[str, Any]) -> Any:
    """走真实 MCP 入口（`call_tool`），才经过参数守门。"""
    return await mcp_server.server.call_tool(name, arguments)


def _envelope(result: Any) -> dict[str, Any]:
    return result.structured_content


def _error_envelope(result: Any) -> dict[str, Any]:
    assert result.is_error is True, "参数错误必须是 is_error=True，不能当成正常结果"
    return json.loads(result.content[0].text)


# --------------------------------------------------------------- REST 侧未声明参数


def _bare_client() -> AsyncClient:
    """不装配容器的 app：守门依赖在路由依赖之前跑，参数错时根本不会碰库/数据源。"""
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_rest_rejects_unknown_query_param() -> None:
    """`/market/sector-flow?limit=5`：limit 未声明，必须 422 而不是静默忽略。"""
    async with _bare_client() as client:
        response = await client.get("/api/v1/market/sector-flow", params={"limit": 5})
    assert response.status_code == 422, response.text
    body = response.json()
    payload = body["data"]
    assert payload["code"] == "invalid_argument.unknown_query_param"
    assert payload["detail"]["unknown"] == ["limit"]
    assert "kind" in payload["detail"]["expected"]
    assert "kind" in body["message"]


async def test_rest_rejects_unknown_param_on_analysis() -> None:
    async with _bare_client() as client:
        response = await client.get(
            "/api/v1/analysis/candidates", params={"day": "2026-11-21"}
        )
    assert response.status_code == 422, response.text
    detail = response.json()["data"]["detail"]
    assert detail["unknown"] == ["day"]
    assert detail["suggest"] == "trade_date"


async def test_rest_rejects_unknown_param_on_new_market_route() -> None:
    """item 147 新增/挪动的行情路由同样在守门覆盖内：`sector-board` 已没有 `limit`。"""
    async with _bare_client() as client:
        response = await client.get("/api/v1/market/sector-board", params={"limit": 5})
    assert response.status_code == 422, response.text
    detail = response.json()["data"]["detail"]
    assert detail["unknown"] == ["limit"]
    assert {"kind", "page", "page_size", "sort"} <= set(detail["expected"])


#: 已挂守门的路由模块前缀（item 143 行情/分析 → item 152 交易/agent/身份/竞技/后台）。
#: 按模块而不是按 URL 前缀列举：同一个包里的 admin 与用户侧路由往往同前缀不同 router，
#: 用模块名能表达「这个包里的 GET 全都要挂」，新增路由自动纳入。
GUARDED_MODULES = (
    "app.marketdata.api.",
    "app.analysis.api.",
    "app.trading.api.",
    "app.agent.api.",
    "app.identity.api.",
    "app.competition.api.",
    "app.shared.events.api.",
    "app.system.api.admin_",
    "app.notification.api.admin_routes",
)

#: 明确不在 item 152 范围的 GET 路由（通知用户侧 / 系统调度 / 策略只读投影）。
NOT_YET_GUARDED_MODULES = (
    "app.notification.api.routes",
    "app.system.api.routes",
    "app.strategy.api.routes",
)


def _has_guard(dependant: Any) -> bool:
    stack = [dependant]
    while stack:
        node = stack.pop()
        if getattr(getattr(node, "call", None), "__name__", "") == "reject_unknown_query_params":
            return True
        stack.extend(getattr(node, "dependencies", []) or [])
    return False


def test_every_guarded_module_route_is_guarded() -> None:
    """守门是 router 级依赖：新建/挪动路由不能漏挂，否则参数又会被静默忽略。"""
    covered = {
        module
        for module in GUARDED_MODULES
        if any(route.endpoint.__module__.startswith(module) for route in _walk(app.routes))
    }
    # 模块名写错（重构挪包）时上面会是空集合，这条断言把「测试自己失效」也拦住
    assert covered == set(GUARDED_MODULES), f"这些模块名没对应到任何路由：{set(GUARDED_MODULES) - covered}"

    unguarded = [
        f"{route.endpoint.__module__} {route.path}"
        for route in _walk(app.routes)
        if route.endpoint.__module__.startswith(GUARDED_MODULES)
        and not _has_guard(route.dependant)
    ]
    assert not unguarded, f"这些路由没挂 reject_unknown_query_params：{unguarded}"

    # 反向：范围外的模块不许悄悄混进已守门名单（挂守门前要先核前端参数）
    stray = [
        route.path
        for route in _walk(app.routes)
        if route.endpoint.__module__.startswith(NOT_YET_GUARDED_MODULES)
        and _has_guard(route.dependant)
    ]
    assert not stray, f"这些路由在范围外却挂了守门，请先核对调用方参数再更新名单：{stray}"


#: 五组各取一条代表路由：未知参数必须在路由依赖（鉴权/取库）之前被拦住。
GROUP_SMOKE_PATHS = [
    "/api/v1/portfolio/account",
    "/api/v1/desk",
    "/api/v1/agents",
    "/api/v1/contests",
    "/api/v1/admin/audit",
    "/api/v1/admin/events",
    "/api/v1/admin/notifications/stats",
]


@pytest.mark.parametrize("path", GROUP_SMOKE_PATHS)
async def test_every_group_rejects_unknown_param_before_auth(path: str) -> None:
    """裸客户端（不装配容器、无 cookie）：未知参数先 422，说明守门跑在鉴权前。"""
    async with _bare_client() as client:
        response = await client.get(path, params={"zzz": 1})
    assert response.status_code == 422, response.text
    detail = response.json()["data"]["detail"]
    assert detail["unknown"] == ["zzz"]
    # 零参数路由（/desk、/agents）的 expected 就是空列表：说明「这个接口不收查询参数」，
    # 不能因此判失败；这里只要求字段存在且是列表，调用方拿得到明确答复。
    assert detail["expected"] == [] or set(detail["expected"])


def test_declared_names_include_legacy_alias() -> None:
    """守门必须能看见子依赖里声明的参数名，否则会把自己收的 `date` 判成未知。"""
    route = next(
        route
        for route in _walk(app.routes)
        if getattr(route, "path", "") == "/api/v1/market/minute/{code}"
    )
    names = _declared_query_names(route.dependant)
    assert {"trade_date", "date"} <= names


@module_loop
async def test_rest_still_accepts_declared_alias(api_client: Any) -> None:
    """`date` 是声明过的别名：不能被守门误杀。

    日期不能写字面量：写死到周末（2026-11-21 是周六）时后端按「不是交易日」422，
    用例就常态红，和真正的守门回归混在一起。这里从 app 自己的交易日历取
    「最近一个有数据的交易日」，测试永远落在交易日上，不依赖今天几号。
    """
    calendar = await app.state.marketdata.calendar.get_calendar()
    trade_day = calendar.latest_on_or_before(now_cn().date())
    response = await api_client.get(
        "/api/v1/market/emotion", params={"date": trade_day.isoformat()}
    )
    assert response.status_code == 200, response.text


# ----------------------------------------------------------- MCP：未知参数 → 报错

UNKNOWN_CASES = [
    # (工具, 入参, 未知键, suggest)
    ("minute_get", {"code": "600000", "trade_day": "2026-11-23"}, "trade_day", "trade_date"),
    ("kline_get", {"code": "600000", "trade_date": "2026-11-23"}, "trade_date", None),
    ("sector_flow_get", {"kind": "industry", "trade_date": "2026-11-23"}, "trade_date", None),
    # page 自 #277（龙虎榜历史日期）起是合法参数，换一个真正不存在的键
    ("dragon_tiger_get", {"trade_date": "2026-11-23", "page_num": 2}, "page_num", "page"),
    ("ranking_get", {"page_no": 2}, "page_no", "page"),
    ("sector_board_get", {"zzz": 1}, "zzz", None),
]


@pytest.mark.parametrize(("tool", "arguments", "unknown", "suggest"), UNKNOWN_CASES)
async def test_unknown_argument_is_structured_and_skips_upstream(
    upstream: _Upstream,
    tool: str,
    arguments: dict[str, Any],
    unknown: str,
    suggest: str | None,
) -> None:
    result = await _call(tool, arguments)
    envelope = _error_envelope(result)

    detail = envelope["detail"]
    assert detail["code"] == "invalid_argument.unknown_argument"
    assert detail["type"] == "invalid_argument"
    assert detail["unknown"] == [unknown]
    assert unknown not in detail["expected"]
    assert detail["suggest"] == suggest
    assert envelope["gap"].startswith("[invalid_argument.unknown_argument]")
    assert "不要用同名参数重试" in envelope["gap"]
    assert upstream.calls == [], "参数错时不能发上游请求（否则又会拿默认值当结果）"


async def test_unknown_argument_lists_the_names_the_tool_accepts(
    upstream: _Upstream,
) -> None:
    """expected 必须是这个工具真实的参数名，agent 照着改就能用。"""
    result = await _call("kline_get", {"code": "600000", "adjust_none": True})
    detail = _error_envelope(result)["detail"]
    assert detail["expected"] == ["adjust", "code", "count", "period"]


# --------------------------------------------------- MCP：别名可用但被标记

ALIAS_CASES = [
    ("minute_get", {"code": "600000", "date": "2026-11-23"}),
    ("dragon_tiger_get", {"date": "2026-11-23"}),
]


@pytest.mark.parametrize(("tool", "arguments"), ALIAS_CASES)
async def test_alias_is_resolved_and_marked(
    upstream: _Upstream, tool: str, arguments: dict[str, Any]
) -> None:
    result = await _call(tool, arguments)
    assert result.is_error is not True
    envelope = _envelope(result)

    assert upstream.calls[-1]["params"] == {"trade_date": "2026-11-23"}
    meta = envelope["meta"]
    assert meta["resolved_aliases"] == {"date": "trade_date"}
    assert any("别名" in note for note in meta["notes"])
    # 请求日与数据实际日不同：必须让 agent 看见偏移，而不是当成 11-23 的数据。
    assert meta["effective"]["requested"] == "2026-11-23"
    assert meta["effective"]["trade_date"] == "2026-11-21"
    assert any("数据实际对应 2026-11-21" in note for note in meta["notes"])


#: per-tool 别名（§4 第 7/8/11/12/13 条）：分页三套名字、唤醒同义改写、主键叫法。
#: 这些别名不能进全局表——`limit` 对不同工具指 `count` 或 `page_size`。
TOOL_ALIAS_CASES = [
    (
        "kline_get",
        {"code": "600000", "limit": 50},
        {"params": {"period": "1d", "count": 50, "adjust": "qfq"}},
        {"limit": "count"},
    ),
    (
        "pool_get",
        {"kind": "zt", "limit": 30},
        {"params": {"page": 1, "page_size": 30}},
        {"limit": "page_size"},
    ),
    (
        "sector_members_get",
        {"board_code": "BK0475"},
        {"params": {"page": 1, "page_size": 200}},
        {"board_code": "code"},
    ),
    (
        "playbook_get",
        {"playbook_id": "daban"},
        {"path": "/api/v1/strategy/playbooks/daban"},
        {"playbook_id": "key"},
    ),
    (
        "role_get",
        {"role_id": "trader"},
        {"path": "/api/v1/strategy/roles/trader"},
        {"role_id": "name"},
    ),
    (
        "watch_cancel",
        {"watch_item_id": "600000"},
        {"path": "/api/v1/watchlist/600000", "params": {"source": "agent"}},
        {"watch_item_id": "code"},
    ),
    (
        "wake_schedule",
        {"at": "2026-11-28T09:30:00+08:00", "question": "盘前定调"},
        {
            "json": {
                "due_at": "2026-11-28T09:30:00+08:00",
                "reason": "盘前定调",
                "kind": "plan",
            }
        },
        {"at": "due_at", "question": "reason"},
    ),
]


@pytest.mark.parametrize(
    ("tool", "arguments", "expected_call", "aliases"), TOOL_ALIAS_CASES
)
async def test_per_tool_alias_is_resolved_and_marked(
    upstream: _Upstream,
    tool: str,
    arguments: dict[str, Any],
    expected_call: dict[str, Any],
    aliases: dict[str, str],
) -> None:
    envelope = _envelope(await _call(tool, arguments))
    call = upstream.calls[-1]
    for key, value in expected_call.items():
        assert call[key] == value
    assert envelope["meta"]["resolved_aliases"] == aliases


async def test_suggest_falls_back_to_difflib(upstream: _Upstream) -> None:
    """没有登记别名时，unknown 的 suggest 仍要给出最接近的参数名（不能是 null）。"""
    result = await _call("kline_get", {"code": "600000", "counts": 50})
    detail = _error_envelope(result)["detail"]
    assert detail["unknown"] == ["counts"]
    assert detail["suggest"] == "count"
    assert upstream.calls == []


async def test_conflicting_alias_and_canonical_are_rejected(upstream: _Upstream) -> None:
    result = await _call(
        "minute_get",
        {"code": "600000", "date": "2026-11-23", "trade_date": "2026-11-20"},
    )
    detail = _error_envelope(result)["detail"]
    assert detail["code"] == "invalid_argument.conflicting_trade_date"
    assert upstream.calls == []


async def test_type_alias_resolves_to_kind(upstream: _Upstream) -> None:
    """`type` 是 `kind` 的别名（板块分类）：命中要真的生效并标记，不是只给个提示。"""
    envelope = _envelope(await _call("sector_board_get", {"type": "concept"}))
    assert upstream.calls[-1]["params"] == {
        "kind": "concept",
        "sort": "share",
        "page": 1,
        "page_size": 50,
    }
    meta = envelope["meta"]
    assert meta["resolved_aliases"] == {"type": "kind"}
    assert any("别名" in note for note in meta["notes"])
    # 工具自己没有 trade_date 参数：回显事实里的数据日，而不是假装没有时间维度。
    assert meta["effective"]["trade_date"] == "2026-11-21"


async def test_type_and_kind_same_value_is_deduped(upstream: _Upstream) -> None:
    envelope = _envelope(
        await _call("sector_board_get", {"type": "concept", "kind": "concept"})
    )
    assert upstream.calls[-1]["params"]["kind"] == "concept"
    assert "resolved_aliases" not in envelope["meta"]


# ----------------------------------------------------- 签名放宽（item 274 P0 片 1）


async def test_wake_done_session_defaults_to_bound_context(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缺 session_id 时用 bind_request 绑进 ContextVar 的当前会话。"""
    monkeypatch.setattr(mcp_server, "SESSION_ID", "")
    token = mcp_server._CTX_SESSION.set("sess-from-header")
    try:
        envelope = _envelope(await _call("wake_done", {"outcome": "noop"}))
    finally:
        mcp_server._CTX_SESSION.reset(token)
    call = upstream.calls[-1]
    assert call["path"] == "/api/v1/agent/wake/done"
    assert call["json"]["session_id"] == "sess-from-header"
    assert envelope["fact"] is not None


async def test_wake_done_without_any_session_reports_gap(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有会话上下文且没显式传：给 gap 说明，不要拿空串去打上游。"""
    monkeypatch.setattr(mcp_server, "SESSION_ID", "")
    token = mcp_server._CTX_SESSION.set(None)
    try:
        envelope = _envelope(await _call("wake_done", {"outcome": "noop"}))
    finally:
        mcp_server._CTX_SESSION.reset(token)
    assert envelope["fact"] is None
    assert "missing_session" in envelope["gap"]
    assert upstream.calls == []


async def test_note_add_subject_defaults_to_claim_prefix(
    upstream: _Upstream,
) -> None:
    claim = "半导体设备国产替代的订单能见度已经排到明年下半年"
    envelope = _envelope(
        await _call("note_add", {"claim": claim, "evidence": "季报", "confidence": 0.6})
    )
    call = upstream.calls[-1]
    assert call["path"] == "/api/v1/notes"
    assert call["json"]["subject"] == claim[:24]
    assert envelope["fact"] is not None


async def test_quote_get_accepts_comma_separated_codes(
    upstream: _Upstream,
) -> None:
    envelope = _envelope(
        await _call("quote_get", {"codes": "600000,000001"})
    )
    call = upstream.calls[-1]
    assert call["path"] == "/api/v1/market/quotes"
    assert call["params"] == {"codes": "600000,000001"}
    assert [item["code"] for item in envelope["fact"]["items"]] == ["600000", "000001"]
    assert envelope["fact"]["count"] == 2


async def test_quote_get_single_code_keeps_backward_compatible_shape(
    upstream: _Upstream,
) -> None:
    """单只仍返回对象（items[0]）而不是数组，老调用方不用改。"""
    envelope = _envelope(await _call("quote_get", {"code": "600000"}))
    assert envelope["fact"]["code"] == "600000"
    assert "items" not in envelope["fact"]


async def test_quote_get_code_and_codes_conflict(upstream: _Upstream) -> None:
    envelope = _envelope(
        await _call("quote_get", {"code": "600000", "codes": "000001"})
    )
    assert envelope["fact"] is None
    assert "conflicting_argument" in envelope["gap"]
    assert upstream.calls == []


async def test_type_and_kind_conflict_uses_non_date_code(upstream: _Upstream) -> None:
    """非日期别名冲突不能报 `conflicting_trade_date`（会骗人去找日期）。"""
    result = await _call(
        "sector_board_get", {"type": "concept", "kind": "industry"}
    )
    detail = _error_envelope(result)["detail"]
    assert detail["code"] == "invalid_argument.conflicting_argument"
    assert detail["suggest"] == "kind"
    assert upstream.calls == []


# --------------------------------------------- MCP：省略关键参数 → 回显 effective


async def test_minute_get_without_date_reports_effective_day(upstream: _Upstream) -> None:
    envelope = _envelope(await _call("minute_get", {"code": "600000"}))
    effective = envelope["meta"]["effective"]
    assert effective["trade_date"] == "2026-11-21"
    assert effective["source"] == "default_latest_trade_date"
    # 默认日期会改变结论的含义，gap 里必须写明，不能只藏在 meta。
    assert "未指定交易日" in envelope["gap"]
    assert "2026-11-21" in envelope["gap"]


async def test_explicit_date_does_not_add_default_warning(upstream: _Upstream) -> None:
    envelope = _envelope(
        await _call("minute_get", {"code": "600000", "trade_date": "2026-11-21"})
    )
    assert envelope["gap"] is None
    assert envelope["meta"]["effective"]["source"] == "explicit"


async def test_kline_echoes_adjust_and_latest_bar_date(upstream: _Upstream) -> None:
    """K 线没有日期参数：默认周期/复权与「数据截止到哪天」都要能自查。"""
    envelope = _envelope(await _call("kline_get", {"code": "600000"}))
    effective = envelope["meta"]["effective"]
    assert effective["defaults"] == {"period": "1d", "count": 100, "adjust": "qfq"}
    assert effective["trade_date"] == "2026-11-21"
    assert effective["source"] == "latest_bar"
    assert upstream.calls[-1]["params"] == {"period": "1d", "count": 100, "adjust": "qfq"}


async def test_sector_flow_echoes_default_kind(upstream: _Upstream) -> None:
    """`kind` 默认 industry：不传时必须回显，否则 agent 会把行业当概念。"""
    envelope = _envelope(await _call("sector_flow_get", {}))
    effective = envelope["meta"]["effective"]
    # item 145 的分页参数也是默认值，同样要回显（agent 才知道自己拿到的是第 1 页 200 条）
    assert effective["defaults"] == {"kind": "industry", "page": 1, "page_size": 200}
    assert effective["trade_date"] == "2026-11-21"
    assert effective["source"] == "response"


async def test_dragon_tiger_without_date_reports_effective_day(
    upstream: _Upstream,
) -> None:
    envelope = _envelope(await _call("dragon_tiger_get", {}))
    assert envelope["meta"]["effective"]["trade_date"] == "2026-11-21"
    assert "未指定交易日" in envelope["gap"]


async def test_gap_from_failure_is_not_overwritten(
    upstream: _Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上游失败时的 gap 比「按默认日期返回」更重要，不能被覆盖。"""

    async def failing(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        upstream.calls.append({"method": method, "path": path, **kwargs})
        return {
            "fact": None,
            "gap": "[data.unavailable] 源不可用｜下一步：稍后重试",
            "evidence": "stub",
            "as_of": None,
        }

    monkeypatch.setattr(mcp_server, "_request", failing)
    envelope = _envelope(await _call("dragon_tiger_get", {}))
    assert envelope["gap"].startswith("[data.unavailable]")
    assert envelope["meta"]["effective"]["source"] == "default_latest_trade_date"
