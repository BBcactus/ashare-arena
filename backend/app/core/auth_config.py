"""启动期鉴权配置校验（item 92，审计 A.4 / P2-4 / P1-I）+ dev 兜底显式 opt-in。

背景：`api_auth_required` 默认 False，旧版 `require_agent` / `require_owner` 在无凭证时
会回落到 dev 主体。生产若忘了打开开关，匿名就能用 owner 通道自助建 agent、签 apikey。
修法是把「dev 便利」绑到显式 dev 环境（`APP_ENV=dev/test/local`），并在非 dev 环境
启动时校验弱配置、**拒绝启动**——配置错误要在启动时炸，不能等到被利用。
安全整改 A（VULN-01/02/12）：dev 兜底再收紧为**显式 opt-in**（`DEV_ANONYMOUS_FALLBACK`,
默认 false）——即使 `APP_ENV=dev`，默认也不再把匿名请求变成默认 agent 或 `owner:dev`；
本地开发需要无凭证便利时必须在 `.env` 显式打开。

分工：
- `dev_anonymous_fallback_enabled` 是 `identity/api/deps.py` 判 dev 兜底是否可用的唯一开关；
- `is_dev_env` 只判环境名；
- `auth_config_problems` 返回问题清单（测试可直接断言）；
- `validate_auth_settings` 在 `app/main.py` 的 lifespan 最前面调用，弱配置抛
  `InsecureAuthConfig`；dev 环境返回警告清单，由启动日志记录（不阻塞本地开发）。
"""
from __future__ import annotations

from app.core.config import Settings
from app.shared.kernel.public_url import public_base_url_problem, split_allowed_hosts

#: 允许 dev 兜底的环境名。CI 用 `APP_ENV=test`，与本地 `dev` 同口径。
DEV_ENVS: frozenset[str] = frozenset({"dev", "test", "local"})

#: `user_jwt_secret` 的出厂默认值；非 dev 环境等于它即拒绝启动。
DEFAULT_USER_JWT_SECRET = "dev-only-insecure-secret-change-me"
MIN_USER_JWT_SECRET_LENGTH = 32
MIN_OWNER_KEY_LENGTH = 16
MIN_INVITE_CODE_LENGTH = 8


class InsecureAuthConfig(RuntimeError):
    """非 dev 环境的鉴权配置过弱：拒绝启动（fail closed）。"""


def is_dev_env(app_env: str) -> bool:
    return (app_env or "").strip().lower() in DEV_ENVS


def dev_anonymous_fallback_enabled(settings: Settings) -> bool:
    """dev 匿名兜底是否允许：显式 dev 环境 + 显式 opt-in + 未强制鉴权，三者缺一不可。"""
    return (
        is_dev_env(settings.app_env)
        and settings.dev_anonymous_fallback
        and not settings.api_auth_required
    )


