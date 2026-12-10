"""`sector_daily` 派生列的纯函数口径（rank_pct / share_delta）。

写路径 `SqlSyncRepository.refresh_sector_daily_metrics` 与历史回填脚本
`scripts.backfill_sector_daily_metrics` 共用这里，避免同名列出现两套算法。
`crowd` 不在此重复实现：直接复用
`app.marketdata.application.sector_flow_local.share_crowd`（前 5 个已收盘交易日、
不含当天、不足 5 个给 None）。读侧历史交易日已改为直接读列，仅在当天列未刷新
（NULL）时用同一口径现算回落，因此这里的公式必须与读侧回落路径保持一致。
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal

#: `share` / `share_delta` / `rank_pct` 落库精度，与 `RATIO = Numeric(7,4)` 对齐。
SHARE_QUANT = Decimal("0.0001")


def rank_pct_series(
    shares: Mapping[str, Decimal | None],
    *,
    total_boards: int | None = None,
    tie_breakers: Mapping[str, Decimal | None] | None = None,
) -> dict[str, Decimal]:
    """当日 share 的同 kind 横截面归一化名次，公式与读侧回落路径一致。

    读侧 `sector_board_rows` 历史交易日直接读本列；只有当天盘中列未刷新时才按
    `share desc → amount desc → board_code asc` 排序现算
    `rank_pct = round(1 - index / (total - 1), 4)`（index 从 0 起，`total <= 1` 时 1.0）。
    写路径与读侧回落共用同一 tie-break：先比未舍入的 `amount` 降序（`share = amount/total`，
    amount 比 4 位小数的 share 精确，且不会改变任何非并列板块的名次），再比
    `board_code` 升序。并列板块在写库与读侧回落之间逐板块一致。

    `total_boards` 是横截面板块总数：读侧会把 `sector_meta` 里当日无快照的板块追加到
    末尾并计入分母，调用方应传「当日有行的板块 ∪ 同 kind 板块清单」的并集大小。
    缺省用 `len(shares)`。
    """
    ties = tie_breakers or {}
    ordered = sorted(
        shares.items(),
        key=lambda item: (
            item[1] is None,
            -(item[1] or Decimal(0)),
            -(ties.get(item[0]) or Decimal(0)),
            item[0],
        ),
    )
    total = max(total_boards if total_boards is not None else len(ordered), len(ordered))
    if total <= 1:
        return {code: Decimal("1.0000") for code, _ in ordered}
    return {
        code: Decimal(str(round(1 - index / (total - 1), 4)))
        for index, (code, _) in enumerate(ordered)
    }


def share_delta(
    share: Decimal | None,
    previous_share: Decimal | None,
) -> Decimal | None:
    """当日 share − 上一交易日 share（环比变化量）。

    - 「上一交易日」由交易日历给出（`previous_trading_day`），不是「库里上一个有行的日期」，
      所以整日缺失时不会跨日偷算；
    - 任一侧缺失（新股/新板块、上一交易日未采集、停牌无快照）返回 None，不补 0。
    """
    if share is None or previous_share is None:
        return None
    return (Decimal(str(share)) - Decimal(str(previous_share))).quantize(
        SHARE_QUANT, rounding=ROUND_HALF_UP
    )
