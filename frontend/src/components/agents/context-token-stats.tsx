import type { ContextTokenUsage } from "@/lib/admin-api";
import { cacheHitRate } from "@/lib/agent-usage";
import { formatChars } from "@/lib/prompt-audit";
import { cn } from "@/lib/utils";

export function ContextTokenStats({ usage, compact = false }: { usage?: ContextTokenUsage | null; compact?: boolean }) {
  const measured = usage?.measured === true || (usage?.measured_runs ?? 0) > 0;
  const hit = measured ? cacheHitRate({ token_input: usage?.input ?? undefined, token_cache_read: usage?.cache_read ?? undefined, token_cache_write: usage?.cache_write ?? undefined }) : null;
  const values = [
    ["输入", measured ? formatChars(usage?.input) : "—", "输入不含缓存"],
    ["输出", measured ? formatChars(usage?.output) : "—", "输出 Token"],
    ["缓存", measured ? formatChars(usage?.cache_read) : "—", `缓存读取；写入 ${measured ? formatChars(usage?.cache_write) : "—"}`],
    ["命中率", hit == null ? "—" : `${(hit * 100).toFixed(1)}%`, "缓存读取 ÷（输入 + 缓存读取 + 缓存写入）"],
  ];
  return <div className={cn("grid gap-x-5 gap-y-3", compact ? "grid-cols-1 gap-y-1" : "grid-cols-2 sm:grid-cols-4")}>
    {values.map(([label, value, hint]) => <div key={label} title={hint} className={compact ? "flex items-center justify-between gap-2 text-xs" : "space-y-1"}>
      <div className="whitespace-nowrap text-xs text-muted-foreground">{label === "命中率" && !compact ? "缓存命中率" : label}</div>
      <div className={cn("whitespace-nowrap tabular-nums", compact ? "text-xs" : "text-lg font-semibold tracking-tight")}>{value}</div>
    </div>)}
  </div>;
}
