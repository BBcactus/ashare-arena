"""创建管理后台账号（首次部署/补账号）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.create_admin --username admin --role super_admin
    .venv/Scripts/python.exe -m scripts.create_admin --username ops --role operator --password 'xxx'

不传 `--password` 时交互输入（不回显），避免明文留在 shell history。
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.identity.application.admin_auth import AdminAuthPolicy, CreateAdmin
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.shared.infra.db import dispose_engine, session_scope


async def _run(args: argparse.Namespace) -> None:
    policy = AdminAuthPolicy(min_password_length=args.min_length)
    try:
        async with session_scope() as session:
            user = await CreateAdmin(SqlAdminRepository(session)).execute(
                username=args.username,
                password=args.password,
                role=args.role,
                display_name=args.display_name,
                must_change_password=not args.no_force_change,
                policy=policy,
            )
        print(f"created admin {user.username} ({user.role}) id={user.id}")
    finally:
        # 与建号在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description="创建管理后台账号")
    parser.add_argument("--username", required=True)
    parser.add_argument("--password", default="", help="不传则交互输入")
    parser.add_argument("--role", default="super_admin")
    parser.add_argument("--display-name", default=None)
    parser.add_argument("--min-length", type=int, default=12)
    parser.add_argument(
        "--no-force-change", action="store_true", help="不强制首次登录改密（仅本地调试）"
    )
    args = parser.parse_args()
    if not args.password:
        args.password = getpass.getpass("password: ")
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
