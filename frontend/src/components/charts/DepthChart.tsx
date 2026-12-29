import { useEffect, useRef, useState } from "react";
import * as echarts from "echarts";
import type { EChartsOption } from "echarts";

import { depthSummary } from "@/lib/chart-summary";
import { formatAmount, formatLots, formatPrice } from "@/lib/format";
import type { Depth, DepthLevel } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DOWN_COLOR, UP_COLOR, chartTokens } from "./chart-theme";

interface DepthChartProps {
  depth: Depth;
  className?: string;
}

interface DepthRow {
  label: string;
  value: number;
  color: string;
}

type DisplayMode = "lots" | "amount";

function buildRows(
  bids: DepthLevel[],
  asks: DepthLevel[],
  mode: DisplayMode,
): DepthRow[] {
  // 买卖档统一从零向右，顶部由卖5到卖1、买1到买5。
  const askRows = [...asks].reverse().map((level, index) => ({
    label: `卖${asks.length - index} ${formatPrice(level.price)}`,
    value: mode === "lots" ? level.qty : Number(level.price) * level.qty,
    color: DOWN_COLOR,
  }));
  const bidRows = bids.map((level, index) => ({
    label: `买${index + 1} ${formatPrice(level.price)}`,
    value: mode === "lots" ? level.qty : Number(level.price) * level.qty,
    color: UP_COLOR,
  }));
  return [...askRows, ...bidRows];
}

function formatValue(value: number, mode: DisplayMode) {
  return mode === "lots" ? formatLots(value) : formatAmount(value);
}

function buildOption(depth: Depth, mode: DisplayMode): EChartsOption {
  const tokens = chartTokens();
  const rows = buildRows(depth.bids, depth.asks, mode);

  return {
    animation: false,
    grid: { left: 8, right: 16, top: 8, bottom: 8, containLabel: true },
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "shadow" },
      valueFormatter: (value) => formatValue(Number(value), mode),
    },
    xAxis: {
      type: "value",
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        color: tokens.muted,
        formatter: (value: number) => formatValue(value, mode),
      },
      splitLine: { lineStyle: { color: tokens.grid } },
    },
    yAxis: {
      type: "category",
      inverse: true,
      data: rows.map((row) => row.label),
      axisLine: { lineStyle: { color: tokens.grid } },
      axisTick: { show: false },
      axisLabel: { color: tokens.muted },
    },
    series: [
      {
        type: "bar",
        name: "委托量",
        barWidth: "60%",
        label: {
          show: true,
          position: "insideLeft",
          color: tokens.muted,
          fontSize: 10,
          formatter: (params) => formatValue(Number(params.value), mode),
        },
        data: rows.map((row) => ({
          value: row.value,
          itemStyle: { color: row.color },
        })),
      },
    ],
  };
}

/** 五档盘口：买卖委托均从零向右，并可切换手数和金额。 */
export function DepthChart({ depth, className }: DepthChartProps) {
  const [mode, setMode] = useState<DisplayMode>("lots");
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<ReturnType<typeof echarts.init> | null>(null);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const chart = echarts.init(container);
    chartRef.current = chart;

    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(container);

    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.setOption(buildOption(depth, mode), { notMerge: true });
  }, [depth, mode]);

  return (
    <div className={className}>
      <div
        role="group"
        aria-label="盘口显示单位"
        className="mb-2 flex justify-end gap-1"
      >
        {(
          [
            ["lots", "手数"],
            ["amount", "金额"],
          ] as const
        ).map(([value, label]) => (
          <button
            key={value}
            type="button"
            aria-pressed={mode === value}
            onClick={() => setMode(value)}
            className={cn(
              "rounded-md border px-2.5 py-1 text-xs transition-colors",
              mode === value
                ? "border-primary bg-primary text-primary-foreground"
                : "border-input bg-background text-muted-foreground hover:bg-accent hover:text-accent-foreground",
            )}
          >
            {label}
          </button>
        ))}
      </div>
      <div
        ref={containerRef}
        role="img"
        aria-label={depthSummary(depth)}
        className="h-[260px] w-full sm:h-[300px]"
      />
    </div>
  );
}
