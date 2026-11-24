#!/usr/bin/env python
"""changelog 段落单调性窄门禁（item 163）。

**背景**：`docs/changelog.md` 是 append-only 文档。真实事故 `e0223bb`：feature 分支基于
更早的分支点、带着旧版 changelog 合回 develop 时，git 判「无冲突」直接取 feature 侧版本，
develop 上新增的 item 117 / item 130 两整段被整体覆盖（`535c538` 才补回）。

**判据**（只查这一件、也只抓这一种形态）：以合并前第一父（`develop`）的段落标题集合为
基线，合并结果里这份集合必须只增不减：

- 标题被吃掉 → 失败；
- 标题被改名（含改日期、改措辞）→ 失败；
- 纯新增段落 → 通过；
- 段落顺序变了 → 通过（集合比较，不看顺序）。

「段落」= 2/3 级标题且以 ✅ 开头的条目（`## ✅` / `### ✅`）。解析逻辑复用
`scripts/audit_merges.py` 的 `parse_headings`，不在这里另写一份 regex。

**为什么是窄门禁**：全量逐行审计的候选误报率 95%（见 `docs/merge-audit-2026-11-24.md` §4），
不能阻塞合并；本脚本只覆盖「append-only 文档不许少段」，遍历一次只有 2 次 `git show`，
便宜且命中就是真问题（改名会误报，人工 10 秒能判）。

用法（在 `backend/` 下）：

    python -m scripts.check_changelog_monotonic                  # origin/develop vs HEAD
    python -m scripts.check_changelog_monotonic HEAD^1 HEAD      # 合并后按第一父核对
    python -m scripts.check_changelog_monotonic <base> <result> --path docs/changelog.md

退出码：0 通过；1 有段落缺失 / 参数或 git 读取失败（失败原因打到 stderr）。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from scripts.audit_merges import ROOT, parse_headings

DEFAULT_BASELINE = "origin/develop"
DEFAULT_RESULT = "HEAD"
DEFAULT_PATH = "docs/changelog.md"

#: 只把带 ✅ 的 2/3 级标题当成「已落地段落」；`## 六、实现进度` 这类结构性标题不算一段。
SECTION_LEVELS = (2, 3)
SECTION_MARKER = "✅"


@dataclass
class CheckResult:
    path: str
    baseline: str
    result: str
    baseline_count: int = 0
    result_count: int = 0
    added: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error and not self.missing


def section_headings(text: str | None) -> list[str]:
    """提取 append-only 段落标题（2/3 级 + ✅），保持文件内出现顺序。"""
    return [
        heading
        for level, heading in parse_headings(text)
        if level in SECTION_LEVELS and heading.startswith(SECTION_MARKER)
    ]


def missing_sections(baseline_text: str | None, result_text: str | None) -> list[str]:
    """基线里有、结果里不够数的段落标题。

    按**多重集**比较：同名段落出现两次而结果只剩一次，也算少了一段（set 比较会漏）。
    返回顺序与基线文件顺序一致，方便人按段落位置排查。
    """
    baseline = section_headings(baseline_text)
    remaining = Counter(section_headings(result_text))
    missing: list[str] = []
    for heading in baseline:
        if remaining[heading] > 0:
            remaining[heading] -= 1
        else:
            missing.append(heading)
    return missing


def added_sections(baseline_text: str | None, result_text: str | None) -> list[str]:
    """结果里的新增段落（仅用于输出提示，不参与判定）。"""
    baseline = Counter(section_headings(baseline_text))
    added: list[str] = []
    for heading in section_headings(result_text):
        if baseline[heading] > 0:
            baseline[heading] -= 1
        else:
            added.append(heading)
    return added


def read_commit_text(root: Path, rev: str, path: str) -> str | None:
    """读取某提交里的文件文本；提交或文件不存在时返回 None（由调用方区分）。"""
    proc = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def commit_exists(root: Path, rev: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode == 0


def check(
    baseline: str = DEFAULT_BASELINE,
    result: str = DEFAULT_RESULT,
    path: str = DEFAULT_PATH,
    root: Path = ROOT,
) -> CheckResult:
    """比较两个提交里的 append-only 文档，返回缺失段落清单。"""
    out = CheckResult(path=path, baseline=baseline, result=result)
    for label, rev in (("基线", baseline), ("结果", result)):
        if not commit_exists(root, rev):
            out.error = f"{label}提交不存在：{rev}"
            return out
    baseline_text = read_commit_text(root, baseline, path)
    if baseline_text is None:
        # 基线里没有这个文件 → 没有可丢的段落；但它通常是路径写错了，明确告警。
        out.error = f"{path} 在基线 {baseline} 里不存在（检查路径/分支是否正确）"
        return out
    result_text = read_commit_text(root, result, path)
    if result_text is None:
        out.error = f"{path} 在结果 {result} 里不存在（整份文档被删？）"
        return out
    out.baseline_count = len(section_headings(baseline_text))
    out.result_count = len(section_headings(result_text))
    out.missing = missing_sections(baseline_text, result_text)
    out.added = added_sections(baseline_text, result_text)
    return out


def render(result: CheckResult) -> str:
    if result.error:
        return f"[ERROR] {result.error}"
    lines = [
        (
            f"{result.path}：基线 {result.baseline} {result.baseline_count} 段 → "
            f"结果 {result.result} {result.result_count} 段（新增 {len(result.added)} 段）"
        )
    ]
    if result.missing:
        lines.append(f"[FAIL] 合并结果里少了 {len(result.missing)} 段（append-only 文档只增不减）：")
        lines.extend(f"  - {heading}" for heading in result.missing)
        lines.append("  处理：两侧都保留、按时间升序重排，不要用一侧的旧版本覆盖另一侧。")
    else:
        lines.append("[OK] 原有段落一段不少（顺序变化不算）。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="changelog 段落单调性检查：合并结果的段落标题必须覆盖基线（只增不减）"
    )
    parser.add_argument("baseline", nargs="?", default=DEFAULT_BASELINE,
                        help=f"基线提交（合并前第一父，默认 {DEFAULT_BASELINE}）")
    parser.add_argument("result", nargs="?", default=DEFAULT_RESULT,
                        help=f"要检查的提交（默认 {DEFAULT_RESULT}）")
    parser.add_argument("--path", default=DEFAULT_PATH, help=f"append-only 文档路径（默认 {DEFAULT_PATH}）")
    args = parser.parse_args(argv)

    result = check(args.baseline, args.result, args.path)
    text = render(result)
    print(text, file=sys.stderr if not result.ok else sys.stdout)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
