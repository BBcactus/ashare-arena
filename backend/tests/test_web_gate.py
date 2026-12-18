"""联网开关（片 D）：**每 agent 一行、默认开**、SSRF 防护、CLI 参数收紧、出网审计提取。

不连库：配置读路径用最小 fake session（只实现 `execute(...).scalar_one_or_none()`）；
SSRF 的 DNS 复核用 monkeypatch 掉 `socket.getaddrinfo`，测试不碰网络。

这里同时钉住「下放只动开关」：SSRF / CLI deny / 审计提取的断言全部保留原样，
改开关的 scope 不该让它们松动。
"""
from __future__ import annotations

import asyncio
import socket
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.agent.application.turns import web_egress_calls
from app.agent.domain.local_tools import LOCAL_TOOLS_CONFIG_KEY
from app.agent.domain.web_gate import (
    WEB_CONFIG_DEFAULT,
    WEB_CONFIG_KEY,
    WEB_DISABLED_HINT,
    WEB_TOOL_NAMES,
    is_web_tool_name,
    resolve_web_allowed,
    web_config_scope,
)
from app.agent.infrastructure.web_gate import is_web_allowed, set_web_allowed
from app.agent.listener.acp.transport import (
    MISSING_WEB_URL_REASON,
    permission_outcome,
    tool_allowed,
    web_call_block_reason,
)
from app.agent.listener.prompt import WakeContext
from app.agent.listener.runner import (
    CHAT_DISALLOWED_TOOLS,
    claude_session_args,
    codex_command,
    disallowed_claude_tools,
)
from app.shared.net.ssrf import resolve_block_reason, url_block_reason
from app.shared.security.redact import egress_target, redact_text, redact_url


class _FakeResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeSession:
    """只够 `is_web_allowed` / `set_web_allowed` 用；记录执行过的语句。"""

    def __init__(self, value: object) -> None:
        self._value = value
        self.statements: list[object] = []

    async def execute(self, stmt: object) -> _FakeResult:
        self.statements.append(stmt)
        return _FakeResult(self._value)


def _call(name: str, kind: str = "other", raw_input: object = None) -> dict:
    return {
        "toolCallId": "c1",
        "title": name,
        "kind": kind,
        "rawInput": {} if raw_input is None else raw_input,
    }


def _options(*kinds: str) -> list[dict]:
    return [{"optionId": f"opt-{kind}", "kind": kind, "name": kind} for kind in kinds]


# ---------------------------------------------------------------- 默认值与配置读


def test_default_is_allow_and_key_is_separate_from_local_tools() -> None:
    # 片 D：新 agent 默认开（owner 拍板）。出网与其他本机能力仍是两个键。
    assert WEB_CONFIG_DEFAULT is True
    assert WEB_CONFIG_KEY == "agent.allow_web"
    assert WEB_CONFIG_KEY != LOCAL_TOOLS_CONFIG_KEY
    assert WEB_TOOL_NAMES == {"websearch", "webfetch"}


def test_scope_is_the_agent_id() -> None:
    agent_id = uuid4()
    assert web_config_scope(agent_id) == str(agent_id)
    assert web_config_scope(str(agent_id)) == str(agent_id)
    # 每个 agent 一个 scope，改一个不影响别人
    assert web_config_scope(uuid4()) != web_config_scope(uuid4())


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None, [], {}])
def test_resolve_web_allowed_only_trusts_bool(value: object) -> None:
    """非布尔不猜：回落代码默认（片 D 起是「开」），由调用方记 warning。"""
    assert resolve_web_allowed(value) is True


@pytest.mark.parametrize("value,expected", [(True, True), (False, False)])
def test_resolve_web_allowed_passes_bool(value: bool, expected: bool) -> None:
    assert resolve_web_allowed(value) is expected


@pytest.mark.asyncio
async def test_missing_row_means_allow() -> None:
    """缺行不是「没配过所以关」：新 agent 从来不会写默认行。"""
    assert (
        await is_web_allowed(_FakeSession(None), uuid4())  # type: ignore[arg-type]
        is True
    )


