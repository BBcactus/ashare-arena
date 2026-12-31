"""item 273 S1：system 里的「你的 owner 与账户」/「比赛」两段（`GET /agent/environment`）。

两个焦点：

1. **条件段不许硬凑**：没参赛就没有「比赛」段；没 owner 快照就没有 owner 段；
2. **签名只覆盖 system 会变的事实**：报名/退赛/换户/规则升版要变（否则旧会话带着
   旧规则跑），净值/名次/资金不变（那是实时查询，不是快照）。

服务端查询本身由 `app/identity/infrastructure/agent_environment.py` 承担，
这里只守渲染与签名口径。
"""
from __future__ import annotations

from app.agent.listener.prompt import (
    PROMPT_BUILD_VERSION,
    PROMPT_CONTRACT_VERSION,
    PROMPT_SECTION_KEYS,
    build_prompt,
    rebuild_fingerprint,
)
from app.identity.infrastructure.agent_environment import _rules_summary_text
from app.shared.kernel.prompt_key import competition_signature
from tests.test_listener import _ctx


def _contest(**overrides) -> dict:
    base = {
        "contest_id": 3,
        "name": "十一月赛",
        "status": "running",
        "account_id": 41,
        "account_name": "A3",
        "account_ok": True,
        "gap": "",
        "entry_fee": 0.0,
        "initial_capital": 1_000_000.0,
        "start_date": "2026-11-01",
        "end_date": "2026-11-30",
        "prompt_version": 2,
        "prompt_text": "# 十一月赛规则\n\n## 交易限制\n- 单票不超过 20%\n",
    }
    base.update(overrides)
    return base


def _me(**overrides) -> dict:
    base = {
        "role": "交易 Agent",
        "role_kind": "trading",
        "trading_enabled": True,
        "capabilities": [],
        "mandate": {},
        "local_tools_allowed": True,
        "allow_web": False,
        "owner_user_id": None,
        "prompt_profile": {},
    }
    base.update(overrides)
    return base


# -- 条件段 -------------------------------------------------------------------


def test_no_contest_means_no_competition_section() -> None:
    """没 active 参赛：整段消失（连标题都不出现），签名是空串。"""
    prompt = build_prompt(_ctx())
    assert "## 比赛" not in prompt
    assert "contest #" not in prompt
    assert competition_signature([]) == ""
    assert competition_signature(
        [{"contest_id": None, "account_id": 41}]
    ) == ""


def test_owner_section_without_snapshot_is_absent() -> None:
    """老服务端没有 `/agent/environment`：owner / 比赛两段都不出现，其余段照常。"""
    prompt = build_prompt(_ctx())
    assert "## 你的 owner 与账户" not in prompt
    assert "## 比赛" not in prompt
    assert "## 当前配置" in prompt


def test_owner_section_renders_name_accounts_and_pool() -> None:
    prompt = build_prompt(
        _ctx(
            owner_user_id=9,
            owner_name="阿戊",
            accounts={"active": 2, "limit": 5, "contest": 1},
            capital={
                "has_pool": True,
                "total": 2_000_000.0,
                "allocated": 1_500_000.0,
                "available": 500_000.0,
            },
        )
    )
    assert "## 你的 owner 与账户" in prompt
    assert "owner：阿戊；2 个可用账户（上限 5，其中比赛账户 1 个，见「比赛」段）。" in prompt
    assert "本金池：总额 ¥2,000,000，已分配 ¥1,500,000，可用 ¥500,000。" in prompt
    # 实时数字不当快照用
    assert "account_query" in prompt and "position_query" in prompt


