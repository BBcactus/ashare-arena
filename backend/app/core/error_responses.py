"""统一 REST 错误响应的构造（`app.main` 异常处理器与路由鉴权预检层共用）。

预检层在 FastAPI 的 `ExceptionMiddleware` 之外（更早拒绝匿名请求，body 一个字都不读），
所以它不能依赖路由链路上的异常处理器，只能复用同一份 envelope 构造逻辑，保证
401/403/422/500 的响应体形状与经路由依赖拒绝时**逐字节同形**。
"""
from __future__ import annotations

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError


def domain_error_response(
    exc: DomainError, *, extra_headers: dict[str, str] | None = None
) -> JSONResponse:
    headers = {**exc.response_headers(), **(extra_headers or {})}
    return JSONResponse(
        status_code=exc.http_status,
        content=jsonable_encoder(api_error(exc)),
        headers=headers or None,
    )


def unhandled_error_response(
    exc: Exception, *, extra_headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=api_error(f"服务内部错误：{type(exc).__name__}"),
        headers=extra_headers or None,
    )
