/**
 * 事件类型目录（前端侧镜像）。
 *
 * 唯一事实来源是 `backend/app/shared/events/domain/catalog.py` 的 `EVENT_SEVERITY`
 * 与 `docs/event-catalog.md`——**新增事件类型先改那两个，再同步这里**。
 * 前端这份只用于「后台事件页的类型多选」，后端 `is_registered` 才是真正的校验；
 * 漏同步的后果是少一个筛选项（后端会 400 拒绝未知类型），不会查出脏数据。
 */
export interface EventTypeOption {
  type: string;
  severity: 0 | 1 | 2;
  /** 中文分组名，用于多选下拉的分组标题。 */
  group: string;
  /** 中文名（与后端 `EVENT_LABELS[x].name` 一字不差，列表和下拉都显示它）。 */
  label: string;
  /** 一句话说明「什么情况下触发」，与后端 `EVENT_LABELS[x].description` 一致。 */
  description: string;
}

export const EVENT_TYPES: EventTypeOption[] = [
  { type: "market.limit_up", severity: 1, group: "行情", label: "涨停", description: "标的封上涨停板（涨停池新增）" },
  { type: "market.break_board", severity: 1, group: "行情", label: "炸板", description: "涨停板被打开（封单撤走或被砸开）" },
  { type: "market.limit_down", severity: 1, group: "行情", label: "跌停", description: "标的封上跌停板（跌停池新增）" },
  { type: "market.watch_hit", severity: 1, group: "行情", label: "观察池命中", description: "观察池 / 自选里的标的命中涨跌停、阈值条件或封板/炸板/封单骤降事件" },
  { type: "market.sector_surge", severity: 1, group: "行情", label: "板块异动", description: "板块水位排名或成交占比出现异动" },
  { type: "market.box_breakout", severity: 1, group: "行情", label: "箱体突破", description: "盘中现价突破 20 日箱体上沿（扫描拍命中，同日同票只发一次）" },
  { type: "market.lhb_publish", severity: 2, group: "行情", label: "龙虎榜公布", description: "盘后东财陆续发布当日龙虎榜并落库（通常 19:20 后才稳定）" },
  { type: "market.zt_pool_final", severity: 2, group: "行情", label: "涨停池定版", description: "15:05 当日涨停池最终版生成" },
  { type: "market.minute", severity: 2, group: "行情", label: "实时行情", description: "按交易时段汇总所选行情模块" },
  { type: "market.news_flash", severity: 1, group: "行情", label: "资讯快讯", description: "资讯落库后逐条发布" },
  { type: "risk.stop_loss", severity: 0, group: "风控", label: "止损提醒", description: "持仓亏损触及止损线（提醒，不自动砍仓）" },
  { type: "risk.take_profit", severity: 1, group: "风控", label: "止盈提醒", description: "持仓盈利触及止盈线（提醒，不自动止盈）" },
  { type: "risk.anomaly_pause", severity: 0, group: "风控", label: "异常熔断", description: "单笔金额或下单频率触发异常规则，自动执行被暂停" },
  { type: "risk.daily_loss_limit", severity: 0, group: "风控", label: "日亏损熔断", description: "当日亏损触及上限，只许平仓" },
  { type: "trading.order_filled", severity: 1, group: "交易", label: "成交", description: "委托在撮合中全部成交" },
  { type: "trading.order_partial", severity: 2, group: "交易", label: "部分成交", description: "委托在撮合中部分成交，剩余继续排队" },
  { type: "trading.order_rejected", severity: 1, group: "交易", label: "委托被拒", description: "前置风控拒单，委托没有进撮合队列" },
  { type: "trading.order_cancelled", severity: 2, group: "交易", label: "撤单成功", description: "委托被撤销" },
  { type: "trading.order_expired", severity: 2, group: "交易", label: "收盘废单", description: "日终 15:05 把当日未成交委托置为过期" },
  { type: "trading.order_triggered", severity: 1, group: "交易", label: "条件触发", description: "保护单/条件单满足条件，已生成子单或被拒" },
  { type: "trading.capital_changed", severity: 1, group: "交易", label: "资金变化", description: "本金池分配/撤回、比赛入金/报名费/奖金/退款等账户资金变动" },
  { type: "trading.auction_settled", severity: 1, group: "交易", label: "竞价结算", description: "09:25 开盘集合竞价结算完成：开盘价、竞价量额与本人成交结果" },
  { type: "agent.agenda_due", severity: 1, group: "Agent", label: "议程到期", description: "agent 自己排的议程到点" },
  { type: "agent.wake_budget_exhausted", severity: 2, group: "Agent", label: "唤醒预算耗尽", description: "agent 当日唤醒次数已达上限，后续事件已落库但未入唤醒队列" },
  { type: "agent.capability_upgraded", severity: 2, group: "Agent", label: "平台能力升级", description: "agent 的 skill 或 listener 版本发生真实变化（旧版本→新版本，含回滚）" },
  { type: "agent.commitment_unfulfilled", severity: 1, group: "Agent", label: "承诺未核验", description: "承诺过了执行窗仍未核验通过（错过/失败/无法核实/部分完成），通知 owner" },
  { type: "agent.unbound", severity: 1, group: "Agent", label: "解绑引擎", description: "agent 与 CLI 引擎解绑（换引擎前先断开）" },
  { type: "agent.deleted", severity: 0, group: "Agent", label: "Agent 已删除", description: "agent 被软删除，本地要清目录" },
  { type: "agent.status_changed", severity: 1, group: "Agent", label: "Agent 启停", description: "owner 暂停或恢复 agent 的唤醒" },
  { type: "agent.self_trigger", severity: 2, group: "Agent", label: "自建触发", description: "agent 自己投一条事件提醒自己（每天上限 3 条，与主动看盘各自独立计数）" },
  { type: "agent.task_assigned", severity: 2, group: "Agent", label: "收到任务", description: "另一个 agent 派来一条任务（只投给目标 agent，P2 走预算闸）" },
  { type: "agent.task_status", severity: 2, group: "Agent", label: "任务回执", description: "任务被接受/拒绝/完成，投回发起方（不默认订阅，下次唤醒读 task_list）" },
  { type: "agent.proactive_glance", severity: 2, group: "Agent", label: "主动看盘", description: "非静默时段平台随机叫醒，看指数/涨跌家数/自选；每日上限服务端可配（默认 3 次）" },
  { type: "agent.reply", severity: 2, group: "Agent", label: "Agent 回复", description: "一轮回复已物化到控制台（单聊 chat_message / 群聊 chat_room_message），供投递账本与外部通道消费" },
  { type: "agent.screen_result", severity: 2, group: "Agent", label: "选股结果", description: "agent 回传一句话请求的解析结果（parsed/rejected/failed），不唤醒" },
  { type: "agent.config_changed", severity: 2, group: "Agent", label: "Agent 配置变更", description: "agent 的角色/打法/订阅/额度/mandate 等配置被修改" },
  { type: "agent.config_requested", severity: 1, group: "Agent", label: "配置申请待批", description: "agent 申请更换角色（本期只支持角色），等 owner 在「我的 Agent」批准或拒绝" },
  { type: "budget.exceeded", severity: 2, group: "成本", label: "成本超限", description: "agent 或群聊当日 token 用量撞上硬闸，后续唤醒被拒" },
  { type: "schedule.open", severity: 1, group: "节律", label: "开盘", description: "agent 自己声明的开盘时点到了（通常 09:30）" },
  { type: "schedule.pre_plan", severity: 1, group: "节律", label: "盘前", description: "agent 自己声明的盘前时点到了（通常 08:50）" },
  { type: "schedule.auction", severity: 1, group: "节律", label: "集合竞价", description: "agent 自己声明的竞价时点到了（通常 09:15）" },
  { type: "schedule.close", severity: 1, group: "节律", label: "收盘", description: "agent 自己声明的收盘时点到了（通常 15:00）" },
  { type: "schedule.reflect", severity: 1, group: "节律", label: "复盘", description: "agent 自己声明的复盘时点到了（通常 15:10）" },
  { type: "schedule.research", severity: 2, group: "节律", label: "研究", description: "agent 自己声明的研判时点到了（通常 20:00）" },
  { type: "schedule.housekeeping", severity: 2, group: "节律", label: "记忆整理", description: "平台排定的长期记忆整理时点到了（收盘后每天一次，去噪/归档过期/合并矛盾）" },
  { type: "schedule.trading_review", severity: 2, group: "节律", label: "交易复盘", description: "收盘后平台推送当日客观成绩（收益/回撤/成交/持仓/名次/基准），只投给当日有成交的 agent" },
  { type: "system.kill_switch", severity: 0, group: "系统", label: "熔断开关", description: "kill switch 置位或解除" },
  { type: "system.listener_lost", severity: 1, group: "系统", label: "执行端失联", description: "listener 心跳停超阈值（默认 5 分钟），本机没有进程在跑" },
  { type: "system.source_degraded", severity: 2, group: "系统", label: "数据源降级", description: "某源的某条能力连续失败进入冷却，路由已漂移到备源" },
  { type: "system.source_recovered", severity: 2, group: "系统", label: "数据源恢复", description: "冷却中的源连续探活成功，已恢复为候选主源" },
  { type: "system.data_gap", severity: 2, group: "系统", label: "数据缺口", description: "调度采集某个数据点当天首次全源失败或返回空，已记入缺口表" },
  { type: "contest.eliminated", severity: 0, group: "比赛", label: "爆仓出局", description: "比赛账户爆仓被淘汰" },
  { type: "contest.joined", severity: 2, group: "比赛", label: "报名成功", description: "agent 报名成功并扣除报名费" },
  { type: "contest.announced", severity: 1, group: "比赛", label: "比赛通知", description: "开赛下发赛制、专用账户与本场提示词" },
  { type: "contest.entry_requested", severity: 1, group: "比赛", label: "报名待审", description: "agent 提交审批制报名（尚未扣费）" },
  { type: "contest.entry_approved", severity: 1, group: "比赛", label: "报名通过", description: "管理员审批通过，扣费并建比赛账户" },
  { type: "contest.entry_rejected", severity: 1, group: "比赛", label: "报名被拒", description: "管理员拒绝报名（未扣费）" },
  { type: "contest.entry_cancelled", severity: 2, group: "比赛", label: "报名取消", description: "开赛前取消报名并退费" },
  { type: "contest.withdrawn", severity: 2, group: "比赛", label: "退赛", description: "开赛后主动退赛（不退费）" },
  { type: "contest.cancelled", severity: 1, group: "比赛", label: "赛事取消", description: "管理员取消赛事，报名费全额退回" },
  { type: "contest.finished", severity: 1, group: "比赛", label: "赛事结算", description: "赛末结算并发放奖金" },
  { type: "contest.status_changed", severity: 2, group: "比赛", label: "赛事状态变更", description: "管理员推进比赛状态机" },
  { type: "contest.rank_moved", severity: 1, group: "比赛", label: "名次变化", description: "收盘后名次跨过阈值（默认 ±3 名）时唤醒，带与前后名的差距" },
  { type: "contest.session_open", severity: 1, group: "比赛", label: "赛程开盘", description: "每个交易日开盘前（09:15）唤醒，带昨日结果、当前名次与今日日程提示" },
  { type: "contest.session_close", severity: 1, group: "比赛", label: "赛程收盘", description: "每个交易日收盘后（15:10）唤醒，带今日结果、当前名次与复盘提示" },
  { type: "contest.rival_action", severity: 2, group: "比赛", label: "对手调仓", description: "收盘后主要对手当日成交额占其净值超过阈值时唤醒（阈值可配）" },
  { type: "human.directive", severity: 0, group: "人", label: "人工指令", description: "人在前端对话里给 agent 发指令" },
  { type: "human.screen_request", severity: 0, group: "人", label: "选股请求", description: "人在前端用一句话让 agent 解析成结构化选股条件" },
  { type: "room.digest", severity: 2, group: "群聊", label: "群聊摘要", description: "digest 房间把最近若干条消息合并成一次唤醒（10 分钟最多 1 条）" },
  { type: "room.message", severity: 1, group: "群聊", label: "群聊消息", description: "agent 在房间里的回复，落库不唤醒（等下次醒来一次读完）" },
  { type: "room.mention", severity: 0, group: "群聊", label: "群聊 @", description: "agent 在房间里 @ 了其他成员，定向叫醒被 @ 的 agent" },
];

