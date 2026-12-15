"""事件投递授权：谁能把事件投给哪个 agent（审计 P1 跨租户投递）。

威胁模型（2026-12-15 复现）：任一 agent 用自己的 apikey 调通用 `POST /api/v1/events`，
把 `agent.task_assigned` / `agent.self_trigger` 的 `payload.agent_id` 指向别人的 agent，
就能把自己的内容写进对方上下文并把它唤醒——跨租户写入 + 提示注入面。

判定只依赖两样东西：

- **来源**：由凭证推导的 origin（agent:{id} / human:owner:main / rule / scheduler / …），
  外部通道不允许自报 origin，所以进程内拿到的 origin 是可信的；
- **牵涉的 agent**：payload 的 `agent_id` / `target_agent_id`（投递收敛/定向用的键）
  再并上 `subject_type=agent` 的 `subject_id`（读取侧可见性的判据）——只写 payload
  不写 subject 也挡不住「payload 写自己、subject 写受害者」的读注入。

允许范围：

1. 目标就是来源 agent 自己（自建触发、回复、配置申请）；
2. 同一 owner 的 agent（`agent.owner_user_id` 相同；平台公共 agent 两边都是 NULL 也算同一方）；
3. 同一房间成员（`chat_room_member` 里来源与目标都在同一个未解散房间）；
4. owner key / 服务间 token / 进程内 rule·scheduler·trading·system 等受信来源不受限。

agent 来源的**唤醒**事件必须显式写 payload 目标（`agent_id` 或 `target_agent_id`），
缺目标直接 403——不能退化成广播。`agent.self_trigger` 额外收紧：只允许目标是自己，
且没写目标时由发布层补 `payload.agent_id = 自己`。

**读侧锚点**（对抗评审 P1）：投递收敛不等于读侧收敛。`visibility.visible_to_agent`
只按 `subject_type=agent` / `payload.agent_id` / 房间成员三个条件过滤，公共 subject
（如 `stock`）且 payload 不带 `agent_id` 的事件会出现在所有租户的事件流里，即使它
没唤醒任何人。因此 agent 来源的事件必须二选一：

- 带 `payload.agent_id`（读侧按它隐藏给其他 agent）；或
- `subject_type=room`，且发布者与所有牵涉 agent 都是该房间成员（读侧按成员过滤）。

判定发生在 `PublishEvent.execute` **落库与入队之前**：拒绝不会留下 event / wake_queue 行。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from uuid import UUID

from app.shared.events.domain.catalog import SELF_TRIGGER_TYPE
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import DeliveryScopePort
from app.shared.kernel.errors import Forbidden
from app.shared.kernel.uuid_values import optional_uuid

CODE_DELIVERY_FORBIDDEN = "event.delivery_forbidden"


@dataclass(frozen=True, slots=True)
class DeliveryActor:
    """发布事件的调用方。`agent` 才受投递范围约束；owner/服务是受信面。"""

    kind: str
    agent_id: UUID | None = None


def actor_from_origin(origin: str) -> DeliveryActor:
    """进程内事件来源 → 调用方身份。

    外部 `POST /events` 的 origin 由凭证推导（见 `identity/api/deps.py`），因此
    `agent:{uuid}` 可以当身份用。解析不出 UUID 的 agent origin（历史测试里的 `agent:1`）
    按受信内部来源处理：它只可能来自进程内调用，外部通道永远写的是完整 UUID。
    """
    prefix = "agent:"
    if origin.startswith(prefix):
        agent_id = optional_uuid(origin[len(prefix):])
        if agent_id is not None:
            return DeliveryActor(kind="agent", agent_id=agent_id)
    return DeliveryActor(kind="service")


def payload_target_ids(event: NewEvent) -> set[UUID]:
    """事件显式点名的投递目标（`payload.agent_id` 与 `payload.target_agent_id`）。

    投递匹配只按这两个键定向/收敛，所以「唤醒谁」的判定以它们为准。`subject` 不算
    投递目标——但它是**读取侧**的可见性键（`visibility.py`），因此另外并入
    `involved_agent_ids` 参与授权，避免「subject 写受害者、payload 写自己」的读注入。
    """
    targets: set[UUID] = set()
    for key in ("agent_id", "target_agent_id"):
        value = optional_uuid(event.payload.get(key))
        if value is not None:
            targets.add(value)
    return targets


def involved_agent_ids(event: NewEvent) -> set[UUID]:
    """事件牵涉的 agent：投递目标 + `subject_type=agent` 的 subject。

    subject 是读侧可见性的判据（`subject_type='agent'` 且不是读者 → 隐藏），所以
    「写进别人上下文」不一定需要唤醒：payload 只写自己、subject 写受害者时，投递会
    收敛到自己，但受害者读事件流仍会看到。授权必须把两边都算上。
    """
    involved = payload_target_ids(event)
    if event.subject_type == "agent":
        subject = optional_uuid(event.subject_id)
        if subject is not None:
            involved.add(subject)
    return involved


#: 房间 id 的数据库列是 BIGINT；解析结果必须落在 `(0, 2^63-1]`，否则成员查询会
#: 在 asyncpg/驱动层抛 `DBAPIError`（int64 越界）或 Python `int()` 抛 `ValueError`
#: （超长数字串），冒泡到 HTTP 就是 500。越界与解析失败一律按授权失败处理。
MAX_ROOM_ID = 2**63 - 1


def _parse_room_id(raw: object) -> int | None:
    """房间 id 归一：只认 `0 < v <= 2^63-1` 的规范正整数（`int` 或纯数字字符串）。

    字符串必须是规范十进制（无前导零、无 `+`/空白）。`subject_id` 会被 SQL 按原文
    过滤，`"007"` 这类别名即使解析成 7 也查不到自己的房间，属于「写入成功但自己
    不可见」；这里直接按非法输入拒绝，让客户端改用 `str(id)` 的规范形态。
    解析失败（布尔、浮点、科学计数、负数、空串、超长数字串、int64 越界、前导零/
    正号）返回 None，由调用方转成 403；这里不抛异常，避免把输入问题冒泡成 500。
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 < raw <= MAX_ROOM_ID else None
    if isinstance(raw, str) and raw.isdigit():
        # BIGINT 最大 19 位；先看长度，5000 位数字串不进 `int()`（Python 3.11+
        # 超过 4300 位会直接 ValueError，且大整数转换本身是 CPU 放大面）。
        if len(raw) > 19:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if str(value) != raw:
            # 前导零等非规范写法：SQL 按 subject_id 原文过滤，放行会成为孤儿事件。
            return None
        return value if 0 < value <= MAX_ROOM_ID else None
    return None


