"""读侧：按 CLI 会话看上下文（item 243 S2）。

纯整形，不碰数据库：仓储已经把聚合/分页做好，这里只负责
- 把 `context_session_id IS NULL` 归成「未分组」桶（不伪造 id；老 listener、CLI 新会话
  首轮、会话无关的运行都会落这里）；
- 一轮里 `used=true` 的变体与 `used=false` 的 full 备选**分开**（不能混成一列）；
- 大字段（prompt 正文 / tool_result / assistant 消息）默认给摘要，`include=content` 才给全文；
- tool_call / tool_result 按 `call_id` 配对，支持分页。

为什么放 application 而不是 api：这些是前端契约的语义（分段分类、摘要口径、游标），
不是路由参数解析；放这里才能用纯函数用例守住「未发送的备选不许冒充实际发送」。
"""

from __future__ import annotations

import base64
import binascii
import json
from collections import Counter
from datetime import datetime
from typing import Any

from app.agent.application.prompt_audit import list_item
from app.agent.listener.prompt import STATIC_SECTION_KEYS
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.pagination import page_fact
from app.shared.kernel.time import to_beijing_iso, to_utc

#: 未分组桶在 URL 里的保留键。真实会话 id 是 UUID / CLI 会话号，不会撞上双下划线。
UNGROUPED_KEY = "__ungrouped__"

# 静态段判据（`STATIC_SECTION_KEYS`）从 `app.agent.listener.prompt` 导入，单一事实源：
# 它就是 `PROMPT_SECTION_KEYS` 的 11 个 system 段。不再维护第二份硬编码清单——item 273
# S1 把静态段从 3 段扩到 11 段（item 392 起 12 段）时，旧清单会把新段误标成动态段。

#: 摘要口径。正文/结果可能几百 KB，默认只给开头，`include=content` 才全给。
MAX_TEXT_PREVIEW_CHARS = 600
MAX_MESSAGE_PREVIEW_CHARS = 8_000
MAX_TOOL_INPUT_PREVIEW_CHARS = 2_000
MAX_PAYLOAD_PREVIEW_CHARS = 4_000
#: 就算 `include=content` 也留一个硬上限，防止一条异常事件把响应撑爆。
MAX_HARD_TEXT_CHARS = 200_000

#: 与 `backend/app/agent/api/routes.py` 的 `TurnEventBody.kind` 白名单一致；
#: 未知 kind 直接 422，不静默返回空页（否则「没数据」和「参数写错」分不清）。
EVENT_KINDS = frozenset(
    {
        "delta",
        "text",
        "thinking",
        "tool_call",
        "tool_result",
        "usage",
        "block",
        "progress",
        "done",
        "error",
        "reset",
    }
)


# ---------------------------------------------------------------- 游标


