"""指数目录：key / 显示名 / 分组 / secid / 币种 / 收盘判定的唯一来源。

为什么放在 `domain` 而不是 `application`：
- 基础设施要它——`EastmoneyAdapter.secid_for_index` 决定请求哪个 secid；
- 应用层也要它——快照、全量列表、日线/分时接口都按同一张表出数。
按四层依赖方向（`infrastructure → domain ← application`），只有 domain 能被两边同时
引用；放 application 会让 infrastructure 反向 import，`docs/architecture.md` 不允许。

这张表只描述「上游有什么」：价格、覆盖区间、缺失原因仍以库/上游为准。`snapshot=True`
的 16 项是历史 `/market/index-snapshot` 的字面集合（6 个 A 股 + 10 个外盘），新增标的默认
不进快照，避免顶栏与 agent watch 目标被动扩容（`tests/test_watch_subjects.py` 守着）。

`close_at` 与 `session` 是两件事，别混：
- `close_at`（北京时间，`(跨日偏移, 时刻)`）判「这根日线此刻是否已定格」（`is_final`/`stale`）；
- `session`（`MarketSession`：标的本地时区 + 本地时段窗口）判「此刻要不要去上游拿盘中价」。
  时段写当地挂钟，美股夏令/冬令对应的北京时间不同由 `ZoneInfo` 自动折算，不要写死北京窗口。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ, combine_cn

#: 分区顺序即响应顺序；`all` 不是分区。
GROUPS: tuple[str, ...] = ("cn", "hk", "global", "futures_fx")
GROUP_LABELS: dict[str, str] = {
    "cn": "中国指数",
    "hk": "港股指数",
    "global": "海外指数",
    "futures_fx": "期货·汇率",
}

#: A 股收盘（北京时间）：判定当天日线是否已定格。
CN_CLOSE: tuple[int, time] = (0, time(15, 0))


@dataclass(frozen=True, slots=True)
class MarketSession:
    """一个交易场所的「此刻是否在盘中」判定：本地时区 + 本地时段窗口。

    时段写当地挂钟时间（夏令时由 `tz` 自动折算），所以美股 09:30–16:00 在
    夏令/冬令对应的北京时间不同，调用方不用再维护两套表。`continuous=True`
    的品种（期货/汇率）没有固定窗口，按「周一 05:00 – 周六 05:00」北京连续算。
    """

    tz: tzinfo
    windows: tuple[tuple[time, time], ...]  # 本地时段，左闭右开
    continuous: bool = False


#: 连续品种的会话边界（北京时间）：周一 05:00 开、周六 05:00 收。
#: FX 周五 17:00 ET 收盘 ≈ 周六 05:00 北京（冬令）；CME 期货每日 06:00–07:00
#: 北京有维护窗口，这 1 小时落到「开市」框内，靠报价时间戳不新于日线来兜底。
CONTINUOUS_OPEN_BIAS = timedelta(hours=5)

_SESSION_SPECS: dict[str, MarketSession] = {
    # A 股：只用于兜底展示；判 `live` 仍走交易日历（节假日本地表才有）。
    "cn": MarketSession(CN_TZ, ((time(9, 30), time(11, 30)), (time(13, 0), time(15, 0)))),
    "hk": MarketSession(ZoneInfo("Asia/Hong_Kong"),
                        ((time(9, 30), time(12, 0)), (time(13, 0), time(16, 0)))),
    "us": MarketSession(ZoneInfo("America/New_York"), ((time(9, 30), time(16, 0)),)),
    "jp": MarketSession(ZoneInfo("Asia/Tokyo"),
                        ((time(9, 0), time(11, 30)), (time(12, 30), time(15, 0)))),
    "kr": MarketSession(ZoneInfo("Asia/Seoul"), ((time(9, 0), time(15, 30)),)),
    "tw": MarketSession(ZoneInfo("Asia/Taipei"), ((time(9, 0), time(13, 30)),)),
    "de": MarketSession(ZoneInfo("Europe/Berlin"), ((time(9, 0), time(17, 30)),)),
    "uk": MarketSession(ZoneInfo("Europe/London"), ((time(8, 0), time(16, 30)),)),
    "continuous": MarketSession(CN_TZ, (), continuous=True),
}

#: `market` 没显式指定 `session` 时的默认场所。
_DEFAULT_SESSION: dict[str, str] = {
    "cn": "cn",
    "hk": "hk",
    "global": "us",
    "futures": "continuous",
    "fx": "continuous",
}
SESSION_KEYS: tuple[str, ...] = tuple(_SESSION_SPECS)


@dataclass(frozen=True, slots=True)
class IndexDef:
    """一个指数标的的静态元数据（没有价格，价格在库/上游）。"""

    key: str  # 对外 key：sh / sh50 / 100.HSI / 104.CN00Y
    name: str  # 展示名：上证指数 / 上证50 / 恒生指数 / A50期指
    secid: str  # 东财 secid：1.000001 / 100.HSI
    market: str  # cn / hk / global / futures / fx
    groups: tuple[str, ...]  # 可出现在多个分区（恒指同时在 hk 与 global）
    chart: str  # minute（国内指数分时）/ daily（只有日线）
    series: str  # index_kline / overseas_kline
    sort: int  # 分区内展示顺序
    snapshot: bool = False  # 是否进旧 /market/index-snapshot（历史 16 项）
    aliases: tuple[str, ...] = ()  # 短名/中文叫法 → 同一标的
    close_at: tuple[int, time] | None = None  # (交易日偏移, 北京时间收盘)
    session: str = ""  # 盘中判定场所（见 MarketSession），空则按 market 取默认
    continuous: bool = False  # 期货当月连续：换月有跳空，接口要提示
    currency: str = "CNY"

    def __post_init__(self) -> None:
        # 国内指数统一按 A 股收盘判定；漏填会让 is_final 晚到次日 05:00（文档里的坑）。
        if self.close_at is None and self.market == "cn":
            object.__setattr__(self, "close_at", CN_CLOSE)
        if not self.session:
            object.__setattr__(self, "session", _DEFAULT_SESSION.get(self.market, "us"))
        if self.session not in _SESSION_SPECS:
            raise InvalidArgument(f"未知指数会场: {self.key} → {self.session}")


# 声明顺序 = 旧快照/旧标签的顺序（派生 INDEX_LABELS / OVERSEAS_LABELS 时按声明顺序过滤），
# 分区内展示顺序看 `sort`。新增标的追加在对应旧标的之后，不改旧顺序。
INDEX_DEFS: tuple[IndexDef, ...] = (
    # ---------------------------------------------------------------- 中国指数
    IndexDef("sh", "上证指数", "1.000001", "cn", ("cn",), "minute", "index_kline", 10,
             snapshot=True, aliases=("上证", "000001")),
    IndexDef("sz", "深证成指", "0.399001", "cn", ("cn",), "minute", "index_kline", 20,
             snapshot=True, aliases=("深证", "399001")),
    IndexDef("cyb", "创业板指", "0.399006", "cn", ("cn",), "minute", "index_kline", 30,
             snapshot=True, aliases=("创业板",)),
    IndexDef("kc50", "科创50", "1.000688", "cn", ("cn",), "minute", "index_kline", 40,
             snapshot=True, aliases=("科创板50", "000688")),
    IndexDef("bj50", "北证50", "0.899050", "cn", ("cn",), "minute", "index_kline", 50,
             snapshot=True, aliases=("899050",)),
    IndexDef("hs300", "沪深300", "1.000300", "cn", ("cn",), "minute", "index_kline", 60,
             snapshot=True, aliases=("沪深三百", "000300")),
    IndexDef("sh50", "上证50", "1.000016", "cn", ("cn",), "minute", "index_kline", 70,
             aliases=("000016",)),
    IndexDef("zz500", "中证500", "1.000905", "cn", ("cn",), "minute", "index_kline", 80,
             aliases=("000905",)),
    IndexDef("zz1000", "中证1000", "1.000852", "cn", ("cn",), "minute", "index_kline", 90,
             aliases=("000852",)),
    IndexDef("zza500", "中证A500", "1.000510", "cn", ("cn",), "minute", "index_kline", 100,
             aliases=("000510",)),
    IndexDef("cyb50", "创业板50", "0.399673", "cn", ("cn",), "minute", "index_kline", 110,
             aliases=("399673",)),
    IndexDef("sz100", "深证100", "0.399330", "cn", ("cn",), "minute", "index_kline", 120,
             aliases=("399330",)),
    IndexDef("zx100", "中小100", "0.399005", "cn", ("cn",), "minute", "index_kline", 130,
             aliases=("中小板100", "399005")),
    IndexDef("zza50", "中证A50", "2.930050", "cn", ("cn",), "minute", "index_kline", 140,
             aliases=("930050",)),
    # ---------------------------------------------------------------- 港股指数
    IndexDef("124.HSTECH", "恒生科技", "124.HSTECH", "hk", ("hk",), "daily",
             "overseas_kline", 210, aliases=("HSTECH", "恒生科技指数"),
             close_at=(0, time(16, 0)), currency="HKD"),
    IndexDef("100.HSCEI", "国企指数", "100.HSCEI", "hk", ("hk",), "daily",
             "overseas_kline", 220, aliases=("HSCEI", "恒生国企", "国企"),
             close_at=(0, time(16, 0)), currency="HKD"),
    # 中证编制的港股主题指数（secid 2.x），收市跟港股。
    IndexDef("2.930604", "中国互联网30", "2.930604", "hk", ("hk",), "daily",
             "overseas_kline", 230, aliases=("930604", "中国互联网"),
             close_at=(0, time(16, 0)), currency="HKD"),
    IndexDef("124.HSHCI", "恒生医疗保健", "124.HSHCI", "hk", ("hk",), "daily",
             "overseas_kline", 240, aliases=("HSHCI", "恒生医疗"),
             close_at=(0, time(16, 0)), currency="HKD"),
    IndexDef("2.931787", "港股创新药", "2.931787", "hk", ("hk",), "daily",
             "overseas_kline", 250, aliases=("931787", "创新药"),
             close_at=(0, time(16, 0)), currency="HKD"),
    # ---------------------------------------------------------------- 海外指数
    # 下面这一段的声明顺序刻意保留旧快照顺序（道指→纳指→标普→恒指→日经→韩国→
    # 德→英→美元→黄金），`snapshot_labels()` 直接按声明顺序产出，前端顺序因此不变。
    IndexDef("100.DJIA", "道琼斯", "100.DJIA", "global", ("global",), "daily",
             "overseas_kline", 300, snapshot=True, aliases=("DJIA", "DJI", "道指"),
             close_at=(1, time(5, 0)), currency="USD"),
    IndexDef("100.NDX", "纳指100", "100.NDX", "global", ("global",), "daily",
             "overseas_kline", 310, snapshot=True,
             aliases=("NDX", "IXIC", "纳指", "纳斯达克", "纳斯达克100"),
             close_at=(1, time(5, 0)), currency="USD"),
    IndexDef("100.SPX", "标普500", "100.SPX", "global", ("global",), "daily",
             "overseas_kline", 320, snapshot=True, aliases=("SPX", "标普"),
             close_at=(1, time(5, 0)), currency="USD"),
    IndexDef("100.HSI", "恒生指数", "100.HSI", "hk", ("hk", "global"), "daily",
             "overseas_kline", 200, snapshot=True,
             aliases=("HSI", "恒生"), close_at=(0, time(16, 0)), currency="HKD"),
    IndexDef("100.N225", "日经225", "100.N225", "global", ("global",), "daily",
             "overseas_kline", 330, snapshot=True, aliases=("N225", "日经"),
             session="jp", close_at=(0, time(14, 0)), currency="JPY"),
    IndexDef("100.KS11", "韩国综合", "100.KS11", "global", ("global",), "daily",
             "overseas_kline", 340, snapshot=True,
             aliases=("KS11", "韩国KOSPI", "KOSPI"), session="kr",
             close_at=(0, time(14, 30)), currency="KRW"),
    IndexDef("100.GDAXI", "德国DAX", "100.GDAXI", "global", ("global",), "daily",
             "overseas_kline", 350, snapshot=True, aliases=("GDAXI", "DAX"),
             session="de", close_at=(1, time(0, 30)), currency="EUR"),
    IndexDef("100.FTSE", "英国富时100", "100.FTSE", "global", ("global",), "daily",
             "overseas_kline", 360, snapshot=True,
             aliases=("FTSE", "富时", "富时100"), session="uk",
             close_at=(1, time(0, 30)), currency="GBP"),
    IndexDef("100.UDI", "美元指数", "100.UDI", "fx", ("futures_fx",), "daily",
             "overseas_kline", 400, snapshot=True, aliases=("UDI", "DXY"),
             close_at=(1, time(5, 0)), currency="USD"),
    IndexDef("101.GC00Y", "COMEX黄金", "101.GC00Y", "futures", ("futures_fx",),
             "daily", "overseas_kline", 410, snapshot=True,
             aliases=("GC00Y", "黄金", "COMEX"), close_at=(1, time(5, 0)),
             continuous=True, currency="USD"),
    IndexDef("100.TWII", "台湾加权", "100.TWII", "global", ("global",), "daily",
             "overseas_kline", 370, aliases=("TWII", "台湾"), session="tw",
             close_at=(0, time(13, 30)), currency="TWD"),
    # ------------------------------------------------------------- 期货 / 汇率
    IndexDef("133.USDCNH", "离岸人民币", "133.USDCNH", "fx", ("futures_fx",),
             "daily", "overseas_kline", 420, aliases=("USDCNH", "离岸汇率"),
             close_at=(1, time(5, 0)), currency="CNH"),
    IndexDef("104.CN00Y", "A50期指", "104.CN00Y", "futures", ("futures_fx",),
             "daily", "overseas_kline", 430,
             aliases=("CN00Y", "富时A50期指", "A50期货"), close_at=(1, time(5, 15)),
             continuous=True, currency="USD"),
    IndexDef("100.XIN9", "富时A50", "100.XIN9", "global", ("futures_fx",), "daily",
             "overseas_kline", 440, aliases=("XIN9", "富时中国A50"), session="continuous",
             close_at=(0, time(16, 30)), currency="CNY"),
    IndexDef("103.NQ00Y", "纳指期货", "103.NQ00Y", "futures", ("futures_fx",),
             "daily", "overseas_kline", 450,
             aliases=("NQ00Y", "纳斯达克期货"), close_at=(1, time(5, 0)),
             continuous=True, currency="USD"),
    IndexDef("112.B00Y", "布伦特原油", "112.B00Y", "futures", ("futures_fx",),
             "daily", "overseas_kline", 460,
             aliases=("B00Y", "布伦特", "原油"), close_at=(1, time(3, 30)),
             continuous=True, currency="USD"),
)

_BY_TOKEN: dict[str, IndexDef] = {}
for _defn in INDEX_DEFS:
    # 中文名也进索引：`/index/{key}` 的 key 可能是「中证A50」这类用户输入。
    for _token in (_defn.key, _defn.secid, _defn.name, *_defn.aliases):
        _BY_TOKEN.setdefault(_token.strip().lower(), _defn)


def all_indexes() -> tuple[IndexDef, ...]:
    """全量标的（声明顺序）。"""
    return INDEX_DEFS


def index_defs() -> tuple[IndexDef, ...]:
    """国内指数（走 `index_kline`，有分时）。"""
    return tuple(d for d in INDEX_DEFS if d.series == "index_kline")


def overseas_defs() -> tuple[IndexDef, ...]:
    """外盘/港股/期货/汇率（走 `overseas_kline`，只有日线）。"""
    return tuple(d for d in INDEX_DEFS if d.series == "overseas_kline")


def group_defs(group: str) -> tuple[IndexDef, ...]:
    """某分区的标的，按展示顺序（sort）排。"""
    return tuple(sorted((d for d in INDEX_DEFS if group in d.groups), key=lambda d: d.sort))


def find_index(token: str) -> IndexDef | None:
    """key / secid / 别名 → 标的；大小写不敏感。未知返回 None（调用方决定报错文案）。"""
    return _BY_TOKEN.get((token or "").strip().lower())


def get_index(token: str) -> IndexDef:
    defn = find_index(token)
    if defn is None:
        raise InvalidArgument(
            f"未知指数: {token}（国内 {len(index_defs())} 个 + 外盘 {len(overseas_defs())} 个；"
            "完整清单见 GET /api/v1/market/indexes）"
        )
    return defn


def snapshot_labels(series: str) -> dict[str, str]:
    """旧快照的 key→名（按声明顺序）；`series` 为 `index_kline` / `overseas_kline`。"""
    return {d.key: d.name for d in INDEX_DEFS if d.series == series and d.snapshot}


def default_index_keys() -> tuple[str, ...]:
    """每日指数同步的默认清单（全部国内指数，不只是快照的 6 个）。"""
    return tuple(d.key for d in index_defs())


def close_moment(defn: IndexDef, trade_date: date) -> datetime | None:
    """某交易日的收盘时刻（北京时间）；`close_at=None` 表示没有收盘判定。"""
    if defn.close_at is None:
        return None
    offset, close_at = defn.close_at
    return combine_cn(trade_date + timedelta(days=offset), close_at)


def is_final(defn: IndexDef, trade_date: date, now: datetime) -> bool:
    """该交易日的日线是否已定格。没有收盘判定的标的一律 False（不冒充 final）。"""
    moment = close_moment(defn, trade_date)
    return moment is not None and now >= moment


def last_close_moment(defn: IndexDef, now: datetime) -> datetime | None:
    """该标的最接近此刻的「已过收盘时刻」（北京时间）。

    `close_moment` 是「某交易日的收盘」，这里反过来找：从今天往前退到第一个
    `<= now` 的收盘时刻。周末/节假日不扣（多采一次无害，少采一次才是数据错）。
    """
    if defn.close_at is None:
        return None
    offset, close_at = defn.close_at
    moment = combine_cn(now.date() + timedelta(days=offset), close_at)
    while moment > now:
        moment -= timedelta(days=1)
    return moment


def due_overseas_secids(
    secids: Sequence[tuple[str, str]],
    ingested: Mapping[str, datetime],
    now: datetime,
) -> tuple[tuple[str, str], ...]:
    """外盘里「这一根收盘后还没采过」的标的。

    外盘不能统一按北京时间 16:20 一把采：恒指 16:00 收、日经 14:00、韩指 14:30、
    台指 13:30，而欧美要到北京次日 00:30 / 05:00 才收——时间点凑在一个，要么亚盘
    晚采半天，要么欧美永远停在上一交易日。改为各市场本地收盘后各跑一次，每次只采
    「收盘时刻已过、且库里最近一次入库早于该收盘时刻」的标的。

    连续交易的期货/汇率同样按 `close_at`（日盘+夜盘后的定格时刻）判定，不做盘中
    反复拉取——盘中报价走快照链路，日线只需要每天一根最终值。
    """
    defs = {item.secid: item for item in overseas_defs()}
    due: list[tuple[str, str]] = []
    for secid, name in secids:
        item = defs.get(secid)
        last = ingested.get(secid)
        close = last_close_moment(item, now) if item is not None else None
        if close is None:
            # 没有收盘判定的标的：8 小时内没采过就算到期，避免每次节律都打上游
            if last is None or (now - last) >= timedelta(hours=8):
                due.append((secid, name))
            continue
        if last is None or last < close:
            due.append((secid, name))
    return tuple(due)


def session_spec(defn: IndexDef) -> MarketSession:
    """该标的所属交易场所的时段规格（`IndexDef.session` 的展开）。"""
    return _SESSION_SPECS[defn.session]


def is_session_open(defn: IndexDef, moment: datetime) -> bool:
    """该标的此刻是否在自己市场的交易时段内（只看星期与挂钟，不看节假日）。

    - 普通股票市场：当地工作日 + 本地时段窗口（左闭右开），夏令时由时区折算；
    - 期货/汇率（`continuous`）：北京周一 05:00 – 周六 05:00 连续。

    节假日不在这里维护：上游当天没有新报价，由调用方「报价时间戳不新于日线
    就不叠加」兜底，这样不用为 9 个市场各养一张休市表。
    """
    spec = session_spec(defn)
    local = moment.astimezone(spec.tz)
    if spec.continuous:
        return (local - CONTINUOUS_OPEN_BIAS).weekday() < 5
    if local.weekday() >= 5:
        return False
    clock = local.time()
    return any(start <= clock < end for start, end in spec.windows)


def session_trade_date(defn: IndexDef, moment: datetime) -> date:
    """`moment` 归属的交易日（取标的所在时区的日期）。

    美股 16:00 收盘落在北京次日凌晨，直接用北京日期会把周一 04:00 的报价
    算成周二；这里按纽约时区取，得到的才是「这根报价属于哪个美股交易日」。
    连续品种没有统一结算日口径，取北京日期（与 `as_of` 同一时区，不推未来日期）。
    """
    return moment.astimezone(session_spec(defn).tz).date()


def expected_trade_date(defn: IndexDef, now: datetime) -> date:
    """按该市场收盘时刻推算「此刻理应已收盘的最新交易日」（只跳周末）。

    各市场的节假日不在本地日历里，外盘调用方对 `stale` 留 1 个工作日容差；
    国内指数请用交易日历（`TradingCalendar`）判定，别用这个函数。
    """
    if defn.close_at is None:
        return now.date()
    offset, close_at = defn.close_at
    candidate = now.date() - timedelta(days=offset)
    if now < combine_cn(candidate + timedelta(days=offset), close_at):
        candidate -= timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate
