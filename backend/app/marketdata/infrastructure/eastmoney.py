"""东财公开接口适配器（主源，零密钥）。

全部用 `httpx.AsyncClient` 异步实现。
硬约束（docs/data-source-port.md §五）：
- UTF-8（不是 gbk）；
- 解析全部做容错，**失败抛 DataUnavailable，绝不返回伪造 0**；
- 原始响应先落盘（RawStore），再从解析结果入库；
- 软限流缓存：个股 20s / 快照 60s。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.marketdata.domain import index_catalog
from app.marketdata.domain.gap import LHB_DATA_POINT, PARTIAL_GAP_CODE
from app.marketdata.domain.lhb_primary import select_primary_trade_id
from app.marketdata.domain.models import (
    DailyBar,
    Depth,
    DragonTiger,
    DtStock,
    FlowTick,
    IndexQuote,
    Kline,
    LhbBatch,
    LhbDetail,
    LhbSeat,
    LiveScreenQuote,
    LiveScreenQuoteBatch,
    MarginTradeRow,
    MarketFlowTickBatch,
    MinuteBar,
    News,
    Quote,
    RankingItem,
    RankingPage,
    SectorFlow,
    SectorFlowPoint,
    SectorKlinePoint,
    SectorMember,
    SecurityMaster,
    SecurityStatusSnapshot,
    SprintStock,
    StockExtras,
    StockFlowRow,
    StockThemeRow,
    ValuationBatch,
    ValuationRow,
    ZbStock,
    ZtStock,
)
from app.marketdata.infrastructure.circuit import UpstreamBlocked
from app.shared.infra.cache import TTLCache
from app.shared.infra.calendar import TradingCalendar
from app.shared.infra.raw_store import RawStore
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.time import (
    CN_TZ,
    CONTINUOUS_AM_START,
    MARKET_CLOSE,
    ZT_POOL_READY,
    combine_cn,
    now_cn,
    now_utc,
    parse_hhmmss,
    snapshot_as_of,
    to_cn,
)
from app.shared.kernel.trading_rules import (
    exchange_of,
    is_st,
    limit_prices,
    market_of,
    normalize_code,
)
from app.shared.net import edge

logger = logging.getLogger(__name__)

PUSH2_UT = "fa5fd1943c7b386f172d6893dbfba10b"
ZT_POOL_UT = "7eea3edcaed734bea9cbfc24409ed989"

# 东财专属浏览器指纹：以前放在容器里，所有源共用；现在只跟着东财适配器走。
# 东财对裸 python 客户端会直接断连（实测），带上更稳。
_EM_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    ),
    "Referer": "https://quote.eastmoney.com/",
    "Accept": "application/json, text/plain, */*",
}

_POOL_TOPICS = {
    "zt": "getTopicZTPool",
    "zb": "getTopicZBPool",
    "dt": "getTopicDTPool",
}
_POOL_LABELS = {"zt": "涨停池", "zb": "炸板池", "dt": "跌停池"}
# 三池（涨/炸/跌停）单页条数：上游按 `pagesize` 返回、不封顶，但也不会一次给全，
# 必须按 `Pageindex` 翻页取到 `tc`（总条数）。2026-11-27 实测 `pagesize=300` 只回
# 300 条而 `tc=419`，落库只剩 300 家——页面「涨停 300 家」的根因。
POOL_PAGE_SIZE = 500
# 兜底上限：单日 A 股全部标的也不过 5000 出头，20 页足够；只防上游 `tc` 乱跳导致死循环。
POOL_MAX_PAGES = 20
# 龙虎榜 datacenter 报表分页（C 路线评审 F1）：明细单日可 >500 行、席位报表每条记录
# 最多 10 行，写死第一页会静默截断。上限取 40 页 = 2 万行/报表，远超单日实际量，
# 只防上游 `count` 乱跳；触顶仍未取尽由 `_lhb_rows` 显式记 partial，不当完整。
LHB_PAGE_SIZE = 500
LHB_MAX_PAGES = 40

QUOTE_FIELDS = "f43,f44,f45,f46,f47,f48,f57,f58,f59,f60,f86,f169,f170"
# ulist.np/get 的字段编号与 stock/get 不同：f2 现价 / f3 涨跌幅% / f12 代码 /
# f14 名称 / f17 开 / f15 高 / f16 低 / f18 昨收 / f124 快照时间戳。
ULIST_FIELDS = "f2,f3,f5,f6,f8,f12,f14,f15,f16,f17,f18,f124"
# 指数实时报价字段：f2 现价 / f3 涨跌幅% / f4 涨跌额 / f6 成交额 / f12 代码 /
# f13 市场 / f14 名称 / f15 高 / f16 低 / f17 开 / f18 昨收 / f124 行情时间戳。
# 指数与个股在 `ulist` 里的字段编号一致，但指数不看涨跌停、也不要求有成交量。
INDEX_QUOTE_FIELDS = "f2,f3,f4,f6,f12,f13,f14,f15,f16,f17,f18,f124"
# 指数盘中实时缓存 10s：与前端 `/market/indexes` 的轮询同频。刻意不复用全局
# `quote_ttl`（20s）——顶栏/大盘卡需要更快跟上分时，个股行情不需要。
INDEX_QUOTE_TTL = 10.0
# 个股详情附加字段：换手率/市盈率/量比/总市值/流通市值/市净率/主力净流入/行业
PROFILE_FIELDS = "f8,f9,f10,f12,f20,f21,f23,f62,f100"
# 日频估值/量比/市值（S2，fact_valuation）：f9 市盈率(TTM) / f23 市净率 / f10 量比 /
# f20 总市值(元) / f21 流通市值(元)；f2 现价 / f12 代码 / f13 市场 / f124 快照时点。
# 2026-12-09 实测：单批 500 只仍 200（500 只里 6 只退市无返回），800 只 URL 过长 414；
# 全市场 60 批 × 2.6s，连跑两轮无 429。
VALUATION_FIELDS = "f2,f9,f10,f12,f13,f20,f21,f23,f124"
#: 设计 §4.1 的批量口径：100 只/批；实测 300 只也稳定，但 100 留足余量。
VALUATION_BATCH_SIZE = 100
#: 单批失败后的重试间隔（设计 §4.1：5s / 30s / 2min）。
VALUATION_RETRY_DELAYS: tuple[float, ...] = (5.0, 30.0, 120.0)
#: 连续这么多批重试后仍失败就停手：上游整段不可用时，不能把 60 批 × 155s 全等完。
VALUATION_MAX_CONSECUTIVE_FAILURES = 3
# 盘中选股扫描（S1，live-market-screen §4.2）：f2 现价 / f3 涨跌幅% / f5 成交量(手) /
# f6 成交额(元) / f10 量比 / f12 代码 / f14 名称 / f18 昨收 / f124 快照时点。与
# `ULIST_FIELDS` 的区别是多要 f10（量比）；f5 是手，解析时 ×100 换成股。
# S1-fix（S0 spike）：批量取数从 `ulist.np/get`（间歇整段断连）改为 `clist/get`
# 全市场分页——clist 是 sector-flow-live 每 2 分钟在跑的稳定路径，同样返回
# f18/f124（2026-12-11 实测 100/100 行非空）。
LIVE_SCREEN_FIELDS = "f2,f3,f5,f6,f10,f12,f14,f15,f16,f17,f18,f124"
#: `clist/get` 分页并发上限：60 页串行要 ~20s，超出一拍预算；并发 8 实测 ~2s。
LIVE_SCREEN_PAGE_CONCURRENCY = 8
#: 翻页兜底上限：全市场 A 股 ~6000 只 ≈ 60 页，200 页足够；只防上游 total 乱跳。
LIVE_SCREEN_MAX_PAGES = 200
QUOTE_FIELDS1 = "f1,f2,f3,f4,f5,f6"
KLINE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
# 日线回补只要主列 + 涨跌幅：f58 是**振幅**，f59 才是涨跌幅（11-23 实测），别取错。
DAILY_BAR_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59"
FLOW_FIELDS = "f12,f14,f62,f184,f66,f69,f72,f75,f84,f87"
# 盘中一拍：上面那套资金流字段 + f6 成交额 + f3 涨跌幅 + f2 现价
# （板块本地聚合用成交额与涨跌幅，盘中快照表落最新价供复盘；都在同一个 ulist 请求里，
#  不额外增加上游请求，见 item 270）。
FLOW_TICK_FIELDS = f"{FLOW_FIELDS},f6,f3,f2"
THEME_FIELDS = "f57,f58,f127,f128,f129,f100"
MINUTE_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57"
# 进程内同时打给东财的分钟线请求上限（见 get_minute_bars 里的闸）
MINUTE_MAX_CONCURRENCY = 4

#: 国内指数 key → secid。来源是 `domain/index_catalog.py`（唯一目录），这里只做别名导出，
#: 别在这再手写一份——新增指数时两处会漂移。
INDEX_SECIDS: dict[str, str] = {
    item.key: item.secid for item in index_catalog.index_defs()
}

_ADJUST_TO_FQT = {"none": "0", "qfq": "1", "hfq": "2"}
_PERIOD_TO_KLT = {"1d": "101", "1w": "102", "1m": "103"}

# 全市场排行：沪深京 A 股过滤条件与排序字段映射（docs/data-source-inventory.md §1.1）
ALL_A_SHARE_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
RANKING_PAGE_SIZE = 100  # 上游 clist 每页硬上限，pz 调大也无效

#: 风险警示板（ST/*ST）过滤条件：盘前只取这一批，避免每天 08:30 拉全市场 59 页。
#: 设计 §4.2 的实测项：若上游不认这个 fs 而返回全市场，`complete` 会按「非 ST 行数
#: 非常多」的兜底判定——结果仍是安全的（全市场完整列表），只是贵一点。
RISK_WARNING_FS = "m:0+f:4,m:1+f:4"
SECURITY_STATUS_FIELDS = "f12,f14"

RANKING_SORT_FID = {
    "change_pct": "f3",
    "volume": "f5",
    "amount": "f6",
    "turnover_rate": "f8",
}
RANKING_FIELDS = "f2,f3,f5,f6,f8,f12,f14,f124"

# 证券主数据：`f12` 代码 / `f14` 名称 / `f100` 细分行业 / `f26` 上市日(YYYYMMDD)
# + 流通股本派生用 `f21`(流通市值, 元) ÷ `f2`(最新价, 元/股)。
# 别用 f84/f85——在 clist 里它们是**小单净流入/小单净占比**，只有 stock/get 的 f84/f85
# 才是总股本/流通股本，逐只 5900 次请求不可行（见 docs/data-source-inventory.md §坑）。
# `f26` 是 item 193 实测出来的：clist/ulist 有上市日、stock/get 没有（item 190 只验了后者）。
SECURITY_MASTER_FIELDS = "f2,f12,f14,f21,f26,f100"


def _num(value: Any) -> float | None:
    """东财字段容错：`-` / 空 / 非法 → None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text in ("", "-", "--", "None", "null"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _dec(value: Any) -> Decimal | None:
    n = _num(value)
    return None if n is None else Decimal(str(n))


def _ratio(value: Any) -> Decimal:
    """百分数 → 比例（5.12 → 0.0512），缺值按 0 处理（龙虎榜字段可缺）。"""
    n = _dec(value)
    if n is None:
        return Decimal(0)
    return (n / Decimal(100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _percent_to_ratio(value: Any) -> Decimal | None:
    """百分数 → 比例；**缺值返回 None**（盘中逐只快照缺字段不当 0，见 CLAUDE.md 铁律）。"""
    n = _dec(value)
    if n is None:
        return None
    return (n / Decimal(100)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _int(value: Any) -> int | None:
    n = _num(value)
    return None if n is None else int(n)


def parse_sector_flow_row(
    row: dict, *, kind: str, as_of: datetime, ingested_at: datetime
) -> SectorFlow:
    """东财 clist/get 一行 → SectorFlow。

    `f104/f105/f106` = 上涨/下跌/平盘家数；上游**没有**板块涨停/跌停家数，
    所以 `level.limit_up_count/limit_down_count` 恒为 None（item 139：旧实现把
    f104/f105 同时写成涨跌家数与涨跌停家数，11-23 银行跌 0.21% 却显示 15 家涨停）。
    """
    return SectorFlow(
        sector_code=str(row.get("f12") or ""),
        sector_name=str(row.get("f14") or ""),
        net_inflow=_dec(row.get("f62")) or Decimal(0),
        level={
            # 上游 f184 是百分数（3.5 = 3.5%）；全仓 *_pct 统一 ratio
            # （`docs/standards/api-contract.md` §5.1；审计 C3）。
            "net_inflow_pct": str(_ratio(row.get("f184")) or Decimal(0)),
            "limit_up_count": None,
            "limit_down_count": None,
        },
        kind=kind,
        change_pct=_ratio(row.get("f3")),
        turnover_pct=_ratio(row.get("f8")),
        amount=_dec(row.get("f6")) or Decimal(0),
        up_count=_int(row.get("f104")),
        down_count=_int(row.get("f105")),
        as_of=as_of,
        ingested_at=ingested_at,
    )


def _date_of(value: Any) -> date | None:
    """datacenter 的日期字段：`2026-11-20 00:00:00` / `2026-11-20` 都能解析。"""
    if value is None:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _sum_optional(left: Decimal | None, right: Decimal | None) -> Decimal | None:
    """两项都有才算合计：缺一项就不编造总额（缺数据不当 0）。"""
    if left is None or right is None:
        return None
    return left + right


def parse_listed_date(value: Any) -> date | None:
    """东财 `f26` → 上市日。上游格式是 YYYYMMDD 整数（`20261110`）。

    容错：`-` / 空 / 0 / 非 8 位 / 非法日期一律 `None`。**不拿 kline 首日或「今天」顶替**，
    缺口的兜底链在 `infrastructure/listing.py`。
    """
    raw = str(value if value is not None else "").strip()
    if len(raw) != 8 or not raw.isdigit():
        return None
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None


def parse_security_master(row: dict[str, Any], *, as_of: datetime) -> SecurityMaster | None:
    """`clist` 一行 → 证券主数据；缺代码/缺名称返回 `None`。

    名称缺失的行不是主数据（上游偶发半行），整条丢掉，不插一行没有名字的证券。
    缺价/缺市值只影响 `float_shares`（None，不填 0）；缺上市日只影响 `listed_date`（None）。
    """
    raw_code = str(row.get("f12") or "").strip()
    if not raw_code.isdigit():
        return None
    code = normalize_code(raw_code)
    name = str(row.get("f14") or "").strip()
    if not name:
        return None
    board = str(row.get("f100") or "").strip()
    if board in ("", "-"):
        board = None
    price = _dec(row.get("f2"))
    float_cap = _dec(row.get("f21"))
    shares: int | None = None
    if price is not None and float_cap is not None and price > 0 and float_cap > 0:
        # 单位：元 ÷ 元/股 = 股。两边都带小数（fltt=2），用 Decimal 算再四舍五入到整数股；
        # 走 float 除法会把 19,405,684,991 算成 19,405,684,687 这种末位漂移。
        derived = int((float_cap / price).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        shares = derived if derived > 0 else None
    return SecurityMaster(
        code=code,
        name=name,
        market=market_of(code),
        board=board,
        is_st=is_st(name),
        listed_date=parse_listed_date(row.get("f26")),
        float_shares=shares,
        float_cap=float_cap,
        price=price,
        as_of=as_of,
    )


def _ranking_window(page: int, page_size: int) -> tuple[int, int, int]:
    """把 (page, page_size) 换成「从第几个上游块取起 + 块内偏移 + 需要多少条」。"""
    offset = (page - 1) * page_size
    return offset // RANKING_PAGE_SIZE + 1, offset % RANKING_PAGE_SIZE, page_size


def _epoch_to_cn(value: Any) -> datetime | None:
    n = _num(value)
    if n is None or n <= 0:
        return None

    return datetime.fromtimestamp(n, tz=UTC).astimezone(CN_TZ)


def secid_for_code(code: str) -> str:
    """6 位代码 → 东财 secid：沪市 1.、深市/北交所 0.。"""
    c = normalize_code(code)
    if c.startswith("6"):
        return f"1.{c}"
    return f"0.{c}"


def secid_for_index(index: str) -> str:
    """指数 key（sh/sh50/zz500/100.HSI…）→ secid；也接受裸 secid 与 6 位指数代码。

    目录（`domain/index_catalog.py`）优先；目录外的走历史兜底：`1.`/`0.`/`2.` 前缀直通、
    `000001` 特指上证、`399xxx` 归深市、其余 `000xxx` 归沪市。`2.` 是深市指数在中证
    系列的第三种前缀（`2.930050` = 中证A50），少这一条会把它 normalize 成 `930050` 后报错。
    """
    key = index.strip().lower()
    defn = index_catalog.find_index(key)
    if defn is not None:
        return defn.secid
    if key.startswith(("1.", "0.", "2.")):
        return key
    c = normalize_code(key)
    if c == "000001":
        return "1.000001"
    if c.startswith("399"):
        return f"0.{c}"
    if c.startswith("000"):
        return f"1.{c}"
    raise InvalidArgument(f"未知指数: {index}")


def _host_of(url: str) -> str:
    """从请求 URL 里取 host；解析失败返回空串（上报失败不该反过来搞挂请求）。"""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def _lhb_fingerprint(row: dict[str, Any]) -> str:
    """`get_dragon_tiger` 缺 TRADE_ID 时的兜底候选键：8 业务列的行内容指纹（进程内折叠用，不落库）。

    历史（逐轮修出来的单射性，原注释随第 11 轮抽函数搬来并订正）：
    - 第 4 轮评审 P2：兜底键必须是**行内容指纹**。第 3 轮版只用 `code:reason:net_buy`，
      但 reason 缺→空串、净额缺→Decimal(0)，两条同票行都缺 TRADE_ID 且 reason/净额同缺
      时键完全相同，tie 又退回输入序。指纹纳入本入口 columns 的全部业务列（缺失统一空串
      占位、全 str 无 None 混排）：当时宣称「指纹相同 = 这些列全部字段等价、选中哪条在
      DragonTiger 上不可分辨」——该断言当时对空白别名行已不严谨（当时段内 strip），
      对跨类型同 `str()` 别名不成立——bool 由第 9 轮、非 bool falsy 由第 11 轮收键；非有限值
      那一类同形别名（`float("nan")`↔`"nan"`）至今不收键，只是第 13 轮把它剔出成立域（见末条）。
    - 第 6 轮评审 P2：段间**裸冒号拼接**不满足「行内容不同键必不同」——`("A:", "B")` 与
      `("A", ":B")` 都拼成 `A::B`，值自带冒号即挪段边界。改长度前缀编码 `len:值`：逐段先读
      数字再按长度取串，段边界由长度自描述，值内容无法伪造边界。
    - 第 7 轮评审 P2：段内旧写法还 `.strip()`，把 `"A"` 与 `" A "` 折叠成同段——而
      `parse_dragon_tiger` 对 name/reason 用 `str(... or "")`、**不**去空白，两条输出行并
      不等价，「指纹相同=输出不可分辨」被打破。段值自此**不去空白**参与指纹（仅 `str()` 化；
      非 bool falsy 自第 11 轮起先按解析端归一成空段，故也非「原样」）。
      当时那句「任一业务列的字符串形态不同（含首尾空白）→ 键不同」是绝对句，第 13 轮
      评审 P3 收口为**有域限定**：该命题只在「同 kind、且不属于下列有意折叠」的别名对上成立，
      有意折叠的例外集是——`None`↔`""`（第 7 轮起保留，11⑤(b) 口径）、非 bool falsy
      （`0`/`0.0`/`[]`/`{}` 归空段，第 11 轮）、数值/容器↔同形字符串（`1`↔`"1"`、`[1]`↔`"[1]"`
      等真值同形 `str()` 一致者，第 11 轮明确保留）、
      以及非有限值的同形 `str()`（`float("nan")`↔`"nan"`，第 13 轮点名）。首尾空白别名
      （`"A"`↔`" A "`）不在例外集内，仍必不同键——那正是本条要堵的 case。
    - 第 9 轮评审 P2：仅 `str()` 化仍不满足该不变量——bool 与其字符串形态 `str()` 相同而
      解析不同：`_num` 视 bool 为 int（`True`→净额 1.0），字符串 `"True"` 解析失败归 0；
      `str(False or "")==""` 而 `"False"` 保留原形。同键下 `next(cid == chosen)` 取组内首
      行，选择随输入序翻转。每段加类型标签：`b`=bool、`s`=其余；当时宣称「恢复单向不变量：
      上游 JSON 值域内指纹相同 ⇒ 这 8 列解析输出全等」——该断言当时仍假：非 bool 的 falsy
      值（`0`/`0.0`/`[]`/`{}`）与同形字符串同键，而解析侧 `str(v or "")` 把 falsy 折成
      空串、字符串保留原形（第 11 轮补）。
    - 第 11 轮评审 P2：对非 bool 的 falsy 值先按解析端折叠规则归一再编码——None 与 falsy
      值（`""`/`0`/`0.0`/`[]`/`{}`）统一落 `s` 空段（解析侧 `str(v or "")` 恰得 `""`；
      `net_buy` 经 `or Decimal(0)` 归一，出值同为 `Decimal(0)`）；bool 仍走 `b` 标签；
      其余真值原样 `s`+`str()`。由此不变量在**数值出值 `net_buy` 为有限值**的行上成立
      （第 13 轮评审 P3 把域从「实际达成的域」收窄、第 14 轮评审 P3 改成按出值表述——按输入
      类型枚举会漏：`"nan"` 属 str 却解析出 NaN，仍在域外；第 15 轮评审 C15-7 再把这条出值
      收到唯一的数值项——四项出值里 `code`/`name`/`reason` 是字符串，「有限」只对 `net_buy`
      有意义，写「四项出值均为有限值」是把字符串也算进了判据；非有限值另见末条）：指纹相同 ⇒ 每列同 kind
      同段值 ⇒ `parse_dragon_tiger` 出值全等（该入口由行内容决定的出值只有 code/name/
      net_buy/reason 四项，BUY/SELL/CLOSE/CHANGE 纳入指纹只为行内容稳定、不参与出值），
      选中在折叠与择一侧不可分辨；反向「解析可分辨 ⇒ 键必不同」同域成立。一致折叠保留：
      `1` vs `"1"`（同段同值）、`None` vs `""`（有意口径，见 docs/roadmap.md 三·六 11⑤(b)）；
      falsy 与同形字符串（`0` vs `"0"`、`[]` vs `"[]"` 等）同标签 `s` 而段值不同，故键不同。
      实测（29 值 × 8 列，值域含 null/str/num/bool/空容器、同形字符串与 `-`/`--`/`"null"`
      占位；**不含非有限值**）：本编码 0 组「同键不同出值」；第 9 轮编码在 name、reason
      各 4 组、code 1 组。
    - 第 13 轮评审 P3（非有限值不在 `==` 全等域内）：`_num` 对 `float("nan")` 与字符串
      `"nan"`/`"NaN"` 都返回 NaN（非 int/float 时走 `float(text)`，`"nan"` 恰好能解析），
      `_dec` 因而给 `Decimal("NaN")`；它是**真值**，所以 `net_buy=_dec(...) or Decimal(0)`
      不折掉，`str()` 同为 `nan` 的两行编进**同一个键**，而 `Decimal("NaN") == Decimal("NaN")`
      为 False——「同键 ⇒ 四项出值按 `==` 全等」在这一类上不成立，故本函数声明的成立域
      限定为有限值。`Infinity`/`-Infinity` 不在此列（自反相等，实测 `==` True）。
      判为口径订正、不改编码的理由：① 两行的其余出值逐项同值（name/reason/code 实测全等），
      差别只在 NaN 的 `==` 不自反，消费方按 `str()`/`repr()` 或 `abs_net` 都分不开它们；
      ② **选主**环节（`select_primary_trade_id` 的元组排序）已按 `lhb_primary.py` 的
      `is_finite()` 归 0（第 6 轮评审 P1 收口，实测两输入序结果一致），不改 `_dec` 不影响
      **选主**确定性——但第 14 轮评审 P2 证明「它是唯一敞口」是假的：非有限净额在派生统计面
      会把 `lhb_stats.market_stat` 炸掉。要说清这是**兄弟入口**的事，不是本函数所在入口的
      流水（第 15 轮评审 C15-4 订正上一轮把两条入口串成一句的写法）：`market_stat` /
      `derive_lhb` 只吃 `LhbDetail`，来自 `parse_lhb_detail`（同一上游列 `BILLBOARD_NET_AMT`、
      同一个 `_dec`，但那里是 `net_buy=net if net is not None else buy_amount - sell_amount`（两个局部量 `buy_amount` / `sell_amount`；构造 `LhbDetail` 时写的
      `buy_amt` / `sell_amt` 只是它们的别名，故此处不写成 `buy_amt - sell_amt`），连 `or Decimal(0)` 都不折）；本入口的 `DragonTiger` 只出给 `GetDragonTiger` 快照与
      `get_dragon_tiger` 调用方，不进派生统计。炸的机理：净额为 NaN 时 `_ratio` 静默返回 NaN
      （实测 `Decimal('NaN').quantize(Decimal('0.0001'))` 不抛，且 `NaN == 0` 为 False，零分母
      守卫也挡不住），要到**有序比较**才抛 `decimal.InvalidOperation`；实测两处抛点（夹具是
      `LhbDetail(net_buy=Decimal("NaN"), is_primary=True)` 配 `LhbSeat(seat_type="inst")`，
      即入口 B 的产物）：有 `inst` 席位时在 `if score >= Decimal("0.1")` 的资金状态分类，
      无 `inst` 席位但 primary ≥2 条时在 `top = sorted(key=lambda detail: detail.net_buy or
      Decimal(0))` 的取净买入前十——异常经 `sync.SyncLhb` 调的 `derive_lhb` 抛穿即中断整批
      同步。所以本条「不改编码」只说明**指纹键**不因非有限值分叉，不代表非有限净额在下游
      安全；那属存量 `lhb_stats` 行为，第 14 轮未加有限值闸门，已按现状登记 roadmap 三·六 11⑥；③ `_dec` 是全适配器共用的
      数值入口（K 线/涨停池/席位金额都经它），在这里为 NaN 改归 0 属跨面行为改动，超出本片
      「零行为改动」范围——真要收口应连同写侧入库拦截一起立项（同一登记）。可达性：`resp.json()`
      就是 `json.loads(content)`（httpx `_models.py`），默认 `parse_constant` 接受 `NaN`/
      `Infinity` 字面量，加上字符串形态本就能解析，所以**不能写成「现实中不会到达」**，
      只能写成「成立域不含非有限值」。非有限值的路径按入口分两条写（C15-4）：
      **入口 A**（本函数所在的 `_fetch_dragon_tiger` / `parse_dragon_tiger`）——指纹照编
      （同 `str()` 同键）→ `DragonTiger.net_buy` 原样带 `Decimal("NaN")` 返回给
      `GetDragonTiger` 等调用方 → 折叠选主按 `abs_net` 归 0 参与排序（确定性保住），
      该入口不把数据送进 `market_stat` / `derive_lhb`；**入口 B**（同列同 `_dec` 的
      `parse_lhb_detail` → `LhbDetail.net_buy`）——NaN 随 `SyncLhb` 进 `replace_lhb` 落
      `lhb_record.net_buy`，并进 `derive_lhb` 的 `market_stat`：两处有序比较抛
      `InvalidOperation`（见②，实测夹具即此类对象），单条 primary 且无 `inst` 席位时不抛、
      把 `NaN` 原样带进 `LhbMarketStatRow.net_amt`（实测）。要判两个净额是否同一值，
      消费方须先 `is_finite()` 再比，别用裸 `==`。
    """
    parts: list[str] = []
    for key in (
        "SECURITY_CODE",
        "SECURITY_NAME_ABBR",
        "EXPLANATION",
        "BILLBOARD_NET_AMT",
        "BILLBOARD_BUY_AMT",
        "BILLBOARD_SELL_AMT",
        "CLOSE_PRICE",
        "CHANGE_RATE",
    ):
        val = row.get(key)
        if isinstance(val, bool):
            # 必须先判 bool：它是 int 子类，`True` 与 `1`/`"True"` 的解析出值各不相同
            kind, seg = "b", str(val)
        elif not val:
            # None / "" / 0 / 0.0 / [] / {}：解析侧 `str(v or "")` 恰得空串，_dec 出值同为 0
            kind, seg = "s", ""
        else:
            kind, seg = "s", str(val)
        parts.append(f"{kind}{len(seg)}:{seg}")
    return "#dt:" + "".join(parts)


class EastmoneyAdapter:
    """行情 / 日线 / 涨停池 / 龙虎榜 / 板块资金流 的东财实现。

    `DEFAULT_HEADERS` 由注册表在装配时交给共享 client（见 registry.default_headers）；
    边缘钉 IP 是进程级 monkey-patch，只在东财适配器实例化且 `install_edge=True` 时安装，
    别的数据源不会继承这套东财专属行为。
    """

    DEFAULT_HEADERS = _EM_HEADERS

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = "https://push2.eastmoney.com",
        his_base_url: str = "https://push2his.eastmoney.com",
        ex_base_url: str = "https://push2ex.eastmoney.com",
        datacenter_url: str = "https://datacenter-web.eastmoney.com",
        raw_store: RawStore | None = None,
        cache: TTLCache | None = None,
        quote_ttl: float = 20.0,
        kline_ttl: float = 20.0,
        snapshot_ttl: float = 60.0,
        timeout: float = 10.0,
        retries: int = 3,
        install_edge: bool = True,
        edge_pins: str | dict | None = None,
        edge_probe_ttl: float = 600.0,
        lhb_gap_recorder: Any | None = None,
    ) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._his = his_base_url.rstrip("/")
        self._ex = ex_base_url.rstrip("/")
        self._datacenter = datacenter_url.rstrip("/")
        self._raw = raw_store
        self._cache = cache if cache is not None else TTLCache()
        # 第 6 轮评审 P3：dragon-tiger 列表读侧未取尽时写 `(lhb, partial)` 缺口行
        # 用的记录器（`GapRecorderPort`）。默认 None：**不经 container 装配的直建
        # 实例**（bootstrap/脚本/测试自建）保持旧「仅日志」形态；生产装配（含两条
        # 探活路径——它们取的是 container 里已 attach 的实例）由 container 注入。
        self._lhb_gap_recorder = lhb_gap_recorder
        self._quote_ttl = quote_ttl
        self._kline_ttl = kline_ttl
        self._snapshot_ttl = snapshot_ttl
        self._timeout = timeout
        self._retries = max(1, retries)
        # 分钟线是 agent 的高频工具（多个 agent 同时刷分时），上游对并发很敏感：
        # 同时打太多条会直接被 reset / 限流。这里在进程内给分钟线单独设一道闸，
        # 免得一个 agent 连打把上游的 reset 传染成整台后端的事件循环抖动。
        # 闸只罩分钟线，不影响行情/日线等其它端点。
        self._minute_gate = asyncio.Semaphore(MINUTE_MAX_CONCURRENCY)
        if install_edge:
            edge.configure(enabled=True, pins=edge_pins, probe_ttl=edge_probe_ttl)
            edge.install()

    # ------------------------------------------------------------------ 行情
    async def get_quote(self, code: str) -> Quote:
        c = normalize_code(code)
        return await self._cache.get_or_set(
            f"quote:{c}", self._quote_ttl, lambda: self._fetch_quote(c)
        )

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        """批量行情。

        首选 `ulist.np/get` 一次拿全；该接口会整段 `Server disconnected`
        （2026-11 实测，且与字段集无关），失败后并发退化为单只
        `stock/get`，语义仍是「能拿多少拿多少，全拿不到才抛 DataUnavailable」。
        """
        normalized = list(dict.fromkeys(normalize_code(c) for c in codes if normalize_code(c)))
        if not normalized:
            return {}
        try:
            return await self._fetch_quotes_ulist(normalized)
        except DataUnavailable as exc:
            logger.info("ulist 批量行情失败，退化为单只并发：%s", exc)
        return await self._fetch_quotes_each(normalized)

    async def get_index_quotes(self, secids: list[str]) -> dict[str, IndexQuote]:
        """批量指数实时报价（`/market/indexes` 盘中叠加用），按 secid 索引。

        一次 `ulist.np/get` 拿全部；没有现价（停牌/上游只回壳）的行直接跳过，
        不当 0——盘中的「拿不到」和「没变化」是两件事。缓存 10s，与前端轮询同频。
        """
        wanted = list(dict.fromkeys(s.strip() for s in secids if s and s.strip()))
        if not wanted:
            return {}
        cache_key = "index_quotes:" + ",".join(sorted(wanted))
        return await self._cache.get_or_set(
            cache_key,
            INDEX_QUOTE_TTL,
            lambda: self._fetch_index_quotes(wanted),
        )

    async def fetch_index_quotes(self, secids: list[str]) -> dict[str, IndexQuote]:
        """直取上游、**不读本适配器缓存**。

        给 `infrastructure/index_quotes.py` 的进程级缓存用：10s 的 TTL 只由那一层
        拥有（它按整张指数目录合并刷新，键是单个 secid）。两层缓存叠起来会让顶栏
        最坏看到 20s 前的点位，而「实时」不该这样打折。
        """
        wanted = list(dict.fromkeys(s.strip() for s in secids if s and s.strip()))
        if not wanted:
            return {}
        return await self._fetch_index_quotes(wanted)

    async def _fetch_index_quotes(self, secids: list[str]) -> dict[str, IndexQuote]:
        payload = await self._get_json(
            f"{self._base}/api/qt/ulist.np/get",
            {
                "ut": PUSH2_UT,
                "fltt": "2",
                "invt": "2",
                "fields": INDEX_QUOTE_FIELDS,
                "secids": ",".join(secids),
            },
            endpoint="ulist.np/get",
        )
        diff = (((payload or {}).get("data") or {}).get("diff")) or []
        if isinstance(diff, dict):  # 有的接口返回 { "0": {...} }
            diff = list(diff.values())
        ingested = now_utc()
        result: dict[str, IndexQuote] = {}
        for item in diff:
            try:
                quote = self.parse_index_quote(item, ingested_at=ingested)
            except DataUnavailable:
                continue
            result[quote.secid] = quote
        if not result:
            raise DataUnavailable(f"指数实时报价无数据: {secids[:5]}…")
        return result

    async def get_stock_extras(self, code: str) -> StockExtras:
        """个股详情页的估值/资金字段（东财 ulist 专有；腾讯/新浪没有这些列）。"""
        c = normalize_code(code)
        payload = await self._get_json(
            f"{self._base}/api/qt/ulist.np/get",
            {
                "ut": PUSH2_UT,
                "fltt": "2",
                "invt": "2",
                "fields": PROFILE_FIELDS,
                "secids": secid_for_code(c),
            },
            endpoint="ulist.np/get",
        )
        diff = (((payload or {}).get("data") or {}).get("diff")) or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if not diff:
            raise DataUnavailable(f"个股详情无数据: {c}")
        return parse_stock_extras(diff[0])

    async def get_listing_date(self, code: str) -> date | None:
        """上市日（东财 F10 `CompanySurvey` 的 `LISTING_DATE`）。

        只在上游缺口的最后一道兜底用：`push2 stock/get` 的 f26 实测根本不返回上市日
        （请求了也不在 data 里），而 F10 这个端点对沪深北、新股老股都稳定返回，
        已与 `securities.listed_date` / 日线首日逐只对拍（600000 / 300750 / 001381 /
        920067 / 688827 全部一致）。返回 `None` 表示源里没有这个字段，不猜。
        """
        c = normalize_code(code)
        payload = await self._get_json(
            "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax",
            {"code": f"{exchange_of(c)}{c}"},
            endpoint="CompanySurvey",
        )
        rows = (payload or {}).get("fxxg") or []
        if not rows:
            return None
        raw = str(rows[0].get("LISTING_DATE") or "").strip()
        if len(raw) < 10:
            return None
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            logger.warning("东财 F10 上市日无法解析 code=%s raw=%r", c, raw)
            return None

    async def get_stock_flows(self, codes: list[str]) -> dict[str, StockFlowRow]:
        """批量个股资金流（ulist 一次最多 100 只，f62/f184 等字段）。"""
        wanted = [normalize_code(c) for c in codes if str(c).strip()]
        if not wanted:
            return {}
        out: dict[str, StockFlowRow] = {}
        failures = 0
        for start in range(0, len(wanted), 100):
            chunk = wanted[start : start + 100]
            try:
                payload = await self._get_json(
                    f"{self._base}/api/qt/ulist.np/get",
                    {
                        "ut": PUSH2_UT,
                        "fltt": "2",
                        "invt": "2",
                        "fields": FLOW_FIELDS,
                        "secids": ",".join(secid_for_code(c) for c in chunk),
                    },
                    endpoint="ulist.np/get",
                )
            except DataUnavailable:
                failures += 1
                continue
            diff = (((payload or {}).get("data") or {}).get("diff")) or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for item in diff:
                try:
                    row = parse_stock_flow(item)
                except DataUnavailable:
                    continue
                out[row.code] = row
        if not out and failures:
            raise DataUnavailable("个股资金流整批缺失")
        return out

    async def get_valuations(
        self,
        codes: Sequence[str],
        *,
        batch_size: int = VALUATION_BATCH_SIZE,
        retry_delays: tuple[float, ...] = VALUATION_RETRY_DELAYS,
    ) -> ValuationBatch:
        """批量日频估值/量比/市值（`ulist.np/get`，S2）。

        口径（2026-12-09 实测，见 docs/data-source-inventory.md）：

        - `f9` 市盈率(TTM)、`f23` 市净率：可为负（亏损），停牌/退市返回 `"-"`；
        - `f10` 量比（multiple，2.0 = 2 倍），非百分数；
        - `f20` 总市值、`f21` 流通市值：单位元（建设银行 3.1 万亿 = 3107812531733）；
        - `f12` 代码、`f124` 快照时间戳；`f2` 现价只用于核对。

        失败语义：单批失败按 `retry_delays`（默认 5s/30s/2min）重试；重试后仍失败
        的批次进入 `failed_batches/failed_codes`，由用例写 `market_data_gap`。
        **一批都没拿到**才抛 `DataUnavailable`。连续多批重试后仍失败时提前收手，
        避免上游整体不可用时把所有批次的退避时间叠加。
        """
        wanted = list(dict.fromkeys(normalize_code(c) for c in codes if str(c).strip()))
        if not wanted:
            return ValuationBatch(rows=(), requested=0)
        chunks = [wanted[start : start + batch_size] for start in range(0, len(wanted), batch_size)]
        rows: dict[str, ValuationRow] = {}
        empty_codes: list[str] = []
        pending = list(chunks)
        consecutive_failures = 0

        for attempt in range(len(retry_delays) + 1):
            if attempt:
                delay = retry_delays[attempt - 1]
                if delay:
                    await asyncio.sleep(delay)
            retry_chunks: list[list[str]] = []
            successes = 0
            for chunk in pending:
                try:
                    payload = await self._get_json(
                        f"{self._base}/api/qt/ulist.np/get",
                        {
                            "ut": PUSH2_UT,
                            "fltt": "2",
                            "invt": "2",
                            "fields": VALUATION_FIELDS,
                            "secids": ",".join(secid_for_code(c) for c in chunk),
                        },
                        endpoint="ulist.np/get",
                    )
                except DataUnavailable:
                    retry_chunks.append(chunk)
                    consecutive_failures += 1
                    if consecutive_failures >= VALUATION_MAX_CONSECUTIVE_FAILURES and not successes:
                        # 上游整段不可用：剩下的批次不再逐轮等退避，直接交给调用方记 gap。
                        retry_chunks.extend(pending[pending.index(chunk) + 1 :])
                        pending = retry_chunks
                        return self._valuation_batch(
                            rows, requested=len(wanted), empty_codes=empty_codes,
                            failed_chunks=pending,
                        )
                    continue
                successes += 1
                consecutive_failures = 0
                diff = (((payload or {}).get("data") or {}).get("diff")) or []
                if isinstance(diff, dict):
                    diff = list(diff.values())
                returned: set[str] = set()
                ingested = now_utc()
                for item in diff:
                    row = parse_valuation_row(item, ingested_at=ingested)
                    if row is None:
                        continue
                    returned.add(row.code)
                    if row.has_any_value():
                        rows[row.code] = row
                    else:
                        empty_codes.append(row.code)
                # 成功批次里没返回的代码是退市/停牌（实测 500 只里 6 只），不再重试。
                missing = [c for c in chunk if c not in returned]
                if missing:
                    empty_codes.extend(missing)
            pending = retry_chunks
            if not pending:
                break

        if not rows and pending:
            raise DataUnavailable("估值批量取数整批缺失")
        return self._valuation_batch(
            rows, requested=len(wanted), empty_codes=empty_codes, failed_chunks=pending
        )

    def _valuation_batch(
        self,
        rows: dict[str, ValuationRow],
        *,
        requested: int,
        empty_codes: list[str],
        failed_chunks: list[list[str]],
    ) -> ValuationBatch:
        failed_codes = tuple(code for chunk in failed_chunks for code in chunk)
        return ValuationBatch(
            rows=tuple(rows.values()),
            requested=requested,
            failed_batches=len(failed_chunks),
            failed_codes=failed_codes,
            # 去重：同一代码可能先空壳、后面批次又返回（不该发生，防御上游乱序）
            empty_codes=tuple(dict.fromkeys(code for code in empty_codes if code not in rows)),
        )

    async def get_volume_ratios(self, codes: Sequence[str]) -> dict[str, Decimal]:
        """批量量比（`f10`，multiple：2.0 = 2 倍），供 watch 30s 评估用。

        复用估值 `ulist.np/get`，但不带 `VALUATION_RETRY_DELAYS`（最长 155s 退避会把
        30s 的 watch 评估卡死）：单轮抓取，整批都没拿到才抛 `DataUnavailable`；
        停牌/退市/`"-"` 的代码无值不返回（缺数据不当 0）。
        """
        batch = await self.get_valuations(codes, retry_delays=())
        return {
            row.code: row.volume_ratio
            for row in batch.rows
            if row.volume_ratio is not None
        }

    async def get_live_screen_quotes(
        self,
        codes: Sequence[str],
        *,
        batch_size: int = VALUATION_BATCH_SIZE,
        retry_delays: tuple[float, ...] = VALUATION_RETRY_DELAYS,
    ) -> LiveScreenQuoteBatch:
        """盘中全市场选股扫描的批量快照（`clist/get` 全市场分页，S1-fix）。

        S0 spike：`ulist.np/get` 按 secids 批量时约 30% 的批整段 `Server
        disconnected`。`clist/get` 是 `sector-flow-live` 每 2 分钟在跑的路径，
        改为按 `fs` 筛全市场、`f12` 升序固定顺序翻页（排序字段必须稳定，否则
        盘中股票会跨页漂移，漏票/重票）。`batch_size` 保留为页大小（上游硬
        上限 100）；页与页之间并发 `LIVE_SCREEN_PAGE_CONCURRENCY`。

        口径（live-market-screen §4.2，与 S1 一致）：

        - `f5` 成交量是**手**，这里 ×100 存**股**（S0 用 `f6/(f5×100×price)` 对 VWAP 校验）；
        - `f10` 量比是 multiple（2.0 = 2 倍），原样保留；缺值留 `None`（不放行 C2）；
        - `f3` 是百分数，解析成 ratio；`f124` 是快照时点（clist 同样返回），缺失
          才回落采集时刻；
        - 无价（停牌/退市，`f2` 为 `"-"`）的行不返回，代码进 `empty_codes`。

        失败语义照 S1：页级失败按 `retry_delays`（默认 5s/30s/2min）重试，重试后
        仍失败的页只计 `failed_batches`（由用例记 gap）；一轮重试里零成功说明
        上游整段不可用，提前收手；**一页都没拿到**才抛 `DataUnavailable`。
        有页失败时，未被 success 页覆盖的代码不放进 `empty_codes`——它们可能只是
        在失败页上，不能当成上游「确实不返回」。
        """
        wanted = list(dict.fromkeys(normalize_code(c) for c in codes if str(c).strip()))
        if not wanted:
            return LiveScreenQuoteBatch(rows=(), requested=0)
        wanted_set = set(wanted)
        page_size = max(1, min(batch_size, RANKING_PAGE_SIZE))

        quotes: dict[str, LiveScreenQuote] = {}
        seen_codes: set[str] = set()
        empty_codes: list[str] = []
        as_of_stats: list[datetime] = []
        failed_pages: list[int] = []
        total: int | None = None

        pending: list[int] = [1]
        attempt = 0
        semaphore = asyncio.Semaphore(LIVE_SCREEN_PAGE_CONCURRENCY)

        async def _one(pn: int) -> dict[str, Any] | None:
            async with semaphore:
                return await self._fetch_live_screen_page(pn, page_size)

        while pending:
            if attempt:
                if attempt - 1 >= len(retry_delays):
                    failed_pages.extend(pending)
                    break
                delay = retry_delays[attempt - 1]
                if delay:
                    await asyncio.sleep(delay)

            outcomes = await asyncio.gather(*(_one(pn) for pn in pending))
            successes = 0
            next_pending: list[int] = []
            for pn, payload in zip(pending, outcomes):
                if payload is None:
                    next_pending.append(pn)
                    continue
                successes += 1
                page_total = self._consume_live_screen_page(
                    payload,
                    quotes=quotes,
                    seen_codes=seen_codes,
                    empty_codes=empty_codes,
                    as_of_stats=as_of_stats,
                )
                if total is None:
                    total = page_total

            if successes and pending == [1] and total is not None:
                # 首页拿到 total：把剩余页补进本轮（并发），失败的下轮再重试。
                pages = -(-total // page_size) if total > 0 else 1
                if pages > LIVE_SCREEN_MAX_PAGES:
                    raise DataUnavailable(
                        f"盘中选股快照分页超过上限（total={total}，page_size={page_size}）"
                    )
                rest = list(range(2, pages + 1))
                outcomes = await asyncio.gather(*(_one(pn) for pn in rest))
                for pn, payload in zip(rest, outcomes):
                    if payload is None:
                        next_pending.append(pn)
                        continue
                    successes += 1
                    self._consume_live_screen_page(
                        payload,
                        quotes=quotes,
                        seen_codes=seen_codes,
                        empty_codes=empty_codes,
                        as_of_stats=as_of_stats,
                    )
            elif successes and pending == [1] and total is None:
                # 没有 total 就不知道要翻几页；宁可报 gap，也不静默只交第一页。
                raise DataUnavailable(
                    "盘中选股快照首页缺少 total，无法确认全市场分页"
                )

            if not next_pending:
                break
            if attempt > 0 and not successes:
                # 上游整段不可用：不能再把 60 页 × 155s 全等完，直接交给调用方记 gap。
                failed_pages.extend(next_pending)
                break
            pending = next_pending
            attempt += 1

        # 全市场不重不漏：没有页级失败时，上游 total 必须与去重后的行数一致。
        if total is not None and not failed_pages and len(seen_codes) < total:
            raise DataUnavailable(
                f"盘中选股快照分页不完整（已取 {len(seen_codes)}/{total}，page_size={page_size}）"
            )

        if not quotes and failed_pages:
            raise DataUnavailable("盘中选股快照批量取数整批缺失")
        # 没有页级失败时，requested 里上游确实没返回的代码（已退市/不在 fs 内）
        # 记 empty_codes；有失败页时无法区分「不在市」与「没取到」，不误报。
        if not failed_pages:
            empty_codes.extend(code for code in wanted if code not in seen_codes)
        # 全市场分页会带回调用方没要的代码，empty_codes 只保留 requested 内的。
        empty_codes = [code for code in empty_codes if code in wanted_set]
        rows = {
            code: quote for code, quote in quotes.items() if code in wanted_set
        }
        return self._live_screen_batch(
            rows,
            requested=len(wanted),
            empty_codes=empty_codes,
            failed_batches=len(failed_pages),
            as_of_stats=as_of_stats,
        )

    def _consume_live_screen_page(
        self,
        payload: dict[str, Any],
        *,
        quotes: dict[str, LiveScreenQuote],
        seen_codes: set[str],
        empty_codes: list[str],
        as_of_stats: list[datetime],
    ) -> int | None:
        """解析一页 `clist/get` 快照，返回上游 `total`（首页用来定页数）。"""
        data = (payload or {}).get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):  # 有的接口返回 { "0": {...} }
            diff = list(diff.values())
        ingested = now_utc()
        batch_as_of: list[datetime] = []
        for item in diff:
            raw_code = str(item.get("f12") or "").strip()
            if not raw_code.isdigit() or len(raw_code) > 6:
                continue
            seen_codes.add(normalize_code(raw_code))
            quote = parse_live_screen_row(item, ingested_at=ingested)
            if quote is None:
                empty_codes.append(normalize_code(raw_code))
                continue
            quotes[quote.code] = quote
            upstream_as_of = _epoch_to_cn(item.get("f124"))
            if upstream_as_of is not None:
                batch_as_of.append(upstream_as_of)
        if batch_as_of:
            as_of_stats.append(max(batch_as_of))
        return _int(data.get("total"))

    async def _fetch_live_screen_page(
        self, pn: int, page_size: int
    ) -> dict[str, Any] | None:
        """`clist/get` 一页全市场快照；失败返回 `None`（由调用方记 failed 页）。"""
        try:
            return await self._get_json(
                f"{self._base}/api/qt/clist/get",
                {
                    "pn": str(pn),
                    "pz": str(page_size),
                    "po": "0",
                    "np": "1",
                    "fltt": "2",
                    "invt": "2",
                    # 按代码升序：固定顺序才翻得动页，盘中按涨跌幅排序会跨页漂移。
                    "fid": "f12",
                    "fs": ALL_A_SHARE_FS,
                    "fields": LIVE_SCREEN_FIELDS,
                },
                endpoint="clist/get/live-screen",
            )
        except DataUnavailable:
            return None

    def _live_screen_batch(
        self,
        rows: dict[str, LiveScreenQuote],
        *,
        requested: int,
        empty_codes: list[str],
        failed_batches: int,
        as_of_stats: list[datetime],
    ) -> LiveScreenQuoteBatch:
        return LiveScreenQuoteBatch(
            rows=tuple(rows.values()),
            requested=requested,
            failed_batches=failed_batches,
            # 去重：同一代码可能先空壳、后面批次又返回（防御上游乱序）
            empty_codes=tuple(
                dict.fromkeys(code for code in empty_codes if code not in rows)
            ),
            as_of_stats=tuple(as_of_stats),
        )

    async def get_market_flow_ticks(self, codes: list[str]) -> MarketFlowTickBatch:
        """盘中一拍：全市场逐只 `f62`（当日累计主力净额）+ `f6`（累计成交额）+ `f3`（涨跌幅）
        + `f2`（现价）。

        与 `get_stock_flows` 同一个 `ulist` 接口、同样 100 只一批，区别只多要三个字段
        （`f3`/`f6`/`f2`）。失败语义按「拍」而不是按「天」：
        - 单批断连 → `failed_batches += 1`，继续抓下一批（少的那批由上层用上一拍兜底）；
        - 一批都没拿到 → 抛 `DataUnavailable`，让轮询记 stale 而不是写一份空快照。
        """
        wanted = [normalize_code(c) for c in codes if str(c).strip()]
        if not wanted:
            return MarketFlowTickBatch(ticks={}, requested=0)
        ticks: dict[str, FlowTick] = {}
        failures = 0
        for start in range(0, len(wanted), 100):
            chunk = wanted[start : start + 100]
            try:
                payload = await self._get_json(
                    f"{self._base}/api/qt/ulist.np/get",
                    {
                        "ut": PUSH2_UT,
                        "fltt": "2",
                        "invt": "2",
                        "fields": FLOW_TICK_FIELDS,
                        "secids": ",".join(secid_for_code(c) for c in chunk),
                    },
                    endpoint="ulist.np/get",
                )
            except DataUnavailable:
                failures += 1
                continue
            diff = (((payload or {}).get("data") or {}).get("diff")) or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for item in diff:
                code = str(item.get("f12") or "").strip()
                if not code:
                    continue
                ticks[code] = FlowTick(
                    main_net=_dec(item.get("f62")),
                    amount=_dec(item.get("f6")),
                    change_pct=_percent_to_ratio(item.get("f3")),
                    price=_dec(item.get("f2")),
                )
        if not ticks and failures:
            raise DataUnavailable("盘中资金流整批缺失")
        return MarketFlowTickBatch(
            ticks=ticks, requested=len(wanted), failed_batches=failures
        )

    async def get_stock_themes(
        self, codes: list[str], *, concurrency: int = 4
    ) -> dict[str, StockThemeRow]:
        """批量个股题材标签（stock/get 单只接口，f129 是逗号分隔的概念串）。"""
        wanted = [normalize_code(c) for c in codes if str(c).strip()]
        if not wanted:
            return {}
        semaphore = asyncio.Semaphore(max(1, concurrency))
        out: dict[str, StockThemeRow] = {}

        async def _one(code: str) -> None:
            async with semaphore:
                try:
                    payload = await self._get_json(
                        f"{self._base}/api/qt/stock/get",
                        {
                            "ut": PUSH2_UT,
                            "fltt": "2",
                            "invt": "2",
                            "fields": THEME_FIELDS,
                            "secid": secid_for_code(code),
                        },
                        endpoint="stock/get",
                    )
                except DataUnavailable:
                    return
                data = (payload or {}).get("data") or {}
                try:
                    row = parse_stock_theme(data)
                except DataUnavailable:
                    return
                out[row.code] = row

        await asyncio.gather(*(_one(code) for code in wanted))
        return out

    async def get_overseas_kline(self, secid: str, *, count: int = 520) -> list[Kline]:
        """外盘指数日线（secid 形如 `100.NDX`）。

        口径：日期取 kline 自己的日期列，涨跌幅由 usecase 用 close 自算
        （上游 f58 是绝对值、不带方向，照抄会把 -5.5% 写成 +5.5%）。
        """
        if count < 1 or count > 2000:
            raise InvalidArgument("count 必须在 1..2000")
        return await self._fetch_kline(
            secid, secid, count, "0", _PERIOD_TO_KLT["1d"]
        )

    async def get_minute_bars(
        self, code: str, *, klt: int = 5, count: int = 240
    ) -> list[MinuteBar]:
        """分钟 K 线（klt=5 默认），盘中用于看当日走势。"""
        c = normalize_code(code)
        if count < 1 or count > 1000:
            raise InvalidArgument("count 必须在 1..1000")
        async with self._minute_gate:
            payload = await self._get_json(
                f"{self._his}/api/qt/stock/kline/get",
                {
                    "secid": secid_for_code(c),
                    "klt": str(klt),
                    "fqt": "1",
                    "lmt": str(count),
                    "end": "20500101",
                    "fields1": QUOTE_FIELDS1,
                    "fields2": MINUTE_FIELDS2,
                },
                endpoint="kline/get(minute)",
            )
        rows = (((payload or {}).get("data") or {}).get("klines")) or []
        if not rows:
            raise DataUnavailable(f"{c} 无 {klt} 分钟 K 线")
        ingested = now_utc()
        return [parse_minute_bar(row, ingested_at=ingested, klt=klt) for row in rows]

    async def get_index_minute_bars(
        self, index: str, *, klt: int = 1, count: int = 240
    ) -> list[MinuteBar]:
        """指数分钟 K 线（`klt=1` 分时 / `klt=5` 近 21 个交易日）。

        为什么不能用 `get_minute_bars`：它走 `secid_for_code`，会把 `sh` 当成个股
        `000001`（平安银行）。指数必须走 `secid_for_index`，否则拿到的点位与指数无关。

        上游能力边界（实测）：`klt=1` 只返回**最近一个交易日**（沪指 240 根、港股 330 根）；
        更早的 1 分钟没有，要历史分时得自己落表。`klt=5&lmt=1000` 约 21 个交易日。
        """
        if klt not in (1, 5):
            raise InvalidArgument("klt 仅支持 1 / 5")
        if count < 1 or count > 1000:
            raise InvalidArgument("count 必须在 1..1000")
        secid = secid_for_index(index)

        async def _load() -> list[MinuteBar]:
            async with self._minute_gate:
                payload = await self._get_json(
                    f"{self._his}/api/qt/stock/kline/get",
                    {
                        "secid": secid,
                        "klt": str(klt),
                        "fqt": "0",  # 指数不复权
                        "lmt": str(count),
                        "end": "20500101",
                        "fields1": QUOTE_FIELDS1,
                        "fields2": MINUTE_FIELDS2,
                    },
                    endpoint="kline/get(index-minute)",
                )
            rows = (((payload or {}).get("data") or {}).get("klines")) or []
            if not rows:
                raise DataUnavailable(f"{index} 无 {klt} 分钟 K 线（指数分时上游不提供）")
            ingested = now_utc()
            return [parse_minute_bar(row, ingested_at=ingested, klt=klt) for row in rows]

        return await self._cache.get_or_set(
            f"index_minute:{secid}:{klt}:{count}", self._kline_ttl, _load
        )

    async def _fetch_quotes_ulist(self, codes: list[str]) -> dict[str, Quote]:
        secids = ",".join(secid_for_code(c) for c in codes)
        payload = await self._get_json(
            f"{self._base}/api/qt/ulist.np/get",
            {
                "ut": PUSH2_UT,
                "fltt": "2",
                "invt": "2",
                "fields": ULIST_FIELDS,
                "secids": secids,
            },
            endpoint="ulist.np/get",
        )
        diff = (((payload or {}).get("data") or {}).get("diff")) or []
        if isinstance(diff, dict):  # 有的接口返回 { "0": {...} }
            diff = list(diff.values())
        ingested = now_utc()
        result: dict[str, Quote] = {}
        for item in diff:
            try:
                quote = self.parse_ulist_quote(item, ingested_at=ingested)
            except DataUnavailable:
                continue
            result[quote.code] = quote
        if not result:
            raise DataUnavailable(f"批量行情无数据: {codes[:5]}…")
        return result

    async def _fetch_quotes_each(self, codes: list[str]) -> dict[str, Quote]:
        semaphore = asyncio.Semaphore(8)

        async def one(code: str) -> Quote | None:
            async with semaphore:
                try:
                    return await self._fetch_quote(code)
                except (DataUnavailable, httpx.HTTPError):
                    return None

        quotes = await asyncio.gather(*(one(code) for code in codes))
        result = {q.code: q for q in quotes if q is not None}
        if not result:
            raise DataUnavailable(f"批量行情无数据（单只退化也失败）: {codes[:5]}…")
        return result

    async def _fetch_quote(self, code: str) -> Quote:
        payload = await self._get_json(
            f"{self._base}/api/qt/stock/get",
            {
                "ut": PUSH2_UT,
                "fltt": "2",
                "invt": "2",
                "fields": QUOTE_FIELDS,
                "secid": secid_for_code(code),
            },
            endpoint="stock/get",
        )
        data = (payload or {}).get("data")
        if not data:
            raise DataUnavailable(f"{code} 行情不存在或已停牌")
        return self.parse_quote(data, ingested_at=now_utc())

    # --------------------------------------------------------------- 全市场排行
    async def get_ranking(
        self, *, sort: str = "change_pct", direction: str = "desc", count: int = 100
    ) -> list[RankingItem]:
        """旧接口：取排序后前 count 条（count 上限 500，内部按 100/块拼）。"""
        if not 1 <= count <= 500:
            raise InvalidArgument("count 必须在 1..500")
        items: list[RankingItem] = []
        page = 1
        while len(items) < count:
            result = await self.get_ranking_page(
                sort=sort, direction=direction, page=page, page_size=RANKING_PAGE_SIZE
            )
            if not result.items:
                break
            items.extend(result.items)
            if result.total is not None and len(items) >= result.total:
                break
            if len(result.items) < RANKING_PAGE_SIZE:
                break
            page += 1
        return items[:count]

    async def get_ranking_page(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        page: int = 1,
        page_size: int = 100,
    ) -> RankingPage:
        """按页取全市场排行：上游固定 100 条/块，本地按窗口切片，深翻页只多取 1 块。"""
        if sort not in RANKING_SORT_FID:
            raise InvalidArgument(f"sort 仅支持 {sorted(RANKING_SORT_FID)}")
        if direction not in ("asc", "desc"):
            raise InvalidArgument("direction 仅支持 asc / desc")
        if page < 1:
            raise InvalidArgument("page 必须 ≥ 1")
        if not 1 <= page_size <= RANKING_PAGE_SIZE:
            raise InvalidArgument(f"page_size 必须在 1..{RANKING_PAGE_SIZE}")
        items, total = await self._fetch_ranking_window(
            sort=sort, direction=direction, page=page, page_size=page_size
        )
        if not items and page > 1:
            # 越界页或尾页：先拿第一块探明 total，再收敛到最后一页
            first = await self._fetch_ranking_block(sort, direction, 1)
            if total is None:
                total = first.total
        if not items and page > 1 and total is not None and total > 0:
            # 越界页：clamp 到最后一页重取一次
            last = max(1, -(-total // page_size))
            items, total = await self._fetch_ranking_window(
                sort=sort, direction=direction, page=last, page_size=page_size
            )
        return RankingPage(items=items, total=total)

    async def _fetch_ranking_window(
        self, *, sort: str, direction: str, page: int, page_size: int
    ) -> tuple[list[RankingItem], int | None]:
        first_pn, skip, need = _ranking_window(page, page_size)
        collected: list[RankingItem] = []
        total: int | None = None
        pn = first_pn
        while len(collected) < skip + need:
            block = await self._cache.get_or_set(
                f"ranking_blk:{sort}:{direction}:{pn}",
                self._quote_ttl,
                lambda pn=pn: self._fetch_ranking_block(sort, direction, pn),
            )
            if total is None and block.total is not None:
                total = block.total
            if not block.items:
                break
            collected.extend(block.items)
            # 本窗口已经取够就立刻停：旧代码先往下走、翻页再 `sleep(0.9)`，
            # 即使首页 20 条在第一块里已经取全也要白等 0.9s（item 158 实测排名接口
            # 0.90–1.00s，去掉这段空等后缓存命中约 0ms）。
            if len(collected) >= skip + need:
                break
            if len(block.items) < RANKING_PAGE_SIZE:
                break
            if total is not None and pn * RANKING_PAGE_SIZE >= total:
                break
            pn += 1
            await asyncio.sleep(0.9)  # 上游限流：跨块才等，通常 1–2 块
        items = collected[skip : skip + need]
        if not items and page == 1:
            raise DataUnavailable("全市场行情排行无数据")
        return items, total

    async def _fetch_ranking_block(
        self, sort: str, direction: str, pn: int
    ) -> RankingPage:
        payload = await self._get_json(
            f"{self._base}/api/qt/clist/get",
            {
                "pn": str(pn),
                "pz": str(RANKING_PAGE_SIZE),
                "po": "1" if direction == "desc" else "0",
                "np": "1",
                "fltt": "2",
                "invt": "2",
                "fid": RANKING_SORT_FID[sort],
                "fs": ALL_A_SHARE_FS,
                "fields": RANKING_FIELDS,
            },
            endpoint="clist/get/ranking",
        )
        data = (payload or {}).get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):  # 有的接口返回 { "0": {...} }
            diff = list(diff.values())
        total = data.get("total")
        total_value = int(total) if isinstance(total, (int, float)) and total > 0 else None
        ingested = now_utc()
        items: list[RankingItem] = []
        for row in diff:
            try:
                items.append(self.parse_ranking_item(row, ingested_at=ingested))
            except DataUnavailable:
                continue
        return RankingPage(items=items, total=total_value)

    # ---------------------------------------------------------------- 流通股本
    async def get_security_master(self) -> list[SecurityMaster]:
        """全市场证券主数据：逐页 clist 取代码/名称/细分行业/上市日 + 最新价/流通市值。

        上市日是 `f26`（YYYYMMDD）；流通股本 = `f21` ÷ `f2`。上游每页硬上限 100 条
        （`pz` 调大无效），全市场 ~5900 只 → 约 60 次请求 × 0.9s 限速，所以只在采集任务里跑
        （15:15 一次），**不要挂到请求路径上**。停牌/待上市的票 `f2`/`f21`/`f26` 为 `-`：
        股本和上市日都给 `None`，由仓储按「只补空、不覆盖」的口径处理（缺数据不当 0）。
        """
        as_of = now_utc()
        out: list[SecurityMaster] = []
        pn = 1
        while True:
            payload = await self._get_json(
                f"{self._base}/api/qt/clist/get",
                {
                    "pn": str(pn),
                    "pz": str(RANKING_PAGE_SIZE),
                    "po": "0",
                    "np": "1",
                    "fltt": "2",
                    "invt": "2",
                    "fid": "f12",  # 按代码排序：固定顺序才翻得动页
                    "fs": ALL_A_SHARE_FS,
                    "fields": SECURITY_MASTER_FIELDS,
                },
                endpoint="clist/get/security-master",
            )
            data = (payload or {}).get("data") or {}
            diff = data.get("diff") or []
            if isinstance(diff, dict):  # 有的接口返回 { "0": {...} }
                diff = list(diff.values())
            for row in diff:
                parsed = parse_security_master(row, as_of=as_of)
                if parsed is not None:
                    out.append(parsed)
            total = data.get("total")
            total_value = int(total) if isinstance(total, (int, float)) and total > 0 else None
            if not diff or (total_value is not None and pn * RANKING_PAGE_SIZE >= total_value):
                break
            pn += 1
            await asyncio.sleep(0.9)  # 上游限流：跨页才等
        if not out:
            raise DataUnavailable("全市场证券主数据无数据")
        return out

    async def get_security_status(self) -> SecurityStatusSnapshot:
        """风险警示板 ST 快照（盘前 08:30 用，约 1–2 页）。

        `complete=True` 必须同时满足：上游自报 `total` 存在且与返回条数一致；并且
        返回行**要么全是 ST**（`fs` 生效），要么多到像全市场（`fs` 被忽略但列表完整）。
        中间态（少量非 ST + total 对得上）说明 `fs` 语义可疑，标 `complete=False`，
        上层宁可只置 true、不清 false。ST 判断看名称含 ST/*ST，不看板块。
        """
        as_of = now_utc()
        out: list[SecurityMaster] = []
        total_value: int | None = None
        pn = 1
        while True:
            payload = await self._get_json(
                f"{self._base}/api/qt/clist/get",
                {
                    "pn": str(pn),
                    "pz": str(RANKING_PAGE_SIZE),
                    "po": "0",
                    "np": "1",
                    "fltt": "2",
                    "invt": "2",
                    "fid": "f12",  # 按代码排序：固定顺序才翻得动页
                    "fs": RISK_WARNING_FS,
                    "fields": SECURITY_STATUS_FIELDS,
                },
                endpoint="clist/get/security-status",
            )
            data = (payload or {}).get("data") or {}
            diff = data.get("diff") or []
            if isinstance(diff, dict):  # 有的接口返回 { "0": {...} }
                diff = list(diff.values())
            for row in diff:
                parsed = parse_security_master(row, as_of=as_of)
                if parsed is not None:
                    out.append(parsed)
            total = data.get("total")
            if isinstance(total, (int, float)) and total > 0:
                total_value = int(total)
            if not diff or (total_value is not None and pn * RANKING_PAGE_SIZE >= total_value):
                break
            pn += 1
            await asyncio.sleep(0.9)
        if not out:
            raise DataUnavailable("风险警示板 ST 快照无数据")
        non_st = sum(1 for row in out if not row.is_st)
        complete = (
            total_value is not None
            and len(out) == total_value
            # 全是 ST = 风险警示板过滤生效；全市场量级 = 过滤被忽略但列表完整，
            # 两种都能安全清 false。少量非 ST 的中间态不确认，避免误清。
            and (non_st == 0 or total_value >= 3000)
        )
        return SecurityStatusSnapshot(
            rows=tuple(out), complete=complete, upstream_total=total_value
        )

    # ------------------------------------------------------------------ 五档
    async def get_depth(self, code: str) -> Depth:  # 东财不提供五档 → 明确拒绝
        raise DataUnavailable(
            "东财不返回五档盘口，请使用腾讯/新浪盘口适配器（TencentAdapter）"
        )

    # -------------------------------------------------------------------- K线
    async def get_kline_daily(
        self,
        code: str,
        count: int = 120,
        adjust: str = "qfq",
        *,
        period: str = "1d",
    ) -> list[Kline]:
        if adjust not in _ADJUST_TO_FQT:
            raise InvalidArgument(f"adjust 仅支持 {sorted(_ADJUST_TO_FQT)}")
        if period not in _PERIOD_TO_KLT:
            raise InvalidArgument(f"period 仅支持 {sorted(_PERIOD_TO_KLT)}")
        c = normalize_code(code)
        return await self._cache.get_or_set(
            f"kline:{c}:{period}:{adjust}:{count}",
            self._kline_ttl,
            lambda: self._fetch_kline(
                secid_for_code(c),
                c,
                count,
                _ADJUST_TO_FQT[adjust],
                _PERIOD_TO_KLT[period],
            ),
        )

    async def get_index_kline(
        self,
        index: str,
        count: int = 120,
        adjust: str = "none",
        *,
        period: str = "1d",
    ) -> list[Kline]:
        if period not in _PERIOD_TO_KLT:
            raise InvalidArgument(f"period 仅支持 {sorted(_PERIOD_TO_KLT)}")
        secid = secid_for_index(index)
        return await self._cache.get_or_set(
            f"index_kline:{secid}:{period}:{adjust}:{count}",
            self._kline_ttl,
            lambda: self._fetch_kline(
                secid,
                secid_for_index(index),
                count,
                _ADJUST_TO_FQT.get(adjust, "0"),
                _PERIOD_TO_KLT[period],
            ),
        )

    async def get_index_kline_all(
        self, index: str, *, adjust: str = "none"
    ) -> list[Kline]:
        """指数全历史日线：源站单次上限 2000 根，按 `end` 向前翻页直到取空。

        指数通常只有几千根（上证 8000+ 根 = 4~5 页），封顶 30 页防御性止损。
        """
        key = index.strip().lower()
        secid = secid_for_index(key)
        fqt = _ADJUST_TO_FQT.get(adjust, "0")

        async def _load() -> list[Kline]:
            bars: dict[date, Kline] = {}
            end = "20500101"
            for _ in range(30):
                page = await self._fetch_kline(
                    secid, key, 2000, fqt, _PERIOD_TO_KLT["1d"], end=end
                )
                new = [bar for bar in page if bar.trade_date not in bars]
                if not new:
                    break
                for bar in new:
                    bars[bar.trade_date] = bar
                if len(page) < 2000:
                    break
                earliest = min(bar.trade_date for bar in page)
                end = (earliest - timedelta(days=1)).strftime("%Y%m%d")
            return [bars[day] for day in sorted(bars)]

        return await self._cache.get_or_set(
            f"index_kline_all:{secid}:{adjust}", self._kline_ttl, _load
        )

    async def get_daily_kline(
        self, code: str, beg: date, end: date
    ) -> list[DailyBar]:
        """个股日线区间：主列口径 = **不复权原价**（fqt=0），与 `kline_daily` 一致。

        前复权（fqt=1）锚定「今天」，除权后同一段历史的值会变；分批回补拼起来会出现
        前后不一致的序列，所以只用它做 `adj_*` 派生列，不做主列。
        """
        c = normalize_code(code)
        if beg > end:
            raise InvalidArgument("beg 不能晚于 end")
        payload = await self._get_json(
            f"{self._his}/api/qt/stock/kline/get",
            {
                "secid": secid_for_code(c),
                "klt": "101",
                "fqt": "0",
                "beg": beg.strftime("%Y%m%d"),
                "end": end.strftime("%Y%m%d"),
                "fields1": QUOTE_FIELDS1,
                "fields2": DAILY_BAR_FIELDS2,
            },
            endpoint="kline/get",
        )
        data = (payload or {}).get("data") or {}
        klines = data.get("klines") or []
        ingested = now_utc()
        return [self.parse_daily_bar(row, code=c, ingested_at=ingested) for row in klines]

    async def _fetch_kline(
        self, secid: str, code: str, count: int, fqt: str, klt: str, *, end: str = "20500101"
    ) -> list[Kline]:
        if count < 1 or count > 2000:
            raise InvalidArgument("count 必须在 1..2000")
        payload = await self._get_json(
            f"{self._his}/api/qt/stock/kline/get",
            {
                "secid": secid,
                "klt": klt,
                "fqt": fqt,
                "lmt": str(count),
                "end": end,
                "fields1": QUOTE_FIELDS1,
                "fields2": KLINE_FIELDS2,
            },
            endpoint="kline/get",
        )
        data = (payload or {}).get("data") or {}
        klines = data.get("klines")
        if not klines:
            raise DataUnavailable(f"{code} 无 K 线数据")
        ingested = now_utc()
        return [self.parse_kline(row, code=code, ingested_at=ingested) for row in klines]

    # ------------------------------------------------- 涨停 / 炸板 / 跌停 / 强势池
    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        return await self._cache.get_or_set(
            f"zt_pool:{trade_date.isoformat()}",
            self._snapshot_ttl,
            lambda: self._fetch_pool("zt", trade_date),
        )

    async def get_zb_pool(self, trade_date: date) -> list[ZbStock]:
        return await self._cache.get_or_set(
            f"zb_pool:{trade_date.isoformat()}",
            self._snapshot_ttl,
            lambda: self._fetch_pool("zb", trade_date),
        )

    async def get_dt_pool(self, trade_date: date) -> list[DtStock]:
        return await self._cache.get_or_set(
            f"dt_pool:{trade_date.isoformat()}",
            self._snapshot_ttl,
            lambda: self._fetch_pool("dt", trade_date),
        )

    async def get_sprint_pool(self, trade_date: date | None = None) -> list[SprintStock]:
        """强势股池：上游只认当日，`date` 必传但不认历史（2026-11-06 实测）。

        `trade_date` 收下但**不用**：上游今天只回今天这份。历史日期由库读适配器负责。
        """
        return await self._cache.get_or_set(
            "sprint_pool",
            self._snapshot_ttl,
            self._fetch_sprint_pool,
        )

    async def _fetch_pool_items(self, kind: str, trade_date: date) -> list[dict[str, Any]]:
        """按 `Pageindex` 翻页取齐三池，直到拿满上游 `tc`（总条数）或遇到空页。

        为什么不能只打一页（item 265，2026-11-27）：东财 `getTopic{ZT,ZB,DT}Pool`
        接受 `pagesize` 但**按页截断**，`pagesize=300` 时 `tc=419` 只回 300 条，
        采集落库后页面/情绪/连板天梯全按 300 算（owner 报「涨停 300 家，实际 400+」）。
        上游不报错，只是安静少给——所以必须用 `tc` 自校验。
        """
        topic = _POOL_TOPICS[kind]
        # 跌停池没有 fbt 字段，必须按 zdp 排序，否则上游返回 tc=15 但 pool=[]
        sort = "zdp:asc" if kind == "dt" else "fbt:asc"
        merged: dict[str, dict[str, Any]] = {}
        total: int | None = None
        for page_index in range(POOL_MAX_PAGES):
            payload = await self._get_json(
                f"{self._ex}/{topic}",
                {
                    "ut": ZT_POOL_UT,
                    "dpt": "wz.ztzt",
                    "Pageindex": str(page_index),
                    "pagesize": str(POOL_PAGE_SIZE),
                    "sort": sort,
                    "date": trade_date.strftime("%Y%m%d"),
                },
                endpoint=topic,
            )
            data = (payload or {}).get("data")
            if data is None:
                if page_index == 0:
                    label = _POOL_LABELS[kind]
                    raise DataUnavailable(
                        f"{trade_date} {label}无返回（可能非交易日或超 15 日回溯）"
                    )
                # 首页有数据、后续页为空：上游提前结束，按已取到的返回。
                break
            page = list(data.get("pool") or [])
            if total is None:
                total = _int(data.get("tc"))
            for item in page:
                # 盘中列表会变（新封板插入会把后面整体后移），按代码去重防重复；
                # 缺代码的行原样保留，交给解析器抛 gap，不在这里静默吞掉。
                code = str(item.get("c") or "").strip()
                if code:
                    merged.setdefault(code, item)
                else:
                    merged[f"__missing_code_{len(merged)}"] = item
            if not page or (total is None and len(page) < POOL_PAGE_SIZE):
                break
            if total is not None and len(merged) >= total:
                break
            await asyncio.sleep(0.2)
        if total is not None and len(merged) < total:
            raise DataUnavailable(f"{trade_date} {_POOL_LABELS[kind]}分页不完整：取到 {len(merged)}/{total} 家")
        return list(merged.values())

    async def _fetch_pool(self, kind: str, trade_date: date):
        items = await self._fetch_pool_items(kind, trade_date)
        as_of = snapshot_as_of(trade_date, ZT_POOL_READY)
        ingested = now_utc()
        parser = {
            "zt": self.parse_zt_stock,
            "zb": self.parse_zb_stock,
            "dt": self.parse_dt_stock,
        }[kind]
        return [
            parser(item, trade_date=trade_date, as_of=as_of, ingested_at=ingested)
            for item in items
        ]

    async def _fetch_sprint_pool(self) -> list[SprintStock]:
        trade_date = now_cn().date()
        payload = await self._get_json(
            f"{self._ex}/getTopicQSPool",
            {
                "ut": ZT_POOL_UT,
                "dpt": "wz.ztzt",
                "Pageindex": "0",
                "pagesize": "300",
                "sort": "zdp:desc",
                "date": trade_date.strftime("%Y%m%d"),
            },
            endpoint="getTopicQSPool",
        )
        data = (payload or {}).get("data")
        if data is None:
            raise DataUnavailable("强势股池无返回（非交易日 / 上游限流）")
        as_of = snapshot_as_of(trade_date, ZT_POOL_READY)
        ingested = now_utc()
        return [
            self.parse_sprint_stock(
                item, trade_date=trade_date, as_of=as_of, ingested_at=ingested
            )
            for item in (data.get("pool") or [])
        ]

    # --------------------------------------------------------------- 龙虎榜
    async def get_dragon_tiger(self, trade_date: date) -> list[DragonTiger]:
        # 第 7 轮评审 P3d（有意口径）：TTL 内命中缓存直接返回上次结果（含截断态），
        # 不重发 warning、不重写缺口行——未取尽可见性由**首次 fetch 落下的 open
        # 缺口行**持续承载（行保持未收口直到 SyncLhb 完整批次 resolve），命中路径
        # 不存在让缺口「彻底不可见」的窗口。用例钉在
        # test_lhb_pagination::test_dragon_tiger_cache_hit_does_not_relabel_or_rerecord。
        return await self._cache.get_or_set(
            f"lhb:{trade_date.isoformat()}",
            self._snapshot_ttl,
            lambda: self._fetch_dragon_tiger(trade_date),
        )

    def attach_lhb_gap_recorder(self, recorder: Any) -> None:
        """装配期注入缺口记录器（`GapRecorderPort`）；未注入时读侧保持仅日志。"""
        self._lhb_gap_recorder = recorder

    async def _record_dragon_tiger_partial_gap(self, trade_date: date, *, served_rows: int) -> None:
        """dragon-tiger 列表读侧未取尽 → 写 `(lhb, partial)` 缺口行。

        与 `SyncLhb._settle_partial_gap` 命中**同一行**（第 7 轮评审 P3a：不再传
        `source`——设计口径里 `source=''` 表示日级/全源事实（docs/design/
        marketdata-multisource-architecture.md §6.2），本条记录的是「当日 lhb
        未取尽」而非某个源的独立缺口；写入方已由 `detail.served_from` 区分），
        attempts 累加同一笔、`system.data_gap` 事件 subject_id 稳定。

        `reopen=False`（第 7 轮评审 §3 判定）：读侧一次未取尽只说明**上游此刻**
        没读全，不构成「已收口日期的本地数据又不完整」的证据——采集窗口已完整落库
        并 resolve 后，手动探活/偶发读失败不得把缺口翻回未收口（否则 `lhb_landed`
        与评分「已发布」被一条与本地数据无关的读失败永久翻转，且该日窗口已关、
        无人再 resolve）。已收口行仅更新 `last_seen_at`/`detail` 留痕；无行或行仍
        open 时照常新建/累加。记录失败不拦读主流程（`domain/gap.py` 口径）。
        """
        recorder = self._lhb_gap_recorder
        if recorder is None:
            return
        try:
            await recorder.record(
                trade_date=trade_date,
                data_point=LHB_DATA_POINT,
                error_type="insufficient_rows",
                code=PARTIAL_GAP_CODE,
                detail={
                    "partial_reports": ["RPT_DAILYBILLBOARD_DETAILSNEW"],
                    "served_from": "dragon_tiger_read",
                    "served_rows": served_rows,
                    "note": "列表读侧未取尽（后续页失败或触翻页上限）；采集侧收口仍由 SyncLhb 窗口负责",
                },
                reopen=False,
                now=now_utc(),
            )
        except Exception:
            logger.warning("dragon-tiger 读侧 %s partial 缺口行写入失败", trade_date, exc_info=True)

    async def _fetch_dragon_tiger(self, trade_date: date) -> list[DragonTiger]:
        # 第 4 轮评审 P2：旧实现写死 `pageNumber="1"`、`pageSize="500"`，首屏之后
        # 的行被静默当不存在——与 F1 同一条「把部分当全部」缺陷（东财对该榜没有
        # ≤500 行的上限承诺），不是分页参数增强。改为复用 `_lhb_rows` 的
        # 「count + 短页」翻页取尽；首页异常仍保持「未公布」语义抛穿，第 2 页起
        # 异常/触顶 = 未取尽，除该函数自身 warning 外本入口再点名一次——
        # `DragonTiger` 列表出口带不了元数据，至少要日志可查，别让调用方拿到
        # 「看起来完整」的列表。旧请求的 sortColumns=BILLBOARD_NET_AMT 去掉：
        # 折叠判据已是共享选择器（|净额| 降序 + 候选键升序），与服务端排序无关。
        rows, exhausted = await self._lhb_rows(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            trade_date,
            (
                "TRADE_ID,SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,"
                "BILLBOARD_NET_AMT,BILLBOARD_BUY_AMT,BILLBOARD_SELL_AMT,"
                "EXPLANATION,CLOSE_PRICE,CHANGE_RATE"
            ),
        )
        if not rows:
            # success=false / 当日未公布（`_lhb_rows` 首页空 result 返回 ([], True)）。
            raise DataUnavailable(f"{trade_date} 龙虎榜尚未公布或无数据")
        if not exhausted:
            logger.warning(
                "dragon-tiger 读侧 %s 未取尽（后续页失败或触翻页上限），"
                "以下仅为首屏 %s 行折叠结果，不能当完整榜单使用",
                trade_date,
                len(rows),
            )
            # 第 6 轮评审 P3：warning 只进日志，调用方（REST/MCP/用例）拿到的
            # 仍是裸 list——补写既有缺口机制的 `(lhb, partial)` 行做跨进程可见性：
            # `lhb_landed` 与评分侧「已发布」判据按未收口 partial 行判未发布，管理端
            # 缺口列表点名，不改端口签名、不动 REST 契约。收口仍归采集侧
            # （SyncLhb 窗口轮询完整批次后 resolve），读侧只记不解，避免
            # 「一次侥幸取尽」把采集未收口的缺口提前合上。
            await self._record_dragon_tiger_partial_gap(trade_date, served_rows=len(rows))
        as_of = snapshot_as_of(trade_date, dt_time(16, 0))
        ingested = now_utc()
        merged: dict[str, list[tuple[str, DragonTiger]]] = {}
        for row in rows:
            item = self.parse_dragon_tiger(row, trade_date=trade_date, as_of=as_of, ingested_at=ingested)
            tid = str(row.get("TRADE_ID") or "").strip()
            # 兜底候选键 = 8 业务列行内容指纹（缺 TRADE_ID 时用；逐轮编码/标签史与不变量
            # 见 `_lhb_fingerprint` docstring）。
            candidate_id = tid or _lhb_fingerprint(row)
            merged.setdefault(item.code, []).append((candidate_id, item))
        # 补单#4：同票多榜记录折叠走共享选择器（|净额| 降序 + 候选键升序），
        # 不再「严格 abs > 后到者赢」——等绝对净额时旧写法取决于上游返回序。
        out: list[DragonTiger] = []
        for group in merged.values():
            chosen = select_primary_trade_id((cid, it.net_buy) for cid, it in group)
            out.append(next(it for cid, it in group if cid == chosen))
        return out

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        """龙虎榜明细 + 买卖前五席位（3 张报表：明细 / 买入席位 / 卖出席位）。

        读侧兼容入口：只返回明细列表，**不带完整性元数据**。需要判定「本批是否
        三报表取尽」的采集链路（`SyncLhb`）必须用 `get_lhb_batch`。
        第 3 轮评审 R2：本入口遇 partial 返回的是**少行结果**，必须 warning 点名
        未取尽报表——`GetLhbDetail` 用例与回填脚本都从这条出口消费，不能让它成为
        补单#3 防的「少行无提示」在另一条出口的复发点。
        """
        batch = await self.get_lhb_batch(trade_date)
        if not batch.complete:
            logger.warning(
                "lhb 列表入口 %s 未取尽（partial_reports=%s），返回少行结果；"
                "采集链路请走 get_lhb_batch 记 partial 缺口，别把本入口当完整批次",
                trade_date,
                "、".join(batch.partial_reports) or "（未点名）",
            )
        return list(batch.details)

    async def get_lhb_batch(self, trade_date: date) -> LhbBatch:
        return await self._cache.get_or_set(
            f"lhb_detail:{trade_date.isoformat()}",
            self._snapshot_ttl,
            lambda: self._fetch_lhb_batch(trade_date),
        )

    async def _lhb_rows(self, report: str, trade_date: date, columns: str) -> tuple[list[dict], bool]:
        """按上游 `result.count` 翻页取尽一张报表，返回 `(rows, exhausted)`。

        为什么必须翻页（C 路线评审 F1）：单日明细或席位报表行数可以超过一页 500
        （席位报表每条榜单记录最多 10 行，100+ 条记录就会越界）。旧实现写死
        `pageNumber="1"`，首轮只落第一页，配合「当天已有任一行即 landed」的窗口
        轮询，后续页永久缺失。口径对齐 `_fetch_pool_items`（item 265）：用上游
        返回的总数自校验，安静少给也算不完整。`exhausted=False` 表示未取尽
        （后续页拉取失败、或达到 `LHB_MAX_PAGES` 上限仍有剩余），调用方必须按
        partial 处理，不得把已取到的行当完整批次落库。
        """
        rows: list[dict] = []
        total: int | None = None
        for page in range(1, LHB_MAX_PAGES + 1):
            try:
                payload = await self._get_json(
                    f"{self._datacenter}/api/data/v1/get",
                    {
                        "reportName": report,
                        "columns": columns,
                        "filter": f"(TRADE_DATE='{trade_date.isoformat()}')",
                        "pageNumber": str(page),
                        "pageSize": str(LHB_PAGE_SIZE),
                        "source": "WEB",
                        "client": "WEB",
                    },
                    endpoint=f"datacenter/{report}",
                )
            except DataUnavailable:
                # 补单#3（P2）：第 2 页起请求异常同样是「没取尽」——旧实现只在
                # result=null / 触顶时判 partial，第 1 页成功、第 2 页网络异常时
                # 异常穿到 SyncLhb 之外：本批一行不落、partial 缺口不记，旧轮
                # 留下的「完整」状态无人收口。首页异常保持「未公布/源不可用」
                # 语义抛穿（调用方据此记 empty，不是 partial）。
                if page == 1:
                    raise
                logger.warning(
                    "lhb 报表 %s %s 第 %s 页请求异常，按未取尽处理（已取 %s 行）",
                    report, trade_date, page, len(rows),
                )
                return rows, False
            result = (payload or {}).get("result")
            if result is None:
                if page == 1:
                    return [], True  # 未公布/无数据：空且「取尽」，由调用方判语义
                # 后续页返回空 result：上游分页状态异常，剩余行数不明——按未取尽。
                logger.warning(
                    "lhb 报表 %s %s 第 %s 页返回 result=null，按未取尽处理",
                    report, trade_date, page,
                )
                return rows, False
            data = list(result.get("data") or [])
            rows.extend(data)
            if total is None:
                total = _int(result.get("count"))
            if total is not None:
                if len(rows) >= total:
                    return rows, True
            elif not data or len(data) < LHB_PAGE_SIZE:
                # 上游没给 count：短页即视为末页（与 `_fetch_pool_items` 同兜底）。
                return rows, True
            await asyncio.sleep(0.2)
        # 翻页上限仍有剩余：显式 partial（不静默当完整）。
        logger.warning(
            "lhb 报表 %s %s 触到翻页上限 %s（已取 %s 行，total=%s），按未取尽处理",
            report, trade_date, LHB_MAX_PAGES, len(rows), total,
        )
        return rows, False

    async def _fetch_lhb_batch(self, trade_date: date) -> LhbBatch:
        detail_rows, detail_ok = await self._lhb_rows(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            trade_date,
            (
                "TRADE_ID,TRADE_MARKET,SECURITY_CODE,SECURITY_NAME_ABBR,CLOSE_PRICE,"
                "CHANGE_RATE,TURNOVERRATE,ACCUM_AMOUNT,BILLBOARD_NET_AMT,"
                "BILLBOARD_BUY_AMT,BILLBOARD_SELL_AMT,EXPLANATION,SECURITY_TYPE_CODE"
            ),
        )
        if not detail_rows:
            raise DataUnavailable(f"{trade_date} 龙虎榜尚未公布或无数据")
        seat_columns = (
            "TRADE_ID,SECURITY_CODE,OPERATEDEPT_CODE,OPERATEDEPT_NAME,BUY,SELL,NET,"
            "TOTAL_BUYRIO,RISE_PROBABILITY_3DAY"
        )
        # 席位报表取失败不再连坐整批（旧语义抛穿 `SyncLhb`、明细一行不落）：
        # 已取到的明细照写，该报表记入 `partial_reports`——窗口轮询必须继续补。
        try:
            buy_rows, buy_ok = await self._lhb_rows(
                "RPT_BILLBOARD_DAILYDETAILSBUY", trade_date, seat_columns
            )
        except DataUnavailable:
            buy_rows, buy_ok = [], False
        try:
            sell_rows, sell_ok = await self._lhb_rows(
                "RPT_BILLBOARD_DAILYDETAILSSELL", trade_date, seat_columns
            )
        except DataUnavailable:
            sell_rows, sell_ok = [], False
        partial_reports = tuple(
            name
            for name, ok in (
                ("RPT_DAILYBILLBOARD_DETAILSNEW", detail_ok),
                ("RPT_BILLBOARD_DAILYDETAILSBUY", buy_ok),
                ("RPT_BILLBOARD_DAILYDETAILSSELL", sell_ok),
            )
            if not ok
        )
        # 前提（P8 复审登记，P9 加可见性）：席位行缺失（席位报表为空 / 未发布、席位
        # 缺名被丢弃、TRADE_ID 归属不上）时按「这些记录没有席位」处理，明细照写、不记
        # gap。三张报表独立发布，席位报表可能晚于明细——此时写入的明细没有席位，且库里
        # 同日的旧席位会随 replace_lhb 的整日/按主键删除一起被带走。
        # P9 起 `SyncLhb` 对「本批明细非空且未写入任何席位行」记 warning 并在 fact 标
        # `seats_empty`（不区分成因）；是否升级成 gap 仍要产品定口径（docs/roadmap.md 三·六）。
        as_of = snapshot_as_of(trade_date, dt_time(16, 0))
        ingested = now_utc()
        # 席位按 trade_id 归属：同一只股票的多条上榜记录各自带自己的席位
        seats: dict[str, dict[str, list[LhbSeat]]] = {}
        for side, rows in (("buy", buy_rows), ("sell", sell_rows)):
            for row in rows:
                trade_id = str(row.get("TRADE_ID") or "").strip()
                if not trade_id:
                    continue
                try:
                    seat = self._parse_lhb_seat(row, side=side)
                except DataUnavailable:
                    continue
                seats.setdefault(trade_id, {"buy": [], "sell": []})[side].append(seat)
        items: list[LhbDetail] = []
        for row in detail_rows:
            type_code = str(row.get("SECURITY_TYPE_CODE") or "058001001")
            if not type_code.startswith("05800100"):
                continue
            trade_id = str(row.get("TRADE_ID") or "").strip()
            items.append(
                self.parse_lhb_detail(
                    row,
                    trade_date=trade_date,
                    seats=seats.get(trade_id),
                    as_of=as_of,
                    ingested_at=ingested,
                )
            )
        # 一只股票可能因多个原因各上一条榜，标主记录走共享确定性选择器
        # （|净额| 降序 + trade_id 升序，补单#4）——旧 `abs >` 后到者赢，等绝对
        # 净额时结果取决于批内顺序，与派生/评分/画像可能选不同一条。
        # 分组键用 `item.code`（上游原码，本适配器 parse 后已归一）——不变量（第 3
        # 轮评审 R3 成文）：适配器出口的 code 必须已是 `_norm_code` 幂等的归一分区
        # 形态，混码只可能来自导入/回放；roadmap 三·六 11③ 配了只读查询复核该假设，
        # 若出现未归一分区，这里会退化成同票双组、primary 各标一条。
        grouped_items: dict[str, list[LhbDetail]] = {}
        for item in items:
            grouped_items.setdefault(item.code, []).append(item)
        primary_ids = {
            select_primary_trade_id((i.trade_id, i.net_buy) for i in group)
            for group in grouped_items.values()
        }
        return LhbBatch(
            details=tuple(
                replace(item, is_primary=item.trade_id in primary_ids) for item in items
            ),
            partial_reports=partial_reports,
        )

    async def _fetch_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        batch = await self._fetch_lhb_batch(trade_date)
        return list(batch.details)

    @staticmethod
    def _parse_lhb_seat(row: dict[str, Any], *, side: str) -> LhbSeat:
        name = str(row.get("OPERATEDEPT_NAME") or "").strip()
        if not name:
            raise DataUnavailable(f"龙虎榜席位缺名称: {row!r}")
        buy = _dec(row.get("BUY")) or Decimal(0)
        sell = _dec(row.get("SELL")) or Decimal(0)
        net = _dec(row.get("NET"))
        if net is None:
            net = buy - sell
        lowered = name.replace(" ", "")
        if "机构专用" in lowered:
            seat_type = "inst"
        elif "沪股通" in lowered or "深股通" in lowered or "香港中央结算" in lowered:
            seat_type = "north"
        else:
            seat_type = "normal"
        return LhbSeat(
            name=name,
            side=side,
            buy=buy,
            sell=sell,
            net=net,
            seat_type=seat_type,
            seat_code=(str(row.get("OPERATEDEPT_CODE") or "").strip() or None),
            total_buy_rio=_ratio(row.get("TOTAL_BUYRIO")),
            rise_prob_3d=_ratio(row.get("RISE_PROBABILITY_3DAY")),
        )

    @staticmethod
    def parse_lhb_detail(
        row: dict[str, Any],
        *,
        trade_date: date,
        as_of: datetime,
        ingested_at: datetime,
        seats: dict[str, list[LhbSeat]] | None = None,
    ) -> LhbDetail:
        code = normalize_code(str(row.get("SECURITY_CODE") or "").strip())
        if not code:
            raise DataUnavailable(f"龙虎榜记录缺代码: {row!r}")
        buy_amount = _dec(row.get("BILLBOARD_BUY_AMT")) or Decimal(0)
        sell_amount = _dec(row.get("BILLBOARD_SELL_AMT")) or Decimal(0)
        net = _dec(row.get("BILLBOARD_NET_AMT"))
        seat_map = seats or {"buy": [], "sell": []}
        buy_seats = seat_map.get("buy") or []
        sell_seats = seat_map.get("sell") or []
        return LhbDetail(
            code=code,
            name=str(row.get("SECURITY_NAME_ABBR") or ""),
            trade_date=trade_date,
            close_price=_dec(row.get("CLOSE_PRICE")) or Decimal(0),
            change_pct=_ratio(row.get("CHANGE_RATE")),
            turnover_rate=_ratio(row.get("TURNOVERRATE")),
            accum_amount=_dec(row.get("ACCUM_AMOUNT")) or Decimal(0),
            net_buy=net if net is not None else buy_amount - sell_amount,
            buy_inst=sum((s.buy for s in buy_seats if s.seat_type == "inst"), Decimal(0)),
            sell_inst=sum((s.sell for s in sell_seats if s.seat_type == "inst"), Decimal(0)),
            reason=str(row.get("EXPLANATION") or ""),
            trade_id=(str(row.get("TRADE_ID") or "").strip() or f"{code}:{row.get('EXPLANATION') or ''}"),
            trade_market=(str(row.get("TRADE_MARKET") or "").strip() or None),
            buy_amt=buy_amount,
            sell_amt=sell_amount,
            seats_buy=tuple(buy_seats),
            seats_sell=tuple(sell_seats),
            as_of=as_of,
            ingested_at=ingested_at,
        )

    # ------------------------------------------------------------- 板块资金流
    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        """行业/概念板块资金流。分页拉全（上游每页最多 100），页间隔 0.9s 防掐。"""
        if kind not in ("industry", "concept"):
            raise InvalidArgument(f"未知板块类型: {kind}")
        return await self._cache.get_or_set(
            f"sector_flow:{kind}", self._snapshot_ttl, lambda: self._fetch_sector_flow(kind)
        )

    async def _fetch_sector_flow(self, kind: str) -> list[SectorFlow]:
        fs = "m:90+t:2" if kind == "industry" else "m:90+t:3"
        collected: list[dict] = []
        total: int | None = None
        seen: set[str] = set()
        # 页数由上游 total 决定，不能把概念板块截在前 5 页。
        for page in range(1, 101):
            payload = await self._get_json(
                f"{self._base}/api/qt/clist/get",
                {
                    "pn": str(page),
                    "pz": "100",
                    "po": "1",
                    "np": "1",
                    "fltt": "2",
                    "invt": "2",
                    "fid": "f62",
                    "fs": fs,
                    "fields": "f12,f14,f2,f3,f6,f8,f62,f104,f105,f184",
                },
                endpoint="clist/get",
            )
            data = (payload or {}).get("data") or {}
            diff = data.get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            if total is None:
                total = _int(data.get("total")) or 0
            if not diff:
                break
            fresh = []
            for row in diff:
                code = str(row.get("f12") or "").strip()
                if code and code not in seen:
                    seen.add(code)
                    fresh.append(row)
            collected.extend(fresh)
            if total and len(collected) >= total:
                break
            if not fresh or (not total and len(diff) < 100):
                break
            await asyncio.sleep(0.9)
        if total and len(collected) < total:
            raise DataUnavailable(f"板块资金流分页不完整（kind={kind}，已取 {len(collected)}/{total}）")
        if not collected:
            raise DataUnavailable(f"板块资金流无数据（kind={kind}）")
        now = now_cn()
        ingested = now_utc()
        return [
            parse_sector_flow_row(row, kind=kind, as_of=now, ingested_at=ingested)
            for row in collected
        ]

    async def get_sector_members(self, sector_code: str) -> list[SectorMember]:
        code = sector_code.upper().strip()
        if not code.startswith("BK"):
            raise InvalidArgument(f"板块代码应为 BKxxxx: {sector_code}")
        return await self._cache.get_or_set(
            f"sector_members:{code}", self._snapshot_ttl, lambda: self._fetch_sector_members(code)
        )

    async def _fetch_sector_members(self, sector_code: str) -> list[SectorMember]:
        collected: list[dict] = []
        page_size = 100  # 上游实测每页最多 100，pz 调大也无效
        total: int | None = None
        for page in range(1, 21):
            payload = await self._get_json(
                f"{self._base}/api/qt/clist/get",
                {
                    "pn": str(page),
                    "pz": str(page_size),
                    "po": "1",
                    "np": "1",
                    "fltt": "2",
                    "invt": "2",
                    "fid": "f3",
                    "fs": f"b:{sector_code}",
                    "fields": "f12,f14,f2,f3,f6,f8",
                },
                endpoint="clist/get",
            )
            data = (payload or {}).get("data") or {}
            diff = data.get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            if total is None:
                total = _int(data.get("total")) or 0
            if not diff:
                break
            collected.extend(diff)
            if len(collected) >= total or len(diff) < page_size:
                break
            await asyncio.sleep(0.9)
        members: list[SectorMember] = []
        for row in collected:
            raw_code = str(row.get("f12") or "").strip()
            if not raw_code.isdigit():
                continue
            price = _dec(row.get("f2"))
            members.append(
                SectorMember(
                    sector_code=sector_code,
                    code=normalize_code(raw_code),
                    name=str(row.get("f14") or ""),
                    price=price if price is not None else Decimal(0),
                    change_pct=_ratio(row.get("f3")),
                    amount=_dec(row.get("f6")) or Decimal(0),
                    turnover_pct=_ratio(row.get("f8")),
                )
            )
        return members

    async def get_sector_flow_history(
        self, sector_code: str, days: int = 90
    ) -> list[SectorFlowPoint]:
        """板块资金流历史：必须走 fflow/daykline（板块 kline/get 的 f62 恒 0）。"""
        code = sector_code.upper().strip()
        if not code.startswith("BK"):
            raise InvalidArgument(f"板块代码应为 BKxxxx: {sector_code}")
        limit = max(1, min(int(days), 250))
        payload = await self._get_json(
            f"{self._his}/api/qt/stock/fflow/daykline/get",
            {
                "lmt": str(limit),
                "klt": "101",
                "secid": f"90.{code}",
                "fields1": "f1,f2,f3,f7",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
                "ut": "b2884a393a59ad64002292a3e90d46a5",
            },
            endpoint="fflow/daykline/get",
        )
        data = (payload or {}).get("data") or {}
        klines = data.get("klines") or []
        points: list[SectorFlowPoint] = []
        for line in klines:
            parts = str(line).split(",")
            if len(parts) < 15:
                continue
            try:
                trade_date = date.fromisoformat(parts[0])
            except ValueError:
                continue
            points.append(
                SectorFlowPoint(
                    trade_date=trade_date,
                    main_net=_dec(parts[1]) or Decimal(0),
                    small_net=_dec(parts[2]) or Decimal(0),
                    mid_net=_dec(parts[3]) or Decimal(0),
                    big_net=_dec(parts[4]) or Decimal(0),
                    super_net=_dec(parts[5]) or Decimal(0),
                    main_pct=_ratio(parts[6]),
                    close=_dec(parts[11]) or Decimal(0),
                    change_pct=_ratio(parts[12]),
                )
            )
        if not points:
            raise DataUnavailable(f"{sector_code} 无板块资金流历史")
        return points


    async def get_sector_kline_history(
        self, sector_code: str, days: int = 90
    ) -> list[SectorKlinePoint]:
        """板块日 K 历史（成交额/收盘/涨跌幅）。

        与 `get_sector_flow_history` 的分工：资金流走 `fflow/daykline`，成交额只能走
        `kline/get`（fflow 没有成交额字段）。secid 前缀固定 `90.`，与资金流一致。
        """
        code = sector_code.upper().strip()
        if not code.startswith("BK"):
            raise InvalidArgument(f"板块代码应为 BKxxxx: {sector_code}")
        limit = max(1, min(int(days), 250))
        payload = await self._get_json(
            f"{self._his}/api/qt/stock/kline/get",
            {
                "secid": f"90.{code}",
                "klt": "101",
                "fqt": "1",
                "lmt": str(limit),
                "end": "20500101",
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            },
            endpoint="kline/get(sector)",
        )
        data = (payload or {}).get("data") or {}
        points: list[SectorKlinePoint] = []
        for line in data.get("klines") or []:
            parts = str(line).split(",")
            if len(parts) < 10:
                continue
            try:
                trade_date = date.fromisoformat(parts[0])
            except ValueError:
                continue
            amount = _dec(parts[6])
            close = _dec(parts[2])
            if amount is None or close is None:
                continue
            points.append(
                SectorKlinePoint(
                    trade_date=trade_date,
                    amount=amount,
                    close=close,
                    change_pct=_ratio(parts[8]),
                )
            )
        if not points:
            raise DataUnavailable(f"{sector_code} 无板块日K历史")
        return points

    # ------------------------------------------------------------- 两融北向
    async def get_margin_trades(self, days: int = 5) -> list[MarginTradeRow]:
        """融资融券历史汇总（datacenter `RPTA_RZRQ_LSHJ`，单位元，T+1 发布）。

        只给两融三列：`RZYE` 融资余额、`RQYE` 融券余额、`RZRQYE` 两融余额（元）。
        **北向不再补**：沪深股通净买入自 2024-08 起停发（`NET_DEAL_AMT` 恒 null），
        额度余额随额度上限取消也恒 null，两融标的数不在本报表内 —— 这三列留 None，
        由上层按 gap 口径说明，不写 0。
        """
        limit = max(1, min(int(days), 30))
        payload = await self._get_json(
            f"{self._datacenter}/api/data/v1/get",
            {
                "reportName": "RPTA_RZRQ_LSHJ",
                "columns": "ALL",
                "sortColumns": "DIM_DATE",
                "sortTypes": "-1",
                "pageNumber": "1",
                "pageSize": str(limit),
                "source": "WEB",
                "client": "WEB",
            },
            endpoint="datacenter/RPTA_RZRQ_LSHJ",
        )
        result = (payload or {}).get("result")
        rows = (result or {}).get("data") or []
        if not rows:
            raise DataUnavailable("东财两融汇总未返回数据")
        out: list[MarginTradeRow] = []
        for row in rows:
            trade_date = _date_of(row.get("DIM_DATE"))
            if trade_date is None:
                continue
            out.append(
                MarginTradeRow(
                    trade_date=trade_date,
                    margin_balance=_dec(row.get("RZRQYE")) or _sum_optional(
                        _dec(row.get("RZYE")), _dec(row.get("RQYE"))
                    ),
                    margin_finance=_dec(row.get("RZYE")),
                    margin_securities=_dec(row.get("RQYE")),
                )
            )
        if not out:
            raise DataUnavailable("东财两融汇总日期列无法解析")
        return sorted(out, key=lambda item: item.trade_date, reverse=True)

    # ----------------------------------------------------------------- 资讯
    async def get_news(self, topic: str | None, since: datetime) -> list[News]:
        raise DataUnavailable("财联社资讯源尚未接入（签名算法待迁移），当前不返回资讯")

    # ------------------------------------------------------------- HTTP 基础
    async def _get_json(
        self, url: str, params: dict[str, str], *, endpoint: str
    ) -> dict[str, Any]:
        headers = _EM_HEADERS
        last_error: Exception | None = None
        for attempt in range(self._retries):
            if attempt:
                # 退避放在「上一次真发过」之后：熔断短路时不该再空转等待
                await asyncio.sleep(0.3 * (2 ** (attempt - 1)))
            try:
                resp = await self._client.get(
                    url, params=params, headers=headers, timeout=self._timeout
                )
                if resp.status_code == 429:
                    raise DataUnavailable("数据源限流 429", code="rate_limited")
                resp.raise_for_status()
                payload = resp.json()
                await self._save_raw(endpoint, params, payload, resp.status_code)
                if isinstance(payload, dict) and payload.get("rc") not in (None, 0) and payload.get("data") is None:
                    raise DataUnavailable(f"东财业务响应拒绝 endpoint={endpoint} rc={payload['rc']}", code="source_rejected")
                return payload
            except UpstreamBlocked as exc:
                # 上游闸门主动拦截（熔断冷却 / 限速等待超时）：一个字节都没发，
                # 重试只会加深封禁、把调用方阻塞得更久 → 立刻交还降级链
                last_error = exc
                logger.debug(
                    "eastmoney endpoint=%s 上游拦截，跳过重试 source=upstream_blocked",
                    endpoint,
                )
                break
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                if isinstance(
                    exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError)
                ):
                    # 连上了但被上游/边缘断掉：把当前钉子判坏，下一次重试换下一台
                    edge.report_failure(_host_of(url))
                logger.warning(
                    "eastmoney request failed endpoint=%s attempt=%s err=%s",
                    endpoint,
                    attempt + 1,
                    exc,
                )
        await self._save_raw(endpoint, params, {"error": str(last_error)}, None)
        raise DataUnavailable(f"东财接口不可用: {endpoint}（{last_error}）")

    async def _save_raw(
        self,
        endpoint: str,
        params: dict[str, str],
        payload: Any,
        status: int | None,
    ) -> None:
        if self._raw is None:
            return
        try:
            await self._raw.save(
                "eastmoney",
                endpoint,
                request=params,
                payload=payload,
                status=status,
            )
        except OSError as exc:  # 落盘失败不能阻断业务，但必须留痕
            logger.error("raw store write failed: %s", exc)

    # --------------------------------------------------------------- 解析器
    @staticmethod
    def parse_quote(data: dict[str, Any], *, ingested_at: datetime) -> Quote:
        """解析 `stock/get` / `ulist.np/get` 的 data 节点（fltt=2 口径）。"""
        raw_code = str(data.get("f57") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"行情记录缺代码或格式非法: {data.get('f57')!r}")
        code = normalize_code(raw_code)
        name = str(data.get("f58") or "").strip()
        price = _dec(data.get("f43"))
        prev_close = _dec(data.get("f60"))
        if not code or price is None or prev_close is None:
            raise DataUnavailable(f"{code or '?'} 行情字段不完整（停牌或无现价）")
        change_pct_raw = _dec(data.get("f170"))
        if change_pct_raw is None and prev_close > 0:
            change_pct_raw = (price / prev_close - 1) * 100
        change_pct = (change_pct_raw or Decimal(0)) / Decimal(100)
        change_pct = change_pct.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        limit_up = limit_down = None
        if prev_close > 0:
            limit_up, limit_down = limit_prices(prev_close, code, name)
        volume_hands = _int(data.get("f47")) or 0
        return Quote(
            code=code,
            name=name,
            price=price,
            change_pct=change_pct,
            prev_close=prev_close,
            limit_up=limit_up,
            limit_down=limit_down,
            volume=volume_hands * 100,
            amount=_dec(data.get("f48")) or Decimal(0),
            open=_dec(data.get("f46")),
            high=_dec(data.get("f44")),
            low=_dec(data.get("f45")),
            as_of=_epoch_to_cn(data.get("f86")) or ingested_at,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_index_quote(data: dict[str, Any], *, ingested_at: datetime) -> IndexQuote:
        """解析 `ulist.np/get` 的一行指数报价（字段见 `INDEX_QUOTE_FIELDS`）。

        `secid` 由响应里的 `f13`（市场）+ `f12`（代码）还原：指数代码跨市场会重名
        （`000001` 既是上证也是平安），只留 `f12` 会把两个市场混成一个 key。
        没有现价/昨收的行视为停牌或无报价，抛 `DataUnavailable` 让调用方跳过。

        `f13` 用 `is None` 判空而**不能**用 `or`：深市/北交的 `f13` 是整数 `0`，
        `0 or ""` 会把它当缺失，15 个 `0.`/`2.` 前缀的指数因此全被跳过
        （2026-11-30 现场：沪深同批请求只有沪市拿到 live）。
        """
        code = "" if data.get("f12") is None else str(data["f12"]).strip()
        market = "" if data.get("f13") is None else str(data["f13"]).strip()
        if not code or not market.isdigit():
            raise DataUnavailable(f"指数报价缺 secid: f12={data.get('f12')!r} f13={data.get('f13')!r}")
        price = _dec(data.get("f2"))
        if price is None or price <= 0:
            raise DataUnavailable(f"{market}.{code} 无现价（停牌或无报价）")
        prev_close = _dec(data.get("f18"))
        change_raw = _dec(data.get("f3"))
        if change_raw is not None:
            change_pct: Decimal | None = (change_raw / Decimal(100)).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
        elif prev_close is not None and prev_close > 0:
            change_pct = (price / prev_close - 1).quantize(
                Decimal("0.000001"), rounding=ROUND_HALF_UP
            )
        else:
            change_pct = None
        high = _dec(data.get("f15"))
        low = _dec(data.get("f16"))
        # 指数的开盘价是 `f17`（`f46` 对指数为 "-"，别拿个股的字段编号套过来）。
        # 但上游偶尔会串字段/停牌脏值，开盘价必须落在当日高低区间内；越界就置 None 并
        # 告警，宁缺也不拿错误数字冒充开盘价（2026-11-30 现场：接口把上一交易日 open
        # 混进今日 OHLC，sh open=3482.38 < low=3592.51）。
        open_ = _dec(data.get("f17"))
        if open_ is not None and low is not None and high is not None and not (
            low <= open_ <= high
        ):
            logger.warning(
                "指数 %s.%s 开盘价越界，置 None: open=%s high=%s low=%s",
                market,
                code,
                open_,
                high,
                low,
            )
            open_ = None
        return IndexQuote(
            secid=f"{market}.{code}",
            code=code,
            name=str(data.get("f14") or "").strip(),
            price=price,
            change_pct=change_pct,
            prev_close=prev_close,
            high=high,
            low=low,
            amount=_dec(data.get("f6")),
            as_of=_epoch_to_cn(data.get("f124")) or ingested_at,
            ingested_at=ingested_at,
            open=open_,
        )

    @staticmethod
    def parse_ulist_quote(data: dict[str, Any], *, ingested_at: datetime) -> Quote:
        """解析 `ulist.np/get` 的一行（字段编号与 stock/get 不同，见 ULIST_FIELDS）。"""
        raw_code = str(data.get("f12") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"批量行情缺代码: {data.get('f12')!r}")
        code = normalize_code(raw_code)
        name = str(data.get("f14") or "").strip()
        price = _dec(data.get("f2"))
        prev_close = _dec(data.get("f18"))
        if price is None or prev_close is None or price <= 0 or prev_close <= 0:
            raise DataUnavailable(f"{code} 行情字段不完整（停牌或无现价）")
        change_raw = _dec(data.get("f3"))
        change_pct = (
            (change_raw / Decimal(100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if change_raw is not None
            else (price / prev_close - 1).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        )
        limit_up, limit_down = limit_prices(prev_close, code, name)
        volume_hands = _int(data.get("f5")) or 0
        return Quote(
            code=code,
            name=name,
            price=price,
            change_pct=change_pct,
            prev_close=prev_close,
            limit_up=limit_up,
            limit_down=limit_down,
            volume=volume_hands * 100,
            amount=_dec(data.get("f6")) or Decimal(0),
            open=_dec(data.get("f17")),
            high=_dec(data.get("f15")),
            low=_dec(data.get("f16")),
            as_of=_epoch_to_cn(data.get("f124")) or ingested_at,
            ingested_at=ingested_at,
            source="eastmoney_ulist",
        )

    @staticmethod
    def parse_ranking_item(row: dict[str, Any], *, ingested_at: datetime) -> RankingItem:
        """解析 `clist/get` 的一行（fltt=2 口径）。

        东财对停牌/无数据的字段返回 `-`：一律解析为 None（上层进 gap），绝不填 0。
        """
        raw_code = str(row.get("f12") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"排行记录缺代码或格式非法: {row.get('f12')!r}")
        code = normalize_code(raw_code)
        change_raw = _dec(row.get("f3"))
        turnover_raw = _dec(row.get("f8"))
        volume_hands = _int(row.get("f5"))
        return RankingItem(
            code=code,
            name=str(row.get("f14") or "").strip(),
            price=_dec(row.get("f2")),
            change_pct=(
                None
                if change_raw is None
                else (change_raw / Decimal(100)).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
            ),
            volume=None if volume_hands is None else volume_hands * 100,
            amount=_dec(row.get("f6")),
            turnover_rate=(
                None
                if turnover_raw is None
                else (turnover_raw / Decimal(100)).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
            ),
            as_of=_epoch_to_cn(row.get("f124")) or ingested_at,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_daily_bar(row: str, *, code: str, ingested_at: datetime) -> DailyBar:
        """解析 kline/get 一行：date,open,close,high,low,volume(手),amount,振幅,涨跌幅%。

        `change_pct` 在这里就 ÷100 变成比例（1.59 → 0.0159）——全库约定是 ratio，
        存百分数会让前端放大 100 倍（见 `docs/data-bootstrap.md`）。
        """
        parts = str(row).split(",")
        if len(parts) < 9:
            raise DataUnavailable(f"日线字段不足: {row!r}")
        trade_date = date.fromisoformat(parts[0])
        now = now_cn()
        close_dt = combine_cn(trade_date, MARKET_CLOSE)
        as_of = now if trade_date == now.date() and now < close_dt else close_dt
        change = _num(parts[8])
        return DailyBar(
            code=code,
            trade_date=trade_date,
            open=_dec(parts[1]) or Decimal(0),
            close=_dec(parts[2]) or Decimal(0),
            high=_dec(parts[3]) or Decimal(0),
            low=_dec(parts[4]) or Decimal(0),
            volume=(_int(parts[5]) or 0) * 100,  # 东财给手，库内统一存股
            amount=_dec(parts[6]),
            change_pct=None if change is None else _ratio(str(change)),
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_kline(row: str, *, code: str, ingested_at: datetime) -> Kline:
        """解析 kline/get 的一行：date,open,close,high,low,volume,amount,..."""
        parts = str(row).split(",")
        if len(parts) < 7:
            raise DataUnavailable(f"K 线字段不足: {row!r}")
        trade_date = date.fromisoformat(parts[0])
        volume_hands = _int(parts[5]) or 0
        now = now_cn()
        close_dt = combine_cn(trade_date, MARKET_CLOSE)
        as_of = now if trade_date == now.date() and now < close_dt else close_dt
        return Kline(
            code=code,
            trade_date=trade_date,
            open=_dec(parts[1]) or Decimal(0),
            close=_dec(parts[2]) or Decimal(0),
            high=_dec(parts[3]) or Decimal(0),
            low=_dec(parts[4]) or Decimal(0),
            volume=volume_hands * 100,
            amount=_dec(parts[6]) or Decimal(0),
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_zt_stock(
        row: dict[str, Any],
        *,
        trade_date: date,
        as_of: datetime,
        ingested_at: datetime,
    ) -> ZtStock:
        raw_code = str(row.get("c") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"涨停池记录缺代码: {row!r}")
        code = normalize_code(raw_code)
        price = _dec(row.get("p"))
        if price is not None:
            price = price / Decimal(1000)  # 该接口价格放大 1000 倍
        zdp = _dec(row.get("zdp"))
        hs = _dec(row.get("hs"))
        board_count = _int(row.get("lbc")) or 1
        seal_amount = _dec(row.get("fund")) or Decimal(0)
        float_cap = _dec(row.get("ltsz"))
        stat = row.get("zttj") or {}
        stat_days = _int(stat.get("days")) if isinstance(stat, dict) else None
        stat_ct = _int(stat.get("ct")) if isinstance(stat, dict) else None
        return ZtStock(
            code=code,
            name=str(row.get("n") or ""),
            first_limit_time=EastmoneyAdapter._pool_time(trade_date, row.get("fbt")),
            last_limit_time=EastmoneyAdapter._pool_time(trade_date, row.get("lbt")),
            break_count=_int(row.get("zbc")) or 0,
            seal_amount=seal_amount,
            turnover_pct=(hs / Decimal(100)) if hs is not None else Decimal(0),
            limit_days=board_count,
            price=price,
            change_pct=(zdp / Decimal(100)) if zdp is not None else None,
            sector=str(row.get("hybk") or "") or None,
            board_count=board_count,
            zt_stat=(
                f"{stat_days}日{stat_ct}板"
                if stat_days is not None and stat_ct is not None
                else None
            ),
            seal_ratio=(
                (seal_amount / float_cap).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
                if float_cap and float_cap > 0
                else None
            ),
            float_cap=float_cap,
            amount=_dec(row.get("amount")),
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_zb_stock(
        row: dict[str, Any],
        *,
        trade_date: date,
        as_of: datetime,
        ingested_at: datetime,
    ) -> ZbStock:
        """炸板池（无 lbt / fund 字段）。"""
        raw_code = str(row.get("c") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"炸板池记录缺代码: {row!r}")
        code = normalize_code(raw_code)
        price = _dec(row.get("p"))
        if price is not None:
            price = price / Decimal(1000)
        zdp = _dec(row.get("zdp"))
        hs = _dec(row.get("hs"))
        return ZbStock(
            code=code,
            name=str(row.get("n") or ""),
            first_limit_time=EastmoneyAdapter._pool_time(trade_date, row.get("fbt")),
            break_count=_int(row.get("zbc")) or 0,
            turnover_pct=(hs / Decimal(100)) if hs is not None else Decimal(0),
            price=price,
            change_pct=(zdp / Decimal(100)) if zdp is not None else None,
            sector=str(row.get("hybk") or "") or None,
            amount=_dec(row.get("amount")),
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_dt_stock(
        row: dict[str, Any],
        *,
        trade_date: date,
        as_of: datetime,
        ingested_at: datetime,
    ) -> DtStock:
        """跌停池（`days` 是连续跌停天数；无 fbt/lbt）。"""
        raw_code = str(row.get("c") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"跌停池记录缺代码: {row!r}")
        code = normalize_code(raw_code)
        price = _dec(row.get("p"))
        if price is not None:
            price = price / Decimal(1000)
        zdp = _dec(row.get("zdp"))
        hs = _dec(row.get("hs"))
        return DtStock(
            code=code,
            name=str(row.get("n") or ""),
            days=_int(row.get("days")) or 1,
            turnover_pct=(hs / Decimal(100)) if hs is not None else Decimal(0),
            price=price,
            change_pct=(zdp / Decimal(100)) if zdp is not None else None,
            sector=str(row.get("hybk") or "") or None,
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_sprint_stock(
        row: dict[str, Any],
        *,
        trade_date: date,
        as_of: datetime,
        ingested_at: datetime,
    ) -> SprintStock:
        raw_code = str(row.get("c") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"强势股池记录缺代码: {row!r}")
        code = normalize_code(raw_code)
        price = _dec(row.get("p"))
        if price is not None:
            price = price / Decimal(1000)
        zdp = _dec(row.get("zdp"))
        hs = _dec(row.get("hs"))
        return SprintStock(
            code=code,
            name=str(row.get("n") or ""),
            price=price,
            change_pct=(zdp / Decimal(100)) if zdp is not None else None,
            turnover_pct=(hs / Decimal(100)) if hs is not None else None,
            sector=str(row.get("hybk") or "") or None,
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def parse_dragon_tiger(
        row: dict[str, Any],
        *,
        trade_date: date,
        as_of: datetime,
        ingested_at: datetime,
    ) -> DragonTiger:
        raw_code = str(row.get("SECURITY_CODE") or "").strip()
        if not raw_code.isdigit():
            raise DataUnavailable(f"龙虎榜记录缺代码: {row!r}")
        code = normalize_code(raw_code)
        return DragonTiger(
            code=code,
            name=str(row.get("SECURITY_NAME_ABBR") or ""),
            trade_date=trade_date,
            net_buy=_dec(row.get("BILLBOARD_NET_AMT")) or Decimal(0),
            buy_inst=(),
            sell_inst=(),
            reason=str(row.get("EXPLANATION") or ""),
            as_of=as_of,
            ingested_at=ingested_at,
        )

    @staticmethod
    def _pool_time(trade_date: date, raw: Any) -> datetime | None:
        if raw is None or str(raw).strip() in ("", "-", "0"):
            return None
        try:
            return combine_cn(trade_date, parse_hhmmss(str(raw)))
        except ValueError:
            return None


class EastmoneyCalendarAdapter:
    """从沪深 300 指数日线倒推历史交易日（docs/time-semantics.md §3）。

    **「今天/未来」不由日线决定**：今天的日线要收盘后才有，`TradingCalendar`
    对 `d >= today` 走离线休市表（`marketdata/domain/trading_days.py`）。
    本适配器只管拉历史日线与缓存。

    缓存 TTL 不能跨过 09:30：开盘前拿到的那份日历只含昨天及以前，
    若 1 小时 TTL 一直续着，09:30 之后的采集仍会用开盘前的缓存。
    因此 TTL = 距「今天 09:30 或今天收盘」较近者的秒数，收盘后到次日 09:30。
    """

    #: 缓存下限，避免边界刚过就每次重拉
    MIN_TTL_SECONDS = 60.0

    def __init__(
        self,
        kline_port,
        *,
        cache: TTLCache | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._kline = kline_port
        self._cache = cache if cache is not None else TTLCache()
        self._clock = clock or now_cn

    async def get_calendar(self) -> TradingCalendar:
        return await self._cache.get_or_set(
            "calendar", self._ttl_seconds(), self.refresh
        )

    async def refresh(self) -> TradingCalendar:
        bars = await self._kline.get_index_kline("hs300", count=2000)
        days = tuple(bar.trade_date for bar in bars)
        if not days:
            raise DataUnavailable("无法从指数日线构建交易日历")
        calendar = TradingCalendar.from_dates(days)
        await self._cache.set("calendar", calendar, self._ttl_seconds())
        return calendar

    def _ttl_seconds(self) -> float:
        """缓存到下一个 09:30 或今日收盘，取较近者；收盘后到次日 09:30。"""
        current = to_cn(self._clock())
        today = current.date()
        boundaries = [
            combine_cn(today, CONTINUOUS_AM_START),
            combine_cn(today, MARKET_CLOSE),
            combine_cn(today + timedelta(days=1), CONTINUOUS_AM_START),
        ]
        boundary = next(moment for moment in boundaries if moment > current)
        return max((boundary - current).total_seconds(), self.MIN_TTL_SECONDS)


def parse_valuation_row(
    data: dict[str, Any], *, ingested_at: datetime
) -> ValuationRow | None:
    """解析 `ulist.np/get` 的一行估值字段（S2，字段见 `VALUATION_FIELDS`）。

    口径（2026-12-09 实测）：
    - 停牌/退市/无数据的字段是字符串 `"-"`，一律 `None`，**不填 0**；
    - PE/PB 亏损可为负，原样保留（`-57.61` 是有效事实）；
    - 量比、市值 <= 0 视为缺失（上游偶发壳行），不写 0；
    - 缺代码的行返回 `None`（调用方跳过），不插无主键的行。
    """
    raw_code = str(data.get("f12") or "").strip()
    if not raw_code.isdigit():
        return None
    pe_ttm = _dec(data.get("f9"))
    pb = _dec(data.get("f23"))
    volume_ratio = _dec(data.get("f10"))
    total_cap = _dec(data.get("f20"))
    float_cap = _dec(data.get("f21"))
    if volume_ratio is not None and volume_ratio <= 0:
        volume_ratio = None
    if total_cap is not None and total_cap <= 0:
        total_cap = None
    if float_cap is not None and float_cap <= 0:
        float_cap = None
    return ValuationRow(
        code=normalize_code(raw_code),
        pe_ttm=pe_ttm,
        pb=pb,
        volume_ratio=volume_ratio,
        total_cap=total_cap,
        float_cap=float_cap,
        as_of=_epoch_to_cn(data.get("f124")) or ingested_at,
    )


def parse_live_screen_row(
    data: dict[str, Any], *, ingested_at: datetime
) -> LiveScreenQuote | None:
    """解析 `clist/get` / `ulist.np/get` 的一行盘中选股快照（S1，字段见
    `LIVE_SCREEN_FIELDS`；两个端点字段编号一致）。

    口径：
    - `f5` 是**手**，×100 存股；缺了留 `None`（不当 0）；
    - `f3` 是百分数，÷100 存 ratio（4 位精度，与 `numeric(7,4)` 对齐）；缺失时
      用 `f2/f18 - 1` 兜底，两者都缺才是 `None`；
    - `f10` 是量比 multiple，`<= 0` 视为缺失（缺 f10 不放行 C2）；
    - 无代码 / 无价（停牌、退市）→ `None`（调用方把代码记进 `empty_codes`）。
    """
    raw_code = str(data.get("f12") or "").strip()
    if not raw_code.isdigit():
        return None
    price = _dec(data.get("f2"))
    if price is None or price <= 0:
        return None
    prev_close = _dec(data.get("f18"))
    change_pct = _percent_to_ratio(data.get("f3"))
    if change_pct is not None:
        change_pct = change_pct.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    elif prev_close is not None and prev_close > 0:
        change_pct = ((price / prev_close) - 1).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
    volume_ratio = _dec(data.get("f10"))
    if volume_ratio is not None and volume_ratio <= 0:
        volume_ratio = None
    volume_hands = _int(data.get("f5"))
    open_price = _dec(data.get("f17"))
    high_price = _dec(data.get("f15"))
    low_price = _dec(data.get("f16"))
    if open_price is not None and open_price <= 0:
        open_price = None
    if high_price is not None and high_price <= 0:
        high_price = None
    if low_price is not None and low_price <= 0:
        low_price = None
    return LiveScreenQuote(
        code=normalize_code(raw_code),
        name=str(data.get("f14") or "").strip(),
        price=price,
        change_pct=change_pct,
        prev_close=prev_close,
        volume=None if volume_hands is None else volume_hands * 100,
        amount=_dec(data.get("f6")),
        volume_ratio=volume_ratio,
        as_of=_epoch_to_cn(data.get("f124")) or ingested_at,
        open=open_price,
        high=high_price,
        low=low_price,
    )


def parse_stock_extras(data: dict[str, Any]) -> StockExtras:
    """解析 ulist 的附加字段（百分比 ÷100，市值/净流入元）。"""
    code = str(data.get("f12") or "").strip()
    if not code:
        raise DataUnavailable("个股详情缺少代码")
    turnover = _dec(data.get("f8"))
    industry = data.get("f100")
    return StockExtras(
        code=code,
        turnover_rate=(
            None
            if turnover is None
            else (turnover / Decimal(100)).quantize(Decimal("0.0001"))
        ),
        volume_ratio=_dec(data.get("f10")),
        pe_ttm=_dec(data.get("f9")),
        pb=_dec(data.get("f23")),
        float_cap=_dec(data.get("f21")),
        total_cap=_dec(data.get("f20")),
        main_net=_dec(data.get("f62")),
        industry=str(industry).strip() if industry else None,
    )


def parse_stock_flow(data: dict[str, Any]) -> StockFlowRow:
    """解析 ulist 资金流一行（占比字段是百分数，÷100 转 ratio）。"""
    code = str(data.get("f12") or "").strip()
    if not code:
        raise DataUnavailable("资金流缺少代码")
    return StockFlowRow(
        code=code,
        main_net=_dec(data.get("f62")),
        main_pct=_ratio(data.get("f184")),
        super_net=_dec(data.get("f66")),
        super_pct=_ratio(data.get("f69")),
        big_net=_dec(data.get("f72")),
        big_pct=_ratio(data.get("f75")),
        small_net=_dec(data.get("f84")),
        small_pct=_ratio(data.get("f87")),
    )


def parse_stock_theme(data: dict[str, Any]) -> StockThemeRow:
    """解析 stock/get 的题材字段：f129 是用逗号拼起来的概念标签串。"""
    code = str(data.get("f57") or "").strip()
    if not code:
        raise DataUnavailable("题材缺少代码")
    region = data.get("f128")
    region_text = str(region).strip() if region not in (None, "", "-") else None
    raw = str(data.get("f129") or "")
    themes = tuple(
        part.strip()
        for part in raw.replace("|", ",").replace(";", ",").split(",")
        if part.strip() and part.strip() != "-"
    )
    return StockThemeRow(
        code=code,
        name=str(data.get("f58") or "").strip() or None,
        industry=str(data.get("f100") or "").strip() or None,
        region=region_text,
        themes=themes,
    )


def parse_minute_bar(row: str, *, ingested_at: datetime, klt: int = 5) -> MinuteBar:
    """解析分钟 K 线一行：`YYYY-MM-DD HH:MM,open,close,high,low,volume,amount`。"""
    parts = str(row).split(",")
    if len(parts) < 6:
        raise DataUnavailable(f"分钟 K 线字段不足: {row!r}")
    try:
        bar_time = datetime.fromisoformat(parts[0].strip()).replace(tzinfo=CN_TZ)
    except ValueError as exc:  # pragma: no cover - 上游格式变化
        raise DataUnavailable(f"分钟 K 线时间无法解析: {parts[0]!r}") from exc
    volume_hands = _int(parts[5]) or 0
    return MinuteBar(
        bar_time=bar_time,
        open=_dec(parts[1]) or Decimal(0),
        close=_dec(parts[2]) or Decimal(0),
        high=_dec(parts[3]) or Decimal(0),
        low=_dec(parts[4]) or Decimal(0),
        volume=volume_hands * 100,
        amount=_dec(parts[6]) if len(parts) > 6 else None,
        klt=klt,
        ingested_at=ingested_at,
    )
