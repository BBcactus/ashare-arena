"""TTLCache 单测：per-key 锁 + 无锁快读（singleflight 语义）。"""
from __future__ import annotations

import asyncio
import time

import pytest

from app.shared.infra.cache import TTLCache


async def test_different_keys_do_not_block_each_other():
    cache = TTLCache()
    b_done_at: list[float] = []

    async def slow_a():
        await asyncio.sleep(0.3)
        return "A"

    async def fast_b():
        b_done_at.append(time.monotonic())
        return "B"

    started = time.monotonic()
    await asyncio.gather(
        cache.get_or_set("a", 60, slow_a),
        cache.get_or_set("b", 60, fast_b),
    )

    # B 不应被 A 的慢 factory 阻塞：B 在 A 完成之前就应返回
    assert b_done_at and b_done_at[0] - started < 0.25
    # Windows 上 asyncio.sleep(0.3) 可能提前 1~3ms 返回，给足容差
    assert time.monotonic() - started >= 0.28  # A 仍在 0.3s 后完成


async def test_same_key_singleflight_calls_factory_once():
    cache = TTLCache()
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return "value"

    results = await asyncio.gather(
        *[cache.get_or_set("k", 60, factory) for _ in range(10)]
    )

    assert calls == 1
    assert results == ["value"] * 10


async def test_factory_exception_not_cached_and_lock_released():
    cache = TTLCache()
    fail_calls = 0

    async def failing():
        nonlocal fail_calls
        fail_calls += 1
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await cache.get_or_set("k", 60, failing)
    assert fail_calls == 1
    assert len(cache) == 0

    async def ok():
        return "fresh"

    assert await cache.get_or_set("k", 60, ok) == "fresh"
    assert len(cache) == 1


async def test_expired_entry_is_popped_on_get():
    state = {"t": 1000.0}
    cache = TTLCache(clock=lambda: state["t"])
    await cache.set("k", "v", 10)
    assert await cache.get("k") == "v"

    state["t"] += 11
    assert await cache.get("k") is None
    assert len(cache) == 0


async def test_fast_read_hit_does_not_call_factory():
    cache = TTLCache()

    async def first():
        return "old"

    assert await cache.get_or_set("k", 60, first) == "old"

    async def should_not_run():
        raise AssertionError("factory 不应被调用")

    assert await cache.get_or_set("k", 60, should_not_run) == "old"
