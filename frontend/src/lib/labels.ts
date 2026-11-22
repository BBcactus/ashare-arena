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
import type { AdminTaskKind } from "./admin-api";
import type { ContestStatus } from "./competition-types";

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
  | "discarded";
/** 任务 / 数据源一次运行的结局；`never` 是「还没跑过」，由后端合成，不是库里的值。 */
export type RunState = "ok" | "error" | "running" | "never";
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
  | "agent_conversation"
  | "apikey"
  | "binding"
  | "breaker"
  | "chat_message"
  | "config"
  | "contest"
  | "datasource_endpoint"
  | "note"
  | "order"
  | "plan"
  | "stock"
  | "system"
  | "user"
  | "watch_item"
  | "contest_entry"
  | "event"
  | "playbook"
  | "principal"
  | "role"
  | "task"
  | "user_account"
  | "wake_queue";
/** Agent 的在线度（管理端列表，由最近一次心跳合成）。 */
export type Liveness = "online" | "idle" | "offline";
/** API Key / 配对码状态（`identity/domain/models.py`）。 */
export type ApiKeyStatus = "active" | "revoked";
/** 交易计划状态（`agent/domain/models.py` 的 PlanStatus）。 */
export type PlanStatus =
  | "draft"
  | "active"
  | "triggered"
  | "executed"
  | "invalidated"
  | "expired";

export const AGENT_STATUS_LABEL: Record<AgentStatus, string> = {
  active: "活跃",
  paused: "暂停",
  disabled: "停用",
};

/** 软删的 agent 行还在（历史可查），显示要压过 status，别让人误以为是「停用」。 */
export const AGENT_DELETED_LABEL = "已删除";

export const WAKE_STATUS_LABEL: Record<WakeStatus, string> = {
  queued: "排队中",
  claimed: "已认领",
  running: "执行中",
  done: "已投递",
  dead: "死信",
  coalesced: "已合并",
  discarded: "已丢弃",
};

export const RUN_STATE_LABEL: Record<RunState, string> = {
  ok: "成功",
  error: "失败",
  running: "运行中",
  never: "未运行",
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
  agent_conversation: "Agent 对话",
  apikey: "API Key",
  binding: "账户绑定",
  breaker: "熔断器",
  chat_message: "聊天消息",
  config: "配置",
  contest: "比赛",
  datasource_endpoint: "数据源端点",
  note: "笔记",
  order: "订单",
  plan: "交易计划",
  stock: "股票",
  system: "系统",
  user: "用户",
  watch_item: "自选",
  contest_entry: "报名记录",
  event: "事件",
  playbook: "打法",
  principal: "资金主体",
  role: "角色",
  task: "定时任务",
  user_account: "用户账号",
  wake_queue: "唤醒队列",
};

export const LIVENESS_LABEL: Record<Liveness, string> = {
  online: "在线",
  idle: "空闲",
  offline: "离线",
};

export const APIKEY_STATUS_LABEL: Record<ApiKeyStatus, string> = {
  active: "使用中",
  revoked: "已吊销",
};

export const PLAN_STATUS_LABEL: Record<PlanStatus, string> = {
  draft: "草稿",
  active: "生效中",
  triggered: "已触发",
  executed: "已执行",
  invalidated: "已失效",
  expired: "已过期",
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
