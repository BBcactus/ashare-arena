"""ACP 会话跨轮复用的记录编码与门槛判断（纯函数，不碰网络/进程）。

为什么要有这一层：ACP 每轮唤醒是一个独立进程，adapter 会话号只活在进程内；不复用
就等于每轮重新灌全量上下文。

**策略：一个 agent 一个 cli 续用，何时重建由 agent 的 `session_policy` 决定。** 真实使用里没人频繁换会话，
上下文压力由客户端压缩（owner 装了 billion-context），不靠「隔一会儿就新开」来控制；
而交易盘的语境每天都不一样，跨天还带着昨天的会话容易让 agent 拿旧判断当今天。所以复用闸是：

1. **复用默认开**（`ARENA_ACP_REUSE=0` 才关，留给排查/降级用）；
2. **同 agent、同 workdir**——adapter 的会话按 cwd 归档，换了目录 `session/load`
   也找不到（与 CLI `--resume` 同一个前提）；
3. **上轮正常说完**（`stop_reason=end_turn`）——error / cancel / 超时的会话不复用，
   并且要把记录清掉，否则下一轮会拿一个半截会话当上下文；
4. **默认不按自然日重建**（`session_policy.mode=continuous`）——跨日后照常复用，由
   本轮 prompt 的「跨日刷新」段交代新的时间和交易日，事实以工具 `as_of` 为准；
   agent 显式选 `daily` 才在北京自然日变化时重建，选 `idle` 才按空闲窗口重建。
   旧行为「跨自然日无条件重建」是默认值，不是安全保证——真正的隔离靠权限与房间线。
5. **空闲窗口是策略的一部分**（`session_policy.idle_minutes`）；本机
   `ARENA_ACP_REUSE_MINUTES` 仍可覆盖，仅供排障。

不复用的场景：用户 `/new`、agent unbind/删除、上轮异常收尾、`daily`/`idle` 策略命中、
load 失败降级、配置硬变化（身份/权限/适配器不兼容）。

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
from pathlib import Path
from typing import Any

from app.agent.listener.handoff import (
    HANDOFF_MESSAGE_CHARS,
)
from app.agent.listener.handoff import (
    build_handoff_summary as _build_handoff_card,
)
from app.agent.listener.session_policy import SessionPolicy, policy_verdict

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
#: 轮换请求幂等键在记录里的最大长度（MCP 工具生成 16 位 hex；服务端同口径截断）
ROTATE_REQUEST_ID_MAX = 16
#: 服务端 `cli_sessions` 值字段上限（`docs/agent-listener.md` §13.8.1）
RECORD_MAX_CHARS = 200
#: 自动轮换阈值：累计吞吐（含缓存输入）达到它就换新会话；`0` 关闭自动轮换
ROTATE_TOKENS_ENV = "ARENA_ACP_ROTATE_TOKENS"
#: 默认 2e8：保险丝，不是日常策略（30~100M 都还算小对话）
DEFAULT_ROTATE_TOKENS = 200_000_000
#: 交接摘要带多少条最近对话；服务端 `/chat/messages` 的 limit 上限是 50（item 223）
HANDOFF_TURNS_ENV = "ARENA_ACP_HANDOFF_TURNS"
DEFAULT_HANDOFF_TURNS = 8
MAX_HANDOFF_TURNS = 50
#: 单条对话在交接卡里的最大字数（与 `handoff.HANDOFF_MESSAGE_CHARS` 同一个常量）
#: 群聊线路前缀：一条会话线 = 一个房间（`room:{room_id}`）
ROOM_LINE_PREFIX = "room:"
#: CLI 会话的元数据键前缀：`rm:<cli>`，存最近一轮结束时间/轮数（裸键仍只放会话号）。
#: 没有它，CLI 会话无法判断 `daily` / `idle` 策略，只能一直复用。
CLI_META_KEY_PREFIX = "rm:"
#: 线路分隔符：`acp:claude:room:12` / `claude:room:12` / `rk:claude:room:12`
LINE_SEPARATOR = ":"
#: ACP 模型配置旁路状态键：`am:<cli>[:room:id]`，存该线当前会话是否被 Arena 写过
#: 模型覆盖、以及 session/new 时观测到的本地默认（ACP 协议没有 unset config）。
#: 与 `acp:`/`rk:`/`rm:`/`rt:` 并列；值同样受服务端 200 字符上限约束。
MODEL_STATE_KEY_PREFIX = "am:"
#: 模型状态里会话号摘要长度（sha1 前 8 位；不落明文 session_id）
MODEL_STATE_DIGEST_CHARS = 8
#: 模型状态记录的最大字符数（与 SessionRecord 同一个服务端上限）
MODEL_STATE_MAX_CHARS = RECORD_MAX_CHARS
#: 换新会话的可见原因（进交接卡 / progress / report_session_switch）
MODEL_STATE_REASON_UNKNOWN = "模型覆盖状态未知，换新会话以恢复本地默认"
MODEL_STATE_REASON_NO_DEFAULT = "模型覆盖已应用但无可信本地默认，换新会话以恢复本地默认"
MODEL_STATE_REASON_NO_RESET = "本地默认模型无法在线重置，换新会话以恢复本地默认"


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


def cli_meta_key(cli: str, line: str = "") -> str:
    """CLI 会话元数据键：`rm:<cli>[:room:id]`，存 `{"t": 结束时间, "n": 轮数}`。

    与裸会话号、重建指纹分开三个键：裸键的格式被服务端接口和前端当字符串展示，
    塞 JSON 会破坏展示；指纹只回答「system 段变没变」；结束时间回答「策略要不要换」。
    """
    return (
        f"{CLI_META_KEY_PREFIX}{cli}{LINE_SEPARATOR}{line}"
        if line
        else f"{CLI_META_KEY_PREFIX}{cli}"
    )


def owner_scope_key(owner_user_id: object, line: str = "") -> str:
    """会话归属作用域摘要：owner + 会话线的短哈希（8 位）。

    交接卡用它判断「上一会话的消息能不能给当前 owner 看」：owner 换绑或跨房间/私聊
    都不匹配。只存哈希，不存 user_id/房间成员明文；老记录没有这个字段时按未知处理，
    宁可不附旧对话，也不把上一位 owner 的私聊交接给新 owner。
    """
    raw = f"{owner_user_id if owner_user_id is not None else 'platform'}|{line}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]


def encode_cli_meta(
    *, ended_at: float, turns: int, owner_scope: str = ""
) -> str:
    data: dict[str, object] = {
        "t": round(float(ended_at), 3),
        "n": max(0, int(turns)),
    }
    if owner_scope:
        data["o"] = owner_scope[:8]
    return json.dumps(data, separators=(",", ":"))


def decode_cli_meta(raw: object) -> tuple[float, int, str] | None:
    """返回 `(ended_at, turns, owner_scope)`；脏数据返回 None（按没有记录处理）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    ended_at = data.get("t")
    turns = data.get("n", 0)
    owner_scope = data.get("o", "")
    if isinstance(ended_at, bool) or not isinstance(ended_at, (int, float)):
        return None
    if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
        return None
    if owner_scope is not None and not isinstance(owner_scope, str):
        return None
    if not math.isfinite(float(ended_at)) or float(ended_at) <= 0:
        return None
    return float(ended_at), turns, str(owner_scope or "")[:8]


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
    #: 轮换请求的幂等键（服务端 `session_rotate` 下发）。同一个 `request_id` 重复请求
    #: 不会重复消费；listener 在轮次边界成功换会话后把它清掉。
    rotate_request_id: str = ""
    #: 写入记录时**实际生效**的 system 通道（`inline` / `cli_flag` / `acp_session_new` /
    #: `reused`）。Admin 用它区分「provider session 真复用了」还是「只跑了个新会话」。
    system_channel: str = ""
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
    #: 归属作用域（`owner_scope_key(owner_user_id, line)`，8 位）：交接卡按它判断能不能
    #: 复制上一会话的消息。空 = 老记录/未知 → 不复制旧对话（宁缺不泄漏）。
    owner_scope: str = ""


