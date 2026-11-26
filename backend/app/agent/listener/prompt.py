"""四段 prompt 构造（`docs/agent-listener.md` §5）。

固定四段，顺序不变——agent 每次被唤醒看到的结构一致，才不会「每次重新理解自己」：

1. **你是谁**：身份 + mandate 边界
2. **现在什么情况**：唤醒来源、事件、时点、当次授权（full / held）
3. **你能用什么工具**：MCP 工具清单（**只列工具名，不写授权**——授权随 `access` 变，
   属于第 2 段；写在这里会污染 static 指纹，见 `_tools` 的 docstring）
4. **上次你留了什么**：desk（thesis / open questions）+ 最近笔记（有字符上限，超限折叠最老的笔记）

再加一段 **owner 的持久指令**（`notes.md`），由 owner 维护、run 不改。
"""
from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from app.shared.kernel.capabilities import CAP_ALL, can_trade

logger = logging.getLogger(__name__)

#: 角色类型 → prompt 里的自称（item 111 / S2）。trading 之外的都**不交易**。
KIND_LABELS: dict[str, str] = {
    "trading": "交易",
    "research": "研究",
    "risk": "风控",
    "review": "复盘",
}

#: 唤醒来源 → 人话（写进 prompt 第二段）
SOURCE_LABELS: dict[str, str] = {
    "human": "owner 直接对话",
    "scheduler": "平台定时节律",
    "system": "平台系统事件",
    "agent": "你自己排的事件",
    "market": "行情事件",
    "risk": "风控告警",
    "trading": "成交通知",
    "contest": "赛事事件",
    "rule": "平台规则触发（采集/巡检）",
    "api": "人工经 API 发布",
}

#: 四段之外的收尾指令（每次都要求，否则唤醒没有闭环）
def _recent(
    events: list[dict[str, Any]], limit: int = 10, *, folded: int = 0, label: str = ""
) -> str:
    """一次性事件洪峰（如一轮 28 只涨停）只唤醒一次，这里把这一批补齐。

    `folded > 0` 表示这轮为了压 100k 预算把更早的事件也折掉了：此时用预算标记替代
    「还有 N 条去查全量」的提示（两者说的是同一件事，不该同时出现）。
    """
    lines = ["## 最近事件（倒序，最新在前）", ""]
    for event in events[:limit]:
        subject = event.get("subject_id") or ""
        payload = event.get("payload") or {}
        detail = payload.get("name") or payload.get("sector_name") or ""
        stamp = str(event.get("as_of") or event.get("created_at") or "")[:19]
        lines.append(
            f"- [{stamp}] {event.get('type')} · {subject} {detail}".rstrip()
        )
    if folded:
        lines.append(PROMPT_FOLDED_EVENTS.format(label=label, count=folded))
    elif len(events) > limit:
        lines.append(f"- …… 还有 {len(events) - limit} 条，用 `event_list` 工具查全量")
    return "\n".join(lines)


CLOSING_RULES = """\
## 收尾（必须）

做完任何事（包括决定什么都不做）后，**必须**调一次 `wake_done`：
- `outcome=acted`：真的做了（写 note / 排 agenda / 建或改 plan / 下单）
- `outcome=noop`：看了一圈没有值得动的
- `outcome=blocked`：被权限或数据缺失挡住（说明卡在哪）

**增量原则（开口前先判断）**：
- 只有出现**新东西**才写消息：新发现 / 新动作 / 状态变化 / 被证伪的判断。
- **没有新东西就不发消息**：直接 `wake_done outcome=noop`，不要写「核对完毕，持仓 0 只，
  委托全部终结」这类复述——不发消息不影响记账，硬写只会稀释你的输出。
- 真要写就**只写增量**：「上次你留了什么」那段里已经写过的判断、持仓、盯的标的不要重抄，
  交代延续就一句「不变」；也不要把持仓/委托表格在消息里再排一遍。

连续空转会被平台降频，所以 `noop` 也要如实写，不要硬凑动作。
"""

#: 交接摘要的标题（`acp/session_reuse.py` 的 `build_handoff_summary` 首行）。
#: 单独导出是因为 daemon 把摘要作为一段 append 进 sections 时要用它当 title。
HANDOFF_TITLE = "## 交接摘要（上一会话已轮换，你是接手的新会话）"

#: 走 system 提示词通道的**静态段**（跨唤醒不变）：身份、工具清单、收尾契约。
#: 其余段（situation / memory / recent / owner_notes / handoff）是动态段，留在用户消息里。
STATIC_SECTION_KEYS: frozenset[str] = frozenset({"who", "tools", "closing"})

