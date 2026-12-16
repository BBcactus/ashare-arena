"""item 273 S1：会话重建判据从「static 文本哈希」换成 `rebuild_key`（配置指纹）。

owner 的要求没变（item 227 原话）：「每次新会话或切换会话时，system_prompt 只要添加
一次就够了，不然没法命中前缀缓存」。变的是**什么时候算「配置变了」**：

- 改前：静态文本哈希（role/playbook 文案里改一个字就换会话，白丢缓存）；
- 改后：`prompt.rebuild_fingerprint(me, competition_signature)`——只有权限边界
  （role_kind / trading_enabled / capabilities / mandate / 本机+出网闸 / owner /
  参赛关系 / 段配置）变了才换会话；文案微调与订阅、盯盘数走 `agent.config_changed`
  通知（S2a），不重建。

这份文件守四条门禁：

1. 第二次唤醒走复用且 **ACP 请求里没有** `systemPrompt`（复用轮 `system_channel=reused`）；
2. 重建键变 → 下一次唤醒换新会话并注入，`progress` 里有说明；
3. 重建键不变但静态文本变了 → **继续复用**（owner 拍板的「通知不重建」）；
4. inline 轮也要写重建键：下一轮仍复用同一个 provider 会话，但因为上一轮没真注入
   system 段，复用请求必须重发全量 prompt（`resume_has_system=False`），不能靠换会话
   来「重新注入」——那会每轮丢掉上下文并反复重建。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.agent.listener import daemon as daemon_mod
from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    cli_rebuild_key,
    decode_record,
    encode_record,
    reuse_verdict,
)
from app.agent.listener.prompt import (
    SYSTEM_CHANNEL_ACP_NEW,
    SYSTEM_CHANNEL_INLINE,
    SYSTEM_CHANNEL_REUSED,
    EventDelta,
    SystemPromptState,
    WakeContext,
    rebuild_fingerprint,
    split_prompt,
)
from app.agent.listener.runner import RunResult
from tests.listener_uuid_fixtures import AGENT_7
from tests.test_listener import FakeTurnClient, _ctx


def _me(ctx: WakeContext) -> dict[str, Any]:
    """`/agent/me` 的等价投影：只取 `rebuild_fingerprint` 真正哈希的键。"""
    return {
        "role": ctx.role,
        "role_kind": ctx.role_kind,
        "trading_enabled": ctx.trading_enabled,
        "capabilities": sorted(ctx.capabilities),
        "mandate": ctx.mandate,
        "local_tools_allowed": ctx.local_tools_allowed,
        "allow_web": ctx.allow_web,
        "owner_user_id": ctx.owner_user_id,
        "prompt_profile": ctx.prompt_profile,
    }


def _key(ctx: WakeContext, competition_sig: str = "") -> str:
    return rebuild_fingerprint(_me(ctx), competition_sig)


def _install_fake_acp(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[dict],
    channels: list[str],
    *,
    session_id: str = "sess-acp",
    scripted_channels: list[str] | None = None,
) -> None:
    """装假 ACP 传输。

    `scripted_channels` 按调用顺序预置通道（用一条 pop 一条），用于复现「adapter
    不支持 systemPrompt → inline」；用完后回到真实语义按 resume 有无推导。
    """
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

    async def fake_acp(**kwargs: Any) -> RunResult:
        calls.append(kwargs)
        # 真 transport 由 initialize 能力 + 有没有 resume 决定通道，这里等价复现：
        # 复用轮 = reused（一个字节的 systemPrompt 都不发），新会话 = 注入一次。
        channel = scripted_channels.pop(0) if scripted_channels else (
            SYSTEM_CHANNEL_REUSED
            if kwargs["resume_session_id"]
            else SYSTEM_CHANNEL_ACP_NEW
        )
        channels.append(channel)
        callback = kwargs.get("on_system_prompt")
        if callback is not None:
            # 与真 transport 同形：复用轮沿用 `resume_session_id`，新开会话用新 id，
            # inline 轮没有会话（NULL）
            context_session_id = (
                ""
                if channel == SYSTEM_CHANNEL_INLINE
                else (kwargs["resume_session_id"] or session_id)
            )
            await callback(
                SystemPromptState(channel=channel, context_session_id=context_session_id)
            )
        await kwargs["on_text"]("本轮没有动作。")
        return RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            duration_s=0.1,
            session_id=session_id,
            stop_reason="end_turn",
            session_reused=bool(kwargs["resume_session_id"]),
        )

    monkeypatch.setattr(daemon_mod, "run_acp_streaming", fake_acp)


def _listener(
    tmp_path: Path,
    *,
    transport: str,
    rounds: list[tuple[WakeContext, str]],
    cli: str = "claude",
):
    """`rounds` = 每轮 `(ctx, rebuild_key)`；fake `_context` 直接返回它们。"""
    listener = daemon_mod.Listener(
        daemon_mod.ListenerConfig(
            agent_id=AGENT_7, cli=cli, workdir=tmp_path, transport=transport
        )
    )
    client = FakeTurnClient()
    listener.client = client
    pending = list(rounds)

    async def fake_context(item: dict) -> tuple:
        ctx, key = pending.pop(0)
        return (ctx, EventDelta(window=2, new=2, since_last_wake=True), key)

    listener._context = fake_context  # type: ignore[method-assign]
    return listener, client


def _run_item(batch: str) -> dict:
    return {
        "session_id": f"wake:{batch}",
        "run_id": 60,
        "agent_id": AGENT_7,
        "event_payload": {"batch_id": batch},
    }


def _progress_messages(client: FakeTurnClient) -> list[str]:
    return [
        event["payload"]["message"]
        for _, event in client.batches
        if event["kind"] == "progress"
    ]


async def test_second_wake_reuses_session_without_system_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一次新建并注入；第二次复用，通道记 `reused`（transport 不再发 systemPrompt）。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s1"})
    key = _key(ctx)
    listener, client = _listener(
        tmp_path, transport="acp", rounds=[(ctx, key), (ctx, key)]
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-s1")
    first = await listener._run_session(item)
    assert first is not None and first.outcome == "acted"
    record = decode_record(client.session_id)
    assert record is not None and record.session_id == "sess-acp"
    assert record.rebuild_key == key  # 重建键落进会话记录

    second = await listener._run_session(item)
    assert second is not None and second.outcome == "acted"

    assert calls[0]["resume_session_id"] == ""
    assert calls[1]["resume_session_id"] == "sess-acp"
    assert channels == [SYSTEM_CHANNEL_ACP_NEW, SYSTEM_CHANNEL_REUSED]
    # 复用轮不再带一份「复用时的 static 段」：transport 侧根本不会发 systemPrompt
    assert "resume_system_prompt" not in calls[1]
    # 审计：第二轮系统通道是 reused，且本轮没有注入字数
    second_reports = [r for r in client.reported if r["session_id"] == "wake:turn-s1"][-2:]
    assert {r["system_channel"] for r in second_reports} == {SYSTEM_CHANNEL_REUSED}
    assert {r["system_chars"] for r in second_reports} == {0}


@pytest.mark.parametrize("changed", [{"mandate": {"max_position_pct": "0.1"}}])
async def test_configuration_change_opens_new_session_and_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: dict
) -> None:
    """权限边界变了（mandate 收紧 → 重建键变）：不 resume、新开并注入，并说明原因。"""
    first_ctx = _ctx(event_payload={"batch_id": "turn-s2"}, role="稳健打板")
    changed_ctx = _ctx(
        event_payload={"batch_id": "turn-s2"},
        **({"role": first_ctx.role} | changed),
    )
    assert _key(first_ctx) != _key(changed_ctx)

    listener, client = _listener(
        tmp_path,
        transport="acp",
        rounds=[(first_ctx, _key(first_ctx)), (changed_ctx, _key(changed_ctx))],
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-s2")
    await listener._run_session(item)
    old_record = decode_record(client.session_id)
    assert old_record is not None

    await listener._run_session(item)

    # 不做 resume、直接新开并注入（会话里的 system 提示词是旧的，续上等于两套契约）
    assert calls[1]["resume_session_id"] == ""
    assert channels[-1] == SYSTEM_CHANNEL_ACP_NEW
    assert "## 你记得的事" in calls[1]["prompt_dynamic"]
    assert any(
        "配置需要重建会话" in message and "已换新会话" in message
        for message in _progress_messages(client)
    )
    new_record = decode_record(client.session_id)
    assert new_record is not None
    assert new_record.rebuild_key == _key(changed_ctx)
    assert new_record.rebuild_key != old_record.rebuild_key


async def test_role_copy_change_keeps_session_and_refreshes_current_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """角色文案是软配置（#362 定稿）：不重建会话，本轮动态段换成服务端当前值。

    旧实现把 role 算进重建键，改一句角色描述就整段 system 前缀缓存全废；新语义要求
    「真实 full/resume 快照 + 配置变更信息」每轮对账，所以这里同时锁三件事：
    1) 第二轮仍然 resume（不改会话）；
    2) 动态段带新角色与新的配置版本；
    3) 不是靠删指纹实现——静态指纹仍有值，只是不含软配置。
    """
    first_ctx = _ctx(event_payload={"batch_id": "turn-soft"}, role="稳健打板")
    changed_ctx = _ctx(event_payload={"batch_id": "turn-soft"}, role="趋势跟随")
    assert _key(first_ctx) == _key(changed_ctx)

    listener, client = _listener(
        tmp_path,
        transport="acp",
        rounds=[(first_ctx, _key(first_ctx)), (changed_ctx, _key(changed_ctx))],
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-soft")
    await listener._run_session(item)
    await listener._run_session(item)

    assert calls[0]["resume_session_id"] == ""
    assert calls[1]["resume_session_id"] == "sess-acp"
    assert "配置需要重建会话" not in "\n".join(_progress_messages(client))
    assert "角色：趋势跟随" in calls[1]["prompt_dynamic"]
    assert "稳健打板" not in calls[1]["prompt_dynamic"].split("## 本轮生效配置")[-1]
    assert "## 本轮生效配置（覆盖会话里可能过期的同类文本）" in calls[1]["prompt_dynamic"]


async def test_text_only_change_keeps_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只改 role/playbook 文案（键不变）→ 继续复用，不重建。

    这是 owner 拍板的取舍：文案漂移的代价是一轮内措辞旧，重建的代价是整段 system
    前缀缓存全废。前者由 `agent.config_changed` 通知纠正（S2a），后者无法挽回。
    """
    # 只改身份措辞（who 段），权限边界一个字没动
    before = _ctx(event_payload={"batch_id": "turn-s2b"}, agent_name="阿武")
    after = _ctx(event_payload={"batch_id": "turn-s2b"}, agent_name="阿虎")
    key = _key(before)
    assert _key(after) == key  # brief 不参与签名
    assert split_prompt(before).static != split_prompt(after).static

    listener, client = _listener(tmp_path, transport="acp", rounds=[(before, key), (after, key)])
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-s2b")
    await listener._run_session(item)
    await listener._run_session(item)

    assert channels == [SYSTEM_CHANNEL_ACP_NEW, SYSTEM_CHANNEL_REUSED]
    assert calls[1]["resume_session_id"] == "sess-acp"
    assert not any("已换新会话" in message for message in _progress_messages(client))


