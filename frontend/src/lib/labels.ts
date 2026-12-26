/**
 * 纯前端枚举的中文名（唯一事实来源）。
 *
 * 分两类：
 * - **后端定义的 code**（事件 type / 审计 action / 通知 kind / 权限点）由后端返回
 *   `*_label`，页面直接用，不在这里抄第二份；
 * - **纯前端才需要解释的枚举**（状态、结果、来源）放这里，一律
 *   `Record<Union, string>`——漏一个值编译就红，不靠人记。
 *
 * 原始 code 不要丢：界面显示中文名，`title` 或小字保留原值，排查时拿它 grep 日志。
 */
import type {
  AdminDataHealthStatus,
  AdminRepairKind,
  AdminRepairMode,
  AdminTaskKind,
} from "./admin-api";
import type { ActivityCategory, OutputKind, OutputVisibility } from "./agent-types";

export const OUTPUT_KIND_LABEL: Record<OutputKind, string> = {
  diary: "日记", plan_review: "计划复盘", daily_review: "日复盘", research: "深度研究", note: "笔记",
};
export const OUTPUT_VISIBILITY_LABEL: Record<OutputVisibility, string> = {
  private: "私密 · agent + owner 可见", owner: "owner 已确认", room: "房间内共享",
};
import type { ContestStatus } from "./competition-types";
import type { StrategySource, StrategyStatus } from "./strategy-types";

/** `agent.status`（后端 `identity`/`agent` 的 lifecycle，停用是终态）。 */
export type AgentStatus = "active" | "paused" | "disabled";
/** `wake_queue.status`（`shared/events/domain/models.py` 的 `WakeStatus`）。 */
export type WakeStatus =
  | "queued"
  | "claimed"
  | "running"
  | "done"
  | "dead"
  | "coalesced"
  | "discarded"
  | "skipped";
/**
 * 一次运行的结局。两个来源合起来才齐：
 * - `task_run.status`（定时任务/数据源）：`running` / `ok` / `error`，`never` 是后端合成的「还没跑过」；
 * - `run_record.state`（agent 唤醒运行账）：`running` / `ok` / `failed`（进程非零退出）/ `timeout`。
 */
export type RunState = "ok" | "error" | "failed" | "timeout" | "running" | "never";
/** 任务触发方式（`system/domain/task.py` 的 TRIGGER_*）。 */
export type TaskTrigger = "schedule" | "manual";
/** 事件 severity：0=P0 立即唤醒 / 1=P1 下一拍 / 2=P2 合并。 */
export type Severity = 0 | 1 | 2;
/** 审计的调用方类型（`system/api/admin_audit_routes.py` 的 ACTOR_TYPES）。 */
export type AuditActorType = "owner" | "agent" | "system" | "admin";
/** 审计结论（同上文件 RESULTS）。 */
export type AuditResult = "success" | "rejected" | "failed";
/**
 * 审计的作用对象类型（`audit_log.subject_type`）。
 *
 * 真库当前 20 个值；后 8 个是代码里还能写、但真库暂时没有的（`event` / `wake_queue` /
 * `task` / `contest_entry` / `playbook` / `principal` / `role` / `user_account`），
 * 一起给中文名，免得以后哪条落库又在表里露出原始 code。
 * `subject_type` 还能由 MCP 工具自由传（`agent/api/routes.py` 的 `body.subject_type`），
 * 无法穷举——`labelOf` 会回落原值。
 */
