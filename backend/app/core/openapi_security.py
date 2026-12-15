"""OpenAPI 文档开关与安全声明（安全整改 D：VULN-08）。

FastAPI 默认生成的接口规范既不声明 `components.securitySchemes`，也不在每个
operation 上写 `security`——扫描器看到的是「0 个操作要求鉴权」，与运行时按路由依赖
分域鉴权的事实相反。本模块做两件事：

1. `openapi_paths(settings)`：非 dev 环境（`APP_ENV` 不是 dev/test/local）默认
   不注册 `/docs`、`/redoc`、`/openapi.json`（404）；部署方显式
   `OPENAPI_ENABLED=true` 才公开（匿名可读，需要自行在网络层限流/鉴权）。
2. `apply_openapi_security(app, schema)`：遍历真实路由（含本版 FastAPI 的
   `_IncludedRouter` 延迟包装），按每个 operation 实际挂载的鉴权依赖写入
   `components.securitySchemes` 与 `operation.security`，并给受保护操作补 401/403
   错误响应说明。

安全声明与运行时依赖保持一一对应（`docs/security.md`「安全响应头与接口文档暴露」）：

- `require_user` → `UserJwt`；
- `require_agent` / `require_read_agent` / `require_agent_scope` → 三选一 OR：
  `UserJwt` / `AgentApiKey`（X-API-Key）/ `AgentBearer`（Authorization: Bearer <apikey>）；
- `require_owner_identity` → 只 `UserJwt`（虽然底层复用 require_agent，但 apikey 会 403）；
- `require_owner` → `OwnerKey`（X-ZT-Key）；
- `require_owner_or_service` → `OwnerKey` OR `ServiceToken`；
- `require_event_publisher` → `OwnerKey` OR `ServiceToken` OR agent apikey（不接受用户 JWT）；
- `require_wakes_reader` → `OwnerKey` OR `UserJwt` OR agent apikey；
- `require_admin(...)` → `AdminSession` Cookie；写方法（POST/PUT/PATCH/DELETE）AND
  `AdminRequestHeader`（X-Admin-Request: 1）；
- strategy 的 `current_actor` / `current_viewer` → 上面 agent/JWT 三选一 OR admin；
- 没有任何鉴权依赖的路由 → `security: []`（公开操作；公开清单由测试白名单锁定）。

`dev/test/local` 且 `API_AUTH_REQUIRED=false` 时 `require_agent` 有匿名 dev 兜底，
这是本地开发便利，不改变生产语义（非 dev 启动时由 `core/auth_config.py` 强制校验）。
"""
from __future__ import annotations

import copy
from typing import Any

from app.core.auth_config import insecure_dev_defaults_allowed
from app.core.config import Settings, settings

HTTP_METHODS: tuple[str, ...] = (
    "get",
    "put",
    "post",
    "delete",
    "options",
    "head",
    "patch",
    "trace",
)
UNSAFE_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: OpenAPI 3.1 securitySchemes：与运行时真正认的凭证类型与位置一致。
SECURITY_SCHEMES: dict[str, dict[str, Any]] = {
    "UserJwt": {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
        "description": (
            "用户登录 JWT（Authorization: Bearer <jwt>）。需要 agent 作用域时可另带 "
            "X-Arena-Agent: <agent_id>。"
        ),
    },
    "AgentApiKey": {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key",
        "description": "agent apikey（zt_...），放在 X-API-Key 请求头。",
    },
    "AgentBearer": {
        "type": "http",
        "scheme": "bearer",
        "description": (
            "agent apikey 放在 Authorization: Bearer <apikey>（与 X-API-Key 等价；"
            "两者都不是 JWT 时按 apikey 校验）。"
        ),
    },
    "OwnerKey": {
        "type": "apiKey",
        "in": "header",
        "name": "X-ZT-Key",
        "description": "owner 通道密钥（配置项 ZT_OWNER_KEY）。",
    },
    "ServiceToken": {
        "type": "apiKey",
        "in": "header",
        "name": "X-Arena-Service-Token",
        "description": "服务间 token（配置项 ARENA_SERVICE_TOKEN），仅内部服务持有。",
    },
    "AdminSession": {
        "type": "apiKey",
        "in": "cookie",
        "name": "admin_session",
        "description": (
            "管理后台会话 Cookie（默认 admin_session，配置项 ADMIN_COOKIE_NAME）；"
            "由 POST /api/v1/admin/auth/login 签发。"
        ),
    },
    "AdminRequestHeader": {
        "type": "apiKey",
        "in": "header",
        "name": "X-Admin-Request",
        "description": "管理后台写请求的第二道 CSRF 闸：POST/PUT/PATCH/DELETE 必须带 X-Admin-Request: 1。",
    },
}

