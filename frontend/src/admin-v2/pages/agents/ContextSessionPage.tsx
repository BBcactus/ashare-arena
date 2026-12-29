import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router";
import { ChevronDown, ChevronLeft, ChevronUp, GitCompare, Wrench } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { ContextTokenStats } from "@/components/agents/context-token-stats";
import { AdminMarkdown as Markdown } from "../../ui/markdown";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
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
  adminMeQueryOptions,
  getAdminContextSection,
  getAdminContextSession,
  getAdminPrompt,
  getAdminPromptDiff,
  getAdminRunContext,
  listAdminRunEvents,
  type AdminContextPrompt,
  type AdminContextRunContext,
  type AdminContextSection,
  type AdminContextSessionDetail,
  type AdminContextToolPair,
  type AdminContextTurn,
  type AdminPromptDiff,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { isIdentityId } from "@/lib/identity-ids";
import {
  ACCESS_LEVEL_LABEL,
  PROMPT_DIFF_STATUS_LABEL,
  PROMPT_SECTION_SOURCE_LABEL,
  PROMPT_VARIANT_LABEL,
  labelOf,
} from "@/lib/labels";
import {
  canReadPrompts,
  diffLineKind,
  formatChars,
  formatSectionShare,
  summarizePromptDiff,
} from "@/lib/prompt-audit";
import {
  STATIC_SECTION_KEYS,
  contextEmptyState,
  contextSessionRow,
  contextTurnRow,
  countStaticHashRebuilds,
  eventKindLabel,
  formatDurationMs,
  nativeMemoryHint,
  nativeMemoryLabel,
  pickAdjacentTurnPair,
  resumeCapabilityLabel,
  staticSections,
  toolResultLabel,
  transportLabel,
  truncateText,
} from "@/lib/context-audit";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

import { qk } from "../../api/query-keys";
import { v2Path } from "../../paths";
import {
  AsyncContent,
  asyncErrorRequestId,
  asyncErrorStatus,
} from "../../ui/async-content";
import { PageHeader } from "../../ui/page-header";
import { EmptyState, ErrorState, ForbiddenInline } from "../../ui/states";

/**
 * 上下文管理 · 会话详情（admin-v2 T3.5，由 v1 会话详情页迁移）。
 *
 * 路由 `/admin-v2/agents/:agentId/context/:sessionKey`，单轮深链 `?turn=<run_id>`。
 * 原页面的 6 个分支收敛到 `AsyncContent`：
 * 1. `me` 首载 → 骨架；
 * 2. `me` 无 `agent:prompt:read` → `ForbiddenInline`（区块级 403 语义，不登出）；
 * 3. 会话首载 → 骨架；
 * 4. 会话加载失败 → `ErrorState`（404 仍显示「没有这个会话」+ 重试）；
 * 5. 接口成功但无会话详情 → `EmptyState`「没有这个会话」；
 * 6. 正常 → 会话头 + 轮次表 + 抽屉。
 *
 * 大字段（prompt 正文、tool_result）**默认不拉**：只有用户点开时才拉，一份 prompt
 * 可能几十 KB，进页面就拉会把接口拖垮。渲染结构与字段口径沿用旧页，不改会话上下文计算。
 */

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

const DIFF_LINE_LIMIT = 400;

function repeatedToolsLabel(tools?: { name: string; count: number }[]): string {
  if (!tools?.length) return "";
  return tools.map((tool) => `${tool.name}×${tool.count}`).join("、");
}

function timeLabel(iso: string | null | undefined): string {
  return formatBeijingTime(iso, { date: true, fallback: "—" });
}

function BackToAgentDetail({ agentId }: { agentId: string }) {
  return (
    <Button asChild variant="ghost" size="sm">
      <Link to={v2Path("agent-detail", { agentId }, { tab: "context" })}>
        <ChevronLeft />
        返回 Agent 详情
      </Link>
    </Button>
  );
}

function BackToAgents() {
  return (
    <Button asChild variant="ghost" size="sm">
      <Link to={v2Path("agents")}>返回 Agent 管理</Link>
    </Button>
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
        {meta ? (
          <span className="rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground">
            {meta}
          </span>
        ) : null}
      </div>
      {children}
    </section>
  );
}