export type AuditSubjectType =
  | "account"
  | "admin_session"
  | "admin_user"
  | "agenda"
  | "agent"
  | "agent_config_request"
  | "agent_commitment"
  | "agent_conversation"
  | "agent_discipline"
  | "agent_memory_file"
  | "agent_scene"
  | "agent_output"
  | "agent_task"
  | "apikey"
  | "binding"
  | "breaker"
  | "chat_message"
  | "chat_queue_item"
  | "room_chat_queue_item"
  | "channel_app"
  | "channel_binding"
  | "channel_identity"
  | "channel_link_code"
  | "config"
  | "contest"
  | "contest_prompt_preset"
  | "datasource_endpoint"
  | "note"
  | "order"
  | "order_trigger"
  | "market_source"
  | "plan"
  | "screen_request"
  | "stock"
  | "system"
  | "user"
  | "watch_item"
  | "contest_entry"
  | "event"
  | "event_delivery"
  | "playbook"
  | "preparation"
  | "principal"
  | "role"
  | "room"
  | "stream_subscription"
  | "strategy_account_switch"
  | "strategy_replay_gate"
  | "strategy_rule"
  | "strategy_rule_version"
  | "strategy_shadow_observation"
  | "strategy_signal"
  | "task"
  | "trade_rule"
  | "trial_budget"
  | "user_account"
  | "user_session"
  | "wake_queue";
/** Agent 的在线度（管理端列表，由最近一次心跳合成）。 */
export type Liveness = "online" | "idle" | "offline";
/** API Key / 配对码状态（`identity/domain/models.py`），`expired` 是到期自动失效。 */
export type ApiKeyStatus = "active" | "revoked" | "expired";
/** 交易计划状态（`agent/domain/models.py` 的 PlanStatus）。 */
export type PlanStatus =
  | "draft"
  | "active"
  | "triggered"
  | "executed"
  | "invalidated"
  | "expired";
/**
 * 我在比赛里的参赛状态（`competition` 的 `contest_entry.status`，`EntryStatus`）。
 *
 * `none` 是前端合成的「没报名」，不是库里的值——所以页面上无论哪个状态都得有中文名，
 * 不能用 `Partial` 漏掉（漏了直接露 `none` 给用户）。`pending` / `rejected`
 * 是「需要管理员审核」的比赛才走的两档，一样要译。
 */
export type EntryState =
  | "none"
  | "pending"
  | "active"
  | "rejected"
  | "eliminated"
  | "finished"
  | "withdrawn"
  | "cancelled";
/**
 * 事件的作用对象类型（`event.subject_type`）。
 *
 * **跟审计的 `AuditSubjectType` 不是一套**：事件侧是「行情/盘面对象」（个股、板块、大盘…），
 * 审计侧是「被改动的业务记录」。两边值域各自演化，合成一个 Record 会让一边加值把另一边
 * 编译搞红，所以分开维护。真库 10 个值 + 代码里还会写的 `plan` / `probe`
 * （`system/domain/matching.py`）；`subject_type` 也允许 MCP 工具自由传，`labelOf` 回落原值。
 * `account` 来自 `trading.capital_changed`（`shared/events/domain/capital_changed.py`），
 * 是资金账户而不是「行情/盘面对象」，但事件侧只有这一张表，别顺手挪去审计侧。
 */
export type EventSubjectType =
  | "account"
  | "agent"
  | "agenda"
  | "contest"
  | "datasource"
  | "market"
  | "news"
  | "order"
  | "plan"
  | "position"
  | "probe"
  | "room"
  | "screen_request"
  | "sector"
  | "stock"
  | "system"
  | "watch_item";

export const AGENT_TASK_STATUS_LABEL: Record<
  "pending" | "accepted" | "declined" | "done" | "failed",
  string
> = {
  pending: "待回应",
  accepted: "已接受",
  declined: "已拒绝",
  done: "已完成",
  failed: "失败",
};

export const AGENT_STATUS_LABEL: Record<AgentStatus, string> = {
  active: "活跃",
  paused: "暂停",
  disabled: "停用",
};

/** 软删的 agent 行还在（历史可查），显示要压过 status，别让人误以为是「停用」。 */
export const AGENT_DELETED_LABEL = "已删除";

/**
 * 管理员角色（`admin_user.role`）。
 *
 * 以前 v1 管理员页与后台布局各写了一份且措辞不同（「超管」vs「超级管理员」），
 * 同一个角色两个页面显示两个名字。
 */
