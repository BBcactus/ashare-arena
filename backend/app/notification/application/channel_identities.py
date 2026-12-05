"""配对码与渠道身份的用例（S5，设计 `docs/design/channel-config-surface.md` §4.4）。

三类调用方共用这一层：

- **owner / admin 生成配对码**（`IssueLinkCode`）：只落 `channel_link_code`，返回
  一次明文码 + 过期时间 + deep link；列表/审计永远不回码。
- **入站消息本身就是配对码**（`PairByLinkCode`）：在身份判定之前消费码，校验
  归属与会话冲突，原子建 `channel_identity(source=code, trusted=true)` +
  `channel_binding(source=code)`。失败按固定文案拒收，不泄露「码存在但过期了」
  这类口径。
- **管理员改信任 / 解除映射**（`SetIdentity` / `DeleteIdentity`）。

配对码是 bearer secret：不落日志、不进审计 detail、不回列表。限流用进程内
计数（Redis 未接，单进程部署下有效；多 worker 时最坏放大到 N 倍上限，见
`docs/roadmap.md` 的已知缺口）。
"""

from __future__ import annotations

import secrets
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.notification.application.channel_apps import resolve
from app.notification.application.channel_bindings import (
    TARGET_KIND_AGENT,
    _ensure_agent,
    _ensure_configured,
    mask_external_id,
)
from app.notification.domain.channels import (
    CHANNEL_LINK_CODE_ALPHABET,
    CHANNEL_LINK_CODE_LENGTH,
    CHANNEL_LINK_CODE_TTL_MINUTES,
    ChannelBinding,
    ChannelBindingConflict,
    ChannelIdentity,
    ChannelIdentityInUse,
    InboundMessage,
    InboundRejected,
    normalize_link_code,
    provider_spec,
)
from app.notification.domain.ports import ChannelPairingPort
from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso

__all__ = [
    "DeleteIdentity",
    "IdentityUpdate",
    "IssueLinkCode",
    "LinkCodeIssued",
    "PairByLinkCode",
    "PairOutcome",
    "RevokeLinkCode",
    "SetIdentity",
    "link_code_deep_link",
]

#: 一分钟内同一外部用户最多失败几次（设计 §4.4）
PAIRING_MAX_FAILURES = 5
_PAIRING_WINDOW_SECONDS = 60

#: 进程内失败窗口：open_id → 最近失败时间。不落库（失败尝试不是业务事实，
#: 落库会让暴力猜测变成写放大）；重启清零是可接受的松弛。
_PAIRING_FAILURES: dict[str, deque[float]] = {}

#: 码空间冲突时的重试次数（32^12，实际不会撞，兜底而已）
_CODE_RETRIES = 3


def _parse_uuid(value: str) -> UUID | None:
    try:
        return UUID(value)
    except (TypeError, ValueError):
        return None


def _generate_code() -> str:
    return "".join(
        secrets.choice(CHANNEL_LINK_CODE_ALPHABET)
        for _ in range(CHANNEL_LINK_CODE_LENGTH)
    )


def link_code_deep_link(provider: str, app_id: str | None) -> str | None:
    """打开与 bot 的单聊（飞书支持 `applink` 直达；企微自建应用没有通用入口）。"""
    if provider == "feishu" and app_id:
        return f"https://applink.feishu.cn/client/bot/open?appId={app_id}"
    return None


@dataclass(frozen=True, slots=True)
class LinkCodeIssued:
    code: str
    expires_at: datetime
    deep_link: str | None
    provider: str
    external_type: str


@dataclass(slots=True)
class IssueLinkCode:
    """生成一次性配对码；owner 路径与 admin 路径共用。"""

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
        external_type: str,
        actor_id: UUID | str | None,
        owner_only_user_id: UUID | None = None,
    ) -> LinkCodeIssued:
        try:
            checked_provider = provider_spec(provider).provider
        except ValueError as exc:
            raise InvalidArgument(
                f"未知渠道 provider: {provider}",
                code="channel.unknown_provider",
                detail={"provider": provider},
            ) from exc
        if external_type not in ("user", "chat"):
            raise InvalidArgument(
                "external_type 只能是 user（单聊）/ chat（群）",
                code="channel.unknown_external_type",
                detail={"external_type": external_type},
            )

        repository = SqlChannelRepository(self.session)
        owner = await _ensure_agent(repository, agent_id)
        if owner_only_user_id is not None and owner != owner_only_user_id:
            # owner 路径：别人的 agent 一律 404，不确认存在性（设计 §4.3）
            raise NotFound("agent 不存在", code="agent.not_owned")
        if owner is None and actor_id is None:
            raise Conflict(
                "平台公共 agent 没有归属用户，无法生成配对码",
                code="channel.link_code_owner_missing",
            )
        await _ensure_configured(self.session, checked_provider, self._config)
        app = await resolve(self.session, checked_provider, config=self._config)

        expires_at = now_utc() + timedelta(minutes=CHANNEL_LINK_CODE_TTL_MINUTES)
        user_id = owner if owner is not None else UUID(str(actor_id))
        for _ in range(_CODE_RETRIES):
            code = _generate_code()
            try:
                await repository.create_link_code(
                    code=code,
                    provider=checked_provider,
                    user_id=user_id,
                    target_kind=TARGET_KIND_AGENT,
                    target_id=str(agent_id),
                    external_type=external_type,
                    expires_at=expires_at,
                )
            except IntegrityError:
                continue
            return LinkCodeIssued(
                code=code,
                expires_at=expires_at,
                deep_link=link_code_deep_link(checked_provider, app.app_id),
                provider=checked_provider,
                external_type=external_type,
            )
        raise Conflict(
            "配对码生成冲突，请重试",
            code="channel.link_code_conflict",
        )


