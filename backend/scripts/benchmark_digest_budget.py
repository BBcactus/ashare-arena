"""测量会话摘要预算策略的骨架/事实开销（stdlib，可复现；不调用模型）。

用法：`cd backend && python -m scripts.benchmark_digest_budget`
输出用于给 `DEFAULT_DIGEST_TOKENS` 与 `MAX_DIGEST_TOKENS` 提供实测依据，而不是
把旧的 2KB 字节上限拍脑袋放大。不是端到端对话时延 benchmark。
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.agent.domain.session_digest import (
    DEFAULT_DIGEST_TOKENS,
    DIGEST_BUDGET_POLICY,
    MAX_DIGEST_TOKENS,
    MIN_DIGEST_TOKENS,
    DigestMessage,
    build_structural_digest,
    digest_token_budget,
    estimate_tokens,
)


def _fixture() -> list[DigestMessage]:
    at = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    rows = [
        DigestMessage(1, "user", "安全规则：永远不要越过 mandate 下单，禁止全仓梭哈", at),
        DigestMessage(2, "user", "未决：明天要不要减仓？还没定，等我确认", at),
        DigestMessage(3, "agent", "决定：跌破 10 日线减仓一半，不追高", at),
        DigestMessage(4, "user", "下一步：盘前记得检查止损", at),
        DigestMessage(5, "user", "偏好：以后默认低回撤优先", at),
    ]
    for seq in range(6, 106):
        rows.append(DigestMessage(seq, "user", f"闲聊 {seq} " + "很长的内容" * 20, at))
    return rows


def main() -> None:
    at = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
    empty = build_structural_digest(
        [],
        line="main",
        visibility="shared",
        start_seq=1,
        end_seq=0,
        generated_at=at,
    )
    print(f"policy={DIGEST_BUDGET_POLICY}")
    print(f"skeleton_tokens={estimate_tokens(empty)} skeleton_bytes={len(empty.encode())}")
    for tokens in (MIN_DIGEST_TOKENS, DEFAULT_DIGEST_TOKENS, MAX_DIGEST_TOKENS):
        text = build_structural_digest(
            _fixture(),
            line="main",
            visibility="shared",
            start_seq=1,
            end_seq=105,
            generated_at=at,
            budget_tokens=tokens,
        )
        facts = {
            "safety": "安全规则" in text,
            "open": "未决" in text,
            "agent_decision": "决定：跌破" in text,
            "next": "下一步" in text,
            "preference": "以后默认" in text,
        }
        print(
            f"budget={tokens} used={estimate_tokens(text)} bytes={len(text.encode())} "
            f"facts={sum(facts.values())}/5 omitted_marker={'未纳入' in text} {facts}"
        )
    for context in (32_000, 128_000, 200_000, 400_000):
        print(f"context={context} -> budget={digest_token_budget(context)}")


if __name__ == "__main__":
    main()