def _room_id(event: NewEvent) -> int | None:
    """事件属于哪个房间：优先 `payload.room_id`，`subject_type=room` 时退回 subject。

    与读侧 `visibility.room_id_of` 同一口径；解析不出合法房间 id 返回 None（调用方按拒绝处理）。
    """
    raw = event.payload.get("room_id")
    if raw is None and event.subject_type == "room":
        raw = event.subject_id
    return _parse_room_id(raw)


def _ensure_room_subject_consistent(event: NewEvent) -> None:
    """房间事件的两个房间字段必须指向同一个合法房间（对抗评审 P2）。

    `payload.room_id` 是投递授权与 Python 可见性用的键，但 `GET /events` 的 SQL
    房间过滤走 `subject_id`。两者不一致时，事件会以「发送者房间」通过授权、却以
    「受害者房间」占用对方的 SQL 分页，随后在 Python 侧被隐藏——内容看不到，但它
    挤掉了受害者 `limit` 内的事件（实测 20 条可让 `limit=20` 返回 0）。

    - `subject_id` 必须始终是合法房间 id（payload 没写时读侧两端都退回它）；
    - payload 写了 `room_id`（含显式 `null`）时，必须与 `subject_id` 解析成同一个
      合法正整数。解析失败或越界直接 403，不能让 int64 越界值走到成员查询。
    """
    if event.subject_type != "room":
        return
    subject_room = _parse_room_id(event.subject_id)
    if subject_room is None:
        raise Forbidden(
            "房间事件的 subject_id 必须是 64 位正整数房间 id",
            code=CODE_DELIVERY_FORBIDDEN,
            # 不回显原始输入：5000 位数字串会把响应体撑大，也能被用来探测解析行为。
            detail={"reason": "room_subject_invalid"},
        )
    if "room_id" not in event.payload:
        return
    raw = event.payload["room_id"]
    payload_room = _parse_room_id(raw)
    if payload_room is None or payload_room != subject_room:
        raise Forbidden(
            "房间事件的 payload.room_id 必须与 subject_id 指向同一个合法房间："
            "读侧 SQL 按 subject_id 过滤，不一致会占用其他租户的事件分页",
            code=CODE_DELIVERY_FORBIDDEN,
            # 同上：只回固定 reason，不回显 subject_id / payload.room_id 原文。
            detail={"reason": "room_subject_mismatch"},
        )


