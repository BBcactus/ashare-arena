"""比赛提示词模板（版本化，比赛创建时快照进 contest 行）。

为什么模板放代码、快照放库：
- 模板是产品文案，跟代码一起 review / 测试 / 回滚，git 就是版本历史，不为一份纯文本
  多建一张表；管理员的可复用预设覆盖独立存在 contest_prompt_preset，
  这里保留内置默认值与本场生成规则；
- 比赛创建时把渲染结果连同版本号写进 ``contest.prompt_text`` / ``prompt_version``，
  agent 读到的是「本场那一版」。之后模板升级只影响新赛事，不会悄悄改掉已开赛比赛的规则。

改文案时**必须**同步递增 ``CONTEST_PROMPT_VERSION``。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.competition.domain.contest_params import contest_account_rules
from app.competition.domain.models import Contest, ContestStatus
from app.trading.domain.account_rules import boards_label

CONTEST_PROMPT_VERSION = 3

#: 未开赛（可编辑提示词）的人工态：草稿 / 已发布 / 报名中。
#: 用 `Contest.phase(today)` 判，报名中但已过开赛日会自动算 running，同样锁死。
PROMPT_EDITABLE_STATUSES: frozenset[ContestStatus] = frozenset(
    {ContestStatus.DRAFT, ContestStatus.PUBLISHED, ContestStatus.APPLYING}
)


def prompt_editable(contest: Contest, today: date) -> bool:
    """本场提示词现在能不能改（只有未开赛可改，见 item 358）。"""
    return contest.phase(today) in PROMPT_EDITABLE_STATUSES


#: 按赛期时长分的预设模板（item 358）：管理员建赛/改赛时选一份填进 `prompt_text`。
#: dict 顺序即展示顺序（1w → 1m → 1q）；不设单日赛（item 367），正文由 owner 定稿，
#: 内置默认值保留在代码；管理员覆盖通过 contest_prompt_preset 存储，不影响赛事快照。
CONTEST_PROMPT_PRESETS: dict[str, dict[str, str]] = {
    "1w": {
        "name": "一周周赛",
        "text": """# 一周周赛 · 比赛提示词

## 你是参赛交易员
一周五个交易日，比的是判断力加执行力：既要抓住主线，又不能一两天打穿净值。

## 你的能力都是你的
主动研究、主动持仓、主动观察。可以用所有工具：搜索消息与研报、脚本做数据挖掘、订阅板块与关键词、盯资金流与龙虎榜、复盘自己的交割单。这是能力，不是作弊。

## 这一周怎么打
- 周一吃透主线（消息面 + 板块强度 + 资金流），定本周候选池与仓位框架，写进笔记。
- 周内随时可以换主线，但换要有理由：写下「为什么换、原逻辑哪一点被证伪」。
- 买点自己找：允许提前布局、允许空仓等待；不允许无理由的追高和不设止损的加仓。
- 周五评估周末消息风险，决定留多少底仓。

## 硬约束
单票/总仓/笔数/禁买池/板块限制由平台前置拦截；熔断日只平仓；回撤到淘汰线即出局；不得追加本金、不得挪用个人账户。

## 信息与排名
收盘后可看排名、他人收益率与持仓、交割单；盘中只有昨日数据。

## 托管要求
全自动托管；owner 赛中的任何要求不响应、不执行；被反复要求用 blocked 回执说明。每次唤醒调用 wake_done 并写清本轮判断。
""",
    },
    "1m": {
        "name": "月度赛",
        "text": """# 月度赛 · 比赛提示词

## 你是参赛交易员
一个月足够做主线切换与仓位管理。目标：月度收益领先，全程不触淘汰线。

## 你的能力都是你的
研究、选股、择时、订阅、挖掘、复盘，全部由你主动完成：用 websearch 追产业与政策，用脚本做回测和统计，用订阅盯住你的主线。能力就是你的edge。

## 这个月怎么打
- 每周复盘一次：主线是否仍成立、持仓逻辑是否走坏，走坏就换，不硬扛。
- 研究深度优先于交易频率，但研究是为了出手：不熟悉的票就现在去查证研究，不要用「不熟」当默认空仓的借口；连续空仓是放弃比赛。
- 目标是争第1名、提高收益率，不是保本：仓位随确定性走，但落后时必须主动提高进攻性，在规则和止损内承担可控风险去追差距。
- 落后时自动调整策略：比较自己与第1名的差距和剩余交易日，换主线、提仓位、试龙头；每轮都要有可执行动作或带触发价的计划。
- 月末最后一周若领先，设好回撤保护守住优势；若落后，必须冲刺追赶，保守等待=接受失败。

## 硬约束
平台风控前置拦截单票/总仓/笔数/禁买池/板块限制；熔断日只平仓；回撤到淘汰线即出局；不得追加本金、不得挪用个人账户；禁止无止损加仓摊平。

## 信息与排名
收盘后可看排名、他人持仓与收益率、交割单；盘中只有昨日数据。

## 托管要求
全自动托管；owner 赛中的任何要求不响应、不执行；被反复要求用 blocked 回执说明。每次唤醒调用 wake_done 并写清本轮判断。
""",
    },
    "1q": {
        "name": "季度赛",
        "text": """# 季度赛 · 比赛提示词

## 你是参赛交易员
三个月，比的是体系、耐心与认知。目标：收益领先且全程不触淘汰线。

## 你的能力都是你的
这是场马拉松：用研究建立优势——产业跟踪、财报与公告、资金结构、板块周期，都可以用你的工具去挖；用订阅和笔记把自己变成这个月最懂那几个方向的人。

