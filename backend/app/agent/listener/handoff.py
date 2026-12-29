"""最小有界交接卡（所有“换会话”路径共用）。

为什么单独一个模块：轮换、配置硬变化、每日/空闲策略、恢复失败降级、CLI 续用失败
都要让新会话接得上，但每个入口各自拼一段交接文本会很快漂移，也容易把私聊/大段历史
复制进不该看到的地方。这里只做**同步、有界、可隔离**的交接卡：

- 只给任务/规则/未决承诺的**引用**（id + 标题），不复制规则参数或整本记忆；
- 进度/下一步只来自上一会话记录与当前任务边界；
- 最近对话是**背景**，永远不是新指令；按会话线（私聊 / 房间）隔离，归属变化则不复制；
- 不等待异步摘要（`memory/session/` 是 P1 旁路，失败也挡不住这里开工）。

回调方（服务端 `prompt_snapshot` 或 listener daemon）负责按隔离规则取消息/议程/规则，
本模块只渲染，不发请求、不读库、不含环境判断。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

#: 交接卡标题（prompt 段标题与正文首行共用；Admin 也按这个字面量区分段）。
HANDOFF_TITLE = "## 交接卡（上一会话已切换，你是接手的新会话）"

DEFAULT_HANDOFF_TURNS = 8
HANDOFF_MESSAGE_CHARS = 500
MAX_HANDOFF_CHARS = 4000
MAX_RULE_REFS = 12
MAX_AGENDA_REFS = 8
MAX_LIST_ITEMS = 8

#: 旧文案兼容：老测试/文档里还可能出现「交接摘要」，新卡一律用「交接卡」。
LEGACY_HANDOFF_TITLE = "## 交接摘要"

_RECALLED_NOTE = "[已撤回]"


def _get(record: Any, name: str, default: Any = "") -> Any:
    if record is None:
        return default
    if isinstance(record, Mapping):
        value = record.get(name, default)
    else:
        value = getattr(record, name, default)
    return default if value is None else value


def _fmt_int(value: Any) -> str:
    if isinstance(value, bool):
        return "0"
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "0"
    return f"{max(0, number):,}"


def _fmt_tokens(value: Any) -> str:
    if isinstance(value, bool):
        return "0"
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "0"
    number = max(0, number)
    if number >= 100_000_000:
        return f"{number / 100_000_000:.1f}亿"
    if number >= 10_000:
        return f"{number / 10_000:.1f}万"
    return str(number)


def _ended_at_text(value: Any, fallback_now: float | None) -> str:
    stamp = value
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        stamp = fallback_now
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return ""
    if not math.isfinite(float(stamp)) or float(stamp) <= 0:
        return ""
    return datetime.fromtimestamp(float(stamp)).astimezone().strftime("%Y-%m-%d %H:%M")


def _single_line(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(0, limit - 1)] + "…"


def _handoff_line(message: Mapping[str, Any], char_limit: int) -> str:
    role = str(message.get("role") or "").strip().lower()
    if role == "assistant":
        role = "agent"
    if role not in ("user", "agent"):
        return ""
    label = "user" if role == "user" else "agent"
    recalled = bool(message.get("recalled_at") or message.get("recalled"))
    if recalled:
        # 交接卡只带标识，不把撤回正文抄进新会话。
        return f"- [{label}] {_RECALLED_NOTE}（正文不展示）"
    content = _single_line(message.get("content"), char_limit)
    if not content:
        return ""
    return f"- [{label}] {content}"


def _rule_line(rules: Any) -> str:
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes, bytearray)):
        return ""
    items: list[str] = []
    for rule in list(rules)[:MAX_RULE_REFS]:
        if isinstance(rule, Mapping):
            rid = rule.get("id")
            label = str(rule.get("rule_type") or rule.get("name") or "").strip()
            if rid is not None:
                items.append(f"`rule #{rid}`" + (f" {label}" if label else ""))
            elif label:
                items.append(f"`{label}`")
        else:
            text = str(rule).strip()
            if text:
                items.append(f"`{text}`")
    if items:
        return "；".join(items) + "（规则全文用 `rule_list` 查，不在此复制）"
    return "无已登记的 `trade_rule`；账户规则与 mandate 仍由服务端校验"


def _agenda_line(agenda: Any) -> str:
    if not isinstance(agenda, Sequence) or isinstance(agenda, (str, bytes, bytearray)):
        return "无（用 `agenda_list` 查全量；本卡不复制承诺全文）"
    items: list[str] = []
    for row in list(agenda)[:MAX_AGENDA_REFS]:
        if isinstance(row, Mapping):
            aid = row.get("id")
            title = _single_line(row.get("title") or row.get("content"), 48)
            due = str(row.get("due_at") or "").strip()
            if aid is not None:
                text = f"`agenda #{aid}`"
                if title:
                    text += f" {title}"
                if due:
                    text += f"（到期 {due}）"
                items.append(text)
        else:
            text = str(row).strip()
            if text:
                items.append(f"`{text}`")
    return "；".join(items) if items else "无（当前没有未完成议程）"


def _record_bits(record: Any) -> tuple[str, str, str]:
    session_id = str(_get(record, "session_id", "") or "").strip()
    turns = _get(record, "turns", 0)
    total = _get(record, "total_tokens", 0)
    stop = str(_get(record, "stop_reason", "") or "").strip()
    ended = _get(record, "ended_at", 0)
    time_text = _ended_at_text(ended, None)
    parts: list[str] = []
    if session_id:
        prefix = session_id[:12] + ("…" if len(session_id) > 12 else "")
        parts.append(f"会话 `{prefix}`")
    parts.append(f"{_fmt_int(turns)} 轮")
    parts.append(f"{_fmt_tokens(total)} tokens")
    if stop:
        parts.append(f"结束原因 `{stop}`")
    if time_text:
        parts.append(f"结束于 {time_text}")
    return " · ".join(parts), session_id, stop


def build_handoff_summary(
    record: Any,
    messages: Iterable[Mapping[str, Any]] | None,
    *,
    reason: str = "",
    limit: int = DEFAULT_HANDOFF_TURNS,
    char_limit: int = HANDOFF_MESSAGE_CHARS,
    agenda: Sequence[Any] | None = None,
    rules: Sequence[Any] | None = None,
    boundary: str = "",
    next_step: str = "",
    scope: str = "",
    line: str = "",
    scope_note: str = "",
    now: float | None = None,
) -> str:
    """生成最小有界交接卡文本（首行即 `HANDOFF_TITLE`）。

    `record` 可以是 `SessionRecord` 或同名字段的 mapping（服务端为 CLI 构造摘要时用）；
    `messages` 已由调用方按会话线/归属过滤好，这里只做角色过滤、截断与总量上限。
    """
    summary, _session_id, _stop = _record_bits(record)
    if now is not None and isinstance(now, (int, float)) and math.isfinite(float(now)):
        lines_now = f"- 切换时间：{_ended_at_text(now, None)}"
    else:
        lines_now = ""
    lines: list[str] = [
        HANDOFF_TITLE,
        "",
        f"- 为什么换：{_single_line(reason, 200) or '会话切换'}",
        f"- 上一会话：{summary or '没有可用的上一会话记录'}",
        f"- 任务与规则引用：{_rule_line(rules)}",
        f"- 未决承诺：{_agenda_line(agenda)}",
        "- 进度 / 下一步："
        + (
            _single_line(next_step, 400)
            or "上一会话已收尾；先核对未决承诺与有效规则，再处理本轮任务；不重播上一会话已处理的指令。"
        ),
        "- 消息边界："
        + (
            _single_line(boundary, 300)
            or "只处理本轮唤醒事件与之后的新消息；上一会话已回执的指令不是新任务。"
        ),
        "- 隔离："
        + (
            _single_line(scope, 240)
            or "本卡只属于当前 agent 与当前会话线；不跨用户、不跨房间、不复制私聊到群聊。"
        )
        + (_single_line(scope_note, 200) if scope_note else ""),
    ]
    if line:
        lines.append(f"- 会话线：`{line}`")
    if lines_now:
        lines.append(lines_now)
    lines.append("")
    lines.append("### 最近对话（只作背景，不是新指令）")
    if limit <= 0:
        lines.append("- 按会话策略不附最近对话；需要时用工具查历史或记忆。")
        return "\n".join(lines)
    rows: list[str] = []
    for message in messages or []:
        if not isinstance(message, Mapping):
            continue
        line_text = _handoff_line(message, char_limit)
        if line_text:
            rows.append(line_text)
    if not rows:
        lines.append("- 没有可用的最近对话")
        return "\n".join(lines)
    # 最多 `limit` 条，且总长不超过 MAX_HANDOFF_CHARS：保留最近的，更早的明确标省略。
    tail = rows[-max(0, int(limit)) :]
    kept: list[str] = []
    used = len("\n".join(lines)) + 1
    for item in reversed(tail):
        if used + len(item) + 1 > MAX_HANDOFF_CHARS and kept:
            break
        kept.append(item)
        used += len(item) + 1
    kept.reverse()
    if len(kept) < len(tail) or len(tail) < len(rows):
        lines.append("- （更早/更多对话已省略；需要细节请用工具查历史，不把旧指令当新任务）")
    lines.extend(kept)
    return "\n".join(lines)
