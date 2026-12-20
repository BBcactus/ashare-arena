import type {
  AdminDatasourceItem,
  AdminDatasourceList,
  DatasourceAtLimit,
  DatasourceParam,
  DatasourceParamLimit,
} from "@/lib/admin-api";
import { formatBeijingTime } from "@/lib/time";
import type { StatusTone } from "../../ui/status-badge";

/**
 * 数据接口页的纯展示/草稿逻辑（T1.6）。
 *
 * 行为与原 `/admin/datasources` 对齐：数字不冒充 0、缺值显示「—」、降级链按源固定顺序；
 * 编辑草稿只允许提交 `editable` 内的参数，`old` 取管理员看到的 `stored`（未覆盖为 null）做乐观锁。
 */

export const SOURCE_TONE: Record<string, string> = {
  eastmoney: "东财",
  tencent: "腾讯",
  sina: "新浪",
  ths: "同花顺",
  cls: "财联社",
  wscn: "见闻",
};

export const PARAM_LABELS: Record<DatasourceParam, string> = {
  enabled: "启用",
  interval_seconds: "间隔（秒）",
  at: "时点",
  timeout_ms: "超时（毫秒）",
  max_retries: "重试次数",
  degradation: "降级链",
};

export const HEALTH_LABEL: Record<string, string> = {
  ok: "成功",
  error: "失败",
  running: "运行中",
  never: "未运行",
  on_demand: "按需调用",
  unavailable: "未知",
};

const HEALTH_TONE_MAP: Record<string, StatusTone> = {
  ok: "success",
  error: "danger",
  running: "running",
  never: "neutral",
  on_demand: "neutral",
  unavailable: "neutral",
};

export function healthLabel(state: string): string {
  return HEALTH_LABEL[state] ?? (state || HEALTH_LABEL.unavailable);
}

export function healthTone(state: string): StatusTone {
  return HEALTH_TONE_MAP[state] ?? "neutral";
}

export function sourceName(code: string): string {
  return SOURCE_TONE[code] ?? code;
}

