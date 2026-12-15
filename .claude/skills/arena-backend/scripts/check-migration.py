#!/usr/bin/env python
"""Alembic 迁移一致性检查（arena-backend 门禁）。

查三件事（`alembic heads` 只查得到第三件，前两件 CI 也管）：

1. **迁移文件 import 应用代码**：`backend/alembic/versions/*.py` 里出现
   `import app.*` / `from app.* import ...` 即违规。
   为什么：迁移必须在「空库 + 只装了 alembic/sqlalchemy」的环境里能跑。一旦 import
   `app.core.config` 之类，空库升级会在 import 阶段就崩（真实事故见
   `docs/changelog.md` 的空库回填记录）。种子数据写**字面量**，不要 import 应用常量。
2. **`down_revision` 指向不存在的 revision**：链断了，`alembic upgrade head` 找不到祖先。
3. **多头**：`revision` 被两个以上文件当成 `down_revision` 的父，或存在多个 head，
   `upgrade head` 会报 "Multiple head revisions"。

只依赖标准库（用 `ast` 静态解析，不连库、不 import alembic），Windows / 无 PG 都能跑。

用法（仓库任意目录均可）：

    python .claude/skills/arena-backend/scripts/check-migration.py
    python .claude/skills/arena-backend/scripts/check-migration.py --selftest

退出码：0 = 通过；1 = 有违规（`--selftest` 失败同样是 1）。
"""

from __future__ import annotations

import ast
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SCRIPT = Path(__file__).resolve()
BASELINE = SCRIPT.parent / "baseline.txt"

#: down_revision 可能写成元组（merge 迁移）；这些是「没有父」的合法写法。
_NO_PARENT = (None, ())


@dataclass(frozen=True)
class Problem:
    key: str  # 白名单键（path::detail），不含行号
    message: str


@dataclass
class Migration:
    path: Path
    revision: str | None = None
    down_revision: str | tuple[str, ...] | None = None
    app_imports: list[tuple[int, str]] = field(default_factory=list)
    parse_error: str = ""


def find_root() -> Path:
    for parent in SCRIPT.parents:
        if (parent / "backend" / "alembic" / "versions").is_dir() and (parent / ".git").exists():
            return parent
    raise SystemExit("找不到仓库根：需要同时存在 backend/alembic/versions 与 .git 的祖先目录")


