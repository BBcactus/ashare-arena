"""平台侧「话语→动作」台账：抽取、未结提醒、收尾校验、指标。

规则抽取见 `app.agent.domain.verbal_commitment`。本模块只负责持久化与查询，
不调用 LLM、不改写回复。动作条目是**平台提醒与收尾依据**，不替代原业务表：
- `promise` 登记后仍生成 `agent_commitment`（见 `promise_add`）；
- `decision` / `trigger` / `self_directive` 由 agent 用 `action_resolve` 或
  wake_done 明确回写，不会伪造成统计意义上的完成。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.verbal_commitment import (
    VERBAL_REGISTRATION_TOOLS,
    canonical_tool_name,
    extract_utterance_actions,
)
from app.agent.infrastructure.models import AgendaItem, AgentCommitment, AgentUtteranceAction
from app.shared.kernel.time import now_cn, to_cn

_ALLOWED_RESOLUTIONS: dict[str, str] = {
    "registered": "converted",
    "converted": "converted",
    "dismissed": "dismissed",
    "verified": "verified",
    "refuted": "refuted",
}


def _dedup_key(agent_id: UUID, message_id: int | None, kind: str, text: str) -> str:
    raw = f"{agent_id}:{message_id or 0}:{kind}:{' '.join(text.split())[:200]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def _action_dict(row: AgentUtteranceAction) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "text": row.text,
        "status": row.status,
        "source_message_id": row.source_message_id,
        "due_at": row.due_at.isoformat() if row.due_at else None,
        "verify_at": row.verify_at.isoformat() if row.verify_at else None,
        "converted_kind": row.converted_kind,
        "converted_id": row.converted_id,
        "resolution_note": row.resolution_note,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def record_reply_actions(
    session: AsyncSession,
    *,
    agent_id: UUID,
    message_id: int | None,
    text: str,
    tool_names: Iterable[str] = (),
    source_kind: str = "reply",
    meta: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """抽取一条回复/产出里的话语动作；幂等（同一消息同句只写一条）。"""
    if not (text or "").strip():
        return []
    current = now or now_cn()
    normalized_tools = {canonical_tool_name(name) for name in tool_names}
    registered = bool(normalized_tools & VERBAL_REGISTRATION_TOOLS)
    extracted = extract_utterance_actions(text, now=current)
    if not extracted:
        return []
    out: list[dict[str, Any]] = []
    for item in extracted:
        kind = str(item["kind"])
        body = str(item["text"])
        dedup = _dedup_key(agent_id, message_id, kind, body)
        exists = await session.scalar(
            select(AgentUtteranceAction.id).where(
                AgentUtteranceAction.agent_id == agent_id,
                AgentUtteranceAction.dedup_key == dedup,
            )
        )
        if exists is not None:
            continue
        resolved_now = registered and kind == "promise"
        row = AgentUtteranceAction(
            agent_id=agent_id,
            source_message_id=message_id,
            source_kind=source_kind,
            kind=kind,
            text=body,
            status="converted" if resolved_now else "open",
            dedup_key=dedup,
            verify_at=item.get("verify_at")
            if isinstance(item.get("verify_at"), datetime)
            else None,
            converted_kind="registration_tool" if resolved_now else None,
            meta=dict(meta or {}),
            created_at=current,
            updated_at=current,
            resolved_at=current if resolved_now else None,
        )
        session.add(row)
        await session.flush()
        out.append(_action_dict(row))
    return out


def _priority(row: AgentUtteranceAction) -> tuple[int, datetime]:
    # 承诺草稿最优先；其余按创建先后，保证旧承诺不饿死。
    order = {"promise": 0, "trigger": 1, "decision": 2, "self_directive": 3}
    return (order.get(row.kind, 9), row.created_at)


async def open_actions_for_prompt(
    session: AsyncSession, *, agent_id: UUID, limit: int = 12
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (未结动作, 活跃承诺摘要) 供每轮 prompt 的固定提醒段渲染。"""
    rows = list(
        (
            await session.scalars(
                select(AgentUtteranceAction)
                .where(
                    AgentUtteranceAction.agent_id == agent_id,
                    AgentUtteranceAction.status == "open",
                )
                .order_by(AgentUtteranceAction.created_at.desc())
                .limit(60)
            )
        ).all()
    )
    rows.sort(key=_priority)
    actions = [_action_dict(row) for row in rows[:limit]]
    commitments = list(
        (
            await session.scalars(
                select(AgentCommitment)
                .where(
                    AgentCommitment.agent_id == agent_id,
                    AgentCommitment.canceled_at.is_(None),
                    AgentCommitment.superseded_at.is_(None),
                )
                .order_by(AgentCommitment.due_at.asc())
                .limit(5)
            )
        ).all()
    )
    next_due = await _next_due_map(session, agent_id, [item.id for item in commitments])
    commitment_rows = [
        {
            "id": item.id,
            "title": item.title,
            "cadence": item.cadence,
            "due_at": item.due_at.isoformat() if item.due_at else None,
            # 循环承诺的 due_at 是首次触发时间；prompt 展示下一次尚未执行的实例。
            "next_due_at": (
                next_due[item.id].isoformat()
                if next_due.get(item.id) is not None
                else (item.due_at.isoformat() if item.due_at else None)
            ),
        }
        for item in commitments
    ]
    return actions, commitment_rows


