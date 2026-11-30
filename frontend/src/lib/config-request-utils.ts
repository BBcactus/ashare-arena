export type ConfigRequestStatus = "pending" | "approved" | "rejected";

export interface ConfigRequest {
  id: string;
  agent_id: string;
  agent_name: string;
  requested_role: string;
  current_role: string;
  reason: string;
  status: ConfigRequestStatus;
  note: string | null;
  created_at: string;
  decided_at: string | null;
}

export function pendingRequestCount(items: ConfigRequest[]): number {
  return items.filter((item) => item.status === "pending").length;
}

export function shouldRenderPendingSection(items: ConfigRequest[]): boolean {
  return pendingRequestCount(items) > 0;
}

export function removeConfigRequest(items: ConfigRequest[], id: string): ConfigRequest[] {
  return items.filter((item) => item.id !== id);
}

export function validateRejectionNote(note: string): string | null {
  const length = note.trim().length;
  if (length === 0) return "请填写拒绝理由";
  if (length > 500) return "拒绝理由不能超过 500 字";
  return null;
}

export function configRequestEmptyMessage(status: "pending" | "history"): string {
  return status === "pending" ? "暂无待审批的角色变更申请" : "暂无已处理的申请记录";
}

export function approvalConfirmation(agentName: string, role: string): string {
  return `批准 ${agentName} 变更为「${role}」？批准后立即生效，下单闸门将按新角色判定。`;
}
