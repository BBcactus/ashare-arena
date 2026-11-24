"""Alembic 全链迁移往返冒烟：upgrade → 逐条 downgrade → upgrade。

为什么需要它：`20261206_audit_actor_type` 的降级腿传了全名，被命名约定再补一次
前缀（`ck_audit_log_ck_audit_log_result`），`upgrade` 一路绿、`downgrade` 直接炸——
而常规 CI 只跑 `upgrade head`，这类 bug 永远不会暴露（item 185 → item 188）。

**隔离方式（绝不碰 public / 开发库数据）**：
1. 在同一个 Postgres 实例里新建一个随机命名的临时 schema
   （`alembic_smoke_<UTC 时间戳>_<随机后缀>`）；
2. 每条命令的连接都先 `SET search_path TO "<schema>", pg_catalog`——`public`
   不在搜索路径里，迁移里所有**未加限定名**的 DDL 都只落在临时 schema 中，
   Alembic 的 `alembic_version` 也建在这里；
3. 跑之前/之后各读一次 `public.alembic_version`，值变了就直接判失败（防回归的
   硬断言，不靠「应该不会」）；
4. 结束时 `DROP SCHEMA ... CASCADE`（`--keep-schema` 可保留排障）。

用法（在 `backend/` 下）：

    .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke
    .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke --from-rev 20261205_notification_admin
    .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke --to-rev 20261210_sprint_pool
    .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke --json
    .venv/Scripts/python.exe -m scripts.alembic_roundtrip_smoke --keep-schema

退出码：0 = 全链往返成功；1 = 有迁移的升级/降级失败；2 = 参数 / 环境错误。
失败时输出：失败的 revision、迁移文件行号与源码行、数据库异常原文、完整 traceback。

`--from-rev` 是**已应用**的下界（不含），`--to-rev` 是上界（含）。只跑区间时会先
静默把 schema 升到 `--from-rev`（bootstrap），再跑区间内的往返。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import random
import re
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SRC_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _SRC_ROOT
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


@dataclass
class Step:
    """一次 upgrade / downgrade 的结果。"""

    direction: str  # upgrade | downgrade | bootstrap | recover
    revision: str
    status: str = "ok"  # ok | failed
    elapsed_ms: int = 0
    error: str = ""
    location: str = ""
    traceback: str = ""
    log_tail: str = ""


@dataclass
class Report:
    schema: str = ""
    url: str = ""
    ok: bool = True
    from_rev: str = "base"
    to_rev: str = "head"
    steps: list[Step] = field(default_factory=list)
    public_before: str | None = None
    public_after: str | None = None
    public_untouched: bool = True
    fatal: str = ""
    traceback: str = ""

    def add(self, step: Step) -> Step:
        self.steps.append(step)
        if step.status == "failed":
            self.ok = False
        return step

    def failures(self) -> list[Step]:
        return [s for s in self.steps if s.status == "failed"]


def _q(schema: str) -> str:
    """schema 标识符加双引号（先做白名单校验，避免注入）。"""
    if not _SCHEMA_RE.match(schema):
        raise ValueError(f"非法 schema 名：{schema!r}")
    return f'"{schema}"'


def _default_schema() -> str:
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    suffix = "".join(random.choice("0123456789abcdef") for _ in range(6))
    return f"alembic_smoke_{stamp}_{suffix}"


def _main_checkout_root() -> Path | None:
    """worktree 里 `_BACKEND/.env` 不存在时，回主 checkout 找。

    worktree 的 `.git` 是个文件，`git rev-parse --git-common-dir` 会指到
    `<main>/.git`；正常 checkout 直接返回 `.git`，此时返回 `_BACKEND` 的上一级。
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(_BACKEND),
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    common = Path(out)
    if not common.is_absolute():
        common = (_BACKEND / common).resolve()
    return common.parent if common.name == ".git" else None


def _env_file_url() -> str:
    """从 .env 里读 DATABASE_URL：先本目录，再主 checkout 的 backend/.env。"""
    candidates = [_BACKEND / ".env", Path.cwd() / ".env"]
    main = _main_checkout_root()
    if main is not None:
        candidates.append(main / "backend" / ".env")
    for path in dict.fromkeys(candidates):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            name, _, value = line.partition("=")
            if name.strip() == "DATABASE_URL":
                return value.strip().strip("'\"")
    return ""


def _resolve_url(explicit: str | None) -> str:
    """命令行参数 > DATABASE_URL 环境变量 > .env（含主 checkout）> settings 默认值。"""
    if explicit:
        return explicit
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    from_file = _env_file_url()
    if from_file:
        os.environ["DATABASE_URL"] = from_file
        return from_file
    from app.core.config import settings

    return settings.database_url


