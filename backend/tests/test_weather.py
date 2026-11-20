"""首页天气卡：只放第二层信息，不能复述涨停家数/炸板率/最高板。"""
from decimal import Decimal

from app.marketdata.domain.sentiment import _clock, _minutes, build_weather


def test_weather_cells_are_second_layer_metrics():
    zt = [
        {
            "code": "600001",
            "board_count": 3,
            "seal_amount": "120000000",
            "first_limit_time": "2026-11-19T09:35:00+08:00",
            "turnover_pct": "0.05",
        },
        {
            "code": "600002",
            "board_count": 1,
            "seal_amount": "80000000",
            "first_limit_time": "10:20:00",
            "turnover_pct": "0.11",
        },
    ]
    zb = [{"code": "600003", "change_pct": "0.0325"}]
    cells = build_weather(zt_stocks=zt, zb_stocks=zb, prev_red_rate=Decimal("0.5"))
    labels = [cell.label for cell in cells]
    assert labels == ["连板厚度", "平均封单", "首封中位", "涨停均换手", "炸板均涨幅", "昨涨停红盘率"]
    by_key = {cell.key: cell for cell in cells}
    assert by_key["lianban"].value == "1/2 只"
    assert by_key["seal_amount"].value == "1.00 亿"
    assert by_key["first_seal"].value == "09:35"
    assert by_key["turnover"].value == "8.0%"
    assert by_key["zb_gain"].value == "+3.25%"
    assert by_key["red_rate"].value == "50.0%"


def test_weather_without_data_degrades_to_dash():
    cells = build_weather()
    assert all(cell.value == "—" for cell in cells)
    assert all(cell.state == "mid" for cell in cells)


def test_seal_time_parsing_variants():
    assert _minutes("2026-11-18T09:25:00+08:00") == 9 * 60 + 25
    assert _minutes("93500") == 9 * 60 + 35
    assert _minutes("14:07") == 14 * 60 + 7
    assert _minutes(None) is None
    assert _clock(9 * 60 + 57) == "09:57"
