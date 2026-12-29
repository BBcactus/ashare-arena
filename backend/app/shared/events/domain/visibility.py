"""事件可见性：读事件流时，一个 agent 只该看到「与自己有关」的事件。

与 `application/publish.py` 的主角收敛是同一口径的两侧——投递侧决定「唤醒谁」，
读取侧决定「读得到什么」。若只收敛投递不收敛读取，listener 的「最近事件」段仍会
把别人的事件（如 agent 71 的 `agent.deleted`）拼进 agent 3 的 prompt。

规则（保守原则：拿不准就隐藏明确属于别人的事件，公共事件照常返回）：

- `subject_type == "agent"` 且 `subject_id` 不是自己 → 隐藏；
- `payload.agent_id` 存在且不是自己 → 隐藏；
- `subject_type == "room"` 且自己不是该房间成员 → 隐藏（item 92 P2-2）。
  房间事件（`room.message` / `room.mention` / `room.digest`）的 payload 带聊天
  全文，且只有 `room_id`、没有 `agent_id`；不按成员判定的话任何 agent 都能读到
  别人房间的内容。房间成员集由调用方查好传进来（`room_ids`），**没传 = 当没房**
  （fail-closed：宁可少给，不可跨房泄漏）；
- 其余（市场 / 交易 / 风控等公共事件）照常返回。

这里只做纯判定，SQL 侧的等价条件在 `infrastructure/sql_store.py`（分页要在库里过滤，
否则别人的事件会占满一页），两者由同一组用例守护。
"""
from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from app.shared.events.domain.models import EventRecord
from app.shared.kernel.uuid_values import optional_uuid


def _names_other_agent(raw: object, agent_id: UUID) -> bool:
    """`payload.agent_id` 是否明确点名了另一个 agent（解析不了的按「别人」处理）。"""
    return optional_uuid(raw) != agent_id


def room_id_of(record: EventRecord) -> int | None:
    """事件属于哪个房间：优先 `payload.room_id`，退回 `subject_id`。

    解析不出正整数返回 `None`（调用方按「不可见」处理——拿不准房间号就不给看）。
    房间 id 在库里是自增正整数（`chat_room.id`）。
    """
    raw = record.payload.get("room_id")
    if raw is None:
        raw = record.subject_id
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def visible_to_agent(
    record: EventRecord,
    agent_id: UUID,
    *,
    room_ids: Iterable[int] | None = None,
) -> bool:
    """这条事件该不该出现在 `agent_id` 的读结果里。

    `payload.agent_id` 是 `null` 等同于「没带」：事件没有主角，照常可见
    （与 SQL 侧 `payload->>'agent_id' is null` 同口径）。

    `room_ids` 是读者所在房间的 id 集合；房间事件只对成员可见。传 `None` 表示
    调用方没有成员信息，按「不在任何房间」处理（fail-closed）。
    """
    if record.subject_type == "agent" and record.subject_id != str(agent_id):
        return False
    raw = record.payload.get("agent_id")
    if raw is not None and _names_other_agent(raw, agent_id):
        return False
    if record.subject_type == "room":
        room_id = room_id_of(record)
        if room_id is None:
            return False
        return room_ids is not None and room_id in room_ids
    return True
