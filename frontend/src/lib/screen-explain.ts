/**
 * 空结果放宽建议（S11）：`screen.explain` 返回的 `suggested_relaxations` 是引擎拼的英文串，
 * 直接贴给用户是 S5 留下的缺口。这里优先用同一响应里的 `per_condition` + 原查询的叶子
 * 重新拼中文（值也走 `formatConditionValue` 的单位换算），拼不出来才退回字符串替换。
 */
import { conditionText, localizeRelaxation } from "./screen-conditions.ts";
import type {
  ScreenExplainCondition,
  ScreenExplainFact,
  ScreenFieldSpec,
  ScreenLeaf,
  ScreenNode,
  ScreenQueryDsl,
} from "./screen-types.ts";

/** 与后端 `_relaxations` 一致：最多 5 条。 */
const MAX_HINTS = 5;

/** 展开 where 成叶子（保持解析顺序）；`not` 里的叶子也算，避免建议对不上索引。 */
export function flattenLeaves(node: ScreenNode | null | undefined): ScreenLeaf[] {
  if (!node) return [];
  if ("field" in node) {
    return [{ field: node.field, op: node.op, value: node.value }];
  }
  if ("and" in node) return node.and.flatMap(flattenLeaves);
  if ("or" in node) return node.or.flatMap(flattenLeaves);
  if ("not" in node) return node.not.flatMap(flattenLeaves);
  return [];
}

/** 一条 `per_condition` 对应的原始叶子：先按 index，字段对不上再按字段名兜底。 */
function leafForCondition(
  leaves: ScreenLeaf[],
  condition: ScreenExplainCondition,
): ScreenLeaf | null {
  const byIndex = leaves[condition.index];
  if (byIndex && byIndex.field === condition.field) return byIndex;
  return leaves.find((leaf) => leaf.field === condition.field) ?? null;
}

/**
 * 放宽建议（中文）：`放宽 量比：当前 量比 ≥ 3 倍 只通过 12/5931`。
 *
 * 只用通过数少于全市场的条件；样例、上限与后端一致，避免前端比服务端多报。
 */
export function relaxationHints(
  fact: ScreenExplainFact,
  query: ScreenQueryDsl,
  fieldMap: Map<string, ScreenFieldSpec>,
): string[] {
  const universe = fact.universe_count;
  const leaves = flattenLeaves(query.where);
  const hints: string[] = [];

  for (const condition of fact.per_condition ?? []) {
    // 账户硬约束由用户确认，不给「放宽」建议；排除原因单独展示。
    if (condition.kind === "account_constraint") continue;
    if (!universe || condition.passed >= universe) continue;
    const spec = fieldMap.get(condition.field);
    const leaf = leafForCondition(leaves, condition);
    const text = leaf && spec ? conditionText(spec, leaf, fieldMap) : localizeRelaxation(condition.text, fieldMap.values());
    hints.push(
      `放宽 ${spec?.label ?? condition.field}：当前 ${text} 只通过 ${condition.passed}/${universe}`,
    );
    if (hints.length >= MAX_HINTS) return hints;
  }

  if (hints.length === 0) {
    return (fact.suggested_relaxations ?? [])
      .slice(0, MAX_HINTS)
      .map((suggestion) => localizeRelaxation(suggestion, fieldMap.values()));
  }
  return hints;
}
