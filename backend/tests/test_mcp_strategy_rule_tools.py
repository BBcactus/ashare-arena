"""策略规则 MCP 工具（131–144）的参数透传 / 错误分支（item 637 S1 + item 642 S4）。"""

from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server
from app.agent.api.mcp_server import ArenaError


class _Recorder:
    def __init__(self, *, result: dict[str, Any] | None = None, error: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self.result = result or {
            "fact": {"ok": True},
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-12-25T10:00:00+08:00",
        }
        self.error = error

    async def __call__(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(**kwargs: Any) -> _Recorder:
        recorder = _Recorder(**kwargs)
        monkeypatch.setattr(mcp_server, "_request", recorder)
        return recorder

    return _install


async def test_rule_create_forwards_only_given_fields(install) -> None:
    calls = install()
    await mcp_server.strategy_rule_create(
        account_id="11111111-1111-1111-1111-111111111111",
        name="首板回封",
        spec={"schema_version": 1},
    )
    assert calls.calls == [
        {
            "method": "POST",
            "path": "/api/v1/strategy/rules",
            "json": {
                "account_id": "11111111-1111-1111-1111-111111111111",
                "name": "首板回封",
                "spec": {"schema_version": 1},
            },
        }
    ]
    calls = install()
    await mcp_server.strategy_rule_create(
        account_id="11111111-1111-1111-1111-111111111111",
        name="x",
        agent_id="22222222-2222-2222-2222-222222222222",
        rule_key="rule_x",
    )
    body = calls.calls[0]["json"]
    assert set(body) == {"account_id", "name", "agent_id", "rule_key"}


async def test_rule_save_draft_wraps_spec_and_forwards_path(install) -> None:
    calls = install()
    await mcp_server.strategy_rule_save_draft(rule_id=7, version=2, spec={"schema_version": 1})
    assert calls.calls == [
        {
            "method": "PUT",
            "path": "/api/v1/strategy/rules/7/versions/2",
            "json": {"spec": {"schema_version": 1}},
        }
    ]


async def test_rule_validate_success_passthrough(install) -> None:
    calls = install()
    result = await mcp_server.strategy_rule_validate(rule_id=7, version=2)
    assert calls.calls == [
        {
            "method": "POST",
            "path": "/api/v1/strategy/rules/7/versions/2/validate",
        }
    ]
    assert result["fact"] == {"ok": True}


async def test_rule_validate_failure_surfaces_errors_not_gap(install) -> None:
    report = {
        "ok": False,
        "checked_at": "2026-12-25T10:00:00+08:00",
        "spec_hash": "a" * 64,
        "errors": [{"code": "spec.unknown_feature", "path": "$.entry.when.all[0].feature", "message": "x"}],
    }
    install(
        error=ArenaError(
            "HTTP 422: 策略规则校验失败（1 项）",
            code="strategy.rule.validation_failed",
            detail={
                "errors": report["errors"],
                "spec_hash": "a" * 64,
                "validate_report": report,
            },
        )
    )
    result = await mcp_server.strategy_rule_validate(rule_id=7, version=1)
    assert result["gap"] is None
    assert result["fact"] == {
        "ok": False,
        "errors": report["errors"],
        "spec_hash": "a" * 64,
        "validate_report": report,
    }
    assert result["evidence"] == "REST POST /api/v1/strategy/rules/7/versions/1/validate"
    assert result["as_of"] == "2026-12-25T10:00:00+08:00"


async def test_rule_validate_other_errors_become_gap(install) -> None:
    install(
        error=ArenaError(
            "HTTP 409: 版本 1 状态为 validated，仅 draft 可校验",
            code="state.invalid_transition",
        )
    )
    result = await mcp_server.strategy_rule_validate(rule_id=7, version=1)
    assert result["fact"] is None
    assert "[state.invalid_transition]" in result["gap"]
    assert "下一步：" in result["gap"]
    assert result["as_of"] is None


async def test_rule_list_forwards_only_given_params(install) -> None:
    calls = install()
    await mcp_server.strategy_rule_list()
    assert calls.calls == [
        {
            "method": "GET",
            "path": "/api/v1/strategy/rules",
            "params": None,
        }
    ]
    calls = install()
    await mcp_server.strategy_rule_list(status="draft", limit=10, offset=20)
    assert calls.calls[0]["params"] == {"status": "draft", "limit": 10, "offset": 20}


async def test_rule_get_not_found_becomes_gap_with_hint(install) -> None:
    calls = install(error=ArenaError("HTTP 404: 策略规则不存在或无权访问", code="strategy.rule_not_found"))
    result = await mcp_server.strategy_rule_get(rule_id=9)
    assert calls.calls[0] == {
        "method": "GET",
        "path": "/api/v1/strategy/rules/9",
    }
    assert result["fact"] is None
    assert result["gap"].startswith("[strategy.rule_not_found] HTTP 404: 策略规则不存在或无权访问")
    assert "strategy_rule_list" in result["gap"]


async def test_rule_signals_explicit_version_forwards_filters(install) -> None:
    calls = install()
    await mcp_server.strategy_rule_signals(
        rule_id=7,
        version=2,
        status="rejected",
        mode="live",
        code="600519",
        trade_date="2026-12-24",
        limit=20,
        offset=10,
    )
    assert calls.calls == [
        {
            "method": "GET",
            "path": "/api/v1/strategy/rules/7/versions/2/signals",
            "params": {
                "limit": 20,
                "offset": 10,
                "status": "rejected",
                "mode": "live",
                "code": "600519",
                "trade_date": "2026-12-24",
            },
        }
    ]
    assert calls.calls[0] is not None


async def test_rule_signals_default_version_and_truncation(install) -> None:
    class _Sequence(_Recorder):
        async def __call__(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append({"method": method, "path": path, **kwargs})
            if path == "/api/v1/strategy/rules/7":
                return {
                    "fact": {"current_version": 3},
                    "gap": None,
                    "evidence": "stub",
                    "as_of": "2026-12-25T10:00:00+08:00",
                }
            return {
                "fact": {"rule_id": 7, "version": 3, "items": [{}, {}], "total": 80},
                "gap": None,
                "evidence": "stub",
                "as_of": "2026-12-25T10:00:00+08:00",
            }

    recorder = _Sequence()

    import app.agent.api.mcp_server as _ms

    old = _ms._request
    _ms._request = recorder  # type: ignore[assignment]
    try:
        result = await mcp_server.strategy_rule_signals(rule_id=7, limit=80)
    finally:
        _ms._request = old  # type: ignore[assignment]
    assert [c["path"] for c in recorder.calls] == [
        "/api/v1/strategy/rules/7",
        "/api/v1/strategy/rules/7/versions/3/signals",
    ]
    assert recorder.calls[1]["params"] == {"limit": 50, "offset": 0}
    assert result["fact"]["version"] == 3
    assert result["fact"]["truncated"] is True


async def test_rule_signals_untruncated_when_all_returned(install) -> None:
    calls = install(
        result={
            "fact": {"rule_id": 7, "version": 2, "items": [{}, {}], "total": 2},
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-12-25T10:00:00+08:00",
        }
    )
    result = await mcp_server.strategy_rule_signals(rule_id=7, version=2)
    assert calls.calls[0] == {
        "method": "GET",
        "path": "/api/v1/strategy/rules/7/versions/2/signals",
        "params": {"limit": 50, "offset": 0},
    }
    assert result["fact"]["truncated"] is False


async def test_rule_signals_error_becomes_gap_with_hint(install) -> None:
    install(
        error=ArenaError(
            "HTTP 422: 信号过滤参数不合法", code="strategy.signal.invalid_filter"
        )
    )
    result = await mcp_server.strategy_rule_signals(rule_id=7, version=2, trade_date="bad")
    assert result["fact"] is None
    assert "[strategy.signal.invalid_filter]" in result["gap"]
    assert "下一步：" in result["gap"]


async def test_rule_signals_schema_exposes_date_alias() -> None:
    tools = {tool.name: tool for tool in mcp_server.server._tool_manager.list_tools()}
    props = tools["strategy_rule_signals"].parameters["properties"]
    assert "trade_date" in props
    assert "date" in props


async def test_rule_signals_date_alias_forwards_to_rest(install) -> None:
    calls = install()
    result = await mcp_server.strategy_rule_signals(
        rule_id=7, version=2, date="2026-12-24"
    )
    assert calls.calls == [
        {
            "method": "GET",
            "path": "/api/v1/strategy/rules/7/versions/2/signals",
            "params": {"limit": 50, "offset": 0, "date": "2026-12-24"},
        }
    ]
    assert result["fact"]["ok"] is True


async def test_rule_signals_date_alias_same_value_as_trade_date(install) -> None:
    calls = install()
    await mcp_server.strategy_rule_signals(
        rule_id=7,
        version=2,
        trade_date="2026-12-24",
        date="2026-12-24",
    )
    assert calls.calls[0]["params"] == {
        "limit": 50,
        "offset": 0,
        "trade_date": "2026-12-24",
        "date": "2026-12-24",
    }


async def test_rule_signals_date_alias_conflict_becomes_gap(install) -> None:
    calls = install(
        error=ArenaError(
            "HTTP 422: trade_date=2026-12-24 与 date=2026-12-23 不一致",
            code="invalid_argument.conflicting_trade_date",
        )
    )
    result = await mcp_server.strategy_rule_signals(
        rule_id=7,
        version=2,
        trade_date="2026-12-24",
        date="2026-12-23",
    )
    assert calls.calls[0]["params"] == {
        "limit": 50,
        "offset": 0,
        "trade_date": "2026-12-24",
        "date": "2026-12-23",
    }
    assert result["fact"] is None
    assert "[invalid_argument.conflicting_trade_date]" in result["gap"]
    assert "下一步：" in result["gap"]


async def test_rule_stats_forwards_only_given_params(install) -> None:
    calls = install()
    await mcp_server.strategy_rule_stats(rule_id=7, version=2)
    assert calls.calls == [
        {
            "method": "GET",
            "path": "/api/v1/strategy/rules/7/versions/2/stats",
            "params": {},
        }
    ]
    calls = install()
    await mcp_server.strategy_rule_stats(
        rule_id=7, version=2, start_date="2026-12-01", end_date="2026-12-24"
    )
    assert calls.calls[0]["params"] == {"start_date": "2026-12-01", "end_date": "2026-12-24"}


async def test_rule_stats_default_version_and_error_gap(install) -> None:
    class _Sequence(_Recorder):
        async def __call__(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append({"method": method, "path": path, **kwargs})
            if path == "/api/v1/strategy/rules/7":
                return {
                    "fact": {"current_version": 4},
                    "gap": None,
                    "evidence": "stub",
                    "as_of": "2026-12-25T10:00:00+08:00",
                }
            return {
                "fact": {"rule_id": 7, "version": 4, "days": [], "day_count": 0},
                "gap": "所选区间内暂无该版本的信号或运行统计",
                "evidence": "stub",
                "as_of": "2026-12-25T10:00:00+08:00",
            }

    recorder = _Sequence()
    old = mcp_server._request
    mcp_server._request = recorder  # type: ignore[assignment]
    try:
        result = await mcp_server.strategy_rule_stats(rule_id=7)
    finally:
        mcp_server._request = old  # type: ignore[assignment]
    assert [c["path"] for c in recorder.calls] == [
        "/api/v1/strategy/rules/7",
        "/api/v1/strategy/rules/7/versions/4/stats",
    ]
    assert result["fact"]["day_count"] == 0
    assert result["gap"]

    install(
        error=ArenaError(
            "HTTP 422: 统计日期范围不合法", code="strategy.stats.invalid_filter"
        )
    )
    err = await mcp_server.strategy_rule_stats(rule_id=7, version=2, start_date="x")
    assert err["fact"] is None
    assert "[strategy.stats.invalid_filter]" in err["gap"]
