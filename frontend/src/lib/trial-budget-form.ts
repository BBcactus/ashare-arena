/**
 * 策略试验预算表单/改单的纯逻辑（docs/trial-budget.md）。
 *
 * 创建与调整共用一套字段；改单只提交发生变化的字段，清空可选上限/期限走
 * `clear_fields`，并要求至少保留一条限制（与后端校验一致）。
 */
import type {
  TrialBudget,
  TrialBudgetCreateInput,
  TrialBudgetUpdateInput,
} from "@/lib/trial-budget-types";

/** 空串→null；非法数字→undefined（提交前拦截）。 */
export function parseNumberField(raw: string): number | null | undefined {
  const text = raw.trim();
  if (!text) return null;
  const value = Number(text);
  return Number.isFinite(value) ? value : undefined;
}

export interface TrialBudgetFormState {
  account_id: string;
  playbook_key: string;
  name: string;
  playbook_version: string;
  max_loss_per_trade: string;
  max_daily_loss: string;
  max_cumulative_loss: string;
  max_drawdown_pct: string;
  max_position_pct: string;
  max_trades_total: string;
  max_trades_per_day: string;
  deadline_at: string;
  idempotency_key: string;
  reason: string;
}

export const EMPTY_TRIAL_BUDGET_FORM: TrialBudgetFormState = {
  account_id: "",
  playbook_key: "",
  name: "",
  playbook_version: "",
  max_loss_per_trade: "",
  max_daily_loss: "",
  max_cumulative_loss: "",
  max_drawdown_pct: "",
  max_position_pct: "",
  max_trades_total: "",
  max_trades_per_day: "",
  deadline_at: "",
  idempotency_key: "",
  reason: "",
};

export const RATIO_FIELDS = new Set(["max_drawdown_pct", "max_position_pct"]);

export const CLEARABLE_LIMIT_FIELDS = [
  "max_loss_per_trade",
  "max_daily_loss",
  "max_cumulative_loss",
  "max_drawdown_pct",
  "max_position_pct",
  "max_trades_total",
  "max_trades_per_day",
  "deadline_at",
] as const;

