/**
 * 运行预算（`wake_policy.budget`）的草稿 ↔ 提交口径。
 *
 * 纯函数放这里而不是塞在组件里：这是「只发改过的键」「空 = 回落默认」这套语义的
 * 唯一实现，组件只管渲染与调 mutation。口径见
 * `backend/app/shared/events/application/subscription.py::update_budget`。
 */
import type { SubscriptionBudgetInput } from "@/lib/user-queries";

export type { SubscriptionBudgetInput };

/** 静默时段是「北京时间的整点」，与后端 `quiet_hours` 的 0–23 同一口径。 */
export const QUIET_HOUR_MIN = 0;
export const QUIET_HOUR_MAX = 23;

/** 后端 `SubscriptionBudget` 里本页会用到的几个键（其余键原样留着，不由页面编辑）。 */
export interface BudgetSource {
  max_wakes_per_day?: number;
  max_tokens_per_day?: number;
  quiet_hours?: [number, number];
  coalesce_ms?: number;
}

/** 输入框全用字符串：中间态（空、`12.`、字母）必须能存住，不靠 number 来回转换。 */
export interface BudgetDraft {
  wakes: string;
  tokens: string;
  quietStart: string;
  quietEnd: string;
  coalesceMs: string;
}

/**
 * 回显：唤醒上限没配时放**实际生效值**（`effective_max_wakes_per_day`），
 * 空框分不清「没配」和「没生效」；其余三项没配就留空，由 placeholder 说明回落默认。
 */
export function toBudgetDraft(budget: BudgetSource, effectiveWakes: number): BudgetDraft {
  const quiet = budget.quiet_hours;
  return {
    wakes: String(budget.max_wakes_per_day ?? effectiveWakes),
    tokens: budget.max_tokens_per_day == null ? "" : String(budget.max_tokens_per_day),
    quietStart: quiet ? String(quiet[0]) : "",
    quietEnd: quiet ? String(quiet[1]) : "",
    coalesceMs: budget.coalesce_ms == null ? "" : String(budget.coalesce_ms),
  };
}

function positiveInt(value: string): number | null {
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
}

function nonNegativeInt(value: string): number | null {
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed >= 0 ? parsed : null;
}

function quietHour(value: string): number | null {
  if (value.trim() === "") return null;
  const parsed = Number(value);
  return Number.isInteger(parsed) && parsed >= QUIET_HOUR_MIN && parsed <= QUIET_HOUR_MAX
    ? parsed
    : null;
}

/**
 * 只把**改过**的键发出去：`null` = 删掉该项、回落平台默认（不是「改成 0」）。
 * 非法输入进 `errors`，组件据此禁用保存，绝不让后端去 422。
 */
export function diffBudget(initial: BudgetDraft, draft: BudgetDraft) {
  const changes: SubscriptionBudgetInput = {};
  const errors: string[] = [];

  if (draft.wakes !== initial.wakes) {
    const blank = draft.wakes.trim() === "";
    const wakes = blank ? null : positiveInt(draft.wakes);
    if (!blank && wakes === null) errors.push("唤醒上限要是正整数");
    else changes.max_wakes_per_day = wakes;
  }
  if (draft.tokens !== initial.tokens) {
    const blank = draft.tokens.trim() === "";
    const tokens = blank ? null : positiveInt(draft.tokens);
    if (!blank && tokens === null) errors.push("token 上限要是正整数");
    else changes.max_tokens_per_day = tokens;
  }
  if (draft.quietStart !== initial.quietStart || draft.quietEnd !== initial.quietEnd) {
    const start = quietHour(draft.quietStart);
    const end = quietHour(draft.quietEnd);
    if (draft.quietStart.trim() === "" && draft.quietEnd.trim() === "") {
      changes.quiet_hours = null;
    } else if (start === null || end === null) {
      errors.push(`静默时段两头都得填 ${QUIET_HOUR_MIN}–${QUIET_HOUR_MAX} 的整点`);
    } else {
      changes.quiet_hours = [start, end];
    }
  }
  if (draft.coalesceMs !== initial.coalesceMs) {
    const blank = draft.coalesceMs.trim() === "";
    const window = blank ? null : nonNegativeInt(draft.coalesceMs);
    if (!blank && window === null) errors.push("合并窗口得是不小于 0 的整数");
    else changes.coalesce_ms = window;
  }

  return { changes, errors };
}
