"""唤醒 prompt 的字段口径（`docs/agent-listener.md` §5）。

事故背景（2026-11-23）：agent 3 的 prompt 里出现「本金 ?」——`agent.capital` 列早在
11-22 的切片里删掉（风控改读 mandate），拼装侧再读它只会得到一个 `?`。这里把
「prompt 只打印真实 mandate 的 4 个比例」钉住。
"""
from __future__ import annotations

from dataclasses import replace

from app.agent.listener.prompt import WakeContext, build_prompt, build_resume_prompt
from tests.listener_uuid_fixtures import AGENT_3

MANDATE = {
    "max_position_pct": 0.2,
    "max_gross_pct": 0.6,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}


def _ctx(mandate: dict | None = None) -> WakeContext:
    return WakeContext(
        agent_id=AGENT_3,
        agent_name="grunt",
        session_id="s-1",
        origin="scheduler",
        access="held",
        event_type="agent.agenda_due",
        event_payload={"agent_id": AGENT_3, "agenda_id": 18},
        mandate=MANDATE if mandate is None else mandate,
        now_text="2026-11-23 13:10 (Asia/Shanghai)",
    )


def test_full_and_resume_prompts_include_each_news_item() -> None:
    ctx = replace(_ctx(), event_type="market.news_flash", event_payload={"events": [
        {"event_id": 51, "title": "开盘公告", "news_id": "cls-a", "source": "cls"},
        {"event_id": 52, "title": "盘中快讯", "news_id": "ths-b", "source": "ths"},
    ]})
    for prompt in (build_prompt(ctx), build_resume_prompt(ctx)):
        assert prompt.index("开盘公告") < prompt.index("盘中快讯")
        assert "#51" in prompt and "#52" in prompt
        assert "处理完本批后调用一次" in prompt


def test_commitment_wake_names_task_tools_and_deadline() -> None:
    """承诺到点必须让模型看见「做什么 / 调什么 / 截止」；普通议程不出现这段。"""
    payload = {
        "agent_id": AGENT_3,
        "agenda_id": 88,
        "commitment_id": "cm_abc",
        "question": "盘前跑市场情绪并写笔记",
        "deadline": "2026-12-16T10:30:00+08:00",
        "cadence": "every_trading_day",
        "required_tools": ["emotion_get", "sector_flow_get"],
        "required_artifacts": ["note"],
    }
    ctx = replace(_ctx(), event_payload=payload)

    for prompt in (build_prompt(ctx), build_resume_prompt(ctx)):
        assert "## 本轮任务：兑现承诺" in prompt
        assert "盘前跑市场情绪并写笔记" in prompt
        assert "`emotion_get`" in prompt and "`sector_flow_get`" in prompt
        assert "**2026-12-16 10:30**（北京时间）" in prompt
        assert "`note`" in prompt
        assert "`wake_done`" in prompt
        assert "都不算完成" in prompt
        assert "每个交易日一次" in prompt
        assert "议程 id：`88`" in prompt and "`agenda_done` 收尾" in prompt


def test_plain_agenda_has_no_commitment_task_section() -> None:
    """普通议程没有 commitment_id：不能因为同一事件类型就被塞承诺规则。"""
    prompt = build_prompt(_ctx())

    assert "## 本轮任务：兑现承诺" not in prompt


def test_prompt_never_mentions_capital() -> None:
    """`agent.capital` 已删：prompt 里不该再有「本金」字段（包括占位的 `本金 ?`）。"""
    prompt = build_prompt(_ctx())

    assert "本金" not in prompt


def test_prompt_prints_the_agents_real_mandate() -> None:
    """委托边界打印的是这个 agent 的真实 mandate，不是 DEFAULT_MANDATE 的兜底值。"""
    prompt = build_prompt(_ctx())

    assert "单票 ≤ 20%" in prompt
    assert "总仓 ≤ 60%" in prompt
    assert "日亏 ≤ 3%" in prompt
    assert "每日 ≤ 8 笔" in prompt


def test_prompt_follows_a_custom_mandate() -> None:
    """数值跟着 ctx 走（不同 agent 可以有不同的 mandate），没有硬编码。"""
    prompt = build_prompt(
        _ctx(
            {
                "max_position_pct": 0.35,
                "max_gross_pct": 0.9,
                "max_daily_loss_pct": 0.05,
                "max_trades_per_day": 12,
            }
        )
    )

    assert "单票 ≤ 35%" in prompt
    assert "总仓 ≤ 90%" in prompt
    assert "日亏 ≤ 5%" in prompt
    assert "每日 ≤ 12 笔" in prompt


