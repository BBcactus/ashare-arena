/**
 * 修复结果 / 修复计划里的逐表结果与「需要你决定」列表。
 *
 * 旧页用 lucide 图标做成功/失败标记；v2 仍用图标，但颜色只走状态 token
 * （设计文档 §4.2：状态色不得裸写），并补 sr-only 文案让结果不只靠颜色。
 */
import { AlertTriangle, CheckCircle2 } from "lucide-react";
import type { AdminRepairOutcome, AdminSkippedRepair } from "@/lib/admin-api";
import { REPAIR_KIND_LABEL, labelOf } from "@/lib/labels";
import { cn } from "@/lib/utils";
import { EmptyState } from "../../ui/states";
import { STATUS_TEXT_CLASS } from "../../ui/status-badge";

export function RepairOutcomeList({
  outcomes,
}: {
  readonly outcomes: readonly AdminRepairOutcome[];
}) {
  if (outcomes.length === 0) {
    return (
      <EmptyState
        message="没有要修的表"
        inline
        className="justify-start py-2 text-left"
      />
    );
  }
  return (
    <ul
      data-slot="repair-outcome-list"
      className="max-h-80 divide-y overflow-y-auto rounded-md border px-3"
    >
      {outcomes.map((outcome, index) => {
        const Icon = outcome.ok ? CheckCircle2 : AlertTriangle;
        return (
          <li
            key={`${outcome.table}-${outcome.kind}-${index}`}
            data-slot="repair-outcome"
            className="flex items-start gap-2 py-2 text-sm"
          >
            <Icon
              className={cn(
                "mt-0.5 size-4 shrink-0",
                STATUS_TEXT_CLASS[outcome.ok ? "success" : "warning"],
              )}
              aria-hidden="true"
            />
            <span className="sr-only">{outcome.ok ? "成功" : "失败"}</span>
            <div className="min-w-0 flex-1 space-y-0.5">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="font-mono text-xs">{outcome.table}</span>
                <span className="text-xs text-muted-foreground">
                  {labelOf(REPAIR_KIND_LABEL, outcome.kind)}
                </span>
              </div>
              <p className="break-words text-xs text-muted-foreground">
                {outcome.detail}
              </p>
            </div>
          </li>
        );
      })}
    </ul>
  );
}

export function RepairSkippedList({
  items,
}: {
  readonly items: readonly AdminSkippedRepair[];
}) {
  if (items.length === 0) return null;
  return (
    <div data-slot="repair-skipped-list" className="space-y-1.5">
      <p className="text-xs tabular-nums text-muted-foreground">
        需要你决定 · {items.length}
      </p>
      <ul className="max-h-56 space-y-1.5 overflow-y-auto">
        {items.map((item, index) => (
          <li
            key={`${item.table ?? "row"}-${index}`}
            data-slot="repair-skipped-item"
            className="flex items-start gap-2 text-xs"
          >
            <AlertTriangle
              className={cn(
                "mt-0.5 size-3.5 shrink-0",
                STATUS_TEXT_CLASS.warning,
              )}
              aria-hidden="true"
            />
            <div className="min-w-0 flex-1 space-y-0.5">
              <p className="break-words text-foreground">{item.anomaly}</p>
              <p className="break-words text-muted-foreground">{item.reason}</p>
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}
