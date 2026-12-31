import { useEffect, useRef, useState } from "react";
import { Minus, Plus, RotateCcw } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  type AgentMemoryGraph,
  type MemoryGraphNode,
  graphDegrees,
  memoryTooltipHtml,
  uniqueGraphNodes,
} from "@/lib/memory-graph";
import { cn } from "@/lib/utils";
import { chartTokens, memoryNodeColor, stableTagHash } from "./chart-theme";

interface MemoryGraph3DChartProps {
  graph: AgentMemoryGraph;
  activeSlug: string | null;
  onSelect: (slug: string) => void;
  onOpen?: (slug: string) => void;
  highlightSlugs?: ReadonlySet<string>;
  showAllLabels?: boolean;
  className?: string;
}

interface SimNode {
  slug: string;
  node: MemoryGraphNode;
  x: number;
  y: number;
  z: number;
  vx: number;
  vy: number;
  vz: number;
  degree: number;
  color: string;
  active: boolean;
}

interface SimEdge {
  source: SimNode;
  target: SimNode;
}

interface SimState {
  nodes: SimNode[];
  bySlug: Map<string, SimNode>;
  edges: SimEdge[];
  topLabelSlugs: Set<string>;
}

interface ProjectedNode {
  node: SimNode;
  x: number;
  y: number;
  depth: number;
  radius: number;
}

const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
const CAMERA_DISTANCE = 1400;
const LABEL_ALL_THRESHOLD = 40;
const TOP_LABEL_COUNT = 8;
const LABEL_MAX_CHARS = 12;
const DEFAULT_YAW = 0.35;
const DEFAULT_PITCH = -0.22;
const DEFAULT_ZOOM = 1;

function buildSimulation(graph: AgentMemoryGraph): SimState {
  const { nodes, edges } = uniqueGraphNodes(graph);
  const degrees = graphDegrees(nodes, edges);
  const simNodes: SimNode[] = nodes.map((node, index) => {
    const fraction = (index + 0.5) / Math.max(nodes.length, 1);
    const polar = Math.acos(1 - 2 * fraction);
    const azimuth = GOLDEN_ANGLE * index;
    const jitter = stableTagHash(node.slug) % 61;
    const radius = 195 + (jitter - 30) * 1.1;
    return {
      slug: node.slug,
      node,
      x: radius * Math.sin(polar) * Math.cos(azimuth),
      y: radius * Math.cos(polar),
      z: radius * Math.sin(polar) * Math.sin(azimuth),
      vx: 0,
      vy: 0,
      vz: 0,
      degree: degrees.get(node.slug) ?? node.degree,
      color: memoryNodeColor(node),
      active: node.status === "active",
    };
  });
  const bySlug = new Map(simNodes.map((node) => [node.slug, node]));
  const simEdges: SimEdge[] = [];
  for (const edge of edges) {
    const source = bySlug.get(edge.source);
    const target = bySlug.get(edge.target);
    if (source && target && source !== target) simEdges.push({ source, target });
  }
  const topLabelSlugs = new Set(
    [...simNodes]
      .sort((a, b) => b.degree - a.degree || a.slug.localeCompare(b.slug))
      .slice(0, TOP_LABEL_COUNT)
      .map((node) => node.slug),
  );
  simulate(simNodes, simEdges, nodes.length > 240 ? 60 : nodes.length > 120 ? 110 : 220);
  return { nodes: simNodes, bySlug, edges: simEdges, topLabelSlugs };
}

