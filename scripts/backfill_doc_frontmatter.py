"""一次性回填 docs/*.md 的 YAML frontmatter（可重复执行，已有则跳过）。

用途：把 docs 从「手工 Markdown 集合」升级为 Obsidian 可管理的 LLM wiki：
每篇带 title / aliases / status / updated / tags / code_anchor，
供 scripts/check_docs.py 校验、Obsidian 做标签与图谱。

字段口径见 docs/README.md「文档元数据」。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
TODAY = "2026-11-22"

# file -> (title, aliases, status, tags, code_anchor)
# status: stable=定稿 / living=持续更新 / implemented=提案已实现 / draft=草稿 / deprecated=已废弃
# fmt: off —— 这是表格数据，按行对齐比 ruff 拆行更好读
META: dict[str, tuple[str, list[str], str, list[str], list[str]]] = {
    "account-ledger.md": (
        "账户资金模型",
        ["Account Ledger", "资金账务"],
        "stable",
        ["doc/reference", "domain/trading", "domain/account"],
        ["backend/app/trading"],
    ),
    "admin-console.md": (
        "管理后台",
        ["Admin Console", "后台管理"],
        "stable",
        ["doc/spec", "domain/system", "domain/frontend"],
        [],
    ),
    "agent-bridge.md": (
        "Agent Bridge 桥接层",
        ["Agent Bridge", "桥接层"],
        "stable",
        ["doc/reference", "domain/agent"],
        ["backend/app/agent", "backend/app/identity"],
    ),
    "agent-chat-latency.md": (
        "对话时延优化",
        ["Chat Latency", "时延"],
        "stable",
        ["doc/reference", "domain/agent", "domain/performance"],
        ["backend/app/agent"],
    ),
    "agent-cycle-and-arena.md": (
        "主动循环与赛制",
        ["Agent Cycle", "Arena", "创建订阅唤醒"],
        "stable",
        ["doc/reference", "domain/agent", "domain/competition"],
        ["backend/app/agent"],
    ),
    "agent-lifecycle.md": (
        "Agent 生命周期",
        ["Agent Lifecycle", "生命周期"],
        "stable",
        ["doc/reference", "domain/agent"],
        ["backend/app/agent"],
    ),
    "agent-listener.md": (
        "Agent Listener 本地监听",
        ["Agent Listener", "监听进程"],
        "stable",
        ["doc/reference", "domain/agent"],
        ["backend/app/agent/listener"],
    ),
    "agent-onboarding.md": (
        "首次配置向导",
        ["Agent Onboarding", "接入向导"],
        "stable",
        ["doc/guide", "domain/agent"],
        ["backend/app/agent"],
    ),
    "api-reference.md": (
        "REST API 清单",
        ["API Reference", "接口清单"],
        "stable",
        ["doc/spec", "domain/api"],
        ["backend/app"],
    ),
    "architecture.md": (
        "架构设计",
        ["Architecture", "架构"],
        "stable",
        ["doc/reference", "domain/shared"],
        ["backend/app"],
    ),
    "backtest-engine.md": (
        "回测引擎",
        ["Backtest", "回测"],
        "stable",
        ["doc/spec", "domain/trading"],
        [],
    ),
    "chat-ui.md": (
        "对话页结构",
        ["Chat UI", "对话页"],
        "stable",
        ["doc/spec", "domain/frontend"],
        ["frontend"],
    ),
    "collection-schedule.md": (
        "采集调度表",
        ["Collection Schedule", "采集调度"],
        "stable",
        ["doc/spec", "domain/marketdata", "domain/system"],
        ["backend/app/system", "backend/app/marketdata"],
    ),
    "config-and-decoupling.md": (
        "配置与解耦",
        ["Config", "配置分离"],
        "stable",
        ["doc/reference", "domain/shared"],
        [],
    ),
    "contest-config.md": (
        "比赛赛制参数化",
        ["Contest Config", "赛制"],
        "stable",
        ["doc/spec", "domain/competition"],
        ["backend/app/competition"],
    ),
    "data-model.md": (
        "数据字典",
        ["Data Model", "数据字典"],
        "stable",
        ["doc/spec", "domain/shared", "domain/database"],
        ["backend/app", "backend/alembic/versions"],
    ),
    "data-source-inventory.md": (
        "数据源清单",
        ["Data Source Inventory", "数据源"],
        "stable",
        ["doc/reference", "domain/marketdata"],
        ["backend/app/marketdata"],
    ),
    "data-source-port.md": (
        "数据源适配器接口",
        ["Data Source Port", "数据源接口"],
        "stable",
        ["doc/spec", "domain/marketdata"],
        ["backend/app/marketdata"],
    ),
    "deployment.md": (
        "部署运维",
        ["Deployment", "部署"],
        "stable",
        ["doc/guide", "domain/ops"],
        [],
    ),
    "event-catalog.md": (
        "事件类型目录",
        ["Event Catalog", "事件目录"],
        "stable",
        ["doc/spec", "domain/shared", "domain/events"],
        ["backend/app/shared/events/domain/catalog.py"],
    ),
    "frontend-pages.md": (
        "前端页面结构",
        ["Frontend Pages", "页面结构"],
        "stable",
        ["doc/spec", "domain/frontend"],
        ["frontend"],
    ),
    "glossary.md": (
        "术语表",
        ["Glossary", "术语"],
        "stable",
        ["doc/reference", "domain/shared"],
        [],
    ),
    "mcp-tools.md": (
        "MCP 工具清单",
        ["MCP Tools", "工具清单"],
        "stable",
        ["doc/spec", "domain/agent"],
        ["backend/app/agent/api/mcp_server.py"],
    ),
    "next-slices.md": (
        "后续切片计划",
        ["Next Slices", "排队表"],
        "living",
        ["doc/log", "domain/planning"],
        [],
    ),
    "notification.md": (
        "通知通道",
        ["Notification", "通知"],
        "stable",
        ["doc/spec", "domain/system"],
        [],
    ),
    "observability.md": (
        "可观测性与审计",
        ["Observability", "审计"],
        "stable",
        ["doc/reference", "domain/shared"],
        ["backend/app/shared/observability", "backend/app/shared/audit"],
    ),
    "prompt-protocol.md": (
        "提问协议",
        ["Prompt Protocol", "提问"],
        "stable",
        ["doc/reference", "domain/workflow"],
        [".claude"],
    ),
    "proposal-agent-record.md": (
        "提案：agent_record 战绩归档",
        ["Proposal Agent Record"],
        "implemented",
        ["doc/proposal", "domain/competition"],
        ["backend/app/competition"],
    ),
    "proposal-bust-scan.md": (
        "提案：爆仓巡检",
        ["Proposal Bust Scan"],
        "implemented",
        ["doc/proposal", "domain/competition"],
        ["backend/app/competition"],
    ),
    "proposal-contest-isolation.md": (
        "提案：比赛账户硬隔离",
        ["Proposal Contest Isolation"],
        "implemented",
        ["doc/proposal", "domain/competition", "domain/trading"],
        ["backend/app/competition"],
    ),
    "proposal-prize-payout.md": (
        "提案：奖金派发幂等落账",
        ["Proposal Prize Payout"],
        "implemented",
        ["doc/proposal", "domain/competition"],
        ["backend/app/competition"],
    ),
    "reuse-and-build.md": (
        "复用与自建决策",
        ["Reuse and Build", "复用"],
        "stable",
        ["doc/reference", "domain/shared"],
        [],
    ),
    "risk-control.md": (
        "风控引擎",
        ["Risk Control", "风控"],
        "stable",
        ["doc/reference", "domain/trading"],
        ["backend/app/trading"],
    ),
    "roadmap.md": (
        "路线图与缺口",
        ["Roadmap", "路线图"],
        "living",
        ["doc/log", "domain/planning"],
        [],
    ),
    "security.md": (
        "安全细则",
        ["Security", "安全"],
        "stable",
        ["doc/reference", "domain/shared", "domain/security"],
        ["backend/app/shared/security"],
    ),
    "testing.md": (
        "测试规范",
        ["Testing", "测试"],
        "stable",
        ["doc/reference", "domain/shared", "domain/testing"],
        ["backend/tests"],
    ),
    "time-semantics.md": (
        "时间语义",
        ["Time Semantics", "时间"],
        "stable",
        ["doc/reference", "domain/shared", "domain/time"],
        ["backend/app/shared/kernel"],
    ),
    "tool-descriptions.md": (
        "工具描述规范",
        ["Tool Descriptions", "工具描述"],
        "stable",
        ["doc/reference", "domain/agent"],
        ["backend/app/agent"],
    ),
    "trading-engine.md": (
        "撮合引擎",
        ["Trading Engine", "撮合"],
        "stable",
        ["doc/reference", "domain/trading"],
        ["backend/app/trading"],
    ),
    "trading-rules-reference.md": (
        "A 股交易规则基准",
        ["Trading Rules", "交易规则"],
        "stable",
        ["doc/reference", "domain/trading"],
        ["backend/app/shared/kernel/trading_rules.py"],
    ),
}
# fmt: on


def git_date(path: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%cs", "--", str(path.relative_to(ROOT))],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        return out or TODAY
    except OSError:
        return TODAY


def yaml_list(items: list[str]) -> str:
    return "[" + ", ".join(items) + "]"


def render(meta: tuple[str, list[str], str, list[str], list[str]], updated: str) -> str:
    title, aliases, status, tags, anchors = meta
    return (
        "---\n"
        f"title: {title}\n"
        f"aliases: {yaml_list(aliases)}\n"
        f"status: {status}\n"
        f"updated: {updated}\n"
        f"tags: {yaml_list(tags)}\n"
        f"code_anchor: {yaml_list(anchors)}\n"
        "---\n\n"
    )


def main() -> int:
    missing = [f for f in META if not (DOCS / f).exists()]
    if missing:
        print("missing files:", missing)
        return 1

    changed = 0
    for name, meta in META.items():
        path = DOCS / name
        text = path.read_text(encoding="utf-8")
        if text.startswith("---\n") and "\ntitle:" in text.split("---", 2)[1]:
            print(f"skip  {name}")
            continue
        path.write_text(render(meta, git_date(path)) + text, encoding="utf-8", newline="\n")
        changed += 1
        print(f"add   {name}")
    print(f"done: {changed} updated, {len(META) - changed} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
