"""审计缺口 #8：agent 侧的 IM 渠道身份（能力段 + 唤醒来源标签）。

焦点是**感知**，不是连接层：

1. 接了渠道就把「哪个应用、哪些会话、回复会同步」写进 system，agent 不用猜；
2. 没接渠道（或只配了应用没绑会话 / 绑定全停用）时说清现状，不编「你有飞书身份」；
3. `feishu:` 唤醒来源有中文标签，不再落到「未知来源」；
4. 服务端 `/agent/environment` 的 `channels` 块能被 `wake_context` 读进上下文。
"""
from __future__ import annotations

from app.agent.listener.prompt import build_prompt, wake_context
from tests.test_listener import _ctx

APP_ID = "cli_a1b2c3d4e5f6"


def _binding(**overrides) -> dict:
    base = {
        "external_type": "chat",
        "external_name": "投研群",
        "direction": "both",
        "reply_mode": "mirror",
        "enabled": True,
    }
    base.update(overrides)
    return base


def _provider(**overrides) -> dict:
    base = {"provider": "feishu", "app_id": APP_ID, "bindings": [_binding()]}
    base.update(overrides)
    return base


def test_channel_line_names_app_and_sessions() -> None:
    prompt = build_prompt(_ctx(channels=[_provider()]))

    assert f"渠道：飞书（应用 `{APP_ID}`）接了你" in prompt
    assert "投研群（镜像回复）" in prompt
    # 归并口径：open_id 是应用维度，平台按「渠道 + open_id」映射
    assert "open_id" in prompt
    assert "应用维度" in prompt


def test_no_channel_configured_means_no_channel_line() -> None:
    prompt = build_prompt(_ctx())

    assert "渠道：" not in prompt
    assert "渠道身份口径" not in prompt


def test_configured_without_binding_says_so() -> None:
    prompt = build_prompt(_ctx(channels=[_provider(bindings=[])]))

    assert "还没有会话绑定" in prompt


def test_all_bindings_disabled_says_so() -> None:
    prompt = build_prompt(_ctx(channels=[_provider(bindings=[_binding(enabled=False)])]))

    assert "都已停用" in prompt
    assert "投研群" not in prompt


def test_dm_binding_uses_target_label_and_reply_mode() -> None:
    prompt = build_prompt(
        _ctx(
            channels=[
                _provider(
                    bindings=[
                        _binding(
                            external_type="user",
                            external_name="",
                            reply_mode="mention_only",
                        )
                    ]
                )
            ]
        )
    )

    assert "私聊（仅被 @ 时回复）" in prompt


def test_wecom_uses_spec_label() -> None:
    prompt = build_prompt(
        _ctx(channels=[{"provider": "wecom", "app_id": "", "bindings": [_binding()]}])
    )

    assert "企业微信（应用未登记 app_id）" in prompt


def test_feishu_origin_is_not_unknown_source() -> None:
    prompt = build_prompt(_ctx(origin="feishu:ou_abc123", access="full"))

    assert "飞书消息" in prompt
    assert "未知来源" not in prompt


def test_wake_context_reads_channel_profile() -> None:
    ctx = wake_context(
        {
            "agent_id": "11111111-1111-1111-1111-111111111111",
            "session_id": "wake:9",
            "origin": "feishu:ou_abc123",
            "access": "full",
        },
        {"name": "阿武"},
        {
            "channels": {
                "providers": [_provider()],
                "owner_linked": True,
            }
        },
        now_text="2026-12-07 10:30:00",
    )

    assert ctx.channels[0]["provider"] == "feishu"
    assert ctx.channels[0]["app_id"] == APP_ID
    assert ctx.owner_channel_linked is True