async def test_cli_system_prompt_text_is_byte_identical_across_wakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 每轮新进程，但 `--append-system-prompt` 的文本必须逐字节稳定。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s3"})
    key = _key(ctx)
    listener, client = _listener(tmp_path, transport="cli", rounds=[(ctx, key), (ctx, key)])
    commands: list[tuple[str, ...]] = []

    async def fake_run(
        preset,
        prompt,
        *,
        cwd,
        env=None,
        timeout=0,
        command=None,
        on_line=None,
        on_progress=None,
        on_session=None,
        on_thinking=None,
        on_block=None,
        cancel_check=None,
        token_limit=None,
        on_usage=None,
        soft_timeout=None,
    ):
        commands.append(tuple(command or ()))
        return RunResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_s=0.1,
            session_id="sid-1",
        )

    monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)

    item = _run_item("turn-s3")
    await listener._run_session(item)
    await listener._run_session(item)

    assert commands[0][-2] == "--append-system-prompt"
    assert commands[1][-2] == "--append-system-prompt"
    # 逐字节相同：带了时间戳/轮次/随机值就会在这里红
    assert commands[0][-1] == commands[1][-1]
    assert commands[0][-1] == split_prompt(ctx).static
    # 键一致 → 第二次照样 --resume，没有被误判成「配置变了」
    assert "--resume" in commands[1]
    assert client.rebuild_keys[cli_rebuild_key("claude")] == key


