"""Listener 单测：prompt 四段 / 无头唤起 / 单实例锁（不连库、不调模型）。"""
from __future__ import annotations

import sys
from pathlib import Path

from app.agent.listener.daemon import FileLock
from app.agent.listener.prompt import WakeContext, build_prompt
from app.agent.listener.runner import PRESETS, CliPreset, run_cli


def _ctx(**kwargs) -> WakeContext:
    base = {
        "agent_id": 7,
        "agent_name": "阿武",
        "session_id": "wake:12",
        "origin": "market:limit_up",
        "access": "held",
        "event_type": "market.limit_up",
        "event_payload": {"code": "600000"},
        "mandate": {"capital": "1000000", "max_position_pct": "0.2"},
        "now_text": "2026-11-20 10:30:00",
    }
    base.update(kwargs)
    return WakeContext(**base)


def test_prompt_has_four_sections_in_order() -> None:
    prompt = build_prompt(_ctx())

    marks = ["## 一、你是谁", "## 二、现在什么情况", "## 三、你能用什么工具", "## 四、上次你留了什么"]
    positions = [prompt.index(mark) for mark in marks]
    assert positions == sorted(positions)
    assert "阿武" in prompt
    assert "market.limit_up" in prompt
    assert "wake:12" in prompt
    # 收尾规则每次都写，否则唤醒没有闭环
    assert "wake_done" in prompt


def test_prompt_held_forbids_opening_positions() -> None:
    held = build_prompt(_ctx(access="held"))
    full = build_prompt(_ctx(access="full"))

    assert "当次授权：held" in held
    assert "不能开新仓" in held
    assert "order_place`（本次 held，会被拒）" in held
    assert "当次授权：full" in full
    assert "（本次 held，会被拒）" not in full


def test_prompt_includes_desk_notes_and_owner_rules() -> None:
    prompt = build_prompt(
        _ctx(),
        desk={"thesis": "主线在算力", "open_questions": ["成交量能不能续"], "watchlist": ["600000"]},
        notes=[{"subject": "浦发", "claim": "换手不足", "confidence": 0.6}],
        owner_notes="不追高，单票不超过 15%。",
    )

    assert "主线在算力" in prompt
    assert "成交量能不能续" in prompt
    assert "换手不足" in prompt
    assert "## 五、owner 的持久指令（只读，不许改）" in prompt
    assert "不追高，单票不超过 15%。" in prompt


def test_prompt_without_memory_says_so() -> None:
    prompt = build_prompt(_ctx())

    assert "你还没有留下任何东西" in prompt
    assert "## 五、owner 的持久指令" not in prompt


