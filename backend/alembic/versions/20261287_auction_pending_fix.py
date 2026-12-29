"""回填 `oms_order.auction_pending`：终态委托不再保留竞价池标记（Orca 跟踪项 107）。

为什么：撤单（`orders.cancel_order`）、日终废单（`orders.expire_open_orders`）、
账户收口撤单（`liquidation._cancel_open_orders`）与归档作废
（`matching.terminate_archived_order`）过去只写 `status` + 时间戳，不清
`auction_pending`，而 `save_order` 原样回写该列 → 终态行永久
`auction_pending=true`。后果两条：回执自相矛盾（`status=cancelled` 却
`auction_pending=true`，agent 读到「已撤但还在竞价池」），部分索引
`ix_oms_order_auction_pending` 持续收终态行、选择性只降不升。
应用侧已改为「进终态一律走 `Order.enter_terminal`」（不变式
`auction_pending=true ⇒ status ∈ {submitted, partial}`），本迁移只清历史存量，不改 schema。

口径：`status NOT IN ('submitted','partial')` 即「不在途」，等价于
`OrderStatus.is_terminal` 的 filled / cancelled / expired（今天没有第四种终态，
也不会有 `rejected`——拒单不入队，见 `docs/trading-engine.md`）。写反方向不成立：
在途行的 `true` 是业务状态（等 09:25 结算），一条都不能碰。

代价与分批：列 `boolean NOT NULL DEFAULT false`，`WHERE auction_pending` 让重复执行
命中 0 行（天然幂等）；污染面受竞价功能上线日约束——`auction_pending` 列与竞价窗口
下单是迁移 `20261279`（2026-12-09）才有的，且每轮 matcher（盘中约 3 秒）都会用
`clear_auction_pending` 把当日在途竞价单清零，所以只有「竞价窗口下单后、09:30 兜底
之前就走到终态」的单会留下污染（09:15–09:20 / 09:25–09:30 的撤单、以及撮合进程全天
停摆时的日终废单/收口撤单）。按项目当前账户与竞价窗口撤单量推演是**个位数到两位数**
行，一条 UPDATE 即可，不分批、不 `CONCURRENTLY`。

Revision ID: 20261287_auction_pending_fix
Revises: 20261286_box_breakout_subs
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261287_auction_pending_fix"
down_revision: str | None = "20261286_box_breakout_subs"
branch_labels: str | None = None
depends_on: str | None = None

#: 只动不在途的行；在途行的 true 是「等 09:25 结算」的业务状态。
_BACKFILL = """
UPDATE oms_order
   SET auction_pending = false
 WHERE auction_pending
   AND status NOT IN ('submitted', 'partial')
"""


def backfill_terminal_auction_pending(conn: sa.Connection) -> int:
    """清掉终态行的竞价池标记，返回本次更新行数（重复执行为 0）。"""
    return int(conn.execute(sa.text(_BACKFILL)).rowcount or 0)


def upgrade() -> None:
    backfill_terminal_auction_pending(op.get_bind())


def downgrade() -> None:
    # 纯数据修正（列与索引都没动），方向不可逆：清完之后无法区分「迁移改过的行」
    # 与「本来就该是 false 的行」，反向置 true 会凭空造出一批竞价待结算单，
    # 让 09:25 结算去撮合早已终态的委托。降级保持 no-op（不回滚数据、不破坏表）。
    pass
