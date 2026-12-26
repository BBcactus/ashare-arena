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
from app.shared.kernel.proxy_trust import parse_trusted_cidrs
from app.shared.kernel.public_url import public_base_url_problem, split_allowed_hosts

#: 只有**显式** `APP_ENV=dev` 才算开发环境（大小写/空白归一后）。`test` / `local`
#: 等其它取值一律走非 dev 启动闸门，避免拼写变体或共享 CI 环境静默关闭全套门禁。
DEV_ENVS: frozenset[str] = frozenset({"dev"})

#: 允许通过 `ALLOW_INSECURE_DEV_DEFAULTS=true` 显式放宽的本地环境（test/local；
#: dev 本身即本地开发）。`prod` / `staging` / 空串 / 未设置即使打开开关也拒绝。
LOCAL_ENVS: frozenset[str] = frozenset({"dev", "test", "local"})

#: `user_jwt_secret` 的出厂默认值；非 dev 环境等于它即拒绝启动。
DEFAULT_USER_JWT_SECRET = "dev-only-insecure-secret-change-me"
MIN_USER_JWT_SECRET_LENGTH = 32
MIN_OWNER_KEY_LENGTH = 16
MIN_INVITE_CODE_LENGTH = 8
#: 服务间 token（`ARENA_SERVICE_TOKEN`）最短长度：32 **字节**（256 bit 随机串的
#: 一半强度仍够用；按字节算，避免「11 个汉字 = 33 字节但只有 11 个字符」被放过）。
MIN_SERVICE_TOKEN_LENGTH = 32
#: 不同字符数下限：`"a"*32`、`"ab"*16` 这类低熵串即使够长也不算合格；随机 hex 32
#: 位通常有 13+ 种不同字符，8 是很低但能挡掉明显凑数的最低要求。
MIN_SERVICE_TOKEN_DISTINCT_CHARS = 8


class InsecureAuthConfig(RuntimeError):
    """非 dev 环境的鉴权配置过弱：拒绝启动（fail closed）。"""


def _normalized_env(app_env: str) -> str:
    return (app_env or "").strip().lower()


def is_dev_env(app_env: str) -> bool:
    return _normalized_env(app_env) in DEV_ENVS


def insecure_dev_defaults_allowed(settings: Settings) -> bool:
    """是否允许弱默认值（跳过非 dev 启动闸门）。

    `APP_ENV=dev` 本身就是显式本地开发；`test` / `local` 需要
    `ALLOW_INSECURE_DEV_DEFAULTS=true` 才放宽。其它环境（含空串/未设置）永远不放宽。
    """
    env = _normalized_env(settings.app_env)
    if env in DEV_ENVS:
        return True
    return env in LOCAL_ENVS and settings.allow_insecure_dev_defaults


