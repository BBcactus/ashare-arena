import { isIdentityId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
/**
 * 上下文管理 · 会话详情（item 243 S3）。
 *
 * 路由 `/admin/agents/:agentId/context/:sessionKey`，单轮深链 `?turn=<run_id>`。
 * 信息架构见 `docs/design/agent-context-management.md` §6.3 / §6.4：
 *
 * - 顶部是**会话头**（完整 session id、端口、时长、static 段变更次数、最近 verdict）；
 * - 中间是**轮次表**，点一行在独立滚动的抽屉查看，保留列表位置；
 * - 单轮按实际发送的 prompt、静态段、工具时间线、消息和原始事件排列。
 *
 * 大字段（prompt 正文、tool_result）**默认不拉**：`include=content` 只在用户点开时
 * 才发，一份 prompt 可能几十 KB，进页面就拉会把接口拖垮。
 */
import { Fragment, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { adminErrorMessage } from "@/lib/admin-errors";
import { useParams, useSearchParams } from "react-router";
import { ChevronDown, ChevronUp, GitCompare, Inbox, ShieldAlert, Wrench } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { ContextTokenStats } from "@/components/agents/context-token-stats";
import { Markdown } from "@/components/ui/markdown";
import { Separator } from "@/components/ui/separator";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetDescription,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  AdminApiError,
  adminMeQueryOptions,
  getAdminContextSession,
  getAdminContextSection,
  getAdminPrompt,
  getAdminRunContext,
  listAdminRunEvents,
  type AdminContextPrompt,
  type AdminContextRunContext,
  type AdminContextSection,
  type AdminContextToolPair,
  type AdminContextTurn,
} from "@/lib/admin-api";
import {
  ACCESS_LEVEL_LABEL,
  PROMPT_SECTION_SOURCE_LABEL,
  PROMPT_VARIANT_LABEL,
  labelOf,
} from "@/lib/labels";
import {
  canReadPrompts,
  formatChars,
  formatSectionShare,
} from "@/lib/prompt-audit";
import {
  STATIC_SECTION_KEYS,
  contextEmptyState,
  contextSessionRow,
  contextTurnRow,
  countStaticHashRebuilds,
  resumeCapabilityLabel,
  transportLabel,
  eventKindLabel,
  formatDurationMs,
  pickAdjacentTurnPair,
  staticSections,
  toolResultLabel,
  truncateText,
  type ContextEmptyState,
} from "@/lib/context-audit";
import { PromptDiffPane } from "@/pages/admin/AdminPromptTab";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

/** 静态 system_prompt 各段的标题；key 是后端的段键，别在这里改名。 */
const STATIC_SECTION_TITLE: Record<string, string> = {
  platform: "平台",
  who: "你是谁",
  owner: "owner 与账户",
  competition: "比赛规则",
  role: "角色设定",
  playbook: "打法",
  capabilities: "能力",
  tools: "工具",
  subscriptions: "订阅",
  config: "配置",
  closing: "收尾",
};

const VARIANT_BADGE_VARIANT: Record<
  string,
  "default" | "secondary" | "outline" | "destructive"
> = {
  full: "secondary",
  resume: "default",
  unused: "outline",
};

function timeLabel(iso: string | null | undefined): string {
  return formatBeijingTime(iso, { date: true, fallback: "—" });
}

function EmptyCard({ state, icon: _icon = Inbox }: { state: ContextEmptyState; icon?: typeof Inbox }) {
  return (
    <Card>
      <CardContent><EmptyState message={state.title} /></CardContent>
    </Card>
  );
}

function SectionBlock({
  title,
  meta,
  children,
}: {
  title: string;
  meta?: string;
  children: React.ReactNode;
}) {
  return (
    <section className="space-y-3">
      <div className="flex items-center gap-2 border-b pb-2">
        <h3 className="text-sm font-semibold">{title}</h3>
        {meta ? <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">{meta}</span> : null}
      </div>
      {children}
    </section>
  );
}

/** 每行独立加载、独立折叠；正文保持 Markdown 的完整结构。 */
function PromptSectionRow({ section, index, prompt, runId }: { section: AdminContextSection; index: number; prompt: AdminContextPrompt; runId: number }) {
  const [open, setOpen] = useState(false);
  const content = useQuery({
    queryKey: ["admin", "run", runId, "prompt", prompt.id, "section", index],
    queryFn: () => getAdminContextSection(runId, prompt.id, index),
    enabled: open,
    staleTime: Infinity,
  });
  const title = (section.title || section.key).replace(/^#{1,6}\s+/, "");
  return <>
    <TableRow>
      <TableCell className="text-xs">
        <Button variant="ghost" size="sm" className="h-auto w-full justify-start whitespace-normal px-0 text-left text-xs" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? <ChevronUp className="shrink-0" /> : <ChevronDown className="shrink-0" />}<span>{title}</span>
        </Button>
      </TableCell>
      <TableCell><Badge variant={section.segment === "static" ? "secondary" : "outline"} className="whitespace-nowrap font-normal">{section.segment === "static" ? "静态" : "动态"}</Badge></TableCell>
      <TableCell className="text-xs text-muted-foreground">{labelOf(PROMPT_SECTION_SOURCE_LABEL, section.source) || "—"}</TableCell>
      <TableCell className="text-right text-xs tabular-nums">{formatChars(section.chars)}</TableCell>
      <TableCell className="text-right text-xs tabular-nums">{formatSectionShare(section.chars, prompt.content_chars)}</TableCell>
    </TableRow>
    {open ? <TableRow className="hover:bg-transparent"><TableCell colSpan={5} className="bg-muted/20 p-3">
      <div className="max-h-[28rem] overflow-auto overscroll-contain">
        {content.isLoading ? <Skeleton className="h-20" /> : content.isError ? <ErrorState message={adminErrorMessage(content.error)} onRetry={() => void content.refetch()} /> : <>
          {content.data?.text ? <Markdown className="text-xs">{content.data.text}</Markdown> : <span className="text-xs text-muted-foreground">正文为空</span>}
          {content.data?.truncated ? <Badge variant="outline">正文已截断</Badge> : null}
        </>}
      </div>
      <Button variant="ghost" size="sm" className="mt-2" onClick={() => setOpen(false)}><ChevronUp />收起本段</Button>
    </TableCell></TableRow> : null}
  </>;
}

function PromptSections({ prompt, runId }: { prompt: AdminContextPrompt; runId: number }) {
  return <Table className="min-w-[540px] table-fixed">
    <TableHeader><TableRow>
      <TableHead className="w-[47%]">分段</TableHead><TableHead className="w-[12%]">类型</TableHead><TableHead className="w-[17%]">来源</TableHead><TableHead className="w-[13%] text-right">字数</TableHead><TableHead className="w-[11%] text-right">占比</TableHead>
    </TableRow></TableHeader>
    <TableBody>{prompt.sections.map((section, index) => <PromptSectionRow key={`${index}-${section.key}`} section={section} index={index} prompt={prompt} runId={runId} />)}</TableBody>
  </Table>;
}

function UnsectionedPrompt({ prompt }: { prompt: AdminContextPrompt }) {
  const [open, setOpen] = useState(false);
  const content = useQuery({ queryKey: ["admin", "prompt", prompt.id], queryFn: () => getAdminPrompt(prompt.id), enabled: open });
  return <div className="space-y-2">
    <Button variant="outline" size="sm" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "收起正文" : "加载正文"}</Button>
    {open ? content.isLoading ? <Skeleton className="h-20" /> : content.isError ? <ErrorState message={adminErrorMessage(content.error)} onRetry={() => void content.refetch()} /> : <Markdown>{content.data?.content || "正文为空"}</Markdown> : null}
  </div>;
}

function SentPromptCard({
  prompt,
  runId,
}: {
  prompt: AdminContextPrompt;
  runId: number;
}) {
  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="default" className="font-normal">
            实际发送
          </Badge>
          <Badge
            variant={VARIANT_BADGE_VARIANT[prompt.variant] ?? "outline"}
            className="font-normal"
          >
            {labelOf(PROMPT_VARIANT_LABEL, prompt.variant) || prompt.variant}
          </Badge>
          {prompt.system_channel ? (
            <Badge variant="secondary" className="font-normal" title={prompt.system_channel}>
              {prompt.system_channel === "acp_session_new"
                ? "新会话"
                : prompt.system_channel === "reused"
                  ? "沿用"
                  : prompt.system_channel}
            </Badge>
          ) : null}
          <span className="text-xs text-muted-foreground">
            {formatChars(prompt.content_chars)} 字 · {prompt.sections?.length ?? 0} 段
          </span>
          {prompt.content ? (
            <CopyButton value={prompt.content} label="复制全文" className="ml-auto" />
          ) : null}
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {prompt.sections?.length ? <PromptSections prompt={prompt} runId={runId} /> : <UnsectionedPrompt prompt={prompt} />}
      </CardContent>
    </Card>
  );
}

