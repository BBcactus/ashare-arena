"""启动期鉴权配置校验与 dev 兜底开关（item 92，审计 P2-4 / P1-I）。

- dev 便利（`api_auth_required=false` 的匿名兜底、`owner:dev`）只能在显式 dev 环境
  （`APP_ENV=dev`；test/local 需 `ALLOW_INSECURE_DEV_DEFAULTS=true`）开启；非 dev 环境启动时校验 `api_auth_required`、
  `USER_JWT_SECRET`、`ZT_OWNER_KEY`，弱配置拒绝启动。
- 审计 P2-4：`require_owner` 的 `owner:dev` 兜底让匿名可以自助签发 apikey；生产
  配置（`APP_ENV=prod`）下匿名必须 403。

无库单测 + 真 app（身份兜底要回 principal/agent 表）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import text

from app.core.auth_config import (
    InsecureAuthConfig,
    admin_cookie_secure_effective,
    auth_config_problems,
    config_warnings,
    cors_allow_credentials,
    dev_anonymous_fallback_enabled,
    dev_config_warnings,
    user_refresh_cookie_secure_effective,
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
        "public_base_url": "https://ashare-arena.cn",
        # 传输层/浏览器侧硬化项：显式钉住强配置，避免被开发机的 .env 污染。
        "admin_cookie_secure": True,
        "user_refresh_cookie_secure": True,
        "trust_proxy_headers": True,
        "trust_proxy_headers_explicit_direct": False,
        "trusted_proxy_cidrs": "127.0.0.1/32,::1/128",
        "cors_origins": "https://ashare-arena.cn",
        "arena_service_token": "",
        "allow_insecure_dev_defaults": False,
        # 测试会话的 conftest 把 env flag 打开了；这里显式钉住，避免「强配置」被环境变量污染。
        "dev_anonymous_fallback": False,
    }
    base.update(overrides)
    return Settings(**base)


# ----------------------------------------------------------- 配置校验（无库）


def test_dev_defaults_are_allowed() -> None:
    assert auth_config_problems(Settings(app_env="dev")) == []


@pytest.mark.parametrize(
    ("app_env", "gates_active"),
    [
        ("dev", False),
        ("test", True),
        ("local", True),
        ("staging", True),
        ("PROD", True),
        ("Production ", True),
        ("", True),
    ],
)
def test_gate_matrix_only_explicit_dev_is_relaxed(
    app_env: str, gates_active: bool
) -> None:
    """只有显式 `APP_ENV=dev` 跳过闸门；test/local/拼写变体都按非 dev 校验。"""
    problems = auth_config_problems(Settings(app_env=app_env))
    if gates_active:
        assert problems, app_env
    else:
        assert problems == [], app_env


def test_test_env_with_explicit_switch_is_relaxed() -> None:
    """CI/本机确需弱默认值时，test/local 必须显式打开 ALLOW_INSECURE_DEV_DEFAULTS。"""
    weak = Settings(app_env="test", allow_insecure_dev_defaults=True)
    assert auth_config_problems(weak) == []
    validate_auth_settings(weak)
    assert auth_config_problems(Settings(app_env="local", allow_insecure_dev_defaults=True)) == []


@pytest.mark.parametrize("app_env", ["staging", "prod", "PROD", "", "Production "])
def test_insecure_switch_cannot_relax_non_local_env(app_env: str) -> None:
    """开关只对 dev/test/local 生效；staging/prod/空串/拼写变体一律拒绝。"""
    problems = auth_config_problems(
        Settings(app_env=app_env, allow_insecure_dev_defaults=True)
    )
    assert any("ALLOW_INSECURE_DEV_DEFAULTS" in problem for problem in problems), app_env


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
        "user_refresh_ip_max_attempts",
        "user_refresh_ip_window_minutes",
        "user_refresh_ip_lock_minutes",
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


def test_prod_requires_public_base_or_allowed_hosts() -> None:
    """非 dev 未配置对外地址：启动期拒绝（Host 不可信，不能回落到请求头）。"""
    problems = auth_config_problems(
        _prod_settings(public_base_url="", public_allowed_hosts="")
    )
    assert any("PUBLIC_BASE_URL" in problem for problem in problems)
    with pytest.raises(InsecureAuthConfig):
        validate_auth_settings(_prod_settings(public_base_url="", public_allowed_hosts=""))


def test_prod_accepts_allowed_hosts_whitelist_without_public_base_url() -> None:
    # allowlist-only 模式推导不出 https，Secure Cookie 必须显式 true；默认回环代理
    # 是同机 nginx 的正常部署，启动放行（http 由运行期 public_base 兜底 400）。
    strong = _prod_settings(
        public_base_url="",
        public_allowed_hosts="arena.example.com",
        trusted_proxy_cidrs="127.0.0.1/32,::1/128",
    )
    assert auth_config_problems(strong) == []
    assert any(
        "PUBLIC_BASE_URL" in warning
        for warning in validate_auth_settings(strong)
    )


# ------------------------------------- 传输层/浏览器侧硬化（非 dev fail-closed）


@pytest.mark.parametrize(
    ("overrides", "keyword"),
    [
        # 显式关闭 Secure Cookie：即使 PUBLIC_BASE_URL=https 也拒绝
        ({"admin_cookie_secure": False}, "ADMIN_COOKIE_SECURE"),
        # 留空 + 只有 allowlist（推导不出 https）：拒绝
        (
            {
                "admin_cookie_secure": None,
                "public_base_url": "",
                "public_allowed_hosts": "arena.example.com",
            },
            "ADMIN_COOKIE_SECURE",
        ),
        # 用户 refresh Cookie 同口径（item 224）：显式 false / 推导不出都拒绝
        ({"user_refresh_cookie_secure": False}, "USER_REFRESH_COOKIE_SECURE"),
        (
            {
                "user_refresh_cookie_secure": None,
                "public_base_url": "",
                "public_allowed_hosts": "arena.example.com",
            },
            "USER_REFRESH_COOKIE_SECURE",
        ),
        # 代理信任边界没做决策
        (
            {
                "trust_proxy_headers": False,
                "trust_proxy_headers_explicit_direct": False,
            },
            "TRUST_PROXY_HEADERS",
        ),
        # 信任代理头但没配可信对端 CIDR
        (
            {"trusted_proxy_cidrs": ""},
            "TRUSTED_PROXY_CIDRS",
        ),
        # 可信对端写错
        (
            {"trusted_proxy_cidrs": "127.0.0.1/32,not-a-cidr"},
            "非法项",
        ),
        # 等于信任任意对端
        (
            {"trusted_proxy_cidrs": "0.0.0.0/0"},
            "0.0.0.0/0",
        ),
        (
            {"trusted_proxy_cidrs": "::/0"},
            "::/0",
        ),
        # 信任代理头与声明直连互相矛盾
        (
            {
                "trust_proxy_headers": True,
                "trust_proxy_headers_explicit_direct": True,
            },
            "互相矛盾",
        ),
        # 对外地址明文
        ({"public_base_url": "http://arena.example.com"}, "https://"),
        # allowlist-only + 声明直连：反代终止 TLS 时对外地址会是 http
        (
            {
                "public_base_url": "",
                "public_allowed_hosts": "arena.example.com",
                "trust_proxy_headers": False,
                "trust_proxy_headers_explicit_direct": True,
            },
            "PUBLIC_BASE_URL",
        ),
        # CORS 通配（strip 后仍是 *）
        ({"cors_origins": "*"}, "CORS_ORIGINS"),
        ({"cors_origins": " * "}, "CORS_ORIGINS"),
        ({"cors_origins": "https://a.example.com,*"}, "CORS_ORIGINS"),
        # CORS null（沙箱来源；大小写不敏感）
        ({"cors_origins": "https://a.example.com,null"}, "null"),
        ({"cors_origins": "NULL"}, "null"),
        # 服务间 token 过短 / 熵太低 / 含空白 / 只有空白
        ({"arena_service_token": "short-service-token"}, "ARENA_SERVICE_TOKEN"),
        ({"arena_service_token": "a" * 32}, "熵过低"),
        ({"arena_service_token": "ab" * 16}, "熵过低"),
        ({"arena_service_token": "a" * 16 + " " + "b" * 16}, "空白"),
        ({"arena_service_token": " " * 40}, "空白"),
    ],
)
def test_prod_rejects_each_hardening_violation(
    overrides: dict[str, object], keyword: str
) -> None:
    problems = auth_config_problems(_prod_settings(**overrides))
    assert any(keyword in problem for problem in problems), problems
    with pytest.raises(InsecureAuthConfig):
        validate_auth_settings(_prod_settings(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        # 留空 + https base = 推导 Secure，不要求显式写 true
        {"admin_cookie_secure": None},
        {"user_refresh_cookie_secure": None},
        # 直连部署显式声明
        {
            "trust_proxy_headers": False,
            "trust_proxy_headers_explicit_direct": True,
        },
        # 服务间 token 合法长度（32 字节）
        {"arena_service_token": "0123456789abcdef" * 2},
        # 按 UTF-8 字节计长：11 个汉字 = 33 字节，允许
        {"arena_service_token": "密A码B安C全D随E机F字G符H"},
        # 不配服务间 token = 关闭该通道，允许
        {"arena_service_token": ""},
        # allowlist-only + 可信代理（X-Forwarded-Proto 可推导 https）；CIDR 不能停在默认回环
        {
            "public_base_url": "",
            "public_allowed_hosts": "arena.example.com",
            "trust_proxy_headers": True,
            "trusted_proxy_cidrs": "127.0.0.1/32,::1/128,10.0.0.0/24",
        },
        # 可信代理可以写裸 IP / 网段
        {"trusted_proxy_cidrs": "127.0.0.1"},
        {
            "trusted_proxy_cidrs": "127.0.0.1/32,::1/128,10.0.0.0/24"
        },
        # 同域部署可留空 CORS
        {"cors_origins": ""},
    ],
)
def test_prod_accepts_each_hardening_variant(overrides: dict[str, object]) -> None:
    assert auth_config_problems(_prod_settings(**overrides)) == []


def test_admin_cookie_secure_effective_derives_from_https_base() -> None:
    assert admin_cookie_secure_effective(
        _prod_settings(admin_cookie_secure=None)
    ) is True
    assert admin_cookie_secure_effective(
        _prod_settings(admin_cookie_secure=False)
    ) is False
    assert admin_cookie_secure_effective(
        _prod_settings(admin_cookie_secure=True)
    ) is True


def test_admin_cookie_secure_dev_defaults_off_even_with_https_base() -> None:
    """dev 本地 http://localhost 登录：留空不能推导出 Secure，否则登录态发不出去。"""
    # 本机 `.env` 可能显式写了 ADMIN_COOKIE_SECURE=false，显式钉住「留空」这一路径，
    # 否则用例验的是环境而不是推导规则。
    dev = Settings(
        app_env="dev", public_base_url="https://ashare-arena.cn", admin_cookie_secure=None
    )
    assert dev.admin_cookie_secure is None
    assert admin_cookie_secure_effective(dev) is False


