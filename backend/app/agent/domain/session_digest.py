"""会话摘要的纯规则（`docs/design/agent-proactive-memory.md` §8）。

摘要只是**派生材料**，不是新的真相来源：它从已经落库的可见聊天消息（`chat_message`
/ `chat_room_message`）生成一份有界、可追溯的 markdown，写到 `memory/session/`；
原话永远用 `session_search` 回溯。这里只放确定性逻辑（不依赖框架、不调用模型）：

- 目录/命名：`memory/session/<日期>-<线>-<起>-<止>.md`，一个区间一份；
- 内容：`## 来源` / `## 摘要` / `## 状态`，每条带消息序号，撤回消息标「已撤回」；
- 预算：不再用一个拍脑袋的 2KB 字节上限按尾部盲删。见下方「预算策略」；
- 生成方式：`structural`（确定性结构摘要），没有模型时也是可用的正式产物，
  不假装是模型写的；同一区间重复生成结果稳定，便于幂等。

## 预算策略（`DIGEST_BUDGET_POLICY`）

1. 预算单位是**估算 token**：`ceil(len(line.encode("utf-8")) / 3) + 每行 4 token`。
   UTF-8 按字节计，中文一个字符 3 字节 ≈ 1 token；每行 4 token 是消息/列表项
   标记开销的保守估计。不依赖具体模型 tokenizer，因此可复现、可测试。
2. 默认预算不是「把 2KB 改大」，而是按 provider 上下文窗口的 1% 推导并夹在
   `[MIN_DIGEST_TOKENS, MAX_DIGEST_TOKENS]`；窗口取运行时实报值
   （`run_record.context_size`，如 ACP usage_update），不知道窗口或值非法时用
   `DEFAULT_DIGEST_TOKENS=768`。
3. 事实按优先级进入预算：安全规则引用 → 未决承诺 → 下一步 → agent 决定/自述
   → 重要偏好 → 其它用户要求。骨架（frontmatter / 来源 / 状态）与预算标记先
   保留，剩余预算才分给条目；不会从末尾盲删，也不会让靠后的安全规则被挤掉。
4. 有条目未纳入时，正文显式写出未纳入条数与范围，并提示完整原话用
   `session_search` 回溯；未纳入范围不是「没有发生」。

它**不**决定水位、不判断可见范围、不写库——那些在 application / infrastructure。
"""

from __future__ import annotations

import math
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

#: 预算口径版本；改估算规则或优先级时同步 bump（落 frontmatter 便于回查）。
DIGEST_BUDGET_POLICY = "fact-priority-v2"
DIGEST_TOKEN_ESTIMATE = "utf8_bytes_div_3_plus_4_per_line"
#: 每行消息/列表项的推理与格式开销（保守估计，和内容估算一起计入预算）。
MESSAGE_OVERHEAD_TOKENS = 4
#: 超过该 UTF-8 字节数按内容部分折算估算 token；用于可复现估算。
_UTF8_BYTES_PER_TOKEN = 3
#: provider 上下文窗口的默认份额（摘要只是辅助材料，不能占满工作上下文）。
PROVIDER_CONTEXT_SHARE = 0.01
#: 1% 份额的夹取范围：下限覆盖骨架(frontmatter/来源/状态)+压缩标记+至少一条事实；
#: 上限防止超长上下文把摘要本身撑成新的上下文负担。
MIN_DIGEST_TOKENS = 512
MAX_DIGEST_TOKENS = 1536
#: 未提供 provider 窗口时的保守默认（约 2.3KB 文本），不是旧 2KB 字节上限的放大版。
#: **已知边界（item 170 P2-4）**：当前实际上恒为此值——`run_record.context_size` 只有
#: ACP `usage_update` 会写，CLI 路径不上报窗口；接入 provider 窗口另开切片。
DEFAULT_DIGEST_TOKENS = 768
#: 兼容旧调用方/测试的字节门面：由 token 预算折算，不再是独立的硬编码 2KB。
MAX_DIGEST_BYTES = MAX_DIGEST_TOKENS * _UTF8_BYTES_PER_TOKEN

