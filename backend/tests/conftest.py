"""测试共享夹具：直接打真实 app（不起端口），需要真库的用例自动 skip。

为什么用 `ASGITransport`：序列化契约只有走完「路由 → 用例 → payload → JSONResponse」
才看得出错。2026-11 的 `/market/candidates` 白屏就是 Numeric 落成字符串、前端按
number 声明——单测 payload 字典发现不了，必须看最终 JSON。

DB 不可用时 `pytest.skip`（CI 无库也能跑其余单测）；本机有库时必须真跑，
见 `docs/standards/api-contract.md` §4。

**CI 空库**：CI 的 `postgres` 服务 `alembic upgrade head` 后一行行情数据都没有，
但「连得上库」不等于「有数据」——上面那段只挡连不上。一批契约用例断言的是
「真库里有某几个交易日的行情」，空库下必然红，而它们又不是代码 bug。
用 `ARENA_TEST_ALLOW_EMPTY_DB=1`（只在 CI 里设）打开「允许空库」开关：探测到
`securities` / `kline_daily` 一行都没有时，把标了 `@pytest.mark.env_data` 的用例
skip 掉。本机不设该变量 → 行为不变（缺数据就是失败，不许悄悄跳过）。
"""
from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

# 测试一律按显式 dev 环境跑（item 92 P2-3）：`APP_ENV` 没有默认 dev，未设置时启动
# 校验 fail-closed；`settings` 单例在首次 import 时读环境变量，所以必须在这之前设。
# 只有显式 dev 才跳过非 dev 启动闸门；CI 若显式用 `APP_ENV=test`，需同时设
# `ALLOW_INSECURE_DEV_DEFAULTS=true`（本仓 CI 不设 APP_ENV，走这里的默认 dev）。
os.environ.setdefault("APP_ENV", "dev")
# 现有大量用例按「dev 匿名兜底」写（本机开发路径，不带凭证直连读写接口）；安全整改 A
# 把兜底改成显式 opt-in 且默认关闭，所以测试会话在这里显式打开——生产/共享实例默认
# 仍是关闭。专门验证「flag 关闭 → 匿名拒绝」的用例用 monkeypatch 把 settings 置 False。
os.environ.setdefault("DEV_ANONYMOUS_FALLBACK", "true")

# 整个测试会话共用一个事件循环 + 一份容器：`app.shared.infra.db` 的全局 async
# engine 把连接池绑在创建它的事件循环上，换 loop 会报 "Event loop is closed" /
# "attached to a different loop"。用 session 级循环，多个模块的用例才能共用真库。
# 使用本夹具需标 `@pytest.mark.asyncio(loop_scope="session")`。
LOOP_SCOPE = "session"

#: 环境变量名：值 `1` 表示「允许空库」（只在 CI 设，本机默认不设）。
ALLOW_EMPTY_DB_ENV = "ARENA_TEST_ALLOW_EMPTY_DB"
#: 标记名：依赖真库行情数据的契约用例；空库时被 skip。
ENV_DATA_MARKER = "env_data"
#: 测试库 URL（推荐）：设了就把 `settings.database_url` 指过去，绝不用生产库。
TEST_DB_ENV = "ARENA_TEST_DATABASE_URL"
#: 显式允许对生产库跑测试（只读自检时用；默认禁止）。
ALLOW_PROD_DB_ENV = "ARENA_TEST_ALLOW_PROD_DB"
#: 生产库名：测试会写 oms_order / oms_trade / oms_ledger / oms_position，
#: 连到它就必须显式放行。2026-12-08 那次误成交就是栽在这里。
PROD_DB_NAME = "ashare_arena"


def _db_name(url: str) -> str:
    tail = url.rsplit("/", 1)[-1]
    return tail.split("?", 1)[0].strip()