async def _next_due_map(
    session: AsyncSession, agent_id: UUID, commitment_ids: Iterable[str]
) -> dict[str, datetime]:
    ids = [item for item in commitment_ids if item]
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(AgendaItem.commitment_id, func.min(AgendaItem.due_at))
            .where(
                AgendaItem.agent_id == agent_id,
                AgendaItem.commitment_id.in_(ids),
                AgendaItem.status.in_(("pending", "due")),
            )
            .group_by(AgendaItem.commitment_id)
        )
    ).all()
    return {str(cid): due for cid, due in rows if cid and due is not None}


def _clip_action_text(value: Any, limit: int = 160) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _display_dt(value: Any) -> str:
    if not value:
        return "未排期"
    text = str(value)
    try:
        return to_cn(datetime.fromisoformat(text)).strftime(
            "%Y-%m-%d %H:%M"
        )
    except ValueError:
        return text


def render_unclosed_actions(
    actions: list[dict[str, Any]], commitments: list[dict[str, Any]] | None = None
) -> str:
    """渲染固定提醒段；没有未结项返回空串（不占行）。"""
    if not actions and not commitments:
        return ""
    lines = [
        "## ⚠️ 未结动作与承诺（平台自动注入，收尾前必须处理）",
        "以下是平台从你之前的回复中抽取、尚未闭环的事项。先逐条处理，再 `wake_done`：",
    ]
    for item in actions:
        kind = item.get("kind")
        if kind == "promise":
            lines.append(
                f"- [承诺草稿 #{item['id']}] {_clip_action_text(item.get('text'))}\n"
                f"  → 登记：`commitment_add`（可核验承诺）或 `promise_add(title=…, due_at=…, promise_id={item['id']})`；"
                f"确实不做则在 `wake_done(promise_resolutions=[{{id:{item['id']}, action:\"dismissed\", note:\"原因\"}}])` 明确关闭。"
            )
        elif kind == "decision":
            lines.append(
                f"- [判断待复核 #{item['id']}] {_clip_action_text(item.get('text'))}（复核时点 {_display_dt(item.get('verify_at')) if item.get('verify_at') else '到期'}）\n"
                f"  → 用 `action_resolve(action_id={item['id']}, status=\"verified\"|\"refuted\", note=\"证据\")` 回写。"
            )
        else:
            lines.append(
                f"- [未结动作 #{item['id']}·{kind}] {_clip_action_text(item.get('text'))}\n"
                f"  → 已执行/已转承诺/不适用：用 `action_resolve(action_id={item['id']}, status=…)` 回写。"
            )
    for item in commitments or []:
        lines.append(
            f"- [活跃承诺 {item.get('id')}] {item.get('title')}（{item.get('cadence')}，"
            f"下一次 {_display_dt(item.get('next_due_at') or item.get('due_at'))}）"
        )
    lines.append(
        "注意：有未结承诺草稿时，`wake_done` 会被平台以 `wake.unclosed_promises` 拦下，"
        "直到你登记或明确 dismissed；不要用空 `summary` 假装处理。"
    )
    return "\n".join(lines)


