"""进程内行情流订阅租约注册表（M3，`StreamSubscriptionRegistryPort` 实现）。

**边界（刻意最小）**：
- 只活在当前后端进程内存里：**进程重启即失效**（租约回 `none`，agent 需重新订阅）；
  多 worker 部署前需换 DB/Redis 实现，文档 `docs/design/agent-realtime-market-stream-research.md`
  与 `docs/glossary.md` 已写明；
- 不做后台清理线程：每次读写顺手清掉过期租约，过期判定由 `now` 与 `expires_at` 比较；
- 键是 `(agent_id, code)`，所有方法都带 `agent_id`，天然按 agent 归属隔离；
- 同步实现（无 await），在单事件循环里一次调用的读写是原子的。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from app.marketdata.domain.quote_stream_subscription import StreamSubscription
from app.marketdata.domain.quote_stream_view import _to_cn_aware


class InMemoryStreamSubscriptionRegistry:
    """`StreamSubscriptionRegistryPort` 的内存实现（进程内、重启即失效）。"""

    def __init__(self) -> None:
        self._leases: dict[tuple[UUID, str], StreamSubscription] = {}

    # -- 内部 ---------------------------------------------------------------

    def _purge(self, now: datetime) -> int:
        now_cn = _to_cn_aware(now)
        expired = [
            key
            for key, lease in self._leases.items()
            if _to_cn_aware(lease.expires_at) <= now_cn
        ]
        for key in expired:
            del self._leases[key]
        return len(expired)

    # -- 端口实现 -----------------------------------------------------------

    def active_leases(
        self, agent_id: UUID, *, now: datetime
    ) -> list[StreamSubscription]:
        self._purge(now)
        leases = [
            lease for (owner, _code), lease in self._leases.items() if owner == agent_id
        ]
        leases.sort(key=lambda lease: lease.code)
        return leases

    def active_codes(self, agent_id: UUID, *, now: datetime) -> list[str]:
        return [lease.code for lease in self.active_leases(agent_id, now=now)]

    def upsert(
        self,
        agent_id: UUID,
        code: str,
        *,
        now: datetime,
        ttl_seconds: int,
        fields: tuple[str, ...],
        watch_item_id: int | None,
        signal_kinds: tuple[str, ...] | None,
    ) -> tuple[StreamSubscription, bool]:
        """幂等订阅：活跃租约续期（保留 subscription_id/created_at），过期/不存在则新建。"""
        moment = _to_cn_aware(now)
        self._purge(moment)
        key = (agent_id, code)
        current = self._leases.get(key)
        if current is not None:
            lease = StreamSubscription(
                subscription_id=current.subscription_id,
                agent_id=agent_id,
                code=code,
                created_at=current.created_at,
                updated_at=moment,
                expires_at=moment + timedelta(seconds=ttl_seconds),
                fields=fields,
                ttl_seconds=ttl_seconds,
                watch_item_id=watch_item_id,
                signal_kinds=signal_kinds,
                renewals=current.renewals + 1,
            )
            self._leases[key] = lease
            return lease, False
        lease = StreamSubscription(
            subscription_id=uuid4().hex,
            agent_id=agent_id,
            code=code,
            created_at=moment,
            updated_at=moment,
            expires_at=moment + timedelta(seconds=ttl_seconds),
            fields=fields,
            ttl_seconds=ttl_seconds,
            watch_item_id=watch_item_id,
            signal_kinds=signal_kinds,
            renewals=0,
        )
        self._leases[key] = lease
        return lease, True

    def remove(self, agent_id: UUID, code: str) -> StreamSubscription | None:
        return self._leases.pop((agent_id, code), None)

    def remove_all(self, agent_id: UUID) -> list[StreamSubscription]:
        keys = [key for key in self._leases if key[0] == agent_id]
        removed = [self._leases.pop(key) for key in keys]
        removed.sort(key=lambda lease: lease.code)
        return removed

    def purge_expired(self, *, now: datetime) -> int:
        return self._purge(now)

    # -- 可观测性（测试/运维用） -------------------------------------------

    def total_leases(self) -> int:
        return len(self._leases)


__all__ = ["InMemoryStreamSubscriptionRegistry"]