@pytest.mark.asyncio
async def test_explicit_true_allows() -> None:
    assert (
        await is_web_allowed(_FakeSession(True), uuid4())  # type: ignore[arg-type]
        is True
    )


@pytest.mark.asyncio
async def test_explicit_false_denies() -> None:
    assert (
        await is_web_allowed(_FakeSession(False), uuid4())  # type: ignore[arg-type]
        is False
    )


@pytest.mark.asyncio
async def test_non_bool_row_falls_back_to_default_and_warns(caplog) -> None:
    caplog.set_level("WARNING")
    assert (
        await is_web_allowed(_FakeSession("true"), uuid4())  # type: ignore[arg-type]
        is True
    )
    assert any("不是布尔" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_read_filters_by_agent_scope() -> None:
    agent_id = uuid4()
    session = _FakeSession(True)
    await is_web_allowed(session, agent_id)  # type: ignore[arg-type]
    compiled = session.statements[0].compile(dialect=postgresql.dialect())
    assert WEB_CONFIG_KEY in compiled.params.values()
    assert str(agent_id) in compiled.params.values()


@pytest.mark.asyncio
async def test_set_web_allowed_upserts_agent_scope() -> None:
    agent_id = uuid4()
    session = _FakeSession(None)
    await set_web_allowed(
        session, agent_id, False, updated_by="owner:tester"  # type: ignore[arg-type]
    )
    compiled = session.statements[0].compile(dialect=postgresql.dialect())
    assert compiled.params["key"] == WEB_CONFIG_KEY
    assert compiled.params["scope"] == str(agent_id)
    assert compiled.params["value"] is False
    assert compiled.params["updated_by"] == "owner:tester"
    assert "ON CONFLICT" in str(compiled).upper()


@pytest.mark.asyncio
async def test_set_web_allowed_rejects_non_bool() -> None:
    with pytest.raises(TypeError, match="布尔"):
        await set_web_allowed(
            _FakeSession(None), uuid4(), "true", updated_by="owner:tester"  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------- SSRF


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8700/api/v1/agent/me",
        "http://LOCALHOST./x",
        "http://127.0.0.1/x",
        "http://127.1.2.3/x",
        "http://10.0.0.5/x",
        "http://172.16.0.1/x",
        "http://192.168.1.1/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/x",
        "http://0.0.0.0/x",
        "http://metadata.google.internal/x",
        "http://router.lan/x",
        "http://intranet/x",
        "http://foo.internal/x",
    ],
)
def test_ssrf_blocks_localhost_private_and_link_local(url: str) -> None:
    assert url_block_reason(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.sse.com.cn/market/",
        "https://93.184.216.34/x",
        "https://query1.finance.yahoo.com/v8/finance/chart/600519.SS",
    ],
)
def test_ssrf_allows_public_targets(url: str) -> None:
    assert url_block_reason(url) is None


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "gopher://x/"])
def test_ssrf_rejects_non_http_schemes(url: str) -> None:
    assert url_block_reason(url) is not None


def test_ssrf_rejects_empty_url() -> None:
    assert url_block_reason("") is not None


def test_ssrf_dns_recheck_blocks_host_resolving_to_private_ip(monkeypatch) -> None:
    def _fake(host, *args, **kwargs):
        assert host == "evil.example.com"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)
    reason = asyncio.run(resolve_block_reason("https://evil.example.com/x"))
    assert reason is not None and "10.1.2.3" in reason


def test_ssrf_dns_recheck_allows_public_ip(monkeypatch) -> None:
    def _fake(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)
    assert asyncio.run(resolve_block_reason("https://example.com/x")) is None


