"""MCP 工具清单一致性：代码 ↔ 文档 ↔ 技能包三方对齐（漂了就挂测试）。

工具「能拿到 200」在本仓库没有 DB 集成测试环境（tests 全是不碰库的单测），所以分两层守：
1. 每个新工具封装的 `(method, path)` 必须在 app 的 OpenAPI 里注册——写错路径/漏挂路由会 404，这里先挂；
2. 用 stub 的 `_request` 把工具调一遍，断言参数被正确透传、返回仍是 `{fact,gap,evidence,as_of}`。
真正的「200 + 真实数据」由门禁里的端到端链路兜底，不在单测里假装。

工具清单已从 SKILL.md 挪进技能包的 `references/tools-*.md`（SKILL.md 太贵，每次加载都进上下文），
所以「代码 ↔ 清单」这一层对着包里的文件守。
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from app.agent.api import mcp_server
from app.identity.application.skill_package import build_skill_zip
from tests.identity_fixtures import agent_uuid

BACKEND = Path(__file__).resolve().parents[1]
SKILL_PATH = BACKEND / "app/identity/api/SKILL.md"

#: 全量工具数。2026-11-27 item 274 片 3 合并同形族 8 组：87 → 76
#: （池四工具 / 账户两工具 / 委托成交 / 风控两视角 / 龙虎榜两切面 / 候选两粒度 /
#: 标的入口 / 任务三动作）。P0 已移除 capital_allocate / capital_withdraw，资金池只留
#: 只读 capital_pool_get。2026-11-30 item 275 D2 新增账户级主打法绑定：76 → 77。
#: 2026-11-30 item 275 D4 新增换角色申请 agent_config_request：77 → 78。
#: 2026-12-02 行情观测补齐 depth_get / speed_get / sector_speed_get：78 → 81。
#: 2026-12-05 记忆检索 memory_search（自主进化 Phase 3 片 C）：81 → 82。
#: 2026-12-05 自主进化片 B 新增 agent 自设交易规则 rule_add / rule_list / rule_remove：82 → 85。
#: 2026-12-07 审计缺口 #1 新增「为什么没叫醒我」查询 wake_skip_list：85 → 86。
#: 2026-12-07 审计缺口 #12 新增相对强度 relative_strength_get（单票 + 榜单）：86 → 87。
#: 2026-12-07 审计缺口 #14 新增板块概况 / 板块资金历史：87 → 89
#: （#11 指数 K 线/分时扩展进已有 kline_get / minute_get，不增工具）。
#: 2026-12-07 P3 agent 能力补全：交易日历 calendar_get：89 → 90
#: （龙虎榜营业部画像 / 历史日期扩展进已有 dragon_tiger_get 的 view，不增工具）。
#: 2026-12-09 选股引擎 S3：screen_fields / screen_query / screen_explain：90 → 93
#: （MCP 只转 REST /api/v1/analysis/screen/*，不直连数据库）。
#: 2026-12-09 选股 S4：screen_result_submit（human.screen_request 的唯一回传通道）：93 → 94。
#: 2026-12-10 竞价过程 S5：auction_process_get（读 auction_frame 帧序列）：94 → 95。
#: 2026-12-11 记忆删除传播：memory_file_delete（删服务端快照，幂等）：95 → 96。
#: 2026-12-15 执行链 S3：order_replace / order_cancel_all：96 → 98。
#: 2026-12-16 主动记忆第二片：session_search（双方可见原话检索，无向量）：98 → 99。
#: 2026-12-16 核心记忆与习惯：discipline_list / discipline_propose / memory_scene：99 → 102。
#: 2026-12-16 盘前承诺：commitment_add / list / cancel / reply / tools：102 → 107。
#: 2026-12-17 成长闭环：discipline_feedback（过程证据/反例）：107 → 108。
#: 2026-12-21 选股回测（item 581）：screen_backtest（只读选股回测 + T+N 前向收益 + 情绪分层）：108 → 109。
#: 2026-12-24 交易日志/反事实归因/版本化打法账本（item 634）：
#: journal_add/journal_list/journal_get/journal_review/journal_stats/playbook_versions：109 → 115。
#: 2026-12-24 唤醒行情流（item 630）：stream_read（按需只读最近行情流窗口/降采样/raw 短窗）：115 → 116。
#: 2026-12-25 M3 行情流订阅（item 631）：stream_subscribe/stream_unsubscribe（租约 TTL/配额）：116 → 118。
#: 2026-12-25 盘中回放（item 636）：intraday_replay（确定性 tick+五档回放 / 同链路撮合 / 日内指标）：118 → 119。
#: 2026-12-25 盘中市场温度/情绪/微观结构特征（item 633）：market_temperature_get /
#: stock_temperature_get / sector_temperature_get：119 → 122。
#: 2026-12-25 策略试验预算（item 635）：trial_budget_create/list/get/update/pause/resume/
#: retire/evaluate：122 → 130。
#: 2026-12-25 策略规则 S1（item 637）：strategy_rule_create/save_draft/validate/get/list：130 → 135。
#: 2026-12-25 策略规则 S2（item 640）：strategy_rule_run_gate/shadow/activate：135 → 138。
#: 2026-12-25 策略规则 S3（item 641）：strategy_rule_pause/resume/retire/health：138 → 142。
#: 2026-12-25 策略规则 S4（item 642）：strategy_rule_signals/stats：142 → 144。
#: 2026-12-28 动态分析补全：sector_trend_matrix_get/sector_rotation_get/theme_validation_get/forward_return_get：144 → 148。
#: 2026-12-29 全量闭环：promise_add/action_resolve/action_metrics_get：148 → 151。
EXPECTED_TOOL_COUNT = 152

#: 本片新增的工具 → 它们封装的 REST 端点（method, path）。
NEW_TOOLS: dict[str, tuple[str, str]] = {
    "stream_read": ("GET", "/api/v1/market/stream"),
    "stream_subscribe": ("POST", "/api/v1/market/stream/subscriptions"),
    "stream_unsubscribe": ("DELETE", "/api/v1/market/stream/subscriptions"),
    "ledger_get": ("GET", "/api/v1/portfolio/ledger"),
    "session_rotate": ("POST", "/api/v1/agent/session/rotate"),
    # item 274 片 3：同形族合并后的判别参数工具
    "account_query": ("GET", "/api/v1/portfolio/accounts"),
    "order_query": ("GET", "/api/v1/portfolio/order"),
    "pool_get": ("GET", "/api/v1/market/limit-up-pool"),
    "risk_get": ("GET", "/api/v1/risk/kill-switch"),
    "dragon_tiger_get": ("GET", "/api/v1/market/dragon-tiger"),
    # P3：交易日历（龙虎榜 profiles/dates 扩展进 dragon_tiger_get，不新增工具）
    "calendar_get": ("GET", "/api/v1/market/calendar"),
    "stock_get": ("GET", "/api/v1/market/stock/{code}/profile"),
    "task_update": ("POST", "/api/v1/agent/tasks/{task_id}/accept"),
    # 片 B：agent 自设交易规则（归 agent 自己，agent_id 从身份取）
    "rule_add": ("POST", "/api/v1/rules"),
    "rule_list": ("GET", "/api/v1/rules"),
    "rule_remove": ("DELETE", "/api/v1/rules/{rule_id}"),
    # 核心记忆与习惯：纪律/习惯规范记录 + 场景必取/检查习惯
    "discipline_list": ("GET", "/api/v1/agents/{agent_id}/memory/disciplines"),
    "discipline_propose": (
        "POST",
        "/api/v1/agents/{agent_id}/memory/disciplines/proposals",
    ),
    "memory_scene": ("POST", "/api/v1/agents/{agent_id}/memory/scene"),
    # 审计缺口 #1：agent 自己查 subscription_skip（为什么没叫醒我）
    "wake_skip_list": ("GET", "/api/v1/agent/wake-skips"),
    # 审计缺口 #12：相对强度（个股 + 榜单同一工具的个股分支）
    "relative_strength_get": ("GET", "/api/v1/market/relative-strength/{code}"),
    "emotion_get": ("GET", "/api/v1/market/emotion"),
    # item 633：盘中市场温度概览 / 个股微观结构 / 板块温度（只读特征快照）
    "market_temperature_get": ("GET", "/api/v1/market/market-temperature"),
    "stock_temperature_get": ("GET", "/api/v1/market/market-temperature/stock/{code}"),
    "sector_temperature_get": ("GET", "/api/v1/market/market-temperature/sector/{sector_code}"),
    # 2026-12-28 动态分析补全：板块趋势矩阵 / 盘中轮动 / 题材次日验证 / 前向收益导出
    "sector_trend_matrix_get": ("GET", "/api/v1/market/sector-trend-matrix"),
    "sector_rotation_get": ("GET", "/api/v1/market/sector-rotation"),
    "theme_validation_get": ("GET", "/api/v1/market/theme-validation"),
    # 2026-12-29 全量闭环：简化承诺登记 + 平台动作台账
    "promise_add": ("POST", "/api/v1/promises"),
    "action_resolve": ("POST", "/api/v1/actions/resolve"),
    "action_metrics_get": ("GET", "/api/v1/actions"),
    "forward_return_get": ("GET", "/api/v1/market/forward-returns"),
    "limit_up_ladder_get": ("GET", "/api/v1/market/limit-up-ladder"),
    "auction_get": ("GET", "/api/v1/market/auction"),
    "auction_process_get": ("GET", "/api/v1/market/auction/process"),
    "sector_water_get": ("GET", "/api/v1/market/sector-water"),
    "ranking_get": ("GET", "/api/v1/market/ranking"),
    "index_snapshot_get": ("GET", "/api/v1/market/index-snapshot"),
    "sector_board_get": ("GET", "/api/v1/market/sector-board"),
    "sector_pool_get": ("GET", "/api/v1/market/sector-pool"),
    "zt_reasons_get": ("GET", "/api/v1/market/zt-reasons"),
    "candidate_get": ("GET", "/api/v1/analysis/candidates/{code}"),
    "watchlist_get": ("GET", "/api/v1/watchlist"),
    "plan_list": ("GET", "/api/v1/plans"),
    "note_list": ("GET", "/api/v1/notes"),
    "agenda_list": ("GET", "/api/v1/agenda"),
    "agenda_done": ("POST", "/api/v1/agenda/{agenda_id}/done"),
    "playbook_update": ("PUT", "/api/v1/strategy/playbooks/{key}"),
    "playbook_delete": ("DELETE", "/api/v1/strategy/playbooks/{key}"),
    "role_share": ("PUT", "/api/v1/strategy/roles/{name}/share"),
    "playbook_share": ("PUT", "/api/v1/strategy/playbooks/{key}/share"),
    "minute_get": ("GET", "/api/v1/market/minute/{code}"),
    # 2026-12-02 行情观测补齐：五档盘口 + 个股/板块涨速
    "depth_get": ("GET", "/api/v1/market/depth/{code}"),
    "speed_get": ("GET", "/api/v1/market/speed/{code}"),
    "sector_speed_get": ("GET", "/api/v1/market/sector-speed/{code}"),
    "overseas_get": ("GET", "/api/v1/market/overseas"),
    "subscribe_list": ("GET", "/api/v1/agent/subscription"),
    "subscribe_update": ("PATCH", "/api/v1/agent/subscription"),
    # item 152：打板细节 / 板块成分 / 名称解析
    "sector_members_get": ("GET", "/api/v1/market/sector/{sector_code}/members"),
    "seal_snapshot_get": ("GET", "/api/v1/market/seal-snapshot/{code}"),
    # item 111 S5：任务板
    "task_assign": ("POST", "/api/v1/agent/tasks"),
    "task_list": ("GET", "/api/v1/agent/tasks"),
    # item 243 S5：agent 产出（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记）
    "output_write": ("POST", "/api/v1/agents/{agent_id}/outputs"),
    "output_list": ("GET", "/api/v1/agents/{agent_id}/outputs"),
    "output_read": ("GET", "/api/v1/agents/{agent_id}/outputs/{slug}"),
    # item 275 D2：账户级主打法（agent 只能改自己已绑定账户，白名单内）
    "account_playbook_bind": ("PUT", "/api/v1/agent/accounts/{account_id}/playbook"),
    # item 275 D4：申请换角色（只提申请，批准权在 owner）
    "agent_config_request": ("POST", "/api/v1/agent/config-requests"),
    # 自主进化 Phase 3 片 C：检索自己的主题记忆（只读）
    "memory_search": ("GET", "/api/v1/agents/{agent_id}/memory/search"),
    "memory_graph_search": ("GET", "/api/v1/agents/{agent_id}/memory/graph/search"),
    # 记忆删除传播：删自己的一份服务端快照（幂等；本地文件不动）
    "memory_file_delete": ("DELETE", "/api/v1/agents/{agent_id}/memory/files"),
    # 审计缺口 #14：板块概况 + 板块资金历史（#11 指数 K 线/分时复用 kline_get/minute_get）
    "sector_profile_get": ("GET", "/api/v1/market/sector/{sector_code}/profile"),
    "sector_flow_history_get": ("GET", "/api/v1/market/sector/{sector_code}/flow-history"),
    # 选股引擎 S3：字段目录 / 结构化查询 / 解释（只转 REST）
    "screen_fields": ("GET", "/api/v1/analysis/screen/fields"),
    "screen_query": ("POST", "/api/v1/analysis/screen/agent/query"),
    "screen_explain": ("POST", "/api/v1/analysis/screen/agent/explain"),
    "screen_backtest": ("POST", "/api/v1/analysis/screen/backtest"),
    "intraday_replay": ("POST", "/api/v1/analysis/intraday-replay"),
    # 选股 S4：agent 回传一句话请求的解析结果（只转 agent 侧 REST）
    "screen_result_submit": ("POST", "/api/v1/agent/screen/requests/{request_id}/result"),
    # 执行链 S3：单事务改单 + 批量撤
    "order_replace": ("PUT", "/api/v1/order/{order_id}"),
    "order_cancel_all": ("POST", "/api/v1/order/cancel-all"),
    # item 634：交易日志 / 事后反事实复盘 / 统计归因 / 版本化打法账本
    "journal_add": ("POST", "/api/v1/strategy/journal"),
    "journal_list": ("GET", "/api/v1/strategy/journal"),
    "journal_get": ("GET", "/api/v1/strategy/journal/{journal_id}"),
    "journal_review": ("POST", "/api/v1/strategy/journal/{journal_id}/review"),
    "journal_stats": ("GET", "/api/v1/strategy/journal/stats"),
    "playbook_versions": ("GET", "/api/v1/strategy/playbooks/{key}/versions"),
    # item 637 S1：策略规则（只建规则/存草稿/校验/查，不执行交易）
    "strategy_rule_create": ("POST", "/api/v1/strategy/rules"),
    "strategy_rule_save_draft": (
        "PUT",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}",
    ),
    "strategy_rule_validate": (
        "POST",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}/validate",
    ),
    "strategy_rule_get": ("GET", "/api/v1/strategy/rules/{rule_id}"),
    "strategy_rule_list": ("GET", "/api/v1/strategy/rules"),
    # item 640 S2：回放门槛 / 进影子 / 启用（影子不下单）
    "strategy_rule_run_gate": (
        "POST",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}/replay-gate",
    ),
    "strategy_rule_shadow": (
        "POST",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}/shadow",
    ),
    "strategy_rule_activate": (
        "POST",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}/activate",
    ),
    # item 641 S3：暂停 / 恢复 / 退役 / 健康快照（策略模拟盘执行控制）
    "strategy_rule_pause": (
        "POST",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}/pause",
    ),
    "strategy_rule_resume": (
        "POST",
        "/api/v1/strategy/rules/{rule_id}/versions/{version}/resume",
    ),
    "strategy_rule_retire": ("POST", "/api/v1/strategy/rules/{rule_id}/retire"),
    "strategy_rule_health": ("GET", "/api/v1/strategy/strategy-health"),
    # item 642 S4：信号列表 / 按日统计（只读可观测）
    "strategy_rule_signals": ("GET", "/api/v1/strategy/rules/{rule_id}/versions/{version}/signals"),
    "strategy_rule_stats": ("GET", "/api/v1/strategy/rules/{rule_id}/versions/{version}/stats"),
}

#: 必填参数（调用时补上，其它工具全用默认值）。
REQUIRED_ARGS: dict[str, dict[str, Any]] = {
    "promise_add": {"title": "明早提醒我看盘", "due_at": "2026-12-30T09:30:00+08:00"},
    "action_resolve": {"action_id": 1, "status": "dismissed"},
    "pool_get": {"kind": "zt"},
    "candidate_get": {"code": "600519"},
    "minute_get": {"code": "600519"},
    "depth_get": {"code": "600519"},
    "speed_get": {"code": "600519"},
    "sector_speed_get": {"code": "BK0475"},
    "stock_get": {"code": "600519"},
    "relative_strength_get": {"code": "600519"},
    "auction_process_get": {"code": "600519"},
    "sector_members_get": {"code": "BK0475"},
    "sector_profile_get": {"code": "BK0475"},
    "sector_flow_history_get": {"code": "BK0475"},
    "stock_temperature_get": {"code": "600519"},
    "sector_temperature_get": {"code": "BK0475"},
    "forward_return_get": {"codes": "600519"},
    "screen_result_submit": {"request_id": "test-request", "status": "parsed"},
    "order_replace": {"order_id": 1, "price": 10.0, "qty": 100},
    "seal_snapshot_get": {"code": "002199"},
    "stream_subscribe": {"codes": "600000"},
    "agenda_done": {"agenda_id": 1},
    "note_add": {"claim": "缩量回踩", "evidence": "stub", "confidence": 0.5},
    "wake_done": {"session_id": "test-session", "outcome": "noop"},
    "playbook_update": {"key": "daban"},
    "playbook_delete": {"key": "daban"},
    "role_share": {"name": "自定义低吸", "shared": True},
    "playbook_share": {"key": "agent_mine", "shared": True},
    "task_assign": {"to_agent_id": agent_uuid(2), "title": "调研银行板块"},
    "task_update": {"task_id": 1, "action": "accept"},
    "output_write": {
        "path": "outputs/diary/2026-11-26-盘后复盘.md",
        "kind": "diary",
        "title": "盘后复盘",
        "content": "# 盘后复盘\n\n空仓过夜。",
    },
    "output_read": {"slug": "2026-11-26-盘后复盘"},
    "account_playbook_bind": {"account_id": agent_uuid(1), "playbook_id": 1},
    "agent_config_request": {
        "kind": "role",
        "target": "稳健打板手",
        "reason": "研究角色需要开仓权限",
    },
    "memory_search": {"q": "风控"},
    "memory_graph_search": {"q": "风控"},
    "memory_file_delete": {"path": "memory/2026-11-30-结论.md"},
    # 片 B：agent 自设交易规则
    "rule_add": {"rule_type": "max_position_pct", "params": {"max_pct": 20}, "note": "单票别押太重"},
    "rule_remove": {"rule_id": 1},
    "discipline_propose": {
        "id": "d-limit-up-review",
        "title": "近60日收盘涨停过不追",
        "scenes": ["screen", "buy"],
    },
    "memory_scene": {"scene": "buy", "codes": ["600519"]},
    # 选股引擎 S3：query 是 DSL 对象，原样转给 REST
    "screen_query": {
        "query": {
            "where": {"and": [{"field": "volume_ratio", "op": ">=", "value": 2}]},
            "order_by": [{"field": "volume_ratio", "dir": "desc"}],
            "limit": 50,
        }
    },
    "screen_explain": {"query": {"where": {"field": "is_st", "op": "=", "value": False}}},
    "screen_backtest": {
        "start_date": "2026-11-02",
        "end_date": "2026-11-13",
        "where": {"field": "change_pct_1d", "op": ">", "value": 0.1},
        "forward_days": [3, 5],
    },
    # item 634：交易日志 / 反事实归因 / 版本化打法账本
    "journal_add": {"decision": "buy", "reason": "首板回封，冲高试仓"},
    "journal_get": {"journal_id": 1},
    "journal_review": {"journal_id": 1, "verdict": "right"},
    "playbook_versions": {"key": "daban"},
    "intraday_replay": {
        "start_date": "2026-11-02",
        "end_date": "2026-11-03",
        "strategy": {"kind": "declarative", "params": {"sizing_pct": 10}},
        "codes": ["600519"],
    },
    # item 635：策略试验预算
    "trial_budget_create": {
        "account_id": agent_uuid(1),
        "playbook_key": "daban",
        "name": "首板小仓试错",
        "max_loss_per_trade": 200,
        "max_trades_total": 10,
    },
    "trial_budget_get": {"budget_id": 1},
    "trial_budget_pause": {"budget_id": 1, "reason": "回撤偏大先停"},
    "trial_budget_resume": {"budget_id": 1, "reason": "复盘后继续试错"},
    "trial_budget_retire": {"budget_id": 1, "reason": "结论是不适合该打法"},
    "trial_budget_evaluate": {"budget_id": 1},
    # item 637 S1：策略规则
    "strategy_rule_create": {
        "account_id": agent_uuid(1),
        "name": "首板回封规则",
    },
    "strategy_rule_save_draft": {"rule_id": 1, "version": 1, "spec": {"schema_version": 1}},
    "strategy_rule_validate": {"rule_id": 1, "version": 1},
    "strategy_rule_get": {"rule_id": 1},
    # item 640 S2：门槛日期与 config 可选，必填只有 rule_id + version
    "strategy_rule_run_gate": {"rule_id": 1, "version": 1},
    "strategy_rule_shadow": {"rule_id": 1, "version": 1},
    "strategy_rule_activate": {"rule_id": 1, "version": 1},
    # item 641 S3：控制面（retire 需 confirm=true）
    "strategy_rule_pause": {"rule_id": 1, "version": 1},
    "strategy_rule_resume": {"rule_id": 1, "version": 1},
    "strategy_rule_retire": {"rule_id": 1, "confirm": True},
    # item 642 S4：version 可选（缺省由工具先查规则当前版本）；清单测试按显式 version 校验 REST 映射
    "strategy_rule_signals": {"rule_id": 1, "version": 1},
    "strategy_rule_stats": {"rule_id": 1, "version": 1},
}


class _Recorder:
    """替身 `_request`：记下 (method, path, params/json)，返回固定 envelope。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response: dict[str, Any] = {
            "fact": {"ok": True},
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-11-21T15:05:00+08:00",
        }

    async def __call__(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        if path == "/api/v1/agent/me":
            # 产出工具靠 `agent/me` 的 fact.agent_id 拼 `/agents/{agent_id}/...`
            return {**self.response, "fact": {"ok": True, "agent_id": str(agent_uuid(1))}}
        return self.response


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(mcp_server, "_request", recorder)
    return recorder


async def _tool_names() -> list[str]:
    """**注册**的工具名（不过角色闸门）。

    这里测的是注册完整性（工具数、文档/技能包覆盖），不是可见性——item 436（工具全放开）
    起 `tools/list` 就是这份全集，不再依赖 `/api/v1/agent/me`（`tests/test_role_gate.py`
    覆盖「直通、不读角色」这半）。
    """
    return [tool.name for tool in mcp_server.server._tool_manager.list_tools()]


# ---------------------------------------------------------------- 工具总数


async def test_tool_count_matches_source() -> None:
    names = await _tool_names()
    assert len(names) == EXPECTED_TOOL_COUNT
    assert len(set(names)) == len(names), "工具名重复"
    source = (BACKEND / "app/agent/api/mcp_server.py").read_text(encoding="utf-8")
    assert source.count("@server.tool(") == EXPECTED_TOOL_COUNT


async def test_catalog_read_tools_still_registered() -> None:
    """角色/打法目录读 4 个仍在注册表里（工具全放开后可见性分层下线，注册面不变）。"""
    names = set(await _tool_names())
    assert {"role_list", "role_get", "playbook_list", "playbook_get"} <= names
    assert EXPECTED_TOOL_COUNT == 152


async def test_all_new_tools_registered() -> None:
    names = set(await _tool_names())
    assert set(NEW_TOOLS) <= names


# ---------------------------------------------------------------- REST 端点


@pytest.mark.parametrize("tool_name", sorted(NEW_TOOLS))
async def test_new_tool_rest_endpoint_registered(tool_name: str) -> None:
    """封装的 REST 路由必须真的挂了（写错前缀/漏 include_router 在这里就红，不用等 404）。"""
    from app.main import app

    method, path = NEW_TOOLS[tool_name]
    assert method.lower() in app.openapi()["paths"].get(path, {}), f"{method} {path} 未注册"


@pytest.mark.parametrize("tool_name", sorted(NEW_TOOLS))
async def test_new_tool_calls_its_rest_endpoint(tool_name: str, calls: _Recorder) -> None:
    """stub `_request`，断言工具透传到正确的 method/path，且返回仍是四段 envelope。"""
    tool = getattr(mcp_server, tool_name)
    result = await tool(**REQUIRED_ARGS.get(tool_name, {}))
    method, path = NEW_TOOLS[tool_name]
    required = REQUIRED_ARGS.get(tool_name, {})
    # 一次填完所有占位符（分多次 format 会因未消费的占位符报 KeyError）
    path = path.format(
        code=required.get("code"),
        sector_code=required.get("code"),
        key=required.get("key"),
        name=required.get("name"),
        agenda_id=required.get("agenda_id"),
        task_id=required.get("task_id"),
        agent_id=agent_uuid(1),
        slug=required.get("slug"),
        account_id=required.get("account_id"),
        rule_id=required.get("rule_id"),
        request_id=required.get("request_id"),
        order_id=required.get("order_id"),
        journal_id=required.get("journal_id"),
        budget_id=required.get("budget_id"),
        version=required.get("version"),
    )
    assert calls.calls[-1]["method"] == method
    assert calls.calls[-1]["path"] == path
    assert result["fact"] is not None and result["gap"] is None
    assert set(result) == {"fact", "gap", "evidence", "as_of"}


# ---------------------------------------------------------------- 参数边界


async def test_discipline_propose_forwards_scope_and_process_evidence(
    calls: _Recorder,
) -> None:
    """工具描述承诺的 scope/invalid_when/evidence_refs 必须真的进 payload，不能静默丢。"""
    await mcp_server.discipline_propose(
        id="d-account-only",
        title="这个账户不加杠杆",
        scenes=["buy"],
        kind="review_suggestion",
        invalid_when="账户资金规模变化后重新评估",
        evidence_refs=["run-530"],
        scope={"account": str(agent_uuid(2))},
    )
    payload = calls.calls[-1]["json"]
    assert payload["invalid_when"] == "账户资金规模变化后重新评估"
    assert payload["evidence_refs"] == ["run-530"]
    assert payload["scope"] == {"account": str(agent_uuid(2))}


async def test_default_params(calls: _Recorder) -> None:
    await mcp_server.ledger_get()
    assert calls.calls[-1]["params"] == {"limit": 100}
    await mcp_server.risk_get()
    assert calls.calls[-1]["path"] == "/api/v1/risk/kill-switch"
    await mcp_server.risk_get(view="breakers")
    assert calls.calls[-1]["params"] == {"status": "active", "limit": 50}
    await mcp_server.pool_get(kind="broken")
    assert calls.calls[-1]["params"] == {"page": 1, "page_size": 200}
    await mcp_server.pool_get(kind="zt")
    assert calls.calls[-1]["params"] == {"page": 1, "page_size": 200}
    await mcp_server.pool_get(kind="zt", page=2, page_size=50)
    assert calls.calls[-1]["params"] == {"page": 2, "page_size": 50}
    await mcp_server.pool_get(kind="sprint", trade_date=None)
    assert calls.calls[-1]["params"] == {"page": 1, "page_size": 200}
    await mcp_server.sector_flow_get()
    assert calls.calls[-1]["params"] == {"kind": "industry", "page": 1, "page_size": 200}
    await mcp_server.auction_get()
    assert calls.calls[-1]["params"] == {"limit": 50, "page": 1}
    await mcp_server.auction_get(page=3, page_size=100)
    assert calls.calls[-1]["params"] == {"limit": 50, "page": 3, "page_size": 100}
    await mcp_server.auction_process_get(code="600519")
    assert calls.calls[-1]["params"] == {"code": "600519", "limit": 200}
    await mcp_server.auction_process_get(
        code="600519",
        trade_date=date(2026, 12, 10),
        start_time="09:16",
        end_time="09:24",
        limit=50,
    )
    assert calls.calls[-1]["params"] == {
        "code": "600519",
        "limit": 50,
        "trade_date": "2026-12-10",
        "start_time": "09:16",
        "end_time": "09:24",
    }
    await mcp_server.sector_water_get()
    assert calls.calls[-1]["params"] == {"kind": "industry", "limit": 8}
    await mcp_server.ranking_get()
    assert calls.calls[-1]["params"] == {
        "sort": "change_pct",
        "direction": "desc",
        "page": 1,
        "page_size": 20,
    }
    await mcp_server.ranking_get(sort="amount", direction="asc", page=2, page_size=50)
    assert calls.calls[-1]["params"] == {
        "sort": "amount",
        "direction": "asc",
        "page": 2,
        "page_size": 50,
    }
    await mcp_server.sector_board_get()
    assert calls.calls[-1]["params"] == {
        "kind": "industry",
        "sort": "share",
        "page": 1,
        "page_size": 50,
    }
    await mcp_server.sector_board_get(kind="concept", q="储能", sort="zt")
    assert calls.calls[-1]["params"] == {
        "kind": "concept",
        "sort": "zt",
        "page": 1,
        "page_size": 50,
        "q": "储能",
    }
    await mcp_server.sector_pool_get()
    assert calls.calls[-1]["params"] == {"kind": "industry", "limit": 10}
    await mcp_server.pool_get(kind="dt")
    assert calls.calls[-1]["params"] == {"page": 1, "page_size": 200}
    await mcp_server.index_snapshot_get()
    assert "params" not in calls.calls[-1]
    await mcp_server.zt_reasons_get()
    assert "params" not in calls.calls[-1]
    await mcp_server.news_get()
    assert calls.calls[-1]["params"] == {"limit": 20, "page": 1}
    await mcp_server.news_get(limit=5, page=2)
    assert calls.calls[-1]["params"] == {"limit": 5, "page": 2}
    # q 只在真的传了才带上：空串当没传，别把 `q=""` 发给后端当「搜索空词」
    await mcp_server.news_get(q="停牌")
    assert calls.calls[-1]["params"] == {"limit": 20, "page": 1, "q": "停牌"}
    await mcp_server.news_get(q="")
    assert calls.calls[-1]["params"] == {"limit": 20, "page": 1}
    await mcp_server.plan_list()
    assert calls.calls[-1]["params"] == {"limit": 50}
    await mcp_server.note_list()
    assert calls.calls[-1]["params"] == {"limit": 50}
    await mcp_server.watchlist_get()
    assert calls.calls[-1]["params"] == {}


async def test_market_temperature_params(calls: _Recorder) -> None:
    """温度三工具：概览无参、个股默认带全窗口参数、板块只在给了 kind 时才发。"""
    await mcp_server.market_temperature_get()
    assert calls.calls[-1]["method"] == "GET"
    assert calls.calls[-1]["path"] == "/api/v1/market/market-temperature"
    assert "params" not in calls.calls[-1]

    await mcp_server.stock_temperature_get(code="600519")
    assert calls.calls[-1]["path"] == "/api/v1/market/market-temperature/stock/600519"
    assert calls.calls[-1]["params"] == {
        "window_seconds": 180,
        "include_points": "true",
        "include_relative_strength": "true",
    }
    await mcp_server.stock_temperature_get(
        code="600519",
        window_seconds=60,
        include_points=False,
        include_relative_strength=False,
    )
    assert calls.calls[-1]["params"] == {
        "window_seconds": 60,
        "include_points": "false",
        "include_relative_strength": "false",
    }

    await mcp_server.sector_temperature_get(code="BK0475")
    assert calls.calls[-1]["path"] == "/api/v1/market/market-temperature/sector/BK0475"
    assert "params" not in calls.calls[-1]
    await mcp_server.sector_temperature_get(code="BK0475", kind="industry")
    assert calls.calls[-1]["params"] == {"kind": "industry"}


async def test_relative_strength_get_branches(calls: _Recorder) -> None:
    """一工具两粒度：给 code 走单票、不给走榜单；分页参数只属于榜单分支。"""
    await mcp_server.relative_strength_get(code="600519")
    assert calls.calls[-1]["path"] == "/api/v1/market/relative-strength/600519"
    assert calls.calls[-1]["params"] == {"window": 20, "benchmark": "hs300"}

    await mcp_server.relative_strength_get(
        code="600519", window=60, benchmark="sector", sector="BK0475"
    )
    assert calls.calls[-1]["params"] == {
        "window": 60,
        "benchmark": "sector",
        "sector": "BK0475",
    }

    await mcp_server.relative_strength_get(
        window=20, benchmark="sh", direction="asc", page=2, page_size=50
    )
    assert calls.calls[-1]["path"] == "/api/v1/market/relative-strength-ranking"
    assert calls.calls[-1]["params"] == {
        "window": 20,
        "benchmark": "sh",
        "direction": "asc",
        "page": 2,
        "page_size": 50,
    }


async def test_ranking_keeps_rest_pagination_envelope(calls: _Recorder) -> None:
    """分页信封是 REST 出的，MCP 只透传：items 与 pagination 的键不能被改名/丢掉。"""
    calls.response = {
        "fact": {
            "items": [{"code": "600000"}],
            "count": 1,
            "total": 5400,
            "pagination": {"page": 1, "page_size": 20, "total": 5400, "has_more": True},
        },
        "gap": None,
        "evidence": "stub",
        "as_of": "2026-11-21T15:05:00+08:00",
    }
    result = await mcp_server.ranking_get()
    assert result["fact"]["items"] == [{"code": "600000"}]
    assert result["fact"]["pagination"] == {
        "page": 1,
        "page_size": 20,
        "total": 5400,
        "has_more": True,
    }


async def test_trade_date_uses_canonical_market_name(calls: _Recorder) -> None:
    """行情/分析两层统一发规范名 `trade_date`；`date` 由 REST 侧别名接收（item 143）。"""
    from datetime import date

    await mcp_server.emotion_get(trade_date=date(2026, 11, 21))
    assert calls.calls[-1]["params"] == {"trade_date": "2026-11-21"}
    await mcp_server.candidate_get(trade_date=date(2026, 11, 21), role="真龙")
    assert calls.calls[-1]["params"] == {"trade_date": "2026-11-21", "role": "真龙"}
    await mcp_server.candidate_get(code="600519")
    assert calls.calls[-1]["path"] == "/api/v1/analysis/candidates/600519"


async def test_playbook_update_sends_only_given_fields(calls: _Recorder) -> None:
    await mcp_server.playbook_update(key="custom_x", status="draft")
    call = calls.calls[-1]
    assert call["method"] == "PUT"
    assert call["path"] == "/api/v1/strategy/playbooks/custom_x"
    assert call["json"] == {"status": "draft"}


async def test_subscribe_update_sends_only_given_fields(calls: _Recorder) -> None:
    """部分更新：没传的字段不能带空值过去，否则会把原值覆盖成 None。"""
    await mcp_server.subscribe_update(
        on=["market.limit_up"], budget={"max_wakes_per_day": 20}
    )
    call = calls.calls[-1]
    assert call["method"] == "PATCH"
    assert call["path"] == "/api/v1/agent/subscription"
    assert call["json"] == {
        "on": ["market.limit_up"],
        "budget": {"max_wakes_per_day": 20},
    }


async def test_playbook_delete_uses_delete_verb(calls: _Recorder) -> None:
    result = await mcp_server.playbook_delete(key="custom_x")
    assert calls.calls[-1]["method"] == "DELETE"
    assert calls.calls[-1]["path"] == "/api/v1/strategy/playbooks/custom_x"
    assert result["fact"] == {"ok": True}


# ------------------------------------------------------- 席位明细的 code 过滤


async def test_lhb_seats_filters_by_code(calls: _Recorder) -> None:
    calls.response = {
        "fact": {
            "trade_date": "2026-11-21",
            "count": 2,
            "stocks": [
                {"code": "600519", "name": "贵州茅台", "net_buy": "100"},
                {"code": "000001", "name": "平安银行", "net_buy": "-20"},
            ],
        },
        "gap": None,
        "evidence": "龙虎榜明细",
        "as_of": "2026-11-21T16:30:00+08:00",
    }
    result = await mcp_server.dragon_tiger_get(view="seats", code="600519")
    assert [item["code"] for item in result["fact"]["stocks"]] == ["600519"]
    assert result["fact"]["count"] == 1
    assert calls.calls[-1]["path"] == "/api/v1/market/lhb/detail"


async def test_lhb_seats_code_not_on_board_returns_gap(calls: _Recorder) -> None:
    calls.response = {
        "fact": {"trade_date": "2026-11-21", "count": 1, "stocks": [{"code": "000001"}]},
        "gap": None,
        "evidence": "龙虎榜明细",
        "as_of": "2026-11-21T16:30:00+08:00",
    }
    result = await mcp_server.dragon_tiger_get(view="seats", code="600519")
    assert result["fact"] is None
    assert "龙虎榜没有 600519" in result["gap"]


# ------------------------------------------------- 同码消歧（item 238）


async def test_quote_get_pure_index_code_returns_gap_without_calling_backend(
    calls: _Recorder,
) -> None:
    """纯指数代码没有同码个股：不查个股行情，直接给 gap 指路（仍是成功信封、不抛错）。"""
    result = await mcp_server.quote_get(code="399001")
    assert calls.calls == []
    assert result["fact"] is None
    assert "index.code:399001" in result["gap"]
    assert "深证成指" in result["gap"]
    assert "index_snapshot_get" in result["gap"]
    assert set(result) == {"fact", "gap", "evidence", "as_of"}


async def test_quote_get_ambiguous_code_keeps_stock_but_warns(calls: _Recorder) -> None:
    """000001 深市是平安银行：个股事实照返回，但 gap 必须点明上证指数是 000001.SH。"""
    calls.response = {
        "fact": {
            "items": [{"code": "000001", "name": "平安银行"}],
            "as_of": "2026-11-25T15:00:00+08:00",
        },
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": "2026-11-25T15:00:00+08:00",
    }
    result = await mcp_server.quote_get(code="000001")
    assert result["fact"]["name"] == "平安银行"
    assert "code.ambiguous:000001" in result["gap"]
    assert "000001.SH" in result["gap"]
    assert "index_snapshot_get" in result["gap"]
    assert calls.calls[-1]["params"] == {"codes": "000001"}


async def test_quote_get_envelope_as_of_comes_from_rest_top_level(calls: _Recorder) -> None:
    """item 619 回归：REST /quotes 的 as_of 在 data 顶层，信封不能从 fact.as_of 取成 null。"""
    stamp = "2026-12-21T09:46:44+08:00"
    calls.response = {
        "fact": {"items": [{"code": "600519", "name": "贵州茅台", "as_of": stamp}]},
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": stamp,
    }
    result = await mcp_server.quote_get(code="600519")
    assert result["as_of"] == stamp
    assert result["fact"]["as_of"] == stamp

    calls.response = {
        "fact": {"items": [{"code": "600519", "name": "贵州茅台"}]},
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": stamp,
    }
    # 事实条目里没有再带 as_of 时，信封也必须拿到顶层时点
    result = await mcp_server.quote_get(code="600519")
    assert result["as_of"] == stamp


async def test_quote_batch_envelope_as_of_comes_from_rest_top_level(calls: _Recorder) -> None:
    stamp = "2026-12-21T09:47:09+08:00"
    calls.response = {
        "fact": {
            "items": [
                {"code": "600000", "name": "浦发银行"},
                {"code": "000001", "name": "平安银行"},
            ],
            "count": 2,
        },
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": stamp,
    }
    result = await mcp_server.quote_get(codes="600000,000001")
    assert result["as_of"] == stamp
    assert result["fact"]["as_of"] == stamp
    assert result["fact"]["count"] == 2


async def test_event_list_envelope_as_of_uses_latest_item(calls: _Recorder) -> None:
    """事件流 REST 顶层无 as_of（每条事件自带），信封取返回条目里最晚的事实时点。"""
    calls.response = {
        "fact": {
            "events": [
                {"id": 2, "type": "agent.x", "as_of": "2026-12-21T09:46:00+08:00"},
                {"id": 1, "type": "agent.y", "as_of": "2026-12-21T09:45:00+08:00"},
            ],
            "count": 2,
        },
        "gap": None,
        "evidence": "REST GET /api/v1/events",
        "as_of": None,
    }
    result = await mcp_server.event_list()
    assert result["as_of"] == "2026-12-21T09:46:00+08:00"
    assert result["fact"]["count"] == 2


async def test_quote_get_normal_stock_has_no_gap(calls: _Recorder) -> None:
    """没有同码歧义的个股保持原样：gap 仍是 null，不被消歧提示污染。"""
    calls.response = {
        "fact": {"items": [{"code": "600000", "name": "浦发银行"}], "as_of": None},
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": None,
    }
    result = await mcp_server.quote_get(code="600000")
    assert result["gap"] is None
    assert result["fact"]["name"] == "浦发银行"


@pytest.mark.parametrize("code", ["sh000001", "SH.000001", "000001.SH", "sh.000001"])
async def test_quote_get_market_qualified_index_code_never_returns_stock(
    calls: _Recorder, code: str
) -> None:
    """item 263 回归：写成 sh000001 / 000001.SH 时，marketdata 的 normalize_code 会把市场
    前缀剥成 000001 → 静默查出深市平安银行。带指数的市场就按指数处理，不查个股。"""
    result = await mcp_server.quote_get(code=code)
    assert calls.calls == []
    assert result["fact"] is None
    assert "index.code:000001.SH" in result["gap"]
    assert "上证指数" in result["gap"]
    assert "index_snapshot_get" in result["gap"]
    assert "key=sh" in result["gap"]
    assert set(result) == {"fact", "gap", "evidence", "as_of"}


@pytest.mark.parametrize("code", ["399001.SZ", "sz399001"])
async def test_quote_get_market_qualified_pure_index_code_returns_gap(
    calls: _Recorder, code: str
) -> None:
    """纯指数代码带不带市场都不查个股：指数没有同码可撞，问了就指路。"""
    result = await mcp_server.quote_get(code=code)
    assert calls.calls == []
    assert result["fact"] is None
    assert "深证成指" in result["gap"]


async def test_quote_get_market_qualified_stock_still_quotes(calls: _Recorder) -> None:
    """写了市场就是消歧完成：sh600000 查浦发、sz000001 查平安银行且不再挂歧义提示。"""
    calls.response = {
        "fact": {"items": [{"code": "600000", "name": "浦发银行"}], "as_of": None},
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": None,
    }
    assert (await mcp_server.quote_get(code="sh600000"))["fact"]["name"] == "浦发银行"
    assert calls.calls[-1]["params"] == {"codes": "600000"}

    calls.response = {
        "fact": {"items": [{"code": "000001", "name": "平安银行"}], "as_of": None},
        "gap": None,
        "evidence": "东财批量行情",
        "as_of": None,
    }
    result = await mcp_server.quote_get(code="sz000001")
    assert result["fact"]["name"] == "平安银行"
    assert result["gap"] is None
    assert calls.calls[-1]["params"] == {"codes": "000001"}


# --------------------------------------------- 指数 K 线 / 分时（审计缺口 #11）


@pytest.mark.parametrize(
    ("code", "key"),
    [
        ("sh", "sh"),
        ("hs300", "hs300"),
        ("上证指数", "sh"),
        ("sh000001", "sh"),
        ("000001.SH", "sh"),
        ("399001.SZ", "sz"),
        ("100.HSI", "100.HSI"),
    ],
)
async def test_kline_get_index_aliases_route_to_index_endpoint(
    calls: _Recorder, code: str, key: str
) -> None:
    await mcp_server.kline_get(code=code, period="1w", count=30)
    assert calls.calls[-1]["path"] == f"/api/v1/market/index/{key}/kline"
    # 指数不复权，不把 adjust 透给上游
    assert calls.calls[-1]["params"] == {"period": "1w", "count": 30}


async def test_kline_get_bare_six_digit_stays_stock(calls: _Recorder) -> None:
    """裸 000001 是同码个股平安银行，不能被指数别名抢走。"""
    await mcp_server.kline_get(code="000001")
    assert calls.calls[-1]["path"] == "/api/v1/market/kline/000001"
    assert calls.calls[-1]["params"] == {"period": "1d", "count": 100, "adjust": "qfq"}


async def test_minute_get_index_passes_granularity_and_window(calls: _Recorder) -> None:
    await mcp_server.minute_get(
        code="hs300", granularity=5, count=200, trade_date=date(2026, 12, 4)
    )
    assert calls.calls[-1]["path"] == "/api/v1/market/index/hs300/minute"
    assert calls.calls[-1]["params"] == {
        "granularity": "5",
        "trade_date": "2026-12-04",
        "count": 200,
    }


async def test_minute_get_index_one_minute_omits_optional_params(calls: _Recorder) -> None:
    await mcp_server.minute_get(code="sh")
    assert calls.calls[-1]["path"] == "/api/v1/market/index/sh/minute"
    assert calls.calls[-1]["params"] == {"granularity": "1"}


@pytest.mark.parametrize("granularity", [2, 3, 4])
async def test_minute_get_rejects_unsupported_granularity(
    calls: _Recorder, granularity: int
) -> None:
    result = await mcp_server.minute_get(code="sh", granularity=granularity)
    assert calls.calls == []
    assert "[invalid_argument.unsupported]" in result["gap"]


async def test_minute_get_stock_rejects_five_minute(calls: _Recorder) -> None:
    """个股只有 1 分钟分时；5 分钟是指数专属，别静默换成别的口径。"""
    result = await mcp_server.minute_get(code="600519", granularity=5)
    assert calls.calls == []
    assert "[invalid_argument.unsupported]" in result["gap"]
    assert "指数" in result["gap"]


async def test_minute_get_stock_rejects_count(calls: _Recorder) -> None:
    result = await mcp_server.minute_get(code="600519", count=10)
    assert calls.calls == []
    assert "[invalid_argument.unsupported]" in result["gap"]


# --------------------------------------- 板块概况 / 资金历史（审计缺口 #14）


async def test_sector_profile_defaults_to_60_days(calls: _Recorder) -> None:
    await mcp_server.sector_profile_get(code="BK0475")
    assert calls.calls[-1]["path"] == "/api/v1/market/sector/BK0475/profile"
    assert calls.calls[-1]["params"] == {"days": 60}


async def test_sector_flow_history_passes_days(calls: _Recorder) -> None:
    await mcp_server.sector_flow_history_get(code="BK0475", days=30)
    assert calls.calls[-1]["path"] == "/api/v1/market/sector/BK0475/flow-history"
    assert calls.calls[-1]["params"] == {"days": 30}



# ------------------------------------------------------------ 议程的读法


async def test_agenda_list_hides_closed_by_default(calls: _Recorder) -> None:
    calls.response = {
        "fact": {
            "count": 3,
            "items": [
                {"agenda_id": 1, "status": "pending"},
                {"agenda_id": 2, "status": "done"},
                {"agenda_id": 3, "status": "dropped"},
            ],
        },
        "gap": None,
        "evidence": "stub",
        "as_of": None,
    }
    result = await mcp_server.agenda_list()
    assert result["fact"]["count"] == 3
    assert calls.calls[-1]["params"] == {
        "limit": 20,
        "offset": 0,
        "compact": True,
        "include_closed": False,
    }
    # include_closed=True 透传给 REST，由服务端决定包含已关闭项
    await mcp_server.agenda_list(include_closed=True, limit=50)
    assert calls.calls[-1]["params"] == {
        "limit": 50,
        "offset": 0,
        "compact": True,
        "include_closed": True,
    }


async def test_agenda_list_status_passthrough(calls: _Recorder) -> None:
    calls.response = {"fact": {"items": [], "count": 0}, "gap": None, "evidence": "stub", "as_of": None}
    await mcp_server.agenda_list(status="due")
    assert calls.calls[-1]["params"] == {
        "status": "due",
        "limit": 20,
        "offset": 0,
        "compact": True,
        "include_closed": False,
    }


# --------------------------------------------------- 技能包里的工具清单


def _skill_text() -> str:
    return SKILL_PATH.read_text(encoding="utf-8")


def _skill_tools_text() -> str:
    """各份 tools-*.md 拼起来：工具按场景拆开，编号仍是一份连续的 1..75。"""
    blob = build_skill_zip()
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        parts = [
            archive.read(name).decode("utf-8")
            for name in archive.namelist()
            if name.startswith("ashare-arena/references/tools-")
            and not name.endswith("tools-index.md")
        ]
    return "\n".join(parts)


def _listed_tools() -> tuple[list[str], list[int]]:
    """`docs/mcp-tools.md` 的工具表：编号 + 工具名 + 参数 + 说明。"""
    rows = re.findall(r"^\| *(\d+) *\| *`([a-z][a-z0-9_]*)`", _skill_tools_text(), re.MULTILINE)
    return [name for _, name in rows], [int(number) for number, _ in rows]


async def test_skill_lists_exactly_the_registered_tools() -> None:
    """清单里写的每个名字都必须真的注册了，且注册的每个都有写进清单（防再次漂成 32）。"""
    names = set(await _tool_names())
    listed = set(_listed_tools()[0])
    assert listed - names == set(), f"清单里有不存在的工具：{sorted(listed - names)}"
    assert names - listed == set(), f"注册了但清单没写：{sorted(names - listed)}"
    assert len(listed) == len(names)


async def test_skill_tools_reference_numbering_matches_registry() -> None:
    """工具表编号必须是连续 1..75：漏行/重号会让 agent 数错工具。"""
    names, numbers = _listed_tools()
    assert len(names) == len(await _tool_names())
    assert len(names) == EXPECTED_TOOL_COUNT
    assert set(numbers) == set(range(1, EXPECTED_TOOL_COUNT + 1))


def test_skill_has_scenario_cheatsheet() -> None:
    text = _skill_text()
    assert "## 场景速查" in text
    section = text[text.index("## 场景速查") : text.index("## 工具怎么读")]
    bullets = [line for line in section.splitlines() if line.startswith("- ")]
    assert 8 <= len(bullets) <= 12


# ----------------------------- P3：龙虎榜营业部画像/历史日期 + 交易日历（审计缺口）


async def test_dragon_tiger_profiles_view_passes_filters(
    calls: _Recorder,
) -> None:
    """view=profiles → /lhb/profiles，并透传 alias_type / 分页（不混进 trade_date）。"""
    result = await mcp_server.dragon_tiger_get(
        view="profiles", alias_type="游资", page=2, page_size=50
    )
    assert calls.calls[-1]["method"] == "GET"
    assert calls.calls[-1]["path"] == "/api/v1/market/lhb/profiles"
    assert calls.calls[-1]["params"] == {"page": 2, "page_size": 50, "alias_type": "游资"}
    assert result["gap"] is None


async def test_dragon_tiger_profiles_defaults_to_full_page(calls: _Recorder) -> None:
    """默认一次取全：page=1，page_size 不传（REST 回落 200）。"""
    await mcp_server.dragon_tiger_get(view="profiles")
    assert calls.calls[-1]["params"] == {"page": 1}


async def test_dragon_tiger_dates_view_ignores_trade_date(calls: _Recorder) -> None:
    """view=dates → /lhb/dates；日期维度查询本身不需要 trade_date。"""
    result = await mcp_server.dragon_tiger_get(
        view="dates", trade_date=date(2026, 12, 4), page=1, page_size=100
    )
    assert calls.calls[-1]["path"] == "/api/v1/market/lhb/dates"
    assert calls.calls[-1]["params"] == {"page": 1, "page_size": 100}
    assert result["gap"] is None


async def test_calendar_get_no_params_asks_today(calls: _Recorder) -> None:
    """不带参数=今天：一个参数都不传，让后端按今天算。"""
    result = await mcp_server.calendar_get()
    assert calls.calls[-1]["method"] == "GET"
    assert calls.calls[-1]["path"] == "/api/v1/market/calendar"
    assert calls.calls[-1]["params"] == {}
    assert result["gap"] is None


async def test_calendar_get_single_day_and_range_params(calls: _Recorder) -> None:
    await mcp_server.calendar_get(trade_date=date(2026, 12, 7))
    assert calls.calls[-1]["params"] == {"trade_date": "2026-12-07"}
    await mcp_server.calendar_get(start=date(2026, 12, 7), end=date(2026, 12, 11))
    assert calls.calls[-1]["params"] == {"start": "2026-12-07", "end": "2026-12-11"}


async def test_calendar_get_backend_error_becomes_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """区间反向/超 62 天由后端 422 抛出，工具转成 gap 而不是炸掉本轮。"""

    async def boom(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        raise mcp_server.ArenaError(
            "HTTP 422: end 不能早于 start", code="invalid_argument"
        )

    monkeypatch.setattr(mcp_server, "_request", boom)
    result = await mcp_server.calendar_get(start=date(2026, 12, 11), end=date(2026, 12, 7))
    assert result["fact"] is None
    assert "invalid_argument" in result["gap"]
    assert "end 不能早于 start" in result["gap"]


async def test_dragon_tiger_view_param_misuse_returns_gap(calls: _Recorder) -> None:
    """只在某个 view 生效的参数，给错 view 直接 gap，不静默忽略（也不发请求）。"""
    cases = [
        {"view": "profiles", "code": "600519"},
        {"view": "board", "alias_type": "游资"},
        {"view": "profiles", "trade_date": date(2026, 12, 4)},
    ]
    for kwargs in cases:
        result = await mcp_server.dragon_tiger_get(**kwargs)
        assert result["fact"] is None
        assert "只在" in result["gap"] or "不接受" in result["gap"]
    assert calls.calls == []


# ------------------------------------------------ 选股三工具（S3 screen）


async def test_screen_query_passes_dsl_as_json_body(calls: _Recorder) -> None:
    """DSL 原样进 body：MCP 不改写字段名/算子，口径只在 REST 一处。"""
    query = {"where": {"field": "is_st", "op": "=", "value": False}, "limit": 20}
    result = await mcp_server.screen_query(query=query)
    call = calls.calls[-1]
    assert call["method"] == "POST"
    assert call["path"] == "/api/v1/analysis/screen/agent/query"
    assert call["json"] == {"query": query}
    assert result["fact"] is not None


async def test_screen_fields_sends_only_given_filters(calls: _Recorder) -> None:
    await mcp_server.screen_fields()
    assert calls.calls[-1]["params"] == {}
    await mcp_server.screen_fields(category="valuation", phase="P0")
    assert calls.calls[-1]["params"] == {"category": "valuation", "phase": "P0"}


def test_screen_tool_descriptions_are_self_explanatory() -> None:
    """§3A.2：只看 description + schema 就能构造合法调用（有字段来源、算子、空值语义、错误码）。"""
    tools = {tool.name: tool for tool in mcp_server.server._tool_manager.list_tools()}
    for name in ("screen_query", "screen_explain"):
        text = tools[name].description or ""
        assert "screen_fields" in text
        assert "null" in text
        assert "op" in text
        assert "screen." in text
    fields_text = tools["screen_fields"].description or ""
    assert "ratio" in fields_text and "0.05" in fields_text
    backtest_text = tools["screen_backtest"].description or ""
    for kernel in (
        "screen.backtest.",
        "screen_fields",
        "T+1 开盘",
        "T+N 收盘",
        "excluded",
        "unknown",
        "lhb_",
        "sector_",
        "limit_up_seal_60d",
    ):
        assert kernel in backtest_text, f"screen_backtest 描述缺少 {kernel}"


async def test_intraday_replay_description_is_self_explanatory() -> None:
    """盘中回放描述要写清口径、边界、gap 与错误码，agent 不读源码也能判断该不该用。"""
    assert "intraday_replay" in await _tool_names()
    tools = {t.name: t for t in mcp_server.server._tool_manager.list_tools()}
    text = tools["intraday_replay"].description or ""
    for kernel in (
        "只读",
        "replay.invalid_request",
        "replay.too_large",
        "replay.timeout",
        "T+1",
        "conclusion_allowed",
        "book.missing",
        "kline_minute",
        "screen_backtest",
    ):
        assert kernel in text, f"intraday_replay 描述缺少 {kernel}"


async def test_intraday_replay_passes_arguments_in_body(calls: _Recorder) -> None:
    """回放工具：必填 start/end/strategy；可选参数只传非 None。"""
    strategy = {"kind": "declarative", "params": {"sizing_pct": 10}}
    await mcp_server.intraday_replay(
        start_date="2026-11-02", end_date="2026-11-03", strategy=strategy
    )
    call = calls.calls[-1]
    assert call["method"] == "POST"
    assert call["path"] == "/api/v1/analysis/intraday-replay"
    assert call["json"] == {
        "start_date": "2026-11-02",
        "end_date": "2026-11-03",
        "strategy": strategy,
    }

    await mcp_server.intraday_replay(
        start_date="2026-11-02",
        end_date="2026-11-03",
        strategy=strategy,
        codes=["sh600519"],
        config={"initial_capital": "200000"},
        snapshot_id="snap-1",
    )
    call = calls.calls[-1]
    assert call["json"]["codes"] == ["sh600519"]
    assert call["json"]["config"] == {"initial_capital": "200000"}
    assert call["json"]["snapshot_id"] == "snap-1"


async def test_screen_backtest_passes_arguments_in_body(calls: _Recorder) -> None:
    """回测工具：只把非 None 的参数写进 body，start/end 必填、默认不传的字段不出现。"""
    await mcp_server.screen_backtest(start_date="2026-11-02", end_date="2026-11-13")
    call = calls.calls[-1]
    assert call["method"] == "POST"
    assert call["path"] == "/api/v1/analysis/screen/backtest"
    assert call["json"] == {"start_date": "2026-11-02", "end_date": "2026-11-13"}

    await mcp_server.screen_backtest(
        start_date="2026-11-02",
        end_date="2026-11-13",
        where={"field": "is_st", "op": "=", "value": False},
        forward_days=[3, 5],
        include=["turnover_rate"],
        order_by=["close"],
        codes=["sh600519"],
        limit=5,
        offset=1,
        sample_limit=3,
    )
    sent = calls.calls[-1]["json"]
    assert sent["codes"] == ["sh600519"]
    assert sent["forward_days"] == [3, 5]
    assert sent["limit"] == 5 and sent["offset"] == 1 and sent["sample_limit"] == 3


def test_sector_water_description_uses_cross_section_semantics() -> None:
    """S0 口径债：rankPct 是**当日 share 的横截面名次**，不是「自身 60 日分位」。

    文案漂移会让 agent 把横截面名次当成时间序列分位（正在生效的误导），
    这里守死——改描述必须同步设计文档 `docs/design/sector-water-bowl.md` §5.1。
    """
    tools = {tool.name: tool for tool in mcp_server.server._tool_manager.list_tools()}
    text = tools["sector_water_get"].description or ""
    assert "横截面名次" in text
    assert "60 日分位" not in text
    assert "占比变化" not in text  # share_delta 从未实现，别在描述里给 agent 画饼



async def test_screen_query_returns_server_scene_memory_in_same_call(calls: _Recorder) -> None:
    """L2 肌肉记忆：同一工具调用就带回服务端已准备的只读事实，不额外调模型/不二次请求。"""
    scene = {
        "scene": "screen",
        "reminders": ["开盘不追秒板"],
        "reminders_detail": [
            {"item_id": "d-core", "title": "开盘不追秒板", "reason": "用户明确偏好"}
        ],
        "checks": [{"item_id": "d-habit", "results": [{"code": "600000", "status": "unknown"}]}],
    }
    calls.response = {
        "fact": {"items": [{"code": "600000"}], "scene_memory": scene},
        "gap": None,
        "evidence": "stub",
        "as_of": None,
    }
    result = await mcp_server.screen_query(query={"limit": 1})
    assert len(calls.calls) == 1
    assert calls.calls[0]["path"] == "/api/v1/analysis/screen/agent/query"
    assert result["fact"]["scene_memory"] == scene
    assert result["fact"]["items"] == [{"code": "600000"}]


async def test_commitment_add_forwards_optional_verification_params(calls: _Recorder) -> None:
    """承诺核验参数可选透传：data_window_start/end + reply_message_id（item 621 缺口）。"""
    await mcp_server.commitment_add(
        title="盘前看情绪",
        due_at="2026-12-15T09:00:00+08:00",
        required_tools=["emotion_get"],
        data_window_start="2026-12-14T15:00:00+08:00",
        data_window_end="2026-12-15T09:20:00+08:00",
        reply_message_id=7,
        source_message_id=5,
    )
    call = calls.calls[-1]
    assert (call["method"], call["path"]) == ("POST", "/api/v1/commitments")
    body = call["json"]
    assert body["data_window_start"] == "2026-12-14T15:00:00+08:00"
    assert body["data_window_end"] == "2026-12-15T09:20:00+08:00"
    assert body["reply_message_id"] == 7
    assert body["source_message_id"] == 5
    assert body["required_tools"] == ["emotion_get"]


async def test_commitment_add_omitted_params_stay_backward_compatible(calls: _Recorder) -> None:
    """旧调用形态：不传新参数时不往 REST body 塞 None/空值，也不要求 tools/artifacts。"""
    await mcp_server.commitment_add(
        title="盘前看情绪",
        due_at="2026-12-15T09:00:00+08:00",
    )
    body = calls.calls[-1]["json"]
    assert "data_window_start" not in body
    assert "data_window_end" not in body
    assert "reply_message_id" not in body
    assert body["required_tools"] == []
    assert body["required_artifacts"] == []
    assert body["cadence"] == "once"
    assert body["execution_window_seconds"] == 3600


def test_journal_tool_descriptions_match_actual_response_fields() -> None:
    """journal_add / journal_review 的返回字段说明要与真实响应结构一致（不存在的字段不许写）。"""
    tools = {tool.name: tool for tool in mcp_server.server._tool_manager.list_tools()}
    add_text = tools["journal_add"].description or ""
    review_text = tools["journal_review"].description or ""
    assert "fact.actual" in add_text
    assert "fact.journal.actual" not in add_text
    assert "fact.journal" in add_text
    assert "fact.review" in review_text
    assert "fact.journal" in review_text
    assert "fact.journal_id" not in review_text
