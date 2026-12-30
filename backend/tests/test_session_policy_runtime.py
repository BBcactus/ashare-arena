"""daemon 轮次边界执行会话策略（#362 定稿 §2.8）：跨日复用 / 每日重建 / 空闲重建。

这些用例走真实 `_run_session` 路径，但 ACP 进程用假传输，时间由种子记录的
`ended_at` 控制，不碰真实 listener、真实会话或共享库。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    encode_record,
    session_key,
    workdir_key,
)
from tests.listener_uuid_fixtures import AGENT_7
from tests.test_acp_session_reuse import (
    _ITEM,
    ReuseClient,
    _daemon,
    _fake_acp,
    _rebuild_key,
    _result,
)


class PolicyClient(ReuseClient):
    """在 ReuseClient 上补一份固定会话策略；其余行为保持真实。"""

    def __init__(self, sessions: dict[str, str], policy: dict[str, Any], *, enabled: bool = True) -> None:
        super().__init__(sessions)
        self.policy = dict(policy)
        self.policy_enabled = enabled

    async def session_policy(self) -> dict[str, Any]:
        return {
            "policy": dict(self.policy),
            "effective": {"reuse_enabled": self.policy_enabled},
        }


def _client(tmp_path: Path, policy: dict[str, Any], *, ended_at: float, **over: Any) -> PolicyClient:
    record = SessionRecord(
        session_id="sess-old",
        workdir=workdir_key(tmp_path / f"agent-{AGENT_7}"),
        ended_at=ended_at,
        stop_reason="end_turn",
        rebuild_key=_rebuild_key(),
        **over,
    )
    return PolicyClient({session_key("claude"): encode_record(record)}, policy)


async def test_continuous_policy_reuses_across_days_and_refreshes_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """默认 continuous：跨北京自然日也不换会话，但下一轮必须显式声明事实过期。"""
    from app.agent.listener import daemon as listener_mod

    now = time.time()
    client = _client(tmp_path, {}, ended_at=now - 2 * 86400, turns=4, total_tokens=1000)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(reused=True, session_id="sess-old", tokens=3)]),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "acted"
    assert calls[0]["resume_session_id"] == "sess-old"
    assert "跨日刷新" in calls[0]["prompt"]
    assert "as_of" in calls[0]["prompt"]
    # 没有真的换会话，就不该上报「换会话原因」
    assert client.switch_reports == []


async def test_daily_policy_rebuilds_across_day_and_reports_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _client(
        tmp_path, {"mode": "daily"}, ended_at=time.time() - 2 * 86400, turns=4
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(tokens=3)]),
    )

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == ""
    assert "交接卡（上一会话已切换，你是接手的新会话）" in calls[0]["prompt"]
    assert "每日重建" in calls[0]["prompt"]
    assert client.switch_reports
    assert "北京自然日" in client.switch_reports[-1]["reason"]
    assert client.switch_reports[-1]["mode"] == "daily"


async def test_daily_policy_keeps_session_within_same_beijing_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """daily 不是「每轮重建」：同一天内仍复用，只是跨日才换。"""
    from app.agent.listener import daemon as listener_mod

    client = _client(tmp_path, {"mode": "daily"}, ended_at=time.time() - 60, turns=4)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(reused=True, session_id="sess-old", tokens=3)]),
    )

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == "sess-old"
    assert "交接卡（上一会话已切换，你是接手的新会话）" not in calls[0]["prompt"]
    assert client.switch_reports == []


async def test_idle_policy_rebuilds_only_after_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.listener import daemon as listener_mod

    client = _client(
        tmp_path,
        {"mode": "idle", "idle_minutes": 30},
        ended_at=time.time() - 31 * 60,
        turns=4,
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(tokens=3)]),
    )

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == ""
    assert client.switch_reports and "空闲后重建" in client.switch_reports[-1]["reason"]


async def test_rotate_request_is_consumed_on_current_line_after_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """agent 请求轮换：换会话成功后按当前会话线消费，重复投递不会下一轮再切。"""
    from app.agent.listener import daemon as listener_mod

    client = _client(
        tmp_path,
        {},
        ended_at=time.time() - 60,
        turns=2,
        rotate_requested_at=time.time() - 5,
        rotate_reason="换话题",
        rotate_request_id="req-1",
    )
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(tokens=3)]),
    )

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == ""
    assert client.consumed_rotates == [
        {"request_id": "req-1", "requested_at": client.consumed_rotates[0]["requested_at"], "line": ""}
    ]
    assert client.switch_reports and "agent 请求" in client.switch_reports[-1]["reason"]


async def test_recover_failure_is_visible_and_not_faked_as_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复用判定通过但 session/load 失败：显式 reuse_failed，不自动新建、不谎报换会话。"""
    from app.agent.listener import daemon as listener_mod

    client = _client(tmp_path, {}, ended_at=time.time() - 60, turns=2)
    before = client.sessions[session_key("claude")]
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(
                    exit_code=1,
                    session_id="",
                    error_code="reuse_failed",
                    stderr=(
                        "上一轮 ACP 会话 sess-old 恢复失败（session/load）："
                        "session/load 失败：no such session；本轮未启动新会话，"
                        "请显式开始新会话后再发消息"
                    ),
                )
            ],
        ),
    )

    outcome = await listener._run_session(_ITEM)

    assert outcome is not None and outcome.outcome == "blocked"
    assert len(calls) == 1
    assert calls[0]["resume_session_id"] == "sess-old"
    # 失败原因由 daemon 的 error 事件明确透出，旧记录逐字节保留，且不谎报已换会话
    errors = [e["payload"] for _, e in client.batches if e["kind"] == "error"]
    assert errors and errors[-1]["code"] == "reuse_failed"
    assert "本轮未启动新会话" in errors[-1]["message"]
    assert "请显式开始新会话后再发消息" in errors[-1]["message"]
    assert client.session_writes == []
    assert client.sessions[session_key("claude")] == before
    assert client.switch_reports == []
    assert not any(
        "已新开本轮会话" in str(e.get("payload", {}).get("message", ""))
        for _, e in client.batches
    )


