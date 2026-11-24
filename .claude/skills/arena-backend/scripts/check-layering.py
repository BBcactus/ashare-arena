#!/usr/bin/env python
"""分层依赖检查（arena-backend 门禁）。

只查两件事，都是 `ruff` / `check_docs.py` 不管、但改坏了很难看出来的：

1. **domain 层不得 import 框架**：`app/<domain>/domain/**` 与 `app/shared/events/domain/**`
   出现 fastapi / sqlalchemy / asyncpg / httpx / redis 的 import 即违规。
   domain 是纯业务（见 backend/CLAUDE.md §1），一旦 import 框架就无法脱离 Web 单测。
2. **application 层不得 import 别的域的 infrastructure**：`app/<domain>/application/**`
   只能 import 本域 infrastructure 或 `app.shared`（共享内核）。
   跨域只读走 `table()` 投影、跨域写发事件（见 backend/CLAUDE.md、CONTRIBUTING.md 第 2 条）。

为什么 application → 本域 infrastructure 允许：application 是用例编排，通过 port 调
本域 adapter 是正常组合；真正要防的是「A 域用例直接摸 B 域的表 / 容器」，那会把两个域
的数据库实现焊死在一起。

用法（仓库任意目录均可，脚本自己定位根）：

    python .claude/skills/arena-backend/scripts/check-layering.py
    python .claude/skills/arena-backend/scripts/check-layering.py --write-baseline

退出码：0 = 没有**新增**违规（存量白名单见 scripts/baseline.txt）；1 = 有新增违规。
`--write-baseline` 把当前全部违规写入 baseline.txt 并退出 0（维护白名单时用，别在 CI 跑）。
"""

from __future__ import annotations

import argparse
import ast
import sys
from dataclasses import dataclass
from pathlib import Path

SCRIPT = Path(__file__).resolve()
BASELINE = SCRIPT.parent / "baseline.txt"

#: domain 层出现即违规的框架（顶层包名）。新增依赖时在这里加。
FORBIDDEN_FRAMEWORKS = {"fastapi", "sqlalchemy", "asyncpg", "httpx", "redis"}

#: 四层里真正有目录语义的层。
LAYERS = {"domain", "application", "infrastructure", "api"}

#: 共享内核：任意层 import 它都允许（它不是「别的业务域」）。
SHARED_KERNEL = "shared"

#: 没有层的顶层包，直接跳过。
SKIP_TOP = {"core"}


@dataclass(frozen=True)
class Violation:
    path: str  # 相对仓库根，正斜杠
    lineno: int
    kind: str
    detail: str

    @property
    def key(self) -> str:
        """白名单键：路径 + 被 import 的模块根，不含行号（改代码时行会漂）。"""
        return f"{self.path}::{self.detail}"


def find_root() -> Path:
    for parent in SCRIPT.parents:
        if (parent / "backend" / "app").is_dir() and (parent / ".git").exists():
            return parent
    raise SystemExit("找不到仓库根：需要同时存在 backend/app 与 .git 的祖先目录")


def classify(rel_parts: tuple[str, ...]) -> tuple[str, str] | None:
    """从相对 backend/app 的路径判断 (domain, layer)；不是四层里的文件返回 None。"""
    if not rel_parts or rel_parts[0] in SKIP_TOP:
        return None
    domain = rel_parts[0]
    for part in rel_parts[:-1]:  # 最后一段是文件名，不参与
        if part in LAYERS:
            return domain, part
    return None


def iter_imports(tree: ast.AST, rel_parts: tuple[str, ...]) -> list[tuple[str, int]]:
    """返回 (绝对模块名, 行号)。相对 import 解析成 `app.` 开头的绝对名。"""
    pkg = list(rel_parts[:-1])  # 当前文件所在包（相对 backend/app）
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module:
                    out.append((node.module, node.lineno))
                continue
            # 相对 import：level 1 = 当前包，level 2 = 上一级……
            up = node.level - 1
            if up > len(pkg):
                continue
            base = pkg[: len(pkg) - up]
            parts = ["app", *base]
            if node.module:
                parts.append(node.module)
            out.append((".".join(parts), node.lineno))
    return out


def check_file(path: Path, app_root: Path, root: Path) -> list[Violation]:
    rel_parts = path.relative_to(app_root).parts
    classified = classify(rel_parts)
    if classified is None:
        return []
    domain, layer = classified
    rel_path = path.relative_to(root).as_posix()

    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:  # 语法错误 ruff 会先报，这里只提示
        return [Violation(rel_path, exc.lineno or 0, "syntax", f"无法解析: {exc.msg}")]

    violations: list[Violation] = []
    for module, lineno in iter_imports(tree, rel_parts):
        parts = module.split(".")
        top = parts[0]

        if layer == "domain" and top in FORBIDDEN_FRAMEWORKS:
            violations.append(
                Violation(rel_path, lineno, "domain-framework", top)
            )

        if (
            layer == "application"
            and len(parts) >= 3
            and parts[0] == "app"
            and parts[2] == "infrastructure"
            and parts[1] not in (domain, SHARED_KERNEL)
        ):
            violations.append(
                Violation(rel_path, lineno, "application-cross-domain-infra", module)
            )
    return violations


def load_baseline() -> set[str]:
    if not BASELINE.exists():
        return set()
    keys: set[str] = set()
    for line in BASELINE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.add(line)
    return keys


def collect(app_root: Path, root: Path) -> list[Violation]:
    violations: list[Violation] = []
    for path in sorted(app_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        violations.extend(check_file(path, app_root, root))
    return violations


def write_baseline(violations: list[Violation]) -> None:
    lines = [
        "# 已知存量违规（baseline）：脚本只对「新增」违规退出 1。",
        "# 格式：<相对仓库根的路径>::<被 import 的模块>",
        "# 重新生成：python .claude/skills/arena-backend/scripts/check-layering.py --write-baseline",
        "# 每一条都应是「有意为之 + 有理由」；清掉一条就在 PR 里说明。",
    ]
    lines.extend(sorted({v.key for v in violations}))
    BASELINE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已写入 {BASELINE}（{len(violations)} 条）")


def _ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，中文打印会糊成乱码；统一走 UTF-8（同 backend/scripts 约定）。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="domain 框架依赖 / application 跨域 infrastructure 检查")
    parser.add_argument("--write-baseline", action="store_true", help="把当前违规写入 baseline.txt")
    parser.add_argument("--no-baseline", action="store_true", help="忽略白名单，全部按新增处理")
    args = parser.parse_args()

    root = find_root()
    app_root = root / "backend" / "app"
    violations = collect(app_root, root)

    if args.write_baseline:
        write_baseline(violations)
        return 0

    baseline = set() if args.no_baseline else load_baseline()
    new = [v for v in violations if v.key not in baseline]
    known = [v for v in violations if v.key in baseline]

    for v in new:
        print(f"NEW   {v.path}:{v.lineno}  [{v.kind}]  {v.detail}")
    for v in known:
        print(f"known {v.path}:{v.lineno}  [{v.kind}]  {v.detail}")

    print(
        f"\n{len(new)} 个新增违规, {len(known)} 个存量（baseline: {BASELINE.name}）"
    )
    if new:
        print("修复新增违规，或把「有意为之」的条目写进 baseline.txt 并在 PR 里说明理由。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
