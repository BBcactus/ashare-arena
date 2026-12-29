import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import { MA_COLORS, chartTokens } from "@/components/charts/chart-theme";
import { formatRatioPct, toNumber } from "@/lib/format";
import type { SectorProfilePoint } from "@/lib/types";
import { EmptyState } from "@/components/market/data-state";

export function SectorShareChart({ history, average }: { history: SectorProfilePoint[]; average: number | null }) {
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!root.current || !history.some((point) => toNumber(point.share) != null)) return;
    const chart = echarts.init(root.current);
    const tokens = chartTokens();
    chart.setOption({
      animation: false,
      grid: { left: 8, right: 12, top: 18, bottom: 8, containLabel: true },
      tooltip: {
        trigger: "axis", confine: true, renderMode: "richText",
        axisPointer: { type: "cross" },
        valueFormatter: (value: unknown) => formatRatioPct(value == null ? null : Number(value), 2, false),
      },
      xAxis: {
        type: "category", boundaryGap: false, data: history.map((point) => point.trade_date),
        axisLine: { lineStyle: { color: tokens.grid } }, axisTick: { show: false },
        axisLabel: { color: tokens.muted, fontSize: 10, hideOverlap: true, formatter: (day: string) => day.slice(5) },
      },
      yAxis: {
        type: "value", scale: true, splitNumber: 3,
        min: (range: { min: number; max: number }) => Math.max(0, range.min - (range.max - range.min || Math.abs(range.min) || 0.0001) * 0.2),
        max: (range: { min: number; max: number }) => range.max + (range.max - range.min || Math.abs(range.max) || 0.0001) * 0.2,
        axisLabel: { color: tokens.muted, fontSize: 10, formatter: (value: number) => formatRatioPct(value, 2, false) },
        splitLine: { lineStyle: { color: tokens.grid, type: "dashed" } },
      },
      series: [{
        name: "成交额占比", type: "line", smooth: 0.2, connectNulls: false,
        showSymbol: history.length === 1, symbol: "circle", symbolSize: 6,
        data: history.map((point) => toNumber(point.share)),
        lineStyle: { width: 2.5, color: MA_COLORS.ma10 }, itemStyle: { color: MA_COLORS.ma10 },
        areaStyle: { color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: MA_COLORS.ma10 }, { offset: 1, color: "transparent" },
        ]), opacity: 0.22 },
        markLine: average == null ? undefined : {
          silent: true, symbol: "none", lineStyle: { color: MA_COLORS.ma5, type: "dashed", width: 1 },
          label: { formatter: "区间均值", position: "insideEndTop", fontSize: 10 },
          data: [{ yAxis: average }],
        },
      }],
    });
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(root.current);
    return () => { observer.disconnect(); chart.dispose(); };
  }, [history, average]);
  return history.some((point) => toNumber(point.share) != null)
    ? <div ref={root} role="img" aria-label="成交额占比趋势图" className="h-44 w-full min-w-0" />
    : <EmptyState message="暂无成交额占比记录" />;
}
