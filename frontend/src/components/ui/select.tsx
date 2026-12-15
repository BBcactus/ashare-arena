import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * 原生 `<select>` 的统一底座（无新增依赖，保留浏览器原生键盘与读屏语义）。
 *
 * 页面上不再裸写 `<select className="…">`：尺寸、边框、焦点环与禁用态只在这里维护；
 * 具体页面用 `className` 覆盖 h-7 / h-8 等尺寸（tailwind-merge 以后者为准）。
 * 必须配可见 `Label htmlFor` 或 `aria-label`，别只靠占位选项当标签。
 */
const Select = React.forwardRef<
  HTMLSelectElement,
  React.ComponentProps<"select">
>(({ className, ...props }, ref) => (
  <select
    ref={ref}
    className={cn(
      "flex h-9 w-full rounded-md border border-input bg-transparent px-2 text-sm shadow-sm transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50",
      className,
    )}
    {...props}
  />
));
Select.displayName = "Select";

export { Select };