def _configure_app_url(url: str) -> None:
    """让 `alembic/env.py` 读到同一个 URL。

    env.py 在每次命令执行时 `from app.core.config import settings` 并覆盖
    `sqlalchemy.url`；这里直接改已实例化的 settings 对象，避免重复导入 /
    lru_cache 带来的时序坑。
    """
    os.environ["DATABASE_URL"] = url
    import app.core.config as _config

    _config.settings.database_url = url
    _config.get_settings.cache_clear()


def _make_config(script_location: Path, url: str) -> Any:
    from alembic.config import Config

    ini = _BACKEND / "alembic.ini"
    cfg = Config(str(ini)) if ini.exists() else Config()
    cfg.set_main_option("script_location", str(script_location))
    cfg.set_main_option("prepend_sys_path", str(_BACKEND))
    # alembic ≥1.16 要求显式声明路径分隔符，否则按空格/逗号/冒号切分并告警
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def _ordered_revisions(script: Any) -> list[Any]:
    """base → head 的顺序（单头链）。"""
    return list(reversed(list(script.walk_revisions())))


def _resolve_rev(script: Any, name: str) -> str | None:
    """把 'base' / 'head' / 具体 revision 解析成实际 revision（base → None）。"""
    if name == "base":
        return None
    if name == "head":
        return script.get_current_head()
    if script.get_revision(name) is None:
        raise ValueError(f"未知 revision：{name}")
    return name


def _interval(script: Any, from_rev: str | None, to_rev: str | None) -> list[Any]:
    """返回 (from_rev, to_rev] 区间内的 revision，按 base → head 排序。"""
    chain = _ordered_revisions(script)
    names = [rev.revision for rev in chain]
    idx_to = len(chain) - 1 if to_rev is None else names.index(to_rev)
    idx_from = -1 if from_rev is None else names.index(from_rev)
    if idx_from >= idx_to:
        raise ValueError(
            f"--from-rev ({from_rev or 'base'}) 必须早于 --to-rev ({to_rev or 'head'})"
        )
    return chain[idx_from + 1 : idx_to + 1]


def _format_location(exc: BaseException, versions_dir: Path) -> str:
    """从 traceback 里找最后一个落在 `alembic/versions/` 的帧，给出文件:行 + 源码。"""
    tb = exc.__traceback__
    hit: tuple[str, int] | None = None
    while tb is not None:
        filename = tb.tb_frame.f_code.co_filename
        try:
            path = Path(filename).resolve()
            path.relative_to(versions_dir.resolve())
        except (OSError, ValueError):
            tb = tb.tb_next
            continue
        hit = (filename, tb.tb_lineno)
        tb = tb.tb_next
    if hit is None:
        return ""
    filename, lineno = hit
    rel = filename
    with contextlib.suppress(OSError, ValueError):
        rel = str(Path(filename).resolve().relative_to(_BACKEND))
    source = ""
    with contextlib.suppress(OSError):
        lines = Path(filename).read_text(encoding="utf-8").splitlines()
        if 0 < lineno <= len(lines):
            source = lines[lineno - 1].strip()
    return f"{rel}:{lineno}: {source}"


def _log_tail(text: str, limit: int = 1200) -> str:
    text = text.strip()
    return text[-limit:] if len(text) > limit else text


async def _scalar(engine: Any, schema: str, sql: str) -> Any:
    from sqlalchemy import text as sa_text

    async with engine.connect() as conn:
        await conn.execute(sa_text(f"SET search_path TO {_q(schema)}, pg_catalog"))
        return await conn.scalar(sa_text(sql))


async def _current_revision(engine: Any, schema: str) -> str | None:
    exists = await _scalar(
        engine, schema, "SELECT to_regclass('alembic_version') IS NOT NULL"
    )
    if not exists:
        return None
    return await _scalar(engine, schema, "SELECT version_num FROM alembic_version")


async def _public_version(engine: Any) -> str | None:
    exists = await _scalar(
        engine,
        "pg_catalog",
        "SELECT to_regclass('public.alembic_version') IS NOT NULL",
    )
    if not exists:
        return None
    return await _scalar(
        engine, "pg_catalog", "SELECT version_num FROM public.alembic_version"
    )


async def _run_command(
    engine: Any, cfg: Any, schema: str, direction: str, target: str, captured: io.StringIO
) -> None:
    """跑一次 alembic 命令；alembic / SQLAlchemy 的日志写进 `captured`。"""
    from sqlalchemy import text as sa_text

    from alembic import command

    def _sync(sync_conn: Any) -> None:
        cfg.attributes["connection"] = sync_conn
        try:
            with contextlib.redirect_stderr(captured), contextlib.redirect_stdout(
                captured
            ):
                if direction == "downgrade":
                    command.downgrade(cfg, target)
                else:  # upgrade / bootstrap / recover 都是向上
                    command.upgrade(cfg, target)
        finally:
            cfg.attributes.pop("connection", None)

    async with engine.connect() as conn:
        await conn.execute(sa_text(f"SET search_path TO {_q(schema)}, pg_catalog"))
        await conn.commit()
        try:
            await conn.run_sync(_sync)
        finally:
            if conn.in_transaction():
                with contextlib.suppress(Exception):
                    await conn.rollback()


