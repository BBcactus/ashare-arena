/**
 * 数据健康页（T1.5）的纯函数、口径与状态映射。
 *
 * 页面排序、可修性判断、禁用原因、摘要 KPI 口径集中在这里，SSR 测试直接断言，
 * 不依赖 React。行为 parity 基准：旧 `AdminDataHealthPage.tsx`（819 行，只读参考）。
 */
import type {
  AdminDataHealthAnomaly,
  AdminDataHealthSeverity,
  AdminDataHealthStatus,
  AdminDataHealthTable,
  AdminRepairMode,
  AdminSourceGap,
} from "@/lib/admin-api";
import type { AccountId } from "@/lib/identity-ids";
import type { StatusTone } from "../../ui/status-badge";

/** 数据健康轮询间隔（设计文档 §5.2：15–30s，取 30s）。 */
export const DATA_HEALTH_POLL_INTERVAL_MS = 30_000;

export interface SummaryKpiDef {
  readonly key: AdminDataHealthSeverity;
  readonly label: string;
  readonly tone: StatusTone;
  /** 口径：这三个数字按「表」计数，不是异常条数。 */
  readonly hint: string;
}

/**
 * 摘要 3 数字（正常 / 告警 / 异常）。后端 `report.summary` 是按表统计：
 * `ok` 含 `waiting`（上游还没到发布时点不算异常），`warn` 为落后/不完整，`fail` 为无数据/脏数据。
 */
export const SUMMARY_KPIS: readonly SummaryKpiDef[] = [
  { key: "ok", label: "正常", tone: "success", hint: "按表计数，含「等发布」" },
  { key: "warn", label: "告警", tone: "warning", hint: "按表计数，落后 / 不完整" },
  { key: "fail", label: "异常", tone: "danger", hint: "按表计数，无数据 / 脏数据" },
];

/** 状态严重度：越靠前越该先看。`ok` 永远垫底。 */
const STATUS_RANK: Record<AdminDataHealthStatus, number> = {
  empty: 0,
  dirty: 0,
  incomplete: 1,
  stale: 2,
  waiting: 3,
  ok: 3,
};

/** 表新鲜度排序：先按严重度，再按落后交易日数降序，最后表名字典序。 */
export function sortHealthTables(
  tables: readonly AdminDataHealthTable[],
): AdminDataHealthTable[] {
  return [...tables].sort(
    (a, b) =>
      STATUS_RANK[a.status] - STATUS_RANK[b.status] ||
      (b.lag_days ?? -1) - (a.lag_days ?? -1) ||
      a.table.localeCompare(b.table),
  );
}

/**
 * 这张表为什么不能修；`null` 表示有回补入口。
 * 没有回补入口的表直接灰掉并给出原因（竞价快照这类过了时点就没了）。
 */
export function repairBlocker(table: AdminDataHealthTable): string | null {
  if (!table.repair) {
    return table.unrepairable_reason ?? "该表没有可用的修复方式";
  }
  return null;
}

/** 等上游发布时的可见原因（与状态徽标相邻展示）。 */
export function publishWaitingReason(
  table: AdminDataHealthTable,
): string | null {
  if (table.status !== "waiting") return null;
  return table.publish_after ? `${table.publish_after} 后才有` : "等发布";
}

/**
 * 行内修复按钮的禁用原因；`null` 表示可点。
 * `waiting` 优先（上游还没发货，即使有 repair 计划也不能修），其次才是无回补入口。
 */
export function repairDisabledReason(
  table: AdminDataHealthTable,
): string | null {
  return publishWaitingReason(table) ?? repairBlocker(table);
}

/** 一键修复只算「有回补入口 + 当前不 ok」的行；`waiting` 是上游还没发货，修不了。 */
export function repairableTables(
  tables: readonly AdminDataHealthTable[],
): AdminDataHealthTable[] {
  return tables.filter(
    (table) =>
      table.status !== "ok" &&
      table.status !== "waiting" &&
      repairBlocker(table) === null,
  );
}

/** 表状态 → StatusBadge tone（设计文档 §4.2：状态色只走 StatusBadge）。 */
export function tableStatusTone(status: AdminDataHealthStatus): StatusTone {
  switch (status) {
    case "ok":
      return "success";
    case "stale":
    case "incomplete":
      return "warning";
    case "empty":
    case "dirty":
      return "danger";
    case "waiting":
    default:
      return "neutral";
  }
}

export function severityTone(severity: AdminDataHealthSeverity): StatusTone {
  if (severity === "ok") return "success";
  if (severity === "warn") return "warning";
  return "danger";
}

export function repairModeTone(mode: AdminRepairMode): StatusTone {
  switch (mode) {
    case "auto":
      return "success";
    case "manual":
      return "warning";
    case "none":
    default:
      return "neutral";
  }
}

/** 异常里可归档的孤儿资金账户 id；其它主体返回 `null`。 */
export function anomalyAccountId(
  anomaly: AdminDataHealthAnomaly,
): AccountId | null {
  const subject = anomaly.subject;
  if (subject?.type === "capital_account" && typeof subject.id === "string") {
    return subject.id;
  }
  return null;
}

export function anomalyKey(
  anomaly: AdminDataHealthAnomaly,
  index: number,
): string {
  return `${anomaly.severity}-${anomaly.table ?? "row"}-${index}`;
}

/** 采集缺口的来源展示名：空字符串表示所有候选源都失败，不是缺字段。 */
export function gapSourceLabel(gap: AdminSourceGap): string {
  return gap.source || "全部候选源";
}

export function isAllSourcesFailed(gap: AdminSourceGap): boolean {
  return gap.error_type === "all_sources_failed";
}
