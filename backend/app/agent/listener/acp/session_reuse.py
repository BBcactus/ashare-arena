"""ACP 会话跨轮复用的记录编码与门槛判断（纯函数，不碰网络/进程）。

为什么要有这一层：ACP 每轮唤醒是一个独立进程，adapter 会话号只活在进程内；不复用
就等于每轮重新灌全量上下文。

**策略：一个 agent 一个 cli 续用，但按自然日切换。** 真实使用里没人频繁换会话，
上下文压力由客户端压缩（owner 装了 billion-context），不靠「隔一会儿就新开」来控制；
而交易盘的语境每天都不一样，跨天还带着昨天的会话容易让 agent 拿旧判断当今天。所以复用闸是：

1. **复用默认开**（`ARENA_ACP_REUSE=0` 才关，留给排查/降级用）；
2. **同 agent、同 workdir**——adapter 的会话按 cwd 归档，换了目录 `session/load`
   也找不到（与 CLI `--resume` 同一个前提）；
3. **上轮正常说完**（`stop_reason=end_turn`）——error / cancel / 超时的会话不复用，
   并且要把记录清掉，否则下一轮会拿一个半截会话当上下文；
4. **跨自然日不复用**（北京时区）——`ended_at` 与当轮 `now` 不在同一天就新开。
   用自然日而不用交易日：owner 要的是「每天换一次」，跨交易日必然跨自然日，
   自然日判据最简单可预测（不依赖 holidays.json）；
5. **空闲窗口是可选项**（`ARENA_ACP_REUSE_MINUTES`，默认 0 = 不设窗口；显式配 >0
   才在空闲超时后重开）。

不复用的场景只剩：用户 `/new`、agent unbind/删除、上轮异常收尾、跨自然日、load 失败降级、
（若显式配了窗口）空闲超时。

记录里除了会话号与复用闸要用的元数据，还带三样轮换用的字段：`turns`（已跑轮数）、
`total_tokens`（累计吞吐，含缓存输入）、`rotate_requested_at` / `rotate_reason`（agent
请求在下一个轮次边界换新会话的标记）。本模块的 `rotate_verdict` 决定「这个轮次边界要不要
换新会话」，`build_handoff_summary` 拼交接摘要；真正的归档/清记录/新开在 daemon 里执行。

**轮换是保险丝，不是日常策略**：判据是累计吞吐（含缓存输入），默认 200M；缓存命中让长会话
成本很低，30~100M 都还算小对话。上下文窗口的占用由客户端压缩负责，不按它做文章。

记录落在 `agent_conversation.cli_sessions`（JSONB `{key: value}`），键用
`acp:<cli>` **与 CLI 的 `<cli>` 分开**：CLI 的 `--resume` 读的是裸会话号，ACP 存的是
带元数据的 JSON 串，混用会互相覆盖。值编码成紧凑 JSON（服务端字段上限 200 字符，
所以 workdir 只存摘要），脏数据一律当「没有记录」降级新开，绝不让轮次失败。

**会话按线路分键**（`docs/design/agent-room-event-hub.md` §2.8 断点 9）：群聊轮用
`acp:<cli>:room:{id}` / `claude:room:{id}` / `rk:<cli>:room:{id}`，每个房间一条独立会话；
DM / 交易 / 竞争 / 后台轮仍是不带后缀的旧键，逐字节不变。会话只是执行队列，记忆
（workdir / 笔记 / memory 文件）仍跟 agent 走——分身的是会话号，不是记忆。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.shared.kernel.time import CN_TZ

logger = logging.getLogger(__name__)

#: 落库键前缀：`acp:<cli>`，与 CLI 索引用同一个 JSONB 字段但互不覆盖
SESSION_KEY_PREFIX = "acp:"
#: CLI 会话的重建指纹键前缀：`rk:<cli>`（裸键只放纯会话号）
SESSION_REBUILD_KEY_PREFIX = "rk:"
#: 空闲窗口（分钟）：0 = 不设窗口，会话一直复用（对齐 CLI 的长期续用）
DEFAULT_REUSE_MINUTES = 0
#: 可选的空闲窗口；只有显式配 >0 才生效
REUSE_MINUTES_ENV = "ARENA_ACP_REUSE_MINUTES"
#: 复用总开关；默认开，`0/false/off/no` 关（ACP 出问题时的降级旋钮）
REUSE_ENABLED_ENV = "ARENA_ACP_REUSE"
#: 只有正常说完的会话才值得续用；max_tokens/refusal 也按异常处理（上下文可能已满/被拒）
REUSABLE_STOP_REASONS = frozenset({"end_turn"})
#: 轮换原因在记录里的最大长度（记录要稳在服务端 200 字符上限内）
ROTATE_REASON_MAX = 24
#: 自动轮换阈值：累计吞吐（含缓存输入）达到它就换新会话；`0` 关闭自动轮换
ROTATE_TOKENS_ENV = "ARENA_ACP_ROTATE_TOKENS"
#: 默认 2e8：保险丝，不是日常策略（30~100M 都还算小对话）
DEFAULT_ROTATE_TOKENS = 200_000_000
#: 交接摘要带多少条最近对话；服务端 `/chat/messages` 的 limit 上限是 50（item 223）
HANDOFF_TURNS_ENV = "ARENA_ACP_HANDOFF_TURNS"
DEFAULT_HANDOFF_TURNS = 8
MAX_HANDOFF_TURNS = 50
#: 单条对话在摘要里的最大字数（长回答只留开头，避免摘要自己撑爆 prompt）
HANDOFF_MESSAGE_CHARS = 500
#: 群聊线路前缀：一条会话线 = 一个房间（`room:{room_id}`）
ROOM_LINE_PREFIX = "room:"
#: 线路分隔符：`acp:claude:room:12` / `claude:room:12` / `rk:claude:room:12`
LINE_SEPARATOR = ":"


def line_key(room_id: object = "") -> str:
    """会话线路：群聊轮按房间分线，其余轮共用默认线（空串）。

    判据必须与 `prompt.room_context_from_payload` 一致——daemon 传的就是它解出来的
    `room_id`。room 段、重建指纹、会话键三处走同一条线，否则 room 轮会落回 DM 会话：
    拿旧房间的成员表说话，或在重建时把 DM 会话冲掉。

    返回空串 = 默认线：`session_key` / `cli_rebuild_key` / CLI 裸键都不加后缀，
    与「独立 room session」落地前**逐字节相同**（DM / 交易 / 竞争轮不受影响）。
    """
    if room_id is None or room_id == "":
        return ""
    return f"{ROOM_LINE_PREFIX}{room_id}"


def session_key(cli: str, line: str = "") -> str:
    """`agent_conversation.cli_sessions` 里 ACP 记录的键。

    `line` 是 `line_key` 的返回值：空串 → `acp:<cli>`（默认线，不变）；
    群聊轮 → `acp:<cli>:room:{id}`，每个房间一条独立会话：room 轮的重建/轮换
    只动自己那条线，不会清掉 DM 的会话记录，反之亦然。
    """
    return (
        f"{SESSION_KEY_PREFIX}{cli}{LINE_SEPARATOR}{line}"
        if line
        else f"{SESSION_KEY_PREFIX}{cli}"
    )


def cli_session_key(cli: str, line: str = "") -> str:
    """CLI 裸会话号的键（值就是纯会话号，不带元数据）。

    与 `session_key` 同样按线分键：room 轮写 `claude:room:{id}`，否则 room 轮写回
    的会话号会覆盖 DM 的裸键，下一轮 DM 会 resume 到 room 的会话上。
    """
    return f"{cli}{LINE_SEPARATOR}{line}" if line else cli


def cli_rebuild_key(cli: str, line: str = "") -> str:
    """CLI 会话的 static 段指纹键（与裸 `<cli>` 键并列，不覆盖会话号）。

    CLI 的裸键存的是**纯会话号**（服务端接口/前端按字符串直接展示），塞不下元数据，
    所以指纹单独一个键。CLI 每轮都是新进程、`--append-system-prompt` 每轮都带，
    之所以也跟着换会话：保持「system 段变了就换会话」这一条对所有客户端一致，
    不让两种传输在同一个 agent 上留下两套会话语义。按线分键：一条线重建不换掉
    另一条线的会话。
    """
    return (
        f"{SESSION_REBUILD_KEY_PREFIX}{cli}{LINE_SEPARATOR}{line}"
        if line
        else f"{SESSION_REBUILD_KEY_PREFIX}{cli}"
    )


def workdir_key(workdir: str | Path) -> str:
    """workdir 摘要：绝对路径 + 平台大小写归一后取 sha1（服务端字段只有 200 字符）。"""
    normalized = os.path.normcase(os.path.abspath(str(workdir)))
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SessionRecord:
    """上一轮 ACP 会话的可复用快照。"""

    session_id: str
    #: `workdir_key()` 的摘要，不存原路径（字段长度 + 隐私）
    workdir: str
    #: 上一次结束的 epoch 秒
    ended_at: float
    #: 结束原因：end_turn / error / cancel / timeout / switched（客户端主动切换）
    stop_reason: str
    #: 这条会话已经跑过多少轮（含本轮）
    turns: int = 0
    #: 最近一次 usage 的上下文用量（ACP usage_update 的 totalTokens / 事件里的 total_tokens）。
    context_tokens: int = 0
    #: 这条会话**累计**吞吐：每轮 `TokenUsage.total`（input + cache_read + cache_write + output，
    #: 含缓存输入）逐轮相加。轮换判据将来按这个值比阈值（默认 200M），不按上下文占用。
    total_tokens: int = 0
    #: 轮换标记：agent 通过 MCP 工具请求「下一个轮次边界换新会话」时写入（epoch 秒，0 = 未请求）。
    #: 生效只在轮次边界（daemon 的复用闸），**不打断进行中的轮次**。
    rotate_requested_at: float = 0.0
    #: 轮换原因（agent 自己写的短句，最多保留 24 字符，避免撑爆 200 字符上限）
    rotate_reason: str = ""
    #: 写入这条会话时的重建指纹（`prompt.rebuild_fingerprint`，12 位，item 273 S1）。
    #: 唤醒时与当前指纹比对：变了就**不 resume**，新开会话重新注入 system 段——
    #: system 提示词只在会话新建时注入一次，改了必须换会话才能生效（且保住前缀缓存）。
    #: 与旧的 static 文本哈希不同：只哈希「会改变 system 段内容」的配置，静态文本
    #: 里 role/playbook 文案变了但重建键没变时，续用会话沿用旧段（owner 拍板：只通知不重建）。
    #: 老记录还是 `"sh"` 键（static 文本哈希）→ 当成不一致，换一次会话。
    rebuild_key: str = ""
    #: 写入这条会话时的 owner 笔记哈希（`daemon.py` 算的 `sha256[:12]`，item 273-S3）。
    #: 唤醒时与当前笔记哈希比对：相同 → 续用轮省略 owner_notes 段（笔记没变，会话里
    #: 已经有了）。空 = 没存过（老记录 / 没有笔记文件）→ 按「必发」处理。
    notes_hash: str = ""


def encode_record(record: SessionRecord) -> str:
    """紧凑 JSON：约 140 字符，稳在服务端 200 字符上限内。"""
    return json.dumps(
        {
            "s": record.session_id,
            "d": record.workdir,
            "t": round(record.ended_at, 3),
            "r": record.stop_reason,
            "n": record.turns,
            "u": record.context_tokens,
            "c": record.total_tokens,
            "ra": round(record.rotate_requested_at, 3),
            "rr": record.rotate_reason[:ROTATE_REASON_MAX],
            "rk": record.rebuild_key,
            "nh": record.notes_hash,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def decode_record(raw: object) -> SessionRecord | None:
    """解析失败/字段不全/类型不对一律返回 None（调用方按「没有记录」新开）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    session_id = data.get("s")
    workdir = data.get("d")
    ended_at = data.get("t")
    stop_reason = data.get("r")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    if not isinstance(workdir, str) or not workdir:
        return None
    # bool 是 int 的子类：`True` 当时间戳是脏数据，不能放行
    if isinstance(ended_at, bool) or not isinstance(ended_at, (int, float)):
        return None
    if not isinstance(stop_reason, str):
        return None
    turns = data.get("n", 0)
    context_tokens = data.get("u", 0)
    total_tokens = data.get("c", 0)
    rotate_requested_at = data.get("ra", 0)
    rotate_reason = data.get("rr", "")
    # 兼容 item 273 之前的记录：那时存的是 static 文本哈希（键 `"sh"`）。算法不同，
    # 读出来必然与当前 rebuild_key 不一致 → 首次唤醒重建一次会话（有意的行为）。
    rebuild_key = data.get("rk", data.get("sh", ""))
    # owner 笔记哈希（item 273-S3）：老记录没有这个键 → 空 → 续用轮按「必发」处理。
    notes_hash = data.get("nh", "")
    # 老记录（没有这些键）按 0/空读；写了但类型不对就是脏数据
    if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
        return None
    if (
        isinstance(context_tokens, bool)
        or not isinstance(context_tokens, int)
        or context_tokens < 0
    ):
        return None
    if (
        isinstance(total_tokens, bool)
        or not isinstance(total_tokens, int)
        or total_tokens < 0
    ):
        return None
    if (
        isinstance(rotate_requested_at, bool)
        or not isinstance(rotate_requested_at, (int, float))
        or rotate_requested_at < 0
    ):
        return None
    if not isinstance(rotate_reason, str):
        return None
    if not isinstance(rebuild_key, str):
        return None
    if not isinstance(notes_hash, str):
        return None
    return SessionRecord(
        session_id=session_id.strip(),
        workdir=workdir,
        ended_at=float(ended_at),
        stop_reason=stop_reason,
        turns=turns,
        context_tokens=context_tokens,
        total_tokens=total_tokens,
        rotate_requested_at=float(rotate_requested_at),
        rotate_reason=rotate_reason,
        rebuild_key=rebuild_key,
        notes_hash=notes_hash,
    )


