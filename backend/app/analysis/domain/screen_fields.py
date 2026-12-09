"""选股字段目录（P0 45 项）。

字段目录是选股引擎的**唯一事实来源**：REST / MCP 的 `screen_fields` 直接把它
序列化给 agent，`screen_dsl` 用它校验字段名、算子与值类型，`screen_repository`
按 `source` 决定去哪张表取数。新增字段先改这里，再改读适配——顺序不能反。

契约（docs/design/stock-screener-design.md §3）：
- `type` 决定值的解析与比较方式；
- `unit` 只用于展示与 agent 构造参数：ratio 一律小数（0.05 = 5%），
  multiple 是倍数（量比 2.34 / PE 18.5）；
- `ops` 由类型推出，不逐个手写，避免同一类型在不同字段上漂移；
- `board` 是**交易板块**（main/gem/star/bj，按代码前缀判定），不是
  `securities.board`（那一列是东财细分行业）。标签里的「板块」指交易板块，
  行业/概念走 `industry` / `concept` 字段。

P0 只登记 column 源；expr 源（ma/max/rank_pct…）属 S8，P0 的 DSL 校验会
以 `screen.expr.invalid` 拒绝，不会静默算错。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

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
        if self.multiple:
            params["multiple"] = True
        if self.enum:
            params["enum"] = list(self.enum)
        return {
            "name": self.name,
            "label": self.label,
            "category": self.category,
            "category_label": CATEGORY_LABELS.get(self.category, self.category),
            "type": self.type,
            "unit": self.unit,
            "ops": list(self.ops),
            "params": params,
            "source": {
                "kind": "column",
                "table": self.source_table,
                "column": self.source_column,
            },
            "phase": self.phase,
            "queryable": self.queryable,
            "sortable": self.sortable,
            "groupable": self.groupable,
            "description": self.description,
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
    )


#: P0 45 字段。顺序：行情 14 → 资金 8 → 估值 5 → 板块 5 → 属性/涨停 13。
FIELD_SPECS: Final[tuple[FieldSpec, ...]] = (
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

#: 字段名 → 描述符。DSL 校验与读适配都从这里取，禁止另外硬编码字段名。
FIELD_BY_NAME: Final[dict[str, FieldSpec]] = {spec.name: spec for spec in FIELD_SPECS}

#: 基础展示字段（item 一定有），调用方再按 `include` 追加。
IDENTITY_FIELDS: Final[tuple[str, ...]] = ("code", "name", "board", "is_st")

if len(FIELD_SPECS) != 45:  # P0 契约：45 项，多一个少一个都要在这里显式改
    raise RuntimeError(f"P0 字段目录应为 45 项，实际 {len(FIELD_SPECS)}")
