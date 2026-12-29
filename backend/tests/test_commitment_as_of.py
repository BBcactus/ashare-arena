"""承诺履约证据解析：MCP 信封顶层 `as_of` → 工具证据的 `data_as_of`（item 619）。"""

from __future__ import annotations

import json
from datetime import datetime

from app.agent.infrastructure.commitment_repository import _as_of_from_content
from app.shared.kernel.time import CN_TZ

STAMP = "2026-12-21T09:46:44+08:00"


def test_reads_top_level_as_of_from_dict() -> None:
    content = {"fact": {"code": "600519"}, "gap": None, "evidence": "e", "as_of": STAMP}
    assert _as_of_from_content(content) == datetime(2026, 12, 21, 9, 46, 44, tzinfo=CN_TZ)


def test_reads_top_level_as_of_from_json_string() -> None:
    content = json.dumps(
        {"fact": {"code": "600519"}, "gap": None, "evidence": "e", "as_of": STAMP}
    )
    assert _as_of_from_content(content) == datetime(2026, 12, 21, 9, 46, 44, tzinfo=CN_TZ)


def test_reads_top_level_as_of_from_text_blocks() -> None:
    raw = json.dumps({"fact": {}, "as_of": "2026-12-21T01:46:44Z"})
    content = [{"type": "text", "text": raw}]
    assert _as_of_from_content(content) == datetime(2026, 12, 21, 9, 46, 44, tzinfo=CN_TZ)


def test_nested_fact_as_of_is_not_an_envelope_time() -> None:
    """事实本体里的 as_of（如个股 item）不算信封时点；契约只认信封顶层。"""
    content = {"fact": {"as_of": STAMP}, "gap": None, "evidence": "e", "as_of": None}
    assert _as_of_from_content(content) is None


def test_missing_or_malformed_as_of_is_none() -> None:
    assert _as_of_from_content(None) is None
    assert _as_of_from_content({"fact": {}}) is None
    assert _as_of_from_content({"fact": {}, "as_of": None}) is None
    assert _as_of_from_content({"fact": {}, "as_of": ""}) is None
    assert _as_of_from_content({"fact": {}, "as_of": "not-a-time"}) is None
    assert _as_of_from_content("not json") is None
