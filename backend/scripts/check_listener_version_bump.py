#!/usr/bin/env python
"""listener 版本 bump 门禁（第 4 次漏同一坑）。

**背景**：`backend/app/agent/listener/` 是会下发到用户机器的运行包。改了包内代码
（prompt / 安装脚本 / updater 等）却不 bump `listener/__init__.py` 的 `__version__`，
已安装的 agent 会一直跑旧包：`GET /api/v1/listener/version` 看着「已是最新」，用户永远
收不到升级提示。真实事故：0.4.0 之后加了 token 上报但没 bump，`token_used` 长期为 0；
2026-12-02 又连着三次（`prompt.py` 两次、新增 `installer.py`）没有 bump。

**判据**：

1. 取基线（默认 `origin/develop`）与 HEAD 的 merge-base，列出基线到「工作区 / 暂存区」
   之间改动过的 `backend/app/agent/listener/**/*.py`；
2. 用 AST 比较改动前后（忽略注释、docstring、空白），**只改注释/docstring 不算实质改动**；
3. 有实质改动时，`listener/__init__.py` 的 `__version__` 必须同时变高；否则非 0 退出。

**为什么不看 git diff 的 `+`/`-` 行**：行级 diff 分不清「只改了一句注释」和「改了常量」，
而 prompt 正文就存在字符串字面量里（字符串改动必须 bump）——AST 比较能同时满足
「注释/docstring 不触发」与「prompt 字符串改动触发」。

用法（在 `backend/` 下）：

    python -m scripts.check_listener_version_bump                 # 工作区 vs origin/develop
    python -m scripts.check_listener_version_bump --base HEAD~3    # 指定基线
    python -m scripts.check_listener_version_bump --staged        # 只检查暂存区（pre-commit）

退出码：0 通过（无实质改动，或版本已变高）；1 该 bump 没 bump / 参数 / git 读取失败。
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: 会被打进用户运行包的 listener 源码目录（`bundle.py` 的源码收集起点）。
WATCH_DIR = "backend/app/agent/listener"
VERSION_FILE = f"{WATCH_DIR}/__init__.py"
VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)

DEFAULT_BASE = "origin/develop"


@dataclass
class Result:
    base_ref: str = DEFAULT_BASE
    base_commit: str = ""
    scope: str = "工作区"
    changed: list[str] = field(default_factory=list)
    substantive: list[str] = field(default_factory=list)
    comment_only: list[str] = field(default_factory=list)
    old_version: str = ""
    new_version: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        if self.error:
            return False
        # 没有实质改动时不需要 bump；有实质改动时版本必须变高。
        return not self.substantive or self.version_bumped

    @property
    def version_bumped(self) -> bool:
        return _is_higher(self.new_version, self.old_version)


def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _git_out(root: Path, *args: str) -> str | None:
    proc = _run_git(root, *args)
    return proc.stdout if proc.returncode == 0 else None


def _pick_base(root: Path, requested: str) -> str:
    """返回可用的基线引用。默认基线不存在时退到本地 develop/main。"""
    candidates = [requested]
    if requested == DEFAULT_BASE:
        candidates += ["develop", "main"]
    for ref in candidates:
        if _run_git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0:
            return ref
    return ""


def _merge_base(root: Path, ref: str) -> str:
    out = (_git_out(root, "merge-base", ref, "HEAD") or "").strip()
    return out.splitlines()[0] if out else ""


def _split_names(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _changed_paths(root: Path, base_commit: str, *, staged: bool) -> list[str]:
    if staged:
        paths = _git_out(root, "diff", "--cached", "--name-only", base_commit)
    else:
        paths = _git_out(root, "diff", "--name-only", base_commit)
        others = _git_out(root, "ls-files", "--others", "--exclude-standard")
        paths = "\n".join(filter(None, [paths, others]))
    return sorted(set(_split_names(paths or "")))


def _is_listener_source(path: str) -> bool:
    return path.startswith(f"{WATCH_DIR}/") and path.endswith(".py")


def _source_at(root: Path, rev: str, path: str) -> str | None:
    """读取某版本的文件；`rev=""` 表示工作区，`rev=":0"` 表示暂存区。"""
    if rev == "":
        target = root / path
        return target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
    out = _git_out(root, "show", f"{rev}:{path}")
    return out


def _strip_docstrings(tree: ast.AST) -> None:
    """去掉模块/类/函数开头的 docstring 语句，让「只改文档字符串」不算实质改动。"""
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, holders) or not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            node.body = node.body[1:] or [ast.Pass()]


def semantic_fingerprint(source: str) -> str:
    """源码的语义指纹：忽略注释、docstring、空白与行号。

    解析失败时退化成原文（保守：宁可要求 bump，也不漏掉真实改动）。
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return f"<unparsed>\n{source}"
    _strip_docstrings(tree)
    return ast.dump(tree, include_attributes=False)