def self_targeted_event(event: NewEvent, agent_id: UUID) -> NewEvent:
    """`agent.self_trigger` 收敛到来源自己。

    - 显式点名别人 → 403（不能再把自建触发投给他人）；
    - 没写目标 → 补 `payload.agent_id = 自己`，让 `agent.*` 主角收敛生效，
      订阅了 self_trigger 的其他 agent 不会被广播叫醒。
    """
    targets = involved_agent_ids(event)
    foreign = sorted(str(target) for target in targets - {agent_id})
    if foreign:
        raise Forbidden(
            "agent.self_trigger 只能投给自己：payload 的 agent_id / target_agent_id 与 subject 都不能指向其他 agent",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={"type": event.type, "actor_agent_id": str(agent_id), "targets": foreign},
        )
    if optional_uuid(event.payload.get("agent_id")) is None:
        payload = dict(event.payload) | {"agent_id": str(agent_id)}
        return replace(event, payload=payload)
    return event


async def _ensure_room_delivery(
    event: NewEvent,
    source: UUID,
    scope: DeliveryScopePort | None,
    *,
    wake_agents: bool,
) -> None:
    """`subject_type=room` 的事件按房间成员收口。

    读侧（`visibility.visible_to_agent`）对房间事件只按 `chat_room_member` 判定：
    只要事件落进某个房间，该房成员就能读到。因此 agent 来源写房间事件时必须证明
    **发布者与所有牵涉 agent 都是这个房间的成员**，否则等于往别的租户房间注内容。
    """
    room_id = _room_id(event)
    if room_id is None:
        raise Forbidden(
            "agent 发布的房间事件必须能解析出 room_id（payload.room_id 或 subject_id）",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={"type": event.type, "actor_agent_id": str(source)},
        )
    if scope is None:
        raise Forbidden(
            "无法确认房间成员（未装配 DeliveryScopePort），拒绝房间事件",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={"type": event.type, "actor_agent_id": str(source), "room_id": room_id},
        )
    payload_targets = payload_target_ids(event)
    if wake_agents and not payload_targets:
        raise Forbidden(
            "agent 发布的房间唤醒事件必须定向到具体 agent（payload.target_agent_id）",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={"type": event.type, "actor_agent_id": str(source), "room_id": room_id},
        )
    members = await scope.room_member_ids(room_id)
    involved = involved_agent_ids(event)
    denied = sorted(
        str(agent_id) for agent_id in involved if agent_id not in members
    )
    if source not in members or denied:
        raise Forbidden(
            "跨房间投递被拒：发布者与所有牵涉 agent 都必须是该房间成员",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={
                "type": event.type,
                "actor_agent_id": str(source),
                "room_id": room_id,
                "targets": denied,
            },
        )


