"""拒单分层单测（`docs/risk-control.md` §一/§二 的逐条对照）。"""
from __future__ import annotations

from app.trading.domain.rejections import RejectionScope, scope_of


def test_exchange_rules_are_market_scope() -> None:
    """申报单位 / 价格笼子：交易所写死的规矩，agent 改不了。"""
    assert scope_of("risk.bad_qty") is RejectionScope.MARKET
    assert scope_of("risk.price_out_of_cage") is RejectionScope.MARKET


def test_broker_checks_are_broker_scope() -> None:
    """资金/持仓可用、账户归属、行情新鲜度：券商不接。"""
    for code in (
        "risk.bad_side",
        "account.not_found",
        "stock.not_found",
        "quote.missing",
        "quote.stale",
        "risk.insufficient_cash",
        "risk.insufficient_position",
    ):
        assert scope_of(code) is RejectionScope.BROKER, code


def test_mandate_and_breaker_are_platform_scope() -> None:
    """mandate 越权、熔断、held 会话：平台不授权。"""
    for code in (
        "risk.mandate.position",
        "risk.mandate.gross",
        "risk.mandate.daily_loss",
        "risk.mandate.trades",
        "risk.mandate.equity_unpriced",
        "risk.mandate.equity_invalid",
        "risk.mandate.forbidden",
        "risk.breaker.daily_loss",
        "risk.held_session_forbidden",
        "risk.held_auction_forbidden",
        "risk.held_order_quota_exceeded",
    ):
        assert scope_of(code) is RejectionScope.PLATFORM, code


def test_unknown_code_falls_back_to_broker() -> None:
    """未知码按「市场不接」说，别把规则问题误报成 agent 越权。"""
    assert scope_of(None) is RejectionScope.BROKER
    assert scope_of("") is RejectionScope.BROKER
    assert scope_of("something.new") is RejectionScope.BROKER
