/**
 * `useUrlListState`：列表页 URL 状态（page / q / filters）的统一读写（设计文档 §5.2）。
 *
 * 约束：
 * - 默认值不写进 URL（page=1、默认 keyword、默认 filter 省略）；
 * - 变更筛选/关键词重置 `page=1`（变更 page 本身不清筛选）；
 * - 无关参数（如 `tab`）原样保留；
 * - 序列化顺序稳定：page、q、filter（按 key 字典序），避免同状态不同 URL 污染 query key。
 */
import { useSearchParams } from "react-router";

export const URL_LIST_DEFAULT_PAGE = 1;
export const URL_LIST_PAGE_PARAM = "page";
export const URL_LIST_KEYWORD_PARAM = "q";

export type UrlListFilters = Readonly<Record<string, string | undefined>>;

export interface UrlListStateSchema {
  /** 受控的筛选参数名（如 ["status", "owner"]）。 */
  readonly filterKeys?: readonly string[];
  /** 默认页码，默认 1。 */
  readonly defaultPage?: number;
  /** 默认关键词，默认 ""。 */
  readonly defaultKeyword?: string;
  /** 默认筛选值（不进 URL，URL 省略时生效）。 */
  readonly defaultFilters?: Readonly<Record<string, string | undefined>>;
  readonly pageParam?: string;
  readonly keywordParam?: string;
}

export interface UrlListStateValues {
  readonly page: number;
  readonly keyword: string;
  readonly filters: UrlListFilters;
}

export interface UseUrlListStateResult extends UrlListStateValues {
  /** 关键词或筛选与默认值不同（不含 page）。 */
  readonly hasActiveFilters: boolean;
  readonly setPage: (page: number) => void;
  readonly setKeyword: (keyword: string) => void;
  readonly setFilter: (key: string, value: string | undefined) => void;
  readonly reset: () => void;
}

function normalizePageValue(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isSafeInteger(value) && value >= 1) return value;
  return fallback;
}

function defaultPageOf(schema: UrlListStateSchema): number {
  return normalizePageValue(schema.defaultPage, URL_LIST_DEFAULT_PAGE);
}

function parsePageParam(raw: string | null, fallback: number): number {
  if (raw === null) return fallback;
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return fallback;
  const value = Number(trimmed);
  return Number.isSafeInteger(value) && value >= 1 ? value : fallback;
}

function defaultFiltersOf(schema: UrlListStateSchema): Record<string, string> {
  const result: Record<string, string> = {};
  const defaults = schema.defaultFilters ?? {};
  for (const key of Object.keys(defaults)) {
    const raw = defaults[key];
    if (typeof raw === "string" && raw.trim() !== "") result[key] = raw;
  }
  return result;
}

/** 受控的筛选参数名：schema.filterKeys ∪ defaultFilters 的 key。 */
function managedFilterKeys(schema: UrlListStateSchema): string[] {
  const keys = new Set<string>(schema.filterKeys ?? []);
  for (const key of Object.keys(schema.defaultFilters ?? {})) keys.add(key);
  return Array.from(keys);
}

function paramsOf(schema: UrlListStateSchema) {
  return {
    pageParam: schema.pageParam ?? URL_LIST_PAGE_PARAM,
    keywordParam: schema.keywordParam ?? URL_LIST_KEYWORD_PARAM,
  };
}

/**
 * URL search → 规范状态。
 * - 缺省参数取默认值；显式 `key=`（空值）表示用户清空了带默认值的筛选；
 * - 非法 page（0 / 负数 / 非数字）回退默认页。
 */
export function urlListStateFromSearch(
  search: string,
  schema: UrlListStateSchema = {},
): UrlListStateValues {
  const params = new URLSearchParams(search);
  const { pageParam, keywordParam } = paramsOf(schema);
  const fallbackPage = defaultPageOf(schema);
  const defaultKeyword = schema.defaultKeyword ?? "";
  const defaults = defaultFiltersOf(schema);
  const page = parsePageParam(params.get(pageParam), fallbackPage);

  const rawKeyword = params.get(keywordParam);
  const keyword = rawKeyword === null ? defaultKeyword : rawKeyword;

  const filters: Record<string, string> = {};
  const keys = managedFilterKeys(schema);
  for (const key of keys) {
    const raw = params.get(key);
    const fallback = defaults[key] ?? "";
    const value = raw === null ? fallback : raw;
    if (value !== "") filters[key] = value;
    else if (raw !== null && fallback !== "") filters[key] = "";
  }
  return { page, keyword, filters };
}