def test_owner_section_renders_each_account_rules_and_playbook_details() -> None:
    prompt = build_prompt(
        _ctx(
            owner_user_id=9,
            owner_name="阿戊",
            accounts={
                "active": 2,
                "limit": 5,
                "contest": 0,
                "list": [
                    {
                        "id": "acct-a",
                        "name": "账户 A",
                        "is_default": True,
                        "rules": {
                            "max_position_pct": 0.2,
                            "max_gross_pct": 0.6,
                            "max_daily_loss_pct": 0.03,
                            "max_trades_per_day": 5,
                            "allowed_boards": ["main"],
                            "allowed_playbooks": ["breakout"],
                            "forbidden": ["ST"],
                        },
                        "playbooks": [
                            {
                                "key": "breakout",
                                "name": "Breakout",
                                "template": {"entry": "volume breakout", "exit": "below moving average"},
                            }
                        ],
                    },
                    {
                        "id": "acct-b",
                        "name": "账户 B",
                        "rules": {
                            "max_position_pct": 0.1,
                            "max_gross_pct": 0.3,
                            "max_daily_loss_pct": 0.02,
                            "max_trades_per_day": 2,
                            "allowed_boards": ["main"],
                            "allowed_playbooks": [],
                            "forbidden": [],
                        },
                        "playbooks": [],
                    },
                ],
            },
        )
    )
    assert "账户 A（account_id=acct-a，默认）" in prompt
    assert "账户 B（account_id=acct-b）" in prompt
    # 每个账户的完整规则与打法模板不再进常驻 prompt；软配置/账户细节以每轮 current_config 为准。
    assert "总仓 ≤ 30%" not in prompt
    assert "volume breakout" not in prompt


def test_platform_agent_owner_wording() -> None:
    prompt = build_prompt(_ctx(owner_is_platform=True))
    assert "平台公共 agent，没有 owner" in prompt
    assert "未绑定" not in prompt


def test_owner_without_pool_says_so() -> None:
    prompt = build_prompt(
        _ctx(
            owner_name="阿戊",
            accounts={"active": 0, "limit": 5, "contest": 0},
            capital={"has_pool": False},
        )
    )
    assert "本金池：未建" in prompt


# -- 比赛段的渲染（item 368 片 2：清单 + 账户映射 + 规则指针）-------------------


def test_competition_renders_table_and_inlines_rule_text() -> None:
    """清单表格 + 本场规则全文内联 + 动态补充（m02728：提醒词不能只藏在 contest_get）。"""
    prompt = build_prompt(
        _ctx(
            contests=[
                _contest(
                    rules_line="单票 ≤ 20%、总仓 ≤ 60%、日亏 ≤ 3%、每日 ≤ 5 笔、板块 主板、禁买 无"
                )
            ]
        )
    )
    assert "## 比赛" in prompt
    assert "| 比赛 | 比赛账户 | 赛期 | 状态 | 规则摘要 |" in prompt
    assert (
        "| 十一月赛（contest #3） | account #41（A3） | 2026-11-01 ~ 2026-11-30 "
        "| 进行中 | 单票 ≤ 20%、总仓 ≤ 60%、日亏 ≤ 3%、每日 ≤ 5 笔、板块 主板、禁买 无 |"
    ) in prompt
    # 规则全文（prompt_text）内联到常驻层；平台不再追加策略处方式补充
    assert "规则全文" in prompt
    assert "单票不超过 20%" in prompt
    for banned in ("平台补充（优先于旧模板偏保守处）", "策略处方", "提高进攻性"):
        assert banned not in prompt
    # 指针：下单前查该户 rules（执行口径），全文也可用 contest_get 取
    assert "`account_query(account_id)`" in prompt
    assert "`contest_get`" in prompt


def test_competition_orders_by_start_date_then_id() -> None:
    contests = [
        _contest(contest_id=9, name="晚场", start_date="2026-12-01"),
        _contest(contest_id=5, name="早场B", start_date="2026-11-01"),
        _contest(contest_id=4, name="早场A", start_date="2026-11-01"),
    ]
    prompt = build_prompt(_ctx(contests=contests))
    order = [
        prompt.index("早场A（contest #4）"),
        prompt.index("早场B（contest #5）"),
        prompt.index("晚场（contest #9）"),
    ]
    assert order == sorted(order)


def test_competition_truncates_beyond_sixteen_with_pointer() -> None:
    contests = [
        _contest(contest_id=i, name=f"第{i}场", start_date=f"2026-11-{i:02d}")
        for i in range(1, 19)
    ]
    prompt = build_prompt(_ctx(contests=contests))
    assert "另有 2 场未展开" in prompt
    assert "`contest_list`" in prompt
    # 只展开最近 16 场（按日期）：16 起清单每场一行，阈值从 8 放宽到 16
    assert "第17场（contest #17）" in prompt
    assert "第1场（contest #1）" not in prompt