export function formatSeconds(value: unknown): string {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds <= 0) return "—";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Number((seconds / 60).toFixed(seconds % 60 ? 1 : 0))}min`;
  return `${Number((seconds / 3600).toFixed(1))}h`;
}

/** 毫秒展示：null / undefined / 非数一律「—」，别把 undefined 算成 NaNms。 */
export function formatMilliseconds(value: unknown): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return `${Math.round(value)}ms`;
}

/** 计数值展示：非数一律「—」。 */
export function formatCount(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const count = Number(value);
  return Number.isFinite(count) ? String(count) : "—";
}

/** ISO 时间戳 → 北京时间 `YYYY-MM-DD HH:MM:SS`。 */
export function formatStamp(iso: string | null | undefined): string {
  return formatBeijingTime(iso, { date: true, seconds: true });
}

export function formatParamValue(param: string, value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (param === "degradation") {
    const chain = Array.isArray(value) ? value : [];
    return chain.length === 0
      ? "—"
      : chain.map((code) => sourceName(String(code))).join("→");
  }
  if (typeof value === "boolean") return value ? "开" : "关";
  if (param === "interval_seconds") return formatSeconds(value);
  if (param === "timeout_ms") return formatMilliseconds(value);
  if (param === "max_retries") return formatCount(value);
  return String(value);
}

export function paramKeys(item: AdminDatasourceItem): string[] {
  return Array.from(
    new Set([...Object.keys(item.defaults), ...Object.keys(item.effective)]),
  );
}

export function chainText(item: AdminDatasourceItem): string {
  const chain = (item.effective.degradation ?? []) as string[];
  if (chain.length === 0) return item.note ?? "无备用源";
  return [item.source, ...chain].map((code) => sourceName(code)).join("→");
}

export function formatResult(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

export interface DatasourceDraft {
  enabled: boolean;
  interval_seconds: number;
  at: string;
  timeout_ms: number;
  max_retries: number;
  degradation: string[];
}

export function draftOf(item: AdminDatasourceItem): DatasourceDraft {
  return {
    enabled: Boolean(item.effective.enabled),
    interval_seconds: Number(item.effective.interval_seconds ?? 0),
    at: String(item.effective.at ?? ""),
    timeout_ms: Number(item.effective.timeout_ms ?? 0),
    max_retries: Number(item.effective.max_retries ?? 0),
    degradation: [...((item.effective.degradation ?? []) as string[])],
  };
}

export interface DatasourceDraftChange {
  readonly param: DatasourceParam;
  readonly from: unknown;
  readonly to: unknown;
}

/**
 * 草稿 → 提交参数与 diff。只比较 `editable` 里的字段；`old` 取 `stored[param] ?? null`。
 */
export function buildDatasourcePayload(
  item: AdminDatasourceItem,
  draft: DatasourceDraft,
): {
  readonly params: Record<string, unknown>;
  readonly old: Record<string, unknown>;
  readonly changes: DatasourceDraftChange[];
} {
  const params: Record<string, unknown> = {};
  const old: Record<string, unknown> = {};
  const changes: DatasourceDraftChange[] = [];
  for (const param of item.editable ?? []) {
    const next = draft[param as keyof DatasourceDraft];
    const prev = item.effective[param];
    if (JSON.stringify(next) === JSON.stringify(prev)) continue;
    params[param] = next;
    old[param] = item.stored[param] ?? null;
    changes.push({ param, from: prev, to: next });
  }
  return { params, old, changes };
}

/** 固定顺序的降级链：勾选只决定在不在链上，顺序永远跟 `options` 走。 */
export function toggleDegradationOption(
  selected: readonly string[],
  code: string,
  options: readonly string[],
): string[] {
  const next = selected.includes(code)
    ? selected.filter((entry) => entry !== code)
    : [...selected, code];
  return options.filter((option) => next.includes(option));
}

export interface DatasourceDraftErrors {
  readonly interval_seconds: string | null;
  readonly timeout_ms: string | null;
  readonly at: string | null;
  readonly any: boolean;
}

export function validateDatasourceDraft(
  item: AdminDatasourceItem,
  draft: DatasourceDraft,
): DatasourceDraftErrors {
  const intervalLimit: DatasourceParamLimit | undefined = item.limits?.interval_seconds;
  const intervalInvalid =
    intervalLimit?.min !== undefined && draft.interval_seconds < intervalLimit.min;
  const intervalError = intervalInvalid
    ? intervalLimit?.reason ?? "间隔低于数据源限流下限"
    : null;

  const timeoutLimit: DatasourceParamLimit | undefined = item.limits?.timeout_ms;
  const timeoutInvalid =
    (timeoutLimit?.min !== undefined && draft.timeout_ms < timeoutLimit.min) ||
    (timeoutLimit?.max !== undefined && draft.timeout_ms > timeoutLimit.max);
  const timeoutError = timeoutInvalid
    ? `超时需在 ${timeoutLimit?.min ?? "—"}–${timeoutLimit?.max ?? "—"} 毫秒之间`
    : null;

  const atLimit: DatasourceAtLimit | undefined = item.limits?.at;
  const atEditable = (item.editable ?? []).includes("at");
  const atInvalid =
    atEditable &&
    (!draft.at ||
      (atLimit?.min !== undefined && draft.at < atLimit.min) ||
      (atLimit?.max !== undefined && draft.at > atLimit.max));
  const atError = atInvalid
    ? draft.at
      ? `时点需在 ${atLimit?.min ?? "—"}–${atLimit?.max ?? "当日收盘后"} 之间`
      : "请选择时点"
    : null;

  return {
    interval_seconds: intervalError,
    timeout_ms: timeoutError,
    at: atError,
    any: intervalInvalid || timeoutInvalid || atInvalid,
  };
}

export function atPointText(item: AdminDatasourceItem): string {
  const base = item.weekly
    ? `每周 ${item.at ?? ""}`.trim()
    : (item.at ?? item.schedule_label);
  const limit = item.limits?.at;
  if (!limit?.min) return base;
  const tail =
    limit.min +
    (limit.max ? `，不晚于 ${limit.max}` : "，可往后调");
  return `${base}（不早于 ${tail}）`;
}

export function endpointCounts(
  items: readonly AdminDatasourceItem[],
): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const item of items) {
    counts[item.source] = (counts[item.source] ?? 0) + 1;
  }
  return counts;
}

export function sourceOptions(
  list: AdminDatasourceList | undefined,
): { id: string; label: string }[] {
  if (list?.sources?.length) return list.sources;
  const seen = new Map<string, string>();
  for (const item of list?.items ?? []) {
    if (!seen.has(item.source)) seen.set(item.source, item.source_label || item.source);
  }
  return Array.from(seen, ([id, label]) => ({ id, label }));
}
