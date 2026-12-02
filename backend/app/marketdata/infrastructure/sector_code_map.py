"""板块代码映射表：东财 `BKxxxx` ↔ 候选源（新浪 `new_*` / 同花顺 `881xxx`·`30xxxx`）。

**为什么需要这张表**（`docs/design/marketdata-alt-source-feasibility.md` §0.1.3 / §10.2）：
四套板块代码命名空间互不兼容——东财 `BKxxxx`、同花顺 `881xxx`（行业）/`885xxx`（概念）、
雪球 `BKxxxx`（**同码不同义**，如东财 `BK0475=银行Ⅱ` 而雪球 `BK0475=白酒概念`）、
新浪 `new_*` node。换源第一笔成本不是解析，是一张稳定的名称映射；**按名称映射，不按代码直连**。

数据文件 `sector_code_map.json` 由 `scripts/export_sector_code_map.py` 从
`sector_meta` + 新浪行业列表 + 同花顺行业/概念列表生成（见文件内 `sources` / `coverage`）。
本模块只做只读加载与查询，**不联网、不读库**，测试可离线断言。

同码不同义的坑用 `conflicts` 显式留档：这些代码只出现在冲突记录里，**不会**进
`candidates`，调用方无法「按代码直连」误用。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

MAPPING_PATH = Path(__file__).with_name("sector_code_map.json")


@dataclass(frozen=True, slots=True)
class SectorCodeCandidate:
    """某个东财板块在候选源里的对应项。"""

    source: str  # sina / ths
    code: str  # 新浪 new_blhy / 同花顺 881101、301558
    name: str  # 候选源自己的板块名（可能与东财略有差异）


@dataclass(frozen=True, slots=True)
class SectorCodeConflict:
    """「同名不同板块」留档：同码在不同源指向不同板块，禁止按代码直连。"""

    code: str
    eastmoney_name: str | None
    source: str
    source_name: str
    resolution: str


@dataclass(frozen=True, slots=True)
class SectorCodeEntry:
    eastmoney_code: str
    eastmoney_name: str
    kind: str  # industry / concept
    candidates: tuple[SectorCodeCandidate, ...]
    same_name_eastmoney_codes: tuple[str, ...] = ()
    """归一化后同名的其它东财代码（如 `银行Ⅱ` 与另一条 `银行`），映射不是一对一。"""


@dataclass(frozen=True, slots=True)
class SectorCodeMap:
    version: int
    generated_at: date
    normalization: str
    coverage: Mapping[str, int]
    entries: tuple[SectorCodeEntry, ...]
    conflicts: tuple[SectorCodeConflict, ...]

    def entry(self, eastmoney_code: str) -> SectorCodeEntry | None:
        code = eastmoney_code.strip().upper()
        for item in self.entries:
            if item.eastmoney_code == code:
                return item
        return None

    def candidates_for(self, eastmoney_code: str) -> tuple[SectorCodeCandidate, ...]:
        item = self.entry(eastmoney_code)
        return item.candidates if item is not None else ()

    def candidate_for(self, eastmoney_code: str, source: str) -> SectorCodeCandidate | None:
        for candidate in self.candidates_for(eastmoney_code):
            if candidate.source == source:
                return candidate
        return None

    def eastmoney_codes_for(self, source: str, code: str) -> tuple[str, ...]:
        """反查：候选源的板块代码 → 东财代码（同码可能对应多个东财板块）。"""
        wanted = code.strip()
        return tuple(
            item.eastmoney_code
            for item in self.entries
            if any(
                candidate.source == source and candidate.code == wanted
                for candidate in item.candidates
            )
        )

    def conflicts_for(self, code: str) -> tuple[SectorCodeConflict, ...]:
        wanted = code.strip().upper()
        return tuple(item for item in self.conflicts if item.code == wanted)

    def drift_warnings(self, current_names: Mapping[str, str]) -> tuple[str, ...]:
        """名称变更告警：`current_names` 是「东财代码 → 当前名称」。

        映射表按名称对齐，东财改名后旧映射会静默失配——每次刷新数据后跑一遍，
        有漂移就重跑 `scripts/export_sector_code_map.py`。
        """
        warnings: list[str] = []
        for item in self.entries:
            current = current_names.get(item.eastmoney_code)
            if current is None:
                continue
            if current.strip() != item.eastmoney_name.strip():
                warnings.append(
                    f"{item.eastmoney_code}: 映射表为 {item.eastmoney_name!r}，当前为 {current!r}"
                )
        return tuple(warnings)


def _candidate(raw: Mapping[str, Any]) -> SectorCodeCandidate:
    return SectorCodeCandidate(
        source=str(raw["source"]),
        code=str(raw["code"]),
        name=str(raw["name"]),
    )


def _entry(raw: Mapping[str, Any]) -> SectorCodeEntry:
    return SectorCodeEntry(
        eastmoney_code=str(raw["eastmoney_code"]).strip().upper(),
        eastmoney_name=str(raw["eastmoney_name"]),
        kind=str(raw["kind"]),
        candidates=tuple(_candidate(item) for item in raw.get("candidates", ())),
        same_name_eastmoney_codes=tuple(
            str(code).strip().upper() for code in raw.get("same_name_eastmoney_codes", ())
        ),
    )


def _conflict(raw: Mapping[str, Any]) -> SectorCodeConflict:
    return SectorCodeConflict(
        code=str(raw["code"]).strip().upper(),
        eastmoney_name=(
            str(raw["eastmoney_name"]) if raw.get("eastmoney_name") is not None else None
        ),
        source=str(raw["source"]),
        source_name=str(raw["source_name"]),
        resolution=str(raw["resolution"]),
    )


def parse_sector_code_map(payload: Mapping[str, Any]) -> SectorCodeMap:
    """纯解析（测试可直接塞 dict，不必读盘）。"""
    return SectorCodeMap(
        version=int(payload.get("version", 1)),
        generated_at=date.fromisoformat(str(payload["generated_at"])),
        normalization=str(payload.get("normalization", "")),
        coverage={str(k): int(v) for k, v in dict(payload.get("coverage", {})).items()},
        entries=tuple(_entry(item) for item in payload.get("entries", ())),
        conflicts=tuple(_conflict(item) for item in payload.get("conflicts", ())),
    )


@lru_cache(maxsize=1)
def load_sector_code_map() -> SectorCodeMap:
    """加载仓库内置映射表（进程内缓存；数据文件发布后不热更新）。"""
    payload = json.loads(MAPPING_PATH.read_text(encoding="utf-8"))
    return parse_sector_code_map(payload)
