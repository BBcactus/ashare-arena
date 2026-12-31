/**
 * 记忆图谱（记忆页多 tab）的类型与纯函数。
 *
 * 后端 `GET /admin/agents/{id}/memory/graph`、`GET /my/agents/{id}/memory/graph`
 * 已经解析好 `memory/<topic>.md` 的 frontmatter（tags / status / updated / related）
 * 与正文 `[[link]]` 互引，前端**只做展示与筛选**，不再重复解析 markdown。
 *
 * 图谱只读：节点是主题文件，边是 agent 自己写下的互引（`related` + 正文 `[[slug]]`），
 * 悬空引用与自引用服务端已剔除。
 */
import { escapeHtml } from "./html-escape.ts";
import type { AgentId } from "@/lib/identity-ids";

/** `docs/agent-memory.md` 固定的三档状态；缺省按 active。 */
export type MemoryStatus = "active" | "archived" | "outdated";

export interface MemoryGraphNode {
  slug: string;
  path: string;
  title: string;
  description: string;
  tags: string[];
  status: MemoryStatus;
  updated: string | null;
  /** frontmatter `related` 原文（可能悬空，仅用于展示「声明了哪些关联」）。 */
  related: string[];
  /** 正文出边，已归一且只含存在的主题。 */
  links: string[];
  /** 入边：哪些主题引用了它。 */
  backlinks: string[];
  /** 入度 + 出度，决定节点大小。 */
  degree: number;
}

export interface MemoryGraphEdge {
  source: string;
  target: string;
}

export interface MemoryGraphTag {
  tag: string;
  slugs: string[];
}

export interface AgentMemoryGraph {
  /** 回显的过滤值；`null` = 未按状态过滤。 */
  status: MemoryStatus | null;
  scanned: number;
  count: number;
  statuses: MemoryStatus[];
  nodes: MemoryGraphNode[];
  edges: MemoryGraphEdge[];
  tags: MemoryGraphTag[];
  scope: string;
  index_path: string;
}

/** 详情面板按路径取的正文（与 `agent-memory-details.tsx` 的预览同一份契约）。 */
export interface MemoryGraphFile {
  path: string;
  content: string;
  updated_at: string | null;
}

/** 管理后台与 owner 两侧走不同鉴权，面板只认这两个加载函数。 */
export interface MemoryGraphClient {
  loadGraph: (agentId: AgentId, status?: MemoryStatus) => Promise<AgentMemoryGraph>;
  loadFile: (agentId: AgentId, path: string) => Promise<MemoryGraphFile>;
}

export const MEMORY_STATUS_LABEL: Record<MemoryStatus, string> = {
  active: "现行",
  archived: "归档",
  outdated: "过时",
};

/** 徽章配色走主题 token（`text-down` 绿 / `text-up` 红 / 灰），不写 hex。 */
export const MEMORY_STATUS_BADGE_CLASS: Record<MemoryStatus, string> = {
  active: "text-down",
  archived: "text-muted-foreground",
  outdated: "text-up",
};

export function statusLabel(status: MemoryStatus): string {
  return MEMORY_STATUS_LABEL[status] ?? MEMORY_STATUS_LABEL.active;
}

/** 按 slug 找节点；找不到（被状态过滤掉 / 悬空）返回 null，调用方不必再判空。 */
export function nodeBySlug(
  graph: AgentMemoryGraph | undefined,
  slug: string | null | undefined,
): MemoryGraphNode | null {
  if (!graph || !slug) return null;
  return graph.nodes.find((node) => node.slug === slug) ?? null;
}

/** 标签墙点标签：大小写不敏感，与后端 tags 聚合口径一致。 */
export function nodesForTag(
  graph: AgentMemoryGraph | undefined,
  tag: string | null,
): MemoryGraphNode[] {
  if (!graph || !tag) return [];
  const wanted = tag.trim().toLocaleLowerCase();
  return graph.nodes.filter((node) =>
    node.tags.some((item) => item.trim().toLocaleLowerCase() === wanted),
  );
}

/** 列表兜底：最近更新的在前（没有 updated 的垫底），同日期按标题。 */
export function sortNodesForList(nodes: MemoryGraphNode[]): MemoryGraphNode[] {
  return [...nodes].sort(
    (a, b) =>
      (b.updated ?? "").localeCompare(a.updated ?? "") ||
      a.title.localeCompare(b.title),
  );
}

