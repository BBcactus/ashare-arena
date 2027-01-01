"""迁移链契约测试：单头、无悬空 down_revision（不连库）。

连库的往返（upgrade → downgrade → upgrade）在 Postgres 上手工实测，见
`docs/changelog.md` 本片条目；这里只守住「链不能断、头不能分叉」这条。
"""
from __future__ import annotations

import ast
import pathlib

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _assignments(path: pathlib.Path) -> dict[str, object]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.AnnAssign | ast.Assign):
            continue
        targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if not names or names[0] not in {"revision", "down_revision"}:
            continue
        try:
            found[names[0]] = ast.literal_eval(node.value)
        except ValueError:  # pragma: no cover - 非字面量声明直接忽略
            continue
    return found


def _chain() -> tuple[dict[str, object], dict[str, set[str]]]:
    revisions: dict[str, object] = {}
    parents: dict[str, set[str]] = {}
    for path in sorted(VERSIONS.glob("*.py")):
        data = _assignments(path)
        revision = data.get("revision")
        if not isinstance(revision, str):
            continue
        revisions[revision] = data.get("down_revision")
        down = data.get("down_revision")
        if down is None:
            parents[revision] = set()
        elif isinstance(down, str):
            parents[revision] = {down}
        else:
            parents[revision] = set(down)
    return revisions, parents


def _check_constraint_names(path: pathlib.Path) -> list[tuple[int, str]]:
    """抽 `create_check_constraint` / `drop_constraint(type_="check")` 的约束名。

    返回 `(行号, 传给 op 的名字)`。名字不是字面量时跳过（无法静态判定）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        attr = node.func.attr
        if attr == "create_check_constraint":
            pass
        elif attr == "drop_constraint":
            type_kw = next((kw.value for kw in node.keywords if kw.arg == "type_"), None)
            if not (isinstance(type_kw, ast.Constant) and type_kw.value == "check"):
                continue
        else:
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant):
            continue
        if isinstance(node.args[0].value, str):
            found.append((node.lineno, node.args[0].value))
    return found


def _downgrade_unconditional_raises(path: pathlib.Path) -> list[int]:
    """`downgrade()` 函数体里直接出现的 `raise` 行号（无条件 raise）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade":
            return [stmt.lineno for stmt in node.body if isinstance(stmt, ast.Raise)]
    return []


def test_check_constraint_names_are_bare() -> None:
    """CHECK 约束两侧都传裸名，不传 `ck_<table>_<name>` 全名。

    `NAMING_CONVENTION["ck"]` 是 `ck_%(table_name)s_%(constraint_name)s`：只要传了名字，
    SQLAlchemy 就把它塞进 `%(constraint_name)s` 再补一次前缀。所以
    `op.create_check_constraint("result", "audit_log", ...)` 在库里叫
    `ck_audit_log_result`，而 `op.drop_constraint("result", ...)` 解析出来的也是这个名；
    传全名会得到 `ck_audit_log_ck_audit_log_result`——upgrade 能跑、downgrade 报错。
    """
    offenders = [
        f"{path.name}:{lineno} -> {name!r}"
        for path in sorted(VERSIONS.glob("*.py"))
        for lineno, name in _check_constraint_names(path)
        if name.startswith("ck_")
    ]
    assert not offenders, (
        "CHECK 约束要传裸名（naming_convention 会补 `ck_<table>_` 前缀），"
        f"这些传了全名：{offenders}"
    )


def test_no_dangling_down_revision() -> None:
    revisions, parents = _chain()
    dangling = {
        f"{child} -> {parent}"
        for child, downs in parents.items()
        for parent in downs
        if parent not in revisions
    }
    assert dangling == set(), f"down_revision 指向不存在的版本：{sorted(dangling)}"