export type AdminRole = "super_admin" | "operator" | "analyst" | "viewer";

export const ADMIN_ROLE_LABEL: Record<AdminRole, string> = {
  super_admin: "超级管理员",
  operator: "运营",
  analyst: "分析员",
  viewer: "只读",
};

/** 后端 `role` 是字符串，未知值原样露出（`labelOf` 的约定）。 */
export function adminRoleLabel(role: string): string {
  return labelOf(ADMIN_ROLE_LABEL, role);
}

export const WAKE_STATUS_LABEL: Record<WakeStatus, string> = {
  queued: "排队中",
  claimed: "已认领",
  running: "执行中",
  done: "已投递",
  dead: "死信",
  coalesced: "已合并",
  discarded: "已丢弃",
  skipped: "预算拦下",
};

export const RUN_STATE_LABEL: Record<RunState, string> = {
  ok: "成功",
  error: "失败",
  failed: "失败",
  timeout: "超时",
  running: "运行中",
  never: "未运行",
};

/** 唤醒收尾时 agent 自报的产出（`WakeOutcome`）：真做事 / 空转 / 被挡 / 没跑完。 */
export type WakeOutcome = "acted" | "noop" | "blocked" | "partial";

export const WAKE_OUTCOME_LABEL: Record<WakeOutcome, string> = {
  acted: "做了事",
  noop: "没动",
  blocked: "被挡",
  // 深度研究跑满档位被中止（断点已存，最多续跑 1 次）：既不是失败也不是做完
  partial: "没跑完",
};

/** 一次唤醒的授权级别（`AccessLevel`）：owner 直连=full，平台事件=held（不可开仓）。 */
export type AccessLevel = "full" | "held";

export const ACCESS_LEVEL_LABEL: Record<AccessLevel, string> = {
  full: "完全",
  held: "受限",
};

export const TASK_KIND_LABEL: Record<AdminTaskKind, string> = {
  daily: "每日",
  interval: "节律",
  matcher: "撮合",
};

export const TASK_TRIGGER_LABEL: Record<TaskTrigger, string> = {
  schedule: "定时",
  manual: "手动",
};

export const SEVERITY_LABEL: Record<Severity, string> = {
  0: "P0 紧急",
  1: "P1 重要",
  2: "P2 一般",
};

export const AUDIT_ACTOR_LABEL: Record<AuditActorType, string> = {
  owner: "用户",
  agent: "Agent",
  system: "系统",
  admin: "管理员",
};

export const AUDIT_RESULT_LABEL: Record<AuditResult, string> = {
  success: "成功",
  rejected: "被拒",
  failed: "失败",
};

export const AUDIT_SUBJECT_LABEL: Record<AuditSubjectType, string> = {
  account: "账户",
  admin_session: "管理员会话",
  admin_user: "管理员账号",
  agenda: "议程",
  agent: "Agent",
  agent_config_request: "配置申请",
  agent_commitment: "承诺",
  agent_conversation: "Agent 对话",
  agent_discipline: "纪律与习惯",
  agent_memory_file: "记忆文件",
  agent_scene: "场景必取",
  agent_output: "Agent 产出",
  agent_task: "Agent 任务",
  apikey: "API Key",
  binding: "账户绑定",
  breaker: "熔断器",
  chat_message: "聊天消息",
  chat_queue_item: "单聊待发队列项",
  room_chat_queue_item: "群聊待发队列项",
  channel_app: "渠道应用凭据",
  channel_binding: "渠道绑定",
  channel_identity: "渠道身份映射",
  channel_link_code: "渠道配对码",
  event_delivery: "事件投递",
  config: "配置",
  contest: "比赛",
  contest_prompt_preset: "比赛提示词模板",
  datasource_endpoint: "数据源端点",
  note: "笔记",
  order: "订单",
  order_trigger: "触发单",
  market_source: "行情数据源",
  plan: "交易计划",
  screen_request: "选股请求",
  stock: "股票",
  system: "系统",
  user: "用户",
  watch_item: "自选",
  contest_entry: "报名记录",
  event: "事件",
  playbook: "打法",
  preparation: "买入前检查",
  principal: "资金主体",
  role: "角色",
  room: "群聊房间",
  stream_subscription: "行情流订阅",
  strategy_account_switch: "账户策略开关",
  strategy_replay_gate: "回放门槛记录",
  strategy_rule: "策略规则",
  strategy_rule_version: "策略规则版本",
  strategy_shadow_observation: "影子观察",
  strategy_signal: "策略信号",
  task: "定时任务",
  trade_rule: "交易规则",
  trial_budget: "试验预算",
  user_account: "用户账号",
  user_session: "用户会话",
  wake_queue: "唤醒队列",
};

