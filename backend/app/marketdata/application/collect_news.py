"""资讯周期采集用例：拉最新一页 → 幂等落 `news`。

为什么 24×7 采，而不像盘中快照那样只在交易时段采（决策记录见 `docs/collection-schedule.md`）：
- 资讯源是 7×24 流且**不支持翻页**（同花顺只返回最新一页），间隔过大（>2 小时）的消息会被
  新消息挤出、永久丢失；盘前隔夜消息、盘后公告都影响次日决策。
- 单轮只有 1 个 HTTP 请求，成本可忽略；重复轮询靠主键 `ON CONFLICT DO NOTHING` 去重。
- 单源失败记 gap 不崩（与 `CollectQuoteSnapshot` 同口径），下一轮自动补。

口径：`published_at` 用源站 `ctime`（事实时点），不拿采集时刻冒充；`ingested_at` 是落库时点。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.shared.kernel.time import now_cn

if TYPE_CHECKING:
    from app.marketdata.domain.ports import NewsRepositoryPort, NewsSourcePort

logger = logging.getLogger(__name__)

# 上游单页上限 50
DEFAULT_PAGE_SIZE = 50


@dataclass(frozen=True, slots=True)
class NewsCollectResult:
    """一轮资讯采集的结果（可直接 to_payload 落日志/接口）。"""

    ran: bool
    skipped: str | None
    fetched: int
    written: int
    gaps: tuple[str, ...]
    as_of: datetime

    def to_payload(self) -> dict:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "fetched": self.fetched,
            "written": self.written,
            "gaps": list(self.gaps),
            "as_of": self.as_of.isoformat(),
        }


class CollectNews:
    """资讯周期采集用例（周期任务调用）。"""

    def __init__(
        self,
        source: NewsSourcePort | None,
        repository: NewsRepositoryPort,
        *,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        self._source = source
        self._repository = repository
        self._page_size = page_size

    async def execute(self, *, now: datetime | None = None) -> NewsCollectResult:
        as_of = now or now_cn()
        gaps: list[str] = []

        if self._source is None:
            return self._skipped("source_unavailable", as_of, gaps)

        try:
            items = await self._source.fetch_latest(limit=self._page_size)
        except Exception as exc:  # noqa: BLE001 — 单源失败降级为 gap，不把定时任务打挂
            logger.warning("资讯采集失败: %s: %s", type(exc).__name__, exc)
            gaps.append(f"news:fetch_failed:{type(exc).__name__}")
            return self._skipped("fetch_failed", as_of, gaps)

        # 用例内按 id 去重：同一次返回里不该有重复，防御上游串页
        unique = {item.id: item for item in items}
        if not unique:
            return self._skipped("empty", as_of, gaps)

        written = await self._repository.upsert_news(list(unique.values()), ingested_at=as_of)
        return NewsCollectResult(
            ran=True,
            skipped=None,
            fetched=len(items),
            written=written,
            gaps=tuple(gaps),
            as_of=as_of,
        )

    @staticmethod
    def _skipped(reason: str, as_of: datetime, gaps: list[str]) -> NewsCollectResult:
        return NewsCollectResult(
            ran=False, skipped=reason, fetched=0, written=0, gaps=tuple(gaps), as_of=as_of
        )
