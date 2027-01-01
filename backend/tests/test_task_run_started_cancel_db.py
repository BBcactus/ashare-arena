"""A10-P2：`started()` 已提交行在收尾阶段被取消/抛错后，不得留下无人收口的 running 行。

机制（第 10 轮按源码复核）：`SqlTaskRunRecorder.started()` 在 `async with self._scope()` 内
显式 `await session.commit()` 后走 `return int(row.id)`；而 `session_scope`
（`app/shared/infra/db.py`）在 `yield` 之后**还要** `await session.commit()`，
`except` 只接 `Exception`。取消落在这个收尾 commit（或 close）await 上时：行已提交、
`CancelledError` 不被 recorder 的 `except Exception` 接住、`return` 交不出 id →
台账留一条悬挂 running 行，要等启动/周期 `abandon_running` 才收（进程存活时最长
2h 阈值 + 30min 扫描间隔），期间管理台显示「正在跑」。同一窗口抛**普通异常**
（收尾 commit 失败）同样「行已提交、句柄已丢」。

修法取 (甲) recorder 侧就地收口：run_id 先行落局部，取消/异常分支若行已提交则
best-effort 收成 error 终态；取消语义原样继续传播；收口写自身失败仍由
`abandon_running` 兜底（端口契约同步写进 `TaskRunWriterPort.started` docstring）。

用例（十二轮 G12-1 补齐窗口判别力；全部**真 PG + 真 `SqlTaskRunRecorder`**）：
① 取消落在收尾 await（`task.cancel()` 武装后落在真实悬挂 await 上，等价 `session_scope`
   被取消）→ 当场收成 error；② 真 matcher 全链路：取消照传、`_running` 已清、台账
   无悬挂（仓储壳里 `raise AssertionError`——该用例 started() 必须先炸，走到仓储即
   失败）；③ `__aexit__` 收尾**路径**抛普通异常——异常经 `__aexit__` 打进生成器
   yield 点，走 `except Exception: rollback; raise`，收尾 commit 本身**未执行**
   （原判「= 收尾 commit 失败」过宽，十二轮改准命名与 doc）；④ 收尾 commit
   **自身**失败——对同一 session 的 `commit()` 定点注入（第 1 次=显式 commit 放行、
   第 2 次=收尾 commit 抛普通异常），这才是 ③ 原宣称的窗口，十二轮补真；
   ⑤ 收口写（`_close_started_orphan` 的显式 `await session.commit()`）自身失败 → 按端口契约：
   行暂留 running + 记「收口失败」日志，最终 `abandon_running` 收掉；
   ⑥ 变体 scope 收尾**不** commit（等价 `session_scope` 收尾 commit 兜底不可依赖）→ `_close_started_orphan`
   的显式 commit 是收口落库的唯一路径，注释掉该行 ⑥ 必红（那句 commit 的可证伪性）。
无库环境 skip 仅允许发生在首探 `SELECT` 失败时（十二轮 G12-4：真写入回归成
`SQLAlchemyError` 要记 fail，不许吞成 skip）。
"""
from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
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
    """与 `app.shared.infra.db.session_scope` 同形：yield 之后再 commit。

    那个收尾 commit/close await 就是 A10-P2 取消的真实落点；全局 `session_scope`
    走进程级 engine，真库用例按本模块 engine 复制同形。

    本替身自己的收尾 commit 只是同形装饰，没有断言钉它——十六轮 A16-3 实测：
    注释掉它定向套件仍全绿。被断言钉住的承重落库路径是 recorder
    `_close_started_orphan` 的显式 commit（用例⑥ + 红注入①），与此 scope 无关。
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
    """首次「body 成功 → 收尾」把普通异常打进同形 scope 生成器的 **yield 点**。

    `cm.__aexit__(etype, exc, tb)` 让异常在生成器 yield 点注入，经
    `except Exception: rollback; raise`（`session_scope` 同形的 rollback 分支）传播——到 started()
    的**穿透形态**与收尾 commit 抛错一致，但**收尾 commit 本身没有执行**。
    「收尾 commit 自身失败」窗口由 `_scope_with_commit_fail_after` 定点注入覆盖
    （十二轮 G12-1）。只武装一次。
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
            # 注入形态 = 异常在 yield 点打进生成器，走 except/rollback 再 raise
            # （收尾 commit 未执行；它自身失败的窗口见 `_scope_with_commit_fail_after`）
            if not await cm.__aexit__(type(exc), exc, exc.__traceback__):
                raise exc
        else:
            await cm.__aexit__(None, None, None)

    return scope


