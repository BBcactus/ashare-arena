"""P3.3 失败可见性：错误归一、全源失败文案、缺口记录。"""
from __future__ import annotations

from datetime import UTC

from app.marketdata.domain.gap import classify_error, classify_exception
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


def test_classify_error_maps_unit_guard_rejection() -> None:
    """单位守卫拒收不是「全源失败」：文本里没有源失败的语义，别让它冒充 fail。

    两融单位守卫的 gap 文案形如「N 行金额数量级不像「元」，已跳过：…」。
    """
    assert (
        classify_error("2 行金额数量级不像「元」，已跳过：2026-11-27, 2026-12-02")
        == "unit_mismatch"
    )


def test_unit_guard_message_with_amount_magnitudes_is_not_http_5xx_or_blocked() -> None:
    """真实两融文案带原始金额：`1900500000000.0` 含 `500`、`403000000000` 含 `403`。

    旧实现先匹配 500/502/503/504/403，把单位拒收误判成 http_5xx / blocked；
    unit_mismatch 必须排在金额数字之前判定。
    """
    text = (
        "两融金额数量级不像契约口径「元」（疑似把亿元写成了元）："
        "2026-12-02 balance=1900500000000.0 finance=403000000000 "
        "securities=1900000000000.0；元口径单日两融余额应在万亿量级"
    )
    assert "500" in text and "403" in text  # 前提：文案确实含会被旧顺序抢走的数字
    assert classify_error(text) == "unit_mismatch"


def test_all_sources_unavailable_message_does_not_masquerade_as_timeout_or_5xx() -> None:
    """`AllSourcesUnavailable` 的文案含各源失败原因（timeout/502），必须归 all_sources_failed。

    旧实现先扫文本 marker，把全源失败归成 timeout/http_5xx → 16:30 守卫只发 warn，
    真实全挂不发 fail 告警。
    """
    exc = AllSourcesUnavailable(
        "quote",
        attempts=[
            {"source": "eastmoney", "error": "timeout: 请求超时"},
            {"source": "tencent", "error": "502 server error"},
        ],
    )
    text = str(exc)
    assert "timeout" in text and "502" in text  # 前提：文案确实含源内标记

    # 结构化传入异常类型：显式类型优先于文本 marker。
    assert classify_exception(exc) == "all_sources_failed"
    assert (
        classify_error(text, error_type=classify_exception(exc))
        == "all_sources_failed"
    )
    # 即使调用方只给文案（历史路径），canonical 文案也不能被 timeout/502 抢走。
    assert classify_error(text) == "all_sources_failed"


def test_explicit_error_type_wins_over_text_markers() -> None:
    """调用方能按异常类型/ToolResult 传结构化类型时，不再解析文本。"""
    assert classify_error("请求超时 timeout", error_type="unit_mismatch") == "unit_mismatch"
    # 异常 code 也接受：all_sources_unavailable → all_sources_failed
    assert (
        classify_error("HTTP 503 server error", error_type="all_sources_unavailable")
        == "all_sources_failed"
    )
    # 显式 all_sources_failed 直接透传
    assert classify_error("余额不足", error_type="all_sources_failed") == "all_sources_failed"


def test_real_timeout_and_5xx_keep_their_own_types() -> None:
    """真正的源内失败仍各自归类（不能被 all_sources_failed / unit_mismatch 吞掉）。"""
    assert classify_error("TimeoutError: request timed out") == "timeout"
    assert classify_error("HTTP 502 Bad Gateway") == "http_5xx"
    assert classify_error("HTTP 403 forbidden") == "blocked"
    assert classify_error("429 Too Many Requests") == "rate_limited"
    assert classify_exception(RuntimeError("boom")) is None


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
