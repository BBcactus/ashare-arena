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

落库之后**逐条发 `market.news_flash` 事件**（item 271）：资讯是 agent 的「反射」输入，
只落库不发事件等于订阅了 `market.news_flash` 的 agent 永远收不到推送（owner 2026-11-27
国家队稳市消息踏空就是这个缺口）。三条口径：
- 只发**本轮真正新增**的（仓储 `RETURNING id` 说了算），`dedupe_key=news:<id>` 再兜一层幂等；
- 三个源都发，**不按题材过滤**——只有财联社带 A 股题材，华尔街见闻是宏观/海外主源，
  按题材筛会把宏观消息整段剪掉；
- 按订阅者与采集时间分窗，同一窗口的新闻共同挂在一次唤醒上，到期后整批认领。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from app.marketdata.domain.news_severity import (
    DEFAULT_NEWS_SEVERITY_RULES,
    NewsSeverityRule,
    classify_news_severity,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent, Severity
from app.shared.kernel.time import now_cn, to_beijing_iso

if TYPE_CHECKING:
    from app.marketdata.domain.models import NewsItem
    from app.marketdata.domain.ports import NewsRepositoryPort, NewsSourcePort
    from app.shared.events.domain.ports import EventStorePort

logger = logging.getLogger(__name__)

# 上游新闻接口单页上限 50；别与 `shared.kernel.pagination.DEFAULT_PAGE_SIZE`（接口默认页大小）混用。
NEWS_SOURCE_PAGE_SIZE = 50

#: 资讯落库事件的类型（注册在 `shared/events/domain/catalog.py`，P1）
NEWS_FLASH_TYPE = "market.news_flash"

#: payload 里摘要截断长度：事件是唤醒信号不是全文搬运，agent 觉得重要再按 news_id 查全文
_NEWS_FLASH_SUMMARY_CHARS = 200


def _news_flash_payload(item: NewsItem) -> dict:
    """`market.news_flash` 的 payload（对齐 docs/event-catalog.md）。

    agent 醒来看到的就是这几个字段 —— 必须**自解释**：标题能判断要紧不要紧，来源能判断
    是题材快讯还是宏观（华尔街见闻），published_at 能判断是不是刚出的（不是的话可能是
    补采，别当成新消息去追高）。`topics` 只有财联社带题材，另外两家为空是正常的。
    """
    return {
        "news_id": item.id,
        "title": item.title,
        "topics": item.topics or {},
        "source": item.source,
        "published_at": to_beijing_iso(item.published_at),
        "summary": (item.content or "").strip()[:_NEWS_FLASH_SUMMARY_CHARS],
        "url": item.url,
        # 平台分级（0=P0 实时 / 1=P1 / 2=P2 进资讯批）；agent 可以据此决定要不要立刻看全文
        "severity": int(item.severity),
    }


@dataclass(frozen=True, slots=True)
class NewsCollectResult:
    """一轮资讯采集的结果（可直接 to_payload 落日志/接口）。"""

    ran: bool
    skipped: str | None
    fetched: int
    written: int
    gaps: tuple[str, ...]
    as_of: datetime
    #: 本轮真正发出去的 `market.news_flash` 事件条数（未接事件端口 / 无新资讯时为 0）
    published: int = 0

    def to_payload(self) -> dict:
        return {
            "ran": self.ran,
            "skipped": self.skipped,
            "fetched": self.fetched,
            "written": self.written,
            "published": self.published,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
        }


class CollectNews:
    """资讯周期采集用例（周期任务调用）。

    `sources` 里允许 `None`（容器未装配该源，如单测/未配凭证），等价于该源缺席，
    但「一个都没有」与「全部失败」要区分开：前者 `source_unavailable`，后者 `fetch_failed`。

    `events` 是事件中枢端口（可选）：给了就在落库后逐条发 `market.news_flash`，
    不给则只落库（单测、离线补数据场景）。`wake_cooldown_seconds` 透传给
    `PublishEvent`，作为订阅者未配置汇总周期时的默认秒数。
    `severity_rules` 是资讯分级规则（默认取 `DEFAULT_NEWS_SEVERITY_RULES`）；命中的资讯
    以 P0 事件（`severity=0`）实时投递，其余仍走资讯批。规则只决定提醒强度，判错由 agent
    自己看原文纠正。
    """

    def __init__(
        self,
        sources: Sequence[NewsSourcePort | None],
        repository: NewsRepositoryPort,
        *,
        page_size: int = NEWS_SOURCE_PAGE_SIZE,
        events: EventStorePort | None = None,
        wake_cooldown_seconds: int = 0,
        market_feed_open: bool = False,
        severity_rules: Sequence[NewsSeverityRule] | None = None,
    ) -> None:
        self._sources = [source for source in sources if source is not None]
        self._repository = repository
        self._page_size = page_size
        self._events = events
        self._market_feed_open = market_feed_open
        self._wake_cooldown_seconds = int(wake_cooldown_seconds)
        self._severity_rules = (
            tuple(severity_rules)
            if severity_rules is not None
            else DEFAULT_NEWS_SEVERITY_RULES
        )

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

        # 用例内按 id 去重：同一次返回里不该有重复，防御上游串页。
        # 去重同一步落分级：同一条资讯只算一次，规则改了下轮会按新规则重判（upsert 覆盖）。
        unique = {
            item.id: replace(
                item,
                severity=classify_news_severity(item.title, item.content, self._severity_rules),
            )
            for item in items
        }
        if not unique:
            return self._skipped("empty", as_of, gaps)

        written = await self._repository.upsert_news(list(unique.values()), ingested_at=as_of)
        published = await self._publish_flash(written, unique, as_of)
        return NewsCollectResult(
            ran=True,
            skipped=None,
            fetched=len(items),
            written=len(written),
            published=published,
            gaps=tuple(gaps),
            as_of=as_of,
        )

    async def _publish_flash(
        self, new_ids: list[str], items: dict[str, NewsItem], as_of: datetime
    ) -> int:
        """把本轮真正新增的资讯逐条发成 `market.news_flash`，返回实际发布条数。

        发布走 `PublishEvent` 全流程（类型注册 / dedupe_key 幂等 / 订阅匹配 / 主角收敛 /
        回灌防护 / 预算闸 / 合并），不直接写事件表：预算与幂等有一处旁路，事件流就不再可信。
        `commit=False` 攒到最后统一提交，和落库共用同一个事务——资讯写进去了、事件没发出去
        这种半截状态比整轮失败更难查。

        同一轮统一使用 as_of 分配汇总窗口。每条匹配的资讯都能通过批次查到投递状态。
        """
        if self._events is None or not new_ids:
            return 0
        publisher = PublishEvent(
            self._events,
            market_feed_open=self._market_feed_open,
            wake_cooldowns=(
                {NEWS_FLASH_TYPE: self._wake_cooldown_seconds}
                if self._wake_cooldown_seconds > 0
                else None
            ),
        )
        published = 0
        for news_id in new_ids:
            item = items.get(news_id)
            if item is None:  # 仓储返回了用例没见过的 id：口径不一致，宁可不发也不要瞎发
                logger.warning("news_flash_unknown_id", extra={"news_id": news_id})
                continue
            receipt = await publisher.execute(
                NewEvent(
                    type=NEWS_FLASH_TYPE,
                    subject_type="news",
                    subject_id=item.id,
                    payload=_news_flash_payload(item),
                    dedupe_key=f"news:{item.id}",
                    origin="rule",
                    as_of=item.published_at,
                    # 只有 P0 显式给 severity：PublishEvent 对 severity==0 跳过资讯批合并、
                    # 静默期、唤醒冷却与笔数闸，直接实时唤醒。其余留 None 走 catalog 默认 P1，
                    # 继续按订阅者的汇总周期进资讯批。
                    severity=Severity.P0 if item.severity == Severity.P0 else None,
                ),
                now=as_of,
                commit=False,
            )
            if receipt.created:
                published += 1
            else:
                logger.debug("news_flash_dedupe_skip", extra={"news_id": item.id})
        await self._events.commit()
        return published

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
