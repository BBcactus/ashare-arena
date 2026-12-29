"""迁移 20261284 的存量数据重排边界（对抗评审 F-2 / F-3，增量评审 F-A）。

迁移的重排 SQL 在三种存量数据上会让 `alembic upgrade head` 直接失败（部署阻塞）：

- F-2：旧方案把同 key 第 2 条起改写成 `{key}#dup-{id}`，若同房间已有合法 key
  恰好等于该值（lookalike），建唯一索引 UniqueViolation；
- F-3：`{"dedupe_key": null}` 的重复行经 `jsonb_set(..., to_jsonb(NULL))` 把
  `meta` 整列置 NULL，触发 NOT NULL；
- F-A：索引键是 `meta->>'dedupe_key'` 的文本，数字 / 布尔 / 对象与字符串同文本
  时照样撞车；只重排 JSON 字符串会让 `{"dedupe_key": 5}` 的重复行建索引失败。

修复后重排按 `meta->>'dedupe_key'` 文本分区、摘掉多余行的 key（不产生新 key 值），
过滤条件是 `meta->>'dedupe_key' IS NOT NULL`（JSON null 的 `->>` 是 SQL NULL，
在部分唯一索引里互不冲突，不动它）。这里用真 alembic downgrade → 造数 →
upgrade 实测，而不是把 SQL 抄一份到测试里。

跑法：测试库已迁到 head（`alembic upgrade head`）；用例中途会把最后一个迁移
降回去再升回来，会话级 fixture 兜底保证结束时一定回到 head。
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
BASE_REVISION = "20261283_auction_settlement_id"
HEAD_REVISION = "20261284_room_message_dedupe"
INDEX_NAME = "ux_chat_room_message_dedupe"


def _db_url() -> str:
    return (
        os.environ.get("ARENA_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    ).strip()


def _alembic(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": _db_url()},
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def at_head() -> AsyncIterator[None]:
    """库可用且已迁到 head 才跑；结束时无论用例怎么退出都把链升回 head。"""
    if not _db_url():
        pytest.skip("没有测试库 URL（ARENA_TEST_DATABASE_URL / DATABASE_URL）")
    current = _alembic("current")
    if current.returncode != 0 or HEAD_REVISION not in current.stdout:
        pytest.skip(
            f"测试库未迁移到 {HEAD_REVISION}：{current.stdout.strip()} {current.stderr.strip()}"
        )
    yield
    fixed = _alembic("upgrade", "head")
    assert fixed.returncode == 0, f"收尾 upgrade head 失败：{fixed.stderr}"


def _new_room_id() -> int:
    """消息表对 room_id 无外键：随机大整数即可，避免与真实房间撞车。"""
    return uuid.uuid4().int % (1 << 62)


async def _insert(room_id: int, rows: list[tuple[str, str]]) -> list[int]:
    """按顺序插入 (content, meta_json)，返回自增 id（顺序与入参一致）。"""
    ids: list[int] = []
    async with session_scope() as session:
        for content, meta in rows:
            row_id = await session.scalar(
                text(
                    "insert into chat_room_message (room_id, sender_type, content, meta) "
                    "values (:rid, 'user', :content, cast(:meta as jsonb)) returning id"
                ),
                {"rid": room_id, "content": content, "meta": meta},
            )
            ids.append(int(row_id))
    return ids


async def _keys(room_id: int) -> list[tuple[str, str | None]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select content, meta->>'dedupe_key' from chat_room_message "
                    "where room_id = :rid order by id"
                ),
                {"rid": room_id},
            )
        ).all()
    return [(str(content), key) for content, key in rows]


async def _index_exists() -> bool:
    async with session_scope() as session:
        return (
            await session.scalar(
                text("select to_regclass(:name)"), {"name": INDEX_NAME}
            )
        ) is not None


async def _cleanup(room_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from chat_room_message where room_id = :rid"), {"rid": room_id}
        )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_lookalike_dup_key_does_not_block_upgrade(at_head: None) -> None:
    """F-2：同房间已有合法 key 恰好等于旧方案的 `{key}#dup-{id}` 时，upgrade 仍须成功。"""
    room_id = _new_room_id()
    try:
        downgraded = _alembic("downgrade", BASE_REVISION)
        assert downgraded.returncode == 0, downgraded.stderr
        first, second = await _insert(
            room_id,
            [
                ("dup-1", '{"dedupe_key": "X"}'),
                ("dup-2", '{"dedupe_key": "X"}'),
            ],
        )
        # lookalike 精确等于旧方案会给 dup-2 生成的值（旧代码在这里撞车）
        lookalike = f"X#dup-{second}"
        await _insert(room_id, [("lookalike", f'{{"dedupe_key": "{lookalike}"}}')])

        upgraded = _alembic("upgrade", "head")
        assert upgraded.returncode == 0, (
            f"lookalike key 与重排撞车，upgrade 失败（部署阻塞）：{upgraded.stderr}"
        )
        assert await _index_exists()
        assert await _keys(room_id) == [
            ("dup-1", "X"),
            ("dup-2", None),  # 多余行摘掉 key，不再占去重槽位
            ("lookalike", lookalike),  # 合法存量 key 原样保留
        ]
        assert first < second
    finally:
        await _cleanup(room_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_non_string_duplicate_keys_do_not_block_upgrade(at_head: None) -> None:
    """F-A：数字 / 布尔 / 对象以及「字符串与数字同文本」的重复 key 也会撞唯一索引。

    索引键是 `meta->>'dedupe_key'` 的文本：`5` 与 `"5"` 都是 `'5'`，`true` 与
    `{"a": 1}` 同理。只重排 JSON 字符串时，这些行在建索引时 UniqueViolation、
    upgrade 中止（部署阻塞）。修复后按同一文本分区重排，只留 id 最小的一行。
    """
    room_id = _new_room_id()
    try:
        downgraded = _alembic("downgrade", BASE_REVISION)
        assert downgraded.returncode == 0, downgraded.stderr
        await _insert(
            room_id,
            [
                ("num-1", '{"dedupe_key": 5}'),
                ("num-2", '{"dedupe_key": 5}'),
                ("str-5", '{"dedupe_key": "5"}'),
                ("bool-1", '{"dedupe_key": true}'),
                ("bool-2", '{"dedupe_key": true}'),
                ("obj-1", '{"dedupe_key": {"a": 1}}'),
                ("obj-2", '{"dedupe_key": {"a": 1}}'),
            ],
        )

        upgraded = _alembic("upgrade", "head")
        assert upgraded.returncode == 0, (
            f"非字符串 dedupe_key 重复行让建索引 UniqueViolation，upgrade 失败：{upgraded.stderr}"
        )
        assert await _index_exists()
        # 每种 key 文本只留 id 最小的一行；`5` 与 `"5"` 文本相同，共用同一个槽位
        assert await _keys(room_id) == [
            ("num-1", "5"),
            ("num-2", None),
            ("str-5", None),
            ("bool-1", "true"),
            ("bool-2", None),
            ("obj-1", '{"a": 1}'),
            ("obj-2", None),
        ]
        # 保留下来的是原始 JSON 类型，没有被重排改写（只摘 key，不改值）
        async with session_scope() as session:
            types = (
                await session.execute(
                    text(
                        "select content, jsonb_typeof(meta->'dedupe_key') from chat_room_message "
                        "where room_id = :rid order by id"
                    ),
                    {"rid": room_id},
                )
            ).all()
        assert [(str(content), kind) for content, kind in types] == [
            ("num-1", "number"),
            ("num-2", None),
            ("str-5", None),
            ("bool-1", "boolean"),
            ("bool-2", None),
            ("obj-1", "object"),
            ("obj-2", None),
        ]
    finally:
        await _cleanup(room_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_json_null_dedupe_key_does_not_block_upgrade(at_head: None) -> None:
    """F-3：`{"dedupe_key": null}` 的重复行不能让重排把 meta 置 NULL。"""
    room_id = _new_room_id()
    try:
        downgraded = _alembic("downgrade", BASE_REVISION)
        assert downgraded.returncode == 0, downgraded.stderr
        await _insert(
            room_id,
            [
                ("null-1", '{"dedupe_key": null}'),
                ("null-2", '{"dedupe_key": null}'),
            ],
        )

        upgraded = _alembic("upgrade", "head")
        assert upgraded.returncode == 0, (
            f"JSON null 重复行让重排触发 NOT NULL，upgrade 失败：{upgraded.stderr}"
        )
        assert await _index_exists()
        # 两行都原样保留（JSON null 在部分唯一索引里互不冲突，不需要动）
        assert await _keys(room_id) == [("null-1", None), ("null-2", None)]
        async with session_scope() as session:
            types = (
                await session.execute(
                    text(
                        "select jsonb_typeof(meta->'dedupe_key') from chat_room_message "
                        "where room_id = :rid order by id"
                    ),
                    {"rid": room_id},
                )
            ).scalars().all()
        assert list(types) == ["null", "null"]
    finally:
        await _cleanup(room_id)
