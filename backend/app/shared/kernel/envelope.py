"""REST 统一 envelope（docs/api-reference.md）：`{code, message, data}`。

注意：MCP 工具返回 `{fact, gap, evidence, as_of}`（见 `result.py`），
REST 把 tool 结果放进 `data` 里，两者不混用。
"""
from __future__ import annotations

from typing import Any

from app.shared.kernel.errors import DomainError
from app.shared.kernel.result import jsonable


def api_ok(data: Any = None, *, message: str = "ok", code: int = 0) -> dict[str, Any]:
    return {"code": code, "message": message, "data": jsonable(data)}


def api_error(error: DomainError | str, *, code: int | None = None) -> dict[str, Any]:
    if isinstance(error, DomainError):
        return {
            "code": code if code is not None else error.http_status,
            "message": error.message,
            "data": error.to_payload(),
        }
    return {"code": code or 500, "message": str(error), "data": None}