#: `system_channel` 在记录里的 1 字符编码（省空间；decode 还原成完整词）
_CHANNEL_CODES: dict[str, str] = {
    "inline": "i",
    "cli_flag": "f",
    "acp_session_new": "n",
    "reused": "r",
}
_CHANNEL_NAMES: dict[str, str] = {code: name for name, code in _CHANNEL_CODES.items()}


def encode_record(record: SessionRecord) -> str:
    """紧凑 JSON；必要时丢可选字段，保证不超过服务端 200 字符上限。

    续用必需字段（`s/d/t/r/rk`）永不丢；轮换标记与备注等按优先级收缩：先丢轮换原因，
    再丢 owner 作用域/笔记哈希/用量显示/轮数，最后才缩短幂等键。正常记录约 160~190 字符。
    """
    data: dict[str, Any] = {
        "s": record.session_id,
        "d": record.workdir,
        "t": round(record.ended_at, 3),
        "r": record.stop_reason,
    }
    if record.turns:
        data["n"] = record.turns
    if record.context_tokens:
        data["u"] = record.context_tokens
    if record.total_tokens:
        data["c"] = record.total_tokens
    if record.rotate_requested_at > 0:
        data["ra"] = round(record.rotate_requested_at, 3)
    if record.rotate_reason:
        data["rr"] = record.rotate_reason[:ROTATE_REASON_MAX]
    if record.rotate_request_id:
        data["rq"] = record.rotate_request_id[:ROTATE_REQUEST_ID_MAX]
    if record.system_channel:
        data["sc"] = _CHANNEL_CODES.get(record.system_channel, record.system_channel[:1])
    if record.rebuild_key:
        data["rk"] = record.rebuild_key
    if record.notes_hash:
        data["nh"] = record.notes_hash
    if record.owner_scope:
        data["oh"] = record.owner_scope[:8]

    def _encode() -> str:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    encoded = _encode()
    # 超 200 时的收缩顺序：先丢纯展示字段（上下文占用/轮数），再丢「省 token」的
    # 可选优化（笔记哈希），然后缩短轮换原因。`oh` 是隔离摘要，丢了只会让下一轮
    # 不复制旧对话（宁缺不泄漏），所以排在原因之后。幂等键 `rq` 留到最后。
    for key in ("u", "n", "nh"):
        if len(encoded) <= RECORD_MAX_CHARS:
            break
        data.pop(key, None)
        encoded = _encode()
    if len(encoded) > RECORD_MAX_CHARS and isinstance(data.get("rr"), str):
        if len(data["rr"]) > 8:
            data["rr"] = data["rr"][:8]
            encoded = _encode()
        if len(encoded) > RECORD_MAX_CHARS:
            data.pop("rr", None)
            encoded = _encode()
    if len(encoded) > RECORD_MAX_CHARS:
        data.pop("oh", None)
        encoded = _encode()
    if len(encoded) > RECORD_MAX_CHARS and isinstance(data.get("rq"), str):
        # 极端长会话号：幂等键缩到 8 位（仍能识别同一请求的重复投递）
        data["rq"] = data["rq"][:8]
        encoded = _encode()
    if len(encoded) > RECORD_MAX_CHARS:
        # 会话号本身过长时保留它并放弃其余可选字段；服务端若仍拒收，调用方只记 warning。
        data.pop("rq", None)
        data.pop("c", None)
        encoded = _encode()
    return encoded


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
    rotate_request_id = data.get("rq", "")
    raw_channel = data.get("sc", "")
    system_channel = (
        _CHANNEL_NAMES.get(raw_channel, raw_channel)
        if isinstance(raw_channel, str)
        else ""
    )
    # 兼容 item 273 之前的记录：那时存的是 static 文本哈希（键 `"sh"`）。算法不同，
    # 读出来必然与当前 rebuild_key 不一致 → 首次唤醒重建一次会话（有意的行为）。
    rebuild_key = data.get("rk", data.get("sh", ""))
    # owner 笔记哈希（item 273-S3）：老记录没有这个键 → 空 → 续用轮按「必发」处理。
    notes_hash = data.get("nh", "")
    owner_scope = data.get("oh", "")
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
    if not isinstance(rotate_request_id, str):
        return None
    if not isinstance(system_channel, str):
        return None
    if not isinstance(rebuild_key, str):
        return None
    if not isinstance(notes_hash, str):
        return None
    if not isinstance(owner_scope, str):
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
        rotate_request_id=rotate_request_id[:ROTATE_REQUEST_ID_MAX],
        system_channel=system_channel,
        rebuild_key=rebuild_key,
        notes_hash=notes_hash,
        owner_scope=owner_scope[:8],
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


