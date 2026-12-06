import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { MemoryGraphChart } from "@/components/charts/MemoryGraphChart";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatRecordTime } from "@/components/agents/agent-record-sheet";
import type { AgentId } from "@/lib/identity-ids";
import {
  MEMORY_STATUS_BADGE_CLASS,
  type MemoryGraphClient,
  type MemoryGraphNode,
  type MemoryStatus,
  graphSummary,
  nodesForTag,
  sortNodesForList,
  statusLabel,
} from "@/lib/memory-graph";
import { cn } from "@/lib/utils";

const STATUS_FILTERS: { value: MemoryStatus | null; label: string }[] = [
  { value: null, label: "全部" },
  { value: "active", label: "现行" },
  { value: "archived", label: "归档" },
  { value: "outdated", label: "过时" },
];

const VIEWS = [
  { value: "graph", label: "图谱" },
  { value: "tags", label: "标签墙" },
  { value: "list", label: "列表" },
] as const;

type GraphView = (typeof VIEWS)[number]["value"];

export function StatusBadge({ status }: { status: MemoryStatus }) {
  return (
    <Badge variant="outline" className={cn("font-normal", MEMORY_STATUS_BADGE_CLASS[status])}>
      {statusLabel(status)}
    </Badge>
  );
}

export function TagList({ tags }: { tags: string[] }) {
  if (tags.length === 0) return <span className="text-muted-foreground">—</span>;
  return (
    <span className="flex flex-wrap gap-1">
      {tags.map((tag) => (
        <Badge key={tag} variant="secondary" className="font-normal">
          {tag}
        </Badge>
      ))}
    </span>
  );
}

/** 主题卡片：标签墙与列表共用，点一下进独立详情页。 */
function TopicCard({
  node,
  onSelect,
}: {
  node: MemoryGraphNode;
  onSelect: (slug: string) => void;
}) {
  return (
    <button
      type="button"
      onClick={() => onSelect(node.slug)}
      className="flex w-full flex-col gap-1 rounded-md border p-3 text-left transition-colors hover:bg-accent"
    >
      <span className="flex items-center justify-between gap-2">
        <span className="truncate font-medium">{node.title}</span>
        <StatusBadge status={node.status} />
      </span>
      {node.description ? (
        <span className="line-clamp-2 text-sm text-muted-foreground">{node.description}</span>
      ) : null}
      <span className="text-xs text-muted-foreground">
        {formatRecordTime(node.updated)} · 互引 {node.degree}
      </span>
    </button>
  );
}

interface AgentMemoryGraphPanelProps {
  agentId: AgentId;
  /** 管理后台走 Cookie 会话、owner 走 JWT，两边只差取数函数。 */
  client: MemoryGraphClient;
  /** 点主题：由调用方决定跳哪个路由。 */
  onOpenTopic: (slug: string) => void;
  /** 状态筛选进 URL 时由调用方传入；不传则组件内自管（管理后台）。 */
  status?: MemoryStatus | null;
  onStatusChange?: (status: MemoryStatus | null) => void;
}

/**
 * 记忆图谱区块：图谱 / 标签墙 / 列表三个视图（详情已拆成独立页，点主题跳转）。
 *
 * 数据全部来自服务端的只读聚合接口——`memory/<topic>.md` 的 frontmatter 与正文
 * `[[link]]` 已经在后端解析成节点与边，这里只做展示、筛选与跳转。
 */