def _literal(node: ast.AST) -> object:
    """把 AST 里的常量 / 元组 / 列表 / None 还原成 Python 值；其它返回 _UNRESOLVED。"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(_literal(e) for e in node.elts)
    return _UNRESOLVED


class _Unresolved:
    pass


_UNRESOLVED = _Unresolved()


def _is_app_module(name: str) -> bool:
    return name == "app" or name.startswith("app.")


def parse_migration(path: Path) -> Migration:
    mig = Migration(path=path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        mig.parse_error = f"无法解析（{exc.msg} @ {exc.lineno}）"
        return mig

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_app_module(alias.name):
                    mig.app_imports.append((node.lineno, f"import {alias.name}"))
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and _is_app_module(node.module)
        ):
            mig.app_imports.append((node.lineno, f"from {node.module} import ..."))

    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        else:
            continue

        for target in targets:
            if not isinstance(target, ast.Name) or value is None:
                continue
            resolved = _literal(value)
            if target.id == "revision":
                mig.revision = resolved if isinstance(resolved, str) else None
                if not isinstance(resolved, str):
                    mig.parse_error = "revision 不是字符串字面量"
            elif target.id == "down_revision":
                if isinstance(resolved, str) or resolved is None:
                    mig.down_revision = resolved
                elif isinstance(resolved, tuple):
                    mig.down_revision = resolved  # type: ignore[assignment]
                else:
                    mig.parse_error = "down_revision 不是字符串/None/元组字面量"
    return mig


def check(versions_dir: Path, root: Path) -> list[Problem]:
    problems: list[Problem] = []

    def add(rel: str, detail: str, message: str) -> None:
        problems.append(Problem(f"{rel}::{detail}", f"{rel}: {message}"))

    migrations = [parse_migration(p) for p in sorted(versions_dir.glob("*.py"))]
    migrations = [m for m in migrations if m.path.name != "__init__.py"]

    by_revision: dict[str, Migration] = {}
    for mig in migrations:
        rel = mig.path.relative_to(root).as_posix()
        if mig.parse_error:
            add(rel, mig.parse_error, mig.parse_error)
            continue
        if mig.revision is None:
            add(rel, "缺少 revision", "缺少 revision")
            continue
        if mig.revision in by_revision:
            other = by_revision[mig.revision].path.relative_to(root).as_posix()
            add(rel, f"revision:{mig.revision}", f"revision {mig.revision!r} 与 {other} 重复")
        by_revision[mig.revision] = mig
        for lineno, stmt in mig.app_imports:
            add(
                rel,
                stmt,
                f":{lineno}: 迁移 import 应用代码（{stmt}）—— 离线 `alembic upgrade head --sql` 会崩，改写字面量",
            )

    referenced: set[str] = set()
    for mig in migrations:
        rel = mig.path.relative_to(root).as_posix()
        down = mig.down_revision
        if down in _NO_PARENT:
            continue
        parents = (down,) if isinstance(down, str) else down
        for parent in parents:
            referenced.add(parent)
            if parent not in by_revision:
                add(
                    rel,
                    f"down_revision:{parent}",
                    f"down_revision 指向不存在的 revision {parent!r}",
                )

    heads = sorted(set(by_revision) - referenced)
    if len(heads) > 1:
        add("alembic", f"heads:{heads}", f"存在多个 head：{heads} —— 合并分支后必须重写一条 down_revision")
    elif len(heads) == 0 and by_revision:
        add("alembic", "heads:cycle", "找不到 head：所有 revision 都被当成父，迁移链有环")

    return problems


def load_baseline() -> set[str]:
    if not BASELINE.exists():
        return set()
    keys: set[str] = set()
    for line in BASELINE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.add(line)
    return keys


def _ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，中文打印会糊成乱码；统一走 UTF-8（同 backend/scripts 约定）。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def count_migrations(versions_dir: Path) -> int:
    """真实迁移文件数：只排除目录里确实存在的 `__init__.py`。

    不能写「`glob("*.py")` 数 - 1」——那个 `-1` 默认目录里一定有 `__init__.py`；
    本仓库的 `backend/alembic/versions` 没有这个文件，减完就少算一个迁移。
    """
    return sum(1 for path in versions_dir.glob("*.py") if path.name != "__init__.py")


def _selftest() -> int:
    """自测计数口径：有没有 `__init__.py` 都不许多算 / 少算。"""
    cases: list[tuple[int, bool, int]] = [
        # (迁移文件数, 是否有 __init__.py, 期望计数)
        (3, False, 3),  # 本仓库现状：无 __init__.py；旧的「-1」会算成 2
        (2, True, 2),
        (0, False, 0),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for index, (files, has_init, expected) in enumerate(cases):
            versions = Path(tmp) / f"case{index}"
            versions.mkdir()
            if has_init:
                (versions / "__init__.py").write_text("", encoding="utf-8")
            for number in range(files):
                (versions / f"20260101_case{number}.py").write_text(
                    "revision = 'x'\n", encoding="utf-8"
                )
            actual = count_migrations(versions)
            if actual != expected:
                print(f"自测失败：case{index} 期望 {expected}，实际 {actual}")
                return 1
    print("自测通过：count_migrations 忽略存在的 __init__.py，不靠「文件数 - 1」")
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdout()
    args = sys.argv[1:] if argv is None else argv
    if "--selftest" in args:
        return _selftest()
    root = find_root()
    versions_dir = root / "backend" / "alembic" / "versions"
    problems = check(versions_dir, root)
    baseline = load_baseline()

    new = [p for p in problems if p.key not in baseline]
    known = [p for p in problems if p.key in baseline]

    count = count_migrations(versions_dir)
    for p in new:
        print(f"NEW   {p.message}")
    for p in known:
        print(f"known {p.message}")
    print(f"\n{count} 个迁移，{len(new)} 个新增问题，{len(known)} 个存量（baseline: {BASELINE.name}）")
    if new:
        print("修复新增问题，或把「有意为之」的条目写进 baseline.txt 并在 PR 里说明理由。")
        return 1
    print("单头 + 无新增应用 import + down_revision 链路完整")
    return 0


if __name__ == "__main__":
    sys.exit(main())
