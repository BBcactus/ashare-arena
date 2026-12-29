/**
 * 承诺履行的纯展示口径。
 *
 * 服务端已经给出 `status` / `status_text` / `reason_text` / 证据 id；这里只决定
 * 用什么视觉层级和一行摘要展示，**不重新判断是否完成**。
 */
import type {
  CommitmentItem,
  CommitmentOccurrence,
  CommitmentView,
} from "@/lib/commitment-api";

export type CommitmentBadgeVariant =
  | "default"
  | "secondary"
  | "destructive"
  | "outline";

/** 已核验执行最醒目；失败/错过/记录异常用危险色；进行中次一级。 */
export function commitmentStatusVariant(status: string): CommitmentBadgeVariant {
  if (status === "fulfilled") return "default";
  if (status === "missed" || status === "failed" || status === "invalid") {
    return "destructive";
  }
  if (status === "partial" || status === "due" || status === "due_soon") {
    return "secondary";
  }
  return "outline";
}

const WEEKDAY_LABELS = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"];

/** 承诺节奏的人话：周度带周几（ISO 1=周一…7=周日）；未知值原样回退。 */
export function commitmentCadenceText(
  commitment: Pick<CommitmentItem, "cadence" | "cadence_weekday">,
): string {
  if (commitment.cadence === "once") return "一次";
  if (commitment.cadence === "every_trading_day") return "每个交易日";
  if (commitment.cadence === "weekly") {
    const weekday = commitment.cadence_weekday;
    if (
      typeof weekday === "number" &&
      Number.isInteger(weekday) &&
      weekday >= 1 &&
      weekday <= 7
    ) {
      return `每周${WEEKDAY_LABELS[weekday]}`;
    }
    return "每周";
  }
  return commitment.cadence;
}

/** 这条承诺下一次什么时候触发；取消/未排程不能显示成「下次 …」。 */
export function commitmentScheduleText(view: CommitmentView): string {
  if (view.commitment.canceled_at !== null) return "已取消";
  if (view.commitment.superseded_by !== null) return "已被改期替代";
  if (!view.scheduled || !view.next_trigger_at) return "未排程";
  return "已排程";
}

/** 一次到期实例的证据摘要；没有 id 就明说没有，不拿状态文字冒充证据。 */
export function occurrenceEvidenceText(occurrence: CommitmentOccurrence): string {
  const parts = [
    occurrence.run_ids.length ? `run ${occurrence.run_ids.join(",")}` : "",
    occurrence.tool_call_ids.length
      ? `工具 ${occurrence.tool_call_ids.join(",")}`
      : "",
    occurrence.artifact_ids.length
      ? `产物 ${occurrence.artifact_ids.join(",")}`
      : "",
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : "—";
}

/**
 * 模型自己的完成声明（wake_done / agenda_done / 自由文本）只作为「自称」展示，
 * 放在证据旁边，避免读者把自述当成核验结果。
 */
export function occurrenceClaimText(occurrence: CommitmentOccurrence): string {
  return occurrence.claims.length ? `自称：${occurrence.claims.join("；")}` : "";
}

/** 承诺对执行的要求：工具、产物、数据窗；空值不占一行。 */
export function commitmentRequirementsText(view: CommitmentView): string {
  const parts: string[] = [];
  if (view.commitment.required_tools.length) {
    parts.push(`工具 ${view.commitment.required_tools.join("、")}`);
  }
  if (view.commitment.required_artifacts.length) {
    parts.push(`产物 ${view.commitment.required_artifacts.join("、")}`);
  }
  if (view.commitment.data_window) {
    parts.push(
      `数据窗 ${view.commitment.data_window.start} 至 ${view.commitment.data_window.end}`,
    );
  }
  return parts.join(" · ");
}