def test_single_head() -> None:
    revisions, parents = _chain()
    referenced = {parent for downs in parents.values() for parent in downs}
    heads = sorted(set(revisions) - referenced)
    assert heads == ["20261317_user_session"], heads
    assert revisions["20261317_user_session"] == "20261323_retire_role_brief"
    assert revisions["20261323_retire_role_brief"] == "20261322_ab_experiments"
    assert revisions["20261322_ab_experiments"] == "20261321_contest_ecosystem"
    assert revisions["20261321_contest_ecosystem"] == "20261320_style_evaluation"
    assert revisions["20261320_style_evaluation"] == "20261319_role_cards_templates"
    assert revisions["20261319_role_cards_templates"] == "20261318_role_seed_contract"
    assert revisions["20261318_role_seed_contract"] == "20261317_agent_actions_context"
    assert revisions["20261317_agent_actions_context"] == "20261316_strategy_execution"
    assert revisions["20261316_strategy_execution"] == "20261315_strategy_gate_shadow"
    assert revisions["20261315_strategy_gate_shadow"] == "20261314_strategy_rules"
    assert revisions["20261314_strategy_rules"] == "20261313_trial_fills"
    assert revisions["20261313_trial_fills"] == "20261312_trial_budget"
    assert revisions["20261312_trial_budget"] == "20261311_trade_journal"
    assert revisions["20261311_trade_journal"] == "20261310_capability_upgrade"
    assert revisions["20261310_capability_upgrade"] == "20261310_quote_partitions"
    assert revisions["20261310_quote_partitions"] == "20261309_agenda_auto_closed"
    assert revisions["20261310_quote_partitions"] == "20261309_agenda_auto_closed"
    assert revisions["20261309_agenda_auto_closed"] == "20261308_bridge_local_state"
    assert revisions["20261308_bridge_local_state"] == "20261307_agent_autonomy"
    assert revisions["20261307_agent_autonomy"] == "20261306_model_catalog_preload"
    assert revisions["20261306_model_catalog_preload"] == "20261305_agent_model_selection"
    assert revisions["20261305_agent_model_selection"] == "20261304_chat_queue_priority"
    assert revisions["20261304_chat_queue_priority"] == "20261303_chat_queue"
    assert revisions["20261303_chat_queue"] == "20261303_run_context_usage"
    assert revisions["20261303_run_context_usage"] == "20261302_recon_rel_diff"
    assert revisions["20261302_recon_rel_diff"] == "20261301_commitment"
    assert revisions["20261300_session_digest"] == "20261299_quiet_backlog"
    assert revisions["20261301_commitment"] == "20261300_session_digest"
    assert revisions["20261299_quiet_backlog"] == "20261298_session_policy"
    assert revisions["20261298_session_policy"] == "20261297_trading_checks"
    assert revisions["20261297_trading_checks"] == "20261296_retention_indexes"
    assert revisions["20261296_retention_indexes"] == "20261295_cred_version_split"
    assert (
        revisions["20261295_cred_version_split"]
        == "20261294_credential_token_ver"
    )
    assert (
        revisions["20261294_credential_token_ver"]
        == "20261293_user_token_version"
    )
    assert (
        revisions["20261293_user_token_version"]
        == "20261293_identity_purge_indexes"
    )
    assert (
        revisions["20261293_identity_purge_indexes"]
        == "20261292_order_replaced_by"
    )
    assert (
        revisions["20261292_order_replaced_by"]
        == "20261291_auth_throttle"
    )
    assert revisions["20261291_auth_throttle"] == "20261290_order_skip_visibility"
    assert (
        revisions["20261290_order_skip_visibility"]
        == "20261289_board_rank_stale_codes"
    )
    assert revisions["20261289_board_rank_stale_codes"] == "20261288_board_rank_precision"
    assert revisions["20261288_board_rank_precision"] == "20261287_auction_pending_fix"
    assert (
        revisions["20261287_auction_pending_fix"] == "20261286_box_breakout_subs"
    )
    assert revisions["20261286_box_breakout_subs"] == "20261285_screen_live_hit"
    assert revisions["20261285_screen_live_hit"] == "20261284_room_message_dedupe"
    assert revisions["20261284_room_message_dedupe"] == "20261283_auction_settlement_id"
    assert revisions["20261283_auction_settlement_id"] == "20261282_sector_member_code_idx"
    assert revisions["20261282_sector_member_code_idx"] == "20261210_indicator_daily"
    assert revisions["20261210_indicator_daily"] == "20261281_auction_frame"
    assert revisions["20261280_auction_settled_wake"] == "20261279_auction_matching"
    assert revisions["20261281_auction_frame"] == "20261280_auction_settled_wake"
    assert revisions["20261279_auction_matching"] == "20261279_screen_request"
    assert revisions["20261279_screen_request"] == "20261278_fact_valuation"
    assert revisions["20261278_fact_valuation"] == "20261278_sec_refresh01"
    assert revisions["20261278_sec_refresh01"] == "20261277_lhb_drop_selfcheck"
    assert (
        revisions["20261277_lhb_drop_selfcheck"]
        == "20261276_binding_owner_backfill"
    )
    assert (
        revisions["20261276_binding_owner_backfill"]
        == "20261275_channel_config_surface"
    )
    assert revisions["20261275_channel_config_surface"] == "20261274_trade_rule"
    assert revisions["20261274_trade_rule"] == "20261273_agent_web_scope"
    assert revisions["20261273_agent_web_scope"] == "20261272_news_url_severity"
    assert revisions["20261272_news_url_severity"] == "20261271_oms_trigger_quote_id"
    assert (
        revisions["20261271_oms_trigger_quote_id"]
        == "20261270_contest_prompt_presets"
    )
    assert revisions["20261270_contest_prompt_presets"] == "20261269_channel_binding"
    assert revisions["20261269_channel_binding"] == "20261268_event_delivery"
    assert (
        revisions["20261268_event_delivery"]
        == "20261267_mention_subscription"
    )
    assert (
        revisions["20261267_mention_subscription"]
        == "20261266_sector_member_history"
    )
    assert revisions["20261266_sector_member_history"] == "20261265_watch_execution_merge"
    assert set(parents["20261265_watch_execution_merge"]) == {"20261264_execution_chain", "20261264_personal_watchlist"}
    assert revisions["20261264_execution_chain"] == "20261263_etl_source_merge"
    assert revisions["20261263_etl_source_merge"] == "20261262_market_data_gap"
    assert revisions["20261262_market_data_gap"] == "20261261_market_data_provenance"
    assert revisions["20261261_market_data_provenance"] == "20261260_market_source_health"
    assert revisions["20261260_market_source_health"] == "20261259_market_source_catalog"
    assert revisions["20261259_market_source_catalog"] == "20261258_leaderboard_snapshot"
    assert revisions["20261258_leaderboard_snapshot"] == "20261257_candidate_concepts"
    assert revisions["20261257_candidate_concepts"] == "20261256_agent_config_request"
    assert revisions["20261256_agent_config_request"] == "20261255_account_playbook"
    assert revisions["20261255_account_playbook"] == "20261254_quiet_news_digest"
    assert revisions["20261254_quiet_news_digest"] == "20261253_index_catalog_seed"
    assert revisions["20261253_index_catalog_seed"] == "20261252_identity_uuid_uq"
    assert revisions["20261252_identity_uuid_uq"] == "20261251_run_prompt_snapshot"
    assert revisions["20261251_run_prompt_snapshot"] == "20261250_identity_uuid"
    assert revisions["20261250_identity_uuid"] == "20261249_event_receipts"