def _step_error(exc: BaseException, versions_dir: Path) -> tuple[str, str, str]:
    """返回 (异常概要, 迁移文件定位, 完整 traceback)。"""
    summary = f"{type(exc).__name__}: {exc}".strip()
    location = _format_location(exc, versions_dir)
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return summary, location, tb


async def _run_one(
    engine: Any,
    cfg: Any,
    schema: str,
    versions_dir: Path,
    *,
    direction: str,
    revision: str,
    target: str,
    verbose: bool,
) -> Step:
    started = time.perf_counter()
    captured = io.StringIO()
    try:
        await _run_command(engine, cfg, schema, direction, target, captured)
    except Exception as exc:  # noqa: BLE001 - 任何失败都要落进报告
        elapsed = int((time.perf_counter() - started) * 1000)
        summary, location, tb = _step_error(exc, versions_dir)
        return Step(
            direction=direction,
            revision=revision,
            status="failed",
            elapsed_ms=elapsed,
            error=summary,
            location=location,
            traceback=tb,
            log_tail=_log_tail(captured.getvalue()),
        )
    elapsed = int((time.perf_counter() - started) * 1000)
    return Step(
        direction=direction,
        revision=revision,
        status="ok",
        elapsed_ms=elapsed,
        log_tail=_log_tail(captured.getvalue()) if verbose else "",
    )


async def run_smoke(
    *,
    database_url: str | None = None,
    from_rev: str = "base",
    to_rev: str = "head",
    schema: str | None = None,
    keep_schema: bool = False,
    verbose: bool = False,
    script_location: str | Path | None = None,
) -> Report:
    """跑整条链的往返，返回可断言的 Report（测试直接调这个）。"""
    from alembic.script import ScriptDirectory
    from sqlalchemy import text as sa_text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    url = _resolve_url(database_url)
    _configure_app_url(url)

    script_root = Path(script_location) if script_location else _BACKEND / "alembic"
    versions_dir = script_root / "versions"
    cfg = _make_config(script_root, url)
    script = ScriptDirectory.from_config(cfg)

    schema = schema or _default_schema()
    _q(schema)  # 白名单校验，非法名字在这里就炸

    report = Report(schema=schema, url=url, from_rev=from_rev, to_rev=to_rev)
    engine = create_async_engine(url, poolclass=NullPool)
    created = False
    try:
        async with engine.begin() as conn:
            await conn.execute(sa_text(f"CREATE SCHEMA {_q(schema)}"))
        created = True

        report.public_before = await _public_version(engine)

        from_resolved = _resolve_rev(script, from_rev)
        to_resolved = _resolve_rev(script, to_rev)
        interval = _interval(script, from_resolved, to_resolved)

        # 只跑区间时，先把下界之前的部分静默装上（不参与统计）。
        if from_resolved is not None:
            boot = await _run_one(
                engine,
                cfg,
                schema,
                versions_dir,
                direction="upgrade",
                revision=f"<bootstrap→{from_resolved}>",
                target=from_resolved,
                verbose=verbose,
            )
            report.add(boot)
            if boot.status != "ok":
                report.fatal = "bootstrap 失败"
                return report

        # 1) 逐条 upgrade 到上界
        upgrade_ok = True
        for rev in interval:
            step = await _run_one(
                engine,
                cfg,
                schema,
                versions_dir,
                direction="upgrade",
                revision=rev.revision,
                target=rev.revision,
                verbose=verbose,
            )
            report.add(step)
            if step.status != "ok":
                upgrade_ok = False
                break

        # 2) 逐条 downgrade 回下界；任一失败即停在原地，报告所有已跑步骤
        downgrade_ok = False
        if upgrade_ok:
            downgrade_ok = True
            for rev in reversed(interval):
                parent = rev.down_revision
                target = "base" if parent is None else str(parent)
                step = await _run_one(
                    engine,
                    cfg,
                    schema,
                    versions_dir,
                    direction="downgrade",
                    revision=rev.revision,
                    target=target,
                    verbose=verbose,
                )
                report.add(step)
                if step.status != "ok":
                    downgrade_ok = False
                    break

            # 3) 再 upgrade 回上界。降级腿失败时只做一次恢复性 upgrade，
            #    仍保留失败记录与退出码，便于 --keep-schema 排障。
            legs = interval if downgrade_ok else [interval[-1]]
            for rev in legs:
                step = await _run_one(
                    engine,
                    cfg,
                    schema,
                    versions_dir,
                    direction="recover",
                    revision=rev.revision,
                    target=rev.revision,
                    verbose=verbose,
                )
                report.add(step)
                if step.status != "ok":
                    break

        report.public_after = await _public_version(engine)
        report.public_untouched = report.public_before == report.public_after
        if not report.public_untouched:
            report.ok = False
            report.fatal = "public.alembic_version 被改动（隔离失败）"
    except Exception as exc:  # noqa: BLE001 - 环境 / 参数问题统一进报告
        report.ok = False
        report.fatal = f"{type(exc).__name__}: {exc}"
        report.traceback = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        )
    finally:
        if created and not keep_schema:
            with contextlib.suppress(Exception):
                async with engine.begin() as conn:
                    await conn.execute(sa_text(f"DROP SCHEMA {_q(schema)} CASCADE"))
        await engine.dispose()
    return report


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def _print_report(report: Report, verbose: bool) -> None:
    print(f"schema   : {report.schema}")
    print(f"database : {_redact(report.url)}")
    print(f"range    : {report.from_rev} .. {report.to_rev}")
    print(
        f"public   : {report.public_before} -> {report.public_after}"
        f" ({'未改动' if report.public_untouched else '被改动!'})"
    )
    if report.fatal:
        print(f"fatal    : {report.fatal}")
        tb = getattr(report, "traceback", "")
        if tb:
            print(tb)
    if report.steps:
        print()
        header = f"{'#':>3}  {'direction':<10} {'status':<7} {'ms':>6}  revision"
        print(header)
        print("-" * len(header))
        for idx, step in enumerate(report.steps, 1):
            print(
                f"{idx:>3}  {step.direction:<10} {step.status:<7}"
                f" {step.elapsed_ms:>6}  {step.revision}"
            )
            if step.status == "failed":
                print(f"      error   : {step.error}")
                if step.location:
                    print(f"      op      : {step.location}")
                if step.traceback:
                    for line in step.traceback.rstrip().splitlines():
                        print(f"      | {line}")
            elif verbose and step.log_tail:
                for line in step.log_tail.rstrip().splitlines():
                    print(f"      | {line}")
    failed = report.failures()
    print()
    if report.ok and not report.fatal:
        print(f"结果: 通过（{len(report.steps)} 步）")
    else:
        print(f"结果: 失败（{len(failed)} 步失败）")
        for step in failed:
            print(f"  - {step.direction} {step.revision}: {step.error}")
            if step.location:
                print(f"    {step.location}")


