#!/usr/bin/env python
"""单位口径检查（arena-data 门禁）——**不是**通用检查器。

仓库唯一正确口径：**ratio**。`0.2` = 20%，`*_pct` 字段一律存 ratio
（`docs/standards/api-contract.md` §5）。这个脚本只做三件静态能做的事：

1. **raw-pct**：`*_pct` 名字的字典键 / 构造参数，值直接来自 `_dec(...)` / `_num(...)`
   这类上游解析函数，且**没有** `/ 100`、没有走 `_ratio()`。
   命中说明「百分比原样出库」，前端按 ratio 格式化会放大 100 倍。
2. **pct-x100**：`*_pct` 名字的值里出现 `* 100`。可能是「出口转百分数」的遗留，
   也可能是把 ratio 再乘一次；静态只能提示，需人看上下文。
3. **comment-ratio**：注释写「ratio / 比例 / 比率」，值却是裸百分数或 `* 100`。
   这是历史上最容易骗过 review 的写法。

做不到静态判定的（数据流跨函数、`/100` 两次、DB 列里混存），脚本**不猜**，
只把已知点位列在 `scripts/points.txt` 里（每条带文件+符号+原因），
`points.txt` 里文件已消失会打印 `stale` 提醒——那通常意味着「存量已清理，删掉这条」。

用法：

    python .claude/skills/arena-data/scripts/check-units.py
    python .claude/skills/arena-data/scripts/check-units.py --write-baseline
    python .claude/skills/arena-data/scripts/check-units.py --no-baseline

退出码：0 = 没有新增命中；1 = 有新增。`--write-baseline` 只给维护者用。
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

SCRIPT = Path(__file__).resolve()
BASELINE = SCRIPT.parent / "baseline-units.txt"
POINTS = SCRIPT.parent / "points.txt"

#: 静态扫描范围。**只扫适配器层**：`_dec()` 在适配器里通常解析远程百分数，
#: 在 application / repository 里却只是把库里已是 ratio 的 Decimal 转成 float
#: （`sector_member_quotes.py` 的 `"change_pct": _num(row.get("change_pct"))`）。
#: 两者 AST 长得一样，静态分不开，所以宁可窄：非适配器路径靠人核 + points.txt。
SCAN_DIR = Path("backend") / "app" / "marketdata" / "infrastructure"
SKIP_FILES = re.compile(r"(^|/)(sync_repository|db_\w+|registry|container)\.py$")

#: 已知的旧文件名：存在即命中。2026-11-24 已随「与外部研究项目切割」删除，
#: 这里保留探测，防止旧分支/回滚把百分数口径带回来。
LEGACY_FILES = {
    "backend/scripts/import_from_longtou.py": "旧研究项目导入脚本：flows/sector-flow/lhb/overseas 存百分数",
}

#: 只认 `_pct`。`volume_ratio` / `seal_ratio` / `net_flow_ratio` 是量比/封单比/
#: 净流入占比，本来就以 ratio 表达，不是「百分比字段」。
PCT_NAME = re.compile(r"_pct$", re.IGNORECASE)
RAW_PARSE_FUNCS = {"_dec", "_num", "_float", "_int", "_to_decimal"}
RATIO_FUNCS = {"_ratio", "_percent_to_ratio", "normalize_premium_ratio"}
RATIO_WORDS = ("ratio", "比例", "比率", "占比")


@dataclass(frozen=True)
class Hit:
    path: str
    lineno: int
    rule: str
    snippet: str
    key: str

    @property
    def one_line(self) -> str:
        return self.snippet.replace("\n", " ").strip()


def find_root() -> Path:
    for parent in SCRIPT.parents:
        if (parent / "backend" / "app").is_dir() and (parent / ".git").exists():
            return parent
    raise SystemExit("找不到仓库根：需要同时存在 backend/app 与 .git 的祖先目录")


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _is_hundred(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return node.value == 100
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Decimal"
        and len(node.args) == 1
        and _is_hundred(node.args[0])
    )


def _has_div100(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.BinOp)
        and isinstance(child.op, ast.Div)
        and _is_hundred(child.right)
        for child in ast.walk(node)
    )


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _is_raw_pct(node: ast.AST) -> bool:
    """值是否像「原样百分数」。

    * `str(_dec(...))` / `_dec(...)` -> True（只认远程解析入参：下标或 `.get()`）
    * `_ratio(...)` / `... / 100` -> False
    * `... * 100` -> True（另一种百分数写法，单独报 pct-x100）
    * 三元 / `or` 表达式递归看各分支
    """
    if isinstance(node, ast.IfExp):
        return _is_raw_pct(node.body) or _is_raw_pct(node.orelse)
    if isinstance(node, ast.BoolOp):
        return any(_is_raw_pct(v) for v in node.values)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Div):
            return False
        return isinstance(node.op, ast.Mult) and (_is_hundred(node.left) or _is_hundred(node.right))
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name in RATIO_FUNCS:
            return False
        if name == "str" and node.args:
            return _is_raw_pct(node.args[0])
        if name in RAW_PARSE_FUNCS:
            return _looks_remote(node) and not _has_div100(node)
        return False
    return False


def _looks_remote(node: ast.Call) -> bool:
    """解析入参来自远程载荷（`parts[9]` / `row.get("f3")`），而不是本地常量。"""
    arg = node.args[0] if node.args else None
    return isinstance(arg, ast.Subscript) or (
        isinstance(arg, ast.Call)
        and isinstance(arg.func, ast.Attribute)
        and arg.func.attr == "get"
    )


def _is_pct_x100(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.BinOp)
        and isinstance(child.op, ast.Mult)
        and (_is_hundred(child.left) or _is_hundred(child.right))
        for child in ast.walk(node)
    )


def _comments(source: str) -> dict[int, str]:
    out: dict[int, str] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                out[tok.start[0]] = tok.string
    except (tokenize.TokenError, IndentationError):
        pass
    return out


def _nearby_comment(comments: dict[int, str], lineno: int) -> str:
    """同一行或紧邻上一行的注释（跳过空行不好做，就取上一行）。"""
    return (comments.get(lineno, "") + " " + comments.get(lineno - 1, "")).strip()


class _Collector(ast.NodeVisitor):
    def __init__(self, source: str, rel_path: str, lines: dict[int, str], comments: dict[int, str]) -> None:
        self.source = source
        self.rel_path = rel_path
        self.lines = lines
        self.comments = comments
        self.hits: list[Hit] = []
        self._scope: list[str] = []
        self._seen: dict[tuple[str, str], int] = {}

    def _visit_scoped(self, node: ast.AST, name: str) -> None:
        self._scope.append(name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scoped(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scoped(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scoped(node, node.name)

    def visit_Dict(self, node: ast.Dict) -> None:
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                self._check_named(key.value, value, getattr(key, "lineno", node.lineno))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        for kw in node.keywords:
            if kw.arg:
                self._check_named(kw.arg, kw.value, getattr(kw.value, "lineno", node.lineno))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._check_named(
                    target.id, node.value, getattr(target, "lineno", node.lineno), is_assignment=True
                )
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and node.value is not None:
            self._check_named(
                node.target.id, node.value, getattr(node.target, "lineno", node.lineno),
                is_assignment=True,
            )
        self.generic_visit(node)

    def _check_named(self, name: str, value: ast.AST, lineno: int, *, is_assignment: bool = False) -> None:
        if not PCT_NAME.search(name):
            return

        raw = _is_raw_pct(value)
        x100 = _is_pct_x100(value)
        comment = _nearby_comment(self.comments, lineno)
        says_ratio = any(word in comment.lower() for word in RATIO_WORDS)

        rule: str | None = None
        if says_ratio and (raw or x100):
            # 注释与值矛盾优先报，因为 review 时最容易被注释带偏。
            rule = "comment-ratio"
        elif is_assignment:
            # 局部变量常是「先取百分数、下一行 /100」的中间值（tencent.change_pct），
            # 只看注释矛盾，不按输出违规报。
            rule = None
        elif x100:
            rule = "pct-x100"
        elif raw:
            rule = "raw-pct"

        if rule:
            self._add(lineno, rule, name)

    def _add(self, lineno: int, rule: str, name: str) -> None:
        line = self.lines.get(lineno, "")
        normalized = re.sub(r"\s+", " ", line).strip()
        scope = ".".join(self._scope) or "<module>"
        occurrence = self._seen.get((scope, normalized), 0) + 1
        self._seen[(scope, normalized)] = occurrence
        self.hits.append(
            Hit(
                path=self.rel_path,
                lineno=lineno,
                rule=rule,
                snippet=f"{name}: {normalized}",
                key=f"{self.rel_path}::{scope}::{normalized}#{occurrence}",
            )
        )


def scan_file(path: Path, root: Path) -> list[Hit]:
    rel = path.relative_to(root).as_posix()
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (UnicodeDecodeError, SyntaxError) as exc:
        print(f"WARN  {rel}: 无法解析（{exc}），已跳过", file=sys.stderr)
        return []
    lines = {i: line for i, line in enumerate(source.splitlines(), start=1)}
    collector = _Collector(source, rel, lines, _comments(source))
    collector.visit(tree)
    return collector.hits


def scan(root: Path) -> tuple[list[Hit], set[str]]:
    hits: list[Hit] = []
    notes: set[str] = set()

    for rel, why in LEGACY_FILES.items():
        if (root / rel).exists():
            notes.add(f"legacy {rel}: {why}（已知违规区，文件仍存在）")

    target = root / SCAN_DIR
    if target.is_dir():
        for path in sorted(target.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            if "__pycache__" in path.parts or SKIP_FILES.search(rel):
                continue
            hits.extend(scan_file(path, root))
    return hits, notes


def load_baseline() -> set[str]:
    if not BASELINE.exists():
        return set()
    return {
        line.strip()
        for line in BASELINE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


def write_baseline(hits: list[Hit]) -> None:
    lines = [
        "# arena-data check-units 的已知存量白名单（baseline）",
        "#",
        "# 本片不改业务代码，clean develop 上的已知单位问题先白名单化；",
        "# 脚本只对「新增」退出 1。清掉一条就在 PR 里说明，别静默删。",
        "#",
        "# 白名单之外还有 scripts/points.txt：静态查不出的点位，人工维护。",
        "# 格式：<路径>::<函数作用域>::<单行化源码片段>#<同片段序号>（不含行号）",
        "# 重新生成：python .claude/skills/arena-data/scripts/check-units.py --write-baseline",
    ]
    lines.extend(sorted({h.key for h in hits}))
    BASELINE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已写入 {BASELINE}（{len({h.key for h in hits})} 条）")


def print_points(root: Path) -> None:
    """打印人工维护的已知点位；文件消失只提醒，不失败。"""
    if not POINTS.exists():
        print(f"points: 未找到 {POINTS.name}（跳过人工点位清单）")
        return
    print("已知点位（points.txt，静态查不出，需人核）：")
    for raw in POINTS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        path_part = line.split("|", 1)[0].strip()
        status = "OK" if (root / path_part.split("::", 1)[0]).exists() else "stale"
        print(f"  [{status}] {line}")
        if status == "stale":
            print("         ^ 文件已不存在：存量可能已清理，请更新 points.txt")


def main() -> int:
    _ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="检查 ratio / 百分数口径（范围有限，见模块 docstring）")
    parser.add_argument("--write-baseline", action="store_true", help="把当前命中写入 baseline-units.txt")
    parser.add_argument("--no-baseline", action="store_true", help="忽略白名单，全部按新增处理")
    args = parser.parse_args()

    root = find_root()
    hits, notes = scan(root)

    if args.write_baseline:
        write_baseline(hits)
        return 0

    baseline = set() if args.no_baseline else load_baseline()
    new = [h for h in hits if h.key not in baseline]
    known = [h for h in hits if h.key in baseline]

    for hit in new:
        print(f"NEW   {hit.path}:{hit.lineno}  [{hit.rule}]  {hit.one_line}")
    for hit in known:
        print(f"known {hit.path}:{hit.lineno}  [{hit.rule}]  {hit.one_line}")
    for note in sorted(notes):
        print(f"NOTE  {note}")

    print_points(root)
    print(f"\n{len(new)} 个新增单位疑点，{len(known)} 个存量（baseline: {BASELINE.name}）")
    print("正确口径：ratio（0.2 = 20%），解析处百分数 / 100，缺失返回 None + gap。")
    if new or notes:
        print("见 docs/standards/api-contract.md §5 与 reference/units.md。")
        return 1
    print("未发现新增单位违规")
    return 0


if __name__ == "__main__":
    sys.exit(main())
