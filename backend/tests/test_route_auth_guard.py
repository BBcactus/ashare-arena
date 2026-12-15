"""全量路由鉴权守卫（安全整改 A / VULN-01）。

规则：除「显式且最小」的公开白名单外，**每一条 REST 路由**都必须挂认证/授权依赖。
新增非白名单路由却漏挂鉴权 → 这里的断言变红。白名单每条都写明为什么可以公开；
若往白名单里加东西，必须在评审里说清理由。

实现说明：这版 FastAPI 的 `include_router` 会把子路由包一层 `_IncludedRouter`
（顶层 `app.routes` 不是 `APIRoute`），所以先递归展平再检查依赖树。
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.routing import APIRoute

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


def _is_admin_dep(qualname: str) -> bool:
    """管理后台依赖是 `require_admin()` 包出来的闭包 `require_admin.<locals>.dependency`。"""
    return qualname.startswith("require_admin.<locals>.")


#: 公开路由白名单：(方法, 路径正则, 理由)。方法为空集 = 任意方法。
PUBLIC_ROUTES: list[tuple[frozenset[str], str, str]] = [
    (frozenset({"GET"}), r"/", "根路径存活探针"),
    (frozenset({"GET"}), r"/health", "健康检查探针"),
    (frozenset({"POST"}), r"/api/v1/auth/login", "用户登录入口"),
    (
        frozenset({"POST"}),
        r"/api/v1/auth/register",
        "用户自助注册入口（关闭注册时路由内部改走 owner 通道）",
    ),
    (frozenset({"POST"}), r"/api/v1/admin/auth/login", "管理后台登录入口"),
    (
        frozenset({"POST"}),
        r"/api/v1/admin/auth/logout",
        "管理后台登出（幂等；仅撤销当前 Cookie 会话并清 Cookie，不泄露数据）",
    ),
    (
        frozenset({"POST"}),
        r"/api/v1/pairing/exchange",
        "一次性配对码换 apikey（码本身即凭证，24h 过期、一次性）",
    ),
    (
        frozenset({"POST"}),
        r"/api/v1/channels/feishu/events",
        "飞书事件回调（靠飞书验签校验来源，不读用户私有数据）",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/market/.*",
        "公开行情数据只读（无用户/agent 私有数据）",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/analysis/candidates",
        "公开龙头候选池只读（行情打分结果）",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/analysis/candidates/\{code\}",
        "公开龙头候选详情只读",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/analysis/patterns",
        "公开形态筛选只读（全市场行情横截面）",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/analysis/screen/fields",
        "公开选股字段目录（静态元数据）",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/analysis/screen/live",
        "公开盘中选股命中只读",
    ),
    (
        frozenset({"POST"}),
        r"/api/v1/analysis/screen/query",
        "公开选股查询（只读行情横截面，无 LLM/无私有数据）",
    ),
    (
        frozenset({"POST"}),
        r"/api/v1/analysis/screen/explain",
        "公开选股解释（只读行情横截面，无 LLM/无私有数据）",
    ),
    (frozenset({"GET"}), r"/api/v1/contests", "公开比赛列表只读"),
    (frozenset({"GET"}), r"/api/v1/contests/\{contest_id\}", "公开比赛详情只读"),
    (
        frozenset({"GET"}),
        r"/api/v1/contests/\{contest_id\}/announcements",
        "公开比赛公告下发状态只读",
    ),
    (
        frozenset({"GET"}),
        r"/api/v1/contests/\{contest_id\}/leaderboard",
        "公开比赛排行榜只读",
    ),
    (frozenset({"GET"}), r"/api/v1/agent-records", "公开跨场战绩榜只读"),
    (
        frozenset({"GET"}),
        r"/api/v1/agent-records/\{agent_id\}",
        "公开单 agent 战绩只读",
    ),
    (frozenset({"GET"}), r"/api/v1/install\.md", "公开接入文档"),
    (
        frozenset({"GET"}),
        r"/api/v1/install/\{engine_slug\}\.md",
        "公开按客户端拆分的接入文档",
    ),
    (frozenset({"GET"}), r"/api/v1/skill\.md", "公开技能正文（安装物）"),
    (frozenset({"GET"}), r"/api/v1/skill\.zip", "公开技能包下载（安装物）"),
    (frozenset({"GET"}), r"/api/v1/skill/manifest", "公开技能包清单（仅版本与哈希）"),
    (frozenset({"GET"}), r"/api/v1/listener/version", "公开 listener 版本（安装物）"),
    (frozenset({"GET"}), r"/api/v1/listener/package", "公开 listener 安装包下载"),
    (frozenset({"GET"}), r"/api/v1/listener/install\.ps1", "公开 listener 安装脚本"),
    (frozenset({"GET"}), r"/api/v1/listener/install\.sh", "公开 listener 安装脚本"),
]


def _walk(routes: Any) -> list[APIRoute]:
    found: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
            continue
        inner = getattr(route, "original_router", None)
        sub = getattr(inner, "routes", None) or getattr(route, "routes", None)
        if sub:
            found.extend(_walk(sub))
    return found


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


def _is_public(method: str, path: str) -> bool:
    for methods, pattern, _reason in PUBLIC_ROUTES:
        if methods and method not in methods:
            continue
        if re.fullmatch(pattern, path):
            return True
    return False


def test_every_non_public_route_has_auth_dependency() -> None:
    """除公开白名单外，所有路由都必须挂认证/授权依赖。"""
    routes = _walk(app.routes)
    assert routes, "路由树展平失败（FastAPI 结构变化？）"

    missing: list[str] = []
    for route in routes:
        methods = sorted(m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"})
        if not methods:
            continue
        if any(_is_public(method, route.path) for method in methods):
            continue
        if not _has_auth(route):
            missing.append(f"{','.join(methods)} {route.path}")
    assert not missing, "以下路由未挂鉴权且不在公开白名单：\n" + "\n".join(sorted(missing))


def test_whitelist_matches_real_routes() -> None:
    """白名单里不留已删除/写错的路由条目。"""
    routes = _walk(app.routes)
    unused: list[str] = []
    for methods, pattern, _reason in PUBLIC_ROUTES:
        matched = False
        for route in routes:
            route_methods = set(route.methods or set()) - {"HEAD", "OPTIONS"}
            if methods and not (route_methods & methods):
                continue
            if re.fullmatch(pattern, route.path):
                matched = True
                break
        if not matched:
            unused.append(pattern)
    assert not unused, "白名单里有不存在的路由：" + ", ".join(unused)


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
    matches = [
        r
        for r in _walk(app.routes)
        if r.path == path and method in (r.methods or set())
    ]
    assert matches, f"路由不存在：{method} {path}"
    assert all(_has_auth(r) for r in matches), f"仍无鉴权：{method} {path}"
