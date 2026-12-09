"""事件读侧渲染器：一条事件 → 人能读懂的一行标题 + 一句摘要。

**为什么在 domain 而不是各个消费方**：同一个事件在活动流、历史时间线、日历、行动产出
里各叫各的名字（256 条涨停全叫「涨停」、149 轮唤醒全叫「执行 · acted」），根因不是缺字段，
而是「类型 → 文案」这段逻辑被复制了四份。这里做**唯一一份**：`EVENT_LABELS` 给类型级
中文名与说明（兜底），`render_event` 按 payload 里的关键字段拼出具体标题。

三条纪律：
1. **纯函数**：无 IO、无 `now()`、不看当前时间——同样的 (type, payload) 永远同一结果，
   历史回放与单测都依赖这一点；
2. **不抛异常**：payload 缺字段就少写一段，未注册类型退回 `EVENT_LABELS` 或原始 type；
3. **术语以 `docs/glossary.md` 为准**：涨停 / 炸板 / 连板 / 首板 / 议程 / 唤醒，不造新词。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from app.shared.events.domain.catalog import EVENT_LABELS

#: 日历 / 活动流一行放得下的硬上限（超出截断加省略号，不换行）
TITLE_MAX = 40
SUMMARY_MAX = 80

_ELLIPSIS = "…"

_SIDE_LABELS: dict[str, str] = {"buy": "买入", "sell": "卖出"}
_AGENDA_KIND_LABELS: dict[str, str] = {
    "plan": "计划",
    "risk": "风控",
    "review": "复盘",
    "research": "研究",
    "opportunity": "机会",
}
_WATCH_TRIGGER_LABELS: dict[str, str] = {
    "limit_up": "涨停",
    "limit_down": "跌停",
    "custom": "自定义阈值",
}
#: watch 条件的中文口径（与 `app/agent/domain/watch.py` 的 metric 同名同义）
_WATCH_METRIC_LABELS: dict[str, str] = {
    "price": "价格",
    "change_pct": "涨幅",
    "limit_up": "涨停价",
    "limit_down": "跌停价",
    # 全市场涨跌家数（单位：家）
    "advancing_count": "上涨家数",
    "declining_count": "下跌家数",
    "limit_up_count": "涨停家数",
    "limit_down_count": "跌停家数",
    "broken_board_count": "炸板家数",
}
#: 家数指标：条件值渲染成 `3200 家`，不要按价格补两位小数
_WATCH_COUNT_METRICS: frozenset[str] = frozenset(
    {
        "advancing_count",
        "declining_count",
        "limit_up_count",
        "limit_down_count",
        "broken_board_count",
    }
)
_WATCH_OP_LABELS: dict[str, str] = {">=": "≥", "<=": "≤", ">": ">", "<": "<"}
_OUTCOME_LABELS: dict[str, str] = {
    "acted": "有动作",
    "noop": "空转",
    "blocked": "被阻塞",
    # item 111 / S3：跑到墙钟上限被中止（不是被挡下，别和 blocked 混）
    "partial": "未跑完",
}
_AGENT_STATE_LABELS: dict[str, str] = {
    "active": "已启用",
    "paused": "已暂停",
    "disabled": "已停用",
}
_STATE_LABELS: dict[str, str] = {
    "running": "进行中",
    "ok": "完成",
    "failed": "失败",
    "timeout": "超时",
}
#: 唤醒的异常态优先于「有没有产出」：一次超时不该被写成「唤醒后动手」
_WAKE_STATE_TITLES: dict[str, str] = {
    "running": "唤醒进行中",
    "failed": "唤醒失败",
    "timeout": "唤醒超时",
}

_SENTENCE_SEPARATORS = re.compile(r"[。！？；;]")


# --------------------------------------------------------------------- 基础工具


def _flatten(value: Any) -> str:
    """任何值 → 单行文本（去掉换行与多余空白）。"""
    if value is None:
        return ""
    return " ".join(str(value).split())


def clip(text: str, limit: int) -> str:
    """截断到 `limit` 字以内（超出时末尾换成省略号，不超长）。"""
    flat = _flatten(text)
    if len(flat) <= limit:
        return flat
    if limit <= 1:
        return flat[:limit]
    return f"{flat[: limit - 1]}{_ELLIPSIS}"


def first_sentence(text: Any, limit: int = TITLE_MAX) -> str:
    """取第一句（换行或句末标点切），再按 `limit` 截断。

    笔记的 `claim`、议程的 `question` 都是长句；列表一行只能用第一句，
    否则标题栏被一句 200 字的判断撑爆。
    """
    flat = _flatten(text)
    if not flat:
        return ""
    head = _SENTENCE_SEPARATORS.split(flat, maxsplit=1)[0].strip()
    return clip(head or flat, limit)


def _text(payload: dict[str, Any], *keys: str) -> str:
    """按顺序取第一个非空字段的可读文本。"""
    for key in keys:
        text = _flatten(payload.get(key))
        if text:
            return text
    return ""


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _price(value: Any) -> str:
    try:
        return f"{Decimal(str(value)):.2f}"
    except (InvalidOperation, TypeError, ValueError):
        return _flatten(value)


def _percent(value: Any) -> str:
    """ratio（0.1001 = 10.01%）→ `10.01%`；已经是字符串比例也照算。"""
    try:
        ratio = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return ""
    return f"{ratio * 100:.2f}%"


def _hhmm(value: Any) -> str:
    """`2026-11-23T09:41:00+08:00` / `09:41:00` → `09:41`；取不到就是空串。"""
    text = _flatten(value).replace("T", " ")
    if ":" not in text:
        return ""
    tail = text.split(" ")[-1]
    return tail[:5] if len(tail) >= 5 else ""


def _join(*parts: str, sep: str = "，") -> str:
    return sep.join(part for part in parts if part)


def _head(code: str, name: str, action: str, detail: list[str]) -> str:
    """`603366 日出东方 涨停（5 板，09:41 首封）` 这一形态。"""
    text = " ".join(part for part in (code, name, action) if part)
    if detail:
        text = f"{text}（{_join(*detail)}）"
    return clip(text, TITLE_MAX)


# --------------------------------------------------------------------- 各类型渲染


def _render_limit_up(payload: dict[str, Any]) -> tuple[str, str]:
    code, name = _text(payload, "code"), _text(payload, "name")
    board = _int(payload.get("board_count"))
    seal = _hhmm(payload.get("first_seal_time") or payload.get("first_limit_time"))
    detail: list[str] = []
    if board is not None:
        detail.append("首板" if board <= 1 else f"{board} 板")  # 首板=连板数 1（glossary）
    if seal:
        detail.append(f"{seal} 首封")
    summary = _join(
        f"封板价 {_price(payload.get('price'))} 元" if payload.get("price") is not None else "",
        f"涨幅 {_percent(payload.get('change_pct'))}" if payload.get("change_pct") is not None else "",
    )
    return _head(code, name, "涨停", detail), clip(summary, SUMMARY_MAX)


def _render_break_board(payload: dict[str, Any]) -> tuple[str, str]:
    code, name = _text(payload, "code"), _text(payload, "name")
    count = _int(payload.get("break_count"))
    detail = [f"炸板 {count} 次"] if count is not None else []
    summary = _join(
        "涨停板被打开",
        f"现价 {_price(payload.get('price'))} 元" if payload.get("price") is not None else "",
        f"涨幅 {_percent(payload.get('change_pct'))}" if payload.get("change_pct") is not None else "",
    )
    return _head(code, name, "炸板", detail), clip(summary, SUMMARY_MAX)


def _render_limit_down(payload: dict[str, Any]) -> tuple[str, str]:
    code, name = _text(payload, "code"), _text(payload, "name")
    summary = _join(
        "封上跌停板",
        f"跌停价 {_price(payload.get('price'))} 元" if payload.get("price") is not None else "",
        f"跌幅 {_percent(payload.get('change_pct'))}" if payload.get("change_pct") is not None else "",
    )
    return _head(code, name, "跌停", []), clip(summary, SUMMARY_MAX)


def _render_watch_hit(payload: dict[str, Any]) -> tuple[str, str]:
    code, name = _text(payload, "code"), _text(payload, "name")
    kind = _text(payload, "subject_kind") or "stock"
    trigger = _text(payload, "trigger")
    conditions = _watch_conditions(payload.get("conditions"))
    detail = [_WATCH_TRIGGER_LABELS.get(trigger, trigger)] if trigger else []
    if conditions:
        detail.append(conditions)
    if kind == "breadth":
        # 广度目标的标题不写伪代码（code=market），摘要给家数事实
        metrics = payload.get("metrics")
        metrics = metrics if isinstance(metrics, dict) else {}
        summary = _join(
            f"上涨 {count} 家" if (count := _int(metrics.get("advancing_count"))) is not None else "",
            f"下跌 {count} 家" if (count := _int(metrics.get("declining_count"))) is not None else "",
            f"涨停 {count} 家" if (count := _int(metrics.get("limit_up_count"))) is not None else "",
            f"跌停 {count} 家" if (count := _int(metrics.get("limit_down_count"))) is not None else "",
            f"炸板 {count} 家" if (count := _int(metrics.get("broken_board_count"))) is not None else "",
        )
        return _head("", name, "观察池命中", [item for item in detail if item]), clip(
            summary, SUMMARY_MAX
        )
    # 指数/个股：行情代码有意义；指数摘要仍是点位 + 涨幅
    summary = _join(
        f"现价 {_price(payload.get('price'))} 元" if payload.get("price") is not None else "",
        f"涨幅 {_percent(payload.get('change_pct'))}" if payload.get("change_pct") is not None else "",
    )
    return _head(
        code if kind == "stock" else "", name, "观察池命中", [item for item in detail if item]
    ), clip(summary, SUMMARY_MAX)


def _watch_conditions(raw: Any) -> str:
    """条件快照 → `涨幅≥5.00%、价格≤10.00`；形状不对就少写，不抛异常。"""
    if not isinstance(raw, list):
        return ""
    parts: list[str] = []
    for condition in raw:
        if not isinstance(condition, dict):
            continue
        metric = _flatten(condition.get("metric"))
        op = _WATCH_OP_LABELS.get(_flatten(condition.get("op")), "")
        label = _WATCH_METRIC_LABELS.get(metric, metric)
        if not label or not op:
            continue
        if metric in _WATCH_COUNT_METRICS:
            count = _int(condition.get("value"))
            value = f"{count} 家" if count is not None else ""
        elif metric == "change_pct":
            value = _percent(condition.get("value"))
        else:
            value = _price(condition.get("value"))
        if value:
            parts.append(f"{label}{op}{value}")
    return clip("、".join(parts), SUMMARY_MAX)


def _render_sector_surge(payload: dict[str, Any]) -> tuple[str, str]:
    sector = _text(payload, "sector_name", "sector_code")
    pct = _percent(payload.get("change_pct")) if payload.get("change_pct") is not None else ""
    title = clip(f"{sector} 板块异动" + (f"（{pct}）" if pct else ""), TITLE_MAX)
    summary = _join("板块水位出现异动", f"涨幅 {pct}" if pct else "")
    return title, clip(summary, SUMMARY_MAX)


#: 资讯来源 → 唤醒卡片上的中文名。三源都发 `market.news_flash`（item 271），
#: 一律写「财联社快讯」会让 agent 把华尔街见闻的宏观消息误判成题材快讯。
_NEWS_SOURCE_LABELS = {
    "cls": "财联社快讯",
    "wscn": "华尔街见闻",
    "ths": "同花顺快讯",
    "em": "东财快讯",
}


def news_source_label(source: Any) -> str:
    """资讯来源代码 → 中文名（静默期资讯摘要等读侧复用同一张表，别各写一份）。"""
    return _NEWS_SOURCE_LABELS.get(str(source or ""), "资讯快讯")


def _render_news_flash(payload: dict[str, Any]) -> tuple[str, str]:
    label = news_source_label(_text(payload, "source"))
    headline = first_sentence(_text(payload, "title", "summary", "content"), TITLE_MAX - 7)
    title = clip(f"{label} · {headline}" if headline else label, TITLE_MAX)
    published = _text(payload, "published_at")
    summary = _join(
        _text(payload, "content", "summary"),
        f"发布 {published}" if published else "",
    )
    return title, clip(summary, SUMMARY_MAX)


def _render_stop_loss(payload: dict[str, Any]) -> tuple[str, str]:
    return _render_risk_threshold(payload, "止损提醒", "亏损触及止损线（提醒，不自动砍仓）")


def _render_take_profit(payload: dict[str, Any]) -> tuple[str, str]:
    return _render_risk_threshold(payload, "止盈提醒", "盈利触及止盈线（提醒，不自动止盈）")


def _render_risk_threshold(
    payload: dict[str, Any], action: str, hint: str
) -> tuple[str, str]:
    code = _text(payload, "code")
    pct = _percent(payload.get("return_pct")) if payload.get("return_pct") is not None else ""
    title = _head("", code, action, [pct] if pct else [])
    summary = _join(
        f"现价 {_price(payload.get('price'))} 元" if payload.get("price") is not None else "",
        f"成本 {_price(payload.get('cost_price'))} 元" if payload.get("cost_price") is not None else "",
        hint,
    )
    return title, clip(summary, SUMMARY_MAX)


def _render_order(payload: dict[str, Any], action: str) -> tuple[str, str]:
    """委托类事件共用：`600519 买入 100 股 成交`。"""
    code = _text(payload, "code")
    side = _SIDE_LABELS.get(_text(payload, "side"), _text(payload, "side"))
    qty = _int(payload.get("filled_qty") if payload.get("filled_qty") is not None else payload.get("qty"))
    detail = [f"{side} {qty} 股"] if side and qty is not None else ([side] if side else [])
    title = _head("", code, action, detail)
    summary = _join(
        f"成交均价 {_price(payload.get('avg_price'))} 元" if payload.get("avg_price") is not None else "",
        f"成交金额 {_price(payload.get('filled_amount'))} 元"
        if payload.get("filled_amount") is not None
        else "",
        f"费用 {_price((payload.get('last_trade') or {}).get('fee'))} 元"
        if isinstance(payload.get("last_trade"), dict) and payload["last_trade"].get("fee") is not None
        else "",
        _text(payload, "reason"),
    )
    return title, clip(summary, SUMMARY_MAX)


def _render_rejected(payload: dict[str, Any]) -> tuple[str, str]:
    code = _text(payload, "code")
    side = _SIDE_LABELS.get(_text(payload, "side"), _text(payload, "side"))
    qty = _int(payload.get("qty"))
    detail = [f"{side} {qty} 股"] if side and qty is not None else ([side] if side else [])
    title = _head("", code, "委托被拒", detail)
    reason = _text(payload, "message", "reason_code", "reason")
    return title, clip(reason, SUMMARY_MAX)


_TRIGGER_KIND_LABELS: dict[str, str] = {
    "stop_loss": "止损",
    "take_profit": "止盈",
    "oco_stop": "OCO 止损",
    "oco_profit": "OCO 止盈",
    "conditional": "条件单",
}
_TRIGGER_CHILD_LABELS: dict[str, str] = {
    "submitted": "已提交",
    "rejected": "被拒",
}


def _render_triggered(payload: dict[str, Any]) -> tuple[str, str]:
    """条件触发：`600000 条件触发（OCO 止损，卖出 1000 股）` + 触发价/子单结果。"""
    code = _text(payload, "code")
    side = _SIDE_LABELS.get(_text(payload, "side"), _text(payload, "side"))
    kind = _TRIGGER_KIND_LABELS.get(_text(payload, "kind"), _text(payload, "kind"))
    qty = _int(payload.get("qty"))
    detail = [part for part in (kind, f"{side} {qty} 股" if side and qty else side) if part]
    title = _head("", code, "条件触发", detail)

    snapshot = payload.get("trigger_snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    change = _text(snapshot, "change_pct")
    condition = _join(
        f"触发价 {_price(snapshot.get('price'))} 元"
        if snapshot.get("price") is not None
        else "",
        f"{change}%" if change else "",
    )

    child_status = _text(payload, "child_status")
    child_id = _text(payload, "child_order_id")
    if child_status == "rejected":
        rejection = payload.get("rejection")
        rejection = rejection if isinstance(rejection, dict) else {}
        reason = _text(rejection, "message", "code")
        outcome = f"子单被拒 {reason}" if reason else "子单被拒"
    elif child_id:
        outcome = f"子单 {child_id} {_TRIGGER_CHILD_LABELS.get(child_status, child_status)}"
    else:
        outcome = _TRIGGER_CHILD_LABELS.get(child_status, child_status)
    return title, clip(_join(condition, outcome), SUMMARY_MAX)


def _render_agenda_due(payload: dict[str, Any]) -> tuple[str, str]:
    question = _text(payload, "question")
    # owner 在日历上留的事项（`from_owner` 由派发器写进 payload）：标题要说清是「人留的」，
    # 摘要优先用正文——正文才是人真正想交代的那段话。
    if payload.get("from_owner"):
        title = clip(
            f"用户留言 · {first_sentence(question, TITLE_MAX - 5)}" if question else "用户留言",
            TITLE_MAX,
        )
        return title, clip(_text(payload, "body") or question, SUMMARY_MAX)
    kind = _AGENDA_KIND_LABELS.get(_text(payload, "kind"), "")
    prefix = f"{kind}议程" if kind else "议程到期"
    title = clip(f"{prefix} · {first_sentence(question, TITLE_MAX - len(prefix) - 3)}", TITLE_MAX)
    return title, clip(question, SUMMARY_MAX)


def _render_self_trigger(payload: dict[str, Any]) -> tuple[str, str]:
    reason = _text(payload, "reason")
    title = clip(f"自建触发 · {first_sentence(reason, TITLE_MAX - 6)}" if reason else "自建触发", TITLE_MAX)
    return title, clip(reason, SUMMARY_MAX)


def _render_directive(payload: dict[str, Any]) -> tuple[str, str]:
    text = _text(payload, "text", "message", "question", "directive")
    title = clip(f"人工指令 · {first_sentence(text, TITLE_MAX - 6)}" if text else "人工指令", TITLE_MAX)
    return title, clip(text, SUMMARY_MAX)


_SCREEN_STATUS_LABELS: dict[str, str] = {
    "pending": "待解析",
    "parsed": "已解析",
    "rejected": "未识别",
    "failed": "解析失败",
    "expired": "已超时",
}


def _render_screen_request(payload: dict[str, Any]) -> tuple[str, str]:
    """选股请求：标题带用户原话，摘要写「等 agent 解析」——和聊天指令分开。"""
    question = _text(payload, "question")
    title = clip(
        f"选股请求 · {first_sentence(question, TITLE_MAX - 6)}"
        if question
        else "选股请求",
        TITLE_MAX,
    )
    return title, clip(question or "等待 agent 解析成选股条件", SUMMARY_MAX)


def _render_screen_result(payload: dict[str, Any]) -> tuple[str, str]:
    """选股结果：状态 + 条件数/未识别片段数，不展示 DSL 细节。"""
    status = _text(payload, "status") or "pending"
    label = _SCREEN_STATUS_LABELS.get(status, status)
    conditions = payload.get("conditions")
    unparsed = payload.get("unparsed")
    detail: list[str] = []
    if isinstance(conditions, list) and conditions:
        detail.append(f"{len(conditions)} 条条件")
    if isinstance(unparsed, list) and unparsed:
        detail.append(f"未识别 {len(unparsed)} 段")
    if not detail:
        note = _text(payload, "note")
        if note:
            detail.append(first_sentence(note, SUMMARY_MAX // 2))
    return clip(f"选股结果 · {label}", TITLE_MAX), clip(_join(*detail) or "—", SUMMARY_MAX)


def _render_wake_done(payload: dict[str, Any]) -> tuple[str, str]:
    """一次唤醒的收尾：人指令 > 异常态 > 有产出 > 兜底（就是原 `_wake_title` 的规则）。"""
    origin, state, outcome = _text(payload, "origin"), _text(payload, "state"), _text(payload, "outcome")
    summary = _text(payload, "summary", "note")
    if origin.lower().startswith("human"):
        title = "人指令唤醒"
    elif state in _WAKE_STATE_TITLES:
        title = _WAKE_STATE_TITLES[state]
    elif summary:
        title = clip(f"唤醒收尾 · {first_sentence(summary, TITLE_MAX - 6)}", TITLE_MAX)
    elif outcome == "acted":
        title = "唤醒后动手"
    elif outcome in _OUTCOME_LABELS:
        title = f"唤醒 · {_OUTCOME_LABELS[outcome]}"
    else:
        title = "唤醒"
    detail = _join(
        _STATE_LABELS.get(state, ""),
        _OUTCOME_LABELS.get(outcome, ""),
    )
    return title, clip(_join(summary, detail), SUMMARY_MAX)


def _render_switch(payload: dict[str, Any]) -> tuple[str, str]:
    state = _text(payload, "action", "state", "status")
    title = clip(f"熔断开关 · {state}" if state else "熔断开关", TITLE_MAX)
    return title, clip(_text(payload, "reason", "message"), SUMMARY_MAX)


def _render_auction_settled(payload: dict[str, Any]) -> tuple[str, str]:
    """竞价结算：标题带代码与开盘价；摘要带竞价量额与成交结果。"""
    code = _text(payload, "code")
    open_price = _text(payload, "open_price")
    status = _text(payload, "status")
    title = f"竞价结算 · {code}" + (f" 开盘 {open_price}" if open_price else "")
    if status == "gap":
        return clip(title, TITLE_MAX), "开盘价缺失，竞价单转 09:30 连续竞价"
    volume = _text(payload, "auction_volume")
    amount = _text(payload, "auction_amount")
    filled = _text(payload, "filled_qty")
    return clip(title, TITLE_MAX), clip(
        _join(
            f"竞价量 {volume} 股" if volume else "",
            f"竞价额 {amount} 元" if amount else "",
            f"成交 {filled} 股" if filled else "",
        ),
        SUMMARY_MAX,
    )


def _render_agent_lifecycle(
    event_type: str, payload: dict[str, Any]
) -> tuple[str, str]:
    """启停 / 解绑 / 删除：英文状态一定要翻，标题不能只剩一个 `3`（agent_id）。"""
    name = EVENT_LABELS[event_type].name
    state = _text(payload, "action", "status", "state")
    status = _AGENT_STATE_LABELS.get(state, state)
    title = clip(f"{name} · {status}" if status else name, TITLE_MAX)
    return title, clip(_text(payload, "reason", "message", "agent_name"), SUMMARY_MAX)


def _render_schedule(event_type: str, payload: dict[str, Any]) -> tuple[str, str]:
    """节律到点：`复盘唤醒` / `开盘唤醒`——和 agent 自排的议程必须能一眼分开。"""
    label = EVENT_LABELS[event_type]
    reason = _text(payload, "reason")
    title = clip(f"{label.name}唤醒", TITLE_MAX)
    return title, clip(_join(label.description, reason), SUMMARY_MAX)


Renderer = Callable[[dict[str, Any]], tuple[str, str]]

#: 有专属字段的类型 → 渲染器。没列到的走 `_render_fallback`（类型名 + code/reason）。
_RENDERERS: dict[str, Renderer] = {
    "market.limit_up": _render_limit_up,
    "market.break_board": _render_break_board,
    "market.limit_down": _render_limit_down,
    "market.watch_hit": _render_watch_hit,
    "market.sector_surge": _render_sector_surge,
    "market.news_flash": _render_news_flash,
    "market.minute": lambda p: ("实时行情", "交易时段行情快照"),
    "risk.stop_loss": _render_stop_loss,
    "risk.take_profit": _render_take_profit,
    "trading.order_filled": lambda p: _render_order(p, "成交"),
    "trading.order_partial": lambda p: _render_order(p, "部分成交"),
    "trading.order_cancelled": lambda p: _render_order(p, "撤单成功"),
    "trading.order_expired": lambda p: _render_order(p, "收盘废单"),
    "trading.order_rejected": _render_rejected,
    "trading.order_triggered": _render_triggered,
    "trading.auction_settled": _render_auction_settled,
    "agent.agenda_due": _render_agenda_due,
    "agent.self_trigger": _render_self_trigger,
    "human.directive": _render_directive,
    "human.screen_request": _render_screen_request,
    "agent.screen_result": _render_screen_result,
    "system.kill_switch": _render_switch,
    "agent.status_changed": lambda p: _render_agent_lifecycle("agent.status_changed", p),
    "agent.unbound": lambda p: _render_agent_lifecycle("agent.unbound", p),
    "agent.deleted": lambda p: _render_agent_lifecycle("agent.deleted", p),
}

#: 两个「池」事件：中文名仍取 `EVENT_LABELS`（不在这里再写一份），摘要补日期/数量
_POOL_TYPES = frozenset({"market.zt_pool_final", "market.lhb_publish"})


def _render_fallback(event_type: str, payload: dict[str, Any]) -> tuple[str, str]:
    """未注册 / 未专属渲染的类型：中文名（没有就用原始 type）+ code/reason，绝不抛异常。"""
    label = EVENT_LABELS.get(event_type)
    name = label.name if label is not None else event_type
    tail = _text(payload, "code", "reason", "message", "summary", "name")
    if tail:
        # `name` 只是「具体是什么」的补充，类型名本身已经表达了动作
        title = clip(f"{name} · {first_sentence(tail, TITLE_MAX - len(name) - 3)}", TITLE_MAX)
    else:
        title = clip(name, TITLE_MAX)
    summary = label.description if label is not None else ""
    return title, clip(tail or summary, SUMMARY_MAX)


def _render_pool(event_type: str, payload: dict[str, Any]) -> tuple[str, str]:
    day = _text(payload, "trade_date", "date")
    count = _int(payload.get("count") or payload.get("total"))
    title = clip(EVENT_LABELS[event_type].name, TITLE_MAX)
    return title, clip(_join(day, f"{count} 只" if count is not None else ""), SUMMARY_MAX)


def render_event(event_type: str, payload: dict[str, Any] | None) -> tuple[str, str]:
    """事件 → `(标题, 摘要)`。同输入同输出，不读时钟、不落库、不抛异常。"""
    kind = (event_type or "").strip()
    data = payload if isinstance(payload, dict) else {}
    renderer = _RENDERERS.get(kind)
    if renderer is not None:
        title, summary = renderer(data)
    elif kind in _POOL_TYPES:
        title, summary = _render_pool(kind, data)
    elif kind in EVENT_LABELS and kind.startswith("schedule."):
        title, summary = _render_schedule(kind, data)
    else:
        title, summary = _render_fallback(kind, data)
    return clip(title, TITLE_MAX), clip(summary, SUMMARY_MAX)


def render_wake(
    *,
    origin: str | None,
    state: str | None,
    outcome: str | None,
    summary: str | None = None,
) -> tuple[str, str]:
    """运行账（`run_record`）没有源事件类型，用唤醒收尾的同一套规则渲染。

    日历 / 历史时间线拿到的是一次「唤醒」而不是一条事件：把 origin/state/outcome
    直接交给 `_render_wake_done`，标题规则仍然只有它一份。
    """
    return _render_wake_done(
        {"origin": origin, "state": state, "outcome": outcome, "summary": summary}
    )
