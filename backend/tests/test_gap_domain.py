"""P3.3 失败可见性：错误归一、全源失败文案、缺口记录。"""
from __future__ import annotations

from datetime import UTC

from app.marketdata.domain.gap import classify_error
from app.shared.kernel.errors import AllSourcesUnavailable


def test_classify_error_maps_common_upstream_failures() -> None:
    assert classify_error("请求超时 timeout") == "timeout"
    assert classify_error("HTTP 503 server error") == "http_5xx"
    assert classify_error("429 too many requests") == "rate_limited"
    assert classify_error("insufficient_rows: 12 < 100") == "insufficient_rows"
    assert classify_error("返回空结果") == "empty"
    assert classify_error("解析失败 json") == "parse_error"
    assert classify_error("所有源均失败") == "all_sources_failed"
    assert classify_error(None) == "all_sources_failed"


def test_all_sources_unavailable_message_is_human_readable() -> None:
    exc = AllSourcesUnavailable(
        "quote",
        attempts=[
            {"source": "eastmoney", "error": "timeout: 超时"},
            {"source": "tencent", "error": "empty: 返回空"},
        ],
    )
    text = str(exc)
    assert "quote" in text
    assert "eastmoney" in text and "tencent" in text
    assert "所有源均不可用" in text


def test_all_sources_unavailable_includes_last_ok_at() -> None:
    from datetime import datetime

    last = datetime(2026, 12, 2, 10, 28, 12, tzinfo=UTC)
    exc = AllSourcesUnavailable("kline_index", attempts=[], last_ok_at=last)
    assert "最后成功" in str(exc)
    assert exc.detail["last_ok_at"] == last.isoformat()


def test_gap_error_type_accepts_unknown_text_without_raising() -> None:
    # 记录器会把未知 error_type 兜底成 all_sources_failed（见 SqlGapRecorder.record）
    assert classify_error("某段无法归类的上游错误") == "all_sources_failed"


def test_gap_error_type_stable_for_same_input() -> None:
    assert {classify_error("超时") for _ in range(3)} == {"timeout"}
