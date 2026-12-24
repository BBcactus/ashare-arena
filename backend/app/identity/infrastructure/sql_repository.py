"""`IdentityRepositoryPort` 的 PostgreSQL 实现。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.agent_name import AGENT_NAME_INDEX, DuplicateAgentNameError
from app.identity.domain.models import (
    AccessLevel,
    Agent,
    AgentEngine,
    AgentStatus,
    ApiKey,
    ApiKeyStatus,
    AutoLevel,
    Mandate,
    PairingCode,
    Principal,
    PrincipalKind,
    PrincipalSession,
    SessionKind,
    UserAccount,
)
from app.identity.domain.registration import DuplicateUserAccountError
from app.identity.infrastructure.models import (
    Agent as AgentRow,
)
from app.identity.infrastructure.models import (
    AgentPlaybookLink as AgentPlaybookLinkRow,
)
from app.identity.infrastructure.models import (
    ApiKey as ApiKeyRow,
)
from app.identity.infrastructure.models import (
    PairingCode as PairingCodeRow,
)
from app.identity.infrastructure.models import (
    Principal as PrincipalRow,
)
from app.identity.infrastructure.models import (
    PrincipalSession as SessionRow,
)
from app.identity.infrastructure.models import (
    UserAccount as UserAccountRow,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore


def _is_agent_name_conflict(exc: IntegrityError) -> bool:
    """这次 `IntegrityError` 是不是撞了 `uq_agent_name_active`。

    只认这个约束：其它唯一约束（`principal_id`、apikey hash…）照常抛，不能被
    重名口径吞掉。注意 asyncpg 方言的 `exc.orig` 是 SQLAlchemy 自己的包装层
    （只有 `sqlstate`，没有约束名），真正的 asyncpg 异常在它的 `.orig` 上——
    必须往里走一层才拿得到 `constraint_name`（2026-12 实测链路：
    `IntegrityError.orig` → `AsyncAdapt_asyncpg_dbapi.UniqueViolationError`
    → `asyncpg.exceptions.UniqueViolationError`）。
    """
    error = exc.orig
    unique_violation = False
    for _ in range(3):
        if error is None:
            break
        if getattr(error, "sqlstate", None) == "23505":
            unique_violation = True
        if getattr(error, "constraint_name", None) == AGENT_NAME_INDEX:
            return unique_violation
        error = getattr(error, "orig", None)
    return False


def _principal(row: PrincipalRow) -> Principal:
    return Principal(
        id=row.id,
        kind=PrincipalKind(row.kind),
        display_name=row.display_name,
        created_at=row.created_at,
    )


def _agent(row: AgentRow) -> Agent:
    return Agent(
        id=row.id,
        principal_id=row.principal_id,
        name=row.name,
        role=row.role,
        mandate=Mandate(
            max_position_pct=Decimal(str(row.max_position_pct)),
            max_gross_pct=Decimal(str(row.max_gross_pct)),
            max_daily_loss_pct=Decimal(str(row.max_daily_loss_pct)),
            max_trades_per_day=int(row.max_trades_per_day),
        ),
        status=AgentStatus(row.status),
        auto_level=AutoLevel(row.auto_level),
        autoexec_enabled=bool(row.autoexec_enabled),
        memory_namespace=row.memory_namespace,
        engine=AgentEngine.parse(row.engine),
        engine_bound_at=row.engine_bound_at,
        owner_user_id=row.owner_user_id,
        playbook_id=row.playbook_id,
        capabilities_override=(
            tuple(str(item) for item in row.capabilities_override)
            if isinstance(row.capabilities_override, list)
            else None
        ),
        created_at=row.created_at,
        updated_at=row.updated_at,
        deleted_at=row.deleted_at,
    )


def _user_account(row: UserAccountRow) -> UserAccount:
    return UserAccount(
        id=row.id,
        principal_id=row.principal_id,
        username=row.username,
        display_name=row.display_name,
        status=row.status,
        token_version=row.token_version,
        credential_version=row.credential_version,
        last_login_at=row.last_login_at,
        created_at=row.created_at,
    )


def _api_key(row: ApiKeyRow) -> ApiKey:
    return ApiKey(
        id=row.id,
        principal_id=row.principal_id,
        name=row.name,
        status=ApiKeyStatus(row.status),
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        created_at=row.created_at,
        revoked_at=row.revoked_at,
        user_credential_version=row.user_credential_version,
    )


def _pairing(row: PairingCodeRow) -> PairingCode:
    return PairingCode(
        id=row.id,
        principal_id=row.principal_id,
        agent_id=row.agent_id,
        code_hash=row.code_hash,
        expires_at=row.expires_at,
        used_at=row.used_at,
        engine=AgentEngine.parse(row.engine),
        created_at=row.created_at,
        user_credential_version=row.user_credential_version,
    )


def _session(row: SessionRow) -> PrincipalSession:
    return PrincipalSession(
        session_id=row.session_id,
        principal_id=row.principal_id,
        agent_id=row.agent_id,
        kind=SessionKind(row.kind),
        origin=row.origin,
        access=AccessLevel(row.access),
        run_id=row.run_id,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


class SqlIdentityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------- 在线通道

    async def touch_channel(
        self,
        agent_id: UUID,
        *,
        kind: str,
        endpoint: str = "",
        now=None,
        version: str = "",
        capabilities=None,
        skill_version: str = "",
        local_state: dict | None = None,
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from app.identity.infrastructure.models import BridgeChannel

        at = now
        stmt = pg_insert(BridgeChannel).values(
            agent_id=agent_id,
            kind=kind,
            endpoint=endpoint or None,
            status="connected",
            last_seen_at=at,
            listener_version=version or None,
            capabilities=list(capabilities) if capabilities else None,
            skill_version=skill_version or None,
            local_state=local_state,
        )
        # 一个 agent 一种 kind 只留一行；按 (agent_id, kind) 冲突时更新活跃时间
        existing = (
            await self.session.execute(
                select(BridgeChannel)
                .where(BridgeChannel.agent_id == agent_id, BridgeChannel.kind == kind)
                .order_by(BridgeChannel.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is None:
            await self.session.execute(stmt)
        else:
            # 顺手收敛并发留下的重复行，否则「最新一条」可能不是刚心跳的那条
            await self.session.execute(
                delete(BridgeChannel).where(
                    BridgeChannel.agent_id == agent_id,
                    BridgeChannel.kind == kind,
                    BridgeChannel.id != existing.id,
                )
            )
            existing.last_seen_at = at
            existing.status = "connected"
            if endpoint:
                existing.endpoint = endpoint
            if version:
                existing.listener_version = version
            if capabilities is not None:
                existing.capabilities = list(capabilities)
            # 技能包版本只在新 listener 报上来时更新：老 listener 不报（空串），
            # 不能把上一次的已知值洗成 None，否则「落后」提示会时有时无。
            if skill_version:
                existing.skill_version = skill_version
            # 本机只读状态同属新 listener 才上报：不带这个字段就保留旧值；
            # 新 listener 报空 dict（`{}`）是明确的「冲突已清 / 本机没自建工具」。
            if local_state is not None:
                existing.local_state = local_state
        await self.session.flush()

    async def get_channel(self, agent_id: UUID, *, kind: str):
        from app.identity.infrastructure.models import BridgeChannel

        row = (
            await self.session.execute(
                select(BridgeChannel)
                .where(BridgeChannel.agent_id == agent_id, BridgeChannel.kind == kind)
                .order_by(BridgeChannel.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return {"last_seen_at": row.last_seen_at, "status": row.status} if row else None

    async def list_channels(self, agent_ids, *, kind: str) -> dict[UUID, object]:
        from app.identity.infrastructure.models import BridgeChannel

        ids = list(agent_ids)
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(BridgeChannel)
                .where(BridgeChannel.agent_id.in_(ids), BridgeChannel.kind == kind)
                # 并发首次心跳会插出重复行；按 id 升序，后写的覆盖先写的，取到的就是最新那条
                .order_by(BridgeChannel.id)
            )
        ).scalars().all()
        # 返回轻量快照而不是 ORM 行：调用方常常在 session 关闭后才读这些字段
        from types import SimpleNamespace

        return {
            r.agent_id: SimpleNamespace(
                last_seen_at=r.last_seen_at,
                listener_version=r.listener_version,
                capabilities=r.capabilities,
                skill_version=r.skill_version,
                local_state=r.local_state,
            )
            for r in rows
        }

    async def list_channels_by_kind(self, *, kind: str) -> dict[UUID, object]:
        """取某种通道的**全部**行（巡检用：不存在 agent 列表可传）。

        与 `list_channels` 同一份返回形状；一个 agent 并发首心跳留下的重复行按 id 升序
        覆盖，取到的就是最新那条——判失联看的是最新心跳，重复行不能把人的结论带偏。
        """
        from app.identity.infrastructure.models import BridgeChannel

        rows = (
            await self.session.execute(
                select(BridgeChannel)
                .where(BridgeChannel.kind == kind)
                .order_by(BridgeChannel.id)
            )
        ).scalars().all()
        from types import SimpleNamespace

        return {
            r.agent_id: SimpleNamespace(
                last_seen_at=r.last_seen_at,
                listener_version=r.listener_version,
                capabilities=r.capabilities,
                skill_version=r.skill_version,
                local_state=r.local_state,
                status=r.status,
            )
            for r in rows
        }

    async def latest_listener_conflicts(
        self, agent_ids: Sequence[UUID], *, since: datetime
    ) -> dict[UUID, dict[str, object]]:
        """最近一次「多个 listener 同时认领」审计（`agent.listener_conflict`），按 agent 取最新。

        认领时 `note_claim_listener` 只在进程内看得到；落一条审计后用户端/Admin 才能看到
        「这个 agent 近 1 小时有双跑」的提示（只做提示，不做互斥）。
        """
        from app.shared.infra.models import AuditLog

        ids = [str(item) for item in agent_ids if item is not None]
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(AuditLog.subject_id, AuditLog.created_at, AuditLog.detail)
                .where(
                    AuditLog.action == "agent.listener_conflict",
                    AuditLog.subject_type == "agent",
                    AuditLog.subject_id.in_(ids),
                    AuditLog.created_at >= since,
                )
                .order_by(AuditLog.id.desc())
            )
        ).all()
        by_id = {str(item): item for item in agent_ids if item is not None}
        out: dict[UUID, dict[str, object]] = {}
        for subject_id, created_at, detail in rows:
            agent_id = by_id.get(str(subject_id))
            if agent_id is None or agent_id in out:
                continue
            data = detail if isinstance(detail, dict) else {}
            peers = data.get("peers")
            out[agent_id] = {
                "at": created_at,
                "listener": str(data.get("listener") or ""),
                "peers": [str(item) for item in peers] if isinstance(peers, list) else [],
            }
        return out

    async def commit(self) -> None:
        await self.session.commit()

    # -- 事件派发 ----------------------------------------------------------

    async def emit(self, event: NewEvent) -> bool:
        """落一条事件并派发（`PublishEvent`：匹配订阅 → 写 wake_queue → 跑 hooks）。

        **不要换成 `SqlEventStore.append`**：`append` 只 INSERT，不匹配订阅也不写
        `wake_queue`，agent 永远收不到通知（item 288 片2，`docs/design/event-catalog-audit.md` §2.3）。
        `commit=False`：与业务写入同一个事务，由调用方 `commit()` 收口；
        `PublishEvent` 里的 store 由本仓储的 session 构造，所以不会跨事务。
        """
        receipt = await PublishEvent(SqlEventStore(self.session)).execute(event, commit=False)
        return receipt.created

    # -- 附加打法（agent_playbook_link，item 122） -------------------------

    async def _additional_links(
        self, agent_ids: Sequence[UUID]
    ) -> dict[int, tuple[int, ...]]:
        """一次查完一批 agent 的附加打法，避免列表页 N+1。"""
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(
                    AgentPlaybookLinkRow.agent_id,
                    AgentPlaybookLinkRow.playbook_id,
                )
                .where(AgentPlaybookLinkRow.agent_id.in_(ids))
                .order_by(
                    AgentPlaybookLinkRow.agent_id,
                    AgentPlaybookLinkRow.created_at,
                    AgentPlaybookLinkRow.playbook_id,
                )
            )
        ).all()
        grouped: dict[int, list[int]] = {}
        for agent_id, playbook_id in rows:
            grouped.setdefault(agent_id, []).append(playbook_id)
        return {agent_id: tuple(items) for agent_id, items in grouped.items()}

    async def _with_links(self, agents: Sequence[Agent]) -> list[Agent]:
        """把附加打法挂回聚合：`Agent` 是不可变值对象，用 replace 生成新实例。"""
        links = await self._additional_links([agent.id for agent in agents])
        return [
            replace(agent, additional_playbook_ids=links.get(agent.id, ()))
            for agent in agents
        ]

    async def replace_additional_playbooks(
        self, agent_id: UUID, playbook_ids: Sequence[int]
    ) -> None:
        """整组替换附加打法（空列表 = 清空）；调用方负责去重与可见性校验。"""
        await self.session.execute(
            delete(AgentPlaybookLinkRow).where(AgentPlaybookLinkRow.agent_id == agent_id)
        )
        seen: set[int] = set()
        for playbook_id in playbook_ids:
            if playbook_id in seen:
                continue
            seen.add(playbook_id)
            self.session.add(AgentPlaybookLinkRow(agent_id=agent_id, playbook_id=playbook_id))
        await self.session.flush()

    # -- principal / agent ------------------------------------------------

    async def create_principal(self, *, kind: str, display_name: str) -> Principal:
        row = PrincipalRow(kind=kind, display_name=display_name)
        self.session.add(row)
        await self.session.flush()
        return _principal(row)

    async def get_principal(self, principal_id: UUID) -> Principal | None:
        row = await self.session.get(PrincipalRow, principal_id)
        return _principal(row) if row is not None else None

    async def list_principals(self, *, kind: str | None = None) -> list[Principal]:
        stmt = select(PrincipalRow).order_by(PrincipalRow.created_at, PrincipalRow.id)
        if kind is not None:
            stmt = stmt.where(PrincipalRow.kind == kind)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_principal(row) for row in rows]

    async def create_agent(
        self,
        *,
        principal_id: UUID,
        name: str,
        role: str,
        max_position_pct: float,
        max_gross_pct: float,
        max_daily_loss_pct: float,
        max_trades_per_day: int,
        auto_level: str,
        memory_namespace: str,
        playbook_id: int | None = None,
        owner_user_id: UUID | None = None,
    ) -> Agent:
        row = AgentRow(
            principal_id=principal_id,
            name=name,
            role=role,
            max_position_pct=max_position_pct,
            max_gross_pct=max_gross_pct,
            max_daily_loss_pct=max_daily_loss_pct,
            max_trades_per_day=max_trades_per_day,
            auto_level=auto_level,
            memory_namespace=memory_namespace,
            playbook_id=playbook_id,
            owner_user_id=owner_user_id,
            status=AgentStatus.ACTIVE.value,
        )
        self.session.add(row)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            if not _is_agent_name_conflict(exc):
                raise
            # 并发同名：预检与 INSERT 之间的窗口。回滚掉同一事务里刚建的 principal
            # （不能不留孤儿），再用 domain 信号交给 application 映射成同一个 409。
            await self.session.rollback()
            raise DuplicateAgentNameError from None
        return _agent(row)

    async def get_agent(self, agent_id: UUID) -> Agent | None:
        row = await self.session.get(AgentRow, agent_id)
        if row is None:
            return None
        return (await self._with_links([_agent(row)]))[0]

    async def get_agent_for_update(self, agent_id: UUID) -> Agent | None:
        """`SELECT ... FOR UPDATE` 锁 agent 行：删除/签发凭据串行化，停启用也共用。

        两个用途共用一把锁，文档见 `IdentityRepositoryPort.get_agent_for_update`：
        删除 vs 兑换配对码/发 apikey 要串行，`SetAgentStatus` 的「读现状 → 写目标
        状态」也要在同一行锁内（PR #344 复评 P3），否则并发停用会被 owner 恢复覆盖。

        `populate_existing=True` 是必需的：等锁期间对方可能已提交软删，SQLAlchemy 默认
        会把 identity map 里的旧对象原样返回，那就读不到刚提交的 `deleted_at`。
        """
        stmt = (
            select(AgentRow)
            .where(AgentRow.id == agent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        if row is None:
            return None
        return (await self._with_links([_agent(row)]))[0]

    async def get_agents(self, agent_ids: list[UUID]) -> dict[UUID, Agent]:
        """批量取 agent（榜单一次查完，避免逐行 N+1）。"""
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        rows = (
            (await self.session.execute(select(AgentRow).where(AgentRow.id.in_(ids))))
            .scalars()
            .all()
        )
        agents = await self._with_links([_agent(row) for row in rows])
        return {agent.id: agent for agent in agents}

    async def get_agent_by_principal(self, principal_id: UUID) -> Agent | None:
        stmt = (
            select(AgentRow).where(AgentRow.principal_id == principal_id).order_by(AgentRow.created_at, AgentRow.id)
        )
        row = (await self.session.execute(stmt)).scalars().first()
        if row is None:
            return None
        return (await self._with_links([_agent(row)]))[0]

    async def is_agent_name_taken(self, name: str) -> bool:
        """全库存活行里是否已有这个名字（软删让出名字，见 `uq_agent_name_active`）。"""
        stmt = (
            select(AgentRow.id)
            .where(AgentRow.name == name, AgentRow.deleted_at.is_(None))
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def list_agents(self) -> list[Agent]:
        rows = (await self.session.execute(select(AgentRow).order_by(AgentRow.created_at, AgentRow.id))).scalars()
        return await self._with_links([_agent(r) for r in rows])

    async def list_active_agents(self) -> list[tuple[UUID, str]]:
        """在册 agent 的 `(id, name)`：`status='active'` 且未软删（item 265 随机唤醒用）。

        只取这两列、不装配 `Agent` 聚合：随机唤醒只需要「名单」，装配角色/订阅是每次
        唤醒自己的事。判停用**只看 `deleted_at` + `status`**，不看是否在线——唤醒由平台
        入队，agent 不在线时 listener 拉起来时自然补上。
        """
        rows = await self.session.execute(
            select(AgentRow.id, AgentRow.name)
            .where(AgentRow.status == "active", AgentRow.deleted_at.is_(None))
            .order_by(AgentRow.created_at, AgentRow.id)
        )
        return [(row.id, str(row.name)) for row in rows]

    async def list_agents_by_owner(
        self, owner_user_id: UUID, *, include_deleted: bool = False
    ) -> list[Agent]:
        """归属过滤在 SQL；`include_deleted=False` 与 `/my/agents` 默认口径一致。"""
        where_owner = AgentRow.owner_user_id == owner_user_id
        if not include_deleted:
            where_owner = where_owner & AgentRow.deleted_at.is_(None)
        rows = (
            await self.session.execute(
                select(AgentRow)
                .where(where_owner)
                .order_by(AgentRow.created_at, AgentRow.id)
            )
        ).scalars()
        return await self._with_links([_agent(r) for r in rows])

    async def list_agents_by_owner_page(
        self,
        owner_user_id: UUID,
        *,
        offset: int,
        limit: int,
        include_deleted: bool = False,
        status: str | None = None,
    ) -> tuple[list[Agent], int]:
        """归属过滤 + 分页都在 SQL 里：先查总量再取本页，不在 Python 里切。

        默认只列活着的（`deleted_at IS NULL`）——软删的 agent 留在库里供历史追溯，
        不该混进「我的 agent」列表；带 `include_deleted=true` 才一并返回。

        `status` 是用户端筛选：运营状态（active/paused/disabled）只筛**未删除**的行，
        `deleted` 只筛软删行，`all` 连软删一起列。状态与「是否删除」是两个维度，
        不能合成一个取值——软删行虽然 `status=disabled`，语义上不是「停用」。
        """
        where_owner = AgentRow.owner_user_id == owner_user_id
        if status == "deleted":
            where_owner = where_owner & AgentRow.deleted_at.is_not(None)
        elif status in ("active", "paused", "disabled"):
            where_owner = where_owner & AgentRow.deleted_at.is_(None) & (
                AgentRow.status == status
            )
        elif status != "all" and not include_deleted:
            where_owner = where_owner & AgentRow.deleted_at.is_(None)
        total = int(
            (
                await self.session.execute(
                    select(func.count()).select_from(AgentRow).where(where_owner)
                )
            ).scalar_one()
            or 0
        )
        rows = (
            await self.session.execute(
                select(AgentRow)
                .where(where_owner)
                .order_by(AgentRow.created_at, AgentRow.id)
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
        return await self._with_links([_agent(r) for r in rows]), total

    async def get_agent_by_owner(
        self, owner_user_id: UUID, agent_id: UUID, *, include_deleted: bool = False
    ) -> Agent | None:
        stmt = select(AgentRow).where(
            AgentRow.id == agent_id, AgentRow.owner_user_id == owner_user_id
        )
        if not include_deleted:
            stmt = stmt.where(AgentRow.deleted_at.is_(None))
        row = (await self.session.execute(stmt)).scalars().first()
        if row is None:
            return None
        return (await self._with_links([_agent(row)]))[0]

    async def _update_agent_row(self, agent_id: UUID, values: dict[str, object]) -> Agent | None:
        if values:
            await self.session.execute(
                update(AgentRow).where(AgentRow.id == agent_id).values(**values)
            )
            await self.session.flush()
        row = (
            await self.session.execute(select(AgentRow).where(AgentRow.id == agent_id))
        ).scalars().first()
        if row is None:
            return None
        return (await self._with_links([_agent(row)]))[0]

    async def update_agent_profile(
        self,
        agent_id: UUID,
        *,
        name: str | None = None,
        role: str | None = None,
        mandate: Mandate | None = None,
        playbook_id: int | None = None,
        clear_playbook: bool = False,
        autoexec_enabled: bool | None = None,
    ) -> Agent | None:
        values: dict[str, object] = {}
        if name is not None:
            values["name"] = name
        if role is not None:
            values["role"] = role
        if autoexec_enabled is not None:
            values["autoexec_enabled"] = bool(autoexec_enabled)
        if playbook_id is not None:
            values["playbook_id"] = playbook_id
        elif clear_playbook:
            values["playbook_id"] = None
        if playbook_id is not None:
            # 主打法不能同时留在附加表里（服务层会再提示一次）；这里兜底保证
            # 任何写主绑定的入口（用户 PATCH / 后台绑定）都不会留下重复语义。
            await self.session.execute(
                delete(AgentPlaybookLinkRow).where(
                    AgentPlaybookLinkRow.agent_id == agent_id,
                    AgentPlaybookLinkRow.playbook_id == playbook_id,
                )
            )
        if mandate is not None:
            values.update(
                max_position_pct=float(mandate.max_position_pct),
                max_gross_pct=float(mandate.max_gross_pct),
                max_daily_loss_pct=float(mandate.max_daily_loss_pct),
                max_trades_per_day=mandate.max_trades_per_day,
            )
        try:
            return await self._update_agent_row(agent_id, values)
        except IntegrityError as exc:
            if not _is_agent_name_conflict(exc):
                raise
            # 改重名与创建走同一个约束：串行改名也由 DB 兜底（没有预检也没关系），
            # 这里回滚后抛 domain 信号，由 application 映射成 409 `agent.name_taken`。
            await self.session.rollback()
            raise DuplicateAgentNameError from None

    async def set_agent_engine(
        self, agent_id: UUID, engine: str | None, bound_at: datetime | None
    ) -> Agent | None:
        return await self._update_agent_row(
            agent_id, {"engine": engine, "engine_bound_at": bound_at}
        )

    async def set_agent_status(self, agent_id: UUID, status: str) -> Agent | None:
        return await self._update_agent_row(agent_id, {"status": status})

    async def mark_agent_deleted(self, agent_id: UUID, at: datetime) -> Agent | None:
        return await self._update_agent_row(
            agent_id, {"status": AgentStatus.DISABLED.value, "deleted_at": at}
        )

    # -- 用户账号（前端登录） ----------------------------------------------

    async def create_user_account(
        self,
        *,
        principal_id: UUID,
        username: str,
        password_hash: str,
        display_name: str,
    ) -> UserAccount:
        row = UserAccountRow(
            principal_id=principal_id,
            username=username,
            password_hash=password_hash,
            display_name=display_name,
        )
        self.session.add(row)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            # 并发同名注册：检查存在性与 INSERT 之间有窗口，唯一约束是最后一道闸。
            # 先回滚当前事务（连同同一事务里刚创建的 principal），保证不留孤儿。
            sqlstate = getattr(exc.orig, "sqlstate", None)
            await self.session.rollback()
            if sqlstate == "23505":
                raise DuplicateUserAccountError from None
            raise
        return _user_account(row)

    async def get_user_by_username(self, username: str) -> UserAccount | None:
        row = (
            await self.session.execute(
                select(UserAccountRow).where(UserAccountRow.username == username)
            )
        ).scalar_one_or_none()
        return _user_account(row) if row is not None else None

    async def get_user_by_principal(self, principal_id: UUID) -> UserAccount | None:
        row = (
            await self.session.execute(
                select(UserAccountRow).where(UserAccountRow.principal_id == principal_id)
            )
        ).scalar_one_or_none()
        return _user_account(row) if row is not None else None

    async def get_user_by_id(self, user_account_id: UUID) -> UserAccount | None:
        row = (
            await self.session.execute(
                select(UserAccountRow).where(UserAccountRow.id == user_account_id)
            )
        ).scalar_one_or_none()
        return _user_account(row) if row is not None else None

    async def list_user_accounts(self) -> list[UserAccount]:
        rows = (
            (await self.session.execute(select(UserAccountRow).order_by(UserAccountRow.created_at, UserAccountRow.id)))
            .scalars()
            .all()
        )
        return [_user_account(row) for row in rows]

    async def update_user_password(
        self, user_account_id: UUID, *, password_hash: str
    ) -> None:
        await self.session.execute(
            update(UserAccountRow)
            .where(UserAccountRow.id == user_account_id)
            .values(password_hash=password_hash)
        )
        await self.session.flush()

    async def bump_user_token_version(self, user_account_id: UUID) -> int | None:
        # 用 `token_version = token_version + 1` 而不是「读出来 +1 再写」：
        # 并发改口令/重置时由数据库行级串行化，不会丢更新、也不会把一次重置算两次。
        result = await self.session.execute(
            update(UserAccountRow)
            .where(UserAccountRow.id == user_account_id)
            .values(token_version=UserAccountRow.token_version + 1)
            .returning(UserAccountRow.token_version)
        )
        await self.session.flush()
        new_version = result.scalar_one_or_none()
        return int(new_version) if new_version is not None else None

    async def bump_user_credential_version(self, user_account_id: UUID) -> int | None:
        # 与 bump_user_token_version 同一写法：数据库原子自增，并发重置不丢更新。
        result = await self.session.execute(
            update(UserAccountRow)
            .where(UserAccountRow.id == user_account_id)
            .values(credential_version=UserAccountRow.credential_version + 1)
            .returning(UserAccountRow.credential_version)
        )
        await self.session.flush()
        new_version = result.scalar_one_or_none()
        return int(new_version) if new_version is not None else None

    async def update_user_status(
        self, user_account_id: UUID, *, status: str
    ) -> UserAccount | None:
        return await self._update_user_row(user_account_id, {"status": status})

    async def update_user_display_name(
        self, user_account_id: UUID, *, display_name: str
    ) -> UserAccount | None:
        return await self._update_user_row(user_account_id, {"display_name": display_name})

    async def _update_user_row(
        self, user_account_id: UUID, values: dict[str, object]
    ) -> UserAccount | None:
        if values:
            await self.session.execute(
                update(UserAccountRow)
                .where(UserAccountRow.id == user_account_id)
                .values(**values)
            )
            await self.session.flush()
        return await self.get_user_by_id(user_account_id)

    async def get_password_hash(self, user_account_id: UUID) -> str | None:
        return (
            await self.session.execute(
                select(UserAccountRow.password_hash).where(UserAccountRow.id == user_account_id)
            )
        ).scalar_one_or_none()

    async def touch_user_login(self, user_account_id: UUID, *, at: datetime) -> None:
        await self.session.execute(
            update(UserAccountRow)
            .where(UserAccountRow.id == user_account_id)
            .values(last_login_at=at)
        )

    # -- apikey -----------------------------------------------------------

    async def create_api_key(
        self,
        *,
        principal_id: UUID,
        key_hash: str,
        name: str,
        expires_at: datetime | None,
        user_credential_version: int = 0,
    ) -> ApiKey:
        row = ApiKeyRow(
            principal_id=principal_id,
            key_hash=key_hash,
            name=name,
            expires_at=expires_at,
            status=ApiKeyStatus.ACTIVE.value,
            user_credential_version=user_credential_version,
        )
        self.session.add(row)
        await self.session.flush()
        return _api_key(row)

    async def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None:
        stmt = select(ApiKeyRow).where(ApiKeyRow.key_hash == key_hash)
        row = (await self.session.execute(stmt)).scalars().first()
        return _api_key(row) if row is not None else None

    async def get_api_key_by_id(self, key_id: int) -> ApiKey | None:
        row = await self.session.get(ApiKeyRow, key_id)
        return _api_key(row) if row is not None else None

    async def touch_api_key(self, key_id: int, at: datetime) -> None:
        await self.session.execute(
            update(ApiKeyRow).where(ApiKeyRow.id == key_id).values(last_used_at=at)
        )

    async def revoke_api_key(self, key_id: int, at: datetime) -> None:
        await self.session.execute(
            update(ApiKeyRow)
            .where(ApiKeyRow.id == key_id)
            .values(status=ApiKeyStatus.REVOKED.value, revoked_at=at)
        )

    async def list_api_keys(self, principal_id: UUID) -> list[ApiKey]:
        stmt = (
            select(ApiKeyRow)
            .where(ApiKeyRow.principal_id == principal_id)
            .order_by(ApiKeyRow.id.desc())
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_api_key(r) for r in rows]

    # -- pairing ----------------------------------------------------------

    async def create_pairing_code(
        self,
        *,
        principal_id: UUID,
        agent_id: UUID | None,
        code_hash: str,
        expires_at: datetime,
        engine: str | None = None,
        user_credential_version: int = 0,
    ) -> PairingCode:
        row = PairingCodeRow(
            principal_id=principal_id,
            agent_id=agent_id,
            code_hash=code_hash,
            engine=engine,
            expires_at=expires_at,
            user_credential_version=user_credential_version,
        )
        self.session.add(row)
        await self.session.flush()
        return _pairing(row)

    async def get_pairing_by_hash(self, code_hash: str) -> PairingCode | None:
        stmt = select(PairingCodeRow).where(PairingCodeRow.code_hash == code_hash)
        row = (await self.session.execute(stmt)).scalars().first()
        return _pairing(row) if row is not None else None

    async def claim_pairing_code(self, pairing_id: int, at: datetime) -> bool:
        """原子占用：`used_at IS NULL` 才更新，靠行锁把并发兑换挡在门外。"""
        result = await self.session.execute(
            update(PairingCodeRow)
            .where(PairingCodeRow.id == pairing_id, PairingCodeRow.used_at.is_(None))
            .values(used_at=at)
            .returning(PairingCodeRow.id)
        )
        return result.scalar_one_or_none() is not None

    async def invalidate_pairing_codes(self, agent_id: UUID, at: datetime) -> int:
        result = await self.session.execute(
            update(PairingCodeRow)
            .where(PairingCodeRow.agent_id == agent_id, PairingCodeRow.used_at.is_(None))
            .values(used_at=at)
            .returning(PairingCodeRow.id)
        )
        return len(result.scalars().all())

    # -- session ----------------------------------------------------------

    async def create_session(
        self,
        *,
        session_id: str,
        principal_id: UUID,
        agent_id: UUID | None,
        kind: str,
        origin: str,
        access: str,
        token_hash: str | None = None,
        run_id: int | None = None,
    ) -> PrincipalSession:
        row = SessionRow(
            session_id=session_id,
            principal_id=principal_id,
            agent_id=agent_id,
            kind=kind,
            origin=origin,
            access=access,
            token_hash=token_hash,
            run_id=run_id,
        )
        self.session.add(row)
        await self.session.flush()
        return _session(row)

    async def get_session(self, session_id: str) -> PrincipalSession | None:
        row = await self.session.get(SessionRow, session_id)
        return _session(row) if row is not None else None

    async def revoke_sessions_for_agent(self, agent_id: UUID, at: datetime) -> int:
        result = await self.session.execute(
            update(SessionRow)
            .where(SessionRow.agent_id == agent_id, SessionRow.revoked_at.is_(None))
            .values(revoked_at=at)
        )
        return int(result.rowcount or 0)