def test_blank_admin_cookie_secure_means_derive_not_false() -> None:
    assert Settings(admin_cookie_secure="").admin_cookie_secure is None
    assert Settings(admin_cookie_secure="  ").admin_cookie_secure is None
    assert Settings(admin_cookie_secure="true").admin_cookie_secure is True
    assert Settings(admin_cookie_secure="false").admin_cookie_secure is False


def test_user_refresh_cookie_secure_effective_follows_admin_rule() -> None:
    """用户 refresh Cookie 的显式值/留空推导与 `ADMIN_COOKIE_SECURE` 同口径（item 224）。"""
    assert user_refresh_cookie_secure_effective(
        _prod_settings(user_refresh_cookie_secure=None)
    ) is True
    assert user_refresh_cookie_secure_effective(
        _prod_settings(user_refresh_cookie_secure=False)
    ) is False
    assert user_refresh_cookie_secure_effective(
        _prod_settings(user_refresh_cookie_secure=True)
    ) is True
    dev = Settings(
        app_env="dev",
        public_base_url="https://ashare-arena.cn",
        user_refresh_cookie_secure=None,
    )
    assert dev.user_refresh_cookie_secure is None
    assert user_refresh_cookie_secure_effective(dev) is False


def test_blank_user_refresh_cookie_secure_means_derive_not_false() -> None:
    assert Settings(user_refresh_cookie_secure="").user_refresh_cookie_secure is None
    assert Settings(user_refresh_cookie_secure="  ").user_refresh_cookie_secure is None
    assert Settings(user_refresh_cookie_secure="true").user_refresh_cookie_secure is True
    assert Settings(user_refresh_cookie_secure="false").user_refresh_cookie_secure is False


