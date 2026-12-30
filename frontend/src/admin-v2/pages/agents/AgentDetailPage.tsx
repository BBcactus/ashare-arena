import * as React from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/components/ui/tabs";
import {
  adminMeQueryOptions,
  getAdminAgent,
  type AdminAgentDetail,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { isIdentityId, type AgentId } from "@/lib/identity-ids";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { v2Path } from "../../paths";
import { asyncErrorRequestId } from "../../ui/async-content";
import { pageTabSearch, tabFromSearch } from "../../ui/page-tabs";
import { PageHeader } from "../../ui/page-header";
import {
  EmptyState,
  ErrorState,
  TableSkeleton,
  UpdatingNotice,
} from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { AgentLifecycleBadge, LivenessBadge } from "./agent-badges";
import {
  AGENT_DETAIL_GROUPS,
  agentGroupDefaultLeaf,
  resolveAgentDetailTab,
  type AgentDetailGroup,
} from "./agent-model";
import { ApiKeysTab } from "./tabs/ApiKeys";
import { AuditTab } from "./tabs/Audit";
import { AutonomyTab } from "./tabs/Autonomy";
import { ChannelsTab } from "./tabs/Channels";
import { CommitmentsTab } from "./tabs/Commitments";
import { ContextTab } from "./tabs/Context";
import { CostTab } from "./tabs/Cost";
import { MandateTab } from "./tabs/Mandate";
import { MemoryTab } from "./tabs/Memory";
import { OutputsTab } from "./tabs/Outputs";
import { OverviewTab } from "./tabs/Overview";
import { RulesTab } from "./tabs/Rules";
import { RunsTab } from "./tabs/Runs";
import { StyleTab } from "./tabs/Style";
import { SubscriptionsTab } from "./tabs/Subscriptions";
import { ToolsTab } from "./tabs/Tools";

function BackToAgents() {
  return (
    <Button asChild variant="ghost" size="sm">
      <Link to={v2Path("agents")}>返回 Agent 管理</Link>
    </Button>
  );
}

interface AgentTabPermissions {
  readonly canWriteAgent: boolean;
  readonly canWriteMandate: boolean;
  readonly canRotateCredential: boolean;
  readonly canWriteChannels: boolean;
  readonly canRunTask: boolean;
}

function renderMigratedTab(
  tab: ReturnType<typeof resolveAgentDetailTab>["tab"],
  detail: AdminAgentDetail,
  permissions: AgentTabPermissions,
): React.ReactNode {
  switch (tab) {
    case "overview":
      return <OverviewTab detail={detail} />;
    case "mandate":
      return (
        <MandateTab detail={detail} canWrite={permissions.canWriteMandate} />
      );
    case "tools":
      return <ToolsTab agentId={detail.id} canWrite={permissions.canWriteAgent} />;
    case "rules":
      return <RulesTab agentId={detail.id} />;
    case "autonomy":
      return (
        <AutonomyTab agentId={detail.id} canWrite={permissions.canWriteAgent} />
      );
    case "subscriptions":
      return <SubscriptionsTab agentId={detail.id} />;
    case "outputs":
      return <OutputsTab agentId={detail.id} />;
    case "commitments":
      return <CommitmentsTab agentId={detail.id} />;
    case "style":
      return <StyleTab agentId={detail.id} />;
    case "channels":
      return (
        <ChannelsTab agentId={detail.id} canWrite={permissions.canWriteChannels} />
      );
    case "apikeys":
      return (
        <ApiKeysTab agentId={detail.id} canRevoke={permissions.canRotateCredential} />
      );
    case "runs":
      return <RunsTab agentId={detail.id} />;
    case "cost":
      return <CostTab agentId={detail.id} />;
    case "context":
      return <ContextTab agentId={detail.id} />;
    case "memory":
      return <MemoryTab agentId={detail.id} canRetry={permissions.canRunTask} />;
    case "audit":
      return <AuditTab agentId={detail.id} />;
    default:
      return null;
  }
}

function AgentDetailView({ agentId }: { readonly agentId: AgentId }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const resolved = resolveAgentDetailTab(tabFromSearch(searchParams));

  const meQuery = useQuery(adminMeQueryOptions);
  const me = meQuery.data ?? null;
  const permissions: AgentTabPermissions = {
    canWriteAgent: can(me, "agent:agent:write"),
    canWriteMandate: can(me, "risk:mandate:write"),
    canRotateCredential: can(me, "agent:credential:rotate"),
    canWriteChannels: can(me, "notification:notification:write"),
    canRunTask: can(me, "task:job:run"),
  };

  const detailQuery = useQuery({
    queryKey: qk.agents.detail(agentId),
    queryFn: () => getAdminAgent(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const detail = detailQuery.data;
  const hasData = detail !== undefined;
  const isFirstLoading = detailQuery.isLoading && !hasData;
  const isUpdating = detailQuery.isFetching && hasData;
  const staleError = detailQuery.error && hasData ? detailQuery.error : null;

  const handleGroupChange = (groupKey: string) => {
    const group: AgentDetailGroup | undefined = AGENT_DETAIL_GROUPS.find(
      (item) => item.key === groupKey,
    );
    if (!group) return;
    setSearchParams(pageTabSearch(searchParams, agentGroupDefaultLeaf(group)));
  };

  const handleTabChange = (next: string) => {
    if (next === resolved.tab) return;
    setSearchParams(pageTabSearch(searchParams, next));
  };

  let body: React.ReactNode;
  if (!resolved.migrated) {
    body = (
      <Card>
        <CardContent>
          <EmptyState inline message="该分区尚未迁移" />
        </CardContent>
      </Card>
    );
  } else if (isFirstLoading) {
    body = <TableSkeleton rows={6} />;
  } else if (!hasData && detailQuery.error) {
    body = (
      <Card>
        <CardContent>
          <ErrorState
            message={adminErrorMessage(detailQuery.error)}
            requestId={asyncErrorRequestId(detailQuery.error)}
            onRetry={() => {
              void detailQuery.refetch();
            }}
          />
        </CardContent>
      </Card>
    );
  } else if (!hasData) {
    body = (
      <Card>
        <CardContent>
          <EmptyState inline message="找不到这个 Agent" />
        </CardContent>
      </Card>
    );
  } else {
    body = (
      <>
        {staleError ? (
          <>
            <ErrorState
              inline
              message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={() => {
                void detailQuery.refetch();
              }}
            />
            <StatusBadge tone="warning">非最新</StatusBadge>
          </>
        ) : null}
        {isUpdating ? <UpdatingNotice /> : null}
        {renderMigratedTab(resolved.tab, detail, permissions)}
      </>
    );
  }

  return (
    <Tabs
      value={resolved.group.key}
      onValueChange={handleGroupChange}
      className="space-y-4"
      data-slot="agent-detail-page"
    >
      <PageHeader
        title={detail?.name ?? "Agent 详情"}
        badges={
          detail ? (
            <>
              <LivenessBadge liveness={detail.liveness} />
              <AgentLifecycleBadge
                status={detail.status}
                deletedAt={detail.deleted_at}
              />
              {detail.listener_conflict_at ? (
                <StatusBadge tone="warning">多 listener 冲突</StatusBadge>
              ) : null}
              {(detail.memory_conflicts ?? []).length > 0 ? (
                <StatusBadge tone="warning">
                  记忆冲突 {(detail.memory_conflicts ?? []).length}
                </StatusBadge>
              ) : null}
            </>
          ) : undefined
        }
        actions={<BackToAgents />}
        tabs={
          <TabsList className="h-auto w-full flex-wrap justify-start">
            {AGENT_DETAIL_GROUPS.map((group) => (
              <TabsTrigger key={group.key} value={group.key}>
                {group.label}
              </TabsTrigger>
            ))}
          </TabsList>
        }
      />

      {resolved.group.leaves.length > 1 ? (
        <Tabs value={resolved.tab} onValueChange={handleTabChange}>
          <TabsList className="h-auto w-full flex-wrap justify-start">
            {resolved.group.leaves.map((leaf) => (
              <TabsTrigger key={leaf.value} value={leaf.value}>
                {leaf.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
      ) : null}

      <TabsContent value={resolved.group.key} className="mt-0 space-y-3">
        {body}
      </TabsContent>
    </Tabs>
  );
}

/**
 * Agent 详情壳 `/admin-v2/agents/:agentId?tab=`（T2.6 壳 + T2.7 配置类 tab，parity #8）。
 *
 * - 6 组一级 Tab（概览｜配置｜资产｜消息｜凭据与账单｜审计）+ 组内二级 Tab，
 *   URL 始终写 leaf 值（`?tab=overview|mandate|tools|rules|autonomy|subscriptions|outputs|commitments|channels|apikeys|runs|cost|context|memory|audit` 可直达）；
 * - 旧 `?tab=<leaf>` 值全部保留；旧 `?tab=prompts` 映射到 context；
 *   未在本任务迁移的 leaf 显示「该分区尚未迁移」而不是死链；未知值回落概览；
 * - 空白 / 非法 agentId 直接报「Agent 编号无效。」，不发请求；
 * - 六态：首屏骨架、刷新保留旧数据 + 非最新、首载错误带 request_id 与重试、
 *   找不到 / 未绑账户用空态，写操作在各自 tab 内按权限收敛。
 */
export function AgentDetailPage() {
  const params = useParams();
  const rawAgentId = params.agentId ?? "";
  if (!isIdentityId(rawAgentId)) {
    return (
      <div className="space-y-6" data-slot="agent-detail-invalid">
        <PageHeader title="Agent 详情" actions={<BackToAgents />} />
        <Card>
          <CardContent>
            <ErrorState inline message="Agent 编号无效。" />
          </CardContent>
        </Card>
      </div>
    );
  }
  return <AgentDetailView agentId={rawAgentId} />;
}

export default AgentDetailPage;
