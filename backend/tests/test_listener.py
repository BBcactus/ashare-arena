"""Listener 单测：prompt 四段 / 无头唤起 / 单实例锁（不连库、不调模型）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.agent.listener.acp.session_reuse import cli_rebuild_key
from app.agent.listener.daemon import FileLock
from app.agent.listener.prompt import (
    EventDelta,
    WakeContext,
    build_prompt,
    build_resume_prompt,
    split_prompt,
)
from app.agent.listener.runner import PRESETS, CliPreset, run_cli, run_cli_streaming
from tests.listener_uuid_fixtures import AGENT_2, AGENT_3, AGENT_7

#: 测试里 `_context` 的假重建键：fake_context 返回它，`_seed_rebuild_key` 存它。
_REBUILD_KEY = "rk:test"


@pytest.fixture(autouse=True)
def _no_real_acp_adapter(monkeypatch):
    """测试不摸真机：默认当作「本机没装 ACP adapter」，需要 ACP 的用例自己 override。"""
    from app.agent.listener import daemon as daemon_mod

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": False,
            "path": "",
            "kind": cli,
            "version": "",
            "reason": f"找不到 ACP adapter {cli}-acp",
            "source": "",
        },
    )


def _ctx(**kwargs) -> WakeContext:
    base = {
        "agent_id": AGENT_7,
        "agent_name": "阿武",
        "session_id": "wake:12",
        "origin": "market:limit_up",
        "access": "held",
        "event_type": "market.limit_up",
        "event_payload": {"code": "600000"},
        "mandate": {"max_position_pct": "0.2"},
        "now_text": "2026-11-20 10:30:00",
    }
    base.update(kwargs)
    return WakeContext(**base)


def test_prompt_sections_are_in_order() -> None:
    prompt = build_prompt(_ctx())

    marks = ["## 你是谁", "## 你能用什么工具", "## 收尾（必须）", "## 现在什么情况"]
    positions = [prompt.index(mark) for mark in marks]
    assert positions == sorted(positions)
    assert "阿武" in prompt
    assert "market.limit_up" in prompt
    assert "wake:12" in prompt
    # 收尾规则每次都写，否则唤醒没有闭环
    assert "wake_done" in prompt


def test_prompt_held_allows_limited_autonomy_in_continuous_session() -> None:
    """item 478/480：held 与 owner 指令同权挂单，只差 autoexec 总开关与撤单锁。"""
    held = build_prompt(_ctx(access="held"))
    full = build_prompt(_ctx(access="full"))

    assert "当次授权：held" in held
    assert "同权挂单" in held and "自主下单" in held
    assert "09:15–09:30" in held
    assert "能挂不能撤" in held
    assert "撤单" in held
    # item 243 S1a：这句是「当次授权」，必须活在 situation（动态段）；静态段里一个字都没有
    assert "本次 held 说明" in held
    assert "risk.autoexec_disabled" in held
    assert "本次 held 说明" not in split_prompt(_ctx(access="held")).static
    # 续用轮（session/load 复用）也只发 delta，限制必须跟着走，否则 agent 会去撞
    # `risk.autoexec_disabled`（Codex review on #67）。
    assert "risk.autoexec_disabled" in build_resume_prompt(_ctx(access="held"))
    assert "risk.autoexec_disabled" not in build_resume_prompt(_ctx(access="full"))
    assert "当次授权：full" in full
    assert "本次 held 额外限制" not in full


def test_prompt_states_auction_window_rules() -> None:
    """S3：平台段写对竞价五段口径——尤其 09:25–09:30 可挂可撤但不撮合。"""
    prompt = build_prompt(_ctx(access="full"))

    assert "09:15–09:20 可挂可撤" in prompt
    assert "09:20–09:25 可挂**不可撤**" in prompt
    assert "09:25 以开盘价一次性撮合" in prompt
    assert "09:25–09:30 可挂可撤但不撮合" in prompt
    assert "14:57–15:00 收盘竞价暂不撮合、不可撤" in prompt
    assert "撤单任何时候都可以" not in prompt


def test_auction_settled_wake_shows_open_price_and_volume() -> None:
    """S3：9:25 结算唤醒直接给开盘价/量额，agent 不用再查 auction_get。"""
    prompt = build_resume_prompt(
        _ctx(
            event_type="trading.auction_settled",
            event_payload={
                "code": "600000",
                "status": "settled",
                "open_price": "10.50",
                "auction_volume": 123400,
                "auction_amount": "1295700.00",
                "filled_orders": 1,
                "filled_qty": 100,
                "source": "auction_daily",
            },
        )
    )

    assert "开盘集合竞价已结算" in prompt
    assert "开盘价 `10.50` 元" in prompt
    assert "竞价量 123400 股" in prompt
    assert "竞价额 129.57万 元" in prompt
    assert "成交 1 笔 / 100 股" in prompt
    assert "不用再调 `auction_get`" in prompt


def test_auction_settled_gap_wake_does_not_fake_price() -> None:
    """缺口不当 0：没取到开盘价就说没取到，9:30 转连续竞价。"""
    prompt = build_resume_prompt(
        _ctx(
            event_type="trading.auction_settled",
            event_payload={"code": "600000", "status": "gap", "open_price": None},
        )
    )

    assert "没能取到开盘价" in prompt
    assert "9:30 转连续竞价" in prompt


def test_prompt_held_has_no_quota() -> None:
    """item 480：held 与 owner 同权，prompt 不再出现每日笔数或授权档位。"""
    prompt = build_prompt(_ctx(access="held"))
    assert "没有每日笔数或授权档位限制" in prompt
    assert "今天最多自主下" not in prompt


def _delta(
    new: int, *, window: int | None = None, since_last_wake: bool = True
) -> EventDelta:
    return EventDelta(
        window=new if window is None else window,
        new=new,
        since_last_wake=since_last_wake,
    )


def test_prompt_includes_owner_rules_but_not_memory() -> None:
    """S4：记忆与事件不再注入（agent 用 desk_get / note_list / event_list 拉）。"""
    prompt = build_prompt(_ctx(), owner_notes="不追高，单票不超过 15%。")

    assert "## owner 的持久指令（只读，不许改）" in prompt
    assert "不追高，单票不超过 15%。" in prompt
    # 记忆段（desk / 笔记）与最近事件段都不在了
    assert "## 上次你留了什么" not in prompt
    assert "## 最近事件" not in prompt


def test_prompt_without_owner_notes_has_no_memory_section() -> None:
    prompt = build_prompt(_ctx())

    assert "你还没有留下任何东西" not in prompt
    assert "owner 的持久指令" not in prompt


def test_prompt_situation_reports_event_increment_only() -> None:
    """只给增量与入口，不贴事件内容；窗口条数不等于新增条数。"""
    prompt = build_prompt(_ctx(), event_delta=_delta(2))

    # item 273-S3：事件增量是独立顶层段（`## 事件增量`），不再折在 situation 里。
    assert "## 事件增量" in prompt
    assert "自上次唤醒新增 2 条事件，用 `event_list` 查" in prompt
    # 顶到窗口时说「至少」，不把「还有更多」说成准确值
    assert "自上次唤醒新增至少 10 条事件" in build_prompt(
        _ctx(), event_delta=_delta(10)
    )
    # 窗口顶到 10 条、其中 1 条是新的：只能说「至少 1 条」，不能说 10 条
    assert "自上次唤醒新增至少 1 条事件" in build_prompt(
        _ctx(), event_delta=_delta(1, window=10)
    )
    # 没有新事件：整段省略，不写「自上次唤醒没有新事件」占行。
    assert "## 事件增量" not in build_prompt(_ctx(), event_delta=_delta(0))
    assert "自上次唤醒没有新事件" not in build_prompt(_ctx(), event_delta=_delta(0))
    # 没有游标（重启第一轮）与拉取失败都只说入口，不编「0 条」
    cold = build_prompt(_ctx(), event_delta=_delta(0, window=4, since_last_wake=False))
    assert "重启后第一轮" in cold and "新增" not in cold
    assert "事件增量用 `event_list` 查" in build_prompt(_ctx(), event_delta=None)


def test_event_delta_counts_only_events_after_last_wake(tmp_path: Path) -> None:
    """窗口条数不是增量：第二次唤醒只数上次游标之后的，重启后如实说没有游标。"""
    from app.agent.listener.daemon import Listener, ListenerConfig

    listener = Listener(ListenerConfig(agent_id=AGENT_3, workdir=tmp_path))
    # 第一次唤醒：没有游标 → 只说入口（`new` 不可信），但游标推到 102。
    cold = listener._event_delta([{"id": 102}, {"id": 101}, {"id": 100}])
    assert cold is not None and cold.since_last_wake is False
    assert cold.window == 3
    assert listener._last_event_id == 102

    # 没有新事件：窗口里还是那三条旧的，不能再说成「新增 3 条」。
    stale = listener._event_delta([{"id": 102}, {"id": 101}, {"id": 100}])
    assert stale == EventDelta(window=3, new=0, since_last_wake=True)

    # 两条新的：只数游标之后的。
    fresh = listener._event_delta([{"id": 104}, {"id": 103}, {"id": 102}])
    assert fresh == EventDelta(window=3, new=2, since_last_wake=True)
    assert listener._last_event_id == 104

    # 游标只前进不后退（窗口里全是旧事件时不能被拉回去）。
    listener._event_delta([{"id": 101}, {"id": 100}])
    assert listener._last_event_id == 104

    # 拉取失败：不知道就是 None，不是 0 条，也不动游标。
    assert listener._event_delta(None) is None
    assert listener._last_event_id == 104

    # 重启等价于新实例：游标丢了，第一轮照实说「没有上次的游标」。
    restarted = Listener(ListenerConfig(agent_id=AGENT_3, workdir=tmp_path))
    again = restarted._event_delta([{"id": 104}, {"id": 103}])
    assert again is not None and again.since_last_wake is False


async def test_run_cli_feeds_prompt_through_stdin(tmp_path: Path) -> None:
    preset = CliPreset(
        name="py",
        command=(sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"),
    )

    result = await run_cli(preset, "hello wake", cwd=tmp_path, timeout=30)

    assert result.ok
    assert "HELLO WAKE" in result.stdout
    assert result.summary().strip() == "HELLO WAKE"


async def test_run_cli_streaming_handles_line_longer_than_64kib(tmp_path: Path) -> None:
    """claude 把整段工具结果塞进一行 JSON；默认 64 KiB 行上限会抛 ValueError 并把进程挂死。"""
    preset = CliPreset(
        name="py",
        command=(sys.executable, "-c", "print('x' * 200_000)"),
    )
    deltas: list[str] = []

    result = await run_cli_streaming(
        preset, "hi", cwd=tmp_path, timeout=30, on_line=_collect(deltas)
    )

    assert result.ok, result.stderr
    assert len("".join(deltas)) >= 200_000  # 200k 个 x（行尾换行随平台）


def _collect(sink: list[str]):
    async def on_line(value: str) -> None:
        sink.append(value)

    return on_line


async def test_cancelled_run_cli_kills_child_process(tmp_path: Path) -> None:
    """任务被取消（Ctrl+C / 关闭控制台）时子进程必须一起死：否则它继续跑、管道不关。"""
    import asyncio

    marker = tmp_path / "child-was-still-alive.txt"
    preset = CliPreset(
        name="py",
        command=(
            sys.executable,
            "-c",
            "import sys, time; time.sleep(1.5); open(sys.argv[1], 'w').write('alive')",
            str(marker),
        ),
    )

    task = asyncio.create_task(
        run_cli_streaming(preset, "hi", cwd=tmp_path, timeout=60)
    )
    await asyncio.sleep(0.5)  # 等子进程真的起来
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=20)

    # 子进程本该睡 1.5s 后写标记；被杀掉就不会写（等它原本该写的时间点）
    await asyncio.sleep(2.0)
    assert not marker.exists()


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


def test_listener_lock_is_independent_of_cwd(tmp_path: Path) -> None:
    """锁必须与启动目录无关：换个 cwd 启动也要撞上同一把锁（否则同 agent 双跑）。"""
    from app.agent.listener.daemon import ListenerConfig

    first = ListenerConfig(api_key="k-abc", workdir=tmp_path / "a")
    second = ListenerConfig(api_key="k-abc", workdir=tmp_path / "b")

    assert first.lock_path == second.lock_path
    assert first.lock_path.parent == Path.home() / ".arena-runs"
    # 不同 apikey（不同 agent）才各用各的锁
    other = ListenerConfig(api_key="k-xyz", workdir=tmp_path / "a")
    assert other.lock_path != first.lock_path


def test_listener_lock_is_keyed_by_agent_not_api_key(tmp_path: Path) -> None:
    """重装会补发新 apikey——锁按 key 指纹分文件的话，新旧 listener 会同时轮询同一 agent。

    item 183 的现场：旧进程握旧指纹锁、新进程握新指纹锁，两把锁互不相干；旧版抢到唤醒后
    按老代码收尾（报不出 usage），服务端只能记 `token_measured=false` + 估算入账。
    """
    from app.agent.listener.daemon import ListenerConfig

    before = ListenerConfig(api_key="k-old", agent_id=AGENT_3, workdir=tmp_path / "a")
    after = ListenerConfig(api_key="k-new", agent_id=AGENT_3, workdir=tmp_path / "b")

    assert before.lock_path == after.lock_path
    assert before.lock_path == Path.home() / ".arena-runs" / "listener-agent-d51d9b8e-4a3b-4733-9f2c-000000000003.lock"
    # 旧指纹锁也抢：0.5.0 及更早的残留进程只认它（同 key 重装 / 滚动升级的现场）
    assert before.legacy_lock_path is not None
    assert before.lock_paths[0] == before.lock_path
    assert before.legacy_lock_path in before.lock_paths
    assert len(set(after.lock_paths)) == len(after.lock_paths)  # 两把锁不重名


def test_listener_exits_when_legacy_lock_is_held(tmp_path: Path, monkeypatch) -> None:
    """旧版 listener 占着旧指纹锁：新版必须退出，且**不能留自己的锁**（否则下次启动被残留挡住）。"""
    from app.agent.listener.daemon import Listener, ListenerConfig

    identity = tmp_path / "listener-agent-d51d9b8e-4a3b-4733-9f2c-000000000003.lock"
    legacy = tmp_path / "listener-legacy.lock"
    monkeypatch.setattr(
        ListenerConfig, "lock_paths", property(lambda _self: (identity, legacy))
    )

    listener = Listener(ListenerConfig(api_key="k-new", agent_id=AGENT_3, workdir=tmp_path))
    holder = FileLock(legacy)
    assert holder.acquire()
    try:
        assert listener._acquire_locks() is False
        assert listener._locks == []
        probe = FileLock(identity)
        assert probe.acquire()  # 身份锁已被放掉
        probe.release()
    finally:
        holder.release()


def test_prompt_does_not_inline_merged_event_batch() -> None:
    """一次唤醒代表一批事件时，也只说「新增 N 条」——内容让 agent 自己用 event_list 拉。"""
    ctx = WakeContext(
        agent_id=AGENT_2,
        agent_name="阿戊",
        session_id="wake:12",
        origin="rule",
        access="held",
        event_type="market.limit_up",
        event_payload={"code": "600001", "name": "甲"},
        mandate={"max_position_pct": 0.2},
        now_text="2026-11-20 10:30:00",
    )
    prompt = build_prompt(ctx, event_delta=_delta(2))

    assert "自上次唤醒新增 2 条事件" in prompt
    assert "## 最近事件" not in prompt
    assert "market.break_board" not in prompt


# -- turn 事件映射（新链路：listener 只写事件，不拼消息）------------------------


class FakeTurnClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.batches: list[tuple[str, dict]] = []
        self.fail = fail
        self.start_message_calls = 0
        self.say_calls = 0
        self.session_id = ""
        # 按 key 存（`acp:<cli>` / `claude` / …）：CAS 写入要能读到「同一 key 的旧值」，
        # 只回一个 `session_id` 会让 ACP 的记录写在别的 key 上、下一轮读空。
        self.sessions: dict[str, str] = {}
        self.session_writes: list[str] = []
        # `rk:<cli>` 键存的会话重建键（item 273 S1 起；此前是 static 段指纹，item 227）
        self.rebuild_keys: dict[str, str] = {}
        # prompt 审计上报（`_report_prompts` 的 payload 快照）
        self.reported: list[dict] = []
        # 最近对话（会话轮换的交接摘要从这里取；默认没有历史）
        self.messages: list[dict] = []
        # batch → turn 状态（重投幂等检查用；默认「没跑过、没取消」）
        self.turn_states: dict[str, dict[str, bool]] = {}
        # 会话策略/换会话上报/轮换消费：默认按「服务端未配置、消费成功」返回，
        # 具体行为由各个用例覆盖（见 test_session_policy / test_acp_session_rotation）。
        self.switch_reports: list[dict] = []
        self.consumed_rotates: list[dict] = []
        self.cas_conflicts = 0

    async def session_policy(self) -> dict:
        return {}

    async def report_session_switch(self, **info: object) -> None:
        self.switch_reports.append(dict(info))

    async def consume_session_rotate(self, **info: object) -> dict:
        self.consumed_rotates.append(dict(info))
        return {"consumed": True}

    async def turn_state(self, batch_id: str) -> dict[str, bool]:
        return self.turn_states.get(
            batch_id, {"cancelled": False, "finished": False}
        )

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

    async def cli_session(self, cli: str) -> str:
        if cli.startswith("rk:"):
            return self.rebuild_keys.get(cli, "")
        return self.sessions.get(cli, self.session_id)

    async def chat_messages(self, limit: int = 8) -> list[dict]:
        if limit <= 0:
            return []
        return self.messages[-limit:]

    async def report_prompt(self, body: dict, **_: object) -> dict:
        self.reported.append(body)
        return {"created": True}

    async def set_cli_session(
        self, cli: str, session_id: str, *, batch_id: str = ""
    ) -> None:
        if cli.startswith("rk:"):
            self.rebuild_keys[cli] = session_id
            return
        self.session_batch_id = batch_id
        self.sessions[cli] = session_id
        # 旧断言都读 `session_id`：只镜像会话记录键（`acp:<cli>` / 裸 cli 名），
        # 别让模型选择、审计等派生键（`am:` …）把记录覆盖掉。
        if ":" not in cli or cli.startswith("acp:"):
            self.session_id = session_id
            self.session_writes.append(session_id)

    async def set_cli_session_cas(
        self,
        cli: str,
        session_id: str,
        *,
        expected: str,
        batch_id: str = "",
    ) -> bool:
        if expected != self.sessions.get(cli, ""):
            self.cas_conflicts += 1
            return False
        await self.set_cli_session(cli, session_id, batch_id=batch_id)
        return True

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
        self.done_calls = getattr(self, "done_calls", 0) + 1
        self.done_token_used = token_used
        self.done_usage = dict(usage or {})
        self.done_outcome = outcome
        self.done_summary = summary
        self.done_failed = failed
        self.done_failure_code = failure_code
        self.done_prompt_submitted = prompt_submitted
        self.done_attempt_executed = attempt_executed
        self.done_run_id = run_id
        self.done_expected_run_id = expected_run_id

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

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        if on_line is not None:
            await on_line("PO")
            await on_line("NG")
        return RunResult(
            exit_code=0, stdout="PONG", stderr="", duration_s=0.2,
            timed_out=False, first_output_s=0.1, session_id="sid-1",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-m4"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:90", "run_id": 45, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-m4"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    assert client.start_message_calls == 0  # 新链路不再自己开消息
    assert client.say_calls == 0
    assert client.kinds() == ["reset", "progress", "delta", "done"]
    assert client.batches[-1][1]["payload"]["text"] == "PONG"
    assert client.batches[-1][1]["payload"]["timing"]["resumed"] is False
    # 会话号落库，下一轮可续用；同轮还会写重建键与结束时间元数据（JSON），不是会话号
    assert [row for row in client.session_writes if not row.startswith("{")] == ["sid-1"]


async def test_run_session_acp_emits_typed_turn_events(tmp_path: Path, monkeypatch) -> None:
    """transport=acp：正文/思考/工具/用量映射成新 kind，done 带 stop_reason。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult
    from app.agent.listener.usage import TokenUsage

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "kind": cli,
            "version": "",
            "reason": "找到 /fake/claude-agent-acp",
            "source": "PATH",
        },
    )
    seen: dict[str, object] = {}

    async def fake_acp(**kwargs):
        seen.update(kwargs)
        await kwargs["on_text"]("PO")
        await kwargs["on_thinking"]("想一下")
        await kwargs["on_tool_call"]({"call_id": "c1", "name": "mcp__a__quote_get", "status": "pending"})
        await kwargs["on_tool_result"]({"call_id": "c1", "status": "ok", "content": "{}"})
        await kwargs["on_usage_event"](
            {"input_tokens": 5, "output_tokens": 7, "measured": True, "source": "acp"}
        )
        return RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.3,
            first_output_s=0.1,
            session_id="sess-acp",
            token_usage=TokenUsage(input=5, output=7, measured=True, source="acp"),
            stop_reason="end_turn",
        )

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=AGENT_7, cli="claude", workdir=tmp_path, transport="acp"
        )
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-acp"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:91", "run_id": 46, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-acp"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    # 正文/思考是攒批发的（与 CLI 一样的节流），所以顺序不固定；关键是 kind 齐全
    kinds = client.kinds()
    assert kinds[0] == "reset" and kinds[-1] == "done"
    assert set(kinds[1:-1]) == {
        "progress",
        "text",
        "thinking",
        "tool_call",
        "tool_result",
        "usage",
    }
    assert "delta" not in kinds
    assert client.batches[-1][1]["payload"]["text"] == "PO"
    assert client.batches[-1][1]["payload"]["stop_reason"] == "end_turn"
    # ACP 的 adapter 会话号落库（`acp:<cli>` 键），下一轮先试 session/load
    from app.agent.listener.acp.session_reuse import decode_record

    assert len(client.session_writes) == 1
    record = decode_record(client.session_writes[0])
    assert record is not None and record.session_id == "sess-acp"
    assert record.stop_reason == "end_turn"
    # 没有可复用的上一轮会话：这次没请求 load，prompt 是全量（带身份段）
    assert seen["resume_session_id"] == ""
    assert "## 你是谁" in str(seen["prompt"])
    assert client.batches[-1][1]["payload"]["timing"]["acp_session_reused"] is False
    # 传给 ACP 的 MCP 配置里要带竞技场端点与 session 头
    servers = seen["mcp_servers"]
    assert servers[0]["url"].endswith("/mcp")
    assert [h["name"] for h in servers[0]["headers"]] == ["X-Arena-Session"]