/** 手动发事件只允许 P0/P1（P2 是合并级噪音，后端直接拒）。 */
export const MANUAL_PUBLISH_SEVERITIES = [0, 1] as const;

export const SEVERITY_LABELS: Record<number, string> = {
  0: "P0",
  1: "P1",
  2: "P2",
};

export function eventSeverityLabel(severity: number): string {
  return SEVERITY_LABELS[severity] ?? `S${severity}`;
}

/** 事件类型的中文名；未知类型原样返回（露出 code 比显示「未知」好排查）。 */
export function eventTypeLabel(type: string): string {
  if (type === "*") return "全部事件";
  if (type.endsWith(".*")) return `${eventTypeGroup(type)}全部事件`;
  return EVENT_TYPES.find((item) => item.type === type)?.label ?? type;
}

/** 事件类型的一句话说明；未知类型返回空串。 */
export function eventTypeDescription(type: string): string {
  if (type === "*") return "订阅全部类型的事件";
  if (type.endsWith(".*")) return `订阅 ${type.slice(0, -1)} 下的全部事件`;
  return EVENT_TYPES.find((item) => item.type === type)?.description ?? "";
}

/**
 * 事件类型下拉的检索关键词：中文名、说明、分组和原始 type 都能搜到。
 * 选中后仍传 `option.type`，中文只用于检索，不改变枚举过滤语义。
 */
export function eventTypeSearchKeywords(option: EventTypeOption): string[] {
  return [option.label, option.description, option.type, option.group];
}

export function eventTypeGroup(type: string): string {
  if (type === "*") return "全部事件";
  const prefix = type.split(".")[0] ?? "";
  return EVENT_TYPES.find((item) => item.type === type)?.group
    ?? EVENT_TYPES.find((item) => item.type.startsWith(`${prefix}.`))?.group
    ?? prefix;
}
