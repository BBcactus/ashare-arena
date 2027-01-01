"""ashare-arena 后端入口。

目录结构（DDD 四层 + 9 领域，详见 backend/CLAUDE.md）：
  core/        —— 配置、日志、依赖注入
  shared/      —— 共享内核：kernel / security(防护层) / infra / events(事件中枢)
  marketdata/  —— 市场数据（数据源适配器，统一数据标准可切换源）
  analysis/    —— 分析（板块水位 / 情绪态 / 题材归因）
  strategy/    —— 策略（Role / Playbook / Plan）
  trading/     —— 交易（订单状态机 + 风控）
  agent/       —— 编排（Agent Bridge + MCP Server + 订阅/唤醒）
  identity/    —— 身份接入（pairing / apikey 认证授权配额）
  competition/ —— 竞技（赛制 / 战绩 / 排行榜）
  system/      —— 系统调度（dispatcher + 定时任务）
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.types import ASGIApp

from app.agent.api.admin_agent_routes import router as admin_agent_router
from app.agent.api.admin_context_routes import router as admin_context_router
from app.agent.api.admin_memory_routes import router as admin_memory_router
from app.agent.api.admin_prompt_routes import router as admin_prompt_router
from app.agent.api.calendar_routes import router as calendar_router
from app.agent.api.commitment_routes import router as commitment_router
from app.agent.api.experiment_routes import (
    agent_router as agent_autonomy_experiment_router,
)
from app.agent.api.experiment_routes import router as admin_experiment_router
from app.agent.api.listener_routes import router as listener_router
from app.agent.api.mcp_http import McpPathMiddleware
from app.agent.api.mcp_http import account_app as account_mcp_app
from app.agent.api.mcp_http import app as mcp_app
from app.agent.api.mcp_http import lifespan as mcp_lifespan
from app.agent.api.rooms_routes import router as rooms_router
from app.agent.api.routes import router as agent_router
from app.agent.api.screen_routes import router as screen_router
from app.agent.api.style_routes import router as style_router
from app.agent.api.tasks_routes import router as tasks_router
from app.agent.application.attachment_cleanup import PurgeOrphanAttachments
from app.agent.application.attachments import AttachmentStore
from app.agent.application.chat_queue import recover_chat_queues
from app.agent.application.commitments import VerifyCommitments
from app.agent.application.context_cleanup import PurgeAgentContext
from app.agent.application.housekeeping import DispatchMemoryHousekeeping
from app.agent.application.screen_requests import ExpireScreenRequests
from app.agent.application.session_digest import RunSessionDigests
from app.agent.application.style_evaluation import ComputeStyleSnapshots
from app.agent.application.trading_review import DispatchTradingReview
from app.agent.application.wake import (
    AgendaDispatcher,
    ExpirePlans,
    RemindOverdueAgenda,
)
from app.agent.application.watch_evaluator import EvaluateWatches
from app.agent.application.watchlist import PurgeExpiredWatches
from app.agent.infrastructure.attachment_cleanup_repository import (
    SqlAttachmentCleanupRepository,
)
from app.agent.infrastructure.commitment_repository import (
    SqlCommitmentEvidenceRepository,
)
from app.agent.infrastructure.context_cleanup_repository import (
    SqlContextCleanupRepository,
)
from app.agent.infrastructure.local_tools import ensure_local_tools_entry
from app.agent.infrastructure.screen_request_repository import (
    SqlScreenRequestRepository,
)
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.agent.infrastructure.trading_review_repository import (
    SqlTradingReviewRepository,
)
from app.agent.infrastructure.watch_events import (
    MarketWatchPoolAdapter,
    MarketWatchSealAdapter,
    MarketWatchSectorAdapter,
    MarketWatchStockFactsAdapter,
    MarketWatchVolumeRatioAdapter,
)
from app.agent.infrastructure.watch_quotes import MarketWatchQuoteAdapter
from app.agent.infrastructure.watch_stream import MarketWatchStreamAdapter
from app.agent.infrastructure.watch_subjects import (
    MarketWatchBreadthAdapter,
    MarketWatchIndexAdapter,
)
from app.analysis.api.routes import router as analysis_router
from app.analysis.application.materialize_indicators import (
    FIRST_RUN_BACKFILL_DAYS,
    MaterializeIndicators,
)
from app.analysis.application.purge_screen_live_hits import PurgeScreenLiveHits
from app.analysis.application.scan_live_screen import ScanLiveScreen
from app.analysis.application.scoring import RefreshCandidates, rescore_candidates_after_lhb
from app.analysis.domain.live_patterns import LiveThresholds
from app.analysis.infrastructure.indicator_repository import SqlIndicatorStore
from app.analysis.infrastructure.live_screen_store import SqlLiveScreenStore
from app.analysis.infrastructure.repository import (
    SqlCandidateRepository,
    SqlCandidateSource,
    SqlLhbBackfillRepository,
)
from app.competition.api.admin_routes import router as admin_contest_router
from app.competition.api.ecosystem_routes import router as ecosystem_router
from app.competition.api.routes import router as competition_router
from app.competition.application.contest_autonomy import (
    ContestCatchupScan,
    ContestSessionClose,
    ContestSessionOpen,
    register_contest_catchup_jobs,
)
from app.competition.application.contest_ecosystem import EvaluateContestEcosystem
from app.competition.application.contests import AdvanceContestPhases, ScanContestBusts
from app.competition.domain.models import ContestStatus
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.ecosystem_repository import (
    SqlContestEcosystemRepository,
)
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.auth_config import (
    cors_allow_credentials,
    validate_auth_settings,
)
from app.core.config import (
    settings,
    validate_request_body_settings,
    validate_server_limit_settings,
)
from app.core.middleware import SecurityHeadersMiddleware, TraceMiddleware
from app.core.openapi_security import apply_openapi_security, openapi_paths
from app.core.request_body_limit import RequestBodyLimitMiddleware
from app.core.route_auth_precheck import RouteAuthPrecheckMiddleware
from app.identity.api.admin_admin_routes import router as admin_admin_router
from app.identity.api.admin_routes import router as admin_router
from app.identity.api.admin_user_routes import router as admin_user_router
from app.identity.api.routes import router as identity_router
from app.identity.api.user_routes import router as user_router
from app.identity.application.admin_auth import AdminAuthPolicy, ensure_bootstrap_admin
from app.identity.application.listener_watch import WatchListeners
from app.identity.application.proactive_glance import ProactiveGlance
from app.identity.application.user_sessions import PurgeExpiredUserSessions
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.identity.infrastructure.session_repository import SqlUserSession
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.throttle import SqlAuthThrottle
from app.marketdata.api.routes import router as market_router
from app.marketdata.application.collect_auction import CollectAuction
from app.marketdata.application.collect_auction_process import CollectAuctionProcess
from app.marketdata.application.collect_daily_kline import KLINE_TASK_BUDGET_SECONDS
from app.marketdata.application.collect_news import CollectNews
from app.marketdata.application.collect_quote_stream import (
    CollectQuoteStream,
    QuoteStreamRunner,
    QuoteStreamSequencer,
    QuoteStreamStats,
)
from app.marketdata.application.collect_snapshot import CollectQuoteSnapshot
from app.marketdata.application.market_feed import publish_market_slot
from app.marketdata.application.purge_auction_frames import PurgeAuctionFrames
from app.marketdata.application.purge_market_intraday import PurgeMarketIntraday
from app.marketdata.application.purge_quote_details import PurgeQuoteDetails
from app.marketdata.application.purge_sector_flow_ticks import PurgeSectorFlowTicks
from app.marketdata.application.purge_sector_member_snapshots import (
    PurgeSectorMemberSnapshots,
)
from app.marketdata.application.sector_history import RebuildLocalSectorHistory
from app.marketdata.application.source_health import ProbeSourceHealth
from app.marketdata.application.sync_daily_tables import SyncMarketIntraday
from app.marketdata.application.sync_valuation import SyncValuation
from app.marketdata.domain.news_severity import parse_news_severity_rules
from app.marketdata.domain.quote_stream import QuoteStreamRing
from app.marketdata.domain.snapshot import (
    SCOPE_ACTIVE,
    SCOPE_ORDER,
    SCOPE_POSITION,
    SCOPE_WATCH,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.marketdata.infrastructure.container import MarketDataContainer
from app.marketdata.infrastructure.lhb_seed import seed_lhb_reference
from app.marketdata.infrastructure.probe import MarketSourceProber
from app.marketdata.infrastructure.quote_snapshot_repository import (
    SqlQuoteSnapshotRepository,
)
from app.marketdata.infrastructure.quote_stream import FileQuoteStreamSeqStore
from app.marketdata.infrastructure.snapshot_scope import CompositeSnapshotScope
from app.marketdata.infrastructure.source_catalog_seed import seed_source_catalog
from app.marketdata.infrastructure.stream_config import (
    build_stream_signal_config,
    build_subscription_limits,
)
from app.marketdata.infrastructure.stream_subscriptions import (
    InMemoryStreamSubscriptionRegistry,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.notification.api.admin_routes import router as admin_notification_router
from app.notification.api.channel_admin_routes import (
    router as admin_channel_router,
)
from app.notification.api.channel_agent_routes import (
    owner_router as owner_agent_channel_router,
)
from app.notification.api.channel_agent_routes import (
    router as admin_agent_channel_router,
)
from app.notification.api.channel_routes import router as channel_router
from app.notification.api.routes import router as notification_router

# 通知分发钩子在模块 import 时注册到事件中枢（见 notification/application/dispatch.py）
from app.notification.application import channels as _notification_channels  # noqa: F401
from app.notification.application import dispatch as _notification_dispatch  # noqa: F401
from app.notification.application.channel_apps import resolve as resolve_channel_app
from app.notification.application.outbound import DispatchDeliveries
from app.notification.domain.channels import FEISHU_CHANNEL

# 飞书出站 handler 在模块 import 时注册到 dispatcher（见 infrastructure/feishu_outbound.py）
from app.notification.infrastructure import feishu_outbound as _feishu_outbound  # noqa: F401
from app.shared.audit.context import (
    client_meta_from_request,
    reset_client_meta,
    set_client_meta,
)
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.api.admin_events_routes import router as admin_events_router
from app.shared.events.api.routes import router as events_router
from app.shared.events.api.subscription_routes import router as subscription_router
from app.shared.events.application.publish import PublishEvent
from app.shared.events.application.purge_event_deliveries import PurgeEventDeliveries
from app.shared.events.application.wake import (
    ReapOrphanWakes,
    ReapStaleClaims,
    ReapTimeouts,
)
from app.shared.events.domain.market_feed import session_window, slot_due
from app.shared.events.domain.timeouts import TaskKind, TimeoutPolicy
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.infra.logging import install_cooldown_summary
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError
from app.shared.kernel.proxy_trust import trusts_forwarded_headers
from app.shared.kernel.time import is_continuous_trading, is_open_auction, now_cn, now_utc
from app.shared.net.loop_errors import install_loop_exception_handler
from app.strategy.api.routes import router as strategy_router
from app.strategy.api.rule_routes import router as strategy_rule_router
from app.strategy.application.rule_live import StrategyRuleLiveExecutor
from app.strategy.application.rule_runner import StrategyRuleRunner
from app.strategy.infrastructure.seed import seed_presets
from app.system.api.admin_audit_routes import router as admin_audit_router
from app.system.api.admin_config_routes import router as admin_config_router
from app.system.api.admin_data_health_routes import router as admin_data_health_router
from app.system.api.admin_datasource_routes import router as admin_datasource_router
from app.system.api.admin_tasks_routes import router as admin_tasks_router
from app.system.api.routes import router as system_router
from app.system.application.daily_data_health import RunDailyDataHealth
from app.system.application.data_freshness import CheckDataFreshness
from app.system.application.data_health import GetDataHealth
from app.system.application.datasources import CollectionSwitch
from app.system.application.pulse import PulseEngine
from app.system.application.scheduler import DataScheduler
from app.system.application.tasks import TaskSwitch
from app.system.domain.datasource import CONFIG_GROUP
from app.system.domain.task import CONFIG_GROUP as TASK_CONFIG_GROUP
from app.system.domain.task import DAILY_RETRY_BACKOFF_SECONDS, MATCHER_TASK_NAME
from app.system.infrastructure.config_repository import SqlConfigRepository
from app.system.infrastructure.data_health_repository import SqlDataHealthRepository
from app.system.infrastructure.ops_probe import SqlOpsProbe
from app.system.infrastructure.task_run_repository import (
    SqlTaskRunRecorder,
    orphan_run_after_for,
)
from app.trading.api.admin_account_routes import router as admin_account_router
from app.trading.api.admin_risk_routes import router as admin_risk_router
from app.trading.api.binding_routes import router as binding_router
from app.trading.api.capital_routes import router as capital_router
from app.trading.api.routes import router as trading_router
from app.trading.api.rules_routes import router as rules_router
from app.trading.application.auction import SettleOpenAuction
from app.trading.application.equity_daily import SnapshotDailyEquity
from app.trading.application.mandate import record_day_start_equity
from app.trading.application.matching import roll_t1
from app.trading.application.orders import expire_open_orders
from app.trading.application.selfcheck import RunSelfCheck
from app.trading.infrastructure.container import TradingContainer
from app.trading.infrastructure.selfcheck import build_selfcheck_probes

logger = logging.getLogger(__name__)


async def _load_routing_mode(settings) -> str:
    """读 `config` 表里的 `marketdata.routing_mode`（后台切源落的值）；坏值按 env 默认。"""
    key = "marketdata.routing_mode"
    try:
        async with session_scope() as session:
            entries = await SqlConfigRepository(session).list_entries("marketdata")
    except Exception:  # 启动期降级：按 env 默认跑
        logger.warning("读取路由模式失败，按 env 默认运行", exc_info=True)
        return getattr(settings, "source_routing_mode", "legacy")
    for entry in entries:
        if getattr(entry, "key", None) == key:
            value = str(getattr(entry, "value", "") or "").strip().lower()
            if value in {"legacy", "routed"}:
                return value
    return getattr(settings, "source_routing_mode", "legacy")


async def _load_datasource_switch() -> CollectionSwitch:
    """启动时从 `config` 表灌一次采集开关；数据库未起则全部按默认（开）。

    读失败不该拖垮后台启动：开关的真相仍在配置表里，页面读取时会再取一次。
    """
    try:
        async with session_scope() as session:
            entries = await SqlConfigRepository(session).list_entries(CONFIG_GROUP)
    except Exception:  # 启动期降级：按注册表默认值跑
        logger.warning("读取采集开关失败，按默认值运行", exc_info=True)
        return CollectionSwitch()
    return CollectionSwitch.from_entries(entries)


async def _load_task_switch() -> TaskSwitch:
    """启动时从 `config` 表灌一次任务开关（`task.<slug>.enabled`）；读失败按默认全开。"""
    try:
        async with session_scope() as session:
            entries = await SqlConfigRepository(session).list_entries(TASK_CONFIG_GROUP)
    except Exception:  # 启动期降级：按注册表默认值跑
        logger.warning("读取任务开关失败，按默认值运行", exc_info=True)
        return TaskSwitch()
    return TaskSwitch.from_entries(entries)


def register_t1_roll_job(scheduler: DataScheduler, trading, marketdata) -> None:
    """注册 T+1 解锁日任务：交易日 09:15，必须早于 09:25 开盘竞价结算。

    独立 daily 任务而不是 matcher 兼任（item 88 P1-1）：09:15–09:30 matcher 不撮合，
    不能兼任日初作业；`roll_t1` 按 (账户, 交易日) 幂等，matcher 09:30 的兜底调用与
    手工补跑都不会重复。抽成模块级函数是为了装配测试能直接断言「jobs 含 t1-roll@09:15」。
    """

    async def _roll_t1_job() -> dict:
        async with trading.repo_scope() as repo:
            results = await roll_t1(repo, calendar=marketdata.calendar)
        return {"results": results}

    scheduler.add_daily_job("t1-roll", time(9, 15), _roll_t1_job)


def register_auction_process_job(scheduler: DataScheduler, marketdata, settings) -> None:
    """注册竞价**过程**逐帧采集（S3）：交易日 09:15–09:25，每 `interval_seconds` 一帧。

    闸门放在 `due` 里：窗口外连 DB session 都不开，一天 99% 的 tick 零成本。用例内部
    还有同一道闸门（手工补采/测试直调时也要生效），不是重复而是两层各自独立成立。
    抽成模块级函数是为了装配测试能直接断言「jobs 含 auction-process + 时段闸门生效」
    （沿用 `register_t1_roll_job` 的写法）。

    **开关在后台**（item 497）：这里无条件注册，跑不跑由 `DataScheduler` 读
    `collection.auction_process.enabled` 决定（默认关 = 先 shadow 观察）。管理员在
    「数据接口」页打开/暂停即时生效，不需要改 env、不需要重启。
    """

    async def _collect_auction_process() -> dict:
        async with session_scope() as session:
            return (
                await CollectAuctionProcess(
                    marketdata.auction_process_source,
                    SqlSyncRepository(session),
                    gap_recorder=marketdata.gap_recorder,
                    max_symbols=settings.auction_process_max_symbols,
                ).execute()
            ).to_payload()

    scheduler.add_interval_job(
        "auction-process",
        settings.auction_process_interval_seconds,
        _collect_auction_process,
        due=lambda moment: is_open_auction(moment) and is_trading_day(moment.date()),
    )


def register_contest_session_jobs(scheduler: DataScheduler, trading, settings) -> None:
    """注册赛事事件源（item 377）：09:15 盘前喂昨日名次+日程，15:10 收盘喂今日名次/名次变化/对手调仓。

    抽成模块级函数是为了装配测试能直接断言「jobs 含 contest-session-close@15:10，
    且注册进去的 callable 就是走 `ContestSessionClose` 收盘闸门的那份实现」（沿用
    `register_t1_roll_job` 的写法）。七轮评审 P2（F-A5 接线守卫）要钉的正是这一层：
    快照落库是「首写即定格」，盘中净值一旦写进 `leaderboard_snapshot` 就永久失真，
    闸门写在用例里还不够——注册链必须把**带闸门的用例**接进调度器。若有人日后把这里
    换成不判 `before_reflect_window` 的包装、或绕过 `ContestSessionClose` 直调落库，
    `tests/test_contest_a2_mech_db.py` 的接线用例会红（它调用的是注册进 `scheduler._jobs`
    的同一 callable，不在测试里复制等价实现）。

    盘中追赶扫描（item m02728，旧行为的开关回滚路径）也在本函数内注册：与盘前/
    收盘两条共用同一份 `_contest_autonomy_repos` 装配；开关
    （`autonomy_contest_prescriptions_enabled`，默认 false）门控在
    `register_contest_catchup_jobs` 内部，关着就不挂作业。
    """

    def _contest_autonomy_repos(session):
        return (
            SqlContestRepository(session),
            SqlAgentDirectory(),
            TradingAccountAdapter(settings, trading.market),
        )

    async def _contest_session_open() -> dict:
        async with session_scope() as session:
            repo, directory, accounts = _contest_autonomy_repos(session)
            return await ContestSessionOpen(repo, directory, accounts).execute()

    async def _contest_session_close() -> dict:
        async with session_scope() as session:
            repo, directory, accounts = _contest_autonomy_repos(session)
            return await ContestSessionClose(repo, directory, accounts).execute()

    async def _contest_catchup(slot: str) -> dict:
        async with session_scope() as session:
            repo, directory, accounts = _contest_autonomy_repos(session)
            return await ContestCatchupScan(repo, directory, accounts).execute(slot=slot)

    # 同爆仓巡检（A2 三轮评审 P3-i）：两条事件源的续排也走当日重试预算。
    scheduler.add_daily_job(
        "contest-session-open",
        time(9, 15),
        _contest_session_open,
        daily_retry_backoff=DAILY_RETRY_BACKOFF_SECONDS,
    )
    scheduler.add_daily_job(
        "contest-session-close",
        time(15, 10),
        _contest_session_close,
        daily_retry_backoff=DAILY_RETRY_BACKOFF_SECONDS,
    )
    # 盘中追赶扫描默认关闭（autonomy_contest_prescriptions_enabled=false）；
    # 打开开关才注册作业，作为旧行为的回滚路径。
    register_contest_catchup_jobs(scheduler, _contest_catchup)


async def purge_auth_throttle_expired() -> dict:
    """定期清扫 `auth_throttle` 过期行（第 5 轮评审 P2-1）。

    此前 `auth_throttle` 行的清扫**只挂在请求路径**（login/register 进路由时 `_maybe_cleanup` 顺带清），
    全仓没有任何调度作业调用 `cleanup_expired()`。一旦某个命名空间（如 refresh 走
    `defer_cleanup=True` 不触发清扫、或某类登录长期无人访问）不再被请求命中，过期行就
    无限堆积，而 `docs/deployment.md` 写的是「随 AUTH_THROTTLE_RETENTION_HOURS 清扫」——
    口径落空。注册成独立 interval job 补上这条兜底：`cleanup_expired()` 本就按
    `updated_at < cutoff 且不在锁定期` 删、每批独立 commit、批次封顶，有界性沿用其预算，
    不新增表、不改任何阈值默认值。模块级可见，便于真作业回归直接调用。
    """
    async with session_scope() as session:
        result = await SqlAuthThrottle(
            session,
            retention_hours=settings.auth_throttle_retention_hours,
            cleanup_interval_seconds=settings.auth_throttle_cleanup_interval_seconds,
            cleanup_batch_size=settings.auth_throttle_cleanup_batch_size,
            cleanup_max_batches=settings.auth_throttle_cleanup_max_batches,
        ).cleanup_expired(now=now_utc())
        return {"deleted": result.deleted, "batches": result.batches}


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # 安全/成本闸门的配置先于一切副作用校验：dev 也拒绝静默降级。
    validate_request_body_settings(settings)
    validate_server_limit_settings(settings)
    # 鉴权配置先于一切副作用校验（item 92）：非 dev 环境的弱配置直接拒绝启动，
    # 不能等到匿名请求用 dev 兜底建出 agent/签出 apikey 才发现。
    for warning in validate_auth_settings(settings):
        logger.warning("配置告警：%s", warning)
    install_cooldown_summary()
    # Windows Proactor 在远端 reset keep-alive 连接时会把 ConnectionResetError
    # 打到事件循环默认 handler，刷一屏 ERROR 栈；只降级这一类，其余异常原样交回。
    install_loop_exception_handler(asyncio.get_running_loop())
    if settings.admin_bootstrap_username and settings.admin_bootstrap_password:
        try:
            async with session_scope() as session:
                created = await ensure_bootstrap_admin(
                    SqlAdminRepository(session),
                    username=settings.admin_bootstrap_username,
                    password=settings.admin_bootstrap_password,
                    policy=AdminAuthPolicy(
                        session_hours=settings.admin_session_hours,
                        idle_minutes=settings.admin_idle_minutes,
                        max_attempts=settings.admin_login_max_attempts,
                        lock_minutes=settings.admin_login_lock_minutes,
                        min_password_length=settings.admin_password_min_length,
                    ),
                )
            if created is not None:
                logger.warning(
                    "已创建初始管理员 %s，首次登录必须改密", created.username
                )
        except Exception:  # 数据库未起时不要让后台启动失败
            logger.exception("初始管理员创建失败（检查数据库与 ADMIN_BOOTSTRAP_* 配置）")
    # strategy 预设角色/打法：给没跑过迁移的老库补齐，ON CONFLICT DO NOTHING 幂等
    try:
        async with session_scope() as session:
            await seed_presets(session)
    except Exception:  # 迁移还没跑时表不存在，不能让整个后台起不来
        logger.exception("strategy 预设种子写入失败（检查是否已跑 alembic upgrade head）")
    # 龙虎榜别名/画像参考数据（item 390）：人工维护、无法从东财重建，靠仓库内
    # lhb_seed.json 带到新环境。ON CONFLICT DO NOTHING 幂等，且不覆盖控制台人工改动。
    try:
        async with session_scope() as session:
            await seed_lhb_reference(session)
    except Exception:  # 同上：表不存在 / 数据库未起时不能让后台起不来
        logger.exception("龙虎榜参考数据种子写入失败（检查是否已跑 alembic upgrade head）")
    # 源目录物化（P1）：代码目录是事实源，DB 只存管理端可调项。幂等，且不覆盖管理员
    # 改过的 enabled / priority；目录删掉的源只置 enabled=false，不物理删除。
    try:
        async with session_scope() as session:
            await seed_source_catalog(session)
    except Exception:  # 同上：表不存在 / 数据库未起时不能让后台起不来
        logger.exception("行情源目录种子写入失败（检查是否已跑 alembic upgrade head）")
    # 本地工具总闸（item 242）：补一行默认值（放行），让配置中心页面能看到并一键关闭。
    # 已有行（管理员改过）不动；ON CONFLICT DO NOTHING 幂等，多 worker 同起也安全。
    try:
        async with session_scope() as session:
            await ensure_local_tools_entry(session)
    except Exception:  # 数据库未起 / 迁移没跑：按代码默认（放行）跑，别拖垮后台启动
        logger.warning("本地工具开关默认行写入失败，按默认值（放行）运行", exc_info=True)
    # 出网总闸（片 D）：已下放到每个 agent（`config` 表 scope=<agent id>，缺行=开），
    # 启动时不需要再补全局默认行；存量逐 agent 的初始值由迁移
    # `20261273_agent_web_scope` 从原全局行一次性拷过去。
    # 后台「数据接口」页的开关与间隔：启动时从 config 表灌一次，改配置后由 PUT 立即生效。
    # 先于行情容器加载：竞价过程的读侧 `expected_frames` 要跟着同一份间隔算（item 498）。
    datasource_switch = await _load_datasource_switch()
    app.state.datasource_switch = datasource_switch
    marketdata = MarketDataContainer(
        settings,
        auction_process_interval=lambda: datasource_switch.job_interval(
            "auction-process", settings.auction_process_interval_seconds
        ),
    )
    await marketdata.start()
    # 路由模式：后台切换过的值（config 表）优先，没写过就用 env 默认。
    marketdata.set_routing_mode(await _load_routing_mode(settings))
    app.state.marketdata = marketdata
    # 后台「任务管理」页的暂停开关（task.<slug>.enabled），与采集端点开关是「与」关系
    task_switch = await _load_task_switch()
    app.state.task_switch = task_switch
    # 长任务超时按类型分档：配置只读一次，回收点共用同一份 policy
    timeout_policy = TimeoutPolicy.from_config(
        settings.task_timeout_tiers, settings.task_timeout_default_seconds
    )
    logger.info(
        "超时上限：%s（默认档 %ds）",
        ", ".join(
            f"{kind.value}={timeout_policy.cap_for(kind)}s"
            for kind in (TaskKind.AGENT_WAKE, TaskKind.MODEL_CALL, TaskKind.TASK_RUN)
        ),
        timeout_policy.fallback_seconds,
    )
    task_run_history = SqlTaskRunRecorder(
        # 启动回收孤儿 running 行的年龄也用分档配置（task_run 档），不再写死 2 小时
        orphan_run_after=orphan_run_after_for(timeout_policy)
    )
    logger.info(
        "孤儿 task_run 回收阈值：%ds",
        int(task_run_history.orphan_run_after.total_seconds()),
    )
    # `indicator` 作业的装配（15:32 选股指标物化）：开 session + 建 analysis 的仓储 +
    # 跑用例，产物交给 `DataScheduler` 记账。放在进程装配处是因为 system 的调度器不该
    # import analysis 的 infrastructure（跨域摸对端仓储，见
    # `.claude/skills/arena-backend/reference/layering.md`）；时点/开关/task_run 仍归调度器。
    async def _materialize_indicators() -> dict[str, Any]:
        async with session_scope() as session:
            result = await MaterializeIndicators(SqlIndicatorStore(session)).execute(
                trade_date=now_cn().date(),
                days=1,
                backfill_days=FIRST_RUN_BACKFILL_DAYS,
            )
        return result.to_dict()

    scheduler = DataScheduler(
        settings,
        marketdata,
        materialize_indicators=_materialize_indicators,
        interval_seconds=settings.scheduler_interval_seconds,
        is_enabled=lambda name: (
            datasource_switch.job_enabled(name) and task_switch.enabled(name)
        ),
        interval_of=datasource_switch.job_interval,
        at_of=datasource_switch.job_at,
        history=task_run_history,
    )

    # 常驻节律：议程到点派发 / 唤醒超时代关 / 计划过期（与交易日无关）
    async def _dispatch_agenda() -> int:
        async with session_scope() as session:
            return await AgendaDispatcher(
                SqlAgentRepository(session), SqlEventStore(session)
            ).execute()

    async def _remind_overdue_agenda() -> int:
        async with session_scope() as session:
            return await RemindOverdueAgenda(
                SqlAgentRepository(session), SqlEventStore(session)
            ).execute(
                grace_seconds=settings.agenda_overdue_grace_seconds,
                interval_seconds=settings.agenda_overdue_reminder_interval_seconds,
                max_reminders=settings.agenda_overdue_max_reminders,
            )

    async def _verify_commitments() -> dict:
        async with session_scope() as session:

            async def _audit(entry: AuditRecord) -> None:
                await audit_record(session, entry)

            fact = await VerifyCommitments(
                SqlAgentRepository(session),
                SqlCommitmentEvidenceRepository(session),
                SqlEventStore(session),
                lookback=timedelta(hours=settings.commitment_verify_lookback_hours),
                limit=settings.commitment_verify_limit,
                audit=_audit,
            ).execute()
            await session.commit()
            return fact

    async def _reap_wakes() -> int:
        async with session_scope() as session:
            store = SqlEventStore(session)
            reaped = await ReapTimeouts(store, policy=timeout_policy).execute()
            # 认领后进程崩了：超租约未开跑的回队列，避免一次崩溃就 dead
            requeued = await ReapStaleClaims(store).execute()
            # agent 行已不存在的残留行（三张表）
            orphans = await ReapOrphanWakes(store).execute()
            affected_agents = {item.run.agent_id for item in reaped} | {
                wake.agent_id for wake in requeued
            }
        if affected_agents:
            from app.agent.application.chat_queue import (
                advance_chat_queue_after_lifecycle,
            )

            for agent_id in affected_agents:
                await advance_chat_queue_after_lifecycle(agent_id)
        return len(reaped) + len(requeued) + orphans["total"]

    async def _expire_plans() -> int:
        async with session_scope() as session:
            return await ExpirePlans(SqlAgentRepository(session)).execute()

    async def _expire_screen_requests() -> int:
        async with session_scope() as session:
            return await ExpireScreenRequests(
                SqlScreenRequestRepository(session)
            ).execute()

    # watch 评估：观察池命中涨跌停/自定义条件/涨停过程事件 → market.watch_hit 定向唤醒 owner
    # （只在连续竞价时段跑）。量比/涨停池/封单时点只在有对应条件的 watch 存在时才取。
    async def _evaluate_watches() -> dict:
        stream_config = build_stream_signal_config(settings)
        streams = MarketWatchStreamAdapter(
            getattr(app.state, "quote_stream_ring", None),
            getattr(app.state, "quote_stream_subscriptions", None),
            stream_config,
            enabled=bool(settings.quote_stream_enabled and stream_config.enabled),
        )
        async with session_scope() as session:
            return (
                await EvaluateWatches(
                    SqlAgentRepository(session),
                    MarketWatchQuoteAdapter(marketdata.quote_port),
                    SqlEventStore(session),
                    indexes=MarketWatchIndexAdapter(marketdata.get_index_snapshot),
                    breadth=MarketWatchBreadthAdapter(marketdata.get_market_breadth),
                    volume_ratios=(
                        MarketWatchVolumeRatioAdapter(marketdata.get_volume_ratios)
                        if marketdata.get_volume_ratios is not None
                        else None
                    ),
                    pools=(
                        MarketWatchPoolAdapter(
                            marketdata.get_zt_pool, marketdata.get_zb_pool
                        )
                        if marketdata.get_zt_pool is not None
                        and marketdata.get_zb_pool is not None
                        else None
                    ),
                    seals=MarketWatchSealAdapter(marketdata.get_seal_slots),
                    stock_facts=(
                        MarketWatchStockFactsAdapter(marketdata.get_watch_stock_facts)
                        if marketdata.get_watch_stock_facts is not None
                        else None
                    ),
                    sectors=(
                        MarketWatchSectorAdapter(marketdata.get_watch_sector_facts)
                        if marketdata.get_watch_sector_facts is not None
                        else None
                    ),
                    streams=streams,
                    stream_cooldown_seconds=stream_config.cooldown_seconds,
                ).execute()
            ).to_payload()

    # 过期 watch 清理：过期超过保留期（默认 7 天）的观察项从表里删掉（append-only 的历史
    # 留在事件流里；`include_expired` 回看窗口即这 7 天）。每小时扫一次。
    async def _purge_expired_watches() -> int:
        async with session_scope() as session:
            return await PurgeExpiredWatches(SqlAgentRepository(session)).execute()


    # 飞书出站回写（S3）：规划阶段只写 `event_delivery` 行，真正的 HTTP 只在这里发。
    # 挂载条件与 `/admin/channels/status` 同口径：resolver 解析出 configured 才挂
    # （database 优先、env 兜底）。凭据不齐时不挂——绑定行会停在 `delivered`，运维
    # 能看见「没推」，但不会每 3 秒刷一条必然失败的日志。
    async with session_scope() as _channel_session:
        _feishu_app = await resolve_channel_app(
            _channel_session, FEISHU_CHANNEL, config=settings
        )
    if _feishu_app.configured:
        delivery_dispatcher = DispatchDeliveries(
            batch_size=settings.delivery_dispatch_batch_size
        )

        async def _dispatch_deliveries() -> dict[str, int]:
            return (await delivery_dispatcher.execute()).to_payload()

        scheduler.add_interval_job(
            "delivery-dispatch",
            settings.delivery_dispatch_interval_seconds,
            _dispatch_deliveries,
        )

    scheduler.add_interval_job("agenda-dispatch", 30.0, _dispatch_agenda)
    if settings.agenda_overdue_reminder_enabled:
        scheduler.add_interval_job(
            "agenda-overdue-remind",
            settings.agenda_overdue_scan_interval_seconds,
            _remind_overdue_agenda,
        )
    if settings.commitment_verify_enabled:
        scheduler.add_interval_job(
            "commitment-verify",
            settings.commitment_verify_scan_interval_seconds,
            _verify_commitments,
        )
    scheduler.add_interval_job("wake-reap", 60.0, _reap_wakes)
    # 对话队列兜底推进：入队/唤醒收尾是主触发；服务重启、进程崩溃或唤醒事件丢失时
    # 3 秒内由这里重扫 queued / 租约过期 claimed，避免队列永久卡住。
    scheduler.add_interval_job("chat-queue-advance", 3.0, recover_chat_queues)

    # 会话摘要（主动记忆 §8）：切会话时只登记区间，这里低优先增量生成。每条线一个事务，
    # 失败退避不影响别的线；不投事件、不唤醒 agent、不调模型，产物写 memory/session/。
    async def _digest_sessions() -> dict:
        return await RunSessionDigests(SqlSessionDigestRepository).execute()

    scheduler.add_interval_job("session-digest", 60.0, _digest_sessions)
    scheduler.add_interval_job("plan-expire", 300.0, _expire_plans)
    # 选股请求 10 分钟 TTL：pending 过期置 expired（不删行），设计 §6.4
    scheduler.add_interval_job("screen-request-expire", 300.0, _expire_screen_requests)
    if settings.watch_eval_enabled:
        scheduler.add_interval_job(
            "watch-evaluate", settings.watch_eval_interval_seconds, _evaluate_watches
        )
    scheduler.add_interval_job("watch-purge-expired", 3600.0, _purge_expired_watches)

    # 用户会话回收（item 224）：过期超过保留期（默认 7 天）的 `user_session` 行分批删除。
    # 注册成普通 interval job（复用 DataScheduler 的冷却/防重入/task_run 留痕），
    # 不新造常驻协程；保留期与批量口径见 `PurgeExpiredUserSessions` 与 deployment.md。
    async def _purge_user_sessions() -> int:
        async with session_scope() as session:
            return await PurgeExpiredUserSessions(
                SqlUserSession(session),
                retention_days=settings.user_session_retention_days,
                batch_size=settings.user_session_cleanup_batch_size,
                max_batches=settings.user_session_cleanup_max_batches,
            ).execute()

    scheduler.add_interval_job(
        "user-session-purge",
        settings.user_session_cleanup_interval_seconds,
        _purge_user_sessions,
    )

    # 节流表过期行独立清扫（第 5 轮评审 P2-1）：请求路径的清扫是机会式的，refresh 分支
    # 又 `defer_cleanup=True`，缺一个兜底作业就会让「随保留期清扫」的文档口径落空。
    # 与 `user-session-purge` 同形：普通 interval job，周期 `auth_throttle_cleanup_interval_seconds`
    # （默认 600s，`gt=0` 无「间隔为 0 每请求扫表」坑），有界性由 `cleanup_expired` 的
    # 批次×每批上限保证，不改任何阈值默认值。
    scheduler.add_interval_job(
        "auth-throttle-purge",
        settings.auth_throttle_cleanup_interval_seconds,
        purge_auth_throttle_expired,
    )

    # 随机主动唤醒（item 265）：非静默时段对每个在册 agent 抽签，抽中就投
    # `agent.proactive_glance`（P2）叫它「主动看盘」。与 watch-evaluate 同一套
    # interval job：窗口、概率、日上限、静默全在服务端，agent 只能退订/设 quiet_hours 关掉。
    async def _proactive_glance() -> dict:
        async with session_scope() as session:
            # 计数与发布共用一个 store/session：`find_events` 读当日已用次数，
            # `PublishEvent` 的 append/enqueue 都落在这个事务里，结尾由 `agents.commit()` 提交。
            store = SqlEventStore(session)
            return await ProactiveGlance(
                SqlIdentityRepository(session),
                store,
                PublishEvent(store),  # agent.* 带 payload.agent_id → 不需要 audience
                salt=settings.proactive_glance_salt,
                interval_seconds=settings.proactive_glance_interval_seconds,
                mean_interval_minutes=settings.proactive_glance_mean_interval_minutes,
                daily_cap=settings.proactive_glance_daily_cap,
            ).execute()

    if settings.proactive_glance_enabled:
        scheduler.add_interval_job(
            "proactive-glance",
            settings.proactive_glance_interval_seconds,
            _proactive_glance,
        )

    # 执行端失联巡检（item 204）：心跳停超阈值 → `system.listener_lost`（P1）喊 owner。
    # 注册成普通 interval job 而不是新起线程：调度器已有冷却、防重入、task_run 留痕与
    # 异常兜底，巡检只是又一个节律；异常由 `_run_interval` + 用例内部双重兜住。
    async def _watch_listeners() -> dict:
        async with session_scope() as session:
            return await WatchListeners(
                SqlIdentityRepository(session), SqlEventStore(session)
            ).execute()

    if settings.listener_watch_enabled:
        scheduler.add_interval_job(
            "listener-watch", settings.listener_watch_interval_seconds, _watch_listeners
        )

    # 盘后数据新鲜度守卫：收盘采集跑完后再体检一遍（龙虎榜窗口轮询到 20:00，20:00 前
    # 缺当日数据是 `waiting` 不是异常）。
    # fail → 发布一条按交易日去重的汇总事件（system.data_gap + scope=freshness），
    # 事件落库同事务给 owner/管理员写站内信；wake_agents=False 保证不叫醒 agent。
    async def _check_data_freshness() -> dict:
        async with session_scope() as session:
            event_store = SqlEventStore(session)
            return await CheckDataFreshness(
                GetDataHealth(
                    SqlDataHealthRepository(session),
                    marketdata.calendar,
                    # 时点检查跟着后台配置走：改了 collection.margin.at 或停用端点后，
                    # 16:30 守卫不能再用硬编码 16:25 误报 missing。
                    schedule_at=datasource_switch.job_at,
                    schedule_enabled=lambda name: (
                        datasource_switch.job_enabled(name) and task_switch.enabled(name)
                    ),
                    # 当日日线腰斩阈值（默认 0.9）：缺整天行时表只是 stale(warn)，
                    # 靠这条判 fail 才会通知。
                    kline_drop_ratio=settings.kline_daily_drop_ratio,
                ),
                PublishEvent(event_store),
            ).execute()

    scheduler.add_daily_job("data-freshness", time(16, 30), _check_data_freshness)

    # 每日数据健康巡检（20:30，周末也跑）：收盘采集 + 龙虎榜轮询（到 20:00）之后跑一遍全量看板，
    # 额外带运维探针（后台任务报错 / idle in transaction / 唤醒积压 / 未收口缺口），
    # 写一份 logs/data-health/<交易日>.md 日报；只有 fail 才发按日去重的汇总事件
    # （system.data_gap + scope=daily_health），warn 只进日报与 task_run，避免和 16:30 守卫重复。
    async def _check_daily_health() -> dict:
        async with session_scope() as session:
            return await RunDailyDataHealth(
                GetDataHealth(
                    SqlDataHealthRepository(session),
                    marketdata.calendar,
                    schedule_at=datasource_switch.job_at,
                    schedule_enabled=lambda name: (
                        datasource_switch.job_enabled(name) and task_switch.enabled(name)
                    ),
                    kline_drop_ratio=settings.kline_daily_drop_ratio,
                ),
                SqlOpsProbe(session),
                PublishEvent(SqlEventStore(session)),
            ).execute()

    scheduler.add_daily_job(
        "data-health-daily", time(20, 30), _check_daily_health, trading_day_only=False
    )

    # 源级健康探活（P2.2）：只探「目录声明 + DB 启用」的 (源, 能力)，按 probe_tier
    # 分频；结果写内存健康存储，由下面的 flush 任务批量落库（写放大护栏，设计稿 R4）。
    async def _probe_source_health() -> dict:
        health_store = marketdata.health_store
        catalog = marketdata.catalog
        if not settings.source_probe_enabled or health_store is None or catalog is None:
            return {"skipped": "source_probe_disabled"}
        report = await ProbeSourceHealth(
            catalog,
            MarketSourceProber(marketdata.source_port),
            health_store,
            timeout_ms=settings.source_probe_timeout_ms,
            concurrency=settings.source_probe_concurrency,
        ).execute()
        return report.as_dict()

    scheduler.add_interval_job(
        "source-health", settings.source_probe_interval_seconds, _probe_source_health
    )

    async def _flush_source_health() -> int:
        if marketdata.health_store is None:
            return 0
        return await marketdata.health_store.flush()

    scheduler.add_interval_job(
        "source-health-flush", settings.source_health_flush_seconds, _flush_source_health
    )

    # 盘中情绪快照保留期：每 3 分钟一行，只保留最近 `market_intraday_retention_days` 天。
    # 排在 16:30 新鲜度守卫之后，避开收盘采集；按 trade_date 删，重跑删 0 行。
    async def _purge_intraday() -> dict:
        async with session_scope() as session:
            return (
                await PurgeMarketIntraday(
                    SqlSyncRepository(session),
                    retention_days=settings.market_intraday_retention_days,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job("intraday-purge", time(16, 35), _purge_intraday)

    # 盘中逐只资金流快照（item 270）：2 分钟一拍、一天约 67 万行，只留最近几天；
    # 排在 intraday-purge 之后，避开收盘采集与对拍（15:45）。
    async def _purge_sector_flow_ticks() -> dict:
        async with session_scope() as session:
            return (
                await PurgeSectorFlowTicks(
                    SqlSyncRepository(session),
                    retention_days=settings.sector_flow_tick_retention_days,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job("sector-flow-tick-purge", time(16, 36), _purge_sector_flow_ticks)

    # 盘中命中行保留期（S2）：一天约 80 拍，只留最近 `screen_live_hit_retention_days`
    # 天；按 trade_date 整段删，重跑幂等。排在 sector-flow-tick-purge 之后。
    async def _purge_screen_live_hits() -> dict:
        async with session_scope() as session:
            return await PurgeScreenLiveHits(
                SqlLiveScreenStore(session),
                retention_days=settings.screen_live_hit_retention_days,
            ).execute()

    scheduler.add_daily_job("screen-live-purge", time(16, 38), _purge_screen_live_hits)

    # Agent 上下文保留期（item 243 S5）：run_prompt 正文与 tool_result 大字段超期后
    # 置空/截断，元数据全留；**不删行**。排在凌晨 04:10，避开采集与盘中。
    # `AGENT_CONTEXT_CLEANUP_DRY_RUN` 默认 true：只统计命中行数并写审计，不改数据。
    async def _purge_agent_context() -> dict:
        async with session_scope() as session:
            return (
                await PurgeAgentContext(
                    SqlContextCleanupRepository(session),
                    retention_days=settings.agent_context_retention_days,
                    batch_size=settings.agent_context_cleanup_batch_size,
                    dry_run=settings.agent_context_cleanup_dry_run,
                    tool_result_max_bytes=settings.agent_context_tool_result_max_bytes,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job("agent-context-cleanup", time(4, 10), _purge_agent_context)

    # 竞价过程帧保留期（S4，设计稿 §4.5）：一天 25–40MB，只留最近 30 个自然日
    # （≈20 个交易日，`AUCTION_FRAME_RETENTION_DAYS` 可调）。挂在 04:10 上下文清理旁边，
    # 避开采集与盘中；按 trade_date 删，重跑删 0 行。
    async def _purge_auction_frames() -> dict:
        async with session_scope() as session:
            return (
                await PurgeAuctionFrames(
                    SqlSyncRepository(session),
                    retention_days=settings.auction_frame_retention_days,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job("auction-frame-purge", time(4, 12), _purge_auction_frames)

    # 投递账本终态行保留期（数据一致性 P2-4）：event_delivery 合法状态与 mode
    # 裸 text 只增不删；只清超过 `event_delivery_retention_days` 的终态行
    # （在途/可重试行不动），每批单独提交。账本无交易日概念，自然日每天跑。
    async def _purge_event_deliveries() -> dict:
        async with session_scope() as session:
            return (
                await PurgeEventDeliveries(
                    SqlEventStore(session),
                    retention_days=settings.event_delivery_retention_days,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job(
        "event-delivery-purge",
        time(4, 14),
        _purge_event_deliveries,
        trading_day_only=False,
    )

    # 板块成分历史快照保留期（数据一致性 P2-4）：周更快照按 snapshot_date 整日
    # 分批删（默认 1 日/批），保留 `sector_member_snapshot_retention_days` 天。
    async def _purge_sector_member_snapshots() -> dict:
        async with session_scope() as session:
            return (
                await PurgeSectorMemberSnapshots(
                    SqlSyncRepository(session),
                    retention_days=settings.sector_member_snapshot_retention_days,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job(
        "sector-snapshot-purge",
        time(4, 16),
        _purge_sector_member_snapshots,
        trading_day_only=False,
    )

    # 行情明细分区保留期（M1a）：quote_tick / quote_book 按交易日保留 5 日，到期
    # DROP 分区。默认关闭且默认 dry-run（未同时打开 enabled + 关闭 dry_run 不删任何
    # 分区）；只在交易日跑，用例内按交易日历回数 cutoff 并跳过非交易日分区。
    async def _purge_quote_details() -> dict:
        async with session_scope() as session:
            return (
                await PurgeQuoteDetails(
                    SqlSyncRepository(session),
                    retention_days=settings.quote_detail_retention_days,
                    enabled=settings.quote_detail_retention_enabled,
                    dry_run=settings.quote_detail_retention_dry_run,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job(
        "quote-detail-retention", time(4, 18), _purge_quote_details
    )

    async def _purge_market_gaps() -> dict:
        """P3.3：只清「已解决且超过保留天数」的缺口行，未解决行永不自动删。"""
        recorder = getattr(app.state.marketdata, "gap_recorder", None)
        if recorder is None:
            return {"deleted": 0}
        deleted = await recorder.purge(
            retention_days=settings.marketdata_gap_retention_days
        )
        return {"deleted": deleted}

    scheduler.add_daily_job("gap-purge", time(4, 20), _purge_market_gaps)

    # 孤儿附件清理：上传后超过 `ATTACHMENT_ORPHAN_RETENTION_HOURS` 仍未挂到消息的
    # 落盘文件（`chat_room_attachment` / `dm_attachment` 都不引用）删掉。
    # `ATTACHMENT_ORPHAN_CLEANUP_DRY_RUN` 默认 true：只统计并写审计，不动文件；
    # 与上下文清理同一套调度/审计，不另起线程。
    async def _purge_orphan_attachments() -> dict:
        async with session_scope() as session:
            return (
                await PurgeOrphanAttachments(
                    AttachmentStore(),
                    SqlAttachmentCleanupRepository(session),
                    retention_hours=settings.attachment_orphan_retention_hours,
                    dry_run=settings.attachment_orphan_cleanup_dry_run,
                    batch_size=settings.attachment_orphan_cleanup_batch_size,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job(
        "attachment-orphan-cleanup",
        time(4, 25),
        _purge_orphan_attachments,
        # 附件与会话不分交易日，周末/假期也有上传与孤儿；按自然日跑。
        trading_day_only=False,
    )

    await scheduler.start()
    app.state.scheduler = scheduler
    logger.info("marketdata container started")

    # 历史数据只检测不回补：1700 万行全量采集会让启动看起来卡死，交给运维显式跑脚本
    try:
        async with session_scope() as session:
            has_kline = (
                await session.execute(text("select exists(select 1 from kline_daily)"))
            ).scalar()
        if not has_kline:
            logger.warning(
                "kline_daily 为空，请先运行 python -m scripts.bootstrap_history"
                "（见 docs/data-bootstrap.md）"
            )
    except Exception as exc:  # noqa: BLE001 - 检测失败不该挡住启动
        logger.warning("kline_daily 空表检测失败：%s", exc)

    trading = TradingContainer.build(
        settings,
        marketdata,
        matcher_task_enabled=task_switch.enabled(MATCHER_TASK_NAME),
        task_run_history=task_run_history,
    )
    await trading.start()
    app.state.trading = trading
    # 后台「自检」：只读探针在装配期建好，路由只触发不自己 new。
    app.state.selfcheck = RunSelfCheck(
        build_selfcheck_probes(scheduler=scheduler, matcher=trading.matcher)
    )
    logger.info("trading container started")

    # 盘中巡检：涨停/炸板/板块异动/持仓止损止盈 → 事件（只在连续竞价时段真的跑）
    pulse = PulseEngine(marketdata, trading)
    app.state.pulse = pulse

    async def _pulse() -> dict:
        return (await pulse.execute()).to_payload()

    # 开关与间隔在后台「数据接口」页（`collection.pulse.enabled` / `interval_seconds`，
    # 默认开，item 499）：无条件注册，跑不跑由 DataScheduler 判。
    scheduler.add_interval_job("pulse", settings.pulse_interval_seconds, _pulse)

    # 板块资金本地实时：盘中每 N 秒（默认 300）抓一次全市场个股资金流 → 内存快照，不落库。
    # 与 pulse 是两条独立的 interval job（各有自己的名字与节奏），谁失败都不影响对方；
    # 非交易时段/非竞价时段这一拍自己 skip，不空转上游。
    async def _poll_sector_flow() -> dict:
        poller = marketdata.poll_sector_flow
        if poller is None:
            return {"skipped": "sector_flow_unavailable"}
        return (await poller.execute()).to_payload()

    # 开关与间隔在后台「数据接口」页（`collection.sector_flow_live.enabled` /
    # `interval_seconds`，默认开，item 499）：只保留容器守卫，跑不跑由 DataScheduler 判。
    if marketdata.poll_sector_flow is not None:
        scheduler.add_interval_job(
            marketdata.poll_sector_flow.NAME,
            settings.sector_live_interval_seconds,
            _poll_sector_flow,
        )

    # 盘中全市场箱体突破扫描（S2，docs/design/live-market-screen.md）：
    # 20 根已完成日线现算箱体 + clist 全市场快照 → screen_live_hit → market.box_breakout。
    # 时段/覆盖率/stale 判断都在用例里，这里只管 session、阈值与发布器装配。
    screen_live_thresholds = LiveThresholds(
        vol_ratio_min=Decimal(str(settings.screen_live_vol_ratio_min)),
        box_amp_min=Decimal(str(settings.screen_live_box_amp_min)),
        box_amp_max=Decimal(str(settings.screen_live_box_amp_max)),
        amount_min=Decimal(str(settings.screen_live_amount_min)),
        include_st=settings.screen_live_include_st,
    )
    screen_live_start = time.fromisoformat(settings.screen_live_start)

    async def _scan_live_screen() -> dict:
        quotes = marketdata.get_live_screen_quotes
        if quotes is None:
            return {"skipped": "screen_quote_unavailable"}
        interval = datasource_switch.job_interval(
            "screen-live", settings.screen_live_interval_seconds
        )
        async with session_scope() as session:
            store = SqlLiveScreenStore(session)
            scanner = ScanLiveScreen(
                store,
                quotes,
                store,
                PublishEvent(SqlEventStore(session)),
                marketdata.calendar,
                thresholds=screen_live_thresholds,
                start=screen_live_start,
                interval_seconds=interval,
            )
            return (await scanner.execute()).to_dict()

    # 开关在后台「数据接口」页（`collection.screen_live.enabled`，默认开，item 498）：
    # 这里只保留容器守卫（没有全市场快照源就没什么可扫），跑不跑由 DataScheduler 判。
    if marketdata.get_live_screen_quotes is not None:
        scheduler.add_interval_job(
            "screen-live", settings.screen_live_interval_seconds, _scan_live_screen
        )

    # 影子对拍：15:40 上游 sector_flow_daily 落库后跑一次，本地收盘值 vs 上游逐板块比，
    # 结果写 sector_flow_recon（留 5 天）。只读上游，不改任何值。
    async def _reconcile_sector_flow() -> dict:
        reconciler = marketdata.reconcile_sector_flow
        if reconciler is None:
            return {"skipped": "sector_flow_recon_unavailable"}
        return (await reconciler.execute(now_cn().date())).to_dict()

    # 开关在后台「数据接口」页（`collection.sector_flow_recon.enabled`，默认开，
    # item 499）：只保留容器守卫，跑不跑由 DataScheduler 判。
    if marketdata.reconcile_sector_flow is not None:
        scheduler.add_daily_job("sector-flow-recon", time(15, 45), _reconcile_sector_flow)

    # 盘中行情快照：持仓 ∪ 在途委托 ∪ agent 观察池 ∪ 当日强势股 ∪ 手工配置 → quote_tick / quote_book。
    # 范围与上限是硬约束（全市场 5000+ 只每 30 秒会打爆库与上游），理由见
    # docs/collection-schedule.md「行情快照采集」。
    async def _position_codes() -> list[str]:
        codes: set[str] = set()
        async with trading.repo_scope() as repo:
            for account in await repo.list_accounts():
                for position in await repo.list_positions(account.id):
                    if position.qty_total > 0:
                        codes.add(position.code)
        return sorted(codes)

    async def _order_codes() -> list[str]:
        """有在途委托（submitted/partial）的代码：贴板排队要知道封单量怎么变。"""
        async with trading.repo_scope() as repo:
            return await repo.list_open_order_codes()

    async def _watch_codes() -> list[str]:
        async with session_scope() as session:
            items = await SqlAgentRepository(session).list_all_watch_items()
        return sorted({item.code for item in items})

    async def _active_codes() -> list[str]:
        eastmoney = marketdata.eastmoney
        if eastmoney is None:
            return []
        return [stock.code for stock in await eastmoney.get_sprint_pool()]

    snapshot_scope = CompositeSnapshotScope(
        [
            (SCOPE_POSITION, _position_codes),
            (SCOPE_ORDER, _order_codes),
            (SCOPE_WATCH, _watch_codes),
            (SCOPE_ACTIVE, _active_codes),
        ]
    )
    extra_snapshot_codes = [
        code.strip() for code in settings.snapshot_symbols.split(",") if code.strip()
    ]

    async def _collect_snapshot() -> dict:
        async with session_scope() as session:
            return (
                await CollectQuoteSnapshot(
                    marketdata.quote_port,
                    SqlQuoteSnapshotRepository(session),
                    scope=snapshot_scope,
                    depths=marketdata.depth_batch_port,
                    calendar=marketdata.calendar,
                    extra_codes=extra_snapshot_codes,
                    max_symbols=settings.snapshot_max_symbols,
                    book_max_symbols=settings.snapshot_book_max_symbols,
                ).execute()
            ).to_payload()

    if settings.snapshot_enabled:
        scheduler.add_interval_job(
            "quote-snapshot", settings.snapshot_interval_seconds, _collect_snapshot
        )

    # 3 秒实时行情流（M1）：独立固定节拍 runner（不动 30s 快照与 DataScheduler）。
    # 默认关闭：不建 runner、不读上游、不写库/ring/seq；开启后只采连续竞价时段。
    # M2 读 ring / 摘要的入口：app.state.quote_stream_ring 与 CollectQuoteStream/QuoteStreamRing。
    stream_runner: QuoteStreamRunner | None = None
    app.state.quote_stream_ring = None
    app.state.quote_stream_stats = None
    # M3 订阅租约表（进程内，重启即失效；与 ring 同时存在，流未开启也可查看/退订）
    app.state.quote_stream_subscriptions = InMemoryStreamSubscriptionRegistry()
    app.state.quote_stream_subscription_limits = build_subscription_limits(settings)
    app.state.quote_stream_signal_config = build_stream_signal_config(settings)
    if settings.quote_stream_enabled:
        if marketdata.quote_stream_source is None:
            raise RuntimeError("quote_stream_enabled=true 但腾讯行情流适配器未装配")
        ring = QuoteStreamRing(capacity=settings.quote_stream_ring_capacity)
        stream_stats = QuoteStreamStats()
        sequencer = QuoteStreamSequencer(
            FileQuoteStreamSeqStore(settings.quote_stream_seq_file),
            timeout_seconds=settings.quote_stream_scope_timeout_seconds,
        )
        stream_scope = CompositeSnapshotScope(
            [
                (SCOPE_POSITION, _position_codes),
                (SCOPE_ORDER, _order_codes),
                (SCOPE_WATCH, _watch_codes),
                (SCOPE_ACTIVE, _active_codes),
            ]
        )

        async def _collect_quote_stream(*, dropped_beats: int = 0):
            async with session_scope() as session:
                collector = CollectQuoteStream(
                    marketdata.quote_stream_source,
                    SqlQuoteSnapshotRepository(session),
                    ring=ring,
                    sequencer=sequencer,
                    scope=stream_scope,
                    calendar=marketdata.calendar,
                    enabled=True,
                    max_symbols=settings.quote_stream_max_symbols,
                    max_age_seconds=settings.quote_stream_max_age_seconds,
                    timeout_seconds=settings.quote_stream_timeout_seconds,
                    scope_timeout_seconds=settings.quote_stream_scope_timeout_seconds,
                    db_timeout_seconds=settings.quote_stream_db_timeout_seconds,
                    stats=stream_stats,
                )
                return await collector.execute(dropped_beats=dropped_beats)

        stream_runner = QuoteStreamRunner(_collect_quote_stream)
        stream_runner.start()
        app.state.quote_stream_ring = ring
        app.state.quote_stream_stats = stream_stats
        # 个股微观结构特征（item 633）优先读 ring，未启用时为 None → 回退本地 quote_tick
        marketdata.quote_stream_ring = ring
        logger.info(
            "quote_stream.enabled interval=3.0 max_symbols=%d timeout=%.1f "
            "ring_capacity=%d raw=%s",
            settings.quote_stream_max_symbols,
            settings.quote_stream_timeout_seconds,
            settings.quote_stream_ring_capacity,
            settings.quote_stream_raw_enabled,
        )

    # 策略规则影子 runner（S2，设计 §6.1）：总闸关闭时不注册 job、不评估；
    # 总闸开但行情流未开时 job 仍在但每拍只返回 quote_stream_disabled（门槛接口照常可用）。
    app.state.strategy_rule_runner = None
    if settings.strategy_rules_enabled:
        temperature_provider = (
            marketdata.strategy_temperature_provider.snapshot
            if marketdata.strategy_temperature_provider is not None
            else None
        )
        live_executor = StrategyRuleLiveExecutor(
            session_scope=session_scope,
            trading_scope=trading.repo_scope,
            market=trading.market,
            settings=settings,
            protection_health=trading.trigger_engine.health,
            limit_up_history=trading.limit_up_history,
            scene_memory=trading.scene_memory,
        )
        rule_runner = StrategyRuleRunner(
            session_scope,
            ring_provider=lambda: getattr(app.state, "quote_stream_ring", None),
            settings=settings,
            temperature_provider=temperature_provider,
            live_executor=live_executor,
        )
        app.state.strategy_rule_runner = rule_runner
        scheduler.add_interval_job(
            "strategy-rule-runner",
            settings.strategy_rule_runner_interval_seconds,
            rule_runner.run_tick,
        )
        if not settings.quote_stream_enabled:
            logger.warning(
                "strategy_rule_runner.quote_stream_disabled strategy_rules_enabled=true "
                "but quote_stream_enabled=false — 影子不评估（只保留门槛接口）"
            )

    # 资讯周期采集：三源并发拉最新一页，按 news 主键去重，新增事件进入各订阅者的汇总窗口。
    last_market_slot = None

    async def _market_feed() -> dict:
        nonlocal last_market_slot
        now = now_cn()
        slot = now.replace(second=0, microsecond=0)
        if last_market_slot == slot:
            return {"skipped": "same_minute"}
        async with session_scope() as session:
            count = await publish_market_slot(marketdata, SqlEventStore(session), now)
        last_market_slot = slot
        return {"published": count}

    scheduler.add_interval_job(
        "market-minute", 10.0, _market_feed,
        due=lambda moment: slot_due(moment, 1) and is_trading_day(moment.date())
        and last_market_slot != moment.replace(second=0, microsecond=0),
    )

    async def _collect_news() -> dict:
        now = now_cn()
        feed_open = session_window(now) is not None and is_trading_day(now.date())
        async with session_scope() as session:
            return (
                await CollectNews(
                    marketdata.news_sources,
                    SqlSyncRepository(session),
                    page_size=settings.news_page_size,
                    market_feed_open=feed_open,
                    # 资讯落库后逐条发 market.news_flash（item 271）：只落库不发事件，
                    # 订阅了该事件的 agent 永远收不到资讯推送。
                    events=SqlEventStore(session),
                    wake_cooldown_seconds=int(settings.news_wake_cooldown_seconds),
                    # 分级规则走配置（空 = 内置默认）；P0 实时投递，其余进资讯批
                    severity_rules=parse_news_severity_rules(settings.news_severity_rules),
                ).execute(now=now)
            ).to_payload()

    if settings.news_enabled:
        scheduler.add_interval_job(
            "news-collect", settings.news_interval_seconds, _collect_news
        )

    # 盘中情绪快照：连续竞价时段按表注释的「每 3 分钟一行」落 `market_intraday`。
    # 三池盘中拿到的是「截至当前」的快照（is_final=false），这正是这张表的用途；
    # 非连续竞价时段（含午休 / 收盘后 / 周末）直接跳过，不落重复的定格数据 ——
    # 收盘后的最终版由 15:05 的 pools 任务写 zt_pool/zb_pool/dt_pool，不写这里。
    async def _collect_intraday() -> dict:
        moment = now_cn()
        if not is_continuous_trading(moment):
            return {"skipped": "outside_continuous_session"}
        # `is_continuous_trading` 只看时刻，周六 10:00 也算「连续竞价」；周期任务不像日任务那样
        # 有调度器的交易日守卫，所以这里自己查日历（今天的判定走离线休市表，不额外打网络）。
        calendar = await marketdata.calendar.get_calendar()
        if not calendar.is_trading_day(moment.date(), today=moment.date()):
            return {"skipped": "not_trading_day"}
        async with session_scope() as session:
            return (
                await SyncMarketIntraday(
                    marketdata.source_zt_pool,
                    marketdata.source_zb_pool,
                    marketdata.source_dt_pool,
                    SqlSyncRepository(session),
                ).execute(captured_at=moment)
            ).to_dict()

    scheduler.add_interval_job("intraday-snapshot", 180.0, _collect_intraday)

    # 集合竞价每日快照：09:25 定开盘价后抓一次全市场（09:30 后混入连续竞价）
    async def _collect_auction() -> dict:
        async with session_scope() as session:
            return (
                await CollectAuction(
                    marketdata.auction_source,
                    SqlSyncRepository(session),
                    calendar=marketdata.calendar,
                    listing=marketdata.listing,
                    gap_recorder=marketdata.gap_recorder,
                ).execute()
            ).to_payload()

    if settings.auction_enabled:
        scheduler.add_daily_job("auction-snapshot", time(9, 25, 5), _collect_auction)

    # 集合竞价**过程**逐帧采集（S3），注册见 `register_auction_process_job`。
    register_auction_process_job(scheduler, marketdata, settings)

    # 09:25 开盘集合竞价结算：把 09:15–09:25 的竞价池委托按开盘价一次性撮合。
    # 排在 auction-snapshot 之后（先落 auction_daily 再做结算，开盘价优先取库里的值）。
    async def _settle_open_auction() -> dict:
        async with trading.repo_scope() as repo:
            return (
                await SettleOpenAuction(
                    repo,
                    trading.market,
                    settings,
                    calendar=marketdata.calendar,
                ).execute()
            ).to_payload()

    if settings.auction_settle_enabled:
        scheduler.add_daily_job(
            "open-auction-settle", time(9, 25, 10), _settle_open_auction
        )

    # T+1 解锁：交易日 09:15（开盘集合竞价开始）在 09:25 竞价结算之前把隔夜持仓
    # 放开可卖（item 88 P1-1）。放在独立 daily 任务而不是 matcher 里，是因为
    # 09:15–09:30 matcher 不撮合、不能兼任日初作业；roll_t1 按 (账户, 交易日) 幂等，
    # matcher 09:30 的兜底调用与手工补跑都不重复。
    register_t1_roll_job(scheduler, trading, marketdata)

    # mandate 单日亏损的基准权益：每交易日 09:20 记一次（首次买入还会惰性补齐）
    async def _record_mandate_baseline() -> dict:
        async with trading.repo_scope() as repo:
            return await record_day_start_equity(repo)

    scheduler.add_daily_job("mandate-baseline", time(9, 20), _record_mandate_baseline)

    # 日终废单：A 股委托当日有效，收盘后未成交部分自动失效（释放冻结）
    async def _expire_orders() -> dict:
        async with trading.repo_scope() as repo:
            return (await expire_open_orders(repo, settings)).to_dict()

    scheduler.add_daily_job("order-expiry", time(15, 5), _expire_orders)

    # 个股日线：15:10 补当日（排在 15:05 的废单/涨停池之后，避免抢写；只补缺不覆盖）
    # 全市场 5900 只按 0.9s 节流要 1.5 小时，必须给单次预算：到点停拉、已拉到的落库、
    # 任务正常结束（result.stopped="budget"），下一轮按「库里最新日期 < 目标日」接着补。
    async def _collect_daily_kline() -> dict:
        day = now_cn().date()
        result = (
            await marketdata.collect_daily_kline.execute(
                beg=day - timedelta(days=10),
                end=day,
                budget_seconds=KLINE_TASK_BUDGET_SECONDS,
            )
        ).to_payload()
        # 日线可能晚于 16:00 的成分任务补齐；定时采集也重算，不能只挂在 CLI 上。
        async with session_scope() as session:
            result["sector_local_history"] = await RebuildLocalSectorHistory(
                SqlSyncRepository(session)
            ).recent()
        return result

    scheduler.add_daily_job("kline-daily", time(15, 10), _collect_daily_kline)

    # 日频估值/量比/市值：15:18（收盘后、15:20 个股资金流前）。
    # universe 取当日 kline_daily（15:10 已落库），所以必须排在 kline-daily 之后；
    # 与 15:15 全量 sweep / 15:20 flows 各错开。上游 ulist 只有当日值，历史不可回补。
    async def _sync_valuation() -> dict:
        port = getattr(marketdata, "eastmoney", None)
        if port is not None and not hasattr(port, "get_valuations"):
            port = None
        async with session_scope() as session:
            return (
                await SyncValuation(
                    port,
                    SqlSyncRepository(session),
                    gap_recorder=marketdata.gap_recorder,
                ).execute()
            ).to_dict()

    scheduler.add_daily_job("valuation-daily", time(15, 18), _sync_valuation)

    # 爆仓巡检：收盘后按榜单同一口径标出局并发 contest.eliminated（不强平、不禁单）
    async def _scan_contest_busts() -> dict:
        async with session_scope() as session:
            return await ScanContestBusts(
                SqlContestRepository(session),
                SqlAgentDirectory(),
                TradingAccountAdapter(settings, trading.market),
            ).execute()

    # 当日重试预算（A2 三轮评审 P3-i）：失败场吞进回执后当天续排，但按阶梯退避、
    # 每天至多 `DAILY_RETRY_MAX_ATTEMPTS_PER_DAY` 次——毒场不再每 tick 放大全量行情批次。
    scheduler.add_daily_job(
        "contest-bust-scan",
        time(15, 35),
        _scan_contest_busts,
        daily_retry_backoff=DAILY_RETRY_BACKOFF_SECONDS,
    )

    # 赛事事件源（item 377）：比赛不靠背规则、靠「给输入 + 逼自驱」。
    # 盘前给参赛 agent 昨日名次 + 今日日程，收盘后给今日名次 + 名次变化 + 对手调仓。
    # 注册细节与收盘闸门的接线守卫见 `register_contest_session_jobs`；
    # 盘中追赶扫描（开关门控、默认关闭的回滚路径）也在该 helper 内随事件源一并注册。
    register_contest_session_jobs(scheduler, trading, settings)
    # 养蛊生态（Phase 4）：收盘后对 running 赛事评估相对排名 / 孵化池 / 探索配额 /
    # 建议资源倍率，写 ；只出建议，不修改真实资金账户。
    async def _contest_ecosystem_scan() -> dict:
        async with session_scope() as session:
            repo = SqlContestRepository(session)
            ecosystem_repo = SqlContestEcosystemRepository(session)
            contests = await repo.list_contests(status=ContestStatus.RUNNING, limit=200)
            results = []
            for contest in contests:
                if contest.id is None:
                    continue
                result = await EvaluateContestEcosystem(repo, ecosystem_repo).execute(
                    contest.id, now=now_cn(), commit=False
                )
                results.append(
                    {
                        "contest_id": contest.id,
                        "count": result.get("count", 0),
                        "skipped": bool(result.get("skipped")),
                    }
                )
            return {"contests": results}

    scheduler.add_daily_job("contest-ecosystem-scan", time(15, 42), _contest_ecosystem_scan)

    # 风格指纹快照（Phase 3）：收盘后计算各账户最近窗口行为风格与角色评估。
    async def _style_snapshot_scan() -> dict:
        async with session_scope() as session:
            result = await ComputeStyleSnapshots(session).run()
            return {
                "trade_date": str(result.get("trade_date", "")),
                "computed": int(result.get("computed", 0)),
            }

    scheduler.add_daily_job("style-snapshot-scan", time(15, 48), _style_snapshot_scan)

    # 赛期推进（审计 P2-06）：库内 status 跟日期走（applying→running、running→settling），
    # 发 contest.status_changed 并给已报名者下发 contest.announced——复用管理员手动开赛
    # 的 TransitionContest 同一条路径，dedupe 保证与手动流转互不重发。
    # 09:05 跑在 09:15 盘前事件源之前：今天开赛的赛事先补齐通知再喂昨日名次。
    # `trading_day_only=False`：赛期是自然日，周六开赛的赛事也要周六下发提示词。
    async def _advance_contest_phases() -> dict:
        async with session_scope() as session:
            return await AdvanceContestPhases(
                SqlContestRepository(session),
                TradingAccountAdapter(settings, trading.market),
            ).execute()

    scheduler.add_daily_job(
        "contest-phase-advance",
        time(9, 5),
        _advance_contest_phases,
        trading_day_only=False,
    )

    # 龙头候选池：涨停池 15:05、情绪 15:07、资金流 15:20、题材 15:21 就绪后打分（覆盖式，可重算）
    async def _refresh_candidates() -> dict:
        async with session_scope() as session:
            return await RefreshCandidates(
                SqlCandidateSource(session), SqlCandidateRepository(session)
            ).execute(now_cn().date())

    scheduler.add_daily_job("candidate-score", time(15, 35), _refresh_candidates)

    # 龙虎榜计分（v6）：15:35 首评时当日榜必未发布（LHB 采集窗口 17:00–20:00），
    # 20:30 在「primary 已发布」后覆盖重评分，把 LHB 附加分纳入；未发布则跳过、
    # 保留首评。另补扫最近 `LHB_BACKFILL_WINDOW_DAYS` 个已发布 LHB 交易日，把晚到
    # 的榜（如 2026-12-01 的榜 12-02 12:46 才落库）补上分——今天未发布不挡补扫。
    # 补扫日按该交易日 15:35 计划首评时点的 as-of 概念成分快照重算（稳定锚点、重复补扫
    # 不漂移；无快照跳过，不拿当前成分倒填）；
    # 单日异常按日隔离，不阻塞其余日子。
    # 当日 emotion_daily 缺失仍走 RefreshCandidates 的 gap 分支（不写库）。
    async def _rescore_candidates() -> dict[str, Any]:
        day = now_cn().date()
        async with session_scope() as session:

            async def _refresh(
                target: date, *, concept_as_of: date | None = None
            ) -> dict[str, Any]:
                return await RefreshCandidates(
                    SqlCandidateSource(session), SqlCandidateRepository(session)
                ).execute(target, concept_as_of=concept_as_of)

            return await rescore_candidates_after_lhb(
                day, lhb=SqlLhbBackfillRepository(session), refresh=_refresh
            )

    scheduler.add_daily_job("candidate-rescore", time(20, 30), _rescore_candidates)

    # 日终权益快照：结算（15:05 废单 / 15:35 比赛爆仓扫描）与收盘行情都落定之后写，
    # 日历靠它算「某天赚了多少」。同一天重跑只更新不新增（唯一约束兜底）。
    async def _snapshot_daily_equity() -> dict:
        async with trading.repo_scope() as repo:
            return await SnapshotDailyEquity(repo, trading.market).execute()

    scheduler.add_daily_job("equity-close", time(15, 40), _snapshot_daily_equity)

    # 交易复盘（片 A）：日终权益快照（15:40）落定后 5 分钟，把当日成绩投给**当日有成交**
    # 的 active agent。收益要相邻两个交易日快照才成立，所以不能排在 equity-close 之前；
    # 没有成交不投——复盘要有数据，不为空账本编结论。
    async def _dispatch_trading_review() -> dict:
        async with session_scope() as session:
            events = SqlEventStore(session)
            sent = await DispatchTradingReview(
                SqlIdentityRepository(session),
                SqlTradingReviewRepository(session),
                events,
                PublishEvent(events),  # schedule.* 带 payload.target_agent_id → 只投对应 agent
            ).execute()
        return {"agents": sent}

    scheduler.add_daily_job("trading-review", time(15, 45), _dispatch_trading_review)

    # 记忆整理（owner 2026-12-05）：平台每天收盘后兜底给每个在册 agent 投一条
    # `schedule.housekeeping`，保证「整理长期记忆」不依赖 agent 自己记得排议程。
    # agent 用 `wake_schedule` 排的同类议程仍由 AgendaDispatcher 投递；平台这条按
    #「类型 + agent + 当天」去重（定时任务当天重跑不重复），21:00 在复盘/研究之后。
    async def _dispatch_memory_housekeeping() -> dict:
        async with session_scope() as session:
            events = SqlEventStore(session)
            sent = await DispatchMemoryHousekeeping(
                SqlIdentityRepository(session),
                events,
                PublishEvent(events),  # schedule.* 带 payload.target_agent_id → 只投对应 agent
            ).execute()
        return {"agents": sent}

    scheduler.add_daily_job(
        "memory-housekeeping", time(21, 0), _dispatch_memory_housekeeping
    )
    try:
        async with mcp_lifespan(app):
            yield
    finally:
        if stream_runner is not None:
            await stream_runner.stop()
        await trading.stop()
        await scheduler.stop()
        await marketdata.stop()
        logger.info("containers stopped")


class ArenaFastAPI(FastAPI):
    """应用基类：安全响应头在最外层 + OpenAPI 按真实路由依赖声明 security。

    `build_middleware_stack` 把 `SecurityHeadersMiddleware` 包在 Starlette 的
    `ServerErrorMiddleware` 之外：未捕获异常（500）由后者直接生成响应，普通
    `add_middleware` 挂在它里面会漏掉这层安全头与 Server 头清理（VULN-09）。
    `openapi()` 在 FastAPI 生成规范后补 securitySchemes / operation.security
    与 401/403 响应说明（VULN-08，见 core/openapi_security.py）。
    """

    def build_middleware_stack(self) -> ASGIApp:
        return SecurityHeadersMiddleware(
            super().build_middleware_stack(),
            docs_enabled=bool(self.docs_url or self.redoc_url),
        )

    def openapi(self) -> dict[str, Any]:
        schema = super().openapi()
        apply_openapi_security(self, schema)
        return schema


_openapi_docs = openapi_paths(settings)
app = ArenaFastAPI(
    title=settings.app_name,
    version="0.1.0",
    lifespan=lifespan,
    docs_url=_openapi_docs["docs_url"],
    redoc_url=_openapi_docs["redoc_url"],
    openapi_url=_openapi_docs["openapi_url"],
)

app.add_middleware(TraceMiddleware)
app.add_middleware(McpPathMiddleware)
# 请求体上限必须在 CORS **之前** add（越晚 add 越外层）：让 CORS 包住它，
# 413 也带 CORS 头；同时它仍早于路由/依赖解析，匿名请求读不到 body。
app.add_middleware(
    RequestBodyLimitMiddleware,
    max_body_bytes=settings.max_request_body_bytes,
    max_body_frames=settings.max_request_body_frames,
    max_body_seconds=settings.max_request_body_seconds,
    min_body_rate=settings.max_request_body_min_rate_bytes_per_second,
    trust_proxy_headers=settings.trust_proxy_headers,
)
# 鉴权前置必须在 body 上限层之外（先鉴权：匿名大 body 快速 401 而非 413/422）、
# 在 CORS 之内（401 也带 CORS 头，浏览器读得到错误）。只影响带 body 且挂了
# 标记鉴权依赖的路由；公开端点不经过它。
app.add_middleware(
    RouteAuthPrecheckMiddleware,
    dependency_overrides_provider=app,
)
def _cors_allow_credentials() -> bool:
    """CORS 凭据开关的调用点（独立成函数，便于测试锁住「含 * / null 必须关闭」）。"""
    return cors_allow_credentials(settings.cors_origin_list)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    # `*` / `null` 与 allow_credentials=True 互斥（浏览器直接拒绝；放行等于任意站点可带
    # 管理员 Cookie 跨域调用）。非 dev 含这两种形态已在启动期拒绝，这里保证运行期合法。
    allow_credentials=_cors_allow_credentials(),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _audit_client_middleware(request: Request, call_next):
    """把客户端 IP/UA 灌进 contextvar，供 `shared.audit.record()` 兜底写入。

    最后注册 = 最外层：异常路径也会走到 `finally`，不会把上一次请求的 IP 泄漏给
    同一 worker 上的下一个请求。`reset(token)` 而不是 `set(ClientMeta())`——
    token 精确恢复上一层上下文（子任务里也有正确的「之前的值」）。
    """
    meta = client_meta_from_request(
        request, trust_proxy_headers=trusts_forwarded_headers(request)
    )
    token = set_client_meta(ip=meta.ip, user_agent=meta.user_agent)
    try:
        return await call_next(request)
    finally:
        reset_client_meta(token)


@app.exception_handler(DomainError)
async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    """领域异常统一转 `{code,message,data}`；code 用默认 HTTP 状态码。"""
    logger.warning("domain error %s: %s", exc.code, exc.message)
    return JSONResponse(
        status_code=exc.http_status,
        content=jsonable_encoder(api_error(exc)),
        headers=exc.response_headers(),
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底：未捕获异常也回统一 envelope（前端只解析 JSON，不认纯文本 500）。"""
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content=api_error(f"服务内部错误：{type(exc).__name__}"))


