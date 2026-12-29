/**
 * 假 `@tanstack/react-query` 模块与查询结果预置。
 *
 * SSR 渲染测试不发请求：`useQuery` / `useQueries` / `useSuspenseQuery` 按 `queryKey`
 * 读 `setSsrQuery()` 预置的结果；没预置就抛错（不静默返回 `undefined`，否则缺失配置
 * 会被当成真实空数据混过断言）。口径与 `src/lib/admin-dashboard-states.test.ts`
 * 一致，只是 key 序列化改成对对象键排序的稳定 JSON，并集中到 helper。
 */
import { getSsrState } from "./state.ts";

/** `query()` 返回的假查询结果；额外字段经索引签名透传（如 `isError`、`error`）。 */
export interface QueryStubResult<T = unknown> {
  data: T | undefined;
  error: Error | null;
  status: "pending" | "error" | "success";
  isLoading: boolean;
  isPending: boolean;
  isFetching: boolean;
  isError: boolean;
  isSuccess: boolean;
  isPlaceholderData: boolean;
  refetch: () => Promise<void>;
  [key: string]: unknown;
}

function canonicalize(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    return Object.fromEntries(
      Object.keys(record)
        .sort()
        .map((key) => [key, canonicalize(record[key])]),
    );
  }
  return value === undefined ? null : value;
}

/** 与假 query 模块共用的 key 序列化：对象键排序、数组保序、undefined → null。 */
export function queryKeyId(queryKey: unknown): string {
  return JSON.stringify(canonicalize(queryKey));
}

/** 造一条成功的假查询结果（默认 `data` 有值、无错、非加载），按需覆盖失败/加载字段。 */
export function query<T>(data: T, overrides: Partial<QueryStubResult<T>> = {}): QueryStubResult<T> {
  return {
    data,
    error: null,
    status: "success",
    isLoading: false,
    isPending: false,
    isFetching: false,
    isError: false,
    isSuccess: true,
    isPlaceholderData: false,
    refetch() {
      return Promise.resolve();
    },
    ...overrides,
  };
}

/** 预置单条查询结果；`renderSsr({ queries })` 内部也走这里。 */
export function setSsrQuery(queryKey: unknown, result: unknown): void {
  getSsrState().queries[queryKeyId(queryKey)] = result;
}

/** 批量预置查询结果。 */
export function setSsrQueries(entries: ReadonlyArray<readonly [unknown, unknown]>): void {
  for (const [queryKey, result] of entries) setSsrQuery(queryKey, result);
}

/** 清空已预置的查询结果（不动模块桩）。 */
export function clearSsrQueries(): void {
  getSsrState().queries = {};
}

/**
 * 假 `@tanstack/react-query` 模块源码。
 *
 * 用单引号字符串拼接避免与外层模板字符串的 `${}` 冲突；只依赖 `globalThis.__adminV2Ssr`。
 */
export const FAKE_QUERY_MODULE_SOURCE = `
const canonicalize = (value) => {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === 'object') {
    const record = value;
    return Object.fromEntries(
      Object.keys(record)
        .sort()
        .map((key) => [key, canonicalize(record[key])]),
    );
  }
  return value === undefined ? null : value;
};

const state = () => globalThis.__adminV2Ssr;

const keyId = (queryKey) => JSON.stringify(canonicalize(queryKey));

const lookup = (queryKey) => {
  const queries = state() ? state().queries : {};
  const id = keyId(queryKey);
  if (!Object.prototype.hasOwnProperty.call(queries, id)) {
    throw new Error(
      'SSR 渲染测试未配置查询 ' + id + '：先用 renderSsr({ queries }) 或 setSsrQuery(queryKey, query(...)) 预置',
    );
  }
  return queries[id];
};

const mutationResult = () => ({
  data: undefined,
  error: null,
  variables: undefined,
  status: 'idle',
  isIdle: true,
  isPending: false,
  isLoading: false,
  isSuccess: false,
  isError: false,
  isPaused: false,
  reset() {},
  mutate() {
    throw new Error('SSR 渲染测试不应触发 mutation');
  },
  mutateAsync() {
    return Promise.reject(new Error('SSR 渲染测试不应触发 mutation'));
  },
});

export const useQuery = (options) => lookup(options.queryKey);

export const useSuspenseQuery = (options) => lookup(options.queryKey);

export const useInfiniteQuery = (options) => ({
  ...lookup(options.queryKey),
  fetchNextPage() {
    return Promise.resolve();
  },
  fetchPreviousPage() {
    return Promise.resolve();
  },
  hasNextPage: false,
  hasPreviousPage: false,
  isFetchingNextPage: false,
  isFetchingPreviousPage: false,
});

export const useQueries = (options) => {
  const list = Array.isArray(options) ? options : options.queries;
  const results = list.map((item) => lookup(item.queryKey));
  return typeof options.combine === 'function' ? options.combine(results) : results;
};

export const useSuspenseQueries = (options) => useQueries(options);

export const useMutation = () => mutationResult();

const sharedClient = {
  getQueryData(queryKey) {
    const queries = state() ? state().queries : {};
    const result = queries[keyId(queryKey)];
    return result ? result.data : undefined;
  },
  setQueryData() {},
  invalidateQueries() {
    return Promise.resolve();
  },
  refetchQueries() {
    return Promise.resolve();
  },
  removeQueries() {},
  cancelQueries() {
    return Promise.resolve();
  },
  clear() {},
};

export const useQueryClient = () => sharedClient;

export class QueryClient {
  constructor() {
    Object.assign(this, sharedClient);
  }
}

export const QueryClientProvider = ({ children }) => children;

export const keepPreviousData = (previousData) => previousData;

export const queryOptions = (options) => options;

export const useIsFetching = () => 0;

export const useIsMutating = () => 0;
`;

export const FAKE_QUERY_MODULE_URL = `data:text/javascript;base64,${Buffer.from(
  FAKE_QUERY_MODULE_SOURCE,
  "utf8",
).toString("base64")}`;
