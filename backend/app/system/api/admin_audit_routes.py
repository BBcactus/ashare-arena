"""管理后台：审计日志读取面（`docs/admin-console.md` §3.7 / §四）。

审计的另一半是**读**：`shared/audit/store.py` 一直被下单、风控、后台写操作调用，
但没有查询端点，出事时只能连库。这里只做只读：**检索 / trace 视图 / 导出**——
append-only 的表，后台**没有** update/delete 入口（`store.py` 顶部 docstring）。

权限：检索与 trace 视图沿用 `audit:log:read`（`docs/admin-console.md` §四 已声明、
迁移 `20261120_b7c1d2e3f4a5_admin_auth` 已授予 `analyst` / `operator`）；导出单独要
`audit:log:export`——导出是把审计数据搬出系统，值得比「看」更高一级的授权。

导出是**同步流式**，不做异步任务队列：异步导出要引入「任务表 + worker + 结果存储 +
下载链接」一整套子系统，而审计表在本项目规模下（落地时真库 850 行）流式足够；硬上限
`EXPORT_ROW_LIMIT` 行，超了先让用户缩小时间范围，而不是悄悄截断。
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.actions import (
    action_label,
    actor_type_label,
    result_label,
    subject_type_label,
)
from app.shared.audit.store import (
    count_audit,
    iter_audit_rows,
    list_audit_by_trace,
    list_audit_page,
)
from app.shared.events.domain.catalog import EVENT_LABELS
from app.shared.events.domain.models import EventRecord
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_session
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.errors import DomainError, NotFound
from app.shared.kernel.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    attach_pagination,
)
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import to_beijing_iso, to_cn, to_utc

router = APIRouter(
    prefix="/api/v1/admin/audit", tags=["admin-audit"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

AUDIT_READ_PERMISSION = "audit:log:read"
AUDIT_EXPORT_PERMISSION = "audit:log:export"

_AuditReadDep = Annotated[AdminPrincipal, Depends(require_admin(AUDIT_READ_PERMISSION))]
_AuditExportDep = Annotated[
    AdminPrincipal, Depends(require_admin(AUDIT_EXPORT_PERMISSION))
]
_SessionDep = Annotated[AsyncSession, Depends(get_session)]

# 过滤值是**枚举**而不是自由文本：拼错一个字母就悄悄查出空列表，是审计查询最坏的失败模式。
ACTOR_TYPES = frozenset({"owner", "agent", "system", "admin"})
RESULTS = frozenset({"success", "rejected", "failed"})

# trace 视图的行数上限：一条链路正常只有几条到几十条，超上限只会是「trace_id 被复用」，
# 明细按时间正序保留最早的一段，`summary.truncated` 告诉调用方还有更多。
TRACE_AUDIT_LIMIT = 500
TRACE_EVENT_LIMIT = 200

EXPORT_FORMATS = frozenset({"csv", "jsonl"})
EXPORT_ROW_LIMIT = 50_000
# CSV 是给 Excel 看的，表头和内容都中文；JSONL 保持机器码（同 `action` 列的口径）。
# 列序不能动：`tests/test_admin_audit_export.py` 按位置断言（时间在 [1]、动作在 [4]…）。
CSV_HEADER: tuple[str, ...] = (
    "编号",
    "时间",
    "操作者类型",
    "操作者",
    "动作",
    "对象类型",
    "对象",
    "链路",
    "结果",
    "来源 IP",
    "客户端",
    "详情",
)

# OWASP：`= + - @` 开头的单元格会被 Excel/Sheets 当公式执行。审计里有大量用户可控字段
# （actor_id、detail 里的值），导出后被人用 Excel 打开就会执行——前缀 `'` 让它变纯文本。
_FORMULA_PREFIXES = ("=", "+", "-", "@")


class TraceNotFound(NotFound):
    """trace 视图：**审计**为空才 404；事件为空是正常的（不是每条审计都有对应事件）。"""

    code = "audit.trace_not_found"


def _bad_filter(message: str, **detail: Any) -> DomainError:
    """非法过滤值 → 400（`DomainError` 默认 400；`InvalidArgument` 是 422，别混用）。"""
    return DomainError(message, code="audit.invalid_filter", detail=detail)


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


def _filters(
    *,
    action: str | None,
    actor_type: str | None,
    actor_id: str | None,
    subject_type: str | None,
    subject_id: str | None,
    trace_id: str | None,
    result: str | None,
    since: str | None,
    until: str | None,
) -> dict[str, Any]:
    """检索与导出共用一套过滤参数解析，口径只此一处（trace 视图按路径参数取）。"""
    return {
        "action": _text(action),
        "actor_type": _one_of(actor_type, ACTOR_TYPES, "actor_type"),
        "actor_id": _text(actor_id),
        "subject_type": _text(subject_type),
        "subject_id": _text(subject_id),
        "trace_id": _text(trace_id),
        "result": _one_of(result, RESULTS, "result"),
        "since": _parse_time(since, "since"),
        "until": _parse_time(until, "until"),
    }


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

    `total` 与数据页同一 where；`page` 越界收敛到最后一页。`detail` 是 jsonb 原样返回；
    每行带 `client_ip` / `user_agent`（历史行与内部任务为 `null`）。
    """
    paged = await list_audit_page(
        session,
        page=page,
        page_size=page_size,
        **_filters(
            action=action,
            actor_type=actor_type,
            actor_id=actor_id,
            subject_type=subject_type,
            subject_id=subject_id,
            trace_id=trace_id,
            result=result,
            since=since,
            until=until,
        ),
    )
    return api_ok(
        attach_pagination(
            {**paged, "items": [_with_action_label(row) for row in paged["items"]]},
            key="items",
            page=page,
            page_size=page_size,
            total=paged.get("total"),
        )
    )


