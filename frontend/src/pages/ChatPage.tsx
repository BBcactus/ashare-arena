import { useRef, useState } from "react";
import { Activity, Loader2, MessageSquare, PlugZap } from "lucide-react";

import {
  ActivityPanel,
  ActivityPanelSkeleton,
} from "@/components/chat/activity-panel";
import { ChatHeader } from "@/components/chat/chat-header";
import { InputBar } from "@/components/chat/input-bar";
import { MessageList, MessageListSkeleton } from "@/components/chat/message-list";
import { QuickActions } from "@/components/chat/quick-actions";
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
  useAgentMe,
  useChatMessages,
  useSendDirective,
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
  const messages = useChatMessages(200);
  const activity = useAgentActivity(50);
  const send = useSendDirective();
  const [draft, setDraft] = useState("");
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  if (me.isPending) {
    return (
      <Card className="h-[calc(100dvh-7.5rem)] min-h-[420px]">
        <MessageListSkeleton />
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

  const fact = messages.data?.fact;
  const list = fact?.items ?? [];

  return (
    <Card className="flex h-[calc(100dvh-7.5rem)] min-h-[480px] flex-col overflow-hidden">
      <ChatHeader me={me.data} online={online} />

      <Tabs defaultValue="chat" className="flex min-h-0 flex-1 flex-col">
        <div className="flex items-center gap-2 border-b px-3 py-2">
          <TabsList className="h-8">
            <TabsTrigger value="chat" className="gap-1.5 text-xs">
              <MessageSquare className="size-3.5" />
              对话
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
          <span className="ml-auto text-[11px] text-muted-foreground">
            活动 = 它被什么唤醒、记了什么、计划怎么变
          </span>
        </div>

        <TabsContent
          value="chat"
          className="mt-0 min-h-0 flex-1 overflow-y-auto data-[state=inactive]:hidden"
        >
          {messages.isPending ? (
            <MessageListSkeleton />
          ) : messages.isError ? (
            <ErrorState
              message={(messages.error as Error).message}
              onRetry={() => void messages.refetch()}
            />
          ) : (
            <MessageList messages={list} pending={send.isPending} />
          )}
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

      <div className="space-y-2 border-t px-3 pt-3">
        <QuickActions
          disabled={send.isPending}
          onPick={(text) => {
            setDraft(text);
            textareaRef.current?.focus();
          }}
        />
        {send.isError ? (
          <p className="text-xs text-destructive">
            {(send.error as Error).message}
          </p>
        ) : null}
      </div>

      <InputBar
        ref={textareaRef}
        value={draft}
        onValueChange={setDraft}
        sending={send.isPending}
        disabled={me.data.status !== "active"}
        onSend={(text) => send.mutate(text)}
      />
    </Card>
  );
}

export default ChatPage;
