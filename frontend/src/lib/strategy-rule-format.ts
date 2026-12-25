/**
 * 策略规则的状态/原因码标签与数值口径（纯函数，可被 node:test 直接运行）。
 *
 * 口径：
 * - 后端新增枚举值时，查表失败回退原始码而不是显示空白；
 * - 金额、比例缺失显示「—」，不当 0；
 * - 422 校验错误从四段信封的 `data.detail.errors` 或 `data.fact.errors` 提取。
 */
import { formatAmount } from "./format.ts";
import type { ValidateError } from "./strategy-rule-types.ts";

export type RuleTone = "success" | "warning" | "danger" | "info" | "neutral";

export const STRATEGY_RULE_STATUS_LABEL: Record<string, string> = {
  draft: "草稿",
  validated: "已校验",
  replay_checked: "已过门槛",
  shadow: "影子观察",
  active: "运行中",
  paused: "已暂停",
  standby: "待命",
  auto_stopped: "已自动停用",
  retired: "已退役",
};

const STRATEGY_RULE_STATUS_TONE: Record<string, RuleTone> = {
  draft: "neutral",
  validated: "info",
  replay_checked: "info",
  shadow: "info",
  active: "success",
  paused: "warning",
  standby: "warning",
  auto_stopped: "danger",
  retired: "neutral",
};

export function ruleStatusLabel(status: string | null | undefined): string {
  if (!status) return "—";
  return STRATEGY_RULE_STATUS_LABEL[status] ?? status;
}

export function ruleStatusTone(status: string | null | undefined): RuleTone {
  if (!status) return "neutral";
  return STRATEGY_RULE_STATUS_TONE[status] ?? "neutral";
}

export const AUTO_STOP_REASON_LABEL: Record<string, string> = {
  rejects_limit: "当日拒单达上限",
  trial_budget_inactive: "试验预算未启用",
  trial_budget_mismatch: "试验预算不匹配",
  trial_budget_rejected: "试验预算拒绝",
  autoexec_disabled: "自动执行已关闭",
  role_trading_disabled: "角色禁止交易",
  account_archived: "账户已归档",
  strategy_guard_unavailable: "风控守卫不可用",
  order_error: "下单异常",
};

export function autoStopReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "—";
  return AUTO_STOP_REASON_LABEL[reason] ?? reason;
}

export const SIGNAL_STATUS_LABEL: Record<string, string> = {
  claimed: "已认领",
  shadow: "影子触发",
  placed: "已发单",
  rejected: "已拒单",
  error: "异常",
};

export function signalStatusLabel(status: string | null | undefined): string {
  if (!status) return "—";
  return SIGNAL_STATUS_LABEL[status] ?? status;
}

export function signalStatusTone(status: string | null | undefined): RuleTone {
  switch (status) {
    case "placed":
      return "success";
    case "shadow":
      return "info";
    case "claimed":
      return "info";
    case "rejected":
      return "warning";
    case "error":
      return "danger";
    default:
      return "neutral";
  }
}

export const SIGNAL_LEG_LABEL: Record<string, string> = {
  b: "开仓买",
  s: "卖出",
  x: "退出",
};

export function signalLegLabel(leg: string | null | undefined): string {
  if (!leg) return "—";
  return SIGNAL_LEG_LABEL[leg] ?? leg;
}

export const SIGNAL_MODE_LABEL: Record<string, string> = {
  live: "实盘模拟",
  shadow: "影子",
};

export function signalModeLabel(mode: string | null | undefined): string {
  if (!mode) return "—";
  return SIGNAL_MODE_LABEL[mode] ?? mode;
}