#: 鉴权依赖 (module, 函数名) → 内部种类名。新增鉴权依赖必须同步这里与测试。
_AUTH_DEP_NAMES: dict[tuple[str, str], str] = {
    ("app.identity.api.deps", "require_agent"): "agent",
    ("app.identity.api.deps", "require_read_agent"): "read_agent",
    ("app.identity.api.deps", "require_user"): "user",
    ("app.identity.api.deps", "require_owner"): "owner",
    ("app.identity.api.deps", "require_owner_identity"): "owner_identity",
    ("app.identity.api.deps", "require_agent_scope"): "agent_scope",
    ("app.identity.api.deps", "require_wakes_reader"): "wakes_reader",
    ("app.identity.api.deps", "require_owner_or_service"): "owner_or_service",
    ("app.identity.api.deps", "require_event_publisher"): "event_publisher",
    ("app.identity.api.deps", "require_owner_when_registration_closed"): (
        "owner_when_closed"
    ),
    ("app.identity.api.admin_deps", "require_csrf"): "csrf",
    ("app.strategy.api.routes", "current_actor"): "strategy",
    ("app.strategy.api.routes", "current_viewer"): "strategy",
}

ERROR_ENVELOPE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "统一错误 envelope（docs/api-reference.md）：{code, message, data}。"
        "code 是 HTTP 状态码；data.code 是稳定机器错误码（如 auth.missing_token）。"
    ),
    "required": ["code", "message"],
    "properties": {
        "code": {"type": "integer", "description": "HTTP 状态码（如 401 / 403）"},
        "message": {"type": "string", "description": "给人看的错误说明"},
        "data": {
            "type": ["object", "null"],
            "properties": {
                "code": {"type": "string", "description": "稳定错误码"},
                "message": {"type": "string"},
                "detail": {"type": "object", "description": "可选结构化细节"},
            },
        },
    },
}


#: 公开操作里「有鉴权但不在传输层 scheme 里」的说明（追加到 operation.description）。
_OPERATION_AUTH_NOTES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/admin/auth/login"): "写请求需带 X-Admin-Request: 1（CSRF 闸）。",
    ("POST", "/api/v1/admin/auth/logout"): "写请求需带 X-Admin-Request: 1（CSRF 闸）。",
    ("POST", "/api/v1/channels/feishu/events"): (
        "鉴权：飞书回调由 handler 内验签（Verification Token / Encrypt Key 签名校验）"
        "完成，不携带 Bearer/apikey，故未声明传输层 security scheme。"
    ),
}


def operation_auth_note(key: tuple[str, str]) -> str | None:
    """operation.description 追加的鉴权说明；`/auth/register` 的文案跟随配置。

    说明必须与实际生成的 `security` 一致：注册开启时声明含匿名 `{}`，关闭时只有
    `OwnerKey`——写死一句「OwnerKey OR 匿名」在关门后就是错的（评审复评 P2）。
    """
    if key == ("POST", "/api/v1/auth/register"):
        if settings.user_registration_open:
            return (
                "鉴权条件：USER_REGISTRATION_OPEN=true（当前配置）时匿名可自助注册，"
                "owner key（X-ZT-Key）亦可；关闭注册后仅 owner key 可调用。"
            )
        return (
            "鉴权条件：USER_REGISTRATION_OPEN=false（当前配置）：仅 owner key"
            "（X-ZT-Key）可调用，匿名不可注册（security 只声明 OwnerKey，无匿名分支）。"
        )
    return _OPERATION_AUTH_NOTES.get(key)


def openapi_paths(config: Settings) -> dict[str, str | None]:
    """按配置决定 /docs、/redoc、/openapi.json 是否注册（None = 不注册 → 404）。"""
    enabled = config.openapi_enabled
    if enabled is None:
        enabled = insecure_dev_defaults_allowed(config)
    if not enabled:
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}


def _or(*scheme_names: str) -> list[dict[str, list[str]]]:
    """OR 语义：每个方案各占一个 requirement 对象。"""
    return [{name: []} for name in scheme_names]


def _admin_requirements(method: str) -> list[dict[str, list[str]]]:
    """admin 路由：GET 只要 Cookie；写方法 AND X-Admin-Request（require_csrf）。"""
    if method.upper() in UNSAFE_METHODS:
        return [{"AdminSession": [], "AdminRequestHeader": []}]
    return [{"AdminSession": []}]