def render_unclosed_actions_anchor(
    actions: list[dict[str, Any]], commitments: list[dict[str, Any]] | None = None
) -> str:
    """清单未变时的压缩锚点：保留标题/计数/入口，不重复整段条目正文。

    续用会话里上下文早已有上一份完整清单；同哈希只发这一段（约 200 字），
    内容一旦新增/状态变化（哈希变化）调用方会重新发完整清单。
    """
    if not actions and not commitments:
        return ""
    parts: list[str] = []
    if actions:
        by_kind: dict[str, int] = {}
        for item in actions:
            kind = str(item.get("kind") or "action")
            by_kind[kind] = by_kind.get(kind, 0) + 1
        detail = "、".join(f"{kind} {count}" for kind, count in sorted(by_kind.items()))
        parts.append(f"未结动作 {len(actions)} 条（{detail}）")
    if commitments:
        parts.append(f"活跃承诺 {len(commitments)} 条")
    return "\n".join(
        [
            "## ⚠️ 未结动作与承诺（平台自动注入，收尾前必须处理）",
            f"- 清单未变：{'；'.join(parts)}。完整条目与操作指引已在本会话早前给出，不重复列出。",
            "- 收尾前仍须逐条处理；记不清时用 `action_metrics_get` / `commitment_list` 查看。",
            "- 有未结承诺草稿时，`wake_done` 仍会被平台以 `wake.unclosed_promises` 拦下。",
        ]
    )


def _as_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    if hasattr(item, "model_dump"):
        return item.model_dump()
    return {
        key: getattr(item, key, None)
        for key in ("id", "action", "status", "note", "commitment_id")
    }


