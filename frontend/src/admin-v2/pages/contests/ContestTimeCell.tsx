/**
 * 报名/下发时间列（T2.3）：北京时间日期 + 时分两行，空值显示 `—`（不当 0）。
 * 旧页用 `@/components/admin/table-presentation` 的 `TableTime`；admin-v2 按隔离门禁
 * 不得 import `@/components/admin`，这里用 `lib/time` 复刻同一显示口径。
 */
import { contestTimeParts } from "./contest-model";

export function ContestTimeCell({ iso }: { readonly iso: string | null | undefined }) {
  const parts = contestTimeParts(iso);
  if (!parts) return <span className="text-muted-foreground">—</span>;
  return (
    <div className="whitespace-nowrap tabular-nums">
      <div>{parts.date}</div>
      <div className="text-xs text-muted-foreground">{parts.time}</div>
    </div>
  );
}
