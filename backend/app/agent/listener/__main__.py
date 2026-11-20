"""`python -m app.agent.listener` —— 本地监听进程入口。

用法（agent 机器上常驻）：

    export ARENA_API_KEY=zt_xxx
    python -m app.agent.listener --base-url http://127.0.0.1:8700 --cli claude \\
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

from app.agent.listener.daemon import Listener, ListenerConfig
from app.agent.listener.runner import PRESETS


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
        default=os.environ.get("ARENA_API_KEY", ""),
        help="agent 的 apikey（默认取 ARENA_API_KEY）",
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
    parser.add_argument("--run-timeout", type=float, default=900.0, help="单次 CLI 超时秒数")
    parser.add_argument("--no-sse", action="store_true", help="只用轮询，不开长连接")
    parser.add_argument("--once", action="store_true", help="跑完一批就退出（自测/手跑）")
    args = parser.parse_args(argv)

    return ListenerConfig(
        base_url=args.base_url,
        api_key=args.api_key,
        agent_id=args.agent_id,
        agent_name=args.agent_name,
        cli=args.cli,
        workdir=Path(args.workdir).expanduser(),
        notes_path=Path(args.notes).expanduser() if args.notes else None,
        poll_interval=args.poll_interval,
        run_timeout=args.run_timeout,
        use_sse=not args.no_sse,
        once=args.once,
    )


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
    config = parse_args(argv)
    if not config.api_key:
        # 服务端 `api_auth_required=false`（本地开发）时才走得通；生产会 401，这里不替它判断
        logging.getLogger(__name__).warning(
            "未配置 apikey：仅本地开发可用（服务端 api_auth_required=false），"
            "生产请走 GET /install.md 的配对流程"
        )
    return asyncio.run(_amain(config))


if __name__ == "__main__":
    raise SystemExit(main())
