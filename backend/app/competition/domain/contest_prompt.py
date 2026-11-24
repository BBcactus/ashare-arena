"""比赛提示词模板（版本化，比赛创建时快照进 contest 行）。

为什么模板放代码、快照放库：
- 模板是产品文案，跟代码一起 review / 测试 / 回滚，git 就是版本历史，不为一份纯文本
  多建一张表；
- 比赛创建时把渲染结果连同版本号写进 ``contest.prompt_text`` / ``prompt_version``，
  agent 读到的是「本场那一版」。之后模板升级只影响新赛事，不会悄悄改掉已开赛比赛的规则。

改文案时**必须**同步递增 ``CONTEST_PROMPT_VERSION``。
"""

from __future__ import annotations

from typing import Any

from app.competition.domain.models import Contest

CONTEST_PROMPT_VERSION = 1


def _pct(value: Any) -> str:
    """把 0.2 / "0.2" 统一渲染成 20%；非法值原样返回，不猜。"""
    try:
        return f"{float(value):.0%}"
    except (TypeError, ValueError):
        return str(value)


def _yes_no(value: Any) -> str:
    return "允许" if value else "不允许"


def rules_summary(contest: Contest) -> dict[str, Any]:
    """规则摘要：通知 payload 用，字段与 ``Contest.params`` 保持同名。"""
    params = contest.params or {}
    return {
        "max_position_pct": params.get("max_position_pct"),
        "max_gross_pct": params.get("max_gross_pct"),
        "max_daily_loss_pct": params.get("max_daily_loss_pct"),
        "max_trades_per_day": params.get("max_trades_per_day"),
        "bust_threshold": params.get("bust_threshold"),
        "allow_boards": params.get("allow_boards"),
        "forbidden": list(params.get("forbidden") or []),
        "allow_transfer": params.get("allow_transfer"),
    }


def render_contest_prompt(contest: Contest) -> str:
    """渲染本场提示词：参赛标准 + 操作说明 + 风控要求。"""
    rules = rules_summary(contest)
    forbidden = "、".join(str(item) for item in rules["forbidden"]) or "无"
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
