/**
 * 任务管理页（T2.10 / item 607）的纯模型：旧页文案、时间/耗时/结果摘要、确认与错误口径。
 *
 * 与旧 `frontend/src/pages/admin/AdminTasksPage.tsx` 逐字对齐（parity #19）：
 * - 成功 toast：「已触发 sync_marketdata：已经开始跑一轮，原定计划不变」等；
 * - 错误前缀：立即执行「执行失败：」；暂停/恢复「操作失败：」；
 * - 暂停/恢复原因固定为「后台任务暂停 / 后台任务恢复」；
 * - 确认框标题/说明/按钮（含 busy 文案「执行中…」）逐字保留。
 *
 * 独立成纯函数是为了在不触发 mutation 的 SSR 测试里直接断言这些语义。
 */
import type {
  AdminTask,
  AdminTaskHistoryPage,
  AdminTaskLastRun,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";

export type TaskAction = "run" | "pause" | "resume";

/** 进行中的确认请求；`rowId` 仅历史表「重跑」带，用于把错误就近落回那一行。 */
export interface TaskConfirmRequest {
  readonly action: TaskAction;
  readonly task: AdminTask;
  readonly rowId?: number;
}

/** 写操作失败：按任务名（或历史行）就近展示，同时供确认框内 `role="alert"` 使用。 */
export interface TaskActionError {
  readonly action: TaskAction;
  readonly taskName: string;
  readonly rowId?: number;
  readonly message: string;
}

/** 调度任务列表轮询间隔（旧页 15s）。 */
export const TASKS_POLL_INTERVAL_MS = 15_000;
/** 执行历史轮询间隔（旧页 30s）。 */
export const TASK_HISTORY_POLL_INTERVAL_MS = 30_000;
/** 执行历史每页条数（DataTable 无 page size 切换，对齐旧页默认 50）。 */
export const TASK_HISTORY_PAGE_SIZE = 50;
/** 执行历史筛选参数名：总览深链 `?tab=runs&task=<slug>` 与筛选输入共用 `task`。 */
export const TASK_HISTORY_KEYWORD_PARAM = "task";

export const TASK_HISTORY_SCHEMA = {
  keywordParam: TASK_HISTORY_KEYWORD_PARAM,
} as const;

export type TaskTab = "tasks" | "runs";

export const TASK_TABS: readonly {
  readonly value: TaskTab;
  readonly label: string;
}[] = [
  { value: "tasks", label: "任务" },
  { value: "runs", label: "执行历史" },
];

/** 非法/缺失 tab 回落 `tasks`（与旧页默认 tab 一致）。 */
export function resolveTaskTab(requested: string | null | undefined): TaskTab {
  return requested === "runs" ? "runs" : "tasks";
}

/** 当前 tab 对应查询的轮询间隔，供 `LastUpdated` 判定「数据可能已过期」。 */
export function taskPollIntervalMs(tab: TaskTab): number {
  return tab === "runs"
    ? TASK_HISTORY_POLL_INTERVAL_MS
    : TASKS_POLL_INTERVAL_MS;
}

/* -------------------------------------------------------------------------- */
/* 旧页单元格文案                                                              */
/* -------------------------------------------------------------------------- */

/** 空 → `—`；同一北京时间日 → 只给 `HH:mm`，否则 `YYYY-MM-DD HH:mm`（旧 `formatWhen`）。 */
export function formatTaskWhen(iso: string | null | undefined): string {
  if (!iso) return "—";
  const day = formatBeijingDate(iso);
  return day === "-"
    ? formatBeijingTime(iso)
    : `${day} ${formatBeijingTime(iso)}`;
}

/** 毫秒 → `123ms` / `1.2s` / `3min`；空 → `—`（旧 `formatDuration`）。 */
export function formatTaskDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${Number((ms / 1000).toFixed(1))}s`;
  return `${Math.round(ms / 60_000)}min`;
}

/** 执行结果压缩成一行：string 原样，对象 JSON，空/`{}` → `—`，超 90 字截断加 `…`。 */
export function summarizeTaskResult(result: unknown): string {
  if (result === null || result === undefined) return "—";
  if (typeof result === "string") return result;
  try {
    const text = JSON.stringify(result);
    if (!text || text === "{}") return "—";
    return text.length > 90 ? `${text.slice(0, 90)}…` : text;
  } catch {
    return String(result);
  }
}

/** 最近一次执行的事实行：状态（error 优先 error，否则 result，再否则 error 文本）。 */
export function taskLastRunDetail(
  last: AdminTaskLastRun | null | undefined,
): string {
  if (!last) return "";
  const state = last.state ?? "never";
  if (state === "error" && last.error) return last.error;
  if (last.result !== undefined && last.result !== null)
    return summarizeTaskResult(last.result);
  return last.error ?? "";
}

/* -------------------------------------------------------------------------- */
/* 权限、禁用原因与确认框                                                      */
/* -------------------------------------------------------------------------- */

/** 写操作权限（与后端 `require_admin` 对齐）。 */
export const TASK_PERMISSIONS = {
  read: "task:job:read",
  run: "task:job:run",
  pause: "task:job:pause",
} as const;

export interface TaskActionGate {
  readonly canRun: boolean;
  readonly canPause: boolean;
  readonly busy: boolean;
}

/** 立即执行为什么不可用；可用返回 null。权限不足时按钮不渲染（v2 只读收敛），用于纯函数断言。 */
export function runDisabledReason(
  task: AdminTask,
  gate: Pick<TaskActionGate, "canRun" | "busy">,
): string | null {
  if (!gate.canRun) return `缺少 ${TASK_PERMISSIONS.run} 权限`;
  if (task.running) return "任务正在运行，结束后再执行";
  if (gate.busy) return "另一个任务操作正在进行";
  return null;
}

/** 暂停/恢复为什么不可用；可用返回 null。 */
export function toggleDisabledReason(
  gate: Pick<TaskActionGate, "canPause" | "busy">,
): string | null {
  if (!gate.canPause) return `缺少 ${TASK_PERMISSIONS.pause} 权限`;
  if (gate.busy) return "另一个任务操作正在进行";
  return null;
}

/** 按钮的 Tooltip / aria 说明：禁用时给原因，可用时给动作语义。 */
export function taskActionHint(
  action: TaskAction,
  task: AdminTask,
  gate: TaskActionGate,
): string {
  if (action === "run") {
    return runDisabledReason(task, gate) ?? "立即执行一轮，不改计划";
  }
  if (action === "pause") {
    return task.enabled
      ? (toggleDisabledReason(gate) ?? "暂停后不再按计划触发")
      : "任务已暂停";
  }
  return task.enabled
    ? "任务已在运行计划内"
    : (toggleDisabledReason(gate) ?? "恢复后按原计划继续触发");
}

export interface TaskConfirmSpec {
  readonly title: string;
  readonly detail: string;
}

/** 旧页确认框标题与说明（逐字保留）。 */
export const TASK_CONFIRM_SPEC: Record<TaskAction, TaskConfirmSpec> = {
  run: { title: "立即执行？", detail: "会马上跑一轮，原定计划不变。" },
  pause: {
    title: "暂停任务？",
    detail: "正在跑的一轮会跑完，之后不再触发；历史保留。",
  },
  resume: { title: "恢复任务？", detail: "恢复后按原计划继续触发。" },
};

/** 确认框说明 = 任务名 · 旧文案。 */
export function taskConfirmImpact(
  action: TaskAction,
  taskName: string,
): string {
  return `${taskName} · ${TASK_CONFIRM_SPEC[action].detail}`;
}

/** 确认框按钮文案：沿用旧页「取消 / 确认」，进行中文案「执行中…」（三种动作一致）。 */
export const TASK_CONFIRM_BUTTONS = {
  confirmLabel: "确认",
  pendingLabel: "执行中…",
  cancelLabel: "取消",
} as const;

/* -------------------------------------------------------------------------- */
/* 成功 toast / 失败文案 / 请求参数                                            */
/* -------------------------------------------------------------------------- */

/** 成功 toast（旧页逐字，`frontend/src/lib/admin-mutation-feedback.test.ts` 同口径）。 */
export function taskActionSuccessToast(
  action: TaskAction,
  taskName: string,
): string {
  if (action === "run") {
    return `已触发 ${taskName}：已经开始跑一轮，原定计划不变`;
  }
  if (action === "pause") {
    return `已暂停 ${taskName}：正在跑的一轮会跑完，之后不再触发`;
  }
  return `已恢复 ${taskName}：按原计划继续触发`;
}

/** 失败文案：立即执行「执行失败：…」，暂停/恢复「操作失败：…」。 */
export function taskActionFailureMessage(
  action: TaskAction,
  cause: unknown,
): string {
  const prefix = action === "run" ? "执行失败" : "操作失败";
  return `${prefix}：${adminErrorMessage(cause)}`;
}

/** 暂停/恢复携带的审计原因（旧页固定字符串）。 */
export function taskToggleReason(action: "pause" | "resume"): string {
  return action === "pause" ? "后台任务暂停" : "后台任务恢复";
}

/** 旧数据刷新失败的内联提示（旧数据保留 + 标「非最新」）。 */
export function taskRefreshFailureMessage(cause: unknown): string {
  return `刷新失败，下面仍是上次的结果：${adminErrorMessage(cause)}`;
}

export type TaskHistoryFilter = {
  readonly name?: string;
  readonly page: number;
  readonly pageSize: number;
};

/** 执行历史查询参数：keyword trim 后非空才带 `name`；页码最小 1；固定 pageSize 50。 */
export function buildTaskHistoryQuery(
  keyword: string,
  page: number,
): TaskHistoryFilter {
  const name = keyword.trim();
  const safePage = Number.isFinite(page) && page >= 1 ? Math.floor(page) : 1;
  const base = { page: safePage, pageSize: TASK_HISTORY_PAGE_SIZE };
  return name ? { ...base, name } : base;
}

/** 查询 key / 请求同参（历史接口参数名是 camelCase `pageSize`）。 */
export function taskHistoryParams(filter: TaskHistoryFilter): {
  name?: string;
  page: number;
  pageSize: number;
} {
  return filter.name
    ? { name: filter.name, page: filter.page, pageSize: filter.pageSize }
    : { page: filter.page, pageSize: filter.pageSize };
}

/** 执行历史表空态：有任务名筛选 vs 无筛选。 */
export function taskHistoryEmptyMessage(keyword: string): string {
  return keyword.trim() ? "没有符合条件的执行记录" : "还没有执行记录";
}

/** 历史表「结果」列文本（error 优先，否则摘要）。 */
export function taskRunResultText(
  row: AdminTaskHistoryPage["items"][number],
): string {
  return row.error ?? summarizeTaskResult(row.result);
}

/* -------------------------------------------------------------------------- */
/* 行级错误就近匹配                                                            */
/* -------------------------------------------------------------------------- */

/** 任务表：当前错误是否属于这一行。 */
export function taskRowActionError(
  error: TaskActionError | null | undefined,
  taskName: string,
): TaskActionError | null {
  if (!error || error.rowId !== undefined || error.taskName !== taskName)
    return null;
  return error;
}

/** 历史表：当前错误是否属于这一行（必须同时匹配行 id 与任务名）。 */
export function taskRunActionError(
  error: TaskActionError | null | undefined,
  row: { readonly id: number; readonly task_name: string },
): TaskActionError | null {
  if (!error || error.rowId !== row.id || error.taskName !== row.task_name)
    return null;
  return error;
}

/** 确认框内错误：只在弹窗仍对应当前任务与动作时展示；重跑只对同一行展示。 */
export function taskConfirmDialogError(
  error: TaskActionError | null | undefined,
  pending: TaskConfirmRequest | null,
): string | null {
  if (!error || !pending) return null;
  if (error.taskName !== pending.task.name) return null;
  if (error.action !== pending.action) return null;
  if ((error.rowId ?? null) !== (pending.rowId ?? null)) return null;
  return error.message;
}
