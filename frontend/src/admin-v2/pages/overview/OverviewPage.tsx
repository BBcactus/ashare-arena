import { Link } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { adminMeQueryOptions } from "@/lib/admin-api";
import { eventTypeLabel } from "@/lib/event-catalog";
import { formatAmountShort } from "@/lib/format";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import type { AdminPermissionPrincipal } from "../../api/permissions";
import { AsyncContent, type AsyncQuerySnapshot } from "../../ui/async-content";
import { KpiCard } from "../../ui/kpi-card";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { StatusBadge, statusToneOf } from "../../ui/status-badge";
import { CardSkeleton, EmptyState, TableSkeleton } from "../../ui/states";
import {
  OVERVIEW_LIST_LIMIT,
  OVERVIEW_POLL_INTERVAL_MS,
  buildAttentionOverview,
  deriveAgentsOverview,
  deriveContestsOverview,
  deriveCostsOverview,
  deriveDeadLettersOverview,
  deriveEventsOverview,
  deriveHealthOverview,
  deriveRiskOverview,
  deriveTasksOverview,
  missingOverviewSources,
  overviewHref,
  type OverviewSource,
} from "./overview-model";
import { sourceQuery, useOverviewQueries } from "./use-overview-data";

/**
 * 运行总览 `/admin-v2`（T1.1，item 592）。
 *
 * - 聚合现有接口（`useQueries` 每来源一条缓存，10s 轮询），不新增后端接口；
 * - 页面级一个 `AsyncContent` 管身份加载/失败，各卡片各自 `AsyncContent` 管本卡
 *   加载/失败/旧数据「非最新」——任一来源失败不拖垮其它卡片；
 * - KPI 与「需要关注」行按权限给跳转：无目标页权限时不渲染链接；
 * - `LastUpdated` 显示最近一次成功更新时间，超过 2× 间隔提示可能过期。
 */

const ATTENTION_SOURCES: readonly OverviewSource[] = [
  "health",
  "agents",
  "contests",
  "risk",
  "dataHealth",
  "deadLetters",
  "tasks",
];

function OverviewSkeleton() {
  return (
    <div className="space-y-4">
      <PageHeader title="运行总览" />
      <CardSkeleton cards={6} />
    </div>
  );
}

function KpiSkeleton() {
  return (
    <Card>
      <CardContent className="space-y-2">
        <Skeleton className="h-3 w-24" />
        <Skeleton className="h-7 w-20" />
        <Skeleton className="h-3 w-32" />
      </CardContent>
    </Card>
  );
}

function healthHint(data: ReturnType<typeof deriveHealthOverview>): string | undefined {
  const parts = [data.app, data.env, data.time ? formatBeijingTime(data.time) : null].filter(
    (part): part is string => Boolean(part),
  );
  return parts.length > 0 ? parts.join(" · ") : undefined;
}

function AttentionBadges({
  total,
  missingCount,
  pendingCount,
}: {
  readonly total: number;
  readonly missingCount: number;
  readonly pendingCount: number;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {missingCount > 0 ? (
        <StatusBadge tone="warning">部分来源不可用</StatusBadge>
      ) : pendingCount > 0 ? (
        <StatusBadge tone="info">部分来源加载中</StatusBadge>
      ) : null}
      {total > 0 ? (
        <StatusBadge tone={missingCount > 0 ? "warning" : "danger"}>{total} 项</StatusBadge>
      ) : null}
      {total === 0 && missingCount === 0 && pendingCount === 0 ? (
        <StatusBadge tone="success">无异常</StatusBadge>
      ) : null}
    </div>
  );
}

