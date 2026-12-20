"""DSH 本地会话日志 token 用量解析单测（item 570）。

只用合成日志，不读真实 ~/.dsh、不接模型/数据库。覆盖：官方路径编码、
多帧 zstd、逐轮折叠、重试聚合、字段不全/矛盾拒绝、损坏与半截待写、
多新轮次不猜、基线、并发会话与轮询等待。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
import zstandard

from app.agent.listener.acp import dsh_usage
from app.agent.listener.acp.dsh_usage import (
    DSH_USAGE_SOURCE,
    DshTurnBaseline,
    derive_turn_token_usage,
    dsh_session_dir,
    encode_session_segment,
    find_session_log,
    lookup_dsh_turn_usage,
    project_key,
    read_dsh_turn_baseline,
    wait_dsh_turn_usage,
)
from app.agent.listener.usage import TokenUsage

CWD = r"D:\dsh_projects\arena"


def _frame(lines: list[dict[str, Any]]) -> bytes:
    payload = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines).encode()
    return zstandard.ZstdCompressor().compress(payload)


def _header(session_id: str, cwd: str = CWD) -> dict[str, Any]:
    return {
        "type": "session",
        "version": 4,
        "id": session_id,
        "createdAt": 1_700_000_000_000,
        "cwd": cwd,
        "isSeeded": False,
        "delegationDepth": 0,
        "agentPreset": "acp",
    }


def _events(*items: Any) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if isinstance(item, tuple):
            event_type, data = item
        else:
            event_type, data = item["type"], item["data"]
        events.append(
            {
                "type": event_type,
                "seq": index,
                "time": 1_700_000_000_000 + index,
                "data": data,
            }
        )
    return events


def _write_log(
    root: Path,
    cwd: str,
    session_id: str,
    events: list[dict[str, Any]],
    *,
    filename: str = "session.v4.jsonl.zstd",
    header: dict[str, Any] | None = None,
    per_record_frames: bool = True,
) -> Path:
    directory = dsh_session_dir(root, cwd, session_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    head = header if header is not None else _header(session_id, cwd)
    if filename.endswith(".zstd"):
        chunks = [_frame([head])]
        if per_record_frames:
            chunks.extend(_frame([event]) for event in events)
        else:
            chunks.append(_frame(events))
        path.write_bytes(b"".join(chunks))
    else:
        lines = [head, *events]
        path.write_text(
            "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
            encoding="utf-8",
        )
    return path


def _turn_events(
    turn: int,
    usage: dict[str, Any] | None,
    *,
    model: str = "deepseek-v4-flash",
    stream_usage: dict[str, Any] | None = None,
    include_end: bool = True,
    step: int = 1,
    turn_start: bool = True,
) -> list[tuple[str, dict[str, Any]]]:
    items: list[tuple[str, dict[str, Any]]] = []
    if turn_start:
        items.append(("turn/start", {"turn": turn}))
    items.append(("step/start", {"turn": turn, "step": step}))
    message_data: dict[str, Any] = {
        "turn": turn,
        "step": step,
        "message": {
            "role": "assistant",
            "content": "ok",
            "source": {"kind": "llm", "provider": "deepseek-official", "model": model},
        },
    }
    if usage is not None:
        message_data["usage"] = usage
    if stream_usage is not None:
        message_data["stream"] = [
            {"type": "chunk", "time": 1, "chunk": {"type": "text", "text": "x"}},
            {"type": "chunk", "time": 2, "chunk": {"type": "usage", "usage": stream_usage}},
        ]
    items.append(("assistant/message", message_data))
    items.append(("step/end", {"turn": turn, "step": step}))
    if include_end:
        items.append(("turn/end", {"turn": turn, "reason": {"kind": "completed"}}))
    return items


# ---------------------------------------------------------------- 路径与文件


def test_path_encoding_matches_official_rules() -> None:
    assert encode_session_segment("abc-123_X.y") == "abc-123_X.y"
    assert encode_session_segment(".") == "~002E"
    assert encode_session_segment("..") == "~002E~002E"
    assert encode_session_segment("a~b") == "a~007Eb"
    assert encode_session_segment("é") == "~00E9"
    # 非 BMP 字符按 UTF-16 code unit 拆成两个转义
    assert encode_session_segment("😀") == "~D83D~DE00"
    with pytest.raises(ValueError):
        encode_session_segment("")

    assert project_key(r"D:\dsh_projects\arena") == "--D-dsh_projects-arena--"
    assert project_key("C:\\a\\\\/b::c") == "--C-a-b-c--"
    assert project_key("///") == "--root--"
    assert project_key("a b~é") == "--a~0020b~007E~00E9--"
    # slug 截断到 251 个 UTF-16 code unit（含开头的盘符前缀）
    long_key = project_key("C:\\" + "x" * 400)
    assert long_key == f"--C-{'x' * 249}--"
    assert len(long_key) == 255

    assert dsh_session_dir(Path("root"), CWD, "s-1") == (
        Path("root") / "--D-dsh_projects-arena--" / "s-1"
    )


def test_find_session_log_prefers_highest_version_then_zstd(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    directory = dsh_session_dir(root, CWD, sid)
    directory.mkdir(parents=True)
    assert find_session_log(root, CWD, sid) is None

    plain_v0 = directory / "session.jsonl"
    plain_v0.write_text("", encoding="utf-8")
    assert find_session_log(root, CWD, sid) == plain_v0

    zstd_v4 = directory / "session.v4.jsonl.zstd"
    zstd_v4.write_bytes(b"x")
    plain_v4 = directory / "session.v4.jsonl"
    plain_v4.write_text("", encoding="utf-8")
    assert find_session_log(root, CWD, sid) == zstd_v4

    plain_v10 = directory / "session.v10.jsonl"
    plain_v10.write_text("", encoding="utf-8")
    assert find_session_log(root, CWD, sid) == plain_v10

    # 非 canonical 文件名（v0 不是 canonical，v1 起才是）忽略
    (directory / "session.v0.jsonl").write_text("", encoding="utf-8")
    assert find_session_log(root, CWD, sid) == plain_v10
    assert find_session_log(root, r"D:\other", sid) is None


def test_reads_concatenated_multiple_zstd_frames(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    path = _write_log(
        root,
        CWD,
        sid,
        _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})),
    )
    text = dsh_usage._decode_log_text(path)
    assert "assistant/message" in text
    assert text.endswith("\n")


def test_plain_jsonl_is_supported(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    _write_log(
        root,
        CWD,
        sid,
        _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})),
        filename="session.v4.jsonl",
    )
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is not None
    assert result.usage.usage.input == 10


# ---------------------------------------------------------------- 折叠口径


def test_derive_and_lookup_maps_all_buckets(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    usage = {
        "inputTokens": 10311,
        "outputTokens": 197,
        "cacheReadTokens": 41984,
        "cacheWriteTokens": 0,
        "totalTokens": 52492,
    }
    events = _events(*_turn_events(1, usage))
    _write_log(root, CWD, sid, events)
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.pending is False
    assert result.usage is not None
    token = result.usage.usage
    assert (token.input, token.output, token.cache_read, token.cache_write) == (
        10311,
        197,
        41984,
        0,
    )
    assert token.measured is True
    assert token.source == DSH_USAGE_SOURCE == "dsh_session"
    assert token.total == 52492
    assert result.usage.turn == 1
    assert result.usage.model == "deepseek-v4-flash"
    assert result.usage.event_payload() == {
        "input_tokens": 10311,
        "output_tokens": 197,
        "cache_read_tokens": 41984,
        "cache_write_tokens": 0,
        "measured": True,
        "source": "dsh_session",
        "model": "deepseek-v4-flash",
    }
    context = TokenUsage(
        context_used=12000,
        context_size=1_000_000,
        context_source="acp_usage_update",
        context_at=1_700_000_100.5,
    )
    assert result.usage.event_payload(context)["context_used"] == 12000
    assert result.usage.event_payload(context)["context_size"] == 1_000_000
    assert result.usage.event_payload(context)["context_source"] == "acp_usage_update"
    assert result.usage.event_payload(context)["context_updated_at"] == 1_700_000_100.5
    # 半套上下文字段不写入 payload（不能出现 used 有值 size 缺失）。
    assert "context_used" not in result.usage.event_payload(TokenUsage(context_used=12000))


def test_derive_rejects_bool_turn_and_step() -> None:
    events = _events(
        *_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})
    )
    # True == 1、False == 0：bool 不能被当成合法 turn/step。
    events[0]["data"]["turn"] = True
    events[1]["data"]["turn"] = True
    assert derive_turn_token_usage(events, 1) is None
    events = _events(
        *_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})
    )
    for event in events:
        if "step" in event["data"]:
            event["data"]["step"] = True
    assert derive_turn_token_usage(events, 1) is None


def test_stream_usage_fallback_and_model_requires_all_attempts() -> None:
    draft = derive_turn_token_usage(
        _events(
            *_turn_events(
                1,
                None,
                stream_usage={"inputTokens": 20, "outputTokens": 3, "totalTokens": 23},
                model="m-a",
            )
        ),
        1,
    )
    assert draft is not None
    assert (draft.input_tokens, draft.output_tokens, draft.total_tokens) == (20, 3, 23)
    assert (draft.cache_read_tokens, draft.cache_write_tokens) == (0, 0)
    assert draft.model == "m-a"

    # data.usage 优先于 stream 里的 usage chunk
    events = _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 1, "totalTokens": 11}))
    message = next(e for e in events if e["type"] == "assistant/message")
    message["data"]["stream"] = [
        {
            "type": "chunk",
            "time": 1,
            "chunk": {
                "type": "usage",
                "usage": {"inputTokens": 999, "outputTokens": 999, "totalTokens": 1998},
            },
        }
    ]
    draft = derive_turn_token_usage(events, 1)
    assert draft is not None
    assert draft.input_tokens == 10


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # 缺 cacheWrite 但 total 证明差额为 0：接受，缺省桶为 0
        (
            {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 50, "totalTokens": 160},
            (100, 10, 50, 0, 160),
        ),
        # 缺 cacheWrite 且 total 多出 10：无法归属，拒绝（不猜）
        (
            {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 50, "totalTokens": 170},
            None,
        ),
        # 完全缺省 cache 字段，total 恰好=input+output：可证明两个桶都是 0
        ({"inputTokens": 100, "outputTokens": 10, "totalTokens": 110}, (100, 10, 0, 0, 110)),
        # 无 total 时必须两个 cache 字段都在
        ({"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 50}, None),
        (
            {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 50, "cacheWriteTokens": 5},
            (100, 10, 50, 5, 165),
        ),
        # 缺字段/非法计数/负值/布尔/超精度
        ({"outputTokens": 10, "totalTokens": 10}, None),
        ({"inputTokens": 100, "cacheReadTokens": 0, "cacheWriteTokens": 0}, None),
        ({"inputTokens": -1, "outputTokens": 10, "totalTokens": 9}, None),
        ({"inputTokens": 1.5, "outputTokens": 10, "totalTokens": 11}, None),
        ({"inputTokens": True, "outputTokens": 10, "totalTokens": 11}, None),
        ({"inputTokens": 10**20, "outputTokens": 10, "totalTokens": 10**20 + 10}, None),
        (
            {
                "inputTokens": 100,
                "outputTokens": 10,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 111,
            },
            None,
        ),
        (
            {
                "inputTokens": 100,
                "outputTokens": 10,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "totalTokens": 109,
            },
            None,
        ),
        # reasoningTokens 只校验不落桶：不超过 output 即可
        (
            {
                "inputTokens": 100,
                "outputTokens": 10,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 10,
            },
            (100, 10, 0, 0, 110),
        ),
        (
            {
                "inputTokens": 100,
                "outputTokens": 10,
                "cacheReadTokens": 0,
                "cacheWriteTokens": 0,
                "reasoningTokens": 11,
            },
            None,
        ),
    ],
)
def test_normalize_usage_field_rules(
    usage: dict[str, Any], expected: tuple[int, int, int, int, int] | None
) -> None:
    draft = derive_turn_token_usage(_events(*_turn_events(1, usage)), 1)
    if expected is None:
        assert draft is None
    else:
        assert draft is not None
        assert (
            draft.input_tokens,
            draft.output_tokens,
            draft.cache_read_tokens,
            draft.cache_write_tokens,
            draft.total_tokens,
        ) == expected


def test_retry_attempts_aggregate_and_model_only_when_uniform() -> None:
    first = {
        "inputTokens": 500,
        "outputTokens": 20,
        "cacheReadTokens": 100,
        "cacheWriteTokens": 0,
        "totalTokens": 620,
    }
    second = {
        "inputTokens": 600,
        "outputTokens": 30,
        "cacheReadTokens": 200,
        "cacheWriteTokens": 0,
        "totalTokens": 830,
    }
    events = _events(
        ("turn/start", {"turn": 1}),
        ("step/start", {"turn": 1, "step": 1}),
        (
            "assistant/attempt",
            {
                "turn": 1,
                "step": 1,
                "stream": [
                    {"type": "chunk", "time": 1, "chunk": {"type": "text", "text": "x"}},
                    {"type": "chunk", "time": 2, "chunk": {"type": "usage", "usage": first}},
                ],
            },
        ),
        {
            "type": "llm/retry",
            "data": {"retryId": "r1", "turn": 1, "step": 1, "retry": 1, "maxRetries": 2},
        },
        {
            "type": "llm/retry-started",
            "data": {"retryId": "r1", "turn": 1, "step": 1, "retry": 1},
        },
        (
            "assistant/message",
            {
                "turn": 1,
                "step": 1,
                "message": {
                    "role": "assistant",
                    "source": {
                        "kind": "llm",
                        "provider": "deepseek-official",
                        "model": "deepseek-v4-flash",
                    },
                },
                "usage": second,
            },
        ),
        ("step/end", {"turn": 1, "step": 1}),
        ("turn/end", {"turn": 1, "reason": {"kind": "completed"}}),
    )
    draft = derive_turn_token_usage(events, 1)
    assert draft is not None
    assert (
        draft.input_tokens,
        draft.output_tokens,
        draft.cache_read_tokens,
        draft.cache_write_tokens,
        draft.total_tokens,
    ) == (1100, 50, 300, 0, 1450)
    # 首个 attempt 没有 message route，不把最终模型张冠李戴
    assert draft.model == ""


@pytest.mark.parametrize(
    "mutate",
    [
        # 缺 turn/end
        lambda evs: [e for e in evs if e["type"] != "turn/end"],
        # 缺 turn/start
        lambda evs: [e for e in evs if e["type"] != "turn/start"],
        # turn/end 轮号对不上
        lambda evs: [*evs[:-1], {"type": "turn/end", "seq": 99, "time": 1, "data": {"turn": 2}}],
        # turn/end 之后还有事件
        lambda evs: [
            *evs,
            {"type": "step/start", "seq": 99, "time": 1, "data": {"turn": 1, "step": 2}},
        ],
        # step 嵌套
        lambda evs: [
            *evs[:2],
            {"type": "step/start", "seq": 50, "time": 1, "data": {"turn": 1, "step": 2}},
            *evs[2:],
        ],
        # assistant/message 的 step 对不上
        lambda evs: [
            (e if e["type"] != "assistant/message" else {**e, "data": {**e["data"], "step": 2}})
            for e in evs
        ],
    ],
)
def test_incomplete_or_contradictory_turn_is_rejected(mutate: Any) -> None:
    events = _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12}))
    assert derive_turn_token_usage(mutate(events), 1) is None


def test_turn_without_any_usage_is_rejected() -> None:
    # 失败/中断的 attempt 没有任何 usage：不能当成 0 实测
    events = _events(
        ("turn/start", {"turn": 1}),
        ("step/start", {"turn": 1, "step": 1}),
        ("assistant/attempt", {"turn": 1, "step": 1, "stream": []}),
        ("step/end", {"turn": 1, "step": 1}),
        ("turn/end", {"turn": 1, "reason": {"kind": "error"}}),
    )
    assert derive_turn_token_usage(events, 1) is None


# ---------------------------------------------------------------- 查找/基线/轮询


def test_lookup_respects_baseline_and_rejects_multiple_new_turns(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    turn1 = _turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})
    turn2 = _turn_events(2, {"inputTokens": 20, "outputTokens": 3, "totalTokens": 23})
    _write_log(root, CWD, sid, _events(*turn1, *turn2))

    baseline = read_dsh_turn_baseline(sessions_root=root, cwd=CWD, session_id=sid)
    assert baseline == DshTurnBaseline(last_turn=2)

    # 正常路径：发 prompt 前 baseline=2，结束后只应看到唯一新轮 3
    turn3 = _turn_events(3, {"inputTokens": 30, "outputTokens": 4, "totalTokens": 34})
    path = find_session_log(root, CWD, sid)
    assert path is not None
    appended = _events(*turn3)
    for offset, event in enumerate(appended):
        event["seq"] = 100 + offset
    with path.open("ab") as fh:
        fh.write(_frame(appended[:1]))
        fh.write(_frame(appended[1:]))

    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(2)
    )
    assert result.usage is not None
    assert result.usage.turn == 3
    assert result.usage.usage.input == 30

    # baseline 落后时出现多个新完整轮：无法确定哪一轮属于本次 prompt，保持未计量
    multi = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert multi.usage is None
    assert multi.pending is False

    # baseline 等于最新轮（还没新轮）：pending，等待落盘
    ahead = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(3)
    )
    assert ahead.usage is None
    assert ahead.pending is True


def test_lookup_missing_corrupt_or_mismatched_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    # 没有目录/文件：在 prompt 前 baseline 拿不到；lookup 视作待写
    assert read_dsh_turn_baseline(sessions_root=root, cwd=CWD, session_id=sid) is None
    assert (
        lookup_dsh_turn_usage(
            sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
        ).pending
        is True
    )

    # 损坏 zstd
    path = _write_log(
        root,
        CWD,
        sid,
        _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})),
    )
    path.write_bytes(b"not-a-zstd-frame")
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is None
    assert result.pending is False
    assert read_dsh_turn_baseline(sessions_root=root, cwd=CWD, session_id=sid) is None

    # header id 与 ACP sessionId 不一致
    _write_log(
        root,
        CWD,
        sid,
        _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})),
        header=_header("other-session"),
    )
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is None and result.pending is False

    # 不支持的格式版本
    bad_version = _header(sid)
    bad_version["version"] = 3
    _write_log(
        root,
        CWD,
        sid,
        _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})),
        header=bad_version,
    )
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is None and result.pending is False

    # seq 非严格递增
    events = _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12}))
    events[2]["seq"] = events[1]["seq"]
    _write_log(root, CWD, sid, events)
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is None and result.pending is False


def test_lookup_incomplete_tail_frame_is_pending(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    path = _write_log(
        root,
        CWD,
        sid,
        _events(*_turn_events(1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12})),
        per_record_frames=False,
    )
    raw = path.read_bytes()
    # 截掉最后一部分：尾帧不完整 → 待写（不是终态损坏）
    path.write_bytes(raw[: len(raw) // 2])
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is None
    assert result.pending is True

    # 补全后立即可读
    path.write_bytes(raw)
    result = lookup_dsh_turn_usage(
        sessions_root=root, cwd=CWD, session_id=sid, baseline=DshTurnBaseline(0)
    )
    assert result.usage is not None


def test_wait_polls_until_turn_end_is_flushed(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    items = _turn_events(
        1,
        {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12},
        include_end=False,
    )
    path = _write_log(root, CWD, sid, _events(*items), per_record_frames=False)

    async def scenario() -> None:
        task = asyncio.create_task(
            wait_dsh_turn_usage(
                sessions_root=root,
                cwd=CWD,
                session_id=sid,
                baseline=DshTurnBaseline(0),
                timeout=1.0,
                poll_interval=0.01,
            )
        )
        await asyncio.sleep(0.05)
        assert not task.done()
        with path.open("ab") as fh:
            fh.write(
                _frame(
                    [
                        {
                            "type": "turn/end",
                            "seq": 99,
                            "time": 1,
                            "data": {"turn": 1, "reason": {"kind": "completed"}},
                        }
                    ]
                )
            )
        found = await task
        assert found is not None
        assert found.turn == 1
        assert found.usage.total == 12

    asyncio.run(scenario())


def test_wait_times_out_and_corrupt_returns_immediately(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid = "s-1"
    _write_log(
        root,
        CWD,
        sid,
        _events(
            *_turn_events(
                1, {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12}, include_end=False
            )
        ),
    )

    async def scenario() -> None:
        started = time.monotonic()
        found = await wait_dsh_turn_usage(
            sessions_root=root,
            cwd=CWD,
            session_id=sid,
            baseline=DshTurnBaseline(0),
            timeout=0.08,
            poll_interval=0.01,
        )
        assert found is None
        assert time.monotonic() - started >= 0.05

        # 损坏日志：终态不可用，不要等到超时
        path = find_session_log(root, CWD, sid)
        assert path is not None
        path.write_bytes(b"garbage")
        started = time.monotonic()
        found_corrupt = await wait_dsh_turn_usage(
            sessions_root=root,
            cwd=CWD,
            session_id=sid,
            baseline=DshTurnBaseline(0),
            timeout=1.5,
            poll_interval=0.01,
        )
        assert found_corrupt is None
        assert time.monotonic() - started < 0.5

    asyncio.run(scenario())


def test_two_concurrent_sessions_do_not_cross_turns(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    sid_a, sid_b = "sess-a", "sess-b"
    _write_log(
        root,
        CWD,
        sid_a,
        _events(*_turn_events(1, {"inputTokens": 11, "outputTokens": 1, "totalTokens": 12})),
    )
    _write_log(
        root,
        CWD,
        sid_b,
        _events(*_turn_events(1, {"inputTokens": 22, "outputTokens": 2, "totalTokens": 24})),
    )

    async def scenario() -> tuple[Any, Any]:
        return await asyncio.gather(
            wait_dsh_turn_usage(
                sessions_root=root,
                cwd=CWD,
                session_id=sid_a,
                baseline=DshTurnBaseline(0),
                timeout=1.0,
                poll_interval=0.01,
            ),
            wait_dsh_turn_usage(
                sessions_root=root,
                cwd=CWD,
                session_id=sid_b,
                baseline=DshTurnBaseline(0),
                timeout=1.0,
                poll_interval=0.01,
            ),
        )

    found_a, found_b = asyncio.run(scenario())
    assert found_a is not None and found_a.usage.input == 11
    assert found_b is not None and found_b.usage.input == 22