def _redact(url: str) -> str:
    return re.sub(r"://([^:/@]+):([^@]*)@", r"://\1:***@", url)


def _report_payload(report: Report) -> dict[str, Any]:
    return {
        "ok": report.ok,
        "schema": report.schema,
        "database": _redact(report.url),
        "from_rev": report.from_rev,
        "to_rev": report.to_rev,
        "public_before": report.public_before,
        "public_after": report.public_after,
        "public_untouched": report.public_untouched,
        "fatal": report.fatal,
        "steps": [
            {
                "direction": s.direction,
                "revision": s.revision,
                "status": s.status,
                "elapsed_ms": s.elapsed_ms,
                "error": s.error,
                "location": s.location,
            }
            for s in report.steps
        ],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Alembic 全链迁移往返冒烟（隔离 schema，不碰 public）"
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="覆盖 DATABASE_URL（默认读环境变量 / backend/.env）",
    )
    parser.add_argument(
        "--from-rev",
        default="base",
        help="降级下界（不含），默认 base；用于只跑区间排障",
    )
    parser.add_argument(
        "--to-rev", default="head", help="升级上界（含），默认 head"
    )
    parser.add_argument(
        "--schema", default=None, help="临时 schema 名（默认随机生成）"
    )
    parser.add_argument(
        "--keep-schema",
        action="store_true",
        help="跑完保留临时 schema（排障用；默认 DROP）",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument(
        "--verbose", action="store_true", help="打印每一步捕获的 alembic 日志"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    # 管道 / CI 里统一输出 UTF-8（Windows 交互终端保留本地编码，免得变成乱码）
    if not sys.stdout.isatty():
        with contextlib.suppress(Exception):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        report = asyncio.run(
            run_smoke(
                database_url=args.database_url,
                from_rev=args.from_rev,
                to_rev=args.to_rev,
                schema=args.schema,
                keep_schema=args.keep_schema,
                verbose=args.verbose,
            )
        )
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:  # pragma: no cover - 交互场景
        print("已中断", file=sys.stderr)
        return EXIT_FAILED

    if args.json:
        print(json.dumps(_report_payload(report), ensure_ascii=False, indent=2))
    else:
        _print_report(report, verbose=args.verbose)
    return EXIT_OK if report.ok and not report.fatal else EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
