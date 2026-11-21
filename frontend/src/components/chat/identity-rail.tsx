import { Activity, CircleHelp, Megaphone, Plus } from "lucide-react";

import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import type { Conversation } from "@/lib/conversation-types";
import { cn } from "@/lib/utils";

export interface IdentityRailProps {
  /** 已登录用户的名字（邮箱前缀），没登录时显示「我」 */
  userName?: string;
  conversations: Conversation[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onConnectAgent: () => void;
  onOpenActivity?: () => void;
  compact?: boolean;
}

function initials(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return "我";
  return trimmed.slice(0, 2).toUpperCase();
}

function RailButton({
  active,
  label,
  onClick,
  children,
}: {
  active?: boolean;
  label: string;
  onClick?: () => void;
  children: React.ReactNode;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          aria-label={label}
          onClick={onClick}
          className={cn(
            "group relative flex size-10 items-center justify-center rounded-xl transition-colors",
            "hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
            active && "bg-accent",
          )}
        >
          {active ? (
            <span className="absolute -left-2 top-1/2 h-6 w-[3px] -translate-y-1/2 rounded-r bg-primary" />
          ) : null}
          {children}
        </button>
      </TooltipTrigger>
      <TooltipContent side="right">{label}</TooltipContent>
    </Tooltip>
  );
}

/** 最左身份栏（`docs/chat-ui.md` §3.1）：我 / 各 agent / 接入 / 大使·反馈。 */
export function IdentityRail({
  userName,
  conversations,
  activeId,
  onSelect,
  onConnectAgent,
  onOpenActivity,
  compact = false,
}: IdentityRailProps) {
  const dmItems = conversations.filter((c) => c.kind === "dm");
  return (
    <aside
      className={cn(
        "flex h-full shrink-0 flex-col items-center gap-2 border-r bg-muted/30 py-3",
        compact ? "w-14" : "w-[72px]",
      )}
    >
      <RailButton label={`我（${userName ?? "未登录"}）`} active={activeId === "me"}>
        <Avatar className="size-9">
          <AvatarFallback className="bg-primary/10 text-xs font-semibold text-primary">
            {initials(userName ?? "我")}
          </AvatarFallback>
        </Avatar>
      </RailButton>

      <div className="my-1 h-px w-8 bg-border" />

      <div className="flex min-h-0 flex-1 flex-col items-center gap-2 overflow-y-auto">
        {dmItems.map((conversation) => {
          const item = conversation as Extract<Conversation, { kind: "dm" }>;
          const active = activeId === item.id;
          return (
            <Tooltip key={item.id}>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label={item.title}
                  onClick={() => onSelect(item.id)}
                  className={cn(
                    "group relative flex size-10 items-center justify-center rounded-xl transition-colors",
                    "hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
                    active && "bg-accent",
                  )}
                >
                  {active ? (
                    <span className="absolute -left-2 top-1/2 h-6 w-[3px] -translate-y-1/2 rounded-r bg-primary" />
                  ) : null}
                  <span
                    className={cn(
                      "flex size-9 items-center justify-center rounded-full text-xs font-semibold",
                      item.online
                        ? "bg-primary/10 text-primary"
                        : "bg-muted text-muted-foreground",
                    )}
                  >
                    {item.title.slice(0, 1)}
                  </span>
                  <span
                    className={cn(
                      "absolute bottom-1 right-1 size-2.5 rounded-full border-2 border-background",
                      item.online ? "bg-emerald-500" : "bg-muted-foreground/40",
                    )}
                  />
                  {item.unread > 0 ? (
                    <span className="absolute -right-1 -top-1 flex min-w-4 items-center justify-center rounded-full bg-destructive px-1 text-[10px] font-medium leading-4 text-destructive-foreground">
                      {item.unread > 99 ? "99+" : item.unread}
                    </span>
                  ) : null}
                </button>
              </TooltipTrigger>
              <TooltipContent side="right">
                {item.title}
                {item.engine ? ` · ${item.engine}` : " · 未绑定"}
              </TooltipContent>
            </Tooltip>
          );
        })}
      </div>

      <div className="flex flex-col items-center gap-1">
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="接入 agent"
              className="size-9 rounded-xl"
              onClick={onConnectAgent}
            >
              <Plus className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">接入 agent</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="活动"
              className="size-9 rounded-xl"
              onClick={onOpenActivity}
            >
              <Activity className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">活动流</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="大使计划"
              className="size-9 rounded-xl"
              disabled
            >
              <Megaphone className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">大使计划（即将开放）</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="反馈"
              className="size-9 rounded-xl"
              disabled
            >
              <CircleHelp className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">反馈（即将开放）</TooltipContent>
        </Tooltip>
      </div>
    </aside>
  );
}
