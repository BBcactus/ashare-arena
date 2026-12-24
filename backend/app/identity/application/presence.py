"""在线状态（切片 3）：listener 心跳落 `bridge_channel.last_seen_at`。

在线是**观测**不是权限：离线也能下单、也能被投递事件，只是没人来领。
90 秒（心跳 30s × 3）内算在线。

item 204 起多一层「执行端失联」判定：心跳停了多久决定四态（online/stale/lost/absent），
以及「还能等看门狗自愈」还是「得人上手」。阈值与判定写成纯函数
（`classify_listener`），巡检与 `/my/agents` 共用同一份判定，不各写一套。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from app.core.config import settings
from app.shared.kernel.time import now_utc, to_beijing_iso

logger = logging.getLogger(__name__)

ONLINE_TTL_SECONDS = 90
DEFAULT_KIND = "listener"
#: listener 本机状态摘要的上限（心跳 body 可被随意塞大，落库前截断）。
LOCAL_STATE_MAX_TOOLS = 50
LOCAL_STATE_MAX_CONFLICTS = 20
#: 「多个 listener 同时认领」提示在用户端/Admin 的可见窗口（1 小时内最近一次）。
LISTENER_CONFLICT_VISIBLE_SECONDS = 3600.0

#: 心跳停多久算「执行端失联」。选 5 分钟：远大于 30s 心跳与 90s TTL，不会把一次网络
#: 抖动判成失联；又短到收盘前能发现（采集/唤醒停摆半小时的代价比误报大）。
LISTENER_LOST_THRESHOLD_SECONDS = 300.0
#: 失联超过这么久还没回来 → 「需要人工处理」（本机看门狗一般 5 分钟内就能拉起）。
LISTENER_MANUAL_AFTER_SECONDS = 1800.0

#: 四态：在线 / 抖动（还没到失联阈值）/ 失联 / 从没心跳过（没装或没连上）
STATE_ONLINE = "online"
STATE_STALE = "stale"
STATE_LOST = "lost"
STATE_ABSENT = "absent"


@dataclass(frozen=True, slots=True)
class ListenerLiveness:
    """一次判定的结果；`silent_seconds` 为 `None` 表示**从来没有心跳过**。"""

    state: str
    silent_seconds: int | None
    need_manual: bool


def is_online(last_seen_at: datetime | None, *, now: datetime, ttl_seconds: int = ONLINE_TTL_SECONDS) -> bool:
    if last_seen_at is None:
        return False
    return now - last_seen_at <= timedelta(seconds=ttl_seconds)


def classify_listener(
    last_seen_at: datetime | None,
    *,
    now: datetime,
    ttl_seconds: float = ONLINE_TTL_SECONDS,
    lost_after_seconds: float = LISTENER_LOST_THRESHOLD_SECONDS,
    manual_after_seconds: float = LISTENER_MANUAL_AFTER_SECONDS,
) -> ListenerLiveness:
    """纯函数：最后心跳时间 → 执行端四态 + 需不需要人。

    为什么不用「在/不在线」两态：ttl 之后到失联阈值之间那条缝里，listener 多半正在被
    看门狗重启（`run.cmd` 的循环 5 秒一次），这时报「失联」会让对话页一直闪红条。
    分成 stale 是为了把「正在自愈」和「真的没了」分开表达。
    """
    if last_seen_at is None:
        return ListenerLiveness(STATE_ABSENT, None, False)
    silent = (now - last_seen_at).total_seconds()
    # 时钟回拨 / 未来时间：按 0 算，不给出负数秒（前端会显示「-3 秒前」）
    silent = max(0.0, silent)
    seconds = int(silent)
    if silent <= ttl_seconds:
        return ListenerLiveness(STATE_ONLINE, seconds, False)
    if silent <= lost_after_seconds:
        return ListenerLiveness(STATE_STALE, seconds, False)
    return ListenerLiveness(STATE_LOST, seconds, silent > manual_after_seconds)


def lost_after_seconds() -> float:
    """失联阈值（可配）；巡检与接口都从这里取，避免两处默认值漂移。"""
    return float(settings.listener_lost_threshold_seconds)


def manual_after_seconds() -> float:
    return float(settings.listener_manual_after_seconds)


def normalize_local_state(
    value: object, *, now: datetime | None = None
) -> dict[str, object] | None:
    """把 listener 心跳带的 `local_state` 收窄成可落库的只读摘要（item 621）。

    只接受「未解记忆冲突路径」与「本机 `tools/` 自建工具的文件名/大小/修改时间」——
    **不接收正文、不执行任何东西**；畸形项逐条丢弃，不因一个脏字段让整条心跳失败。
    非 dict 视为「这项状态无法识别」，返回 None（调用方保留旧值）。
    """
    if not isinstance(value, dict):
        return None
    tools: list[dict[str, object]] = []
    raw_tools = value.get("local_tools")
    if isinstance(raw_tools, list):
        for item in raw_tools:
            if len(tools) >= LOCAL_STATE_MAX_TOOLS:
                break
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            raw_size = item.get("size")
            size = (
                max(0, int(raw_size))
                if isinstance(raw_size, (int, float))
                and not isinstance(raw_size, bool)
                and raw_size >= 0
                else 0
            )
            raw_updated = item.get("updated_at")
            updated = (
                raw_updated.strip()[:40]
                if isinstance(raw_updated, str) and raw_updated.strip()
                else None
            )
            tools.append({"name": name.strip()[:120], "size": size, "updated_at": updated})
    conflicts: list[str] = []
    raw_conflicts = value.get("memory_conflicts")
    if isinstance(raw_conflicts, list):
        for item in raw_conflicts:
            if len(conflicts) >= LOCAL_STATE_MAX_CONFLICTS:
                break
            if not isinstance(item, str):
                continue
            path = item.strip()[:200]
            if path and path not in conflicts:
                conflicts.append(path)
    return {
        "memory_conflicts": conflicts,
        "local_tools": tools,
        "reported_at": to_beijing_iso(now or now_utc()),
    }


def local_state_summary(value: object) -> dict[str, object]:
    """把库里存的 `local_state` 读成前端/Admin 可渲染的只读摘要（空/畸形 → 空列表）。"""
    state = value if isinstance(value, dict) else {}
    tools = state.get("local_tools")
    conflicts = state.get("memory_conflicts")
    reported_at = state.get("reported_at")
    return {
        "memory_conflicts": [str(item) for item in conflicts] if isinstance(conflicts, list) else [],
        "local_tools": [dict(item) for item in tools if isinstance(item, dict)]
        if isinstance(tools, list)
        else [],
        "local_state_reported_at": reported_at if isinstance(reported_at, str) else None,
    }


async def heartbeat(
    repo,
    *,
    agent_id: UUID,
    kind: str = DEFAULT_KIND,
    endpoint: str = "",
    version: str = "",
    capabilities: list[str] | None = None,
    skill_version: str = "",
    local_state: dict | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    at = now or now_utc()
    normalized = normalize_local_state(local_state, now=at) if local_state is not None else None
    await repo.touch_channel(
        agent_id,
        kind=kind,
        endpoint=endpoint,
        now=at,
        version=version,
        capabilities=capabilities,
        skill_version=skill_version,
        local_state=normalized,
    )
    await repo.commit()
    from app.agent.listener import CAPABILITIES, __version__

    latest_skill = current_skill_version()
    return {
        "agent_id": agent_id,
        "kind": kind,
        "last_seen_at": to_beijing_iso(at),
        "online": True,
        "ttl_seconds": ONLINE_TTL_SECONDS,
        # 顺带把「服务器这版是什么」告诉心跳方：listener 自己就能判断要不要更新
        "latest_version": __version__,
        "outdated": bool(version) and version != __version__,
        "server_capabilities": list(CAPABILITIES),
        # 技能包：listener 自报本机那份的版本，服务端拿当前包版本比对。
        # 老 listener 不报（空串）→ `skill_outdated=false`，不能把「不知道」判成「落后」。
        "latest_skill_version": latest_skill,
        "skill_outdated": bool(skill_version) and skill_version != latest_skill,
    }


async def listener_capability_gap(repo, *, agent_id: UUID) -> tuple[str, list[str]] | None:
    """认领方 listener 的版本与**缺失能力**；没有通道行（老 listener 不心跳）返回 None。

    为什么要在认领这一刻问：listener 版本不同，能报的东西就不同。旧版认领唤醒也能跑，
    只是收尾时报不出 token 用量，服务端只能记 `token_measured=false` + 估算入账——账没错，
    但「跑的是旧进程」这件事没有任何痕迹，只能靠翻机器上的进程表才查得出来（item 183）。
    把「谁在认领、缺什么能力」写进日志，这类静默降级才有据可查。
    """
    from app.agent.listener import CAPABILITIES, __version__

    rows = await repo.list_channels([agent_id], kind=DEFAULT_KIND)
    row = rows.get(agent_id)
    if row is None:
        return None
    installed = str(getattr(row, "listener_version", "") or "")
    capabilities = list(getattr(row, "capabilities", None) or [])
    missing = [item for item in CAPABILITIES if item not in capabilities]
    if installed == __version__ and not missing:
        return None
    return (installed or "unknown", missing)


_CLAIM_WINDOW_SECONDS = 300.0
#: agent_id → {listener 进程标识: 最近一次认领的 monotonic 秒}（**进程内**观测窗口）
_claimers: dict[UUID, dict[str, float]] = {}


def note_claim_listener(
    agent_id: UUID, listener_id: str, *, now: float | None = None
) -> list[str]:
    """记下这次认领的 listener 进程，返回窗口内**仍在认领的其它** process id（双跑现场）。

    为什么服务端也要看：单实例锁只在「同一把锁」上互斥，不同 apikey 的两个 listener 各握
    各的锁，互相看不见——但「同一个 agent 被两个进程同时认领」在服务端一眼就能看出来。
    item 183 的现场就是这样：19:07:43 一个进程发了 wake.done（报 unmeasured），19:07:51
    另一个进程才写完 `stdout.log`。进程内内存足够：这是**观测**不是权限，进程重启丢窗口
    无所谓，不需要迁移，也不能拿它做准入判断。
    """
    at = time.monotonic() if now is None else now
    seen = _claimers.setdefault(agent_id, {})
    for key, last in list(seen.items()):
        if at - last > _CLAIM_WINDOW_SECONDS:
            del seen[key]
    others = sorted(key for key in seen if key != listener_id)
    seen[listener_id] = at
    return others


_CONFLICT_AUDIT_WINDOW_SECONDS = 600.0
#: agent_id → 最近一次写「多 listener 冲突」审计的 monotonic 秒（节流，防每轮刷审计）
_conflict_audit_seen: dict[UUID, float] = {}


def note_listener_conflict_audit(
    agent_id: UUID, listener: str, peers: list[str], *, now: float | None = None
) -> bool:
    """这次双跑观测要不要落审计：同 agent 10 分钟内最多一条（进程内节流）。

    审计只为「让用户端/Admin 看得到近期有双跑」服务，不承担互斥；重启后多写一条
    至多算重复提示，不会漏掉真实冲突。
    """
    at = time.monotonic() if now is None else now
    last = _conflict_audit_seen.get(agent_id)
    if last is not None and at - last < _CONFLICT_AUDIT_WINDOW_SECONDS:
        return False
    _conflict_audit_seen[agent_id] = at
    return True


async def presence_map(
    repo,
    agent_ids,
    *,
    now: datetime | None = None,
    lost_after: float | None = None,
    manual_after: float | None = None,
) -> dict[UUID, dict[str, object]]:
    """批量取在线状态；没有通道记录的 agent 视为离线（不回 0 顶，显式 `online=false`）。

    附带 listener 自报的版本与能力：前端据此显示「v0.2.0 · 可更新」这类提示。
    item 204 起再附 `listener_state` / `listener_silent_seconds` / `listener_need_manual`：
    对话页据此决定要不要闪红条，判定与后台巡检完全同源（都是 `classify_listener`）。
    """
    from app.agent.listener import CAPABILITIES, __version__

    at = now or now_utc()
    lost = lost_after if lost_after is not None else lost_after_seconds()
    manual = manual_after if manual_after is not None else manual_after_seconds()
    latest_skill = current_skill_version()
    rows = await repo.list_channels(agent_ids, kind=DEFAULT_KIND)
    conflicts: dict[UUID, dict[str, object]] = {}
    fetch_conflicts = getattr(repo, "latest_listener_conflicts", None)
    if callable(fetch_conflicts):
        try:
            conflicts = await fetch_conflicts(
                agent_ids,
                since=at - timedelta(seconds=LISTENER_CONFLICT_VISIBLE_SECONDS),
            )
        except Exception:  # 观测查询失败不能把「我的 agent」整页打挂
            logger.warning("多 listener 冲突审计查询失败", exc_info=True)
    out: dict[UUID, dict[str, object]] = {}
    for agent_id in agent_ids:
        row = rows.get(agent_id)
        last = getattr(row, "last_seen_at", None)
        version = getattr(row, "listener_version", None)
        capabilities = getattr(row, "capabilities", None)
        skill = getattr(row, "skill_version", None)
        local = local_state_summary(getattr(row, "local_state", None))
        conflict = conflicts.get(agent_id) if isinstance(conflicts, dict) else None
        conflict_at = conflict.get("at") if conflict else None
        conflict_peers = conflict.get("peers") if conflict else None
        liveness = classify_listener(
            last, now=at, lost_after_seconds=lost, manual_after_seconds=manual
        )
        out[agent_id] = {
            "online": is_online(last, now=at),
            "last_seen_at": to_beijing_iso(last),
            "listener_version": version,
            "capabilities": list(capabilities) if capabilities else [],
            "latest_version": __version__,
            "outdated": bool(version) and version != __version__,
            "missing_capabilities": [
                item for item in CAPABILITIES if capabilities is not None and item not in capabilities
            ]
            if capabilities
            else [],
            # 技能包版本：老 listener 不报 → None；`skill_outdated` 只在确实报了且不等时为真。
            "skill_version": skill,
            "latest_skill_version": latest_skill,
            "skill_outdated": bool(skill) and skill != latest_skill,
            # 执行端四态：online/stale/lost/absent；absent = 从没心跳过（没装或没连上）
            "listener_state": liveness.state,
            "listener_silent_seconds": liveness.silent_seconds,
            "listener_need_manual": liveness.need_manual,
            # listener 心跳带来的本机只读状态（item 621）：未解记忆冲突 + 自建工具清单
            "memory_conflicts": local["memory_conflicts"],
            "local_tools": local["local_tools"],
            "local_state_reported_at": local["local_state_reported_at"],
            # 近 1 小时是否出现过多 listener 同时认领（服务端观测，不是互斥锁）
            "listener_conflict_at": to_beijing_iso(conflict_at)
            if isinstance(conflict_at, datetime)
            else None,
            "listener_conflict_peers": [str(item) for item in conflict_peers]
            if isinstance(conflict_peers, list)
            else [],
        }
    return out


def current_skill_version() -> str:
    """服务端当前技能包版本；延迟导入，避免 identity 模块加载时拉起 zip 构建。"""
    from app.identity.application.skill_package import current_skill_version as _version

    return _version()
