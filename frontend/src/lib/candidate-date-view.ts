/** 候选池日期控件的口径（I34）：空值 = 后端最新交易日，不改查询默认值。 */
export function candidateDateHint(dateParam: string): string {
  return dateParam ? "历史交易日" : "默认最新交易日";
}

/** 结果数据日期必须显式写在摘要里，不能只给一个裸日期让人猜。 */
export function candidateResultSummary(
  tradeDate: string,
  count: number,
  role: string,
): string {
  return `数据日期 ${tradeDate} · ${count} 只${role ? ` · ${role}` : ""}`;
}
