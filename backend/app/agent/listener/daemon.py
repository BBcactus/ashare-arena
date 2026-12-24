"""Listener 主循环：长连接 + 轮询兜底 + 串行唤起（`docs/agent-listener.md` §3–§8）。

进程模型：
- **单实例**：锁文件独占（Windows `msvcrt.locking` / POSIX `fcntl.flock`），重复启动直接退出；
- **串行**：同一 agent 同一时刻只跑一次唤醒（新唤醒留在队列里，由后端限流）；
- **断线重连**：1s / 5s / 30s / 60s 指数退避，重连后靠轮询把漏掉的唤醒补上；
- **收尾**：进程退出码 + 是否超时 → `wake.done(outcome)`；没回调时服务端按心跳活性
  收尸（90 秒无心跳，6 小时硬上限，见 `shared/events/application/wake.py` 的 `ReapTimeouts`）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from app.agent.domain.model_selection import (
    MODEL_OVERRIDE_INVALID_CODE,
    MODEL_RESET_FAILED_CODE,
    REFRESH_COOLDOWN_SECONDS,
    invalid_override_message,
)
from app.agent.domain.native_memory import unknown_native_memory
from app.agent.listener import __version__, updater
from app.agent.listener.acp import (
    arena_mcp_servers,
    detect_adapter,
    preflight_enabled,
    probe_session_options,
    redact_secrets,
    resolve_permission_request,
    resolve_preflight_command,
    run_acp_streaming,
    session_reuse,
)
from app.agent.listener.acp.session_protocol import (
    ACP_RESUME_FAILURE_CODES,
    ACP_SESSION_UNRECOVERABLE_CODES,
)
from app.agent.listener.acp.session_reuse import (
    MODEL_STATE_REASON_NO_DEFAULT,
    MODEL_STATE_REASON_NO_RESET,
    MODEL_STATE_REASON_UNKNOWN,
    REUSABLE_STOP_REASONS,
    SessionRecord,
    build_handoff_summary,
    cli_meta_key,
    cli_rebuild_key,
    decode_cli_meta,
    decode_model_state,
    decode_record,
    encode_cli_meta,
    encode_model_state,
    encode_record,
    evaluate_model_state,
    handoff_turns,
    model_state_key,
    owner_scope_key,
    rotate_tokens,
    session_digest,
    session_reuse_decision,
    workdir_key,
)
from app.agent.listener.banner import strip_cli_banners
from app.agent.listener.client import ArenaClient, ArenaError
from app.agent.listener.local_state import collect_local_state
from app.agent.listener.loop_watchdog import PROBE_INTERVAL_SECONDS, LoopStallWatchdog
from app.agent.listener.memory_files import (
    build_memory_index,
    memory_sync_enabled,
    pending_conflicts,
    sync_from_server,
    upload_to_server,
)
from app.agent.listener.native_memory_probe import probe_native_memory
from app.agent.listener.outbox import Outbox, OutboxFlusher
from app.agent.listener.prompt import (
    SYSTEM_CHANNEL_ACP_NEW,
    SYSTEM_CHANNEL_CLI_FLAG,
    SYSTEM_CHANNEL_INLINE,
    SYSTEM_CHANNEL_REUSED,
    EventDelta,
    PromptSection,
    SystemPromptState,
    WakeContext,
    build_resume_sections,
    prompt_system_mode,
    rebuild_fingerprint,
    render,
    room_context_from_payload,
    room_prompt_signature,
    section_spans,
    split_prompt,
    split_sections,
    wake_context,
)
from app.agent.listener.runner import (
    DEFAULT_SOFT_TIMEOUT_SECONDS,
    PRESETS,
    CliPreset,
    RunResult,
    claude_session_args,
    codex_command,
    resume_command,
    run_cli_streaming,
)
from app.agent.listener.session_policy import (
    context_refresh_text,
    parse_policy,
    policy_summary,
)
from app.agent.listener.skill_sync import SkillSyncer
from app.agent.listener.transport import (
    ACP_FAILURE_HINTS,
    EVENT_BLOCK,
    EVENT_PROGRESS,
    EVENT_TEXT,
    EVENT_THINKING,
    EVENT_THINKING_DELTA,
    EVENT_TOKEN_USAGE,
    EVENT_TOOL_CALL,
    EVENT_TOOL_RESULT,
    EVENT_USAGE,
    SystemPromptSink,
    TurnEvent,
    TurnRequest,
    select_transport,
)
from app.agent.listener.turn import TurnWriter
from app.agent.listener.usage import TokenUsage
from app.agent.listener.workspace_files import initialize_workspace_files
from app.marketdata.domain.trading_days import market_session
from app.shared.kernel.agent_naming import agent_slug, canonical_agent_id, mcp_server_name
from app.shared.kernel.time import now_cn, now_utc

logger = logging.getLogger(__name__)

#: 轮询兜底间隔（`agent-listener.md` §4：每 2 分钟 checkin）
POLL_INTERVAL_SECONDS = 120
HEARTBEAT_SECONDS = 30.0
#: 心跳连续失败时，除第 1 次外每这么多次再补一条 warning（30s × 10 = 5 分钟一条，不刷屏）。
HEARTBEAT_FAILURE_LOG_EVERY = 10
#: 超时续跑的平台封顶（item 111 / S3）：claim 回执的 `resume_limit` 只能更严。
#: 无限续跑 = 无限烧钱，而且跑不完的任务更该回头看 prompt 而不是一直重试。
MAX_TIMEOUT_RESUMES = 1
#: 断点文件名（落在 `runs/<session>/` 下）：续跑要「接着跑」而不是从头来
CHECKPOINT_NAME = "checkpoint.json"
#: SSE 断线重连退避（秒）
RECONNECT_BACKOFF = (1.0, 5.0, 30.0, 60.0)
#: 唤醒来源 → wake.done 的 outcome 归因（跑成功但没产出也算 acted，由 agent 自己报 noop）
DEFAULT_OUTCOME = "acted"
#: 自更新失败后的冷却（秒）：别让一次坏包把心跳变成下载风暴
UPDATE_RETRY_SECONDS = 600.0
#: 一轮 drain 最多认领几条唤醒（防服务端一直返回同一条时空转；正常一轮几条就空了）
MAX_DRAIN_CLAIMS = 20
#: 离线队列合并上限：一次最多把多少条未处理用户消息合成一轮 prompt
MERGE_MAX_DIRECTIVES = 50


def parseable_output(text: str) -> str:
    """CLI 原始输出里「人能读」的部分：丢掉整行是 JSON 对象的机器可读行。

    parser 一条 delta 都没产出时（典型：claude 只吐了
    `{"type":"system","subtype":"hook_started",…}` 就退出），旧实现把原始 stdout
    当正文落进气泡，用户看到的是一坨 JSON。这里滤掉 stream-json / JSONL 行；
    过滤后为空时由调用方落 error——**不要**再用原文兜底。
    """
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                continue
        kept.append(line)
    return "\n".join(kept).strip()


def turn_batch_of(item: Mapping[str, Any]) -> str:
    """认领回执里这一轮的 turn batch。

    载荷里的 `batch_id`（人工指令 `turn-{cmid}`）优先；平台规则唤醒没有用户消息，
    回执顶层带 `turn-run-{run_id}`（见 `shared/events/domain/turn_batch.py`）。
    老服务端没有顶层字段 → 空串，listener 照旧走「直接写 chat_message」的老路径。
    """
    return str((item.get("event_payload") or {}).get("batch_id") or item.get("batch_id") or "")


def wake_outcome_of_result(payload: Mapping[str, Any]) -> str:
    """wake_done 的返回体里读本轮结果（`{"fact": {"run_closed": true, "outcome": "noop"}}`）。

    拿不到就返回空串——不猜。`run_closed` 是 wake_done 独有的，别的工具不会带。
    """
    content = payload.get("content")
    if not isinstance(content, str) or not content.strip():
        return ""
    try:
        body = json.loads(content)
    except (TypeError, ValueError):
        return ""
    fact = body.get("fact") if isinstance(body, dict) else None
    if not isinstance(fact, Mapping) or fact.get("run_closed") is not True:
        return ""
    return str(fact.get("outcome") or "").strip()


def public_failure_text(raw: str, fallback: str, limit: int = 800) -> str:
    """失败文案对外口径：先脱敏再截尾，空文本给稳定兜底（不暴露密钥/凭据）。"""
    cleaned = redact_secrets(str(raw or "").strip())
    return cleaned[-limit:] if cleaned else fallback


def failure_meta(code: str, result: RunResult, *, retryable: bool = False) -> dict[str, Any]:
    """错误终态的结构化标记：随 error 事件落库，聊天气泡/Admin 用它区分
    「已交给 provider，结果不确定」与「提交前失败」；RunRecord 仍只用
    `failure_reason`（不新增列/不迁移）。"""
    submitted = bool(result.prompt_started)
    return {
        "code": code,
        "retryable": bool(retryable),
        "prompt_submitted": submitted,
        "uncertain": submitted,
    }


def result_failure_code(result: RunResult) -> str:
    """失败终态的分类码（与 ACP `classify_error`、writer 分支保持一致）。"""
    if result.error_code:
        return result.error_code
    if result.token_cutoff:
        return "token_cutoff"
    if result.cancelled:
        return "cancelled"
    if result.timed_out or result.soft_timed_out:
        return "timeout"
    return "no_output"


def unexecuted_upstream_reason(result: RunResult, streamed: list[str]) -> str:
    """本轮是否「根本没跑」：返回可读原因；跑过（哪怕失败）返回空串。

    两条判据（item 318）：
    - `exit_code == 127`：命令没找到 / 启动失败（`runner` 的 FileNotFoundError、WinError）；
    - `auth`/`crash` 且零输出、零 token：ACP 在拉起阶段就失败，模型一次都没调用。

    只认「零输出 + 零 token」的 auth/crash——真跑过再认证失败（比如跑到一半上游 401）
    是有产出的中途失败，仍按 agent 违约走正常重试。命中时本轮要按
    `attempt_executed=False` 收尾：关账记真实原因、wake 回队列、不消耗尝试额度。
    """
    if (
        not result.ok
        and result.error_code in ("auth", "crash")
        and not streamed
        and result.token_usage.total == 0
    ):
        hint = ACP_FAILURE_HINTS.get(result.error_code, result.error_code)
        detail = redact_secrets((result.stderr or result.stdout).strip()).splitlines()
        tail = detail[-1][:160] if detail else ""
        return f"{hint}：{tail}" if tail else hint
    if result.exit_code == 127:
        return redact_secrets(result.stderr.strip())[:200] or "命令不存在"
    return ""


def claim_timeout_of(item: Mapping[str, Any], fallback: float) -> tuple[float, str]:
    """本轮单 run 超时 → `(秒数, 来源)`。**对话轮与唤醒轮共用这一个口子。**

    来源只进日志：排障先看「本轮用的是哪个超时、谁给的」。`platform` = 认领回执
    按角色档下发（`role.run_profile`）；`config` = 回执没带或值不可用，回落本机
    `--run-timeout`（`ListenerConfig.run_timeout`，默认 900s）。
    """
    raw_timeout = item.get("run_timeout_seconds")
    if raw_timeout is None:
        return fallback, "config:--run-timeout"
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        return fallback, "config:--run-timeout（平台下发值不是数字）"
    if timeout <= 0:
        return fallback, "config:--run-timeout（平台下发值 <= 0）"
    return timeout, "platform:run_timeout_seconds"


def claim_tier(item: Mapping[str, Any], fallback: float) -> tuple[float, int, bool]:
    """认领回执的执行档位 → `(单 run 超时秒数, 续跑次数, 是否要求 checkpoint)`。

    档位由平台按 agent 角色下发（`role.run_profile`，见 `docs/role-kinds.md`）：
    研究档位 3600s / 可续 1 次，交易档位 900s / 不续——**执行端不自己拍**，
    改角色不用重装本机。

    老服务端不回这三个字段：回落 listener 自己的 `--run-timeout`（默认 900s）
    且不续跑，升级 listener 不改变它在旧平台上的行为。脏值同样回落而不是报错。
    """
    timeout, _source = claim_timeout_of(item, fallback)
    try:
        resumes = int(item.get("resume_limit") or 0)
    except (TypeError, ValueError):
        resumes = 0
    return (
        timeout,
        max(0, min(resumes, MAX_TIMEOUT_RESUMES)),
        bool(item.get("checkpoint_required")),
    )


def claude_trim_tools(ctx: WakeContext) -> bool:
    """CLI 路径要不要给 claude 拼 `--disallowedTools`。

    item 242（owner 2026-11-26）：默认全放行，所以**只有**「人类对话轮 + 服务端把
    本地工具总闸关掉」才裁；唤醒轮从来不裁（与旧行为一致）。裁工具不再是压 token 的
    手段——agent 要能读写文件、跑命令、联网。

    注意 `origin` 不是裸 `"human"`：服务端写的是 `human:{agent_id}` / `human:room`
    （见 `chat.py` / `rooms.py`），所以与同文件其它三处一样用 `startswith`。
    """
    return ctx.origin.startswith("human") and not ctx.local_tools_allowed


def read_checkpoint(run_dir: Path) -> dict[str, Any]:
    """读上一条断点（没有 / 坏了都当空的：断点丢了只是从头再来，不该让唤醒失败）。"""
    try:
        data = json.loads((run_dir / CHECKPOINT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_checkpoint(run_dir: Path, **fields: Any) -> None:
    """落断点（写失败只 warning：续跑是加分项，不能因为它把这一轮拖成失败）。"""
    try:
        (run_dir / CHECKPOINT_NAME).write_text(
            json.dumps(fields, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        logger.warning("写断点失败：%s", run_dir / CHECKPOINT_NAME)


def clear_checkpoint(run_dir: Path) -> None:
    """这一轮有了正常终态：断点作废（留着会让下一次唤醒以为已经续过）。"""
    with contextlib.suppress(OSError):
        (run_dir / CHECKPOINT_NAME).unlink()


class IdentityMismatchError(ValueError):
    """apikey 归属的 agent 与 `--agent-id` 不一致：两份配置对不上，重试无意义。

    映射为退出码 77（永久停，与 401/403 同口径）。不映射的话 supervisor 每 5 秒
    重拉一次、每次都抛同一异常，日志被 traceback 刷爆（审计复审 P3-6）。
    """


@dataclass(slots=True)
class ListenerConfig:
    base_url: str = "http://127.0.0.1:8700"
    api_key: str = ""
    agent_id: str | None = None
    agent_name: str = ""
    cli: str = "claude"
    workdir: Path = field(default_factory=lambda: Path.home() / ".arena-runs")
    notes_path: Path | None = None
    poll_interval: float = POLL_INTERVAL_SECONDS
    run_timeout: float = 900.0
    #: 非对话轮的软超时秒数（owner 2026-11-30）：到点不是硬杀，而是**请求本轮收尾
    #: 并产出报告**（"本轮超时，已完成 X，未完成 Y"），正常写 `wake_done`。对话轮
    #: （`origin=human`）不受影响。`0` = 关闭。软收尾失败（CLI 不响应）才回落
    #: `run_timeout` 的既有硬超时路径。环境变量 `ARENA_NON_CHAT_SOFT_TIMEOUT`。
    non_chat_soft_timeout: float = DEFAULT_SOFT_TIMEOUT_SECONDS
    use_sse: bool = True
    once: bool = False
    #: 自动更新开关：环境变量 `ARENA_NO_AUTO_UPDATE=1` 或 `--no-auto-update` 关掉。
    #: 关掉后只在 `/listener/status` 里提示"可更新"，由用户手动 `-Action update`。
    auto_update: bool = True
    #: 传输层：`auto`（默认：探测到 adapter 就走 ACP，探测不到/起不来降级 cli 并说明原因）/
    #: `cli`（强制现有行为）/ `acp`（强制 ACP，adapter 缺失算该轮错误）。见 listener/acp/detect.py。
    transport: str = "auto"
    #: ACP adapter 可执行文件（最高优先级）；留空则 ARENA_ACP_CLAUDE/ARENA_ACP_CODEX → PATH
    #: → `~/.arena-runs/acp/`。
    acp_command: str = ""
    #: 模型目录预检（item 551）：`auto`（默认：仅 codex，Claude 实测会跑 SessionStart
    #: hooks 所以默认不开）/ `on`（含 Claude）/ `off`。环境变量
    #: `ARENA_MODEL_CATALOG_PREFLIGHT`；DSH 永不预检。见 acp/preflight.py。
    model_catalog_preflight: str = "auto"
    #: 技能包自动同步（item 199）：启动时 + 每 `skill_sync_hours` 比对服务端版本，
    #: 不一致就下载并原子替换 `<skills_dir>/ashare-arena/`。`ARENA_SKILL_AUTOSYNC=0` 关闭。
    skill_sync: bool = True
    skill_sync_hours: float = 6.0
    #: 客户端技能目录根（Claude Code 是 `~/.claude/skills`；包解到其下的 ashare-arena/）。
    #: 用 `ARENA_SKILL_DIR` 可指向别的客户端目录；测试也用它隔离，绝不碰真机目录。
    skills_dir: Path = field(default_factory=lambda: Path.home() / ".claude" / "skills")
    #: 同时执行的唤醒轮上限（`docs/design/agent-concurrency.md` 阶段 1 的底座）。
    #: **默认 1 = 严格串行，与改造前完全等价**：`_drain` 仍逐条 claim、逐条 await，
    #: 这个值只在阶段 2 换成 TaskGroup 后才决定真正的并发度。环境变量
    #: `ARENA_MAX_CONCURRENT_RUNS`，下限由 `Listener` 收敛到 1。
    max_concurrent_runs: int = 1

    @property
    def preset(self) -> CliPreset:
        if self.cli not in PRESETS:
            raise ValueError(f"未知 CLI {self.cli!r}，可选：{', '.join(sorted(PRESETS))}")
        return PRESETS[self.cli]

    @property
    def agent_dir(self) -> Path:
        if not self.agent_id:
            raise ValueError("尚未解析 agent UUID")
        return self.workdir.expanduser().resolve() / agent_slug(self.agent_id)

    @property
    def lock_identifier(self) -> str:
        """单实例锁标识：**按 agent 身份**，不按 apikey 指纹。

        锁的语义是「一个 agent 只能有一个 listener 在跑」，那键就该是 agent 身份；两把
        踩过的坑都写在这儿，别再改回去：

        坑 1（item 135）：锁原来跟着 `workdir`（默认 `Path.cwd()/.arena-runs`）走，在两个
        不同目录启动的两个 listener 不互斥——同一个 agent 会被两个进程重复 claim、重复
        唤起 CLI。锁位置必须与启动目录无关。

        坑 2（item 183）：改成 `sha256(apikey)[:12]` 后又踩了一个——**重装会补发新 key**。
        旧进程握着旧指纹、新进程握着新指纹，两把锁互不相干，于是旧版 listener 和新版同时
        轮询同一个 agent；旧版抢到唤醒后按老代码收尾（压根没有 usage 字段），服务端只能记
        `token_measured=false` + 估算入账。查了一整轮才发现跑的是旧进程，原始日志还被覆盖。
        键换成 agent id，重装换 key 都撞同一把锁。

        agent id 在解析身份之前可能是 0，此时退回 apikey 指纹（`lock_paths` 会同时抢两把）。
        """
        if self.agent_id:
            return f"agent-{self.agent_id}"
        if self.api_key:
            return hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12]
        return "anonymous"

    @property
    def lock_path(self) -> Path:
        """单实例锁固定放在 `~/.arena-runs`，与启动目录无关。"""
        return Path.home() / ".arena-runs" / f"listener-{self.lock_identifier}.lock"

    @property
    def legacy_lock_path(self) -> Path | None:
        """旧算法（`sha256(apikey)[:12]`）那把锁——**升级过渡期也要抢**。

        0.5.0 及更早的 listener 只认这把锁（见 `installer.InstallSpec.lock_identifier`）。
        新版只抢 agent 身份锁的话，机器上残留的旧进程就彻底看不见了——那正是 item 183 的
        现场。抢不到说明确实有旧版在跑，退出并让用户先停掉；等旧进程清干净后，这个属性
        连同 `lock_paths` 里的过渡分支一起删。
        """
        if not self.api_key:
            return None
        digest = hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12]
        return Path.home() / ".arena-runs" / f"listener-{digest}.lock"

    @property
    def lock_paths(self) -> tuple[Path, ...]:
        """要抢的全部单实例锁：身份锁在前，旧指纹锁兜过渡期（去重）。"""
        paths = [self.lock_path]
        legacy = self.legacy_lock_path
        if legacy is not None and legacy not in paths:
            paths.append(legacy)
        return tuple(paths)


class FileLock:
    """单实例锁：拿不到就是「已经有一个 listener 在跑」。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 句柄要跨 acquire/release 持有（锁跟着 fd 走），所以这里不能用 with
        handle = open(self.path, "a+", encoding="utf-8")  # noqa: SIM115
        try:
            if os.name == "nt":  # Windows
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # POSIX
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        with contextlib.suppress(OSError, ValueError):
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            self._handle.close()
        self._handle = None


