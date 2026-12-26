"""适配器模板：从零接入一个数据源，复制本文件开始改。

六步接入（详细说明见 `docs/data-source-adapter.md`）：

1. **复制**本文件到 `app/marketdata/infrastructure/my_source.py`（或你自己的包里），
   把类名改成 `MySourceAdapter`。
2. **填方法**：只实现你支持的 Port 方法，其余保持 `raise NotImplementedError`。
   方法体里的 docstring 写明了返回值、单位和口径；照着东财/腾讯适配器对照实现。
3. **声明请求头**（可选）：如果接口需要特定 UA/Referer，在类上写
   `DEFAULT_HEADERS = {...}`，容器建 httpx client 时会用它。
4. **注册**：内置源写进 `app/marketdata/domain/source_catalog.py` 的 `BUILTIN_SOURCES`；第三方源不用改代码，
   在 `.env` 里配
   `MARKETDATA_SOURCE_PLUGINS="my_source=my_pkg.my_source:MySourceAdapter"`，
   再把 `MARKETDATA_SOURCE=my_source`。
5. **跑测试**：`pytest tests/test_datasource_registry.py tests/test_adapter_conformance.py -q`；
   模板默认全抛 `NotImplementedError`，所以 conformance 测试会跳过未实现的方法。
6. **起服务验证**：`python run.py`，请求 `/api/v1/market/quote/600000`、
   `/api/v1/market/kline/600000`、`/api/v1/market/zt-pool`，看 `fact/gap/evidence/as_of`
   四段是否合理，拿不到的数据必须落 `gap` 而不是 0。

约定（写方法前先读一遍）：

- **单位**：`*_pct` 一律是 ratio（0.0123 表示 +1.23%），不是 percent；金额单位是元；
  成交量单位是股/手（见方法 docstring 与 `docs/glossary.md`）。
- **时间**：入参/出参统一北京时间（`Asia/Shanghai`）；K 线 `time` 是收盘时刻。
- **代码**：统一 6 位纯数字（`600000`），不带 `sh`/`sz` 前缀。
- **失败**：抛 `app.marketdata.domain.models.DataUnavailable`，由上层转 `gap`；
  **空结果返回 `[]`，绝不返回 `None`**，也绝不把拿不到的数据填 0。
- **时点**：采集类接口必须如实回填 `as_of`（数据自身的截止时间），不要用 `now()` 冒充。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, ClassVar

from app.marketdata.domain.models import (
    AuctionFetch,
    AuctionTick,
    Depth,
    DragonTiger,
    DtStock,
    Kline,
    LhbBatch,
    LhbDetail,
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
from app.marketdata.domain.ports import (
    AuctionRepositoryPort,
    AuctionSourcePort,
    DepthBatchPort,
    DepthPort,
    KlinePort,
    MarketSnapshotPort,
    NewsPort,
    NewsRepositoryPort,
    NewsSourcePort,
    QuotePort,
    RankingPort,
    SecurityMasterPort,
    SecurityStatusPort,
    StockProfilePort,
    SyncRepository,
    TradingCalendarPort,
    ZtReasonPort,
)
from app.marketdata.domain.quote_partitions import QuotePartition
from app.shared.infra.calendar import TradingCalendar

#: 全部 Port，conformance 测试按这张表逐个核对方法是否实现。
PROTOCOLS = (
    QuotePort,
    ZtReasonPort,
    StockProfilePort,
    RankingPort,
    SecurityMasterPort,
    SecurityStatusPort,
    DepthPort,
    DepthBatchPort,
    KlinePort,
    MarketSnapshotPort,
    SyncRepository,
    NewsPort,
    NewsSourcePort,
    NewsRepositoryPort,
    AuctionSourcePort,
    AuctionRepositoryPort,
    TradingCalendarPort,
)


def _todo(method: str) -> NotImplementedError:
    return NotImplementedError(
        f"TemplateAdapter.{method} 未实现：删掉这一行，按 docstring 写实现；"
        "不实现时上层会按 gap 处理（见方法说明）"
    )


class TemplateAdapter:
    """一个新数据源的骨架：只实现你有的能力，其余保持未实现。"""

    #: 接口需要的请求头。容器建 client 时读取；不需要就留空。
    DEFAULT_HEADERS: ClassVar[dict[str, str]] = {}

    # ---- QuotePort：实时行情 -------------------------------------------------

    async def get_quote(self, code: str) -> Quote:
        """单只实时行情。

        返回：`Quote`（代码/名称/现价/涨跌额/`change_pct`/量/额/五档之外的快照字段）。
        口径：`change_pct` 是 **ratio**（0.0123 = +1.23%），不是 percent；价格单位元。
        不实现：`/api/v1/market/quote/{code}` 返回 gap。
        """
        raise _todo("get_quote")

    async def get_quotes(self, codes: list[str]) -> dict[str, Quote]:
        """批量实时行情，key 是 6 位代码。

        返回：`dict[str, Quote]`，缺价的代码可以不出现，但不要塞 `None`。
        口径：同上；一次批量请求失败时抛 `DataUnavailable`，不要逐只编 0。
        不实现：自选/排行榜/组合快照转 gap。
        """
        raise _todo("get_quotes")

    # ---- ZtReasonPort：涨停原因 ----------------------------------------------

    async def get_zt_reasons(self, trade_date: date) -> list[ZtReason]:
        """某交易日的涨停原因（涨停揭秘/题材归因）。

        返回：`list[ZtReason]`，`source` 填你的源名；无数据返回 `[]`。
        口径：`trade_date` 是交易日（北京时间），不是自然日。
        不实现：涨停池仍可用，但 `reason` 字段为空（上层不报错）。
        """
        raise _todo("get_zt_reasons")

    # ---- StockProfilePort：个股扩展信息 --------------------------------------

    async def get_stock_extras(self, code: str) -> StockExtras:
        """个股扩展信息（行业/概念/上市日期等）。

        返回：`StockExtras`；拿不到的字段留 `None`，不要用空串糊过去。
        口径：行业/概念用我们 glossary 的板块名，不要自造同义词。
        不实现：个股详情页缺扩展字段。
        """
        raise _todo("get_stock_extras")

    # ---- RankingPort：排行榜 -------------------------------------------------

    async def get_ranking_page(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        page: int = 1,
        page_size: int = 100,
    ) -> RankingPage:
        """分页排行榜。

        返回：`RankingPage`（items + total/page/page_size）。
        口径：`change_pct` 是 ratio；`sort` 只支持上层传入的字段名，未知字段抛 `ValueError`。
        不实现：`/api/v1/market/ranking` 返回 gap。
        """
        raise _todo("get_ranking_page")

    async def get_ranking(
        self,
        *,
        sort: str = "change_pct",
        direction: str = "desc",
        count: int = 100,
    ) -> list[RankingItem]:
        """不分页取前 `count` 名。

        返回：`list[RankingItem]`，按 `sort/direction` 排好序；无数据 `[]`。
        口径：同上（`change_pct` 是 ratio）。
        不实现：情绪/领涨股等聚合指标缺一块。
        """
        raise _todo("get_ranking")

    # ---- SecurityMasterPort：证券主数据 --------------------------------------

    async def get_security_master(self) -> list[SecurityMaster]:
        """全市场证券主数据（代码/名称/行业/上市日/股本）。

        返回：`list[SecurityMaster]`；停牌/待上市的票也返回，但股本与自己拿不到的字段为 None。
        口径：`listed_date` 只认上游真实值；`float_shares` 单位是**股**。
        不实现：`securities` 无写入源 → 换手率分母与新股上市日都拿不到。
        """
        raise _todo("get_security_master")

    # ---- SecurityStatusPort：盘前 ST 快照 ------------------------------------

    async def get_security_status(self) -> SecurityStatusSnapshot:
        """风险警示板 ST 快照（`fs=m:0+f:4,m:1+f:4`，~100–200 只）。

        返回：`rows` 是命中票；`complete` 只在 `tc` 与返回条数一致时为 True。
        口径：ST 判断看名称含 ST/*ST，不看板块；`complete=False` 时上层只置 true、不清 false。
        不实现：盘前 ST 变更只能在 15:06 全量 refresh 时生效。
        """
        raise _todo("get_security_status")

    # ---- DepthPort / DepthBatchPort：五档盘口 --------------------------------

    async def get_depth(self, code: str) -> Depth:
        """单只五档盘口。

        返回：`Depth`，买一~买五/卖一~卖五的价与量（量单位：股）。
        口径：盘口带 `as_of`；超过 10 秒的盘口撮合引擎不会用，别回填旧价。
        不实现：`/api/v1/market/depth/{code}` 返回 gap，撮合会因盘口缺失拒单。
        """
        raise _todo("get_depth")

    async def get_depths(self, codes: list[str]) -> dict[str, Depth]:
        """批量五档盘口。

        返回：`dict[str, Depth]`；拿不到的代码不出现。
        口径：同 `get_depth`。
        不实现：批量撮合场景降级为逐只调用或 gap。
        """
        raise _todo("get_depths")

    # ---- KlinePort：K 线 -----------------------------------------------------

    async def get_kline_daily(
        self,
        code: str,
        count: int = 120,
        adjust: str = "qfq",
        *,
        period: str = "1d",
    ) -> list[Kline]:
        """个股 K 线。

        返回：`list[Kline]`，按时间升序；`time` 是收盘时刻（北京时间）。
        口径：`adjust` 支持 `qfq`（前复权）/`none`（不复权）/`hfq`；
        日线主存用不复权原价，前复权只作派生列（见 docs/trading-rules-reference.md）。
        `period` 支持 `1d`/`1w`/`1M` 等，不支持的周期抛 `ValueError`。
        不实现：`/api/v1/market/kline/{code}` 返回 gap，回测无法重放。
        """
        raise _todo("get_kline_daily")

    async def get_index_kline(
        self,
        index: str,
        count: int = 120,
        adjust: str = "none",
        *,
        period: str = "1d",
    ) -> list[Kline]:
        """指数 K 线（指数没有复权，`adjust` 通常为 `none`）。

        返回：`list[Kline]`，升序。
        口径：`index` 用 6 位代码（`000001` 是上证指数，个股平安银行由调用方区分）。
        不实现：指数快照/大盘温度计转 gap。
        """
        raise _todo("get_index_kline")

    async def get_index_kline_all(
        self, index: str, *, adjust: str = "none"
    ) -> list[Kline]:
        """指数全量历史 K 线（首日至今）。

        返回：`list[Kline]`；数据量大，别在请求路径上频繁调用。
        口径：同 `get_index_kline`。
        不实现：指数历史回补缺失，只有滚动窗口。
        """
        raise _todo("get_index_kline_all")

    # ---- MarketSnapshotPort：涨跌停/龙虎榜/板块 ------------------------------

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        """涨停池。

        返回：`list[ZtStock]`；无数据 `[]`（非交易日就是空）。
        口径：15:05 后才定格，盘中调用拿到的是实时快照；`trade_date` 走交易日历。
        不实现：涨停池、连板梯队、情绪指标全部转 gap。
        """
        raise _todo("get_zt_pool")

    async def get_zb_pool(self, trade_date: date) -> list[ZbStock]:
        """炸板池。

        返回：`list[ZbStock]`。
        口径：同涨停池的采集时点。
        不实现：炸板率转 gap。
        """
        raise _todo("get_zb_pool")

    async def get_dt_pool(self, trade_date: date) -> list[DtStock]:
        """跌停池。

        返回：`list[DtStock]`。
        口径：同涨停池的采集时点。
        不实现：跌停统计转 gap。
        """
        raise _todo("get_dt_pool")

    async def get_sprint_pool(self) -> list[SprintStock]:
        """盘中冲高池（无交易日参数，取当前时点）。

        返回：`list[SprintStock]`。
        口径：盘中实时；收盘后接口通常返回最后一帧，回填 `as_of`。
        不实现：调度任务跳过该采集，`/api/v1/market/sprint` 返回 gap。
        """
        raise _todo("get_sprint_pool")

    async def get_dragon_tiger(self, trade_date: date) -> list[DragonTiger]:
        """龙虎榜。

        返回：`list[DragonTiger]`。
        口径：盘后当晚陆续发布；`trade_date` 是上榜交易日。
        不实现：龙虎榜页面转 gap。
        """
        raise _todo("get_dragon_tiger")

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        """龙虎榜明细（含买卖席位）。

        返回：`list[LhbDetail]`，席位金额单位元。
        口径：盘后当晚陆续发布；金额是成交额不是净额，净额由上层算。
        不实现：龙虎榜明细转 gap。
        """
        raise _todo("get_lhb_detail")

    async def get_lhb_batch(self, trade_date: date) -> LhbBatch:
        """龙虎榜批量取数（带三报表完整性元数据，采集链路入口）。

        返回：`LhbBatch`；`partial_reports` 收录未取尽的报表名，空 = 完整。
        口径：`SyncLhb` 用它区分「已落库」与「完整落库」，partial 不得声明 landed。
        """
        raise _todo("get_lhb_batch")

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        """板块资金流（行业/概念）。

        返回：`list[SectorFlow]`，金额单位元。
        口径：`kind` 只接受 `industry`/`concept`，未知值抛 `ValueError`；
        主力净额可能是负值，别取绝对值。
        不实现：板块资金流转 gap（可配 fallback 源）。
        """
        raise _todo("get_sector_flow")

    async def get_sector_members(self, sector_code: str) -> list[SectorMember]:
        """板块成分股。

        返回：`list[SectorMember]`，`code` 为 6 位代码。
        口径：`sector_code` 用数据源自己的板块代码（上层原样透传）。
        不实现：板块详情页成分缺失。
        """
        raise _todo("get_sector_members")

    async def get_sector_flow_history(
        self, sector_code: str, days: int = 90
    ) -> list[SectorFlowPoint]:
        """板块资金流历史。

        返回：`list[SectorFlowPoint]`，按日期升序。
        口径：`days` 是自然日窗口，非交易日没有点位是正常的。
        不实现：`/sector/flow/history` 返回 gap（上层不报错）。
        """
        raise _todo("get_sector_flow_history")

    # ---- SyncRepository：落库（读库的源不需要实现） --------------------------

    async def upsert_pools(
        self, kind: str, trade_date: date, stocks: Sequence, *, ingested_at: datetime
    ) -> int:
        """写池子快照。

        返回：写入行数（int）。
        口径：`ingested_at` 是采集时刻，不能省；按 (kind, trade_date, code) 幂等 upsert。
        不实现：只读源不参与写库，采集任务会改用配置的库源。
        """
        raise _todo("upsert_pools")

    async def upsert_sprint_pool(
        self, trade_date: date, stocks: Sequence, *, ingested_at: datetime
    ) -> int:
        """写强势股池定格快照。返回写入行数；口径同 `upsert_pools`。"""
        raise _todo("upsert_sprint_pool")

    async def upsert_sector_daily(
        self, trade_date: date, kind: str, sectors: Sequence, *, ingested_at: datetime
    ) -> int:
        """写板块日快照。返回写入行数；口径同 `upsert_pools`。"""
        raise _todo("upsert_sector_daily")

    async def refresh_sector_daily_metrics(
        self, trade_date: date, *, kinds: Sequence[str] | None = None
    ) -> dict[str, int]:
        """回填板块日派生列（rank_pct/crowd/share_delta/main_net/zt_count）。

        返回 `{kind: 更新行数}`；幂等。只读源适配器不落库，采集任务会改用配置的库源。
        """
        raise _todo("refresh_sector_daily_metrics")

    async def upsert_index_kline(
        self, index: str, bars: Sequence, *, ingested_at: datetime
    ) -> int:
        """写指数 K 线。返回写入行数；按 (index, time) 幂等 upsert。"""
        raise _todo("upsert_index_kline")

    async def upsert_index_meta(self, rows: Sequence, *, ingested_at: datetime) -> int:
        """写指数元数据（`index_meta` 父表）。返回写入行数；按 code 幂等 upsert。"""
        raise _todo("upsert_index_meta")

    async def upsert_sector_flow(
        self, board_code: str, points: Sequence, *, ingested_at: datetime
    ) -> int:
        """写板块资金流历史。返回写入行数；按 (board_code, trade_date) 幂等。"""
        raise _todo("upsert_sector_flow")

    async def persist_sector_flow_ticks(
        self,
        *,
        trade_date: date,
        captured_at: datetime,
        ticks: Mapping[str, object],
        ingested_at: datetime,
    ) -> int:
        """写一拍的全市场逐只资金流快照（`sector_flow_tick`）。返回写入行数。

        口径：`ticks` 是 `{6 位代码: FlowTick}`（main_net/amount/change_pct/price 都是原生单位，
        缺就是 None，不填 0）；按 (captured_at, code) 幂等 upsert，同一拍重跑不产生重复行；
        `captured_at` 是这一拍的采集时刻（不是 `ingested_at`）。盘中每 2 分钟一拍、约 5500+ 行。
        不实现：盘中板块水位的读路径会退回最近一个收盘定格。
        """
        raise _todo("persist_sector_flow_ticks")

    async def delete_sector_flow_ticks_before(self, cutoff: date) -> int:
        """删除 trade_date < cutoff 的盘中逐只快照。返回删除行数；重跑幂等（删 0 行）。"""
        raise _todo("delete_sector_flow_ticks_before")

    async def delete_auction_frames_before(self, cutoff: date) -> int:
        """删除 trade_date < cutoff 的竞价过程帧。返回删除行数；重跑幂等（删 0 行）。"""
        raise _todo("delete_auction_frames_before")

    async def list_quote_partitions(self) -> list[QuotePartition]:
        """当前 schema 下 `quote_tick` / `quote_book` 的全部分区子表。"""
        raise _todo("list_quote_partitions")

    async def drop_quote_partition(self, table: str, name: str) -> None:
        """`DROP TABLE` 一个已校验的日分区（调用方负责保留期/交易日判断）。"""
        raise _todo("drop_quote_partition")

    async def delete_sector_member_snapshots_before(
        self, cutoff: date, *, batch_dates: int = 1
    ) -> tuple[int, int]:
        """整日删除 ≤ batch_dates 个 snapshot_date < cutoff 的快照批次；返回 (明细行数, 批次行数)。"""
        raise _todo("delete_sector_member_snapshots_before")

    async def sector_daily_latest(self, *, kind: str) -> date | None:
        """该 kind 已收盘定格的最近交易日（`sector_daily` 有数据的最新 `trade_date`）。

        读法：当天已有值 = 收盘口径已落库，水位读路径以它为准；没有返回 None。
        """
        raise _todo("sector_daily_latest")

    async def latest_sector_flow_capture(self, *, trade_date: date) -> datetime | None:
        """该交易日最新一拍盘中快照的 `captured_at`；没有返回 None。"""
        raise _todo("latest_sector_flow_capture")

    async def sector_live_board_amounts(self, *, captured_at: datetime) -> dict:
        """把某一拍的逐只成交额按板块成分聚合成 `{board_code: Σamount}`。

        返回：`{"amounts": Mapping[str, Decimal], "names": Mapping[str, str],
        "kinds": Mapping[str, str]}`；`amount` 为 None 的个股不计入（不填 0）。
        """
        raise _todo("sector_live_board_amounts")

    async def sector_share_history(
        self, *, kind: str, before: date, days: int = 5
    ) -> dict[str, list[Decimal]]:
        """`before` 之前最近 `days` 个交易日的收盘 `sector_daily.share`，按日倒序。

        返回：`{board_code: [share, ...]}`（只含非空 share）；不足 `days` 天时列表短于 days，
        调用方据此判断 crowd 能不能算（不足给 null，不外推）。
        """
        raise _todo("sector_share_history")

    async def replace_sector_members(
        self,
        board_code: str,
        board_name: str,
        codes: Sequence[str],
        *,
        ingested_at: datetime,
    ) -> int:
        """整体替换板块成分。返回写入行数；先删后插，保留最新成分。"""
        raise _todo("replace_sector_members")

    async def rebuild_sector_daily_local(self, start: date, end: date, *, ingested_at: datetime, apply: bool = True) -> dict:
        """用同日成分快照补算独立水位；不覆盖官方 sector_daily。"""
        raise _todo("rebuild_sector_daily_local")

    async def list_sector_codes(self, kind: str | None = None) -> list[str]:
        """列出已入库的板块代码；`kind` 为空表示全部。无数据返回 `[]`。"""
        raise _todo("list_sector_codes")

    async def list_sector_flow_latest(self) -> dict[str, date]:
        """每个板块最近一次资金流日期。返回 `{board_code: trade_date}`。"""
        raise _todo("list_sector_flow_latest")

    async def lhb_landed(self, trade_date: date) -> bool:
        """该交易日是否已**完整**落库龙虎榜（有行且无未收口 partial 缺口；窗口轮询据此停手）。"""
        raise _todo("lhb_landed")

    async def has_trade_data(self, data_point: str, trade_date: date) -> bool:
        """该数据点在 `trade_date` 是否已有有效落库行（缺口收口用）。"""
        raise _todo("has_trade_data")

    async def replace_lhb(
        self, trade_date: date, details: Sequence, *, ingested_at: datetime
    ) -> tuple[int, int]:
        """整体替换 `trade_date` 当天的龙虎榜，返回 (明细数, 席位数)。

        只有 `trade_date` 是本批完整覆盖的交易日，才整日先删后插；明细里混进来的其它
        交易日只按 `(trade_date, trade_id)` 精确替换，不整日删（口径同 `replace_lhb_derived`）。
        本批没有目标日明细时跳过整日删并记 `no_target_rows` warning；`SyncLhb` 对派生层
        `replace_lhb_derived` 用同一守卫（跳过重写、保留既有派生行）。
        """
        raise _todo("replace_lhb")

    async def replace_lhb_derived(
        self,
        trade_date: date,
        *,
        stock_stats: Sequence,
        market_stat: Any,
        orgs: Sequence,
        ingested_at: datetime,
    ) -> tuple[int, int]:
        """只重写 `trade_date` 的派生统计（个股 / 市场 / 营业部），返回 (个股统计行数, 营业部行数)。

        与 `replace_lhb` 同一目标日口径：调用方（`SyncLhb`）只对本批完整覆盖的目标日
        调用，顺带日不写不删。`stock_stats` 按归一 code、`orgs` 按归一 `(code, 席位名)`
        去重后分块写；`market_stat` 为 None 时不写市场行。
        """
        raise _todo("replace_lhb_derived")

    async def latest_lhb_trade_date(self) -> date | None:
        """最近一个有龙虎榜的交易日；没有数据返回 None。"""
        raise _todo("latest_lhb_trade_date")

    async def lhb_seat_events(
        self, *, as_of: date, window_days: int = 90
    ) -> list[Any]:
        """窗口内席位买卖事件（带 seat_type），供画像聚合。"""
        raise _todo("lhb_seat_events")

    async def kline_closes(
        self, *, codes: Sequence[str], start: date, end: date
    ) -> dict[str, list[tuple[date, Any, Any]]]:
        """按股票取 (trade_date, close, adj_close)，供席位收益口径。"""
        raise _todo("kline_closes")

    async def upsert_seat_stats(
        self, rows: Sequence, *, ingested_at: datetime
    ) -> int:
        """写席位统计。返回写入行数；按 (seat_code, as_of_date) 幂等。"""
        raise _todo("upsert_seat_stats")

    async def lhb_alias_members(self, *, as_of: date) -> list[dict]:
        """别名 -> 席位映射（两张人工表并集），`as_of` 用于过滤有效期。"""
        raise _todo("lhb_alias_members")

    async def lhb_alias_profile_seeds(self) -> dict[str, dict]:
        """已有别名画像的最小种子（alias_type / style / tags）。"""
        raise _todo("lhb_alias_profile_seeds")

    async def upsert_alias_profiles(
        self, rows: Sequence, *, ingested_at: datetime
    ) -> int:
        """刷新已有别名画像的 tags。返回更新行数；不插入新别名。"""
        raise _todo("upsert_alias_profiles")

    async def upsert_zt_reasons(
        self, rows: Sequence, *, ingested_at: datetime
    ) -> int:
        """写涨停原因。返回写入行数；按 (trade_date, code) 幂等。"""
        raise _todo("upsert_zt_reasons")

    async def rebuild_stock_themes_from_reasons(
        self, trade_date: date, *, ingested_at: datetime
    ) -> int:
        """用当日涨停原因（`zt_reason.tags`）重建个股题材标签。返回写入行数。"""
        raise _todo("rebuild_stock_themes_from_reasons")

    async def rebuild_theme_daily(
        self, trade_date: date, *, ingested_at: datetime
    ) -> int:
        """重算当日题材聚合。返回写入行数。"""
        raise _todo("rebuild_theme_daily")

    async def sync_security_master(
        self,
        rows: Sequence[SecurityMaster],
        *,
        as_of_date: date,
        ingested_at: datetime,
    ) -> SecuritySyncResult:
        """落证券主数据：新代码有上市日才插；已有行只补 NULL 上市日 + 刷股本。

        口径：`listed_date` 非空值一律不覆盖；股本 `float_shares` 单位股、
        `float_shares_as_of` 是快照日；上游没给就留空，不猜。
        不实现：换手率分母拿不到 → `/market/ranking` 的 `turnover_rate` 为 null。
        """
        raise _todo("sync_security_master")

    async def sync_security_status(
        self,
        rows: Sequence[SecurityMaster],
        *,
        complete: bool,
        as_of_date: date,
        ingested_at: datetime,
    ) -> SecurityStatusSyncResult:
        """盘前 ST 快照：命中置 true；**仅完整列表**才把未出现的 ST 票置 false。

        口径：只动 `name / is_st`，`market/board/status` 留给 15:06 全量。
        不实现：盘前 ST 变更不生效，选股可能把当天戴帽票当非 ST。
        """
        raise _todo("sync_security_status")

    async def apply_stock_status_history(
        self,
        observations: Sequence[StockStatusObservation],
        *,
        trade_date: date,
        previous_trade_date: date,
        source: str,
        observed_at: datetime,
        ingested_at: datetime,
    ) -> StockStatusHistoryResult:
        """合并 ST 历史区间：变化先关旧开放区间（end=上一交易日）再开新区间。

        口径：同一观测日重复观测原地纠正；状态/名称不变只刷新观测时刻、不新增行。
        不实现：历史 ST 区间永远只有当前状态，按日期点查会回落当前值并标 gap。
        """
        raise _todo("apply_stock_status_history")

    async def upsert_market_intraday(self, row, *, ingested_at: datetime) -> int:
        """写一行盘中情绪快照。返回写入行数；按 (trade_date, captured_at) 幂等。"""
        raise _todo("upsert_market_intraday")

    async def delete_market_intraday_before(self, cutoff: date) -> int:
        """删除 trade_date < cutoff 的盘中快照。返回删除行数；重跑幂等（删 0 行）。"""
        raise _todo("delete_market_intraday_before")

    async def upsert_margin_trade(self, row, *, ingested_at: datetime) -> int:
        """写一行两融交易余额日表。返回写入行数；按 trade_date 幂等。"""
        raise _todo("upsert_margin_trade")

    async def replace_pool_flow(
        self, trade_date: date, rows: Sequence, *, ingested_at: datetime
    ) -> int:
        """整体替换某日池内资金流。返回写入行数；先删后插，同日重跑不留残行。"""
        raise _todo("replace_pool_flow")

    async def upsert_valuations(
        self, trade_date: date, rows: Sequence, *, ingested_at: datetime
    ) -> int:
        """写某日估值/量比/市值。返回写入行数；按 (code, trade_date) 幂等、只补 NULL。"""
        raise _todo("upsert_valuations")

    async def kline_codes_on(self, trade_date: date) -> list[str]:
        """某交易日有日线的全部代码（估值 universe 的默认口径）。"""
        raise _todo("kline_codes_on")

    async def active_security_codes(self) -> list[str]:
        """全部在市 A 股代码（日线缺失时的 universe 兜底）。"""
        raise _todo("active_security_codes")

    async def overseas_ingested_at(self) -> dict[str, datetime]:
        """每个外盘标的最近一次入库时刻。"""
        raise _todo("overseas_ingested_at")

    async def upsert_overseas_kline(
        self, secid: str, bars: Sequence, *, ingested_at: datetime
    ) -> int:
        """写一条外盘指数的日线。返回写入行数；按 (secid, us_date) 幂等。"""
        raise _todo("upsert_overseas_kline")

    async def commit(self) -> None:
        """提交当前事务。仓储实现里必须真正提交，不要依赖调用方。"""
        raise _todo("commit")

    # ---- NewsPort / NewsSourcePort / NewsRepositoryPort：资讯 -----------------

    async def get_news(self, topic: str | None, since: datetime) -> list[News]:
        """读已入库资讯。

        返回：`list[News]`，按发布时间倒序；`since` 是含边界的时间下界。
        口径：时间北京时间；`topic` 为空表示全部主题。
        不实现：资讯列表/统计转 gap。
        """
        raise _todo("get_news")

    async def fetch_latest(self, *, limit: int = 50) -> list[NewsItem]:
        """抓取最新资讯（写库前）。

        返回：`list[NewsItem]`；无新资讯返回 `[]`（不是 None）。
        口径：`published_at` 必须是源站时间，不要用抓取时刻；`source` 填源名。
        不实现：该资讯源不被装上，聚合时少一路。
        """
        raise _todo("fetch_latest")

    async def upsert_news(
        self, items: Sequence[NewsItem], *, ingested_at: datetime
    ) -> list[str]:
        """写资讯。返回真正新写入的 id 列表（已存在的不返回）；按 id 幂等去重。"""
        raise _todo("upsert_news")

    # ---- 集合竞价 ------------------------------------------------------------

    async def fetch_auction(self) -> list[AuctionTick]:
        """抓取 09:15–09:25 集合竞价逐笔。

        返回：`list[AuctionTick]`；没有竞价数据（非交易日/未开盘）返回 `[]`。
        口径：`at` 是交易所时间（北京时间）；`at_min`/`at_max` 是硬边界。
        不实现：竞价回放/竞价强度转 gap。
        """
        raise _todo("fetch_auction")

    async def fetch_auction_batch(self) -> AuctionFetch:
        """集合竞价全市场翻页结果（带完整性元数据，采集链路入口）。

        返回：`AuctionFetch`；`failed_pages`/`truncated` 任一非零/为真 = 本批不完整，
        `CollectAuction` 据此拒绝声明「当天已采齐」，窗口内继续补采。
        """
        raise _todo("fetch_auction_batch")

    async def upsert_auction(
        self,
        rows: Sequence[AuctionTick],
        *,
        trade_date: date,
        captured_at: datetime,
        ingested_at: datetime,
    ) -> int:
        """写竞价逐笔。返回写入行数；`captured_at` 是抓取时刻。"""
        raise _todo("upsert_auction")

    async def has_auction(self, *, trade_date: date) -> bool:
        """当天是否已有竞价数据（窗口关后区分「已经采过」与「真缺一天」）。"""
        raise _todo("has_auction")

    # ---- 交易日历 ------------------------------------------------------------

    async def get_calendar(self) -> TradingCalendar:
        """交易日历（哪几天开市、每天 09:25/15:00 等时点）。

        返回：`TradingCalendar`；缓存由调用方负责。
        口径：只给「开市日」；周末/节假日不要臆造成交易日。
        不实现：所有依赖「昨日/下一交易日」的用例失败，启动时就会报错。
        """
        raise _todo("get_calendar")

    async def refresh(self) -> TradingCalendar:
        """强制刷新交易日历（年度切换/补数据时调用）。

        返回：刷新后的 `TradingCalendar`。
        口径：同 `get_calendar`。
        不实现：日历不会自动跨年更新。
        """
        raise _todo("refresh")
