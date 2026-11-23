"""listener 过滤 ACP 插件噪音（`app/agent/listener/runner.py`）。

ACP（billion-context）是外部上下文插件，它把压缩/缓存告警当纯文本行打到 stdout，
还会在正文里留下消息信封标签与截断残片。这些都不该进用户对话气泡。
"""
import json

from app.agent.listener.runner import PARSER_CLAUDE, StreamParser


def _feed_text(line: str) -> str:
    """喂一行，断言最多一条 delta，返回其文本（无 delta 返回空串）。"""
    parser = StreamParser(PARSER_CLAUDE)
    events = parser.feed(line)
    deltas = [str(value) for kind, value in events if kind == "delta"]
    assert len(deltas) <= 1, events
    return deltas[0] if deltas else ""


def test_acp_noop_notice_line_is_dropped() -> None:
    line = "📦 [ACP] Compression no-op: nothing was folded（noop）。\n"
    assert _feed_text(line) == ""
    assert StreamParser(PARSER_CLAUDE).feed(line) == []


def test_acp_failure_notice_line_is_dropped() -> None:
    line = (
        "❌ [ACP] Compression FAILED: no valid ranges parsed "
        "(kind=no-valid-ranges, dropped=2). Rejected entries: ...\n"
    )
    assert StreamParser(PARSER_CLAUDE).feed(line) == []


def test_acp_bracket_variants_are_dropped() -> None:
    for line in ("[ACP] cache reconciled\n", '[ACP origin=hook] something\n'):
        assert StreamParser(PARSER_CLAUDE).feed(line) == [], line


def test_truncated_envelope_fragment_is_stripped() -> None:
    line = 'tokens="95" type="text" time="2026-11-23 13:40:20">m00951 wake:428 处理完（noop）。'
    assert _feed_text(line) == "m00951 wake:428 处理完（noop）。"
    # 秒被截断的半截时间也要能剥
    line = 'tokens="95" type="text" time="2026-11-23 13:40:2">m00951 wake:428 处理完（noop）。'
    assert _feed_text(line) == "m00951 wake:428 处理完（noop）。"


def test_acp_envelope_tags_are_stripped() -> None:
    assert _feed_text('<acp tokens="12" type="text">正文</acp>') == "正文"
    assert _feed_text("<acp>正文</acp>\n") == "正文"
    # 只有标签 → 不产生 delta
    assert StreamParser(PARSER_CLAUDE).feed('<acp tokens="12" type="text"></acp>\n') == []


def test_real_content_is_not_mangled() -> None:
    table = "| 标的 | 现价 |\n|---|---|"
    assert _feed_text(table) == table
    code = '    <div class="x">持仓</div>'
    assert _feed_text(code) == code
    prose = "比较 < 和 > 时注意：a<b 不是标签。"
    assert _feed_text(prose) == prose


def test_claude_stream_json_delta_unchanged() -> None:
    line = json.dumps(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "正常正文"},
            },
        }
    )
    assert StreamParser(PARSER_CLAUDE).feed(line) == [("delta", "正常正文")]
