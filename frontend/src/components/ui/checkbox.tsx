import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * 原生 checkbox 的统一底座：保留原生勾选与键盘语义，不引 radix checkbox 依赖。
 *
 * 与 `<Label htmlFor>` 或包裹式 `<label>` 搭配使用；多选组放进 `<fieldset>`，
 * 需要禁整组时用 fieldset 的 disabled。
 */
const Checkbox = React.forwardRef<
  HTMLInputElement,
  React.ComponentProps<"input">
>(({ className, type = "checkbox", ...props }, ref) => (
  <input
    ref={ref}
    type={type}
    className={cn(
      "size-4 shrink-0 cursor-pointer rounded border-input accent-[hsl(var(--primary))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50",
      className,
    )}
    {...props}
  />
));
Checkbox.displayName = "Checkbox";

export { Checkbox };