@dataclass(slots=True)
class RevokeLinkCode:
    """撤销未使用的码：已消费/过期/别人的码一律 404。"""

    session: AsyncSession

    async def execute(
        self, agent_id: UUID, code: str, *, user_id: UUID
    ) -> str:
        normalized = normalize_link_code(code)
        repository = SqlChannelRepository(self.session)
        if normalized is None:
            raise NotFound("配对码不存在", code="channel.link_code_not_found")
        row = await repository.link_code(normalized)
        if (
            row is None
            or row.user_id != user_id
            or row.target_kind != TARGET_KIND_AGENT
            or row.target_id != str(agent_id)
            or row.consumed_at is not None
        ):
            raise NotFound("配对码不存在", code="channel.link_code_not_found")
        if not await repository.revoke_link_code(code=normalized, user_id=user_id):
            raise NotFound("配对码不存在", code="channel.link_code_not_found")
        return normalized


@dataclass(frozen=True, slots=True)
class PairOutcome:
    agent_id: UUID
    agent_name: str
    binding: ChannelBinding
    user_id: UUID


def _rejected(message: InboundMessage, reason: str, detail: str) -> InboundRejected:
    return InboundRejected(
        detail,
        detail={
            "reason": reason,
            "channel": message.channel,
            "chat_id": message.chat_id,
            "external_message_id": message.external_message_id,
        },
    )


def _failures_for(external_user_id: str, now: datetime) -> deque[float]:
    stamps = _PAIRING_FAILURES.setdefault(external_user_id, deque())
    cutoff = now.timestamp() - _PAIRING_WINDOW_SECONDS
    while stamps and stamps[0] < cutoff:
        stamps.popleft()
    return stamps


def _record_failure(external_user_id: str, now: datetime) -> None:
    _failures_for(external_user_id, now).append(now.timestamp())


def _clear_failures(external_user_id: str) -> None:
    _PAIRING_FAILURES.pop(external_user_id, None)


