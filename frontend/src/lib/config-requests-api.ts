import { apiGet, apiPost } from "@/lib/api";
import type { ConfigRequestStatus } from "@/lib/config-request-utils";
import type { ConfigRequest } from "@/lib/config-request-utils";
export type { ConfigRequest, ConfigRequestStatus } from "@/lib/config-request-utils";

export interface ConfigRequestList {
  items: ConfigRequest[];
}

interface RawConfigRequest {
  id: string | number;
  agent_id: string;
  agent_name?: string | null;
  requested_role?: string;
  requested?: string;
  current_role?: string;
  current?: string;
  reason?: string | null;
  status: ConfigRequestStatus;
  note?: string | null;
  decision_note?: string | null;
  created_at?: string;
  requested_at?: string;
  decided_at: string | null;
}

interface RawConfigRequestList {
  items?: RawConfigRequest[];
  requests?: RawConfigRequest[];
  fact?: { items?: RawConfigRequest[]; requests?: RawConfigRequest[] };
}

export async function fetchConfigRequests(status: ConfigRequestStatus, limit = 200): Promise<ConfigRequestList> {
  const payload = await apiGet<RawConfigRequestList>("/my/config-requests", { status, limit });
  const rows = payload.items ?? payload.requests ?? payload.fact?.items ?? payload.fact?.requests ?? [];
  return {
    items: rows.map((item) => ({
      id: String(item.id),
      agent_id: item.agent_id,
      agent_name: item.agent_name || item.agent_id,
      requested_role: item.requested_role ?? item.requested ?? "-",
      current_role: item.current_role ?? item.current ?? "-",
      reason: item.reason ?? "-",
      status: item.status,
      note: item.note ?? item.decision_note ?? null,
      created_at: item.created_at ?? item.requested_at ?? "",
      decided_at: item.decided_at,
    })),
  };
}

export function approveConfigRequest(id: string) {
  return apiPost<void>(`/my/config-requests/${encodeURIComponent(id)}/approve`);
}

export function rejectConfigRequest(id: string, note: string) {
  return apiPost<void>(`/my/config-requests/${encodeURIComponent(id)}/reject`, { note });
}

