"""`event_list` 的增量入口（S4）：`since` / `after_id` 的透传与边界。

S4 起 prompt 不再贴最近事件，agent 靠 `event_list` 拉「自上次唤醒以来的新增」；
工具层少传一个参数，agent 就只能反复拉全量或干脆漏事件，所以这里锁死调用形态。
"""
from __future__ import annotations

from typing import Any

import pytest

from app.agent.api import mcp_server


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    box: dict[str, Any] = {}

    async def fake_request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        box.update(method=method, path=path, **kwargs)
        return {
            "fact": {"events": [{"id": 7}], "count": 1},
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-11-26T10:00:00+08:00",
        }

    monkeypatch.setattr(mcp_server, "_request", fake_request)
    return box


async def test_event_list_defaults_stay_unchanged(captured: dict[str, Any]) -> None:
    """不传增量参数时不带 since/after_id（老调用形态逐字不变）。"""
    result = await mcp_server.event_list()

    assert captured["method"] == "GET"
    assert captured["path"] == "/api/v1/events"
    assert captured["params"] == {"limit": 20}
    assert result["fact"]["count"] == 1


async def test_event_list_passes_after_id(captured: dict[str, Any]) -> None:
    await mcp_server.event_list(after_id=41, limit=5)

    assert captured["params"] == {"limit": 5, "after_id": 41}


async def test_event_list_passes_since(captured: dict[str, Any]) -> None:
    await mcp_server.event_list(since="2026-11-26T09:30:00+08:00")

    assert captured["params"] == {"limit": 20, "since": "2026-11-26T09:30:00+08:00"}


async def test_event_list_keeps_types_and_subject(captured: dict[str, Any]) -> None:
    await mcp_server.event_list(
        types="trading.order_filled, market.limit_up",
        subject_id="600000",
        after_id=9,
    )

    assert captured["params"] == {
        "limit": 20,
        "types": ["trading.order_filled", "market.limit_up"],
        "subject_id": "600000",
        "after_id": 9,
    }


async def test_event_list_passes_event_ids(captured: dict[str, Any]) -> None:
    """批次只给了编号时按 id 取回完整 payload；仍走同一个可见性过滤入口。"""
    await mcp_server.event_list(event_ids="7, 9,11", limit=3)

    assert captured["params"] == {"limit": 3, "event_ids": [7, 9, 11]}


async def test_event_list_event_ids_raise_limit_to_cover_requested_ids(
    captured: dict[str, Any],
) -> None:
    await mcp_server.event_list(event_ids=",".join(str(i) for i in range(1, 26)))

    assert captured["params"] == {
        "limit": 25,
        "event_ids": list(range(1, 26)),
    }


async def test_event_list_rejects_bad_event_ids(captured: dict[str, Any]) -> None:
    bad = await mcp_server.event_list(event_ids="7,abc")
    negative = await mcp_server.event_list(event_ids="0,-1")

    assert "event_ids" in str(bad["gap"])
    assert "正整数" in str(negative["gap"])
    assert captured == {}
