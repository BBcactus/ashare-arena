import type { AgentId } from "@/lib/identity-ids";
import { EmptyState, ErrorState, UpdatingNotice } from "@/components/market/data-state";
import { adminErrorMessage } from "@/lib/admin-errors";
/**
 * Agent 详情 · 上下文管理 tab（item 243 S3）。
 *
 * 一行一个 **CLI 会话**（不是一轮）：会话 id 与轮数 / 起止 / 注入计数 / 换会话原因 /
 * token / 来源 / 端口。点行进 session 详情（`/admin/agents/:id/context/:sessionKey`）。
 * 契约来源 `docs/design/agent-context-management.md` §6.2，字段逐字对齐
 * `app/agent/application/context_audit.py` 的 `session_item`。
 *
 * 服务端按已上报的 CLI 会话 id 聚合，缺报字段按运行状态展示。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import {
  Inbox,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";

import { ContextTokenStats } from "@/components/agents/context-token-stats";
import { AgentPromptSessions } from "@/components/admin/agent-prompt-sessions";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { CursorPagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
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
  listAdminAgentPrompts,
  listAdminContextSessions,
  type AdminContextSessionItem,
} from "@/lib/admin-api";
import {
  contextEmptyState,
  contextSessionRow,
  environmentLabel,
  type ContextEmptyState,
  type ContextSessionListParams,
} from "@/lib/context-audit";
// 权限点与 Prompt 审计同源（`agent:prompt:read`），不另起一个名字。
import { canReadPrompts } from "@/lib/prompt-audit";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

/** 一页 20 个会话：游标分页，翻页靠 `next_cursor`。 */
const PAGE_SIZE = 20;

const TRANSPORT_OPTIONS = [
  { value: "", label: "全部" },
  { value: "acp", label: "ACP" },
  { value: "cli", label: "CLI" },
];

interface ContextFilters {
  from: string;
  to: string;
  cli: string;
  transport: string;
  /** 「只看新会话」= 本会话里真正开过新会话（`full_used > 0`）。 */
  onlyNew: boolean;
}

const EMPTY_FILTERS: ContextFilters = {
  from: "",
  to: "",
  cli: "",
  transport: "",
  onlyNew: false,
};

/** `datetime-local` 给的是本地墙上时间，转成后端要的 UTC ISO。 */
function toIso(value: string): string | undefined {
  return value ? new Date(value).toISOString() : undefined;
}

function hasAnyFilter(filters: ContextFilters): boolean {
  return Boolean(
    filters.from || filters.to || filters.cli || filters.transport || filters.onlyNew
  );
}

function EmptyCard({
  state,
  icon: _icon = Inbox,
}: {
  state: ContextEmptyState;
  icon?: typeof Inbox;
}) {
  return (
    <Card>
      <CardContent><EmptyState message={state.title} /></CardContent>
    </Card>
  );
}

function SessionCell({ item, href }: { item: AdminContextSessionItem; href: string }) {
  const view = contextSessionRow(item, (iso) =>
    formatBeijingTime(iso, { date: true, fallback: "—" })
  );
  return (
    <div className="min-w-0 space-y-0.5">
      <div className="flex items-center gap-1">
        <Link to={href} className="font-mono text-xs font-medium underline-offset-4 hover:underline focus-visible:underline" title={view.copyValue ?? view.sessionId} onClick={(event) => event.stopPropagation()}>
          {view.sessionId}
        </Link>
        {view.copyValue ? (
          <span title="复制会话 id" aria-label="复制会话 id" onClick={(event) => event.stopPropagation()}>
            <CopyButton
              value={view.copyValue}
              label=""
              variant="ghost"
              className="h-5 w-5 p-1 [&_svg]:size-3"
            />
          </span>
        ) : null}
      </div>
      <div className="text-xs text-muted-foreground">{view.turns} 轮</div>
    </div>
  );
}

/** 长来源只在展开层展示，避免 UUID 撑开整张表。 */
function SessionOrigins({ origins }: { origins: ReturnType<typeof contextSessionRow>["origins"] }) {
  if (!origins.length) return <span className="text-muted-foreground">—</span>;
  return (
    <div className="flex flex-wrap items-center gap-1">
      {origins.slice(0, 2).map((origin) => (
        <Badge key={origin.origin} variant="secondary" className="max-w-full gap-1 whitespace-nowrap font-normal" title={`${origin.label} · ${origin.count}`}>
          <span className="max-w-16 truncate">{origin.label}</span>
          <span className="tabular-nums text-muted-foreground">{origin.count}</span>
        </Badge>
      ))}
      <Popover>
        <PopoverTrigger asChild>
          <Button variant="ghost" size="sm" className="h-6 px-1 text-xs text-muted-foreground" aria-label="查看全部来源" onClick={(event) => event.stopPropagation()}>
            {origins.length > 2 ? `+${origins.length - 2}` : "详情"}
          </Button>
        </PopoverTrigger>
        <PopoverContent align="end" className="w-80 max-w-[calc(100vw-2rem)] space-y-2" onClick={(event) => event.stopPropagation()}>
          <div className="text-xs font-medium">来源</div>
          {origins.map((origin) => (
            <div key={origin.origin} className="flex items-start justify-between gap-3 text-xs">
              <span className="min-w-0 break-all" title={origin.origin}>{origin.label}</span>
              <span className="shrink-0 tabular-nums text-muted-foreground">{origin.count} 轮</span>
            </div>
          ))}
        </PopoverContent>
      </Popover>
    </div>
  );
}

