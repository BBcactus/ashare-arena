import { PageHeader } from "@/components/layout/page-header";
import { useEffect, useMemo, useState } from "react";
import { Menu, PartyPopper, PlugZap } from "lucide-react";
import { Link } from "react-router-dom";

import { CreateAgentDialog } from "@/components/agent-create-dialog";
import { AgentConnectDialog } from "@/components/agents/agent-connect-dialog";
import { ActivityPanel, ActivityPanelSkeleton } from "@/components/chat/activity-panel";
import { ChatDisplayProvider } from "@/components/chat/chat-display";
import { ConversationList } from "@/components/chat/conversation-list";
import { CreateRoomDialog } from "@/components/chat/create-room-dialog";
import { DmView } from "@/components/chat/dm-view";
import { IdentityRail } from "@/components/chat/identity-rail";
import { ListenerAlertBanner } from "@/components/chat/listener-alert-banner";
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
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useMediaQuery } from "@/lib/use-media-query";
import { useAgentActivity } from "@/lib/agent-queries";
import {
  CHAT_SIDEBAR_BREAKPOINT,
  CHAT_SIDEBAR_STORAGE_KEY,

  parseSidebarExpanded,
  serializeSidebarExpanded,
} from "@/lib/chat-display";
import { buildConversations, type Conversation } from "@/lib/conversation-types";
import { buildListenerAlerts } from "@/lib/listener-alert";
import { useInbox, useRooms } from "@/lib/room-queries";
import { useMyAgents, useMyActivity, useSession, useUserMe } from "@/lib/user-queries";

/** 宽屏会话列表的偏好；窄屏的列表是临时浮层。 */
function initialSidebarOpen(): boolean {
  try {
    return parseSidebarExpanded(window.localStorage.getItem(CHAT_SIDEBAR_STORAGE_KEY), CHAT_SIDEBAR_BREAKPOINT);
  } catch {
    return true;
  }
}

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
      <CardHeader variant="description">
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
 * 身份栏常驻；标题旁的菜单在宽屏切换中栏，在窄屏打开会话选择器。
 */
