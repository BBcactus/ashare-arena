import { Card, CardContent } from "@/components/ui/card";
import { formatRatioPct } from "@/lib/format";
import type { EmotionFact } from "@/lib/types";
import { cn } from "@/lib/utils";

const SENTIMENT_STYLE: Record<string, string> = {
  高潮: "bg-[#e64545] text-white",
  修复: "bg-[#e64545]/15 text-[#e64545]",
  震荡: "bg-muted text-muted-foreground",
  退潮: "bg-[#0aa869]/15 text-[#0aa869]",
  冰点: "bg-[#0aa869] text-white",
  unknown: "bg-muted text-muted-foreground",
};

const METRIC_ITEMS: { key: string; label: string; hint: string }[] = [
  { key: "zt_growth", label: "涨停环比", hint: "对比上一交易日" },
  { key: "ladder_health", label: "连板率", hint: "2 板及以上占涨停" },
  { key: "height", label: "空间高度", hint: "最高板 / 5" },
  { key: "seal_strength", label: "封板强度", hint: "封单额 / 流通市值" },
  { key: "break_heat", label: "炸板热度", hint: "炸板 / 涨停" },
  { key: "loss_heat", label: "亏钱效应", hint: "跌停 / 涨停" },
];

function num(value: string | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function Meter({ value }: { value: number | null }) {
  const width = value === null ? 0 : Math.min(100, Math.max(0, value * 100));
  return (
    <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
      <div
        className="h-full rounded-full bg-[#007aff] transition-[width]"
        style={{ width: `${width}%` }}
      />
    </div>
  );
}

export function EmotionSummary({ fact, gap }: { fact: EmotionFact | null; gap: string | null }) {
  if (!fact) {
    return (
      <Card>
        <CardContent className="p-4 text-sm text-muted-foreground">
          情绪数据暂不可用：{gap ?? "上游未返回"}
        </CardContent>
      </Card>
    );
  }
  const metrics = METRIC_ITEMS.map((item) => ({
    ...item,
    value: num(fact.metrics?.[item.key]),
    display:
      item.key === "zt_growth"
        ? formatRatioPct(fact.metrics?.zt_growth ?? null, 1)
        : fact.metrics?.[item.key] == null
          ? "-"
          : `${(num(fact.metrics[item.key])! * 100).toFixed(0)}`,
  }));
  return (
    <Card>
      <CardContent className="p-3 sm:p-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex items-center gap-3">
            <span
              className={cn(
                "rounded-md px-3 py-1.5 text-lg font-semibold",
                SENTIMENT_STYLE[fact.sentiment] ?? SENTIMENT_STYLE.unknown,
              )}
            >
              {fact.sentiment === "unknown" ? "待判" : fact.sentiment}
            </span>
            <div className="text-xs text-muted-foreground">
              <div>{fact.trade_date}</div>
              <div>最高 {fact.max_board} 板 · 晋级率 {formatRatioPct(fact.promote_rate, 0)}</div>
            </div>
          </div>
          <div className="grid grid-cols-2 gap-x-6 gap-y-1 text-sm sm:grid-cols-4">
            <div>
              <div className="text-xs text-muted-foreground">涨停</div>
              <div className="font-semibold tabular-nums text-up">{fact.zt_count}</div>
            </div>
            <div>
              <div className="text-xs text-muted-foreground">炸板</div>
              <div className="font-semibold tabular-nums">{fact.zb_count}</div>
            </div>
            <div>
              <div className="text-xs text-muted-foreground">跌停</div>
              <div className="font-semibold tabular-nums text-down">{fact.dt_count}</div>
            </div>
            <div>
              <div className="text-xs text-muted-foreground">打板溢价</div>
              <div className="font-semibold tabular-nums">{formatRatioPct(fact.premium_avg, 2)}</div>
            </div>
          </div>
        </div>

        <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
          {metrics.map((item) => (
            <div key={item.key} className="space-y-1" title={item.hint}>
              <div className="flex items-baseline justify-between gap-1">
                <span className="text-xs text-muted-foreground">{item.label}</span>
                <span className="text-xs font-medium tabular-nums">{item.display}</span>
              </div>
              <Meter value={item.key === "zt_growth" ? null : item.value} />
            </div>
          ))}
        </div>

        {fact.warnings.length > 0 && (
          <ul className="mt-3 space-y-0.5 text-xs text-muted-foreground">
            {fact.warnings.map((warning) => (
              <li key={warning}>· {warning}</li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
