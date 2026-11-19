from decimal import Decimal

from app.marketdata.application.lhb_view import enrich_lhb_rows


def _row(**kw):
    base = {
        "code": "600000",
        "name": "浦发银行",
        "net_buy": "1000",
        "buy_inst": "600",
        "sell_inst": "100",
        "accum_amount": "10000",
        "seats_buy": [
            {"name": "机构专用", "side": "buy", "buy": "600", "sell": "0", "net": "600", "seat_type": "inst", "seat_code": "I1"},
            {"name": "深股通专用", "side": "buy", "buy": "300", "sell": "0", "net": "300", "seat_type": "north", "seat_code": "N1"},
            {"name": "某游资", "side": "buy", "buy": "500", "sell": "0", "net": "500", "seat_type": "normal", "seat_code": "A1"},
        ],
        "seats_sell": [
            {"name": "某券商", "side": "sell", "buy": "0", "sell": "200", "net": "-200", "seat_type": "normal", "seat_code": "S1"},
        ],
    }
    base.update(kw)
    return base


def test_enrich_splits_net_by_seat_type():
    [row] = enrich_lhb_rows([_row()], aliases={"A1": "章盟主"}, active={"A1"})
    assert row["inst_net"] == str(Decimal(500))
    assert row["north_net"] == str(Decimal(300))
    assert row["active_net"] == str(Decimal(500))
    # 普通 = 1000 - 500 - 300 - 500 = -300（残差含未进前五的席位）
    assert row["normal_net"] == str(Decimal(-300))
    assert row["net_ratio"] == "0.1000"
    assert row["top_buy"]["seat_code"] == "I1"
    assert row["top_sell"]["seat_code"] == "S1"
    assert row["seats_buy"][2]["alias"] == "章盟主"
    assert row["seats_buy"][0]["alias"] is None


def test_enrich_leaves_ratio_empty_without_amount():
    [row] = enrich_lhb_rows([_row(accum_amount="0")])
    assert row["net_ratio"] is None


def test_enrich_handles_missing_seats():
    [row] = enrich_lhb_rows([_row(seats_buy=[], seats_sell=[], buy_inst="0", sell_inst="0")])
    assert row["north_net"] == "0"
    assert row["top_buy"] is None
    assert row["net_ratio"] == "0.1000"
