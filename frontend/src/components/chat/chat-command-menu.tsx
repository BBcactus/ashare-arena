import { cn } from "@/lib/utils";
import type { ChatCommandSpec } from "@/lib/chat-commands";
import { Button } from "@/components/ui/button";

/**
 * 输入框上方的指令提示：打 `/` 时列出可用指令，上下键选、Enter 填进输入框。
 *
 * 只负责「提示 + 填充」，执行仍走输入栏的发送路径（`parseChatInput` → `onCommand`），
 * 这样点选和手打是同一条链路，不存在两种行为。
 */
export function ChatCommandMenu({
  items,
  activeIndex,
  disabledReason,
  onPick,
}: {
  items: ChatCommandSpec[];
  activeIndex: number;
  /** 有值时整条菜单置灰并说明原因（例如本轮还在跑） */
  disabledReason?: string | null;
  onPick: (item: ChatCommandSpec) => void;
}) {
  if (items.length === 0) return null;
  return (
    <div
      role="listbox"
      aria-label="可用指令"
      className="absolute inset-x-0 bottom-full z-20 mb-1 overflow-hidden rounded-md border bg-popover p-1 shadow-md"
    >
      {items.map((item, index) => (
        <Button
          key={item.name}
          type="button"
          role="option"
          aria-selected={index === activeIndex}
          variant="ghost"
          disabled={Boolean(disabledReason)}
          // 用 mousedown 抢在 textarea 失焦之前：不失焦、光标不跳
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => onPick(item)}
          className={cn(
            "h-auto w-full items-baseline justify-start gap-2 px-2 py-1.5 text-left font-normal",
            index === activeIndex && "bg-accent"
          )}
        >
          <span className="font-mono text-xs">{item.usage}</span>
          <span className="truncate text-xs text-muted-foreground">
            {disabledReason ?? item.description}
          </span>
        </Button>
      ))}
    </div>
  );
}