@router.get("/trace/{trace_id}")
async def admin_audit_trace(
    _admin: _AuditReadDep,
    session: _SessionDep,
    trace_id: str,
):
    """一条业务链路上「一共发生了什么」：审计 + 事件，都按 id 升序（业务先后）。

    `audit` 按 id 升序而不是倒序——复盘要看先后，不是「最近一条最上面」。事件为空
    **不是错误**（不是每条审计都有对应事件），只有审计也为空才 404。
    """
    key = trace_id.strip()
    if not key:
        raise TraceNotFound("trace_id 不能为空", detail={"trace_id": trace_id})

    audit, audit_truncated = await list_audit_by_trace(
        session, key, limit=TRACE_AUDIT_LIMIT
    )
    if not audit:
        raise TraceNotFound(
            f"trace {key} 没有任何审计记录", detail={"trace_id": key}
        )

    # 多取一条判截断，省一次 count；事件表按 trace_id 过滤，顺序与审计一致
    events = await SqlEventStore(session).list_events_by_trace(
        key, limit=TRACE_EVENT_LIMIT + 1
    )
    event_truncated = len(events) > TRACE_EVENT_LIMIT
    events = events[:TRACE_EVENT_LIMIT]

    stamps = [datetime.fromisoformat(item["created_at"]) for item in audit if item["created_at"]]
    stamps += [event.created_at for event in events]
    first_at = min(stamps) if stamps else None
    last_at = max(stamps) if stamps else None
    duration_ms = (
        int((last_at - first_at).total_seconds() * 1000)
        if first_at is not None and last_at is not None
        else 0
    )

    return api_ok(
        {
            "trace_id": key,
            "audit": [_with_action_label(row) for row in audit],
            "events": [_event_dict(event) for event in events],
            "summary": {
                "audit_count": len(audit),
                "event_count": len(events),
                # 按首次出现顺序去重：读起来就是这条链路的动作编排
                "actions": list(dict.fromkeys(item["action"] for item in audit)),
                "first_at": to_beijing_iso(first_at) if first_at else None,
                "last_at": to_beijing_iso(last_at) if last_at else None,
                "duration_ms": duration_ms,
                "truncated": audit_truncated or event_truncated,
            },
        }
    )


