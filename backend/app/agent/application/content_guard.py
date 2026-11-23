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
