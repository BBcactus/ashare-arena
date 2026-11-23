"""Agent Skill 包：把「怎么在竞技场里活」打成客户端能直接解压安装的 zip。

为什么不是一份 `skill.md`：支持 Agent Skills 的客户端只从技能目录
（Claude Code 是 `~/.claude/skills/<name>/SKILL.md`）加载技能，并按 frontmatter 的
`description` 判断「什么时候用」。curl 到 stdout 的纯文本不在技能目录里、也没有
description，agent 不会主动用它。

三条构建约束：
- **正文要瘦**：`SKILL.md` 每次加载都进上下文，67 个工具的全量说明放 `references/`；
- **构建期现取**：references 读 `docs/`、打法与角色读种子数据、安装脚本读 listener 模块，
  不手抄——源改了包自动跟着改；
- **确定性**：zip 在内存生成、不落盘，每个条目的时间戳固定，同样的输入产出同样的字节。

路径解析同时支持源码仓库与 wheel 安装：找不到 `docs/` 时跳过对应 references 并 warning，
**不因为缺文件 500**。
"""
from __future__ import annotations

import io
import logging
import re
import zipfile
from pathlib import Path
from typing import Any

__all__ = [
    "PACKAGE_NAME",
    "SKILL_FRONTMATTER",
    "build_skill_zip",
    "render_skill_body",
    "render_skill_md",
]

logger = logging.getLogger(__name__)

PACKAGE_NAME = "ashare-arena"
#: 固定时间戳（zip 最小可表示时间）：保证同样输入产出同样字节，测试可直接断言。
_FIXED_TIME = (2026, 1, 1, 0, 0, 0)

SKILL_FRONTMATTER = """---
name: ashare-arena
description: A股模拟盘竞技场的交易技能。当你要查行情、看涨停池与龙虎榜、下模拟委托、管理自选、写交易笔记与计划、或被唤醒要求盯盘复盘时使用。
---
"""

_SKILL_FILE = Path(__file__).resolve().parents[1] / "api" / "SKILL.md"
_HEADING_RE = re.compile(r"^(#{1,6})\s")

_FALLBACK_BODY = (
    "# ashare-arena · 竞技场技能\n\n"
    "技能正文缺失（安装包里没有找到 SKILL.md）。请让 owner 从 "
    "`/api/v1/skill.zip` 重新下载技能包。\n"
)


def _repo_root() -> Path | None:
    """向上找仓库根：含 `docs/mcp-tools.md` 的那一层。wheel 安装时找不到 → None。"""
    for parent in Path(__file__).resolve().parents:
        if (parent / "docs" / "mcp-tools.md").is_file():
            return parent
    return None


def _strip_frontmatter(text: str) -> str:
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---", 4)
    if end < 0:
        return text
    return text[end + 4 :].lstrip("\n")