/** 按 slug 收敛节点，并丢掉两端不在节点表里的边。
 *
 * 后端已经按 slug 去重；这里再兜一层：ECharts 的 graph 系列按节点 `id` 建表，
 * 重复 id 会让内部节点数组比数据条数少一条，布局阶段对 `undefined` 写 `dataIndex`
 * 直接抛 TypeError，整个记忆页白屏。宁可少画一个点，也不要整页挂掉。
 */
export function uniqueGraphNodes(graph: AgentMemoryGraph): {
  nodes: MemoryGraphNode[];
  edges: MemoryGraphEdge[];
} {
  const nodes: MemoryGraphNode[] = [];
  const seen = new Set<string>();
  for (const node of graph.nodes) {
    if (seen.has(node.slug)) continue;
    seen.add(node.slug);
    nodes.push(node);
  }
  const edges = graph.edges.filter(
    (edge) => seen.has(edge.source) && seen.has(edge.target),
  );
  return { nodes, edges };
}

/** 图例上的计数：节点 / 边 / 标签，以及没有任何互引的孤立主题。 */
export function graphSummary(graph: AgentMemoryGraph | undefined): {
  nodes: number;
  edges: number;
  tags: number;
  orphans: number;
} {
  if (!graph) return { nodes: 0, edges: 0, tags: 0, orphans: 0 };
  return {
    nodes: graph.nodes.length,
    edges: graph.edges.length,
    tags: graph.tags.length,
    orphans: graph.nodes.filter((node) => node.degree === 0).length,
  };
}

/** 图谱筛选条件：搜索 / 标签 / 隐藏孤立；搜索可带一跳邻居做上下文。 */
export interface MemoryGraphFilter {
  query?: string;
  tag?: string | null;
  hideIsolated?: boolean;
  /** 搜索命中时是否保留命中节点的一跳邻居（淡化高亮）。 */
  includeNeighbors?: boolean;
}

export interface FilteredMemoryGraph {
  graph: AgentMemoryGraph;
  /** 搜索命中的 slug（不含仅因 includeNeighbors 带入的邻居）。 */
  matchedSlugs: string[];
}

function queryTerms(query: string): string[] {
  return query
    .trim()
    .toLocaleLowerCase()
    .split(/\s+/)
    .filter(Boolean);
}

/** 搜索匹配：标题 / slug / 描述 / 标签，逗号分隔的多个词按 AND 命中。 */
export function nodeMatchesQuery(node: MemoryGraphNode, query: string): boolean {
  const terms = queryTerms(query);
  if (terms.length === 0) return true;
  const haystack = [node.title, node.slug, node.description, node.tags.join(" ")]
    .join(" ")
    .toLocaleLowerCase();
  return terms.every((term) => haystack.includes(term));
}

/** 按当前节点集合重建标签计数（大小写不敏感，保留先出现的写法）。 */
function deriveTags(nodes: MemoryGraphNode[]): MemoryGraphTag[] {
  const byKey = new Map<string, MemoryGraphTag>();
  for (const node of nodes) {
    for (const raw of node.tags) {
      const tag = raw.trim();
      if (!tag) continue;
      const key = tag.toLocaleLowerCase();
      const existing = byKey.get(key);
      if (existing) existing.slugs.push(node.slug);
      else byKey.set(key, { tag, slugs: [node.slug] });
    }
  }
  return [...byKey.values()].sort((a, b) => b.slugs.length - a.slugs.length || a.tag.localeCompare(b.tag));
}

/** 以节点子集裁出子图：只留两端都在子集里的边，标签计数重算。 */
function subgraphWith(graph: AgentMemoryGraph, keep: Set<string>): AgentMemoryGraph {
  const nodes = graph.nodes.filter((node) => keep.has(node.slug));
  const edges = graph.edges.filter(
    (edge) => keep.has(edge.source) && keep.has(edge.target),
  );
  return { ...graph, nodes, edges, tags: deriveTags(nodes), count: nodes.length };
}

/**
 * 记忆图谱筛选（纯函数）：
 * - tag：大小写不敏感；
 * - hideIsolated：隐藏全图 degree=0 的孤立主题；
 * - query：按标题/slug/描述/标签匹配；`includeNeighbors` 时把命中节点的一跳邻居
 *   一并留在图里（由调用方淡化邻居、突出 matchedSlugs）。
 */
