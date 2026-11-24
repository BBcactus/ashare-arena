import { useLayoutEffect, useRef, useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** 默认折叠阈值：约 14 行正文（text-sm + leading-relaxed）。 */
export const COLLAPSE_MAX_HEIGHT = 320;

export interface CollapsibleContentProps {
  children: React.ReactNode;
  /** 折叠时保留的高度（px） */
  maxHeight?: number;
  /** 外层容器（引用方用来控制对齐/排版） */
  className?: string;
  /** 正文容器（文本换行、markdown 样式） */
  contentClassName?: string;
  /** 底部渐隐的起始色，跟着气泡底色走 */
  fadeClassName?: string;
}

/**
 * 长消息默认折叠（`docs/chat-ui.md` §4.4）：
 * 只裁「显示」，正文始终完整留在 DOM 里——复制、引用、审计都不受影响。
 */
export function CollapsibleContent({
  children,
  maxHeight = COLLAPSE_MAX_HEIGHT,
  className,
  contentClassName,
  fadeClassName = "from-card",
}: CollapsibleContentProps) {
  const innerRef = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);

  // 量的是未裁剪的内层自然高度；内容变化（流式转普通消息、撤回）时重算
  useLayoutEffect(() => {
    const element = innerRef.current;
    if (!element) return;
    const check = () => setOverflowing(element.scrollHeight > maxHeight + 8);
    check();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(check);
    observer.observe(element);
    return () => observer.disconnect();
  }, [maxHeight]);

  const clamped = overflowing && !expanded;

  return (
    <div className={cn("relative", className)}>
      <div
        data-collapse={overflowing ? "clamped" : "full"}
        data-expanded={expanded ? "true" : "false"}
        className={cn(clamped && "overflow-hidden")}
        style={clamped ? { maxHeight } : undefined}
      >
        <div ref={innerRef} className={contentClassName}>{children}</div>
      </div>
      {overflowing ? (
        <>
          {clamped ? (
            <div
              aria-hidden
              className={cn(
                "pointer-events-none absolute inset-x-0 bottom-0 h-8 bg-gradient-to-t to-transparent",
                fadeClassName,
              )}
            />
          ) : null}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-collapse-toggle
            aria-expanded={expanded}
            className="mt-0.5 h-6 px-1.5 text-[11px] text-muted-foreground"
            onClick={() => setExpanded((value) => !value)}
          >
            {expanded ? <ChevronUp className="size-3" /> : <ChevronDown className="size-3" />}
            {expanded ? "收起" : "展开全文"}
          </Button>
        </>
      ) : null}
    </div>
  );
}
