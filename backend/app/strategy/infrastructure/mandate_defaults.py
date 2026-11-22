"""「初始配额」默认值读取：配置中心 `risk.default.*` → 新建角色时的 mandate 默认。

口径（2026-11-22 owner 决策，见 `docs/risk-control.md` §四）：
平台不做实时限额风控，风控口径由每个 agent 的 mandate 决定；管理端只配**新建角色**
的初始配额。所以这里只读配置表，不参与任何实时拦截。

不缓存：新建角色是低频写操作，读一次 4 行比维护「配置改了就失效」的缓存便宜，
且改完配置下一次新建立即生效，不用等 TTL。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.models import ConfigEntry
from app.strategy.domain.models import MANDATE_CONFIG_KEYS
from app.system.domain.config import SCOPE_GLOBAL


class SqlMandateDefaults:
    """实现 `app.strategy.application.roles.MandateDefaultsPort`。

    返回 `{配置键: 值}`，缺失的键不出现——由 `resolve_mandate_defaults` 用兜底常量补。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_mandate_defaults(self) -> dict[str, Any]:
        keys = list(MANDATE_CONFIG_KEYS.values())
        stmt = select(ConfigEntry).where(
            ConfigEntry.key.in_(keys), ConfigEntry.scope == SCOPE_GLOBAL
        )
        rows = (await self._session.execute(stmt)).scalars()
        return {row.key: row.value for row in rows}


__all__ = ["SqlMandateDefaults"]
