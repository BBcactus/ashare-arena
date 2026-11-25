"""消息正文的不可见字符防护（item 124 · `#325` 乱码）。

背景：PowerShell 把反引号当转义符（`` `a `` = BEL、`` `e `` = ESC、`` `0 `` = NUL），
agent 在脚本里拼出来的正文会带着 C0 控制字符原样落库：前端渲染成乱码，
而且因为消息已经写进 `chat_message`，撤回窗口一过就撤不掉。数字归工具——
写入路径在服务端统一拒绝，不指望每个客户端都记得自己转义。

放行 `\t` `\n` `\r`（markdown 列表/代码块需要），拒绝：
C0 其余部分、DEL 与 C1、双向文本控制符（U+202A–202E / U+2066–2069）、
零宽字符（U+200B–U+200F、U+2060–U+2064、U+FEFF）。
**U+200D（ZWJ）单独放行**，否则家庭/职业类 emoji 的 ZWJ 连字会被误杀。
"""
from __future__ import annotations

import json
import re

from app.shared.kernel.errors import DomainError


class ContentHasControlChars(DomainError):
    """正文含控制字符/不可见字符：400 + 稳定错误码，客户端可据此提示重发。"""

    code = "chat.content_control_chars"
    http_status = 400


#: 正文里合法的空白控制字符（代码块、缩进、换行）
_ALLOWED_CONTROLS = frozenset("\t\n\r")

#: 拒绝区间（闭区间）；U+200D ZWJ 在 `_ALLOWED_INVISIBLE` 里单独豁免
_REJECT_RANGES = (
    (0x0000, 0x001F),  # C0 控制符
    (0x007F, 0x009F),  # DEL + C1 控制符
    (0x200B, 0x200F),  # 零宽空格 / ZWNJ / ZWJ / LRM / RLM
    (0x202A, 0x202E),  # bidi 嵌入与覆盖
    (0x2060, 0x2064),  # word joiner / 不可见运算符
    (0x2066, 0x2069),  # bidi 隔离
    (0xFEFF, 0xFEFF),  # BOM / 零宽不换行空格
)

_ALLOWED_INVISIBLE = frozenset({0x200D})


def _is_invisible(code: int) -> bool:
    if code in _ALLOWED_INVISIBLE:
        return False
    return any(start <= code <= end for start, end in _REJECT_RANGES)


def first_invisible_char(text: str) -> tuple[int, str] | None:
    """返回第一个不可见字符的 `(下标, 字符)`；正文干净时返回 None。"""
    for index, char in enumerate(text):
        if char in _ALLOWED_CONTROLS:
            continue
        if _is_invisible(ord(char)):
            return index, char
    return None


def ensure_plain_text(text: str, *, field: str = "消息正文") -> None:
    """写入前校验：有不可见字符就抛 400，绝不静默落库。

    错误信息带上位置与码位，客户端能直接定位是哪个反引号被转义了。
    """
    hit = first_invisible_char(text)
    if hit is None:
        return
    index, char = hit
    codepoint = f"U+{ord(char):04X}"
    raise ContentHasControlChars(
        f"{field}包含控制字符或不可见字符（位置 {index}，{codepoint}）。"
        "常见原因是客户端把反引号/转义序列当成了字面量，请检查后重发。",
        detail={"index": index, "codepoint": codepoint},
    )


#: CLI（claude / codex / acp）会输出的事件 `type`。只有这些值才可能是「整段正文
#: 其实是一条原始事件」；普通回复里出现的 `{"type":"order"}` 不在此列。
_CLI_EVENT_TYPES = frozenset(
    {
        "system",
        "assistant",
        "user",
        "result",
        "stream_event",
        "progress",
        "control_request",
        "control_response",
        "rate_limit_event",
        "tool_use",
        "tool_result",
    }
)

#: 整行 JSON 的 `type` 必须在最前面（截断兜底只认这种开头，避免误伤散文里的 JSON）
_TRUNCATED_TYPE_RE = re.compile(r'^\{\s*"type"\s*:\s*"([A-Za-z_]+)"')
_STRING_FIELD_RE = r'"{key}"\s*:\s*"([^"\\]{{0,200}})"'
#: 截断兜底的最小长度：几百字以内不会是真被 4000 字上限截断的事件行
_TRUNCATED_MIN_CHARS = 200


def _string_field(text: str, key: str) -> str:
    match = re.search(_STRING_FIELD_RE.format(key=re.escape(key)), text)
    return match.group(1) if match else ""


