"""全量路由鉴权守卫（安全整改 A / VULN-01）。

规则：除「显式且最小」的公开白名单外，**每一条 REST 路由的每一个方法**都必须挂
认证/授权依赖。守卫要能真的抓住三类漏网（安全整改 A 评审的 M7/M8/M9）：

- M7：新增一个没挂鉴权中间件的 ``Mount`` 子应用 → ``MOUNT_AUTH`` 未声明即红；
- M8：同一路径 GET 在白名单、POST 不在 → 逐方法判定，POST 没鉴权即红；
- M9：把白名单写成通配/正则（``/api/v1/.*``）→ 白名单形状校验直接红。

实现说明：
- 这版 FastAPI 的 ``include_router`` 会把子路由包一层 ``_IncludedRouter``（顶层
  ``app.routes`` 不是 ``APIRoute``），所以先递归展平再检查依赖树；
- ``Mount`` 不再被跳过：终态 mount 必须登记在 ``MOUNT_AUTH`` 且**鉴权外壳类型**
  与登记值一致（防止有人把中间件换成裸 ASGI 应用）；带子路由的 mount 递归继续查。

新增公开路由的姿势：在 ``PUBLIC_ROUTES`` 里加一条 ``(方法, 精确路径)`` 并写清理由，
**不要**写前缀、正则或通配；``{path_param}`` 用 FastAPI 的原始写法即可。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Mount

from app.main import app

#: 一等鉴定/授权依赖（名字取自 `Depends(...)` 的依赖函数 qualname）。
#: 说明：`current_actor` / `current_viewer` 内部再调 `require_agent`，
#: `require_read_agent` / `require_agent_scope` / `require_wakes_reader` 也走身份链。
AUTH_DEPENDENCIES: frozenset[str] = frozenset(
    {
        "require_agent",
        "require_read_agent",
        "require_user",
        "require_owner",
        "require_owner_identity",
        "require_owner_or_service",
        "require_event_publisher",
        "require_wakes_reader",
        "require_agent_scope",
        "current_actor",
        "current_viewer",
    }
)

#: 公开行情只读（全市场横截面，无用户/agent 私有数据）。逐条精确路径。
MARKET_PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/market/auction",
        "/api/v1/market/auction-board",
        "/api/v1/market/auction/process",
        "/api/v1/market/board-history",
        "/api/v1/market/broken-board-pool",
        "/api/v1/market/calendar",
        "/api/v1/market/depth/{code}",
        "/api/v1/market/dragon-tiger",
        "/api/v1/market/dragon-tiger/detail",
        "/api/v1/market/emotion",
        "/api/v1/market/index-snapshot",
        "/api/v1/market/index/{index}/kline",
        "/api/v1/market/index/{index}/minute",
        "/api/v1/market/indexes",
        "/api/v1/market/kline/{code}",
        "/api/v1/market/lhb/dates",
        "/api/v1/market/lhb/detail",
        "/api/v1/market/lhb/profiles",
        "/api/v1/market/lhb/seats",
        "/api/v1/market/limit-down-pool",
        "/api/v1/market/limit-up-ladder",
        "/api/v1/market/limit-up-pool",
        "/api/v1/market/limit-up/dates",
        "/api/v1/market/market-temperature",
        "/api/v1/market/market-temperature/sector/{sector_code}",
        "/api/v1/market/market-temperature/stock/{code}",
        "/api/v1/market/minute/{code}",
        "/api/v1/market/news",
        "/api/v1/market/news/stats",
        "/api/v1/market/overseas",
        "/api/v1/market/quote/{code}",
        "/api/v1/market/quotes",
        "/api/v1/market/ranking",
        "/api/v1/market/relative-strength-ranking",
        "/api/v1/market/relative-strength/{code}",
        "/api/v1/market/resolve",
        "/api/v1/market/seal-snapshot",
        "/api/v1/market/seal-snapshot/{code}",
        "/api/v1/market/search",
        "/api/v1/market/sector-board",
        "/api/v1/market/sector-flow",
        "/api/v1/market/sector-pool",
        "/api/v1/market/sector-speed/{code}",
        "/api/v1/market/sector-water",
        "/api/v1/market/sector/{sector_code}/flow-history",
        "/api/v1/market/sector/{sector_code}/members",
        "/api/v1/market/sector/{sector_code}/profile",
        "/api/v1/market/session",
        "/api/v1/market/speed/{code}",
        "/api/v1/market/sprint-pool",
        "/api/v1/market/stock/{code}/profile",
        "/api/v1/market/zt-reasons",
    }
)

#: 公开路由：`(方法, 精确路径) -> 理由`。**只允许精确路径，禁止前缀/正则/通配。**
PUBLIC_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/"): "根路径存活探针",
    ("GET", "/health"): "健康检查探针",
    ("POST", "/api/v1/auth/login"): "用户登录入口",
    ("POST", "/api/v1/auth/refresh"): "refresh 轮换（item 224，凭证是 HttpOnly refresh Cookie，handler 内校验、无 Bearer 依赖可挂；缺 Cookie 401）",
    ("POST", "/api/v1/auth/logout"): "用户登出（item 224，JWT/Cookie 双支路 handler 内校验，两条都缺 401）",
    ("POST", "/api/v1/auth/register"): "用户自助注册入口（关闭注册时路由内部改走 owner 通道）",
    ("POST", "/api/v1/admin/auth/login"): "管理后台登录入口",
    ("POST", "/api/v1/admin/auth/logout"): "管理后台登出（幂等；仅撤销当前 Cookie 会话并清 Cookie）",
    ("POST", "/api/v1/pairing/exchange"): "一次性配对码换 apikey（码本身即凭证，24h 过期、一次性）",
    ("POST", "/api/v1/channels/feishu/events"): "飞书事件回调（验签校验来源，不读用户私有数据）",
    ("GET", "/api/v1/analysis/candidates"): "公开龙头候选池只读（行情打分结果）",
    ("GET", "/api/v1/analysis/candidates/{code}"): "公开龙头候选详情只读",
    ("GET", "/api/v1/analysis/patterns"): "公开形态筛选只读（全市场行情横截面）",
    ("GET", "/api/v1/analysis/screen/fields"): "公开选股字段目录（静态元数据）",
    ("GET", "/api/v1/analysis/screen/live"): "公开盘中选股命中只读",
    ("POST", "/api/v1/analysis/screen/query"): "公开选股查询（只读行情横截面，无 LLM/无私有数据）",
    ("POST", "/api/v1/analysis/screen/explain"): "公开选股解释（只读行情横截面，无 LLM/无私有数据）",
    ("POST", "/api/v1/analysis/screen/backtest"): "公开选股回测（只读历史行情与涨跌停池，不写表不交易，无私有数据）",
    ("POST", "/api/v1/analysis/intraday-replay"): "公开盘中回放（只读历史行情/tick/五档，不写表不交易，无私有数据）",
    ("GET", "/api/v1/contests"): "公开比赛列表只读",
    ("GET", "/api/v1/contests/{contest_id}"): "公开比赛详情只读",
    ("GET", "/api/v1/contests/{contest_id}/announcements"): "公开比赛公告下发状态只读",
    ("GET", "/api/v1/contests/{contest_id}/leaderboard"): "公开比赛排行榜只读",
    ("GET", "/api/v1/agent-records"): "公开跨场战绩榜只读",
    ("GET", "/api/v1/agent-records/{agent_id}"): "公开单 agent 战绩只读",
    ("GET", "/api/v1/install.md"): "公开接入文档",
    ("GET", "/api/v1/install/{engine_slug}.md"): "公开按客户端拆分的接入文档",
    ("GET", "/api/v1/skill.md"): "公开技能正文（安装物）",
    ("GET", "/api/v1/skill.zip"): "公开技能包下载（安装物）",
    ("GET", "/api/v1/skill/manifest"): "公开技能包清单（仅版本与哈希）",
    ("GET", "/api/v1/listener/version"): "公开 listener 版本（安装物）",
    ("GET", "/api/v1/listener/package"): "公开 listener 安装包下载",
    ("GET", "/api/v1/listener/package/manifest"): "公开 listener 安装包清单（仅版本/大小/哈希）",
    ("GET", "/api/v1/listener/install.ps1"): "公开 listener 安装脚本",
    ("GET", "/api/v1/listener/install.sh"): "公开 listener 安装脚本",
}
PUBLIC_ROUTES.update(
    {
        ("GET", path): "公开行情数据只读（全市场横截面，无用户/agent 私有数据）"
        for path in MARKET_PUBLIC_PATHS
    }
)

#: 终态 Mount（ASGI 子应用）-> 其鉴权外壳的类型名。
#: 新增 Mount 必须登记，否则守卫红：未声明的挂载等于绕过整套路由鉴权。
MOUNT_AUTH: dict[str, str] = {
    "/mcp": "McpAuthMiddleware",
    "/mcp/account": "AccountMcpAuthMiddleware",
}

#: 白名单路径里不允许出现的正则/通配元字符（`{}` 留给 FastAPI 路径参数）。
_FORBIDDEN_PATH_CHARS = frozenset("*+?[]()^$|\\")

#: 允许出现在白名单里的 HTTP 方法（HEAD/OPTIONS 不单独判定）。
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})


def _is_admin_dep(qualname: str) -> bool:
    """管理后台依赖是 `require_admin()` 包出来的闭包 `require_admin.<locals>.dependency`。"""
    return qualname.startswith("require_admin.<locals>.")


def _join(prefix: str, path: str) -> str:
    if not prefix:
        return path
    if not path or path == "/":
        return prefix
    return prefix.rstrip("/") + "/" + path.lstrip("/")


@dataclass
class RouteAudit:
    """展平后的路由视图：APIRoute 列表 + 终态 Mount 的 `路径 -> app 类型名`。"""

    routes: list[APIRoute] = field(default_factory=list)
    mounts: dict[str, str] = field(default_factory=dict)


def _walk(routes: Any, audit: RouteAudit, prefix: str = "") -> None:
    for route in routes:
        if isinstance(route, Mount):
            path = _join(prefix, route.path)
            audit.mounts[path] = type(route.app).__name__
            sub = getattr(route, "routes", None) or []
            if sub:
                _walk(sub, audit, prefix=path)
            continue

        if isinstance(route, APIRoute):
            route_path = _join(prefix, route.path)
            audit.routes.append(_route_with_path(route, route_path))
            continue

        inner = getattr(route, "original_router", None)
        sub = getattr(inner, "routes", None) or getattr(route, "routes", None)
        if sub:
            _walk(sub, audit, prefix=prefix)


def _route_with_path(route: APIRoute, path: str) -> APIRoute:
    """Mount 递归时子路由的 `.path` 是相对路径；借用副本补上挂载前缀（不改原对象）。"""
    if path == route.path:
        return route
    clone = copy.copy(route)
    clone.path = path
    clone.path_format = path
    return clone


def audit_route_tree(routes: Any) -> RouteAudit:
    audit = RouteAudit()
    _walk(routes, audit)
    return audit


def _dependency_qualnames(route: APIRoute) -> set[str]:
    names: set[str] = set()
    seen: set[int] = set()

    def rec(dep: Any) -> None:
        if id(dep) in seen:
            return
        seen.add(id(dep))
        call = getattr(dep, "call", None)
        if call is not None:
            names.add(getattr(call, "__qualname__", getattr(call, "__name__", "")))
        for sub in getattr(dep, "dependencies", None) or []:
            rec(sub)

    for dep in route.dependant.dependencies or []:
        rec(dep)
    return names


def _has_auth(route: APIRoute) -> bool:
    names = _dependency_qualnames(route)
    if names & AUTH_DEPENDENCIES:
        return True
    return any(_is_admin_dep(name) for name in names)


def _methods(route: APIRoute) -> list[str]:
    return sorted(
        m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"}
    )


def whitelist_shape_problems(
    public_routes: dict[tuple[str, str], str] | None = None,
) -> list[str]:
    """白名单形状：只收精确 `(方法, 路径)`，拒绝通配/正则/空前缀式条目。"""
    table = PUBLIC_ROUTES if public_routes is None else public_routes
    problems: list[str] = []
    for key, reason in table.items():
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or not all(isinstance(part, str) for part in key)
        ):
            problems.append(f"白名单键必须是 (方法, 路径) 二元组：{key!r}")
            continue
        method, path = key
        if method not in _HTTP_METHODS:
            problems.append(f"白名单方法非法：{method!r} {path!r}")
        bad = sorted(set(path) & _FORBIDDEN_PATH_CHARS)
        if bad:
            problems.append(f"白名单路径含通配/正则元字符 {''.join(bad)!r}：{method} {path}")
        if not path.startswith("/"):
            problems.append(f"白名单路径必须以 / 开头：{method} {path!r}")
        if not reason.strip():
            problems.append(f"白名单理由为空：{method} {path}")
    return problems


def route_tree_problems(
    routes: Any,
    *,
    public_routes: dict[tuple[str, str], str] | None = None,
    mount_auth: dict[str, str] | None = None,
) -> list[str]:
    """守卫主体：返回所有问题；空列表 = 通过。供正式断言与变异自测共用。"""
    public = PUBLIC_ROUTES if public_routes is None else public_routes
    mounts = MOUNT_AUTH if mount_auth is None else mount_auth
    audit = audit_route_tree(routes)
    problems: list[str] = []

    for path, app_type in sorted(audit.mounts.items()):
        expected = mounts.get(path)
        if expected is None:
            problems.append(
                f"Mount {path} 未登记鉴权外壳（实际 {app_type}）：新增挂载必须在 MOUNT_AUTH 声明"
            )
        elif expected != app_type:
            problems.append(
                f"Mount {path} 鉴权外壳变了：期望 {expected}，实际 {app_type}"
            )
    for path in sorted(set(mounts) - set(audit.mounts)):
        problems.append(f"MOUNT_AUTH 登记了不存在的 Mount：{path}")

    for route in audit.routes:
        for method in _methods(route):
            if (method, route.path) in public:
                continue
            if not _has_auth(route):
                problems.append(f"{method} {route.path} 未挂鉴权且不在公开白名单")
    return problems


def test_every_non_public_route_has_auth_dependency() -> None:
    """除公开白名单外，所有路由的每个方法都必须挂认证/授权依赖。"""
    problems = route_tree_problems(app.routes)
    assert not problems, "路由鉴权守卫失败：\n" + "\n".join(sorted(problems))


def test_public_whitelist_is_exact_and_reasonable() -> None:
    """白名单只允许精确 path+method，禁止通配/正则；每条都要有理由。"""
    problems = whitelist_shape_problems()
    assert not problems, "公开白名单形状不合规：\n" + "\n".join(problems)

    audit = audit_route_tree(app.routes)
    real = {(method, route.path) for route in audit.routes for method in _methods(route)}
    unused = [f"{m} {p}" for (m, p) in PUBLIC_ROUTES if (m, p) not in real]
    assert not unused, "白名单里有不存在的路由（拼错/已删除/写成了前缀）：\n" + "\n".join(
        sorted(unused)
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/system/schedule"),
        ("POST", "/api/v1/system/schedule/run"),
        ("POST", "/api/v1/system/pulse"),
        ("POST", "/api/v1/system/expire-plans"),
        ("POST", "/api/v1/trading/roll-t1"),
        ("GET", "/api/v1/risk/kill-switch"),
        ("GET", "/api/v1/risk/protection"),
        ("POST", "/api/v1/agents/{agent_id}/pairing-code"),
    ],
)
def test_previously_open_routes_are_guarded(method: str, path: str) -> None:
    """扫描报告点名的无鉴权路由都已在依赖树里挂上鉴权。"""
    audit = audit_route_tree(app.routes)
    matches = [
        r for r in audit.routes if r.path == path and method in (r.methods or set())
    ]
    assert matches, f"路由不存在：{method} {path}"
    assert all(_has_auth(r) for r in matches), f"仍无鉴权：{method} {path}"


class _BareAsgi:
    """没有鉴权中间件的裸 ASGI 应用，用来模拟「新增挂载忘了套鉴权」。"""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:  # pragma: no cover
        raise AssertionError("守卫测试不应真正请求")


def test_guard_detects_unauthenticated_mount_with_routes() -> None:
    """M7 回归：带子路由的新 Mount 没套鉴权 → 递归后必须报红。"""
    evil = FastAPI()

    @evil.get("/inside")
    async def inside() -> dict[str, bool]:
        return {"ok": True}

    top = FastAPI()
    top.mount("/evil", evil)

    problems = route_tree_problems(top.routes)
    assert any("Mount /evil 未登记鉴权外壳" in p for p in problems), problems
    assert any("GET /evil/inside" in p for p in problems), problems


def test_guard_detects_terminal_mount_without_auth() -> None:
    """M7 回归：无路由的终态 Mount 不在 allowlist → 报红。"""
    top = FastAPI()
    top.mount("/bare", _BareAsgi())

    problems = route_tree_problems(top.routes)
    assert any("Mount /bare 未登记鉴权外壳" in p for p in problems), problems


def test_guard_detects_mount_auth_shell_swap() -> None:
    """mount 登记的类型名被换掉（中间件被摘）→ 报红，而不是只看路径存在。"""
    top = FastAPI()
    top.mount("/mcp", _BareAsgi())

    problems = route_tree_problems(top.routes)
    assert any(
        "Mount /mcp 鉴权外壳变了" in p and "_BareAsgi" in p for p in problems
    ), problems


def test_guard_detects_mixed_method_path_where_only_get_is_public() -> None:
    """M8 回归：GET 在白名单、POST 不在 → 逐方法判定必须抓住 POST。"""
    router = APIRouter()

    @router.api_route("/mixed", methods=["GET", "POST"])
    async def mixed() -> dict[str, bool]:
        return {"ok": True}

    top = FastAPI()
    top.include_router(router)

    problems = route_tree_problems(
        top.routes, public_routes={("GET", "/mixed"): "测试：只放 GET"}
    )
    assert any(p.startswith("POST /mixed ") for p in problems), problems
    assert not any(p.startswith("GET /mixed ") for p in problems), problems


def test_guard_rejects_wildcard_whitelist() -> None:
    """M9 回归：白名单写成正则/通配必须直接红。"""
    problems = whitelist_shape_problems({("GET", "/api/v1/.*"): "试图一把梭"})
    assert any("通配/正则元字符" in p for p in problems), problems