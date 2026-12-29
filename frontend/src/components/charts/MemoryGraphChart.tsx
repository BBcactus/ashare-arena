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
import { MEMORY_STATUS_COLORS, chartTokens } from "./chart-theme";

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
const TOP_LABEL_COUNT = 12;

/**
 * 节点大小按当前子图度数放大，但封顶——一个被引 30 次的主题不该把图撑散。
 * 孤立主题（degree 0）给最小号，保证标签不互相压。
 */
function symbolSize(degree: number, selected: boolean, matched: boolean): number {
  return 18 + Math.min(degree, 8) * 4 + (selected ? 4 : 0) + (matched ? 3 : 0);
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

  return {
    // 力导向每帧重排，动画只会让「点开的是哪个」难对上；交互热区随数据变化。
    animation: false,
    tooltip: {
      trigger: "item",
      confine: true,
      formatter: (params: unknown) => memoryTooltipHtml(params, graph),
    },
    series: [
      {
        type: "graph",
        layout: "force",
        roam: true,
        draggable: true,
        scaleLimit: { min: 0.2, max: 4 },
        // 节点 id 用 slug（同名主题已在上游收敛），显示名走 title——主题名可能重名。
        data: nodes.map((node) => {
          const degree = degrees.get(node.slug) ?? node.degree;
          const selected = node.slug === activeSlug;
          const matched = hasHighlight ? highlightSlugs!.has(node.slug) : false;
          const dimmed = hasHighlight && !matched;
          const showLabel = showEveryLabel || matched || selected || topLabelSlugs.has(node.slug);
          return {
            id: node.slug,
            name: node.slug,
            symbolSize: symbolSize(degree, selected, matched),
            itemStyle: {
              color: MEMORY_STATUS_COLORS[node.status],
              opacity: dimmed ? 0.22 : 1,
              borderColor: selected || matched ? tokens.text : "transparent",
              borderWidth: selected ? 3 : matched ? 2 : 0,
            },
            label: {
              show: showLabel,
              opacity: dimmed ? 0.35 : 1,
            },
          };
        }),
        links: edges.map((edge) => ({
          source: edge.source,
          target: edge.target,
          lineStyle: {
            opacity: hasHighlight
              ? highlightSlugs!.has(edge.source) || highlightSlugs!.has(edge.target)
                ? 0.7
                : 0.1
              : 0.85,
          },
        })),
        label: {
          show: false,
          position: "right",
          color: tokens.text,
          fontSize: 11,
          formatter: (params: { name?: string }) =>
            titles.get(params.name ?? "") ?? params.name ?? "",
        },
        labelLayout: { hideOverlap: true },
        lineStyle: { color: tokens.grid, width: 1.2, curveness: 0.08, opacity: 0.85 },
        edgeSymbol: ["none", "arrow"],
        edgeSymbolSize: 6,
        emphasis: {
          focus: "adjacency",
          label: { show: true, fontWeight: "bold" },
          lineStyle: { width: 2.4 },
        },
        blur: {
          itemStyle: { opacity: 0.2 },
          lineStyle: { opacity: 0.08 },
        },
        force: {
          repulsion: nodes.length > 120 ? 340 : nodes.length > 60 ? 280 : 230,
          edgeLength: nodes.length > 120 ? [70, 150] : [90, 180],
          gravity: 0.08,
        },
      },
    ],
  };
}

/**
 * 记忆互引图：节点=主题（按 status 着色），边=`[[link]]` / frontmatter `related`。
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