def test_ssrf_proxy_fake_ip_range_is_not_treated_as_private(monkeypatch) -> None:
    """Clash/TUN 把公网域名解析成 198.18.x：拒掉等于全平台出网瘫痪。"""

    def _fake(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.2.242", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)
    assert asyncio.run(resolve_block_reason("https://www.sse.com.cn/x")) is None


def test_ssrf_unresolvable_host_is_rejected(monkeypatch) -> None:
    def _fake(host, *args, **kwargs):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(socket, "getaddrinfo", _fake)
    assert asyncio.run(resolve_block_reason("https://nx.example.com/x")) is not None


# ---------------------------------------------------------------- ACP 权限闸


def test_web_denied_when_gate_closed_and_local_tools_still_allowed() -> None:
    params = {
        "toolCall": _call("WebFetch", "fetch", {"url": "https://www.sse.com.cn"}),
        "options": _options("reject_once", "allow_once"),
    }
    assert tool_allowed(_call("WebSearch", "search"), allow_web=False) is False
    assert permission_outcome(
        params, cli="claude", permission_mode="default", allow_web=False
    ) == {"outcome": {"outcome": "selected", "optionId": "opt-reject_once"}}
    # 本地工具不受 web 闸影响
    assert tool_allowed(_call("Bash", "execute"), allow_web=False) is True


def test_web_allowed_when_gate_open() -> None:
    params = {
        "toolCall": _call("WebSearch", "search"),
        "options": _options("reject_once", "allow_once"),
    }
    assert permission_outcome(
        params, cli="claude", permission_mode="default", allow_web=True
    ) == {"outcome": {"outcome": "selected", "optionId": "opt-allow_once"}}


def test_mcp_tools_are_never_web_gated() -> None:
    assert tool_allowed(_call("mcp__ashare-arena__quote_get"), allow_web=False) is True


def test_web_url_missing_is_rejected_when_gate_open() -> None:
    call = _call("WebFetch", "fetch", {})
    assert asyncio.run(web_call_block_reason(call, allow_web=True)) == MISSING_WEB_URL_REASON


def test_web_block_reason_reports_ssrf_and_gate(monkeypatch) -> None:
    call = _call("WebFetch", "fetch", {"url": "http://127.0.0.1:8700/x"})
    assert asyncio.run(web_call_block_reason(call, allow_web=False)) == WEB_DISABLED_HINT
    reason = asyncio.run(web_call_block_reason(call, allow_web=True))
    assert reason.startswith("WebFetch 目标被拒绝")


def test_web_block_reason_allows_public_target(monkeypatch) -> None:
    def _fake(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)
    call = _call("WebFetch", "fetch", {"url": "https://www.sse.com.cn/x"})
    assert asyncio.run(web_call_block_reason(call, allow_web=True)) == ""


def test_non_web_calls_have_no_web_reason() -> None:
    assert asyncio.run(web_call_block_reason(_call("Read", "read"), allow_web=False)) == ""


# ---------------------------------------------------------------- CLI 参数


def test_claude_disallowed_tools_adds_web_only_when_gate_closed() -> None:
    assert disallowed_claude_tools(trim_tools=False, allow_web=False) == (
        "WebSearch",
        "WebFetch",
    )
    assert disallowed_claude_tools(trim_tools=False, allow_web=True) == ()
    assert disallowed_claude_tools(trim_tools=True, allow_web=True) == CHAT_DISALLOWED_TOOLS
    # 本地工具整批裁掉时 web 本来就在里面，不重复
    assert disallowed_claude_tools(trim_tools=True, allow_web=False) == CHAT_DISALLOWED_TOOLS


def test_claude_session_args_denies_web_but_keeps_bash() -> None:
    args = claude_session_args(
        python="py.exe",
        backend_dir="/backend",
        base_url="http://arena",
        api_key="zt_x",
        session_id="wake:1",
        trim_tools=False,
        allow_web=False,
    )
    assert "--disallowedTools" in args
    disallowed = args[args.index("--disallowedTools") + 1 :]
    assert set(disallowed) == {"WebSearch", "WebFetch"}
    assert "Bash" not in args

    open_args = claude_session_args(
        python="py.exe",
        backend_dir="/backend",
        base_url="http://arena",
        api_key="zt_x",
        session_id="wake:1",
        trim_tools=False,
        allow_web=True,
    )
    assert "--disallowedTools" not in open_args


def test_codex_web_args_default_disabled_and_keep_stdin_dash() -> None:
    assert codex_command(("codex", "exec", "--json", "-"), allow_web=False) == (
        "codex",
        "exec",
        "--json",
        "-c",
        'tools.web_search="disabled"',
        "-",
    )
    assert codex_command(("codex", "exec", "--json", "-"), allow_web=True)[-2] == (
        'tools.web_search="cached"'
    )
    resume = codex_command(
        ("codex", "exec", "resume", "--json", "sid-1", "-"), allow_web=True
    )
    assert resume[-1] == "-" and resume[-2] == 'tools.web_search="cached"'


def test_wake_context_defaults_to_web_closed() -> None:
    assert WakeContext(agent_id=1, agent_name="a", session_id="s").allow_web is False


# ---------------------------------------------------------------- 审计提取与脱敏


def test_web_egress_calls_extract_redact_and_dedupe() -> None:
    events = [
        (
            "tool_call",
            {
                "call_id": "c1",
                "name": "WebFetch",
                "status": "pending",
                "input": {"url": "https://api.example.com/v1?api_key=SECRET&q=600519"},
            },
            "c1",
        ),
        ("tool_call", {"call_id": "c1", "name": "WebFetch", "status": "ok"}, "c1"),
        (
            "tool_call",
            {
                "call_id": "c2",
                "name": "WebSearch",
                "status": "ok",
                "input": {"query": "贵州茅台 token=abc123 最新公告"},
            },
            "c2",
        ),
        ("tool_call", {"call_id": "c3", "name": "Bash", "kind": "exec"}, "c3"),
        ("tool_result", {"call_id": "c1", "content": "..."}, "c1"),
    ]
    calls = web_egress_calls(events)
    assert [call["call_id"] for call in calls] == ["c1", "c2"]
    fetch, search = calls
    assert fetch["action"] == "agent.web.fetch"
    assert fetch["status"] == "ok" and fetch["result"] == "success"
    assert "SECRET" not in fetch["target"] and "600519" in fetch["target"]
    assert search["action"] == "agent.web.search"
    assert "abc123" not in search["target"] and "贵州茅台" in search["target"]


def test_web_egress_calls_ignores_non_tool_call_frames_and_empty_batches() -> None:
    assert web_egress_calls([]) == []
    assert web_egress_calls([("delta", {"name": "WebFetch"}, "d1")]) == []


def test_egress_failure_status_maps_to_failed_result() -> None:
    calls = web_egress_calls(
        [("tool_call", {"call_id": "c9", "name": "WebFetch", "status": "error"}, "c9")]
    )
    assert calls[0]["result"] == "failed"


def test_redact_url_masks_query_secrets_and_userinfo() -> None:
    url = "https://user:pw@api.example.com/v1?access_token=t0&symbol=600519#frag"
    masked = redact_url(url)
    assert "t0" not in masked and "pw" not in masked
    assert "symbol=600519" in masked and "#frag" in masked


def test_redact_text_masks_key_value_pairs() -> None:
    assert "s3cr3t" not in redact_text("query=研报 api_key=s3cr3t 茅台")
    assert "password=***" in redact_text("password=hunter2")


def test_egress_target_prefers_url_then_query() -> None:
    assert egress_target({"url": "https://e.com/x?token=zz"}) == "https://e.com/x?token=***"
    assert egress_target({"query": "secret=zz 公告"}) == "secret=*** 公告"
    assert egress_target({"nothing": 1}) == ""


def test_is_web_tool_name_normalizes_prefixes() -> None:
    assert is_web_tool_name("WebFetch") is True
    assert is_web_tool_name("claude.WebSearch") is True
    assert is_web_tool_name("Bash") is False
