"""交易账务只读对账：库内 CHECK 管不了的单行/跨行不变量（数据一致性 P2-6）。

**为什么需要脚本**：`20261297_trading_checks` 的 DB CHECK 只能约束单行（金额非负、
数量关系、`amount = round(price×qty,2)`、费用合计、枚举）。下面这些不变量要么跨行
（冻结总额 = Σ在途买单剩余冻结、持仓冻结 = Σ在途卖单剩余量、委托累计成交 = 成交明细
按改单链汇总），要么与历史口径有关（现金 = 期初 + 流水、最新流水余额 = 现金、可取
现金口径），DB CHECK 表达不了，只能做对账查询。

**只读**：全部是 SELECT，不写库、不自动修数据；发现违例打印明细并以退出码 1 结束，
供运维/自检排查。与 `scripts/reconcile_capital_pool.py` 分工：本金池不变量已有
`selfcheck.capital_pool` 探针与那个可 `--apply` 的脚本，这里不重复。

用法（在 backend/ 下）：

    python -m scripts.reconcile_trading_invariants            # 人类可读
    python -m scripts.reconcile_trading_invariants --json     # 机器可读

口径与取舍：

- `cash_vs_ledger`：只看**未归档**账户，`cash = initial_capital + Σ(delta_cash)`，
  但 **排除 `capital_in` / `capital_out`**——本金池上线后分配/转出/退款会同时改
  `initial_capital` 并落这两类流水，全量求和会重复计入；归档账户退款时
  `initial_capital` 清零且写 `capital_out`，不适用该式，由 `latest_ledger_balance_vs_cash`
  覆盖。`docs/account-ledger.md` §五的原始公式未区分这两类流水，这里按现行代码口径
  修正（见 `docs/data-model.md` P2-6 小节）。
- `frozen_cash_vs_open_buy_orders`：在途买单剩余冻结按 `buy_frozen_remaining` 同口径
  `round(price*(qty-filled_qty) + est_fee*(qty-filled_qty)/qty, 2)` 汇总。
- `position_frozen_vs_open_sell_orders`：按 `(account_id, code)` 对比持仓 `frozen_qty`
  与在途卖单 `Σ(qty - filled_qty)`，两边都可能缺行（FULL OUTER JOIN）。
- `latest_ledger_balance_vs_cash`：有流水的账户，最后一条（id 最大）`balance_after`
  必须等于当前 `cash`。买卖一笔成交会写两条流水且共用最终 `balance_after`，所以只比
  最新一条，不逐条滚算。
- `order_filled_vs_trades`：改单（`replaces_order_id` 链）下新单继承旧单累计成交量、
  成交明细仍挂旧单；按「祖先链」汇总成交明细，再与每张订单的 `filled_qty` /
  `filled_amount` 对比。递归带 path 防环。
- `withdrawable_vs_cash`：个人账户 `withdrawable_cash = cash - frozen_cash`；比赛账户
  恒为 0。**只做观察不落 CHECK**：满仓买单部分成交时首笔最低佣金与 est_fee 等比解冻
  之差会产生合法的 `frozen_cash > cash`（`withdrawable_cash` 为负）中间态，不是违例；
  该查询只校验派生列与 `cash - frozen_cash` 口径一致。
- `preflight_*`：把 `20261297_trading_checks` 的单行 CHECK 谓词做成只读预检，迁移前
  先跑一遍能提前看到会挡住升级的存量脏行；迁移后正常应恒为空。`capital_account` 的
  预检只含 `cash` / `frozen_cash` 非负（不检查 `withdrawable_cash` 与 `frozen <= cash`）。
  注：`oms_trade.amount = round(price*qty,2)` 的 CHECK 用落库后的 `price`（列宽
  `Numeric(10,3)`，最多 3 位小数）重算；写入前价格必须 ≤3 位小数（A 股成交价 2 位），
  否则列精度截断后可能与 Python 侧 `money(amount)` 不一致。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


@dataclass(frozen=True, slots=True)
class ReconQuery:
    name: str
    description: str
    sql: str


CROSS_ROW_QUERIES: tuple[ReconQuery, ...] = (
    ReconQuery(
        name="cash_vs_ledger",
        description=(
            "未归档账户 cash = initial_capital + Σ(非资本类流水 delta_cash)"
            "（排除 capital_in/capital_out，避免与 initial_capital 重复计入）"
        ),
        sql="""
        SELECT ca.id::text AS account_id,
               ca.initial_capital::text AS initial_capital,
               ca.cash::text AS actual_cash,
               (ca.initial_capital + COALESCE((
                   SELECT SUM(l.delta_cash)
                     FROM oms_ledger l
                    WHERE l.account_id = ca.id
                      AND l.type NOT IN ('capital_in', 'capital_out')
               ), 0))::text AS expected_cash
          FROM capital_account ca
         WHERE ca.archived_at IS NULL
           AND ca.cash <> ca.initial_capital + COALESCE((
                   SELECT SUM(l.delta_cash)
                     FROM oms_ledger l
                    WHERE l.account_id = ca.id
                      AND l.type NOT IN ('capital_in', 'capital_out')
               ), 0)
         ORDER BY ca.id
        """,
    ),
    ReconQuery(
        name="frozen_cash_vs_open_buy_orders",
        description="账户 frozen_cash = Σ 在途买单剩余冻结（望远镜法同口径）",
        sql="""
        WITH expected AS (
            SELECT o.account_id,
                   SUM(round(
                       o.price * (o.qty - o.filled_qty)
                       + o.est_fee * (o.qty - o.filled_qty) / o.qty,
                       2
                   )) AS expected_frozen
              FROM oms_order o
             WHERE o.side = 'buy'
               AND o.status IN ('submitted', 'partial')
               AND o.filled_qty < o.qty
               AND o.qty > 0
             GROUP BY o.account_id
        )
        SELECT ca.id::text AS account_id,
               ca.frozen_cash::text AS actual_frozen,
               COALESCE(e.expected_frozen, 0)::text AS expected_frozen
          FROM capital_account ca
          LEFT JOIN expected e ON e.account_id = ca.id
         WHERE ca.frozen_cash <> COALESCE(e.expected_frozen, 0)
         ORDER BY ca.id
        """,
    ),
    ReconQuery(
        name="position_frozen_vs_open_sell_orders",
        description="持仓 frozen_qty = Σ 同账户同票在途卖单剩余量",
        sql="""
        WITH expected AS (
            SELECT o.account_id,
                   o.code,
                   SUM(o.qty - o.filled_qty) AS expected_frozen
              FROM oms_order o
             WHERE o.side = 'sell'
               AND o.status IN ('submitted', 'partial')
               AND o.filled_qty < o.qty
             GROUP BY o.account_id, o.code
        )
        SELECT COALESCE(p.account_id, e.account_id)::text AS account_id,
               COALESCE(p.code, e.code) AS code,
               COALESCE(p.frozen_qty, 0)::text AS actual_frozen,
               COALESCE(e.expected_frozen, 0)::text AS expected_frozen
          FROM (
                SELECT account_id, code, frozen_qty
                  FROM oms_position
          ) p
          FULL OUTER JOIN expected e
            ON e.account_id = p.account_id AND e.code = p.code
         WHERE COALESCE(p.frozen_qty, 0) <> COALESCE(e.expected_frozen, 0)
         ORDER BY 1, 2
        """,
    ),
    ReconQuery(
        name="latest_ledger_balance_vs_cash",
        description="有流水的账户：最新一条流水的 balance_after 必须等于当前 cash",
        sql="""
        SELECT ca.id::text AS account_id,
               ca.cash::text AS actual_cash,
               l.id AS last_ledger_id,
               l.balance_after::text AS last_balance_after
          FROM capital_account ca
          JOIN LATERAL (
                SELECT id, balance_after
                  FROM oms_ledger
                 WHERE account_id = ca.id
                 ORDER BY id DESC
                 LIMIT 1
          ) l ON true
         WHERE l.balance_after <> ca.cash
         ORDER BY ca.id
        """,
    ),
    ReconQuery(
        name="order_filled_vs_trades",
        description=(
            "委托累计成交量/额 = 改单祖先链上全部成交明细之和（成交仍挂旧单）"
        ),
        sql="""
        WITH RECURSIVE chain AS (
            SELECT o.id AS order_id, o.id AS ancestor_id, ARRAY[o.id] AS path
              FROM oms_order o
            UNION ALL
            SELECT c.order_id,
                   o.replaces_order_id,
                   c.path || o.replaces_order_id
              FROM chain c
              JOIN oms_order o ON o.id = c.ancestor_id
             WHERE o.replaces_order_id IS NOT NULL
               AND NOT (o.replaces_order_id = ANY(c.path))
        ), trade_totals AS (
            SELECT t.order_id,
                   SUM(t.qty) AS qty,
                   SUM(t.amount) AS amount
              FROM oms_trade t
             GROUP BY t.order_id
        ), actual AS (
            SELECT o.id AS order_id,
                   o.filled_qty,
                   o.filled_amount,
                   COALESCE(SUM(tt.qty), 0) AS trade_qty,
                   COALESCE(SUM(tt.amount), 0) AS trade_amount
              FROM oms_order o
              LEFT JOIN chain c ON c.order_id = o.id
              LEFT JOIN trade_totals tt ON tt.order_id = c.ancestor_id
             GROUP BY o.id, o.filled_qty, o.filled_amount
        )
        SELECT order_id::text AS order_id,
               filled_qty,
               filled_amount::text AS filled_amount,
               trade_qty,
               trade_amount::text AS trade_amount
          FROM actual
         WHERE filled_qty <> trade_qty
            OR filled_amount <> trade_amount
         ORDER BY order_id
        """,
    ),
    ReconQuery(
        name="withdrawable_vs_cash",
        description=(
            "个人账户 withdrawable_cash = cash - frozen_cash；比赛账户恒为 0"
        ),
        sql="""
        SELECT ca.id::text AS account_id,
               ca.contest_id,
               ca.cash::text AS cash,
               ca.frozen_cash::text AS frozen_cash,
               ca.withdrawable_cash::text AS withdrawable_cash
          FROM capital_account ca
         WHERE (ca.contest_id IS NOT NULL AND ca.withdrawable_cash <> 0)
            OR (ca.contest_id IS NULL
                AND ca.withdrawable_cash <> ca.cash - ca.frozen_cash)
         ORDER BY ca.id
        """,
    ),
)

# 与迁移 `20261297_trading_checks` 的单行 CHECK 谓词保持同口径：升级前预检存量脏行。
# 共 30 条 CHECK（`capital_account` 只有 cash/frozen_cash 非负两条）。
PREFLIGHT_QUERIES: tuple[ReconQuery, ...] = (
    ReconQuery(
        name="preflight_capital_account",
        description="capital_account 违反 CHECK（cash/frozen_cash 非负）",
        sql="""
        SELECT id::text AS account_id,
               cash, frozen_cash, withdrawable_cash
          FROM capital_account
         WHERE NOT (
               cash >= 0
               AND frozen_cash >= 0
         )
         ORDER BY id
        """,
    ),
    ReconQuery(
        name="preflight_oms_position",
        description="oms_position 违反 CHECK（数量非负、可卖 ≤ 总量、冻结 ≤ 可卖）",
        sql="""
        SELECT id::text AS position_id,
               account_id::text AS account_id,
               code, qty_total, qty_available, frozen_qty
          FROM oms_position
         WHERE NOT (
               qty_total >= 0
               AND qty_available >= 0
               AND frozen_qty >= 0
               AND qty_available <= qty_total
               AND frozen_qty <= qty_available
         )
         ORDER BY id
        """,
    ),
    ReconQuery(
        name="preflight_oms_order",
        description="oms_order 违反 CHECK（正数量/价格、成交累计、枚举）",
        sql="""
        SELECT id::text AS order_id,
               account_id::text AS account_id,
               side, status, price, qty, filled_qty, filled_amount, est_fee
          FROM oms_order
         WHERE NOT (
               qty > 0
               AND price > 0
               AND filled_qty >= 0
               AND filled_qty <= qty
               AND filled_amount >= 0
               AND est_fee >= 0
               AND side IN ('buy', 'sell')
               AND status IN ('submitted', 'partial', 'filled', 'cancelled', 'expired')
         )
         ORDER BY id
        """,
    ),
    ReconQuery(
        name="preflight_oms_trade",
        description="oms_trade 违反 CHECK（金额=round(价格×数量,2)、费用合计、枚举）",
        sql="""
        SELECT id::text AS trade_id,
               order_id,
               account_id::text AS account_id,
               side, match_type, price, qty, amount, fee,
               commission, stamp_tax, transfer_fee
          FROM oms_trade
         WHERE NOT (
               qty > 0
               AND price > 0
               AND amount = round(price * qty, 2)
               AND commission >= 0
               AND stamp_tax >= 0
               AND transfer_fee >= 0
               AND fee = commission + stamp_tax + transfer_fee
               AND side IN ('buy', 'sell')
               AND match_type IN ('continuous', 'open_auction')
         )
         ORDER BY id
        """,
    ),
    ReconQuery(
        name="preflight_event_delivery",
        description="event_delivery 违反 CHECK（状态/方式枚举、重试计数）",
        sql="""
        SELECT id::text AS delivery_id,
               event_id, consumer_kind, consumer_id, mode, status,
               attempts, max_attempts
          FROM event_delivery
         WHERE NOT (
               status IN ('delivered', 'claimed', 'consumed', 'acked', 'skipped', 'failed')
               AND mode IN ('subscription', 'targeted', 'broadcast', 'replay', 'manual')
               AND attempts >= 0
               AND max_attempts > 0
         )
         ORDER BY id
        """,
    ),
    ReconQuery(
        name="preflight_user_capital",
        description="user_capital 违反 CHECK（本金池金额非负）",
        sql="""
        SELECT id::text AS pool_id,
               principal_id::text AS principal_id,
               total_capital, available_capital
          FROM user_capital
         WHERE NOT (total_capital >= 0 AND available_capital >= 0)
         ORDER BY id
        """,
    ),
)

QUERIES: tuple[ReconQuery, ...] = CROSS_ROW_QUERIES + PREFLIGHT_QUERIES


async def run_reconciliation(session: Any) -> list[dict[str, Any]]:
    """逐条执行只读查询，返回 `[{"query": name, "row": {...}}, ...]`。"""
    findings: list[dict[str, Any]] = []
    for query in QUERIES:
        result = await session.execute(_text(query.sql))
        for row in result.mappings().all():
            findings.append({"query": query.name, "row": dict(row)})
    return findings


def format_findings(findings: list[dict[str, Any]]) -> str:
    lines = [
        f"交易对账（只读）：{len(QUERIES)} 条查询，发现 {len(findings)} 条违例"
    ]
    if not findings:
        lines.append("全部通过。")
        return "\n".join(lines)
    by_query: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        by_query.setdefault(finding["query"], []).append(finding["row"])
    descriptions = {query.name: query.description for query in QUERIES}
    for name, rows in by_query.items():
        lines.append("")
        lines.append(f"[{name}] {descriptions.get(name, '')} — {len(rows)} 条")
        for row in rows:
            lines.append(
                "  "
                + json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
            )
    return "\n".join(lines)


def _text(sql: str) -> Any:
    from sqlalchemy import text

    return text(sql)


async def _main(*, as_json: bool) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.config import settings

    engine = create_async_engine(settings.database_url, future=True)
    try:
        async with engine.connect() as conn:
            findings = await run_reconciliation(conn)
        if as_json:
            print(json.dumps(findings, ensure_ascii=False, sort_keys=True, default=str))
        else:
            print(format_findings(findings))
        return 1 if findings else 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="交易账务只读对账（跨行不变量 + CHECK 迁移预检）"
    )
    parser.add_argument(
        "--json", action="store_true", help="输出 JSON（默认人类可读）"
    )
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(_main(as_json=args.json))


if __name__ == "__main__":
    raise SystemExit(main())