def _guard_against_prod_db() -> None:
    """导入期定音：要么用测试库，要么显式放行生产库，否则整个会话退出。

    必须在导入 `app.shared.infra.db` 之前改 `settings.database_url`——
    engine 是懒创建的，改完 settings 再建就连到测试库。
    """
    from app.core.config import settings

    test_url = os.environ.get(TEST_DB_ENV, "").strip()
    if test_url:
        settings.database_url = test_url
        # 有的用例自己 Settings() 重新实例化（pydantic 会重读 env），
        # 只改单例挡不住它；env 也一起改。
        os.environ["DATABASE_URL"] = test_url
        return
    name = _db_name(settings.database_url)
    if name != PROD_DB_NAME:
        return
    if (
        os.environ.get(ALLOW_PROD_DB_ENV, "").strip() == "1"
        or os.environ.get(ALLOW_EMPTY_DB_ENV, "").strip() == "1"
        or os.environ.get("CI", "").strip()
    ):
        return
    pytest.exit(
        "拒绝对生产库跑测试：测试会写 oms_order/oms_trade/oms_ledger/oms_position。\n"
        f"  推荐：export {TEST_DB_ENV}=postgresql+asyncpg://ashare:...@127.0.0.1:5432/ashare_arena_test\n"
        "        （建库：createdb ashare_arena_test && alembic upgrade head）\n"
        f"  只读自检确需生产库：export {ALLOW_PROD_DB_ENV}=1",
        returncode=3,
    )


_guard_against_prod_db()

@pytest.fixture(autouse=True)
def _hermetic_acp_detection(monkeypatch):
    """测试不摸真机：ACP adapter 探测默认「本机没装」。

    listener 的默认 transport 是 `auto`（探测到 adapter 就走 ACP）。装了
    `claude-agent-acp` 的开发机上，这会让一批单测真的去 spawn adapter——慢、卡、
    还可能读用户的登录态。这里把探测的输入面（约定目录 + PATH 查找）钉成空，
    需要 ACP 的用例自己 override（见 tests/test_listener.py 的 auto 用例）。
    """
    from app.agent.listener.acp import detect

    monkeypatch.setattr(detect, "ACP_HOME_DIR", detect.Path("/nonexistent/arena-runs/acp"))
    real_which = detect.shutil.which

    def which(name: str, *args, **kwargs):
        if name in detect.ACP_CLI_NAMES.values():
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(detect.shutil, "which", which)


_EMPTY_DB_SKIP_REASON = (
    f"CI 空库（{ALLOW_EMPTY_DB_ENV}=1，securities / kline_daily 无行）："
    "真库数据契约在本机回补后跑"
)


def _db_is_empty() -> bool | None:
    """探测真库有没有行情数据。

    返回 `True` = 连上了但一行没有；`False` = 有数据；`None` = 探不到
    （连不上 / 表不存在）。只有明确 `True` 才 skip——探不到时保持旧行为
    （真正缺库由 `api_client` 夹具的 skip 兜底），不把「探测失败」当「空库」。
    """
    import asyncio

    async def _probe() -> int:
        import asyncpg

        from app.core.config import settings

        dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
        conn = await asyncpg.connect(dsn)
        try:
            return int(
                await conn.fetchval(
                    "select (select count(*) from securities)"
                    " + (select count(*) from kline_daily)"
                )
                or 0
            )
        finally:
            await conn.close()

    try:
        return asyncio.run(_probe()) == 0
    except Exception:  # noqa: BLE001 - 探测失败不是「空库」，交回旧行为
        return None


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """CI 空库时，只 skip 标了 `env_data` 的用例（不无差别 skip 所有 api_client 用例）。"""
    # 用测试库时天然是空库（只跑过 alembic），与 CI 同口径：env_data 用例 skip。
    if os.environ.get(ALLOW_EMPTY_DB_ENV) != "1" and not os.environ.get(TEST_DB_ENV):
        return
    if _db_is_empty() is not True:
        return
    skip = pytest.mark.skip(reason=_EMPTY_DB_SKIP_REASON)
    for item in items:
        if item.get_closest_marker(ENV_DATA_MARKER) is not None:
            item.add_marker(skip)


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