async def test_run_session_silences_noop_turn_with_wake_done(
    tmp_path: Path, monkeypatch
) -> None:
    """空正文 + 调过 wake_done = noop 轮：不推 done、不报 error，outcome 仍是 acted。

    「看过但决定不说」不是失败；只有没调收尾工具的空输出才是失败（见
    `test_run_session_rejects_raw_stream_json_instead_of_done`）。
    """
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "kind": cli,
            "version": "",
            "reason": "找到 /fake/claude-agent-acp",
            "source": "PATH",
        },
    )

    async def fake_acp(**kwargs):
        # agent 看了一圈，没有正文，直接调 wake_done 收尾
        await kwargs["on_tool_call"](
            {"call_id": "c9", "name": "mcp__ashare-arena__wake_done", "status": "pending"}
        )
        return RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.2,
            session_id="sess-noop",
        )

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=AGENT_7, cli="claude", workdir=tmp_path, transport="acp"
        )
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-noop"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:93", "run_id": 48, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-noop"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert "done" not in kinds
    assert "error" not in kinds
    assert "tool_call" in kinds


#: 真实数据里 agent 每轮 noop 都会写一段「判断：…本轮 noop」的解释：
#: 「不说话」必须由 `wake_done` 的参数判，不能靠有没有正文去猜。
_NOOP_EXPLANATION = "判断：这只是资讯，暂不构成交易信号，本轮 noop"


