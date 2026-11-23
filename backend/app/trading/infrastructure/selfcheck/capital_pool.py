"""本金池一致性探针：账户初始资金合计 vs `user_capital` 已扣金额。

与 `data_health` 的表新鲜度分开：这是**账务一致性**，不是采集时效。
判据与 `scripts/reconcile_capital_pool.py` 同口径（池是用户级；agent 名下账户
按 `owner_user_id` 归属到用户 principal；无归属账户只计数不判 warn）：

- `expected_used = Σ 未归档账户 initial_capital`（归属到用户 principal）
- `actual_used  = total_capital - available_capital`
- 有池的用户对不上、或有账户却没有池记录 → `warn`，detail 列出 principal_id 与差额；
- 全部一致 → `ok`。

只读两句 SQL，写操作由一次性脚本 `scripts/reconcile_capital_pool.py --apply` 完成。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.trading.domain.selfcheck import CheckResult, CheckStatus

CAPITAL_POOL_TIMEOUT_SECONDS = 5.0

# 用户 principal + 名下账户初始资金合计 + 池已扣（无池为 NULL）。
# 归属口径与 `TradingRepository.resolve_user_principal` 一致。
CAPITAL_POOL_SQL = """
SELECT owners.owner_principal,
       owners.expected_used,
       uc.total_capital - uc.available_capital AS actual_used
FROM (
    SELECT COALESCE(ua.principal_id, CASE WHEN p.kind = 'user' THEN p.id END)
               AS owner_principal,
           SUM(ca.initial_capital) AS expected_used
    FROM capital_account ca
    JOIN principal p ON p.id = ca.principal_id
    LEFT JOIN agent a ON a.principal_id = ca.principal_id
    LEFT JOIN user_account ua ON ua.id = a.owner_user_id
    WHERE ca.archived_at IS NULL
    GROUP BY COALESCE(ua.principal_id, CASE WHEN p.kind = 'user' THEN p.id END)
) owners
LEFT JOIN user_capital uc ON uc.principal_id = owners.owner_principal
ORDER BY owners.owner_principal NULLS LAST
"""


def evaluate_capital_pool(
    rows: Sequence[tuple[int | None, Decimal | None, Decimal | None]],
) -> tuple[CheckStatus, str, dict[str, Any]]:
    """按每个用户 principal 的 (账户合计, 池已扣) 给结论。

    `owner_principal is None` 是无归属 agent 账户：只计数，不进 warn（平台 agent
    的资金来源需 owner 确认，见 `scripts/reconcile_capital_pool.py` 头注释）。
    """
    mismatches: list[dict[str, Any]] = []
    unattributed_accounts = 0
    for owner_principal, expected_used, actual_used in rows:
        if owner_principal is None:
            if expected_used:
                unattributed_accounts += 1
            continue
        expected = Decimal(expected_used or 0)
        if actual_used is None:
            mismatches.append(
                {
                    "principal_id": int(owner_principal),
                    "expected_used": str(expected),
                    "actual_used": None,
                    "diff": str(expected),
                    "reason": "missing_pool",
                }
            )
            continue
        actual = Decimal(actual_used)
        if expected != actual:
            mismatches.append(
                {
                    "principal_id": int(owner_principal),
                    "expected_used": str(expected),
                    "actual_used": str(actual),
                    "diff": str(expected - actual),
                    "reason": "mismatch",
                }
            )

    metrics: dict[str, Any] = {
        "principals_checked": sum(1 for row in rows if row[0] is not None),
        "mismatches": mismatches,
        "unattributed_principals": unattributed_accounts,
    }
    if not mismatches:
        return "ok", f"{metrics['principals_checked']} 个用户本金池与账户合计一致", metrics

    parts = []
    for item in mismatches:
        if item["reason"] == "missing_pool":
            parts.append(f"principal {item['principal_id']} 有账户无池记录（账户合计 {item['expected_used']}）")
        else:
            parts.append(
                f"principal {item['principal_id']} 差额 {item['diff']}"
                f"（账户合计 {item['expected_used']}，池已扣 {item['actual_used']}）"
            )
    return "warn", "本金池与账户不一致：" + "；".join(parts), metrics


class CapitalPoolSelfCheck:
    """查询抛异常 → fail；存在不一致 → warn；全部一致 → ok。"""

    name = "capital_pool"
    label = "本金池"

    def __init__(
        self,
        *,
        session_factory: Callable[
            [], AbstractAsyncContextManager[AsyncSession]
        ] = session_scope,
        timeout_seconds: float = CAPITAL_POOL_TIMEOUT_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._timeout = timeout_seconds

    async def run(self) -> CheckResult:
        try:
            async with asyncio.timeout(self._timeout):
                async with self._session_factory() as session:
                    rows = (await session.execute(text(CAPITAL_POOL_SQL))).all()
        except Exception as exc:  # noqa: BLE001 - 查询失败归到「本金池不可读」，只留类型名
            return CheckResult(
                name=self.name,
                label=self.label,
                status="fail",
                detail=f"本金池对账查询失败（{type(exc).__name__}）",
            )

        status, detail, metrics = evaluate_capital_pool(
            [(row[0], row[1], row[2]) for row in rows]
        )
        return CheckResult(
            name=self.name,
            label=self.label,
            status=status,
            detail=detail,
            metrics=metrics,
        )