def _read_lock_holder(path: Path) -> str:
    """锁文件里写着持有者 pid（`FileLock.acquire` 写的）；抢不到时读出来给运维指路。"""
    try:
        return path.read_text(encoding="utf-8").strip() or "?"
    except OSError:
        return "?"


async def archive_rotated_session(
    client: ArenaClient,
    cli: str,
    record_raw: str,
    *,
    batch_id: str,
    line: str = "",
    clear: bool = True,
) -> None:
    """把要轮换掉的 ACP 会话归档进 `acp:<cli>:history`；`clear=True` 时再清记录键。

    归档复用 item 202 的 `upsert_history`（同一份去重/上限语义，不另写一套）。归档失败
    不拦轮换：失败只留日志。轮换轮由 daemon 传 `clear=False`：旧记录保留到本轮结束，
    新会话成功写回时自然覆盖；失败/不可复用才在收尾清掉，这样中途并发到达的新
    `session_rotate` 请求不会在轮换开始前被盲目清空（由收尾统一消费/合并）。

    `line` 非空时读写的是这条线自己的历史与记录键（`acp:<cli>:room:{id}` /
    `acp:<cli>:room:{id}:history`），DM 线的历史与记录都不动。
    """
    # 延迟 import：服务端应用层只在这一处复用；listener 平时不需要它
    from app.agent.application.acp_sessions import (
        HISTORY_LIMIT,
        history_key,
        upsert_history,
    )

    history_cli = session_reuse.cli_session_key(cli, line)
    try:
        history = await client.cli_session(history_key(history_cli))
        await client.set_cli_session(
            history_key(history_cli),
            upsert_history(history, record_raw, batch_id=batch_id, limit=HISTORY_LIMIT),
        )
    except Exception:
        logger.warning(
            "轮换归档失败（cli=%s line=%s），继续新开会话", cli, line or "默认", exc_info=True
        )
    if clear:
        await client.set_cli_session(session_reuse.session_key(cli, line), "")


async def rotation_handoff(
    client: ArenaClient,
    record: SessionRecord | Mapping[str, Any] | None,
    *,
    reason: str,
    before_id: int = 0,
    limit: int | None = None,
    line: str = "",
    room_id: int | None = None,
    current_owner_scope: str = "",
    previous_owner_scope: str | None = None,
) -> str:
    """取最近几条对话拼最小交接卡（服务端 REST，不读本地库；按会话线/归属隔离）。

    - 群聊线：只取该房间可见消息（`GET /agent/rooms/{id}/messages`），不读私聊；
    - 私聊线：只有上一会话归属摘要与当前一致时才取 `/chat/messages`；归属未知/已换人时
      不复制旧对话（只留元数据），避免把上一个 owner 的私聊交给新 owner；
    - `before_id` 是触发本轮的消息 id，过滤掉它，以免新会话把同一指令收两遍；
    - `limit` 由 agent 的会话策略给（0 = 不发交接卡）；`None` 保留旧的 env 默认。
    """
    if limit is None:
        limit = handoff_turns()
    previous_scope = (
        previous_owner_scope
        if previous_owner_scope is not None
        else str(getattr(record, "owner_scope", "") or "")
    )
    if room_id is not None:
        scope_text = f"本卡属于群聊房间 #{room_id} 的会话线；只含该房间可见消息，不复制私聊。"
        scope_note = ""
        if previous_scope and current_owner_scope and previous_scope != current_owner_scope:
            scope_note = "（上一会话归属已变化，旧消息未复制）"
        elif not current_owner_scope:
            scope_note = "（当前归属未知，旧消息未复制）"
        messages: list[Mapping[str, Any]] = []
        if limit > 0 and not scope_note:
            fetched = await client.room_messages(
                int(room_id), limit=min(limit + 1, 50), before_id=before_id or None
            )
            messages = [m for m in fetched if isinstance(m, Mapping)]
    else:
        scope_text = "本卡属于当前 agent 与 owner 的私聊会话线；不跨房间、不带走群聊内容。"
        scope_note = ""
        if not previous_scope or not current_owner_scope or previous_scope != current_owner_scope:
            scope_note = "（上一会话归属未知或已变化，旧私聊未复制）"
        messages = []
        if limit > 0 and not scope_note:
            fetched_dm = await client.chat_messages(limit=min(limit + 1, 200))
            messages = [m for m in fetched_dm if isinstance(m, Mapping)]
            if before_id:
                messages = [m for m in messages if int(m.get("id") or 0) < before_id]
            messages = messages[-limit:]
    boundary = (
        f"触发消息 id={before_id}；只处理它和之后的新消息，上一会话已回执的指令不重播。"
        if before_id
        else "只处理本轮唤醒事件；上一会话已回执的指令不重播。"
    )
    return build_handoff_summary(
        record,
        messages,
        reason=reason,
        limit=limit,
        boundary=boundary,
        scope=scope_text,
        line=line,
        scope_note=scope_note,
        now=time.time(),
    )


@dataclass(slots=True)
class SessionOutcome:
    session_id: str
    outcome: str
    summary: str
    duration_s: float


def build_prompt_report_base(
    *,
    run_id: int | None,
    session_id: str,
    batch_id: str,
    attempt: int,
    ctx: WakeContext,
    transport: str,
    cli: str,
    session_info: dict[str, Any],
) -> dict[str, Any]:
    """prompt 上报 body 的「与变体无关」半边（`docs/prompt-management.md` §6.2）。

    变体相关的 `variant` / `used` / `content` / `sections` 由 `_report_prompts` 逐条拼；
    这里只负责两边共用的字段。**提成模块级函数是为了契约测试直接复用真实构造**——
    测试里手抄一份 body 会漂移，2026-11 的 422（`PromptReportBody` 混进 `subject_id`）
    就是靠「测试没走真实 body」漏过去的。
    """
    trigger_event_id: int | None = None
    raw_event_id = (ctx.event_payload or {}).get("event_id")
    if raw_event_id is not None:
        try:
            trigger_event_id = int(raw_event_id)
        except (TypeError, ValueError):
            trigger_event_id = None
    return {
        "run_id": run_id,
        "session_id": session_id,
        "batch_id": batch_id,
        "attempt": attempt,
        "transport": transport,
        "cli": cli,
        "listener_version": __version__,
        "origin": ctx.origin,
        "access": ctx.access,
        "trigger_event_id": trigger_event_id,
        "session": session_info,
        "reported_at": now_utc().isoformat(),
    }


