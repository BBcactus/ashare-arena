"""通知模板：`render(kind, payload) -> (title, body)`。

模板是**后端的事**：怎么措辞、放哪些字段，都在这里定死，前端只负责排版。
`docs/notification.md` §6.2 是文案基准——改这里之前先改文档。

两条约定：

1. **未知 kind 不崩**：兜底成 `title=kind` + `body=json.dumps(payload)`，并在 payload 里
   打 `_unrendered: true`。新模板还没上、事件先到了的时候，至少人能看见原始载荷。
2. **缺字段写「暂无」不补 0**（`docs/notification.md` §七）。事件载荷本来就不全
   （比如 `contest.eliminated` 只有 `reason`，没有最终权益），模板不替上游编数字。

P2 合并窗口未实现：同一类 P2 通知目前一条事件一条站内信，只靠 `dedupe_key`
唯一索引挡住重复事件；按时间窗合并成「N 条类似消息」需要额外状态机，留给后续切片。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from app.notification.domain.models import NotificationKind

# 事件类型 → 通知模板。**白名单写死，不用前缀通配**：
# `risk.*` 会把行情资讯之类的 P2 事件也捞进来，收件箱会被淹。
NOTIFY_EVENT_TYPES: dict[str, str] = {
    "risk.stop_loss": NotificationKind.RISK_ALERT,
    "risk.take_profit": NotificationKind.RISK_ALERT,
    "risk.daily_loss_limit": NotificationKind.RISK_ALERT,
    "risk.anomaly_pause": NotificationKind.ANOMALY,
    "contest.eliminated": NotificationKind.BUST,
    "contest.finished": NotificationKind.CONTEST,
    # 执行端失联（item 204）：一轮失联一条（事件 dedupe_key 已按 episode 去重）
    "system.listener_lost": NotificationKind.LISTENER,
    # 唤醒预算耗尽（item 583）：每 agent 每日一条摘要，事件侧按日去重
    "agent.wake_budget_exhausted": NotificationKind.WAKE_BUDGET,
    # 承诺未核验（item 622）：后台核验发现过了执行窗仍未兑现/无法核实，通知 owner
    "agent.commitment_unfulfilled": NotificationKind.COMMITMENT,
}

# 风控事件的规则名（payload.rule 优先，异常暂停自带的规则名更具体）
_RISK_RULES: dict[str, str] = {
    "risk.stop_loss": "止损线",
    "risk.take_profit": "止盈线",
    "risk.daily_loss_limit": "日亏损熔断",
    "risk.anomaly_pause": "异常下单暂停",
}

# 模板兜底处置文案：事件 payload 没带 `hint` 时也要让 owner 知道下一步做什么。
# 日亏损熔断必须给自助解除入口（item 385），否则横幅只说「需人工解除」却没有去处。
_RISK_HINTS: dict[str, str] = {
    "risk.daily_loss_limit": (
        "该账户当日只能平仓；在「我的 · 账户」页可自助解除熔断"
        "（权益仍低于阈值时，开仓仍会被当日亏损 mandate 拦下）"
    ),
}

_MISSING = "暂无"


def _text(value: Any) -> str:
    """载荷里的数字可能是 str（`Decimal` 转出来的），统一压成紧凑文本。"""
    if value is None or value == "":
        return _MISSING
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


def _pct(value: Any) -> str:
    """`0.0321` / `"0.0321"` → `+3.21%`；非数字原样返回，绝不猜。"""
    try:
        pct = Decimal(str(value)) * 100
    except (ArithmeticError, TypeError, ValueError):
        return _text(value)
    sign = "+" if pct >= 0 else ""
    return f"{sign}{pct:.2f}%"


def _loss_pct(value: Any) -> str:
    """亏损比例一律带负号：`0.2` → `-20.00%`。

    不能复用 `_pct`：它给正数补 `+`，而 `loss_pct` 的语义是「亏了多少」，正数
    乘出来就是 `+100.00%`，读起来像赚了一倍（item 385 的文案误报）。
    """
    try:
        pct = Decimal(str(value)) * 100
    except (ArithmeticError, TypeError, ValueError):
        return _text(value)
    return f"-{abs(pct):.2f}%"


def _limit_pct(value: Any) -> str:
    """阈值是中性的线，不带符号：`0.2` → `20.00%`。"""
    try:
        pct = Decimal(str(value)) * 100
    except (ArithmeticError, TypeError, ValueError):
        return _text(value)
    return f"{pct:.2f}%"


def _account_label(payload: dict[str, Any]) -> str:
    """账户标签：名称 + id 前 8 位。熔断/风控按账户说清楚，别让 owner 以为是整只 agent。"""
    name = payload.get("account_name")
    account_id = payload.get("account_id")
    short = f"{str(account_id)[:8]}…" if account_id else ""
    if name and short:
        return f"{name}（{short}）"
    if name:
        return str(name)
    return f"账户 {short}" if short else ""


def _agent_name(payload: dict[str, Any]) -> str:
    name = payload.get("agent_name")
    if name:
        return str(name)
    agent_id = payload.get("agent_id")
    return f"agent#{agent_id}" if agent_id is not None else "agent"


def _event_code(payload: dict[str, Any]) -> str:
    """标题括号里的稳定代码 = 事件类型（`risk.stop_loss` / `contest.eliminated`）。

    不用载荷里的 `code`：`risk.stop_loss` 的 `code` 是**股票代码**，名字撞车但语义不同。
    """
    return str(payload.get("event_type") or "notification")


def _risk_alert(payload: dict[str, Any]) -> tuple[str, str]:
    event_type = str(payload.get("event_type") or "")
    rule = str(payload.get("rule") or _RISK_RULES.get(event_type, "风控规则"))
    account = _account_label(payload)
    # 主体是账户的事件（日亏损熔断）把账户写进标题：只印 agent 名会读成「整个 agent 被熔断」
    subject = f"{_agent_name(payload)} · {account}" if account else _agent_name(payload)
    title = f"[风控] {subject} 触发 {rule}（{_event_code(payload)}）"

    lines: list[str] = []
    if payload.get("loss_pct") is not None:
        lines.append(
            f"触发值：当日亏损 {_loss_pct(payload['loss_pct'])}，"
            f"阈值 {_limit_pct(payload.get('limit_pct'))}"
        )
    elif payload.get("count") is not None:
        lines.append(
            f"触发值：{_text(payload['count'])} / 阈值 {_text(payload.get('threshold'))}"
        )
    elif payload.get("return_pct") is not None:
        lines.append(
            f"触发值：{_text(payload.get('code'))} 收益率 {_pct(payload['return_pct'])}"
            f"（成本 {_text(payload.get('cost_price'))} → 现价 {_text(payload.get('price'))}）"
        )
    if payload.get("equity") is not None:
        lines.append(
            f"影响：账户权益 {_text(payload.get('equity'))}"
            f"（日初 {_text(payload.get('day_start_equity'))}）"
        )
    # 日亏损熔断是账户级的可自助处置：解除入口写进正文，不依赖 payload 是否带 hint
    default_hint = _RISK_HINTS.get(event_type, "按 mandate 处理；止损止盈是提醒，不会自动砍仓")
    lines.append(f"处置：{payload.get('hint') or default_hint}")
    return title, "\n".join(lines)


def _bust(payload: dict[str, Any]) -> tuple[str, str]:
    title = f"[爆仓] {_agent_name(payload)} 比赛账户出局"
    lines = [
        f"最终权益：{_text(payload.get('equity'))}",
        f"最大回撤：{_text(payload.get('max_drawdown'))}",
        f"出局原因：{_text(payload.get('reason'))}",
        f"赛制：{_text(payload.get('contest_name') or payload.get('contest_id'))}",
    ]
    return title, "\n".join(lines)


def _contest(payload: dict[str, Any]) -> tuple[str, str]:
    label = payload.get("contest_name") or (
        f"比赛 #{payload['contest_id']}" if payload.get("contest_id") is not None else "比赛"
    )
    # 结算事件报的是结果，不是榜单；文案跟着载荷走，不硬套「排行榜更新」
    settled = payload.get("rank_change") is None and payload.get("paid") is not None
    title = f"[赛况] {label} {'已结算' if settled else '排行榜更新'}"
    lines = [
        f"排名变化：{_text(payload.get('rank_change'))}",
        f"昨日收益：{_pct(payload['day_return_pct']) if payload.get('day_return_pct') is not None else _MISSING}",
        f"累计收益：{_pct(payload['return_pct']) if payload.get('return_pct') is not None else _MISSING}",
    ]
    if settled:
        lines.append(
            f"参赛 / 淘汰：{_text(payload.get('paid'))} / {_text(payload.get('eliminated'))}"
            f"，奖池 {_text(payload.get('prize_pool'))}"
        )
    return title, "\n".join(lines)


def _anomaly(payload: dict[str, Any]) -> tuple[str, str]:
    component = str(payload.get("component") or "风控")
    severity = payload.get("severity_label") or payload.get("event_severity")
    title = f"[异常] {component} {severity if severity is not None else _MISSING}"
    lines = [
        f"现象：{_text(payload.get('phenomenon') or payload.get('rule'))}",
        f"影响面：{_text(payload.get('impact') or payload.get('account_id'))}",
        f"已自动处置：{payload.get('auto_action') or '当日买入暂停，卖出与撤单照常'}",
        f"需人工：{payload.get('hint') or '确认后解除，否则次日自动失效'}",
    ]
    return title, "\n".join(lines)


def _listener(payload: dict[str, Any]) -> tuple[str, str]:
    """执行端失联（item 204）。

    文案的边界：平台**没有**远程拉起本机进程的能力，真正的自愈是本机 `run.cmd` 看门狗，
    所以这里写「已告警 / 去本机确认」，绝不写「已自动重启」——说错了 owner 会误以为
    已经恢复，接着等一天。
    """
    title = f"[执行端] {_agent_name(payload)} 的 listener 失联"
    silent = payload.get("silent_seconds")
    minutes = f"{int(silent) // 60} 分钟" if isinstance(silent, int) else _MISSING
    lines = [
        f"最后心跳：{_text(payload.get('last_seen_at'))}（静默 {minutes}）",
        "影响：这台机器上的 listener 没有进程在跑，该 agent 的节律唤醒与分析不会发生",
        "已做：巡检已记录事件并通知你；若该机器的 run.cmd 看门狗还在，它会按退避重启 listener",
        f"待办：{payload.get('hint') or '若 30 分钟内未恢复，登录该机器重装 listener'}",
    ]
    return title, "\n".join(lines)


def _system_alert(payload: dict[str, Any]) -> tuple[str, str]:
    """平台运营告警（P5.6 日终数据新鲜度汇总）。

    收件人是 owner/平台管理员，不是某个 agent 的主人——正文必须给「哪张表、哪条
    任务、下一步去哪看」，否则运营侧只知道「数据有问题」却无从下手。同一交易日
    只发一条（事件 dedupe_key 与通知 dedupe_key 同源）。
    """
    trade_date = _text(payload.get("trade_date"))
    if payload.get("scope") == "daily_health":
        title = f"[数据] {trade_date} 每日健康巡检未通过"
    else:
        title = f"[数据] {trade_date} 盘后新鲜度检查未通过"
    tables = [str(item) for item in payload.get("tables") or []]
    if tables:
        shown = "、".join(tables[:8]) + (" 等" if len(tables) > 8 else "")
    else:
        shown = _MISSING
    first = payload.get("first_alert")
    first_line = _MISSING
    if isinstance(first, dict):
        first_line = (
            f"{_text(first.get('kind'))} · {_text(first.get('table'))}："
            f"{_text(first.get('message'))}"
        )
    lines = [
        f"交易日：{trade_date}",
        (
            f"告警：共 {_text(payload.get('alert_count'))} 项"
            f"，其中失败（fail）{_text(payload.get('fail_count'))} 项"
        ),
        f"涉及表 / 任务：{shown}",
        f"首条失败：{first_line}",
        (
            "处置：到「管理后台 · 数据接口 / 后台任务」确认当日采集是否失败或为空；"
            "本提醒按交易日去重，每天最多一条"
        ),
    ]
    return title, "\n".join(lines)


def _wake_budget(payload: dict[str, Any]) -> tuple[str, str]:
    """唤醒预算耗尽摘要（item 583）：让 owner 知道 agent 今天被限流了，事件没丢。"""
    day = _text(payload.get("day"))
    limit = _text(payload.get("daily_wake_limit"))
    used = _text(payload.get("wakes_used"))
    skip_count = _text(payload.get("wake_skip_count"))
    title = f"[唤醒预算] {_agent_name(payload)} 今日唤醒次数已用尽"
    lines = [
        f"日期：{day}",
        f"今日已唤醒：{used} / 上限 {limit}",
        f"今日因 wake_budget 跳过：{skip_count} 条（摘要：{_text(payload.get('summary'))}）",
        "说明：事件已落库，agent 下次被唤醒时可读；在「我的 · 唤醒跳过」可用 wake_skip_list 查看逐条原因",
        "去重：同一 agent 每个交易日只通知一次；此信号不消耗唤醒预算",
    ]
    return title, "\n".join(lines)


def _commitment(payload: dict[str, Any]) -> tuple[str, str]:
    """承诺未核验（item 622）：后台核验发现过了执行窗仍未兑现/无法核实。

    文案说清哪条承诺、原定与截止时间、当前状态与原因；不把自述当核验成功，
    并注明后续证据补齐时以最新状态为准（不改历史）。
    """
    label = _text(payload.get("title"))
    status = payload.get("status_text") or payload.get("status") or _MISSING
    reasons = payload.get("reason_text") or payload.get("reasons") or []
    if isinstance(reasons, str):
        reasons = [reasons]
    reason_line = "、".join(str(item) for item in reasons if item) or _MISSING
    claims = [str(item) for item in payload.get("claims") or [] if item]
    lines = [
        f"承诺：{label}（{_text(payload.get('commitment_id'))}）",
        f"原定时间：{_text(payload.get('occurrence_at'))}，截止 {_text(payload.get('deadline'))}",
        f"当前状态：{status}（已核验：{_text(payload.get('verified'))}）",
        f"原因：{reason_line}",
        f"自称/声明：{'、'.join(claims) if claims else _MISSING}",
        (
            "说明：过了执行窗仍未拿到可核验证据，仅自称完成不算核验通过；"
            "后续证据补齐时以 commitment_list / 承诺页的最新状态为准（不改写历史）"
        ),
        "去重：同一承诺的同一期次与状态只通知一次；此信号不唤醒 agent、不消耗唤醒预算",
    ]
    title = f"[承诺核验] {_agent_name(payload)} 承诺未核验通过：{label}"
    return title, "\n".join(lines)


def _test(payload: dict[str, Any]) -> tuple[str, str]:
    """管理端手动的链路自检。

    正文第一句就写死「这是测试」：收件人可能是真用户，措辞不能长得像风控告警。
    时间由调用方转成北京时间后塞进 payload（domain/infrastructure 不各自取 now）。
    """
    title = "[测试] 通知链路自检"
    body = "\n".join(
        [
            "这是一条测试通知，用于验证站内信链路是否通畅。",
            f"发送人：{_text(payload.get('sent_by'))}",
            f"发送时间：{_text(payload.get('sent_at'))}",
            "",
            "收到这条说明：notification 表可写、用户侧 /my/notifications 可读。",
        ]
    )
    return title, body


_RENDERERS: dict[str, Callable[[dict[str, Any]], tuple[str, str]]] = {
    NotificationKind.RISK_ALERT.value: _risk_alert,
    NotificationKind.BUST.value: _bust,
    NotificationKind.CONTEST.value: _contest,
    NotificationKind.ANOMALY.value: _anomaly,
    NotificationKind.LISTENER.value: _listener,
    NotificationKind.SYSTEM_ALERT.value: _system_alert,
    NotificationKind.WAKE_BUDGET.value: _wake_budget,
    NotificationKind.COMMITMENT.value: _commitment,
    NotificationKind.TEST.value: _test,
}


def render(kind: str, payload: dict[str, Any]) -> tuple[str, str]:
    """渲染 `(title, body)`；未知 kind 兜底并把 `_unrendered` 写回 payload。"""
    renderer = _RENDERERS.get(kind)
    if renderer is None:
        payload["_unrendered"] = True
        return kind, json.dumps(payload, ensure_ascii=False, default=str)
    return renderer(payload)