def test_dev_warnings_leave_trace_on_insecure_user_refresh_cookie() -> None:
    """dev 放行但要留痕：告警清单里有这一项；留空（走推导）时不该冒出来。"""
    on = " ".join(
        dev_config_warnings(Settings(app_env="dev", user_refresh_cookie_secure=False))
    )
    assert "USER_REFRESH_COOKIE_SECURE=false" in on
    off = " ".join(
        dev_config_warnings(Settings(app_env="dev", user_refresh_cookie_secure=None))
    )
    assert "USER_REFRESH_COOKIE_SECURE" not in off


def test_cors_credentials_disabled_with_wildcard() -> None:
    assert cors_allow_credentials(["*"]) is False
    assert cors_allow_credentials(["https://a.example.com", "*"]) is False
    assert cors_allow_credentials(["https://a.example.com"]) is True
    assert cors_allow_credentials([]) is True


def test_cors_credentials_disabled_with_null_origin() -> None:
    assert cors_allow_credentials(["null"]) is False
    assert cors_allow_credentials([" NULL "]) is False
    assert cors_allow_credentials(["https://a.example.com", "null"]) is False


def test_service_token_problem_never_echoes_the_secret() -> None:
    secret = "s" * 31  # 过短，触发问题；但问题文案不能把 token 打出来
    problems = auth_config_problems(_prod_settings(arena_service_token=secret))
    assert any("ARENA_SERVICE_TOKEN" in problem for problem in problems)
    assert all(secret not in problem for problem in problems)


