"""Render only subscribed market modules and identify every item for acknowledgement."""

from __future__ import annotations

import json
from typing import Any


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


def batch_lines(payload: dict) -> list[str]:
    events = payload["events"]
    lines = [
        (
            f"- 本批 {len(events)} 条。逐条判断，调用一次 wake_done(run_id={payload['receipt_run_id']}, "
            "event_results=[{event_id,outcome,summary}, …])。已处理项也可提前确认。"
            "noop 静默，需对用户说明的动作或阻塞写入对应 summary。下单使用稳定的 idempotency_key（会话号-事件ID-操作序号），重试沿用。"
        )
    ]
    quotes = [e for e in events if e["type"] == "market.minute"]
    for event in events:
        kind, data = event["type"], event["data"]
        if kind == "market.minute":
            continue
        lines.append(f"- #{event['event_id']} {kind} · {event['as_of']}")
        if kind == "market.news_flash":
            lines.append(f"  {data.get('source', '')} · {data.get('title', '')}")
            if data.get("summary"):
                lines.append("  " + str(data["summary"]))
        elif kind == "trading.auction_settled":
            lines.append("  " + _auction_settled_summary(data))
        else:
            lines.append("  " + json.dumps(data, ensure_ascii=False))
    if quotes:
        lines.append("行情时点：" + "、".join(f"#{q['event_id']} {q['as_of']}" for q in quotes))
        # Keep the latest full snapshot, plus the range of intrawindow movements.
        if len(quotes) > 1:
            history: dict[str, list[float]] = {}
            for q in quotes:
                modules = q["data"].get("modules", {})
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
        lines.extend(market_lines(quotes[-1]["data"].get("modules", {})))
    return lines