# ---------------------------------------------------------------- 角色描述
# owner 反馈（2026-11-27）：角色的 brief/style/horizon/allowed_playbooks/forbidden
# 一条都没进 prompt，agent 不知道自己的 人设/买卖逻辑/打法约束。下面钉住渲染口径：
# 非空才出、位置在 mandate 之前、非交易角色不渲染打法约束。

_BRIEF = {
    "persona": "你是盘感极好的短线猎手，说话只讲结论。",
    "buy_logic": "首板竞价放量高开且板块有龙头时买。",
    "sell_logic": "断板当天竞价走弱立刻走，不恋战。",
    "risk_discipline": "单票不超过两成，连续两笔亏损当日停手。",
    "notes": "不碰 ST 与退市风险股。",
}


def _role_ctx(**overrides: object) -> WakeContext:
    return replace(
        _ctx(),
        brief=dict(_BRIEF),
        style="激进短线",
        horizon="1-3 天",
        allowed_playbooks=["dragon_head", "first_board"],
        forbidden=["buy_limit_down", "averaging_down"],
        **overrides,
    )


def test_prompt_renders_role_description() -> None:
    """brief 五区块 + 风格/周期/打法约束都进「你是谁」段，值与标签逐条对齐。"""
    prompt = build_prompt(_role_ctx())

    assert "**角色设定**" in prompt
    for label, key in [
        ("人设", "persona"),
        ("买入逻辑", "buy_logic"),
        ("卖出逻辑", "sell_logic"),
        ("风控纪律", "risk_discipline"),
        ("注意事项", "notes"),
    ]:
        assert f"- **{label}**：{_BRIEF[key]}" in prompt
    assert "- **风格**：激进短线" in prompt
    assert "- **持有周期**：1-3 天" in prompt
    assert "- **允许打法**：dragon_head / first_board" in prompt
    assert "- **禁止**：buy_limit_down / averaging_down" in prompt


def test_prompt_role_description_precedes_mandate() -> None:
    """软指导身份（brief）在 mandate 硬边界之前，两件事不混。"""
    prompt = build_prompt(_role_ctx())

    assert prompt.index("**角色设定**") < prompt.index("委托边界")


def test_prompt_skips_empty_role_text_but_keeps_account_limits() -> None:
    """空 brief/style/horizon/playbooks：不打印空标题；账户边界（板块/打法）始终在。

    账户规则是下单风控实际执行的那一份，即使角色描述为空也必须让 agent 看见；
    这里锁的是「空字段不多出空壳」，不是「角色设定整块消失」（item 275-S4）。
    """
    prompt = build_prompt(_ctx())

    # 角色段用加粗标签；动态「本轮生效配置」里的「禁止：无」是每轮对账的权威行，
    # 不是角色段多出来的空壳，所以这里只钉角色段的空标签。
    for label in ("人设", "买入逻辑", "卖出逻辑", "风控纪律", "注意事项", "风格", "持有周期", "禁止"):
        assert f"- **{label}**：" not in prompt
    assert "**角色设定**" in prompt
    assert "- **允许板块**：主板" in prompt
    assert "- **允许打法**：不限" in prompt


def test_prompt_renders_partial_role_description_only() -> None:
    """只有部分字段时只渲染有值的那几行；账户边界行不受 brief 影响。"""
    prompt = build_prompt(
        replace(_ctx(), brief={"persona": "稳健型"}, style="", horizon="", allowed_playbooks=[])
    )

    assert "- **人设**：稳健型" in prompt
    assert "买入逻辑" not in prompt
    assert "- **允许板块**：主板" in prompt
    assert "- **允许打法**：不限" in prompt
    assert "- **禁止**：" not in prompt


def test_non_trader_prompt_keeps_brief_but_drops_playbooks() -> None:
    """非交易角色：brief/style/horizon 照渲染，允许打法/禁止不渲染（不能下单，没意义）。"""
    prompt = build_prompt(
        _role_ctx(role_kind="research", trading_enabled=False, capabilities=("market.read",))
    )

    assert "- **人设**：" in prompt
    assert "- **风格**：激进短线" in prompt
    assert "允许打法" not in prompt
    assert "禁止" not in prompt


# ---------------------------------------------------------------- 场景自动准备（L1）

