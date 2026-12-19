import { Bot, CircleDot } from "lucide-react";

import { ChatDisplayToggle } from "@/components/chat/chat-display";
import { ChatModelPicker } from "@/components/chat/chat-model-picker";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { Separator } from "@/components/ui/separator";
import type { AgentMe } from "@/lib/agent-types";
import { formatRatioPct } from "@/lib/format";
import { cn } from "@/lib/utils";

const STATUS_LABEL: Record<AgentMe["status"], string> = {
  active: "启用",
  paused: "暂停",
  disabled: "停用",
};

/**
 * 自动档位自 item 480 起已退役：L0/L1/L2 仍随账户返回，但只作历史展示，
 * 不再约束下单（真实闸门是账户 mandate 与自动执行开关）。徽章带这句 title，
 * 避免被读成「还能靠档位限制交易」。
 */
const AUTO_LEVEL_RETIRED_HINT =
  "自 item 480 起该档位仅展示，不再约束下单；真实闸门是账户 mandate 与自动执行开关";

/**
 * 对话页头：agent 身份 + 关键状态。
 *
 * 只常显「谁 + 在不在线 + 什么自动级别」——角色、记忆空间、mandate 这些是**点开才需要**
 * 的信息，常驻一行会把 header 撑成说明书（`frontend/CLAUDE.md` §0.1）。它们收进头像
 * 弹层，标题行只留下扫一眼就要知道的状态。
 */
export function ChatHeader({ me, online }: { me: AgentMe; online?: boolean }) {
  const active = me.status === "active";
  return (
    <div className="flex min-w-0 items-center gap-1 py-2 pr-2 sm:gap-2">
      <div className="flex min-w-0 items-center gap-1.5">
        <Popover>
          <PopoverTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-8 shrink-0 rounded-full bg-primary/10 text-primary hover:bg-primary/20"
              aria-label="查看 agent 授权信息"
            >
              <Bot className="size-4" />
            </Button>
          </PopoverTrigger>
          <PopoverContent align="start" className="w-72 p-3 text-xs">
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-semibold">{me.name}</span>
                <Badge
                  variant="outline"
                  className="text-[10px]"
                  title={AUTO_LEVEL_RETIRED_HINT}
                >
                  {me.auto_level} · 已退役
                </Badge>
              </div>
              <p className="text-muted-foreground">
                {me.role} · 记忆空间{" "}
                <span className="text-foreground">{me.memory_namespace}</span>
              </p>
              <Separator />
              <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
                <dt className="text-muted-foreground">单票上限</dt>
                <dd className="text-right tabular-nums text-foreground">
                  {formatRatioPct(me.mandate.max_position_pct, 0, false)}
                </dd>
                <dt className="text-muted-foreground">当日亏损熔断</dt>
                <dd className="text-right tabular-nums text-foreground">
                  {formatRatioPct(me.mandate.max_daily_loss_pct, 1, false)}
                </dd>
                <dt className="text-muted-foreground">每日交易</dt>
                <dd className="text-right tabular-nums text-foreground">
                  {me.mandate.max_trades_per_day} 笔
                </dd>
              </dl>
              <p className="text-[10px] text-muted-foreground">
                平台唤醒时与你的指令同权挂单，只受上方额度与「自动执行」开关约束
              </p>
              {me.dev_mode ? (
                <Badge variant="outline" className="text-[10px]">
                  dev 模式
                </Badge>
              ) : null}
            </div>
          </PopoverContent>
        </Popover>
        <div className="min-w-0 leading-tight">
          <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
            <span className="max-w-full truncate text-sm font-semibold" title={me.name}>{me.name}</span>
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
            <Badge variant="outline" title={AUTO_LEVEL_RETIRED_HINT}>
              {me.auto_level} · 已退役
            </Badge>
            {me.skill_outdated ? (
              <span
                className="text-[11px] text-amber-600"
                title={`本机 ${me.skill_version ?? "未知"}，服务端已到 ${me.latest_skill_version ?? ""}；listener 会自动同步`}
              >
                skill 落后 v{me.latest_skill_version ?? "?"}
              </span>
            ) : null}
          </div>
        </div>
      </div>

      <div className="ml-auto flex min-w-0 items-center gap-1">
        <ChatModelPicker agentId={me.agent_id} />
        <ChatDisplayToggle />
      </div>
    </div>
  );
}