def reuse_verdict(
    record: SessionRecord | None,
    *,
    workdir: str,
    now: float,
    minutes: int = DEFAULT_REUSE_MINUTES,
    enabled: bool = True,
    rebuild_key: str | None = None,
    policy: SessionPolicy | None = None,
) -> str:
    """返回空串 = 可以复用；否则是**给人看的不复用原因**（进日志/进度）。

    判断顺序按「先排除不可能复用的」排，原因要具体到能排查（开关关了 vs 工作目录变了
    vs system 段换了 vs 上轮没正常结束 vs 策略要求重建）。`policy` 给了就以它为准
    （`reuse_enabled` + `mode`）；没给时保留旧的 `enabled/minutes` 参数，供测试与
    尚未接策略的调用方使用——但**不再默认跨自然日重建**。

    `rebuild_key` 传了才校验重建指纹：system 段只在 `session/new` 注入一次，指纹变了
    必须换新会话才能生效（`docs/agent-listener.md` §18.1、item 273）。老记录没有指纹，
    按不一致处理——宁可换一次会话，也不要让旧会话带着过期契约继续跑。

    时间不可信（nan/inf）时跳过策略判断，保持「脏记录宁可继续用」的原有语义。
    """
    effective_enabled = policy.reuse_enabled if policy is not None else enabled
    effective_minutes = policy.idle_minutes if policy is not None else minutes
    if not effective_enabled:
        return f"会话复用已关闭（agent 设置或 {REUSE_ENABLED_ENV}=0）"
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
    if policy is not None:
        reason = policy_verdict(ended_at=record.ended_at, now=now, policy=policy)
        if reason:
            return reason
        # 策略模式下不再叠加本机空闲窗口（窗口已由 policy.idle_minutes 表达）
        return ""
    if effective_minutes > 0 and age > effective_minutes * 60:
        return f"距上轮结束已 {age / 60:.0f} 分钟（上限 {effective_minutes}）"
    return ""


