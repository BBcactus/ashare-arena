"""领域异常：api 层统一捕获并转成 HTTP / MCP 错误码（见 backend/CLAUDE.md §5）。

约定：`code` 是稳定的机器可读错误码（前端/agent 按它判断），`message` 给人看。
"""
from __future__ import annotations

import math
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

    def response_headers(self) -> dict[str, str]:
        """额外 HTTP 响应头（如 429 的 `Retry-After`）；默认无。"""
        return {}


class InvalidArgument(DomainError):
    code = "invalid_argument"
    http_status = 422


class BadRequest(DomainError):
    """请求语义不合法（400）：与参数格式错误（422）区分，例如人工豁免缺 reason。"""

    code = "bad_request"
    http_status = 400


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
    """请求过频 / 临时锁定。带 `retry_after` 时响应会附 `Retry-After` 头。"""

    code = "rate_limited"
    http_status = 429

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: dict[str, Any] | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, code=code, detail=detail)
        self.retry_after = retry_after

    def response_headers(self) -> dict[str, str]:
        if self.retry_after is None:
            return {}
        return {"Retry-After": str(max(1, math.ceil(self.retry_after)))}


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


class SourceNotApplicable(DataUnavailable):
    """该源本来就不覆盖这个标的/周期（如新浪只支持 6 个指数、腾讯只给 1d 日线）。

    继承 `DataUnavailable` 是为了让调用方仍把「没有数据」转成 `gap`；但路由器要先捕获它，
    跳过该源而**不计入失败、不触发冷却**——这不是源故障，换成别的源也没用。
    """

    code = "source_not_applicable"


class AllSourcesUnavailable(DataUnavailable):
    """该能力下的所有候选源都失败：用例层转成可读的 `gap`，管理后台亮红。"""

    code = "all_sources_unavailable"

    def __init__(
        self,
        capability: Any,
        *,
        attempts: list[dict[str, Any]] | None = None,
        last_ok_at: Any | None = None,
        message: str | None = None,
    ) -> None:
        self.capability = capability
        self.attempts = list(attempts or [])
        self.last_ok_at = last_ok_at
        if message is None:
            tried = (
                "；".join(
                    f"{a.get('source', '?')}（{a.get('error', '失败')}）"
                    for a in self.attempts
                )
                or "无候选源"
            )
            tail = f"；最后成功 {last_ok_at.isoformat()}" if last_ok_at is not None else ""
            message = f"{capability} 所有源均不可用：{tried}{tail}"
        super().__init__(
            message,
            detail={
                "capability": str(capability),
                "attempts": self.attempts,
                "last_ok_at": last_ok_at.isoformat() if last_ok_at is not None else None,
            },
        )