#: static 段长度上限：超了说明有人往「不变」的段里塞了动态内容，本轮退回 inline。
STATIC_PROMPT_MAX_CHARS = 20_000

#: system 通道开关（`docs/prompt-management.md`）：
#: - `auto`（默认）：客户端有能力就走 system 通道，没有就 inline；
#: - `off`：永远 inline（等价于改造前的行为）；
#: - `force`：没有能力也报错退出该轮（只给排查用）。
PROMPT_SYSTEM_ENV = "ARENA_PROMPT_SYSTEM"
PROMPT_SYSTEM_MODES: tuple[str, ...] = ("auto", "off", "force")

#: 本轮 static 段实际走的通道（同时是 `run_prompt.system_channel` 的取值）。
#: - `inline`：static 留在用户消息里（没有 system 通道，或本轮没注入）；
#: - `cli_flag`：本次进程用 `--append-system-prompt` 带上了；
#: - `acp_session_new`：`session/new` 时注入进 ACP 会话；
#: - `reused`：沿用会话里已有的 static，本轮**不注入任何东西**（前缀缓存友好）。
SYSTEM_CHANNEL_INLINE = "inline"
SYSTEM_CHANNEL_CLI_FLAG = "cli_flag"
SYSTEM_CHANNEL_ACP_NEW = "acp_session_new"
SYSTEM_CHANNEL_REUSED = "reused"


