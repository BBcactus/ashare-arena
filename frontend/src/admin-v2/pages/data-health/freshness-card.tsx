/**
 * 表新鲜度矩阵（后端当前 23 张表）的状态 / 行数 / 最后数据日 / 落后天数 + 行内回补入口。
 *
 * - `DataTable mobileLayout="cards"`：桌面用表格，窄屏自动降级成卡片（窄屏隐藏「日期列」「最近交易日」等技术列）。
 * - 禁用修复按钮时，原因直接写在按钮下方（不靠 `title` 悬浮提示）。
 * - 等待上游发布（`waiting`）的表展示 `{publish_after} 后才有`，与旧页一致。
 */
import { Wrench } from "lucide-react";
import type { AdminDataHealthTable } from "@/lib/admin-api";
import {
  DATA_HEALTH_LABEL,
  REPAIR_KIND_LABEL,
  labelOf,
} from "@/lib/labels";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { STATUS_TEXT_CLASS, StatusBadge } from "../../ui/status-badge";
import {
  repairBlocker,
  repairDisabledReason,
  sortHealthTables,
  tableStatusTone,
} from "./model";

export function FreshnessCard({
  tables,
  canWrite,
  repairBusy,
  onRepairTable,
}: {
  readonly tables: readonly AdminDataHealthTable[];
  readonly canWrite: boolean;
  readonly repairBusy: boolean;
  readonly onRepairTable: (table: string) => void;
}) {
  const rows = sortHealthTables(tables);

  const columns: DataTableColumn<AdminDataHealthTable>[] = [
    {
      id: "table",
      header: "表名",
      cell: (table) => (
        <span className="whitespace-nowrap font-mono text-xs">
          {table.table}
        </span>
      ),
    },
    {
      id: "label",
      header: "说明",
      // <1280 主区放不下 9 列：说明/日期列/最近交易日让位，卡片视图仍展示全部。
      className: "hidden xl:table-cell",
      cell: (table) => (
        <span className="text-xs text-muted-foreground">
          {table.label ?? "—"}
        </span>
      ),
    },
    {
      id: "date_column",
      header: "日期列",
      hideOnMobile: true,
      // 1024 宽度下主区仅约 700px，技术列让位给状态与固定修复列。
      className: "hidden xl:table-cell",
      cell: (table) => (
        <span className="whitespace-nowrap font-mono text-xs text-muted-foreground">
          {table.date_column}
        </span>
      ),
    },
    {
      id: "rows",
      header: "行数",
      align: "right",
      cell: (table) => (
        <span className="tabular-nums">{table.rows.toLocaleString()}</span>
      ),
    },
    {
      id: "latest",
      header: "最后数据日",
      cell: (table) => (
        <span className="whitespace-nowrap text-xs tabular-nums">
          {table.latest ?? "-"}
        </span>
      ),
    },
    {
      id: "expected",
      header: "最近交易日",
      hideOnMobile: true,
      className: "hidden xl:table-cell",
      cell: (table) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {table.expected ?? "-"}
        </span>
      ),
    },
    {
      id: "lag",
      header: "落后天数",
      align: "right",
      cell: (table) => {
        const lag = table.lag_days;
        const behind = lag !== null && lag > 0;
        return (
          <span
            className={cn(
              "tabular-nums",
              behind && STATUS_TEXT_CLASS.warning,
            )}
          >
            {lag ?? "-"}
          </span>
        );
      },
    },
    {
      id: "status",
      header: "状态",
      cell: (table) => (
        <div className="flex flex-wrap items-center gap-1.5">
          <StatusBadge tone={tableStatusTone(table.status)}>
            {labelOf(DATA_HEALTH_LABEL, table.status)}
          </StatusBadge>
          {table.status === "waiting" && table.publish_after ? (
            <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
              {table.publish_after} 后才有
            </span>
          ) : null}
        </div>
      ),
    },
  ];

  const renderRepair = (table: AdminDataHealthTable) => {
    const blocker = repairBlocker(table);
    const disabledReason = repairDisabledReason(table);
    const repairLabel = table.repair
      ? labelOf(REPAIR_KIND_LABEL, table.repair.kind)
      : "不可回补";
    return (
      <div className="flex flex-col items-end gap-1">
        <Button
          type="button"
          size="sm"
          variant="ghost"
          className="h-7 gap-1 px-2 text-xs"
          disabled={disabledReason !== null || repairBusy}
          aria-busy={repairBusy || undefined}
          onClick={() => onRepairTable(table.table)}
        >
          <Wrench className="size-3" aria-hidden="true" />
          {repairLabel}
        </Button>
        {blocker ? (
          <span className="w-32 whitespace-normal text-right text-xs text-muted-foreground xl:w-40">
            {blocker}
          </span>
        ) : null}
      </div>
    );
  };

  return (
    <Card data-slot="data-health-freshness">
      <CardHeaderRow>
        <CardTitle>
          表新鲜度
          <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
            {tables.length}
          </span>
        </CardTitle>
      </CardHeaderRow>
      <CardContent>
        <DataTable<AdminDataHealthTable>
          columns={columns}
          rows={rows}
          rowKey={(table) => table.table}
          rowClassName={(table) =>
            table.status !== "ok" ? "bg-muted/40 hover:bg-muted/50" : undefined
          }
          isEmpty={rows.length === 0}
          empty={{ message: "没有可检查的表" }}
          mobileLayout="cards"
          rowActions={canWrite ? renderRepair : undefined}
          actionsHeader="修复"
        />
      </CardContent>
    </Card>
  );
}