type ContextView = "cli" | "prompt";

const VIEW_OPTIONS: { value: ContextView; label: string }[] = [
  { value: "cli", label: "CLI 会话" },
  { value: "prompt", label: "提示词注入" },
];

export function ContextTab({ agentId }: { agentId: AgentId }) {
  const me = useQuery(adminMeQueryOptions);
  const canRead = canReadPrompts(
    me.data?.permissions,
    me.data?.role.name === "super_admin"
  );
  const [view, setView] = useState<ContextView>("cli");

  if (me.isLoading) return <Skeleton className="h-40 w-full" />;
  if (!canRead) {
    return <EmptyCard state={contextEmptyState("permission")} icon={ShieldAlert} />;
  }

  return (
    <div className="space-y-3">
      <SegmentedControl
        options={VIEW_OPTIONS}
        value={view}
        onValueChange={(next) => setView(next === "prompt" ? "prompt" : "cli")}
      />
      {view === "cli" ? (
        <CliSessions agentId={agentId} />
      ) : (
        <AgentPromptSessions agentId={agentId} />
      )}
    </div>
  );
}

/** 按 CLI 会话聚合：轮数、起止、注入、换会话原因、Token。 */
function CliSessions({ agentId }: { agentId: AgentId }) {
  const navigate = useNavigate();

  const [filters, setFilters] = useState<ContextFilters>(EMPTY_FILTERS);
  /** 游标栈：`cursors[i]` 是第 i 页的起始游标，`null` = 第一页。 */
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  const [pageIndex, setPageIndex] = useState(0);

  const params: ContextSessionListParams = {
    from: toIso(filters.from),
    to: toIso(filters.to),
    cli: filters.cli || undefined,
    transport: filters.transport || undefined,
    cursor: cursors[pageIndex] ?? undefined,
    limit: PAGE_SIZE,
  };

  const list = useQuery({
    queryKey: ["admin", "agent", agentId, "context-sessions", params],
    queryFn: () => listAdminContextSessions(agentId, params),
    // 翻页/改过滤时保留上一页，避免整块闪成骨架屏。
    placeholderData: (previous) => previous,
  });

  const items = list.data?.items ?? [];
  const filtered = hasAnyFilter(filters);
  const visible = filters.onlyNew ? items.filter((item) => item.full_used > 0) : items;
  const empty = visible.length === 0;

  // 空态要区分「没跑过」与「老 listener 不上报」。上下文列表接口不自带
  // listener 能力位，只有空页时才额外读一次 prompt 列表的顶层 `listener`。
  const listener = useQuery({
    queryKey: ["admin", "agent", agentId, "prompts", "listener-probe"],
    queryFn: () => listAdminAgentPrompts(agentId, { page: 1, page_size: 1 }),
    enabled: empty && !list.isLoading && !filtered,
  });

  const resetPage = () => {
    setCursors([null]);
    setPageIndex(0);
  };

  const goNext = () => {
    const next = list.data?.next_cursor;
    if (!next) return;
    setCursors((previous) => [
      ...previous.slice(0, pageIndex + 1),
      next,
    ]);
    setPageIndex((index) => index + 1);
  };

  const goPrevious = () => setPageIndex((index) => Math.max(0, index - 1));

  const openSession = (item: AdminContextSessionItem) => {
    navigate(
      `/admin/agents/${agentId}/context/${encodeURIComponent(item.session_key)}`
    );
  };

  if (list.isError) {
    const status = list.error instanceof AdminApiError ? list.error.status : 0;
    if (status === 403) {
      return <EmptyCard state={contextEmptyState("permission")} icon={ShieldAlert} />;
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
  if (list.isLoading && !list.data) return <Skeleton className="h-40 w-full" />;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-x-3 gap-y-2">
        <div className="space-y-1">
          <Label htmlFor="context-from" className="text-xs">
            开始时间
          </Label>
          <Input
            id="context-from"
            type="datetime-local"
            className="h-8 w-[11rem]"
            value={filters.from}
            onChange={(event) => {
              setFilters((previous) => ({ ...previous, from: event.target.value }));
              resetPage();
            }}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="context-to" className="text-xs">
            结束时间
          </Label>
          <Input
            id="context-to"
            type="datetime-local"
            className="h-8 w-[11rem]"
            value={filters.to}
            onChange={(event) => {
              setFilters((previous) => ({ ...previous, to: event.target.value }));
              resetPage();
            }}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="context-cli" className="text-xs">
            CLI
          </Label>
          <Input
            id="context-cli"
            className="h-8 w-[9rem]"
            placeholder="全部 CLI"
            value={filters.cli}
            onChange={(event) => {
              setFilters((previous) => ({ ...previous, cli: event.target.value }));
              resetPage();
            }}
          />
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedControl options={TRANSPORT_OPTIONS} value={filters.transport} onValueChange={(transport) => {
          setFilters((previous) => ({ ...previous, transport }));
          resetPage();
        }} />
        <div className="flex items-center gap-2">
          <Switch
            id="context-only-new"
            checked={filters.onlyNew}
            onCheckedChange={(checked) => {
              setFilters((previous) => ({ ...previous, onlyNew: checked }));
              resetPage();
            }}
          />
          <Label htmlFor="context-only-new" className="text-xs">
            只看新会话
          </Label>
        </div>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            setFilters(EMPTY_FILTERS);
            resetPage();
          }}
        >
          <RefreshCw />
          清除筛选
        </Button>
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

      {empty ? (
        <EmptyCard
          state={
            filtered
              ? contextEmptyState("filtered")
              : listener.data?.listener.can_report_prompts === false
                ? contextEmptyState("old-listener", listener.data.listener.version)
                : contextEmptyState("no-record")
          }
        />
      ) : (
        <>
          <Table className="min-w-[760px] table-fixed [&_td]:py-3">
            <TableHeader className="bg-muted/40 [&_th]:whitespace-nowrap">
              <TableRow>
                <TableHead className="w-[13%]">会话 / 轮数</TableHead>
                <TableHead className="w-[19%]">起止 / 时长</TableHead>
                <TableHead className="w-[10%]">注入</TableHead>
                <TableHead className="w-[18%]">动作 / 换会话原因</TableHead>
                <TableHead className="w-[13%] text-right tabular-nums">Token</TableHead>
                <TableHead className="w-[14%]">来源</TableHead>
                <TableHead className="w-[14%]">端口 / 恢复</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {visible.map((item) => {
                const view = contextSessionRow(item, (iso) =>
                  formatBeijingTime(iso, { date: true, fallback: "—" })
                );
                return (
                  <TableRow
                    key={item.session_key}
                    className="cursor-pointer"
                    onClick={() => openSession(item)}
                  >
                    <TableCell>
                      <SessionCell item={item} href={`/admin/agents/${agentId}/context/${encodeURIComponent(item.session_key)}`} />
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-xs tabular-nums" title={view.range}>
                      <div>{formatBeijingTime(item.first_at, { date: true, fallback: "—" })}</div>
                      <div className="text-muted-foreground">→ {formatBeijingTime(item.last_at, { date: true, fallback: "—" })}</div>
                      <div className="mt-1 text-muted-foreground">{view.duration}</div>
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-xs" title={view.injection}>
                      <div>新会话 <span className="tabular-nums">{item.full_used}</span></div>
                      <div className="mt-1 text-muted-foreground">续用 <span className="tabular-nums">{item.resume_used}</span></div>
                    </TableCell>
                    <TableCell className="text-xs leading-relaxed">
                      <Badge
                        variant={item.last_session_action === "resumed" ? "default" : "outline"}
                        className="mb-1 whitespace-nowrap font-normal"
                      >
                        {view.lastAction}
                      </Badge>
                      <span className="line-clamp-2 break-all" title={view.verdictFull ?? undefined}>
                        {view.verdict}
                      </span>
                    </TableCell>
                    <TableCell><ContextTokenStats usage={item.usage} compact /></TableCell>
                    <TableCell>
                      <SessionOrigins origins={view.origins} />
                    </TableCell>
                    <TableCell className="text-xs">
                      <div
                        className={cn(
                          view.environmentMuted && "text-muted-foreground"
                        )}
                      >
                        <div className="truncate" title={view.environment}>{environmentLabel(item.transport, item.cli)}</div>
                        <div className="mt-1 truncate text-muted-foreground" title={view.listenerVersion}>{view.listenerVersion}</div>
                        <div className="mt-1 truncate text-muted-foreground" title={`恢复：${view.resumeCapability}`}>恢复：{view.resumeCapability}</div>
                      </div>
                      {item.load_failed > 0 ? (
                        <div className="text-destructive">
                          {item.load_failed} 轮加载失败
                        </div>
                      ) : null}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>

          <CursorPagination
            total={list.data?.total ?? 0}
            hasPrevious={pageIndex > 0}
            hasMore={list.data?.has_more ?? false}
            isFetching={list.isFetching}
            onPrevious={goPrevious}
            onNext={goNext}
            description={filters.onlyNew ? "（只看新会话）" : undefined}
          />
        </>
      )}

      {/* 老 listener 的空态靠这个探针区分；探针失败不影响列表本身。 */}
    </div>
  );
}
