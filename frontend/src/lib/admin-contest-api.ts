import { API_PREFIX } from "@/lib/api";

export interface AdminContestPromptPreset {
  key: "1d" | "1w" | "1m" | "1q" | string;
  name: string;
  text: string;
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

async function request<T>(method: "GET" | "PUT", path: string, body?: unknown) {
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
