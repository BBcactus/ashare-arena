"""板块代码映射表契约：东财 `BKxxxx` ↔ 新浪 `new_*` / 同花顺 `881xxx`·`30xxxx`。

**这张表存在的理由**（`docs/design/marketdata-alt-source-feasibility.md` §0.1.3 / §10.2）：
四套板块代码命名空间互不兼容，且雪球与东财**同码不同义**——
东财 `BK0475=银行Ⅱ`，雪球 `BK0475=白酒概念`。换源第一笔成本不是解析，是这张映射；
按名称映射，**禁止按代码直连**。

数据文件由 `scripts/export_sector_code_map.py` 从 `sector_meta` + 新浪行业 + 同花顺行业/概念
列表生成，本测试对仓库内置文件做只读断言（不联网、不读库）。
"""

from __future__ import annotations

import re
from datetime import date

import pytest

from app.marketdata.infrastructure.sector_code_map import (
    SectorCodeMap,
    load_sector_code_map,
    parse_sector_code_map,
)

_EASTMONEY_RE = re.compile(r"^BK\d{4}$")
_SINA_RE = re.compile(r"^new_[a-z]+$")
_THS_RE = re.compile(r"^(881\d{3}|30\d{4})$")
_KINDS = {"industry", "concept"}


@pytest.fixture(scope="module")
def mapping() -> SectorCodeMap:
    return load_sector_code_map()


# ---- 文件形状与覆盖范围


def test_file_is_well_formed(mapping: SectorCodeMap) -> None:
    assert mapping.version >= 1
    assert mapping.generated_at <= date(2030, 1, 1)
    assert mapping.normalization  # 归一化规则必须写清（NFKC + 去后缀）
    assert mapping.entries
    assert mapping.conflicts


def test_coverage_matches_entries(mapping: SectorCodeMap) -> None:
    coverage = mapping.coverage
    assert coverage["mapped_entries"] == len(mapping.entries)
    assert coverage["eastmoney_sectors"] > 1000
    assert coverage["sina_industries"] >= 40
    assert coverage["ths_industries"] >= 100
    assert coverage["ths_concepts"] >= 300
    # 行业要全覆盖（新浪 JSON 能给全），概念是「主要概念」（同花顺 HTML 只给能解析的）
    industry = [item for item in mapping.entries if item.kind == "industry"]
    concept = [item for item in mapping.entries if item.kind == "concept"]
    assert industry and concept
    assert len(industry) + len(concept) == len(mapping.entries)


def test_every_entry_has_valid_shape(mapping: SectorCodeMap) -> None:
    seen: set[str] = set()
    for item in mapping.entries:
        assert _EASTMONEY_RE.match(item.eastmoney_code), item
        assert item.eastmoney_code not in seen, f"重复东财代码 {item.eastmoney_code}"
        seen.add(item.eastmoney_code)
        assert item.kind in _KINDS
        assert item.eastmoney_name.strip()
        # 中文名被转义成 \uXXXX 就是编码坏了（纯英文板块名如 OLED/ETC 合法）
        assert "\\u" not in item.eastmoney_name and "%u" not in item.eastmoney_name
        assert item.candidates, f"{item.eastmoney_code} 没有候选源"
        assert len({(c.source, c.code) for c in item.candidates}) == len(item.candidates)


def test_candidate_codes_match_their_namespace(mapping: SectorCodeMap) -> None:
    for item in mapping.entries:
        for candidate in item.candidates:
            assert candidate.source in {"sina", "ths"}, candidate
            pattern = _SINA_RE if candidate.source == "sina" else _THS_RE
            assert pattern.match(candidate.code), f"{item.eastmoney_code} → {candidate}"
            assert candidate.name.strip()


# ---- 「同名不同板块」的坑（本表的验收点）


def test_bk0475_maps_by_name_not_by_code(mapping: SectorCodeMap) -> None:
    """东财 `BK0475` 是银行Ⅱ → 同花顺 `881155` 银行；雪球同码是白酒概念。"""
    entry = mapping.entry("BK0475")
    assert entry is not None
    assert entry.eastmoney_name == "银行Ⅱ"

    ths = mapping.candidate_for("BK0475", "ths")
    assert ths is not None
    assert ths.code == "881155"
    assert ths.name == "银行"

    # 雪球同码不同义：只留在 conflicts 里，绝不进 candidates（禁止按代码直连）
    conflicts = mapping.conflicts_for("BK0475")
    assert conflicts
    xueqiu = [item for item in conflicts if item.source == "xueqiu"]
    assert xueqiu
    assert xueqiu[0].source_name == "白酒概念"
    assert xueqiu[0].eastmoney_name == "银行Ⅱ"
    assert xueqiu[0].source_name != entry.eastmoney_name
    assert mapping.candidate_for("BK0475", "xueqiu") is None


