"""板块闸门的真库链路（item 370）：`capital_account.allowed_boards` → `AccountRules` → 判据。

为什么必须真库：板块判据本身是纯函数（`tests/test_account_rule_gate.py` 已覆盖），
但「账户规则怎么从库里读出来」只有真库能验——`allowed_boards` 是 `text[]`，缺省靠迁移里的
`server_default '{main}'` 给，历史行由迁移回填。列名/类型/默认值一旦漂移，`_account_rules`
会把账户读成「全板块放行」或「连主板都拒」，而假仓储永远读不出这种静默失效。

这里建临时账户（不碰种子数据），用真 `SqlTradingRepository` 读回 `AccountRules`，
再喂给 `check_account_rules`——`place_order` 里调的就是这一个函数。用完即删。
"""
from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import NamedTuple

import pytest
from sqlalchemy import text

from app.shared.infra.db import session_scope
from app.shared.kernel.trading_rules import Board, Side
from app.trading.domain.account_rules import CODE_BOARD, check_account_rules
from app.trading.infrastructure.sql_repository import SqlTradingRepository

pytestmark = pytest.mark.asyncio(loop_scope="session")

#: 建账户时写进 `allowed_boards` 的字面量。固定常量拼 SQL，不接受外部输入。
_BOARDS_SQL: dict[str, str | None] = {
    "default": None,  # 不写列：验迁移的 server_default
    "main_gem": "ARRAY['main', 'gem']::text[]",
    "none": "ARRAY[]::text[]",
}


class BoardFixture(NamedTuple):
    account_id: uuid.UUID
    repo: SqlTradingRepository


@asynccontextmanager
async def _temp_account(boards: str) -> AsyncIterator[BoardFixture]:
    """建一个只用于本用例的账户，读回时走真仓储，结束时删干净。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from capital_account limit 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"板块闸门真库用例需要真库：{exc}")

    columns = "principal_id, name, cash"
    values = ":pid, :name, 100000.00"
    fragment = _BOARDS_SQL[boards]
    if fragment is not None:
        columns += ", allowed_boards"
        values += f", {fragment}"

    async with session_scope() as session:
        account_id = (
            await session.execute(
                text(f"insert into capital_account ({columns}) values ({values}) returning id"),
                {"pid": uuid.uuid4(), "name": f"item370-board-{uuid.uuid4().hex[:8]}"},
            )
        ).scalar_one()
        await session.commit()
        try:
            yield BoardFixture(account_id=account_id, repo=SqlTradingRepository(session))
        finally:
            await session.execute(
                text("delete from capital_account where id = :aid"), {"aid": account_id}
            )
            await session.commit()


async def _rules(fx: BoardFixture):
    account = await fx.repo.get_account(fx.account_id)
    assert account is not None
    return account.rules


def _assert_board_rejected(rules, code: str, *, board: Board, message: str) -> None:
    violation = check_account_rules(rules, side=Side.BUY, code=code, playbook=None)
    assert violation is not None
    assert violation.code == CODE_BOARD
    assert message in violation.message
    assert violation.detail["board"] == board.value
    assert set(violation.detail["allowed_boards"]) == {b.value for b in rules.allowed_boards}


async def test_default_column_reads_back_fail_closed_to_main():
    """没写 `allowed_boards` 的账户（迁移前形态）：只放行主板，创业板买入被拒。

    这是 owner 要的那条链路：账户里只开了主板，agent 委托创业板时由服务端拒单，
    不靠提示词自觉。
    """
    async with _temp_account("default") as fx:
        rules = await _rules(fx)
        assert rules.allowed_boards == frozenset({Board.MAIN})

        _assert_board_rejected(rules, "300750", board=Board.GEM, message="创业板（gem）")
        # 主板照常放行；卖出永远放行（否则收紧规则会把持仓锁成裸仓）
        assert check_account_rules(rules, side=Side.BUY, code="600000", playbook=None) is None
        assert check_account_rules(rules, side=Side.SELL, code="300750", playbook=None) is None


async def test_opened_board_passes_gem_buy():
    async with _temp_account("main_gem") as fx:
        rules = await _rules(fx)
        assert rules.allowed_boards == frozenset({Board.MAIN, Board.GEM})
        assert check_account_rules(rules, side=Side.BUY, code="300750", playbook=None) is None


async def test_empty_array_means_no_board_at_all():
    """显式空数组 = 一个板块都不许买，不是「没配、回落主板」。"""
    async with _temp_account("none") as fx:
        rules = await _rules(fx)
        assert rules.allowed_boards == frozenset()

        _assert_board_rejected(rules, "600000", board=Board.MAIN, message="未开通任何板块")
