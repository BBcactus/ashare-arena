"""资讯源适配器：财联社电报 + 华尔街见闻全球 + 同花顺 7×24（三源各自独立）。

为什么三源一起采（决策记录见 `docs/collection-schedule.md`）：
- 财联社 richness 最高（`subjects` 带 A 股题材），A 股盘中消息最快，是展示主源；
- 华尔街见闻只有海外 / 宏观 / 大宗，没有 A 股题材标签（`sectors` 常为空是预期，不伪造），
  补隔夜外盘与全球宏观；
- 同花顺 7×24 是纯 JSON、无需签名，字段带 title/digest/ctime/tags/stock，补国内公司新闻。
- 三者互不依赖：一源失败由用例记 gap，其余照常落库。

落库口径（`news` 表）：`id=<源>-<源 id>`（`cls-` / `wscn-` / `ths-`），三源可共存；
`topics` 统一存 `{"sectors": [...], "stocks": [...], "level": ...}`（历史数据口径），
不因新增源改形状；`published_at` 用源站时间戳
（cls 的 `ctime` / wscn 的 `display_time` / ths 的 `ctime`），不拿采集时刻冒充。

财联社 sign（`md5(sha1(按 key 升序拼的 query))`）是网页端公开算法不是密钥；但上游换过算法
（旧算法报 errno 10012），`errno` 非 "0"/"None" 时直接抛 `DataUnavailable`，**不重试**。
"""
from __future__ import annotations

import asyncio
import hashlib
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

CLS_NEWS_URL = "https://www.cls.cn/v1/roll/get_roll_list"
#: 财联社电报详情页（源 item 没有 url，只有 api3 分享页；详情页是稳定模板，
#: 2026-12-05 实抓 `https://www.cls.cn/detail/{id}` 返回 200，优先落它）
CLS_DETAIL_URL = "https://www.cls.cn/detail/"
CLS_NEWS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://www.cls.cn/telegraph",
    "Accept": "application/json, text/plain, */*",
}

# 华尔街见闻的 API 域名换过一族：旧域 `api-one.wallstcn.com` 2026-11 前后退役
# （公共 DNS 直接 NXDOMAIN、TLS 握手连不上，见 item 271 的实测记录），官方站点现用
# `*-wscn.awtmt.com`（行情 `api-ddc-wscn` / 图片 `wpimg-wscn` / 快讯 `api-one-wscn`）。
# 保留旧域作备用：换域属于「域名级故障」，按顺序各试一次，比把整源判死更稳
# （源挂了会让宏观/海外消息整段缺口，而国家队稳市这类消息只有这个源快）。
WSCN_NEWS_URLS = (
    "https://api-one-wscn.awtmt.com/apiv1/content/lives",
    "https://api-one.wallstcn.com/apiv1/content/lives",
)
#: 主域（单测与旧引用按这个名字断言；多域顺序在 `WSCN_NEWS_URLS`）
WSCN_NEWS_URL = WSCN_NEWS_URLS[0]
WSCN_NEWS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://wallstreetcn.com/live/global",
    "Accept": "application/json, text/plain, */*",
}

# 上游单页上限 50，调大也无效；财联社不支持翻页，50 条约覆盖 2 小时
_PAGE_SIZE_MAX = 50
# 「A股」「港股」这类是市场标签，不是题材
_MARKET_TAGS = frozenset({"A股", "港股", "美股", "期货", "外汇", "基金"})
_CODE_RE = re.compile(r"(\d{6})")
_INLINE_TITLE_RE = re.compile(r"^【([^】]{2,80})】")

# 财联社 `subjects` 混着编辑部分类（栏目名），不是题材；不滤掉题材榜前十全是栏目。
_COLUMN_RE = re.compile(
    r"(情报|速递|动态|观察|直播|雷达|聚焦|点评|异动|周报|日报|早报|午评|收评|前瞻|公告速递|盘面)"
)
_COLUMN_NAMES = frozenset(
    {
        "回购股票",
        "A股公告速递",
        "TMT行业观察",
        "盘面直播",
        "港股动态",
        "期货市场情报",
        "环球市场情报",
        "能源行业观察",
        "原油市场动态",
        "中东冲突快报",
        "基金动态",
    }
)


def _bare_code(raw: Any) -> str:
    """源站股票代码常带市场前缀（sz002015 / sh600000 / bj830799），只认 6 位数字。"""
    match = _CODE_RE.search(str(raw or ""))
    return match.group(1) if match else ""


def _ts(raw: Any) -> int:
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _http_url(raw: Any) -> str | None:
    """只接受源站给的绝对 http(s) 地址；空值/相对路径一律 None（不拼假链接）。"""
    text = str(raw or "").strip()
    return text if text.startswith(("http://", "https://")) else None


def _inline_title(text: str) -> str:
    match = _INLINE_TITLE_RE.match(text or "")
    return match.group(1) if match else ""


