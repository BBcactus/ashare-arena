"""changelog 段落单调性窄门禁（item 163）。

守住的口径（对应 `docs/merge-audit-2026-11-24.md` §4 的窄门禁）：
1. 基线（合并前第一父）里的 ✅ 段落，合并结果里一段都不许少；
2. 段落被改名 = 少一段（append-only 文档不改既有条目，改日期/措辞同罪）；
3. 纯新增段落、段落重排都通过（只看集合与条数，不看顺序）；
4. 同名段落出现两次而结果只剩一次，也要报（用多重集，不能退化成 set）；
5. 只看 2/3 级且以 ✅ 开头的标题——`## 六、实现进度` 这类结构标题不算一段。

真正的 git 读取用临时仓库测（不依赖本仓历史哈希），纯函数再单独覆盖边界。
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from scripts.check_changelog_monotonic import (
    DEFAULT_PATH,
    check,
    main,
    missing_sections,
    section_headings,
)

BASE = """\
---
title: 落地日志
---

# 落地日志（Changelog）

### ✅ 已落地：甲（item 1，2026-11-20）

- 内容甲

### ✅ 已落地：乙（item 2，2026-11-21）

- 内容乙

## 六、实现进度（代码）

- 不算段落
"""


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    return root


def _commit(root: Path, text: str) -> None:
    (root / DEFAULT_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / DEFAULT_PATH).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "c"], cwd=root, check=True)


def test_section_headings_only_counts_checkmark_levels() -> None:
    headings = section_headings(BASE)
    assert headings == [
        "✅ 已落地：甲（item 1，2026-11-20）",
        "✅ 已落地：乙（item 2，2026-11-21）",
    ]
    # 2 级 ✅ 同样算一段（历史条目里有 ## 级别）
    assert section_headings("## ✅ 已落地：丙（2026-11-19）") == ["✅ 已落地：丙（2026-11-19）"]
    # 非 ✅ 标题、4 级以下标题都不算
    assert section_headings("## 六、实现进度\n#### ✅ 太深\n### 📋 核查") == []


def test_eaten_section_is_reported() -> None:
    result = BASE.replace(
        "### ✅ 已落地：乙（item 2，2026-11-21）\n\n- 内容乙\n\n", ""
    )
    assert missing_sections(BASE, result) == ["✅ 已落地：乙（item 2，2026-11-21）"]


def test_renamed_section_is_reported() -> None:
    # 审计里 bccb0c81 的形态：正文还在、标题被改名，字面比对必须能看出来
    result = BASE.replace("已落地：乙（item 2，2026-11-21）", "已落地：乙项（item 2，2026-11-21）")
    assert missing_sections(BASE, result) == ["✅ 已落地：乙（item 2，2026-11-21）"]


def test_pure_addition_passes() -> None:
    result = BASE + "\n### ✅ 已落地：丙（item 3，2026-11-22）\n\n- 内容丙\n"
    assert missing_sections(BASE, result) == []


def test_reordering_passes() -> None:
    result = """\
# 落地日志（Changelog）

### ✅ 已落地：乙（item 2，2026-11-21）

- 内容乙

### ✅ 已落地：甲（item 1，2026-11-20）

- 内容甲
"""
    assert missing_sections(BASE, result) == []


def test_duplicate_section_losing_one_copy_is_reported() -> None:
    result = BASE.replace(
        "### ✅ 已落地：乙（item 2，2026-11-21）\n\n- 内容乙\n\n", ""
    ).replace(
        "### ✅ 已落地：甲（item 1，2026-11-20）",
        "### ✅ 已落地：甲（item 1，2026-11-20）\n\n- 第一份\n\n"
        "### ✅ 已落地：甲（item 1，2026-11-20）",
    )
    # 基线 1 段甲、结果 2 段甲；基线 1 段乙、结果 0 段乙 → 只报乙
    assert missing_sections(BASE, result) == ["✅ 已落地：乙（item 2，2026-11-21）"]

    # 反过来：基线有两段甲，结果只剩一段 → 报一次甲
    baseline_two = BASE.replace(
        "### ✅ 已落地：乙（item 2，2026-11-21）",
        "### ✅ 已落地：甲（item 1，2026-11-20）",
    ).replace("- 内容乙", "- 内容甲二")
    assert missing_sections(baseline_two, BASE) == ["✅ 已落地：甲（item 1，2026-11-20）"]


def test_check_eaten_section_fails_on_temp_repo(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _commit(root, BASE)
    _commit(root, BASE.replace("### ✅ 已落地：乙（item 2，2026-11-21）\n\n- 内容乙\n\n", ""))
    result = check("HEAD~1", "HEAD", root=root)
    assert not result.ok
    assert result.missing == ["✅ 已落地：乙（item 2，2026-11-21）"]
    assert result.baseline_count == 2
    assert result.result_count == 1


def test_check_pure_addition_passes_on_temp_repo(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _commit(root, BASE)
    _commit(root, BASE + "\n### ✅ 已落地：丙（item 3，2026-11-22）\n\n- 内容丙\n")
    result = check("HEAD~1", "HEAD", root=root)
    assert result.ok
    assert result.added == ["✅ 已落地：丙（item 3，2026-11-22）"]


def test_check_reports_missing_file_and_bad_commit(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _commit(root, BASE)
    # 结果里整份文档被删
    (root / DEFAULT_PATH).unlink()
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "rm"], cwd=root, check=True)
    assert check("HEAD~1", "HEAD", root=root).error

    assert check("HEAD", "no-such-ref", root=root).error
    assert check("HEAD", "HEAD", path="docs/nope.md", root=root).error


def test_main_exit_codes() -> None:
    # 同一个提交自比一定通过（不依赖具体内容）；不存在的 ref 必须非 0。
    assert main(["HEAD", "HEAD"]) == 0
    assert main(["HEAD", "definitely-not-a-ref"]) == 1
