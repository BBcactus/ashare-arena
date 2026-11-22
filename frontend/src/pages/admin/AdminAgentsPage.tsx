import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bot, RefreshCw, Search } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Pagination } from "@/components/ui/pagination";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/components/ui/tabs";
import {
  getAdminAgent,
  getAdminAgentMemory,
  listAdminAgentAudit,
  listAdminAgentPage,
  listAdminAgentRuns,
  type AdminAgentDetail,
  type AdminAgentRow,
} from "@/lib/admin-api";
import {
  changeClass,
  formatAmount,
  formatPercent,
  formatSignedAmount,
} from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";

const LIVENESS: Record<string, { label: string; variant: "default" | "secondary" | "outline" }> =
  {
    online: { label: "在线", variant: "default" },
    idle: { label: "空闲", variant: "secondary" },
    offline: { label: "离线", variant: "outline" },
  };

const LIFECYCLE: Record<string, string> = {
  active: "正常",
  paused: "暂停",
  disabled: "禁用",
};

function LivenessBadge({ value }: { value: string }) {
  const meta = LIVENESS[value] ?? LIVENESS.offline;
  return (
    <Badge variant={meta.variant} className="font-normal">
      {meta.label}
    </Badge>
  );
}

function Field({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-1">
      <span className="text-muted-foreground">{label}</span>
      <span className="tabular-nums text-right">{value}</span>
    </div>
  );
}

