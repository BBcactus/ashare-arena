"""prompt 审计（item 221）：拼接黄金一致、上报幂等与失败不阻断、读侧权限。

不连库的部分用 FakeStore / FakeClient；读侧权限只验「路由挂对了权限点 + 无权限 403」，
不验 SQL（SQL 由 alembic 与手工一次性库验证）。
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from starlette.requests import Request

from app.agent.api import admin_prompt_routes
from app.agent.api import routes as agent_routes
from app.agent.application.prompt_audit import detail_item, diff_payload
from app.agent.application.prompt_report import ReportPrompt
from app.agent.domain.prompt import MAX_CONTENT_CHARS, PromptSnapshot, SectionSpan
from app.agent.infrastructure.models import RunPrompt
from app.agent.listener import daemon as daemon_module
from app.agent.listener.prompt import (
    EventDelta,
    PromptSection,
    WakeContext,
    build_prompt,
    build_prompt_sections,
    build_resume_prompt,
    build_resume_sections,
    render,
    section_spans,
)
from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.kernel.errors import Forbidden, InvalidArgument

GOLDEN = Path(__file__).parent / "prompt_golden.json"

MANDATE = {
    "max_position_pct": 0.2,
    "max_gross_pct": 0.6,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}
#: S4 起记忆（desk / 笔记）与事件内容不再进 prompt，这里只用条数验「自上次唤醒新增 N 条」。
RECENT = [
    {
        "type": "market.limit_up_pool",
        "subject_id": f"{600000 + i:06d}",
        "payload": {"name": f"样本{i}号" if i % 2 else ""},
        "as_of": f"2026-11-25T09:{30 + i:02d}:00+08:00",
    }
    for i in range(12)
]
OWNER = "只做自己看得懂的主线；单日亏 2% 就停手。\n不要把仓位打满。"


def _ctx(**overrides) -> WakeContext:
    base = {
        "agent_id": 7,
        "agent_name": "研报机",
        "session_id": "wake:1234",
        "origin": "rule:limit_up",
        "access": "held",
        "event_type": "market.limit_up_pool",
        "event_payload": {"batch_id": "turn-run-12", "message_id": 88},
        "mandate": MANDATE,
        "now_text": "2026-11-25 09:40 (Asia/Shanghai)",
    }
    base.update(overrides)
    return WakeContext(**base)


#: 与一次性脚本 `gen_prompt_golden.py` 逐字对应。S4（删 memory / recent 两段）时按新实现
#: 整体重生成了一次——段结构变了 agent 会换一次会话，这属于预期内的行为变更。
#: item 267-S1 又重生成了一次：角色设定 + mandate 从「你是谁」挪到半稳段、新增「这一轮
#: 怎么打」打法模板，`resume` 一个字节没变（半稳段不进 resume）。
#: item 275 D1 又重生成一次：role_list / role_get / playbook_list / playbook_get 从
#: owner 配置面移到 `strategy.read`，默认交易角色的工具清单多这 4 行（其余字节不变）。
#: item 275 D4 又重生成一次：新增 `agent_config_request`（`strategy.write`），默认交易角色
#: 工具清单多这 1 行；`resume` 与非交易角色一个字节没变（半稳段不进 resume）。
#: 2026-12-05 又重生成一次：新增 `memory_search`（`strategy.read`），默认交易角色工具清单
#: 多这 1 行；`resume` 与非交易角色同样没变。
#: 片 B（自主进化 Phase 2）再重生成一次：新增 `rule_add` / `rule_list` / `rule_remove`，
#: 默认交易角色工具清单多这 3 行；`resume` 不变。
#: 工具全放开 S1/S2 再重生成一次：工具段改为全量（不再按角色能力裁）、非交易角色也能看到
#: `order_*`，`resume` 里「不在工具清单里」的说法改成「看得见、执行被闸门拒」。
#: 主动记忆第一片再重生成一次：full 与 resume 都新增「本轮生效配置」动态段（软配置每轮
#: 按服务端当前值下发，旧会话里的同类文本不再可信）。这是有意的行为变更，不是字节漂移；
#: 除该段外其余段落未动（可用 `git diff` 对照旧 golden 验证）。
#: 主动记忆第二片再重生成一次：新增 discipline_list / discipline_propose / memory_scene 工具行，
#: 本轮生效配置段追加纪律指针；有意行为变更，不是字节漂移。
#: 成长闭环（#530）再重生成一次：工作区契约补 `memory/disciplines/<id>.md` 服务端权威、
#: `memory/session|archive` 默认不召回、Skill/AGENTS 是行为契约三段；仍是有意行为变更。
#: item 621 再重生成一次：`_memory_write_lines` 补「对 owner 答应未来的动作必须当场登记
#: （commitment_add 写清 required_tools/required_artifacts 或 wake_schedule），不能只在回复
#: 里说」；`_commitment_task` 无工具提示改为自述收尾/无法证据核验。只动 full 的动态记忆段，
#: resume 一个字节没变（可用 `git diff` 对照旧 golden 验证）。
#: item 633 再重生成一次：新增 market_temperature_get / stock_temperature_get /
#: sector_temperature_get（只读行情工具），全量工具清单多这 3 行；resume 一个字节没变
#: （半稳段不进 resume）；其余段落未动（可用 `git diff` 对照旧 golden 验证）。
CASES = {
    "trading_held_full_context": (
        _ctx(),
        {"owner_notes": OWNER, "event_delta": EventDelta(len(RECENT), len(RECENT), True)},
        {"owner_notes": OWNER, "event_delta": EventDelta(len(RECENT), len(RECENT), True)},
    ),
    "trading_full_plain": (
        _ctx(
            origin="human:12",
            access="full",
            event_type="human.directive",
            event_payload={},
        ),
        {},
        {},
    ),
    "merged_directives": (
        _ctx(
            origin="human:12",
            access="full",
            event_type="human.directive",
            event_payload={
                "directives": [
                    {"sent_at": "2026-11-25 09:30", "content": "看下半导体"},
                    {"sent_at": "2026-11-25 09:32", "content": "顺便把仓位降一点"},
                    {"sent_at": "2026-11-25 09:35", "content": "回答完排个收盘唤醒"},
                ]
            },
            mandate={},
        ),
        {},
        {},
    ),
    "non_trader_research": (
        _ctx(
            agent_name="研究猿",
            origin="scheduler",
            access="held",
            event_type="schedule.pre_plan",
            event_payload={},
            role_kind="research",
            trading_enabled=False,
            capabilities=(),
            output_contract={
                "deliverable": "研究简报",
                "sections": ["结论", "证据", "证伪"],
                "requires_evidence": True,
            },
        ),
        {"owner_notes": OWNER, "event_delta": EventDelta(0, 0, True)},
        {"owner_notes": OWNER, "event_delta": EventDelta(0, 0, True)},
    ),
    "non_trader_risk_no_owner": (
        _ctx(
            agent_name="风控员",
            origin="risk:alert",
            access="full",
            event_type="risk.alert",
            event_payload={"level": "warn"},
            role_kind="risk",
            trading_enabled=False,
            capabilities=(),
            output_contract={},
            mandate={},
        ),
        {"event_delta": EventDelta(2, 2, True)},
        {},
    ),
    #: item 368：workspace 里确实有工具描述目录与比赛清单时的形状 —— tools 段只留
    #: 工具名、competition 段只留一行表格。描述正文与 prompt_text 出现在 golden 里
    #: 就算回归（它们只该出现在 skill reference / `contest_get` 的按需查询里）。
    "contest_slim_layers": (
        _ctx(
            registered_tools={
                "quote_get": "取某只股票实时行情与五档盘口。",
                "order_place": "按限价下单（下单=入队，非成交）。",
            },
            contests=[
                {
                    "contest_id": 3,
                    "name": "十一月赛",
                    "status": "running",
                    "account_id": 41,
                    "account_name": "A3",
                    "account_ok": True,
                    "gap": "",
                    "entry_fee": 0.0,
                    "initial_capital": 1_000_000.0,
                    "start_date": "2026-11-01",
                    "end_date": "2026-11-30",
                    "prompt_version": 2,
                    "prompt_text": "# 十一月赛规则\n\n## 交易限制\n- 单票不超过 20%\n",
                    "rules_line": "单票 ≤ 20%、总仓 ≤ 60%、日亏 ≤ 3%、每日 ≤ 5 笔、板块 主板、禁买 无",
                }
            ],
        ),
        {"event_delta": EventDelta(0, 0, False)},
        {},
    ),
}


def test_prompt_is_byte_identical_to_pre_refactor_golden() -> None:
    """改造前生成的黄金文件：任何字节变化都会改变 agent 行为，必须直接红。"""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert set(golden) == set(CASES)
    for name, (context, full_kwargs, resume_kwargs) in CASES.items():
        full = build_prompt(context, **full_kwargs)
        resume = build_resume_prompt(context, **resume_kwargs)
        assert full == golden[name]["full"], name
        assert resume == golden[name]["resume"], name
        assert hashlib.sha256(full.encode()).hexdigest() == golden[name]["full_sha256"]
        assert (
            hashlib.sha256(resume.encode()).hexdigest()
            == golden[name]["resume_sha256"]
        )


def test_render_sections_equals_prompt_and_spans_slice_back() -> None:
    context, full_kwargs, resume_kwargs = CASES["trading_held_full_context"]
    full_sections = build_prompt_sections(context, **full_kwargs)
    full = render(full_sections)
    assert full == build_prompt(context, **full_kwargs)
    spans = section_spans(full_sections, full)
    assert [span["key"] for span in spans] == [section.key for section in full_sections]
    for raw, section in zip(spans, full_sections, strict=True):
        assert full[raw["start"] : raw["end"]] == section.text
        assert raw["source"] == section.source

    resume_sections = build_resume_sections(context, **resume_kwargs)
    resume = render(resume_sections)
    assert resume == build_resume_prompt(context, **resume_kwargs)
    for raw, section in zip(
        section_spans(resume_sections, resume), resume_sections, strict=True
    ):
        assert resume[raw["start"] : raw["end"]] == section.text


class FakeStore:
    def __init__(self) -> None:
        self.rows: dict[tuple[int, str, str, int], PromptSnapshot] = {}

    async def insert_if_absent(self, snapshot: PromptSnapshot) -> tuple[int, bool]:
        key = (
            snapshot.agent_id,
            snapshot.session_id,
            snapshot.variant,
            snapshot.attempt,
        )
        if key in self.rows:
            return list(self.rows).index(key) + 1, False
        self.rows[key] = snapshot
        return len(self.rows), True


def _report(store: FakeStore, **overrides):
    payload = {
        "agent_id": 7,
        "session_id": "wake:1234",
        "variant": "full",
        "content": "## 一、你是谁\n\n测试\n",
        "attempt": 0,
        "sections": [
            {
                "key": "who",
                "title": "## 一、你是谁",
                "source": "agent.me",
                "start": 0,
                "end": 7,
            }
        ],
        "reported_at": datetime(2026, 11, 25, 1, 40, tzinfo=UTC),
    }
    payload.update(overrides)
    return ReportPrompt(store).execute(**payload)


async def test_report_is_idempotent_and_server_recomputes_digest() -> None:
    store = FakeStore()
    first = await _report(store)
    second = await _report(store, content="## 一、你是谁\n\n测试\n")

    assert first["created"] is True
    assert second["id"] == first["id"]
    assert second["created"] is False
    assert second["sections_ok"] is True
    assert second["truncated"] is False
    assert second["content_chars"] == 13
    assert len(store.rows) == 1
    snapshot = next(iter(store.rows.values()))
    expected = "## 一、你是谁" + chr(10) * 2 + "测试" + chr(10)
    assert snapshot.content_sha256 == hashlib.sha256(expected.encode()).hexdigest()
    assert snapshot.content_chars == 13


async def test_report_rejects_bad_variant_and_empty_session() -> None:
    with pytest.raises(InvalidArgument):
        await _report(FakeStore(), variant="full2")
    with pytest.raises(InvalidArgument):
        await _report(FakeStore(), session_id="  ")


async def test_report_drops_invalid_sections_but_keeps_content() -> None:
    result = await _report(
        FakeStore(),
        sections=[
            {"key": "who", "start": 0, "end": 5},
            {"key": "overlap", "start": 4, "end": 6},
        ],
    )
    assert result["sections_ok"] is False
    store = FakeStore()
    await _report(
        store,
        sections=[
            {"key": "who", "start": 0, "end": 5},
            {"key": "overlap", "start": 4, "end": 6},
        ],
    )
    snapshot = next(iter(store.rows.values()))
    assert snapshot.sections == ()


async def test_report_scrubs_secret_and_truncates_long_content() -> None:
    store = FakeStore()
    result = await _report(
        store,
        session_id="wake:secret",
        content="ARENA_API_KEY=sk-abcdefghijklmnop1234\n" + "x" * (MAX_CONTENT_CHARS + 10),
    )
    snapshot = next(iter(store.rows.values()))
    assert "sk-abcdefghijklmnop1234" not in snapshot.content
    assert "ARENA_API_KEY=***" in snapshot.content
    assert snapshot.content_chars == MAX_CONTENT_CHARS
    assert snapshot.truncated is True
    assert result["truncated"] is True


class FakeClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict] = []

    async def report_prompt(self, body: dict, **_: object) -> dict:
        if self.fail:
            raise RuntimeError("platform down")
        self.calls.append(body)
        return {"created": True}


def _listener(client: FakeClient):
    listener = daemon_module.Listener.__new__(daemon_module.Listener)
    listener.client = client
    return listener


def _sections(text: str) -> list[PromptSection]:
    return [PromptSection("who", "## 一、你是谁", "agent.me", text)]


async def test_report_failure_does_not_block_the_turn() -> None:
    client = FakeClient(fail=True)
    await _listener(client)._report_prompts(
        run_id=11,
        session_id="wake:1",
        batch_id="b",
        attempt=0,
        full_prompt="full",
        full_sections=_sections("full"),
        resume_prompt="resume",
        resume_sections=_sections("resume"),
        ctx=_ctx(),
        transport="cli",
        cli="claude",
        session_info={},
    )


async def test_report_sends_full_and_resume_with_attempt() -> None:
    client = FakeClient()
    await _listener(client)._report_prompts(
        run_id=11,
        session_id="wake:1",
        batch_id="b",
        attempt=2,
        full_prompt="full",
        full_sections=_sections("full"),
        resume_prompt="resume",
        resume_sections=_sections("resume"),
        ctx=_ctx(),
        transport="acp",
        cli="claude",
        session_info={"reuse_hit": True},
    )
    assert [(call["variant"], call["used"], call["attempt"]) for call in client.calls] == [
        ("full", False, 2),
        ("resume", True, 2),
    ]
    assert client.calls[1]["sections"][0]["start"] == 0
    assert client.calls[1]["sections"][0]["end"] == 6
    assert client.calls[1]["transport"] == "acp"


EXPECTED_PROMPT_PERMISSION = "agent:prompt:read"


def test_report_route_registered() -> None:
    """上报端点挂在 agent 路由上（agent key 鉴权由 `AgentIdentityDep` 提供）。"""
    paths = {getattr(route, "path", "") for route in agent_routes.router.routes}
    assert "/api/v1/agent/prompts" in paths


def test_all_read_routes_require_agent_prompt_read() -> None:
    expected_paths = {
        "/api/v1/admin/agents/{agent_id}/prompts",
        "/api/v1/admin/agents/{agent_id}/prompt-sessions",
        "/api/v1/admin/prompts/diff",
        "/api/v1/admin/prompts/{prompt_id}",
    }
    routes = {route.path: route for route in admin_prompt_routes.router.routes}
    assert expected_paths == set(routes)
    for path, route in routes.items():
        permissions = {
            dependant.call.permission
            for dependant in route.dependant.dependencies
            if hasattr(dependant.call, "permission")
        }
        assert permissions == {EXPECTED_PROMPT_PERMISSION}, path


class _FakeAuth:
    def __init__(self, principal: AdminPrincipal) -> None:
        self.principal = principal

    def __call__(self, repo):
        return self

    async def execute(self, token, *, policy=None, slide=None) -> AdminPrincipal:
        return self.principal


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/admin/prompts/1",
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


def _principal(permissions: tuple[str, ...]) -> AdminPrincipal:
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
    role = AdminRole("analyst", None, permissions)
    return AdminPrincipal(
        user=user, role=role, session_id="s-1", permissions=permissions
    )


async def test_analyst_without_prompt_permission_gets_403(monkeypatch) -> None:
    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(
        admin_deps, "AuthenticateAdminSession", _FakeAuth(_principal(("agent:agent:read",)))
    )
    with pytest.raises(Forbidden) as exc:
        await admin_deps.require_admin(EXPECTED_PROMPT_PERMISSION)(_request())
    assert exc.value.http_status == 403
    assert exc.value.detail["permission"] == EXPECTED_PROMPT_PERMISSION


def _run_prompt(content: str, sections: list[dict]) -> RunPrompt:
    return RunPrompt(
        id=1,
        agent_id=7,
        session_id="wake:1",
        variant="full",
        attempt=0,
        used=True,
        content=content,
        content_chars=len(content),
        content_sha256="x" * 64,
        truncated=False,
        sections=sections,
        session_info={"reuse_hit": False},
        reported_at=datetime(2026, 11, 25, 1, 40, tzinfo=UTC),
        ingested_at=datetime(2026, 11, 25, 1, 40, tzinfo=UTC),
    )


def test_detail_slices_sections_and_diff_aligns_by_key() -> None:
    left = _run_prompt(
        "ABCD\n\nEFGH\n",
        [
            {"key": "who", "title": "A", "source": "agent.me", "start": 0, "end": 4},
            {"key": "situation", "title": "B", "source": "wake.claim", "start": 6, "end": 10},
        ],
    )
    right = _run_prompt(
        "ABCD\n\nEFGHIJ\n",
        [
            {"key": "who", "title": "A", "source": "agent.me", "start": 0, "end": 4},
            {"key": "situation", "title": "B", "source": "wake.claim", "start": 6, "end": 12},
            {"key": "recent", "title": "C", "source": "event.recent", "start": 0, "end": 4},
        ],
    )
    detail = detail_item(left)
    assert [section["text"] for section in detail["sections"]] == ["ABCD", "EFGH"]
    assert detail["sections_reported"] is True

    payload = diff_payload(left, right)
    assert payload["sections"] == [
        {"key": "who", "status": "same", "chars_delta": 0},
        {"key": "situation", "status": "changed", "chars_delta": 2},
        {"key": "recent", "status": "missing", "chars_delta": 4},
    ]
    assert payload["truncated"] is False
    assert "--- wake:1#1" in payload["diff"]


async def test_report_marks_full_unused_when_resume_is_used() -> None:
    store = FakeStore()
    await _report(store, used=False, sections=[])
    assert len(store.rows) == 1
    snapshot = next(iter(store.rows.values()))
    assert snapshot.sections == ()
    assert snapshot.used is False


def test_prompt_section_spans_are_optional() -> None:
    sections = [
        PromptSection("a", "A", "agent.me", "same"),
        PromptSection("b", "B", "wake.claim", "same"),
    ]
    spans = section_spans(sections, "same\n\nsame\n")
    assert [span["start"] for span in spans] == [0, 6]


def test_section_span_serializes_source_and_range() -> None:
    """文档 §5.2 的 sections 存区间 + 来源；读侧按区间现切正文。"""
    assert SectionSpan("who", "", "agent.me", 0, 4).as_dict() == {
        "key": "who",
        "title": "",
        "source": "agent.me",
        "start": 0,
        "end": 4,
        "truncated": False,
    }
