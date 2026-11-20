export const API_PREFIX = "/api/v1";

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
  params?: QueryParams
): Promise<T> {
  return request<T>("GET", path, undefined, params);
}

export async function apiPost<T>(path: string, body?: unknown): Promise<T> {
  return request<T>("POST", path, body);
}

export async function apiPatch<T>(path: string, body?: unknown): Promise<T> {
  return request<T>("PATCH", path, body);
}

export async function apiDelete<T>(
  path: string,
  params?: QueryParams
): Promise<T> {
  return request<T>("DELETE", path, undefined, params);
}

async function request<T>(
  method: "GET" | "POST" | "PATCH" | "DELETE",
  path: string,
  body?: unknown,
  params?: QueryParams
): Promise<T> {
  const normalized = path.startsWith("/") ? path : `/${path}`;
  const response = await fetch(
    `${API_PREFIX}${normalized}${buildQuery(params)}`,
    {
      method,
      headers: {
        Accept: "application/json",
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    }
  );

  const payload = (await response.json().catch(() => null)) as
    | ApiEnvelope<T>
    | null;

  if (!response.ok) {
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
