import httpx
import pytest

from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.shared.kernel.errors import DataUnavailable


async def test_sector_flow_fetches_sixth_page_and_validates_total(monkeypatch):
    calls = []

    async def no_delay(*args):
        pass

    monkeypatch.setattr("app.marketdata.infrastructure.eastmoney.asyncio.sleep", no_delay)
    async with httpx.AsyncClient() as client:
        adapter = EastmoneyAdapter(client, install_edge=False)

        async def fake(url, params, **kwargs):
            page = int(params["pn"])
            calls.append(page)
            return {
                "data": {
                    "total": 562,
                    "diff": [
                        {"f12": f"BK{i:04d}", "f14": f"板块{i}"}
                        for i in range((page - 1) * 100, min(page * 100, 562))
                    ],
                }
            }

        adapter._get_json = fake
        items = await adapter._fetch_sector_flow("concept")
        assert len(items) == 562 and calls == [1, 2, 3, 4, 5, 6]


async def test_sector_flow_refuses_silent_partial_snapshot(monkeypatch):
    async def no_delay(*args):
        pass

    monkeypatch.setattr("app.marketdata.infrastructure.eastmoney.asyncio.sleep", no_delay)
    async with httpx.AsyncClient() as client:
        adapter = EastmoneyAdapter(client, install_edge=False)

        async def fake(url, params, **kwargs):
            return {"data": {"total": 562, "diff": [{"f12": "BK0001", "f14": "板块"}]}}

        adapter._get_json = fake
        with pytest.raises(DataUnavailable, match="1/562"):
            await adapter._fetch_sector_flow("concept")
