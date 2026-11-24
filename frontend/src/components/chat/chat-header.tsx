import { Bot, CircleDot, Info } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import type { AgentMe } from "@/lib/agent-types";
import { cn } from "@/lib/utils";

const STATUS_LABEL: Record<AgentMe["status"], string> = {
  active: "启用",
  paused: "暂停",
  disabled: "停用",
};

const LEVEL_HINT: Record<AgentMe["auto_level"], string> = {
  L0: "只读",
  L1: "半自动",
  L2: "全自动",
};

/** 对话页头：agent 身份 + 授权边界（mandate 由用户定，agent 无权改）。 */
export function ChatHeader({ me, online }: { me: AgentMe; online?: boolean }) {
  const active = me.status === "active";
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b px-4 py-3">
      <div className="flex items-center gap-2">
        <span className="flex size-8 items-center justify-center rounded-full bg-primary/10 text-primary">
          <Bot className="size-4" />
        </span>
        <div className="leading-tight">
          <div className="flex items-center gap-2">
            <span className="text-sm font-semibold">{me.name}</span>
            <Badge variant={active ? "secondary" : "outline"} className="gap-1">
              <CircleDot
                className={cn("size-3", active ? "text-emerald-600" : "")}
              />
              {STATUS_LABEL[me.status]}
            </Badge>
            <Badge variant="outline" className="gap-1">
              <span
                className={cn(
                  "size-2 rounded-full",
                  online ? "bg-emerald-500" : "bg-muted-foreground/40",
                )}
              />
              {online ? "在线" : "离线"}
            </Badge>
            <Badge variant="outline">{me.auto_level}</Badge>
          </div>
          <div className="text-xs text-muted-foreground">
            {me.role} ·{" "}
            {me.auto_level === "L1" ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="cursor-help underline decoration-dotted underline-offset-2">
                    {LEVEL_HINT[me.auto_level]}
                  </span>
                </TooltipTrigger>
                <TooltipContent>下单需你确认</TooltipContent>
              </Tooltip>
            ) : (
              LEVEL_HINT[me.auto_level]
            )}{" "}
            · 记忆空间 {me.memory_namespace}
          </div>
        </div>
      </div>

      <div className="ml-auto flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="flex cursor-help items-center gap-1">
              <Info className="size-3" />
              下单权限
            </span>
          </TooltipTrigger>
          <TooltipContent>平台事件唤醒时不可下单</TooltipContent>
        </Tooltip>
        <span>
          单票上限{" "}
          <span className="text-foreground">
            {(me.mandate.max_position_pct * 100).toFixed(0)}%
          </span>
        </span>
        <span>
          当日亏损熔断{" "}
          <span className="text-foreground">
            {(me.mandate.max_daily_loss_pct * 100).toFixed(1)}%
          </span>
        </span>
        <span>
          每日交易{" "}
          <span className="text-foreground">
            {me.mandate.max_trades_per_day} 笔
          </span>
        </span>
        {me.dev_mode ? (
          <Badge variant="outline" className="text-[10px]">
            dev 模式
          </Badge>
        ) : null}
      </div>
    </div>
  );
}