/** 每行独立加载、独立折叠；正文保持 Markdown 的完整结构。 */
function PromptSectionRow({
  section,
  index,
  prompt,
  runId,
}: {
  section: AdminContextSection;
  index: number;
  prompt: AdminContextPrompt;
  runId: number;
}) {
  const [open, setOpen] = useState(false);
  const content = useQuery({
    queryKey: qk.contextSession.promptSection(runId, prompt.id, index),
    queryFn: () => getAdminContextSection(runId, prompt.id, index),
    enabled: open,
    staleTime: Infinity,
  });
  const title = (section.title || section.key).replace(/^#{1,6}\s+/, "");
  return (
    <>
      <TableRow>
        <TableCell className="text-xs">
          <Button
            variant="ghost"
            size="sm"
            className="h-auto w-full justify-start whitespace-normal px-0 text-left text-xs"
            aria-expanded={open}
            onClick={() => setOpen(!open)}
          >
            {open ? <ChevronUp className="shrink-0" /> : <ChevronDown className="shrink-0" />}
            <span>{title}</span>
            {section.anchor ? (
              <Badge
                variant="outline"
                className="ml-1 whitespace-nowrap px-1.5 py-0 text-[10px] font-normal text-muted-foreground"
                title="去重后只发短锚点（同会话内容未变）"
              >
                锚点
              </Badge>
            ) : null}
          </Button>
        </TableCell>
        <TableCell>
          <Badge
            variant={section.segment === "static" ? "secondary" : "outline"}
            className="whitespace-nowrap font-normal"
          >
            {section.segment === "static" ? "静态" : "动态"}
          </Badge>
        </TableCell>
        <TableCell className="text-xs text-muted-foreground">
          {labelOf(PROMPT_SECTION_SOURCE_LABEL, section.source) || "—"}
        </TableCell>
        <TableCell className="text-right text-xs tabular-nums">
          {formatChars(section.chars)}
        </TableCell>
        <TableCell className="text-right text-xs tabular-nums">
          {formatSectionShare(section.chars, prompt.content_chars)}
        </TableCell>
      </TableRow>
      {open ? (
        <TableRow className="hover:bg-transparent">
          <TableCell colSpan={5} className="bg-muted/20 p-3">
            <div className="max-h-[28rem] overflow-auto overscroll-contain">
              <AsyncContent
                query={content}
                skeleton={<Skeleton className="h-20" />}
                empty={false}
              >
                {(data) => (
                  <>
                    {data.text ? (
                      <Markdown className="text-xs">{data.text}</Markdown>
                    ) : (
                      <span className="text-xs text-muted-foreground">正文为空</span>
                    )}
                    {data.truncated ? <Badge variant="outline">正文已截断</Badge> : null}
                  </>
                )}
              </AsyncContent>
            </div>
            <Button variant="ghost" size="sm" className="mt-2" onClick={() => setOpen(false)}>
              <ChevronUp />
              收起本段
            </Button>
          </TableCell>
        </TableRow>
      ) : null}
    </>
  );
}

function PromptSections({ prompt, runId }: { prompt: AdminContextPrompt; runId: number }) {
  return (
    <Table className="min-w-[540px] table-fixed">
      <TableHeader>
        <TableRow>
          <TableHead className="w-[47%]">分段</TableHead>
          <TableHead className="w-[12%]">类型</TableHead>
          <TableHead className="w-[17%]">来源</TableHead>
          <TableHead className="w-[13%] text-right">字数</TableHead>
          <TableHead className="w-[11%] text-right">占比</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {prompt.sections.map((section, index) => (
          <PromptSectionRow
            key={`${index}-${section.key}`}
            section={section}
            index={index}
            prompt={prompt}
            runId={runId}
          />
        ))}
      </TableBody>
    </Table>
  );
}

function UnsectionedPrompt({ prompt }: { prompt: AdminContextPrompt }) {
  const [open, setOpen] = useState(false);
  const content = useQuery({
    queryKey: qk.contextSession.prompt(prompt.id),
    queryFn: () => getAdminPrompt(prompt.id),
    enabled: open,
  });
  return (
    <div className="space-y-2">
      <Button variant="outline" size="sm" aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? "收起正文" : "加载正文"}
      </Button>
      {open ? (
        <AsyncContent
          query={content}
          skeleton={<Skeleton className="h-20" />}
          empty={false}
        >
          {(data) => <Markdown>{data.content || "正文为空"}</Markdown>}
        </AsyncContent>
      ) : null}
    </div>
  );
}