async def _run_acp_turn(
    tmp_path: Path,
    monkeypatch,
    *,
    text: str,
    wake_args: dict | None,
    wake_result: str | None = None,
    batch_fact: dict | None = None,
    origin: str = "rule",
    run_result=None,
    capture_done: dict | None = None,
    capture_finish: dict | None = None,
):
    """跑一轮 ACP：按需先流正文，再调 `wake_done`，返回 (outcome, client)。

    `wake_args` 是 tool_call 的 `input`（claude-agent-acp 上真实值常常为空）；
    `wake_result` 是 tool_result 的 `content`（服务器回执，主判据在这里）。
    """
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "kind": cli,
            "version": "",
            "reason": "找到 /fake/claude-agent-acp",
            "source": "PATH",
        },
    )

    async def fake_acp(**kwargs):
        if text:
            await kwargs["on_text"](text)
        await kwargs["on_tool_call"](
            {
                "call_id": "c9",
                "name": "mcp__ashare-arena__wake_done",
                "status": "pending",
                "input": wake_args or {},
            }
        )
        if wake_result is not None:
            await kwargs["on_tool_result"](
                {"call_id": "c9", "status": "ok", "content": wake_result}
            )
        return run_result or RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.2,
            session_id="sess-acp-noop",
        )

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=AGENT_7, cli="claude", workdir=tmp_path, transport="acp"
        )
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        payload = {"batch_id": "turn-acp-noop"}
        if batch_fact is not None:
            payload.update(receipt_run_id=49, events=[])
        return (_ctx(origin=origin, event_payload=payload, event_receipts=batch_fact is not None),
                EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    if capture_finish is not None and batch_fact is not None:
        async def finish_capture(**params):
            capture_finish.update(params)
            return batch_fact
        monkeypatch.setattr(client, "done", finish_capture)
    elif capture_done is not None:
        async def record(**params):
            capture_done.update(params)
            return {"run_closed": True, "untried": True, "requeued": True,
                    "outcome": "blocked", "reason": params.get("summary", "")}
        monkeypatch.setattr(client, "done", record)
    elif batch_fact is not None:
        async def finish(**params):
            assert params["run_id"] == 49
            return batch_fact
        monkeypatch.setattr(client, "done", finish)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {
            "session_id": "wake:94",
            "run_id": 49,
            "agent_id": AGENT_7,
            "event_payload": {"batch_id": "turn-acp-noop"},
        }
    )
    return outcome, client


@pytest.mark.parametrize(("server_outcome", "summary"), [("noop", ""), ("acted", "已更新计划")])
async def test_batch_turn_only_emits_server_receipt(tmp_path, monkeypatch, server_outcome, summary):
    outcome, client = await _run_acp_turn(tmp_path, monkeypatch,
        text=_NOOP_EXPLANATION * 50, wake_args={"outcome": "noop"},
        batch_fact={"run_closed": True, "outcome": server_outcome, "public_summary": summary})
    assert outcome.outcome == server_outcome
    assert "delta" not in client.kinds()
    assert [e["payload"]["text"] for _, e in client.batches if e["kind"] == "done"] == [summary]


async def test_batch_turn_drops_output_when_receipt_expired(tmp_path, monkeypatch):
    """回执过期（平台已开了新一轮）：这一轮的产出整段丢弃，不替新一轮发言。"""
    outcome, client = await _run_acp_turn(
        tmp_path, monkeypatch,
        text="这是过期那一轮的正文",
        wake_args={"outcome": "acted"},
        batch_fact={"run_closed": False, "run_expired": True, "idempotent": True},
    )
    kinds = client.kinds()
    assert "done" not in kinds and "error" not in kinds
    assert "delta" not in kinds
    assert outcome.outcome == "partial"


@pytest.mark.parametrize(
    ("result_kwargs", "streamed", "expected"),
    [
        # 上游认证失败 + 零输出 + 零 token：模型一次都没调（item 318）
        ({"exit_code": 127, "stderr": "Authentication required", "error_code": "auth"},
         [], "认证失败"),
        ({"exit_code": 1, "stderr": "adapter 崩了", "error_code": "crash"},
         [], "adapter 启动失败"),
        # 命令找不到 / 起不来（WinError）
        ({"exit_code": 127,
          "stderr": "命令不存在：claude（[WinError 2] 系统找不到指定的文件。）"},
         [], "WinError 2"),
        # 真跑过再失败：有输出，仍算 agent 违约
        ({"exit_code": 1, "stderr": "Authentication required", "error_code": "auth"},
         ["半句正文"], ""),
        ({"exit_code": 1, "stderr": "普通失败"}, [], ""),
    ],
)
def test_unexecuted_upstream_reason_marks_never_ran(
    result_kwargs, streamed, expected
) -> None:
    from app.agent.listener.daemon import unexecuted_upstream_reason
    from app.agent.listener.runner import RunResult

    reason = unexecuted_upstream_reason(
        RunResult(stdout="", duration_s=0.1, **result_kwargs), streamed
    )
    if expected:
        assert expected in reason
    else:
        assert reason == ""


def test_unexecuted_upstream_reason_ignores_auth_with_token_usage() -> None:
    """认证失败但已有 token：真跑过（跑到一半 401），不能当「没跑」。"""
    from app.agent.listener.daemon import unexecuted_upstream_reason
    from app.agent.listener.runner import RunResult
    from app.agent.listener.usage import TokenUsage

    result = RunResult(
        exit_code=1, stdout="", stderr="Authentication required", duration_s=0.1,
        error_code="auth", token_usage=TokenUsage(input=12, measured=True),
    )

    assert unexecuted_upstream_reason(result, []) == ""


async def test_auth_failure_without_output_reports_unexecuted(
    tmp_path: Path, monkeypatch
) -> None:
    """上游 auth 失败、零 token、无流式输出：不带 run_id 收尾，本轮不算尝试。"""
    from app.agent.listener.runner import RunResult

    captured: dict = {}
    outcome, client = await _run_acp_turn(
        tmp_path, monkeypatch, text="", wake_args=None,
        batch_fact={},
        run_result=RunResult(
            exit_code=127, stdout="", stderr="Authentication required",
            duration_s=0.2, error_code="auth",
        ),
        capture_done=captured,
    )

    assert outcome.outcome == "blocked"
    assert "run_id" not in captured
    assert captured["attempt_executed"] is False
    assert "Authentication required" in captured["summary"]
    assert "本轮未执行" in captured["summary"]
    assert "error" in client.kinds()


async def test_missing_command_reports_unexecuted(tmp_path: Path, monkeypatch) -> None:
    from app.agent.listener.runner import RunResult

    captured: dict = {}
    outcome, _ = await _run_acp_turn(
        tmp_path, monkeypatch, text="", wake_args=None,
        batch_fact={},
        run_result=RunResult(
            exit_code=127, stdout="",
            stderr="命令不存在：claude（[WinError 2] 系统找不到指定的文件。）",
            duration_s=0.0,
        ),
        capture_done=captured,
    )

    assert outcome.outcome == "blocked"
    assert "run_id" not in captured and captured["attempt_executed"] is False
    assert "WinError 2" in captured["summary"]


async def test_post_submit_quota_failure_reports_failed_with_redacted_error(
    tmp_path: Path, monkeypatch
) -> None:
    """session/prompt 已提交后 provider 报 quota：done 必须带 failed/code/prompt_submitted。"""
    from app.agent.listener.runner import RunResult
    from app.agent.listener.usage import TokenUsage

    captured: dict = {}
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text="",
        wake_args=None,
        run_result=RunResult(
            exit_code=1,
            stdout="",
            stderr="Insufficient Balance (api_key=sk-topsecret)",
            duration_s=0.2,
            error_code="quota",
            prompt_started=True,
            token_usage=TokenUsage.unmeasured("acp"),
        ),
        capture_done=captured,
    )

    assert outcome.outcome == "blocked"
    assert captured["failed"] is True
    assert captured["failure_code"] == "quota"
    assert captured["prompt_submitted"] is True
    assert "Insufficient Balance" in captured["summary"]
    assert "sk-topsecret" not in captured["summary"]
    kinds = client.kinds()
    assert "done" not in kinds and kinds[-1] == "error"
    error = client.batches[-1][1]["payload"]
    assert error["code"] == "quota"
    assert error["prompt_submitted"] is True and error["uncertain"] is True
    assert error["retryable"] is False
    assert "Insufficient Balance" in error["message"]
    assert "sk-topsecret" not in error["message"]