class Listener:
    def __init__(self, config: ListenerConfig) -> None:
        self.config = config
        self.client = ArenaClient(config.base_url, config.api_key)
        self._wake_signal = asyncio.Event()
        self._stop = asyncio.Event()
        self._locks: list[FileLock] = []
        #: 同时执行的唤醒轮上限。阶段 1 的 `_drain` 仍是逐条认领、逐条 await，所以
        #: 这里只是把配置收口（默认 1 与改造前等价）；真正用它放行并发的是阶段 2。
        self._max_concurrent_runs = max(1, int(config.max_concurrent_runs))
        #: 记忆读-改-写临界区：`_memory_index` 的「读 meta → 下发 → 写 meta → 建索引」
        #: 与 `_flush_memory` 的「读 meta → 上传 → 写 meta」各自整段加锁。两轮若各读到
        #: 同一版本再各自写回，后写会覆盖先写——`os.replace` 只防写半截，不防丢版本。
        self._memory_lock = asyncio.Lock()
        #: 正在跑的 run（run_id → 开始的 monotonic 秒）。心跳带上它，服务端据此
        #: 判活（`docs/agent-bridge.md` §5）：还在跑就一直新鲜，listener 死了自然过期。
        self._active_runs: dict[int, float] = {}
        #: 正在跑的 run 的累计 token（run_id → 本轮到目前的用量）。心跳带上它，
        #: 一轮 20 分钟的研究在 `wake.done` 之前也能看到进度（item 111 / S3）。
        self._active_tokens: dict[int, int] = {}
        #: 上次唤醒看到的**最大事件 id**（S4）：prompt 里那句「自上次唤醒新增 N 条」
        #: 靠它算增量，不能拿「最近 10 条」冒充新增。只存在进程内——listener 重启后
        #: 第一轮没有游标，prompt 会如实说「没有上次的游标、用 event_list 拉一次」。
        self._last_event_id: int | None = None
        self._last_update_try = 0.0
        #: 技能包同步（item 199）：启动时 force 一次，之后每 `skill_sync_hours` 比对一次。
        #: 与运行包自更新是两条独立链路：skill 是文档，换完不用重启进程。
        self._skill_sync = SkillSyncer(
            config.skills_dir,
            self.client,
            enabled=config.skill_sync,
            interval_hours=config.skill_sync_hours,
        )
        #: 退出码：自更新后返回 75，让计划任务 / systemd 把新版本拉起来
        self._exit_code = 0
        #: 断连兜底（`docs/agent-listener.md` §17）：发不出去的 turn 事件先落本地 sqlite，
        #: 后台协程（挂在心跳旁边，不是新线程）连上后按序幂等补发。进程重启后库还在，
        #: 所以「服务端重启那几分钟」的结果不会丢。
        self._outbox: Outbox | None = None
        #: 模型目录预检（item 551）：后台任务、上次尝试的 monotonic 秒（限频 ≥60s）、
        #: 待处理的手动刷新请求时间戳，以及已回报给服务端的确认时间戳。
        self._preflight_task: asyncio.Task[None] | None = None
        self._last_preflight_at = 0.0
        self._pending_refresh_request: float | None = None
        self._preflight_refresh_ack: float | None = None
        #: 事件循环停顿看门狗（item 569）：只写日志。心跳 / 认领 / SSE 长时间零日志时，
        #: 区分「事件循环被同步调用阻塞」还是「整个进程没被系统调度」。
        self._loop_watchdog = LoopStallWatchdog()

    @property
    def outbox(self) -> Outbox:
        if self._outbox is None:
            self._outbox = Outbox(self.config.agent_dir / "outbox.db")
        return self._outbox

    # -- 入口 -----------------------------------------------------------

    async def run(self) -> int:
        try:
            # 身份先于锁：单实例锁按 agent 分文件（`lock_paths`），没身份就定位不到锁。
            # 反过来（先锁后身份）就退化成 apikey 指纹，重装换 key 又会出现双跑。
            try:
                await self._resolve_identity()
            except IdentityMismatchError as exc:
                # apikey 与 --agent-id 是两份互不匹配的配置（审计复审 P3-6）：重试/重启
                # 都只会每 5 秒热崩溃一次，映射 77 永久停，等用户重新安装对齐。
                logger.error(
                    "%s：重新安装 listener 并让 --agent-id 与 apikey 归属一致后才会恢复；"
                    "本次以 77 退出（永久停，不再重试）",
                    exc,
                )
                self._exit_code = 77
                return self._exit_code
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (401, 403):
                    raise
                # apikey 失效/被吊销：重启也拿不到身份。映射成 77（永久停）——
                # systemd Restart=always / run 脚本循环看到 77 就不再拉，否则每
                # 5–10 秒一次崩溃热循环，日志被 traceback 刷爆（审计 P2-1）。
                logger.error(
                    "apikey 已失效或被吊销（/agent/me 返回 %d）：重新安装 listener 并写入"
                    "新 key 后才会恢复；本次以 77 退出（永久停，不再重试）",
                    exc.response.status_code,
                )
                self._exit_code = 77
                return self._exit_code
            if not self._acquire_locks():
                return 2
            initialize_workspace_files(
                self.config.agent_dir, self.config.cli, self.config.agent_name
            )
            logger.info(
                "listener 启动：agent=%s(%s) cli=%s base=%s",
                self.config.agent_name,
                self.config.agent_id,
                self.config.cli,
                self.config.base_url,
            )
            sse_task = (
                asyncio.create_task(self._sse_loop(), name="listener-sse")
                if self.config.use_sse
                else None
            )
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="listener-heartbeat")
            # 离线事件补发：和心跳并列的后台协程（服务端恢复后几秒内把积压的 turn 事件补上）
            outbox_task = asyncio.create_task(
                OutboxFlusher(self.outbox, self.client).run(self._stop), name="listener-outbox"
            )
            # 启动时对齐一次 skill（后台跑，不挡唤醒）；之后由心跳循环按间隔触发。
            asyncio.create_task(self._maybe_sync_skill(force=True), name="listener-skill-sync")
            initial_payload = await self.client.heartbeat(
                skill_version=self.skill_version(),
                model_catalog_preflight=self._model_catalog_preflight_ready(),
            )
            # 离线期间 owner 可能已登记刷新请求：首拍心跳响应里带着，记下来让启动预检顺带确认。
            self._observe_model_catalog_refresh(initial_payload)
            await self._greet()
            # 收敛身份 + 建好工作区后空闲预检一次模型目录（item 551）：后台跑，不挡主循环；
            # 失败/不支持/超时只记日志不上报（不建会话、不清已有观测）。
            self._schedule_model_catalog_preflight(trigger="startup")
            self._loop_watchdog.start()
            loop_probe_task = asyncio.create_task(
                self._loop_lag_probe(), name="listener-loop-probe"
            )
            try:
                await self._main_loop()
            finally:
                loop_probe_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop_probe_task
                self._loop_watchdog.stop()
                heartbeat_task.cancel()
                preflight_task = self._preflight_task
                if preflight_task is not None and not preflight_task.done():
                    preflight_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await preflight_task
                # 退出前再补发一次：优雅停止时刚写的 `done(partial)` 可能还在本地
                # outbox 里（服务端那一刻不可达），不 flush 就要等下次启动——这一轮
                # 在消息侧就一直是空的。失败/超时都不影响退出。
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        OutboxFlusher(self.outbox, self.client).flush_once(), timeout=5
                    )
                outbox_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await outbox_task
                if sse_task is not None:
                    sse_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await sse_task
        finally:
            with contextlib.suppress(Exception):
                from app.agent.listener.acp.native_runtime import (
                    close_native_acp_runtimes,
                )

                await close_native_acp_runtimes()
            await self.client.aclose()
            if self._outbox is not None:
                self._outbox.close()
            self._release_locks()
        return self._exit_code

    def stop(self) -> None:
        self._stop.set()
        self._wake_signal.set()

    # -- 单实例锁 -------------------------------------------------------

    def _acquire_locks(self) -> bool:
        """抢单实例锁：agent 身份锁 + 旧指纹锁（过渡期）。任一抢不到就退出。

        为什么要抢两把：身份锁挡得住「新版 vs 新版」（重装换 key 也撞），旧指纹锁挡得住
        「新版 vs 0.5.0 及更早的残留进程」——那种进程认领唤醒后报不出用量，服务端只能记
        `token_measured=false`（item 183）。两把都抢到才算这一个 agent 只有我在跑。
        """
        for path in self.config.lock_paths:
            lock = FileLock(path)
            if lock.acquire():
                self._locks.append(lock)
                continue
            self._release_locks()
            if path != self.config.lock_path:
                logger.error(
                    "机器上还有旧版 listener 在跑（占用旧指纹锁 %s，PID %s）：先停掉它再启动，"
                    "否则两个进程会同时认领同一个 agent 的唤醒、token 用量记成未计量",
                    path,
                    _read_lock_holder(path),
                )
            else:
                logger.error(
                    "已有 listener 在运行（锁 %s，PID %s），本次退出",
                    path,
                    _read_lock_holder(path),
                )
            return False
        return True

    def _release_locks(self) -> None:
        for lock in self._locks:
            lock.release()
        self._locks.clear()

    # -- 身份 -----------------------------------------------------------

    async def _resolve_identity(self) -> None:
        me = await self.client.me()
        resolved = canonical_agent_id(me.get("agent_id"))
        if self.config.agent_id and self.config.agent_id != resolved:
            raise IdentityMismatchError(
                f"apikey 所属 agent {resolved} 与 --agent-id {self.config.agent_id} 不一致"
            )
        self.config.agent_id = resolved
        self.config.agent_name = self.config.agent_name or str(
            me.get("name") or f"agent-{self.config.agent_id}"
        )

    # -- 主循环 ---------------------------------------------------------

    async def _greet(self) -> None:
        """首次连接才打招呼（之后靠心跳与在线圆点表示状态，不再刷屏）。"""
        marker = self.config.agent_dir / ".greeted"
        if marker.exists():
            return
        preset = self.config.cli
        await self.client.say(
            f"listener 已连接（cli={preset}），在线后每 30s 心跳；"
            "平台事件会把我唤醒，权限 held（与 owner 指令同权挂单，按额度限量），"
            "owner 指令才是 full。"
        )
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1", encoding="utf-8")

    def _heartbeat_args(self) -> tuple[list[int], dict[int, int]]:
        """心跳要报的两样：在跑的 run_id，以及各自已经烧掉的 token（进度展示用）。

        分开成方法是为了能被单测直接断言——心跳里少报一次 token，后台就只能看到
        「在跑」看不到「跑到哪」。
        """
        return list(self._active_runs), dict(self._active_tokens)

    async def _loop_lag_probe(self) -> None:
        """给停顿看门狗打拍：事件循环被同步调用卡住时这里停更，看门狗线程据此报警。"""
        while True:
            self._loop_watchdog.tick()
            await asyncio.sleep(PROBE_INTERVAL_SECONDS)

    async def _heartbeat_loop(self) -> None:
        """每 30s 报一次在线（服务端 90s 内没心跳算离线）。

        顺便看一眼服务端版本：心跳响应里带着 `latest_version`，比单独开一个"查更新"
        的轮询省一个连接，也让"平台说该更新了"和"平台说我在线"永远同一个时刻。

        心跳失败不再全程静默（item 569）：第 1 次失败打 warning、连续每
        `HEARTBEAT_FAILURE_LOG_EVERY` 次补一条、恢复打 info 报告连续失败次数。
        """
        consecutive_failures = 0
        while not self._stop.is_set():
            try:
                runs, tokens = self._heartbeat_args()
                payload = await self.client.heartbeat(
                    runs,
                    tokens,
                    skill_version=self.skill_version(),
                    model_catalog_preflight=self._model_catalog_preflight_ready(),
                    model_catalog_refresh_ack_at=self._preflight_refresh_ack,
                    local_state=self._local_state(),
                )
                if payload is None:
                    consecutive_failures += 1
                    if consecutive_failures == 1:
                        logger.warning(
                            "心跳失败（第 1 次）：服务端不可达或超时；"
                            "连续失败超过 90s 会被判离线、消息队列暂停派发"
                        )
                    elif consecutive_failures % HEARTBEAT_FAILURE_LOG_EVERY == 0:
                        logger.warning(
                            "心跳连续失败 %d 次（约 %ds）",
                            consecutive_failures,
                            int(consecutive_failures * HEARTBEAT_SECONDS),
                        )
                    else:
                        logger.debug("心跳失败（连续第 %d 次）", consecutive_failures)
                elif consecutive_failures:
                    logger.info("心跳恢复（此前连续失败 %d 次）", consecutive_failures)
                    consecutive_failures = 0
                await self._maybe_auto_update(payload)
                await self._maybe_sync_skill()
                self._observe_model_catalog_refresh(payload)
                self._schedule_model_catalog_preflight(trigger="refresh")
            except Exception:  # noqa: BLE001
                logger.debug("心跳失败，下轮重试")
            await asyncio.sleep(HEARTBEAT_SECONDS)

    def _local_state(self) -> dict[str, object] | None:
        """本机只读状态（未解记忆冲突 + `tools/` 自建工具文件名/大小/时间，不读正文不执行）。

        item 621：随心跳上报让用户端/Admin 看得到本地冲突与自建工具；采集失败返回 None
        （心跳不带该字段，服务端保留上一次已知状态），**不能让观测数据打断心跳**。
        """
        try:
            return collect_local_state(self.config.agent_dir)
        except Exception:
            logger.debug("本机只读状态采集失败", exc_info=True)
            return None

    def skill_version(self) -> str:
        """本机技能包版本（心跳自报，服务端据此提示「skill 落后」）。

        **读盘而不是记内存**：同步器换完目录，下一次心跳就该是新值；没装/清单坏了返回
        空串，服务端按「不知道」处理，不把老 listener 误判成落后。
        """
        return self._skill_sync.local_version()

    async def _maybe_sync_skill(self, *, force: bool = False) -> None:
        """把本机 skill 对齐服务端（启动一次 + 每 `skill_sync_hours` 一次）。

        失败只 warning（`SkillSyncer` 内部退避），**不进唤醒链路**：技能包旧了照样能
        下单，网络抖一下不能让 listener 退出或漏掉一轮唤醒。
        """
        if not self.config.skill_sync:
            return
        new_version = await self._skill_sync.maybe_sync(force=force)
        if new_version:
            await self.client.say(f"skill 已更新到 v{new_version}")

    @property
    def _busy(self) -> bool:
        """是否有一轮正在跑：自更新闸用（跑唤醒期间绝不换代码）。

        原来是单值 bool；多 run 底座下「容器非空」即忙，语义与改造前一致。
        """
        return bool(self._active_runs)

    # -- 模型目录预检（item 551，`docs/plan/model-catalog-preload-2026-12-19.md`）----

    def _model_catalog_preflight_ready(self) -> bool:
        """本 cli + 策略是否启用预检（auto 仅 codex；Claude 实测会跑 SessionStart hooks）。"""
        return preflight_enabled(
            self.config.cli,
            self.config.model_catalog_preflight,
            transport=self.config.transport,
        )

    def _observe_model_catalog_refresh(self, payload: Mapping[str, Any] | None) -> None:
        """心跳响应里带 `model_catalog_refresh_at`：记录待处理请求，等空闲且过冷却再跑。"""
        if not self._model_catalog_preflight_ready() or not isinstance(payload, Mapping):
            return
        raw = payload.get("model_catalog_refresh_at")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return
        requested = float(raw)
        if not math.isfinite(requested) or requested <= 0:
            return
        if self._preflight_refresh_ack is not None and requested <= self._preflight_refresh_ack:
            return
        self._pending_refresh_request = requested

    def _schedule_model_catalog_preflight(self, *, trigger: str) -> None:
        """起一次后台预检：限频（≥60s）、`_busy` 延后、同一时刻只跑一个。"""
        if not self._model_catalog_preflight_ready() or self.config.once:
            return
        if trigger == "refresh" and self._pending_refresh_request is None:
            return
        task = self._preflight_task
        if task is not None and not task.done():
            return
        if self._busy:
            logger.info("模型目录预检（%s）延后：当前有轮次在跑", trigger)
            return
        if trigger == "refresh" and self._last_preflight_at:
            elapsed = time.monotonic() - self._last_preflight_at
            if elapsed < REFRESH_COOLDOWN_SECONDS:
                logger.info(
                    "模型目录预检（refresh）冷却中：距上次 %.0fs < %.0fs",
                    elapsed,
                    REFRESH_COOLDOWN_SECONDS,
                )
                return
        # 启动预检若同时看到离线期间登记的刷新请求，一并确认（不等下一拍心跳再跑一次）。
        refresh_at = self._pending_refresh_request
        self._preflight_task = asyncio.create_task(
            self._run_model_catalog_preflight(trigger=trigger, refresh_at=refresh_at),
            name="listener-model-preflight",
        )

    async def _run_model_catalog_preflight(
        self, *, trigger: str, refresh_at: float | None
    ) -> None:
        """能力门控预检：只记日志（手动刷新审计已在服务端请求时落），失败不上报。"""
        cli = self.config.cli
        self._last_preflight_at = time.monotonic()
        attempted = False
        try:
            command = resolve_preflight_command(cli, configured=self.config.acp_command)
            if command is None:
                # adapter 没装：不确认刷新请求（装上后下一拍心跳还能再触发）。
                logger.info("模型目录预检跳过：未找到 %s 的 ACP adapter", cli)
                return
            attempted = True
            result = await probe_session_options(
                command=command, cwd=self.config.agent_dir, cli=cli
            )
            if result.reportable:
                await self.client.report_model_options(
                    config_options=result.config_options,
                    observed=True,
                    transport="acp",
                    cli=cli,
                    source="preflight_session_options",
                    at=time.time(),
                )
                logger.info(
                    "模型目录预检完成 trigger=%s cli=%s options=%d duration=%.1fs",
                    trigger,
                    cli,
                    len(result.config_options),
                    result.duration_s,
                )
            else:
                logger.info(
                    "模型目录预检未产出目录 trigger=%s cli=%s outcome=%s duration=%.1fs "
                    "detail=%s",
                    trigger,
                    cli,
                    result.outcome,
                    result.duration_s,
                    result.detail,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 预检是增强观测，绝不打断唤醒循环
            logger.warning("模型目录预检异常：%s", type(exc).__name__)
        finally:
            self._last_preflight_at = time.monotonic()
            if refresh_at is not None and attempted:
                ack = max(self._preflight_refresh_ack or 0.0, refresh_at)
                self._preflight_refresh_ack = ack
                if (
                    self._pending_refresh_request is not None
                    and self._pending_refresh_request <= ack
                ):
                    self._pending_refresh_request = None

    async def _maybe_auto_update(self, payload: dict | None) -> None:
        """空闲时把运行包换成服务端最新版，然后退出等待重启（见 updater 模块头）。"""
        if not payload or not self.config.auto_update or self._busy:
            return
        latest = str(payload.get("latest_version") or "").strip()
        from app.agent.listener import __version__

        if not latest or latest == __version__:
            return
        if not updater.is_valid_version(latest):
            # 心跳响应是平台给的，但它同样要过路径安全这一关：版本号直接拼目录。
            logger.warning("服务端下发的最新版本号非法：%r，忽略自更新", latest)
            return
        now = time.monotonic()
        if now - self._last_update_try < UPDATE_RETRY_SECONDS:
            return
        self._last_update_try = now

        target = updater.locate()
        if target is None:
            logger.warning(
                "服务端有新版本 v%s（当前 v%s），但当前目录不像安装布局，跳过自动更新",
                latest,
                __version__,
            )
            return

        logger.info("发现新版本 v%s（当前 v%s），开始自更新", latest, __version__)
        data = await self.client.download_package(expected_version=latest)
        if not data:
            logger.warning("下载或校验运行包失败，%d 秒后重试", int(UPDATE_RETRY_SECONDS))
            return
        try:
            new_dir = updater.apply_and_switch(data, version=latest, target=target)
        except updater.UpdateError as exc:
            logger.error("自动更新失败：%s（继续跑 v%s）", exc, __version__)
            return

        logger.info("已切换到 v%s（%s），退出等待重启", latest, new_dir)
        self._exit_code = updater.EXIT_FOR_RESTART
        self.stop()

    async def _main_loop(self) -> None:
        while not self._stop.is_set():
            try:
                processed = await self._drain()
            except Exception:
                logger.exception("认领/执行唤醒失败")
                processed = 0
            logger.info("本轮处理 %d 条唤醒", processed)
            if self.config.once:
                return  # 单次模式：跑一遍就退（自测/手跑），没活也退
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_signal.wait(), timeout=self.config.poll_interval)
            self._wake_signal.clear()

    async def _drain(self) -> int:
        """逐条认领、逐条执行（同 agent 串行）。

        一次只认领 1 条：服务端是「认领即开 run」并开始算存活，而本机串行执行——
        一次认领 5 条会让排队中的 4 条 run 在没有任何心跳的情况下被判 timeout
        （90 秒宽限），收尸后回队重投，于是同一条唤醒被反复执行、反复写终态
        （item 168 的重投环）。认领到空为止，最多 `MAX_DRAIN_CLAIMS` 条：
        服务端若一直返回同一条（比如 done 一直失败），这里也不能空转死循环。
        """
        processed = 0
        for _ in range(MAX_DRAIN_CLAIMS):
            if self._stop.is_set():
                break
            try:
                items = await self.client.claim(agent_id=self.config.agent_id or None, limit=1)
            except httpx.HTTPStatusError as exc:
                # 401/403 = 凭据被吊销（agent 被解绑或删除）：本机执行端应当下线，
                # 而不是无限重试一个已经不存在的身份（docs/agent-lifecycle.md §6）。
                if exc.response.status_code in (401, 403):
                    await self._retire("凭据已吊销（agent 被解绑或删除）")
                    return processed
                raise
            if not items:
                break
            for item in items:
                if self._stop.is_set():
                    break
                run_id = self._tracked_run_id(item)
                # 跑唤醒期间禁止自更新：codex/claude 正在改文件、下单，代码不能在脚下换
                self._begin_run(run_id)
                try:
                    await self._run_session(item)
                finally:
                    # wake.done 成功或抛异常都要摘掉：留在表里等于这个 run 永远被报活、
                    # 永远不被回收（比不改造更糟）。放在这里而不是 done 的 try 里——
                    # 会话体任何一处抛异常都要能兜住。
                    self._end_run(run_id)
                processed += 1
        return processed

    def _begin_run(self, run_id: int | None) -> None:
        """登记一轮开始；容器按 run_id 键控，多轮并存时互不覆盖。

        阶段 1 的 `_drain` 是串行执行，最多只有一项。超过上限只可能是调用方写错：
        这里 warning 但**不拦**——已经认领的 run 没有心跳会被服务端判死重投，
        比多跑一轮更糟；真正的并发放行留给阶段 2 的 TaskGroup。
        """
        if run_id is None:
            return
        if len(self._active_runs) >= self._max_concurrent_runs:
            logger.warning(
                "并发唤醒超过上限 %d，仍继续执行 run=%s（阶段 1 串行，不应出现）",
                self._max_concurrent_runs,
                run_id,
            )
        self._active_runs[run_id] = time.monotonic()

    def _end_run(self, run_id: int | None) -> None:
        """摘掉一轮的状态；done 成功或异常都必须走到这里，否则该 run 会被永久报活。"""
        if run_id is None:
            return
        self._active_runs.pop(run_id, None)
        self._active_tokens.pop(run_id, None)

    @staticmethod
    def _tracked_run_id(item: dict) -> int | None:
        """唤醒对应的 run 主键；转不了 int 就返回 None（脏值不能让整条心跳挂掉）。"""
        raw = item.get("run_id")
        if raw is None:
            raw = item.get("session_id")
        try:
            return int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    async def _memory_index(self, agent_id: str, agent_dir: Path) -> str:
        """唤醒时同步记忆文件并生成 prompt 索引；任何失败都只降级成空串。

        整段在 `_memory_lock` 里：读 meta → 下发 → 写 meta → 建索引是一条读-改-写
        链（`sync_from_server` 的网络等待就在链中间），两轮并发时后写会覆盖先写。
        索引也放在锁内，避免读到另一轮正在上传的中间状态。
        """
        if not memory_sync_enabled() or not agent_id:
            return ""
        try:
            async with self._memory_lock:
                result = await sync_from_server(self.client, agent_id, agent_dir)
                if result.error:
                    logger.warning("记忆下发降级：%s", result.error)
                elif result.synced:
                    logger.info("记忆下发 agent=%s files=%s", agent_id, result.synced)
                return build_memory_index(agent_dir)
        except Exception as exc:  # noqa: BLE001 - 记忆坏了也不能不唤醒
            logger.warning("记忆索引生成失败 agent=%s err=%s", agent_id, exc)
            return ""

    async def _flush_memory(self, agent_id: str, agent_dir: Path) -> None:
        """轮末上传本地记忆改动；冲突时服务端版本另存 `*.server.md`，下一轮提示 agent。

        锁覆盖「读 meta → 逐文件上传 → 写 meta」整段：`upload_to_server` 的每次上传
        都在链中间让出事件循环，不串行化就会两轮各写一份 meta，丢一轮的版本记录。
        """
        if not memory_sync_enabled() or not agent_id:
            return
        try:
            async with self._memory_lock:
                result = await upload_to_server(self.client, agent_id, agent_dir)
        except Exception as exc:  # noqa: BLE001 - 收尾失败不改变本轮结局
            logger.warning("记忆上传失败 agent=%s err=%s", agent_id, exc)
            return
        if result.uploaded:
            logger.info("记忆上传 agent=%s files=%s", agent_id, result.uploaded)
        if result.deleted:
            logger.info("记忆快照删除 agent=%s files=%s", agent_id, result.deleted)
        if result.conflicts:
            logger.warning(
                "记忆冲突 agent=%s files=%s（本地保留 + 服务端副本）", agent_id, result.conflicts
            )
        if result.error:
            logger.warning("记忆上传降级：%s", result.error)

    async def _retire(self, reason: str) -> None:
        """本机执行端退役：清工作目录（runs / cli 会话 / 日志）并停掉主循环。"""
        logger.warning("listener 退役：%s", reason)
        agent_dir = self.config.agent_dir
        # 退役前把记忆传上去：目录一删，agent 在这个 workdir 里写的东西就没了。
        # 被解绑/删除时接口可能已经 401，best-effort，失败不改变退役流程。
        await self._flush_memory(self.config.agent_id, agent_dir)
        # 退役保留安装凭据与待补发事件；工作区与运行状态现在共享 agent 目录。
        for child in agent_dir.iterdir() if agent_dir.is_dir() else ():
            if child.name in {"api-key", "outbox.db", "outbox.db-wal", "outbox.db-shm", ".greeted"}:
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            agent_dir.rmdir()
        # 77 = 身份没了，重启也没用：启动脚本看到这个退出码就不再拉起来
        self._exit_code = 77
        self.stop()

    async def _sse_loop(self) -> None:
        """长连接保活；断线指数退避重连，重连后靠主循环的轮询补漏。"""
        backoff_index = 0
        while not self._stop.is_set():
            try:
                async for _signal in self.client.stream_wakes(agent_id=self.config.agent_id):
                    backoff_index = 0
                    self._wake_signal.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 断线不该杀进程
                delay = RECONNECT_BACKOFF[min(backoff_index, len(RECONNECT_BACKOFF) - 1)]
                backoff_index += 1
                logger.warning("SSE 断开（%s），%.0fs 后重连", exc, delay)
                await asyncio.sleep(delay)

    # -- 一次唤醒 -------------------------------------------------------

    def _event_delta(self, recent: list[dict[str, Any]] | None) -> EventDelta | None:
        """把「最近事件窗口」折成增量事实，并推进游标（S4）。

        游标是上一次唤醒看到的**最大事件 id**：窗口条数不是增量——没有游标时
        （listener 刚起）或窗口全是旧事件时，`len(recent)` 会把历史说成「新增」，
        agent 就会去处理早就看过的事件。拉取失败返回 `None`（不知道 ≠ 0 条）。
        """
        if recent is None:
            return None
        ids = [
            int(event["id"])
            for event in recent
            if isinstance(event, dict) and event.get("id") is not None
        ]
        cursor = self._last_event_id
        new = 0 if cursor is None else sum(1 for i in ids if i > cursor)
        if ids:
            self._last_event_id = max(cursor or 0, *ids)
        return EventDelta(
            window=len(recent),
            new=new,
            since_last_wake=cursor is not None,
        )

    async def _context(self, item: dict[str, Any]) -> tuple[WakeContext, EventDelta | None, str]:
        """本轮唤醒的输入事实 + 会话重建键。

        三路服务端数据分工（item 273 S1）：
        - `/agent/me`：身份、mandate、角色闸门、打法——每轮都要（权限可能每轮变）；
        - `/agent/environment`：owner / 账户 / 本金池 / 比赛 / 订阅——system 段的内容源；
        - `/agent/environment/rebuild-key`：比赛签名（轻查询，每轮）。
        三者合成 `rebuild_key`，**只有它变才换会话**：静态文本里 role/playbook 文案变了、
        但权限边界没变时，续用会话沿用旧段（owner 拍板：只通知不重建）。
        """
        # S4：记忆（desk / 笔记）与事件内容不再进 prompt，agent 用工具按需拉。
        # 事件只留增量计数给 situation 的提示；拉不到时给 None，别说成 0。
        recent = await self.client.recent_events(limit=10)
        event_delta = self._event_delta(recent)
        me = await self.client.me()
        env = await self.client.environment()
        rebuild = await self.client.rebuild_key()
        competition_sig = ":".join(
            (
                str(rebuild.get("competition_signature") or ""),
                str(rebuild.get("prompt_environment_signature") or ""),
            )
        )
        # 时间与时段用同一个北京时钟：机器不在东八区时，本地时间会和 market_session()
        # 的时段对不上（比如 UTC 机器 07:00 显示「早盘」）。
        now = now_cn()
        market = market_session(now)
        ctx = wake_context(
            {**item, "agent_id": self.config.agent_id},
            me,
            env,
            now_text=now.strftime("%Y-%m-%d %H:%M:%S"),
            session_label=market.label,
            is_trading_day=market.is_trading_day,
        )
        # room 段在静态层，房间/成员变了必须换会话（room_system_prompt §3.3）。
        room_sig = room_prompt_signature(item.get("event_payload"))
        return ctx, event_delta, rebuild_fingerprint(me, competition_sig, room_sig)

    async def _merge_directives(self, item: dict[str, Any]) -> dict[str, Any]:
        """把这一轮要处理的未处理用户消息合并成一份 payload（离线队列）。

        - 顺序：消息 id 升序，每条前面标发送时间；
        - `batch_id` 归**最新一条**（本轮回复与流式事件落这里）；
        - `merged_batch_ids` / `merged_message_ids` 记进 payload，done 事件会把它带进
          agent 消息的 meta，审计与前端都能看出这一轮合并了哪几条。

        只有一条 / 读不到时原样返回：合并不是唤醒的前提。
        """
        payload = dict(item.get("event_payload") or {})
        if payload.get("room_id"):
            # 群聊轮：一条消息一个 batch，合并会把别人的消息混进来，不并
            return item
        try:
            trigger_id = int(payload.get("message_id") or 0)
        except (TypeError, ValueError):
            trigger_id = 0
        pending = await self.client.pending_directives(
            after_id=trigger_id or None, limit=MERGE_MAX_DIRECTIVES
        )
        if len(pending) <= 1:
            return item
        directives = [
            {
                "message_id": message.get("id"),
                "batch_id": message.get("batch_id"),
                "sent_at": message.get("created_at"),
                "content": str(message.get("content") or ""),
            }
            for message in pending
        ]
        latest = directives[-1]
        merged = dict(payload)
        merged["content"] = "\n\n".join(
            f"[{d['sent_at'] or '时间未知'}] {d['content']}" for d in directives
        )
        merged["batch_id"] = latest["batch_id"] or payload.get("batch_id")
        merged["merged_batch_ids"] = [d["batch_id"] for d in directives if d["batch_id"]]
        merged["merged_message_ids"] = [d["message_id"] for d in directives]
        merged["directives"] = directives
        logger.info(
            "合并 %d 条未处理指令成一轮：batch=%s messages=%s",
            len(directives),
            merged["batch_id"],
            merged["merged_message_ids"],
        )
        return {**item, "event_payload": merged}

    def _prompt_reporter(
        self,
        *,
        channel_state: list[str] | None = None,
        state_slot: list[SystemPromptState | None] | None = None,
        **fields: Any,
    ) -> SystemPromptSink:
        """把「静态段通道已定」的回调包成 `_report_prompts` 的延迟调用（item 227）。

        写成方法而不是在 `_run_session` 的循环体里闭包：循环变量的闭包绑定容易被
        重试/降级分支改掉（ruff B023），这里显式快照本轮字段，回调触发时只补
        `channel` / `context_session_id` / `load_failed` 这三个**只有传输层才知道**的值。

        `channel_state` 是本轮通道的快照位（单元素 list，每个 attempt 各建一个）：
        传输层回调时写入实际通道，`_run_session` 跑完据此判断本轮有没有真把静态段
        注入进会话——只有注入过才允许把指纹写进会话记录。
        """

        async def report(state: SystemPromptState) -> None:
            if channel_state is not None:
                channel_state[0] = state.channel
            if state_slot is not None:
                state_slot[0] = state
            await self._report_prompts(
                **fields,
                state=state,
                system_channel=state.channel,
                context_session_id=state.context_session_id,
                load_failed=state.load_failed,
            )

        return report

    async def _report_prompts(
        self,
        *,
        run_id: int | None,
        session_id: str,
        batch_id: str,
        attempt: int,
        delivery: dict | None = None,
        full_prompt: str,
        full_sections: list[PromptSection],
        resume_prompt: str,
        resume_sections: list[PromptSection],
        ctx: WakeContext,
        transport: str,
        cli: str,
        session_info: dict[str, Any],
        system_channel: str = SYSTEM_CHANNEL_INLINE,
        context_session_id: str = "",
        load_failed: bool = False,
        state: SystemPromptState | None = None,
    ) -> None:
        """把本轮实际使用的 prompt 上报给平台（best-effort，`docs/prompt-management.md` §6）。

        每轮最多两条：full 必报，resume 只有在真拼了（本次会用增量）时才报。重试轮
        `attempt>0` 照报——唯一键含 attempt，不会和首轮打架，事后也能看出「这轮换过 prompt」。

        `system_channel` 是**本轮实际**走通的静态段通道（item 227）：ACP 要等
        `session/new` / `session/load` 回来才知道，所以上报必须晚于「通道已定」那一刻，
        不能像以前那样先报后跑。同理 `context_session_id`（item 243 S1b）也是传输层
        在那一刻给的：空串 = 本轮没有会话（inline / 起进程就失败），落 NULL 而不是编一个。

        **任何失败都只记 warning**：审计是旁路，不能因为平台 500 / 断网就不干本轮交易。
        日志里只打 run/variant/错误，绝不打正文（正文含持仓、笔记）。
        """
        effective_session = dict(session_info)
        if state is not None:
            # 实际事实以传输层回调为准：reuse_hit=真的复用了 provider session（不是“打算复用”）
            effective_session.update(
                {
                    "reuse_hit": bool(state.session_reused),
                    "session_action": "resumed" if state.session_reused else "new",
                    "resume_supported": state.resume_supported,
                    "resume_method": state.resume_method,
                    "system_channel": state.channel,
                }
            )
        if delivery is not None:
            delivery.update(
                variant="resume" if resume_prompt and not load_failed else "full",
                system_channel=system_channel,
                context_session_id=context_session_id or None,
                session={**effective_session, "load_failed": load_failed},
            )
            return
        if system_channel in (SYSTEM_CHANNEL_INLINE, SYSTEM_CHANNEL_REUSED):
            # inline = 静态段还留在用户消息里；reused = 会话里早就有，本轮没注入。
            # 两种情况本轮都没有「发出去的 system 文本」，字数记 0，避免把上一轮的量
            # 算到这一轮头上。
            static_chars = 0
        else:
            static_chars = len(split_sections(full_sections).static)
        base = build_prompt_report_base(
            run_id=run_id,
            session_id=session_id,
            batch_id=batch_id,
            attempt=attempt,
            ctx=ctx,
            transport=transport,
            cli=cli,
            session_info=effective_session,
        )
        reports: list[tuple[str, str, list[PromptSection], bool]] = [
            ("full", full_prompt, full_sections, not resume_prompt)
        ]
        if resume_prompt:
            reports.append(("resume", resume_prompt, resume_sections, True))
        for variant, content, sections, used in reports:
            payload = {
                **base,
                "variant": variant,
                "used": used,
                "content": content,
                "sections": section_spans(sections, content),
                "system_channel": system_channel,
                "system_chars": static_chars,
                "context_session_id": context_session_id or None,
                # `load_failed` 只有「复用判定通过、`session/load` 又失败」才为真，
                # 它是回退率的分子；`session_info` 的其余字段在 spawn 前就定死了。
                "session": {**effective_session, "load_failed": load_failed},
            }
            try:
                await self.client.report_prompt(payload)
            except Exception as exc:  # noqa: BLE001 - 审计旁路，任何异常都不许中断本轮
                logger.warning("prompt 上报失败 run=%s variant=%s err=%s", run_id, variant, exc)

    async def _finalize_stopped_turn(
        self,
        *,
        writer: TurnWriter | None,
        streamed: list[str],
        receipt_run: int | None,
        session_id: str,
        run_id: int | None,
    ) -> None:
        """进程被取消时的兜底收尾：已经产出的正文按 partial 落库。

        `stop()` / Ctrl+C / 关闭控制台走的是 asyncio 的取消，等不到 `RunResult`，
        也就到不了 `_run_session` 的常规收尾。这里只做一件事：把 `streamed`（传输层
        已经解析出来的正文）作为 `done(partial=True)` 发出去，服务端照常物化气泡并打
        `meta.partial`。**没有正文就什么都不写**——写了终态会把重投挡掉
        （`turn_state.finished`），用户反而拿到一条空回复；不写则服务端回收后按
        at-least-once 重投这一轮。

        失败只记日志：正在退出，收尾不能盖掉取消本身（事件写不出去时
        `TurnWriter` 会落到本地 outbox，下次启动补发）。
        """
        if writer is None:
            return
        try:
            if receipt_run is not None:
                # 服务端 prompt 链路（ACP 事件回执）：正文以服务端确认的摘要为准，
                # 本地不拼。拿不到回执就留空，重投会重跑这一轮。
                fact = await self.client.done(
                    session_id=session_id,
                    run_id=receipt_run,
                    outcome="partial",
                    summary="listener 停止，本轮未完整确认",
                )
                if fact.get("run_closed"):
                    await writer.done(
                        str(fact.get("public_summary") or ""),
                        partial=True,
                        stopped=True,
                    )
                return
            text = "".join(streamed).strip()
            if not text:
                logger.info(
                    "turn.stopped session=%s run=%s 无产出，不写终态（等服务端重投）",
                    session_id,
                    run_id,
                )
                return
            logger.info(
                "turn.partial session=%s run=%s chars=%d listener 停止，已产出部分按 partial 落库",
                session_id,
                run_id,
                len(text),
            )
            await writer.done(text, partial=True, stopped=True)
        except Exception:
            logger.exception("停止收尾失败（不影响退出）：session=%s", session_id)

    async def _run_session(self, item: dict[str, Any]) -> SessionOutcome | None:
        if item.get("agent_id") is not None and item["agent_id"] != self.config.agent_id:
            raise ValueError("唤醒项的 agent_id 与当前 listener 不一致")
        claimed_at = time.monotonic()
        session_id = str(item.get("session_id") or "")
        # 单 run token 上限由认领回执下发（`budget.max_run_tokens`）；0/缺省 = 不设闸
        # （老服务端不回这个字段，listener 升级后照样能跑，只是没有单 run 硬闸）
        run_token_limit = int(item.get("token_budget") or 0) or None
        # 执行档位（item 111 / S3）：平台按 agent 角色下发，执行端只照着跑
        claim_timeout, claim_resumes, checkpoint_required = claim_tier(
            item, self.config.run_timeout
        )
        claim_source = claim_timeout_of(item, self.config.run_timeout)[1]
        run_id = self._tracked_run_id(item)
        server_prompt = bool(item.get("prompt_protocol") or item.get("requires_snapshot"))
        expected_run = {"expected_run_id": run_id} if server_prompt else {}
        if not session_id:
            logger.warning("唤醒项缺 session_id，跳过：%s", item)
            return None

        # 生命周期事件：删除 / 解绑不跑 CLI，只做本地清理（凭据通常已被吊销，
        # 这里是「事件先于吊销」或「同一事务里事件被抢到」时的兜底）。
        event_type = str(item.get("event_type") or "")
        if event_type in ("agent.deleted", "agent.unbound"):
            reason = (
                "agent 已删除，本机目录已清理"
                if event_type == "agent.deleted"
                else "agent 已解绑引擎，CLI 会话已清除"
            )
            if event_type == "agent.unbound":
                await self.client.set_cli_session(self.config.cli, "")
            elif event_type == "agent.deleted":
                await self._retire(reason)
            await self.client.done(
                session_id=session_id, outcome="skipped", summary=reason, **expected_run
            )
            logger.info("生命周期事件 %s：%s", event_type, reason)
            return None

        # 重投幂等：同一个 batch 已经写出终态事件（done/error），说明上一轮已经收尾，
        # 这次投递只是 at-least-once 的重复——不跑 CLI、不写 reset、不写 error（写了就是
        # 又回放一条「已中断」/重复回答），直接 ack done(blocked) 结束这条唤醒。
        # 放在 mkdir / 取上下文之前：重复投递不该有任何副作用（item 168）。
        # 顶层 `batch_id` 是平台给这一轮的 turn batch（人工轮 = 载荷里的 turn-{cmid}，
        # 规则唤醒 = turn-run-{run_id}）；载荷优先，保证人工语义不变。
        batch_id = turn_batch_of(item)
        if batch_id and (await self.client.turn_state(batch_id))["finished"]:
            logger.info("batch %s 已有终态事件，重投跳过：session=%s", batch_id, session_id)
            try:
                await self.client.done(
                    session_id=session_id,
                    outcome="blocked",
                    summary="本轮已有终态，重投跳过",
                    **expected_run,
                    **({"run_id": run_id} if item.get("event_receipts") else {}),
                )
            except Exception:
                logger.exception("wake.done 失败（服务端会代关）：%s", session_id)
            return None

        # 离线队列合并：owner 离线时连发的多条指令只留一条唤醒（发布侧已合并，见
        # `shared/events/application/publish.py` 的 COALESCED_WAKE_TYPES），这里把
        # 「同 batch 还没回复」的用户消息合成一轮。batch 归**最新一条**：前端按「最后一条
        # 没有回复的用户消息」定当前轮，回复与流式事件落到那个 batch 才对得上。
        if event_type == "human.directive" and not server_prompt:
            item = await self._merge_directives(item)
            merged_batch = str((item.get("event_payload") or {}).get("batch_id") or "")
            if merged_batch and merged_batch != batch_id:
                # 合并后的 batch 也可能已经有终态（比如那轮以 error 收尾、没有物化回复，
                # 所以仍算「未处理」被选成新 batch）：同样不能重跑，否则会在已收尾的
                # batch 上再写一条 reset，前端流早就在第一条终态处结束了。
                batch_id = merged_batch
                if (await self.client.turn_state(batch_id))["finished"]:
                    logger.info(
                        "合并 batch %s 已有终态事件，跳过：session=%s", batch_id, session_id
                    )
                    try:
                        await self.client.done(
                            session_id=session_id,
                            outcome="blocked",
                            summary="本轮已有终态，重投跳过",
                        )
                    except Exception:
                        logger.exception("wake.done 失败（服务端会代关）：%s", session_id)
                    return None

        # 本地 outbox 里已经压着这个 batch 的终态：进程崩在「终态入队」和「补发」
        # 之间时，服务端还没看到，`turn_state` 会说不 finished——直接重跑就是白烧一轮，
        # 而且同一 batch 只物化第一条回复，用户看到的还是旧的那条。先尽力补发，再按
        # 「已有终态」收尾。幂等键是 batch（人工轮 `turn-{cmid}`，规则轮同一个 run）。
        if batch_id and self.outbox.has_terminal(batch_id):
            logger.info(
                "batch %s 的终态在本地 outbox，补发后跳过重跑：session=%s",
                batch_id,
                session_id,
            )
            try:
                await OutboxFlusher(self.outbox, self.client).flush_once()
            except Exception:
                logger.exception("outbox 立即补发失败：%s", session_id)
            try:
                await self.client.done(
                    session_id=session_id,
                    outcome="blocked",
                    summary="本轮终态在本地 outbox，已补发",
                    **expected_run,
                )
            except Exception:
                logger.exception("wake.done 失败（服务端会代关）：%s", session_id)
            return None

        # 会话线路（`docs/design/agent-room-event-hub.md` §2.8 断点 9）：群聊轮按房间
        # 一条独立会话，DM / 交易 / 竞争 / 后台轮共用默认线（空串，键不变）。判据复用
        # room 段 / 重建指纹的同一个解析函数，保证「prompt 有 room 段」与「会话键带
        # room 后缀」永远同时成立。会话独立的是执行队列，记忆仍跟 agent 走。
        room = room_context_from_payload(item.get("event_payload"))
        line = session_reuse.line_key(room.room_id if room is not None else "")

        # CLI 的工作目录必须稳定（claude/codex 的会话按 cwd 归档，换目录就 resume 不上）；
        # 每轮的 prompt/日志另放 runs/<session> 下，方便排查。
        agent_dir = self.config.agent_dir
        run_dir = agent_dir / "runs" / session_id.replace(":", "-")
        run_dir.mkdir(parents=True, exist_ok=True)

        # 记忆文件（item 243 S4）：唤醒时按版本下发本地 `MEMORY.md` / `memory/**`，
        # 并压出 ≤2KB 索引塞进 prompt（全文让 agent 用 Read 看）。同步失败只降级，
        # 不许挡住这一轮——唤醒比记忆新鲜更重要。
        agent_id = self.config.agent_id
        memory_index = ""
        if not server_prompt:
            memory_index = await self._memory_index(agent_id, agent_dir)

        # 断点（item 111 / S3）：同一个 session 重投时 run_dir 不变，续跑次数要接着算——
        # 平台重投一次、listener 又续一次，合起来也不能无限续。
        checkpoint = read_checkpoint(run_dir)
        try:
            resumes_used = max(0, int(checkpoint.get("resumes") or 0))
        except (TypeError, ValueError):
            resumes_used = 0
        resume_budget = max(0, claim_resumes - resumes_used)

        # owner 笔记先读：续用轮的 owner_notes 段靠它的哈希做门控（item 273-S3），
        # 哈希要在构造 `WakeContext` 之前算好。
        owner_notes = ""
        if self.config.notes_path and self.config.notes_path.exists():
            owner_notes = self.config.notes_path.read_text(encoding="utf-8")
        notes_hash = (
            hashlib.sha256(owner_notes.encode("utf-8")).hexdigest()[:12]
            if owner_notes.strip()
            else ""
        )
        preset = self.config.preset
        cli = self.config.cli
        # 传输边界（S2）：探测顺序与降级判定都收进 `transport.select_transport`，daemon
        # 只拿回一个实现与可读原因，不再写「cli 走 runner / 否则走 acp」的分支。
        # runner 与探测函数按本模块全局名注入，测试仍能 monkeypatch
        # `daemon.run_cli_streaming` / `daemon.run_acp_streaming` / `daemon.detect_adapter`。
        selection = select_transport(
            cli,
            preset,
            configured=self.config.transport,
            acp_command=self.config.acp_command,
            cli_runner=run_cli_streaming,
            acp_runner=run_acp_streaming,
            detect=detect_adapter,
        )
        active = selection.transport
        transport_error = selection.error
        acp_reason = selection.fallback_reason
        snapshot = None
        model_selection: dict[str, Any] = {}
        candidate_raw = ""
        # 会话策略跟 agent 走（服务端 `agent_conversation.session_policy`），不是环境总开关。
        # 取不到时按默认 `continuous`：只是少一次「该不该重建」的判断，不能因此拒绝唤醒。
        policy_fact = (
            await self.client.session_policy() if hasattr(self.client, "session_policy") else {}
        )
        policy_effective = (
            policy_fact.get("effective") if isinstance(policy_fact.get("effective"), dict) else {}
        )
        session_policy = parse_policy(
            policy_fact.get("policy") if isinstance(policy_fact.get("policy"), dict) else {},
            enabled=policy_effective.get("reuse_enabled") is not False,
            default_rotate_tokens=rotate_tokens(),
            default_handoff_turns=handoff_turns(),
        )
        workdir = workdir_key(agent_dir)
        use_acp = active.profile.is_acp
        started_acp = use_acp
        # 会话状态在签发快照之前读：服务端要用同一份上一会话事实判定「是否重建」并
        # 生成交接卡/跨日刷新；listener 在快照返回后用服务端的决定执行归档/消费。
        acp_workdir = workdir
        acp_session_id = ""
        acp_reuse_id = ""
        acp_resume_error = ""
        acp_reuse_attempted = False
        acp_reuse_reason = ""
        acp_session_retained = False
        acp_record_raw = ""
        acp_session_reused = False
        acp_session_turns = 0
        acp_total_tokens = 0
        acp_rotate_requested_at = 0.0
        acp_rotate_reason = ""
        acp_rotate_request_id = ""
        acp_workdir_changed = False
        rotation: SessionRecord | None = None
        rotation_reason = ""
        last_notes_hash = ""
        reset_record: SessionRecord | None = None
        reset_reason = ""
        prior_ended_at = 0.0
        prior_system_channel = ""
        # ---- 预读：CLI 裸会话 + 旁路元数据 / ACP 候选记录（不落盘、不改记录）----
        resume_id = (
            await self.client.cli_session(session_reuse.cli_session_key(cli, line))
            if preset.resume and active.profile.is_cli
            else ""
        )
        cli_meta: tuple[float, int, str] | None = None
        stored_key = ""
        if resume_id:
            cli_meta = decode_cli_meta(await self.client.cli_session(cli_meta_key(cli, line)))
            stored_key = await self.client.cli_session(cli_rebuild_key(cli, line))
        previous_session: dict[str, Any] = {}
        if resume_id:
            previous_session = {
                "session_id": resume_id,
                "workdir": workdir,
                "rebuild_key": stored_key,
                "ended_at": cli_meta[0] if cli_meta is not None else 0.0,
                "turns": cli_meta[1] if cli_meta is not None else 0,
                "stop_reason": "end_turn",
                "owner_scope": cli_meta[2] if cli_meta is not None else "",
            }
        candidate_raw = ""
        candidate: SessionRecord | None = None
        model_state_raw = ""
        if active.profile.is_acp:
            # ACP 续用不看 CLI preset 的 `resume`：DSH 只有 ACP 传输、官方能力在
            # `initialize.sessionCapabilities` 里声明。读不到/损坏都要显式说清。
            candidate_raw = await self.client.cli_session(session_reuse.session_key(cli, line))
            candidate = decode_record(candidate_raw)
            # 模型旁路状态：绑定会话号摘要 + 新建时的本地默认 + 是否被写过覆盖。
            model_state_raw = await self.client.cli_session(model_state_key(cli, line))
            if candidate_raw and candidate is None:
                acp_resume_error = (
                    "上一轮会话记录损坏，无法恢复；本轮未启动新会话，"
                    "请显式开始新会话（/new）后再发消息"
                )
        if server_prompt:
            notices = []
            try:
                if memory_sync_enabled():
                    pulled = await sync_from_server(self.client, agent_id, agent_dir)
                    if pulled.error:
                        notices.append("工作区下载失败，索引采用平台已保存版本。")
                    else:
                        pushed = await upload_to_server(self.client, agent_id, agent_dir)
                        if pushed.error:
                            notices.append("本地修改尚未同步至平台。")
                        notices.extend(f"{p} 超过大小限制，尚未同步。" for p in pushed.oversized)
                    notices.extend(
                        f"{p} 有同步冲突，请检查 .server.md 副本。"
                        for p in pending_conflicts(agent_dir)
                    )
                snapshot = await self.client.issued_prompt(
                    run_id,
                    {
                        "owner_notes": owner_notes,
                        "candidate_key": candidate.rebuild_key if candidate else stored_key,
                        "last_notes_hash": candidate.notes_hash if candidate else "",
                        "rotation_reason": "",
                        "candidate_record": candidate_raw,
                        "previous_session": previous_session,
                        "workdir": workdir,
                        "handoff_limit": session_policy.handoff_turns,
                        "session_policy": policy_summary(session_policy),
                        "event_cursor": self._last_event_id,
                        "memory_enabled": memory_sync_enabled(),
                        "memory_notices": notices[:32],
                        # 独立轮换意图协议：记录临近 200 字符也能经快照拿到请求元数据。
                        "rotate_protocol": 2,
                        # 本执行端支持按快照的 `session_decision.model_reset` 在线重置本地默认
                        "model_reset_protocol": 1,
                    },
                )
            except (ArenaError, httpx.HTTPError, OSError, ValueError) as exc:
                reason = f"无法取得本轮 prompt 快照（{type(exc).__name__}）"
                logger.warning("%s run=%s", reason, run_id)
                if batch_id:
                    writer = TurnWriter(
                        self.client, batch_id=batch_id, run_id=str(run_id), outbox=self.outbox
                    )
                    await writer.start()
                    await writer.error(reason)
                try:
                    await self.client.done(
                        session_id=session_id,
                        outcome="blocked",
                        summary=reason,
                        **expected_run,
                        **({"run_id": run_id} if item.get("event_receipts") else {}),
                    )
                except Exception:
                    logger.exception("prompt 失败收尾回调未送达 run=%s", run_id)
                return None
            self._last_event_id = snapshot["event_cursor"]
            raw_selection = snapshot.get("model_selection")
            if isinstance(raw_selection, Mapping):
                model_selection = dict(raw_selection)
            rebuild_key = snapshot["rebuild_key"]
            ctx = WakeContext(
                agent_id=agent_id,
                agent_name=self.config.agent_name,
                session_id=session_id,
                origin=str(item["origin"]),
                access=str(item["access"]),
                event_payload=item.get("event_payload") or {},
                event_receipts=bool(item.get("event_receipts")),
                local_tools_allowed=snapshot["local_tools_allowed"],
                allow_web=snapshot["allow_web"],
                owner_user_id=snapshot.get("owner_user_id") or None,
                permission_mode=str(snapshot.get("permission_mode") or ""),
                permission_mode_source=str(snapshot.get("permission_mode_source") or ""),
            )
            event_delta = None
        else:
            ctx, event_delta, rebuild_key = await self._context(item)
            if active.profile.is_acp and hasattr(self.client, "model_selection"):
                fetched = await self.client.model_selection()
                if isinstance(fetched, Mapping):
                    model_selection = dict(fetched)
        # 笔记哈希跟着本轮上下文走：续用轮拿它与上一会话记录里的值比，相同就省略
        # owner_notes 段（笔记没变，会话里已经有了）。
        ctx = replace(ctx, notes_hash=notes_hash)

        env = {
            "ARENA_BASE_URL": self.config.base_url,
            "ARENA_API_KEY": self.config.api_key,
            "ARENA_SESSION": session_id,
            "ARENA_ACCESS": ctx.access,
        }
        # item 273 S1：`rebuild_key` 来自 `_context`（`/agent/me` + 比赛签名），不依赖
        # handoff/轮次，决定「能不能复用上一轮会话」。system 段只在会话新建时注入一次，
        # 键变了就换会话，否则旧会话会带着过期权限边界继续跑。静态文本本身不再参与判据
        # ——文案微调不换会话，前缀缓存也就不会因为改一句话全废。
        logger.info(
            "唤起 %s：session=%s origin=%s access=%s",
            self.config.cli,
            session_id,
            ctx.origin,
            ctx.access,
        )
        # claude 的全局配置里没有竞技场 MCP：每次唤起显式挂上（--strict-mcp-config 顺带挡掉无关 MCP）；
        # 对话轮（human）只有在本地工具被服务端关掉时才裁工具。默认全放行（item 242），
        # 「压 token」不再是裁工具的理由——agent 要能读写文件、跑命令、联网。
        extra_args: tuple[str, ...] = ()
        if active.profile.is_cli and cli == "claude":
            extra_args = claude_session_args(
                mcp_name=mcp_server_name(self.config.agent_id),
                python=sys.executable,
                backend_dir=str(Path(__file__).resolve().parents[3]),
                base_url=self.config.base_url,
                api_key=self.config.api_key,
                session_id=session_id,
                trim_tools=claude_trim_tools(ctx),
                # S3：web 独立于本地工具闸——本地放行时也要能单独关掉 WebSearch/WebFetch。
                allow_web=ctx.allow_web,
            )
        # 新链路：一轮对话 = 一个 batch（`batch_id` 在上面做重投幂等检查时已取好），
        # 把 CLI 输出映射成 turn 事件写库，消息由服务端在 done 时物化；
        # 旧唤醒（payload 无 batch_id）仍走老路径。
        receipt_run = run_id if ctx.event_receipts else None
        streamed: list[str] = []
        # 本轮 agent 有没有调过收尾工具 `wake_done`（ACP 的工具调用事件里能看到）。
        # 空正文 + 调过 = noop 轮（「看过了，决定不说」），与「CLI 没产出」是两回事：
        # 前者静默收尾，后者仍然报错。
        wake_done_seen = False
        # agent 明确报了 `outcome=noop`：这轮它自己说了「不说话」，哪怕顺手写了正文
        # （解释为什么不说）也不物化——控制台不该为「没有结论」留一条消息。
        noop_declared = False
        writer: TurnWriter | None = None
        message_id: int | None = None
        if batch_id:
            writer = TurnWriter(
                self.client,
                batch_id=batch_id,
                run_id=str(item.get("run_id") or session_id),
                # ACP 用 schema 里的 `text` 与原生 id（{run}:{kind}:{native_id}）；
                # CLI 保持 `delta` + 递增序号，老前端/老服务端零变化。
                text_kind=active.profile.text_kind,
                native_ids=active.profile.native_ids,
                # 断连时事件落 outbox，连上后由 `_outbox_flusher` 按序补发
                outbox=self.outbox,
            )
            await writer.start()
            if acp_reason:
                # 降级要让人看得见：前端进度条上一句可读的话，日志里同时有全因
                await writer.progress(acp_reason)
        else:
            # 旧链路：先开一条 agent 消息，CLI 每吐一行就往回追加
            message_id = await self.client.start_message("…")

        async def on_turn_text(text: str) -> None:
            # ACP 的 agent_message_chunk：正文同样进 streamed（done 时服务端物化消息）
            if not text:
                return
            streamed.append(text)
            if receipt_run:
                return  # 本批仅物化服务端已确认的摘要。
            if writer is not None:
                await writer.delta(text)
            elif message_id is not None:
                await self.client.chunk(message_id, text)

        async def on_progress(message: str) -> None:
            if writer is not None:
                await writer.progress(message)

        async def on_thinking(text: str) -> None:
            # 思考增量只在对话轮落消息块；唤醒轮（无 writer）不展示
            if writer is not None:
                await writer.thinking(text)

        async def on_thinking_delta(text: str) -> None:
            # ACP 的 agent_thought_chunk 是逐字增量；对话轮直传 delta，唤醒轮不展示
            if writer is not None:
                await writer.thinking_delta(text)

        async def on_block(block: dict) -> None:
            # MCP 工具结果映射的结构化卡片（trade / quote）
            if writer is not None:
                await writer.block(block)

        async def on_tool_call(payload: dict[str, Any]) -> None:
            nonlocal wake_done_seen, noop_declared
            name = str(payload.get("name") or "")
            # MCP 工具名形如 `mcp__<server>__wake_done`（见 acp/transport._mcp_ref）
            if name.endswith("wake_done"):
                wake_done_seen = True
                # 工具入参（ACP rawInput）：outcome=noop 是本轮静默的判据之一，不靠正文长度去猜——
                # agent 每轮 noop 都可能写一段「为什么不说」。注意 claude-agent-acp 在
                # `status=pending` 的 tool_call 上 rawInput 是空的，这里在真实链路上常拿不到值；
                # 主判据是 `on_tool_result` 读 wake_done 返回体的 `fact.outcome`，两条路任一命中即静默。
                args = payload.get("input")
                if isinstance(args, Mapping) and (str(args.get("outcome") or "").strip() == "noop"):
                    noop_declared = True
            if writer is not None:
                await writer.tool_call(payload)

        async def on_tool_result(payload: dict[str, Any]) -> None:
            nonlocal noop_declared
            # 主判据：wake_done 的**返回体**里 `fact.run_closed` + `fact.outcome`。
            # claude-agent-acp 在 `status=pending` 的 tool_call 上给的是空 rawInput（参数还没透传），
            # 所以 `on_tool_call` 里读 `input.outcome` 在真实链路上拿不到值；返回体则带着
            # `CompleteWake` 落库后的权威结果，且赶到进程退出之前。
            if not noop_declared and wake_outcome_of_result(payload) == "noop":
                noop_declared = True
            if writer is not None:
                await writer.tool_result(payload)

        async def on_usage_event(payload: dict[str, Any]) -> None:
            if writer is not None:
                await writer.usage(payload)

        # 进程被要求停止（SIGTERM / SIGINT / 控制台关闭）：`stop()` 只置 `_stop`，
        # 不会碰正在跑的 CLI——不在这里翻成「掐断本轮」的话，退出会一直等到这一轮
        # 跑满档位上限，系统等不及就整棵树 kill 掉，已经流出的正文只剩事件流里的
        # 半截、落不成消息（2026-11-30 10:13 两条对话轮的事故）。
        stop_requested = False

        async def cancel_requested() -> bool:
            nonlocal stop_requested
            if self._stop.is_set():
                stop_requested = True
                return True
            # 用户点「中断」→ 平台写 cancel 事件 → 这里轮询到就杀进程树
            return bool(batch_id) and await self.client.turn_cancel_requested(batch_id)

        async def on_usage(usage: TokenUsage) -> None:
            # 心跳进度（item 111 / S3）：只增不减，CLI 偶发重报旧累计量时别把进度打回去
            if run_id is not None:
                self._active_tokens[run_id] = max(self._active_tokens.get(run_id, 0), usage.total)

        async def on_transport_event(event: TurnEvent) -> None:
            """传输边界事件 → turn 事件/内存状态。这里只做分派，不含传输判断。"""
            payload = event.payload
            if event.kind == EVENT_TEXT:
                await on_turn_text(str(payload.get("text") or ""))
            elif event.kind == EVENT_PROGRESS:
                await on_progress(str(payload.get("message") or ""))
            elif event.kind == EVENT_THINKING:
                await on_thinking(str(payload.get("text") or ""))
            elif event.kind == EVENT_THINKING_DELTA:
                await on_thinking_delta(str(payload.get("text") or ""))
            elif event.kind == EVENT_BLOCK:
                await on_block(payload.get("block") or {})
            elif event.kind == EVENT_TOOL_CALL:
                await on_tool_call(payload.get("payload") or {})
            elif event.kind == EVENT_TOOL_RESULT:
                await on_tool_result(payload.get("payload") or {})
            elif event.kind == EVENT_USAGE:
                await on_usage_event(payload.get("payload") or {})
            elif event.kind == EVENT_TOKEN_USAGE:
                usage = payload.get("usage")
                if isinstance(usage, TokenUsage):
                    await on_usage(usage)

        # 统一判定：服务端快照给出会话决定时直接采用（保证交接原因 ≡ 实际重建判断）；
        # 本地组装路径用同一个 `session_reuse_decision` 计算。
        server_decision = snapshot.get("session_decision") if isinstance(snapshot, dict) else None
        server_decision = server_decision if isinstance(server_decision, dict) else {}
        try:
            server_rotate_protocol = (
                int(snapshot.get("rotate_protocol") or 1) if isinstance(snapshot, dict) else 1
            )
        except (TypeError, ValueError):
            server_rotate_protocol = 1
        outstanding_rotate_at = 0.0
        outstanding_rotate_id = ""
        if server_rotate_protocol >= 2 and server_decision:
            try:
                outstanding_rotate_at = max(
                    0.0, float(server_decision.get("rotate_requested_at") or 0.0)
                )
            except (TypeError, ValueError):
                outstanding_rotate_at = 0.0
            outstanding_rotate_id = str(server_decision.get("rotate_request_id") or "")[:16]
        record = candidate if use_acp else None
        acp_record_raw = candidate_raw if use_acp else ""
        model_reset_values: dict[str, str | bool] | None = None
        if use_acp:
            acp_workdir_changed = bool(record and record.workdir != acp_workdir)
            model_checked = False
            if server_decision:
                decision_reason = str(server_decision.get("reason") or "")
                decision_rotate = str(server_decision.get("rotate_reason") or "")
                model_checked = bool(server_decision.get("model_checked"))
                raw_reset = server_decision.get("model_reset")
                if model_checked and isinstance(raw_reset, Mapping):
                    model_reset_values = {
                        str(k): v for k, v in raw_reset.items() if isinstance(v, (str, bool))
                    } or None
            else:
                decision_reason, decision_rotate = session_reuse_decision(
                    record,
                    rebuild_key=rebuild_key,
                    workdir=acp_workdir,
                    now=time.time(),
                    policy=session_policy,
                    allow_rotate=True,
                )
            if not model_checked and record is not None:
                # 旧服务端（快照没带 model_checked）或本地路径：执行端自己兜底。
                # 清除覆盖回到 follow_local 时，ACP 没有 unset，不能静默复用被写过
                # 覆盖的会话——有可信本地默认就显式重置，否则换新会话。
                selected_raw = model_selection.get("selected_value")
                local_rebuild, local_reset = evaluate_model_state(
                    record.session_id,
                    model_state_raw,
                    follow_local=not (isinstance(selected_raw, str) and selected_raw.strip()),
                    model_supported=bool(model_selection.get("supported")),
                    can_reset=True,
                )
                if local_rebuild and not decision_reason:
                    decision_reason = local_rebuild
                elif local_reset and not decision_reason:
                    model_reset_values = local_reset
            acp_reuse_reason = decision_reason
            if decision_reason:
                reset_reason = decision_reason
                if record is not None:
                    reset_record = record
            if decision_reason.startswith("配置需要重建会话"):
                logger.info(
                    "ACP 会话配置变更，本轮换新会话：cli=%s session=%s",
                    cli,
                    record.session_id if record is not None else "-",
                )
                if writer is not None:
                    await writer.progress(f"{decision_reason}，已换新会话")
            if decision_reason in (
                MODEL_STATE_REASON_UNKNOWN,
                MODEL_STATE_REASON_NO_DEFAULT,
                MODEL_STATE_REASON_NO_RESET,
            ):
                logger.info(
                    "ACP 模型覆盖状态需要换新会话：cli=%s session=%s reason=%s",
                    cli,
                    record.session_id if record is not None else "-",
                    decision_reason,
                )
            if decision_rotate and record is not None:
                # 轮次边界：在 `active.run()` 之前归档旧记录；先不盲目清记录，
                # 等本轮成功写回新记录/失败收尾时再覆盖或清空，保留并发到达的新请求。
                rotation = record
                if server_rotate_protocol >= 2 and outstanding_rotate_at > 0:
                    # 新协议：请求元数据在快照里（记录镜像可能放不下）；用它构造
                    # 待消费请求，新会话记录写回不再依赖旧记录的 `ra/rr` 镜像。
                    rotation = replace(
                        record,
                        rotate_requested_at=outstanding_rotate_at,
                        rotate_reason=decision_rotate,
                        rotate_request_id=outstanding_rotate_id or record.rotate_request_id,
                    )
                rotation_reason = decision_rotate
                reset_record = record
                reset_reason = decision_reason or f"会话轮换：{decision_rotate}"
                await archive_rotated_session(
                    self.client,
                    cli,
                    candidate_raw,
                    batch_id=batch_id,
                    line=line,
                    clear=False,
                )
                logger.info(
                    "acp.session rotate session=%s cli=%s reason=%s turns=%s total=%s",
                    record.session_id,
                    cli,
                    decision_rotate,
                    record.turns,
                    record.total_tokens,
                )
                if writer is not None:
                    await writer.progress(f"会话轮换：{decision_rotate}")
            elif not decision_reason and record is not None:
                acp_reuse_id = record.session_id
                acp_reuse_attempted = True
                acp_session_turns = record.turns
                acp_total_tokens = record.total_tokens
                if server_rotate_protocol >= 2:
                    # 新协议：待处理请求在独立意图键里，记录里的旧标记不作数；
                    # 仅保留 rq 幂等记忆随新记录走。
                    acp_rotate_requested_at = 0.0
                    acp_rotate_reason = ""
                    acp_rotate_request_id = record.rotate_request_id
                else:
                    acp_rotate_requested_at = record.rotate_requested_at
                    acp_rotate_reason = record.rotate_reason
                    acp_rotate_request_id = record.rotate_request_id
                last_notes_hash = record.notes_hash
                prior_ended_at = record.ended_at
                prior_system_channel = record.system_channel or (
                    SYSTEM_CHANNEL_ACP_NEW if record.rebuild_key else SYSTEM_CHANNEL_INLINE
                )
        else:
            if resume_id:
                if server_decision:
                    decision_reason = str(server_decision.get("reason") or "")
                else:
                    proxy = SessionRecord(
                        session_id=resume_id,
                        workdir=acp_workdir,
                        ended_at=cli_meta[0] if cli_meta is not None else 0.0,
                        stop_reason="end_turn",
                        turns=cli_meta[1] if cli_meta is not None else 0,
                        total_tokens=0,
                        rebuild_key=stored_key,
                        owner_scope=cli_meta[2] if cli_meta is not None else "",
                    )
                    decision_reason, _ = session_reuse_decision(
                        proxy,
                        rebuild_key=rebuild_key,
                        workdir=acp_workdir,
                        now=time.time(),
                        policy=session_policy,
                        allow_rotate=False,
                    )
                if decision_reason:
                    reset_reason = decision_reason
                    reset_record = SessionRecord(
                        session_id=resume_id,
                        workdir=acp_workdir,
                        ended_at=cli_meta[0] if cli_meta is not None else 0.0,
                        stop_reason="end_turn",
                        turns=cli_meta[1] if cli_meta is not None else 0,
                        rebuild_key=stored_key,
                        owner_scope=cli_meta[2] if cli_meta is not None else "",
                    )
                    logger.info(
                        "CLI 会话本轮换新：cli=%s session=%s reason=%s",
                        cli,
                        resume_id,
                        decision_reason,
                    )
                    if writer is not None:
                        await writer.progress(decision_reason)
                    resume_id = ""
                else:
                    prior_ended_at = cli_meta[0] if cli_meta is not None else 0.0
            elif not session_policy.reuse_enabled:
                reset_reason = "会话复用已关闭（agent 设置或 ARENA_ACP_REUSE=0）"
        # 跨日刷新（本地组装路径）：服务端快照已在 issue_prompt 里加过。
        if prior_ended_at and not reset_reason and not server_prompt:
            refresh = context_refresh_text(prior_ended_at, now=time.time())
            if refresh:
                ctx = replace(ctx, context_refresh=refresh)
        # 交接卡（本地路径）：服务端快照里已随 full prompt 生成；本地路径在这里生成。
        handoff = ""
        previous_for_handoff: SessionRecord | Mapping[str, Any] | None = None
        previous_scope = ""
        if use_acp:
            previous_for_handoff = reset_record or record
            previous_scope = str(getattr(previous_for_handoff, "owner_scope", "") or "")
        elif reset_record is not None or resume_id:
            previous_for_handoff = reset_record or SessionRecord(
                session_id=resume_id,
                workdir=acp_workdir,
                ended_at=cli_meta[0] if cli_meta is not None else 0.0,
                stop_reason="end_turn",
                turns=cli_meta[1] if cli_meta is not None else 0,
                rebuild_key=stored_key,
                owner_scope=cli_meta[2] if cli_meta is not None else "",
            )
            previous_scope = str(getattr(previous_for_handoff, "owner_scope", "") or "")
        if (
            not server_prompt
            and session_policy.handoff_turns > 0
            and previous_for_handoff is not None
            and reset_reason
        ):
            trigger_id = 0
            try:
                trigger_id = int((ctx.event_payload or {}).get("message_id") or 0)
            except (TypeError, ValueError):
                trigger_id = 0
            room_for_handoff = room_context_from_payload(ctx.event_payload)
            room_hint = int(room_for_handoff.room_id) if room_for_handoff is not None else None
            handoff = await rotation_handoff(
                self.client,
                previous_for_handoff,
                reason=reset_reason,
                before_id=trigger_id,
                limit=session_policy.handoff_turns,
                line=line,
                room_id=room_hint,
                current_owner_scope=owner_scope_key(ctx.owner_user_id, line),
                previous_owner_scope=previous_scope,
            )
        # 轮换消费放在本轮真正跑完之后（见下方 `rotation_done`）：先消费再启动，新会话
        # 创建失败/进程重启会把请求永久吞掉，下一轮既不重试也不再换会话。新请求的
        # 并发合并也在写回前做，避免旧记录上的 `ra/rr` 被本轮新记录覆盖。
        attempt = 0
        # 本轮最终走通的静态段通道：由传输层回调写入，重试/降级以最后一次运行为准。
        # 默认 inline = 没注入过（握手前就失败的轮次也保持这个值）。
        resolved_channel = SYSTEM_CHANNEL_INLINE
        while True:
            resumed_command = resume_command(preset, resume_id) if not use_acp else None
            # S3：codex 的 web_search 由 `-c tools.web_search=` 控制，默认 disabled；
            # 打开也只给 cached（live 会绕过 WebFetch 的 SSRF 检查）。
            base_command = resumed_command or preset.command
            if cli == "codex":
                base_command = codex_command(base_command, allow_web=ctx.allow_web)
            command = base_command + extra_args
            # item 227：静态段（你是谁 / 工具 / 收尾）与动态段（现在什么情况 /
            # owner 指令 / 交接）分开攒。能走 system 通道的客户端就别每轮在用户
            # 消息里重念一遍固定内容；探测不到能力的客户端仍发整份 full（字节不变）。
            if snapshot is not None:
                full_prompt = snapshot["full"]["inline"]
                full_dynamic = snapshot["full"]["user"]
                system_text = snapshot["system"]
                resume_prompt = ""
                resume_dynamic = full_dynamic
                if resumed_command or (use_acp and acp_reuse_id):
                    resume_prompt = snapshot["resume"]["inline"]
                    resume_dynamic = snapshot["resume"]["user"]
                full_sections = resume_sections = []
            else:
                full_split = split_prompt(
                    ctx,
                    owner_notes=owner_notes,
                    event_delta=event_delta,
                    handoff=handoff,
                    memory_index=memory_index,
                )
                full_prompt = full_split.full
                full_sections = list(full_split.sections)
                # 复用命中时只补增量（上一轮的会话里已经有全量上下文）；load 失败时
                # transport 会退回 full_prompt，所以这里两份都要备着。
                resume_sections = (
                    build_resume_sections(
                        ctx,
                        owner_notes=owner_notes,
                        event_delta=event_delta,
                        memory_index=memory_index,
                        last_notes_hash=last_notes_hash,
                    )
                    if (resumed_command or (use_acp and acp_reuse_id))
                    else []
                )
                resume_prompt = render(resume_sections) if resume_sections else ""
                # 没有增量（全新会话）时动态段就是全量那份：通道带走的 static 一样
                resume_split = split_sections(resume_sections) if resume_sections else full_split
                system_text = full_split.static
                full_dynamic = full_split.dynamic
                resume_dynamic = resume_split.dynamic
            prompt = resume_prompt or full_prompt
            prompt_name = "prompt.md" if attempt == 0 else f"prompt.retry{attempt}.md"
            (run_dir / prompt_name).write_text(prompt, encoding="utf-8")
            if full_prompt != prompt:
                # 复用失败时 transport 会退回全量 prompt：落到磁盘方便复盘「当时实际发了什么」
                (run_dir / prompt_name.replace(".md", ".full.md")).write_text(
                    full_prompt, encoding="utf-8"
                )
            # 审计上报：写盘之后、spawn 之前。失败只 warning，绝不影响本轮交易
            # （`docs/prompt-management.md` §6.3）。静态段实际走哪条通道要等
            # 传输层探测完才知道（CLI 看 preset 能力位、ACP 看 initialize 广播的
            # sessionCapabilities），所以先快照本轮字段，等回调补 `channel` 再上报
            # （item 227）。
            # 本轮通道的实际值由传输层回调写入这个快照位；每个 attempt 各建一个，
            # 上一次失败 attempt 的通道不会污染这一轮的落库判断。
            channel_state: list[str] = [SYSTEM_CHANNEL_INLINE]
            delivery = (
                {
                    "snapshot_id": snapshot["snapshot_id"],
                    "variant": "resume" if resume_prompt else "full",
                    "attempt": attempt,
                    "transport": active.profile.name,
                    "cli": cli,
                    "listener_version": __version__,
                }
                if snapshot
                else None
            )
            try:
                native_memory = await asyncio.to_thread(probe_native_memory, cli)
            except Exception:  # noqa: BLE001 - 探测是旁路，绝不炸本轮
                logger.warning("native_memory.probe_failed cli=%s", cli)
                native_memory = unknown_native_memory()
            on_system_prompt = self._prompt_reporter(
                channel_state=channel_state,
                delivery=delivery,
                run_id=run_id,
                session_id=session_id,
                batch_id=batch_id,
                attempt=attempt,
                full_prompt=full_prompt,
                full_sections=full_sections,
                resume_prompt=resume_prompt,
                resume_sections=resume_sections,
                ctx=ctx,
                transport=active.profile.name,
                cli=cli,
                session_info={
                    "key": session_reuse.session_key(cli, line) if use_acp else "",
                    # 轮换轮的新会话还没建，prefix 必须是空（不是旧会话的前缀）
                    "prefix": "" if rotation is not None else acp_reuse_id[:8],
                    "reuse_hit": bool(acp_reuse_id),
                    "session_action": (
                        "resumed"
                        if (resume_id or (use_acp and acp_reuse_id))
                        else "new"
                    ),
                    # 能力值等传输层握手后由 SystemPromptState 覆盖；新建/续用以实际回调为准。
                    "resume_supported": None,
                    "resume_method": "",
                    # 原生记忆三态来自适配器只读探测（不按 CLI 名字猜）；见 native_memory_probe.py
                    "native_memory": native_memory,
                    "transport": active.profile.name,
                    "turns": acp_session_turns,
                    "total_tokens": acp_total_tokens,
                    "verdict": acp_reuse_reason,
                    "rotated": rotation is not None,
                    "rotate_reason": rotation_reason,
                    "rotate_requested_at": (
                        rotation.rotate_requested_at if rotation is not None else 0
                    ),
                    "workdir_changed": acp_workdir_changed,
                },
            )
            if writer is not None:
                # CLI 传输保持原文案（command 恒真）；ACP 按「有没有上一轮会话可接」说
                if resumed_command or not use_acp:
                    progress_text = "续用上一轮会话"
                elif acp_reuse_id:
                    progress_text = "复用上一轮会话"
                else:
                    progress_text = "加载上下文"
                await writer.progress(progress_text)
            spawn_at = time.monotonic()
            # 对话轮与唤醒轮同一个超时源（owner 2026-11-30）：平台按角色下发
            # `run_timeout_seconds`，缺省回落 `--run-timeout`。这里不再按 origin 分叉——
            # 之前的 240s 一刀切会让「平台给 900s/3600s」对对话轮失效。
            run_timeout = claim_timeout
            # 软超时（owner 2026-11-30）：非对话轮（行情批 / 定时批 / 规则轮）到点先请求
            # 收尾并产出报告，不是硬杀——一个卡住的长轮会把单轮串行的队列饿死，人类消息
            # 只能干等。对话轮（origin=human）不受影响。软超时必须严格小于硬超时才先触发，
            # 配反了就关掉并说明（别让它静默失效）。
            soft_timeout: float | None = None
            if not ctx.origin.startswith("human"):
                soft_timeout = self.config.non_chat_soft_timeout or None
                if soft_timeout is not None and soft_timeout >= run_timeout:
                    logger.warning(
                        "非对话轮软超时 %.0fs >= 硬超时 %.0fs，已关掉软超时：session=%s",
                        soft_timeout,
                        run_timeout,
                        session_id,
                    )
                    soft_timeout = None
            logger.info(
                "turn.timeout session=%s origin=%s run_timeout=%.0fs source=%s "
                "resume_budget=%d soft_timeout=%s",
                session_id,
                ctx.origin,
                run_timeout,
                claim_source,
                resume_budget,
                f"{soft_timeout:.0f}s" if soft_timeout is not None else "off",
            )
            # 一轮任务交给传输边界：CLI / ACP / 以后的长连接机器人同一个入口。
            # daemon 只准备输入（prompt/命令/预算/会话号）并接收事件，不判断走哪个实现。
            # 权限档位：新服务端把默认 full 折进 `permission_mode`（source=default）；
            # 老服务端空值也按 cli 兜底 full。只有默认请求允许 adapter 未广告 full 时
            # 降级 partial，owner 显式选择未广告即 fail-closed（见 ACP transport）。
            permission_mode, permission_mode_default = (
                resolve_permission_request(cli, ctx.permission_mode, ctx.permission_mode_source)
                if active.profile.is_acp
                else (None, False)
            )
            config_values: dict[str, str] | None = None
            config_reset = False
            selected_model = model_selection.get("selected_value")
            selected_override = (
                selected_model.strip() if isinstance(selected_model, str) else ""
            )
            if use_acp and selected_override:
                config_values = {"model": selected_override}
            elif use_acp and acp_reuse_id and model_reset_values:
                # 清除覆盖回到 follow_local：复用曾被写入覆盖的会话前，必须显式把
                # 本地默认写回去（ACP 没有 unset），由传输层校验 currentValue。
                reset_config = {
                    key: value
                    for key, value in model_reset_values.items()
                    if isinstance(value, str)
                }
                if reset_config:
                    config_values = reset_config
                    config_reset = True
            request = TurnRequest(
                prompt=prompt,
                full_prompt=full_prompt,
                # 静态段与动态段各备一份：传输层支持 system 通道时后者才是用户消息。
                # 重建判据是 `rebuild_key`（配置哈希），不是这段文本的哈希——所以直接用
                # 本轮渲染结果：文案微调不会误触发换会话。
                system_prompt=system_text,
                prompt_dynamic=resume_dynamic,
                full_dynamic=full_dynamic,
                resume_dynamic=resume_dynamic,
                system_mode=prompt_system_mode(),
                on_system_prompt=on_system_prompt,
                command=command,
                cwd=agent_dir,
                env=env,
                timeout=run_timeout,
                soft_timeout=soft_timeout,
                token_limit=run_token_limit,
                session_id=acp_session_id or session_id,
                # 本轮续用的客户端会话号：ACP 交给 `session/load`，CLI 交给 `--resume`。
                # 两条传输各自只读自己那份；它同时是 `run_prompt.context_session_id`
                # 的来源（item 243 S1b）——CLI 的会话号要等进程吐出来才知道，而快照是
                # spawn 前上报的，所以 CLI 的「新开会话」那轮只能是 NULL。
                resume_session_id=acp_reuse_id if use_acp else resume_id,
                resume_error=acp_resume_error if use_acp else "",
                resume_prompt=resume_prompt,
                # ACP 续用只能带用户消息：上一会话若走 inline 通道（静态段从没进过
                # systemPrompt/session 历史），续用轮必须重发全量 prompt，否则角色契约
                # 整段丢失（item 227 的「inline 反复重建」根因）。未知通道按能续用算。
                resume_has_system=prior_system_channel != SYSTEM_CHANNEL_INLINE,
                mcp_servers=(
                    arena_mcp_servers(
                        self.config.base_url,
                        name=mcp_server_name(self.config.agent_id),
                        api_key=self.config.api_key,
                        session_id=session_id,
                    )
                    if use_acp
                    else ()
                ),
                turn_id=batch_id or session_id,
                # ACP 的 permission gate 也要按服务端的本地工具总闸走；CLI 路径用它决定
                # 是否拼 `--disallowedTools`（本字段只在 ACP 传输里被读取）。
                local_tools_allowed=ctx.local_tools_allowed,
                # S3：出网总闸同理由服务端下；ACP 在 permission 回调里按它拒 WebSearch/
                # WebFetch，CLI 路径拼进 `--disallowedTools` / codex 的 `-c`。
                allow_web=ctx.allow_web,
                # 逐 agent 权限档位（provider 原生 mode）：只交给 ACP adapter 校验/应用，
                # 不写 prompt，也不在 CLI 路径生效。
                permission_mode=permission_mode or None,
                permission_mode_default=permission_mode_default,
                config_values=config_values,
                config_reset=config_reset,
            )
            if use_acp and selected_override and model_selection.get("selection_valid") is False:
                # 显式覆盖已失效（本地模型改名/移除）：fail-closed，不静默回退本地默认，
                # 本轮不调用 adapter；错误文案带下一步操作（重选或恢复跟随本地默认）。
                stale_message = invalid_override_message()
                logger.warning(
                    "模型覆盖已失效，本轮不调用 ACP adapter：cli=%s selected=%r",
                    cli,
                    selected_model,
                )
                result = RunResult(
                    exit_code=1,
                    stdout="",
                    stderr=stale_message,
                    duration_s=0.0,
                    error_code=MODEL_OVERRIDE_INVALID_CODE,
                )
            else:
                try:
                    result = await active.run(
                        request,
                        on_transport_event,
                        # 旧链路（没有 turn 事件、直接 append message）也要能被 stop 掐断：
                        # `cancel_requested` 没有 batch 时只认 `_stop`，不会误伤用户取消。
                        cancel_check=cancel_requested,
                    )
                except asyncio.CancelledError:
                    # 任务被取消（Windows 没有信号处理器：Ctrl+C 走 KeyboardInterrupt，
                    # `asyncio.run` 取消主任务；关闭控制台同理）。等不到 RunResult，但
                    # 已经流出的正文在 `streamed` 里——按 partial 收尾后再把取消抛出去，
                    # 否则这一轮在消息侧什么都没有。
                    await self._finalize_stopped_turn(
                        writer=writer,
                        streamed=streamed,
                        receipt_run=receipt_run,
                        session_id=session_id,
                        run_id=run_id,
                    )
                    raise
            if (
                use_acp
                and config_reset
                and not result.prompt_started
                and result.error_code == MODEL_RESET_FAILED_CODE
                and attempt == 0
            ):
                # 在线重置回本地默认被拒/没生效：绝不复用被覆盖的旧会话，明确换新会话
                # 重跑本轮，让本地配置直接生效；新会话也失败时保持 fail-closed。
                reset_fail_reason = "本地默认模型重置未生效，已换新会话"
                logger.warning(
                    "本地默认模型重置未生效（session=%s）：%s；本轮换新会话",
                    acp_reuse_id or "-",
                    result.stderr.strip()[-200:] or result.error_code,
                )
                if record is not None:
                    reset_record = record
                reset_reason = reset_fail_reason
                acp_reuse_id = ""
                acp_reuse_attempted = False
                acp_resume_error = ""
                model_reset_values = None
                attempt += 1
                streamed.clear()
                wake_done_seen = False
                noop_declared = False
                if writer is not None:
                    await writer.start()
                    await writer.progress(reset_fail_reason)
                continue
            if use_acp and hasattr(self.client, "report_model_options") and (
                result.config_options_observed
                or result.prompt_started
                or bool(result.session_id)
            ):
                try:
                    await self.client.report_model_options(
                        config_options=result.config_options,
                        observed=result.config_options_observed,
                        transport="acp",
                        cli=cli,
                        source="turn_session",
                        at=time.time(),
                    )
                except Exception as exc:  # noqa: BLE001 - 观测上报失败不影响本轮
                    logger.warning("上报模型选项观测失败：%s", type(exc).__name__)
            if delivery is not None:
                outcome = "completed" if result.ok else "failed"
                if result.cancelled:
                    outcome = "cancelled"
                elif result.timed_out or result.soft_timed_out:
                    # 软收尾成功也记 timeout：投递层的 outcome 只有这几档，
                    # 软/硬的分界由 run_record 的 summary（"软超时 …"）和日志承载。
                    outcome = "timeout"
                elif result.token_cutoff:
                    outcome = "token_cutoff"
                delivery["outcome"] = outcome
                if result.session_id:
                    delivery["context_session_id"] = result.session_id
                try:
                    await self.client.report_delivery(run_id, delivery)
                except (ArenaError, httpx.HTTPError, ValueError) as exc:
                    logger.warning("prompt 投递审计失败 run=%s err=%s", run_id, type(exc).__name__)
            resolved_channel = channel_state[0]
            if use_acp:
                acp_session_id = result.session_id or acp_session_id
                acp_session_reused = result.session_reused
            # auto 模式：ACP 起不来（adapter 崩了 / 没登录 / 协议对不上）就**本轮降级 cli**，
            # 装了 adapter 却跑不通时至少这一轮对话不丢；显式 --transport acp 不降级（上面已落错）。
            # 是否该降级由边界判定，daemon 只切换实现并重跑本轮。
            fallback = selection.fallback_after_failure(active, result)
            if fallback is not None:
                attempt += 1
                active, hint = fallback
                logger.warning(
                    "ACP 起不来（%s），本轮降级 cli：%s",
                    result.error_code,
                    result.stderr.strip()[-200:] or result.error_code,
                )
                use_acp = active.profile.is_acp
                streamed.clear()
                wake_done_seen = False
                noop_declared = False
                if writer is not None:
                    writer.use_cli_transport()
                    await writer.start()  # reset：覆盖刚才 ACP 流出去的半截内容
                    await writer.progress(f"ACP 起不来（{hint}），本轮已降级 cli 继续")
                continue
            # 用户中断/超时不是「会话过期」，别重跑（重跑会立刻又被杀，白烧一次）
            if (
                resumed_command
                and attempt == 0
                and not result.cancelled
                and not result.timed_out
                # 撞了 token 上限是预算判定，不是会话过期：重跑只会再烧一遍
                and not result.token_cutoff
                and (not result.ok or not result.stdout.strip())
            ):
                # 会话过期/换机：清掉会话号，退回全量 prompt 再跑一次
                logger.warning(
                    "续用会话失败（exit=%s），清掉会话号重跑：%s",
                    result.exit_code,
                    result.stderr.strip()[-200:],
                )
                await self.client.set_cli_session(session_reuse.cli_session_key(cli, line), "")
                resume_id = ""
                attempt = 1
                streamed.clear()
                wake_done_seen = False
                noop_declared = False
                if writer is not None:
                    await writer.start()  # reset：覆盖刚才流出去的半截内容
                continue
            # 超时续跑（item 111 / S3）：深度研究 20 分钟被 900s 腰斩是配置问题，不是
            # 任务失败。**对话轮与唤醒轮同一套**（owner 2026-11-30）——对话轮超时也先
            # 接着断点续跑，而不是按 origin 直接判死。续跑的前提是**有 CLI 会话号**——
            # 没有会话号等于从头再来，那不算续跑，反而白烧一遍。`resume_budget` 已按
            # 角色档位与历史断点封顶（最多 1 次）；用户取消（cancelled）不在此列：
            # cancel 必须即时生效，不能被续跑吞掉。
            if (
                result.timed_out
                and not result.cancelled
                and preset.resume
                # 续跑靠的是 CLI 会话号，ACP 没有这条路径（adapter 进程已死）
                and not use_acp
                and result.session_id
                and resumes_used < resume_budget
            ):
                resumes_used += 1
                write_checkpoint(
                    run_dir,
                    session_id=result.session_id,
                    cli=cli,
                    resumes=resumes_used,
                    tokens=result.token_usage.total,
                    run_timeout_seconds=run_timeout,
                    checkpoint_required=checkpoint_required,
                    tail=parseable_output("".join(streamed) or result.stdout)[-2000:],
                )
                logger.warning(
                    "CLI 超时（%.0fs，来源=%s），%s：带断点续跑第 %d 次 session=%s",
                    run_timeout,
                    claim_source,
                    "对话轮" if ctx.origin.startswith("human") else "唤醒轮",
                    resumes_used,
                    session_id,
                )
                if writer is not None:
                    await writer.progress(
                        f"上一段跑满 {run_timeout:.0f}s 超时，接着断点继续（{resumes_used}/{resume_budget}）"
                    )
                # 不清 streamed：续跑的输出接着拼在已经流出去的内容后面，用户不用重读
                resume_id = result.session_id
                attempt += 1
                continue
            break

        # 软超时（非对话轮）：到点请求收尾而不是硬杀。日志一条带 run_id / 已跑秒数 /
        # 收尾是否成功，排障时一眼区分「软收尾」与上面的「硬超时」。
        if result.soft_timed_out:
            logger.warning(
                "turn.soft_timeout 收尾 session=%s run=%s origin=%s elapsed=%.1fs "
                "soft=%.0fs wrapup=%s",
                session_id,
                run_id,
                ctx.origin,
                result.duration_s,
                soft_timeout or 0.0,
                "失败→硬杀" if result.soft_wrapup_failed else "成功",
            )

        # 超时且这一轮不会再续：和上面的「续跑」成对，日志能直接看出是续跑还是终止，
        # 以及本轮用的超时值/来源（排障不用再翻认领回执）
        if result.timed_out and not result.cancelled:
            logger.warning(
                "CLI 超时（%.0fs，来源=%s）：%s终止，不再续跑（已续 %d/%d 次，session=%s acp=%s）",
                run_timeout,
                claim_source,
                "对话轮" if ctx.origin.startswith("human") else "唤醒轮",
                resumes_used,
                claim_resumes,
                session_id,
                use_acp,
            )

        # CLI 会话号：中断的不值得续用（下次还是新的一轮）
        if result.session_id and not result.cancelled and not use_acp:
            await self.client.set_cli_session(
                session_reuse.cli_session_key(cli, line),
                result.session_id,
                batch_id=batch_id,
            )
            # 记下本轮 system 段指纹：下一轮指纹一致才续用。
            # 只有本轮真走了 `--append-system-prompt`（cli_flag）才记——inline 轮
            # （codex 没有 system 提示词入口、claude 静态段超长或被关掉）从没注入过，
            # 记了会让下一轮误判「可续用」；而续用只发增量 prompt（不含静态段），
            # agent 会整轮丢角色契约（item 227 追加）。
            await self.client.set_cli_session(
                cli_rebuild_key(cli, line),
                rebuild_key if resolved_channel == SYSTEM_CHANNEL_CLI_FLAG else "",
            )
            # 结束时间 / 归属摘要：下一轮按同一份策略判 daily/idle，交接卡用它确认
            # 「这条旧会话能不能给当前 owner 看」。CLI 没有轮次计数，turns 记 0。
            await self.client.set_cli_session(
                cli_meta_key(cli, line),
                encode_cli_meta(
                    ended_at=time.time(),
                    turns=0,
                    owner_scope=owner_scope_key(ctx.owner_user_id, line),
                ),
            )
        # 轮换请求只在新会话**真正跑起来**之后消费：新会话创建失败/启动即崩
        # （result.session_id 为空）时保留旧记录的 `ra/rr`，下一轮仍会重试，
        # 不会被一次失败静默吞掉。消费后再读一次旧记录，把本轮运行期间并发到达的
        # 更新请求带到新记录上，避免写回时覆盖掉它（服务端 CAS 已保证消费旧请求
        # 不会清掉新请求，这里负责不把新请求随旧记录一起丢掉）。
        rotation_done = bool(rotation is not None and result.ok and result.session_id)
        pending_rotate: SessionRecord | None = None
        # 轮换消费成功后服务端记录已经变成 current_raw；写回新会话必须以它为
        # CAS 期望值，否则会把消费结果当成并发冲突，重试也永远不收敛。
        rotation_expected_raw: str | None = None
        # 新协议已兑现请求号：写进新记录 `rq` 作幂等/已应用记忆（即使消费回执丢
        # 失，下一轮服务端据此识别已执行并惰性退役意图，不会重复换会话）。
        completed_rotate_id = ""
        rotation_request_at = 0.0
        rotation_request_id = ""
        if rotation_done and rotation is not None:
            rotation_request_at = rotation.rotate_requested_at
            rotation_request_id = rotation.rotate_request_id
            if server_rotate_protocol >= 2 and outstanding_rotate_at > 0:
                rotation_request_at = outstanding_rotate_at
                rotation_request_id = outstanding_rotate_id or rotation_request_id
            if server_rotate_protocol >= 2:
                completed_rotate_id = rotation_request_id
        elif (
            server_rotate_protocol >= 2
            and outstanding_rotate_at > 0
            and rotation is None
            and result.ok
            and result.session_id
            and not result.session_reused
        ):
            # 本轮因配置/策略强制新开会话（非显式轮换）：待处理轮换请求已被新的
            # 会话边界兑现，同样消费并记下请求号，避免下一轮重复轮换。
            rotation_request_at = outstanding_rotate_at
            rotation_request_id = outstanding_rotate_id
            completed_rotate_id = rotation_request_id
        if rotation_request_at > 0 and (server_rotate_protocol >= 2 or rotation_request_id):
            try:
                consumed = await self.client.consume_session_rotate(
                    request_id=rotation_request_id,
                    requested_at=rotation_request_at,
                    line=line,
                )
            except Exception:
                # 请求已兑现但回执没送到：新协议靠新记录 `rq` 记忆让下一轮快照识别
                # 已应用并惰性退役意图；旧协议把请求带进新记录，下一轮再消费一次。
                logger.warning(
                    "acp.session rotate_consume_failed request=%s，下一轮重试",
                    rotation_request_id,
                    exc_info=True,
                )
                if server_rotate_protocol < 2:
                    pending_rotate = rotation
            else:
                logger.info(
                    "acp.session rotate_consume request=%s consumed=%s",
                    rotation_request_id,
                    bool(consumed.get("consumed")),
                )
                current_raw = await self.client.cli_session(session_reuse.session_key(cli, line))
                rotation_expected_raw = current_raw
                current = decode_record(current_raw)
                if (
                    current is not None
                    and current.rotate_requested_at > 0
                    and (
                        current.rotate_request_id != rotation_request_id
                        or abs(current.rotate_requested_at - rotation_request_at) > 0.001
                    )
                ):
                    pending_rotate = current
        if use_acp:
            # ACP 会话号落库（`acp:<cli>` 键），下一轮先试 session/load。只有「正常说完」
            # 的会话才值得续：失败/取消/超时/撞 token 上限留下的都是半截会话，续上只会
            # 让模型接着一段没结论的历史跑，不如新开。
            reusable = (
                result.ok
                and bool(result.session_id)
                and not result.token_cutoff
                and not result.error_code
                and result.stop_reason in REUSABLE_STOP_REASONS
            )
            if reusable:
                desired = SessionRecord(
                    session_id=result.session_id,
                    workdir=acp_workdir,
                    ended_at=time.time(),
                    stop_reason=result.stop_reason,
                    # 真复用了才把上一轮计数接上；load 失败新开的会话从 1 重新数
                    turns=(acp_session_turns if result.session_reused else 0) + 1,
                    # 上下文占用 = 最近一轮；累计吞吐 = 每轮 total 相加（含缓存输入）
                    context_tokens=result.token_usage.total,
                    total_tokens=(acp_total_tokens if result.session_reused else 0)
                    + result.token_usage.total,
                    # 轮换标记跟着会话走；新开会话（load 失败/未复用）不继承。新协议
                    # 的待处理请求在独立意图键，记录里只留已兑现请求号 `rq` 作记忆。
                    rotate_requested_at=(
                        pending_rotate.rotate_requested_at
                        if pending_rotate is not None
                        else (
                            acp_rotate_requested_at
                            if server_rotate_protocol < 2 and result.session_reused
                            else 0.0
                        )
                    ),
                    rotate_reason=(
                        pending_rotate.rotate_reason
                        if pending_rotate is not None
                        else (
                            acp_rotate_reason
                            if server_rotate_protocol < 2 and result.session_reused
                            else ""
                        )
                    ),
                    # 请求号只跟着尚有未消费请求的会话走：本轮已消费的 rq 不带进
                    # 新记录（服务端保留 rq 做幂等回执）；并发到达的新请求要带过去，
                    # 下一轮由它触发换会话。新协议用已完成请求号作「已应用」记忆。
                    rotate_request_id=(
                        pending_rotate.rotate_request_id
                        if pending_rotate is not None
                        else (
                            completed_rotate_id
                            or (acp_rotate_request_id if result.session_reused else "")
                        )
                    ),
                    # 本轮静态段实际走通的通道：下一轮续用时据此决定是否必须
                    # 重发全量 prompt（inline 会话没把静态段写进 provider 历史）。
                    system_channel=resolved_channel,
                    # system 段指纹跟着会话走：下一轮拿它判断能不能复用。
                    # inline 轮也必须记：静态段虽没进 provider 历史，但会话本身
                    # 仍可续（下一轮 `prior_system_channel=inline` 会重发全量
                    # prompt）。记空会让每一轮都被判成「配置变了」而反复重建，
                    # 正好是本片要修的降级抖动；硬配置是否变仍由这个指纹判。
                    rebuild_key=rebuild_key,
                    # 笔记哈希（item 273-S3）：下一轮笔记没变就省略 owner_notes 段。
                    notes_hash=notes_hash,
                    # 归属摘要（owner + 会话线）：交接卡跨 owner/房间时不复制旧对话。
                    owner_scope=owner_scope_key(ctx.owner_user_id, line),
                )
                # 写回也用 CAS：从「读记录」到「写新记录」之间可能又来了
                # `session_rotate`。无条件覆盖会把它丢掉，于是用户看到「已登记」
                # 但下一轮根本没换。CAS 失败就重读，把新的待处理请求并进 desired
                # 再试；连续冲突只记日志，绝不盲写。
                expected_raw = (
                    rotation_expected_raw if rotation_expected_raw is not None else acp_record_raw
                )
                key = session_reuse.session_key(cli, line)
                for _attempt in range(4):
                    written = await self.client.set_cli_session_cas(
                        key,
                        encode_record(desired),
                        expected=expected_raw,
                        batch_id=batch_id,
                    )
                    if written:
                        break
                    latest_raw = await self.client.cli_session(key)
                    latest = decode_record(latest_raw)
                    if latest is not None and latest.rotate_requested_at > 0:
                        newer = latest.rotate_requested_at > (
                            desired.rotate_requested_at + 0.001
                        ) or (
                            abs(latest.rotate_requested_at - desired.rotate_requested_at) <= 0.001
                            and latest.rotate_request_id != desired.rotate_request_id
                        )
                        if newer:
                            desired = replace(
                                desired,
                                rotate_requested_at=latest.rotate_requested_at,
                                rotate_reason=latest.rotate_reason,
                                rotate_request_id=latest.rotate_request_id,
                            )
                    expected_raw = latest_raw
                else:
                    logger.warning(
                        "acp.session writeback_cas_failed cli=%s line=%s session=%s，"
                        "保留服务端记录，下一轮重读",
                        cli,
                        line or "-",
                        result.session_id,
                    )
            else:
                if result.error_code in ACP_SESSION_UNRECOVERABLE_CODES:
                    # provider 明确回「会话不存在/不可恢复」：映射已失效，清掉；下一轮
                    # 才允许 session/new。quota/限流/认证/超时/崩溃等通用错误不是
                    # 「会话没了」的证据，绝不在这里清记录或提前新建。
                    logger.warning(
                        "ACP 会话已被 provider 明确判定不可恢复（code=%s session=%s），清除映射",
                        result.error_code,
                        decode_record(acp_record_raw).session_id
                        if decode_record(acp_record_raw)
                        else "-",
                    )
                    await self.client.set_cli_session(session_reuse.session_key(cli, line), "")
                elif result.error_code in ACP_RESUME_FAILURE_CODES and acp_record_raw:
                    # 恢复上一轮会话失败是明确的「本轮失败」：旧记录必须保留，
                    # 下一轮仍按同一 session 显式失败/恢复，绝不悄悄清成新会话。
                    acp_session_retained = True
                    logger.warning(
                        "ACP 会话恢复失败（code=%s session=%s），保留旧记录，不自动新建",
                        result.error_code,
                        decode_record(acp_record_raw).session_id
                        if decode_record(acp_record_raw)
                        else "-",
                    )
                elif rotation is not None and (not rotation_done or pending_rotate is not None):
                    # 新会话没跑成，或轮换回执/并发请求还没落进新记录：保留旧记录
                    # （含未消费的 `ra/rr`），下一轮重试。这里清空会把「换会话」
                    # 请求和可续用的旧会话一起丢掉。
                    logger.warning(
                        "轮换轮未完成（session=%s），保留旧记录待下一轮重试",
                        rotation.session_id,
                    )
                elif acp_record_raw and (
                    not result.ok
                    or result.error_code
                    or result.timed_out
                    or result.soft_timed_out
                    or result.token_cutoff
                ):
                    # quota/限流/认证/超时/崩溃等 provider 失败：旧会话仍可能存在，
                    # 保留映射，下一轮继续按原会话恢复/判断，不因通用错误自动新开。
                    logger.warning(
                        "ACP 轮失败（code=%s session=%s），保留旧会话记录，不自动新建",
                        result.error_code or result_failure_code(result),
                        decode_record(acp_record_raw).session_id
                        if decode_record(acp_record_raw)
                        else "-",
                    )
                else:
                    await self.client.set_cli_session(session_reuse.session_key(cli, line), "")
        # 本轮从 ACP 降级到 cli：这一轮的对话不在 adapter 会话里，旧会话不再连续。
        # 但轮换请求还没兑现，旧记录要留着给下一轮 ACP 重试，不能顺手清掉。
        elif (
            started_acp
            and acp_record_raw
            and (rotation is None or (rotation_done and pending_rotate is None))
        ):
            await self.client.set_cli_session(session_reuse.session_key(cli, line), "")
        # 模型旁路状态（`am:<cli>[:line]`）：绑定会话号摘要 + 新建时的本地默认 +
        # 是否被 Arena 写过覆盖。ACP 没有 unset，清除覆盖后靠它决定重置还是换新会话。
        if use_acp:
            active_model_sid = result.active_session_id or result.session_id
            prior_model_state = decode_model_state(model_state_raw)
            model_defaults: dict[str, str | bool] = {
                key: value
                for key, value in (result.config_defaults or {}).items()
                if isinstance(value, (str, bool))
            }
            if result.ok and result.session_id:
                if result.session_created or (
                    prior_model_state is None
                    or prior_model_state.session_digest != session_digest(result.session_id)
                ):
                    defaults_to_store = model_defaults
                else:
                    defaults_to_store = dict(prior_model_state.defaults)
                model_override = bool(selected_override) and (
                    result.config_override_applied or result.ok
                )
                unchanged = (
                    not result.session_created
                    and prior_model_state is not None
                    and prior_model_state.session_digest == session_digest(result.session_id)
                    and prior_model_state.override_applied == model_override
                    and dict(prior_model_state.defaults) == defaults_to_store
                )
                encoded_state = encode_model_state(
                    result.session_id,
                    defaults=defaults_to_store,
                    override_applied=model_override,
                )
                if encoded_state and not unchanged:
                    await self.client.set_cli_session(model_state_key(cli, line), encoded_state)
            elif result.config_override_applied and active_model_sid:
                # 覆盖 RPC 已经写进该会话但本轮后面失败了：也必须记住「此会话带覆盖」，
                # 否则下一轮 follow_local 会把它误判成干净会话继续沿用旧覆盖。
                if (
                    prior_model_state is not None
                    and prior_model_state.session_digest == session_digest(active_model_sid)
                ):
                    defaults_to_store = dict(prior_model_state.defaults)
                else:
                    defaults_to_store = model_defaults
                encoded_state = encode_model_state(
                    active_model_sid,
                    defaults=defaults_to_store,
                    override_applied=True,
                )
                if encoded_state:
                    await self.client.set_cli_session(model_state_key(cli, line), encoded_state)
        # 最近一次换会话原因（用户端 Agent 详情/Admin 上下文页读它）：只在**确实从一条
        # 旧会话换掉**时上报，避免「复用关闭且本来就没有会话」每轮刷一条噪音。
        if reset_reason and (
            reset_record is not None
            or rotation is not None
            or bool(previous_session)
            or bool(candidate_raw)
        ):
            await self.client.report_session_switch(
                reason=reset_reason,
                mode=session_policy.mode,
                transport=active.profile.name,
                session_id=result.session_id or "",
            )
        # 「跑到档位上限被中止」= partial：对话轮同样适用（owner 2026-11-30）——
        # 已产出的内容要按 partial 落库，不能整段丢弃，也不能笼统记成 failed。
        # 非对话轮软收尾（到点主动请求退出）也是 partial：产出了多少算多少。
        timed_out_partial = (result.timed_out or result.soft_timed_out) and not result.cancelled
        # 进程被要求停止也一样：已产出的内容按 partial 落库、回执记 partial
        # （断点不写——这一轮已经收尾，不会再续跑）。
        partial = timed_out_partial or stop_requested
        # 断点收尾：超时未收工就留断点（重投/续跑从这接着跑）；正常、取消、超预算都清掉
        if timed_out_partial:
            write_checkpoint(
                run_dir,
                session_id=result.session_id or str(checkpoint.get("session_id") or ""),
                cli=cli,
                resumes=resumes_used,
                tokens=result.token_usage.total,
                run_timeout_seconds=run_timeout,
                checkpoint_required=checkpoint_required,
                tail=parseable_output("".join(streamed) or result.stdout)[-2000:],
            )
        else:
            clear_checkpoint(run_dir)
        (run_dir / ("stdout.log" if attempt == 0 else f"stdout.retry{attempt}.log")).write_text(
            result.stdout, encoding="utf-8"
        )
        (run_dir / ("stderr.log" if attempt == 0 else f"stderr.retry{attempt}.log")).write_text(
            result.stderr, encoding="utf-8"
        )
        if result.debug_stderr and result.debug_stderr != result.stderr:
            debug_name = (
                "adapter.stderr.log" if attempt == 0 else f"adapter.stderr.retry{attempt}.log"
            )
            (run_dir / debug_name).write_text(result.debug_stderr, encoding="utf-8")

        timing = {
            "cli": cli,
            "resumed": bool(resumed_command),
            # ACP 跨轮复用命中与否：前端/复盘据此区分「有记忆」和「重灌上下文」
            "acp_session_reused": bool(acp_session_reused),
            "context_ms": round((spawn_at - claimed_at) * 1000),
            "spawn_to_first_delta_ms": (
                round(result.first_output_s * 1000) if result.first_output_s is not None else None
            ),
            "run_ms": round(result.duration_s * 1000),
            "total_ms": round((time.monotonic() - claimed_at) * 1000),
        }
        timing.update(result.usage)

        batch_fact = {}
        # 本轮根本没跑（上游 403/认证失败、CLI 不存在）与「跑了但没交回执」必须分开：
        # 前者按未执行收尾（wake 回队列、不消耗尝试额度），后者才走 FailWake。
        # 2026-11-30 的 16 个秒败 run 就是把前者当成后者烧完了重试额度（item 318）。
        unexecuted_reason = unexecuted_upstream_reason(result, streamed)
        if receipt_run:
            try:
                if unexecuted_reason:
                    # 不传 run_id = 不 finish_attempt：服务端知道这轮没执行
                    batch_fact = await self.client.done(
                        session_id=session_id,
                        outcome="blocked",
                        summary=f"上游拒绝：{unexecuted_reason}；本轮未执行",
                        token_used=0,
                        usage=result.token_usage.wire(),
                        attempt_executed=False,
                    )
                else:
                    receipt_failed = (
                        not result.ok or bool(result.token_cutoff) or bool(result.error_code)
                    )
                    receipt_code = result_failure_code(result) if receipt_failed else ""
                    batch_fact = await self.client.done(
                        session_id=session_id,
                        run_id=receipt_run,
                        outcome="blocked" if receipt_failed else "partial",
                        # 真的跑了却没交回执：把这一轮的收尾原因原样报上去，服务端把它
                        # 落成 failure_reason，别只留一句「缺少逐事件回执」。
                        summary=(
                            ""
                            if result.ok
                            else public_failure_text(result.summary(limit=400), "本轮执行失败")
                        ),
                        token_used=result.token_usage.total,
                        usage=result.token_usage.wire(),
                        failed=receipt_failed,
                        failure_code=receipt_code,
                        # prompt 已提交后缺回执不能自动重投（会重复 prompt）。
                        prompt_submitted=bool(result.prompt_started),
                    )
            except Exception:
                logger.exception("未取得批次最终回执：%s", session_id)
        failed_output = False
        turn_failed = False
        failure_code_turn = ""
        if receipt_run and (
            not result.ok or bool(result.token_cutoff) or bool(result.error_code)
        ):
            turn_failed = True
            failure_code_turn = result_failure_code(result)
        if receipt_run and writer is not None:
            if batch_fact.get("run_expired"):
                # 这一轮的 run 已被平台换掉（超时代关后重新认领）：回执按过期丢弃，
                # 结果不能再写进对话——对话里正在跑的是新一轮，替它发言就是错话。
                logger.info("本轮回执已过期，结果丢弃：%s", session_id)
            elif batch_fact.get("untried"):
                failure_code_turn = "unexecuted"
                await writer.error(
                    f"本轮未执行：{public_failure_text(unexecuted_reason, '上游未执行')}",
                    **failure_meta(failure_code_turn, result),
                    timing=timing,
                )
                failed_output = True
                turn_failed = True
            elif batch_fact.get("run_closed"):
                if batch_fact.get("failed") or turn_failed:
                    failure_code_turn = str(batch_fact.get("failure_code") or failure_code_turn or "uncertain")
                    await writer.error(
                        public_failure_text(
                            str(
                                batch_fact.get("public_summary")
                                or batch_fact.get("summary")
                                or result.summary(limit=400)
                            ),
                            "provider 未返回可用结果",
                        ),
                        **failure_meta(failure_code_turn, result),
                        timing=timing,
                    )
                    failed_output = True
                    turn_failed = True
                else:
                    await writer.done(batch_fact.get("public_summary") or "", timing=timing)
            else:
                failure_code_turn = "uncertain"
                await writer.error(
                    "本轮未完整确认。可在投递记录查看逐项结果。",
                    **failure_meta(failure_code_turn, result),
                    timing=timing,
                )
                failed_output = True
                turn_failed = True
        elif writer is not None:
            # 只认 parser 产出的正文或 stdout 里人能读的行；解析器一条都没有、stdout 又全是
            # stream-json 行时**不兜底**——那一轮就是失败，让前端显示原因，而不是把 JSON
            # 当成 agent 的回复物化进气泡。
            text = "".join(streamed).strip()
            if not text:
                # stdout 兜底同样过一遍公告剥离：CLI 只吐公告时不能把它当正文
                text, banner_notices = strip_cli_banners(parseable_output(result.stdout))
                text = text.strip()
                for notice in banner_notices:
                    await writer.progress(notice)
            if result.cancelled and stop_requested:
                # 进程被要求停止（SIGTERM / Ctrl+C / 控制台关闭）：和超时同一套语义——
                # 已产出的正文按 `done(partial=True)` 落库，服务端物化气泡并打
                # `meta.partial`。不能沿用下面「用户取消」的 error（无已产出正文，
                # 会物化成一条失败记录），这一轮的正文就只剩事件流里没人看得到的一段。
                extra = {
                    "exit_code": result.exit_code,
                    "stopped": True,
                    "duration_s": round(result.duration_s, 1),
                    "timing": timing,
                }
                if text:
                    logger.info(
                        "turn.partial session=%s origin=%s chars=%d listener 停止，已产出部分按 partial 落库",
                        session_id,
                        ctx.origin,
                        len(text),
                    )
                    await writer.done(text, partial=True, **extra)
                else:
                    # 一句正文都没有：不写空 partial（写了会把重投挡掉，用户拿到一条
                    # 空回复更糟）。落 error 说明是进程停止，而不是编个超时。
                    failure_code_turn = "listener_stopped"
                    await writer.error(
                        "listener 停止（本轮还没有产出）",
                        **failure_meta(failure_code_turn, result),
                        **extra,
                    )
                    failed_output = True
                    turn_failed = True
            elif result.cancelled:
                # 用户主动中断：已流出的半截内容保留（前端标「已中断」可重试）
                failure_code_turn = "cancelled"
                await writer.error(
                    "已中断（用户取消）",
                    **failure_meta(failure_code_turn, result),
                    cancelled=True,
                    exit_code=result.exit_code,
                    duration_s=round(result.duration_s, 1),
                    timing=timing,
                )
                failed_output = True
                turn_failed = True
            elif result.timed_out or (result.soft_timed_out and not result.soft_wrapup_failed):
                # 超时不能再用 error 把已产出的内容整段丢掉（owner 2026-11-30）：只要这一轮
                # 吐过正文，就按 `done` + partial 落库——服务端照常物化气泡（meta 带
                # `partial`/`timed_out` 标记），刷新/换端还能看到已经跑出来的部分。
                # 一条正文都没有（真挂住）才落 error 报超时，前端给重试。
                # 非对话轮软收尾（到点主动请求退出、进程正常退出）走同一套：对用户而言
                # 仍是「超时被收尾」，已产出正文同样要按 partial 落库。
                extra = {
                    "exit_code": result.exit_code,
                    "timed_out": True,
                    "partial": True,
                    "checkpoint": timed_out_partial,
                    "duration_s": round(result.duration_s, 1),
                    "timing": timing,
                }
                if text:
                    logger.info(
                        "turn.partial session=%s origin=%s chars=%d 超时中断，已产出部分按 partial 落库",
                        session_id,
                        ctx.origin,
                        len(text),
                    )
                    await writer.done(text, **extra)
                else:
                    # 续过跑就说明是「跑不完」而不是「卡死」，如实写出来
                    label = (
                        f"本轮软超时（{soft_timeout or 0:.0f}s 无产出）"
                        if result.soft_timed_out
                        else f"CLI 超时（{run_timeout:.0f}s 无输出）"
                    )
                    failure_code_turn = "soft_timeout" if result.soft_timed_out else "timeout"
                    await writer.error(
                        f"{label}，已中止本轮"
                        + (f"（已续跑 {resumes_used} 次）" if resumes_used else ""),
                        **failure_meta(failure_code_turn, result),
                        **extra,
                    )
                    failed_output = True
                    turn_failed = True
            elif result.token_cutoff:
                # 撞到单 run 上限被自己掐断：半截内容保留，前端显示可继续
                failure_code_turn = "token_cutoff"
                await writer.error(
                    f"本轮 token 用量超过单次上限（{run_token_limit or 0}），已中止",
                    **failure_meta(failure_code_turn, result),
                    exit_code=result.exit_code,
                    token_cutoff=True,
                    duration_s=round(result.duration_s, 1),
                    timing=timing,
                )
                failed_output = True
                turn_failed = True
            elif result.error_code and (use_acp or transport_error):
                # ACP 传输层失败（adapter 缺失 / 认证 / 协议 / quota）：分类进事件
                # payload，前端据此提示「去登录」「额度不足」或「重试」，而不是笼统一句失败。
                failed_output = True
                failure_code_turn = result.error_code
                turn_failed = True
                await writer.error(
                    public_failure_text(
                        parseable_output(result.stderr), "ACP adapter 失败，见本机日志"
                    ),
                    **failure_meta(
                        failure_code_turn,
                        result,
                        retryable=result.error_code in ("rate_limit", "timeout", "crash"),
                    ),
                    exit_code=result.exit_code,
                    duration_s=round(result.duration_s, 1),
                    timing=timing,
                )
            elif text and result.ok and (not noop_declared or ctx.origin.startswith("human:")):
                # 只有 CLI 真跑成功才把正文当 agent 回复；非 0 退出的 stdout 可能是
                # 上游网关的报错（如 403 IP 白名单），物化进气泡会被误认成 agent 说的话
                turn_extra: dict[str, Any] = {}
                merged_batch_ids = ctx.event_payload.get("merged_batch_ids")
                if merged_batch_ids:
                    turn_extra["merged_batch_ids"] = list(merged_batch_ids)
                if use_acp and result.stop_reason:
                    turn_extra["stop_reason"] = result.stop_reason
                await writer.done(
                    text,
                    exit_code=result.exit_code,
                    timed_out=result.timed_out,
                    duration_s=round(result.duration_s, 1),
                    timing=timing,
                    **turn_extra,
                )
                # 群聊轮（payload 带 room_id）：服务端已按 batch_id 把回复物化进房间，
                # 这里再回灌一次只是兜底（同 dedupe_key 幂等；服务端旧版本时也有用）
                room_id = ctx.event_payload.get("room_id")
                if room_id:
                    await self.client.room_reply(int(room_id), text, batch_id=batch_id or None)
            elif (
                result.ok
                and (noop_declared or wake_done_seen)
                and not ctx.origin.startswith("human:")
            ):
                # 空转（noop）：agent 自己说了「这轮不说话」。即使它顺手写了正文
                # （解释为什么不说），也不物化——控制台不该为「没有结论」留一条消息。
                # 「看过但决定不说」不是失败：不报红，只留一行日志。
                # 正文已经以 delta 流给前端了，终态前补一条 reset 把它清掉，否则
                # 页面上会挂着一段「为什么不说」的解释，直到轮次退订。
                await writer.start()
                logger.info(
                    "turn.noop session=%s cli=%s declared=%s 有正文也静默",
                    session_id,
                    cli,
                    noop_declared,
                )
            else:
                failed_output = True
                turn_failed = True
                failure_code_turn = result.error_code or "no_output"
                # 失败原因：CLI 的报错不一定走 stderr（403 这类网关错误打在 stdout），
                # 两边都看，取非空的那个，别把真实原因丢成「没有产出」；先脱敏再截断。
                reason = public_failure_text(
                    parseable_output(result.stderr) or parseable_output(result.stdout),
                    f"agent 没有产出可解析的输出，见本机日志（退出码 {result.exit_code}）",
                )
                await writer.error(
                    reason,
                    **failure_meta(
                        failure_code_turn,
                        result,
                        retryable=result.error_code in ("rate_limit", "timeout", "crash"),
                    ),
                    exit_code=result.exit_code,
                    timed_out=result.timed_out,
                    duration_s=round(result.duration_s, 1),
                    timing=timing,
                )
        else:
            if message_id is not None:
                await self.client.finish_message(message_id)
            plain = parseable_output(result.stdout)
            if not streamed and plain and result.ok:
                # 没流式（比如 CLI 不逐行输出）：退回一次性发送（同样不许发原始 JSON）
                await self.client.say(plain)
            if not result.ok:
                # 旧链路没有 error 通道（占位消息上面已收尾），但失败不能静默：
                # 非 0 退出的 stdout 可能是 CLI/网关的报错，绝不能当 agent 回复发出去
                failed_output = True
                logger.warning(
                    "CLI 本轮未成功（exit_code=%s timed_out=%s cancelled=%s），"
                    "输出不作为 agent 回复发送：%s",
                    result.exit_code,
                    result.timed_out,
                    result.cancelled,
                    (parseable_output(result.stderr) or plain)[-300:],
                )

        if started_acp:
            logger.info(
                "acp.session session=%s cli=%s reused=%s reason=%s",
                session_id,
                cli,
                acp_session_reused,
                "复用命中"
                if acp_session_reused
                else (
                    ("复用失败，保留旧记录" if acp_session_retained else "复用失败，已新开")
                    if acp_reuse_attempted
                    else (acp_reuse_reason or "新开会话")
                ),
            )
        logger.info(
            "turn.timing session=%s cli=%s resumed=%s context=%dms first_delta=%sms "
            "run=%dms total=%dms in_tokens=%s out_tokens=%s",
            session_id,
            cli,
            timing["resumed"],
            timing["context_ms"],
            timing["spawn_to_first_delta_ms"],
            timing["run_ms"],
            timing["total_ms"],
            int(timing.get("input_tokens") or 0),
            int(timing.get("output_tokens") or 0),
        )
        logger.info(
            "turn.tokens session=%s cli=%s measured=%s total=%d (in=%d out=%d cache_r=%d "
            "cache_w=%d) cutoff=%s",
            session_id,
            cli,
            result.token_usage.measured,
            result.token_usage.total,
            result.token_usage.input,
            result.token_usage.output,
            result.token_usage.cache_read,
            result.token_usage.cache_write,
            result.token_cutoff,
        )

        if partial:
            # 超时既不是「跑完了」也不是「失败了」：记 `partial`（item 111 / S3），
            # 断点已落盘；平台按角色档位只允许再续 1 次，收尾账目照常上报
            outcome = "partial"
        else:
            outcome = DEFAULT_OUTCOME if (result.ok and not failed_output) else "blocked"
        summary = result.summary()
        if result.soft_timed_out and not result.soft_wrapup_failed:
            # 软收尾成功（非对话轮到点主动请求退出）：按 partial 落库，说清「完成到哪、
            # 还能接着跑」——不是整轮失败，也不假装跑完了。
            summary = (
                f"本轮软超时（{soft_timeout or 0:.0f}s），已按 partial 收尾："
                f"已完成的部分已落库，未完成的可续跑（本轮续跑 {resumes_used} 次）：{summary}"
            )
        elif timed_out_partial:
            summary = f"跑到 {run_timeout:.0f}s 超时，已停止（断点已存，续跑 {resumes_used} 次）：{summary}"
        elif stop_requested:
            # 进程停止不是超时也不是失败：回执记 partial，摘要说清是被要求停的
            summary = f"listener 停止，已产出部分按 partial 落库：{summary}"
        elif resumes_used:
            # 续跑把活干完了：结局是 acted，但「中途断过一次」要留在摘要里，
            # 否则看不出这轮为什么比平时慢、账单为什么翻倍
            summary = f"{summary}（期间超时续跑 {resumes_used} 次）"
        if result.token_cutoff:
            summary = f"本轮 token 超过单次上限（{run_token_limit or 0}），已中止：{summary}"
        # 本轮消耗上报给服务端（`run_record.token_*`）：这是三级 token 预算的唯一数据源。
        # `usage` 里带的是**归一后的四个计数**（input 不含缓存，见 `listener/usage.py`）；
        # 没拿到 usage 时只带 `usage_source`，服务端据此记「未计量」并按估算入账——
        # 绝不能传 0 假装零消耗（那会让预算永不生效，也看不出接线断了）。
        usage = result.token_usage
        if result.token_cutoff:
            # 掐断的轮次照实上报「掐断前烧掉的量」，来源标 cutoff，别和正常完成混在一起
            usage = replace(
                usage,
                source=("cutoff:" + (usage.source or cli)) if usage.measured else "cutoff",
            )
        # 轮末把本地记忆改动传上去（item 243 S4）。放在 done 之前：done 一发出平台就
        # 记账关轮，之后再传就成了「下轮的记忆」；失败只 warning，不影响本轮结账。
        await self._flush_memory(agent_id, agent_dir)
        if receipt_run:
            outcome = str(batch_fact.get("outcome") or "partial")
        else:
            if unexecuted_reason:
                # 非回执轮同样有「根本没跑」：不能记成一整轮 agent 违约
                outcome = "blocked"
                summary = f"上游拒绝：{public_failure_text(unexecuted_reason, '未执行')}；本轮未执行"
            try:
                failed_turn = bool(turn_failed or failed_output)
                failure_code = (
                    failure_code_turn
                    or (result_failure_code(result) if failed_turn else "")
                )
                done_kwargs: dict[str, Any] = {
                    "session_id": session_id,
                    "outcome": outcome,
                    "summary": redact_secrets(summary),
                    "token_used": usage.total,
                    "usage": usage.wire(),
                    **expected_run,
                }
                if failed_turn:
                    done_kwargs["failed"] = True
                    done_kwargs["failure_code"] = failure_code
                    done_kwargs["prompt_submitted"] = bool(result.prompt_started)
                if unexecuted_reason:
                    done_kwargs["attempt_executed"] = False
                await self.client.done(**done_kwargs)
            except Exception:
                logger.exception("wake.done 失败（服务端会代关）：%s", session_id)

        logger.info("收尾 %s：outcome=%s 耗时 %.1fs", session_id, outcome, result.duration_s)
        return SessionOutcome(
            session_id=session_id,
            outcome=outcome,
            summary=summary,
            duration_s=result.duration_s,
        )
