"""`python -m app.agent.listener` —— 本地监听进程入口。

用法（agent 机器上常驻；key 落盘，权限 600，一个 agent 一份）：

    python -m app.agent.listener --base-url http://127.0.0.1:8700 --cli claude \\
        --api-key-file ~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003 \\
        --notes ~/notes.md --workdir ~/.arena-runs

自测（不调模型，直接把 prompt 打到 stdout）：

    python -m app.agent.listener --cli echo --once
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from pathlib import Path

from app.agent.listener.acp.preflight import PREFLIGHT_MODES
from app.agent.listener.daemon import Listener, ListenerConfig
from app.agent.listener.runner import DEFAULT_SOFT_TIMEOUT_SECONDS, PRESETS
from app.agent.listener.skill_sync import DEFAULT_INTERVAL_HOURS
from app.shared.kernel.agent_naming import canonical_agent_id


def _auto_update_enabled(args: argparse.Namespace) -> bool:
    """`--no-auto-update` 或 `ARENA_NO_AUTO_UPDATE=1` 都能关；两处任一说关就关。"""
    if getattr(args, "no_auto_update", False):
        return False
    return os.environ.get("ARENA_NO_AUTO_UPDATE", "").strip().lower() not in ("1", "true", "yes")


def _skill_sync_settings(args: argparse.Namespace) -> tuple[bool, float, Path]:
    """技能包同步三件套：开关 / 间隔小时 / 技能目录根。

    环境变量与参数都是「说关就关」，且**不改默认行为**：默认 6 小时、目录
    `~/.claude/skills`（与 Claude Code 的 skill 加载路径一致）。`ARENA_SKILL_DIR` 让
    非 claude 客户端（或测试）指向别处，免得动到真机安装。
    """
    enabled = not getattr(args, "no_skill_sync", False)
    if os.environ.get("ARENA_SKILL_AUTOSYNC", "").strip().lower() in ("0", "false", "no", "off"):
        enabled = False
    hours = float(getattr(args, "skill_sync_hours", 0.0) or 0.0)
    if hours <= 0:
        try:
            hours = float(os.environ.get("ARENA_SKILL_SYNC_HOURS") or DEFAULT_INTERVAL_HOURS)
        except ValueError:
            hours = DEFAULT_INTERVAL_HOURS
    if hours <= 0:
        hours = DEFAULT_INTERVAL_HOURS
    raw_dir = str(getattr(args, "skills_dir", "") or "").strip() or os.environ.get(
        "ARENA_SKILL_DIR", ""
    ).strip()
    root = Path(raw_dir).expanduser() if raw_dir else Path.home() / ".claude" / "skills"
    return enabled, hours, root


def parse_args(argv: list[str] | None = None) -> ListenerConfig | list[ListenerConfig]:
    parser = argparse.ArgumentParser(
        prog="app.agent.listener",
        description="A股竞技场 agent 监听进程：收唤醒 → 本机唤起 CLI → 回传产出",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ARENA_BASE_URL", "http://127.0.0.1:8700"),
        help="平台地址（默认取 ARENA_BASE_URL）",
    )
    parser.add_argument(
        "--api-key",
        default="",
        help="agent 的 apikey（兼容用法；通常用 --api-key-file 指向 workdir/agent-<id>/api-key）",
    )
    parser.add_argument(
        "--api-key-file",
        default="",
        help="从文件读 apikey，推荐：~/.arena-runs/agent-<id>/api-key（权限 600）",
    )
    parser.add_argument(
        "--api-keys",
        default="",
        help="多个 agent 的 apikey，逗号分隔；一个进程内并行服务多个 agent",
    )
    parser.add_argument("--agent-id", type=canonical_agent_id, default=None, help="agent UUID（不填则从 /agent/me 取）")
    parser.add_argument("--agent-name", default="", help="agent 名（仅日志用）")
    parser.add_argument(
        "--cli",
        default="claude",
        choices=sorted(PRESETS),
        help="无头唤起的 agent CLI",
    )
    parser.add_argument(
        "--workdir",
        default=str(Path.home() / ".arena-runs"),
        help="工作根目录，ACP 在其下的 agent-<UUID> 中运行",
    )
    parser.add_argument("--notes", default="", help="owner 持久指令文件（notes.md）")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=120.0,
        help="轮询兜底间隔秒数（长连接正常时只是兜底）",
    )
    parser.add_argument(
        "--run-timeout",
        type=float,
        default=900.0,
        help=(
            "单次 CLI 超时秒数（兜底默认）：900s = 交易档位，与研究/复盘任务的 3600–7200s 不同。"
            "正常由平台按 agent 角色下发 run_timeout_seconds 覆盖，这里只在该字段缺失时生效；"
            "改角色档位不用重装本机"
        ),
    )
    parser.add_argument(
        "--non-chat-soft-timeout",
        type=float,
        default=None,
        help=(
            "非对话轮（行情批 / 定时批 / 规则轮）软超时秒数：到点先请求本轮收尾并产出"
            "报告，不硬杀；CLI 不响应才回落 --run-timeout 的硬超时。对话轮不受影响。"
            f"默认 {DEFAULT_SOFT_TIMEOUT_SECONDS:.0f}s，0 = 关闭；"
            "不填读 ARENA_NON_CHAT_SOFT_TIMEOUT"
        ),
    )
    parser.add_argument(
        "--max-concurrent-runs",
        type=int,
        default=None,
        help=(
            "同时执行的唤醒轮上限（默认 1 = 严格串行，与改造前等价；"
            "不填读 ARENA_MAX_CONCURRENT_RUNS）。阶段 1 只落配置，阶段 2 才真正并发"
        ),
    )
    parser.add_argument("--no-sse", action="store_true", help="只用轮询，不开长连接")
    parser.add_argument("--once", action="store_true", help="跑完一批就退出（自测/手跑）")
    parser.add_argument(
        "--transport",
        default="",
        choices=("", "auto", "cli", "acp"),
        help=(
            "唤起传输层：auto（默认，探测到 claude-agent-acp / codex-acp 就走 ACP，"
            "探测不到或起不来降级 cli 并在进度里说明）/ cli（只跑 CLI）/ "
            "acp（强制 ACP，adapter 缺失算本轮错误）。留空读 ARENA_AGENT_TRANSPORT"
        ),
    )
    parser.add_argument(
        "--acp-command",
        default="",
        help=(
            "ACP adapter 可执行文件路径（最高优先级）；留空读 ARENA_ACP_CLAUDE / "
            "ARENA_ACP_CODEX，再退回 PATH 里的 claude-agent-acp / codex-acp"
        ),
    )
    parser.add_argument(
        "--model-catalog-preflight",
        default="",
        choices=("", *PREFLIGHT_MODES),
        help=(
            "模型目录预检策略：auto（默认，仅 codex；Claude 实测会跑 SessionStart hooks "
            "故不默认开）/ on（含 Claude）/ off；留空读 ARENA_MODEL_CATALOG_PREFLIGHT"
        ),
    )
    parser.add_argument(
        "--no-auto-update",
        action="store_true",
        help="关掉自动更新（默认空闲时会自己换成服务端最新版并退出等重启）",
    )
    parser.add_argument(
        "--no-skill-sync",
        action="store_true",
        help="关掉技能包自动同步（ARENA_SKILL_AUTOSYNC=0 同效）",
    )
    parser.add_argument(
        "--skill-sync-hours",
        type=float,
        default=0.0,
        help=f"技能包比对间隔小时（默认 {DEFAULT_INTERVAL_HOURS:g}，取 ARENA_SKILL_SYNC_HOURS）",
    )
    parser.add_argument(
        "--skills-dir",
        default="",
        help="客户端技能目录根（默认 ~/.claude/skills，取 ARENA_SKILL_DIR）",
    )
    args = parser.parse_args(argv)

    keys = _resolve_keys(args)
    skill_sync, skill_hours, skills_dir = _skill_sync_settings(args)
    max_concurrent_runs = _max_concurrent_runs(args)
    model_catalog_preflight = _model_catalog_preflight(args)
    if len(keys) > 1:
        return _multi_configs(
            args,
            keys,
            skill_sync=skill_sync,
            skill_hours=skill_hours,
            skills_dir=skills_dir,
            max_concurrent_runs=max_concurrent_runs,
            model_catalog_preflight=model_catalog_preflight,
        )
    return ListenerConfig(
        base_url=args.base_url,
        api_key=keys[0],
        agent_id=args.agent_id,
        agent_name=args.agent_name,
        cli=args.cli,
        workdir=Path(args.workdir).expanduser(),
        notes_path=Path(args.notes).expanduser() if args.notes else None,
        poll_interval=args.poll_interval,
        run_timeout=args.run_timeout,
        non_chat_soft_timeout=_non_chat_soft_timeout(args),
        use_sse=not args.no_sse,
        once=args.once,
        auto_update=_auto_update_enabled(args),
        transport=args.transport,
        acp_command=args.acp_command,
        model_catalog_preflight=model_catalog_preflight,
        skill_sync=skill_sync,
        skill_sync_hours=skill_hours,
        skills_dir=skills_dir,
        max_concurrent_runs=max_concurrent_runs,
    )


def _non_chat_soft_timeout(args: argparse.Namespace) -> float:
    """参数 > `ARENA_NON_CHAT_SOFT_TIMEOUT` > 默认 300s。负数按 0（关闭）处理。

    软超时只作用于非对话轮（`origin != human`），到点请求本轮收尾并产出报告，不硬杀；
    CLI 不响应才回落 `--run-timeout` 的硬超时。0 = 关闭。
    """
    raw = args.non_chat_soft_timeout
    if raw is None:
        raw = os.environ.get(
            "ARENA_NON_CHAT_SOFT_TIMEOUT", str(DEFAULT_SOFT_TIMEOUT_SECONDS)
        )
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"non_chat_soft_timeout 不是数字：{raw!r}") from exc


def _model_catalog_preflight(args: argparse.Namespace) -> str:
    """参数 > `ARENA_MODEL_CATALOG_PREFLIGHT` > `auto`；非法值直接退出不静默。"""
    raw = str(getattr(args, "model_catalog_preflight", "") or "").strip().lower()
    if not raw:
        raw = os.environ.get("ARENA_MODEL_CATALOG_PREFLIGHT", "").strip().lower() or "auto"
    if raw not in PREFLIGHT_MODES:
        raise SystemExit(
            f"model_catalog_preflight 非法：{raw!r}（可选 {' / '.join(PREFLIGHT_MODES)}）"
        )
    return raw


def _max_concurrent_runs(args: argparse.Namespace) -> int:
    """参数 > `ARENA_MAX_CONCURRENT_RUNS` > 1。下限 1：0/负数会把唤醒永久堵死。"""
    raw = args.max_concurrent_runs
    if raw is None:
        raw = os.environ.get("ARENA_MAX_CONCURRENT_RUNS", "1")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError) as exc:
        raise SystemExit(f"max_concurrent_runs 不是整数：{raw!r}") from exc


def _read_key_file(raw: str) -> str:
    """key 文件是唯一事实来源；读不到就直接退出并给出路径，不静默退回别的 agent 的 key。"""
    path = Path(raw).expanduser()
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"读不到 apikey 文件：{path}（{exc.strerror or exc}）") from exc
    if not key:
        raise SystemExit(f"apikey 文件是空的：{path}")
    return key


def _resolve_keys(args: argparse.Namespace) -> list[str]:
    """优先级：显式多 key > 显式单 key > key 文件。不读环境变量。"""
    keys = [k.strip() for k in (args.api_keys or "").split(",") if k.strip()]
    if keys:
        return keys
    if args.api_key:
        return [args.api_key.strip()]
    if args.api_key_file:
        return [_read_key_file(args.api_key_file)]
    return [""]


def _multi_configs(
    args: argparse.Namespace,
    keys: list[str],
    *,
    skill_sync: bool,
    skill_hours: float,
    skills_dir: Path,
    max_concurrent_runs: int,
    model_catalog_preflight: str = "auto",
) -> list[ListenerConfig]:
    """一个进程服务多个 agent：每个 apikey 一份配置，各自独立工作目录与单实例锁。"""
    base = Path(args.workdir).expanduser()
    return [
        ListenerConfig(
            base_url=args.base_url,
            api_key=key,
            agent_id=None,
            agent_name="",
            cli=args.cli,
            workdir=base,
            notes_path=Path(args.notes).expanduser() if args.notes else None,
            poll_interval=args.poll_interval,
            run_timeout=args.run_timeout,
            non_chat_soft_timeout=_non_chat_soft_timeout(args),
            use_sse=not args.no_sse,
            once=args.once,
            auto_update=_auto_update_enabled(args),
            transport=getattr(args, "transport", ""),
            acp_command=getattr(args, "acp_command", ""),
            model_catalog_preflight=model_catalog_preflight,
            # 多 agent 共享同一份技能目录：文件内容一样，先到先换、后到看到版本一致就跳过。
            skill_sync=skill_sync,
            skill_sync_hours=skill_hours,
            skills_dir=skills_dir,
            max_concurrent_runs=max_concurrent_runs,
        )
        for key in keys
    ]


async def _amain_many(configs: list[ListenerConfig]) -> int:
    """每个 agent 一个 Listener，共享进程与事件循环（并发上限由各自 claim limit 控制）。"""
    listeners = [Listener(c) for c in configs]
    loop = asyncio.get_running_loop()
    def stop_all() -> None:
        for listener in listeners:
            listener.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_all)
        except (NotImplementedError, RuntimeError):
            pass
    return max(await asyncio.gather(*(listener.run() for listener in listeners)))


async def _amain(config: ListenerConfig) -> int:
    listener = Listener(config)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, listener.stop)
        except (NotImplementedError, RuntimeError):  # Windows 不支持部分信号
            pass
    return await listener.run()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("ARENA_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    parsed = parse_args(argv)
    configs = parsed if isinstance(parsed, list) else [parsed]
    if len(configs) > 1:
        logging.getLogger(__name__).info("多 agent 模式：本进程服务 %d 个 agent", len(configs))
        return asyncio.run(_amain_many(configs))
    config = configs[0]
    if not config.api_key:
        # 服务端 `api_auth_required=false`（本地开发）时才走得通；生产会 401，这里不替它判断
        logging.getLogger(__name__).warning(
            "未配置 apikey：仅本地开发可用（服务端 api_auth_required=false），"
            "生产请走 GET /install.md 的配对流程"
        )
    return asyncio.run(_amain(config))


if __name__ == "__main__":
    raise SystemExit(main())