async def test_pre_submit_failure_is_not_marked_prompt_submitted(
    tmp_path: Path, monkeypatch
) -> None:
    """prompt 尚未送出的失败与提交后区分：不提示结果不确定。"""
    from app.agent.listener.runner import RunResult

    captured: dict = {}
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text="",
        wake_args=None,
        run_result=RunResult(
            exit_code=1,
            stdout="",
            stderr="ACP prompt 发送前握手失败",
            duration_s=0.1,
            error_code="protocol",
            prompt_started=False,
        ),
        capture_done=captured,
    )

    assert outcome.outcome == "blocked"
    assert captured["failed"] is True
    assert captured["failure_code"] == "protocol"
    assert captured["prompt_submitted"] is False
    error = client.batches[-1][1]["payload"]
    assert error["code"] == "protocol"
    assert error["prompt_submitted"] is False and error["uncertain"] is False


async def test_receipt_quota_failure_closes_failed_and_emits_error_not_done(
    tmp_path: Path, monkeypatch
) -> None:
    """带回执批次：provider 报错时 done 交回执带 failed/run_id，writer 发 error 不伪造 done。"""
    from app.agent.listener.runner import RunResult
    from app.agent.listener.usage import TokenUsage

    captured: dict = {}
    batch_fact = {
        "run_closed": True,
        "outcome": "blocked",
        "failed": True,
        "failure_code": "quota",
        "public_summary": "Insufficient Balance",
    }
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text="",
        wake_args=None,
        batch_fact=batch_fact,
        run_result=RunResult(
            exit_code=1,
            stdout="",
            stderr="Insufficient Balance",
            duration_s=0.2,
            error_code="quota",
            prompt_started=True,
            token_usage=TokenUsage.unmeasured("acp"),
        ),
        capture_finish=captured,
    )

    assert captured["run_id"] == 49
    assert captured["failed"] is True
    assert captured["failure_code"] == "quota"
    assert captured["prompt_submitted"] is True
    assert captured["outcome"] == "blocked"
    assert outcome.outcome == "blocked"
    kinds = client.kinds()
    assert "done" not in kinds and kinds[-1] == "error"
    payload = client.batches[-1][1]["payload"]
    assert payload["code"] == "quota"
    assert payload["prompt_submitted"] is True and payload["uncertain"] is True
    assert "Insufficient Balance" in payload["message"]


async def test_run_without_receipts_still_finishes_attempt(
    tmp_path: Path, monkeypatch
) -> None:
    """回归：跑了但没交回执仍带 run_id 收尾（服务端据此扣尝试额度）。"""
    outcome, _ = await _run_acp_turn(
        tmp_path, monkeypatch, text="跑过了",
        wake_args={"outcome": "noop"},
        batch_fact={"run_closed": False, "pending_event_ids": ["evt-1"]},
    )

    # `finish` 里已断言 run_id == 49；这里再确认非「未执行」收尾
    assert outcome.outcome == "partial"