/** ISO 时刻 → `datetime-local` 输入值（本地墙上时间）；null/非法返回空串。 */
export function toDatetimeLocal(iso: string | null): string {
  if (!iso) return "";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(
    parsed.getDate()
  )}T${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`;
}

/** 百分比输入按百分点填（如 15 = 15%），提交给后端转成 0–1 比率。 */
export function ratioFromPercent(raw: string): number | null | undefined {
  const value = parseNumberField(raw);
  if (value == null || value === undefined) return value;
  return value / 100;
}

export function buildCreateInput(
  form: TrialBudgetFormState
): TrialBudgetCreateInput | string {
  if (!form.account_id) return "请选择账户";
  if (!form.playbook_key.trim()) return "请选择打法";
  if (!form.name.trim()) return "请填写名称";
  const numericKeys = [
    "max_loss_per_trade",
    "max_daily_loss",
    "max_cumulative_loss",
    "max_drawdown_pct",
    "max_position_pct",
    "max_trades_total",
    "max_trades_per_day",
  ] as const;
  const numbers: Partial<Record<(typeof numericKeys)[number], number | null>> =
    {};
  for (const key of numericKeys) {
    const parsed = RATIO_FIELDS.has(key)
      ? ratioFromPercent(form[key])
      : parseNumberField(form[key]);
    if (parsed === undefined) return `数字格式不正确：${key}`;
    numbers[key] = parsed;
  }
  let deadlineAt: string | null = null;
  if (form.deadline_at.trim()) {
    const deadline = new Date(form.deadline_at);
    if (Number.isNaN(deadline.getTime())) return "试验期限格式不正确";
    deadlineAt = deadline.toISOString();
  }
  if (Object.values(numbers).every((value) => value == null) && !deadlineAt) {
    return "至少填写一条试验上限（金额/回撤/仓位/次数/期限之一）";
  }
  const version = parseNumberField(form.playbook_version);
  if (version === undefined) return "打法版本需为整数";
  return {
    account_id: form.account_id,
    playbook_key: form.playbook_key,
    name: form.name.trim(),
    playbook_version: version,
    max_loss_per_trade: numbers.max_loss_per_trade ?? null,
    max_daily_loss: numbers.max_daily_loss ?? null,
    max_cumulative_loss: numbers.max_cumulative_loss ?? null,
    max_drawdown_pct: numbers.max_drawdown_pct ?? null,
    max_position_pct: numbers.max_position_pct ?? null,
    max_trades_total: numbers.max_trades_total ?? null,
    max_trades_per_day: numbers.max_trades_per_day ?? null,
    deadline_at: deadlineAt,
    idempotency_key: form.idempotency_key.trim() || null,
  };
}

function displayFieldValue(budget: TrialBudget, key: string): string {
  const values = budget as unknown as Record<string, unknown>;
  if (key === "deadline_at") return toDatetimeLocal(budget.deadline_at);
  if (key === "max_drawdown_pct" || key === "max_position_pct") {
    const value = values[key];
    return value == null ? "" : String(Number(value) * 100);
  }
  const value = values[key];
  return value == null ? "" : String(value);
}

/** 调整表单的初值：与预算当前值一致（未改字段不提交）。 */
export function trialBudgetFormFromBudget(
  budget: TrialBudget
): TrialBudgetFormState {
  return {
    ...EMPTY_TRIAL_BUDGET_FORM,
    account_id: budget.account_id,
    playbook_key: budget.playbook_key,
    name: budget.name,
    playbook_version:
      budget.playbook_version == null ? "" : String(budget.playbook_version),
    max_loss_per_trade:
      budget.max_loss_per_trade == null
        ? ""
        : String(budget.max_loss_per_trade),
    max_daily_loss:
      budget.max_daily_loss == null ? "" : String(budget.max_daily_loss),
    max_cumulative_loss:
      budget.max_cumulative_loss == null
        ? ""
        : String(budget.max_cumulative_loss),
    max_drawdown_pct:
      budget.max_drawdown_pct == null
        ? ""
        : String(budget.max_drawdown_pct * 100),
    max_position_pct:
      budget.max_position_pct == null
        ? ""
        : String(budget.max_position_pct * 100),
    max_trades_total:
      budget.max_trades_total == null ? "" : String(budget.max_trades_total),
    max_trades_per_day:
      budget.max_trades_per_day == null
        ? ""
        : String(budget.max_trades_per_day),
    deadline_at: toDatetimeLocal(budget.deadline_at),
  };
}

/** 改单：只提交发生变化的字段；清空上限走 clear_fields（后端校验至少留一条上限）。 */
export function buildUpdateInput(
  form: TrialBudgetFormState,
  budget: TrialBudget
): TrialBudgetUpdateInput | string {
  const input: TrialBudgetUpdateInput = {};
  const clearFields: string[] = [];
  if (form.name.trim() && form.name.trim() !== budget.name) {
    input.name = form.name.trim();
  }
  const initialVersion =
    budget.playbook_version == null ? "" : String(budget.playbook_version);
  if (form.playbook_version.trim() !== initialVersion) {
    if (!form.playbook_version.trim()) {
      return "打法版本不能清空，需为整数";
    }
    const version = parseNumberField(form.playbook_version);
    if (version == null || version === undefined) return "打法版本需为整数";
    input.playbook_version = version;
  }
  for (const key of CLEARABLE_LIMIT_FIELDS) {
    const current = form[key].trim();
    const initial = displayFieldValue(budget, key);
    if (key === "deadline_at") {
      if (current === initial) continue;
      if (!current) {
        clearFields.push(key);
        continue;
      }
      const parsed = new Date(current);
      if (Number.isNaN(parsed.getTime())) return "试验期限格式不正确";
      input.deadline_at = parsed.toISOString();
      continue;
    }
    if (current === initial) continue;
    if (!current) {
      clearFields.push(key);
      continue;
    }
    const parsed = RATIO_FIELDS.has(key)
      ? ratioFromPercent(current)
      : parseNumberField(current);
    if (parsed === undefined) return `数字格式不正确：${key}`;
    if (parsed == null) {
      clearFields.push(key);
      continue;
    }
    input[key] = parsed;
  }
  if (clearFields.length > 0) input.clear_fields = clearFields;
  const mutable = input as unknown as Record<string, unknown>;
  const remainingLimits = CLEARABLE_LIMIT_FIELDS.filter((key) => {
    if (key === "deadline_at") {
      return (
        !clearFields.includes("deadline_at") &&
        (mutable.deadline_at !== undefined || budget.deadline_at != null)
      );
    }
    return (
      !clearFields.includes(key) &&
      (mutable[key] !== undefined ||
        (budget as unknown as Record<string, unknown>)[key] != null)
    );
  });
  if (remainingLimits.length === 0) {
    return "至少保留一条试验上限（金额/回撤/仓位/次数/期限之一）";
  }
  const hasChange =
    input.name !== undefined ||
    input.playbook_version !== undefined ||
    mutable.deadline_at !== undefined ||
    clearFields.length > 0 ||
    CLEARABLE_LIMIT_FIELDS.some(
      (key) => key !== "deadline_at" && mutable[key] !== undefined
    );
  if (!hasChange) return "未修改任何字段";
  input.reason = form.reason.trim() || null;
  return input;
}
