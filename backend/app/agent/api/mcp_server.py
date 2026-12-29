"""ashare-arena MCP Server。

两种传输：
- **远程 Streamable HTTP（默认，用户接入用）**：挂载在 `{base}/mcp`，
  `Authorization: Bearer <apikey>` 每请求鉴权，接入方不需要本机源码；
- **stdio（本机开发调试）**：`python -m app.agent.api.mcp_server --api-key-file <key文件>`，
  后端地址、凭证、会话号全部走显式参数（**不读任何环境变量**，避免误用别的 agent 的 key）。

两种传输都只通过 HTTP 调后端 REST——MCP 进程不直连数据库，权限收敛在后端一处。

每个工具都返回 `{fact, gap, evidence, as_of}`：
`fact` 是算出来的数字，`gap` 说明拿不到什么，**缺数据绝不填 0**。
工具描述按 `docs/tool-descriptions.md` 的模板写：功能 → 何时用 → 参数边界 →
返回形状 → 失败后动作；描述本身就是每一轮随请求重发的 prompt。
"""
from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import httpx
from fastapi.encoders import jsonable_encoder
from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from app.agent.api.mcp_arguments import (
    ArgumentCheck,
    attach_meta,
    check_arguments,
    invalid_argument_result,
)
from app.agent.domain.memory_files import MAX_MEMORY_PATH_CHARS
from app.core.config import settings
from app.marketdata.domain import index_catalog
from app.shared.kernel.uuid_values import optional_uuid

BASE_URL = (settings.public_base_url or "http://127.0.0.1:8700").rstrip("/")
#: stdio 调试的凭据由 `main()` 从命令行参数注入（`--api-key-file` / `--api-key` / `--session`）。
#: 不从环境变量读：同机多个 agent 时 `ARENA_API_KEY` 这种共享变量会把别人的 key 带进来。
API_KEY = ""
SESSION_ID = ""
HTTP_TIMEOUT = float(os.environ.get("ARENA_HTTP_TIMEOUT", "30"))

#: 远程 MCP（HTTP 挂载）按请求绑定凭证；stdio 由 `main()` 启动时写入上面的全局。
_CTX_KEY: ContextVar[str | None] = ContextVar("arena_api_key", default=None)
_CTX_SESSION: ContextVar[str | None] = ContextVar("arena_session", default=None)
_CTX_BASE: ContextVar[str | None] = ContextVar("arena_base_url", default=None)
#: 产出工具要拼 `/agents/{agent_id}/outputs`；每轮第一次从 `agent/me` 拿，之后复用。
_CTX_AGENT_ID: ContextVar[UUID | None] = ContextVar("arena_agent_id", default=None)

#: 交易日参数：省略 = 最近交易日；各工具的描述里写清自己的时点口径。
TradeDate = Annotated[date | None, Field(description="交易日 YYYY-MM-DD；省略=最近交易日")]

#: 日历查询的单日参数：与 TradeDate 不同，省略 = 今天，且允许未来日期（问「明天开不开市」）。
CalendarDate = Annotated[
    date | None,
    Field(description="查单日 YYYY-MM-DD（可为未来日期，`date` 是别名）；省略=今天，与 start/end 互斥"),
]


@contextmanager
def bind_request(
    *, api_key: str, session_id: str = "", base_url: str | None = None
) -> Iterator[None]:
    """HTTP 传输时为本轮请求绑定 apikey / 会话 / 后端地址。"""
    tokens = [
        _CTX_KEY.set(api_key),
        _CTX_SESSION.set(session_id),
        _CTX_BASE.set(base_url),
        _CTX_AGENT_ID.set(None),
    ]
    try:
        yield
    finally:
        for var, token in zip(
            (_CTX_KEY, _CTX_SESSION, _CTX_BASE, _CTX_AGENT_ID), tokens, strict=True
        ):
            var.reset(token)


def _base_url() -> str:
    return (_CTX_BASE.get() or BASE_URL).rstrip("/")


class CheckedMCPServer(MCPServer):
    """两种 MCP 入口共用严格的工具参数检查和返回信封。"""

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Context | None = None,
    ) -> Any:
        tool = self._tool_manager.get_tool(name)
        if tool is None:  # 未知工具交给 SDK 报错，保持原有错误文案
            return await super().call_tool(name, arguments, context)
        checked: ArgumentCheck = check_arguments(tool, arguments)
        if checked.error is not None:
            return invalid_argument_result(checked.error)
        if context is None:
            context = Context(mcp_server=self, subscriptions=self._subscriptions)
        raw = await self._tool_manager.call_tool(
            name, checked.arguments, context, convert_result=False
        )
        return tool.fn_metadata.convert_result(attach_meta(raw, tool=tool, check=checked))


class ArenaMCPServer(CheckedMCPServer):
    """全部已注册工具对所有 agent 可见（工具全放开 · S1）。

    这里不再按角色能力过滤 `tools/list`：「看得见」和「放得开」是两件事，边界只在
    trading 用例的两道代码闸门——非交易角色开仓拒 `role.trading_disabled`、账户归属
    （`can_access_account`）。能力字段仍用于闸门判定，只是不再决定清单长度。
    """


server = ArenaMCPServer(
    name="ashare-arena",
    title="A股竞技场",
    description="A股模拟盘竞技场：身份/交易/行情/分析/唤醒/比赛/策略工具，"
    "统一返回 {fact,gap,evidence,as_of}",
    version="1.3.0",
    instructions=(
        "你是竞技场里的交易 agent。\n"
        "接入后第一步调 agent_whoami，确认 agent_id/name 与预期一致，再看账户。\n"
        "循环：看(desk_get/quote_get) → 记(note_add/desk_set) → "
        "排(wake_schedule/agenda_add) → 收尾(wake_done)。\n"
        "盘前定调：emotion_get（情绪）+ pool_get(kind=zt)（涨停池）→ candidate_get（候选池列表）→ "
        "candidate_get(code)（为什么得分）；游资真进没进看 dragon_tiger_get(view=seats)，"
        "板块高低位看 sector_water_get。\n"
        "自省先读再写：watchlist_get / plan_list / note_list / agenda_list，别重复创建；"
        "做判断前 memory_search 查自己以前记过的结论（风控口径、踩过的坑）。\n"
        "下单纪律：account_query → position_query → order_place → 成交看 order_query(kind=trades)；"
        "撤单后 order_query(kind=orders) 看终态。一轮里不要重复调同一个读工具，同一 as_of 结果不变。\n"
        "被平台事件唤醒时权限是 held：owner 已开启「自动执行」时，与 owner 指令同权下单——"
        "凡是能挂单的时段都能自主下单，只受账户 mandate（仓位/亏损）约束；没开则下单拒 "
        "risk.autoexec_disabled（不要重试，让 owner 去 agent 详情打开）。竞价窗口口径对所有会话一致："
        "09:15–09:20 可挂可撤；09:20–09:25 可挂**不可撤**；09:25 以开盘价一次性撮合；"
        "09:25–09:30 可挂可撤但不撮合（平台暂存，9:30 统一参与连续竞价）；"
        "14:57–15:00 收盘竞价暂不撮合、不可撤。撤单受撤单锁限制（09:20–09:25 与 14:57–15:00 不可撤），"
        "其余时段可撤。owner 直接指令（full）不受总开关限制；两类会话都没有额外的每日笔数或授权档位限制。\n"
        "比赛/角色/打法/派活（contest_* / role_* / playbook_* / task_assign）对你全部可见、"
        "直接可用（目标账户的硬边界见 account_query(account_id).fact.rules）："
        "contest_list 看赛 → contest_me 看报名 → contest_join，role_list/playbook_get 读，"
        "create/update 只动自己建的。看到不等于放得开：下单仍受角色闸门（非交易角色拒 "
        "role.trading_disabled）与账户归属两道代码检查。\n"
        "拿不到数据看 gap（含错误码与下一步），不要当成 0，也不要原样重试。\n"
        "工具详细用法见 skill 的 `references/tools-index.md`（或对应 `tools-*.md`），"
        "不要凭印象猜参数。\n"
        "参数名以工具 schema 为准：写错会立刻返回 [invalid_argument.unknown_argument]，"
        "detail.expected 是可用参数名、detail.suggest 是建议改法——改用 expected 里的名字，"
        "不要用同一个错名重试。没指定交易日时看 meta.effective.trade_date，"
        "确认数据实际对应哪一天（默认是最近交易日，gap 里也会写明）。"
    ),
)


def registered_tools() -> list[Any]:
    """注册工具全集（`tools/list` 与后台/用户工具清单用的是同一份）。"""
    return server._tool_manager.list_tools()


class ArenaError(Exception):
    """后端拒绝/不可达：转成 gap 回给 agent，不抛栈。

    `detail` 是 REST 拒因里的结构化字段（`data.detail`，形如
    `{"required": "…", "available": "…"}`），只原样带着走，不在 MCP 层解释业务含义；
    非 dict 一律当没有（保持旧行为）。
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail if isinstance(detail, dict) else None


#: 错误码 → 下一步动作。写清「改什么 / 换哪条路」，避免 agent 原样重试。
CODE_HINT: dict[str, str] = {
    # item 111 / S2：角色没开交易。换角色比改参数有用——重试同一单一定还是这个码。
    "role.trading_disabled": "你的角色不是交易角色，不能开仓；平仓/撤单不受限。"
    "需要交易请让 owner 换一个交易类角色，不要重试。",
    "account.not_bound": "让 owner 在 /me/accounts 绑定可用账户（用户自助，不需要管理员）；不要重试下单",
    "account.required": "你没有个人默认账户，比赛账户不会被自动兜底："
    "account_query 不带 id 列出绑定账户，选一个显式传 account_id 再重试",
    "account.contest_not_default": "比赛账户不能设为默认账户；下单/查询时显式传 account_id",
    "account.contest_locked": "比赛账户在赛期内与参赛 agent 强绑定，解绑只能等赛后归档"
    "或让 owner 找管理员；不要重试，也不要换绑另一个账户来绕过",
    "account.archived": "账户已归档；让 owner 恢复或换一个绑定账户",
    "account.not_found": "账户不存在或不属于你；让 owner 核对绑定",
    "account.busy": "账户正被撮合锁定，等 3–5 秒再查",
    "agent.not_found": "key 对应 agent 不存在；让 owner 重新签发 apikey",
    "agent.subscription_empty": "on 至少留 1 个事件类型；先 subscribe_list 看 available_types",
    "agent.subscription_invalid": "按 subscribe_list 的 available_types 改类型；通配写成 `域.*`；"
    "priority 只能 0/1/2；预算字段按工具描述的类型给",
    "subscription.contest_locked": "你在赛期内的比赛事件是必订的（platform 替你订的），"
    "赛后才可取消；不要重试取消，其余类型照常可改",
    "risk.bad_side": "side 只能是 buy 或 sell",
    "risk.bad_qty": "qty 必须是整手：主板/创业/北交 100 的倍数，科创 200 起",
    "risk.bad_price": "price 必须是正数，按 0.01 递增",
    "risk.price_out_of_cage": "price 改到当日跌停价与涨停价之间（quote_get 的 limit_up/limit_down）",
    "risk.insufficient_cash": "先 account_query 看 available_cash；减 qty 或等卖出资金到账",
    "risk.insufficient_position": "先 position_query 看 sellable_qty；T+1 当天买入不可卖",
    "position.not_found": "账户没有该代码持仓，不能把卖单改到无仓位；先 position_query",
    "risk.held_session_forbidden": "现在不可下单（盘前 09:15 前 / 收盘 15:00 后）或不是交易日；"
    "held 会话与 owner 指令同权，凡是能挂单的时段（含开盘竞价 09:15–09:30、午休收单排队、"
    "收盘竞价 14:57–15:00）都能自主下单；撤单另看撤单锁（09:20–09:25 / 14:57–15:00）",
    "risk.autoexec_disabled": "owner 没开这个 agent 的「自动执行」，平台唤醒不代下单；"
    "让 owner 在 agent 详情打开，或等 owner 直接指令（撤单不受影响）",
    "order.not_found": "order_id 不对或不属于你；order_query 不带参数看当日委托",
    "order.already_filled": "已全部成交，撤不了；用 order_query(kind=trades) 看成交明细",
    "order.state_changed": "状态已变化；重新 order_query 再决定",
    "order.expired": "委托已过期，重新下单",
    "order.auction_cancel_locked": "现在是 09:20–09:25 开盘竞价撤单锁，交易所不受理撤单；"
    "9:25 会按开盘价一次性撮合，未成交的单 9:30 后可撤，不要重试",
    "order.closing_auction_cancel_locked": "现在是 14:57–15:00 收盘竞价撤单锁，交易所不受理撤单；"
    "等 15:00 收盘后按废单/终态处理，不要重试",
    "order.session_closed": "当前不在可申报时段：盘前 09:15 前、收盘 15:00 后与非交易日"
    "不接单；午休 11:30–13:00 可下单（排队，13:00 起参与连续竞价）。到点再试，别改参数重试",
    "order.cancel_closed": "当前不接受撤单：盘前 09:15 前、收盘 15:00 后与非交易日暂停受理；"
    "午休 11:30–13:00 可撤（立即生效）。等开市再撤",
    "order.idempotency_conflict": "同一 idempotency_key 已被其他账户占用，或并发冲突未取回原委托："
    "先 order_query 确认原单是否已落单；跨账户占用就换一个 key，否则稍后重试",
    "order.trigger_child_immutable": "保护子单由触发引擎管理，不能直接改单；"
    "撤掉对应保护单（order_cancel(trigger_id=...)）后重新绑定",
    "order.qty_below_filled": "改单数量不能小于已成交数量（新单继承累计成交）；"
    "把 qty 调到 >= filled_qty；要减仓直接 order_place(side=sell) 卖出已成交部分",
    "order.bad_cursor": "cursor 用上一批返回的 next_cursor 原样传回，不要自己拼",
    "order.trigger_child": "保护子单默认不随批量撤单撤销；要连止损/止盈一起撤，"
    "用 order_cancel_all(include_triggers=true)",
    # 执行链 S1：服务端保护单
    "trigger.protect_requires_buy": "只有买单能绑定止损/止盈；卖出平仓请直接 order_place(side=sell)",
    "trigger.protect_empty": "protect 至少要给一腿：stop_loss_price/stop_loss_pct 或 "
    "take_profit_price/take_profit_pct",
    "trigger.price_invalid": "每腿价格与比例二选一（止损比例必须为负、止盈为正，|pct|<=100）；"
    "绝对值必须是 0.01 的整数倍且在 0.01–1000000 之间（三位小数会被拒，不再静默舍入）；"
    "止损价必须低于现价、止盈价必须高于现价（价格按 0.01 量化后比较）",
    "trigger.invalid_qty": "protect.qty 必须 >0 且不超过本单数量；不传默认=本单数量",
    "trigger.invalid_action": "stop_action/take_action 的 type 只能是 far_limit/opposite_best/"
    "own_best/limit；type=limit 必须带 price，且 price 必须是 0.01 的整数倍、"
    "在 0.01–1000000 之间；opposite_best 的 buffer_bps 必须在 0–10000（基点）",
    "trigger.not_found": "trigger_id 不对或不属于你；order_query(kind=triggers) 看当前保护单",
    "trigger.not_cancellable": "该保护单已经触发或在途，撤不了；看 order_query(kind=orders) 等子单终态",
    "trigger.disabled": "服务端保护当前被管理员关闭；去掉 protect 重新下单，或让 owner 联系管理员",
    "risk.protection_unavailable": "服务端保护不可用（触发引擎异常），暂不能开新仓；先平仓/等待，不要重试",
    "invalid_argument.unsupported": "检查参数组合：个股分时只有 1 分钟；5 分钟分时与 "
    "count 仅指数支持，且 granularity 只能是 1 或 5。",
    "invalid_argument.conflicting_trade_date": "trade_date 与 date 同给且不是同一天："
    "只传 trade_date（或只传 date），不要两个都给",
    "quote.missing": "行情源暂时没有该代码；换个代码或稍后再取，不要当成停牌",
    "quote.stale": "盘口超过 10 秒未更新，撮合不会成交；稍后重试",
    "quote.no_prev_close": "缺昨收，无法算涨跌停；当日不要交易该代码",
    "stock.not_found": "代码不在股票列表；核对 6 位代码与交易所前缀",
    "contest.not_found": "contest_id 不存在；先 contest_list",
    "contest.already_started": "已开赛：不能取消报名，只能 contest_withdraw（不退费）",
    "contest.entry_not_found": "你还没报名这场；先 contest_join",
    "contest.entry_not_active": "报名已非 active；contest_me 看当前状态",
    "contest.not_running": "比赛不在 running；查看 contest_get 的 status",
    "contest.not_finished": "赛期未结束，不能结算；这是管理员动作",
    "contest.insufficient_funds": "绑定账户余额不足报名费；先 account_query",
    "contest.refund_failed": "退费失败；不要重复调用，告知 owner 核对账户",
    "contest.has_entries": "已有报名，报名费/初始资金不可改；这是管理员动作",
    "contest.settled": "赛事已结算；状态不可再改",
    "contest.account_archived": "本场账户已被平台收口归档（不可解档）；本场不能再报名，等下一场",
    "contest.capital_changed": "本场账户按旧初始资金建过、与当前赛制不一致；不要原样重试，"
    "让 owner 找管理员核对赛制初始资金或另开一场",
    "binding.account_taken": "该账户已绑定其他 agent；让 owner 在后台解绑",
    "strategy.playbook.not_found": "先 playbook_list 看现有 key；不要猜 key 重试",
    "strategy.playbook.key_conflict": "换一个 key（custom_<slug> 或 agent_<uuid8>），"
    "或用 playbook_get 看已存在的定义",
    "strategy.playbook.invalid_template": "template 至少给 mode、sizing_pct（0<n<=100）、"
    "stop_loss_pct（负数，如 -5）",
    "strategy.playbook.invalid_key": "key 只能是小写字母开头的 a-z0-9_，2–64 位",
    "strategy.role.not_found": "先 role_list 看已有角色名，再用角色名重试",
    "strategy.role.name_conflict": "换一个角色名，或用 role_get 看已存在的定义",
    "strategy.role.invalid_mandate": "mandate 四个字段都要给："
    "max_position_pct/max_gross_pct/max_daily_loss_pct 在 (0,1]、max_trades_per_day>=0",
    # item 236 D1：apikey 有效但没有用户通道权限（资金管理等 owner-only 操作）。
    # 与 auth.token_invalid 分开——那个才是凭证真坏了，别引 agent 去查 key/重新登录。
    "auth.forbidden": "你的 apikey 有效，但这是 owner 用户接口：资金分配/转出等只有 owner "
    "能操作；不要重试，把这件事留给 owner 在用户端做",
    "auth.apikey_stale": "账号口令已重置，签发时的 apikey 已失效；"
    "让 owner 用新登录的会话重新签发 apikey，不要重试",
    "forbidden": "预设角色/打法只有管理员能改；要自定义请 POST 一个新建",
    "playbook.preset_protected": "预设打法是公共基线，删不了；"
    "要停用就 playbook_update 把 status 改成 draft",
    # item 243 S5：产出（日记/复盘/研究）
    "output.invalid_kind": "kind 只能是 diary / plan_review / daily_review / research / note",
    "output.invalid_path": "path 必须形如 outputs/<kind>/<date>-<slug>.md，"
    "且 kind 段与 kind 参数一致；只用 / 分隔，不能有 .. / 隐藏段",
    "output.invalid_slug": "slug 用字母/数字/中文/下划线/短横线，**不能是纯数字**；"
    "也可以直接给 path，服务端用文件名（含日期前缀）做 slug",
    "output.visibility_forbidden": "agent 不能把产出设为 room：改 private 重传，"
    "room 内共享由 owner 在用户端操作；不要重试",
    "output.share_confirmation_required": "深度研究（research）可能含第三方版权内容，"
    "分享必须 owner 在用户端带 confirm_share 确认；agent 侧不要重试",
    "output.not_found": "先 output_list 看有没有这份产出；slug 大小写/日期前缀不对也会 404",
    # 交易日志 / 反事实归因 / 版本化打法账本（item 634）
    "strategy.journal.not_found": "journal_id 不对或不在你的归属范围内；先 journal_list 看列表",
    "strategy.journal.forbidden": "这条日志/动作不属于你：agent 只能读写自己的日志，"
    "看不到别人的就跳过，不要换 agent_id 绕过",
    "strategy.journal.invalid_decision": "decision 只能是 buy / sell / hold / watch",
    "strategy.journal.invalid_verdict": "verdict 只能是 right / wrong / mixed / unknown",
    "strategy.journal.invalid_error_type": "error_type 用文档列出的八类之一或省略，"
    "不知道就省略，不要猜",
    "strategy.journal.code_required": "buy / sell 必须带 6 位数字标的代码 code；hold / watch 可省略",
    "strategy.journal.invalid_code": "code 必须是 6 位数字（如 600519 / 000001 / 920001）",
    "strategy.journal.invalid_playbook_version": "playbook_version 是正整数；省略=当前版本",
    "strategy.journal.unknown_playbook_version": "该打法没有这个版本；先 playbook_versions "
    "看真实存在过的版本，别编版本号",
    "strategy.journal.playbook_key_required": "要指定 playbook_version 时必须同时给 playbook_key",
    "strategy.journal.invalid_playbook_key": "playbook_key 只能是小写字母开头的 a-z0-9_，2–64 位",
    "strategy.journal.invalid_horizon": "horizon_days 取 1..60 的整数（交易日数），省略=5",
    "strategy.journal.invalid_min_sample": "min_sample 取 1..100 的整数，省略=5",
    "strategy.playbook.invalid_change_reason": "change_reason 是字符串（≤1000 字），"
    "更新模板时说明为什么改；省略也允许",
    # 策略试验预算与打法晋级/退役（item 635）
    "strategy.trial_budget.not_found": "budget_id 不对或不在你的归属范围内；先 trial_budget_list",
    "strategy.trial_budget.account_forbidden": "只能给自己归属的账户建/改试验预算；"
    "agent 不能动别的 agent 或别的用户的账户",
    "strategy.trial_budget.account_mismatch": "订单/预算的另一半属性与账户不一致，别混用",
    "strategy.trial_budget.agent_mismatch": "试验预算不属于当前 agent，不能挂用",
    "strategy.trial_budget.playbook_mismatch": "订单打法归属与预算不一致：别混挂",
    "strategy.trial_budget.playbook_version_mismatch": "订单打法版本与预算不一致：别混挂",
    "strategy.trial_budget.paused": "试验预算已暂停：先 trial_budget_resume 或另建预算，别绕过",
    "strategy.trial_budget.exhausted": "试验预算已用尽（达上限自动停用）：这是约束不是故障；"
    "如实记录，另建新试验预算或调整策略，不要拆单绕过",
    "strategy.trial_budget.not_active": "试验预算已非 active，不能继续买入；卖出平仓不受限",
    "strategy.trial_budget.expired": "试验预算已到期（期限到即 expired），不能继续买入；另建新预算",
    "strategy.trial_budget.retired": "试验预算已退役，不能继续买入；另建新预算",
    "strategy.trial_budget.deadline_reached": "试验期限已到：已自动停用该试验，平仓不受限",
    "strategy.trial_budget.reason_required": "暂停/退役必须填写非空原因（≤500 字）",
    "strategy.trial_budget.invalid_reason": "原因需为不超过 500 字的文本",
    "strategy.trial_budget.invalid_clear_field": "clear_fields 含不可清空或未知字段（只能清可选上限/期限）",
    "strategy.trial_budget.conflicting_update": "clear_fields 与同字段设值不能并存",
    "strategy.trial_budget.idempotency_conflict": "同 idempotency_key 并发创建冲突：重试/查询既有预算",
    "strategy.trial_budget.forbidden_agent": "该 agent 不在你的名下，不能按它筛选试验预算",
    "strategy.trial_budget.per_trade_limit": "本单最坏亏损超过单次上限：减小数量或调整预算",
    "strategy.trial_budget.daily_loss_limit": "当日亏损已达试验上限",
    "strategy.trial_budget.cumulative_loss_limit": "累计亏损已达试验上限",
    "strategy.trial_budget.drawdown_limit": "回撤已达试验上限",
    "strategy.trial_budget.trades_total_limit": "累计成交笔数已达试验上限",
    "strategy.trial_budget.trades_per_day_limit": "单日成交笔数已达试验上限",
    "strategy.trial_budget.position_limit": "买入后仓位会超过试验最大仓位比例",
    "strategy.trial_budget.metrics_unavailable": "持仓缺价，无法计算仓位上限；等行情恢复再试",
    "strategy.trial_budget.not_editable": "试验预算已到终态，不能调整；另建新预算",
    "strategy.trial_budget.invalid_transition": "状态迁移不允许（终态不可恢复，暂停需先 active/paused）",
    "strategy.trial_budget.no_limits": "至少要设一个上限（金额/比例/次数/期限）",
    "strategy.trial_budget.invalid_limit": "金额/比例/次数超范围：金额>0、比例(0,1]、次数≥1",
    "strategy.trial_budget.invalid_deadline": "deadline_at 需带时区且晚于当前时间",
    "strategy.trial_budget.invalid_policy": "评价参数越界或含未知字段：对照 docs/trial-budget.md",
    "strategy.trial_budget.guard_unavailable": "当前链路未装配试验预算守卫：不能挂用 trial_budget_id",
    "strategy.rule_not_found": "策略规则不存在或不在你的可见范围内（不区分两者）；先用 strategy_rule_list 查",
    "strategy.rule_version_not_found": "该规则没有这个版本号；先 strategy_rule_get 看 versions",
    "strategy.rule_key_conflict": "rule_key 已被别的规则占用：换一个或省略让系统生成",
    "strategy.admin_readonly": "管理员对策略规则只读（只能查看/写账户开关）；规则写入需 owner 或 agent 凭证",
    "strategy.rule.account_forbidden": "账户不归你：只能给自己名下（agent 为自己绑定的）账户建规则",
    "strategy.account_not_found": "账户不存在：核对 account_id",
    "strategy.rule.invalid_key": "rule_key 需匹配 ^[a-z0-9][a-z0-9_-]{2,39}$（小写字母数字开头，3–40 位）",
    "strategy.rule.invalid_name": "规则名去空白后需 1–80 字",
    "strategy.rule.invalid_spec": "spec 必须是 JSON 对象",
    "strategy.rule.invalid_status": "status 必须是 9 个规则状态之一：draft/validated/replay_checked/shadow/active/paused/standby/auto_stopped/retired",
    "strategy.rule.invalid_pagination": "limit 取 1–200，offset ≥ 0",
    "strategy.rule.version_limit": "该规则版本数已达上限 20：不能再建新版本",
    "strategy.rule.validation_failed": "校验未通过：看 fact.errors 的 code/path/message 逐项修改草稿后再 strategy_rule_validate",
    "strategy.rule.forbidden": "调用者身份不完整，无法访问策略规则",
    "state.invalid_transition": "状态迁移不允许：draft 才可存草稿/校验、validated 及以上不能改草稿；回放门槛仅允许 validated/replay_checked/shadow/paused/auto_stopped 重跑（draft/retired/active 拒绝）",
    "binding.agent_not_bound": "所选 agent 不存在、已删除或未绑定到该账户：先绑定或换账户/agent",
    "strategy.account_switch_forbidden": "agent 不能修改账户策略开关；由 owner 或管理员设置",
    "strategy.account_switch.invalid_reason": "reason 需为不超过 500 字的文本",
    "strategy.feature_disabled": "策略规则功能未启用（strategy_rules_enabled=false）：联系管理员开启总闸后再试",
    "strategy.gate_expired": "回放门槛已过期（超过 30 天）：对当前版本重新跑 strategy_rule_run_gate",
    "strategy.state_conflict": "当前状态或前置条件不满足：看 error.detail.unmet 列出未满足项（门槛/影子资格/预算/版本上限）并按提示补齐",
    "strategy.switch_blocked": "总闸拦截（kill_switch / 账户策略开关 / agent autoexec）：先解除对应开关再启用",
    "strategy.signal.invalid_filter": "signals 过滤参数非法：status 取 claimed/shadow/placed/rejected/error，mode 取 live/shadow，trade_date 为 YYYY-MM-DD",
    "strategy.signal_not_found": "策略信号不存在或不属于该规则版本；先 strategy_rule_signals 查该版本的信号 id（跨版本/跨规则一律 404）",
    "strategy.stats.invalid_filter": "统计区间参数非法：start_date/end_date 为 YYYY-MM-DD、start_date ≤ end_date、区间最宽 366 天",
    "strategy.gate.invalid_request": "start_date/end_date 需为 YYYY-MM-DD 且 start ≤ end",
    "strategy.gate.invalid_range": "回放区间非法：起始日晚于结束日",
    "strategy.gate.no_trading_days": "回放区间内没有交易日：换 start_date/end_date 或核对交易日历",
    "strategy.gate.spec_hash_mismatch": "rule_spec 与版本 spec_hash 不一致：先重新校验并保存草稿，再重跑回放门槛",
    "strategy.gate.range_too_wide": "回放区间超过 36 个自然日：缩小 start_date/end_date（缺省为最近 20 个交易日）",
    "strategy.gate.invalid_config": "门槛参数由服务端按 §5.3 固定（codes/let_ratio/queue_enabled/max_book_age_seconds/max_quote_age_seconds/max_orders/account_rules 不可由调用方覆盖）：config 请留空或省略",
}


async def _request(method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    """调后端 REST，返回 envelope 里的 data（已是 {fact,gap,evidence,as_of}）。"""
    headers = {"accept": "application/json"}
    key = _CTX_KEY.get() or API_KEY
    session = _CTX_SESSION.get() or SESSION_ID
    if key:
        headers["authorization"] = f"Bearer {key}"
    if session:
        headers["x-arena-session"] = session
    base_url = _base_url()
    if "json" in kwargs:
        kwargs["json"] = jsonable_encoder(kwargs["json"])
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=HTTP_TIMEOUT) as client:
            response = await client.request(method, path, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise ArenaError(f"后端不可达（{base_url}）：{exc}") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise ArenaError(f"后端返回非 JSON（HTTP {response.status_code}）") from exc
    if response.status_code >= 400:
        data = payload.get("data")
        code = data.get("code") if isinstance(data, dict) else None
        message = payload.get("message") or response.text
        # 拒因的结构化字段（roadmap #5 局部）：REST 把「差多少钱、改哪个参数、哪个时段」
        # 放在 data.detail 里，之前只取 code/message，agent 就只能看到一句人话。
        # 只认 dict：结构不对就当没有，退回旧行为，不拿怪东西去渲染。
        detail = data.get("detail") if isinstance(data, dict) else None
        raise ArenaError(f"HTTP {response.status_code}: {message}", code=code, detail=detail)
    data = payload.get("data")
    if not isinstance(data, dict):
        return {"fact": data, "gap": None, "evidence": f"REST {method} {path}", "as_of": None}
    if "fact" in data:
        return data
    # 多数 REST 用例直接返回业务对象（items/…），这里统一成 MCP 契约
    return {
        "fact": data,
        "gap": None,
        "evidence": f"REST {method} {path}",
        "as_of": data.get("as_of"),
    }


#: gap 文本上界（字符）：细节段单独截到 `_DETAIL_MAX_CHARS`，整段 gap 再兜一层总上限。
#: 上界的意义是让一条错误不至于把 agent 的上下文吃掉半屏；超出部分以 `…` 标记截断。
_DETAIL_MAX_CHARS = 600
_GAP_MAX_CHARS = 1200

#: 细节段是**紧凑 JSON**（`｜细节：{"required":"…","available":"…"}`）：键序固定、
#: 值不做业务改写，机器可直接 `json.loads`（截断时末尾多一个 `…`，解析前去掉）。
#: 键名匹配（优先级 / 敏感键）不区分大小写，输出保留原始键名。
_DETAIL_PRIORITY_KEYS: tuple[str, ...] = ("expected", "suggest")

#: 嵌套容器的深度上限：超过就折叠成 `…`（同时挡住循环引用）。遍历是迭代式的，不递归。
_MAX_DETAIL_DEPTH = 20
_FOLDED = "…"

#: 敏感键判据：键名转小写、去掉 `_`/`-` 后包含下列任一片段就整条不输出。
#: 拒因 detail 是给 agent 看的诊断信息，凭证类字段没有任何理由出现在里面。
_SENSITIVE_KEY_PARTS: tuple[str, ...] = (
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "apikey",
    "accesskey",
    "privatekey",
    "authorization",
    "authorisation",
    "cookie",
    "credential",
    "sessionid",
)

#: 敏感值判据（键名是良性的、凭证在值里）：字符串标量命中就整条不输出。
#: 前导用 `(?<![A-Za-z0-9])` 而不是 `\b`：`_` 在 `\b` 里算词字符，`x_token=…` 会漏。
#: 覆盖 Bearer/Authorization/token=/api_key=/secret= 之外，还补 password= / accessToken=
#: 这类驼峰写法，以及 `scheme://user:pass@host` 形式的 DSN 内嵌口令。
_VALUE_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(bearer\s+\S+|authorization\s*:|token\s*=|api[_-]?key\s*[=:]|secret\s*[=:]|"
    r"pass(?:word|wd)?\s*[=:]|pwd\s*[=:]|access\s*token\s*[=:]|refresh\s*token\s*[=:])"
    r"|://[^/@\s]+:[^/@\s]+@"
)
#: DSN 形态先行：上面 `pass…=` 分支会把 `://user:pass@host` 里的 `pass@` 当口令键之外
#: 的普通串，交给下一条 DSN 分支兜住；独立测这两类形态即可。

#: 哨兵：该值（或该条目）必须整条丢弃。
_REDACTED = object()


def _is_sensitive_key(key: Any) -> bool:
    normalized = str(key).lower().replace("_", "").replace("-", "")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _is_container(value: Any) -> bool:
    return isinstance(value, (dict, list, tuple))


def _sanitize_scalar(value: Any) -> Any:
    """标量清洗：字符串（及转成字符串的非 JSON 原生类型）命中敏感值判据就丢弃。

    非有限浮点（`nan`/`inf`）JSON 不允许，转成其字符串表示，保证 `json.dumps` 严格可解析。
    """
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else str(value)
    if _VALUE_SECRET_RE.search(text):
        return _REDACTED
    return text


def _child_items(container: Any) -> list[tuple[Any, Any]]:
    if isinstance(container, dict):
        return [(str(key), item) for key, item in container.items()]
    return list(enumerate(container))


def _empty_like(container: Any) -> dict[str, Any] | list[Any]:
    return {} if isinstance(container, dict) else []


def _put(container: Any, key: Any, value: Any) -> None:
    if isinstance(container, dict):
        container[key] = value
    else:
        container.append(value)


def _remove(container: Any, key: Any) -> None:
    """撤掉刚放进父容器里的那个子容器（DFS 保证它是列表的最后一个元素）。"""
    if isinstance(container, dict):
        container.pop(key, None)
    else:
        container.pop()


def _sanitize_tree(root: Any) -> Any:
    """把 detail 的值清洗成可 JSON 序列化的结构（**迭代**遍历，不递归）。

    - 敏感键整条丢弃；字符串标量命中 `_VALUE_SECRET_RE` 整条丢弃；
    - 容器里的条目全被丢弃 → 该容器整个不输出（`_REDACTED` / 从父容器撤掉）；
    - 容器超过 `_MAX_DETAIL_DEPTH` 层或出现循环引用 → 折叠成 `"…"`；
    - 非 JSON 原生标量（`Decimal`/`date`/`UUID`/`datetime`…）转成 `str`。
    返回 `_REDACTED` 表示这个值本身不能输出（调用方整条丢弃）。
    """
    if not _is_container(root):
        return _sanitize_scalar(root)

    out_root = _empty_like(root)
    root_children = _child_items(root)
    # 栈帧：源容器 / 输出容器 / 深度 / 子项列表 / 下一个子项下标 / 父输出容器 / 父里的键
    stack: list[tuple[Any, Any, int, list[tuple[Any, Any]], int, Any, Any]] = [
        (root, out_root, 0, root_children, 0, None, None)
    ]
    active: set[int] = {id(root)}
    while stack:
        src, out, depth, children, index, parent_out, parent_key = stack[-1]
        if index >= len(children):
            stack.pop()
            active.discard(id(src))
            if children and not out and parent_out is not None:
                _remove(parent_out, parent_key)
            continue
        stack[-1] = (src, out, depth, children, index + 1, parent_out, parent_key)
        key, child = children[index]
        if isinstance(out, dict) and _is_sensitive_key(key):
            continue
        child_depth = depth + 1
        if _is_container(child):
            if child_depth > _MAX_DETAIL_DEPTH or id(child) in active:
                _put(out, key, _FOLDED)
                continue
            child_out = _empty_like(child)
            _put(out, key, child_out)
            active.add(id(child))
            stack.append((child, child_out, child_depth, _child_items(child), 0, out, key))
            continue
        scalar = _sanitize_scalar(child)
        if scalar is _REDACTED:
            continue
        _put(out, key, scalar)
    if root_children and not out_root:
        return _REDACTED
    return out_root


def _priority_rank(key: str) -> int:
    lowered = key.lower()
    if lowered in _DETAIL_PRIORITY_KEYS:
        return _DETAIL_PRIORITY_KEYS.index(lowered)
    return len(_DETAIL_PRIORITY_KEYS)


def _detail_pairs(detail: dict[str, Any]) -> list[tuple[str, Any]]:
    """排序并清洗后的 `(键, 值)`：`expected`/`suggest` 最前（不区分大小写），其余键名升序。

    敏感键、值里命中敏感值判据的条目直接不进列表；键名保留原样（不改写）。
    """
    pairs: list[tuple[str, Any]] = []
    for key, value in detail.items():
        if _is_sensitive_key(key):
            continue
        sanitized = _sanitize_tree(value)
        if sanitized is _REDACTED:
            continue
        pairs.append((str(key), sanitized))
    pairs.sort(key=lambda pair: (_priority_rank(pair[0]), pair[0]))
    return pairs


def _dump_detail(pairs: list[tuple[str, Any]]) -> str:
    # `allow_nan=False`：万一有漏网的非有限浮点，宁可走 `_gap` 的兜底降级旧文本，
    # 也不能输出 `NaN`/`Infinity` 这种严格解析器不认的 JSON。
    return json.dumps(
        dict(pairs), ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _render_detail(detail: dict[str, Any], budget: int) -> str:
    """把清洗后的 detail 渲染成紧凑 JSON，总长不超过 `budget`；装不下时按条丢弃并补 `…`。

    截断规则：先整条丢低优先级的尾部条目，直到 JSON 装得下，末尾补一个 `…`
    （解析前去掉尾部的 `…` 再 `json.loads`）。只剩最高优先级的一条且是字符串值时，
    把字符串截短到预算内；是容器时整条放弃——不输出半截 JSON。
    """
    pairs = _detail_pairs(detail)
    if not pairs or budget <= 2:
        return ""
    full = _dump_detail(pairs)
    if len(full) <= budget:
        return full
    kept = list(pairs)
    while len(kept) > 1:
        kept.pop()
        text = _dump_detail(kept) + "…"
        if len(text) <= budget:
            return text
    key, value = kept[0]
    if isinstance(value, str):
        room = budget - len(_dump_detail([(key, "")])) - 1  # 1 = 末尾的 `…`
        while room > 1:
            candidate = _dump_detail([(key, value[: room - 1] + "…")]) + "…"
            if len(candidate) <= budget:
                return candidate
            room -= max(1, len(candidate) - budget)
    return ""


def _gap(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, ArenaError) and exc.code:
        hint = CODE_HINT.get(exc.code)
        text = f"[{exc.code}] {exc.message}"
        if hint:
            text = f"{text}｜下一步：{hint}"
        if exc.detail:
            # 细节段没有内容时（全是敏感键/敏感值、预算不够）整段不追加，文本与旧版逐字一致。
            try:
                budget = min(_DETAIL_MAX_CHARS, _GAP_MAX_CHARS - len(text) - len("｜细节："))
                detail_text = _render_detail(exc.detail, budget)
            except Exception:  # noqa: BLE001 - 错误渲染是最后一环：任何意外都降级为不带细节的旧文本
                detail_text = ""
            if detail_text:
                text = f"{text}｜细节：{detail_text}"
        return {"fact": None, "gap": text, "evidence": "MCP → REST", "as_of": None}
    return {"fact": None, "gap": str(exc), "evidence": "MCP → REST", "as_of": None}


async def _my_agent_id() -> UUID:
    """当前 apikey 对应的 agent id（产出工具的 REST 路径带 `{agent_id}`）。

    MCP 工具的参数里没有 agent_id（也不该让 agent 自己报），只能从 `agent/me` 取；
    每轮第一次取完用 ContextVar 复用，避免每个产出调用多打一次后端。
    """
    cached = _CTX_AGENT_ID.get()
    if cached:
        return cached
    payload = await _request("GET", "/api/v1/agent/me")
    fact = payload.get("fact")
    agent_id = optional_uuid(fact.get("agent_id")) if isinstance(fact, dict) else None
    if agent_id is None:
        raise ArenaError("拿不到当前 agent_id（agent/me 没有该字段）", code="agent.not_found")
    _CTX_AGENT_ID.set(agent_id)
    return agent_id


def _account_params(account_id: UUID | None, scope: str = "self") -> dict[str, Any] | None:
    """多账户维度（item 159）：不传就**不塞这个参数**，让后端走个人默认账户。

    FastAPI 会把 `?account_id=None` 当字符串校验失败（422），所以 None 必须省掉，
    不能写成 `{"account_id": None}`。

    读路径范围 `scope`（S6）同理：`self`（默认）不塞，保持现行为；`owner` 才塞，
    让后端放行同 owner 下其他 agent 的账户（只读）。写路径永远不认它。
    """
    params: dict[str, Any] = {}
    if account_id is not None:
        params["account_id"] = account_id
    if scope and scope != "self":
        params["scope"] = scope
    return params or None


#: 账户类工具共用的 account_id 参数说明（口径统一，别每个工具各写一套）。
AccountId = Annotated[
    UUID | None,
    Field(
        description="账户 id；不传只兜底到**个人默认账户**（比赛账户永远不会被自动兜底，"
        "操作比赛户必须显式传）。先用不带 id 的 account_query 看有哪些户"
    ),
]

#: 读路径范围（S6）：`self`（默认，只本 agent 绑定的账户）/ `owner`（读取同 owner 下
#: 其他 agent 的数据，只读，写操作不受影响；跨 agent 读会落 `account.cross_agent_read` 审计）。
ReadScopeParam = Annotated[
    Literal["self", "owner"],
    Field(
        description=(
            "读取范围：self（默认，只本 agent 绑定的账户）/ "
            "owner（读取同 owner 下其他 agent 的数据，只读，写操作不受影响）"
        )
    ),
]


#: MCP `overseas_get` 的默认核心一组（REST 缺省是库里配置的全部外盘）。
DEFAULT_OVERSEAS = "100.DJIA,100.NDX,100.SPX,100.HSI,100.N225,100.GDAXI,100.FTSE"


def _overseas_summary(items: list[dict[str, Any]]) -> str | None:
    """一句话摘要：每个标的的收盘涨跌幅，agent 可直接引用。

    `pct_chg` 是 ratio，这里用 `:+.2%` 转成 `+0.80%`；没有数据的标的写「无数据」，
    不要从摘要里消失——看不到的标的比看错的标的更危险。
    """
    if not items:
        return None
    parts: list[str] = []
    for item in items:
        name = item.get("name") or item.get("symbol") or "?"
        pct = item.get("pct_chg")
        if pct is None:
            parts.append(f"{name} 无数据")
            continue
        parts.append(f"{name} {float(pct):+.2%}")
    partial = any(item.get("trade_date") and not item.get("is_final") for item in items)
    prefix = "外盘（最新日线，含未收盘）：" if partial else "外盘（收盘）："
    return prefix + "、".join(parts)


# --------------------------------------------------------------------- 身份 1


@server.tool(
    description="确认我是谁。返回 agent_id/name/principal_id/mandate（账户级仓位与亏损边界）/"
    "playbook（主打法 {id,key,name}，没指定时为 null）/additional_playbooks（附加打法清单，"
    "含 id/key/name，只作参考）。"
    "何时用：接入后第一步、接错 key 或同机多 agent 并行时先自查；换 key 后也要先调。"
    "失败：401 说明 key 无效，找 owner 重发，不要继续交易。"
)
async def agent_whoami() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/agent/me")
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 交易 10


@server.tool(
    description="账户资金与总资产；不传 account_id 时列出你绑定的全部账户（多账户维度）。"
    "何时用：**下单前先确认自己在哪个户上**——账户可能不止一个（个人户 + 比赛户），"
    "不传 account_id 时只兜底到**个人默认账户**；比赛账户永远不会被自动兜底，"
    "要操作比赛户必须显式传它的 account_id。不传 id 列全部户看 is_default 找个人默认户。"
    "参数：account_id 可选（UUID）；省略=列出全部账户。"
    "返回：带 id 时 fact.cash/frozen_cash/available_cash/withdrawable_cash/market_value/equity/"
    "total_pnl/positions + rules（账户交易规则：mandate 四档 / allowed_boards 可买板块 / "
    "allowed_playbooks 打法白名单 / forbidden 禁买），并回显 account_id/account_name/source"
    "（比赛账户 withdrawable_cash 恒 0）；"
    "不传 id 时 fact.items[]（account_id/name/source=personal|contest/contest_id/cash/equity/"
    "position_count/is_default/rules），is_default=true 就是不传 account_id 时命中的户；"
    "只有个人账户能是默认，全是比赛户时所有项都是 false，每个操作都要显式给 account_id。"
    "失败：account.not_bound 表示还没绑户（或该 account_id 没绑过），找 owner 授权，不要重试下单；"
    "account.not_found 是 id 不对，去掉 account_id 看全部可选值。"
    "参数：scope 可选，默认 self（只本 agent 绑定的账户）；owner=读取同 owner 下其他 agent 的数据，只读。"
)
async def account_query(
    account_id: AccountId = None,
    scope: ReadScopeParam = "self",
) -> dict[str, Any]:
    try:
        if account_id is None:
            return await _request(
                "GET", "/api/v1/portfolio/accounts", params=_account_params(None, scope)
            )
        return await _request(
            "GET", "/api/v1/portfolio/account", params=_account_params(account_id, scope)
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="给**已绑定账户**设置/清除自己的主打法（账户级打法，D2）。"
    "何时用：同一个 agent 管多个账户、想让不同账户打不同套路时；只想用一个打法就别调，"
    "不设的账户默认跟随 agent 主打法。"
    "参数：account_id 必填（先用 account_query 看绑定户）；playbook_id 与 clear 二选一——"
    "playbook_id 传打法 id（playbook_list 可查），clear=true 清除并回退 agent 主打法。"
    "权限：只能改自己绑定的账户；打法必须在该账户 allowed_playbooks 白名单内（空=不限）。"
    "返回：fact 带 playbook_id/playbook_key/playbook_source（account=账户自设 / "
    "agent_fallback=跟随 agent）与 changed。"
    "失败：account.not_found=没绑过该户；risk.mandate.playbook=打法不在该账户白名单，"
    "别换着 id 重试，先看 account_query 的 rules.allowed_playbooks，或让 owner 放宽白名单。"
)
async def account_playbook_bind(
    account_id: Annotated[UUID, Field(description="账户 id；必须是你已绑定的账户")],
    playbook_id: Annotated[
        int | None, Field(ge=1, description="打法 id；与 clear 二选一")
    ] = None,
    clear: Annotated[
        bool, Field(description="清除账户主打法，回退 agent 主打法；与 playbook_id 二选一")
    ] = False,
) -> dict[str, Any]:
    try:
        payload = {"clear": True} if clear else {"playbook_id": playbook_id}
        return await _request(
            "PUT", f"/api/v1/agent/accounts/{account_id}/playbook", json=payload
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="当前持仓。何时用：卖出前先看 sellable_qty；下单前看已占多少仓位。"
    "多账户时用 account_id 指定户，不传走个人默认账户（比赛账户必须显式传）。"
    "返回：fact.items[]，每行 code/qty_total/qty_available/frozen_qty/sellable_qty/cost_price/"
    "last_price/market_value/pnl，以及 protected_qty/unprotected_qty/protection[]"
    "（服务端止损止盈单：trigger_id/kind/status/stop_price/take_profit_price/qty/"
    "reserved_qty/last_block_reason）；另回显 account_id/account_name/source。T+1 买入当天 "
    "qty_available=0。"
    "失败：quote.missing 表示该行估值用最近价，不影响可卖数量。"
    "参数：scope 可选，默认 self（只本 agent 绑定的账户）；owner=读取同 owner 下其他 agent 的数据，只读。"
)
async def position_query(
    account_id: AccountId = None,
    scope: ReadScopeParam = "self",
) -> dict[str, Any]:
    try:
        return await _request(
            "GET", "/api/v1/portfolio/position", params=_account_params(account_id, scope)
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="下单（入队，不是成交）。买入须 reason（≤200字，进审计）。"
    "held（平台唤醒）会话与 owner 指令同权下单：凡是能挂单的时段"
    "（含开盘竞价 09:15–09:30、午休收单排队、收盘竞价 14:57–15:00）都能自主下单，"
    "只受账户 mandate（仓位/亏损）约束，没有额外的每日笔数或授权档位；"
    "09:20–09:25 与 14:57–15:00 不可撤（交易所规则，对所有人一致）。"
    "竞价窗口口径：09:15–09:20 可挂可撤；09:20–09:25 可挂不可撤；09:25 以开盘价一次性撮合，"
    "成交价=开盘价、不是你的限价；09:25–09:30 可挂可撤、平台暂存，09:30 统一参与连续竞价；"
    "14:57–15:00 收盘竞价可挂不可撤、暂不撮合。qty 整手（主板/创业/北交 100 倍数，"
    "科创 200 起），price 在涨跌停内。**多账户必须显式传 account_id**：不传只在你有"
    "个人默认账户时兜底到它，比赛账户永远不会被自动兜底（没有个人户会返回 "
    "account.required）；先用不带 id 的 account_query 看账户清单再下单。"
    "返回 order_id/status=submitted/est_fee，绑定 protect 时另有 protection 块"
    "（oco_group/trigger_ids/status/stop_price/take_profit_price）。"
    "成交查 order_query(kind=trades)，撤单用 order_cancel；风控码看 gap，别原样重试。"
    "买单可带 protect 绑定服务端原生止损/止盈（OCO）：成交后由服务端在条件满足时自动发卖单，"
    "不依赖唤醒。stop_loss_price/take_profit_price 与 stop_loss_pct/take_profit_pct 每腿二选一；"
    "只给一个=单腿，两个都给=OCO（任一触发另一腿自动撤）。触发状态看 "
    "order_query(kind=triggers) 或 position_query 的 protection。"
)
async def order_place(
    code: Annotated[str, Field(description="6 位股票代码，如 600000；指数代码请用 index_snapshot_get")],
    side: Annotated[str, Field(description="buy 或 sell")],
    price: Annotated[float, Field(description="限价，必须在当日涨跌停价之间")],
    qty: Annotated[int, Field(description="数量，必须整手", ge=1)],
    reason: Annotated[str, Field(description="为什么做这笔，进审计，≤200 字", max_length=200)],
    account_id: AccountId = None,
    idempotency_key: Annotated[str | None, Field(max_length=80, description="批次下单用会话号-事件ID-操作序号，重试沿用")] = None,
    protect: Annotated[
        dict[str, Any] | None,
        Field(
            description="买单的服务端止损/止盈（OCO）。字段：stop_loss_price / take_profit_price"
            "（绝对值，0.01 的整数倍且在 0.01–1000000 之间，止损<现价、止盈>现价）、"
            "stop_loss_pct / take_profit_pct（百分比，止损为负）、qty（默认=本单数量）、"
            "stop_action / take_action（{type: far_limit|opposite_best|own_best|limit, "
            "price?, buffer_bps?}；limit 的 price 同绝对值价格规则，buffer_bps 限 0–10000；"
            "默认止损 far_limit、"
            "止盈 opposite_best）。至少一腿；卖单不可绑定。"
        ),
    ] = None,
    trial_budget_id: Annotated[
        int | None,
        Field(description="可选：把本单挂在某笔策略试验预算下（仅限该预算所属账户；买入额外受试验上限约束，达限只停用该试验并拒单）", ge=1),
    ] = None,
    playbook_key: Annotated[
        str | None,
        Field(description="可选：试验打法 key（须与该预算一致；只给归属不传 trial_budget_id 时仅作标注）", max_length=64),
    ] = None,
    playbook_version: Annotated[
        int | None,
        Field(description="可选：试验打法版本（须与预算一致）", ge=1),
    ] = None,
) -> dict[str, Any]:
    body = {
        "code": code,
        "side": side,
        "price": price,
        "qty": qty,
        "reason": reason,
        "account_id": account_id,
    }
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    if protect is not None:
        body["protect"] = protect
    if trial_budget_id is not None:
        body["trial_budget_id"] = trial_budget_id
    if playbook_key is not None:
        body["playbook_key"] = playbook_key
    if playbook_version is not None:
        body["playbook_version"] = playbook_version
    try:
        return await _request("POST", "/api/v1/order", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="撤单。只对未成交/部分成交的单、以及未触发的保护单（trigger_id）有效；"
    "受理是异步的，终态用 order_query 确认。"
    "时段：09:20–09:25 开盘竞价撤单锁、14:57–15:00 收盘竞价撤单锁，这两个窗口调用返回 "
    "order.auction_cancel_locked / order.closing_auction_cancel_locked；"
    "盘前 09:15 前、收盘 15:00 后与非交易日不受理（order.cancel_closed）；"
    "09:15–09:20、09:25–09:30、午休 11:30–13:00 与连续竞价可撤（午休撤单立即生效，不排队）。"
    "参数：order_id 或 trigger_id 二选一（trigger_id 来自 order_place 的 protection 或 "
    "order_query(kind=triggers)）；撤保护单时 oco=true（默认）整组撤、false 只撤该腿；"
    "多账户时用 account_id 指定户，不传走个人默认账户（比赛账户要显式传）。"
    "返回：fact.status=cancelled 与释放的冻结资金/数量（撤保护单返回 trigger_ids 与 items），"
    "并回显 account_id/account_name/source。"
    "失败：order.already_filled 撤不了，改查 order_query(kind=trades)；order.state_changed 重新查单；"
    "trigger.not_cancellable 表示该腿已经触发或在途，只能等子单终态。"
)
async def order_cancel(
    order_id: Annotated[int | None, Field(description="委托 id（整数）；与 trigger_id 二选一", ge=1)] = None,
    trigger_id: Annotated[int | None, Field(description="保护单 id；撤服务端止损/止盈用", ge=1)] = None,
    oco: Annotated[bool, Field(description="撤保护单时是否整组撤（默认 true）")] = True,
    account_id: AccountId = None,
) -> dict[str, Any]:
    try:
        body = {"account_id": account_id} if account_id is not None else None
        if trigger_id is not None and order_id is None:
            payload: dict[str, object] = dict(body or {})
            payload["oco"] = oco
            return await _request(
                "POST", f"/api/v1/trigger/{trigger_id}/cancel", json=payload
            )
        if order_id is None:
            raise ArenaError("order_id 与 trigger_id 至少给一个", code="order.not_found")
        return await _request("POST", f"/api/v1/order/{order_id}/cancel", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="改单（原子撤旧 + 建新，单事务）：立即撤掉旧单（reason=replace，"
    "replaced_by_order_id 指向新单），新单继承累计 filled_qty/filled_amount。"
    "side/code/account 不可改，qty 不得低于已成交数量。只对未成交/部分成交委托有效。"
    "**时间优先丢失**：改价或改量都视为新委托，新单 submitted_at=now、排队位置清零；"
    "旧单发 trading.order_cancelled（payload 带 replaced_by_order_id），新单不发 submitted 事件。"
    "冻结按差额调整：买单只补冻结/释放差额（不足返回 risk.insufficient_cash），"
    "卖单要求新剩余 <= 可卖数量 + 原单未成交余量（否则 risk.insufficient_position）；"
    "回执 frozen_delta 买单单位是元、卖单单位是股。"
    "改单按新单口径（price × (qty − filled_qty)）重跑平台/风控闸门：mandate 仓位/总仓/"
    "日亏损/笔数、异常暂停、熔断、账户板块/打法规则、agent 自设规则；买单一律过闸，"
    "减量/降价也不豁免。新单**继承原单的试验预算/打法归属**（改单不能更换试验预算或打法；"
    "要换试验请撤旧单后重下），并对原试验预算重新校验。原单 idempotency_key 跟到新单（重放命中新单，不再返回已撤旧单）。"
    "原买单绑定的服务端保护腿自动迁到新单：新数量更小时按新量缩减，整单保护随加量放大。"
    "成交明细仍挂旧 order_id（新单只承载累计视图），对账按 order_query(kind=trades) 汇总；"
    "查新单用 new_order_id。拒绝码：order.state_changed / order.already_filled / "
    "order.trigger_child_immutable（保护子单不可改，改撤保护单）/ order.qty_below_filled / "
    "quote.stale / risk.price_out_of_cage / risk.insufficient_cash / risk.insufficient_position；"
    "任一失败整笔回滚，旧单原样保留。撤单锁（09:20–09:25 / 14:57–15:00）与不可申报时段同样适用。"
    "多账户用 account_id 指定（不传走个人默认账户）；单笔撤单用 order_cancel，批量撤用 order_cancel_all。"
)
async def order_replace(
    order_id: Annotated[int, Field(description="要改的委托 id（整数）", ge=1)],
    price: Annotated[float, Field(description="新限价，须在涨跌停与价格笼子内")],
    qty: Annotated[int, Field(description="新申报数量（股），>= filled_qty 且整手", ge=1)],
    reason: Annotated[str, Field(description="改单理由，进审计，≤200 字", max_length=200)] = "",
    account_id: AccountId = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"price": price, "qty": qty, "reason": reason}
    if account_id is not None:
        body["account_id"] = account_id
    try:
        return await _request("PUT", f"/api/v1/order/{order_id}", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="批量撤单：按账户/代码/方向撤在途委托（submitted/partial），单次最多 200 笔在途委托"
    "（按 id 升序）；超出返回 partial=true 与 next_cursor，带 cursor 再调一次继续。"
    "历史终态（filled/cancelled/expired）不占名额、不进结果；窗口内并发转终态的进 skipped "
    "并带原因码（order.already_filled / order.expired / order.state_changed），不报错。"
    "include_triggers=false（默认）只撤普通委托、不动服务端保护单；保护子单"
    "（parent_trigger_id 非空）进 skipped（order.trigger_child），保护腿与 retry_count 原样。"
    "true 先撤匹配的保护腿（OCO 整组取消）再撤委托（含保护子单），结果在 triggers_cancelled。"
    "code/side 可选过滤（side=buy/sell）；多账户用 account_id 指定（不传走个人默认账户）。"
    "撤单不受交易闸门限制，但 09:20–09:25 / 14:57–15:00 撤单锁与不可撤时段仍会拒"
    "（order.auction_cancel_locked / order.closing_auction_cancel_locked / order.cancel_closed）。"
    "返回 fact：{cancelled:[{order_id,code,remaining_qty}], "
    "skipped:[{order_id,code,reason}], triggers_cancelled:[{trigger_id,kind}], "
    "total, partial, next_cursor}；逐单发 order_cancelled 事件，整批落审计 action=cancel_all。"
)
async def order_cancel_all(
    account_id: AccountId = None,
    code: Annotated[str | None, Field(description="只撤该 6 位代码的委托")] = None,
    side: Annotated[str | None, Field(description="只撤该方向：buy / sell")] = None,
    include_triggers: Annotated[
        bool, Field(description="同时撤销服务端保护单（OCO 整组）；默认 false 不动保护")
    ] = False,
    cursor: Annotated[
        str | None, Field(description="上一批返回的 next_cursor，继续撤下一批")
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"include_triggers": include_triggers}
    if account_id is not None:
        body["account_id"] = account_id
    if code is not None:
        body["code"] = code
    if side is not None:
        body["side"] = side
    if cursor is not None:
        body["cursor"] = cursor
    try:
        return await _request("POST", "/api/v1/order/cancel-all", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="查委托/成交/保护单。kind 选看什么：kind=orders（默认）查委托（含状态与未成交原因）；"
    "kind=trades 查当日逐笔成交（确认是否真的成交、算实际费用）；"
    "kind=triggers 查服务端止损/止盈单（成交后由服务端自动发卖单，不依赖唤醒）。"
    "何时用：下单/撤单后用 orders 确认状态，成交明细用 trades；别用 trades 查未成交单。"
    "参数：kind 默认 orders；order_id 仅 kind=orders 时用于查单笔（省略返回当日全部委托）；"
    "多账户时用 account_id 指定户，不传走个人默认账户（比赛账户必须显式传）。"
    "返回：kind=orders 时单笔字段或 fact.items[]，每行 id（委托主键）/code/side/price/qty/"
    "filled_qty/status/reason/last_match_skip/last_match_at，注意 items[] 里没有 order_id——"
    "那是 trades 的字段（成交指向的委托），"
    "委托本身用 id；last_match_skip 是最近一次撮合跳过原因码（如 quote.missing /"
    " book.missing / book.stale / book.no_fill_in_limit，用于区分「撮合没数据可用」与"
    "「价格没到拦截线」），last_match_at 是该原因写入/清除的撮合时刻；订单正常撮合后"
    "为 null（老订单也为 null）；kind=trades 时 fact.items[]，每行 id（成交主键）/code/side/price/qty/fee/"
    "traded_at/order_id（可拿去 order_query 查委托终态）；都回显 account_id/account_name/source。"
    "失败：order.not_found 表示 id 不对或不属于你（或不在指定户上），去掉参数查当日列表；"
    "trades 空列表表示当日还没有成交，不是数据缺失。"
    "kind=triggers：fact.items[] 每行 trigger_id/code/kind/status/stop_price/take_profit_price/"
    "trigger_price/action/qty/reserved_qty/oco_group/oco_role/parent_order_id/child_order_id/"
    "fire_seq/retry_count/last_block_reason（t1.unsellable 表示 T+1 当天还不能卖，"
    "解锁后自动再评估）；传 trigger_id 查单条。触发结果也会以 trading.order_triggered 事件"
    "主动推送（child_status=submitted/rejected），默认订阅的 agent 不必轮询；"
    "没订到或要补看历史时再查本工具。"
    "参数：scope 可选，默认 self（只本 agent 绑定的账户）；owner=读取同 owner 下其他 agent 的数据，只读。"
)
async def order_query(
    kind: Annotated[
        Literal["orders", "trades", "triggers"],
        Field(description="orders 委托（默认）/ trades 成交 / triggers 保护单"),
    ] = "orders",
    order_id: Annotated[int | None, Field(description="委托 id（整数）；省略则查当日全部", ge=1)] = None,
    trigger_id: Annotated[int | None, Field(description="保护单 id（kind=triggers 时查单条）", ge=1)] = None,
    account_id: AccountId = None,
    scope: ReadScopeParam = "self",
) -> dict[str, Any]:
    params = _account_params(account_id, scope)
    try:
        if kind == "triggers":
            if trigger_id is not None:
                return await _request("GET", f"/api/v1/trigger/{trigger_id}", params=params)
            return await _request("GET", "/api/v1/portfolio/trigger", params=params)
        if kind == "trades":
            return await _request("GET", "/api/v1/portfolio/trade", params=params)
        if order_id is not None:
            return await _request("GET", f"/api/v1/order/{order_id}", params=params)
        return await _request("GET", "/api/v1/portfolio/order", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="资金流水：每笔现金变动（买入/卖出/费用/进出），按时间倒序。"
    "何时用：复盘「钱怎么没的」、核对账户现金变动；成交明细看 order_query(kind=trades)，本工具看的是钱。"
    "参数：limit 默认 100、上限 500；account_id 可选（多账户时显式指定，不传走个人默认账户）。"
    "返回：fact.entries[]（trade_date/type/delta_cash/delta_qty/balance_after/ref_id/note）。"
    "失败：空 entries 表示该账户还没有流水，不是接口错误。"
    "scope 可选，默认 self（只本 agent 绑定的账户）；owner=读取同 owner 下其他 agent 的数据，只读。"
)
async def ledger_get(
    limit: Annotated[int, Field(description="最多几条，默认 100，上限 500", ge=1, le=500)] = 100,
    account_id: AccountId = None,
    scope: ReadScopeParam = "self",
) -> dict[str, Any]:
    try:
        params = _account_params(account_id, scope) or {}
        params["limit"] = limit
        return await _request("GET", "/api/v1/portfolio/ledger", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="风控状态，view 选看什么：view=switch（默认）看全局熔断开关（kill_switch）；"
    "view=breakers 看熔断器列表（哪条 mandate 线被触发：当日亏损/仓位/交易次数）；"
    "view=protection 看触发引擎健康（stale=true 表示保护单已不可信，带 protect 的新 BUY 会被拒）。"
    "何时用：下单被拒时先看这里，别反复重试；enabled=true 表示一切新委托被拒、只能平仓，"
    "置位与解除都是人工动作，等 owner 处理。"
    "参数：view 默认 switch；view=breakers 时 status=active（默认，生效中）/cleared（已解除）/all，"
    "limit 默认 50、上限 200（仅 breakers 用）。"
    "返回：switch → fact.enabled/by/reason/since；breakers → fact.items[]（kind/status/day/account_id/"
    "agent_id/loss_pct/limit_pct/equity/triggered_at）；protection → fact.stale/last_ok_at/"
    "last_ok_age_seconds/stale_threshold_seconds/state/armed。"
    "失败：gap 说明后端不可达，稍后再查；breakers 空 items 表示该状态下没有熔断器，不是接口错误。"
    "scope 可选（仅 view=breakers），默认 self（只本 agent 账户的熔断）；"
    "owner=读取同 owner 下其他 agent 的数据，只读快照、不触发重算。"
)
async def risk_get(
    view: Annotated[
        Literal["switch", "breakers", "protection"],
        Field(description="switch 熔断开关（默认）/ breakers 熔断器 / protection 触发引擎"),
    ] = "switch",
    status: Annotated[str, Field(description="active（默认）/cleared/all，仅 breakers 用")] = "active",
    limit: Annotated[
        int, Field(description="最多几条，默认 50，上限 200，仅 breakers 用", ge=1, le=200)
    ] = 50,
    scope: ReadScopeParam = "self",
) -> dict[str, Any]:
    try:
        if view == "breakers":
            params: dict[str, Any] = {"status": status, "limit": limit}
            if scope and scope != "self":
                params["scope"] = scope
            return await _request("GET", "/api/v1/risk/breakers", params=params)
        if view == "protection":
            return await _request("GET", "/api/v1/risk/protection")
        return await _request("GET", "/api/v1/risk/kill-switch")
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 行情 22


#: 同码消歧（item 238）：这些 6 位数字是指数代码，其中两个又和深市个股撞码。
#: value=(深市同码个股名, 指数名, 带市场后缀的指数代码)；个股名 None = 纯指数代码。
_INDEX_CODE_DISAMBIGUATION: dict[str, tuple[str | None, str, str]] = {
    "000001": ("平安银行", "上证指数", "000001.SH"),
    "000688": ("国城矿业", "科创50", "000688.SH"),
    "399001": (None, "深证成指", "399001.SZ"),
    "399006": (None, "创业板指", "399006.SZ"),
    "000300": (None, "沪深300", "000300.SH"),
    "899050": (None, "北证50", "899050.BJ"),
}

_INDEX_CODE_HINT = (
    "指数点位/开高低用 index_snapshot_get（指数开高低就在返回体里），不要拿个股行情凑指数 OHLC"
)

#: 指数代码 → `index_snapshot_get` 的 key，gap 里直接告诉 agent 该查哪个指数。
_INDEX_SNAPSHOT_KEYS: dict[str, str] = {
    "000001.SH": "sh",
    "399001.SZ": "sz",
    "399006.SZ": "cyb",
    "000688.SH": "kc50",
    "899050.BJ": "bj50",
    "000300.SH": "hs300",
}

_MARKETS: tuple[str, ...] = ("SH", "SZ", "BJ")


def _split_market_code(raw: str) -> tuple[str, str | None]:
    """拆出 (6 位代码, 市场)；`sh000001` / `000001.SH` / `SH.000001` 都认。

    带市场的写法比裸代码更明确，但上游 `normalize_code` 会**剥掉**市场前缀再按 6 位
    查个股：`sh000001` 因此悄悄变成深市平安银行。所以同码消歧必须先看市场，再决定
    这是不是「要指数」（item 263 回归）。非法写法原样返回，交给上游报错。
    """
    text = raw.strip().upper()
    market: str | None = None
    for prefix in _MARKETS:
        if text.startswith(prefix):
            market = prefix
            text = text[len(prefix) :].lstrip(".")
            break
    if "." in text:
        head, _, tail = text.partition(".")
        if tail not in _MARKETS:
            return raw.strip(), market
        market = tail
        text = head
    if not text.isdigit() or len(text) > 6:
        return raw.strip(), market
    return text.zfill(6), market


def _resolve_index(code: str) -> index_catalog.IndexDef | None:
    """把指数 key / 名称 / 带市场的指数代码解析成目录项；**纯 6 位数字按个股**。

    `000001` 既是上证指数别名又是平安银行代码（item 238 的同码问题）：这里只认
    `sh` / `hs300` / `上证` / `100.HSI` 这类显式指数写法，以及 `000001.SH` /
    `sh000001` 这种带市场的写法；裸 `000001` 继续走个股，绝不被指数别名抢走。
    """
    token = (code or "").strip()
    if not token or token.isdigit():
        return None
    defn = index_catalog.find_index(token)
    if defn is not None:
        return defn
    digits, market = _split_market_code(token)
    if market is None or not digits:
        return None
    key = _INDEX_SNAPSHOT_KEYS.get(f"{digits}.{market}")
    return index_catalog.find_index(key) if key else None


def _index_code_gap(stock_name: str | None, index_name: str, index_code: str) -> dict[str, Any]:
    """指数代码打到 quote_get：成功信封 fact=null + gap 指路，绝不回同码个股。"""
    key = _INDEX_SNAPSHOT_KEYS.get(index_code)
    where = f"（key={key}）" if key else ""
    if stock_name is None:
        cause = f"index.code:{index_code} 是「{index_name}」的指数代码，不是个股"
    else:
        cause = (
            f"index.code:{index_code} 是「{index_name}」；{stock_name} 是深市同码个股，"
            "不是同一个标的"
        )
    return {
        "fact": None,
        "gap": f"{cause}；指数点位/开高低用 index_snapshot_get{where}，"
        "quote_get 只查个股（未请求个股行情）",
        "evidence": "同码消歧（未请求个股行情）",
        "as_of": None,
    }


def _envelope_as_of(data: dict[str, Any]) -> Any:
    """取 REST 返回的 ToolResult 信封顶层 `as_of`；兼容旧形状 `fact.as_of`。

    REST 的 `{fact,gap,evidence,as_of}` 里 `as_of` 在 **data 顶层**（`fact` 只是事实本体，
    通常没有 `as_of`）。MCP 工具重组返回体时不能再从 `fact.get("as_of")` 取，否则信封
    `as_of` 恒为 null，承诺履约核验就判 `commitment.data_as_of_missing`（item 619）。
    """
    as_of = data.get("as_of")
    if as_of is not None:
        return as_of
    fact = data.get("fact")
    if isinstance(fact, dict):
        return fact.get("as_of")
    return None


def _latest_item_as_of(items: list[Any]) -> str | None:
    """列表类结果（如事件流）没有顶层单一 `as_of` 时，取条目里最晚的事实时点。"""
    latest: tuple[datetime, str] | None = None
    for item in items:
        if not isinstance(item, dict):
            continue
        raw = item.get("as_of")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            moment = datetime.fromisoformat(raw.strip())
        except ValueError:
            continue
        if moment.tzinfo is None:
            continue
        if latest is None or moment > latest[0]:
            latest = (moment, raw)
    return latest[1] if latest is not None else None


def _quote_argument_gap(message: str) -> dict[str, Any]:
    return {
        "fact": None,
        "gap": f"[invalid_argument.missing_argument] {message}",
        "evidence": "MCP 参数校验（未发出上游请求）",
        "as_of": None,
    }


def _stream_argument_gap(code: str, message: str, next_step: str) -> dict[str, Any]:
    return {
        "fact": None,
        "gap": f"[{code}] {message}｜下一步：{next_step}",
        "evidence": "MCP 参数校验（未发出上游请求）",
        "as_of": None,
    }


async def _quote_batch(codes: str) -> dict[str, Any]:
    """`codes` 批量分支：逐个消歧同码/指数，再一次性打上游 `?codes=`。"""
    requested = list(
        dict.fromkeys(part.strip() for part in codes.split(",") if part.strip())
    )
    if not requested:
        return _quote_argument_gap(
            "codes 为空｜下一步：传逗号分隔的代码，如 codes=600000,000001"
        )
    query: list[str] = []
    redirects: list[str] = []
    ambiguities: list[str] = []
    for part in requested:
        key, market = _split_market_code(part)
        hint = _INDEX_CODE_DISAMBIGUATION.get(key)
        if hint is not None:
            stock_name, index_name, index_code = hint
            index_market = index_code.rsplit(".", 1)[-1]
            if stock_name is None or (market is not None and market == index_market):
                redirects.append(
                    f"index.code:{key} 是「{index_name}」，指数用 index_snapshot_get"
                )
                continue
            if market is None:
                ambiguities.append(
                    f"code.ambiguous:{key} 深市同码是「{stock_name}」，"
                    f"{index_name}是 {index_code}；本次返回的是个股行情"
                )
        query.append(part)
    if not query:
        return {
            "fact": None,
            "gap": "；".join(redirects + ambiguities),
            "evidence": "同码消歧（未请求个股行情）",
            "as_of": None,
        }
    try:
        data = await _request(
            "GET", "/api/v1/market/quotes", params={"codes": ",".join(query)}
        )
        fact = data.get("fact") or {}
        items = fact.get("items") or []
        as_of = _envelope_as_of(data)
        found = {
            _split_market_code(str(item.get("code") or item.get("symbol") or ""))[0]
            for item in items
            if isinstance(item, dict)
        }
        missing = [
            part for part in query if _split_market_code(part)[0] not in found
        ]
        gaps = list(ambiguities)
        if redirects:
            gaps.append("；".join(redirects))
        if missing:
            gaps.append(
                f"quote.missing:{','.join(missing)}｜下一步：核对代码（多只逗号分隔），"
                "不要当成停牌"
            )
        if not items:
            return {
                "fact": None,
                "gap": "；".join(gaps) or None,
                "evidence": "东财批量行情",
                "as_of": as_of,
            }
        return {
            "fact": {"items": items, "count": len(items), "as_of": as_of},
            "gap": "；".join(gaps) or None,
            "evidence": "东财批量行情",
            "as_of": as_of,
        }
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="个股快照；单只 `code`，多只 `codes`（逗号分隔）。"
    "返回 price/name/limit_up/limit_down；盘前昨收、盘中约 3 秒刷新、盘后收盘。"
    "**没有五档盘口**：买卖五档用 depth_get。"
    "多只时 fact.items[] + fact.count；取不到的代码在 gap 里列出，"
    "不要当成停牌。"
    "**这是个股行情，不是指数**：指数点位/开高低用 index_snapshot_get（撞码表也在那边）；"
    "板块资金流用 sector_flow_get。"
    "失败：quote.missing 表示源里没有该代码，核对代码或稍后重试。"
)
async def quote_get(
    code: Annotated[
        str | None,
        Field(description="单只 6 位股票代码，如 600000；多只用 codes"),
    ] = None,
    codes: Annotated[
        str | None,
        Field(description="多只代码，逗号分隔，如 600000,000001；单只仍用 code"),
    ] = None,
) -> dict[str, Any]:
    if code and codes:
        return {
            "fact": None,
            "gap": "[invalid_argument.conflicting_argument] code 与 codes 只能给一个"
            "｜下一步：单只用 code=600000，多只用 codes=600000,000001",
            "evidence": "MCP 参数校验（未发出上游请求）",
            "as_of": None,
        }
    if codes is not None:
        return await _quote_batch(codes)
    if not code:
        return _quote_argument_gap(
            "code 与 codes 都没给｜下一步：单只用 code=600000，多只用 codes=600000,000001"
        )
    key, market = _split_market_code(code)
    index_hint = _INDEX_CODE_DISAMBIGUATION.get(key)
    if index_hint is not None:
        stock_name, index_name, index_code = index_hint
        index_market = index_code.rsplit(".", 1)[-1]
        if stock_name is None:
            # 纯指数代码：上游只按个股查，查不到会静默变 quote.missing；任何写法都直接
            # 给 gap 指路（item 238）。
            return _index_code_gap(None, index_name, index_code)
        if market is not None and market == index_market:
            # sh000001 / 000001.SH：市场写的就是指数所在市场，要的是指数。若照旧查个股，
            # normalize_code 会把前缀剥成 000001 → 深市平安银行（item 263 回归）。
            return _index_code_gap(stock_name, index_name, index_code)
    ambiguity = None
    if index_hint is not None:
        stock_name, index_name, index_code = index_hint
        if market is None:
            ambiguity = (
                f"code.ambiguous:{key} 深市同码是「{stock_name}」，{index_name}是 {index_code}；"
                f"本次返回的是个股行情，{_INDEX_CODE_HINT}"
            )
        # market 已指定深市（sz000001）：无歧义，正常查个股，不加提示。
    # 有效代码走归一后的 key；非法写法原样上抛交给上游报错，与旧行为一致。
    query_code = key if key.isdigit() else code.strip()
    try:
        data = await _request("GET", "/api/v1/market/quotes", params={"codes": query_code})
        items = (data.get("fact") or {}).get("items") or []
        as_of = _envelope_as_of(data)
        if not items:
            return {
                "fact": None,
                "gap": "｜".join(
                    part
                    for part in (
                        ambiguity,
                        f"quote.missing:{query_code}｜下一步：核对代码，或稍后重试；不要当成停牌",
                    )
                    if part
                ),
                "evidence": "东财批量行情",
                "as_of": as_of,
            }
        return {
            "fact": items[0],
            "gap": ambiguity,
            "evidence": "东财批量行情",
            "as_of": as_of,
        }
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="个股五档盘口（买五/卖五价量）。何时用：看盘口厚度、封单/抛压、判断限价单"
    "能不能在当前买一/卖一成交；**quote_get 不返回盘口**，要五档就用这个。"
    "参数：code 必填（6 位个股代码）。"
    "返回：fact.code/bids[]/asks[]（各 5 档，每档 price 价格、qty 股数；"
    "bids 是买一→买五，asks 是卖一→卖五），ts 是盘口时点，source=tencent。"
    "空档返回空数组或 null（集合竞价前、停牌），**不是 0 元 0 手**。"
    "失败：gap=五档为空 表示停牌/集合竞价前或源暂时拿不到，不要当成没有卖盘。"
)
async def depth_get(
    code: Annotated[str, Field(description="6 位股票代码，如 600000")],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/market/depth/{code}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="按需读最近行情流（3 秒一拍的 tick+五档有界环形缓冲）：入口摘要不够时用它看"
    "更多标的、更长窗口或原始短窗。**摘要只是入口快照，不是查询上限**。"
    "何时用：唤醒摘要没列出你关心的票 / 摘要显示缺拍或陈旧 / 需要窗口涨速·量增·五档失衡·"
    "价差·seq 丢拍明细 / 想自己核对原始短窗。不知道看什么就先看 market 全局入口再挑票。"
    "参数：codes 逗号分隔 6 位代码（≤20 只，raw 时 ≤3 只）；scope=market（全市场入口，"
    "不传 codes 默认）/codes（默认给 codes 时）/agent（当前 agent 持仓+挂单+自选重点，"
    "受身份权限约束）；window_seconds 30–1800 默认 180，>300s 自动 1 分钟桶降采样；"
    "fields=`tick,book` 任意组合默认全给；raw=true 原始短窗（仅 ≤30s、≤10 点/只，"
    "与 sample_seconds 互斥）；sample_seconds 采样步长秒（≥3，不传自动 3s 短窗/60s 长窗）。"
    "返回：fact 含 source/as_of/trade_date/window_start/window_end/seq/新鲜度 + series[]"
    "（每只 code 的 points[] 与 features[]：price/change_pct/window_return/ret_30s/"
    "ret_60s/volume_delta/vwap_dev/book_imbalance/spread_bps）+ gaps[]（缺失/陈旧/丢拍/"
    "截断显式列出，不静默丢）+ view_version/feature_version。"
    "失败：参数越界或窗口溢出会返回 gap 并说明；缺数给 gap 不补 0。"
)
async def stream_read(
    codes: Annotated[
        str | None,
        Field(description="逗号分隔的 6 位股票代码，最多 20 只；raw 时最多 3 只"),
    ] = None,
    scope: Annotated[
        str | None,
        Field(description="market / codes / agent；不传时给 codes=按 codes，否则 market"),
    ] = None,
    window_seconds: Annotated[
        int,
        Field(description="回看窗口秒数 30–1800，默认 180；>300s 自动 1 分钟桶降采样"),
    ] = 180,
    fields: Annotated[
        str | None,
        Field(description="tick,book 任意组合，默认两者都给"),
    ] = None,
    raw: Annotated[
        bool,
        Field(description="原始短窗：仅 ≤30 秒、最多 3 只、≤10 点/只；与 sample_seconds 互斥"),
    ] = False,
    sample_seconds: Annotated[
        int | None,
        Field(description="采样步长秒（≥3）；不传时 raw=3s、长窗自动 60s"),
    ] = None,
) -> dict[str, Any]:
    if window_seconds < 30 or window_seconds > 1800:
        return _stream_argument_gap(
            "invalid_argument.window_out_of_range",
            f"window_seconds={window_seconds} 越界，允许 30–1800 秒",
            "缩短到 30–1800 秒；更早历史不在本流缓冲里",
        )
    if raw and sample_seconds is not None:
        return _stream_argument_gap(
            "invalid_argument.conflicting_argument",
            "raw=true 不能同时指定 sample_seconds",
            "去掉 sample_seconds，或改 raw=false 做降采样读取",
        )
    if raw and window_seconds > 30:
        return _stream_argument_gap(
            "invalid_argument.raw_window_too_large",
            f"raw=true 时 window_seconds 最多 30 秒（收到 {window_seconds}）",
            "缩短到 ≤30 秒，或改 raw=false 读降采样窗口",
        )
    if sample_seconds is not None and sample_seconds < 3:
        return _stream_argument_gap(
            "invalid_argument.bad_sample",
            f"sample_seconds={sample_seconds} 太小",
            "采样步长至少 3 秒（与采集节拍一致）",
        )
    if scope is not None and scope not in {"market", "codes", "agent"}:
        return _stream_argument_gap(
            "invalid_argument.bad_scope",
            f"scope={scope!r} 不受支持",
            "scope 取 market / codes / agent 之一",
        )
    requested = [part.strip() for part in (codes or "").split(",") if part.strip()]
    if len(requested) > 20:
        return _stream_argument_gap(
            "invalid_argument.too_many_codes",
            f"一次最多 20 只（收到 {len(requested)} 只）",
            "分批读取；看全市场概况改用 scope=market",
        )
    if raw and len(requested) > 3:
        return _stream_argument_gap(
            "invalid_argument.raw_codes_too_many",
            f"raw=true 一次最多 3 只（收到 {len(requested)} 只）",
            "减少到 ≤3 只，或改 raw=false 读聚合序列",
        )
    if fields is not None:
        tokens = [part.strip() for part in fields.split(",") if part.strip()]
        if not tokens or any(token not in {"tick", "book"} for token in tokens):
            return _stream_argument_gap(
                "invalid_argument.bad_fields",
                f"fields={fields!r} 含不支持项",
                "fields 只接受 tick,book 任意组合",
            )
    params: dict[str, Any] = {"window_seconds": window_seconds, "raw": raw}
    if codes is not None:
        params["codes"] = codes
    if scope is not None:
        params["scope"] = scope
    if fields is not None:
        params["fields"] = fields
    if sample_seconds is not None:
        params["sample_seconds"] = sample_seconds
    try:
        return await _request("GET", "/api/v1/market/stream", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="主动订阅行情流（M3 租约）：给指定标的登记/续期 3 秒行情流的服务端评估资格。"
    "何时用：想在 watch_create 条件里用行情流指标（ret_30s/ret_60s/window_return/volume_surge_ratio/"
    "book_imbalance/spread_bps），或想让 stream_read(scope=agent) 持续覆盖这些票；"
    "不订阅则流指标条件一律不命中（记 no_subscription gap），stream_read(codes=…) 仍可直接读。"
    "订阅本身**不会**每拍唤醒你，也不会下单：只有 watch 条件命中才走既有 market.watch_hit 唤醒。"
    "参数：codes 逗号分隔 6 位代码（单次最多 100 只；每 agent 活跃订阅上限默认 50、硬顶 100）；"
    "ttl_seconds 租约秒数（默认 300，范围 30–1800，到期自动失效；非交易时段可登记但状态 inactive_outside_trading）；"
    "fields=tick,book 可选；watch_item_id 可选（只服务这条 watch 条目的订阅）；"
    "signal_kinds 可选（逗号分隔信号种类，缺省全部；如 ret_30s_up,ret_30s_down,volume_surge…）。"
    "幂等：同 agent 同代码再次订阅=续期/更新（保留 subscription_id，不重复刷信号）。"
    "返回：fact.subscriptions[]（subscription_id/code/status/active/expires_at/ttl_seconds/fields/signal_kinds/watch_item_id）"
    "+ created/updated/count/active_count/limits/gaps[] + evidence/as_of。"
    "失败/边界：非法代码、TTL 越界、超配额、非交易时段都显式返回 gap 与下一步，不静默截断；"
    "租约表在服务端进程内，重启即失效（失效后重新订阅即可）。"
)
async def stream_subscribe(
    codes: Annotated[
        str, Field(description="逗号分隔的 6 位股票代码，单次最多 100 只")
    ],
    ttl_seconds: Annotated[
        int | None, Field(description="租约 TTL 秒数，默认 300，范围 30–1800")
    ] = None,
    fields: Annotated[
        str | None, Field(description="tick,book 任意组合，默认两者都给")
    ] = None,
    watch_item_id: Annotated[
        int | None, Field(description="可选：只服务这条 watch_item 的订阅")
    ] = None,
    signal_kinds: Annotated[
        str | None, Field(description="逗号分隔的信号种类，缺省全部")
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"codes": codes}
    if ttl_seconds is not None:
        body["ttl_seconds"] = ttl_seconds
    if fields is not None:
        body["fields"] = fields
    if watch_item_id is not None:
        body["watch_item_id"] = watch_item_id
    if signal_kinds is not None:
        body["signal_kinds"] = signal_kinds
    try:
        return await _request("POST", "/api/v1/market/stream/subscriptions", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="退订行情流（M3 租约清理）：释放指定标的的 3 秒行情流订阅资格。"
    "何时用：不再需要某只票的流指标/watch 条件评估、订阅快满配额、或想立刻停止流条件命中。"
    "参数：codes 逗号分隔 6 位代码；省略 codes=清空本 agent 的全部租约。只影响你自己的订阅。"
    "返回：fact.removed[]/not_found[]（显式列出没订过的代码，不静默）/remaining/count/gaps[] + evidence/as_of。"
    "失败：无租约表等返回 gap。退订后已有 watch 条目保留，但其流指标条件不再命中（记 no_subscription gap）。"
)
async def stream_unsubscribe(
    codes: Annotated[
        str | None,
        Field(description="逗号分隔的 6 位股票代码；省略=清空本 agent 全部租约"),
    ] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if codes is not None:
        params["codes"] = codes
    try:
        return await _request(
            "DELETE", "/api/v1/market/stream/subscriptions", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="外盘指数**日线/收盘级**行情：道指/纳指100/标普500/恒生/日经225/德国DAX/英国富时100。"
    "何时用：盘前看隔夜外盘方向、给情绪定调；**不要**拿外盘点位替代 A 股的两个 gate"
    "（竞价强度、A 股指数点位），也不要指望它给盘中实时点位——这是读库的日线，不是分时。"
    "参数：symbols 逗号分隔（`100.NDX` / `HSI` / `IXIC` / `道指` 都认），缺省返回核心一组。"
    "返回：fact.items[]（symbol/name/trade_date/close/pct_chg/prev_close/as_of/is_final/"
    "stale/synced_at/source）+ fact.summary 一句话摘要。"
    "**pct_chg 是 ratio：0.0203 = +2.03%，不要再乘 100**。"
    "is_final=false 表示该交易日还没收盘（值截至 as_of 的采集时刻）；stale=true 表示同步落后，"
    "别当当日行情用。失败：fact.gaps 说明哪个标的没同步过、什么时候同步，不是接口错误。"
)
async def overseas_get(
    symbols: Annotated[
        str | None,
        Field(description="逗号分隔，如 100.NDX,HSI,道指；缺省返回核心外盘一组"),
    ] = None,
) -> dict[str, Any]:
    try:
        data = await _request(
            "GET",
            "/api/v1/market/overseas",
            params={"symbols": symbols or DEFAULT_OVERSEAS},
        )
        fact = data.get("fact")
        if not isinstance(fact, dict):
            return data
        summary = _overseas_summary(fact.get("items") or [])
        if summary is None:
            return data
        return {**data, "fact": {**fact, "summary": summary}}
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="K 线（个股或指数）。period 只接受 1d/1w/1m（默认 1d，day/week/month 之类不认），"
    "count 默认 100、上限 2000（超出按 2000 截断）。"
    "**adjust 决定价格口径，默认 qfq（前复权）**：要原始不复权收盘价必须显式传 "
    "adjust=none（回测/算涨跌停用这个），hfq=后复权。"
    "code 收个股 6 位代码（600000）或指数 key（sh/sz/cyb/kc50/bj50/hs300…，也认 "
    "000001.SH 这种带市场的写法）；**裸 6 位数字一律按个股**，000001 是平安银行，"
    "上证指数要写 sh 或 000001.SH。指数 K 线不复权，adjust 对指数无效（按不复权返回）；"
    "外盘指数只有日线。返回 fact.code/period/adjust/count/bars[]"
    "（trade_date/time/open/high/low/close/volume/amount，价格已按 adjust 处理）；"
    "指数返回 fact.index/name/series/period/count/bars[]。响应里的 adjust 就是实际用的口径。"
    "空 bars 表示该周期无数据，换周期或减少 count，不要换代码硬试。"
    "板块（BK….）查成分股用 sector_members_get。"
)
async def kline_get(
    code: Annotated[
        str,
        Field(
            description="6 位股票代码（600000）或指数 key（sh/hs300/100.HSI）；"
            "裸 6 位数字按个股，指数写 sh 或 000001.SH"
        ),
    ],
    period: Annotated[
        str, Field(description="1d 日线 / 1w 周线 / 1m 月线，默认 1d")
    ] = "1d",
    count: Annotated[int, Field(description="最多几根，默认 100", ge=1, le=2000)] = 100,
    adjust: Annotated[
        str,
        Field(description="qfq 前复权（默认）/ hfq 后复权 / none 不复权原价；指数忽略此项"),
    ] = "qfq",
) -> dict[str, Any]:
    try:
        defn = _resolve_index(code)
        if defn is not None:
            return await _request(
                "GET",
                f"/api/v1/market/index/{defn.key}/kline",
                params={"period": period, "count": count},
            )
        return await _request(
            "GET",
            f"/api/v1/market/kline/{code}",
            params={"period": period, "count": count, "adjust": adjust},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="个股/指数分时（1 或 5 分钟 K 线）。个股只有 1 分钟当日（历史交易日读本地库 klt=5）；"
    "指数用 key（sh/sz/cyb/kc50/bj50/hs300…，也认 000001.SH）支持 granularity=5（约 21 个交易日）"
    "与 count（1..1000），5 分钟分时是看指数多日节奏的唯一入口。"
    "何时用：看单只股票/指数当天走势强弱（价格线 + 均价线 + 成交量）；多日 K 线用 kline_get，别混用。"
    "返回：个股 fact.code/trade_date/klt/bars[]（bar_time/open/high/low/close/volume/amount）"
    "/prev_close/source/bar_limit（单次上限 241 根，超了按时间截断，fact.truncated=true）；"
    "指数 fact.index/name/granularity/klt/trade_date/first_date/last_date/count/prev_close/bars[]。"
    "prev_close 为 null 表示取不到昨收（停牌 / 库内无日线），不要当 0 画基准线。"
    "横轴固定 9:30–11:30 + 13:00–15:00 共 241 个 1 分钟槽，没有 bar 的分钟是空档不是 0。"
    "分时只读上游、不落库：1 分钟仅最近一个交易日，5 分钟约 21 个交易日；更早日期指数分时会回 gap。"
    "失败：gap 说明该交易日无分时数据（非交易日 / 该股未采集 / 外盘只有日线），换日期或换工具，"
    "不要原样重试。gap=后端不可达 是后端重启窗口（本机开发），等几秒重试一次即可，不是数据缺失。"
)
async def minute_get(
    code: Annotated[
        str,
        Field(
            description="6 位股票代码（600000）或指数 key（sh/hs300/100.HSI）；"
            "裸 6 位数字按个股，指数写 sh 或 000001.SH"
        ),
    ],
    trade_date: Annotated[
        date | None,
        Field(description="交易日 YYYY-MM-DD；省略=今日（非交易日按最近交易日）"),
    ] = None,
    granularity: Annotated[
        int,
        Field(description="1 分钟（默认）/ 5 分钟；5 分钟仅指数支持", ge=1, le=5),
    ] = 1,
    count: Annotated[
        int | None,
        Field(
            description="指数分时最多几根，1..1000；省略=1 分钟 240 根 / 5 分钟 1000 根",
            ge=1,
            le=1000,
        ),
    ] = None,
) -> dict[str, Any]:
    try:
        if granularity not in (1, 5):
            raise ArenaError(
                "granularity 只接受 1（1 分钟）或 5（5 分钟）",
                code="invalid_argument.unsupported",
            )
        defn = _resolve_index(code)
        if defn is not None:
            params: dict[str, Any] = {"granularity": str(granularity)}
            if trade_date:
                params["trade_date"] = trade_date.isoformat()
            if count is not None:
                params["count"] = count
            return await _request(
                "GET", f"/api/v1/market/index/{defn.key}/minute", params=params
            )
        if granularity != 1 or count is not None:
            raise ArenaError(
                "个股分时只提供 1 分钟；5 分钟分时与 count 仅指数支持",
                code="invalid_argument.unsupported",
            )
        params = {"trade_date": trade_date.isoformat()} if trade_date else {}
        return await _request("GET", f"/api/v1/market/minute/{code}", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="个股涨速（分钟级斜率）：近 window_seconds 的价格变化率，本地用 1 分钟线算、不落库。"
    "何时用：判断某只票此刻是不是在加速拉升/跳水；看趋势形态用 minute_get，别拿涨速代替分时。"
    "参数：code 必填（6 位个股代码）；window_seconds 默认 60，范围 30–600。"
    "返回：fact.speed_pct（比例，0.0123 = +1.23%）、fact.speed_per_min_pct（归一到每分钟）、"
    "price/base_price、bar_time/base_bar_time；fact.window_seconds 是**实际跨度**，"
    "停牌/午休有缺口时大于请求值，按它读，不要假设刚好等于 window_seconds。"
    "失败：gap=speed.no_data 表示分钟线不够/取不到；gap=speed.window_short 表示窗口内没有更早的线；"
    "gap=speed.stale 表示最新线不是今天，fact 仍返回但只能当历史最后一段，别当现价。"
)
async def speed_get(
    code: Annotated[str, Field(description="6 位股票代码，如 600000")],
    window_seconds: Annotated[
        int, Field(description="回看窗口（秒），默认 60，范围 30–600", ge=30, le=600)
    ] = 60,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET",
            f"/api/v1/market/speed/{code}",
            params={"window_seconds": window_seconds},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块涨速：板块成分股涨跌幅均值（算术平均）在窗口内的变化，实时算、不落库。"
    "何时用：看板块是不是在加速走强/退潮，配合 sector_flow_get 看资金方向；"
    "个股涨速用 speed_get，别拿板块斜率代替个股。"
    "参数：code 必填，**板块代码 BKxxxx**（不是个股代码；只有名字时先用 "
    "sector_board_get(q=板块名) 查 board_code）；"
    "window_seconds 默认 120，范围 30–600。"
    "返回：fact.code/name/speed_pct（比例差，0.005 = +0.5 个百分点）、speed_per_min_pct、"
    "change_pct/base_change_pct、captured_at/base_captured_at、member_count；"
    "fact.window_seconds 是实际采样跨度（盘中每 2 分钟一拍，通常 120–240s）。"
    "失败：gap=sector_speed.empty 表示本地没有当日盘中快照；"
    "gap=sector_speed.stale 表示最近一拍已过期（非交易时段/采集停了）；"
    "gap=sector_speed.dynamic_members 表示动态板块（昨日连板/热股等）成分每日重算，本地算不了；"
    "gap=sector.not_found 表示板块代码不在本地 sector_meta。都不要当成涨速为 0。"
)
async def sector_speed_get(
    code: Annotated[str, Field(description="板块代码 BKxxxx，如 BK0475")],
    window_seconds: Annotated[
        int, Field(description="回看窗口（秒），默认 120，范围 30–600", ge=30, le=600)
    ] = 120,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET",
            f"/api/v1/market/sector-speed/{code}",
            params={"window_seconds": window_seconds},
        )
    except ArenaError as exc:
        return _gap(exc)


_POOL_ROUTES: dict[str, str] = {
    "zt": "/api/v1/market/limit-up-pool",
    "dt": "/api/v1/market/limit-down-pool",
    "broken": "/api/v1/market/broken-board-pool",
    "sprint": "/api/v1/market/sprint-pool",
}


@server.tool(
    description="涨停/跌停/炸板/强势四类池，用 kind 选池（一次只取一个池，参数与返回同形）。"
    "kind=zt 涨停池（当日涨停家数/最高板/连板梯队；15:05 前返回上一交易日最终版，盘中别当今日）；"
    "kind=dt 跌停池（亏钱效应与风险扩散，含连续跌停天数）；"
    "kind=broken 炸板池（当日涨停后打开过，判断封板质量、看谁在出货）；"
    "kind=sprint 强势股池（东财涨幅榜前 300 的非涨停股，找情绪票、看资金外溢，**只支持当日**）。"
    "参数：kind 必填（zt|dt|broken|sprint）；trade_date 省略=最近交易日（**sprint 不认 trade_date**，"
    "上游只给当日，历史日拿不到是限制不是 bug）；page 默认 1；page_size 默认 200（=上限，"
    "覆盖单日常态全量），超过 200 只才需翻页。"
    "返回：fact.date/count/items[]（code/name 等，以库为准；stocks 是同页别名）+ pagination；"
    "count 是当日池总家数（=pagination.total），本页条数看 len(items) 而不是 count；"
    "fact.truncated=true 表示本页不是全部（按 pagination.page/total_pages 翻页），"
    "fact.page_note 给「本页几条/共几条」的可读提示。"
    "失败：gap 表示当日池还没生成/上游未返回（15:05 后再取；dt 为空也可能当日无跌停，**别当 0 家**）。"
)
async def pool_get(
    kind: Annotated[
        Literal["zt", "dt", "broken", "sprint"],
        Field(description="zt 涨停 / dt 跌停 / broken 炸板 / sprint 强势股"),
    ],
    trade_date: TradeDate = None,
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    page_size: Annotated[
        int, Field(description="每页几条，默认 200（上限）", ge=1, le=200)
    ] = 200,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": page, "page_size": page_size}
    if trade_date and kind != "sprint":
        params["trade_date"] = trade_date.isoformat()
    try:
        return await _request("GET", _POOL_ROUTES[kind], params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="龙虎榜，view 选看哪个切面：view=board（默认）看当日榜单（每只上榜股的买卖额与上榜原因）；"
    "view=seats 看席位明细（每只股的买入/卖出营业部与金额，谁买谁卖——验证游资是否真进场）；"
    "view=profiles 看营业部/游资别名画像（是谁、评级、胜率、打法标签、活跃窗口——判断这个席位靠不靠谱）；"
    "view=dates 看有龙虎榜数据的历史交易日（用来选 trade_date，新→旧）。"
    "参数：trade_date 交易日（`date` 也接受，是历史别名），省略取最近交易日（view=dates 忽略、"
    "view=profiles 不接受）；"
    "view=seats 时 code 可选，给 6 位代码只看这一只；view=profiles 时 alias_type 可选"
    "（按别名类型过滤，如 游资/机构）；view=profiles / view=dates 支持 page/page_size 分页"
    "（默认一次取全 200 条，page_size 上限 200）。"
    "时点：盘后当晚才陆续发布（通常 19:20 后才稳定），没落库前别据此下结论；is_final=false 是盘中快照。"
    "返回：view=board → fact.trade_date/count/items[]（code/name/reason/buy_amount/sell_amount/"
    "net_amount；rows 是同页别名）+ pagination；view=seats → fact.stocks[]（code/name/net_buy/"
    "buy_amt/sell_amt/reason/seats_buy[]/seats_sell[]），每个席位带 alias（游资名号）、"
    "grade（S/A/B/观察池，无画像为 null）、tags（打法标签，如 打板/高胜率；无画像为 []），"
    "另带机构/北向/活跃/普通净额与买一卖一 top_buy/top_sell（前五席位口径：无对应席位为 null、"
    "不是 0；普通含活跃、四列不可相加；严重异常波动榜的投资者分类伪席位不参与，这类记录的净额与"
    "买一/卖一可能全为 null，seats_buy[]/seats_sell[] 也已预先剔除分类行（P14）、无需再自行过滤）；"
    "view=profiles → fact.count/profiles[]（alias/alias_type/style/description/seat_count/window_days/"
    "n_buy/n_sell/n_days/n_codes/buy_sum/sell_sum/net_sum/ret1_mean/ret3_mean/win1/lianban_hit/"
    "activity_rank/score/grade/tags[]/top_seats[]/top_codes[]/last_active；金额是字符串，"
    "ret1_mean/win1 等是 ratio）；view=dates → fact.count/dates[]（trade_date/net_amt/inst_net_amt/"
    "lhb_count/capital_state）。"
    "分页信封：count 是当日上榜总家数（=pagination.total，profiles/dates 是总条数）；"
    "board 不带分页参数，按 REST 默认取前 200 条（MAX_PAGE_SIZE）；count>200 时 truncated=true。"
    "失败：空 items 且 count=0 表示该日无榜单（非交易日或未发布），换个日期；"
    "view=seats 给了 code 但该股当日没上榜 → gap 说明；profiles/dates 为空 → gap="
    "本地库还没有龙虎榜历史，先回补数据，不是 0 条。"
)
async def dragon_tiger_get(
    trade_date: TradeDate = None,
    view: Annotated[
        Literal["board", "seats", "profiles", "dates"],
        Field(description="board 榜单（默认）/ seats 席位明细 / profiles 营业部画像 / dates 历史日期"),
    ] = "board",
    code: Annotated[
        str | None,
        Field(description="view=seats 时可选，6 位股票代码只看这一只；省略=全榜", pattern=r"^\d{6}$"),
    ] = None,
    alias_type: Annotated[
        str | None, Field(description="view=profiles 时可选，按别名类型过滤（如 游资 / 机构）")
    ] = None,
    page: Annotated[int, Field(description="profiles/dates 页码，默认 1", ge=1)] = 1,
    page_size: Annotated[
        int | None, Field(description="profiles/dates 每页几条，默认取全（200）", ge=1, le=200)
    ] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if code and view != "seats":
        return {
            "fact": None,
            "gap": "code 只在 view=seats 时生效｜下一步：看全榜去掉 code，或改 view=seats",
            "evidence": "MCP 参数校验",
            "as_of": None,
        }
    if alias_type and view != "profiles":
        return {
            "fact": None,
            "gap": "alias_type 只在 view=profiles 时生效｜下一步：去掉 alias_type，或改 view=profiles",
            "evidence": "MCP 参数校验",
            "as_of": None,
        }
    if trade_date and view == "profiles":
        return {
            "fact": None,
            "gap": "view=profiles 是按窗口汇总的画像，不接受 trade_date｜下一步：去掉 trade_date 看全窗口",
            "evidence": "MCP 参数校验",
            "as_of": None,
        }
    if trade_date and view != "dates":
        params["trade_date"] = trade_date.isoformat()
    if view == "board":
        try:
            return await _request("GET", "/api/v1/market/dragon-tiger", params=params)
        except ArenaError as exc:
            return _gap(exc)
    if view == "profiles" or view == "dates":
        params["page"] = page
        if page_size is not None:
            params["page_size"] = page_size
        if view == "profiles" and alias_type:
            params["alias_type"] = alias_type
        path = (
            "/api/v1/market/lhb/profiles"
            if view == "profiles"
            else "/api/v1/market/lhb/dates"
        )
        try:
            return await _request("GET", path, params=params)
        except ArenaError as exc:
            return _gap(exc)
    try:
        data = await _request("GET", "/api/v1/market/lhb/detail", params=params)
    except ArenaError as exc:
        return _gap(exc)
    if code is None:
        return data
    fact = data.get("fact") or {}
    stocks = [item for item in (fact.get("stocks") or []) if str(item.get("code")) == code]
    if not stocks:
        return {
            "fact": None,
            "gap": f"该交易日龙虎榜没有 {code}｜下一步：去掉 code 看全榜，或换交易日",
            "evidence": data.get("evidence") or "龙虎榜明细（lhb_detail）",
            "as_of": data.get("as_of"),
        }
    return {**data, "fact": {**fact, "stocks": stocks, "count": len(stocks)}}


@server.tool(
    description="交易日历：查某一天是不是交易日，或看一段日期的开市/休市安排（含节日名）。"
    "何时用：算「下一交易日」「现在算不算节前最后一天」「持仓过不过周末」、盘前确认今天开不开市；"
    "不要从别的工具返回的 meta.effective.trade_date 反推，也不要按「减一天」猜。"
    "参数：trade_date（`date` 也是别名）查单日，可以是未来日期；start/end 查区间（含两端，最多 62 天）；"
    "都不传=今天。trade_date 与 start/end 不能同时传。"
    "返回：fact.today/start/end/span_days/trading_day_count/days[]"
    "（date/weekday/weekday_label/is_trading_day/estimated/holiday）+ previous_trading_day + "
    "next_trading_day；查单日时另有顶层 date/is_trading_day/holiday/estimated。"
    "口径：工作日排除 holidays.json 休市日，周末休市；2027 起休市表是预估的，"
    "days[].estimated=true 或 gap=trading_calendar.estimated 表示「是否开市」只是估算，不是权威。"
    "失败：end 早于 start、区间超过 62 天、trade_date 与 start/end 同时传 → [invalid_argument] 的 gap，"
    "调整参数重试。"
)
async def calendar_get(
    trade_date: CalendarDate = None,
    start: Annotated[
        date | None, Field(description="区间起（含），YYYY-MM-DD；与 end 搭配，最多 62 天")
    ] = None,
    end: Annotated[date | None, Field(description="区间止（含），YYYY-MM-DD")] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if trade_date:
        params["trade_date"] = trade_date.isoformat()
    if start:
        params["start"] = start.isoformat()
    if end:
        params["end"] = end.isoformat()
    try:
        return await _request("GET", "/api/v1/market/calendar", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块资金流：主力/超大单净流入排行。"
    "何时用：判断资金在行业间怎么流；个股价格看 quote_get，两者不要混用。"
    "参数：kind=industry（默认，行业板块）/ concept（概念板块）——**想要概念必须显式传**，"
    "不传就是行业。**选股/找主线优先传 concept**（行业只是归类，同一条新闻会让多个行业同时净流入）；"
    "默认值仍是 industry。口径：行业与概念会重叠，同一条新闻可能让多个板块同时净流入。"
    "page 默认 1；page_size 默认 200（上限），板块总数可能超过 200，要看全按 total/truncated 翻页。"
    "数据来源按时刻切换（fact.source）：盘中 09:30–15:00 是**本地聚合**（每 5 分钟把全市场个股 "
    "main_net/成交额按 sector_member 求和，source=local，比上游日频新）；收盘后是上游 "
    "sector_flow_daily（15:40 落库，source=upstream）。行内 source 逐行标：算不出来的板块"
    "（sw1/sw2 无成分、昨日连板/东方财富热股这类动态板块、成分股资金流缺）保留上游值并给 "
    "level.flow_derived=false + level.local_gap 说明原因，**不要把这些行当本地实时值**。"
    "返回：fact.kind/trade_date/count/items[]（name/change_pct/net_inflow/amount/net_flow_ratio；"
    "sectors 是同页别名）+ notes[] + pagination。trade_date 是资金流实际所在交易日，"
    "stale=true 表示不是今天。盘中另有 fact.local（as_of/覆盖只数与板块数/stale_codes/"
    "failed_batches）；收盘后另有 fact.reconcile（本地 vs 上游当日对拍：compared/mismatched/"
    "max_rel_diff/clean_ratio + 最近 5 天 history），reconcile.mismatched>0 时说明本地口径"
    "在这几个板块上与上游不一致，以 upstream 值为准。"
    "分页信封：count 是板块总数（=pagination.total），本页条数看 len(items)；"
    "fact.truncated=true 表示本页不是全部（按 pagination.page/total_pages 翻页），"
    "fact.page_note 给可读提示。"
    "失败：空 items 表示源未更新，盘中稍后再取。"
)
async def sector_flow_get(
    kind: Annotated[
        str, Field(description="industry 行业（默认）/ concept 概念")
    ] = "industry",
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    page_size: Annotated[
        int, Field(description="每页几条，默认 200（上限）", ge=1, le=200)
    ] = 200,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET",
            "/api/v1/market/sector-flow",
            params={"kind": kind, "page": page, "page_size": page_size},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="快讯：最近落库的新闻，按发布先后。"
    "来源：财联社（A股+题材）/ 华尔街见闻（海外宏观）/ 同花顺（国内公司）三源并发采集，"
    "同一条被多源报到时只展示一条（主源 cls>wscn>ths，库里原始记录仍保留）。"
    "参数：limit 是每页条数（默认 20、上限 100）；page 从 1 开始，可翻页；"
    "q 是关键词（标题/正文/题材命中任一即可），用来主动查某个题材或个股的消息面，"
    "不传则按时间倒序翻全部。"
    "返回：fact.count/items[]（title/published_at/source/url/severity；news 是同页别名）"
    "+ pagination。url 是原文链接，拿不到时为 null（不要当失败）；"
    "severity 是平台分级（0=P0 重大/已实时推过、1=P1、2=P2 普通），"
    "分级只决定提醒强度不代表对错，重大判断仍要看原文。"
    "分页信封：count 是去重后的总条数（=pagination.total），本页条数是 len(items) 而不是 count；"
    "fact.truncated=true 表示还有更早的资讯没在本页（按 total_pages 翻页），"
    "fact.complete=true 表示本页就是全部；fact.page_note 给可读提示。"
    "fact.scan_truncated=true 表示库大到顶到本地扫描上限（6 万条），此时 total 只是下界。"
    "失败：空列表表示采集还没写入或 q 没命中，不是没有新闻；换个关键词或稍后再取。"
)
async def news_get(
    limit: Annotated[int, Field(description="每页几条，默认 20", ge=1, le=100)] = 20,
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    q: Annotated[
        str | None,
        Field(description="关键词，标题/正文/题材命中任一即可，如「半导体」「停牌」"),
    ] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit, "page": page}
    if q:
        params["q"] = q
    try:
        return await _request("GET", "/api/v1/market/news", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="市场情绪周期：涨停/跌停/炸板家数、连板高度、封板率、赚钱效应与天气卡。"
    "何时用：每天开盘前定调（强/中性/弱），决定今天打不打、打多重。"
    "参数：trade_date 省略=最近交易日；涨停池 15:05 后才最终，盘中拿到的是快照。"
    "返回：fact.trade_date/zt_count/zb_count/dt_count/max_board/sentiment/zb_rate/"
    "promote_rate/premium_avg/ladder[]/metrics/weather[]/warnings[]。"
    "失败：gap 表示当日涨停池还没生成，15:05 后再取；warnings 里的空池提醒不要当 0。"
)
async def emotion_get(trade_date: TradeDate = None) -> dict[str, Any]:
    params = {"trade_date": trade_date.isoformat()} if trade_date else {}
    try:
        return await _request("GET", "/api/v1/market/emotion", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="连板天梯：按连板数分组的涨停股，看高度与梯队断档。"
    "与 pool_get(kind=zt) 分工：那个是平铺池（含封单/换手），这个按板数分层。"
    "参数：trade_date 省略=最近交易日；is_final=false 表示盘中快照。"
    "返回：fact.trade_date/is_final/count/max_days/ladder[]（days/label/count/stocks[]）。"
    "失败：gap 表示该日没有涨停数据（非交易日或未采集）。"
)
async def limit_up_ladder_get(trade_date: TradeDate = None) -> dict[str, Any]:
    params = {"trade_date": trade_date.isoformat()} if trade_date else {}
    try:
        return await _request("GET", "/api/v1/market/limit-up-ladder", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="盘中市场温度与情绪概览（只读）：赚钱效应、封板质量、板块联动、成交额变化，"
    "并折成 0–100 温度分与规则化阶段标签（冰点/修复/发酵/分歧/高潮/退潮；只描述与检索，不是交易指令、"
    "不自动下单）。与 emotion_get 分工：那个给单日情绪原始指标，这个把情绪 + 封单 + 板块 + 成交额"
    "合成一份带缺口/新鲜度的盘中快照。"
    "何时用：盘中被唤醒或盯盘前先看全局冷热与赚钱效应，再决定要不要细看个股（stock_temperature_get）"
    "或板块（sector_temperature_get）。"
    "参数：无。"
    "返回：fact.status（ok/partial/stale/not_available）/temperature{score, stage, stage_reason, "
    "coverage, components}/money_effect{zt_count, zb_count, dt_count, max_board, promote_rate, "
    "premium_avg, zb_rate, ladder}/seal_quality{seal_ratio_avg, seal_to_amount_avg, opened_ratio, "
    "first_seal_median, snapshot}/sector_linkage{strongest, hottest, zt_board_count, diffusion_ratio}"
    "/turnover{amount, amount_change_ratio}/summary（≤800 字中文摘要）/gaps[]。"
    "失败：不报错；某分项没数据时 status=partial 或 not_available 且 gaps 写明原因，缺项不补 0。"
)
async def market_temperature_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/market/market-temperature")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="个股盘中微观结构快照（只读）：VWAP 偏离、30s/60s 动量、量比（60s/5m）、量增、"
    "价量背离、五档失衡/委比、涨停封单 60s 变化、窗口高低回撤；可附带相对强度。"
    "何时用：自选/持仓/异动票要判断「价格相对分时均价贵不贵、量能有没有放大、盘口哪边压着、"
    "封单在加还是在撤」时一次看全，不用逐帧读原始 tick。"
    "参数：code 必填；window_seconds 默认 180（30–900，样本窗相对最后一拍）；"
    "include_points 默认 true（最多 40 个等距采样点）；include_relative_strength 默认 true（附 RS/分位/位次）。"
    "返回：fact.status（ok/stale/not_available）/microstructure{price, change_pct, ret_30s, ret_60s, "
    "vwap, vwap_deviation, volume_ratio_60s, volume_ratio_5m, volume_surge, price_volume{state, divergent}, "
    "book{spread_bps, imbalance_top5, imbalance_top1}, at_limit_up, seal{seal_volume, seal_change_60s, broken}, "
    "points[], gaps[]}/source{ticks, books, ring_enabled}/summary。"
    "时点：优先读进程内 3s 行情流 ring（若开启），否则回退本地 quote_tick/quote_book（30s 快照）；"
    "as_of 为最后一笔样本时刻。"
    "失败：不报错；窗口内无样本时 status=not_available 且 gaps 含 microstructure.no_samples。"
)
async def stock_temperature_get(
    code: Annotated[str, Field(description="股票代码（6 位，如 600000；可带 sh/sz 前缀）")],
    window_seconds: Annotated[
        int, Field(description="样本窗（秒），默认 180，范围 30–900", ge=30, le=900)
    ] = 180,
    include_points: Annotated[
        bool, Field(description="是否返回采样 points（最多 40 点），默认 true")
    ] = True,
    include_relative_strength: Annotated[
        bool, Field(description="是否附带相对强度（RS/分位/位次），默认 true")
    ] = True,
) -> dict[str, Any]:
    params = {
        "window_seconds": window_seconds,
        "include_points": "true" if include_points else "false",
        "include_relative_strength": "true" if include_relative_strength else "false",
    }
    try:
        return await _request(
            "GET", f"/api/v1/market/market-temperature/stock/{code}", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块盘中温度快照（只读）：板块涨跌幅/主力净额/成交额占比与同 kind 名次、"
    "成分涨停家数与连板龙头/跟随梯队、相对同 kind 均值强弱。"
    "何时用：判断某个板块是整体走强还是个别票孤军、谁在领涨、跟风多不多；"
    "先用 sector_board_get 找板块代码，再用这个看联动与涨停结构。"
    "参数：code 必填（板块代码，如 BK0475）；kind 可选 industry/concept，给了就校验与本地板块类型一致。"
    "返回：fact.status/sector_temperature{strength{change_pct, main_net, rank, up_count, down_count}, "
    "breadth{limit_up_count, member_count, zt_ratio}, relative{vs_kind_mean_change_pct, peer_ratio}, "
    "leader{name, board_count}, followers{count, top}, stale, gaps}/summary。"
    "失败：gap=sector_temperature.unknown_sector 表示本地板块表无此代码；板块榜暂缺时 status=not_available。"
)
async def sector_temperature_get(
    code: Annotated[str, Field(description="板块代码（如 BK0475）")],
    kind: Annotated[
        str | None, Field(description="可选校验：industry / concept，与本地板块类型不一致会 422")
    ] = None,
) -> dict[str, Any]:
    kwargs = {"params": {"kind": kind}} if kind else {}
    try:
        return await _request("GET", f"/api/v1/market/market-temperature/sector/{code}", **kwargs)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="集合竞价：按竞价额倒序（09:25 定盘）看全市场，或给 code 查单票。"
    "何时用：9:25 后看谁被抢跑、谁低开；看某只票自己的竞价（竞价价/量/额、竞价涨跌幅、是否竞价涨停）。"
    "参数：trade_date 省略=最近交易日；**code 给了就只返回该票一条**（命中 fact.rows 一条，"
    "没数据 gap=auction.empty:<code>，不是报错）；不给 code 时 limit 是每页条数（默认 50、上限 200，"
    "旧语义）、page 从 1 开始翻页、page_size 与 limit 二选一。"
    "时点：**09:25–09:31 是采集窗口**；09:25 之后查到的竞价价 `auction_price` 就是当日开盘价"
    "（单票返回另有 `open_price` 别名），看开盘价和竞价量额用这个；**不要当实时价**，"
    "盘中现价用 quote_get。窗口外读的是当日已落库的 auction_daily（09:25 那一次竞价结果），"
    "不会去抓 09:30 之后的连续竞价价，所以数不会随盘中变化。"
    "返回：fact.rows[]（code/name/竞价额/竞价涨跌幅等；items 是同页别名）+ pagination。"
    "分页信封：count 是当日有竞价数据的股票总数（=pagination.total，真库约 5500），"
    "本页条数看 len(items)；truncated=true 表示还有没展示的（按 total_pages 翻页），"
    "complete=true 表示当日全量都在本页。当日没有数据时走 gap（不是截断）。"
    "失败：gap 说明该日竞价还没采集/该票当日无竞价记录。"
)
async def auction_get(
    trade_date: TradeDate = None,
    limit: Annotated[int, Field(description="每页条数，默认 50，上限 200", ge=1, le=200)] = 50,
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    page_size: Annotated[
        int | None, Field(description="每页几条（给了就覆盖 limit）", ge=1, le=200)
    ] = None,
    code: Annotated[
        str | None, Field(description="单票 6 位代码；给了就只查该票，忽略分页")
    ] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit, "page": page}
    if page_size:
        params["page_size"] = page_size
    if trade_date:
        params["trade_date"] = trade_date.isoformat()
    if code:
        params["code"] = code
    try:
        return await _request("GET", "/api/v1/market/auction", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="个股竞价过程（09:15–09:25 逐帧虚拟匹配）：给 code 一次拿到该票的帧序列 + 摘要。"
    "何时用：owner 问「600000 今天竞价过程/竞价怎么走的」，直接 auction_process_get(code=\"600000\")；"
    "定盘快照（开盘价/竞价量额）用 auction_get，这个看过程——09:20 前后价格跳变、量堆叠、是否摸过涨停。"
    "参数：code 必填；trade_date 省略=今天（非交易日回最近交易日）；"
    "start_time/end_time 默认 09:15/09:25（HH:MM 或 HH:MM:SS）；limit 默认 200、上限 600。"
    "返回：fact.code/name/trade_date/frame_count/expected_frames/"
    "frames[]（t 为北京时间 HH:MM:SS，含虚拟匹配价/量/额、未匹配量/方向、买卖一档、昨收、涨跌幅）/"
    "summary（first_price/last_price/high/low/jump_at_0920{before,after,delta_pct}/"
    "peak_volume/touched_limit_up）。"
    "说明：unmatched_volume/unmatched_side/match_amount 源端不提供，恒为 null（不估算）；"
    "采集自 2026-12-23 起，保留期 AUCTION_FRAME_RETENTION_DAYS（当前 90 自然日），更早日无帧。"
    "失败/缺口：gap 说明该日该票无帧（auction_process.empty:<code>）、缺 X 帧、"
    "limit 截断，或未匹配量源端不可得（字段为 null，不估算）。"
)
async def auction_process_get(
    code: Annotated[str, Field(description="单票 6 位代码，必填")],
    trade_date: TradeDate = None,
    start_time: Annotated[
        str | None, Field(description="起始时刻 HH:MM，默认 09:15")
    ] = None,
    end_time: Annotated[str | None, Field(description="结束时刻 HH:MM，默认 09:25")] = None,
    limit: Annotated[
        int, Field(description="帧数上限，默认 200，上限 600", ge=1, le=600)
    ] = 200,
) -> dict[str, Any]:
    params: dict[str, Any] = {"code": code, "limit": limit}
    if trade_date:
        params["trade_date"] = trade_date.isoformat()
    if start_time:
        params["start_time"] = start_time
    if end_time:
        params["end_time"] = end_time
    try:
        return await _request("GET", "/api/v1/market/auction/process", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块水位：今日成交额占比、横截面名次（rankPct，同 kind 板块内 1=最高）、拥挤度。"
    "何时用：判断板块热度在横截面上靠前还是靠后、钱是不是在往这里集中。"
    "读法：rankPct 是**当日 share 的横截面名次**（同 kind 板块内 1=最高），必须配合涨跌幅——"
    "名次靠前+上涨是主线，名次靠前+下跌是退潮。"
    "参数：kind=industry/concept（默认 industry）；**选股/找主线优先 kind=concept**（行业只是归类）；"
    "limit 默认 8、上限 60。"
    "返回：fact.kind/boards[]（name/amount_share/rank_pct/change_pct/crowd 等，以库为准）。"
    "先看 fact.source：local=盘中实时（data_source=sector_flow_tick，每 2 分钟一拍全市场快照聚合，"
    "as_of 是那一拍时点，只能当「截至此刻」，收盘前还会变），sector_daily=收盘 15:25 定格（当天的定论）。"
    "盘中 crowd_gap/falling[] 里带 gap 的板块是没算出来的原因（历史不足/动态板块/无成交额），不是 0。"
    "失败：gap 表示本地板块日表还没积累够数据（需要历史），不是接口错误。"
)
async def sector_water_get(
    kind: Annotated[str, Field(description="industry（行业）或 concept（概念），默认 industry")] = "industry",
    limit: Annotated[int, Field(description="返回前几个板块，默认 8，上限 60", ge=1, le=60)] = 8,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET", "/api/v1/market/sector-water", params={"kind": kind, "limit": limit}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="标的入口，二选一：给 q 把名称/拼音/代码片段消歧成代码（返回带 resolved）；"
    "给 code 看个股一屏详情（行情 + 换手/量比/PE/PB/流通市值/主力净流入/行业 + 概念板块 + "
    "涨停身份 + 龙虎榜身份 + 涨停原因）。两个都不给报错，两个都给以 code 为准。"
    "何时用：拿到的是名字而不是 6 位代码，且下一步要调 quote_get/kline_get/order_place 之前用 q；"
    "决定要不要做这只票之前用 code 一次看全（省掉 quote/kline/龙虎榜来回拼），只要盘中价格用 quote_get。"
    "参数：code 6 位股票代码（指数代码请用 index_snapshot_get）；q=名称/拼音/首字母/代码片段"
    "（**参数名是 q**，传 name/keyword 会被拒）；limit 是 q 的候选上限（默认 5、上限 20）。"
    "返回：给 code → fact.quote/extras/traits（board/is_st/industry）/concepts/concept_count/"
    "limit_up/lhb/zt_reason/notes[]；"
    "concepts[] 是全部概念板块归属 {board_code,board_name,kind=concept,dynamic}，按非动态、热度、名称排；"
    "**非涨停股也有概念归属**，别只在涨停股上看它；dynamic=true 表示昨日涨停/连板这类每天重算的"
    "动态板块，不是稳定题材；concept_count 与 concepts 长度一致，无归属时是空列表 0 而不是 null；"
    "行业仍看 traits.industry，不要把 concepts 当行业；"
    "extras=null 表示东财 ulist 没给附加字段（notes 写明原因），不是没有这只股票；"
    "limit_up/lhb/zt_reason=null 表示当日不在该榜（notes 说明），**别当成 0**。"
    "给 q → fact.query/count/exact/ambiguous/resolved/candidates[]（code/name/exchange=SH|SZ|BJ/board/"
    "is_st/price/change_pct）；exact=true 表示精确命中名字或代码；ambiguous=true 表示命中多个且没有精确命中，"
    "**此时 resolved 为 null，要自己按板块/涨幅确认，不要拿 candidates[0] 当答案**。"
    "失败：gap=行情拿不到（代码写错/停牌/源不可用），按 gap 里的下一步做，不要当 0 价重试；"
    "给 q 时 gap 表示本地证券表没有匹配（换全称或拼音首字母再试，别用同一个说法重试）。"
)
async def stock_get(
    code: Annotated[
        str | None,
        Field(description="6 位股票代码，如 600000；指数代码请用 index_snapshot_get"),
    ] = None,
    q: Annotated[
        str | None, Field(description="名称 / 拼音 / 首字母 / 代码片段，如 东晶电子、yhdz、0021")
    ] = None,
    limit: Annotated[int, Field(description="q 解析最多返回几个候选，默认 5，上限 20", ge=1, le=20)] = 5,
) -> dict[str, Any]:
    try:
        if code:
            return await _request("GET", f"/api/v1/market/stock/{code}/profile")
        if q:
            return await _request("GET", "/api/v1/market/resolve", params={"q": q, "limit": limit})
        return {
            "fact": None,
            "gap": "需要 code 或 q 二选一｜下一步：给 code 看个股详情，或给 q 先解析代码",
            "evidence": "stock_get 入参校验",
            "as_of": None,
        }
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="相对强度 RS：个股相对大盘/所属行业的超额收益，或不传 code 看全市场/板块 RS 榜单。"
    "何时用：判断一只票是「本身强」还是只是跟涨——RS=个股窗口收益−基准收益（百分点差），正数=跑赢；"
    "找持续走强的票用榜单（不传 code）；只看当日涨跌用 ranking_get，别把 RS 当涨跌幅。"
    "参数：code 6 位个股代码（省略=榜单，给了=单票）；window=交易日数 1–250，默认 20；"
    "benchmark=hs300（默认）/sh/sz/cyb/kc50/bj50/sector（所属行业成分等权）；"
    "sector=BKxxxx 指定板块基准（个股必须属于该板块，否则 422）；"
    "榜单另支持 direction=desc（强→弱，默认）/asc、page、page_size（默认 50，上限 200）。"
    "返回：单票 fact 含 rs/rs_percentile（0–1）/rank/population/stock_return/benchmark_return/"
    "benchmark_label/sector_code/sector_name/stale/realtime；榜单 fact.items[] 同结构 + "
    "valid_count/missing_count/universe_count + pagination。"
    "**rs 与两个 return 都是 ratio（0.05=+5 个百分点）**；stale=true 表示停牌股按自己最后交易日算，"
    "此时 rank/rs_percentile 为 null；realtime=true 表示**连续竞价内用实时价替换收盘价**"
    "（响应 as_of=报价时点），盘后/停牌回退日线（realtime=false，即「截至收盘」）；"
    "rs=null 是窗口内日线不足或无行业归属，不是 0。"
    "失败：gap=relative_strength.insufficient_history 表示本地交易日历不足该窗口，换小 window；"
    "gap=relative_strength.no_data 表示该股无日线；gap=relative_strength.empty 表示该口径没有可比样本。"
)
async def relative_strength_get(
    code: Annotated[
        str | None, Field(description="6 位股票代码，如 600519；省略=返回 RS 榜单")
    ] = None,
    window: Annotated[
        int, Field(description="窗口交易日数，默认 20，范围 1–250", ge=1, le=250)
    ] = 20,
    benchmark: Annotated[
        str,
        Field(description="hs300（默认）/sh/sz/cyb/kc50/bj50/sector（所属行业成分等权）"),
    ] = "hs300",
    sector: Annotated[
        str | None,
        Field(description="指定板块代码 BKxxxx 作基准（如 BK0475）；给了它个股必须属于该板块"),
    ] = None,
    direction: Annotated[
        str, Field(description="榜单排序：desc 强→弱（默认）/ asc 弱→强")
    ] = "desc",
    page: Annotated[int, Field(description="榜单页码，默认 1", ge=1)] = 1,
    page_size: Annotated[
        int, Field(description="榜单每页条数，默认 50，上限 200", ge=1, le=200)
    ] = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {"window": window, "benchmark": benchmark}
    if sector:
        params["sector"] = sector
    try:
        if code:
            return await _request(
                "GET", f"/api/v1/market/relative-strength/{code}", params=params
            )
        return await _request(
            "GET",
            "/api/v1/market/relative-strength-ranking",
            params={
                **params,
                "direction": direction,
                "page": page,
                "page_size": page_size,
            },
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="全市场排行：按涨跌幅/成交额/换手率排全部 A 股，找最强、最活跃、最弱。"
    "何时用：先缩小范围再逐只看——涨停池/强势池看情绪，排行看全市场（含没涨停的）。"
    "参数：sort=change_pct（默认）/volume/amount/turnover_rate；direction=desc（默认）/asc；"
    "page 默认 1；page_size 默认 20、上限 200。"
    "返回：fact.items[]（code/name/price/change_pct/turnover_rate/amount 等）+ fact.total + "
    "pagination（count/total 是总数，本页条数看 len(items)）。**change_pct 是 ratio（0.05=+5%）**。"
    "失败：空 items 表示没有可排的数据（非交易日/上游未更新），换个参数或稍后再取，不要原样重试。"
)
async def ranking_get(
    sort: Annotated[
        str, Field(description="change_pct 涨跌幅（默认）/ volume 成交量 / amount 成交额 / turnover_rate 换手率")
    ] = "change_pct",
    direction: Annotated[str, Field(description="desc 从高到低（默认）/ asc 从低到高")] = "desc",
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    page_size: Annotated[int, Field(description="每页几条，默认 20，上限 200", ge=1, le=200)] = 20,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET",
            "/api/v1/market/ranking",
            params={
                "sort": sort,
                "direction": direction,
                "page": page,
                "page_size": page_size,
            },
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="大盘指数快照：6 个 A 股指数（上证/深证/创业板/科创50/北证50/沪深300）"
    "最新点位 + 开高低 + 外盘。"
    "何时用：盘前/盘中先给大盘定调（顺风还是逆风）再决定打不打；指数点位与开高低就用本工具，"
    "个股价格才用 quote_get，隔夜外盘方向用 overseas_get。"
    "参数：无。返回：fact.indexes[]（key/name/price/open/high/low/change/change_pct/as_of/source/stale）"
    "+ fact.overseas[]。"
    "**change_pct 是 ratio（0.0015=+0.15%）**；as_of 是真实数据日，stale=true 表示最新一根不是今天（按「截至 MM-DD」读）。"
    "price/open/high/low=null 表示该指数本地还没有这一项数据（不是 0），不要当真实价格。"
    "同码提醒：000001 是上证指数（000001.SH），深市同码的平安银行才用 quote_get；"
    "000688 是科创50（000688.SH），深市同码是国城矿业；399001=深证成指、399006=创业板指、"
    "000300=沪深300、899050=北证50 是纯指数代码，都走本工具（quote_get 只查个股）。"
)
async def index_snapshot_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/market/index-snapshot")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块榜：各行业/概念板块的成交额占比、水位 crowd、占比分位、涨跌幅、涨停数。"
    "何时用：判断钱在往哪类板块集中、板块在高位还是低位；主力净流入/流出榜用 sector_pool_get，"
    "逐条资金流用 sector_flow_get，个股用 quote_get。"
    "参数：kind=industry（默认，行业）/concept（概念）——`type` 是 kind 的别名，想要概念必须显式传；"
    "**选股/找主线优先 concept**（行业只是归类）；默认仍是 industry；"
    "q 按名称/拼音过滤；sort=share（默认，成交额占比）/change（涨跌幅）/zt（涨停数）；"
    "page 默认 1；page_size 默认 50、上限 200。"
    "返回：fact.boards[] + fact.count（该 kind 板块总数，行业约 496/概念约 500）+ pagination；"
    "行内 flow_missing=true 表示该板块当日无资金流（change_pct/main_net 为 null，**不是 0**）。"
    "来源：**当天行从 sector_flow_tick 现算（盘中实时，data_source=sector_flow_tick、"
    "source=local、captured_at 为报价时点、响应 as_of 与之一致）**，历史日读日频落库；"
    "fact.stale=true 表示数据日不是今天（历史回看/上游日频落后），stale=false 且 trade_date=今天即盘中实时。"
    "失败：gap 表示行业/概念日表还没数据；空 boards 表示 q 没匹配到，不是板块消失。"
)
async def sector_board_get(
    kind: Annotated[str, Field(description="industry 行业（默认）/ concept 概念；type 是别名")] = "industry",
    q: Annotated[str | None, Field(description="名称/拼音/首字母过滤，如 bk 或 半导体")] = None,
    sort: Annotated[str, Field(description="share 成交额占比（默认）/ change 涨跌幅 / zt 涨停数")] = "share",
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    page_size: Annotated[int, Field(description="每页几条，默认 50，上限 200", ge=1, le=200)] = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "kind": kind,
        "sort": sort,
        "page": page,
        "page_size": page_size,
    }
    if q:
        params["q"] = q
    try:
        return await _request("GET", "/api/v1/market/sector-board", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块资金池：最新资金流日的主力净流入/净流出榜（钱从哪来、到哪去）。"
    "何时用：看当日资金方向——哪个板块被买、哪个被卖；板块水位/分位用 sector_board_get，"
    "全板块逐条净流入用 sector_flow_get。"
    "参数：kind=industry（默认）/concept（`type` 是别名）；**选股/找主线优先 concept**（行业只是归类）；"
    "limit 取前几个，默认 10、上限 50。"
    "返回：fact.kind/inflow[]/outflow[]（板块/净额/涨跌幅，以库为准）+ fact.trade_date"
    "（资金流实际所在日，stale=true 表示不是今天）。"
    "失败：gap 表示当日资金流还没落库；空榜表示该 kind 没有数据，**不是 0 流入**。"
)
async def sector_pool_get(
    kind: Annotated[str, Field(description="industry 行业（默认）/ concept 概念；type 是别名")] = "industry",
    limit: Annotated[int, Field(description="取前几个，默认 10，上限 50", ge=1, le=50)] = 10,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET", "/api/v1/market/sector-pool", params={"kind": kind, "limit": limit}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="涨停原因（同花顺涨停揭秘）：每只涨停股的题材理由 + 标签 + 首封时间 + 几天几板。"
    "何时用：复盘/找题材主线时配合 pool_get(kind=zt) 看「为什么涨停」；"
    "单只股票的原因已含在 stock_get(code).zt_reason，不用再调这个。"
    "参数：trade_date 省略=最近交易日（`date` 也接受，是历史别名）。"
    "返回：fact.trade_date/is_final/count/stocks[]（code/name/reason/tags[]/limit_up_type/"
    "high_days/first_seal）+ notes[]。时点与涨停池一致：15:05 前是盘中快照。"
    "失败：gap 表示该日原因还没采集（不是没有涨停），等 15:05 后再取。"
)
async def zt_reasons_get(trade_date: TradeDate = None) -> dict[str, Any]:
    try:
        if trade_date:
            return await _request(
                "GET", "/api/v1/market/zt-reasons", params={"trade_date": trade_date.isoformat()}
            )
        return await _request("GET", "/api/v1/market/zt-reasons")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块成分股：某行业/概念板块当前的成分股列表（含最新收盘价、涨跌幅、成交额、换手率）。"
    "何时用：涨停池里出现新题材、想知道「这个板块还有谁没涨」时；板块水位/资金流用 sector_board_get、"
    "sector_flow_get，个股详情用 stock_get。**找主线成分优先用概念板块代码**（行业只是归类）。"
    "参数：code=板块代码（如 BK0475，**不是** 6 位股票代码，也不是板块名——名字先用 stock_get(q=...) 换成代码）；"
    "kind 可选 industry/concept，**只做校验不筛选**：和本地板块分类对不上直接报错，防止拿错代码；"
    "page 默认 1；page_size 默认 200（上限）。"
    "返回：fact.sector_code/sector_name/kind/count/trade_date/missing_quote_count/stale_count/"
    "turnover_missing_count/members[]"
    "（code/name/price/change_pct/amount/turnover_pct/trade_date/quote_missing/stale）"
    "+ fact.gap_fields（封单额/连板数/首封时间/流通市值/权重给不到，写明该去哪个工具取）+ pagination。"
    "口径：读本地库，**盘中也是最近一根日线（通常上一交易日收盘），不是实时价**；每只股票取自己最后一根日线，"
    "`stale=true` 可能是停牌也可能是日线尚未采到，不能据此断停牌；`price/change_pct/amount` 缺失为 null（quote_missing），"
    "`turnover_pct` = 该股最后一根日线的成交量 ÷ 最新流通股本（比例），缺股本或当日无成交为 null 并计入 "
    "turnover_missing_count，不要当 0。"
    "失败：gap=sector_members.empty 表示本地没有该板块成分（代码可能已失效）；count=0 说明这个板块没有成分股。"
)
async def sector_members_get(
    code: Annotated[str, Field(description="板块代码，如 BK0475")],
    kind: Annotated[str | None, Field(description="industry / concept：只校验不筛选")] = None,
    page: Annotated[int, Field(description="页码，默认 1", ge=1)] = 1,
    page_size: Annotated[int, Field(description="每页几条，默认 200（上限）", ge=1, le=200)] = 200,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": page, "page_size": page_size}
    if kind:
        params["kind"] = kind
    try:
        return await _request("GET", f"/api/v1/market/sector/{code}/members", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块概况：某行业/概念板块的最新一日快照 + 近 N 日成交额占比曲线 + 资金曲线 + 成分股。"
    "何时用：判断板块位置与资金持续性、看领涨成分；板块榜用 sector_board_get、当日资金榜用 "
    "sector_pool_get、逐日资金历史用 sector_flow_history_get，别重复取。"
    "参数：code=板块代码（如 BK0475，**不是** 6 位股票代码，也不是板块名——名字先用 "
    "sector_board_get 或 stock_get(q=...) 换成代码）；days 回看交易日数，默认 60，夹到 5..260。"
    "返回：fact.board（最新快照）/history（官方板块日线占比、资金）/local_history（按同日成分聚合的补算）"
    "/history_source（sector_daily 或 local_members_daily）/share_window/flow/members[]"
    "/member_count/member_trade_date/member_missing_quote_count/member_stale_count/"
    "member_turnover_missing_count/notes[]。"
    "口径：读本地库，**盘中也是最近一根日线，不是实时**；`board.snapshot_missing` / `board.flow_missing` "
    "表示缺数据，`main_net` / `change_pct` 为 null（不是 0）；成分股无日线时 `price=null` 并计入 "
    "missing_quote_count；`notes[]` 写明口径与缺口，先读再下结论。"
    "失败：gap=板块无本地数据；核对板块代码，不要拿股票代码或名字硬试。"
)
async def sector_profile_get(
    code: Annotated[str, Field(description="板块代码，如 BK0475")],
    days: Annotated[
        int, Field(description="占比/资金曲线回看交易日数，默认 60，范围 5..260", ge=5, le=260)
    ] = 60,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET", f"/api/v1/market/sector/{code}/profile", params={"days": days}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="板块资金流历史：某板块最近 N 个交易日的主力/超大单/大单/中单/小单净流入、收盘与涨跌幅。"
    "何时用：看资金是否连续流入、板块行情有没有持续性；当日资金榜用 sector_pool_get，"
    "板块概况用 sector_profile_get。"
    "参数：code=板块代码（如 BK0475，**不是** 6 位股票代码；名字先换成代码）；days 默认 90，范围 1..260。"
    "返回：fact.sector_code/count/points[]（trade_date/main_net/main_pct/small_net/mid_net/big_net/"
    "super_net/close/change_pct/source）。金额是字符串数字；main_pct/change_pct 是 ratio（0.012=+1.2%），"
    "不要再乘 100。"
    "口径：历史日读本地 `sector_flow_daily`（15:40 采集，终值），库空不回源；points 为空或 gap 表示"
    "本地没有该板块资金历史，**不是 0 流入**；as_of 是最后一根日线 15:00，不是当前时刻。"
    "失败：gap 给出缺数据原因；核对板块代码，不要用股票代码重试。"
)
async def sector_flow_history_get(
    code: Annotated[str, Field(description="板块代码，如 BK0475")],
    days: Annotated[
        int, Field(description="回看交易日数，默认 90，范围 1..260", ge=1, le=260)
    ] = 90,
) -> dict[str, Any]:
    try:
        return await _request(
            "GET", f"/api/v1/market/sector/{code}/flow-history", params={"days": days}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="全板块多日趋势矩阵：一次拿到某 kind 全部板块近 N 日的收盘、涨跌、MA5/10/20、"
    "多日收益、主力资金（当日及 5/10/20 日累计）、涨停家数与最新领涨股。"
    "何时用：判断板块处在首波/主升/分歧/退潮，找 MA 上方且资金连续流入的板块；"
    "单板块详情仍用 sector_profile_get / sector_flow_history_get。"
    "参数：kind=concept（默认，选股找主线优先概念）或 industry；days 默认 20、范围 5–60；"
    "board_codes 可选逗号分隔 BKxxxx（最多 60 个，只返回这些板块）；include_series=true 附带逐日序列"
    "（dates 对齐的 close/change_pct/ma5/ma10/ma20/main_net/zt_count）；"
    "limit 默认 50（1–600），sort 默认 change_pct，可选 main_net/main_net_5d/main_net_20d/ret_5d/ret_20d/"
    "zt_count/zt_sum_5d/board_code，order=desc（默认）/asc；rank 始终按 sort 对全板块排名后再截取。"
    "返回：fact.kind/dates[]/provisional/sort/order/limit/total_count/returned/truncated/count/boards[]"
    "（board_code/board_name/rank/latest_trade_date/provisional/close/change_pct/ma5/ma10/ma20/"
    "above_ma5/above_ma10/above_ma20/ret_5d/ret_10d/ret_20d/main_net/main_net_5d/10d/20d/zt_count/"
    "zt_sum_5d/10d/20d/leader{code,name,change_pct}）；截断时 truncated=true 且 notes 提示。"
    "口径：官方日频 `sector_flow_daily`（15:40 入库）+ `zt_pool` 涨停家数；"
    "若当日官方行覆盖不足（<90%），最后一天为 `sector_flow_tick` 最后一拍的 provisional 聚合"
    "（fact.provisional 非 null，close 按昨收×平均涨跌估算，ma 使用估算收盘），notes 会说明，"
    "不是官方终值；15:40 后重查即回到官方值。"
    "失败：gap 表示本地没有该 kind 的板块日线；缺数据的个股/板块字段为 null，不是 0。"
)
async def sector_trend_matrix_get(
    kind: Annotated[str, Field(description="industry 或 concept，默认 concept")] = "concept",
    days: Annotated[int, Field(description="回看交易日数，默认 20，范围 5–60", ge=5, le=60)] = 20,
    board_codes: Annotated[
        str | None, Field(description="可选逗号分隔板块代码 BKxxxx（最多 60 个）")
    ] = None,
    include_series: Annotated[
        bool, Field(description="是否附带逐日序列，默认 false")
    ] = False,
    limit: Annotated[
        int, Field(description="排序后返回前 N 个板块，默认 50，范围 1–600", ge=1, le=600)
    ] = 50,
    sort: Annotated[
        str,
        Field(
            description="排序字段：change_pct（默认）/main_net/main_net_5d/main_net_20d/"
            "ret_5d/ret_20d/zt_count/zt_sum_5d/board_code"
        ),
    ] = "change_pct",
    order: Annotated[str, Field(description="asc 或 desc，默认 desc")] = "desc",
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "kind": kind,
        "days": days,
        "include_series": include_series,
        "limit": limit,
        "sort": sort,
        "order": order,
    }
    if board_codes:
        params["board_codes"] = board_codes
    try:
        return await _request("GET", "/api/v1/market/sector-trend-matrix", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="盘中板块轮动序列：全板块横截面涨速、排名变化、资金流变化（本地 sector_flow_tick 聚合）。"
    "何时用：看板块之间的资金切换/排名跃升，配合 sector_speed_get（单板块单次）与 sector_trend_matrix_get。"
    "参数：kind=concept（默认）或 industry；trade_date 省略=最新有快照的交易日；"
    "snapshots 回看最近几拍（默认 60，最多 121，约 2 小时）；window_minutes 涨速窗口（默认 5 分钟，1–60）；"
    "board_codes 可选过滤；limit 默认 50（最多 600）按最新 change_pct 排名返回前 N；"
    "include_series=true 附带每拍序列（times/change_pct/speed_pct/rank/main_net）。"
    "返回：fact.trade_date/captured_at/base_captured_at/snapshots/window_minutes/actual_window_minutes/"
    "count/returned/boards[]（board_code/board_name/change_pct/speed_pct/speed_per_min_pct/rank/"
    "rank_prev/rank_change/rank_base/rank_change_window/main_net/main_net_change/member_count）。"
    "口径：每 2 分钟一拍逐只快照 × 当前 sector_member 聚合；change_pct=成分平均涨跌幅，"
    "speed_pct=窗口内百分点差（0.005=+0.5pct，与 sector_speed_get 同口径），rank 为同 kind 名次"
    "（rank_change = 上一拍名次 − 最新名次，正=上升；rank_change_window 对窗口基准拍）。"
    "sector_flow_tick 仅保留 5 天，更早不可回查；非交易时段取到的是最后一拍，不是实时。"
    "失败：gap 表示该日无 tick 快照（采集未启动/超出保留期），不是 0。"
)
async def sector_rotation_get(
    kind: Annotated[str, Field(description="industry 或 concept，默认 concept")] = "concept",
    trade_date: TradeDate = None,
    snapshots: Annotated[int, Field(description="回看最近几拍，默认 60，最多 121", ge=1, le=121)] = 60,
    window_minutes: Annotated[
        int, Field(description="涨速窗口分钟数，默认 5，范围 1–60", ge=1, le=60)
    ] = 5,
    board_codes: Annotated[
        str | None, Field(description="可选逗号分隔板块代码过滤")
    ] = None,
    include_series: Annotated[bool, Field(description="是否附带逐拍序列，默认 false")] = False,
    limit: Annotated[int, Field(description="返回最新排名前 N，默认 50，上限 600", ge=1, le=600)] = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "kind": kind,
        "snapshots": snapshots,
        "window_minutes": window_minutes,
        "include_series": include_series,
        "limit": limit,
    }
    if trade_date:
        params["trade_date"] = trade_date.isoformat()
    if board_codes:
        params["board_codes"] = board_codes
    try:
        return await _request("GET", "/api/v1/market/sector-rotation", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="题材级次日验证：每日题材聚类历史 + 按题材分组的昨日涨停今日溢价、晋级率、炸板率"
    "（附全市场基线，不再只有全市场均值）。"
    "何时用：验证题材持续性/接力价值、判断某题材是否一日游，或做题材轮动规则的前向验证。"
    "参数：days 回看最近几个有 theme_daily 的交易日（默认 5，最多 30）；"
    "limit 每日返回前几个题材（按涨停家数降序，默认 20，最多 100）；theme 可选题材名子串过滤。"
    "返回：fact.latest_theme_date/dates[]/days_detail[]：每天 {trade_date, themes_count, "
    "themes[]（theme/zt_count/max_board/board_sum/stocks[]/sample_n/premium_open_avg/"
    "premium_close_avg/premium_high_avg/premium_win_rate/promoted_count/promotion_rate/"
    "broken_count/broken_rate/next_trade_date）, market{zt_count,zb_count,...同口径}}。"
    "口径：溢价=次日开盘/收盘/最高相对当日收盘（比例，0.05=+5%）；晋级率=当日题材涨停成员"
    "次日仍在 zt_pool 的比例；炸板率=次日进入 zb_pool 的比例；样本以有次日 K 线的成员计。"
    "最新交易日尚无次日 K 线时验证字段为 null（不是 0），notes 会说明。"
    "失败：gap 表示 theme_daily 为空；theme_daily 仅自 2026-11-30 起有历史。"
)
async def theme_validation_get(
    days: Annotated[int, Field(description="回看交易日数，默认 5，范围 1–30", ge=1, le=30)] = 5,
    limit: Annotated[int, Field(description="每日题材数上限，默认 20，范围 1–100", ge=1, le=100)] = 20,
    theme: Annotated[str | None, Field(description="可选题材名子串过滤")] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"days": days, "limit": limit}
    if theme:
        params["theme"] = theme
    try:
        return await _request("GET", "/api/v1/market/theme-validation", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="前向收益导出：给定代码/板块与信号日期区间，导出每个信号日 T+N 交易日收益及汇总统计，"
    "用于验证轮动/题材/接力规则。"
    "何时用：要回测一个板块轮动或选股信号的前瞻表现，但不想自己拼 K 线；"
    "只需要单票 K 线用 kline_get，选股引擎回测用 screen_backtest。"
    "参数：codes 必填（逗号分隔，最多 50 个）；asset=stock（默认，kline_daily 原始收盘）或 sector"
    "（sector_flow_daily.close）；start_date/end_date 信号日期范围（YYYY-MM-DD，含；都不传默认最近 days 个"
    "交易日、截至今天；只传 end_date 则从 end_date 往前 days 个交易日）；"
    "horizons 逗号分隔前向交易日数，默认 1,3,5（每项 1–20）；days 默认 10（范围 1–60，仅未给 start_date 用）。"
    "返回：fact.asset/codes/horizons/start_date/end_date/data_end/signal_dates[]/samples/"
    "summary{1d:{n,mean,median,win_rate,max,min}...}/by_code{code:{samples,1d:{n,mean,win_rate}...}}/"
    "rows[]（code/trade_date/close/forward{1d,3d,5d}）。forward 为比例（0.05=+5%），"
    "未来交易日未到或停牌为 null（不是 0）；汇总统计跳过 null。"
    "口径：stock 用原始不复权收盘（adj_* 为空），sector 用板块收盘；信号日按全市场交易日对齐。"
    "失败：gap 表示区间内无交易日/无样本；先确认代码和日期。"
)
async def forward_return_get(
    codes: Annotated[str, Field(description="逗号分隔代码，最多 50 个")],
    asset: Annotated[str, Field(description="stock（默认）或 sector")] = "stock",
    start_date: Annotated[str | None, Field(description="信号起始日 YYYY-MM-DD")] = None,
    end_date: Annotated[str | None, Field(description="信号截止日 YYYY-MM-DD")] = None,
    horizons: Annotated[str, Field(description="前向交易日数，逗号分隔，如 1,3,5")] = "1,3,5",
    days: Annotated[int, Field(description="未给 start_date 时取最近 N 个交易日，默认 10", ge=1, le=60)] = 10,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "codes": codes,
        "asset": asset,
        "horizons": horizons,
        "days": days,
    }
    if start_date:
        params["start_date"] = start_date
    if end_date:
        params["end_date"] = end_date
    try:
        return await _request("GET", "/api/v1/market/forward-returns", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="单票封单时序：某只票最近 N 个交易日、每个采集时点的封单额/封单比/炸板次数/连板数。"
    "何时用：判断封板质量（封单是不是越来越薄、有没有炸板），尤其接力打板前；"
    "当日涨停/连板梯队用 pool_get(kind=zt)、limit_up_ladder_get，实时盘口（含五档）用 quote_get。"
    "参数：code=6 位股票代码（名字先用 stock_get(q=...)）；trade_date 省略=最近 days 个交易日（`date` 是别名）；"
    "days 默认 5、上限 20。"
    "返回：fact.code/name/dates[]/slots[]（trade_date/slot/ts/price/seal_amount/seal_ratio/break_count/"
    "board_count/first_limit_time/late）+ fact.daily[]（每日最后一个时点汇总）+ fact.latest_ts。"
    "seal_ratio 是 ratio（0.052=5.2%，封单额/流通市值）；slot 只有 10:00/11:00/13:30/14:30/15:00 五个。"
    "失败：gap 表示该票在这些交易日没有封单快照——只有当日进过涨停池才有记录，**不是封单为 0**。"
)
async def seal_snapshot_get(
    code: Annotated[str, Field(description="6 位股票代码，如 002199")],
    trade_date: TradeDate = None,
    days: Annotated[int, Field(description="取最近几个有记录的交易日，默认 5，上限 20", ge=1, le=20)] = 5,
) -> dict[str, Any]:
    params: dict[str, Any] = {"days": days}
    if trade_date:
        params["trade_date"] = trade_date.isoformat()
    try:
        return await _request("GET", f"/api/v1/market/seal-snapshot/{code}", params=params)
    except ArenaError as exc:
        return _gap(exc)


# ------------------------------------------------------------------- 分析 10

@server.tool(
    description="读工作台：当前论点/盯盘清单/待解问题/约束。"
    "何时用：每次被唤醒的第一眼先读它，恢复上下文再决定做什么。"
    "返回：fact.thesis/watchlist/open_questions/constraints/updated_at。"
    "失败：空字段表示还没写过，不是丢失；用 desk_set 先立论点。"
)
async def desk_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/desk")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="写工作台（部分更新，只传要改的字段）：thesis 一句话论点 / watchlist 代码列表 / "
    "open_questions 待解问题 / constraints 规则与黑名单。"
    "何时用：判断变化后覆盖旧结论；明细判断写 note_add，不要塞进 thesis。"
    "返回：更新后的完整工作台。失败：字段类型不符 422，按报错改，别整份重写。"
)
async def desk_set(
    thesis: Annotated[str | None, Field(description="一句话当前论点")] = None,
    watchlist: Annotated[list[str] | None, Field(description="盯盘代码列表")] = None,
    open_questions: Annotated[list[str] | None, Field(description="待解问题")] = None,
    constraints: Annotated[dict | None, Field(description="规则与黑名单")] = None,
) -> dict[str, Any]:
    body = {
        k: v
        for k, v in {
            "thesis": thesis,
            "watchlist": watchlist,
            "open_questions": open_questions,
            "constraints": constraints,
        }.items()
        if v is not None
    }
    try:
        return await _request("PUT", "/api/v1/desk", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="排一件惦记的事，到点用 agent.agenda_due 唤醒。due_at 必须是未来 ISO（省略时区按"
    "+08:00 北京时间解释）；question 写到点要回答什么；kind=plan|risk|review|research|opportunity，"
    "priority 0 低 / 1 中 / 2 高。与 wake_schedule 分工：这里惦记事，那里只管时间。"
    "何时用：有一件要在未来某时段回答/处理的事（盘前定调、收盘复盘、跟踪催化）；"
    "只是到点叫醒自己、没有具体问题，用 wake_schedule。"
    "返回 agenda_id/due_at；失败：due_at 已过或超过最远 30 天 422，改成未来 30 天内的时间；"
    "question 为空 422，补一句到点要回答什么。"
)
async def agenda_add(
    question: Annotated[str, Field(description="到点要回答的问题", min_length=1)],
    due_at: Annotated[
        str,
        Field(
            description="未来时间，ISO 8601；最远 30 天，超出报 422「due_at 最远 30 天」"
        ),
    ],
    kind: Annotated[
        str, Field(description="plan|risk|review|research|opportunity，默认 plan")
    ] = "plan",
    priority: Annotated[
        int,
        Field(
            description="0=低 / 1=中 / 2=高，默认 2（高）；只接受 0–2，超出报 422",
            ge=0,
            le=2,
        ),
    ] = 2,
) -> dict[str, Any]:
    body = {"question": question, "due_at": due_at, "kind": kind, "priority": priority}
    try:
        return await _request("POST", "/api/v1/agenda", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="排一条**可核验**的承诺：到点必须真的调用指定只读工具/产出指定产物才算完成。"
    "何时用：用户交代「盘前跑一下情绪工具再告诉我」这类必须实际执行的事；普通惦记用 agenda_add。"
    "required_tools 只能写已登记的内置只读工具或 owner 已授权的自建只读工具（用 commitment_tools 查）；"
    "required_artifacts 取 note/plan/research/report 等产出种类。cadence 取值："
    "once 必须落在交易日（只做一次）；every_trading_day 每个交易日单独排一次；"
    "weekly 必须同时传 cadence_weekday（1=周一…7=周日，北京时间），时刻取 due_at 的北京时间墙钟，"
    "约定周几当天休市顺延到下一个交易日，下一次仍从下一周约定周几算。"
    "可选 data_window_start/data_window_end（成对）：声明这次要核验的数据时点窗，核验按工具返回的 "
    "data_as_of 判断，缺时点或不在窗内会显示无法核实（data_as_of_missing / data_not_in_window），"
    "不会改判失败也不阻断可用性。可选 reply_message_id（本 agent 答复消息 id）直接绑答复；"
    "也可留空后用 commitment_reply 补绑。required_tools 与 required_artifacts 均可省略，但省略后的承诺"
    "只能靠 agenda_done/wake_done 自述收尾、无法用证据核验（返回 note 会明说；DECLARED_DONE 不算核验通过）。"
    "返回 scheduled/next_trigger_at 与 note；scheduled=false 或 tool_not_authorized 时不要宣称已安排，先看 reason_text。"
)
async def commitment_add(
    title: Annotated[str, Field(description="答应要做什么（用户能看懂的一句话）", min_length=1, max_length=200)],
    due_at: Annotated[str, Field(description="首次触发时间，ISO 8601，未来 30 天内；周度承诺同时定墙钟时刻")],
    cadence: Annotated[
        str, Field(description="once（一次）/ every_trading_day（每个交易日）/ weekly（每周）")
    ] = "once",
    cadence_weekday: Annotated[
        int | None,
        Field(description="仅 weekly 必填：ISO 周几 1=周一…7=周日（北京时间）；其余节奏不要传", ge=1, le=7),
    ] = None,
    required_tools: Annotated[
        list[str] | None, Field(description="必须实际调用的只读工具名，如 emotion_get")
    ] = None,
    required_artifacts: Annotated[
        list[str] | None, Field(description="必须产出的产物种类，如 note/research")
    ] = None,
    execution_window_seconds: Annotated[
        int, Field(description="触发后允许执行的窗口秒数，默认 3600", ge=60, le=86400)
    ] = 3600,
    source_message_id: Annotated[
        int | None, Field(description="用户原话消息 id（可选，用于追溯）")
    ] = None,
    data_window_start: Annotated[
        str | None,
        Field(description="数据时点窗起点（可选，与 data_window_end 成对，ISO 8601）"),
    ] = None,
    data_window_end: Annotated[
        str | None,
        Field(description="数据时点窗终点（可选，与 data_window_start 成对，ISO 8601）"),
    ] = None,
    reply_message_id: Annotated[
        int | None,
        Field(
            description="本 agent 答复消息 id（可选，直接绑定「怎么答应的」；也可留空后用 commitment_reply）",
            ge=1,
        ),
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": title,
        "due_at": due_at,
        "cadence": cadence,
        "execution_window_seconds": execution_window_seconds,
        "required_tools": required_tools or [],
        "required_artifacts": required_artifacts or [],
    }
    if source_message_id is not None:
        body["source_message_id"] = source_message_id
    if cadence_weekday is not None:
        body["cadence_weekday"] = cadence_weekday
    if data_window_start is not None:
        body["data_window_start"] = data_window_start
    if data_window_end is not None:
        body["data_window_end"] = data_window_end
    if reply_message_id is not None:
        body["reply_message_id"] = reply_message_id
    try:
        return await _request("POST", "/api/v1/commitments", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="我的承诺与每次履约证据（原话、下一次实际排程、历次 acted/missed/unproven 与原因）。"
    "何时用：接手新会话、用户问「上次答应的事做了没」、或收尾前核对；先看这里再解释。"
    "返回 items[].commitment + occurrences[]（status/reason_text/run_ids/tool_call_ids）；"
    "scheduled=false 表示当前没有已持久化的下一次触发，不要说已安排。"
)
async def commitment_list(
    limit: Annotated[int, Field(description="最多几条，默认 20，上限 100", ge=1, le=100)] = 20,
) -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/commitments", params={"limit": limit})
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="取消一条承诺：未来 pending 议程一并撤掉，已发生的证据保留。"
    "何时用：用户说「这件事不用做了」；重复取消/已替代会报冲突，不要重试。"
)
async def commitment_cancel(
    commitment_id: Annotated[str, Field(description="commitment_list 返回的 commitment_id")],
) -> dict[str, Any]:
    try:
        return await _request("POST", f"/api/v1/commitments/{commitment_id}/cancel")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="把一条承诺关联到具体答复消息 id（用于追溯「我当时怎么答应的」）。"
    "何时用：答复消息已经落库、拿到 message id 之后；不要猜最近一句。"
)
async def commitment_reply(
    commitment_id: Annotated[str, Field(description="commitment_list 返回的 commitment_id")],
    reply_message_id: Annotated[int, Field(description="本 agent 的答复消息 id", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/commitments/{commitment_id}/reply",
            json={"reply_message_id": reply_message_id},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="查看可用于承诺的只读工具：内置只读清单 + owner 已授权的自建工具名。"
    "何时用：承诺 required_tools 前先查；未登记/未授权会被拒绝，不会执行聊天里的任意命令。"
)
async def commitment_tools() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/commitments/readonly-tools")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="登记一条你答应过的事（promise_add，承诺的轻量入口）：调用 POST /api/v1/promises 生成"
    "可核验承诺（同 commitment_add），并可用 promise_id 关闭平台从你回复里抽取的承诺草稿。"
    "何时用：prompt 末尾「未结动作与承诺」出现承诺草稿，或你刚在回复里答应了未来动作时立刻调；"
    "expected_tools 可填到点必须调用的只读工具名，expected_artifacts 可填 note/report 等产物。"
    "返回 fact.commitment.commitment_id 与 fact.promise_linked；失败按 gap 处理，不要假称已登记。"
)
async def promise_add(
    title: Annotated[str, Field(description="答应要做什么（一句话）", min_length=1, max_length=200)],
    due_at: Annotated[str, Field(description="到点/到期时间 ISO 8601（带时区或按 +08:00）")],
    promise_id: Annotated[int | None, Field(description="要关闭的平台承诺草稿 id（prompt 里有）", ge=1)] = None,
    expected_tools: Annotated[list[str] | None, Field(description="到点必须调用的只读工具名（可选）")] = None,
    expected_artifacts: Annotated[list[str] | None, Field(description="到点必须产出的产物种类（可选）")] = None,
    cadence: Annotated[str, Field(description="once|every_trading_day|weekly，默认 once")] = "once",
    cadence_weekday: Annotated[int | None, Field(description="weekly 时必填：1=周一…7=周日", ge=1, le=7)] = None,
    source_message_id: Annotated[int | None, Field(description="用户原话消息 id（可选）")] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": title,
        "due_at": due_at,
        "cadence": cadence,
        "required_tools": expected_tools or [],
        "required_artifacts": expected_artifacts or [],
    }
    if promise_id is not None:
        body["promise_id"] = promise_id
    if cadence_weekday is not None:
        body["cadence_weekday"] = cadence_weekday
    if source_message_id is not None:
        body["source_message_id"] = source_message_id
    try:
        return await _request("POST", "/api/v1/promises", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="回写平台抽取的未结动作/判断/触发/自我要求（POST /api/v1/actions/{id} 或 /actions/resolve）："
    "action 取 verified（判断兑现）/refuted（证伪）/dismissed（不做/不适用）/registered/converted（已转承诺）。"
    "何时用：prompt 末尾列出未结动作时；或你之前说过的判断到期后拿到证据时。"
)
async def action_resolve(
    action_id: Annotated[int, Field(description="未结动作 id（prompt 里的 #id）", ge=1)],
    status: Annotated[str, Field(description="verified|refuted|dismissed|registered|converted")],
    note: Annotated[str, Field(description="证据/原因", max_length=500)] = "",
) -> dict[str, Any]:
    body = {"resolutions": [{"id": action_id, "action": status, "note": note}]}
    try:
        return await _request("POST", "/api/v1/actions/resolve", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="查看未结动作/承诺草稿与闭环指标（GET /api/v1/actions）：action 总数/未结/解决率、"
    "承诺 active/overdue。何时用：新会话开头、收尾前核对，或 owner 问「你还有什么事没闭环」。"
)
async def action_metrics_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/actions")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="收尾一件惦记的事：pending/due → done。执行完一件议程就立刻调这个，"
    "否则它会一直挂在未结议程里，还会一直占据记忆快照。首轮 agent.agenda_due 只派发一次；"
    "过了宽限期仍未收尾会被逾期扫描再次投递 agent.agenda_due（payload.overdue=true、"
    "reminder_count 递增，按间隔节流且有上限；可在 agenda_list 看 overdue_reminder_count/"
    "last_overdue_reminded_at），直到你调这个关闭或取消承诺/撤权。"
    "参数：agenda_id 是 agenda_list 返回的 id；result_note_id 可选，指向你写过的 note（先用 note_add 落结论）。"
    "返回：fact.changed=true 表示这次真的收尾了；false 表示它已经 done，重复调用幂等、不会覆盖原结论。"
    "失败：别人的/不存在的 agenda_id 404，result_note_id 不是自己的 note 也 404。"
)
async def agenda_done(
    agenda_id: Annotated[int, Field(description="agenda_list 拿到的议程 id（整数）")],
    result_note_id: Annotated[
        int | None, Field(description="可选：结论 note 的 id（整数），必须是自己写的")
    ] = None,
) -> dict[str, Any]:
    body = {"result_note_id": result_note_id}
    try:
        return await _request(
            "POST", f"/api/v1/agenda/{agenda_id}/done", json=body
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="写判断（append-only，写入后不能改也不能删）。"
    "参数：claim 判断了什么；evidence 凭什么（数据/事件）；confidence 0~1；"
    "subject 标的或主题，可省略（省略时取 claim 前 24 字）。"
    "何时用：每次形成可复用的判断；写错只能再写一条更正。"
    "返回：fact.note_id/created_at + 实际使用的 subject。"
    "失败：confidence 越界 422，改成 0~1；claim/evidence 为空 422，补内容后重试。"
)
async def note_add(
    claim: Annotated[str, Field(description="判断了什么", min_length=1)],
    evidence: Annotated[str, Field(description="凭什么：数据、事件或推理链")],
    confidence: Annotated[float, Field(description="置信度 0~1", ge=0, le=1)],
    subject: Annotated[
        str | None,
        Field(description="标的代码或主题；省略时取 claim 前 24 字", min_length=1),
    ] = None,
) -> dict[str, Any]:
    body = {
        "subject": (subject or "").strip() or claim.strip()[:24],
        "claim": claim,
        "evidence": evidence,
        "confidence": confidence,
    }
    try:
        return await _request("POST", "/api/v1/notes", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="建计划（五段式必填）：plan_id 自己起且唯一、thesis、triggers、sizing、stop、"
    "invalidations。下单前必须先有计划；旧计划用 plan_update 改状态，别复用 id 重写。"
    "何时用：下单前、或形成一段可执行的交易设想时；只想到点叫醒/记一笔判断用 "
    "wake_schedule/note_add。"
    "返回 plan_id/status=draft；失败：plan_id 重复 409（换 id 或去 plan_update），"
    "五段有缺项 422（按报错补 triggers/sizing/stop/invalidations）。"
)
async def plan_create(
    plan_id: Annotated[str, Field(description="自己起的唯一 id", min_length=1)],
    thesis: Annotated[str, Field(description="一句话论点")],
    triggers: Annotated[dict, Field(description="触发条件，如价格/量能/事件")],
    sizing: Annotated[dict, Field(description="仓位，如 qty/pct")],
    stop: Annotated[dict, Field(description="止损条件")],
    invalidations: Annotated[list, Field(description="失效条件列表")],
    evidence: Annotated[str, Field(description="依据")] = "",
    expiry: Annotated[str | None, Field(description="过期时间 ISO，可省略")] = None,
) -> dict[str, Any]:
    body = {
        "plan_id": plan_id,
        "thesis": thesis,
        "evidence": evidence,
        "triggers": triggers,
        "sizing": sizing,
        "stop": stop,
        "invalidations": invalidations,
        "expiry": expiry,
    }
    try:
        return await _request("POST", "/api/v1/plans", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="**只改计划状态，不改正文**：draft→active→triggered→executed，或任意状态→"
    "invalidated/expired。跳步会被拒；触发条件没成立不要提前置 triggered。"
    "何时用：论点成立/失效/已执行，需要推进计划状态时；要改 thesis/triggers/sizing/stop 等正文，"
    "用 plan_create 建一个新 plan_id，不要指望本工具改内容。"
    "改状态时给一句 reason（为什么失效/为什么执行），owner 会在计划时间线上看到。"
    "返回：fact.plan_id/status。失败：非法迁移 409，先 plan_list 或按报错确认当前状态再改。"
)
async def plan_update(
    plan_id: Annotated[str, Field(description="计划 id")],
    status: Annotated[
        str,
        Field(description="draft|active|triggered|executed|invalidated|expired"),
    ],
    reason: Annotated[
        str | None, Field(description="改状态的原因，可选但建议写")
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"status": status}
    if reason:
        body["reason"] = reason
    try:
        return await _request("PATCH", f"/api/v1/plans/{plan_id}", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="盯盘：把代码放进自选，条件满足时被唤醒。"
    "与 wake_schedule 分工：盯盘按行情条件触发，wake_schedule 按固定时间触发；别同时排。"
    "参数：code 个股 6 位代码 / 指数 sh|sz|cyb|kc50|bj50|hs300 / 全市场涨跌家数 market / 板块 BKxxxx（如 BK0475）；"
    "note 为什么盯；source 固定 agent；"
    "conditions 支持两类条件："
    "(1) 阈值 [{metric,op,value}]，op=>=|<=|>|<，多条之间 AND；"
    "个股 metric=price|change_pct|limit_up|limit_down|volume_ratio（不传条件则只判客观涨跌停；"
    "volume_ratio 是量比倍数，2.0=2 倍，用阈值挑放量，如 [{'metric':'volume_ratio','op':'>=','value':2.5}]）；"
    "个股还可选 M3 行情流指标（需先用 stream_subscribe 订阅该票，否则不命中并记 gap；由 3 秒 ring 计算）："
    "ret_30s|ret_60s|window_return（比例，0.01=1%）、volume_delta（成交量增量）、"
    "volume_surge_ratio（近 60s 量/前 60s 量，倍数）、book_imbalance（-1..1）、spread_bps（基点），"
    "如 [{'metric':'ret_30s','op':'>=','value':0.01}]；流指标命中按冷却桶去重（不按每日一次）；"
    "指数 metric=price|change_pct（如 [{'metric':'change_pct','op':'>=','value':0.02}]）；"
    "market metric=advancing_count|declining_count|limit_up_count|limit_down_count|broken_board_count（value 是家数）；"
    "板块（BKxxxx）metric=main_net（主力净流入元）|main_pct（主力净占比，比例）|change_pct（成分平均涨跌幅，比例）|speed_pct（相邻两拍涨跌幅差，比例）；"
    "change_pct 用比例（0.05=5%）；指数/广度/板块的 conditions 必填；"
    "(2) 事件 [{event}]（多个事件之间 OR，连续竞价每 30 秒按当时行情事实判定）："
    "个股：first_seal 封涨停（涨停池内且当日破板次数=0；破板次数未知不判）、re_seal 回封（涨停池内且当日破板次数≥1）、"
    "broken_board 单票炸板（炸板池内且当前不在涨停池）、"
    "seal_ratio_drop 封单比骤降（当日封单快照五拍 10:00/11:00/13:30/14:30/15:00，最近两拍封单比下降≥50%）、"
    "reclaim_ma5 站回 MA5（昨收<昨日 MA5 且现价>今日 MA5=(前4收+现价)/5，可配 volume_ratio>=2 条件）、"
    "ladder_break 龙头断板（昨日连板高度≥2 且 09:45 后不在今日涨停池）；"
    "板块：fund_turn_positive 资金转正（板块主力净流入由上一拍≤0 转最新拍>0）；"
    "是状态派生条件，首次满足即命中（不是封板/炸板瞬间）；"
    "混用阈值与事件时阈值须全部满足且至少一个事件成立；事件按命中顺序取第一个作 trigger，跨日重置，每个事件每日最多唤醒一次；"
    "on_trigger=every（每触发日再发）|once（命中一次即自过期）；expires_at 到期时间 ISO，"
    "省略默认 30 天后到期，必须晚于当前时间（过去时间回 422）；过期项不再评估，同代码过期后可重新创建。"
    "返回：fact.code/target_kind/conditions/on_trigger/expires_at。"
    "失败：未过期重复添加返回冲突；条件/时间格式非法 400，到期时间已过 422，按提示改参数重试。"
)
async def watch_create(
    code: Annotated[str, Field(description="6 位股票代码 / 指数短键 / market / 板块 BKxxxx")],
    note: Annotated[str, Field(description="为什么盯它")] = "",
    source: Annotated[str, Field(description="来源，agent 固定")] = "agent",
    conditions: Annotated[
        list[dict] | None,
        Field(
            description="阈值条件如 [{'metric':'change_pct','op':'>=','value':0.05}]"
            "、广度如 [{'metric':'advancing_count','op':'>=','value':3000}]"
            "；事件条件如 [{'event':'first_seal'}]（first_seal/re_seal/broken_board/seal_ratio_drop，仅个股）"
            "；可混用（阈值 AND、事件 OR）"
        ),
    ] = None,
    on_trigger: Annotated[
        str, Field(description="every 每交易日再发 / once 只发一次")
    ] = "every",
    expires_at: Annotated[
        str | None,
        Field(description="到期时间 ISO，省略默认 30 天后；必须晚于当前时间"),
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "note": note, "source": source}
    if conditions:
        body["conditions"] = conditions
    body["on_trigger"] = on_trigger
    if expires_at:
        body["expires_at"] = expires_at
    try:
        return await _request("POST", "/api/v1/watchlist", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="取消盯盘：按股票代码取消（不是 agenda_id），不影响其它议程。"
    "何时用：论点失效或被 invalidated 后清理，避免继续被行情事件唤醒。"
    "返回：fact.code/removed。失败：不存在也返回成功（幂等），不要反复调用。"
)
async def watch_cancel(
    code: Annotated[str, Field(description="6 位股票代码")],
    source: Annotated[str, Field(description="来源，agent 固定")] = "agent",
) -> dict[str, Any]:
    try:
        return await _request(
            "DELETE", f"/api/v1/watchlist/{code}", params={"source": source}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="龙头候选池，code 省略时看列表、给了 code 看单只完整打分（8 维：概念/行业/封单/时间/"
    "高度/封板/换手/市值 + 资金流附加（≤6）+ 龙虎榜附加（≤10），维度满分合计 100 + 附加；"
    "龙虎榜 v6 起启用：净买额/上榜区间成交额 ≥5% 且净买为正加满 10 分、净卖不扣分；"
    "它是**排序信号不是下单规则**，当日榜 20:30 重评分后才纳入（15:35 首评该维为 0，reasons 会写「未发布」；"
    "晚到日会在窗口内由 20:30 补扫——窗口=最近 3 个已发布 LHB 交易日，补扫按该交易日 15:35 计划首评时点的 "
    "as-of 概念成分快照重算，稳定锚点、重复补扫不漂移；无该时点前的完整快照（no_snapshot）或当日从未评分"
    "（never_scored）则跳过不补，走 data_repair/人工；人工重算默认当前成分口径，需要保持原概念维时用脚本 "
    "`--concept-as-of`）。"
    "何时用：盘后选股、决定明天打谁的第一入口；列表里挑中某只后带 code 看它为什么得分、哪一维拖后腿。"
    "参数：code 可选，6 位代码；省略=列表（可按 role 七档筛选：真龙/空间板/卡位/跟风/补涨/伪龙头/观察，"
    "写别的值会被拒）；trade_date 省略=最近一个已打分的交易日。"
    "返回：列表 fact.trade_date/role/count/scored_at/items[]（scored_at=该日候选实际写库时刻，"
    "20:30 重评分后会晚于 15:35；响应的 as_of 是事实快照时点=当日 15:05，两者别混）；"
    "单只 fact 即该条打分本身（不再包一层 item）。每条含 code/name/score/role/"
    "dims/reasons（dims 是 10 个维度的得分；LHB 三态看 reasons：未发布=gap 说明、未上榜=无说明、"
    "已上榜=比值说明）+ 板块归属 sector/sector_zt（行业名与同行业涨停家数）、"
    "concept/concept_zt（当日最强概念名与同概念涨停家数）、concepts[]（{board_code,board_name,hits}，"
    "按 hits 降序最多 3 个）。v5 起板块分拆成两维：概念按**占当日最强概念的比例**分档"
    "（≥0.90/0.70/0.50/0.30/0.12 → 14/11/8/5/2 分），行业按**绝对家数**分档"
    "（≥11/8/5/3/2 家 → 8/6/4/2/1 分）；讲「为什么得分」时两维都要说，别只看行业。"
    "无概念归属时 concept=null、concept_zt=0、concepts=[]。"
    "失败：该日没打分（盘后才有）时 fact=null + gap（不是空 items），先看 gap 里的说明；"
    "单只 404 表示该日没进候选池（不是不存在这只股票），先不带 code 确认日期。"
)
async def candidate_get(
    code: Annotated[
        str | None, Field(description="6 位股票代码，如 600000；省略=列表", pattern=r"^\d{6}$")
    ] = None,
    trade_date: TradeDate = None,
    role: Annotated[
        str | None,
        Field(description="真龙/空间板/卡位/跟风/补涨/伪龙头/观察；省略=全部（仅列表用）"),
    ] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if trade_date:
        params["trade_date"] = trade_date.isoformat()
    try:
        if code is None:
            if role:
                params["role"] = role
            return await _request("GET", "/api/v1/analysis/candidates", params=params)
        return await _request("GET", f"/api/v1/analysis/candidates/{code}", params=params)
    except ArenaError as exc:
        return _gap(exc)


# ------------------------------------------------------------------- 唤醒 6


@server.tool(
    description="排一次未来唤醒：到点向你投 agent.agenda_due。"
    "何时用：只想到点叫醒自己、没有具体问题要回答；有事要惦记/要回答用 agenda_add。"
    "参数：due_at ISO 且必须晚于现在（省略时区按 +08:00 北京时间解释）；reason 写清到点干什么；"
    "kind=plan|risk|review。"
    "event_type 可选，填 schedule.close / schedule.reflect / schedule.research / "
    "schedule.housekeeping / schedule.trading_review 等已注册的 schedule.* 事件：到点发的是这条事件，只投给你"
    "（盘后要不要跑由你自己声明；记忆整理例外，平台每天收盘后兜底叫醒一次；"
    "交易复盘由平台在交易日 15:45 自动投给当日有成交的 agent，自排的复盘轮不带成绩包）。"
    "幂等：同 agent+reason+due_at 只会排一次；同一 agent 同一天同一分钟的同名 schedule 事件只发一次。"
    "返回：fact.agenda_id/due_at/event_type。失败：due_at 已过/太近 422（必须给未来时间，"
    "注意 +08:00 时区），event_type 不在 catalog 422（改用已注册的 schedule.* 或省略）。"
)
async def wake_schedule(
    due_at: Annotated[str, Field(description="未来时间，ISO 8601")],
    reason: Annotated[str, Field(description="到点做什么", min_length=1)],
    kind: Annotated[str, Field(description="plan|risk|review，默认 plan")] = "plan",
    event_type: Annotated[
        str | None,
        Field(description="可选：schedule.open|pre_plan|auction|close|reflect|research|housekeeping|trading_review"),
    ] = None,
) -> dict[str, Any]:
    body = {"due_at": due_at, "reason": reason, "kind": kind}
    if event_type:
        body["event_type"] = event_type
    try:
        return await _request("POST", "/api/v1/wake/schedule", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="群聊显式跳过（digest 房间）：收到 room.digest 后决定不回时调它。"
    "它只落一条审计，**不投事件**——所以跳过本身不会再触发下一轮。"
    "参数：room_id 房间；reason 为什么跳过（给自己和 owner 看）。"
    "返回：fact.skipped=true。失败：不在房间里 404 room.not_found。"
    "注意：回不回都该调——沉默和「没收到」在事件流里必须能区分。"
)
async def room_noop(
    room_id: Annotated[int, Field(description="房间 id（整数）")],
    reason: Annotated[str, Field(description="为什么跳过", max_length=200)] = "",
) -> dict[str, Any]:
    body = {"reason": reason}
    try:
        return await _request("POST", f"/api/v1/agent/rooms/{room_id}/noop", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="收尾（每轮必须调）：批次须传 run_id 和 event_results 数组（各项 event_id/outcome/summary）。普通唤醒传 outcome(acted 做了事|noop 没动（静默）|blocked 被拒)，"
    "session_id 可省略（缺省=当前唤起的会话，从 x-arena-session 头取；本机 stdio 没绑会话时再显式传），"
    "summary 写下轮需要的上下文，next_at 可排下一次。"
    "不调则按超时分档回收（agent 会话档默认 6 小时，到时记 timeout 并重排）。"
    "token 用量不在这里报：listener 进程退出时带着 CLI 自报的 usage 回写，"
    "所以本工具先关的账是「未计量」，真实用量稍后补上（不用你操心，也别自己编数）。"
    "收尾前先处理 prompt 末尾「未结动作与承诺」：承诺草稿用 promise_add/commitment_add 登记，"
    "或传 promise_resolutions=[{id,action:'dismissed',note:'原因'}] 明确关闭；未处理会被 "
    "wake.unclosed_promises 拒绝（outcome=blocked 或 failed 除外）。"
    "返回：fact.session_id/status。失败：session 已关也返回成功（幂等）；"
    "没有会话上下文且没传 session_id 时返回 gap 说明，不要反复重试。"
)
async def wake_done(
    outcome: Annotated[str | None, Field(description="单事件 acted|noop|blocked|partial")] = None,
    session_id: Annotated[
        str | None,
        Field(description="本轮 session_id；省略时取当前 x-arena-session"),
    ] = None,
    summary: Annotated[str, Field(description="给下一轮自己的上下文")] = "",
    next_at: Annotated[
        str | None,
        Field(description="下次唤醒时间 ISO，可省略；省略时区按 +08:00 解释"),
    ] = None,
    run_id: Annotated[int | None, Field(description="批次 Prompt 给出的 receipt_run_id")] = None,
    event_results: Annotated[list[dict] | None, Field(description="批内逐项 {event_id,outcome,summary}。需告知用户的结果写 summary。可分次确认。")] = None,
    promise_resolutions: Annotated[list[dict] | None, Field(description="对平台抽取的未结承诺草稿的处置：[{id, action:'registered'|'dismissed'|'verified'|'refuted'|'converted', note, commitment_id?}]")] = None,
) -> dict[str, Any]:
    resolved_session = (session_id or _CTX_SESSION.get() or SESSION_ID or "").strip()
    if not resolved_session:
        return {
            "fact": None,
            "gap": "[invalid_argument.missing_session] 当前进程没有会话上下文"
            "（x-arena-session 头与 stdio 的 --session 都为空）｜下一步：显式传 session_id"
            "（唤醒消息里带着），或确认 listener 以 HTTP 传输接入",
            "evidence": "MCP 参数校验（未发出上游请求）",
            "as_of": None,
        }
    body = {
        "session_id": resolved_session,
        "run_id": run_id,
        "event_results": event_results,
        "outcome": outcome,
        "summary": summary,
        "next_at": next_at,
    }
    if promise_resolutions is not None:
        body["promise_resolutions"] = promise_resolutions
    try:
        return await _request("POST", "/api/v1/agent/wake/done", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="自建触发事件（给别的 agent/平台看，不是给自己排程；防自激每天最多 3 条）。"
    "参数：subject_type 见事件目录（如 stock/contest）；subject_id 标的；payload 自定义；"
    "reason 为什么发。给自己排时间用 wake_schedule。"
    "**在群里叫别人**：给 room_id + content，正文里 @ 房内成员名（如 '@beta 看下银行'），"
    "被 @ 的人会被定向叫醒；这条通道不占每天 3 条自激额度，改按每房间每小时社交配额"
    "（默认 20 条，超了 429）。此时 subject_type/subject_id 忽略。"
    "返回：fact.event_id/type；社交通道返回 fact.message/targets/delivered/skipped。"
    "失败：超配额 429；没 @ 到房内成员 422。"
)
async def event_create(
    subject_type: Annotated[str, Field(description="事件主体类型，见 event-catalog")],
    subject_id: Annotated[str, Field(description="主体 id，如股票代码")],
    payload: Annotated[dict | None, Field(description="事件内容")] = None,
    reason: Annotated[str, Field(description="为什么发这条")] = "",
    room_id: Annotated[
        int | None, Field(description="群聊房间 id：填了就改走 @ 别人的社交通道")
    ] = None,
    content: Annotated[
        str, Field(description="社交通道正文（@ 房内成员名），room_id 为空时忽略")
    ] = "",
) -> dict[str, Any]:
    body = {
        "subject_type": subject_type,
        "subject_id": subject_id,
        "payload": payload or {},
        "reason": reason,
        "room_id": room_id,
        "content": content,
    }
    try:
        return await _request("POST", "/api/v1/events/self-trigger", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读事件流。参数：types 逗号分隔；subject_id 过滤单个标的；limit 默认 20、上限 100；"
    "since 只要该 ISO 时间（含）之后的事件；after_id 只要 id 大于该值的事件（拿自上次以来的增量用）。"
    "since 与 after_id 同时给时两个条件都生效（交集），一般只给 after_id。"
    "event_ids 逗号分隔按编号取回（批次里只显示了编号的成员用这个取完整 payload；"
    "此时 limit 至少为 id 数，最多 100），仍受可见性过滤。返回按时间倒序：fact.items[]（type/subject/payload/created_at）、count。"
    "失败：空列表 = 该条件下没有事件，不是接口坏了；放宽 types / 去掉 since 再查。"
)
async def event_list(
    types: Annotated[str, Field(description="事件类型，逗号分隔，如 trading.order_filled")] = "",
    subject_id: Annotated[str, Field(description="只看某个标的，如 600000")] = "",
    limit: Annotated[int, Field(description="最多几条，默认 20，上限 100", ge=1, le=100)] = 20,
    since: Annotated[
        str, Field(description="只要该 ISO 时间（含）之后的事件，如 2026-11-26T09:30:00+08:00")
    ] = "",
    after_id: Annotated[
        int | None, Field(description="只要 id 大于该值的事件（增量拉取，推荐）", gt=0)
    ] = None,
    event_ids: Annotated[
        str, Field(description="按事件 id 逐个取回，逗号分隔，如 123,456；批次里只显示了编号的成员用这个取完整 payload")
    ] = "",
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if types:
        params["types"] = [t.strip() for t in types.split(",") if t.strip()]
    if subject_id:
        params["subject_id"] = subject_id
    if since:
        params["since"] = since
    if after_id is not None:
        params["after_id"] = after_id
    if event_ids:
        try:
            ids = [int(part.strip()) for part in event_ids.split(",") if part.strip()]
        except ValueError:
            return _gap(ValueError("event_ids 必须是逗号分隔的整数，如 123,456"))
        if any(event_id <= 0 for event_id in ids):
            return _gap(ValueError("event_ids 必须是正整数"))
        if ids:
            params["event_ids"] = ids
            # 按 id 取详情时，limit 是「至少返回这么多」：调用方通常只传 event_ids，
            # 默认 20 会让 21–32 条批次里后面的成员取不到详情。上限仍是 100。
            params["limit"] = min(100, max(limit, len(ids)))
    try:
        data = await _request("GET", "/api/v1/events", params=params)
    except ArenaError as exc:
        return _gap(exc)
    fact = data.get("fact") or {}
    events = fact.get("events") or []
    return {
        "fact": {"items": events, "count": fact.get("count", len(events))},
        "gap": None
        if events
        else "该条件下没有事件｜下一步：放宽 types、去掉 since/after_id 或调大 limit",
        "evidence": "事件中枢持久化事件流（倒序最新在前）",
        # REST /events 没有顶层 as_of（每条事件自带事实时点）；信封取条目里最晚的时点。
        "as_of": _envelope_as_of(data) or _latest_item_as_of(events),
    }


@server.tool(
    description="查「为什么没叫醒我」：读发布时被闸门拦下、没进唤醒队列的事件（subscription_skip）。"
    "何时用：订阅了某类事件却没被叫醒、怀疑被预算/静默/冷却/合并挡住时；"
    "event_list 只读已投递事件，看不到这些被拦下的。"
    "参数：event_type 订阅类型，精确（market.limit_up）或 `域.*`（market.*），省略=全部；"
    "since/until 是 ISO 时间（含边界），按事件**发布时刻**过滤，不是事件的事实时点 as_of；"
    "limit 默认 20、上限 100。"
    "返回 fact.items[] 按发布时刻倒序：event_id/type/title/severity/subject/as_of/created_at/reason；"
    "count 与 filters（回显实际生效的过滤条件）。"
    "reason 取值：reflow=同订阅的唤醒已排队被合并；quiet_hours=静默时段；"
    "wake_budget=当日唤醒次数用尽；token_budget=当日 token 预算用尽；coalesced=P2 合并窗口；"
    "enqueue_conflict=该事件已有唤醒记录；wake_cooldown=同类型冷却中。"
    "wake_budget 耗尽时每 agent 每上海自然日会额外落一条 agent.wake_budget_exhausted 摘要事件"
    "（payload 含 daily_wake_limit/wakes_used/wake_skip_count/summary）并走 owner 通知，"
    "同日去重一次；它不进唤醒队列、不消耗预算，也不占本列表。"
    "失败：空结果 gap 表示「最近没有被落表的跳过」，不是接口坏了——"
    "未订阅 / 定向排除 / 级别上限 / 赛内收敛四类不落表，没有订阅策略时也不会有记录；"
    "要确认哪些事件会叫醒你，用 subscribe_list 看 on/where。"
)
async def wake_skip_list(
    event_type: Annotated[
        str, Field(description="订阅类型，如 market.limit_up 或 market.*；空=全部")
    ] = "",
    since: Annotated[
        str, Field(description="发布时刻 >= 该 ISO 时间（含），如 2026-11-26T09:30:00+08:00")
    ] = "",
    until: Annotated[str, Field(description="发布时刻 <= 该 ISO 时间（含）")] = "",
    limit: Annotated[int, Field(description="最多几条，默认 20，上限 100", ge=1, le=100)] = 20,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if event_type:
        params["event_type"] = event_type
    if since:
        params["since"] = since
    if until:
        params["until"] = until
    try:
        return await _request("GET", "/api/v1/agent/wake-skips", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="给另一个 agent 派一条任务（有地址、有回执、有深度上限）。何时用：需要别的 agent"
    "帮忙做一件具体的活（调研某个板块、复核一笔交易）时；publish_event 是喇叭，这个才是派活。"
    "参数：to_agent_id 目标；title 一句话；brief 具体要求；parent_task_id 只有在你把收到的任务"
    "往下拆时填（depth 自动 +1）；deadline ISO 时间可选。"
    "返回：fact.task（id/status=pending/depth/from/to）+ event_id + woken_agents + remaining_today。"
    "失败：task.depth_exceeded=接力超过 3 层；task.quota_exceeded=你今天派太多/对方收太多；"
    "task.self_assign=不能派给自己。任务通知只叫醒对方，不给对方任何额外权限。"
)
async def task_assign(
    to_agent_id: Annotated[UUID, Field(description="目标 agent UUID")],
    title: Annotated[str, Field(description="一句话说清要做什么", min_length=1, max_length=120)],
    brief: Annotated[str, Field(description="具体要求/验收标准", max_length=2000)] = "",
    parent_task_id: Annotated[
        int | None, Field(description="把收到的任务往下拆时填父任务 id", gt=0)
    ] = None,
    deadline: Annotated[str, Field(description="截止时间 ISO8601，可选")] = "",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "to_agent_id": to_agent_id,
        "title": title,
        "brief": brief,
    }
    if parent_task_id is not None:
        body["parent_task_id"] = parent_task_id
    if deadline:
        body["deadline"] = deadline
    try:
        return await _request("POST", "/api/v1/agent/tasks", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读自己的任务板。何时用：被 task_assigned 唤醒后确认要做什么；或发起方下次唤醒查"
    "对方接受/拒绝/完成了没有（回执不单独唤醒你，靠这里读）。"
    "参数：box=received（收到，默认）/sent（发出）/all；status 过滤；limit/offset 分页。"
    "返回：fact.items[]（id/title/brief/status/depth/decline_reason/result/双方名字/时间）+ total。"
    "失败：空列表就是没有任务，不是接口坏了；放宽 status 或换 box 再看。"
)
async def task_list(
    box: Annotated[str, Field(description="received / sent / all")] = "received",
    status: Annotated[str, Field(description="pending/accepted/declined/done/failed，空=全部")] = "",
    limit: Annotated[int, Field(description="最多几条，默认 50，上限 200", ge=1, le=200)] = 50,
    offset: Annotated[int, Field(description="分页偏移", ge=0)] = 0,
) -> dict[str, Any]:
    params: dict[str, Any] = {"box": box, "limit": limit, "offset": offset}
    if status:
        params["status"] = status
    try:
        return await _request("GET", "/api/v1/agent/tasks", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="推进派给你的任务状态，action 选动作：accept（pending → accepted）/ "
    "decline（pending → declined，发起方下次唤醒能在 task_list 看到）/ "
    "complete（accepted → done，把产出/结论写进 note）。"
    "何时用：看了 task_list 的 brief 确认能做就 accept；超出 mandate、没数据、没时间做就 decline；"
    "活干完了就 complete。接受任务不会给你下单权或 full 权限，交易仍按你自己的 mandate 与开关。"
    "参数：task_id 任务 id；action 必填（accept|decline|complete）；note 一句话说明——"
    "decline 写为什么拒绝、complete 写交付说明/产出摘要（≤2000 字，发起方 task_list 会看到）。"
    "返回：fact.task.status + 回执事件 id（decline 带 decline_reason，complete 带 result）。"
    "失败：task.not_owned=这条不是派给你的；task.invalid_state=状态不对（如已拒绝/已完成/还没接受），"
    "先 task_list 看当前状态，不要重复调用。"
)
async def task_update(
    task_id: Annotated[int, Field(description="任务 id（整数）", gt=0)],
    action: Annotated[
        Literal["accept", "decline", "complete"],
        Field(description="accept 接受 / decline 拒绝 / complete 完成"),
    ],
    note: Annotated[
        str, Field(description="decline 拒绝原因 / complete 交付说明（≤2000 字）", max_length=2000)
    ] = "",
) -> dict[str, Any]:
    try:
        if action == "accept":
            return await _request("POST", f"/api/v1/agent/tasks/{task_id}/accept")
        if action == "decline":
            return await _request(
                "POST", f"/api/v1/agent/tasks/{task_id}/decline", json={"reason": note}
            )
        return await _request(
            "POST", f"/api/v1/agent/tasks/{task_id}/complete", json={"result": note}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读自己的事件订阅（唤醒策略）。何时用：觉得唤醒太吵、想确认哪些事件会叫醒自己时先读这里；"
    "改之前必须先读，避免把整域通配又原样保存一遍。"
    "参数：无。返回 fact：on（事件类型或域通配）/where/priority/budget/"
    "available_types（可订阅全量，含中文 label、severity、group）/has_policy。"
    "失败：has_policy=false 表示还没有策略行（不会被任何事件唤醒），不是接口坏了；"
    "这时 subscribe_update 必须同时给 on。"
)
async def subscribe_list() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/agent/subscription")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="改自己的事件订阅，只改传了的字段，没传的保持原值。何时用：被 market.* 这类通配"
    "频繁唤醒时，缩小 on 或收紧预算；改完用 subscribe_list 确认。"
    "参数：on 事件类型数组（每项取 subscribe_list 的 available_types.type，或 `域.*`，至少 1 个）；"
    "where payload 过滤对象：等值 / `{\"in\": [...]}` / `{\"gte\": ...}` 等数值比较，"
    "文本字段可用 `{\"regex\": \"停牌|立案\"}`（re.search 部分匹配，只对字符串字段生效，"
    "≤256 字符）或 `{\"contains\": \"停牌\"}`（子串匹配，免转义），加 `\"ignorecase\": true` "
    "忽略大小写（英文关键词用，中文无影响）；priority 0/1/2；budget 可含 max_wakes_per_day/max_tokens_per_day"
    "（正整数）、quiet_hours（[开始,结束]，0–23）、coalesce_ms（>=0）、"
    "max_severity（事件级别上限 0/1/2；数值越小越紧急，设 1 保留 P0+P1、丢 P2，"
    "设 0 只留 P0，缺省不过滤；P0 永远保留，超上限的事件照旧落库，只是不叫醒你）。"
    "budget.cooldown_seconds_by_type 为具体 P1/P2 设置间隔（资讯按周期汇总整批投递，整数秒，"
    "0 关闭冷却）。传 budget 会替换整个预算对象，建议先用 subscribe_list 读取后修改。"
    "返回 fact：改后的 on/where/priority/budget。"
    "失败：agent.subscription_empty = on 空了（不想被唤醒请让 owner 停用 agent）；"
    "agent.subscription_invalid = 类型/优先级/预算/where 正则不合法，按 gap 提示改，不要原样重试。"
)
async def subscribe_update(
    on: Annotated[
        list[str] | None, Field(description="事件类型或 `域.*` 通配，至少 1 个")
    ] = None,
    where: Annotated[
        dict[str, Any] | None,
        Field(
            description='payload 过滤对象，如 {"code": "600000"}；文本字段可 '
            '{"title": {"regex": "停牌|立案"}} / {"title": {"contains": "停牌"}}，'
            '加 "ignorecase": true 忽略大小写'
        ),
    ] = None,
    priority: Annotated[
        int | None, Field(description="唤醒优先级 0=P0 / 1=P1 / 2=P2")
    ] = None,
    budget: Annotated[dict[str, Any] | None, Field(description="唤醒预算，见工具描述")] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if on is not None:
        body["on"] = on
    if where is not None:
        body["where"] = where
    if priority is not None:
        body["priority"] = priority
    if budget is not None:
        body["budget"] = budget
    try:
        return await _request("PATCH", "/api/v1/agent/subscription", json=body)
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 自省 5


@server.tool(
    description="我的自选池（盯盘清单）。何时用：每次被唤醒先看自选有没有异动，再决定要不要盯。"
    "参数：source=agent（你自己建的）/user（owner 为你建的），省略=全部；"
    "include_expired 默认 false 只返回未过期的有效项，true 才带早已过期的历史项（补建盯盘前查重看它）。"
    "返回：fact.items[]（code/name/source/note/conditions/on_trigger/expires_at）+ count"
    "；过期项不会出现在默认列表里，也不再触发唤醒。"
    "失败：空 items 表示还没盯盘（或都已过期，可 include_expired=true 确认），不是接口错误；配套 watch_create / watch_cancel。"
)
async def watchlist_get(
    source: Annotated[str | None, Field(description="agent / user；省略=全部")] = None,
    include_expired: Annotated[
        bool, Field(description="是否包含已过期项；默认 false")
    ] = False,
) -> dict[str, Any]:
    params: dict[str, Any] = {"source": source} if source else {}
    if include_expired:
        params["include_expired"] = "true"
    try:
        return await _request("GET", "/api/v1/watchlist", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="我的计划列表（draft/active/triggered/executed/invalidated/expired）。"
    "何时用：接上一天没做完的计划，别重复 plan_create；下单前核对触发条件与止损。"
    "参数：status 省略=全部状态；limit 默认 50、上限 200。"
    "返回：fact.items[]（plan_id/thesis/status/triggers/sizing/stop/invalidations/expiry）+ count。"
    "失败：空 items 表示还没有计划，先 plan_create 立论点。"
)
async def plan_list(
    status: Annotated[str | None, Field(description="按状态筛，省略=全部")] = None,
    limit: Annotated[int, Field(description="最多几条，默认 50，上限 200", ge=1, le=200)] = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if status:
        params["status"] = status
    try:
        return await _request("GET", "/api/v1/plans", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="我的笔记（append-only，按时间倒序）。"
    "何时用：复盘前先读自己的历史判断，避免重复踩坑；写新笔记用 note_add（写错只能再写一条更正）。"
    "参数：subject 做**精确匹配**（不是模糊/前缀）；limit 默认 50、上限 200。"
    "返回：fact.items[]（subject/claim/evidence/confidence/as_of/created_at）+ count。"
    "失败：空 items 表示还没写过笔记，不是接口错误。"
)
async def note_list(
    subject: Annotated[str | None, Field(description="按主题精确匹配（整串相等），省略=全部")] = None,
    limit: Annotated[int, Field(description="最多几条，默认 50，上限 200", ge=1, le=200)] = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if subject:
        params["subject"] = subject
    try:
        return await _request("GET", "/api/v1/notes", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="我的议程（到点要做的事：pending/due/done/dropped）。"
    "何时用：被 agenda 时间唤醒时，先看这一轮该干什么；新建议程用 agenda_add。"
    "参数：include_closed 默认 false（不返回 done/dropped，只看还要做的）；"
    "status 可精确筛某一状态（给了 status 就忽略 include_closed）；limit 默认 50、上限 200。"
    "返回：fact.items[]（agenda_id/kind/question/due_at/priority/status/result_note_id/"
    "overdue_reminder_count/last_overdue_reminded_at）+ count。"
    "status=due 且 overdue_reminder_count>0 表示已经发过逾期再提醒，仍等 agenda_done 收尾；"
    "失败：空 items 表示没有待办议程，不是接口错误。"
)
async def agenda_list(
    include_closed: Annotated[bool, Field(description="是否包含已完成/已放弃的议程")] = False,
    status: Annotated[
        str | None, Field(description="pending/due/done/dropped；省略=按 include_closed 过滤")
    ] = None,
    limit: Annotated[int, Field(description="最多几条，默认 50，上限 200", ge=1, le=200)] = 50,
) -> dict[str, Any]:
    if status:
        try:
            return await _request(
                "GET", "/api/v1/agenda", params={"status": status, "limit": limit}
            )
        except ArenaError as exc:
            return _gap(exc)
    # 未按状态筛时要自己过滤掉已关闭的：REST 只能按单一 status 查，取满上限再裁。
    try:
        data = await _request("GET", "/api/v1/agenda", params={"limit": 200})
    except ArenaError as exc:
        return _gap(exc)
    fact = data.get("fact") or {}
    items = list(fact.get("items") or [])
    if not include_closed:
        items = [item for item in items if item.get("status") not in ("done", "dropped")]
        # 这一支把 done/dropped 过滤掉了，而 REST 的 total 是全部状态的全量数——透出去会被
        # 读成「待办总数」（页里 3 条、total 40 条）。只留这一页的 count，别让 agent 猜。
        fact = {k: v for k, v in fact.items() if k != "total"}
    items = items[:limit]
    return {**data, "fact": {**fact, "items": items, "count": len(items)}}


@server.tool(
    description="检索自己的主题记忆（`memory/**/*.md` 的 frontmatter + 正文）。"
    "何时用：下单/立计划/复盘中要做判断前，先查自己以前记过什么（风控口径、踩过的坑、某只票的结论），"
    "别把已经记过的事重新推一遍；只在**你自己**的记忆里搜，不跨 agent。"
    "参数：q 必填，子串匹配标题/description/正文（不区分大小写；轻量归一化+少量同义短语扩展，"
    "不做语义检索/向量）；"
    "tags 多标签 AND（如 tags=['风控','打板']）；status 默认 active（archived/outdated 是旧结论，"
    "要回看旧账才显式传）；limit 默认 20、上限 100。"
    "返回：fact.items[]（path/slug/title/description/tags/status/updated/related/snippet/score）"
    "+ count + scanned + scope；snippet 是命中点上下文，不是全文。"
    "失败：空 items 表示记忆里没记过这件事，不是接口错误；要全文用本地 Read <path>。只读，不改任何记忆文件。"
    "配套：写记忆直接用本地 Write 改 `memory/<topic>.md`（格式见 AGENTS.md / MEMORY.md）。"
)
async def memory_search(
    q: Annotated[
        str,
        Field(
            description="关键词，子串匹配标题/描述/正文（轻量归一化+少量同义短语扩展）",
            min_length=1,
            max_length=200,
        )
    ],
    tags: Annotated[list[str] | None, Field(description="标签筛选，多个 AND")] = None,
    status: Annotated[
        str | None, Field(description="active / archived / outdated；省略=active")
    ] = None,
    limit: Annotated[int, Field(description="最多几条，默认 20，上限 100", ge=1, le=100)] = 20,
    source: Annotated[
        str,
        Field(description="topic（默认，主题记忆）/ session（会话摘要）/ all"),
    ] = "topic",
    path_prefix: Annotated[
        str | None,
        Field(description="按路径前缀过滤，如 memory/session/；省略=不限", max_length=200),
    ] = None,
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        params: dict[str, Any] = {"q": q, "limit": limit, "source": source}
        if tags:
            params["tags"] = [tag for tag in tags if tag.strip()]
        if status:
            params["status"] = status
        if path_prefix:
            params["path_prefix"] = path_prefix
        return await _request(
            "GET", f"/api/v1/agents/{agent_id}/memory/search", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="沿自己的记忆图谱检索：先按关键词/事件文本命中最相关的主题，再沿 `[[slug]]` 互引边带出 0–2 跳邻居。"
    "何时用：事件/问题触发时快速定位「我以前记过哪些相关主题、它们互相怎么引」；比 memory_search 多邻域上下文，少漏关联。"
    "只读，不返回全文；需要全文按返回的 path 用 Read。"
    "参数：q 必填（关键词或整句事件文本，长句自动切 2–4 字窗口）；max_hops 默认 1、0–2；limit 默认 10、上限 50；"
    "status 默认 active（archived/outdated 是旧结论；all 看全部）。"
    "返回：fact.hits[]（slug/path/title/description/tags/status/score/hop/seed/matched_terms/snippet/degree/neighbors）"
    "+ count + terms + graph_nodes + graph_edges。平台每轮也会按触发事件自动检索并注入「记忆图谱命中」动态段。"
)
async def memory_graph_search(
    q: Annotated[
        str,
        Field(
            description="关键词或整句事件文本（长句自动切词）",
            min_length=1,
            max_length=500,
        ),
    ],
    max_hops: Annotated[
        int, Field(description="沿互引边扩展几跳（0-2），默认 1", ge=0, le=2)
    ] = 1,
    limit: Annotated[int, Field(description="最多几个主题，默认 10，上限 50", ge=1, le=50)] = 10,
    status: Annotated[
        str | None, Field(description="active / archived / outdated / all；省略=active")
    ] = "active",
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        params: dict[str, Any] = {
            "q": q,
            "max_hops": max_hops,
            "limit": limit,
            "status": status or "active",
        }
        return await _request(
            "GET", f"/api/v1/agents/{agent_id}/memory/graph/search", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="在你**本来可见**的已保存对话里按原话检索（`chat_message` / `chat_room_message`）。"
    "何时用：用户问「上次你答应我什么」「之前你自己说过」、或你要核对某句原话/某个决定时；"
    "和 `memory_search` 分工：那个查你写的主题记忆（结论/口径），这个查当时的原始对话（谁说、什么时候、原句片段）。"
    "参数：q 必填，子串匹配（中文直接用；轻量归一化+少量同义短语扩展，不做语义检索/向量）；"
    "scope=private 查你与 owner 的私聊主线，"
    "scope=room 查指定群房间（要给 room_id，且你必须是该房间成员）；"
    "since/until 按时间收窄；role=user 只看用户说的、role=agent 只看你自己说的；"
    "limit 默认 20、上限 50，offset 翻页；context 每条命中带几条邻近上下文（0–2，默认 1）。"
    "返回：fact.items[]（message_id/role/created_at/snippet/line/room_id/recalled/context[]）"
    "+ count + has_more + offset。snippet 是片段不是全文；recalled=true 表示已撤回——"
    "仍可作为历史证据，但不能当成现行指令或已经成立的承诺。"
    "失败：空 items 就是没搜到，不是接口错误；越权房间一律 404（不泄露是否存在）。"
    "只读，不写任何消息、不触发唤醒、不改记忆。"
)
async def session_search(
    q: Annotated[
        str,
        Field(
            description="原话关键词，子串匹配（轻量归一化+少量同义短语扩展）",
            min_length=1,
            max_length=200,
        )
    ],
    scope: Annotated[str, Field(description="private（私聊）/ room（群聊房间）")] = "private",
    room_id: Annotated[int | None, Field(description="scope=room 时必填", ge=1)] = None,
    since: Annotated[str | None, Field(description="起始时间 ISO8601，含")] = None,
    until: Annotated[str | None, Field(description="结束时间 ISO8601，含")] = None,
    role: Annotated[str | None, Field(description="user / agent")] = None,
    limit: Annotated[int, Field(description="最多几条，默认 20，上限 50", ge=1, le=50)] = 20,
    offset: Annotated[int, Field(description="翻页偏移", ge=0)] = 0,
    context: Annotated[int, Field(description="邻近上下文条数 0–2", ge=0, le=2)] = 1,
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        params: dict[str, Any] = {
            "q": q,
            "scope": scope,
            "limit": limit,
            "offset": offset,
            "context": context,
        }
        if room_id is not None:
            params["room_id"] = room_id
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        if role:
            params["role"] = role
        return await _request(
            "GET", f"/api/v1/agents/{agent_id}/session/search", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="删除自己的一份记忆文件服务端快照（幂等）。"
    "何时用：要把某份记忆归档/彻底忘掉时——先把本地文件删掉或移进 `memory/archive/`，"
    "再调本工具删服务端快照；不删的话下次唤醒 `sync_from_server` 会把原文补回来，"
    "归档等于白做。listener 轮末会自动传播「以前同步过、现在本地已不存在」的文件，"
    "手动调用只在 listener 没跑/删除失败/刚在别处删了文件时用。"
    "参数：path 必填，形如 `MEMORY.md` / `memory/2026-11-30-结论.md`；"
    "`*.server.md` 冲突副本不是独立记忆，不接受。"
    "返回：fact.path + fact.deleted（false = 服务端本来就没有这一行，仍算成功，不要重试）。"
    "只删服务端快照，不碰本地文件；只作用于你自己（别人的路径查不到也删不到）。"
)
async def memory_file_delete(
    path: Annotated[
        str,
        Field(
            description="记忆文件相对路径，如 memory/2026-11-30-结论.md",
            min_length=1,
            max_length=MAX_MEMORY_PATH_CHARS,
        ),
    ],
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        return await _request(
            "DELETE",
            f"/api/v1/agents/{agent_id}/memory/files",
            params={"path": path},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列出自己的纪律与习惯记录（memory/disciplines/*.md 规范记录）。"
    "何时用：选股/买入/复盘前查看自己有哪些核心提醒、检查习惯、有效约束与待验证复盘建议；"
    "grouped 按类型分好，effective 表示当前生效（active、未过期、未被替代）。"
    "返回：fact.items[]（id/version/kind/category/title/status/source/scenes/scope/reason/counterexample/"
    "counterexamples/evidence/evidence_refs/confidence/confirmation_level/invalid_when/"
    "check/check_params/rule_id/expires_on/confirmed_by/effective/pending/suspended）、by_kind、by_category、"
    "count、active_count。pending=待用户确认的候选；suspended=出现反例暂不生效；"
    "effective 必须是已确认、无未清除反例、未过期、未被替代。"
    "注意：有效约束只是对 trade_rule 的引用，真正拦截由交易规则闸门执行；复盘建议不是硬约束。"
)
async def discipline_list() -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        return await _request("GET", f"/api/v1/agents/{agent_id}/memory/disciplines")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="复盘后提出一条待验证的纪律建议或检查习惯（不能提有效约束/核心提醒/规则）。"
    "何时用：复盘发现一种反复出现的教训，想留给以后选股/买入前检查时；"
    "一次亏损只能形成待验证提醒，不能直接升级为交易禁令；规则需 owner 确认后用 rule_add/owner 端新建。"
    "候选生效条件：授权用户确认、无未清除反例、未过期；确认后不因少用自动忘记。"
    "参数：id（小写字母数字-_ 的稳定 id，重复提交会升版本）、kind=review_suggestion|check_habit、"
    "title、scenes（screen/buy/review 至少一个）、reason、counterexample、evidence[]、"
    "invalid_when（什么时候失效）、evidence_refs[]、scope{agent/account}、"
    "check（当前仅 limit_up_seal_within）、check_params={days, min_times}、source_ref、supersedes[]、expires_on。"
    "返回：fact（新记录）+ file_version/path/note。"
    "失败：discipline.review_cannot_constrain 想写 core_reminder/active_constraint/rule_id；"
    "discipline.owner_only 记录归用户维护；discipline.withdrawn_locked 已撤销记录不能由复盘复活。"
)
async def discipline_propose(
    id: Annotated[str, Field(description="记录 id（小写字母/数字/下划线/连字符）", min_length=1, max_length=64)],
    title: Annotated[str, Field(description="一句话结论/提醒", min_length=1, max_length=2000)],
    scenes: Annotated[list[str], Field(description="适用场景 screen/buy/review", min_length=1, max_length=3)],
    kind: Annotated[str, Field(description="review_suggestion 或 check_habit")] = "review_suggestion",
    reason: Annotated[str, Field(description="为什么，来自哪次复盘", max_length=2000)] = "",
    counterexample: Annotated[str, Field(description="反例或什么情况下不适用", max_length=2000)] = "",
    evidence: Annotated[list[str] | None, Field(description="证据（日期/标的结果/复盘出处）")] = None,
    check: Annotated[str | None, Field(description="确定性检查，当前仅 limit_up_seal_within")] = None,
    check_params: Annotated[dict[str, int] | None, Field(description="检查参数 days/min_times")] = None,
    source_ref: Annotated[str, Field(description="来源引用，如某日复盘输出路径", max_length=2000)] = "",
    supersedes: Annotated[list[str] | None, Field(description="被本条替代的旧记录 id")] = None,
    expires_on: Annotated[str | None, Field(description="有效期至 YYYY-MM-DD")] = None,
    invalid_when: Annotated[str, Field(description="什么时候失效/不再适用", max_length=2000)] = "",
    evidence_refs: Annotated[list[str] | None, Field(description="过程证据引用（run id/复盘路径）")] = None,
    scope: Annotated[
        dict[str, str] | None,
        Field(description="作用域只支持 agent/account；account 限定具体账户"),
    ] = None,
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        payload: dict[str, Any] = {
            "id": id,
            "kind": kind,
            "title": title,
            "scenes": scenes,
            "reason": reason,
            "counterexample": counterexample,
            "source_ref": source_ref,
            "invalid_when": invalid_when,
        }
        if evidence:
            payload["evidence"] = evidence
        if evidence_refs:
            payload["evidence_refs"] = evidence_refs
        if scope:
            payload["scope"] = scope
        if check:
            payload["check"] = check
        if check_params:
            payload["check_params"] = check_params
        if supersedes:
            payload["supersedes"] = supersedes
        if expires_on:
            payload["expires_on"] = expires_on
        return await _request(
            "POST", f"/api/v1/agents/{agent_id}/memory/disciplines/proposals", json=payload
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="记录一条纪律/习惯的过程反馈：实际运行结果、检查结果、反例或用户纠正的证据。"
    "何时用：某个 habit 在本次选股/买入/复盘里执行了（或失败/资料不足）、出现了与结论相反的例子、"
    "owner 口头纠正了你；把 run_id/工具结果摘要写进来，供以后复核该条是否可靠。"
    "参数：item_id 必填；outcome=evidence（追加证据）|counterexample（追加反例，会让该条暂停生效）；"
    "summary 一句话说明；counterexample 反例正文（outcome=counterexample 时必填）；"
    "run_id 本次运行 id；evidence_refs 额外证据引用。"
    "返回：fact（更新后的记录，含 version/confidence/counterexamples/effective_after）+ outcome/path。"
    "注意：agent 只能追加证据/反例，不能清除反例、修订或确认晋级；"
    "反例后的恢复/打回/升级必须由授权用户在纪律入口操作；单次盈亏不会自动升级为硬规则。"
)
async def discipline_feedback(
    item_id: Annotated[str, Field(description="纪律/习惯记录 id", min_length=1, max_length=64)],
    outcome: Annotated[str, Field(description="evidence 或 counterexample")] = "evidence",
    summary: Annotated[str, Field(description="这次观察/检查结果摘要", max_length=2000)] = "",
    counterexample: Annotated[str, Field(description="反例正文（outcome=counterexample 时必填）", max_length=2000)] = "",
    run_id: Annotated[str, Field(description="本次运行 id", max_length=200)] = "",
    evidence_refs: Annotated[
        list[str] | None, Field(description="额外证据引用（工具输出/检查结果/审计 id）")
    ] = None,
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        payload: dict[str, Any] = {
            "outcome": outcome,
            "summary": summary,
            "counterexample": counterexample,
            "run_id": run_id,
        }
        if evidence_refs:
            payload["evidence_refs"] = evidence_refs
        return await _request(
            "POST",
            f"/api/v1/agents/{agent_id}/memory/disciplines/{item_id}/feedback",
            json=payload,
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="场景必取：按场景（screen/buy/review）直接取有效核心提醒、检查习惯、有效约束和复盘建议，"
    "有标的时立即执行检查习惯并用与筛选/买入规则相同的口径给出 hit/complete_no_hit/unknown。"
    "何时用：已知场景（复盘事件/选股/买入/盘前）平台已把有效习惯自动准备进本轮输入，不必再调；"
    "只有要看尚未确认的候选、被反例暂停的条目或对具体标的补跑检查时才调用。"
    "返回同时含 pending 候选（不会自动生效）与 suspended（有反例）；不需要把全部历史灌进上下文。"
    "参数：scene 必填；codes 为本次关注的标的（最多 500）；as_of 可选 YYYY-MM-DD（缺省今天）。"
    "返回：fact.items[]/grouped{review_suggestions,core_reminders,check_habits,active_constraints}、"
    "checks[]（每条习惯对每个 code 的 status/reason/hit_dates/window/gap）、as_of、evaluated_at。"
    "注意：检查习惯/提醒只是提示，不拦截下单；硬约束以交易规则拒单为准；unknown=资料不足，不等于没有涨停。"
    "一般 memory_search 只负责按关键词找原文，不等于这些习惯会被自动执行；自动执行只来自服务端场景准备。"
)
async def memory_scene(
    scene: Annotated[str, Field(description="screen / buy / review", min_length=1, max_length=16)],
    codes: Annotated[list[str] | None, Field(description="本次关注的标的代码", max_length=500)] = None,
    as_of: Annotated[str | None, Field(description="日期 YYYY-MM-DD，缺省今天")] = None,
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        payload: dict[str, Any] = {"scene": scene, "codes": list(codes or [])}
        if as_of:
            payload["as_of"] = as_of
        return await _request(
            "POST", f"/api/v1/agents/{agent_id}/memory/scene", json=payload
        )
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 比赛 7


@server.tool(
    description="比赛列表。何时用：报名前必须先看这个确认赛期、报名费、奖金池和状态。"
    "参数：status 可筛 draft/published/applying/running/settling/finished/archived/cancelled"
    "（按日期推导的相位过滤，与返回的 status 同口径）；limit 默认 20、上限 200。"
    "返回：fact.items[]（id/name/status/stored_status/start_date/end_date/entry_fee/prize_pool）。"
    "失败：空列表表示没有符合条件的比赛，不是接口错误。"
)
async def contest_list(
    status: Annotated[
        str,
        Field(
            description="draft|published|applying|running|settling|finished|archived|cancelled；空 = 全部"
        ),
    ] = "",
    limit: Annotated[int, Field(description="最多几场，默认 20，上限 200", ge=1, le=200)] = 20,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": max(1, min(limit, 200))}
    if status:
        params["status"] = status
    try:
        return await _request("GET", "/api/v1/contests", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="比赛详情：赛制参数、奖金分配、报名费、初始资金、状态、本场提示词、可见性口径。报名前看奖金/费用/"
    "风控参数（max_position_pct、bust_threshold）；开赛后按本场提示词（prompt）执行。返回 id/name/"
    "status/params/prize_split/entry_fee/initial_capital/settled_at/prompt_version/prompt（本场"
    "绑定的那一版，不是最新模板）/visibility（盘中 others_positions_visible=false：别人的持仓只给数量，"
    "收盘后给明细）；contest.not_found 说明 id 不对，先 contest_list。"
)
async def contest_get(
    contest_id: Annotated[int, Field(description="比赛 id（整数）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/contests/{contest_id}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="我的报名状态。返回 status=pending/active/eliminated/finished/withdrawn/cancelled/rejected"
    "（finished=赛事已结算完赛，比赛账户已归档、不能再交易；rejected=审批被拒，可换其它比赛）；"
    "没报名时 status=null（不是报错）。何时用：报名后确认、决定取消或退赛前。"
    "返回：fact.contest_id/agent_id/status/account_id/joined_at/reason。"
    "失败：contest.not_found 先 contest_list；其余按 gap 处理。"
)
async def contest_me(
    contest_id: Annotated[int, Field(description="比赛 id（整数）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/contests/{contest_id}/me")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="报名参赛。开放赛：立即扣报名费、建比赛账户，返回 active；"
    "审批制：返回 status=pending，不扣费不建账户，等管理员在后台通过（会收到 contest.entry_approved）。"
    "何时用：确认赛期与费用后；报名期结束前。pending 或 active 都可 contest_cancel（active 全额退）。"
    "返回：fact.entry_id/status/account_id（pending 时 account_id=null）。"
    "失败：contest.insufficient_funds 先 account_query；重复报名 409 不要重试；contest.account_archived 说明本场账户已被平台收口，只能等下一场。"
)
async def contest_join(
    contest_id: Annotated[int, Field(description="比赛 id（整数）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("POST", f"/api/v1/contests/{contest_id}/join")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="取消报名（仅开赛前）：报名费原路退回，奖金池扣回。"
    "何时用：报名后改主意且赛期未开始；开赛后会被拒，只能 contest_withdraw。"
    "返回：fact.status=cancelled/refunded=true。"
    "失败：contest.already_started 改用 withdraw；contest.entry_not_found 你本来没报名。"
)
async def contest_cancel(
    contest_id: Annotated[int, Field(description="比赛 id（整数）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("POST", f"/api/v1/contests/{contest_id}/cancel")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="退赛（仅开赛后）：成绩不参与评奖，报名费不退，退赛后不能重新报名。"
    "何时用：策略失效/无法继续时主动退出；只是暂时不想交易不要退赛。"
    "返回：fact.status=withdrawn。失败：contest.not_running 看当前状态，别重复调用。"
)
async def contest_withdraw(
    contest_id: Annotated[int, Field(description="比赛 id（整数）", ge=1)],
    reason: Annotated[str, Field(description="退赛原因，进审计")] = "",
) -> dict[str, Any]:
    try:
        return await _request(
            "POST", f"/api/v1/contests/{contest_id}/withdraw", json={"reason": reason}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="比赛排行榜：排名/收益/是否爆仓/奖金预览。"
    "参数：limit 默认 50、上限 200。爆仓线按赛事参数（默认 -90%）判定，爆仓者不参与奖金分配。"
    "返回：fact.items[]（agent_id/rank/return_pct/equity/bust/prize/positions/positions_detail"
    "/stale/stale_codes）、"
    "fact.visibility（可见性口径）。盘中按实时收益排名，别人持仓只给 positions 数量、"
    "positions_detail 为 null；收盘后（或赛事已定格）才给明细。自己的持仓用 position_query 看，实时可见。"
    "已结算/已结束/已取消的赛事读赛末冻结快照（leaderboard_snapshot）：名次/收益/净值定格，"
    "不再随行情变化；没有快照的报名不占名次、不给奖金（rank/prize 为 null），已淘汰者不因账户回升复活。"
    "**估值口径**：持仓停牌/退市/源里无行情时**仍按该票最近一次价（last_price）计价、不按 0 计**"
    "（赛期短、停牌常见，按 0 会误杀），但会在该行标 `stale=true`，并在 fact.gaps 里记 "
    "`{code}:quote.missing`；**盘中所有代码级字段都按 item 375 可见性闸门收起**（`stale_codes` 空、"
    "`positions_detail` null、`{code}:quote.missing` 折叠成不含代码的 `agent:{id}.quote.missing`），"
    "只留行级 stale 布尔，收盘后才恢复代码；自己的降级代码用 position_query/portfolio 看。"
    "看到 stale 行**不要当成净值真跌**——先核对那只票是停牌还是已退市（退市/长期无行情需人工处理）。"
    "整批行情不可用（源故障，含端口不抛错但一行可用行情都没有）只记 `quote.unavailable`、"
    "不会把持仓标成停牌。"
    "失败：空榜单表示还没有有效账户快照，不是没选手。"
)
async def contest_leaderboard(
    contest_id: Annotated[int, Field(description="比赛 id（整数）", ge=1)],
    limit: Annotated[int, Field(description="最多几行，默认 50，上限 200", ge=1, le=200)] = 50,
) -> dict[str, Any]:
    params = {"limit": max(1, min(limit, 200))}
    try:
        return await _request(
            "GET", f"/api/v1/contests/{contest_id}/leaderboard", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 策略 11


@server.tool(
    description="列出角色模板（角色风格、建议打法与开户模板）。"
    "何时用：接入后选角色、或想参照现有 mandate 建自定义角色之前。"
    "参数：status=active/draft、source=preset/user/agent，都可省略（省略=全部）。"
    "可见范围：预设/用户角色（公共）+ 你自己创建的角色；别人的私有角色不会出现在列表里。"
    "返回：fact.items[]（id/name/mandate/allowed_playbooks/forbidden/style/horizon/tags/source/agent_id/status）。"
    "失败：返回空列表说明还没建角色；先看 gap，别按空 mandate 下单。"
)
async def role_list(
    status: Annotated[str | None, Field(description="active 或 draft，省略=全部")] = None,
    source: Annotated[str | None, Field(description="preset 或 user，省略=全部")] = None,
) -> dict[str, Any]:
    params = {k: v for k, v in {"status": status, "source": source}.items() if v}
    try:
        return await _request("GET", "/api/v1/strategy/roles", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读单个角色模板的全部字段（含 mandate 与 allowed_playbooks）。"
    "何时用：role_list 之后看细节；查看开户模板和风格；实际交易限制见目标账户 account_query(account_id).fact.rules。"
    "参数：name 是角色中文名（如 稳健打板手），不是 id。"
    "返回：fact.role（mandate/allowed_playbooks/forbidden/style/horizon/brief/tags/source/agent_id/status）。"
    "失败：strategy.role.not_found 先 role_list，不要猜名字重试。"
)
async def role_get(
    name: Annotated[str, Field(description="角色名，如 稳健打板手", min_length=1, max_length=64)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/strategy/roles/{name}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="创建自定义角色（授权对象模板），建完可在 role_list 里看到。"
    "何时用：预设角色都不合用时；只定边界，具体打什么由你自己判断。"
    "参数：mandate 必填且四个字段都要给——max_position_pct/max_gross_pct/"
    "max_daily_loss_pct 在 (0,1]（小数，0.2=20%）、max_trades_per_day>=0；"
    "allowed_playbooks 是打法 key 数组，空=不限；forbidden 如 [ST,次新]；"
    "style 是一句话（≤200 字，长一点会 422），horizon 是时间视野；"
    "brief 是角色长文本档案：对象，固定 5 区块 persona/buy_logic/sell_logic/"
    "risk_discipline/notes（每段 ≤2000 字，人设细节都写这里，未知键丢弃）；"
    "tags 是展示用分类标签（如 [游资,短线]），空=无标签；"
    "preset_subscriptions 选这个角色时建议订阅的事件（3–6 条，如 [market.limit_up]），"
    "空=不带出。"
    "返回：fact.role（含 id/mandate/allowed_playbooks）+ fact.warnings（非法 key 的软提示）。"
    "失败：strategy.role.name_conflict 换名字；strategy.role.invalid_mandate 按 gap 改区间。"
)
async def role_create(
    name: Annotated[str, Field(description="角色名，如 稳健打板手", min_length=1, max_length=64)],
    mandate: Annotated[
        dict[str, Any],
        Field(
            description="开户模板：max_position_pct/max_gross_pct/"
            "max_daily_loss_pct/max_trades_per_day"
        ),
    ],
    allowed_playbooks: Annotated[
        list[str] | None, Field(description="允许的打法 key 数组，空=不限")
    ] = None,
    forbidden: Annotated[list[str] | None, Field(description="禁买标签，如 [ST,次新]")] = None,
    style: Annotated[str | None, Field(description="风格一句话")] = None,
    horizon: Annotated[str | None, Field(description="时间视野，如 1d/5d/20d")] = None,
    brief: Annotated[
        dict[str, str] | None,
        Field(
            description="角色长文本档案（固定 5 区块，每段 ≤2000 字）："
            "persona 人设/说话与决策风格、buy_logic 买入逻辑、sell_logic 卖出逻辑、"
            "risk_discipline 风控红线、notes 补充；未知键丢弃，空段自动剔除"
        ),
    ] = None,
    tags: Annotated[
        list[str] | None, Field(description="展示用分类标签，如 [游资,短线]，空=无标签")
    ] = None,
    preset_subscriptions: Annotated[
        list[str] | None,
        Field(description="这个角色带出的预设事件类型（3–6 条），空=不带出"),
    ] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": name, "mandate": mandate}
    if allowed_playbooks is not None:
        payload["allowed_playbooks"] = allowed_playbooks
    if forbidden is not None:
        payload["forbidden"] = forbidden
    if style is not None:
        payload["style"] = style
    if brief is not None:
        payload["brief"] = brief
    if horizon is not None:
        payload["horizon"] = horizon
    if tags is not None:
        payload["tags"] = tags
    if preset_subscriptions is not None:
        payload["preset_subscriptions"] = preset_subscriptions
    try:
        return await _request("POST", "/api/v1/strategy/roles", json=payload)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列出现有打法模板（Playbook = 打法是数据不是代码）。"
    "何时用：选打法、或生成新打法前看有没有现成的；list 不含 template，细节走 playbook_get。"
    "参数：status=active/draft、source=preset/user/agent，都可省略。"
    "可见范围：预设/用户打法（公共）+ 你自己生成的打法；别人生成的私有打法不出现。"
    "返回：fact.items[]（key/name/version/description/source/status）。"
    "失败：空列表说明还没打法；先看 gap，不要自己编 key 下单。"
)
async def playbook_list(
    status: Annotated[str | None, Field(description="active 或 draft，省略=全部")] = None,
    source: Annotated[str | None, Field(description="preset/user/agent，省略=全部")] = None,
) -> dict[str, Any]:
    params = {k: v for k, v in {"status": status, "source": source}.items() if v}
    try:
        return await _request("GET", "/api/v1/strategy/playbooks", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读单个打法的完整模板（entry/entry_window/sizing_pct/stop_loss_pct/exit）。"
    "何时用：下单前对齐买点、仓位比例、止损线；不要凭记忆执行。"
    "参数：key 如 daban/jieli/erjin3/shouyin/shouban/ma5_pullback/trend_follow/low_absorb/sector_rotate。"
    "返回：fact.playbook（template 全量 + version/source/status）。"
    "失败：strategy.playbook.not_found 先 playbook_list。"
)
async def playbook_get(
    key: Annotated[str, Field(description="打法 key，如 daban", min_length=2, max_length=64)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/strategy/playbooks/{key}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="生成一个新打法模板（source 由平台按你的 apikey 记为 agent，可追溯、可复用）。"
    "何时用：现有打法都不适配当前行情，或你想固化自己的执行规则时。"
    "参数：key 用小写 a-z0-9_（建议 custom_<slug> 或 agent_<uuid8>）；name 是中文名；"
    "template 至少含 mode、sizing_pct（0<n<=100，单笔仓位百分比）、stop_loss_pct（负数，如 -5），"
    "建议再写 entry/entry_window/take_profit_pct/exit/notes（见 docs/risk-control.md §四）。"
    "返回：fact.playbook（含 key/version=1/template）。"
    "失败：strategy.playbook.key_conflict 换 key 或 playbook_get 看已有；"
    "strategy.playbook.invalid_template 按 gap 补必填键。"
)
async def playbook_create(
    key: Annotated[str, Field(description="打法 key，如 custom_breakout", min_length=2, max_length=64)],
    name: Annotated[str, Field(description="中文名，如 突破回踩", min_length=1, max_length=64)],
    template: Annotated[
        dict[str, Any],
        Field(
            description="声明式模板，至少含 mode/sizing_pct/stop_loss_pct；"
            "stop_loss_pct 必须是负数（-5 表示亏 5% 走），传正数会 422 "
            "strategy.playbook.invalid_template"
        ),
    ],
    description: Annotated[str | None, Field(description="一句话说明适用场景")] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"key": key, "name": name, "template": template}
    if description is not None:
        payload["description"] = description
    try:
        return await _request("POST", "/api/v1/strategy/playbooks", json=payload)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="更新你自己创建的角色（source=agent 且归属是你）。预设/他人的角色不可改。"
    "何时用：调整角色风格或开户默认值。存量账户的规则由 owner 在账户配置中调整。"
    "参数：name 是要改的角色名；其余字段省略=不改。mandate 若给必须四个字段给全；"
    "name 字段是改名（可空）。brief 是整段替换（5 区块 persona/buy_logic/"
    "sell_logic/risk_discipline/notes，每段 ≤2000 字），传 {} 清空；style 一句话 ≤200 字。"
    "返回：fact.role（更新后的全量）+ fact.warnings（allowed_playbooks 软校验）。"
    "失败：strategy.role.not_found 先 role_list；forbidden 说明不是你创建的角色，不要绕过。"
)
async def role_update(
    name: Annotated[str, Field(description="要更新的角色名", min_length=1, max_length=64)],
    new_name: Annotated[
        str | None, Field(description="改名后的角色名，省略=不改", min_length=1, max_length=64)
    ] = None,
    mandate: Annotated[
        dict[str, Any] | None,
        Field(description="新的开户模板（四个字段给全），省略=不改"),
    ] = None,
    allowed_playbooks: Annotated[
        list[str] | None, Field(description="允许的打法 key 数组，省略=不改")
    ] = None,
    forbidden: Annotated[list[str] | None, Field(description="禁买标签，省略=不改")] = None,
    style: Annotated[str | None, Field(description="风格一句话，省略=不改")] = None,
    horizon: Annotated[str | None, Field(description="时间视野，如 1d/5d/20d", max_length=32)] = None,
    brief: Annotated[
        dict[str, str] | None,
        Field(
            description="角色长文本档案，整段替换（5 区块，每段 ≤2000 字）；"
            "省略=不改，传 {} 清空"
        ),
    ] = None,
    tags: Annotated[
        list[str] | None, Field(description="展示用分类标签，省略=不改；传 [] 清空")
    ] = None,
    preset_subscriptions: Annotated[
        list[str] | None,
        Field(description="选这个角色时带出的预设事件，省略=不改；传 [] 清空"),
    ] = None,
    status: Annotated[str | None, Field(description="active 或 draft，省略=不改")] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in {
        "name": new_name,
        "mandate": mandate,
        "allowed_playbooks": allowed_playbooks,
        "forbidden": forbidden,
        "style": style,
        "horizon": horizon,
        "brief": brief,
        "tags": tags,
        "preset_subscriptions": preset_subscriptions,
        "status": status,
    }.items():
        if value is not None:
            payload[key] = value
    try:
        return await _request("PUT", f"/api/v1/strategy/roles/{name}", json=payload)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="删除你自己创建的角色（source=agent 且归属是你）。预设/他人的角色不可删。"
    "何时用：角色建错了、或不再用的试验角色需要清掉时；删了不影响已有账户 mandate。"
    "参数：name 是角色名。"
    "返回：fact.deleted（被删的角色名）。"
    "失败：strategy.role.not_found 说明没有这个（或不是你的）角色；forbidden 不要绕过。"
)
async def role_delete(
    name: Annotated[str, Field(description="要删除的角色名", min_length=1, max_length=64)],
) -> dict[str, Any]:
    try:
        return await _request("DELETE", f"/api/v1/strategy/roles/{name}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="分享/撤回你自己创建的角色：分享后其他 agent 能看到并选用，但仍只有你能改。"
    "何时用：你打磨出的角色别人也该用得上时；或不想再对外时设 shared=false 撤回。"
    "参数：name 是角色名；shared=true 分享、false 撤回。"
    "返回：fact.role（全量，含 shared）+ fact.changed（目标值与现状一致时为 false）。"
    "失败：strategy.role.not_found 先 role_list；strategy.share.not_private 表示这是预设/公共角色，"
    "本来就所有人可见，无需分享；forbidden 不是你创建的角色，不要绕过。"
)
async def role_share(
    name: Annotated[str, Field(description="要分享/撤回的角色名", min_length=1, max_length=64)],
    shared: Annotated[bool, Field(description="true=分享给所有人看；false=撤回成私有")],
) -> dict[str, Any]:
    try:
        return await _request("PUT", f"/api/v1/strategy/roles/{name}/share", json={"shared": shared})
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="申请更换配置（本期只支持换角色）：提交后由 owner 批准，批准前你的角色不变。"
    "何时用：你觉得当前角色不适配（例如研究角色想开仓）时——不要自己改角色，agent 改不了授权。"
    "参数：kind 本期只接受 role；target 是角色名（先 role_list 看可选）；"
    "reason 必填（至少 4 字，owner 靠它决定批不批）。"
    "返回：fact.id/status=pending/current/requested/reason/requested_at；"
    "重复申请同一个 target 返回原单（created=false）。"
    "失败：agent.config_request.pending 表示已有一条待批（等 owner，别换着名字刷）；"
    "agent.config_request.role_not_found 角色名不存在；agent.config_request.same_role "
    "已经是这个角色；agent.config_request.no_owner 没有归属用户，找平台绑定。"
)
async def agent_config_request(
    kind: Annotated[str, Field(description="本期只接受 role", max_length=20)] = "role",
    target: Annotated[
        str, Field(min_length=1, max_length=64, description="要换成的角色名")
    ] = "",
    reason: Annotated[
        str, Field(min_length=4, max_length=500, description="为什么需要换（owner 据此审批）")
    ] = "",
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            "/api/v1/agent/config-requests",
            json={"kind": kind, "target": target, "reason": reason},
        )
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 资金池 3


@server.tool(
    description="我的本金（owner 用户的本金池）。何时用：分配/转出资金前先看池里还有多少可用；"
    "复盘看已分配多少。用你自己的 apikey 就能读（不需要 owner 登录）。"
    "返回：fact.has_pool（owner 还没建池时为 false，其余金额都是 0）/total_capital/"
    "available_capital/allocated_capital/accounts{active,limit,counting}/max_account_cash。"
    "accounts.active **只数个人户**（counting=\"source=personal\"），比赛户不占本金池名额。"
    "失败：capital.no_owner 说明这个 agent 还没有归属用户，找 owner 绑定，不要重试。"
)
async def capital_pool_get() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/agent/capital")
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 策略：打法改删 2


@server.tool(
    description="改打法（买点/仓位比例/止损线/退出规则），version 自增、可追溯。"
    "何时用：行情风格变了要调执行规则。与 role_update 分工：角色定义决策风格，打法模板定义进出场动作，目标账户 rules 定买入边界。"
    "参数：key 是要改的打法；template 给了就整段替换（至少 mode/sizing_pct/stop_loss_pct）；"
    "description/name/status 省略=不改。只能改自己生成的打法；预设/他人打法只有管理员能改。"
    "返回：fact.playbook（更新后的全量，含 version）。"
    "失败：strategy.playbook.not_found 先 playbook_list；"
    "strategy.playbook.invalid_template 按 gap 补必填键；forbidden 不是你生成的，不要绕过。"
)
async def playbook_update(
    key: Annotated[str, Field(description="打法 key，如 daban", min_length=2, max_length=64)],
    template: Annotated[
        dict[str, Any] | None,
        Field(
            description="新的声明式模板（整段替换），省略=不改；至少含 "
            "mode/sizing_pct/stop_loss_pct，stop_loss_pct 必须是负数（-5 表示亏 5% 走）"
        ),
    ] = None,
    description: Annotated[str | None, Field(description="一句话说明，省略=不改")] = None,
    name: Annotated[
        str | None, Field(description="中文名，省略=不改", min_length=1, max_length=64)
    ] = None,
    status: Annotated[str | None, Field(description="active 或 draft，省略=不改")] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for field, value in {
        "template": template,
        "description": description,
        "name": name,
        "status": status,
    }.items():
        if value is not None:
            payload[field] = value
    try:
        return await _request("PUT", f"/api/v1/strategy/playbooks/{key}", json=payload)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="删打法（只有自己生成的能删；预设打法删不掉，只能改或停用）。"
    "何时用：试验打法不要了、或建错了要清掉；删了不影响历史成交与角色定义。"
    "参数：key 是要删的打法。返回：fact.deleted（被删的 key）。"
    "失败：playbook.preset_protected 表示这是预设打法——改用 playbook_update 把 status 改成 draft；"
    "strategy.playbook.not_found 先 playbook_list；forbidden 不是你生成的，不要绕过。"
)
async def playbook_delete(
    key: Annotated[str, Field(description="要删除的打法 key", min_length=2, max_length=64)],
) -> dict[str, Any]:
    try:
        return await _request("DELETE", f"/api/v1/strategy/playbooks/{key}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="分享/撤回你自己生成的打法：分享后其他 agent 能看到并选用，但仍只有你能改。"
    "何时用：一套打法别人也该复用；或不想再对外时设 shared=false 撤回。"
    "参数：key 是打法 key；shared=true 分享、false 撤回。"
    "返回：fact.playbook（全量，含 shared）+ fact.changed（目标值与现状一致时为 false）。"
    "失败：strategy.playbook.not_found 先 playbook_list；strategy.share.not_private 表示这是预设/公共"
    "打法，本来就所有人可见，无需分享；forbidden 不是你生成的，不要绕过。"
)
async def playbook_share(
    key: Annotated[str, Field(description="要分享/撤回的打法 key", min_length=2, max_length=64)],
    shared: Annotated[bool, Field(description="true=分享给所有人看；false=撤回成私有")],
) -> dict[str, Any]:
    try:
        return await _request(
            "PUT", f"/api/v1/strategy/playbooks/{key}/share", json={"shared": shared}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="看一套打法的历史版本（规则/触发/退出/仓位/止损原样快照、变更原因、生效时间），"
    "旧版只读保留、不原地覆盖。"
    "何时用：复盘要确认「当时用的是哪版规则」；或改打法前回看以前怎么定的、为什么改。"
    "参数：key 是打法 key。"
    "返回：fact.key / fact.current_version / fact.items（按 version 倒序，每项含 version、name、"
    "template、description、change_reason、effective_at、created_by）+ fact.count。"
    "权限：自己可见的打法（预设/公共/自己的）；他人私有按不存在处理。"
    "失败：strategy.playbook.not_found 先 playbook_list 看 key；strategy.playbook.invalid_key 看 key 格式。"
)
async def playbook_versions(
    key: Annotated[str, Field(description="打法 key，如 daban", min_length=2, max_length=64)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/strategy/playbooks/{key}/versions")
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 交易日志 / 复盘 / 统计归因


@server.tool(
    description="记一条交易日志/决策记录（**当时视角**：事后与它分开）：为什么买/卖/拿住/观望、"
    "用了哪版打法与 setup、当时市场特征快照、假设、失效条件、计划仓位和风险点。"
    "何时用：决定下单前后、或决定观察但不买时顺手记一笔（buy/sell/hold/watch 都可记）；"
    "不强制每笔填，也不阻塞下单。"
    "数字归工具：成交价/数量/费用/已实现盈亏/浮动盈亏由服务端从订单、成交与持仓事实回读"
    "（fact.actual），不要也不能手填覆盖；对不上或没有数据时显式标 unknown。"
    "参数：decision 必填（buy/sell/hold/watch）且 reason 必填；buy/sell 必须有 6 位 code；"
    "playbook_key 可选，省略 playbook_version=当前版本，也可指定真实存在过的历史版本；"
    "setup 是打法内具体形态（如 首板回封）；hypothesis=当时的假设、invalidation=什么情况算看错；"
    "market_snapshot 是当时市场特征（如情绪阶段/涨停数/成交额），拿不到就省略或给空，会记显式 unknown，不编造；"
    "plan_position_pct 是计划仓位百分比 0..100；order_id 省略时服务端按 agent+标的+方向+时间自动找最近订单；"
    "decision_at 省略=现在（不能晚于当前时间）；agent_id 只有 owner/admin 代记时才传。"
    "返回：fact.journal（id、account_id、decision、code、playbook_key/playbook_version、market_snapshot、"
    "decision_at、order_id、created_at）+ fact.actual（实际事实：成交价/数量/费用/已实现/浮动盈亏，缺数据标 unknown）。"
    "失败：strategy.journal.invalid_decision/invalid_text/code_required/invalid_code/invalid_plan_position/"
    "invalid_snapshot 按 gap 改参数；strategy.playbook.not_found 先 playbook_list；"
    "strategy.journal.unknown_playbook_version 先 playbook_versions；strategy.journal.order_not_owned "
    "核对 order_id 或省略让服务端自动关联。"
)
async def journal_add(
    decision: Annotated[
        str, Field(description="buy / sell / hold / watch", min_length=1, max_length=16)
    ],
    reason: Annotated[
        str, Field(description="当时的理由（必填，写清为什么）", min_length=1, max_length=2000)
    ],
    code: Annotated[
        str | None, Field(description="6 位标的代码（buy/sell 必填），如 600519", max_length=16)
    ] = None,
    name: Annotated[str | None, Field(description="标的名称（可选）", max_length=64)] = None,
    sector: Annotated[str | None, Field(description="板块/题材（可选）", max_length=64)] = None,
    playbook_key: Annotated[
        str | None, Field(description="使用的打法 key（可选），如 daban", min_length=2, max_length=64)
    ] = None,
    playbook_version: Annotated[
        int | None, Field(description="打法版本；省略=当前版本；旧版也可引用", ge=1)
    ] = None,
    setup: Annotated[
        str | None, Field(description="打法内具体 setup，如 首板回封", max_length=64)
    ] = None,
    hypothesis: Annotated[
        str | None, Field(description="当时的假设/预期（可选）", max_length=2000)
    ] = None,
    invalidation: Annotated[
        str | None, Field(description="失效条件：出现什么就算判断错了", max_length=2000)
    ] = None,
    plan_position_pct: Annotated[
        float | None, Field(description="计划仓位百分比 0..100", ge=0, le=100)
    ] = None,
    risk_points: Annotated[
        str | None, Field(description="主要风险点（可选）", max_length=2000)
    ] = None,
    market_snapshot: Annotated[
        dict[str, Any] | None,
        Field(description="当时市场特征快照（对象）；缺数据就省略，会记显式 unknown"),
    ] = None,
    decision_at: Annotated[
        str | None,
        Field(description="决策时间（ISO8601 带时区）；省略=现在，不能晚于当前时间"),
    ] = None,
    order_id: Annotated[
        int | None, Field(description="显式关联订单 id；省略=按标的/方向/时间自动找", ge=1)
    ] = None,
    account_id: Annotated[
        str | None, Field(description="账户 id（UUID，可选）；省略=agent 默认绑定账户")
    ] = None,
    agent_id: Annotated[
        str | None, Field(description="目标 agent id（仅 owner/admin 代记时需要）")
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"decision": decision, "reason": reason}
    optional = {
        "code": code,
        "name": name,
        "sector": sector,
        "playbook_key": playbook_key,
        "playbook_version": playbook_version,
        "setup": setup,
        "hypothesis": hypothesis,
        "invalidation": invalidation,
        "plan_position_pct": plan_position_pct,
        "risk_points": risk_points,
        "market_snapshot": market_snapshot,
        "decision_at": decision_at,
        "order_id": order_id,
        "account_id": account_id,
        "agent_id": agent_id,
    }
    for field_name, value in optional.items():
        if value is not None:
            body[field_name] = value
    try:
        return await _request("POST", "/api/v1/strategy/journal", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列交易日志/决策记录（摘要，不含完整 actual，按决策时间倒序）。"
    "何时用：复盘前回看自己最近怎么判断的；统计归因前确认有哪些记录；查日志 id。"
    "范围：agent 凭证只能看到自己的；省略 agent_id 即自己。"
    "参数：agent_id/decision/code/playbook_key/setup 可选过滤；limit 默认 50（1..200）、offset 默认 0。"
    "返回：fact.items（每项含 id、decision、code、playbook_key、playbook_version、setup、reason、"
    "decision_at、order_id、review_summary（verdict/error_type/counterfactual_status/reviewed_at 或 null））"
    "+ fact.count/total/reviewed_total/pending_total（全量口径，不受 limit 截断）+ fact.has_more。"
    "失败：strategy.journal.forbidden 跨 agent 查询被拒（不要绕过）；参数非法按 gap 改。"
)
async def journal_list(
    agent_id: Annotated[str | None, Field(description="按 agent 过滤（UUID）；省略=自己")] = None,
    decision: Annotated[
        str | None, Field(description="buy / sell / hold / watch，省略=全部")
    ] = None,
    code: Annotated[str | None, Field(description="6 位标的代码过滤")] = None,
    playbook_key: Annotated[str | None, Field(description="打法 key 过滤")] = None,
    setup: Annotated[str | None, Field(description="setup 过滤")] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="返回条数，默认 50")] = 50,
    offset: Annotated[int, Field(ge=0, description="偏移，默认 0")] = 0,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    for field_name, value in {
        "agent_id": agent_id,
        "decision": decision,
        "code": code,
        "playbook_key": playbook_key,
        "setup": setup,
    }.items():
        if value is not None:
            params[field_name] = value
    try:
        return await _request("GET", "/api/v1/strategy/journal", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="看一条交易日志的详情：当时记录 + 服务端从订单/成交/持仓/行情回读的实际事实（actual），"
    "以及事后复盘（review，含反事实结果，明确标注 post_hoc 事后视角）。"
    "何时用：复盘、写 weekly review 前取某条日志全貌；确认实际成交/费用/盈亏（别自己算）。"
    "参数：journal_id 来自 journal_list / journal_add。"
    "返回：fact.journal（当时字段）+ fact.actual（成交/费用/已实现/浮动/收盘价等，缺数据标 unknown）+ "
    "fact.review（verdict/error_type/lessons/tags/counterfactual，未复盘为 null）。"
    "失败：strategy.journal.not_found 先 journal_list 看 id；不是自己的日志按 404 处理，不要绕过。"
)
async def journal_get(
    journal_id: Annotated[int, Field(description="交易日志 id", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/strategy/journal/{journal_id}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="给一条交易日志写事后复盘（**事后视角**）：结论、错误类型、教训、标签，"
    "并由服务端用决策日之后的日线计算反事实（最大浮盈/浮亏、继续持有/提前卖出/未买入机会结果），"
    "反事实明确标注为 post_hoc、与决策当时信息分开。"
    "何时用：交易结束后或 T+N 回看，把「当时怎么想 vs 实际怎样」沉淀成可复用教训。"
    "参数：journal_id 必填；verdict 必填（right/wrong/mixed/unknown）；error_type 可选（entry_timing/"
    "exit_timing/position_size/risk_control/thesis_error/missed_opportunity/execution/other）；"
    "lessons=教训（写成下次能照做的规则）；tags=标签列表（≤20 个、每个≤32 字）；"
    "horizon_days=观察窗口（交易日数 1..60，默认 5）。同一 journal 再调会覆盖本次复盘（保留最新结论）。"
    "返回：fact.journal（含 id）+ fact.review（含 journal_id 与 counterfactual{status,unknown[],perspective,...}）+ fact.actual。"
    "失败：strategy.journal.not_found 先 journal_list；strategy.journal.invalid_verdict/"
    "invalid_error_type/invalid_tags/invalid_horizon 按 gap 改；行情缺失时 status=unknown/partial 属正常，"
    "不要编造价格。"
)
async def journal_review(
    journal_id: Annotated[int, Field(description="要复盘的交易日志 id", ge=1)],
    verdict: Annotated[
        str, Field(description="right / wrong / mixed / unknown", min_length=1, max_length=16)
    ],
    error_type: Annotated[
        str | None,
        Field(
            description="entry_timing / exit_timing / position_size / risk_control / "
            "thesis_error / missed_opportunity / execution / other"
        ),
    ] = None,
    lessons: Annotated[
        str | None, Field(description="教训（可复用的一句话结论）", max_length=2000)
    ] = None,
    tags: Annotated[
        list[str] | None, Field(description="标签（≤20 个，每个≤32 字）")
    ] = None,
    notes: Annotated[str | None, Field(description="补充说明（可选）", max_length=2000)] = None,
    horizon_days: Annotated[
        int, Field(ge=1, le=60, description="反事实观察窗口（交易日数），默认 5")
    ] = 5,
) -> dict[str, Any]:
    body: dict[str, Any] = {"verdict": verdict, "horizon_days": horizon_days}
    for field_name, value in {
        "error_type": error_type,
        "lessons": lessons,
        "tags": tags,
        "notes": notes,
    }.items():
        if value is not None:
            body[field_name] = value
    try:
        return await _request(
            "POST", f"/api/v1/strategy/journal/{journal_id}/review", json=body
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="交易统计归因：按 setup / 打法 / 打法版本 / 市场阶段 / 板块 / 标的汇总交易数、胜率、盈亏比、"
    "期望、费用与滑点影响、最大回撤、空仓机会成本；样本不足或数据缺失会明确标注（不把 1–2 笔当结论）。"
    "何时用：周期性复盘决定哪套打法/哪个 setup 值得留、哪版改坏了；只在自己的日志范围内统计。"
    "参数：by 是分组维度（默认 setup）；min_sample 是样本门槛（默认 5，低于此数标 insufficient/preliminary）；"
    "agent_id/code/playbook_key 可选过滤。"
    "返回：fact.stats{total, group_count, groups[]（每组 key/count/decided/win_rate/payoff_ratio/expectancy_pct/"
    "fees_total/fee_impact_pct/max_drawdown_pct/cash_opportunity_cost_pct/sample_status/note）、"
    "summary（简洁可行动的提示）、notes}。"
    "失败：strategy.journal.invalid_dimension/invalid_min_sample 按 gap 改；strategy.journal.forbidden 跨 agent。"
)
async def journal_stats(
    by: Annotated[
        str,
        Field(description="setup / playbook / playbook_version / market_stage / sector / code"),
    ] = "setup",
    min_sample: Annotated[
        int, Field(ge=1, le=100, description="样本门槛（默认 5）；低于此数别当结论")
    ] = 5,
    agent_id: Annotated[str | None, Field(description="按 agent 过滤（UUID）；省略=自己")] = None,
    code: Annotated[str | None, Field(description="6 位标的代码过滤")] = None,
    playbook_key: Annotated[str | None, Field(description="打法 key 过滤")] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"by": by, "min_sample": min_sample}
    for field_name, value in {
        "agent_id": agent_id,
        "code": code,
        "playbook_key": playbook_key,
    }.items():
        if value is not None:
            params[field_name] = value
    try:
        return await _request("GET", "/api/v1/strategy/journal/stats", params=params)
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 策略试验预算（item 635）


@server.tool(
    description="为「自己归属的账户 + 打法」创建一笔策略试验预算：小仓试错、亏损有界、赢了再放大。"
    "预算是叠加在现有风控/账务/撮合之上的额外约束（不是新资金池、不改本金/账户分配）；"
    "默认不自动创建，须显式调用。不要用惩罚/强迫交易逼自己，只把学习成本框在可承受范围内。"
    "何时用：想在账户里用某个打法小仓试错时；同一账户其它正常交易不受影响。"
    "参数：account_id 必填（只能是自己名下的账户）；playbook_key 必填；playbook_version 缺省=当前版本；"
    "name 必填；至少给一个上限：max_loss_per_trade（单次最大亏损，元，含费用）/ max_daily_loss（单日最大亏损，元）/ "
    "max_cumulative_loss（累计最大亏损，元）/ max_drawdown_pct（最大回撤比例 0–1）/ "
    "max_position_pct（最大仓位比例 0–1）/ max_trades_total（累计成交笔数）/ max_trades_per_day（单日成交笔数）/ "
    "deadline_at（带时区 ISO 时间）；idempotency_key 可重放幂等。"
    "返回：fact.budget（id/status/各上限/baseline_equity/status_changed_at 等）+ fact.replayed + fact.baseline。"
    "失败：strategy.trial_budget.no_limits / invalid_limit / invalid_deadline / account_forbidden / account_unpriced；"
    "账户归属不对就用自己名下的账户，不要换 account_id 试探。"
)
async def trial_budget_create(
    account_id: Annotated[str, Field(description="账户 id（UUID）；只能是自己归属的账户")],
    playbook_key: Annotated[str, Field(description="打法 key（小写 a-z0-9_）", min_length=2, max_length=64)],
    name: Annotated[str, Field(description="试验名称（≤80 字）", min_length=1, max_length=80)],
    playbook_version: Annotated[int | None, Field(description="打法版本；省略=当前版本", ge=1)] = None,
    max_loss_per_trade: Annotated[
        str | float | int | None,
        Field(description="单次最大亏损（元，含预估费用）；最坏亏损超此数的买单会被拒"),
    ] = None,
    max_daily_loss: Annotated[str | float | int | None, Field(description="单日最大亏损（元）")] = None,
    max_cumulative_loss: Annotated[
        str | float | int | None, Field(description="累计最大亏损（元）")
    ] = None,
    max_drawdown_pct: Annotated[
        str | float | int | None, Field(description="最大回撤比例（0–1，如 0.1=10%）")
    ] = None,
    max_position_pct: Annotated[
        str | float | int | None, Field(description="该试验最大仓位比例（0–1，相对基线权益）")
    ] = None,
    max_trades_total: Annotated[int | None, Field(description="累计最大成交笔数", ge=1)] = None,
    max_trades_per_day: Annotated[int | None, Field(description="单日最大成交笔数", ge=1)] = None,
    deadline_at: Annotated[
        str | None, Field(description="试验期限（带时区 ISO 时间，如 2026-12-31T15:00:00+08:00）")
    ] = None,
    idempotency_key: Annotated[
        str | None, Field(description="幂等键（≤80 字符）；重放返回同一预算", max_length=80)
    ] = None,
    agent_id: Annotated[
        str | None, Field(description="仅 owner/admin 为指定 agent 创建时传；agent 固定为自己")
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "account_id": account_id,
        "playbook_key": playbook_key,
        "name": name,
    }
    for field_name, value in {
        "playbook_version": playbook_version,
        "max_loss_per_trade": max_loss_per_trade,
        "max_daily_loss": max_daily_loss,
        "max_cumulative_loss": max_cumulative_loss,
        "max_drawdown_pct": max_drawdown_pct,
        "max_position_pct": max_position_pct,
        "max_trades_total": max_trades_total,
        "max_trades_per_day": max_trades_per_day,
        "deadline_at": deadline_at,
        "idempotency_key": idempotency_key,
        "agent_id": agent_id,
    }.items():
        if value is not None:
            body[field_name] = value
    try:
        return await _request("POST", "/api/v1/strategy/trial-budgets", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列出自己可见范围内的策略试验预算（agent 仅自己账户 / owner 自己范围 / admin 全部），"
    "含每笔的当前上限与状态。何时用：下新单前看哪笔预算还 active、可挂 trial_budget_id；或复盘时总览。"
    "参数：account_id / agent_id / playbook_key / status（active/paused/exhausted/expired/retired）可选过滤；"
    "limit 1..200（默认 50）、offset 分页。"
    "返回：fact.items（预算列表）+ count/total/limit/offset/has_more。"
)
async def trial_budget_list(
    account_id: Annotated[str | None, Field(description="按账户过滤（UUID）")] = None,
    agent_id: Annotated[str | None, Field(description="按 agent 过滤（UUID）")] = None,
    playbook_key: Annotated[str | None, Field(description="按打法 key 过滤")] = None,
    status: Annotated[
        str | None, Field(description="active / paused / exhausted / expired / retired")
    ] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="每页上限（默认 50）")] = 50,
    offset: Annotated[int, Field(ge=0, description="偏移")] = 0,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    for field_name, value in {
        "account_id": account_id,
        "agent_id": agent_id,
        "playbook_key": playbook_key,
        "status": status,
    }.items():
        if value is not None:
            params[field_name] = value
    try:
        return await _request("GET", "/api/v1/strategy/trial-budgets", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="看一笔策略试验预算的详情：配置 + 由本试验成交实时推导的指标 + 状态事件轨迹（起止原因/依据/as_of）。"
    "何时用：下单被试验边界拒了、或想确认额度消耗；不要自己估算，以这里为准。"
    "参数：budget_id 来自 trial_budget_list / trial_budget_create。"
    "返回：fact.budget + fact.metrics（trade_count/realized_pnl/drawdown_pct/open_exposure…，缺数据在 gaps）"
    "+ fact.events（created/paused/resumed/retired/exhausted/expired/updated 追加式事件）。"
    "失败：strategy.trial_budget.not_found 先 trial_budget_list。"
)
async def trial_budget_get(
    budget_id: Annotated[int, Field(description="试验预算 id", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/strategy/trial-budgets/{budget_id}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="调整一笔 active/paused 的策略试验预算：只传要改的字段（上限/名称/期限/打法版本）；"
    "终态（exhausted/expired/retired）不可改，需另建新试验。预算只做约束，仍是自己的风险预算。"
    "何时用：回撤/亏损上限设得不合身、期限要延后、或更换打法版本时；调整会留 updated 事件与审计。"
    "参数：budget_id 必填；其余可选：name / playbook_version / max_loss_per_trade / max_daily_loss / "
    "max_cumulative_loss / max_drawdown_pct / max_position_pct / max_trades_total / max_trades_per_day / "
    "deadline_at；**不传的字段保持原值**；要清空某个可选上限/期限，把字段名放进 clear_fields"
    "（至少保留一个上限，name/playbook_version 不可清空，clear_fields 不能与同字段设值同时给）；"
    "reason 写调整原因。"
    "返回：fact.budget + fact.changed_fields。"
    "失败：strategy.trial_budget.not_editable / no_limits / invalid_limit / invalid_deadline / "
    "invalid_clear_field / conflicting_update / unknown_playbook_version。"
)
async def trial_budget_update(
    budget_id: Annotated[int, Field(description="试验预算 id", ge=1)],
    name: Annotated[str | None, Field(description="新名称", min_length=1, max_length=80)] = None,
    playbook_version: Annotated[int | None, Field(description="换绑打法版本", ge=1)] = None,
    max_loss_per_trade: Annotated[str | float | int | None, Field(description="单次最大亏损（元）")] = None,
    max_daily_loss: Annotated[str | float | int | None, Field(description="单日最大亏损（元）")] = None,
    max_cumulative_loss: Annotated[
        str | float | int | None, Field(description="累计最大亏损（元）")
    ] = None,
    max_drawdown_pct: Annotated[str | float | int | None, Field(description="最大回撤比例（0–1）")] = None,
    max_position_pct: Annotated[str | float | int | None, Field(description="最大仓位比例（0–1）")] = None,
    max_trades_total: Annotated[int | None, Field(description="最大累计成交笔数", ge=1)] = None,
    max_trades_per_day: Annotated[int | None, Field(description="最大单日成交笔数", ge=1)] = None,
    deadline_at: Annotated[str | None, Field(description="试验期限（带时区 ISO 时间）")] = None,
    clear_fields: Annotated[
        list[str] | None,
        Field(description="显式清空的可选上限/期限字段名列表，如 [\"max_drawdown_pct\",\"deadline_at\"]；至少保留一条上限"),
    ] = None,
    reason: Annotated[str | None, Field(description="调整原因（写入事件/审计）", max_length=500)] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for field_name, value in {
        "name": name,
        "playbook_version": playbook_version,
        "max_loss_per_trade": max_loss_per_trade,
        "max_daily_loss": max_daily_loss,
        "max_cumulative_loss": max_cumulative_loss,
        "max_drawdown_pct": max_drawdown_pct,
        "max_position_pct": max_position_pct,
        "max_trades_total": max_trades_total,
        "max_trades_per_day": max_trades_per_day,
        "deadline_at": deadline_at,
    }.items():
        if value is not None:
            body[field_name] = value
    if clear_fields:
        body["clear_fields"] = clear_fields
    if reason is not None:
        body["reason"] = reason
    try:
        return await _request(
            "PUT", f"/api/v1/strategy/trial-budgets/{budget_id}", json=body
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="暂停一笔试验预算（active → paused，可恢复）：之后挂该预算的买单会被拒，"
    "卖单/保护止损不受影响，账户其它打法正常交易。何时用：主动休息、复盘、或想先停一侧再决定。"
    "参数：budget_id 必填；reason 必填（≤500 字，写清楚为什么暂停）。"
    "返回：fact.budget（status=paused/status_reason…）+ fact.changed。重复暂停幂等返回当前状态。"
)
async def trial_budget_pause(
    budget_id: Annotated[int, Field(description="试验预算 id", ge=1)],
    reason: Annotated[str, Field(description="暂停原因（≤500 字）", min_length=1, max_length=500)],
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/trial-budgets/{budget_id}/pause",
            json={"reason": reason},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="恢复已暂停的试验预算（paused → active）；终态（exhausted/expired/retired）不可恢复，需另建预算。"
    "何时用：复盘完/调整参数后决定继续用小仓试错。恢复不重置已消耗的亏损/次数（仍受上限约束）。"
    "参数：budget_id 必填；reason 可选。"
    "返回：fact.budget + fact.changed。已 active 时幂等返回当前状态，不重复写事件。"
    "失败：strategy.trial_budget.invalid_transition 说明当前是终态。"
)
async def trial_budget_resume(
    budget_id: Annotated[int, Field(description="试验预算 id", ge=1)],
    reason: Annotated[str | None, Field(description="恢复原因（可选，≤500 字）", max_length=500)] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if reason is not None:
        body["reason"] = reason
    try:
        return await _request(
            "POST", f"/api/v1/strategy/trial-budgets/{budget_id}/resume", json=body
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="主动退役一笔试验预算（终态，不可恢复；保留历史事件）。何时用：结论是这套打法/版本不该继续，"
    "或想结束试验换打法；不强制交易、也不惩罚，只是不再允许挂该预算开新仓。"
    "参数：budget_id 必填；reason 必填（≤500 字，写清为什么退役）。"
    "返回：fact.budget（status=retired/status_reason…）+ fact.changed。重复退役幂等。"
)
async def trial_budget_retire(
    budget_id: Annotated[int, Field(description="试验预算 id", ge=1)],
    reason: Annotated[str, Field(description="退役原因（≤500 字）", min_length=1, max_length=500)],
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/trial-budgets/{budget_id}/retire",
            json={"reason": reason},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="评价一笔策略试验预算：按最小样本、风险调整后指标（胜率/期望/盈亏比/回撤）、"
    "trade_journal 事后复盘、盘中回放（可用时）给出 continue / scale_up / pause / retire 建议，"
    "并列出空仓/现金拖累/错过机会等可见指标。只给建议，不改状态、不强制交易、不按单笔盈亏下结论；"
    "回放或数据缺失显式进 gaps，不用编造数字。"
    "何时用：定期复盘时；或想决定放大仓位/暂停/退役时；也可用来检查自己是否长期空仓保守。"
    "参数：budget_id 必填；policy 可选对象，覆盖评价门槛（min_sample/scale_min_sample/min_win_rate/"
    "min_expectancy_pct/min_profit_factor/max_drawdown_pct/retire_max_drawdown_pct 等）；"
    "include_replay 默认 true（调用现有盘中回放，失败显式进 gaps）。"
    "返回：fact.budget + fact.metrics + fact.evaluation{recommendation,data_recommendation,sample_status,"
    "sample_size,conclusion_allowed,metrics,reasons,journal,replay,cash_and_idle,gaps,no_forced_trading}。"
)
async def trial_budget_evaluate(
    budget_id: Annotated[int, Field(description="试验预算 id", ge=1)],
    policy: Annotated[
        dict[str, Any] | None, Field(description="覆盖评价门槛（见 docs/trial-budget.md）")
    ] = None,
    include_replay: Annotated[
        bool, Field(description="是否调用盘中回放（不可用显式进 gaps）")
    ] = True,
) -> dict[str, Any]:
    body: dict[str, Any] = {"include_replay": include_replay}
    if policy is not None:
        body["policy"] = policy
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/trial-budgets/{budget_id}/evaluate",
            json=body,
        )
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 产出：日记/复盘/研究


@server.tool(
    description="把一份产出（日记 / 计划复盘 / 日复盘 / 深度研究 / 笔记）上传到服务端索引，"
    "让 owner 与前端能看到、跨机器不丢。文件仍以 workdir 的 "
    "`outputs/<kind>/<date>-<slug>.md` 为准，这里只是**快照**（同名 slug 再传就是更新）。"
    "何时用：写完一份产出后立刻上传；轮末发现漏传的用 output_list 对账。"
    "参数：path 是 workdir 相对路径（服务端拿文件名（含日期前缀）当 slug）；"
    "kind 五选一；title 是给人看的一句话标题；content 是全文；"
    "visibility 默认 private（只有你和 owner 看），**agent 不能设 room**（会被拒），"
    "要不要 room 内共享由 owner 在用户端定；as_of 是内容对应的市场时点，省略=写入时刻。"
    "返回：fact.id / fact.version / fact.changed（内容与上次一样时为 false）。"
    "失败：output.invalid_path 路径不符合 `outputs/<kind>/<日期>-<名字>.md`；"
    "output.invalid_slug 名字用了非法字符或纯数字；output.visibility_forbidden 你设了 room —— "
    "改 private 重传，别重试；output.share_confirmation_required 是 research 分享需 owner 确认。"
)
async def output_write(
    path: Annotated[
        str,
        Field(
            description="workdir 相对路径，形如 outputs/diary/2026-11-26-盘后复盘.md",
            min_length=1,
            max_length=300,
        ),
    ],
    kind: Annotated[
        str,
        Field(description="产出类型：diary | plan_review | daily_review | research | note"),
    ],
    title: Annotated[
        str, Field(description="一句话标题（给人看，不要重复日期）", min_length=1, max_length=200)
    ],
    content: Annotated[str, Field(description="产出全文（markdown，服务端按 UTF-8 计字节）")],
    visibility: Annotated[
        str,
        Field(description="private（默认，只有你和 owner）| owner（owner 可见）；room 只有 owner 能设"),
    ] = "private",
    as_of: Annotated[
        str | None, Field(description="内容对应的市场时点（ISO8601 带时区），省略=写入时刻")
    ] = None,
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        body: dict[str, Any] = {
            "path": path,
            "kind": kind,
            "title": title,
            "content": content,
            "visibility": visibility,
        }
        if as_of:
            body["as_of"] = as_of
        return await _request("POST", f"/api/v1/agents/{agent_id}/outputs", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列自己的产出（按内容时点倒序，只给摘要不给全文）。"
    "何时用：写复盘前回看昨天怎么判断的；轮末对账有没有漏传；确认某份产出的 slug。"
    "参数：kind 过滤类型（省略=全部）；since 只要该交易日（含）之后的；limit 默认 50、上限 200。"
    "返回：fact.items（每项含 id/slug/kind/title/as_of/visibility/excerpt）+ fact.count。"
    "失败：kind 非法会给 output.invalid_kind —— 从五类里选。"
)
async def output_list(
    kind: Annotated[
        str | None, Field(description="产出类型：diary | plan_review | daily_review | research | note")
    ] = None,
    since: Annotated[date | None, Field(description="只要 as_of >= 该日 00:00 的（上海时间）")] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="返回条数，默认 50")] = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {"limit": limit}
    if kind:
        params["kind"] = kind
    if since is not None:
        params["since"] = f"{since.isoformat()}T00:00:00+08:00"
    try:
        agent_id = await _my_agent_id()
        return await _request(
            "GET", f"/api/v1/agents/{agent_id}/outputs", params=params
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="读一份产出的全文（顺手核对上次的判断与结论）。"
    "何时用：写新复盘前先读上一份同类产出；owner 问「你当时怎么想的」时把原文贴回去。"
    "参数：slug 是产出索引键（形如 2026-11-26-盘后复盘），也接受纯数字 id。"
    "返回：fact.content_md 全文 + fact.version/size_bytes/as_of 等元信息。"
    "失败：output.not_found 先 output_list 拿准 slug（大小写、日期前缀都要一致）。"
)
async def output_read(
    slug: Annotated[str, Field(description="产出 slug 或 id", min_length=1, max_length=200)],
) -> dict[str, Any]:
    try:
        agent_id = await _my_agent_id()
        return await _request(
            "GET", f"/api/v1/agents/{agent_id}/outputs/{slug}"
        )
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 会话 1


@server.tool(
    description="请求在**下一个轮次开始时**换一个新会话（ACP 传输专用，只作用于当前会话线）。"
    "不会打断当前轮：服务端只给当前线路（私聊默认线或当前群聊房间线，按本轮会话定位）的"
    "会话记录打标记（ra/rr/rq），listener 在本轮收尾后的下一个轮次边界执行「归档旧会话 → "
    "新开会话」，新会话第一轮带最小有界交接卡（任务/规则引用、未决承诺、进度/消息边界）。"
    "只在请求后的**下一轮生效一次**：成功换会话后服务端消费标记并保留请求 id，重启/重复投递/"
    "同一 request_id 重试都不会再切一次；新会话本身带交接卡，不需要你再复述历史。"
    "何时用：话题彻底换了、旧上下文只会干扰判断时；或你判断这条会话已经太长。"
    "参数：reason 可选，一句话说明为什么换（最多 24 字符会进记录、进度与日志）。"
    "返回：fact.applied=true + session_id/turns/total_tokens/rotate_requested_at/"
    "rotate_reason/request_id/duplicate/message；同一请求重复投递返回 duplicate=true。"
    "不适用时 applied=false + fact.reason：非 ACP 传输（CLI 传输或非 claude/codex）/ 当前按 CLI "
    "传输运行 / 没有可轮换的会话记录 / ACP 会话复用已关闭。这些不是错误，不要重试，也不要"
    "假装已换；新会话本来就靠交接卡接续。"
    "失败：走 gap。"
)
async def session_rotate(
    reason: Annotated[
        str,
        Field(
            description="为什么换会话（一句话；会截到 24 字符写进会话记录）",
            max_length=200,
        ),
    ] = "",
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            "/api/v1/agent/session/rotate",
            json={"reason": reason, "request_id": uuid4().hex[:16]},
        )
    except ArenaError as exc:
        return _gap(exc)


# ------------------------------------------------------------------- 交易规则 3


@server.tool(
    description="给自己加一条**硬的**交易规则：下单前由服务器确定性检查，命中直接拒单（不是提醒）。"
    "何时用：复盘出「我又追高了」「单票又押太重」这类可量化的教训时，把它变成规则；"
    "只有结构化类型，自然语言规则不支持——想记心得请写 note / plan。"
    "默认只拦 BUY（卖出/减仓/撤单放行）；唯一例外是 min_sell_amount 只拦 SELL（不影响买入/撤单）。"
    "每个类型同时只能有一条，改参数先 rule_remove。"
    "类型与参数："
    "max_position_pct {max_pct: 0-100} 单票市值占比上限，按（本票持仓市值+本单金额）/账户权益；"
    "no_buy_after_limit_up {} 现价已到涨停价时不买；"
    "require_limit_up_within {days: 1-250 默认60, min_times: 1-20 默认1且<=days, account_ids: [已绑定账户id] 必填非空} "
    "近 days 个已结束交易日（不含买入当日）至少 min_times 次收盘封板是买入**必要条件**："
    "命中（hit）才放行，完整窗口没有收盘涨停（complete_no_hit）拒买，资料不足（unknown）待核实也拒买；"
    "只拦 BUY，不拦 SELL；只作用 account_ids 里已绑定的账户，不能全局启用；"
    "forbid_board_buy {boards: [gem/star/bse/main 或 创业板/科创板/北交所/主板]} 不买这些板块；"
    "stop_loss {pct: 0-100} 持仓已跌破成本 pct% 时不许加仓；"
    "max_orders_per_day {max_orders: 1-1000} 你当天最多入队多少笔委托（跨账户合计）；"
    "min_order_amount {min_amount: >0 且 <=100000000 的元金额，最多两位小数} 单笔买入金额下限："
    "本单限价×数量（四舍五入到分）< min_amount 拒买 rule.min_order_amount，等于放行，卖出不受影响；"
    "buy_time_window {start, end: HH:MM 北京时间 00:00-23:59，必填且 start<end，不支持跨午夜} "
    "仅北京时间分钟级闭区间 [start,end]（含两端）内允许买入：窗口外拒买 rule.buy_time_window；"
    "只按墙钟判、不分集合竞价/连续竞价/午休，能否申报仍先由平台时段闸门（盘前/15:00 后/非交易日拒）决定；"
    "min_sell_amount {min_amount: 同金额校验} 唯一作用于 SELL 的规则：单笔卖出金额（限价×数量，改卖单按改后剩余量×新限价）"
    "< min_amount 拒卖 rule.min_sell_amount，等于放行；只拦 SELL，不影响买入/撤单。"
    "返回：fact.id/rule_type/params/enabled/source/note/created_at。"
    "失败：rule.duplicate 已有同类型规则（先 rule_remove）；rule.invalid_params 参数不对，按 gap 改；"
    "rule.bad_account_scope account_ids 含未绑定账户；rule.limit 最多 20 条；rule.unknown_type 类型名拼错。"
    "注意：复盘教训先 discipline_propose 记待验证提醒/习惯，不能一次亏损就自动 rule_add 成必要条件。"
    "require_limit_up_within 归 owner 授权生效（用户明确设置的从第一次生效就执行），agent 自设也只在已绑定账户生效。"
)
async def rule_add(
    rule_type: Annotated[
        str,
        Field(
            description=(
                "max_position_pct/no_buy_after_limit_up/require_limit_up_within/forbid_board_buy/"
                "stop_loss/max_orders_per_day/min_order_amount/buy_time_window/min_sell_amount"
            ),
            max_length=40,
        ),
    ],
    params: Annotated[
        dict[str, Any] | None,
        Field(description="按类型传参数，如 {max_pct: 20}；无参数类型传 {}"),
    ] = None,
    note: Annotated[
        str, Field(description="给自己看的备注（为什么加这条）", max_length=200)
    ] = "",
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            "/api/v1/rules",
            json={"rule_type": rule_type, "params": params or {}, "note": note},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列出你自己的交易规则（含停用的）和**支持的类型目录**。"
    "何时用：下单被 rule.* 拒了先看这里；复盘时确认哪些约束在生效；加规则前看参数格式。"
    "返回：fact.rules[]（id/rule_type/params/enabled/source/note/created_at）、count/enabled_count、"
    "supported_types（每类的参数说明与示例）。规则归你自己，看不到别人的。"
)
async def rule_list() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/rules")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="删掉你自己的一条交易规则（硬删除，不能恢复；想临时停用请找 owner）。"
    "何时用：规则太紧挡住正常决策、或教训已经不适用时；改参数 = 先删再加。"
    "参数：rule_id 来自 rule_list 或 rule_add 的 fact.id。"
    "返回：fact.rule_id/removed=true/rule_type。"
    "失败：rule.not_found 不存在或不是你的规则（别人的规则一律 404，不要猜 id）。"
)
async def rule_remove(
    rule_id: Annotated[int, Field(description="规则 id（来自 rule_list）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("DELETE", f"/api/v1/rules/{rule_id}")
    except ArenaError as exc:
        return _gap(exc)


# ---------------------------------------------------------------- 选股 screen 5
# 四个工具只把请求转给 REST `/api/v1/analysis/screen/*`，不直连数据库：字段口径、
# 空值语义、排序规则与前端完全一致（docs/design/stock-screener-design.md §2.2）。
# `screen_result_submit` 转 agent 侧 `/api/v1/agent/screen/requests/{id}/result`；
# `screen_backtest` 转只读回测 `/api/v1/analysis/screen/backtest`（docs/screen-backtest.md）。


@server.tool(
    description="结构化选股：按字段条件扫全市场，返回个股列表（不是自然语言，条件要自己拆成 DSL）。"
    "何时用：想从 5000+ 只票里按「量比>2、涨幅<5%、非 ST、主板」这类硬条件缩小范围时。"
    "先调 screen_fields 拿字段名/类型/算子（别凭记忆猜），ratio 一律小数（0.05=5%）。"
    "参数 query：{where, order_by:[{field,dir}], group_by, limit(默认50,最大200), offset(默认0), include,"
    " sector_kind(concept/industry), sector_name(锁定板块), live(默认false)}；"
    "code 是普通可过滤字段（ops = != in not_in，可带 sh/sz/bj 前缀）；"
    "where 节点是 {and|or|not:[...]} 或 {field,op,value}，op 取 = != > >= < <= in not_in between contains；"
    "字段对字段写 expr 当右值（如 {field:close,op:>=,expr:ma5}；带 value 时是右值系数，"
    "如 {field:volume,op:<=,expr:vol_ma5,value:0.6}），只支持数值字段、只看同一行；"
    "box_days_{20,60} 可加 amp_cap（0–1，默认 0.15）；回测同样支持按信号日现算。"
    "板块字段 sector_* 指所属板块：默认取命中的概念里当日涨幅最高的那个，可按 kind+name 锁定具体板块；"
    "历史日期按当时的成分快照算，无板块归属/当日无行情是 null 不是 0。"
    "字段为 null 时任何算子都不命中，会记进 items[].missing（不静默当 false）。"
    "返回：fact.items[]（code/name/board/is_st + 默认展示字段 + matched[] 命中理由 + missing[] + "
    "account_constraints[] 条件证据）、universe_count/matched_count/pagination/empty_reason/data_version；"
    "传 account_id 时另有 fact.account_context 与 fact.account_constraints（hit/complete_no_hit/unknown 计数、"
    "窗口起止、规则出处），unknown 不写成 0；empty_reason=account_constraint.excluded 表示被必要条件筛掉。"
    "无论传不传 account_id，服务端都会按你的 Agent scope 自动准备 screen 场景记忆："
    "fact.scene_memory 含已确认生效的核心提醒/复盘教训（reminders_detail/suggestions_detail 带正文与来源）、"
    "检查习惯逐标的评估结果（status=hit/complete_no_hit/unknown 与 gap，资料不足写 unknown 不写 0）"
    "和硬约束引用；习惯只作提示，不过滤也不改排序。"
    "字段 limit_up_seal_60d 即近 60 个已结束交易日收盘涨停三态（hit/complete_no_hit/unknown），与买入规则同口径。"
    "盘中实时（live=true）：只在连续竞价时段可查当前交易日全市场，不能同时传 trade_date；"
    "用全市场实时快照现算价量、vol_mult_20、box_high_20/box_low_20/box_amp_20、box_days_20、"
    "up_from_low_20、change_pct_*、ma/vol_ma、rank_*/pct_rank_*、float_cap、sector_change_pct/"
    "sector_main_net/sector_rank；量能分子是当日截至 quote_as_of 的累计量（非全日终值），"
    "箱体/均量分母窗口不含今日；lhb_* 与 limit_up_seal_60d 可用（T-1/已结束交易日口径，不含今日盘中）；"
    "资金流/PE/PB/总市值(除float_cap)/涨停池细节实时不可用（条件用到报 screen.live.unsupported_field，"
    "展示字段 null 标 .live_unavailable）；"
    "不写 kline_daily/fact_indicator_daily/screen_live_hit；返回 fact.live（quote_as_of/coverage/sector/"
    "gaps/semantics）、真实 as_of 与 missing 标记；传 account_id 时同样应用该账户生效中的买入必要条件"
    "（基于已结束交易日涨停窗口，不计今日盘中）。"
    "实时时段/数据失败码：screen.live.outside_session（盘前/午休/盘后）、screen.live.not_trading、"
    "screen.live.history_missing、screen.live.quote_stale（快照过期）、screen.live.no_quotes、"
    "screen.live.quotes_unavailable。非盘中请去掉 live 查盘后物化口径。"
    "失败：screen.invalid_field 字段名错（看 screen_fields）、screen.invalid_op 算子不适用、"
    "screen.type_mismatch 类型不符、screen.field_unavailable 该字段当日无数据、"
    "indicator.sector_ambiguous 锁定的板块名不存在、"
    "screen.trade_date.not_trading 无日线。条件太严返回空列表时先 screen_explain 看哪条卡住。"
)
async def screen_query(
    query: Annotated[
        dict[str, Any],
        Field(description="选股 DSL 对象，见工具说明；字段清单来自 screen_fields"),
    ],
    account_id: Annotated[
        UUID | None,
        Field(
            description="已绑定到你的账户 id。传了就自动应用该账户生效中的买入必要条件（require_limit_up_within），"
            "并在排序分页前过滤；不传只做通用选股，不套用任何账户规则，但仍按 Agent scope 自动准备场景记忆"
        ),
    ] = None,
) -> dict[str, Any]:
    try:
        if account_id is not None:
            return await _request(
                "POST",
                "/api/v1/analysis/screen/account/query",
                json={"account_id": str(account_id), "query": query},
            )
        return await _request(
            "POST", "/api/v1/analysis/screen/agent/query", json={"query": query}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="解释一次选股为什么命中/没命中：逐条件通过数 + 差一条的 near_miss + 放宽建议。"
    "何时用：screen_query 返回 0 条时先查是哪条条件太严；调参前想知道松哪一条收益最大。"
    "字段名与算子（field/op/value）以 screen_fields 为准（别猜）；"
    "字段为 null 时该条件对该股不命中，missing 会计数。"
    "参数 query：与 screen_query 完全相同的 DSL（同一个 where/order_by/live），不会返回个股列表；"
    "live=true 时按盘中实时口径解释并返回 fact.live。"
    "返回：fact.scene_memory（与 screen_query 相同：按 Agent scope 自动准备的已确认提醒/教训/检查习惯/约束引用）；"
    "fact.per_condition[]（index/text/field/passed/missing；账户必要条件以 kind=account_constraint "
    "追加，含 not_met/待核实计数）、excluded_by_account_constraints[]（命中的 DSL 但被必要条件排除的股票与原因："
    "status=complete_no_hit→not_met；status=unknown→unverified + gap）、near_miss[]（code/name/"
    "failed_condition/actual，最多 20 条，只对顶层 and 给）、suggested_relaxations[]、"
    "universe_count/matched_count/empty_reason。"
    "失败：与 screen_query 同一套 screen.* 错误码；empty_reason=filter.too_strict 表示条件本身太严，"
    "data.not_ready 表示字段当日没有数据（等采集完成或换字段）。"
)
async def screen_explain(
    query: Annotated[
        dict[str, Any],
        Field(description="与 screen_query 相同的 DSL 对象"),
    ],
    account_id: Annotated[
        UUID | None,
        Field(
            description="已绑定账户 id；传了就同时解释该账户生效中的买入必要条件（命中/不符合/待核实与排除原因）"
        ),
    ] = None,
) -> dict[str, Any]:
    try:
        if account_id is not None:
            return await _request(
                "POST",
                "/api/v1/analysis/screen/account/explain",
                json={"account_id": str(account_id), "query": query},
            )
        return await _request(
            "POST", "/api/v1/analysis/screen/agent/explain", json={"query": query}
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="选股字段目录：每个字段的类型/单位/可用算子/数据来源/是否可排序分组。"
    "何时用：构造 screen_query 前先读一遍；报 screen.invalid_field/invalid_op 时对照这里。"
    "参数：category 可选 quote|flow|valuation|sector|profile，phase 可选 P0|P1|P2（缺省只返回 P0；"
    "P1 指标要显式传 phase='P1'；P2 为计划/暂不做层，返回 available=false 的规划字段与原因，"
    "不可用于查询/回测）；code 在 P0（ops = != in not_in）。"
    "口径：ratio 一律小数（0.05 = 5%）；字段为 null 表示当日无数据，不是 0；"
    "value_notes 说明 live=true 盘中口径与 code 归一化。"
    "返回：fact.fields[]（name/label/category/type/unit/ops/params/source.column/phase/"
    "queryable/sortable/groupable/description）+ count + value_notes（ratio 是小数、null 语义）。"
    "失败：category/phase 拼错由参数校验直接 422，按响应 detail 改。"
)
async def screen_fields(
    category: Annotated[
        str | None,
        Field(description="quote/flow/valuation/sector/profile，缺省返回全部类别"),
    ] = None,
    phase: Annotated[
        str | None,
        Field(description="P0/P1/P2，缺省 P0（P1 指标需显式传 P1）"),
    ] = None,
) -> dict[str, Any]:
    params = {
        key: value
        for key, value in (("category", category), ("phase", phase))
        if value is not None
    }
    try:
        return await _request("GET", "/api/v1/analysis/screen/fields", params=params)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="回传一条「一句话选股请求」的解析结果（human.screen_request 的唯一回传通道）。"
    "何时用：被 human.screen_request 唤醒时，把 owner 的一句话拆成结构化条件后调用；"
    "这不是聊天，不要用聊天正文回复，也不要直接返回个股列表（前端拿到 parsed 自己查引擎）。"
    "先调 screen_fields 确认字段名/类型/算子（ratio 一律小数，0.05=5%），别凭记忆猜。"
    "参数 request_id：事件 payload 里的 request_id；status：parsed / rejected / failed"
    "（expired 只能服务端写）。"
    "query：DSL {where, order_by, limit, …}，与 screen_query 相同；conditions：逐条"
    "{text, field, op, value} 给人看的解释；unparsed：没识别出的原文片段。"
    "硬约束：status=rejected 必须给 unparsed（否则 422 screen.unparsed_required）；"
    "status=parsed 允许 unparsed 非空（部分识别）。禁止把没把握的片段猜成相近条件。"
    "DSL 不合法会返回 screen.invalid_field/invalid_op/type_mismatch/expr.invalid，"
    "不落结果不发事件，可改一次再提交。"
    "重复提交：内容完全相同返回 deduped=true；内容不同返回 409 screen.request_already_parsed；"
    "请求已过期返回 409 screen.request_expired。"
)
async def screen_result_submit(
    request_id: Annotated[
        str, Field(description="选股请求 id（human.screen_request payload 里的 request_id）")
    ],
    status: Annotated[
        str,
        Field(description="parsed / rejected / failed（expired 只能服务端写）"),
    ],
    query: Annotated[
        dict[str, Any] | None,
        Field(description="选股 DSL（where/order_by/limit），与 screen_query 相同"),
    ] = None,
    conditions: Annotated[
        list[dict[str, Any]] | None,
        Field(description="逐条条件解释 [{text,field,op,value}]"),
    ] = None,
    unparsed: Annotated[
        list[str] | None,
        Field(description="未识别片段原文；status=rejected 时必填"),
    ] = None,
    confidence: Annotated[
        float | None,
        Field(description="解析置信度 0–1", ge=0, le=1),
    ] = None,
    note: Annotated[
        str | None, Field(description="补充说明（≤2000 字）", max_length=2000)
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "status": status,
        "conditions": conditions or [],
        "unparsed": unparsed or [],
    }
    for key, value in (
        ("query", query),
        ("confidence", confidence),
        ("note", note),
    ):
        if value is not None:
            body[key] = value
    try:
        return await _request(
            "POST",
            f"/api/v1/agent/screen/requests/{request_id}/result",
            json=body,
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="选股回测（只读）：把一套选股条件投到一段历史日期上逐交易日扫描，统计 T+3/T+5 前向收益，"
    "并按当日市场情绪分桶给出胜率/平均/中位收益。何时用：验证一个筛选条件历史上是否真的有效、"
    "在不同市场情绪下表现差异；screen_query 只查单一交易日，回答不了这类问题。只读：不写表、不下单、不触发交易。"
    "参数：start_date/end_date 必填 YYYY-MM-DD（自然日跨度 ≤366、区间内交易日 ≤120）；"
    "where 与 screen_query 同一套 DSL（and/or/not/{field,op,value}/expr），缺省=全市场；"
    "include 同 screen_query；order_by 同 screen_query（只决定每个信号日 samples 的输出顺序，不影响统计）；"
    "forward_days 前向周期（交易日数，默认 [3,5]，1..5 个不同的 2..20 整数；N=1 等于买入当日卖出、违反 T+1 不可卖，不接受）；"
    "codes 可选股票池（最多 500 只，sh600519/600519.SH/600519 都会归一化成 600519）；"
    "limit 返回的信号日数（默认 20，最大 120）、offset 信号日偏移（默认 0，offset+limit ≤ 6000）；"
    "sample_limit 每个信号日最多返回多少条样本明细（默认 10，最大 50，0=只要统计）。"
    "支持字段（107 个，名字同 screen_fields）：P0 物理列 46 个 + P1 物化指标 30 个（ma*/ema*/vol_*/"
    "change_pct_2d..60d/up_from_low*/drawdown_from_high*/box_*）+ P1 截面排名 12 个（rank_*/pct_rank_*）"
    "+ lhb_* 12 个 + sector_* 6 个 + limit_up_seal_60d；box_days_* 支持 amp_cap 覆写按信号日现算。"
    "lhb_* / limit_up_seal_60d 为 T 日及之前已结束交易日口径；可用 sector_kind/sector_name 锁定板块。"
    "传 codes 时截面排名只在池内计算。"
    "收益口径：信号基于 T 日收盘后的日线（无未来函数）；入场 = T+1 开盘，出场 = T+N 收盘，"
    "T+N 是 kline_daily 日历上 T 之后第 N 个交易日（周末/节假日顺延，不跳过停牌）；"
    "复权：入场 adj_open 与出场 adj_close 都非空且 >0 用前复权（basis=adj），否则两端统一用不复权 "
    "open/close（basis=raw），绝不混用，price_basis 给出计数。"
    "不可成交/缺数据不当 0，显式计入 excluded：entry_no_bar（T+1 无日线，停牌/未上市）、"
    "entry_limit_up（T+1 开盘价 >= 涨停价买不进）、exit_no_bar（T+N 无日线）、"
    "exit_limit_down（T+N 收盘价 <= 跌停价卖不出）、price_missing（开/收盘或前收盘缺失/非正）；"
    "T+N 超出已有日历记 pending。samples = valid + pending + excluded；胜率=收益>0 的 valid 占比，"
    "只对 valid 算 avg_return/median_return，valid=0 时三者都是 null 不是 0。"
    "情绪分层：不用 emotion_daily.sentiment（与池计数不一致），按 T 日全市场 zt_pool distinct code 数 "
    "zt_count 与 zb_pool distinct code 数 zb_count 确定性分桶：zt_count<40 冰点；zt_count>=90 高潮；"
    "40<=zt_count<90 时 zb_rate=zb_count/(zt_count+zb_count)>=0.40 退潮、<0.30 修复、其余震荡；"
    "池数据未覆盖 T 日记 unknown（不猜，sentiment_metrics 为 null）。"
    "返回 fact：range（区间/信号日数/评估行数）、query（解析后的条件/支持字段数）、"
    "summary.by_forward.<N>（samples/valid/pending/excluded/excluded_by_reason/win_rate/avg_return/"
    "median_return/price_basis{adj,raw}/by_sentiment{冰点,退潮,震荡,修复,高潮,unknown 同结构}）、"
    "summary.missing_by_field（条件字段为 null 不命中的股票数）、summary.empty_reason、"
    "sentiment（分桶规则/逐日分布）、days[]（trade_date/sentiment/sentiment_metrics{zt_count,zb_count,"
    "dt_count,zb_rate}/universe_count/matched_count/sample_codes/samples[]，每条样本含 code/name/board/"
    "is_st/close/include 字段/forward.{N}{status,return,basis,entry_date,exit_date}，"
    "samples_truncated 标记是否被 sample_limit 截断）、pagination{page,page_size,total,total_pages}、limits。"
    "失败：screen.backtest.unknown_key/date_range_invalid/range_too_wide/invalid_forward_days/"
    "invalid_codes/field_unsupported/limit_out_of_range/offset_out_of_range/"
    "sample_limit_out_of_range/no_trading_days/too_many_samples（命中超 20000 条）/day_unavailable、"
    "screen.field_unavailable / indicator.not_ready（当日源表无数据）、"
    "screen.backtest.timeout（超时：缩短区间、缩小 codes 或少用 P1 指标字段）。"
)
async def screen_backtest(
    start_date: Annotated[str, Field(description="起始信号日 YYYY-MM-DD（含）")],
    end_date: Annotated[str, Field(description="结束信号日 YYYY-MM-DD（含）")],
    where: Annotated[
        dict[str, Any] | None,
        Field(description="选股条件 DSL（同 screen_query 的 where）；缺省=全市场无过滤"),
    ] = None,
    forward_days: Annotated[
        list[int] | None,
        Field(description="前向周期（交易日数），默认 [3,5]；1..5 个不同的 2..20 整数"),
    ] = None,
    include: Annotated[
        list[str] | None,
        Field(description="样本额外展示字段（同 screen_query 的 include）"),
    ] = None,
    order_by: Annotated[
        list[str | dict[str, Any]] | None,
        Field(description="每个信号日 samples 的排序（同 screen_query 的 order_by）"),
    ] = None,
    codes: Annotated[
        list[str] | None,
        Field(description="可选股票池（最多 500 只）；指定后截面排名只在池内计算"),
    ] = None,
    limit: Annotated[
        int | None, Field(description="返回的信号日数（默认 20，最大 120）")
    ] = None,
    offset: Annotated[int | None, Field(description="信号日分页偏移（默认 0）")] = None,
    sample_limit: Annotated[
        int | None,
        Field(description="每个信号日最多返回的样本明细条数（默认 10，最大 50，0=不带样本）"),
    ] = None,
    sector_kind: Annotated[
        str | None,
        Field(description="板块口径 concept/industry（仅当条件/展示用到 sector_* 或锁定板块时；默认 concept）"),
    ] = None,
    sector_name: Annotated[
        str | None,
        Field(description="锁定具体板块名（如 光纤概念），需与 sector_kind 配合；不传则取当日涨幅最高的命中板块"),
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"start_date": start_date, "end_date": end_date}
    for key, value in (
        ("where", where),
        ("forward_days", forward_days),
        ("include", include),
        ("order_by", order_by),
        ("codes", codes),
        ("limit", limit),
        ("offset", offset),
        ("sample_limit", sample_limit),
        ("sector_kind", sector_kind),
        ("sector_name", sector_name),
    ):
        if value is not None:
            body[key] = value
    try:
        return await _request(
            "POST", "/api/v1/analysis/screen/backtest", json=body
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="盘中回放与同链路日内回测（只读）：按事件时间重放已落库的 3 秒 tick+五档盘口"
    "（quote_tick/quote_book；某票-日完全没有 tick 时回退 5 分钟线 kline_minute，仅价格、无盘口，"
    "会显式标 source=kline_minute 并因无盘口撮合不了），用与模拟盘同一套撮合/费用/拒单口径"
    "（plan_order_fills 五档吃单+贴板排队、涨跌停/价格笼子/整手/T+1/资金与 mandate 闸门、"
    "佣金万2.5最低5+卖出印花0.05%+过户0.001%）模拟在盘中按策略买卖，输出收益/回撤/胜率/盈亏比/"
    "费用/滑点/换手/暴露/拒绝原因/缺失占比与按板块·时段·市场阶段拆分。"
    "何时用：检验日内打法（打板/低吸/做 T/止损）在真实分时节奏下的表现——日线选股回测 screen_backtest "
    "只能按 T+1 开盘/T+N 收盘成交，回答不了盘口承接、封板排队、盘中离场的问题。"
    "只读：不写表、不碰真实账户、不自动下单。"
    "参数：start_date/end_date 必填 YYYY-MM-DD（自然日跨度 ≤90，回放交易日 ≤20）；"
    "strategy 必填，三选一：{kind:'declarative', params, signals?} 用 params 自动规则"
    "（entry_start/entry_end/exit_time/trigger=none|pullback|breakout/trigger_pct/stop_loss_pct/"
    "take_profit_pct/sizing_pct/max_positions/auto_rules）或显式 signals[{code,side,at,date?,qty?,"
    "sizing_pct?,limit_price?,reason?}]；{kind:'screen', screen:{where,order_by,limit,codes}} 复用"
    "选股条件 DSL，每个信号日 T 收盘后选出的票在下一交易日盘中按 params 交易；"
    "{kind:'playbook', playbook_key|template} 读打法账本模板（sizing_pct/stop_loss_pct/take_profit_pct/"
    "entry_window/exit/trigger…），无法解释的键忽略并告警 playbook.unsupported_template_keys；"
    "codes 可选扫描池（≤200 只）；signals 最多 200 条；"
    "config 可选：initial_capital（默认 1000000）、max_book_age_seconds（默认 10，盘口过期不撮）、"
    "max_quote_age_seconds（默认 60）、decision_lag_seconds（默认 0，决策延后，防未来函数）、"
    "let_ratio（贴板排队让位比例 0..1）、queue_enabled（默认 true）、max_orders（≤2000）、"
    "account_rules（默认仅主板+mandate 20%/100%/3%/5 笔；回测非主板需显式 allowed_boards）、"
    "market_regimes{variant 日期→阶段标签}；snapshot_id 可选，只用于结果溯源回显。"
    "口径：事件时间=行情 ts，决策只用 ts ≤ 当前时刻的帧；买入默认按最新盘口 ask 侧限价（price_offset_bps "
    "可调），成交价=五档加权均价并记滑点；涨停/跌停贴板走排队（首次贴板不成交，需封单消耗或让位），"
    "停牌/无盘口（book.missing）/盘口过期（book.stale）/缺行情（quote.missing）显式记 gap 不当 0；当日买入 T+1 才可卖；日终未成交单作废。"
    "结果：fact 含 input（source/snapshot_id/data_fingerprint/granularity/sources/区间/股票数）、"
    "strategy、config、summary（total_return/max_drawdown/win_rate/profit_loss_ratio/expectancy/"
    "fees_total/slippage_cost/turnover_ratio/avg_exposure/flat_day_ratio/rejections/rejection_counts/"
    "t1_blocks/missing_data_ratio/warnings[]/conclusion_allowed+conclusion_note）、"
    "metrics_by{board,session,market_phase}（组内样本<10 标 insufficient_sample）、daily[]、"
    "closed_trades/fills/orders/rejections 各前 20 条（带 *_total 与 truncated）、"
    "gaps{counts,events 前 20}、data_quality{with_frames/with_book/missing_* 等}。"
    "conclusion_allowed=false（合成信号、成交<30 笔、缺失>50%、或只有 1 个交易日）时不得把收益当结论。"
    "失败：replay.invalid_request（字段/范围/参数越界）、replay.too_large"
    "（股票数×交易日>200）、replay.timeout（缩短区间/减少股票）、screen.no_candidates（筛选无命中）、"
    "screen.*（筛选条件本身非法，同 screen_backtest）。"
)
async def intraday_replay(
    start_date: Annotated[str, Field(description="起始交易日 YYYY-MM-DD（含）")],
    end_date: Annotated[str, Field(description="结束交易日 YYYY-MM-DD（含，跨度 ≤90 自然日）")],
    strategy: Annotated[
        dict[str, Any],
        Field(description="策略定义：{kind: declarative|screen|playbook, params, signals, screen, playbook_key, template}"),
    ],
    codes: Annotated[
        list[str] | None,
        Field(description="扫描池股票代码（≤200 只）；screen 策略可省略"),
    ] = None,
    config: Annotated[
        dict[str, Any] | None,
        Field(description="引擎配置：initial_capital/max_book_age_seconds/max_quote_age_seconds/decision_lag_seconds/let_ratio/queue_enabled/max_orders/account_rules/market_regimes"),
    ] = None,
    snapshot_id: Annotated[
        str | None,
        Field(description="可选数据快照 ID，只用于结果溯源回显"),
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "start_date": start_date,
        "end_date": end_date,
        "strategy": strategy,
    }
    for key, value in (
        ("codes", codes),
        ("config", config),
        ("snapshot_id", snapshot_id),
    ):
        if value is not None:
            body[key] = value
    try:
        return await _request(
            "POST", "/api/v1/analysis/intraday-replay", json=body
        )
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 策略规则（item 637 S1）


@server.tool(
    description="创建一条盘中策略规则并生成 v1 草稿（S1 只建规则/存草稿/校验，不下单、不写信号）。"
    "何时用：要把一套盘中可解释规则（universe 选股代码、entry/exit/protect 条件、limits 日内上限、"
    "binding 绑定试验预算与打法版本）登记进策略执行层时；建完先 strategy_rule_save_draft 再 "
    "strategy_rule_validate。"
    "参数：account_id 必填（只能是自己归属的账户）；name 必填（1–80 字）；rule_key 可选机器标识"
    "（^[a-z0-9][a-z0-9_-]{2,39}$，缺省自动生成）；spec 可选（schema_version=1 的规则 JSON，可后补）；"
    "agent_id 仅 owner 可传（须已绑定账户），agent 凭证下恒取自身。"
    "返回：fact.rule（id/rule_key/name/account_id/agent_id/user_id/current_version/status=...）、"
    "fact.version（v1 草稿）、fact.versions（摘要列表）、fact.current_version、fact.auto_stop_reason、"
    "fact.replay_gate / fact.shadow（当前版本最新门槛与影子观察进度，未产生时为 null）。"
    "失败：strategy.admin_readonly（管理员对规则只读）、strategy.rule.account_forbidden（账户不是自己的）、"
    "strategy.account_not_found、strategy.rule_key_conflict（rule_key 已被占用）、"
    "strategy.rule.invalid_name / strategy.rule.invalid_key / binding.agent_not_bound。"
)
async def strategy_rule_create(
    account_id: Annotated[str, Field(description="绑定资金账户 id（UUID）；只能是自己归属的账户")],
    name: Annotated[str, Field(description="规则名（1–80 字）", max_length=80)],
    agent_id: Annotated[
        str | None,
        Field(description="执行 agent id（UUID）；仅 owner 可传，须已绑定该账户；agent 凭证忽略此参数"),
    ] = None,
    rule_key: Annotated[
        str | None,
        Field(
            description="机器标识（^[a-z0-9][a-z0-9_-]{2,39}$）；省略自动生成 rule_xxxxxxxx",
            max_length=40,
        ),
    ] = None,
    spec: Annotated[
        dict[str, Any] | None,
        Field(description="规则 spec（schema_version=1，见 docs/design/intraday-strategy-execution.md §4）；可留空后存草稿"),
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"account_id": account_id, "name": name}
    for key, value in (
        ("agent_id", agent_id),
        ("rule_key", rule_key),
        ("spec", spec),
    ):
        if value is not None:
            body[key] = value
    try:
        return await _request("POST", "/api/v1/strategy/rules", json=body)
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="保存策略规则某个 draft 版本的草稿（覆盖整份 spec，含 binding）；重算规范 spec_hash。"
    "何时用：新建规则后补全/修改规则 JSON，或修正校验错误后再校验；仅 draft 版本可改，"
    "validated 及以上状态会被拒。"
    "参数：rule_id 必填；version 必填；spec 必填（schema_version=1 规则 JSON，含 binding.budget_id/"
    "playbook_key/playbook_version）。"
    "返回：fact.rule、fact.version（含 spec/spec_hash/status=draft）、fact.spec_hash。"
    "失败：strategy.rule_not_found / strategy.rule_version_not_found、strategy.admin_readonly、"
    "state.invalid_transition（版本非 draft）、strategy.rule.invalid_spec。"
)
async def strategy_rule_save_draft(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（从 1 起，须为 draft）", ge=1)],
    spec: Annotated[
        dict[str, Any],
        Field(description="规则 spec（schema_version=1，含 binding）；覆盖整份草稿"),
    ],
) -> dict[str, Any]:
    try:
        return await _request(
            "PUT",
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}",
            json={"spec": spec},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="校验策略规则版本（两层：静态白名单 + 数据库绑定）；通过则 draft → validated，"
    "并钉住 trial_budget_id/playbook_key/playbook_version；失败返回逐项 errors 且状态不变。"
    "何时用：存完草稿后执行；errors 里 path（如 $.entry.when / $.binding.budget_id）指向要改的字段。"
    "参数：rule_id 必填；version 必填（须为 draft）。"
    "返回：通过 fact.ok=true、fact.errors=[]、fact.warnings[]、fact.spec_hash、fact.validate_report、"
    "fact.rule、fact.version（status=validated）；失败 fact.ok=false、fact.errors[{code,path,message}]、"
    "fact.validate_report（同次写回版本行）。"
    "失败：strategy.rule_not_found / strategy.rule_version_not_found、strategy.admin_readonly、"
    "state.invalid_transition（版本非 draft）；校验不通过不是异常，看 fact.errors。"
)
async def strategy_rule_validate(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（须为 draft）", ge=1)],
) -> dict[str, Any]:
    path = f"/api/v1/strategy/rules/{rule_id}/versions/{version}/validate"
    try:
        return await _request("POST", path)
    except ArenaError as exc:
        if exc.code == "strategy.rule.validation_failed":
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            report = detail.get("validate_report")
            checked_at = report.get("checked_at") if isinstance(report, dict) else None
            return {
                "fact": {
                    "ok": False,
                    "errors": detail.get("errors") or [],
                    "spec_hash": detail.get("spec_hash"),
                    "validate_report": report,
                },
                "gap": None,
                "evidence": f"REST POST {path}",
                "as_of": checked_at,
            }
        return _gap(exc)


@server.tool(
    description="查看策略规则详情（只读）：当前版本、全部版本摘要、当前门槛与影子进度占位、"
    "最近自动停用原因。何时用：核对某条规则当前状态/校验结果/绑定预算版本。"
    "参数：rule_id 必填。"
    "返回：fact.rule、fact.version（当前版本完整 spec 与 validate_report）、fact.versions（各版本摘要）、"
    "fact.current_version、fact.auto_stop_reason、fact.replay_gate / fact.shadow（当前版本最新门槛与影子观察进度，未产生时为 null）。"
    "失败：strategy.rule_not_found（不存在或不在你的可见范围内，不泄露存在性）。"
)
async def strategy_rule_get(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request("GET", f"/api/v1/strategy/rules/{rule_id}")
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="列出可见范围内的策略规则（按创建时间倒序）；owner 只看自己范围、agent 只看自己、"
    "admin 全部。何时用：找 rule_id、按状态/账户筛选规则。"
    "参数：account_id 可选（UUID，按账户过滤）；status 可选（draft/validated/replay_checked/shadow/"
    "active/paused/standby/auto_stopped/retired）；limit 默认 50（1–200）；offset 默认 0。"
    "返回：fact.items[]（规则字段 + spec_hash/validated_at/auto_stop_reason/trial_budget_id/"
    "playbook_key/playbook_version）、fact.total、fact.limit、fact.offset。"
    "失败：strategy.rule.invalid_status / strategy.rule.invalid_pagination 按提示改正；范围外的账户只返回空列表。"
)
async def strategy_rule_list(
    account_id: Annotated[str | None, Field(description="按账户过滤（UUID）；省略=全部可见账户")] = None,
    status: Annotated[
        str | None,
        Field(description="按状态过滤：draft/validated/replay_checked/shadow/active/paused/standby/auto_stopped/retired"),
    ] = None,
    limit: Annotated[int | None, Field(description="每页条数（1–200，默认 50）", ge=1, le=200)] = None,
    offset: Annotated[int | None, Field(description="偏移（≥0，默认 0）", ge=0)] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for key, value in (
        ("account_id", account_id),
        ("status", status),
        ("limit", limit),
        ("offset", offset),
    ):
        if value is not None:
            params[key] = value
    try:
        return await _request("GET", "/api/v1/strategy/rules", params=params or None)
    except ArenaError as exc:
        return _gap(exc)


# --------------------------------------------------------------------- 策略规则（item 640 S2）


@server.tool(
    description="对策略规则版本跑 636 盘中回放门槛（写）：三条件判定 + 30 天有效期；"
    "通过则 validated → replay_checked，失败留 validated 并在 fact.reason_code 给出原因。"
    "何时用：版本 validated 后、进影子（strategy_rule_shadow）之前必须跑；改过 spec 需重跑。"
    "参数：rule_id 必填；version 必填（须为 validated）；start_date/end_date 可选 YYYY-MM-DD"
    "（缺省最近 20 个交易日，跨度 ≤36 自然日）；config 可选（636 回放 config 覆盖项白名单）。"
    "返回：fact.conclusion_allowed（是否通过）、fact.reason_code（gate.not_allowed / "
    "gate.insufficient_trades / gate.engine_mismatch / gate.spec_hash_mismatch / gate.missing_fingerprint）、"
    "fact.status（通过 replay_checked / 失败 validated）、fact.replay_gate（门槛记录）、"
    "fact.summary（636 回放 summary 原结果）、fact.input / fact.warnings / fact.data_fingerprint。"
    "失败：strategy.feature_disabled（总闸未开 503）、strategy.rule_not_found / "
    "strategy.rule_version_not_found、strategy.admin_readonly、state.invalid_transition（非 validated）、"
    "strategy.gate.range_too_wide / strategy.gate.invalid_config 等 422。"
)
async def strategy_rule_run_gate(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（须为 validated）", ge=1)],
    start_date: Annotated[
        str | None,
        Field(description="回放开始日 YYYY-MM-DD；缺省最近 20 个交易日（与 end_date 跨度 ≤36 自然日）"),
    ] = None,
    end_date: Annotated[
        str | None, Field(description="回放结束日 YYYY-MM-DD；缺省今日")
    ] = None,
    config: Annotated[
        dict[str, Any] | None,
        Field(description="636 回放 config 覆盖项（白名单键；不接受 account_rules）"),
    ] = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for key, value in (
        ("start_date", start_date),
        ("end_date", end_date),
        ("config", config),
    ):
        if value is not None:
            body[key] = value
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}/replay-gate",
            json=body or None,
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="让已过回放门槛的规则版本进入影子观察（写）：replay_checked → shadow，重置影子观测起点；"
    "影子只评估条件并写影子信号，不下单、不冻结、不进预算。"
    "何时用：strategy_rule_run_gate 通过且门槛未过期后调用；影子资格达标（1800 秒 / 20 次评估 / "
    "0 不变量错误）后再 strategy_rule_activate。"
    "参数：rule_id 必填；version 必填（须为 replay_checked）。"
    "返回：fact.status=shadow、fact.shadow_reset=true、fact.observation（资格进度与阈值）。"
    "失败：strategy.feature_disabled 503、strategy.rule_not_found / strategy.rule_version_not_found、"
    "strategy.admin_readonly、state.invalid_transition（非 replay_checked）、strategy.gate_expired、"
    "strategy.state_conflict（门槛未通过或缺失，看 detail.unmet）。"
)
async def strategy_rule_shadow(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（须为 replay_checked）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}/shadow",
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="启用规则版本（写）：接受 shadow / standby / auto_stopped / paused → active；"
    "要求门槛最新一条有效且未过期（过期 409 strategy.gate_expired）+ 总闸未拦截（kill_switch / 账户开关 / "
    "agent 存在且 active 且 autoexec_enabled）+ 预算 active 且 account/agent/打法绑定一致 + 未超启用上限 200。"
    "仅 shadow 来源校验影子资格（covered_seconds≥1800、evaluations≥20、invariant_errors=0）；"
    "standby/paused/auto_stopped 恢复按设计不要求影子资格。"
    "同规则其它 active 版本自动降级为 standby（S2 只改状态，不撤单不产生真实下单，撤在途留给 S3）。"
    "何时用：shadow 资格达标后，或恢复 standby/paused/auto_stopped 版本时。"
    "参数：rule_id 必填；version 必填（须为 shadow/standby/auto_stopped/paused）。"
    "返回：fact.status=active、fact.activated_at、fact.gate_expires_at、fact.shadow（影子资格进度）。"
    "失败：strategy.feature_disabled 503、strategy.admin_readonly、state.invalid_transition、"
    "strategy.gate_expired、strategy.switch_blocked（总闸，detail.blocked 含 kill_switch/account_switch/"
    "agent_missing/agent_deleted/agent_inactive/autoexec_disabled）、"
    "strategy.state_conflict（影子资格未达/预算不可用/绑定不一致/超上限，detail.unmet 列出未满足项）。"
)
async def strategy_rule_activate(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（须为 shadow/standby/auto_stopped/paused）", ge=1)],
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}/activate",
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="暂停策略规则版本（写）：该版本与同规则 active/standby 一起 active/standby → paused；"
    "停新开仓，默认 drain-only（已在途 BUY 可成交、退出/OCO 照常），cancel_open_buys=true 才追加"
    "best-effort 撤未成交 BUY。admin 允许紧急暂停（不做只读 403）。"
    "何时用：需要临时停新开仓但保留在途单与退出保护时；要永久停用改用 strategy_rule_retire。"
    "参数：rule_id 必填；version 必填；cancel_open_buys 可选默认 false；reason 可选（≤500 字）。"
    "返回：fact.status=paused、fact.paused_versions、fact.cancelled_orders（按版本号计撤单数）。"
    "失败：strategy.feature_disabled 503、strategy.rule_not_found / strategy.rule_version_not_found、"
    "state.invalid_transition（非 active/standby）、strategy.rule_invalid_key。"
)
async def strategy_rule_pause(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（须为 active/standby）", ge=1)],
    cancel_open_buys: Annotated[
        bool, Field(description="是否追加撤该版本未成交 BUY（默认 false=保留在途）")
    ] = False,
    reason: Annotated[str | None, Field(description="暂停原因（≤500 字）")] = None,
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}/pause",
            json={"cancel_open_buys": cancel_open_buys, "reason": reason},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="恢复策略规则版本（写）：paused/standby/auto_stopped → active；"
    "重新校验回放门槛仍有效且未过期、五层总闸（kill_switch/账户开关/agent active+autoexec/预算）"
    "与全局上限 200；同规则已有其它 active 时本版本回 standby。admin 只读 403。"
    "何时用：暂停排查后恢复自动执行，或自动停用修复原因后恢复。"
    "参数：rule_id 必填；version 必填；reason 可选（≤500 字）。"
    "返回：fact.status（active 或 standby）、fact.activated_at、fact.gate_expires_at、fact.standby。"
    "失败：strategy.feature_disabled 503、strategy.admin_readonly、state.invalid_transition、"
    "strategy.gate_expired、strategy.switch_blocked（detail.blocked）、"
    "strategy.state_conflict（门槛未通过/预算不可用/超上限，detail.unmet）。"
)
async def strategy_rule_resume(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[int, Field(description="版本号（paused/standby/auto_stopped）", ge=1)],
    reason: Annotated[str | None, Field(description="恢复原因（≤500 字）")] = None,
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/rules/{rule_id}/versions/{version}/resume",
            json={"reason": reason},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="退役策略规则或单个版本（写，不可逆）：任意非 retired → retired；"
    "单版本传 version，整规则不传；同 auto_stop 撤离（best-effort 撤未成交 BUY + 成交前守卫拒 BUY，"
    "退出/OCO 保留）。admin 允许紧急退役。"
    "何时用：策略不再使用、需要终态关闭时；临时停用请用 strategy_rule_pause。"
    "参数：rule_id 必填；version 可选（缺省整规则）；confirm 必须 true；reason 可选（≤500 字）。"
    "返回：fact.rule_status、fact.scope、fact.retired_versions、fact.cancelled_orders。"
    "失败：strategy.feature_disabled 503、strategy.rule.confirm_required 422、strategy.rule_not_found / "
    "strategy.rule_version_not_found、state.invalid_transition（已 retired）。"
)
async def strategy_rule_retire(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    confirm: Annotated[bool, Field(description="必须显式 true（不可逆终态）")],
    version: Annotated[int | None, Field(description="仅退役该版本号；缺省整规则", ge=1)] = None,
    reason: Annotated[str | None, Field(description="退役原因（≤500 字）")] = None,
) -> dict[str, Any]:
    try:
        return await _request(
            "POST",
            f"/api/v1/strategy/rules/{rule_id}/retire",
            json={"version": version, "confirm": confirm, "reason": reason},
        )
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="策略执行健康快照（读）：返回总开关、行情环可用性、最近一拍时点/耗时、active/shadow 版本数、"
    "超时 claimed 信号数、24h 自动停用数、过期门槛数、kill_switch、账户开关开启数、孤儿持仓数与特征目录版本；"
    "gap 列出配置不一致与 runner 未运行。owner/admin 看全局计数，agent 仅自己可见版本。"
    "何时用：排查策略为何没有下单/自动停用/是否卡住时。"
    "参数：无。"
    "返回：fact 13 字段 + gap + as_of；不写库、不唤醒模型、不新增事件。"
    "失败：认证/权限失败（401/403）。"
)
async def strategy_rule_health() -> dict[str, Any]:
    try:
        return await _request("GET", "/api/v1/strategy/strategy-health")
    except ArenaError as exc:
        return _gap(exc)


MAX_SIGNAL_TOOL_LIMIT = 50


async def _resolve_rule_version(rule_id: int, version: int | None) -> int:
    """`version` 省略时取规则当前版本号（读 `GET /rules/{id}` 的 `fact.current_version`）。"""
    if version is not None:
        return version
    detail = await _request("GET", f"/api/v1/strategy/rules/{rule_id}")
    fact = detail.get("fact") if isinstance(detail, dict) else None
    current = fact.get("current_version") if isinstance(fact, dict) else None
    if current is None:
        raise ArenaError(
            f"策略规则 {rule_id} 暂无当前版本",
            code="strategy.rule_version_not_found",
        )
    return int(current)


@server.tool(
    description="列出某条策略规则某版本的信号（只读，按 id 倒序）；影子/实盘触发、下单、拒单都落在这里。"
    "何时用：盘后复盘策略为何没下单（看 rejected + reject_code）、看影子触发、找 signal_id 查详情。"
    "参数：rule_id 必填；version 缺省取当前版本；status 可选（claimed/shadow/placed/rejected/error）；"
    "mode 可选（live/shadow）；code 可选（证券代码）；trade_date 可选（YYYY-MM-DD，规范名）；"
    "date 可选（历史别名，与 trade_date 等价）；两者同给且不是同一天时 REST 返回 422 "
    "invalid_argument.conflicting_trade_date；"
    "limit 默认 50（超过 50 按 50 截断，返回 fact.truncated=true）；offset 默认 0。"
    "返回：fact.rule_id、fact.version、fact.items[]（含 features/snapshot/reject_code/as_of/order_id 等）、"
    "fact.total、fact.limit、fact.offset、fact.truncated；无信号时 items 为空数组。"
    "失败：strategy.rule_not_found / strategy.rule_version_not_found、strategy.signal.invalid_filter、"
    "invalid_argument.conflicting_trade_date 按提示改正。"
)
async def strategy_rule_signals(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[
        int | None, Field(description="规则版本号；缺省取当前版本", ge=1)
    ] = None,
    status: Annotated[
        str | None, Field(description="按状态过滤：claimed/shadow/placed/rejected/error")
    ] = None,
    mode: Annotated[str | None, Field(description="按模式过滤：live/shadow")] = None,
    code: Annotated[str | None, Field(description="按证券代码过滤")] = None,
    trade_date: Annotated[
        str | None,
        Field(description="按交易日过滤 YYYY-MM-DD（规范名；别名 date 等价，同给且不一致报冲突）"),
    ] = None,
    date: Annotated[
        str | None,
        Field(description="按交易日过滤 YYYY-MM-DD（历史别名，等同 trade_date）"),
    ] = None,
    limit: Annotated[
        int,
        Field(description="每页条数（默认 50；超过 50 按 50 截断并置 fact.truncated=true）", ge=1, le=200),
    ] = MAX_SIGNAL_TOOL_LIMIT,
    offset: Annotated[int, Field(description="分页偏移（≥0）", ge=0)] = 0,
) -> dict[str, Any]:
    try:
        resolved = await _resolve_rule_version(rule_id, version)
        capped = min(limit, MAX_SIGNAL_TOOL_LIMIT)
        params: dict[str, Any] = {"limit": capped, "offset": offset}
        if status is not None:
            params["status"] = status
        if mode is not None:
            params["mode"] = mode
        if code is not None:
            params["code"] = code
        if trade_date is not None:
            params["trade_date"] = trade_date
        if date is not None:
            params["date"] = date
        data = await _request(
            "GET",
            f"/api/v1/strategy/rules/{rule_id}/versions/{resolved}/signals",
            params=params,
        )
        fact = data.get("fact") if isinstance(data, dict) else None
        if isinstance(fact, dict):
            fact["version"] = resolved
            shown = len(fact.get("items") or [])
            total = int(fact.get("total") or 0)
            fact["truncated"] = limit > MAX_SIGNAL_TOOL_LIMIT or (offset + shown) < total
        return data
    except ArenaError as exc:
        return _gap(exc)


@server.tool(
    description="按交易日聚合某条策略规则某版本的运行统计（只读）：信号/发单/拒单/成交/退出/影子/覆盖率/未触发原因。"
    "何时用：看策略某天评估了多少、为什么没触发（skips 原因计数）、成交与已实现盈亏、影子进度。"
    "参数：rule_id 必填；version 缺省取当前版本；start_date/end_date 可选（严格 YYYY-MM-DD，含端点，区间最宽 366 天含首尾；只传一侧时另一侧按该版本数据覆盖边界补齐后仍受 366 天上限）。"
    "返回：fact.days[]（按交易日升序：signals（live/shadow/placed_legs/reject_codes）、fills、exits、stats（覆盖率与影子）、"
    "skips[]）、fact.totals、fact.day_count；缺数据的来源保持 null 不补 0；区间内无记录时 fact.days=[] 且 gap 说明原因。"
    "失败：strategy.rule_not_found / strategy.rule_version_not_found、strategy.stats.invalid_filter 按提示改正。"
)
async def strategy_rule_stats(
    rule_id: Annotated[int, Field(description="策略规则 id", ge=1)],
    version: Annotated[
        int | None, Field(description="规则版本号；缺省取当前版本", ge=1)
    ] = None,
    start_date: Annotated[
        str | None, Field(description="统计开始日，严格 YYYY-MM-DD（含）；只传一侧时结束日取数据覆盖边界")
    ] = None,
    end_date: Annotated[
        str | None, Field(description="统计结束日，严格 YYYY-MM-DD（含）；只传一侧时开始日取数据覆盖边界")
    ] = None,
) -> dict[str, Any]:
    try:
        resolved = await _resolve_rule_version(rule_id, version)
        params: dict[str, Any] = {}
        if start_date is not None:
            params["start_date"] = start_date
        if end_date is not None:
            params["end_date"] = end_date
        return await _request(
            "GET",
            f"/api/v1/strategy/rules/{rule_id}/versions/{resolved}/stats",
            params=params,
        )
    except ArenaError as exc:
        return _gap(exc)


def main(argv: list[str] | None = None) -> None:
    """stdio 启动（本机调试；Claude Code / Codex CLI 用的是远程 HTTP 传输）。

    凭据只从显式参数取：`--api-key-file`（推荐）→ `--api-key`。**不读环境变量**：
    `ARENA_API_KEY` 是全机共享名，同机多个 agent 时会拿到别人的 key。
    """
    import argparse
    from pathlib import Path

    global API_KEY, BASE_URL, SESSION_ID
    parser = argparse.ArgumentParser(
        prog="python -m app.agent.api.mcp_server",
        description="ashare-arena MCP Server（stdio 本机调试传输）",
    )
    parser.add_argument("--base-url", default=BASE_URL, help="后端地址（默认取 public_base_url）")
    parser.add_argument("--api-key", default="", help="agent apikey（不推荐：明文会进进程列表）")
    parser.add_argument(
        "--api-key-file",
        default="",
        help="只含 apikey 的文件（推荐）；与 --api-key 同时给时以文件为准",
    )
    parser.add_argument("--session", default="", help="会话号（唤醒上下文），可省略")
    args = parser.parse_args(argv)

    BASE_URL = args.base_url.rstrip("/")
    SESSION_ID = args.session.strip()
    if args.api_key_file:
        try:
            API_KEY = Path(args.api_key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            parser.error(f"读取 --api-key-file 失败：{exc}")
    else:
        API_KEY = args.api_key.strip()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
