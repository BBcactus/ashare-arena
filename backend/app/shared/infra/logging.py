"""日志出口降噪：冷却短路按源每分钟汇总，真实请求错误仍照常记录。"""

import logging
import threading
import time


class CooldownSummaryFilter(logging.Filter):
    def __init__(self, interval: float = 60, clock=time.monotonic):
        super().__init__()
        self.interval, self.clock = interval, clock
        self.windows: dict[str, tuple[float, int]] = {}
        self.lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.levelno >= logging.ERROR or not any(
            token in message for token in ("冷却中", "探针未回", "event=upstream.suppressed")
        ):
            return True
        source = next(
            (name for name in ("eastmoney", "tencent", "sina", "ths") if name in message),
            record.name,
        )
        with self.lock:
            now = self.clock()
            previous = self.windows.get(source)
            if previous is not None and now - previous[0] < self.interval:
                self.windows[source] = (previous[0], previous[1] + 1)
                return False
            suppressed = previous[1] if previous else 0
            self.windows[source] = (now, 0)
        record.msg = f"event=upstream.cooldown_summary source={source} suppressed={suppressed} interval={self.interval:.0f}s {message}"
        record.args = ()
        return True


def install_cooldown_summary() -> None:
    for handler in logging.getLogger().handlers:
        if not any(isinstance(item, CooldownSummaryFilter) for item in handler.filters):
            handler.addFilter(CooldownSummaryFilter())
