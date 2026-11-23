"""事件循环异常过滤器：只吞 Proactor 远端 reset，其余原样交回。"""

from __future__ import annotations

import logging

from app.shared.net.loop_errors import install_loop_exception_handler, is_proactor_reset


class _ProactorBasePipeTransport:
    """只为构造与 Windows 一致的 qualname。"""

    def _call_connection_lost(self, exc: BaseException) -> None:
        pass


def _handle() -> object:
    class _Handle:
        _callback = _ProactorBasePipeTransport._call_connection_lost

    return _Handle()


class _Loop:
    """假 loop：记录最终落到 default handler 的上下文。"""

    def __init__(self, previous=None) -> None:
        self.previous = previous
        self.handler = None
        self.default_calls: list[dict] = []

    def get_exception_handler(self):
        return self.handler if self.handler is not None else self.previous

    def set_exception_handler(self, handler):
        self.handler = handler

    def default_exception_handler(self, context: dict) -> None:
        self.default_calls.append(context)


def _context(exc: BaseException, *, proactor: bool) -> dict:
    return {
        "message": "Exception in callback",
        "exception": exc,
        "handle": _handle() if proactor else object(),
    }


def test_proactor_connection_reset_is_downgraded(caplog):
    loop = _Loop()
    install_loop_exception_handler(loop)
    context = _context(
        ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接"), proactor=True
    )

    with caplog.at_level(logging.DEBUG, logger="app.shared.net.loop_errors"):
        loop.handler(loop, context)

    assert loop.default_calls == [], "远端 reset 不应再走默认 handler（ERROR 栈）"
    assert any(
        record.levelno == logging.DEBUG for record in caplog.records
    ), "至少应留一条 debug 记录，便于排查"
    assert all(record.levelno < logging.ERROR for record in caplog.records)


def test_other_exception_still_goes_to_default_handler():
    loop = _Loop()
    install_loop_exception_handler(loop)
    context = _context(ValueError("boom"), proactor=True)

    loop.handler(loop, context)

    assert loop.default_calls == [context]


def test_connection_reset_in_other_callback_still_goes_to_default_handler():
    loop = _Loop()
    install_loop_exception_handler(loop)
    context = _context(ConnectionResetError(10054, "reset"), proactor=False)

    loop.handler(loop, context)

    assert loop.default_calls == [context]


def test_previous_handler_is_preserved():
    previous_calls: list[dict] = []

    def _previous(loop, context):
        previous_calls.append(context)

    loop = _Loop(previous=_previous)
    install_loop_exception_handler(loop)
    context = _context(RuntimeError("other"), proactor=True)

    loop.handler(loop, context)

    assert previous_calls == [context]


def test_predicate_requires_both_exception_and_callback():
    assert is_proactor_reset(
        _context(ConnectionResetError(10054, "reset"), proactor=True)
    )
    assert not is_proactor_reset(
        _context(ConnectionResetError(10054, "reset"), proactor=False)
    )
    assert not is_proactor_reset(_context(ValueError("x"), proactor=True))