export function AgentMemoryGraphPanel({
  agentId,
  client,
  onOpenTopic,
  status: statusProp,
  onStatusChange,
}: AgentMemoryGraphPanelProps) {
  const [view, setView] = useState<GraphView>("graph");
  const [innerStatus, setInnerStatus] = useState<MemoryStatus | null>(null);
  const [activeTag, setActiveTag] = useState<string | null>(null);

  const status = statusProp === undefined ? innerStatus : statusProp;
  const setStatus = onStatusChange ?? setInnerStatus;

  const graphQuery = useQuery({
    queryKey: ["memory-graph", agentId, status],
    queryFn: () => client.loadGraph(agentId, status ?? undefined),
  });
  const graph = graphQuery.data;

  const summary = graphSummary(graph);
  const tagNodes = nodesForTag(graph, activeTag);
  const listNodes = sortNodesForList(graph?.nodes ?? []);

  return (
    <div className="w-full space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1" aria-label="记忆视图">
          {VIEWS.map((item) => (
            <Button
              key={item.value}
              type="button"
              size="sm"
              variant={view === item.value ? "default" : "ghost"}
              aria-pressed={view === item.value}
              onClick={() => setView(item.value)}
            >
              {item.label}
            </Button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-1" aria-label="按状态筛选">
          {STATUS_FILTERS.map((item) => (
            <Button
              key={item.label}
              type="button"
              size="sm"
              variant={status === item.value ? "default" : "ghost"}
              aria-pressed={status === item.value}
              onClick={() => setStatus(item.value)}
            >
              {item.label}
            </Button>
          ))}
        </div>
      </div>

      {graphQuery.isError ? (
        <ErrorState
          message={graphQuery.error instanceof Error ? graphQuery.error.message : undefined}
          onRetry={() => void graphQuery.refetch()}
          inline
        />
      ) : null}

      {view === "graph" ? (
        <div className="space-y-2">
          {graphQuery.isPending ? (
            <Skeleton className="h-[320px] w-full sm:h-[420px]" />
          ) : summary.nodes === 0 ? (
            <EmptyState
              message={status ? `没有${statusLabel(status)}状态的记忆` : "agent 还没写记忆"}
            />
          ) : (
            <>
              <MemoryGraphChart graph={graph!} activeSlug={null} onSelect={onOpenTopic} />
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                <span>
                  {summary.nodes} 个主题 · {summary.edges} 条互引
                  {summary.orphans > 0 ? ` · ${summary.orphans} 个孤立` : ""}
                </span>
                <span className="flex items-center gap-2">
                  {(["active", "archived", "outdated"] as const).map((value) => (
                    <span key={value} className="flex items-center gap-1">
                      <span
                        aria-hidden
                        className={cn(
                          "size-2 rounded-full",
                          value === "active" && "bg-down",
                          value === "archived" && "bg-muted-foreground",
                          value === "outdated" && "bg-up",
                        )}
                      />
                      {statusLabel(value)}
                    </span>
                  ))}
                </span>
              </div>
            </>
          )}
        </div>
      ) : null}

      {view === "tags" ? (
        <div className="space-y-3">
          {graphQuery.isPending ? (
            <Skeleton className="h-32 w-full" />
          ) : (graph?.tags.length ?? 0) === 0 ? (
            <EmptyState message="还没有主题打了标签" />
          ) : (
            <>
              <div className="flex flex-wrap gap-1.5">
                {graph!.tags.map((item) => (
                  <Button
                    key={item.tag}
                    type="button"
                    size="sm"
                    variant={activeTag === item.tag ? "default" : "outline"}
                    aria-pressed={activeTag === item.tag}
                    onClick={() => setActiveTag(activeTag === item.tag ? null : item.tag)}
                  >
                    {item.tag}
                    <span className="ml-1 opacity-60">{item.slugs.length}</span>
                  </Button>
                ))}
              </div>
              <div className="grid gap-2 sm:grid-cols-2">
                {(activeTag ? tagNodes : listNodes).map((node) => (
                  <TopicCard key={node.slug} node={node} onSelect={onOpenTopic} />
                ))}
              </div>
            </>
          )}
        </div>
      ) : null}

      {view === "list" ? (
        <div className="space-y-3">
          {graphQuery.isPending ? (
            <Skeleton className="h-40 w-full" />
          ) : listNodes.length === 0 ? (
            <EmptyState message="agent 还没写记忆" />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>主题</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>标签</TableHead>
                  <TableHead className="text-right">互引</TableHead>
                  <TableHead className="text-right">更新</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {listNodes.map((node) => (
                  <TableRow
                    key={node.slug}
                    className="cursor-pointer"
                    onClick={() => onOpenTopic(node.slug)}
                  >
                    <TableCell className="max-w-[16rem]">
                      <span className="block truncate font-medium">{node.title}</span>
                      {node.description ? (
                        <span className="block truncate text-xs text-muted-foreground">
                          {node.description}
                        </span>
                      ) : null}
                    </TableCell>
                    <TableCell>
                      <StatusBadge status={node.status} />
                    </TableCell>
                    <TableCell>
                      <TagList tags={node.tags} />
                    </TableCell>
                    <TableCell className="text-right tabular-nums">{node.degree}</TableCell>
                    <TableCell className="text-right text-muted-foreground">
                      {formatRecordTime(node.updated)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      ) : null}
    </div>
  );
}
