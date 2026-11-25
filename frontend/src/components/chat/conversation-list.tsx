import { useMemo, useState } from "react";
import { Bot, Menu, PlugZap, Plus, Users } from "lucide-react";

import { AgentAvatar } from "@/components/chat/agent-avatar";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  formatListTime,
  type Conversation,
  type DmConversation,
  type RoomConversation,
} from "@/lib/conversation-types";
import { engineLabel } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

export interface ConversationListProps {
  conversations: Conversation[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onCreateRoom: () => void;
  /** 「接入 agent」：弹的是与 agent 管理页同一套的接入表单 */
  onConnectAgent: () => void;
  /** 收起整个左侧栏（身份栏 + 会话列表），把宽度还给消息区 */
  onCollapseSidebar?: () => void;
  /** 列表加载中（首次进入显示骨架行） */
  loading?: boolean;
}

/**
 * Radix ScrollArea 会给 viewport 里的内容注入一个 `display: table` 的包裹层，
 * 它按内容宽度撑开，列表里的 `truncate` 因此失效（行被撑到 1200px，未读角标被裁掉）。
 * 锁成块级后宽度才跟随 288px 的容器。
 */
const SCROLL_VIEWPORT_CLASS = "h-full [&_[data-radix-scroll-area-viewport]>div]:!block";

function Row({
  active,
  title,
  subtitle,
  time,
  unread,
  icon,
  cornerBadge,
  cornerBadgeLabel,
  online,
  lost,
  onClick,
}: {
  active: boolean;
  title: string;
  subtitle: string;
  time: string;
  unread: number;
  icon: React.ReactNode;
  /** 在线点：群聊行不传（不画） */
  online?: boolean;
  /** 执行端失联（item 204）：红点盖掉在线点 */
  lost?: boolean;
  /** 头像右下角小角标（群聊人数） */
  cornerBadge?: React.ReactNode;
  cornerBadgeLabel?: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "flex w-full min-w-0 items-start gap-2.5 rounded-lg px-2.5 py-2 text-left transition-colors",
        "hover:bg-accent/60 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
        active && "bg-accent",
      )}
    >
      <AgentAvatar
        name={title}
        icon={icon}
        online={online}
        lost={lost}
        unread={unread}
        cornerBadge={cornerBadge}
        cornerBadgeLabel={cornerBadgeLabel}
        className="mt-0.5"
      />
      <span className="min-w-0 flex-1">
        <span className="flex items-baseline gap-1">
          <span className="truncate text-sm font-medium">{title}</span>
          <span className="ml-auto shrink-0 text-[11px] text-muted-foreground">{time}</span>
        </span>
        <span className="flex min-w-0 items-center">
          <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">{subtitle}</span>
        </span>
      </span>
    </button>
  );
}