def _is_column_name(name: str) -> bool:
    """财联社栏目名（编辑部分类）不算题材。"""
    return bool(_COLUMN_RE.search(name)) or name in _COLUMN_NAMES


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, str],
    headers: dict[str, str],
    timeout: float,
    retries: int,
    label: str,
) -> dict:
    """带重试的 JSON GET；网络/HTTP 错误重试，JSON 解析失败也重试。"""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            response = await client.get(url, params=params, headers=headers, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            last = exc
            if attempt < retries - 1:
                await asyncio.sleep(0.6 * (attempt + 1))
    raise DataUnavailable(f"{label}请求失败：{last}")


# ---------------------------------------------------------------- 同花顺 7×24


def parse_ths_news(item: dict) -> NewsItem:
    """把同花顺 7×24 的一条原始 item 转成 `NewsItem`（缺 id / 时间就丢）。"""
    raw_id = item.get("id")
    if raw_id in (None, ""):
        raise DataUnavailable("同花顺资讯缺 id")
    title = (item.get("title") or "").strip()
    digest = (item.get("digest") or item.get("short") or "").strip()
    ctime = _ts(item.get("ctime"))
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
        # 同花顺 item 直接给完整 url（实测 2026-12-05 可访问）；缺了留 None，不用 seq 硬拼
        url=_http_url(item.get("url")),
    )