class _CommitGateSession:
    """透明代理：同一 session 上第 `allowed` 次以后的 `commit()` 抛普通异常。

    其余方法（add/execute/rollback/…）经 `__getattr__` 原样转发真 session，
    不碰 SQLAlchemy 内部；用来把注入点钉在「第 N 次 commit 调用」上——
    started() 场景里第 1 次 = 显式 commit、第 2 次 = `session_scope` 同形的收尾 commit。
    """

    def __init__(self, session: Any, allowed: int, label: str) -> None:
        self._session = session
        self._allowed = allowed
        self._label = label
        self._commits = 0

    async def commit(self) -> None:
        self._commits += 1
        if self._commits > self._allowed:
            raise RuntimeError(f"{self._label}：第 {self._commits} 次 commit 定点注入失败")
        await self._session.commit()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


def _scope_with_commit_fail_after(allowed: int, label: str):
    """同形 scope（yield 之后再 commit），但本 session 第 >allowed 次 commit 抛普通异常。"""

    @asynccontextmanager
    async def scope():
        async with _maker()() as raw:
            session = _CommitGateSession(raw, allowed, label)
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    return scope


@asynccontextmanager
async def _scope_without_exit_commit():
    """变体 scope（G12-1 诉求 2）：收尾只 close/rollback、**不** commit。

    等价「`session_scope` 的收尾 commit 兜底不可依赖」——recorder 里的显式 commit 成为该
    session 唯一落库路径，注释掉 `_close_started_orphan` 里那句显式 commit，收口用例必红。
    """
    async with _maker()() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


def _scope_calls(*factories):
    """按 recorder 对 scope 的调用次序分发夹具（①started ②收口 ③abandon…），耗尽后沿用末个。"""
    state = {"n": 0}

    @asynccontextmanager
    async def scope():
        factory = factories[min(state["n"], len(factories) - 1)]
        state["n"] += 1
        async with factory() as session:
            yield session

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
    """模块 loop 上跑用例；**只有首探 SELECT 失败才 skip**（十二轮 G12-4）。

    旧形态把整个 run 的 `SQLAlchemyError` 一律转 skip——真写入路径若回归成
    SQLAlchemyError 也会被记成 skip 而不是 fail。改后 body/cleanup 抛出的异常
    原样上抛记 fail，skip 只保留「环境无库」这一种来源。
    """

    async def _probe() -> None:
        async with _db_session() as session:
            await session.execute(select(1))

    async def _run() -> Any:
        try:
            return await body()
        finally:
            await cleanup()

    try:
        _loop().run_until_complete(_probe())
    except (OSError, SQLAlchemyError) as exc:  # 环境无库（CI）→ skip，不许假绿
        pytest.skip(f"真库不可用（首探 SELECT 失败）：{exc}")
    return _loop().run_until_complete(_run())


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


def test_started_aexit_path_error_after_row_persisted_closes_row() -> None:
    """窗口③（十二轮 G12-1 改准）：`__aexit__` 收尾**路径**抛普通异常。

    注入形态 = 异常经 `__aexit__` 打进同形生成器的 yield 点，走
    `except Exception: rollback; raise`——到 started() 的穿透与收尾 commit 抛错
    一致，但那条 commit **未执行**。原用例名/doc 宣称「收尾 commit 失败」，过宽
    （十轮红→绿③口径同），十二轮订正：本用例只守「路径普通异常」，
    「收尾 commit 自身失败」由下一条定点注入用例覆盖。started() 返回 None 的
    同时必须当场收口，不留给 2h 兜底。
    """
    name = f"{PREFIX}a10p2exc"

    async def body():
        recorder = SqlTaskRunRecorder(
            scope=_raise_at_first_exit(lambda: RuntimeError("收尾路径抛错")),
        )
        run_id = await recorder.started(name, trigger=TRIGGER_MANUAL, started_at=now_cn())
        return run_id, await _rows_for(name)

    run_id, rows = _scenario(body, lambda: _cleanup(name))
    print("A10P2_EXC_ROWS_AFTER", rows)
    assert run_id is None  # 调用方拿不到句柄——按 None 语义处理，行由 recorder 自己收
    statuses = [status for status, _error in rows]
    assert statuses == ["error"], f"残留无人收口的 running 行：{rows}"
    assert rows[0][1]  # 收口原因必须落进 error 列，不能悄悄改写


