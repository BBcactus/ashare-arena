"""owner 2026-12-05：记忆整理事件 + AGENTS.md 模板契约。

三件事各自钉住：
- `schedule.housekeeping` 已登记，平台每日兜底只投给在册 agent、按「类型+agent+当天」去重；
- 被这类事件唤醒时，��轮 prompt（全量与续用）都带整理指令，不靠 agent 自己想起读 AGENTS.md；
- 首次生成的工作区 AGENTS.md 写清整理规则，并保持「交易 agent 的行为准则」而非通用鸡汤。
"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from app.agent.application.housekeeping import (
    DispatchMemoryHousekeeping,
    housekeeping_dedupe_key,
)
from app.agent.listener.prompt import (
    MEMORY_HOUSEKEEPING_TITLE,
    build_prompt,
    build_resume_prompt,
    split_prompt,
)
from app.agent.listener.workspace_files import initialize_workspace_files
from app.shared.events.domain.catalog import (
    HOUSEKEEPING_EVENT_TYPE,
    label_of,
    origin_of,
    severity_of,
)
from tests.test_listener import _ctx


class _Roster:
    def __init__(self, ids: list) -> None:
        self._ids = ids

    async def list_active_agents(self) -> list[tuple]:
        return [(agent_id, "阿武") for agent_id in self._ids]


class _Publisher:
    def __init__(self, *, created: bool = True) -> None:
        self.events = []
        self.created = created

    async def execute(self, event, *, now=None):
        self.events.append(event)
        return SimpleNamespace(created=self.created)


class _Store:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


async def test_dispatch_sends_one_targeted_event_per_active_agent() -> None:
    first, second = uuid4(), uuid4()
    publisher = _Publisher()
    store = _Store()
    at = datetime(2026, 12, 5, 13, 0, tzinfo=UTC)

    sent = await DispatchMemoryHousekeeping(
        _Roster([first, second]), store, publisher
    ).execute(now=at)

    assert sent == 2
    assert store.commits == 1
    assert {event.subject_id for event in publisher.events} == {str(first), str(second)}
    for event in publisher.events:
        assert event.type == HOUSEKEEPING_EVENT_TYPE
        assert event.origin == "scheduler"
        assert event.severity == severity_of(HOUSEKEEPING_EVENT_TYPE)
        # schedule.* 靠 target_agent_id 定向，不能写成广播。
        assert event.payload["target_agent_id"] == event.subject_id
    keys = {event.dedupe_key for event in publisher.events}
    assert len(keys) == 2


async def test_dispatch_same_day_rerun_uses_the_same_dedupe_key() -> None:
    agent_id = uuid4()
    publisher = _Publisher()
    store = _Store()
    job = DispatchMemoryHousekeeping(_Roster([agent_id]), store, publisher)

    await job.execute(now=datetime(2026, 12, 5, 13, 0, tzinfo=UTC))
    await job.execute(now=datetime(2026, 12, 5, 14, 30, tzinfo=UTC))

    assert publisher.events[0].dedupe_key == publisher.events[1].dedupe_key
    assert publisher.events[0].dedupe_key == housekeeping_dedupe_key(
        agent_id, datetime(2026, 12, 5, 13, 0, tzinfo=UTC)
    )


async def test_dispatch_counts_only_newly_created_events() -> None:
    publisher = _Publisher(created=False)
    store = _Store()

    sent = await DispatchMemoryHousekeeping(
        _Roster([uuid4()]), store, publisher
    ).execute()

    assert sent == 0
    assert store.commits == 1


def test_catalog_registers_housekeeping() -> None:
    assert severity_of(HOUSEKEEPING_EVENT_TYPE) == 2
    assert origin_of(HOUSEKEEPING_EVENT_TYPE) == "scheduler"
    label = label_of(HOUSEKEEPING_EVENT_TYPE)
    assert label is not None
    assert label.name == "记忆整理"


def test_wake_prompt_carries_housekeeping_instructions() -> None:
    full = build_prompt(
        _ctx(event_type=HOUSEKEEPING_EVENT_TYPE, origin="schedule:housekeeping")
    )
    resume = build_resume_prompt(
        _ctx(event_type=HOUSEKEEPING_EVENT_TYPE, origin="schedule:housekeeping")
    )

    for prompt in (full, resume):
        assert MEMORY_HOUSEKEEPING_TITLE in prompt
        assert "memory/archive" in prompt
        assert "`updated`" in prompt and "`status`" in prompt
        assert "status: outdated" in prompt
        assert "不要每天全量翻" in prompt
        assert "`wake_done`" in prompt
    # 普通唤醒不带这一段，避免每轮都让 agent 去整理记忆。
    assert MEMORY_HOUSEKEEPING_TITLE not in build_prompt(_ctx())
    # 它是动态段：静态 system 里不出现，续用轮靠 resume 补。
    assert MEMORY_HOUSEKEEPING_TITLE not in split_prompt(
        _ctx(event_type=HOUSEKEEPING_EVENT_TYPE, origin="schedule:housekeeping")
    ).static


def test_workspace_agents_md_has_housekeeping_rules(tmp_path) -> None:
    initialize_workspace_files(tmp_path, "claude", "阿武")

    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")

    assert "## 记忆整理" in text
    assert "`schedule.housekeeping`" in text
    assert "memory/archive/<topic>.md" in text
    assert "`updated`" in text and "`status`" in text
    assert "status: outdated" in text
    assert "不用每天全量翻" in text
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"


def test_workspace_rules_are_trading_specific_not_generic_tips(tmp_path) -> None:
    initialize_workspace_files(tmp_path, "claude", "阿武")

    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")

    # 抖音提示词已转成交易 agent 的行为准则。
    assert "复盘或研究前" in text
    assert "回测" in text
    assert "涨停池" in text
    # 非用户对话不提问：自动化交易的前提。
    assert "非用户对话不主动提问" in text
    assert "只有 owner 主动发起的对话里才提问" in text
    # 依赖外部技能/通用鸡汤的痕迹不该出现在模板里。
    for banned in ("/reframe", "/sharpen", "抖音", "技能"):
        assert banned not in text, banned


def test_workspace_agents_md_guides_proactive_exploration(tmp_path) -> None:
    initialize_workspace_files(tmp_path, "claude", "阿武")

    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")

    # f-string 渲染正常：显示名替换、没有残留花括号（模板里没有需要转义的 `{` / `}`）。
    assert text.startswith("# 阿武\n")
    assert "{" not in text and "}" not in text
    # 自写工具：目录、解释器选择、动手前的判断标准。
    assert "## 主动化" in text
    assert "`tools/`" in text
    assert "python 或 js" in text
    assert "用现成 Arena 工具真做不了" in text
    # 边界：幂等、错误可读、凭据不落地、不动平台文件、不同步到服务端。
    assert "幂等" in text
    assert "不要静默" in text
    assert "凭据" in text
    assert "不会同步到服务端" in text
    # 建议方向：平台没有、需要本地抓的外部信息源。
    for source in ("雪球", "淘股吧", "金十", "美股 / 港股 / 期货"):
        assert source in text, source
    # 先检索再过滤：新闻入口 + 订阅收窄（含 `where` 正则能力）。
    assert "news_get" in text
    assert "subscribe_list" in text and "subscribe_update" in text
    assert "`regex`" in text and "`contains`" in text
    assert "没有正则" not in text