def test_unconditional_downgrade_raise_is_registered() -> None:
    """无条件 raise 的 downgrade 必须登记进往返冒烟的白名单。

    否则 `alembic_roundtrip_smoke` 会把它当普通迁移去降级，全链往返必失败（item 294）。
    登记只给「回滚必须走快照」的迁移开口子，不是给「懒得写 downgrade」开绿灯。
    """
    from scripts.alembic_roundtrip_smoke import NON_DOWNGRADABLE_REVISIONS

    revisions, _ = _chain()
    offenders = []
    for path in sorted(VERSIONS.glob("*.py")):
        raises = _downgrade_unconditional_raises(path)
        revision = _assignments(path).get("revision")
        if raises and revision not in NON_DOWNGRADABLE_REVISIONS:
            offenders.append(f"{path.name}:{raises[0]} ({revision})")
    assert not offenders, (
        "downgrade() 里无条件 raise 的迁移必须登记到 "
        f"scripts.alembic_roundtrip_smoke.NON_DOWNGRADABLE_REVISIONS：{offenders}"
    )
    for revision, reason in NON_DOWNGRADABLE_REVISIONS.items():
        assert revision in revisions, f"白名单里有不存在的 revision：{revision}"
        assert reason.strip(), f"白名单缺原因：{revision}"


def test_prompt_subscriptions_sits_on_agent_capabilities() -> None:
    """item 273 S2：回填两条默认订阅（只追加 jsonb 数组元素，不动表结构）。"""
    revisions, _ = _chain()
    assert revisions["20261245_promptsub01"] == "20261244_agentcaps01"


def test_event_catalog_cleanup_sits_on_prompt_subscriptions() -> None:
    """item 288 片1：事件目录收敛，从存量订阅剔掉 9 个死事件（纯 UPDATE，不加列）。"""
    revisions, _ = _chain()
    assert revisions["20261246_catclean01"] == "20261245_promptsub01"
    assert revisions["20261247_subscription_skips"] == "20261246_catclean01"
    assert revisions["20261248_news_batch"] == "20261247_subscription_skips"
    assert revisions["20261249_event_receipts"] == "20261248_news_batch"


def test_account_rules_sits_on_sector_flow_tick() -> None:
    """item 275 S1：capital_account 加账户级规则 7 列，挂在链尾（water01 之后，只加列）。"""
    revisions, _ = _chain()
    assert revisions["20261243_rules01"] == "20261242_water01"


def test_agent_capabilities_override_sits_on_account_rules() -> None:
    """item 274 片5：agent 加能力覆盖列，挂在链尾（rules01 之后，只加一列）。"""
    revisions, _ = _chain()
    assert revisions["20261244_agentcaps01"] == "20261243_rules01"


