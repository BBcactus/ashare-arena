"""`AgentAccountRulesPort` 的 PostgreSQL 实现：只读 trading 域的账户规则列。

口径（同 `role_catalog.py`）：跨域只读走 `table()` 投影，**不 import trading 的 ORM
模型**，也不建 FK。`capital_account` / `agent_account_binding` 两张表的列由 S1 迁移
保证存在；account 规则的值语义（板块归一、空数组 = 不限）复用 trading 域的纯值对象
`AccountRules`，不在 identity 侧复制一份解释。

默认账户口径（设计 `docs/design/account-level-config.md` §6）：`is_default=true` 的
活跃绑定优先，没有默认就取 `list_bindings_by_agent` 顺序下的第一条活跃绑定
（`created_at DESC, id DESC`，与 trading 仓储同一排序）；**一条绑定都没有返回 `None`**，
由调用方回退 `agent.mandate` / role profile / settings，不在 adapter 里编默认 agent。

D3 起另有 `bound_account_rules`：同一份投影返回**全部**活跃绑定账户（默认户仍在
第一位），给「改 agent 主打法时逐户校验白名单」用——只校验默认户在多户下会误放/误拒。
"""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from sqlalchemy import column, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.ports import AccountRulesSnapshot
from app.trading.domain.account_rules import AccountRules, MandateLimits, normalize_allowed_boards

_ACCOUNTS = table(
    "capital_account",
    column("id"),
    column("max_position_pct"),
    column("max_gross_pct"),
    column("max_daily_loss_pct"),
    column("max_trades_per_day"),
    column("allowed_boards", JSONB),
    column("allowed_playbooks", JSONB),
    column("forbidden", JSONB),
    column("playbook_id"),
)
_BINDINGS = table(
    "agent_account_binding",
    column("id"),
    column("agent_id"),
    column("account_id"),
    column("is_default"),
    column("created_at"),
    column("revoked_at"),
)


def _decimal_or(value: Decimal | None, fallback: Decimal) -> Decimal:
    """S1 迁移前的旧行可能为 NULL：按缺省规则兜底，不把 NULL 当 0。"""
    return value if value is not None else fallback


def _snapshot_from_row(row) -> AccountRulesSnapshot:
    """`capital_account` 投影行 → 快照（默认户 / 全量绑定共用一份解释）。"""
    fallback = MandateLimits()
    limits = MandateLimits(
        max_position_pct=_decimal_or(row["max_position_pct"], fallback.max_position_pct),
        max_gross_pct=_decimal_or(row["max_gross_pct"], fallback.max_gross_pct),
        max_daily_loss_pct=_decimal_or(
            row["max_daily_loss_pct"], fallback.max_daily_loss_pct
        ),
        max_trades_per_day=(
            int(row["max_trades_per_day"])
            if row["max_trades_per_day"] is not None
            else fallback.max_trades_per_day
        ),
    )
    rules = AccountRules(
        mandate=limits,
        allowed_boards=normalize_allowed_boards(row["allowed_boards"]),
        allowed_playbooks=tuple(row["allowed_playbooks"] or ()),
        forbidden=tuple(row["forbidden"] or ()),
    )
    return AccountRulesSnapshot(
        account_id=row["id"],
        mandate={
            "max_position_pct": float(rules.mandate.max_position_pct),
            "max_gross_pct": float(rules.mandate.max_gross_pct),
            "max_daily_loss_pct": float(rules.mandate.max_daily_loss_pct),
            "max_trades_per_day": rules.mandate.max_trades_per_day,
        },
        allowed_boards=tuple(rules.board_values()),
        allowed_playbooks=rules.allowed_playbooks,
        forbidden=rules.forbidden,
        playbook_id=row["playbook_id"],
    )


class SqlAgentAccountRules:
    """`AgentAccountRulesPort` 的 PostgreSQL 实现（只读投影）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _bound_rows(self, agent_id: UUID) -> list:
        """绑定 → 账户投影，默认户排第一（口径见模块 docstring）。"""
        return (
            select(_ACCOUNTS)
            .select_from(
                _BINDINGS.join(_ACCOUNTS, _BINDINGS.c.account_id == _ACCOUNTS.c.id)
            )
            .where(
                _BINDINGS.c.agent_id == agent_id,
                _BINDINGS.c.revoked_at.is_(None),
            )
            .order_by(
                _BINDINGS.c.is_default.desc(),
                _BINDINGS.c.created_at.desc(),
                _BINDINGS.c.id.desc(),
            )
        )

    async def default_account_rules(self, agent_id: UUID) -> AccountRulesSnapshot | None:
        row = (
            await self.session.execute(self._bound_rows(agent_id).limit(1))
        ).mappings().first()
        if row is None:
            return None
        return _snapshot_from_row(row)

    async def bound_account_rules(self, agent_id: UUID) -> list[AccountRulesSnapshot]:
        rows = (await self.session.execute(self._bound_rows(agent_id))).mappings().all()
        return [_snapshot_from_row(row) for row in rows]