export function filterMemoryGraph(
  graph: AgentMemoryGraph,
  filter: MemoryGraphFilter,
): FilteredMemoryGraph {
  const wantedTag = filter.tag?.trim().toLocaleLowerCase() ?? "";
  const allowed = new Set(
    graph.nodes
      .filter((node) => !filter.hideIsolated || node.degree > 0)
      .filter(
        (node) =>
          !wantedTag ||
          node.tags.some((tag) => tag.trim().toLocaleLowerCase() === wantedTag),
      )
      .map((node) => node.slug),
  );
  const terms = queryTerms(filter.query ?? "");
  const matched = graph.nodes
    .filter((node) => allowed.has(node.slug) && nodeMatchesQuery(node, filter.query ?? ""))
    .map((node) => node.slug);
  if (terms.length === 0) {
    return { graph: subgraphWith(graph, allowed), matchedSlugs: matched };
  }
  const visible = new Set(matched);
  if (filter.includeNeighbors && matched.length > 0) {
    const matchedSet = new Set(matched);
    for (const edge of graph.edges) {
      if (matchedSet.has(edge.source) && allowed.has(edge.target)) visible.add(edge.target);
      if (matchedSet.has(edge.target) && allowed.has(edge.source)) visible.add(edge.source);
    }
  }
  return { graph: subgraphWith(graph, visible), matchedSlugs: matched };
}

/**
 * 局部图谱（成熟图谱工具的「聚焦 / 局部网络」）：以 focusSlug 为圆心做无向 BFS，
 * depth 限制跳数（1=直接互引，2=互引的互引）。focus 不在图中时返回空图。
 */
export function neighborhoodGraph(
  graph: AgentMemoryGraph,
  focusSlug: string | null | undefined,
  depth = 1,
): AgentMemoryGraph {
  if (!focusSlug) return graph;
  const exists = graph.nodes.some((node) => node.slug === focusSlug);
  if (!exists) return subgraphWith(graph, new Set());
  const adjacency = new Map<string, Set<string>>();
  for (const edge of graph.edges) {
    if (!adjacency.has(edge.source)) adjacency.set(edge.source, new Set());
    if (!adjacency.has(edge.target)) adjacency.set(edge.target, new Set());
    adjacency.get(edge.source)!.add(edge.target);
    adjacency.get(edge.target)!.add(edge.source);
  }
  const keep = new Set<string>([focusSlug]);
  let frontier = [focusSlug];
  const hops = Math.max(0, Math.floor(depth));
  for (let step = 0; step < hops; step += 1) {
    const next: string[] = [];
    for (const slug of frontier) {
      for (const neighbor of adjacency.get(slug) ?? []) {
        if (keep.has(neighbor)) continue;
        keep.add(neighbor);
        next.push(neighbor);
      }
    }
    frontier = next;
    if (frontier.length === 0) break;
  }
  return subgraphWith(graph, keep);
}

/** 细粒度互引数：用于图内节点大小（局部子图里只按当前显示的边算，避免撑散）。 */
export function graphDegrees(nodes: MemoryGraphNode[], edges: MemoryGraphEdge[]): Map<string, number> {
  const degrees = new Map<string, number>(nodes.map((node) => [node.slug, 0]));
  for (const edge of edges) {
    if (degrees.has(edge.source)) degrees.set(edge.source, degrees.get(edge.source)! + 1);
    if (degrees.has(edge.target)) degrees.set(edge.target, degrees.get(edge.target)! + 1);
  }
  return degrees;
}

/**
 * ECharts HTML tooltip 的正文：只有节点（`dataType="node"`）出气泡。
 *
 * 节点内容（title / description / tags）来自 agent 可写的 memory 文件，管理端与 owner
 * 端共用这个图——**所有动态文本必须先 `escapeHtml`**，结构标签（`<strong>` / `<br/>`）
 * 只由这里拼。ECharts 的 tooltip 默认是 HTML 渲染，直接拼就是存储 XSS。
 */
export function memoryTooltipHtml(params: unknown, graph: AgentMemoryGraph): string {
  const item = params as { dataType?: string; name?: string } | null;
  if (!item || item.dataType !== "node") return "";
  const node = graph.nodes.find((candidate) => candidate.slug === item.name);
  if (!node) return "";
  const parts = [`<strong>${escapeHtml(node.title)}</strong>`];
  if (node.description) parts.push(escapeHtml(node.description));
  const tags = node.tags.length ? node.tags.join(" · ") : "无标签";
  parts.push(escapeHtml(`${tags} · 互引 ${node.degree}`));
  return parts.join("<br/>");
}
