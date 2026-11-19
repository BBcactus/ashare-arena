import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import type { EChartsOption } from "echarts";

import { formatLots, formatPrice } from "@/lib/format";
import type { Depth, DepthLevel } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DOWN_COLOR, UP_COLOR, chartTokens } from "./chart-theme";

interface DepthChartProps {
  depth: Depth;
  className?: string;
}

interface DepthRow {
  label: string;
  qty: number;
  color: string;
}

function buildRows(bids: DepthLevel[], asks: DepthLevel[]): DepthRow[] {
  // 顶部由上到下：卖5 → 卖1 → 买1 → 买5；买红（右侧）、卖绿（左侧）。
  const askRows = [...asks].reverse().map((level, index) => ({
    label: `卖${asks.length - index} ${formatPrice(level.price)}`,
    qty: -level.qty,
    color: DOWN_COLOR,
  }));
  const bidRows = bids.map((level, index) => ({
    label: `买${index + 1} ${formatPrice(level.price)}`,
    qty: level.qty,
    color: UP_COLOR,
  }));
  return [...askRows, ...bidRows];
}

function buildOption(depth: Depth): EChartsOption {
  const tokens = chartTokens();
  const rows = buildRows(depth.bids, depth.asks);

  return {
    animation: false,
    grid: { left: 8, right: 16, top: 8, bottom: 8, containLabel: true },
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "shadow" },
      valueFormatter: (value) => formatLots(Math.abs(Number(value))),
    },
    xAxis: {
      type: "value",
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        color: tokens.muted,
        formatter: (value: number) => formatLots(Math.abs(value)),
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
        data: rows.map((row) => ({
          value: row.qty,
          itemStyle: { color: row.color },
        })),
      },
    ],
  };
}

/** 五档盘口封装：买红向右、卖绿向左。 */
export function DepthChart({ depth, className }: DepthChartProps) {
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
    chart.setOption(buildOption(depth), { notMerge: true });
  }, [depth]);

  return (
    <div
      ref={containerRef}
      className={cn("h-[260px] w-full sm:h-[300px]", className)}
    />
  );
}