def test_dev_cors_wildcard_warns_but_does_not_block() -> None:
    dev = Settings(app_env="dev", cors_origins="*")
    assert auth_config_problems(dev) == []
    assert any("CORS_ORIGINS" in warning for warning in config_warnings(dev))
    assert cors_allow_credentials(dev.cors_origin_list) is False


def test_dev_cors_null_warns_but_does_not_block() -> None:
    dev = Settings(app_env="dev", cors_origins="https://a.example.com,null")
    assert auth_config_problems(dev) == []
    assert any("null" in warning for warning in config_warnings(dev))


def test_blank_explicit_direct_flag_parses_as_false() -> None:
    assert (
        Settings(trust_proxy_headers_explicit_direct="").trust_proxy_headers_explicit_direct
        is False
    )
    assert (
        Settings(trust_proxy_headers_explicit_direct="yes").trust_proxy_headers_explicit_direct
        is True
    )


def test_prod_rejects_malformed_public_base_url() -> None:
    for bad in (
        "arena.example.com",
        "ftp://arena.example.com",
        "https://user:pass@arena.example.com",
        "https://arena.example.com/path?x=1",
        "https://",
        "https://arena.example.com/$(id)",
        " https://arena.example.com",
    ):
        problems = auth_config_problems(_prod_settings(public_base_url=bad))
        assert any("PUBLIC_BASE_URL" in problem for problem in problems), bad