def reuse_enabled(env: Mapping[str, str] | None = None) -> bool:
    """复用总开关；只有显式写 `0/false/off/no` 才关（默认开）。"""
    source = os.environ if env is None else env
    raw = str(source.get(REUSE_ENABLED_ENV, "") or "").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def reuse_minutes(env: Mapping[str, str] | None = None) -> int:
    """读可选空闲窗口；没配/配错按 0（不设窗口，长期复用），负数同样按 0。"""
    source = os.environ if env is None else env
    raw = str(source.get(REUSE_MINUTES_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_REUSE_MINUTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_REUSE_MINUTES
    return max(0, value)


def _beijing_date(epoch: float) -> date:
    """epoch 秒 → 北京时区下的自然日（跨天判据用）。"""
    return datetime.fromtimestamp(epoch, tz=CN_TZ).date()


def reuse_verdict(
    record: SessionRecord | None,
    *,
    workdir: str,
    now: float,
    minutes: int,
    enabled: bool = True,
    rebuild_key: str | None = None,
) -> str:
    """返回空串 = 可以复用；否则是**给人看的不复用原因**（进日志/进度）。

    判断顺序按「先排除不可能复用的」排，原因要具体到能排查（开关关了 vs 工作目录变了
    vs system 段换了 vs 上轮没正常结束 vs 跨自然日 vs 显式窗口过期）。`minutes<=0` =
    不设窗口。

    `rebuild_key` 传了才校验重建指纹：system 段只在 `session/new` 注入一次，指纹变了
    必须换新会话才能生效（`docs/agent-listener.md` §18.1、item 273）。老记录没有指纹，
    按不一致处理——宁可换一次会话，也不要让旧会话带着过期契约继续跑。

    跨自然日判断用北京时区（`CN_TZ`）比较 `ended_at` 与 `now` 的日期。时间不可信
    （nan/inf）时跳过这条，保持「脏记录宁可继续用」的原有语义。
    """
    if not enabled:
        return f"{REUSE_ENABLED_ENV}=0（会话复用已关闭）"
    if record is None:
        return "没有上一轮会话记录"
    if record.workdir != workdir:
        return "工作目录已变"
    if rebuild_key is not None and record.rebuild_key != rebuild_key:
        old = record.rebuild_key or "无"
        return f"配置需要重建会话（{old}→{rebuild_key}）"
    if record.stop_reason not in REUSABLE_STOP_REASONS:
        return f"上轮结束状态为 {record.stop_reason or '未知'}"
    age = now - record.ended_at
    if age < -60:
        # 时钟回拨/记录被人改过：时间不可信，宁可不复用
        return "会话记录时间异常"
    if (
        math.isfinite(now)
        and math.isfinite(record.ended_at)
        and _beijing_date(record.ended_at) != _beijing_date(now)
    ):
        return "距上轮已跨自然日"
    if minutes > 0 and age > minutes * 60:
        return f"距上轮结束已 {age / 60:.0f} 分钟（上限 {minutes}）"
    return ""


def rotate_tokens(env: Mapping[str, str] | None = None) -> int:
    """读自动轮换阈值；没配/配错按默认 2e8，负数按 0（关闭自动轮换）。"""
    source = os.environ if env is None else env
    raw = str(source.get(ROTATE_TOKENS_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_ROTATE_TOKENS
    try:
        # 允许写 `2e8` / `200000000.0`，最终按整数 tokens 比
        value = int(float(raw))
    except (TypeError, ValueError):
        return DEFAULT_ROTATE_TOKENS
    return max(0, value)


def handoff_turns(env: Mapping[str, str] | None = None) -> int:
    """读交接摘要带几条对话；没配/配错按 8，超过服务端上限按 50 截断。"""
    source = os.environ if env is None else env
    raw = str(source.get(HANDOFF_TURNS_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_HANDOFF_TURNS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_HANDOFF_TURNS
    return max(0, min(MAX_HANDOFF_TURNS, value))


def format_tokens(value: int) -> str:
    """给人看的 token 数：`2.1e8` / `35.0万` / `1234`（日志与 progress 用）。"""
    if value >= 100_000_000:
        return f"{value / 1e8:.1f}e8"
    if value >= 10_000:
        return f"{value / 10_000:.1f}万"
    return str(value)


def _dirty(record: SessionRecord, *, now: float) -> str:
    """脏记录返回原因（进日志），干净返回空串。脏记录**不轮换**：宁可继续用旧会话。"""
    if not math.isfinite(now) or now <= 0:
        return f"当前时间异常（now={now!r}）"
    if not math.isfinite(record.ended_at):
        return f"结束时间异常（t={record.ended_at!r}）"
    if not math.isfinite(record.rotate_requested_at):
        return f"轮换标记时间异常（ra={record.rotate_requested_at!r}）"
    if record.rotate_requested_at < 0:
        return f"轮换标记为负数（ra={record.rotate_requested_at}）"
    if record.rotate_requested_at > now + 60:
        return f"轮换标记在未来（ra={record.rotate_requested_at:.0f}, now={now:.0f}）"
    if record.turns < 0 or record.total_tokens < 0:
        return f"计数为负（n={record.turns}, c={record.total_tokens}）"
    return ""


def rotate_verdict(
    record: SessionRecord | None,
    *,
    threshold: int,
    now: float,
) -> str:
    """返回空串 = 继续复用；否则是**给人看的轮换原因**（进 progress/日志）。

    顺序：先看 agent 主动请求（`ra`），再看累计吞吐是否到阈值。`threshold<=0` 只关闭
    自动轮换，不影响 agent 请求。脏记录（时间异常/字段非法）不轮换，只记 warning——
    轮换是为了省上下文，不能因为一条坏记录把会话切掉。
    """
    if record is None:
        return ""
    dirty = _dirty(record, now=now)
    if dirty:
        logger.warning("acp.session rotate_record_dirty reason=%s", dirty)
        return ""
    if record.rotate_requested_at > 0:
        reason = " ".join(str(record.rotate_reason or "").split())
        return f"agent 请求：{reason}" if reason else "agent 请求"
    if threshold > 0 and record.total_tokens >= threshold:
        return (
            f"累计 {format_tokens(record.total_tokens)} ≥ "
            f"阈值 {format_tokens(threshold)}"
        )
    return ""


def _handoff_line(message: Mapping[str, Any], char_limit: int) -> str:
    role = str(message.get("role") or "").strip().lower()
    if role not in {"user", "agent"}:
        return ""
    content = " ".join(str(message.get("content") or "").split())
    if not content:
        return ""
    if len(content) > char_limit:
        content = f"{content[:char_limit]}…"
    return f"[{role}] {content}"


def build_handoff_summary(
    record: SessionRecord | None,
    messages: Iterable[Mapping[str, Any]] | None,
    *,
    reason: str,
    limit: int = DEFAULT_HANDOFF_TURNS,
    char_limit: int = HANDOFF_MESSAGE_CHARS,
) -> str:
    """拼轮换轮次的「交接摘要」：为什么换 + 上一会话规模 + 最近几条对话。

    纯函数，数据由调用方从服务端取（`GET /chat/messages`），不读本地库/文件。只保留
    user/agent 两种角色（工具/系统消息对下一会话没价值，还占 token）；单条截到
    `char_limit`，只取最后 `limit` 条。没有记录/对话时也返回一段可读摘要，让新会话知道
    「这是接手，不是从零开始」。
    """
    turns = record.turns if record is not None else 0
    total = record.total_tokens if record is not None else 0
    stop_reason = (record.stop_reason if record is not None else "") or "未知"
    lines = [
        "## 交接摘要（上一会话已轮换，你是接手的新会话）",
        f"- 为什么换：{reason or '未说明'}",
        (
            f"- 上一会话：跑了 {turns} 轮，累计 {format_tokens(total)} tokens，"
            f"结束原因 {stop_reason}"
        ),
    ]
    kept = max(0, int(limit))
    tail = list(messages or [])
    if kept:
        tail = tail[-kept:]
    rendered = [line for line in (_handoff_line(m, char_limit) for m in tail) if line]
    if rendered:
        lines.append(f"- 最近 {len(rendered)} 条对话（只作背景，别逐条复述；要细节用工具去查）：")
        lines.extend(rendered)
    else:
        lines.append("- 没有可用的最近对话，需要背景就用工具重新查。")
    return "\n".join(lines)