async def test_two_turns_pass_the_same_provider_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续两轮真实走 daemon→transport 参数：第二轮拿到的就是第一轮存下的 provider id。"""
    from app.agent.listener import daemon as listener_mod

    client = _client(tmp_path, {}, ended_at=time.time() - 60, turns=2)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(reused=True, session_id="sess-old", tokens=5),
                _result(reused=True, session_id="sess-old", tokens=6),
            ],
        ),
    )

    await listener._run_session(_ITEM)
    await listener._run_session(_ITEM)

    assert [call["resume_session_id"] for call in calls] == ["sess-old", "sess-old"]
    assert all("## 本轮生效配置" in call["prompt"] for call in calls)
    assert all("## 本轮生效配置" in call["resume_prompt"] for call in calls)


async def test_soft_config_change_takes_effect_next_resume_without_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """软配置连续修改不重建会话；下一轮 resume 带最终有效值，旧 brief 不再进 prompt。"""
    from app.agent.listener import daemon as listener_mod
    from app.agent.listener.prompt import EventDelta
    from tests.test_listener import _ctx

    client = _client(tmp_path, {}, ended_at=time.time() - 60, turns=2)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)
    contexts = [
        _ctx(
            agent_name="阿武",
            brief={"persona": "旧人设：只做主板"},
            style="旧风格",
            subscriptions={"on": ["market.limit_up"], "where": {"board": "main"}, "priority": 2},
        ),
        _ctx(
            agent_name="阿武（新显示名）",
            brief={"persona": "最终人设：只做龙头"},
            style="最终风格：低频",
            subscriptions={"on": ["market.limit_up", "news.flash"], "where": {"board": "all"}, "priority": 1},
        ),
    ]

    async def fake_context(item):
        return (
            contexts.pop(0),
            EventDelta(window=1, new=1, since_last_wake=True),
            _rebuild_key(),
        )

    monkeypatch.setattr(listener, "_context", fake_context)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(
            calls,
            [
                _result(reused=True, session_id="sess-old", tokens=5),
                _result(reused=True, session_id="sess-old", tokens=6),
            ],
        ),
    )

    await listener._run_session(_ITEM)
    await listener._run_session(_ITEM)

    assert [call["resume_session_id"] for call in calls] == ["sess-old", "sess-old"]
    # 旧 role.brief/style 已降级为工作区种子，两轮 resume 都不再渲染。
    for call in calls:
        assert "旧人设" not in call["resume_prompt"]
        assert "最终人设" not in call["resume_prompt"]
        assert "最终风格" not in call["resume_prompt"]
    assert "阿武（新显示名）" not in calls[0]["resume_prompt"]
    assert "`news.flash`" in calls[1]["resume_prompt"]
    assert "阿武（新显示名）" in calls[1]["resume_prompt"]


async def test_hard_permission_change_rebuilds_even_with_continuous_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """硬字段（重建键）变化必须立即换会话，不能被 continuous 的软配置路径兜住。"""
    from app.agent.listener import daemon as listener_mod
    from app.agent.listener.prompt import EventDelta
    from tests.test_listener import _ctx

    client = _client(tmp_path, {}, ended_at=time.time() - 60, turns=2)
    listener = _daemon(monkeypatch, listener_mod, client, tmp_path)

    async def fake_context(item):
        return (
            _ctx(role_kind="research", trading_enabled=False, capabilities=()),
            EventDelta(window=1, new=1, since_last_wake=True),
            "rk:permission-changed",
        )

    monkeypatch.setattr(listener, "_context", fake_context)
    calls: list[dict] = []
    monkeypatch.setattr(
        listener_mod,
        "run_acp_streaming",
        _fake_acp(calls, [_result(tokens=3)]),
    )

    await listener._run_session(_ITEM)

    assert calls[0]["resume_session_id"] == ""
    assert "配置需要重建会话" in client.switch_reports[-1]["reason"]
