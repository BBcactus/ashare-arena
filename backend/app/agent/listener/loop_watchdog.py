"""事件循环卡顿看门狗：把「心跳静默」从无字天书变成可定位证据（item 569）。

背景：2026-12-20 19:27:12–19:30:19 本机三个独立 listener 进程同时零日志
（心跳 / 认领 / SSE 断线计数 / outbox 全部停摆 187–224s），恢复瞬间在约 0.5s 内
齐刷刷解冻，事后从日志**分不清**两种可能：

1. **事件循环被同步调用阻塞**（磁盘 I/O、sqlite、zipfile、DNS…）：进程还活着，
   只是没有协程能跑——连 30s 的 HTTP 超时定时器都进不来，所以一行失败日志都没有；
2. **整个进程没被调度**（系统挂起 / 内存抖动 / 宿主层卡顿）：连同步代码都没在跑。

做法：一个 asyncio 探针协程每 `PROBE_INTERVAL_SECONDS` 给时间戳打一拍；一个守护线程
每 `INTERVAL_SECONDS` 检查时间戳是否超过 `STALL_THRESHOLD_SECONDS` 没更新。
判读方式看**卡顿期间有没有重复的「仍停顿」行**：

- 线程在卡顿期间仍然每 `REPEAT_INTERVAL_SECONDS` 打出「事件循环仍停顿」→ 进程在运行、
  线程被调度、是事件循环被同步调用按住了；
- 只有卡顿结束后的「恢复：停顿约 Xs」一行（或首次检测＋恢复）→ 连看门狗线程都没被
  调度，是进程 / 宿主级停顿（休眠、内存抖动、页面文件抖动）。

看门狗只写日志，不终止进程、不改业务状态；时间源与 logger 都可注入，单测不靠真等待。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

#: 探针协程打拍间隔（秒）。
PROBE_INTERVAL_SECONDS = 1.0
#: 超过这么久没打拍才判为停顿（秒）；普通 GC / 调度抖动不报，避免噪声。
STALL_THRESHOLD_SECONDS = 10.0
#: 卡顿进行中每隔这么久补一行「仍停顿」（秒）。
REPEAT_INTERVAL_SECONDS = 30.0
#: 后台检查线程的两拍间隔（秒）。
INTERVAL_SECONDS = 1.0


class LoopStallWatchdog:
    """事件循环停顿看门狗：`tick()` 由循环内探针调用，`check()` 由线程周期调用。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        log: logging.Logger | None = None,
        threshold: float = STALL_THRESHOLD_SECONDS,
        repeat_interval: float = REPEAT_INTERVAL_SECONDS,
        interval: float = INTERVAL_SECONDS,
    ) -> None:
        self._clock = clock
        self._log = log or logger
        self._threshold = threshold
        self._repeat_interval = repeat_interval
        self._interval = interval
        self._lock = threading.Lock()
        self._last_tick = self._clock()
        #: 当前这次停顿的起点（= 停顿前最后一次 tick 的时刻）；None 表示未在停顿中。
        self._stalled_since: float | None = None
        self._last_report = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> None:
        """事件循环存活一拍（由 asyncio 探针协程调用）。"""
        now = self._clock()
        with self._lock:
            self._last_tick = now

    def check(self) -> None:
        """线程侧检查一次（单测可直接调，不必起线程）。"""
        now = self._clock()
        with self._lock:
            elapsed = now - self._last_tick
            if elapsed >= self._threshold:
                if self._stalled_since is None:
                    self._stalled_since = self._last_tick
                    self._last_report = now
                    self._log.warning(
                        "事件循环停顿中：已 %.1fs 无进展（看门狗线程仍在运行 → 进程未被挂起，"
                        "像事件循环被同步调用阻塞或宿主卡顿）",
                        elapsed,
                    )
                elif now - self._last_report >= self._repeat_interval:
                    self._last_report = now
                    self._log.warning(
                        "事件循环仍停顿：已 %.1fs 无进展（进程仍被调度，事件循环未恢复）",
                        elapsed,
                    )
            elif self._stalled_since is not None:
                total = now - self._stalled_since
                self._stalled_since = None
                self._last_report = 0.0
                self._log.warning("事件循环恢复：停顿约 %.1fs", total)

    def start(self) -> None:
        """起守护线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            self._last_tick = self._clock()
            self._stalled_since = None
            self._last_report = 0.0
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="listener-loop-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """停线程并等它退出（超时不阻塞收尾）。"""
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.check()
            except Exception:  # 看门狗自身故障不能影响主循环
                logger.debug("事件循环看门狗检查异常", exc_info=True)
