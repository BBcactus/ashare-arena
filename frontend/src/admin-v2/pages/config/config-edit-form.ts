/**
 * 配置编辑表单状态机（纯函数，T1.4）。
 *
 * 关键契约：
 * - 409 冲突（`conflict`）只设 `error` + `conflict=true`，**保留用户草稿**；
 * - 只有用户显式点「重新加载最新值」拿到最新 entry 后（`reload-latest`）才覆盖表单，
 *   并把 `oldValue` 换成最新值，下一次保存用新乐观锁基准；
 * - 其他失败（`failed`）同样保留草稿，只在 footer 上方就地提示。
 */
import type { AdminConfigEntry, ConfigValueType } from "@/lib/admin-api";
import {
  CONFIG_CONFLICT_MESSAGE,
  normalizeConfigValueType,
} from "./config-model";

export interface ConfigEditFormState {
  readonly key: string;
  readonly scope: string;
  readonly valueText: string;
  readonly valueType: ConfigValueType;
  readonly description: string;
  readonly reason: string;
  /** 保存时随请求发送的乐观锁旧值（old_value）。 */
  readonly oldValue: unknown;
  /** 以下 base* 用于 dirty 判定：与打开表单/重载时的基准比较。 */
  readonly baseValueText: string;
  readonly baseType: ConfigValueType;
  readonly baseDescription: string;
  readonly error: string | null;
  readonly conflict: boolean;
}

export const EMPTY_CONFIG_EDIT_FORM: ConfigEditFormState = {
  key: "",
  scope: "global",
  valueText: "",
  valueType: "json",
  description: "",
  reason: "",
  oldValue: null,
  baseValueText: "",
  baseType: "json",
  baseDescription: "",
  error: null,
  conflict: false,
};

function textOfValue(value: unknown): string {
  return JSON.stringify(value ?? null, null, 2);
}

export function configEditFormFromEntry(
  entry: AdminConfigEntry,
): ConfigEditFormState {
  const valueText = textOfValue(entry.value);
  const valueType = normalizeConfigValueType(entry.value_type);
  const description = entry.description ?? "";
  return {
    key: entry.key,
    scope: entry.scope,
    valueText,
    valueType,
    description,
    reason: "",
    oldValue: entry.value,
    baseValueText: valueText,
    baseType: valueType,
    baseDescription: description,
    error: null,
    conflict: false,
  };
}

export type ConfigEditFormAction =
  | { readonly type: "reset"; readonly entry: AdminConfigEntry }
  | { readonly type: "reload-latest"; readonly entry: AdminConfigEntry }
  | { readonly type: "set-value"; readonly value: string }
  | { readonly type: "set-type"; readonly valueType: ConfigValueType }
  | { readonly type: "set-description"; readonly value: string }
  | { readonly type: "set-reason"; readonly value: string }
  | { readonly type: "clear-error" }
  | { readonly type: "failed"; readonly message: string }
  | { readonly type: "conflict" };

export function configEditFormReducer(
  state: ConfigEditFormState,
  action: ConfigEditFormAction,
): ConfigEditFormState {
  switch (action.type) {
    case "reset":
    case "reload-latest":
      return configEditFormFromEntry(action.entry);
    case "set-value":
      return { ...state, valueText: action.value };
    case "set-type":
      return { ...state, valueType: action.valueType };
    case "set-description":
      return { ...state, description: action.value };
    case "set-reason":
      return { ...state, reason: action.value };
    case "clear-error":
      return { ...state, error: null, conflict: false };
    case "failed":
      return { ...state, error: action.message, conflict: false };
    case "conflict":
      return { ...state, error: CONFIG_CONFLICT_MESSAGE, conflict: true };
    default:
      return state;
  }
}

export function configEditFormIsDirty(state: ConfigEditFormState): boolean {
  return (
    state.valueText !== state.baseValueText ||
    state.valueType !== state.baseType ||
    state.description !== state.baseDescription ||
    state.reason.trim() !== ""
  );
}
