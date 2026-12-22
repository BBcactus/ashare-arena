"""非对话轮软超时默认关闭（owner 2026-12-22：300s 一刀切腰斩长任务）。"""
from __future__ import annotations

import argparse

from app.agent.listener import runner
from app.agent.listener.__main__ import _non_chat_soft_timeout


def test_default_soft_timeout_is_disabled() -> None:
    assert runner.DEFAULT_SOFT_TIMEOUT_SECONDS == 0.0


def test_flag_absent_and_env_absent_means_off(monkeypatch) -> None:
    monkeypatch.delenv("ARENA_NON_CHAT_SOFT_TIMEOUT", raising=False)
    args = argparse.Namespace(non_chat_soft_timeout=None)
    assert _non_chat_soft_timeout(args) == 0.0


def test_env_or_flag_can_turn_it_back_on(monkeypatch) -> None:
    monkeypatch.setenv("ARENA_NON_CHAT_SOFT_TIMEOUT", "600")
    assert _non_chat_soft_timeout(argparse.Namespace(non_chat_soft_timeout=None)) == 600.0
    assert _non_chat_soft_timeout(argparse.Namespace(non_chat_soft_timeout=45)) == 45.0


def test_negative_is_treated_as_off() -> None:
    assert _non_chat_soft_timeout(argparse.Namespace(non_chat_soft_timeout=-5)) == 0.0
