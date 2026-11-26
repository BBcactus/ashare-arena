import { CardTitle, Card, CardContent, CardHeader } from "@/components/ui/card";
import type { WeatherCell } from "@/lib/types";
import { cn } from "@/lib/utils";

const STATE_STYLE: Record<WeatherCell["state"], string> = {
  good: "border-l-[#e64545] text-up",
  mid: "border-l-muted-foreground/40",
  bad: "border-l-[#0aa869] text-down",
};

export function WeatherGrid({ cells }: { cells: WeatherCell[] }) {
  if (cells.length === 0) return null;
  return (
    <Card size="auto">
      <CardHeader>
        <CardTitle className="text-sm">今日天气</CardTitle>
      </CardHeader>
      <CardContent scroll={false} className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-3">
        {cells.map((cell) => (
          <div
            key={cell.key}
            className={cn("rounded-md border border-l-2 bg-card px-2 py-1.5", STATE_STYLE[cell.state])}
            title={cell.hint}
          >
            <div className="text-xs text-muted-foreground">{cell.label}</div>
            <div className="text-sm font-semibold tabular-nums">{cell.value}</div>
          </div>
        ))}
      </CardContent>
    </Card>
  );
}
