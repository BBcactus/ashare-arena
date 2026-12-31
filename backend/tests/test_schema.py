"""表结构契约测试：ORM 模型必须与 `docs/data-model.md` 的口径一致。

不连库：只校验 `Base.metadata`，所以能在 CI 里裸跑；连库的迁移校验用 `alembic check`。
"""
from __future__ import annotations

from sqlalchemy import Numeric

from app.shared.infra.db import Base, import_all_models

import_all_models()

EXPECTED_TABLES = {
    # 横切
    "audit_log",
    "config",
    # 系统调度：任务执行历史（见 docs/admin-console.md §3.8）
    "task_run",
    # 事件中枢
    "event",
    "news_batch_event",
    "subscription_skip",
    "wake_policy",
    "wake_queue",
    "run_record",
    "run_prompt",
    # agent 一句话选股请求（S4）
    "screen_request",
    # marketdata
    "securities",
    "dim_stock_status_history",
    "kline_daily",
    "index_kline",
    "quote_tick",
    "quote_book",
    "zt_pool",
    "zt_reason",
    "zb_pool",
    "dt_pool",
    "sprint_pool",
    "sector_daily",
    "sector_flow_daily",
    "sector_member",
    "sector_member_snapshot",
    "sector_member_snapshot_batch",
    "sector_daily_local",
    "sector_meta",
    "sector_flow_recon",
    "sector_flow_tick",
    "news",
    "lhb_record",
    "lhb_seat",
    "lhb_org",
    "lhb_stock_stat",
    "lhb_market_stat",
    "lhb_seat_stats",
    "lhb_seat_alias",
    "lhb_alias_seat",
    "lhb_alias_profile",
    "auction_daily",
    "auction_frame",
    # marketdata · 合一源注册表 + 源级健康快照（P1 / P2，配置态与运行态，不带 ingested_at）
    "market_source",
    "market_source_capability",
    "market_source_health",
    "market_data_gap",
    # marketdata · 历史口径补齐
    "emotion_daily",
    "seal_snapshot",
    "kline_minute",
    "stock_theme",
    "theme_daily",
    "stock_flow",
    "fact_valuation",
    "margin_trade_daily",
    "pool_flow",
    "index_meta",
    "overseas_kline",
    "market_intraday",
    # analysis（龙头候选池：涨停池打分派生表，覆盖式写入）
    "candidates",
    # analysis（P1 指标物化表的分区父表：列由注册表生成，子表由 env.py 按
    # pg_inherits 过滤、不进 metadata；见 app/analysis/infrastructure/indicator_table.py）
    "fact_indicator_daily",
    # analysis（盘中选股命中事实，S1；读写仍走 live_screen_store 的 Core 投影）
    "screen_live_hit",
    # strategy（Role 授权对象 + Playbook 打法模板 + 版本快照）
    "playbook",
    "playbook_version",
    "role",
    # strategy（交易日志与复盘，item 631/632）
    "trade_journal",
    "trade_journal_review",
    # strategy（试验预算 + 事件/成交归属，item 635）
    "trial_budget",
    "trial_budget_event",
    "trial_budget_trade",
    # strategy（声明式盘中策略执行层：规则/版本/开关/回放门槛/影子观察/信号/
    # 代码与日级状态/跳过统计/成交/持仓，item 637–642）
    "strategy_rule",
    "strategy_rule_version",
    "strategy_account_switch",
    "strategy_replay_gate",
    "strategy_shadow_observation",
    "strategy_signal",
    "strategy_code_state",
    "strategy_daily_state",
    "strategy_skip_stat",
    "strategy_fill",
    "strategy_position",
    # trading
    "capital_account",
    "oms_order",
    "oms_order_trigger",
    "oms_order_reject",
    "oms_trade",
    "oms_auction_settlement",
    "oms_position",
    "oms_ledger",
    "user_capital",
    "capital_transfer",
    "oms_roll",
    "risk_breaker",
    "agent_account_binding",
    # 日终权益快照（日历两种盈亏口径的唯一数据源）
    "account_equity_daily",
    # identity（身份接入）
    "identity_uuid_map",
    "principal",
    "agent",
    "agent_playbook_link",
    # agent 平台能力升级台账（心跳观测/送达，无 ingested_at）
    "agent_capability_upgrade",
    # agent 申请换配置的审批台账（D4）
    "agent_config_request",
    "apikey",
    "pairing_code",
    "principal_session",
    "bridge_channel",
    "user_account",
    # 用户会话撤销锚点 + refresh 摘要（item 224）
    "user_session",
    # 认证节流（VULN-05：登录失败锁定 / 注册限流）
    "auth_throttle",
    # 管理后台（identity 领域扩展）
    "admin_role",
    "admin_user",
    "admin_session",
    # agent（编排：外置大脑）
    "desk",
    "agenda_item",
    "note",
    "plan",
    "chat_message",
    "agent_conversation",
    "agent_conversation_events",
    "agent_model_selection",
    "watch_item",
    # 记忆文件的服务端快照（item 243 S4；本地文件为准，这里只镜像）
    "agent_memory_file",
    # agent 产出的服务端索引 + 正文快照（item 243 S5）
    "agent_output",
    # 会话摘要水位与条目（主动记忆第二片）
    "agent_session_digest",
    "agent_session_digest_item",
    # 跨轮承诺与只读工具授权引用（盘前承诺）
    "agent_commitment",
    "agent_readonly_tool",
    # 平台话语动作台账与上下文投递账本（闭环 Phase 1/2）
    "agent_utterance_action",
    "agent_context_delivery",
    "agent_style_snapshot",
    "mentor_benchmark_profile",
    "autonomy_experiment_assignment",
    "contest_ecosystem_snapshot",
    # 群聊房间：房间/成员/消息，消息时间即 created_at（无 ingested_at）
    "chat_room",
    "chat_room_member",
    "chat_room_message",
    "chat_room_attachment",
    "dm_attachment",
    # 单聊已读游标（DM 未读数）
    "chat_dm_read",
    # 对话持久队列（单聊/群聊排队、幂等/取消/重试；created_at/updated_at）
    "chat_queue_item",
    # agent 任务板（item 111 / S5）
    "agent_task",
    # competition（竞技）
    "contest",
    "contest_entry",
    "contest_prompt_preset",
    "agent_record",
    "leaderboard_snapshot",
    # notification（人侧站内信）
    "notification",
    # 事件驱动通道（S1 投递账本 + S2 外部 IM 绑定/身份）
    "event_delivery",
    "channel_binding",
    "channel_identity",
    # 渠道配置面（B 口径）：应用凭据加密入库 + owner 配对码
    "channel_app",
    "channel_link_code",
    # agent 自设交易规则（片 B）
    "trade_rule",
}