async def test_run_session_silences_declared_noop_without_text(
    tmp_path: Path, monkeypatch
) -> None:
    """`outcome=noop` 参数 + 空正文：终态不落 done/error。"""
    outcome, client = await _run_acp_turn(
        tmp_path, monkeypatch, text="", wake_args={"outcome": "noop"}
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert "done" not in kinds
    assert "error" not in kinds


async def test_run_session_discards_text_on_declared_noop(
    tmp_path: Path, monkeypatch
) -> None:
    """**关键**：`outcome=noop` 即使写了正文（解释为什么不说）也一字不推。

    正文已经以 delta 流给前端了，终态前必须补 reset 清掉，否则页面上会挂着
    「判断：…本轮 noop」那段解释。
    """
    outcome, client = await _run_acp_turn(
        tmp_path, monkeypatch, text=_NOOP_EXPLANATION, wake_args={"outcome": "noop"}
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert "done" not in kinds
    assert "error" not in kinds
    # 正文一个字都没进事件流（短文本还在 writer 缓冲里，终态不 flush 也不发）
    assert not any(
        _NOOP_EXPLANATION in str(event["payload"].get("text") or "")
        for _, event in client.batches
    )
    # 若长文本已经超过节流阈值先流出去过，末尾的 reset 必须把它清掉
    assert kinds[-1] == "reset"


async def test_human_directive_keeps_reply_even_if_wake_done_says_noop(
    tmp_path: Path, monkeypatch
) -> None:
    reply = "收到，我会按你的要求处理。"
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text=reply,
        wake_args={"outcome": "noop"},
        origin="human:owner",
    )

    assert outcome is not None
    assert [event["kind"] for _, event in client.batches if event["kind"] == "done"]
    assert [event["payload"]["text"] for _, event in client.batches if event["kind"] == "done"] == [reply]


async def test_run_session_clears_streamed_text_on_declared_noop(
    tmp_path: Path, monkeypatch
) -> None:
    """长正文已经越过节流阈值流出去了：终态补一条 reset，前端把它清掉。"""
    long_text = _NOOP_EXPLANATION + "（" + "资讯复述" * 200 + "）"
    outcome, client = await _run_acp_turn(
        tmp_path, monkeypatch, text=long_text, wake_args={"outcome": "noop"}
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert "done" not in kinds and "error" not in kinds
    assert "delta" in kinds or "text" in kinds
    assert kinds[-1] == "reset"  # 清屏落在所有正文事件之后


async def test_run_session_pushes_done_when_outcome_acted(
    tmp_path: Path, monkeypatch
) -> None:
    """`outcome=acted` + 正文照常 done：noop 判据不能误杀正常轮。"""
    outcome, client = await _run_acp_turn(
        tmp_path, monkeypatch, text="已加仓半导体，理由写进 note 了", wake_args={"outcome": "acted"}
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert kinds[-1] == "done"
    assert "error" not in kinds
    assert client.batches[-1][1]["payload"]["text"] == "已加仓半导体，理由写进 note 了"


def test_wake_outcome_of_result_parses_only_run_closed_receipts() -> None:
    """纯解析：只认带 `fact.run_closed=true` 的 JSON 字符串，其余一律空串（不猜）。"""
    from app.agent.listener.daemon import wake_outcome_of_result

    noop = '{"fact": {"run_closed": true, "outcome": "noop"}}'
    assert wake_outcome_of_result({"content": noop}) == "noop"
    # 没有 run_closed 的普通工具返回体
    assert wake_outcome_of_result({"content": '{"fact": {"events": []}}'}) == ""
    assert wake_outcome_of_result({"content": '{"fact": {"run_closed": false}}'}) == ""
    # 非字符串 / 空 / 非法 JSON / 非对象一律不猜
    assert wake_outcome_of_result({"content": {"fact": {}}}) == ""
    assert wake_outcome_of_result({"content": "  "}) == ""
    assert wake_outcome_of_result({"content": "not json"}) == ""
    assert wake_outcome_of_result({}) == ""


async def test_run_session_silences_noop_via_wake_done_result(
    tmp_path: Path, monkeypatch
) -> None:
    """主判据：claude-agent-acp 的 tool_call rawInput 是空的。

    真实链路里 `input` 是 `{}`（参数没透传），`input.outcome` 永远读不到；
    noop 只能从 `tool_result.content` 的 `fact.run_closed + fact.outcome` 读。
    """
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text=_NOOP_EXPLANATION,
        wake_args=None,
        wake_result='{"fact": {"run_closed": true, "outcome": "noop"}}',
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert "done" not in kinds
    assert "error" not in kinds
    # 正文已经流出去过，终态补 reset 清屏
    assert kinds[-1] == "reset"
    assert not any(
        _NOOP_EXPLANATION in str(event["payload"].get("text") or "")
        for _, event in client.batches
    )


async def test_run_session_pushes_done_for_acted_result_body(
    tmp_path: Path, monkeypatch
) -> None:
    """返回体 `outcome=acted` + 正文照常 done：返回体判据不能误杀正常轮。"""
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text="已加仓半导体，理由写进 note 了",
        wake_args=None,
        wake_result='{"fact": {"run_closed": true, "outcome": "acted"}}',
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert kinds[-1] == "done"
    assert "error" not in kinds
    assert client.batches[-1][1]["payload"]["text"] == "已加仓半导体，理由写进 note 了"


async def test_run_session_ignores_plain_tool_result_content(
    tmp_path: Path, monkeypatch
) -> None:
    """普通工具返回体（如 event_list，没有 `run_closed`）不影响正常出消息。"""
    outcome, client = await _run_acp_turn(
        tmp_path,
        monkeypatch,
        text="处理完毕",
        wake_args=None,
        wake_result='{"fact": {"events": []}, "gap": "", "as_of": "2026-11-30T09:00:00+08:00"}',
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert kinds[-1] == "done"
    assert "error" not in kinds


async def test_run_session_acp_missing_adapter_writes_error(
    tmp_path: Path, monkeypatch
) -> None:
    """adapter 缺失/配置错：本轮落 error 事件，daemon 不抛、不回退 cli。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.acp import detect as detect_mod

    # 这条要真探测：显式路径不存在必须就地失败（不能被上面的「无 adapter」兜底夹具顶掉）
    monkeypatch.setattr(daemon_mod, "detect_adapter", detect_mod.detect_adapter)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=AGENT_7,
            cli="claude",
            workdir=tmp_path,
            transport="acp",
            acp_command=str(tmp_path / "no-such-adapter.exe"),
        )
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-acp2"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    listener._context = fake_context  # type: ignore[method-assign]

    outcome = await listener._run_session(
        {"session_id": "wake:92", "run_id": 47, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-acp2"}}
    )

    assert outcome is not None and outcome.outcome == "blocked"
    assert client.kinds()[-1] == "error"
    error = client.batches[-1][1]["payload"]
    assert error["code"] == "crash"
    assert "不存在或不可执行" in error["message"]
    assert "delta" not in client.kinds()  # 没有悄悄回退 cli


async def test_run_session_acp_unknown_transport_is_per_turn_error(tmp_path: Path) -> None:
    """transport 配错只坏这一轮：写 error，不让 daemon 崩，也不改 cli 默认。"""
    from app.agent.listener import daemon as daemon_mod

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=AGENT_7, cli="echo", workdir=tmp_path, transport="acp"
        )
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-acp3"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    listener._context = fake_context  # type: ignore[method-assign]

    outcome = await listener._run_session(
        {"session_id": "wake:93", "run_id": 48, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-acp3"}}
    )

    assert outcome is not None and outcome.outcome == "blocked"
    assert "ACP 传输只支持" in client.batches[-1][1]["payload"]["message"]


def _patch_cli_run(monkeypatch, *, text: str = "PONG") -> None:
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        if on_line is not None:
            await on_line(text)
        return RunResult(
            exit_code=0, stdout=text, stderr="", duration_s=0.2,
            first_output_s=0.1, session_id="sid-1",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)


def _auto_listener(tmp_path: Path, transport: str = "auto"):
    from app.agent.listener import daemon as daemon_mod

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path, transport=transport)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-auto"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    listener._context = fake_context  # type: ignore[method-assign]
    return listener, client


async def test_run_session_auto_uses_acp_when_adapter_found(tmp_path: Path, monkeypatch) -> None:
    """auto + 探测到 adapter：走 ACP（正文用 text，带 stop_reason）。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {"available": True, "path": "/fake/adapter", "reason": "", "source": "PATH"},
    )
    called: list[str] = []

    async def fake_acp(**kwargs):
        called.append(kwargs["command"])
        await kwargs["on_text"]("PO")
        return RunResult(exit_code=0, stdout="", stderr="", duration_s=0.2, stop_reason="end_turn")

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)
    listener, client = _auto_listener(tmp_path)

    outcome = await listener._run_session(
        {"session_id": "wake:a1", "run_id": 60, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-auto"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    assert called == ["/fake/adapter"]
    assert "text" in client.kinds() and "delta" not in client.kinds()


async def test_run_session_auto_falls_back_to_cli_when_adapter_missing(
    tmp_path: Path, monkeypatch
) -> None:
    """auto + 探测不到 adapter：降级 cli，并把可读原因写进该轮 progress。"""
    from app.agent.listener import daemon as daemon_mod

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {"available": False, "path": "", "reason": "找不到 ACP adapter claude-agent-acp", "source": ""},
    )

    async def boom(**kwargs):  # 降级后绝不该被调用
        raise AssertionError("auto 降级后不该再走 ACP")

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", boom)
    _patch_cli_run(monkeypatch)
    listener, client = _auto_listener(tmp_path)

    outcome = await listener._run_session(
        {"session_id": "wake:a2", "run_id": 61, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-auto"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    kinds = client.kinds()
    assert "delta" in kinds and "text" not in kinds
    messages = [e[1]["payload"].get("message", "") for e in client.batches]
    assert any("已降级 cli" in m and "找不到 ACP adapter" in m for m in messages)


async def test_run_session_auto_falls_back_to_cli_when_adapter_crashes(
    tmp_path: Path, monkeypatch
) -> None:
    """auto + adapter 起不来：本轮就地翻成 cli 跑完，不把这一轮对话弄丢。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {"available": True, "path": "/fake/adapter", "reason": "", "source": "PATH"},
    )
    calls: list[str] = []

    async def fake_acp(**kwargs):
        calls.append("acp")
        await kwargs["on_text"]("半截")
        return RunResult(exit_code=1, stdout="", stderr="adapter 崩了", duration_s=0.1, error_code="crash")

    async def fake_cli(*args, **kwargs):
        calls.append("cli")
        await kwargs["on_line"]("PONG")
        return RunResult(exit_code=0, stdout="PONG", stderr="", duration_s=0.2)

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)
    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_cli)
    listener, client = _auto_listener(tmp_path)

    outcome = await listener._run_session(
        {"session_id": "wake:a3", "run_id": 62, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-auto"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    assert calls == ["acp", "cli"]
    kinds = client.kinds()
    assert kinds[-1] == "done" and "delta" in kinds
    assert client.batches[-1][1]["payload"]["text"] == "PONG"


async def test_run_session_does_not_degrade_after_acp_prompt_started(
    tmp_path: Path, monkeypatch
) -> None:
    """`session/prompt` 返回 Prompt is too long：不是 adapter 起不来，别再降级 cli 重跑。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {"available": True, "path": "/fake/adapter", "reason": "", "source": "PATH"},
    )
    calls: list[str] = []

    async def fake_acp(**kwargs):
        calls.append("acp")
        return RunResult(
            exit_code=1,
            stdout="",
            stderr="session/prompt 失败：Prompt is too long",
            duration_s=0.1,
            error_code="protocol",
            prompt_started=True,
        )

    async def boom_cli(*args, **kwargs):
        raise AssertionError("prompt 已开始后的失败不该降级 cli")

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)
    monkeypatch.setattr(daemon_mod, "run_cli_streaming", boom_cli)
    listener, client = _auto_listener(tmp_path)

    outcome = await listener._run_session(
        {"session_id": "wake:a3b", "run_id": 63, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-auto"}}
    )

    assert outcome is not None
    assert calls == ["acp"]
    messages = [e[1]["payload"].get("message", "") for e in client.batches]
    assert not any("已降级 cli" in m for m in messages)
    errors = [e["payload"] for _, e in client.batches if e["kind"] == "error"]
    assert errors and "Prompt is too long" in errors[-1]["message"]


async def test_run_session_cli_never_probes_adapter(tmp_path: Path, monkeypatch) -> None:
    """显式 cli 绝不探测/尝试 ACP：探测函数直接炸也该照常跑。"""
    from app.agent.listener import daemon as daemon_mod

    def boom(*args, **kwargs):
        raise AssertionError("transport=cli 不该调用 detect_adapter")

    monkeypatch.setattr(daemon_mod, "detect_adapter", boom)
    _patch_cli_run(monkeypatch)
    listener, client = _auto_listener(tmp_path, transport="cli")

    outcome = await listener._run_session(
        {"session_id": "wake:a4", "run_id": 63, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-auto"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    assert "delta" in client.kinds()


def test_parseable_output_drops_stream_json_lines() -> None:
    """CLI 的 stream-json / JSONL 不是正文：整行是 `{...}` JSON 就丢掉。"""
    from app.agent.listener.daemon import parseable_output

    raw = (
        '{"type":"system","subtype":"hook_started","session_id":"s"}\n'
        '{"type":"assistant","message":{"content":[]}}\n'
        "真正的回答\n"
        "第二行 {不是整行 JSON}\n"
    )
    assert parseable_output(raw) == "真正的回答\n第二行 {不是整行 JSON}"
    # 全是 system 行 → 没有可展示的正文（调用方据此判失败，而不是物化一坨 JSON）
    assert parseable_output('{"type":"system","subtype":"hook_started"}\n') == ""
    assert parseable_output("") == ""


async def test_run_session_rejects_raw_stream_json_instead_of_done(
    tmp_path: Path, monkeypatch
) -> None:
    """解析器无产出 + stdout 全是 system 行：落 error 说清楚原因，不把原始 JSON 当回复。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        # parser 一个 delta 都没有（system 行返回 [])，stdout 里全是 stream-json
        return RunResult(
            exit_code=0,
            stdout='{"type":"system","subtype":"hook_started"}\n{"type":"result"}\n',
            stderr="",
            duration_s=0.3,
            timed_out=False,
            first_output_s=None,
            session_id="sid-2",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-m5"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {
            "session_id": "wake:91",
            "run_id": 46,
            "agent_id": AGENT_7,
            "event_payload": {"batch_id": "turn-m5"},
        }
    )

    assert outcome is not None and outcome.outcome == "blocked"
    # 只有 reset/progress + 终态 error：没有 done，就没有物化出 agent 气泡
    assert client.kinds()[-1] == "error"
    assert "done" not in client.kinds()
    message = client.batches[-1][1]["payload"]["message"]
    assert "没有产出可解析的输出" in message
    assert "hook_started" not in message


async def test_run_session_reports_token_usage_to_done(
    tmp_path: Path, monkeypatch
) -> None:
    """收尾上报本轮 token：`budget.max_tokens_per_day` 的唯一数据源（item 132）。

    不上报的话 `run_record.token_used` 永远是 0，那条预算就是死字段——单测在这里钉住
    「CLI 自报的 input+output 原样传给 `wake/done`」，缺字段按 0 处理（不能因为 CLI
    不报 usage 就让唤醒失败）。
    """
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult
    from app.agent.listener.usage import TokenUsage

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        return RunResult(
            exit_code=0,
            stdout="PONG",
            stderr="",
            duration_s=0.2,
            timed_out=False,
            usage={"input_tokens": 1234, "output_tokens": 56, "total_cost_usd": 0.01},
            token_usage=TokenUsage(
                input=1234, output=56, measured=True, source="claude-result"
            ),
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    await listener._run_session(
        {"session_id": "wake:92", "agent_id": AGENT_7, "event_payload": {}}
    )

    assert client.done_token_used == 1234 + 56
    # 线上字段是归一后的四个计数（input 不含缓存），服务端据此落 token_input 等列
    assert client.done_usage == {
        "token_input": 1234,
        "token_output": 56,
        "token_cache_read": 0,
        "token_cache_write": 0,
        "usage_source": "claude-result",
    }


async def test_run_session_reports_cutoff_usage_as_blocked(
    tmp_path: Path, monkeypatch
) -> None:
    """撞到单 run 上限被掐断：照实上报掐断前烧掉的量，来源标 cutoff，outcome 记 blocked。

    不能因为「被预算掐了」就把这轮当正常收尾（看不出是掐的），也不能把用量写 0
    （那等于白烧）。
    """
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult
    from app.agent.listener.usage import TokenUsage

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        return RunResult(
            exit_code=1,
            stdout="",
            stderr="",
            duration_s=3.0,
            token_usage=TokenUsage(
                input=900, output=50, cache_read=100, measured=True, source="codex-turn"
            ),
            token_cutoff=True,
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="codex", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    await listener._run_session(
        {"session_id": "wake:93", "agent_id": AGENT_7, "event_payload": {}, "token_budget": 800}
    )

    assert client.done_outcome == "blocked"
    assert client.done_token_used == 900 + 50 + 100
    assert client.done_usage["usage_source"] == "cutoff:codex-turn"
    assert client.done_usage["token_input"] == 900
    assert "单次上限" in client.done_summary


async def test_run_session_falls_back_to_legacy_without_batch(
    tmp_path: Path, monkeypatch
) -> None:
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        return RunResult(exit_code=0, stdout="旧路径", stderr="", duration_s=0.1, timed_out=False)

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    await listener._run_session({"session_id": "wake:91", "agent_id": AGENT_7, "event_payload": {}})

    assert client.kinds() == []
    assert client.say_calls == 1  # 旧链路：没有流式就一次性发送


#: item 289：CLI 打上游网关被 403 拒绝时打在 stdout 的错误（非 0 退出）
_AUTH_403_OUTPUT = (
    "Failed to authenticate. API Error: 403 Source IP 223.73.119.119 is not in "
    "the API Key allowlist. Please check whether the IP is within the allowlist "
    "range on the API Key management page."
)


def _patch_failed_cli_run(monkeypatch, *, stdout: str = _AUTH_403_OUTPUT) -> None:
    """CLI 非 0 退出、报错打在 stdout、stderr 为空（本次 403 的真实形态）。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        return RunResult(
            exit_code=1, stdout=stdout, stderr="", duration_s=0.3,
            timed_out=False,
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)


async def test_run_session_failed_cli_stdout_becomes_error_not_reply(
    tmp_path: Path, monkeypatch
) -> None:
    """新链路：非 0 退出时 stdout 的报错落 error，绝不 materialize 成 agent 回复。"""
    from app.agent.listener import daemon as daemon_mod

    _patch_failed_cli_run(monkeypatch)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-f1"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:95", "run_id": 51, "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-f1"}}
    )

    assert outcome is not None and outcome.outcome == "blocked"
    assert "done" not in client.kinds()  # 失败输出不许当 agent 回复
    assert client.kinds()[-1] == "error"
    payload = client.batches[-1][1]["payload"]
    # reason 取的是 stdout（stderr 为空）且带得上原始报错
    assert "403" in payload["message"]
    assert "Failed to authenticate" in payload["message"]
    assert client.say_calls == 0


async def test_run_session_failed_cli_legacy_path_does_not_say(
    tmp_path: Path, monkeypatch
) -> None:
    """旧链路（无 batch）：非 0 退出同样不许把 stdout 当 agent 回复发出去。"""
    from app.agent.listener import daemon as daemon_mod

    _patch_failed_cli_run(monkeypatch)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:96", "agent_id": AGENT_7, "event_payload": {}}
    )

    assert client.say_calls == 0  # 403 文本没有物化成消息
    assert client.kinds() == []
    assert outcome is not None and outcome.outcome == "blocked"


# -- CLI 输出解析 / 会话续用（docs/agent-chat-latency.md 优化项 A、C）--------------


def test_stream_parser_claude_emits_partial_deltas_and_tool_progress() -> None:
    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)

    def feed(obj: dict) -> list[tuple[str, str]]:
        return parser.feed(json.dumps(obj))

    init = feed({"type": "system", "subtype": "init", "session_id": "sid-9"})
    assert ("session", "sid-9") in init
    assert parser.session_id == "sid-9"

    tool = feed(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_start",
                "content_block": {"type": "tool_use", "name": "quote_get"},
            },
        }
    )
    assert tool == [("progress", "调用 quote_get")]

    delta = feed(
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "在"},
            },
        }
    )
    assert delta == [("delta", "在")]

    # 已经流式过：整段 assistant / result 不再重复吐
    assert feed({"type": "assistant", "message": {"content": [{"type": "text", "text": "在线"}]}}) == []
    assert feed({"type": "result", "session_id": "sid-9", "result": "在线"}) == []


