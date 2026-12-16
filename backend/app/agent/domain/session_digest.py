"""会话摘要的纯规则（`docs/design/agent-proactive-memory.md` §8）。

摘要只是**派生材料**，不是新的真相来源：它从已经落库的可见聊天消息（`chat_message`
/ `chat_room_message`）生成一份有界、可追溯的 markdown，写到 `memory/session/`；
原话永远用 `session_search` 回溯。这里只放确定性逻辑（不依赖框架、不调用模型）：

- 目录/命名：`memory/session/<日期>-<线>-<起>-<止>.md`，一个区间一份；
- 内容：`## 来源` / `## 摘要` / `## 状态`，每条带消息序号，撤回消息标「已撤回」；
- 边界：单份 ≤2KB（按 UTF-8 字节），超出截断并明确写「区间未覆盖」；
- 生成方式：`structural`（确定性结构摘要），没有模型时也是可用的正式产物，
  不假装是模型写的；同一区间重复生成结果稳定，便于幂等。

它**不**决定水位、不判断可见范围、不写库——那些在 application / infrastructure。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

SESSION_DIGEST_DIR = "memory/session/"
DIGEST_TITLE_PREFIX = "会话摘要"
DIGEST_GENERATOR = "structural"
DIGEST_STATUSES = ("active", "superseded", "outdated")
DIGEST_VISIBILITIES = ("private", "room")
#: 单份摘要的字节上限（设计 §8.2 建议 ≤2KB）。超出时按条目裁剪，不截断半个字符。
MAX_DIGEST_BYTES = 2048
#: 一次 worker 最多处理的可见消息数；长区间按页推进，水位只到实际处理到的 seq。
MAX_DIGEST_MESSAGES = 400
#: 每条摘录的字符上限；区间再长也只摘「第一句/决定句」，不转储 transcript。
MAX_ITEM_CHARS = 56
#: 各类摘录条数上限。合起来远小于 2KB，留出头部与来源段。
MAX_USER_ITEMS = 4
MAX_AGENT_ITEMS = 3
MAX_OPEN_ITEMS = 2
MAX_NEXT_ITEMS = 2
#: 连续空白（含换行）折叠成一行，摘要里不放多段正文。
_WHITESPACE = re.compile(r"\s+")
#: 明显像凭据的片段：写进摘要前脱敏（摘要会被 owner 看到，也会同步到本地文件）。
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
)
_SECRET_MASK = "[已脱敏]"
#: 用户句子里的「未决」信号；带问号同样算未决。
_OPEN_MARKERS = ("待确认", "还没", "未定", "不确定", "要不要", "是否", "?", "？")
#: 用户句子里的「下一步」信号。
_NEXT_MARKERS = ("明天", "后天", "下周", "稍后", "回头", "盘前", "盘后", "记得", "安排")
#: agent 自述里常见的决定/结论信号。
_DECISION_MARKERS = ("决定", "结论", "按", "改为", "不买", "买入", "卖出", "止损", "仓位")


@dataclass(frozen=True, slots=True)
class DigestState:
    """一条会话线的摘要水位与任务状态（application 侧读这个，不碰 ORM 行）。"""

    agent_id: UUID
    line: str
    room_id: int | None
    visibility: str
    last_seq: int
    pending_to_seq: int | None
    state: str
    attempts: int
    next_attempt_at: datetime | None
    lease_until: datetime | None
    last_error: str | None
    last_digest_path: str | None
    last_digest_at: datetime | None
    skipped_count: int
    failure_count: int
    superseded_count: int


@dataclass(frozen=True, slots=True)
class DigestRecord:
    """一份已生成的摘要（一个消息区间）。"""

    id: int
    agent_id: UUID
    line: str
    room_id: int | None
    visibility: str
    start_seq: int
    end_seq: int
    path: str
    content: str
    status: str
    generator: str
    dedupe_key: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class VisibleMessage:
    """服务端已确认调用方可见的一条消息（原话检索与摘要共用）。"""

    seq: int
    role: str
    content: str
    created_at: datetime
    recalled: bool
    conversation_id: int | None = None
    room_id: int | None = None


@dataclass(frozen=True, slots=True)
class DigestMessage:
    """摘要输入：只保留调用方已确认可见的 user/agent 消息。"""

    seq: int
    role: str
    content: str
    created_at: datetime
    recalled: bool = False


def is_session_path(path: str) -> bool:
    """`memory/session/` 下的文件不是主题记忆：默认索引/图谱/普通检索都要排除。"""
    return path.startswith(SESSION_DIGEST_DIR)


def digest_line_of(content: str) -> str | None:
    """从摘要 frontmatter 取会话线；`main` → 主线空串，缺字段返回 None。

    仅用于读侧可见性：摘要正文可能已被同步到本地，不能靠调用方自觉按行过滤。
    """
    text = content or ""
    if not text.startswith("---"):
        return None
    for raw in text.splitlines()[1:]:
        if raw.strip() == "---":
            break
        if raw.startswith("line:"):
            value = raw.split(":", 1)[1].strip().strip('"').strip("'")
            return "" if value in {"", "main"} else value
    return None


def line_slug(line: str) -> str:
    """会话线 → 文件名片段：空串是主线 `main`，`room:42` 是 `room-42`。"""
    text = (line or "").strip()
    if not text:
        return "main"
    return re.sub(r"[^0-9a-zA-Z_-]+", "-", text).strip("-") or "main"


def digest_path(
    moment: datetime, line: str, start_seq: int, end_seq: int
) -> str:
    """`memory/session/2026-12-16-main-1201-1280.md`（人找文件用；定位靠正文来源段）。"""
    return f"{SESSION_DIGEST_DIR}{moment.strftime('%Y-%m-%d')}-{line_slug(line)}-{start_seq}-{end_seq}.md"


def digest_dedupe_key(agent_id: object, line: str, start_seq: int, end_seq: int) -> str:
    return f"session_digest:{agent_id}:{line or 'main'}:{start_seq}:{end_seq}"


def redact_secrets(text: str) -> str:
    """去掉明显的密钥/token/长十六进制串；宁可少摘，也不把凭据写进摘要。"""
    value = text or ""
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(_SECRET_MASK, value)
    return value


def one_line(text: str, limit: int = MAX_ITEM_CHARS) -> str:
    """折叠空白 + 截断到 limit 字符；空内容返回空串。"""
    value = _WHITESPACE.sub(" ", redact_secrets(text or "")).strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _bullets(
    messages: Iterable[DigestMessage],
    markers: Sequence[str],
    limit: int,
) -> list[str]:
    items: list[str] = []
    for message in messages:
        # 撤回正文只留在原消息表做审计；摘要/召回/检索都不能把正文再抄一遍。
        if message.recalled:
            continue
        text = one_line(message.content)
        if not text:
            continue
        if markers and not any(marker in text for marker in markers):
            continue
        items.append(
            f"- seq {message.seq}（{message.created_at.strftime('%m-%d %H:%M')}）：{text}"
        )
        if len(items) >= limit:
            break
    return items


def build_structural_digest(
    messages: Sequence[DigestMessage],
    *,
    line: str,
    visibility: str,
    start_seq: int,
    end_seq: int,
    generated_at: datetime,
    status: str = "active",
    generator: str = DIGEST_GENERATOR,
) -> str:
    """把一段可见消息压成有界、可追溯的结构摘要（确定性，重复生成结果稳定）。

    输入必须已经过可见范围校验；这里不再判断归属。撤回消息只计数量、**不抄正文**，
    也不进入「下一步」——避免迟到摘要把旧指令复活。
    """
    ordered = sorted(messages, key=lambda item: item.seq)
    users = [m for m in ordered if m.role == "user"]
    agents = [m for m in ordered if m.role == "agent"]
    open_items = _bullets(
        [m for m in users if not m.recalled], _OPEN_MARKERS, MAX_OPEN_ITEMS
    )
    next_items = _bullets(
        [m for m in users if not m.recalled], _NEXT_MARKERS, MAX_NEXT_ITEMS
    )
    user_items = _bullets(users, (), MAX_USER_ITEMS)
    agent_items = _bullets(agents, _DECISION_MARKERS, MAX_AGENT_ITEMS)
    if not agent_items:
        agent_items = _bullets(agents, (), MAX_AGENT_ITEMS)
    recalled = [m for m in ordered if m.recalled]
    scope_text = "private（该 agent 与 owner 的私聊）" if visibility == "private" else f"room（{line}）"

    description = one_line(
        (user_items[0].split("：", 1)[-1] if user_items else "本区间没有用户消息"),
        80,
    )
    lines = [
        "---",
        f"title: {DIGEST_TITLE_PREFIX} {generated_at.strftime('%Y-%m-%d')} {line or 'main'} {start_seq}-{end_seq}",
        f"description: {description}",
        "tags: [session, digest]",
        f"status: {status if status in DIGEST_STATUSES else 'active'}",
        f"updated: {generated_at.strftime('%Y-%m-%dT%H:%M:%S')}",
        "source: session_digest",
        f"visibility: {visibility}",
        f"line: {line or 'main'}",
        f"range: {start_seq}-{end_seq}",
        f"generator: {generator}",
        "---",
        "",
        "## 来源",
        f"- 会话线：{line or 'main'}",
        f"- 消息区间：seq {start_seq}–{end_seq}",
        f"- 可见范围：{scope_text}",
        f"- 生成时间：{generated_at.strftime('%Y-%m-%dT%H:%M:%S')}",
        f"- 生成方式：{generator}（确定性结构摘要，不调用模型；原话用 session_search 回溯）",
        "",
        "## 摘要",
    ]
    if user_items:
        lines.append("- 用户要求：")
        lines.extend(f"  {item}" for item in user_items)
    if agent_items:
        lines.append("- agent 自述（不是执行回执）：")
        lines.extend(f"  {item}" for item in agent_items)
    if open_items:
        lines.append("- 未决：")
        lines.extend(f"  {item}" for item in open_items)
    if next_items:
        lines.append("- 下一步（用户提到，尚未核验是否执行）：")
        lines.extend(f"  {item}" for item in next_items)
    if not (user_items or agent_items):
        lines.append("- 本区间没有可摘要的用户/agent 可见消息。")
    if recalled:
        lines.append(f"- 已撤回：{len(recalled)} 条（只作历史证据，不能当现行指令）")
    lines.extend(["", "## 状态", f"- {status if status in DIGEST_STATUSES else 'active'}", ""])
    return _fit_bytes(lines, MAX_DIGEST_BYTES)


def _fit_bytes(lines: list[str], max_bytes: int) -> str:
    """淘汰尾部条目直到总字节数不超上限，**并保留截断标记**。

    标记本身占字节，先把它从预算里扣掉，避免「裁到刚好不超限、加标记又超」。
    淘汰顺序：先删摘要里的缩进条目，再删顶层条目；标题/来源/状态骨架最后保。
    """
    marker = "\n_（区间过长，已按 2KB 上限截断；完整原话用 session_search 回溯）_\n"
    text = "\n".join(lines)
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    budget = max_bytes - len(marker.encode("utf-8"))
    if budget <= 0:
        return marker.strip()
    trimmed = list(lines)

    def size() -> int:
        return len("\n".join(trimmed).encode("utf-8"))

    for prefix in ("  - ", "- "):
        for index in range(len(trimmed) - 1, -1, -1):
            if trimmed[index].startswith(prefix):
                del trimmed[index]
                if size() <= budget:
                    break
        if size() <= budget:
            break
    body = "\n".join(trimmed)
    if len(body.encode("utf-8")) > budget:
        # 极端情况：骨架自己就超限（异常输入）——按字节边界硬截，不劈开多字节字符。
        body = body.encode("utf-8")[:budget].decode("utf-8", "ignore")
    return body + marker
