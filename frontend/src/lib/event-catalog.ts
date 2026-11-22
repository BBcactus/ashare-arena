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
}

export const EVENT_TYPES: EventTypeOption[] = [
  { type: "market.limit_up", severity: 1, group: "行情" },
  { type: "market.break_board", severity: 0, group: "行情" },
  { type: "market.limit_down", severity: 1, group: "行情" },
  { type: "market.watch_hit", severity: 1, group: "行情" },
  { type: "market.sector_surge", severity: 1, group: "行情" },
  { type: "market.lhb_publish", severity: 2, group: "行情" },
  { type: "market.zt_pool_final", severity: 2, group: "行情" },
  { type: "market.news_flash", severity: 1, group: "行情" },
  { type: "risk.mandate_violation", severity: 0, group: "风控" },
  { type: "risk.stop_loss", severity: 0, group: "风控" },
  { type: "risk.take_profit", severity: 1, group: "风控" },
  { type: "risk.anomaly_pause", severity: 0, group: "风控" },
  { type: "risk.daily_loss_limit", severity: 0, group: "风控" },
  { type: "trading.order_filled", severity: 1, group: "交易" },
  { type: "trading.order_partial", severity: 2, group: "交易" },
  { type: "trading.order_rejected", severity: 1, group: "交易" },
  { type: "trading.order_cancelled", severity: 2, group: "交易" },
  { type: "trading.order_expired", severity: 2, group: "交易" },
  { type: "trading.t1_missed", severity: 2, group: "交易" },
  { type: "agent.plan_invalidated", severity: 0, group: "Agent" },
  { type: "agent.agenda_due", severity: 1, group: "Agent" },
  { type: "agent.note_created", severity: 2, group: "Agent" },
  { type: "agent.idle", severity: 2, group: "Agent" },
  { type: "agent.wake_done", severity: 2, group: "Agent" },
  { type: "agent.unbound", severity: 1, group: "Agent" },
  { type: "agent.deleted", severity: 0, group: "Agent" },
  { type: "agent.status_changed", severity: 1, group: "Agent" },
  { type: "agent.self_trigger", severity: 2, group: "Agent" },
  { type: "schedule.open", severity: 1, group: "节律" },
  { type: "schedule.pre_plan", severity: 1, group: "节律" },
  { type: "schedule.auction", severity: 1, group: "节律" },
  { type: "schedule.close", severity: 1, group: "节律" },
  { type: "schedule.reflect", severity: 1, group: "节律" },
  { type: "schedule.research", severity: 2, group: "节律" },
  { type: "system.config_changed", severity: 2, group: "系统" },
  { type: "system.kill_switch", severity: 0, group: "系统" },
  { type: "system.agent_connected", severity: 2, group: "系统" },
  { type: "contest.eliminated", severity: 0, group: "比赛" },
  { type: "contest.joined", severity: 2, group: "比赛" },
  { type: "contest.entry_requested", severity: 1, group: "比赛" },
  { type: "contest.entry_approved", severity: 1, group: "比赛" },
  { type: "contest.entry_rejected", severity: 1, group: "比赛" },
  { type: "contest.entry_cancelled", severity: 2, group: "比赛" },
  { type: "contest.withdrawn", severity: 2, group: "比赛" },
  { type: "contest.cancelled", severity: 1, group: "比赛" },
  { type: "contest.leaderboard_update", severity: 2, group: "比赛" },
  { type: "contest.finished", severity: 1, group: "比赛" },
  { type: "contest.status_changed", severity: 2, group: "比赛" },
  { type: "human.directive", severity: 0, group: "人" },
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

export function eventTypeGroup(type: string): string {
  const prefix = type.split(".")[0] ?? "";
  return EVENT_TYPES.find((item) => item.type === type)?.group ?? prefix;
}
