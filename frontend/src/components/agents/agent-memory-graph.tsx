import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { MemoryGraphChart } from "@/components/charts/MemoryGraphChart";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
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
  nodeBySlug,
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

function StatusBadge({ status }: { status: MemoryStatus }) {
  return (
    <Badge variant="outline" className={cn("font-normal", MEMORY_STATUS_BADGE_CLASS[status])}>
      {statusLabel(status)}
    </Badge>
  );
}

function TagList({ tags }: { tags: string[] }) {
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

/** 主题卡片：标签墙与详情页的邻接列表共用，点一下切详情。 */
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
}

/**
 * 记忆页的图谱区块：图谱 / 标签墙 / 列表 / 详情（含反向链接）四个 tab。
 *
 * 数据全部来自服务端的只读聚合接口——`memory/<topic>.md` 的 frontmatter 与正文
 * `[[link]]` 已经在后端解析成节点与边，这里只做展示、筛选与跳转。
 */
export function AgentMemoryGraphPanel({ agentId, client }: AgentMemoryGraphPanelProps) {
  const [tab, setTab] = useState("graph");
  const [status, setStatus] = useState<MemoryStatus | null>(null);
  const [activeTag, setActiveTag] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);

  const graphQuery = useQuery({
    queryKey: ["memory-graph", agentId, status],
    queryFn: () => client.loadGraph(agentId, status ?? undefined),
  });
  const graph = graphQuery.data;

  const selectedNode = nodeBySlug(graph, selected);
  const selectedPath = selectedNode?.path ?? null;
  const fileQuery = useQuery({
    queryKey: ["memory-file", agentId, selectedPath],
    queryFn: () => {
      if (!selectedPath) throw new Error("memory.not_found");
      return client.loadFile(agentId, selectedPath);
    },
    enabled: Boolean(selectedPath),
    staleTime: 0,
  });

  const openTopic = (slug: string) => {
    setSelected(slug);
    setTab("detail");
  };

  const summary = graphSummary(graph);
  const tagNodes = nodesForTag(graph, activeTag);
  const listNodes = sortNodesForList(graph?.nodes ?? []);

  return (
    <Tabs value={tab} onValueChange={setTab} className="w-full">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <TabsList>
          <TabsTrigger value="graph">图谱</TabsTrigger>
          <TabsTrigger value="tags">标签墙</TabsTrigger>
          <TabsTrigger value="list">列表</TabsTrigger>
          <TabsTrigger value="detail">详情</TabsTrigger>
        </TabsList>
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

      <TabsContent value="graph">
        {graphQuery.isPending ? (
          <Skeleton className="h-[320px] w-full sm:h-[420px]" />
        ) : summary.nodes === 0 ? (
          <EmptyState
            message={status ? `没有${statusLabel(status)}状态的记忆` : "agent 还没写记忆"}
          />
        ) : (
          <div className="space-y-2">
            <MemoryGraphChart graph={graph!} activeSlug={selected} onSelect={openTopic} />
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
          </div>
        )}
      </TabsContent>

      <TabsContent value="tags">
        {graphQuery.isPending ? (
          <Skeleton className="h-32 w-full" />
        ) : (graph?.tags.length ?? 0) === 0 ? (
          <EmptyState message="还没有主题打了标签" />
        ) : (
          <div className="space-y-3">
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
            {activeTag ? (
              <div className="grid gap-2 sm:grid-cols-2">
                {tagNodes.map((node) => (
                  <TopicCard key={node.slug} node={node} onSelect={openTopic} />
                ))}
              </div>
            ) : (
              <div className="grid gap-2 sm:grid-cols-2">
                {listNodes.map((node) => (
                  <TopicCard key={node.slug} node={node} onSelect={openTopic} />
                ))}
              </div>
            )}
          </div>
        )}
      </TabsContent>

      <TabsContent value="list">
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
                  onClick={() => openTopic(node.slug)}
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
      </TabsContent>

      <TabsContent value="detail">
        {!selectedNode ? (
          <EmptyState message="选一个主题看正文与反向链接" />
        ) : (
          <Card>
            <CardHeader className="gap-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="text-base">{selectedNode.title}</CardTitle>
                <StatusBadge status={selectedNode.status} />
              </div>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
                <span className="font-mono">{selectedNode.path}</span>
                <span>更新 {formatRecordTime(selectedNode.updated)}</span>
                <TagList tags={selectedNode.tags} />
              </div>
            </CardHeader>
            <CardContent className="space-y-4">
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

              {selectedNode.backlinks.length > 0 ? (
                <div className="space-y-2">
                  <div className="text-sm font-medium">引用了它</div>
                  <div className="flex flex-wrap gap-1.5">
                    {selectedNode.backlinks.map((slug) => {
                      const source = nodeBySlug(graph, slug);
                      return (
                        <Button
                          key={slug}
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => openTopic(slug)}
                        >
                          {source?.title ?? slug}
                        </Button>
                      );
                    })}
                  </div>
                </div>
              ) : null}

              {selectedNode.links.length > 0 ? (
                <div className="space-y-2">
                  <div className="text-sm font-medium">它引用了</div>
                  <div className="flex flex-wrap gap-1.5">
                    {selectedNode.links.map((slug) => {
                      const target = nodeBySlug(graph, slug);
                      return (
                        <Button
                          key={slug}
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => openTopic(slug)}
                        >
                          {target?.title ?? slug}
                        </Button>
                      );
                    })}
                  </div>
                </div>
              ) : null}
            </CardContent>
          </Card>
        )}
      </TabsContent>
    </Tabs>
  );
}
