/**
 * 概览页四张卡：今天 / 账户与边界 / 最近发生 / 接入。
 *
 * 概览只读，不放任何写操作；改边界、订阅、接入统一走页头齿轮抽屉。
 * 「最近发生」与「动态」共用同一条合流（run 一行一轮 + 日记混入），
 * 只是这里只取前 5 条，点「查看全部」再进动态 tab。
 */
import {
  AlertTriangle,
  ChevronRight,
  Wallet,
} from "lucide-react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import type { AgentBindingList } from "@/lib/account-types";
import {
  outputCounts,
  outputSummary,
  runTitle,
} from "@/lib/agent-dynamic";
import { useAgentDynamicStream } from "@/lib/agent-dynamic-queries";
import { useCalendar } from "@/lib/calendar-queries";
import {
  formatAmount,
  formatRatioPct,
  formatSignedAmount,
  formatTime,
} from "@/lib/format";
import {
  AGENT_STATUS_LABEL,
  CALENDAR_ENTRY_KIND_LABEL,
  labelOf,
} from "@/lib/labels";
import { beijingToday } from "@/lib/time";
import type { MyAgentDetail } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

/** 概览只需要最近几条；别为了 5 行把 200 轮的 payload 拉回来。 */
const RECENT_FETCH_SIZE = 20;
const RECENT_ROWS = 5;

export function AgentOverview({
  agent,
  bindings,
  bindingsLoading,
  onOpenSettings,
  onOpenDynamic,
  onOpenCalendar,
}: {
  agent: MyAgentDetail;
  bindings: AgentBindingList | undefined;
  bindingsLoading: boolean;
  onOpenSettings: () => void;
  onOpenDynamic: () => void;
  onOpenCalendar: () => void;
}) {
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <TodayCard agentId={agent.agent_id} onOpenCalendar={onOpenCalendar} />
      <AccountsCard
        agent={agent}
        bindings={bindings}
        loading={bindingsLoading}
        onOpenSettings={onOpenSettings}
      />
      <RecentCard agentId={agent.agent_id} onOpenAll={onOpenDynamic} />
      <ConnectCard agent={agent} onOpenSettings={onOpenSettings} />
    </div>
  );
}