#: 一次 worker 最多处理的可见消息数；长区间按页推进，水位只到实际处理到的 seq。
MAX_DIGEST_MESSAGES = 400
#: 连续复用会话（不切会话）中途摘要的**触发节奏**：一条线累计新增可见消息达到这个数
#: 就在下一次唤醒时登记一次增量摘要。它是摘要触发阈值，不是会话长度上限——超了也不
#: 强制换会话。0/负数 = 关闭中途触发（只在切会话时登记）。
DEFAULT_CONTINUOUS_MIN_MESSAGES = 20
#: 每条摘录的字符上限；区间再长也只摘「第一句/决定句」，不转储 transcript。
MAX_ITEM_CHARS = 56
#: 各类摘录条数上限。预算按 token 另算，这里只防单类刷屏。
MAX_SAFETY_ITEMS = 3
MAX_USER_ITEMS = 4
MAX_AGENT_ITEMS = 3
MAX_PREFERENCE_ITEMS = 3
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
#: 用户/agent 句子里的「安全规则/硬约束」信号：预算再紧也优先保留。
_SAFETY_MARKERS = (
    "风控",
    "禁止",
    "不得",
    "不许",
    "必须",
    "权限",
    "安全",
    "熔断",
    "仓位上限",
    "限额",
    "止损",
    "不能买",
    "不要买",
    "别买",
    "合规",
    "mandate",
    "kill_switch",
    "只许",
    "只能",
)
#: 用户句子里的「未决」信号；带问号同样算未决。
_OPEN_MARKERS = ("待确认", "还没", "未定", "不确定", "要不要", "是否", "?", "？")
#: 用户句子里的「下一步」信号。
_NEXT_MARKERS = ("明天", "后天", "下周", "稍后", "回头", "盘前", "盘后", "记得", "安排")
#: 用户句子里的「重要偏好」信号。
_PREFERENCE_MARKERS = ("以后", "默认", "喜欢", "偏好", "不要", "别再", "记住", "优先", "一律", "都")
#: agent 自述里常见的决定/结论信号。
_DECISION_MARKERS = ("决定", "结论", "按", "改为", "不买", "买入", "卖出", "止损", "仓位")

#: 类别 → 事实优先级（数字越小越优先）。标题变化时 fitter 仍按此表识别。
_SECTION_PRIORITIES: dict[str, int] = {
    "- 安全规则引用：": 0,
    "- 未决：": 1,
    "- 下一步（用户提到，尚未核验是否执行）：": 2,
    "- agent 自述（不是执行回执）：": 3,
    "- 重要偏好：": 4,
    "- 用户要求：": 5,
    "- 已撤回：": 6,
}
_SECTION_HEADING_TOKENS = {
    "- 安全规则引用：": 0,
    "- 未决：": 1,
    "- 下一步（用户提到，尚未核验是否执行）：": 2,
    "- agent 自述（不是执行回执）：": 3,
    "- 重要偏好：": 4,
    "- 用户要求：": 5,
    "- 已撤回：": 6,
}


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


@dataclass(frozen=True, slots=True)
class _Section:
    heading: str
    priority: int
    items: tuple[str, ...] = ()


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


# ---------------------------------------------------------------- 预算口径


def estimate_tokens(text: str) -> int:
    """保守估算文本 token 数：UTF-8 字节数 / 3 向上取整 + 每行 4 token 开销。

    不依赖第三方 tokenizer（domain 零依赖，listener 也不能打包大字典）。
    UTF-8 字节口径自然覆盖中文/emoji 等多字节字符，不会按 UTF-16 长度低估；
    每行开销覆盖 role/列表项/序号标记。实际 provider tokenizer 可不同，所以这是
    预算控制用的上界估计，不是计费口径（计费仍以 provider usage 为准）。
    """
    lines = (text or "").splitlines() or [""]
    total = 0
    for line in lines:
        if not line:
            continue
        total += math.ceil(len(line.encode("utf-8")) / _UTF8_BYTES_PER_TOKEN)
        total += MESSAGE_OVERHEAD_TOKENS
    return total