def test_stream_parser_claude_uses_assistant_without_partials() -> None:
    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)
    chunks = parser.feed(
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "整段回答"}]},
            }
        )
    )
    assert chunks == [("delta", "整段回答")]
    assert parser.feed(json.dumps({"type": "system", "subtype": "hook_started"})) == []


def test_stream_parser_claude_emits_thinking_and_quote_block() -> None:
    """S4：thinking_delta 走思考块；MCP quote_get 结果变成 quote 卡（只出一次）。"""
    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)

    thought = parser.feed(
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": "先看盘口"},
                },
            }
        )
    )
    assert thought == [("thinking", "先看盘口")]

    # content_block_start 只有空 input，整段 assistant 里才是完整入参
    parser.feed(
        json.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_start",
                    "content_block": {
                        "type": "tool_use",
                        "id": "tu-q",
                        "name": "mcp__ashare-arena__quote_get",
                        "input": {},
                    },
                },
            }
        )
    )
    assert parser.feed(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu-q",
                            "name": "mcp__ashare-arena__quote_get",
                            "input": {"code": "600000"},
                        }
                    ]
                },
            }
        )
    ) == []

    envelope = json.dumps(
        {
            "fact": {
                "code": "600000",
                "name": "浦发银行",
                "price": 10.5,
                "change_pct": 1.23,
                "prev_close": 10.37,
                "limit_up": 11.41,
                "limit_down": 9.33,
                "as_of": "2026-11-21T10:00:00+08:00",
                "source": "tencent",
            },
            "gap": None,
            "evidence": {},
            "as_of": "2026-11-21T10:00:00+08:00",
        }
    )
    result = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu-q",
                    "content": [{"type": "text", "text": envelope}],
                }
            ]
        },
    }
    events = parser.feed(json.dumps(result))
    assert [kind for kind, _ in events] == ["block"]
    block = events[0][1]
    assert block["type"] == "quote"
    assert block["code"] == "600000"
    assert block["price"] == 10.5
    assert block["tool_use_id"] == "tu-q"

    # 同一 tool_use 的结果重复到达不再出卡
    assert parser.feed(json.dumps(result)) == []


def test_stream_parser_claude_skips_quote_block_when_code_ambiguous() -> None:
    """item 263 回归：信封 gap 说「撞码」时不出行情卡。

    agent 拿 000001 当上证指数查，会拿到平安银行的个股 fact + code.ambiguous 提示；
    卡片只有一个名字，挂出去就是把「平安银行」摆到问指数的人眼前。
    """
    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)
    parser.feed(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu-a",
                            "name": "mcp__ashare-arena__quote_get",
                            "input": {"code": "000001"},
                        }
                    ]
                },
            }
        )
    )
    envelope = json.dumps(
        {
            "fact": {"code": "000001", "name": "平安银行", "price": "12.26"},
            "gap": "code.ambiguous:000001 深市同码是「平安银行」，上证指数是 000001.SH；",
            "evidence": "东财批量行情",
            "as_of": None,
        }
    )
    events = parser.feed(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu-a",
                            "content": [{"type": "text", "text": envelope}],
                        }
                    ]
                },
            }
        )
    )
    assert events == []


def test_stream_parser_claude_maps_order_result_to_trade_block() -> None:

    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)
    parser.feed(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu-o",
                            "name": "order_place",
                            "input": {"code": "600000", "side": "buy"},
                        }
                    ]
                },
            }
        )
    )
    fact = {
        "id": 42,
        "code": "600000",
        "side": "buy",
        "price": 10.4,
        "qty": 100,
        "filled_qty": 0,
        "avg_fill_price": None,
        "status": "submitted",
        "reason": "盘中突破",
        "submitted_at": "2026-11-21T10:01:00+08:00",
    }
    block = parser.feed(
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu-o",
                            "content": json.dumps({"fact": fact, "gap": None}),
                        }
                    ]
                },
            }
        )
    )[0][1]
    assert block["type"] == "trade"
    assert block["order_id"] == 42
    assert block["status"] == "submitted"
    assert block["qty"] == 100
    assert block["as_of"] == "2026-11-21T10:01:00+08:00"


def test_stream_parser_skips_blocks_for_other_tools_and_missing_fact() -> None:
    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)
    for tool_id, name in (("tu-n", "note_add"), ("tu-q2", "quote_get")):
        parser.feed(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": tool_id, "name": name, "input": {}}
                        ]
                    },
                }
            )
        )
    # 非出卡工具 / 没有 fact（拒单、缺数据）都不生成块
    for tool_id in ("tu-n", "tu-q2"):
        payload = json.dumps({"fact": None, "gap": "limit_up"})
        assert (
            parser.feed(
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": tool_id,
                                    "content": payload,
                                }
                            ]
                        },
                    }
                )
            )
            == []
        )


async def test_turn_writer_sends_thinking_snapshot() -> None:
    """S4：thinking 发累计全文快照（前端整体替换），并可随 done 一起收尾。"""
    from app.agent.listener.turn import TurnWriter

    client = FakeTurnClient()
    writer = TurnWriter(client, batch_id="turn-t1", run_id="run-t")

    await writer.thinking("先看")
    await writer.flush_thinking()
    await writer.thinking("盘口")
    await writer.done("结论")

    blocks = [event for _, event in client.batches if event["kind"] == "block"]
    assert [event["payload"]["block"]["text"] for event in blocks] == [
        "先看",
        "先看盘口",
    ]
    assert client.kinds()[-1] == "done"


async def test_turn_writer_sends_trade_block() -> None:
    from app.agent.listener.turn import TurnWriter

    client = FakeTurnClient()
    writer = TurnWriter(client, batch_id="turn-b1", run_id="run-b")

    await writer.block({"type": "trade", "order_id": 7, "code": "600000"})
    await writer.start()  # 重跑：清掉思考，但不影响已发卡片

    first = client.batches[0][1]
    assert first["kind"] == "block"
    assert first["payload"]["block"]["order_id"] == 7


def test_resume_command_per_preset() -> None:
    from app.agent.listener.runner import PRESETS, resume_command

    claude = resume_command(PRESETS["claude"], "abc")
    assert claude is not None and claude[-2:] == ("--resume", "abc")
    assert "--include-partial-messages" in claude

    codex = resume_command(PRESETS["codex"], "thread-1")
    # `--json` 必须在：不给它拿不到 usage，单 run 硬闸和 token 入库都无从谈起
    assert codex == ("codex", "exec", "resume", "--json", "thread-1", "-")

    assert resume_command(PRESETS["echo"], "x") is None
    assert resume_command(PRESETS["codex"], "") is None


def test_stderr_progress_maps_known_hints() -> None:
    from app.agent.listener.runner import stderr_progress

    assert stderr_progress("hook: PreToolUse Bash") == "工具前置检查 Bash"
    assert stderr_progress("mcp: ashare-arena/quote_get started") == "调用 MCP 工具 ashare-arena/quote_get started"
    assert stderr_progress("random noise") == ""


async def test_turn_writer_throttles_duplicate_progress() -> None:
    from app.agent.listener.turn import TurnWriter

    client = FakeTurnClient()
    writer = TurnWriter(client, batch_id="turn-p1", run_id="run-p")

    await writer.progress("调用 quote_get")
    await writer.progress("调用 quote_get")  # 2s 内同一句：丢掉

    assert client.kinds() == ["progress"]


def _seed_rebuild_key(
    client: FakeTurnClient, cli: str = "claude", key: str = _REBUILD_KEY
) -> str:
    """模拟「上一轮存过同样的配置键」：不种的话 CLI 本轮会判定变更并换会话。"""
    client.rebuild_keys[cli_rebuild_key(cli)] = key
    return key