/**
 * 事件的作用对象类型中文名。**不要跟 `AUDIT_SUBJECT_LABEL` 合并**（域不同，见类型注释）。
 */
export const EVENT_SUBJECT_LABEL: Record<EventSubjectType, string> = {
  account: "账户",
  agent: "Agent",
  agenda: "日程",
  contest: "大赛",
  datasource: "数据源",
  market: "大盘",
  news: "资讯",
  order: "委托",
  plan: "交易计划",
  position: "持仓",
  probe: "探针",
  room: "群聊",
  screen_request: "选股请求",
  sector: "板块",
  stock: "个股",
  system: "系统",
  watch_item: "自选",
};

export const LIVENESS_LABEL: Record<Liveness, string> = {
  online: "在线",
  idle: "空闲",
  offline: "离线",
};

export const APIKEY_STATUS_LABEL: Record<ApiKeyStatus, string> = {
  active: "使用中",
  revoked: "已吊销",
  expired: "已过期",
};

/** 委托状态（`trading/domain/models.py` 的 `OrderStatus`）；拒单不入库，没有 rejected。 */
export type OrderStatus =
  | "submitted"
  | "partial"
  | "filled"
  | "cancelled"
  | "expired";

export const ORDER_STATUS_LABEL: Record<OrderStatus, string> = {
  submitted: "已报",
  partial: "部分成交",
  filled: "已成交",
  cancelled: "已撤单",
  expired: "收盘废单",
};

/** 触发单状态（`trading/domain/trigger.py` 的 `TriggerStatus`，`order_query(kind=triggers)`）。 */
export type TriggerStatus =
  | "pending_fill"
  | "armed"
  | "paused"
  | "firing"
  | "child_live"
  | "filled"
  | "cancelled"
  | "expired"
  | "rejected";

export const TRIGGER_STATUS_LABEL: Record<TriggerStatus, string> = {
  pending_fill: "等成交",
  armed: "已挂起",
  paused: "已暂停",
  firing: "触发生单中",
  child_live: "子单已报",
  filled: "已完成",
  cancelled: "已取消",
  expired: "已过期",
  rejected: "已拒绝",
};

/** 触发单种类（`TriggerKind`）：OCO 两腿是同一组止盈止损的左/右腿。 */
export type TriggerKind =
  | "stop_loss"
  | "take_profit"
  | "oco_stop"
  | "oco_profit"
  | "conditional";

export const TRIGGER_KIND_LABEL: Record<TriggerKind, string> = {
  stop_loss: "止损",
  take_profit: "止盈",
  oco_stop: "止损腿",
  oco_profit: "止盈腿",
  conditional: "价格条件",
};

/** 可以手动撤销的状态（`cancel_trigger` 只收这几个；`firing` 之后要等子单）。 */
export const TRIGGER_STATUS_CANCELLABLE: readonly TriggerStatus[] = [
  "pending_fill",
  "armed",
  "paused",
];

/** 买卖方向（`trading/domain/models.py` 的委托 `side`）。 */
export type OrderSide = "buy" | "sell";

export const ORDER_SIDE_LABEL: Record<OrderSide, string> = {
  buy: "买入",
  sell: "卖出",
};

