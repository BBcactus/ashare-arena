#!/usr/bin/env python
"""合并丢改动审计（只读仓库历史）。

背景：派发出的修改在合并时可能被冲突解决「顶掉」，事后很难发现。丢改动有两侧：

- **feature 侧（P2）**：分支新增的内容没进合并结果；
- **into 侧（P1）**：目标分支在分支点之后新增的内容，被「直接采用 feature 的旧版本」
  整体覆盖。真实案例：`e0223bb` 合并 item 129 时，把 develop 上的 item 117 与
  item 130 两段 `docs/changelog.md` 整段顶掉（feature 分支基于更早的 `b970de8`，
  changelog 是旧版），后来 `535c538` 才补回。只查 feature 侧会漏掉这种主要形态。

判定口径：对每个合并提交 M（父 P1、P2）：
1. base = merge-base(P1, P2)，分别取 P1、P2 相对 base 的新增行；
2. 检查这些行在 M 里是否还在（空白规范化后逐行比较，并回查 M 的整文件）；
3. 不在的再退化到三条「语义等价」规则：
   - 近似行：与 M 的新增行 difflib 相似度 >= 阈值（行被改写但内容还在）；
   - 符号名仍在：代码行的标识符全部还能在 M 的文件里找到（重排/换写法）；
   - 表格行改写：Markdown 表格行里的反引号 key（工具名/路由/字段）都还在 M 里；
4. append-only 文档（docs/changelog.md 与历史审计报告）按段落标题判定，
   避免「整段被重排/合并到别处」产生逐行噪声；
5. 剩下的才算候选丢失，并回查审计分支 tip：已补回 / 未补回 / 文件已删除。
   同时记录该行是否也在另一父提交里（两边都有却被合并删掉 = 高置信度真丢）。

只把候选丢失写进 docs/merge-audit-<date>.md（含合并提交、丢失侧、摘要、补回状态）。

用法：
  python backend/scripts/audit_merges.py                    # origin/develop 最近 200 个合并
  python backend/scripts/audit_merges.py --since 2026-11-23  # 只扫某日期之后的合并
  python backend/scripts/audit_merges.py --max-merges 80
  python backend/scripts/audit_merges.py --range 605f634~80..605f634
  python backend/scripts/audit_merges.py --json /tmp/merge-audit.json --verbose

退出码：0 正常；2 存在未补回丢失（仅 --fail-on-missing 时）。
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REF = "origin/develop"

# append-only 文档：逐行判断会因「按时间升序重排」「整段重写」大量误报，改按标题判定。
APPEND_ONLY_NAMES = {"docs/changelog.md"}
APPEND_ONLY_PATTERNS = (re.compile(r"^docs/merge-audit-\d{4}-\d{2}-\d{2}\.md$"),)

# 二进制/生成物/锁文件不参与审计（无法按行比较，且变化不代表意图丢失）。
SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".webp", ".woff", ".woff2",
    ".ttf", ".eot", ".pdf", ".zip", ".gz", ".lock", ".log", ".csv", ".parquet",
    ".xlsx", ".xls", ".mp4",
}
SKIP_NAMES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock"}

# 代码文件才做「符号名仍在」判定；markdown/纯文本只做近似行判定。
CODE_SUFFIXES = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue",
    ".css", ".scss", ".html", ".sql", ".toml", ".yaml", ".yml",
    ".ps1", ".sh", ".json",
}

MIN_LINE_LEN = 8
# 代码里的短行（`if preset` / `detail={` / `table: str`）几乎没有信息量，
# 逐行比较只会制造噪声：要求「行长 >= 12」或「含一个 >= 7 字符的标识符」才判定。
CODE_MIN_LINE_LEN = 12
FUZZY_RATIO = 0.92
HEADING_FUZZY_RATIO = 0.90
BODY_COVERAGE_WARN = 0.30

_DIFF_PATH_RE = re.compile(r"^diff --git a/(.+) b/(.+)$")
_WS_RE = re.compile(r"\s+")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(\S.*)$")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{4,}")
_TABLE_TOKEN_RE = re.compile(r"`([^`]{4,})`")
_IDENT_STOP = {
    "false", "true", "none", "null", "return", "import", "const", "class",
    "async", "await", "export", "default", "function", "interface", "string",
    "number", "boolean", "raise", "self", "value", "values", "result",
    "results", "where", "select", "insert", "update", "delete", "index",
    "server", "client", "public", "private", "static", "should", "assert",
}


def git(*args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败：{proc.stderr.strip()}")
    return proc.stdout


def norm(line: str) -> str:
    return _WS_RE.sub(" ", line).strip()


def substantive(line: str) -> bool:
    n = norm(line)
    if len(n) < MIN_LINE_LEN:
        return False
    return n not in {"```", "---", "***", "+++", "..."}


def informative(path: str, line: str) -> bool:
    """该行是否值得逐行判定：短代码行（`detail={` / `if preset`）没有信息量。"""
    if not substantive(line):
        return False
    if suffix(path) in CODE_SUFFIXES:
        n = norm(line)
        idents = identifiers(line)
        if len(n) < CODE_MIN_LINE_LEN and max((len(t) for t in idents), default=0) < 7:
            return False
    return True


def heading_text(line: str) -> str | None:
    m = _HEADING_RE.match(line.strip())
    return norm(m.group(2)) if m else None


def parse_headings(text: str | None) -> list[tuple[int, str]]:
    """解析 markdown 标题，返回 [(级别, 规范化标题文本)]（保持出现顺序）。

    `check_changelog_monotonic.py` 与本脚本共用这一份解析口径：标题判定出错时
    两边一起错，而不是各写一份 regex 各自漂移。
    """
    if not text:
        return []
    rows: list[tuple[int, str]] = []
    for line in text.splitlines():
        m = _HEADING_RE.match(line.strip())
        if m:
            rows.append((len(m.group(1)), norm(m.group(2))))
    return rows


def identifiers(line: str) -> list[str]:
    return [t for t in _IDENT_RE.findall(line) if t.lower() not in _IDENT_STOP]


def is_append_only(path: str) -> bool:
    if path in APPEND_ONLY_NAMES:
        return True
    return any(p.match(path) for p in APPEND_ONLY_PATTERNS)


def skip_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name in SKIP_NAMES:
        return True
    return any(name.endswith(suffix) for suffix in SKIP_SUFFIXES)


def suffix(path: str) -> str:
    name = path.rsplit("/", 1)[-1]
    return "." + name.rsplit(".", 1)[1].lower() if "." in name else ""


def parse_added(diff_text: str) -> dict[str, list[str]]:
    """解析 `git diff -U0` 输出，返回 {新路径: [新增行]}。

    只跳过 diff 头：`+++ b/…`、`--- a/…`，以及删除文件时的 `+++ /dev/null`
    （早期版本只跳过 `+++ b/`，把 `+++ /dev/null` 当成新增行，导致「整个文件丢失」
    的假候选）；内容行本身以 `+`/`-` 前缀出现，不会误伤。
    """
    added: dict[str, list[str]] = {}
    path: str | None = None
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            m = _DIFF_PATH_RE.match(raw)
            path = m.group(2) if m else None
            if path is not None:
                added.setdefault(path, [])
        elif raw.startswith(("+++ ", "--- ")):
            continue
        elif raw.startswith("+") and path is not None:
            added[path].append(raw[1:])
    return added


def fuzzy_match(line: str, candidates: list[str], threshold: float) -> bool:
    """近似行判定：先按长度过滤，避免大文件里逐行全量比较。"""
    limit = max(8, int(len(line) * 0.5))
    for cand in candidates:
        if abs(len(cand) - len(line)) > limit:
            continue
        if difflib.SequenceMatcher(None, line, cand).ratio() >= threshold:
            return True
    return False


class RepoView:
    """按 rev 缓存文件树与文本，避免重复调用 git。"""

    def __init__(self) -> None:
        self._trees: dict[str, set[str]] = {}
        self._texts: dict[tuple[str, str], str | None] = {}

    def tree(self, rev: str) -> set[str]:
        if rev not in self._trees:
            self._trees[rev] = set(git("ls-tree", "-r", "--name-only", rev).splitlines())
        return self._trees[rev]

    def text(self, rev: str, path: str) -> str | None:
        key = (rev, path)
        if key not in self._texts:
            if path not in self.tree(rev):
                self._texts[key] = None
            else:
                self._texts[key] = git("show", f"{rev}:{path}", check=False)
        return self._texts[key]


@dataclass
class Candidate:
    merge: str
    merge_short: str
    merge_date: str
    merge_subject: str
    feature_parent: str
    file: str
    kind: str  # file_missing / line_missing / heading_missing
    sample: list[str] = field(default_factory=list)
    missing_count: int = 0
    added_count: int = 0
    head_status: str = ""
    restored_by: str = ""
    sides: set[str] = field(default_factory=set)  # into / feature
    other_parent: str = ""
    in_other_parent: bool = False

    @property
    def side(self) -> str:
        if self.sides == {"into", "feature"}:
            return "both"
        return next(iter(self.sides), "feature")

    def summary(self) -> str:
        text = self.sample[0] if self.sample else ""
        if self.kind == "file_missing":
            return f"整个文件丢失（该侧新增 {self.added_count} 行）"
        if self.kind == "heading_missing":
            return f"段落标题丢失：{text}"
        return text

    @property
    def is_open(self) -> bool:
        return self.head_status == "未补回"


def merge_commits(args: argparse.Namespace) -> list[tuple[str, str, str]]:
    cmd = ["log", "--merges", "--format=%H%x09%ad%x09%s", "--date=short"]
    if args.range:
        cmd.append(args.range)
    else:
        cmd.append(args.ref)
    if args.since:
        cmd.append(f"--since={args.since}")
    rows: list[tuple[str, str, str]] = []
    for line in git(*cmd).splitlines():
        sha, _, rest = line.partition("\t")
        day, _, subject = rest.partition("\t")
        if sha:
            rows.append((sha, day, subject))
    if args.max_merges and len(rows) > args.max_merges:
        rows = rows[: args.max_merges]
    return rows


def analyze_append_only(
    path: str,
    added_p2: list[str],
    m_text: str,
) -> tuple[int, list[str]]:
    """append-only 文档按标题判定，返回（检查的标题数, 丢失标题样本）。"""
    m_headings = {h for h in (heading_text(ln) for ln in m_text.splitlines()) if h}
    m_heading_list = sorted(m_headings)
    lost: list[str] = []
    checked = 0
    for line in added_p2:
        head = heading_text(line)
        if not head:
            continue
        checked += 1
        if head in m_headings:
            continue
        if fuzzy_match(head, m_heading_list, HEADING_FUZZY_RATIO):
            continue
        lost.append(head)
    return checked, lost


def analyze_lines(
    path: str,
    added_side: list[str],
    added_m: list[str],
    m_text: str,
) -> tuple[int, list[str]]:
    """普通文件逐行判定，返回（检查的实质行数, 丢失行样本）。

    三重降噪：M 整文件命中（diff 对齐差异）、近似行、代码标识符/表格 key 仍在。
    """
    m_norm = {norm(ln) for ln in added_m if substantive(ln)}
    m_sub = [ln for ln in added_m if substantive(ln)]
    m_text_norm = {norm(ln) for ln in m_text.splitlines() if ln.strip()}
    code = suffix(path) in CODE_SUFFIXES
    markdown = suffix(path) == ".md"
    lost: list[str] = []
    checked = 0
    for line in added_side:
        if not informative(path, line):
            continue
        n = norm(line)
        idents = identifiers(line)
        checked += 1
        if n in m_norm or n in m_text_norm:
            continue
        if fuzzy_match(n, m_sub, FUZZY_RATIO):
            continue
        if code:
            if (
                idents
                and max(len(t) for t in idents) >= 7
                and (
                    all(t in m_text for t in idents)
                    or all(any(t in cand for cand in m_text_norm) for t in idents)
                )
            ):
                # 标识符都还在：视为换写法/重排，内容意图未丢。
                continue
        elif markdown and n.startswith("|"):
            # 表格行：工具名 / 路由 / 字段名是这一行的身份；它们都还在 M 里，
            # 视为同一行被后续切片改写（列顺序、说明文字变化不算丢）。
            tokens = [t for t in _TABLE_TOKEN_RE.findall(n) if len(t) >= 4]
            if tokens and all(t in m_text for t in tokens):
                continue
        lost.append(line)
    return checked, lost


def head_presence(view: RepoView, ref: str, path: str, kind: str, samples: list[str]) -> str:
    if path not in view.tree(ref):
        return "文件在 tip 已不存在（人工确认是否改路径/删除）"
    text = view.text(ref, path) or ""
    if kind == "heading_missing":
        heads = {h for h in (heading_text(ln) for ln in text.splitlines()) if h}
        hit = [s for s in samples if s in heads or fuzzy_match(s, sorted(heads), HEADING_FUZZY_RATIO)]
    elif kind == "file_missing":
        hit = samples or ["<file>"]
    else:
        norm_lines = [norm(ln) for ln in text.splitlines() if ln.strip()]
        norm_set = set(norm_lines)
        hit = [
            s
            for s in samples
            if norm(s) in norm_set or fuzzy_match(norm(s), norm_lines, FUZZY_RATIO)
        ]
    if not hit:
        return "未补回"
    if len(hit) == len(samples):
        return "已补回"
    return f"部分补回（{len(hit)}/{len(samples)}）"


def find_restore(
    view: RepoView,
    ref: str,
    after_sha: str,
    path: str,
    kind: str,
    samples: list[str],
) -> str:
    """在 after_sha..ref 的第一父链上找第一个能看见样本内容的提交。"""
    if not samples:
        return ""
    revs = git("rev-list", "--first-parent", "--reverse", f"{after_sha}..{ref}").split()
    for rev in revs[:200]:
        text = view.text(rev, path)
        if text is None:
            continue
        if kind == "heading_missing":
            heads = {h for h in (heading_text(ln) for ln in text.splitlines()) if h}
            if any(s in heads or fuzzy_match(s, sorted(heads), HEADING_FUZZY_RATIO) for s in samples):
                return rev[:8]
        elif kind == "file_missing":
            return rev[:8]
        else:
            norm_set = {norm(ln) for ln in text.splitlines() if ln.strip()}
            if any(norm(s) in norm_set or fuzzy_match(norm(s), sorted(norm_set), FUZZY_RATIO) for s in samples):
                return rev[:8]
    return ""


def norm_line_set(text: str | None) -> set[str]:
    if not text:
        return set()
    return {norm(ln) for ln in text.splitlines() if ln.strip()}


def heading_set(text: str | None) -> set[str]:
    return {text_ for _, text_ in parse_headings(text)}


def audit(
    args: argparse.Namespace, view: RepoView
) -> tuple[list[Candidate], dict[str, int], list[str]]:
    merges = merge_commits(args)
    stats = {
        "merges": len(merges),
        "parent_pairs": 0,
        "files": 0,
        "lines_checked": 0,
        "headings_checked": 0,
        "exact_or_semantic_kept": 0,
        "candidates": 0,
    }
    findings: dict[tuple[str, str, str], Candidate] = {}
    warnings: list[str] = []

    def record(
        sha: str,
        day: str,
        subject: str,
        p2: str,
        path: str,
        kind: str,
        side: str,
        other: str,
        lost: list[str],
        added: list[str],
        in_other: bool = False,
    ) -> None:
        key = (sha, path, kind)
        cand = findings.get(key)
        if cand is None:
            cand = Candidate(
                merge=sha,
                merge_short=sha[:8],
                merge_date=day,
                merge_subject=subject,
                feature_parent=p2[:8],
                file=path,
                kind=kind,
            )
            findings[key] = cand
        cand.sides.add(side)
        cand.other_parent = other[:8]
        cand.in_other_parent = cand.in_other_parent or in_other
        cand.sample.extend(norm(ln) for ln in lost)
        cand.missing_count += len(lost)
        cand.added_count += sum(1 for ln in added if substantive(ln))
        stats["candidates"] = len(findings)

    for idx, (sha, day, subject) in enumerate(merges, 1):
        parents = git("rev-list", "--parents", "-n", "1", sha).split()[1:]
        if len(parents) < 2:
            continue
        p1, p2s = parents[0], parents[1:]
        for p2 in p2s:
            stats["parent_pairs"] += 1
            base = git("merge-base", p1, p2).strip()
            if not base:
                warnings.append(f"{sha[:8]} 与 {p2[:8]} 无共同祖先，跳过")
                continue
            diff_m = git("diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", base, sha)
            added_m = parse_added(diff_m)
            # append-only 文档的单调性：任何一侧父提交里有的段落标题，合并结果都不许少。
            # e0223bb 就是 feature 分支带着旧版 changelog，把 develop 上的 item 117/130
            # 两整段删掉——相对 base 是「feature 侧删除」，逐行新增检查天然看不到。
            for path in sorted(APPEND_ONLY_NAMES):
                if path not in view.tree(p1) and path not in view.tree(p2):
                    continue
                h1 = heading_set(view.text(p1, path))
                h2 = heading_set(view.text(p2, path))
                hm = heading_set(view.text(sha, path))
                m_list = sorted(hm)
                lost = [
                    h
                    for h in sorted(h1 | h2)
                    if h not in hm and not fuzzy_match(h, m_list, HEADING_FUZZY_RATIO)
                ]
                if not lost:
                    continue
                stats["headings_checked"] += len(h1 | h2)
                in_both = [h for h in lost if h in h1 and h in h2]
                side = "both" if len(in_both) == len(lost) else (
                    "into" if any(h in h1 and h not in h2 for h in lost) else "feature"
                )
                other = p1 if side == "feature" else p2
                record(sha, day, subject, p2, path, "heading_missing", side, other, lost, [], bool(in_both))
            # 两侧都要查：feature 侧丢失常见于冲突解决，into 侧丢失是「旧分支整体
            # 覆盖目标分支新增内容」。
            for side, side_rev, other in (("into", p1, p2), ("feature", p2, p1)):
                diff_side = git(
                    "diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", base, side_rev
                )
                other_text = None  # 惰性读取，只有发现候选时才用
                for path, lines in parse_added(diff_side).items():
                    if skip_path(path):
                        continue
                    if not any(substantive(ln) for ln in lines):
                        continue
                    stats["files"] += 1
                    m_text = view.text(sha, path)
                    if m_text is None:
                        lost = [ln for ln in lines if substantive(ln)]
                        stats["lines_checked"] += len(lost)
                        record(
                            sha, day, subject, p2, path, "file_missing", side, other, lost, lines,
                            path in view.tree(other),
                        )
                        continue
                    if is_append_only(path):
                        checked, lost = analyze_append_only(path, lines, m_text)
                        kind = "heading_missing"
                        stats["headings_checked"] += checked
                        in_other = False
                        if lost:
                            other_text = other_text if other_text is not None else view.text(other, path)
                            other_heads = heading_set(other_text)
                            in_other = any(h in other_heads for h in lost)
                    else:
                        checked, lost = analyze_lines(path, lines, added_m.get(path, []), m_text)
                        kind = "line_missing"
                        in_other = False
                        if lost:
                            other_text = other_text if other_text is not None else view.text(other, path)
                            other_lines = norm_line_set(other_text)
                            in_other = any(norm(ln) in other_lines for ln in lost)
                    stats["lines_checked"] += checked
                    stats["exact_or_semantic_kept"] += checked - len(lost)
                    if lost:
                        record(
                            sha, day, subject, p2, path, kind, side, other, lost, lines, in_other
                        )
            # 两个父提交都有、合并结果却没有的行 = 冲突解决时的「邪恶合并」。
            for path in sorted(added_m):
                if skip_path(path) or is_append_only(path):
                    continue
                if path not in view.tree(p1) or path not in view.tree(p2):
                    continue
                m_text = view.text(sha, path)
                if m_text is None:
                    record(
                        sha, day, subject, p2, path, "file_missing", "both", p2,
                        [f"文件在 {p1[:8]} 与 {p2[:8]} 都存在，合并结果删除了它"], [], True,
                    )
                    continue
                s1 = norm_line_set(view.text(p1, path))
                s2 = norm_line_set(view.text(p2, path))
                sm = norm_line_set(m_text)
                common = s1 & s2
                lost = sorted(ln for ln in common - sm if informative(path, ln))
                if not lost:
                    continue
                stats["lines_checked"] += len(common)
                record(sha, day, subject, p2, path, "line_missing", "both", p2, lost, lost, True)
        if args.verbose:
            print(f"[{idx}/{len(merges)}] {sha[:8]} {subject[:60]}", file=sys.stderr)

    candidates = list(findings.values())
    for cand in candidates:
        cand.sample = list(dict.fromkeys(cand.sample))[:3]
        cand.head_status = head_presence(view, args.ref, cand.file, cand.kind, cand.sample)
        if cand.head_status != "未补回":
            cand.restored_by = find_restore(
                view, args.ref, cand.merge, cand.file, cand.kind, cand.sample
            )
    return candidates, stats, warnings


def render_markdown(
    args: argparse.Namespace,
    candidates: list[Candidate],
    stats: dict[str, int],
    warnings: list[str],
    today: str,
) -> str:
    title = f"合并丢改动审计（{today}）"
    lines: list[str] = [
        "---",
        "title: 合并丢改动审计",
        "aliases: [Merge Audit, 合并审计]",
        "status: living",
        f"updated: {today}",
        "tags: [doc/log, domain/planning]",
        "code_anchor: [backend/scripts/audit_merges.py]",
        "---",
        "",
        f"# {title}",
        "",
        "> 只读历史：本报告由 `backend/scripts/audit_merges.py` 生成，审计过程不改任何代码。",
        "> 判定口径见脚本 docstring：**两个父提交**相对 merge-base 的新增行，",
        "> 在合并结果里是否还在（into 侧 = 目标分支被旧分支覆盖，feature 侧 = 分支内容没进合并）；",
        "> append-only 文档按段落标题判定；近似行、符号名仍在、表格 key 仍在视为未丢。",
        "",
        "## 运行参数",
        "",
        f"- 审计分支 / 提交区间：`{args.range or args.ref}`"
        + (f"（`--since {args.since}`）" if args.since else ""),
        f"- 合并提交数：{stats['merges']}；父提交对：{stats['parent_pairs']}；涉及文件：{stats['files']}",
        (
            f"- 逐行检查：{stats['lines_checked']} 个实质新增行 / 标题；语义等价保留："
            f"{stats['exact_or_semantic_kept']}；候选丢失条目：{stats['candidates']}"
        ),
        "",
        "## 结论",
        "",
    ]
    unrefixed = [c for c in candidates if c.is_open]
    refixed = [c for c in candidates if not c.is_open]
    if not candidates:
        lines.append("- 未发现被合并顶掉的改动（两侧都查过）。")
    else:
        lines.append(
            f"- 发现 **{len(candidates)}** 处候选丢失（{len(unrefixed)} 处未补回、"
            f"{len(refixed)} 处已补回 / 部分补回 / 文件已删除）。"
        )
        both = [c for c in candidates if c.in_other_parent]
        if both:
            lines.append(
                f"- 其中 **{len(both)}** 处的丢失行在另一父提交里也存在（两边都有却被合并删掉，"
                "属高置信度真丢，优先核对）。"
            )
        lines.append("- 真丢 / 噪声的最终判定见下表与逐条证据；噪声原因写在文末「降噪说明」。")
    lines.extend(["", "## 丢失清单", ""])
    if candidates:
        lines.append("| # | 合并提交 | 日期 | 丢失侧 | 文件 | 丢失内容摘要 | tip 状态 | 补回提交 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for i, cand in enumerate(candidates, 1):
            summary = cand.summary().replace("|", "\\|")
            if len(summary) > 120:
                summary = summary[:117] + "..."
            side = cand.side + ("（另一父也有）" if cand.in_other_parent else "")
            lines.append(
                f"| {i} | `{cand.merge_short}` | {cand.merge_date} | {side} | `{cand.file}` | "
                f"{summary} | {cand.head_status} | {('`' + cand.restored_by + '`') if cand.restored_by else '—'} |"
            )
    lines.extend(["", "## 逐条证据", ""])
    for i, cand in enumerate(candidates, 1):
        lines.append(f"### {i}. `{cand.merge_short}` — `{cand.file}`")
        lines.append("")
        lines.append(f"- 合并：`{cand.merge}` {cand.merge_subject}（{cand.merge_date}）")
        lines.append(f"- feature 侧父提交：`{cand.feature_parent}`")
        lines.append(
            f"- 丢失侧：{cand.side}（对照父提交 `{cand.other_parent}`"
            + ("，该内容在对照父里也存在" if cand.in_other_parent else "") + "）"
        )
        lines.append(
            f"- 丢失：{cand.kind}，{cand.missing_count} 行 / 条目"
            f"（该侧新增共 {cand.added_count} 行）"
        )
        lines.append(f"- tip 状态：{cand.head_status}"
                     + (f"（补回提交 `{cand.restored_by}`）" if cand.restored_by else ""))
        if cand.sample:
            lines.append("- 丢失内容（规范化后前 3 条）：")
            lines.append("")
            lines.append("```text")
            for sample in cand.sample:
                lines.append(sample[:300])
            lines.append("```")
        lines.append("")
    lines.extend(
        [
            "## 降噪说明",
            "",
            (
                "- **append-only 文档**（`docs/changelog.md`、历史 `docs/merge-audit-*.md`）："
                "按段落标题判定，不逐行比较；标题近似（>= 0.90）视为同一段被改写。"
            ),
            (
                "- **整文件命中**：丢失行先查合并结果里该文件的所有行（不只看 diff 新增行），"
                "避免上下文对齐差异造成的假丢失。"
            ),
            (
                "- **近似行**：非 append-only 文件的丢失行若与合并结果里的新增行相似度 >= 0.92，"
                "视为「换写法但内容还在」。"
            ),
            (
                "- **符号名仍在**：代码行的标识符全部还能在合并结果的文件里找到时，"
                "视为重排/改写而非丢失（要求至少一个标识符长度 >= 7，避免常见词误判）。"
            ),
            (
                "- **表格 key 仍在**：Markdown 表格行的反引号 key（工具名/路由/字段）都还在合并结果里，"
                "视为同一行被后续切片改写；无信息量的代码短行（< 12 字符且无长标识符）不参与判定。"
            ),
            "- 二进制、锁文件、日志、CSV 等生成物直接跳过。",
            "",
        ]
    )
    if warnings:
        lines.extend(["## 运行告警", ""])
        lines.extend(f"- {w}" for w in warnings)
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="审计合并提交是否吞掉 feature 侧新增内容")
    parser.add_argument("--ref", default=DEFAULT_REF, help=f"审计到哪个分支 tip（默认 {DEFAULT_REF}）")
    parser.add_argument("--range", default="", help="自定义提交区间（如 A..B）；给了就不看 --ref")
    parser.add_argument("--since", default="", help="只扫该日期之后的合并（yyyy-mm-dd）")
    parser.add_argument("--max-merges", type=int, default=200, help="最多扫多少个合并（默认 200）")
    parser.add_argument("--output", default="", help="报告路径（默认 docs/merge-audit-<date>.md）")
    parser.add_argument("--json", default="", help="同时输出 JSON 明细到该路径")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--fail-on-missing", action="store_true", help="存在未补回丢失时退出码 2")
    args = parser.parse_args()

    view = RepoView()
    candidates, stats, warnings = audit(args, view)
    today = date.today().isoformat()
    report = render_markdown(args, candidates, stats, warnings, today)
    out_path = Path(args.output) if args.output else ROOT / "docs" / f"merge-audit-{today}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")

    if args.json:
        payload = {
            "stats": stats,
            "candidates": [
                {
                    "merge": c.merge,
                    "merge_short": c.merge_short,
                    "date": c.merge_date,
                    "subject": c.merge_subject,
                    "feature_parent": c.feature_parent,
                    "file": c.file,
                    "kind": c.kind,
                    "side": c.side,
                    "sides": sorted(c.sides),
                    "other_parent": c.other_parent,
                    "in_other_parent": c.in_other_parent,
                    "sample": c.sample,
                    "missing_count": c.missing_count,
                    "added_count": c.added_count,
                    "head_status": c.head_status,
                    "restored_by": c.restored_by,
                }
                for c in candidates
            ],
        }
        Path(args.json).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print(f"已写入 {out_path}（相对仓库根目录）")
    print(
        f"合并 {stats['merges']} 个 / 父对 {stats['parent_pairs']} / "
        f"检查 {stats['lines_checked']} 行 / 候选丢失 {len(candidates)} 条"
    )
    if candidates:
        for cand in candidates:
            print(f"  - {cand.merge_short} {cand.file}: {cand.head_status} | {cand.summary()[:80]}")
    if args.fail_on_missing and any(c.head_status == "未补回" for c in candidates):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
