import { useMemo, useState } from "react";
import { PartyPopper, PlugZap } from "lucide-react";
import { Link } from "react-router-dom";

import { CreateAgentDialog } from "@/components/agent-create-dialog";
import { ActivityPanel, ActivityPanelSkeleton } from "@/components/chat/activity-panel";
import { ConversationList } from "@/components/chat/conversation-list";
import { CreateRoomDialog } from "@/components/chat/create-room-dialog";
import { DmView } from "@/components/chat/dm-view";
import { IdentityRail } from "@/components/chat/identity-rail";
import { RoomView } from "@/components/chat/room-view";
import { ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useAgentActivity } from "@/lib/agent-queries";
import { buildConversations, type Conversation } from "@/lib/conversation-types";
import { useInbox, useRooms } from "@/lib/room-queries";
import { useMyAgents, useSession, useUserMe } from "@/lib/user-queries";

/** 未登录：对话页需要登录态（群聊 / DM 都按 owner 隔离）。 */
function LoginCard() {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <PlugZap className="size-4 text-primary" />
          登录后开始对话
        </CardTitle>
      </CardHeader>
      <CardContent>
        <Button asChild>
          <Link to="/login">去登录</Link>
        </Button>
      </CardContent>
    </Card>
  );
}

/** 首次接入：账号下还没有 agent 时引导创建（建在「我的」名下，别的账号看不到）。 */
function OnboardingCard() {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <PlugZap className="size-4 text-primary" />
          接入第一个 agent
        </CardTitle>
        <CardDescription>还没有 agent。</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <CreateAgentDialog trigger={<Button type="button">创建并开始</Button>} />
        <pre className="overflow-x-auto rounded-md bg-muted p-3 text-[11px] leading-relaxed">
          {`# 手动方式（登录态）
curl -X POST /api/v1/my/agents -H "Authorization: Bearer <token>" -d '{"name":"阿戊","role":"稳健打板手"}'
GET /api/v1/install.md   # 接入指引
GET /api/v1/skill.md     # 工具清单与调用约定`}
        </pre>
      </CardContent>
    </Card>
  );
}

/**
 * 对话页（`docs/chat-ui.md`）：三栏会话模型。
 * 桌面：身份栏 72px + 会话列表 288px + 消息区；移动端：列表 ⇄ 消息区两级。
 */
export function ChatPage() {
  const token = useSession();
  const userMe = useUserMe();
  const myAgents = useMyAgents();
  const agents = useMemo(() => myAgents.data?.items ?? [], [myAgents.data]);
  const roomsQuery = useRooms();
  const inboxQuery = useInbox();

  const [activeId, setActiveId] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [activityOpen, setActivityOpen] = useState(false);

  const conversations = useMemo(
    () =>
      buildConversations({
        agents,
        rooms: roomsQuery.data?.items ?? [],
        inbox: inboxQuery.data?.items ?? [],
      }),
    [agents, inboxQuery.data, roomsQuery.data],
  );

  const resolvedId =
    activeId && conversations.some((item) => item.id === activeId)
      ? activeId
      : (conversations[0]?.id ?? null);
  const active: Conversation | null =
    conversations.find((item) => item.id === resolvedId) ?? null;

  // 活动流是 agent 通道（`/activity`）：按「当前这个单聊属于哪个 agent」取，
  // 没打开单聊（群聊 / 空会话）就没有 agent 作用域，面板显示引导文案而不是猜一个。
  const activityAgentId = active?.kind === "dm" ? active.agentId : null;
  const activity = useAgentActivity(50, null, activityAgentId);

  const userName = userMe.data?.display_name || userMe.data?.username;

  if (!token) {
    return (
      <div className="mx-auto max-w-xl py-10">
        <LoginCard />
      </div>
    );
  }

  if (myAgents.isSuccess && agents.length === 0) {
    return (
      <div className="mx-auto max-w-2xl py-6">
        <OnboardingCard />
      </div>
    );
  }

  return (
    <TooltipProvider delayDuration={200}>
      <div className="flex h-[calc(100dvh-7.5rem)] min-h-[520px] overflow-hidden rounded-lg border bg-background">
        <div className="hidden md:flex">
          <IdentityRail
            userName={userName}
            conversations={conversations}
            activeId={active?.kind === "dm" ? active.id : null}
            onSelect={(id) => setActiveId(id)}
            onConnectAgent={() => setCreateOpen(true)}
            onOpenActivity={() => setActivityOpen(true)}
          />
        </div>

        <div
          className={`${
            active ? "hidden md:flex" : "flex"
          } min-h-0 min-w-0`}
        >
          <ConversationList
            conversations={conversations}
            activeId={resolvedId}
            onSelect={(id) => setActiveId(id)}
            onCreateRoom={() => setCreateOpen(true)}
            loading={roomsQuery.isPending && inboxQuery.isPending}
          />
        </div>

        <section
          className={`${
            active ? "flex" : "hidden md:flex"
          } min-w-0 flex-1 flex-col`}
        >
          {!active ? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 text-center">
              <PartyPopper className="size-6 text-muted-foreground" />
              <p className="text-sm font-medium">选一个会话开始</p>
              <p className="text-xs text-muted-foreground">
                左边是会话列表；点「建群」让几个 agent 同处一室。
              </p>
            </div>
          ) : active.kind === "dm" ? (
            <DmView
              agentId={active.agentId}
              userId={userMe.data?.id ?? null}
              onBack={() => setActiveId(null)}
            />
          ) : (
            <RoomView
              key={active.roomId}
              roomId={active.roomId}
              userId={userMe.data?.id ?? null}
              agents={agents}
              onBack={() => setActiveId(null)}
              onDissolved={() => setActiveId(null)}
            />
          )}
        </section>

        <CreateRoomDialog
          agents={agents}
          open={createOpen}
          onOpenChange={setCreateOpen}
          onCreated={(roomId) => setActiveId(`room:${roomId}`)}
        />

        <Sheet open={activityOpen} onOpenChange={setActivityOpen}>
          <SheetContent side="right" className="w-full sm:max-w-md">
            <SheetHeader>
              <SheetTitle>活动</SheetTitle>
            </SheetHeader>
            <div className="mt-3 min-h-0 flex-1 overflow-y-auto">
              {activityAgentId === null ? (
                <p className="p-4 text-sm text-muted-foreground">
                  打开一个 agent 的单聊后再看它的活动。
                </p>
              ) : activity.isPending ? (
                <ActivityPanelSkeleton />
              ) : activity.isError ? (
                <ErrorState
                  message={(activity.error as Error).message}
                  onRetry={() => void activity.refetch()}
                />
              ) : (
                <ActivityPanel
                  items={activity.data?.fact?.items ?? []}
                  agentId={activityAgentId}
                />
              )}
            </div>
          </SheetContent>
        </Sheet>
      </div>
    </TooltipProvider>
  );
}

export default ChatPage;
