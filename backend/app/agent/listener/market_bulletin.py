"""Render only subscribed market modules and identify every item for acknowledgement."""

from __future__ import annotations

import json
from typing import Any

from app.shared.events.domain.render import render_event

#: 一轮批次 prompt 里事件明细的字符预算。服务端已把成员数和 payload 封顶
#: （`MAX_BATCH_MEMBERS` / `MAX_BATCH_PAYLOAD_CHARS`），这里是第二道保险：超预算时
#: 不静默丢成员，而是把剩余成员的 event_id/类型/时点压成一行，要求先用
#: `event_list(event_ids=[...], limit=100)` 取回完整 payload 再逐条判断；未确认项仍会回到下一批。
BATCH_CONTEXT_MAX_CHARS = 12_000
#: 单条兜底 JSON 的最大长度（不认识的事件类型只留关键字段，不把整包 dict 塞进 prompt）。
BATCH_RAW_MAX_CHARS = 300
#: 单条标题/摘要的最大长度：防止一条超长事件把整个批次预算吃光，导致后面的成员
#: 连 event_id 都排不进去。完整正文由 `event_list(event_ids=[...], limit=100)` 按需取回。
BATCH_TEXT_MAX_CHARS = 600


def _n(value: Any) -> str:
    return "缺数" if value is None else str(value)


def market_lines(modules: dict) -> list[str]:
    lines = []
    for key, module in modules.items():
        if not isinstance(module, dict):
            continue
        label = {
            "indexes": "指数快照",
            "pools": "涨跌停与炸板池",
            "breadth": "涨跌家数",
            "overseas": "外盘指数（日线）",
        }.get(key, key)
        lines.append(f"**{label}**")
        if key in {"indexes", "overseas"}:
            for row in module.get("items") or []:
                value = row.get("price", row.get("close"))
                pct = row.get("change_pct", row.get("pct_chg"))
                change = f"{float(pct):+.2%}" if pct is not None else "涨跌幅缺失"
                lines.append(
                    f"- {row.get('name')} {_n(value)} · {change} · 截至 {row.get('as_of') or '未知'}"
                )
            if not module.get("items"):
                lines.append("- 暂无报价")
        else:
            fields = (
                (
                    ("涨停", "limit_up_count"),
                    ("跌停", "limit_down_count"),
                    ("炸板", "broken_board_count"),
                )
                if key == "pools"
                else (
                    ("上涨", "advancing_count"),
                    ("下跌", "declining_count"),
                    ("平盘", "flat_count"),
                )
            )
            lines.append(
                "- "
                + " / ".join(f"{name} {_n(module.get(field))}" for name, field in fields)
                + f" · 截至 {module.get('as_of') or '未知'}"
            )
            coverage = module.get("coverage")
            if coverage:
                lines.append(f"- 覆盖 {coverage.get('quoted')}/{coverage.get('requested')} 家")
        if module.get("gap") or module.get("notes"):
            lines.append("- 数据说明：" + str(module.get("gap") or "、".join(module["notes"])))
    return lines


def _num(value: object, fmt: str) -> str:
    """数值格式化；缺数据给 `—`，不写 0。"""
    try:
        return format(float(str(value)), fmt)
    except (TypeError, ValueError):
        return "—"


def _auction_settled_summary(data: dict) -> str:
    """竞价结算事件的一行摘要（合并唤醒时不用贴 dict repr）。"""
    code = data.get("code") or "—"
    if data.get("status") == "gap":
        return f"{code} 竞价结算：未取到开盘价，竞价单 9:30 转连续竞价"
    parts = [
        f"{code} 竞价结算",
        f"开盘价 {_num(data.get('open_price'), '.2f')}",
    ]
    if data.get("auction_volume") is not None:
        parts.append(f"竞价量 {_num(data.get('auction_volume'), '.0f')} 股")
    if data.get("auction_amount") is not None:
        amount = data.get("auction_amount")
        try:
            value = float(str(amount))
            parts.append(
                f"竞价额 {value / 10000:.2f}万" if abs(value) >= 10000 else f"竞价额 {value:.2f}"
            )
        except (TypeError, ValueError):
            parts.append("竞价额 —")
    filled_orders = data.get("filled_orders") or 0
    if filled_orders:
        parts.append(f"成交 {filled_orders} 笔/{_num(data.get('filled_qty'), '.0f')} 股")
    return " · ".join(parts)


def _clip(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(0, limit - 1)] + "…"


