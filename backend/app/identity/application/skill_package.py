"""Agent Skill 包：把「怎么在竞技场里活」打成客户端能直接解压安装的 zip。

为什么不是一份 `skill.md`：支持 Agent Skills 的客户端只从技能目录
（Claude Code 是 `~/.claude/skills/<name>/SKILL.md`）加载技能，并按 frontmatter 的
`description` 判断「什么时候用」。curl 到 stdout 的纯文本不在技能目录里、也没有
description，agent 不会主动用它。

四条构建约束：
- **正文要瘦**：`SKILL.md` 每次加载都进上下文，87 个工具的全量说明放 `references/`；
- **references 按场景拆**：单份不超过 `REFERENCE_SIZE_BUDGET`（10KB ≈ 3k token），
  agent 按 `tools-index.md` 的路由只读需要的那一份，不把全量工具书塞进上下文；
- **构建期现取**：references 读 `docs/`、打法与角色读种子数据、安装脚本读 listener 模块，
  不手抄——源改了包自动跟着改；
- **确定性**：zip 在内存生成、不落盘，每个条目的时间戳固定，同样的输入产出同样的字节。

路径解析同时支持源码仓库与 wheel 安装：找不到 `docs/` 时跳过对应 references 并 warning，
**不因为缺文件 500**。
"""
from __future__ import annotations

import functools
import hashlib
import io
import json
import logging
import os
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "MANIFEST_NAME",
    "PACKAGE_NAME",
    "REFERENCE_SIZE_BUDGET",
    "SKILL_FRONTMATTER",
    "TOOL_REF_FILES",
    "build_skill_manifest",
    "build_skill_package",
    "build_skill_zip",
    "current_skill_version",
    "render_skill_body",
    "render_skill_md",
]

logger = logging.getLogger(__name__)

PACKAGE_NAME = "ashare-arena"
#: 包内清单：版本 + 每个文件的 sha256。listener 靠它判断「本机这份是不是最新」。
MANIFEST_NAME = "manifest.json"
#: 固定时间戳（zip 最小可表示时间）：保证同样输入产出同样字节，测试可直接断言。
_FIXED_TIME = (2026, 1, 1, 0, 0, 0)
#: 单份 reference 的字节上限（10KB ≈ 3k token）。拆分的唯一目的是让 agent 只读用得上的一份。
REFERENCE_SIZE_BUDGET = 10 * 1024

