"""启动期鉴权配置校验与 dev 兜底开关（item 92，审计 P2-4 / P1-I）。

- dev 便利（`api_auth_required=false` 的匿名兜底、`owner:dev`）只能在显式 dev 环境
  （`APP_ENV=dev/test/local`）开启；非 dev 环境启动时校验 `api_auth_required`、
  `USER_JWT_SECRET`、`ZT_OWNER_KEY`，弱配置拒绝启动。
- 审计 P2-4：`require_owner` 的 `owner:dev` 兜底让匿名可以自助签发 apikey；生产
  配置（`APP_ENV=prod`）下匿名必须 403。

无库单测 + 真 app（身份兜底要回 principal/agent 表）。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import text

from app.core.auth_config import (
    InsecureAuthConfig,
    auth_config_problems,
    dev_config_warnings,
    validate_auth_settings,
)
from app.core.config import Settings, settings
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
PREFIX = "item92a-"

DEFAULT_JWT_SECRET = "dev-only-insecure-secret-change-me"


def _prod_settings(**overrides) -> Settings:
    base = {
        "app_env": "prod",
        "api_auth_required": True,
        "zt_owner_key": "z" * 32,
        "user_jwt_secret": "s" * 64,
        "user_registration_open": False,
    }
    base.update(overrides)
    return Settings(**base)


# ----------------------------------------------------------- 配置校验（无库）


def test_dev_defaults_are_allowed() -> None:
    assert auth_config_problems(Settings(app_env="dev")) == []


def test_test_env_is_treated_as_dev() -> None:
    """CI 用 `APP_ENV=test` 跑无凭证的读接口，不能被当成生产拒绝启动。"""
    assert auth_config_problems(Settings(app_env="test")) == []


def test_app_env_default_is_fail_closed() -> None:
    """`APP_ENV` 没有默认 dev（item 92 P2-3）：漏配环境不能静默获得 dev 兜底。"""
    assert Settings.model_fields["app_env"].default == ""


def test_unset_app_env_is_rejected() -> None:
    """未设置 APP_ENV：即使其余配置很强，也按非 dev 处理且明确拒绝（fail-closed）。"""
    problems = auth_config_problems(_prod_settings(app_env=""))
    assert any("APP_ENV" in problem for problem in problems)
    with pytest.raises(InsecureAuthConfig):
        validate_auth_settings(_prod_settings(app_env=""))


def test_whitespace_app_env_is_rejected() -> None:
    problems = auth_config_problems(_prod_settings(app_env="   "))
    assert any("APP_ENV" in problem for problem in problems)


def test_prod_rejects_weak_config() -> None:
    problems = auth_config_problems(
        Settings(
            app_env="prod",
            api_auth_required=False,
            zt_owner_key="",
            user_jwt_secret=DEFAULT_JWT_SECRET,
        )
    )
    joined = " | ".join(problems)
    assert "API_AUTH_REQUIRED" in joined
    assert "ZT_OWNER_KEY" in joined
    assert "USER_JWT_SECRET" in joined


def test_prod_rejects_short_jwt_secret() -> None:
    problems = auth_config_problems(_prod_settings(user_jwt_secret="short"))
    assert any("USER_JWT_SECRET" in problem for problem in problems)


def test_prod_accepts_strong_config() -> None:
    assert auth_config_problems(_prod_settings()) == []


@pytest.mark.parametrize(
    "field",
    [
        "user_login_max_attempts",
        "user_login_ip_max_attempts",
        "user_login_window_minutes",
        "user_login_lock_minutes",
        "user_register_ip_max_requests",
        "user_register_window_minutes",
        "pairing_exchange_ip_max_requests",
        "pairing_exchange_window_minutes",
        "admin_login_max_attempts",
        "admin_login_lock_minutes",
        "admin_login_window_minutes",
        "admin_login_ip_max_attempts",
        "auth_throttle_retention_hours",
        "auth_throttle_cleanup_interval_seconds",
    ],
)
def test_throttle_config_rejects_non_positive(field: str) -> None:
    """0 / 负数阈值会让限流永久 429 或窗口永不结束，启动期直接拒绝。"""
    with pytest.raises(ValidationError):
        Settings(**{field: 0})


def test_auth_throttle_ip_secret_falls_back_to_jwt_secret() -> None:
    configured = Settings(
        app_env="dev",
        user_jwt_secret="jwt-secret-for-hash",
        auth_throttle_ip_hash_secret="",
    )
    assert configured.auth_throttle_ip_secret == "jwt-secret-for-hash"
    dedicated = Settings(
        app_env="dev",
        user_jwt_secret="jwt-secret-for-hash",
        auth_throttle_ip_hash_secret="dedicated-hash-secret",
    )
    assert dedicated.auth_throttle_ip_secret == "dedicated-hash-secret"


def test_prod_rejects_open_registration_without_invite_code() -> None:
    problems = auth_config_problems(_prod_settings(user_registration_open=True))
    assert any("USER_REGISTRATION_OPEN" in p and "INVITE_CODE" in p for p in problems)
    with pytest.raises(InsecureAuthConfig):
        validate_auth_settings(_prod_settings(user_registration_open=True))


def test_prod_accepts_open_registration_with_strong_invite_code() -> None:
    settings = _prod_settings(
        user_registration_open=True,
        user_registration_invite_code="invite-code-123",
    )
    assert auth_config_problems(settings) == []


def test_prod_rejects_short_invite_code() -> None:
    problems = auth_config_problems(
        _prod_settings(user_registration_open=True, user_registration_invite_code="short")
    )
    assert any("INVITE_CODE" in p and "过短" in p for p in problems)


def test_dev_defaults_allow_open_registration_without_invite() -> None:
    # dev 现有体验不变：自助注册默认开、不需要邀请码；只留一条启动告警
    dev = Settings(app_env="dev")
    assert auth_config_problems(dev) == []
    assert any("USER_REGISTRATION_OPEN" in w for w in dev_config_warnings(dev))


def test_validate_raises_insecure_auth_config() -> None:
    with pytest.raises(InsecureAuthConfig):
        validate_auth_settings(
            Settings(
                app_env="prod",
                api_auth_required=False,
                zt_owner_key="",
                user_jwt_secret=DEFAULT_JWT_SECRET,
            )
        )


def test_validate_passes_strong_prod_config() -> None:
    validate_auth_settings(_prod_settings())


# --------------------------------------------- 非 dev 环境关闭匿名兜底（真库）


class AgentFixture(NamedTuple):
    agent_id: uuid.UUID
    principal_id: uuid.UUID


async def _create_agent() -> AgentFixture:
    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        await session.commit()
    return AgentFixture(agent_id=agent_id, principal_id=principal_id)


async def _drop(agent: AgentFixture) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM apikey WHERE principal_id = :pid"),
            {"pid": agent.principal_id},
        )
        await session.execute(
            text("DELETE FROM agent WHERE id = :aid"), {"aid": agent.agent_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"), {"pid": agent.principal_id}
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop(created)


async def test_prod_config_blocks_anonymous_apikey_self_service(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """审计 P2-4：非 dev 环境即使 `api_auth_required=false`，匿名也不能签发 apikey。"""
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")

    response = await api_client.post(
        f"/api/v1/agents/{agent.agent_id}/apikeys", json={"name": "item92"}
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.owner_key_unconfigured"


async def test_dev_config_keeps_anonymous_apikey_self_service(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """显式 dev（本项目默认）保留本地便利：不配置 owner key 也能签 apikey。"""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "zt_owner_key", "")

    response = await api_client.post(
        f"/api/v1/agents/{agent.agent_id}/apikeys", json={"name": "item92"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["apikey"].startswith("zt_")


async def test_prod_config_disables_anonymous_agent_fallback(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """`require_agent` 的 dev 兜底同样只在 dev 环境生效：生产匿名 → 401。"""
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_principal_id", agent.principal_id)

    response = await api_client.get("/api/v1/agent/me")

    assert response.status_code == 401, response.text


async def test_dev_config_keeps_agent_fallback(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_principal_id", agent.principal_id)

    response = await api_client.get("/api/v1/agent/me")

    assert response.status_code == 200, response.text
    assert response.json()["data"]["agent_id"] == str(agent.agent_id)
