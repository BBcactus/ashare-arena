import { PageHeader } from "@/components/layout/page-header";
import {
  BookOpen,
  Bot,
  CalendarDays,
  ListChecks,
  ChevronRight,
  ClipboardList,
  Coins,
  ShieldAlert,
  Users,
  Wallet,
} from "lucide-react";
import { Link } from "react-router";
import { useQuery } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ErrorState } from "@/components/market/data-state";
import { useOverview } from "@/lib/account-queries";
import { monthOf, monthRange } from "@/lib/calendar-month";
import { useCalendar } from "@/lib/calendar-queries";
import { useCapitalPool } from "@/lib/capital-queries";
import type { CapitalPool } from "@/lib/capital-types";
import { filterRejections } from "@/lib/rejection-feed";
import { useMyActivity } from "@/lib/user-queries";
import { listJournals } from "@/lib/journal-api";
import { listTrialBudgets } from "@/lib/trial-budget-api";
import { listStrategyRules } from "@/lib/strategy-rule-api";
import { journalCardCounts } from "@/lib/journal-model";
import { listPlaybooks, listRoles } from "@/lib/strategy-api";
import { isOwnStrategy } from "@/lib/strategy-ownership";
import {
  formatAmount,
  formatSignedAmount,
  toneClass,
} from "@/lib/format";
import { beijingToday } from "@/lib/time";
import { cn } from "@/lib/utils";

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
          toneClass(tone),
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
        <CardHeader>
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
        <CardContent className="grid grid-cols-3 gap-2">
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