def test_prod_accepts_uppercase_scheme_and_valid_hosts() -> None:
    assert (
        auth_config_problems(
            _prod_settings(
                public_base_url="HTTPS://Arena.Example.com/",
                public_allowed_hosts="",
            )
        )
        == []
    )
    assert (
        auth_config_problems(
            _prod_settings(
                public_base_url="",
                public_allowed_hosts="arena.example.com,10.0.0.5:8080,[::1]:8700",
                trusted_proxy_cidrs="127.0.0.1/32,::1/128,10.0.0.0/24",
            )
        )
        == []
    )


def test_prod_rejects_any_invalid_allowed_hosts_entry() -> None:
    """非法白名单项不能静默忽略：否则服务能起，但所有分发端点都 400。"""
    problems = auth_config_problems(
        _prod_settings(
            public_base_url="",
            public_allowed_hosts="arena.example.com,not a host,*.example.com",
        )
    )
    joined = " | ".join(problems)
    assert "PUBLIC_ALLOWED_HOSTS 含非法项" in joined
    assert "not a host" in joined


def test_prod_rejects_invalid_allowed_hosts_even_with_public_base_url() -> None:
    """安全配置写错一项就拒启动，即使当前走 PUBLIC_BASE_URL、白名单暂时用不到。"""
    problems = auth_config_problems(
        _prod_settings(
            public_base_url="https://arena.example.com",
            public_allowed_hosts="*.example.com",
        )
    )
    assert any("PUBLIC_ALLOWED_HOSTS 含非法项" in problem for problem in problems)


def test_prod_rejects_allowed_hosts_with_no_valid_entry() -> None:
    for raw in (" ", "   ", ",,,", "not a host", "*.example.com", "http://x"):
        problems = auth_config_problems(
            _prod_settings(public_base_url="", public_allowed_hosts=raw)
        )
        joined = " | ".join(problems)
        assert "PUBLIC_ALLOWED_HOSTS" in joined, raw
        # 必须明确是「没有合法项」，而不是被空串检查误判为未配置
        assert "没有合法项" in joined, raw


def test_admin_session_cookie_call_site_uses_effective_secure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调用点必须用推导后的 Secure（删掉这行 / 改回裸 settings 会红）。"""
    from starlette.responses import Response as StarletteResponse

    from app.identity.api.admin_routes import _set_session_cookie

    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "public_base_url", "https://arena.example.com")
    monkeypatch.setattr(settings, "admin_cookie_secure", None)
    response = StarletteResponse()
    _set_session_cookie(response, "session-token")
    assert "secure" in response.headers["set-cookie"].lower()

    monkeypatch.setattr(settings, "admin_cookie_secure", False)
    plain = StarletteResponse()
    _set_session_cookie(plain, "session-token")
    assert "secure" not in plain.headers["set-cookie"].lower()


def test_cors_middleware_call_site_disables_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`main.py` 的 allow_credentials 必须走这条判定（写死 True 会红）。"""
    from app.main import _cors_allow_credentials

    monkeypatch.setattr(settings, "cors_origins", "*")
    assert _cors_allow_credentials() is False
    monkeypatch.setattr(settings, "cors_origins", "null")
    assert _cors_allow_credentials() is False
    monkeypatch.setattr(settings, "cors_origins", "https://a.example.com")
    assert _cors_allow_credentials() is True


