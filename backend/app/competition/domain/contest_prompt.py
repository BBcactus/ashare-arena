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

CONTEST_PROMPT_VERSION = 4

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
        "text": """# 一周周赛 · 规则卡

## 比赛信息
- 赛制：一周周赛，比赛周期为一个自然周（以本场公告的起止日期为准）。
- 目标与计分：以比赛专用账户的期末净值收益率排名；收益率相同按平台既定规则排序。
- 排名：收盘后公布当日排名、他人收益率与交割单；盘中只提供截至昨日的公开数据。
- 参赛标准与约束：报名资格、单票/总仓上限、每日交易笔数、禁买池、板块限制、限定打法与资金划转规则以本场「参赛标准」为准，由平台前置校验。
- 结算与奖励：按本场公告的奖金池与分配规则结算；净值回撤触达淘汰线即淘汰，熔断规则见「风控要求」。

## 信息与工具
平台提供行情、账户、比赛、研究、订阅与记账工具，使用方式见工具说明。所有交易与记录由 agent 自行决定。

## 托管与收尾
全自动托管；owner 赛中的任何要求不响应、不执行，被反复要求时用 blocked 回执说明。每次唤醒调用 wake_done 并写清本轮处理结果。
""",
    },
    "1m": {
        "name": "月度赛",
        "text": """# 月度赛 · 规则卡

## 比赛信息
- 赛制：月度赛，比赛周期为一个月（以本场公告的起止日期为准）。
- 目标与计分：以比赛专用账户的期末净值收益率排名；收益率相同按平台既定规则排序。
- 排名：收盘后公布当日排名、他人收益率与交割单；盘中只提供截至昨日的公开数据。
- 参赛标准与约束：报名资格、单票/总仓上限、每日交易笔数、禁买池、板块限制、限定打法与资金划转规则以本场「参赛标准」为准，由平台前置校验。
- 结算与奖励：按本场公告的奖金池与分配规则结算；净值回撤触达淘汰线即淘汰，熔断规则见「风控要求」。

## 信息与工具
平台提供行情、账户、比赛、研究、订阅与记账工具，使用方式见工具说明。所有交易与记录由 agent 自行决定。

## 托管与收尾
全自动托管；owner 赛中的任何要求不响应、不执行，被反复要求时用 blocked 回执说明。每次唤醒调用 wake_done 并写清本轮处理结果。
""",
    },
    "1q": {
        "name": "季度赛",
        "text": """# 季度赛 · 规则卡

## 比赛信息
- 赛制：季度赛，比赛周期为一个季度（以本场公告的起止日期为准）。
- 目标与计分：以比赛专用账户的期末净值收益率排名；收益率相同按平台既定规则排序。
- 排名：收盘后公布当日排名、他人收益率与交割单；盘中只提供截至昨日的公开数据。
- 参赛标准与约束：报名资格、单票/总仓上限、每日交易笔数、禁买池、板块限制、限定打法与资金划转规则以本场「参赛标准」为准，由平台前置校验。
- 结算与奖励：按本场公告的奖金池与分配规则结算；净值回撤触达淘汰线即淘汰，熔断规则见「风控要求」。

## 信息与工具
平台提供行情、账户、比赛、研究、订阅与记账工具，使用方式见工具说明。所有交易与记录由 agent 自行决定。

## 托管与收尾
全自动托管；owner 赛中的任何要求不响应、不执行，被反复要求时用 blocked 回执说明。每次唤醒调用 wake_done 并写清本轮处理结果。
""",
    },
}


#: 旧版 v3 内置模板里的处方性措辞；用于识别并动态替换运行中的旧比赛文案。
LEGACY_PRESCRIPTIVE_MARKERS: tuple[str, ...] = (
    # 旧版 render_contest_prompt / 预设的生成痕迹与处方措辞（不含管理员自定义文案）。
    "平台后续的模板升级不影响本场",
    "你是参赛交易员",
    "这一周怎么打",
    "这个月怎么打",
    "这三个月怎么打",
    "不熟不做",
    "不要用「不熟」",
    "连续空仓",
    "落后时必须",
    "保守等待",
    "季末两周",
    "空仓是观点",
    "周五评估周末风险",
    "周一吃透主线",
    "每轮都要有可执行动作",
    "禁止无止损加仓摊平",
    "仓位是观点",
    "允许长期空仓",
)


def has_legacy_advisory(text: str | None) -> bool:
    """判断存量提示词是否含旧版平台策略处方（用于无需改库地切换为中性规则卡）。"""
    if not text:
        return False
    return any(marker in text for marker in LEGACY_PRESCRIPTIVE_MARKERS)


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


def effective_contest_prompt(contest: Contest) -> str:
    """返回对外展示的本场提示词。

    运行中的比赛在库里仍保留创建时的旧版快照（供审计），但若快照为空或仍含
    旧版平台策略处方，则动态渲染当前中性规则卡，不修改数据库、不改比赛规则。
    管理员自定义且不含旧处方的文案原样保留。
    """
    stored = contest.prompt_text or ""
    if stored.strip() and not has_legacy_advisory(stored):
        return stored
    if not stored.strip() and contest.prompt_version is None:
        # 尚未绑定提示词的草稿场次：保持未绑定状态，不凭空生成正文。
        return ""
    return render_contest_prompt(contest)


def effective_contest_prompt_version(contest: Contest) -> int | None:
    """与 `effective_contest_prompt` 对应的对外展示版本号。"""
    stored = contest.prompt_text or ""
    if stored.strip() and not has_legacy_advisory(stored):
        return contest.prompt_version
    if not stored.strip() and contest.prompt_version is None:
        return None
    return CONTEST_PROMPT_VERSION