def encode_session_cursor(last_at: datetime, context_session_id: str | None) -> str:
    """会话列表游标：最后一轮的 `ingested_at` + 会话 id（NULL 用空串）。"""
    payload = json.dumps(
        {"t": to_utc(last_at).isoformat(), "s": context_session_id or ""},
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def decode_session_cursor(value: str) -> tuple[datetime, str | None]:
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        last_at = datetime.fromisoformat(str(data["t"]))
        sid = str(data.get("s") or "") or None
    except (ValueError, KeyError, TypeError, UnicodeError, binascii.Error) as exc:
        raise InvalidArgument(
            "cursor 不是合法的分页游标",
            code="invalid_argument.cursor",
            detail={"value": value},
        ) from exc
    if last_at.tzinfo is None:
        raise InvalidArgument(
            "cursor 里的时间没有时区",
            code="invalid_argument.cursor",
            detail={"value": value},
        )
    return to_utc(last_at), sid


def session_key(context_session_id: str | None) -> str:
    return context_session_id or UNGROUPED_KEY


def parse_session_key(key: str) -> str | None:
    return None if key == UNGROUPED_KEY else key


# ---------------------------------------------------------------- 会话


def session_item(aggregate: dict[str, Any]) -> dict[str, Any]:
    """一行 CLI 会话。老数据（`context_session_id IS NULL`）照实标未分组。"""
    sid = aggregate.get("context_session_id")
    latest = aggregate.get("latest") or {}
    latest_full = aggregate.get("latest_full") or {}
    first_at = aggregate.get("first_at")
    last_at = aggregate.get("last_at")
    token_total = aggregate.get("token_total")
    token_min = aggregate.get("token_min")
    total = int(token_total) if token_total is not None else None
    delta = (
        int(token_total) - int(token_min)
        if token_total is not None and token_min is not None
        else None
    )
    duration = (
        int((last_at - first_at).total_seconds())
        if isinstance(first_at, datetime) and isinstance(last_at, datetime)
        else None
    )
    full_session = latest_full.get("session_info") or {}
    latest_session = latest.get("session_info") or {}
    return {
        "context_session_id": sid,
        "session_key": session_key(sid),
        "reported": sid is not None,
        "cli": latest.get("cli") or "",
        "transport": latest.get("transport") or "",
        "listener_version": latest.get("listener_version") or "",
        "turns": int(aggregate.get("turns") or 0),
        "prompt_rows": int(aggregate.get("prompt_rows") or 0),
        # used=true 的两类计数；未发送的 full 单列，前端不能把它算进「全量次数」
        "full_used": int(aggregate.get("full_used") or 0),
        "resume_used": int(aggregate.get("resume_used") or 0),
        "unused_full": int(aggregate.get("unused_full") or 0),
        "first_at": to_beijing_iso(first_at),
        "last_at": to_beijing_iso(last_at),
        "duration_seconds": duration,
        "tokens": {
            "total": total,
            "delta": delta,
            "samples": int(aggregate.get("token_samples") or 0),
        },
        "usage": aggregate.get("usage") or {},
        "origins": aggregate.get("origins") or {},
        "load_failed": int(aggregate.get("load_failed") or 0),
        # 最近一次「实际发送的全量」的 verdict；全是续用则 null（不猜）
        "last_verdict": full_session.get("verdict") or None,
        # 本轮实际会话动作与恢复能力：来自传输层握手回调（ACP 来自 initialize 的
        # sessionCapabilities；CLI 来自 preset 是否真带 --resume），不按 CLI 名字猜。
        "last_session_action": latest_session.get("session_action") or None,
        "resume_supported": latest_session.get("resume_supported", None),
        "resume_method": latest_session.get("resume_method") or None,
        "native_memory": latest_session.get("native_memory", None),
    }


def repeated_tool_counts(counts: dict[str, int] | None) -> list[dict[str, Any]]:
    """同轮同名工具调用次数 > 1 的项，按次数降序、名字升序。"""
    return [
        {"name": name, "count": int(count)}
        for name, count in sorted(
            (counts or {}).items(), key=lambda item: (-int(item[1]), str(item[0]))
        )
        if int(count) > 1
    ]


def repeated_tools_from_pairs(pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts = Counter(str(pair.get("name") or "") for pair in pairs)
    counts.pop("", None)
    return repeated_tool_counts(counts)


def _is_anchor_section(key: str, chars: int) -> bool:
    """去重后压缩段（配置未变/清单未变锚点）没有单独结构字段，按段键+字数判定。"""
    return key in {"current_config", "unclosed_actions"} and 0 < chars <= 320


def _turn_key(row: Any) -> str:
    run_id = getattr(row, "run_id", None)
    if run_id is not None:
        return f"run:{run_id}"
    return f"session:{getattr(row, 'session_id', '')}"


def _row_order(row: Any) -> tuple[datetime, int]:
    return (
        getattr(row, "ingested_at", None) or datetime.min,
        int(getattr(row, "id", 0) or 0),
    )


def _variant_brief(row: Any) -> dict[str, Any]:
    return {
        "prompt_id": getattr(row, "id", None),
        "variant": getattr(row, "variant", ""),
        "attempt": int(getattr(row, "attempt", 0) or 0),
        "used": bool(getattr(row, "used", False)),
        "content_chars": int(getattr(row, "content_chars", 0) or 0),
        "truncated": bool(getattr(row, "truncated", False)),
        "system_channel": getattr(row, "system_channel", None),
        "system_chars": getattr(row, "system_chars", None),
        "section_count": len(getattr(row, "sections", None) or []),
    }


def turn_items(
    rows: list[Any],
    runs: dict[int, Any] | None = None,
    tool_counts: dict[str, int] | None = None,
    tool_name_counts: dict[str, dict[str, int]] | None = None,
) -> list[dict[str, Any]]:
    """把一个会话的 prompt 行按「轮」分组（倒序，最近一轮在前）。

    `used` 是唯一事实：同一轮里 `full used=false` + `resume used=true` 是续用轮，
    实际发送的是 resume；未发送的 full 只出现在 `variants` 并计入 `unused_full`。
    重试（attempt>0）会让同一轮出现多个 used=true，取最后一条作为「本轮展示用的实际发送」，
    但 `variants` 保留全部 attempt。
    """
    runs = runs or {}
    tool_counts = tool_counts or {}
    tool_name_counts = tool_name_counts or {}
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        grouped.setdefault(_turn_key(row), []).append(row)

    turns: list[dict[str, Any]] = []
    for group in grouped.values():
        ordered = sorted(group, key=_row_order)
        used_rows = [row for row in ordered if bool(getattr(row, "used", False))]
        base = used_rows[-1] if used_rows else ordered[-1]
        run = runs.get(getattr(base, "run_id", None))
        batch_id = str(getattr(base, "batch_id", "") or "")
        info = getattr(base, "session_info", None) or {}
        turns.append(
            {
                "run_id": getattr(base, "run_id", None),
                "session_id": getattr(base, "session_id", ""),
                "batch_id": batch_id,
                "at": to_beijing_iso(getattr(base, "ingested_at", None)),
                "origin": getattr(base, "origin", ""),
                "access": getattr(base, "access", ""),
                "state": getattr(run, "state", None),
                "outcome": getattr(run, "outcome", None),
                "failure_reason": getattr(run, "failure_reason", None),
                "started_at": to_beijing_iso(getattr(run, "started_at", None)),
                "ended_at": to_beijing_iso(getattr(run, "ended_at", None)),
                "used": _variant_brief(base) if used_rows else None,
                "variants": [_variant_brief(row) for row in ordered],
                "unused_full": sum(
                    1
                    for row in ordered
                    if getattr(row, "variant", "") == "full"
                    and not bool(getattr(row, "used", False))
                ),
                "verdict": info.get("verdict") or None,
                "session_action": info.get("session_action") or None,
                "resume_supported": info.get("resume_supported", None),
                "resume_method": info.get("resume_method") or None,
                "native_memory": info.get("native_memory", None),
                "total_tokens": info.get("total_tokens"),
                "usage": (run_payload(run) or {}).get("tokens"),
                "load_failed": bool(info.get("load_failed")),
                # 软配置每轮重算的版本与续用/重建判定：Admin 靠它解释「为什么这轮换/没换会话」
                "config_version": info.get("config_version") or "",
                "session_decision": info.get("session_decision") or {},
                "tool_calls": tool_counts.get(batch_id),
                "repeated_tools": repeated_tool_counts(tool_name_counts.get(batch_id)),
            }
        )
    turns.sort(
        key=lambda item: (
            item["at"] or "",
            int((item.get("used") or {}).get("prompt_id") or 0),
        ),
        reverse=True,
    )
    return turns


# ---------------------------------------------------------------- prompt 分段


def _section_text(row: Any, section: dict[str, Any]) -> str:
    content = getattr(row, "content", "") or ""
    start, end = section.get("start"), section.get("end")
    if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(content):
        return content[start:end]
    return ""


def _sections(row: Any, *, include_content: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in getattr(row, "sections", None) or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "")
        start, end = raw.get("start"), raw.get("end")
        chars = end - start if isinstance(start, int) and isinstance(end, int) else 0
        item: dict[str, Any] = {
            "key": key,
            "title": raw.get("title", ""),
            "source": raw.get("source", ""),
            "start": start,
            "end": end,
            "chars": max(0, chars),
            "truncated": bool(raw.get("truncated")),
            "segment": "static" if key in STATIC_SECTION_KEYS else "dynamic",
            "anchor": _is_anchor_section(key, max(0, chars)),
        }
        if include_content:
            text = _section_text(row, raw)
            item["text"] = text[:MAX_HARD_TEXT_CHARS]
            item["truncated"] = item["truncated"] or len(text) > MAX_HARD_TEXT_CHARS
        out.append(item)
    return out


def prompt_context(row: Any, *, include_content: bool) -> dict[str, Any]:
    """一轮里的一个 prompt 变体。`used=false` 的 full 备选也走这里，但 `sent=false`。"""
    sections = _sections(row, include_content=include_content)
    brief = list_item(row)
    out: dict[str, Any] = {
        **brief,
        # `sent` 与 `used` 同值：前端用 sent 判断「这列是实际发送还是备选」，
        # 用 used 对应库里的原字段；两个都给，避免前端自己解释。
        "sent": bool(getattr(row, "used", False)),
        "sections": sections,
        "segment_totals": {
            "static_chars": sum(item["chars"] for item in sections if item["segment"] == "static"),
            "dynamic_chars": sum(
                item["chars"] for item in sections if item["segment"] == "dynamic"
            ),
            "static_sections": sum(1 for item in sections if item["segment"] == "static"),
            "dynamic_sections": sum(1 for item in sections if item["segment"] == "dynamic"),
        },
    }
    if include_content:
        content = getattr(row, "content", "") or ""
        out["content"] = content[:MAX_HARD_TEXT_CHARS]
        out["content_truncated"] = len(content) > MAX_HARD_TEXT_CHARS
    return out


# ---------------------------------------------------------------- 消息 / 事件


def prompt_section(row: Any, index: int) -> dict[str, Any]:
    """按段返回正文；区间在 Python 按 Unicode 码点切片，避免浏览器 UTF-16 偏移。"""
    sections = _sections(row, include_content=True)
    if index < 0 or index >= len(sections):
        raise NotFound("分段不存在")
    return sections[index]


def message_item(row: Any, *, include_content: bool) -> dict[str, Any]:
    content = getattr(row, "content", "") or ""
    limit = MAX_HARD_TEXT_CHARS if include_content else MAX_MESSAGE_PREVIEW_CHARS
    shown = content[:limit]
    out: dict[str, Any] = {
        "id": getattr(row, "id", None),
        "role": getattr(row, "role", ""),
        "chars": len(content),
        "content": shown,
        "truncated": len(shown) < len(content),
        "created_at": to_beijing_iso(getattr(row, "created_at", None)),
        "recalled": bool(getattr(row, "recalled_at", None)),
        "recalled_reason": getattr(row, "recalled_reason", None),
    }
    meta = getattr(row, "meta", None) or {}
    if include_content:
        out["meta"] = meta
    else:
        out["meta_keys"] = sorted(meta) if isinstance(meta, dict) else []
    return out


def call_id_of(payload: dict[str, Any]) -> str:
    for key in ("call_id", "tool_call_id", "tool_use_id"):
        value = payload.get(key)
        if value:
            return str(value)
    return ""


def _clip_text(text: str, *, include_content: bool) -> tuple[str, bool]:
    limit = MAX_HARD_TEXT_CHARS if include_content else MAX_TEXT_PREVIEW_CHARS
    return text[:limit], len(text) > limit


def _clip_json(value: Any, *, include_content: bool) -> tuple[Any, bool]:
    """工具入参等 JSON 字段：默认给序列化后的前 N 字符，说明被截断。"""
    if value is None:
        return None, False
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    limit = MAX_HARD_TEXT_CHARS if include_content else MAX_TOOL_INPUT_PREVIEW_CHARS
    if len(text) <= limit:
        return value, False
    return text[:limit], True


def pair_tool_events(events: list[Any], *, include_content: bool) -> list[dict[str, Any]]:
    """`tool_call` + `tool_result` 按 call_id 配对；缺结果/缺调用都保留成一条，不丢。"""
    pairs: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for event in events:
        payload = getattr(event, "payload", None) or {}
        kind = getattr(event, "kind", "")
        call_id = call_id_of(payload) or f"event:{getattr(event, 'id', '')}"
        pair = pairs.get(call_id)
        if pair is None:
            pair = {
                "call_id": call_id,
                "name": "",
                "title": "",
                "provider": "",
                "status": "pending",
                "input": None,
                "input_truncated": False,
                "started_at": to_beijing_iso(getattr(event, "created_at", None)),
                "ended_at": None,
                "duration_ms": None,
                "result": None,
                "events": 0,
            }
            pairs[call_id] = pair
            order.append(call_id)
        pair["events"] += 1
        if kind == "tool_call":
            pair["name"] = str(payload.get("name") or pair["name"])
            pair["title"] = str(payload.get("title") or pair["title"])
            pair["provider"] = str(payload.get("provider") or pair["provider"])
            pair["status"] = str(payload.get("status") or pair["status"])
            if payload.get("input") is not None:
                clipped, truncated = _clip_json(
                    payload.get("input"), include_content=include_content
                )
                pair["input"] = clipped
                pair["input_truncated"] = truncated
            _set_duration(pair, getattr(event, "created_at", None))
        elif kind == "tool_result":
            content = str(payload.get("content") or "")
            shown, truncated = _clip_text(content, include_content=include_content)
            pair["result"] = {
                "status": str(payload.get("status") or ""),
                "chars": len(content),
                "content": shown,
                "truncated": bool(payload.get("truncated")) or truncated,
                "bytes": payload.get("bytes"),
                "unreported": bool(payload.get("unreported")),
            }
            pair["status"] = str(payload.get("status") or pair["status"])
            pair["ended_at"] = to_beijing_iso(getattr(event, "created_at", None))
            _set_duration(pair, getattr(event, "created_at", None))
    return [pairs[call_id] for call_id in order]


def _set_duration(pair: dict[str, Any], at: Any) -> None:
    if at is None or pair.get("started_at") is None:
        return
    try:
        started = datetime.fromisoformat(str(pair["started_at"]))
        ended = to_utc(at)
    except ValueError:
        return
    pair["duration_ms"] = int((ended - started).total_seconds() * 1000)


def tool_payload(
    events: list[Any],
    *,
    include_content: bool,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    pairs = pair_tool_events(events, include_content=include_content)
    return page_fact(
        {"items": pairs},
        key="items",
        page=page,
        page_size=page_size,
    )


#: 事件 payload 里承载正文的键：`content`/`text` 提升到 `event_item.content`，
#: 其余（listener 对 thinking/delta 事件用的键）跟着预览闸走——否则「默认 600
#: 字符摘要」会被 payload 里 4000 字的原文整段绕过去。
_PAYLOAD_TEXT_KEYS = ("thinking", "delta")


def _sanitize_payload(payload: dict[str, Any], *, include_content: bool) -> dict[str, Any]:
    """事件 payload 去掉正文（正文由单独的 `content` 字段承载），其余键保留。

    `thinking`/`delta` 也是正文：不带 `include=content` 时只给 600 字符预览，并标
    `<key>_chars` / `<key>_truncated`。
    """
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if key in ("content", "text") and isinstance(value, str):
            # 两个键由 `event_item` 提升为统一的 `content`（见 `_event_text`）。
            continue
        if key in _PAYLOAD_TEXT_KEYS and isinstance(value, str):
            out[f"{key}_chars"] = len(value)
            if include_content:
                shown, truncated = (
                    value[:MAX_HARD_TEXT_CHARS],
                    len(value) > MAX_HARD_TEXT_CHARS,
                )
            else:
                shown, truncated = _clip_text(value, include_content=False)
            out[key] = shown
            if truncated:
                out[f"{key}_truncated"] = True
            continue
        if key == "blocks" and not include_content:
            out["blocks_count"] = len(value or [])
            continue
        out[key] = value
    try:
        text = json.dumps(out, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {"_truncated": True, "keys": sorted(out)}
    if len(text) <= MAX_PAYLOAD_PREVIEW_CHARS:
        return out
    return {
        "_truncated": True,
        "keys": sorted(out),
        "preview": text[:MAX_PAYLOAD_PREVIEW_CHARS],
    }


def _event_text(payload: dict[str, Any]) -> str:
    """事件正文：显式 `content` 优先，其次是 listener 对 `text` 事件用的 `text`。"""
    for key in ("content", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def event_item(event: Any, *, include_content: bool) -> dict[str, Any]:
    payload = getattr(event, "payload", None) or {}
    content = _event_text(payload)
    shown, truncated = _clip_text(content, include_content=include_content)
    return {
        "id": getattr(event, "id", None),
        "batch_id": getattr(event, "batch_id", None),
        "sequence": getattr(event, "sequence", None),
        "kind": getattr(event, "kind", ""),
        "at": to_beijing_iso(getattr(event, "created_at", None)),
        "call_id": call_id_of(payload) or None,
        "name": payload.get("name"),
        "title": payload.get("title"),
        "status": payload.get("status"),
        "chars": len(content),
        "content": shown,
        "content_truncated": truncated,
        "payload": _sanitize_payload(payload, include_content=include_content),
    }


# ---------------------------------------------------------------- 单轮


def run_payload(run: Any) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "id": getattr(run, "id", None),
        "agent_id": getattr(run, "agent_id", None),
        "session_id": getattr(run, "session_id", ""),
        "state": getattr(run, "state", None),
        "outcome": getattr(run, "outcome", None),
        "failure_reason": getattr(run, "failure_reason", None),
        "origin": getattr(run, "origin", None),
        "access": getattr(run, "access", None),
        "started_at": to_beijing_iso(getattr(run, "started_at", None)),
        "ended_at": to_beijing_iso(getattr(run, "ended_at", None)),
        "tokens": {
            "used": getattr(run, "token_used", None),
            "measured": getattr(run, "token_measured", None),
            "input": getattr(run, "token_input", None),
            "output": getattr(run, "token_output", None),
            "cache_read": getattr(run, "token_cache_read", None),
            "cache_write": getattr(run, "token_cache_write", None),
            "billed": getattr(run, "token_billed", None),
            "live": getattr(run, "token_live", None),
            "usage_source": getattr(run, "usage_source", None),
            # ACP 实报上下文窗口（used/size + 来源 + 观测时间）；None = 未提供
            "context_used": getattr(run, "context_used", None),
            "context_size": getattr(run, "context_size", None),
            "context_source": getattr(run, "context_source", None),
            "context_updated_at": to_beijing_iso(getattr(run, "context_updated_at", None)),
        },
    }


def run_context_payload(
    *,
    run: Any,
    prompts: list[Any],
    messages: list[Any],
    events: list[Any],
    kind_counts: dict[str, int],
    include_content: bool,
    tool_page: int,
    tool_page_size: int,
) -> dict[str, Any]:
    """单轮完整上下文：实际发送与未发送备选分开，大字段默认摘要。"""
    sent = [row for row in prompts if bool(getattr(row, "used", False))]
    alternates = [row for row in prompts if not bool(getattr(row, "used", False))]
    batch_ids = sorted({str(getattr(row, "batch_id", "") or "") for row in prompts} - {""})
    user_messages = [row for row in messages if getattr(row, "role", "") == "user"]
    assistant_messages = [row for row in messages if getattr(row, "role", "") == "agent"]

    pairs = pair_tool_events(events, include_content=False)
    gaps: list[str] = []
    if not sent:
        gaps.append("这一轮没有任何 `used=true` 的 prompt 快照，无法判断实际发送的是哪个变体")
    if not any(getattr(row, "sections", None) for row in prompts):
        gaps.append("这一轮没有分段信息（老 listener 或上报时未分段），只能看整段正文")
    if not user_messages:
        gaps.append("没有用户消息：平台唤醒轮的输入就是 prompt 本身")

    return {
        "run": run_payload(run),
        "batch_ids": batch_ids,
        "sent": [prompt_context(row, include_content=include_content) for row in sent],
        "alternates": [prompt_context(row, include_content=include_content) for row in alternates],
        "messages": {
            "user": [message_item(row, include_content=include_content) for row in user_messages],
            "assistant": [
                message_item(row, include_content=include_content) for row in assistant_messages
            ],
        },
        "repeated_tools": repeated_tools_from_pairs(pairs),
        "tools": tool_payload(
            events,
            include_content=include_content,
            page=tool_page,
            page_size=tool_page_size,
        ),
        "events": {
            "count": sum(kind_counts.values()),
            "by_kind": kind_counts,
        },
        "include_content": include_content,
        "gap": "；".join(gaps) if gaps else None,
    }
