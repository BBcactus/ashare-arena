"""话语 → 动作 的平台侧规则抽取（无 LLM，纯函数，可审计）。

目标不是理解语义，而是把助手回复里**明确说出的未来动作/判断/触发条件**变成
可追踪的结构化条目，防止「说过了但系统不知道、下一轮也不记得」。
所有条目都可以被 agent 用 `promise_add` / `action_resolve` 或 wake_done 的
`promise_resolutions` 明确处置；误报只多一条可关闭的待办，不影响业务结果。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

VERBAL_REGISTRATION_TOOLS = frozenset(
    {"commitment_add", "commitment_reply", "wake_schedule", "agenda_add", "promise_add"}
)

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
_DIRECTIVE = re.compile(
    r"(?:以后|今后|下次|每次|从现在起|往后|接下来)[^。！？!?\n]{4,100}"
)
_DECISION = re.compile(
    r"(?:我判断|我认为|我的判断|结论是|结论：|明日?看|明天看|继续看|"
    r"主线是|主升|退潮|分歧|预期是|大概率)[^。！？!?\n]{4,100}"
)
_TRIGGER = re.compile(
    r"(?:如果|若|一旦|当)[^。！？!?\n]{2,60}"
    r"(?:就|则|时|的话)[^。！？!?\n]{2,80}"
)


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


def _clean(text: str) -> str:
    return " ".join(text.split()).strip()


def _promise_sentence(sentence: str) -> bool:
    if len(sentence) < 4:
        return False
    if sentence.endswith(("？", "?")):
        return False
    if _PAST.search(sentence) or _NEGATED.search(sentence):
        return False
    return bool(_TIME_HINT.search(sentence) and _PROMISE_ACTION.search(sentence))


def _sentences(text: str) -> list[str]:
    return [_clean(m.group(0)) for m in _SENTENCE.finditer(text or "") if _clean(m.group(0))]


def _next_verify_at(now: datetime) -> datetime:
    """判断的默认复核时点：下一个自然日 15:10（北京时间由调用方保证 tz）。"""
    day = (now + timedelta(days=1)).date()
    return datetime.combine(day, datetime.min.time(), tzinfo=now.tzinfo).replace(
        hour=15, minute=10
    )


def extract_utterance_actions(text: str, *, now: datetime) -> list[dict[str, object]]:
    """抽取 `promise` / `trigger` / `decision` / `self_directive` 四类动作。"""
    out: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    verify_at = _next_verify_at(now)
    for sentence in _sentences(text):
        candidates: list[tuple[str, str, datetime | None]] = []
        if _promise_sentence(sentence):
            candidates.append(("promise", sentence, None))
        if _TRIGGER.search(sentence):
            candidates.append(("trigger", sentence, None))
        elif _DIRECTIVE.search(sentence):
            candidates.append(("self_directive", sentence, None))
        if not candidates and _DECISION.search(sentence):
            candidates.append(("decision", sentence, verify_at))
        for kind, body, due in candidates:
            key = (kind, body[:160])
            if key in seen:
                continue
            seen.add(key)
            out.append({"kind": kind, "text": body[:500], "verify_at": due})
            if len(out) >= 8:
                return out
    return out


def verbal_commitment_signal(
    *, reply_text: str, tool_names: Iterable[str]
) -> dict[str, str] | None:
    """兼容旧审计信号：只返回首个未登记的承诺句。"""
    if any(
        canonical_tool_name(name) in VERBAL_REGISTRATION_TOOLS for name in tool_names
    ):
        return None
    for sentence in _sentences((reply_text or "").strip()):
        if _promise_sentence(sentence):
            return {
                "sentence": sentence[:120],
                "note": (
                    "本轮回复含未来动作承诺，但未调用 commitment_add / promise_add / "
                    "wake_schedule / agenda_add；平台已记为未结承诺，未拦截本轮回复。"
                ),
            }
    return None
