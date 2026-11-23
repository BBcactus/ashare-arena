"""领域异常：api 层统一捕获并转成 HTTP / MCP 错误码（见 backend/CLAUDE.md §5）。

约定：`code` 是稳定的机器可读错误码（前端/agent 按它判断），`message` 给人看。
"""
from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """所有领域异常的基类。"""

    code: str = "domain_error"
    http_status: int = 400

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.detail = detail or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.detail:
            payload["detail"] = self.detail
        return payload


class InvalidArgument(DomainError):
    code = "invalid_argument"
    http_status = 422


class NotFound(DomainError):
    code = "not_found"
    http_status = 404


class Conflict(DomainError):
    code = "conflict"
    http_status = 409


class Unauthorized(DomainError):
    code = "unauthorized"
    http_status = 401


class Forbidden(DomainError):
    code = "forbidden"
    http_status = 403


class RateLimited(DomainError):
    code = "rate_limited"
    http_status = 429


class Frozen(DomainError):
    """熔断 / kill_switch 生效中。"""

    code = "frozen"
    http_status = 503


class DataUnavailable(DomainError):
    """外部数据源不可用/无此数据：上层必须转成 `gap`，不得当 0 放行。"""

    code = "data_unavailable"
    http_status = 503


class LocalDataMissing(DataUnavailable):
    """本地库没有这天的数据（已定格、应由采集任务补齐），不是上游故障。

    是 `DataUnavailable` 的子类：上层照旧转 `gap`；但**不要**拿它去触发「换备用源」的降级路径——
    换源也补不出已经定格的历史，只会把「库里缺一天」伪装成「上游可用」。
    """

    code = "local_data_missing"
