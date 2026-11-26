import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useQuery } from "@tanstack/react-query";
import { Activity, AlertTriangle, Bot, Coins, Radio, Timer } from "lucide-react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  fetchHealth,
  listAdminAgentPage,
  listAdminCostOverview,
  listAdminDeadLetters,
  listAdminEvents,
  listAdminTasks,
} from "@/lib/admin-api";
import { eventTypeLabel } from "@/lib/event-catalog";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

function formatTokens(value: number) {
  if (value >= 1e8) return `${(value / 1e8).toFixed(2)}亿`;
  if (value >= 1e4) return `${(value / 1e4).toFixed(1)}万`;
  return value.toLocaleString("zh-CN");
}

function Metric({
  title,
  value,
  detail,
  icon: Icon,
  href,
  alert = false,
}: {
  title: string;
  value: string | number;
  detail: string;
  icon: typeof Activity;
  href: string;
  alert?: boolean;
}) {
  return (
    <Link to={href} className="block min-w-0">
      <Card className="h-full transition-colors hover:bg-accent/40">
        <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
          <CardTitle className="text-sm font-medium text-muted-foreground">{title}</CardTitle>
          <Icon className={`size-4 ${alert ? "text-destructive" : "text-muted-foreground"}`} />
        </CardHeader>
        <CardContent>
          <div className={`text-2xl font-semibold tabular-nums ${alert ? "text-destructive" : ""}`}>{value}</div>
          <p className="mt-1 truncate text-xs text-muted-foreground">{detail}</p>
        </CardContent>
      </Card>
    </Link>
  );
}

function LoadingRows() {
  return <div className="space-y-2">{[0, 1, 2].map((key) => <Skeleton key={key} className="h-10 w-full" />)}</div>;
}

