/**
 * 统计归因摘要（只读）：后端已按样本量标注 insufficient/preliminary/ok 并给出
 * 简洁可行动的 summary 行；这里只渲染，不把 1–2 笔说成结论。
 */
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { sampleStatusLabel } from "@/lib/journal-model";
import type { JournalStatsFact } from "@/lib/journal-types";

export function JournalStatsSummary({
  stats,
}: {
  readonly stats: JournalStatsFact;
}) {
  return (
    <Card data-slot="journal-stats">
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-sm">统计归因</CardTitle>
          <span className="text-xs text-muted-foreground">
            按 {stats.by} · 最少样本 {stats.min_sample} 笔 · 共 {stats.total} 条日志
          </span>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        <ul className="space-y-1 text-sm">
          {stats.summary.map((line) => (
            <li key={line} className="break-words">
              {line}
            </li>
          ))}
        </ul>
        {stats.groups.length > 0 ? (
          <div className="flex flex-wrap gap-1">
            {stats.groups.slice(0, 12).map((group) => (
              <Badge
                key={group.key}
                variant={group.sample_status === "ok" ? "default" : "outline"}
                className="text-[10px] font-normal"
              >
                {group.key} · n={group.count} · {sampleStatusLabel(group.sample_status)}
              </Badge>
            ))}
          </div>
        ) : null}
        {stats.notes.length > 0 ? (
          <ul className="list-disc space-y-0.5 pl-4 text-xs text-muted-foreground">
            {stats.notes.map((note) => (
              <li key={note} className="break-words">
                {note}
              </li>
            ))}
          </ul>
        ) : null}
      </CardContent>
    </Card>
  );
}
