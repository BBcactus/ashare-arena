"""测试共享夹具：直接打真实 app（不起端口），需要真库的用例自动 skip。

为什么用 `ASGITransport`：序列化契约只有走完「路由 → 用例 → payload → JSONResponse」
才看得出错。2026-11 的 `/market/candidates` 白屏就是 Numeric 落成字符串、前端按
number 声明——单测 payload 字典发现不了，必须看最终 JSON。

DB 不可用时 `pytest.skip`（CI 无库也能跑其余单测）；本机有库时必须真跑，
见 `docs/standards/api-contract.md` §4。
"""
from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

# 整个测试会话共用一个事件循环 + 一份容器：`app.shared.infra.db` 的全局 async
# engine 把连接池绑在创建它的事件循环上，换 loop 会报 "Event loop is closed" /
# "attached to a different loop"。用 session 级循环，多个模块的用例才能共用真库。
# 使用本夹具的用例需标 `@pytest.mark.asyncio(loop_scope="session")`。
LOOP_SCOPE = "session"


@pytest_asyncio.fixture(scope="session", loop_scope=LOOP_SCOPE)
async def api_client() -> AsyncIterator[AsyncClient]:
    from app.core.config import settings
    from app.main import app
    from app.marketdata.infrastructure.container import MarketDataContainer
    from app.shared.infra.db import session_scope
    from app.trading.infrastructure.container import TradingContainer

    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"序列化契约需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    # lifespan 里做的事（见 app/main.py）按测试需要装配最小子集：
    # 行情容器 + 交易容器；不启动调度器/matcher 后台任务。
    marketdata = MarketDataContainer(settings)
    await marketdata.start()
    app.state.marketdata = marketdata
    app.state.trading = TradingContainer.build(
        settings, marketdata, matcher_task_enabled=False
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await marketdata.stop()
