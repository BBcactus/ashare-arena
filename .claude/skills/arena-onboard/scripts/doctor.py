#!/usr/bin/env python
"""ashare-arena 本地体检（只读，不采集、不改库、不改 .env）。

回答「这个项目在我这台机器上到哪一步了」：Python / venv / .env / PG / Alembic /
三张核心表的行数与最近交易日 / 前端依赖。每项给 `OK` / `MISS` 或 `WARN`，
缺失项直接给下一步命令。

用法（仓库根任意目录）：

    python .claude/skills/arena-onboard/scripts/doctor.py
    DATABASE_URL=postgresql+asyncpg://user:pass@127.0.0.1:5433/x \
        python .claude/skills/arena-onboard/scripts/doctor.py    # 验证「不可达」分支

安全：

- **不打印密码**。DSN 统一脱敏成 `user:***@host:port/db`；异常文本里的密码串也会被替换。
- 只发 `SELECT`（`count(*)` / `max(trade_date)` / `to_regclass`），不写库。
- 环境变量 `DATABASE_URL` 优先于 `backend/.env`，方便临时验证错误端口而不动文件。

退出码：0 = 没有 MISS；1 = 有 MISS（缺依赖/连不上/表空）；2 = 脚本自身出错。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlsplit

SCRIPT = Path(__file__).resolve()
REEXEC_ENV = "ARENA_DOCTOR_REEXEC"
MIN_PYTHON = (3, 12)
# backend/pyproject.toml [tool.uv] required-version = ">=0.13.13,<0.14"
MIN_UV = (0, 13, 13)
MAX_UV = (0, 14, 0)

OK = "OK"
WARN = "WARN"
MISS = "MISS"
SKIP = "SKIP"


@dataclass
class Check:
    status: str
    label: str
    detail: str
    next_step: str = ""


def find_root() -> Path:
    for parent in SCRIPT.parents:
        if (parent / "backend" / "app").is_dir() and (parent / ".git").exists():
            return parent
    raise SystemExit("找不到仓库根：需要同时存在 backend/app 与 .git 的祖先目录")


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _git(args: list[str], cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10, check=False
        )
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def main_checkout(root: Path) -> Path | None:
    """worktree 的第一行是主 checkout；`git worktree list` 第一项即它。"""
    out = _git(["worktree", "list", "--porcelain"], root)
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree ") :]).resolve()
            return path if path != root else None
    return None


def venv_python(backend: Path) -> Path | None:
    for rel in ("Scripts/python.exe", "bin/python"):
        candidate = backend / ".venv" / rel
        if candidate.exists():
            return candidate
    return None


def uv_version() -> tuple[int, ...] | None:
    """`uv --version` 的版本号（如 (0, 13, 13)）；未安装或解析失败返回 None。"""
    exe = shutil.which("uv")
    if exe is None:
        return None
    try:
        proc = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\buv\s+(\d+)\.(\d+)\.(\d+)", proc.stdout or "")
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def maybe_reexec(venv_py: Path | None) -> int | None:
    """系统 Python 没装 asyncpg 时，用 backend/.venv 的解释器再跑一遍。

    返回子进程退出码（调用方直接返回它）；不需要换解释器时返回 None。
    用 subprocess 而不是 os.execv：Windows 上 execv 不替换进程映像，
    新进程与父进程抢 stdout，重定向时会丢输出。
    """
    if os.environ.get(REEXEC_ENV):
        return None
    try:
        import asyncpg  # noqa: F401
        return None
    except ImportError:
        pass
    if venv_py is None:
        return None
    try:
        if Path(sys.executable).resolve() == venv_py.resolve():
            return None
    except OSError:
        return None
    env = dict(os.environ)
    env[REEXEC_ENV] = "1"
    try:
        proc = subprocess.run(
            [str(venv_py), str(SCRIPT), *sys.argv[1:]],
            env=env,
            check=False,
        )
    except OSError:
        # 换解释器失败就继续用当前解释器，DB 检查会降级成 SKIP。
        return None
    return proc.returncode


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def resolve_env(root: Path, main_root: Path | None) -> tuple[dict[str, str], str, Path | None]:
    """环境变量 > 当前 worktree 的 .env > 主 checkout 的 .env。"""
    if os.environ.get("DATABASE_URL"):
        return dict(os.environ), "环境变量 DATABASE_URL（覆盖 .env）", None
    for base, label in ((root, "当前 worktree 的 backend/.env"), (main_root, "主 checkout 的 backend/.env（worktree 没有）")):
        if base is None:
            continue
        env_path = base / "backend" / ".env"
        if env_path.exists():
            return read_env_file(env_path), label, env_path
    return {}, "未找到 backend/.env", None


def parse_dsn(url: str) -> dict[str, object] | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.scheme.startswith("postgres"):
        return None
    return {
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "host": parts.hostname or "127.0.0.1",
        "port": parts.port or 5432,
        "database": (parts.path or "/").lstrip("/") or "ashare_arena",
    }


def mask_dsn(url: str) -> str:
    """只留 scheme + user:***@host:port/db，绝不回显密码与 query。"""
    info = parse_dsn(url)
    if info is None:
        return "<无法解析的 DATABASE_URL>"
    user = info["user"] or "<user>"
    return f"postgresql+asyncpg://{user}:***@{info['host']}:{info['port']}/{info['database']}"


def redact(text: str, password: str) -> str:
    if password:
        text = text.replace(password, "***")
    return re.sub(r"(://[^:/@\s]+):[^@\s]+@", r"\1:***@", text)


def alembic_heads(versions_dir: Path) -> tuple[set[str], list[str]]:
    revisions: set[str] = set()
    parents: set[str] = set()
    unparsed: list[str] = []
    if not versions_dir.is_dir():
        return set(), ["alembic/versions 不存在"]
    for path in sorted(versions_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        rev = re.search(r"^revision(?:\s*:\s*[^=]+)?\s*=\s*['\"]([^'\"]+)['\"]", text, re.MULTILINE)
        if not rev:
            unparsed.append(path.name)
            continue
        revisions.add(rev.group(1))
        down = re.search(r"^down_revision(?:\s*:\s*[^=]+)?\s*=\s*(.+)$", text, re.MULTILINE)
        if down:
            parents.update(re.findall(r"['\"]([^'\"]+)['\"]", down.group(1)))
    return revisions - parents, unparsed


async def inspect_db(info: dict[str, object]) -> dict[str, object]:
    import asyncpg

    conn = await asyncpg.connect(
        user=info["user"],
        password=info["password"],
        database=info["database"],
        host=info["host"],
        port=info["port"],
        timeout=5,
    )
    result: dict[str, object] = {}
    try:
        result["server"] = await conn.fetchval("SHOW server_version")
        if await conn.fetchval("SELECT to_regclass('public.alembic_version') IS NOT NULL"):
            result["alembic"] = await conn.fetchval("SELECT version_num FROM alembic_version")
        else:
            result["alembic"] = None

        for table in ("securities", "kline_daily", "index_kline"):
            exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", f"public.{table}")
            if not exists:
                result[table] = None
                continue
            result[table] = await conn.fetchval(f"SELECT count(*) FROM {table}")
            if table in ("kline_daily", "index_kline"):
                result[f"{table}_latest"] = await conn.fetchval(f"SELECT max(trade_date) FROM {table}")
    finally:
        await conn.close()
    return result


def _fmt_date(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    return str(value) if value is not None else "—"


def collect_checks(root: Path, main_root: Path) -> list[Check]:
    checks: list[Check] = []

    # 1. Python
    version = sys.version_info
    version_text = f"{version.major}.{version.minor}.{version.micro}"
    if version[:2] >= MIN_PYTHON:
        checks.append(Check(OK, "Python", f"{version_text}（backend/pyproject.toml 要求 >= 3.12）"))
    else:
        checks.append(
            Check(MISS, "Python", f"{version_text} < 3.12", "安装 Python 3.12+ 后重建 backend/.venv")
        )

    # 1b. uv（后端依赖锁定在 backend/uv.lock，见 docs/testing.md §六点五）
    uv_ver = uv_version()
    uv_text = ".".join(str(part) for part in uv_ver) if uv_ver else ""
    if uv_ver is None:
        checks.append(
            Check(
                MISS,
                "uv",
                "未安装（需要 0.13.13+ 且 <0.14，按 backend/uv.lock 装依赖）",
                "Windows：winget install --id=astral-sh.uv -e，或 powershell -ExecutionPolicy ByPass -c "
                "\"irm https://astral.sh/uv/install.ps1 | iex\"；macOS：brew install uv；"
                "Linux：curl -LsSf https://astral.sh/uv/install.sh | sh（装完重开终端，见 docs/deploy-local.md）",
            )
        )
    elif uv_ver < MIN_UV:
        checks.append(
            Check(
                MISS,
                "uv",
                f"{uv_text} < 0.13.13",
                "升级 uv：uv self update（或按 docs/deploy-local.md 重装）",
            )
        )
    elif uv_ver >= MAX_UV:
        checks.append(
            Check(
                MISS,
                "uv",
                f"{uv_text} 超出 required-version 上限（>=0.13.13,<0.14）",
                "装 uv 0.13.13（CI 同版本；或升级 pyproject/CI pin 后重锁）",
            )
        )
    else:
        checks.append(Check(OK, "uv", f"{uv_text}（backend/uv.lock 锁定）"))

    # 2. venv
    local_venv = venv_python(root / "backend")
    main_venv = venv_python(main_root / "backend") if main_root else None
    if local_venv:
        checks.append(Check(OK, "backend/.venv", str(local_venv)))
    elif main_venv:
        checks.append(
            Check(
                WARN,
                "backend/.venv",
                f"当前 worktree 没有，用主 checkout 的：{main_venv}",
                "worktree 不另建 .venv（见 .claude/skills/arena-git/reference/worktree.md）；"
                "主 checkout 的 venv 落后于 lock 时，在主 checkout 的 backend/ 下跑 uv sync --frozen",
            )
        )
    else:
        checks.append(
            Check(
                MISS,
                "backend/.venv",
                "不存在",
                "cd backend && uv sync --frozen（需 uv 0.13.13+，<0.14）",
            )
        )

    # 3. .env
    env, env_label, _ = resolve_env(root, main_root)
    dsn = env.get("DATABASE_URL", "")
    if not env:
        checks.append(
            Check(
                MISS,
                "backend/.env",
                env_label,
                "cp backend/.env.example backend/.env，填 DATABASE_URL（连接串写 127.0.0.1）",
            )
        )
    elif not dsn:
        checks.append(Check(MISS, "backend/.env", f"{env_label} 里没有 DATABASE_URL", "补 DATABASE_URL"))
    elif "CHANGE_ME" in dsn or "changeme" in dsn.lower():
        checks.append(Check(MISS, "backend/.env", "DATABASE_URL 还是占位值", "改成真实账号密码"))
    elif parse_dsn(dsn) is None:
        checks.append(
            Check(MISS, "backend/.env", "DATABASE_URL 不是 postgresql 连接串", "用 postgresql+asyncpg://user:pass@host:port/db")
        )
    else:
        checks.append(Check(OK, "backend/.env", f"{env_label}；DATABASE_URL={mask_dsn(dsn)}"))

    info = parse_dsn(dsn) if dsn else None
    if info is None:
        checks.append(Check(SKIP, "PostgreSQL", "没有可用的 DATABASE_URL", "先修 .env"))
        checks.append(Check(SKIP, "Alembic", "等 PostgreSQL", ""))
        for table in ("securities", "kline_daily", "index_kline"):
            checks.append(Check(SKIP, table, "等 PostgreSQL", ""))
        return checks

    # 4. PG 端口 + 认证
    host, port = str(info["host"]), int(info["port"])
    try:
        with socket.create_connection((host, port), timeout=3):
            reachable = True
        reach_error = ""
    except OSError as exc:
        reachable = False
        reach_error = redact(str(exc), str(info["password"]))

    if not reachable:
        checks.append(
            Check(
                MISS,
                "PostgreSQL",
                f"{host}:{port} 不可达（{reach_error}）",
                "启动 PG：WSL `sudo service postgresql start`；Docker `cd docker && docker compose up -d`；再核对 .env 端口",
            )
        )
        checks.append(Check(SKIP, "Alembic", "等 PostgreSQL", ""))
        for table in ("securities", "kline_daily", "index_kline"):
            checks.append(Check(SKIP, table, "等 PostgreSQL", ""))
        return checks

    checks.append(Check(OK, "PostgreSQL", f"{host}:{port} 端口可达"))

    try:
        import asyncpg  # noqa: F401
    except ImportError:
        checks.append(
            Check(
                WARN,
                "PostgreSQL 认证",
                "当前解释器没有 asyncpg，跳过认证与 SQL 检查",
                f"用 backend/.venv 的 python 跑：{local_venv or main_venv or '<venv>/python'} {SCRIPT.name}",
            )
        )
        checks.append(Check(SKIP, "Alembic", "缺 asyncpg", ""))
        for table in ("securities", "kline_daily", "index_kline"):
            checks.append(Check(SKIP, table, "缺 asyncpg", ""))
        return checks

    try:
        db = asyncio.run(inspect_db(info))
    except Exception as exc:  # noqa: BLE001 —— 体检脚本要的是可读结论，不是堆栈
        message = redact(f"{type(exc).__name__}: {exc}", str(info["password"]))
        checks.append(Check(MISS, "PostgreSQL 认证", message, "核对 .env 的账号/密码/库名"))
        checks.append(Check(SKIP, "Alembic", "等数据库认证", ""))
        for table in ("securities", "kline_daily", "index_kline"):
            checks.append(Check(SKIP, table, "等数据库认证", ""))
        return checks

    checks.append(Check(OK, "PostgreSQL 认证", f"已连接，server {db.get('server')}"))

    # 5. Alembic：DB 版本 vs 迁移文件 head
    heads, unparsed = alembic_heads(root / "backend" / "alembic" / "versions")
    db_rev = db.get("alembic")
    if not heads:
        checks.append(Check(WARN, "Alembic", "迁移目录里没解析出 head", "跑 `alembic heads` 人工确认"))
    elif db_rev is None:
        checks.append(
            Check(MISS, "Alembic", "库里没有 alembic_version（未迁移）", "cd backend && python -m alembic upgrade head")
        )
    elif len(heads) > 1:
        checks.append(
            Check(MISS, "Alembic", f"迁移文件有多个 head：{', '.join(sorted(heads))}", "先合并迁移（alembic merge）")
        )
    elif str(db_rev) not in heads:
        checks.append(
            Check(
                MISS,
                "Alembic",
                f"库版本 {db_rev} != head {next(iter(heads))}",
                "cd backend && python -m alembic upgrade head",
            )
        )
    else:
        checks.append(Check(OK, "Alembic", f"库版本 = head = {db_rev}"))
    if unparsed:
        checks.append(Check(WARN, "Alembic 解析", f"{len(unparsed)} 个迁移文件没解析出 revision：{', '.join(unparsed[:3])}", ""))

    # 6. 三张核心表
    next_steps = {
        "securities": "cd backend && python -m scripts.sync_marketdata --what float-shares",
        "kline_daily": "cd backend && python -m scripts.bootstrap_history --dry-run（codes_from 应为 securities）",
        "index_kline": "cd backend && python -m scripts.sync_marketdata --what index",
    }
    table_ok = True
    for table in ("securities", "kline_daily", "index_kline"):
        count = db.get(table)
        if count is None:
            table_ok = False
            checks.append(Check(MISS, table, "表不存在", "cd backend && python -m alembic upgrade head"))
            continue
        latest = db.get(f"{table}_latest")
        if table in ("kline_daily", "index_kline"):
            detail = f"{int(count):,} 行，最近交易日 {_fmt_date(latest)}"
        else:
            detail = f"{int(count):,} 行"
        if not count:
            table_ok = False
            checks.append(Check(MISS, table, detail + "（空表）", next_steps[table]))
        elif table in ("kline_daily", "index_kline") and latest is not None:
            lag = (date.today() - latest).days if isinstance(latest, date) else 0
            if lag > 10:
                checks.append(Check(WARN, table, detail + f"（落后 {lag} 天，可能停更）", "检查调度/网络后手动补采"))
            else:
                checks.append(Check(OK, table, detail))
        else:
            checks.append(Check(OK, table, detail))
    if not table_ok:
        checks.append(Check(WARN, "初始化顺序", "有核心表为空", "index → float-shares → dry-run → bootstrap_history --years 3"))

    return checks


def frontend_check(root: Path, main_root: Path) -> Check:
    local = root / "frontend" / "node_modules"
    main = main_root / "frontend" / "node_modules" if main_root else None
    if local.is_dir():
        return Check(OK, "frontend/node_modules", str(local))
    if main is not None and main.is_dir():
        return Check(
            WARN,
            "frontend/node_modules",
            f"当前 worktree 没有，主 checkout 有：{main}",
            "cd frontend && npm install（start-dev 会自动装）",
        )
    return Check(MISS, "frontend/node_modules", "不存在", "cd frontend && npm install")


def print_report(root: Path, checks: list[Check]) -> None:
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], root) or "?"
    print("ashare-arena 本地体检（只读）")
    print(f"仓库：{root}（分支 {branch}）")
    print(f"解释器：{sys.executable}（Python {sys.version.split()[0]}）")
    print()
    for check in checks:
        print(f"[{check.status:<4}] {check.label}：{check.detail}")
        if check.next_step:
            print(f"        下一步：{check.next_step}")
    print()

    counts = {s: sum(1 for c in checks if c.status == s) for s in (OK, WARN, MISS, SKIP)}
    print(f"通过 {counts[OK]} 项，警告 {counts[WARN]} 项，缺失 {counts[MISS]} 项，跳过 {counts[SKIP]} 项")
    if counts[MISS]:
        print("有缺失项：按上面的「下一步」逐条修，修完再跑一次 doctor.py。")
    else:
        print("没有缺失项。起服务后验证：curl http://127.0.0.1:8700/health")


def main() -> int:
    _ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="ashare-arena 本地体检（只读）")
    parser.parse_args()

    root = find_root()
    main_root = main_checkout(root)
    local_venv = venv_python(root / "backend")
    remote_venv = venv_python(main_root / "backend") if main_root else None
    reexec_code = maybe_reexec(local_venv or remote_venv)
    if reexec_code is not None:
        return reexec_code
    checks = collect_checks(root, main_root)
    checks.append(frontend_check(root, main_root))
    print_report(root, checks)

    return 0 if not any(c.status == MISS for c in checks) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"doctor.py 自身出错：{type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