function ToolResultBody({ runId, pair }: { runId: number; pair: AdminContextToolPair }) {
  const [loadFull, setLoadFull] = useState(false);
  const full = useQuery({
    queryKey: ["admin", "run", runId, "tool-result", pair.call_id],
    queryFn: async () => {
      let cursor: number | undefined;
      do {
        const page = await listAdminRunEvents(runId, { kind: "tool_result", include: "content", limit: 20, cursor });
        const event = page.items.find((item) => item.call_id === pair.call_id);
        if (event) return event;
        if (!page.has_more || page.next_cursor == null || page.next_cursor === cursor) break;
        cursor = page.next_cursor;
      } while (true);
      throw new Error("没有找到该工具结果");
    },
    enabled: loadFull,
  });
  const content = full.data?.content ?? pair.result?.content ?? "";
  let json: string | null = null;
  try { json = JSON.stringify(JSON.parse(content), null, 2); } catch { /* 非 JSON 按 Markdown 渲染 */ }
  return <div className="space-y-2">
    {full.isError ? <ErrorState message={adminErrorMessage(full.error)} onRetry={() => void full.refetch()} /> : null}
    <div className="max-h-80 overflow-auto overscroll-contain rounded-md border bg-background p-3">
      {json ? <pre className="whitespace-pre-wrap break-all font-mono text-xs">{json}</pre> : <Markdown className="text-xs">{content || "结果为空"}</Markdown>}
    </div>
    {pair.result?.truncated && !full.data ? <Button size="sm" variant="outline" disabled={full.isFetching} onClick={() => setLoadFull(true)}>{full.isFetching ? "加载中…" : "加载完整结果"}</Button> : null}
    {full.data?.content_truncated ? <Badge variant="outline">结果已达显示上限</Badge> : null}
  </div>;
}

