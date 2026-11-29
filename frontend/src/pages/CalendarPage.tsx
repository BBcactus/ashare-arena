import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";

import { CalendarDayPanel } from "@/components/calendar/calendar-day-panel";
import { CalendarMonth } from "@/components/calendar/calendar-month";
import { OwnerEntryDialog } from "@/components/calendar/owner-entry-dialog";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { monthLabel, monthOf, monthRange, shiftMonth } from "@/lib/calendar-month";
import { useCalendar } from "@/lib/calendar-queries";
import { beijingToday } from "@/lib/time";
import { useMyAgents } from "@/lib/user-queries";

interface CalendarPageProps {
  /** 固定只看某个 agent（agent 详情页的「日历」tab）；省略 = 页面顶部可切「全部 / 某个」。 */
  agentId?: AgentId;
}

/**
 * 日历：一天一格，看「这天 agent 做了什么」。
 *
 * 数字只来自已有记录（笔记 / 计划 / 日程 / 唤醒），盈亏暂无历史快照——
 * 所以本片不画收益曲线，只保留一天的条目。
 */
export function CalendarPage({ agentId }: CalendarPageProps) {
  const today = beijingToday();
  const [month, setMonth] = useState(() => monthOf(today));
  const [selected, setSelected] = useState<string | null>(null);
  const [agentFilter, setAgentFilter] = useState<string | null>(null);

  const fixed = agentId !== undefined;
  const effectiveAgent = fixed ? agentId : agentFilter;
  const range = monthRange(month);
  const calendar = useCalendar(range.from, range.to, effectiveAgent);
  const agents = useMyAgents(1, 100, "");
  const allAgents = agents.data?.items ?? [];
  const agentItems = fixed ? [] : allAgents;
  // 「留一件事」要落在我名下的某个 agent 上：固定页只给那一个，否则给当前筛选/全部
  const entryTargets = fixed
    ? allAgents.filter((agent) => agent.agent_id === agentId)
    : allAgents;

  const days = calendar.data?.days ?? [];
  const selectedDay =
    days.find((day) => day.date === selected) ??
    days.find((day) => day.date === today) ??
    days[0] ??
    null;

  return (
    <div className="space-y-4">
      {agentId == null ? <PageHeader title="日历" /> : null}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-8"
            aria-label="上个月"
            onClick={() => {
              setMonth((current) => shiftMonth(current, -1));
              setSelected(null);
            }}
          >
            <ChevronLeft className="size-4" />
          </Button>
          <span className="min-w-24 text-center text-sm font-medium tabular-nums">
            {monthLabel(month)}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-8"
            aria-label="下个月"
            onClick={() => {
              setMonth((current) => shiftMonth(current, 1));
              setSelected(null);
            }}
          >
            <ChevronRight className="size-4" />
          </Button>
          {month !== monthOf(today) ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => {
                setMonth(monthOf(today));
                setSelected(today);
              }}
            >
              今天
            </Button>
          ) : null}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {fixed ? null : (
            <div className="flex flex-wrap items-center gap-1">
              <Button
                type="button"
                size="sm"
                variant={agentFilter === null ? "secondary" : "ghost"}
                onClick={() => setAgentFilter(null)}
              >
                全部 agent
              </Button>
              {agentItems.map((agent) => (
                <Button
                  key={agent.agent_id}
                  type="button"
                  size="sm"
                  variant={agentFilter === agent.agent_id ? "secondary" : "ghost"}
                  className="max-w-40 truncate"
                  onClick={() => setAgentFilter(agent.agent_id)}
                >
                  {agent.name}
                </Button>
              ))}
            </div>
          )}
          <OwnerEntryDialog
            agents={entryTargets}
            defaultAgentId={effectiveAgent}
            day={selected}
            today={today}
            onCreated={(createdDay) => {
              setMonth(monthOf(createdDay));
              setSelected(createdDay);
            }}
          />
        </div>
      </div>

      <div className="grid gap-3 xl:grid-cols-[minmax(0,400px)_minmax(0,1fr)] xl:items-start">
        <Card>
          <CardContent>
            {calendar.isLoading ? (
              <Skeleton className="h-80 w-full" />
            ) : calendar.error ? (
              <p className="p-4 text-sm text-destructive">
                {(calendar.error as Error).message}
              </p>
            ) : (
              <CalendarMonth
                month={month}
                days={days}
                selected={selectedDay?.date ?? null}
                today={today}
                onSelect={setSelected}
              />
            )}
          </CardContent>
        </Card>

        <div className="min-w-0">
          {calendar.isLoading ? (
            <div className="space-y-3">
              <Skeleton className="h-12 w-full" />
              <div className="grid gap-3 md:grid-cols-2">
                <Skeleton className="h-40 w-full" />
                <Skeleton className="h-40 w-full" />
                <Skeleton className="h-24 w-full md:col-span-2" />
              </div>
            </div>
          ) : (
            <CalendarDayPanel day={selectedDay} showAgent={!fixed && agentFilter === null} />
          )}
        </div>
      </div>
    </div>
  );
}
