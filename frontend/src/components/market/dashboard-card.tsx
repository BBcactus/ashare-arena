import type * as React from "react";

import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { cn } from "@/lib/utils";

/**
 * 盘面 Dashboard 卡片：桌面（≥900px）固定高度、内部滚动，窄屏自然高度不裁切。
 * `size` 必须走静态映射，Tailwind 才能扫到类名。
 */
const SIZE = {
  /** 自然高度：用于首页横排小卡，卡片本身不出滚动条 */
  auto: "",
  sm: "min-[900px]:h-[220px]",
  md: "min-[900px]:h-[300px]",
  lg: "min-[900px]:h-[360px]",
  xl: "min-[900px]:h-[560px]",
} as const;

export type DashboardCardSize = keyof typeof SIZE;

export function DashboardCard({
  size = "md",
  className,
  ...props
}: React.ComponentProps<typeof Card> & { size?: DashboardCardSize }) {
  return (
    <Card
      className={cn(
        "flex min-h-0 min-w-0 flex-col",
        size === "auto" ? "" : "min-[900px]:overflow-hidden",
        SIZE[size],
        className
      )}
      {...props}
    />
  );
}

/** 卡片头：压缩 shadcn 默认 p-6，并固定在顶部不参与滚动。 */
export function DashboardCardHeader({
  className,
  ...props
}: React.ComponentProps<typeof CardHeader>) {
  return (
    <div
      data-slot="card-header"
      className={cn("shrink-0 px-4 pb-2 pt-4", className)}
      {...props}
    />
  );
}

/** 卡片正文：占满剩余高度并纵向滚动（`min-h-0` 是 flex 滚动的必要条件）。 */
export function DashboardCardBody({
  className,
  scroll = true,
  ...props
}: React.ComponentProps<typeof CardContent> & {
  /** false：内容自然撑开，卡片不出滚动条（横排小卡用） */
  scroll?: boolean;
}) {
  return (
    <CardContent
      className={cn(
        "min-h-0 flex-1 p-3 pt-0",
        scroll ? "overflow-y-auto" : "overflow-visible",
        className
      )}
      {...props}
    />
  );
}