def is_comment_only_change(old: str, new: str) -> bool:
    return semantic_fingerprint(old) == semantic_fingerprint(new)


def parse_version(text: str) -> str:
    match = VERSION_RE.search(text)
    return match.group(1) if match else ""


def version_key(version: str) -> tuple[int, ...] | None:
    parts = version.split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def _is_higher(new: str, old: str) -> bool:
    """新版本是否高于旧版本；非纯数字版本退化成「不同即视为 bump」。"""
    if not new or not old or new == old:
        return False
    new_key, old_key = version_key(new), version_key(old)
    if new_key is not None and old_key is not None:
        return new_key > old_key
    return True


def evaluate(root: Path = REPO_ROOT, base: str = DEFAULT_BASE, *, staged: bool = False) -> Result:
    result = Result(base_ref=base)
    result.scope = "暂存区" if staged else "工作区"
    base_ref = _pick_base(root, base)
    if not base_ref:
        result.error = f"找不到基线提交 {base!r}（先 git fetch origin，或用 --base 指定）"
        return result
    result.base_ref = base_ref
    base_commit = _merge_base(root, base_ref)
    if not base_commit:
        result.error = f"无法计算 {base_ref} 与 HEAD 的 merge-base"
        return result
    result.base_commit = base_commit

    result.changed = [
        path for path in _changed_paths(root, base_commit, staged=staged) if _is_listener_source(path)
    ]
    if not result.changed:
        return result

    for path in result.changed:
        old = _source_at(root, base_commit, path)
        new = _source_at(root, ":0" if staged else "", path)
        if old is None or new is None:
            # 新增/删除文件一定是实质改动。
            result.substantive.append(path)
        elif is_comment_only_change(old, new):
            result.comment_only.append(path)
        else:
            result.substantive.append(path)

    old_text = _source_at(root, base_commit, VERSION_FILE)
    new_text = _source_at(root, ":0" if staged else "", VERSION_FILE)
    result.old_version = parse_version(old_text or "")
    result.new_version = parse_version(new_text or "")
    if not result.old_version or not result.new_version:
        result.error = f"读不到 {VERSION_FILE} 的 __version__（基线或工作区缺文件/格式不对）"
    return result


def render(result: Result) -> str:
    if result.error:
        return f"[ERROR] {result.error}"
    if not result.changed:
        return f"[OK] {result.base_ref}..{result.scope}没有改动 listener 包，跳过版本检查。"

    lines = [
        f"listener 版本门禁：{result.base_ref} ({result.base_commit[:8]})..{result.scope}",
        (
            f"  改动 {len(result.changed)} 个 listener 源文件：实质 {len(result.substantive)}，"
            f"仅注释/docstring {len(result.comment_only)}"
        ),
    ]
    if result.comment_only:
        lines.append("  仅注释/docstring（不要求 bump）：")
        lines.extend(f"    - {path}" for path in result.comment_only)
    if not result.substantive:
        lines.append("[OK] 没有实质代码改动，不要求 bump __version__。")
        return "\n".join(lines)

    lines.append("  实质改动：")
    lines.extend(f"    - {path}" for path in result.substantive)
    lines.append(f"  __version__：{result.old_version or '?'} → {result.new_version or '?'}")
    if result.version_bumped:
        lines.append("[OK] listener 有实质改动，__version__ 已同步提升。")
    else:
        lines.append(
            "[FAIL] listener 包有实质改动，但 __version__ 没有提升。"
            f"请改 {VERSION_FILE} 的 __version__（当前 {result.new_version or '?'}）。"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="改了 listener 包就必须 bump __version__（忽略纯注释/docstring 改动）"
    )
    parser.add_argument(
        "--base", default=DEFAULT_BASE, help=f"基线提交（默认 {DEFAULT_BASE}）"
    )
    parser.add_argument(
        "--staged", action="store_true", help="只比较暂存区（pre-commit 用），默认比较工作区"
    )
    parser.add_argument(
        "--root", type=Path, default=REPO_ROOT, help="仓库根目录（测试用，默认脚本所在仓）"
    )
    args = parser.parse_args(argv)

    result = evaluate(args.root, args.base, staged=args.staged)
    ok = result.ok
    print(render(result), file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
