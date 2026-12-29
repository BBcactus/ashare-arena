"""审计导出（CSV / JSONL）与客户端 IP/UA 落库。

导出最容易出的两类错在这里各有一组断言：
- **格式**：表头、转义（`detail` 里有引号/逗号/换行）、CSV 公式注入；
- **边界**：行数上限、非法 format、权限点（导出比检索高一级）。

IP/UA 的难点是「几十个 record() 调用点都没有 Request」，所以走 contextvar：
这里既测兜底写入，也测**没有请求上下文时落 NULL 不报错**，以及不可信代理头被忽略。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from starlette.requests import Request

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.audit.context import (
    UA_MAX_CHARS,
    ClientMeta,
    client_ip,
    client_meta_from_request,
    current_client_meta,
    rate_limit_client_ip,
    reset_client_meta,
    set_client_meta,
)
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import iter_audit_rows, record
from app.shared.kernel.errors import DomainError, Forbidden
from app.system.api import admin_audit_routes
from app.system.api.admin_audit_routes import CSV_HEADER, admin_export_audit

CREATED_AT = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)


class FakeResult:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def scalars(self) -> list[SimpleNamespace]:
        return list(self._rows)


class FakeSession:
    """`scalar` 给 count 用，`execute` 按批次回放导出用的 keyset 分页。"""

    def __init__(
        self, *, total: int = 0, batches: list[list[SimpleNamespace]] | None = None
    ) -> None:
        self.total = total
        self.batches = list(batches or [])
        self.statements: list = []

    async def scalar(self, stmt):
        self.statements.append(stmt)
        return self.total

    async def execute(self, stmt):
        self.statements.append(stmt)
        return FakeResult(self.batches.pop(0) if self.batches else [])


class FakeWriteSession:
    """只够 `record()` 用：`add` + `flush`（不碰真库）。"""

    def __init__(self) -> None:
        self.rows: list = []

    def add(self, row) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


def _row(audit_id: int, *, action: str = "admin.config.set", **overrides) -> SimpleNamespace:
    values = {
        "id": audit_id,
        "actor_type": "admin",
        "actor_id": "admin-1",
        "action": action,
        "subject_type": "config",
        "subject_id": "risk.kill_switch",
        "trace_id": "trace-1",
        "result": "success",
        "detail": {"enabled": True},
        "created_at": CREATED_AT,
        "client_ip": "10.0.0.9",
        "user_agent": "Mozilla/5.0",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def _drain(response) -> str:
    return "".join([chunk async for chunk in response.body_iterator])


def _parse_csv(text: str) -> list[list[str]]:
    # 导出带 BOM（Excel 认 UTF-8 用），解析前去掉
    return list(csv.reader(io.StringIO(text.removeprefix("﻿"))))


# ---- CSV ----------------------------------------------------------------


async def test_csv_export_header_rows_and_detail_escaping():
    tricky = {"note": '他说"买入", 立刻', "n": 1}
    session = FakeSession(total=2, batches=[[_row(1, detail=tricky), _row(2)]])

    response = await admin_export_audit(None, session, fmt="csv")
    text = await _drain(response)

    assert text.startswith("﻿")  # BOM：否则 Excel 打开中文列乱码
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert 'attachment; filename="audit-' in response.headers["content-disposition"]

    parsed = _parse_csv(text)
    assert tuple(parsed[0]) == CSV_HEADER
    assert len(parsed) == 3
    # 引号/逗号经 csv 模块转义后能原样还原——手拼字符串必错在这里
    assert json.loads(parsed[1][-1]) == tricky
    assert parsed[2][0] == "2"


async def test_csv_created_at_is_beijing_time():
    session = FakeSession(total=1, batches=[[_row(1)]])

    text = await _drain(await admin_export_audit(None, session, fmt="csv"))

    assert _parse_csv(text)[1][1] == "2026-11-20T10:00:00+08:00"


async def test_csv_blocks_formula_injection():
    """`=` 开头的 action 导出后必须变纯文本，否则 Excel 会执行公式（OWASP）。"""
    session = FakeSession(
        total=2,
        batches=[
            [
                _row(1, action="=SUM(1+1)"),
                _row(2, action="admin.config.set", detail={"v": "@cmd"}),
            ]
        ],
    )

    parsed = _parse_csv(await _drain(await admin_export_audit(None, session, fmt="csv")))

    assert parsed[1][4] == "'=SUM(1+1)"
    assert json.loads(parsed[2][-1]) == {"v": "@cmd"}  # 只处理单元格开头，不动 JSON 内部


# ---- JSONL --------------------------------------------------------------


async def test_jsonl_export_is_one_object_per_line():
    session = FakeSession(total=2, batches=[[_row(1, action="下单"), _row(2)]])

    text = await _drain(await admin_export_audit(None, session, fmt="jsonl"))
    lines = text.strip().split("\n")

    assert len(lines) == 2
    assert json.loads(lines[0])["action"] == "下单"  # ensure_ascii=False：中文不转义
    assert json.loads(lines[0])["created_at"] == "2026-11-20T10:00:00+08:00"
    assert json.loads(lines[1])["client_ip"] == "10.0.0.9"


# ---- 边界 ----------------------------------------------------------------


async def test_export_over_limit_is_400(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(admin_audit_routes, "EXPORT_ROW_LIMIT", 2)
    session = FakeSession(total=3)

    with pytest.raises(DomainError) as exc:
        await admin_export_audit(None, session, fmt="csv")

    assert exc.value.http_status == 400
    assert exc.value.code == "audit.export_too_large"
    assert exc.value.detail == {"matched": 3, "limit": 2}


async def test_export_rejects_unknown_format():
    with pytest.raises(DomainError) as exc:
        await admin_export_audit(None, FakeSession(), fmt="xlsx")

    assert exc.value.code == "audit.invalid_filter"
    assert exc.value.http_status == 400


async def test_export_requires_export_permission(monkeypatch: pytest.MonkeyPatch):
    """有 `audit:log:read` 不等于能导出：导出单独要 `audit:log:export`。"""

    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    class FakeAuth:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal:
            user = AdminUser(
                id="u-1",
                username="analyst",
                display_name=None,
                role="analyst",
                status=AdminStatus.ACTIVE,
                failed_attempts=0,
                locked_until=None,
                must_change_password=False,
                last_login_at=None,
                password_hash="x",
            )
            role = AdminRole("analyst", "只读分析", ("audit:log:read",))
            return AdminPrincipal(
                user=user, role=role, session_id="s-1", permissions=role.permissions
            )

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", FakeAuth)

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/audit/export",
            "headers": [
                (b"x-admin-request", b"1"),
                (b"cookie", f"{settings.admin_cookie_name}=tok".encode()),
            ],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )

    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin("audit:log:export")(request)

    assert exc.value.detail["permission"] == "audit:log:export"


async def test_iter_audit_rows_pages_by_keyset():
    """导出流按 `id > last_id` 分批，不用 OFFSET（深分页每批都要重扫前面所有行）。"""
    session = FakeSession(batches=[[_row(1), _row(2)], [_row(3)]])

    rows = [row async for row in iter_audit_rows(session, batch_size=2)]

    assert [row["id"] for row in rows] == [1, 2, 3]
    assert len(session.statements) == 2
    sql = str(session.statements[1].compile(dialect=postgresql.dialect()))
    assert "audit_log.id >" in sql


# ---- 客户端 IP / UA ------------------------------------------------------


def _request(
    *, headers: list[tuple[bytes, bytes]] | None = None, host: str | None = "127.0.0.1"
) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/trading/orders",
            "headers": headers or [],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": (host, 1234) if host else None,
        }
    )


async def test_record_without_request_context_writes_null():
    """定时任务/事件重放没有请求上下文：落 NULL，不抛异常（否则审计会连累主流程）。"""
    session = FakeWriteSession()

    row = await record(
        session,
        AuditRecord(
            actor_type="system", actor_id="scheduler", action="task.run", result="success"
        ),
    )

    assert row.client_ip is None
    assert row.user_agent is None


async def test_record_falls_back_to_request_context():
    token = set_client_meta(ip="1.2.3.4", user_agent="Mozilla/5.0 test")
    session = FakeWriteSession()
    try:
        row = await record(
            session,
            AuditRecord(
                actor_type="admin", actor_id="admin-1", action="config.set", result="success"
            ),
        )
    finally:
        reset_client_meta(token)

    assert (row.client_ip, row.user_agent) == ("1.2.3.4", "Mozilla/5.0 test")


async def test_explicit_client_meta_wins_over_context():
    token = set_client_meta(ip="1.2.3.4", user_agent="ctx")
    session = FakeWriteSession()
    try:
        row = await record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id="admin-1",
                action="config.set",
                result="success",
                client_ip="9.9.9.9",
            ),
        )
    finally:
        reset_client_meta(token)

    assert row.client_ip == "9.9.9.9"
    assert row.user_agent == "ctx"


def test_forwarded_for_is_ignored_unless_trusted():
    """`X-Forwarded-For` 谁都能伪造：默认不信；可信代理后从右往左跳过代理取客户端。"""
    request = _request(
        headers=[(b"x-forwarded-for", b"6.6.6.6, 10.0.0.1")], host="10.0.0.9"
    )

    assert client_ip(request, trust_proxy_headers=False) == "10.0.0.9"
    assert (
        client_ip(
            request, trust_proxy_headers=True, trusted_cidrs="10.0.0.0/24"
        )
        == "6.6.6.6"
    )


def test_no_client_and_no_peer_yields_none():
    assert client_ip(_request(host=None), trust_proxy_headers=True) is None


def test_rate_limit_ip_merges_duplicate_header_rows_and_takes_rightmost():
    """重复同名头只读第一条会被绕过：伪造值放第一行、代理追加真实对端到第二行。

    `rate_limit_client_ip` 必须把所有同名头、所有逗号段合并后取最右；否则旋转第一行
    就能每次请求一个新「来源 IP」。
    """
    request = _request(
        headers=[
            (b"x-forwarded-for", b"1.1.1.1"),
            (b"x-forwarded-for", b"6.6.6.6, 10.0.0.1"),
        ]
    )

    assert rate_limit_client_ip(request, trust_proxy_headers=True) == "10.0.0.1"
    # 不信任代理时仍用真实对端，重复头完全不参与。
    assert rate_limit_client_ip(request, trust_proxy_headers=False) == "127.0.0.1"


def test_rate_limit_ip_takes_rightmost_within_one_header_value():
    request = _request(headers=[(b"x-forwarded-for", b"1.1.1.1, 10.0.0.1")])

    assert rate_limit_client_ip(request, trust_proxy_headers=True) == "10.0.0.1"


def test_user_agent_is_clipped_to_512():
    meta = client_meta_from_request(
        _request(headers=[(b"user-agent", b"x" * 600)]), trust_proxy_headers=False
    )

    assert len(meta.user_agent or "") == UA_MAX_CHARS


async def test_middleware_sets_context_and_clears_it(monkeypatch: pytest.MonkeyPatch):
    """中间件是审计 IP/UA 的**唯一**入口：最外层注入、finally 复位。"""
    from app.main import _audit_client_middleware, app

    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    session = FakeWriteSession()
    seen: dict[str, str | None] = {}

    async def call_next(request: Request):
        await record(
            session,
            AuditRecord(
                actor_type="agent", actor_id="1", action="order.place", result="success"
            ),
        )
        seen["ip"] = current_client_meta().ip
        return "ok"

    request = _request(
        headers=[
            (b"x-forwarded-for", b"6.6.6.6"),
            (b"user-agent", b"curl/8"),
        ],
        host="192.168.1.5",
    )

    assert await _audit_client_middleware(request, call_next) == "ok"

    assert seen["ip"] == "192.168.1.5"  # 不信伪造的 XFF
    assert session.rows[0].client_ip == "192.168.1.5"
    assert session.rows[0].user_agent == "curl/8"
    # 复位：不能把这次请求的 IP 泄漏给同一 worker 上的下一个请求
    assert current_client_meta() == ClientMeta()
    # 最后注册的中间件 = 最外层（异常路径也能走到 finally）
    assert app.user_middleware[0].kwargs["dispatch"] is _audit_client_middleware
