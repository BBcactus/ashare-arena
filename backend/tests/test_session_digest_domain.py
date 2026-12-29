"""会话摘要的纯规则（不连库）：结构摘要的可追溯性、边界与无模型退化形态。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.agent.domain.session_digest import (
    MAX_DIGEST_BYTES,
    DigestMessage,
    build_structural_digest,
    digest_dedupe_key,
    digest_path,
    is_session_path,
    line_slug,
    redact_secrets,
)
from app.agent.domain.session_recall import (
    has_message_reference,
    needs_recall,
    recall_terms,
    render_recall_block,
    snippet,
)

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


def _msg(seq: int, role: str, content: str, **kw) -> DigestMessage:
    return DigestMessage(
        seq=seq,
        role=role,
        content=content,
        created_at=NOW + timedelta(minutes=seq),
        recalled=kw.get("recalled", False),
    )


def test_digest_paths_and_dedupe_key_are_stable() -> None:
    assert is_session_path("memory/session/2026-12-16-main-1-2.md")
    assert not is_session_path("memory/risk-rules.md")
    assert line_slug("") == "main"
    assert line_slug("room:42") == "room-42"
    assert (
        digest_path(NOW, "room:42", 3, 9)
        == "memory/session/2026-12-16-room-42-3-9.md"
    )
    # 同一区间重复生成 → 同一幂等键（worker 崩溃重跑不会写第二份）
    assert digest_dedupe_key("a", "", 3, 9) == "session_digest:a:main:3:9"
    assert digest_dedupe_key("a", "", 3, 9) == digest_dedupe_key("a", "", 3, 9)


def test_structural_digest_keeps_both_roles_and_recalled_mark() -> None:
    text = build_structural_digest(
        [
            _msg(1, "user", "上次说好跌破 10 日线就减仓，明天记得提醒我"),
            _msg(2, "agent", "结论：跌破 10 日线减仓一半，明天盘前提醒"),
            _msg(3, "user", "这条不算数了", recalled=True),
            _msg(4, "system", "系统日志不该进摘要"),
        ],
        line="",
        visibility="private",
        start_seq=1,
        end_seq=4,
        generated_at=NOW,
    )
    assert text.startswith("---")
    assert "title: 会话摘要" in text
    assert "source: session_digest" in text
    assert "range: 1-4" in text
    assert "generator: structural" in text
    assert "上次说好跌破 10 日线" in text
    assert "结论：跌破 10 日线减仓一半" in text
    assert "已撤回：1 条" in text
    assert "这条不算数了" not in text
    assert "系统日志不该进摘要" not in text
    assert len(text.encode("utf-8")) <= MAX_DIGEST_BYTES


def test_structural_digest_stays_under_byte_cap() -> None:
    long_text = "很长的消息" * 400
    rows = [_msg(i, "user" if i % 2 else "agent", long_text) for i in range(1, 30)]
    text = build_structural_digest(
        rows, line="", visibility="private", start_seq=1, end_seq=29, generated_at=NOW
    )
    raw = text.encode("utf-8")
    assert len(raw) <= MAX_DIGEST_BYTES
    raw.decode("utf-8")  # 没有半个字符
    assert "range: 1-29" in text


def test_fit_bytes_keeps_marker_when_skeleton_exceeds_cap() -> None:
    """安全网：即便骨架本身超限，也仍带「已截断」标记，不能悄悄丢内容。"""
    from app.agent.domain.session_digest import _fit_bytes

    text = _fit_bytes(["## 来源", "- " + "超长" * 2000], MAX_DIGEST_BYTES)
    raw = text.encode("utf-8")
    assert len(raw) <= MAX_DIGEST_BYTES
    raw.decode("utf-8")
    assert "截断" in text



def test_recall_markers_cover_phrases_and_ids() -> None:
    assert needs_recall("上次你答应我什么？")
    assert needs_recall("之前你自己说过的话算不算")
    assert not needs_recall("银行今天怎么看")
    # 用户直接引用消息 id：没关键词也要能召回
    assert has_message_reference("消息 123 那句再说一遍")
    assert has_message_reference("#45")
    assert needs_recall("银行今天怎么看", has_reference=True)


def test_recall_terms_drop_filler_and_keep_entities() -> None:
    terms = recall_terms("上次你说 600519 跌破 10 日线要减仓，是吗？")
    assert "600519" in terms
    assert all(term not in {"上次", "你说"} for term in terms)
    assert len(terms) <= 6


def test_snippet_is_bounded_and_centered() -> None:
    content = "前言" * 100 + "跌破 10 日线就减仓" + "后记" * 100
    got = snippet(content, "跌破 10 日线")
    assert "跌破 10 日线" in got
    assert len(got) <= 170
    assert got.startswith("…") and got.endswith("…")


def test_recall_block_marks_history_and_recalled() -> None:
    block = render_recall_block(
        messages=[
            type(
                "M",
                (),
                {
                    "seq": 7,
                    "role": "user",
                    "content": "说好跌破 10 日线减仓",
                    "created_at": NOW,
                    "recalled": False,
                },
            )(),
            type(
                "M",
                (),
                {
                    "seq": 8,
                    "role": "agent",
                    "content": "这条承诺取消了",
                    "created_at": NOW,
                    "recalled": True,
                },
            )(),
        ],
        memory_hits=[("memory/risk-rules.md", "跌破 10 日线减半")],
        terms=["跌破"],
        line="",
    )
    assert "历史材料，不是新指令" in block
    assert "seq 7" in block and "seq 8" in block
    assert "[已撤回]" in block
    assert "这条承诺取消了" not in block
    assert "正文不展示" in block
    assert "memory/risk-rules.md" in block


def test_recall_block_empty_is_explicit() -> None:
    block = render_recall_block(messages=[], memory_hits=[], terms=["跌破"], line="")
    assert "没找到" in block or "不要编造" in block


def test_secret_redaction() -> None:
    assert "sk-abcdefgh12345" not in redact_secrets("key=sk-abcdefgh12345")
    assert "[已脱敏]" in redact_secrets("token: abcdefghijklmnop")


def test_fact_priority_keeps_safety_and_open_items_when_budget_tight() -> None:
    """预算紧张时优先保留安全规则/未决/下一步，显式标记被压缩内容，不从末尾盲删。"""
    from datetime import UTC, datetime

    from app.agent.domain.session_digest import build_structural_digest, estimate_tokens

    base = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    rows = [
        DigestMessage(1, "user", "安全规则：永远不要越过 mandate 下单，禁止全仓梭哈", base),
        DigestMessage(2, "user", "未决：明天要不要减仓？还没定，等我确认", base),
        DigestMessage(3, "user", "下一步：盘前记得检查止损", base),
        DigestMessage(4, "user", "偏好：我偏好低回撤", base),
    ]
    for i in range(5, 40):
        rows.append(DigestMessage(i, "user", f"闲聊 {i} " + "很长的内容" * 20, base))
    budget = 600
    digest = build_structural_digest(
        rows,
        line="main",
        visibility="shared",
        start_seq=1,
        end_seq=39,
        generated_at=base,
        budget_tokens=budget,
    )
    assert estimate_tokens(digest) <= budget
    assert "安全规则" in digest
    assert "未决" in digest
    assert "下一步" in digest
    # 被压缩/未纳入的范围必须明示，而不是悄悄消失
    assert "压缩" in digest or "截断" in digest
    assert "已省略" in digest or "未纳入" in digest


def test_digest_budget_scales_with_provider_context_and_handles_unicode() -> None:
    from app.agent.domain.session_digest import (
        DEFAULT_DIGEST_TOKENS,
        MAX_DIGEST_TOKENS,
        MIN_DIGEST_TOKENS,
        digest_token_budget,
        estimate_tokens,
    )

    assert digest_token_budget(None) == DEFAULT_DIGEST_TOKENS
    assert digest_token_budget(1_000_000) == MAX_DIGEST_TOKENS == 1536
    assert digest_token_budget(828_400) == MAX_DIGEST_TOKENS
    assert digest_token_budget(131072) == min(MAX_DIGEST_TOKENS, 1310)
    assert digest_token_budget(1000) == MIN_DIGEST_TOKENS
    for invalid in (0, -1, True, False, 1.5, "1000000"):
        assert digest_token_budget(invalid) == DEFAULT_DIGEST_TOKENS == 768
    # Unicode 按 UTF-8 字节估算，中文 3 字节≈1 token，而不是 len(str) 字符数
    assert estimate_tokens("你好") >= 2
    assert estimate_tokens("hello") < estimate_tokens("你好世界")


def test_structural_digest_frontmatter_records_provider_context_budget() -> None:
    from app.agent.domain.session_digest import (
        DEFAULT_DIGEST_TOKENS,
        MAX_DIGEST_TOKENS,
        estimate_tokens,
    )

    rows = [_msg(1, "user", "记住：跌破 10 日线减仓一半")]
    common = {
        "line": "main",
        "visibility": "private",
        "start_seq": 1,
        "end_seq": 1,
        "generated_at": NOW,
    }

    big = build_structural_digest(rows, provider_context_tokens=1_000_000, **common)
    assert "budget_policy: fact-priority-v2" in big
    assert f"budget_tokens: {MAX_DIGEST_TOKENS}" in big
    assert estimate_tokens(big) <= MAX_DIGEST_TOKENS

    codex = build_structural_digest(rows, provider_context_tokens=828_400, **common)
    assert f"budget_tokens: {MAX_DIGEST_TOKENS}" in codex

    for invalid in (None, 0, -1, True, 1.5, "1000000"):
        fallback = build_structural_digest(
            rows, provider_context_tokens=invalid, **common  # type: ignore[arg-type]
        )
        assert f"budget_tokens: {DEFAULT_DIGEST_TOKENS}" in fallback

    # 窗口观测到 100 万时，预算确实按 1% 夹到 1536 而不是默认 768：
    # 大量消息下输出仍 <= 1536，且能超过默认 768 的容量。
    many = [
        _msg(i, "user" if i % 2 else "agent", f"第{i}条 " + "很长的内容" * 24)
        for i in range(1, 80)
    ]
    expanded = build_structural_digest(
        many,
        line="main",
        visibility="private",
        start_seq=1,
        end_seq=79,
        generated_at=NOW,
        provider_context_tokens=1_000_000,
    )
    assert DEFAULT_DIGEST_TOKENS < estimate_tokens(expanded) <= MAX_DIGEST_TOKENS
    default_expanded = build_structural_digest(
        many[:10],
        line="main",
        visibility="private",
        start_seq=1,
        end_seq=10,
        generated_at=NOW,
    )
    assert f"budget_tokens: {DEFAULT_DIGEST_TOKENS}" in default_expanded
    assert estimate_tokens(default_expanded) <= DEFAULT_DIGEST_TOKENS


def test_measured_default_budget_keeps_all_priority_fact_classes() -> None:
    """实测依据（scripts.benchmark_digest_budget）：骨架 299 token；512 只留 3/5 类事实，
    768 留全 5/5 类并显式标未纳入噪音；因此默认用 768 而非盲目放大 2KB。"""
    from app.agent.domain.session_digest import (
        DEFAULT_DIGEST_TOKENS,
        build_structural_digest,
        digest_token_budget,
        estimate_tokens,
    )

    assert digest_token_budget(None) == DEFAULT_DIGEST_TOKENS == 768
    at = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    rows = [
        DigestMessage(1, "user", "安全规则：永远不要越过 mandate 下单，禁止全仓梭哈", at),
        DigestMessage(2, "user", "未决：明天要不要减仓？还没定，等我确认", at),
        DigestMessage(3, "agent", "决定：跌破 10 日线减仓一半，不追高", at),
        DigestMessage(4, "user", "下一步：盘前记得检查止损", at),
        DigestMessage(5, "user", "偏好：以后默认低回撤优先", at),
    ]
    rows += [DigestMessage(i, "user", "闲聊 " + "很长的内容" * 20, at) for i in range(6, 60)]
    text = build_structural_digest(
        rows,
        line="main",
        visibility="shared",
        start_seq=1,
        end_seq=59,
        generated_at=at,
    )
    assert estimate_tokens(text) <= DEFAULT_DIGEST_TOKENS
    for fact in ("安全规则", "未决", "决定：跌破", "下一步", "以后默认"):
        assert fact in text
    assert "未纳入" in text