export const SKIP_REASON_LABEL: Record<string, string> = {
  no_quote: "无盘口",
  quote_stale: "盘口过期",
  t1_locked: "T+1 锁定",
  limit_up: "涨停无法买",
  limit_down: "跌停无法卖",
  order_in_flight: "在途订单",
  no_position: "无持仓",
  feature_unknown: "特征未知",
  kill_switch: "Kill Switch",
  account_switch: "账户开关关闭",
  window_closed: "不在窗口",
  cooldown: "冷却中",
  daily_limit: "日笔数上限",
  daily_orders_limit: "日委托上限",
  shadow_cap: "影子触发上限",
  auto_stop_cancel_failed: "自动停用撤单失败",
  fill_rejected: "成交被拒",
  orphan_position: "孤儿持仓",
};

export function skipReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "—";
  return SKIP_REASON_LABEL[reason] ?? reason;
}

export const SHADOW_UNMET_LABEL: Record<string, string> = {
  "shadow.no_observation": "尚无影子观察",
  "shadow.insufficient_coverage": "覆盖时长不足",
  "shadow.insufficient_evals": "评估次数不足",
  "shadow.invariant_errors": "存在不变量错误",
  "gate.expired": "门槛已过期",
  "gate.not_passed": "尚未通过回放门槛",
};

export function unmetLabel(code: string): string {
  return SHADOW_UNMET_LABEL[code] ?? code;
}

/** 缺失安全金额：null/undefined/空串 → 「—」，否则 `¥` + 缩写。 */
export function moneyText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  return `¥${formatAmount(value)}`;
}

/** 比例（0–1）→ 百分比文本，缺失显示「—」。 */
export function ratioText(value: string | number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) return "—";
  return `${(num * 100).toFixed(digits)}%`;
}

export function pnlText(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) return "—";
  const sign = num > 0 ? "+" : num < 0 ? "-" : "";
  return `${sign}¥${formatAmount(Math.abs(num))}`;
}

function asErrors(value: unknown): ValidateError[] {
  if (!Array.isArray(value)) return [];
  const out: ValidateError[] = [];
  for (const item of value) {
    if (item && typeof item === "object") {
      const row = item as { code?: unknown; path?: unknown; message?: unknown };
      out.push({
        code: typeof row.code === "string" ? row.code : "spec.invalid",
        path: typeof row.path === "string" ? row.path : "$",
        message: typeof row.message === "string" ? row.message : "校验失败",
      });
    }
  }
  return out;
}

/** 从 422 响应体或 ApiError.data 提取字段级校验错误。 */
export function extractValidationErrors(data: unknown): ValidateError[] {
  if (!data || typeof data !== "object") return [];
  const envelope = data as {
    detail?: { errors?: unknown };
    fact?: { errors?: unknown };
  };
  const fromDetail = asErrors(envelope.detail?.errors);
  if (fromDetail.length > 0) return fromDetail;
  return asErrors(envelope.fact?.errors);
}

/** 影子覆盖进度（covered/min → 0–100，min 非法时 null）。 */
export function progressPct(current: number | null | undefined, target: number | null | undefined): number | null {
  if (current === null || current === undefined || target === null || target === undefined) return null;
  if (!Number.isFinite(current) || !Number.isFinite(target) || target <= 0) return null;
  return Math.max(0, Math.min(100, (current / target) * 100));
}

/** 门槛 summary 归一成可渲染的键值对（后端 #10 给对象，个别历史记录可能是字符串）。 */
export function gateSummaryEntries(
  summary: Record<string, unknown> | string | null | undefined,
): { label: string; value: string }[] {
  if (!summary) return [];
  if (typeof summary === "string") return [{ label: "摘要", value: summary }];
  return Object.entries(summary).map(([key, value]) => ({
    label: key,
    value: typeof value === "object" && value !== null ? JSON.stringify(value) : String(value ?? "—"),
  }));
}

/** 门槛 warnings 元素转文本（正常是字符串，防御非字符串对象）。 */
export function gateWarningText(warning: unknown): string {
  if (typeof warning === "string") return warning;
  if (warning === null || warning === undefined) return "";
  return JSON.stringify(warning);
}
