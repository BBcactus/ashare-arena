"""读取 DSH 本地会话日志里的真实逐轮 token 用量（item 570）。

背景：DSH 官方 ACP adapter（`@deepseek-ai/dsh-acp@0.3.0-rc.4`）只通过
`usage_update` 上报上下文占用 `used/size`，`session/prompt` 响应只有
`stopReason`，不报本轮 input/output/cache 分项。但 DSH 自己会把每个
`assistant/message` / `assistant/attempt` 的 provider 原生 usage 落进本地会话日志
（`<dsh_home>/sessions/<projectKey>/<encodedSessionId>/session.vN.jsonl[.zstd]`），
因此可以按轮次读出实测分项。

口径与边界（都以 DSH 官方源码为准，不猜）：

- 路径编码、文件名规则来自 `dsh-session-persistence-jsonl/src/format.ts`。
- 轮次用量折叠规则来自 `dsh-token-meter/src/turn-usage.ts` 的
  `deriveTurnTokenUsage`：只有从 `turn/start` 到 `turn/end` 的完整、结构自洽的一轮
  才给出用量；缺边界、缺字段、计数非法、total 矛盾一律视为「不可用」。
- DSH 的 token 字段互不重叠：`inputTokens` 只含未命中缓存的输入，
  `totalTokens = input + output + cacheRead + cacheWrite`，与 `TokenUsage` 线格式一致。
- 比官方更严的一点：`totalTokens` 存在但某个 cache 分项缺字段时，只有
  `total - output == 已知 input + 已知 cache`（即缺失分项确为 0）才接受；否则拒绝，
  避免把「字段不全」当成 0 或把差额猜进某个桶。
- 文件是多段独立 zstd frame 顺序追加；读到半截尾帧只表示「还没写完」（可轮询），
  校验和错误 / JSON 损坏 / header 不匹配才是终态不可用。
- 不读 `.credentials.yaml` 或任何认证文件；只读会话日志。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

import zstandard

from app.agent.listener.usage import TokenUsage

logger = logging.getLogger(__name__)

#: 当前 DSH 本地会话日志格式版本（`session.v4.jsonl[.zstd]`）
DSH_SESSION_FORMAT_VERSION = 4
#: `run_record.usage_source` / usage 事件里的来源标记
DSH_USAGE_SOURCE = "dsh_session"
#: `session/prompt` 返回后等 DSH 把本轮末尾记录 flush 到磁盘的上限。
#: DSH 实时写批延迟上限 200ms；正常路径实测 0~15ms 可读，2s 留足余量。
DSH_USAGE_WAIT_SECONDS = 2.0
DSH_USAGE_POLL_SECONDS = 0.1

_MAX_SAFE_INT = 2**53 - 1
_SAFE_ASCII_UNITS = frozenset(
    list(range(ord("A"), ord("Z") + 1))
    + list(range(ord("a"), ord("z") + 1))
    + list(range(ord("0"), ord("9") + 1))
    + [ord("."), ord("_"), ord("-")]
)
_LOG_FILENAME_RE = re.compile(r"^session(?:\.v([1-9][0-9]*))?\.jsonl(?:\.zstd)?$")
_MISSING = object()


class _CorruptLog(Exception):
    """会话日志损坏 / 结构不合法，继续轮询也不会变好。"""


class _IncompleteLog(Exception):
    """会话日志尾部正在写（半截 zstd frame / 未结束的行），可稍后重读。"""


@dataclass(frozen=True, slots=True)
class DshTurnUsage:
    """一轮 DSH prompt 的实测 token 用量。"""

    turn: int
    usage: TokenUsage
    #: 本轮所有 attempt 共用同一个模型时给出；多模型或无归属时留空。
    model: str = ""

    def event_payload(self, context: TokenUsage | None = None) -> dict[str, Any]:
        """与 ACP usage payload 同形的 `usage` 事件体（带上已观测到的上下文窗口）。"""
        usage = self.usage
        payload: dict[str, Any] = {
            "input_tokens": usage.input,
            "output_tokens": usage.output,
            "cache_read_tokens": usage.cache_read,
            "cache_write_tokens": usage.cache_write,
            "measured": True,
            "source": usage.source,
        }
        if self.model:
            payload["model"] = self.model
        if (
            context is not None
            and context.context_used is not None
            and context.context_size is not None
        ):
            payload["context_used"] = context.context_used
            payload["context_size"] = context.context_size
            if context.context_source:
                payload["context_source"] = context.context_source
            if context.context_at is not None:
                payload["context_updated_at"] = context.context_at
        return payload


@dataclass(frozen=True, slots=True)
class DshTurnBaseline:
    """发 prompt 之前日志里已有的最大轮次；新轮次必须严格大于它。"""

    last_turn: int


@dataclass(frozen=True, slots=True)
class DshTurnLookup:
    """一次日志查找结果：找到用量、还在写（可轮询）、或终态不可用。"""

    usage: DshTurnUsage | None = None
    pending: bool = False


@dataclass(frozen=True, slots=True)
class _DshDraft:
    """官方 `deriveTurnTokenUsage` 的原始输出（未映射 TokenUsage）。"""

    turn: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_tokens: int
    model: str


# ---------------------------------------------------------------- 路径规则


def _utf16_units(text: str) -> list[int]:
    raw = text.encode("utf-16-le", errors="surrogatepass")
    return [raw[i] | (raw[i + 1] << 8) for i in range(0, len(raw), 2)]


def _escape_unit(unit: int) -> str:
    if unit != ord("~") and unit in _SAFE_ASCII_UNITS:
        return chr(unit)
    return f"~{unit:04X}"


def encode_session_segment(session_id: str) -> str:
    """等价于 DSH `encodeSegment`：把任意 sessionId 编成一个安全路径段。"""
    if not session_id:
        raise ValueError("session id 不能为空")
    if session_id == ".":
        return "~002E"
    if session_id == "..":
        return "~002E~002E"
    return "".join(_escape_unit(unit) for unit in _utf16_units(session_id))


def project_key(cwd: str) -> str:
    """等价于 DSH `projectKey`：把 cwd 编成项目目录名。"""
    if not cwd:
        raise ValueError("cwd 不能为空")
    readable: list[str] = []
    separator_run = False
    for unit in _utf16_units(cwd):
        ch = chr(unit) if unit < 128 else ""
        if ch in ("/", "\\", ":"):
            if not separator_run:
                readable.append("-")
            separator_run = True
        elif unit != ord("~") and unit in _SAFE_ASCII_UNITS:
            readable.append(ch)
            separator_run = False
        else:
            readable.append(f"~{unit:04X}")
            separator_run = False
    slug = "".join(readable).lstrip("-") or "root"
    return f"--{slug[:251]}--"


def dsh_session_dir(sessions_root: Path, cwd: Path | str, session_id: str) -> Path:
    """DSH 会话目录：`<root>/<projectKey(cwd)>/<encodeSegment(sessionId)>`。"""
    return sessions_root / project_key(str(cwd)) / encode_session_segment(session_id)


def find_session_log(sessions_root: Path, cwd: Path | str, session_id: str) -> Path | None:
    """找该会话最高版本的 canonical 日志文件（`.zstd` 与明文同名时优先 `.zstd`）。"""
    try:
        session_dir = dsh_session_dir(sessions_root, cwd, session_id)
        entries = list(session_dir.iterdir())
    except (OSError, ValueError):
        return None
    best: tuple[int, int, Path] | None = None
    for entry in entries:
        if not entry.is_file():
            continue
        match = _LOG_FILENAME_RE.match(entry.name)
        if not match:
            continue
        version = int(match.group(1) or 0)
        # 同一版本两种压缩并存不符合 DSH 契约；固定偏好 zstd，保证结果确定
        compressed = 1 if entry.name.endswith(".zstd") else 0
        candidate = (version, compressed, entry)
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    return best[2] if best is not None else None


# ---------------------------------------------------------------- 日志解码


def _decompress_zstd(raw: bytes) -> bytes:
    """解码按顺序追加的多个独立 zstd frame。

    末尾半截 frame（并发写盘时可能短暂可见）抛 `_IncompleteLog` 等下次轮询；
    校验和错误 / 非 zstd 数据抛 `_CorruptLog`。
    """
    if not raw:
        raise _IncompleteLog("空文件")
    decompressor = zstandard.ZstdDecompressor()
    chunks: list[bytes] = []
    remaining = raw
    while remaining:
        stream = decompressor.decompressobj()
        try:
            chunk = stream.decompress(remaining)
        except zstandard.ZstdError as exc:
            raise _CorruptLog(f"zstd 解码失败：{exc}") from exc
        if not stream.eof:
            raise _IncompleteLog("末尾 zstd frame 尚未写完")
        chunks.append(chunk)
        if not stream.unused_data:
            break
        if len(stream.unused_data) == len(remaining):
            raise _CorruptLog("zstd frame 未消费任何输入")
        remaining = stream.unused_data
    return b"".join(chunks)


def _decode_log_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise _IncompleteLog("日志文件不存在") from exc
    except OSError as exc:
        raise _CorruptLog(f"读取日志失败：{exc}") from exc
    payload = _decompress_zstd(raw) if path.name.endswith(".zstd") else raw
    if path.name.endswith(".zstd") and not payload:
        raise _IncompleteLog("zstd 日志暂无内容")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        # 明文日志可能在追加一行写到一半时被读到；有替换错就视为未写完，
        # 轮询超时后调用方仍保持未计量。
        raise _IncompleteLog(f"日志 UTF-8 未写完：{exc}") from exc


def _parse_records(text: str, session_id: str) -> list[Mapping[str, Any]]:
    """解析并校验 header 与事件行；任何结构损坏都抛 `_CorruptLog`。"""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise _IncompleteLog("日志还没有内容")
    last_incomplete = False
    if text and not text.endswith("\n"):
        # 明文追加半行：本次不可用，但下一轮可以重读
        last_incomplete = True
    parsed: list[Mapping[str, Any]] = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            if last_incomplete and index == len(lines) - 1:
                raise _IncompleteLog("日志最后一行尚未写完") from exc
            raise _CorruptLog(f"第 {index + 1} 行不是合法 JSON：{exc}") from exc
        if not isinstance(record, Mapping):
            raise _CorruptLog(f"第 {index + 1} 行不是对象")
        parsed.append(record)
    if not parsed:
        raise _IncompleteLog("日志还没有记录")
    header = parsed[0]
    if header.get("type") != "session":
        raise _CorruptLog("首行不是 session header")
    if header.get("version") != DSH_SESSION_FORMAT_VERSION:
        raise _CorruptLog(f"不支持的 DSH 会话格式版本：{header.get('version')!r}")
    if header.get("id") != session_id:
        raise _CorruptLog("header.id 与 ACP sessionId 不一致")
    prev_seq: int | None = None
    for record in parsed[1:]:
        event_type = record.get("type")
        data = record.get("data")
        seq = record.get("seq")
        if not isinstance(event_type, str) or not isinstance(data, Mapping):
            raise _CorruptLog("事件行缺少 type 或 data")
        if not _is_count(seq):
            raise _CorruptLog(f"事件 {event_type} 的 seq 非法")
        if prev_seq is not None and seq <= prev_seq:
            raise _CorruptLog("事件 seq 非严格递增")
        prev_seq = seq
    return parsed


def _read_events(path: Path, session_id: str) -> list[Mapping[str, Any]]:
    text = _decode_log_text(path)
    records = _parse_records(text, session_id)
    return records[1:]


# ---------------------------------------------------------------- 用量折叠


def _is_count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_SAFE_INT


def _safe_sum(values: Sequence[int]) -> int | None:
    total = 0
    for value in values:
        total += value
        if total > _MAX_SAFE_INT:
            return None
    return total


@dataclass(frozen=True, slots=True)
class _NormalizedAttempt:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_tokens: int
    model: str


@dataclass(frozen=True, slots=True)
class _AttemptState:
    kind: str  # idle | open | finishClosed | settled
    turn: int = 0
    step: int = 0
    sample: Mapping[str, Any] | None = None
    settled_by: str = ""


def _stream_usage(stream: object) -> Mapping[str, Any] | None:
    """`lastAssistantStreamChunk(stream, 'usage')`：从后往前找 usage chunk。"""
    if not isinstance(stream, Sequence) or isinstance(stream, (str, bytes, bytearray)):
        return None
    for record in reversed(stream):
        if not isinstance(record, Mapping) or record.get("type") != "chunk":
            continue
        chunk = record.get("chunk")
        if isinstance(chunk, Mapping) and chunk.get("type") == "usage":
            usage = chunk.get("usage")
            return usage if isinstance(usage, Mapping) else None
    return None


def _message_route(message: object) -> str:
    if not isinstance(message, Mapping):
        return ""
    source = message.get("source")
    if not isinstance(source, Mapping):
        return ""
    provider = source.get("provider")
    model = source.get("model")
    if isinstance(provider, str) and provider and isinstance(model, str) and model:
        return model
    return ""


def _normalize_usage(usage: Mapping[str, Any], model: str) -> _NormalizedAttempt | None:
    raw_input = usage.get("inputTokens", _MISSING)
    raw_output = usage.get("outputTokens", _MISSING)
    if not _is_count(raw_input) or not _is_count(raw_output):
        return None
    raw_cache_read = usage.get("cacheReadTokens", _MISSING)
    raw_cache_write = usage.get("cacheWriteTokens", _MISSING)
    if raw_cache_read is not _MISSING and not _is_count(raw_cache_read):
        return None
    if raw_cache_write is not _MISSING and not _is_count(raw_cache_write):
        return None
    raw_reasoning = usage.get("reasoningTokens", _MISSING)
    if raw_reasoning is not _MISSING and (
        not _is_count(raw_reasoning) or raw_reasoning > raw_output
    ):
        return None

    input_tokens = int(raw_input)
    output_tokens = int(raw_output)
    cache_read = raw_cache_read if _is_count(raw_cache_read) else None
    cache_write = raw_cache_write if _is_count(raw_cache_write) else None
    known_prompt = _safe_sum(
        [input_tokens]
        + ([cache_read] if cache_read is not None else [])
        + ([cache_write] if cache_write is not None else [])
    )
    if known_prompt is None:
        return None

    raw_total = usage.get("totalTokens", _MISSING)
    if raw_total is not _MISSING:
        if not _is_count(raw_total):
            return None
        total_tokens = int(raw_total)
        exact_prompt = total_tokens - output_tokens
        if not _is_count(exact_prompt) or exact_prompt < known_prompt:
            return None
        if cache_read is not None and cache_write is not None:
            if exact_prompt != known_prompt:
                return None
        elif exact_prompt != known_prompt:
            # 缺一个 cache 分项且 total 对不上已知和：差额无法归属，按字段不全拒绝
            return None
    else:
        if cache_read is None or cache_write is None:
            return None
        derived_total = _safe_sum([known_prompt, output_tokens])
        if derived_total is None:
            return None
        total_tokens = derived_total

    return _NormalizedAttempt(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read or 0,
        cache_write_tokens=cache_write or 0,
        total_tokens=total_tokens,
        model=model,
    )


def _aggregate_attempts(
    attempts: Sequence[_NormalizedAttempt], turn: int
) -> _DshDraft | None:
    if not attempts:
        return None
    input_tokens = _safe_sum([attempt.input_tokens for attempt in attempts])
    output_tokens = _safe_sum([attempt.output_tokens for attempt in attempts])
    total_tokens = _safe_sum([attempt.total_tokens for attempt in attempts])
    cache_read_tokens = _safe_sum([attempt.cache_read_tokens for attempt in attempts])
    cache_write_tokens = _safe_sum([attempt.cache_write_tokens for attempt in attempts])
    if (
        input_tokens is None
        or output_tokens is None
        or total_tokens is None
        or cache_read_tokens is None
        or cache_write_tokens is None
    ):
        return None
    models = {attempt.model for attempt in attempts if attempt.model}
    # 有尝试缺模型归属或出现多个模型时不报单一 model，避免张冠李戴
    model = next(iter(models)) if len(models) == 1 and all(a.model for a in attempts) else ""
    return _DshDraft(
        turn=turn,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        total_tokens=total_tokens,
        model=model,
    )


def derive_turn_token_usage(
    events: Sequence[Mapping[str, Any]], turn: int
) -> _DshDraft | None:
    """折叠一轮从 `turn/start` 到 `turn/end` 的事件，镜像官方 `deriveTurnTokenUsage`。"""
    state = _AttemptState(kind="idle")
    attempts: list[_NormalizedAttempt] = []
    seen_turn: int | None = None
    saw_end = False
    invalid = False

    def data_of(event: Mapping[str, Any]) -> Mapping[str, Any]:
        data = event.get("data")
        return data if isinstance(data, Mapping) else {}

    def same_int(value: object, expected: int) -> bool:
        return _is_count(value) and value == expected

    def same_attempt(state_turn: int, state_step: int, data: Mapping[str, Any]) -> bool:
        return (
            state.kind != "idle"
            and same_int(data.get("turn"), state_turn)
            and same_int(data.get("step"), state_step)
        )

    def close_open(model: str = "") -> bool:
        if state.kind != "open" or state.sample is None:
            return False
        normalized = _normalize_usage(state.sample, model)
        if normalized is None:
            return False
        attempts.append(normalized)
        return True

    for event in events:
        if invalid:
            break
        event_type = event.get("type")
        data = data_of(event)
        if event_type == "turn/start":
            if seen_turn is not None or state.kind != "idle":
                invalid = True
            else:
                event_turn = data.get("turn")
                if not _is_count(event_turn):
                    invalid = True
                else:
                    seen_turn = int(event_turn)
            continue
        if seen_turn is None:
            invalid = True
            break
        if event_type == "turn/end":
            if published_turn(data) != seen_turn or state.kind != "idle" or saw_end:
                invalid = True
            else:
                saw_end = True
            continue
        if saw_end:
            invalid = True
            break
        if event_type == "step/start":
            data_turn = data.get("turn")
            data_step = data.get("step")
            if (
                not same_int(data_turn, seen_turn)
                or not _is_count(data_step)
                or state.kind != "idle"
            ):
                invalid = True
            else:
                state = _AttemptState(kind="open", turn=seen_turn, step=int(data_step))
            continue
        if event_type == "llm/retry-started":
            if (
                not same_int(data.get("turn"), seen_turn)
                or state.kind != "settled"
                or state.settled_by != "retry"
                or not same_attempt(state.turn, state.step, data)
            ):
                invalid = True
            else:
                state = _AttemptState(kind="open", turn=seen_turn, step=state.step)
            continue
        if event_type == "assistant/attempt":
            if (
                not same_int(data.get("turn"), seen_turn)
                or state.kind != "open"
                or not same_attempt(state.turn, state.step, data)
            ):
                invalid = True
                continue
            sample = _stream_usage(data.get("stream"))
            if sample is None:
                sample = state.sample
            state = _AttemptState(
                kind="open", turn=seen_turn, step=state.step, sample=sample
            )
            if not close_open():
                invalid = True
            else:
                state = _AttemptState(kind="finishClosed", turn=seen_turn, step=state.step)
            continue
        if event_type == "assistant/message":
            if (
                not same_int(data.get("turn"), seen_turn)
                or state.kind != "open"
                or not same_attempt(state.turn, state.step, data)
            ):
                invalid = True
                continue
            raw_usage = data.get("usage")
            message_sample: Mapping[str, Any] | None
            if raw_usage is not None:
                message_sample = raw_usage if isinstance(raw_usage, Mapping) else {}
            else:
                message_sample = _stream_usage(data.get("stream"))
            if message_sample is not None:
                state = _AttemptState(
                    kind="open",
                    turn=seen_turn,
                    step=state.step,
                    sample=message_sample,
                )
            if not close_open(_message_route(data.get("message"))):
                invalid = True
            else:
                state = _AttemptState(
                    kind="settled", turn=seen_turn, step=state.step, settled_by="message"
                )
            continue
        if event_type == "llm/retry":
            if (
                not same_int(data.get("turn"), seen_turn)
                or state.kind == "idle"
                or not same_attempt(state.turn, state.step, data)
            ):
                invalid = True
                continue
            if state.kind == "settled" or (state.kind == "open" and not close_open()):
                invalid = True
            if not invalid:
                state = _AttemptState(
                    kind="settled", turn=seen_turn, step=state.step, settled_by="retry"
                )
            continue
        if event_type == "step/end":
            if (
                not same_int(data.get("turn"), seen_turn)
                or state.kind == "idle"
                or not same_attempt(state.turn, state.step, data)
            ):
                invalid = True
                continue
            if state.kind == "open" and not close_open():
                invalid = True
            if not invalid:
                state = _AttemptState(kind="idle")

    if invalid or not saw_end or state.kind != "idle" or seen_turn != turn:
        return None
    return _aggregate_attempts(attempts, turn)


def published_turn(data: Mapping[str, Any]) -> int | None:
    """从事件 data 里取合法 turn 号。"""
    value = data.get("turn")
    return int(value) if _is_count(value) else None


# ---------------------------------------------------------------- 对外入口


def _turn_number_of(record: Mapping[str, Any]) -> int | None:
    data = record.get("data")
    if not isinstance(data, Mapping):
        return None
    return published_turn(data)


def _baseline_from_events(events: Sequence[Mapping[str, Any]]) -> DshTurnBaseline:
    highest = 0
    for event in events:
        turn = _turn_number_of(event)
        if turn is not None and turn > highest:
            highest = turn
    return DshTurnBaseline(last_turn=highest)


def read_dsh_turn_baseline(
    *, sessions_root: Path, cwd: Path | str, session_id: str
) -> DshTurnBaseline | None:
    """发 prompt 之前记录日志里已有的最大轮次。

    找不到日志、日志尚不可读或结构不合法时返回 None（调用方据此放弃本地读取，
    本轮保持未计量）。DSH `session/new` 返回前会 flush header，所以新建会话这里
    应能看到只有 header 的日志文件。
    """
    if not session_id or not str(cwd):
        return None
    path = find_session_log(sessions_root, cwd, session_id)
    if path is None:
        return None
    try:
        events = _read_events(path, session_id)
    except (_CorruptLog, _IncompleteLog) as exc:
        logger.warning("DSH 本地会话日志基线不可用（session=%s）：%s", session_id, exc)
        return None
    return _baseline_from_events(events)


def lookup_dsh_turn_usage(
    *,
    sessions_root: Path,
    cwd: Path | str,
    session_id: str,
    baseline: DshTurnBaseline,
) -> DshTurnLookup:
    """读取 baseline 之后唯一新增且完整的一轮用量。

    - `usage` 非空：拿到实测分项。
    - `pending=True`：日志尾部还没写完（半截 frame、轮次尚未 `turn/end`），可再读。
    - 两者皆空：日志缺失/损坏/字段不全/出现多个新轮次，终态不可用。
    """
    if not session_id or not str(cwd):
        return DshTurnLookup()
    path = find_session_log(sessions_root, cwd, session_id)
    if path is None:
        return DshTurnLookup(pending=True)
    try:
        events = _read_events(path, session_id)
    except _IncompleteLog:
        return DshTurnLookup(pending=True)
    except _CorruptLog as exc:
        logger.warning("DSH 本地会话日志不可用（session=%s）：%s", session_id, exc)
        return DshTurnLookup()

    complete: list[tuple[int, list[Mapping[str, Any]]]] = []
    open_turn: int | None = None
    open_events: list[Mapping[str, Any]] = []
    for event in events:
        event_type = event.get("type")
        data = event.get("data")
        if not isinstance(data, Mapping):
            continue
        if event_type == "turn/start":
            turn = published_turn(data)
            if turn is None or open_turn is not None:
                logger.warning("DSH 本地会话日志 turn/start 结构异常（session=%s）", session_id)
                return DshTurnLookup()
            open_turn = turn
            open_events = [event]
            continue
        if open_turn is None:
            # 没有 turn/start 的 turn 事件不属于可证明完整的一轮
            continue
        open_events.append(event)
        if event_type == "turn/end":
            if published_turn(data) != open_turn:
                logger.warning(
                    "DSH 本地会话日志 turn/end 与 turn/start 不配对（session=%s）", session_id
                )
                return DshTurnLookup()
            if open_turn > baseline.last_turn:
                complete.append((open_turn, open_events))
            open_turn = None
            open_events = []

    if len(complete) > 1:
        logger.warning(
            "DSH 本地会话日志出现多个新轮次（session=%s，baseline=%d，new=%s），保持未计量",
            session_id,
            baseline.last_turn,
            [turn for turn, _ in complete],
        )
        return DshTurnLookup()
    if not complete:
        # 还没有完整的新轮次：可能在写，也可能本轮没产生 turn
        return DshTurnLookup(pending=True)
    turn, turn_events = complete[0]
    draft = derive_turn_token_usage(turn_events, turn)
    if draft is None:
        logger.warning("DSH 本地会话日志本轮用量不完整（session=%s turn=%d）", session_id, turn)
        return DshTurnLookup()
    usage = TokenUsage(
        input=draft.input_tokens,
        output=draft.output_tokens,
        cache_read=draft.cache_read_tokens,
        cache_write=draft.cache_write_tokens,
        measured=True,
        source=DSH_USAGE_SOURCE,
    )
    return DshTurnLookup(usage=DshTurnUsage(turn=turn, usage=usage, model=draft.model))


async def wait_dsh_turn_usage(
    *,
    sessions_root: Path,
    cwd: Path | str,
    session_id: str,
    baseline: DshTurnBaseline,
    timeout: float = DSH_USAGE_WAIT_SECONDS,
    poll_interval: float = DSH_USAGE_POLL_SECONDS,
) -> DshTurnUsage | None:
    """轮询直到找到本轮实测用量 / 终态不可用 / 超时（超时保持未计量）。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        result = await asyncio.to_thread(
            lookup_dsh_turn_usage,
            sessions_root=sessions_root,
            cwd=cwd,
            session_id=session_id,
            baseline=baseline,
        )
        if result.usage is not None:
            return result.usage
        if not result.pending:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(poll_interval, remaining))