def test_scene_for_wake_maps_known_events_without_model_choice() -> None:
    from app.agent.domain.discipline import SCENE_BUY, SCENE_REVIEW, SCENE_SCREEN
    from app.agent.listener.prompt import scene_for_wake

    assert scene_for_wake("schedule.trading_review", {}) == SCENE_REVIEW
    assert scene_for_wake("human.directive", {"content": "收盘后帮我复盘"}) == SCENE_REVIEW
    assert scene_for_wake("human.directive", {"content": "帮我选股，找三只"}) == SCENE_SCREEN
    assert scene_for_wake("schedule.pre_plan", {}) == SCENE_BUY
    assert scene_for_wake("schedule.open", {}) == SCENE_BUY
    # 用户直接要求买入/下单也要在首轮按 buy 准备，而不是等 order 工具回包。
    assert scene_for_wake("human.directive", {"content": "帮我买 600000，买 100 股"}) == SCENE_BUY
    assert scene_for_wake("human.directive", {"content": "现在下单建仓"}) == SCENE_BUY
    assert scene_for_wake("human.directive", {"content": "先不要买，等我确认"}) is None
    assert scene_for_wake("human.directive", {"content": "今天别下单"}) is None
    assert scene_for_wake("human.directive", {"content": "今天不用下单"}) is None
    # 否定只在同一分句生效：否定分句之后的肯定请求仍要触发对应场景。
    assert scene_for_wake("human.directive", {"content": "不是不要买，我要买入"}) == SCENE_BUY
    assert scene_for_wake("human.directive", {"content": "不要买，帮我选股"}) == SCENE_SCREEN
    assert scene_for_wake("human.directive", {"content": "不要买，不用下单"}) is None
    # 复合请求同时命中 screen 与 buy，首轮要同时带回两类场景记忆。
    from app.agent.listener.prompt import scenes_for_wake

    assert scenes_for_wake("human.directive", {"content": "先帮我选股，再买入一只"}) == (
        SCENE_SCREEN,
        SCENE_BUY,
    )
    assert scenes_for_wake("human.directive", {"content": "今天先观望"}) == ()
    # 泛聊/无关事件不盲注：没有明确意图就不准备场景记忆
    assert scene_for_wake("human.directive", {"content": "在吗"}) is None
    assert scene_for_wake("market.news_flash", {"content": "选股"}) is None
    # 明确否定不触发
    assert scene_for_wake("human.directive", {"content": "今天不要复盘"}) is None
    assert scene_for_wake("human.directive", {"content": "先别选股"}) is None


def test_scenes_for_wake_negation_is_clause_and_window_scoped() -> None:
    """否定按分句/局部窗口识别：「不要调用任何下单工具」不能再注入 buy 场景。"""
    from app.agent.domain.discipline import SCENE_BUY, SCENE_REVIEW, SCENE_SCREEN
    from app.agent.listener.prompt import scenes_for_wake

    cases: list[tuple[str, tuple[str, ...]]] = [
        # 真机回归：禁止调用交易工具，同轮只有选股请求 → 只准备 screen，不准备 buy
        ("不要调用任何下单/撤单/账户工具，顺便帮我选股", (SCENE_SCREEN,)),
        ("帮我看看持仓，不要调用任何下单/撤单/账户工具", ()),
        ("先复盘一下，不要调用任何下单/撤单/账户工具", (SCENE_REVIEW,)),
        # 常见否定表达 + 并列/远距动作词
        ("禁止调用下单/撤单工具", ()),
        ("今天禁止买入", ()),
        ("请勿下单", ()),
        ("切勿加仓", ()),
        ("不调用任何下单工具，也不用撤单", ()),
        ("不使用任何买入/下单工具", ()),
        ("不要使用买入工具", ()),
        ("先不建仓", ()),
        ("暂不加仓", ()),
        ("不必下单", ()),
        ("无需买入", ()),
        ("不允许下单", ()),
        ("不可买入", ()),
        ("别选股，也别复盘", ()),
        # 否定只在同一分句/局部窗口内生效，不误伤肯定分句或更远的意图词
        ("不要割肉，今天想买入", (SCENE_BUY,)),
        ("不要割肉但今天想买入", (SCENE_BUY,)),
        ("不要一开始就反复纠结今天下午收盘前直接买入", (SCENE_BUY,)),
        ("不要买，帮我选股", (SCENE_SCREEN,)),
        ("不是不要下单", (SCENE_BUY,)),
        ("是不是不要下单", ()),
        # 非否定词里的「别/不」（特别 / 别人 / 能不能 / 可不可以 / 不错）
        ("特别想买入", (SCENE_BUY,)),
        ("别人推荐，帮我买入", (SCENE_BUY,)),
        ("能不能买入", (SCENE_BUY,)),
        ("可不可以下单", (SCENE_BUY,)),
        ("不错，就按计划买入", (SCENE_BUY,)),
        # 正常正向回归
        ("帮我买入", (SCENE_BUY,)),
        ("下单", (SCENE_BUY,)),
        ("直接买 100 股", (SCENE_BUY,)),
        ("帮我选股", (SCENE_SCREEN,)),
        ("帮我复盘", (SCENE_REVIEW,)),
        # 混合句子与复合请求
        ("不要选股，直接买入", (SCENE_BUY,)),
        ("先不要下单，帮我选股", (SCENE_SCREEN,)),
        ("先帮我选股，再买入一只", (SCENE_SCREEN, SCENE_BUY)),
        ("先帮我复盘再选股", (SCENE_REVIEW, SCENE_SCREEN)),
    ]
    for content, expected in cases:
        assert scenes_for_wake("human.directive", {"content": content}) == expected, content
    assert scenes_for_wake(
        "human.directive",
        {
            "directives": [
                {"content": "不要调用任何下单/撤单/账户工具"},
                {"content": "顺便帮我选股"},
            ]
        },
    ) == (SCENE_SCREEN,)


