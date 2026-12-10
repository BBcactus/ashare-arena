import type { CalendarDay } from "@/lib/calendar-api";
import { groupCalendarEntries } from "@/lib/calendar-cards";
import { weekdayLabel } from "@/lib/calendar-month";
import { changeClass, formatRatioPct, formatSignedAmount } from "@/lib/format";
import { cn } from "@/lib/utils";
import { Card, CardContent } from "@/components/ui/card";
import { CalendarEntryCard } from "@/components/calendar/calendar-entry-card";

interface CalendarDayPanelProps {
  day: CalendarDay | null;
  /** 并集视图下要标出条目属于哪个 agent；单 agent 视图里不必重复。 */
  showAgent: boolean;
  /** 宽屏把日记挪到左栏（月历下面），这里只给窄屏留一份。 */
  noteMovedToLeft?: boolean;
}

/**
 * 某天的详情：一行日期 + 两种口径的盈亏，下面按类型拆卡片。
 *
 * 计划 / 日记 / 日程在前，量大的唤醒垫底且默认折叠；每张卡只铺前几条，
 * 长文在卡内截成「标题 + 摘要」，全文进弹窗（见 `calendar-entry-card.tsx`）。
 */
export function CalendarDayPanel({
  day,
  showAgent,
  noteMovedToLeft,
}: CalendarDayPanelProps) {
  if (!day) {
    return (
      <Card>
        <CardContent className="text-sm text-muted-foreground">
          选一天看当天记录。
        </CardContent>
      </Card>
    );
  }

  const groups = groupCalendarEntries(day.entries);

  return (
    <div className="min-w-0 space-y-3">
      <Card>
        <CardContent className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
          <div className="flex flex-wrap items-baseline gap-2">
            <span className="text-sm font-medium tabular-nums">{day.date}</span>
            <span className="text-[11px] text-muted-foreground">
              {weekdayLabel(day.date)}
              {day.is_trading_day ? " · 交易日" : " · 休市"}
              {day.estimated ? "（预估）" : ""}
            </span>
          </div>
          {day.pnl ? (
            <div className="flex flex-wrap items-center gap-x-5 gap-y-1">
              <PnlRow label="含出入金" amount={day.pnl.amount_net} pct={day.pnl.pct_net} />
              <PnlRow
                label="剔除出入金"
                amount={day.pnl.amount_ex_flow}
                pct={day.pnl.pct_ex_flow}
              />
            </div>
          ) : (
            <span className="text-xs text-muted-foreground">暂无完整账户收益汇总</span>
          )}
        </CardContent>
      </Card>

      {groups.length === 0 ? (
        <Card>
          <CardContent className="text-sm text-muted-foreground">
            这天没有记录。
          </CardContent>
        </Card>
      ) : (
        // lg 起右栏最宽 ~520px：两列会把长文本挤成窄条，单列铺满。
        <div className="grid gap-3 md:grid-cols-2 lg:grid-cols-1">
          {groups.map((group) => (
            <CalendarEntryCard
              key={`${day.date}:${group.key}`}
              group={group}
              showAgent={showAgent}
              className={
                noteMovedToLeft && group.key === "note" ? "lg:hidden" : undefined
              }
            />
          ))}
        </div>
      )}
    </div>
  );
}

/** 一行盈亏：含出入金看账上变动，剔除出入金看交易本身。红涨绿跌。 */
function PnlRow({
  label,
  amount,
  pct,
}: {
  label: string;
  amount: string;
  pct: number | null;
}) {
  const tone = changeClass(amount);
  return (
    <div className="flex items-baseline gap-1.5 text-xs">
      <span className="text-muted-foreground">{label}</span>
      <span className={cn("tabular-nums", tone)}>
        {formatSignedAmount(amount)}
        <span className="ml-1 text-[11px] opacity-80">{formatRatioPct(pct)}</span>
      </span>
    </div>
  );
}
