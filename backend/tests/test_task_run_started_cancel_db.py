"""A10-P2：`started()` 已提交行在收尾阶段被取消/抛错后，不得留下无人收口的 running 行。

机制（第 10 轮按源码复核）：`SqlTaskRunRecorder.started()` 在 `async with self._scope()` 内
显式 `await session.commit()` 后走 `return int(row.id)`；而 `session_scope`
（`app/shared/infra/db.py:78-87`）在 `yield` 之后**还要** `await session.commit()`，
`except` 只接 `Exception`。取消落在这个收尾 commit（或 close）await 上时：行已提交、
`CancelledError` 不被 recorder 的 `except Exception` 接住、`return` 交不出 id →
台账留一条悬挂 running 行，要等启动/周期 `abandon_running` 才收（进程存活时最长
2h 阈值 + 30min 扫描间隔），期间管理台显示「正在跑」。同一窗口抛**普通异常**
（收尾 commit 失败）同样「行已提交、句柄已丢」。

修法取 (甲) recorder 侧就地收口：run_id 先行落局部，取消/异常分支若行已提交则
best-effort 收成 error 终态；取消语义原样继续传播；收口写自身失败仍由
`abandon_running` 兜底（端口契约同步写进 `TaskRunWriterPort.started` docstring）。

用例全部**真 PG + 真 `SqlTaskRunRecorder`**：取消注入落在收尾阶段的真实悬挂
await 上（等价 db.py:84 被取消），只用例壳的仓储是空壳——该用例里 started()
必须先炸，走到仓储即失败。无库环境 CI 跳过（不许假绿）。
"""
from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings, settings
from app.shared.kernel.task_run import MATCHER_TASK_NAME, TRIGGER_MANUAL
from app.shared.kernel.time import CN_TZ, now_cn
from app.system.infrastructure.models import TaskRunRow
from app.system.infrastructure.task_run_repository import SqlTaskRunRecorder
from app.trading.application.matching import OrderMatcher

PREFIX = "a2f10-0c02-"
_AFTER_HOURS = datetime(2026, 11, 19, 20, 0, tzinfo=CN_TZ)

# ---------------------------------------------------------------------------
# harness：本模块自建 engine/loop（同 test_task_run_orphans 的纪律：全局 engine
# 的池绑在别人的 loop 上，全量跑会炸），无库环境 skip。
# ---------------------------------------------------------------------------

_LOOP: asyncio.AbstractEventLoop | None = None
_ENGINE: Any = None


def _loop() -> asyncio.AbstractEventLoop:
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_LOOP)
    return _LOOP


def _engine() -> Any:
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = create_async_engine(str(settings.database_url))
    return _ENGINE


def _maker() -> async_sessionmaker:
    return async_sessionmaker(_engine(), expire_on_commit=False)


@asynccontextmanager
async def _db_session():
    async with _maker()() as session:
        yield session


@asynccontextmanager
async def _scope_like_session_scope():
    """与 `app.shared.infra.db.session_scope`（db.py:78-87）同形：yield 之后再 commit。

    那个收尾 commit/close await 就是 A10-P2 取消的真实落点；全局 `session_scope`
    走进程级 engine，真库用例按本模块 engine 复制同形。
    """
    async with _maker()() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def _cancel_at_first_exit():
    """首次「body 成功 → 收尾」注入真取消的 scope。

    `task.cancel()` 武装后立刻落在一个真实悬挂 await（sleep(0)）上——与
    CancelledError 打进 `session_scope.__aexit__` 的收尾 commit 同形；取消送达后
    标志即消耗，finally 里照常驱动内层收尾（对应真 scope 的 close 兜底），
    异常从收尾路径向外传播。只武装一次：recorder 自己的收口写要能干净落库。
    """
    armed = {"pending": True}

    @asynccontextmanager
    async def scope():
        cm = _scope_like_session_scope()
        session = await cm.__aenter__()
        try:
            yield session
        except BaseException:
            await cm.__aexit__(*sys.exc_info())
            raise
        if armed["pending"]:
            armed["pending"] = False
            asyncio.current_task().cancel()
            try:
                await asyncio.sleep(0)
            finally:
                await cm.__aexit__(None, None, None)
        else:
            await cm.__aexit__(None, None, None)

    return scope


def _raise_at_first_exit(exc_factory):
    """首次「body 成功 → 收尾」把普通异常打回同形 scope 生成器的收尾 commit 路径。

    `cm.__aexit__(etype, exc, tb)` 让异常在生成器 yield 点注入，经
    `except Exception: rollback; raise`（db.py:85-87 同形分支）传播——
    与收尾 commit 自身抛 OperationalError 的穿透形态一致。只武装一次。
    """
    armed = {"pending": True}

    @asynccontextmanager
    async def scope():
        cm = _scope_like_session_scope()
        session = await cm.__aenter__()
        try:
            yield session
        except BaseException:
            await cm.__aexit__(*sys.exc_info())
            raise
        if armed["pending"]:
            armed["pending"] = False
            exc = exc_factory()
            # 手工驱动的 __aexit__ 只返回「是否抑制」，异常要自己重抛——
            # 重抛形态 = db.py:84 收尾 commit 抛错经 except/rollback 再 raise
            if not await cm.__aexit__(type(exc), exc, exc.__traceback__):
                raise exc
        else:
            await cm.__aexit__(None, None, None)

    return scope