# 每一张行情表都必须带 ingested_at（双时间戳铁律，docs/time-semantics.md）
MARKETDATA_TABLES = EXPECTED_TABLES - {
    "agent_config_request",
    "news_batch_event",
    "subscription_skip",
    "audit_log",
    "config",
    "task_run",
    "event",
    "wake_policy",
    "wake_queue",
    "run_record",
    "run_prompt",
    # 一句话选股请求（业务状态表，不是行情时序）
    "screen_request",
    # 指标物化派生表的「入库时刻」是 computed_at（物化批跑时刻），不是采集口径
    "fact_indicator_daily",
    # 比赛模板是配置态（管理员维护），不是行情时序
    "contest_prompt_preset",
    # 源目录与源级健康是配置态/运行态（updated_at 即采集时点），不是行情时序
    "market_source",
    "market_source_capability",
    "market_source_health",
    "market_data_gap",
    # trading 表有自己的时间列（submitted_at/traded_at/created_at），无 ingested_at
    "capital_account",
    "oms_order",
    "oms_order_trigger",
    "oms_order_reject",
    "oms_trade",
    "oms_auction_settlement",
    "oms_position",
    "oms_ledger",
    "user_capital",
    "capital_transfer",
    "oms_roll",
    "risk_breaker",
    "agent_account_binding",
    "account_equity_daily",
    "identity_uuid_map",
    # identity / agent 表由各自领域管理（无 ingested_at）
    "principal",
    "agent",
    "agent_playbook_link",
    # 能力升级台账由心跳 observed_at 记录观测时刻，无采集口径
    "agent_capability_upgrade",
    "apikey",
    "pairing_code",
    "principal_session",
    "bridge_channel",
    "user_account",
    "user_session",
    "auth_throttle",
    "admin_role",
    "admin_user",
    "admin_session",
    "desk",
    "agenda_item",
    "note",
    "plan",
    "chat_message",
    # agent 对话事件表用 created_at（事件时间即写入时间），无 ingested_at
    "agent_conversation",
    "agent_conversation_events",
    # 模型选择/观测是 agent 配置/运行态（created_at/observed_at 即写入时间），无采集口径
    "agent_model_selection",
    # 记忆快照是 agent 自己的文件，updated_at 即写入时间，没有外部采集口径
    "agent_memory_file",
    # 产出的 as_of 由 agent 报（内容对应的市场时点），不来自采集器
    "agent_output",
    # 摘要水位/条目按写入时刻记时间，无外部采集口径
    "agent_session_digest",
    "agent_session_digest_item",
    # 承诺配置与工具授权是 agent 自述/owner 授权，用 created_at 记录写入
    "agent_commitment",
    "agent_readonly_tool",
    "agent_utterance_action",
    "agent_context_delivery",
    "agent_style_snapshot",
    "mentor_benchmark_profile",
    "autonomy_experiment_assignment",
    "contest_ecosystem_snapshot",
    "watch_item",
    # 群聊房间同属 agent 领域，消息用 created_at
    "chat_room",
    "chat_room_member",
    "chat_room_message",
    "chat_room_attachment",
    "dm_attachment",
    "chat_dm_read",
    # 服务端对话队列用 created_at/updated_at（写入时间），不是行情采集
    "chat_queue_item",
    # agent 任务板（item 111 / S5）
    "agent_task",
    # competition 表按赛期归档，无 ingested_at
    "contest",
    "contest_entry",
    "agent_record",
    "leaderboard_snapshot",
    # strategy 模板表用 created_at/updated_at（配置类数据，不是行情）
    "playbook",
    "role",
    # strategy 版本/日志/预算/执行记录用各自的业务时间列，无 ingested_at
    "playbook_version",
    "trade_journal",
    "trade_journal_review",
    "trial_budget",
    "trial_budget_event",
    "trial_budget_trade",
    "strategy_rule",
    "strategy_rule_version",
    "strategy_account_switch",
    "strategy_replay_gate",
    "strategy_shadow_observation",
    "strategy_signal",
    "strategy_code_state",
    "strategy_daily_state",
    "strategy_skip_stat",
    "strategy_fill",
    "strategy_position",
    # notification 是站内信，用 created_at（写入即发生），无 ingested_at
    "notification",
    # 通道账本是平台内部状态（created_at/updated_at 即写入时间），无采集口径
    "event_delivery",
    "channel_binding",
    "channel_identity",
    "channel_app",
    "channel_link_code",
    # agent 自设交易规则（片 B）：创建/更新时间即写入时间，无采集口径
    "trade_rule",
}


