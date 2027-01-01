import type { AgentId } from "@/lib/identity-ids";
import { currentToken, useAuthStore } from "@/lib/auth-storage";
import { ApiError } from "@/lib/api-error";

export const API_PREFIX = "/api/v1";

export interface ApiOptions {
  /**
   * 显式声明这次请求以哪个 agent 的身份发出（`X-Arena-Agent`）。
   * 省略 / `null` = **不属于任何 agent**，按登录用户身份发，后端不会替你挑一个。
   *
   * 只有「这条数据属于某个 agent」时才传：账户 → 绑定该账户的 agent
   * （`account-scope.ts` 的 `accountTradeScope`），单聊 / agent 详情 → 路由里的 agent。
   * 判断标准是数据归属，不是「界面当前停在哪」。
   */
  agentId?: AgentId | null;
}

/** 请求头：登录后带 JWT；`agentId` 显式给了才带 `X-Arena-Agent`（未登录则一个都不带，兼容 dev）。 */
export function authHeaders(agentId?: AgentId | null): Record<string, string> {
  const token = currentToken();
  if (!token) return {};
  const headers: Record<string, string> = { Authorization: `Bearer ${token}` };
  if (agentId != null) headers["X-Arena-Agent"] = String(agentId);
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
  options?: ApiOptions,
  retried = false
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
  const payload = (await response.json().catch(() => null)) as
    | ApiEnvelope<T>
    | null;
  // access 过期（15 分钟短票，item 224）：先静默刷新一次再重放；并发请求共享同一次
  // 刷新。`/auth/*` 自身不触发（刷新端点 401 = 族已死，直接走登出，防互踩）。
  if (
    !response.ok &&
    isSessionInvalidError(response.status, payload?.data) &&
    currentToken() &&
    !retried &&
    !normalized.startsWith("/auth/")
  ) {
    const fresh = await refreshOnce();
    if (fresh) {
      return request<T>(method, path, body, params, options, true);
    }
  }
  return finishEnvelope<T>(response, payload);
}

/** multipart 上传：不手写 Content-Type，让浏览器补 boundary。 */
export async function apiUpload<T>(
  path: string,
  form: FormData,
  options?: ApiOptions,
  retried = false
): Promise<T> {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  const response = await fetch(`${API_PREFIX}${normalized}`, {
    method: "POST",
    headers: { Accept: "application/json", ...authHeaders(options?.agentId) },
    body: form,
  });
  const payload = (await response.json().catch(() => null)) as
    | ApiEnvelope<T>
    | null;
  if (
    !response.ok &&
    isSessionInvalidError(response.status, payload?.data) &&
    currentToken() &&
    !retried &&
    !normalized.startsWith("/auth/")
  ) {
    const fresh = await refreshOnce();
    if (fresh) {
      return apiUpload<T>(path, form, options, true);
    }
  }
  return finishEnvelope<T>(response, payload);
}

/**
 * 会话失效类错误码：只有「这份 JWT 本身不可用」的 401 才清登录态。
 *
 * 403 一律不清（`auth.forbidden` / agent 已停用都不是登录过期）；401 也要看 `data.code`：
 * 后端按凭证类型分码，`agent.disabled` / `agent.deleted` / `auth.invalid_apikey`
 * 是 agent 通道的事，不该把浏览器用户踢回登录页（PR #344 复评 P2）。
 */
const SESSION_INVALID_CODES = new Set(["auth.token_invalid", "auth.missing_token"]);

function isSessionInvalidError(status: number, data: unknown): boolean {
  if (status !== 401) return false;
  const code = (data as { code?: unknown } | null | undefined)?.code;
  return typeof code === "string" && SESSION_INVALID_CODES.has(code);
}

/**
 * 二进制下载（附件要带鉴权头，`<a href>` 带不上 JWT）。
 *
 * 单聊附件（`/chat/attachments/{id}`）是 agent 通道，必须传 `agentId`——附件属于
 * 哪条会话就传哪个 agent，省略 = 按用户身份发，后端会 404 `attachment.not_found`。
 */
export async function apiGetBlob(
  path: string,
  agentId?: AgentId | null,
  retried = false
): Promise<Blob> {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  const url = normalized.startsWith(API_PREFIX)
    ? normalized
    : `${API_PREFIX}${normalized}`;
  const response = await fetch(url, { headers: authHeaders(agentId) });
  if (!response.ok) {
    const payload = (await response.json().catch(() => null)) as
      | ApiEnvelope<unknown>
      | null;
    // 与 request() 同一套口径：短效 access 过期先静默刷新一次再重放（blob 响应不可
    // 重用，先判错误码；`/auth/*` 不走刷新防互踩）。
    if (
      isSessionInvalidError(response.status, payload?.data) &&
      currentToken() &&
      !retried &&
      !normalized.startsWith("/auth/")
    ) {
      const fresh = await refreshOnce();
      if (fresh) {
        return apiGetBlob(path, agentId, true);
      }
    }
    if (isSessionInvalidError(response.status, payload?.data) && currentToken()) {
      useAuthStore.getState().clearLocal();
    }
    throw new Error(`下载失败：HTTP ${response.status}`);
  }
  return response.blob();
}

/**
 * access 过期后的静默刷新（item 224）。
 *
 * - 单飞：并发请求共享同一次 `POST /auth/refresh`（refresh 是一次性票，各刷各的会
 *   触发服务端重用检测把整族撤销——绝不能每请求各刷一次）；
 * - refresh 只活在那一个请求里：`credentials:"include"` 带上 HttpOnly Cookie，
 *   新 access 经 `setToken` 回写，refresh 明文绝不进 localStorage；
 * - 失败回 `null`：调用方清本地登录态（服务端族已不可用，不必再调 /auth/logout）。
 */
let refreshPromise: Promise<string | null> | null = null;

function refreshOnce(): Promise<string | null> {
  if (!refreshPromise) {
    refreshPromise = doRefresh().finally(() => {
      refreshPromise = null;
    });
  }
  return refreshPromise;
}

async function doRefresh(): Promise<string | null> {
  try {
    const resp = await fetch(`${API_PREFIX}/auth/refresh`, {
      method: "POST",
      credentials: "include",
      headers: { Accept: "application/json" },
    });
    if (!resp.ok) return null;
    const payload = (await resp.json().catch(() => null)) as
      | ApiEnvelope<{ access_token?: unknown }>
      | null;
    const token = payload?.code === 0 ? payload.data?.access_token : undefined;
    if (typeof token !== "string" || !token) return null;
    useAuthStore.getState().setToken(token);
    return token;
  } catch {
    return null;
  }
}

/** 响应落判：401+会话码 → 清本地（真登出由 `auth-storage.logout` 负责）。 */
function finishEnvelope<T>(response: Response, payload: ApiEnvelope<T> | null): T {
  if (!response.ok) {
    // 只有 401 且 code 是会话失效类才登出：403（权限/停用）不清登录态，
    // 401 的 agent.disabled 等非会话错误也不清（PR #344 复评 P2）。
    if (isSessionInvalidError(response.status, payload?.data) && currentToken()) {
      useAuthStore.getState().clearLocal();
    }
    // 后端的业务错误也走统一 envelope（code/message），优先透出 message
    throw new ApiError(
      payload?.message || `请求失败：HTTP ${response.status}`, response.status, payload?.data
    );
  }
  if (payload === null) {
    throw new Error("响应不是合法 JSON");
  }
  if (payload.code !== 0) {
    throw new ApiError(payload.message || `请求失败：code ${payload.code}`, response.status, payload.data);
  }
  return payload.data;
}
