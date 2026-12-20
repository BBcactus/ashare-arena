import * as React from "react";
import { Link } from "react-router";
import { Card, CardContent } from "@/components/ui/card";
import { cn } from "@/lib/utils";
import { STATUS_TEXT_CLASS, isStatusTone, type StatusTone } from "./status-badge";

/**
 * 总览 / 健康 / 投递统计的 KPI 卡（设计文档 §4.2）。
 *
 * - 大数字 `text-2xl font-semibold tabular-nums`，单位弱化跟在右边；
 * - `hint` 只写口径（「含 CANCELLED」「为 0 表示无积压」），不写说明书；
 * - `spark` 是预留槽位：本阶段不引图表库，绝不自绘，只有调用方给了节点才渲染；
 * - 带 `href` 时整卡是 `Link`，可键盘聚焦。
 */
export interface KpiDelta {
  readonly value: React.ReactNode;
  readonly tone?: StatusTone | (string & {}) | null;
  readonly label?: React.ReactNode;
}

export interface KpiCardProps {
  readonly label: React.ReactNode;
  readonly value: React.ReactNode;
  readonly unit?: React.ReactNode;
  readonly hint?: React.ReactNode;
  readonly tone?: StatusTone | (string & {}) | null;
  readonly delta?: React.ReactNode | KpiDelta;
  readonly spark?: React.ReactNode;
  readonly href?: string;
  readonly className?: string;
}

function isKpiDelta(value: unknown): value is KpiDelta {
  return (
    typeof value === "object" &&
    value !== null &&
    !React.isValidElement(value) &&
    "value" in value
  );
}

export function KpiCard({
  label,
  value,
  unit,
  hint,
  tone,
  delta,
  spark,
  href,
  className,
}: KpiCardProps) {
  const valueTone = isStatusTone(tone) ? STATUS_TEXT_CLASS[tone] : "text-foreground";

  const deltaNode = (() => {
    if (delta === undefined || delta === null || delta === "") return null;
    if (isKpiDelta(delta)) {
      const deltaTone = isStatusTone(delta.tone)
        ? STATUS_TEXT_CLASS[delta.tone]
        : "text-muted-foreground";
      return (
        <span
          data-slot="kpi-card-delta"
          className={cn(
            "inline-flex shrink-0 items-baseline gap-1 text-xs font-medium tabular-nums",
            deltaTone,
          )}
        >
          {delta.value}
          {delta.label ? <span className="font-normal text-muted-foreground">{delta.label}</span> : null}
        </span>
      );
    }
    return (
      <span
        data-slot="kpi-card-delta"
        className="inline-flex shrink-0 items-baseline gap-1 text-xs font-medium tabular-nums text-muted-foreground"
      >
        {delta}
      </span>
    );
  })();

  const content = (
    <CardContent className="space-y-2">
      <div className="flex items-start justify-between gap-2">
        <p data-slot="kpi-card-label" className="min-w-0 text-xs font-medium text-muted-foreground">
          {label}
        </p>
        {deltaNode}
      </div>
      <div className="flex flex-wrap items-baseline gap-1.5">
        <span
          data-slot="kpi-card-value"
          className={cn(
            "text-2xl font-semibold leading-none tracking-tight tabular-nums",
            valueTone,
          )}
        >
          {value}
        </span>
        {unit ? (
          <span data-slot="kpi-card-unit" className="text-xs text-muted-foreground">
            {unit}
          </span>
        ) : null}
      </div>
      {hint ? (
        <p data-slot="kpi-card-hint" className="text-xs text-muted-foreground">
          {hint}
        </p>
      ) : null}
      {spark ? (
        <div data-slot="kpi-card-spark" className="pt-1">
          {spark}
        </div>
      ) : null}
    </CardContent>
  );

  if (href) {
    return (
      <Link
        to={href}
        data-slot="kpi-card-link"
        className={cn(
          "group block h-full rounded-xl focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2",
          className,
        )}
      >
        <Card
          data-slot="kpi-card"
          className="h-full transition-colors group-hover:border-primary/40 group-focus-visible:border-primary/40"
        >
          {content}
        </Card>
      </Link>
    );
  }

  return (
    <Card data-slot="kpi-card" className={cn("h-full", className)}>
      {content}
    </Card>
  );
}
