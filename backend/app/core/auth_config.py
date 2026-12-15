"""启动期鉴权配置校验（item 92，审计 A.4 / P2-4 / P1-I）。

背景：`api_auth_required` 默认 False，`require_agent` / `require_owner` 在无凭证时
回落到 dev 主体。生产若忘了打开开关，匿名就能用 owner 通道自助建 agent、签 apikey。
修法是把「dev 便利」绑到显式 dev 环境（`APP_ENV=dev/test/local`），并在非 dev 环境
启动时校验弱配置、**拒绝启动**——配置错误要在启动时炸，不能等到被利用。

分工：
- `is_dev_env` 给 `identity/api/deps.py` 判 dev 兜底是否可用（唯一开关）；
- `auth_config_problems` 返回问题清单（测试可直接断言）；
- `validate_auth_settings` 在 `app/main.py` 的 lifespan 最前面调用，弱配置抛
  `InsecureAuthConfig`；dev 环境返回警告清单，由启动日志记录（不阻塞本地开发）。
"""
from __future__ import annotations

from urllib.parse import urlsplit

from app.core.config import Settings

#: 允许 dev 兜底的环境名。CI 用 `APP_ENV=test`，与本地 `dev` 同口径。
DEV_ENVS: frozenset[str] = frozenset({"dev", "test", "local"})

#: `user_jwt_secret` 的出厂默认值；非 dev 环境等于它即拒绝启动。
DEFAULT_USER_JWT_SECRET = "dev-only-insecure-secret-change-me"
MIN_USER_JWT_SECRET_LENGTH = 32
MIN_OWNER_KEY_LENGTH = 16


class InsecureAuthConfig(RuntimeError):
    """非 dev 环境的鉴权配置过弱：拒绝启动（fail closed）。"""


def is_dev_env(app_env: str) -> bool:
    return (app_env or "").strip().lower() in DEV_ENVS


def _public_base_url_problem(value: str) -> str | None:
    """`PUBLIC_BASE_URL` 形态校验：必须是无 userinfo / 无查询串的 http(s) 地址。"""
    raw = value.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "PUBLIC_BASE_URL 不能包含空白或控制字符"
    if any(ch in raw for ch in "\"'`\\@"):
        return "PUBLIC_BASE_URL 不能包含引号 / 反斜杠 / userinfo（@）"
    if ".." in raw:
        return "PUBLIC_BASE_URL 不能包含路径穿越 .."
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "PUBLIC_BASE_URL 无法解析"
    if parsed.scheme not in {"http", "https"}:
        return "PUBLIC_BASE_URL 必须以 http:// 或 https:// 开头"
    if not parsed.hostname:
        return "PUBLIC_BASE_URL 缺少主机名"
    if parsed.username is not None or parsed.password is not None:
        return "PUBLIC_BASE_URL 不能包含 userinfo"
    if parsed.query or parsed.fragment:
        return "PUBLIC_BASE_URL 不能包含查询串或片段"
    try:
        _ = parsed.port
    except ValueError:
        return "PUBLIC_BASE_URL 端口非法"
    if parsed.path and parsed.path != "/":
        if any(seg == ".." for seg in parsed.path.split("/")):
            return "PUBLIC_BASE_URL 不能包含路径穿越 .."
        if not all(ch.isalnum() or ch in "._~/-" for ch in parsed.path):
            return "PUBLIC_BASE_URL 路径包含非法字符"
    return None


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
    base_url = (settings.public_base_url or "").strip()
    allowed_hosts = (settings.public_allowed_hosts or "").strip()
    if not base_url and not allowed_hosts:
        problems.append(
            f"APP_ENV={env} 但 PUBLIC_BASE_URL 未配置且 PUBLIC_ALLOWED_HOSTS 为空："
            "对外分发地址无法确定（Host 不可信），拒绝启动；生产必须配置 "
            "PUBLIC_BASE_URL，或至少配置 PUBLIC_ALLOWED_HOSTS 白名单"
        )
    elif base_url:
        base_problem = _public_base_url_problem(base_url)
        if base_problem:
            problems.append(base_problem)
    return problems


def dev_config_warnings(settings: Settings) -> list[str]:
    """dev 环境放行但要留痕的弱配置（启动日志打印，不阻塞本地开发）。"""
    if not is_dev_env(settings.app_env):
        return []
    warnings: list[str] = []
    if not settings.api_auth_required:
        warnings.append(
            "API_AUTH_REQUIRED=false：无凭证请求会以 dev 主体执行（仅限 APP_ENV=dev）"
        )
    if not settings.zt_owner_key:
        warnings.append(
            "ZT_OWNER_KEY 未配置：owner 写接口走 owner:dev 兜底（仅限 APP_ENV=dev）"
        )
    if (settings.user_jwt_secret or "") == DEFAULT_USER_JWT_SECRET:
        warnings.append("USER_JWT_SECRET 是出厂默认值，仅限本地开发")
    return warnings


def validate_auth_settings(settings: Settings) -> list[str]:
    """启动期入口：非 dev 弱配置抛 `InsecureAuthConfig`，否则返回 dev 警告清单。"""
    problems = auth_config_problems(settings)
    if problems:
        raise InsecureAuthConfig(
            "鉴权配置不安全，拒绝启动（生产请显式配置）：\n- " + "\n- ".join(problems)
        )
    return dev_config_warnings(settings)