/** 委托状态机只到这五个值；`expired` 是日终作业写的，不是用户撤单。 */
export const ORDER_STATUS_TERMINAL: readonly OrderStatus[] = [
  "filled",
  "cancelled",
  "expired",
];

export const PLAN_STATUS_LABEL: Record<PlanStatus, string> = {
  draft: "草稿",
  active: "生效中",
  triggered: "已触发",
  executed: "已执行",
  invalidated: "已失效",
  expired: "已过期",
};

/** agent 活动分类（后端 `agent/application/activity.py` 的 `ActivityCategory`）。 */
export const ACTIVITY_CATEGORY_LABEL: Record<ActivityCategory, string> = {
  trade: "交易",
  market: "行情",
  risk: "风控",
  plan: "计划",
  memory: "记忆",
  system: "系统",
};

/** 议程种类（后端 `agent/domain/models.py` 的 `AgendaKind`）。 */
export type AgendaKind =
  | "plan"
  | "risk"
  | "review"
  | "research"
  | "opportunity";

export const AGENDA_KIND_LABEL: Record<AgendaKind, string> = {
  plan: "计划",
  risk: "风险",
  review: "复盘",
  research: "研究",
  opportunity: "机会",
};

/** 议程状态（`AgendaStatus`）；记忆快照只列未收尾的 `pending` / `due`，其余算历史。 */
export type AgendaStatus = "pending" | "due" | "done" | "dropped";

export const AGENDA_STATUS_LABEL: Record<AgendaStatus, string> = {
  pending: "待办",
  due: "到期",
  done: "已完成",
  dropped: "已放弃",
};

/** 一轮唤醒落库的产出种类（`AgentActionOutput.kind`）。 */
export type AgentOutputKind = "note" | "plan" | "agenda";

export const AGENT_OUTPUT_KIND_LABEL: Record<AgentOutputKind, string> = {
  note: "日记",
  plan: "计划",
  agenda: "议程",
};

/**
 * 日历条目种类（后端 `agent/domain/calendar.py` 的 `CalendarEntryKind`）。
 *
 * 跟 `AgentOutputKind` 不是一套：日历还要画「排的时间点」和「被唤醒」，
 * 这两类不是 agent 写下的产出。`memo` 先留值，切片 1 不产生。
 * `owner_agenda` 是我（用户）在日历上给 agent 留的事项（item 127），
 * 到点按 `wake` 决定叫不叫醒它；只有这一种来源的条目我能删。
 */
export type CalendarEntryKind =
  | "owner_agenda"
  | "note"
  | "plan"
  | "agenda"
  | "wake"
  | "memo";

export const CALENDAR_ENTRY_KIND_LABEL: Record<CalendarEntryKind, string> = {
  owner_agenda: "我留的",
  note: "日记",
  plan: "计划",
  agenda: "日程",
  wake: "唤醒",
  memo: "备忘",
};

export const CONTEST_STATUS_LABEL: Record<ContestStatus, string> = {
  draft: "草稿",
  published: "已发布",
  applying: "报名中",
  running: "进行中",
  settling: "结算中",
  finished: "已结束",
  archived: "已归档",
  cancelled: "已取消",
};

export const ENTRY_STATUS_LABEL: Record<EntryState, string> = {
  none: "未报名",
  pending: "待审核",
  active: "参赛中",
  rejected: "审核未通过",
  eliminated: "已淘汰",
  finished: "已完赛",
  withdrawn: "已退赛",
  cancelled: "已取消报名",
};

/**
 * 角色的来源（`role.source` / `playbook.source`）。
 *
 * 用户端只看得到 `preset`（平台预设）和自己的 `agent` 私有条目；
 * `user` 是管理员建的公共基线，一般不出现，给了中文名免得露原始 code。
 */
export const STRATEGY_SOURCE_LABEL: Record<StrategySource, string> = {
  preset: "预设",
  user: "公共",
  agent: "Agent",
};

