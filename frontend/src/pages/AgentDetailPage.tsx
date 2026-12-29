import { isIdentityId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { useEffect, useState, type ReactNode } from "react";
import { AlertTriangle, RefreshCw, Settings } from "lucide-react";
import {
  Link,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router";

import { AgentDynamic } from "@/components/agents/agent-dynamic";
import { AgentCurrentStateCards } from "@/components/agents/agent-state-cards";
import { AgentChannelsTab } from "@/components/agents/agent-channels-tab";
import { AgentOverview } from "@/components/agents/agent-overview";
import { AgentSettingsSheet } from "@/components/agents/agent-settings-sheet";
import { AgentMemoryTab } from "@/components/agents/agent-memory-tab";
import { AgentTasks } from "@/components/agents/agent-tasks";
import { AgentOutputs } from "@/components/agents/outputs-tab";
import {
  AccountBindDialog,
  BindEngineDialog,
  ConfirmAgentDialog,
  EditAgentDialog,
} from "@/components/agents/agent-dialogs";
import { AgentToolsPanel } from "@/components/agents/agent-tools-panel";
import { AgentSubscriptions } from "@/components/agents/agent-subscriptions";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useAgentAccounts } from "@/lib/account-queries";
import {
  AGENT_TABS,
  legacyAgentSearchParams,
  legacyAgentTabRedirect,
  resolveAgentTab,
  resolveDynamicFilter,
  resolveDynamicView,
  type DynamicFilter,
  type DynamicView,
} from "@/lib/agent-tabs";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { useMyAgent } from "@/lib/user-queries";
import { engineLabel } from "@/lib/user-auth";

/**
 * agent 详情：内容 tab 从 AGENT_TABS 生成，产出提供 owner 的快照管理入口。
 *
 * - 工具清单单独展示为只读 tab，页头齿轮抽屉保留运行配置、接入与危险操作。
 * - 「动态」= 事件 + 行动 + 日记合流，原子是一轮唤醒；日历是它的月历视图。
 * - tab / view / filter 全部进 URL；旧 `?tab=events|actions|notes|calendar`
 *   会 replace 到新位置，书签不 404（映射见 `lib/agent-tabs.ts`）。
 */
function Hint({ content, children }: { content: string; children: ReactNode }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex">{children}</span>
      </TooltipTrigger>
      <TooltipContent>{content}</TooltipContent>
    </Tooltip>
  );
}

