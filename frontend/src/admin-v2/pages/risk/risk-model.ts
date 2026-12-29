/**
 * 风控与运维页的纯模型：字段定义、脏值判定、配置载荷、状态文案与弹窗错误。
 *
 * 与旧 `AdminRiskPage.tsx` 保持同一口径（新建角色默认配额、熔断种类/状态、自检摘要），
 * 但把可测逻辑从组件里拿出来，SSR 测试可直接断言这些纯函数。
 */
import type {
  AdminConfigEntry,
  AdminRiskBreaker,
  AdminRiskChecksReport,
  AdminSelfCheckStatus,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import type { StatusTone } from "../../ui/status-badge";

export type BreakerFilter = "active" | "cleared" | "all";

export const BREAKER_FILTERS: ReadonlyArray<{ readonly value: BreakerFilter; readonly label: string }> = [
  { value: "active", label: "生效中" },
  { value: "cleared", label: "已解除" },
  { value: "all", label: "全部" },
];

export const BREAKER_DEFAULT_FILTER: BreakerFilter = "active";

export const KILL_SWITCH_POLL_MS = 15_000;
export const RISK_CONFIG_GROUP = "risk";
export const REASON_MAX_LENGTH = 200;
export const NOTE_MAX_LENGTH = 200;

export interface QuotaField {
  readonly key: string;
  readonly label: string;
  readonly ratio: boolean;
  readonly fallback: number;
  readonly hint: string;
}

/**
 * 新建角色的「初始配额」（配置中心 `risk.default.*`，scope global）。
 * 兜底值必须与 `backend/app/strategy/domain/models.py` 的 DEFAULT_MANDATE 一致。
 */
export const QUOTA_FIELDS: readonly QuotaField[] = [
  {
    key: "risk.default.max_position_pct",
    label: "单票上限",
    ratio: true,
    fallback: 20,
    hint: "占总资产 %",
  },
  {
    key: "risk.default.max_gross_pct",
    label: "总仓上限",
    ratio: true,
    fallback: 60,
    hint: "占总资产 %",
  },
  {
    key: "risk.default.max_daily_loss_pct",
    label: "日亏上限",
    ratio: true,
    fallback: 3,
    hint: "当日亏损 %",
  },
  {
    key: "risk.default.max_trades_per_day",
    label: "每日笔数",
    ratio: false,
    fallback: 8,
    hint: "笔/日",
  },
];

const KIND_LABEL: Record<string, string> = {
  daily_loss: "日亏损熔断",
  anomaly_pause: "异常暂停",
};

export function breakerKindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind;
}

/** 比例值（0.2）→ 页面百分数输入串（"20"）；无法解析返回空串。 */
export function ratioToPercent(value: unknown): string {
  const number = Number(value);
  return Number.isFinite(number) ? String(+(number * 100).toFixed(2)) : "";
}

export function findQuotaEntry(
  entries: readonly AdminConfigEntry[],
  key: string,
): AdminConfigEntry | undefined {
  return entries.find((item) => item.key === key);
}

/** 已存配置值；缺失或非数字返回 undefined（视为未配置，按默认占位）。 */
export function quotaStoredNumber(_field: QuotaField, entry: AdminConfigEntry | undefined): number | undefined {
  if (!entry) return undefined;
  const value = entry.value;
  if (value === null || value === undefined || value === "") return undefined;
  const number = Number(value);
  return Number.isFinite(number) ? number : undefined;
}

/** 输入框回显：本地编辑优先，其次已存配置（比例转百分数），否则空串（走 placeholder 显示默认值）。 */
export function quotaInputValue(
  field: QuotaField,
  entry: AdminConfigEntry | undefined,
  edits: Readonly<Record<string, string>>,
): string {
  if (Object.prototype.hasOwnProperty.call(edits, field.key)) return edits[field.key] ?? "";
  const stored = quotaStoredNumber(field, entry);
  if (stored === undefined) return "";
  return field.ratio ? ratioToPercent(stored) : String(stored);
}

/** 默认值展示文案（如 `20%` / `8`）。 */
export function quotaDefaultLabel(field: QuotaField): string {
  return `${field.fallback}${field.ratio ? "%" : ""}`;
}