/** 本金池卡：余额 + 明细入口（item 281 起不再提供「加钱」）。 */
function CapitalPoolCard({ pool }: { pool?: CapitalPool }) {
  return (
    <Card className="h-full">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-sm font-medium">
          <Coins className="size-4" />
          本金池
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <Stat
          label="池中可用"
          value={`¥${formatAmount(pool?.available_capital ?? 0)}`}
          hint={`总本金 ¥${formatAmount(pool?.total_capital ?? 0)} · 已分配 ¥${formatAmount(pool?.allocated_capital ?? 0)}`}
        />
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span>模拟盘，不涉及真实资金</span>
          <Link to="/capital" className="hover:text-foreground">
            明细
          </Link>
        </div>
      </CardContent>
    </Card>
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
  const journals = useQuery({
    queryKey: ["strategy", "journal"],
    queryFn: () => listJournals({ limit: 100 }),
    staleTime: 60_000,
  });
  const trialBudgets = useQuery({
    queryKey: ["strategy", "trial-budgets", "summary"],
    queryFn: () => listTrialBudgets({ limit: 100 }),
    staleTime: 60_000,
  });
  const strategyRuleTotalQuery = useQuery({
    queryKey: ["strategy", "rules", "count", "total"],
    queryFn: () => listStrategyRules({ limit: 1 }),
    staleTime: 60_000,
  });
  const strategyRuleActiveQuery = useQuery({
    queryKey: ["strategy", "rules", "count", "active"],
    queryFn: () => listStrategyRules({ status: "active", limit: 1 }),
    staleTime: 60_000,
  });
  const strategyRuleShadowQuery = useQuery({
    queryKey: ["strategy", "rules", "count", "shadow"],
    queryFn: () => listStrategyRules({ status: "shadow", limit: 1 }),
    staleTime: 60_000,
  });
  const roleItems = roles.data?.fact?.items ?? [];
  const playbookItems = playbooks.data?.fact?.items ?? [];
  const trialBudgetItems = trialBudgets.data?.fact?.items ?? [];
  const strategyRuleTotal = strategyRuleTotalQuery.data?.fact?.total;
  const trialBudgetTotal =
    trialBudgets.data?.fact?.total ?? trialBudgetItems.length;
  const trialBudgetTruncated = trialBudgetTotal > trialBudgetItems.length;
  const trialBudgetActive = useQuery({
    queryKey: ["strategy", "trial-budgets", "count", "active"],
    queryFn: () => listTrialBudgets({ status: "active", limit: 1 }),
    enabled: trialBudgetTruncated,
    staleTime: 60_000,
  });
  const trialBudgetPaused = useQuery({
    queryKey: ["strategy", "trial-budgets", "count", "paused"],
    queryFn: () => listTrialBudgets({ status: "paused", limit: 1 }),
    enabled: trialBudgetTruncated,
    staleTime: 60_000,
  });
  const trialBudgetActiveCount = trialBudgetTruncated
    ? trialBudgetActive.data?.fact?.total
    : trialBudgetItems.filter((item) => item.status === "active").length;
  const trialBudgetPausedCount = trialBudgetTruncated
    ? trialBudgetPaused.data?.fact?.total
    : trialBudgetItems.filter((item) => item.status === "paused").length;
  const trialBudgetStoppedCount =
    trialBudgetActiveCount != null && trialBudgetPausedCount != null
      ? Math.max(0, trialBudgetTotal - trialBudgetActiveCount - trialBudgetPausedCount)
      : trialBudgetItems.filter(
          (item) => item.status !== "active" && item.status !== "paused",
        ).length;
  const trialBudgetCountPending =
    trialBudgetTruncated &&
    (trialBudgetActiveCount == null || trialBudgetPausedCount == null);
  const journalCounts = journalCardCounts(
    journals.data?.fact ?? { items: [], total: 0 },
  );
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
  // 卡片上的拒单统计跟拒单页同口径：最近一段交易唤醒里筛 trading.order_rejected。
  const rejectionActivity = useMyActivity(null, 1, 50, true, "trade");
  const rejections = filterRejections(rejectionActivity.data?.items ?? []);
  const platformRejections = rejections.filter(
    (row) => row.scope === "platform",
  ).length;
  const rejectionAgents = new Set(
    rejections.map((row) => row.agentId).filter((id) => id !== null),
  ).size;
  const rejectionPending = rejectionActivity.isLoading ? "—" : null;
  const data = overview.data;

  if (overview.isLoading) {
    return (
      <div className="space-y-4">
        <PageHeader title="我的" />
        <div className="space-y-4">
          <Skeleton className="h-40 w-full" />
          <div className="grid gap-4 sm:grid-cols-2">
            <Skeleton className="h-32 w-full" />
            <Skeleton className="h-32 w-full" />
          </div>
        </div>
      </div>
    );
  }

  const pnlTone =
    data && data.total_pnl > 0 ? "up" : data && data.total_pnl < 0 ? "down" : null;

  return (
    <div className="space-y-4">
      <PageHeader title="我的" />
      <Card>
        <CardHeader>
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
            <ErrorState
              inline
              message={(overview.error as Error).message}
              onRetry={() => void overview.refetch()}
            />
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
        <CapitalPoolCard pool={capital.data} />
        <EntryCard
          to="/me/rejections"
          icon={<ShieldAlert className="size-4" />}
          title="风控拒单"
          stats={[
            { label: "最近拒单", value: rejectionPending ?? String(rejections.length) },
            { label: "平台未授权", value: rejectionPending ?? String(platformRejections) },
            { label: "涉及 agent", value: rejectionPending ?? String(rejectionAgents) },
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
              value: String(roleItems.filter(isOwnStrategy).length),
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
              value: String(playbookItems.filter(isOwnStrategy).length),
            },
          ]}
        />
        <EntryCard
          to="/me/journal"
          icon={<ClipboardList className="size-4" />}
          title="交易日志"
          stats={[
            { label: "日志", value: String(journalCounts.total) },
            { label: "已复盘", value: String(journalCounts.reviewed) },
            { label: "待复盘", value: String(journalCounts.pending) },
          ]}
        />
        <EntryCard
          to="/me/trial-budgets"
          icon={<ShieldAlert className="size-4" />}
          title="试验预算"
          stats={[
            { label: "总数", value: String(trialBudgetTotal) },
            {
              label: "进行中",
              value:
                trialBudgetCountPending || trialBudgetActiveCount == null
                  ? "—"
                  : String(trialBudgetActiveCount),
            },
            {
              label: "已停用",
              value:
                trialBudgetCountPending
                  ? "—"
                  : String(trialBudgetStoppedCount),
            },
          ]}
        />
        <EntryCard
          to="/me/strategy-rules"
          icon={<ListChecks className="size-4" />}
          title="策略规则"
          stats={[
            {
              label: "总数",
              value: strategyRuleTotalQuery.isPending
                ? "—"
                : String(strategyRuleTotal ?? "—"),
            },
            {
              label: "运行中",
              value: strategyRuleActiveQuery.isPending
                ? "—"
                : String(strategyRuleActiveQuery.data?.fact?.total ?? "—"),
            },
            {
              label: "影子",
              value: strategyRuleShadowQuery.isPending
                ? "—"
                : String(strategyRuleShadowQuery.data?.fact?.total ?? "—"),
            },
          ]}
        />
      </div>
    </div>
  );
}
