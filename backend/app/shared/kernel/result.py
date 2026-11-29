"""统一返回结构 `{fact, gap, evidence, as_of}`（backend/CLAUDE.md §3）。

铁律：拿不到数据 → 填 `gap`，**绝不把缺失当 0、绝不放行**。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.shared.kernel.time import to_cn


def jsonable(value: Any) -> Any:
    """递归转换为可 JSON 序列化的结构：Decimal → str，datetime → ISO 字符串。"""
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, datetime):
        return to_cn(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k) if isinstance(k, UUID) else k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class ToolResult:
    """MCP 工具 / 读接口的统一四段返回。"""

    fact: Any = None
    gap: str | None = None
    evidence: str | None = None
    as_of: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.gap is None

    @classmethod
    def ok_result(
        cls,
        fact: Any,
        *,
        evidence: str | None = None,
        as_of: datetime | None = None,
        **extra: Any,
    ) -> ToolResult:
        return cls(fact=fact, evidence=evidence, as_of=as_of, extra=extra)

    @classmethod
    def missing(
        cls,
        gap: str,
        *,
        evidence: str | None = None,
        as_of: datetime | None = None,
        **extra: Any,
    ) -> ToolResult:
        return cls(fact=None, gap=gap, evidence=evidence, as_of=as_of, extra=extra)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "fact": jsonable(self.fact),
            "gap": self.gap,
            "evidence": self.evidence,
            "as_of": jsonable(self.as_of),
        }
        if self.extra:
            payload.update(jsonable(self.extra))
        return payload


def ok(fact: Any, *, evidence: str | None = None, as_of: datetime | None = None, **extra: Any) -> ToolResult:
    """简写：构造成功结果。"""
    return ToolResult.ok_result(fact, evidence=evidence, as_of=as_of, **extra)


def missing(gap: str, *, evidence: str | None = None, as_of: datetime | None = None, **extra: Any) -> ToolResult:
    """简写：构造空缺结果。"""
    return ToolResult.missing(gap, evidence=evidence, as_of=as_of, **extra)
