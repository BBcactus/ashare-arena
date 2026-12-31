import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ExternalLink, Maximize2, Minimize2, X } from "lucide-react";

import { MemoryGraph3DChart } from "@/components/charts/MemoryGraph3DChart";
import { MemoryGraphChart } from "@/components/charts/MemoryGraphChart";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SearchInput } from "@/components/ui/search-input";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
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
  type AgentMemoryGraph,
  type MemoryGraphClient,
  type MemoryGraphNode,
  type MemoryStatus,
  filterMemoryGraph,
  graphSummary,
  neighborhoodGraph,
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

function NeighborList({
  title,
  slugs,
  graph,
  onSelect,
}: {
  title: string;
  slugs: string[];
  graph: AgentMemoryGraph;
  onSelect: (slug: string) => void;
}) {
  return (
    <div className="space-y-1.5">
      <div className="text-xs font-medium text-muted-foreground">
        {title} <span className="tabular-nums">{slugs.length}</span>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {slugs.map((slug) => (
          <Button
            key={slug}
            type="button"
            size="sm"
            variant="outline"
            className="h-auto max-w-full justify-start whitespace-normal px-2 py-1 text-left text-xs font-normal"
            onClick={() => onSelect(slug)}
          >
            {nodeBySlug(graph, slug)?.title ?? slug}
          </Button>
        ))}
      </div>
    </div>
  );
}

/**
 * 图谱工作区：Obsidian 式操作——搜索、标签 / 孤立筛选、局部图谱（1/2 跳）、
 * 侧栏详情（点节点选中，双击或按钮打开主题）、全屏（Esc 退出）+ 缩放/复位。
 * 状态全部在组件内；全屏只改根容器定位，不卸载图表，缩放和选中不会丢。
 */