def test_dev_anonymous_fallback_defaults_off() -> None:
    """安全整改 A：dev 匿名兜底默认关闭（显式 opt-in）。"""
    assert Settings.model_fields["dev_anonymous_fallback"].default is False
    assert (
        dev_anonymous_fallback_enabled(
            Settings(app_env="dev", dev_anonymous_fallback=False)
        )
        is False
    )
    assert (
        dev_anonymous_fallback_enabled(
            Settings(app_env="test", dev_anonymous_fallback=False)
        )
        is False
    )
    # test/local 需要显式放宽开关；没有开关时兜底不生效
    assert not dev_anonymous_fallback_enabled(
        Settings(app_env="test", dev_anonymous_fallback=True)
    )
    assert dev_anonymous_fallback_enabled(
        Settings(
            app_env="test",
            allow_insecure_dev_defaults=True,
            dev_anonymous_fallback=True,
        )
    )


def test_dev_anonymous_fallback_requires_dev_env_optin_and_no_forced_auth() -> None:
    assert dev_anonymous_fallback_enabled(
        Settings(app_env="dev", dev_anonymous_fallback=True)
    )
    assert not dev_anonymous_fallback_enabled(
        Settings(app_env="dev", dev_anonymous_fallback=True, api_auth_required=True)
    )
    assert not dev_anonymous_fallback_enabled(
        Settings(app_env="prod", dev_anonymous_fallback=True)
    )
    assert not dev_anonymous_fallback_enabled(
        Settings(app_env="", dev_anonymous_fallback=True)
    )


def test_dev_warnings_reflect_fallback_optin() -> None:
    off = " ".join(
        dev_config_warnings(Settings(app_env="dev", dev_anonymous_fallback=False))
    )
    assert "DEV_ANONYMOUS_FALLBACK=true" not in off
    assert "owner:dev 兜底" not in off
    on = " ".join(
        dev_config_warnings(Settings(app_env="dev", dev_anonymous_fallback=True))
    )
    assert "DEV_ANONYMOUS_FALLBACK=true" in on
    assert "owner:dev 兜底" in on


def test_empty_or_common_flag_spellings_do_not_crash_startup() -> None:
    """`.env` 里 `DEV_ANONYMOUS_FALLBACK=` 留空按 false；1/yes/on 等常见写法也认。"""
    assert Settings(dev_anonymous_fallback="").dev_anonymous_fallback is False
    assert Settings(dev_anonymous_fallback="  ").dev_anonymous_fallback is False
    for raw in ("1", "true", "TRUE", "yes", "On"):
        assert Settings(dev_anonymous_fallback=raw).dev_anonymous_fallback is True
    for raw in ("0", "false", "NO", "off"):
        assert Settings(dev_anonymous_fallback=raw).dev_anonymous_fallback is False


def test_whitespace_owner_key_is_treated_as_unset() -> None:
    """`X-ZT-Key: ' '` 不能匹配纯空白配置：启动时 strip，空白即未配置。"""
    blank = Settings(app_env="prod", zt_owner_key="   ")
    assert blank.zt_owner_key == ""
    assert any("ZT_OWNER_KEY" in problem for problem in auth_config_problems(blank))
    assert Settings(zt_owner_key="  real-key  ").zt_owner_key == "real-key"


def test_non_dev_optin_flag_is_reported_as_config_problem() -> None:
    """非 dev 环境把 DEV_ANONYMOUS_FALLBACK 打开是无效配置，必须报出来。"""
    problems = auth_config_problems(
        _prod_settings(dev_anonymous_fallback=True)
    )
    assert any("DEV_ANONYMOUS_FALLBACK" in problem for problem in problems)
    assert auth_config_problems(_prod_settings(dev_anonymous_fallback=False)) == []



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
    """审计 P2-4：非 dev 环境即使 `api_auth_required=false` / dev 兜底开关为 true，匿名也不能签发 apikey。"""
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", True)
    monkeypatch.setattr(settings, "zt_owner_key", "")

    response = await api_client.post(
        f"/api/v1/agents/{agent.agent_id}/apikeys", json={"name": "item92"}
    )

    assert response.status_code == 403, response.text
    assert response.json()["data"]["code"] == "auth.owner_key_unconfigured"


