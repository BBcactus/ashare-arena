import { PageHeader } from "@/components/layout/page-header";
import { useEffect, useMemo, useState } from "react";
import { Activity, Menu, PartyPopper, PlugZap } from "lucide-react";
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
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useAgentActivity } from "@/lib/agent-queries";
import {
  CHAT_SIDEBAR_BREAKPOINT,
  CHAT_SIDEBAR_STORAGE_KEY,
  defaultSidebarExpanded,
  parseSidebarExpanded,
  serializeSidebarExpanded,
} from "@/lib/chat-display";
import { buildConversations, type Conversation } from "@/lib/conversation-types";
import { buildListenerAlerts } from "@/lib/listener-alert";
import { useInbox, useRooms } from "@/lib/room-queries";
import { useMyAgents, useMyActivity, useSession, useUserMe } from "@/lib/user-queries";

/**
 * 左侧栏（身份栏 + 会话列表）初始状态：记住上次的选择，第一次进来按屏宽定（窄屏收起）。
 *
 * 读 localStorage 必须包 try/catch——无痕模式 / 关闭站点数据时访问会抛，
 * 抛在这里会把整个对话页打白。
 */
function initialSidebarOpen(): boolean {
  if (typeof window === "undefined") return defaultSidebarExpanded(CHAT_SIDEBAR_BREAKPOINT);
  let raw: string | null = null;
  try {
    raw = window.localStorage.getItem(CHAT_SIDEBAR_STORAGE_KEY);
  } catch {
    raw = null;
  }
  return parseSidebarExpanded(raw, window.innerWidth);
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
 * 桌面：身份栏 72px + 会话列表 288px + 消息区；移动端：列表 ⇄ 消息区两级。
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
  // 活动栏是浮层：每次打开都是临时覆盖，不持久化
  const [activityOpen, setActivityOpen] = useState(false);

  useEffect(() => {
    try {
      window.localStorage.setItem(
        CHAT_SIDEBAR_STORAGE_KEY,
        serializeSidebarExpanded(sidebarOpen)
      );
    } catch {
      // 存不了就算了：本次会话照常生效，不因为存储不可用打断对话
    }
  }, [sidebarOpen]);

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

  if (myAgents.isSuccess && agents.length === 0) {
    return (
      <div className="space-y-4">
        <PageHeader title="对话" />
        <div className="mx-auto max-w-2xl py-6">
          <OnboardingCard />
        </div>
      </div>
    );
  }

  return (
    <TooltipProvider delayDuration={200}>
      <ChatDisplayProvider>
        <div className="flex h-[calc(100dvh-7.5rem)] min-h-[520px] flex-col gap-4">
          <div className="shrink-0"><PageHeader title="对话" /></div>
          <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border bg-background">
          <ListenerAlertBanner alerts={listenerAlerts} />
          <div className="flex min-h-0 flex-1">
            {sidebarOpen ? (
              <>
                <div className="hidden md:flex">
                  <IdentityRail
                    userName={userName}
                    conversations={conversations}
                    activeId={active?.kind === "dm" ? active.id : null}
                    onSelect={(id) => setActiveId(id)}
                    onConnectAgent={() => setConnectOpen(true)}
                    activityOpen={activityOpen}
                    onToggleActivity={() => setActivityOpen((value) => !value)}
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
                    onConnectAgent={() => setConnectOpen(true)}
                    onCollapseSidebar={() => setSidebarOpen(false)}
                    loading={roomsQuery.isPending && inboxQuery.isPending}
                  />
                </div>
              </>
            ) : (
              /*
                左侧栏收起：只留一条窄条，把宽度全还给消息区。展开入口在条顶，
                活动栏入口也挪到这里——否则收起后右侧浮层就没法打开了。
              */
              <aside className="flex w-12 shrink-0 flex-col items-center gap-1 border-r bg-muted/30 py-3">
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-9 rounded-xl"
                      aria-label="展开侧栏"
                      onClick={() => setSidebarOpen(true)}
                    >
                      <Menu className="size-4" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent side="right">展开侧栏</TooltipContent>
                </Tooltip>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-9 rounded-xl"
                      aria-label="活动栏"
                      onClick={() => setActivityOpen(true)}
                    >
                      <Activity className="size-4" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent side="right">活动栏</TooltipContent>
                </Tooltip>
              </aside>
            )}

            <section
              className={`${
                active || !sidebarOpen ? "flex" : "hidden md:flex"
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
                  // 切会话必须重挂载：组件实例复用会把上一个 agent 的乐观回合、草稿和
                  // 事件流订阅带过来（2026-11-24 串台），语义与 RoomView 的 key 一致
                  key={`dm-${active.agentId}`}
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
