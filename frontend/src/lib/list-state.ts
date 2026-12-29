/**
 * 列表状态判定（I04/I05）：把「非法筛选 / 加载 / 失败 / 失败但有旧数据 / 无数据 / 无匹配 / 有数据」
 * 收敛成一个纯函数，页面只负责按结果渲染。
 *
 * 关键约定：
 * - 非法筛选优先于一切：参数不合法时不发请求，更不能落到「没有数据」。
 * - `rows` 是当前还能渲染的行数；React Query 的 `placeholderData` 保留的旧数据也算。
 *   失败时若还有旧数据就进 `stale-error`，保住用户已经看到的内容，只做局部重试。
 * - `hasFilters` 只在无数据时区分「本来就没有」和「被筛掉了」，决定空态文案与是否给清除入口。
 */
export type ListStateKind =
  | "invalid-filter"
  | "loading"
  | "error"
  | "stale-error"
  | "empty"
  | "no-match"
  | "ready";

export interface ListStateInput {
  /** 筛选参数不合法（例如没填完的 UUID）：不请求，也不当作无结果。 */
  invalidFilter?: boolean;
  /** 首次加载中（还没有可渲染的数据）。 */
  isPending?: boolean;
  isError?: boolean;
  /** 当前可渲染的行数，含占位/旧数据。 */
  rows?: number;
  /** 有意义的筛选条件是否生效，用于区分「本来就没有」和「筛掉了」。 */
  hasFilters?: boolean;
}

export function listStateKind({
  invalidFilter = false,
  isPending = false,
  isError = false,
  rows = 0,
  hasFilters = false,
}: ListStateInput): ListStateKind {
  if (invalidFilter) return "invalid-filter";
  if (isPending && rows === 0) return "loading";
  if (isError) return rows > 0 ? "stale-error" : "error";
  if (rows > 0) return "ready";
  return hasFilters ? "no-match" : "empty";
}

/** 该状态是否仍然展示已有数据（`stale-error` 展示旧数据 + 局部错误提示）。 */
export function listStateShowsData(kind: ListStateKind): boolean {
  return kind === "ready" || kind === "stale-error";
}

/** 该状态是否要展示错误条（无数据时整块错误，有旧数据时局部错误）。 */
export function listStateShowsError(kind: ListStateKind): boolean {
  return kind === "error" || kind === "stale-error";
}
