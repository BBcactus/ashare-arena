"""`AgentPurgePort` 的 PostgreSQL 实现：只按表名/列名拼 SQL。

刻意不 import 任何域的 ORM：那会把 identity 与十几个域焊死，也让迁移顺序变成
import 顺序的隐式依赖。表不存在时这里不会在 import 期报错——SQL 在真正删除时
才会失败，而调用方只在已经确认过 `agent` 行存在之后才走到这里。

三个 `*_statements` 是纯函数：`SqlAgentPurge` 只是执行它们，测试可以拿同一批
statement 在 SQLite 上跑，断言"预设 role/playbook 不会被带走""audit/event 不动"。
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import (
    Delete,
    Select,
    column,
    delete,
    func,
    literal,
    or_,
    select,
    table,
    union,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.agent_purge.domain import (
    AGENT_KEYED_RUNTIME_TABLES,
    HISTORY_TABLES,
    OWNED_TABLES,
    PRINCIPAL_KEYED_TABLES,
    AgentExposure,
    AgentPurgeReport,
    history_owner_columns,
)

_AGENT = table("agent", column("id"))
# 每张清单表都声明可能用到的归属列：语句只引用其中一个，其它列不会出现在 SQL 里。
# `apikey` 按 `principal_id` 清；`agent_task` 按 `from_agent_id`/`to_agent_id`；
# 其余按 `agent_id`。
_TABLES = {
    name: table(
        name,
        column("agent_id"),
        column("principal_id"),
        column("from_agent_id"),
        column("to_agent_id"),
    )
    for name in (
        *HISTORY_TABLES,
        *OWNED_TABLES,
        *AGENT_KEYED_RUNTIME_TABLES,
        *PRINCIPAL_KEYED_TABLES,
    )
}

# 在途判定用到的交易域表（只读；仍然不 import 交易域 ORM）
_ACCOUNT = table("capital_account", column("id"), column("owner_agent_id"), column("principal_id"))
_BINDING = table(
    "agent_account_binding", column("agent_id"), column("account_id"), column("revoked_at")
)
_POSITION = table("oms_position", column("account_id"), column("qty_total"))
_ORDER = table("oms_order", column("agent_id"), column("status"))

# 非 `*_agent_id*` 列的 agent 引用（P2-4）：`target_kind='agent'` 且 `target_id` 是
# agent UUID 文本。`channel_binding` 是外部 IM 会话 ↔ 平台目标的路由绑定；
# `channel_link_code` 是 10 分钟有效的一次性配对码。都属运行时/临时状态：软删/硬删
# 两条路都清（指向已删/停用 agent 的绑定是死引用），不参与 `open_exposure` 在途判定
# （不是资产，单独一条绑定不拦删），DELETE 幂等。`delete` 按目标匹配，无需先锁。
_CHANNEL_BINDING = table(
    "channel_binding", column("target_kind"), column("target_id")
)
_CHANNEL_LINK_CODE = table(
    "channel_link_code", column("target_kind"), column("target_id")
)

# 未完成委托：`filled` / `cancelled` / `expired` 之外都算在途（状态机见 docs/trading-engine.md）
OPEN_ORDER_STATUSES: tuple[str, ...] = ("submitted", "partial")


def _history_condition(name: str, agent_id: UUID):
    """该历史表「属于这个 agent」的过滤条件（`agent_task` 是 from/to 任一命中）。"""
    columns = history_owner_columns(name)
    references = [_TABLES[name].c[column_name] for column_name in columns]
    if len(references) == 1:
        return references[0] == agent_id
    return or_(*[reference == agent_id for reference in references])


def inspect_statement(agent_id: UUID) -> Select[tuple[str, int]]:
    """每张历史表一行计数，`UNION ALL` 一次往返拿全。"""
    parts = [
        select(literal(name).label("table_name"), func.count().label("rows"))
        .select_from(_TABLES[name])
        .where(_history_condition(name, agent_id))
        for name in HISTORY_TABLES
    ]
    return union_all(*parts)


def agent_target_delete_statements(agent_id: UUID) -> list[Delete]:
    """按 `target_kind='agent' AND target_id=str(agent)` 清非 `agent_id` 列的引用。

    `channel_binding`（路由绑定）与 `channel_link_code`（一次性配对码）的
    `target_id` 是文本列（agent UUID 字符串），不在 `RUNTIME_TABLES` 的列扫描里，
    单独生成语句；与 `runtime_delete_statements` 同事务执行、幂等（无行即 no-op）。
    """
    target_id = str(agent_id)
    return [
        delete(_CHANNEL_BINDING).where(
            _CHANNEL_BINDING.c.target_kind == "agent",
            _CHANNEL_BINDING.c.target_id == target_id,
        ),
        delete(_CHANNEL_LINK_CODE).where(
            _CHANNEL_LINK_CODE.c.target_kind == "agent",
            _CHANNEL_LINK_CODE.c.target_id == target_id,
        ),
    ]


def runtime_delete_statements(agent_id: UUID, principal_id: UUID) -> list[Delete]:
    """清运行时行：多数表按 `agent_id`，`apikey` 只能按 agent 的 `principal_id`。

    `principal_id` 必须由调用方在删 `agent` 行**之前**读好传进来——硬删后 agent 行已不存在，
    再想从 `agent.principal_id` 反查就是空集（这也是不写成子查询的原因）。
    另外按目标（`target_kind='agent'`）清 `channel_binding` / `channel_link_code`：
    它们的引用不在 `*_agent_id*` 列里（P2-4）。
    """
    statements = [
        delete(_TABLES[name]).where(_TABLES[name].c.agent_id == agent_id)
        for name in AGENT_KEYED_RUNTIME_TABLES
    ]
    statements += [
        delete(_TABLES[name]).where(_TABLES[name].c.principal_id == principal_id)
        for name in PRINCIPAL_KEYED_TABLES
    ]
    statements += agent_target_delete_statements(agent_id)
    return statements


def account_ids_statement(agent_id: UUID, principal_id: UUID) -> Select[tuple[UUID]]:
    """该 agent 能动到的资金账户，三个来源缺一不可。

    只按绑定算会漏掉「账户建在 agent 自己 principal 下、还没走绑定」的情况（这种
    账户一样能下单，删了 agent 就没人平仓）；只按 `owner_agent_id` 算又只覆盖比赛账户。
    """
    owned = select(_ACCOUNT.c.id.label("account_id")).where(
        _ACCOUNT.c.owner_agent_id == agent_id
    )
    bound = select(_BINDING.c.account_id.label("account_id")).where(
        _BINDING.c.agent_id == agent_id, _BINDING.c.revoked_at.is_(None)
    )
    by_principal = select(_ACCOUNT.c.id.label("account_id")).where(
        _ACCOUNT.c.principal_id == principal_id
    )
    return union(owned, bound, by_principal)


def exposure_statement(agent_id: UUID, principal_id: UUID) -> Select[tuple[int, int, int]]:
    """一次往返拿「账户数 / 持仓条数 / 在途委托数」。

    两种在途的口径不同，别混：

    - **持仓**挂在账户上（`oms_position` 没有 agent_id），所以按账户集合算；
    - **在途委托**挂在 agent 上，只算它自己下的（`oms_order.agent_id`）。别人的委托
      就算落在同一个账户上，也不是删这个 agent 会丢的东西——按账户算会误拦。
    """
    accounts = account_ids_statement(agent_id, principal_id).subquery()
    account_ids = select(accounts.c.account_id)
    return select(
        select(func.count()).select_from(accounts).scalar_subquery().label("accounts"),
        select(func.count())
        .select_from(_POSITION)
        .where(_POSITION.c.account_id.in_(account_ids), _POSITION.c.qty_total > 0)
        .scalar_subquery()
        .label("positions"),
        select(func.count())
        .select_from(_ORDER)
        .where(
            _ORDER.c.agent_id == agent_id,
            _ORDER.c.status.in_(OPEN_ORDER_STATUSES),
        )
        .scalar_subquery()
        .label("orders"),
    )


def owned_delete_statements(agent_id: UUID) -> list[Delete]:
    return [
        delete(_TABLES[name]).where(_TABLES[name].c.agent_id == agent_id)
        for name in OWNED_TABLES
    ]


def hard_delete_statement(agent_id: UUID) -> Delete:
    return delete(_AGENT).where(_AGENT.c.id == agent_id)


class SqlAgentPurge:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def inspect(self, agent_id: UUID) -> AgentPurgeReport:
        rows = (await self.session.execute(inspect_statement(agent_id))).all()
        counts = {str(row.table_name): int(row.rows) for row in rows if int(row.rows) > 0}
        return AgentPurgeReport(has_history=bool(counts), counts=counts)

    async def open_exposure(self, agent_id: UUID, principal_id: UUID) -> AgentExposure:
        row = (await self.session.execute(exposure_statement(agent_id, principal_id))).one()
        return AgentExposure(
            account_count=int(row.accounts),
            position_count=int(row.positions),
            open_order_count=int(row.orders),
        )

    async def purge_runtime(self, agent_id: UUID, principal_id: UUID) -> int:
        deleted = 0
        for statement in runtime_delete_statements(agent_id, principal_id):
            result = await self.session.execute(statement)
            deleted += int(result.rowcount or 0)
        return deleted

    async def purge_owned(self, agent_id: UUID) -> int:
        deleted = 0
        for statement in owned_delete_statements(agent_id):
            result = await self.session.execute(statement)
            deleted += int(result.rowcount or 0)
        return deleted

    async def hard_delete(self, agent_id: UUID) -> None:
        await self.session.execute(hard_delete_statement(agent_id))


__all__ = [
    "OPEN_ORDER_STATUSES",
    "SqlAgentPurge",
    "account_ids_statement",
    "agent_target_delete_statements",
    "exposure_statement",
    "hard_delete_statement",
    "inspect_statement",
    "owned_delete_statements",
    "runtime_delete_statements",
]