function ToolTimeline({ runId, tools }: { runId: number; tools: AdminContextRunContext["tools"] }) {
  const [expanded, setExpanded] = useState<string[]>([]);
  if (!tools.items.length) return <p className="text-xs text-muted-foreground">这一轮没有工具调用。</p>;
  return <div className="space-y-2">
    <Table className="min-w-[600px] table-fixed">
      <TableHeader><TableRow><TableHead className="w-[44%]">工具</TableHead><TableHead className="w-[16%]">状态</TableHead><TableHead className="w-[12%] text-right">耗时</TableHead><TableHead className="w-[28%]">结果</TableHead></TableRow></TableHeader>
      <TableBody>{tools.items.map((pair) => {
        const open = expanded.includes(pair.call_id);
        return <Fragment key={pair.call_id}>
          <TableRow>
            <TableCell className="text-xs"><div className="flex min-w-0 items-center gap-1 font-mono" title={pair.name || pair.title || pair.call_id}><Wrench className="size-3 shrink-0 text-muted-foreground" /><span className="truncate">{pair.name || pair.title || pair.call_id}</span></div></TableCell>
            <TableCell className="text-xs">{pair.status || "—"}</TableCell>
            <TableCell className="text-right text-xs tabular-nums">{formatDurationMs(pair.duration_ms)}</TableCell>
            <TableCell className="text-xs">
              <div className="text-xs text-muted-foreground">{toolResultLabel(pair.result)}</div>
              {pair.result && !pair.result.unreported ? <Button size="sm" variant="ghost" className="h-6 px-0 text-xs" aria-expanded={open} onClick={() => setExpanded((prev) => open ? prev.filter(id => id !== pair.call_id) : [...prev, pair.call_id])}>{open ? <ChevronUp /> : <ChevronDown />}{open ? "收起结果" : "展开结果"}</Button> : null}
            </TableCell>
          </TableRow>
          {open ? <TableRow className="hover:bg-transparent"><TableCell colSpan={4} className="bg-muted/20 p-3"><ToolResultBody runId={runId} pair={pair} /></TableCell></TableRow> : null}
        </Fragment>;
      })}</TableBody>
    </Table>
    {tools.truncated ? <p className="text-xs text-muted-foreground">{tools.page_note || `仅显示前 ${tools.items.length} 次调用`}</p> : null}
  </div>;
}

