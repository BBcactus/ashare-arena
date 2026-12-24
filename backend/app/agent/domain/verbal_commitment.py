"""口头承诺未登记的最小可观察信号（item 621 审计 P0-3 / item 622）。

纪律：对 owner 答应过的**未来动作**（明早 / 收盘后 / 到点帮你做某事）必须立即用
`commitment_add` / `wake_schedule` / `agenda_add` 登记，不能只在回复里说。
这里不做拦截、不做 LLM 解析、不改回复正文、不改业务结果：只在助手回复里认出
「承诺式未来动作」且**本轮没调过任何登记工具**时给出信号，由路由层落一条审计 +
告警日志，让 owner / Admin 能看到「答应了但系统不知道」。
误报只会多一条审计，不影响任何业务链路。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

#: 本轮调了其中任一工具就认为已经走过登记链路，不再提示。
VERBAL_REGISTRATION_TOOLS = frozenset(
    {"commitment_add", "commitment_reply", "wake_schedule", "agenda_add"}
)

#: 句子切分（含中文句末标点；问句会被单独跳过）。
_SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]?")
_TIME_HINT = re.compile(
    r"(明早|明天|今晚|今天(?:晚|下午|收盘|盘后)?|等会儿?|等会|稍后|晚点|回头|"
    r"待会儿?|一会儿|过会儿?|过一会儿|收盘后?|盘后|开盘后?|盘中|午盘|午间|"
    r"到点|到时|到时候|"
    r"\d{1,2}[:：]\d{2}|"
    r"(?:几分钟|[0-9一二两三四五六七八九十]{1,3}\s*(?:分钟|小时|天|个交易日))后?|"
    r"[0-9一二两三四五六七八九十]{1,3}[点時时]半?(?:之前|前|后)?|"
    r"下周[一二三四五六日天]?|周[一二三四五六日天])"
)
_PROMISE_ACTION = re.compile(
    r"((?:我|会|将)[^，,。；;\n]{0,12}?"
    r"(?:帮你|给你|替你|提醒你|告诉你|发给你|发你|通知你|喊你|叫你|"
    r"同步给你|汇报给你|整理一下|查一下|看一下|跑一下|跑一遍|汇总一下|"
    r"盯一下|更新一下)|"
    r"(?:到时|到点|明早|明天|晚点|稍后|回头|收盘后|盘后|开盘后|等会)[^，,。；;\n]{0,8}?"
    r"(?:提醒|告诉|发给你|发你|通知|喊|叫|帮你|给你|替你|整理|查|看|跑|盯))"
)
_PAST = re.compile(
    r"(已经|已帮你|已把|已给|刚刚|刚才|做完了?|弄完了?|查过了?|看过了?|"
    r"发过了?|提醒过了?|告诉过你|处理过了?)"
)
_NEGATED = re.compile(r"(不会|不用|不必|不需要|不再|别再|不要去|不要)")


def canonical_tool_name(name: str) -> str:
    """把 `mcp__ashare-arena__commitment_add` 这类前缀名归一成末段工具名。"""
    raw = (name or "").strip()
    if not raw:
        return ""
    return re.split(r"__|\.|/|:", raw)[-1].strip()


def turn_tool_names(events: Iterable[tuple[object, object, str]]) -> list[str]:
    """从一轮 turn 事件三元组里取工具调用名（`tool_call` 帧的 payload.name）。"""
    names: list[str] = []
    for kind, payload, _source in events:
        if str(getattr(kind, "value", kind) or "") != "tool_call":
            continue
        if not isinstance(payload, Mapping):
            continue
        name = str(payload.get("name") or "")
        if name:
            names.append(name)
    return names


def _promise_sentence(sentence: str) -> bool:
    if len(sentence) < 4:
        return False
    if sentence.endswith(("？", "?")):
        return False
    if _PAST.search(sentence) or _NEGATED.search(sentence):
        return False
    return bool(_TIME_HINT.search(sentence) and _PROMISE_ACTION.search(sentence))


def verbal_commitment_signal(
    *, reply_text: str, tool_names: Iterable[str]
) -> dict[str, str] | None:
    """助手回复里出现承诺式未来动作、但本轮没调登记工具时返回信号；否则 None。

    只读字符串与工具名集合（纯函数），不抛异常、不拦消息。
    """
    text = (reply_text or "").strip()
    if not text:
        return None
    if any(canonical_tool_name(name) in VERBAL_REGISTRATION_TOOLS for name in tool_names):
        return None
    for match in _SENTENCE.finditer(text):
        raw = match.group(0).strip()
        if _promise_sentence(raw):
            return {
                "sentence": raw[:120],
                "note": (
                    "回复里有对 owner 的未来动作承诺，但本轮没有调用 "
                    "commitment_add / wake_schedule / agenda_add 登记；"
                    "仅提示（未拦截消息、未改业务结果）。承诺需登记后才会到点唤醒与核验。"
                ),
            }
    return None


__all__ = [
    "VERBAL_REGISTRATION_TOOLS",
    "canonical_tool_name",
    "turn_tool_names",
    "verbal_commitment_signal",
]
