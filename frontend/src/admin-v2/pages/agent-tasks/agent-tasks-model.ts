/**
 * Agent 任务页（T2.11，parity #20）的纯函数与常量。
 *
 * - 状态筛选值来自 URL，`parseAgentTaskStatusFilter` 把未知值收口成 `all`；
 * - 状态 → `StatusBadge` tone 唯一口径（绿=完成、蓝=待回应/进行中、红=拒绝/失败、灰=未知）；
 * - 回执口径：拒绝看 `decline_reason`、完成看 `result`，其余显示 `—`；
 * - 后端只有列表接口（无任务详情），页面只读、无行操作。
 */
import { adminErrorMessage } from "@/lib/admin-errors";
import { AGENT_TASK_STATUS_LABEL } from "@/lib/labels";
import type { AgentTaskItem, AgentTaskStatus } from "@/lib/user-queries";
import type { StatusTone } from "../../ui/status-badge";

/** 分页大小固定 20（与旧页默认一致；URL 只承载 status/q/page）。 */
export const AGENT_TASK_PAGE_SIZE = 20;

export const AGENT_TASK_STATUSES: readonly AgentTaskStatus[] = [
  "pending",
  "accepted",
  "declined",
  "done",
  "failed",
];

export type AgentTaskStatusFilter = AgentTaskStatus | "all";

export interface AgentTaskStatusOption {
  readonly value: AgentTaskStatusFilter;
  readonly label: string;
}

export const AGENT_TASK_STATUS_OPTIONS: readonly AgentTaskStatusOption[] = [
  { value: "all", label: "全部" },
  ...AGENT_TASK_STATUSES.map((status) => ({
    value: status,
    label: AGENT_TASK_STATUS_LABEL[status],
  })),
];

/** URL 里的 `?status=` → 页面筛选值；缺省或非法值都回落 `all`。 */
export function parseAgentTaskStatusFilter(
  raw: string | undefined | null,
): AgentTaskStatusFilter {
  const value = raw?.trim() ?? "";
  return (AGENT_TASK_STATUSES as readonly string[]).includes(value)
    ? (value as AgentTaskStatus)
    : "all";
}

const AGENT_TASK_STATUS_TONE: Record<AgentTaskStatus, StatusTone> = {
  pending: "info",
  accepted: "info",
  declined: "danger",
  done: "success",
  failed: "danger",
};

export function agentTaskStatusTone(status: AgentTaskStatus | string): StatusTone {
  return AGENT_TASK_STATUS_TONE[status as AgentTaskStatus] ?? "neutral";
}

/** 派活/接收方显示名：有名字用名字，缺名回落 `#id`。 */
export function agentDisplayName(
  id: number | string,
  name: string | null | undefined,
): string {
  const trimmed = name?.trim();
  return trimmed ? trimmed : `#${id}`;
}

/** 子任务层级注记（根任务 depth=0 不显示）。 */
export function agentTaskSubtaskNote(depth: number): string {
  return depth > 0 ? ` · 第 ${depth} 层子任务` : "";
}

export interface AgentTaskReceipt {
  readonly kind: "declined" | "result" | "none";
  readonly text: string;
}

/** 回执栏：拒绝看理由、完成看结果，其余状态没有回执内容。 */
export function agentTaskReceipt(
  task: Pick<AgentTaskItem, "status" | "decline_reason" | "result">,
): AgentTaskReceipt {
  if (task.status === "declined" && task.decline_reason?.trim()) {
    return { kind: "declined", text: task.decline_reason };
  }
  if (task.result?.trim()) {
    return { kind: "result", text: task.result };
  }
  return { kind: "none", text: "—" };
}

/** 空态一句原因：有筛选说没有符合条件，无筛选说还没有派活。 */
export function agentTaskEmptyMessage(
  status: AgentTaskStatusFilter,
  keyword: string,
): string {
  return status !== "all" || keyword.trim() !== ""
    ? "没有符合条件的任务"
    : "还没有 agent 派活";
}

/** 刷新失败但保留旧数据时的等价文案（设计文档 §5.1）。 */
export function agentTaskRefreshFailureMessage(cause: unknown): string {
  return `刷新失败，下面仍是上次的结果：${adminErrorMessage(cause)}`;
}
