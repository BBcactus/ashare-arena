"""M2 唤醒摘要 prompt 渲染 + MCP `stream_read` 工具校验测试（item 630）。"""
from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server
from app.agent.listener import __version__ as listener_version
from app.agent.listener.prompt import (
    MARKET_STREAM_TITLE,
    QUOTE_STREAM_SUMMARY_HARD_MAX_CHARS,
    QUOTE_STREAM_SUMMARY_MAX_CHARS,
    WakeContext,
    _market_stream_text,
    _stream_summary_lines,
    build_prompt,
    build_resume_sections,
    split_prompt,
    static_fingerprint,
    wake_context,
)


def _ctx(**overrides: Any) -> WakeContext:
    base: dict[str, Any] = {
        "agent_id": "agent-1",
        "agent_name": "grunt",
        "session_id": "wake:1",
        "origin": "rule:limit_up",
        "access": "held",
        "event_type": "market.limit_up_pool",
        "event_payload": {},
        "now_text": "2026-12-24 10:00 (Asia/Shanghai)",
    }
    base.update(overrides)
    return WakeContext(**base)


def _summary(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "ok",
        "reason": "",
        "source": "tencent",
        "as_of": "2026-12-24T10:00:15+08:00",
        "max_chars": 800,
        "max_symbols": 5,
        "lines": [
            (
                "- 行情流入口快照（非查询上限）：来源 tencent，as_of 10:00:15，新鲜，"
                "seq 10，窗口 60s；重点 1/1 只；更多/更长窗口/原始短窗用 stream_read"
            ),
            "- 600000 10.09 +2.00%｜异动:窗内异动｜60s +0.68%｜失衡 +0.33",
        ],
        "gaps": [],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- prompt 渲染


def test_stream_summary_absent_keeps_prompt_byte_identical() -> None:
    default_ctx = _ctx()
    assert _stream_summary_lines(default_ctx) == []
    assert _market_stream_text(default_ctx) == ""
    assert build_prompt(default_ctx) == build_prompt(_ctx(stream_summary=None))
    assert MARKET_STREAM_TITLE not in split_prompt(default_ctx).dynamic


def test_stream_summary_renders_into_dynamic_section_only() -> None:
    ctx = _ctx(stream_summary=_summary())
    lines = _stream_summary_lines(ctx)
    assert len(lines) == 2
    text = _market_stream_text(ctx)
    assert text.startswith(MARKET_STREAM_TITLE)
    assert "stream_read" in text
    prompt = build_prompt(ctx)
    assert "行情流入口快照" in prompt
    assert "600000" in prompt
    sections = build_resume_sections(ctx)
    assert any(section.key == "market_stream" for section in sections)
    # 动态段不进静态指纹（每轮快照不应打穿 prompt 缓存）
    with_summary = split_prompt(ctx)
    without = split_prompt(_ctx())
    assert static_fingerprint(with_summary.static) == static_fingerprint(without.static)
    assert "行情流入口快照" not in with_summary.static
    assert "行情流入口快照" in with_summary.dynamic


def test_stream_summary_renders_even_without_quote_snapshot() -> None:
    ctx = _ctx(quote_snapshot=None, stream_summary=_summary())
    assert _market_stream_text(ctx).startswith(MARKET_STREAM_TITLE)


def test_stream_summary_listener_side_caps_length() -> None:
    long_line = "- 600000 " + "异动" * 500
    payload = _summary(lines=[long_line, long_line])
    default_ctx = _ctx(stream_summary=payload)
    lines = _stream_summary_lines(default_ctx)
    text = "\n".join(lines)
    assert len(text) <= QUOTE_STREAM_SUMMARY_MAX_CHARS
    assert text.endswith("…")

    huge = _summary(max_chars=999_999, lines=[long_line, long_line])
    giant_ctx = _ctx(stream_summary=huge)
    giant_text = "\n".join(_stream_summary_lines(giant_ctx))
    assert len(giant_text) <= QUOTE_STREAM_SUMMARY_HARD_MAX_CHARS


def test_stream_summary_empty_lines_fall_back_to_explicit_reason() -> None:
    ctx = _ctx(stream_summary={"status": "disabled", "lines": []})
    lines = _stream_summary_lines(ctx)
    assert lines == ["- 行情流：disabled（无摘要数据，非 0）"]
    ctx2 = _ctx(stream_summary={"status": "outside_trading", "reason": "非连续竞价时段", "lines": []})
    assert "非连续竞价时段" in _stream_summary_lines(ctx2)[0]


def test_wake_context_maps_stream_summary() -> None:
    item = {
        "agent_id": "1",
        "session_id": "s",
        "origin": "schedule",
        "access": "held",
        "event_type": "schedule.due",
        "event_payload": {},
        "stream_summary": _summary(),
    }
    ctx = wake_context(item, {"name": "a"}, {}, now_text="now")
    assert ctx.stream_summary is not None
    assert ctx.stream_summary["status"] == "ok"
    bad = dict(item, stream_summary="not-a-dict")
    assert wake_context(bad, {"name": "a"}, {}, now_text="now").stream_summary is None


def test_listener_version_bumped_for_summary_support() -> None:
    # 只守下界：item 630 起 2.2.32 带 stream_summary，后续片继续递增版本不应把本测试弄红
    current = tuple(int(part) for part in listener_version.split("."))
    assert current >= (2, 2, 32), listener_version


# ---------------------------------------------------------------- MCP stream_read


@pytest.mark.asyncio
async def test_stream_read_mcp_forwards_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def _fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((method, path, kwargs))
        return {
            "fact": {"scope": "codes", "series": []},
            "gap": None,
            "evidence": "test",
            "as_of": "2026-12-24T10:00:15+08:00",
        }

    monkeypatch.setattr(mcp_server, "_request", _fake_request)
    result = await mcp_server.stream_read(
        codes="600000,000001",
        window_seconds=90,
        fields="tick",
        raw=False,
        sample_seconds=15,
    )
    assert result["fact"]["scope"] == "codes"
    method, path, kwargs = calls[-1]
    assert (method, path) == ("GET", "/api/v1/market/stream")
    assert kwargs["params"] == {
        "window_seconds": 90,
        "raw": False,
        "codes": "600000,000001",
        "fields": "tick",
        "sample_seconds": 15,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"window_seconds": 29}, "invalid_argument.window_out_of_range"),
        ({"window_seconds": 1801}, "invalid_argument.window_out_of_range"),
        ({"raw": True, "window_seconds": 60}, "invalid_argument.raw_window_too_large"),
        ({"raw": True, "sample_seconds": 3}, "invalid_argument.conflicting_argument"),
        ({"sample_seconds": 2}, "invalid_argument.bad_sample"),
        ({"scope": "all"}, "invalid_argument.bad_scope"),
        ({"codes": ",".join(f"{600000 + i}" for i in range(21))}, "invalid_argument.too_many_codes"),
        (
            {"codes": "600000,000001,600002,600003", "raw": True, "window_seconds": 30},
            "invalid_argument.raw_codes_too_many",
        ),
        ({"fields": "tick,level2"}, "invalid_argument.bad_fields"),
        ({"fields": ","}, "invalid_argument.bad_fields"),
    ],
)
async def test_stream_read_mcp_validation_returns_gap(
    kwargs: dict[str, Any], code: str
) -> None:
    result = await mcp_server.stream_read(**kwargs)
    assert result["fact"] is None
    assert code in result["gap"]
    assert "未发出上游请求" in result["evidence"]


@pytest.mark.asyncio
async def test_stream_read_mcp_maps_rest_error_to_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        raise mcp_server.ArenaError(
            "HTTP 401: 未认证", code="auth.unauthorized", detail=None
        )

    monkeypatch.setattr(mcp_server, "_request", _boom)
    result = await mcp_server.stream_read(scope="agent")
    assert result["fact"] is None
    assert "auth.unauthorized" in result["gap"]
    assert "MCP → REST" in result["evidence"]