function GraphWorkspace({
  graph,
  onOpenTopic,
}: {
  graph: AgentMemoryGraph;
  onOpenTopic: (slug: string) => void;
}) {
  const [query, setQuery] = useState("");
  const [tag, setTag] = useState("");
  const [hideIsolated, setHideIsolated] = useState(false);
  const [showAllLabels, setShowAllLabels] = useState(false);
  const [is3D, setIs3D] = useState(false);
  const [selectedSlug, setSelectedSlug] = useState<string | null>(null);
  const [focusSlug, setFocusSlug] = useState<string | null>(null);
  const [focusDepth, setFocusDepth] = useState(1);
  const [fullscreen, setFullscreen] = useState(false);

  const summary = graphSummary(graph);
  const filtered = useMemo(
    () =>
      filterMemoryGraph(graph, {
        query,
        tag: tag || null,
        hideIsolated,
        includeNeighbors: true,
      }),
    [graph, query, tag, hideIsolated],
  );
  const highlightSlugs = useMemo(
    () => new Set(query.trim() ? filtered.matchedSlugs : []),
    [filtered.matchedSlugs, query],
  );
  const focusActive =
    focusSlug && filtered.graph.nodes.some((node) => node.slug === focusSlug)
      ? focusSlug
      : null;
  const displayedGraph = useMemo(
    () =>
      focusActive
        ? neighborhoodGraph(filtered.graph, focusActive, focusDepth)
        : filtered.graph,
    [filtered.graph, focusActive, focusDepth],
  );
  const displayedSummary = useMemo(() => graphSummary(displayedGraph), [displayedGraph]);
  const selectedNode = nodeBySlug(graph, selectedSlug);
  const filtersActive = Boolean(query.trim() || tag || hideIsolated);

  useEffect(() => {
    if (focusSlug && !filtered.graph.nodes.some((node) => node.slug === focusSlug)) {
      setFocusSlug(null);
    }
  }, [filtered.graph.nodes, focusSlug]);

  useEffect(() => {
    if (!fullscreen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setFullscreen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
    };
  }, [fullscreen]);

  const selectSlug = (slug: string) => {
    setSelectedSlug(slug);
    if (focusActive) setFocusSlug(slug);
  };
  const clearFilters = () => {
    setQuery("");
    setTag("");
    setHideIsolated(false);
    setFocusSlug(null);
  };

  return (
    <div
      className={cn(
        "flex flex-col gap-2 rounded-lg border bg-background/60 p-2",
        fullscreen && "fixed inset-0 z-[80] h-screen w-screen rounded-none bg-background p-3 sm:p-4",
      )}
      data-slot="memory-graph-workspace"
      data-fullscreen={fullscreen ? "true" : "false"}
    >
      <div className="flex flex-wrap items-center gap-2">
        <SearchInput
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onClear={() => setQuery("")}
          placeholder="搜索标题、描述、标签…"
          aria-label="搜索记忆主题"
          className="w-full sm:w-60"
        />
        <Select
          value={tag}
          onChange={(event) => setTag(event.target.value)}
          aria-label="按标签筛选"
          className="h-8 w-auto min-w-[6.5rem] max-w-44 text-xs"
        >
          <option value="">全部标签</option>
          {graph.tags.map((item) => (
            <option key={item.tag} value={item.tag}>
              {item.tag}（{item.slugs.length}）
            </option>
          ))}
        </Select>
        <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Switch
            checked={hideIsolated}
            onCheckedChange={setHideIsolated}
            aria-label="隐藏孤立主题"
          />
          隐藏孤立
        </span>
        <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Switch
            checked={showAllLabels}
            onCheckedChange={setShowAllLabels}
            aria-label="显示全部标签"
          />
          全部标签
        </span>
        {focusActive ? (
          <span className="flex items-center gap-1">
            {([1, 2] as const).map((depth) => (
              <Button
                key={depth}
                type="button"
                size="sm"
                variant={focusDepth === depth ? "default" : "outline"}
                aria-pressed={focusDepth === depth}
                onClick={() => setFocusDepth(depth)}
              >
                {depth} 跳
              </Button>
            ))}
            <Button type="button" size="sm" variant="ghost" onClick={() => setFocusSlug(null)}>
              返回全图
            </Button>
          </span>
        ) : null}
        <span
          className="ml-auto inline-flex items-center rounded-md border p-0.5"
          role="group"
          aria-label="图谱维度切换"
        >
          <Button
            type="button"
            size="sm"
            variant={is3D ? "ghost" : "default"}
            className="h-6 px-2 text-xs"
            aria-pressed={!is3D}
            onClick={() => setIs3D(false)}
          >
            2D
          </Button>
          <Button
            type="button"
            size="sm"
            variant={is3D ? "default" : "ghost"}
            className="h-6 px-2 text-xs"
            aria-pressed={is3D}
            onClick={() => setIs3D(true)}
          >
            3D
          </Button>
        </span>
        <Button
          type="button"
          size="sm"
          variant="outline"
          aria-label={fullscreen ? "退出全屏" : "全屏查看图谱"}
          onClick={() => setFullscreen((value) => !value)}
        >
          {fullscreen ? <Minimize2 /> : <Maximize2 />}
          <span className="hidden sm:inline">{fullscreen ? "退出全屏" : "全屏"}</span>
        </Button>
      </div>

      <div
        className={cn(
          "flex min-h-0 min-w-0 flex-col gap-3",
          fullscreen ? "flex-1 lg:flex-row" : "lg:flex-row",
        )}
      >
        <div
          className={cn(
            "relative min-w-0 flex-1 overflow-hidden rounded-md border bg-muted/20",
            fullscreen && "min-h-0",
          )}
        >
          <div
            aria-hidden
            className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle,rgba(148,163,184,0.2)_1px,transparent_1px)] [background-size:18px_18px]"
          />
          {displayedGraph.nodes.length === 0 ? (
            <div className="relative">
              <EmptyState message="没有匹配的记忆主题" onClear={clearFilters} />
            </div>
          ) : (
            <div className="relative h-full">
              {is3D ? (
                <MemoryGraph3DChart
                  graph={displayedGraph}
                  activeSlug={selectedSlug}
                  onSelect={selectSlug}
                  onOpen={onOpenTopic}
                  highlightSlugs={highlightSlugs}
                  showAllLabels={showAllLabels}
                  className={
                    fullscreen ? "h-full min-h-[240px] w-full" : "h-[360px] w-full sm:h-[460px]"
                  }
                />
              ) : (
                <MemoryGraphChart
                  graph={displayedGraph}
                  activeSlug={selectedSlug}
                  onSelect={selectSlug}
                  onOpen={onOpenTopic}
                  highlightSlugs={highlightSlugs}
                  showAllLabels={showAllLabels}
                  className={
                    fullscreen ? "h-full min-h-[240px] w-full" : "h-[360px] w-full sm:h-[460px]"
                  }
                />
              )}
            </div>
          )}
        </div>

        {selectedNode ? (
          <aside
            className={cn(
              "flex w-full shrink-0 flex-col gap-3 overflow-auto rounded-md border bg-card p-3 text-sm",
              fullscreen
                ? "max-h-56 lg:max-h-none lg:w-80"
                : "max-h-[460px] lg:w-72",
            )}
            aria-label="主题详情"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="break-words font-medium leading-snug">{selectedNode.title}</div>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <StatusBadge status={selectedNode.status} />
                  <span>互引 {selectedNode.degree}</span>
                </div>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-7 shrink-0"
                aria-label="取消选中主题"
                onClick={() => setSelectedSlug(null)}
              >
                <X />
              </Button>
            </div>
            {selectedNode.description ? (
              <p className="text-xs leading-relaxed text-muted-foreground">
                {selectedNode.description}
              </p>
            ) : null}
            {selectedNode.tags.length > 0 ? <TagList tags={selectedNode.tags} /> : null}
            <div className="flex flex-wrap gap-1.5">
              <Button type="button" size="sm" onClick={() => onOpenTopic(selectedNode.slug)}>
                <ExternalLink />
                打开主题
              </Button>
              {focusActive === selectedNode.slug ? (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setFocusSlug(null)}
                >
                  返回全图
                </Button>
              ) : (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setFocusSlug(selectedNode.slug)}
                >
                  聚焦邻域
                </Button>
              )}
            </div>
            <div className="space-y-0.5 text-xs text-muted-foreground">
              <div className="break-all font-mono">{selectedNode.path}</div>
              <div>更新 {formatRecordTime(selectedNode.updated)}</div>
            </div>
            {selectedNode.backlinks.length > 0 ? (
              <NeighborList
                title="引用了它"
                slugs={selectedNode.backlinks}
                graph={graph}
                onSelect={selectSlug}
              />
            ) : null}
            {selectedNode.links.length > 0 ? (
              <NeighborList
                title="它引用了"
                slugs={selectedNode.links}
                graph={graph}
                onSelect={selectSlug}
              />
            ) : null}
          </aside>
        ) : null}
      </div>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <span>
          {displayedSummary.nodes < summary.nodes
            ? `显示 ${displayedSummary.nodes} / ${summary.nodes} 个主题`
            : `${summary.nodes} 个主题`}
          {" · "}
          {displayedSummary.edges} 条互引
          {summary.orphans > 0 ? ` · ${summary.orphans} 个孤立` : ""}
          {focusActive ? " · 局部图谱" : ""}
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
        {filtersActive ? (
          <Button type="button" size="sm" variant="link" className="h-auto p-0 text-xs" onClick={clearFilters}>
            清除筛选
          </Button>
        ) : null}
      </div>
    </div>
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
            <Skeleton className="h-[360px] w-full sm:h-[460px]" />
          ) : summary.nodes === 0 ? (
            <EmptyState
              message={status ? `没有${statusLabel(status)}状态的记忆` : "agent 还没写记忆"}
            />
          ) : (
            <GraphWorkspace
              key={`${agentId}-${status ?? "all"}`}
              graph={graph!}
              onOpenTopic={onOpenTopic}
            />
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