function SentPromptCard({ prompt, runId }: { prompt: AdminContextPrompt; runId: number }) {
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
        {prompt.sections?.length ? (
          <PromptSections prompt={prompt} runId={runId} />
        ) : (
          <UnsectionedPrompt prompt={prompt} />
        )}
      </CardContent>
    </Card>
  );
}

function ToolResultBody({ runId, pair }: { runId: number; pair: AdminContextToolPair }) {
  const [loadFull, setLoadFull] = useState(false);
  const full = useQuery({
    queryKey: qk.contextSession.toolResult(runId, pair.call_id),
    queryFn: async () => {
      let cursor: number | undefined;
      do {
        const page = await listAdminRunEvents(runId, {
          kind: "tool_result",
          include: "content",
          limit: 20,
          cursor,
        });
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
  try {
    json = JSON.stringify(JSON.parse(content), null, 2);
  } catch {
    /* 非 JSON 按 Markdown 渲染 */
  }
  return (
    <div className="space-y-2">
      {full.isError ? (
        <ErrorState
          inline
          message={adminErrorMessage(full.error)}
          onRetry={() => void full.refetch()}
        />
      ) : null}
      <div className="max-h-80 overflow-auto overscroll-contain rounded-md border bg-background p-3">
        {json ? (
          <pre className="whitespace-pre-wrap break-all font-mono text-xs">{json}</pre>
        ) : (
          <Markdown className="text-xs">{content || "结果为空"}</Markdown>
        )}
      </div>
      {pair.result?.truncated && !full.data ? (
        <Button
          size="sm"
          variant="outline"
          disabled={full.isFetching}
          onClick={() => setLoadFull(true)}
        >
          {full.isFetching ? "加载中…" : "加载完整结果"}
        </Button>
      ) : null}
      {full.data?.content_truncated ? <Badge variant="outline">结果已达显示上限</Badge> : null}
    </div>
  );
}

function ToolTimeline({
  runId,
  tools,
  repeated,
}: {
  runId: number;
  tools: AdminContextRunContext["tools"];
  repeated?: AdminContextRunContext["repeated_tools"];
}) {
  const [expanded, setExpanded] = useState<string[]>([]);
  if (!tools.items.length) {
    return <p className="text-xs text-muted-foreground">这一轮没有工具调用。</p>;
  }
  const repeatedText = repeatedToolsLabel(repeated);
  return (
    <div className="space-y-2">
      {repeatedText ? (
        <div className="flex flex-wrap items-center gap-2 rounded-md border bg-muted/30 px-3 py-2 text-xs">
          <Badge variant="destructive" className="font-normal">
            同轮重复调用
          </Badge>
          <span className="break-all font-mono">{repeatedText}</span>
          <span className="text-muted-foreground">
            同一轮里反复调同一个工具，可能是浪费上下文或 agent 在空转。
          </span>
        </div>
      ) : null}
      <Table className="min-w-[600px] table-fixed">
        <TableHeader>
          <TableRow>
            <TableHead className="w-[44%]">工具</TableHead>
            <TableHead className="w-[16%]">状态</TableHead>
            <TableHead className="w-[12%] text-right">耗时</TableHead>
            <TableHead className="w-[28%]">结果</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {tools.items.map((pair) => {
            const open = expanded.includes(pair.call_id);
            return (
              <Fragment key={pair.call_id}>
                <TableRow>
                  <TableCell className="text-xs">
                    <div
                      className="flex min-w-0 items-center gap-1 font-mono"
                      title={pair.name || pair.title || pair.call_id}
                    >
                      <Wrench className="size-3 shrink-0 text-muted-foreground" />
                      <span className="truncate">{pair.name || pair.title || pair.call_id}</span>
                    </div>
                  </TableCell>
                  <TableCell className="text-xs">{pair.status || "—"}</TableCell>
                  <TableCell className="text-right text-xs tabular-nums">
                    {formatDurationMs(pair.duration_ms)}
                  </TableCell>
                  <TableCell className="text-xs">
                    <div className="text-xs text-muted-foreground">
                      {toolResultLabel(pair.result)}
                    </div>
                    {pair.result && !pair.result.unreported ? (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-6 px-0 text-xs"
                        aria-expanded={open}
                        onClick={() =>
                          setExpanded((prev) =>
                            open
                              ? prev.filter((id) => id !== pair.call_id)
                              : [...prev, pair.call_id],
                          )
                        }
                      >
                        {open ? <ChevronUp /> : <ChevronDown />}
                        {open ? "收起结果" : "展开结果"}
                      </Button>
                    ) : null}
                  </TableCell>
                </TableRow>
                {open ? (
                  <TableRow className="hover:bg-transparent">
                    <TableCell colSpan={4} className="bg-muted/20 p-3">
                      <ToolResultBody runId={runId} pair={pair} />
                    </TableCell>
                  </TableRow>
                ) : null}
              </Fragment>
            );
          })}
        </TableBody>
      </Table>
      {tools.truncated ? (
        <p className="text-xs text-muted-foreground">
          {tools.page_note || `仅显示前 ${tools.items.length} 次调用`}
        </p>
      ) : null}
    </div>
  );
}

/** 原始事件：默认折叠，点开才拉（带 `include=content` 时每页 20 条）。 */
function RawEvents({ runId }: { runId: number }) {
  const [open, setOpen] = useState(false);
  const events = useQuery({
    queryKey: qk.contextSession.rawEvents(runId),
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
        <AsyncContent
          query={events}
          skeleton={<Skeleton className="h-40 w-full" />}
          empty={false}
        >
          {(data) => (
            <>
              <p className="text-xs text-muted-foreground">
                共 {data.total ?? 0} 条，显示前 {data.items.length ?? 0} 条
              </p>
              <pre className="max-h-80 overflow-auto rounded-md border p-2 font-mono text-xs">
                {JSON.stringify(data.items ?? [], null, 2)}
              </pre>
            </>
          )}
        </AsyncContent>
      ) : null}
    </div>
  );
}

function toolsMeta(data: AdminContextRunContext): string {
  if (!data.tools.count) return "无调用";
  const repeated = repeatedToolsLabel(data.repeated_tools);
  const base = data.tools.truncated
    ? `共 ${data.tools.count} 次，显示前 ${data.tools.items.length} 次`
    : `共 ${data.tools.count} 次`;
  return repeated ? `${base} · 同名多次：${repeated}` : base;
}

function TurnDetailBody({
  runId,
  turn,
  data,
}: {
  runId: number;
  turn: AdminContextTurn;
  data: AdminContextRunContext;
}) {
  const view = contextTurnRow(turn, timeLabel);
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
      <p className="text-xs text-muted-foreground">
        输入/输出为本轮累计（同一轮内多步工具调用逐次累加），不是单次 prompt 长度；单次
        prompt 实际字数见下方「实际发送」。
      </p>
      {data.gap ? <p className="text-xs text-muted-foreground">{data.gap}</p> : null}

      <SectionBlock title="① 实际发送" meta={sent.length ? `${sent.length} 条` : "无"}>
        {sent.length ? (
          <div className="space-y-3">
            {sent.map((prompt, index) => (
              <SentPromptCard key={prompt.id ?? `sent-${index}`} prompt={prompt} runId={runId} />
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">尚未收到本轮已发送的 prompt。</p>
        )}
      </SectionBlock>

      <SectionBlock title="② 静态 system_prompt" meta={`${STATIC_SECTION_KEYS.length} 段`}>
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
                (key) => !staticList.some((section) => section.key === key),
              ).map((key) => (
                <TableRow key={`missing-${key}`}>
                  <TableCell className="text-xs text-muted-foreground">
                    {STATIC_SECTION_TITLE[key] ?? key}
                  </TableCell>
                  <TableCell className="text-right text-xs tabular-nums text-muted-foreground">
                    —
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        ) : (
          <p className="text-xs text-muted-foreground">没有静态段（老 listener 不上报分段）。</p>
        )}
      </SectionBlock>

      <SectionBlock title="③ 工具时间线" meta={toolsMeta(data)}>
        <ToolTimeline runId={runId} tools={data.tools} repeated={data.repeated_tools} />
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

/** 单轮上下文：默认不拉正文，`gap` / 加载失败 / 无发送按后端原文展示。 */
export function TurnDetail({
  runId,
  turn,
}: {
  runId: number;
  turn: AdminContextTurn;
}) {
  const context = useQuery({
    queryKey: qk.contextSession.runContext(runId),
    queryFn: () =>
      getAdminRunContext(runId, {
        tool_page: 1,
        tool_page_size: 50,
      }),
  });
  return (
    <AsyncContent query={context} skeleton={<Skeleton className="h-64 w-full" />}>
      {(data) => <TurnDetailBody runId={runId} turn={turn} data={data} />}
    </AsyncContent>
  );
}

function PromptDiffBody({
  diff,
  showAll,
  onShowAll,
}: {
  diff: AdminPromptDiff;
  showAll: boolean;
  onShowAll: () => void;
}) {
  const lines = useMemo(() => (diff.diff ?? "").split("\n"), [diff.diff]);
  const visibleLines = showAll ? lines : lines.slice(0, DIFF_LINE_LIMIT);
  const hiddenLines = lines.length - visibleLines.length;

  return (
    <ScrollArea className="h-[calc(100vh-8rem)] pr-3">
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <Badge variant="outline" className="font-normal">
            #{diff.left.id} {labelOf(PROMPT_VARIANT_LABEL, diff.left.variant)}
          </Badge>
          <span className="text-muted-foreground">→</span>
          <Badge variant="outline" className="font-normal">
            #{diff.right.id} {labelOf(PROMPT_VARIANT_LABEL, diff.right.variant)}
          </Badge>
          {diff.truncated ? (
            <Badge variant="destructive" className="font-normal">
              diff 已截断
            </Badge>
          ) : null}
        </div>

        <p className="text-sm font-medium">{summarizePromptDiff(diff)}</p>

        {(diff.sections?.length ?? 0) > 0 ? (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>段</TableHead>
                <TableHead>状态</TableHead>
                <TableHead className="text-right tabular-nums">字数变化</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {(diff.sections ?? []).map((section) => (
                <TableRow key={section.key}>
                  <TableCell className="font-mono text-sm">{section.key}</TableCell>
                  <TableCell>
                    <Badge
                      variant={
                        section.status === "changed"
                          ? "default"
                          : section.status === "same"
                            ? "outline"
                            : "secondary"
                      }
                      className="font-normal"
                    >
                      {labelOf(PROMPT_DIFF_STATUS_LABEL, section.status)}
                    </Badge>
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {section.chars_delta > 0 ? "+" : ""}
                    {formatChars(section.chars_delta)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        ) : null}

        <pre className="overflow-x-auto rounded-md border p-2 font-mono text-xs leading-relaxed">
          {visibleLines.map((line, index) => (
            <div
              key={index}
              className={cn(
                diffLineKind(line) === "add" &&
                  "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300",
                diffLineKind(line) === "del" &&
                  "bg-rose-50 text-rose-700 dark:bg-rose-950/40 dark:text-rose-300",
                diffLineKind(line) === "meta" && "text-muted-foreground",
              )}
            >
              {line || " "}
            </div>
          ))}
        </pre>
        {hiddenLines > 0 ? (
          <Button size="sm" variant="outline" onClick={onShowAll}>
            <ChevronDown />
            展开其余 {formatChars(hiddenLines)} 行
          </Button>
        ) : null}
      </div>
    </ScrollArea>
  );
}

/**
 * 会话内两轮 prompt diff。
 *
 * 旧版页面曾从旧 `AdminPromptTab` import `PromptDiffPane`；admin-v2 的 isolation 门禁禁止
 * import 旧 admin 页面目录，所以把该纯展示块（仅依赖 `getAdminPromptDiff` + 已有
 * `summarizePromptDiff` / `diffLineKind`）在本页内迁移，接口与字段口径不变。
 */
export function PromptDiffPane({ left, right }: { left: number; right: number }) {
  const [showAll, setShowAll] = useState(false);
  const diff = useQuery({
    queryKey: qk.contextSession.promptDiff(left, right),
    queryFn: () => getAdminPromptDiff(left, right),
  });

  return (
    <AsyncContent query={diff} skeleton={<Skeleton className="mt-4 h-64 w-full" />}>
      {(data) => (
        <PromptDiffBody
          key={`${left}-${right}`}
          diff={data}
          showAll={showAll}
          onShowAll={() => setShowAll(true)}
        />
      )}
    </AsyncContent>
  );
}

function ContextSessionView({ detail }: { detail: AdminContextSessionDetail }) {
  const [searchParams, setSearchParams] = useSearchParams();
  const detailRef = useRef<HTMLDivElement | null>(null);

  const turnParam = searchParams.get("turn");
  const turnRunId = turnParam && /^\d+$/.test(turnParam) ? Number(turnParam) : null;

  const [selected, setSelected] = useState<number[]>([]);
  const [diffOpen, setDiffOpen] = useState(false);

  const turns = detail.turns ?? [];
  const activeIndex = turns.findIndex(
    (turn) => turnRunId != null && turn.run_id === turnRunId,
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
        : [...previous.slice(-1), promptId],
    );
  };

  const view = contextSessionRow(detail.session, timeLabel);
  const staticRebuilds = countStaticHashRebuilds(turns);

  return (
    <>
      <Card>
        <CardHeaderRow>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <CardTitle className="break-all font-mono text-xs">
              {view.copyValue ?? view.sessionKey}
            </CardTitle>
            {view.copyValue ? (
              <CopyButton
                value={view.copyValue}
                label="复制会话 id"
                variant="ghost"
                className="h-7 text-xs"
              />
            ) : null}
          </div>
          <Badge
            variant="outline"
            className={cn(
              "whitespace-nowrap font-normal",
              view.environmentMuted && "text-muted-foreground",
            )}
          >
            {view.environment}
          </Badge>
        </CardHeaderRow>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-2 gap-x-6 gap-y-4 pt-2 sm:grid-cols-4">
            <div>
              <div className="mb-1 text-xs text-muted-foreground">轮次</div>
              <div className="text-xl font-semibold tabular-nums">{view.turns}</div>
              {detail.turns_total !== turns.length ? (
                <div className="mt-1 text-xs text-muted-foreground">
                  当前显示 {turns.length} 轮
                </div>
              ) : null}
            </div>
            <div>
              <div className="mb-1 text-xs text-muted-foreground">持续时间</div>
              <div className="text-sm font-medium tabular-nums">{view.duration}</div>
            </div>
            <div>
              <div className="mb-1 text-xs text-muted-foreground">Prompt 注入</div>
              <div className="text-sm font-medium tabular-nums">
                新会话 {formatChars(detail.session.full_used)}
              </div>
              <div className="mt-1 text-xs tabular-nums text-muted-foreground">
                续用 {formatChars(detail.session.resume_used)}
              </div>
              <div className="mt-1 text-xs text-muted-foreground">最近动作 {view.lastAction}</div>
            </div>
            <div>
              <div className="mb-1 text-xs text-muted-foreground">静态段变更</div>
              <div className="text-xl font-semibold tabular-nums">
                {staticRebuilds}
                <span className="ml-1 text-xs font-normal text-muted-foreground">次</span>
              </div>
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
                  <span
                    className="text-muted-foreground"
                    title={nativeMemoryHint(detail.session_policy.capabilities.native_memory)}
                  >
                    原生记忆：{nativeMemoryLabel(detail.session_policy.capabilities.native_memory)}
                    {" · 会话恢复："}
                    {resumeCapabilityLabel(
                      detail.session_policy.capabilities.session_recovery.supported ===
                        "supported"
                        ? true
                        : detail.session_policy.capabilities.session_recovery.supported ===
                            "unsupported"
                          ? false
                          : null,
                      detail.session_policy.capabilities.session_recovery.resume_method,
                    )}
                    {detail.session_policy.capabilities.session_recovery.observed_transport &&
                    detail.session_policy.capabilities.session_recovery.observed_transport !==
                      "unknown"
                      ? ` · 最近 ${transportLabel(
                          detail.session_policy.capabilities.session_recovery.observed_transport,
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
                <span className="text-muted-foreground">
                  → {timeLabel(detail.session.last_at)}
                </span>
              </div>
              <div className="text-muted-foreground">持续 {view.duration}</div>
            </div>
            <div className="max-w-full space-y-1 sm:max-w-[45%]">
              <div className="text-muted-foreground">最近结论</div>
              <div className="break-words" title={view.verdictFull ?? undefined}>
                {truncateText(view.verdictFull, 72) || "—"}
              </div>
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">
            轮次{" "}
            <span className="ml-1 font-normal text-muted-foreground">
              {formatChars(detail.turns_total)}
            </span>
          </CardTitle>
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
                  <TableHead className="w-10">
                    <span className="sr-only">选择对比</span>
                  </TableHead>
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
                      <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
                        {row.at}
                      </TableCell>
                      <TableCell className="font-mono text-xs">
                        <Button
                          variant="link"
                          size="sm"
                          className="h-auto p-0 font-mono text-xs"
                          disabled={turn.run_id == null}
                          aria-label={`查看轮次 ${row.runId}`}
                          onClick={(event) => {
                            event.stopPropagation();
                            selectTurn(turn.run_id);
                          }}
                        >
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
                        <div className="mt-1 text-[10px] text-muted-foreground">
                          动作 {row.sessionAction}
                        </div>
                      </TableCell>
                      <TableCell className="text-xs" title={turn.origin}>
                        <div className="truncate">{row.origin}</div>
                      </TableCell>
                      <TableCell>
                        <ContextTokenStats usage={turn.usage} compact />
                      </TableCell>
                      <TableCell className="text-right text-xs tabular-nums">
                        {row.tools}
                        {turn.repeated_tools?.length ? (
                          <div
                            className="text-[10px] font-normal text-muted-foreground"
                            title={`同轮同名工具多次调用（可能参数不同）：${repeatedToolsLabel(
                              turn.repeated_tools,
                            )}`}
                          >
                            同名多次
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell className="max-w-[18rem] text-xs">
                        <span
                          className="line-clamp-2 break-all"
                          title={turn.verdict ?? undefined}
                        >
                          {row.verdict}
                        </span>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          ) : (
            <Card>
              <CardContent>
                <EmptyState message={contextEmptyState("no-record").title} />
              </CardContent>
            </Card>
          )}
        </CardContent>
      </Card>

      <Sheet
        open={activeTurn?.run_id != null}
        onOpenChange={(open) => {
          if (!open) selectTurn(null);
        }}
      >
        <SheetContent
          side="right"
          className="flex w-full flex-col gap-0 p-0 sm:max-w-3xl"
          onKeyDown={(event) => {
            if (
              (event.target as HTMLElement).closest("input, textarea, select, [contenteditable=true]")
            ) {
              return;
            }
            if (event.key === "ArrowDown" || event.key === "ArrowUp") {
              event.preventDefault();
              stepTurn(event.key === "ArrowDown" ? 1 : -1);
            }
          }}
        >
          <SheetHeader className="shrink-0 border-b px-5 py-4 pr-12 text-left">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SheetTitle className="text-base">
                轮次详情{" "}
                <span className="ml-1 font-mono text-sm text-muted-foreground">
                  #{activeTurn?.run_id}
                </span>
              </SheetTitle>
              <div className="flex items-center gap-1">
                <span className="mr-2 text-xs tabular-nums text-muted-foreground">
                  {activeIndex + 1} / {turns.length}
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  aria-label="上一轮"
                  disabled={
                    activeIndex <= 0 ||
                    turns.slice(0, activeIndex).every((turn) => turn.run_id == null)
                  }
                  onClick={() => stepTurn(-1)}
                >
                  <ChevronUp />
                  上一轮
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  aria-label="下一轮"
                  disabled={
                    activeIndex < 0 ||
                    turns.slice(activeIndex + 1).every((turn) => turn.run_id == null)
                  }
                  onClick={() => stepTurn(1)}
                >
                  <ChevronDown />
                  下一轮
                </Button>
              </div>
            </div>
            <SheetDescription className="text-xs">
              {activeTurn ? timeLabel(activeTurn.at ?? activeTurn.started_at) : ""} · 最近一轮在前
            </SheetDescription>
          </SheetHeader>
          <div
            ref={detailRef}
            className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-5"
          >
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
    </>
  );
}

/** 无详情时 `AsyncContent` 的哨兵：让「接口成功但没有会话」也走带文案的空态。 */
const MISSING_SESSION = { __missingSession: true } as const;
type MissingSession = typeof MISSING_SESSION;

function isMissingSession(value: unknown): value is MissingSession {
  return value === MISSING_SESSION;
}

/** 404 改成业务文案（旧页行为），保留 request id 供 ErrorState 展示。 */
function missingSessionError(cause: unknown): Error {
  const error = new Error("没有这个会话") as Error & { requestId?: string };
  const requestId = asyncErrorRequestId(cause);
  if (requestId) error.requestId = requestId;
  return error;
}

function ContextSessionBody({
  agentId,
  sessionKey,
}: {
  agentId: string;
  sessionKey: string;
}) {
  const me = useQuery(adminMeQueryOptions);
  const canRead = canReadPrompts(
    me.data?.permissions,
    me.data?.role.name === "super_admin",
  );

  const session = useQuery({
    queryKey: qk.contextSession.detail(agentId, sessionKey),
    queryFn: () => getAdminContextSession(agentId, sessionKey),
    enabled: canRead,
  });

  const notFoundError =
    session.error != null && asyncErrorStatus(session.error) === 404
      ? missingSessionError(session.error)
      : session.error;
  const missingData =
    session.error == null &&
    session.data == null &&
    !session.isLoading &&
    !session.isFetching &&
    !session.isPending;
  const sessionSnapshot: {
    data: AdminContextSessionDetail | MissingSession | undefined;
    error: unknown;
    status?: string;
    isPending?: boolean;
    isLoading?: boolean;
    isFetching?: boolean;
    refetch: () => unknown;
  } = {
    data: missingData ? MISSING_SESSION : (session.data ?? undefined),
    error: notFoundError,
    status: session.status,
    isPending: session.isPending,
    isLoading: session.isLoading,
    isFetching: session.isFetching,
    refetch: session.refetch,
  };

  return (
    <div className="space-y-4" data-slot="context-session-page">
      <PageHeader title="上下文会话" actions={<BackToAgentDetail agentId={agentId} />} />

      <AsyncContent query={me} skeleton={<Skeleton className="h-40 w-full" />}>
        {() =>
          !canRead ? (
            <Card>
              <CardContent>
                <ForbiddenInline permission="agent:prompt:read" />
              </CardContent>
            </Card>
          ) : (
            <AsyncContent
              query={sessionSnapshot}
              skeleton={<Skeleton className="h-64 w-full" />}
              empty={{
                predicate: (value) => isMissingSession(value) || value == null,
                message: "没有这个会话",
              }}
            >
              {(value) =>
                isMissingSession(value) ? null : (
                  <ContextSessionView detail={value} />
                )
              }
            </AsyncContent>
          )
        }
      </AsyncContent>
    </div>
  );
}

export default function ContextSessionPage() {
  const params = useParams<{ agentId?: string; sessionKey?: string }>();
  const agentId = params.agentId ?? "";
  const sessionKey = params.sessionKey ?? "";

  if (!isIdentityId(agentId)) {
    return (
      <div className="space-y-4" data-slot="context-session-page">
        <PageHeader title="上下文会话" actions={<BackToAgents />} />
        <Card>
          <CardContent>
            <ErrorState inline message="Agent 编号无效。" />
          </CardContent>
        </Card>
      </div>
    );
  }

  return <ContextSessionBody agentId={agentId} sessionKey={sessionKey} />;
}
