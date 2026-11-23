import { BellRing, CalendarClock, NotebookPen, Target, StickyNote } from "lucide-react";
import { Link } from "react-router-dom";

import type { CalendarDay, CalendarEntry } from "@/lib/calendar-api";
import { weekdayLabel } from "@/lib/calendar-month";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { CALENDAR_ENTRY_KIND_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

const KIND_ICON = {
  note: NotebookPen,
  plan: Target,
  agenda: CalendarClock,
  wake: BellRing,
  memo: StickyNote,
} as const;

interface CalendarDayPanelProps {
  day: CalendarDay | null;
  /** 并集视图下要标出条目属于哪个 agent；单 agent 视图里不必重复。 */
  showAgent: boolean;
}

/** 某天的详情：条目按时间排；盈亏没有历史快照，显式说「暂无」而不是显示 0。 */
export function CalendarDayPanel({ day, showAgent }: CalendarDayPanelProps) {
  if (!day) {
    return (
      <Card>
        <CardContent className="p-4 text-sm text-muted-foreground">
          选一天看当天记录。
        </CardContent>
      </Card>
    );
  }

  return (
    <Card className="h-full">
      <CardHeader className="pb-2">
        <CardTitle className="flex items-baseline gap-2 text-sm">
          {day.date}
          <span className="text-[11px] font-normal text-muted-foreground">
            {weekdayLabel(day.date)}
            {day.is_trading_day ? " · 交易日" : " · 休市"}
            {day.estimated ? "（预估）" : ""}
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="text-xs text-muted-foreground">
          {day.pnl === null ? "暂无历史盈亏（待快照表）" : null}
        </div>        {day.entries.length === 0 ? (
          <p className="text-sm text-muted-foreground">这天没有记录。</p>
        ) : (
          <ol className="space-y-2">
            {day.entries.map((entry) => (
              <EntryRow key={entry.id} entry={entry} showAgent={showAgent} />
            ))}
          </ol>
        )}
      </CardContent>
    </Card>
  );
}

function EntryRow({
  entry,
  showAgent,
}: {
  entry: CalendarEntry;
  showAgent: boolean;
}) {
  const Icon = KIND_ICON[entry.kind] ?? StickyNote;
  return (
    <li className="flex gap-2">
      <Icon className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline gap-2">
          <span className="text-sm">{entry.title}</span>
          <span className="ml-auto shrink-0 text-[11px] tabular-nums text-muted-foreground">
            {formatBeijingTime(entry.at)}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
          <Badge variant="outline" className="text-[10px] font-normal">
            {labelOf(CALENDAR_ENTRY_KIND_LABEL, entry.kind)}
          </Badge>
          {entry.status ? <span>{entry.status}</span> : null}
          {showAgent ? (
            <Link
              to={`/me/agents/${entry.agent_id}`}
              className="truncate hover:underline"
            >
              {entry.agent_name}
            </Link>
          ) : null}
        </div>
      </div>
    </li>
  );
}
