"""`python -m app.agent.listener` —— 本地监听进程入口。

用法（agent 机器上常驻；key 落盘，权限 600，一个 agent 一份）：

    python -m app.agent.listener --base-url http://127.0.0.1:8700 --cli claude \\
        --api-key-file ~/.arena-runs/agent-3/api-key --agent-id 3 \\
        --notes ~/notes.md --workdir ~/.arena-runs/agent-3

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

from app.agent.listener.daemon import Listener, ListenerConfig
from app.agent.listener.runner import PRESETS
from app.shared.kernel.agent_naming import env_var_name


def _auto_update_enabled(args: argparse.Namespace) -> bool:
    """`--no-auto-update` 或 `ARENA_NO_AUTO_UPDATE=1` 都能关；两处任一说关就关。"""
    if getattr(args, "no_auto_update", False):
        return False
    return os.environ.get("ARENA_NO_AUTO_UPDATE", "").strip().lower() not in ("1", "true", "yes")


def parse_args(argv: list[str] | None = None) -> ListenerConfig:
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
        help="agent 的 apikey（兼容用法；默认从 --api-key-file 或按 agent 的环境变量读）",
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
    parser.add_argument("--agent-id", type=int, default=0, help="agent id（不填则从 /agent/me 取）")
    parser.add_argument("--agent-name", default="", help="agent 名（仅日志用）")
    parser.add_argument(
        "--cli",
        default="claude",
        choices=sorted(PRESETS),
        help="无头唤起的 agent CLI",
    )
    parser.add_argument(
        "--workdir",
        default=str(Path.cwd() / ".arena-runs"),
        help="会话工作目录（每次唤醒一个子目录）",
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
        "--no-auto-update",
        action="store_true",
        help="关掉自动更新（默认空闲时会自己换成服务端最新版并退出等重启）",
    )
    args = parser.parse_args(argv)

    keys = _resolve_keys(args)
    if len(keys) > 1:
        return _multi_configs(args, keys)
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
        use_sse=not args.no_sse,
        once=args.once,
        auto_update=_auto_update_enabled(args),
        transport=args.transport,
        acp_command=args.acp_command,
    )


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
    """优先级：显式多 key > 显式单 key > key 文件 > 按 agent 的环境变量 > 老全局变量。"""
    keys = [k.strip() for k in (args.api_keys or "").split(",") if k.strip()]
    if keys:
        return keys
    if args.api_key:
        return [args.api_key.strip()]
    if args.api_key_file:
        return [_read_key_file(args.api_key_file)]
    names = [env_var_name(args.agent_id)] if args.agent_id else []
    names.append("ARENA_API_KEY")
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return [value]
    return [""]


def _multi_configs(args: argparse.Namespace, keys: list[str]) -> list[ListenerConfig]:
    """一个进程服务多个 agent：每个 apikey 一份配置，各自独立工作目录与单实例锁。"""
    base = Path(args.workdir).expanduser()
    return [
        ListenerConfig(
            base_url=args.base_url,
            api_key=key,
            agent_id=0,
            agent_name="",
            cli=args.cli,
            workdir=base / f"agent-{i + 1}",
            notes_path=Path(args.notes).expanduser() if args.notes else None,
            poll_interval=args.poll_interval,
            run_timeout=args.run_timeout,
            use_sse=not args.no_sse,
            once=args.once,
            auto_update=_auto_update_enabled(args),
            transport=getattr(args, "transport", ""),
            acp_command=getattr(args, "acp_command", ""),
        )
        for i, key in enumerate(keys)
    ]


async def _amain_many(configs: list[ListenerConfig]) -> int:
    """每个 agent 一个 Listener，共享进程与事件循环（并发上限由各自 claim limit 控制）。"""
    listeners = [Listener(c) for c in configs]
    loop = asyncio.get_running_loop()
    for listener in listeners:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, listener.stop)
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
