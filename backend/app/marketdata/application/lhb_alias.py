"""龙虎榜营业部全名 → 展示别名的机械派生（别名覆盖维护用）。

**边界**：`lhb_seat_alias` 是人工维护的知识资产（见 `docs/design/concept-sectors.md`
§S5）——「章盟主」「赵老哥」这类游资身份没有任何代码能重建。本模块只做一件事：
从营业部全名里剥出「券商简称 + 营业部地名」，给还没收录的头部活跃席位一个
**展示别名**，让同一营业部的不同 `seat_code`（更名/换通道）至少在席位视图里能归一。

派生结果只能以 `source="auto:seat_name"`、低 `confidence` 写入，并带 note 说明
「非游资身份、待人工确认」；不要用它生成 `lhb_alias_profile`，否则画像表会被
一批没有身份含义的营业部名稀释。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

#: 券商全名的机构后缀，长后缀优先匹配（「证券股份有限公司」先于「股份有限公司」）。
_BROKER_SUFFIXES = (
    "证券股份有限公司",
    "证券有限责任公司",
    "股份有限公司",
    "有限责任公司",
    "有限公司",
)

#: 营业部后缀，长后缀优先；`分公司` 单独处理成 `分`。
_BRANCH_SUFFIXES = ("证券营业部", "证券营业厅", "营业部", "营业厅")
_BRANCH_COMPANY = "分公司"

_SPACE = re.compile(r"\s+")
_EDGE_PUNCT = re.compile(r"^[·\-—_,，、.。]+|[·\-—_,，、.。]+$")


@dataclass(frozen=True, slots=True)
class SeatAliasCandidate:
    """一个待补进别名映射的席位（按活跃度排序后的候选）。"""

    seat_code: str
    seat_name: str
    alias: str
    n_events: int
    buy_amt: Decimal | None = None
    #: 该席位在窗口活跃度榜上的名次（1 起），便于人工回查。
    activity_rank: int = 0


def _clean_name(seat_name: str) -> str:
    """全角转半角、去空白、去「(中国)」这类不承载区分度的中间词。"""
    name = unicodedata.normalize("NFKC", seat_name)
    name = _SPACE.sub("", name)
    return name.replace("(中国)", "")


def derive_seat_alias(seat_name: str | None) -> str | None:
    """从营业部全名派生展示别名；不是营业部全名时返回 None。

    例：
        国信证券股份有限公司浙江互联网分公司 → 国信浙江互联网分
        中信证券股份有限公司上海分公司       → 中信上海分
        东方财富证券股份有限公司昌都两江大道证券营业部 → 东方财富昌都两江大道
        高盛(中国)证券有限责任公司上海浦东新区世纪大道证券营业部 → 高盛上海浦东新区世纪大道
    """
    if not seat_name:
        return None
    name = _clean_name(seat_name)
    for suffix in _BROKER_SUFFIXES:
        if suffix not in name:
            continue
        broker, _, rest = name.partition(suffix)
        if not broker or not rest:
            return None
        for branch_suffix in _BRANCH_SUFFIXES:
            if rest.endswith(branch_suffix):
                rest = rest[: -len(branch_suffix)]
                break
        if rest.endswith(_BRANCH_COMPANY):
            rest = rest[: -len(_BRANCH_COMPANY)] + "分"
        rest = rest.removeprefix("证券")
        rest = _EDGE_PUNCT.sub("", rest)
        if not rest:
            return None
        return f"{broker}{rest}"
    return None


def alias_candidates(
    rows: Sequence[Mapping[str, object]],
    *,
    existing_codes: frozenset[str] | set[str],
    head: int = 100,
) -> list[SeatAliasCandidate]:
    """取活跃度前 `head` 个席位里还没映射的，派生别名。

    `rows` 每行至少含 `seat_code` / `seat_name` / `n_events` / `buy_amt`；
    活跃度按 `(n_events desc, buy_amt desc, seat_code asc)` 排，窗口口径由调用方
    （维护脚本）决定。先截头部再过滤已映射，保证「top100 全覆盖」是可核对的。
    派生失败的行直接跳过——宁缺勿造。
    """
    ordered = sorted(
        rows,
        key=lambda row: (
            -int(str(row.get("n_events") or 0)),
            -Decimal(str(row.get("buy_amt") or 0)),
            str(row.get("seat_code") or ""),
        ),
    )[:head]
    candidates: list[SeatAliasCandidate] = []
    for rank, row in enumerate(ordered, start=1):
        seat_code = str(row.get("seat_code") or "")
        seat_name = row.get("seat_name")
        if not seat_code or not isinstance(seat_name, str):
            continue
        if seat_code in existing_codes:
            continue
        alias = derive_seat_alias(seat_name)
        if alias is None:
            continue
        buy_raw = row.get("buy_amt")
        buy_amt = Decimal(str(buy_raw)) if buy_raw is not None else None
        candidates.append(
            SeatAliasCandidate(
                seat_code=seat_code,
                seat_name=seat_name,
                alias=alias,
                n_events=int(str(row.get("n_events") or 0)),
                buy_amt=buy_amt,
                activity_rank=rank,
            )
        )
    return candidates