/**
 * `source=agent` 的行可能是别人的（作者分享了）：来源列光看 source 分不出来，
 * 得拿 `agent_id` 跟当前 agent 比。
 */
export const STRATEGY_AGENT_MINE_LABEL = "我的";
export const STRATEGY_AGENT_OTHERS_LABEL = "他人";

/** 共享状态：分享放宽「可见」，不放宽「可改」，所以别人的分享条目是只读的。 */
export const SHARED_BADGE = "已共享";
export const PRIVATE_BADGE = "私有";
export const PUBLIC_BADGE = "公开";

export const STRATEGY_STATUS_LABEL: Record<StrategyStatus, string> = {
  active: "启用",
  draft: "草稿",
};

/**
 * 数据健康看板的表状态（`system/domain/data_health.py` 的 `DataHealthStatus`）。
 *
 * `empty`（一行都没有）和 `dirty`（最新数据写在非交易日）比 `stale` 严重：
 * 前者说明采集挂了，后者说明数据写错日期，都不能靠"等一天"自愈。
 */
export const DATA_HEALTH_LABEL: Record<AdminDataHealthStatus, string> = {
  ok: "正常",
  stale: "落后",
  empty: "无数据",
  dirty: "脏数据",
  incomplete: "不完整",
  waiting: "等发布",
};

/** 修复方式（`system/domain/data_health.py` 的 `RepairKind`）。 */
/** 异常的三类修复能力（`RepairAdvice.mode`）：能自动修 / 需要人决定 / 只能知道。 */
export const REPAIR_MODE_LABEL: Record<AdminRepairMode, string> = {
  auto: "能自动修",
  manual: "需要你决定",
  none: "只能知道",
};

export const REPAIR_KIND_LABEL: Record<AdminRepairKind, string> = {
  sync: "重新采集",
  kline: "回补个股日线",
  recompute: "重新计算",
  manual: "需人工处理",
  none: "不可回补",
};

/**
 * 行情/数据的来源 code（`quote.source`、指数快照 `source`、消息卡 `source`）。
 *
 * 值由后端 adapter 写死（`EastmoneyAdapter` → `eastmoney`），已知集合就这几个；
 * 但 MCP 工具/新 adapter 可能再写新值，所以展示一律走 `labelOf`，未知原样露出 code。
 */
export type DataSourceCode =
  | "db"
  | "eastmoney"
  | "tencent"
  | "sina"
  | "ths"
  | "cls"
  | "wscn";

export const DATA_SOURCE_LABEL: Record<DataSourceCode, string> = {
  db: "本地库",
  eastmoney: "东方财富",
  tencent: "腾讯",
  sina: "新浪",
  ths: "同花顺",
  cls: "财联社",
  wscn: "华尔街见闻",
};

/**
 * 后端 `StrEnum` 的中文名（`backend/app/.../domain/models.py`）。
 *
 * `docs/standards/labels.md` 的硬要求：后端每加一个枚举值，界面上就得有一行中文名，
 * 否则哪天这个值落到页面上，用户看到的是 `contest_prize` 这种原始 code。
 * 这条靠机器守：`backend/tests/test_query_param_contract.py` 的枚举覆盖用例
 * 会扫后端所有 StrEnum 成员，和本文件里出现的字符串键比差集，缺一个就红。
 *
 * 这里的 Record 用封闭联合类型——tsc 也会在漏值时报错，两层保险。
 */
export type WatchOnTrigger = "every" | "once";

export const WATCH_ON_TRIGGER_LABEL: Record<WatchOnTrigger, string> = {
  every: "每天提醒",
  once: "仅提醒一次",
};

/** agent 单轮对话的 SSE 事件种类（`ConversationEventKind`）。 */
export type ConversationEventKind =
  | "delta"
  | "text"
  | "thinking"
  | "tool_call"
  | "tool_result"
  | "usage"
  | "progress"
  | "done"
  | "error"
  | "reset"
  | "cancel"
  | "block";

