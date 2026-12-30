"""上下文读接口（item 243 S2）的纯函数用例：分组、未发送备选、工具分页、老分组下线。

不连库的部分放这里：`context_audit` 是纯整形，用 `SimpleNamespace` 造行就够；
真库的分组/默认过滤行为在 `test_agent_context_read_db.py` 里另测。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.agent.api import admin_context_routes
from app.agent.application.context_audit import (
    UNGROUPED_KEY,
    decode_session_cursor,
    encode_session_cursor,
    event_item,
    parse_session_key,
    prompt_context,
    prompt_section,
    run_context_payload,
    session_item,
    session_key,
    tool_payload,
    turn_items,
)
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.kernel.errors import InvalidArgument, NotFound

T0 = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)
EXPECTED_PERMISSION = "agent:prompt:read"


def _principal() -> AdminPrincipal:
    user = AdminUser(
        id="u-probe",
        username="analyst",
        display_name=None,
        role="analyst",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    permissions: tuple[str, ...] = (EXPECTED_PERMISSION,)
    return AdminPrincipal(
        user=user,
        role=AdminRole("analyst", None, permissions),
        session_id="s-probe",
        permissions=permissions,
    )


def _row(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": 1,
        "agent_id": 7,
        "run_id": 1,
        "session_id": "wake:1",
        "batch_id": "turn-run-1",
        "variant": "full",
        "attempt": 0,
        "used": True,
        "fallback": False,
        "rotated": False,
        "transport": "acp",
        "cli": "claude",
        "listener_version": "0.3.0",
        "origin": "scheduler",
        "access": "held",
        "trigger_event_id": None,
        "content": "",
        "content_chars": 0,
        "content_sha256": "x" * 64,
        "truncated": False,
        "sections": [],
        "system_channel": "acp_session_new",
        "system_chars": 120,
        "context_session_id": "sess-A",
        "reported_at": T0,
        "ingested_at": T0,
        "session_info": {},
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _event(
    *,
    id: int,
    kind: str,
    payload: dict[str, Any],
    sequence: int | None = None,
    at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=id,
        conversation_id=1,
        batch_id="turn-run-1",
        sequence=sequence if sequence is not None else id,
        kind=kind,
        payload=payload,
        source_event_id=None,
        created_at=at or T0,
    )


def _aggregate(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "context_session_id": "sess-A",
        "turns": 2,
        "prompt_rows": 3,
        "full_used": 1,
        "resume_used": 1,
        "unused_full": 1,
        "first_at": T0,
        "last_at": T0 + timedelta(minutes=30),
        "token_total": 300,
        "token_min": 100,
        "token_samples": 2,
        "load_failed": 0,
        "origins": {"scheduler": 1, "human": 1},
        "latest": {
            "cli": "claude",
            "transport": "acp",
            "listener_version": "0.3.0",
            "session_info": {"total_tokens": 300},
            "ingested_at": T0 + timedelta(minutes=30),
            "prompt_id": 3,
        },
        "latest_full": {
            "cli": "claude",
            "transport": "acp",
            "listener_version": "0.3.0",
            "session_info": {"verdict": "system 段变更", "total_tokens": 300},
            "ingested_at": T0,
            "prompt_id": 1,
        },
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- 轮次分组


def test_turn_items_separates_unused_full_alternate() -> None:
    """续用轮：resume 是实际发送的，full 是未发送的备选，两者不许混成一列。"""
    rows = [
        _row(id=1, run_id=11, variant="full", used=False, sections=[]),
        _row(
            id=2,
            run_id=11,
            variant="resume",
            used=True,
            ingested_at=T0 + timedelta(seconds=1),
        ),
    ]
    turns = turn_items(rows)

    assert len(turns) == 1
    turn = turns[0]
    assert turn["used"] is not None
    assert turn["used"]["variant"] == "resume"
    assert turn["used"]["used"] is True
    assert [v["variant"] for v in turn["variants"]] == ["full", "resume"]
    # 未发送的 full 只能待在 variants 里，并且单独计数
    assert [v["used"] for v in turn["variants"]] == [False, True]
    assert turn["unused_full"] == 1


def test_turn_items_groups_by_run_not_batch_and_orders_desc() -> None:
    rows = [
        _row(id=1, run_id=11, batch_id="turn-run-11", ingested_at=T0),
        _row(
            id=2,
            run_id=12,
            batch_id="turn-run-12",
            ingested_at=T0 + timedelta(minutes=5),
            session_id="wake:2",
        ),
        # 同一轮的重试（attempt=1）不许被算成两轮
        _row(
            id=3,
            run_id=12,
            batch_id="turn-run-12",
            attempt=1,
            ingested_at=T0 + timedelta(minutes=6),
            session_id="wake:2",
        ),
    ]

    turns = turn_items(rows)

    assert [turn["run_id"] for turn in turns] == [12, 11]
    latest = turns[0]
    assert latest["used"]["prompt_id"] == 3
    assert [v["attempt"] for v in latest["variants"]] == [0, 1]
    assert latest["tool_calls"] is None  # 没传 tool_counts 时不编 0


def test_turn_items_without_run_falls_back_to_session_id() -> None:
    rows = [
        _row(id=1, run_id=None, session_id="wake:9"),
        _row(id=2, run_id=None, session_id="wake:9", variant="resume"),
    ]
    turns = turn_items(rows)
    assert len(turns) == 1
    assert turns[0]["run_id"] is None
    assert turns[0]["used"]["variant"] == "resume"


# ---------------------------------------------------------------- 未分组桶


def test_session_item_marks_ungrouped_without_faking_id() -> None:
    item = session_item(_aggregate(context_session_id=None, latest={}, latest_full={}))

    assert item["context_session_id"] is None
    assert item["reported"] is False
    assert item["session_key"] == UNGROUPED_KEY
    assert parse_session_key(UNGROUPED_KEY) is None
    assert session_key(None) == UNGROUPED_KEY
    assert session_key("sess-A") == "sess-A"
    assert parse_session_key("sess-A") == "sess-A"


def test_session_item_counts_tokens_duration_and_verdict() -> None:
    item = session_item(_aggregate())

    assert item["turns"] == 2
    assert item["prompt_rows"] == 3
    # 全量/续用只数 used=true；未发送的备选单独一列
    assert (item["full_used"], item["resume_used"], item["unused_full"]) == (1, 1, 1)
    assert item["tokens"] == {"total": 300, "delta": 200, "samples": 2}
    assert item["duration_seconds"] == 30 * 60
    assert item["last_verdict"] == "system 段变更"
    assert item["origins"] == {"scheduler": 1, "human": 1}
    assert item["first_at"] == "2026-11-26T09:00:00+08:00"


def test_session_and_turn_items_expose_observed_transport_and_resume_capability() -> None:
    """Admin 最新会话/轮次展示传输握手事实，不按 cli 名字推断 resume 能力。"""
    agg = _aggregate()
    agg["latest"] = {
        **agg["latest"],
        "transport": "acp",
        "cli": "dsh",
        "session_info": {
            "session_action": "resumed",
            "resume_supported": True,
            "resume_method": "session/resume",
        },
    }
    item = session_item(agg)
    assert item["transport"] == "acp" and item["cli"] == "dsh"
    assert item["last_session_action"] == "resumed"
    assert item["resume_supported"] is True
    assert item["resume_method"] == "session/resume"

    # 尚未收到任何传输层回调上报：必须保持 unknown（None），不能按 cli 猜
    unknown = session_item(_aggregate(latest={"cli": "dsh", "transport": "acp", "session_info": {}}))
    assert unknown["last_session_action"] is None
    assert unknown["resume_supported"] is None
    assert unknown["resume_method"] is None

    rows = [
        _row(
            id=1,
            run_id=8,
            session_info={
                "session_action": "new",
                "resume_supported": True,
                "resume_method": "session/resume",
            },
        ),
        _row(
            id=2,
            run_id=7,
            variant="resume",
            system_channel="acp_session_reused",
            session_info={
                "session_action": "resumed",
                "resume_supported": True,
                "resume_method": "session/resume",
            },
        ),
    ]
    turns = {turn["run_id"]: turn for turn in turn_items(rows)}
    assert turns[8]["session_action"] == "new"
    assert turns[8]["resume_supported"] is True
    assert turns[8]["resume_method"] == "session/resume"
    assert turns[7]["session_action"] == "resumed"
    # 旧记录没有 capability 字段时保持 unknown
    legacy = turn_items([_row(run_id=9, session_info={})])[0]
    assert legacy["session_action"] is None
    assert legacy["resume_supported"] is None
    assert legacy["resume_method"] is None


# ---------------------------------------------------------------- 单轮


def test_prompt_context_slices_sections_and_marks_sent() -> None:
    row = _row(
        id=5,
        used=False,
        content="你是谁工具收尾",
        sections=[
            {"key": "who", "title": "角色", "source": "static", "start": 0, "end": 2},
            {"key": "situation", "title": "局势", "source": "dynamic", "start": 2, "end": 5},
        ],
    )

    detail = prompt_context(row, include_content=True)

    assert detail["sent"] is False
    assert [s["text"] for s in detail["sections"]] == ["你是", "谁工具"]
    assert [s["segment"] for s in detail["sections"]] == ["static", "dynamic"]
    assert detail["segment_totals"] == {
        "static_chars": 2,
        "dynamic_chars": 3,
        "static_sections": 1,
        "dynamic_sections": 1,
    }
    assert detail["content"] == "你是谁工具收尾"


def test_prompt_context_without_content_keeps_only_offsets() -> None:
    row = _row(
        content="abcdef",
        sections=[{"key": "tools", "start": 0, "end": 3}],
    )

    detail = prompt_context(row, include_content=False)

    assert "content" not in detail
    assert "text" not in detail["sections"][0]
    assert detail["sections"][0]["chars"] == 3


def test_run_context_payload_separates_sent_and_alternates() -> None:
    prompts = [
        _row(id=1, variant="full", used=False),
        _row(id=2, variant="resume", used=True),
    ]

    fact = run_context_payload(
        run=None,
        prompts=prompts,
        messages=[],
        events=[],
        kind_counts={},
        include_content=False,
        tool_page=1,
        tool_page_size=50,
    )

    assert [p["variant"] for p in fact["sent"]] == ["resume"]
    assert [p["variant"] for p in fact["alternates"]] == ["full"]
    assert all(p["sent"] for p in fact["sent"])
    assert all(not p["sent"] for p in fact["alternates"])
    # 平台唤醒轮没有 user 消息：要说明，不能当成数据缺失
    assert fact["messages"]["user"] == []
    assert "没有用户消息" in (fact["gap"] or "")


def test_run_context_payload_flags_missing_used_variant() -> None:
    fact = run_context_payload(
        run=None,
        prompts=[_row(id=1, variant="full", used=False)],
        messages=[],
        events=[],
        kind_counts={},
        include_content=False,
        tool_page=1,
        tool_page_size=50,
    )
    assert fact["sent"] == []
    assert "没有任何 `used=true`" in (fact["gap"] or "")


# ---------------------------------------------------------------- 工具配对与分页


def test_tool_payload_pairs_calls_with_results_and_paginates() -> None:
    events = []
    for index in range(5):
        call_id = f"call-{index}"
        events.append(
            _event(
                id=index * 2 + 1,
                kind="tool_call",
                payload={
                    "call_id": call_id,
                    "name": f"tool_{index}",
                    "status": "pending",
                    "input": {"n": index},
                },
            )
        )
        events.append(
            _event(
                id=index * 2 + 2,
                kind="tool_result",
                payload={
                    "call_id": call_id,
                    "status": "ok",
                    "content": f"result-{index}",
                    "truncated": False,
                    "bytes": 8,
                },
            )
        )

    fact = tool_payload(events, include_content=False, page=2, page_size=2)

    assert fact["pagination"] == {
        "page": 2,
        "page_size": 2,
        "total": 5,
        "total_pages": 3,
    }
    assert [item["call_id"] for item in fact["items"]] == ["call-2", "call-3"]
    assert all(item["status"] == "ok" for item in fact["items"])
    assert fact["items"][0]["result"]["content"] == "result-2"
    assert fact["items"][0]["input"] == {"n": 2}


def test_tool_payload_keeps_call_without_result() -> None:
    events = [
        _event(
            id=1,
            kind="tool_call",
            payload={"call_id": "c1", "name": "read", "status": "running"},
        )
    ]

    fact = tool_payload(events, include_content=False, page=1, page_size=50)

    assert fact["items"][0]["status"] == "running"
    assert fact["items"][0]["result"] is None


def test_tool_payload_truncates_large_result_by_default() -> None:
    long_text = "x" * 5000
    events = [
        _event(
            id=1,
            kind="tool_result",
            payload={"call_id": "c1", "status": "ok", "content": long_text},
        )
    ]

    default = tool_payload(events, include_content=False, page=1, page_size=50)
    full = tool_payload(events, include_content=True, page=1, page_size=50)

    assert default["items"][0]["result"]["chars"] == 5000
    assert len(default["items"][0]["result"]["content"]) == 600
    assert default["items"][0]["result"]["truncated"] is True
    assert len(full["items"][0]["result"]["content"]) == 5000
    assert full["items"][0]["result"]["truncated"] is False


def test_event_item_moves_content_out_of_payload() -> None:
    item = event_item(
        _event(
            id=1,
            kind="tool_result",
            payload={"call_id": "c1", "status": "ok", "content": "y" * 1000},
        ),
        include_content=False,
    )

    assert item["chars"] == 1000
    assert len(item["content"]) == 600
    assert item["content_truncated"] is True
    assert "content" not in item["payload"]


def test_event_item_gates_text_and_thinking_payloads() -> None:
    """`text` 是 listener 的正文键：提升到 `content` 并跟着 600 字符闸走。

    `thinking`/`delta` 留在 payload 里，但同样只给预览——否则 4000 字的 payload
    原样返回，`include=content` 这道闸就形同虚设。
    """
    text_item = event_item(
        _event(id=2, kind="text", payload={"text": "t" * 1000}),
        include_content=False,
    )
    assert text_item["chars"] == 1000
    assert len(text_item["content"]) == 600
    assert text_item["content_truncated"] is True
    assert "text" not in text_item["payload"]

    full = event_item(
        _event(id=2, kind="text", payload={"text": "t" * 1000}),
        include_content=True,
    )
    assert full["content"] == "t" * 1000

    thinking = event_item(
        _event(id=3, kind="thinking", payload={"thinking": "z" * 1000}),
        include_content=False,
    )
    assert thinking["chars"] == 0
    assert thinking["payload"]["thinking_chars"] == 1000
    assert len(thinking["payload"]["thinking"]) == 600
    assert thinking["payload"]["thinking_truncated"] is True


# ---------------------------------------------------------------- 游标 / 参数


def test_session_cursor_roundtrip() -> None:
    cursor = encode_session_cursor(T0, "sess-A")
    assert decode_session_cursor(cursor) == (T0, "sess-A")
    assert decode_session_cursor(encode_session_cursor(T0, None)) == (T0, None)


@pytest.mark.parametrize("value", ["!!!", "bm90LWpzb24", "eyJ0IjoiMjAyNi0xMS0yNlQwMTowMDowMCJ9"])
def test_session_cursor_rejects_bad_values(value: str) -> None:
    with pytest.raises(InvalidArgument):
        decode_session_cursor(value)


def test_include_content_rejects_unknown_value() -> None:
    assert admin_context_routes._include_content(None) is False
    assert admin_context_routes._include_content("content") is True
    with pytest.raises(InvalidArgument):
        admin_context_routes._include_content("content,tools")


def test_detail_route_rejects_retired_ungrouped_key() -> None:
    """老分组深链 404（不碰库）：给机器可读原因，不返回混在一起的历史轮次。"""
    with pytest.raises(NotFound) as retired:
        asyncio.run(admin_context_routes.get_context_session(7, UNGROUPED_KEY, _principal()))
    assert retired.value.code == "not_found"
    assert retired.value.detail["reason"] == "ungrouped_retired"
    # 桶里可能有「CLI 新开会话首轮」这类当前数据：404 必须给出还能怎么看，不然像数据丢了。
    assert "runs/{run_id}/context" in retired.value.detail["hint"]


def test_context_routes_require_agent_prompt_read() -> None:
    expected_paths = {
        "/api/v1/admin/agents/{agent_id}/context-sessions",
        "/api/v1/admin/agents/{agent_id}/context-sessions/{session_key}",
        "/api/v1/admin/runs/{run_id}/context",
        "/api/v1/admin/runs/{run_id}/prompts/{prompt_id}/sections/{section_index}",
        "/api/v1/admin/runs/{run_id}/events",
    }
    routes = {route.path: route for route in admin_context_routes.router.routes}

    assert expected_paths == set(routes)
    for path, route in routes.items():
        permissions = {
            dependant.call.permission
            for dependant in route.dependant.dependencies
            if hasattr(dependant.call, "permission")
        }
        assert permissions == {EXPECTED_PERMISSION}, path


def test_section_read_returns_only_requested_unicode_slice() -> None:
    row = _row(
        content="## 标题\n鲸🐳你好\n\n第二段",
        sections=[
            {"key": "one", "title": "标题", "start": 0, "end": 11},
            {"key": "two", "title": "第二段", "start": 13, "end": 16},
        ],
    )
    result = prompt_section(row, 0)
    assert result["text"] == row.content[:11]
    assert "第二段" not in result["text"]
    for index in (-1, 2):
        with pytest.raises(NotFound):
            prompt_section(row, index)


def test_turn_usage_comes_from_run_record_not_context_cumulative_total() -> None:
    row = _row(session_info={"total_tokens": 999999})
    run = SimpleNamespace(
        token_measured=True,
        token_input=300,
        token_output=10,
        token_cache_read=80,
        token_cache_write=20,
    )
    turn = turn_items([row], {1: run})[0]
    assert turn["usage"]["input"] == 300
    assert turn["usage"]["cache_read"] == 80
    assert turn["usage"]["measured"] is True
    assert turn_items([row])[0]["usage"] is None


# ---------------------------------------------------------------- P2 重复工具/锚点


def test_repeated_tool_counts_only_names_called_more_than_once() -> None:
    from app.agent.application.context_audit import repeated_tool_counts

    assert repeated_tool_counts({"agenda_list": 4, "quote_get": 1, "kline_get": 2}) == [
        {"name": "agenda_list", "count": 4},
        {"name": "kline_get", "count": 2},
    ]
    assert repeated_tool_counts({}) == []


def test_run_context_payload_reports_repeated_tools() -> None:
    events = [
        _event(id=1, kind="tool_call", payload={"call_id": "c1", "name": "agenda_list"}),
        _event(id=2, kind="tool_result", payload={"call_id": "c1", "content": "{}"}),
        _event(id=3, kind="tool_call", payload={"call_id": "c2", "name": "agenda_list"}),
        _event(id=4, kind="tool_result", payload={"call_id": "c2", "content": "{}"}),
        _event(id=5, kind="tool_call", payload={"call_id": "c3", "name": "quote_get"}),
    ]
    fact = run_context_payload(
        run=None,
        prompts=[_row(id=1, variant="resume", used=True)],
        messages=[],
        events=events,
        kind_counts={},
        include_content=False,
        tool_page=1,
        tool_page_size=50,
    )
    assert fact["repeated_tools"] == [{"name": "agenda_list", "count": 2}]


def test_turn_items_exposes_repeated_tools() -> None:
    row = _row(run_id=1, batch_id="batch-1", variant="resume", used=True)
    turn = turn_items(
        [row],
        {},
        {"batch-1": 3},
        {"batch-1": {"agenda_list": 2, "quote_get": 1}},
    )[0]
    assert turn["tool_calls"] == 3
    assert turn["repeated_tools"] == [{"name": "agenda_list", "count": 2}]


def test_prompt_context_marks_short_dedup_anchor_section() -> None:
    row = _row(
        content="配置未变（版本 abcdef123456）",
        sections=[
            {"key": "current_config", "start": 0, "end": 15},
            {"key": "role", "start": 0, "end": 15},
        ],
    )
    detail = prompt_context(row, include_content=False)
    flags = {item["key"]: item["anchor"] for item in detail["sections"]}
    assert flags == {"current_config": True, "role": False}
