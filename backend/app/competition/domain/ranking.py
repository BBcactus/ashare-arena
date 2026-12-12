"""赛事名次排序键：实时榜 / 冻结榜 / 结算发奖 / 每日快照共用一处（评审 P2-1）。

规则（主人拍板：二级指标 tie-break）：收益率降 → 净值（equity）降 → 入场（entry）
id 升；收益率缺失（无账户/无快照）恒排最后。

**精度与持久化列对齐**：`leaderboard_snapshot.return_pct` 是 `numeric(9,6)`、
`equity` 是 `numeric(18,4)`。排序键先量化到列精度，保证「写入时排名」与「读回
重排名」逐位一致——否则 15:10 快照按 6 位排名、结算读回被列宽截断后再排，
第一名奖金可能发给另一个人（评审 P2-1 的对抗构造）。
"""
from __future__ import annotations

from decimal import Decimal

#: 与 `leaderboard_snapshot.return_pct numeric(9,6)` 对齐（迁移 20261288）。
RANK_RETURN_STEP = Decimal("0.000001")
#: 与 `leaderboard_snapshot.equity numeric(18,4)` 对齐（迁移 20261288）。
RANK_EQUITY_STEP = Decimal("0.0001")


def contest_rank_key(
    *, return_pct: Decimal | None, equity: Decimal | None, seq: int
) -> tuple[bool, Decimal, Decimal, int]:
    """名次排序键，升序排列即得名次。

    - `return_pct is None`（账户/快照缺失）→ 恒排最后（审计 P1-03：不占名次）；
    - 收益率量化到列精度（6 位）后降序——量化在同一档的才叫「并列」；
    - 并列按净值量化到列精度（4 位）降序；
    - 再并列按 `seq`（入场 entry id）升序兜底，排序确定、可复现。

    `seq` 在实时榜取 entry id；每日快照重建（`_rank_by_return`）同样传 entry id——
    不再依赖排序稳定性和输入顺序（评审 P3-2：稳定性恰好保住 entries 顺序正是
    P2-04 的根因）。
    """
    if return_pct is None:
        return True, Decimal(0), Decimal(0), seq
    return (
        False,
        -return_pct.quantize(RANK_RETURN_STEP),
        -(equity if equity is not None else Decimal(0)).quantize(RANK_EQUITY_STEP),
        seq,
    )