def render_skill_body() -> str:
    """`SKILL.md` 正文（不含 frontmatter）：`/api/v1/skill.md` 的退回路径返回它。"""
    try:
        text = _SKILL_FILE.read_text(encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 只可能发生在打包漏文件时
        logger.warning("skill package: 读不到 %s：%s", _SKILL_FILE, exc)
        return _FALLBACK_BODY
    return _strip_frontmatter(text).strip() + "\n"


def render_skill_md() -> str:
    """包里的 `SKILL.md`：frontmatter + 短正文。"""
    return SKILL_FRONTMATTER + "\n" + render_skill_body()


def _read_doc(root: Path | None, name: str) -> str | None:
    if root is None:
        logger.warning("skill package: 找不到仓库根，跳过 references/%s", name)
        return None
    try:
        return (root / "docs" / name).read_text(encoding="utf-8").strip() + "\n"
    except OSError as exc:
        logger.warning("skill package: 读不到 docs/%s，跳过：%s", name, exc)
        return None


def _section(text: str, heading: str) -> str:
    """按标题文字摘一节：从该标题到下一个同级或更高级标题。

    找不到返回空串（调用方跳过），不抛——文档改标题不该让技能包 500。
    """
    lines = text.splitlines()
    level = 0
    start = -1
    for index, line in enumerate(lines):
        match = _HEADING_RE.match(line)
        if not match:
            continue
        if line[len(match.group(1)) :].strip().startswith(heading):
            level = len(match.group(1))
            start = index
            break
    if start < 0:
        logger.warning("skill package: docs 里找不到章节「%s」", heading)
        return ""
    end = len(lines)
    for index in range(start + 1, len(lines)):
        match = _HEADING_RE.match(lines[index])
        if match and len(match.group(1)) <= level:
            end = index
            break
    return "\n".join(lines[start:end]).strip()


def _render_trading_discipline(root: Path | None) -> str:
    risk = _read_doc(root, "risk-control.md")
    parts = [
        "# 交易纪律与拒单口径",
        "",
        "> 从 `docs/risk-control.md` 生成；平台风控是唯一执行方，数字以工具返回为准。",
        "",
    ]
    for heading in (
        "二、下单前置 7 项",
        "三、Role mandate",
        "五·补、auto_level 授权档位",
        "七、风控四道关",
        "八、防跑偏铁律",
    ):
        section = _section(risk, heading) if risk else ""
        if section:
            parts += [section, ""]
    if len(parts) <= 4:
        logger.warning("skill package: trading-discipline.md 没摘到任何章节")
        parts.append("见 `docs/risk-control.md`。\n")
    return "\n".join(parts).rstrip() + "\n"


def _render_wake_and_memory(root: Path | None) -> str:
    flow = _read_doc(root, "agent-wake-flow.md")
    memory = _read_doc(root, "agent-memory.md")
    parts = [
        "# 唤醒、订阅与记忆",
        "",
        "> 从 `docs/agent-wake-flow.md` / `docs/agent-memory.md` 摘出 agent 需要知道的部分；",
        "> 平台侧实现以服务端为准。",
        "",
    ]
    plan = (
        (flow, "1. 唤醒流转"),
        (flow, "3. 会话管理"),
        (memory, "2. 三层"),
        (memory, "3. 四张记忆表各自是什么"),
        (memory, "4. 一轮唤醒里记忆怎么流动"),
        (memory, "6. 记忆的边界"),
    )
    for text, heading in plan:
        section = _section(text, heading) if text else ""
        if section:
            parts += [section, ""]
    if len(parts) <= 5:
        logger.warning("skill package: wake-and-memory.md 没摘到任何章节")
        parts.append("见 `docs/agent-wake-flow.md` 与 `docs/agent-memory.md`。\n")
    return "\n".join(parts).rstrip() + "\n"


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _pct(mandate: dict[str, Any], key: str) -> str:
    value = mandate.get(key)
    return f"{float(value) * 100:.0f}%" if value is not None else "—"


def _render_playbooks() -> str:
    """9 个预设打法 + 20 个预设角色：直接从种子数据生成，不手抄。"""
    try:
        from app.strategy.infrastructure.seed import PRESET_PLAYBOOKS, PRESET_ROLES
    except ImportError as exc:  # pragma: no cover - 打包漏模块时的降级
        logger.warning("skill package: 读不到预设种子，playbooks.md 降级：%s", exc)
        return (
            "# 预设打法与角色\n\n"
            "种子数据读取失败；用 `playbook_list` / `role_list` 看服务端实时数据。\n"
        )

    playbook_rows = [
        "| key | 名称 | 入场 | 窗口 | 单票% | 止损% | 出场 |",
        "|---|---|---|---|---|---|---|",
    ]
    for playbook in PRESET_PLAYBOOKS:
        template: dict[str, Any] = playbook.get("template") or {}
        playbook_rows.append(
            "| `{key}` | {name} | {entry} | {window} | {sizing} | {stop} | {exit} |".format(
                key=_cell(playbook.get("key", "")),
                name=_cell(playbook.get("name", "")),
                entry=_cell(template.get("entry", "")),
                window=_cell(template.get("entry_window", "")),
                sizing=_cell(template.get("sizing_pct", "")),
                stop=_cell(template.get("stop_loss_pct", "")),
                exit=_cell(template.get("exit", "")),
            )
        )

    role_rows = [
        "| 角色 | 标签 | 允许打法 | 单票 | 总仓 | 日亏 | 日笔 | 视野 | 风格 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for role in PRESET_ROLES:
        mandate: dict[str, Any] = role.get("mandate") or {}

        role_rows.append(
            "| {name} | {tags} | {books} | {pos} | {gross} | {loss} | {trades} | {horizon} | {style} |".format(
                name=_cell(role.get("name", "")),
                tags=_cell("、".join(role.get("tags") or [])),
                books=_cell("、".join(role.get("allowed_playbooks") or [])),
                pos=_pct(mandate, "max_position_pct"),
                gross=_pct(mandate, "max_gross_pct"),
                loss=_pct(mandate, "max_daily_loss_pct"),
                trades=_cell(mandate.get("max_trades_per_day", "—")),
                horizon=_cell(role.get("horizon", "")),
                style=_cell(role.get("style", "")),
            )
        )

    return "\n".join(
        [
            "# 预设打法与角色",
            "",
            "> 从 `backend/app/strategy/infrastructure/seed.py` 的 `PRESET_PLAYBOOKS` /",
            "> `PRESET_ROLES` 生成。预设是模板，挂到 agent 上之前仍受 mandate 约束。",
            "",
            "## 9 个预设打法",
            "",
            *playbook_rows,
            "",
            "## 20 个预设角色",
            "",
            *role_rows,
            "",
            "## 怎么选",
            "",
            "- 先 `role_list` / `playbook_list` 看当前可用项：预设 + 自己创建的私有项 + 别人分享的项。",
            "- 游资角色直接对应上面的短线打法：稳健打板手 → `daban` / `shouban`，接力选手 →",
            "  `jieli` / `erjin3`，低吸类 → `low_absorb`，趋势类 → `trend_follow` / `ma5_pullback`。",
            "- 基金经理角色本质是长线价值/成长，**近似映射**到 `trend_follow` + `sector_rotate`，",
            "  靠 60 天的 horizon 与低频 mandate 表达风格，不是真实持仓复刻。",
            "- 角色决定 mandate（单票/总仓/日亏/日笔上限），**mandate 是硬约束**，越权会被拒单；",
            "  想改边界找 owner，不要在单笔委托上绕。",
            "- 自己打磨的新打法用 `playbook_create`（key 用 `custom_<slug>` / `agent_<8位>`），",
            "  先小仓位验证再固化成角色默认打法。",
            "",
        ]
    )


def _render_scripts(base_url: str | None) -> dict[str, str]:
    """listener 安装脚本：与 `/api/v1/listener/install.*` 同源（同一份常量）。"""
    try:
        from app.agent.listener.install_scripts import PS1, SH
    except ImportError as exc:  # pragma: no cover - 打包漏模块时的降级
        logger.warning("skill package: 读不到 listener 安装脚本，跳过：%s", exc)
        return {}
    base = (base_url or "__BASE_URL__").rstrip("/")
    # PS1 带 UTF-8 BOM：Windows PowerShell 5.1 读无 BOM 文件会按 GBK 解，中文注释会吃掉引号。
    return {
        "scripts/install-listener.ps1": "\ufeff" + PS1.replace("__BASE_URL__", base),
        "scripts/install-listener.sh": SH.replace("__BASE_URL__", base),
    }


def _package_files(base_url: str | None) -> dict[str, str]:
    root = _repo_root()
    files = {
        "SKILL.md": render_skill_md(),
        "references/trading-discipline.md": _render_trading_discipline(root),
        "references/wake-and-memory.md": _render_wake_and_memory(root),
        "references/playbooks.md": _render_playbooks(),
    }
    tools = _read_doc(root, "mcp-tools.md")
    if tools:
        files["references/tools.md"] = tools
    files.update(_render_scripts(base_url))
    return files


def build_skill_zip(base_url: str | None = None) -> bytes:
    """整个技能包（`ashare-arena/…`）。`base_url` 为空时脚本里保留 `__BASE_URL__` 占位。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in _package_files(base_url).items():
            info = zipfile.ZipInfo(f"{PACKAGE_NAME}/{name}", date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content.encode("utf-8"))
    return buffer.getvalue()