def test_broken_account_mapping_is_reported_not_dropped() -> None:
    """映射坏了要记 gap 让 agent 去问 owner，不能静默少一场（那会让规则悄悄消失）。"""
    prompt = build_prompt(
        _ctx(
            contests=[
                _contest(),
                _contest(
                    contest_id=7,
                    name="坏映射",
                    account_id=99,
                    account_ok=False,
                    gap="比赛账户已归档",
                ),
            ]
        )
    )
    assert "比赛 #7 参赛记录异常：比赛账户已归档（gap），联系 owner。" in prompt


def test_missing_account_id_is_reported() -> None:
    prompt = build_prompt(
        _ctx(contests=[_contest(account_id=None, account_ok=False, name="空户")])
    )
    assert "比赛 #3 参赛记录异常" in prompt
    assert "空户（contest #3）" not in prompt  # 没有账户就不进清单


def test_missing_rules_text_marks_gap() -> None:
    prompt = build_prompt(_ctx(contests=[_contest(prompt_text="", prompt_version=None)]))
    assert "规则全文未绑定（gap）" in prompt
    # 摘要仍在表里，agent 不会把一行摘要误当全文
    assert "| 十一月赛（contest #3） |" in prompt


def test_long_rules_text_is_capped_in_system_prompt() -> None:
    """长规则全文内联但设上限：超过 CONTEST_PROMPT_TEXT_MAX 截断并指向 contest_get。"""
    prompt = build_prompt(
        _ctx(contests=[_contest(prompt_text="## 规则\n" + "很长的规则。" * 2000)])
    )
    assert "很长的规则" in prompt
    assert "全文过长已截断" in prompt
    assert prompt.count("很长的规则。") <= 700  # 4000 字符上限，不随全文线性膨胀
    assert "规则全文未绑定（gap）" not in prompt


# -- 签名 / 重建键 ------------------------------------------------------------


def test_signature_changes_on_rule_version_and_account_switch() -> None:
    base = competition_signature([_contest()])
    assert base != competition_signature([_contest(prompt_version=3)])
    assert base != competition_signature([_contest(account_id=42, account_name="A4")])


def test_signature_ignores_contest_rename() -> None:
    """赛事改名只改展示文案，不动参赛关系 → 不重建会话（改名要等下个自然会话）。"""
    assert competition_signature([_contest(name="改名赛")]) == competition_signature(
        [_contest()]
    )


def test_signature_is_stable_for_live_numbers() -> None:
    """净值/名次/资金不是 system 快照，改了也不该触发重建。"""
    base = competition_signature([_contest()])
    richer = _contest()
    richer.update({"nav": 1.12, "rank": 3, "available_cash": 88_888.0})
    assert competition_signature([richer]) == base


def test_signature_changes_when_entry_disappears() -> None:
    """退赛/结算：服务端过滤后列表少一场 → 签名变 → 会话重建（规则段必须消失）。"""
    two = [_contest(), _contest(contest_id=4, name="第二场")]
    assert competition_signature(two) != competition_signature(two[:1])
    assert competition_signature([]) == ""


def test_rebuild_fingerprint_includes_competition_signature() -> None:
    me = _me()
    assert rebuild_fingerprint(me, "sig-a") != rebuild_fingerprint(me, "sig-b")
    # v7（工具全放开 · S1）：tools 段改为全量渲染，存量会话要重建一次
    # v8（工具全放开 · S2）：清掉「不在工具清单里」的旧可见性文案，同样要重建
    # v10（主动记忆第一片）：每轮追加「本轮生效配置」动态段，软配置不再靠重建感知。
    # v11（listener 2.0）：静态段加版本锚点与迁移边界，存量会话重建一次。
    # v12（listener 2.1）：已知场景先由服务端准备动态段，静态段结构不变但缓存键要换。
    # v13：m02728 比赛规则全文内联 + 比赛策略处方动态段，存量会话重建一次。
    # v14：Phase 1 平台去处方化（中性规则卡/动态段默认空），存量会话重建一次。
    # v17：旧角色设定不再进 prompt，角色卡改为工作区 ROLE.md 指针，重建一次。
    assert PROMPT_BUILD_VERSION == 17


