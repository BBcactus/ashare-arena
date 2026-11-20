import { cn } from "@/lib/utils";

interface SparklineProps {
  values: number[];
  className?: string;
  /** 高亮最新点。 */
  showDot?: boolean;
  /** 面积填充（默认开启）。 */
  area?: boolean;
  width?: number;
  height?: number;
}

/** 极简折线：纯 SVG，无图表库（板块占比/资金走势复用）。 */
export function Sparkline({
  values,
  className,
  showDot = true,
  area = true,
  width = 100,
  height = 30,
}: SparklineProps) {
  const series = values.filter((value) => Number.isFinite(value));
  if (series.length < 2) {
    return <div className={cn("h-[30px] w-full", className)} />;
  }
  const min = Math.min(...series);
  const max = Math.max(...series);
  const span = max - min || 1;
  const pad = 2;
  const innerH = height - pad * 2;
  const stepX = width / (series.length - 1);
  const points = series.map((value, index) => {
    const x = index * stepX;
    const y = pad + innerH - ((value - min) / span) * innerH;
    return [x, y] as const;
  });
  const line = points.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPath = `${line} L${width},${height} L0,${height} Z`;
  const [lastX, lastY] = points[points.length - 1];
  return (
    <svg
      viewBox={`0 0 ${width} ${height}`}
      preserveAspectRatio="none"
      className={cn("h-[30px] w-full overflow-visible", className)}
      aria-hidden
    >
      {area ? <path d={areaPath} fill="currentColor" opacity={0.12} /> : null}
      <path d={line} fill="none" stroke="currentColor" strokeWidth={1.4} vectorEffect="non-scaling-stroke" />
      {showDot ? <circle cx={lastX} cy={lastY} r={2} fill="currentColor" /> : null}
    </svg>
  );
}
