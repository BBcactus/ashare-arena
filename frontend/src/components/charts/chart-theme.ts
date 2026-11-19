/**
 * 图表配色与主题 token：ECharts 需要具体色值，统一从这里取，禁止散落 hex。
 * 涨红跌绿与 Tailwind 的 text-up / text-down 保持一致（#e64545 / #0aa869）。
 */

export const UP_COLOR = "#e64545";
export const DOWN_COLOR = "#0aa869";

/** 均线颜色（非涨跌语义色，仅用于区分 MA5/10/20）。 */
export const MA_COLORS = {
  ma5: "#f0a020",
  ma10: "#3b82f6",
  ma20: "#a855f7",
} as const;

interface ChartTokens {
  text: string;
  muted: string;
  grid: string;
}

function withAlpha(color: string, alpha: number): string {
  const match = color.match(/rgba?\(([^)]+)\)/);
  if (!match) return color;
  const [r, g, b] = match[1].split(",").map((part) => part.trim());
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

/**
 * 从 body 的 computed style 取前景色，派生坐标轴 / 网格色。
 * 容器背景保持透明，随 Card / 页面主题（含暗色）自动适配。
 */
export function chartTokens(): ChartTokens {
  if (typeof window === "undefined") {
    return { text: "#0f172a", muted: "#64748b", grid: "rgba(15, 23, 42, 0.12)" };
  }
  const color = getComputedStyle(document.body).color;
  return {
    text: color,
    muted: withAlpha(color, 0.6),
    grid: withAlpha(color, 0.12),
  };
}