async def ensure_delivery_authorized(
    event: NewEvent,
    actor: DeliveryActor,
    scope: DeliveryScopePort | None,
    *,
    wake_agents: bool,
) -> None:
    """发布前校验投递范围；不通过抛 `Forbidden`（HTTP 403，code 固定）。

    `wake_agents=False` 的运营事件不会入队，可以不带目标；但 agent 来源的事件仍然
    必须有**读侧可见性锚点**，否则公共 subject 会让它出现在所有租户的 `GET /events`
    里。锚点二选一：`payload.agent_id`（读侧按它隐藏给其他 agent），或
    `subject_type=room`（读侧按房间成员判定，由 `_ensure_room_delivery` 校验成员）。
    """
    # 房间事件先对齐两个房间字段，避免「授权看 payload、SQL 分页看 subject」的错位。
    # 对所有来源都校验：内部生产者同样不该写出自相矛盾的事实。
    _ensure_room_subject_consistent(event)
    if actor.kind != "agent" or actor.agent_id is None:
        return
    source = actor.agent_id
    if event.subject_type == "room":
        await _ensure_room_delivery(event, source, scope, wake_agents=wake_agents)
        return

    payload_agent_id = optional_uuid(event.payload.get("agent_id"))
    if payload_agent_id is None:
        raise Forbidden(
            "agent 来源事件必须带 payload.agent_id：它是读侧可见性锚点，"
            "缺了会把事件变成所有租户可见的公共事实",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={"type": event.type, "actor_agent_id": str(source)},
        )
    if event.type == SELF_TRIGGER_TYPE:
        # 已在 `self_targeted_event` 校验并收敛；这里只兜底防御。
        if involved_agent_ids(event) - {source}:
            raise Forbidden(
                "agent.self_trigger 只能投给自己",
                code=CODE_DELIVERY_FORBIDDEN,
                detail={"type": event.type, "actor_agent_id": str(source)},
            )
        return

    payload_targets = payload_target_ids(event)
    involved = involved_agent_ids(event)
    if wake_agents and not payload_targets:
        raise Forbidden(
            "agent 发布的事件必须定向到具体 agent："
            "payload 要带 agent_id 或 target_agent_id（防广播注入）",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={"type": event.type, "actor_agent_id": str(source)},
        )
    others = sorted((target for target in involved if target != source), key=str)
    if not others:
        return
    if scope is None:
        raise Forbidden(
            "无法确认投递目标归属（未装配 DeliveryScopePort），拒绝跨 agent 投递",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={
                "type": event.type,
                "actor_agent_id": str(source),
                "targets": [str(target) for target in others],
            },
        )

    owners = await scope.owners_of([source, *others])
    source_owner = owners.get(source)
    room_id = _room_id(event)
    members = await scope.room_member_ids(room_id) if room_id is not None else frozenset()
    room_allows = room_id is not None and source in members
    denied: list[str] = []
    for target in others:
        if target not in owners:
            # 目标不存在 / 已软删：不能投递
            denied.append(str(target))
            continue
        if source in owners and owners[target] == source_owner:
            continue
        if room_allows and target in members:
            continue
        denied.append(str(target))
    if denied:
        raise Forbidden(
            "跨 owner / 跨房间投递被拒：目标必须与来源同 owner，或与来源同处一个房间",
            code=CODE_DELIVERY_FORBIDDEN,
            detail={
                "type": event.type,
                "actor_agent_id": str(source),
                "targets": denied,
                "room_id": room_id,
            },
        )


__all__ = [
    "CODE_DELIVERY_FORBIDDEN",
    "DeliveryActor",
    "actor_from_origin",
    "ensure_delivery_authorized",
    "involved_agent_ids",
    "payload_target_ids",
    "self_targeted_event",
]