export interface TableSort {
  column: string;
  direction: "asc" | "desc";
}
export function nextTableSort(
  current: TableSort | null | undefined,
  column: string,
): TableSort | null {
  if (current?.column !== column) return { column, direction: "desc" };
  return current.direction === "desc" ? { column, direction: "asc" } : null;
}
