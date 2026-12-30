"""`RoleCatalogPort` 的 SQLAlchemy 实现：只读 strategy 域的 `role` / `playbook` 表。

跨域刻意不 import 对方的 ORM 模型，也不建 FK，只按表名 + 列名做投影（与
`shared/events/infrastructure/directory.py` 同口径）。两条口径固定下来：

- **只读**：identity 建 agent 时需要「角色存在吗 / 打法存在吗 / mandate 长什么样」，
  不写角色表——角色的增删改仍归 strategy 域；
- **不做兜底**：角色不存在就返回 `None`，缺字段就让它缺，默认值由用例层按
  「角色 mandate → settings」的顺序解析。adapter 层替调用方补默认，会让
  「角色故意没写这个字段」和「写了 0」在两处出现不同解释。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import column, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.ports import PlaybookRef, RoleGate
from app.strategy.domain.models import is_visible_to_user

_ROLES = table(
    "role",
    column("name"),
    column("mandate", JSONB),
    column("allowed_playbooks", JSONB),
    column("preset_subscriptions", JSONB),
    # 角色长文本描述（`role_profile`）：listener 拼「你是谁」段用。列由 strategy 域维护，
    # 这里只做只读投影（同 `mandate` 的口径）。
    column("brief", JSONB),
    column("style"),
    column("horizon"),
    column("forbidden", JSONB),
    # item 111 / S2：角色闸门字段（列存在性由迁移保证；adapter 不 import strategy ORM）
    column("kind"),
    column("trading_enabled"),
    column("capabilities", JSONB),
    column("budget", JSONB),
    column("run_profile", JSONB),
    column("output_contract", JSONB),
    # 角色模板的一次性工作区种子（设计 §4.3）：建 agent 时只补缺失文件。
    column("seed_files", JSONB),
    column("seed_version"),
)
_PLAYBOOKS = table(
    "playbook",
    column("id"),
    column("key"),
    column("name"),
    column("source"),
    column("user_id"),
    column("visibility"),
    column("template", JSONB),
)
# `agent` 归 identity 自己（这里读它的 role 列，再按角色名取 run_profile）
_AGENTS = table("agent", column("id"), column("role"))


class SqlRoleCatalog:
    """`RoleCatalogPort` 的 PostgreSQL 实现（只读投影）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def role_mandate(self, name: str) -> dict[str, Any] | None:
        row = (
            await self.session.execute(
                select(_ROLES.c.mandate).where(_ROLES.c.name == name)
            )
        ).first()
        if row is None:
            return None
        mandate = row.mandate
        return dict(mandate) if isinstance(mandate, dict) else {}

    async def role_seed(self, name: str) -> dict[str, str] | None:
        """角色首次绑定要写进工作区的 `seed_files`；角色不存在返回 None。

        只读投影，脏数据（非 dict/非字符串项）过滤掉，不在这里替角色补内容；
        真正的路径校验与「不覆盖已有文件」在 `agent.application.role_seed`。
        """
        row = (
            await self.session.execute(
                select(_ROLES.c.seed_files).where(_ROLES.c.name == name)
            )
        ).first()
        if row is None:
            return None
        raw = row.seed_files
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): str(value)
            for key, value in raw.items()
            if isinstance(key, str) and isinstance(value, str)
        }

    async def role_gate(self, name: str) -> RoleGate | None:
        row = (
            await self.session.execute(
                select(
                    _ROLES.c.kind,
                    _ROLES.c.trading_enabled,
                    _ROLES.c.capabilities,
                    _ROLES.c.budget,
                    _ROLES.c.run_profile,
                    _ROLES.c.output_contract,
                ).where(_ROLES.c.name == name)
            )
        ).mappings().first()
        if row is None:
            return None
        # 缺列/脏数据一律按「交易角色、全量能力」兜底——存量行在迁移回填前就长这样，
        # 这里不能把「字段还没写」解释成「禁止交易」。
        caps = row["capabilities"] if isinstance(row["capabilities"], list) else ["*"]
        enabled = row["trading_enabled"]
        return RoleGate(
            name=name,
            kind=str(row["kind"] or "trading"),
            # NULL（迁移前的老行）按 True 处理：闸门是新增约束，不能把「字段还没写」
            # 解释成「禁止交易」，否则升级瞬间存量 agent 全部无法下单。
            trading_enabled=True if enabled is None else bool(enabled),
            capabilities=tuple(str(item) for item in caps),
            budget=dict(row["budget"]) if isinstance(row["budget"], dict) else {},
            run_profile=(
                dict(row["run_profile"]) if isinstance(row["run_profile"], dict) else {}
            ),
            output_contract=(
                dict(row["output_contract"])
                if isinstance(row["output_contract"], dict)
                else {}
            ),
        )

    async def role_profile(self, name: str) -> dict[str, Any] | None:
        """角色的长文本描述（人设/买卖逻辑/风格/持有周期/打法约束），只读。

        listener 把它拼进 prompt 的「你是谁」段——这些是**软指导**身份，与
        `role_gate` 的硬闸门分开：不改权限判定，只决定 agent 怎么想。

        口径同 `role_gate`：脏数据/缺列**原样缺着**，不替角色编默认值；角色行不存在
        返回 `None`（调用方按「没有描述」处理）。`allowed_playbooks` 空数组 = 不限，
        与 `allowed_playbooks()` 同口径，`forbidden` 属于该限制的一部分。
        """
        row = (
            await self.session.execute(
                select(
                    _ROLES.c.brief,
                    _ROLES.c.style,
                    _ROLES.c.horizon,
                    _ROLES.c.forbidden,
                    _ROLES.c.allowed_playbooks,
                ).where(_ROLES.c.name == name)
            )
        ).mappings().first()
        if row is None:
            return None
        return {
            "brief": dict(row["brief"]) if isinstance(row["brief"], dict) else {},
            "style": str(row["style"] or ""),
            "horizon": str(row["horizon"] or ""),
            "forbidden": (
                [str(x) for x in row["forbidden"]]
                if isinstance(row["forbidden"], list)
                else []
            ),
            "allowed_playbooks": (
                [str(x) for x in row["allowed_playbooks"]]
                if isinstance(row["allowed_playbooks"], list)
                else []
            ),
        }

    async def run_profile_of_agent(self, agent_id: UUID) -> dict[str, Any] | None:
        """agent → 所属角色的 `{kind, run_profile}` 原始档案（item 111 / S3）。

        **不在这里补默认值**：角色没配的字段原样缺着，由调用方用
        `strategy.domain.role_profile.resolve_run_profile` 补——默认值只有一处
        解释（同 `role_gate` 的口径）。agent 行或角色行不存在返回 `None`，
        调用方按交易角色的历史默认档处理（存量 agent 不许因为查不到角色被放宽）。
        """
        row = (
            await self.session.execute(
                select(_ROLES.c.kind, _ROLES.c.run_profile)
                .select_from(_AGENTS.join(_ROLES, _AGENTS.c.role == _ROLES.c.name))
                .where(_AGENTS.c.id == agent_id)
            )
        ).mappings().first()
        if row is None:
            return None
        return {
            "kind": str(row["kind"] or "trading"),
            "run_profile": (
                dict(row["run_profile"]) if isinstance(row["run_profile"], dict) else {}
            ),
        }

    async def playbook_exists(self, playbook_id: int) -> bool:
        found = await self.session.scalar(
            select(_PLAYBOOKS.c.id).where(_PLAYBOOKS.c.id == playbook_id)
        )
        return found is not None

    async def playbook_keys(self, playbook_ids: Sequence[int]) -> dict[int, str]:
        """id → key，只读目录表，不按可见性过滤（绑定校验的「存在性」口径）。"""
        ids = list(dict.fromkeys(playbook_ids))
        if not ids:
            return {}
        rows = await self.session.execute(
            select(_PLAYBOOKS.c.id, _PLAYBOOKS.c.key).where(_PLAYBOOKS.c.id.in_(ids))
        )
        return {int(row.id): str(row.key) for row in rows}

    async def allowed_playbooks(self, name: str) -> list[str] | None:
        row = (
            await self.session.execute(
                select(_ROLES.c.allowed_playbooks).where(_ROLES.c.name == name)
            )
        ).first()
        if row is None:
            return None
        value = row.allowed_playbooks
        # 口径见 `docs/mcp-tools.md` 与 `mcp_server.py` 的 role_create：**空数组 = 不限**。
        # 列是 NOT NULL，`None` 只会在老数据里出现，两个都归一成「不限制」。
        # 想全禁请用 `mandate.forbidden`——一个什么都不能做的角色没有意义。
        return [str(item) for item in value] if value else None

    async def visible_playbooks(
        self,
        playbook_ids: list[int],
        *,
        viewer_user_id: UUID | None,
        viewer_is_admin: bool = False,
    ) -> dict[int, PlaybookRef]:
        """按 strategy 域的同一套可见性规则筛（**不重写一份判定**）。

        这里直接调 `is_visible_to_user`：identity 的目录 adapter 是跨域只读投影，
        可见性口径属于 strategy 域；在这里复制一遍 if/else，最迟下一个人改分享逻辑时
        就会漂移。不存在的 id 与不可见一样不返回。
        """
        ids = list(dict.fromkeys(playbook_ids))
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(
                    _PLAYBOOKS.c.id,
                    _PLAYBOOKS.c.key,
                    _PLAYBOOKS.c.name,
                    _PLAYBOOKS.c.source,
                    _PLAYBOOKS.c.user_id,
                    _PLAYBOOKS.c.visibility,
                ).where(_PLAYBOOKS.c.id.in_(ids))
            )
        ).all()
        visible: dict[int, PlaybookRef] = {}
        for row in rows:
            if not is_visible_to_user(
                source=str(row.source),
                owner_user_id=row.user_id,
                viewer_user_id=viewer_user_id,
                viewer_is_admin=viewer_is_admin,
                visibility=str(row.visibility),
            ):
                continue
            visible[int(row.id)] = PlaybookRef(
                playbook_id=int(row.id), key=str(row.key), name=str(row.name or "")
            )
        return visible

    async def role_presets(self, name: str) -> list[str]:
        row = (
            await self.session.execute(
                select(_ROLES.c.preset_subscriptions).where(_ROLES.c.name == name)
            )
        ).first()
        return _patterns(row.preset_subscriptions if row is not None else None)

    async def playbook_presets(self, playbook_id: int | None) -> list[str]:
        if playbook_id is None:
            return []
        template = await self.session.scalar(
            select(_PLAYBOOKS.c.template).where(_PLAYBOOKS.c.id == playbook_id)
        )
        if not isinstance(template, dict):
            return []
        return _patterns(template.get("preset_subscriptions"))


def _patterns(value: Any) -> list[str]:
    """JSONB 里存的是字符串数组；脏数据（老版本写入的非数组）一律当「没配」。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


__all__ = ["SqlRoleCatalog"]
