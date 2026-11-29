"""token 预算默认值与存量修正脚本（item 110）。

要守住的口径：
1. 新建 agent 的默认 token 上限是 **1 亿/日**，不是 800k；唤醒上限仍是 100 次
   （2026-11-23 诊断显示单 agent 单日最高 84 次，没有撞线，不盲改）。
2. `scripts.bump_wake_budget` 默认 dry-run：只读、能重复跑、不写库。
3. `--apply` 只改**正好等于旧默认 800_000** 的行；缺键（= 不设上限）和 owner
   单独调过的其它值都不碰。
4. 幂等：第二次 apply 匹配 0 行。
5. 只替换 `max_tokens_per_day` 一个键，其它预算键原样保留。

SQL 级验证用真库（没有库时 skip）：脚本的 `UPDATE` 用了 `jsonb_set`，sqlite
测不了。为避免写脏开发库，用例把 `session.commit` 换成 no-op，最后整体 rollback——
验证的是同一条 SQL，但不真正提交。
"""
from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import text

from app.identity.application.agents import DEFAULT_BUDGET
from app.shared.infra.db import get_session_factory
from scripts.bump_wake_budget import (
    NEW_DEFAULT_TOKENS,
    OLD_DEFAULT_TOKENS,
    bump_budget,
    merge_budget,
)
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
_SENTINELS = tuple(agent_uuid(i) for i in (900_001, 900_002, 900_003))


def test_default_token_budget_is_100m() -> None:
    assert DEFAULT_BUDGET["max_tokens_per_day"] == 100_000_000
    assert DEFAULT_BUDGET["max_wakes_per_day"] == 100
    assert NEW_DEFAULT_TOKENS == 100_000_000
    assert OLD_DEFAULT_TOKENS == 800_000


def test_merge_budget_only_replaces_token_cap() -> None:
    old = {"max_wakes_per_day": 40, "max_tokens_per_day": 800_000, "quiet_hours": [23, 8]}
    assert merge_budget(old, 100_000_000) == {
        "max_wakes_per_day": 40,
        "max_tokens_per_day": 100_000_000,
        "quiet_hours": [23, 8],
    }


async def _seed(session) -> None:
    await session.execute(
        text(
            """
            INSERT INTO wake_policy (agent_id, "on", "where", priority, budget)
            VALUES
              (:a, '[]'::jsonb, '{}'::jsonb, 2,
               '{"max_wakes_per_day": 7, "max_tokens_per_day": 777000, "quiet_hours": [1, 2]}'::jsonb),
              (:b, '[]'::jsonb, '{}'::jsonb, 2,
               '{"max_wakes_per_day": 100, "max_tokens_per_day": 50000}'::jsonb),
              (:c, '[]'::jsonb, '{}'::jsonb, 2,
               '{"max_wakes_per_day": 100}'::jsonb)
            """
        ),
        {"a": _SENTINELS[0], "b": _SENTINELS[1], "c": _SENTINELS[2]},
    )
    await session.flush()


async def _budget(session, agent_id: UUID) -> dict:
    row = (
        await session.execute(
            text("SELECT budget FROM wake_policy WHERE agent_id = :a"), {"a": agent_id}
        )
    ).scalar_one()
    return dict(row)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_bump_dry_run_then_apply_is_idempotent() -> None:
    try:
        session = get_session_factory()()
        await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都表示本机无库
        pytest.skip(f"预算改写需要真库（backend/.env 的 DATABASE_URL）：{exc}")

    try:
        await _seed(session)

        # dry-run：只读盘点，库里的值一个不变
        dry = await bump_budget(session, from_value=777_000, apply=False)
        assert dry.scanned == 1
        assert dry.updated == 0
        assert dry.rows[0].agent_id == _SENTINELS[0]
        assert (await _budget(session, _SENTINELS[0]))["max_tokens_per_day"] == 777_000

        # apply：只改 800k 那行；其它键保留
        committed: list[int] = []

        async def _noop_commit() -> None:
            committed.append(1)

        original_commit = session.commit
        session.commit = _noop_commit  # type: ignore[method-assign]
        try:
            first = await bump_budget(session, from_value=777_000, apply=True)
            assert first.updated == 1
            assert committed == [1]
            budget = await _budget(session, _SENTINELS[0])
            assert budget["max_tokens_per_day"] == 100_000_000
            assert budget["max_wakes_per_day"] == 7
            assert budget["quiet_hours"] == [1, 2]

            # 幂等：再跑一次匹配 0 行、不写库
            second = await bump_budget(session, from_value=777_000, apply=True)
            assert second.scanned == 0
            assert second.updated == 0
            assert committed == [1]  # 第二次没 commit
        finally:
            session.commit = original_commit  # type: ignore[method-assign]

        # 自定义值与缺键都不动
        assert (await _budget(session, _SENTINELS[1]))["max_tokens_per_day"] == 50_000
        assert "max_tokens_per_day" not in await _budget(session, _SENTINELS[2])
    finally:
        await session.rollback()
        await session.close()


def test_rejects_non_increasing_target() -> None:
    import asyncio

    class _Noop:
        async def execute(self, *args, **kwargs):  # pragma: no cover - 不该被调用
            raise AssertionError("参数校验应先于查询")

    with pytest.raises(ValueError, match="必须大于"):
        asyncio.run(bump_budget(_Noop(), from_value=100, to_value=100))  # type: ignore[arg-type]
