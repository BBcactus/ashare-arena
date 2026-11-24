#!/usr/bin/env python
"""「缺数据兜底成值」检查（arena-data 门禁）。

只查 marketdata 的**采集 / 查询路径**（`application/**` 与 `infrastructure/**`），
抓两类把「拿不到」写成 0 的写法：

1. **parse-zero**：解析函数返回 None 后用 `or 0` / `or Decimal(0)` 兜底。
   典型 `_dec(row.get("f62")) or Decimal(0)`——上游字段缺失时，库里就多了一个
   看起来正常的 0，下游无从分辨「真的是 0」还是「没采到」。
2. **upstream-get-zero**：直接对上游字段做 `.get("x") or 0`，且键名像观测值
   （price / amount / close / net / pct / count …）。

为什么只看这两类：`sum(..., Decimal(0))` 是累加初值、`dict.get(k, 0) + 1` 是计数器、
`key=lambda x: x or 0` 只是排序——它们不把缺失写进结果。脚本**不扫**这些
（盲区见 SKILL.md「check-gap 的边界」）。

用法（仓库任意目录均可，脚本自己定位根）：

    python .claude/skills/arena-data/scripts/check-gap.py
    python .claude/skills/arena-data/scripts/check-gap.py --write-baseline
    python .claude/skills/arena-data/scripts/check-gap.py --no-baseline

退出码：0 = 没有**新增**兜底点（存量白名单见 scripts/baseline-gap.txt）；1 = 有新增。
`--write-baseline` 把当前全部命中写入白名单并退出 0（维护时用，别在 CI 跑）。
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SCRIPT = Path(__file__).resolve()
BASELINE = SCRIPT.parent / "baseline-gap.txt"

#: 扫描范围：相对 backend/app 的子目录。改范围要同步 SKILL.md 的「边界」一节。
SCAN_DIRS = (
    Path("marketdata") / "application",
    Path("marketdata") / "infrastructure",
)

#: 解析函数：返回 Optional[数值]，调用方用 `or 0` 就等于「缺了当 0」。
PARSE_FUNCS = {"_dec", "_num", "_int", "_float", "_ratio", "_to_decimal"}

#: 键名看起来是「观测值」才报；`total` / `page` 等分页元数据另有排除表。
DATA_KEY = re.compile(
    r"(price|amount|volume|open|high|low|close|net|flow|pct|rate|ratio|share|"
    r"seal|turnover|change|buy|sell|count|days|times|value)$",
    re.IGNORECASE,
)

#: 分页 / 标识类键：缺了当 0 不影响观测值语义（`total` 缺失 = 没有下一页）。
META_KEYS = {
    "total",
    "page",
    "pages",
    "seq",
    "unread",
    "size_bytes",
    "resume_limit",
    "limit",
    "seconds",
}


@dataclass(frozen=True)
class Hit:
    path: str  # 相对仓库根，正斜杠
    lineno: int
    rule: str
    snippet: str  # 单行化后的源码片段，用于可读输出
    key: str  # 白名单键：路径 + 规范化片段（不含行号，允许行号漂移）

    @property
    def one_line(self) -> str:
        return self.snippet.replace("\n", " ").strip()


def find_root() -> Path:
    for parent in SCRIPT.parents:
        if (parent / "backend" / "app").is_dir() and (parent / ".git").exists():
            return parent
    raise SystemExit("找不到仓库根：需要同时存在 backend/app 与 .git 的祖先目录")


def _is_zero(node: ast.AST) -> bool:
    """`0` / `0.0` / `Decimal(0)` 都算「兜底成值」。"""
    if isinstance(node, ast.Constant):
        return node.value == 0 and not isinstance(node.value, bool)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Decimal"
        and len(node.args) == 1
    ):
        return _is_zero(node.args[0])
    return False


def _is_parse_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in PARSE_FUNCS
    )


def _parse_arg_key(node: ast.Call) -> str | None:
    """`_int(row.get("total"))` -> "total"；非 `.get()` 入参返回 None。"""
    arg = node.args[0] if node.args else None
    if (
        isinstance(arg, ast.Call)
        and isinstance(arg.func, ast.Attribute)
        and arg.func.attr == "get"
    ):
        return _get_key(arg)
    return None


def _get_key(node: ast.Call) -> str | None:
    first = node.args[0] if node.args else None
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


class _Collector(ast.NodeVisitor):
    """遍历一个文件，收集两类命中；`key=` 排序参数里的 `or 0` 不计。"""

    def __init__(self, source: str, rel_path: str, lineno_of: dict[int, str]) -> None:
        self.source = source
        self.rel_path = rel_path
        self.lineno_of = lineno_of
        self.hits: list[Hit] = []
        self._in_sort_key = 0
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

    def visit_Call(self, node: ast.Call) -> None:
        # sorted(..., key=lambda r: r.get("x") or 0) 只是排序，不写结果。
        sort_key = any(kw.arg == "key" for kw in node.keywords)
        if sort_key:
            self._in_sort_key += 1
        self.generic_visit(node)
        if sort_key:
            self._in_sort_key -= 1

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        if isinstance(node.op, ast.Or) and not self._in_sort_key and len(node.values) >= 2:
            left, right = node.values[0], node.values[1]
            if _is_zero(right):
                rule: str | None = None
                if _is_parse_call(left) and _parse_arg_key(left) not in META_KEYS:
                    rule = "parse-zero"
                elif (
                    isinstance(left, ast.Call)
                    and isinstance(left.func, ast.Attribute)
                    and left.func.attr == "get"
                ):
                    key = _get_key(left)
                    if key and key not in META_KEYS and DATA_KEY.search(key):
                        rule = "upstream-get-zero"
                if rule:
                    self._add(node, rule)
        self.generic_visit(node)

    def _add(self, node: ast.AST, rule: str) -> None:
        line = node.lineno
        snippet = self.lineno_of.get(line, "")
        try:
            segment = ast.get_source_segment(self.source, node)
        except Exception:  # noqa: BLE001 —— ast 对损坏/拼接源码会抛各种异常，退回整行即可
            segment = None
        if segment:
            snippet = segment
        normalized = re.sub(r"\s+", " ", snippet).strip()
        scope = ".".join(self._scope) or "<module>"
        occurrence = self._seen.get((scope, normalized), 0) + 1
        self._seen[(scope, normalized)] = occurrence
        self.hits.append(
            Hit(
                path=self.rel_path,
                lineno=line,
                rule=rule,
                snippet=normalized,
                # 键带函数作用域与同片段序号：不同函数里长得一样的兜底行不会互相顶替，
                # 行号漂移（上方加删代码）也不会把白名单冲掉。
                key=f"{self.rel_path}::{scope}::{normalized}#{occurrence}",
            )
        )


def _lines(source: str) -> dict[int, str]:
    return {i: line for i, line in enumerate(source.splitlines(), start=1)}


def scan_file(path: Path, root: Path) -> list[Hit]:
    rel = path.relative_to(root).as_posix()
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (UnicodeDecodeError, SyntaxError) as exc:
        print(f"WARN  {rel}: 无法解析（{exc}），已跳过", file=sys.stderr)
        return []
    collector = _Collector(source, rel, _lines(source))
    collector.visit(tree)
    return collector.hits


def collect(root: Path) -> list[Hit]:
    app = root / "backend" / "app"
    hits: list[Hit] = []
    for scan_dir in SCAN_DIRS:
        target = app / scan_dir
        if not target.is_dir():
            continue
        for path in sorted(target.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            hits.extend(scan_file(path, root))
    return hits


def load_baseline() -> set[str]:
    if not BASELINE.exists():
        return set()
    keys: set[str] = set()
    for line in BASELINE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.add(line)
    return keys


def write_baseline(hits: list[Hit]) -> None:
    lines = [
        "# arena-data check-gap 的已知存量白名单（baseline）",
        "#",
        "# 为什么有这份文件：clean 的 develop 上，marketdata 采集/查询路径里已有若干",
        "# 「缺数据当 0」的写法（东财解析器占位、库读回填、新浪板块缺字段）。本片只做",
        "# 骨架与门禁，不改业务代码，所以先白名单化，脚本只对「新增」退出 1。",
        "#",
        "# 每一条都应是「有意为之 + 有理由」；清掉一条就在 PR 里说明，别静默删。",
        "# 格式：<路径>::<函数作用域>::<单行化源码片段>#<同片段序号>（不含行号，允许行号漂移）",
        "# 重新生成：python .claude/skills/arena-data/scripts/check-gap.py --write-baseline",
    ]
    lines.extend(sorted({h.key for h in hits}))
    BASELINE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已写入 {BASELINE}（{len({h.key for h in hits})} 条）")


def _ensure_utf8_stdout() -> None:
    """Windows 控制台默认 GBK，中文打印会糊成乱码；统一走 UTF-8。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _ensure_utf8_stdout()
    parser = argparse.ArgumentParser(description="扫描「缺数据兜底成 0」的采集/查询写法")
    parser.add_argument("--write-baseline", action="store_true", help="把当前命中写入 baseline-gap.txt")
    parser.add_argument("--no-baseline", action="store_true", help="忽略白名单，全部按新增处理")
    args = parser.parse_args()

    root = find_root()
    hits = collect(root)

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

    print(f"\n{len(new)} 个新增兜底点，{len(known)} 个存量（baseline: {BASELINE.name}）")
    if new:
        print("改成 None + gap（见 docs/data-bootstrap.md、docs/data-source-adapter.md），")
        print("或把「有意为之」的条目写进 baseline-gap.txt 并在 PR 里说明理由。")
        return 1
    print("采集/查询路径没有新增「缺数据当 0」")
    return 0


if __name__ == "__main__":
    sys.exit(main())
