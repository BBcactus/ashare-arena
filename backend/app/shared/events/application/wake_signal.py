"""入队即唤醒：进程内「有新唤醒落队」信号（`docs/agent-wake-flow.md` §6）。

发布事件（HTTP 请求里）与 SSE 长连接（`/agent/events/stream`）在**同一个进程**里，
所以人类消息一落队就能立刻叫醒正在等的心跳循环，不用等满一个 `SSE_TICK_SECONDS`。
listener 侧仍然靠 SSE 推来的 `event: wake` 置本地 `_wake_signal`（`daemon.py`），
本模块只是把「发布 → 心跳」这一段从「最多 2 秒」压到「下一次事件循环调度」。

为什么不用 `asyncio.Event`：`Event.wait()` 在 3.12 里会把首个等待它的 loop 记下来，
测试里每个用例一个 loop 就会撞「is bound to a different event loop」。这里每次
`wait()` 现建 Future，不绑 loop，也没有单次性（Event 一旦 set 就再也不等了）。

多进程部署时它退化成「等下一个 tick」——只是慢 2 秒，不影响正确性。
"""
from __future__ import annotations

import asyncio


class _WakeSignal:
    """广播式唤醒信号：`notify()` 叫醒**所有**在等的 SSE 长连接。"""

    def __init__(self) -> None:
        self._waiters: set[asyncio.Future[None]] = set()

    def notify(self) -> None:
        """叫醒当前所有等待者；没有等待者时是空操作（消息已经在队列里）。"""
        for waiter in tuple(self._waiters):
            self._waiters.discard(waiter)
            if waiter.done():
                continue
            try:
                waiter.set_result(None)
            except RuntimeError:  # 等待者所在 loop 已关闭（测试收尾）：信号没人接就丢掉
                pass

    async def wait(self, timeout: float) -> bool:
        """等到信号或超时；返回是否被唤醒（超时就是正常的一轮 tick）。"""
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self._waiters.add(waiter)
        try:
            done, _ = await asyncio.wait({waiter}, timeout=timeout)
        finally:
            self._waiters.discard(waiter)
        if waiter in done:
            return True
        # 超时：Future 还挂着，取消掉免得留下「未取结果」的悬挂对象。
        waiter.cancel()
        return False


_signal = _WakeSignal()


def notify_wake_queued() -> None:
    """唤醒落队后调用（发布侧）。"""
    _signal.notify()


async def wait_wake_queued(timeout: float) -> bool:
    """等待「有新唤醒落队」，最多等 `timeout` 秒（SSE 心跳侧）。"""
    return await _signal.wait(timeout)