def static_fingerprint(static_text: str) -> str:
    """static 段的指纹（前 12 位 sha256），存进会话记录判断「system 提示词换过没有」。

    system 段一旦变了，旧会话里的前缀缓存整段作废，而且新旧提示词在同一会话里逐轮
    混着发会让 agent 看到两套契约——所以指纹变了就换一个新会话，重新注入一次。
    """
    return hashlib.sha256(static_text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class SystemPromptState:
    """静态段通道定下来的那一刻，传输层能提供的会话事实（item 243 S1b）。

    `SystemPromptSink` 的入参。通道要等 `session/new` / `session/load` 回来才知道，
    而「本轮实际用了哪个 CLI 会话」也在同一时刻才确定——两件事一起回传，审计才能把
    这一轮的 prompt 快照挂到具体的客户端会话上（`run_prompt.context_session_id`）。

    - `channel`：`SYSTEM_CHANNEL_*`，本轮 static 段走的通道；
    - `context_session_id`：本轮**实际使用**的客户端会话号（ACP = `session/new`
      返回或 `session/load` 成功的 id；CLI = 本轮 `--resume` 的会话号）。空串 =
      本轮既没新建也没续用会话，**上报时落 NULL，不要编一个**；
    - `load_failed`：`session/load` 失败、本轮已退回 `session/new` 全量注入
      （留给「回退率」用；CLI 传输恒为 False）。
    """

    channel: str
    context_session_id: str = ""
    load_failed: bool = False


class PromptSystemUnavailable(RuntimeError):
    """`ARENA_PROMPT_SYSTEM=force` 但当前客户端没有 system 提示词通道。"""


def prompt_system_mode() -> str:
    """读 `ARENA_PROMPT_SYSTEM`：非法值按 `auto` 处理（不让配置错误炸掉每一轮）。"""
    raw = os.environ.get(PROMPT_SYSTEM_ENV, "").strip().lower()
    if not raw:
        return "auto"
    if raw in PROMPT_SYSTEM_MODES:
        return raw
    logger.warning("%s 取值非法（%s），本轮按 auto 处理", PROMPT_SYSTEM_ENV, raw)
    return "auto"


def system_prompt_channel(
    *,
    mode: str,
    capable: bool,
    static_text: str,
    channel_when_capable: str,
) -> str:
    """决定本轮 static 段走哪条通道，返回 `SYSTEM_CHANNEL_*` 之一。

    - `off` / static 为空 / static 超长 → `inline`：static 仍留在用户消息里，
      客户端看到的内容与改造前逐字节一致；
    - 客户端有能力 → `channel_when_capable`；
    - `force` 且没能力 → 抛 `PromptSystemUnavailable`（本轮报错退出）。
    """
    if mode == "off" or not static_text:
        return SYSTEM_CHANNEL_INLINE
    if len(static_text) > STATIC_PROMPT_MAX_CHARS:
        logger.warning(
            "system 段超长（%d 字，上限 %d），本轮退回用户消息",
            len(static_text),
            STATIC_PROMPT_MAX_CHARS,
        )
        return SYSTEM_CHANNEL_INLINE
    if capable:
        return channel_when_capable
    if mode == "force":
        raise PromptSystemUnavailable(
            f"{PROMPT_SYSTEM_ENV}=force 但当前客户端没有 system 提示词通道"
            f"（静态段 {len(static_text)} 字无法上通道）"
        )
    return SYSTEM_CHANNEL_INLINE


@dataclass(frozen=True, slots=True)
class PromptSection:
    """prompt 的一段（`docs/prompt-management.md` §7）。

    `text` 是**已经渲染好的** markdown，段与段之间统一用两个换行拼接；`render()` 与
    改造前的 `build_prompt` 逐字节一致。`source` 是这段数据的来源（只做审计展示，
    不参与拼装）。
    """

    key: str
    title: str
    source: str
    text: str
    #: 这段内容是否被 listener 的预算裁剪动过（memory / recent / tools 可能被裁：
    #: 见 `_trim_prompt_sections`）；分段上报照它展示「这段被折叠过」。
    truncated: bool = False


#: 段来源枚举（后台按来源解释「这段为什么长这样」）
SECTION_SOURCES: dict[str, str] = {
    "agent.me": "agent 身份与 mandate",
    "wake.claim": "本轮唤醒事实（来源/事件/时权）",
    "static.prompt": "listener 内置静态文案",
    "desk+note": "agent 自己维护的桌面与最近笔记",
    "event.recent": "本轮之前最近 10 条事件",
    "owner.notes": "owner 维护的持久指令",
    "session.handoff": "上一会话的交接摘要（轮换轮才有）",
}


def render(sections: list[PromptSection]) -> str:
    """把 sections 拼成最终 prompt：段间空行 + 末尾换行。

    与改造前 `build_prompt` 的 `"\\n\\n".join(parts) + "\\n"` 完全一致；收尾段本身
    以换行结尾，所以结果末尾是两个换行——不要「顺手」rstrip，字节变了 agent 看到
    的内容就变了。
    """
    return "\n\n".join(section.text for section in sections) + "\n"


def section_spans(
    sections: list[PromptSection], content: str
) -> list[dict[str, Any]]:
    """按出现顺序算出每段在 content 里的 `[start, end)`，供上报侧存区间。

    用 `find(text, cursor)` 而不是「上一段 end + 2」：轮换轮的 handoff 段与上一段之间
    是 4 个换行（`build_prompt` 自身末尾的 2 个 + daemon 又补的 2 个），按固定间隔
    推算会错位。找不到的段直接跳过（宁可少一段，也不能上报错位区间）。
    """
    spans: list[dict[str, Any]] = []
    cursor = 0
    for section in sections:
        start = content.find(section.text, cursor)
        if start < 0:
            continue
        end = start + len(section.text)
        spans.append(
            {
                "key": section.key,
                "title": section.title,
                "source": section.source,
                "start": start,
                "end": end,
                "truncated": section.truncated,
            }
        )
        cursor = end
    return spans


@dataclass(frozen=True, slots=True)
class WakeContext:
    """一次唤醒的输入事实（全部来自服务端，Listener 不加工业务）。"""

    agent_id: int
    agent_name: str
    session_id: str
    origin: str = ""
    access: str = "held"
    event_type: str = ""
    event_payload: dict[str, Any] = field(default_factory=dict)
    mandate: dict[str, Any] = field(default_factory=dict)
    #: 平台唤醒会话每日自主下单上限（`agent.max_held_orders_per_day`；None=不知道，不写进 prompt）
    max_held_orders_per_day: int | None = None
    now_text: str = ""
    #: 角色闸门（item 111 / S2）：来自 `/api/v1/agent/me` 的 role_kind/trading_enabled/
    #: capabilities/output_contract。默认值 = 老服务端没回这些字段时的「交易角色」语义。
    role_kind: str = "trading"
    trading_enabled: bool = True
    capabilities: tuple[str, ...] = (CAP_ALL,)
    output_contract: dict[str, Any] = field(default_factory=dict)
    #: 本机本地工具总闸（item 242）：服务端 `/agent/me` 的 `local_tools_allowed`。
    #: 默认 True = 放行；老服务端不回这个键也按放行（升级 listener 不会把能力关掉）。
    local_tools_allowed: bool = True


def is_trader(ctx: WakeContext) -> bool:
    """这个角色这次能不能开仓（prompt 分支的唯一判据）。"""
    return ctx.trading_enabled and can_trade(ctx.capabilities, ctx.trading_enabled)


def _kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind or "交易")