def test_reuse_verdict_treats_legacy_record_as_changed() -> None:
    """老记录没写键（`sh` 之前那代）→ 按不一致处理，不能当成一致。"""
    record = decode_record(
        encode_record(
            SessionRecord(
                session_id="sess-old",
                workdir="w",
                ended_at=1.0,
                stop_reason="end_turn",
            )
        )
    )
    assert record is not None and record.rebuild_key == ""
    verdict = reuse_verdict(
        record, workdir="w", now=2.0, minutes=0, rebuild_key="rk-new"
    )
    assert verdict.startswith("配置需要重建会话")
    # 不传 rebuild_key 的调用方（老测试/其它路径）行为不变
    assert reuse_verdict(record, workdir="w", now=2.0, minutes=0) == ""


def test_legacy_static_hash_records_never_match() -> None:
    """item 273 之前的记录存的是 static 文本哈希（键 `sh`）：读得出来，但必然不一致。

    算法不同 → 首次唤醒重建一次会话。一次性成本，好过让旧会话带着过期契约继续跑。
    """
    decoded = decode_record(
        '{"s":"sess-legacy","d":"w","t":1.0,"r":"end_turn","sh":"deadbeef1234"}'
    )
    assert decoded is not None and decoded.rebuild_key == "deadbeef1234"
    verdict = reuse_verdict(
        decoded, workdir="w", now=2.0, minutes=0, rebuild_key="rk-current"
    )
    assert verdict.startswith("配置需要重建会话")


