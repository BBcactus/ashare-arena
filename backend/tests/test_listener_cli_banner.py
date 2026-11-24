"""CLI 自带公告的剥离（`app/agent/listener/banner.py` + 两条传输链路的接入点）。

Claude Code 会把「auto mode 计费变更」公告写进 assistant 文本流，claude-agent-acp
原样转成 `agent_message_chunk`，listener 收进 `text` / `done.text`，前端当正文渲染。
公告不是 agent 的回复：这里验「剥掉 + 留一条 progress + 正常文本一字不动」。
"""
import json

import pytest

from app.agent.listener.acp.transport import AcpMapper
from app.agent.listener.banner import (
    CliBannerFilter,
    banner_notice,
    is_cli_banner_paragraph,
    strip_cli_banners,
)
from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

BANNER = (
    "> **Warning:** We're changing auto mode to no longer charge for classifier requests "
    "in Claude Code. However, this session isn't eligible because your requests go through "
    "127.0.0.1:18789, which isn't compatible with this update. Auto mode works for now, and "
    "its classifier requests are billed as before. An upcoming release removes this fallback. "
    "In sessions like this one, each checked action will then be asked about or denied. To fix "
    "it and access the new version of auto mode, ask your gateway to implement: "
    "https://code.claude.com/docs/en/auto-mode-classifier-billing"
)


def _run(chunks: list[str]) -> list[tuple[str, str]]:
    """按 chunk 顺序喂给一个过滤器，收尾 flush，返回全部片段。"""
    filt = CliBannerFilter()
    pieces: list[tuple[str, str]] = []
    for chunk in chunks:
        pieces.extend(filt.feed(chunk))
    pieces.extend(filt.flush())
    return pieces


def _text(pieces: list[tuple[str, str]]) -> str:
    return "".join(piece for kind, piece in pieces if kind == "text")


def _notices(pieces: list[tuple[str, str]]) -> list[str]:
    return [piece for kind, piece in pieces if kind == "notice"]


def test_banner_paragraph_is_stripped_and_body_kept() -> None:
    pieces = _run([f"{BANNER}\n\n第一行正文\n第二行正文"])
    assert _text(pieces).strip() == "第一行正文\n第二行正文"
    notices = _notices(pieces)
    assert len(notices) == 1
    assert "已忽略 CLI 公告" in notices[0]
    assert "\n" not in notices[0]


def test_banner_after_body_is_stripped() -> None:
    pieces = _run([f"OK\n\n{BANNER}"])
    assert _text(pieces).strip() == "OK"
    assert len(_notices(pieces)) == 1


def test_banner_only_leaves_empty_text() -> None:
    pieces = _run([f"\n\n{BANNER}\n\n"])
    assert _text(pieces).strip() == ""
    assert len(_notices(pieces)) == 1


def test_banner_split_across_chunks_is_stripped() -> None:
    pieces = _run([BANNER[:40], BANNER[40:120], BANNER[120:] + "\n\n正文"])
    assert _text(pieces).strip() == "正文"
    assert len(_notices(pieces)) == 1


def test_normal_text_is_untouched() -> None:
    text = "正常文本，一字不动。\n\n> 引用一句话\n\nWarning: 这是普通提醒，没有公告特征。"
    pieces = _run([text])
    assert _text(pieces) == text
    assert _notices(pieces) == []


def test_warning_without_banner_hint_is_untouched() -> None:
    text = "开始\n\n> **Warning:** 磁盘空间不足，请清理。"
    assert _text(_run([text])) == text


def test_is_cli_banner_paragraph() -> None:
    assert is_cli_banner_paragraph(BANNER)
    assert not is_cli_banner_paragraph("Warning: 磁盘空间不足")
    assert not is_cli_banner_paragraph("正文里提到 auto mode 但没告警段首")


def test_banner_notice_is_single_line() -> None:
    notice = banner_notice(BANNER)
    assert notice.startswith("已忽略 CLI 公告：Warning: We're changing auto mode")
    assert "\n" not in notice


def test_acp_mapper_strips_banner_chunk() -> None:
    mapper = AcpMapper("claude")

    def chunk(text: str) -> list:
        return mapper.map_update(
            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        )

    events = chunk(f"{BANNER}\n\n") + chunk("这是真正的回复")
    texts = "".join(event.payload["text"] for event in events if event.kind == "text")
    assert "auto mode" not in texts
    assert texts.strip() == "这是真正的回复"
    progresses = [
        event.payload["message"]
        for event in events
        if event.kind == "progress"
    ]
    assert progresses and "已忽略 CLI 公告" in progresses[0]


def test_cli_parser_strips_banner_delta() -> None:
    def line(text: str) -> str:
        return json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": text},
                },
            }
        )

    parser = StreamParser(PARSER_CLAUDE)
    events = parser.feed(line(BANNER)) + parser.feed(line("\n\n真正的回复")) + parser.flush()
    deltas = "".join(str(value) for kind, value in events if kind == "delta")
    assert deltas.strip() == "真正的回复"
    assert any(
        kind == "progress" and "已忽略 CLI 公告" in str(value) for kind, value in events
    )


@pytest.mark.parametrize("prefix", ["> **Warning:**", "> Warning:", "**Warning:**", "Warning:"])
def test_banner_prefix_variants(prefix: str) -> None:
    paragraph = f"{prefix} auto mode 计费变了，Claude Code 不再收分类器费用。"
    pieces = _run([f"{paragraph}\n\n正文"])
    assert _text(pieces).strip() == "正文"
    assert len(_notices(pieces)) == 1


def test_paragraph_break_split_across_chunks() -> None:
    # partial 模式下 `\n\n` 会被拆到两个 delta：段落起点判断不能只看当前 chunk
    pieces = _run(["正文A\n", "\n", *BANNER, "\n\n正文B"])
    assert _text(pieces) == "正文A\n\n正文B"
    assert len(_notices(pieces)) == 1


def test_keyword_split_across_chunks_with_later_paragraph() -> None:
    # 关键字被 chunk 拦腰截断，同一 chunk 里后面还有别的段落
    pieces = _run(["> **Warn", "ing:** Claude Code 公告\n\n正文"])
    assert _text(pieces).strip() == "正文"
    assert len(_notices(pieces)) == 1


def test_strip_cli_banners_for_stdout_fallback() -> None:
    clean, notices = strip_cli_banners(f"\n\n{BANNER}\n\n")
    assert clean.strip() == ""
    assert len(notices) == 1
    clean, notices = strip_cli_banners("正文\n\n" + BANNER)
    assert clean.strip() == "正文"
    assert notices
