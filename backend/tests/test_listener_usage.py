"""token 计量（item 111 / S1）：两家 CLI 的真实输出怎么算成同一个口径。

这里的数据**全部来自 2026-11-24 本机真实 CLI 输出**（claude 2.1.331 / codex-cli 0.171.0），
不是编的格式：

- claude：`--output-format stream-json --include-partial-messages` 的 result 事件
  `usage = {input_tokens: 22115, cache_creation_input_tokens: 0,
  cache_read_input_tokens: 10240, output_tokens: 22}`；`--resume` 第二轮
  `{input_tokens: 198, cache_creation_input_tokens: 0,
  cache_read_input_tokens: 32256, output_tokens: 86}`——第二轮只加了一句新话，
  32k 上下文全从缓存来，`input_tokens` 只剩 198。
- codex：`codex exec --json -` 的 `turn.completed`
  `usage = {input_tokens: 18189, cached_input_tokens: 3712, cache_write_input_tokens: 0,
  output_tokens: 5, reasoning_output_tokens: 0}`，且**这条 usage 是整条 thread 的累计值**
  （第二跑报 36398/7424）。

两条口径相反：Anthropic 的 input 不含缓存（要加），OpenAI 的 cached 是 input 的子集（要扣）。
单测把两个方向都钉住，谁把口径写反都会红。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.agent.listener.runner import (
    PARSER_CLAUDE,
    PARSER_CODEX,
    CliPreset,
    StreamParser,
    run_cli_streaming,
)

LOOP_SCOPE = "session"

#: 真实 claude result 事件（截取与本片相关的字段）
CLAUDE_RESULT_FIRST = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 6123,
    "session_id": "7b1f2c9e-0a44-4b9f-8f4d-6b3f0a1c2d3e",
    "result": "ok",
    "usage": {
        "input_tokens": 22115,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 10240,
        "output_tokens": 22,
        "server_tool_use": {"web_search_requests": 0},
        "service_tier": "standard",
    },
    "total_cost_usd": 0.1224,
}
CLAUDE_RESULT_RESUMED = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 2210,
    "session_id": "7b1f2c9e-0a44-4b9f-8f4d-6b3f0a1c2d3e",
    "result": "ok",
    "usage": {
        "input_tokens": 198,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 32256,
        "output_tokens": 86,
    },
    "total_cost_usd": 0.0402,
}
#: 真实 codex `turn.completed`（首跑 / 第二跑，累计值）
CODEX_TURN_FIRST = {
    "type": "turn.completed",
    "usage": {
        "input_tokens": 18189,
        "cached_input_tokens": 3712,
        "cache_write_input_tokens": 0,
        "output_tokens": 5,
        "reasoning_output_tokens": 0,
    },
}
CODEX_TURN_SECOND = {
    "type": "turn.completed",
    "usage": {
        "input_tokens": 36398,
        "cached_input_tokens": 7424,
        "cache_write_input_tokens": 0,
        "output_tokens": 10,
        "reasoning_output_tokens": 0,
    },
}


def _feed(parser: StreamParser, *objects: dict) -> list[tuple[str, object]]:
    events: list[tuple[str, object]] = []
    for obj in objects:
        events.extend(parser.feed(json.dumps(obj)))
    return events


# ------------------------------------------------------------------ claude 口径


def test_claude_counts_cache_as_prompt_tokens() -> None:
    """Anthropic 的 `input_tokens` 不含缓存：总量必须把 cache_read 加回来。

    真值：首轮 22115 + 0 + 10240 + 22 = 32377；只加 input+output 会漏掉 10240（32%）。
    """
    parser = StreamParser(PARSER_CLAUDE)
    _feed(parser, CLAUDE_RESULT_FIRST)

    usage = parser.token_usage
    assert usage.measured is True
    assert (usage.input, usage.output, usage.cache_read, usage.cache_write) == (
        22115,
        22,
        10240,
        0,
    )
    assert usage.total == 32377
    assert usage.source == "claude-result"
    # 原始 usage 仍留给日志/展示（含 total_cost_usd），不影响归一后的口径
    assert parser.usage["total_cost_usd"] == 0.1224


def test_claude_resumed_run_is_mostly_cache_hits() -> None:
    """第二轮的 32256 缓存读也是真花的上下文，不能因为 input 只有 198 就当没花钱。"""
    parser = StreamParser(PARSER_CLAUDE)
    _feed(parser, CLAUDE_RESULT_RESUMED)

    assert parser.token_usage.total == 198 + 32256 + 86 == 32540


def test_claude_streaming_snapshots_are_maxed_not_summed() -> None:
    """同一次 API 调用里的多条快照是累计值：取大（相加会把上下文算很多遍）。"""
    parser = StreamParser(PARSER_CLAUDE)
    _feed(
        parser,
        {
            "type": "stream_event",
            "event": {
                "type": "message_start",
                "message": {
                    "usage": {"input_tokens": 900, "cache_read_input_tokens": 100}
                },
            },
        },
        {
            "type": "stream_event",
            "event": {"type": "message_delta", "usage": {"output_tokens": 40}},
        },
        {
            "type": "stream_event",
            "event": {"type": "message_delta", "usage": {"output_tokens": 60}},
        },
    )

    # 还没收到 result：`observed` 要能看到正在跑的这次调用（闸门读的就是它）
    assert parser.observed.total == 900 + 100 + 60
    assert parser.token_usage.measured is False  # 尚未结算，内部状态不动


def test_claude_two_api_calls_in_one_run_are_added() -> None:
    """一次 agent 回合可能调好几次模型：跨调用相加，与调用内取大不冲突。"""
    parser = StreamParser(PARSER_CLAUDE)
    for call, output in ((1_000, 10), (2_000, 20)):
        _feed(
            parser,
            {
                "type": "stream_event",
                "event": {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": call}},
                },
            },
            {
                "type": "stream_event",
                "event": {"type": "message_delta", "usage": {"output_tokens": output}},
            },
        )
    _feed(parser, CLAUDE_RESULT_FIRST | {"usage": {"input_tokens": 3000, "output_tokens": 30}})

    # 两次调用各 (1000+10) / (2000+20) = 3030；result 的终值 3030 取大后不翻倍
    assert parser.token_usage.total == 3030


# ------------------------------------------------------------------- codex 口径


def test_codex_folds_cached_input_out_of_input() -> None:
    """OpenAI 的 `cached_input_tokens` 是 `input_tokens` 的子集：扣出单列，别重复计。

    真值：18189 里已有 3712 是缓存命中 → input 14477 + cache_read 3712 + output 5
    = 18194，正好等于 CLI 自己报的 `tokens used 14,482` + 3712… 关键在于**总量不是 25613**。
    """
    parser = StreamParser(PARSER_CODEX)
    _feed(parser, CODEX_TURN_FIRST)

    usage = parser.token_usage
    assert usage.measured is True
    assert (usage.input, usage.cache_read, usage.output) == (14477, 3712, 5)
    assert usage.total == 18194
    assert usage.source == "codex-turn"


def test_codex_turn_usage_is_cumulative_snapshot() -> None:
    """`turn.completed` 报的是整条 thread 的累计值：第二跑 36398 是总数，不能相加。"""
    parser = StreamParser(PARSER_CODEX)
    _feed(parser, CODEX_TURN_FIRST, CODEX_TURN_SECOND)

    assert parser.token_usage.total == 36398 + 10


def test_codex_thread_and_messages_are_parsed() -> None:
    """会话号与正文也要从 JSONL 里取（否则续用与流式对话都断了）。"""
    parser = StreamParser(PARSER_CODEX)
    events = _feed(
        parser,
        {"type": "thread.started", "thread_id": "01925b0f-6d4c-7f3a-9b1e-2c3d4e5f6a7b"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "先看盘口"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
    )

    assert parser.session_id == "01925b0f-6d4c-7f3a-9b1e-2c3d4e5f6a7b"
    assert ("delta", "ok") in events
    assert ("thinking", "先看盘口") in events


def test_unmeasured_channel_reports_no_counts() -> None:
    """拿不到 usage（raw 通道，或其他 CLI）时**只带标**，不带 0 —— 服务端据此按估算记账。"""
    parser = StreamParser()
    events = parser.feed("ok")

    assert events == [("delta", "ok")]
    assert parser.token_usage.measured is False
    assert parser.token_usage.wire() == {"usage_source": "raw"}


# ------------------------------------------------------- 单 run 上限：真进程掐断


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_run_over_single_run_limit_is_killed(tmp_path: Path) -> None:
    """单 run 硬闸：真实子进程吐一条超限 usage 后继续跑，listener 必须当场掐掉它。

    用 `sys.executable -c` 起一个小脚本模拟 codex 的 JSONL 流——不联网、不花钱，
    但走的是真 `run_cli_streaming` + 真进程树 kill 路径（Windows 上是 taskkill /T /F）。
    """
    script = (
        "import json,sys,time\n"
        "print(json.dumps({'type':'thread.started','thread_id':'t-cut'}),flush=True)\n"
        "print(json.dumps({'type':'turn.completed','usage':"
        "{'input_tokens':900000,'cached_input_tokens':0,'output_tokens':5000}}),flush=True)\n"
        "time.sleep(60)\n"
    )
    preset = CliPreset(
        name="fake-codex",
        command=(sys.executable, "-c", script),
        parser=PARSER_CODEX,
    )

    result = await run_cli_streaming(
        preset, "hi", cwd=str(tmp_path), timeout=30, token_limit=1_000
    )

    assert result.token_cutoff is True
    assert result.timed_out is False
    assert result.token_usage.measured is True
    assert result.token_usage.total == 905000
    # 是「掐断」不是「等超时」：60s 的脚本必须在远早于 timeout 前结束
    assert result.duration_s < 20


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_ten_million_token_run_is_killed_at_the_configured_limit(
    tmp_path: Path,
) -> None:
    """一条报 1000 万的流，在**配置的默认单 run 上限**（200 万）上被掐。

    数字是造出来的（真烧 1000 万不现实），但走的是真进程 + 真阈值：
    阈值取 `Settings.budget_max_run_tokens`，与 listener 从 claim 回执拿到的
    `token_budget` 同源，改配置这里就会跟着红。
    """
    from app.core.config import Settings

    limit = Settings().budget_max_run_tokens
    assert limit > 0
    script = (
        "import json,sys,time\n"
        "print(json.dumps({'type':'turn.completed','usage':"
        "{'input_tokens':10000000,'cached_input_tokens':0,'output_tokens':0}}),flush=True)\n"
        "time.sleep(60)\n"
    )
    preset = CliPreset(
        name="fake-codex",
        command=(sys.executable, "-c", script),
        parser=PARSER_CODEX,
    )

    result = await run_cli_streaming(
        preset, "hi", cwd=str(tmp_path), timeout=30, token_limit=limit
    )

    assert result.token_cutoff is True
    assert result.token_usage.total == 10_000_000
    assert result.duration_s < 20


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_run_under_single_run_limit_finishes_normally(tmp_path: Path) -> None:
    """没撞线就正常跑完，`token_cutoff` 保持 False（别把正常轮次标成掐断）。"""
    script = (
        "import json\n"
        "print(json.dumps({'type':'turn.completed','usage':"
        "{'input_tokens':500,'cached_input_tokens':0,'output_tokens':20}}),flush=True)\n"
    )
    preset = CliPreset(
        name="fake-codex",
        command=(sys.executable, "-c", script),
        parser=PARSER_CODEX,
    )

    result = await run_cli_streaming(
        preset, "hi", cwd=str(tmp_path), timeout=30, token_limit=1_000
    )

    assert result.token_cutoff is False
    assert result.exit_code == 0
    assert result.token_usage.total == 520


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_soft_timeout_terminates_real_process_without_hard_kill(
    tmp_path: Path,
) -> None:
    """真进程 + 真软超时：到点 `terminate()` 收尾，`soft_timed_out=True` 且不是硬杀。

    子进程睡 60s、软超时 1s、硬超时 30s —— 必须在 1s 附近被收尾（远早于硬超时），
    且 `timed_out` 保持 False（软收尾成功不走硬超时路径）。
    """
    script = "import time\ntime.sleep(60)\n"
    preset = CliPreset(
        name="fake-codex",
        command=(sys.executable, "-c", script),
        parser=PARSER_CODEX,
    )

    result = await run_cli_streaming(
        preset, "hi", cwd=str(tmp_path), timeout=30, soft_timeout=1.0
    )

    assert result.soft_timed_out is True
    assert result.soft_wrapup_failed is False
    assert result.timed_out is False  # 软收尾成功：没走硬杀
    assert result.ok is False  # 没正常跑完
    assert result.duration_s < 20  # 1s 软超时，绝不能等满 30s 硬超时
