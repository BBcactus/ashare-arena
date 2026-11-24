import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * 输入栏的共用外壳与尺寸（`docs/chat-ui.md` §3.4）。
 *
 * DM 输入栏与群聊输入栏是同一个交互（多行文本 + 附件 + 发送），只是 DM 多了字数
 * 计数、群聊多了 `@` 选择器。高度 / 圆角 / 内边距 / 按钮尺寸必须一致——两处各写一份
 * 就会像现在这样「DM 比群聊小一号」。样式只在这里定义，别在业务组件里复刻。
 */
export const COMPOSER_OUTER_CLASS =
  "border-t bg-background px-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-2";

export const COMPOSER_SHELL_CLASS =
  "flex items-end gap-2 rounded-xl border bg-background p-1.5 focus-within:ring-2 focus-within:ring-ring";

export const COMPOSER_ICON_BUTTON_CLASS = "size-8 shrink-0";

export const COMPOSER_TEXTAREA_CLASS =
  "min-h-8 resize-none border-0 bg-transparent px-1 py-1.5 text-sm shadow-none focus-visible:ring-0";

/** 输入栏外壳：`flex items-end gap-2 rounded-xl border` 的容器，DM / 群聊共用。 */
export const ComposerShell = React.forwardRef<
  HTMLDivElement,
  React.HTMLAttributes<HTMLDivElement>
>(({ className, ...props }, ref) => (
  <div ref={ref} className={cn(COMPOSER_SHELL_CLASS, className)} {...props} />
));
ComposerShell.displayName = "ComposerShell";
