import * as React from "react";
import { cn } from "@/lib/utils";

/**
 * 完整性/覆盖率进度条（设计文档 §4.2）。
 * 默认带 85% 基线标线，表示「这条线是合格基线」而不是目标装饰。
 */

export const PROGRESS_BASELINE_PCT = 85;

export interface ProgressMeterProps {
  readonly value: number;
  readonly max: number;
  readonly label: React.ReactNode;
  readonly baselinePct?: number;
  readonly className?: string;
}

function roundPct(value: number): number {
  return Math.round(value * 10) / 10;
}

function formatNumber(value: number): string {
  if (!Number.isFinite(value)) return "0";
  return Number.isInteger(value) ? String(value) : String(Math.round(value * 100) / 100);
}

export function ProgressMeter({
  value,
  max,
  label,
  baselinePct = PROGRESS_BASELINE_PCT,
  className,
}: ProgressMeterProps) {
  const labelId = React.useId();
  const safeMax = Number.isFinite(max) && max > 0 ? max : 0;
  const safeValue = Number.isFinite(value) ? Math.max(0, Math.min(value, safeMax)) : 0;
  const pct = safeMax > 0 ? roundPct((safeValue / safeMax) * 100) : 0;
  const baseline = Math.max(0, Math.min(100, baselinePct));

  return (
    <div data-slot="progress-meter" className={cn("space-y-1.5", className)}>
      <div className="flex flex-wrap items-baseline justify-between gap-2 text-xs">
        <span id={labelId} className="font-medium text-foreground">
          {label}
        </span>
        <span className="font-mono tabular-nums text-muted-foreground">
          {formatNumber(safeValue)} / {formatNumber(safeMax)}（{formatNumber(pct)}%）
        </span>
      </div>
      <div
        role="progressbar"
        aria-labelledby={labelId}
        aria-valuemin={0}
        aria-valuemax={safeMax}
        aria-valuenow={safeValue}
        aria-valuetext={`${formatNumber(pct)}%`}
        className="relative h-2 w-full overflow-hidden rounded-full bg-muted"
      >
        <div
          data-slot="progress-fill"
          className="h-full rounded-full bg-primary"
          style={{ width: `${pct}%` }}
        />
        <span
          data-slot="progress-baseline"
          aria-hidden="true"
          title={`基线 ${formatNumber(baseline)}%`}
          className="absolute inset-y-0 w-px bg-foreground/50"
          style={{ left: `${baseline}%` }}
        />
      </div>
      <span className="sr-only">基线 {formatNumber(baseline)}%</span>
    </div>
  );
}