def _source_label(origin: str) -> str:
    kind = (origin or "").split(":", 1)[0].lower()
    return SOURCE_LABELS.get(kind, "未知来源")


def _who(ctx: WakeContext) -> str:
    if not is_trader(ctx):
        return _who_non_trader(ctx)
    lines = [f"你是 **{ctx.agent_name}**（agent #{ctx.agent_id}），A股模拟盘竞技场里的交易 agent。"]
    if ctx.mandate:
        m = ctx.mandate
        lines.append(
            "你的委托边界（mandate，越权会被风控直接拒单）："
            f"单票上限 {m.get('max_position_pct', '?')}、"
            f"总仓位上限 {m.get('max_gross_pct', '?')}、"
            f"日亏上限 {m.get('max_daily_loss_pct', '?')}、"
            f"每日最多 {m.get('max_trades_per_day', '?')} 笔。"
        )
    return "## 一、你是谁\n\n" + "\n".join(lines)


def _who_non_trader(ctx: WakeContext) -> str:
    """非交易角色（research / risk / review）的自述：不自称交易 agent，也不报交易额度。"""
    lines = [
        (
            f"你是 **{ctx.agent_name}**（agent #{ctx.agent_id}），A股模拟盘竞技场里的"
            f"**{_kind_label(ctx.role_kind)} agent**——你的角色不参与交易。"
        )
    ]
    if ctx.role_kind == "research":
        lines.append(
            "你的产出是**可被别人执行的结论**（标的 / 逻辑 / 催化 / 证伪条件 / 证据），不是仓位。"
        )
    elif ctx.role_kind == "risk":
        lines.append(
            "你的产出是**风险判断与建议动作**（提醒 / 减仓 / 清仓 + 触发条件），执行与否由 owner 或交易角色定。"
        )
    elif ctx.role_kind == "review":
        lines.append("你的产出是**复盘笔记**（今日操作 / 得失 / 明日可执行计划），不美化亏损单。")
    contract = ctx.output_contract or {}
    if contract:
        deliverable = contract.get("deliverable") or "报告"
        sections = contract.get("sections") or []
        lines.append(
            f"交付契约：`{deliverable}`"
            + (f"，分区 {' / '.join(str(s) for s in sections)}" if sections else "")
            + ("；结论必须带证据（requires_evidence）" if contract.get("requires_evidence") else "")
            + "。"
        )
    lines.append(
        "**你没有下单权限**：`order_place` / `order_cancel` 不在你的工具清单里，"
        "平台在用例层也会拒 `role.trading_disabled`——不要尝试绕过，也不要把「建议买入」写成已执行。"
    )
    return "## 一、你是谁\n\n" + "\n".join(lines)


def _directive_lines(ctx: WakeContext) -> list[str]:
    """把「这一轮要处理的指令」写成 prompt 片段。

    离线队列合并时 payload 里有 `directives`（>1 条）：按发送时间逐条列出，并明确要求
    一起回答。否则沿用旧格式（整段 payload 打出来），保持对存量唤醒的字节级兼容。
    """
    directives = (ctx.event_payload or {}).get("directives")
    if isinstance(directives, list) and len(directives) > 1:
        lines = [
            (
                f"- owner 离线期间累计了 {len(directives)} 条指令，已合并成这一轮处理"
                "（按发送时间从早到晚）："
            )
        ]
        for index, item in enumerate(directives, start=1):
            if not isinstance(item, dict):
                continue
            lines.append(
                f"  {index}. [{item.get('sent_at') or '时间未知'}] {item.get('content') or ''}"
            )
        lines.append(
            "  这些消息要**一起回答**：先归并相关的问题，再给一份完整回复，不要逐条重复客套。"
        )
        return lines
    if ctx.event_payload:
        return [f"- 事件内容：`{ctx.event_payload}`"]
    return []


#: held 授权的「自动执行」限制（item 243 S1a 从 `_tools` 挪出来的那句）。
#: 全量 prompt 走 `_situation`、续用 prompt 走 `build_resume_sections`——两条路都得带上，
#: 否则续用轮里 agent 会照旧去撞 `risk.autoexec_disabled`（Codex review on #67）。
HELD_AUTOEXEC_LIMIT = (
    "**本次 held 额外限制**：`order_place` 只在 owner 开了「自动执行」时才放行；"
    "没开会被拒 `risk.autoexec_disabled`，这种情况只能提醒 owner，不要重试。"
)