async def test_run_cli_feeds_prompt_through_stdin(tmp_path: Path) -> None:
    preset = CliPreset(
        name="py",
        command=(sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"),
    )

    result = await run_cli(preset, "hello wake", cwd=tmp_path, timeout=30)

    assert result.ok
    assert "HELLO WAKE" in result.stdout
    assert result.summary().strip() == "HELLO WAKE"


async def test_run_cli_missing_command_is_not_fatal(tmp_path: Path) -> None:
    preset = CliPreset(name="nope", command=("definitely-not-a-cli-xyz",))

    result = await run_cli(preset, "hi", cwd=tmp_path, timeout=5)

    assert not result.ok
    assert result.exit_code == 127
    assert "命令不存在" in result.stderr


def test_presets_cover_documented_clis() -> None:
    assert {"claude", "codex"}.issubset(PRESETS)
    assert "--output-format" in PRESETS["claude"].command


def test_file_lock_is_single_instance(tmp_path: Path) -> None:
    lock_path = tmp_path / "listener.lock"
    first = FileLock(lock_path)
    second = FileLock(lock_path)

    assert first.acquire()
    assert not second.acquire()  # 同机第二个 listener 拿不到锁
    first.release()
    assert second.acquire()
    second.release()


def test_prompt_lists_recent_events_when_coalesced() -> None:
    """一次唤醒可能代表一批事件（合并投递），prompt 必须把这一批列出来。"""
    ctx = WakeContext(
        agent_id=2,
        agent_name="阿戊",
        session_id="wake:12",
        origin="rule",
        access="held",
        event_type="market.limit_up",
        event_payload={"code": "600001", "name": "甲"},
        mandate={"capital": 100000},
        now_text="2026-11-20 10:30:00",
    )
    recent = [
        {
            "type": "market.limit_up",
            "subject_id": "600001",
            "payload": {"name": "甲"},
            "as_of": "2026-11-20T10:29:00+08:00",
        },
        {
            "type": "market.break_board",
            "subject_id": "600002",
            "payload": {},
            "as_of": "2026-11-20T10:28:00+08:00",
        },
    ]
    prompt = build_prompt(ctx, recent=recent)

    assert "## 最近事件" in prompt
    assert "market.limit_up · 600001 甲" in prompt
    assert "market.break_board · 600002" in prompt
    assert prompt.index("## 四、") < prompt.index("## 最近事件")
    assert prompt.index("## 最近事件") < prompt.index("## 收尾")


# -- turn 事件映射（新链路：listener 只写事件，不拼消息）------------------------


class FakeTurnClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.batches: list[tuple[str, dict]] = []
        self.fail = fail
        self.start_message_calls = 0
        self.say_calls = 0

    async def turn_events(self, batch_id: str, events: list[dict]) -> dict:
        if self.fail:
            raise RuntimeError("网络断了")
        for event in events:
            self.batches.append((batch_id, event))
        return {"count": len(events)}

    async def start_message(self, content: str) -> None:
        self.start_message_calls += 1

    async def say(self, content: str) -> None:
        self.say_calls += 1

    def kinds(self) -> list[str]:
        return [event["kind"] for _, event in self.batches]


async def test_turn_writer_emits_reset_delta_done() -> None:
    from app.agent.listener.turn import TurnWriter

    client = FakeTurnClient()
    writer = TurnWriter(client, batch_id="turn-m1", run_id="run-1")

    await writer.start()
    await writer.delta("你")
    await writer.delta("好")
    await writer.done("你好")

    assert client.kinds() == ["reset", "delta", "done"]
    delta = client.batches[1][1]
    assert delta["payload"]["text"] == "你好"
    assert delta["source_event_id"].startswith("run-1:")
    done = client.batches[2][1]
    assert done["payload"]["text"] == "你好"
    ids = [event["source_event_id"] for _, event in client.batches]
    assert len(set(ids)) == len(ids)  # 同一次唤醒内不重复


async def test_turn_writer_flushes_large_output_without_waiting() -> None:
    from app.agent.listener.turn import TurnWriter

    client = FakeTurnClient()
    writer = TurnWriter(client, batch_id="turn-m2", run_id="run-2")

    await writer.delta("x" * 500)

    assert client.kinds() == ["delta"]
    assert len(client.batches[0][1]["payload"]["text"]) == 500


async def test_turn_writer_swallows_transport_failure() -> None:
    from app.agent.listener.turn import TurnWriter

    writer = TurnWriter(FakeTurnClient(fail=True), batch_id="turn-m3", run_id="run-3")

    await writer.start()
    await writer.done("照样收尾")  # 不抛异常：写不了事件也不能拖死唤醒


async def test_run_session_uses_turn_events_when_batch_present(
    tmp_path: Path, monkeypatch
) -> None:
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(preset, prompt, *, cwd, env=None, timeout=0, on_line=None):
        if on_line is not None:
            await on_line("PO")
            await on_line("NG")
        return RunResult(exit_code=0, stdout="PONG", stderr="", duration_s=0.2, timed_out=False)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (
            _ctx(event_payload={"batch_id": "turn-m4"}),
            {"thesis": ""},
            [],
            [],
        )

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:90", "run_id": 45, "agent_id": 7, "event_payload": {"batch_id": "turn-m4"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    assert client.start_message_calls == 0  # 新链路不再自己开消息
    assert client.say_calls == 0
    assert client.kinds() == ["reset", "delta", "done"]
    assert client.batches[-1][1]["payload"]["text"] == "PONG"


async def test_run_session_falls_back_to_legacy_without_batch(
    tmp_path: Path, monkeypatch
) -> None:
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(preset, prompt, *, cwd, env=None, timeout=0, on_line=None):
        return RunResult(exit_code=0, stdout="旧路径", stderr="", duration_s=0.1, timed_out=False)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={}), {"thesis": ""}, [], [])

    monkeypatch.setattr(listener, "_context", fake_context)

    await listener._run_session({"session_id": "wake:91", "agent_id": 7, "event_payload": {}})

    assert client.kinds() == []
    assert client.say_calls == 1  # 旧链路：没有流式就一次性发送
