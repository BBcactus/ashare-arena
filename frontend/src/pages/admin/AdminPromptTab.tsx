import type { AgentId } from "@/lib/identity-ids";
import { EmptyState, ErrorState, UpdatingNotice } from "@/components/market/data-state";
import { adminErrorMessage } from "@/lib/admin-errors";
/**
 * Agent 详情 · Prompt 审计 tab（item 222）。
 *
 * 只读：轮次列表（不含正文）→ 详情（正文 + 分段）→ 两轮 diff。契约来源
 * `docs/prompt-management.md` §8（列表列 / 会话事实）、§9（读侧 API）、§10（分段与三态）。
 * 后端 item 221 未合入时按文档字段渲染，缺字段降级成「—」，不白屏。
 */
import { useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronUp, GitCompare, Inbox, ShieldAlert } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Markdown } from "@/components/ui/markdown";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
import { ScrollArea } from "@/components/ui/scroll-area";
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
  getAdminPrompt,
  getAdminPromptDiff,
  listAdminAgentPrompts,
  type AdminPromptDetail,
  type AdminPromptDiff,
  type AdminPromptRun,
  type AdminPromptSection,
} from "@/lib/admin-api";
import {
  PROMPT_DIFF_STATUS_LABEL,
  PROMPT_SECTION_SOURCE_LABEL,
  PROMPT_VARIANT_LABEL,
  PROMPT_TRANSPORT_LABEL,
  ACCESS_LEVEL_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import {
  buildPromptBlocks,
  canReadPrompts,
  diffLineKind,
  formatChars,
  formatSectionShare,
  formatSectionSpan,
  pickAdjacentPromptPair,
  promptEmptyState,
  promptReuseLabel,
  promptSectionBlockKey,
  promptSessionPrefix,
  promptSystemChannelBadge,
  promptTransportLabel,
  promptVariantBadge,
  summarizePromptDiff,
  type AdminPromptListParams,
  type PromptEmptyState,
  type PromptVariantTone,
} from "@/lib/prompt-audit";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

/** 首屏渲染的分块数：一个 section 一块，几十 KB 正文也不会铺成上万节点。 */
const BLOCK_LIMIT = 5;
/** diff 首屏行数；超长 diff 折叠，避免一次渲染几万行。 */
const DIFF_LINE_LIMIT = 400;

const VARIANT_VARIANT: Record<
  PromptVariantTone,
  "default" | "secondary" | "outline" | "destructive"
> = {
  full: "secondary",
  resume: "default",
  rotated: "outline",
  fallback: "destructive",
};

// 后端按**整串**匹配 `run_prompt.origin`（`SqlPromptReader.list_for_agent` 用 `==`），
// 不是前缀：`rule:limit_up` 不会被 `rule` 命中。所以这里给的是候选值（datalist），
// 用户想按 `rule:limit_up` 这种带后缀的来源筛，直接改输入框，不会静默筛成空。
const ORIGIN_OPTIONS = [
  { value: "rule", label: "规则" },
  { value: "human:room", label: "owner 指令（会话）" },
  { value: "scheduler", label: "调度" },
  { value: "system", label: "系统" },
];

const VARIANT_OPTIONS = [
  { value: "", label: "全部变体" },
  { value: "full", label: "全量" },
  { value: "resume", label: "续用" },
];

interface PromptFilters {
  origin: string;
  variant: string;
  from: string;
  to: string;
}

const EMPTY_FILTERS: PromptFilters = { origin: "", variant: "", from: "", to: "" };

/** `datetime-local` 给的是本地墙上时间，转成后端要的 UTC ISO。 */
function toIso(value: string): string | undefined {
  return value ? new Date(value).toISOString() : undefined;
}

function hasAnyFilter(filters: PromptFilters): boolean {
  return Boolean(filters.origin || filters.variant || filters.from || filters.to);
}

function EmptyCard({
  state,
  icon: _icon = Inbox,
}: {
  state: PromptEmptyState;
  icon?: typeof Inbox;
}) {
  return (
    <Card>
      <CardContent><EmptyState message={state.title} /></CardContent>
    </Card>
  );
}

function VariantBadge({ row }: { row: AdminPromptRun }) {
  const badge = promptVariantBadge(row);
  return (
    <Badge
      variant={VARIANT_VARIANT[badge.tone]}
      className="font-normal"
      title={`variant=${row.variant}${row.fallback ? " · fallback" : ""}`}
    >
      {badge.label}
    </Badge>
  );
}

/**
 * 静态段走的通道（item 227）。`system_channel` 为空 = 老 listener 没上报，整块不渲染——
 * 画成 `inline` 会让人以为分层没生效。
 */
function SystemChannelBadge({ row }: { row: AdminPromptRun }) {
  const badge = promptSystemChannelBadge(row);
  if (!badge) return null;
  return (
    <Badge
      variant={badge.tone === "inline" ? "secondary" : "default"}
      className="font-normal"
      title={badge.hint}
    >
      {badge.label}
    </Badge>
  );
}

function Meta({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="space-y-0.5">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-sm break-words">{children}</div>
    </div>
  );
}

export function PromptTab({ agentId }: { agentId: AgentId }) {
  const me = useQuery(adminMeQueryOptions);
  const canRead = canReadPrompts(
    me.data?.permissions,
    me.data?.role.name === "super_admin"
  );

  const [filters, setFilters] = useState<PromptFilters>(EMPTY_FILTERS);
  const [page, setPage] = useState(1);
  const [detailId, setDetailId] = useState<number | null>(null);
  const [selected, setSelected] = useState<number[]>([]);
  const [diffOpen, setDiffOpen] = useState(false);

  const params: AdminPromptListParams = {
    page,
    page_size: 20,
    origin: filters.origin || undefined,
    variant: filters.variant || undefined,
    from: toIso(filters.from),
    to: toIso(filters.to),
  };

  const list = useQuery({
    queryKey: ["admin", "agent", agentId, "prompts", params],
    queryFn: () => listAdminAgentPrompts(agentId, params),
    enabled: canRead,
    // 翻页/改过滤时保留上一页，避免整块闪成骨架屏。
    placeholderData: (previous) => previous,
  });

  const items = list.data?.items ?? [];
  const adjacentPair = pickAdjacentPromptPair(items);
  const diffPair =
    selected.length === 2
      ? {
          left: Math.min(selected[0], selected[1]),
          right: Math.max(selected[0], selected[1]),
        }
      : selected.length === 0
        ? adjacentPair
        : null;

  const toggleSelected = (id: number) => {
    setSelected((previous) => {
      if (previous.includes(id)) return previous.filter((value) => value !== id);
      // 最多两轮：满了就丢最早选的那条，不做「请先取消」的弹窗。
      return previous.length >= 2 ? [previous[1], id] : [...previous, id];
    });
  };

  if (me.isLoading) return <Skeleton className="h-40 w-full" />;
  if (!canRead) {
    return <EmptyCard state={promptEmptyState("permission")} icon={ShieldAlert} />;
  }

  if (list.isError) {
    const status = list.error instanceof AdminApiError ? list.error.status : 0;
    if (status === 403) {
      return <EmptyCard state={promptEmptyState("permission")} icon={ShieldAlert} />;
    }
    if (!list.data) {
      return (
        <ErrorState
          message={adminErrorMessage(list.error)}
          onRetry={() => void list.refetch()}
        />
      );
    }
  }
  if (list.isLoading) return <Skeleton className="h-40 w-full" />;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor="prompt-origin" className="text-xs">
            来源
          </Label>
          <Input
            id="prompt-origin"
            list="prompt-origin-options"
            className="h-8 w-[12rem]"
            placeholder="全部来源"
            value={filters.origin}
            onChange={(event) => {
              setFilters((previous) => ({ ...previous, origin: event.target.value }));
              setPage(1);
            }}
          />
          <datalist id="prompt-origin-options">
            {ORIGIN_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </datalist>
        </div>
        <div className="flex items-center gap-1">
          {VARIANT_OPTIONS.map((option) => (
            <Button
              key={option.value || "all"}
              size="sm"
              variant={filters.variant === option.value ? "default" : "outline"}
              onClick={() => {
                setFilters((previous) => ({ ...previous, variant: option.value }));
                setPage(1);
              }}
            >
              {option.label}
            </Button>
          ))}
        </div>
        <div className="flex items-end gap-1">
          <div className="space-y-1">
            <Label htmlFor="prompt-from" className="text-xs">
              从
            </Label>
            <Input
              id="prompt-from"
              type="datetime-local"
              className="h-8 w-[11rem]"
              value={filters.from}
              onChange={(event) => {
                setFilters((previous) => ({ ...previous, from: event.target.value }));
                setPage(1);
              }}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="prompt-to" className="text-xs">
              到
            </Label>
            <Input
              id="prompt-to"
              type="datetime-local"
              className="h-8 w-[11rem]"
              value={filters.to}
              onChange={(event) => {
                setFilters((previous) => ({ ...previous, to: event.target.value }));
                setPage(1);
              }}
            />
          </div>
        </div>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            setFilters(EMPTY_FILTERS);
            setPage(1);
          }}
        >
          清除筛选
        </Button>
        <div className="ml-auto flex items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            disabled={!diffPair}
            onClick={() => setDiffOpen(true)}
          >
            <GitCompare />
            {selected.length === 2
              ? "对比所选两轮"
              : selected.length === 1
                ? "再选一轮"
                : "对比相邻两轮"}
          </Button>
          {selected.length > 0 ? (
            <Button size="sm" variant="ghost" onClick={() => setSelected([])}>
              清空选择
            </Button>
          ) : null}
        </div>
      </div>

      {list.error ? (
        <ErrorState
          inline
          message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(list.error)}`}
          onRetry={() => void list.refetch()}
        />
      ) : list.isFetching && list.data ? (
        <UpdatingNotice />
      ) : null}

      {!items.length ? (
        <EmptyCard
          state={
            hasAnyFilter(filters)
              ? promptEmptyState("filtered")
              : list.data?.listener?.can_report_prompts === false
                ? promptEmptyState("old-listener", list.data.listener.version)
                : promptEmptyState("no-record")
          }
        />
      ) : (
        <>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-8" />
                <TableHead>时间</TableHead>
                <TableHead>变体</TableHead>
                <TableHead>会话</TableHead>
                <TableHead>来源</TableHead>
                <TableHead className="text-right tabular-nums">字数</TableHead>
                <TableHead>组装</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((row) => {
                const checked = selected.includes(row.id);
                return (
                  <TableRow
                    key={row.id}
                    className="cursor-pointer"
                    data-state={checked ? "selected" : undefined}
                    onClick={() => setDetailId(row.id)}
                  >
                    <TableCell>
                      <Button
                        size="icon"
                        variant={checked ? "default" : "outline"}
                        className="h-6 w-6"
                        aria-label={checked ? `取消选择第 ${row.id} 轮` : `选择第 ${row.id} 轮`}
                        onClick={(event) => {
                          event.stopPropagation();
                          toggleSelected(row.id);
                        }}
                      >
                        <span className="text-[10px]">{checked ? "✓" : ""}</span>
                      </Button>
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      <div>{formatBeijingTime(row.ingested_at, { date: true })}</div>
                      {row.run_id != null ? (
                        <div className="text-xs">run #{row.run_id}</div>
                      ) : null}
                    </TableCell>
                    <TableCell>
                      <div className="flex flex-wrap items-center gap-1">
                        <VariantBadge row={row} />
                        <SystemChannelBadge row={row} />
                      </div>
                    </TableCell>
                    <TableCell>
                      <div className="font-mono text-xs">
                        {promptSessionPrefix(row.session?.prefix)}
                      </div>
                      <div className="text-xs text-muted-foreground">
                        {row.session?.turns ?? 0} 轮
                      </div>
                    </TableCell>
                    <TableCell>
                      <div title={row.origin}>{formatOrigin(row.origin)}</div>
                      <Badge
                        variant={row.access === "full" ? "default" : "secondary"}
                        className="font-normal"
                        title={row.access}
                      >
                        {labelOf(ACCESS_LEVEL_LABEL, row.access)}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {formatChars(row.content_chars)}
                      {row.truncated ? (
                        <div className="text-xs text-amber-600">已截断</div>
                      ) : null}
                    </TableCell>
                    <TableCell>
                      <div className="text-xs">
                        {row.section_count} 段 ·{" "}
                        {labelOf(PROMPT_TRANSPORT_LABEL, row.transport)}
                      </div>
                      <div className="text-xs text-muted-foreground">
                        {row.listener_version || "—"}
                      </div>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
          <Pagination
            pagination={list.data?.pagination}
            onChange={(next) => {
              setPage(next);
              setSelected([]);
            }}
          />
        </>
      )}

      <Sheet open={detailId != null} onOpenChange={(open) => !open && setDetailId(null)}>
        <SheetContent side="right" className="w-full sm:max-w-4xl">
          <SheetHeader>
            <SheetTitle>Prompt 详情</SheetTitle>
          </SheetHeader>
          <PromptDetailPane agentId={agentId} promptId={detailId} />
        </SheetContent>
      </Sheet>

      <Sheet open={diffOpen} onOpenChange={setDiffOpen}>
        <SheetContent side="right" className="w-full sm:max-w-4xl">
          <SheetHeader>
            <SheetTitle>两轮 diff</SheetTitle>
          </SheetHeader>
          {diffPair ? (
            <PromptDiffPane left={diffPair.left} right={diffPair.right} />
          ) : null}
        </SheetContent>
      </Sheet>
    </div>
  );
}

function PromptDetailPane({
  agentId,
  promptId,
}: {
  agentId: AgentId;
  promptId: number | null;
}) {
  const detail = useQuery({
    queryKey: ["admin", "agent", agentId, "prompt", promptId],
    queryFn: () => getAdminPrompt(promptId as number),
    enabled: promptId != null,
  });

  if (detail.isLoading) return <Skeleton className="mt-4 h-64 w-full" />;
  if (detail.isError) {
    return (
      <div className="mt-4">
        <ErrorState message={adminErrorMessage(detail.error)} onRetry={() => void detail.refetch()} />
      </div>
    );
  }
  if (!detail.data) return null;
  return <PromptDetailBody key={detail.data.id} detail={detail.data} />;
}

function PromptDetailBody({ detail }: { detail: AdminPromptDetail }) {
  const [highlight, setHighlight] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);

  const { blocks, sectioned } = useMemo(
    () => buildPromptBlocks(detail.content ?? "", detail.sections ?? []),
    [detail]
  );
  const visibleBlocks = showAll ? blocks : blocks.slice(0, BLOCK_LIMIT);
  const hiddenCount = blocks.length - visibleBlocks.length;

  return (
    <ScrollArea className="mt-4 h-[calc(100vh-8rem)] pr-3">
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <VariantBadge row={detail} />
          <SystemChannelBadge row={detail} />
          <Badge variant="outline" className="font-normal">
            {formatChars(detail.content_chars)} 字
          </Badge>
          {detail.sections_reported && sectioned ? null : (
            <Badge variant="outline" className="font-normal">
              {detail.sections_reported ? "分段区间不可用" : "无分段"}
            </Badge>
          )}
          {detail.truncated ? (
            <Badge variant="destructive" className="font-normal">
              正文已截断
            </Badge>
          ) : null}
          <CopyButton value={detail.content ?? ""} label="复制全文" className="ml-auto" />
        </div>

        <div className="grid grid-cols-2 gap-3">
          <Meta label="时间">{formatBeijingTime(detail.ingested_at, { date: true })}</Meta>
          <Meta label="会话">
            <span className="font-mono text-xs">{detail.session_id || "—"}</span>
          </Meta>
          <Meta label="复用">
            {detail.session ? promptReuseLabel(detail.session) : "—"}
          </Meta>
          <Meta label="轮换">
            {detail.session?.rotated
              ? detail.session.rotate_reason || "已轮换"
              : "否"}
          </Meta>
          <Meta label="端口">{promptTransportLabel(detail)}</Meta>
          <Meta label="system 段">
            {detail.system_channel == null
              ? "—"
              : `${promptSystemChannelBadge(detail)?.label ?? detail.system_channel} · ${formatChars(detail.system_chars)} 字`}
          </Meta>
          <Meta label="来源">
            {formatOrigin(detail.origin)} ·{" "}
            {labelOf(ACCESS_LEVEL_LABEL, detail.access)}
          </Meta>
          <Meta label="session 前缀">
            {promptSessionPrefix(detail.session?.prefix)}
          </Meta>
          <Meta label="上下文">
            {detail.session?.turns ?? 0} 轮 ·{" "}
            {formatChars(detail.session?.total_tokens)} 词
            {detail.session?.workdir_changed ? " · 工作目录变过" : ""}
          </Meta>
        </div>

        {sectioned && (detail.sections?.length ?? 0) > 0 ? (
          <>
            <Separator />
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>段</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead className="text-right tabular-nums">字数</TableHead>
                  <TableHead className="text-right tabular-nums">占比</TableHead>
                  <TableHead className="text-right tabular-nums">区间</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {(detail.sections ?? []).map((section: AdminPromptSection) => {
                  const chars = Math.max(0, section.end - section.start);
                  const blockKey = promptSectionBlockKey(section);
                  return (
                    <TableRow
                      key={blockKey}
                      className="cursor-pointer"
                      data-state={highlight === blockKey ? "selected" : undefined}
                      onClick={() => setHighlight(blockKey)}
                    >
                      <TableCell>
                        <Markdown>{section.title || section.key}</Markdown>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {labelOf(PROMPT_SECTION_SOURCE_LABEL, section.source) || "—"}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatChars(chars)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {formatSectionShare(chars, detail.content_chars)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums font-mono text-xs text-muted-foreground">
                        {formatSectionSpan(section)}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </>
        ) : null}

        <Separator />

        {blocks.length === 0 ? (
          <p className="text-sm text-muted-foreground">正文为空。</p>
        ) : (
          <div className="space-y-2">
            {visibleBlocks.map((block) => (
              <div
                key={block.key}
                className={cn(
                  "rounded-md border-l-2 px-3 py-2",
                  highlight === block.key
                    ? "border-amber-500 bg-amber-50 dark:bg-amber-950/30"
                    : "border-transparent"
                )}
              >
                {block.title && block.title !== "（无归属）" ? (
                  <div className="mb-2 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                    {block.text.trimStart().split("\n", 1)[0].trimEnd() !== block.title.trim() ? (
                      <Markdown className="text-xs font-medium text-foreground">
                        {block.title}
                      </Markdown>
                    ) : null}
                    <span>{labelOf(PROMPT_SECTION_SOURCE_LABEL, block.source)}</span>
                  </div>
                ) : null}
                <Markdown className="text-xs">{block.text}</Markdown>
              </div>
            ))}
            {hiddenCount > 0 ? (
              <Button size="sm" variant="outline" onClick={() => setShowAll(true)}>
                <ChevronDown />
                展开其余 {hiddenCount} 段
              </Button>
            ) : blocks.length > BLOCK_LIMIT ? (
              <Button size="sm" variant="ghost" onClick={() => setShowAll(false)}>
                <ChevronUp />
                收起
              </Button>
            ) : null}
          </div>
        )}
      </div>
    </ScrollArea>
  );
}

/** 两轮 diff 面板：上下文管理页也在用（会话内对比），所以导出。 */
export function PromptDiffPane({ left, right }: { left: number; right: number }) {
  const [showAll, setShowAll] = useState(false);
  const diff = useQuery({
    queryKey: ["admin", "prompt", "diff", left, right],
    queryFn: () => getAdminPromptDiff(left, right),
  });

  if (diff.isLoading) return <Skeleton className="mt-4 h-64 w-full" />;
  if (diff.isError) {
    return (
      <div className="mt-4">
        <ErrorState message={adminErrorMessage(diff.error)} onRetry={() => void diff.refetch()} />
      </div>
    );
  }
  if (!diff.data) return null;
  return (
    <PromptDiffBody
      key={`${left}-${right}`}
      diff={diff.data}
      showAll={showAll}
      onShowAll={() => setShowAll(true)}
    />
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
    <ScrollArea className="mt-4 h-[calc(100vh-8rem)] pr-3">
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
                diffLineKind(line) === "add" && "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300",
                diffLineKind(line) === "del" && "bg-rose-50 text-rose-700 dark:bg-rose-950/40 dark:text-rose-300",
                diffLineKind(line) === "meta" && "text-muted-foreground"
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