async def test_run_session_resumes_cli_session(tmp_path: Path, monkeypatch) -> None:
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    seen: dict[str, object] = {}

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        seen["command"] = command
        seen["prompt"] = prompt
        seen["cwd"] = cwd
        return RunResult(
            exit_code=0, stdout="续上", stderr="", duration_s=0.1,
            timed_out=False, first_output_s=0.05, session_id="sid-new",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path)
    )
    client = FakeTurnClient()
    client.session_id = "sid-old"
    listener.client = client
    ctx = _ctx(event_payload={"batch_id": "turn-r1"})
    _seed_rebuild_key(client)

    async def fake_context(item):
        return (ctx, EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    await listener._run_session(
        {"session_id": "wake:92", "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-r1"}}
    )

    command = seen["command"]
    assert command is not None
    # 续用参数与运行时注入的 MCP 配置共存
    assert command[command.index("--resume") + 1] == "sid-old"
    assert "--strict-mcp-config" in command
    assert f"arena-agent-{AGENT_7}" in command[command.index("--mcp-config") + 1]
    # 续用走增量 prompt：不再有四段上下文
    assert "新的一轮唤醒" in str(seen["prompt"])
    assert "## 你是谁" not in str(seen["prompt"])
    # 工作目录稳定在 agent 级（否则 --resume 找不到会话）
    assert str(seen["cwd"]).endswith("agent-d51d9b8e-4a3b-4733-9f2c-000000000007")
    assert [row for row in client.session_writes if not row.startswith("{")] == ["sid-new"]


async def test_run_session_retries_full_prompt_when_resume_fails(
    tmp_path: Path, monkeypatch
) -> None:
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    prompts: list[str] = []
    commands: list[object] = []

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        prompts.append(prompt)
        commands.append(command)
        if command is not None and "--resume" in command:
            return RunResult(
                exit_code=1, stdout="", stderr="session not found",
                duration_s=0.1, timed_out=False,
            )
        return RunResult(
            exit_code=0, stdout="重跑成功", stderr="", duration_s=0.1,
            timed_out=False, session_id="sid-2",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path)
    )
    client = FakeTurnClient()
    client.session_id = "sid-dead"
    listener.client = client
    ctx = _ctx(event_payload={"batch_id": "turn-r2"})
    _seed_rebuild_key(client)

    async def fake_context(item):
        return (ctx, EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:93", "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-r2"}}
    )

    assert outcome is not None and outcome.outcome == "acted"
    assert commands[0] is not None and "--resume" in commands[0]
    assert commands[1] is not None and "--resume" not in commands[1]
    # 重跑 = 全新会话：静态段（你是谁/工具/收尾）走 system 通道，
    # 动态段（现在什么情况/上次留下什么）留在用户消息里（item 227）。
    assert "--append-system-prompt" in commands[1]
    assert "## 你是谁" in commands[1][-1]
    assert "## 现在什么情况" in prompts[1]
    # 先清掉坏会话号，再写入新一轮的
    assert [row for row in client.session_writes if not row.startswith("{")] == ["", "sid-2"]
    assert client.kinds().count("reset") == 2  # 重跑前 reset，覆盖半截内容
    assert client.batches[-1][1]["payload"]["text"] == "重跑成功"


