/**
 * 分页条的纯数据模型（I07/I08）：页码窗口、范围文案、前后页可用状态。
 *
 * 抽成纯函数是为了能在 `node --test` 里直接覆盖边界（0 页、末页、页码窗口），
 * 组件只负责把结果映射成带可及语义的按钮。
 */
export interface PaginationMetaLike {
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

export interface PaginationView {
  page: number;
  totalPages: number;
  total: number;
  pageSize: number;
  /** 当前页第一条的序号，空列表为 0。 */
  from: number;
  /** 当前页最后一条的序号，空列表为 0。 */
  to: number;
  canPrevious: boolean;
  canNext: boolean;
}

/** 没有分页信息或总页数为 0 时不渲染分页条。 */
export function paginationView(
  pagination: PaginationMetaLike | undefined | null
): PaginationView | null {
  if (!pagination || pagination.total_pages <= 0) return null;
  const { page, page_size: pageSize, total, total_pages: totalPages } = pagination;
  const from = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const to = Math.min(page * pageSize, total);
  return {
    page,
    totalPages,
    total,
    pageSize,
    from,
    to,
    canPrevious: page > 1,
    canNext: page < totalPages,
  };
}

/** 页码序列：首尾常驻，当前页左右各 1 页，其余用省略号。 */
export function pageItems(page: number, totalPages: number): (number | "gap")[] {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, i) => i + 1);
  const items: (number | "gap")[] = [1];
  const start = Math.max(2, Math.min(page - 1, totalPages - 4));
  const end = Math.min(totalPages - 1, Math.max(page + 1, 5));
  if (start > 2) items.push("gap");
  for (let i = start; i <= end; i += 1) items.push(i);
  if (end < totalPages - 1) items.push("gap");
  items.push(totalPages);
  return items;
}
