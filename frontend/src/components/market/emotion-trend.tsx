import { useState } from "react";
import {
  CardTitle,
  Card,
  CardContent,
  CardHeaderRow,
} from "@/components/ui/card";
import { ErrorState, EmptyState } from "@/components/market/data-state";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import { useBoardHistory, useEmotion } from "@/lib/queries";
import { Skeleton } from "@/components/ui/skeleton";
import {
  DOWN_COLOR,
  UP_COLOR,
  ZB_COLOR,
} from "@/components/charts/chart-theme";
import { formatRatioPct } from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import type { EmotionPoint } from "@/lib/types";
const SERIES = [
  { key: "zt_count", color: UP_COLOR, label: "涨停" },
  { key: "zb_count", color: ZB_COLOR, label: "炸板" },
  { key: "dt_count", color: DOWN_COLOR, label: "跌停" },
] as const;
/** 历史走势叠加最新三池统计；悬停可读每一个交易日。 */
export function EmotionTrend() {
  const history = useBoardHistory();
  const live = useEmotion();
  const [hovered, setHovered] = useState<number | null>(null);
  const points: EmotionPoint[] = [...(history.data?.fact?.emotion ?? [])];
  const current = live.data?.fact;
  if (current) {
    const point = {
      trade_date: current.trade_date,
      zt_count: current.zt_count,
      zb_count: current.zb_count,
      dt_count: current.dt_count,
      zb_rate: current.zb_rate,
      max_board: current.max_board,
      sentiment: current.sentiment,
    };
    const index = points.findIndex((p) => p.trade_date === current.trade_date);
    if (index >= 0) points[index] = point;
    else points.push(point);
  }
  points.sort((a, b) => a.trade_date.localeCompare(b.trade_date));
  if (history.isPending && !current)
    return <Skeleton className="h-40 w-full" />;
  if (history.error && !points.length)
    return (
      <ErrorState
        message={marketLoadErrorMessage("emotion")}
        onRetry={() => void history.refetch()}
      />
    );
  if (!points.length)
    return (
      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">情绪趋势</CardTitle>
        </CardHeaderRow>
        <CardContent>
          <EmptyState message="暂无情绪历史" />
        </CardContent>
      </Card>
    );
  const width = 320,
    height = 96;
  const max = Math.max(
    1,
    ...points.flatMap((point) =>
      SERIES.map((series) => point[series.key] ?? 0),
    ),
  );
  const step = points.length > 1 ? width / (points.length - 1) : width;
  const y = (value: number) => height - (value / max) * (height - 8) - 4;
  const path = (key: "zt_count" | "zb_count" | "dt_count") => {
    let connected = false;
    return points
      .map((point, i) => {
        const value = point[key];
        if (value == null) {
          connected = false;
          return "";
        }
        const command = connected ? "L" : "M";
        connected = true;
        return `${command}${(i * step).toFixed(1)},${y(value).toFixed(1)}`;
      })
      .join(" ");
  };
  const index =
    hovered === null ? points.length - 1 : Math.min(hovered, points.length - 1);
  const active = points[index];
  const summary = `${active.trade_date} · 涨停 ${active.zt_count ?? "—"} / 炸板 ${active.zb_count ?? "—"} / 跌停 ${active.dt_count ?? "—"} · 炸板率 ${formatRatioPct(active.zb_rate, 2, false)}`;
  return (
    <Card size="sm">
      <CardHeaderRow>
        <CardTitle className="text-sm">情绪趋势</CardTitle>
        <div className="flex gap-2 text-[11px] text-muted-foreground">
          {SERIES.map((s) => (
            <span key={s.key} className="flex items-center gap-1">
              <span
                className="h-1.5 w-3 rounded-sm"
                style={{ background: s.color }}
              />
              {s.label}
            </span>
          ))}
        </div>
      </CardHeaderRow>
      <CardContent scroll className="space-y-2">
        <div
          className="relative"
          onPointerMove={(event) => {
            const rect = event.currentTarget.getBoundingClientRect();
            setHovered(
              Math.max(
                0,
                Math.min(
                  points.length - 1,
                  Math.round(
                    ((event.clientX - rect.left) / rect.width) *
                      (points.length - 1),
                  ),
                ),
              ),
            );
          }}
          onPointerLeave={() => setHovered(null)}
        >
          <svg
            role="img"
            aria-label="情绪趋势，悬停查看交易日统计"
            viewBox={`0 0 ${width} ${height}`}
            className="h-24 w-full"
            preserveAspectRatio="none"
          >
            {SERIES.map((s) => (
              <path
                key={s.key}
                d={path(s.key)}
                fill="none"
                stroke={s.color}
                strokeWidth="1.5"
              />
            ))}
            {hovered !== null ? (
              <>
                <line
                  x1={index * step}
                  x2={index * step}
                  y1={0}
                  y2={height}
                  className="stroke-muted-foreground/40"
                  strokeDasharray="3 3"
                />
                {SERIES.map((s) =>
                  active[s.key] == null ? null : (
                    <circle
                      key={s.key}
                      cx={index * step}
                      cy={y(active[s.key]!)}
                      r={2.5}
                      fill={s.color}
                    />
                  ),
                )}
              </>
            ) : null}
          </svg>
          {hovered !== null ? (
            <div className="pointer-events-none absolute left-1 top-1 rounded border bg-popover px-2 py-1 text-[10px] shadow">
              <div>{active.trade_date}</div>
              {SERIES.map((s) => (
                <div key={s.key}>
                  {s.label}：{active[s.key] ?? "—"}
                </div>
              ))}
              <div>炸板率：{formatRatioPct(active.zb_rate, 2, false)}</div>
            </div>
          ) : null}
        </div>
        <p className="text-[11px] text-muted-foreground">{summary}</p>
        {live.data?.as_of ? (
          <p className="text-[10px] text-muted-foreground">
            统计更新 {formatBeijingTime(live.data.as_of, { date: true })}
          </p>
        ) : null}
        {live.error ? (
          <p className="text-[10px] text-destructive">实时统计暂不可用</p>
        ) : null}
      </CardContent>
    </Card>
  );
}