/** 轻量 3D 力导向：斥力 + 边弹簧 + 向心引力，跑 N 步后静止，只保留相机旋转。 */
function simulate(nodes: SimNode[], edges: SimEdge[], iterations: number): void {
  const count = nodes.length;
  if (count === 0) return;
  const repulsion = 10500;
  const spring = 0.012;
  const idealLength = 112;
  const gravity = 0.004;
  const damping = 0.8;
  const maxRadius = 305;
  for (let step = 0; step < iterations; step += 1) {
    for (let i = 0; i < count; i += 1) {
      const a = nodes[i];
      for (let j = i + 1; j < count; j += 1) {
        const b = nodes[j];
        let dx = a.x - b.x;
        let dy = a.y - b.y;
        let dz = a.z - b.z;
        const distSq = Math.max(dx * dx + dy * dy + dz * dz, 36);
        const dist = Math.sqrt(distSq);
        const force = repulsion / distSq;
        dx /= dist;
        dy /= dist;
        dz /= dist;
        a.vx += dx * force;
        a.vy += dy * force;
        a.vz += dz * force;
        b.vx -= dx * force;
        b.vy -= dy * force;
        b.vz -= dz * force;
      }
    }
    for (const edge of edges) {
      const a = edge.source;
      const b = edge.target;
      let dx = b.x - a.x;
      let dy = b.y - a.y;
      let dz = b.z - a.z;
      const dist = Math.max(Math.sqrt(dx * dx + dy * dy + dz * dz), 0.001);
      const force = (dist - idealLength) * spring;
      dx /= dist;
      dy /= dist;
      dz /= dist;
      a.vx += dx * force;
      a.vy += dy * force;
      a.vz += dz * force;
      b.vx -= dx * force;
      b.vy -= dy * force;
      b.vz -= dz * force;
    }
    for (const node of nodes) {
      node.vx -= node.x * gravity;
      node.vy -= node.y * gravity;
      node.vz -= node.z * gravity;
      node.vx *= damping;
      node.vy *= damping;
      node.vz *= damping;
      const speed = Math.hypot(node.vx, node.vy, node.vz);
      if (speed > 18) {
        const scale = 18 / speed;
        node.vx *= scale;
        node.vy *= scale;
        node.vz *= scale;
      }
      node.x += node.vx;
      node.y += node.vy;
      node.z += node.vz;
      const radius = Math.hypot(node.x, node.y, node.z);
      if (radius > maxRadius) {
        const scale = maxRadius / radius;
        node.x *= scale;
        node.y *= scale;
        node.z *= scale;
      }
    }
  }
  for (const node of nodes) {
    node.vx = 0;
    node.vy = 0;
    node.vz = 0;
  }
}

function truncatedLabel(title: string): string {
  const chars = Array.from(title);
  return chars.length > LABEL_MAX_CHARS ? `${chars.slice(0, LABEL_MAX_CHARS).join("")}…` : title;
}

function nodeStyleRadius(degree: number, selected: boolean, matched: boolean): number {
  const base = 4.4 + Math.min(10, Math.sqrt(Math.max(degree, 0)) * 1.9);
  return base + (selected ? 2.2 : 0) + (matched ? 1.2 : 0);
}

/**
 * 记忆互引图（3D）：不依赖 WebGL/额外库的 Canvas 透视投影渲染。
 * 拖动旋转、滚轮缩放、单击选中、双击打开；自动缓慢旋转（减少动态偏好时关闭）。
 */
