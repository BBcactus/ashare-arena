"""渠道配置面 S2（B 口径）：secret_box 加密 / 写用例 / resolver DB 分支。

不连库：仓储用内存假实现，断言的是**加密与优先级口径**：

1. 主密钥缺失 → 拒绝写入（`ChannelAppSecretMissing`），绝不降级明文；
2. 密文带 `v1:` 前缀，能解密验明文，换密钥解不开；
3. `resolve()` DB 优先：库里有该 provider 的行就完全不看 env（env 残留不覆盖）；
4. `PUT` 语义：密钥缺省 / 空串 = 保留旧密文，`clear_secrets` 才清空；
5. `import-env`：只导 env 里非空的字段，env 全空回 422；
6. `test`：飞书/企微换 token 成功与拒绝两条分支，错误串不带密钥。
"""
from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.notification.application import channel_apps
from app.notification.application.channel_apps import (
    ImportEnvCredentials,
    UpsertChannelApp,
    resolve,
)
from app.notification.application.channel_apps import (
    TestChannelApp as CheckChannelApp,
)
from app.notification.domain.channels import (
    ChannelApp,
    ChannelAppSecretMissing,
)
from app.notification.infrastructure import secret_box
from app.shared.kernel.errors import InvalidArgument

KEY = "unit-test-channel-key"
FULL_ENV = {
    "feishu_app_id": "cli_a1b2c3d4e5f6g7h8",
    "feishu_app_secret": "supersecretvalue",
    "feishu_verification_token": "vtoken-1234567890",
    "feishu_encrypt_key": "encrypt-key-1234567890",
}


def _config(**overrides):
    return settings.model_copy(update={"channel_secret_key": KEY, **overrides})


class FakeAppRepo:
    def __init__(self, row: ChannelApp | None = None) -> None:
        self.row = row
        self.calls: list[dict] = []

    async def get(self, provider: str, *, for_update: bool = False) -> ChannelApp | None:
        return self.row

    async def upsert(self, provider: str, **fields) -> ChannelApp:
        self.calls.append({"provider": provider, **fields})
        self.row = ChannelApp(provider=provider, **fields)
        return self.row


def _row(*, secret: str = "db-secret", enabled: bool = True) -> ChannelApp:
    return ChannelApp(
        provider="feishu",
        app_id="cli_db_app_id",
        secret_enc=secret_box.encrypt(secret, key=KEY),
        verification_token_enc=secret_box.encrypt("db-vtoken", key=KEY),
        encrypt_key_enc="",
        enabled=enabled,
    )


# ---------------- secret_box ----------------

def test_secret_box_roundtrip_prefixes_ciphertext():
    encrypted = secret_box.encrypt("top-secret", key=KEY)

    assert encrypted.startswith(secret_box.CIPHERTEXT_PREFIX)
    assert "top-secret" not in encrypted
    assert secret_box.decrypt(encrypted, key=KEY) == "top-secret"


def test_secret_box_empty_is_empty_not_ciphertext():
    assert secret_box.encrypt("", key=KEY) == ""
    assert secret_box.decrypt("", key=KEY) == ""


def test_secret_box_missing_master_key_refuses():
    with pytest.raises(ChannelAppSecretMissing) as exc:
        secret_box.encrypt("top-secret", key="")

    assert exc.value.code == "channel.secret_key_missing"
    assert secret_box.is_configured(key="") is False


def test_secret_box_wrong_key_cannot_decrypt():
    encrypted = secret_box.encrypt("top-secret", key=KEY)

    with pytest.raises(secret_box.SecretBoxError):
        secret_box.decrypt(encrypted, key="another-key")


# ---------------- resolver：DB 优先、env 兜底 ----------------

async def test_resolve_database_wins_over_env(monkeypatch):
    repo = FakeAppRepo(_row(secret="db-secret"))
    monkeypatch.setattr(channel_apps, "SqlChannelAppRepository", lambda session: repo)

    app = await resolve(object(), "feishu", config=_config(**FULL_ENV))

    assert app.source == "database"
    assert app.app_id == "cli_db_app_id"  # 不拿 env 的 app_id 覆盖页面配置
    assert app.secret == "db-secret"
    assert app.configured is True


async def test_resolve_database_without_master_key_reports_gap(monkeypatch):
    repo = FakeAppRepo(_row())
    monkeypatch.setattr(channel_apps, "SqlChannelAppRepository", lambda session: repo)

    app = await resolve(object(), "feishu", config=_config(channel_secret_key=""))

    assert app.source == "database"
    assert app.configured is False
    assert app.enabled is False
    assert "CHANNEL_SECRET_KEY" in app.gap
    # 有行就不回落到 env：env 再全也不能悄悄顶上来
    assert app.secret == ""


async def test_resolve_falls_back_to_env_when_row_absent(monkeypatch):
    monkeypatch.setattr(
        channel_apps, "SqlChannelAppRepository", lambda session: FakeAppRepo(None)
    )

    app = await resolve(object(), "feishu", config=_config(**FULL_ENV))

    assert app.source == "env"
    assert app.secret == "supersecretvalue"
    assert app.configured is True


# ---------------- 写用例：PUT 语义 ----------------

async def test_upsert_requires_master_key(monkeypatch):
    repo = FakeAppRepo(None)
    with pytest.raises(ChannelAppSecretMissing):
        await UpsertChannelApp(
            object(), config=_config(channel_secret_key=""), repository=repo
        ).execute("feishu", actor="admin:ops", values={"app_secret": "x"})

    assert repo.calls == []  # 拒绝写入，不是写明文