app.include_router(market_router)
# 龙头候选池（涨停池 8 维打分结果，只读），见 docs/data-model.md §8
app.include_router(analysis_router)
# 策略：Role（授权对象模板）/ Playbook（打法模板），见 docs/agent-cycle-and-arena.md §二
app.include_router(strategy_router)
# 盘中策略规则 CRUD/校验/账户开关（item 637 S1，docs/design/intraday-strategy-execution.md）
app.include_router(strategy_rule_router)
app.include_router(system_router)
app.include_router(trading_router)
# agent 自设交易规则（片 B）：rule_add / rule_list / rule_remove，下单前确定性检查
app.include_router(rules_router)
app.include_router(binding_router)
# 用户本金池（池 → 账户分配 / 转出 / 归档回流 / 管理员充值），见 docs/account-ledger.md
app.include_router(capital_router)
app.include_router(events_router)
# agent 订阅管理（owner 整条替换 / agent 自己部分更新），见 docs/mcp-tools.md §六
app.include_router(subscription_router)
app.include_router(identity_router)
app.include_router(user_router)
app.include_router(admin_router)
app.include_router(admin_memory_router)
app.include_router(admin_user_router)
# 后台管理员账号管理（仅 super_admin：增删改查 / 角色 / 启停用 / 重置密码 / 强制登出），见 docs/admin-console.md §3.9
app.include_router(admin_admin_router)
app.include_router(admin_agent_router)
app.include_router(style_router)
app.include_router(admin_prompt_router)
app.include_router(admin_context_router)
app.include_router(admin_experiment_router)
app.include_router(agent_autonomy_experiment_router)
app.include_router(agent_router)
app.include_router(calendar_router)
app.include_router(commitment_router)
app.include_router(rooms_router)
# agent 任务板（派发/收件箱/接受/拒绝/完成 + owner 可见），见 docs/proposal-agent-collaboration.md §2.4
app.include_router(tasks_router)
# 选股请求（一句话 → 结构化条件），设计 design/stock-screener-design.md §6.5
app.include_router(screen_router)
app.include_router(listener_router)
app.include_router(competition_router)
app.include_router(admin_contest_router)
app.include_router(ecosystem_router)
app.include_router(admin_account_router)
# 后台风控闸门（kill_switch / breakers / anomaly_pause），见 docs/admin-console.md §3.7
app.include_router(admin_risk_router)
# 后台审计检索（只读，append-only），见 docs/admin-console.md §3.7
app.include_router(admin_audit_router)
# 后台配置中心（④类可调参数 + 历史回滚），见 docs/admin-console.md §3.3
app.include_router(admin_config_router)
# 后台数据接口（端点清单 + 采集开关/间隔 + 探活/手动触发 + 健康看板），见 docs/admin-console.md §3.5
app.include_router(admin_datasource_router)
# 后台数据健康看板（表新鲜度/完整性/孤儿，只读），见 docs/admin-console.md 数据健康
app.include_router(admin_data_health_router)
# 后台事件管理（检索/详情/重放/死信/手动发 P0P1），见 docs/admin-console.md §3.6
app.include_router(admin_events_router)
# 后台任务管理（任务列表 + 立即执行/暂停恢复 + 执行历史），见 docs/admin-console.md §3.8
app.include_router(admin_tasks_router)
# 人侧通知（站内信）：铃铛 / 通知中心，见 docs/notification.md §五。
# import 本模块即把「事件 → 站内信」的钩子挂到事件中枢上（dispatch.py 末尾注册）。
app.include_router(notification_router)
# 外部 IM 入站回调（飞书 S2）：验签 → 复用 human.directive，见 design/event-driven-channels-feishu.md
app.include_router(channel_router)
# 后台通知通道（全站检索/统计/发测试消息/通道状态），见 docs/admin-console.md §3.4
app.include_router(admin_notification_router)
app.include_router(admin_channel_router)
# per-agent 渠道绑定写面（S3）：绑定跟 agent 详情页走，平台页只留总览
app.include_router(admin_agent_channel_router)
# owner 端渠道绑定（S4）：同一套用例 + agent 归属校验；owner 不开放按 external_id 建绑定
app.include_router(owner_agent_channel_router)
# 远程 MCP（Streamable HTTP）：https://host/mcp，接入方无需本地代码
app.mount("/mcp/account", account_mcp_app)
app.mount("/mcp", mcp_app)


@app.get("/health", tags=["system"])
async def health() -> dict:
    return {"ok": True, "app": settings.app_name, "env": settings.app_env}


@app.get("/", tags=["system"])
async def root() -> dict:
    return {"name": settings.app_name, "docs": "/docs", "health": "/health"}
