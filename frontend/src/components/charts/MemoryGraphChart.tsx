import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import type { EChartsOption } from "echarts";
import { Minus, Plus, RotateCcw } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  type AgentMemoryGraph,
  type MemoryStatus,
  graphDegrees,
  memoryTooltipHtml,
  uniqueGraphNodes,
} from "@/lib/memory-graph";
import { cn } from "@/lib/utils";
import { chartTokens, memoryNodeColor } from "./chart-theme";

interface MemoryGraphChartProps {
  graph: AgentMemoryGraph;
  /** 当前选中主题：高亮它和它的邻边。 */
  activeSlug: string | null;
  /** 单击节点：聚焦 / 打开侧栏详情，不直接跳页。 */
  onSelect: (slug: string) => void;
  /** 双击节点：直接打开主题详情页。 */
  onOpen?: (slug: string) => void;
  /** 搜索命中的 slug；非空时未命中节点与边会淡化。 */
  highlightSlugs?: ReadonlySet<string>;
  /** 强制显示全部标签（默认节点多时只显示高分/命中/选中节点的标签）。 */
  showAllLabels?: boolean;
  className?: string;
}

const LABEL_ALL_THRESHOLD = 40;
const TOP_LABEL_COUNT = 8;
const LABEL_MAX_CHARS = 12;

/**
 * 节点大小按当前子图度数开方放大（7px → 最大 ~25px），比线性放大更克制：
 * 高互引主题仍然突出，但不再出现 50px 的大圆把力导向布局撑开。
 */
export function memoryGraphSymbolSize(
  degree: number,
  selected: boolean,
  matched: boolean,
): number {
  const base = 6.5 + Math.min(15, Math.sqrt(Math.max(degree, 0)) * 2.7);
  return Math.round((base + (selected ? 4 : 0) + (matched ? 2 : 0)) * 10) / 10;
}

/**
 * 悬停提示复用 `memoryTooltipHtml`（lib 里做转义与节点查找）：ECharts 的 tooltip 是
 * HTML 汇点，节点文本来自 agent 可写的 memory 文件，不能在这里直接拼接。
 */
function buildOption(
  graph: AgentMemoryGraph,
  activeSlug: string | null,
  highlightSlugs: ReadonlySet<string> | undefined,
  showAllLabels: boolean,
): EChartsOption {
  const tokens = chartTokens();
  // 节点 id 撞车会让 ECharts 的 graph 布局抛 TypeError 白屏，先按 slug 收敛。
  const { nodes, edges } = uniqueGraphNodes(graph);
  const titles = new Map(nodes.map((node) => [node.slug, node.title]));
  const degrees = graphDegrees(nodes, edges);
  const hasHighlight = Boolean(highlightSlugs && highlightSlugs.size > 0);
  const showEveryLabel = showAllLabels || nodes.length <= LABEL_ALL_THRESHOLD;
  const topLabelSlugs = new Set(
    [...nodes]
      .sort(
        (a, b) =>
          (degrees.get(b.slug) ?? 0) - (degrees.get(a.slug) ?? 0) ||
          a.title.localeCompare(b.title),
      )
      .slice(0, TOP_LABEL_COUNT)
      .map((node) => node.slug),
  );
  const activeNeighbors = new Set<string>();
  if (activeSlug) {
    activeNeighbors.add(activeSlug);
    for (const edge of edges) {
      if (edge.source === activeSlug) activeNeighbors.add(edge.target);
      if (edge.target === activeSlug) activeNeighbors.add(edge.source);
    }
  }
  const hasSelection = activeNeighbors.size > 0;

  return {
    // 力导向每帧重排，动画只会让「点开的是哪个」难对上；交互热区随数据变化。
    animation: false,
    tooltip: {
      trigger: "item",
      confine: true,
      backgroundColor: tokens.surface,
      borderColor: tokens.grid,
      borderWidth: 1,
      textStyle: { color: tokens.text, fontSize: 12 },
      extraCssText: "box-shadow: 0 8px 24px rgba(0,0,0,0.18); border-radius: 8px;",
      formatter: (params: unknown) => memoryTooltipHtml(params, graph),
    },
    series: [
      {
        type: "graph",
        layout: "force",
        roam: true,
        draggable: true,
        scaleLimit: { min: 0.25, max: 4 },
        // 节点 id 用 slug（同名主题已在上游收敛），显示名走 title——主题名可能重名。
        data: nodes.map((node) => {
          const degree = degrees.get(node.slug) ?? node.degree;
          const selected = node.slug === activeSlug;
          const matched = hasHighlight ? highlightSlugs!.has(node.slug) : false;
          const dimmed = (hasHighlight && !matched) || (hasSelection && !activeNeighbors.has(node.slug));
          const showLabel = showEveryLabel || matched || selected || topLabelSlugs.has(node.slug);
          const color = memoryNodeColor(node);
          const inactive = node.status !== "active";
          return {
            id: node.slug,
            name: node.slug,
            symbolSize: memoryGraphSymbolSize(degree, selected, matched),
            itemStyle: {
              color,
              opacity: dimmed ? 0.16 : inactive ? 0.8 : 0.95,
              borderColor: selected || matched ? tokens.text : tokens.surface,
              borderWidth: selected ? 2.4 : matched ? 1.4 : 0.8,
              shadowBlur: selected ? 16 : matched ? 10 : 0,
              shadowColor: color,
            },
            label: {
              show: showLabel,
              color: selected || matched ? tokens.text : tokens.muted,
              fontWeight: selected ? 600 : 400,
              opacity: dimmed ? 0.25 : 1,
            },
          };
        }),
        links: edges.map((edge) => {
          const touchesSelected =
            hasSelection && (edge.source === activeSlug || edge.target === activeSlug);
          const dimmedByQuery =
            hasHighlight && !highlightSlugs!.has(edge.source) && !highlightSlugs!.has(edge.target);
          const dimmedBySelection = hasSelection && !touchesSelected;
          return {
            source: edge.source,
            target: edge.target,
            lineStyle: {
              color: touchesSelected ? tokens.muted : tokens.grid,
              opacity: dimmedByQuery || dimmedBySelection ? 0.12 : touchesSelected ? 0.85 : 0.5,
              width: touchesSelected ? 1.8 : 1,
            },
          };
        }),
        label: {
          show: false,
          position: "right",
          distance: 4,
          color: tokens.muted,
          fontSize: 10,
          formatter: (params: { name?: string }) => {
            const title = titles.get(params.name ?? "") ?? params.name ?? "";
            const chars = Array.from(title);
            return chars.length > LABEL_MAX_CHARS
              ? `${chars.slice(0, LABEL_MAX_CHARS).join("")}…`
              : title;
          },
        },
        labelLayout: { hideOverlap: true },
        lineStyle: { color: tokens.grid, width: 1, curveness: 0.12, opacity: 0.5 },
        edgeSymbol: ["none", "arrow"],
        edgeSymbolSize: 4,
        emphasis: {
          focus: "adjacency",
          scale: 1.15,
          label: { show: true, fontWeight: "bold", color: tokens.text },
          lineStyle: { width: 2.2, opacity: 0.9 },
        },
        blur: {
          itemStyle: { opacity: 0.15 },
          lineStyle: { opacity: 0.06 },
          label: { opacity: 0.2 },
        },
        force: {
          repulsion: nodes.length > 120 ? 420 : nodes.length > 60 ? 320 : 240,
          edgeLength: nodes.length > 120 ? [70, 140] : [85, 165],
          gravity: 0.12,
          friction: 0.62,
        },
      },
    ],
  };
}