function OverviewView({ principal }: { readonly principal: AdminPermissionPrincipal }) {
  const overview = useOverviewQueries(principal);
  const { results, data, sources } = overview;

  const healthQuery = sourceQuery(results, "health");
  const eventsQuery = sourceQuery(results, "events");
  const agentsQuery = sourceQuery(results, "agents");
  const costsQuery = sourceQuery(results, "costs");
  const contestsQuery = sourceQuery(results, "contests");
  const riskQuery = sourceQuery(results, "risk");
  const deadLettersQuery = sourceQuery(results, "deadLetters");
  const tasksQuery = sourceQuery(results, "tasks");

  const attention = buildAttentionOverview(principal, data);
  const missing = new Set(missingOverviewSources(principal, data));
  const attentionSources = sources.filter((source) => ATTENTION_SOURCES.includes(source));
  // 只有「已失败」的来源才标「部分来源不可用」；仍在首次加载的来源单独标「加载中」，
  // 避免慢接口（如 data-health）加载期间被误报成不可用。
  const attentionMissingCount = attentionSources.filter((source) => {
    if (!missing.has(source)) return false;
    const query = sourceQuery(results, source);
    return query !== undefined && (query.error != null || query.status === "error");
  }).length;
  const attentionPendingCount = attentionSources.filter((source) => {
    if (data[source] !== undefined) return false;
    const query = sourceQuery(results, source);
    return (
      query !== undefined &&
      query.error == null &&
      query.status !== "error" &&
      (query.isLoading === true || query.isPending === true || query.status === "pending")
    );
  }).length;

  const healthHref = overviewHref(principal, "data-health");
  const eventsHref = overviewHref(principal, "events");
  const agentsHref = overviewHref(principal, "agents");
  const contestsHref = overviewHref(principal, "contests");
  const riskHref = overviewHref(principal, "risk", {}, undefined, "circuit-breakers");
  const tasksHref = overviewHref(principal, "tasks", {}, { tab: "runs" });
  const dlqHref = overviewHref(principal, "events", {}, { tab: "dlq" });
  const costHref = agentsHref;

  const quickLinks = [
    { href: overviewHref(principal, "config"), label: "配置中心" },
    { href: overviewHref(principal, "datasources"), label: "数据接口" },
    {
      href: overviewHref(principal, "datasources", {}, { endpoint: "auction_process" }),
      label: "竞价过程帧",
    },
  ].filter((link): link is { href: string; label: string } => Boolean(link.href));

  return (
    <div className="space-y-6">
      <PageHeader
        title="运行总览"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={overview.dataUpdatedAt}
            isFetching={overview.isFetching}
            onRefresh={overview.refetchAll}
            intervalMs={OVERVIEW_POLL_INTERVAL_MS}
          />
        }
        actions={
          quickLinks.length > 0 ? (
            <>
              {quickLinks.map((link) => (
                <Button key={link.label} asChild size="sm" variant="outline">
                  <Link to={link.href}>{link.label}</Link>
                </Button>
              ))}
            </>
          ) : undefined
        }
      />

      <section aria-label="关键指标" className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {healthQuery ? (
          <AsyncContent query={healthQuery} skeleton={<KpiSkeleton />}>
            {(health) => {
              const derived = deriveHealthOverview(health);
              return (
                <KpiCard
                  label="服务健康"
                  value={derived.ok ? "正常" : "异常"}
                  tone={derived.ok ? "success" : "danger"}
                  hint={healthHint(derived)}
                  href={healthHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {eventsQuery ? (
          <AsyncContent query={eventsQuery} skeleton={<KpiSkeleton />}>
            {(events) => {
              const derived = deriveEventsOverview(events);
              return (
                <KpiCard
                  label="事件量"
                  value={derived.total}
                  unit="条"
                  tone={derived.failedDeliveries > 0 ? "warning" : null}
                  hint={`最近 ${derived.items.length} 条${
                    derived.failedDeliveries > 0 ? ` · 投递失败 ${derived.failedDeliveries}` : ""
                  }`}
                  href={eventsHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {agentsQuery ? (
          <AsyncContent query={agentsQuery} skeleton={<KpiSkeleton />}>
            {(agents) => {
              const derived = deriveAgentsOverview(agents);
              return (
                <KpiCard
                  label="活跃 Agent"
                  value={derived.active}
                  unit="个"
                  tone={derived.backlog.length > 0 ? "warning" : null}
                  hint={`在线 ${derived.online} · 待处理唤醒 ${derived.pendingWakes}`}
                  href={agentsHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {contestsQuery ? (
          <AsyncContent query={contestsQuery} skeleton={<KpiSkeleton />}>
            {(contests) => {
              const derived = deriveContestsOverview(contests);
              return (
                <KpiCard
                  label="进行中比赛"
                  value={derived.running}
                  unit="场"
                  hint={`报名中 ${derived.applying} 场`}
                  href={contestsHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {contestsQuery ? (
          <AsyncContent query={contestsQuery} skeleton={<KpiSkeleton />}>
            {(contests) => {
              const derived = deriveContestsOverview(contests);
              return (
                <KpiCard
                  label="待审批报名"
                  value={derived.pendingTotal}
                  unit="条"
                  tone={derived.pendingTotal > 0 ? "warning" : null}
                  hint={
                    derived.pendingByContest.length > 0
                      ? `分布在 ${derived.pendingByContest.length} 场比赛`
                      : "没有待审批报名"
                  }
                  href={contestsHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {riskQuery ? (
          <AsyncContent query={riskQuery} skeleton={<KpiSkeleton />}>
            {(risk) => {
              const derived = deriveRiskOverview(risk);
              return (
                <KpiCard
                  label="未解除熔断"
                  value={derived.activeBreakersCount}
                  unit="个"
                  tone={derived.attentionCount > 0 ? "danger" : null}
                  hint={derived.killSwitchEnabled ? "紧急停止已开启" : "紧急停止未开启"}
                  href={riskHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {deadLettersQuery ? (
          <AsyncContent query={deadLettersQuery} skeleton={<KpiSkeleton />}>
            {(deadLetters) => {
              const derived = deriveDeadLettersOverview(deadLetters);
              return (
                <KpiCard
                  label="死信"
                  value={derived.total}
                  unit="条"
                  tone={derived.total > 0 ? "danger" : null}
                  hint="待人工处理"
                  href={dlqHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {tasksQuery ? (
          <AsyncContent query={tasksQuery} skeleton={<KpiSkeleton />}>
            {(tasks) => {
              const derived = deriveTasksOverview(tasks);
              return (
                <KpiCard
                  label="失败任务"
                  value={derived.failed.length}
                  unit="个"
                  tone={derived.failed.length > 0 ? "danger" : "success"}
                  hint={`运行中 ${derived.running} 个 · 共 ${derived.total} 个任务`}
                  href={tasksHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}

        {costsQuery ? (
          <AsyncContent query={costsQuery} skeleton={<KpiSkeleton />}>
            {(costs) => {
              const derived = deriveCostsOverview(costs);
              const hintParts = [`未计量估算 ${derived.unmeasuredRuns} 次`];
              if (derived.day) hintParts.push(derived.day);
              return (
                <KpiCard
                  label="今日消耗"
                  value={formatAmountShort(derived.billedTokens)}
                  unit="tokens"
                  hint={hintParts.join(" · ")}
                  href={costHref}
                />
              );
            }}
          </AsyncContent>
        ) : null}
      </section>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-base">需要关注</CardTitle>
          <AttentionBadges
            total={attention.total}
            missingCount={attentionMissingCount}
            pendingCount={attentionPendingCount}
          />
        </CardHeaderRow>
        <CardContent>
          {attention.items.length === 0 ? (
            <EmptyState
              inline
              message={
                attentionMissingCount > 0
                  ? "已取到的来源没有需要关注项"
                  : attentionPendingCount > 0
                    ? "部分来源加载中，完成后会自动更新"
                    : "当前没有需要关注的异常"
              }
            />
          ) : (
            <ul className="space-y-2">
              {attention.items.map((item) => (
                <li
                  key={item.key}
                  className="flex min-w-0 flex-wrap items-center gap-2 rounded-lg border border-border px-3 py-2 text-sm"
                >
                  <StatusBadge tone={item.tone}>
                    {item.tone === "danger" ? "异常" : "告警"}
                  </StatusBadge>
                  <span className="min-w-0 font-medium">{item.label}</span>
                  <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">
                    {item.detail ?? ""}
                  </span>
                  <span className="shrink-0 tabular-nums font-medium">{item.count}</span>
                  {item.href ? (
                    <Button asChild variant="ghost" size="sm">
                      <Link to={item.href} aria-label={`查看：${item.label}`}>
                        查看
                      </Link>
                    </Button>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-2 xl:grid-cols-3">
        {agentsQuery ? (
          <Card>
            <CardHeaderRow>
              <CardTitle className="text-base">Agent 队列积压</CardTitle>
              {agentsHref ? (
                <Button asChild size="sm" variant="outline">
                  <Link to={agentsHref}>Agent 管理</Link>
                </Button>
              ) : null}
            </CardHeaderRow>
            <CardContent>
              <AsyncContent query={agentsQuery} skeleton={<TableSkeleton rows={4} />}>
                {(agents) => {
                  const derived = deriveAgentsOverview(agents);
                  const rows = derived.backlog.slice(0, OVERVIEW_LIST_LIMIT);
                  if (rows.length === 0) {
                    return <EmptyState inline message="当前列表没有积压或死信" />;
                  }
                  return (
                    <ul className="-my-2 divide-y divide-border">
                      {rows.map((agent) => (
                        <li
                          key={agent.id}
                          className="flex min-w-0 flex-wrap items-center gap-2 py-2 text-sm"
                        >
                          <span className="min-w-0 flex-1 truncate font-medium">{agent.name}</span>
                          {agent.pending_events > 0 ? (
                            <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                              待处理 {agent.pending_events}
                            </span>
                          ) : null}
                          {agent.dead_events > 0 ? (
                            <StatusBadge tone="danger">死信 {agent.dead_events}</StatusBadge>
                          ) : null}
                          <StatusBadge tone={statusToneOf(agent.status)}>
                            {labelOf(AGENT_STATUS_LABEL, agent.status)}
                          </StatusBadge>
                          {agentsHref ? (
                            <Button asChild variant="ghost" size="sm">
                              <Link to={agentsHref} aria-label={`查看 ${agent.name}`}>
                                查看
                              </Link>
                            </Button>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  );
                }}
              </AsyncContent>
            </CardContent>
          </Card>
        ) : null}

        {eventsQuery ? (
          <Card>
            <CardHeaderRow>
              <CardTitle className="text-base">最近事件</CardTitle>
              {eventsHref ? (
                <Button asChild size="sm" variant="outline">
                  <Link to={eventsHref}>事件管理</Link>
                </Button>
              ) : null}
            </CardHeaderRow>
            <CardContent>
              <AsyncContent query={eventsQuery} skeleton={<TableSkeleton rows={4} />}>
                {(events) => {
                  const derived = deriveEventsOverview(events);
                  if (derived.items.length === 0) {
                    return <EmptyState inline message="暂无事件" />;
                  }
                  return (
                    <ul className="-my-2 divide-y divide-border">
                      {derived.items.map((event) => (
                        <li
                          key={event.id}
                          className="flex min-w-0 flex-wrap items-center gap-2 py-2"
                        >
                          <StatusBadge tone={event.severity === 0 ? "danger" : "neutral"}>
                            {`P${event.severity}`}
                          </StatusBadge>
                          <span className="min-w-0 flex-1 truncate text-sm">
                            {event.type_label || eventTypeLabel(event.type)}
                          </span>
                          {event.delivery.failed > 0 ? (
                            <StatusBadge tone="danger">失败 {event.delivery.failed}</StatusBadge>
                          ) : event.delivery.pending > 0 ? (
                            <StatusBadge tone="warning">待投递 {event.delivery.pending}</StatusBadge>
                          ) : null}
                          <time
                            dateTime={event.created_at ?? undefined}
                            className="shrink-0 text-xs tabular-nums text-muted-foreground"
                          >
                            {formatBeijingTime(event.created_at)}
                          </time>
                        </li>
                      ))}
                    </ul>
                  );
                }}
              </AsyncContent>
            </CardContent>
          </Card>
        ) : null}

        {costsQuery ? (
          <Card>
            <CardHeaderRow>
              <CardTitle className="text-base">今日消耗较高</CardTitle>
              {costHref ? (
                <Button asChild size="sm" variant="outline">
                  <Link to={costHref}>查看 Agent</Link>
                </Button>
              ) : null}
            </CardHeaderRow>
            <CardContent>
              <AsyncContent query={costsQuery} skeleton={<TableSkeleton rows={4} />}>
                {(costs) => {
                  const derived = deriveCostsOverview(costs);
                  const rows = derived.spenders.slice(0, OVERVIEW_LIST_LIMIT);
                  if (rows.length === 0) {
                    return <EmptyState inline message="今日暂无记账用量" />;
                  }
                  return (
                    <ul className="-my-2 divide-y divide-border">
                      {rows.map((item) => (
                        <li
                          key={item.agent_id}
                          className="flex min-w-0 flex-wrap items-center gap-2 py-2 text-sm"
                        >
                          <span className="min-w-0 flex-1 truncate font-medium">
                            {item.agent_name}
                          </span>
                          <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                            实测 {formatAmountShort(item.measured_tokens)}
                          </span>
                          {item.unmeasured_runs > 0 ? (
                            <StatusBadge tone="warning">估算 {item.unmeasured_runs} 次</StatusBadge>
                          ) : null}
                          <span className="shrink-0 text-right tabular-nums font-medium">
                            {formatAmountShort(item.total_tokens)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  );
                }}
              </AsyncContent>
            </CardContent>
          </Card>
        ) : null}
      </div>
    </div>
  );
}

export function OverviewPage() {
  const meQuery = useQuery(adminMeQueryOptions);
  const principal = (meQuery.data ?? null) as AdminPermissionPrincipal | null;
  const rootQuery: AsyncQuerySnapshot<{ readonly principal: AdminPermissionPrincipal }> = {
    data: principal ? { principal } : undefined,
    error: meQuery.error ?? null,
    status: meQuery.status,
    isPending: meQuery.isPending,
    isLoading: meQuery.isLoading,
    isFetching: meQuery.isFetching,
    refetch: meQuery.refetch,
  };
  return (
    <AsyncContent query={rootQuery} skeleton={<OverviewSkeleton />}>
      {({ principal: resolved }) => <OverviewView principal={resolved} />}
    </AsyncContent>
  );
}

export default OverviewPage;
