"""逐 Agent 权限档位：provider-aware 校验与明确不支持，不虚构档位。"""

from __future__ import annotations

import pytest

from app.agent.domain.permission_mode import (
    mode_catalog,
    permission_mode_state,
    validate_permission_mode,
)


def test_dsh_has_no_permission_modes_and_rejects() -> None:
    catalog = mode_catalog("dsh")
    assert catalog["supported"] is False
    assert catalog["options"] == []
    assert "不广告权限模式" in catalog["reason"]
    with pytest.raises(ValueError):
        validate_permission_mode("dsh", "full-access")


def test_claude_and_codex_are_provider_specific_not_equivalent() -> None:
    claude = {o["value"] for o in mode_catalog("claude")["options"]}
    codex = {o["value"] for o in mode_catalog("codex")["options"]}
    assert {"default", "acceptEdits", "plan", "auto", "bypassPermissions"} <= claude
    assert {"read-only", "workspace-write", "agent", "agent-full-access"} <= codex
    # 不把一端的档位名悄悄映射到另一端
    assert "bypassPermissions" not in codex
    assert "agent-full-access" not in claude


def test_validate_rejects_unknown_and_clears_with_none() -> None:
    assert validate_permission_mode("claude", "plan") == "plan"
    assert validate_permission_mode("codex", "read-only") == "read-only"
    assert validate_permission_mode("claude", None) is None
    assert validate_permission_mode("codex", "") is None
    with pytest.raises(ValueError):
        validate_permission_mode("claude", "full-access")
    with pytest.raises(ValueError):
        validate_permission_mode("other", "default")


def test_state_does_not_claim_server_enforcement() -> None:
    state = permission_mode_state("dsh", "plan")
    assert state["supported"] is False
    assert state["value"] is None
    assert state["status"] == "partial"
    assert state["enforced_by"] == ""
    state = permission_mode_state("claude", "plan")
    assert state["value"] == "plan"
    assert state["source"] == "agent"
    assert state["enforced_by"] == "acp_adapter_session_mode"


def test_all_local_agents_default_to_provider_full_mode() -> None:
    claude = permission_mode_state("claude", None)
    assert claude["value"] == "bypassPermissions"
    assert claude["source"] == "default"
    assert claude["configured"] is False
    assert claude["default_mode"] == "bypassPermissions"
    assert claude["status"] == "default"

    codex = permission_mode_state("codex", None)
    assert codex["value"] == "agent-full-access"
    assert codex["source"] == "default"
    assert codex["default_mode"] == "agent-full-access"

    # DSH 没有模式：不能虚构 full，只能标 partial（逐请求 allow）。
    dsh = permission_mode_state("dsh", None)
    assert dsh["supported"] is False
    assert dsh["value"] is None
    assert dsh["status"] == "partial"
    assert dsh["source"] == "unsupported"
    assert dsh["enforcement"] == "acp_request_permission_widest_allow"


def test_token_usage_context_is_independent_of_token_breakdown() -> None:
    from app.agent.listener.usage import TokenUsage

    plain = TokenUsage(input=100, output=20, measured=True, source="claude-result")
    ctx = TokenUsage(
        measured=False,
        source="acp",
        context_used=321,
        context_size=131072,
        context_source="acp_usage_update",
        context_at=1.5,
    )
    grown = plain.grown(ctx)
    assert grown.measured is True
    assert grown.total == 120
    assert grown.context_used == 321
    assert grown.context_size == 131072
    assert grown.context_source == "acp_usage_update"
    wire = grown.wire()
    assert wire["context_used"] == 321
    assert wire["context_size"] == 131072
    assert wire["context_updated_at"] == 1.5

    # measured=False + context still sends only usage_source + context, never 0 tokens.
    ctx_only = TokenUsage.unmeasured("acp").grown(ctx)
    wire = ctx_only.wire()
    assert "token_input" not in wire
    assert wire["context_used"] == 321
    assert wire["usage_source"] == "acp"

    # No context reported -> absent (server keeps NULL, UI shows 未提供), never 0.
    plain_wire = plain.wire()
    assert "context_used" not in plain_wire
    assert "context_size" not in plain_wire