def session_reuse_decision(
    record: SessionRecord | None,
    *,
    rebuild_key: str,
    workdir: str,
    now: float,
    policy: SessionPolicy,
    allow_rotate: bool = True,
) -> tuple[str, str]:
    """统一判定：返回 `(是否换会话的原因, 轮换原因)`；都为空 = 复用。

    `reuse_verdict` 先判硬条件（开关/workdir/重建指纹/上轮状态/策略），通过后再看
    `rotate_verdict`（agent 请求 / 累计吞吐阈值）。服务端签发 prompt 与 listener 本地
    路径都调用这一个函数，保证「交接原因」与「实际重建判断」一致。
    """
    verdict = reuse_verdict(
        record,
        workdir=workdir,
        now=now,
        policy=policy,
        rebuild_key=rebuild_key,
    )
    if verdict:
        return verdict, ""
    if not allow_rotate:
        return "", ""
    rotate_reason = rotate_verdict(record, threshold=policy.rotate_tokens, now=now)
    if rotate_reason:
        return f"会话轮换：{rotate_reason}", rotate_reason
    return "", ""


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


def build_handoff_summary(
    record: SessionRecord | Mapping[str, Any] | None,
    messages: Iterable[Mapping[str, Any]] | None,
    *,
    reason: str = "",
    limit: int = DEFAULT_HANDOFF_TURNS,
    char_limit: int = HANDOFF_MESSAGE_CHARS,
    **kwargs: Any,
) -> str:
    """旧入口薄壳：转交 `handoff.build_handoff_summary`（所有换会话路径共用一张卡）。"""
    return _build_handoff_card(
        record,
        messages,
        reason=reason,
        limit=limit,
        char_limit=char_limit,
        **kwargs,
    )


def model_state_key(cli: str, line: str = "") -> str:
    """模型配置旁路状态的键：`am:<cli>[:room:id]`，与 `acp:`/`rk:`/`rm:` 同线分键。"""
    return (
        f"{MODEL_STATE_KEY_PREFIX}{cli}{LINE_SEPARATOR}{line}"
        if line
        else f"{MODEL_STATE_KEY_PREFIX}{cli}"
    )


def session_digest(session_id: str) -> str:
    """会话号摘要（8 位 sha1）：旁路状态绑定到具体会话，不存明文会话号。"""
    return hashlib.sha1(str(session_id).encode("utf-8")).hexdigest()[
        :MODEL_STATE_DIGEST_CHARS
    ]


