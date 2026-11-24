"""ACP 会话跨轮复用的记录编码与门槛判断（纯函数，不碰网络/进程）。

为什么要有这一层：ACP 每轮唤醒是一个独立进程，adapter 会话号只活在进程内；不复用
就等于每轮重新灌四段上下文。

**策略对齐 CLI 模式：一个 agent 一个 cli 长期续用，默认不过期。** 真实使用里没人
频繁换会话，上下文压力由客户端压缩（owner 装了 billion-context），不靠「隔一会儿
就新开」来控制。所以复用闸是：

1. **复用默认开**（`ARENA_ACP_REUSE=0` 才关，留给排查/降级用）；
2. **同 agent、同 workdir**——adapter 的会话按 cwd 归档，换了目录 `session/load`
   也找不到（与 CLI `--resume` 同一个前提）；
3. **上轮正常说完**（`stop_reason=end_turn`）——error / cancel / 超时的会话不复用，
   并且要把记录清掉，否则下一轮会拿一个半截会话当上下文；
4. **空闲窗口是可选项**（`ARENA_ACP_REUSE_MINUTES`，默认 0 = 不设窗口 = 一直复用；
   显式配 >0 才在空闲超时后重开）。

不复用的场景只剩：用户 `/new`、agent unbind/删除、上轮异常收尾、load 失败降级、
（若显式配了窗口）空闲超时。

记录里除了会话号与复用闸要用的元数据，还带三样**为将来动态轮换预留**的字段：
`turns`（已跑轮数）、`total_tokens`（累计吞吐，含缓存输入）、`rotate_requested_at` /
`rotate_reason`（agent 请求在下一个轮次边界换新会话的标记）。本模块只负责编码与读取，
不决定何时轮换——轮换策略（阈值/触发/交接摘要）另开一片实现。

记录落在 `agent_conversation.cli_sessions`（JSONB `{key: value}`），键用
`acp:<cli>` **与 CLI 的 `<cli>` 分开**：CLI 的 `--resume` 读的是裸会话号，ACP 存的是
带元数据的 JSON 串，混用会互相覆盖。值编码成紧凑 JSON（服务端字段上限 200 字符，
所以 workdir 只存摘要），脏数据一律当「没有记录」降级新开，绝不让轮次失败。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

#: 落库键前缀：`acp:<cli>`，与 CLI 索引用同一个 JSONB 字段但互不覆盖
SESSION_KEY_PREFIX = "acp:"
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


def session_key(cli: str) -> str:
    """`agent_conversation.cli_sessions` 里 ACP 记录的键。"""
    return f"{SESSION_KEY_PREFIX}{cli}"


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
    #: 本片只留字段与读取，**不实现轮换**——生效逻辑（清会话号、progress、交接摘要）另开一片。
    rotate_requested_at: float = 0.0
    #: 轮换原因（agent 自己写的短句，最多保留 24 字符，避免撑爆 200 字符上限）
    rotate_reason: str = ""


def encode_record(record: SessionRecord) -> str:
    """紧凑 JSON：约 120 字符，稳在服务端 200 字符上限内。"""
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
    minutes: int,
    enabled: bool = True,
) -> str:
    """返回空串 = 可以复用；否则是**给人看的不复用原因**（进日志/进度）。

    判断顺序按「先排除不可能复用的」排，原因要具体到能排查（开关关了 vs 工作目录变了
    vs 上轮没正常结束 vs 显式窗口过期）。`minutes<=0` = 不设窗口：不做过期判断。
    """
    if not enabled:
        return f"{REUSE_ENABLED_ENV}=0（会话复用已关闭）"
    if record is None:
        return "没有上一轮会话记录"
    if record.workdir != workdir:
        return "工作目录已变"
    if record.stop_reason not in REUSABLE_STOP_REASONS:
        return f"上轮结束状态为 {record.stop_reason or '未知'}"
    age = now - record.ended_at
    if age < -60:
        # 时钟回拨/记录被人改过：时间不可信，宁可不复用
        return "会话记录时间异常"
    if minutes > 0 and age > minutes * 60:
        return f"距上轮结束已 {age / 60:.0f} 分钟（上限 {minutes}）"
    return ""
