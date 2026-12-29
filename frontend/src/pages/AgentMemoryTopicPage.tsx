import { useQuery } from "@tanstack/react-query";
import { Link, useLocation, useParams, useSearchParams } from "react-router";

import { PageHeader } from "@/components/layout/page-header";
import { StatusBadge, TagList } from "@/components/agents/agent-memory-graph";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { formatRecordTime } from "@/components/agents/agent-record-sheet";
import { nodeBySlug } from "@/lib/memory-graph";
import { adminMemoryGraphClient, ownerMemoryGraphClient } from "@/lib/memory-graph-client";

/** v2 新前缀；v2 与旧 /admin 前缀共用本页，内链要跟随当前前缀。 */
const ADMIN_V2_PREFIX = "/admin-v2";

/**
 * 记忆主题独立详情页：正文 + 反向链接 / 出链。
 *
 * owner 与 admin 共用一份页面，按路径前缀选对应的取数通道（JWT / Cookie）与返回地址；
 * T5.1 起 v2 前缀与旧 `/admin/...` 都挂 v2 后台，内链按当前前缀生成，不串台。
 * 视图与状态筛选从 query 还原（`?tab=memory&view=graph&status=active`），返回后
 * 图谱停在同一屏。
 */
export function AgentMemoryTopicPage() {
  const { agentId = "", slug = "" } = useParams();
  const location = useLocation();
  const [searchParams] = useSearchParams();

  const isAdminV2 =
    location.pathname === ADMIN_V2_PREFIX ||
    location.pathname.startsWith(`${ADMIN_V2_PREFIX}/`);
  const isAdmin =
    isAdminV2 ||
    location.pathname === "/admin" ||
    location.pathname.startsWith("/admin/");
  const client = isAdmin ? adminMemoryGraphClient : ownerMemoryGraphClient;
  const base = isAdminV2
    ? `${ADMIN_V2_PREFIX}/agents/${agentId}`
    : isAdmin
      ? `/admin/agents/${agentId}`
      : `/me/agents/${agentId}`;
  const status = searchParams.get("status");

  const graphQuery = useQuery({
    queryKey: ["memory-graph", agentId, null],
    queryFn: () => client.loadGraph(agentId),
  });
  const node = nodeBySlug(graphQuery.data, slug);
  const fileQuery = useQuery({
    queryKey: ["memory-file", agentId, node?.path ?? null],
    queryFn: () => {
      if (!node) throw new Error("memory.not_found");
      return client.loadFile(agentId, node.path);
    },
    enabled: Boolean(node),
    staleTime: 0,
  });

  const memorySearch = (view: string) => {
    const params = new URLSearchParams({ tab: "memory", view });
    if (status) params.set("status", status);
    return params.toString();
  };
  const back = { to: `${base}?${memorySearch("graph")}`, label: "返回记忆图谱" };
  const topicLink = (target: string) =>
    `${base}/memory/topic/${encodeURIComponent(target)}?${memorySearch("graph")}`;
  const titleOf = (target: string) => nodeBySlug(graphQuery.data, target)?.title ?? target;

  if (graphQuery.isPending) {
    return (
      <div className="space-y-4">
        <PageHeader title="记忆主题" back={back} />
        <Skeleton className="h-60 w-full" />
      </div>
    );
  }

  if (graphQuery.isError) {
    return (
      <div className="space-y-4">
        <PageHeader title="记忆主题" back={back} />
        <ErrorState
          message={graphQuery.error instanceof Error ? graphQuery.error.message : undefined}
          onRetry={() => void graphQuery.refetch()}
        />
      </div>
    );
  }

  if (!node) {
    return (
      <div className="space-y-4">
        <PageHeader title="记忆主题" back={back} />
        <EmptyState message="没有这个主题（可能已被删除或改名）" />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title={node.title}
        back={back}
        badges={<StatusBadge status={node.status} />}
        description={
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
            <span className="font-mono">{node.path}</span>
            <span>更新 {formatRecordTime(node.updated)}</span>
            <TagList tags={node.tags} />
          </div>
        }
      />

      <Card>
        <CardContent className="space-y-4 pt-4">
          {fileQuery.isPending ? (
            <Skeleton className="h-40 w-full" />
          ) : fileQuery.isError ? (
            <ErrorState
              message={fileQuery.error instanceof Error ? fileQuery.error.message : undefined}
              onRetry={() => void fileQuery.refetch()}
              inline
            />
          ) : (
            <Markdown>{fileQuery.data.content}</Markdown>
          )}

          {node.backlinks.length > 0 ? (
            <div className="space-y-2">
              <div className="text-sm font-medium">引用了它</div>
              <div className="flex flex-wrap gap-1.5">
                {node.backlinks.map((target) => (
                  <Button key={target} asChild size="sm" variant="outline">
                    <Link to={topicLink(target)}>{titleOf(target)}</Link>
                  </Button>
                ))}
              </div>
            </div>
          ) : null}

          {node.links.length > 0 ? (
            <div className="space-y-2">
              <div className="text-sm font-medium">它引用了</div>
              <div className="flex flex-wrap gap-1.5">
                {node.links.map((target) => (
                  <Button key={target} asChild size="sm" variant="outline">
                    <Link to={topicLink(target)}>{titleOf(target)}</Link>
                  </Button>
                ))}
              </div>
            </div>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
