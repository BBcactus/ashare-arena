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

from urllib.parse import urlsplit

from app.core.config import Settings
from app.shared.kernel.public_url import public_base_url_problem, split_allowed_hosts

#: 允许 dev 兜底的环境名。CI 用 `APP_ENV=test`，与本地 `dev` 同口径。
DEV_ENVS: frozenset[str] = frozenset({"dev", "test", "local"})

#: `user_jwt_secret` 的出厂默认值；非 dev 环境等于它即拒绝启动。
DEFAULT_USER_JWT_SECRET = "dev-only-insecure-secret-change-me"
MIN_USER_JWT_SECRET_LENGTH = 32
MIN_OWNER_KEY_LENGTH = 16
MIN_INVITE_CODE_LENGTH = 8
#: 服务间 token（`ARENA_SERVICE_TOKEN`）最短长度：32 字符随机串（128 bit）。
MIN_SERVICE_TOKEN_LENGTH = 32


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


def _public_base_is_https(settings: Settings) -> bool:
    base = (settings.public_base_url or "").strip()
    if not base:
        return False
    try:
        return urlsplit(base).scheme.lower() == "https"
    except ValueError:  # 畸形 URL 由 public_base_url_problem 单独报，这里只当「不是 https」
        return False


def admin_cookie_secure_effective(settings: Settings) -> bool:
    """管理后台会话 Cookie 的 Secure 生效值（`admin_routes` 下发 Cookie 时用）。

    - 显式 true / false：照配置；
    - `None`（留空）：非 dev 由 `PUBLIC_BASE_URL=https://` 推导；dev 保持 false，
      本地 http://localhost 登录才能用。非 dev 推导不出时启动期已拒绝（见
      `auth_config_problems`），运行期不会走到「HTTPS 站点发明文 Cookie」。
    """
    if settings.admin_cookie_secure is not None:
        return settings.admin_cookie_secure
    if is_dev_env(settings.app_env):
        return False
    return _public_base_is_https(settings)


def cors_allow_credentials(origins: list[str]) -> bool:
    """CORS 是否允许浏览器携带凭据：`*` 与 `allow_credentials=True` 互斥。

    浏览器会直接拒绝「`Access-Control-Allow-Origin: *` + 凭据」的响应；更糟的是
    如果放行它，任意站点都能带着管理员 Cookie 跨域调用（CSRF/数据外泄）。
    非 dev 环境含 `*` 会在启动期被拒绝；这里保证运行期也不会拼出非法组合。
    """
    return "*" not in origins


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
        elif not _public_base_is_https(settings):
            # 生产安装链路（install.sh / 运行包 / MCP 模板）里的地址全部取自这里，
            # http 会让脚本和 token 走明文信道。allowlist-only 模式没有此项，只告警。
            problems.append(
                f"APP_ENV={env} 但 PUBLIC_BASE_URL 不是 https://：分发的安装脚本与 MCP 地址"
                "会走明文信道；改为 https://（反代 TLS 终止也配 https:// 的对外地址）"
            )
    problems.extend(_transport_problems(settings, env))
    return problems


def _transport_problems(settings: Settings, env: str) -> list[str]:
    """传输层/浏览器侧硬化：CORS、代理信任、Secure Cookie、服务间 token。"""
    problems: list[str] = []
    if "*" in settings.cors_origin_list:
        problems.append(
            f"APP_ENV={env} 但 CORS_ORIGINS 含通配 *：与 allow_credentials=True 组合时"
            "浏览器会拒绝，且等于放任意站点带管理员 Cookie 跨域调用；非 dev 必须逐个列出"
            " origin（如 https://ashare-arena.cn）"
        )
    if settings.trust_proxy_headers and settings.trust_proxy_headers_explicit_direct:
        problems.append(
            f"APP_ENV={env} 但 TRUST_PROXY_HEADERS=true 与 "
            "TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true 同时开启：「信任代理头」与「声明直连」"
            "互相矛盾，必须只保留一个"
        )
    elif not settings.trust_proxy_headers and not settings.trust_proxy_headers_explicit_direct:
        problems.append(
            f"APP_ENV={env} 但 TRUST_PROXY_HEADERS=false 且未显式声明直连：反向代理后所有请求的"
            "来源 IP 会塌缩成代理地址（IP 限流共用一个桶、审计 client_ip 失真）；"
            "在 nginx/SLB 后设 TRUST_PROXY_HEADERS=true，确为直连才设 "
            "TRUST_PROXY_HEADERS_EXPLICIT_DIRECT=true"
        )
    cookie = settings.admin_cookie_secure
    if cookie is False:
        problems.append(
            f"APP_ENV={env} 但 ADMIN_COOKIE_SECURE 显式 false：管理后台会话 Cookie 在 HTTPS "
            "下也允许明文传输；改为 true，或留空由 PUBLIC_BASE_URL=https:// 推导"
        )
    elif cookie is None and not _public_base_is_https(settings):
        problems.append(
            f"APP_ENV={env} 且 ADMIN_COOKIE_SECURE 未设置、PUBLIC_BASE_URL 不是 https://："
            "无法推导 Secure Cookie；请显式设 ADMIN_COOKIE_SECURE=true，或配置 https:// 的 "
            "PUBLIC_BASE_URL"
        )
    service_token = (settings.arena_service_token or "").strip()
    if service_token and len(service_token) < MIN_SERVICE_TOKEN_LENGTH:
        problems.append(
            f"ARENA_SERVICE_TOKEN 过短（< {MIN_SERVICE_TOKEN_LENGTH} 字符）：服务间 token 可被"
            "暴力猜中；用 openssl rand -hex 32 生成，不用就留空（服务通道关闭）"
        )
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
    if "*" in settings.cors_origin_list:
        warnings.append(
            "CORS_ORIGINS 含 *：allow_credentials 已自动关闭（浏览器不允许 `*` 与凭据同用）；"
            "需要跨域携带登录态时请列出具体 origin（非 dev 环境拒绝 *）"
        )
    if settings.admin_cookie_secure is False:
        warnings.append("ADMIN_COOKIE_SECURE=false：仅限本地 http 开发；HTTPS 部署必须为 Secure")
    return warnings


def non_dev_config_warnings(settings: Settings) -> list[str]:
    """非 dev 环境放行但要留痕的配置（启动日志打印）。"""
    if is_dev_env(settings.app_env):
        return []
    base = (settings.public_base_url or "").strip()
    valid_hosts, _ = split_allowed_hosts(settings.public_allowed_hosts or "")
    if not base and valid_hosts:
        return [
            (
                "只配置了 PUBLIC_ALLOWED_HOSTS、没有 PUBLIC_BASE_URL：对外地址的 scheme 由请求/代理头"
                "决定，可能拼出 http://；生产安装链路要求 https，建议同时配置 https:// 的 "
                "PUBLIC_BASE_URL（allowlist-only 模式仅告警、不拒绝启动）"
            )
        ]
    return []


def config_warnings(settings: Settings) -> list[str]:
    """启动日志里的配置告警（dev / 非 dev 都可能有，均不阻塞启动）。"""
    return [*dev_config_warnings(settings), *non_dev_config_warnings(settings)]


def validate_auth_settings(settings: Settings) -> list[str]:
    """启动期入口：非 dev 弱配置抛 `InsecureAuthConfig`，否则返回告警清单。"""
    problems = auth_config_problems(settings)
    if problems:
        raise InsecureAuthConfig(
            "鉴权配置不安全，拒绝启动（生产请显式配置）：\n- " + "\n- ".join(problems)
        )
    return config_warnings(settings)