class ThsNewsAdapter:
    """同花顺 7×24 快讯。源站不翻页，只取最新一页。"""

    source_name = "ths"

    def __init__(
        self, client: httpx.AsyncClient, *, timeout: float = 15.0, retries: int = 3
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = retries

    async def fetch_latest(self, *, limit: int = _PAGE_SIZE_MAX) -> list[NewsItem]:
        page_size = max(1, min(int(limit), _PAGE_SIZE_MAX))
        params = {"page": "1", "tag": "", "track": "website", "pagesize": str(page_size)}
        payload = await _get_json(
            self._client,
            THS_NEWS_URL,
            params=params,
            headers=THS_NEWS_HEADERS,
            timeout=self._timeout,
            retries=self._retries,
            label="同花顺 7×24 ",
        )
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


# ---------------------------------------------------------------- 财联社电报


def cls_sign(params: dict[str, str]) -> str:
    """财联社网页端公开签名：md5(sha1(按 key 升序拼的 query))。"""
    query = "&".join(f"{key}={params[key]}" for key in sorted(params))
    return hashlib.md5(hashlib.sha1(query.encode()).hexdigest().encode()).hexdigest()


def parse_cls_news(item: dict) -> NewsItem:
    """财联社电报一条 → NewsItem（缺 id / 时间就丢；栏目名不算题材）。"""
    raw_id = item.get("id")
    if raw_id in (None, ""):
        raise DataUnavailable("财联社资讯缺 id")
    content = (item.get("content") or "").strip()
    title = (item.get("title") or "").strip() or _inline_title(content)
    ctime = _ts(item.get("ctime"))
    if ctime <= 0:
        raise DataUnavailable(f"财联社资讯缺时间戳: {raw_id!r}")

    sectors: list[dict] = []
    seen: set[str] = set()
    for subject in item.get("subjects") or []:
        if not isinstance(subject, dict):
            continue
        name = (subject.get("subject_name") or "").strip()
        if name and name not in seen and not _is_column_name(name):
            seen.add(name)
            sectors.append({"name": name})

    stocks: list[dict] = []
    for stock in item.get("stock_list") or []:
        if not isinstance(stock, dict):
            continue
        code = _bare_code(stock.get("StockID") or stock.get("code") or "")
        if code:
            stocks.append({"code": code, "name": stock.get("name") or ""})

    level = str(item.get("level") or "C").upper()
    return NewsItem(
        id=f"cls-{raw_id}",
        source="cls",
        title=title or content[:40],
        content=content or title or None,
        topics={"sectors": sectors, "stocks": stocks, "level": level},
        published_at=datetime.fromtimestamp(ctime, tz=CN_TZ),
        # 源站 item 只有 shareurl（api3 分享页）；电报详情页 /detail/{id} 是稳定模板，
        # 实测可访问（2026-12-05 200），比 shareurl 更适合落库当原文入口。
        url=f"{CLS_DETAIL_URL}{raw_id}",
    )


class ClsNewsAdapter:
    """财联社电报。不支持翻页，`rn` 上限 50（约 2 小时）；errno 异常不重试。"""

    source_name = "cls"

    def __init__(
        self, client: httpx.AsyncClient, *, timeout: float = 15.0, retries: int = 3
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = retries

    async def fetch_latest(self, *, limit: int = _PAGE_SIZE_MAX) -> list[NewsItem]:
        rn = max(1, min(int(limit), _PAGE_SIZE_MAX))
        params = {
            "app": "CailianpressWeb",
            "os": "web",
            "sv": "7.7.5",
            "rn": str(rn),
        }
        params["sign"] = cls_sign(params)
        payload = await _get_json(
            self._client,
            CLS_NEWS_URL,
            params=params,
            headers=CLS_NEWS_HEADERS,
            timeout=self._timeout,
            retries=self._retries,
            label="财联社资讯",
        )
        errno = str(payload.get("errno"))
        if errno not in ("0", "None"):
            # 上游换签名算法（10012）等：直接放弃本源，重试也无用
            raise DataUnavailable(
                f"财联社 errno={payload.get('errno')} msg={payload.get('msg')}"
            )

        items = ((payload.get("data") or {}).get("roll_data")) or []
        if not items:
            raise DataUnavailable("财联社资讯为空")

        parsed: list[NewsItem] = []
        for item in items:
            try:
                parsed.append(parse_cls_news(item))
            except DataUnavailable:
                continue
        if not parsed:
            raise DataUnavailable("财联社资讯全不可解析")
        return parsed


# ---------------------------------------------------------------- 华尔街见闻


def parse_wscn_news(item: dict) -> NewsItem:
    """华尔街见闻全球快讯一条 → NewsItem（无 A 股题材时 sectors 为空，属预期）。"""
    raw_id = item.get("id")
    if raw_id in (None, ""):
        raise DataUnavailable("华尔街见闻资讯缺 id")
    text = (item.get("content_text") or "").strip()
    title = (item.get("title") or item.get("highlight_title") or "").strip()
    display_time = _ts(item.get("display_time"))
    if display_time <= 0:
        raise DataUnavailable(f"华尔街见闻资讯缺时间戳: {raw_id!r}")

    sectors: list[dict] = []
    seen: set[str] = set()
    for tag in list(item.get("related_themes") or []) + list(item.get("tags") or []):
        name = tag.get("name") if isinstance(tag, dict) else str(tag or "")
        name = (name or "").strip()
        if name and name not in seen:
            seen.add(name)
            sectors.append({"name": name})

    stocks: list[dict] = []
    for symbol in item.get("symbols") or []:
        if not isinstance(symbol, dict):
            continue
        code = _bare_code(symbol.get("code") or symbol.get("symbol") or "")
        if code:
            stocks.append({"code": code, "name": symbol.get("name") or ""})

    # score 越高越重要（1 普通、2 以上偏重要）；海外消息宁可少标红
    score = _ts(item.get("score"))
    return NewsItem(
        id=f"wscn-{raw_id}",
        source="wscn",
        title=title or _inline_title(text) or text[:40],
        content=text or title or None,
        topics={"sectors": sectors, "stocks": stocks, "level": str(score)},
        published_at=datetime.fromtimestamp(display_time, tz=CN_TZ),
        # 源站 `uri` 已是绝对地址（https://wallstreetcn.com/livenews/{id}），实测 2026-12-05 可访问
        url=_http_url(item.get("uri")),
    )


class WscnNewsAdapter:
    """华尔街见闻全球快讯（海外 / 宏观 / 大宗）。"""

    source_name = "wscn"

    def __init__(
        self, client: httpx.AsyncClient, *, timeout: float = 15.0, retries: int = 3
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = retries

    async def fetch_latest(self, *, limit: int = 30) -> list[NewsItem]:
        page_size = max(1, min(int(limit), _PAGE_SIZE_MAX))
        params = {
            "channel": "global-channel",
            "client": "pc",
            "limit": str(page_size),
        }
        # 多域时每个域只试一次：域名退役/证书失效不是瞬时抖动，重试只会把这一轮
        # 采集拖长几十秒；下一轮（3 分钟）本身就是天然重试，幂等靠 news 主键兜底。
        retries = self._retries if len(WSCN_NEWS_URLS) == 1 else 1
        payload: dict | None = None
        failure: DataUnavailable | None = None
        for url in WSCN_NEWS_URLS:
            try:
                payload = await _get_json(
                    self._client,
                    url,
                    params=params,
                    headers=WSCN_NEWS_HEADERS,
                    timeout=self._timeout,
                    retries=retries,
                    label="华尔街见闻资讯",
                )
            except DataUnavailable as exc:
                failure = exc
                continue
            # 空页也换域：「这个域返回空」与「这个域不可用」在运维上是同一件事，
            # 别让一个返回 200 但没数据的域把整源堵死
            if not ((payload.get("data") or {}).get("items")):
                failure = DataUnavailable("华尔街见闻资讯为空")
                payload = None
                continue
            break
        if payload is None:
            raise failure or DataUnavailable("华尔街见闻资讯不可用")

        items = ((payload.get("data") or {}).get("items")) or []

        parsed: list[NewsItem] = []
        for item in items:
            try:
                parsed.append(parse_wscn_news(item))
            except DataUnavailable:
                continue
        if not parsed:
            raise DataUnavailable("华尔街见闻资讯全不可解析")
        return parsed
