"""渠道应用凭据解析（设计 `docs/design/channel-config-surface.md` §4.1）。

S1 只实现 **env 分支**：凭据从 `Settings.feishu_*` 读，`source` 只可能是
`env` / `none`。database 分支（`channel_app` + 解密）留给 S2，所以这里不建表、
不写库，`session` 参数只是先把接口形状定下来。

**密钥只活在进程内**：`ResolvedApp.secret` 等字段是明文，只给 adapter 用；
对外的序列化一律走 `describe_app()`（掩码 + 是否存在的布尔），任何路由都不许
把 `ResolvedApp` 直接塞进响应。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.notification.domain.channels import (
    CHANNEL_APP_SOURCE_ENV,
    CHANNEL_APP_SOURCE_NONE,
    CHANNEL_APP_STATE_CONFIGURED,
    CHANNEL_APP_STATE_ENABLED,
    CHANNEL_APP_STATE_UNCONFIGURED,
    FEISHU_CHANNEL,
    WECOM_CHANNEL,
    ProviderSpec,
    provider_spec,
)

__all__ = [
    "ResolvedApp",
    "describe_app",
    "mask_app_id",
    "resolve",
    "secret_hint",
]

#: provider 的凭据字段 → (Settings 属性名, ResolvedApp 属性名)
#: 飞书的 `app_secret` 在 ResolvedApp 里叫 `secret`（企微同名字段也叫 secret）。
_ENV_CREDENTIALS: dict[str, tuple[tuple[str, str, str], ...]] = {
    FEISHU_CHANNEL: (
        ("app_id", "feishu_app_id", "app_id"),
        ("app_secret", "feishu_app_secret", "secret"),
        ("verification_token", "feishu_verification_token", "verification_token"),
        ("encrypt_key", "feishu_encrypt_key", "encrypt_key"),
    ),
    # 企微 env 尚无 Settings 项：S1 只会得到 source="none"、missing=全部必填字段
    WECOM_CHANNEL: (),
}

#: 契约字段名 → ResolvedApp 属性名（企微 `corp_id` 落到统一的 `app_id`）
_FIELD_ATTRS = {
    "app_id": "app_id",
    "corp_id": "app_id",
    "agent_id": "agent_id",
    "app_secret": "secret",
    "secret": "secret",
    "verification_token": "verification_token",
    "encrypt_key": "encrypt_key",
    "encoding_aes_key": "encoding_aes_key",
    "token": "token",
}


@dataclass(frozen=True, slots=True)
class ResolvedApp:
    """一次解析的结果；`source="none"` 时其余字段为空串、`missing` 列出全部必填项。"""

    provider: str
    app_id: str = ""
    agent_id: str = ""
    secret: str = ""
    verification_token: str = ""
    encrypt_key: str = ""
    encoding_aes_key: str = ""
    token: str = ""
    enabled: bool = False
    source: str = CHANNEL_APP_SOURCE_NONE
    missing: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return not self.missing

    @property
    def state(self) -> str:
        if not self.configured:
            return CHANNEL_APP_STATE_UNCONFIGURED
        return CHANNEL_APP_STATE_ENABLED if self.enabled else CHANNEL_APP_STATE_CONFIGURED

    def credential_value(self, field_name: str) -> str:
        """按契约字段名取值（`app_secret` → `self.secret`，`corp_id` → `self.app_id`）。"""
        return str(getattr(self, _FIELD_ATTRS.get(field_name, field_name), "") or "")


def mask_app_id(app_id: str) -> str:
    """`app_id` 前 6 后 4 掩码（docs/admin-console.md §3.4a）；太短就整体打码。"""
    value = (app_id or "").strip()
    if not value:
        return ""
    if len(value) <= 10:
        return "*" * len(value)
    return f"{value[:6]}…{value[-4:]}"


def secret_hint(secret: str) -> str:
    """密钥末 4 位提示；短密钥不提示（末 4 位就等于整把钥匙）。"""
    value = (secret or "").strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "••••"
    return f"…{value[-4:]}"


async def resolve(
    session: AsyncSession | None,
    provider: str,
    *,
    config: Settings | None = None,
) -> ResolvedApp:
    """解析 provider 的当前生效凭据（S1：env 优先；DB 兜底是 S2）。

    `session` 现在不用，保留在签名里是为了 S2 接 database 分支时调用点不用改。
    未知 provider 由 `provider_spec()` 抛 `ValueError`，api 层转 422。
    """
    _ = session  # S2: 先查 channel_app，未命中再回落到 env
    spec = provider_spec(provider)
    config = config or settings

    values: dict[str, str] = {field.name: "" for field in spec.credential_fields}
    for field_name, setting_name, _attr in _ENV_CREDENTIALS.get(provider, ()):
        values[field_name] = str(getattr(config, setting_name, "") or "").strip()

    present = [name for name, value in values.items() if value]
    source = CHANNEL_APP_SOURCE_ENV if present else CHANNEL_APP_SOURCE_NONE
    missing = tuple(
        field.name
        for field in spec.credential_fields
        if field.required and not values.get(field.name)
    )

    return ResolvedApp(
        provider=provider,
        app_id=values.get("app_id") or values.get("corp_id", ""),
        agent_id=values.get("agent_id", ""),
        secret=values.get("app_secret") or values.get("secret", ""),
        verification_token=values.get("verification_token", ""),
        encrypt_key=values.get("encrypt_key", ""),
        encoding_aes_key=values.get("encoding_aes_key", ""),
        token=values.get("token", ""),
        enabled=source == CHANNEL_APP_SOURCE_ENV and not missing,
        source=source,
        missing=missing,
    )


def describe_app(
    app: ResolvedApp,
    *,
    callback_url: str,
    callback_url_is_internal: bool,
) -> dict[str, Any]:
    """把 `ResolvedApp` 转成对外形状：**只有掩码与布尔，没有明文**。

    回调 URL 由调用方推导（`shared/kernel/base_url.public_base` + `spec.callback_path`），
    这里不碰 Request——应用层不认 HTTP 传输对象。
    """
    spec: ProviderSpec = provider_spec(app.provider)
    presence = {
        f"has_{field.name}": bool(app.credential_value(field.name))
        for field in spec.credential_fields
    }
    return {
        "provider": app.provider,
        "label": spec.label,
        "app_id": mask_app_id(app.app_id),
        "secret_hint": secret_hint(app.secret),
        "source": app.source,
        "state": app.state,
        "enabled": app.enabled,
        "configured": app.configured,
        "missing": list(app.missing),
        "callback_path": spec.callback_path,
        "callback_url": callback_url,
        "callback_url_is_internal": callback_url_is_internal,
        "capabilities": sorted(spec.supports),
        **presence,
        "credential_fields": [
            {
                "name": field.name,
                "label": field.label,
                "secret": field.secret,
                "required": field.required,
                "present": bool(app.credential_value(field.name)),
            }
            for field in spec.credential_fields
        ],
    }
