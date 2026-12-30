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

/**
 * 记忆图谱按「主要标签」着色（Obsidian 式分组色），让同一主题簇一眼可辨。
 * 10 个色相彼此拉开、明度接近；只给现行（active）节点上色，归档 / 过时用中性色。
 */
export const MEMORY_TAG_COLORS = [
  "#4e7fdb",
  "#7c6fd6",
  "#a568c9",
  "#cc6f9b",
  "#d6855f",
  "#c4a04a",
  "#4fa36a",
  "#3fa39a",
  "#3f8fc4",
  "#6674d9",
] as const;

export const MEMORY_ARCHIVED_COLOR = "#94a3b8";
export const MEMORY_OUTDATED_COLOR = "#f59e0b";
export const MEMORY_ACTIVE_NEUTRAL_COLOR = "#60a5fa";

/** 字符串稳定哈希（FNV-1a 32 位）：同一标签永远同一个颜色，跨 2D/3D 一致。 */
export function stableTagHash(tag: string): number {
  let hash = 2166136261;
  for (let index = 0; index < tag.length; index += 1) {
    hash ^= tag.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

/** 节点主标签：frontmatter 里的第一个非空标签（去掉大小写差异）。 */
export function primaryMemoryTag(tags: readonly string[]): string {
  for (const raw of tags) {
    const tag = raw.trim();
    if (tag) return tag;
  }
  return "";
}

export function memoryTagColor(tag: string): string {
  if (!tag) return MEMORY_ACTIVE_NEUTRAL_COLOR;
  return MEMORY_TAG_COLORS[stableTagHash(tag) % MEMORY_TAG_COLORS.length];
}

/** 记忆图谱节点填色：现行按主标签，归档/过时用中性状态色。 */
export function memoryNodeColor(node: { status: string; tags: readonly string[] }): string {
  if (node.status === "archived") return MEMORY_ARCHIVED_COLOR;
  if (node.status === "outdated") return MEMORY_OUTDATED_COLOR;
  return memoryTagColor(primaryMemoryTag(node.tags));
}

interface ChartTokens {
  text: string;
  muted: string;
  grid: string;
  /** 节点标签描边底色：在边线上保持可读。 */
  surface: string;
}

function withAlpha(color: string, alpha: number): string {
  const match = color.match(/rgba?\(([^)]+)\)/);
  if (!match) return color;
  const [r, g, b] = match[1].split(",").map((part) => part.trim());
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function readableBodyBackground(fallback: string): string {
  if (typeof window === "undefined") return fallback;
  const background = getComputedStyle(document.body).backgroundColor;
  const match = background.match(/rgba?\(([^)]+)\)/);
  if (!match) return fallback;
  const parts = match[1].split(",").map((part) => part.trim());
  const alpha = parts.length > 3 ? Number(parts[3]) : 1;
  return alpha > 0.1 ? background : fallback;
}

/**
 * 从 body 的 computed style 取前景色，派生坐标轴 / 网格色。
 * 容器背景保持透明，随 Card / 页面主题（含暗色）自动适配。
 */
export function chartTokens(): ChartTokens {
  if (typeof window === "undefined") {
    return {
      text: "#0f172a",
      muted: "#64748b",
      grid: "rgba(15, 23, 42, 0.12)",
      surface: "#ffffff",
    };
  }
  const color = getComputedStyle(document.body).color;
  return {
    text: color,
    muted: withAlpha(color, 0.6),
    grid: withAlpha(color, 0.12),
    surface: readableBodyBackground("#ffffff"),
  };
}
