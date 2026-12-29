/**
 * `useLiveQuery`：轮询型读查询的统一入口（设计文档 §5.2）。
 *
 * - 默认 30s 轮询 + 窗口重新聚焦时刷新；
 * - 由调用方传 `paused`（如表单打开）暂停轮询，避免后台刷新把正在编辑的数据顶掉；
 * - 额外返回 `lastUpdatedAt` / `isStale`（超过 2× 间隔算过期），配合 `LastUpdated` 展示。
 */
import {
  useQuery,
  type UseQueryOptions,
  type UseQueryResult,
} from "@tanstack/react-query";
import {
  isLastUpdatedStale,
  LAST_UPDATED_DEFAULT_INTERVAL_MS,
} from "../ui/last-updated";

export interface LiveQueryOptions<TData>
  extends Omit<UseQueryOptions<TData>, "refetchInterval" | "refetchOnWindowFocus"> {
  /** 轮询间隔（毫秒），默认 30s。 */
  readonly intervalMs?: number;
  /** true 时暂停轮询（例如编辑表单打开期间）；重新聚焦时仍会刷新。 */
  readonly paused?: boolean;
}

export interface LiveQueryMeta {
  /** 上次成功取数时间（毫秒时间戳）；从未成功过为 0。 */
  readonly lastUpdatedAt: number;
  /** 超过 2× 轮询间隔未更新。 */
  readonly isStale: boolean;
}

export type LiveQueryResult<TData> = UseQueryResult<TData> & LiveQueryMeta;

/** 纯函数：把业务选项展开成 useQuery 的轮询/focus 口径。 */
export function liveQueryOptions<TData>(
  options: LiveQueryOptions<TData>,
): UseQueryOptions<TData> {
  const {
    intervalMs = LAST_UPDATED_DEFAULT_INTERVAL_MS,
    paused = false,
    ...rest
  } = options;
  return {
    ...rest,
    refetchInterval: paused ? false : intervalMs,
    refetchOnWindowFocus: true,
  };
}

/** 纯函数：从 `dataUpdatedAt` 推导 `lastUpdatedAt` / `isStale`。 */
export function liveQueryMeta(
  dataUpdatedAt: unknown,
  intervalMs: number = LAST_UPDATED_DEFAULT_INTERVAL_MS,
  now: number = Date.now(),
): LiveQueryMeta {
  const lastUpdatedAt =
    typeof dataUpdatedAt === "number" &&
    Number.isFinite(dataUpdatedAt) &&
    dataUpdatedAt > 0
      ? dataUpdatedAt
      : 0;
  return {
    lastUpdatedAt,
    isStale: isLastUpdatedStale(lastUpdatedAt, intervalMs, now),
  };
}

export function useLiveQuery<TData>(
  options: LiveQueryOptions<TData>,
  now: number = Date.now(),
): LiveQueryResult<TData> {
  const intervalMs = options.intervalMs ?? LAST_UPDATED_DEFAULT_INTERVAL_MS;
  const query = useQuery(liveQueryOptions(options));
  return {
    ...query,
    ...liveQueryMeta(query.dataUpdatedAt, intervalMs, now),
  };
}
