/**
 * 修复结果区（数据健康页）：apply 执行完成后把结果留在页面上，用户可回看。
 *
 * 不自动消失、不另开弹窗：结果卡固定在报告上方，显式「收起」才清空；多次修复会
 * 覆盖为最近一次的结果。
 */
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import type { AdminRepairOutcome, AdminSkippedRepair } from "@/lib/admin-api";
import { RepairOutcomeList, RepairSkippedList } from "./repair-outcome-list";

export interface RepairResultValue {
  readonly outcomes: readonly AdminRepairOutcome[];
  readonly skipped: readonly AdminSkippedRepair[];
}

export function RepairResultCard({
  result,
  onDismiss,
}: {
  readonly result: RepairResultValue;
  readonly onDismiss: () => void;
}) {
  return (
    <Card data-slot="repair-result">
      <CardHeaderRow>
        <CardTitle>修复结果</CardTitle>
        <Button type="button" size="sm" variant="ghost" onClick={onDismiss}>
          收起
        </Button>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        <p className="text-sm text-muted-foreground">
          已执行的采集与重算结果，看板已刷新。
        </p>
        <RepairOutcomeList outcomes={result.outcomes} />
        <RepairSkippedList items={result.skipped} />
      </CardContent>
    </Card>
  );
}

export default RepairResultCard;
