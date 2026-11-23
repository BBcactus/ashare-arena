"""资讯周期采集用例：三源**并发**拉最新一页 → 按 id 去重 → 幂等落 `news`。

为什么 24×7 采，而不像盘中快照那样只在交易时段采（决策记录见 `docs/collection-schedule.md`）：
- 资讯源是 7×24 流且**不支持翻页**（同花顺页面式、财联社 `rn` 上限 50），间隔过大（>2 小时）
  的消息会被新消息挤出、永久丢失；盘前隔夜消息、盘后公告都影响次日决策。
- 三源各 1 个 HTTP 请求，并发发出，总耗时约等于最慢一源；重复轮询靠主键
  `ON CONFLICT DO NOTHING` 去重（id 带源前缀，三源互不冲突）。
- **一源失败只记 gap 不崩**（与 `CollectQuoteSnapshot` 同口径），其余源照常落库，下一轮自动补。

口径：`published_at` 用源站时间戳（财联社 `ctime` / 华尔街见闻 `display_time` / 同花顺 `ctime`），
不拿采集时刻冒充；`ingested_at` 是落库时点。同题去重在**读路径**做（见 `GetNews`），
库里保留各源原始记录，方便回溯与调口径。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from app.shared.kernel.time import now_cn, to_beijing_iso

if TYPE_CHECKING:
    from app.marketdata.domain.models import NewsItem
    from app.marketdata.domain.ports import NewsRepositoryPort, NewsSourcePort

logger = logging.getLogger(__name__)

# 上游新闻接口单页上限 50；别与 `shared.kernel.pagination.DEFAULT_PAGE_SIZE`（接口默认页大小）混用。
NEWS_SOURCE_PAGE_SIZE = 50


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
            "as_of": to_beijing_iso(self.as_of),
        }


class CollectNews:
    """资讯周期采集用例（周期任务调用）。

    `sources` 里允许 `None`（容器未装配该源，如单测/未配凭证），等价于该源缺席，
    但「一个都没有」与「全部失败」要区分开：前者 `source_unavailable`，后者 `fetch_failed`。
    """

    def __init__(
        self,
        sources: Sequence[NewsSourcePort | None],
        repository: NewsRepositoryPort,
        *,
        page_size: int = NEWS_SOURCE_PAGE_SIZE,
    ) -> None:
        self._sources = [source for source in sources if source is not None]
        self._repository = repository
        self._page_size = page_size

    async def execute(self, *, now: datetime | None = None) -> NewsCollectResult:
        as_of = now or now_cn()
        gaps: list[str] = []

        if not self._sources:
            return self._skipped("source_unavailable", as_of, gaps)

        # 并发拉取：三源互不依赖，串行只会把最慢一源的延迟叠加三倍
        results = await asyncio.gather(*(self._fetch(source) for source in self._sources))

        items: list[NewsItem] = []
        succeeded = 0
        for name, fetched, exc in results:
            if exc is not None:
                logger.warning("资讯采集失败: %s: %s: %s", name, type(exc).__name__, exc)
                gaps.append(f"news:fetch_failed:{name}:{type(exc).__name__}")
                continue
            succeeded += 1
            items.extend(fetched)

        # 三源全挂才算整轮失败；部分成功仍落库，失败源留 gap 给下一轮补
        if succeeded == 0:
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

    async def _fetch(
        self, source: NewsSourcePort
    ) -> tuple[str, list[NewsItem], Exception | None]:
        """单源拉取，异常就地收口成结果（不向外抛，避免一源拖垮 gather）。"""
        name = getattr(source, "source_name", type(source).__name__)
        try:
            items = await source.fetch_latest(limit=self._page_size)
        except Exception as exc:  # noqa: BLE001 — 单源失败降级为 gap，不把定时任务打挂
            return name, [], exc
        return name, items, None

    @staticmethod
    def _skipped(reason: str, as_of: datetime, gaps: list[str]) -> NewsCollectResult:
        return NewsCollectResult(
            ran=False, skipped=reason, fetched=0, written=0, gaps=tuple(gaps), as_of=as_of
        )
