import type { AgentId } from "@/lib/identity-ids";
/**
 * 承诺履约读接口（`GET /api/v1/agents/{id}/commitments`）。
 *
 * 这里只展示服务端已经算好的 verdict：`status` / `reason_text` / `run_ids` /
 * `tool_call_ids` / `artifact_ids`。前端不根据「有没有 run」「最近有没有同名工具」
 * 自己判完成，避免把自述或同名历史调用当成证据。
 */
import { apiGet, apiPost } from "@/lib/api";
import type { ToolResult } from "@/lib/types";

export type CommitmentCadence = "once" | "every_trading_day" | "weekly";

export interface CommitmentMessage {
  id: number;
  role: string;
  content: string;
  created_at: string | null;
  recalled: boolean;
}

export interface CommitmentOccurrence {
  agenda_id: number;
  occurrence_at: string;
  deadline: string;
  trigger_event_id: number | null;
  delivered_at: string | null;
  agenda_status: string;
  status: string;
  status_text: string;
  verified: boolean;
  actionable: boolean;
  replay_allowed: boolean;
  reasons: string[];
  reason_text: string[];
  run_ids: number[];
  tool_call_ids: string[];
  artifact_ids: string[];
  claims: string[];
  next_occurrence_at: string | null;
}

export interface CommitmentItem {
  commitment_id: string;
  title: string;
  cadence: CommitmentCadence;
  /** 仅 cadence=weekly 有效：ISO 周几 1=周一…7=周日（北京时间）。 */
  cadence_weekday?: number | null;
  due_at: string;
  execution_window_seconds: number;
  required_tools: string[];
  required_artifacts: string[];
  data_window: { start: string; end: string } | null;
  source_message_id: number | null;
  reply_message_id: number | null;
  /** 可读提示：未设 required_tools/artifacts 只能自述收尾 / 声明了数据窗时的核验口径（不是报错）。 */
  verification_note?: string | null;
  created_by: string;
  created_at: string | null;
  canceled_at: string | null;
  superseded_by: string | null;
  superseded_at: string | null;
}

export interface CommitmentView {
  commitment: CommitmentItem;
  scheduled: boolean;
  scheduling_status: string;
  scheduling_reasons: string[];
  scheduling_reason_text: string[];
  next_trigger_at: string | null;
  occurrences: CommitmentOccurrence[];
  source_message: CommitmentMessage | null;
  reply_message: CommitmentMessage | null;
}

export interface CommitmentListFact {
  items: CommitmentView[];
  count: number;
}

export async function fetchAgentCommitments(agentId: AgentId, limit = 20) {
  const result = await apiGet<ToolResult<CommitmentListFact>>(
    `/agents/${agentId}/commitments`,
    { limit },
    { agentId }
  );
  return result.fact ?? { items: [], count: 0 };
}

export function cancelAgentCommitment(agentId: AgentId, commitmentId: string) {
  return apiPost<Record<string, unknown>>(
    `/agents/${agentId}/commitments/${encodeURIComponent(commitmentId)}/cancel`,
    undefined,
    { agentId }
  );
}

export interface RescheduleInput {
  title: string;
  due_at: string;
  cadence: CommitmentCadence;
  cadence_weekday?: number | null;
  required_tools: string[];
  required_artifacts: string[];
  execution_window_seconds: number;
}

export function rescheduleAgentCommitment(
  agentId: AgentId,
  commitmentId: string,
  input: RescheduleInput
) {
  return apiPost<Record<string, unknown>>(
    `/agents/${agentId}/commitments/${encodeURIComponent(commitmentId)}/reschedule`,
    input,
    { agentId }
  );
}