async def _rows_for(name: str, *, since: datetime | None = None):
    stmt = select(TaskRunRow.status, TaskRunRow.error).where(TaskRunRow.task_name == name)
    if since is not None:
        stmt = stmt.where(TaskRunRow.started_at >= since)
    async with _db_session() as session:
        rows = (await session.execute(stmt)).all()
    return [(status, error) for status, error in rows]


async def _cleanup(name: str | None = None, *, since: datetime | None = None) -> None:
    async with _db_session() as session:
        await session.execute(
            delete(TaskRunRow).where(TaskRunRow.task_name.like(f"{PREFIX}%"))
        )
        if name is not None:
            stmt = delete(TaskRunRow).where(TaskRunRow.task_name == name)
            if since is not None:
                stmt = stmt.where(TaskRunRow.started_at >= since)
            await session.execute(stmt)
        await session.commit()


def _scenario(body, cleanup) -> Any:
    async def _run() -> Any:
        try:
            return await body()
        finally:
            await cleanup()

    try:
        return _loop().run_until_complete(_run())
    except (OSError, SQLAlchemyError) as exc:  # 无库环境（CI）跳过，不许假绿
        pytest.skip(f"真库不可用：{exc}")


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_started_cancelled_after_commit_closes_row_immediately() -> None:
    """断言(3) recorder 侧：取消落在收尾 await，已提交的行当场收成 error，不留悬挂。"""
    name = f"{PREFIX}a10p2cancel"

    async def body():
        recorder = SqlTaskRunRecorder(scope=_cancel_at_first_exit())
        # 断言(1)：取消必须继续向上传播，recorder 不得吞
        with pytest.raises(asyncio.CancelledError):
            await recorder.started(name, trigger=TRIGGER_MANUAL, started_at=now_cn())
        return await _rows_for(name)

    rows = _scenario(body, lambda: _cleanup(name))
    print("A10P2_ROWS_AFTER", rows)
    statuses = [status for status, _error in rows]
    assert statuses == ["error"], f"残留无人收口的 running 行：{rows}"
    assert "取消" in (rows[0][1] or "")


def test_run_once_started_exit_cancel_clears_bit_and_closes_row() -> None:
    """断言(1)(2)(3) 全链路：真 matcher + 真 recorder + 真库——started() 收尾被取消后
    取消照传、`_running` 已清、台账无悬挂 running 行。"""
    before = now_cn()

    async def body():
        matcher = OrderMatcher(
            repo_scope=_never_reached_repo_scope,
            market=object(),
            settings=Settings(),
            history=SqlTaskRunRecorder(scope=_cancel_at_first_exit()),
        )
        with pytest.raises(asyncio.CancelledError):
            await matcher.run_once(now=_AFTER_HOURS)
        assert matcher._running is False  # 断言(2)：内存运行位仍被清
        return await _rows_for(MATCHER_TASK_NAME, since=before)

    async def cleanup():
        await _cleanup(MATCHER_TASK_NAME, since=before)

    rows = _scenario(body, cleanup)
    print("A10P2_RUN_ONCE_ROWS", rows)
    assert len(rows) == 1, f"应恰有一条 matcher 台账行：{rows}"
    assert rows[0][0] == "error", f"残留无人收口的 running 行：{rows}"


def test_started_exit_commit_error_after_row_persisted_closes_row() -> None:
    """扩面：同一收尾窗口抛**普通异常**（收尾 commit 失败）也是「行已提交、句柄已丢」，
    started() 返回 None 的同时必须把行当场收口，不留给 2h 兜底。"""
    name = f"{PREFIX}a10p2exc"

    async def body():
        recorder = SqlTaskRunRecorder(
            scope=_raise_at_first_exit(lambda: RuntimeError("收尾 commit 炸")),
        )
        run_id = await recorder.started(name, trigger=TRIGGER_MANUAL, started_at=now_cn())
        return run_id, await _rows_for(name)

    run_id, rows = _scenario(body, lambda: _cleanup(name))
    print("A10P2_EXC_ROWS_AFTER", rows)
    assert run_id is None  # 调用方拿不到句柄——按 None 语义处理，行由 recorder 自己收
    statuses = [status for status, _error in rows]
    assert statuses == ["error"], f"残留无人收口的 running 行：{rows}"
    assert rows[0][1]  # 收口原因必须落进 error 列，不能悄悄改写


@asynccontextmanager
async def _never_reached_repo_scope():
    raise AssertionError("取消应落在 started() 收尾，不该推进到撮合仓储")
    yield None  # pragma: no cover