# -- inline 轮也写键：复用同一会话，但重发全量 prompt ---------------------------


async def test_inline_round_records_rebuild_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inline 轮（本轮没往 session/new 带 systemPrompt）也要落重建键。

    键表示「这个 provider 会话用的配置版本」，不是「system 已注入」。inline 轮没走
    system 通道，下一轮按 `resume_has_system=False` 重发全量 prompt；不写键会让下一轮
    误判「配置变了」而换会话，连续 inline 就变成每轮重建（第一片修掉的回归）。
    """
    ctx = _ctx(event_payload={"batch_id": "turn-s4"})
    key = _key(ctx)
    listener, client = _listener(
        tmp_path, transport="acp", rounds=[(ctx, key)], cli="codex"
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(
        monkeypatch, calls, channels, scripted_channels=[SYSTEM_CHANNEL_INLINE]
    )

    await listener._run_session(_run_item("turn-s4"))

    record = decode_record(client.session_id)
    assert record is not None and record.session_id == "sess-acp"
    assert record.rebuild_key == key
    assert record.system_channel == SYSTEM_CHANNEL_INLINE


async def test_inline_round_then_capable_round_resumes_and_resends_full_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inline 轮之后，同一配置继续复用同一 provider 会话，并重发全量 prompt。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s5"})
    key = _key(ctx)
    listener, client = _listener(
        tmp_path, transport="acp", rounds=[(ctx, key), (ctx, key)], cli="codex"
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(
        monkeypatch,
        calls,
        channels,
        scripted_channels=[SYSTEM_CHANNEL_INLINE, SYSTEM_CHANNEL_INLINE],
    )

    item = _run_item("turn-s5")
    await listener._run_session(item)
    first = decode_record(client.session_id)
    assert first is not None and first.rebuild_key == key

    await listener._run_session(item)

    # 同一 provider 会话、同一配置：复用，不换新会话；上一轮没注入 system，
    # 所以本轮必须重发全量 prompt（transport 由 resume_has_system=False 决定）。
    assert calls[1]["resume_session_id"] == "sess-acp"
    assert calls[1]["resume_has_system"] is False
    assert channels == [SYSTEM_CHANNEL_INLINE, SYSTEM_CHANNEL_INLINE]
    assert not any(
        "配置需要重建会话" in message for message in _progress_messages(client)
    )
    fresh = decode_record(client.session_id)
    assert fresh is not None and fresh.rebuild_key == key


async def test_acp_new_and_reused_rounds_keep_rebuild_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`acp_session_new` / `reused` 两轮键照旧落库（reused 沿用会话里的那次注入）。"""
    ctx = _ctx(event_payload={"batch_id": "turn-s6"})
    key = _key(ctx)
    listener, client = _listener(tmp_path, transport="acp", rounds=[(ctx, key), (ctx, key)])
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-s6")
    await listener._run_session(item)
    assert channels == [SYSTEM_CHANNEL_ACP_NEW]
    created = decode_record(client.session_id)
    assert created is not None and created.rebuild_key == key

    await listener._run_session(item)
    assert channels == [SYSTEM_CHANNEL_ACP_NEW, SYSTEM_CHANNEL_REUSED]
    reused = decode_record(client.session_id)
    assert reused is not None and reused.rebuild_key == key