export function AgentDetailPage() {
  const { agentId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const id = agentId ?? "";
  const rawTab = searchParams.get("tab");
  const legacy = legacyAgentTabRedirect(rawTab);
  const tab = resolveAgentTab(rawTab);
  const view = resolveDynamicView(searchParams.get("view") ?? legacy?.view);
  const filter = resolveDynamicFilter(
    searchParams.get("filter") ?? legacy?.filter,
  );
  const agentQuery = useMyAgent(isIdentityId(id) ? id : null);
  const bindings = useAgentAccounts(isIdentityId(id) ? id : null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [dialog, setDialog] = useState<
    "edit" | "bind" | "accounts" | "unbind" | "delete" | null
  >(null);

  // 旧链接只改写一次 URL（replace，不往历史里塞垃圾）；改写后 rawTab 变成新值，
  // legacy 为 null，effect 不再触发。
  useEffect(() => {
    if (!legacy) return;
    setSearchParams(legacyAgentSearchParams(searchParams, legacy), {
      replace: true,
    });
    if (legacy.openSettings) setSettingsOpen(true);
  }, [legacy, searchParams, setSearchParams]);

  const changeTab = (value: string) => {
    const next = new URLSearchParams(searchParams);
    next.delete("view");
    next.delete("filter");
    next.delete("status");
    if (value === "overview") next.delete("tab");
    else next.set("tab", value);
    setSearchParams(next, { replace: true });
  };

  /** 列表 ⇄ 月历用 push：浏览器前进后退能回到上一个视图。 */
  const changeView = (nextView: DynamicView) => {
    const next = new URLSearchParams(searchParams);
    next.set("tab", "dynamic");
    if (nextView === "calendar") {
      next.set("view", "calendar");
      next.delete("filter");
    } else {
      next.delete("view");
    }
    setSearchParams(next);
  };

  const changeFilter = (nextFilter: DynamicFilter) => {
    const next = new URLSearchParams(searchParams);
    next.set("tab", "dynamic");
    next.delete("view");
    if (nextFilter === "all") next.delete("filter");
    else next.set("filter", nextFilter);
    setSearchParams(next, { replace: true });
  };

  const openDynamic = (nextView: DynamicView = "list") => {
    const next = new URLSearchParams(searchParams);
    next.set("tab", "dynamic");
    if (nextView === "calendar") {
      next.set("view", "calendar");
    } else {
      next.delete("view");
    }
    next.delete("filter");
    setSearchParams(next);
  };

  const agent = agentQuery.data;
  if (agentQuery.isLoading) {
    return (
      <div className="space-y-4">
        <PageHeader title="Agent 详情" back={{ to: "/me/agents" }} />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  if (!agent) {
    return (
      <div className="space-y-4">
        <PageHeader title="Agent 详情" back={{ to: "/me/agents" }} />
        <Card>
          <CardContent>
            {agentQuery.error ? (
              <div className="space-y-3">
                <ErrorState
                  inline
                  message={(agentQuery.error as Error).message}
                  onRetry={() => void agentQuery.refetch()}
                />
                <div className="text-center text-sm">
                  <Link to="/me/agents" className="underline">
                    回列表
                  </Link>
                </div>
              </div>
            ) : (
              <EmptyState
                message="找不到这个 agent（可能已经删了）"
                action={
                  <Link to="/me/agents" className="text-sm underline">
                    回列表
                  </Link>
                }
              />
            )}
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>{agent.name}</>}
        back={{ to: "/me/agents", label: "返回 agent 列表" }}
        badges={
          <>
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
              <Badge
                variant="outline"
                className="text-[10px] font-normal text-muted-foreground"
              >
                未安装 listener
              </Badge>
            )}
            {agent.missing_capabilities &&
            agent.missing_capabilities.length > 0 ? (
              <Hint
                content={`缺少 ${agent.missing_capabilities.length} 项能力`}
              >
                <Badge
                  variant="outline"
                  className="gap-1 text-[10px] font-normal"
                >
                  <AlertTriangle className="size-3" />
                  缺能力
                </Badge>
              </Hint>
            ) : null}
          </>
        }
        description={
          <>
            <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
              <span>
                {agent.role || "未设角色"} · 历史 {agent.history_summary.total}{" "}
                条
              </span>
            </div>
          </>
        }
        actions={
          <>
            <Button
              type="button"
              variant="outline"
              size="icon"
              className="size-8"
              aria-label="agent 设置"
              onClick={() => setSettingsOpen(true)}
            >
              <Settings className="size-4" />
            </Button>
          </>
        }
      />

      {agent.listener_conflict_at ? (
        <Alert>
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertTitle>检测到多个 listener 同时认领</AlertTitle>
          <AlertDescription>
            近 1 小时有多个 listener 在认领这个 agent
            {agent.listener_conflict_peers?.length
              ? `（其它进程：${agent.listener_conflict_peers.join("、")}）`
              : ""}
            。同一个 agent 只保留一个 listener，停掉多余的进程即可。
          </AlertDescription>
        </Alert>
      ) : null}
      {agent.memory_conflicts && agent.memory_conflicts.length > 0 ? (
        <Alert>
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertTitle>
            本机有 {agent.memory_conflicts.length} 个记忆冲突副本待合并
          </AlertTitle>
          <AlertDescription>
            {agent.memory_conflicts.join("、")}
            。本地版本保留，服务端版本已另存为同目录的 .server.md 副本；合并后删掉该副本即恢复同步。
          </AlertDescription>
        </Alert>
      ) : null}

      <Tabs value={tab} onValueChange={changeTab} className="space-y-3">
        <TabsList className="h-auto w-full flex-wrap justify-start gap-1">
          {AGENT_TABS.map((item) => (
            <TabsTrigger key={item.value} value={item.value}>
              {item.label}
            </TabsTrigger>
          ))}
        </TabsList>

        <TabsContent value="overview">
          <AgentOverview
            agent={agent}
            bindings={bindings.data}
            bindingsLoading={bindings.isLoading}
            onBindAccounts={() => setDialog("accounts")}
            onOpenDynamic={() => openDynamic("list")}
            onOpenCalendar={() => openDynamic("calendar")}
          />
        </TabsContent>

        <TabsContent value="dynamic">
          <AgentDynamic
            agentId={id}
            view={view}
            filter={filter}
            onViewChange={changeView}
            onFilterChange={changeFilter}
          />
        </TabsContent>

        <TabsContent value="position">
          <AgentCurrentStateCards agentId={id} positionOnly />
        </TabsContent>

        <TabsContent value="subscription">
          <AgentSubscriptions key={id} agentId={id} />
        </TabsContent>

        <TabsContent value="tools">
          <AgentToolsPanel agentId={id} />
        </TabsContent>

        <TabsContent value="channels">
          <AgentChannelsTab agentId={id} />
        </TabsContent>

        <TabsContent value="memory">
          <AgentMemoryTab agentId={id} />
        </TabsContent>

        <TabsContent value="tasks">
          <AgentTasks agentId={id} />
        </TabsContent>

        <TabsContent value="outputs">
          <AgentOutputs key={id} agentId={id} />
        </TabsContent>
      </Tabs>

      <AgentSettingsSheet
        agent={agent}
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        onEdit={() => setDialog("edit")}
        onBind={() => setDialog("bind")}
        onBindAccounts={() => setDialog("accounts")}
        onUnbind={() => setDialog("unbind")}
        onDelete={() => setDialog("delete")}
      />

      {dialog === "edit" ? (
        <EditAgentDialog
          agent={agent}
          open
          onOpenChange={() => setDialog(null)}
        />
      ) : null}
      {dialog === "accounts" ? (
        <AccountBindDialog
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
