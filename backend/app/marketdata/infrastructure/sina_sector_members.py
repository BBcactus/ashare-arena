"""新浪行业成分等价源（P4b，能力 `SECTOR_MEMBERS`）。

**为什么走新浪**：东财 `push2 clist fs=b:BKxxxx` 在本机 TLS 断连；新浪
`Market_Center.getHQNodeData` 是 JSON（不是 HTML），每页 100 只，字段干净，
是行业成分的首选等价源（调研 §5）。

**前提**：四套板块代码命名空间互不兼容（`docs/design/marketdata-alt-source-feasibility.md`
§0.1.3），本适配器接受两种入参：

- `new_*`（新浪自己的 node）——直连；
- `BKxxxx`（东财代码）——查 `sector_code_map.json` 的名称映射，**按名称对齐，不按代码直连**；
  映射表没有的板块抛 `SourceNotApplicable`（让路由换同花顺/东财，而不是静默空）。

**单位**（调研 §0.1.5）：`trade` 原始价（元）、`changepercent` 百分数、`amount` 元、
`turnoverratio` 百分数——**不 ×100**。

**口径缺口**：新浪只有行业、没有概念板块；停牌股 `trade` 为空按 0 落（与东财 `SectorMember`
口径一致，端口契约里 `price/change_pct/amount/turnover_pct` 非空）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any

import httpx

from app.marketdata.domain.models import SectorFlow, SectorMember
from app.marketdata.infrastructure.sector_code_map import load_sector_code_map
from app.marketdata.infrastructure.sina import SinaSectorAdapter
from app.shared.infra.cache import TTLCache
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

SINA_NODE_DATA_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeData"
)
SINA_NODE_PAGE_SIZE = 100
SINA_NODE_MAX_PAGES = 100
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://finance.sina.com.cn/",
}


def _dec(value: Any) -> Decimal | None:
    text = str(value if value is not None else "").strip()
    if text in ("", "-", "--", "None", "null"):
        return None
    try:
        return Decimal(text)
    except ArithmeticError:
        return None


def _ratio(value: Any) -> Decimal | None:
    number = _dec(value)
    if number is None:
        return None
    return (number / Decimal(100)).quantize(Decimal("0.0001"))


def resolve_sina_node(sector_code: str) -> str:
    """东财 `BKxxxx` / 新浪 `new_*` → 新浪 node；无等价项抛 `SourceNotApplicable`。"""
    code = (sector_code or "").strip()
    if code.startswith("new_"):
        return code
    if code.upper().startswith("BK"):
        candidate = load_sector_code_map().candidate_for(code, "sina")
        if candidate is None:
            raise SourceNotApplicable(
                f"新浪行业成分没有 {code} 的等价板块（映射表未覆盖：新浪只做行业、无概念）"
            )
        return candidate.code
    raise SourceNotApplicable(f"新浪行业成分只接受 new_* 板块 node 或东财 BKxxxx：{sector_code!r}")


def parse_sina_members(payload: str, *, sector_code: str) -> list[SectorMember]:
    """解析 `getHQNodeData` 的 JSON 数组。空 / `null` / 非数组一律不可用。"""
    text = (payload or "").strip()
    if not text:
        raise DataUnavailable(f"新浪行业成分返回为空：{sector_code}")
    try:
        rows = json.loads(text)
    except ValueError as exc:
        raise DataUnavailable(f"新浪行业成分 JSON 解析失败：{exc}") from exc
    if rows is None:
        raise DataUnavailable(f"新浪行业成分 node 不存在：{sector_code}")
    if not isinstance(rows, list):
        raise DataUnavailable(f"新浪行业成分返回不是数组：{sector_code}")
    members: list[SectorMember] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_code = str(row.get("code") or row.get("symbol") or "").strip()
        try:
            code = normalize_code(raw_code)
        except InvalidArgument:
            logger.debug("新浪行业成分跳过非法代码：%r", raw_code)
            continue
        members.append(
            SectorMember(
                sector_code=sector_code,
                code=code,
                name=str(row.get("name") or "").strip(),
                price=_dec(row.get("trade")) or Decimal(0),
                change_pct=_ratio(row.get("changepercent")) or Decimal(0),
                amount=_dec(row.get("amount")) or Decimal(0),
                turnover_pct=_ratio(row.get("turnoverratio")) or Decimal(0),
            )
        )
    return members


class SinaSectorMemberAdapter:
    """新浪行业成分（`SECTOR_MEMBERS` 的行业部分实现）。

    `get_sector_flow` 委托 `SinaSectorAdapter`：探活（`_probe_sector_members`）先要
    一份行业板块清单，再从里面取 `sector_code` 去拉成分。
    """

    source = "sina"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        timeout: float = 8.0,
        page_delay: float = 0.0,
        max_pages: int = SINA_NODE_MAX_PAGES,
    ) -> None:
        self._client = client
        self._raw = raw_store
        self._sector = SinaSectorAdapter(client, raw_store=raw_store, cache=cache, timeout=timeout)
        self._timeout = timeout
        self._page_delay = page_delay
        self._max_pages = max(1, max_pages)

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        return await self._sector.get_sector_flow(kind)

    async def get_sector_members(self, sector_code: str) -> list[SectorMember]:
        node = resolve_sina_node(sector_code)
        members: list[SectorMember] = []
        for page in range(1, self._max_pages + 1):
            payload = await self._fetch_page(node, page)
            chunk = parse_sina_members(payload, sector_code=sector_code)
            members.extend(chunk)
            if len(chunk) < SINA_NODE_PAGE_SIZE:
                break
            if self._page_delay:
                await asyncio.sleep(self._page_delay)
        if not members:
            raise DataUnavailable(f"新浪行业成分不可解析：{sector_code}")
        return members

    async def _fetch_page(self, node: str, page: int) -> str:
        params: dict[str, str | int] = {
            "page": page,
            "num": SINA_NODE_PAGE_SIZE,
            "sort": "symbol",
            "asc": 1,
            "node": node,
        }
        try:
            response = await self._client.get(
                SINA_NODE_DATA_URL,
                params=params,
                headers=SINA_HEADERS,
                timeout=self._timeout,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise DataUnavailable(f"新浪行业成分请求失败：{node} page={page}：{exc}") from exc
        text = response.text
        if self._raw is not None:
            try:
                await self._raw.save(
                    "sina",
                    "sector_members",
                    request={"node": node, "page": page},
                    payload=text,
                )
            except OSError as exc:  # 落盘失败不影响解析
                logger.error("raw store write failed: %s", exc)
        return text
