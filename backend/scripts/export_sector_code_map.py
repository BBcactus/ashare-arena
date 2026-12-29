#!/usr/bin/env python
"""生成「东财板块代码 <=> 候选源代码」映射表（P4b 板块成分换源的前置数据）。

四套板块代码命名空间互不兼容（东财 `BKxxxx` / 同花顺 `881xxx` 与 `885xxx` /
雪球 `BKxxxx` / 新浪 `new_*`），换源不能按代码直连，必须先有一张按**名称**对齐的
静态映射表。本脚本从三处真实来源生成 `app/marketdata/infrastructure/sector_code_map.json`：

1. 东财板块清单：本地 `sector_meta` 表（`kind in ('industry','concept')`，由日常采集落库）；
2. 新浪行业：`newSinaHy.php?param=block`（只有行业，`new_*` node）；
3. 同花顺行业/概念：`q.10jqka.com.cn/thshy/`（`881xxx`）与 `/gn/`（`30xxxx`）。

匹配口径：板块名称 NFKC 归一化 + 去掉「行业/板块/概念/Ⅱ/Ⅲ」后缀后**逐字相等**。
不做模糊匹配——模糊匹配会把「银行」和「银行Ⅱ」之外的同名不同板块混进来，正是调研
§0.1.3 要锁住的坑。

用法（在 `backend/` 下）：

    python -m scripts.export_sector_code_map            # 写回默认路径
    python -m scripts.export_sector_code_map --check    # 只比对，不写；有漂移退出 1

`--check` 供 CI/人工巡检用：上游改名或本地 `sector_meta` 更新后，映射表会漂移。
退出码：0 一致；1 有漂移或抓取失败。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "app" / "marketdata" / "infrastructure" / "sector_code_map.json"

SINA_HY_URL = "https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php?param=block"
THS_INDUSTRY_LIST_URL = "https://q.10jqka.com.cn/thshy/"
THS_CONCEPT_LIST_URL = "https://q.10jqka.com.cn/gn/"
HEADERS = {"User-Agent": "Mozilla/5.0"}

# 名称归一化要剥离的后缀：东财带「Ⅱ/Ⅲ」「行业」，同花顺/新浪更口语化。
_SUFFIXES = ("行业", "板块", "概念", "Ⅱ", "Ⅲ", "II", "III")

# 已知「同名不同板块」：雪球的 `BKxxxx` 与东财同码不同义（调研 §0.1.3 实测）。
# 这些代码不能出现在候选里，只能作为冲突记录留档。
KNOWN_CONFLICTS: tuple[tuple[str, str, str], ...] = (
    ("BK0475", "xueqiu", "白酒概念"),
    ("BK0428", "xueqiu", "食品安全"),
)

_LIST_LINK_RE = re.compile(
    r'href="https?://q\.10jqka\.com\.cn/(?:thshy|gn)/detail/code/(\d{6})/"[^>]*>([^<]{1,30})<'
)


def normalize_board_name(name: str) -> str:
    """板块名称归一化：全角转半角、去空白、剥常见后缀。"""
    text = unicodedata.normalize("NFKC", name).strip()
    for suffix in _SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
    return text.strip()


def _decoding(response: httpx.Response) -> str:
    return response.content.decode("gbk", errors="replace")


def fetch_sina_industries() -> list[tuple[str, str]]:
    response = httpx.get(SINA_HY_URL, headers=HEADERS, timeout=20.0)
    response.raise_for_status()
    text = _decoding(response)
    body = text.split("=", 1)[1].strip().rstrip(";")
    payload = json.loads(body)
    rows: list[tuple[str, str]] = []
    for value in payload.values():
        parts = str(value).split(",")
        if len(parts) < 2:
            continue
        rows.append((parts[0], parts[1]))
    return rows


def fetch_ths_list(url: str) -> list[tuple[str, str]]:
    response = httpx.get(url, headers=HEADERS, timeout=20.0)
    response.raise_for_status()
    return _LIST_LINK_RE.findall(_decoding(response))


async def _eastmoney_sectors() -> list[tuple[str, str, str]]:
    from sqlalchemy import text

    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        result = await session.execute(
            text(
                "select board_code, board_name, kind from sector_meta "
                "where kind in ('industry', 'concept') order by board_code"
            )
        )
        return [(str(row[0]), str(row[1]), str(row[2])) for row in result.fetchall()]


def build_map(
    eastmoney: list[tuple[str, str, str]],
    sina: list[tuple[str, str]],
    ths_industry: list[tuple[str, str]],
    ths_concept: list[tuple[str, str]],
) -> dict[str, Any]:
    sina_by_name = {normalize_board_name(name): (code, name) for code, name in sina}
    ths_ind_by_name = {normalize_board_name(name): (code, name) for code, name in ths_industry}
    ths_con_by_name = {normalize_board_name(name): (code, name) for code, name in ths_concept}

    # 同名不同板块：同一个归一化名称落在多个东财代码上时，不能静默覆盖。
    em_by_norm: dict[str, list[str]] = defaultdict(list)
    for code, name, _kind in eastmoney:
        em_by_norm[normalize_board_name(name)].append(code)

    entries: list[dict[str, Any]] = []
    for code, name, kind in eastmoney:
        candidates: list[dict[str, str]] = []
        if kind == "industry":
            hit = sina_by_name.get(normalize_board_name(name))
            if hit is not None:
                candidates.append({"source": "sina", "code": hit[0], "name": hit[1]})
            hit = ths_ind_by_name.get(normalize_board_name(name))
            if hit is not None:
                candidates.append({"source": "ths", "code": hit[0], "name": hit[1]})
        else:
            hit = ths_con_by_name.get(normalize_board_name(name))
            if hit is not None:
                candidates.append({"source": "ths", "code": hit[0], "name": hit[1]})
        if not candidates:
            continue
        entry: dict[str, Any] = {
            "eastmoney_code": code,
            "eastmoney_name": name,
            "kind": kind,
            "candidates": candidates,
        }
        same_name = [other for other in em_by_norm[normalize_board_name(name)] if other != code]
        if same_name:
            entry["same_name_eastmoney_codes"] = sorted(same_name)
        entries.append(entry)

    conflicts = [
        {
            "code": code,
            "eastmoney_name": next(
                (name for em_code, name, _kind in eastmoney if em_code == code), None
            ),
            "source": source,
            "source_name": source_name,
            "resolution": "同名不同板块：按名称映射，禁止按代码直连",
        }
        for code, source, source_name in KNOWN_CONFLICTS
    ]

    return {
        "version": 1,
        "generated_at": date.today().isoformat(),
        "normalization": "NFKC + 去空白 + 剥「行业/板块/概念/Ⅱ/Ⅲ」后缀后逐字相等",
        "sources": {
            "eastmoney": "sector_meta(kind=industry|concept)",
            "sina": SINA_HY_URL,
            "ths_industry": THS_INDUSTRY_LIST_URL,
            "ths_concept": THS_CONCEPT_LIST_URL,
        },
        "coverage": {
            "eastmoney_sectors": len(eastmoney),
            "sina_industries": len(sina),
            "ths_industries": len(ths_industry),
            "ths_concepts": len(ths_concept),
            "mapped_entries": len(entries),
        },
        "entries": entries,
        "conflicts": conflicts,
    }


def _render(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


async def _run(check: bool, out: Path) -> int:
    eastmoney = await _eastmoney_sectors()
    sina = fetch_sina_industries()
    ths_industry = fetch_ths_list(THS_INDUSTRY_LIST_URL)
    ths_concept = fetch_ths_list(THS_CONCEPT_LIST_URL)
    payload = build_map(eastmoney, sina, ths_industry, ths_concept)
    rendered = _render(payload)

    if check:
        current = out.read_text(encoding="utf-8") if out.exists() else ""
        if current != rendered:
            print(f"sector code map 漂移：{out} 与上游/本地 sector_meta 不一致", file=sys.stderr)
            return 1
        print(f"sector code map ok: {payload['coverage']}")
        return 0

    out.write_text(rendered, encoding="utf-8")
    print(f"wrote {out} ({payload['coverage']})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只比对不写；有漂移退出 1")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    return asyncio.run(_run(args.check, args.out))


if __name__ == "__main__":
    raise SystemExit(main())
