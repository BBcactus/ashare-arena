import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { adminErrorMessage } from "@/lib/admin-errors";
import { cn } from "@/lib/utils";
import { StatusBadge } from "./status-badge";
import { EmptyState, ErrorState, ForbiddenInline, TableSkeleton, UpdatingNotice } from "./states";

/**
 * 六态收口组件（设计文档 §4.2 / §5.1）。
 *
 * 页面不再自己写 `isLoading ? ... : error ? ... : data.length === 0 ? ...`：
 * 加载→骨架、无数据错误→ErrorState（带重试）、有旧数据错误→inline 横幅+旧数据、
 * 空→EmptyState、403→ForbiddenInline。刷新时保留旧数据并用 UpdatingNotice 标注。
 */

export interface AsyncQuerySnapshot<T> {
  readonly data: T | undefined;
  readonly error: unknown;
  readonly status?: string;
  readonly isPending?: boolean;
  readonly isLoading?: boolean;
  readonly isFetching?: boolean;
  readonly refetch: () => unknown;
}

export interface AsyncEmptyConfig<T> {
  /** 判空谓词（如 `(data) => data.items.length === 0`）；不给则默认 null/空串/空数组算空。 */
  readonly predicate?: (data: T) => boolean;
  readonly message?: string;
  readonly action?: ReactNode;
  readonly actionLabel?: string;
  readonly onClear?: () => void;
}

export interface AsyncContentProps<T> {
  readonly query: AsyncQuerySnapshot<T>;
  readonly empty?: boolean | ((data: T) => boolean) | AsyncEmptyConfig<T>;
  readonly skeleton?: ReactNode;
  readonly children: ReactNode | ((data: T) => ReactNode);
  /** 默认 true：重新取数时保留旧数据，只在顶部挂「正在更新…」。 */
  readonly staleWhileRefresh?: boolean;
  readonly className?: string;
}

export function defaultIsEmptyData(data: unknown): boolean {
  if (data === null || data === undefined || data === "") return true;
  return Array.isArray(data) && data.length === 0;
}

/** 错误对象的 HTTP 状态码（`AdminApiError.status`、fetch response.status 或纯 `{ status }`）。 */
export function asyncErrorStatus(error: unknown): number | undefined {
  if (!error || typeof error !== "object") return undefined;
  const record = error as Record<string, unknown>;
  const candidates: unknown[] = [
    record.status,
    typeof record.response === "object" && record.response !== null
      ? (record.response as Record<string, unknown>).status
      : undefined,
  ];
  for (const candidate of candidates) {
    if (typeof candidate === "number" && Number.isFinite(candidate)) return candidate;
    if (typeof candidate === "string" && /^\d{3}$/.test(candidate)) return Number(candidate);
  }
  return undefined;
}

function readStringField(record: unknown, key: string): string | undefined {
  if (!record || typeof record !== "object") return undefined;
  const value = (record as Record<string, unknown>)[key];
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

/**
 * 取错误里的 request_id。后端不是统一信封，这里按常见落点兜底：
 * `requestId` / `request_id` / `detail.request_id` / `response.data.request_id`。
 */
export function asyncErrorRequestId(error: unknown): string | undefined {
  if (!error || typeof error !== "object") return undefined;
  const record = error as Record<string, unknown>;
  const response =
    record.response && typeof record.response === "object"
      ? (record.response as Record<string, unknown>)
      : undefined;
  const detail =
    record.detail && typeof record.detail === "object"
      ? record.detail
      : record.data && typeof record.data === "object"
        ? (record.data as Record<string, unknown>).detail
        : undefined;
  return (
    readStringField(record, "requestId") ??
    readStringField(record, "request_id") ??
    readStringField(detail, "request_id") ??
    readStringField(detail, "requestId") ??
    readStringField(response, "request_id") ??
    readStringField(response?.data, "request_id") ??
    readStringField(response?.data, "requestId")
  );
}

interface ResolvedEmpty<T> {
  readonly isEmpty: boolean;
  readonly config?: AsyncEmptyConfig<T>;
}

function resolveEmpty<T>(
  data: T,
  empty: AsyncContentProps<T>["empty"],
): ResolvedEmpty<T> {
  if (typeof empty === "function") {
    return { isEmpty: empty(data) };
  }
  if (typeof empty === "boolean") {
    return { isEmpty: empty };
  }
  if (empty && typeof empty === "object") {
    return {
      isEmpty: empty.predicate ? empty.predicate(data) : defaultIsEmptyData(data),
      config: empty,
    };
  }
  return { isEmpty: defaultIsEmptyData(data) };
}

export function AsyncContent<T>({
  query,
  empty,
  skeleton,
  children,
  staleWhileRefresh = true,
  className,
}: AsyncContentProps<T>) {
  const data = query.data;
  const hasData = data !== undefined && data !== null;
  const error = query.error;
  const hasError = error !== undefined && error !== null;
  const isFetching = query.isFetching === true;
  const isLoading =
    query.isLoading === true ||
    ((query.isPending === true || query.status === "pending") && isFetching);

  const retry = () => {
    void query.refetch();
  };

  const renderContent = (value: T) => {
    if (typeof children === "function") {
      return children(value);
    }
    return children;
  };

  if (hasError) {
    if (asyncErrorStatus(error) === 403) {
      return <ForbiddenInline className={className} />;
    }
    const message = adminErrorMessage(error);
    if (!hasData) {
      return (
        <ErrorState
          className={className}
          message={message}
          requestId={asyncErrorRequestId(error)}
          onRetry={retry}
        />
      );
    }
    return (
      <div data-slot="async-content" className={cn("space-y-3", className)}>
        <div
          data-slot="async-content-stale-error"
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800 dark:border-amber-900/60 dark:bg-amber-950/40 dark:text-amber-300"
        >
          <span className="min-w-0 flex-1">{message}，下面仍是上次的结果</span>
          <StatusBadge tone="warning">非最新</StatusBadge>
          <Button variant="outline" size="sm" onClick={retry}>
            重试
          </Button>
        </div>
        {renderContent(data)}
      </div>
    );
  }

  if (!hasData) {
    if (isLoading) {
      return <>{skeleton ?? <TableSkeleton />}</>;
    }
    return <EmptyState className={className} />;
  }

  const resolvedEmpty = resolveEmpty(data, empty);
  if (resolvedEmpty.isEmpty) {
    const config = resolvedEmpty.config;
    return (
      <EmptyState
        className={className}
        message={config?.message}
        action={config?.action}
        actionLabel={config?.actionLabel}
        onClear={config?.onClear}
      />
    );
  }

  return (
    <div data-slot="async-content" className={cn("space-y-3", className)}>
      {staleWhileRefresh && isFetching ? <UpdatingNotice /> : null}
      {renderContent(data)}
    </div>
  );
}
