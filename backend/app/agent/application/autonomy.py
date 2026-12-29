"""agent 自主活动：分类、一句话摘要与「禁用入口」口径（管理端时间线）。

owner 反复强调「后端能力要在前端体现」：agent 现在会自己写记忆、排计划、联网检索、
复盘、给其它 agent 派活，但这些动作散在 `audit_log` 与事件表里，管理页只有
「运行账」和「审计」两张各自为政的表，看不出「它自主干了什么」。

**不新造上报通道**（本片的设计前提）：
- `audit_log` 本来就是「agent 每个改变状态的操作」的 append-only 记录
  （`backend/CLAUDE.md` §10），`actor_type="agent"` + `actor_id=<agent uuid>` 就是
  「这个 agent 自己做的」；
- 事件表本来就记节律唤醒（`schedule.trading_review` / `schedule.housekeeping`），
  `subject_type="agent"` + `subject_id=<agent uuid>` 就是「平台按节律叫它做的事」。

这一层只把两边的 action / type 映射成分类并给一句话摘要（**纯函数，不碰库**）；
查询留在 api 层，与 `admin_agent_routes` 其它跨域只读聚合同一个口径
（「后台是唯一的跨域只读组合点」）。

**为什么必须如实报缺口**（见 `GAPS`）：只有落过库的动作才看得见。skill 包、workdir 里的
`tools/` 写入都没有服务端记录——它们只存在 agent 本机，平台无从知道。与其在界面上
编出不存在的数据，不如把「哪里看不到」写进响应，让 owner 知道这条时间线的边界。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.shared.kernel.capabilities import (
    CAP_ALL,
    CAP_STRATEGY_CONFIG,
    CAP_STRATEGY_WRITE,
    CAPABILITIES,
)
from app.trading.domain.trade_rule import RULE_LABELS, RuleType


class AutonomyCategory(StrEnum):
    """自主活动的分类（前端筛选器的值集）。

    只收**有落库信号**的分类：没有信号的类别（skill 包 / 工具写入）不建空壳，
    它们的缺口写在 `GAPS` 里。
    """

    MEMORY = "memory"  # 记忆文件 / 笔记 / 产出
    PLAN = "plan"  # 交易计划 / 交易台 / 议程 / 自选 / 节律 / 自建事件
    RULE = "rule"  # 自设交易规则（硬约束）
    REVIEW = "review"  # 复盘（节律事件触发的收尾）
    WEB = "web"  # 联网检索（WebSearch / WebFetch）
    TASK = "task"  # 给别的 agent 派活 / 接活 / 交活
    CONFIG = "config"  # 向 owner 申请换角色


#: 分类的中文名（前端筛选器与标签的唯一口径）。
CATEGORY_LABELS: dict[str, str] = {
    AutonomyCategory.MEMORY.value: "记忆",
    AutonomyCategory.PLAN.value: "计划",
    AutonomyCategory.RULE.value: "规则",
    AutonomyCategory.REVIEW.value: "复盘",
    AutonomyCategory.WEB.value: "联网检索",
    AutonomyCategory.TASK.value: "协作",
    AutonomyCategory.CONFIG.value: "配置申请",
}

#: 分类的**禁用口径**：这一类活动「怎么关、关不掉的是什么」。
#:
#: 写在响应里而不是前端写死：能关的开关只有两个（`SWITCHES`），但七类活动各有各
#: 的关法——只给「已禁用/未禁用」不说「关不掉哪一半」，owner 会以为点了就全停。
CATEGORY_NOTES: dict[str, str] = {
    AutonomyCategory.MEMORY.value: (
        "关「自主写操作」后 agent 不能再写笔记 / 产出；"
        "记忆文件快照（memory.write）没有独立开关，只能整个 Agent 停用"
    ),
    AutonomyCategory.PLAN.value: (
        "关「自主写操作」后不能再写计划 / 交易台 / 议程 / 自选 / 节律，已有记录保留"
    ),
    AutonomyCategory.RULE.value: (
        "关「自主写操作」后不能再新增 / 删除交易规则；已落库的规则继续在下单前生效，"
        "要停得逐条删"
    ),
    AutonomyCategory.REVIEW.value: (
        "复盘由节律事件（schedule.trading_review）唤醒，管理端没有改订阅的写入口"
    ),
    AutonomyCategory.WEB.value: (
        "对应 agent.allow_web（默认开）：关掉后 WebSearch / WebFetch 立即不可用"
    ),
    AutonomyCategory.TASK.value: "关「自主写操作」后不能接 / 拒 / 完成派给它的活",
    AutonomyCategory.CONFIG.value: "换角色只是提案，批准权在 owner，没有可禁用项",
}


#: 审计动作 → 分类。**只收 agent 自主发起的写操作**：人下的指令（`chat.directive`）、
#: 对话回复（`chat.reply`）、交易（`place_order`）都不在这里——它们是「被指挥」和
#: 「执行交易」，不是自主活动。
AUDIT_ACTION_CATEGORY: dict[str, str] = {
    # 记忆：记忆文件快照 / 笔记 / 产出（都是「记下来」）
    "memory.write": AutonomyCategory.MEMORY.value,
    "note.write": AutonomyCategory.MEMORY.value,
    "output.write": AutonomyCategory.MEMORY.value,
    "output.delete": AutonomyCategory.MEMORY.value,
    # 计划：交易计划 / 交易台 / 议程 / 自选 / 节律 / 自建事件（都是「排下一步」）
    "plan.create": AutonomyCategory.PLAN.value,
    "plan.update": AutonomyCategory.PLAN.value,
    "desk.set": AutonomyCategory.PLAN.value,
    "agenda.add": AutonomyCategory.PLAN.value,
    "agenda.done": AutonomyCategory.PLAN.value,
    "agenda.close": AutonomyCategory.PLAN.value,
    "commitment.create": AutonomyCategory.PLAN.value,
    "commitment.cancel": AutonomyCategory.PLAN.value,
    "commitment.reschedule": AutonomyCategory.PLAN.value,
    "commitment.verify": AutonomyCategory.PLAN.value,
    "commitment.verbal_unregistered": AutonomyCategory.PLAN.value,
    "watch.add": AutonomyCategory.PLAN.value,
    "watch.remove": AutonomyCategory.PLAN.value,
    "wake.schedule": AutonomyCategory.PLAN.value,
    "event.create": AutonomyCategory.PLAN.value,
    # 规则：自设硬约束（下单前确定性检查，会真的拦单）
    "rule_add": AutonomyCategory.RULE.value,
    "rule_remove": AutonomyCategory.RULE.value,
    # 协作：给别的 agent 派活 / 接活 / 交活
    "task.assign": AutonomyCategory.TASK.value,
    "task.accept": AutonomyCategory.TASK.value,
    "task.decline": AutonomyCategory.TASK.value,
    "task.complete": AutonomyCategory.TASK.value,
    # 配置申请：换角色只是提案，批准权在 owner
    "agent.config.request": AutonomyCategory.CONFIG.value,
    # 联网检索：每次出网都记一条（`turns.web_egress_calls`）
    "agent.web.fetch": AutonomyCategory.WEB.value,
    "agent.web.search": AutonomyCategory.WEB.value,
}


#: 节律事件 → 分类。平台按节律叫醒 agent 做的事，本身就是「自主活动」的触发源：
#: 复盘是「回头看」，整理长期记忆是「把该记的记下来」。
SCHEDULE_EVENT_CATEGORY: dict[str, str] = {
    "schedule.trading_review": AutonomyCategory.REVIEW.value,
    "schedule.housekeeping": AutonomyCategory.MEMORY.value,
}


class SwitchKey(StrEnum):
    """禁用入口复用的**已有**开关（不新造权限模型）。

    - `WEB_ACCESS` → 配置中心 `agent.allow_web`（scope=agent id，默认开）；
    - `STRATEGY_WRITE` → 角色能力 `strategy.write`（per-agent 覆盖，收回后 agent
      不能写自己的记忆 / 计划 / 协作记录）。

    粒度就是配置项自己的粒度：`strategy.write` 是**一个**能力位，记忆 / 计划 / 协作
    三类写操作共用它。界面上必须说清「关一个等于关三类」，否则 owner 会以为能只关
    「写计划」——**按分类各给一个开关是假的**，配置项里没有这个粒度。
    """

    WEB_ACCESS = "web_access"
    STRATEGY_WRITE = "strategy_write"


@dataclass(frozen=True, slots=True)
class SwitchSpec:
    """一个禁用开关的对外形状。`categories` 是它管住的活动分类。"""

    key: str
    label: str
    scope: str  # agent（都能按 agent 单独关）
    description: str
    categories: tuple[str, ...]


#: 顺序即前端展示顺序（联网检索 → 自主写操作）。
SWITCHES: tuple[SwitchSpec, ...] = (
    SwitchSpec(
        key=SwitchKey.WEB_ACCESS.value,
        label="联网检索",
        scope="agent",
        description="agent.allow_web（默认开）：关掉后 WebSearch / WebFetch 立即不可用",
        categories=(AutonomyCategory.WEB.value,),
    ),
    SwitchSpec(
        key=SwitchKey.STRATEGY_WRITE.value,
        label="自主写操作",
        scope="agent",
        description=(
            "strategy.write：关掉后 agent 不能写记忆/笔记/产出/计划/交易台/议程/自选/"
            "节律/规则，也不能接派活。记忆、计划、规则、协作四类共用这一个能力位"
        ),
        categories=(
            AutonomyCategory.MEMORY.value,
            AutonomyCategory.PLAN.value,
            AutonomyCategory.RULE.value,
            AutonomyCategory.TASK.value,
        ),
    ),
)

#: 分类 → 管住它的开关 key；`None` 表示没有可禁用的配置项（只展示，不可关）。
CATEGORY_SWITCH: dict[str, str | None] = {
    AutonomyCategory.MEMORY.value: SwitchKey.STRATEGY_WRITE.value,
    AutonomyCategory.PLAN.value: SwitchKey.STRATEGY_WRITE.value,
    AutonomyCategory.RULE.value: SwitchKey.STRATEGY_WRITE.value,
    AutonomyCategory.REVIEW.value: None,
    AutonomyCategory.WEB.value: SwitchKey.WEB_ACCESS.value,
    AutonomyCategory.TASK.value: SwitchKey.STRATEGY_WRITE.value,
    AutonomyCategory.CONFIG.value: None,
}


def expand_capabilities(capabilities: Sequence[str]) -> set[str]:
    """把能力集展开成「实际生效的显式能力」。

    `*` 通吃除 `strategy.config` 外的全部能力（`has_capability` /
    `has_explicit_capability` 的口径），所以带 `*` 的集合必须展开后再比较——
    直接比字符串集合会把「`*` 与显式列表」当成两种不同的权限。
    """
    wanted: set[str] = set()
    if CAP_ALL in capabilities:
        wanted |= {cap for cap in CAPABILITIES if cap != CAP_STRATEGY_CONFIG}
    wanted |= {cap for cap in capabilities if cap in CAPABILITIES}
    return wanted


def plan_strategy_write(
    *,
    capabilities: Sequence[str],
    role_capabilities: Sequence[str],
    enabled: bool,
) -> list[str] | None:
    """算出开关 `strategy.write` 之后的 `capabilities_override`。

    返回 `None` = 回到跟随角色（与角色能力语义等价，不存多余覆盖）；否则是整份覆盖。

    为什么不做「只改一位」：`capabilities_override` 是**整份替换**
    （`effective_capabilities` 的口径），只改一位会让 owner 已配的其它覆盖丢失。
    """
    wanted = expand_capabilities(capabilities)
    if enabled:
        wanted.add(CAP_STRATEGY_WRITE)
    else:
        wanted.discard(CAP_STRATEGY_WRITE)
    if wanted == expand_capabilities(role_capabilities):
        return None
    return [cap for cap in CAPABILITIES if cap in wanted]


#: 这条时间线**覆盖不到**的自主活动。写在响应里而不是只写进文档：
#: owner 在界面上看不到某类活动时，要能分清「没有」和「没记」。
GAPS: tuple[str, ...] = (
    "skill 包由平台分发（identity.skill_package），agent 自己新建 skill 不落库",
    "workdir 里的 tools/ 与 skills/ 不在记忆文件同步白名单内，服务端没有写入记录",
    "本机工具（读写文件 / 执行命令）只有全局开关 agent.local_tools_allowed，没有逐次记录",
    "对话里的普通问答（chat.reply）不算自主活动，不进这条时间线",
)


def category_of_action(action: str) -> str | None:
    """审计动作 → 分类；不是自主活动返回 `None`。"""
    return AUDIT_ACTION_CATEGORY.get(action)


def category_of_event(event_type: str) -> str | None:
    """事件类型 → 分类；不是自主活动的节律事件返回 `None`。"""
    return SCHEDULE_EVENT_CATEGORY.get(event_type)


def normalize_category(value: str | None) -> str | None:
    """筛选值的归一化：空串 / `all` 当没传；非法值由调用方转 422。"""
    text = (value or "").strip().lower()
    if not text or text == "all":
        return None
    return text


def _text(value: object, limit: int = 120) -> str:
    """detail 里的任意值 → 单行短文本（None / 嵌套结构都不炸）。"""
    if value is None:
        return ""
    if isinstance(value, Mapping):
        value = "，".join(f"{key}={item}" for key, item in value.items())
    elif isinstance(value, (list, tuple, set)):
        value = "、".join(str(item) for item in value)
    text = " ".join(str(value).split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _fields(detail: Mapping[str, Any]) -> str:
    """`{"fields": [...]}` → 「thesis、watchlist」这种字段列表。"""
    return _text(detail.get("fields"), limit=80)


def _rule_label(rule_type: object) -> str:
    """规则类型 code → 中文名（未知 code 退回原值，不吞掉信息）。"""
    if not isinstance(rule_type, str) or not rule_type:
        return ""
    try:
        return RULE_LABELS[RuleType(rule_type)]
    except ValueError:
        return rule_type


def summarize_audit(action: str, detail: Mapping[str, Any] | None) -> str:
    """一条审计的一句话摘要（人话，不是 code 直译）。

    未知动作走兜底：带上 `detail` 里最有信息量的字段，宁可粗糙也不要空行——
    空行会让 owner 以为这条记录坏了。
    """
    data: Mapping[str, Any] = detail if isinstance(detail, Mapping) else {}
    if action == "memory.write":
        path = _text(data.get("path"), limit=80)
        version = data.get("version", data.get("current_version"))
        size = data.get("size")
        tail = ""
        if isinstance(version, int):
            tail = f"（v{version}"
            if isinstance(size, int):
                tail += f"，{size} 字节"
            tail += "）"
        return f"写入记忆文件 {path}{tail}" if path else "写入记忆文件"
    if action == "note.write":
        subject = _text(data.get("subject"), limit=80)
        return f"记笔记 · {subject}" if subject else "记笔记"
    if action == "output.write":
        slug = _text(data.get("slug"), limit=80) or _text(data.get("kind"), limit=40)
        return f"写入产出 {slug}" if slug else "写入产出"
    if action == "output.delete":
        slug = _text(data.get("slug"), limit=80)
        return f"删除产出 {slug}" if slug else "删除产出"
    if action == "plan.create":
        thesis = _text(data.get("thesis"), limit=100)
        return f"新建交易计划：{thesis}" if thesis else "新建交易计划"
    if action == "plan.update":
        fields = _fields(data)
        move = ""
        if data.get("to"):
            move = f"{data.get('from') or '?'} → {data.get('to')}"
        parts = [part for part in (move, fields) if part]
        return f"修改交易计划（{'；'.join(parts)}）" if parts else "修改交易计划"
    if action == "desk.set":
        fields = _fields(data)
        return f"更新交易台（{fields}）" if fields else "更新交易台"
    if action == "agenda.add":
        question = _text(data.get("question"), limit=100)
        return f"挂一条议程：{question}" if question else "挂一条议程"
    if action == "agenda.done":
        return "收尾议程"
    if action == "agenda.close":
        return "关闭议程"
    if action == "commitment.create":
        title = _text(data.get("title"), limit=100)
        return f"排一条承诺：{title}" if title else "排一条承诺"
    if action == "commitment.cancel":
        return "取消承诺"
    if action == "commitment.reschedule":
        return "改期承诺"
    if action == "commitment.verify":
        status = _text(data.get("status"), limit=40)
        return f"后台核验承诺：{status}" if status else "后台核验承诺"
    if action == "commitment.verbal_unregistered":
        sentence = _text(data.get("sentence"), limit=100)
        return f"口头承诺未登记：{sentence}" if sentence else "口头承诺未登记"
    if action == "watch.add":
        source = _text(data.get("source"), limit=40)
        return f"加入观察池（{source}）" if source else "加入观察池"
    if action == "watch.remove":
        return "移出观察池"
    if action == "wake.schedule":
        due = _text(data.get("due_at"), limit=40)
        return f"改唤醒节律：{due}" if due else "改唤醒节律"
    if action == "event.create":
        event_type = _text(data.get("event_type"), limit=60) or "自建事件"
        return f"投一条事件：{event_type}"
    if action in {"rule_add", "rule_remove"}:
        label = _rule_label(data.get("rule_type"))
        verb = "新增交易规则" if action == "rule_add" else "删除交易规则"
        detail_text = _text(data.get("params"), limit=60)
        if label and detail_text:
            return f"{verb}：{label}（{detail_text}）"
        return f"{verb}：{label}" if label else verb
    if action == "task.assign":
        title = _text(data.get("title"), limit=100)
        return f"派活：{title}" if title else "给别的 agent 派活"
    if action == "task.accept":
        return "接下派活"
    if action == "task.decline":
        reason = _text(data.get("reason"), limit=80)
        return f"拒接派活（{reason}）" if reason else "拒接派活"
    if action == "task.complete":
        return "交活"
    if action == "agent.config.request":
        kind = _text(data.get("kind"), limit=40) or "角色"
        requested = _text(data.get("requested"), limit=40)
        return f"申请换{kind}：{requested}" if requested else f"申请换{kind}"
    if action in {"agent.web.fetch", "agent.web.search"}:
        verb = "抓取网页" if action == "agent.web.fetch" else "联网搜索"
        target = _text(data.get("target"), limit=120)
        return f"{verb}：{target}" if target else verb
    fallback = _text(data.get("summary"), limit=100) or _text(data, limit=100)
    return fallback or action


def summarize_event(event_type: str, payload: Mapping[str, Any] | None) -> str:
    """一个节律事件的一句话摘要。"""
    data: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    reason = _text(data.get("reason"), limit=100)
    if event_type == "schedule.trading_review":
        return f"交易复盘：{reason}" if reason else "交易复盘"
    if event_type == "schedule.housekeeping":
        return f"整理长期记忆：{reason}" if reason else "整理长期记忆"
    return reason or event_type


__all__ = [
    "AUDIT_ACTION_CATEGORY",
    "CATEGORY_LABELS",
    "CATEGORY_NOTES",
    "CATEGORY_SWITCH",
    "GAPS",
    "SCHEDULE_EVENT_CATEGORY",
    "SWITCHES",
    "AutonomyCategory",
    "SwitchKey",
    "SwitchSpec",
    "category_of_action",
    "category_of_event",
    "expand_capabilities",
    "normalize_category",
    "plan_strategy_write",
    "summarize_audit",
    "summarize_event",
]
