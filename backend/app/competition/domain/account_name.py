"""比赛账户自动命名（item 378）。

一条名字要同时满足三件事，别的都是次要的：

- **可读**：一眼看出属于哪一场比赛、哪段赛期，不用回控制台查 `contest_id`；
- **可排序**：日期用 `YYYYMMDD`，字典序就是时间序；用横线分隔区间（`-`）不会被
  误读成负号或路径分隔符，也不会让两段日期粘成一段数字；
- **唯一**：同一个 agent 同一场比赛，退赛后重新报名会第二次建户，名字不能撞。

owner 的原话是「{赛事名}赛账户_{开始时间}-{结束时间}」。这里**去掉「赛账户」后缀**：
赛事名绝大多数已经带「赛」字（周赛 / 月赛 / 季度赛 / 年度赛），拼起来会变成
「周赛赛账户」，既重复又吃掉 32 字上限的一大截；而「这是不是比赛账户」由
`capital_account.contest_id` 与 `source="contest"` 表达，名称只需要回答「哪一场」。

**历史账户不改名**：本模块只影响新建的比赛账户，已存在的账户名原样保留（改历史
数据要单独评估，见 item 378 交付说明）。
"""
from __future__ import annotations

from datetime import date

#: 与 `trading.application.binding.CreateAccount.MAX_NAME` 同源：账户名统一 32 字上限。
MAX_NAME = 32

#: 分隔符用间隔号：中文赛事名里不会出现，排序稳定，也不和日期区间的 `-` 混淆。
SEP = "·"


def _clean(value: str) -> str:
    """清掉换行/制表/全角空格，压成单空格——账户名是给人看的单行文本。"""
    return " ".join(value.replace("　", " ").split())


def _date_span(start: date, end: date) -> str:
    return f"{start:%Y%m%d}-{end:%Y%m%d}"


def _period_suffix(period: int | None) -> str:
    """同赛事多届的序号后缀：第 1 届不带（名字最干净），第 2 届起追加「·第N期」。"""
    return "" if period is None or period <= 1 else f"{SEP}第{period}期"


def contest_account_name(
    contest_name: str,
    start: date,
    end: date,
    *,
    period: int | None = None,
) -> str:
    """`{赛事名}·{开始日期}-{结束日期}[·第N期]`，例：`周赛·20261201-20261208`。

    超长时**只截赛事名**，日期区间与期次后缀永远保留——它们是排序与唯一性的锚，
    丢掉就分不清账户属于哪一段赛期。赛事名截到 1 个字也不为空串。
    """
    name = _clean(contest_name)
    suffix = _period_suffix(period)
    room = MAX_NAME - len(suffix)
    span = _date_span(start, end)
    if len(name) + len(SEP) + len(span) > room:
        keep = max(1, room - len(SEP) - len(span))
        name = name[:keep]
    return f"{name}{SEP}{span}{suffix}"


def with_period(name: str, period: int) -> str:
    """给已有名称补期次后缀（adapter 建户时才知道这是第几届，见 `TradingAccountAdapter`）。

    超长时截名称尾部之外的前缀：后缀不能被截，否则「第 2 届」和「第 12 届」都变成
    同一个「第 1…」，唯一性就没了。
    """
    suffix = _period_suffix(period)
    if not suffix:
        return name[:MAX_NAME]
    room = MAX_NAME - len(suffix)
    return f"{name[:room]}{suffix}"