@router.get("/export")
async def admin_export_audit(
    _admin: _AuditExportDep,
    session: _SessionDep,
    fmt: Annotated[str, Query(alias="format")] = "csv",
    action: str | None = None,
    actor_type: str | None = None,
    actor_id: str | None = None,
    subject_type: str | None = None,
    subject_id: str | None = None,
    trace_id: str | None = None,
    result: str | None = None,
    since: str | None = None,
    until: str | None = None,
):
    """按检索条件导出审计（`format=csv|jsonl`），流式下发，不落中间文件。

    超 `EXPORT_ROW_LIMIT` 行直接 400（`detail.matched` 给出实际命中数）：静默截断会
    让「导出的就是全部」这个默认认知失效，而审计的用途恰恰要求它完整。
    `created_at` 按北京时间 ISO 输出（与前端展示口径一致）。
    """
    if fmt not in EXPORT_FORMATS:
        raise _bad_filter(
            f"format 取值不合法：{fmt!r}，可选 {sorted(EXPORT_FORMATS)}", field="format"
        )

    filters = _filters(
        action=action,
        actor_type=actor_type,
        actor_id=actor_id,
        subject_type=subject_type,
        subject_id=subject_id,
        trace_id=trace_id,
        result=result,
        since=since,
        until=until,
    )
    matched = await count_audit(session, **filters)
    if matched > EXPORT_ROW_LIMIT:
        raise DomainError(
            f"导出行数 {matched} 超过上限 {EXPORT_ROW_LIMIT}，请先缩小时间范围",
            code="audit.export_too_large",
            detail={"matched": matched, "limit": EXPORT_ROW_LIMIT},
        )

    rows = iter_audit_rows(session, **filters)
    if fmt == "csv":
        body, media_type = _csv_stream(rows), "text/csv"
    else:
        body, media_type = _jsonl_stream(rows), "application/x-ndjson; charset=utf-8"

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return StreamingResponse(
        body,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="audit-{stamp}.{fmt}"'},
    )


def _event_dict(event: EventRecord) -> dict[str, Any]:
    """trace 视图里的事件行：够看清「发生了什么」，不含 dedupe_key 这类内部键。"""
    label = EVENT_LABELS.get(event.type)
    return {
        "id": event.id,
        "type": event.type,
        # 时间线里显示中文名，原始 type 留给 payload / 排查用
        "type_label": label.name if label is not None else event.type,
        "severity": event.severity,
        "subject_type": event.subject_type,
        "subject_id": event.subject_id,
        "origin": event.origin,
        "payload": event.payload,
        "as_of": to_beijing_iso(event.as_of),
        "created_at": to_beijing_iso(event.created_at),
    }


def _beijing_iso(value: str | None) -> str:
    """审计行里的 UTC ISO → 北京时间 ISO（导出口径与前端展示一致）。"""
    if not value:
        return ""
    return to_cn(datetime.fromisoformat(value)).isoformat()


def _csv_cell(value: Any) -> str:
    """单元格取值 + 公式注入防护（`'` 前缀让 Excel 当文本）。"""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


def _csv_line(values: Sequence[Any]) -> str:
    """用 `csv` 模块拼一行：引号/逗号/换行的转义交给它，不手拼。"""
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow([_csv_cell(v) for v in values])
    return buffer.getvalue()


def _with_action_label(row: dict[str, Any]) -> dict[str, Any]:
    """行投影加中文动作名：`action` 保留原样，`action_label` 是给人看的。

    原始 code 不删——排查时要拿它 grep 日志和代码。
    """
    return {**row, "action_label": action_label(row["action"])}


def _export_values(row: dict[str, Any]) -> list[Any]:
    return [
        row["id"],
        _beijing_iso(row["created_at"]),
        actor_type_label(row["actor_type"]),
        row["actor_id"],
        # CSV 是给人用 Excel 看的，枚举列出中文；JSONL 保持原始 code（机器读）
        action_label(row["action"]),
        subject_type_label(row["subject_type"]),
        row["subject_id"],
        row["trace_id"],
        result_label(row["result"]),
        row["client_ip"],
        row["user_agent"],
        json.dumps(row["detail"], ensure_ascii=False),
    ]


async def _csv_stream(rows: AsyncIterator[dict[str, Any]]) -> AsyncIterator[str]:
    # BOM：Excel 直接双击打开时才按 UTF-8 解中文，否则中文列全是乱码
    yield "﻿"
    yield _csv_line(CSV_HEADER)
    async for row in rows:
        yield _csv_line(_export_values(row))


async def _jsonl_stream(rows: AsyncIterator[dict[str, Any]]) -> AsyncIterator[str]:
    async for row in rows:
        line = {**row, "created_at": _beijing_iso(row["created_at"])}
        yield json.dumps(line, ensure_ascii=False) + "\n"