async def resolve_actions(
    session: AsyncSession,
    *,
    agent_id: UUID,
    resolutions: Iterable[Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """按 agent 明确回执更新条目状态；只允许处理本 agent 的 open 行。"""
    current = now or now_cn()
    updated: list[int] = []
    rejected: list[dict[str, Any]] = []
    for raw in resolutions:
        item = _as_dict(raw)
        try:
            action_id = int(item.get("id"))
        except (TypeError, ValueError):
            rejected.append({"id": item.get("id"), "reason": "invalid_id"})
            continue
        action = str(item.get("action") or item.get("status") or "").strip()
        status = _ALLOWED_RESOLUTIONS.get(action)
        if status is None:
            rejected.append({"id": action_id, "reason": "invalid_action"})
            continue
        row = await session.scalar(
            select(AgentUtteranceAction).where(
                AgentUtteranceAction.id == action_id,
                AgentUtteranceAction.agent_id == agent_id,
                AgentUtteranceAction.status == "open",
            )
        )
        if row is None:
            rejected.append({"id": action_id, "reason": "not_open_or_not_found"})
            continue
        row.status = status
        row.resolution_note = str(item.get("note") or "")[:500]
        if item.get("commitment_id"):
            row.converted_kind = "commitment"
            row.converted_id = str(item["commitment_id"])[:128]
        elif status == "converted":
            row.converted_kind = "promise"
        row.resolved_at = current
        row.updated_at = current
        updated.append(action_id)
    await session.flush()
    return {"updated_ids": updated, "count": len(updated), "rejected": rejected}


async def pending_unclosed_promises(
    session: AsyncSession,
    *,
    agent_id: UUID,
    now: datetime | None = None,
    grace_seconds: int = 3,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """返回早于 grace 仍未关闭的承诺草稿（wake_done 收尾阻塞依据）。"""
    current = now or now_cn()
    cutoff = current - timedelta(seconds=max(0, grace_seconds))
    rows = list(
        (
            await session.scalars(
                select(AgentUtteranceAction)
                .where(
                    AgentUtteranceAction.agent_id == agent_id,
                    AgentUtteranceAction.kind == "promise",
                    AgentUtteranceAction.status == "open",
                    AgentUtteranceAction.created_at <= cutoff,
                )
                .order_by(AgentUtteranceAction.created_at.asc())
                .limit(limit)
            )
        ).all()
    )
    return [
        {
            "id": row.id,
            "text": row.text,
            "source_message_id": row.source_message_id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


async def open_promise_action_exists(
    session: AsyncSession, *, agent_id: UUID, action_id: int
) -> bool:
    """校验 promise_id 指向本 agent 的 open 承诺草稿；不存在或非承诺返回 False。"""
    hit = await session.scalar(
        select(AgentUtteranceAction.id).where(
            AgentUtteranceAction.id == action_id,
            AgentUtteranceAction.agent_id == agent_id,
            AgentUtteranceAction.kind == "promise",
            AgentUtteranceAction.status == "open",
        )
    )
    return hit is not None


async def link_promise_action(
    session: AsyncSession,
    *,
    agent_id: UUID,
    action_id: int | None,
    commitment_id: str,
    now: datetime | None = None,
) -> bool:
    """promise_add 生成承诺后，把对应草稿标成 converted 并记录关联。"""
    if action_id is None:
        return False
    current = now or now_cn()
    row = await session.scalar(
        select(AgentUtteranceAction).where(
            AgentUtteranceAction.id == action_id,
            AgentUtteranceAction.agent_id == agent_id,
            AgentUtteranceAction.status == "open",
        )
    )
    if row is None:
        return False
    row.status = "converted"
    row.converted_kind = "commitment"
    row.converted_id = commitment_id
    row.resolved_at = current
    row.updated_at = current
    await session.flush()
    return True


async def action_metrics(session: AsyncSession, *, agent_id: UUID) -> dict[str, Any]:
    """闭环率等可审计指标（按 kind/status 聚合，不隐瞒未结）。"""
    rows = list(
        (
            await session.scalars(
                select(AgentUtteranceAction).where(
                    AgentUtteranceAction.agent_id == agent_id
                )
            )
        ).all()
    )
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for row in rows:
        by_kind[row.kind] = by_kind.get(row.kind, 0) + 1
        by_status[row.status] = by_status.get(row.status, 0) + 1
    total = len(rows)
    resolved = sum(
        value for key, value in by_status.items() if key != "open"
    )
    commitments = list(
        (
            await session.scalars(
                select(AgentCommitment).where(AgentCommitment.agent_id == agent_id)
            )
        ).all()
    )
    active = [c for c in commitments if c.canceled_at is None and c.superseded_at is None]
    now = now_cn()
    # 逾期按「未完成的具体一次」判定：循环承诺的 due_at 是首次触发时间，
    # 不能用它判逾期；以 agenda_item 里 pending/due 且已过期的实例为准。
    active_ids = [c.id for c in active]
    overdue_ids: set[str] = set()
    if active_ids:
        overdue_ids = set(
            (
                await session.scalars(
                    select(AgendaItem.commitment_id)
                    .where(
                        AgendaItem.agent_id == agent_id,
                        AgendaItem.commitment_id.in_(active_ids),
                        AgendaItem.status.in_(("pending", "due")),
                        AgendaItem.due_at < now,
                    )
                    .distinct()
                )
            ).all()
        )
    overdue = [c for c in active if c.id in overdue_ids]
    next_due_map = await _next_due_map(session, agent_id, active_ids)
    next_commitment_due = min(next_due_map.values()) if next_due_map else None
    open_promises = sum(
        1 for row in rows if row.kind == "promise" and row.status == "open"
    )
    return {
        "total_actions": total,
        "by_kind": by_kind,
        "by_status": by_status,
        "resolved": resolved,
        "open": by_status.get("open", 0),
        "open_promises": open_promises,
        "resolution_rate": round(resolved / total, 4) if total else 0.0,
        "commitments_total": len(commitments),
        "commitments_active": len(active),
        "commitments_overdue": len(overdue),
        "commitments_next_due_at": (
            next_commitment_due.isoformat() if next_commitment_due else None
        ),
        "commitments_overdue_ids": [c.id for c in overdue],
        "closed_loop_rate": round(
            (resolved / total) if total else 1.0, 4
        ),
    }
