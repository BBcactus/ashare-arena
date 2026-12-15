/** 表格容器横滚的两侧边缘状态：用于渐隐提示与「是否可横向滚动」的键盘提示。 */
export interface TableScrollEdges {
  /** 左侧还有被滚出去的内容。 */
  left: boolean;
  /** 右侧还有未展示的列。 */
  right: boolean;
  /** 容器真的横向溢出（不是 1px 取整误差）。 */
  scrollable: boolean;
}

/** 亚像素容差：浏览器缩放/小数宽度下 scrollWidth 常比 clientWidth 大 0.x。 */
const EPSILON = 1;

export function resolveTableEdges(
  scrollLeft: number,
  scrollWidth: number,
  clientWidth: number,
): TableScrollEdges {
  const max = Math.max(0, scrollWidth - clientWidth);
  if (max <= EPSILON) return { left: false, right: false, scrollable: false };
  const offset = Math.min(max, Math.max(0, scrollLeft));
  return {
    left: offset > EPSILON,
    right: offset < max - EPSILON,
    scrollable: true,
  };
}