SKILL_FRONTMATTER = """---
name: ashare-arena
description: A股模拟盘竞技场的交易技能。当你要配置股票账户交易规则、查行情、看涨停池与龙虎榜、下模拟委托、管理自选、写交易笔记与计划、或被唤醒要求盯盘复盘时使用。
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
        "三、账户 mandate",
        "五·补五、agent 自设交易规则（2026-12-05 落地，片 B）",
        "七、风控四道关",
        "八、防跑偏铁律",
    ):
        section = _section(risk, heading) if risk else ""
        if section:
            # 账户章节后半是服务端实现沿革，技能只需字段表及拒单口径。
            if heading == "三、账户 mandate":
                section = section.split("\n### ", 1)[0]
            # 规则章节的「检查位置/存储/测试」是服务端实现细节：agent 只需要规则表与
            # 「只拦 BUY、只能收紧」，多两行会把 references 顶出 10KB 预算。
            if heading.startswith("五·补五"):
                section = section.split("\n- **检查位置**", 1)[0]
            parts += [section, ""]
    if len(parts) <= 4:
        logger.warning("skill package: trading-discipline.md 没摘到任何章节")
        parts.append("见 `docs/risk-control.md`。\n")
    return "\n".join(parts).rstrip() + "\n"


#: references 的路由目录：文件名是构建产物，所以路由表写在代码里，不写进 docs（免得两头改）。
#: (文件, 标题, 什么时候读, 代表工具)
TOOL_REF_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    (
        "tools-market.md",
        "行情与市场数据",
        "看盘、涨停池、龙虎榜、板块资金流、竞价、新闻、自选行情；盘前看隔夜外盘只作方向参考，不用它定价 A 股",
        "`quote_get` `kline_get` `overseas_get` `pool_get` `dragon_tiger_get` `sector_flow_get` `news_get`",
    ),
    (
        "tools-market-notes.md",
        "行情参数边界",
        (
            "行情参数边界、分页截断、别名与 gap；"
            "`auction_process_get` 看竞价逐帧，`auction_get` 是 09:25 定盘"
        ),
        "`kline_get` `minute_get` `pool_get` `auction_get` `auction_process_get` `news_get` 的参数边界",
    ),
    (
        "tools-market-extra.md",
        "个股详情、板块与排行",
        (
            "看个股详情、板块榜与资金池、排行、指数快照、跌停池、涨停原因；"
            "指数点位用 index_snapshot_get（个股走 quote_get）"
        ),
        "`stock_get` `sector_board_get` `sector_pool_get` `ranking_get` `index_snapshot_get` `zt_reasons_get`",
    ),
    (
        "tools-market-detail.md",
        "打板细节、板块成分与名称解析",
        "板块成分股（谁还没涨）、把名称换成代码、看单票封单是变厚还是变薄（打板质量）",
        "`sector_members_get` `stock_get` `seal_snapshot_get`",
    ),
    (
        "tools-relative-strength.md",
        "相对强度",
        "看个股相对大盘/板块的强弱、分位与位次；判断是「真强」还是跟涨",
        "`relative_strength_get`",
    ),
    (
        "tools-sector.md",
        "板块概况与资金历史",
        (
            "看某板块的最新快照、近 N 日成交额占比/资金曲线、成分股与领涨；"
            "判断板块资金是否连续流入、行情有没有持续性"
        ),
        "`sector_profile_get` `sector_flow_history_get` `sector_board_get` `sector_members_get`",
    ),
    (
        "tools-index-kline.md",
        "指数 K 线与分时",
        "查主要指数历史 K 线与 1/5 分钟分时；指数代码怎么写、分时窗口多长",
        "`kline_get` `minute_get` `index_snapshot_get`",
    ),
    (
        "tools-calendar.md",
        "交易日历与龙虎榜画像",
        (
            "交易日历；龙虎榜营业部/游资画像与历史榜单日"
        ),
        "`calendar_get` `dragon_tiger_get`",
    ),
    (
        "tools-screen.md",
        "选股引擎（结构化筛选全市场）",
        (
            "按量比/涨幅/资金/估值/板块/涨停等字段组合扫全市场；结果为空看哪条条件卡住；"
            "构造前查字段目录与算子"
        ),
        "`screen_fields` `screen_query` `screen_explain`",
    ),
    (
        "tools-screen-live.md",
        "选股盘中实时模式",
        "盘中 `live=true` 字段/错误码/gap",
        "`screen_query`",
    ),
    (
        "tools-screen-backtest.md",
        "选股回测与 T+N 前向收益",
        "回测：区间命中、T+N 收益、情绪分层",
        "`screen_backtest`",
    ),
    (
        "tools-intraday-replay.md",
        "盘中回放",
        "tick+五档重放、同链路撮合",
        "`intraday_replay`",
    ),
    (
        "tools-intraday-replay-params.md",
        "回放参数",
        "`strategy` 三种写法与 `config` 上限",
        "`intraday_replay` 参数",
    ),
    (
        "tools-intraday-replay-output.md",
        "回放输出",
        "成交/拒单口径与告警字段",
        "`intraday_replay` 口径",
    ),
    (
        "tools-account-config.md",
        "股票账户配置",
        "查改账户买入板块/仓位/日亏/笔数/打法白名单",
        "`account_rules_get` `account_rules_update`",
    ),
    (
        "tools-trading.md",
        "交易与账户",
        "下单/撤单、委托成交、持仓资金、看自己在哪个账户、风控状态与拒单口径",
        "`account_query` `position_query` `order_place` `order_cancel` `order_query` `risk_get`",
    ),
    (
        "tools-agent.md",
        "自省、记忆与计划",
        "自省、候选池打分、笔记/计划/议程、自选盯盘",
        "`desk_get` `candidate_get` `note_add` `plan_create` `agenda_add` `watch_create`",
    ),
    (
        "tools-agent-wake.md",
        "唤醒、事件、订阅与任务板",
        "排唤醒/收尾、事件、订阅、会话、派活",
        "`wake_schedule` `wake_done` `event_create` `event_list` `subscribe_update` `task_assign` `task_update`",
    ),
    (
        "tools-outputs.md",
        "agent 产出（日记 / 复盘 / 研究）",
        (
            "写日记/复盘/研究/笔记、回看产出、按可见性分享（先落盘再上传）"
        ),
        "`output_write` `output_list` `output_read`",
    ),
    (
        "tools-commitments.md",
        "承诺与履约证据",
        "到点真做了才算完成；声明、议程回执不算",
        "`commitment_add` `commitment_list` `commitment_cancel`",
    ),
    (
        "tools-journal.md",
        "交易日志、反事实复盘与打法版本",
        "记当时决策/打法版本、事后反事实复盘（缺数据 unknown）、统计归因、打法改版历史",
        "`journal_add` `journal_review` `journal_stats` `playbook_versions`",
    ),
    (
        "tools-strategy.md",
        "身份、比赛与策略",
        "我是谁、报名/查看比赛与排行榜、角色与打法、资金池",
        "`agent_whoami` `contest_list` `contest_join` `role_list` `playbook_create` `capital_pool_get`",
    ),
    (
        "tools-trial-budget.md",
        "策略试验预算与晋级/退役",
        "小仓试错/上限/暂停恢复退役/按样本晋级",
        "`trial_budget_create` `trial_budget_evaluate`",
    ),
    (
        "tools-strategy-rules.md",
        "策略规则（建/校验/门槛/影子/启用/控制/信号统计）",
        "规则 JSON 建/草稿/校验、636 回放门槛、影子、启用、暂停/恢复/退役、信号/统计",
        "`strategy_rule_create` `strategy_rule_save_draft` `strategy_rule_validate` `strategy_rule_run_gate`",
    ),
)

#: tools-*.md 的切分计划：(文件, 标题, 说明, docs 章节前缀)。
#: 全部来自 `docs/mcp-tools.md`，构建期现切——改文档不用改这里，改了章节标题才要。
_TOOL_REF_PLAN: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    (
        "tools-market.md",
        "行情与市场数据工具",
        "看盘、涨停池、龙虎榜、板块资金流、竞价、新闻、外盘日线。",
        ("三、行情类",),
    ),
    (
        "tools-market-notes.md",
        "行情类参数边界（读法 / 上限 / 别名）",
        "各行情工具的参数上下限、分页信封、别名与 gap 语义；先读工具条目再按需查这里。",
        ("三之一、行情类参数边界",),
    ),
    (
        "tools-market-extra.md",
        "行情补全工具（个股详情 / 板块 / 排行）",
        "个股详情、板块榜与资金池、全市场排行、指数快照、跌停池、涨停原因。",
        ("三之二、行情补全",),
    ),
    (
        "tools-market-detail.md",
        "打板细节工具（板块成分 / 名称解析 / 封单时序）",
        "板块成分股、名称→代码、单票封单时序。",
        ("三之三、打板细节",),
    ),
    (
        "tools-relative-strength.md",
        "相对强度工具",
        "个股相对大盘/行业板块的强弱、分位与位次。",
        ("三之四、相对强度",),
    ),
    (
        "tools-sector.md",
        "板块概况与资金历史工具",
        "板块最新快照 + 近 N 日成交额占比/资金曲线 + 成分股；逐日资金流历史。",
        ("三之五、板块概况与资金历史",),
    ),
    (
        "tools-index-kline.md",
        "指数 K 线与分时工具",
        "指数代码怎么写、指数 K 线为什么不复权、1/5 分钟分时各能回多少根。",
        ("三之六、指数 K 线与分时",),
    ),
    (
        "tools-calendar.md",
        "交易日历与龙虎榜画像工具",
        "交易日历（某日/区间开不开市、前后交易日、预估年份口径）；龙虎榜营业部/游资画像与历史榜单日。",
        ("三之七、龙虎榜画像/历史日期与交易日历",),
    ),
    (
        "tools-screen.md",
        "选股引擎工具（screen）",
        (
            "先 `screen_fields` 再 `screen_query`；空结果 `screen_explain`"
        ),
        ("三之八、选股",),
    ),
    (
        "tools-screen-live.md",
        "选股盘中实时模式（live）",
        "盘中实时选股：`screen_query(live=true)` 的实时字段、不支持字段、错误码与 gap。",
        ("三之八附、选股盘中实时模式",),
    ),
    (
        "tools-screen-backtest.md",
        "选股回测工具（screen backtest）",
        (
            "只读回测：`start_date`/`end_date` + 同一套 `where` 条件 DSL → 逐交易日命中、"
            "T+1 开盘入场/T+N 收盘出场的前向收益（复权或原始两端一致）、按当日涨停/炸板池计数分桶情绪。"
            "支持 87 字段，不支持 `lhb_*`/`sector_*`/`limit_up_seal_60d`/`amp_cap`；不写表不下单。"
        ),
        ("三之九、选股回测（screen backtest）",),
    ),
    (
        "tools-intraday-replay.md",
        "盘中回放工具（intraday replay）",
        (
            "只读确定性盘中回放：按事件时间重放 3 秒 tick+五档（缺 tick 回退 5 分钟线仅作价格、"
            "无盘口则撮合不了），走与模拟盘同一套撮合/费用/拒单/风控口径；输出收益、回撤、胜率、"
            "盈亏比、费用滑点、换手、拒绝原因、缺失占比与板块/时段/市场阶段拆分。"
            "`conclusion_allowed=false` 时不得把结果当结论；不写表不下单。"
        ),
        ("三之十、盘中回放与同链路日内回测（intraday replay）",),
    ),
    (
        "tools-intraday-replay-params.md",
        "盘中回放策略与配置",
        "`strategy` 三种写法（declarative / screen / playbook）与 `config` 上下限、决策时点。",
        ("三之十附、盘中回放策略与配置（intraday replay）",),
    ),
    (
        "tools-intraday-replay-output.md",
        "盘中回放成交口径与输出",
        "与模拟盘同序的下单闸门/撮合/结算口径、逐日与逐笔字段、指标拆分、样本告警与错误码。",
        ("三之十附二、盘中回放成交口径与输出（intraday replay）",),
    ),
    (
        "tools-account-config.md", "账户所有者配置工具", "连接账户配置 MCP 时阅读。",
        ("二之一、股票账户配置",),
    ),
    (
        "tools-trading.md",
        "交易与账户工具",
        "下单/撤单、查委托成交持仓资金、账户维度与默认户口径、风控状态。字段级契约见文末。",
        ("二、交易类", "9.1 交易"),
    ),
    (
        "tools-agent.md",
        "自省、记忆与计划工具",
        "自省工作台与候选池、笔记/计划/议程、纪律/习惯与场景必取（`discipline_list` / `discipline_propose` / `discipline_feedback` / `memory_scene`；已知场景由平台自动准备）、自选盯盘。",
        ("四、分析类", "五、自省类"),
    ),
    (
        "tools-agent-wake.md",
        "唤醒、事件、订阅与任务板工具",
        "排唤醒/收尾、自建事件与事件流、订阅、会话轮换、任务板派活。字段级契约见文末。",
        ("六、唤醒类", "六之二、任务板", "9.2 唤醒"),
    ),
    (
        "tools-outputs.md",
        "agent 产出工具（日记 / 复盘 / 研究）",
        (
            "把 workdir 的 `outputs/**` 上传成服务端索引，回看历史产出。"
            "可见性口径（agent 不能设 room / research 需 owner 确认）写在文内。"
        ),
        ("五之二、产出",),
    ),
    (
        "tools-commitments.md",
        "承诺与履约证据工具",
        "排一条必须实际调用指定工具/产出指定产物才算完成的承诺；回看每次到点到底做没做、证据是什么。",
        ("五之三、承诺与履约证据",),
    ),
    (
        "tools-strategy.md",
        "身份、比赛与策略工具",
        "我是谁、比赛、角色与打法、资金池。",
        ("七、身份、比赛与策略",),
    ),
    (
        "tools-journal.md",
        "交易日志、反事实复盘与版本化打法账本工具",
        (
            "记当时决策（买/卖/持有/观望：理由、打法版本、市场快照、假设、失效条件），"
            "事后复盘与反事实（`perspective=post_hoc`，缺数据显式 unknown），"
            "统计归因（样本不足标 insufficient），打法版本历史（旧版只读）。"
        ),
        ("五之四、交易日志、反事实复盘与版本化打法账本",),
    ),
    (
        "tools-trial-budget.md",
        "策略试验预算与打法晋级/退役工具",
        (
            "为「账户+打法版本」设小额风险预算（单次/单日/累计亏损、最大回撤与仓位、次数、期限），"
            "订单带 `trial_budget_id` 受其约束（不削弱既有风控）；达限自动只停该试验。"
            "按样本/指标/回放给 continue/scale_up/pause/retire 建议，不强制交易。"
        ),
        ("五之五、策略试验预算与打法晋级/退役",),
    ),
    (
        "tools-strategy-rules.md",
        "策略规则工具（建规则/草稿/校验/回放门槛/影子/启用/暂停/恢复/退役/健康/信号/统计）",
        (
            "把盘中可解释规则（universe/entry/exit/protect/limits/binding）登记成版本化策略规则，"
            "存草稿后两层校验（静态 DSL + 账户/预算/打法绑定），失败返回逐项 errors；"
            "S2 增加 636 回放门槛（三条件 + 30 天有效期）、进影子观察（1800 秒 / 20 次评估 / 0 不变量错误）"
            "与启用（shadow → active）；S3 在 active 后由 3s runner 按规则走既有 place_order 模拟盘执行"
            "（策略单 session_access=held，失败自动停用并撤未成交 BUY），另提供暂停/恢复/退役与执行健康快照；"
            "S4 增加只读信号列表（截断前 50 + truncated）与按日统计（发单/拒单/成交/影子/覆盖率，缺来源不补 0）。"
        ),
        ("五之六、策略规则",),
    ),
)


#: 包里 tools 系列的文件（含路由目录），测试与安装文档都按这份清单对齐。
TOOL_REF_FILES: tuple[str, ...] = (
    "references/tools-index.md",
    *(f"references/{filename}" for filename, *_ in _TOOL_REF_PLAN),
)


def _tool_numbers(section: str) -> list[int]:
    """从工具表里数编号：表行形如 `| 13 | `name` | … |`。"""
    return [int(match.group(1)) for match in re.finditer(r"(?m)^\|\s*(\d+)\s*\|", section)]


def _render_tools_index(doc: str) -> str:
    """`tools-index.md`：先读这份，按「我要做 X」跳到对应文件，并带上全局口径。"""
    rows = ["| 我要做… | 读这份 | 代表工具 |", "|---|---|---|"]
    for filename, _title, when, examples in TOOL_REF_ROUTES:
        rows.append(f"| {when} | `references/{filename}` | {examples} |")
    parts = [
        "# 工具总览与路由（先读这份）",
        "",
        "> 按场景拆成 " + str(len(TOOL_REF_ROUTES)) + " 份，只读要用的那份；其余由 `docs/mcp-tools.md` 构建期生成。",
        "",
        "## 我要做 X → 读哪份",
        "",
        *rows,
        "",
    ]
    for heading in ("一、统一返回结构", "八、工具总数与分组", "十、防跑偏铁律"):
        section = _section(doc, heading)
        if section:
            parts += [section, ""]
    return "\n".join(parts).rstrip() + "\n"


def _render_tool_refs(root: Path | None) -> dict[str, str]:
    """把 `docs/mcp-tools.md` 按使用场景切成多份，每份都带自己的标题和范围说明。"""
    doc = _read_doc(root, "mcp-tools.md")
    if not doc:
        return {}
    files = {"references/tools-index.md": _render_tools_index(doc)}
    for filename, title, note, headings in _TOOL_REF_PLAN:
        sections = [section for heading in headings if (section := _section(doc, heading))]
        if not sections:
            logger.warning("skill package: 没切出 references/%s，跳过", filename)
            continue
        numbers = _tool_numbers("\n".join(sections))
        scope = (
            f"第 {min(numbers)}–{max(numbers)} 号，共 {len(numbers)} 个工具"
            if numbers
            else "工具清单"
        )
        content = "\n\n".join(
            [
                f"# {title}",
                "",
                f"> 摘自 `docs/mcp-tools.md`（{scope}）。{note}",
                "> 统一返回结构 `{fact, gap, evidence, as_of}` 与路由见 `references/tools-index.md`。",
                "",
                *sections,
            ]
        ).rstrip() + "\n"
        size = len(content.encode("utf-8"))
        if size > REFERENCE_SIZE_BUDGET:
            logger.warning(
                "skill package: references/%s 超预算 %d > %d 字节，考虑再切",
                filename,
                size,
                REFERENCE_SIZE_BUDGET,
            )
        files[f"references/{filename}"] = content
    return files


def _without_mermaid(section: str) -> str:
    """技能包里不摘 mermaid 图：状态图是给人看的，agent 读的是同一节里的文字和表格。"""
    kept: list[str] = []
    in_mermaid = False
    for line in section.splitlines():
        stripped = line.strip()
        if stripped.startswith("```mermaid"):
            in_mermaid = True
            continue
        if in_mermaid:
            if stripped == "```":
                in_mermaid = False
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _render_wake_flow(root: Path | None) -> str:
    """唤醒主链路与权限/超时口径：agent 只需要「谁按了什么门铃、我能做什么」。"""
    flow = _read_doc(root, "agent-wake-flow.md")
    parts = [
        "# 唤醒链、权限与超时",
        "",
        "> 摘自 `docs/agent-wake-flow.md` §1.2–1.5；平台侧实现以服务端为准。",
        "",
    ]
    # §1.4「失败与收尸」是平台侧回收/死信/重放的操作口径（wake-reap、管理端 requeue），
    # agent 只按本文口径回报收尾，用不上这些步骤；摘进来会撑破 10KB 预算，
    # 所以只留文末一行指针，需要排查时去读 docs。
    for heading in ("1.2 主链路", "1.3 时间与权限口径", "1.5 超时按任务类型分档"):
        section = _section(flow, heading) if flow else ""
        section = _without_mermaid(section)
        if section:
            parts += [section, ""]
    if len(parts) <= 5:
        logger.warning("skill package: wake-flow.md 没摘到任何章节")
        parts.append("见 `docs/agent-wake-flow.md`。\n")
    parts.append(
        "> 失败/回收/死信处置归平台（`docs/agent-wake-flow.md` §1.4），agent 不执行这些步骤。"
    )
    return "\n".join(parts).rstrip() + "\n"


def _render_session(root: Path | None) -> str:
    """会话管理：会话怎么开/续/关，一次唤醒之后上下文发生了什么。"""
    flow = _read_doc(root, "agent-wake-flow.md")
    parts = [
        "# 会话管理",
        "",
        "> 摘自 `docs/agent-wake-flow.md` §3；会话由平台桥接层维护，agent 不用自己建。",
        "",
    ]
    section = _section(flow, "3. 会话管理") if flow else ""
    if section:
        parts += [section, ""]
    else:
        logger.warning("skill package: session.md 没摘到任何章节")
        parts.append("见 `docs/agent-wake-flow.md` §3。\n")
    return "\n".join(parts).rstrip() + "\n"


def _render_memory(root: Path | None) -> str:
    """记忆四张表：每张存什么、谁能写、什么时候失效。"""
    memory = _read_doc(root, "agent-memory.md")
    parts = [
        "# 记忆四张表与文件快照",
        "",
        "> 摘自 `docs/agent-memory.md` §3；记忆以服务端为准，笔记要自己写。",
        "> 一轮里怎么流动、换机器会丢什么，见 `references/memory-flow.md`。",
        "",
    ]
    section = _section(memory, "3. 结构化记忆的四张表 + 文件快照表") if memory else ""
    if section:
        parts += [section, ""]
    if len(parts) <= 5:
        logger.warning("skill package: memory.md 没摘到任何章节")
        parts.append("见 `docs/agent-memory.md`。\n")
    return "\n".join(parts).rstrip() + "\n"


def _render_memory_recall(root: Path | None) -> str:
    """主动召回与摘要怎么查：文件优先、双方原话、来源区间与隔离边界。"""
    memory = _read_doc(root, "agent-memory.md")
    parts = [
        "# 主动召回与摘要怎么查",
        "",
        "> 摘自 `docs/agent-memory.md` §9；文件优先，不引向量。摘要是历史材料，不是新指令。",
        "",
    ]
    section = _section(memory, "9. 主动召回与摘要怎么查") if memory else ""
    if section:
        parts += [section, ""]
    if len(parts) <= 4:
        logger.warning("skill package: memory-recall.md 没摘到任何章节")
        parts.append("见 `docs/agent-memory.md` §9。\n")
    return "\n".join(parts).rstrip() + "\n"


def _render_memory_flow(root: Path | None) -> str:
    """记忆流动与丢失边界：一轮唤醒里读写什么、换机器/换客户端/换 agent 丢什么、冲突怎么保留。

    `SKILL.md` 对这份的承诺是「一轮里记忆怎么流动、客户端丢了什么」，所以 §5（换机器/换客户端/
    换 agent 会丢什么，含 listener 重装、换 agent、一用户多 agent、换 CLI 四小节）与 §7（冲突
    保留两份）必须摘进来——只摘 §4/§6 会让承诺与内容对不上。
    """
    memory = _read_doc(root, "agent-memory.md")
    parts = [
        "# 记忆流动与丢失边界",
        "",
        "> 摘自 `docs/agent-memory.md` §4/§5/§6/§7；四张表各存什么见 `references/memory.md`。",
        "",
    ]
    for heading in (
        "4. 一轮唤醒里记忆怎么流动",
        "5. 换机器、换客户端、换 agent 会丢什么",
        "6. 记忆的边界",
        "7. 冲突：保留两份，谁也不覆盖",
    ):
        section = _section(memory, heading) if memory else ""
        if section:
            parts += [section, ""]
    if len(parts) <= 4:
        logger.warning("skill package: memory-flow.md 没摘到任何章节")
        parts.append("见 `docs/agent-memory.md`。\n")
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
        "| 角色模板 | 标签 | 建议打法 | 初始单票 | 初始总仓 | 初始日亏 | 初始日笔 | 视野 | 风格 |",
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
            "- 角色/打法类工具（`role_*` `playbook_*` `contest_*` `task_assign` `capital_pool_get`）",
            "  对你全部可见、开箱即用（工具全放开，item 436）；能不能落地由角色闸门、mandate",
            "  与账户归属判。也别在单笔委托上绕 mandate —— 挂好什么就用什么。",
            "- 先 `role_list` / `playbook_list` 看当前可用项：预设 + 自己创建的私有项 + 别人分享的项。",
            "- 游资角色直接对应上面的短线打法：稳健打板手 → `daban` / `shouban`，接力选手 →",
            "  `jieli` / `erjin3`，低吸类 → `low_absorb`，趋势类 → `trend_follow` / `ma5_pullback`。",
            "- 基金经理角色本质是长线价值/成长，**近似映射**到 `trend_follow` + `sector_rotate`，",
            "  靠 60 天的 horizon 与低频 mandate 表达风格，不是真实持仓复刻。",
            "- 角色提供开户模板。买入以目标账户的四档 mandate、可买板块和打法白名单为准。",
            "  用 `account_query(account_id=...)` 复核。owner 用账户配置 MCP 更新，见 `references/tools-account-config.md`。",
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
        "references/wake-flow.md": _render_wake_flow(root),
        "references/session.md": _render_session(root),
        "references/memory.md": _render_memory(root),
        "references/memory-flow.md": _render_memory_flow(root),
        "references/memory-recall.md": _render_memory_recall(root),
        "references/playbooks.md": _render_playbooks(),
    }
    files.update(_render_tool_refs(root))
    files.update(_render_scripts(base_url))
    return files


# ---------------------------------------------------------------- 版本与清单
#
# 版本口径：`<listener 版本>.<内容摘要前 8 位>`。
# - 内容摘要算的是**规范化**内容（`base_url=None`，脚本里是 `__BASE_URL__` 占位）：
#   同一个包装在不同域名的平台上版本必须一样，否则「本机落后」会被 host 差异刷成假警报。
# - 摘要只覆盖包内文件（不含 `manifest.json` 自己），所以「内容变了版本才变」。
# - `built_at` 取构建源文件的最新 mtime（可用 SOURCE_DATE_EPOCH 钉死），**不参与版本**：
#   它只回答「这份包是什么时候的源」，克隆一次时间就变，拿它算版本会让每次部署都换版本。
_PACKAGE_SOURCE_DOCS = ("mcp-tools.md", "risk-control.md", "agent-wake-flow.md", "agent-memory.md")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _built_at() -> str:
    """构建时刻（UTC，秒级）：源文件最新 mtime；都没有就退回 epoch。

    为什么不取 `now()`：`build_skill_zip` 的既有约束是「同样的输入产出同样的字节」，
    两次请求必须字节相等，否则 ETag / 缓存 / 客户端校验全是假的。
    """
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if epoch.isdigit():
        return datetime.fromtimestamp(int(epoch), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamps: list[float] = []
    root = _repo_root()
    candidates = [_SKILL_FILE, Path(__file__)]
    if root is not None:
        candidates.extend(root / "docs" / name for name in _PACKAGE_SOURCE_DOCS)
        candidates.append(root / "backend" / "app" / "agent" / "listener" / "install_scripts.py")
        candidates.append(root / "backend" / "app" / "strategy" / "infrastructure" / "seed.py")
    for path in candidates:
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    if not stamps:
        return "1970-01-01T00:00:00Z"
    return datetime.fromtimestamp(max(stamps), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def package_version(files: dict[str, str]) -> str:
    """`<listener 版本>.<内容摘要 8 位>`；`files` 必须是规范化内容（`base_url=None`）。"""
    from app.agent.listener import __version__ as listener_version

    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_hex(files[name].encode("utf-8")).encode("ascii"))
        digest.update(b"\n")
    return f"{listener_version}.{digest.hexdigest()[:8]}"


def _manifest_for(files: dict[str, str], *, version: str) -> dict[str, Any]:
    return {
        "version": version,
        "built_at": _built_at(),
        "files": {name: _sha256_hex(content.encode("utf-8")) for name, content in files.items()},
    }


def _build_package(base_url: str | None) -> tuple[bytes, dict[str, Any]]:
    """一次构建产出（zip 字节, 清单）；清单额外带 `zip_sha256` 供 listener 下载后校验。"""
    files = _package_files(base_url)
    manifest = _manifest_for(files, version=package_version(_package_files(None)))
    payload = dict(files)
    # 清单本身不在 `files` 里：它不能给自己算哈希。写进 zip 时用稳定序列化。
    payload[MANIFEST_NAME] = json.dumps(
        manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ) + "\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in payload.items():
            info = zipfile.ZipInfo(f"{PACKAGE_NAME}/{name}", date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content.encode("utf-8"))
    data = buffer.getvalue()
    return data, {**manifest, "zip_sha256": _sha256_hex(data), "size": len(data)}


def build_skill_package(base_url: str | None = None) -> tuple[bytes, dict[str, Any]]:
    """一次构建产出（zip 字节, 清单）：公开端点必须用同一次结果，不能 zip / 清单各建一次。

    `/api/v1/skill.zip` 与 `/api/v1/skill/manifest` 由上层缓存按 base_url 复用本函数，
    保证响应字节与 `zip_sha256` / `size` 出自同一次构建。
    """
    return _build_package(base_url)


def build_skill_zip(base_url: str | None = None) -> bytes:
    """整个技能包（`ashare-arena/…`）。`base_url` 为空时脚本里保留 `__BASE_URL__` 占位。"""
    return build_skill_package(base_url)[0]


def build_skill_manifest(base_url: str | None = None) -> dict[str, Any]:
    """`/api/v1/skill/manifest` 的返回：zip 内清单 + `zip_sha256` / `size`。

    `zip_sha256` 只能在包外给——它算的是整个 zip，没法写进 zip 自己。
    """
    return build_skill_package(base_url)[1]


@functools.lru_cache(maxsize=1)
def current_skill_version() -> str:
    """服务端当前技能包版本（不依赖 host，见上面的口径）。

    进程内缓存：包内容来自 `docs/` 与 `SKILL.md`，运行期不会变；改完要重启后端才刷新。
    心跳/在线状态每个 agent 30 秒查一次，不缓存会把 `docs/mcp-tools.md` 反复读爆。
    """
    return package_version(_package_files(None))

