"""`channel_app` 仓储（PostgreSQL）：平台级渠道凭据的读写。

只做行 ↔ `ChannelApp`（密文）搬运，**不碰加解密**——`secret_box` 归
`application/channel_apps` 调用，这样一个仓储测试不需要主密钥，也不会因为异常
把明文带进日志。

写入是整行覆盖（应用层先合并旧值），所以并发管理操作靠 `SELECT ... FOR UPDATE`
串行化：两个管理员同时保存时后到的是「基于旧值的完整新行」，不会互相写回半截。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.notification.domain.channels import ChannelApp
from app.notification.infrastructure.models import ChannelAppRow

__all__ = ["SqlChannelAppRepository"]


def _to_domain(row: ChannelAppRow) -> ChannelApp:
    return ChannelApp(
        provider=row.provider,
        app_id=row.app_id,
        agent_id=row.agent_id,
        secret_enc=row.secret_enc,
        verification_token_enc=row.verification_token_enc,
        encrypt_key_enc=row.encrypt_key_enc,
        encoding_aes_key_enc=row.encoding_aes_key_enc,
        token_enc=row.token_enc,
        enabled=bool(row.enabled),
        callback_override=row.callback_override,
        updated_by=row.updated_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlChannelAppRepository:
    """一个请求 / 一个事务一个实例（构造时注入 session）。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(
        self, provider: str, *, for_update: bool = False
    ) -> ChannelApp | None:
        row = await self.session.get(ChannelAppRow, provider, with_for_update=for_update)
        return _to_domain(row) if row is not None else None

    async def upsert(
        self,
        provider: str,
        *,
        app_id: str,
        agent_id: str,
        secret_enc: str,
        verification_token_enc: str,
        encrypt_key_enc: str,
        encoding_aes_key_enc: str,
        token_enc: str,
        enabled: bool,
        callback_override: str,
        updated_by: str,
    ) -> ChannelApp:
        """整行写入（存在则更新，不存在则插入），返回落库后的行。"""
        row = await self.session.get(ChannelAppRow, provider, with_for_update=True)
        if row is None:
            row = ChannelAppRow(provider=provider)
            self.session.add(row)
        row.app_id = app_id
        row.agent_id = agent_id
        row.secret_enc = secret_enc
        row.verification_token_enc = verification_token_enc
        row.encrypt_key_enc = encrypt_key_enc
        row.encoding_aes_key_enc = encoding_aes_key_enc
        row.token_enc = token_enc
        row.enabled = enabled
        row.callback_override = callback_override
        row.updated_by = updated_by
        await self.session.flush()
        await self.session.refresh(row)
        return _to_domain(row)
