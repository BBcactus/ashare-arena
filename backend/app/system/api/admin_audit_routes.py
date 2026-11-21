"""管理后台：审计日志读取面（`docs/admin-console.md` §3.7 / §四）。

审计的另一半是**读**：`shared/audit/store.py` 一直被下单、风控、后台写操作调用，
但没有查询端点，出事时只能连库。这里只做只读检索——append-only 的表，后台
**没有** update/delete 入口（`store.py` 顶部 docstring）。

权限沿用 `audit:log:read`（`docs/admin-console.md` §四 已声明、迁移
`20261120_b7c1d2e3f4a5_admin_auth` 已授予 `analyst` / `operator`）。审计是
「看发生过什么」，与只读分析同权；新增独立 `audit:*` 权限点等于新增迁移，
而现有点位语义已经够用。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.store import list_audit_page
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DomainError
from app.shared.kernel.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.shared.kernel.time import to_utc

router = APIRouter(prefix="/api/v1/admin/audit", tags=["admin-audit"])

AUDIT_READ_PERMISSION = "audit:log:read"

_AuditReadDep = Annotated[AdminPrincipal, Depends(require_admin(AUDIT_READ_PERMISSION))]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]

# 过滤值是**枚举**而不是自由文本：拼错一个字母就悄悄查出空列表，是审计查询最坏的失败模式。
ACTOR_TYPES = frozenset({"owner", "agent", "system", "admin"})
RESULTS = frozenset({"success", "rejected", "failed"})


def _bad_filter(message: str) -> DomainError:
    """非法过滤值 → 400（`DomainError` 默认 400；`InvalidArgument` 是 422，别混用）。"""
    return DomainError(message, code="audit.invalid_filter")


def _one_of(value: str | None, allowed: frozenset[str], field: str) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip()
    if value not in allowed:
        raise _bad_filter(f"{field} 取值不合法：{value!r}，可选 {sorted(allowed)}")
    return value


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _parse_time(value: str | None, field: str) -> datetime | None:
    """ISO 时间（可带 `Z` 或 `+08:00`）；不带时区按上海墙上时间（`to_utc` 口径）。"""
    raw = _text(value)
    if raw is None:
        return None
    try:
        return to_utc(datetime.fromisoformat(raw))
    except ValueError as exc:
        raise _bad_filter(f"{field} 需要 ISO 时间（如 2026-11-01T09:30:00+08:00）") from exc


@router.get("")
async def admin_list_audit(
    _admin: _AuditReadDep,
    session: _SessionDep,
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    trace_id: str | None = None,
    result: str | None = None,
    since: str | None = None,
    until: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
):
    """审计检索：`{total, items, page, page_size, total_pages}`，按 id 倒序（新的在前）。

    `total` 与数据页同一 where；`page` 越界收敛到最后一页。`detail` 是 jsonb 原样返回。
    """
    paged = await list_audit_page(
        session,
        page=page,
        page_size=page_size,
        action=_text(action),
        actor_type=_one_of(actor_type, ACTOR_TYPES, "actor_type"),
        actor_id=_text(actor_id),
        subject_type=_text(subject_type),
        subject_id=_text(subject_id),
        trace_id=_text(trace_id),
        result=_one_of(result, RESULTS, "result"),
        since=_parse_time(since, "since"),
        until=_parse_time(until, "until"),
    )
    return api_ok(paged)
