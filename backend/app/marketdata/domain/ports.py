"""marketdata 领域端口（Port）：domain 定义、infrastructure 实现。

业务层只依赖这些 Protocol，不知道数据来自东财、腾讯还是 akshare。
任何一个 Port 失败都必须抛 `DataUnavailable`（上层转 gap），不得返回伪造的 0。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.marketdata.domain.models import (
    AuctionFrame,
    AuctionTick,
    DailyBar,
    DailySnapshot,
    Depth,
    DragonTiger,
    DtStock,
    Kline,
    LhbAliasProfileRow,
    LhbDetail,
    LhbSeatEvent,
    LhbSeatStatsRow,
    LiveScreenQuoteBatch,
    MinuteBar,
    News,
    NewsItem,
    Quote,
    RankingItem,
    RankingPage,
    SectorFlow,
    SectorFlowPoint,
    SectorMember,
    SecurityMaster,
    SecurityStatusSnapshot,
    SecurityStatusSyncResult,
    SecuritySyncResult,
    SprintStock,
    StockExtras,
    StockStatusHistoryResult,
    StockStatusObservation,
    ZbStock,
    ZtReason,
    ZtStock,
)
from app.marketdata.domain.quote_partitions import QuotePartition
from app.marketdata.domain.relative_strength import WindowClosesSnapshot
from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.trading_rules import ListingPosition


@runtime_checkable
class QuotePort(Protocol):
    """实时行情。"""

    async def get_quote(self, code: str) -> Quote: ...

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]: ...


@runtime_checkable
class ZtReasonPort(Protocol):
    """涨停原因（同花顺涨停揭秘）。"""

    async def get_zt_reasons(self, trade_date: date) -> list[ZtReason]: ...


@runtime_checkable
class StockProfilePort(Protocol):
    """个股详情附加字段（换手/量比/估值/市值/主力净流入/行业）。"""

    async def get_stock_extras(self, code: str) -> StockExtras: ...


@runtime_checkable
class StockSectorPort(Protocol):
    """个股所属板块（item 349）：概念/行业归属读本地库，名字只能取 `sector_meta`。

    `sector_member.board_name` 全表为空（采集只落 board_code），按它拼名字会得到空串。
    """

    async def stock_boards(self, code: str, *, kind: str | None = None) -> list[dict]:
        """`[{board_code, board_name, kind, amount}]`。

        `amount` 是该板块最新一根 `sector_daily` 的成交额（概念热度排序用），没有则为 None。
        `kind=None` 取全部口径（concept/industry/sw1/sw2）；无归属返回空列表。
        """
        ...


@runtime_checkable
class RankingPort(Protocol):
    """全市场（沪深京 A 股）行情排行。`sort` 为白名单字段，`direction` 为 asc/desc。"""

    async def get_ranking_page(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        page: int = 1,
        page_size: int = 100,
    ) -> RankingPage: ...

    async def get_ranking(
        self, *, sort: str = "change_pct", direction: str = "desc", count: int = 100
    ) -> list[RankingItem]: ...


@runtime_checkable
class SecurityMasterPort(Protocol):
    """全市场 A 股证券主数据（一次批量，~5900 只）。

    只负责「上游有什么就给什么」：停牌/待上市的票没有最新价，`float_shares` 为 None；
    上游没有上市日，`listed_date` 为 None。是补是留空由用例和仓储按 `docs/data-model.md` 的
    口径决定，端口本身不猜。
    """

    async def get_security_master(self) -> list[SecurityMaster]: ...


@runtime_checkable
class SecurityStatusPort(Protocol):
    """开盘前的风险警示板 ST 快照（只取 `fs` 风险警示板，~100–200 只）。

    与 `SecurityMasterPort` 分开：盘前只需要 `(code, name, is_st)`，不需要全市场 59 页；
    但必须把「列表是否完整」一起返回——调用方据此决定能不能把未出现的票置 false。
    """

    async def get_security_status(self) -> SecurityStatusSnapshot: ...


@runtime_checkable
class DepthPort(Protocol):
    """五档盘口（东财不提供，走腾讯/新浪）。"""
    async def get_depth(self, code: str) -> Depth: ...


@runtime_checkable
class DepthBatchPort(Protocol):
    """批量五档（盘中快照采集用）：一次拿多只，减少上游请求数。"""

    async def get_depths(self, codes: list[str]) -> dict[str, Depth]: ...


@runtime_checkable
class KlinePort(Protocol):
    """个股 / 指数 K 线。"""

    async def get_kline_daily(
        self, code: str, count: int = 120, adjust: str = "qfq", *, period: str = "1d"
    ) -> list[Kline]: ...

    async def get_index_kline(
        self, index: str, count: int = 120, adjust: str = "none", *, period: str = "1d"
    ) -> list[Kline]: ...

    async def get_index_kline_all(
        self, index: str, *, adjust: str = "none"
    ) -> list[Kline]: ...


@runtime_checkable
class KlineHistoryPort(Protocol):
    """库内全历史，独立于上游接口的单次条数限制。"""

    async def get_kline_daily_all(self, code: str, *, adjust: str = "qfq") -> list[Kline]: ...

    async def get_index_kline_all(self, index: str, *, adjust: str = "none") -> list[Kline]: ...


@runtime_checkable
class DailyKlinePort(Protocol):
    """个股日线区间拉取（回补/增量采集用，主列口径 = 不复权原价）。"""

    async def get_daily_kline(
        self, code: str, beg: date, end: date
    ) -> Sequence[DailyBar]: ...


class DailySnapshotPort(Protocol):
    """全市场当日日线快照（收盘后批量接口，替代逐只拉取补当日截面）。

    只在交易日收盘后调用；返回的 `DailyBar` 是当日最终价，停牌/无成交的票不返回。
    """

    async def get_daily_snapshot(self, trade_date: date) -> DailySnapshot: ...


@runtime_checkable
class MinutePort(Protocol):
    """个股分钟 K 线。分时图用 klt=1，落库用 klt=5。"""

    async def get_minute_bars(
        self, code: str, *, klt: int = 5, count: int = 240
    ) -> list[MinuteBar]: ...


@runtime_checkable
class IndexMinutePort(Protocol):
    """指数分钟 K 线（`klt=1` 当日分时 / `klt=5` 多日回看）。

    单独成 port 而非扩 `MinutePort`：指数 secid 与个股不同（`sh` ≠ 平安银行），
    且主源不一定都提供；能力缺失时用例返回 gap，不冒充空数据。
    """

    async def get_index_minute_bars(
        self, index: str, *, klt: int = 1, count: int = 240
    ) -> list[MinuteBar]: ...


@runtime_checkable
class MarketSnapshotPort(Protocol):
    """快照类数据（涨停池 / 龙虎榜 / 板块资金流）。"""

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]: ...

    async def get_zb_pool(self, trade_date: date) -> list[ZbStock]: ...

    async def get_dt_pool(self, trade_date: date) -> list[DtStock]: ...

    async def get_sprint_pool(self, trade_date: date | None = None) -> list[SprintStock]: ...

    async def get_dragon_tiger(self, trade_date: date) -> list[DragonTiger]: ...

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]: ...

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]: ...

    async def get_sector_members(self, sector_code: str) -> list[SectorMember]: ...

    async def get_sector_flow_history(
        self, sector_code: str, days: int = 90
    ) -> list[SectorFlowPoint]: ...


@runtime_checkable
class SyncRepository(Protocol):
    """落库端口：幂等 upsert + 榜单替换。事务由调用方（基础设施容器）控制。"""

    async def upsert_pools(
        self, kind, trade_date, stocks, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def upsert_sprint_pool(
        self, trade_date, stocks, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def upsert_sector_daily(
        self, trade_date, kind, sectors, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def refresh_sector_daily_metrics(
        self, trade_date: date, *, kinds: Sequence[str] | None = None
    ) -> dict[str, int]: ...

    async def upsert_index_kline(
        self, index, bars, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def upsert_index_meta(self, rows, *, ingested_at) -> int: ...

    async def upsert_sector_flow(
        self, board_code, points, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def replace_sector_members(
        self, board_code, board_name, codes, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def rebuild_sector_daily_local(self, start: date, end: date, *, ingested_at: datetime, apply: bool = True) -> dict: ...

    async def list_sector_codes(self, kind: str | None = None) -> list[str]: ...

    async def list_sector_flow_latest(self) -> dict[str, date]: ...

    async def upsert_market_intraday(self, row, *, ingested_at) -> int: ...

    async def delete_market_intraday_before(self, cutoff: date) -> int: ...

    async def persist_sector_flow_ticks(
        self, *, trade_date, captured_at, ticks, ingested_at
    ) -> int: ...

    async def delete_sector_flow_ticks_before(self, cutoff: date) -> int: ...

    async def delete_auction_frames_before(self, cutoff: date) -> int: ...

    async def list_quote_partitions(self) -> list[QuotePartition]:
        """当前 schema 下 `quote_tick` / `quote_book` 的全部分区子表。"""
        ...

    async def drop_quote_partition(self, table: str, name: str) -> None:
        """`DROP TABLE` 一个已校验的日分区（调用方负责保留期/交易日判断）。"""
        ...

    async def delete_sector_member_snapshots_before(
        self, cutoff: date, *, batch_dates: int = 1
    ) -> tuple[int, int]:
        """整日删一批 `snapshot_date < cutoff` 的板块成分快照。

        每批最多 `batch_dates` 个 `snapshot_date`（按日期升序）；同批内先删
        `sector_member_snapshot` 明细、再删 `sector_member_snapshot_batch` 元数据。
        返回 `(明细行数, 批次元数据行数)`；无过期行返回 `(0, 0)`。
        """

    async def sector_daily_latest(self, *, kind: str) -> date | None: ...

    async def latest_sector_flow_capture(self, *, trade_date: date) -> datetime | None: ...

    async def sector_live_board_amounts(self, *, captured_at) -> dict: ...

    async def sector_share_history(
        self, *, kind: str, before: date, days: int = 5
    ) -> dict[str, list[Decimal]]: ...

    async def upsert_margin_trade(
        self, row, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def upsert_valuations(
        self, trade_date, rows, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def kline_codes_on(self, trade_date: date) -> list[str]: ...

    async def active_security_codes(self) -> list[str]: ...

    async def replace_pool_flow(
        self, trade_date, rows, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def overseas_ingested_at(self) -> dict: ...

    async def upsert_overseas_kline(
        self, secid, bars, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def replace_lhb(
        self, trade_date, details, *, ingested_at, source: str | None = None
    ) -> tuple[int, int]:
        """只 `trade_date` 整日先删后插；明细里其余交易日按 (trade_date, trade_id) 精确替换，不整日删。

        顺带日的记录段是纯 upsert、席位段只删本批没有的 `(side, rank)`：同内容重放不推进
        `ingested_at`（`lhb_primary_published_at` 的发布时刻），内容变化才更新并前进。
        来源标记 `source` 不参与内容判等：仅换源但内容相同不推进、既有行保持首次写入值，
        内容真的变化时 source 随整行刷新。本批没有目标日明细时跳过整日删并记
        `no_target_rows` warning；`SyncLhb` 对派生层 `replace_lhb_derived` 用同一守卫
        （跳过重写、保留既有派生行）。
        """
        ...

    async def replace_lhb_derived(
        self, trade_date, *, stock_stats, market_stat, orgs, ingested_at: datetime
    ) -> tuple[int, int]:
        """只重写 `trade_date` 的派生统计（个股 / 市场 / 营业部），返回 (个股统计行数, 营业部行数)。

        与 `replace_lhb` 同一目标日口径：调用方只对本批完整覆盖的目标日调用，顺带日
        不写不删。`stock_stats` 按归一 code、`orgs` 按归一 `(code, 席位名)` 去重后分块写
        （`_dedupe_by` 保留第一条），`market_stat` 为空时不写市场行。
        """
        ...

    async def lhb_landed(self, trade_date: date) -> bool: ...  # 该交易日是否已完整落库（有行且无未收口 partial 缺口；窗口轮询据此停手）

    async def has_trade_data(self, data_point: str, trade_date: date) -> bool: ...  # 该数据点当天是否已有有效落库行（缺口收口用）

    async def upsert_zt_reasons(
        self, rows, *, ingested_at, source: str | None = None
    ) -> int: ...

    async def rebuild_stock_themes_from_reasons(self, trade_date, *, ingested_at) -> int: ...

    async def rebuild_theme_daily(self, trade_date, *, ingested_at) -> int: ...

    async def sync_security_master(
        self, rows: Sequence[SecurityMaster], *, as_of_date: date, ingested_at: datetime
    ) -> SecuritySyncResult: ...  # 新代码拿到上市日才插；已有行刷新维度 + 只补 NULL 上市日 + 刷股本

    async def sync_security_status(
        self,
        rows: Sequence[SecurityMaster],
        *,
        complete: bool,
        as_of_date: date,
        ingested_at: datetime,
    ) -> SecurityStatusSyncResult: ...  # 盘前 ST 快照：命中置 true；仅完整列表才清 false

    async def apply_stock_status_history(
        self,
        observations: Sequence[StockStatusObservation],
        *,
        trade_date: date,
        previous_trade_date: date,
        source: str,
        observed_at: datetime,
        ingested_at: datetime,
    ) -> StockStatusHistoryResult: ...  # 先关旧开放区间再开新区间；同一观测日原地纠正

    # -- 龙虎榜席位画像（每日刷新 / 回填） ---------------------------------
    async def latest_lhb_trade_date(self) -> date | None: ...

    async def lhb_seat_events(
        self, *, as_of: date, window_days: int = 90
    ) -> list[LhbSeatEvent]: ...

    async def kline_closes(
        self, *, codes: Sequence[str], start: date, end: date
    ) -> dict[str, list[tuple[date, Decimal | None, Decimal | None]]]: ...

    async def upsert_seat_stats(
        self, rows: Sequence[LhbSeatStatsRow], *, ingested_at: datetime
    ) -> int: ...

    async def lhb_alias_members(self, *, as_of: date) -> list[dict]: ...

    async def lhb_alias_profile_seeds(self) -> dict[str, dict]: ...

    async def upsert_alias_profiles(
        self, rows: Sequence[LhbAliasProfileRow], *, ingested_at: datetime
    ) -> int: ...

    async def commit(self) -> None: ...


@runtime_checkable
class PoolHistoryPort(Protocol):
    """历史涨停/炸板池数据源（只读回补用；缺数据抛 `DataUnavailable`）。"""

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]: ...

    async def get_zb_pool(self, trade_date: date) -> list[ZbStock]: ...


@runtime_checkable
class PoolBackfillRepository(Protocol):
    """历史池补数读写端口：只补空档、提供日线自证与单事务提交边界。"""

    async def pool_counts_by_date(
        self, kinds: Sequence[str], dates: Sequence[date]
    ) -> dict[date, dict[str, int]]: ...

    async def kline_board_bars(
        self, codes: Sequence[str], start: date, end: date
    ) -> dict[str, list[tuple[date, Decimal, Decimal | None]]]: ...

    async def market_dates_between(self, start: date, end: date) -> list[date]: ...

    async def listed_dates(self, codes: Sequence[str]) -> dict[str, date | None]: ...

    async def earliest_kline_dates(self, codes: Sequence[str]) -> dict[str, date]: ...

    async def delete_pools(self, kind: str, trade_date: date) -> int: ...

    async def upsert_pools(
        self,
        kind: str,
        trade_date: date,
        stocks: Sequence[ZtStock | ZbStock],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int: ...

    async def commit(self) -> None: ...


@runtime_checkable
class NewsPort(Protocol):
    """资讯。since 为「只要这个时点之后的」。"""

    async def get_news(self, topic: str | None, since: datetime) -> list[News]: ...


@runtime_checkable
class NewsSourcePort(Protocol):
    """资讯源：抓最新一页（源站不翻页，只能取最近 N 条）。"""

    async def fetch_latest(self, *, limit: int = 50) -> list[NewsItem]: ...


@runtime_checkable
class NewsRepositoryPort(Protocol):
    """资讯落库：按 `id` 幂等去重，返回**真正新写入的 id**（已存在的不返回）。

    返回 id 而不是行数，是因为落库之后要按条发 `market.news_flash` 事件（item 271）：
    「哪几条是新的」只有仓储答得准（`ON CONFLICT DO NOTHING ... RETURNING id`），
    用例自己先查一遍再插入会跟同事实时写撞车。
    """

    async def upsert_news(
        self, items: Sequence[NewsItem], *, ingested_at: datetime
    ) -> list[str]: ...


@runtime_checkable
class AuctionSourcePort(Protocol):
    """集合竞价源：抓全市场竞价撮合结果（09:25 定开盘价后的最新价/量/额）。"""

    async def fetch_auction(self) -> list[AuctionTick]: ...


@runtime_checkable
class AuctionProcessSourcePort(Protocol):
    """竞价过程源：抓 09:15–09:25 的**一帧**虚拟匹配状态（一票一条）。

    与 `AuctionSourcePort` 的区别是「帧 vs 日」：本端口每次调用返回的是**此刻**全市场
    的虚拟匹配价/量 + 盘口，调用方（S3 采集调度）按 20 秒节律轮询、逐帧落
    `auction_frame`；`AuctionSourcePort` 只在 09:25 定盘后抓一次，落 `auction_daily`。

    帧里的 `captured_at` 是**本地抓取时刻**（截断到秒）、`source_ts` 是源端时间戳，
    两者都要留：源不更新时 `captured_at` 照走而 `source_ts` 停住，事后能判出「源死了」
    而不是「市场没动」。缺数据一律 `None`，不填 0（见 `AuctionFrame`）。
    """

    async def fetch_auction_process(
        self, codes: Sequence[str] | None = None
    ) -> list[AuctionFrame]:
        """抓一帧竞价过程；`codes=None` 表示全市场（按 secid/代码订阅范围取）。"""
        ...


@runtime_checkable
class AuctionRepositoryPort(Protocol):
    """竞价落库：按 `(code, trade_date)` 幂等，返回真正插入或更新的行数。"""

    async def upsert_auction(
        self,
        rows: Sequence[AuctionTick],
        *,
        trade_date: date,
        captured_at: datetime,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int: ...

    async def has_auction(self, *, trade_date: date) -> bool:
        """当天是否已有竞价数据（窗口关后区分「已经采过」与「真缺一天」）。"""
        ...


@runtime_checkable
class AuctionFrameRepositoryPort(Protocol):
    """竞价过程帧落库/查询：按 `(code, trade_date, captured_at)` 幂等。

    `auction_frame` 只读：matcher / 风控不读它（竞价撮合规则是最大成交量，不是五档逐档
    吃单），本 Port 只服务复盘与 agent 查询。
    """

    async def upsert_frames(
        self,
        rows: Sequence[AuctionFrame],
        *,
        ingested_at: datetime,
    ) -> int:
        """按 PK 幂等写帧，返回真正插入或更新的行数。

        `trade_date` / `captured_at` 已在每个 `AuctionFrame` 上，不另传；重复写同一
        `(code, trade_date, captured_at)` 只更新非 PK 列，不新增行。
        """

    async def search_frames(
        self,
        *,
        trade_date: date,
        code: str | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """按 `code + trade_date` 或 `trade_date + captured_at` 时间范围取帧序列。

        返回按 `captured_at` 升序的字典行（字段与表列一一对应）。`code` 为空时取
        当日全市场；时间范围两端都含（`captured_at >= start_at` 且 `<= end_at`）。
        """


@runtime_checkable
class TradingCalendarPort(Protocol):
    """交易日历来源：以指数日线出现过的日期为准。"""

    async def get_calendar(self) -> TradingCalendar: ...

    async def refresh(self) -> TradingCalendar: ...


@runtime_checkable
class ListingIndexPort(Protocol):
    """上市日 → 「上市第 N 个交易日」，供「上市初期无涨跌幅」判定使用。

    实现必须遵守一条铁律：**拿不到上市日就返回空 `ListingPosition`（全部 None）**，
    让调用方退回板块比例；绝不能猜成上市首日。
    """

    async def position(self, code: str, trade_date: date) -> ListingPosition: ...

    async def positions(
        self, codes: Sequence[str], trade_date: date
    ) -> dict[str, ListingPosition]: ...


@runtime_checkable
class ListingDatePort(Protocol):
    """上游上市日来源（本地 securities / kline 都缺失时的最后兜底）。"""

    async def get_listing_date(self, code: str) -> date | None: ...


@runtime_checkable
class RelativeStrengthPort(Protocol):
    """个股相对强度读路径（item 176）：全市场收盘截面 + 板块归属 + 指数收盘。

    一次 `market_window_closes` 取全市场（约 5573 只）× 任意窗口的「当前收盘 + 各锚点
    收盘」，调用方在内存里算收益/RS/分位——**不允许按股票逐只查（N+1）**。
    """

    async def market_window_closes(self, windows: Sequence[int]) -> WindowClosesSnapshot:
        """最新交易日有日线的全市场截面；库空抛 `DataUnavailable`。"""
        ...

    async def stock_window_closes(
        self, code: str, windows: Sequence[int]
    ) -> WindowClosesSnapshot | None:
        """单只股票「≤ 最新交易日的最后一根日线」及各自锚点收盘；无任何日线 → None。

        停牌股走这条：锚点按**它自己的最后交易日**往前数，不是全市场最新日。
        """
        ...

    async def index_window_closes(
        self, code: str, windows: Sequence[int]
    ) -> WindowClosesSnapshot | None:
        """指数收盘（`index_kline`）；指数代码不存在 → None。"""
        ...

    async def industry_memberships(self) -> list[dict[str, str]]:
        """全部行业（kind='industry'）归属：`[{code, board_code, board_name}]`，用于算所属板块。"""
        ...

    async def sector_meta_row(self, board_code: str) -> dict[str, str] | None:
        """单个板块元数据（board_code/board_name/kind）；不存在 → None。"""
        ...

    async def sector_member_codes(self, board_code: str) -> list[str]:
        """板块成分股代码（含概念板块）；板块不存在 → 空列表。"""
        ...


@runtime_checkable
class LiveScreenQuotePort(Protocol):
    """盘中全市场选股扫描的批量快照（东财 `ulist.np/get`，S1）。

    `volume` 必须是**股**（上游 `f5` 手 ×100）；`volume_ratio` 是量比 multiple，
    缺值留 `None`（不放行 C2）。单批失败重试后仍失败只计数，由调用方记 gap；
    一批都没拿到才抛 `DataUnavailable`。
    """

    async def get_live_screen_quotes(
        self, codes: Sequence[str]
    ) -> LiveScreenQuoteBatch: ...
