"""读侧：prompt 列表 / 详情 / 两轮 diff / 会话时间线（`docs/prompt-management.md` §9）。

纯读，无写接口。权限在路由层（`require_admin("agent:prompt:read")`）硬校验；这里只负责
把 ORM 行变成前端契约需要的形状，并把「老 listener 没上报」与「上报失败」区分开。
"""
from __future__ import annotations

import difflib
from typing import Any

from app.agent.domain.context_cleanup import PURGED_AT_KEY
from app.agent.infrastructure.models import RunPrompt
from app.shared.events.infrastructure.models import RunRecord
from app.shared.kernel.time import to_beijing_iso

#: diff 文本上限（文档 §9.3）：超长 prompt 的 diff 可能几 MB，前端也不需要全量
MAX_DIFF_CHARS = 200_000


def _prompt_brief(row: RunPrompt) -> dict[str, Any]:
    # 清理时间存在 `session` JSONB 的保留键里（不新加列，见 domain/context_cleanup.py）。
    # 读侧提成顶层 `purged_at`，`session` 仍是 listener 上报的原样快照，不混入运维标记。
    session_info = dict(row.session_info or {})
    purged_at = session_info.pop(PURGED_AT_KEY, None)
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "run_id": row.run_id,
        "session_id": row.session_id,
        "batch_id": row.batch_id,
        "variant": row.variant,
        "attempt": row.attempt,
        "used": row.used,
        "fallback": row.fallback,
        "rotated": row.rotated,
        "transport": row.transport,
        "cli": row.cli,
        "listener_version": row.listener_version,
        "origin": row.origin,
        "access": row.access,
        "trigger_event_id": row.trigger_event_id,
        "content_chars": row.content_chars,
        "content_sha256": row.content_sha256,
        "truncated": row.truncated,
        "section_count": len(row.sections or []),
        "has_sections": bool(row.sections),
        # 静态段通道（item 227）：NULL = 老 listener 没上报，前端要区分「没记录」和 inline
        "system_channel": row.system_channel,
        "system_chars": row.system_chars,
        # 本轮实际用的 CLI 会话 id（item 243 S1b）：NULL = 本轮没有会话或老 listener
        # 不上报——两种都不可知，读侧显示「未分组」，不拿 8 位 prefix 编一个。
        "context_session_id": row.context_session_id,
        "reported_at": to_beijing_iso(row.reported_at),
        "ingested_at": to_beijing_iso(row.ingested_at),
        #: 正文被保留期清理掉的时间（item 243 S5）；null = 还没清 / 不在保留期外
        "purged_at": purged_at,
        "session": session_info,
    }


def list_item(row: RunPrompt) -> dict[str, Any]:
    """列表项**不带正文**（文档 §9.2）：正文只在详情里按次读、按次审计。"""
    return _prompt_brief(row)


def detail_item(row: RunPrompt) -> dict[str, Any]:
    content = row.content or ""
    sections: list[dict[str, Any]] = []
    for raw in row.sections or []:
        if not isinstance(raw, dict):
            continue
        start = raw.get("start")
        end = raw.get("end")
        text = ""
        if (
            isinstance(start, int)
            and isinstance(end, int)
            and 0 <= start < end <= len(content)
        ):
            text = content[start:end]
        sections.append(
            {
                "key": raw.get("key", ""),
                "title": raw.get("title", ""),
                "source": raw.get("source", ""),
                "start": start,
                "end": end,
                "truncated": bool(raw.get("truncated")),
                "text": text,
            }
        )
    return {
        **_prompt_brief(row),
        "content": content,
        "sections": sections,
        #: 空数组有两种含义：老 listener/上报时没分段，或分段校验失败被丢弃。
        #: 响应里给出 `sections_ok` 无法事后区分，所以前端只在 `has_sections=false`
        #: 时显示「无分段」徽章，不猜原因。
        "sections_reported": bool(row.sections),
    }


def _section_slice(row: RunPrompt, section: dict[str, Any]) -> str:
    content = row.content or ""
    start, end = section.get("start"), section.get("end")
    if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(content):
        return content[start:end]
    return ""


def diff_sections(left: RunPrompt, right: RunPrompt) -> list[dict[str, Any]]:
    """按 `key` 对齐（不按顺序）：全量 vs 续用时缺段标 `missing`，不标 `removed`。"""
    left_map = {
        str(item.get("key")): item
        for item in (left.sections or [])
        if isinstance(item, dict) and item.get("key")
    }
    right_map = {
        str(item.get("key")): item
        for item in (right.sections or [])
        if isinstance(item, dict) and item.get("key")
    }
    order = list(left_map)
    order.extend(key for key in right_map if key not in left_map)
    out: list[dict[str, Any]] = []
    for key in order:
        left_section = left_map.get(key)
        right_section = right_map.get(key)
        left_text = _section_slice(left, left_section) if left_section else ""
        right_text = _section_slice(right, right_section) if right_section else ""
        if left_section is None or right_section is None:
            status = "missing"
        elif left_text == right_text:
            status = "same"
        else:
            status = "changed"
        out.append(
            {
                "key": key,
                "status": status,
                "chars_delta": len(right_text) - len(left_text),
            }
        )
    return out


def diff_payload(left: RunPrompt, right: RunPrompt) -> dict[str, Any]:
    diff = "".join(
        difflib.unified_diff(
            (left.content or "").splitlines(keepends=True),
            (right.content or "").splitlines(keepends=True),
            fromfile=f"{left.session_id}#{left.id}",
            tofile=f"{right.session_id}#{right.id}",
        )
    )
    truncated = len(diff) > MAX_DIFF_CHARS
    return {
        "left": {
            "id": left.id,
            "session_id": left.session_id,
            "variant": left.variant,
            "content_chars": left.content_chars,
        },
        "right": {
            "id": right.id,
            "session_id": right.session_id,
            "variant": right.variant,
            "content_chars": right.content_chars,
        },
        "sections": diff_sections(left, right),
        "diff": diff[:MAX_DIFF_CHARS],
        "truncated": truncated,
    }


def _command_action(audit: Any) -> str:
    action = str(getattr(audit, "action", "") or "")
    return action.rsplit(".", 1)[-1]


def sessions_payload(
    runs: list[RunRecord],
    prompts: list[RunPrompt],
    audits: list[Any],
    *,
    listener: tuple[str, list[str]],
) -> list[dict[str, Any]]:
    """每轮一行：有没有快照、用了哪个变体、是不是新会话、期间有没有 /new /resume。"""
    by_session: dict[str, list[RunPrompt]] = {}
    by_run: dict[int, list[RunPrompt]] = {}
    for row in prompts:
        by_session.setdefault(row.session_id, []).append(row)
        if row.run_id is not None:
            by_run.setdefault(row.run_id, []).append(row)
    commands_by_session: dict[str, list[dict[str, Any]]] = {}
    for audit in audits:
        detail = getattr(audit, "detail", None) or {}
        session_id = str(detail.get("session_id") or "")
        if not session_id:
            continue
        commands_by_session.setdefault(session_id, []).append(
            {
                "action": _command_action(audit),
                "command": str(detail.get("command") or ""),
                "arg": str(detail.get("arg") or ""),
                "at": to_beijing_iso(getattr(audit, "created_at", None)),
            }
        )
    items: list[dict[str, Any]] = []
    for run in runs:
        rows = by_run.get(run.id) or by_session.get(run.session_id) or []
        used = next((row for row in rows if row.used), rows[0] if rows else None)
        session_info = (used.session_info if used else None) or {}
        reuse_hit = bool(session_info.get("reuse_hit"))
        items.append(
            {
                "run_id": run.id,
                "session_id": run.session_id,
                "origin": run.origin,
                "access": run.access,
                "state": run.state,
                "outcome": run.outcome,
                "failure_reason": run.failure_reason,
                "started_at": to_beijing_iso(run.started_at),
                "ended_at": to_beijing_iso(run.ended_at),
                "prompt": {
                    "reported": bool(rows),
                    "count": len(rows),
                    "variants": sorted({row.variant for row in rows}),
                    "used_variant": used.variant if used else "",
                    "prompt_id": used.id if used else None,
                    "has_sections": any(bool(row.sections) for row in rows),
                    "truncated": any(row.truncated for row in rows),
                    "listener_version": used.listener_version if used else "",
                },
                # 新会话 = 这一轮没有复用上一个 CLI 会话（session.prefix 为空，见文档 §8.3）。
                # 老 listener 没上报 session 事实时给 null，不猜。
                "reuse_hit": reuse_hit if used else None,
                "new_session": (not reuse_hit) if used else None,
                "commands": commands_by_session.get(run.session_id, []),
            }
        )
    return items


def listener_payload(listener: tuple[str, list[str]]) -> dict[str, Any]:
    """读侧空态用：旧版 listener（无 `prompt_audit`）vs 有上报能力但本轮没数据。"""
    version, capabilities = listener
    return {
        "version": version,
        "capabilities": capabilities,
        "can_report_prompts": "prompt_audit" in capabilities,
    }