def test_context_session_id_sits_on_watch_price() -> None:
    """item 243 S1b：run_prompt 加 context_session_id，挂在链尾（只加列 + 索引）。"""
    revisions, _ = _chain()
    assert revisions["20261238_ctxsession01"] == "20261237_watchprice01"


def test_memory_file_sits_on_context_session() -> None:
    """item 243 S4：新表 agent_memory_file，接在 context_session 之后（只加表）。"""
    revisions, _ = _chain()
    assert revisions["20261239_memfile01"] == "20261238_ctxsession01"


def test_agent_output_sits_on_memory_file() -> None:
    """item 243 S5：新表 agent_output，接在 memfile 之后（只加表）。"""
    revisions, _ = _chain()
    assert revisions["20261240_output01"] == "20261239_memfile01"


def test_proactive_glance_sits_on_agent_output() -> None:
    """item 265：订阅回填（无 DDL），挂在链尾（agent_output 之后）。"""
    revisions, _ = _chain()
    assert revisions["20261241_glance01"] == "20261240_output01"


def test_sector_flow_tick_sits_on_proactive_glance() -> None:
    """item 270：盘中逐只资金流快照表 sector_flow_tick，挂在链尾（glance01 之后，只加表）。"""
    revisions, _ = _chain()
    assert revisions["20261242_water01"] == "20261241_glance01"


def test_channel_skill_version_sits_on_agent_task() -> None:
    """item 199：bridge_channel 加 skill_version，挂在 agent_task 之后（只加列，不改历史迁移）。"""
    revisions, _ = _chain()
    assert revisions["20261230_skillver01"] == "20261229_agent_task"


def test_watch_item_add_price_sits_on_driftalign() -> None:
    """自选创建时快照三列：接在 20261236_driftalign01 之后（只加列，不改历史迁移）。"""
    revisions, _ = _chain()
    assert revisions["20261237_watchprice01"] == "20261236_driftalign01"


def test_acp_reuse_sits_on_skill_version() -> None:
    """item 202：agent_conversation 加 acp_reuse_enabled，挂在链尾（只加列）。"""
    revisions, _ = _chain()
    assert revisions["20261231_acpreuse01"] == "20261230_skillver01"


def test_limit_queue_sits_on_acp_reuse() -> None:
    """item 209：oms_order 加贴板排队四列，挂在 acp 会话复用之后（只加列）。"""
    revisions, _ = _chain()
    assert revisions["20261232_limitqueue01"] == "20261231_acpreuse01"


def test_playbook_owner_sits_on_role_owner() -> None:
    revisions, _ = _chain()
    assert revisions["20261124_playbook_owner"] == "20261211_candidates_ratio"


def test_account_equity_daily_sits_on_playbook_owner() -> None:
    revisions, _ = _chain()
    assert revisions["20261212_account_equity_daily"] == "20261124_playbook_owner"


def test_chat_recall_actor_sits_on_account_equity_daily() -> None:
    revisions, _ = _chain()
    assert revisions["20261213_chat_recall_actor"] == "20261212_account_equity_daily"


def test_agent_held_quota_sits_on_chat_recall_actor() -> None:
    revisions, _ = _chain()
    assert revisions["20261213_agent_held_quota"] == "20261213_chat_recall_actor"


def test_role_preset_subs_sits_on_agent_held_quota() -> None:
    revisions, _ = _chain()
    assert revisions["20261214_role_preset_subs"] == "20261213_agent_held_quota"


def test_role_kind_sits_on_run_token_usage() -> None:
    revisions, _ = _chain()
    assert revisions["20261227_role_kind"] == "20261226_run_token_usage"


def test_agent_playbook_link_sits_on_role_preset_subs() -> None:
    revisions, _ = _chain()
    assert revisions["20261215_agent_playbook_link"] == "20261214_role_preset_subs"


def test_room_digest_window_sits_on_room_reply_mode() -> None:
    revisions, _ = _chain()
    assert revisions["20261229_room_digest_window"] == "20261228_room_reply_mode"


def test_drift_align_sits_on_sysprompt() -> None:
    """item 230：两列 user_id 升 BigInteger + 两块比例收窄到 Numeric(7,4)，挂在链尾（只改类型）。"""
    revisions, _ = _chain()
    assert revisions["20261236_driftalign01"] == "20261235_sysprompt01"


def test_trigger_quote_identity_sits_on_contest_prompt_presets() -> None:
    """串号事故复盘：oms_order_trigger 补 last_quote_code/source/prev_close 三列。"""
    revisions, _ = _chain()
    assert (
        revisions["20261271_oms_trigger_quote_id"]
        == "20261270_contest_prompt_presets"
    )