export const CONVERSATION_EVENT_LABEL: Record<ConversationEventKind, string> = {
  delta: "增量文本",
  text: "正文片段",
  thinking: "思考片段",
  tool_call: "工具调用",
  tool_result: "工具结果",
  usage: "token 用量",
  progress: "过程提示",
  done: "本轮完成",
  error: "本轮失败",
  reset: "重绘全文",
  cancel: "请求中断",
  block: "结构化块",
};

/** 赛期类型（`competition/domain/models.py` 的 `Duration`）。 */
export type ContestDuration =
  | "week_7"
  | "sprint_30"
  | "season_90"
  | "half_180"
  | "annual_365";

export const CONTEST_DURATION_LABEL: Record<ContestDuration, string> = {
  week_7: "7 天周赛",
  sprint_30: "30 天冲刺赛",
  season_90: "90 天赛季",
  half_180: "180 天半年赛",
  annual_365: "365 天年度赛",
};

/** 报名方式（`Eligibility`）。 */
export type ContestEligibility = "open" | "approval" | "invite";

export const CONTEST_ELIGIBILITY_LABEL: Record<ContestEligibility, string> = {
  open: "开放报名",
  approval: "需审核",
  invite: "邀请制",
};

/**
 * 常设授权档位（`identity/domain/models.py` 与 `trading/domain/auto_level.py`
 * 各定义一份同名枚举，值域相同）：L0 只读 / L1 半自动 / L2 全自动。
 */
export type AutoLevel = "L0" | "L1" | "L2";

export const AUTO_LEVEL_LABEL: Record<AutoLevel, string> = {
  L0: "L0 只读",
  L1: "L1 半自动",
  L2: "L2 全自动",
};

/** 会话种类（`SessionKind`）：唤醒会话 / 用户对话 / 桥接通道。 */
export type SessionKind = "wake" | "chat" | "bridge";

export const SESSION_KIND_LABEL: Record<SessionKind, string> = {
  wake: "唤醒会话",
  chat: "对话会话",
  bridge: "桥接会话",
};

/** agent 绑定的执行端（`AgentEngine`）。 */
export type AgentEngine = "claude" | "codex" | "dsh" | "workbuddy" | "other";

export const AGENT_ENGINE_LABEL: Record<AgentEngine, string> = {
  claude: "Claude Code",
  codex: "Codex",
  dsh: "DSH",
  workbuddy: "WorkBuddy",
  other: "其他",
};

/** 通知模板类型（`NotificationKind`）；与后端 `NOTIFICATION_KIND_LABELS` 逐条对齐。 */
export type NotificationKind =
  | "risk_alert"
  | "bust"
  | "contest"
  | "anomaly"
  | "listener"
  | "system_alert"
  | "wake_budget"
  | "commitment"
  | "test";

export const NOTIFICATION_KIND_LABEL: Record<NotificationKind, string> = {
  risk_alert: "风控预警",
  bust: "爆仓",
  contest: "赛况",
  anomaly: "异常",
  listener: "执行端",
  system_alert: "数据告警",
  wake_budget: "唤醒预算",
  commitment: "承诺核验",
  test: "测试消息",
};

/** 投递通道（`Channel`）：邮件/短信是后续切片，值域先留全。 */
export type NotificationChannel = "inbox" | "email" | "sms";

export const NOTIFICATION_CHANNEL_LABEL: Record<NotificationChannel, string> = {
  inbox: "站内信",
  email: "邮件",
  sms: "短信",
};

/** 资金流水类型（`LedgerType`）：交易三类 + 比赛三条通道 + 本金池进出两条 + 退赛折算。 */
export type LedgerType =
  | "buy"
  | "sell"
  | "fee"
  | "contest_entry"
  | "contest_prize"
  | "contest_refund"
  | "capital_in"
  | "capital_out"
  | "liquidate"
  | "writeoff";

