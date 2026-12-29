import { formatPrice, formatRatioPct } from "@/lib/format";
import type {
  WatchCondition,
  WatchConditionMetric,
  WatchConditionOp,
  WatchEventCondition,
  WatchEventName,
  WatchThresholdCondition,
} from "@/lib/agent-types";

export const WATCH_METRIC_LABELS: Record<WatchConditionMetric, string> = {
  price: "价格",
  change_pct: "涨跌幅",
  limit_up: "涨停价",
  limit_down: "跌停价",
  volume_ratio: "量比",
};

export const WATCH_OP_LABELS: Record<WatchConditionOp, string> = {
  ">=": "≥",
  "<=": "≤",
  ">": ">",
  "<": "<",
};

export const WATCH_EVENT_LABELS: Record<WatchEventName, string> = {
  first_seal: "首封",
  re_seal: "回封",
  broken_board: "炸板",
  seal_ratio_drop: "封单比骤降",
};

/** 事件条件 → 「首封」「封单比骤降」。 */
export function eventConditionText(condition: WatchEventCondition): string {
  return WATCH_EVENT_LABELS[condition.event];
}

/** 单条阈值 → 「涨跌幅≥5.00%」「量比≥2.50 倍」；涨跌幅存的是比例，展示时 ×100。 */
export function thresholdConditionText(condition: WatchThresholdCondition): string {
  const suffix = condition.metric === "volume_ratio" ? " 倍" : "";
  const value =
    condition.metric === "change_pct"
      ? formatRatioPct(condition.value, 2, false)
      : `${formatPrice(condition.value)}${suffix}`;
  return `${WATCH_METRIC_LABELS[condition.metric]}${WATCH_OP_LABELS[condition.op]}${value}`;
}

/** 一条条件（阈值或事件）的展示文案。 */
export function conditionText(condition: WatchCondition): string {
  return "event" in condition
    ? eventConditionText(condition)
    : thresholdConditionText(condition);
}

/** 多条条件 → 「涨跌幅≥5.00%、首封」；空条件就是涨跌停提醒。 */
export function conditionsText(conditions: WatchCondition[]): string {
  if (conditions.length === 0) return "涨跌停";
  return conditions.map(conditionText).join("、");
}