def _situation(ctx: WakeContext) -> str:
    lines = [
        f"- 唤醒来源：**{ctx.origin or 'unknown'}**（{_source_label(ctx.origin)}）",
        f"- 触发事件：`{ctx.event_type or '未指定'}`",
        f"- 会话号：`{ctx.session_id}`",
        f"- 现在：{ctx.now_text or '（见 MCP 工具返回的 as_of，不要凭记忆猜时间）'}",
    ]
    lines.extend(_directive_lines(ctx))
    lines.append("")
    if not is_trader(ctx):
        lines.append(
            "**当次授权：只读**\n"
            f"这次是{_source_label(ctx.origin)}唤醒。你的角色不交易：看数据、写结论、排下一次唤醒；"
            "下单请求一律会被拒（`role.trading_disabled`）。"
        )
    elif ctx.access == "held":
        quota = ctx.max_held_orders_per_day
        quota_text = "每日自主下单上限以服务端返回为准" if quota is None else f"今天最多自主下 {quota} 笔"
        lines.append(
            "**当次授权：held（连续竞价内限量自主）**\n"
            "这次是平台自动触发的唤醒。**连续竞价（09:30–11:30 / 13:00–14:57）里你可以"
            f"自主下单**，{quota_text}，并且照样受 mandate 三档约束；超限返回 "
            "`risk.held_order_quota_exceeded`（消息里有已用/上限），别重试。\n"
            "集合竞价（09:15–09:25 / 14:57–15:00）与非交易时段不要下单——价格未定或盘已收，"
            "`order_place` 会被风控拒。持仓有风险时先写 note / 改 plan / 排 agenda，"
            "必要时调 `order_cancel` 撤掉未成交的旧单（撤单任何时候都不受限）。\n"
            + HELD_AUTOEXEC_LIMIT
        )
    else:
        lines.append(
            "**当次授权：full（按 mandate 全权）**\n"
            "owner 已明确让你自主行动；仍受风控前置检查（涨跌停价 / 价格笼子 / 仓位 / 日亏 / 流动性 / 禁买池 / 重复单）。"
        )
    return "## 二、现在什么情况\n\n" + "\n".join(lines)


def _non_trader_tools() -> str:
    """非交易角色的工具段：只列读/记/排，并明说没有 order_*。"""
    return """## 三、你能用什么工具

全部经 MCP 提供，返回统一 `{fact, gap, evidence, as_of}`——**数字以 fact 为准，gap 表示拿不到，
gap 不是 0**，不要自己估算补齐。

- 读：`quote_get` `kline_get` `limit_up_pool_get` `dragon_tiger_get` `sector_flow_get`
  `news_get` `emotion_get` `seal_snapshot_get` `account_query` `position_query` `order_query`
  `trade_query` `ledger_get` `desk_get` `candidate_list`
- 记：`note_add`（claim + evidence 必填，confidence 0~1）、`desk_set`、`plan_create` `plan_update`
- 排：`wake_schedule`（到点再唤醒自己）、`agenda_add`、`event_create`（每天最多 3 条）
- 动作：`watch_create` `watch_cancel`
- **没有** `order_place` / `order_cancel`：你的角色不交易（工具清单里也不会出现）
"""


def _tools(ctx: WakeContext) -> str:
    """交易角色的工具段。

    **这一段属于 static（走 system 通道），内容必须与 `ctx.access` 无关**：`access`
    随唤醒来源在 full / held 之间翻，任何一处跟着它变都会让 `static_fingerprint`
    每轮抖动，续用判定「system 段变更」→ 每两轮丢一次会话、重发全量（item 243 S1a）。
    与授权相关的话写在 `_situation`（dynamic）里。
    """
    if not is_trader(ctx):
        return _non_trader_tools()
    body = """\
## 三、你能用什么工具

全部经 MCP 提供，返回统一 `{fact, gap, evidence, as_of}`——**数字以 fact 为准，gap 表示拿不到，
gap 不是 0**，不要自己估算补齐。

- 读：`quote_get` `kline_get` `overseas_get` `limit_up_pool_get` `dragon_tiger_get`
  `sector_flow_get` `news_get` `account_query` `position_query` `order_query` `trade_query` `desk_get`
- 记：`note_add`（claim + evidence 必填，confidence 0~1）、`desk_set`、`plan_create` `plan_update`
- 排：`wake_schedule`（到点再唤醒自己）、`agenda_add`、`event_create`（每天最多 3 条）
- 动作：`order_place` `order_cancel` `watch_create` `watch_cancel`
"""
    return body


