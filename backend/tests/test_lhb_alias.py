"""别名派生与种子覆盖：机械规则 + lhb_seed.json 自洽性。"""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.marketdata.application.lhb_alias import alias_candidates, derive_seat_alias
from app.marketdata.infrastructure.lhb_seed import load_lhb_seed

AUTO_SOURCE = "auto:seat_name"


class TestDeriveSeatAlias:
    @pytest.mark.parametrize(
        ("seat_name", "expected"),
        [
            (
                "国信证券股份有限公司浙江互联网分公司",
                "国信浙江互联网分",
            ),
            (
                "中信证券股份有限公司上海分公司",
                "中信上海分",
            ),
            (
                "东方财富证券股份有限公司昌都两江大道证券营业部",
                "东方财富昌都两江大道",
            ),
            (
                "高盛（中国）证券有限责任公司上海浦东新区世纪大道证券营业部",
                "高盛上海浦东新区世纪大道",
            ),
            (
                "国泰海通证券股份有限公司上海自贸试验区第二分公司",
                "国泰海通上海自贸试验区第二分",
            ),
            (
                " 招商证券股份有限公司深圳益田路免税商务大厦证券营业部 ",
                "招商深圳益田路免税商务大厦",
            ),
            ("中国银河证券股份有限公司北京学院南路证券营业部", "中国银河北京学院南路"),
            # 不是营业部全名 / 只剩券商名：宁缺勿造
            ("某某科技有限公司", None),
            ("中信证券股份有限公司", None),
            (None, None),
            ("", None),
        ],
    )
    def test_rules(self, seat_name: str | None, expected: str | None) -> None:
        assert derive_seat_alias(seat_name) == expected


class TestAliasCandidates:
    def _rows(self) -> list[dict]:
        return [
            {"seat_code": "A", "seat_name": "国信证券股份有限公司浙江分公司", "n_events": 10},
            {"seat_code": "B", "seat_name": "中信证券股份有限公司上海分公司", "n_events": 9},
            {"seat_code": "C", "seat_name": "国新证券股份有限公司北京分公司", "n_events": 8},
            {"seat_code": "D", "seat_name": "平安证券股份有限公司浙江分公司", "n_events": 7},
        ]

    def test_head_is_applied_before_mapping_filter(self) -> None:
        # A 已映射；head=3 先截 A/B/C，再过滤掉 A，所以 D（未映射但排第 4）不应进来。
        candidates = alias_candidates(
            self._rows(), existing_codes={"A"}, head=3
        )
        assert [candidate.seat_code for candidate in candidates] == ["B", "C"]

    def test_sorted_by_activity_then_amount(self) -> None:
        rows = [
            {"seat_code": "S1", "seat_name": "中信证券股份有限公司北京分公司", "n_events": 5, "buy_amt": Decimal(100)},
            {"seat_code": "S2", "seat_name": "中信证券股份有限公司上海分公司", "n_events": 5, "buy_amt": Decimal(200)},
            {"seat_code": "S3", "seat_name": "中信证券股份有限公司深圳分公司", "n_events": 6, "buy_amt": None},
        ]
        candidates = alias_candidates(rows, existing_codes=set(), head=10)
        assert [candidate.seat_code for candidate in candidates] == ["S3", "S2", "S1"]

    def test_unparseable_rows_are_skipped(self) -> None:
        rows = [
            {"seat_code": "X", "seat_name": "机构专用", "n_events": 9},
            {"seat_code": "Y", "seat_name": "中信证券股份有限公司上海分公司", "n_events": 1},
        ]
        candidates = alias_candidates(rows, existing_codes=set(), head=10)
        assert [candidate.seat_code for candidate in candidates] == ["Y"]


class TestSeedAutoAliases:
    def test_counts_match_and_auto_rows_are_consistent(self) -> None:
        data = load_lhb_seed()
        tables = data["tables"]
        assert data["counts"] == {name: len(rows) for name, rows in tables.items()}

        auto_aliases = [
            row for row in tables["lhb_seat_alias"] if row["source"] == AUTO_SOURCE
        ]
        assert len(auto_aliases) >= 60
        auto_codes = {row["seat_code"] for row in auto_aliases}
        auto_members = [
            row for row in tables["lhb_alias_seat"] if row["seat_code"] in auto_codes
        ]
        assert {row["seat_code"] for row in auto_members} == auto_codes
        pairs = {(row["alias"], row["seat_code"]) for row in auto_members}
        assert {(row["alias"], row["seat_code"]) for row in auto_aliases} == pairs

        for row in auto_aliases:
            assert row["confidence"] == "0.3000"
            assert row["note"], "自动派生别名必须带待确认说明"
            assert row["style"] is None

        # 自动别名只做展示兜底，不能生成画像（curated 画像表保持 93 个）
        profiles = tables["lhb_alias_profile"]
        assert all(row.get("source") != AUTO_SOURCE for row in profiles)
        assert not ({row["alias"] for row in auto_aliases} & {row["alias"] for row in profiles})
