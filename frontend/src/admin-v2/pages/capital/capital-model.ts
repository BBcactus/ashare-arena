/**
 * 本金池页纯逻辑（T2.2，parity #3）：列表筛选 + 发放表单校验/载荷。
 *
 * 校验口径与后端 `AdminGrantCapitalBody` / `AdminGrantCapital` 对齐：
 * - 金额按 `Decimal.quantize(0.01, ROUND_HALF_UP)` 四舍五入到分后必须 > 0（后端 `money()`）；
 * - 备注 `strip()` 后必填，上限 200 字；
 * - 后端 `GET /admin/capital?q=` 只按 `display_name` 筛选，旧页客户端同时匹配
 *   `principal_id`，v2 保持旧页口径（拉全量 + 本地筛选，本金池用户量小）。
 *
 * 不依赖 React / 请求层，SSR 测试可直接断言。
 */
import type { AdminCapitalRow } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatAmount } from "@/lib/format";

export const DEFAULT_GRANT_NOTE = "管理员发放";
export const GRANT_NOTE_MAX_LENGTH = 200;
export const GRANT_FORM_ERROR_SUMMARY = "请先修正表单中的错误";

export interface GrantFormValues {
  readonly amount: string;
  readonly note: string;
}

export interface GrantFieldErrors {
  readonly amount?: string;
  readonly note?: string;
}

export type GrantField = keyof GrantFormValues;

export interface GrantVariables {
  readonly principal_id: AdminCapitalRow["principal_id"];
  readonly amount: number;
  readonly note: string;
}

export const INITIAL_GRANT_FORM: GrantFormValues = {
  amount: "",
  note: DEFAULT_GRANT_NOTE,
};

/** 金额（元）展示：缺值显示「—」，不冒充 0（旧页 `¥{formatAmount}` 口径）。 */
export function formatCapitalAmount(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const formatted = formatAmount(value as number);
  return formatted === "—" ? "—" : `¥${formatted}`;
}

/** 表格主行名称：无显示名时退回 principal id 前 8 位（旧页口径）。 */
export function capitalOwnerName(row: AdminCapitalRow): string {
  return row.display_name.trim() || `#${row.principal_id.slice(0, 8)}`;
}

/** 弹窗/无障碍用的完整名称：无显示名时退回完整 principal id。 */
export function capitalOwnerFullName(row: AdminCapitalRow): string {
  return row.display_name.trim() || `#${row.principal_id}`;
}

/** 关键字过滤：display_name 与 principal_id 均不区分大小写匹配（旧页口径）。 */
export function filterCapitalRows(
  rows: readonly AdminCapitalRow[],
  keyword: string,
): AdminCapitalRow[] {
  const key = keyword.trim().toLowerCase();
  if (!key) return [...rows];
  return rows.filter((row) =>
    [row.display_name, row.principal_id].some((value) =>
      (value ?? "").toLowerCase().includes(key),
    ),
  );
}

/** 空态文案：区分真正没有本金池用户与筛选排空。 */
export function capitalEmptyMessage(keyword: string): string {
  const key = keyword.trim();
  return key ? `没有匹配「${key}」的本金池用户` : "暂无本金池用户";
}

/** 刷新失败但保留旧数据时的文案。 */
export function capitalRefreshFailureMessage(cause: unknown): string {
  return `刷新失败，下面仍是上次的结果：${adminErrorMessage(cause)}`;
}

export type GrantAmountCheck =
  | { readonly ok: true; readonly amount: number }
  | { readonly ok: false; readonly message: string };

/**
 * 把十进制字符串按「分」四舍五入（ROUND_HALF_UP，正数即四舍五入）后转为元。
 * 用十进制字符串解析而非 `Number * 100`，避免 `100.005` 这类边界被二进制浮点带偏。
 */