#: 整份 prompt 的字符预算（item 219）。100k 是**上限不是目标**：正常一轮约 5k，
#: 只有 memory 笔记/事件堆到异常多时才裁，避免一次唤醒把上下文撑爆。
DEFAULT_PROMPT_MAX_CHARS = 100_000
#: 覆盖整份 prompt 预算的环境变量；`0` = 不裁（全量，排障用）。
PROMPT_MAX_CHARS_ENV = "ARENA_PROMPT_MAX_CHARS"

#: 预算标记（折在正文里，让 agent 知道「旧内容不是不存在，是被折叠了」）
PROMPT_FOLDED_NOTES = "……（已按 {label} 预算折叠更早的笔记 {count} 条）"
PROMPT_FOLDED_EVENTS = "- ……（已按 {label} 预算折叠更早的事件 {count} 条）"
PROMPT_FOLDED_TOOLS = "……（已按 {label} 预算折叠工具段的说明）"


def prompt_max_chars() -> int:
    """整份 prompt 的字符预算：环境变量优先，没配/非法值回落默认，`0` 表示不裁。"""
    raw = os.environ.get(PROMPT_MAX_CHARS_ENV, "").strip()
    if not raw:
        return DEFAULT_PROMPT_MAX_CHARS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_PROMPT_MAX_CHARS


def _budget_label(budget: int) -> str:
    """`100000` → `100k`（写进正文的标记里，读起来比六位数字清楚）。"""
    return f"{budget // 1000}k" if budget and budget % 1000 == 0 else str(budget)


def _last_time(
    desk: dict[str, Any] | None,
    notes: list[dict[str, Any]] | None,
    *,
    keep_notes: int | None = None,
    folded: int = 0,
    label: str = "",
) -> str:
    """拼「## 四、上次你留了什么」。

    `keep_notes` / `folded` / `label` 只在压预算时用：保留最新 N 条笔记，被折掉的条数
    写成 `……（已按 100k 预算折叠更早的笔记 N 条）`。不传时逐字节等于改动前的全量输出。
    """
    head = "## 四、上次你留了什么\n\n"
    lines: list[str] = []
    if desk:
        if desk.get("thesis"):
            lines.append(f"- 你的主线判断：{desk['thesis']}")
        questions = desk.get("open_questions") or []
        if questions:
            lines.append("- 还挂着的疑问：" + "；".join(str(q) for q in questions[:5]))
        watch = desk.get("watchlist") or []
        if watch:
            lines.append("- 你在盯的标的：" + "、".join(str(c) for c in watch[:10]))
    note_list = list(notes or [])[:3]
    keep = len(note_list) if keep_notes is None else max(0, min(keep_notes, len(note_list)))
    for note in note_list[:keep]:
        lines.append(
            f"- 笔记「{note.get('subject', '')}」：{note.get('claim', '')}"
            f"（置信度 {note.get('confidence', '?')}）"
        )
    if folded:
        lines.append(PROMPT_FOLDED_NOTES.format(label=label, count=folded))
    if not lines:
        lines.append("- 你还没有留下任何东西（desk 是空的、没有笔记）——先弄清楚再动手。")
    return head + "\n".join(lines)


def build_resume_sections(
    ctx: WakeContext, *, owner_notes: str = ""
) -> list[PromptSection]:
    """续用会话时的增量 prompt 分段（`docs/agent-chat-latency.md` 优化项 C）。

    `--resume` 已经把上一轮的身份、desk、笔记、owner 指令全部带回来了，
    这里只补「这一轮新发生了什么 + 当次授权」，避免每次重灌 3.6KB 上下文。
    """
    delta_lines = [
        f"- 唤醒来源：**{ctx.origin or 'unknown'}**（{_source_label(ctx.origin)}）",
        f"- 触发事件：`{ctx.event_type or '未指定'}`",
        f"- 会话号：`{ctx.session_id}`",
        f"- 现在：{ctx.now_text or '以 MCP 工具返回的 as_of 为准'}",
    ]
    delta_lines.extend(_directive_lines(ctx))
    if ctx.access == "held":
        quota = ctx.max_held_orders_per_day
        quota_text = "额度以服务端为准" if quota is None else f"今日最多自主下 {quota} 笔"
        delta_lines.append(
            "- **当次授权：held**（连续竞价 09:30–11:30 / 13:00–14:57 内可自主下单，"
            f"{quota_text}，受 mandate 约束；集合竞价与非交易时段会被拒；撤单不受限）"
        )
        # 续用轮也要带上授权限制：上一轮的静态段里没有它（S1a 已把它从 tools 挪走）。
        if is_trader(ctx):
            delta_lines.append(f"- {HELD_AUTOEXEC_LIMIT}")
    else:
        delta_lines.append("- **当次授权：full**（按 mandate 全权，仍受风控前置检查）")
    if not is_trader(ctx):
        delta_lines.append(
            f"- **角色：{_kind_label(ctx.role_kind)}（不交易）**——`order_*` 不在工具清单里，"
            "下单会被拒 `role.trading_disabled`；这轮只读数据、写结论。"
        )
    sections = [
        PromptSection(
            key="delta",
            title="## 新的一轮唤醒（接着上次的会话继续，不要重复自我介绍）",
            source="wake.claim",
            text=(
                "## 新的一轮唤醒（接着上次的会话继续，不要重复自我介绍）\n\n"
                + "\n".join(delta_lines)
            ),
        )
    ]
    if owner_notes.strip():
        sections.append(
            PromptSection(
                key="owner_notes",
                title="## owner 的持久指令（只读，不许改）",
                source="owner.notes",
                text="## owner 的持久指令（只读，不许改）\n" + owner_notes.strip(),
            )
        )
    sections.append(
        PromptSection(
            key="closing",
            title="## 收尾（必须）",
            source="static.prompt",
            text=CLOSING_RULES,
        )
    )
    return sections


