"""同花顺涨停揭秘适配器：涨停原因（「A+B+C」标签串）。

东财 push2ex 涨停池只有 `hybk` 行业，拼不出「东方系+百货零售+儿科医疗」这种原因串；
带这句的是同花顺 `data.10jqka.com.cn/dataapi/limit_up/limit_up_pool` 的 `reason_type`。
纪律：原样存整串 + 拆成 tags，不拿它覆盖 zt_pool 的首封/板数（两边口径可能差一天）。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any

import httpx

from app.marketdata.domain.models import ZtReason
from app.marketdata.infrastructure.circuit import UpstreamBlocked
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ, now_utc

ZT_REASON_URL = "https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool"
ZT_REASON_FIELD = (
    "199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004"
)
ZT_REASON_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://data.10jqka.com.cn/market/ztgc/",
    "Accept": "application/json, text/plain, */*",
}
_PAGE_SIZE = 200
_MAX_PAGES = 6


def _seal_time(value: Any) -> str | None:
    """上游 first_limit_up_time 是 unix 秒，转 HH:MM:SS；不是数字就原样返回。"""
    if not value:
        return None
    try:
        return datetime.fromtimestamp(int(value), CN_TZ).strftime("%H:%M:%S")
    except (TypeError, ValueError, OSError):
        return str(value)


def parse_zt_reason(
    item: dict[str, Any], *, trade_date: date, ingested_at: datetime
) -> ZtReason:
    raw_code = str(item.get("code") or "").strip()
    if not raw_code.isdigit():
        raise DataUnavailable(f"涨停原因缺代码: {item.get('code')!r}")
    reason = (item.get("reason_type") or "").strip() or None
    tags = tuple(t.strip() for t in (reason or "").split("+") if t.strip())
    return ZtReason(
        trade_date=trade_date,
        code=raw_code.zfill(6),
        name=str(item.get("name") or "").strip(),
        reason=reason,
        tags=tags,
        limit_up_type=item.get("limit_up_type") or None,
        high_days=item.get("high_days") or None,
        first_seal=_seal_time(item.get("first_limit_up_time")),
        as_of=datetime.now(tz=CN_TZ).replace(microsecond=0),
        ingested_at=ingested_at,
    )


class ThsZtReasonAdapter:
    """同花顺涨停揭秘。偶尔直接断 TLS（SSLEOF），这里重试两次。"""

    def __init__(self, client: httpx.AsyncClient, *, timeout: float = 15.0, retries: int = 3):
        self._client = client
        self._timeout = timeout
        self._retries = retries

    async def get_zt_reasons(self, trade_date: date) -> list[ZtReason]:
        ingested = now_utc()
        rows: list[dict[str, Any]] = []
        total = 0
        for page in range(1, _MAX_PAGES + 1):
            payload = await self._get(trade_date, page)
            data = payload.get("data") or {}
            info = data.get("info") or []
            if page == 1:
                total = int((data.get("page") or {}).get("total") or 0)
            rows.extend(info)
            if not info or len(rows) >= total:
                break
        if not rows:
            raise DataUnavailable(f"同花顺涨停原因为空：{trade_date}")
        parsed: list[ZtReason] = []
        for item in rows:
            try:
                parsed.append(parse_zt_reason(item, trade_date=trade_date, ingested_at=ingested))
            except DataUnavailable:
                continue
        if not parsed:
            raise DataUnavailable(f"同花顺涨停原因不可解析：{trade_date}")
        return parsed

    async def _get(self, trade_date: date, page: int) -> dict[str, Any]:
        params = {
            "page": page,
            "limit": _PAGE_SIZE,
            "field": ZT_REASON_FIELD,
            "filter": "HS,GEM2STAR",
            "order_field": "330324",
            "order_type": 0,
            "date": trade_date.strftime("%Y%m%d"),
        }
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = await self._client.get(
                    ZT_REASON_URL,
                    params=params,
                    headers=ZT_REASON_HEADERS,
                    timeout=self._timeout,
                )
                response.raise_for_status()
                return response.json()
            except UpstreamBlocked as exc:
                # 熔断冷却 / 限速等待超时：一个字节都没发，别再退避重试
                last = exc
                break
            except (httpx.HTTPError, ValueError) as exc:
                last = exc
                if attempt < self._retries - 1:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise DataUnavailable(f"同花顺涨停原因请求失败：{last}")