export function MemoryGraph3DChart({
  graph,
  activeSlug,
  onSelect,
  onOpen,
  highlightSlugs,
  showAllLabels = false,
  className,
}: MemoryGraph3DChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const simRef = useRef<SimState | null>(null);
  const projectedRef = useRef<ProjectedNode[]>([]);
  const graphRef = useRef(graph);
  const activeSlugRef = useRef(activeSlug);
  const highlightRef = useRef(highlightSlugs);
  const showAllLabelsRef = useRef(showAllLabels);
  const onSelectRef = useRef(onSelect);
  const onOpenRef = useRef(onOpen);
  const yawRef = useRef(DEFAULT_YAW);
  const pitchRef = useRef(DEFAULT_PITCH);
  const zoomRef = useRef(DEFAULT_ZOOM);
  const dragRef = useRef<{ x: number; y: number; yaw: number; pitch: number; moved: boolean } | null>(
    null,
  );
  const hoveredRef = useRef<string | null>(null);
  const [hovered, setHovered] = useState<{ slug: string; x: number; y: number } | null>(null);

  graphRef.current = graph;
  activeSlugRef.current = activeSlug;
  highlightRef.current = highlightSlugs;
  showAllLabelsRef.current = showAllLabels;
  onSelectRef.current = onSelect;
  onOpenRef.current = onOpen;

  useEffect(() => {
    simRef.current = buildSimulation(graph);
    yawRef.current = DEFAULT_YAW;
    pitchRef.current = DEFAULT_PITCH;
    zoomRef.current = DEFAULT_ZOOM;
    hoveredRef.current = null;
    setHovered(null);
  }, [graph]);

  useEffect(() => {
    const canvas = canvasRef.current;
    const container = containerRef.current;
    if (!canvas || !container) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const reduceMotion =
      typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    let frame = 0;
    let width = 0;
    let height = 0;

    const resize = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = container.clientWidth;
      height = container.clientHeight;
      if (width <= 0 || height <= 0) return;
      const pixelWidth = Math.round(width * dpr);
      const pixelHeight = Math.round(height * dpr);
      if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
        canvas.width = pixelWidth;
        canvas.height = pixelHeight;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(container);

    const project = (state: SimState, w: number, h: number): ProjectedNode[] => {
      const yaw = yawRef.current;
      const pitch = pitchRef.current;
      const cosYaw = Math.cos(yaw);
      const sinYaw = Math.sin(yaw);
      const cosPitch = Math.cos(pitch);
      const sinPitch = Math.sin(pitch);
      const baseScale = (Math.min(w, h) / 640) * zoomRef.current;
      const sizeFactor = Math.max(0.75, Math.min(1.4, Math.min(w, h) / 520));
      const result: ProjectedNode[] = [];
      for (const node of state.nodes) {
        const x1 = node.x * cosYaw - node.z * sinYaw;
        const z1 = node.x * sinYaw + node.z * cosYaw;
        const y2 = node.y * cosPitch - z1 * sinPitch;
        const z2 = node.y * sinPitch + z1 * cosPitch;
        const perspective = CAMERA_DISTANCE / (CAMERA_DISTANCE + z2);
        const selected = node.slug === activeSlugRef.current;
        const matched = Boolean(highlightRef.current?.has(node.slug));
        result.push({
          node,
          x: w / 2 + x1 * baseScale * perspective,
          y: h / 2 + y2 * baseScale * perspective,
          depth: z2,
          radius: nodeStyleRadius(node.degree, selected, matched) * perspective * sizeFactor,
        });
      }
      result.sort((a, b) => b.depth - a.depth);
      return result;
    };

    const draw = () => {
      frame = requestAnimationFrame(draw);
      resize();
      const state = simRef.current;
      if (!state || width <= 0 || height <= 0) return;
      if (!reduceMotion && !dragRef.current) {
        yawRef.current += 0.0014;
      }
      const tokens = chartTokens();
      const active = activeSlugRef.current;
      const highlight = highlightRef.current;
      const hasHighlight = Boolean(highlight && highlight.size > 0);
      const showEveryLabel = showAllLabelsRef.current || state.nodes.length <= LABEL_ALL_THRESHOLD;
      const neighbors = new Set<string>();
      if (active) {
        neighbors.add(active);
        for (const edge of state.edges) {
          if (edge.source.slug === active) neighbors.add(edge.target.slug);
          if (edge.target.slug === active) neighbors.add(edge.source.slug);
        }
      }
      const hasSelection = neighbors.size > 0;
      const projected = project(state, width, height);
      const positionBySlug = new Map(projected.map((item) => [item.node.slug, item]));
      projectedRef.current = projected;
      const labels: Array<{
        item: ProjectedNode;
        label: string;
        priority: number;
        strong: boolean;
        dimmed: boolean;
      }> = [];

      ctx.clearRect(0, 0, width, height);

      // 边：先画，压在节点下面。
      for (const edge of state.edges) {
        const a = positionBySlug.get(edge.source.slug);
        const b = positionBySlug.get(edge.target.slug);
        if (!a || !b) continue;
        const touchesSelected =
          hasSelection && (edge.source.slug === active || edge.target.slug === active);
        const dimmedByQuery =
          hasHighlight && !highlight!.has(edge.source.slug) && !highlight!.has(edge.target.slug);
        const dimmedBySelection = hasSelection && !touchesSelected;
        const opacity = dimmedByQuery || dimmedBySelection ? 0.05 : touchesSelected ? 0.5 : 0.24;
        ctx.globalAlpha = opacity;
        ctx.strokeStyle = touchesSelected ? tokens.muted : tokens.grid;
        ctx.lineWidth = touchesSelected ? 1.5 : 0.9;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
      }

      // 节点：由远到近绘制（projected 已按 depth 降序）。
      for (const item of projected) {
        const { node, x, y, radius } = item;
        if (x < -40 || y < -40 || x > width + 40 || y > height + 40) continue;
        const selected = node.slug === active;
        const matched = Boolean(highlight?.has(node.slug));
        const dimmed = (hasHighlight && !matched) || (hasSelection && !neighbors.has(node.slug));
        const depthFade = Math.max(0.55, Math.min(1, 1 - item.depth / 700));
        ctx.globalAlpha = dimmed ? 0.12 : (node.active ? 0.94 : 0.78) * depthFade;
        ctx.beginPath();
        ctx.arc(x, y, radius, 0, Math.PI * 2);
        ctx.fillStyle = node.color;
        if (selected || matched) {
          ctx.shadowColor = node.color;
          ctx.shadowBlur = selected ? 16 : 9;
        }
        ctx.fill();
        ctx.shadowBlur = 0;
        if (selected || matched) {
          ctx.globalAlpha = dimmed ? 0.25 : 0.95;
          ctx.lineWidth = selected ? 2 : 1.2;
          ctx.strokeStyle = tokens.text;
          ctx.stroke();
        }
        const hoveredNow = hoveredRef.current === node.slug;
        const showLabel =
          hoveredNow ||
          selected ||
          matched ||
          showEveryLabel ||
          state.topLabelSlugs.has(node.slug);
        if (showLabel) {
          const priority = hoveredNow || selected ? 0 : matched ? 1 : state.topLabelSlugs.has(node.slug) ? 2 : 3;
          labels.push({
            item,
            label: truncatedLabel(node.node.title),
            priority,
            strong: selected || matched || hoveredNow,
            dimmed,
          });
        }
      }

      // 标签：按优先级贪心避让，避免节点密集处文字叠成一团。
      labels.sort((a, b) => a.priority - b.priority || b.item.depth - a.item.depth);
      const placed: Array<[number, number, number, number]> = [];
      for (const label of labels) {
        const { item, strong, dimmed, priority } = label;
        const fontSize = 10 + (item.node.slug === active ? 1 : 0);
        ctx.font = `${strong ? 600 : 500} ${fontSize}px ui-sans-serif, system-ui, sans-serif`;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        const textWidth = ctx.measureText(label.label).width;
        const lx = item.x + item.radius + 4;
        const ly = item.y;
        if (lx + textWidth > width - 4 || lx < 0) continue;
        const rect: [number, number, number, number] = [
          lx - 1,
          ly - fontSize / 2 - 2,
          lx + textWidth + 2,
          ly + fontSize / 2 + 2,
        ];
        const collides = placed.some(
          (other) =>
            rect[0] < other[2] && rect[2] > other[0] && rect[1] < other[3] && rect[3] > other[1],
        );
        if (collides && priority > 1) continue;
        placed.push(rect);
        ctx.lineJoin = "round";
        ctx.lineWidth = 3;
        ctx.strokeStyle = tokens.surface;
        ctx.globalAlpha = dimmed ? 0.22 : strong ? 0.98 : 0.82;
        ctx.strokeText(label.label, lx, ly);
        ctx.fillStyle = strong ? tokens.text : tokens.muted;
        ctx.fillText(label.label, lx, ly);
      }
      ctx.globalAlpha = 1;
    };
    frame = requestAnimationFrame(draw);

    const pick = (clientX: number, clientY: number): ProjectedNode | null => {
      const rect = canvas.getBoundingClientRect();
      const x = clientX - rect.left;
      const y = clientY - rect.top;
      // projected 从远到近排序，倒序（近→远）命中优先。
      for (let index = projectedRef.current.length - 1; index >= 0; index -= 1) {
        const item = projectedRef.current[index];
        if (Math.hypot(item.x - x, item.y - y) <= item.radius + 5) return item;
      }
      return null;
    };

    const onPointerDown = (event: PointerEvent) => {
      if (event.button !== 0) return;
      dragRef.current = {
        x: event.clientX,
        y: event.clientY,
        yaw: yawRef.current,
        pitch: pitchRef.current,
        moved: false,
      };
      canvas.setPointerCapture(event.pointerId);
    };
    const onPointerMove = (event: PointerEvent) => {
      const drag = dragRef.current;
      const rect = canvas.getBoundingClientRect();
      if (drag) {
        const dx = event.clientX - drag.x;
        const dy = event.clientY - drag.y;
        if (Math.abs(dx) + Math.abs(dy) > 4) drag.moved = true;
        if (drag.moved) {
          yawRef.current = drag.yaw + dx * 0.0075;
          pitchRef.current = Math.max(-1.25, Math.min(1.25, drag.pitch + dy * 0.0075));
          hoveredRef.current = null;
          setHovered(null);
        }
        return;
      }
      const hit = pick(event.clientX, event.clientY);
      const slug = hit?.node.slug ?? null;
      if (slug !== hoveredRef.current) hoveredRef.current = slug;
      if (hit) {
        setHovered({ slug: hit.node.slug, x: event.clientX - rect.left, y: event.clientY - rect.top });
        canvas.style.cursor = "pointer";
      } else {
        setHovered(null);
        canvas.style.cursor = "grab";
      }
    };
    const onPointerUp = (event: PointerEvent) => {
      const drag = dragRef.current;
      dragRef.current = null;
      if (!drag) return;
      try {
        canvas.releasePointerCapture(event.pointerId);
      } catch {
        // 指针已释放时忽略
      }
      if (drag.moved) return;
      const hit = pick(event.clientX, event.clientY);
      if (hit) {
        onSelectRef.current(hit.node.slug);
      }
    };
    const onPointerLeave = () => {
      hoveredRef.current = null;
      dragRef.current = null;
      setHovered(null);
      canvas.style.cursor = "grab";
    };
    const onDoubleClick = (event: MouseEvent) => {
      const hit = pick(event.clientX, event.clientY);
      if (hit) onOpenRef.current?.(hit.node.slug);
    };
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12;
      zoomRef.current = Math.max(0.45, Math.min(2.6, zoomRef.current * factor));
    };

    canvas.style.cursor = "grab";
    canvas.addEventListener("pointerdown", onPointerDown);
    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerup", onPointerUp);
    canvas.addEventListener("pointerleave", onPointerLeave);
    canvas.addEventListener("dblclick", onDoubleClick);
    canvas.addEventListener("wheel", onWheel, { passive: false });

    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      canvas.removeEventListener("pointerdown", onPointerDown);
      canvas.removeEventListener("pointermove", onPointerMove);
      canvas.removeEventListener("pointerup", onPointerUp);
      canvas.removeEventListener("pointerleave", onPointerLeave);
      canvas.removeEventListener("dblclick", onDoubleClick);
      canvas.removeEventListener("wheel", onWheel);
    };
  }, []);

  const zoomBy = (factor: number) => {
    zoomRef.current = Math.max(0.45, Math.min(2.6, zoomRef.current * factor));
  };
  const resetView = () => {
    yawRef.current = DEFAULT_YAW;
    pitchRef.current = DEFAULT_PITCH;
    zoomRef.current = DEFAULT_ZOOM;
  };

  return (
    <div className={cn("relative", className ?? "h-[320px] w-full sm:h-[420px]")}>
      <div ref={containerRef} className="absolute inset-0 overflow-hidden">
        <canvas
          ref={canvasRef}
          className="h-full w-full touch-none select-none"
          role="img"
          aria-label={`记忆互引图 3D：${graph.nodes.length} 个主题、${graph.edges.length} 条互引`}
        />
      </div>
      {hovered ? (
        <div
          className="pointer-events-none absolute z-20 max-w-[280px] -translate-x-1/2 -translate-y-[calc(100%+12px)] rounded-lg border bg-popover px-2.5 py-2 text-xs leading-relaxed text-popover-foreground shadow-lg"
          style={{ left: hovered.x, top: hovered.y }}
          dangerouslySetInnerHTML={{
            __html: memoryTooltipHtml(
              { dataType: "node", name: hovered.slug },
              graphRef.current,
            ),
          }}
        />
      ) : null}
      <div className="pointer-events-none absolute bottom-2 left-2 rounded bg-background/70 px-1.5 py-0.5 text-[10px] text-muted-foreground backdrop-blur">
        拖动旋转 · 滚轮缩放 · 双击打开
      </div>
      <div className="absolute right-2 top-2 z-10 flex flex-col gap-0.5 rounded-md border bg-background/90 p-0.5 shadow-sm backdrop-blur">
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label="放大图谱"
          title="放大"
          onClick={() => zoomBy(1.2)}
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
          onClick={() => zoomBy(1 / 1.2)}
        >
          <Minus />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label="复位视图"
          title="复位视角"
          onClick={resetView}
        >
          <RotateCcw />
        </Button>
      </div>
    </div>
  );
}
