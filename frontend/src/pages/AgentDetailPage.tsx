import { useState, type ReactNode } from "react";
import {
  AlertTriangle,
  ChevronLeft,
  Link2,
  Pause,
  Pencil,
  Play,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Unlink,
  Wallet,
} from "lucide-react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";

import { AgentConnectCard } from "@/components/agents/agent-connect-card";import { AgentSubscriptionPanel } from "@/components/agents/agent-subscription-panel";
import {
  AgentActions,
  AgentEvents,
  AgentMemory,
  AgentNotes,
} from "@/components/agents/agent-feed";
import { AgentHistory } from "@/components/agents/agent-history";
import { CalendarPage } from "@/pages/CalendarPage";
import {
  BindEngineDialog,
  ConfirmAgentDialog,
  EditAgentDialog,
} from "@/components/agents/agent-dialogs";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useAgentAccounts } from "@/lib/account-queries";
import { formatAmount } from "@/lib/format";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { useMyAgent, useSetAgentStatus } from "@/lib/user-queries";
import { engineLabel } from "@/lib/user-auth";

/**
 * agent 详情的 tab 清单：`?tab=` 白名单与 TabsTrigger 都由这一份生成。
 *
 * 之前白名单是独立的字符串数组，加了 TabsTrigger/TabsContent 却忘了登记，
 * 点进去 URL 变了又被兜底回 overview（「tab 点不开」）。单一来源后不会再有
 * 「有按钮、没白名单」的分叉；新增 tab 时还要在下面补对应 TabsContent。
 */
const AGENT_TABS = [
  { value: "overview", label: "概览" },
  { value: "subscription", label: "订阅" },
  { value: "manage", label: "管理" },
  { value: "events", label: "事件" },
  { value: "actions", label: "行动" },
  { value: "notes", label: "日记" },
  { value: "memory", label: "记忆" },
  { value: "calendar", label: "日历" },
] as const;

