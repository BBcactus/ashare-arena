/**
 * 排行榜行级「估值降级」徽标（v2 自建，T2.4）。
 *
 * 口径只认 `lib/leaderboard-stale.ts`（glossary「估值降级」）：`stale !== true`
 * 或 `equity === null` 不显示；有标的代码时挂 Tooltip 说明受影响标的，不编造。
 * 徽标本体用 `StatusBadge tone="warning"`，Tooltip 必须由页面级 `TooltipProvider` 承接。
 */
import { useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { LeaderboardRow } from "@/lib/competition-types";
import { leaderboardStale } from "@/lib/leaderboard-stale";
import { StatusBadge } from "../../ui/status-badge";

/** 触发器必须有键盘目标；`role="button"` + `tabIndex=0` 让 Tab 焦点能打开浮层。 */
const TRIGGER_CLASS =
  "inline-flex rounded focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

/** 浮层必须被视口宽度约束并允许断行；代码串用 `break-all` 兜住超长 token。 */
const TOOLTIP_CONTENT_CLASS =
  "max-w-[min(90vw,28rem)] whitespace-normal break-words";
const TOOLTIP_TEXT_CLASS = "break-all";

export function LeaderboardStaleBadge({
  row,
  defaultOpen = false,
}: {
  readonly row: Pick<LeaderboardRow, "stale" | "stale_codes" | "equity">;
  /** 仅供 SSR/测试显式展开浮层，业务调用点不要传。 */
  readonly defaultOpen?: boolean;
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

  const badge = <StatusBadge tone="warning">{stale.label}</StatusBadge>;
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
      <TooltipContent className={TOOLTIP_CONTENT_CLASS}>
        <span className={TOOLTIP_TEXT_CLASS}>{stale.detail}</span>
      </TooltipContent>
    </Tooltip>
  );
}
