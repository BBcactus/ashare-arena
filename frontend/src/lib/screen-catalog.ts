/**
 * 字段目录浏览器的纯逻辑（S11）：搜索、阶段筛选、按中文分类分组、字段类型标签。
 *
 * 目录本身来自 `GET /analysis/screen/fields`（104 字段 = 45 P0 + 59 P1），
 * 前端不硬编码字段名；这里只决定「怎么摆给人看」，所以用 `node --test` 直测。
 */
import type { ScreenFieldSpec, ScreenPhase } from "./screen-types.ts";

export type CatalogPhase = "all" | ScreenPhase;

export const CATALOG_PHASE_OPTIONS: ReadonlyArray<{ value: CatalogPhase; label: string }> = [
  { value: "all", label: "全部" },
  { value: "P0", label: "基础" },
  { value: "P1", label: "扩展" },
  { value: "P2", label: "规划" },
];

const TYPE_LABEL: Record<string, string> = {
  number: "数值",
  ratio: "比例",
  money: "金额",
  int: "整数",
  bool: "是否",
  enum: "枚举",
  string: "文本",
  time: "时间",
};

/** 字段类型的人读标签：`ratio` → `比例 %`，`multiple` → `倍数`，金额保留「金额」。 */
export function fieldTypeLabel(spec: ScreenFieldSpec): string {
  const base = TYPE_LABEL[spec.type] ?? spec.type;
  if (spec.unit === "multiple") return "倍数";
  if (spec.type === "money") return "金额";  if (spec.unit === "ratio") return `${base} %`;
  return base;
}

/** 字段的第二行元信息：`近 20 日 · 金额`。窗口来自 `params.window`（P1 是数字）。 */
export function fieldMetaLabel(spec: ScreenFieldSpec): string {
  const window = spec.params?.window;
  const days =
    typeof window === "number"
      ? window
      : window && typeof window === "object"
        ? window.default
        : null;
  const type = fieldTypeLabel(spec);
  return days ? `近 ${days} 日 · ${type}` : type;
}

/** 搜索匹配：字段名 / 中文 label / 分类 / 描述，忽略大小写。 */
export function fieldMatches(spec: ScreenFieldSpec, query: string): boolean {
  const keyword = query.trim().toLowerCase();
  if (!keyword) return true;
  return [spec.name, spec.label, spec.category, spec.category_label, spec.description ?? ""].some(
    (value) => value.toLowerCase().includes(keyword),
  );
}

/** 筛选后的字段列表（保持目录原顺序，不在这里排序）。 */
export function filterCatalogFields(
  fields: readonly ScreenFieldSpec[],
  query: string,
  phase: CatalogPhase,
): ScreenFieldSpec[] {
  return fields.filter(
    (spec) => (phase === "all" || spec.phase === phase) && fieldMatches(spec, query),
  );
}

export interface CatalogGroup {
  key: string;
  label: string;
  fields: ScreenFieldSpec[];
}

/** 按目录的 `category_label` 分组（后端已按分类排好，这里只聚合不重排）。 */
export function groupCatalogFields(fields: readonly ScreenFieldSpec[]): CatalogGroup[] {
  const groups = new Map<string, CatalogGroup>();
  for (const spec of fields) {
    const key = spec.category || spec.category_label;
    const group = groups.get(key) ?? { key, label: spec.category_label, fields: [] };
    group.fields.push(spec);
    groups.set(key, group);
  }
  return [...groups.values()];
}

/** 阶段角标：P0 基础 / P1 扩展 / P2 规划。 */
export function phaseLabel(phase: ScreenPhase): string {
  switch (phase) {
    case "P0":
      return "基础";
    case "P1":
      return "扩展";
    default:
      return "规划";
  }
}