function AgentTable({
  items,
  onSelect,
}: {
  items: AdminAgentRow[];
  onSelect: (agentId: number) => void;
}) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Agent</TableHead>
          <TableHead>归属</TableHead>
          <TableHead>存活</TableHead>
          <TableHead>自动档</TableHead>
          <TableHead className="text-right">总资产</TableHead>
          <TableHead className="text-right">今日盈亏</TableHead>
          <TableHead>最后唤醒</TableHead>
          <TableHead className="text-right">待处理</TableHead>
          <TableHead>在赛</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {items.map((agent) => (
          <TableRow
            key={agent.id}
            className="cursor-pointer"
            onClick={() => onSelect(agent.id)}
          >
            <TableCell>
              <div className="flex items-center gap-2">
                <Bot className="size-4 text-muted-foreground" />
                <span className="font-medium">{agent.name}</span>
                <span className="text-xs text-muted-foreground">#{agent.id}</span>
              </div>
              <div className="text-xs text-muted-foreground">{agent.role}</div>
            </TableCell>
            <TableCell className="text-muted-foreground">
              {agent.owner_username ?? "平台"}
            </TableCell>
            <TableCell>
              <LivenessBadge value={agent.liveness} />
              {agent.status !== "active" ? (
                <span className="ml-1 text-xs text-muted-foreground">
                  {LIFECYCLE[agent.status] ?? agent.status}
                </span>
              ) : null}
            </TableCell>
            <TableCell className="text-muted-foreground">{agent.auto_level}</TableCell>
            <TableCell className="text-right tabular-nums">
              {agent.account ? formatAmount(agent.account.equity) : "—"}
              {agent.account && agent.account.unpriced > 0 ? (
                <span className="ml-1 text-xs text-muted-foreground">
                  {agent.account.unpriced} 只缺价
                </span>
              ) : null}
            </TableCell>
            <TableCell
              className={`text-right tabular-nums ${
                agent.account?.day_pnl != null ? changeClass(agent.account.day_pnl) : ""
              }`}
            >
              {agent.account?.day_pnl != null
                ? formatSignedAmount(agent.account.day_pnl)
                : "—"}
            </TableCell>
            <TableCell className="text-muted-foreground">
              {agent.last_wake_at ? formatBeijingTime(agent.last_wake_at) : "从未"}
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {agent.pending_events}
              {agent.dead_events > 0 ? (
                <span className="ml-1 text-xs text-down">{agent.dead_events} 死信</span>
              ) : null}
            </TableCell>
            <TableCell className="text-muted-foreground">
              {agent.contest ? agent.contest.name : "—"}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function OverviewTab({ detail }: { detail: AdminAgentDetail }) {
  return (
    <div className="space-y-4 text-sm">
      <div className="grid grid-cols-2 gap-x-6">
        <div>
          <Field label="归属" value={detail.owner_username ?? "平台"} />
          <Field label="执行端" value={detail.engine ?? "未绑定"} />
          <Field label="自动档" value={detail.auto_level} />
          <Field label="生命周期" value={LIFECYCLE[detail.status] ?? detail.status} />
          <Field label="在赛" value={detail.contest?.name ?? "—"} />
        </div>
        <div>
          <Field
            label="总资产"
            value={detail.account ? formatAmount(detail.account.equity) : "—"}
          />
          <Field
            label="可用现金"
            value={detail.account ? formatAmount(detail.account.cash) : "—"}
          />
          <Field
            label="持仓市值"
            value={detail.account ? formatAmount(detail.account.market_value) : "—"}
          />
          <Field
            label="今日盈亏"
            value={
              detail.account?.day_pnl != null ? (
                <span className={changeClass(detail.account.day_pnl)}>
                  {formatSignedAmount(detail.account.day_pnl)}
                </span>
              ) : (
                "—"
              )
            }
          />
        </div>
      </div>
      <Separator />
      <div>
        <div className="mb-2 font-medium">授权（mandate）</div>
        <div className="grid grid-cols-2 gap-x-6">
          <Field label="单票上限" value={formatPercent(detail.mandate.max_position_pct)} />
          <Field label="总仓上限" value={formatPercent(detail.mandate.max_gross_pct)} />
          <Field label="单日亏损线" value={formatPercent(detail.mandate.max_daily_loss_pct)} />
          <Field label="单日笔数" value={detail.mandate.max_trades_per_day} />
        </div>
      </div>
      <Separator />
      <div>
        <div className="mb-2 font-medium">唤醒订阅</div>
        <div className="flex flex-wrap gap-1">
          {detail.wake_policy.on.length ? (
            detail.wake_policy.on.map((event) => (
              <Badge key={event} variant="secondary" className="font-normal">
                {event}
              </Badge>
            ))
          ) : (
            <span className="text-muted-foreground">未配置</span>
          )}
        </div>
        <div className="mt-2 text-xs text-muted-foreground">
          优先级 {detail.wake_policy.priority ?? "—"} · 预算{" "}
          {Object.keys(detail.wake_policy.budget).length
            ? JSON.stringify(detail.wake_policy.budget)
            : "—"}
        </div>
      </div>
    </div>
  );
}

function RunsTab({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const runs = useQuery({
    queryKey: ["admin", "agent", agentId, "runs", page],
    queryFn: () => listAdminAgentRuns(agentId, page, 20),
  });
  if (runs.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = runs.data?.items ?? [];
  if (!items.length) return <p className="text-sm text-muted-foreground">还没有唤醒记录。</p>;
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>开始</TableHead>
            <TableHead>状态</TableHead>
            <TableHead>结果</TableHead>
            <TableHead>来源</TableHead>
            <TableHead>授权</TableHead>
            <TableHead className="text-right">耗词</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((run) => (
            <TableRow key={run.id}>
              <TableCell className="text-muted-foreground">
                {formatBeijingTime(run.started_at)}
              </TableCell>
              <TableCell>{run.state}</TableCell>
              <TableCell>{run.outcome ?? "—"}</TableCell>
              <TableCell className="text-muted-foreground">{run.origin || "—"}</TableCell>
              <TableCell>
                <Badge
                  variant={run.access === "full" ? "default" : "secondary"}
                  className="font-normal"
                >
                  {run.access}
                </Badge>
              </TableCell>
              <TableCell className="text-right tabular-nums">{run.token_used}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Pagination pagination={runs.data?.pagination} onChange={setPage} />
    </div>
  );
}

function MemoryTab({ agentId }: { agentId: number }) {
  const memory = useQuery({
    queryKey: ["admin", "agent", agentId, "memory"],
    queryFn: () => getAdminAgentMemory(agentId),
  });
  if (memory.isLoading) return <Skeleton className="h-40 w-full" />;
  const data = memory.data;
  if (!data) return null;
  return (
    <div className="space-y-4 text-sm">
      <div>
        <div className="mb-1 font-medium">立场</div>
        <p className="whitespace-pre-wrap text-muted-foreground">
          {data.desk.thesis || "还没有写下立场。"}
        </p>
      </div>
      {data.agenda.length ? (
        <div>
          <div className="mb-1 font-medium">待回答</div>
          <ul className="space-y-1">
            {data.agenda.map((item) => (
              <li key={item.id} className="flex items-baseline justify-between gap-3">
                <span>{item.question}</span>
                <span className="shrink-0 text-xs text-muted-foreground">
                  {formatBeijingTime(item.due_at)}
                </span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <div>
        <div className="mb-1 font-medium">最近判断</div>
        {data.notes.length ? (
          <ul className="space-y-2">
            {data.notes.map((note) => (
              <li key={note.id} className="rounded-md border p-2">
                <div className="flex items-baseline justify-between gap-2">
                  <span className="font-medium">
                    {note.subject} · {note.claim}
                  </span>
                  <span className="shrink-0 text-xs text-muted-foreground">
                    信心 {formatPercent(note.confidence)}
                  </span>
                </div>
                <p className="mt-1 text-xs text-muted-foreground">{note.evidence}</p>
                <div className="mt-1 text-xs text-muted-foreground">
                  {formatBeijingTime(note.created_at)}
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">还没有笔记。</p>
        )}
      </div>
      {data.plans.length ? (
        <div>
          <div className="mb-1 font-medium">未结束的计划</div>
          <ul className="space-y-2">
            {data.plans.map((plan) => (
              <li key={plan.plan_id} className="rounded-md border p-2">
                <div className="flex items-baseline justify-between gap-2">
                  <span>{plan.thesis}</span>
                  <Badge variant="outline" className="font-normal">
                    {plan.status}
                  </Badge>
                </div>
                <div className="mt-1 text-xs text-muted-foreground">
                  {plan.plan_id} · 到期 {formatBeijingTime(plan.expiry)}
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

function AuditTab({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const audit = useQuery({
    queryKey: ["admin", "agent", agentId, "audit", page],
    queryFn: () => listAdminAgentAudit(agentId, page, 20),
  });
  if (audit.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = audit.data?.items ?? [];
  if (!items.length) return <p className="text-sm text-muted-foreground">还没有审计记录。</p>;
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>时间</TableHead>
            <TableHead>动作</TableHead>
            <TableHead>结果</TableHead>
            <TableHead>trace</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((row) => (
            <TableRow key={row.id}>
              <TableCell className="text-muted-foreground">
                {formatBeijingTime(row.created_at)}
              </TableCell>
              <TableCell>{row.action}</TableCell>
              <TableCell>{row.result}</TableCell>
              <TableCell className="text-xs text-muted-foreground">
                {row.trace_id?.slice(0, 12) ?? "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Pagination pagination={audit.data?.pagination} onChange={setPage} />
    </div>
  );
}

function AgentSheet({
  agentId,
  onClose,
}: {
  agentId: number | null;
  onClose: () => void;
}) {
  const detail = useQuery({
    queryKey: ["admin", "agent", agentId],
    queryFn: () => getAdminAgent(agentId as number),
    enabled: agentId !== null,
  });
  return (
    <Sheet open={agentId !== null} onOpenChange={(open) => !open && onClose()}>
      <SheetContent side="right" className="w-full sm:max-w-2xl">
        <SheetHeader>
          <SheetTitle>
            {detail.data ? (
              <span className="flex items-center gap-2">
                {detail.data.name}
                <LivenessBadge value={detail.data.liveness} />
              </span>
            ) : (
              "Agent"
            )}
          </SheetTitle>
        </SheetHeader>
        {detail.isLoading || !detail.data ? (
          <Skeleton className="mt-4 h-64 w-full" />
        ) : (
          <ScrollArea className="mt-4 h-[calc(100vh-8rem)] pr-3">
            <Tabs defaultValue="overview">
              <TabsList>
                <TabsTrigger value="overview">概览</TabsTrigger>
                <TabsTrigger value="runs">运行账</TabsTrigger>
                <TabsTrigger value="memory">记忆</TabsTrigger>
                <TabsTrigger value="audit">审计</TabsTrigger>
              </TabsList>
              <TabsContent value="overview" className="mt-3">
                <OverviewTab detail={detail.data} />
              </TabsContent>
              <TabsContent value="runs" className="mt-3">
                <RunsTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="memory" className="mt-3">
                <MemoryTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="audit" className="mt-3">
                <AuditTab agentId={detail.data.id} />
              </TabsContent>
            </Tabs>
          </ScrollArea>
        )}
      </SheetContent>
    </Sheet>
  );
}

export function AdminAgentsPage() {
  const [keyword, setKeyword] = useState("");
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(1);
  const [openId, setOpenId] = useState<number | null>(null);

  const agents = useQuery({
    queryKey: ["admin", "agents", keyword, status, page],
    queryFn: () =>
      listAdminAgentPage({ q: keyword, status, page, page_size: 20 }),
  });

  const items = agents.data?.items ?? [];

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-3">
        <CardTitle className="text-base">Agent 管理</CardTitle>
        <div className="flex items-center gap-2">
          <div className="relative">
            <Search className="absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={keyword}
              onChange={(event) => {
                setKeyword(event.target.value);
                setPage(1);
              }}
              placeholder="名称 / 角色"
              className="h-8 w-44 pl-7"
            />
          </div>
          <div className="flex items-center gap-1">
            {[
              { value: "", label: "全部" },
              { value: "online", label: "在线" },
              { value: "idle", label: "空闲" },
              { value: "offline", label: "离线" },
            ].map((option) => (
              <Button
                key={option.value}
                size="sm"
                variant={status === option.value ? "secondary" : "ghost"}
                onClick={() => {
                  setStatus(option.value);
                  setPage(1);
                }}
              >
                {option.label}
              </Button>
            ))}
          </div>
          <Button
            size="icon"
            variant="ghost"
            onClick={() => agents.refetch()}
            aria-label="刷新"
          >
            <RefreshCw className="size-4" />
          </Button>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {agents.isLoading ? (
          <Skeleton className="h-48 w-full" />
        ) : items.length ? (
          <AgentTable items={items} onSelect={setOpenId} />
        ) : (
          <p className="py-10 text-center text-sm text-muted-foreground">
            没有匹配的 Agent。
          </p>
        )}
        <Pagination pagination={agents.data?.pagination} onChange={setPage} unit="个" />
      </CardContent>
      <AgentSheet agentId={openId} onClose={() => setOpenId(null)} />
    </Card>
  );
}
