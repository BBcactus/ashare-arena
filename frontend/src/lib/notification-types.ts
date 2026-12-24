/**
 * 通知（站内信）类型：与 `backend/app/notification/domain/models.py` 的 `to_fact()` 一一对应。
 *
 * `severity` 与事件中枢同源：0=P0 / 1=P1 / 2=P2。`read_at` 为 null 即未读。
 */

export type NotificationKind =
  | "risk_alert"
  | "bust"
  | "contest"
  | "anomaly"
  // 执行端失联（item 204）：本机 listener 没了，agent 不再跑节律
  | "listener"
  // 承诺未核验（item 622）：过了执行窗仍未兑现/无法核实，后台核验通知 owner
  | "commitment";

export interface NotificationItem {
  id: number;
  kind: NotificationKind | string;
  severity: number;
  severity_label: string;
  channel: string;
  title: string;
  body: string;
  payload: Record<string, unknown>;
  event_id: number | null;
  read_at: string | null;
  created_at: string | null;
}

export interface NotificationListFact {
  items: NotificationItem[];
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

export interface UnreadCountFact {
  total: number;
  /** `{"0": 2, "1": 8, "2": 0}`——三个严重度都给，0 是「确实没有」。 */
  by_severity: Record<string, number>;
}

export const NOTIFICATION_KINDS: { value: NotificationKind; label: string }[] = [
  { value: "risk_alert", label: "风控" },
  { value: "bust", label: "爆仓" },
  { value: "contest", label: "赛况" },
  { value: "anomaly", label: "异常" },
  { value: "listener", label: "执行端" },
  { value: "commitment", label: "承诺" },
];

export function kindLabel(kind: string): string {
  return NOTIFICATION_KINDS.find((item) => item.value === kind)?.label ?? kind;
}

/** P0 用 destructive、P1 用琥珀色，P2 不画左边框（一眼看出轻重）。 */
export function severityBorder(severity: number): string {
  if (severity === 0) return "border-l-2 border-destructive";
  if (severity === 1) return "border-l-2 border-amber-500";
  return "";
}
