import {
  BellRing,
  BookOpen,
  Bot,
  CalendarDays,
  ChevronRight,
  Coins,
  Users,
  Wallet,
} from "lucide-react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useOverview } from "@/lib/account-queries";
import { monthOf, monthRange } from "@/lib/calendar-month";
import { useCalendar } from "@/lib/calendar-queries";
import { useCapitalPool } from "@/lib/capital-queries";
import { listPlaybooks, listRoles } from "@/lib/strategy-api";
import {
  formatAmount,
  formatSignedAmount,
} from "@/lib/format";
import { beijingToday } from "@/lib/time";
import { cn } from "@/lib/utils";
import { useAgentSubscription, useSelectedAgent } from "@/lib/user-queries";

/** 一个数：标签 + 主值 + 副说明。 */
function Stat({
  label,
  value,
  hint,
  tone,
}: {
  label: string;
  value: string;
  hint?: string;
  tone?: "up" | "down" | null;
}) {
  return (
    <div className="space-y-1">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div
        className={cn(
          "text-lg font-semibold tabular-nums",
          tone === "up" && "text-[#e64545]",
          tone === "down" && "text-[#0aa869]",
        )}
      >
        {value}
      </div>
      {hint ? (
        <div className="text-[11px] text-muted-foreground">{hint}</div>
      ) : null}
    </div>
  );
}

/** 入口卡：标题 + 一行统计 + 右侧箭头（不做文字说明，统计自己说话）。 */
function EntryCard({
  to,
  icon,
  title,
  badge,
  stats,
}: {
  to: string;
  icon: React.ReactNode;
  title: string;
  badge?: string;
  stats: { label: string; value: string }[];
}) {
  return (
    <Link to={to} className="group block">
      <Card className="h-full transition-colors hover:bg-accent/40">
        <CardHeader className="pb-2">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="rounded-md bg-muted p-1.5 text-muted-foreground">
                {icon}
              </span>
              <CardTitle className="text-base">{title}</CardTitle>
              {badge ? (
                <Badge variant="secondary" className="text-[10px] font-normal">
                  {badge}
                </Badge>
              ) : null}
            </div>
            <ChevronRight className="size-4 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
          </div>
        </CardHeader>
        <CardContent className="grid grid-cols-3 gap-2 pt-0">
          {stats.map((s) => (
            <div key={s.label}>
              <div className="text-[11px] text-muted-foreground">{s.label}</div>
              <div className="text-sm font-medium tabular-nums">{s.value}</div>
            </div>
          ))}
        </CardContent>
      </Card>
    </Link>
  );
}

