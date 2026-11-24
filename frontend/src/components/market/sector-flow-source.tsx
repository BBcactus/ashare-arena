import { Badge } from "@/components/ui/badge";
import {
  localCoverageNote,
  reconcileNote,
  sectorFlowStamp,
  sectorFlowStampTitle,
} from "@/lib/sector-flow";
import { formatBeijingTime } from "@/lib/time";
import type { SectorFlowFact } from "@/lib/types";
import { cn } from "@/lib/utils";

interface SectorFlowSourceProps {
  fact?: SectorFlowFact | null;
  /** `ToolResult.as_of`：上游实时口径（老后端盘中直连东财）用它显示时点。 */
  asOf?: string | null;
  /** 迷你模式（首页卡片）：只出来源徽标，不带覆盖与对拍小字。 */
  compact?: boolean;
  className?: string;
}

/**
 * 板块资金来源：本地实时 / 上游（+ 本地覆盖、收盘后对拍）。
 *
 * 中性色徽标，不做警示红——「本地算」是正常口径，不是降级告警。时点由 `@/lib/time` 出口
 * 格式化（本地取快照时点、上游日频取 `trade_date`、上游实时取响应 as_of），不切字符串。
 */
export function SectorFlowSource({
  fact,
  asOf,
  compact = false,
  className,
}: SectorFlowSourceProps) {
  const stamp = sectorFlowStamp(fact, asOf);
  if (!stamp) return null;
  const when = stamp.day ?? formatBeijingTime(stamp.clockIso, { fallback: "" });
  const coverage = localCoverageNote(fact);
  const reconcile = reconcileNote(fact);

  return (
    <div
      className={cn(
        "flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-muted-foreground",
        className,
      )}
    >
      <Badge
        variant="outline"
        className="shrink-0 border-border/70 px-1.5 py-0 font-normal leading-4"
        title={sectorFlowStampTitle(fact) ?? undefined}
      >
        {stamp.label}
        {when ? ` · ${when}` : ""}
      </Badge>
      {compact ? null : coverage ? <span>{coverage}</span> : null}
      {compact || !reconcile ? null : (
        <span title={`对拍交易日 ${fact?.reconcile?.trade_date ?? ""}`}>
          {reconcile}
        </span>
      )}
    </div>
  );
}
