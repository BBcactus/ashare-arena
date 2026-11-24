"""在线状态（切片 3）：listener 心跳落 `bridge_channel.last_seen_at`。

在线是**观测**不是权限：离线也能下单、也能被投递事件，只是没人来领。
90 秒（心跳 30s × 3）内算在线。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.shared.kernel.time import now_utc, to_beijing_iso

ONLINE_TTL_SECONDS = 90
DEFAULT_KIND = "listener"


def is_online(last_seen_at: datetime | None, *, now: datetime, ttl_seconds: int = ONLINE_TTL_SECONDS) -> bool:
    if last_seen_at is None:
        return False
    return now - last_seen_at <= timedelta(seconds=ttl_seconds)


async def heartbeat(
    repo,
    *,
    agent_id: int,
    kind: str = DEFAULT_KIND,
    endpoint: str = "",
    version: str = "",
    capabilities: list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, object]:
    at = now or now_utc()
    await repo.touch_channel(
        agent_id,
        kind=kind,
        endpoint=endpoint,
        now=at,
        version=version,
        capabilities=capabilities,
    )
    await repo.commit()
    from app.agent.listener import CAPABILITIES, __version__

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
    }


async def listener_capability_gap(repo, *, agent_id: int) -> tuple[str, list[str]] | None:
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


async def presence_map(repo, agent_ids, *, now: datetime | None = None) -> dict[int, dict[str, object]]:
    """批量取在线状态；没有通道记录的 agent 视为离线（不回 0 顶，显式 `online=false`）。

    附带 listener 自报的版本与能力：前端据此显示「v0.2.0 · 可更新」这类提示。
    """
    from app.agent.listener import CAPABILITIES, __version__

    at = now or now_utc()
    rows = await repo.list_channels(agent_ids, kind=DEFAULT_KIND)
    out: dict[int, dict[str, object]] = {}
    for agent_id in agent_ids:
        row = rows.get(agent_id)
        last = getattr(row, "last_seen_at", None)
        version = getattr(row, "listener_version", None)
        capabilities = getattr(row, "capabilities", None)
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
        }
    return out