/** 当前已存配置展示文案；未配置返回「未设置（按默认）」。 */
export function quotaCurrentLabel(field: QuotaField, entry: AdminConfigEntry | undefined): string {
  const stored = quotaStoredNumber(field, entry);
  if (stored === undefined) return "未设置（按默认）";
  return field.ratio ? `${ratioToPercent(stored)}%` : String(stored);
}

/** 字段提示：原口径 + 默认值 / 当前值（设计文档 §5.4）。 */
export function quotaFieldHint(field: QuotaField, entry: AdminConfigEntry | undefined): string {
  return `${field.hint} · 默认 ${quotaDefaultLabel(field)} · 当前 ${quotaCurrentLabel(field, entry)}`;
}

/**
 * 是否与当前生效配置有差异（dirty）。
 * - 未编辑 / 空串（空串视为恢复默认视图，删除本地编辑）→ 不算改动；
 * - 非数字输入算改动（保存时才暴露「不是合法数字」，与旧页一致）；
 * - 数字与当前生效值（已存值，缺省用 fallback）相同 → 不算改动，避免无意义保存。
 */
export function isQuotaFieldDirty(
  field: QuotaField,
  edit: string | undefined,
  entry: AdminConfigEntry | undefined,
): boolean {
  if (edit === undefined) return false;
  const raw = edit.trim();
  if (raw === "") return false;
  const number = Number(raw);
  if (!Number.isFinite(number)) return true;
  const stored = quotaStoredNumber(field, entry);
  const fallbackValue = field.ratio ? field.fallback / 100 : field.fallback;
  const current = stored ?? fallbackValue;
  const next = field.ratio ? number / 100 : number;
  return Math.abs(next - current) > 1e-9;
}

export function dirtyQuotaFields(
  entries: readonly AdminConfigEntry[],
  edits: Readonly<Record<string, string>>,
): QuotaField[] {
  return QUOTA_FIELDS.filter((field) =>
    isQuotaFieldDirty(field, edits[field.key], findQuotaEntry(entries, field.key)),
  );
}

export interface QuotaUpdatePayload {
  readonly value: number;
  readonly value_type: "float" | "int";
  readonly old_value: unknown;
  readonly scope: "global";
}

/** 解析并生成 `updateAdminConfig` 载荷；空串/非数字抛旧页同款错误。 */
export function buildQuotaUpdatePayload(
  field: QuotaField,
  raw: string,
  entry: AdminConfigEntry | undefined,
): QuotaUpdatePayload {
  const trimmed = raw.trim();
  const number = Number(trimmed);
  if (trimmed === "" || !Number.isFinite(number)) {
    throw new Error(`${field.label} 不是合法数字`);
  }
  return {
    value: field.ratio ? number / 100 : number,
    value_type: field.ratio ? "float" : "int",
    old_value: entry ? entry.value : null,
    scope: "global",
  };
}

/** 本地配额编辑 reducer：清空输入 = 撤销该键编辑，回到已存值 / 默认占位视图。 */
export function applyQuotaEdit(
  current: Readonly<Record<string, string>>,
  key: string,
  raw: string,
): Readonly<Record<string, string>> {
  if (raw.trim() === "") {
    if (!Object.prototype.hasOwnProperty.call(current, key)) return current;
    const next = { ...current };
    delete next[key];
    return next;
  }
  return { ...current, [key]: raw };
}

/** 弹窗（紧急停止确认 / 解除熔断）打开期间暂停 15s 轮询（设计文档 §5.2）。 */
export function riskPollingPaused(killSwitchDialogOpen: boolean, clearingBreaker: boolean): boolean {
  return killSwitchDialogOpen || clearingBreaker;
}

/**
 * 逐项保存已改动的配额（与旧页同序、逐项 await）。
 * 任一项解析失败直接抛错，之前已提交的项保留（与旧页逐项请求一致）；
 * `update` 由调用方注入（页面传 `updateAdminConfig`），便于纯测试断言载荷与次数。
 */
export async function saveDirtyQuotaFields(
  dirtyFields: readonly QuotaField[],
  entries: readonly AdminConfigEntry[],
  edits: Readonly<Record<string, string>>,
  update: (key: string, payload: QuotaUpdatePayload) => Promise<unknown>,
): Promise<number> {
  let count = 0;
  for (const field of dirtyFields) {
    const entry = findQuotaEntry(entries, field.key);
    const payload = buildQuotaUpdatePayload(field, edits[field.key] ?? "", entry);
    await update(field.key, payload);
    count += 1;
  }
  return count;
}

