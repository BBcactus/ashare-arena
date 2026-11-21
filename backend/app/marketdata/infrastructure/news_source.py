"""同花顺 7×24 资讯适配器（原生实现，单一资讯源）。

为什么选同花顺 7×24，而不是做三源聚合（见 `docs/collection-schedule.md` 决策记录）：
- 财联社 richness 最高（题材 subjects），但接口要本地现算 sign（`md5(sha1(按 key 升序的
  query))`），上游换过算法（errno 10012），且**不支持翻页**，最脆弱；
- 东财快讯是 HTML 包 JSON，且无级别 / 板块 / 股票字段，只能兜底；
- 同花顺 7×24 是纯 JSON、**无需签名**，字段带 title/digest/ctime/tags/stock，最可靠。

单一源即可满足 `news_get` 不恒空的缺口；三源聚合、情感分析、推送都不在本切片范围。

落库口径（`news` 表）：`id=ths-<id>`、`source=ths`、`topics` 存
`{"sectors": [...], "stocks": [...], "level": ...}`（与 `scripts/import_from_longtou.py`
一致），`published_at` 用源站 `ctime`（事实时点，不拿采集时刻冒充）。
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

import httpx

from app.marketdata.domain.models import NewsItem
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

THS_NEWS_URL = "https://news.10jqka.com.cn/tapp/news/push/stock/"
THS_NEWS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://news.10jqka.com.cn/realtimenews.html",
    "Accept": "application/json, text/plain, */*",
}
# 上游单页上限 50，调大也无效
_PAGE_SIZE_MAX = 50
# 「A股」「港股」这类是市场标签，不是题材
_MARKET_TAGS = frozenset({"A股", "港股", "美股", "期货", "外汇", "基金"})
_CODE_RE = re.compile(r"(\d{6})")


def _bare_code(raw: Any) -> str:
    """同花顺 stockCode 常带市场前缀（sz002015 / sh600000），K 线接口只认 6 位数字。"""
    match = _CODE_RE.search(str(raw or ""))
    return match.group(1) if match else ""


def parse_ths_news(item: dict) -> NewsItem:
    """把同花顺 7×24 的一条原始 item 转成 `NewsItem`（缺 id / 时间就丢）。"""
    raw_id = item.get("id")
    if raw_id in (None, ""):
        raise DataUnavailable("同花顺资讯缺 id")
    title = (item.get("title") or "").strip()
    digest = (item.get("digest") or item.get("short") or "").strip()
    try:
        ctime = int(item.get("ctime") or 0)
    except (TypeError, ValueError):
        ctime = 0
    if ctime <= 0:
        raise DataUnavailable(f"同花顺资讯缺时间戳: {raw_id!r}")

    sectors: list[dict] = []
    for tag in item.get("tags") or []:
        name = (tag or {}).get("name") if isinstance(tag, dict) else ""
        if name and name not in _MARKET_TAGS:
            sectors.append({"name": name})

    stocks: list[dict] = []
    for stock in item.get("stock") or []:
        if not isinstance(stock, dict):
            continue
        code = _bare_code(stock.get("stockCode") or stock.get("code") or "")
        if code:
            stocks.append({"code": code, "name": stock.get("name") or ""})

    return NewsItem(
        id=f"ths-{raw_id}",
        source="ths",
        title=title or digest[:40],
        content=digest or title or None,
        topics={"sectors": sectors, "stocks": stocks, "level": str(item.get("color") or "")},
        published_at=datetime.fromtimestamp(ctime, tz=CN_TZ),
    )


class ThsNewsAdapter:
    """同花顺 7×24 快讯。源站不翻页，只取最新一页。"""

    def __init__(
        self, client: httpx.AsyncClient, *, timeout: float = 15.0, retries: int = 3
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = retries

    async def fetch_latest(self, *, limit: int = _PAGE_SIZE_MAX) -> list[NewsItem]:
        page_size = max(1, min(int(limit), _PAGE_SIZE_MAX))
        payload = await self._get(page_size)
        items = ((payload.get("data") or {}).get("list")) or []
        if not items:
            raise DataUnavailable("同花顺 7×24 资讯为空")

        parsed: list[NewsItem] = []
        for item in items:
            try:
                parsed.append(parse_ths_news(item))
            except DataUnavailable:
                # 单条脏数据不放弃整页
                continue
        if not parsed:
            raise DataUnavailable("同花顺 7×24 资讯全不可解析")
        return parsed

    async def _get(self, page_size: int) -> dict:
        params = {"page": 1, "tag": "", "track": "website", "pagesize": page_size}
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = await self._client.get(
                    THS_NEWS_URL,
                    params=params,
                    headers=THS_NEWS_HEADERS,
                    timeout=self._timeout,
                )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last = exc
                if attempt < self._retries - 1:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise DataUnavailable(f"同花顺 7×24 请求失败：{last}")
