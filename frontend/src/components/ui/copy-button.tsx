import { copyText } from "@/lib/clipboard";
import { useState } from "react";
import { Check, Copy } from "lucide-react";

import { Button } from "@/components/ui/button";

/**
 * 复制一段文本（配对码 / apikey / MCP 配置）。
 * 浏览器不给剪贴板权限时静默失败——文本本身是可选中复制的。
 * `onCopied` 给调用方接 toast；按钮自身的「已复制」仍保留（原地反馈）。
 */
export function CopyButton({
  value,
  label = "复制",
  className,
  variant = "outline",
  size = "sm",
  onCopied,
  iconOnly = false,
}: {
  value: string;
  label?: string;
  className?: string;
  variant?: "default" | "outline" | "ghost" | "secondary";
  size?: "default" | "sm" | "lg" | "icon";
  onCopied?: () => void;
  iconOnly?: boolean;
}) {
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    try {
      await copyText(value);
      setCopied(true);
      onCopied?.();
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // 无剪贴板权限（http / 老浏览器）：不打扰用户
    }
  };

  return (
    <Button
      type="button"
      variant={variant}
      size={size}
      className={className}
      aria-label={copied ? "已复制" : label || "复制"}
      onClick={copy}
    >
      {copied ? <Check /> : <Copy />}
      {iconOnly ? null : copied ? "已复制" : label}
    </Button>
  );
}
