/** 只识别交易角色 output_contract 的完整对象，不修补截断 JSON 或提取散文中的片段。 */
export type DecisionValue = string | number | boolean | null | DecisionValue[] | { [key: string]: DecisionValue };
export interface TradeDecision {
  direction: string;
  position: string | number;
  fields: [string, DecisionValue][];
}

function isTextSection(value: DecisionValue | undefined): boolean {
  return typeof value === "string" || (Array.isArray(value) && value.every((entry) => typeof entry === "string"));
}

export function parseTradeDecision(content: string): TradeDecision | null {
  let text = content.trim();
  const fence = /^(`{3,}|~{3,})(?:json)?\s*\n([\s\S]*?)\n\1\s*$/i.exec(text);
  if (fence) text = fence[2].trim();
  if (!text.startsWith("{") || !text.endsWith("}")) return null;
  try {
    const value: unknown = JSON.parse(text);
    if (value === null || Array.isArray(value) || typeof value !== "object") return null;
    const item = value as Record<string, DecisionValue>;
    if (typeof item["方向"] !== "string" || !item["方向"].trim()) return null;
    if (typeof item["仓位"] !== "string" && typeof item["仓位"] !== "number") return null;
    if (!isTextSection(item["理由"]) || !isTextSection(item["止损"])) return null;
    return {
      direction: item["方向"],
      position: item["仓位"],
      fields: Object.entries(item).filter(([key]) => key !== "方向" && key !== "仓位"),
    };
  } catch {
    return null;
  }
}
