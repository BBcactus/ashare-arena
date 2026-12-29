import type { KeyboardEvent } from "react";

/** 表格行的键盘可达样式：焦点可见，且只在行本身获得焦点时显示。 */
export const activatableRowClass =
  "cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring";

/**
 * 行点击的键盘等价：Enter / Space 触发展开或打开详情。
 * 只处理落在行本身的事件，行内按钮（如 trace 链接）自己处理，避免双重触发。
 */
export function rowActivationKeyDown(activate: () => void) {
  return (event: KeyboardEvent<HTMLTableRowElement>) => {
    if (event.target !== event.currentTarget) return;
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    activate();
  };
}
