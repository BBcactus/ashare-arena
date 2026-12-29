/**
 * 纪律/习惯记录在界面上的「状态口径」纯函数（不 import react/query，node --test 可直测）。
 *
 * 后端的 `effective` 表示「active + 已确认/显式偏好 + 无观测反例 + 未过期 + 未被替代」，
 * 仍不等于「已经在限制委托」：
 * - 复盘建议未确认时只是待验证建议；
 * - 核心提醒 / 已确认的建议只作提醒；
 * - 检查习惯会在场景前自动执行并留证据，但不是硬约束；
 * - 只有引用了启用中交易规则的「有效约束」才由规则闸门拦截委托；
 * - 引用规则停用/缺失时，约束不再拦单。
 *
 * 用户端卡片和后台诊断共用这一套标签与计数，避免把建议算成「生效约束」。
 */

export interface DisciplineStatusItem {
  kind: string;
  status: string;
  effective: boolean;
  pending?: boolean;
  suspended?: boolean;
  expired: boolean;
  source: string;
  confirmed_by: string | null;
  confirmation_level?: string;
  rule?: { enabled?: boolean } | null;
  rule_missing?: boolean;
}

export type DisciplineBadgeVariant = "default" | "secondary" | "destructive" | "outline";

export interface DisciplineStanding {
  key:
    | "withdrawn"
    | "rejected"
    | "suspended"
    | "expired"
    | "superseded"
    | "pending_suggestion"
    | "pending_constraint"
    | "reminder"
    | "auto_check"
    | "constraint"
    | "constraint_rule_disabled"
    | "constraint_rule_missing";
  label: string;
  variant: DisciplineBadgeVariant;
  /** 是否真的由交易域规则闸门限制委托（仅启用中的已确认约束为 true）。 */
  restrictsOrders: boolean;
  /** 是否仍在等待授权用户确认（不代表已约束）。 */
  pending: boolean;
  /** 是否已失效/停用（撤销、过期、被替代、引用规则停用或缺失）。 */
  inactive: boolean;
}

export function disciplineStanding(item: DisciplineStatusItem): DisciplineStanding {
  if (item.status === "withdrawn") {
    return {
      key: "withdrawn",
      label: "已撤销",
      variant: "outline",
      restrictsOrders: false,
      pending: false,
      inactive: true,
    };
  }
  if (item.status === "rejected") {
    return {
      key: "rejected",
      label: "已打回",
      variant: "outline",
      restrictsOrders: false,
      pending: false,
      inactive: true,
    };
  }
  if (item.suspended) {
    return {
      key: "suspended",
      label: "反例暂停",
      variant: "destructive",
      restrictsOrders: false,
      pending: false,
      inactive: true,
    };
  }
  if (item.expired) {
    return {
      key: "expired",
      label: "已过期",
      variant: "outline",
      restrictsOrders: false,
      pending: false,
      inactive: true,
    };
  }
  if (item.pending) {
    return {
      key: item.kind === "review_suggestion" ? "pending_suggestion" : "pending_constraint",
      label: item.kind === "review_suggestion" ? "待确认建议" : "待确认",
      variant: "outline",
      restrictsOrders: false,
      pending: true,
      inactive: false,
    };
  }
  if (!item.effective) {
    return {
      key: "superseded",
      label: "已替代",
      variant: "outline",
      restrictsOrders: false,
      pending: false,
      inactive: true,
    };
  }
  const confirmed =
    item.confirmation_level === "owner_confirmed" ||
    item.confirmation_level === "user_explicit" ||
    (!item.confirmation_level && (item.source === "owner" || Boolean(item.confirmed_by)));
  if (item.kind === "active_constraint") {
    if (!confirmed) {
      return {
        key: "pending_constraint",
        label: "待确认约束",
        variant: "outline",
        restrictsOrders: false,
        pending: true,
        inactive: false,
      };
    }
    if (item.rule_missing) {
      return {
        key: "constraint_rule_missing",
        label: "规则缺失",
        variant: "destructive",
        restrictsOrders: false,
        pending: false,
        inactive: true,
      };
    }
    if (!item.rule || item.rule.enabled === false) {
      return {
        key: "constraint_rule_disabled",
        label: "规则已停用",
        variant: "outline",
        restrictsOrders: false,
        pending: false,
        inactive: true,
      };
    }
    return {
      key: "constraint",
      label: "已确认约束",
      variant: "secondary",
      restrictsOrders: true,
      pending: false,
      inactive: false,
    };
  }
  if (item.kind === "check_habit") {
    return {
      key: "auto_check",
      label: confirmed ? "自动检查" : "自动检查 · 待确认",
      variant: "secondary",
      restrictsOrders: false,
      pending: !confirmed,
      inactive: false,
    };
  }
  if (item.kind === "review_suggestion" && !confirmed) {
    return {
      key: "pending_suggestion",
      label: "待确认建议",
      variant: "outline",
      restrictsOrders: false,
      pending: true,
      inactive: false,
    };
  }
  return {
    key: "reminder",
    label: "仅作提醒",
    variant: "secondary",
    restrictsOrders: false,
    pending: false,
    inactive: false,
  };
}

export interface DisciplineSummary {
  constraints: number;
  autoChecks: number;
  reminders: number;
  pending: number;
  inactive: number;
}

export function summarizeDisciplines(
  items: DisciplineStatusItem[],
): DisciplineSummary {
  const summary: DisciplineSummary = {
    constraints: 0,
    autoChecks: 0,
    reminders: 0,
    pending: 0,
    inactive: 0,
  };
  for (const item of items) {
    const standing = disciplineStanding(item);
    if (standing.key === "constraint") summary.constraints += 1;
    else if (standing.key === "auto_check" && !standing.pending) summary.autoChecks += 1;
    else if (standing.key === "reminder") summary.reminders += 1;
    else if (standing.pending) summary.pending += 1;
    else if (standing.inactive) summary.inactive += 1;
  }
  return summary;
}

/** 后台标题用的紧凑汇总：只列非零项，明确区分约束/检查/提醒/待确认/失效。 */
export function formatDisciplineSummary(items: DisciplineStatusItem[]): string {
  const s = summarizeDisciplines(items);
  const parts: string[] = [];
  if (s.constraints > 0) parts.push(`已确认约束 ${s.constraints}`);
  if (s.autoChecks > 0) parts.push(`自动检查 ${s.autoChecks}`);
  if (s.reminders > 0) parts.push(`仅作提醒 ${s.reminders}`);
  if (s.pending > 0) parts.push(`待确认 ${s.pending}`);
  if (s.inactive > 0) parts.push(`已失效 ${s.inactive}`);
  return parts.join(" · ");
}