/** 计算「筛选/关键词是否偏离默认」——用于 FilterBar 的重置按钮显隐。 */
export function urlListStateHasActiveFilters(
  state: Pick<UrlListStateValues, "keyword" | "filters">,
  schema: UrlListStateSchema = {},
): boolean {
  const defaultKeyword = schema.defaultKeyword ?? "";
  if (state.keyword !== defaultKeyword) return true;
  const defaults = defaultFiltersOf(schema);
  for (const key of managedFilterKeys(schema)) {
    const fallback = defaults[key] ?? "";
    const value = state.filters[key] === undefined ? fallback : state.filters[key];
    if (value !== fallback) return true;
  }
  return false;
}

/**
 * 规范状态 → URLSearchParams。
 * 无关参数按原顺序保留在前；受控参数按 page、q、filter（字典序）追加，默认值省略。
 */
export function buildUrlListSearch(
  baseSearch: string,
  values: Partial<UrlListStateValues>,
  schema: UrlListStateSchema = {},
): URLSearchParams {
  const { pageParam, keywordParam } = paramsOf(schema);
  const fallbackPage = defaultPageOf(schema);
  const defaultKeyword = schema.defaultKeyword ?? "";
  const defaults = defaultFiltersOf(schema);
  const filterKeys = managedFilterKeys(schema);
  const managed = new Set<string>([pageParam, keywordParam, ...filterKeys]);

  const next = new URLSearchParams();
  const base = new URLSearchParams(baseSearch);
  for (const [key, value] of base.entries()) {
    if (!managed.has(key)) next.append(key, value);
  }

  const page = normalizePageValue(values.page, fallbackPage);
  if (page !== fallbackPage) next.set(pageParam, String(page));

  const keyword = values.keyword === undefined ? defaultKeyword : values.keyword;
  if (keyword !== defaultKeyword) next.set(keywordParam, keyword);

  const filters = values.filters ?? {};
  for (const key of [...filterKeys].sort()) {
    const fallback = defaults[key] ?? "";
    const raw = filters[key];
    const value = raw === undefined ? fallback : raw;
    if (value === fallback) continue;
    next.set(key, value);
  }
  return next;
}

export function urlListPageSearch(
  search: string,
  page: number,
  schema: UrlListStateSchema = {},
): URLSearchParams {
  const state = urlListStateFromSearch(search, schema);
  return buildUrlListSearch(search, { ...state, page }, schema);
}

/** 改关键词：重置到默认页（page=1）。 */
export function urlListKeywordSearch(
  search: string,
  keyword: string,
  schema: UrlListStateSchema = {},
): URLSearchParams {
  const state = urlListStateFromSearch(search, schema);
  return buildUrlListSearch(
    search,
    { ...state, keyword, page: defaultPageOf(schema) },
    schema,
  );
}

/** 改单个筛选：重置到默认页（page=1）；value 为空/undefined 表示清空该筛选。 */
export function urlListFilterSearch(
  search: string,
  key: string,
  value: string | undefined,
  schema: UrlListStateSchema = {},
): URLSearchParams {
  const state = urlListStateFromSearch(search, schema);
  const filters = { ...state.filters, [key]: value ?? "" };
  return buildUrlListSearch(
    search,
    { ...state, filters, page: defaultPageOf(schema) },
    schema,
  );
}

/** 重置全部受控状态（回到默认页/默认关键词/默认筛选），保留无关参数。 */
export function resetUrlListSearch(
  search: string,
  schema: UrlListStateSchema = {},
): URLSearchParams {
  return buildUrlListSearch(
    search,
    {
      page: defaultPageOf(schema),
      keyword: schema.defaultKeyword ?? "",
      filters: defaultFiltersOf(schema),
    },
    schema,
  );
}

export function useUrlListState(
  schema: UrlListStateSchema = {},
): UseUrlListStateResult {
  const [searchParams, setSearchParams] = useSearchParams();
  const search = searchParams.toString();
  const state = urlListStateFromSearch(search, schema);
  const defaults = defaultFiltersOf(schema);

  const apply = (next: URLSearchParams) => {
    setSearchParams(next, { replace: true });
  };

  return {
    page: state.page,
    keyword: state.keyword,
    filters: state.filters,
    hasActiveFilters: urlListStateHasActiveFilters(state, schema),
    setPage(page: number) {
      const nextPage = normalizePageValue(page, defaultPageOf(schema));
      if (nextPage === state.page) return;
      apply(urlListPageSearch(search, nextPage, schema));
    },
    setKeyword(keyword: string) {
      if (keyword === state.keyword) return;
      apply(urlListKeywordSearch(search, keyword, schema));
    },
    setFilter(key: string, value: string | undefined) {
      const nextValue = value ?? "";
      const current = state.filters[key] ?? defaults[key] ?? "";
      if (nextValue === current) return;
      apply(urlListFilterSearch(search, key, nextValue, schema));
    },
    reset() {
      apply(resetUrlListSearch(search, schema));
    },
  };
}