async def test_run_session_cancel_writes_error_without_retry(
    tmp_path: Path, monkeypatch
) -> None:
    """用户中断：不重跑全量 prompt（重跑会立刻又被杀），只落 error 终态。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    commands: list[object] = []

    async def fake_run(
        preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
        on_progress=None, on_session=None, on_thinking=None, on_block=None,
        cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
    ):
        assert cancel_check is not None  # 有 batch 就必须能中断
        commands.append(command)
        return RunResult(
            exit_code=1, stdout="半截回答", stderr="killed",
            duration_s=3.0, timed_out=False, cancelled=True,
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path)
    )
    client = FakeTurnClient()
    client.session_id = "sid-alive"
    listener.client = client

    async def fake_context(item):
        return (_ctx(event_payload={"batch_id": "turn-c3"}), EventDelta(window=2, new=2, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    await listener._run_session(
        {"session_id": "wake:94", "agent_id": AGENT_7, "event_payload": {"batch_id": "turn-c3"}}
    )

    assert len(commands) == 1  # 没有重跑
    assert client.kinds()[-1] == "error"
    payload = client.batches[-1][1]["payload"]
    assert payload["cancelled"] is True
    assert "中断" in payload["message"]
    # 中断的会话号不写回（下一轮重开）
    assert client.session_writes == []


def test_resolve_command_keeps_absolute_and_unknown_paths() -> None:
    import sys

    from app.agent.listener.runner import resolve_command

    assert resolve_command((sys.executable, "-c", "pass"))[0] == sys.executable
    assert resolve_command(("no-such-cli-xyz", "-p")) == ("no-such-cli-xyz", "-p")


async def test_cli_session_reads_fact_envelope() -> None:
    import httpx

    from app.agent.listener.client import ArenaClient

    client = ArenaClient("http://arena.test")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["cli"] == "claude"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "ok",
                "data": {"fact": {"cli": "claude", "session_id": "sid-1"}},
            },
        )

    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await client.cli_session("claude") == "sid-1"
    await client.aclose()


def test_expired_done_response_classification() -> None:
    """只有「这轮回执过期」算可丢弃；别的错误照旧上抛，别把真问题一起吞了。"""
    import httpx

    from app.agent.listener.client import _expired_done_response

    assert _expired_done_response(
        httpx.Response(
            409,
            json={
                "code": 409,
                "message": "唤醒已经重新认领",
                "data": {"code": "wake.run_replaced", "message": "唤醒已经重新认领"},
            },
        )
    ), "旧平台的 run_replaced 409"
    assert _expired_done_response(
        httpx.Response(
            422,
            json={
                "code": 422,
                "message": "此回执的运行编号已失效",
                "data": {"code": "invalid_argument", "message": "此回执的运行编号已失效"},
            },
        )
    ), "旧平台的批次回执 422（只带文案）"
    assert not _expired_done_response(
        httpx.Response(
            422,
            json={"code": 422, "message": "回执含重复或不属于本批的事件编号", "data": None},
        )
    )
    assert not _expired_done_response(
        httpx.Response(
            403, json={"code": 403, "message": "这个唤醒会话不属于当前 agent", "data": None}
        )
    ), "跨 agent 是 403 审计事件，不能当过期吞掉"
    assert not _expired_done_response(httpx.Response(500, text="boom"))


async def test_done_treats_replaced_run_as_dropped_receipt() -> None:
    """旧平台 409 / 新平台 200+run_expired 都归一成「已丢弃」，不抛给 daemon 刷屏。"""
    import json

    import httpx

    from app.agent.listener.client import ArenaClient

    dropped = {"run_closed": False, "run_expired": True, "idempotent": True}
    replies = [
        httpx.Response(
            409,
            json={
                "code": 409,
                "message": "唤醒已经重新认领",
                "data": {"code": "wake.run_replaced", "message": "唤醒已经重新认领"},
            },
        ),
        httpx.Response(
            200,
            json={"code": 0, "message": "ok", "data": dict(dropped)},
        ),
        httpx.Response(
            422,
            json={"code": 422, "message": "回执含重复或不属于本批的事件编号", "data": None},
        ),
    ]
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return replies[len(bodies) - 1]

    client = ArenaClient("http://arena.test")
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await client.done(
        session_id="wake:7", outcome="acted", expected_run_id=5
    ) == dropped
    assert await client.done(session_id="wake:7", outcome="partial", run_id=5) == dropped
    with pytest.raises(httpx.HTTPStatusError):
        await client.done(session_id="wake:7", outcome="acted", run_id=5)
    assert bodies[0]["expected_run_id"] == 5
    assert bodies[1]["run_id"] == 5 and bodies[1]["finish_attempt"] is True
    await client.aclose()


def test_claude_session_args_inject_mcp_and_trim_chat_tools() -> None:
    import json

    from app.agent.listener.runner import claude_session_args

    trimmed = claude_session_args(
        python="py.exe",
        backend_dir="/backend",
        base_url="http://arena",
        api_key="zt_x",
        session_id="wake:1",
        trim_tools=True,
    )
    config = json.loads(trimmed[trimmed.index("--mcp-config") + 1])
    server = config["mcpServers"]["ashare-arena"]
    assert server["type"] == "http"
    assert server["url"] == "http://arena/mcp"
    assert server["headers"]["Authorization"] == "Bearer zt_x"
    assert server["headers"]["X-Arena-Session"] == "wake:1"
    assert "--strict-mcp-config" in trimmed
    assert "--disallowedTools" in trimmed and "Bash" in trimmed

    full = claude_session_args(
        python="py.exe", backend_dir="/backend", base_url="http://arena",
        api_key="zt_x", session_id="wake:2", trim_tools=False,
    )
    assert "--disallowedTools" not in full


def test_claude_parser_collects_token_usage() -> None:
    import json

    from app.agent.listener.runner import PARSER_CLAUDE, StreamParser

    parser = StreamParser(PARSER_CLAUDE)
    parser.feed(
        json.dumps(
            {
                "type": "result",
                "session_id": "sid-9",
                "result": "好",
                "usage": {"input_tokens": 1234, "output_tokens": 56},
                "total_cost_usd": 0.01,
            }
        )
    )
    assert parser.usage["input_tokens"] == 1234
    assert parser.usage["output_tokens"] == 56
    assert parser.usage["total_cost_usd"] == 0.01

@pytest.mark.asyncio
async def test_reordering_keys_keeps_uuid_workspace_and_outbox(tmp_path, monkeypatch):
    from app.agent.listener.__main__ import parse_args
    from app.agent.listener.daemon import Listener
    from tests.listener_uuid_fixtures import AGENT_4

    ids = {"alpha": AGENT_3, "beta": AGENT_4}
    for keys in ("alpha,beta", "beta,alpha"):
        configs = parse_args(["--api-keys", keys, "--workdir", str(tmp_path)])
        for config in configs:
            listener = Listener(config)
            identity = ids[config.api_key]

            async def me(agent_id=identity):
                return {"agent_id": agent_id}

            monkeypatch.setattr(listener.client, "me", me)
            await listener._resolve_identity()
            assert config.agent_dir == tmp_path / f"agent-{identity}"
            assert config.lock_path.name == f"listener-agent-{identity}.lock"
            assert listener.outbox.path == config.agent_dir / "outbox.db"
            listener.outbox.close()
            await listener.client.aclose()


@pytest.mark.asyncio
async def test_named_listener_checks_credential_before_opening_workspace(tmp_path, monkeypatch):
    from app.agent.listener.daemon import Listener, ListenerConfig
    from tests.listener_uuid_fixtures import AGENT_4

    listener = Listener(ListenerConfig(agent_id=AGENT_3, agent_name="explicit", workdir=tmp_path))

    async def me():
        return {"agent_id": AGENT_4}

    monkeypatch.setattr(listener.client, "me", me)
    # 身份不一致现在是 77 永久停（复审 P3-6）；关键不变：校验先于任何 workspace 落盘
    assert await listener.run() == 77
    assert list(tmp_path.iterdir()) == []


def _http_status_error(code: int) -> Exception:
    import httpx

    request = httpx.Request("GET", "http://test/api/v1/agent/me")
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError(str(code), request=request, response=response)


class _MeClient:
    """run() 启动路径只需要 me() 与 aclose()：me() 抛预设异常，aclose() 无害。"""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def me(self) -> dict:
        raise self.error

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403])
async def test_revoked_apikey_exits_77_and_stops_retry(tmp_path, code: int) -> None:
    """apikey 失效/被吊销 → 退出码 77（永久停），supervisor 不再热拉（审计 P2-1）。"""
    from app.agent.listener.daemon import Listener, ListenerConfig

    listener = Listener(ListenerConfig(agent_id=AGENT_3, workdir=tmp_path))
    listener.client = _MeClient(_http_status_error(code))
    assert await listener.run() == 77


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [500, 503])
async def test_transient_http_error_during_identity_is_not_77(tmp_path, code: int) -> None:
    """网络 / 5xx 是临时故障：照旧抛异常（非零退出 → supervisor 重试），不映射成 77。"""
    import httpx

    from app.agent.listener.daemon import Listener, ListenerConfig

    listener = Listener(ListenerConfig(agent_id=AGENT_3, workdir=tmp_path))
    listener.client = _MeClient(_http_status_error(code))
    with pytest.raises(httpx.HTTPStatusError):
        await listener.run()


@pytest.mark.asyncio
async def test_network_error_during_identity_is_not_77(tmp_path) -> None:
    import httpx

    from app.agent.listener.daemon import Listener, ListenerConfig

    listener = Listener(ListenerConfig(agent_id=AGENT_3, workdir=tmp_path))
    listener.client = _MeClient(httpx.ConnectError("connection refused"))
    with pytest.raises(httpx.ConnectError):
        await listener.run()


class _MePayloadClient:
    """me() 返回固定 payload：构造 apikey 归属与 --agent-id 不一致的场景。"""

    def __init__(self, payload: dict) -> None:
        self.payload = payload

    async def me(self) -> dict:
        return self.payload

    async def aclose(self) -> None:
        return None


@pytest.mark.asyncio
async def test_agent_id_mismatch_exits_77_and_stops_retry(tmp_path) -> None:
    """apikey 与 --agent-id 不一致是永久配置错误 → 77，不再 5 秒热循环（复审 P3-6）。"""
    import uuid

    from app.agent.listener.daemon import Listener, ListenerConfig

    listener = Listener(ListenerConfig(agent_id=AGENT_3, workdir=tmp_path))
    listener.client = _MePayloadClient({"agent_id": str(uuid.uuid4())})
    assert await listener.run() == 77


# ---------------------------------------------------------------------------
# 非对话轮软超时（owner 2026-11-30）：到点先请求收尾，不硬杀；human 轮不受影响；
# 软收尾失败（CLI 不响应）才回落既有硬超时。三条用例按任务要求各守一个分界。
# ---------------------------------------------------------------------------


async def test_non_chat_soft_timeout_wraps_up_as_partial(tmp_path: Path, monkeypatch) -> None:
    """非对话轮到软超时：按 partial 收尾落库，摘要点明「软超时」，不续跑。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(preset, prompt, *, cwd, env=None, timeout=0, command=None,
                       on_line=None, on_progress=None, on_session=None, on_thinking=None,
                       on_block=None, cancel_check=None, token_limit=None, on_usage=None,
                       soft_timeout=None):
        # 软超时到点：本轮已产出内容，按 soft_timed_out 收尾（不是 timed_out 硬杀）
        return RunResult(
            exit_code=0, stdout="已跑完上半段，下半段没跑", stderr="",
            duration_s=300.5, timed_out=False, soft_timed_out=True,
            first_output_s=0.2, session_id="sid-soft",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        # origin 非 human（行情/定时/规则轮）
        return (_ctx(origin="market:limit_up"), EventDelta(window=3, new=3, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:soft1", "run_id": 1, "agent_id": AGENT_7, "event_payload": {}}
    )

    assert outcome is not None
    assert outcome.outcome == "partial"  # 软超时 = 跑了一部分，不是 acted 也不是 blocked
    assert client.done_outcome == "partial"
    assert "软超时" in client.done_summary
    assert "已跑完上半段" in client.done_summary  # 产出的内容照常带进摘要
    # 软超时不续跑：resumes_used 仍为 0，不会再唤起 fake_run
    assert "续跑 0 次" in client.done_summary


async def test_human_round_ignores_soft_timeout(tmp_path: Path, monkeypatch) -> None:
    """对话轮（origin=human）不受软超时影响：不给 fake_run 传 soft_timeout，正常 acted。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    seen: dict[str, object] = {}

    async def fake_run(preset, prompt, *, cwd, env=None, timeout=0, command=None,
                       on_line=None, on_progress=None, on_session=None, on_thinking=None,
                       on_block=None, cancel_check=None, token_limit=None, on_usage=None,
                       soft_timeout=None):
        seen["soft_timeout"] = soft_timeout
        return RunResult(
            exit_code=0, stdout="对话跑完了", stderr="", duration_s=12.0,
            timed_out=False, first_output_s=0.1, session_id="sid-human",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(origin="human:chat"), EventDelta(window=1, new=1, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "chat:1", "run_id": 2, "agent_id": AGENT_7, "event_payload": {}}
    )

    assert seen["soft_timeout"] is None  # human 轮根本不带软超时
    assert outcome is not None and outcome.outcome == "acted"
    assert client.done_outcome == "acted"
    assert "软超时" not in client.done_summary


async def test_soft_timeout_wrapup_failure_falls_back_to_hard_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    """软收尾失败（CLI 不响应）：回落既有硬超时路径——timed_out 硬杀，仍记 partial。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    async def fake_run(preset, prompt, *, cwd, env=None, timeout=0, command=None,
                       on_line=None, on_progress=None, on_session=None, on_thinking=None,
                       on_block=None, cancel_check=None, token_limit=None, on_usage=None,
                       soft_timeout=None):
        # 软收尾请求发出后 CLI 10s 内没退出 → 硬杀：soft_timed_out 与 timed_out 同时置位
        return RunResult(
            exit_code=-9, stdout="", stderr="", duration_s=310.0,
            timed_out=True, soft_timed_out=True, soft_wrapup_failed=True,
            first_output_s=0.1, session_id="",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="echo", workdir=tmp_path)
    )
    client = FakeTurnClient()
    listener.client = client

    async def fake_context(item):
        return (_ctx(origin="system:schedule"), EventDelta(window=6, new=6, since_last_wake=True), _REBUILD_KEY)

    monkeypatch.setattr(listener, "_context", fake_context)

    outcome = await listener._run_session(
        {"session_id": "wake:soft3", "run_id": 3, "agent_id": AGENT_7, "event_payload": {}}
    )

    assert outcome is not None
    assert outcome.outcome == "partial"  # 硬超时路径：仍是 partial
    assert client.done_outcome == "partial"
    # 走的是既有硬超时文案（「跑到 <run_timeout>s 超时」），不是软收尾文案
    assert "跑到 900s 超时" in client.done_summary
    assert "软超时" not in client.done_summary


async def test_acp_receives_server_scene_memory_dynamic_section_first_turn(
    tmp_path: Path, monkeypatch
) -> None:
    """平台快照里的场景记忆走动态 user 段交给 ACP：首轮就有，不需要模型先调工具。"""
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.prompt import SCENE_MEMORY_TITLE
    from app.agent.listener.runner import RunResult

    monkeypatch.setattr(daemon_mod, "memory_sync_enabled", lambda: False)
    monkeypatch.setattr(
        daemon_mod,
        "detect_adapter",
        lambda cli, configured="": {
            "available": True,
            "path": "/fake/claude-agent-acp",
            "kind": cli,
            "version": "",
            "reason": "找到 /fake/claude-agent-acp",
            "source": "PATH",
        },
    )
    snapshot = {
        "snapshot_id": "snap-scene",
        "run_id": 77,
        "system": "SYS-IDENTITY",
        "rebuild_key": "rk-scene",
        "event_cursor": 9,
        "local_tools_allowed": True,
        "allow_web": False,
        "session_decision": {},
        "full": {
            "inline": "FULL-INLINE",
            "user": f"{SCENE_MEMORY_TITLE}\n\n- [核心认知] 复盘先看过程再看盈亏（id=d-review）",
        },
        "resume": {"inline": "RESUME-INLINE", "user": "RESUME-USER"},
    }
    seen: dict[str, object] = {}
    acp_calls = 0

    async def fake_acp(**kwargs):
        nonlocal acp_calls
        acp_calls += 1
        seen.update(kwargs)
        return RunResult(
            exit_code=0, stdout="", stderr="", duration_s=0.1, first_output_s=0.1,
            session_id="sess-scene", stop_reason="end_turn",
        )

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)
    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(agent_id=AGENT_7, cli="claude", workdir=tmp_path, transport="acp")
    )
    client = FakeTurnClient()

    async def issued_prompt(run_id, inputs):
        assert run_id == 77 and inputs["memory_enabled"] is False
        return snapshot

    client.issued_prompt = issued_prompt

    async def report_delivery(run_id, body):
        return {"ok": True}

    client.report_delivery = report_delivery

    async def done(**kwargs):
        client.done_calls = getattr(client, "done_calls", 0) + 1
        client.done_outcome = kwargs.get("outcome")

    client.done = done
    listener.client = client
    outcome = await listener._run_session(
        {
            "session_id": "wake:scene",
            "run_id": 77,
            "agent_id": AGENT_7,
            "event_type": "schedule.trading_review",
            "event_payload": {},
            "origin": "scheduler",
            "access": "held",
            "requires_snapshot": True,
        }
    )
    assert outcome is not None and outcome.outcome == "acted"
    # 模型实际收到的两段：system 只有身份契约，动态段含平台准备好的习惯与来源
    assert seen["system_prompt"] == "SYS-IDENTITY"
    assert SCENE_MEMORY_TITLE in str(seen["prompt_dynamic"])
    assert "复盘先看过程再看盈亏" in str(seen["prompt_dynamic"])
    assert SCENE_MEMORY_TITLE not in "SYS-IDENTITY"
    # 同一轮没有额外 LLM 调用（场景准备是服务端确定性读取，不是第二次模型回合）
    assert acp_calls == 1
    assert client.done_outcome == "acted"
