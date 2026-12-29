"""后台自检（`GET /api/v1/admin/risk/checks`）：汇总、隔离、阈值边界、权限。

不连库：探针在这里是内存假实现。真实探针的 SQL 只在 `event_stream` 的阈值分类
（纯函数）上做边界测试；数据库 / 采集 / 撮合 / 调度器的判断逻辑各自读进程内状态。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import CN_TZ, now_cn
from app.trading.api import admin_risk_routes
from app.trading.api.admin_risk_routes import admin_risk_checks
from app.trading.application.selfcheck import RunSelfCheck
from app.trading.domain.selfcheck import (
    CheckResult,
    CheckStatus,
    SelfCheckReport,
    worst_status,
)
from app.trading.infrastructure.selfcheck.event_stream import (
    EVENT_BACKLOG_WARN,
    EVENT_DEAD_LETTER_WARN,
    evaluate_event_stream,
)
from app.trading.infrastructure.selfcheck.matching import MatchingSelfCheck


class Probe:
    """可指定 name / status 的假探针；传异常实例则 `run()` 抛出。"""

    label = "假探针"

    def __init__(
        self, name: str, status: CheckStatus = "ok", *, raises: Exception | None = None
    ):
        self.name = name
        self._status = status
        self._raises = raises

    async def run(self) -> CheckResult:
        if self._raises is not None:
            raise self._raises
        return CheckResult(
            name=self.name,
            label=self.label,
            status=self._status,
            detail="假探针结果",
        )


@pytest.mark.asyncio
async def test_all_ok_reports_ok():
    report = await RunSelfCheck([Probe("a"), Probe("b")]).execute()
    assert report.status == "ok"
    assert [check.status for check in report.checks] == ["ok", "ok"]


@pytest.mark.asyncio
async def test_warn_beats_ok():
    report = await RunSelfCheck([Probe("a", "warn"), Probe("b")]).execute()
    assert report.status == "warn"


@pytest.mark.asyncio
async def test_fail_beats_warn():
    report = await RunSelfCheck([Probe("a", "fail"), Probe("b", "warn")]).execute()
    assert report.status == "fail"


@pytest.mark.asyncio
async def test_one_probe_crashing_does_not_break_the_report():
    report = await RunSelfCheck(
        [Probe("boom", raises=RuntimeError("数据库炸了")), Probe("fine")]
    ).execute()

    boom = next(check for check in report.checks if check.name == "boom")
    assert boom.status == "fail"
    assert "RuntimeError" in boom.detail
    assert "数据库炸了" not in boom.detail  # 不带异常正文/堆栈

    fine = next(check for check in report.checks if check.name == "fine")
    assert fine.status == "ok"
    assert report.status == "fail"


@pytest.mark.asyncio
async def test_latency_is_measured_for_every_probe():
    report = await RunSelfCheck(
        [Probe("a"), Probe("boom", raises=RuntimeError("x"))]
    ).execute()
    for check in report.checks:
        assert check.latency_ms is not None
        assert check.latency_ms >= 0


def test_worst_status_orders_fail_above_warn_above_ok():
    assert worst_status(["ok", "warn"]) == "warn"
    assert worst_status(["warn", "fail", "ok"]) == "fail"
    assert worst_status([]) == "ok"


@pytest.mark.parametrize(
    ("backlog", "dead", "expected"),
    [
        (EVENT_BACKLOG_WARN, 0, "ok"),
        (EVENT_BACKLOG_WARN + 1, 0, "warn"),
        (0, EVENT_DEAD_LETTER_WARN, "ok"),
        (0, EVENT_DEAD_LETTER_WARN + 1, "warn"),
    ],
)
def test_event_stream_thresholds(backlog: int, dead: int, expected: str):
    status, _ = evaluate_event_stream(backlog=backlog, dead=dead)
    assert status == expected


def _request(*, csrf: bool = True, cookie: str | None = None) -> Request:
    headers = []
    if csrf:
        headers.append((b"x-admin-request", b"1"))
    if cookie is not None:
        headers.append((b"cookie", f"{settings.admin_cookie_name}={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/risk/checks",
            "headers": headers,
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )


def _principal(permissions: tuple[str, ...]) -> AdminPrincipal:
    user = AdminUser(
        id="u-1",
        username="operator",
        display_name=None,
        role="operator",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    role = AdminRole("operator", "运维", permissions)
    return AdminPrincipal(user=user, role=role, session_id="s-1", permissions=permissions)


def _install_fake_auth(monkeypatch: pytest.MonkeyPatch, permissions: tuple[str, ...]) -> None:
    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    class FakeAuth:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal:
            return _principal(permissions)

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", FakeAuth)


@pytest.mark.asyncio
async def test_checks_allows_risk_param_write(monkeypatch: pytest.MonkeyPatch):
    _install_fake_auth(monkeypatch, ("risk:param:write",))
    principal = await admin_deps.require_admin("risk:param:write")(_request(cookie="tok"))
    assert "risk:param:write" in principal.permissions


@pytest.mark.asyncio
async def test_checks_denies_role_without_permission(monkeypatch: pytest.MonkeyPatch):
    _install_fake_auth(monkeypatch, ("market:data:read",))
    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin("risk:param:write")(_request(cookie="tok"))
    assert exc.value.detail["permission"] == "risk:param:write"


def test_checks_route_is_guarded_by_risk_param_write():
    routes = {
        route.path: {
            getattr(dependency.call, "permission", None)
            for dependency in route.dependant.dependencies
            # 只看带权限点的依赖：router 级还挂着参数守门等无权限依赖（item 152）
            if getattr(dependency.call, "permission", None)
        }
        for route in admin_risk_routes.router.routes
    }
    assert routes["/api/v1/admin/risk/checks"] == {"risk:param:write"}


@pytest.mark.asyncio
async def test_checks_route_returns_report_payload():
    checked_at = datetime(2026, 11, 22, 13, 0, tzinfo=CN_TZ)
    report = SelfCheckReport(
        status="ok",
        checked_at=checked_at,
        checks=(CheckResult(name="database", label="数据库", status="ok", detail="通"),),
    )

    class FakeRunner:
        async def execute(self) -> SelfCheckReport:
            return report

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/risk/checks",
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
            "app": SimpleNamespace(state=SimpleNamespace(selfcheck=FakeRunner())),
        }
    )
    payload = await admin_risk_checks(request, None)

    assert payload["code"] == 0
    assert payload["data"]["status"] == "ok"
    assert payload["data"]["checks"][0]["name"] == "database"
    assert isinstance(payload["data"]["checked_at"], str)


class _MatcherHealth:
    """只实现 health()，用来驱动 MatchingSelfCheck 的触发引擎分支。"""

    def __init__(self, *, stale: bool) -> None:
        self._stale = stale

    def health(self) -> dict:
        now = now_cn()
        return {
            "state": "running",
            "finished_at": now,
            "triggers": {
                "state": "error" if self._stale else "ok",
                "armed": 2,
                "fired": 1,
                "blocked": 0,
                "errors": 3,
                "last_error": "RuntimeError: db down",
                "finished_at": now,
                "stale": self._stale,
                "last_ok_at": now - timedelta(seconds=10),
                "last_ok_age_seconds": 10.0,
                "stale_threshold_seconds": 6.0,
            },
        }


@pytest.mark.asyncio
async def test_matching_check_warns_when_trigger_engine_is_stale():
    result = await MatchingSelfCheck(_MatcherHealth(stale=True)).run()

    assert result.status == "warn"
    assert "stale" in result.detail
    assert result.metrics["trigger_engine"]["stale"] is True
    assert result.metrics["trigger_engine"]["last_ok_age_seconds"] == 10.0
    assert result.metrics["trigger_engine"]["stale_threshold_seconds"] == 6.0
    assert result.metrics["trigger_engine"]["armed"] == 2


@pytest.mark.asyncio
async def test_matching_check_ok_when_trigger_engine_healthy():
    result = await MatchingSelfCheck(_MatcherHealth(stale=False)).run()

    assert result.status == "ok"
    assert result.metrics["trigger_engine"]["stale"] is False
