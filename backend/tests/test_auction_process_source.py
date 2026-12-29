"""S2 竞价过程源端口：新浪/腾讯解析回放（不联网）+ 单位 + 目录优先序。

回放来源：`tests/fixtures/auction_probe_20261210/`，2026-12-10 09:18–09:25 用
`backend/scripts/probe_auction_process.py` 录制。那批 JSON 是探针**解析后**的结果
（原始 GBK 响应没落盘），探针也没保存 6/7 两个下标，所以这里按设计稿
这里按设计稿 §2.2 的字段表把 JSON 还原成 raw 行再喂给解析器：**数值全部来自
录制数据，字段位置按文档重建**。其中 6/7 两个下标探针没存，按实测结论（窗口内
`6 == 7 == 买一价 == 卖一价`）用 JSON 的 `bid1_price`/`ask1_price` 回填——这条
等价关系本身就是本片要验证的实测结论。名称字段在探针 JSON 里是 GBK 乱码，回放时用
代码占位（解析器不读名称）。

对拍口径（report.csv 同源）：窗口内新浪 `price`(3)=0、`volume`(8)=0，虚拟匹配价在
6=7=买一价，量在 10（股）；腾讯 `price`(3) 就是匹配价，量在 10（手，×100）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.marketdata.domain.source_catalog import (
    capability_spec,
    effective_priority,
    sources_for,
)
from app.marketdata.infrastructure import probe
from app.marketdata.infrastructure.sina_auction_process import (
    SinaAuctionProcessAdapter,
    parse_auction_process_line,
)
from app.marketdata.infrastructure.sina_minute import sina_symbol
from app.marketdata.infrastructure.tencent import tencent_symbol
from app.marketdata.infrastructure.tencent_auction_process import (
    TencentAuctionProcessAdapter,
)
from app.marketdata.infrastructure.tencent_auction_process import (
    parse_auction_process_line as parse_tencent_auction_process_line,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures" / "auction_probe_20261210"
# 09:18（窗口早段）/ 09:22（收敛中）/ 09:24（临定盘）/ 09:25:00（定盘瞬间）/ 定盘后
FRAMES = ("091800", "092200", "092400", "092503", "092506")
CODES = ("600000", "000001", "688981")
SINA_REFERER = "https://finance.sina.com.cn/"
TENCENT_REFERER = "https://gu.qq.com/"


def _rows(source: str, ts: str) -> list[dict[str, str]]:
    return json.loads((FIXTURES / f"{ts}_{source}.json").read_text(encoding="utf-8"))


def _row(source: str, ts: str, code: str) -> dict[str, str]:
    return next(row for row in _rows(source, ts) if row["code"] == code)


def _captured_at(ts: str) -> datetime:
    """`092503` → 09:25:03：捕获时刻取探针落盘那一秒（本地时区）。"""
    return datetime(2026, 12, 10, int(ts[0:2]), int(ts[2:4]), int(ts[4:6]), tzinfo=CN_TZ)


def _sina_line(row: dict[str, str], *, name: str | None = None) -> str:
    parts = ["0.000"] * 33
    parts[0] = name or row["code"]  # 名称占位（探针 JSON 里是 GBK 乱码）
    parts[1] = row["open"]
    parts[2] = row["prev_close"]
    parts[3] = row["price"]
    parts[8] = row["volume"]
    parts[9] = row["amount"]
    # 窗口内 6/7 恒等于买一价/卖一价（实测结论），探针没存这两个下标，按此回填
    parts[6] = row["bid1_price"]
    parts[7] = row["ask1_price"]
    parts[10] = row["bid1_vol"]
    parts[11] = row["bid1_price"]
    parts[20] = row["ask1_vol"]
    parts[21] = row["ask1_price"]
    parts[30] = row["src_date"]
    parts[31] = row["src_time"]
    parts[32] = row["status"]
    return f'var hq_str_{sina_symbol(row["code"])}="{",".join(parts)}";'


def _tencent_line(row: dict[str, str]) -> str:
    parts = ["0"] * 40
    parts[0] = "1"
    parts[1] = row["code"]
    parts[2] = row["code"]
    parts[3] = row["price"]
    parts[4] = row["prev_close"]
    parts[5] = row["open"]
    parts[6] = row["volume"]
    parts[9] = row["bid1_price"]
    parts[10] = row["bid1_vol"]
    parts[19] = row["ask1_price"]
    parts[20] = row["ask1_vol"]
    parts[30] = row["src_ts"]
    return f'v_{tencent_symbol(row["code"])}="{"~".join(parts)}";'


def _parse_sina(row: dict[str, str], ts: str):
    parsed = parse_auction_process_line(_sina_line(row), captured_at=_captured_at(ts))
    assert parsed is not None
    return parsed[1]


def _parse_tencent(row: dict[str, str], ts: str):
    parsed = parse_tencent_auction_process_line(_tencent_line(row), captured_at=_captured_at(ts))
    assert parsed is not None
    return parsed[1]


def _expected_source_ts(row: dict[str, str]) -> datetime:
    raw = row.get("src_ts") or f"{row['src_date']} {row['src_time']}"
    return datetime.strptime(
        raw, "%Y%m%d%H%M%S" if len(raw) == 14 else "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=CN_TZ)


@pytest.mark.parametrize("ts", FRAMES)
@pytest.mark.parametrize("code", CODES)
def test_sina_replay_matches_recorded_frame(ts: str, code: str) -> None:
    row = _row("sina", ts, code)
    frame = _parse_sina(row, ts)
    price = Decimal(row["price"])
    if price > 0:  # 09:25 定盘后：现价 = 开盘价 = 最终竞价成交价，量是竞价成交量
        assert frame.match_price == price
        assert frame.match_volume == int(row["volume"])
    else:  # 窗口内：6/7 是虚拟匹配价，量在买一量（股）
        assert frame.match_price == Decimal(row["bid1_price"])
        assert frame.match_volume == int(row["bid1_vol"])
    assert frame.bid1_price == Decimal(row["bid1_price"])
    assert frame.bid1_volume == int(row["bid1_vol"])
    assert frame.ask1_price == Decimal(row["ask1_price"])
    assert frame.ask1_volume == int(row["ask1_vol"])
    assert frame.prev_close == Decimal(row["prev_close"])
    assert frame.source == "sina"
    assert frame.source_ts == _expected_source_ts(row)
    assert frame.trade_date.isoformat() == "2026-12-10"
    # 新浪不给匹配额；两侧相等推不出未匹配量，一律 None，不估算
    assert frame.match_amount is None
    assert frame.unmatched_volume is None
    assert frame.unmatched_side is None


@pytest.mark.parametrize("ts", FRAMES)
@pytest.mark.parametrize("code", CODES)
def test_tencent_replay_matches_recorded_frame(ts: str, code: str) -> None:
    row = _row("tencent", ts, code)
    frame = _parse_tencent(row, ts)
    assert frame.match_price == Decimal(row["price"])
    settled = Decimal(row["open"]) > 0
    # 定盘前 [6] 是全天量（窗口内 0），匹配量在买一量；定盘后 [6] 才是竞价成交量（手）
    lots = int(row["volume"]) if settled else int(row["bid1_vol"])
    assert frame.match_volume == lots * 100
    assert frame.bid1_price == Decimal(row["bid1_price"])
    assert frame.bid1_volume == int(row["bid1_vol"]) * 100
    assert frame.ask1_price == Decimal(row["ask1_price"])
    assert frame.ask1_volume == int(row["ask1_vol"]) * 100
    assert frame.prev_close == Decimal(row["prev_close"])
    assert frame.source == "tencent"
    assert frame.source_ts == _expected_source_ts(row)


def test_sina_volume_is_shares_and_tencent_is_lots() -> None:
    """同一帧两源对拍：新浪 100000 股 vs 腾讯 1000 手 → 折股后相等。

    新浪若也 ×100 会得 1000 万股；腾讯若不折股会停在 1000——两个方向都要守住。
    """
    sina_row = _row("sina", "092200", "600000")
    tencent_row = _row("tencent", "092200", "600000")
    sina = _parse_sina(sina_row, "092200")
    tencent = _parse_tencent(tencent_row, "092200")
    lots = int(tencent_row["bid1_vol"])
    assert lots == 1000
    assert int(sina_row["bid1_vol"]) == 100_000  # 新浪原始就是股
    assert sina.match_volume == 100_000
    assert tencent.match_volume == lots * 100 == 100_000
    assert sina.match_volume != 100_000 * 100  # 新浪不再 ×100
    assert tencent.match_volume != lots  # 腾讯不再×100 就错 100 倍


def test_two_sources_agree_on_settled_open_price() -> None:
    """09:25 定盘后两源开盘价/竞价量一致（600000 10.34 / 748700 股，000001 12.05 / 1048400 股）。"""
    for code, price, volume in (
        ("600000", Decimal("10.34"), 748_700),
        ("000001", Decimal("12.05"), 1_048_400),
    ):
        sina = _parse_sina(_row("sina", "092506", code), "092506")
        tencent = _parse_tencent(_row("tencent", "092506", code), "092506")
        assert sina.match_price == tencent.match_price == price
        assert sina.match_volume == tencent.match_volume == volume
    # 定盘后买一/卖一回到真实盘口，不再是虚拟匹配价的对
    settled = _parse_sina(_row("sina", "092506", "600000"), "092506")
    assert settled.bid1_price == Decimal("10.32")
    assert settled.ask1_price == Decimal("10.34")


def test_source_timestamp_advances_frame_by_frame() -> None:
    for source, parse in (("sina", _parse_sina), ("tencent", _parse_tencent)):
        stamps = [parse(_row(source, ts, "600000"), ts).source_ts for ts in FRAMES]
        assert all(stamp is not None for stamp in stamps), source
        assert stamps == sorted(stamps), source
        assert stamps[0] < stamps[-1], source
        assert stamps[-1] - stamps[0] >= timedelta(minutes=6), source


def test_sina_zero_price_is_not_a_match_price() -> None:
    """现价/成交量在窗口内恒 0：不能当匹配价 0 写库，匹配量也不能拿全天量顶。"""
    row = _row("sina", "092200", "600000")
    frame = _parse_sina(row, "092200")
    assert frame.match_price == Decimal("10.22")
    assert frame.match_price != Decimal(0)
    assert frame.match_volume == 100_000  # 不是 parts[8]（当天累计成交量为 0）


def test_sina_unequal_bid_ask_yields_no_match_price() -> None:
    """窗口外 6/7 是买一/卖一：不相等就不是虚拟匹配价，match_price 必须留空。"""
    row = _row("sina", "092506", "600000")
    parts = ["0.000"] * 33
    parts[0] = "600000"
    parts[2] = row["prev_close"]
    parts[3] = "0.000"  # 现价缺省（模拟未定盘）
    parts[6] = "10.320"
    parts[7] = "10.340"
    parts[10] = "541000"
    parts[11] = "10.320"
    parts[20] = "28000"
    parts[21] = "10.340"
    parts[30] = "2026-12-10"
    parts[31] = "09:24:57"
    parts[32] = "00"
    parsed = parse_auction_process_line(
        f'var hq_str_sh600000="{",".join(parts)}";',
        captured_at=_captured_at("092457"),
    )
    assert parsed is not None
    frame = parsed[1]
    assert frame.match_price is None
    assert frame.match_volume is None
    assert frame.bid1_price == Decimal("10.32")
    assert frame.ask1_price == Decimal("10.34")


def test_sina_frame_without_any_book_is_skipped() -> None:
    """窗口外的静默段（全 0）不写一帧全 NULL。"""
    parts = ["0.000"] * 33
    parts[0] = "600000"
    parts[30] = "2026-12-10"
    parts[31] = "09:10:00"
    parts[32] = "00"
    assert (
        parse_auction_process_line(
            f'var hq_str_sh600000="{",".join(parts)}";',
            captured_at=_captured_at("091000"),
        )
        is None
    )


def _mock_client(transport: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, base_url="https://example.invalid")


async def test_sina_adapter_batches_gbk_and_sets_referer() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        symbols = request.url.path.rsplit("list=", 1)[-1].split(",")
        codes = [symbol[-6:] for symbol in symbols]
        lines = [
            _sina_line({**_default_sina_row(), "code": code}, name="浦发银行") for code in codes
        ]
        return httpx.Response(200, content="\n".join(lines).encode("gbk"))

    codes = [f"60{i:04d}" for i in range(130)]
    async with _mock_client(httpx.MockTransport(handler)) as client:
        frames = await SinaAuctionProcessAdapter(client, batch_size=120).fetch_auction_process(
            codes
        )
    assert len(requests) == 2  # 120 + 10
    assert len(frames) == 130
    assert "finance.sina.com.cn" in requests[0].headers["referer"]
    assert frames[0].match_price == Decimal("10.23")


async def test_tencent_adapter_batches_and_sets_referer() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        symbols = request.url.path.split("q=", 1)[-1].split(",")
        codes = [symbol[-6:] for symbol in symbols]
        body = "".join(_tencent_line({**_default_tencent_row(), "code": code}) for code in codes)
        return httpx.Response(200, content=body.encode("gbk"))

    codes = [f"60{i:04d}" for i in range(60)]
    async with _mock_client(httpx.MockTransport(handler)) as client:
        frames = await TencentAuctionProcessAdapter(client, batch_size=50).fetch_auction_process(
            codes
        )
    assert len(requests) == 2  # 50 + 10
    assert len(frames) == 60
    assert "gu.qq.com" in requests[0].headers["referer"]
    assert frames[0].match_price == Decimal("10.23")
    assert frames[0].match_volume == 37_600  # 376 手


async def test_empty_response_raises_data_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"")

    transport = httpx.MockTransport(handler)
    async with _mock_client(transport) as client:
        with pytest.raises(DataUnavailable):
            await SinaAuctionProcessAdapter(client).fetch_auction_process(["600000"])
        with pytest.raises(DataUnavailable):
            await TencentAuctionProcessAdapter(client).fetch_auction_process(["600000"])


def test_catalog_prefers_sina_and_wires_new_adapters() -> None:
    capability = DataCapability.AUCTION_PROCESS
    assert sources_for(capability) == ["sina", "tencent"]
    assert effective_priority("sina", capability) == 10
    assert effective_priority("tencent", capability) == 20
    # 能力级 adapter 覆盖源级：sina 默认适配器（板块/分时用）不是竞价过程实现
    assert capability_spec("sina", capability).adapter == (
        "app.marketdata.infrastructure.sina_auction_process:SinaAuctionProcessAdapter"
    )
    assert capability_spec("tencent", capability).adapter == (
        "app.marketdata.infrastructure.tencent_auction_process:TencentAuctionProcessAdapter"
    )
    # 探活没注册 handler 会让该能力恒假失败
    assert probe.probe_supports(capability)


def _default_sina_row() -> dict[str, str]:
    return {
        "code": "600000",
        "price": "0.000",
        "prev_close": "10.320",
        "open": "0.000",
        "volume": "0",
        "amount": "0.000",
        "bid1_price": "10.230",
        "bid1_vol": "37600",
        "ask1_price": "10.230",
        "ask1_vol": "37600",
        "src_date": "2026-12-10",
        "src_time": "09:17:54",
        "status": "00",
    }


def _default_tencent_row() -> dict[str, str]:
    return {
        "code": "600000",
        "price": "10.23",
        "prev_close": "10.32",
        "open": "0.00",
        "volume": "0",
        "bid1_price": "10.23",
        "bid1_vol": "376",
        "ask1_price": "10.23",
        "ask1_vol": "376",
        "src_ts": "20261210091754",
    }
