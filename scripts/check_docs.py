"""docs/ 一致性校验（LLM wiki 的防漂移门闸）。

校验四类：
1. frontmatter 元数据完整合法（title/status/updated/tags/code_anchor）。
2. 文档间引用与 code_anchor 指向的路径真实存在。
3. 契约文档与代码对齐：data-model 表名 / event-catalog 事件 / mcp-tools 工具名。
4. 反向覆盖率：代码里有、文档里没有的项，输出 warning（不失败，进 roadmap 缺口）。

退出码：有 error 即 1；--warn-only 时只打印不失败。

口径：
- data-model 的「规划表」在标题或正文显式说明，登记在 PLANNED_TABLES。
- `schedule.tick` 是文档中说明「agent 禁止自建」的伪事件，不是注册事件，登记在 PSEUDO_EVENTS。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"

REQUIRED = ("title", "status", "updated", "tags")
STATUSES = {"stable", "living", "implemented", "draft", "deprecated"}

# data-model 中尚未建表的规划表（文档已注明「仍是规划表」，见 §6 引言）
PLANNED_TABLES = {
    "contest_application",
    "leaderboard_snapshot",
    "violation",
    "prize_payout",
    "channel_app",
    "channel_link_code",
}

# 文档中作为反例出现的伪事件，不属于注册表
PSEUDO_EVENTS = {"schedule.tick"}

# `budget.*` 是 item 111 引入的成本闸事件域（预算拒绝/超限），跟其它域一样受漂移门禁约束
EVENT_RE = re.compile(
    r"((?:market|risk|trading|agent|schedule|system|contest|human|budget)\.[a-z_]+)"
)
DOC_REF_RE = re.compile(r"`(docs/[a-zA-Z0-9_./-]+\.md)`")
MD_LINK_RE = re.compile(r"\]\(([^)#]+\.md)(?:#[^)]*)?\)")


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def parse_frontmatter(text: str) -> tuple[dict[str, list[str] | str], str] | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    block = text[4:end]
    body = text[end + 4 :].lstrip("\n")
    data: dict[str, list[str] | str] = {}
    for line in block.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            return None
        key, _, raw = line.partition(":")
        raw = raw.strip()
        if raw.startswith("[") and raw.endswith("]"):
            items = [x.strip() for x in raw[1:-1].split(",")]
            data[key.strip()] = [x for x in items if x]
        else:
            data[key.strip()] = raw
    return data, body


def as_list(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def iter_docs() -> list[Path]:
    """docs/ 下全部 .md，递归但跳过隐藏目录（如 Obsidian 的 .obsidian/）。"""
    out = []
    for path in sorted(DOCS.rglob("*.md")):
        if any(part.startswith(".") for part in path.relative_to(DOCS).parts):
            continue
        out.append(path)
    return out


def check_frontmatter(report: Report) -> None:
    for path in iter_docs():
        rel = path.relative_to(ROOT)
        parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
        if parsed is None:
            report.error(f"{rel}: 缺少或无法解析 YAML frontmatter")
            continue
        meta, _ = parsed
        for key in REQUIRED:
            if not meta.get(key):
                report.error(f"{rel}: frontmatter 缺字段 {key}")
        status = str(meta.get("status", ""))
        if status and status not in STATUSES:
            report.error(f"{rel}: status={status!r} 不在 {sorted(STATUSES)}")
        updated = str(meta.get("updated", ""))
        if updated and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated):
            report.error(f"{rel}: updated={updated!r} 不是 YYYY-MM-DD")
        for anchor in as_list(meta.get("code_anchor")):
            if not (ROOT / anchor).exists():
                report.error(f"{rel}: code_anchor 不存在 {anchor}")


def check_links(report: Report) -> None:
    for path in iter_docs():
        rel = path.relative_to(ROOT)
        text = path.read_text(encoding="utf-8")
        targets = set(DOC_REF_RE.findall(text))
        for link in MD_LINK_RE.findall(text):
            link = link.strip()
            if link.startswith(("http://", "https://")):
                continue
            target = (path.parent / link).resolve()
            try:
                rel_link = target.relative_to(ROOT)
            except ValueError:
                continue
            targets.add(str(rel_link).replace("\\", "/"))
        for target in sorted(targets):
            if not (ROOT / target).exists():
                report.error(f"{rel}: 引用不存在的文档 {target}")


def code_tables() -> set[str]:
    found: set[str] = set()
    for py in (ROOT / "backend" / "app").rglob("*.py"):
        found |= set(
            re.findall(
                r'__tablename__\s*=\s*"([^"]+)"', py.read_text(encoding="utf-8", errors="ignore")
            )
        )
    return found


def core_tables() -> set[str]:
    """Core 表定义（`table("name", ...)` / `Table("name", ...)`）也算「代码里存在」。

    物化大表刻意不建 ORM 类（读写都用最小列投影，见
    `backend/app/analysis/infrastructure/indicator_table.py`），没有 `__tablename__`。
    两种写法都要认：轻量投影常用 `table()`，登记进 `Base.metadata` 的是 `Table()`。
    只用于「文档声明的表是否存在」这个方向；反向的「代码表没写进字典」仍按 ORM 判定，
    避免把 `pg_class` 这类系统表投影报成缺文档。
    """
    found: set[str] = set()
    pattern = re.compile(r'\b(?:table|Table)\(\s*"([a-z][a-z0-9_]*)"')
    for py in (ROOT / "backend" / "app").rglob("*.py"):
        found |= set(pattern.findall(py.read_text(encoding="utf-8", errors="ignore")))
    return found


def doc_tables() -> set[str]:
    text = (DOCS / "data-model.md").read_text(encoding="utf-8")
    names: set[str] = set()
    for heading in re.findall(r"^###\s+([^（(]+)[（(]", text, re.MULTILINE):
        for part in heading.split("/"):
            name = part.strip()
            if re.fullmatch(r"[a-z][a-z0-9_]*", name):
                names.add(name)
    return names


def code_events() -> set[str]:
    text = (ROOT / "backend/app/shared/events/domain/catalog.py").read_text(encoding="utf-8")
    return set(EVENT_RE.findall(text))


def doc_events() -> set[str]:
    text = (DOCS / "event-catalog.md").read_text(encoding="utf-8")
    return set(EVENT_RE.findall(text))


def code_tools() -> set[str]:
    text = (ROOT / "backend/app/agent/api/mcp_server.py").read_text(encoding="utf-8")
    tools: set[str] = set()
    in_decorator = False
    for line in text.splitlines():
        if line.startswith("@server.tool("):
            in_decorator = True
            continue
        if in_decorator and (match := re.match(r"async def (\w+)\(", line)):
            tools.add(match.group(1))
            in_decorator = False
    return tools


def doc_tools() -> set[str]:
    text = (DOCS / "mcp-tools.md").read_text(encoding="utf-8")
    return set(re.findall(r"\|\s*\d+\s*\|\s*`([a-z_]+)`\s*\|", text))


def check_contracts(report: Report) -> None:
    # data-model
    declared, actual = doc_tables(), code_tables()
    for name in sorted(declared - actual - core_tables() - PLANNED_TABLES):
        report.error(f"docs/data-model.md: 表 {name} 在代码中不存在且未标记为规划表")
    for name in sorted(actual - declared):
        report.warn(f"docs/data-model.md: 代码表 {name} 未写入数据字典")

    # event-catalog
    doc_e, code_e = doc_events(), code_events()
    for name in sorted(doc_e - code_e - PSEUDO_EVENTS):
        report.error(f"docs/event-catalog.md: 事件 {name} 未在 catalog.py 注册")
    for name in sorted(code_e - doc_e):
        report.warn(f"docs/event-catalog.md: 事件 {name} 已在代码注册但文档未记录")

    # mcp-tools
    doc_t, code_t = doc_tools(), code_tools()
    for name in sorted(doc_t - code_t):
        report.error(f"docs/mcp-tools.md: 工具 {name} 未在 mcp_server.py 定义")
    for name in sorted(code_t - doc_t):
        report.warn(f"docs/mcp-tools.md: 工具 {name} 已定义但文档未列出")
    text = (DOCS / "mcp-tools.md").read_text(encoding="utf-8")
    claimed = re.search(r"=\s*\*\*(\d+)\s*个\*\*", text)
    if claimed and int(claimed.group(1)) != len(code_t):
        report.error(
            f"docs/mcp-tools.md: 声称 {claimed.group(1)} 个工具，代码实际 {len(code_t)} 个"
        )


def check_frontend_node_engines(report: Report) -> None:
    """docs 与 frontend/package.json 的 Node 版本口径必须一致。

    `engines.node` 是运行/构建口径的事实来源；`docs/testing.md` 必须逐字写出同一个
    range（并在旁边记 `npm test` 的 ≥22.18 单独口径）。两份口径分家时，CI 仍会绿
    （`npm ci` 不校验 engines），只有到 Node 20 上跑测试才炸，所以在这里对齐。
    """
    pkg_path = ROOT / "frontend" / "package.json"
    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report.error(f"frontend/package.json: 无法读取或解析：{exc}")
        return
    node_range = (pkg.get("engines") or {}).get("node")
    if not node_range:
        report.error("frontend/package.json: 缺 engines.node（运行/构建的 Node 口径）")
        return
    testing = (DOCS / "testing.md").read_text(encoding="utf-8")
    if str(node_range) not in testing:
        report.error(
            f"docs/testing.md: 未记录与 frontend/package.json engines.node 一致的 Node 版本 "
            f"{node_range!r}"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--warn-only", action="store_true", help="有 error 也返回 0")
    args = parser.parse_args()

    report = Report()
    check_frontmatter(report)
    check_links(report)
    check_contracts(report)
    check_frontend_node_engines(report)

    for msg in report.errors:
        print(f"ERROR {msg}")
    for msg in report.warnings:
        print(f"WARN  {msg}")
    print(f"\n{len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    if report.errors and not args.warn_only:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
