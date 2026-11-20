"""在线状态（切片 3）：listener 心跳落 `bridge_channel.last_seen_at`。

在线是**观测**不是权限：离线也能下单、也能被投递事件，只是没人来领。
90 秒（心跳 30s × 3）内算在线。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.shared.kernel.time import now_utc

ONLINE_TTL_SECONDS = 90
DEFAULT_KIND = "listener"


def is_online(last_seen_at: datetime | None, *, now: datetime, ttl_seconds: int = ONLINE_TTL_SECONDS) -> bool:
    if last_seen_at is None:
        return False
    return now - last_seen_at <= timedelta(seconds=ttl_seconds)


async def heartbeat(
    repo, *, agent_id: int, kind: str = DEFAULT_KIND, endpoint: str = "", now: datetime | None = None
) -> dict[str, object]:
    at = now or now_utc()
    await repo.touch_channel(agent_id, kind=kind, endpoint=endpoint, now=at)
    await repo.commit()
    return {
        "agent_id": agent_id,
        "kind": kind,
        "last_seen_at": at.isoformat(),
        "online": True,
        "ttl_seconds": ONLINE_TTL_SECONDS,
    }


async def presence_map(repo, agent_ids, *, now: datetime | None = None) -> dict[int, dict[str, object]]:
    """批量取在线状态；没有通道记录的 agent 视为离线（不回 0 顶，显式 `online=false`）。"""
    at = now or now_utc()
    seen = await repo.list_channels(agent_ids, kind=DEFAULT_KIND)
    out: dict[int, dict[str, object]] = {}
    for agent_id in agent_ids:
        last = seen.get(agent_id)
        out[agent_id] = {
            "online": is_online(last, now=at),
            "last_seen_at": last.isoformat() if last else None,
        }
    return out