async def test_dev_config_keeps_anonymous_apikey_self_service(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    """显式 dev + 显式 opt-in 保留本地便利：不配置 owner key 也能签 apikey。"""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", True)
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
    monkeypatch.setattr(settings, "dev_anonymous_fallback", True)
    monkeypatch.setattr(settings, "dev_principal_id", agent.principal_id)

    response = await api_client.get("/api/v1/agent/me")

    assert response.status_code == 401, response.text


async def test_dev_config_keeps_agent_fallback(
    api_client: AsyncClient, agent: AgentFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "api_auth_required", False)
    monkeypatch.setattr(settings, "dev_anonymous_fallback", True)
    monkeypatch.setattr(settings, "dev_principal_id", agent.principal_id)

    response = await api_client.get("/api/v1/agent/me")

    assert response.status_code == 200, response.text
    assert response.json()["data"]["agent_id"] == str(agent.agent_id)


# ------------------------------------------- P2-1：allowlist-only + 默认回环代理


def test_allowlist_only_with_default_loopback_starts_with_effective_warning() -> None:
    """同机 nginx 的默认回环是合法部署：不拒绝启动，只告警列出生效配置。"""
    config = _prod_settings(
        public_base_url="",
        public_allowed_hosts="arena.example.com",
        trusted_proxy_cidrs="127.0.0.1/32,::1/128",
    )
    assert auth_config_problems(config) == []
    warnings = validate_auth_settings(config)
    joined = "\n".join(warnings)
    assert "TRUSTED_PROXY_CIDRS=127.0.0.1/32,::1/128" in joined
    assert "TRUST_PROXY_HEADERS=True" in joined
    assert "PUBLIC_BASE_URL=<未配置" in joined


def test_allowlist_only_passes_with_explicit_base_or_real_proxy_cidrs() -> None:
    explicit = _prod_settings(
        public_base_url="https://arena.example.com",
        public_allowed_hosts="arena.example.com",
        trusted_proxy_cidrs="127.0.0.1/32,::1/128",
    )
    assert auth_config_problems(explicit) == []

    real_proxy = _prod_settings(
        public_base_url="",
        public_allowed_hosts="arena.example.com",
        trusted_proxy_cidrs="127.0.0.1/32,::1/128,10.0.0.0/24",
    )
    assert auth_config_problems(real_proxy) == []


def test_trusted_proxy_cidrs_host_bits_are_rejected() -> None:
    """严格解析：主机位非 0 的写法（10.1.1.1/8）启动期报错，不静默放宽。"""
    problems = auth_config_problems(
        _prod_settings(trusted_proxy_cidrs="10.1.1.1/8")
    )
    assert any("TRUSTED_PROXY_CIDRS" in problem and "非法项" in problem for problem in problems)


# ------------------------------------------- CORS 调用点：中间件注册处变异必红


def test_cors_middleware_registration_disables_credentials_for_wildcard() -> None:
    """把 `allow_credentials=_cors_allow_credentials()` 写死 True 会红。

    之前只断言 `_cors_allow_credentials()` 的返回值，改 `add_middleware` 的实参不红；
    这里起子进程用 `CORS_ORIGINS=*` 重新 import `app.main`，直接读 CORSMiddleware
    注册的 kwargs。
    """
    backend_dir = Path(__file__).resolve().parents[1]
    code = (
        "from starlette.middleware.cors import CORSMiddleware\n"
        "from app.main import app\n"
        "print([m.kwargs['allow_credentials'] for m in app.user_middleware "
        "if m.cls is CORSMiddleware])\n"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if key.lower() not in {"all_proxy", "http_proxy", "https_proxy"}
    }
    env.update(
        {
            "APP_ENV": "dev",
            "CORS_ORIGINS": "*",
            "PYTHONPATH": str(backend_dir),
        }
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[False]", result.stdout