/** 会话列表（`docs/chat-ui.md` §3.2）：聊天 / 通讯录两个 Tab + 底部建群。 */
export function ConversationList({
  conversations,
  activeId,
  onSelect,
  onCreateRoom,
  onConnectAgent,
  onCollapseSidebar,
  loading = false,
}: ConversationListProps) {
  const [tab, setTab] = useState("chats");
  const chats = useMemo(
    () => conversations.filter((c) => c.kind === "dm" || !c.archived),
    [conversations],
  );
  const contacts = useMemo(
    () => conversations.filter((c): c is DmConversation => c.kind === "dm"),
    [conversations],
  );

  return (
    <div className="flex h-full w-full min-w-0 flex-col border-r bg-background md:w-[288px] md:shrink-0">
      <div className="flex items-center gap-2 px-3 pb-2 pt-3">
        <h2 className="text-sm font-semibold">对话</h2>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-7 shrink-0"
              aria-label="收起侧栏"
              onClick={onCollapseSidebar}
            >
              <Menu className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">收起侧栏</TooltipContent>
        </Tooltip>
        <Tabs value={tab} onValueChange={setTab} className="ml-auto">
          <TabsList className="h-7">
            <TabsTrigger value="chats" className="h-6 px-2 text-xs">
              聊天
            </TabsTrigger>
            <TabsTrigger value="contacts" className="h-6 px-2 text-xs">
              通讯录
            </TabsTrigger>
          </TabsList>
        </Tabs>
      </div>

      <Tabs value={tab} onValueChange={setTab} className="flex min-h-0 flex-1 flex-col">
        <TabsContent
          value="chats"
          className="mt-0 min-h-0 flex-1 data-[state=inactive]:hidden"
        >
          <ScrollArea className={SCROLL_VIEWPORT_CLASS}>
            <div className="space-y-0.5 px-2 pb-3">
              {loading ? (
                [0, 1, 2].map((i) => (
                  <div
                    key={i}
                    className="h-14 animate-pulse rounded-lg bg-muted/60"
                    aria-hidden
                  />
                ))
              ) : chats.length === 0 ? (
                <p className="px-2 py-6 text-center text-xs text-muted-foreground">
                  还没有会话
                </p>
              ) : (
                chats.map((conversation) => {
                  const isRoom = conversation.kind === "room";
                  const room = conversation as RoomConversation;
                  const dm = conversation as DmConversation;
                  const title = conversation.title;
                  const subtitle = conversation.preview
                    ? `${conversation.preview.senderLabel === "我" ? "我：" : isRoom && conversation.preview.senderLabel !== "系统" ? `${conversation.preview.senderLabel}：` : ""}${conversation.preview.text}`
                    : isRoom
                      ? `${room.memberCount} 个 agent · 还没说过话`
                      : dm.listenerState === "lost"
                        ? "执行端失联 · 还没说过话"
                        : dm.online
                          ? "在线 · 还没说过话"
                          : "离线";
                  return (
                    <Row
                      key={conversation.id}
                      active={conversation.id === activeId}
                      title={title}
                      subtitle={subtitle}
                      time={formatListTime(conversation.updatedAt)}
                      unread={conversation.unread}
                      icon={
                        isRoom ? <Users className="size-4" /> : <Bot className="size-4" />
                      }
                      cornerBadge={isRoom ? room.memberCount : undefined}
                      cornerBadgeLabel={isRoom ? `${room.memberCount} 个成员` : undefined}
                      online={isRoom ? undefined : dm.online}
                      lost={!isRoom && dm.listenerState === "lost"}
                      onClick={() => onSelect(conversation.id)}
                    />
                  );
                })
              )}
            </div>
          </ScrollArea>
        </TabsContent>

        <TabsContent
          value="contacts"
          className="mt-0 min-h-0 flex-1 data-[state=inactive]:hidden"
        >
          <ScrollArea className={SCROLL_VIEWPORT_CLASS}>
            <div className="space-y-0.5 px-2 pb-3">
              {contacts.length === 0 ? (
                <p className="px-2 py-6 text-center text-xs text-muted-foreground">
                  账号下还没有 agent。
                </p>
              ) : (
                contacts.map((dm) => (
                  <Row
                    key={dm.id}
                    active={dm.id === activeId}
                    title={dm.title}
                    subtitle={`${engineLabel(dm.engine)} · ${
                      dm.listenerState === "lost" ? "执行端失联" : dm.online ? "在线" : "离线"
                    } · ${dm.reach === "full" ? "可自主下单" : "下单需确认"}`}
                    time=""
                    unread={0}
                    icon={<Bot className="size-4" />}
                    online={dm.online}
                    lost={dm.listenerState === "lost"}
                    onClick={() => onSelect(dm.id)}
                  />
                ))
              )}
            </div>
          </ScrollArea>
        </TabsContent>
      </Tabs>

      <div className="border-t p-2">
        <Button
          type="button"
          variant="outline"
          className="w-full justify-start gap-2 text-xs"
          onClick={onCreateRoom}
        >
          <Plus className="size-3.5" />
          建群
        </Button>
        <Button
          type="button"
          variant="outline"
          className="mt-1.5 w-full justify-start gap-2 text-xs"
          onClick={onConnectAgent}
        >
          <PlugZap className="size-3.5" />
          接入 agent
        </Button>
      </div>
    </div>
  );
}