def security_requirements(
    kinds: frozenset[str], method: str
) -> list[dict[str, list[str]]]:
    """把一条路由的鉴权依赖种类翻译成 OpenAPI security 需求列表。"""
    method = method.upper()
    if "admin" in kinds:
        return _admin_requirements(method)
    if "owner_when_closed" in kinds:
        # 条件鉴权（/auth/register）：运行时关闭自助注册后要求 owner key，声明必须
        # 跟着配置走——开启时 `{}`（匿名）可用且 owner key 亦可；关闭时只剩 OwnerKey。
        if settings.user_registration_open:
            return [{"OwnerKey": []}, {}]
        return [{"OwnerKey": []}]
    if kinds == {"csrf"}:
        return _or("AdminRequestHeader") if method in UNSAFE_METHODS else []
    if "owner_identity" in kinds or "user" in kinds:
        return _or("UserJwt")
    if "owner_or_service" in kinds:
        return _or("OwnerKey", "ServiceToken")
    if "event_publisher" in kinds:
        return _or("OwnerKey", "ServiceToken", "AgentApiKey", "AgentBearer")
    if "wakes_reader" in kinds:
        return _or("OwnerKey", "UserJwt", "AgentApiKey", "AgentBearer")
    if "strategy" in kinds:
        return _or("UserJwt", "AgentApiKey", "AgentBearer") + _admin_requirements(method)
    if "owner" in kinds:
        return _or("OwnerKey")
    if kinds & {"agent", "read_agent", "agent_scope"}:
        return _or("UserJwt", "AgentApiKey", "AgentBearer")
    if kinds:
        raise RuntimeError(f"未分类的鉴权依赖组合：{sorted(kinds)}")
    return []


def _dependency_calls(dep: Any) -> list[Any]:
    calls: list[Any] = []
    for sub in getattr(dep, "dependencies", None) or []:
        call = getattr(sub, "call", None)
        if call is not None:
            calls.append(call)
        calls.extend(_dependency_calls(sub))
    return calls


def _auth_kind(call: Any) -> str | None:
    module = getattr(call, "__module__", "")
    qualname = getattr(call, "__qualname__", "")
    name = getattr(call, "__name__", "")
    if module == "app.identity.api.admin_deps" and qualname.startswith(
        "require_admin."
    ):
        return "admin"
    return _AUTH_DEP_NAMES.get((module, name))


def collect_route_auth(app: Any) -> dict[tuple[str, str], frozenset[str]]:
    """按 (path, HTTP 方法) 汇总每个路由实际挂载的鉴权依赖种类。

    本版 FastAPI 的 `include_router` 返回 `_IncludedRouter` 包装（顶层路由没有
    `.path`/`.methods`），必须用它的 `effective_route_contexts()` 展开。
    """
    result: dict[tuple[str, str], frozenset[str]] = {}
    for route in getattr(app, "routes", []):
        contexts = getattr(route, "effective_route_contexts", None)
        if callable(contexts):
            entries = list(contexts())
        elif getattr(route, "dependant", None) is not None:
            entries = [route]
        else:
            continue
        for entry in entries:
            if not getattr(entry, "include_in_schema", True):
                continue
            dep = getattr(entry, "dependant", None)
            kinds = frozenset(
                kind
                for call in (_dependency_calls(dep) if dep is not None else [])
                if (kind := _auth_kind(call)) is not None
            )
            for method in getattr(entry, "methods", None) or []:
                key = (entry.path, method.upper())
                if key in result:
                    raise RuntimeError(
                        f"OpenAPI 安全声明：路由重复注册 {method.upper()} {entry.path}"
                    )
                result[key] = kinds
    return result


def _auth_error_response(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ErrorEnvelope"}
            }
        },
    }


def apply_openapi_security(app: Any, schema: dict[str, Any]) -> None:
    """就地补齐 OpenAPI schema 的 securitySchemes / operation.security / 401·403。

    所有 schema 里的 operation 都必须能在真实路由里找到（找不到直接抛错，避免
    文档与路由脱节时静默漏声明）。
    """
    route_auth = collect_route_auth(app)
    components = schema.setdefault("components", {})
    schemes = copy.deepcopy(SECURITY_SCHEMES)
    schemes["AdminSession"]["name"] = settings.admin_cookie_name
    components["securitySchemes"] = schemes
    schemas = components.setdefault("schemas", {})
    schemas.setdefault("ErrorEnvelope", copy.deepcopy(ERROR_ENVELOPE_SCHEMA))

    for path, path_item in (schema.get("paths") or {}).items():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            key = (path, method.upper())
            if key not in route_auth:
                raise RuntimeError(
                    f"OpenAPI 安全声明：未找到路由 {method.upper()} {path} 的运行时依赖"
                )
            requirements = security_requirements(route_auth[key], method)
            operation["security"] = requirements
            note = operation_auth_note((method.upper(), path))
            if note:
                description = operation.get("description") or ""
                if note not in description:
                    operation["description"] = f"{description}\n\n{note}".strip()
            if requirements:
                responses = operation.setdefault("responses", {})
                responses.setdefault(
                    "401",
                    _auth_error_response(
                        "未认证：缺少或无效凭证（错误 envelope：{code,message,data}）"
                    ),
                )
                responses.setdefault(
                    "403",
                    _auth_error_response(
                        "已认证但无权限，或凭证类型/权限不足（错误 envelope：{code,message,data}）"
                    ),
                )