def test_bk0428_conflict_is_recorded_and_not_short_circuited(mapping: SectorCodeMap) -> None:
    """东财 `BK0428` 是电力，雪球同码是食品安全。"""
    entry = mapping.entry("BK0428")
    assert entry is not None
    assert entry.eastmoney_name == "电力"
    assert {candidate.source for candidate in entry.candidates} == {"sina", "ths"}
    sina = mapping.candidate_for("BK0428", "sina")
    assert sina is not None and sina.code == "new_dlhy"

    xueqiu = [item for item in mapping.conflicts_for("BK0428") if item.source == "xueqiu"]
    assert xueqiu and xueqiu[0].source_name == "食品安全"
    assert mapping.candidate_for("BK0428", "xueqiu") is None


def test_conflicts_never_leak_into_candidates(mapping: SectorCodeMap) -> None:
    for conflict in mapping.conflicts:
        assert mapping.candidate_for(conflict.code, conflict.source) is None
        assert conflict.resolution


# ---- 查询与反查


def test_lookup_normalizes_input_case(mapping: SectorCodeMap) -> None:
    assert mapping.entry(" bk0475 ") is mapping.entry("BK0475")
    assert mapping.entry("BK0000") is None
    assert mapping.candidates_for("BK0000") == ()
    assert mapping.candidate_for("BK0000", "sina") is None


def test_partial_coverage_is_explicit(mapping: SectorCodeMap) -> None:
    """新浪只有行业、同花顺概念只有 HTML：有的东财板块只映射得到一家。"""
    single = [item for item in mapping.entries if len({c.source for c in item.candidates}) == 1]
    assert single, "至少要有只映射到单源的条目，证明 limitations 不是空话"

    coal = mapping.entry("BK0437")
    if coal is not None:
        assert {candidate.source for candidate in coal.candidates} == {"sina"}
        assert mapping.candidate_for("BK0437", "ths") is None


def test_reverse_lookup(mapping: SectorCodeMap) -> None:
    # 同名的 `银行Ⅱ`(BK0475) 与 `银行`(BK1283) 都指向同花顺 881155——反查是「一对多」
    assert mapping.eastmoney_codes_for("ths", "881155") == ("BK0475", "BK1283")
    assert "BK0428" in mapping.eastmoney_codes_for("sina", "new_dlhy")
    assert mapping.eastmoney_codes_for("sina", "new_not_a_sector") == ()


def test_same_name_siblings_are_visible(mapping: SectorCodeMap) -> None:
    """`银行Ⅱ` 与 `银行` 归一化后同名：映射不是一对一，调用方要能看到兄弟代码。"""
    entry = mapping.entry("BK0475")
    assert entry is not None
    assert "BK1283" in entry.same_name_eastmoney_codes


# ---- 漂移告警


def test_drift_warnings_detect_rename(mapping: SectorCodeMap) -> None:
    current = {item.eastmoney_code: item.eastmoney_name for item in mapping.entries}
    assert mapping.drift_warnings(current) == ()

    renamed = dict(current)
    renamed["BK0475"] = "银行"
    warnings = mapping.drift_warnings(renamed)
    assert len(warnings) == 1
    assert "BK0475" in warnings[0]


def test_drift_warnings_ignore_unknown_codes(mapping: SectorCodeMap) -> None:
    assert mapping.drift_warnings({"BK9999": "不存在"}) == ()


# ---- 纯解析（不读盘）


def test_parse_minimal_payload() -> None:
    parsed = parse_sector_code_map(
        {
            "version": 2,
            "generated_at": "2026-12-02",
            "normalization": "NFKC",
            "coverage": {"mapped_entries": 1},
            "entries": [
                {
                    "eastmoney_code": " bk0475 ",
                    "eastmoney_name": "银行Ⅱ",
                    "kind": "industry",
                    "candidates": [{"source": "ths", "code": "881155", "name": "银行"}],
                    "same_name_eastmoney_codes": [" bk1283 "],
                }
            ],
            "conflicts": [
                {
                    "code": "bk0475",
                    "eastmoney_name": "银行Ⅱ",
                    "source": "xueqiu",
                    "source_name": "白酒概念",
                    "resolution": "按名称映射",
                }
            ],
        }
    )

    assert parsed.version == 2
    assert parsed.coverage == {"mapped_entries": 1}
    entry = parsed.entry("BK0475")
    assert entry is not None
    assert entry.eastmoney_code == "BK0475"
    assert entry.same_name_eastmoney_codes == ("BK1283",)
    assert parsed.conflicts_for("BK0475")[0].source_name == "白酒概念"


def test_parse_empty_payload_defaults() -> None:
    parsed = parse_sector_code_map({"generated_at": "2026-12-02"})

    assert parsed.version == 1
    assert parsed.entries == ()
    assert parsed.conflicts == ()
    assert parsed.coverage == {}


def test_load_is_cached(mapping: SectorCodeMap) -> None:
    assert load_sector_code_map() is mapping
