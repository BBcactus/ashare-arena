"""剥离 CLI / adapter 自带的运维公告（不是 agent 正文）。

背景：Claude Code 会在 assistant 文本流里插入「auto mode 计费变更」公告

    > **Warning:** We're changing auto mode to no longer charge for classifier
    > requests in Claude Code. However, this session isn't eligible because your
    > requests go through 127.0.0.1:18789 …

ACP adapter 把它原样转成 `agent_message_chunk`，listener 照单收进 `text` / `done.text`，
前端就当 agent 正文渲染了。公告是 CLI 自己发的、跟本轮业务无关，必须留在事件流之外。

**识别要保守**：只认整段以 `Warning:`（可带 `>` 引用与 `**` 加粗）开头、且段落里提到
`Claude Code` 或 `auto mode` 的公告；命中才整段丢弃。「宁可漏剥，也不吃掉真回复」——
普通 `Warning:` 段落、正文里的引用块一律不动。

**为什么是状态机而不是正则替换**：流式输出会把公告拆成多个 chunk（ACP 一般整段给，
CLI 在 partial 模式下可能逐 token），逐 chunk 做正则匹配会漏。这里按段落缓冲：
段首像公告就先攒着，到段落结束（空行）再判定；判定不命中就把缓冲原样交还。

调用方拿到的是有序片段 `("text", 原文)` / `("notice", 提示)`：`notice` 要转成一条
`progress` 事件落库，别让公告无声无息消失（`docs/agent-listener.md` §13 排障表）。
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

#: 公告段首：可选的 `>` 引用、可选的 `**` 加粗，然后 `Warning:`（大小写不敏感）
_WARNING_START_RE = re.compile(r"(?i)[ \t]*(?:>[ \t]*)?(?:\*\*)?warning:(?:\*\*)?")

#: 段落内还必须出现其中之一，才认定是 CLI 公告（保守：普通告警不动）
_BANNER_HINTS = ("claude code", "auto mode")

#: 段落边界：中间只夹空白的空行
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")

#: 以空行收尾（后面可以再跟空格/制表符）
_PARAGRAPH_END_RE = re.compile(r"\n[ \t]*\n[ \t]*$")

#: 候选段落最长缓冲：超过还没出现公告特征就当普通正文放行，别把流式卡死
MAX_CANDIDATE_CHARS = 1200

#: 段落起点后剩余不足这么多字符时，才可能只是被 chunk 截断的关键字前缀
_PREFIX_LOOKAHEAD_CHARS = 12

#: 记住已收文本的尾部多少个字符（跨 chunk 判断段落边界，`\n` + 空白 + `\n` 足够）
_TAIL_CHARS = 16

#: 提示里保留的公告首行长度（progress 只留一行，太长的内容没意义）
NOTICE_PREVIEW_CHARS = 120


def is_cli_banner_paragraph(paragraph: str) -> bool:
    """整段是否 CLI 自带公告：`Warning:` 开头 + 提到 Claude Code / auto mode。"""
    text = paragraph.strip()
    if not text:
        return False
    if _WARNING_START_RE.match(text) is None:
        return False
    lowered = text.lower()
    return any(hint in lowered for hint in _BANNER_HINTS)


def banner_notice(paragraph: str) -> str:
    """剥掉公告后留给排查用的一行提示（首行、去掉引用/加粗标记、截断）。"""
    first = next((line.strip() for line in paragraph.splitlines() if line.strip()), "")
    plain = first.lstrip(">").strip().replace("**", "").replace("`", "")
    preview = " ".join(plain.split())
    if not preview:
        return "已忽略 CLI 公告"
    return f"已忽略 CLI 公告：{preview[:NOTICE_PREVIEW_CHARS]}"


def strip_cli_banners(text: str) -> tuple[str, list[str]]:
    """一次性剥离整段文本里的 CLI 公告（非流式兜底用），返回 `(干净文本, 提示列表)`。

    流式链路用 `CliBannerFilter`；这里是同一个状态机的一次性用法——CLI 一条 delta 都
    没产出、只剩 stdout 兜底时（`daemon.parseable_output`），别把公告当正文物化。
    """
    filt = CliBannerFilter()
    pieces = [*filt.feed(text), *filt.flush()]
    clean = "".join(piece for kind, piece in pieces if kind == "text")
    notices = [piece for kind, piece in pieces if kind == "notice"]
    return clean, notices


def _looks_like_warning_prefix(text: str) -> bool:
    """`text` 是不是 `Warning:` 段首的**前缀**（chunk 可能把它拦腰截断）。"""
    tail = text.lstrip(" \t")
    if tail.startswith(">"):
        tail = tail[1:].lstrip(" \t")
        if not tail:
            return True
    if tail.startswith("**"):
        tail = tail[2:]
    elif tail.startswith("*"):
        tail = tail[1:]
        if not tail:
            return True
    lowered = tail.lower()
    return len(lowered) < len("warning:") and "warning:".startswith(lowered)


def _ends_with_paragraph_break(text: str) -> bool:
    return bool(_PARAGRAPH_END_RE.search(text))


class CliBannerFilter:
    """按段落判定并丢弃 CLI 自带公告；跨 chunk 保持状态，每个 run 一个实例。

    段落边界靠**已收到的全部文本的尾巴**判断，而不是只看当前 chunk：partial 模式下两个
    换行会被拆到两个 delta 里，只看当前 chunk 就会漏掉「这里是段落起点」，公告于是被当
    成正文放出去（实测踩到过）。

    用法::

        filt = CliBannerFilter()
        for chunk in stream:            # ACP 的 agent_message_chunk / CLI 的 delta
            for kind, piece in filt.feed(chunk):   # kind ∈ {"text", "notice"}
                ...
        for kind, piece in filt.flush():           # 收尾：把半截候选段落判掉
            ...
    """

    def __init__(self) -> None:
        #: "normal"：正文直通；"candidate"：段首像公告，正在缓冲
        self._state = "normal"
        self._buffer = ""
        #: 最近若干个字符：跨 chunk 判断「下一段起始位置是不是段落起点」
        self._tail = ""
        #: 下一个 chunk 的起点是不是段落起点（文本开头也算）
        self._at_paragraph_start = True

    # -- 对外 -----------------------------------------------------------

    def feed(self, text: str) -> list[tuple[str, str]]:
        """喂一段流式文本，返回有序片段：`("text", …)` / `("notice", …)`。"""
        if not text:
            return []
        at_start = self._at_paragraph_start
        self._tail = (self._tail + text)[-_TAIL_CHARS:]
        self._at_paragraph_start = _ends_with_paragraph_break(self._tail)
        if self._state == "candidate":
            self._buffer += text
            return self._resolve(final=False)
        return self._process(text, at_start, final=False)

    def flush(self) -> list[tuple[str, str]]:
        """本轮结束：候选段落按「文末就是段落结尾」再判一次，别把正文吞掉。"""
        if self._state != "candidate":
            return []
        return self._resolve(final=True)

    # -- 内部 -----------------------------------------------------------

    def _process(self, data: str, at_start: bool, *, final: bool) -> list[tuple[str, str]]:
        if not data:
            return []
        position = self._find_start(data, at_start)
        if position is None:
            return [("text", data)]
        head = data[:position]
        self._buffer = data[position:]
        self._state = "candidate"
        out: list[tuple[str, str]] = [("text", head)] if head else []
        out.extend(self._resolve(final=final))
        return out

    def _find_start(self, data: str, at_start: bool) -> int | None:
        """找「可能是公告」的段落起点位置（关键字已到或只是关键字前缀都算）。"""
        positions: list[int] = [0] if at_start else []
        positions.extend(match.end() for match in _PARAGRAPH_BREAK_RE.finditer(data))
        full: list[int] = []
        partial: list[int] = []
        for position in positions:
            if _WARNING_START_RE.match(data, position) is not None:
                full.append(position)
                continue
            # 只有段落尾部剩余不足一个关键字长度时才可能是被 chunk 截断的前缀：
            # 也避免了在长 chunk 上对每个段落位置都扫一遍后缀（O(n²)）
            if len(data) - position <= _PREFIX_LOOKAHEAD_CHARS and _looks_like_warning_prefix(
                data[position:]
            ):
                partial.append(position)
        if full:
            return min(full)
        if partial:
            return min(partial)
        return None

    def _resolve(self, *, final: bool) -> list[tuple[str, str]]:
        """判定候选段落：命中就丢，不命中就原样交还，然后继续处理后续正文。"""
        buf = self._buffer
        if _WARNING_START_RE.match(buf) is None:
            # 关键字还没凑齐 / 已经不像公告：前缀继续等，否则放行
            if _looks_like_warning_prefix(buf) and not final:
                return []
            self._reset()
            return [("text", buf)] if buf else []

        break_match = _PARAGRAPH_BREAK_RE.search(buf)
        if break_match is not None:
            paragraph = buf[: break_match.start()]
            rest = buf[break_match.end() :]
            self._reset()
            out: list[tuple[str, str]] = []
            if is_cli_banner_paragraph(paragraph):
                out.append(("notice", _log_banner_notice(paragraph)))
            else:
                out.append(("text", buf[: break_match.end()]))
            return [*out, *self._process(rest, True, final=final)]

        if final:
            out = []
            if is_cli_banner_paragraph(buf):
                out.append(("notice", _log_banner_notice(buf)))
            else:
                out.append(("text", buf))
            self._reset()
            return out

        if not any(hint in buf.lower() for hint in _BANNER_HINTS) and len(buf) > MAX_CANDIDATE_CHARS:
            # 长段落一直没出现公告特征：不是公告，放行，别把流式卡住
            self._reset()
            return [("text", buf)]

        # 还没到段落结尾，继续攒
        return []

    def _reset(self) -> None:
        self._buffer = ""
        self._state = "normal"


def _log_banner_notice(paragraph: str) -> str:
    notice = banner_notice(paragraph)
    logger.info("已忽略 CLI 自带公告：%s", notice)
    return notice
