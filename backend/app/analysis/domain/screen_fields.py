"""选股字段目录（P0 46 项 + P1 指标层）。

字段目录是选股引擎的**唯一事实来源**：REST / MCP 的 `screen_fields` 直接把它
序列化给 agent，`screen_dsl` 用它校验字段名、算子与值类型，`screen_repository`
按 `source` 决定去哪张表取数。新增字段先改这里，再改读适配——顺序不能反。

契约（docs/design/stock-screener-design.md §3）：
- `type` 决定值的解析与比较方式；
- `unit` 只用于展示与 agent 构造参数：ratio 一律小数（0.05 = 5%），
  multiple 是倍数（量比 2.34 / PE 18.5）；
- `ops` 默认由类型推出；仅 `code` 显式收窄为 = / != / in / not_in（可带市场前缀，
  统一归一为 6 位），避免同一类型在不同字段上漂移；
- `board` 是**交易板块**（main/gem/star/bj，按代码前缀判定），不是
  `securities.board`（那一列是东财细分行业）。标签里的「板块」指交易板块，
  行业/概念走 `industry` / `concept` 字段。

P0 只登记 column 源。P1 由 `analysis/domain/indicators.py` 的注册表生成
（时序窗口 / 截面排名 / 板块聚合），`source.kind` 为 `materialized`（读
`fact_indicator_daily`）、`cross_section`（当日全市场排名，查询时算）或
`sector_agg`（板块联表，查询时装配），`params` 带 `window/min_bars/null_policy`。
`expr`（自由表达式）仍归后续切片。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from app.analysis.domain.indicators import (
    INDICATOR_SPECS,
    MAX_WINDOW,
    NULL_INSUFFICIENT,
    IndicatorSpec,
)
from app.shared.kernel.errors import InvalidArgument

#: 字段类型 → 允许的算子。`between` 只在有序类型上开放。
_OPS_BY_TYPE: Final[dict[str, tuple[str, ...]]] = {
    "number": ("=", "!=", ">", ">=", "<", "<=", "between"),
    "ratio": ("=", "!=", ">", ">=", "<", "<=", "between"),
    "money": ("=", "!=", ">", ">=", "<", "<=", "between"),
    "int": ("=", "!=", ">", ">=", "<", "<=", "between", "in", "not_in"),
    "bool": ("=", "!="),
    "enum": ("=", "!=", "in", "not_in"),
    "string": ("=", "!=", "contains"),
    "time": ("=", "!=", ">", ">=", "<", "<=", "between"),
}

#: 允许作为 `where` 条件的值类型（与 ORM / 序列化层对齐）。
_TYPES: Final[frozenset[str]] = frozenset(_OPS_BY_TYPE)

CATEGORY_QUOTE: Final[str] = "quote"
CATEGORY_FLOW: Final[str] = "fund"
CATEGORY_VALUATION: Final[str] = "valuation"
CATEGORY_SECTOR: Final[str] = "sector"
CATEGORY_ATTRIBUTE: Final[str] = "profile"

#: 类别 slug → 中文标签（前端分组标题；slug 是 API 契约，不随文案变）。
CATEGORY_LABELS: Final[dict[str, str]] = {
    CATEGORY_QUOTE: "行情",
    CATEGORY_FLOW: "资金",
    CATEGORY_VALUATION: "估值",
    CATEGORY_SECTOR: "板块",
    CATEGORY_ATTRIBUTE: "属性",
}

#: 目录顺序即 `screen_fields` 的返回顺序；agent 按类别找字段。
CATEGORIES: Final[tuple[str, ...]] = (
    CATEGORY_QUOTE,
    CATEGORY_FLOW,
    CATEGORY_VALUATION,
    CATEGORY_SECTOR,
    CATEGORY_ATTRIBUTE,
)

#: 默认返回给调用方的展示字段：够看懂一只票，又不至于把响应撑爆。
DEFAULT_DISPLAY: Final[tuple[str, ...]] = (
    "code",
    "name",
    "board",
    "close",
    "change_pct_1d",
    "turnover_rate",
    "volume_ratio",
    "pe_ttm",
    "float_cap",
    "is_st",
)

#: 动态板块关键词：东财按当日行情/公告即时重算成分的板块（昨日涨停、连板、热股…）。
#: 与 `app.marketdata.application.sector_flow_local.DYNAMIC_BOARD_KEYWORDS` 同步，
#: `tests/test_screen_fields.py` 有漂移守卫——两处不一致时以 marketdata 为准。
DYNAMIC_SECTOR_KEYWORDS: Final[tuple[str, ...]] = (
    "昨日",
    "连板",
    "涨停",
    "跌停",
    "热股",
    "最近多板",
    "题材股",
    "高换手",
    "炸板",
    "新高",
    "新低",
    "微盘",
    "小盘",
    "中盘",
    "大盘",
    "百元股",
    "低价股",
    "高价股",
    "次新股",
    "ST股",
    "风格",
    "市净率",
    "市盈率",
    "预增",
    "预亏",
    "预盈",
    "扭亏",
    "高送转",
    "股权激励",
    "举牌",
    "回购",
    "解禁",
    "融资融券",
    "转债标的",
    "重仓",
    "抱团",
    "同花顺",
    "风口",
    "破净",
    "增持",
    "指数成份",
    "成份股",
    "反转",
    "趋势",
    "超跌",
    "破发",
    "摘帽",
    "权重",
    "增发价",
    "调研",
)


@dataclass(frozen=True, slots=True)
class FieldSpec:
    """一个可查询字段的完整描述符。

    `enum` 只在取值可穷举时给出（board 有 4 个值，industry/concept 是动态的，
    留空表示「任意非空字符串」）。`multiple=True` 表示字段本身是倍数口径，
    提醒 agent 不要把 2 倍写成 0.02。
    """

    name: str
    label: str
    category: str
    type: str
    unit: str
    source_table: str
    source_column: str | None
    phase: str = "P0"
    queryable: bool = True
    sortable: bool = True
    groupable: bool = False
    multiple: bool = False
    enum: tuple[str, ...] | None = None
    windowed: bool = False
    default_window: int | None = None
    max_window: int | None = None
    description: str = ""
    ops: tuple[str, ...] = field(default=())
    #: P1 指标专属：窗口 / 最少 bar 数 / 空值策略 / 多源表 / 指标类型 / 源的种类。
    window: int | None = None
    min_bars: int | None = None
    null_policy: str = ""
    source_tables: tuple[str, ...] = ()
    indicator_type: str = ""
    source_kind: str = "column"
    #: 指标注册表里的参数（如 box_days 的 amp_cap）；目录里原样暴露，供前端/agent 改写。
    params: dict[str, object] = field(default_factory=dict)
    #: False = 已登记但当前不可查询（P2 计划/不做字段）；目录照常返回，DSL 明确拒绝。
    available: bool = True
    unavailable_reason: str = ""

    def __post_init__(self) -> None:
        if self.type not in _TYPES:
            raise ValueError(f"字段 {self.name} 的 type 非法：{self.type}")
        if not self.ops:
            object.__setattr__(self, "ops", _OPS_BY_TYPE[self.type])

    def to_dict(self) -> dict[str, object]:
        """按设计文档 §3 的描述符形状序列化（字段增加不改旧键）。"""
        params: dict[str, object] = {}
        if self.windowed:
            params["window"] = {
                "default": self.default_window,
                "max": self.max_window,
            }
        if self.window is not None:
            params["window"] = self.window
        if self.min_bars is not None:
            params["min_bars"] = self.min_bars
        if self.null_policy:
            params["null_policy"] = self.null_policy
        if self.indicator_type:
            params["indicator_type"] = self.indicator_type
        if self.source_kind == "sector_agg":
            # 板块字段共用一套板块选择口径：默认概念，可用查询级参数锁定具体板块。
            params["sector"] = {
                "kind_default": "concept",
                "kind_enum": ["concept", "industry"],
                "lock_keys": ["sector_kind", "sector_name"],
                "pick": "max_change_pct",
            }
        if self.multiple:
            params["multiple"] = True
        if self.enum:
            params["enum"] = list(self.enum)
        for key, value in self.params.items():
            params.setdefault(key, value)
        source: dict[str, object] = {
            "kind": self.source_kind,
            "table": self.source_table,
            "column": self.source_column,
        }
        if self.source_tables:
            source["tables"] = list(self.source_tables)
        return {
            "name": self.name,
            "label": self.label,
            "category": self.category,
            "category_label": CATEGORY_LABELS.get(self.category, self.category),
            "type": self.type,
            "unit": self.unit,
            "ops": list(self.ops),
            "params": params,
            "source": source,
            "phase": self.phase,
            "queryable": self.queryable,
            "sortable": self.sortable,
            "groupable": self.groupable,
            "available": self.available,
            "description": self.description,
            **({"unavailable_reason": self.unavailable_reason} if not self.available else {}),
        }


def _spec(
    name: str,
    label: str,
    category: str,
    type_: str,
    unit: str,
    *,
    table: str = "",
    column: str | None = None,
    sortable: bool = True,
    groupable: bool = False,
    multiple: bool = False,
    enum: tuple[str, ...] | None = None,
    description: str = "",
    ops: tuple[str, ...] = (),
) -> FieldSpec:
    # 派生字段没有物理列：table 只标「由哪张表的行派生」，column 留空。
    return FieldSpec(
        name=name,
        label=label,
        category=category,
        type=type_,
        unit=unit,
        source_table=table,
        source_column=column if column is not None else name,
        sortable=sortable,
        groupable=groupable,
        multiple=multiple,
        enum=enum,
        description=description,
        ops=ops,
    )


#: P0 46 字段。顺序：行情 14 → 资金 8 → 估值 5 → 板块 5 → 属性/涨停 14。
P0_FIELD_SPECS: Final[tuple[FieldSpec, ...]] = (
    # ---------- 行情（kline_daily + 派生） ----------
    _spec("close", "收盘价", CATEGORY_QUOTE, "money", "yuan", table="kline_daily",
          description="当日收盘价；停牌当日无 bar 时为 null"),
    _spec("open", "开盘价", CATEGORY_QUOTE, "money", "yuan", table="kline_daily",
          description="当日开盘价"),
    _spec("high", "最高价", CATEGORY_QUOTE, "money", "yuan", table="kline_daily",
          description="当日最高价"),
    _spec("low", "最低价", CATEGORY_QUOTE, "money", "yuan", table="kline_daily",
          description="当日最低价"),
    _spec("prev_close", "昨收", CATEGORY_QUOTE, "money", "yuan", table="kline_daily",
          column=None, description="上一根 bar 的收盘价；停牌跨日时为 null"),
    _spec("change_pct_1d", "当日涨跌幅", CATEGORY_QUOTE, "ratio", "ratio",
          table="kline_daily", column="change_pct", description="小数，0.05 = 5%"),
    _spec("change_pct_3d", "3 日涨跌幅", CATEGORY_QUOTE, "ratio", "ratio",
          table="kline_daily", column=None, description="收盘 / 3 个交易日前收盘 − 1"),
    _spec("change_pct_5d", "5 日涨跌幅", CATEGORY_QUOTE, "ratio", "ratio",
          table="kline_daily", column=None, description="收盘 / 5 个交易日前收盘 − 1"),
    _spec("volume", "成交量", CATEGORY_QUOTE, "int", "shares", table="kline_daily",
          description="股"),
    _spec("amount", "成交额", CATEGORY_QUOTE, "money", "yuan", table="kline_daily",
          description="元"),
    _spec("turnover_rate", "换手率", CATEGORY_QUOTE, "ratio", "ratio", table="kline_daily",
          column=None, description="成交量 / 流通股本；缺流通股本时为 null"),
    _spec("amplitude", "振幅", CATEGORY_QUOTE, "ratio", "ratio", table="kline_daily",
          column=None, description="(最高 − 最低) / 昨收"),
    _spec("gap_pct", "跳空幅度", CATEGORY_QUOTE, "ratio", "ratio", table="kline_daily",
          column=None, description="(开盘 − 昨收) / 昨收"),
    _spec("volume_ratio", "量比", CATEGORY_QUOTE, "ratio", "multiple",
          table="fact_valuation", multiple=True,
          description="倍数口径，2 = 2 倍；不是 20%"),
    # ---------- 资金（stock_flow） ----------
    _spec("main_net", "主力净额", CATEGORY_FLOW, "money", "yuan", table="stock_flow",
          description="超大单+大单净流入，元；正=净买入"),
    _spec("super_net", "超大单净额", CATEGORY_FLOW, "money", "yuan", table="stock_flow",
          description="超大单净流入，元"),
    _spec("big_net", "大单净额", CATEGORY_FLOW, "money", "yuan", table="stock_flow",
          description="大单净流入，元"),
    _spec("small_net", "小单净额", CATEGORY_FLOW, "money", "yuan", table="stock_flow",
          description="小单净流入，元"),
    _spec("main_pct", "主力净占比", CATEGORY_FLOW, "ratio", "ratio", table="stock_flow",
          description="小数，0.05 = 5%"),
    _spec("super_pct", "超大单净占比", CATEGORY_FLOW, "ratio", "ratio", table="stock_flow",
          description="小数，0.05 = 5%"),
    _spec("big_pct", "大单净占比", CATEGORY_FLOW, "ratio", "ratio", table="stock_flow",
          description="小数，0.05 = 5%"),
    _spec("small_pct", "小单净占比", CATEGORY_FLOW, "ratio", "ratio", table="stock_flow",
          description="小数，0.05 = 5%"),
    # ---------- 估值（fact_valuation + securities） ----------
    _spec("pe_ttm", "市盈率 TTM", CATEGORY_VALUATION, "ratio", "multiple",
          table="fact_valuation", multiple=True,
          description="亏损为负；低估值筛选要显式加 pe_ttm > 0"),
    _spec("pb", "市净率", CATEGORY_VALUATION, "ratio", "multiple", table="fact_valuation",
          multiple=True, description="倍数口径；净资产为负时可能为负值"),
    _spec("total_cap", "总市值", CATEGORY_VALUATION, "money", "yuan",
          table="fact_valuation", description="总市值，元"),
    _spec("float_cap", "流通市值", CATEGORY_VALUATION, "money", "yuan",
          table="fact_valuation", description="流通市值，元；小市值筛选用它"),
    _spec("float_share", "流通股本", CATEGORY_VALUATION, "int", "shares",
          table="securities", description="流通股本，股；换手率的分母来源"),
    # ---------- 板块 / 行业 / 概念 ----------
    _spec("board", "交易板块", CATEGORY_SECTOR, "enum", "none",
          table="securities", column=None, sortable=False, groupable=True,
          enum=("main", "gem", "star", "bj"),
          description="按代码前缀判定；ST 是状态不是板块"),
    _spec("industry", "所属行业", CATEGORY_SECTOR, "enum", "none",
          table="sector_member", column=None, sortable=False, groupable=True,
          description="东财行业；一只股票一个主行业（成员数最多的板块）"),
    _spec("concept", "所属概念", CATEGORY_SECTOR, "enum", "none",
          table="sector_member", column=None, sortable=False, groupable=True,
          description="多值；in = 任一命中，not_in = 全部不命中"),
    _spec("concept_count", "概念数量", CATEGORY_SECTOR, "int", "count",
          table="sector_member", column=None,
          description="所属概念板块个数；越多越分散"),
    _spec("in_dynamic_sector", "属动态板块", CATEGORY_SECTOR, "bool", "none",
          table="sector_member", column=None, sortable=False, groupable=True,
          description="昨日涨停/连板/热股等按行情即时生成的板块"),
    # ---------- 属性 / 涨停 / 状态 ----------
    _spec("code", "证券代码", CATEGORY_ATTRIBUTE, "string", "none", table="securities",
          ops=("=", "!=", "in", "not_in"),
          description="6 位证券代码；支持 = / != / in / not_in（可传 sh600519 等前缀，统一归一为 6 位）"),
    _spec("name", "名称", CATEGORY_ATTRIBUTE, "string", "none", table="securities",
          sortable=False, description="用于 contains 模糊匹配"),
    _spec("is_st", "是否 ST", CATEGORY_ATTRIBUTE, "bool", "none", table="securities",
          groupable=True, description="取 trade_date 当日的 ST 状态（历史区间优先）"),
    _spec("list_days", "上市天数", CATEGORY_ATTRIBUTE, "int", "days",
          table="securities", column=None, description="trade_date − 上市日；次新筛选用"),
    _spec("is_suspended", "是否停牌", CATEGORY_ATTRIBUTE, "bool", "none",
          table="securities", column=None, groupable=True,
          description="active 但当日在 kline_daily 无 bar"),
    _spec("is_limit_up", "是否涨停", CATEGORY_ATTRIBUTE, "bool", "none",
          table="zt_pool", column=None, groupable=True,
          description="涨停池命中或涨幅达到该股涨跌停比例"),
    _spec("is_limit_down", "是否跌停", CATEGORY_ATTRIBUTE, "bool", "none",
          table="dt_pool", column=None, groupable=True,
          description="跌停池命中或跌幅达到该股涨跌停比例"),
    _spec("zt_stat", "涨停统计", CATEGORY_ATTRIBUTE, "string", "none", table="zt_pool",
          sortable=False, description="如「3天2板」；仅涨停池有"),
    _spec("board_count", "连板数", CATEGORY_ATTRIBUTE, "int", "count", table="zt_pool",
          column="limit_days",
          description="连板数；未进涨停池当日为 null"),
    _spec("break_count", "炸板次数", CATEGORY_ATTRIBUTE, "int", "count", table="zb_pool",
          column="open_times",
          description="当日炸板次数；仅炸板池有记录"),
    _spec("first_seal_time", "首次封板时间", CATEGORY_ATTRIBUTE, "time", "time",
          table="zt_pool", column="first_limit_time",
          description="北京时间 HH:MM:SS；跨日转成当日时刻"),
    _spec("last_seal_time", "最后封板时间", CATEGORY_ATTRIBUTE, "time", "time",
          table="zt_pool", column="last_limit_time",
          description="北京时间 HH:MM:SS"),
    _spec("seal_amount", "封单额", CATEGORY_ATTRIBUTE, "money", "yuan", table="zt_pool",
          description="涨停封单金额，元；仅涨停池有"),
    _spec("seal_ratio", "封单比", CATEGORY_ATTRIBUTE, "ratio", "ratio", table="zt_pool",
          description="封单额 / 流通市值，小数"),
)

#: P1：由指标注册表生成（顺序即注册表顺序）。新增指标只改 indicators.py。
_INDICATOR_TYPES: Final[dict[str, str]] = {
    "number": "number",
    "ratio": "ratio",
    "int": "int",
    "money": "money",
}


def _indicator_field(spec: IndicatorSpec) -> FieldSpec:
    derived = spec.type == "cross_rank"
    sector = spec.type == "sector_agg"
    if sector:
        source_table = "sector_flow_daily"
        source_kind = "sector_agg"
    elif derived:
        source_table = spec.source_tables[0]
        source_kind = "cross_section"
    else:
        source_table = "fact_indicator_daily"
        source_kind = "materialized"
    return FieldSpec(
        name=spec.id,
        label=spec.label,
        category=spec.category,
        type=_INDICATOR_TYPES[spec.dtype],
        unit=spec.unit,
        # 物化指标从 fact_indicator_daily 读（源表清单在 source_tables 里留档）；
        # 截面排名只要当日行，按基字段的来源表判可用；板块聚合查时联表，无物理列。
        source_table=source_table,
        source_column=None if (derived or sector) else spec.id,
        phase="P1",
        queryable=True,
        sortable=True,
        groupable=False,
        multiple=spec.unit == "multiple" or spec.id.startswith("vol_mult_"),
        description=spec.description,
        window=spec.window,
        min_bars=None if (derived or sector) else spec.min_bars,
        null_policy=spec.null_policy,
        source_tables=spec.source_tables,
        indicator_type=spec.type,
        source_kind=source_kind,
        params=dict(spec.params),
    )


INDICATOR_FIELD_SPECS: Final[tuple[FieldSpec, ...]] = tuple(
    _indicator_field(spec) for spec in INDICATOR_SPECS
)


def _lhb_field(
    name: str,
    label: str,
    *,
    window: int,
    dtype: str,
    unit: str,
    source_table: str,
    source_tables: tuple[str, ...],
    description: str,
) -> FieldSpec:
    """龙虎榜 N 日聚合字段（S10）：读侧 GROUP BY，不物化。

    `source_kind="lhb_agg"` 让读适配与 `indicators_ready` 区分开——这类字段
    不依赖 `fact_indicator_daily`，缺数据用 `missing: lhb.not_collected` 表达。
    """
    return FieldSpec(
        name=name,
        label=label,
        category=CATEGORY_FLOW,
        type=dtype,
        unit=unit,
        source_table=source_table,
        source_column=None,
        phase="P1",
        queryable=True,
        sortable=True,
        groupable=False,
        window=window,
        min_bars=window,
        null_policy=NULL_INSUFFICIENT,
        description=description,
        source_tables=source_tables,
        source_kind="lhb_agg",
    )


#: 龙虎榜 N 日窗口（含扫描日，按交易日计）。窗口写进字段名，不开放动态窗口。
LHB_WINDOWS: Final[tuple[int, ...]] = (5, 10, 20)

LHB_FIELD_SPECS: Final[tuple[FieldSpec, ...]] = tuple(
    spec
    for n in LHB_WINDOWS
    for spec in (
        _lhb_field(
            f"lhb_net_amt_{n}d",
            f"{n}日龙虎榜净买额",
            window=n,
            dtype="number",
            unit="yuan",
            source_table="lhb_record",
            source_tables=("lhb_record",),
            description=(
                f"最近 {n} 个交易日（含扫描日）龙虎榜净买额合计，元。"
                "每个交易日按 (code, trade_date) 只取 is_primary 记录，不跨上榜原因重复计；"
                "窗口内个股无记录日按 0 计；全市场某日无龙虎榜数据 → null（lhb.not_collected）"
            ),
        ),
        _lhb_field(
            f"lhb_inst_net_{n}d",
            f"{n}日机构席位净额",
            window=n,
            dtype="number",
            unit="yuan",
            source_table="lhb_seat",
            source_tables=("lhb_seat", "lhb_record"),
            description=(
                f"最近 {n} 个交易日（含扫描日）机构专用席位净额合计，元。"
                "取自 primary 记录前五席位中 seat_type=inst 的净额之和"
                "（买/卖两榜按完全相同席位行去重，与 dragon_tiger_get 同口径）；"
                "个股当日上榜但无机构席位按 0 计；无席位明细 → null；全市场某日无龙虎榜数据 → null"
            ),
        ),
        _lhb_field(
            f"lhb_active_net_{n}d",
            f"{n}日游资席位净额",
            window=n,
            dtype="number",
            unit="yuan",
            source_table="lhb_seat",
            source_tables=("lhb_seat", "lhb_seat_stats", "lhb_record"),
            description=(
                f"最近 {n} 个交易日（含扫描日）活跃席位（游资，lhb_seat_stats 评级 S/A/B）"
                "净额合计，元。买/卖两榜按完全相同席位行去重，仅计 primary 记录；"
                "上榜日无任何席位明细 → null（口径未知，不补 0）；全市场某日无龙虎榜数据 → null"
            ),
        ),
        _lhb_field(
            f"lhb_on_board_days_{n}",
            f"{n}日龙虎榜上榜天数",
            window=n,
            dtype="int",
            unit="days",
            source_table="lhb_record",
            source_tables=("lhb_record",),
            description=(
                f"最近 {n} 个交易日（含扫描日）有龙虎榜 primary 记录的天数；"
                "同一票同日多条记录只算 1 天；全市场某日无龙虎榜数据 → null"
            ),
        ),
    )
)

#: 近 60 个已结束交易日收盘涨停（三态）。由 `analysis.application.limit_up_history_query`
#: 批量评估后注入行值，不在 `screen_repository` 的 SQL 里算；扫描日当天永远不进窗口。
LIMIT_UP_HISTORY_FIELD_NAME: Final[str] = "limit_up_seal_60d"
LIMIT_UP_HISTORY_WINDOW_DAYS: Final[int] = 60

LIMIT_UP_HISTORY_FIELD_SPECS: Final[tuple[FieldSpec, ...]] = (
    FieldSpec(
        name=LIMIT_UP_HISTORY_FIELD_NAME,
        label="近60日收盘涨停",
        category=CATEGORY_ATTRIBUTE,
        type="enum",
        unit="status",
        source_table="zt_pool",
        source_column=None,
        phase="P1",
        queryable=True,
        sortable=False,
        groupable=True,
        enum=("hit", "complete_no_hit", "unknown"),
        window=LIMIT_UP_HISTORY_WINDOW_DAYS,
        min_bars=LIMIT_UP_HISTORY_WINDOW_DAYS,
        null_policy=NULL_INSUFFICIENT,
        description=(
            "扫描日之前最近 60 个已结束交易日（不含扫描日，按交易日历）内是否至少 1 次"
            "收盘封板（zt_pool）：hit=有收盘封板且证据完整；complete_no_hit=窗口内每个交易日"
            "都可判定且没有收盘封板；unknown=资料不足（上市不足 60 日或存在真缺数据）。"
            "盘中触板未封不算；停牌日不算命中也不算缺数据；证据见 items[].limit_up_history"
        ),
        source_tables=("kline_daily", "zt_pool", "zb_pool", "securities", "market_data_gap"),
        source_kind="limit_up_history",
    ),
)

#: 全量目录 = P0（物理列） + P1（注册表指标） + P1（龙虎榜窗口聚合） + P1（近60日涨停）。
def _planned_field(
    name: str,
    label: str,
    category: str,
    type_: str,
    unit: str,
    description: str,
    *,
    groupable: bool = False,
) -> FieldSpec:
    """P2 计划/不做字段：只做目录登记（available=false），不进入 FIELD_BY_NAME。"""
    return FieldSpec(
        name=name,
        label=label,
        category=category,
        type=type_,
        unit=unit,
        source_table="planned",
        source_column=None,
        phase="P2",
        queryable=False,
        sortable=False,
        groupable=groupable,
        description=description,
        source_kind="planned",
        available=False,
        unavailable_reason="P2 计划/暂不做字段：当前无可靠数据源或引擎未实现，不可查询",
    )


#: P2 字段目录（设计文档 §3.9）：仅用于 `screen_fields(phase="P2")` 告知「有什么、为什么不可用」，
#: 不进入 `FIELD_BY_NAME` / `FIELD_SPECS`，避免看似可查实则无数据。
P2_PLANNED_FIELD_SPECS: Final[tuple[FieldSpec, ...]] = (
    _planned_field("macd_dif", "MACD DIF", CATEGORY_QUOTE, "number", "元", "P2 计划：MACD DIF（读侧现算）"),
    _planned_field("macd_dea", "MACD DEA", CATEGORY_QUOTE, "number", "元", "P2 计划：MACD DEA（读侧现算）"),
    _planned_field("macd_hist", "MACD 柱", CATEGORY_QUOTE, "number", "元", "P2 计划：MACD 柱（读侧现算）"),
    _planned_field("kdj_k", "KDJ K", CATEGORY_QUOTE, "number", "index", "P2 计划：KDJ K（读侧现算）"),
    _planned_field("kdj_d", "KDJ D", CATEGORY_QUOTE, "number", "index", "P2 计划：KDJ D（读侧现算）"),
    _planned_field("kdj_j", "KDJ J", CATEGORY_QUOTE, "number", "index", "P2 计划：KDJ J（读侧现算）"),
    _planned_field("rsi6", "RSI6", CATEGORY_QUOTE, "number", "index", "P2 计划：RSI6（读侧现算）"),
    _planned_field("rsi12", "RSI12", CATEGORY_QUOTE, "number", "index", "P2 计划：RSI12（读侧现算）"),
    _planned_field("rsi24", "RSI24", CATEGORY_QUOTE, "number", "index", "P2 计划：RSI24（读侧现算）"),
    _planned_field("boll_upper", "BOLL 上轨", CATEGORY_QUOTE, "number", "元", "P2 计划：BOLL 上轨（读侧现算）"),
    _planned_field("boll_mid", "BOLL 中轨", CATEGORY_QUOTE, "number", "元", "P2 计划：BOLL 中轨（读侧现算）"),
    _planned_field("boll_lower", "BOLL 下轨", CATEGORY_QUOTE, "number", "元", "P2 计划：BOLL 下轨（读侧现算）"),
    _planned_field("chip_profit_ratio", "筹码获利比例", CATEGORY_QUOTE, "ratio", "ratio", "P2（不做）：无可靠筹码数据源"),
    _planned_field("chip_concentration", "筹码集中度", CATEGORY_QUOTE, "ratio", "ratio", "P2（不做）：无可靠筹码数据源"),
    _planned_field("bid_ask_ratio", "委比", CATEGORY_QUOTE, "ratio", "ratio", "P2（不做）：全市场五档盘口不可得"),
    _planned_field("mid_net", "中单净额", CATEGORY_FLOW, "money", "yuan", "P2：上游 ulist 无中单字段，未实测"),
    _planned_field("mid_pct", "中单净占比", CATEGORY_FLOW, "ratio", "ratio", "P2：上游 ulist 无中单字段，未实测"),
    _planned_field("north_net", "北向净额", CATEGORY_FLOW, "money", "yuan", "P2（不做）：北向资金净额 2024-08 起停发"),
    _planned_field("margin_balance", "个股融资余额", CATEGORY_FLOW, "money", "yuan", "P2：现有 margin_trade_daily 只有市场级"),
    _planned_field("pe_static", "静态市盈率", CATEGORY_VALUATION, "number", "multiple", "P2：数据源未覆盖"),
    _planned_field("pe_forward", "动态市盈率", CATEGORY_VALUATION, "number", "multiple", "P2：数据源未覆盖"),
    _planned_field("dividend_yield", "股息率", CATEGORY_VALUATION, "ratio", "ratio", "P2：需分红数据，随除权日历补"),
    _planned_field("holder_count", "股东户数", CATEGORY_ATTRIBUTE, "int", "count", "P2：无数据源"),
    _planned_field("forecast_type", "业绩预告类型", CATEGORY_ATTRIBUTE, "string", "text", "P2：无公告数据源"),
    _planned_field("lhb_seat_alias", "龙虎榜席位别名", CATEGORY_ATTRIBUTE, "string", "text", "P2：已有 lhb_seat_alias 表，待接入字段目录"),
    _planned_field("sector_change_rank_pct", "所属板块涨幅全市场分位", CATEGORY_SECTOR, "ratio", "ratio", "P2：读侧现算"),
    _planned_field("region", "地域", CATEGORY_ATTRIBUTE, "string", "text", "P2：已有 stock_theme.region，待接入", groupable=True),
    _planned_field("st_reason", "ST 原因", CATEGORY_ATTRIBUTE, "string", "text", "P2：无结构化来源"),
    _planned_field("delist_date", "退市日", CATEGORY_ATTRIBUTE, "string", "date", "P2：无列，未建"),
)
PLANNED_FIELD_BY_NAME: Final[dict[str, FieldSpec]] = {
    spec.name: spec for spec in P2_PLANNED_FIELD_SPECS
}


FIELD_SPECS: Final[tuple[FieldSpec, ...]] = (
    P0_FIELD_SPECS
    + INDICATOR_FIELD_SPECS
    + LHB_FIELD_SPECS
    + LIMIT_UP_HISTORY_FIELD_SPECS
)

#: 字段名 → 描述符。DSL 校验与读适配都从这里取，禁止另外硬编码字段名。
FIELD_BY_NAME: Final[dict[str, FieldSpec]] = {spec.name: spec for spec in FIELD_SPECS}

P0_FIELD_NAMES: Final[frozenset[str]] = frozenset(spec.name for spec in P0_FIELD_SPECS)
INDICATOR_FIELD_NAMES: Final[frozenset[str]] = frozenset(spec.name for spec in INDICATOR_FIELD_SPECS)
LHB_FIELD_NAMES: Final[frozenset[str]] = frozenset(spec.name for spec in LHB_FIELD_SPECS)
LIMIT_UP_HISTORY_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    spec.name for spec in LIMIT_UP_HISTORY_FIELD_SPECS
)

#: 窗口型 P1 字段：`items[].indicators` 与展示空值提示共用同一判定。
WINDOW_FIELD_NAMES: Final[frozenset[str]] = INDICATOR_FIELD_NAMES | LHB_FIELD_NAMES

#: 基础展示字段（item 一定有），调用方再按 `include` 追加。
IDENTITY_FIELDS: Final[tuple[str, ...]] = ("code", "name", "board", "is_st")

#: 可参数化指标的族前缀：`ma300` 这类未登记的窗口要报越界而不是「字段不存在」。
_WINDOW_FIELD: Final = re.compile(
    r"^(?P<base>ma|ema|vol_ma|vol_mult|change_pct|up_from_low|drawdown_from_high"
    r"|box_high|box_low|box_amp|box_days)_?(?P<n>\d+)(?P<suffix>d?)$"
)


def _family_of(spec: IndicatorSpec) -> str:
    """`vol_mult_20` → `vol_mult`，`change_pct_20d` → `change_pct`。"""
    return re.sub(r"_?\d+d?$", "", spec.id)


#: 每个指标族已物化的窗口（错误信息里列给 agent，别让它猜）。
_FAMILY_WINDOWS: dict[str, list[int]] = {}
for _indicator in INDICATOR_SPECS:
    if _indicator.window is None:  # 截面排名没有窗口
        continue
    _FAMILY_WINDOWS.setdefault(_family_of(_indicator), []).append(_indicator.window)
for _windows in _FAMILY_WINDOWS.values():
    _windows.sort()


def resolve_field(name: str) -> FieldSpec | None:
    """字段解析：已登记 → 描述符；窗口越界/未物化 → 明确报错。

    返回 None 表示「这个名字不合法」；调用方（DSL）再报 `screen.invalid_field`。
    这样 `ma300` 的错误信息能指出是窗口越界、`ma250` 能指出哪些窗口已物化，
    而不是让 agent 去猜字段名拼错。
    """
    spec = FIELD_BY_NAME.get(name)
    if spec is not None:
        return spec
    planned = PLANNED_FIELD_BY_NAME.get(name)
    if planned is not None:
        raise InvalidArgument(
            f"字段 {name} 属于 P2 计划/暂不做字段（available=false），当前不可查询；"
            "请用 screen_fields(phase=\"P1\") 或 P0 目录里可用的字段",
            code="screen.field_unavailable",
            detail={
                "field": name,
                "phase": "P2",
                "available": False,
                "reason": planned.unavailable_reason,
            },
        )
    matched = _WINDOW_FIELD.match(name)
    if matched is not None:
        window = int(matched.group("n"))
        if window < 1 or window > MAX_WINDOW:
            raise InvalidArgument(
                f"指标窗口越界：{name} 的窗口 {window} 不在 1..{MAX_WINDOW}",
                code="indicator.window_out_of_range",
                detail={"field": name, "window": window, "max_window": MAX_WINDOW},
            )
        family = matched.group("base")
        available = _FAMILY_WINDOWS.get(family, [])
        if available:
            raise InvalidArgument(
                f"指标 {family} 只物化了窗口 {available}，没有 {window}；"
                f"需要新窗口请到 analysis/domain/indicators.py 的注册表加一行配置",
                code="indicator.window_not_registered",
                detail={"field": name, "family": family, "available_windows": available},
            )
    return None


if len(P0_FIELD_SPECS) != 46:  # P0 契约：46 项，多一个少一个都要在这里显式改
    raise RuntimeError(f"P0 字段目录应为 46 项，实际 {len(P0_FIELD_SPECS)}")
if len({spec.name for spec in FIELD_SPECS}) != len(FIELD_SPECS):
    raise RuntimeError("字段目录存在重名（P0 与 P1 冲突）")