def _fake_cli_run(commands: list[tuple[str, ...]]):
    async def fake_run(
        preset,
        prompt,
        *,
        cwd,
        env=None,
        timeout=0,
        command=None,
        on_line=None,
        on_progress=None,
        on_session=None,
        on_thinking=None,
        on_block=None,
        cancel_check=None,
        token_limit=None,
        on_usage=None,
        soft_timeout=None,
    ):
        commands.append(tuple(command or ()))
        return RunResult(
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_s=0.1,
            session_id=f"sid-{len(commands)}",
        )

    return fake_run


async def test_cli_inline_round_does_not_record_rebuild_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """codex CLI 没有 system 提示词入口：inline 轮不落键，下一轮也就不续用。

    续用只发增量 prompt（`build_resume_sections` 不含静态段），inline 客户端复用
    等于整轮缺角色契约；所以「记录无键 → 判变更 → 新会话全量 prompt」是自洽的，
    代价是这类客户端放弃跨轮 resume（要续用就得先有 system 通道）。
    """
    ctx = _ctx(event_payload={"batch_id": "turn-s7"})
    key = _key(ctx)
    listener, client = _listener(
        tmp_path, transport="cli", rounds=[(ctx, key), (ctx, key)], cli="codex"
    )
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(daemon_mod, "run_cli_streaming", _fake_cli_run(commands))

    item = _run_item("turn-s7")
    await listener._run_session(item)
    assert client.rebuild_keys[cli_rebuild_key("codex")] == ""

    await listener._run_session(item)
    # 上一轮有会话号，但没键 → 不续用；否则这轮用户消息里没有静态段
    assert "resume" not in commands[1]