def test_scenes_for_wake_covers_agenda_due_self_trigger_and_schedule_wake() -> None:
    """议程到点/承诺到点、自触发与自排节律唤醒也要按明确意图准备场景。"""
    from app.agent.domain.discipline import SCENE_BUY, SCENE_REVIEW, SCENE_SCREEN
    from app.agent.listener.prompt import scenes_for_wake

    # 自排 wake_schedule：盘前/开盘/竞价→buy，复盘（reflect/trading_review/close）→review
    assert scenes_for_wake("schedule.pre_plan", {}) == (SCENE_BUY,)
    assert scenes_for_wake("schedule.open", {}) == (SCENE_BUY,)
    assert scenes_for_wake("schedule.auction", {}) == (SCENE_BUY,)
    assert scenes_for_wake("schedule.reflect", {}) == (SCENE_REVIEW,)
    assert scenes_for_wake("schedule.close", {}) == (SCENE_REVIEW,)
    assert scenes_for_wake("schedule.trading_review", {}) == (SCENE_REVIEW,)
    # 不映射：整理记忆/随机看盘/调研没有明确的交易动作意图
    assert scenes_for_wake("schedule.housekeeping", {"reason": "整理长期记忆"}) == ()
    assert scenes_for_wake("schedule.research", {"question": "帮我选股"}) == ()
    assert scenes_for_wake("agent.proactive_glance", {"reason": "random_draw"}) == ()

    # 议程到点（含承诺到点）的 issue 在 question/title/body 里
    assert scenes_for_wake("agent.agenda_due", {"question": "到点复盘今天的交易"}) == (
        SCENE_REVIEW,
    )
    assert scenes_for_wake(
        "agent.agenda_due", {"question": "盘前检查并买入 600000", "body": "用备用账户"}
    ) == (SCENE_BUY,)
    assert scenes_for_wake(
        "agent.agenda_due", {"question": "本周选股", "reason": "周度承诺到点"}
    ) == (SCENE_SCREEN,)
    assert scenes_for_wake("agent.agenda_due", {"question": "今天先不要买入，观望"}) == ()
    assert scenes_for_wake("agent.agenda_due", {"question": "检查一下持仓风险"}) == ()

    # agent 自触发：reason 里写明动作意图
    assert scenes_for_wake("agent.self_trigger", {"reason": "盘后做一个复盘"}) == (
        SCENE_REVIEW,
    )
    assert scenes_for_wake("agent.self_trigger", {"reason": "随便看看"}) == ()
    # 显式否定/不相关事件仍不注入
    assert scenes_for_wake("agent.self_trigger", {"reason": "今天禁止买入"}) == ()
    assert scenes_for_wake("market.news_flash", {"question": "帮我复盘"}) == ()


def test_housekeeping_prompt_keeps_unpopular_topics() -> None:
    from app.agent.listener.prompt import WakeContext, _memory_housekeeping
    from app.shared.events.domain.catalog import HOUSEKEEPING_EVENT_TYPE

    ctx = WakeContext(
        agent_id="agent-1",
        agent_name="小A",
        session_id="session-1",
        event_type=HOUSEKEEPING_EVENT_TYPE,
        event_payload={},
        now_text="2026-12-24 21:00",
    )
    text = _memory_housekeeping(ctx)
    assert "冷门不等于失效" in text
    assert "最近没被引用" in text


