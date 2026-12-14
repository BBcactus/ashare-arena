import { useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { Badge } from "@/components/ui/badge";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { LeaderboardRow } from "@/lib/competition-types";
import { leaderboardStale } from "@/lib/leaderboard-stale";

const BADGE_CLASS =
  "h-4 border-transparent bg-amber-500/10 px-1 text-[10px] text-amber-700 dark:text-amber-400";

/** 触发器必须有键盘目标；`role="button"` + `tabIndex=0` 让 Tab 焦点能打开浮层。 */
const TRIGGER_CLASS =
  "inline-flex rounded focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

/** 浮层必须被视口宽度约束并允许断行；代码串用 `break-all` 兜住超长 token。 */
export const STALE_TOOLTIP_CONTENT_CLASS =
  "max-w-[min(90vw,28rem)] whitespace-normal break-words";
export const STALE_TOOLTIP_TEXT_CLASS = "break-all";

/**
 * 排行榜行的「估值降级」徽标。Provider 由榜单外层统一提供（避免每行一个 context）；
 * `defaultOpen` 仅供 SSR/测试显式展开浮层，业务调用点不要传。
 */
export function LeaderboardStaleBadge({
  row,
  defaultOpen = false,
}: {
  row: Pick<LeaderboardRow, "stale" | "stale_codes" | "equity">;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  // 记录 pointerdown 之前的开合状态：Radix 在 pointerdown 时会先关一次，click 再关一次，
  // 只看 click 时的 state 会分不清「本来开着」还是「同一次 tap 刚被 focus 打开」。
  const wasOpenOnPointerDown = useRef(false);
  const stale = leaderboardStale(row);

  function rememberPointerDown() {
    wasOpenOnPointerDown.current = open;
  }

  function toggleFromPointer(event: MouseEvent<HTMLSpanElement>) {
    // 阻断 Radix 自己的 onClick→onClose：触屏的 focus 会在 pointerup 后先把浮层打开，
    // 同一次 tap 的 click 若再 close 就会抵消，表现为「第一下没反应、第二下才开」。
    event.preventDefault();
    setOpen(!wasOpenOnPointerDown.current);
  }

  function toggleFromKeyboard(event: KeyboardEvent<HTMLSpanElement>) {
    if (event.key !== "Enter" && event.key !== " " && event.key !== "Spacebar") return;
    event.preventDefault(); // Space 不滚动页面
    if (event.repeat) return;
    setOpen((value) => !value);
  }

  if (!stale.show) return null;

  const badge = <Badge className={BADGE_CLASS}>{stale.label}</Badge>;
  if (!stale.detail) return badge;

  return (
    <Tooltip open={open} onOpenChange={setOpen}>
      <TooltipTrigger asChild>
        <span
          role="button"
          tabIndex={0}
          aria-label={stale.detail}
          aria-expanded={open}
          className={TRIGGER_CLASS}
          onPointerDown={rememberPointerDown}
          onClick={toggleFromPointer}
          onKeyDown={toggleFromKeyboard}
        >
          {badge}
        </span>
      </TooltipTrigger>
      <TooltipContent className={STALE_TOOLTIP_CONTENT_CLASS}>
        <span className={STALE_TOOLTIP_TEXT_CLASS}>{stale.detail}</span>
      </TooltipContent>
    </Tooltip>
  );
}
