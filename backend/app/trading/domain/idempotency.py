"""下单幂等键的并发冲突信号（数据一致性 P2-3）。

`oms_order.idempotency_key` 唯一（`uq_oms_order_idempotency_key`，
迁移 `20261119_19627702d860_trading_oms_tables`）。`place_order` 先
`find_order_by_idempotency` 预检、到 `add_order` 才 INSERT：预检与 INSERT 之间
有并发窗口，两个同键请求都能过预检，后到者撞唯一约束。

repository 捕获后抛本异常（**抛出前已回滚当前事务**，冻结/审计等未提交副作用
一并撤销），application 再回读已存在订单，返回与原单同一语义的 200
（`duplicate=true`），而不是冒成 500。

刻意不继承 `DomainError`：这不是拒单，不该写 `trading.order_rejected` 事件 /
rejected 审计——它是重复提交的成功回放（同串行命中预检的分支）。
"""
from __future__ import annotations

#: 唯一约束名（alembic `20261119_19627702d860_trading_oms_tables` 建）。repository
#: 判 `IntegrityError` 时逐字匹配；改名要同时改迁移与这里。
ORDER_IDEMPOTENCY_INDEX = "uq_oms_order_idempotency_key"


class DuplicateOrderIdempotencyError(Exception):
    """并发同键下单撞到 `uq_oms_order_idempotency_key`。

    repository 在抛出前已经回滚当前事务；调用方只负责回读原单并返回同一响应。
    """