function quantizeToCents(text: string): number | null {
  const match =
    /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/.exec(text);
  if (!match) return null;
  const sign = match[1] === "-" ? -1n : 1n;
  const intPart = match[2] ?? "";
  const fracPart = match[3] ?? match[4] ?? "";
  const exponent = match[5] ? Number(match[5]) : 0;
  if (!Number.isSafeInteger(exponent) || Math.abs(exponent) > 1000) return null;
  const digitsText = `${intPart}${fracPart}`.replace(/^0+(?=\d)/, "");
  const digits = BigInt(digitsText || "0");
  const shift = 2 + exponent - fracPart.length;
  let centsAbs: bigint;
  if (shift >= 0) {
    centsAbs = digits * 10n ** BigInt(shift);
  } else {
    const divisor = 10n ** BigInt(-shift);
    const quotient = digits / divisor;
    const remainder = digits % divisor;
    centsAbs = remainder * 2n >= divisor ? quotient + 1n : quotient;
  }
  const amount = Number(sign * centsAbs) / 100;
  return Number.isFinite(amount) ? amount : null;
}

/** 金额校验 + 量化后的提交值（与后端 `_amount()` 同口径）。 */
export function checkGrantAmount(raw: string): GrantAmountCheck {
  const text = raw.trim();
  if (!text) return { ok: false, message: "请输入发放金额" };
  const amount = quantizeToCents(text);
  if (amount === null) return { ok: false, message: "金额格式不合法" };
  if (amount <= 0) return { ok: false, message: "金额必须大于 0" };
  return { ok: true, amount };
}

export function validateGrantAmount(raw: string): string | undefined {
  const check = checkGrantAmount(raw);
  return check.ok ? undefined : check.message;
}

export function validateGrantNote(raw: string): string | undefined {
  const note = raw.trim();
  if (!note) return "充值备注必填";
  if (Array.from(note).length > GRANT_NOTE_MAX_LENGTH) {
    return `备注最多 ${GRANT_NOTE_MAX_LENGTH} 个字符`;
  }
  return undefined;
}

export function validateGrantForm(values: GrantFormValues): GrantFieldErrors {
  const errors: { amount?: string; note?: string } = {};
  const amountError = validateGrantAmount(values.amount);
  const noteError = validateGrantNote(values.note);
  if (amountError) errors.amount = amountError;
  if (noteError) errors.note = noteError;
  return errors;
}

/** 单字段失焦校验（设计文档 §5.3：失焦 + 提交时校验）。 */
export function validateGrantField(
  field: GrantField,
  values: GrantFormValues,
): string | undefined {
  return field === "amount"
    ? validateGrantAmount(values.amount)
    : validateGrantNote(values.note);
}

export function hasGrantFieldErrors(errors: GrantFieldErrors): boolean {
  return Boolean(errors.amount || errors.note);
}

/** 轻量弹窗底部只放一份汇总错误，字段级错误留在字段下方。 */
export function grantFormErrorSummary(errors: GrantFieldErrors): string | null {
  return hasGrantFieldErrors(errors) ? GRANT_FORM_ERROR_SUMMARY : null;
}

export function grantFormIsDirty(values: GrantFormValues): boolean {
  return values.amount !== "" || values.note !== DEFAULT_GRANT_NOTE;
}

/** 校验通过后生成发放载荷；字段不合法时返回 null（不提交）。 */
export function toGrantVariables(
  row: AdminCapitalRow,
  values: GrantFormValues,
): GrantVariables | null {
  const amount = checkGrantAmount(values.amount);
  const noteError = validateGrantNote(values.note);
  if (!amount.ok || noteError) return null;
  return {
    principal_id: row.principal_id,
    amount: amount.amount,
    note: values.note.trim(),
  };
}

/** 成功 toast（旧页原文）：用后端返回的 available_capital 展示发放后可用。 */
export function grantSuccessToast(availableCapital: number): string {
  return `已发放，可用本金 ${formatCapitalAmount(availableCapital)}`;
}