def _event_detail_lines(event: dict) -> list[str]:
    """一条非行情成员的事件行 + 关键信息（保留 event_id / 类型 / 时点 / 标题摘要）。"""
    kind = str(event.get("type") or "")
    data = event.get("data")
    data = data if isinstance(data, dict) else {}
    lines = [f"- #{event.get('event_id')} {kind} · {event.get('as_of')}"]
    if kind == "market.news_flash":
        lines.append(f"  {data.get('source', '')} · {_clip(str(data.get('title', '')), BATCH_TEXT_MAX_CHARS)}")
        if data.get("summary"):
            lines.append("  " + _clip(str(data["summary"]), BATCH_TEXT_MAX_CHARS))
        return lines
    if kind == "trading.auction_settled":
        lines.append("  " + _auction_settled_summary(data))
        return lines
    title, summary = render_event(kind, data)
    if title:
        lines.append(f"  {_clip(title, BATCH_TEXT_MAX_CHARS)}")
    if summary:
        lines.append(f"  {_clip(summary, BATCH_TEXT_MAX_CHARS)}")
    raw = json.dumps(data, ensure_ascii=False)
    if raw not in ("{}", "null", "[]"):
        if len(raw) > BATCH_RAW_MAX_CHARS:
            # 截断必须自己说出来，并给出按 ID 取全文的入口：只看被截的 JSON 会漏字段，
            # 尤其是「一条事件自己就超预算」的单成员批——那时没有别的成员能提示它。
            raw = (
                raw[: BATCH_RAW_MAX_CHARS - 1]
                + f"…（已截断，完整字段用 event_list(event_ids=[{event.get('event_id')}]) 取回）"
            )
        lines.append("  原始字段：" + raw)
    return lines


def batch_lines(payload: dict) -> list[str]:
    events = payload["events"]
    lines = [
        (
            f"- 本批 {len(events)} 条。逐条判断，调用一次 wake_done(run_id={payload['receipt_run_id']}, "
            "event_results=[{event_id,outcome,summary}, …])。已处理项也可提前确认。"
            "noop 静默，需对用户说明的动作或阻塞写入对应 summary。下单使用稳定的 idempotency_key（会话号-事件ID-操作序号），重试沿用。"
            "成员正文被截断或未展开时，用 event_list(event_ids=[...], limit=100) 按编号取回完整 payload。"
        )
    ]
    used_chars = len(lines[0])
    quotes = [e for e in events if e["type"] == "market.minute"]
    truncated_at: int | None = None
    for index, event in enumerate(events):
        kind = str(event.get("type") or "")
        if kind == "market.minute":
            continue
        block = _event_detail_lines(event)
        block_chars = sum(len(line) + 1 for line in block)
        if index > 0 and used_chars + block_chars > BATCH_CONTEXT_MAX_CHARS:
            truncated_at = index
            break
        lines.extend(block)
        used_chars += block_chars
    if truncated_at is not None:
        rest = [e for e in events[truncated_at:] if e.get("type") != "market.minute"]
        if rest:
            lines.append(
                f"- 上下文预算内未展开剩余 {len(rest)} 条（仍需逐条确认；先用 "
                "`event_list(event_ids=[...], limit=100)` 按下面的编号取完整 payload，再判断）："
                + "、".join(
                    f"#{e.get('event_id')} {e.get('type')} {e.get('as_of')}" for e in rest
                )
            )
    if quotes:
        quote_ids = "、".join(
            f"#{q['event_id']} {q.get('type', 'market.minute')} {q['as_of']}" for q in quotes
        )
        quote_line = "行情时点：" + quote_ids
        if used_chars + len(quote_line) <= BATCH_CONTEXT_MAX_CHARS:
            lines.append(quote_line)
        else:
            # 行情成员同样保留每条 event_id（超预算时压在允许长度内说明）。
            lines.append(_clip("行情时点：" + quote_ids, 800))
        if len(quotes) > 1:
            history: dict[str, list[float]] = {}
            for q in quotes:
                modules = q.get("data", {}).get("modules", {})
                for row in modules.get("indexes", {}).get("items", []):
                    if row.get("price") is not None:
                        history.setdefault(row["name"], []).append(float(row["price"]))
                for key, field, name in (
                    ("pools", "limit_up_count", "涨停"),
                    ("pools", "limit_down_count", "跌停"),
                    ("pools", "broken_board_count", "炸板"),
                    ("breadth", "advancing_count", "上涨"),
                    ("breadth", "declining_count", "下跌"),
                    ("breadth", "flat_count", "平盘"),
                ):
                    value = modules.get(key, {}).get(field)
                    if value is not None:
                        history.setdefault(name, []).append(value)
            changes = [
                f"{name} {min(v):g}–{max(v):g}" for name, v in history.items() if min(v) != max(v)
            ]
            if changes:
                lines.append("期间范围：" + " ｜ ".join(changes))
        lines.extend(market_lines(quotes[-1].get("data", {}).get("modules", {})))
    return lines