def test_all_tables_registered() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_marketdata_tables_carry_ingested_at() -> None:
    missing = [
        name
        for name in MARKETDATA_TABLES
        if "ingested_at" not in Base.metadata.tables[name].c
    ]
    assert missing == [], f"缺少 ingested_at：{missing}"


def test_precision_convention() -> None:
    kline = Base.metadata.tables["kline_daily"].c
    assert (kline["open"].type.precision, kline["open"].type.scale) == (10, 3)  # 价格
    assert (kline["amount"].type.precision, kline["amount"].type.scale) == (18, 2)  # 金额
    assert (kline["change_pct"].type.precision, kline["change_pct"].type.scale) == (7, 4)
    assert isinstance(kline["open"].type, Numeric)


def test_kline_stores_raw_prices_and_adjusted_derivatives() -> None:
    """主列是不复权原价（真实成交价，可审计），前复权是派生列、允许 NULL。"""
    kline = Base.metadata.tables["kline_daily"].c
    for col in ("open", "high", "low", "close"):
        assert kline[col].nullable is False, f"{col} 是真实成交价，不能缺"
        assert kline[col].type.precision == 10
    for col in ("adj_open", "adj_high", "adj_low", "adj_close"):
        assert kline[col].nullable is True, f"{col} 在源侧算成 0/负数时为 NULL"