def auth_config_problems(settings: Settings) -> list[str]:
    """非 dev 环境下必须满足的鉴权配置；返回空列表 = 可以启动。"""
    if is_dev_env(settings.app_env):
        return []
    problems: list[str] = []
    raw_env = (settings.app_env or "").strip()
    env = raw_env or "<未设置>"
    if not raw_env:
        # fail-closed（item 92 P2-3）：没有显式声明环境时绝不能默认按 dev 启动，
        # 否则生产漏配 APP_ENV 就等于静默关闭整套启动门禁与 dev 兜底限制。
        problems.append(
            "APP_ENV 未设置：必须显式设为 dev/test/local（本地）或 prod（生产），"
            "服务不会默认按 dev 启动"
        )
    if not settings.api_auth_required:
        problems.append(
            f"APP_ENV={env} 但 API_AUTH_REQUIRED=false：读接口会退化成匿名访问"
        )
    if not settings.zt_owner_key:
        problems.append(
            f"APP_ENV={env} 但 ZT_OWNER_KEY 为空：owner 写接口全关，管理功能不可用"
        )
    elif len(settings.zt_owner_key) < MIN_OWNER_KEY_LENGTH:
        problems.append(
            f"ZT_OWNER_KEY 过短（< {MIN_OWNER_KEY_LENGTH} 字符）：弱 key 可被暴力猜中"
        )
    if settings.dev_anonymous_fallback:
        problems.append(
            f"APP_ENV={env} 但 DEV_ANONYMOUS_FALLBACK=true：dev 匿名兜底在非 dev 环境"
            "不会生效，请显式设为 false"
        )
    secret = settings.user_jwt_secret or ""
    if not secret:
        problems.append("USER_JWT_SECRET 为空：无法验证用户登录凭证")
    elif secret == DEFAULT_USER_JWT_SECRET:
        problems.append(
            "USER_JWT_SECRET 仍是出厂默认值：任何人都能伪造用户 JWT（openssl rand -hex 32）"
        )
    elif len(secret) < MIN_USER_JWT_SECRET_LENGTH:
        problems.append(
            f"USER_JWT_SECRET 过短（< {MIN_USER_JWT_SECRET_LENGTH} 字符）：HS256 可被暴力破解"
        )
    if settings.user_registration_open:
        invite = (settings.user_registration_invite_code or "").strip()
        if not invite:
            problems.append(
                f"APP_ENV={env} 但 USER_REGISTRATION_OPEN=true 且未配置 "
                "USER_REGISTRATION_INVITE_CODE：匿名可无限注册（VULN-05）；"
                "请设 USER_REGISTRATION_OPEN=false（改由 owner/admin 开户），"
                "或配置 USER_REGISTRATION_INVITE_CODE"
            )
        elif len(invite) < MIN_INVITE_CODE_LENGTH:
            problems.append(
                f"USER_REGISTRATION_INVITE_CODE 过短（< {MIN_INVITE_CODE_LENGTH} 字符）："
                "共享邀请码容易被暴力猜中"
            )
    base_url = (settings.public_base_url or "").strip()
    allowed_raw = settings.public_allowed_hosts or ""
    valid_hosts, invalid_hosts = split_allowed_hosts(allowed_raw)
    if invalid_hosts:
        # 白名单是安全配置：写错一项就拒绝启动，而不是请求期静默忽略后「全 400」。
        problems.append(
            f"PUBLIC_ALLOWED_HOSTS 含非法项：{', '.join(invalid_hosts[:5])}"
            + (" …" if len(invalid_hosts) > 5 else "")
            + "（只接受 host 或 host:port，逗号/分号分隔）"
        )
    if not base_url and not valid_hosts:
        problems.append(
            f"APP_ENV={env} 但 PUBLIC_BASE_URL 未配置且 PUBLIC_ALLOWED_HOSTS 没有合法项："
            "对外分发地址无法确定（Host 不可信），拒绝启动；生产必须配置 "
            "PUBLIC_BASE_URL，或至少配置 PUBLIC_ALLOWED_HOSTS 白名单"
        )
    elif base_url:
        base_problem = public_base_url_problem(settings.public_base_url or "")
        if base_problem:
            problems.append(base_problem)
    return problems


def dev_config_warnings(settings: Settings) -> list[str]:
    """dev 环境放行但要留痕的弱配置（启动日志打印，不阻塞本地开发）。"""
    if not is_dev_env(settings.app_env):
        return []
    warnings: list[str] = []
    fallback = dev_anonymous_fallback_enabled(settings)
    if fallback:
        warnings.append(
            "DEV_ANONYMOUS_FALLBACK=true：匿名请求会以默认 agent / owner:dev 执行"
            "（仅限本机开发，共享或内网实例禁止开启）"
        )
    if not settings.zt_owner_key:
        if fallback:
            warnings.append(
                "ZT_OWNER_KEY 未配置：owner 写接口走 owner:dev 兜底（仅限本地开发）"
            )
        else:
            warnings.append("ZT_OWNER_KEY 未配置：owner 写接口已关闭（匿名兜底未开启）")
    if (settings.user_jwt_secret or "") == DEFAULT_USER_JWT_SECRET:
        warnings.append("USER_JWT_SECRET 是出厂默认值，仅限本地开发")
    if settings.user_registration_open and not (
        settings.user_registration_invite_code or ""
    ).strip():
        warnings.append(
            "USER_REGISTRATION_OPEN=true 且未配置邀请码：自助注册仅限本地开发"
            "（非 dev 环境会拒绝启动）"
        )
    return warnings


def validate_auth_settings(settings: Settings) -> list[str]:
    """启动期入口：非 dev 弱配置抛 `InsecureAuthConfig`，否则返回 dev 警告清单。"""
    problems = auth_config_problems(settings)
    if problems:
        raise InsecureAuthConfig(
            "鉴权配置不安全，拒绝启动（生产请显式配置）：\n- " + "\n- ".join(problems)
        )
    return dev_config_warnings(settings)