def test_started_exit_commit_itself_fails_after_row_persisted_closes_row() -> None:
    """窗口④（十二轮 G12-1 补真）：**收尾 commit 自身**失败——同 session 第 1 次
    commit（插入后显式）成功放行、第 2 次（`session_scope` 同形收尾 commit）抛普通异常。

    这是窗口③用例十轮起宣称却从未真正测到的形态：行已在前一个 commit 落库、
    句柄交不出，started() 返回 None 且当场收口，不留悬挂给 2h 兜底。
    """
    name = f"{PREFIX}a10p2exitfail"

    async def body():
        recorder = SqlTaskRunRecorder(
            scope=_scope_calls(
                _scope_with_commit_fail_after(1, "收尾 commit"),
                _scope_like_session_scope,  # 收口走正常 scope，验证 commit 放行时能收
            )
        )
        run_id = await recorder.started(name, trigger=TRIGGER_MANUAL, started_at=now_cn())
        return run_id, await _rows_for(name)

    run_id, rows = _scenario(body, lambda: _cleanup(name))
    print("A12P2_EXITCOMMIT_ROWS", rows)
    assert run_id is None
    statuses = [status for status, _error in rows]
    assert statuses == ["error"], f"收尾 commit 自身失败也必须当场收口：{rows}"
    assert "收尾报错" in (rows[0][1] or "")


def test_close_commit_failure_defers_to_abandon_running(caplog) -> None:
    """窗口⑤（十二轮 G12-1）：取消后进收口、`_close_started_orphan` 的显式 commit
    **定点抛普通异常**——按端口契约：行暂留 running、记「收口失败」日志，
    最终由 `abandon_running` 收掉；取消语义不受影响。"""
    name = f"{PREFIX}a10p2closefail"
    caplog.set_level(logging.ERROR)

    async def body():
        recorder = SqlTaskRunRecorder(
            scope=_scope_calls(
                _cancel_at_first_exit(),  # ① started 收尾被取消 → 进收口
                _scope_with_commit_fail_after(0, "收口 commit"),  # ② 收口显式 commit 必炸
                _scope_like_session_scope,  # ③ abandon_running 正常落库
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await recorder.started(name, trigger=TRIGGER_MANUAL, started_at=now_cn())
        dangling = await _rows_for(name)
        done = await recorder.abandon_running(
            finished_at=now_cn(), older_than=timedelta(0)
        )
        return dangling, done, await _rows_for(name)

    dangling, done, rows = _scenario(body, lambda: _cleanup(name))
    print("A12P2_DANGLING", dangling, "AFTER_ABANDON", rows, "N=", done)
    assert [s for s, _ in dangling] == ["running"], (
        f"收口写失败不得由别处悄悄改写，行应暂留 running 等兜底：{dangling}"
    )
    assert any("收口失败" in rec.getMessage() for rec in caplog.records), (
        "收口写失败必须记「收口失败」日志（排障者按此找兜底路径）"
    )
    assert done >= 1, f"abandon_running 应回收该悬挂行：n={done}"
    assert [s for s, _ in rows] == ["error"], f"兜底后行应终态：{rows}"


def test_close_without_exit_commit_persists_via_explicit_commit() -> None:
    """窗口⑥（十二轮 G12-1 诉求 2，收口显式 commit 的判别力）：变体 scope 收尾**不** commit
    （等价 `session_scope` 的收尾 commit 兜底不可依赖）——收口只能靠 `_close_started_orphan` 的显式
    commit。注释掉那句显式 commit 本用例必红：更新停在未提交事务里，session 关闭即回滚，
    行留 running。
    """
    name = f"{PREFIX}a10p2noexit"

    async def body():
        recorder = SqlTaskRunRecorder(
            scope=_scope_calls(_cancel_at_first_exit(), _scope_without_exit_commit)
        )
        with pytest.raises(asyncio.CancelledError):
            await recorder.started(name, trigger=TRIGGER_MANUAL, started_at=now_cn())
        return await _rows_for(name)

    rows = _scenario(body, lambda: _cleanup(name))
    print("A12P2_NOEXIT_ROWS", rows)
    assert [s for s, _ in rows] == ["error"], (
        f"收口依赖 `_close_started_orphan` 的显式 commit；丢了它这里就会留 running 行：{rows}"
    )


@asynccontextmanager
async def _never_reached_repo_scope():
    raise AssertionError("取消应落在 started() 收尾，不该推进到撮合仓储")
    yield None  # pragma: no cover
