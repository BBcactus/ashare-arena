/**
 * 图表配色与主题 token：ECharts / SVG 需要具体色值，统一从这里取。
 *
 * 这是全仓唯一允许出现涨跌 hex 的出处——`#e64545` / `#0aa869` 只在这里定义，
 * 与 tailwind.config.js 的 colors.up / colors.down 及 text-up / text-down 保持一致。
 * 业务组件（含 SVG 图表）不要内联 hex，改从这里 import 常量；
 * echarts 的 option 也一律接收这里的值。
 */

export const UP_COLOR = "#e64545";
export const DOWN_COLOR = "#0aa869";
/** 炸板色：非涨跌语义，仅用于情绪趋势等图表区分系列。 */
export const ZB_COLOR = "#ff9f0a";

/** 均线颜色（非涨跌语义色，仅用于区分 MA5/10/20）。 */
export const MA_COLORS = {
  ma5: "#f0a020",
  ma10: "#3b82f6",
  ma20: "#a855f7",
} as const;

/**
 * 记忆主题状态（图谱节点着色 / 图例）：现行绿、过时红、归档灰。
 * 绿红复用涨跌 token 是因为语义同向（现行=可用、过时=该废弃），不是价格涨跌。
 */
export const MEMORY_STATUS_COLORS = {
  active: DOWN_COLOR,
  archived: "#8a8f98",
  outdated: UP_COLOR,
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
