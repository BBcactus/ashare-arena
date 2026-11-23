import { currentAgentId, currentToken, useAuthStore } from "@/lib/auth-storage";

export const API_PREFIX = "/api/v1";

export interface ApiOptions {
  /**
   * 显式指定这次请求以哪个 agent 的身份发出（`X-Arena-Agent`）。
   * 省略 = 用全局选中的 agent；用户页面跨 agent 展示时，写操作必须打给条目所属的 agent。
   */
  agentId?: number | null;
}

/** 请求头：登录后自动带 JWT 与当前 agent（未登录则一个都不带，兼容 dev）。 */
export function authHeaders(agentId?: number | null): Record<string, string> {
  const token = currentToken();
  if (!token) return {};
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  const effective = agentId === undefined ? currentAgentId() : agentId;
  if (effective !== null) headers["X-Arena-Agent"] = String(effective);
  return headers;
}

export interface ApiEnvelope<T> {
  code: number;
  message: string;
  data: T;
}

export type QueryParams = Record<
  string,
  string | number | boolean | null | undefined
>;

function buildQuery(params?: QueryParams): string {
  if (!params) return "";
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) continue;
    search.append(key, String(value));
  }
  const query = search.toString();
  return query ? `?${query}` : "";
}

export async function apiGet<T>(
  path: string,
  params?: QueryParams,
  options?: ApiOptions
): Promise<T> {
  return request<T>("GET", path, undefined, params, options);
}

export async function apiPost<T>(
  path: string,
  body?: unknown,
  options?: ApiOptions
): Promise<T> {
  return request<T>("POST", path, body, undefined, options);
}

export async function apiPatch<T>(
  path: string,
  body?: unknown,
  options?: ApiOptions
): Promise<T> {
  return request<T>("PATCH", path, body, undefined, options);
}

export async function apiPut<T>(
  path: string,
  body?: unknown,
  options?: ApiOptions
): Promise<T> {
  return request<T>("PUT", path, body, undefined, options);
}

export async function apiDelete<T>(
  path: string,
  params?: QueryParams,
  options?: ApiOptions
): Promise<T> {
  return request<T>("DELETE", path, undefined, params, options);
}

async function request<T>(
  method: "GET" | "POST" | "PATCH" | "PUT" | "DELETE",
  path: string,
  body?: unknown,
  params?: QueryParams,
  options?: ApiOptions
): Promise<T> {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  const response = await fetch(
    `${API_PREFIX}${normalized}${buildQuery(params)}`,
    {
      method,
      headers: {
        Accept: "application/json",
        ...authHeaders(options?.agentId),
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    }
  );
  return readEnvelope<T>(response);
}

/** multipart 上传：不手写 Content-Type，让浏览器补 boundary。 */
export async function apiUpload<T>(
  path: string,
  form: FormData,
  options?: ApiOptions
): Promise<T> {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  const response = await fetch(`${API_PREFIX}${normalized}`, {
    method: "POST",
    headers: { Accept: "application/json", ...authHeaders(options?.agentId) },
    body: form,
  });
  return readEnvelope<T>(response);
}

/** 二进制下载（附件要带鉴权头，`<a href>` 带不上 JWT）。 */
export async function apiGetBlob(path: string): Promise<Blob> {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  const url = normalized.startsWith(API_PREFIX)
    ? normalized
    : `${API_PREFIX}${normalized}`;
  const response = await fetch(url, { headers: authHeaders() });
  if (!response.ok) {
    if (response.status === 401 && currentToken()) {
      useAuthStore.getState().logout();
    }
    throw new Error(`下载失败：HTTP ${response.status}`);
  }
  return response.blob();
}

async function readEnvelope<T>(response: Response): Promise<T> {
  const payload = (await response.json().catch(() => null)) as
    | ApiEnvelope<T>
    | null;

  if (!response.ok) {
    // 401/403 且是凭证问题：清掉本地登录态，让路由守卫把用户送回登录页
    if (response.status === 401 && currentToken()) {
      useAuthStore.getState().logout();
    }
    // 后端的业务错误也走统一 envelope（code/message），优先透出 message
    throw new Error(
      payload?.message || `请求失败：HTTP ${response.status}`
    );
  }
  if (payload === null) {
    throw new Error("响应不是合法 JSON");
  }
  if (payload.code !== 0) {
    throw new Error(payload.message || `请求失败：code ${payload.code}`);
  }
  return payload.data;
}
