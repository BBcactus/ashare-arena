import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
/**
 * 上下文管理 · 会话详情（item 243 S3）。
 *
 * 路由 `/admin/agents/:agentId/context/:sessionKey`，单轮深链 `?turn=<run_id>`。
 * 信息架构见 `docs/design/agent-context-management.md` §6.3 / §6.4：
 *
 * - 顶部是**会话头**（完整 session id、端口、时长、static 段变更次数、最近 verdict）；
 * - 中间是**轮次表**，点一行把这一轮展开在下面，`↑`/`↓` 直接换轮；
 * - 单轮按「agent 实际看到什么」排：实际发送 → 未发送备选 → 静态段 → 工具时间线 →
 *   消息 → 原始事件。
 *
 * 大字段（prompt 正文、tool_result）**默认不拉**：`include=content` 只在用户点开时
 * 才发，一份 prompt 可能几十 KB，进页面就拉会把接口拖垮。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useParams, useSearchParams } from "react-router-dom";
import { ChevronDown, ChevronUp, GitCompare, Inbox, ShieldAlert, Wrench } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Markdown } from "@/components/ui/markdown";
import { Separator } from "@/components/ui/separator";
import {
  Sheet,
  SheetContent,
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
  AdminApiError,
  adminMeQueryOptions,
  getAdminContextSession,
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
  buildPromptBlocks,
  canReadPrompts,
  formatChars,
  formatSectionShare,
  type PromptBlock,
} from "@/lib/prompt-audit";
import {
  STATIC_SECTION_KEYS,
  contextEmptyState,
  contextSessionRow,
  contextTurnRow,
  countStaticHashRebuilds,
  eventKindLabel,
  formatContextSectionSpan,
  formatDurationMs,
  isUngroupedSession,
  pickAdjacentTurnPair,
  staticSections,
  toPromptSections,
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
    <section className="space-y-2">
      <div className="flex items-baseline gap-2">
        <h3 className="text-sm font-medium">{title}</h3>
        {meta ? <span className="text-xs text-muted-foreground">{meta}</span> : null}
      </div>
      {children}
    </section>
  );
}

/** 分段表：段 / 来源 / 字数 / 占比。静态段与动态段都走这里。 */
function SectionTable({
  sections,
  totalChars,
}: {
  sections: AdminContextSection[];
  totalChars: number;
}) {
  if (!sections.length) {
    return <p className="text-xs text-muted-foreground">没有上报分段。</p>;
  }
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>段</TableHead>
          <TableHead>类型</TableHead>
          <TableHead>来源</TableHead>
          <TableHead className="text-right tabular-nums">字数</TableHead>
          <TableHead className="text-right tabular-nums">占比</TableHead>
          <TableHead className="text-right tabular-nums">区间</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {sections.map((section) => (
          <TableRow key={`${section.key}-${section.start ?? "x"}`}>
            <TableCell className="text-xs">{section.title || section.key}</TableCell>
            <TableCell>
              <Badge
                variant={section.segment === "static" ? "default" : "outline"}
                className="font-normal"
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
              {formatSectionShare(section.chars, totalChars)}
            </TableCell>
            <TableCell className="text-right tabular-nums font-mono text-xs text-muted-foreground">
              {formatContextSectionSpan(section)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

/** 折叠前每组最多展示的段数；按各自组内计，不跨组。 */
const BLOCK_LIMIT = 5;

/** 一组正文块：逐块渲染 + 「展开其余 N 段」折叠（折叠状态按组独立）。 */
function PromptBlockList({ blocks }: { blocks: PromptBlock[] }) {
  const [showAll, setShowAll] = useState(false);
  const visible = showAll ? blocks : blocks.slice(0, BLOCK_LIMIT);
  const hidden = blocks.length - visible.length;

  return (
    <div className="space-y-2">
      {visible.map((block) => (
        <div key={block.key} className="rounded-md border-l-2 border-transparent px-3 py-2">
          {block.title && block.title !== "（无归属）" ? (
            <div className="mb-1 text-xs text-muted-foreground">
              <span className="font-medium text-foreground">{block.title}</span>{" "}
              {labelOf(PROMPT_SECTION_SOURCE_LABEL, block.source)}
            </div>
          ) : null}
          <Markdown className="text-xs">{block.text}</Markdown>
        </div>
      ))}
      {hidden > 0 ? (
        <Button size="sm" variant="outline" onClick={() => setShowAll(true)}>
          <ChevronDown />
          展开其余 {hidden} 段
        </Button>
      ) : blocks.length > BLOCK_LIMIT ? (
        <Button size="sm" variant="ghost" onClick={() => setShowAll(false)}>
          <ChevronUp />
          收起
        </Button>
      ) : null}
    </div>
  );
}

/**
 * 带标题的正文组：静态段（system_prompt）与动态段（用户 prompt）各一组，
 * 一眼看清哪些是系统注入、哪些是本轮动态内容。
 */
function PromptBlockGroup({
  title,
  tone,
  blocks,
}: {
  title: string;
  tone: "default" | "outline";
  blocks: PromptBlock[];
}) {
  return (
    <div className="space-y-2 rounded-md border bg-muted/40 p-3">
      <Badge variant={tone} className="text-xs font-normal">
        {title}
      </Badge>
      <PromptBlockList blocks={blocks} />
    </div>
  );
}

/** 一条 prompt 的正文；没拉正文时只给一个「加载正文」按钮。 */
function PromptBody({
  prompt,
  withContent,
  onLoad,
}: {
  prompt: AdminContextPrompt;
  withContent: boolean;
  onLoad: () => void;
}) {
  const { blocks, sectioned } = useMemo(
    () => buildPromptBlocks(prompt.content ?? "", toPromptSections(prompt.sections ?? [])),
    [prompt]
  );

  if (!withContent) {
    return (
      <div className="flex items-center gap-2">
        <span className="text-xs text-muted-foreground">
          正文 {formatChars(prompt.content_chars)} 字未加载
        </span>
        <Button size="sm" variant="outline" onClick={onLoad}>
          加载正文
        </Button>
      </div>
    );
  }

  if (!prompt.content) {
    return <p className="text-xs text-muted-foreground">正文为空。</p>;
  }

  // 静态段 = system_prompt；其余（动态段 + 无归属 gap）归到用户 prompt。
  // 退化分块（sectioned=false）没有静态/动态信息，保持平铺，别硬分。
  const staticBlocks = blocks.filter((block) => block.segment === "static");
  const dynamicBlocks = blocks.filter((block) => block.segment !== "static");
  const grouped = sectioned && (staticBlocks.length > 0 || dynamicBlocks.length > 0);

  return (
    <div className="space-y-2">
      {!sectioned ? (
        <Badge variant="outline" className="font-normal">
          分段区间不可用
        </Badge>
      ) : null}
      {prompt.content_truncated ? (
        <Badge variant="destructive" className="font-normal">
          正文已截断
        </Badge>
      ) : null}
      {grouped ? (
        <>
          {staticBlocks.length ? (
            <PromptBlockGroup
              title="System prompt · 静态段"
              tone="default"
              blocks={staticBlocks}
            />
          ) : null}
          {dynamicBlocks.length ? (
            <PromptBlockGroup
              title="用户 prompt · 动态段"
              tone="outline"
              blocks={dynamicBlocks}
            />
          ) : null}
        </>
      ) : (
        <PromptBlockList blocks={blocks} />
      )}
    </div>
  );
}

function SentPromptCard({
  prompt,
  withContent,
  onLoad,
}: {
  prompt: AdminContextPrompt;
  withContent: boolean;
  onLoad: () => void;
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
        <SectionTable sections={prompt.sections ?? []} totalChars={prompt.content_chars} />
        <PromptBody prompt={prompt} withContent={withContent} onLoad={onLoad} />
      </CardContent>
    </Card>
  );
}

/** 工具结果正文：默认只显示「状态 · 字数」；点开才显示预览，再点才拉全文。 */
function ToolResultBody({
  runId,
  pair,
  withContent,
  onLoad,
}: {
  runId: number;
  pair: AdminContextToolPair;
  withContent: boolean;
  onLoad: () => void;
}) {
  const [open, setOpen] = useState(false);
  const full = useQuery({
    queryKey: ["admin", "run", runId, "events", "tool_result", pair.call_id],
    queryFn: () =>
      listAdminRunEvents(runId, { kind: "tool_result", include: "content", limit: 20 }),
    enabled: open && withContent && Boolean(pair.result?.truncated),
  });

  if (!pair.result) {
    return <span className="text-xs text-muted-foreground">无结果事件</span>;
  }
  if (pair.result.unreported) {
    return <span className="text-xs text-muted-foreground">结果未上报</span>;
  }

  const content =
    pair.result.content ||
    full.data?.items.find((event) => event.call_id === pair.call_id)?.content ||
    "";

  return (
    <div className="space-y-1">
      <div className="flex items-center gap-2">
        <span className="text-xs text-muted-foreground">
          {toolResultLabel(pair.result)}
        </span>
        <Button size="sm" variant="ghost" onClick={() => setOpen((value) => !value)}>
          {open ? <ChevronUp /> : <ChevronDown />}
          {open ? "收起结果" : "展开结果"}
        </Button>
      </div>
      {open ? (
        content ? (
          <pre className="max-h-64 overflow-auto rounded-md border p-2 font-mono text-xs whitespace-pre-wrap">
            {content}
          </pre>
        ) : pair.result.truncated ? (
          <Button size="sm" variant="outline" onClick={onLoad} disabled={full.isFetching}>
            加载全文（{formatChars(pair.result.chars)} 字）
          </Button>
        ) : (
          <span className="text-xs text-muted-foreground">结果为空。</span>
        )
      ) : null}
    </div>
  );
}

function ToolTimeline({
  runId,
  tools,
  withContent,
  onLoad,
}: {
  runId: number;
  tools: AdminContextRunContext["tools"];
  withContent: boolean;
  onLoad: () => void;
}) {
  if (!tools.items.length) {
    return <p className="text-xs text-muted-foreground">这一轮没有工具调用。</p>;
  }
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>工具</TableHead>
            <TableHead>状态</TableHead>
            <TableHead className="text-right tabular-nums">耗时</TableHead>
            <TableHead>结果</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {tools.items.map((pair) => (
            <TableRow key={pair.call_id}>
              <TableCell className="text-xs">
                <div className="flex items-center gap-1 font-mono">
                  <Wrench className="h-3 w-3 text-muted-foreground" />
                  {pair.name || pair.title || pair.call_id}
                </div>
                {pair.input_truncated ? (
                  <div className="text-muted-foreground">入参已截断</div>
                ) : null}
              </TableCell>
              <TableCell className="text-xs">
                {pair.status || "—"}
                {pair.events > 1 ? ` · ${pair.events} 事件` : ""}
              </TableCell>
              <TableCell className="text-right text-xs tabular-nums">
                {formatDurationMs(pair.duration_ms)}
              </TableCell>
              <TableCell className="text-xs">
                <ToolResultBody
                  runId={runId}
                  pair={pair}
                  withContent={withContent}
                  onLoad={onLoad}
                />
              </TableCell>
            </TableRow>
          ))}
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
          <p className="text-xs text-destructive">{events.error.message}</p>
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
  const [withContent, setWithContent] = useState(false);
  const [showAlternates, setShowAlternates] = useState(false);
  const context = useQuery({
    queryKey: ["admin", "run", runId, "context", withContent ? "content" : "summary"],
    queryFn: () =>
      getAdminRunContext(runId, {
        include: withContent ? "content" : undefined,
        tool_page: 1,
        tool_page_size: 50,
      }),
    // 拉正文是一次显式动作，切回来时保留上一份摘要，不闪骨架屏。
    placeholderData: (previous) => previous,
  });

  const loadContent = () => setWithContent(true);
  const view = contextTurnRow(turn, timeLabel);

  if (context.isLoading && !context.data) return <Skeleton className="h-64 w-full" />;
  if (context.isError) {
    return <ErrorState message={context.error.message} onRetry={() => void context.refetch()} />;
  }
  const data = context.data;
  if (!data) return null;

  const sent = data.sent;
  const alternates = data.alternates;
  const staticFrom = sent[0] ?? alternates[0] ?? null;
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
          {view.state} · {view.tokens} token · 工具 {view.tools}
        </span>
        {turn.load_failed ? (
          <Badge variant="destructive" className="font-normal">
            加载失败
          </Badge>
        ) : null}
      </div>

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
                withContent={withContent}
                onLoad={loadContent}
              />
            ))}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">
            这一轮没有发送 prompt（老数据或上报失败）。
          </p>
        )}
      </SectionBlock>

      <SectionBlock
        title="② 未发送的备选"
        meta={alternates.length ? `${alternates.length} 条` : "无"}
      >
        {alternates.length ? (
          <div className="space-y-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => setShowAlternates((value) => !value)}
            >
              {showAlternates ? <ChevronUp /> : <ChevronDown />}
              {showAlternates ? "收起备选" : `展开 ${alternates.length} 条未发送`}
            </Button>
            {showAlternates
              ? alternates.map((prompt, index) => (
                  <Card key={prompt.id ?? `alt-${index}`} className="border-dashed">
                    <CardContent className="space-y-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <Badge variant="outline" className="font-normal">
                          未发送
                        </Badge>
                        <Badge variant="secondary" className="font-normal">
                          {labelOf(PROMPT_VARIANT_LABEL, prompt.variant) || prompt.variant}
                        </Badge>
                        <span className="text-xs text-muted-foreground">
                          {formatChars(prompt.content_chars)} 字 ·{" "}
                          {prompt.sections?.length ?? 0} 段
                        </span>
                      </div>
                      <p className="text-xs text-muted-foreground">
                        生成了但没有发送：本轮选中了另一条变体。
                      </p>
                    </CardContent>
                  </Card>
                ))
              : null}
          </div>
        ) : (
          <p className="text-xs text-muted-foreground">没有未发送的备选。</p>
        )}
      </SectionBlock>

      <SectionBlock
        title="③ 静态 system_prompt"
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

      <SectionBlock title="④ 工具时间线" meta={toolsMeta(data)}>
        <ToolTimeline
          runId={runId}
          tools={data.tools}
          withContent={withContent}
          onLoad={loadContent}
        />
      </SectionBlock>

      <SectionBlock
        title="⑤ 消息"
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
                <p className="text-sm whitespace-pre-wrap">{message.content || "—"}</p>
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
  const agentId = Number(params.agentId);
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
      canRead && Number.isFinite(agentId) && !isUngroupedSession(sessionKey),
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

  /** 键盘换轮：跳过没有 run_id 的老数据行，到边界停住。 */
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
    detailRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    detailRef.current?.focus({ preventScroll: true });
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
  if (isUngroupedSession(sessionKey)) {
    return (
      <div className="space-y-4">
        <PageHeader title="上下文会话" back={{ to: "/admin/agents" }} />
        <EmptyCard state={contextEmptyState("ungrouped-retired")} />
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
          message={status === 404 ? "没有这个会话" : session.error.message}
          onRetry={() => void session.refetch()}
        />
      </div>
    );
  }
  const detail = session.data;
  if (!detail) return null;

  const view = contextSessionRow(detail.session, timeLabel);
  const staticRebuilds = countStaticHashRebuilds(turns);

  return (
    <div className="space-y-4">
      <PageHeader title="上下文会话" back={{ to: `/admin/agents/${agentId}?tab=context` }} />

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle className="font-mono text-sm break-all">
              {view.copyValue ?? view.sessionKey}
            </CardTitle>
            {view.copyValue ? (
              <CopyButton value={view.copyValue} label="复制会话 id" variant="ghost" />
            ) : null}
            <span
              className={cn(
                "text-xs",
                view.environmentMuted ? "text-muted-foreground" : "text-foreground"
              )}
            >
              {view.environment}
            </span>
          </div>
        </CardHeader>
        <CardContent className="grid grid-cols-2 gap-3 text-sm md:grid-cols-4">
          <div>
            <div className="text-xs text-muted-foreground">首末</div>
            <div>{view.range}</div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">时长</div>
            <div>{view.duration}</div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">轮数</div>
            <div>
              {view.turns}
              {detail.turns_total !== turns.length
                ? `（显示 ${turns.length}）`
                : ""}
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">注入</div>
            <div>
              {view.injection}
              {detail.session.unused_full > 0
                ? ` · ${detail.session.unused_full} 条未发送`
                : ""}
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">static 段变更</div>
            <div>{staticRebuilds} 次</div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">最近 verdict</div>
            <div title={view.verdictFull ?? undefined}>
              {truncateText(view.verdictFull, 48) || "—"}
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">token</div>
            <div>
              {view.tokenTotal} <span className="text-muted-foreground">{view.tokenDelta}</span>
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">listener</div>
            <div className="font-mono text-xs">{view.listenerVersion}</div>
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">轮次（最近一轮在前）</CardTitle>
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
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-8" />
                  <TableHead>时间</TableHead>
                  <TableHead>run</TableHead>
                  <TableHead>变体</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead className="text-right tabular-nums">token</TableHead>
                  <TableHead className="text-right tabular-nums">工具</TableHead>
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
                      <TableCell className="text-xs text-muted-foreground">{row.at}</TableCell>
                      <TableCell className="font-mono text-xs">{row.runId}</TableCell>
                      <TableCell>
                        {row.variant ? (
                          <Badge
                            variant={VARIANT_BADGE_VARIANT[row.variant.tone] ?? "outline"}
                            className="font-normal"
                            title={row.variant.hint}
                          >
                            {row.variant.label}
                          </Badge>
                        ) : (
                          <span className="text-xs text-muted-foreground">未发送</span>
                        )}
                      </TableCell>
                      <TableCell className="text-xs" title={turn.origin}>
                        {row.origin}
                      </TableCell>
                      <TableCell className="text-right text-xs tabular-nums">
                        {row.tokens}
                      </TableCell>
                      <TableCell className="text-right text-xs tabular-nums">
                        {row.tools}
                      </TableCell>
                      <TableCell className="max-w-[18rem] text-xs">
                        <span title={turn.verdict ?? undefined}>{row.verdict}</span>
                        {row.unusedFull > 0 ? (
                          <div className="text-muted-foreground">
                            {row.unusedFull} 条未发送
                          </div>
                        ) : null}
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

      <div
        ref={detailRef}
        tabIndex={-1}
        className="outline-none"
        onKeyDown={(event) => {
          if (event.key === "ArrowDown") {
            event.preventDefault();
            stepTurn(1);
          } else if (event.key === "ArrowUp") {
            event.preventDefault();
            stepTurn(-1);
          }
        }}
      >
        {activeTurn && activeTurn.run_id != null ? (
          <Card>
            <CardHeader>
              <div className="flex items-center justify-between gap-2">
                <CardTitle className="text-sm">第 {activeIndex + 1} 轮详情</CardTitle>
                <div className="flex items-center gap-1">
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label="上一轮"
                    disabled={turns.slice(0, activeIndex).every((turn) => turn.run_id == null)}
                    onClick={() => stepTurn(-1)}
                  >
                    <ChevronUp />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label="下一轮"
                    disabled={turns
                      .slice(activeIndex + 1)
                      .every((turn) => turn.run_id == null)}
                    onClick={() => stepTurn(1)}
                  >
                    <ChevronDown />
                  </Button>
                </div>
              </div>
            </CardHeader>
            <CardContent>
              <TurnDetail runId={activeTurn.run_id} turn={activeTurn} />
            </CardContent>
          </Card>
        ) : (
          <EmptyCard state={{ title: "选一轮看详情", hint: "点上面任意一行，或用 ↑ ↓ 换轮。" }} />
        )}
      </div>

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
