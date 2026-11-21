import { useRef, useState } from "react";
import { Activity, Loader2, MessageSquare, PlugZap, Users } from "lucide-react";

import {
  ActivityPanel,
  ActivityPanelSkeleton,
} from "@/components/chat/activity-panel";
import { ChatHeader } from "@/components/chat/chat-header";
import { InputBar } from "@/components/chat/input-bar";
import { AgentChat, AgentChatSkeleton } from "@/components/chat/agent-chat";
import { QuickActions } from "@/components/chat/quick-actions";
import { RoomPanel } from "@/components/chat/room-panel";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  useAgentActivity,
  useAgentChat,
  useAgentMe,
  useCancelTurn,
  useTurnStream,
} from "@/lib/agent-queries";
import { ErrorState } from "@/components/market/data-state";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useCreateMyAgent, useMyAgents } from "@/lib/user-queries";

/** 首次接入：账号下还没有 agent 时引导创建（建在「我的」名下，别的账号看不到）。 */
function OnboardingCard({
  error,
  onRetry,
}: {
  error?: string;
  onRetry: () => void;
}) {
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
        {error ? (
          <p className="text-xs text-muted-foreground">当前状态：{error}</p>
        ) : null}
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
            {create.isPending ? (
              <Loader2 className="size-4 animate-spin" />
            ) : null}
            创建并开始
          </Button>
          <Button type="button" variant="outline" onClick={onRetry}>
            重新检查
          </Button>
        </div>
        {create.isError ? (
          <p className="text-xs text-destructive">
            {(create.error as Error).message}
          </p>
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

export function ChatPage() {
  const me = useAgentMe();
  const myAgents = useMyAgents();
  const online = Boolean(
    myAgents.data?.items?.find((a) => a.agent_id === me.data?.agent_id)?.online,
  );
  const chat = useAgentChat(200);
  const stream = useTurnStream(chat.activeBatchId);
  const cancelTurn = useCancelTurn();
  const activity = useAgentActivity(50);
  const [draft, setDraft] = useState("");
  const [tab, setTab] = useState("chat");
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  if (me.isPending) {
    return (
      <Card className="h-[calc(100dvh-7.5rem)] min-h-[420px]">
        <AgentChatSkeleton />
      </Card>
    );
  }

  if (me.isError) {
    return (
      <OnboardingCard
        error={(me.error as Error).message}
        onRetry={() => void me.refetch()}
      />
    );
  }


  return (
    <Card className="flex h-[calc(100dvh-7.5rem)] min-h-[480px] flex-col overflow-hidden">
      <ChatHeader me={me.data} online={online} />

      <Tabs
        value={tab}
        onValueChange={setTab}
        className="flex min-h-0 flex-1 flex-col"
      >
        <div className="flex items-center gap-2 border-b px-3 py-2">
          <TabsList className="h-8">
            <TabsTrigger value="chat" className="gap-1.5 text-xs">
              <MessageSquare className="size-3.5" />
              对话
            </TabsTrigger>
            <TabsTrigger value="rooms" className="gap-1.5 text-xs">
              <Users className="size-3.5" />
              群聊
            </TabsTrigger>
            <TabsTrigger value="activity" className="gap-1.5 text-xs">
              <Activity className="size-3.5" />
              活动
              {activity.data?.fact?.count ? (
                <span className="rounded bg-muted-foreground/15 px-1 tabular-nums">
                  {activity.data.fact.count}
                </span>
              ) : null}
            </TabsTrigger>
          </TabsList>
          <span className="ml-auto hidden text-[11px] text-muted-foreground sm:inline">
            {tab === "rooms"
              ? "群聊 = 几个 agent 同处一室，@名字 才唤醒"
              : tab === "activity"
                ? "活动 = 它被什么唤醒、记了什么、计划怎么变"
                : "对话 = 一单一答，你的指令直接下单"}
          </span>
        </div>

        <TabsContent
          value="chat"
          data-chat-scroller
          className="mt-0 min-h-0 flex-1 overflow-y-auto data-[state=inactive]:hidden"
        >
          {chat.messages.isPending ? (
            <AgentChatSkeleton />
          ) : chat.messages.isError ? (
            <ErrorState
              message={(chat.messages.error as Error).message}
              onRetry={() => void chat.messages.refetch()}
            />
          ) : (
            <AgentChat
              items={chat.items}
              pending={chat.pending}
              stream={stream}
              activeBatchId={chat.activeBatchId}
              onRetry={chat.retry}
              retrying={chat.sending}
              cancelling={cancelTurn.isPending}
              onCancel={() => {
                if (chat.activeBatchId) cancelTurn.mutate(chat.activeBatchId);
              }}
            />
          )}
        </TabsContent>

        <TabsContent
          value="rooms"
          className="mt-0 min-h-0 flex-1 overflow-hidden data-[state=inactive]:hidden"
        >
          <RoomPanel />
        </TabsContent>

        <TabsContent
          value="activity"
          className="mt-0 min-h-0 flex-1 overflow-y-auto data-[state=inactive]:hidden"
        >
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
        </TabsContent>
      </Tabs>

      {tab === "chat" ? (
        <>
          <div className="space-y-2 border-t px-3 pt-3">
            <QuickActions
              disabled={chat.sending}
              onPick={(text) => {
                setDraft(text);
                textareaRef.current?.focus();
              }}
            />
          </div>

          <InputBar
            ref={textareaRef}
            value={draft}
            onValueChange={setDraft}
            sending={chat.sending}
            disabled={me.data.status !== "active"}
            onSend={(text) => chat.submit(text)}
          />
        </>
      ) : null}
    </Card>
  );
}

export default ChatPage;
