import { formatPrice, formatRatioPct } from "@/lib/format";
import type {
  WatchCondition,
  WatchConditionMetric,
  WatchConditionOp,
} from "@/lib/agent-types";

export const WATCH_METRIC_LABELS: Record<WatchConditionMetric, string> = {
  price: "价格",
  change_pct: "涨跌幅",
  limit_up: "涨停价",
  limit_down: "跌停价",
};

export const WATCH_OP_LABELS: Record<WatchConditionOp, string> = {
  ">=": "≥",
  "<=": "≤",
  ">": ">",
  "<": "<",
};

/** 单条阈值 → 「涨跌幅≥5.00%」；涨跌幅存的是比例，展示时 ×100。 */
export function conditionText(condition: WatchCondition): string {
  const value =
    condition.metric === "change_pct"
      ? formatRatioPct(condition.value, 2, false)
      : formatPrice(condition.value);
  return `${WATCH_METRIC_LABELS[condition.metric]}${WATCH_OP_LABELS[condition.op]}${value}`;
}

/** 多条阈值（AND）→ 「涨跌幅≥5.00%、价格≤10.00」；空条件就是涨跌停提醒。 */
export function conditionsText(conditions: WatchCondition[]): string {
  if (conditions.length === 0) return "涨跌停";
  return conditions.map(conditionText).join("、");
}
