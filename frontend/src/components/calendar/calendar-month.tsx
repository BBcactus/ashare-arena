import { calendarPnlValue, type CalendarPnlMode } from "@/lib/calendar-pnl";
import { changeClass, formatRatioPct, formatSignedAmount } from "@/lib/format";
import type { CalendarDay } from "@/lib/calendar-api";
import { monthCells, WEEKDAY_LABELS, weekdayIndex } from "@/lib/calendar-month";
import type { CalendarEntryKind } from "@/lib/labels";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** 条目种类的点色：一眼看出这天是「写了东西」还是「只是排了个时间点」。 */
const KIND_DOT: Record<CalendarEntryKind, string> = {
  owner_agenda: "bg-violet-500",
  note: "bg-muted-foreground/60",
  plan: "bg-primary",
  agenda: "bg-sky-500",
  wake: "bg-amber-500",
  memo: "bg-muted-foreground/30",
};

/** 一格最多画 4 个点，多的靠右侧计数说，不给每格堆一串图标。 */
const MAX_DOTS = 4;

interface CalendarMonthProps {
  showPnl?: boolean;
  pnlMode?: CalendarPnlMode;
  month: string;
  days: CalendarDay[];
  selected: string | null;
  today: string;
  onSelect: (day: string) => void;
}

export function CalendarMonth({
  month,
  showPnl = false,
  pnlMode = "pct",
  days,
  selected,
  today,
  onSelect,
}: CalendarMonthProps) {
  const byDate = new Map(days.map((day) => [day.date, day]));
  const cells = monthCells(month);

  return (
    <div className="space-y-1">
      <div className="grid grid-cols-7 gap-1">
        {WEEKDAY_LABELS.map((label) => (
          <div
            key={label}
            className="pb-1 text-center text-[11px] text-muted-foreground"
          >
            {label}
          </div>
        ))}
      </div>
      <div className="grid grid-cols-7 gap-1">
        {cells.map((cell) => {
          const day = byDate.get(cell.date);
          const pnl = calendarPnlValue(day?.pnl, pnlMode);
          const pnlText =
            pnl === null
              ? "—"
              : pnlMode === "pct"
                ? formatRatioPct(pnl)
                : `¥${formatSignedAmount(pnl)}`;
          const closed = day ? !day.is_trading_day : false;
          const weekend = weekdayIndex(cell.date) >= 5;
          const count = day?.entries.length ?? 0;
          const kinds = day
            ? Array.from(new Set(day.entries.map((entry) => entry.kind)))
            : [];
          return (
            <Button
              key={cell.date}
              type="button"
              variant={selected === cell.date ? "secondary" : "ghost"}
              onClick={() => onSelect(cell.date)}
              className={cn(
                "h-auto min-h-16 flex-col items-stretch justify-start gap-1 rounded-md border p-1.5 text-left font-normal sm:min-h-20",
                (closed || weekend) && "bg-muted/40 text-muted-foreground",
                !cell.inMonth && "opacity-40",
                selected === cell.date && "border-primary",
              )}
            >
              <span className="flex items-center justify-between">
                <span
                  className={cn(
                    "text-xs tabular-nums",
                    cell.date === today &&
                      "rounded-full bg-primary px-1.5 text-primary-foreground",
                  )}
                >
                  {Number(cell.date.split("-")[2])}
                </span>
                {day?.estimated ? (
                  <span
                    className="text-[10px]"
                    title="超出休市表范围，按工作日预估"
                  >
                    ≈
                  </span>
                ) : null}
              </span>
              {showPnl &&
              day &&
              (day.pnl || (day.is_trading_day && cell.date <= today)) ? (
                <span
                  className={cn(
                    "block min-w-0 text-[10px] font-medium leading-tight tabular-nums sm:text-[11px]",
                    changeClass(pnl),
                  )}
                  title={
                    pnl === null
                      ? "暂无权益快照"
                      : `${cell.date} 交易收益（剔除出入金）：${pnlText}`
                  }
                >
                  {pnlText}
                </span>
              ) : null}
              {count > 0 ? (
                <span className="flex items-center gap-1">
                  {kinds.slice(0, MAX_DOTS).map((kind) => (
                    <span
                      key={kind}
                      className={cn("size-1.5 rounded-full", KIND_DOT[kind])}
                    />
                  ))}
                  {count > MAX_DOTS ? (
                    <span className="ml-auto text-[10px] tabular-nums">
                      {count}
                    </span>
                  ) : null}
                </span>
              ) : null}
            </Button>
          );
        })}
      </div>
    </div>
  );
}
