/**
 * 配置中心纯函数（T1.4）：旧 `/admin` 配置页的展示口径与校验口径，
 * 与后端 `backend/app/system/domain/config.py` 的 `validate_value` 保持一致。
 *
 * 不依赖 React / 请求层，SSR 测试可直接断言。
 */
import type {
  AdminConfigEntry,
  AdminConfigVersion,
  ConfigValueType,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { CONFIG_LABELS } from "@/lib/config-labels";
import { CONFIG_VALUE_TYPE_LABEL, labelOf } from "@/lib/labels";

/** 后端 `ConfigValueType` 全量枚举（顺序沿用旧页）。 */
export const CONFIG_VALUE_TYPES: readonly ConfigValueType[] = [
  "int",
  "float",
  "bool",
  "str",
  "list",
  "dict",
  "json",
];

/** 409 乐观锁冲突的固定提示（编辑表单保留输入 + 就地操作按钮）。 */
export const CONFIG_CONFLICT_MESSAGE = "配置已被他人修改，请刷新后重试";

/** 展示值：字符串原样，其余格式化为 2 空格缩进 JSON。 */
export function formatConfigValue(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

/** 列表「当前值」列展示口径（与旧页 `displayConfigValue` 等价）。 */
export function displayConfigValue(entry: AdminConfigEntry): string {
  const value = entry.value;
  if (typeof value === "boolean") return value ? "已开启" : "已关闭";
  if (entry.key.endsWith("_pct") && Number.isFinite(Number(value))) {
    return `${Number(value) * 100}%`;
  }
  if (entry.key.endsWith("max_trades_per_day")) {
    return `${String(value)} 笔`;
  }
  return formatConfigValue(value);
}

/** 作用范围中文标签；未知 scope 原样返回。 */
export function configScopeLabel(scope: string): string {
  switch (scope) {
    case "global":
      return "全局";
    case "role":
      return "角色";
    case "env":
      return "环境";
    default:
      return scope;
  }
}

/** 更新人展示：system → 系统，`admin:<id>` → 管理员：<id>。 */
export function configUpdatedByLabel(updatedBy: string | null | undefined): string {
  if (!updatedBy) return "—";
  if (updatedBy === "system") return "系统";
  return updatedBy.replace(/^admin:/, "管理员：");
}

/** 历史版本操作者类型。 */
export function configActorLabel(actorType: string): string {
  if (actorType === "admin") return "管理员";
  if (actorType === "system") return "系统";
  return actorType || "—";
}

export function normalizeConfigValueType(valueType: string): ConfigValueType {
  return (CONFIG_VALUE_TYPES as readonly string[]).includes(valueType)
    ? (valueType as ConfigValueType)
    : "json";
}

export interface ConfigJsonParseResult {
  readonly ok: boolean;
  readonly value?: unknown;
  readonly error?: string;
}

/** 解析编辑框里的 JSON 文本。 */
export function parseConfigJson(text: string): ConfigJsonParseResult {
  try {
    return { ok: true, value: JSON.parse(text) as unknown };
  } catch (error) {
    return { ok: false, error: (error as Error).message };
  }
}

/**
 * 值类型校验（与后端 `validate_value` 同口径）：
 * int=整数 number、float=number、bool=boolean、str=string、list=Array、
 * dict=非 null 非数组对象、json=Array 或非 null 对象；`null` 一律不合法。
 */
export function configTypeMatches(value: unknown, type: string): boolean {
  switch (type) {
    case "int":
      return typeof value === "number" && Number.isInteger(value);
    case "float":
      return typeof value === "number";
    case "bool":
      return typeof value === "boolean";
    case "str":
      return typeof value === "string";
    case "list":
      return Array.isArray(value);
    case "dict":
      return typeof value === "object" && value !== null && !Array.isArray(value);
    case "json":
      return typeof value === "object" && value !== null;
    default:
      return false;
  }
}

export type ConfigEditValueCheck =
  | { readonly ok: true; readonly value: unknown }
  | { readonly ok: false; readonly message: string };

/** 编辑表单新值校验：JSON 解析 + 值类型匹配，返回字段级错误文案。 */
export function validateConfigEditValue(
  text: string,
  valueType: ConfigValueType,
): ConfigEditValueCheck {
  const parsed = parseConfigJson(text);
  if (!parsed.ok) {
    return { ok: false, message: `JSON 解析失败：${parsed.error ?? "格式错误"}` };
  }
  if (!configTypeMatches(parsed.value, valueType)) {
    return {
      ok: false,
      message: `值与类型「${labelOf(CONFIG_VALUE_TYPE_LABEL, valueType)}」不匹配`,
    };
  }
  return { ok: true, value: parsed.value };
}

/** 刷新失败但保留旧数据的等价文案（旧页原文）。 */
export function configRefreshFailureMessage(cause: unknown): string {
  return `刷新失败，下面仍是上次的结果：${adminErrorMessage(cause)}`;
}

export function configHistoryFailureMessage(cause: unknown): string {
  return `历史记录加载失败：${adminErrorMessage(cause)}`;
}

export function configSaveFailureMessage(cause: unknown): string {
  return `保存失败：${adminErrorMessage(cause)}`;
}

export function configRollbackFailureMessage(cause: unknown): string {
  return `回滚失败：${adminErrorMessage(cause)}`;
}

export function configSavedToast(name: string): string {
  return `已保存「${name}」，新值从下一次判断开始生效`;
}

export function configRolledBackToast(name: string, version: number): string {
  return `已把「${name}」回滚到版本 v${version}`;
}

/** 列表/弹窗里用的配置项展示名（有中文名用中文名，否则用 key）。 */
export function configEntryName(key: string): string {
  return CONFIG_LABELS[key]?.name ?? key;
}

/** 历史条目排序前的展示辅助：目标版本号（恢复时写审计）。 */
export function configVersionLabel(version: AdminConfigVersion): string {
  return `v${version.version}`;
}
