"""事件类型目录（唯一事实来源：`docs/event-catalog.md`）。

**新增事件类型先改文档，再改这里**——不要在业务代码里临时发明 type。
`EVENT_SEVERITY` 是 type → severity 的注册表；发布时用它兜底 severity，
避免调用方漏传导致 P0 事件被当 P2 合并掉。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.shared.events.domain.models import Severity

#: Agent 一轮回复的输出事实。生产者（turns.py）与消费者（投递规划）共用这个常量，
#: 避免「reply / replied」两种拼法在各处静默漂移。
AGENT_REPLY_TYPE = "agent.reply"

#: 平台排定的「整理长期记忆」节律（owner 2026-12-05）。与 `schedule.open` 等
#: agent 自排节律不同，这一条由平台每天兜底投递，保证不读 AGENTS.md 的 agent
#: 也会被叫醒整理一次；agent 仍可用 `wake_schedule` 自己加时点。
HOUSEKEEPING_EVENT_TYPE = "schedule.housekeeping"

#: 平台排定的「交易复盘」节律（片 A · 自主进化 Phase 1）。与 `schedule.reflect`
#: 的区别：`reflect` 是 agent 自己声明的时点、payload 只有议程信息；这一条由平台在
#: 日终权益快照之后投递，payload 带当日客观成绩（收益/回撤/成交/持仓/名次/基准），
#: 让复盘有数据可依，而不是「我觉得还行」。只投给当日有成交的 active agent。
TRADING_REVIEW_EVENT_TYPE = "schedule.trading_review"

# type -> 默认 severity（0=P0 1=P1 2=P2）
EVENT_SEVERITY: dict[str, int] = {
    # market（行情）
    "market.limit_up": int(Severity.P1),
    # 炸板 P1 而不是 P0（item 288 片2）：实现从第一天就按 P1 发（`system/domain/pulse_rules.py`
    # 的 `pool_signals` 硬写 severity=1），真库 454 行全是 1——目录写 P0 只是让兜底值漂移。
    # 而且炸板是**全市场广播**（不按 agent 收敛），P0 会绕过静默时段/唤醒笔数/token 三闸，
    # 每天几十条直接吃穿每个 agent 的预算（审计 §4.2）。
    "market.break_board": int(Severity.P1),
    "market.limit_down": int(Severity.P1),
    # 观察池标的触及涨跌停：定向给 watch 的 owner（watch 评估器产出）
    "market.watch_hit": int(Severity.P1),
    "market.sector_surge": int(Severity.P1),
    # 盘中全市场箱体突破：定时扫描拍产出，P1 广播（每票当日只发一次，dedupe 收敛）
    "market.box_breakout": int(Severity.P1),
    "market.lhb_publish": int(Severity.P2),
    "market.zt_pool_final": int(Severity.P2),
    "market.minute": int(Severity.P2),
    "market.news_flash": int(Severity.P1),
    # risk（风控）
    "risk.stop_loss": int(Severity.P0),
    "risk.take_profit": int(Severity.P1),
    "risk.anomaly_pause": int(Severity.P0),
    "risk.daily_loss_limit": int(Severity.P0),
    # trading（交易）
    "trading.order_filled": int(Severity.P1),
    "trading.order_partial": int(Severity.P2),
    "trading.order_rejected": int(Severity.P1),
    "trading.order_cancelled": int(Severity.P2),
    "trading.order_expired": int(Severity.P2),
    # 默认 P1；`oco_stop`/`stop_loss` 发事件时按 kind 覆盖为 P0（执行链 §8.2）
    "trading.order_triggered": int(Severity.P1),
    # 资金变化（item 273-S2b）：本金池分配/撤回、比赛入金/报名费/奖金/退款。P1 而不是 P2——
    # 钱变了必须立刻让 agent 知道（`capital_delta`），不能等到「下次同类事件合并」才提醒。
    # 必须定向（payload 带 `agent_id`），池级变化按 agent 各发一条。
    "trading.capital_changed": int(Severity.P1),
    # 09:25 开盘集合竞价结算：按账户发（只叫醒在这只票上挂了竞价单的 agent）。
    # P1——开盘价是当日交易的核心事实，但不必抢 P0 事故通道。
    "trading.auction_settled": int(Severity.P1),
    # agent（agent 自身）
    "agent.agenda_due": int(Severity.P1),
    # 唤醒预算耗尽可见信号（item 583）：当日唤醒次数已达上限、P1/P2 事件被拦在
    # wake_queue 外时，每 agent 每日发一条。P2 且不默认订阅——它是给 owner/后台看的
    # 摘要，本身不唤醒 agent（发布时 `wake_agents=False`），避免递归消耗同一预算。
    "agent.wake_budget_exhausted": int(Severity.P2),
    # 承诺未核验（item 622）：绑定议程过了执行窗，判定仍是 missed/failed/
    # unproven/partial 时由后台核验作业推给 owner（同 occurrence+状态只报一次）。
    # 发布时 `wake_agents=False`：给 owner 看，不唤醒 agent、不耗唤醒预算。
    "agent.commitment_unfulfilled": int(Severity.P1),
    # 平台能力升级（item 632）：某 agent 的 skill / listener 版本真实变化（A→B，含回滚）。
    # 只作审计/可见记录，唤醒告知由下一次正常唤醒的 prompt 动态段附带；
    # 发布时 `wake_agents=False`（不额外叫醒、不入队、不占唤醒预算）。
    "agent.capability_upgraded": int(Severity.P2),
    # 生命周期：解绑（换引擎）/ 删除 / 启停用，定向给该 agent 的 listener 做本地清理或停跑
    "agent.unbound": int(Severity.P1),
    "agent.deleted": int(Severity.P0),
    "agent.status_changed": int(Severity.P1),
    # 配置变更（item 273-S2a）：角色/打法/订阅/额度/mandate 等被改。统一 P2——它不是安全
    # 事件，也不该抢 P0/P1 的通道；已排队的同类唤醒直接合并，真正需要重建会话的下一次
    # 唤醒用 `rebuild_key` 判定。**不可退订**（配置事实变更的唯一通知渠道）。
    "agent.config_changed": int(Severity.P2),
    # 配置变更申请（D4）：agent 想换角色，等 owner 批。P1 而不是 P2——它的读者是 owner，
    # 不批就一直是 pending（agent 自己不会重试），跟「配置已改」那种知会不是一类。
    "agent.config_requested": int(Severity.P1),
    # schedule（节律）
    "schedule.open": int(Severity.P1),
    "schedule.pre_plan": int(Severity.P1),
    "schedule.auction": int(Severity.P1),
    "schedule.close": int(Severity.P1),
    "schedule.reflect": int(Severity.P1),
    "schedule.research": int(Severity.P2),
    # 记忆整理：平台每天收盘后兜底投递（P2，不抢盘后复盘/研究的通道；只投给
    # 对应 agent，撞预算闸就等下一次）。agent 也可以自己用 wake_schedule 加时点。
    "schedule.housekeeping": int(Severity.P2),
    # 交易复盘：平台在日终权益快照之后（15:45）投给当日有成交的 agent。P2 与
    # housekeeping 同档：它是「收盘后该做的事」，不抢 P0/P1 的风控与行情通道。
    "schedule.trading_review": int(Severity.P2),
    # system（系统）
    "system.kill_switch": int(Severity.P0),
    # 执行端失联（item 204）：listener 心跳停超阈值由后台巡检产出，定向给该 agent 并
    # 通知 owner。P1 而不是 P0——交易、风控、数据采集都不依赖它，但人必须知道
    # 「这个 agent 现在没人跑」，所以也不能降成 P2 被同类合并吞掉。
    "system.listener_lost": int(Severity.P1),
    # 源级健康迁移（P2.5）：`(源, 能力)` 从 ok/degraded 变成 cooling（或 disabled），
    # 以及恢复回 ok。P2 而不是 P1——数据源降级不是安全事件，但要让运营看得到
    # 「哪个源的哪条链路在漂移」，否则选路结果只能靠翻日志。
    "system.source_degraded": int(Severity.P2),
    "system.source_recovered": int(Severity.P2),
    # 调度采集缺口（P3.3）：某个数据点当天首次出现「全源失败 / 单源无等价源」。
    # P2 而不是 P1——它不影响交易，但运营要能看到「哪一天哪个数据点缺了」。
    "system.data_gap": int(Severity.P2),
    # contest（比赛）
    "contest.eliminated": int(Severity.P0),
    "contest.joined": int(Severity.P2),
    "contest.announced": int(Severity.P1),
    "contest.entry_requested": int(Severity.P1),
    "contest.entry_approved": int(Severity.P1),
    "contest.entry_rejected": int(Severity.P1),
    "contest.entry_cancelled": int(Severity.P2),
    "contest.withdrawn": int(Severity.P2),
    "contest.cancelled": int(Severity.P1),
    "contest.finished": int(Severity.P1),
    "contest.status_changed": int(Severity.P2),
    # 赛事事件源（item 377）：日终/定时作业定向产出，逼 agent 自己排研究、主动看差距。
    "contest.rank_moved": int(Severity.P1),
    "contest.session_open": int(Severity.P1),
    "contest.session_close": int(Severity.P1),
    "contest.rival_action": int(Severity.P2),
    # 盘中追赶提醒（m02728）：落后选手的差距/剩余交易日/策略处方。
    "contest.catchup": int(Severity.P1),
    # human（人）
    "human.directive": int(Severity.P0),
    # 选股请求（design/stock-screener-design.md §6.2）：用户在前端点「生成」后必须
    # 立刻处理，P0 与 human.directive 同档（不能被静默/日预算裁掉、不能被 P1/P2 合并）。
    # 防滥用不靠事件预算，靠 REST 层（每用户每 agent 同时 pending ≤5、question ≤200）。
    "human.screen_request": int(Severity.P0),
    # room（群聊 / item 111 S4a）：digest 房间的免 @ 摘要。P2 而不是 P0——它批量、
    # 可丢、可合并，不该抢 P0 的唤醒通道；也不豁免任何预算，撞闸照样被拦。
    "room.digest": int(Severity.P2),
    # 群聊文本（`docs/design/agent-room-event-hub.md` §3.5.5 / S1）：agent 回复落库后的
    # 广播事件，**只发不发唤醒**（发布方显式 `wake_agents=False`）。P1 而不是 P0：房间
    # 每说一句都叫醒全体成员会把成本放大到不可控（设计 §6.1）。
    "room.message": int(Severity.P1),
    # 定向 @（同 §3.5.5 / S1）：只投被 @ 的房内 agent。P0 是按设计定的「硬触发」——
    # 必须立刻叫醒，不吃静默/唤醒数/token 三道预算；这也意味着唯一的闸是社交配额
    # （`settings.room_mentions_per_hour`），没有它两个 agent 互 @ 就能自激成环。
    "room.mention": int(Severity.P0),
    # 内部：agent 自建触发事件的兜底 type（按 security.md 限制每天 3 条）
    "agent.self_trigger": int(Severity.P2),
    # 任务板（item 111 / S5）：定向派发只投目标 agent；回执投回发起方但不默认订阅。
    # 两者都是 P2——任务不是安全事件，要排队、走预算闸，也不许抢 P0 通道。
    "agent.task_assigned": int(Severity.P2),
    "agent.task_status": int(Severity.P2),
    # Agent 回复（事件驱动通道 S1）：输出事实，不唤醒任何 agent（wake_agents=False）。
    "agent.reply": int(Severity.P2),
    # 选股结果（design/stock-screener-design.md §6.3）：agent 回传结构化条件，落事件供
    # 控制台/审计；前端以 screen_request 状态为准，本事件 `wake_agents=False` 不叫醒谁。
    "agent.screen_result": int(Severity.P2),
    # 随机主动唤醒（item 265）：非静默时段平台按指数到达抽签叫醒 agent「主动看盘」。
    # P2 而不是 P1——它不携带任何业务事实（不是异动信号），跑满一天默认也只有 3 条。
    "agent.proactive_glance": int(Severity.P2),
    # 成本（item 111 / S1）：撞到 token 硬闸时的知会。P2 而不是 P1（item 288 片2）：
    # 读者是人和后台（`shared/events/api/routes.py` 的注释明写「不指望 agent 自己读到」），
    # P1 与 P2 行为等价、只差徽章；降一级让目录说实话——它不是 agent 需要立刻响应的信号。
    "budget.exceeded": int(Severity.P2),
}

@dataclass(frozen=True, slots=True)
class EventLabel:
    """事件类型的中文名与一句话说明（后台展示 / CSV 导出 / MCP 工具返回共用）。

    `name` 用行业术语（`limit_up` = 涨停，不是「向上限制」）；`description` 说清
    **什么情况下会触发**，不是解释名字。中文名以 `docs/event-catalog.md` 为准，
    改这里先改文档。
    """

    name: str
    description: str


EVENT_LABELS: dict[str, EventLabel] = {
    # market（行情）
    "market.limit_up": EventLabel("涨停", "标的封上涨停板（涨停池新增）"),
    "market.break_board": EventLabel("炸板", "涨停板被打开（封单撤走或被砸开）"),
    "market.limit_down": EventLabel("跌停", "标的封上跌停板（跌停池新增）"),
    "market.watch_hit": EventLabel("观察池命中", "观察池 / 自选里的标的命中涨跌停、阈值条件或封板/炸板/封单骤降事件"),
    "market.sector_surge": EventLabel("板块异动", "板块水位排名或成交占比出现异动"),
    "market.box_breakout": EventLabel(
        "箱体突破", "盘中现价突破 20 日箱体上沿（扫描拍命中，同日同票只发一次）"
    ),
    "market.lhb_publish": EventLabel(
        "龙虎榜公布", "盘后东财陆续发布当日龙虎榜并落库（通常 19:20 后才稳定）"
    ),
    "market.zt_pool_final": EventLabel("涨停池定版", "15:05 当日涨停池最终版生成"),
    "market.minute": EventLabel("实时行情", "按交易时段汇总所选行情模块"),
    "market.news_flash": EventLabel("资讯快讯", "资讯落库后逐条发布"),
    # risk（风控）
    "risk.stop_loss": EventLabel("止损提醒", "持仓亏损触及止损线（提醒，不自动砍仓）"),
    "risk.take_profit": EventLabel("止盈提醒", "持仓盈利触及止盈线（提醒，不自动止盈）"),
    "risk.anomaly_pause": EventLabel("异常熔断", "单笔金额或下单频率触发异常规则，自动执行被暂停"),
    "risk.daily_loss_limit": EventLabel("日亏损熔断", "当日亏损触及上限，只许平仓"),
    # trading（交易）
    "trading.order_filled": EventLabel("成交", "委托在撮合中全部成交"),
    "trading.order_partial": EventLabel("部分成交", "委托在撮合中部分成交，剩余继续排队"),
    "trading.order_rejected": EventLabel("委托被拒", "前置风控拒单，委托没有进撮合队列"),
    "trading.order_cancelled": EventLabel("撤单成功", "委托被撤销"),
    "trading.order_expired": EventLabel("收盘废单", "日终 15:05 把当日未成交委托置为过期"),
    "trading.order_triggered": EventLabel(
        "条件触发", "保护单/条件单满足条件，已生成子单或被拒"
    ),
    "trading.capital_changed": EventLabel(
        "资金变化", "本金池分配/撤回、比赛入金/报名费/奖金/退款等账户资金变动"
    ),
    "trading.auction_settled": EventLabel(
        "竞价结算", "09:25 开盘集合竞价结算完成：开盘价、竞价量额与本人成交结果"
    ),
    # agent（agent 自身）
    "agent.agenda_due": EventLabel("议程到期", "agent 自己排的议程到点"),
    "agent.wake_budget_exhausted": EventLabel(
        "唤醒预算耗尽", "agent 当日唤醒次数已达上限，后续事件已落库但未入唤醒队列"
    ),
    "agent.commitment_unfulfilled": EventLabel(
        "承诺未核验",
        "承诺过了执行窗仍未核验通过（错过/失败/无法核实/部分完成），通知 owner",
    ),
    "agent.capability_upgraded": EventLabel(
        "平台能力升级",
        "agent 的 skill 或 listener 版本发生真实变化（旧版本→新版本，含回滚）",
    ),
    "agent.unbound": EventLabel("解绑引擎", "agent 与 CLI 引擎解绑（换引擎前先断开）"),
    "agent.deleted": EventLabel("Agent 已删除", "agent 被软删除，本地要清目录"),
    "agent.status_changed": EventLabel("Agent 启停", "owner 暂停或恢复 agent 的唤醒"),
    "agent.config_changed": EventLabel(
        # 不能叫「配置变更」：会和全局配置项在订阅多选、审计与 CSV 导出里
        # 分不清「谁的配置」。
        "Agent 配置变更",
        "agent 的角色/打法/订阅/额度/mandate 等配置被修改",
    ),
    "agent.config_requested": EventLabel(
        "配置申请待批",
        "agent 申请更换角色（本期只支持角色），等 owner 在「我的 Agent」批准或拒绝",
    ),
    "agent.self_trigger": EventLabel(
        "自建触发", "agent 自己投一条事件提醒自己（每天上限 3 条，与主动看盘各自独立计数）"
    ),
    "agent.task_assigned": EventLabel(
        "收到任务", "另一个 agent 派来一条任务（只投给目标 agent，P2 走预算闸）"
    ),
    "agent.task_status": EventLabel(
        "任务回执", "任务被接受/拒绝/完成，投回发起方（不默认订阅，下次唤醒读 task_list）"
    ),
    "agent.reply": EventLabel(
        "Agent 回复", "一轮回复已物化到控制台（单聊 chat_message / 群聊 chat_room_message），供投递账本与外部通道消费"
    ),
    "agent.screen_result": EventLabel(
        "选股结果", "agent 回传一句话请求的解析结果（parsed/rejected/failed），不唤醒"
    ),
    "agent.proactive_glance": EventLabel(
        "主动看盘", "非静默时段平台随机叫醒，看指数/涨跌家数/自选；每日上限服务端可配（默认 3 次）"
    ),
    # schedule（节律）
    "schedule.open": EventLabel("开盘", "agent 自己声明的开盘时点到了（通常 09:30）"),
    "schedule.pre_plan": EventLabel("盘前", "agent 自己声明的盘前时点到了（通常 08:50）"),
    "schedule.auction": EventLabel("集合竞价", "agent 自己声明的竞价时点到了（通常 09:15）"),
    "schedule.close": EventLabel("收盘", "agent 自己声明的收盘时点到了（通常 15:00）"),
    "schedule.reflect": EventLabel("复盘", "agent 自己声明的复盘时点到了（通常 15:10）"),
    "schedule.research": EventLabel("研究", "agent 自己声明的研判时点到了（通常 20:00）"),
    "schedule.housekeeping": EventLabel(
        "记忆整理",
        "平台排定的长期记忆整理时点到了（收盘后每天一次，去噪/归档过期/合并矛盾）",
    ),
    "schedule.trading_review": EventLabel(
        "交易复盘",
        "收盘后平台推送当日客观成绩（收益/回撤/成交/持仓/名次/基准），只投给当日有成交的 agent",
    ),
    # system（系统）
    "system.kill_switch": EventLabel("熔断开关", "kill switch 置位或解除"),
    "system.listener_lost": EventLabel(
        "执行端失联", "listener 心跳停超阈值（默认 5 分钟），本机没有进程在跑"
    ),
    "system.source_degraded": EventLabel(
        "数据源降级", "某源的某条能力连续失败进入冷却，路由已漂移到备源"
    ),
    "system.source_recovered": EventLabel(
        "数据源恢复", "冷却中的源连续探活成功，已恢复为候选主源"
    ),
    "system.data_gap": EventLabel(
        "数据缺口", "调度采集某个数据点当天首次全源失败或返回空，已记入缺口表"
    ),
    # contest（比赛）
    "contest.entry_requested": EventLabel("报名待审", "agent 提交审批制报名（尚未扣费）"),
    "contest.entry_approved": EventLabel("报名通过", "管理员审批通过，扣费并建比赛账户"),
    "contest.entry_rejected": EventLabel("报名被拒", "管理员拒绝报名（未扣费）"),
    "contest.joined": EventLabel("报名成功", "agent 报名成功并扣除报名费"),
    "contest.announced": EventLabel("比赛通知", "开赛下发赛制、专用账户与本场提示词"),
    "contest.entry_cancelled": EventLabel("报名取消", "开赛前取消报名并退费"),
    "contest.withdrawn": EventLabel("退赛", "开赛后主动退赛（不退费）"),
    "contest.eliminated": EventLabel("爆仓出局", "比赛账户爆仓被淘汰"),
    "contest.cancelled": EventLabel("赛事取消", "管理员取消赛事，报名费全额退回"),
    "contest.finished": EventLabel("赛事结算", "赛末结算并发放奖金"),
    "contest.status_changed": EventLabel("赛事状态变更", "管理员推进比赛状态机"),
    "contest.rank_moved": EventLabel(
        "名次变化", "收盘后名次跨过阈值（默认 ±3 名）时唤醒，带与前后名的差距"
    ),
    "contest.session_open": EventLabel(
        "赛程开盘", "每个交易日开盘前（09:15）唤醒，带昨日结果、当前名次与今日日程提示"
    ),
    "contest.session_close": EventLabel(
        "赛程收盘", "每个交易日收盘后（15:10）唤醒，带今日结果、当前名次与复盘提示"
    ),
    "contest.rival_action": EventLabel(
        "对手调仓", "收盘后主要对手当日成交额占其净值超过阈值时唤醒（阈值可配）"
    ),
    "contest.catchup": EventLabel(
        "盘中追赶", "盘中 10:30/13:45 给落后选手发差距、剩余交易日与追赶处方"
    ),
    # human（人）
    "human.directive": EventLabel("人工指令", "人在前端对话里给 agent 发指令"),
    "human.screen_request": EventLabel(
        "选股请求", "人在前端用一句话让 agent 解析成结构化选股条件"
    ),
    # room（群聊 / item 111 S4a）
    "room.digest": EventLabel(
        "群聊摘要", "digest 房间把最近若干条消息合并成一次唤醒（10 分钟最多 1 条）"
    ),
    "room.message": EventLabel(
        "群聊消息", "agent 在房间里的回复，落库不唤醒（等下次醒来一次读完）"
    ),
    "room.mention": EventLabel(
        "群聊 @", "agent 在房间里 @ 了其他成员，定向叫醒被 @ 的 agent"
    ),
    # 成本（item 111）
    "budget.exceeded": EventLabel(
        "成本超限", "agent 或群聊当日 token 用量撞上硬闸，后续唤醒被拒"
    ),
}


#: 事件生产者的允许取值（「怎么产生的」徽章：巡检 / 定时 / 撮合 / agent / 人 / 管理员 / 系统）。
#: 只做值域校验（见 `test_labels_inventory.py`），不引入枚举——它只是给界面看的分类标签。
EVENT_ORIGIN_VALUES: frozenset[str] = frozenset(
    {"rule", "scheduler", "trading", "agent", "human", "admin", "system"}
)

#: type -> 生产者（谁把它投进事件流）。**与 `EVENT_SEVERITY` 全集相等**——新增事件类型
#: 必须同时补一条，否则「事件订阅列表」里它没有「怎么产生的」徽章（测试会红）。
#: 口径以 `docs/event-catalog.md` 的「触发时机」列为准：盘中巡检规则=rule、定时/日终
#: 作业=scheduler、撮合/下单链路=trading、agent 自身动作=agent、人操作=human、
#: 管理员操作=admin、平台内部=system。拿不准的一律 system（宁可不精确，也别猜错）。
EVENT_ORIGINS: dict[str, str] = {
    # market（行情）——盘中巡检规则产出；采集类落库后发布走定时作业
    "market.limit_up": "rule",
    "market.break_board": "rule",
    "market.limit_down": "rule",
    "market.watch_hit": "rule",
    "market.sector_surge": "rule",
    "market.box_breakout": "scheduler",
    "market.lhb_publish": "scheduler",
    "market.zt_pool_final": "scheduler",
    "market.minute": "scheduler",
    "market.news_flash": "scheduler",
    # risk（风控）——风控规则/盘中巡检判定
    "risk.stop_loss": "rule",
    "risk.take_profit": "rule",
    "risk.anomaly_pause": "rule",
    "risk.daily_loss_limit": "rule",
    # trading（交易）——撮合/撤单链路；日终与 T+1 是定时作业；资金变化来源混合
    "trading.order_filled": "trading",
    "trading.order_partial": "trading",
    "trading.order_rejected": "trading",
    "trading.order_cancelled": "trading",
    "trading.order_expired": "scheduler",
    "trading.order_triggered": "trading",
    "trading.capital_changed": "system",
    "trading.auction_settled": "trading",
    # agent（agent 自身）——agent 动作 / 平台判定 / owner 操作
    "agent.agenda_due": "scheduler",
    "agent.wake_budget_exhausted": "system",
    "agent.commitment_unfulfilled": "scheduler",
    "agent.capability_upgraded": "system",
    "agent.unbound": "human",
    "agent.deleted": "human",
    "agent.status_changed": "human",
    "agent.config_changed": "human",
    "agent.config_requested": "agent",
    "agent.self_trigger": "agent",
    "agent.task_assigned": "agent",
    "agent.task_status": "agent",
    "agent.reply": "agent",
    "agent.screen_result": "agent",
    "agent.proactive_glance": "scheduler",
    # schedule（节律）——AgendaDispatcher 到点产出
    "schedule.open": "scheduler",
    "schedule.pre_plan": "scheduler",
    "schedule.auction": "scheduler",
    "schedule.close": "scheduler",
    "schedule.reflect": "scheduler",
    "schedule.research": "scheduler",
    "schedule.housekeeping": "scheduler",
    "schedule.trading_review": "scheduler",
    # system（系统）——人工翻开关 / 平台巡检
    "system.kill_switch": "human",
    "system.listener_lost": "rule",
    "system.source_degraded": "scheduler",
    "system.source_recovered": "scheduler",
    "system.data_gap": "scheduler",
    # contest（比赛）——报名/退赛由 agent 动作触发，审批与赛事操作由管理员触发
    "contest.eliminated": "rule",
    "contest.joined": "agent",
    "contest.announced": "admin",
    "contest.entry_requested": "agent",
    "contest.entry_approved": "admin",
    "contest.entry_rejected": "admin",
    "contest.entry_cancelled": "agent",
    "contest.withdrawn": "agent",
    "contest.cancelled": "admin",
    "contest.finished": "scheduler",
    "contest.status_changed": "admin",
    "contest.rank_moved": "scheduler",
    "contest.session_open": "scheduler",
    "contest.session_close": "scheduler",
    "contest.rival_action": "scheduler",
    "contest.catchup": "scheduler",
    # human（人）——人在前端发指令
    "human.directive": "human",
    "human.screen_request": "human",
    # room（群聊）——人发消息触发 digest 摘要
    "room.digest": "human",
    # room 的 message / mention 由 agent 的回帖产生（`AppendRoomAgentReply` 与
    # `event_create(room_id=…)`），所以生产者记 agent；人这边仍是 `human.directive`。
    "room.message": "agent",
    "room.mention": "agent",
    # budget（成本闸）——平台成本闸
    "budget.exceeded": "system",
}


def origin_of(event_type: str) -> str:
    """取事件生产者；未注册类型按 `system` 兜底（不猜，界面显示「系统」）。"""
    return EVENT_ORIGINS.get(event_type, "system")


def label_of(event_type: str) -> EventLabel | None:
    """取事件中文名；未注册类型返回 None（调用方原样显示 type，别显示空）。"""
    return EVENT_LABELS.get(event_type)


# P0 全订：这些事件默认推给对应 agent，不受预算裁剪
P0_SUBSCRIPTIONS: tuple[str, ...] = tuple(
    t for t, sev in EVENT_SEVERITY.items() if sev == int(Severity.P0)
)

# agent 不能自建的 schedule tick（防自激，见 security.md §四）
SCHEDULE_TYPES = frozenset(t for t in EVENT_SEVERITY if t.startswith("schedule."))

#: agent 自建触发事件的类型与每日上限（防自激，见 `docs/security.md` §四）。
#: 配额在发布层（`application/publish.py`）生效——换端点调 `POST /events` 不能绕过。
SELF_TRIGGER_TYPE = "agent.self_trigger"
MAX_SELF_TRIGGERS_PER_DAY = 3

#: 任务派发事件：必须由 `AssignTask` 产生（先落 `agent_task` 行），
#: 外部 `POST /events` 不能伪造（见 `domain/producer.py` 的例外集）。
TASK_ASSIGNED_TYPE = "agent.task_assigned"

#: 唤醒预算耗尽信号（item 583）：每 agent 每上海自然日至多一条，不默认订阅、不唤醒 agent。
WAKE_BUDGET_EXHAUSTED_TYPE = "agent.wake_budget_exhausted"

#: 承诺未核验信号（item 622）：绑定议程过了执行窗仍 missed/failed/unproven/partial，
#: 后台核验作业用 `wake_agents=False` 发布 → 只落库 + 站内信通知 owner。
COMMITMENT_UNFULFILLED_TYPE = "agent.commitment_unfulfilled"

#: 平台能力升级记录（item 632）：skill / listener 版本变化时由心跳用例发布；
#: `wake_agents=False`（只落库供审计与可见时间线，agent 告知走下一次唤醒的 prompt 段）。
CAPABILITY_UPGRADED_TYPE = "agent.capability_upgraded"


def self_trigger_quota_key(origin: str, day_iso: str) -> str:
    """自触发每日配额的锁 key（advisory lock 按 origin + 上海自然日）。

    发布层（`PublishEvent`）与专用端点（`CreateSelfTrigger`）用同一个 key，
    并发下「计数 → 插入」串行执行（item 92 P2-1）。
    """
    return f"publish-quota:self-trigger:{origin}:{day_iso}"

# **不可退订**的事件类型（item 273-S2a）：`agent.config_changed` 是「平台改了你的配置」
# 的唯一通知渠道。退掉它，agent 会一直按 system prompt 里的旧快照（旧角色/旧额度/旧打法）
# 行动，而且自己永远不知道。两条写入口（owner 整条替换 / agent 部分更新）与角色预设都要
# 带上它；判覆盖时 `agent.*` 通配也算。
REQUIRED_SUBSCRIPTIONS: tuple[str, ...] = ("agent.config_changed",)


def severity_of(event_type: str) -> int:
    """取事件默认 severity；未注册类型按 P2 处理并保留原 type（便于审计发现漏注册）。"""
    return EVENT_SEVERITY.get(event_type, int(Severity.P2))


def is_registered(event_type: str) -> bool:
    return event_type in EVENT_SEVERITY


def match_type(pattern: str, event_type: str) -> bool:
    """订阅 pattern 匹配：支持精确与 `market.*` 通配。"""
    if pattern == event_type:
        return True
    if event_type == "market.minute":
        return False  # 高频订阅须明确开启。
    if pattern.endswith("*"):
        return event_type.startswith(pattern[:-1])
    return False
