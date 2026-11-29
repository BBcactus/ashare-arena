"""Prompt 快照的领域规则（`docs/prompt-management.md` §5–§6）。

这里只做纯计算：截断、密钥擦洗、分段区间校验。**不碰数据库、不 import 框架**，因为
这些规则会同时被上报端点（agent key）与测试复用；落库由 infrastructure 的仓储实现。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

#: 单条 prompt 上限（文档 §5.3）。超限截断而不是拒绝：审计旁路不能因为 prompt 变长
#: 就让整轮交易失败。
MAX_CONTENT_CHARS = 65_536

#: 合法变体。attempt 是同一轮的重试序号（0 = 首轮）。
VARIANTS = frozenset({"full", "resume"})

#: 静态段实际走的通道（item 227）。与 listener 侧
#: `app/agent/listener/prompt.py` 的 `SYSTEM_CHANNEL_*` 常量逐字对应——两边是
#: 跨进程协议，不 import 同一份常量，改名字必须同时改。
#: `inline` = 静态段还在用户消息里（老行为）；其余三条 = 进了 system 提示词。
SYSTEM_CHANNELS = frozenset(
    {"acp_session_new", "cli_flag", "inline", "reused"}
)

#: 密钥擦洗：键值对整体替换成 `***`，避免把 apikey 写进 90 天的审计库。
#: 只擦已知形态（项目 env / sk- / 中转站 header），不做「看起来像密钥」的模糊匹配。
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(ARENA_[A-Z_]*KEY\s*[=:]\s*)\S+"), r"\1***"),
    (re.compile(r"sk-[A-Za-z0-9]{16,}"), "***"),
    (re.compile(r"(X-ZT-Key\s*[:=]\s*)\S+", re.IGNORECASE), r"\1***"),
)


@dataclass(frozen=True, slots=True)
class SectionSpan:
    """一段在正文里的区间。服务端只存区间，读侧现切正文（避免重复存全文）。"""

    key: str
    title: str
    source: str
    start: int
    end: int
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "source": self.source,
            "start": self.start,
            "end": self.end,
            "truncated": self.truncated,
        }


@dataclass(frozen=True, slots=True)
class PromptSnapshot:
    """待落库的一份 prompt 快照（值对象）。

    `agent_id` 来自鉴权身份，不从 body 取——agent 不能替别人写审计。
    """

    agent_id: UUID
    session_id: str
    variant: str
    attempt: int
    content: str
    content_sha256: str
    content_chars: int
    truncated: bool
    sections: tuple[SectionSpan, ...]
    sections_ok: bool
    reported_at: datetime
    run_id: int | None = None
    batch_id: str = ""
    used: bool = False
    fallback: bool = False
    rotated: bool = False
    transport: str = ""
    cli: str = ""
    listener_version: str = ""
    origin: str = ""
    access: str = "held"
    trigger_event_id: int | None = None
    session: dict[str, Any] = field(default_factory=dict)
    #: 静态段实际走的通道（item 227）；None = 老 listener 没上报，不等于 inline
    system_channel: str | None = None
    #: 进 system 段的字数；None = 未上报
    system_chars: int | None = None
    #: 本轮**实际使用**的客户端会话号（item 243 S1b）：ACP = `session/new` 返回或
    #: `session/load` 成功的 id，CLI = 本轮 `--resume` 的会话号；None = 本轮没建也
    #: 没续会话（inline / 起进程就失败）或老 listener 没上报——**不回填、不猜**，
    #: 读侧把 None 显示成「未分组」。
    context_session_id: str | None = None


class PromptStorePort(Protocol):
    """写 prompt 快照的端口（infrastructure 用 Postgres upsert 实现）。"""

    async def insert_if_absent(self, snapshot: PromptSnapshot) -> tuple[int, bool]:
        """插入一条；幂等键已存在时返回已有 id 与 `created=False`。"""
        ...


def content_digest(content: str) -> tuple[str, int]:
    """服务端口径的 sha256 与字符数（客户端上报的值一律不信）。"""
    encoded = content.encode("utf-8")
    return hashlib.sha256(encoded).hexdigest(), len(content)


def scrub_secrets_with_spans(text: str) -> tuple[str, list[tuple[int, int, str]]]:
    """擦洗密钥，同时返回 `(原文起点, 原文终点, 替换文本)`，供分段区间做位移。

    先算所有替换再一次性拼，避免边替换边查找导致偏移错乱。重叠时保留先出现的
    （按起点排序、跳过与上一段重叠的匹配）。
    """
    matches: list[tuple[int, int, str]] = []
    for pattern, replacement in _SECRET_PATTERNS:
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(start < prior_end and end > prior_start for prior_start, prior_end, _ in matches):
                continue
            rendered = match.expand(replacement)
            matches.append((start, end, rendered))
    if not matches:
        return text, []
    matches.sort(key=lambda item: item[0])
    pieces: list[str] = []
    cursor = 0
    for start, end, rendered in matches:
        pieces.append(text[cursor:start])
        pieces.append(rendered)
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces), matches


def _map_position(position: int, spans: list[tuple[int, int, str]]) -> tuple[int, bool]:
    """把原文偏移映射到擦洗后的正文偏移；返回 `(新偏移, 是否落在替换内部)`。"""
    delta = 0
    for start, end, rendered in spans:
        if position <= start:
            break
        if position < end:
            inside = position - start
            return start + delta + min(inside, len(rendered)), True
        delta += len(rendered) - (end - start)
    return position + delta, False


def validate_sections(
    raw: list[dict[str, Any]] | None,
    *,
    limit: int,
    scrub_spans: list[tuple[int, int, str]] | None = None,
) -> tuple[list[SectionSpan], bool]:
    """校验并归一化客户端上报的分段。

    文档 §6.2：必须有序、不重叠、`0 <= start < end <= len(content)`。任何一条不合法
    就整组丢掉（保留正文），返回 `([], False)`——半对半错的分段比没有分段更误导读侧。

    `scrub_spans` 非空时，先把原文偏移映射到擦洗后的正文；边界正好落在被替换的密钥
    内部的段整段丢掉（切出来的文本没有意义）。
    """
    if not raw:
        return [], True
    spans: list[SectionSpan] = []
    previous_end = 0
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return [], False
        key = item.get("key")
        start = item.get("start")
        end = item.get("end")
        if not isinstance(key, str) or not key.strip():
            return [], False
        if isinstance(start, bool) or isinstance(end, bool):
            return [], False
        if not isinstance(start, int) or not isinstance(end, int):
            return [], False
        if start < 0 or end <= start or end > limit or start < previous_end:
            return [], False
        if scrub_spans:
            start, start_inside = _map_position(start, scrub_spans)
            end, end_inside = _map_position(end, scrub_spans)
            if start_inside or end_inside or end <= start:
                continue
        spans.append(
            SectionSpan(
                key=key.strip()[:64],
                title=str(item.get("title") or "")[:200],
                source=str(item.get("source") or "")[:64],
                start=start,
                end=end,
                truncated=bool(item.get("truncated")),
            )
        )
        previous_end = end
    # 擦洗可能让部分段被丢掉；剩下的仍必须有序（前面的判断已按原始顺序通过）
    return spans, True


def normalize_content(
    raw: str,
) -> tuple[str, str, int, bool, list[tuple[int, int, str]]]:
    """擦洗 + 截断，返回 `(正文, sha256, 字符数, 是否截断, 擦洗位移表)`。"""
    scrubbed, scrub_spans = scrub_secrets_with_spans(raw)
    truncated = len(scrubbed) > MAX_CONTENT_CHARS
    content = scrubbed[:MAX_CONTENT_CHARS] if truncated else scrubbed
    digest, chars = content_digest(content)
    return content, digest, chars, truncated, scrub_spans


def trim_sections(sections: list[SectionSpan], content_chars: int) -> list[SectionSpan]:
    """截断后去掉越界或与正文末尾相交的段（文档 §5.3）。"""
    return [section for section in sections if section.end <= content_chars]
