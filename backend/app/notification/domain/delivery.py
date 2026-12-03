"""出站投递的领域口径（设计 §4.4 / §4.9）：回执状态机 + 折叠卡片拼装。

这里只放**纯函数**：不碰数据库、不发 HTTP、不 import 框架。三件事：

1. **出站闸门**：`channel_binding.reply_mode`（mirror / mention_only / off）决定
   一条 `agent.reply` 该不该推到飞书；不通过时给一个 gate 名，planner 写成
   `status="skipped"` 行，控制台能回答「为什么没发」。
2. **退避曲线**：失败后 `next_attempt_at = now + delay(attempts)`，达到
   `max_attempts` 就进终态（`next_attempt_at` 置空、`outcome="expired"`）。
3. **飞书折叠卡片（档 2）**：最终回复始终展开；思考过程 / 工具调用两个
   `collapsible_panel` 默认收起，只放截断摘要。卡片 JSON 是飞书协议的纯数据，
   放领域层是为了能脱离网络单测结构，适配器只负责把 dict 发出去。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.notification.domain.channels import ChannelBinding

__all__ = [
    "CARD_CONTENT_CHARS",
    "CARD_THINKING_CHARS",
    "CARD_TOOL_ITEMS",
    "REPLY_MODES",
    "REPLY_MODE_MENTION_ONLY",
    "REPLY_MODE_MIRROR",
    "REPLY_MODE_OFF",
    "RETRY_DELAYS_SECONDS",
    "build_reply_card",
    "card_fallback_text",
    "effective_reply_mode",
    "outbound_gate",
    "reply_card",
    "retry_delay_seconds",
]

#: 出站模式（设计 §4.6）：镜像全部回复 / 仅被 @ 时回 / 不回
REPLY_MODE_MIRROR = "mirror"
REPLY_MODE_MENTION_ONLY = "mention_only"
REPLY_MODE_OFF = "off"
REPLY_MODES = (REPLY_MODE_MIRROR, REPLY_MODE_MENTION_ONLY, REPLY_MODE_OFF)

#: 失败后的退避曲线（秒）。`max_attempts=5` 时实际用到前四档：
#: 第 5 次失败直接进终态，不再排下一次。留第五档给调大 `max_attempts` 的租户。
RETRY_DELAYS_SECONDS = (5, 30, 120, 600, 1800)

#: 卡片正文上限（飞书单个 markdown 元素有大小限制；超出截断并提示去控制台看全文）
CARD_CONTENT_CHARS = 6000
CARD_THINKING_CHARS = 500
CARD_TOOL_ITEMS = 20

GATE_BINDING_DISABLED = "binding_disabled"
GATE_BINDING_OFF = "binding_off"
GATE_MENTION_ONLY = "mention_only"


def effective_reply_mode(binding: ChannelBinding) -> str:
    """绑定上的 `reply_mode`；脏值按 mirror 处理（宁可多发，不可静默丢回复）。"""
    mode = (binding.reply_mode or "").strip()
    return mode if mode in REPLY_MODES else REPLY_MODE_MIRROR


def outbound_gate(
    binding: ChannelBinding, *, mentions: Sequence[object] = ()
) -> str | None:
    """出站前判定：`None` = 该发；否则返回写进账本 `gate` 的原因。

    `mention_only` 只看入站回复携带的 mentions（`agent.reply.payload.mentions`），
    不从正文里猜 `@` 字符串——那是入站解析的职责（设计 §3.4）。
    """
    if not binding.accepts_outbound:
        return GATE_BINDING_DISABLED
    mode = effective_reply_mode(binding)
    if mode == REPLY_MODE_OFF:
        return GATE_BINDING_OFF
    if mode == REPLY_MODE_MENTION_ONLY and not mentions:
        return GATE_MENTION_ONLY
    return None


def retry_delay_seconds(attempts: int) -> int:
    """第 `attempts` 次尝试失败后等待多久（`attempts` 从 1 开始，认领时已 +1）。"""
    index = max(0, min(attempts, len(RETRY_DELAYS_SECONDS)) - 1)
    return RETRY_DELAYS_SECONDS[index]


def reply_card(event_payload: Mapping[str, Any], *, title: str) -> dict[str, Any]:
    """`agent.reply` 载荷 → 落账本的卡片快照（与前端卡片字段对齐）。

    字段口径见 `frontend/src/lib/event-catalog.ts` 的 `agent.reply`：
    `content/content_format/mentions/truncated/thinking_summary/tool_summary`。
    `title` 由 planner 按会话类型给（群名 / agent 名），领域层不查库。
    """
    tools = event_payload.get("tool_summary")
    thinking = str(event_payload.get("thinking_summary") or "")
    if len(thinking) > CARD_THINKING_CHARS:
        # 面板只给摘要，展开也不搬全文（全文在控制台）
        thinking = thinking[:CARD_THINKING_CHARS] + "…"
    tool_items = tools[:CARD_TOOL_ITEMS] if isinstance(tools, list) else []
    return {
        "title": title,
        "content": str(event_payload.get("content") or ""),
        "content_format": str(event_payload.get("content_format") or "markdown"),
        "truncated": bool(event_payload.get("truncated", False)),
        "thinking_summary": thinking,
        "tool_summary": tool_items,
        "mentions": list(event_payload.get("mentions") or []),
        "agent_id": str(event_payload.get("agent_id") or ""),
        "agent_name": str(event_payload.get("agent_name") or ""),
    }


def _folded_panel(title: str, content: str) -> dict[str, Any]:
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {"title": {"tag": "markdown", "content": f"**{title}**"}},
        "elements": [{"tag": "markdown", "content": content}],
    }


def _tool_lines(tools: object) -> list[str]:
    if not isinstance(tools, list):
        return []
    lines: list[str] = []
    for item in tools[:CARD_TOOL_ITEMS]:
        if isinstance(item, Mapping):
            name = str(item.get("name") or item.get("tool") or "").strip()
            if not name:
                continue
            status = str(item.get("status") or "").strip()
            count = item.get("count")
            suffix = f" × {count}" if isinstance(count, int) and count > 1 else ""
            lines.append(f"- {name}{suffix}{f' · {status}' if status else ''}")
        else:
            text = str(item).strip()
            if text:
                lines.append(f"- {text}")
    return lines


def build_reply_card(card: Mapping[str, Any]) -> dict[str, Any]:
    """卡片快照 → 飞书 interactive card JSON（card 2.0，折叠面板默认收起）。"""
    title = str(card.get("title") or "Agent 回复")
    content = str(card.get("content") or "")
    truncated = len(content) > CARD_CONTENT_CHARS
    if truncated:
        content = content[:CARD_CONTENT_CHARS] + "\n\n…（正文过长已截断，完整内容见控制台）"

    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": content}]

    thinking = str(card.get("thinking_summary") or "").strip()
    if thinking:
        elements.append(
            _folded_panel("思考过程", thinking[:CARD_THINKING_CHARS])
        )

    tool_lines = _tool_lines(card.get("tool_summary"))
    if tool_lines:
        elements.append(_folded_panel("工具调用", "\n".join(tool_lines)))

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": "blue",
        },
        "body": {"elements": elements},
    }


def card_fallback_text(card: Mapping[str, Any]) -> str:
    """卡片被飞书 schema 拒绝时的纯文本降级：只发最终回复（设计 §4.9）。

    `card` 既可能是 planner 的快照（顶层 title/content），也可能是
    `build_reply_card` 产出的飞书卡片（header/body），两种都认。
    """
    title = str(card.get("title") or "")
    content = str(card.get("content") or "")
    if not title or not content:
        header = card.get("header")
        if not title and isinstance(header, Mapping):
            title_obj = header.get("title")
            if isinstance(title_obj, Mapping):
                title = str(title_obj.get("content") or "")
        if not content:
            body = card.get("body")
            elements = body.get("elements") if isinstance(body, Mapping) else None
            for element in elements or []:
                if isinstance(element, Mapping) and element.get("tag") == "markdown":
                    content = str(element.get("content") or "")
                    break
    if len(content) > CARD_CONTENT_CHARS:
        content = content[:CARD_CONTENT_CHARS] + "\n\n…（正文过长已截断，完整内容见控制台）"
    if card.get("truncated"):
        content = f"{content}\n\n（正文过长已截断，完整内容见控制台）"
    return f"{title or 'Agent 回复'}\n\n{content}".strip()
