"""记忆主题检索（自主进化 Phase 3 · 片 C，`docs/agent-memory.md` §记忆结构）。

纯函数、确定性：把 `agent_memory_file` 里的 `memory/**/*.md` 解析成
`MemoryDocument`，再按关键词 / tags / status 过滤。口径：

- 关键词：子串匹配（case-insensitive），命中**标题 / description / 正文**任一即入选；
  查询先经 `memory_query.query_terms` 做轻量归一化（去口语虚词）与小同义短语扩展，
  仍是字面匹配、有界候选，不是语义检索 / 向量；
- tags：多标签 **AND**（全部命中才算），大小写不敏感；
- status：默认只回 `active`——`archived` / `outdated` / `superseded` 的结论不再当现行依据；
- 排序：score 降序（标题命中 5 / description 命中 3 / 正文命中次数封顶 10），同分按 path；
- 片段：正文首个命中点前后各 `SNIPPET_RADIUS` 字（折叠空白），没有正文命中回 description。

刻意**不做**语义检索 / 向量库 / embedding：agent 的记忆是十几个主题文件，确定性关键词
匹配够用，而且同样的查询永远得到同样的结果——复盘「当时为什么这么判断」时才对得上账。
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from app.agent.domain.memory_query import query_terms
from app.shared.kernel.errors import InvalidArgument

#: `docs/agent-memory.md` 的状态档；`superseded` 只由会话摘要产生（被更新的重叠区间替代）。
#: 缺省或无法识别按 `active`（宁可见不可藏）。
MEMORY_STATUSES: frozenset[str] = frozenset(
    {"active", "archived", "outdated", "superseded"}
)
MEMORY_STATUS_DEFAULT = "active"

#: 命中片段：正文命中点前后各取多少字，最终折叠后最多多少字。
SNIPPET_RADIUS = 40
MAX_SNIPPET_CHARS = 160

#: 排序权重：标题命中 > description 命中 > 正文命中次数（封顶，避免长文压过标题）。
TITLE_SCORE = 5
DESCRIPTION_SCORE = 3
MAX_BODY_SCORE = 10

MAX_QUERY_CHARS = 200
MAX_LIMIT = 100

_INDEX_LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\](.*)")
_INDEX_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*[—–\-:：]?\s*(.*)$")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class MemoryIndexEntry:
    """`MEMORY.md` 索引行：`- [[slug|主题名]] YYYY-MM-DD — 一句话描述`。"""

    title: str
    description: str


@dataclass(frozen=True, slots=True)
class MemoryDocument:
    """一份已解析的主题记忆文件。`body` 不含 frontmatter。"""

    path: str
    title: str
    description: str
    tags: tuple[str, ...]
    status: str
    updated: str | None
    related: tuple[str, ...]
    body: str

    @property
    def slug(self) -> str:
        return slug_of(self.path)


@dataclass(frozen=True, slots=True)
class MemoryHit:
    """一条命中结果（对 agent 展示的最小信息，不塞全文）。"""

    path: str
    slug: str
    title: str
    description: str
    tags: tuple[str, ...]
    status: str
    updated: str | None
    related: tuple[str, ...]
    snippet: str
    score: int


def slug_of(path: str) -> str:
    """`memory/risk-rules.md` / `memory/archive/old.md` → 文件名去扩展名。"""
    return path.rsplit("/", 1)[-1].removesuffix(".md")


def split_frontmatter(content: str) -> tuple[dict[str, str], str]:
    """拆 YAML frontmatter（只认 `key: value` 单行，不引 PyYAML）。

    未闭合的 `---` 视为普通正文：格式错的记忆宁可搜不到，也不要把说明当字段吃掉。
    """
    text = content.lstrip("﻿")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    fields: dict[str, str] = {}
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return fields, "\n".join(lines[index + 1 :])
        key, sep, value = line.partition(":")
        key = key.strip()
        if not sep or not key or key.startswith("#"):
            continue
        fields[key.casefold()] = _strip_comment(value)
    return {}, text


def parse_memory_index(content: str) -> dict[str, MemoryIndexEntry]:
    """把 `MEMORY.md` 的 `[[slug|主题名]] 日期 — 描述` 行解析成 slug → 条目。

    主题文件没写 H1 / description 时用索引里的做兜底标题与描述；索引本身不参与检索。
    """
    entries: dict[str, MemoryIndexEntry] = {}
    for line in content.splitlines():
        match = _INDEX_LINK_RE.search(line)
        if match is None:
            continue
        slug = match.group(1).strip()
        if not slug or slug in entries:
            continue
        title = (match.group(2) or "").strip() or slug
        rest = match.group(3).strip()
        date_match = _INDEX_DATE_RE.match(rest)
        description = date_match.group(2).strip() if date_match else rest
        entries[slug] = MemoryIndexEntry(title=title, description=description)
    return entries


def build_memory_document(
    path: str,
    content: str,
    *,
    index: Mapping[str, MemoryIndexEntry] | None = None,
) -> MemoryDocument:
    """解析一份主题记忆：frontmatter 优先，其次正文 H1 / `MEMORY.md` 索引。"""
    fields, body = split_frontmatter(content)
    slug = slug_of(path)
    entry = (index or {}).get(slug)
    title = (
        fields.get("title", "").strip()
        or _first_heading(body)
        or (entry.title if entry else "")
        or slug
    )
    description = fields.get("description", "").strip() or (
        entry.description if entry else ""
    )
    return MemoryDocument(
        path=path,
        title=title,
        description=description,
        tags=_parse_list(fields.get("tags", "")),
        status=_parse_status(fields.get("status", "")),
        updated=fields.get("updated") or None,
        related=_parse_list(fields.get("related", "")),
        body=body,
    )


def search_memory_documents(
    documents: Iterable[MemoryDocument],
    *,
    q: str,
    tags: Sequence[str] = (),
    status: str | None = None,
    limit: int = 20,
) -> list[MemoryHit]:
    """关键词 + tags(AND) + status 过滤，按 score 降序（同分 path 升序）返回前 `limit` 条。"""
    keyword = (q or "").strip()
    if not keyword:
        raise InvalidArgument("q 不能为空", code="memory.search.empty_query")
    if len(keyword) > MAX_QUERY_CHARS:
        raise InvalidArgument(
            f"q 最长 {MAX_QUERY_CHARS} 字", code="memory.search.query_too_long"
        )
    if not 1 <= limit <= MAX_LIMIT:
        raise InvalidArgument(f"limit 必须在 1–{MAX_LIMIT}", code="memory.search.bad_limit")
    wanted_status = _parse_filter_status(status)
    wanted_tags = _parse_tags(tags)

    terms = query_terms(keyword)
    patterns = [
        re.compile(re.escape(term), re.IGNORECASE) for term in terms
    ]
    hits: list[MemoryHit] = []
    for doc in documents:
        if doc.status != wanted_status:
            continue
        if wanted_tags and not wanted_tags.issubset(
            {tag.casefold() for tag in doc.tags}
        ):
            continue
        best_score = 0
        best_pattern: re.Pattern[str] | None = None
        for pattern in patterns:
            title_match = pattern.search(doc.title) is not None
            description_match = pattern.search(doc.description) is not None
            body_matches = len(pattern.findall(doc.body))
            if not (title_match or description_match or body_matches):
                continue
            score = (
                (TITLE_SCORE if title_match else 0)
                + (DESCRIPTION_SCORE if description_match else 0)
                + min(body_matches, MAX_BODY_SCORE)
            )
            if score > best_score:
                best_score = score
                best_pattern = pattern
        if best_pattern is None:
            continue
        hits.append(
            MemoryHit(
                path=doc.path,
                slug=doc.slug,
                title=doc.title,
                description=doc.description,
                tags=doc.tags,
                status=doc.status,
                updated=doc.updated,
                related=doc.related,
                snippet=_snippet(doc, best_pattern),
                score=best_score,
            )
        )
    hits.sort(key=lambda hit: (-hit.score, hit.path))
    return hits[:limit]


def _strip_comment(value: str) -> str:
    """`active   # active / archived` → `active`（只认空格后的 `#`）。"""
    head, sep, _ = value.partition(" #")
    return (head if sep else value).strip().strip("\"'").strip()


def _parse_list(raw: str) -> tuple[str, ...]:
    """内联列表或逗号分隔：`[交易, 风控]` / `[[a]], [[b]]` → 去重元组。"""
    text = _strip_comment(raw)
    # `[[slug]]` 是 related 的 wiki 链，不是内联列表——别把外层 `[[` 当方括号剥掉。
    if text.startswith("[") and text.endswith("]") and not text.startswith("[["):
        text = text[1:-1]
    items: list[str] = []
    for raw_item in text.split(","):
        item = raw_item.strip().strip("\"'").strip()
        if item.startswith("[[") and item.endswith("]]"):
            item = item[2:-2].split("|", 1)[0].strip()
        if item:
            items.append(item)
    return tuple(dict.fromkeys(items))


def _parse_status(raw: str) -> str:
    """缺省 / 无法识别的 status 按 `active`：藏起来比多回一条更难发现。"""
    status = _strip_comment(raw).casefold()
    return status if status in MEMORY_STATUSES else MEMORY_STATUS_DEFAULT


def _parse_filter_status(status: str | None) -> str:
    """调用方筛选值必须显式合法——传错不该静默按 active 返回。"""
    if status is None or not status.strip():
        return MEMORY_STATUS_DEFAULT
    wanted = status.strip().casefold()
    if wanted not in MEMORY_STATUSES:
        raise InvalidArgument(
            f"status 只能是 {'/'.join(sorted(MEMORY_STATUSES))}",
            code="memory.search.bad_status",
        )
    return wanted


def _parse_tags(tags: Sequence[str]) -> frozenset[str]:
    wanted = set()
    for raw in tags:
        for part in (raw or "").split(","):
            tag = part.strip().casefold()
            if tag:
                wanted.add(tag)
    return frozenset(wanted)


def _first_heading(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            if title:
                return title
    return ""


def _snippet(doc: MemoryDocument, pattern: re.Pattern[str]) -> str:
    """正文命中点周围一段；正文没命中就回 description（标题命中同样进得来）。"""
    match = pattern.search(doc.body)
    if match is not None:
        start = max(0, match.start() - SNIPPET_RADIUS)
        end = min(len(doc.body), match.end() + SNIPPET_RADIUS)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(doc.body) else ""
        return _collapse(prefix + doc.body[start:end] + suffix)
    if doc.description:
        return _collapse(doc.description)
    first_line = next(
        (
            line
            for line in doc.body.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ),
        "",
    )
    return _collapse(first_line)


def _collapse(text: str) -> str:
    collapsed = _WHITESPACE_RE.sub(" ", text).strip()
    if len(collapsed) <= MAX_SNIPPET_CHARS:
        return collapsed
    return collapsed[: MAX_SNIPPET_CHARS - 1].rstrip() + "…"