async def test_upsert_encrypts_and_returns_masked_app():
    repo = FakeAppRepo(None)
    app, changed = await UpsertChannelApp(
        object(), config=_config(), repository=repo
    ).execute(
        "feishu",
        actor="admin:ops",
        values={
            "app_id": "cli_new",
            "app_secret": "new-secret",
            "verification_token": "new-vtoken",
        },
    )

    written = repo.calls[0]
    assert written["secret_enc"].startswith(secret_box.CIPHERTEXT_PREFIX)
    assert "new-secret" not in written["secret_enc"]
    assert secret_box.decrypt(written["secret_enc"], key=KEY) == "new-secret"
    assert written["verification_token_enc"].startswith(secret_box.CIPHERTEXT_PREFIX)
    assert app.source == "database"
    assert app.secret == "new-secret"
    assert app.configured is True
    assert "app_secret" in changed
    assert "new-secret" not in repr(changed)


async def test_upsert_keeps_old_ciphertext_when_secret_omitted_or_blank():
    row = _row()
    repo = FakeAppRepo(row)
    await UpsertChannelApp(object(), config=_config(), repository=repo).execute(
        "feishu", actor="admin:ops", values={"app_secret": ""}
    )

    assert repo.calls[0]["secret_enc"] == row.secret_enc
    # 没传的字段沿用旧值，不会被空串冲掉
    assert repo.calls[0]["verification_token_enc"] != ""


async def test_upsert_clear_secrets_only_clears_named_field():
    repo = FakeAppRepo(_row())
    _, changed = await UpsertChannelApp(
        object(), config=_config(), repository=repo
    ).execute(
        "feishu", actor="admin:ops", values={"app_secret": ""},
        clear_secrets=("app_secret",),
    )

    assert repo.calls[0]["secret_enc"] == ""
    assert repo.calls[0]["verification_token_enc"] != ""
    assert "app_secret" in changed


async def test_import_env_encrypts_present_fields_only(monkeypatch):
    repo = FakeAppRepo(None)
    app, imported = await ImportEnvCredentials(
        object(), config=_config(**FULL_ENV), repository=repo
    ).execute("feishu", actor="admin:ops")

    written = repo.calls[0]
    assert secret_box.decrypt(written["secret_enc"], key=KEY) == "supersecretvalue"
    assert written.get("encrypt_key_enc")
    assert set(imported) >= {"app_id", "app_secret", "verification_token"}
    assert app.source == "database"


async def test_import_env_empty_environment_is_422(monkeypatch):
    with pytest.raises(InvalidArgument) as exc:
        await ImportEnvCredentials(
            object(),
            config=_config(
                feishu_app_id="",
                feishu_app_secret="",
                feishu_verification_token="",
                feishu_encrypt_key="",
            ),
            repository=FakeAppRepo(None),
        ).execute("feishu", actor="admin:ops")

    assert exc.value.code == "channel.env_empty"
    assert exc.value.http_status == 422


# ---------------- test 校验：换 token ----------------

def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://open.feishu.cn",
    )


async def test_test_feishu_ok(monkeypatch):
    monkeypatch.setattr(
        channel_apps, "SqlChannelAppRepository", lambda session: FakeAppRepo(_row())
    )
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json={"code": 0, "tenant_access_token": "t"})

    result = await CheckChannelApp(
        object(), config=_config(), client=_client(handler)
    ).execute("feishu")

    assert seen["path"].endswith("/open-apis/auth/v3/tenant_access_token/internal")
    assert result["ok"] is True
    assert result["error_code"] == ""
    assert result["latency_ms"] >= 0


async def test_test_feishu_rejected_reports_code_without_secret(monkeypatch):
    monkeypatch.setattr(
        channel_apps, "SqlChannelAppRepository", lambda session: FakeAppRepo(_row())
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 10003, "msg": "invalid app_secret"})

    result = await CheckChannelApp(
        object(), config=_config(), client=_client(handler)
    ).execute("feishu")

    assert result["ok"] is False
    assert result["error_code"] == "channel.test_rejected"
    assert "db-secret" not in str(result)


async def test_test_unconfigured_never_calls_upstream(monkeypatch):
    monkeypatch.setattr(
        channel_apps, "SqlChannelAppRepository", lambda session: FakeAppRepo(None)
    )
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"code": 0})

    result = await CheckChannelApp(
        object(), config=_config(), client=_client(handler)
    ).execute("feishu")

    assert result["ok"] is False
    assert result["error_code"] == "channel.not_configured"
    assert called is False


# ---------------- ChannelStatus 挂载口径 ----------------

async def test_status_not_mounted_without_credentials(monkeypatch):
    from app.notification.application import channel_admin
    from app.notification.application.channel_admin import ChannelStatus

    repo = FakeAppRepo(None)

    async def _no_bindings(**kwargs):
        return []

    class _ChannelRepo:
        def __init__(self, session) -> None:
            pass

        async def count_bindings(self, **kwargs):
            return 0

        async def count_identities(self, **kwargs):
            return 0

        async def last_delivery_at(self, *, channel):
            return None

    monkeypatch.setattr(channel_admin, "SqlChannelRepository", _ChannelRepo)
    monkeypatch.setattr(channel_apps, "SqlChannelAppRepository", lambda session: repo)

    status = await ChannelStatus(
        object(),
        callback_base="http://127.0.0.1:8700",
        callback_base_is_internal=True,
        dispatch_interval_seconds=3,
        dispatch_batch_size=50,
        config=_config(
            feishu_app_id="",
            feishu_app_secret="",
            feishu_verification_token="",
            feishu_encrypt_key="",
        ),
    ).execute()

    assert status["dispatch"]["mounted"] is False
    assert status["gap"]