def dev_anonymous_fallback_enabled(settings: Settings) -> bool:
    """dev 匿名兜底是否允许：本地放宽生效 + 显式 opt-in + 未强制鉴权，三者缺一不可。"""
    return (
        insecure_dev_defaults_allowed(settings)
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
    if insecure_dev_defaults_allowed(settings):
        return False
    return _public_base_is_https(settings)


def user_refresh_cookie_secure_effective(settings: Settings) -> bool:
    """用户 refresh Cookie 的 Secure 生效值（item 224，与 `ADMIN_COOKIE_SECURE` 同口径）。"""
    if settings.user_refresh_cookie_secure is not None:
        return settings.user_refresh_cookie_secure
    if insecure_dev_defaults_allowed(settings):
        return False
    return _public_base_is_https(settings)


def cors_allow_credentials(origins: list[str]) -> bool:
    """CORS 是否允许浏览器携带凭据：`*` / `null` 与 `allow_credentials=True` 互斥。

    浏览器会直接拒绝「`Access-Control-Allow-Origin: *` + 凭据」的响应；更糟的是
    如果放行它，任意站点都能带着管理员 Cookie 跨域调用（CSRF/数据外泄）。`null`
    是沙箱 iframe / 本地文件等不可信来源的 Origin，同样不能带凭据。
    非 dev 环境这两种形态会在启动期被拒绝；这里保证运行期也不会拼出非法组合。
    """
    blocked = {"*", "null"}
    return not any(origin.strip().lower() in blocked for origin in origins)


def auth_config_problems(settings: Settings) -> list[str]:
    """非 dev 环境下必须满足的鉴权配置；返回空列表 = 可以启动。"""
    if insecure_dev_defaults_allowed(settings):
        return []
    problems: list[str] = []
    raw_env = (settings.app_env or "").strip()
    env = raw_env or "<未设置>"
    if not raw_env:
        # fail-closed（item 92 P2-3）：没有显式声明环境时绝不能默认按 dev 启动，
        # 否则生产漏配 APP_ENV 就等于静默关闭整套启动门禁与 dev 兜底限制。
        problems.append(
            "APP_ENV 未设置：必须显式设为 dev（本地）或 prod（生产）；test/local 需要"
            "同时设 ALLOW_INSECURE_DEV_DEFAULTS=true，服务不会默认按 dev 启动"
        )
    if settings.allow_insecure_dev_defaults:
        # 开关只对 dev/test/local 生效；其它环境打开它说明部署方误以为能放宽生产闸门。
        problems.append(
            f"APP_ENV={env} 但 ALLOW_INSECURE_DEV_DEFAULTS=true：该开关只允许 dev/test/local "
            "放宽弱默认值，staging/prod/未设置一律拒绝；生产请设回 false 并补齐强配置"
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
            # http 会让脚本和 token 走明文信道。allowlist-only 模式的 https 只能靠
            # 可信代理的 X-Forwarded-Proto（只告警）；声明直连时由下面 F2 直接拒绝。
            problems.append(
                f"APP_ENV={env} 但 PUBLIC_BASE_URL 不是 https://：分发的安装脚本与 MCP 地址"
                "会走明文信道；改为 https://（反代 TLS 终止也配 https:// 的对外地址）"
            )
    if not base_url and valid_hosts and not settings.trust_proxy_headers:
        # F2：allowlist-only + 声明直连时对外地址只能从请求 scheme 推导；反代终止 TLS
        # 时请求是 http，会把安装链接/回跳/包内地址全发成明文。要么显式配 https base，
        # 要么走可信代理让 X-Forwarded-Proto 生效。
        problems.append(
            f"APP_ENV={env} 但只配了 PUBLIC_ALLOWED_HOSTS、PUBLIC_BASE_URL 为空，且声明直连"
            "（TRUST_PROXY_HEADERS=false）：反代终止 TLS 时对外地址会从请求推导成 http://，"
            "安装脚本/回跳会走明文。请配 PUBLIC_BASE_URL=https://…，或改走反代信任"
            "（TRUST_PROXY_HEADERS=true + TRUSTED_PROXY_CIDRS）"
        )
    problems.extend(_transport_problems(settings, env))
    return problems


def _transport_problems(settings: Settings, env: str) -> list[str]:
    """传输层/浏览器侧硬化：CORS、代理信任、Secure Cookie、服务间 token。"""
    problems: list[str] = []
    origins = settings.cors_origin_list
    if "*" in origins:
        problems.append(
            f"APP_ENV={env} 但 CORS_ORIGINS 含通配 *：与 allow_credentials=True 组合时"
            "浏览器会拒绝，且等于放任意站点带管理员 Cookie 跨域调用；非 dev 必须逐个列出"
            " origin（如 https://ashare-arena.cn）"
        )
    if any(origin.strip().lower() == "null" for origin in origins):
        # 沙箱 iframe / file:// 页面发出的 `Origin: null`；放行等于任意页面可带凭据调用。
        problems.append(
            f"APP_ENV={env} 但 CORS_ORIGINS 含 null：它代表沙箱/本地文件等不可信来源，"
            "不允许携带凭据跨域；非 dev 请删掉 null 并逐个列出真实 origin"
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
    if settings.trust_proxy_headers:
        networks, invalid = parse_trusted_cidrs(settings.trusted_proxy_cidrs)
        if invalid:
            problems.append(
                f"TRUSTED_PROXY_CIDRS 含非法项：{', '.join(invalid[:5])}"
                "（只接受 CIDR，主机位必须为 0；裸 IP 按 /32，如 127.0.0.1/32；"
                "逗号/分号分隔）"
            )
        elif not networks:
            problems.append(
                f"APP_ENV={env} 但 TRUST_PROXY_HEADERS=true 而 TRUSTED_PROXY_CIDRS 为空："
                "所有请求都会被当成直连、转发头一律不采信；把反代的 CIDR 配上（默认只信 "
                "127.0.0.1/32,::1/128）"
            )
        elif any(network.prefixlen == 0 for network in networks):
            problems.append(
                "TRUSTED_PROXY_CIDRS 含 0.0.0.0/0 或 ::/0：等于信任任意对端，"
                "直连客户端可伪造 X-Forwarded-*；只写反代实际地址/网段"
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
    # 用户 refresh Cookie 与管理员 Cookie 同口径（item 224）：它是 30 天长效凭证，
    # 明文过网等于把「重新登录之前一直有效」的票交给链路上任何观察者。运行期组 Cookie
    # 属性用的是 `user_refresh_cookie_secure_effective`，同一套判据必须在这里也拦住。
    user_cookie = settings.user_refresh_cookie_secure
    if user_cookie is False:
        problems.append(
            f"APP_ENV={env} 但 USER_REFRESH_COOKIE_SECURE 显式 false：用户 refresh Cookie（30 天"
            "长效凭证）在 HTTPS 下也允许明文传输；改为 true，或留空由 PUBLIC_BASE_URL=https:// 推导"
        )
    elif user_cookie is None and not _public_base_is_https(settings):
        problems.append(
            f"APP_ENV={env} 且 USER_REFRESH_COOKIE_SECURE 未设置、PUBLIC_BASE_URL 不是 https://："
            "无法推导 Secure Cookie；请显式设 USER_REFRESH_COOKIE_SECURE=true，或配置 https:// 的 "
            "PUBLIC_BASE_URL"
        )
    raw_token = settings.arena_service_token or ""
    if raw_token:
        token = raw_token.strip()
        if not token or any(ch.isspace() for ch in raw_token):
            # 含首尾/中间空白都拒绝：运行期比较的是原样字节，空白只会让双方永远对不上
            # 或白白降低强度。
            problems.append(
                "ARENA_SERVICE_TOKEN 只含空白或含空白字符：token 按原样字节比较，空白会让"
                "服务间认证永远失败或白降强度；留空关闭该通道，或配置 ≥32 字节连续随机串"
            )
        elif len(token.encode("utf-8")) < MIN_SERVICE_TOKEN_LENGTH:
            problems.append(
                f"ARENA_SERVICE_TOKEN 过短（< {MIN_SERVICE_TOKEN_LENGTH} 字节）：服务间 token "
                "可被暴力猜中；用 openssl rand -hex 32 生成，不用就留空（服务通道关闭）"
            )
        elif len(set(token)) < MIN_SERVICE_TOKEN_DISTINCT_CHARS:
            problems.append(
                f"ARENA_SERVICE_TOKEN 熵过低（不同字符 < {MIN_SERVICE_TOKEN_DISTINCT_CHARS}）："
                "重复字符凑长度不构成随机强度；用 openssl rand -hex 32 生成"
            )
    return problems


def dev_config_warnings(settings: Settings) -> list[str]:
    """本地放宽环境放行但要留痕的弱配置（启动日志打印，不阻塞本地开发）。"""
    if not insecure_dev_defaults_allowed(settings):
        return []
    warnings: list[str] = []
    if settings.allow_insecure_dev_defaults and not is_dev_env(settings.app_env):
        warnings.append(
            "ALLOW_INSECURE_DEV_DEFAULTS=true：非 dev 启动闸门已被显式放宽"
            "（仅限 test/local 本机或 CI；共享/生产禁止）"
        )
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
    if any(origin.strip().lower() == "null" for origin in settings.cors_origin_list):
        warnings.append(
            "CORS_ORIGINS 含 null：沙箱/本地文件等不可信来源可携带凭据跨域；"
            "仅限临时调试（非 dev 环境拒绝）"
        )
    if settings.admin_cookie_secure is False:
        warnings.append("ADMIN_COOKIE_SECURE=false：仅限本地 http 开发；HTTPS 部署必须为 Secure")
    if settings.user_refresh_cookie_secure is False:
        warnings.append(
            "USER_REFRESH_COOKIE_SECURE=false：仅限本地 http 开发；HTTPS 部署必须为 Secure"
            "（非 dev 环境拒绝启动）"
        )
    return warnings


def non_dev_config_warnings(settings: Settings) -> list[str]:
    """非 dev 环境放行但要留痕的配置（启动日志打印）。"""
    if insecure_dev_defaults_allowed(settings):
        return []
    base = (settings.public_base_url or "").strip()
    valid_hosts, _ = split_allowed_hosts(settings.public_allowed_hosts or "")
    # P2（第三轮复评）：启动期不按「CIDR 是否等于默认回环」做拒绝判断——同机 nginx
    # 走 127.0.0.1 是合法部署，语义等价写法也能绕过那种启发式。这里把生效配置
    # 打出来，真正决定 scheme 的是运行期 `public_base`（非 dev 解析为 http 即 400）。
    warnings = [
        (
            "对外地址/代理信任生效配置："
            f"TRUST_PROXY_HEADERS={settings.trust_proxy_headers} "
            f"TRUSTED_PROXY_CIDRS={settings.trusted_proxy_cidrs or '<空>'} "
            f"PUBLIC_BASE_URL={base or '<未配置，仅按白名单推导>'}；"
            "同机 nginx 用默认回环是正常配置；只有公网直连且不设 PUBLIC_BASE_URL 时"
            "才会在运行期 400 public_base_insecure"
        )
    ]
    if not base and valid_hosts:
        warnings.append(
            "只配置了 PUBLIC_ALLOWED_HOSTS、没有 PUBLIC_BASE_URL：对外地址的 scheme 由请求/代理头"
            "决定；可信代理回源走 HTTP 或忘透传 X-Forwarded-Proto 时该请求会 400 "
            "public_base_insecure，建议同时配置 https:// 的 PUBLIC_BASE_URL"
        )
    return warnings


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
