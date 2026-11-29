import { Badge, chipSmClass } from "@/components/ui/badge";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

const TIMEOUT_HINT = "本轮超出执行时限被中断，以下是已产出的部分";

export interface PartialMessageMarkerProps {
  partial?: boolean;
  meta?: Record<string, unknown>;
  timedOut?: boolean;
  className?: string;
}

/** 标记被中断后仍然落库的消息；超时消息通过 tooltip 说明原因。 */
export function PartialMessageMarker({
  partial,
  meta,
  timedOut = false,
  className,
}: PartialMessageMarkerProps) {
  const isPartial = partial ?? meta?.partial === true;
  const isTimedOut = timedOut || meta?.timed_out === true;
  if (!isPartial) return null;
  const marker = (
    <span
      className={cn("inline-flex cursor-help", className)}
      tabIndex={isTimedOut ? 0 : undefined}
      aria-label={isTimedOut ? TIMEOUT_HINT : "部分完成"}
    >
      <Badge variant="outline" className={cn(chipSmClass, "font-normal")}>部分完成</Badge>
    </span>
  );

  return isTimedOut ? (
    <Tooltip>
      <TooltipTrigger asChild>{marker}</TooltipTrigger>
      <TooltipContent>{TIMEOUT_HINT}</TooltipContent>
    </Tooltip>
  ) : marker;
}