async def test_cli_inline_by_mode_does_not_record_rebuild_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ARENA_PROMPT_SYSTEM=off` 时 claude 也退回 inline：同样不落键。"""
    monkeypatch.setenv("ARENA_PROMPT_SYSTEM", "off")
    ctx = _ctx(event_payload={"batch_id": "turn-s8"})
    listener, client = _listener(
        tmp_path, transport="cli", rounds=[(ctx, _key(ctx))]
    )
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(daemon_mod, "run_cli_streaming", _fake_cli_run(commands))

    await listener._run_session(_run_item("turn-s8"))

    assert commands[0][-2] != "--append-system-prompt"
    assert client.rebuild_keys[cli_rebuild_key("claude")] == ""


# -- 静态段只由「角色 + 配置」决定，不随唤醒来源变 -----------------------------


def test_static_section_ignores_wake_access() -> None:
    """owner 直接对话（full）与平台唤醒（held）拼出的静态段必须逐字节相同。

    改前 `_tools` 里混了一句随 `access` 变的 `order_place` 说明：同一 agent 的
    重建键每换一次唤醒来源就翻转，续用闸判「配置变了」→ 放弃复用、`session/new`
    重发全量（实测 15 次全量里 10 次是它）。授权差异属于「现在什么情况」。
    """
    human = _ctx(origin="human:12", access="full")
    platform = _ctx(origin="rule:limit_up", access="held")

    assert split_prompt(human).static == split_prompt(platform).static
    assert _key(human) == _key(platform)
    # 反过来：授权差异不能丢——agent 得知道这一轮能干什么
    held_dynamic = split_prompt(platform).dynamic
    full_dynamic = split_prompt(human).dynamic
    assert held_dynamic != full_dynamic
    assert "risk.autoexec_disabled" in held_dynamic
    assert "risk.autoexec_disabled" not in full_dynamic


# -- `run_prompt.context_session_id` 的来源 ------------------------------------


async def test_report_carries_context_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新开会话与复用会话都上报实际用的 ACP 会话 id（两轮同一个 id）。"""
    ctx = _ctx(event_payload={"batch_id": "turn-c1"})
    key = _key(ctx)
    listener, client = _listener(tmp_path, transport="acp", rounds=[(ctx, key), (ctx, key)])
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels, session_id="sess-ctx")

    item = _run_item("turn-c1")
    await listener._run_session(item)  # 新开会话
    await listener._run_session(item)  # 复用上一轮

    # 第一轮 full；第二轮 full（used=false 备选）+ resume 各一条
    assert [r["variant"] for r in client.reported] == ["full", "full", "resume"]
    assert {r["context_session_id"] for r in client.reported} == {"sess-ctx"}
    # 两轮都没走 load 失败路径
    assert [r["session"]["load_failed"] for r in client.reported] == [False] * 3


async def test_report_context_session_id_is_null_without_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inline 轮（没用 system 通道、也没有会话号）落 NULL，不编造空串。"""
    ctx = _ctx(event_payload={"batch_id": "turn-c2"})
    listener, client = _listener(
        tmp_path, transport="acp", rounds=[(ctx, _key(ctx))], cli="codex"
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(
        monkeypatch, calls, channels, scripted_channels=[SYSTEM_CHANNEL_INLINE]
    )

    await listener._run_session(_run_item("turn-c2"))

    assert [r["context_session_id"] for r in client.reported] == [None]


async def test_subscription_and_display_name_edit_only_changes_current_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续改订阅/显示名（软配置）：同一条会话线，第二轮快照只取最终有效状态。

    这是 #362 D5/D6 的行为锁：不重建、不删指纹，靠每轮整份 `current_config` 对账；
    即使中间的 `config_changed` 事件丢了，第二轮读服务端当前值也不会停在旧文案。
    """
    before = _ctx(
        event_payload={"batch_id": "turn-soft-subs"},
        agent_name="阿武",
        subscriptions={"on": ["market.limit_up"], "where": {}, "priority": 2},
    )
    after = _ctx(
        event_payload={"batch_id": "turn-soft-subs"},
        agent_name="阿武二号",
        subscriptions={
            "on": ["market.limit_up", "market.rule"],
            "where": {"board": "star"},
            "priority": 1,
        },
    )
    assert _key(before) == _key(after)

    listener, client = _listener(
        tmp_path,
        transport="acp",
        rounds=[(before, _key(before)), (after, _key(after))],
    )
    calls: list[dict] = []
    channels: list[str] = []
    _install_fake_acp(monkeypatch, calls, channels)

    item = _run_item("turn-soft-subs")
    await listener._run_session(item)
    await listener._run_session(item)

    assert calls[1]["resume_session_id"] == "sess-acp"
    assert "配置需要重建会话" not in "\n".join(_progress_messages(client))
    config_text = calls[1]["prompt_dynamic"].split("## 本轮生效配置")[-1]
    assert "名称：阿武二号" in config_text
    assert "`market.rule`" in config_text and "2 条" in config_text
    assert "`board`=star" in config_text and "优先级：P1" in config_text
