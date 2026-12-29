"""`quote_tick` / `quote_book` 明细的保留期清理（M1a，默认关闭 + 默认 dry-run）。

设计稿 §4.10：分时 + 五档明细保留 5 个交易日，到期按分区 `DROP TABLE`（不要大
DELETE 逐行清，几百万行会胀 WAL、锁行、留死元组）。**默认不启用**：

- `quote_detail_retention_enabled=false`（默认）→ 只读列出候选，绝不下 DROP；
- `quote_detail_retention_dry_run=true`（默认）→ 即便启用也先试跑；两者都显式
  改掉才真正删除；
- 非交易日直接跳过（调度器也按交易日历运行），保留期 cutoff 按交易日历回数
  （周末/节假日不占保留天数）；
- 永不删当前/未过期分区：`day >= cutoff` 一律保留；过期但落在非交易日的分区
  （异常数据）跳过不删，不把意外写进的状态静默清掉；
- 重复跑幂等：已删掉的分区不会出现在下一次候选里。
"""

from __future__ import annotations

import logging
from datetime import date

from app.marketdata.domain.ports import SyncRepository
from app.marketdata.domain.quote_partitions import (
    DEFAULT_RETENTION_DAYS,
    plan_retention,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn, trade_date_of

logger = logging.getLogger(__name__)


class PurgeQuoteDetails:
    """按交易日保留 `quote_tick` / `quote_book` 分区，到期 DROP PARTITION。"""

    def __init__(
        self,
        repo: SyncRepository,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        enabled: bool = False,
        dry_run: bool = True,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days 必须 >= 1，否则会把当前交易日的分区也当成过期")
        self._repo = repo
        self._retention_days = retention_days
        self._enabled = enabled
        self._dry_run = dry_run

    async def execute(self, *, today: date | None = None) -> ToolResult:
        today = today or trade_date_of(now_cn())
        plan = plan_retention(
            await self._repo.list_quote_partitions(),
            today=today,
            retention_days=self._retention_days,
        )
        candidates = [partition.to_fact() for partition in plan.candidates]
        dropped: list[dict[str, str | None]] = []

        if not self._enabled:
            action = "disabled"
        elif not is_trading_day(today):
            action = "skipped_non_trading_day"
        elif self._dry_run:
            action = "dry_run"
        else:
            for partition in plan.candidates:
                await self._repo.drop_quote_partition(partition.table, partition.name)
                dropped.append(partition.to_fact())
            if dropped:
                await self._repo.commit()
            action = "dropped"

        fact = {
            "action": action,
            "enabled": self._enabled,
            "dry_run": self._dry_run,
            "retention_trading_days": self._retention_days,
            "today": today.isoformat(),
            "today_is_trading_day": is_trading_day(today),
            "cutoff": plan.cutoff.isoformat(),
            "candidates": candidates,
            "dropped": dropped,
            "kept": [partition.to_fact() for partition in plan.kept],
            "skipped_non_trading": [partition.to_fact() for partition in plan.skipped_non_trading],
            "skipped_unrecognized": [
                partition.to_fact() for partition in plan.skipped_unrecognized
            ],
        }
        dropped_names = [str(item["partition"]) for item in dropped]
        if action == "dropped":
            evidence = (
                f"DROP TABLE {', '.join(dropped_names)}"
                if dropped_names
                else "无过期分区，未执行 DROP TABLE"
            )
        elif action == "disabled":
            evidence = "quote_detail_retention_enabled=false：仅列出候选，未删除任何分区"
        elif action == "skipped_non_trading_day":
            evidence = f"{today} 非交易日：跳过清理，未删除任何分区"
        else:
            evidence = "quote_detail_retention_dry_run=true：仅列出候选，未删除任何分区"

        logger.info(
            "quote 明细保留期清理：action=%s today=%s cutoff=%s（保留 %d 个交易日）"
            " candidates=%d dropped=%d",
            action,
            today,
            plan.cutoff,
            self._retention_days,
            len(candidates),
            len(dropped),
        )
        return ok(fact, evidence=evidence, as_of=now_cn())