def digest_token_budget(provider_context_tokens: int | None = None) -> int:
    """按 provider 上下文窗口推导摘要 token 预算（1%，夹在固定安全区间）。

    窗口缺省/非法（非 int、bool、<=0）时回退 `DEFAULT_DIGEST_TOKENS`。
    """
    if isinstance(provider_context_tokens, bool) or not isinstance(provider_context_tokens, int):
        return DEFAULT_DIGEST_TOKENS
    if provider_context_tokens <= 0:
        return DEFAULT_DIGEST_TOKENS
    share = math.floor(provider_context_tokens * PROVIDER_CONTEXT_SHARE)
    return max(MIN_DIGEST_TOKENS, min(MAX_DIGEST_TOKENS, share))


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    """只保留能放进 max_tokens 的完整前缀（按字符回退，不劈开多字节字符）。"""
    if max_tokens <= 0 or not text:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    # 先按每行最小成本（估算 + 行开销）找可行长度；用二分找最大字符前缀。
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens(text[:mid]) <= max_tokens:
            low = mid
        else:
            high = mid - 1
    return text[:low]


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


def _message_line(message: DigestMessage) -> str:
    text = one_line(message.content)
    return f"- seq {message.seq}（{message.created_at.strftime('%m-%d %H:%M')}）：{text}"


def _take_messages(
    messages: Iterable[DigestMessage],
    *,
    markers: Sequence[str] = (),
    limit: int,
    used: set[tuple[int, str]],
) -> list[str]:
    """按原顺序取非撤回消息；一条消息只进入优先级最高的一个类别。"""
    items: list[str] = []
    for message in messages:
        if message.recalled:
            continue
        text = one_line(message.content)
        if not text:
            continue
        if markers and not any(marker in text for marker in markers):
            continue
        key = (message.seq, text)
        if key in used:
            continue
        used.add(key)
        items.append(_message_line(message))
        if len(items) >= limit:
            break
    return items


def _bullets(
    messages: Iterable[DigestMessage],
    markers: Sequence[str],
    limit: int,
) -> list[str]:
    """兼容旧单测/调用方的简单摘录函数。"""
    used: set[tuple[int, str]] = set()
    return _take_messages(messages, markers=markers, limit=limit, used=used)


def _sections(messages: Sequence[DigestMessage]) -> list[_Section]:
    users = [m for m in messages if m.role == "user" and not m.recalled]
    agents = [m for m in messages if m.role == "agent" and not m.recalled]
    all_live = [m for m in messages if not m.recalled]
    used: set[tuple[int, str]] = set()
    sections = [
        _Section(
            "- 安全规则引用：",
            _SECTION_HEADING_TOKENS["- 安全规则引用："],
            tuple(
                _take_messages(all_live, markers=_SAFETY_MARKERS, limit=MAX_SAFETY_ITEMS, used=used)
            ),
        ),
        _Section(
            "- 未决：",
            _SECTION_HEADING_TOKENS["- 未决："],
            tuple(_take_messages(users, markers=_OPEN_MARKERS, limit=MAX_OPEN_ITEMS, used=used)),
        ),
        _Section(
            "- 下一步（用户提到，尚未核验是否执行）：",
            _SECTION_HEADING_TOKENS["- 下一步（用户提到，尚未核验是否执行）："],
            tuple(_take_messages(users, markers=_NEXT_MARKERS, limit=MAX_NEXT_ITEMS, used=used)),
        ),
        _Section(
            "- 重要偏好：",
            _SECTION_HEADING_TOKENS["- 重要偏好："],
            tuple(
                _take_messages(
                    users, markers=_PREFERENCE_MARKERS, limit=MAX_PREFERENCE_ITEMS, used=used
                )
            ),
        ),
        # agent 自述：优先保留决定/结论，再用其余自述补足上限。
        _Section(
            "- agent 自述（不是执行回执）：",
            _SECTION_HEADING_TOKENS["- agent 自述（不是执行回执）："],
            tuple(
                (
                    agent_items := _take_messages(
                        agents, markers=_DECISION_MARKERS, limit=MAX_AGENT_ITEMS, used=used
                    )
                )
                + _take_messages(
                    agents,
                    limit=max(0, MAX_AGENT_ITEMS - len(agent_items)),
                    used=used,
                )
            ),
        ),
        _Section(
            "- 用户要求：",
            _SECTION_HEADING_TOKENS["- 用户要求："],
            tuple(_take_messages(users, limit=MAX_USER_ITEMS, used=used)),
        ),
    ]
    return [section for section in sections if section.items]


