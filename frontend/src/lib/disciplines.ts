import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPatch, apiPost } from "@/lib/api";
import type { AgentId } from "@/lib/identity-ids";
import type { TradeRule, TradeRulesPayload } from "@/lib/trade-rule-format";
import { useSession } from "@/lib/user-queries";

export const DISCIPLINE_KIND_LABEL: Record<string, string> = {
  review_suggestion: "复盘建议",
  core_reminder: "核心提醒",
  check_habit: "检查习惯",
  active_constraint: "有效约束",
};

export const DISCIPLINE_CATEGORY_LABEL: Record<string, string> = {
  core: "核心认知",
  habit: "场景习惯",
  lesson: "复盘教训",
  constraint: "硬规则",
};

export const CONFIRMATION_LABEL: Record<string, string> = {
  owner_confirmed: "用户确认",
  user_explicit: "用户明确偏好",
  agent_inferred: "Agent 归纳 · 待确认",
};

export const SCENE_LABEL: Record<string, string> = {
  screen: "选股",
  buy: "买入",
  review: "复盘",
};

export interface DisciplineRecentCheck {
  checked_at: string | null;
  scene: string | null;
  code: string | null;
  status: string | null;
  reason: string | null;
  gap: string | null;
  hit_dates: string[];
  automatic?: boolean;
  trigger?: string | null;
}

export interface DisciplineRecentPreparation {
  prepared_at: string | null;
  scene: string | null;
  automatic: boolean;
  trigger: string | null;
  candidate_count: number;
  suspended_ids: string[];
}

export interface DisciplineItem {
  id: string;
  version: number;
  kind: string;
  kind_label: string;
  category: string;
  category_label: string;
  title: string;
  status: string;
  status_label?: string;
  source: string;
  source_ref: string;
  scenes: string[];
  scene_labels: string[];
  scope: Record<string, string>;
  reason: string;
  counterexample: string;
  counterexamples: string[];
  evidence: string[];
  evidence_refs: string[];
  confidence: number;
  confirmation_level: string;
  confirmation_label: string;
  invalid_when: string;
  check: string | null;
  check_params: Record<string, number>;
  rule_id: string | null;
  supersedes: string[];
  expires_on: string | null;
  confirmed_by: string | null;
  updated_at: string | null;
  effective: boolean;
  superseded?: boolean;
  partially_superseded?: boolean;
  superseded_by?: string[];
  superseded_contexts?: Array<{
    id: string;
    scenes: string[];
    scope: Record<string, string>;
  }>;
  pending?: boolean;
  suspended?: boolean;
  expired: boolean;
  rule: TradeRule | null;
  rule_missing: boolean;
  recent_checks: DisciplineRecentCheck[];
  recent_preparations: DisciplineRecentPreparation[];
}

export interface DisciplinePreparationFailure {
  prepared_at: string | null;
  scene: string | null;
  automatic: boolean;
  trigger: string | null;
  error_type: string;
}

export interface DisciplinesPayload {
  agent_id: string;
  items: DisciplineItem[];
  count: number;
  active_count: number;
  by_kind: Record<string, number>;
  by_category: Record<string, number>;
  category_labels: Record<string, string>;
  kind_labels: Record<string, string>;
  preparation_failures?: DisciplinePreparationFailure[];
}

export interface DisciplineCreateInput {
  kind: string;
  title: string;
  scenes: string[];
  reason?: string;
  counterexample?: string;
  evidence?: string[];
  check?: string | null;
  check_params?: Record<string, number>;
  rule_id?: string | null;
  expires_on?: string | null;
  invalid_when?: string;
  counterexamples?: string[];
  evidence_refs?: string[];
  scope?: Record<string, string>;
  confidence?: number;
}

export type DisciplinePatchInput = Partial<
  Omit<DisciplineCreateInput, "kind"> & {
    kind: string;
    status: "active" | "withdrawn" | "rejected";
    confirmation_level: "owner_confirmed" | "user_explicit";
  }
>;

export function useAgentDisciplines(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "disciplines"],
    queryFn: () => apiGet<DisciplinesPayload>(`/my/agents/${agentId}/disciplines`),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

export {
  buildDisciplineFeedbackInput,
  disciplineFeedbackError,
} from "./discipline-feedback";
export type {
  DisciplineFeedbackDraft,
  DisciplineFeedbackInput,
  DisciplineFeedbackOutcome,
} from "./discipline-feedback";
import type { DisciplineFeedbackInput } from "./discipline-feedback";

export function useRecordDisciplineFeedback(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ itemId, input }: { itemId: string; input: DisciplineFeedbackInput }) =>
      apiPost<DisciplineItem>(`/my/agents/${agentId}/disciplines/${itemId}/feedback`, input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "memory"] });
    },
  });
}

export function useCreateDiscipline(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: DisciplineCreateInput) =>
      apiPost<DisciplineItem>(`/my/agents/${agentId}/disciplines`, input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "memory"] });
    },
  });
}

export function useUpdateDiscipline(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ itemId, patch }: { itemId: string; patch: DisciplinePatchInput }) =>
      apiPatch<DisciplineItem>(`/my/agents/${agentId}/disciplines/${itemId}`, patch),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "memory"] });
    },
  });
}

export function useWithdrawDiscipline(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (itemId: string) =>
      apiDelete<DisciplineItem>(`/my/agents/${agentId}/disciplines/${itemId}`),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "memory"] });
    },
  });
}

export interface OwnerRuleInput {
  rule_type: string;
  params: Record<string, unknown>;
  note?: string;
}

export function useCreateOwnerRule(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: OwnerRuleInput) =>
      apiPost<TradeRule>(`/my/agents/${agentId}/rules`, input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "rules"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
    },
  });
}

export function useUpdateOwnerRule(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      ruleId,
      patch,
    }: {
      ruleId: number;
      patch: { params?: Record<string, unknown>; enabled?: boolean; note?: string };
    }) => apiPatch<TradeRule>(`/my/agents/${agentId}/rules/${ruleId}`, patch),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "rules"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
    },
  });
}

export function useDeleteOwnerRule(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (ruleId: number) =>
      apiDelete<{ rule_id: number; removed: boolean }>(
        `/my/agents/${agentId}/rules/${ruleId}`,
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "rules"] });
      void qc.invalidateQueries({ queryKey: ["user", "agent", agentId, "disciplines"] });
    },
  });
}

export type { TradeRulesPayload };
