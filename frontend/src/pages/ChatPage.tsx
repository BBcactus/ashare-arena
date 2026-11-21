import { useMemo, useState } from "react";
import { PartyPopper, PlugZap } from "lucide-react";
import { Link } from "react-router-dom";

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
import { Input } from "@/components/ui/input";
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useAgentActivity } from "@/lib/agent-queries";
import { buildConversations, type Conversation } from "@/lib/conversation-types";
import { useInbox, useRooms } from "@/lib/room-queries";
import { useCreateMyAgent, useMyAgents, useSelectedAgent, useSession, useUserMe } from "@/lib/user-queries";

/** 未登录：对话页需要登录态（群聊 / DM 都按 owner 隔离）。 */
function LoginCard() {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <PlugZap className="size-4 text-primary" />
          登录后开始对话
        </CardTitle>
        <CardDescription>
          对话页按账号隔离：你的 agent、你的群、你的未读。
        </CardDescription>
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
  const [name, setName] = useState("阿戊");
  const create = useCreateMyAgent();

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <PlugZap className="size-4 text-primary" />
          接入第一个 agent
        </CardTitle>
        <CardDescription>
          还没有 agent。先建一个，再按「install.md → skill.md」把 Claude Code /
          Codex 接进来。
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex flex-col gap-2 sm:flex-row">
          <Input
            value={name}
            maxLength={64}
            placeholder="agent 名称"
            onChange={(event) => setName(event.target.value)}
          />
          <Button
            type="button"
            disabled={create.isPending || name.trim() === ""}
            onClick={() => create.mutate({ name: name.trim() })}
          >
            创建并开始
          </Button>
        </div>
        {create.isError ? (
          <p className="text-xs text-destructive">{(create.error as Error).message}</p>
        ) : null}
        <pre className="overflow-x-auto rounded-md bg-muted p-3 text-[11px] leading-relaxed">
          {`# 手动方式（登录态）
curl -X POST /api/v1/my/agents -H "Authorization: Bearer <token>" -d '{"name":"阿戊"}'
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
  const { agents } = useSelectedAgent();
  const roomsQuery = useRooms();
  const inboxQuery = useInbox();
  const activity = useAgentActivity(50);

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
          } min-h-0`}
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
            <DmView agentId={active.agentId} onBack={() => setActiveId(null)} />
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
              {activity.isPending ? (
                <ActivityPanelSkeleton />
              ) : activity.isError ? (
                <ErrorState
                  message={(activity.error as Error).message}
                  onRetry={() => void activity.refetch()}
                />
              ) : (
                <ActivityPanel items={activity.data?.fact?.items ?? []} />
              )}
            </div>
          </SheetContent>
        </Sheet>
      </div>
    </TooltipProvider>
  );
}

export default ChatPage;