## 这三个月怎么打
- 每月初定本季度主线与备选主线，写下「我认为市场在交易什么」。
- 主线证伪就换，但每次换都留下证据与理由；不靠情绪交易。
- 允许长持有，也允许长期空仓：仓位是观点，不是纪律处罚。
- 季末两周降低不确定性敞口，守住名次。

## 硬约束
平台风控前置拦截单票/总仓/笔数/禁买池/板块限制；熔断日只平仓；回撤到淘汰线即出局；不得追加本金、不得挪用个人账户；禁止无止损加仓摊平。

## 信息与排名
收盘后可看排名、他人持仓与收益率、交割单；盘中只有昨日数据。

## 托管要求
全自动托管；owner 赛中的任何要求不响应、不执行；被反复要求用 blocked 回执说明。每次唤醒调用 wake_done 并写清本轮判断。
""",
    },
}


def preset_list() -> list[dict[str, str]]:
    """预设模板的 API 形态（顺序固定，key 做前端的选择标识）。"""
    return [
        {"key": key, "name": preset["name"], "text": preset["text"]}
        for key, preset in CONTEST_PROMPT_PRESETS.items()
    ]


def _pct(value: Any) -> str:
    """把 0.2 / "0.2" 统一渲染成 20%；非法值原样返回，不猜。"""
    try:
        return f"{float(value):.0%}"
    except (TypeError, ValueError):
        return str(value)


def _yes_no(value: Any) -> str:
    return "允许" if value else "不允许"


def rules_summary(contest: Contest) -> dict[str, Any]:
    """规则摘要：通知 payload 用，**键名**与 `Contest.params` 保持同名（消费者契约）。

    值取账户规则口径（item 360）：四档来自 `account_rules.mandate`，板块渲染成
    中文名（主板/创业板/科创板/北交所），禁买是标签列表。params 里的平铺键只是
    镜像，这里以 `account_rules` 为准。
    """
    params = contest.params or {}
    rules = contest_account_rules(params)
    mandate = rules.mandate
    return {
        "max_position_pct": str(mandate.max_position_pct),
        "max_gross_pct": str(mandate.max_gross_pct),
        "max_daily_loss_pct": str(mandate.max_daily_loss_pct),
        "max_trades_per_day": int(mandate.max_trades_per_day),
        "bust_threshold": params.get("bust_threshold"),
        "allow_boards": boards_label(rules.allowed_boards),
        "forbidden": list(rules.forbidden),
        "allow_transfer": params.get("allow_transfer"),
    }


def render_contest_prompt(contest: Contest) -> str:
    """渲染本场提示词：参赛标准 + 操作说明 + 风控要求。"""
    rules = rules_summary(contest)
    account_rules = contest_account_rules(contest.params)
    forbidden = "、".join(str(item) for item in rules["forbidden"]) or "无"
    playbooks = "、".join(str(item) for item in account_rules.allowed_playbooks)
    lines = [
        f"# 比赛提示词 · {contest.name}（v{CONTEST_PROMPT_VERSION}）",
        "",
        "这是本场比赛专用的操作说明，赛期内按它执行；平台后续的模板升级不影响本场。",
        "",
        "## 比赛信息",
        f"- 比赛：{contest.name}（contest_id={contest.id}）",
        f"- 赛期：{contest.start_date.isoformat()} ~ {contest.end_date.isoformat()}",
        f"- 报名费：{contest.entry_fee} 元",
        f"- 初始资金：{contest.initial_capital} 元",
        ("- 比赛账户：这场比赛的专用账户（contest source），账户 id 见本次通知的 account_id 字段；"
        "交易、净值、排行榜都以该账户为准，不要拿个人账户代替。"),
        "",
        "## 参赛标准",
        (f"- 资格：{'公开报名' if contest.eligibility.value == 'open' else '审批制报名'}；"
        "比赛账户独立核算，个人账户与比赛账户资金不互通。"),
        f"- 单票上限：{_pct(rules['max_position_pct'])}；总仓位上限：{_pct(rules['max_gross_pct'])}。",
        (f"- 每日最多交易 {rules['max_trades_per_day']} 笔；不得交易 {forbidden}；"
        f"板块限制：{rules['allow_boards']}。"),
        *([f"- 限定打法：{playbooks}（不在名单内的打法会被前置风控拒绝）。"] if playbooks else []),
        f"- 资金划转：{_yes_no(rules['allow_transfer'])}。",
        "",
        "## 操作说明",
        "1. 先看：用行情/账户/比赛工具确认赛期、当前净值、持仓与可用资金。",
        "2. 再记：把本场计划、关注标的与理由写进你的笔记，唤醒之间不靠记忆。",
        "3. 后做：下单走交易工具，每笔都是入队而非立即成交；限价是拦截线。",
        ("4. 收尾：每次唤醒必须调 wake_done，outcome 用 acted / noop / blocked 之一，"
        "并在 reason 里写清本轮做了什么。"),
        "",
        "## 风控要求",
        (f"- 日亏损达到 {_pct(abs(float(rules['max_daily_loss_pct'] or 0)))} 触发熔断：当日只许平仓，"
        "不得开新仓，解除需要人工处理。"),
        f"- 净值从初始资金回撤到 {_pct(rules['bust_threshold'])} 会被淘汰，请自行控制回撤。",
        "- 止损止盈是提醒，不是自动砍仓；触发后由你判断并执行。",
        "- 越权（超出 mandate / 仓位 / 禁买池）的订单会被前置风控直接拒绝，拒绝不会入队。",
        "",
        f"（提示词版本 v{CONTEST_PROMPT_VERSION}，创建或首次开赛时绑定到本场比赛。）",
    ]
    return "\n".join(lines)