def test_scene_memory_section_is_short_traceable_and_bounded() -> None:
    from app.agent.listener.prompt import (
        SCENE_MEMORY_MAX_CHARS,
        SCENE_MEMORY_TITLE,
        _scene_memory_section,
    )

    payload = {
        "source": "agent.discipline",
        "scene": "buy",
        "items": [
            {
                "id": "d-core",
                "kind": "core_reminder",
                "kind_label": "核心提醒",
                "title": "不追秒板",
                "reason": "用户明确偏好：开盘五分钟不追已经秒板的票",
                "confirmation_label": "用户确认",
                "invalid_when": "非硬限制，不阻止下单",
            },
            {
                "id": "d-habit",
                "kind": "check_habit",
                "kind_label": "检查习惯",
                "title": "看近 60 日涨停",
                "reason": "复盘候选",
                "confirmation_label": "Agent 归纳（待确认）",
                "check": "limit_up_seal_within",
                "check_params": {"days": 60, "min_times": 1},
            },
        ],
    }
    section = _scene_memory_section(payload)
    assert section is not None
    text = section.text
    assert text.startswith(SCENE_MEMORY_TITLE)
    assert "不追秒板" in text and "用户明确偏好" in text and "id=d-core" in text
    assert "近 60 日" in text and "待确认" in text
    assert "不阻止下单" in text
    multi = _scene_memory_section({"scenes": ["screen", "buy"], "items": payload["items"]})
    assert multi is not None and "场景：选股（screen）、买入（buy）。" in multi.text
    # 没有有效项就不出整段（不拿空标题占预算）
    assert _scene_memory_section({"items": []}) is None
    assert _scene_memory_section(None) is None
    # 预算上限：大量长记录也只渲染到上限，不无限膨胀首轮输入
    huge = {
        "items": [
            {"id": f"d-{i}", "kind": "core_reminder", "title": "长" * 300, "reason": "原" * 300}
            for i in range(20)
        ]
    }
    rendered = _scene_memory_section(huge)
    assert rendered is not None and len(rendered.text) <= SCENE_MEMORY_MAX_CHARS + len(SCENE_MEMORY_TITLE) + 20


def test_scene_memory_injected_ids_only_reports_rendered_items() -> None:
    from app.agent.listener.prompt import (
        _scene_memory_section,
        scene_memory_injected_ids,
    )

    many = {
        "scene": "review",
        "items": [
            {"id": f"d-budget-{i}", "kind": "core_reminder", "title": f"习惯 {i}"}
            for i in range(10)
        ],
    }
    rendered = _scene_memory_section(many)
    assert rendered is not None
    shown = scene_memory_injected_ids(many)
    assert len(shown) == 8  # 条数预算：只记真正进入提示的前 8 条
    assert "d-budget-7" in rendered.text and "d-budget-8" not in rendered.text
    assert all(item_id in rendered.text for item_id in shown)
    assert all(item_id not in shown for item_id in ("d-budget-8", "d-budget-9"))

    # 字符预算：首条超长时只渲染截断后的第一条，其余不能被审计误报成已注入。
    long_items = {
        "scene": "review",
        "items": [
            {"id": f"d-long-{i}", "kind": "core_reminder", "title": "长" * 700}
            for i in range(3)
        ],
    }
    assert scene_memory_injected_ids(long_items) == ["d-long-0"]
    assert scene_memory_injected_ids({"items": []}) == []
    assert scene_memory_injected_ids(None) == []


def test_prompt_work_principles_are_compact_and_preserve_hard_gates():
    """owner 2026-12-18：目标优先/独立完成可逆工作/证据收尾/少阻断提问/纠正落结构。"""
    from app.agent.listener.prompt import WORK_PRINCIPLES

    for phrase in (
        "目标优先",
        "可逆",
        "证据",
        "不确定就明说",
        "阻断式提问",
        "可执行测试",
        "trading_disabled",
        "mandate",
    ):
        assert phrase in WORK_PRINCIPLES
    # 只加一段轻量原则（≤4 条），不靠堆长 prompt。
    assert len([line for line in WORK_PRINCIPLES.splitlines() if line.strip()]) <= 4
    assert len(WORK_PRINCIPLES) <= 420
