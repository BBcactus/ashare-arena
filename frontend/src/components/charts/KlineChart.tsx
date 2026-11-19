import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import type { EChartsOption } from "echarts";

import type { KlineBar } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DOWN_COLOR, MA_COLORS, UP_COLOR, chartTokens } from "./chart-theme";

interface KlineChartProps {
  bars: KlineBar[];
  className?: string;
}

/** 简单均线（数据不足窗口期填 "-"，不画假点）。 */
function movingAverage(
  closes: number[],
  window: number
): Array<number | string> {
  return closes.map((_, index) => {
    if (index < window - 1) return "-";
    let sum = 0;
    for (let i = index - window + 1; i <= index; i += 1) sum += closes[i];
    return Number((sum / window).toFixed(2));
  });
}

function buildOption(bars: KlineBar[]): EChartsOption {
  const tokens = chartTokens();
  const dates = bars.map((bar) => bar.trade_date);
  const closes = bars.map((bar) => Number(bar.close));
  const candles: [number, number, number, number][] = bars.map((bar) => [
    Number(bar.open),
    Number(bar.close),
    Number(bar.low),
    Number(bar.high),
  ]);

  const maOption = (name: string, window: number, color: string) => ({
    type: "line" as const,
    name,
    data: movingAverage(closes, window),
    showSymbol: false,
    smooth: true,
    lineStyle: { width: 1, color },
    itemStyle: { color },
  });

  return {
    animation: false,
    grid: { left: 8, right: 8, top: 28, bottom: 8, containLabel: true },
    legend: {
      top: 0,
      itemWidth: 12,
      itemHeight: 8,
      textStyle: { color: tokens.muted },
      data: ["MA5", "MA10", "MA20"],
    },
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "cross" },
    },
    xAxis: {
      type: "category",
      data: dates,
      boundaryGap: true,
      axisLine: { lineStyle: { color: tokens.grid } },
      axisTick: { show: false },
      axisLabel: {
        color: tokens.muted,
        formatter: (value: string) => value.slice(5),
      },
      splitLine: { show: false },
    },
    yAxis: {
      type: "value",
      scale: true,
      axisLine: { show: false },
      axisLabel: { color: tokens.muted },
      splitLine: { lineStyle: { color: tokens.grid } },
    },
    series: [
      {
        type: "candlestick",
        name: "日K",
        data: candles,
        itemStyle: {
          color: UP_COLOR,
          color0: DOWN_COLOR,
          borderColor: UP_COLOR,
          borderColor0: DOWN_COLOR,
        },
      },
      maOption("MA5", 5, MA_COLORS.ma5),
      maOption("MA10", 10, MA_COLORS.ma10),
      maOption("MA20", 20, MA_COLORS.ma20),
    ],
  };
}

/** K 线图封装：业务组件只传 bars，不写 option。 */
export function KlineChart({ bars, className }: KlineChartProps) {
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
    if (!chart || bars.length === 0) return;
    chart.setOption(buildOption(bars), { notMerge: true });
  }, [bars]);

  return (
    <div
      ref={containerRef}
      className={cn("h-[320px] w-full sm:h-[360px]", className)}
    />
  );
}