/** 徽章悬停说明：一句话，不占版面。 */
function Hint({
  content,
  children,
}: {
  content: string;
  children: ReactNode;
}) {
  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="inline-flex">{children}</span>
        </TooltipTrigger>
        <TooltipContent>{content}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

export function AgentDetailPage() {
  const { agentId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const id = Number(agentId);
  const requestedTab = searchParams.get("tab") ?? "overview";
  const tab = AGENT_TABS.some((item) => item.value === requestedTab)
    ? requestedTab
    : "overview";
  const agentQuery = useMyAgent(Number.isFinite(id) ? id : null);
  const bindings = useAgentAccounts(Number.isFinite(id) ? id : null);
  const [dialog, setDialog] = useState<
    "edit" | "bind" | "unbind" | "delete" | null
  >(null);

  const agent = agentQuery.data;
  const rows = bindings.data?.items ?? [];

  if (agentQuery.isLoading) {
    return <Skeleton className="h-40 w-full" />;
  }

  if (!agent) {
    return (
      <Card>
        <CardContent className="p-4 text-sm text-muted-foreground">
          {agentQuery.error
            ? (agentQuery.error as Error).message
            : "找不到这个 agent（可能已经删了）。"}
          <Link to="/me/agents" className="ml-1 underline">
            回列表
          </Link>
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button asChild variant="ghost" size="icon" className="size-8">
            <Link to="/me/agents" aria-label="返回 agent 列表">
              <ChevronLeft className="size-4" />
            </Link>
          </Button>
          <div>
            <div className="flex flex-wrap items-center gap-1.5">
              <h1 className="text-base font-semibold">{agent.name}</h1>
              <Badge
                variant={agent.status === "active" ? "secondary" : "outline"}
                className="text-[10px] font-normal"
              >
                {labelOf(AGENT_STATUS_LABEL, agent.status)}
              </Badge>
              <Badge variant="outline" className="text-[10px] font-normal">
                {engineLabel(agent.engine)}
              </Badge>
              <span
                className={`size-1.5 rounded-full ${
                  agent.online ? "bg-emerald-500" : "bg-muted-foreground/40"
                }`}
                title={agent.online ? "listener 在线" : "listener 离线"}
              />
              {agent.listener_version ? (
                <Hint content={agent.outdated ? "会自动更新" : "已是最新"}>
                  <Badge
                    variant={agent.outdated ? "outline" : "secondary"}
                    className="gap-1 text-[10px] font-normal"
                  >
                    listener v{agent.listener_version}
                    {agent.outdated ? ` → v${agent.latest_version}` : ""}
                    {agent.outdated ? <RefreshCw className="size-3" /> : null}
                  </Badge>
                </Hint>
              ) : (
                <Badge variant="outline" className="text-[10px] font-normal text-muted-foreground">
                  未安装 listener
                </Badge>
              )}
              {agent.missing_capabilities && agent.missing_capabilities.length > 0 ? (
                <Hint content={`缺少 ${agent.missing_capabilities.length} 项能力`}>
                  <Badge variant="outline" className="gap-1 text-[10px] font-normal">
                    <AlertTriangle className="size-3" />
                    缺能力
                  </Badge>
                </Hint>
              ) : null}
            </div>
            <p className="text-xs text-muted-foreground">
              {agent.role || "未设角色"} · 历史 {agent.history_summary.total} 条
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            onClick={() => setDialog("edit")}
          >
            <Pencil className="mr-1 size-4" />
            编辑
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={() => setDialog("bind")}
          >
            <Link2 className="mr-1 size-4" />
            {agent.engine ? "换引擎" : "绑定引擎"}
          </Button>
        </div>
      </div>

      <Tabs
        value={tab}
        onValueChange={(value) => {
          const next = new URLSearchParams(searchParams);
          if (value === "overview") next.delete("tab");
          else next.set("tab", value);
          setSearchParams(next, { replace: true });
        }}
        className="space-y-3"
      >
        <TabsList className="h-auto w-full flex-wrap justify-start gap-1">
          {AGENT_TABS.map((item) => (
            <TabsTrigger key={item.value} value={item.value}>
              {item.label}
            </TabsTrigger>
          ))}
        </TabsList>

        <TabsContent value="subscription">
          <AgentSubscriptionPanel agentId={id} />
        </TabsContent>

        <TabsContent value="overview" className="space-y-4">
          <AgentConnectCard agentId={id} agentName={agent.name} />

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="flex items-center gap-1.5 text-sm">
                <ShieldCheck className="size-4 text-muted-foreground" />
                权限
              </CardTitle>
            </CardHeader>
            <CardContent className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
              <div>
                <div className="text-[11px] text-muted-foreground">单票上限</div>
                <div className="tabular-nums">
                  {(agent.mandate.max_position_pct * 100).toFixed(0)}%
                </div>
              </div>
              <div>
                <div className="text-[11px] text-muted-foreground">总仓上限</div>
                <div className="tabular-nums">
                  {(agent.mandate.max_gross_pct * 100).toFixed(0)}%
                </div>
              </div>
              <div>
                <div className="text-[11px] text-muted-foreground">日亏熔断</div>
                <div className="tabular-nums">
                  {(agent.mandate.max_daily_loss_pct * 100).toFixed(1)}%
                </div>
              </div>
              <div>
                <div className="text-[11px] text-muted-foreground">每日交易笔数</div>
                <div className="tabular-nums">{agent.mandate.max_trades_per_day}</div>
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm">绑定的股票账户</CardTitle>
            </CardHeader>
            <CardContent className="space-y-1.5">
              {bindings.isLoading ? (
                <Skeleton className="h-14 w-full" />
              ) : rows.length === 0 ? (
                <p className="py-3 text-sm text-muted-foreground">
                  还没绑账户，下不了单。
                </p>
              ) : (
                rows.map((row) => (
                  <div
                    key={row.account_id}
                    className="flex flex-wrap items-center gap-2 rounded-md border p-2"
                  >
                    <Link
                      to={`/me/accounts/${row.account_id}`}
                      className="flex min-w-0 flex-1 items-center gap-2 text-sm hover:underline"
                    >
                      <Wallet className="size-4 shrink-0 text-muted-foreground" />
                      <span className="truncate">{row.name}</span>
                      {row.is_default ? (
                        <Badge variant="secondary" className="text-[10px] font-normal">
                          默认
                        </Badge>
                      ) : null}
                    </Link>
                    <span className="text-xs tabular-nums text-muted-foreground">
                      ¥{formatAmount(row.equity ?? row.cash)}
                    </span>
                  </div>
                ))
              )}
              {bindings.data && rows.length > 0 ? (
                <div className="flex items-center justify-between border-t pt-2 text-[11px] text-muted-foreground">
                  <span>合计</span>
                  <span className="tabular-nums">
                    ¥{formatAmount(rows.reduce((s, r) => s + (r.equity ?? 0), 0))}
                  </span>
                </div>
              ) : null}
            </CardContent>
          </Card>

          <AgentHistory agentId={id} />
        </TabsContent>

        <TabsContent value="manage" className="space-y-4">
          <AgentStatusCard agentId={agent.agent_id} status={agent.status} />

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="flex items-center gap-1.5 text-sm">
                <ShieldCheck className="size-4 text-muted-foreground" />
                边界
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-3">
                <div>
                  <div className="text-[11px] text-muted-foreground">单票上限</div>
                  <div className="tabular-nums">
                    {(agent.mandate.max_position_pct * 100).toFixed(0)}%
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-muted-foreground">总仓上限</div>
                  <div className="tabular-nums">
                    {(agent.mandate.max_gross_pct * 100).toFixed(0)}%
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-muted-foreground">日亏熔断</div>
                  <div className="tabular-nums">
                    {(agent.mandate.max_daily_loss_pct * 100).toFixed(1)}%
                  </div>
                </div>
              </div>
              <div className="flex items-center justify-between gap-2 text-sm">
                <span className="text-[11px] text-muted-foreground">每日交易笔数</span>
                <span className="tabular-nums">
                  {agent.mandate.max_trades_per_day}
                </span>
              </div>
              <Button
                size="sm"
                variant="outline"
                onClick={() => setDialog("edit")}
              >
                <Pencil className="mr-1 size-4" />
                改名字与边界
              </Button>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="flex items-center gap-1.5 text-sm">
                <ShieldAlert className="size-4 text-muted-foreground" />
                危险操作
              </CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap gap-2">
              <Button
                size="sm"
                variant="outline"
                onClick={() => setDialog("unbind")}
              >
                <Unlink className="mr-1 size-4" />
                解绑引擎（保留记忆）
              </Button>
              <Button
                size="sm"
                variant="destructive"
                onClick={() => setDialog("delete")}
              >
                <Trash2 className="mr-1 size-4" />
                删除 agent
              </Button>
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="events">
          <AgentEvents agentId={id} />
        </TabsContent>
        <TabsContent value="actions">
          <AgentActions agentId={id} />
        </TabsContent>
        <TabsContent value="notes">
          <AgentNotes agentId={id} />
        </TabsContent>
        <TabsContent value="memory">
          <AgentMemory agentId={id} />
        </TabsContent>
        <TabsContent value="calendar">
          <CalendarPage agentId={id} />
        </TabsContent>
      </Tabs>

      {dialog === "edit" ? (
        <EditAgentDialog
          agent={agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      ) : null}
      {dialog === "bind" ? (
        <BindEngineDialog
          agent={agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      ) : null}
      {dialog === "unbind" || dialog === "delete" ? (
        <ConfirmAgentDialog
          agent={agent}
          mode={dialog}
          open
          onOpenChange={() => setDialog(null)}
          onDone={
            dialog === "delete" ? () => navigate("/me/agents") : undefined
          }
        />
      ) : null}
    </div>
  );
}

/** 暂停 = 不再被唤醒（唤醒事件留在队列，恢复后补送），持仓与比赛照旧。 */
function AgentStatusCard({
  agentId,
  status,
}: {
  agentId: number;
  status: string;
}) {
  const mutation = useSetAgentStatus(agentId);
  const paused = status === "paused";
  const disabled = status === "disabled";

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm">启停用</CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <Badge
            variant={status === "active" ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {labelOf(AGENT_STATUS_LABEL, status)}
          </Badge>
          {paused ? (
            <span className="text-[11px] text-muted-foreground">
              不再被唤醒；唤醒事件留在队列，恢复后补送，持仓与比赛照旧。
            </span>
          ) : null}
          <Button
            size="sm"
            variant={paused ? "default" : "outline"}
            className="ml-auto"
            disabled={disabled || mutation.isPending}
            onClick={() =>
              mutation.mutate({ agentId, status: paused ? "active" : "paused" })
            }
          >
            {paused ? (
              <Play className="mr-1 size-4" />
            ) : (
              <Pause className="mr-1 size-4" />
            )}
            {mutation.isPending ? "处理中…" : paused ? "恢复唤醒" : "暂停唤醒"}
          </Button>
        </div>
        {disabled ? (
          <p className="text-[11px] text-muted-foreground">
            已停用：不再被唤醒；删除 agent 后历史仍会保留。
          </p>
        ) : null}
        {mutation.error ? (
          <p className="text-[11px] text-destructive">
            {(mutation.error as Error).message}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