export function quotaDirtyCount(
  entries: readonly AdminConfigEntry[],
  edits: Readonly<Record<string, string>>,
): number {
  return dirtyQuotaFields(entries, edits).length;
}

export function quotaSaveDisabled(dirtyCount: number, isSaving: boolean): boolean {
  return dirtyCount === 0 || isSaving;
}

export function breakerClock(breaker: AdminRiskBreaker): string | null {
  return breaker.cleared_at ?? breaker.triggered_at ?? null;
}

export function breakerStateLabel(breaker: AdminRiskBreaker): string {
  if (breaker.active) return "生效";
  return breaker.status === "cleared" ? "已解除" : "过期";
}

export function breakerStateTone(breaker: AdminRiskBreaker): StatusTone {
  if (breaker.active) return "danger";
  return breaker.status === "cleared" ? "success" : "neutral";
}

export function breakerAccountSub(breaker: AdminRiskBreaker): string {
  const owner = breaker.agent_id
    ? `agent ${breaker.agent_id}`
    : `principal ${breaker.principal_id ?? "-"}`;
  return `${owner} · ${(breaker.day ?? "").slice(5)}`;
}

export function breakerReasonNote(breaker: AdminRiskBreaker): string {
  return `${breaker.note || "-"}${breaker.cleared_by ? ` · 解除：${breaker.cleared_by}` : ""}`;
}

export function breakerClearImpact(breaker: AdminRiskBreaker): string {
  return `#${breaker.account_id} ${breakerKindLabel(breaker.kind)}（${breaker.day}）解除后当日可再买入；卖出一直未被拦。`;
}

export function activeBreakerCount(breakers: readonly AdminRiskBreaker[]): number {
  return breakers.filter((item) => item.active).length;
}

export function checkTone(status: AdminSelfCheckStatus): StatusTone {
  if (status === "ok") return "success";
  if (status === "warn") return "warning";
  return "danger";
}

export function checkSummary(report: AdminRiskChecksReport): string {
  if (report.status === "ok") return "全部正常";
  const count = report.checks.filter((check) => check.status === report.status).length;
  return `${count} 项${report.status === "warn" ? "告警" : "失败"}`;
}

export function formatMetric(value: unknown): string {
  if (value === null || value === undefined) return "-";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export interface KillSwitchSnapshot {
  readonly enabled: boolean;
  readonly by?: string | null;
  readonly since?: string | null;
  readonly reason?: string | null;
}

export function killSwitchSummary(
  killSwitch: KillSwitchSnapshot | null | undefined,
  formatTime: (iso: string | null | undefined) => string,
): string {
  if (!killSwitch) return "—";
  if (!killSwitch.enabled) return "命中后所有新委托被拒，撤单照常";
  return [killSwitch.by, formatTime(killSwitch.since), killSwitch.reason].filter(Boolean).join(" · ") || "—";
}

export function killSwitchBadgeText(
  killSwitch: { enabled: boolean } | null | undefined,
  isLoading: boolean,
): string {
  if (isLoading) return "…";
  if (!killSwitch) return "—";
  return killSwitch.enabled ? "已置位" : "未置位";
}

export function killSwitchDialogError(isError: boolean, error: unknown): string | null {
  return isError ? `操作失败：${adminErrorMessage(error)}` : null;
}

export function clearBreakerDialogError(isError: boolean, error: unknown): string | null {
  return isError ? `解除失败：${adminErrorMessage(error)}` : null;
}

export function selfCheckErrorMessage(error: unknown): string {
  return `自检失败：${adminErrorMessage(error)}`;
}

export function quotaSaveErrorMessage(error: unknown): string {
  return `保存失败：${adminErrorMessage(error)}`;
}

export function killSwitchSuccessToast(enabled: boolean): string {
  return enabled
    ? "已置位全局熔断：所有新委托会被拒绝，撤单照常"
    : "已解除全局熔断：新委托恢复；已熔断的角色仍需单独解除";
}

export function clearBreakerSuccessToast(id: number): string {
  return `已解除熔断 #${id}：该角色当日可以再买入`;
}

export function selfCheckSuccessToast(report: AdminRiskChecksReport): string {
  return `自检完成：${checkSummary(report)}`;
}

export function quotaSaveSuccessToast(count: number): string {
  return `已保存 ${count} 项默认限额，新建角色时按新值生效`;
}
