import { API_PREFIX } from "@/lib/api";
import { AdminApiError, type AdminLoginResult } from "@/lib/admin-api";

/**
 * admin-v2 登录请求（T0.3）。
 *
 * 复用旧 `/api/v1/admin/auth/login` 契约（Cookie 会话 + `X-Admin-Request` CSRF 头），
 * 额外解析 429 的 `Retry-After`（响应头优先，其次 envelope `data.detail.retry_after_seconds`），
 * 供登录页做倒计时并禁用提交。不改后端、不另存会话。
 */

export const DEFAULT_LOGIN_RETRY_AFTER_SECONDS = 60;

export class AdminLoginError extends AdminApiError {
  readonly retryAfterSeconds: number | null;

  constructor(message: string, status: number, retryAfterSeconds: number | null = null) {
    super(message, status);
    this.name = "AdminLoginError";
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

/**
 * 解析 `Retry-After`：支持整数秒（"30"）与 HTTP-date；解析不出返回 `null`。
 * 返回至少 1 秒的正整数。
 */
export function parseRetryAfterSeconds(
  value: string | null | undefined,
  nowMs: number = Date.now(),
): number | null {
  if (!value) return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number.parseInt(trimmed, 10);
    return seconds > 0 ? seconds : null;
  }
  if (!/[A-Za-z]/.test(trimmed)) return null;
  const timestamp = Date.parse(trimmed);
  if (Number.isNaN(timestamp)) return null;
  return Math.max(1, Math.ceil((timestamp - nowMs) / 1000));
}

interface RawLoginEnvelope {
  readonly code?: unknown;
  readonly message?: unknown;
  readonly data?: unknown;
}

function payloadRetryAfterSeconds(payload: RawLoginEnvelope | null): number | null {
  const data = payload?.data;
  if (typeof data !== "object" || data === null) return null;
  const detail = (data as { readonly detail?: unknown }).detail;
  if (typeof detail !== "object" || detail === null) return null;
  const raw = (detail as { readonly retry_after_seconds?: unknown }).retry_after_seconds;
  if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) return Math.ceil(raw);
  if (typeof raw === "string") return parseRetryAfterSeconds(raw);
  return null;
}

/** 429 错误上的倒计时秒数（从 `AdminLoginError` 结构上读取，便于测试替身复用）。 */
export function loginRetryAfterSecondsOf(error: unknown): number | null {
  if (typeof error !== "object" || error === null || !("retryAfterSeconds" in error)) {
    return null;
  }
  const raw = (error as { readonly retryAfterSeconds?: unknown }).retryAfterSeconds;
  return typeof raw === "number" && Number.isFinite(raw) && raw > 0 ? Math.ceil(raw) : null;
}

export function isRateLimitedLoginError(error: unknown): boolean {
  if (typeof error !== "object" || error === null) return false;
  const status = (error as { readonly status?: unknown }).status;
  return status === 429 || loginRetryAfterSecondsOf(error) !== null;
}

function envelopeMessage(payload: RawLoginEnvelope | null, fallback: string): string {
  return typeof payload?.message === "string" && payload.message.length > 0
    ? payload.message
    : fallback;
}

export async function loginAdminV2(
  username: string,
  password: string,
): Promise<AdminLoginResult> {
  const response = await fetch(`${API_PREFIX}/admin/auth/login`, {
    method: "POST",
    credentials: "include",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Admin-Request": "1",
    },
    body: JSON.stringify({ username, password }),
  });

  const payload = (await response.json().catch(() => null)) as RawLoginEnvelope | null;

  if (!response.ok) {
    const message = envelopeMessage(payload, `请求失败：HTTP ${response.status}`);
    if (response.status === 429) {
      const retryAfter =
        parseRetryAfterSeconds(response.headers.get("Retry-After")) ??
        payloadRetryAfterSeconds(payload) ??
        DEFAULT_LOGIN_RETRY_AFTER_SECONDS;
      throw new AdminLoginError(message, response.status, retryAfter);
    }
    throw new AdminLoginError(message, response.status);
  }

  if (payload === null) {
    throw new AdminLoginError("响应不是合法 JSON", response.status);
  }
  if (payload.code !== 0) {
    throw new AdminLoginError(
      envelopeMessage(payload, `请求失败：code ${String(payload.code)}`),
      response.status,
    );
  }
  return payload.data as AdminLoginResult;
}
