"""龙虎榜席位画像刷新：每日 job 与回填脚本共用同一条链路。

口径：
- `as_of` 默认取本地龙虎榜最新交易日（job 在 LHB 窗口之后跑，拿到的是当天）；
- 只写 `lhb_seat_stats`（按 `(seat_code, as_of_date)` 幂等 upsert）和已存在的
  `lhb_alias_profile` 行；不生成别名、不删除别名；
- `write=False` 是回填脚本的 dry-run：照样算，但不落库、不提交。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, timedelta

from app.marketdata.application.lhb_stats import (
    alias_profiles,
    seat_events_with_returns,
    seat_stats,
)
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_utc

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

# 事件之后还需要 T+3 的日线；15 个自然日足够覆盖长假。
FORWARD_DAYS = 15


class RefreshLhbSeatStats:
    """按窗口聚合席位行为，刷新 `lhb_seat_stats` 与别名画像的标签。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        as_of: date | None = None,
        window_days: int = 90,
        write: bool = True,
        refresh_profiles: bool = True,
    ) -> ToolResult:
        ingested_at = now_utc()
        async with self._repo_scope() as repo:
            target = as_of or await repo.latest_lhb_trade_date()  # type: ignore[attr-defined]
            if target is None:
                return missing("lhb.seat_empty", as_of=ingested_at)
            events = await repo.lhb_seat_events(  # type: ignore[attr-defined]
                as_of=target, window_days=window_days
            )
            if not events:
                return missing(
                    f"lhb_seat 在 {target.isoformat()} 前 {window_days} 天内没有数据",
                    as_of=ingested_at,
                )
            codes = sorted({event.code for event in events})
            bars = await repo.kline_closes(  # type: ignore[attr-defined]
                codes=codes,
                start=target - timedelta(days=window_days),
                end=target + timedelta(days=FORWARD_DAYS),
            )
            enriched = seat_events_with_returns(events, bars)
            stats = seat_stats(enriched, as_of=target, window_days=window_days)
            if not stats:
                return missing(
                    "窗口内没有可统计的普通席位", as_of=ingested_at
                )

            profiles = []
            if refresh_profiles:
                # 画像要覆盖别名下所有成员，不能只拿写入门槛以上的席位，
                # 否则活跃度低但近期仍有上榜的别名会被误标成「无近期交易」。
                member_stats = seat_stats(
                    enriched, as_of=target, window_days=window_days, min_buy=0
                )
                members = await repo.lhb_alias_members(as_of=target)  # type: ignore[attr-defined]
                seeds = await repo.lhb_alias_profile_seeds()  # type: ignore[attr-defined]
                profiles = alias_profiles(
                    members,
                    member_stats,
                    existing=seeds,
                    as_of=target,
                    window_days=window_days,
                )

            written = 0
            profiles_written = 0
            if write:
                written = await repo.upsert_seat_stats(  # type: ignore[attr-defined]
                    stats, ingested_at=ingested_at
                )
                if profiles:
                    profiles_written = await repo.upsert_alias_profiles(  # type: ignore[attr-defined]
                        profiles, ingested_at=ingested_at
                    )
                await repo.commit()  # type: ignore[attr-defined]

        return ok(
            {
                "as_of_date": target.isoformat(),
                "window_days": window_days,
                "seats": len(stats),
                "stats_written": written,
                "profiles": len(profiles),
                "profiles_written": profiles_written,
                "dry_run": not write,
            },
            evidence="lhb_seat + kline_daily（adj_close，缺失回退 close）",
            as_of=ingested_at,
        )