def test_event_dedupe_key_is_unique() -> None:
    event = Base.metadata.tables["event"]
    uniques = {
        tuple(sorted(c.name for c in constraint.columns))
        for constraint in event.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert ("dedupe_key",) in uniques


def test_timestamps_are_timezone_aware() -> None:
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if column.name in {"as_of", "ingested_at", "created_at", "ts"}:
                assert column.type.timezone is True, f"{table.name}.{column.name} 必须 timestamptz"


# 时序大表用自然复合主键，不养 `id` 代理列（见 models 模块 docstring）：
# kline_daily 单表就是 1800 万行级，多一个 id 索引 = 多一棵同规模的树。
NATURAL_PK = {
    "kline_daily": ("code", "trade_date"),
    "index_kline": ("code", "trade_date"),
    "quote_tick": ("code", "ts"),
    "quote_book": ("code", "ts"),
    "zt_pool": ("code", "trade_date"),
    "zb_pool": ("code", "trade_date"),
    "dt_pool": ("code", "trade_date"),
    "sprint_pool": ("code", "trade_date"),
    "auction_daily": ("code", "trade_date"),
    "auction_frame": ("code", "trade_date", "captured_at"),
    "sector_daily": ("board_code", "kind", "trade_date"),
}


def test_big_tables_use_natural_composite_pk() -> None:
    for name, expected in NATURAL_PK.items():
        table = Base.metadata.tables[name]
        pk = tuple(column.name for column in table.primary_key.columns)
        assert pk == expected, f"{name} 主键应为 {expected}，实际 {pk}"
        assert "id" not in table.c, f"{name} 不该再有 id 代理列（白养一棵索引）"


def test_pool_tables_index_trade_date_and_rank() -> None:
    zt = Base.metadata.tables["zt_pool"]
    indexes = {index.name: [c.name for c in index.columns] for index in zt.indexes}
    assert indexes["ix_zt_pool_trade_date"] == ["trade_date"]
    assert indexes["ix_zt_pool_date_days"] == ["trade_date", "limit_days"]


def test_wake_queue_dedupes_event_per_agent() -> None:
    wake_queue = Base.metadata.tables["wake_queue"]
    uniques = {
        tuple(sorted(c.name for c in constraint.columns))
        for constraint in wake_queue.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }
    assert ("agent_id", "event_id") in uniques, "同一事件不能对同一 agent 重复入队"


def test_screen_live_hit_matches_migration_ddl() -> None:
    """item 101：metadata 与迁移 20261285 的 DDL 对齐，`alembic check` 才不报 remove。"""
    table = Base.metadata.tables["screen_live_hit"]
    assert tuple(c.name for c in table.primary_key.columns) == (
        "trade_date",
        "pattern",
        "code",
    )
    assert "ix_screen_live_hit_board" in {index.name for index in table.indexes}
    assert table.c.is_st.nullable is False
    assert table.c.hit_count.nullable is False
    assert table.c.event_published_at.nullable is True


def test_fact_indicator_daily_parent_registered() -> None:
    """item 101：分区父表进 metadata；子表由 env.py 按 pg_inherits 过滤。"""
    table = Base.metadata.tables["fact_indicator_daily"]
    assert tuple(c.name for c in table.primary_key.columns) == ("trade_date", "code")
    assert table.c.trade_date.nullable is False
    assert table.c.ma5.nullable is True
    # 列由注册表生成，注册一个指标不迁移就会在这里/ alembic check 里暴露。
    assert "ma5" in table.c and "box_days_60" in table.c


def test_quote_detail_tables_are_range_partitioned_on_ts():
    from app.marketdata.infrastructure.models import QuoteBook, QuoteTick

    for model in (QuoteTick, QuoteBook):
        assert dict(model.__table__.kwargs).get("postgresql_partition_by") == "RANGE (ts)"

