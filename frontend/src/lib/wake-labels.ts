/**
 * 事件闭环的状态词表（唯一中文映射点）。
 *
 * 后端只回 code（设计文档 §8）：事件中心的投递矩阵、agent 动态流的「未叫醒」行、
 * 订阅详情三处共用这里的映射，不要再各自翻译一套。中文名变了改这里；
 * 出现不认识的 code 原样露出（`labelOf` 的约定），排查时好 grep。
 */
export {
  labelOf,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  WAKE_STATUS_LABEL,
} from "@/lib/labels";

/** 未投递原因：发布时落表的七种 + 按当前订阅重算出来的四种。 */
export const GATE_REASON_LABEL: Record<string, string> = {
  unsubscribed: "未订阅",
  targeted_away: "定向排除",
  severity_capped: "超出级别上限",
  reflow: "自发事件回流保护",
  scoped_out: "非本场成员",
  wake_cooldown: "唤醒冷却中",
  coalesced: "同类唤醒已排队",
  quiet_hours: "静默时段",
  wake_budget: "已达每日唤醒上限",
  token_budget: "已达 Token 上限",
  enqueue_conflict: "已存在唤醒记录",
};

export function gateReasonLabel(reason: string | null | undefined): string | null {
  if (!reason) return null;
  return GATE_REASON_LABEL[reason] ?? reason;
}

/** 投递汇总的六档。`delivered` 是「已收尾」不是「投出去了」——认领时被预算拦下的单列 `skipped`。 */
export const DELIVERY_BUCKET_LABEL = {
  pending: "待送达",
  delivered: "已收尾",
  skipped: "跳过",
  failed: "死信",
  discarded: "已丢弃",
  unknown: "未知",
} as const;

export type DeliveryBucket = keyof typeof DELIVERY_BUCKET_LABEL;

export { quietBacklogDeliveryLabel } from "@/lib/quiet-backlog-label";