def _fit_sections(
    prefix_lines: Sequence[str],
    sections: Sequence[_Section],
    suffix_lines: Sequence[str],
    *,
    budget_tokens: int,
    range_label: str,
) -> str:
    """按事实优先级把条目装进 token 预算，并显式标出未纳入范围。

    骨架先占预算；条目按 `(priority, 原顺序)` 贪心纳入（短条目不会因为长条目
    失败而全部丢掉）；section 标题与条目一起计费，标题只在第一条被纳入时付费。
    """
    full_lines = list(prefix_lines)
    for section in sections:
        full_lines.append(section.heading)
        full_lines.extend(f"  {item}" for item in section.items)
    full_lines.extend(suffix_lines)
    full = "\n".join(full_lines)
    if estimate_tokens(full) <= budget_tokens:
        return full

    # 标记先按最宽数字留预算，保证最终一定带标记且不超预算。
    marker_template = (
        "_（摘要超出预算，已按事实优先级压缩/截断：未纳入 {omitted} 条"
        "（{scope}）；完整原话用 session_search 回溯 {range_label}）_"
    )
    max_scope = (
        "、".join(section.heading[2:].rstrip("：") for section in sections)[:60] or "其它条目"
    )
    marker_reserve = estimate_tokens(
        marker_template.format(
            omitted=max(999, sum(len(section.items) for section in sections)),
            scope=max_scope,
            range_label=range_label,
        )
    )

    prefix_text = "\n".join(prefix_lines)
    suffix_text = "\n".join(suffix_lines)
    skeleton_tokens = estimate_tokens(prefix_text) + estimate_tokens(suffix_text)
    available = budget_tokens - skeleton_tokens - marker_reserve
    if available <= 0:
        # 骨架本身已超限：保留摘要标记并尽量保留前缀（来源/范围不静默丢失）。
        marker = marker_template.format(
            omitted=sum(len(s.items) for s in sections), scope="全部", range_label=range_label
        )
        budget_for_prefix = max(0, budget_tokens - estimate_tokens(marker))
        head = _truncate_to_tokens(prefix_text, budget_for_prefix)
        return (head + ("\n" if head else "") + marker).strip()

    # 候选条目按优先级排序；同优先级保持原顺序，结果可复现。
    candidates: list[tuple[int, int, int, str]] = []
    for section_index, section in enumerate(sections):
        for item_index, item in enumerate(section.items):
            priority = section.priority
            # 任一条目命中安全信号都提升到最高优先级（防止被归在低优先类）。
            if any(marker in item for marker in _SAFETY_MARKERS):
                priority = min(priority, 0)
            candidates.append((priority, section_index, item_index, item))
    candidates.sort()

    selected: dict[int, list[str]] = {i: [] for i in range(len(sections))}
    selected_items: set[tuple[int, int]] = set()
    used_tokens = 0
    active_sections: set[int] = set()
    for _priority, section_index, item_index, item in candidates:
        section = sections[section_index]
        cost = estimate_tokens(f"  {item}")
        if section_index not in active_sections:
            cost += estimate_tokens(section.heading)
        if used_tokens + cost > available:
            continue
        used_tokens += cost
        selected[section_index].append(item)
        selected_items.add((section_index, item_index))
        active_sections.add(section_index)

    for section_index, section in enumerate(sections):
        # 保持条目在 section 里的原顺序。
        selected[section_index] = [
            item for idx, item in enumerate(section.items) if (section_index, idx) in selected_items
        ]

    omitted_total = sum(
        len(section.items) - len(selected[idx]) for idx, section in enumerate(sections)
    )
    omitted_labels = [
        section.heading[2:].rstrip("：")
        for idx, section in enumerate(sections)
        if len(selected[idx]) < len(section.items)
    ]
    if omitted_total:
        scope = "、".join(omitted_labels)[:60] if omitted_labels else "其它条目"
        marker = marker_template.format(omitted=omitted_total, scope=scope, range_label=range_label)
    else:
        marker = ""

    def render(scope_override: str | None = None) -> str:
        output: list[str] = list(prefix_lines)
        for idx, section in enumerate(sections):
            if not selected[idx]:
                continue
            output.append(section.heading)
            output.extend(f"  {item}" for item in selected[idx])
        output.extend(suffix_lines)
        if omitted_total:
            scope_text = scope_override or (
                "、".join(
                    section.heading[2:].rstrip("：")
                    for idx, section in enumerate(sections)
                    if len(selected[idx]) < len(section.items)
                )[:60]
                or "其它条目"
            )
            output.append(
                marker_template.format(
                    omitted=omitted_total, scope=scope_text, range_label=range_label
                )
            )
        return "\n".join(output)

    text = render()
    if estimate_tokens(text) <= budget_tokens:
        return text
    # 理论上不会到这里（marker_reserve 已按最坏 scope/条数留足）。真超了也不从末尾
    # 盲删：先缩短 marker，再逐条去掉最低优先级条目并重算，安全规则/未决最后才动。
    text = render("完整范围见来源")
    while estimate_tokens(text) > budget_tokens and omitted_total:
        chosen: list[tuple[int, int, int, str, int]] = []
        for sidx, section in enumerate(sections):
            for item in selected[sidx]:
                chosen.append((section.priority, sidx, section.items.index(item), item, sidx))
        if not chosen:
            break
        # 去掉优先级数字最大（最低优先）的条目；同级取原列表靠后的。
        chosen.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
        _, _, _, victim, vict_idx = chosen[-1]
        selected[vict_idx].remove(victim)
        omitted_total += 1
        text = render("完整范围见来源")
    if estimate_tokens(text) > budget_tokens:
        # 极端输入：连短 marker 都放不下时，保留前缀骨架 + marker（UTF-8 安全）。
        marker = marker_template.format(
            omitted=max(1, omitted_total), scope="完整范围见来源", range_label=range_label
        )
        head = _truncate_to_tokens(prefix_text, max(0, budget_tokens - estimate_tokens(marker)))
        return (head + ("\n" if head else "") + marker).strip()
    return text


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
    provider_context_tokens: int | None = None,
    budget_tokens: int | None = None,
) -> str:
    """把一段可见消息压成有界、可追溯的结构摘要（确定性，重复生成结果稳定）。

    输入必须已经过可见范围校验；这里不再判断归属。撤回消息只计数量、**不抄正文**，
    也不进入「下一步」——避免迟到摘要把旧指令复活。
    """
    ordered = sorted(messages, key=lambda item: item.seq)
    recalled = [m for m in ordered if m.recalled]
    sections = _sections(ordered)
    scope_text = (
        "private（该 agent 与 owner 的私聊）" if visibility == "private" else f"room（{line}）"
    )
    safe_status = status if status in DIGEST_STATUSES else "active"
    budget = (
        budget_tokens
        if isinstance(budget_tokens, int)
        and not isinstance(budget_tokens, bool)
        and budget_tokens > 0
        else digest_token_budget(provider_context_tokens)
    )

    # description 也从最高优先级事实选（安全规则/未决优先），不拿第一条闲聊当摘要门面。
    description = "本区间没有用户消息"
    ordered_sections = sorted(sections, key=lambda item: item.priority)
    for section in ordered_sections:
        if section.priority > 5:
            continue
        item = section.items[0] if section.items else ""
        if item:
            description = one_line(item.split("：", 1)[-1], 80) or description
            break

    prefix_lines = [
        "---",
        f"title: {DIGEST_TITLE_PREFIX} {generated_at.strftime('%Y-%m-%d')} {line or 'main'} {start_seq}-{end_seq}",
        f"description: {description}",
        "tags: [session, digest]",
        f"status: {safe_status}",
        f"updated: {generated_at.strftime('%Y-%m-%dT%H:%M:%S')}",
        "source: session_digest",
        f"visibility: {visibility}",
        f"line: {line or 'main'}",
        f"range: {start_seq}-{end_seq}",
        f"generator: {generator}",
        f"budget_policy: {DIGEST_BUDGET_POLICY}",
        f"budget_tokens: {budget}",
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
    suffix_lines: list[str] = []
    if recalled:
        suffix_lines.append(f"- 已撤回：{len(recalled)} 条（只作历史证据，不能当现行指令）")
    if not sections and not recalled:
        suffix_lines.append("- 本区间没有可摘要的用户/agent 可见消息。")
    suffix_lines.extend(["", "## 状态", f"- {safe_status}", ""])
    return _fit_sections(
        prefix_lines,
        sections,
        suffix_lines,
        budget_tokens=budget,
        range_label=f"seq {start_seq}–{end_seq}",
    )


def _parse_flat_sections(
    lines: Sequence[str],
) -> tuple[list[str], list[_Section], list[str]]:
    """把 `_fit_bytes` 收到的扁平 markdown 行解析成 prefix / sections / suffix。

    兼容旧调用方直接传行列表：`## 摘要` 之前与 `## 状态` 之后是骨架；中间按
    顶层 `- xxx：` 分节、缩进 `  - ` 作为条目。识别不出分节时全部当骨架处理
    （安全网仍会带标记并按 UTF-8 截断）。
    """
    lines = list(lines)
    try:
        summary_start = next(i for i, line in enumerate(lines) if line.strip() == "## 摘要")
    except StopIteration:
        return lines, [], []
    try:
        status_start = next(
            i for i in range(summary_start + 1, len(lines)) if lines[i].strip() == "## 状态"
        )
    except StopIteration:
        status_start = len(lines)
    prefix = lines[: summary_start + 1]
    body = lines[summary_start + 1 : status_start]
    suffix = lines[status_start:]
    sections: list[_Section] = []
    current_heading: str | None = None
    current_items: list[str] = []
    for raw in body:
        if raw.startswith("  - "):
            if current_heading is not None:
                current_items.append(raw[4:].strip())
            continue
        if raw.startswith("- "):
            if current_heading is not None:
                sections.append(
                    _Section(
                        current_heading,
                        _SECTION_HEADING_TOKENS.get(current_heading, 5),
                        tuple(current_items),
                    )
                )
            current_heading = raw.rstrip()
            current_items = []
            continue
        if raw.strip():
            # 非列表说明行（如空区间说明）留在当前 section 里作为一条。
            if current_heading is not None:
                current_items.append(raw.strip())
            else:
                prefix.append(raw)
    if current_heading is not None:
        heading = current_heading
        items = tuple(current_items)
        # `- 已撤回：N 条` 这类单行说明按骨架处理，避免被误当条目裁剪。
        if heading.startswith("- 已撤回："):
            suffix = [heading, *suffix]
        else:
            sections.append(_Section(heading, _SECTION_HEADING_TOKENS.get(heading, 5), items))
    return prefix, sections, suffix


def _fit_bytes(lines: list[str], max_bytes: int) -> str:
    """兼容入口：按 token 策略裁剪并保留截断标记，字节不超过 max_bytes。

    旧调用方传字节上限；这里换算成估算 token 预算后走同一事实优先级策略。
    若字节数仍超限（估算误差/极端骨架），再按 token 边界截断并保留标记。
    """
    max_bytes = max(1, int(max_bytes))
    token_budget = max(1, max_bytes // _UTF8_BYTES_PER_TOKEN)
    prefix, sections, suffix = _parse_flat_sections(lines)
    text = _fit_sections(
        prefix,
        sections,
        suffix,
        budget_tokens=token_budget,
        range_label="原区间",
    )
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    # 极端兜底：保标记 + 最长的合法 UTF-8 前缀。
    marker = "\n_（摘要超出字节安全线，已按事实优先级压缩/截断；完整原话用 session_search 回溯）_"
    marker_bytes = len(marker.encode("utf-8"))
    budget = max_bytes - marker_bytes
    if budget <= 0:
        return marker.strip().encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    body = text.encode("utf-8")[:budget].decode("utf-8", "ignore")
    return body + marker
