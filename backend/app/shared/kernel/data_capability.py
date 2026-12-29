"""数据能力（DataCapability）：行情源路由的唯一键（P1 合一源注册表）。

为什么用独立枚举而不是端点 id / 方法名：
- 端点 id 是「后台治理单位」，同一个能力可能有多个端点（如 `quote` 与 `quote_snapshot`）；
- 方法名是 adapter 的实现细节，同一个能力在不同源上的方法集合可以不同；
- 能力才是「这份数据是什么」的稳定口径，路由、探活、降级都按它对上。

值是**稳定字符串**：会落 `market_source_capability.capability`、出现在 REST 返回与
审计 detail 里，改名等于改协议，只能新增不能重命名（tests 里锁了全量值）。
"""
from __future__ import annotations

from enum import StrEnum


class DataCapability(StrEnum):
    """一个行情源能提供的某类数据。成员名是代码口径，值是对外/落库口径。"""

    QUOTE = "quote"
    """单只 / 批量实时行情（get_quote / get_quotes）。"""

    INDEX_QUOTE = "index_quote"
    """指数实时批量报价（顶栏 / 行情页）。"""

    DEPTH = "depth"
    """五档盘口。东财适配器有 get_depth 但明确抛 DataUnavailable，不得声明此能力。"""

    KLINE_STOCK = "kline_stock"
    """个股日线。"""

    KLINE_INDEX = "kline_index"
    """单条指数日线。"""

    KLINE_INDEX_ALL = "kline_index_all"
    """全量指数分区日线（含北证 50 等冷门指数）。"""

    DAILY_KLINE = "daily_kline"
    """全市场当日日线截面（一次批量拉全市场）。"""

    DAILY_SNAPSHOT = "daily_snapshot"
    """收盘后全市场日线快照（逐日回补用）。"""

    MINUTE = "minute"
    """个股分时 / 5 分钟线。"""

    INDEX_MINUTE = "index_minute"
    """指数分时。"""

    AUCTION = "auction"
    """集合竞价快照（09:25 定盘后一天一条，落 `auction_daily`）。"""

    AUCTION_PROCESS = "auction_process"
    """集合竞价**过程**：09:15–09:25 逐帧虚拟匹配状态（落 `auction_frame`）。

    与 `AUCTION` 是两份数据：`AUCTION` 是一天一条的定盘快照，本能力是窗口内
    每 20 秒一帧的过程序列，判「有没有人抢、竞价是否收敛」用。
    """

    POOL_SNAPSHOT = "pool_snapshot"
    """涨停 / 炸板 / 跌停 / 强势股池。"""

    ZT_REASON = "zt_reason"
    """涨停原因。"""

    LHB = "lhb"
    """龙虎榜 + 席位明细。"""

    SECTOR_LIST = "sector_list"
    """板块列表 / 板块资金流榜。"""

    SECTOR_FLOW = "sector_flow"
    """板块资金流历史。"""

    SECTOR_MEMBERS = "sector_members"
    """板块成分股。"""

    STOCK_FLOW = "stock_flow"
    """个股资金流。"""

    RANKING = "ranking"
    """涨幅 / 换手等排行。"""

    SECURITY_MASTER = "security_master"
    """证券主数据（流通股本 / 上市日等）。"""

    STOCK_EXTRAS = "stock_extras"
    """个股详情附加字段（换手 / 量比 / 估值 / 市值 / 主力净流入 / 行业）。"""

    NEWS = "news"
    """资讯流。"""

    OVERSEAS_KLINE = "overseas_kline"
    """外盘指数日线。"""

    MARGIN = "margin"
    """两融余额。"""

    CALENDAR = "calendar"
    """交易日历。"""


__all__ = ["DataCapability"]