def build_resume_prompt(ctx: WakeContext, *, owner_notes: str = "") -> str:
    """续用会话时的增量 prompt 字符串（薄壳，内容由 `build_resume_sections` 决定）。"""
    return render(build_resume_sections(ctx, owner_notes=owner_notes))


def _trim_prompt_sections(
    sections: list[PromptSection],
    *,
    desk: dict[str, Any] | None,
    notes: list[dict[str, Any]] | None,
    recent: list[dict[str, Any]] | None,
) -> list[PromptSection]:
    """整份 prompt 超预算时才裁（item 219 的 100k 上限）。

    顺序：**memory**（先丢最旧的笔记，保留「还挂着的疑问」与「主线判断」）→ **recent**
    （从最旧的往前丢）→ **tools**（先丢「返回统一 {fact,gap,…}」说明段，再截尾部）。
    `who` / `situation` / `closing` 永不裁：会话号、当次授权、收尾契约是运行必需。

    未超预算时原样返回（逐字节不变，`truncated` 全 False）；裁过的段才置 `truncated=True`，
    并在正文里留预算标记。
    """
    budget = prompt_max_chars()
    if budget <= 0 or len(render(sections)) <= budget:
        return sections

    label = _budget_label(budget)
    trimmed = list(sections)

    def replace(key: str, text: str) -> None:
        for index, section in enumerate(trimmed):
            if section.key == key:
                trimmed[index] = PromptSection(
                    section.key, section.title, section.source, text, truncated=True
                )
                return

    # 1) memory：先丢最旧的笔记（新→旧保留），疑问与主线判断不动。
    note_list = list(notes or [])[:3]
    kept = len(note_list)
    while len(render(trimmed)) > budget and kept > 0:
        kept -= 1
        replace(
            "memory",
            _last_time(
                desk, note_list, keep_notes=kept, folded=len(note_list) - kept, label=label
            ),
        )

    # 2) recent：从最旧的往前丢（可见条数从 10 往下收）。
    events = list(recent or [])
    visible = min(10, len(events))
    limit = visible
    while len(render(trimmed)) > budget and limit > 0:
        limit -= 1
        replace(
            "recent", _recent(events, limit, folded=visible - limit, label=label)
        )

    # 3) tools：先丢说明段（次要说明），再退化成截尾部。
    if len(render(trimmed)) > budget:
        tools_text = next((s.text for s in trimmed if s.key == "tools"), "")
        blocks = tools_text.split("\n\n")
        if len(blocks) > 2:
            replace(
                "tools",
                "\n\n".join(blocks[:1] + blocks[2:]) + "\n" + PROMPT_FOLDED_TOOLS + "\n",
            )
    if len(render(trimmed)) > budget:
        tools_text = next((s.text for s in trimmed if s.key == "tools"), "")
        # 去掉 tools 后重算长度，再补回 tools 前后的两个 `\n\n`（3 个字符：两个换行 + 分隔）
        others = len(render([s for s in trimmed if s.key != "tools"]))
        replace("tools", tools_text[: max(0, budget - others - 3)])
    return trimmed


