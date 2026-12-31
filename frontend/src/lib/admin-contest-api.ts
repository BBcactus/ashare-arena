import type { ContestAnnouncementFact } from "@/lib/competition-types";
import { API_PREFIX } from "@/lib/api";

export interface AdminContestPromptPreset {
  key: "1w" | "1m" | "1q" | string;
  name: string;
  text: string;
  version: number;
  builtin: boolean;
  customized: boolean;
  updated_at: string | null;
}

export interface AdminContestPrompt {
  prompt_text: string | null;
  prompt_version: number | null;
  status: string;
  editable: boolean;
}

interface ApiEnvelope<T> {
  code: number;
  message?: string;
  detail?: string;
  data: T;
}

async function request<T>(method: "GET" | "PUT" | "POST" | "DELETE", path: string, body?: unknown) {
  const response = await fetch(`${API_PREFIX}${path}`, {
    method,
    credentials: "include",
    headers: {
      Accept: "application/json",
      "X-Admin-Request": "1",
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const payload = (await response.json().catch(() => null)) as ApiEnvelope<T> | null;
  if (!response.ok) {
    throw new Error(payload?.detail || payload?.message || `HTTP ${response.status}`);
  }
  if (!payload || payload.code !== 0) {
    throw new Error(payload?.message || "响应格式无效");
  }
  return payload.data;
}

export function listAdminContestPromptPresets() {
  return request<AdminContestPromptPreset[]>("GET", "/admin/contests/prompt-presets");
}

export function getAdminContestPrompt(contestId: number) {
  return request<AdminContestPrompt>("GET", `/admin/contests/${contestId}/prompt`);
}

export function updateAdminContestPrompt(contestId: number, prompt_text: string) {
  return request<AdminContestPrompt>("PUT", `/admin/contests/${contestId}/prompt`, {
    prompt_text,
  });
}

export function saveAdminContestPromptPreset(preset: { key?: string; name: string; text: string; expected_version: number }) {
  const { key, ...body } = preset;
  return request<AdminContestPromptPreset>(key ? "PUT" : "POST", `/admin/contests/prompt-presets${key ? `/${encodeURIComponent(key)}` : ""}`, body);
}
export function deleteAdminContestPromptPreset(preset: AdminContestPromptPreset) {
  return request<{ key: string; restored_default: boolean }>("DELETE", `/admin/contests/prompt-presets/${encodeURIComponent(preset.key)}`, { expected_version: preset.version });
}
export function getAdminContestAnnouncements(contestId: number) {
  return request<ContestAnnouncementFact>("GET", `/admin/contests/${contestId}/announcements`);
}
export function pushAdminContestAnnouncement(contestId: number, request_id: string, message: string) {
  return request<{ created: number; announced: { agent_id: string; created: boolean }[] }>("POST", `/admin/contests/${contestId}/announcements`, { request_id, message });
}


export interface ContestEcosystemItem {
  agent_id: string;
  account_id: string | null;
  trade_date: string;
  rank: number;
  risk_adjusted_score: string | number;
  return_pct: string | number;
  max_drawdown: string | number;
  volatility: string | number;
  trades_count: number;
  pool: string;
  tier: string;
  resource_multiplier: string | number;
  exploration_quota: boolean;
  reasons: string[];
  metrics: Record<string, unknown>;
  config_version: number;
  algorithm_version: string;
}

export interface ContestEcosystemLatest {
  contest_id: number;
  trade_date: string | null;
  count: number;
  items: ContestEcosystemItem[];
  algorithm_version?: string;
  metrics_definition?: Record<string, string>;
}

export function getContestEcosystemLatest(contestId: number) {
  return request<ContestEcosystemLatest>(
    "GET",
    `/contests/${contestId}/ecosystem/latest`,
  );
}
