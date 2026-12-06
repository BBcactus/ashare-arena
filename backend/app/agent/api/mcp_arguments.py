"""MCP 工具的参数守门：未知参数报错、别名映射、effective 回显。

为什么必须挡在工具函数之前：MCP SDK 用 pydantic 的入参模型校验参数，未声明的键
默认被丢掉（`extra="ignore"`）。所以 `minute_get(date=...)` 既不报错也不生效——
工具按「最近交易日」返回，agent 以为自己查的是 11-23，实际拿的是别的日子，
而且永远发现不了（item 140 实测，item 143 修）。

三条约定（与 `shared/kernel/query.py` 的 REST 侧同源）：
1. 未知参数 → `[invalid_argument.unknown_argument]` + `detail.unknown/expected/suggest`，
   **在调用工具前返回，确保没有发出任何上游请求**；
2. 别名（`date` → `trade_date`、`type` → `kind`）照常可用，但响应 `meta.resolved_aliases` 标明；
3. 没给交易日时，`meta.effective` 写清数据实际对应的交易日，并在 `gap` 里明说
   「未指定交易日，按最近交易日 X 返回」——默认值不隐藏。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from mcp.server.mcpserver.tools.base import Tool
from mcp.types import CallToolResult, TextContent

from app.shared.kernel.query import ARGUMENT_ALIASES, suggest_argument

TRADE_DATE = "trade_date"
#: 有日期参数的工具没给日期时，`gap` 必须说明按哪个交易日返回。
DATE_DEFAULT_NOTE = "未指定交易日，按最近交易日 {day} 返回"

#: 列表类工具的分页参数有三套名字：`limit` / `page_size` / `count`。全局别名表不能用，
#: 因为同一个名字在不同工具里指的不是同一个参数（`kline_get` 的 `count` 是「几根 K 线」，
#: 列表工具的 `count` 是「几条记录」）。这里按工具登记，只在该工具自己的签名里生效。
_PAGE_SIZE_ALIASES = {"limit": "page_size", "count": "page_size", "size": "page_size"}
_LIMIT_ALIASES = {"page_size": "limit", "count": "limit", "size": "limit"}

TOOL_ARGUMENT_ALIASES: dict[str, dict[str, str]] = {
    # agent 实测写 limit（kline_get/pool_get）、page_size/count 混用；见
    # docs/design/mcp-tools-consolidation.md §4 第 7 条。
    "kline_get": {"limit": "count", "page_size": "count", "size": "count"},
    "ledger_get": _LIMIT_ALIASES,
    "risk_get": _LIMIT_ALIASES,
    "news_get": _LIMIT_ALIASES,
    "sector_water_get": _LIMIT_ALIASES,
    "sector_pool_get": _LIMIT_ALIASES,
    "stock_get": _LIMIT_ALIASES,
    "event_list": _LIMIT_ALIASES,
    "task_list": _LIMIT_ALIASES,
    "plan_list": _LIMIT_ALIASES,
    "note_list": _LIMIT_ALIASES,
    "agenda_list": _LIMIT_ALIASES,
    "contest_list": _LIMIT_ALIASES,
    "contest_leaderboard": _LIMIT_ALIASES,
    "output_list": _LIMIT_ALIASES,
    "pool_get": _PAGE_SIZE_ALIASES,
    "sector_flow_get": _PAGE_SIZE_ALIASES,
    "ranking_get": _PAGE_SIZE_ALIASES,
    "sector_board_get": _PAGE_SIZE_ALIASES,
    # 板块代码长成 BK0475，agent 以为参数该叫 board_code（§4 第 11 条）。
    "sector_members_get": {
        "board_code": "code",
        "sector_code": "code",
        **_PAGE_SIZE_ALIASES,
    },
    # 板块涨速同理：参数是板块代码，agent 会写 board_code/sector_code。
    "sector_speed_get": {"board_code": "code", "sector_code": "code"},
    # 板块概况 / 资金历史：同一套板块代码叫法。
    "sector_profile_get": {"board_code": "code", "sector_code": "code"},
    "sector_flow_history_get": {"board_code": "code", "sector_code": "code"},
    # 分时周期 agent 会写 interval/klt；对外参数名是 granularity。
    "minute_get": {"interval": "granularity", "klt": "granularity"},
    # 唤醒时间参数 agent 会写 at，事由会写 question/prompt（§4 第 8 条）。
    "wake_schedule": {"at": "due_at", "question": "reason", "prompt": "reason"},
    # 策略/角色/盯盘的主键叫法不统一（§4 第 12/13 条）。
    "playbook_get": {"playbook_id": "key"},
    "role_get": {"role_id": "name"},
    "role_update": {"role_id": "name"},
    "watch_cancel": {"watch_item_id": "code"},
    # 上游本来就是 `?codes=`；单只 `code` 保持原样（§4 第 1 条）。
    "quote_get": {"symbols": "codes"},
}


@dataclass(frozen=True, slots=True)
class ArgumentCheck:
    """一次调用的参数检查结果：要么可执行，要么带结构化错误。"""

    arguments: dict[str, Any]
    aliases: dict[str, str] = field(default_factory=dict)
    explicit: frozenset[str] = frozenset()
    error: dict[str, Any] | None = None


def _same_day(left: Any, right: Any) -> bool:
    return str(left).strip()[:10] == str(right).strip()[:10]


def _same_value(canonical: str, left: Any, right: Any) -> bool:
    """别名与规范名同时给时判断是否同一个值。

    日期只比到「日」（`2026-11-24` 与 `2026-11-24T00:00` 算同一个）；
    其它参数（如 `kind=industry`）按去空白后的原值比。
    """
    if canonical == TRADE_DATE:
        return _same_day(left, right)
    return str(left).strip() == str(right).strip()


def _conflict_code(canonical: str) -> str:
    return (
        "invalid_argument.conflicting_trade_date"
        if canonical == TRADE_DATE
        else "invalid_argument.conflicting_argument"
    )


def _properties(tool: Tool) -> set[str]:
    return set((tool.parameters or {}).get("properties") or {})


def _unknown_error(
    unknown: list[str], expected: list[str], aliases: dict[str, str]
) -> dict[str, Any]:
    suggestions = {
        name: suggest_argument(name, expected, aliases) for name in unknown
    }
    suggest = suggestions[unknown[0]] if len(unknown) == 1 else suggestions
    text = f"未知参数：{', '.join(unknown)}；本工具接受：{', '.join(expected)}"
    if aliases:
        text += "（" + "、".join(f"{a} 是 {c} 的别名" for a, c in aliases.items()) + "）"
    if suggest:
        if isinstance(suggest, str):
            text += f"｜下一步：把 {unknown[0]} 改成 {suggest}"
        else:
            pairs = [f"{k}→{v}" for k, v in suggest.items() if v]
            if pairs:
                text += "｜下一步：" + "、".join(pairs)
    text += "。参数错了会报错，不要用同名参数重试"
    return {
        "code": "invalid_argument.unknown_argument",
        "type": "invalid_argument",
        "unknown": unknown,
        "expected": expected,
        "suggest": suggest,
        "aliases": dict(aliases),
        "message": text,
    }


def check_arguments(tool: Tool, arguments: dict[str, Any] | None) -> ArgumentCheck:
    """校验并规范化一次工具调用。

    - 未知键 → error（不执行工具，不发上游请求）；
    - 别名键 → 改写成规范名并记下，同时在 `meta` 里回显；
    - 规范名与别名同时给且值不同 → `invalid_argument.conflicting_trade_date`
      （交易日）/ `invalid_argument.conflicting_argument`（其它别名），不猜。
    """
    properties = _properties(tool)
    aliases = {
        alias: canonical
        for alias, canonical in (
            *ARGUMENT_ALIASES.items(),
            *TOOL_ARGUMENT_ALIASES.get(tool.name, {}).items(),
        )
        # 工具自己声明了同名参数时以工具为准（别名只补它没声明的名字）
        if canonical in properties and alias not in properties
    }
    raw = dict(arguments or {})
    unknown = sorted(key for key in raw if key not in properties and key not in aliases)
    if unknown:
        return ArgumentCheck(
            arguments=raw,
            error=_unknown_error(unknown, sorted(properties), aliases),
        )

    resolved: dict[str, Any] = {}
    used: dict[str, str] = {}
    for key, value in raw.items():
        canonical = aliases.get(key)
        if canonical is None:
            resolved[key] = value
            continue
        if canonical in raw:
            if _same_value(canonical, raw[canonical], value):
                continue  # 规范名与同值别名并存：以规范名为准，不重复传
            return ArgumentCheck(
                arguments=raw,
                error={
                    "code": _conflict_code(canonical),
                    "type": "invalid_argument",
                    "unknown": [],
                    "expected": [canonical, *aliases],
                    "suggest": canonical,
                    "aliases": dict(aliases),
                    "message": (
                        f"{canonical}={raw[canonical]} 与 {key}={value} 不一致；"
                        f"只传 {canonical}（或只传 {key}），不要两个都给"
                    ),
                },
            )
        used[key] = canonical
        resolved[canonical] = value

    return ArgumentCheck(
        arguments=resolved,
        aliases=used,
        explicit=frozenset(key for key in resolved if key in properties),
    )


def _fact_trade_date(fact: Any) -> tuple[str | None, str | None]:
    """从返回事实里取「数据实际对应的交易日」及其来源。

    顶层 `trade_date` 最可靠；K 线没有顶层日期，取最后一根 bar 的 `trade_date`
    （老数据可能是 `time`），等价于「数据截止到哪一天」。
    """
    if not isinstance(fact, dict):
        return None, None
    for key in (TRADE_DATE, "date"):
        value = fact.get(key)
        if value:
            return str(value)[:10], "response"
    bars = fact.get("bars")
    if isinstance(bars, list) and bars and isinstance(bars[-1], dict):
        for key in (TRADE_DATE, "time"):
            value = bars[-1].get(key)
            if value:
                return str(value)[:10], "latest_bar"
    item = fact.get("item")
    if isinstance(item, dict) and item.get(TRADE_DATE):
        return str(item[TRADE_DATE])[:10], "response"
    return None, None


def _effective(
    tool: Tool, check: ArgumentCheck, payload: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str], bool]:
    """算出 `meta.effective` + 说明文字 + 是否需要把「按默认日期返回」写进 gap。

    `effective` 有两个来源：
    - `trade_date`：事实实际对应的交易日（响应回显）；省略日期时标 `default_latest_trade_date`；
    - `defaults`：调用方没传、由 schema 默认值生效的参数（kind/period/adjust…）——
      「没传就按行业板块」「没传就前复权」这类默认值同样会改变结论，必须可自查。
    """
    properties = _properties(tool)
    actual, actual_source = _fact_trade_date(payload.get("fact"))
    notes: list[str] = []
    explicit = TRADE_DATE in check.explicit
    effective: dict[str, Any] = {}

    if TRADE_DATE in properties:
        requested = str(check.arguments.get(TRADE_DATE))[:10] if explicit else None
        effective["trade_date"] = actual or requested
        effective["source"] = "explicit" if explicit else "default_latest_trade_date"
        if requested:
            effective["requested"] = requested
        if explicit and actual and requested and actual != requested:
            # 休息日/未采集会被后端回溯到最近交易日，这里必须让 agent 看见偏移。
            notes.append(f"请求交易日 {requested}，数据实际对应 {actual}")
        if explicit and not actual:
            # fact 为空（无数据/gap）时后端不回显日期，agent 无法确认请求日是否命中。
            notes.append(
                f"请求交易日 {requested}，但响应没有回显实际对应的交易日——先看 gap/evidence 确认那天有没有数据"
            )
        if not explicit:
            if actual:
                notes.append(DATE_DEFAULT_NOTE.format(day=actual))
            else:
                notes.append(
                    "未指定交易日，按最近交易日返回；响应没有回显实际日期，无法确认是哪一天"
                )
    elif actual:
        # 无日期参数的工具（K 线/板块资金流）：回显数据截止到哪天，而不是假装没有时间维度。
        effective["trade_date"] = actual
        effective["source"] = actual_source or "response"

    defaults = {
        name: schema["default"]
        for name, schema in (tool.parameters or {}).get("properties", {}).items()
        if name != TRADE_DATE and name not in check.explicit and "default" in schema
    }
    if defaults:
        effective["defaults"] = defaults

    return (effective or None), notes, TRADE_DATE in properties and not explicit


def attach_meta(raw: Any, *, tool: Tool, check: ArgumentCheck) -> Any:
    """把 `meta.resolved_aliases` / `meta.effective` / `meta.notes` 合进返回信封。

    `gap` 只在「调用方没给交易日且拿到了实际日期」时补一句：这条默认值会改变
    结论的含义，不能只藏在 meta 里。已有 gap（更重要的缺失说明）不覆盖。
    """
    if not isinstance(raw, dict):
        return raw

    payload = dict(raw)
    meta: dict[str, Any] = {}
    notes: list[str] = []

    if check.aliases:
        meta["resolved_aliases"] = dict(check.aliases)
        notes.append(
            "参数 "
            + "、".join(f"{alias}→{canonical}" for alias, canonical in check.aliases.items())
            + " 已按别名解析"
        )

    effective, effective_notes, date_defaulted = _effective(tool, check, payload)
    notes.extend(effective_notes)
    if effective:
        meta["effective"] = effective
    if date_defaulted and effective and effective.get("trade_date") and not payload.get("gap"):
        payload["gap"] = DATE_DEFAULT_NOTE.format(day=effective["trade_date"])
    if notes:
        meta["notes"] = notes

    if not meta:
        return payload
    existing = payload.get("meta")
    if isinstance(existing, dict):
        meta = {**existing, **meta}
    payload["meta"] = meta
    return payload


def invalid_argument_result(error: dict[str, Any]) -> CallToolResult:
    """参数错误 → `is_error=True` 的结构化结果（agent 能直接读到 expected/suggest）。"""
    envelope = {
        "fact": None,
        "gap": f"[{error['code']}] {error['message']}",
        "evidence": "MCP 参数校验（未发出上游请求）",
        "as_of": None,
        "detail": {key: value for key, value in error.items() if key != "message"},
    }
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(envelope, ensure_ascii=False, default=str),
            )
        ],
        is_error=True,
    )