export function ChatPage() {
  const token = useSession();
  const userMe = useUserMe();
  // 对话页的 agent 列表是「全量名录」：通讯录、建群成员、接入都是从这里取。
  // 取默认 20 条时，第 21 个 agent 会静默消失（新建完看不到，正好违反本条验收），
  // 所以按后端上限（`MAX_PAGE_SIZE=200`）一次取全。
  const myAgents = useMyAgents(1, 200);
  const agents = useMemo(() => myAgents.data?.items ?? [], [myAgents.data]);
  // 执行端失联（item 204）：判定在后端巡检，这里只挑出 lost 的 agent 画一条红条。
  // 列表每 30s 刷新，恢复后 `listener_state` 回到 online，红条自动消失。
  const listenerAlerts = useMemo(() => buildListenerAlerts(agents), [agents]);
  const roomsQuery = useRooms();
  const inboxQuery = useInbox();

  const [activeId, setActiveId] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [connectOpen, setConnectOpen] = useState(false);
  // 左侧栏折叠：切换后跨刷新记住（与 `AppLayout` 的左栏 RAIL_KEY 同一套习惯）
  const [sidebarOpen, setSidebarOpen] = useState(initialSidebarOpen);
  const wide = useMediaQuery(`(min-width: ${CHAT_SIDEBAR_BREAKPOINT}px)`);
  const [pickerOpen, setPickerOpen] = useState(false);
  // 活动栏是浮层：每次打开都是临时覆盖，不持久化
  const [activityOpen, setActivityOpen] = useState(false);

  useEffect(() => {
    if (wide) setPickerOpen(false);
  }, [wide]);

  function toggleSidebar() {
    const next = !sidebarOpen;
    setSidebarOpen(next);
    try {
      window.localStorage.setItem(CHAT_SIDEBAR_STORAGE_KEY, serializeSidebarExpanded(next));
    } catch {
      // 存储不可用时仍可在当前页面切换。
    }
  }

  const conversations = useMemo(
    () =>
      buildConversations({
        agents,
        rooms: roomsQuery.data?.items.filter(room => !room.archived_at) ?? [],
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

  useEffect(() => {
    if (activeId === null && resolvedId !== null) setActiveId(resolvedId);
  }, [activeId, resolvedId]);

  function selectConversation(id: string) {
    setActiveId(id);
    setPickerOpen(false);
  }

  // 活动流有两条通道：
  // - 单聊：agent 通道（`/activity`），只看当前这个 agent；
  // - 群聊 / 空会话：用户通道（`/my/activity`），名下**全部** agent 的时间线，
  //   靠 agent 下拉收窄（item 158）。
  const activityAgentId = active?.kind === "dm" ? active.agentId : null;
  const activity = useAgentActivity(50, null, activityAgentId);
  const [activityAgentFilter, setActivityAgentFilter] = useState<number | null>(null);
  const myActivity = useMyActivity(
    activityAgentFilter,
    1,
    50,
    activityAgentId === null && activityOpen,
  );

  const userName = userMe.data?.display_name || userMe.data?.username;

  if (!token) {
    return (
      <div className="space-y-4">
        <PageHeader title="对话" />
        <div className="mx-auto max-w-xl py-10">
          <LoginCard />
        </div>
      </div>
    );
  }

  if (myAgents.isSuccess && agents.length === 0 && roomsQuery.isSuccess && conversations.length === 0) {
    return (
      <div className="space-y-4">
        <PageHeader title="对话" />
        <div className="mx-auto max-w-2xl py-6">
          <OnboardingCard />
        </div>
      </div>
    );
  }

  const list = (
    <ConversationList
      conversations={conversations}
      activeId={resolvedId}
      onSelect={selectConversation}
      onCreateRoom={() => { setPickerOpen(false); setCreateOpen(true); }}
      onConnectAgent={() => { setPickerOpen(false); setConnectOpen(true); }}
      loading={roomsQuery.isPending || myAgents.isPending}
    />
  );
  const listOpen = wide ? sidebarOpen : pickerOpen;
  const menuLabel = listOpen ? "收起会话列表" : "展开会话列表";
  const menuButton = (
    <Button type="button" size="icon" variant="ghost" className="size-8 shrink-0"
      aria-label={menuLabel} title={menuLabel} aria-expanded={listOpen}
      aria-controls={wide ? "chat-conversation-list" : undefined}
      onClick={wide ? toggleSidebar : undefined}>
      <Menu />
    </Button>
  );
  const listToggle = wide ? menuButton : (
    <Popover open={pickerOpen} onOpenChange={setPickerOpen}>
      <PopoverTrigger asChild>{menuButton}</PopoverTrigger>
      <PopoverContent align="start" collisionPadding={8} aria-label="会话列表"
        className="h-[min(32rem,var(--radix-popover-content-available-height))] w-[min(20rem,calc(100vw-5rem))] overflow-hidden p-0">
        {list}
      </PopoverContent>
    </Popover>
  );

  return (
    <TooltipProvider delayDuration={200}>
      <ChatDisplayProvider>
        <div className="flex h-[calc(100dvh-8.5rem-env(safe-area-inset-bottom))] min-h-0 flex-col gap-2 min-[900px]:h-[calc(100dvh-5.5rem)]">
          <div className="shrink-0"><PageHeader title="对话" /></div>
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border bg-background">
          <ListenerAlertBanner alerts={listenerAlerts} />
          <div className="flex min-h-0 flex-1">
            <IdentityRail
              userName={userName}
              conversations={conversations}
              activeId={resolvedId}
              onSelect={selectConversation}
              onConnectAgent={() => setConnectOpen(true)}
              activityOpen={activityOpen}
              onToggleActivity={() => setActivityOpen((value) => !value)}
            />
            {wide && sidebarOpen && (
              <aside id="chat-conversation-list" aria-label="会话列表" className="w-72 shrink-0 border-r">
                {list}
              </aside>
            )}

            <section className="flex min-h-0 min-w-0 flex-1 flex-col">
              {!active && <div className="border-b p-1">{listToggle}</div>}
              {!active ? (
                <div className="flex flex-1 flex-col items-center justify-center gap-2 text-center">
                  <PartyPopper className="size-6 text-muted-foreground" />
                  <p className="text-sm font-medium">选一个会话开始</p>

                </div>
              ) : active.kind === "dm" ? (
                <DmView
                  // 切会话必须重挂载：组件实例复用会把上一个 agent 的乐观回合、草稿和
                  // 事件流订阅带过来（2026-11-24 串台），语义与 RoomView 的 key 一致
                  key={`dm-${active.agentId}`}
                  agentId={active.agentId}
                  userId={userMe.data?.id ?? null}
                  listToggle={listToggle}
                />
              ) : (
                <RoomView
                  key={active.roomId}
                  roomId={active.roomId}
                  userId={userMe.data?.id ?? null}
                  agents={agents}
                  listToggle={listToggle}
                  onDissolved={() => setActiveId(null)}
                />
              )}
            </section>

            <CreateRoomDialog
              agents={agents}
              open={createOpen}
              onOpenChange={setCreateOpen}
              onCreated={(roomId) => selectConversation(`room:${roomId}`)}
            />

            <AgentConnectDialog
              open={connectOpen}
              onOpenChange={setConnectOpen}
              agents={agents}
            />

            {/*
              活动栏：右侧浮层（`Sheet`），打开时盖在消息区上、不占宽度，点遮罩或关闭按钮收起。
              桌面与窄屏同一个形态——活动流是临时查看，不该长期挤压正文。
            */}
            <Sheet open={activityOpen} onOpenChange={setActivityOpen}>
              <SheetContent side="right" className="w-full sm:max-w-md">
                <SheetHeader>
                  <SheetTitle>活动</SheetTitle>
                </SheetHeader>
                <div className="mt-3 min-h-0 flex-1 overflow-y-auto">
                  {activityAgentId === null ? (
                    myActivity.isPending ? (
                      <ActivityPanelSkeleton />
                    ) : myActivity.isError ? (
                      <ErrorState
                        message={(myActivity.error as Error).message}
                        onRetry={() => void myActivity.refetch()}
                      />
                    ) : (
                      <ActivityPanel
                        items={myActivity.data?.items ?? []}
                        agentId={null}
                        agentFilter={{
                          agents: agents.map((agent) => ({
                            id: agent.agent_id,
                            name: agent.name,
                          })),
                          value: activityAgentFilter,
                          onChange: setActivityAgentFilter,
                        }}
                      />
                    )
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
          </div>
        </div>
      </ChatDisplayProvider>
    </TooltipProvider>
  );
}

export default ChatPage;
