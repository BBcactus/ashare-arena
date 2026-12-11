import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import type { EChartsOption } from "echarts";

import {
  type AgentMemoryGraph,
  type MemoryStatus,
  uniqueGraphNodes,
} from "@/lib/memory-graph";
import { MEMORY_STATUS_COLORS, chartTokens } from "./chart-theme";

interface MemoryGraphChartProps {
  graph: AgentMemoryGraph;
  /** 当前选中主题（详情 tab 里那一个），高亮它和它的邻边。 */
  activeSlug: string | null;
  onSelect: (slug: string) => void;
  className?: string;
}

/**
 * 节点大小按度数（互引条数）放大，但封顶——一个被引 30 次的主题不该把图撑散。
 * 孤立主题（degree 0）给最小号，保证标签不互相压。
 */
function symbolSize(degree: number): number {
  return 22 + Math.min(degree, 8) * 4;
}

/**
 * 悬停提示：节点才出气泡；边的参数里没有 dataType="node"。
 * ECharts 的 tooltip formatter 入参是「单个 / 多个」的联合类型，只在单点时收窄。
 */
function tooltipHtml(params: unknown, graph: AgentMemoryGraph): string {
  const item = params as { dataType?: string; name?: string } | null;
  if (!item || item.dataType !== "node") return "";
  const node = graph.nodes.find((candidate) => candidate.slug === item.name);
  if (!node) return "";
  const parts = [`<strong>${node.title}</strong>`];
  if (node.description) parts.push(node.description);
  parts.push(`${node.tags.length ? node.tags.join(" · ") : "无标签"} · 互引 ${node.degree}`);
  return parts.join("<br/>");
}

function buildOption(graph: AgentMemoryGraph, activeSlug: string | null): EChartsOption {
  const tokens = chartTokens();
  // 节点 id 撞车会让 ECharts 的 graph 布局抛 TypeError 白屏，先按 slug 收敛。
  const { nodes, edges } = uniqueGraphNodes(graph);
  const titles = new Map(nodes.map((node) => [node.slug, node.title]));
  return {
    // 力导向每帧重排，动画只会让「点开的是哪个」难对上；交互热区随数据变化。
    animation: false,
    tooltip: {
      trigger: "item",
      formatter: (params: unknown) => tooltipHtml(params, graph),
    },
    series: [
      {
        type: "graph",
        layout: "force",
        roam: true,
        draggable: true,
        // 节点 id 用 slug（同名主题已在上游收敛），显示名走 title——主题名可能重名。
        data: nodes.map((node) => ({
          id: node.slug,
          name: node.slug,
          symbolSize: symbolSize(node.degree),
          itemStyle: {
            color: MEMORY_STATUS_COLORS[node.status],
            borderColor: node.slug === activeSlug ? tokens.text : "transparent",
            borderWidth: node.slug === activeSlug ? 3 : 0,
          },
        })),
        links: edges.map((edge) => ({
          source: edge.source,
          target: edge.target,
        })),
        label: {
          show: true,
          position: "right",
          color: tokens.text,
          fontSize: 11,
          formatter: (params: { name?: string }) =>
            titles.get(params.name ?? "") ?? params.name ?? "",
        },
        labelLayout: { hideOverlap: true },
        lineStyle: { color: tokens.grid, width: 1.2, curveness: 0.08, opacity: 1 },
        edgeSymbol: ["none", "arrow"],
        edgeSymbolSize: 6,
        emphasis: { focus: "adjacency", lineStyle: { width: 2.4 } },
        force: { repulsion: 240, edgeLength: [80, 160], gravity: 0.06 },
      },
    ],
  };
}

/**
 * 记忆互引图：节点=主题（按 status 着色），边=`[[link]]` / frontmatter `related`。
 * 点节点回调 slug，由面板切到详情（含反向链接）。
 */
export function MemoryGraphChart({
  graph,
  activeSlug,
  onSelect,
  className,
}: MemoryGraphChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<ReturnType<typeof echarts.init> | null>(null);
  const onSelectRef = useRef(onSelect);
  onSelectRef.current = onSelect;

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    const chart = echarts.init(container);
    chartRef.current = chart;

    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(container);
    // 事件只挂一次：数据变化时重挂会叠出多次回调，点一下切两次 tab。
    chart.on("click", (params) => {
      if (params.dataType === "node") onSelectRef.current(params.name);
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
    chart.setOption(buildOption(graph, activeSlug), { notMerge: true });
  }, [graph, activeSlug]);

  return (
    <div
      ref={containerRef}
      className={className ?? "h-[320px] w-full sm:h-[420px]"}
      role="img"
      aria-label={`记忆互引图：${graph.nodes.length} 个主题、${graph.edges.length} 条互引`}
    />
  );
}

export type { MemoryStatus };