function TodayCard({
  agentId,
  onOpenCalendar,
}: {
  agentId: number;
  onOpenCalendar: () => void;
}) {
  const today = beijingToday();
  const query = useCalendar(today, today, agentId);
  const day = query.data?.days.find((item) => item.date === today) ?? null;

  // item 125：stats 是当日全量计数，不是当页 entries 的条数，直接用。
  const stats = day?.stats ?? null;
  const counts = [
    {
      key: "wake",
      label: CALENDAR_ENTRY_KIND_LABEL.wake,
      value: stats?.wakes ?? 0,
    },
    {
      key: "note",
      label: CALENDAR_ENTRY_KIND_LABEL.note,
      value: stats?.notes ?? 0,
    },
    {
      key: "agenda",
      label: CALENDAR_ENTRY_KIND_LABEL.agenda,
      value: stats?.agenda ?? 0,
    },
    {
      key: "plan",
      label: CALENDAR_ENTRY_KIND_LABEL.plan,
      value: stats?.plans ?? 0,
    },
  ].filter((item) => item.value > 0);
  const offCalendarRuns = stats ? stats.runs - stats.wakes : 0;
  const pnl = day?.pnl ?? null;
  const pnlAmount = pnl ? Number(pnl.amount_net) : 0;
  const pnlTone =
    !Number.isFinite(pnlAmount) || pnlAmount === 0
      ? "text-muted-foreground"
      : pnlAmount > 0
        ? "text-up"
        : "text-down";

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className="text-sm">今天</CardTitle>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 gap-1 px-2 text-[11px]"
          onClick={onOpenCalendar}
        >
          月历
          <ChevronRight className="size-3.5" />
        </Button>
      </CardHeader>
      <CardContent className="space-y-2">
        {query.isLoading ? (
          <Skeleton className="h-12 w-full" />
        ) : query.error ? (
          <p className="text-xs text-destructive">
            {(query.error as Error).message}
          </p>
        ) : (
          <>
            {counts.length > 0 ? (
              <div className="flex flex-wrap gap-1.5">
                {counts.map((item) => (
                  <Badge
                    key={item.key}
                    variant="outline"
                    className="text-[10px] font-normal"
                  >
                    {item.label} {item.value}
                  </Badge>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">今天还没有记录。</p>
            )}

            {stats && stats.runs > 0 ? (
              <p className="text-[11px] text-muted-foreground">
                今天运行 {stats.runs} 轮
                {offCalendarRuns > 0
                  ? `，${offCalendarRuns} 轮没有产出、没上日历`
                  : ""}
              </p>
            ) : null}

            {pnl ? (
              <div className="flex items-baseline gap-2 text-xs">
                <span className="text-muted-foreground">今日盈亏</span>
                <span className={cn("tabular-nums", pnlTone)}>
                  {formatSignedAmount(pnl.amount_net)}
                  <span className="ml-1 text-[11px] opacity-80">
                    {formatRatioPct(pnl.pct_net)}
                  </span>
                </span>
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                还没有今日权益快照。
              </p>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}

function AccountsCard({
  agent,
  bindings,
  loading,
  onOpenSettings,
}: {
  agent: MyAgentDetail;
  bindings: AgentBindingList | undefined;
  loading: boolean;
  onOpenSettings: () => void;
}) {
  const accounts = bindings?.items ?? [];

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className="text-sm">账户与边界</CardTitle>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 gap-1 px-2 text-[11px]"
          onClick={onOpenSettings}
        >
          设置
          <ChevronRight className="size-3.5" />
        </Button>
      </CardHeader>
      <CardContent className="space-y-2">
        {loading ? (
          <Skeleton className="h-14 w-full" />
        ) : accounts.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            还没绑账户，下不了单。
          </p>
        ) : (
          <div className="space-y-1">
            {accounts.map((row) => (
              <Link
                key={row.account_id}
                to={`/me/accounts/${row.account_id}`}
                className="flex items-center gap-2 rounded-md text-xs hover:underline"
              >
                <Wallet className="size-3.5 shrink-0 text-muted-foreground" />
                <span className="min-w-0 flex-1 truncate">{row.name}</span>
                {row.is_default ? (
                  <Badge
                    variant="secondary"
                    className="text-[10px] font-normal"
                  >
                    默认
                  </Badge>
                ) : null}
                <span className="shrink-0 tabular-nums text-muted-foreground">
                  ¥{formatAmount(row.equity ?? row.cash)}
                </span>
              </Link>
            ))}
          </div>
        )}

        <div className="grid grid-cols-2 gap-x-3 gap-y-1 border-t pt-2 text-xs sm:grid-cols-4">
          <div>
            <div className="text-[11px] text-muted-foreground">单票</div>
            <div className="tabular-nums">
              {formatRatioPct(agent.mandate.max_position_pct, 0, false)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">总仓</div>
            <div className="tabular-nums">
              {formatRatioPct(agent.mandate.max_gross_pct, 0, false)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">日亏熔断</div>
            <div className="tabular-nums">
              {formatRatioPct(agent.mandate.max_daily_loss_pct, 1, false)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">日交易</div>
            <div className="tabular-nums">
              {agent.mandate.max_trades_per_day} 笔
            </div>
          </div>
          <div>
            <div className="text-[11px] text-muted-foreground">日自主</div>
            <div className="tabular-nums">
              {agent.held_orders_today ?? "—"}
              {agent.max_held_orders_per_day !== undefined
                ? ` / ${agent.max_held_orders_per_day}`
                : ""}{" "}
              笔
            </div>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}

function RecentCard({
  agentId,
  onOpenAll,
}: {
  agentId: number;
  onOpenAll: () => void;
}) {
  const { rows, isLoading, actionsError, notesError } =
    useAgentDynamicStream(agentId, RECENT_FETCH_SIZE);
  const recent = rows.slice(0, RECENT_ROWS);

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className="text-sm">最近发生</CardTitle>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 gap-1 px-2 text-[11px]"
          onClick={onOpenAll}
        >
          查看全部
          <ChevronRight className="size-3.5" />
        </Button>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : actionsError ? (
          <p className="text-xs text-destructive">
            {(actionsError as Error).message}
          </p>
        ) : recent.length === 0 ? (
          <p className="text-xs text-muted-foreground">还没有动态。</p>
        ) : (
          <div>
            {recent.map((row) => {
              const title =
                row.kind === "run" ? runTitle(row.run) : row.note.subject;
              const hint =
                row.kind === "run"
                  ? outputSummary(outputCounts(row.run))
                  : "日记";
              return (
                <div
                  key={
                    row.kind === "run"
                      ? `run-${String(row.run.detail?.run_id ?? row.at)}`
                      : `note-${row.note.note_id}`
                  }
                  className="flex items-baseline gap-2 border-b py-1.5 text-xs last:border-0"
                >
                  <span className="w-9 shrink-0 tabular-nums text-muted-foreground">
                    {formatTime(row.at)}
                  </span>
                  <span className="min-w-0 flex-1 truncate">{title}</span>
                  <span className="hidden shrink-0 text-[11px] text-muted-foreground sm:inline">
                    {hint}
                  </span>
                </div>
              );
            })}
          </div>
        )}
        {notesError ? (
          <p className="mt-1 text-[11px] text-destructive">
            日记没加载出来：{(notesError as Error).message}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

function ConnectCard({
  agent,
  onOpenSettings,
}: {
  agent: MyAgentDetail;
  onOpenSettings: () => void;
}) {
  const missing = agent.missing_capabilities?.length ?? 0;

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
        <CardTitle className="text-sm">接入</CardTitle>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 gap-1 px-2 text-[11px]"
          onClick={onOpenSettings}
        >
          设置
          <ChevronRight className="size-3.5" />
        </Button>
      </CardHeader>
      <CardContent className="space-y-2 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          <span
            className={cn(
              "size-1.5 rounded-full",
              agent.online ? "bg-emerald-500" : "bg-muted-foreground/40"
            )}
          />
          <span>{agent.online ? "listener 在线" : "listener 离线"}</span>
          <span className="text-muted-foreground">
            {agent.listener_version
              ? `v${agent.listener_version}`
              : "未安装"}
          </span>
          <Badge variant="outline" className="text-[10px] font-normal">
            {labelOf(AGENT_STATUS_LABEL, agent.status)}
          </Badge>
        </div>

        {!agent.listener_version ? (
          <p className="text-muted-foreground">
            没有 listener 就不会被唤醒，也不会自动交易。
          </p>
        ) : null}

        {missing > 0 ? (
          <p className="flex items-center gap-1 text-amber-600">
            <AlertTriangle className="size-3.5" />
            缺少 {missing} 项能力
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