export function AdminDashboardPage() {
  const health = useQuery({ queryKey: ["admin", "health"], queryFn: fetchHealth, refetchInterval: 30_000 });
  const agents = useQuery({
    queryKey: ["admin", "dashboard", "agents"],
    queryFn: () => listAdminAgentPage({ page: 1, page_size: 200 }),
    refetchInterval: 15_000,
  });
  const costs = useQuery({ queryKey: ["admin", "dashboard", "cost"], queryFn: () => listAdminCostOverview(1, 50), refetchInterval: 30_000 });
  const deadLetters = useQuery({ queryKey: ["admin", "dashboard", "dead-letters"], queryFn: () => listAdminDeadLetters(1, 10), refetchInterval: 15_000 });
  const events = useQuery({ queryKey: ["admin", "dashboard", "events"], queryFn: () => listAdminEvents({ page: 1, page_size: 8 }), refetchInterval: 15_000 });
  const tasks = useQuery({ queryKey: ["admin", "dashboard", "tasks"], queryFn: listAdminTasks, refetchInterval: 30_000 });

  if (health.isError) return <ErrorState message={health.error?.message} onRetry={() => void health.refetch()} />;
  if (deadLetters.isError) return <ErrorState message={deadLetters.error?.message} onRetry={() => void deadLetters.refetch()} />;
  const agentRows = agents.data?.items ?? [];
  const online = agentRows.filter((agent) => agent.liveness === "online").length;
  const active = agentRows.filter((agent) => agent.status === "active").length;
  const pendingWakes = agentRows.reduce((total, agent) => total + agent.pending_events, 0);
  const billed = (costs.data?.items ?? []).reduce((total, item) => total + item.total_tokens, 0);
  const unmeasured = (costs.data?.items ?? []).reduce((total, item) => total + item.unmeasured_runs, 0);
  const failingTasks = (tasks.data?.items ?? []).filter((task) => task.last?.state === "error");
  const queueAgents = agentRows.filter((agent) => agent.pending_events > 0 || agent.dead_events > 0)
    .sort((a, b) => b.dead_events - a.dead_events || b.pending_events - a.pending_events).slice(0, 6);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold tracking-tight">运行总览</h1>
        <div className="flex items-center gap-2 text-sm">
          <span className={`size-2 rounded-full ${health.data?.ok ? "bg-down" : "bg-destructive"}`} />
          <span>{health.isLoading ? "检查中" : health.data?.ok ? "服务正常" : "服务异常"}</span>
          {health.data?.time ? <span className="text-xs text-muted-foreground">{formatBeijingTime(health.data.time, { date: true })}</span> : null}
        </div>
      </div>

      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Metric title="Agent 在线" value={agents.isLoading ? "—" : `${online} / ${active}`} detail={`活跃 ${active} · 当前列表共 ${agents.data?.pagination.total ?? 0} 个`} icon={Bot} href="/admin/agents" />
        <Metric title="待处理唤醒" value={agents.isLoading ? "—" : pendingWakes} detail="活跃 Agent 队列中的事件" icon={Radio} href="/admin/agents" />
        <Metric title="死信待处理" value={deadLetters.isLoading ? "—" : deadLetters.data?.total ?? 0} detail="失败投递，可在事件管理中重试" icon={AlertTriangle} href="/admin/events" alert={(deadLetters.data?.total ?? 0) > 0} />
        <Metric title="今日 Token 记账" value={costs.isLoading ? "—" : formatTokens(billed)} detail={`未计量估算 ${unmeasured} 次 · ${costs.data?.day ?? ""}`} icon={Coins} href="/admin/agents" />
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        <Card>
          <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
            <CardTitle className="text-base">需要关注的任务</CardTitle>
            <Button asChild size="sm" variant="outline"><Link to="/admin/tasks">全部任务</Link></Button>
          </CardHeader>
          <CardContent className="space-y-2">
            {tasks.isLoading ? <LoadingRows /> : tasks.isError ? <p className="text-sm text-destructive">任务状态暂不可用</p> : failingTasks.length ? failingTasks.slice(0, 6).map((task) => (
              <Link key={task.name} to="/admin/tasks" className="flex items-center justify-between gap-3 rounded-md border px-3 py-2 hover:bg-accent/40">
                <span className="min-w-0 truncate text-sm font-medium">{task.name}</span>
                <span className="shrink-0 text-xs text-destructive" title={task.last?.error ?? undefined}>{task.last?.error || "最近执行失败"}</span>
              </Link>
            )) : <div className="flex items-center gap-2 py-2 text-sm"><Badge variant="secondary">正常</Badge><span className="text-muted-foreground">没有最近执行失败的任务 · {(tasks.data?.items ?? []).filter((task) => task.running).length} 个正在运行</span></div>}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
            <CardTitle className="text-base">Agent 队列积压</CardTitle>
            <Button asChild size="sm" variant="outline"><Link to="/admin/agents">Agent 管理</Link></Button>
          </CardHeader>
          <CardContent className="space-y-2">
            {agents.isLoading ? <LoadingRows /> : agents.isError ? <p className="text-sm text-destructive">Agent 状态暂不可用</p> : queueAgents.length ? queueAgents.map((agent) => (
              <Link key={agent.id} to="/admin/agents" className="flex items-center justify-between gap-3 rounded-md border px-3 py-2 hover:bg-accent/40">
                <span className="min-w-0 truncate text-sm font-medium">{agent.name}</span>
                <span className="flex shrink-0 items-center gap-2 text-xs">
                  {agent.pending_events > 0 ? <span className="text-muted-foreground">待处理 {agent.pending_events}</span> : null}
                  {agent.dead_events > 0 ? <Badge variant="destructive">死信 {agent.dead_events}</Badge> : null}
                  <Badge variant="outline">{labelOf(AGENT_STATUS_LABEL, agent.status)}</Badge>
                </span>
              </Link>
            )) : <p className="py-2 text-sm text-muted-foreground">当前列表没有积压或死信</p>}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
            <CardTitle className="text-base">最近事件</CardTitle>
            <Button asChild size="sm" variant="outline"><Link to="/admin/events">事件管理</Link></Button>
          </CardHeader>
          <CardContent className="space-y-1">
            {events.isLoading ? <LoadingRows /> : events.isError ? <p className="text-sm text-destructive">事件流暂不可用</p> : (events.data?.items ?? []).map((event) => (
              <div key={event.id} className="flex min-w-0 items-center gap-2 border-b py-2 last:border-0">
                <Badge variant={event.severity === 0 ? "destructive" : "outline"} className="shrink-0 font-normal">{`P${event.severity}`}</Badge>
                <span className="min-w-0 flex-1 truncate text-sm" title={event.type}>{event.type_label || eventTypeLabel(event.type)}</span>
                {event.delivery.failed > 0 ? <Badge variant="destructive" className="shrink-0 font-normal">失败 {event.delivery.failed}</Badge> : event.delivery.pending > 0 ? <Badge variant="secondary" className="shrink-0 font-normal">待投递 {event.delivery.pending}</Badge> : null}
                <time className="shrink-0 text-xs tabular-nums text-muted-foreground">{formatBeijingTime(event.created_at)}</time>
              </div>
            ))}
            {!events.isLoading && !events.isError && !events.data?.items.length ? <EmptyState message="暂无事件" /> : null}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
            <CardTitle className="text-base">今日消耗较高</CardTitle>
            <Button asChild size="sm" variant="outline"><Link to="/admin/agents">查看 Agent</Link></Button>
          </CardHeader>
          <CardContent className="space-y-1">
            {costs.isLoading ? <LoadingRows /> : costs.isError ? <p className="text-sm text-destructive">成本数据暂不可用</p> : (costs.data?.items ?? []).filter((item) => item.total_tokens > 0).slice(0, 6).map((item) => (
              <div key={item.agent_id} className="flex items-center gap-3 border-b py-2 last:border-0">
                <span className="min-w-0 flex-1 truncate text-sm font-medium">{item.agent_name}</span>
                <span className="text-xs text-muted-foreground">实测 {formatTokens(item.measured_tokens)}</span>
                {item.unmeasured_runs > 0 ? <span className="text-xs text-amber-600">估算 {item.unmeasured_runs} 次</span> : null}
                <span className="w-16 text-right text-sm tabular-nums">{formatTokens(item.total_tokens)}</span>
              </div>
            ))}
            {!costs.isLoading && !costs.isError && !(costs.data?.items ?? []).some((item) => item.total_tokens > 0) ? <p className="py-2 text-sm text-muted-foreground">今日暂无记账用量</p> : null}
          </CardContent>
        </Card>
      </div>
      <p className="flex items-center gap-1.5 text-xs text-muted-foreground"><Timer className="size-3.5" />运行与队列数据每 15 秒刷新，成本和任务每 30 秒刷新</p>
    </div>
  );
}
