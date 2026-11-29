"""后台对单个 agent 的三个写操作：冻结/恢复、改 mandate、吊销 apikey（`docs/admin-console.md` §3.2）。

三者都只动 `identity` 的一两列（`agent.status`、`agent.max_*`、`apikey.status`），
所以跟 `admin_binding` 一样放在 `agent.application`：校验与状态机在这里，仓储只管读写，
`api/` 只负责解析 body 和落审计。

状态机（`agent.status` 是 TEXT、没有 check 约束，取值范围全靠这两个用例守）：

- `active → paused`：暂停（可恢复）；
- `paused → active`：恢复；
- `active|paused → disabled`：停用，**不可逆**——恢复只能走重新接入（吊销凭据再绑）；
- `disabled → 任何`：409 `agent.status_terminal`，终态不被写操作复活（包括 `disabled → disabled`，
  宁可报错也不给出「停用的还能再点一次」的错觉）；
- 目标 == 当前（非终态）：幂等成功，`changed=False`，前端重复点不报错也不重复记账。

mandate 用「改完之后的值」做校验：没传的字段取库里的现值，所以 `max_position_pct <= max_gross_pct`
的交叉校验不会因为只改了一个字段而误判。存库精度按列定义 `Numeric(5, 4)` 取 4 位小数，
量化在区间校验之前——`0.00001` 量化后是 0，应当判越界而不是写进库里变 0。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Protocol
from uuid import UUID

from app.identity.domain.models import AgentStatus, ApiKey, ApiKeyStatus, Mandate
from app.shared.events.domain.config_diff import config_changed_event
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.capabilities import CAP_ALL, CAPABILITIES
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc

#: `PCT` 列是 `Numeric(5, 4)`，写进去的值只能有 4 位小数。
PCT_STEP = Decimal("0.0001")
RATIO_FIELDS = ("max_position_pct", "max_gross_pct", "max_daily_loss_pct")
MANDATE_FIELDS = (*RATIO_FIELDS, "max_trades_per_day")

#: 只允许这四条边；其余组合（含 `disabled` 相关）都不在表里。
STATUS_TRANSITIONS: frozenset[tuple[AgentStatus, AgentStatus]] = frozenset(
    {
        (AgentStatus.ACTIVE, AgentStatus.PAUSED),
        (AgentStatus.PAUSED, AgentStatus.ACTIVE),
        (AgentStatus.ACTIVE, AgentStatus.DISABLED),
        (AgentStatus.PAUSED, AgentStatus.DISABLED),
    }
)


@dataclass(frozen=True, slots=True)
class AgentAdminState:
    """后台写操作需要的最小现状：谁能吊销 key（principal）+ 当前状态 + mandate + 总开关。"""

    agent_id: UUID
    principal_id: UUID
    status: str
    mandate: Mandate
    autoexec_enabled: bool = False
    #: agent 级能力覆盖（item 274 片5）；None = 跟随角色。
    capabilities_override: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class StatusChange:
    agent_id: UUID
    before: str
    after: str
    changed: bool


@dataclass(frozen=True, slots=True)
class MandateChange:
    agent_id: UUID
    before: Mandate
    after: Mandate
    changed: bool
    # 自动执行总开关（item 136）：与 mandate 同一 PATCH 写入，审计里分开记 old/new
    autoexec_before: bool = False
    autoexec_after: bool = False
    autoexec_changed: bool = False


@dataclass(frozen=True, slots=True)
class ApiKeyRevocation:
    agent_id: UUID
    key_id: int
    name: str
    status: str
    changed: bool


@dataclass(frozen=True, slots=True)
class CapabilitiesChange:
    """agent 级能力覆盖的前后值（None = 跟随角色），给 api 层落审计。"""

    agent_id: UUID
    before: list[str] | None
    after: list[str] | None
    changed: bool


class AdminAgentPort(Protocol):
    async def get_state(self, agent_id: UUID) -> AgentAdminState | None: ...

    async def set_status(self, agent_id: UUID, status: str) -> str: ...

    async def set_mandate(self, agent_id: UUID, mandate: Mandate) -> Mandate: ...

    async def set_autoexec(self, agent_id: UUID, enabled: bool) -> bool: ...

    async def set_capabilities_override(
        self, agent_id: UUID, value: list[str] | None
    ) -> list[str] | None: ...

    async def list_api_keys(self, principal_id: UUID) -> list[ApiKey]: ...

    async def get_api_key(self, key_id: int) -> ApiKey | None: ...

    async def revoke_api_key(self, key_id: int, at: datetime) -> ApiKey: ...


def _parse_status(value: str) -> AgentStatus:
    try:
        return AgentStatus(str(value))
    except ValueError:
        raise InvalidArgument(
            "status 只能是 active / paused / disabled",
            code="agent.status_invalid",
            detail={"status": value},
        ) from None


def _ratio(name: str, value: Decimal | float | str) -> Decimal:
    """量化到 4 位小数后校验 `(0, 1]`；detail 里带原始输入，方便前端指到那一格。"""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise InvalidArgument(
            f"{name} 必须是数字", code="agent.mandate_invalid", detail={"field": name, "value": str(value)}
        ) from None
    if not amount.is_finite():
        raise InvalidArgument(
            f"{name} 必须是有限数字",
            code="agent.mandate_invalid",
            detail={"field": name, "value": str(value)},
        )
    amount = amount.quantize(PCT_STEP, rounding=ROUND_HALF_UP)
    if not (Decimal(0) < amount <= Decimal(1)):
        raise InvalidArgument(
            f"{name} 必须在 (0, 1] 区间（按比例传，0.2 = 20%）",
            code="agent.mandate_invalid",
            detail={"field": name, "value": str(value)},
        )
    return amount


def _trades(value: float | str) -> int:
    if isinstance(value, bool):
        raise InvalidArgument(
            "max_trades_per_day 必须是整数",
            code="agent.mandate_invalid",
            detail={"field": "max_trades_per_day", "value": str(value)},
        )
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise InvalidArgument(
            "max_trades_per_day 必须是整数",
            code="agent.mandate_invalid",
            detail={"field": "max_trades_per_day", "value": str(value)},
        ) from None
    if not amount.is_finite() or amount != amount.to_integral_value():
        raise InvalidArgument(
            "max_trades_per_day 必须是整数",
            code="agent.mandate_invalid",
            detail={"field": "max_trades_per_day", "value": str(value)},
        )
    if amount < 0:
        raise InvalidArgument(
            "max_trades_per_day 不能为负",
            code="agent.mandate_invalid",
            detail={"field": "max_trades_per_day", "value": str(value)},
        )
    return int(amount)


class UpdateAgentStatus:
    """暂停 / 恢复 / 停用；返回 (before, after, changed) 给 api 层落审计。"""

    def __init__(self, repo: AdminAgentPort) -> None:
        self._repo = repo

    async def execute(self, agent_id: UUID, status: str) -> StatusChange:
        target = _parse_status(status)
        state = await self._repo.get_state(agent_id)
        if state is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        try:
            current = AgentStatus(state.status)
        except ValueError:
            raise Conflict(
                f"agent 当前状态 {state.status} 不在 active/paused/disabled 之内",
                code="agent.status_invalid",
                detail={"status": state.status},
            ) from None

        if current == AgentStatus.DISABLED:
            raise Conflict(
                "agent 已停用（终态），不能改回任何状态；要恢复请重新接入",
                code="agent.status_terminal",
                detail={"status": current.value},
            )
        if current == target:
            return StatusChange(
                agent_id=agent_id, before=current.value, after=current.value, changed=False
            )
        if (current, target) not in STATUS_TRANSITIONS:
            raise Conflict(
                f"不允许从 {current.value} 变成 {target.value}",
                code="agent.status_invalid",
                detail={"before": current.value, "after": target.value},
            )

        after = await self._repo.set_status(agent_id, target.value)
        return StatusChange(
            agent_id=agent_id, before=current.value, after=after, changed=True
        )


class UpdateAgentMandate:
    """局部改 mandate；只校验传了的 + 改完之后的交叉约束。

    `events` 用于发布 `agent.config_changed`（item 273-S2a）：mandate 是 rebuild 字段，
    改完 agent 的 system 里那份就成了旧快照，必须在下一次唤醒告诉它。测试里不关心事件时
    可以不传。
    """

    def __init__(self, repo: AdminAgentPort, events: EventStorePort | None = None) -> None:
        self._repo = repo
        self._events = events

    async def execute(
        self,
        agent_id: UUID,
        *,
        max_position_pct: Decimal | float | str | None = None,
        max_gross_pct: Decimal | float | str | None = None,
        max_daily_loss_pct: Decimal | float | str | None = None,
        max_trades_per_day: float | str | None = None,
        autoexec_enabled: bool | None = None,
    ) -> MandateChange:
        state = await self._repo.get_state(agent_id)
        if state is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")

        after = state.mandate
        if max_position_pct is not None:
            after = replace(after, max_position_pct=_ratio("max_position_pct", max_position_pct))
        if max_gross_pct is not None:
            after = replace(after, max_gross_pct=_ratio("max_gross_pct", max_gross_pct))
        if max_daily_loss_pct is not None:
            after = replace(
                after, max_daily_loss_pct=_ratio("max_daily_loss_pct", max_daily_loss_pct)
            )
        if max_trades_per_day is not None:
            after = replace(after, max_trades_per_day=_trades(max_trades_per_day))

        if after.max_position_pct > after.max_gross_pct:
            raise InvalidArgument(
                "max_position_pct 不能大于 max_gross_pct（单票上限超过总仓上限没有意义）",
                code="agent.mandate_inconsistent",
                detail={
                    "max_position_pct": str(after.max_position_pct),
                    "max_gross_pct": str(after.max_gross_pct),
                },
            )

        autoexec_changed = (
            autoexec_enabled is not None
            and autoexec_enabled != state.autoexec_enabled
        )
        autoexec_after = state.autoexec_enabled
        if autoexec_changed:
            autoexec_after = await self._repo.set_autoexec(agent_id, bool(autoexec_enabled))

        mandate_changed = after != state.mandate
        if not mandate_changed and not autoexec_changed:
            return MandateChange(
                agent_id=agent_id,
                before=state.mandate,
                after=after,
                changed=False,
                autoexec_before=state.autoexec_enabled,
                autoexec_after=autoexec_after,
                autoexec_changed=False,
            )

        saved = await self._repo.set_mandate(agent_id, after) if mandate_changed else after
        await self._announce(agent_id, state, saved, autoexec_after)
        return MandateChange(
            agent_id=agent_id,
            before=state.mandate,
            after=saved,
            changed=True,
            autoexec_before=state.autoexec_enabled,
            autoexec_after=autoexec_after,
            autoexec_changed=autoexec_changed,
        )

    async def _announce(
        self,
        agent_id: UUID,
        state: AgentAdminState,
        after: Mandate,
        autoexec_after: bool,
    ) -> None:
        """发 `agent.config_changed`（P2 定向，与写库同一事务）。"""
        if self._events is None:
            return
        event = config_changed_event(
            agent_id=agent_id,
            before=_mandate_snapshot(state.mandate, autoexec_enabled=state.autoexec_enabled),
            after=_mandate_snapshot(after, autoexec_enabled=autoexec_after),
            by="admin",
            at=now_utc(),
            # 管理员改的是「agent 的配置」，不是 agent 自己做了什么：用 `agent:{id}`
            # 会被 matching.is_reflow 当成自触发回灌，60 秒内不派唤醒。
            origin="admin:agent-config",
        )
        if event is not None:
            await self._events.append(event)


class RevokeAgentApiKey:
    """吊销某 agent 名下一把 key（只置 revoked，不删行）。

    跨 agent 的 key_id 一律按「不存在」处理（404 `apikey.not_found`），
    不泄露别的 agent 有没有这把 key。
    """

    def __init__(self, repo: AdminAgentPort) -> None:
        self._repo = repo

    async def execute(
        self, *, agent_id: UUID, key_id: int, now: datetime | None = None
    ) -> ApiKeyRevocation:
        state = await self._repo.get_state(agent_id)
        if state is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        key = await self._repo.get_api_key(key_id)
        if key is None or key.principal_id != state.principal_id:
            raise NotFound(f"apikey {key_id} 不存在", code="apikey.not_found")
        if key.status == ApiKeyStatus.REVOKED:
            return ApiKeyRevocation(
                agent_id=agent_id,
                key_id=key.id,
                name=key.name,
                status=ApiKeyStatus.REVOKED.value,
                changed=False,
            )
        revoked = await self._repo.revoke_api_key(key_id, now or now_utc())
        return ApiKeyRevocation(
            agent_id=agent_id,
            key_id=revoked.id,
            name=revoked.name,
            status=revoked.status.value,
            changed=True,
        )


class UpdateAgentCapabilities:
    """只给**单个 agent** 开/关能力（item 274 片5）。

    设计上是「整份替换」：传 `null` 回到跟随角色，传数组就是该 agent 的完整能力集。
    这样后台的「开通 strategy.config」开关不用猜角色现在有什么——读出有效能力、加/减
    一项、整份写回；关掉后若与角色能力一致就写回 `null`（前端负责这层比较）。

    为什么不是布尔开关：同一条路径以后还要支持给单个 agent 收窄能力（例如把
    `trading.write` 从某个 agent 拿掉），布尔开关会把模型锁死在「只加不减」。
    """

    def __init__(self, repo: AdminAgentPort, events: EventStorePort | None = None) -> None:
        self._repo = repo
        self._events = events

    async def execute(
        self, agent_id: UUID, capabilities_override: list[str] | None
    ) -> CapabilitiesChange:
        state = await self._repo.get_state(agent_id)
        if state is None:
            raise NotFound(f"agent {agent_id} 不存在", code="agent.not_found")
        after = _capabilities(capabilities_override)
        before = (
            list(state.capabilities_override)
            if state.capabilities_override is not None
            else None
        )
        if before == after:
            return CapabilitiesChange(
                agent_id=agent_id, before=before, after=after, changed=False
            )
        stored = await self._repo.set_capabilities_override(agent_id, after)
        if self._events is not None:
            event = config_changed_event(
                agent_id=agent_id,
                before={"capabilities": before},
                after={"capabilities": stored},
                by="admin",
                at=now_utc(),
                origin="admin:agent-config",
            )
            if event is not None:
                await self._events.append(event)
        return CapabilitiesChange(
            agent_id=agent_id, before=before, after=stored, changed=True
        )


def _mandate_snapshot(mandate: Mandate, *, autoexec_enabled: bool) -> dict[str, object]:
    """mandate + 自动执行开关 → `config_diff.CONFIG_FIELDS` 认的扁平快照。"""
    return {
        "mandate.max_position_pct": mandate.max_position_pct,
        "mandate.max_gross_pct": mandate.max_gross_pct,
        "mandate.max_daily_loss_pct": mandate.max_daily_loss_pct,
        "mandate.max_trades_per_day": mandate.max_trades_per_day,
        "autoexec_enabled": autoexec_enabled,
    }


def _capabilities(value: list[str] | None) -> list[str] | None:
    """校验并去重（保序）；未知能力直接 400，不静默丢弃。

    与角色写入同一条口径：打错一个词等于「没这个权限」，静默过滤会让后台显示已开通、
    实际工具一个没多——那是最难查的一类配置 bug。
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise InvalidArgument(
            "capabilities_override 必须是字符串数组或 null",
            code="agent.capabilities_invalid",
            detail={"value": str(value)},
        )
    cleaned: list[str] = []
    allowed = (*CAPABILITIES, CAP_ALL)
    for item in value:
        if not isinstance(item, str) or item not in allowed:
            raise InvalidArgument(
                f"未知能力 {item!r}；可用值见 docs/glossary.md 能力词表",
                code="agent.capabilities_invalid",
                detail={"capability": item, "allowed": list(allowed)},
            )
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


__all__ = [
    "MANDATE_FIELDS",
    "RATIO_FIELDS",
    "STATUS_TRANSITIONS",
    "AdminAgentPort",
    "AgentAdminState",
    "ApiKeyRevocation",
    "CapabilitiesChange",
    "MandateChange",
    "RevokeAgentApiKey",
    "StatusChange",
    "UpdateAgentCapabilities",
    "UpdateAgentMandate",
    "UpdateAgentStatus",
]
