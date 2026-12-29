import { copyText } from "@/lib/clipboard";
import { useState } from "react";
import { Check, Copy, TriangleAlert } from "lucide-react";

import { Button } from "@/components/ui/button";

type CopyState = "idle" | "copied" | "failed";

/**
 * 复制一段文本（配对码 / apikey / MCP 配置 / 提示语）。
 *
 * 复制失败必须**说出来**：`copyText` 在焦点被弹层抢走、浏览器不给剪贴板权限时返回
 * `false`，过去这里不看返回值直接显示「已复制」，用户粘出来是空的（2026-12-22 反馈）。
 * 失败时提示手动选中文本复制，并把 `onFailed` 交给调用方弹 toast。
 */
export function CopyButton({
  value,
  label = "复制",
  className,
  variant = "outline",
  size = "sm",
  onCopied,
  onFailed,
  iconOnly = false,
}: {
  value: string;
  label?: string;
  className?: string;
  variant?: "default" | "outline" | "ghost" | "secondary";
  size?: "default" | "sm" | "lg" | "icon";
  onCopied?: () => void;
  onFailed?: () => void;
  iconOnly?: boolean;
}) {
  const [state, setState] = useState<CopyState>("idle");

  const copy = async () => {
    const ok = await copyText(value);
    if (ok) {
      setState("copied");
      onCopied?.();
    } else {
      setState("failed");
      onFailed?.();
    }
    window.setTimeout(() => setState("idle"), 1800);
  };

  const text = state === "copied" ? "已复制" : state === "failed" ? "复制失败" : label;

  return (
    <Button
      type="button"
      variant={variant}
      size={size}
      className={className}
      aria-label={text || "复制"}
      aria-live="polite"
      title={state === "failed" ? "浏览器拒绝写入剪贴板，请手动选中文本复制" : undefined}
      onClick={copy}
    >
      {state === "copied" ? <Check /> : state === "failed" ? <TriangleAlert /> : <Copy />}
      {iconOnly ? null : text}
    </Button>
  );
}
