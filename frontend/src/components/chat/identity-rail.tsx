import { useLayoutEffect, useRef, useState } from "react";
import { Activity, CircleHelp, Ellipsis, Megaphone, Plus, Users } from "lucide-react";

import { AgentAvatar } from "@/components/chat/agent-avatar";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu, DropdownMenuTrigger, DropdownMenuContent, DropdownMenuItem,
} from "@/components/ui/dropdown-menu";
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
  /** 右活动栏是否展开（三横开关的按下态） */
  activityOpen?: boolean;
  onToggleActivity?: () => void;
}

function initials(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return "我";
  return trimmed.slice(0, 2).toUpperCase();
}

function ConversationAvatar({ item }: { item: Conversation }) {
  if (item.kind === "room") {
    return <AgentAvatar name={item.title} icon={<Users className="size-4" />} unread={item.unread}
      size="md" cornerBadge={item.memberCount} cornerBadgeLabel={`${item.memberCount} 个成员`} />;
  }
  // 同前缀名称（如 awu-alpha、awu-beta）用最后一段的首字区分。
  const initial = item.title.split(/[-_\s]+/).filter(Boolean).pop()?.slice(0, 1).toUpperCase();
  return <AgentAvatar name={item.title} icon={initial} online={item.online}
    lost={item.listenerState === "lost"} unread={item.unread} size="md" />;
}

/** 最左身份栏（`docs/chat-ui.md` §3.1）：我 / 各 agent / 接入 / 大使·反馈。 */
export function IdentityRail({
  userName,
  conversations,
  activeId,
  onSelect,
  onConnectAgent,
  activityOpen = false,
  onToggleActivity,
}: IdentityRailProps) {
  const slots = useRef<HTMLDivElement>(null);
  const [capacity, setCapacity] = useState(1);
  useLayoutEffect(() => {
    const element = slots.current;
    if (!element) return;
    const measure = () => {
      const style = getComputedStyle(element);
      const row = parseFloat(style.gridAutoRows);
      const gap = parseFloat(style.rowGap);
      setCapacity(Math.max(1, Math.floor((element.clientHeight + gap) / (row + gap))));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const visibleCount = conversations.length > capacity ? capacity - 1 : conversations.length;
  const visible = conversations.slice(0, visibleCount);
  const activeItem = conversations.find(c => c.id === activeId);
  if (visibleCount > 0 && activeItem && !visible.includes(activeItem)) {
    visible[visibleCount - 1] = activeItem;
  }
  const visibleIds = new Set(visible.map(c => c.id));
  const overflow = conversations.filter(c => !visibleIds.has(c.id));

  return (
    <aside aria-label="会话快捷栏"
      className="flex h-full w-14 shrink-0 flex-col items-center gap-2 overflow-y-auto border-r bg-muted/30 py-2 lg:w-[72px]">
      <Tooltip>
        <TooltipTrigger asChild>
          <Avatar className="size-9 shrink-0" aria-label={`我（${userName ?? "未登录"}）`}>
            <AvatarFallback className="bg-primary/10 text-xs font-semibold text-primary">
              {initials(userName ?? "我")}
            </AvatarFallback>
          </Avatar>
        </TooltipTrigger>
        <TooltipContent side="right">{userName ?? "我"}</TooltipContent>
      </Tooltip>

      <div className="h-px w-8 shrink-0 bg-border" />
      <div ref={slots} className="grid min-h-10 w-full flex-1 auto-rows-[2.5rem] content-start justify-items-center gap-2">
        {visible.map(item => (
          <Tooltip key={item.id}>
            <TooltipTrigger asChild>
              <Button type="button" variant="ghost" size="icon" aria-label={item.title}
                aria-current={activeId === item.id ? "true" : undefined} onClick={() => onSelect(item.id)}
                className={cn("relative size-10 rounded-xl", activeId === item.id && "bg-accent")}>
                {activeId === item.id && <span className="absolute -left-1.5 top-2 h-6 w-[3px] rounded-r bg-primary" />}
                <ConversationAvatar item={item} />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="right">{item.title}{item.kind === "dm" && item.engine ? ` · ${item.engine}` : ""}</TooltipContent>
          </Tooltip>
        ))}
        {overflow.length > 0 && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button type="button" size="icon" variant="ghost" className="size-10 rounded-xl"
                aria-label={`更多会话（${overflow.length}）`} title="更多会话">
                <Ellipsis />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent side="right" align="start" collisionPadding={8} aria-label="更多会话"
              className="max-h-[min(22rem,var(--radix-dropdown-menu-content-available-height))] w-56 max-w-[calc(100vw-5rem)] overflow-y-auto overscroll-contain">
              {overflow.map(item => (
                <DropdownMenuItem key={item.id} textValue={item.title} onSelect={() => onSelect(item.id)}
                  className={cn("gap-3 py-1.5", item.id === activeId && "bg-accent")}>
                  <ConversationAvatar item={item} />
                  <span className="truncate">{item.title}</span>
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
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
              <Plus />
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
              aria-label="活动栏"
              aria-pressed={activityOpen}
              className={cn("size-9 rounded-xl", activityOpen && "bg-accent")}
              onClick={onToggleActivity}
            >
              <Activity className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">
            {activityOpen ? "收起活动栏" : "展开活动栏"}
          </TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="大使计划"
              className="size-9 rounded-xl [@media(max-height:540px)]:hidden"
              disabled
            >
              <Megaphone className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">大使计划</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="反馈"
              className="size-9 rounded-xl [@media(max-height:540px)]:hidden"
              disabled
            >
              <CircleHelp className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="right">反馈</TooltipContent>
        </Tooltip>
      </div>
    </aside>
  );
}
