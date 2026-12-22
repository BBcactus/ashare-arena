"""item 111 / S3：深度运行档位——超时由平台下发、超时续跑最多 1 次、cancel 优先。

三条不变式：

1. 超时由**平台按角色**下发，执行端不自己拍：研究档 1200s 不被 900s 腰斩，
   交易档 900s 也不会被研究档位顺带放宽（老服务端不回字段时回落 `--run-timeout`）。
2. 超时记 `partial`（不是 blocked）+ 断点，**最多续 1 次**；没有 CLI 会话号不续
   （等于从头再来，不算续跑）。
3. 用户 cancel 优先：已取消的轮次不再续跑，断点也不留。

不连库：`run_cli_streaming` 与 `_context` 都换成本地假实现，只验 listener 的调度逻辑。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.agent.listener import daemon as daemon_mod
from app.agent.listener.daemon import Listener, ListenerConfig, claim_tier
from app.agent.listener.prompt import EventDelta, WakeContext
from app.agent.listener.runner import RunResult
from app.agent.listener.usage import TokenUsage
from tests.listener_uuid_fixtures import AGENT_7


class FakeClient:
    """只实现 `_run_session` 用到的几个方法（其余调用都保持无副作用）。"""

    def __init__(self) -> None:
        self.done_outcome = ""
        self.done_summary = ""
        self.done_token_used = 0
        self.session_id = ""
        self.session_writes: list[str] = []
        #: turn 事件流（batch_id, event）：断言 partial / done / error 用
        self.batches: list[tuple[str, dict]] = []
        #: 平台上用户点了「中断」（`turn_cancel_requested` 的返回值）
        self.cancel_requested = False
        self.switch_reports: list[dict[str, str]] = []
        self.consumed_rotates: list[dict[str, Any]] = []

    async def turn_state(self, batch_id: str) -> dict[str, bool]:
        return {"cancelled": False, "finished": False}

    async def turn_cancel_requested(self, batch_id: str) -> bool:
        return self.cancel_requested

    async def turn_events(self, batch_id: str, events: list[dict]) -> dict:
        for event in events:
            self.batches.append((batch_id, event))
        return {"count": len(events)}

    def kinds(self) -> list[str]:
        return [event["kind"] for _, event in self.batches]

    async def start_message(self, content: str) -> None:
        return None

    async def say(self, content: str) -> None:
        return None

    async def chunk(self, message_id: Any, delta: str) -> None:
        return None

    async def finish_message(self, message_id: Any) -> None:
        return None

    async def chat_messages(self, limit: int = 8) -> list[dict[str, Any]]:
        return []

    async def report_session_switch(
        self,
        *,
        reason: str,
        mode: str = "",
        transport: str = "",
        session_id: str = "",
    ) -> None:
        self.switch_reports.append(
            {
                "reason": reason,
                "mode": mode,
                "transport": transport,
                "session_id": session_id,
            }
        )

    async def consume_session_rotate(
        self, *, request_id: str = "", requested_at: float = 0.0, line: str = ""
    ) -> dict[str, Any]:
        self.consumed_rotates.append(
            {"request_id": request_id, "requested_at": requested_at, "line": line}
        )
        return {"consumed": True}

    async def cli_session(self, cli: str) -> str:
        return self.session_id

    async def set_cli_session(
        self, cli: str, session_id: str, *, batch_id: str = ""
    ) -> None:
        self.session_batch_id = batch_id
        self.session_id = session_id
        self.session_writes.append(session_id)

    async def done(
        self,
        *,
        session_id: str,
        outcome: str,
        summary: str,
        next_at: str | None = None,
        token_used: int = 0,
        usage: dict | None = None,
        run_id: int | None = None,
        expected_run_id: int | None = None,
        attempt_executed: bool = True,
        failed: bool = False,
        failure_code: str = "",
        prompt_submitted: bool = False,
    ) -> None:
        self.done_outcome = outcome
        self.done_summary = summary
        self.done_token_used = token_used
        self.done_failed = failed
        self.done_failure_code = failure_code
        self.done_prompt_submitted = prompt_submitted
        self.done_attempt_executed = attempt_executed


def _ctx(**kwargs) -> WakeContext:
    base = {
        "agent_id": AGENT_7,
        "agent_name": "阿武",
        "session_id": "wake:120",
        "origin": "market:limit_up",
        "access": "held",
        "event_type": "market.limit_up",
        "event_payload": {},
        "mandate": {},
        "now_text": "2026-11-24 10:30:00",
    }
    base.update(kwargs)
    return WakeContext(**base)


def _timed_out(session_id: str = "cli-s1", **kwargs: Any) -> RunResult:
    return RunResult(
        exit_code=-9,
        stdout="前 20 分钟的分析",
        stderr="",
        duration_s=1200.0,
        timed_out=True,
        session_id=session_id,
        **kwargs,
    )


def _listener(
    tmp_path: Path,
    client: FakeClient | None = None,
    *,
    non_chat_soft_timeout: float = 0.0,
) -> Listener:
    listener = Listener(
        ListenerConfig(
            agent_id=AGENT_7,
            cli="claude",
            workdir=tmp_path,
            non_chat_soft_timeout=non_chat_soft_timeout,
        )
    )
    listener.client = client or FakeClient()
    return listener


def _run_dir(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "agent-d51d9b8e-4a3b-4733-9f2c-000000000007" / "runs" / session_id.replace(":", "-")


async def _patch_context(monkeypatch: Any, listener: Listener) -> None:
    async def fake_context(item: dict[str, Any]):
        return (
            _ctx(),
            EventDelta(window=2, new=2, since_last_wake=True),
            "rk:profile-test",
        )

    monkeypatch.setattr(listener, "_context", fake_context)


def test_claim_tier_comes_from_platform_and_falls_back() -> None:
    assert daemon_mod.MAX_TIMEOUT_RESUMES == 1
    # 研究档：20 分钟任务不该被 900s 腰斩
    assert claim_tier({"run_timeout_seconds": 1200, "resume_limit": 1}, 900) == (
        1200.0,
        1,
        False,
    )
    # 老服务端 / 没角色：回落 listener 自己的 --run-timeout，且不续跑
    assert claim_tier({}, 900) == (900.0, 0, False)
    # 脏值回落而不是炸掉
    assert claim_tier({"run_timeout_seconds": "abc"}, 900) == (900.0, 0, False)
    assert claim_tier({"run_timeout_seconds": -5}, 900) == (900.0, 0, False)
    # 续跑次数由平台夹死：多给的按 1 次算
    assert claim_tier({"resume_limit": 99}, 900)[1] == 1
    assert claim_tier({"resume_limit": -1}, 900)[1] == 0


async def test_run_session_uses_claim_timeout_for_research(
    tmp_path: Path, monkeypatch
) -> None:
    """研究档 1200s 原样传进 CLI（能跑满 20 分钟不被腰斩）。"""
    seen: list[float] = []

    async def fake_run(preset, prompt, *, timeout=0, **kwargs):
        seen.append(timeout)
        return RunResult(exit_code=0, stdout="研究结论", stderr="", duration_s=timeout - 1)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:120",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 1,
        }
    )

    assert seen == [1200]
    assert listener.client.done_outcome == "acted"


async def test_run_session_keeps_900s_for_trading(
    tmp_path: Path, monkeypatch
) -> None:
    """交易档：没下发档位 / 下发 900 时，执行端仍是 900，不被研究档位带跑。"""
    seen: list[float] = []

    async def fake_run(preset, prompt, *, timeout=0, **kwargs):
        seen.append(timeout)
        return RunResult(exit_code=0, stdout="盯盘", stderr="", duration_s=1.0)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:121",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 900,
            "resume_limit": 0,
        }
    )
    await listener._run_session(
        {"session_id": "wake:122", "agent_id": AGENT_7, "event_payload": {}}
    )

    assert seen == [900, 900]


async def test_run_session_timeout_then_resume_finishes(
    tmp_path: Path, monkeypatch
) -> None:
    """超时 → 带会话号续 1 次 → 第二次跑完：结局 acted，摘要里留下「续跑过」。"""
    calls: list[str | None] = []

    async def fake_run(preset, prompt, *, timeout=0, command=None, **kwargs):
        resumed = bool(command) and "--resume" in command
        calls.append(command[command.index("--resume") + 1] if resumed else None)
        if len(calls) == 1:
            return _timed_out()
        return RunResult(
            exit_code=0, stdout="续跑完成", stderr="", duration_s=30.0, session_id="cli-s1"
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:123",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 1,
        }
    )

    # 第一轮全量 prompt，第二轮带 --resume 接着跑
    assert calls == [None, "cli-s1"]
    assert listener.client.done_outcome == "acted"
    assert "续跑 1 次" in listener.client.done_summary
    # 跑完了就不该再留断点（下一次是新的一轮，不是「接着跑」）
    assert daemon_mod.read_checkpoint(_run_dir(tmp_path, "wake:123")) == {}


async def test_run_session_timeout_resumes_at_most_once(
    tmp_path: Path, monkeypatch
) -> None:
    """两轮都超时：平台给 5 次也只续 1 次（2 次调用），结局 partial + 断点在盘上。"""
    calls: list[int] = []

    async def fake_run(preset, prompt, *, timeout=0, **kwargs):
        calls.append(1)
        return _timed_out()

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:124",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 5,
        }
    )

    assert len(calls) == 2
    assert listener.client.done_outcome == "partial"
    assert "超时" in listener.client.done_summary
    checkpoint = daemon_mod.read_checkpoint(_run_dir(tmp_path, "wake:124"))
    assert checkpoint["resumes"] == 1
    assert checkpoint["session_id"] == "cli-s1"

    # 同一 session 再被重投一次（at-least-once）：断点里记着已续 1 次 → 一次都不再续
    calls.clear()
    await listener._run_session(
        {
            "session_id": "wake:124",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 5,
        }
    )
    assert len(calls) == 1


async def test_run_session_cancel_wins_over_resume(
    tmp_path: Path, monkeypatch
) -> None:
    """cancel 即时生效：已取消的轮次不续跑，也不留断点。"""
    calls: list[int] = []

    async def fake_run(preset, prompt, *, timeout=0, **kwargs):
        calls.append(1)
        return _timed_out(cancelled=True)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:125",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 1,
        }
    )

    assert calls == [1]
    assert listener.client.done_outcome == "blocked"
    assert daemon_mod.read_checkpoint(_run_dir(tmp_path, "wake:125")) == {}


async def test_heartbeat_reports_live_tokens(tmp_path: Path, monkeypatch) -> None:
    """心跳带上当前 run 的累计 token，且只增不减。"""
    usages = [
        TokenUsage(input=120, output=30, measured=True, source="claude-result"),
        TokenUsage(input=900, output=80, measured=True, source="claude-result"),
    ]

    async def fake_run(preset, prompt, *, on_usage=None, **kwargs):
        for usage in usages:
            await on_usage(usage)
        return RunResult(exit_code=0, stdout="ok", stderr="", duration_s=1.0)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_context(monkeypatch, listener)

    listener._active_runs[55] = 0.0
    try:
        await listener._run_session(
            {"session_id": "wake:126", "agent_id": AGENT_7, "run_id": 55, "event_payload": {}}
        )
        # 心跳报的是「在跑的 run + 它的进度 token」（run_id 由 _drain 在收尾时摘掉）
        assert listener._heartbeat_args() == ([55], {55: 980})
    finally:
        listener._active_runs.pop(55, None)
        listener._active_tokens.pop(55, None)


def test_no_separate_chat_timeout_default() -> None:
    """对话轮不许再有独立超时默认值（owner 2026-11-30 删掉的 240s 一刀切）。

    曾经 `runner.CHAT_RUN_TIMEOUT_SECONDS`（env `ARENA_CHAT_RUN_TIMEOUT`，默认 240）只在
    `human:*` 轮生效，把平台按角色下发的 900s/3600s 压回 240s，长任务跑到 247s 被杀。
    这里钉住「那个常量不存在」，回归时会直接红。
    """
    from app.agent.listener import runner

    assert not hasattr(runner, "CHAT_RUN_TIMEOUT_SECONDS")
    assert not hasattr(daemon_mod, "CHAT_RUN_TIMEOUT_SECONDS")


def test_claim_timeout_source_is_reported() -> None:
    """超时值只有一个来源链：平台字段优先，缺/脏值才回落 `--run-timeout`。"""
    assert daemon_mod.claim_timeout_of({"run_timeout_seconds": 1200}, 900) == (
        1200.0,
        "platform:run_timeout_seconds",
    )
    assert daemon_mod.claim_timeout_of({}, 900) == (900.0, "config:--run-timeout")
    for dirty in ("abc", 0, -1, None):
        timeout, source = daemon_mod.claim_timeout_of({"run_timeout_seconds": dirty}, 900)
        assert timeout == 900.0
        assert source.startswith("config:--run-timeout")


async def _patch_chat_context(monkeypatch, listener) -> None:
    """把上下文换成 `origin=human:*`（对话轮）。"""

    async def chat_context(item: dict[str, Any]):
        return (
            _ctx(origin="human:directive", access="full"),
            EventDelta(window=2, new=2, since_last_wake=True),
            "rk:chat-test",
        )

    monkeypatch.setattr(listener, "_context", chat_context)


async def test_chat_timeout_uses_the_same_timeout_and_resumes(
    tmp_path: Path, monkeypatch
) -> None:
    """对话轮与唤醒轮同源：拿平台档位的 1200s，超时后照样带断点续跑一次。"""
    timeouts: list[float] = []
    calls: list[str | None] = []

    async def fake_run(preset, prompt, *, timeout=0, command=None, on_line=None, **kwargs):
        timeouts.append(timeout)
        resumed = bool(command) and "--resume" in command
        calls.append(command[command.index("--resume") + 1] if resumed else None)
        if len(calls) == 1:
            return RunResult(
                exit_code=-9,
                stdout="",
                stderr="",
                duration_s=timeout,
                timed_out=True,
                session_id="cli-s1",
            )
        return RunResult(exit_code=0, stdout="续跑完成", stderr="", duration_s=30.0, session_id="cli-s1")

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:130",
            "agent_id": AGENT_7,
            "event_payload": {},
            "run_timeout_seconds": 1200,  # 平台按角色下发；对话轮不再压回 240s
            "resume_limit": 1,
        }
    )

    assert timeouts == [1200, 1200]  # 两段都用平台档位，不是 240
    assert calls == [None, "cli-s1"]  # 第二次带 --resume 接着断点跑
    assert listener.client.done_outcome == "acted"
    assert "续跑 1 次" in listener.client.done_summary
    assert daemon_mod.read_checkpoint(_run_dir(tmp_path, "wake:130")) == {}


async def test_chat_timeout_falls_back_to_config_timeout(tmp_path: Path, monkeypatch) -> None:
    """平台没下发时对话轮回落 `--run-timeout`（仍是同一个配置，不是第二套 env）。"""
    timeouts: list[float] = []

    async def fake_run(preset, prompt, *, timeout=0, **kwargs):
        timeouts.append(timeout)
        return RunResult(exit_code=-9, stdout="", stderr="", duration_s=timeout, timed_out=True)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    listener.config.run_timeout = 777.0
    await _patch_chat_context(monkeypatch, listener)

    await listener._run_session(
        {"session_id": "wake:131", "agent_id": AGENT_7, "event_payload": {}}
    )

    assert timeouts == [777]


async def test_chat_timeout_persists_partial_output(tmp_path: Path, monkeypatch) -> None:
    """超时不再整段丢弃：已产出的正文按 `done` + partial 落库（带中断标记）。"""
    produced = "半截复盘：涨停池 28 只，主线在算力"

    async def fake_run(preset, prompt, *, timeout=0, on_line=None, **kwargs):
        if on_line is not None:
            await on_line(produced)
        return RunResult(
            exit_code=-9,
            stdout="",
            stderr="",
            duration_s=timeout,
            timed_out=True,
            session_id="cli-s1",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:132",
            "agent_id": AGENT_7,
            "batch_id": "turn-c1",
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 0,  # 没有续跑额度：这一轮到此为止
        }
    )

    kinds = listener.client.kinds()
    assert "error" not in kinds  # 不是 blocked 全丢
    assert kinds[-1] == "done"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["text"] == produced
    assert payload["partial"] is True
    assert payload["timed_out"] is True
    assert listener.client.done_outcome == "partial"
    checkpoint = daemon_mod.read_checkpoint(_run_dir(tmp_path, "wake:132"))
    assert checkpoint["resumes"] == 0
    assert checkpoint["tail"]


async def test_chat_timeout_without_output_still_reports_error(
    tmp_path: Path, monkeypatch
) -> None:
    """一条正文都没吐（真挂住）时仍落 `error`：前端要有可重试的原因。"""

    async def fake_run(preset, prompt, *, timeout=0, **kwargs):
        return RunResult(exit_code=-9, stdout="", stderr="", duration_s=timeout, timed_out=True)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:133",
            "agent_id": AGENT_7,
            "batch_id": "turn-c2",
            "event_payload": {},
            "run_timeout_seconds": 1200,
            "resume_limit": 0,
        }
    )

    kinds = listener.client.kinds()
    assert kinds[-1] == "error"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["timed_out"] is True
    assert "1200s" in payload["message"]
    assert listener.client.done_outcome == "partial"


# -- 进程停止：SIGTERM / Ctrl+C / 控制台关闭（listener 侧） -------------------


async def test_listener_stop_persists_partial_output(
    tmp_path: Path, monkeypatch
) -> None:
    """被要求停止时不再整段丢：已产出的正文按 `done` + partial 落库。"""
    produced = "半截复盘：涨停池 28 只，主线在算力"

    async def fake_run(
        preset, prompt, *, timeout=0, on_line=None, cancel_check=None, **kwargs
    ):
        if on_line is not None:
            await on_line(produced)
        # stop 已经置位：runner 每秒问一次，拿到 True 就杀进程树
        assert cancel_check is not None
        assert await cancel_check() is True
        return RunResult(
            exit_code=-15, stdout="", stderr="", duration_s=3.0, cancelled=True
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)
    listener._stop.set()

    outcome = await listener._run_session(
        {
            "session_id": "wake:140",
            "agent_id": AGENT_7,
            "batch_id": "turn-s1",
            "event_payload": {},
        }
    )

    assert outcome is not None and outcome.outcome == "partial"
    kinds = listener.client.kinds()
    assert "error" not in kinds  # 不是「已中断（用户取消）」那条 error
    assert kinds[-1] == "done"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["text"] == produced
    assert payload["partial"] is True
    assert payload["stopped"] is True
    assert "timed_out" not in payload  # 停止不是超时，前端文案不能混
    assert listener.client.done_outcome == "partial"
    assert "listener 停止" in listener.client.done_summary
    # 这一轮已经收尾，不留断点（下次是新的一轮，不是接着跑）
    assert daemon_mod.read_checkpoint(_run_dir(tmp_path, "wake:140")) == {}


async def test_listener_stop_without_output_reports_error_not_empty_partial(
    tmp_path: Path, monkeypatch
) -> None:
    """一句正文都没有：不写空 partial（会挡掉重投），落 error 说清是被停的。"""

    async def fake_run(preset, prompt, *, cancel_check=None, **kwargs):
        assert cancel_check is not None
        assert await cancel_check() is True
        return RunResult(
            exit_code=-15, stdout="", stderr="", duration_s=1.0, cancelled=True
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)
    listener._stop.set()

    await listener._run_session(
        {
            "session_id": "wake:141",
            "agent_id": AGENT_7,
            "batch_id": "turn-s2",
            "event_payload": {},
        }
    )

    kinds = listener.client.kinds()
    assert "done" not in kinds  # 没有空 partial
    assert kinds[-1] == "error"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["stopped"] is True
    assert "listener 停止" in payload["message"]
    assert listener.client.done_outcome == "partial"


async def test_user_cancel_still_reports_cancelled_error(
    tmp_path: Path, monkeypatch
) -> None:
    """平台上的用户取消不受影响：仍是「已中断（用户取消）」，不标 partial。"""

    async def fake_run(preset, prompt, *, cancel_check=None, **kwargs):
        assert cancel_check is not None
        assert await cancel_check() is True
        return RunResult(
            exit_code=-9, stdout="", stderr="", duration_s=2.0, cancelled=True
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    listener.client.cancel_requested = True
    await _patch_chat_context(monkeypatch, listener)

    await listener._run_session(
        {
            "session_id": "wake:142",
            "agent_id": AGENT_7,
            "batch_id": "turn-s3",
            "event_payload": {},
        }
    )

    kinds = listener.client.kinds()
    assert kinds[-1] == "error"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["cancelled"] is True
    assert "stopped" not in payload
    assert listener.client.done_outcome == "blocked"


async def test_cancelled_task_finalises_produced_text_as_partial(
    tmp_path: Path, monkeypatch
) -> None:
    """任务直接被取消（Ctrl+C / asyncio.run 收尾）：`_finalize_stopped_turn` 兜底落 partial。"""
    import asyncio

    import pytest

    produced = "半截：主线在算力"
    started = asyncio.Event()

    async def fake_run(preset, prompt, *, on_line=None, **kwargs):
        if on_line is not None:
            await on_line(produced)
        started.set()
        await asyncio.sleep(3600)  # 挂住，等外面 cancel

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)

    task = asyncio.create_task(
        listener._run_session(
            {
                "session_id": "wake:143",
                "agent_id": AGENT_7,
                "batch_id": "turn-s4",
                "event_payload": {},
            }
        )
    )
    await asyncio.wait_for(started.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    kinds = listener.client.kinds()
    assert kinds[-1] == "done"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["text"] == produced
    assert payload["partial"] is True
    assert payload["stopped"] is True


async def test_pending_outbox_terminal_blocks_rerun(tmp_path: Path, monkeypatch) -> None:
    """终态还压在本地 outbox（服务端没收到）：先补发，不重跑，不产生第二条回复。"""
    calls: list[int] = []

    async def fake_run(preset, prompt, **kwargs):
        calls.append(1)
        return RunResult(exit_code=0, stdout="重跑出来的第二份回答", stderr="", duration_s=1.0)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path)
    await _patch_chat_context(monkeypatch, listener)
    assert listener.outbox.enqueue(
        "turn-s5",
        kind="done",
        payload={"text": "上次已经答过"},
        source_event_id="run-1:done",
    )

    outcome = await listener._run_session(
        {
            "session_id": "wake:144",
            "agent_id": AGENT_7,
            "batch_id": "turn-s5",
            "event_payload": {},
        }
    )

    assert outcome is None  # 跳过本轮（和「已有终态」同一条路径）
    assert calls == []  # 没重跑 CLI
    assert listener.client.done_outcome == "blocked"
    assert listener.outbox.count() == 0  # 补发成功，本地队列清空
    kinds = listener.client.kinds()
    assert "done" in kinds  # 补发把终态送出去了（附带一条「补发完成」progress）
    dones = [e for _, e in listener.client.batches if e["kind"] == "done"]
    assert [e["payload"]["text"] for e in dones] == ["上次已经答过"]


async def test_non_chat_soft_timeout_persists_partial_output(
    tmp_path: Path, monkeypatch
) -> None:
    """非对话轮软收尾：到点请求退出（进程正常退出），已产出正文按 done + partial 落库。

    软超时不是硬杀：进程自己退出、`timed_out=False`，但对用户而言仍是「超时被收尾」，
    所以终态要带 `timed_out` 标记，正文不能整段丢。
    """
    produced = "半截复盘：已跑完 12 只票，还剩 8 只"

    async def fake_run(preset, prompt, *, timeout=0, soft_timeout=None, on_line=None, **kwargs):
        # 非对话轮（origin=market:limit_up）显式打开的 300s 软超时
        assert soft_timeout == 300.0
        if on_line is not None:
            await on_line(produced)
        return RunResult(
            exit_code=0,
            stdout=produced,
            stderr="",
            duration_s=300.5,
            timed_out=False,
            soft_timed_out=True,
            session_id="sid-soft",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
    listener = _listener(tmp_path, non_chat_soft_timeout=300.0)
    await _patch_context(monkeypatch, listener)  # origin=market:limit_up（非对话轮）

    outcome = await listener._run_session(
        {
            "session_id": "wake:145",
            "agent_id": AGENT_7,
            "batch_id": "turn-soft1",
            "event_payload": {},
        }
    )

    assert outcome is not None and outcome.outcome == "partial"
    kinds = listener.client.kinds()
    assert "error" not in kinds  # 软收尾不是失败
    assert kinds[-1] == "done"
    payload = listener.client.batches[-1][1]["payload"]
    assert payload["text"] == produced
    assert payload["partial"] is True
    assert payload["timed_out"] is True  # 对用户而言仍是「超时被收尾」
    assert payload["checkpoint"] is True  # 断点已存，下一轮可续跑
    assert listener.client.done_outcome == "partial"
    assert "软超时" in listener.client.done_summary
    assert produced in listener.client.done_summary