def build_prompt_sections(
    ctx: WakeContext,
    *,
    desk: dict[str, Any] | None = None,
    notes: list[dict[str, Any]] | None = None,
    owner_notes: str = "",
    recent: list[dict[str, Any]] | None = None,
) -> list[PromptSection]:
    """拼出一次唤醒的完整 prompt 分段（四段 + 最近事件 + owner 持久指令 + 收尾规则）。"""
    sections = [
        PromptSection("who", "## 一、你是谁", "agent.me", _who(ctx)),
        PromptSection("situation", "## 二、现在什么情况", "wake.claim", _situation(ctx)),
        PromptSection("tools", "## 三、你能用什么工具", "static.prompt", _tools(ctx)),
        PromptSection("memory", "## 四、上次你留了什么", "desk+note", _last_time(desk, notes)),
    ]
    if recent:
        sections.append(
            PromptSection(
                "recent", "## 最近事件（倒序，最新在前）", "event.recent", _recent(recent)
            )
        )
    if owner_notes.strip():
        sections.append(
            PromptSection(
                "owner_notes",
                "## 五、owner 的持久指令（只读，不许改）",
                "owner.notes",
                "## 五、owner 的持久指令（只读，不许改）\n\n" + owner_notes.strip(),
            )
        )
    sections.append(
        PromptSection("closing", "## 收尾（必须）", "static.prompt", CLOSING_RULES)
    )
    return _trim_prompt_sections(sections, desk=desk, notes=notes, recent=recent)


def build_prompt(
    ctx: WakeContext,
    *,
    desk: dict[str, Any] | None = None,
    notes: list[dict[str, Any]] | None = None,
    owner_notes: str = "",
    recent: list[dict[str, Any]] | None = None,
) -> str:
    """拼出一次唤醒的完整 prompt 字符串（薄壳，内容由 `build_prompt_sections` 决定）。"""
    return render(
        build_prompt_sections(
            ctx, desk=desk, notes=notes, owner_notes=owner_notes, recent=recent
        )
    )


@dataclass(frozen=True, slots=True)
class PromptSplit:
    """一轮 prompt 的两层视图（item 227）。

    - `static`：跨唤醒不变的段（`STATIC_SECTION_KEYS`），有 system 通道的客户端走通道；
    - `dynamic`：本轮才变的段，留在用户消息里；
    - `full`：改造前的完整 prompt（段顺序、字节都不变）——**inline 时用的就是它**。

    注意：`static + "\\n\\n" + dynamic` **不等于** `full`。改造前的段顺序是
    who / situation / tools / memory / …，static 与 dynamic 是交错的；任何重新拼接
    都会改动 agent 看到的字节。所以只有 `full` 能当正文，`static` / `dynamic` 只用于
    「静态段上 system 通道、动态段留用户消息」这一种分发。
    """

    full: str
    static: str
    dynamic: str
    sections: tuple[PromptSection, ...]

    @property
    def static_chars(self) -> int:
        return len(self.static)


def _partition(sections: list[PromptSection]) -> tuple[str, str]:
    """按 `STATIC_SECTION_KEYS` 把段分成 (static 文本, dynamic 文本)。"""
    static_sections = [s for s in sections if s.key in STATIC_SECTION_KEYS]
    dynamic_sections = [s for s in sections if s.key not in STATIC_SECTION_KEYS]
    return (
        render(static_sections) if static_sections else "",
        render(dynamic_sections) if dynamic_sections else "",
    )


def split_sections(sections: list[PromptSection]) -> PromptSplit:
    """把已构造好的 sections 分成两层（`full` 仍是原顺序渲染）。"""
    static, dynamic = _partition(sections)
    return PromptSplit(
        full=render(sections),
        static=static,
        dynamic=dynamic,
        sections=tuple(sections),
    )


def split_prompt(
    ctx: WakeContext,
    *,
    desk: dict[str, Any] | None = None,
    notes: list[dict[str, Any]] | None = None,
    owner_notes: str = "",
    recent: list[dict[str, Any]] | None = None,
    handoff: str = "",
) -> PromptSplit:
    """拼出一次唤醒的两层 prompt（item 227）。

    `full` 与改造前的 `build_prompt()` 逐字节一致（含轮换轮 handoff 的手工拼接形状）：
    `build_prompt` 末尾已带两个换行，handoff 段再补两个换行，不加末尾换行。
    """
    sections = list(
        build_prompt_sections(
            ctx, desk=desk, notes=notes, owner_notes=owner_notes, recent=recent
        )
    )
    full = render(sections)
    if handoff:
        full = f"{full}\n\n{handoff}"
        sections.append(
            PromptSection("handoff", HANDOFF_TITLE, "session.handoff", handoff)
        )
    static, dynamic = _partition(sections)
    return PromptSplit(
        full=full,
        static=static,
        dynamic=dynamic,
        sections=tuple(sections),
    )
