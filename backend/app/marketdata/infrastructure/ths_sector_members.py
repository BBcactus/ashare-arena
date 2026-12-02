"""同花顺板块成分等价源（P4b，能力 `SECTOR_MEMBERS`，概念部分的唯一等价源）。

**为什么只能 HTML**：东财 `push2 clist fs=b:BKxxxx` 在本机 TLS 断连；新浪
`getHQNodeData` 只有行业、没有概念；雪球没有成分接口（调研 §5）。同花顺
`q.10jqka.com.cn` 是 HTML 表格页——**能选 JSON 就不选 HTML** 的例外，必须写清脆弱点。

**解析脆弱点与降级**（调研 §5 / §0.1.6）：

- 页面 **GBK** 编码、1–4MB 单页；用 `content.decode("gbk", errors="replace")`；
- 每页 20 行，分页靠 `.../detail/code/{code}/page/{n}/`（`page_info` 给总页数）；
- 表格 14 列：序号 / 代码 / 名称 / 现价 / 涨跌幅(%) / 涨跌 / 涨速(%) / 换手(%) /
  量比 / 振幅(%) / 成交额 / 流通股 / 流通市值 / 市盈率；
- **成交额带「亿」「万」后缀**（调研 §0.1.5 的「亿元」坑），必须换算成元；
- 缺失值是 `--`，**不能当 0**——但 `SectorMember` 的四个数值字段非空，按东财
  `get_sector_members` 的既定口径（缺则 0），并在 `limitations` 里写明；
- 版面改版、反爬（验证码/302）、分页结构变化都会让正则失配 → 解析出行数为 0 时
  抛 `DataUnavailable`，由路由换源，**不返回伪造空列表**。

**代码体系**：同花顺行业 `881xxx`、概念 `30xxxx`（详情页内含 `885xxx` 指数码）。
本适配器接受东财 `BKxxxx`（查 `sector_code_map.json` 按名称映射）或同花顺自己的
`881xxx` / `30xxxx`，其它抛 `SourceNotApplicable`。
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
from decimal import Decimal
from typing import Any

import httpx

from app.marketdata.domain.models import SectorFlow, SectorMember
from app.marketdata.infrastructure.sector_code_map import load_sector_code_map
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, SourceNotApplicable
from app.shared.kernel.time import now_cn, now_utc
from app.shared.kernel.trading_rules import normalize_code

logger = logging.getLogger(__name__)

THS_INDUSTRY_LIST_URL = "https://q.10jqka.com.cn/thshy/"
THS_CONCEPT_LIST_URL = "https://q.10jqka.com.cn/gn/"
THS_INDUSTRY_DETAIL_URL = "https://q.10jqka.com.cn/thshy/detail/code/{code}/"
THS_CONCEPT_DETAIL_URL = "https://q.10jqka.com.cn/gn/detail/code/{code}/"
THS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://q.10jqka.com.cn/",
}

KINDS = ("industry", "concept")
_LIST_LINK_RE = re.compile(
    r'href="https?://q\.10jqka\.com\.cn/(?:thshy|gn)/detail/code/(\d{6})/"[^>]*>([^<]{1,30})<'
)
_PAGE_INFO_RE = re.compile(r'class="page_info">\s*(\d+)\s*/\s*(\d+)\s*<')
_TBODY_RE = re.compile(r"<tbody>(.*?)</tbody>", re.DOTALL)
_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.DOTALL)
_CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

_AMOUNT_UNITS = {"亿": Decimal(10**8), "万": Decimal(10**4)}
#: 表格列位置（序号=0 起）：代码 1、名称 2、现价 3、涨跌幅 4、换手 7、成交额 10。
_COL_CODE = 1
_COL_NAME = 2
_COL_PRICE = 3
_COL_CHANGE_PCT = 4
_COL_TURNOVER = 7
_COL_AMOUNT = 10
_MIN_COLUMNS = _COL_AMOUNT + 1


def _text(cell: str) -> str:
    return html_lib.unescape(_TAG_RE.sub("", cell)).strip()


def _dec(value: Any) -> Decimal | None:
    text = str(value if value is not None else "").strip().replace(",", "")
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


def amount_yuan(value: Any) -> Decimal | None:
    """同花顺成交额 → 元。`3.83亿` → 383000000；`4200.5万` → 42005000；`--` → None。"""
    text = str(value if value is not None else "").strip().replace(",", "")
    if text in ("", "-", "--", "None", "null"):
        return None
    unit = _AMOUNT_UNITS.get(text[-1])
    if unit is not None:
        text = text[:-1]
    else:
        unit = Decimal(1)
    number = _dec(text)
    return None if number is None else number * unit


def resolve_ths_code(sector_code: str) -> tuple[str, str]:
    """东财 `BKxxxx` / 同花顺 `881xxx`·`30xxxx` → (kind, 同花顺代码)。"""
    code = (sector_code or "").strip()
    if code.isdigit() and len(code) == 6:
        if code.startswith("881"):
            return "industry", code
        if code.startswith("30"):
            return "concept", code
        raise SourceNotApplicable(
            f"同花顺板块成分只认 881xxx（行业）与 30xxxx（概念）：{sector_code!r}"
        )
    if code.upper().startswith("BK"):
        candidate = load_sector_code_map().candidate_for(code, "ths")
        if candidate is None:
            raise SourceNotApplicable(f"同花顺板块成分没有 {code} 的等价板块（映射表未覆盖该名称）")
        return ("industry" if candidate.code.startswith("881") else "concept"), candidate.code
    raise SourceNotApplicable(f"同花顺板块成分只接受 881xxx/30xxxx 或东财 BKxxxx：{sector_code!r}")


def parse_list(text: str) -> list[tuple[str, str]]:
    """板块清单页 → [(代码, 名称)]（去重保序）。"""
    seen: dict[str, str] = {}
    for code, name in _LIST_LINK_RE.findall(text):
        seen.setdefault(code, html_lib.unescape(name).strip())
    return list(seen.items())


def parse_page_count(text: str) -> int:
    """`page_info` 的「1/35」→ 35；没有分页信息按 1 页。"""
    match = _PAGE_INFO_RE.search(text)
    if match is None:
        return 1
    return max(1, int(match.group(2)))


def parse_members(text: str, *, sector_code: str) -> list[SectorMember]:
    """详情页 → 成分股。表格结构变化时返回空列表，由调用方判不可用。"""
    body = _TBODY_RE.search(text)
    if body is None:
        return []
    members: list[SectorMember] = []
    for row in _ROW_RE.findall(body.group(1)):
        cells = [_text(cell) for cell in _CELL_RE.findall(row)]
        if len(cells) < _MIN_COLUMNS:
            continue
        raw_code = cells[_COL_CODE]
        try:
            code = normalize_code(raw_code)
        except InvalidArgument:
            logger.debug("同花顺板块成分跳过非法代码：%r", raw_code)
            continue
        name = cells[_COL_NAME]
        if not name:
            continue
        members.append(
            SectorMember(
                sector_code=sector_code,
                code=code,
                name=name,
                price=_dec(cells[_COL_PRICE]) or Decimal(0),
                change_pct=_ratio(cells[_COL_CHANGE_PCT]) or Decimal(0),
                amount=amount_yuan(cells[_COL_AMOUNT]) or Decimal(0),
                turnover_pct=_ratio(cells[_COL_TURNOVER]) or Decimal(0),
            )
        )
    return members


class ThsSectorMemberAdapter:
    """同花顺行业/概念成分（`SECTOR_MEMBERS` 的概念部分实现，HTML）。

    `get_sector_flow` 走板块清单页（`/thshy/`、`/gn/`），只给代码 + 名称；
    资金流字段上游没有 → `net_inflow=None` + `level.gap`，**不当 0**。
    """

    source = "ths"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout: float = 20.0,
        retries: int = 2,
        page_delay: float = 0.15,
        max_pages: int = 80,
    ) -> None:
        self._client = client
        self._timeout = timeout
        self._retries = retries
        self._page_delay = page_delay
        self._max_pages = max(1, max_pages)

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        if kind not in KINDS:
            raise SourceNotApplicable(f"同花顺板块资金流只支持 industry/concept：{kind}")
        url = THS_INDUSTRY_LIST_URL if kind == "industry" else THS_CONCEPT_LIST_URL
        text = await self._get(url, label=f"{kind}板块清单")
        sectors = parse_list(text)
        if not sectors:
            raise DataUnavailable(f"同花顺{kind}板块清单不可解析（页面可能改版或触发反爬）")
        as_of = now_cn()
        ingested = now_utc()
        return [
            SectorFlow(
                sector_code=code,
                sector_name=name,
                net_inflow=None,
                level={
                    "gap": "net_inflow_missing",
                    "page": "html_list",
                    "degraded": "同花顺清单页只给板块名，没有主力净流入/涨跌幅",
                },
                as_of=as_of,
                ingested_at=ingested,
                source="ths",
                kind=kind,
            )
            for code, name in sectors
        ]

    async def get_sector_members(self, sector_code: str) -> list[SectorMember]:
        kind, code = resolve_ths_code(sector_code)
        template = THS_INDUSTRY_DETAIL_URL if kind == "industry" else THS_CONCEPT_DETAIL_URL
        first = await self._get(template.format(code=code), label=f"{code} 成分")
        pages = min(parse_page_count(first), self._max_pages)
        members = parse_members(first, sector_code=sector_code)
        for page in range(2, pages + 1):
            if self._page_delay:
                await asyncio.sleep(self._page_delay)
            text = await self._get(
                f"{template.format(code=code)}page/{page}/", label=f"{code} 成分第 {page} 页"
            )
            members.extend(parse_members(text, sector_code=sector_code))
        if not members:
            raise DataUnavailable(
                f"同花顺板块成分不可解析：{sector_code}（页面可能改版或触发反爬）"
            )
        return members

    async def _get(self, url: str, *, label: str) -> str:
        last: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = await self._client.get(url, headers=THS_HEADERS, timeout=self._timeout)
                response.raise_for_status()
                return response.content.decode("gbk", errors="replace")
            except (httpx.HTTPError, UnicodeError) as exc:
                last = exc
                if attempt < self._retries - 1:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise DataUnavailable(f"同花顺{label}请求失败：{last}")
