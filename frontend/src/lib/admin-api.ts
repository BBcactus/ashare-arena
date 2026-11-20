/** 管理后台 REST 客户端：Cookie 会话 + CSRF 头，与面向 agent 的 `lib/api.ts` 分开。 */
import { API_PREFIX } from "@/lib/api";

export class AdminApiError extends Error {
  status: number;

  constructor(message: string, status = 0) {
    super(message);
    this.name = "AdminApiError";
    this.status = status;
  }
}

export interface AdminUser {
  id: string;
  username: string;
  display_name: string | null;
  role: string;
  status: string;
  must_change_password: boolean;
  last_login_at: string | null;
  created_at: string | null;
}

export interface AdminRoleInfo {
  name: string;
  description: string | null;
}

export interface AdminPrincipal {
  admin: AdminUser;
  role: AdminRoleInfo;
  permissions: string[];
  session_id: string;
}

export interface AdminLoginResult extends AdminPrincipal {
  expires_at: string;
}

export interface AdminSessionInfo {
  id: string;
  ip: string | null;
  user_agent: string | null;
  expires_at: string;
  idle_expires_at: string;
  revoked_at: string | null;
  created_at: string | null;
  current: boolean;
}

interface Envelope<T> {
  code: number;
  message: string;
  data: T;
}

const CSRF_HEADERS = {
  Accept: "application/json",
  "X-Admin-Request": "1",
} as const;

async function adminRequest<T>(
  method: "GET" | "POST" | "DELETE",
  path: string,
  body?: unknown
): Promise<T> {
  const response = await fetch(`${API_PREFIX}${path}`, {
    method,
    credentials: "include",
    headers: {
      ...CSRF_HEADERS,
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });

  const payload = (await response.json().catch(() => null)) as
    | Envelope<T>
    | null;

  if (!response.ok) {
    throw new AdminApiError(
      payload?.message || `请求失败：HTTP ${response.status}`,
      response.status
    );
  }
  if (payload === null) {
    throw new AdminApiError("响应不是合法 JSON", response.status);
  }
  if (payload.code !== 0) {
    throw new AdminApiError(
      payload.message || `请求失败：code ${payload.code}`,
      response.status
    );
  }
  return payload.data;
}

export function loginAdmin(username: string, password: string) {
  return adminRequest<AdminLoginResult>("POST", "/admin/auth/login", {
    username,
    password,
  });
}

export function logoutAdmin() {
  return adminRequest<{ logged_out: boolean }>("POST", "/admin/auth/logout");
}

export function fetchAdminMe() {
  return adminRequest<AdminPrincipal>("GET", "/admin/me");
}

export function changeAdminPassword(oldPassword: string, newPassword: string) {
  return adminRequest<{ relogin_required: boolean }>(
    "POST",
    "/admin/auth/password",
    { old_password: oldPassword, new_password: newPassword }
  );
}

export function listAdminSessions() {
  return adminRequest<{ sessions: AdminSessionInfo[] }>(
    "GET",
    "/admin/auth/sessions"
  );
}

export function revokeAdminSession(sessionId: string) {
  return adminRequest<{ session_id: string; revoked: boolean }>(
    "DELETE",
    `/admin/auth/sessions/${sessionId}`
  );
}

export interface HealthInfo {
  ok: boolean;
  app: string;
  env: string;
  time: string;
}

export function fetchHealth(): Promise<HealthInfo> {
  return adminRequest<HealthInfo>("GET", "/admin/health");
}

export const adminMeQueryOptions = {
  queryKey: ["admin", "me"] as const,
  queryFn: fetchAdminMe,
  retry: false,
  staleTime: 30_000,
};