def _is_cli_event(record: object) -> bool:
    """判据：有 `type`，且是 system / 带 hook_name / 带 subtype 的已知 CLI 事件。

    只认 `type` + (`subtype` / `hook_name`)，不因为「长得像 JSON」就当成事件——
    agent 正常回复里贴一个 `{"type":"order"}` 不能被折叠掉。
    """
    if not isinstance(record, dict):
        return False
    type_ = record.get("type")
    if not isinstance(type_, str) or not type_:
        return False
    if type_ == "system" or isinstance(record.get("hook_name"), str):
        return True
    return type_ in _CLI_EVENT_TYPES and isinstance(record.get("subtype"), str)


def _event_label(record: dict) -> str:
    type_ = str(record.get("type") or "")
    subtype = str(record.get("subtype") or "")
    hook_name = str(record.get("hook_name") or "")
    if hook_name:
        return f"系统钩子 {hook_name}"
    if subtype:
        return f"系统事件 {type_}:{subtype}"
    return f"系统事件 {type_}"


def _looks_truncated_event(line: str) -> bool:
    """`json.loads` 失败的末行：只认以事件 `type` 开头且带 `subtype`/`hook_name` 的。

    老 listener 的 `[:4000]` 是从中间切开的，末行必然不完整；短行也照样认
    （切点落在行尾时残行可能只有几十字），但要求前几行都是完整事件，误伤很低。
    """
    match = _TRUNCATED_TYPE_RE.match(line)
    if not match:
        return False
    type_ = match.group(1)
    if type_ != "system" and type_ not in _CLI_EVENT_TYPES:
        return False
    return bool(_string_field(line, "subtype") or _string_field(line, "hook_name"))


def _truncated_event_summary(text: str) -> str | None:
    """老 listener 按 4000 字截断后落库的事件行：JSON 不完整，但开头还能认。"""
    if len(text) < _TRUNCATED_MIN_CHARS or "\n" in text:
        return None
    if not _looks_truncated_event(text):
        return None
    type_ = _TRUNCATED_TYPE_RE.match(text).group(1)  # type: ignore[union-attr]
    subtype = _string_field(text, "subtype")
    hook_name = _string_field(text, "hook_name")
    label = _event_label({"type": type_, "subtype": subtype, "hook_name": hook_name})
    return f"{label}（原始事件已截断，正文不再展开）"


def _event_batch_summary(lines: list[str]) -> str | None:
    """多行 JSONL：每行一条事件，**只允许最后一行**被截断（真实老数据就是这样）。"""
    objects: list[dict] = []
    truncated_tail = False
    for index, line in enumerate(lines):
        try:
            decoded = json.loads(line)
        except json.JSONDecodeError:
            if index != len(lines) - 1 or not _looks_truncated_event(line):
                return None
            truncated_tail = True
            continue
        if not isinstance(decoded, dict) or not _is_cli_event(decoded):
            return None
        objects.append(decoded)
    total = len(objects) + (1 if truncated_tail else 0)
    if total == 0:
        return None
    if total == 1 and not truncated_tail:
        return f"{_event_label(objects[0])}（原始事件已省略）"
    tail = "，末条被截断" if truncated_tail else ""
    return f"CLI 原始事件 {total} 条{tail}（正文已省略）"


def cli_event_summary(text: str) -> str | None:
    """整段正文就是 CLI 原始事件 JSON 时，返回一句人话；否则 `None`。

    支持四种形态：单行完整 JSON、多行 JSONL（每行一条事件）、被 4000 字上限
    截断的单行 JSON、被截断的 JSONL（末行不完整）。散文里夹 JSON（代码块 /
    正常回复）一律不匹配。
    """
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) > 1:
        return _event_batch_summary(lines)
    try:
        decoded = json.loads(stripped)
    except json.JSONDecodeError:
        return _truncated_event_summary(stripped)
    if not isinstance(decoded, dict) or not _is_cli_event(decoded):
        return None
    return f"{_event_label(decoded)}（原始事件已省略）"


def fold_cli_event_text(text: str) -> tuple[str, bool]:
    """把「整段 = CLI 事件 JSON」的正文换成一句人话，返回 `(新正文, 是否折叠)`。"""
    summary = cli_event_summary(text)
    if summary is None:
        return text, False
    return summary, True


def strip_invisible_chars(text: str) -> tuple[str, int]:
    """无 HTTP 调用方的写入路径（turn 物化）用：删掉不可见字符并返回删除个数。

    turn 事件由本机 listener 批量重投，回 400 只会让整批事件反复重试；
    这里降级为「清洗 + 调用方告警」，用户/agent 主动发消息的入口仍然硬失败。
    """
    kept: list[str] = []
    removed = 0
    for char in text:
        if char not in _ALLOWED_CONTROLS and _is_invisible(ord(char)):
            removed += 1
            continue
        kept.append(char)
    return "".join(kept), removed
