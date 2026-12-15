import { Settings } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { klineSummary } from "@/lib/chart-summary";
import { chartRangeLevels, chartNumber, klineTooltip, klineViewport } from "@/lib/kline-tools";
import { useEffect, useRef, useState } from "react";
import * as echarts from "echarts";
import type {
  EChartsOption,
  SeriesOption,
  MarkLineComponentOption,
} from "echarts";
import type { KlineBar } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DOWN_COLOR, MA_COLORS, UP_COLOR, chartTokens } from "./chart-theme";

type Indicator = "volume" | "amount" | "kdj" | "macd";
const LABELS: Record<Indicator, string> = {
  volume: "成交量",
  amount: "成交额",
  kdj: "KDJ",
  macd: "MACD",
};
function ma(values: number[], n: number) {
  return values.map((_, i) =>
    i < n - 1
      ? "-"
      : values.slice(i - n + 1, i + 1).reduce((a, b) => a + b, 0) / n,
  );
}
export function KlineChart({
  bars,
  fullHistory = false,
  candleLabel = "日K",
  className,
  onLoadMore,
  loadingMore = false,
  hasMore = false,
}: {
  bars: KlineBar[];
  fullHistory?: boolean;
  candleLabel?: string;
  className?: string;
  onLoadMore?: () => void;
  loadingMore?: boolean;
  hasMore?: boolean;
}) {
  const [indicators, setIndicators] = useState<Indicator[]>(() => {
    try {
      const saved = JSON.parse(
        localStorage.getItem("kline-indicators") ?? '["volume","macd"]',
      );
      return Array.isArray(saved)
        ? saved.filter(
            (s): s is Indicator =>
              typeof s === "string" &&
              Object.prototype.hasOwnProperty.call(LABELS, s),
          )
        : ["volume", "macd"];
    } catch {
      return ["volume", "macd"];
    }
  });
  const [showLevels, setShowLevels] = useState(() => {
    try {
      return localStorage.getItem("kline-support-resistance") === "true";
    } catch {
      return false;
    }
  });
  const levelsRef = useRef(showLevels);
  levelsRef.current = showLevels;
  const levelLines = (data: KlineBar[]): MarkLineComponentOption => {
    const levels = chartRangeLevels(data);
    return levels
      ? {
          silent: true,
          symbol: ["none", "none"],
          label: {
            position: "insideEndTop",
            formatter: (p) => `${p.name} ${chartNumber(p.value)}`,
          },
          data: [
            {
              name: "支撑",
              yAxis: levels.support,
              lineStyle: { color: "#22a06b", type: "dashed" },
            },
            {
              name: "压力",
              yAxis: levels.resistance,
              lineStyle: { color: "#f59e0b", type: "dashed" },
            },
          ],
        }
      : { data: [] };
  };
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<echarts.ECharts | null>(null);
  const range = useRef<{ start: string; end: string } | null>(null);
  const previousLatest = useRef<string | null>(null);
  const barsRef = useRef(bars);
  barsRef.current = bars;
  const loadRef = useRef({ onLoadMore, loadingMore, hasMore });
  loadRef.current = { onLoadMore, loadingMore, hasMore };
  useEffect(() => {
    if (!containerRef.current) return;
    const chart = echarts.init(containerRef.current);
    chartRef.current = chart;
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(containerRef.current);
    chart.on("datazoom", () => {
      const opt = chart.getOption() as {
        dataZoom: { start: number; end: number }[];
      };
      const zoom = opt.dataZoom[0];
      const data = barsRef.current;
      if (!zoom || !data.length) return;
      const start = Math.round((zoom.start / 100) * (data.length - 1));
      const end = Math.round((zoom.end / 100) * (data.length - 1));
      range.current = {
        start: data[start].trade_date,
        end: data[end].trade_date,
      };
      if (levelsRef.current)
        chart.setOption(
          {
            series: [
              { id: "price", markLine: levelLines(data.slice(start, end + 1)) },
            ],
          },
          { silent: true },
        );
      const load = loadRef.current;
      if (start < 20 && load.hasMore && !load.loadingMore) {
        load.loadingMore = true;
        load.onLoadMore?.();
      }
    });
    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !bars.length) return;
    const tokens = chartTokens();
    const dates = bars.map((b) => b.trade_date);
    const closes = bars.map((b) => Number(b.close));
    const priceHeight = 280;
    const panelHeight = 100;
    const grid = [
      { left: 60, right: 16, top: 30, height: priceHeight },
      ...indicators.map((_, i) => ({
        left: 60,
        right: 16,
        top: 345 + i * panelHeight,
        height: 70,
      })),
    ];
    const xAxis = grid.map((_, i) => ({
      type: "category" as const,
      gridIndex: i,
      data: dates,
      axisLabel: { show: i === grid.length - 1, color: tokens.muted },
      axisTick: { show: false },
      axisLine: { lineStyle: { color: tokens.grid } },
    }));
    const yAxis = grid.map((_, i) => ({
      type: "value" as const,
      gridIndex: i,
      scale: true,
      splitNumber: i === 0 ? 4 : 2,
      axisLabel: {
        color: tokens.muted,
        formatter: (v: number) =>
          Math.abs(v) >= 1e8
            ? `${(v / 1e8).toFixed(1)}亿`
            : Math.abs(v) >= 1e4
              ? `${(v / 1e4).toFixed(1)}万`
              : Number(v.toFixed(2)).toString(),
      },
      splitLine: { lineStyle: { color: tokens.grid } },
    }));
    const line = (
      name: string,
      data: (number | string)[],
      color: string,
      axis = 0,
    ) => ({
      name,
      type: "line" as const,
      data,
      xAxisIndex: axis,
      yAxisIndex: axis,
      showSymbol: false,
      lineStyle: { width: 1, color },
      itemStyle: { color },
    });
    const series: SeriesOption[] = [
      {
        id: "price",
        name: candleLabel,
        type: "candlestick",
        markLine: showLevels
          ? levelLines(
              bars
                .filter(
                  (bar) =>
                    !range.current ||
                    (bar.trade_date >= range.current.start &&
                      bar.trade_date <= range.current.end),
                )
                .slice(range.current ? -60 : -40),
            )
          : { data: [] },
        data: bars.map((b) => [
          Number(b.open),
          Number(b.close),
          Number(b.low),
          Number(b.high),
        ]),
        itemStyle: {
          color: UP_COLOR,
          color0: DOWN_COLOR,
          borderColor: UP_COLOR,
          borderColor0: DOWN_COLOR,
        },
      },
      line("MA5", ma(closes, 5), MA_COLORS.ma5),
      line("MA10", ma(closes, 10), MA_COLORS.ma10),
      line("MA20", ma(closes, 20), MA_COLORS.ma20),
    ];
    let k = 50,
      d = 50,
      ema12 = closes[0],
      ema26 = closes[0],
      dea = 0;
    const ks: number[] = [],
      ds: number[] = [],
      js: number[] = [],
      difs: number[] = [],
      deas: number[] = [],
      hist: number[] = [];
    bars.forEach((_, i) => {
      const window = bars.slice(Math.max(0, i - 8), i + 1);
      const low = Math.min(...window.map((v) => Number(v.low)));
      const high = Math.max(...window.map((v) => Number(v.high)));
      const rsv = high === low ? 50 : ((closes[i] - low) / (high - low)) * 100;
      k = (k * 2) / 3 + rsv / 3;
      d = (d * 2) / 3 + k / 3;
      ks.push(k);
      ds.push(d);
      js.push(3 * k - 2 * d);
      ema12 += ((closes[i] - ema12) * 2) / 13;
      ema26 += ((closes[i] - ema26) * 2) / 27;
      const dif = ema12 - ema26;
      dea += ((dif - dea) * 2) / 10;
      difs.push(dif);
      deas.push(dea);
      hist.push((dif - dea) * 2);
    });
    indicators.forEach((id, i) => {
      const axis = i + 1;
      if (id === "kdj")
        series.push(
          line("K", ks, MA_COLORS.ma5, axis),
          line("D", ds, MA_COLORS.ma10, axis),
          line("J", js, MA_COLORS.ma20, axis),
        );
      else if (id === "macd") {
        series.push(
          line("DIF", difs, MA_COLORS.ma5, axis),
          line("DEA", deas, MA_COLORS.ma10, axis),
          {
            name: "MACD",
            type: "bar",
            xAxisIndex: axis,
            yAxisIndex: axis,
            data: hist.map((v) => ({
              value: v,
              itemStyle: { color: v >= 0 ? UP_COLOR : DOWN_COLOR },
            })),
          },
        );
      } else
        series.push({
          name: LABELS[id],
          type: "bar",
          xAxisIndex: axis,
          yAxisIndex: axis,
          data: bars.map((b) => ({
            value:
              id === "volume"
                ? b.volume
                : b.amount === "" || b.amount == null
                  ? null
                  : Number(b.amount),
            itemStyle: {
              color: Number(b.close) >= Number(b.open) ? UP_COLOR : DOWN_COLOR,
            },
          })),
        });
    });
    const { start, end } = klineViewport(dates, range.current, previousLatest.current)!;
    range.current = { start, end };
    previousLatest.current = dates[dates.length - 1];
    const startPercent =
      dates.length <= 1 ? 0 : (dates.indexOf(start) / (dates.length - 1)) * 100;
    const endPercent =
      dates.length <= 1 ? 100 : (dates.indexOf(end) / (dates.length - 1)) * 100;
    chart.setOption(
      {
        animation: false,
        grid,
        xAxis,
        yAxis,
        series,
        legend: {
          top: 0,
          data: ["MA5", "MA10", "MA20"],
          textStyle: { color: tokens.muted },
        },
        tooltip: {
          trigger: "axis",
          axisPointer: { type: "cross" },
          confine: true,
          formatter: (params: unknown) =>
            klineTooltip(
              (Array.isArray(params) ? params : [params]) as Parameters<
                typeof klineTooltip
              >[0],
            ),
        },
        axisPointer: { link: [{ xAxisIndex: "all" }], label: { precision: 2 } },
        graphic: indicators.map((id, i) => ({
          type: "text",
          left: 64,
          top: 326 + i * panelHeight,
          style: { text: LABELS[id], fill: tokens.muted, fontSize: 11 },
        })),
        dataZoom: [
          {
            type: "inside",
            xAxisIndex: grid.map((_, i) => i),
            start: startPercent,
            end: endPercent,
            filterMode: "filter",
          },
          {
            type: "slider",
            xAxisIndex: grid.map((_, i) => i),
            start: startPercent,
            end: endPercent,
            bottom: 4,
            height: 22,
          },
        ],
      } as EChartsOption,
      { notMerge: true },
    );
    chart.resize();
  }, [bars, indicators, showLevels, candleLabel]);
  return (
    <div className={cn("min-w-0 w-full", className)}>
      <div className="mb-2 flex items-center justify-end gap-2">
        {bars[bars.length - 1]?.is_final === false ? (
          <span className="text-xs text-muted-foreground">{bars[bars.length - 1].trade_date} · 盘中未收盘</span>
        ) : null}
        <Popover>
          <PopoverTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label="图表工具设置"
            >
              <Settings className="size-4" />
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" className="w-64 space-y-4">
            <div className="space-y-3 text-xs">
              <h3 className="font-semibold">副图显示</h3>
              {(Object.keys(LABELS) as Indicator[]).map((id) => (
                <label key={id} className="flex items-center gap-1">
                  <input
                    type="checkbox"
                    checked={indicators.includes(id)}
                    onChange={(e) => {
                      const next = e.target.checked
                        ? [...indicators, id]
                        : indicators.filter((v) => v !== id);
                      setIndicators(next);
                      try {
                        localStorage.setItem(
                          "kline-indicators",
                          JSON.stringify(next),
                        );
                      } catch {
                        /* storage unavailable */
                      }
                    }}
                  />
                  {LABELS[id]}
                </label>
              ))}
            </div>
            <div className="space-y-2 border-t pt-3 text-xs">
              <h3 className="font-semibold">分析工具</h3>
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={showLevels}
                  onChange={(event) => {
                    setShowLevels(event.target.checked);
                    try {
                      localStorage.setItem(
                        "kline-support-resistance",
                        String(event.target.checked),
                      );
                    } catch {
                      /* storage unavailable */
                    }
                  }}
                />
                自动支撑 / 压力位
              </label>
              <p className="text-muted-foreground">
                取当前视窗最近 60 根的最高、最低价作为参考边界。
              </p>
            </div>
          </PopoverContent>
        </Popover>
      </div>
      <div
        ref={containerRef}
        role="img"
        aria-label={klineSummary(bars, candleLabel)}
        className="w-full"
        style={{ height: 370 + indicators.length * 100 }}
      />
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>
          默认 40 根 · 拖动查看历史，滚轮缩放 ·{" "}
          {fullHistory ? "已加载全部" : "已加载"} {bars.length} 根
        </span>
        {onLoadMore ? (
          <button
            type="button"
            className="hover:underline disabled:opacity-50"
            disabled={loadingMore || !hasMore}
            onClick={onLoadMore}
          >
            {loadingMore
              ? "加载历史中…"
              : hasMore
                ? "加载更早历史"
                : "已到最早数据"}
          </button>
        ) : null}
      </div>
    </div>
  );
}