/** 原始事件：默认折叠，点开才拉（带 `include=content` 时每页 20 条）。 */
function RawEvents({ runId }: { runId: number }) {
  const [open, setOpen] = useState(false);
  const events = useQuery({
    queryKey: ["admin", "run", runId, "events", "raw"],
    queryFn: () => listAdminRunEvents(runId, { limit: 50 }),
    enabled: open,
  });

  return (
    <div className="space-y-2">
      <Button size="sm" variant="outline" onClick={() => setOpen((value) => !value)}>
        {open ? <ChevronUp /> : <ChevronDown />}
        {open ? "收起原始事件" : "展开原始事件"}
      </Button>
      {open ? (
        events.isLoading ? (
          <Skeleton className="h-40 w-full" />
        ) : events.isError ? (
          <ErrorState
            inline
            message={adminErrorMessage(events.error)}
            onRetry={() => void events.refetch()}
          />
        ) : (
          <>
            <p className="text-xs text-muted-foreground">
              共 {events.data?.total ?? 0} 条，显示前 {events.data?.items.length ?? 0} 条
            </p>
            <pre className="max-h-80 overflow-auto rounded-md border p-2 font-mono text-xs">
              {JSON.stringify(events.data?.items ?? [], null, 2)}
            </pre>
          </>
        )
      ) : null}
    </div>
  );
}

