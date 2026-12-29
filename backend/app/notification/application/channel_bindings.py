"""agent 渠道绑定的读写用例（设计 `docs/design/channel-config-surface.md` §4.2/§4.5，S3）。

**per-agent**：一个 agent 绑哪个飞书/企微会话（私聊用户 or 群）由这几条用例管，
平台级凭据归 `channel_app`（S2，`channel_apps.py`）。写前校验放在这里，不放在 api：

- provider 必须在 `CHANNEL_PROVIDERS` 里；
- 该 provider 的应用凭据必须配全，否则 409（页面先引导去 `/admin/channels`）；
- `target_type`（user|group）决定存库的 `external_type`（user|chat），
  `target_id` 是 open_id / chat_id，落成 `channel_binding.external_id`；
- `reply_mode` 必须是 `REPLY_MODES` 之一（脏值不静默按 mirror 处理）；
- 同一外部会话已有启用绑定 → 409（一个会话不能喂两个 agent）；
- 同一 agent 已有启用出站绑定 → 先休眠旧的再建新的（「多 IM 单选」，开新关旧）。

**掩码**：列表/详情只回 `external_id_masked`（前 4 后 4），不回原文——open_id /
chat_id 足够定位到人/群，不需要整段外泄给前端。渠道密钥不在这里出现（只在
`channel_app`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.notification.application.channel_apps import ResolvedApp, resolve
from app.notification.domain.channels import (
    CAPABILITY_ROOM_INBOUND,
    CHANNEL_PROVIDERS,
    CHANNEL_TARGET_TYPES,
    ChannelBinding,
    ChannelBindingConflict,
    ChannelIdentity,
    ChannelProviderUnconfigured,
    external_type_for_target,
    provider_spec,
    target_type_for_external,
)
from app.notification.domain.delivery import REPLY_MODES
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso

__all__ = [
    "CreateBinding",
    "DisableBinding",
    "ListAgentBindings",
    "UpdateBinding",
    "binding_item",
    "mask_external_id",
]

#: 绑定目标固定是 agent（room/user 目标走别的入口，本片不做）
TARGET_KIND_AGENT = "agent"

#: 绑定的展示名长度与 open_id 上限同量级，够用即可
_EXTERNAL_ID_MAX = 512
_EXTERNAL_NAME_MAX = 255


def mask_external_id(value: str) -> str:
    """外部 id 掩码：前 4 后 4。太短（无信息量）就整体省略。"""
    text = (value or "").strip()
    if len(text) <= 8:
        return "…" if text else ""
    return f"{text[:4]}…{text[-4:]}"


def binding_item(binding: ChannelBinding) -> dict[str, Any]:
    return {
        "id": binding.id,
        "provider": binding.channel,
        "target_type": target_type_for_external(binding.external_type),
        "external_type": binding.external_type,
        "external_id_masked": mask_external_id(binding.external_id),
        "external_name": binding.external_name,
        "target_kind": binding.target_kind,
        "target_id": binding.target_id,
        "direction": binding.direction,
        "reply_mode": binding.reply_mode,
        "notify": binding.notify,
        "enabled": binding.enabled,
        "created_at": to_beijing_iso(binding.created_at),
        "updated_at": to_beijing_iso(binding.updated_at),
    }


def identity_item(identity: ChannelIdentity) -> dict[str, Any]:
    """「我的身份」只回掩码：open_id 能定位到人，不需要整段外泄给前端。"""
    return {
        "provider": identity.channel,
        "external_user_id_masked": mask_external_id(identity.external_user_id),
        "display_name": identity.display_name,
        "trusted": identity.trusted,
    }


def _checked_provider(provider: str) -> str:
    try:
        return provider_spec(provider).provider
    except ValueError as exc:
        raise InvalidArgument(
            f"未知渠道 provider: {provider}",
            code="channel.unknown_provider",
            detail={"provider": provider},
        ) from exc


def _checked_target_type(target_type: str) -> str:
    if target_type not in CHANNEL_TARGET_TYPES:
        raise InvalidArgument(
            f"target_type 只能是 {' / '.join(CHANNEL_TARGET_TYPES)}",
            code="channel.unknown_target_type",
            detail={"target_type": target_type},
        )
    return target_type


def _checked_external_id(external_id: str) -> str:
    text = (external_id or "").strip()
    if not text:
        raise InvalidArgument(
            "target_id 不能为空（私聊填 open_id，群填 chat_id）",
            code="channel.external_id_empty",
        )
    if len(text) > _EXTERNAL_ID_MAX:
        raise InvalidArgument(
            f"target_id 超过 {_EXTERNAL_ID_MAX} 字符",
            code="channel.external_id_too_long",
        )
    return text


def _checked_reply_mode(reply_mode: str) -> str:
    if reply_mode not in REPLY_MODES:
        raise InvalidArgument(
            f"reply_mode 只能是 {' / '.join(REPLY_MODES)}",
            code="channel.unknown_reply_mode",
            detail={"reply_mode": reply_mode},
        )
    return reply_mode


def _checked_external_name(external_name: str | None) -> str | None:
    """展示名：空白归一成 None，避免列表里出现「 」这种看不见的占位。"""
    if external_name is None:
        return None
    text = external_name.strip()
    if len(text) > _EXTERNAL_NAME_MAX:
        raise InvalidArgument(
            f"external_name 超过 {_EXTERNAL_NAME_MAX} 字符",
            code="channel.external_name_too_long",
        )
    return text or None


def _direction_for(provider: str, external_type: str) -> str:
    """群绑定按 provider 能力定方向：不支持群入站（企微自建应用）就只出站。"""
    if external_type != "chat":
        return "both"
    spec = provider_spec(provider)
    return "both" if CAPABILITY_ROOM_INBOUND in spec.supports else "outbound"


async def _ensure_configured(
    session: AsyncSession, provider: str, config: Settings
) -> ResolvedApp:
    """写前校验：凭据不全就不能配绑定（任务口径，409）。

    设计 §9 S3 原注「建绑定不阻塞」指的是凭据配好后才能测消息；这里按 owner
    在 S3 任务里明确的要求收紧为 409，页面同时把「新增绑定」置灰并链到
    `/admin/channels`，避免配出一条永远收不到消息的绑定。
    """
    app = await resolve(session, provider, config=config)
    if app.configured:
        return app
    raise ChannelProviderUnconfigured(
        f"{provider_spec(provider).label} 未配置应用凭据，无法配置绑定",
        detail={"provider": provider, "missing": list(app.missing)},
    )


async def _ensure_agent(
    repository: SqlChannelRepository, agent_id: UUID
) -> UUID | None:
    """agent 必须存在（活着）；返回归属用户，平台公共 agent 返回 None。"""
    owner = await repository.agent_owner(agent_id)
    if owner is not None:
        return owner
    if not await repository.agent_exists(agent_id):
        raise NotFound("Agent 不存在", detail={"agent_id": str(agent_id)})
    return None


def _binding_owner(owner: UUID | None, actor_id: UUID | str | None) -> UUID:
    """绑定的主人：优先 agent 归属用户，平台公共 agent 落在配置它的管理员名下。

    `channel_binding.owner_user_id` 是 NOT NULL；平台公共 agent（dev/历史数据）
    没有归属用户，强行拒绝会让这类 agent 完全无法配渠道。落管理员只是占位，
    归属校验（S4）仍按 agent 的 owner 走，不按绑定行的 owner 授权。
    """
    if owner is not None:
        return owner
    if actor_id is None:
        raise Conflict(
            "平台公共 agent 没有归属用户，无法创建渠道绑定",
            code="channel.binding_owner_missing",
        )
    return UUID(str(actor_id))


@dataclass(slots=True)
class ListAgentBindings:
    """一个 agent 的绑定 + 各 provider 的配置状态（页面据此置灰「新增」）。"""

    session: AsyncSession
    config: Settings | None = None

    @property
    def _config(self) -> Settings:
        return self.config or settings

    async def execute(self, agent_id: UUID) -> dict[str, Any]:
        repository = SqlChannelRepository(self.session)
        owner = await _ensure_agent(repository, agent_id)

        bindings = await repository.list_bindings(
            target_kind=TARGET_KIND_AGENT,
            target_id=str(agent_id),
            limit=200,
        )
        # 「我的身份」：agent 归属用户的 channel_identity（只读；写入口在 S5 配对码）。
        # 平台公共 agent 没有归属用户，返回空列表而不是猜一个。
        identities = (
            await repository.list_identities(user_id=owner, limit=200)
            if owner is not None
            else []
        )
        providers = []
        for provider in CHANNEL_PROVIDERS:
            spec = provider_spec(provider)
            app = await resolve(self.session, provider, config=self._config)
            providers.append(
                {
                    "provider": provider,
                    "label": spec.label,
                    "state": app.state,
                    "configured": app.configured,
                    "enabled": app.enabled,
                    "source": app.source,
                    "missing": list(app.missing),
                    "capabilities": sorted(spec.supports),
                }
            )

        return {
            "agent_id": str(agent_id),
            "bindings": [binding_item(binding) for binding in bindings],
            "identities": [identity_item(identity) for identity in identities],
            "providers": providers,
            "reply_modes": list(REPLY_MODES),
            "target_types": list(CHANNEL_TARGET_TYPES),
            "as_of": to_beijing_iso(now_utc()),
        }


@dataclass(slots=True)
class CreateBinding:
    """新建一条 agent 绑定；启用时按「多 IM 单选」休眠该 agent 的旧出站绑定。"""

    session: AsyncSession
    config: Settings | None = None

    @property
    def _config(self) -> Settings:
        return self.config or settings

    async def execute(
        self,
        agent_id: UUID,
        *,
        provider: str,
        target_type: str,
        target_id: str,
        reply_mode: str = "mirror",
        enabled: bool = True,
        external_name: str | None = None,
        actor_id: UUID | str | None = None,
        actor: str = "admin",
    ) -> tuple[ChannelBinding, int]:
        checked_provider = _checked_provider(provider)
        external_type = external_type_for_target(_checked_target_type(target_type))
        external_id = _checked_external_id(target_id)
        checked_reply_mode = _checked_reply_mode(reply_mode)
        name = _checked_external_name(external_name)

        repository = SqlChannelRepository(self.session)
        owner = await _ensure_agent(repository, agent_id)
        await _ensure_configured(self.session, checked_provider, self._config)

        deactivated = 0
        if enabled:
            existing = await repository.enabled_external_binding(
                channel=checked_provider,
                external_type=external_type,
                external_id=external_id,
            )
            if existing is not None:
                raise ChannelBindingConflict(
                    "该外部会话已绑定到其它目标，先解绑再重试",
                    detail={
                        "provider": checked_provider,
                        "external_type": external_type,
                        "existing_binding_id": existing.id,
                        "existing_target_kind": existing.target_kind,
                        "existing_target_id": existing.target_id,
                    },
                )
            # 先关旧再插新：部分唯一索引要求同一 target 至多一条启用出站绑定。
            deactivated = await repository.deactivate_outbound(
                target_kind=TARGET_KIND_AGENT, target_id=str(agent_id)
            )

        try:
            binding = await repository.create_binding(
                owner_user_id=_binding_owner(owner, actor_id),
                channel=checked_provider,
                external_type=external_type,
                external_id=external_id,
                external_name=name,
                target_kind=TARGET_KIND_AGENT,
                target_id=str(agent_id),
                direction=_direction_for(checked_provider, external_type),
                reply_mode=checked_reply_mode,
                enabled=enabled,
                created_by=actor,
            )
        except IntegrityError as exc:
            # 唯一索引兜底（并发建同会话绑定 / 同 target 重复行）
            raise ChannelBindingConflict(
                "绑定写入冲突，请刷新后重试",
                detail={"provider": checked_provider},
            ) from exc
        return binding, deactivated


@dataclass(slots=True)
class UpdateBinding:
    """改 reply_mode / 启停 / 展示名；启用时同样按「开新关旧」处理。"""

    session: AsyncSession
    config: Settings | None = None

    @property
    def _config(self) -> Settings:
        return self.config or settings

    async def execute(
        self,
        agent_id: UUID,
        binding_id: int,
        *,
        reply_mode: str | None = None,
        enabled: bool | None = None,
        notify: bool | None = None,
        update_name: bool = False,
        external_name: str | None = None,
    ) -> tuple[ChannelBinding, int]:
        repository = SqlChannelRepository(self.session)
        current = await self._load(repository, agent_id, binding_id)

        checked_reply_mode = (
            current.reply_mode if reply_mode is None else _checked_reply_mode(reply_mode)
        )
        next_enabled = current.enabled if enabled is None else enabled
        next_notify = current.notify if notify is None else notify
        next_name = (
            _checked_external_name(external_name)
            if update_name
            else current.external_name
        )

        deactivated = 0
        if next_enabled and not current.enabled:
            # 从停用切回启用：凭据要齐，且不能和同会话的另一条启用绑定打架。
            await _ensure_configured(self.session, current.channel, self._config)
            existing = await repository.enabled_external_binding(
                channel=current.channel,
                external_type=current.external_type,
                external_id=current.external_id,
                exclude_id=current.id,
            )
            if existing is not None:
                raise ChannelBindingConflict(
                    "该外部会话已绑定到其它目标，先解绑再启用",
                    detail={
                        "provider": current.channel,
                        "existing_binding_id": existing.id,
                    },
                )
            deactivated = await repository.deactivate_outbound(
                target_kind=TARGET_KIND_AGENT,
                target_id=str(agent_id),
                exclude_id=current.id,
            )

        try:
            updated = await repository.update_binding(
                current.id,
                reply_mode=checked_reply_mode,
                enabled=next_enabled,
                external_name=next_name,
                notify=next_notify,
            )
        except IntegrityError as exc:
            raise ChannelBindingConflict(
                "绑定写入冲突，请刷新后重试",
                detail={"provider": current.channel},
            ) from exc
        if updated is None:
            raise NotFound("绑定不存在", detail={"binding_id": binding_id})
        return updated, deactivated

    async def _load(
        self,
        repository: SqlChannelRepository,
        agent_id: UUID,
        binding_id: int,
    ) -> ChannelBinding:
        binding = await repository.binding(binding_id)
        # 别人的绑定一律 404：不确认存在性（设计 §4.4「越权 404」）
        if (
            binding is None
            or binding.target_kind != TARGET_KIND_AGENT
            or binding.target_id != str(agent_id)
        ):
            raise NotFound("绑定不存在", detail={"binding_id": binding_id})
        return binding


@dataclass(slots=True)
class DisableBinding:
    """软解绑：置 `enabled=false`，历史行留着（审计/排障要能追）。"""

    session: AsyncSession
    config: Settings | None = None

    @property
    def _config(self) -> Settings:
        return self.config or settings

    async def execute(self, agent_id: UUID, binding_id: int) -> ChannelBinding:
        repository = SqlChannelRepository(self.session)
        binding = await repository.binding(binding_id)
        if (
            binding is None
            or binding.target_kind != TARGET_KIND_AGENT
            or binding.target_id != str(agent_id)
        ):
            raise NotFound("绑定不存在", detail={"binding_id": binding_id})
        if not binding.enabled:
            return binding
        updated = await repository.update_binding(
            binding.id,
            reply_mode=binding.reply_mode,
            enabled=False,
            external_name=binding.external_name,
        )
        if updated is None:
            raise NotFound("绑定不存在", detail={"binding_id": binding_id})
        return updated