export const LEDGER_TYPE_LABEL: Record<LedgerType, string> = {
  buy: "买入",
  sell: "卖出",
  fee: "费用",
  contest_entry: "报名费",
  contest_prize: "比赛奖金",
  contest_refund: "报名费退还",
  capital_in: "资金转入",
  capital_out: "资金转出",
  liquidate: "退赛折算",
  writeoff: "运维清零",
};

/**
 * 查表取名，**未知值原样返回**（不显示「未知」、不显示空）。
 *
 * 后端新加一个状态时，界面直接露出原始 code——看到就知道该补哪一行，
 * 比显示一格空白或「未知」好排查。
 */
export function labelOf<T extends string>(
  map: Record<T, string>,
  value: T | string,
): string {
  return map[value as T] ?? value;
}

/**
 * 事件来源的种类（`event.origin` / `run_record.origin` 冒号前那段）。
 *
 * **开放值域**，所以是 `Record<string, string>` 不是封闭枚举：`human:<id>` / `agent:<id>`
 * 的 id 由用户和 agent 自己定（`human:owner:dev` 这种带冒号的后缀也真的存在），
 * 不能穷举。这里只译「种类」，后面那段原样带出来。
 */
const ORIGIN_KIND_LABEL: Record<string, string> = {
  rule: "规则",
  trading: "交易",
  scheduler: "调度",
  human: "用户",
  agent: "Agent",
  system: "系统",
};

/**
 * `human:3` → 「用户 #3」；`human:owner:dev` → 「用户 #owner:dev」；
 * `rule` → 「规则」；空值 → 「—」；未知种类原样。
 */
export function formatOrigin(origin: string | null | undefined): string {
  if (!origin) return "—";
  const index = origin.indexOf(":");
  if (index < 0) return ORIGIN_KIND_LABEL[origin] ?? origin;
  const kind = ORIGIN_KIND_LABEL[origin.slice(0, index)] ?? origin.slice(0, index);
  return `${kind} #${origin.slice(index + 1)}`;
}

/* ---------------- Prompt 审计（docs/prompt-management.md §7–§10） ---------------- */

/** `run_prompt.variant`：全量 / 续用。轮换与退回由行上的布尔决定，不进枚举。 */
export const PROMPT_VARIANT_LABEL: Record<string, string> = {
  full: "全量",
  resume: "续用",
};

/**
 * 分段来源（`PromptSection.source`，§7）。**开放值域**：后端加段先上、这里后补译，
 * 未知值原样输出（`labelOf` 兜底），不要为了「译不出来」把它塞进 unknown。
 */
export const PROMPT_SECTION_SOURCE_LABEL: Record<string, string> = {
  "agent.me": "角色设定",
  "agent.environment": "owner 与账户",
  "contest.snapshot": "比赛规则快照",
  "wake.claim": "唤醒上下文",
  "static.prompt": "固定提示词",
  playbook: "打法模板",
  "event.recent": "最近事件",
  "owner.notes": "owner 指令",
  "desk+note": "记忆与笔记",
  "session.handoff": "交接摘要",
};

/** 执行端口：ACP（常驻会话）/ CLI（每轮唤起）。 */
export const PROMPT_TRANSPORT_LABEL: Record<string, string> = {
  acp: "ACP",
  cli: "CLI",
};

/** 两轮 diff 的段状态（§9.3）。`missing` = 右轮没有这段，`added` = 左轮没有。 */
export const PROMPT_DIFF_STATUS_LABEL: Record<string, string> = {
  same: "未变",
  changed: "有变化",
  missing: "段缺失",
};


export const CONFIG_GROUP_LABEL: Record<string, string> = {
  agent: "Agent 设置", risk: "风控设置", system: "系统设置", contest: "比赛设置",
};
export const CONFIG_VALUE_TYPE_LABEL: Record<string, string> = {
  int: "整数", float: "小数", bool: "开关", str: "文本", list: "列表", dict: "对象", json: "结构化数据",
};
