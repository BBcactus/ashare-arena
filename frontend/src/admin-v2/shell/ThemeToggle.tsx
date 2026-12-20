import { Moon, Sun } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { AdminTheme } from "./preferences";

export interface ThemeToggleProps {
  readonly theme: AdminTheme;
  readonly onToggleTheme: () => void;
  readonly className?: string;
}

/** 亮/暗切换（`<html class="dark">` + localStorage["admin-v2:theme"]，状态在 AdminShell）。 */
export function ThemeToggle({ theme, onToggleTheme, className }: ThemeToggleProps) {
  const isDark = theme === "dark";
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      className={cn("size-9 shrink-0", className)}
      aria-label={isDark ? "切换到亮色主题" : "切换到暗色主题"}
      onClick={onToggleTheme}
    >
      {isDark ? (
        <Sun className="size-4" aria-hidden="true" />
      ) : (
        <Moon className="size-4" aria-hidden="true" />
      )}
    </Button>
  );
}