@dataclass(frozen=True, slots=True)
class ModelState:
    """某条 ACP 会话的模型配置旁路状态。

    `defaults` 是新建会话时（应用任何覆盖之前）adapter 返回的本地默认配置；
    `override_applied=True` 表示 Arena 已在这个会话上发过 `session/set_config_option`
    覆盖。ACP 没有 unset，所以清除覆盖回到 `follow_local` 时必须靠这份记忆重置，
    或者在没有可信默认时换新会话——绝不能静默沿用旧覆盖。
    """

    session_digest: str
    defaults: tuple[tuple[str, str | bool], ...] = ()
    override_applied: bool = False

    def default_value(self, config_id: str) -> str | bool | None:
        for key, value in self.defaults:
            if key == config_id:
                return value
        return None


def encode_model_state(
    session_id: str,
    *,
    defaults: Mapping[str, str | bool] | None = None,
    override_applied: bool = False,
) -> str:
    """把模型旁路状态编码成紧凑 JSON；超 200 字符先丢默认值，仍超则返回空串。"""
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    clean_defaults: dict[str, str | bool] = {}
    for key, value in (defaults or {}).items():
        if not isinstance(key, str) or not key or len(key) > 32:
            continue
        if isinstance(value, bool):
            clean_defaults[key] = value
        elif isinstance(value, str):
            clean_defaults[key] = value[:120]
    payload: dict[str, Any] = {"s": session_digest(sid)}
    if override_applied:
        payload["o"] = 1
    if clean_defaults:
        payload["d"] = clean_defaults
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(raw) <= MODEL_STATE_MAX_CHARS:
        return raw
    payload.pop("d", None)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return raw if len(raw) <= MODEL_STATE_MAX_CHARS else ""


def decode_model_state(raw: object) -> ModelState | None:
    """解模型旁路状态；脏数据/超长/格式不对一律返回 None（按未知处理）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    if len(raw) > MODEL_STATE_MAX_CHARS:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    digest = data.get("s")
    if (
        not isinstance(digest, str)
        or len(digest) != MODEL_STATE_DIGEST_CHARS
        or any(ch not in "0123456789abcdef" for ch in digest)
    ):
        return None
    flag = data.get("o", 0)
    if isinstance(flag, bool) or not isinstance(flag, int) or flag not in (0, 1):
        return None
    defaults: list[tuple[str, str | bool]] = []
    raw_defaults = data.get("d", {})
    if raw_defaults is not None:
        if not isinstance(raw_defaults, Mapping):
            return None
        for key, value in raw_defaults.items():
            if not isinstance(key, str) or not key or len(key) > 32:
                return None
            if isinstance(value, bool):
                pass
            elif isinstance(value, str):
                if len(value) > 120:
                    return None
            else:
                return None
            defaults.append((key, value))
    defaults.sort(key=lambda pair: pair[0])
    return ModelState(
        session_digest=digest,
        defaults=tuple(defaults),
        override_applied=flag == 1,
    )


def evaluate_model_state(
    record_session_id: str,
    state_raw: object,
    *,
    follow_local: bool,
    model_supported: bool,
    can_reset: bool,
) -> tuple[str, dict[str, str | bool] | None]:
    """决定复用会话前如何处理模型覆盖残留。

    返回 `(重建原因, 重置配置)`：重建原因非空 → 本轮必须新开 `session/new`，绝不复用
    旧会话；重置配置非空 → 复用同一会话并显式 `session/set_config_option` 把这些
    配置写回本地默认；都为空 → 按原样复用（干净会话，不发无意义 RPC）。

    `state_raw` 是 `am:<cli>[:line]` 的值：
    - 缺失/脏/摘要不匹配（含旧缺陷留下的受污染会话）：`model_supported` 为真时无法
      证明会话没被覆盖过，安全换新会话；adapter 根本不广告 model 时无覆盖可沿用。
    - 状态干净（`o=0`）：直接复用。
    - 状态标记已应用覆盖（`o=1`）：有可信本地默认且执行端支持重置 → 显式重置；
      无默认或执行端不支持重置 → 新会话让本地配置生效。
    """
    if not follow_local:
        return "", None
    if not str(record_session_id or "").strip():
        return "", None
    state = decode_model_state(state_raw)
    if state is None or state.session_digest != session_digest(record_session_id):
        if model_supported:
            return MODEL_STATE_REASON_UNKNOWN, None
        return "", None
    if not state.override_applied:
        return "", None
    default_model = state.default_value("model")
    if isinstance(default_model, str) and default_model:
        if can_reset:
            return "", {"model": default_model}
        return MODEL_STATE_REASON_NO_RESET, None
    return MODEL_STATE_REASON_NO_DEFAULT, None
