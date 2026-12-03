"""冷却短路按源每分钟汇总，不隐藏实际错误或恢复日志。"""

import logging

from app.shared.infra.logging import CooldownSummaryFilter


def record(message, level=logging.WARNING):
    return logging.LogRecord("test", level, __file__, 1, message, (), None)


def test_cooldown_is_summarized_per_source_and_minute():
    now = [0.0]
    summary = CooldownSummaryFilter(clock=lambda: now[0])
    assert summary.filter(record("eastmoney 冷却中"))
    for _ in range(100):
        assert not summary.filter(record("eastmoney 探针未回"))
    assert summary.filter(record("tencent 冷却中"))
    assert summary.filter(record("event=upstream.recovered source=eastmoney"))
    assert summary.filter(record("eastmoney 冷却中", logging.ERROR))
    now[0] = 59.9
    assert not summary.filter(record("eastmoney 冷却中"))
    now[0] = 60
    resumed = record("eastmoney 冷却中")
    assert summary.filter(resumed)
    assert "suppressed=101" in resumed.getMessage()
    assert not summary.filter(record("eastmoney 冷却中"))
