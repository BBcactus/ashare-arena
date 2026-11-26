import * as React from "react";
import { Search, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

export interface SearchInputProps extends React.ComponentProps<"input"> {
  /** 给了就渲染右侧清空按钮（只在有值时出现）。 */
  onClear?: () => void;
}

/**
 * 关键词搜索框：放大镜 + 固定高度。
 *
 * `className` 落在最外层容器上（宽度默认 `w-44`，要更宽就传 `w-full max-w-sm` 之类）。
 * 日期选择器、trace_id 这类筛选输入不是搜索框，别套这个组件。
 */
export function SearchInput({ className, onClear, value, ...props }: SearchInputProps) {
  const hasValue = value !== undefined && value !== null && String(value) !== "";
  return (
    <div className={cn("relative w-44", className)}>
      <Search className="pointer-events-none absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
      <Input
        value={value}
        className={cn("h-8 pl-7 text-xs md:text-xs", onClear && "pr-8")}
        {...props}
      />
      {onClear && hasValue ? (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label="清空搜索"
          className="absolute right-0.5 top-1/2 size-7 -translate-y-1/2"
          onClick={onClear}
        >
          <X />
        </Button>
      ) : null}
    </div>
  );
}