def test_prompt_contract_version_anchor_is_in_static_section() -> None:
    """listener 2.0：静态段必须带契约版本锚点，且 major 与 listener `__version__` 对齐。

    锚点给人看（解释「为什么这一轮换了会话」），`PROMPT_BUILD_VERSION` 给缓存用（只在静态段
    真变时 +1）。两者都从同一份发布版本派生，不能各写各的。
    """
    from app.agent.listener import __version__ as listener_version

    assert PROMPT_CONTRACT_VERSION.split(".")[0] == listener_version.split(".")[0]
    prompt = build_prompt(_ctx())
    assert f"提示词契约版本 **{PROMPT_CONTRACT_VERSION}**" in prompt


def test_rebuild_fingerprint_ignores_soft_role_and_playbook_copy() -> None:
    """软文案（brief/打法名/订阅/盯盘数）不进重建指纹，交给每轮 current_config 对账。

    第一片的设计（`docs/design/agent-proactive-memory.md` §2.8）把「普通文案变更」与
    「权限/身份硬变更」拆开：改人设、改订阅、改显示名不换会话；权限边界一变必须换。
    """
    base = _me()
    copy_changed = _me(
        brief={"tagline": "进取"},
        playbook={"id": 8, "key": "momentum", "name": "追涨"},
        subscriptions={"on": ["risk.*"], "priority": 1},
        watch_count=9,
    )
    assert base != copy_changed  # 字段确实多出来了
    assert rebuild_fingerprint(base, "sig") == rebuild_fingerprint(copy_changed, "sig")
    # 权限边界一变就必须重建
    assert rebuild_fingerprint(base, "sig") != rebuild_fingerprint(
        _me(mandate={"max_position_pct": 0.1}), "sig"
    )


def test_system_section_keys_are_the_twelve() -> None:
    assert PROMPT_SECTION_KEYS == (
        "platform",
        "who",
        "owner",
        "competition",
        "role",
        "playbook",
        "capabilities",
        "workspace",
        "tools",
        "subscriptions",
        "config",
        "closing",
    )


def test_rules_summary_fallback_strips_prefix_into_table_cell() -> None:
    """老服务端只给带前缀的 `rules_summary`：剥前缀进表格，同时标「全文未绑定」。"""
    prompt = build_prompt(
        _ctx(
            contests=[
                _contest(
                    prompt_text="",
                    prompt_version=None,
                    rules_summary="- 规则摘要：单票 ≤ 20%、总仓 ≤ 60%",
                )
            ]
        )
    )
    assert "| 单票 ≤ 20%、总仓 ≤ 60% |" in prompt
    assert "- 规则摘要：" not in prompt  # 列表前缀不能混进表格单元格
    assert "规则全文未绑定（gap）" in prompt


def test_rules_summary_dict_is_ignored() -> None:
    """服务端若把 dict 直接塞进来，不能渲染成 Python repr（那是内部形状泄漏）。"""
    prompt = build_prompt(
        _ctx(contests=[_contest(prompt_text="", rules_summary={"max_position_pct": 0.2})])
    )
    assert "max_position_pct" not in prompt
    assert "规则全文未绑定（gap）" in prompt


def test_rules_summary_from_params() -> None:
    """服务端兜底摘要：四档转百分比、板块 all→不限、禁买列出。"""
    text = _rules_summary_text(
        {
            "max_position_pct": 0.2,
            "max_gross_pct": "0.6",
            "max_daily_loss_pct": 0.03,
            "max_trades_per_day": 8,
            "allow_boards": "all",
            "forbidden": ["ST", "次新"],
        }
    )
    assert "单票 ≤ 20%" in text
    assert "总仓 ≤ 60%" in text
    assert "日亏 ≤ 3%" in text
    assert "每日 ≤ 8 笔" in text
    assert "板块 不限" in text
    assert "禁买 ST、次新" in text


def test_rules_summary_handles_missing_params() -> None:
    text = _rules_summary_text(None)
    assert "单票 ≤ ?" in text
    assert "禁买 无" in text