export function MePage() {
  const overview = useOverview();
  const capital = useCapitalPool();
  const roles = useQuery({
    queryKey: ["strategy", "roles"],
    queryFn: () => listRoles(),
    staleTime: 60_000,
  });
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks"],
    queryFn: () => listPlaybooks(),
    staleTime: 60_000,
  });
  const roleItems = roles.data?.fact?.items ?? [];
  const playbookItems = playbooks.data?.fact?.items ?? [];
  // 日历入口的统计就用「本月全部 agent 的并集」，跟点进去看到的第一屏一致
  const calendarRange = monthRange(monthOf(beijingToday()));
  const calendar = useCalendar(calendarRange.from, calendarRange.to, null);
  const calendarDays = calendar.data?.days ?? [];
  const calendarEntryCount = calendarDays.reduce(
    (total, day) => total + day.entries.length,
    0,
  );
  const calendarActiveDays = calendarDays.filter(
    (day) => day.entries.length > 0,
  ).length;
  const calendarTradingDays = calendarDays.filter(
    (day) => day.is_trading_day,
  ).length;
  const calendarPending = calendar.isLoading ? "—" : null;
  const { agent } = useSelectedAgent();
  const subscription = useAgentSubscription(agent?.agent_id ?? null);
  const sub = subscription.data;
  const wildcardCount =
    sub?.on.filter((pattern) => pattern.endsWith(".*")).length ?? 0;
  const data = overview.data;

  if (overview.isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-40 w-full" />
        <div className="grid gap-4 sm:grid-cols-2">
          <Skeleton className="h-32 w-full" />
          <Skeleton className="h-32 w-full" />
        </div>
      </div>
    );
  }

  const pnlTone =
    data && data.total_pnl > 0 ? "up" : data && data.total_pnl < 0 ? "down" : null;

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="pb-3">
          <div className="flex items-center justify-between">
            <CardTitle className="text-base">资产总览</CardTitle>
            {data ? (
              <span className="text-[11px] text-muted-foreground">
                {data.evidence}
              </span>
            ) : null}
          </div>
        </CardHeader>
        <CardContent>
          {overview.error ? (
            <div className="text-sm text-destructive">
              {(overview.error as Error).message}
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
              <Stat
                label="总权益"
                value={`¥${formatAmount(data?.equity ?? 0)}`}
                hint={`本金 ¥${formatAmount(data?.initial_capital ?? 0)}`}
              />
              <Stat
                label="累计盈亏"
                value={formatSignedAmount(data?.total_pnl ?? 0)}
                hint={
                  data?.total_pnl_pct != null
                    ? `${data.total_pnl_pct.toFixed(2)}%`
                    : "—"
                }
                tone={pnlTone}
              />
              <Stat
                label="今日盈亏"
                value={
                  data?.today_pnl != null
                    ? formatSignedAmount(data.today_pnl)
                    : "—"
                }
                tone={
                  data?.today_pnl != null && data.today_pnl !== 0
                    ? data.today_pnl > 0
                      ? "up"
                      : "down"
                    : null
                }
              />
              <Stat
                label="可用资金 / 市值"
                value={`¥${formatAmount(data?.cash ?? 0)}`}
                hint={`持仓市值 ¥${formatAmount(data?.market_value ?? 0)}`}
              />
            </div>
          )}
          {data && data.gaps.length > 0 ? (
            <p className="mt-3 text-[11px] text-muted-foreground">
              数据缺口：{data.gaps.join("；")}
            </p>
          ) : null}
        </CardContent>
      </Card>

      <div className="grid gap-4 sm:grid-cols-3">
        <EntryCard
          to="/me/agents"
          icon={<Bot className="size-4" />}
          title="Agent 管理"
          stats={[
            { label: "总数", value: String(data?.agents.total ?? 0) },
            { label: "已绑账户", value: String(data?.agents.bound ?? 0) },
            { label: "未绑", value: String(data?.agents.unbound ?? 0) },
          ]}
        />
        <EntryCard
          to="/me/accounts"
          icon={<Wallet className="size-4" />}
          title="股票账户"
          stats={[
            { label: "可用", value: String(data?.accounts.active ?? 0) },
            { label: "已归档", value: String(data?.accounts.archived ?? 0) },
            { label: "未绑定", value: String(data?.accounts.unbound ?? 0) },
          ]}
        />
        <EntryCard
          to="/capital"
          icon={<Coins className="size-4" />}
          title="我的本金"
          stats={[
            { label: "总本金", value: formatAmount(capital.data?.total_capital ?? 0) },
            {
              label: "池中可用",
              value: formatAmount(capital.data?.available_capital ?? 0),
            },
            {
              label: "已分配",
              value: formatAmount(capital.data?.allocated_capital ?? 0),
            },
          ]}
        />
        <EntryCard
          to="/calendar"
          icon={<CalendarDays className="size-4" />}
          title="日历"
          stats={[
            {
              label: "本月记录",
              value: calendarPending ?? String(calendarEntryCount),
            },
            {
              label: "有记录的天",
              value: calendarPending ?? String(calendarActiveDays),
            },
            {
              label: "本月交易日",
              value: calendarPending ?? String(calendarTradingDays),
            },
          ]}
        />
        <EntryCard
          to="/me/roles"
          icon={<Users className="size-4" />}
          title="我的角色"
          stats={[
            { label: "可选", value: String(roleItems.length) },
            {
              label: "预设",
              value: String(
                roleItems.filter((role) => role.source === "preset").length,
              ),
            },
            {
              label: "我建的",
              value: String(
                roleItems.filter((role) => role.source === "agent").length,
              ),
            },
          ]}
        />
        <EntryCard
          to="/me/playbooks"
          icon={<BookOpen className="size-4" />}
          title="我的打法"
          stats={[
            { label: "可选", value: String(playbookItems.length) },
            {
              label: "预设",
              value: String(
                playbookItems.filter((item) => item.source === "preset").length,
              ),
            },
            {
              label: "我建的",
              value: String(
                playbookItems.filter((item) => item.source === "agent").length,
              ),
            },
          ]}
        />
        <EntryCard
          to={agent ? `/me/agents/${agent.agent_id}?tab=subscription` : "/me/agents"}
          icon={<BellRing className="size-4" />}
          title="事件订阅"
          stats={[
            { label: "事件类型", value: sub ? String(sub.on.length) : "—" },
            {
              label: "日唤醒上限",
              value: sub?.budget.max_wakes_per_day
                ? String(sub.budget.max_wakes_per_day)
                : "—",
            },
            { label: "通配", value: sub ? String(wildcardCount) : "—" },
          ]}
        />
      </div>
    </div>
  );
}