class PairByLinkCode:
    """一条「正文就是配对码」的入站消息 → 建身份 + 绑定（或固定文案拒收）。

    **必须在身份判定之前调用**（`feishu_inbound.py` 的 ② 之前）：新用户第一次
    发码时还没有 `channel_identity`，先走身份判定会被 `identity_unknown` 拒掉。
    """

    def __init__(self, repository: ChannelPairingPort, *, now: datetime | None = None) -> None:
        self.repo = repository
        self._now = now

    @staticmethod
    def looks_like_code(text: str) -> bool:
        return normalize_link_code(text) is not None

    async def attempt(self, message: InboundMessage) -> PairOutcome | None:
        code = normalize_link_code(message.text or "")
        if code is None:
            return None

        now = self._now or now_utc()
        sender = message.sender_external_id
        failures = _failures_for(sender, now)
        if len(failures) >= PAIRING_MAX_FAILURES:
            raise _rejected(
                message,
                "link_code_rate_limited",
                "配对尝试过于频繁，请稍后再试",
            )

        row = await self.repo.link_code(code)
        if row is None or not row.is_usable(provider=message.channel, now=now):
            _record_failure(sender, now)
            raise _rejected(message, "link_code_invalid", "配对码无效或已过期")

        agent_id = _parse_uuid(row.target_id)
        if row.target_kind != TARGET_KIND_AGENT or agent_id is None:
            _record_failure(sender, now)
            raise _rejected(message, "link_code_invalid", "配对码无效或已过期")

        owner = await self.repo.agent_owner(agent_id)
        name = await self.repo.agent_name(agent_id)
        # 归属校验：码是发给某个 owner 的，agent 必须仍归他（防 owner 变更后旧码越权）
        if owner is None or name is None or owner != row.user_id:
            _record_failure(sender, now)
            raise _rejected(message, "link_code_invalid", "配对码无效或已过期")

        # 外部会话标识：群用 chat_id，单聊用发件人 open_id（与「我的身份」同一口径）
        if row.external_type == "chat":
            if message.chat_type != "group":
                _record_failure(sender, now)
                raise _rejected(message, "link_code_chat_mismatch", "这个配对码是给群用的")
            external_id = message.chat_id
        else:
            if message.chat_type != "p2p":
                _record_failure(sender, now)
                raise _rejected(message, "link_code_chat_mismatch", "这个配对码是给单聊用的")
            external_id = sender

        identity = await self.repo.identity_for(
            channel=message.channel, external_user_id=sender
        )
        if identity is not None and identity.user_id != row.user_id:
            _record_failure(sender, now)
            raise _rejected(
                message, "identity_conflict", "这个外部账号已绑定其他平台用户"
            )

        existing = await self.repo.enabled_external_binding(
            channel=message.channel,
            external_type=row.external_type,
            external_id=external_id,
        )
        if existing is not None and not (
            existing.target_kind == TARGET_KIND_AGENT
            and existing.target_id == str(agent_id)
        ):
            _record_failure(sender, now)
            raise _rejected(
                message,
                "chat_bound_elsewhere",
                "这个会话已绑定其他 agent，请先在对应 agent 详情页解绑",
            )

        # 同一 agent 只能有一条启用出站绑定（设计 §4.4：multi-IM 单选）
        outbound = await self.repo.outbound_binding(
            channel=message.channel,
            target_kind=TARGET_KIND_AGENT,
            target_id=agent_id,
        )
        if outbound is not None and not (
            outbound.external_type == row.external_type
            and outbound.external_id == external_id
        ):
            _record_failure(sender, now)
            raise _rejected(
                message,
                "target_already_bound",
                "这个 agent 已连接其他会话，请先在 agent 详情页解绑",
            )

        consumed = await self.repo.consume_link_code(
            code=code, provider=message.channel, now=now
        )
        if consumed is None:
            # 并发下另一个请求先消费了：按无效处理，不重复建绑定
            _record_failure(sender, now)
            raise _rejected(message, "link_code_invalid", "配对码无效或已过期")

        await self.repo.trust_identity(
            channel=message.channel,
            external_user_id=sender,
            user_id=row.user_id,
            source="code",
        )
        binding = existing
        if binding is None:
            try:
                binding = await self.repo.create_binding(
                    owner_user_id=row.user_id,
                    channel=message.channel,
                    external_type=row.external_type,
                    external_id=external_id,
                    external_name=None,
                    target_kind=TARGET_KIND_AGENT,
                    target_id=str(agent_id),
                    direction="both",
                    reply_mode="mirror",
                    enabled=True,
                    created_by=f"owner:{row.user_id}",
                    source="code",
                )
            except IntegrityError as exc:
                raise ChannelBindingConflict(
                    "绑定写入冲突，请重试",
                    detail={"provider": message.channel},
                ) from exc
        await self.repo.set_link_code_binding(code=code, binding_id=binding.id)
        _clear_failures(sender)
        return PairOutcome(
            agent_id=agent_id, agent_name=name, binding=binding, user_id=row.user_id
        )


@dataclass(slots=True)
class SetIdentity:
    """管理员改 trusted / display_name（设计 §4.2 身份写）。"""

    session: AsyncSession

    async def execute(
        self,
        identity_id: int,
        *,
        trusted: bool | None = None,
        display_name: str | None = None,
        update_name: bool = False,
    ) -> tuple[ChannelIdentity, ChannelIdentity]:
        repository = SqlChannelRepository(self.session)
        before = await repository.identity(identity_id)
        if before is None:
            raise NotFound("身份不存在", code="channel.identity_not_found")
        if update_name and display_name is not None:
            display_name = display_name.strip()
            if len(display_name) > 255:
                raise InvalidArgument(
                    "display_name 超过 255 字符",
                    code="channel.display_name_too_long",
                )
        after = await repository.update_identity(
            identity_id,
            trusted=trusted,
            display_name=display_name,
            update_name=update_name,
        )
        if after is None:
            raise NotFound("身份不存在", code="channel.identity_not_found")
        return before, after


@dataclass(slots=True)
class DeleteIdentity:
    """解除身份映射；还挂着启用中的单聊绑定就先拒绝（设计 §2.2 边界）。"""

    session: AsyncSession

    async def execute(self, identity_id: int) -> ChannelIdentity:
        repository = SqlChannelRepository(self.session)
        identity = await repository.identity(identity_id)
        if identity is None:
            raise NotFound("身份不存在", code="channel.identity_not_found")
        active = await repository.active_user_bindings_count(
            channel=identity.channel, external_id=identity.external_user_id
        )
        if active:
            raise ChannelIdentityInUse(
                "该身份还挂着启用中的单聊绑定，先解绑再解除映射",
                detail={"identity_id": identity_id, "bindings": active},
            )
        if not await repository.delete_identity(identity_id):
            raise NotFound("身份不存在", code="channel.identity_not_found")
        return identity


def identity_write_item(identity: ChannelIdentity) -> dict[str, Any]:
    """写接口回显：外部 id 掩码，不回明文（与列表一致）。"""
    return {
        "id": identity.id,
        "provider": identity.channel,
        "external_user_id_masked": mask_external_id(identity.external_user_id),
        "display_name": identity.display_name,
        "trusted": identity.trusted,
        "source": identity.source,
        "user_id": str(identity.user_id),
        "username": identity.username,
        "created_at": to_beijing_iso(identity.created_at),
    }


# 兼容名字占位：接口层类型别名用不到，保留给将来的字段级更新
IdentityUpdate = dict[str, Any]