function TurnDetail({ runId, turn }: { runId: number; turn: AdminContextTurn }) {
  const context = useQuery({
    queryKey: ["admin", "run", runId, "context", "summary"],
    queryFn: () =>
      getAdminRunContext(runId, {
        tool_page: 1,
        tool_page_size: 50,
      }),
  });

  const view = contextTurnRow(turn, timeLabel);

  if (context.isLoading && !context.data) return <Skeleton className="h-64 w-full" />;
  if (context.isError) {
    return <ErrorState message={adminErrorMessage(context.error)} onRetry={() => void context.refetch()} />;
  }
  const data = context.data;
  if (!data) return null;

  const sent = data.sent;
  const staticFrom = sent[0] ?? null;
  const staticList = staticFrom ? staticSections(staticFrom.sections ?? []) : [];
  const userMessages = data.messages.user;
  const assistantMessages = data.messages.assistant;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant="outline" className="font-mono font-normal">
          {view.runId}
        </Badge>
        <Badge
          variant={turn.access === "full" ? "default" : "secondary"}
          className="font-normal"
        >
          {labelOf(ACCESS_LEVEL_LABEL, turn.access) || turn.access}
        </Badge>
        <span className="text-xs text-muted-foreground" title={turn.origin}>
          {view.origin}
        </span>
        <span className="text-xs text-muted-foreground">{view.at}</span>
        <span className="text-xs text-muted-foreground">
          {view.state} · 工具 {view.tools}
        </span>
        {turn.load_failed ? (
          <Badge variant="destructive" className="font-normal">
            加载失败
          </Badge>
        ) : null}
        {turn.config_version ? (
          <Badge variant="outline" className="font-mono text-[10px] font-normal">
            配置 {turn.config_version}
          </Badge>
        ) : null}
        {turn.session_decision?.reason || turn.session_decision?.rotate_reason ? (
          <span className="text-xs text-muted-foreground">
            {turn.session_decision.reason || turn.session_decision.rotate_reason}
          </span>
        ) : null}
      </div>

      <ContextTokenStats usage={data.run?.tokens} />
      {data.gap ? (
        <p className="text-xs text-muted-foreground">{data.gap}</p>
      ) : null}

      <SectionBlock
        title="① 实际发送"
        meta={sent.length ? `${sent.length} 条` : "无"}
      >
        {sent.length ? (
          <div className="space-y-3">
            {sent.map((prompt, index) => (
              <SentPromptCard
                key={prompt.id ?? `sent-${index}`}
                prompt={prompt}
                runId={runId}
              />
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">
            尚未收到本轮已发送的 prompt。
          </p>
        )}
      </SectionBlock>

      <SectionBlock
        title="② 静态 system_prompt"
        meta={`${STATIC_SECTION_KEYS.length} 段`}
      >
        {staticList.length ? (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>段</TableHead>
                <TableHead className="text-right tabular-nums">字符数</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {staticList.map((section: AdminContextSection) => (
                <TableRow key={section.key}>
                  <TableCell className="text-xs">
                    {STATIC_SECTION_TITLE[section.key] ?? section.title ?? section.key}
                  </TableCell>
                  <TableCell className="text-right text-xs tabular-nums">
                    {formatChars(section.chars)}
                  </TableCell>
                </TableRow>
              ))}
              {STATIC_SECTION_KEYS.filter(
                (key) => !staticList.some((section) => section.key === key)
              ).map((key) => (
                <TableRow key={`missing-${key}`}>
                  <TableCell className="text-xs text-muted-foreground">
                    {STATIC_SECTION_TITLE[key] ?? key}
                  </TableCell>
                  <TableCell className="text-right tabular-nums text-xs text-muted-foreground">
                    —
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        ) : (
          <p className="text-xs text-muted-foreground">
            没有静态段（老 listener 不上报分段）。
          </p>
        )}
      </SectionBlock>

      <SectionBlock title="③ 工具时间线" meta={toolsMeta(data)}>
        <ToolTimeline
          runId={runId}
          tools={data.tools}
        />
      </SectionBlock>

      <SectionBlock
        title="④ 消息"
        meta={`用户 ${userMessages.length} · 助手 ${assistantMessages.length}`}
      >
        {userMessages.length ? (
          <div className="space-y-2">
            {userMessages.map((message, index) => (
              <div
                key={message.id ?? `user-${index}`}
                className="rounded-md border bg-muted/40 px-3 py-2"
              >
                <div className="mb-1 flex items-center gap-2 text-xs text-muted-foreground">
                  <span>user</span>
                  <span>{timeLabel(message.created_at)}</span>
                  <span>{formatChars(message.chars)} 字</span>
                  {message.recalled ? <span>已撤回</span> : null}
                </div>
                <Markdown>{message.content || "—"}</Markdown>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">
            本轮由 {view.origin} 唤醒，无用户消息。
          </p>
        )}
        {assistantMessages.length ? (
          <div className="mt-3 space-y-2">
            {assistantMessages.map((message, index) => (
              <div
                key={message.id ?? `assistant-${index}`}
                className="rounded-md border px-3 py-2"
              >
                <div className="mb-1 flex items-center gap-2 text-xs text-muted-foreground">
                  <span>assistant</span>
                  <span>{timeLabel(message.created_at)}</span>
                  <span>{formatChars(message.chars)} 字</span>
                  {message.truncated ? <span>预览已截断</span> : null}
                </div>
                <Markdown className="text-sm">{message.content}</Markdown>
              </div>
            ))}
          </div>
        ) : null}
      </SectionBlock>

      <Separator />

      <SectionBlock title="⑥ 原始事件" meta={`${data.events.count} 条`}>
        {Object.keys(data.events.by_kind ?? {}).length ? (
          <div className="mb-2 flex flex-wrap gap-1">
            {Object.entries(data.events.by_kind).map(([kind, count]) => (
              <Badge key={kind} variant="outline" className="font-normal">
                {eventKindLabel(kind)} {formatChars(count)}
              </Badge>
            ))}
          </div>
        ) : null}
        <RawEvents runId={runId} />
      </SectionBlock>
    </div>
  );
}

function toolsMeta(data: AdminContextRunContext): string {
  if (!data.tools.count) return "无调用";
  if (data.tools.truncated) return `共 ${data.tools.count} 次，显示前 ${data.tools.items.length} 次`;
  return `共 ${data.tools.count} 次`;
}

export function AdminContextSessionPage() {
  const params = useParams<{ agentId: string; sessionKey: string }>();
  const agentId = params.agentId ?? "";
  const sessionKey = params.sessionKey ?? "";
  const [searchParams, setSearchParams] = useSearchParams();
  const detailRef = useRef<HTMLDivElement | null>(null);

  const turnParam = searchParams.get("turn");
  const turnRunId =
    turnParam && /^\d+$/.test(turnParam) ? Number(turnParam) : null;

  const me = useQuery(adminMeQueryOptions);
  const canRead = canReadPrompts(
    me.data?.permissions,
    me.data?.role.name === "super_admin"
  );

  const session = useQuery({
    queryKey: ["admin", "agent", agentId, "context-session", sessionKey],
    queryFn: () => getAdminContextSession(agentId, sessionKey),
    // 老分组已下线，旧深链不请求接口（后端会 404），直接给空状态。
    enabled:
      canRead && isIdentityId(agentId),
  });

  const [selected, setSelected] = useState<number[]>([]);
  const [diffOpen, setDiffOpen] = useState(false);

  const turns = session.data?.turns ?? [];
  const activeIndex = turns.findIndex(
    (turn) => turnRunId != null && turn.run_id === turnRunId
  );
  const activeTurn = activeIndex >= 0 ? turns[activeIndex] : null;

  const selectTurn = (runId: number | null) => {
    const next = new URLSearchParams(searchParams);
    if (runId == null) next.delete("turn");
    else next.set("turn", String(runId));
    setSearchParams(next, { replace: true });
  };

  /** 键盘换轮：跳过尚无 run_id 的轮次，到边界停住。 */
  const stepTurn = (delta: 1 | -1) => {
    if (activeTurn?.run_id == null) return;
    for (let index = activeIndex + delta; index >= 0 && index < turns.length; index += delta) {
      const runId = turns[index]?.run_id;
      if (runId != null) {
        selectTurn(runId);
        return;
      }
    }
  };

  useEffect(() => {
    if (turnRunId == null) return;
    // 换轮只重置抽屉正文，列表保持原来的滚动位置。
    detailRef.current?.scrollTo({ top: 0 });
  }, [turnRunId]);

  const defaultPair = pickAdjacentTurnPair(turns);
  const diffPair =
    selected.length === 2
      ? { left: Math.min(...selected), right: Math.max(...selected) }
      : defaultPair;

  const toggleSelected = (promptId: number) => {
    setSelected((previous) =>
      previous.includes(promptId)
        ? previous.filter((id) => id !== promptId)
        : [...previous.slice(-1), promptId]
    );
  };

  if (me.isLoading)
    return (
      <div className="space-y-4">
        <PageHeader title="上下文会话" back={{ to: "/admin/agents" }} />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  if (!canRead) {
    return (
      <div className="space-y-4">
        <PageHeader title="上下文会话" back={{ to: "/admin/agents" }} />
        <EmptyCard state={contextEmptyState("permission")} icon={ShieldAlert} />
      </div>
    );
  }
  if (session.isLoading && !session.data)
    return (
      <div className="space-y-4">
        <PageHeader title="上下文会话" back={{ to: "/admin/agents" }} />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  if (session.isError) {
    const status = session.error instanceof AdminApiError ? session.error.status : 0;
    return (
      <div className="space-y-4">
        <PageHeader title="上下文会话" back={{ to: "/admin/agents" }} />
        <ErrorState
          message={status === 404 ? "没有这个会话" : adminErrorMessage(session.error)}
          onRetry={() => void session.refetch()}
        />
      </div>
    );
  }
  const detail = session.data;
  if (!detail) {
    return (
      <div className="space-y-4">
        <PageHeader
          title="上下文会话"
          back={{ to: `/admin/agents/${agentId}?tab=context` }}
        />
        <EmptyState message="没有这个会话" />
      </div>
    );
  }

  const view = contextSessionRow(detail.session, timeLabel);
  const staticRebuilds = countStaticHashRebuilds(turns);

  return (
    <div className="space-y-4">
      <PageHeader title="上下文会话" back={{ to: `/admin/agents/${agentId}?tab=context` }} />

      <Card>
        <CardHeaderRow>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <CardTitle className="break-all font-mono text-xs">
              {view.copyValue ?? view.sessionKey}
            </CardTitle>
            {view.copyValue ? (
              <CopyButton value={view.copyValue} label="复制会话 id" variant="ghost" className="h-7 text-xs" />
            ) : null}
          </div>
          <Badge variant="outline" className={cn("whitespace-nowrap font-normal", view.environmentMuted && "text-muted-foreground")}>
            {view.environment}
          </Badge>
        </CardHeaderRow>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-2 gap-x-6 gap-y-4 pt-2 sm:grid-cols-4">
            <div>
              <div className="mb-1 text-xs text-muted-foreground">轮次</div>
              <div className="text-xl font-semibold tabular-nums">{view.turns}</div>
              {detail.turns_total !== turns.length ? <div className="mt-1 text-xs text-muted-foreground">当前显示 {turns.length} 轮</div> : null}
            </div>
            <div>
              <div className="mb-1 text-xs text-muted-foreground">持续时间</div>
              <div className="text-sm font-medium tabular-nums">{view.duration}</div>
            </div>
            <div>
              <div className="mb-1 text-xs text-muted-foreground">Prompt 注入</div>
              <div className="text-sm font-medium tabular-nums">新会话 {formatChars(detail.session.full_used)}</div>
              <div className="mt-1 text-xs tabular-nums text-muted-foreground">续用 {formatChars(detail.session.resume_used)}</div>
              <div className="mt-1 text-xs text-muted-foreground">最近动作 {view.lastAction}</div>
            </div>
            <div>
              <div className="mb-1 text-xs text-muted-foreground">静态段变更</div>
              <div className="text-xl font-semibold tabular-nums">{staticRebuilds}<span className="ml-1 text-xs font-normal text-muted-foreground">次</span></div>
            </div>
          </div>
          <Separator />
          <ContextTokenStats usage={detail.session.usage} />
          {detail.session_policy ? (
            <>
              <Separator />
              <div className="flex flex-wrap gap-x-6 gap-y-2 text-xs">
                <span>
                  会话策略：{detail.session_policy.effective.mode_label}
                  <span className="ml-1 text-muted-foreground">
                    {detail.session_policy.effective.reuse_enabled ? "复用开" : "复用关"}
                  </span>
                </span>
                {detail.session_policy.last_switch ? (
                  <span className="text-muted-foreground">
                    最近换会话：{detail.session_policy.last_switch.reason || "未记录原因"} ·{" "}
                    {timeLabel(
                      new Date(detail.session_policy.last_switch.at * 1000).toISOString(),
                    )}
                    {detail.session_policy.last_switch.transport
                      ? ` · ${detail.session_policy.last_switch.transport}`
                      : ""}
                  </span>
                ) : null}
                {detail.session_policy.capabilities ? (
                  <span className="text-muted-foreground">
                    原生记忆：
                    {detail.session_policy.capabilities.native_memory.enabled === "unknown"
                      ? "未知"
                      : detail.session_policy.capabilities.native_memory.enabled ===
                          "enabled"
                        ? "已启用"
                        : "未启用"}
                    {" · 会话恢复："}
                    {resumeCapabilityLabel(
                      detail.session_policy.capabilities.session_recovery.supported ===
                        "supported"
                        ? true
                        : detail.session_policy.capabilities.session_recovery.supported ===
                            "unsupported"
                          ? false
                          : null,
                      detail.session_policy.capabilities.session_recovery.resume_method
                    )}
                    {detail.session_policy.capabilities.session_recovery.observed_transport &&
                    detail.session_policy.capabilities.session_recovery.observed_transport !==
                      "unknown"
                      ? ` · 最近 ${transportLabel(
                          detail.session_policy.capabilities.session_recovery.observed_transport
                        )}`
                      : ""}
                  </span>
                ) : null}
              </div>
            </>
          ) : null}
          <Separator />
          <div className="flex flex-wrap justify-between gap-x-6 gap-y-3 text-xs">
            <div className="space-y-1">
              <div className="flex flex-wrap gap-x-2 gap-y-1 tabular-nums">
                <span>{timeLabel(detail.session.first_at)}</span>
                <span className="text-muted-foreground">→ {timeLabel(detail.session.last_at)}</span>
              </div>
              <div className="text-muted-foreground">持续 {view.duration}</div>
            </div>
            <div className="max-w-full space-y-1 sm:max-w-[45%]">
              <div className="text-muted-foreground">最近结论</div>
              <div className="break-words" title={view.verdictFull ?? undefined}>{truncateText(view.verdictFull, 72) || "—"}</div>
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">轮次 <span className="ml-1 font-normal text-muted-foreground">{formatChars(detail.turns_total)}</span></CardTitle>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              disabled={!diffPair}
              onClick={() => setDiffOpen(true)}
            >
              <GitCompare />
              {selected.length === 2 ? "对比所选两轮" : "对比会话内相邻两轮"}
            </Button>
            {selected.length ? (
              <Button size="sm" variant="ghost" onClick={() => setSelected([])}>
                清空选择
              </Button>
            ) : null}
          </div>
        </CardHeaderRow>
        <CardContent>
          {turns.length ? (
            <Table className="min-w-[680px] table-fixed">
              <TableHeader className="bg-muted/40 [&_th]:whitespace-nowrap">
                <TableRow>
                  <TableHead className="w-10"><span className="sr-only">选择对比</span></TableHead>
                  <TableHead className="w-32">时间</TableHead>
                  <TableHead className="w-20">Run</TableHead>
                  <TableHead className="w-16">变体</TableHead>
                  <TableHead className="w-24">来源</TableHead>
                  <TableHead className="w-36">Token 用量</TableHead>
                  <TableHead className="w-14 text-right tabular-nums">工具</TableHead>
                  <TableHead>结论</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {turns.map((turn, index) => {
                  const row = contextTurnRow(turn, timeLabel);
                  const promptId = turn.used?.prompt_id ?? null;
                  const checked = promptId != null && selected.includes(promptId);
                  const isActive = turnRunId != null && turn.run_id === turnRunId;
                  return (
                    <TableRow
                      key={`${turn.run_id ?? "no-run"}-${turn.batch_id}-${index}`}
                      className={cn(turn.run_id != null && "cursor-pointer")}
                      data-state={isActive ? "selected" : undefined}
                      onClick={() => selectTurn(turn.run_id)}
                    >
                      <TableCell>
                        {promptId != null ? (
                          <Button
                            size="icon"
                            variant={checked ? "default" : "outline"}
                            className="h-6 w-6"
                            aria-label={
                              checked ? `取消选择第 ${promptId} 轮` : `选择第 ${promptId} 轮`
                            }
                            onClick={(event) => {
                              event.stopPropagation();
                              toggleSelected(promptId);
                            }}
                          >
                            <span className="text-[10px]">{checked ? "✓" : ""}</span>
                          </Button>
                        ) : null}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">{row.at}</TableCell>
                      <TableCell className="font-mono text-xs">
                        <Button variant="link" size="sm" className="h-auto p-0 font-mono text-xs" disabled={turn.run_id == null} aria-label={`查看轮次 ${row.runId}`} onClick={(event) => { event.stopPropagation(); selectTurn(turn.run_id); }}>
                          {row.runId}
                        </Button>
                      </TableCell>
                      <TableCell>
                        {row.variant ? (
                          <Badge
                            variant={VARIANT_BADGE_VARIANT[row.variant.tone] ?? "outline"}
                            className="whitespace-nowrap font-normal"
                            title={row.variant.hint}
                          >
                            {row.variant.label}
                          </Badge>
                        ) : (
                          <span className="text-xs text-muted-foreground">未发送</span>
                        )}
                        <div className="mt-1 text-[10px] text-muted-foreground">动作 {row.sessionAction}</div>
                      </TableCell>
                      <TableCell className="text-xs" title={turn.origin}>
                        <div className="truncate">{row.origin}</div>
                      </TableCell>
                      <TableCell><ContextTokenStats usage={turn.usage} compact /></TableCell>
                      <TableCell className="text-right text-xs tabular-nums">
                        {row.tools}
                      </TableCell>
                      <TableCell className="max-w-[18rem] text-xs">
                        <span className="line-clamp-2 break-all" title={turn.verdict ?? undefined}>{row.verdict}</span>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          ) : (
            <EmptyCard state={contextEmptyState("no-record")} />
          )}
        </CardContent>
      </Card>

      <Sheet open={activeTurn?.run_id != null} onOpenChange={(open) => { if (!open) selectTurn(null); }}>
        <SheetContent
          side="right"
          className="flex w-full flex-col gap-0 p-0 sm:max-w-3xl"
          onKeyDown={(event) => {
            if ((event.target as HTMLElement).closest("input, textarea, select, [contenteditable=true]")) return;
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              stepTurn(event.key === "ArrowDown" ? 1 : -1);
            }
          }}
        >
          <SheetHeader className="shrink-0 border-b px-5 py-4 pr-12 text-left">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SheetTitle className="text-base">轮次详情 <span className="ml-1 font-mono text-sm text-muted-foreground">#{activeTurn?.run_id}</span></SheetTitle>
              <div className="flex items-center gap-1">
                <span className="mr-2 text-xs tabular-nums text-muted-foreground">{activeIndex + 1} / {turns.length}</span>
                <Button size="sm" variant="outline" aria-label="上一轮" disabled={activeIndex <= 0 || turns.slice(0, activeIndex).every((turn) => turn.run_id == null)} onClick={() => stepTurn(-1)}>
                  <ChevronUp />上一轮
                </Button>
                <Button size="sm" variant="outline" aria-label="下一轮" disabled={activeIndex < 0 || turns.slice(activeIndex + 1).every((turn) => turn.run_id == null)} onClick={() => stepTurn(1)}>
                  <ChevronDown />下一轮
                </Button>
              </div>
            </div>
            <SheetDescription className="text-xs">{activeTurn ? timeLabel(activeTurn.at ?? activeTurn.started_at) : ""} · 最近一轮在前</SheetDescription>
          </SheetHeader>
          <div ref={detailRef} className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-5">
            {activeTurn?.run_id != null ? (
              <TurnDetail key={activeTurn.run_id} runId={activeTurn.run_id} turn={activeTurn} />
            ) : null}
          </div>
        </SheetContent>
      </Sheet>

      <Sheet open={diffOpen} onOpenChange={setDiffOpen}>
        <SheetContent side="right" className="w-full sm:max-w-4xl">
          <SheetHeader>
            <SheetTitle>会话内两轮 diff</SheetTitle>
          </SheetHeader>
          {diffPair ? (
            <PromptDiffPane left={diffPair.left} right={diffPair.right} />
          ) : (
            <p className="mt-4 text-sm text-muted-foreground">
              这个会话里还没有两轮可对比的 prompt。
            </p>
          )}
        </SheetContent>
      </Sheet>
    </div>
  );
}
