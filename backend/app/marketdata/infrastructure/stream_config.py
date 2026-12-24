"""Settings → M3 流信号/订阅领域配置（唯一装配点，避免各处散读 env）。"""
from __future__ import annotations

from decimal import Decimal

from app.core.config import Settings
from app.marketdata.domain.quote_stream_signals import StreamSignalConfig
from app.marketdata.domain.quote_stream_subscription import (
    STREAM_SUBSCRIPTION_HARD_MAX_CODES,
    STREAM_SUBSCRIPTION_MAX_CODES_PER_REQUEST,
    StreamSubscriptionLimits,
)


def build_stream_signal_config(settings: Settings) -> StreamSignalConfig:
    return StreamSignalConfig(
        enabled=bool(settings.quote_stream_signals_enabled),
        ret_30s_threshold=Decimal(str(settings.quote_stream_signal_ret_30s)),
        ret_60s_threshold=Decimal(str(settings.quote_stream_signal_ret_60s)),
        window_return_threshold=Decimal(str(settings.quote_stream_signal_window_return)),
        volume_surge_min_ratio=Decimal(str(settings.quote_stream_signal_volume_surge_ratio)),
        book_imbalance_threshold=Decimal(str(settings.quote_stream_signal_book_imbalance)),
        spread_bps_threshold=Decimal(str(settings.quote_stream_signal_spread_bps)),
        volume_window_seconds=int(settings.quote_stream_signal_volume_window_seconds),
        window_seconds=int(settings.quote_stream_signal_window_seconds),
        cooldown_seconds=int(settings.quote_stream_signal_cooldown_seconds),
        stale_after_seconds=float(settings.quote_stream_signal_stale_seconds),
    )


def build_subscription_limits(settings: Settings) -> StreamSubscriptionLimits:
    minimum = int(settings.quote_stream_subscribe_min_ttl_seconds)
    maximum = max(minimum, int(settings.quote_stream_subscribe_max_ttl_seconds))
    default = min(max(int(settings.quote_stream_subscribe_default_ttl_seconds), minimum), maximum)
    max_codes = min(
        max(1, int(settings.quote_stream_subscribe_max_codes)),
        STREAM_SUBSCRIPTION_HARD_MAX_CODES,
        STREAM_SUBSCRIPTION_MAX_CODES_PER_REQUEST,
    )
    return StreamSubscriptionLimits(
        default_ttl_seconds=default,
        min_ttl_seconds=minimum,
        max_ttl_seconds=maximum,
        max_codes_per_agent=max_codes,
    )


__all__ = ["build_stream_signal_config", "build_subscription_limits"]
