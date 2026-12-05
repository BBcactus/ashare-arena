"""渠道应用凭据的解析与写用例（设计 `docs/design/channel-config-surface.md` §4.1/§4.2）。

B 口径（owner 已拍板）：`channel_app` 是凭据**主存储**，`resolve()` 先读库、只有
库里没有该 provider 的行时才回落到 `.env`。写用例在这里：

- `UpsertChannelApp`：页面保存（缺省字段保留旧值，`clear_secrets` 显式清空）；
- `ImportEnvCredentials`：把当前 env 里有的凭据一次性加密入库（迁移工具）；
- `TestChannelApp`：拿当前生效凭据换一次 token，验证凭据可用。

**密钥只活在进程内**：`ResolvedApp.secret` 等字段是明文，只给 adapter / 测试用；
对外一律走 `describe_app()`（掩码 + 布尔）。写库前必须 `secret_box.encrypt()`，
主密钥缺失直接 `ChannelAppSecretMissing`，不降级明文。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.notification.domain.channels import (
    APP_SECRET_COLUMNS,
    CHANNEL_APP_SOURCE_DATABASE,
    CHANNEL_APP_SOURCE_ENV,
    CHANNEL_APP_SOURCE_NONE,
    CHANNEL_APP_STATE_CONFIGURED,
    CHANNEL_APP_STATE_ENABLED,
    CHANNEL_APP_STATE_UNCONFIGURED,
    FEISHU_CHANNEL,
    WECOM_CHANNEL,
    ChannelApp,
    ChannelAppSecretMissing,
    ProviderSpec,
    provider_spec,
)
from app.notification.infrastructure import secret_box
from app.notification.infrastructure.channel_app_repository import (
    SqlChannelAppRepository,
)
from app.shared.kernel.errors import InvalidArgument

__all__ = [
    "ImportEnvCredentials",
    "ResolvedApp",
    "TestChannelApp",
    "UpsertChannelApp",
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
    # 企微 env 尚无 Settings 项：import-env 没有可导入的值，resolve 只会 source="none"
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

#: 密文字段（请求名）→ ChannelApp 列名。`secret` 与 `app_secret` 是同一列的两个叫法。
_SECRET_COLUMN_BY_FIELD: dict[str, str] = {
    **APP_SECRET_COLUMNS,
    "secret": "secret_enc",
}

_GAP_SECRET_MISSING = "缺少渠道凭据主密钥 CHANNEL_SECRET_KEY，凭据不可用"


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
    #: 页面配置的回调覆盖（留空 = 用 `{base}{spec.callback_path}`）
    callback_override: str = ""
    #: 解析不出完整凭据的原因（目前只有主密钥缺失 / 密文损坏），给页面展示 gap
    gap: str = ""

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


# -- 解析 -------------------------------------------------------------------


def _env_values(provider: str, config: Settings) -> dict[str, str]:
    """当前 env 里能取到的凭据（按契约字段名）；取不到的字段是空串。"""
    spec = provider_spec(provider)
    values: dict[str, str] = {field.name: "" for field in spec.credential_fields}
    for field_name, setting_name, _attr in _ENV_CREDENTIALS.get(provider, ()):
        values[field_name] = str(getattr(config, setting_name, "") or "").strip()
    return values


def _decrypt_row(row: ChannelApp, *, config: Settings) -> dict[str, str]:
    """把 `channel_app` 的密文列解成契约字段名 → 明文。

    主密钥缺失 / 密文损坏向上抛，由 `resolve()` 统一转成 gap；写用例里则直接让
    异常冒到 api 层（拒绝写）。
    """
    key = config.channel_secret_key

    def _open(ciphertext: str) -> str:
        return secret_box.decrypt(ciphertext, key=key)

    secret = _open(row.secret_enc)
    return {
        "app_id": row.app_id,
        "corp_id": row.app_id,
        "agent_id": row.agent_id,
        "app_secret": secret,
        "secret": secret,
        "verification_token": _open(row.verification_token_enc),
        "encrypt_key": _open(row.encrypt_key_enc),
        "encoding_aes_key": _open(row.encoding_aes_key_enc),
        "token": _open(row.token_enc),
    }


def _build_resolved(
    provider: str,
    values: dict[str, str],
    *,
    source: str,
    enabled: bool,
    callback_override: str = "",
    gap: str = "",
) -> ResolvedApp:
    spec: ProviderSpec = provider_spec(provider)
    missing = tuple(
        field.name
        for field in spec.credential_fields
        if field.required and not (values.get(field.name) or "").strip()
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
        enabled=enabled and not missing,
        source=source,
        missing=missing,
        callback_override=callback_override,
        gap=gap,
    )


async def resolve(
    session: AsyncSession | None,
    provider: str,
    *,
    config: Settings | None = None,
) -> ResolvedApp:
    """解析 provider 的当前生效凭据：**database 优先，env 兜底**（设计 §4.1）。

    库里有该 provider 的行就完全不读 env（env 残留不再静默覆盖页面配置）。
    主密钥缺失 / 密文损坏不抛给调用方：返回 `configured=false` + `gap`，页面能
    照常打开、显示「缺少主密钥」，而写入口仍会明确拒绝。
    """
    spec = provider_spec(provider)
    config = config or settings

    row: ChannelApp | None = None
    if session is not None:
        row = await SqlChannelAppRepository(session).get(provider)

    if row is not None:
        try:
            values = _decrypt_row(row, config=config)
        except ChannelAppSecretMissing:
            values = _empty_values(spec)
            gap = _GAP_SECRET_MISSING
        except secret_box.SecretBoxError:
            values = _empty_values(spec)
            gap = "渠道凭据无法解密（主密钥不匹配或密文损坏）"
        else:
            gap = ""
        return _build_resolved(
            provider,
            values,
            source=CHANNEL_APP_SOURCE_DATABASE,
            enabled=row.enabled,
            callback_override=row.callback_override,
            gap=gap,
        )

    values = _env_values(provider, config)
    source = (
        CHANNEL_APP_SOURCE_ENV
        if any(values.values())
        else CHANNEL_APP_SOURCE_NONE
    )
    return _build_resolved(
        provider,
        values,
        source=source,
        enabled=source == CHANNEL_APP_SOURCE_ENV,
    )


def _empty_values(spec: ProviderSpec) -> dict[str, str]:
    return {field.name: "" for field in spec.credential_fields}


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
        "gap": app.gap,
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


# -- 写用例 -----------------------------------------------------------------


def _require_secret_key(config: Settings) -> None:
    """写库 / 校验前先确认主密钥在：缺失就明确报错，绝不明文落库。"""
    if not secret_box.is_configured(config.channel_secret_key):
        raise ChannelAppSecretMissing(_GAP_SECRET_MISSING)


def _pick(value: str | None, old: str) -> str:
    """非密文字段：`None` = 保留旧值；空串 = 显式清空。"""
    return old if value is None else value.strip()


def _pick_secret(
    field_name: str,
    value: str | None,
    old_enc: str,
    *,
    clear_secrets: frozenset[str],
    config: Settings,
) -> str:
    """密文字段：缺省 / 空串 = 保留旧密文；`clear_secrets` 才是显式清空。"""
    if field_name in clear_secrets:
        return ""
    plaintext = (value or "").strip()
    if not plaintext:
        return old_enc
    return secret_box.encrypt(plaintext, key=config.channel_secret_key)


@dataclass(slots=True)
class UpsertChannelApp:
    """保存一个 provider 的应用凭据（一次性整行写入）。"""

    session: AsyncSession
    config: Settings | None = None
    repository: SqlChannelAppRepository | None = None

    async def execute(
        self,
        provider: str,
        *,
        actor: str,
        values: dict[str, str | None],
        enabled: bool | None = None,
        callback_override: str | None = None,
        clear_secrets: tuple[str, ...] = (),
    ) -> tuple[ResolvedApp, tuple[str, ...]]:
        """`values` 是请求里的契约字段名（`app_id` / `app_secret` / `secret` / …）。

        返回 `(解析后的应用, 变更字段名)`；变更字段只含**名字**，不含任何密钥值。
        """
        spec = provider_spec(provider)
        config = self.config or settings
        _require_secret_key(config)
        repo = self.repository or SqlChannelAppRepository(self.session)
        old = await repo.get(provider, for_update=True)
        cleared = frozenset(clear_secrets)
        changed: set[str] = set()

        app_id = _pick(values.get("app_id", values.get("corp_id")), old.app_id if old else "")
        if old is None or app_id != old.app_id:
            changed.add("app_id")
        agent_id = _pick(values.get("agent_id"), old.agent_id if old else "")
        if old is None or agent_id != old.agent_id:
            changed.add("agent_id")

        secrets: dict[str, str] = {}
        for field in spec.credential_fields:
            column = _SECRET_COLUMN_BY_FIELD.get(field.name)
            if column is None:
                continue
            old_enc = getattr(old, column, "") if old is not None else ""
            new_enc = _pick_secret(
                field.name,
                values.get(field.name),
                old_enc,
                clear_secrets=cleared,
                config=config,
            )
            secrets[column] = new_enc
            if new_enc != old_enc:
                changed.add(field.name)

        new_enabled = bool(old.enabled) if old is not None else True
        if enabled is not None:
            new_enabled = enabled
            if old is None or enabled != old.enabled:
                changed.add("enabled")
        new_callback = (
            old.callback_override if old is not None else ""
        ) if callback_override is None else callback_override.strip()
        if old is None or new_callback != old.callback_override:
            changed.add("callback_override")

        row = await repo.upsert(
            provider,
            app_id=app_id,
            agent_id=agent_id,
            secret_enc=secrets.get("secret_enc", ""),
            verification_token_enc=secrets.get("verification_token_enc", ""),
            encrypt_key_enc=secrets.get("encrypt_key_enc", ""),
            encoding_aes_key_enc=secrets.get("encoding_aes_key_enc", ""),
            token_enc=secrets.get("token_enc", ""),
            enabled=new_enabled,
            callback_override=new_callback,
            updated_by=actor,
        )
        return _build_resolved(
            provider,
            _decrypt_row(row, config=config),
            source=CHANNEL_APP_SOURCE_DATABASE,
            enabled=row.enabled,
            callback_override=row.callback_override,
        ), tuple(sorted(changed))


@dataclass(slots=True)
class ImportEnvCredentials:
    """把当前 env 里有的凭据一次性加密入库（从 env 兜底迁到 DB 主路径）。"""

    session: AsyncSession
    config: Settings | None = None
    repository: SqlChannelAppRepository | None = None

    async def execute(
        self, provider: str, *, actor: str
    ) -> tuple[ResolvedApp, tuple[str, ...]]:
        config = self.config or settings
        _require_secret_key(config)
        env_values = _env_values(provider, config)
        present = {name: value for name, value in env_values.items() if value}
        if not present:
            raise InvalidArgument(
                "当前环境没有可导入的渠道凭据（对应 env 全为空）",
                code="channel.env_empty",
                detail={"provider": provider},
            )
        spec = provider_spec(provider)
        repo = self.repository or SqlChannelAppRepository(self.session)
        old = await repo.get(provider, for_update=True)

        app_id = present.get("app_id") or present.get("corp_id") or (
            old.app_id if old else ""
        )
        agent_id = present.get("agent_id") or (old.agent_id if old else "")
        imported: list[str] = []
        secrets: dict[str, str] = {}
        for field in spec.credential_fields:
            column = _SECRET_COLUMN_BY_FIELD.get(field.name)
            if column is None:
                continue
            plaintext = present.get(field.name, "")
            old_enc = getattr(old, column, "") if old is not None else ""
            if plaintext:
                secrets[column] = secret_box.encrypt(
                    plaintext, key=config.channel_secret_key
                )
                imported.append(field.name)
            else:
                secrets[column] = old_enc

        row = await repo.upsert(
            provider,
            app_id=app_id,
            agent_id=agent_id,
            secret_enc=secrets.get("secret_enc", ""),
            verification_token_enc=secrets.get("verification_token_enc", ""),
            encrypt_key_enc=secrets.get("encrypt_key_enc", ""),
            encoding_aes_key_enc=secrets.get("encoding_aes_key_enc", ""),
            token_enc=secrets.get("token_enc", ""),
            enabled=old.enabled if old is not None else True,
            callback_override=old.callback_override if old is not None else "",
            updated_by=actor,
        )
        if "app_id" in present or "corp_id" in present:
            imported.insert(0, "app_id")
        return _build_resolved(
            provider,
            _decrypt_row(row, config=config),
            source=CHANNEL_APP_SOURCE_DATABASE,
            enabled=row.enabled,
            callback_override=row.callback_override,
        ), tuple(imported)


@dataclass(slots=True)
class TestChannelApp:
    """用当前生效凭据换一次 token，验证凭据可用（不写库、不回显）。"""

    session: AsyncSession | None
    config: Settings | None = None
    client: httpx.AsyncClient | None = None

    async def execute(self, provider: str) -> dict[str, Any]:
        config = self.config or settings
        app = await resolve(self.session, provider, config=config)
        if not app.configured:
            return _test_result(
                provider,
                ok=False,
                error_code="channel.not_configured",
                message="凭据不完整，无法校验",
            )

        started = time.monotonic()
        try:
            if self.client is not None:
                kwargs: dict[str, Any] = {"client": self.client}
                ok, error_code, message = await self._call(provider, app, config, **kwargs)
            else:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    ok, error_code, message = await self._call(
                        provider, app, config, client=client
                    )
        except httpx.HTTPError:
            return _test_result(
                provider,
                ok=False,
                error_code="channel.test_unreachable",
                message="无法连接上游接口（网络或基址配置问题）",
                started=started,
            )
        return _test_result(
            provider, ok=ok, error_code=error_code, message=message, started=started
        )

    async def _call(
        self,
        provider: str,
        app: ResolvedApp,
        config: Settings,
        *,
        client: httpx.AsyncClient,
    ) -> tuple[bool, str, str]:
        if provider == FEISHU_CHANNEL:
            response = await client.post(
                f"{config.feishu_api_base.rstrip('/')}"
                "/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": app.app_id, "app_secret": app.secret},
            )
            data = _json_object(response)
            if response.is_success and int(data.get("code") or 0) == 0:
                return True, "", "飞书 tenant_access_token 获取成功"
            return (
                False,
                "channel.test_rejected",
                f"飞书返回 code={data.get('code')} msg={data.get('msg') or response.status_code}",
            )

        response = await client.get(
            f"{config.wecom_api_base.rstrip('/')}/cgi-bin/gettoken",
            params={"corpid": app.app_id, "corpsecret": app.secret},
        )
        data = _json_object(response)
        if response.is_success and int(data.get("errcode") or 0) == 0:
            return True, "", "企微 access_token 获取成功"
        return (
            False,
            "channel.test_rejected",
            f"企微返回 errcode={data.get('errcode')} errmsg={data.get('errmsg') or response.status_code}",
        )


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _test_result(
    provider: str,
    *,
    ok: bool,
    error_code: str,
    message: str,
    started: float | None = None,
) -> dict[str, Any]:
    return {
        "provider": provider,
        "ok": ok,
        "error_code": error_code,
        "message": message,
        "latency_ms": int((time.monotonic() - started) * 1000) if started else 0,
    }
