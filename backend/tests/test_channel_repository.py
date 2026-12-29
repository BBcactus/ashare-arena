"""`SqlChannelRepository` 的 target_id 比较口径：文本列必须绑定 `str()`。

2026-12 事故排查：飞书出站每 4 个请求挂 1 个（`POST /api/v1/turns/*/events` 后
派生投递行时）。`outbound_binding` 拿 UUID 对象直接比 `channel_binding.target_id`
（TEXT 列），asyncpg 侧报 `operator does not exist: text = uuid`；`notification_binding`
早就是 `str(user_id)`，两条路口径不一致。

为什么既有用例没抓到：`test_notification_binding_query_requires_user_notify_and_enabled`
只断言了编译出来的 SQL 文本，而 `literal_binds` 把 UUID 渲染成同样的 `'xxx'`
字符串——SQL 文本一样，绑定参数却是 UUID 对象，到 asyncpg 才炸。这里改断言
**绑定参数的类型**：`Text` 列上必须绑 `str`，UUID 对象不许进参数表。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from app.notification.infrastructure.channel_repository import SqlChannelRepository
from app.notification.infrastructure.models import ChannelBindingRow

OWNER = UUID("11111111-1111-4111-8111-111111111111")
TARGET = UUID("22222222-2222-4222-8222-222222222222")


class _EmptyResult:
    def scalar_one_or_none(self) -> None:
        return None


class _RecordingSession:
    """只记录 SQL、不连库；用来断言 WHERE 的绑定参数，而不只是 SQL 文本。"""

    def __init__(self, row: Any = None) -> None:
        self.statements: list[Any] = []
        self._row = row

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        if self._row is None:
            return _EmptyResult()
        return _OneResult(self._row)


class _OneResult:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


def _binding_row() -> ChannelBindingRow:
    return ChannelBindingRow(
        id=7,
        owner_user_id=OWNER,
        channel="feishu",
        external_type="user",
        external_id="ou_test",
        target_kind="agent",
        target_id=str(TARGET),
        direction="outbound",
        reply_mode="mirror",
        notify=True,
        enabled=True,
        metadata_={},
    )


def _assert_target_bound_as_text(statement: Any) -> None:
    """`target_id` 的绑定参数必须是文本；UUID 对象会让 asyncpg 直接报错。"""
    compiled = statement.compile(dialect=postgresql.dialect())
    values = list(compiled.params.values())
    assert str(TARGET) in values
    assert TARGET not in values, "UUID 对象被直接绑到 TEXT 列（asyncpg: text = uuid）"
    literal_sql = str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert f"channel_binding.target_id = '{TARGET}'" in literal_sql


@pytest.mark.asyncio
async def test_outbound_binding_binds_text_target_id_as_str() -> None:
    """按 agent 目标查出站绑定时，UUID 入参要 `str()` 成文本再比 TEXT 列。"""
    session = _RecordingSession()
    binding = await SqlChannelRepository(session).outbound_binding(  # type: ignore[arg-type]
        channel="feishu", target_kind="agent", target_id=TARGET
    )

    assert binding is None
    _assert_target_bound_as_text(session.statements[0])


@pytest.mark.asyncio
async def test_outbound_binding_hits_row_stored_as_uuid_string() -> None:
    """文本列里存的就是 `str(uuid)`：UUID 对象查询要能命中这一行（不是空返回）。"""
    session = _RecordingSession(_binding_row())
    binding = await SqlChannelRepository(session).outbound_binding(  # type: ignore[arg-type]
        channel="feishu", target_kind="agent", target_id=TARGET
    )

    assert binding is not None
    assert binding.target_id == str(TARGET)
    _assert_target_bound_as_text(session.statements[0])


@pytest.mark.asyncio
async def test_notification_binding_binds_text_target_id_as_str() -> None:
    """通知绑定同口径（这条本来就是对的，用例钉住不许回退）。"""
    session = _RecordingSession(_binding_row())
    binding = await SqlChannelRepository(session).notification_binding(  # type: ignore[arg-type]
        channel="feishu", user_id=TARGET
    )

    assert binding is not None
    _assert_target_bound_as_text(session.statements[0])