/**
 * 记忆互引图（2D）：节点=主题（现行按主标签着色、归档灰、过时琥珀），
 * 边=`[[link]]` / frontmatter `related`。
 *
 * 单击节点回调 slug 供面板显示详情 / 局部聚焦；双击直接打开主题。右上角提供
 * 放大 / 缩小 / 复位三个控件（ECharts `graphRoam`），全屏由外层容器控制。
 */
export function MemoryGraphChart({
  graph,
  activeSlug,
  onSelect,
  onOpen,
  highlightSlugs,
  showAllLabels = false,
  className,
}: MemoryGraphChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<ReturnType<typeof echarts.init> | null>(null);
  const optionRef = useRef<EChartsOption | null>(null);
  const onSelectRef = useRef(onSelect);
  const onOpenRef = useRef(onOpen);
  onSelectRef.current = onSelect;
  onOpenRef.current = onOpen;

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const chart = echarts.init(container);
    chartRef.current = chart;

    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(container);
    // 事件只挂一次：数据变化时重挂会叠出多次回调，点一下切两次 tab。
    chart.on("click", (params) => {
      if (params.dataType === "node" && typeof params.name === "string") {
        onSelectRef.current(params.name);
      }
    });
    chart.on("dblclick", (params) => {
      if (params.dataType === "node" && typeof params.name === "string") {
        onOpenRef.current?.(params.name);
      }
    });

    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const option = buildOption(graph, activeSlug, highlightSlugs, showAllLabels);
    optionRef.current = option;
    chart.setOption(option, { notMerge: true });
  }, [graph, activeSlug, highlightSlugs, showAllLabels]);

  const zoomBy = (factor: number) => {
    chartRef.current?.dispatchAction({ type: "graphRoam", seriesIndex: 0, zoom: factor });
  };
  const resetView = () => {
    const chart = chartRef.current;
    if (!chart || !optionRef.current) return;
    chart.setOption(optionRef.current, { notMerge: true });
    chart.resize();
  };

  return (
    <div className={cn("relative", className ?? "h-[320px] w-full sm:h-[420px]")}>
      <div
        ref={containerRef}
        className="h-full w-full"
        role="img"
        aria-label={`记忆互引图：${graph.nodes.length} 个主题、${graph.edges.length} 条互引`}
      />
      <div className="absolute right-2 top-2 z-10 flex flex-col gap-0.5 rounded-md border bg-background/90 p-0.5 shadow-sm backdrop-blur">
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label="放大图谱"
          title="放大"
          onClick={() => zoomBy(1.25)}
        >
          <Plus />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label="缩小图谱"
          title="缩小"
          onClick={() => zoomBy(0.8)}
        >
          <Minus />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label="复位图谱"
          title="复位布局"
          onClick={resetView}
        >
          <RotateCcw />
        </Button>
      </div>
    </div>
  );
}

export type { MemoryStatus };
