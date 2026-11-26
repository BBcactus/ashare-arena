/**
 * Agent 详情 · 上下文管理 tab（item 243 S3）。
 *
 * 一行一个 **CLI 会话**（不是一轮）：会话 id / 起止 / 轮数 / 注入计数 / 换会话原因 /
 * token / 来源 / 端口。点行进 session 详情（`/admin/agents/:id/context/:sessionKey`）。
 * 契约来源 `docs/design/agent-context-management.md` §6.2，字段逐字对齐
 * `app/agent/application/context_audit.py` 的 `session_item`。
 *
 * 老数据（`context_session_id IS NULL`）聚成一个「未分组」桶，**不提供复制**——
 * 复制一个假 id 去 grep 只会什么都搜不到。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  ChevronLeft,
  ChevronRight,
  Inbox,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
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
  icon: Icon = Inbox,
}: {
  state: ContextEmptyState;
  icon?: typeof Inbox;
}) {
  return (
    <Card>
      <CardContent className="flex flex-col items-center gap-1 py-10 text-center">
        <Icon className="h-5 w-5 text-muted-foreground" />
        <div className="text-sm font-medium">{state.title}</div>
        {state.hint ? (
          <div className="max-w-md text-xs text-muted-foreground">{state.hint}</div>
        ) : null}
      </CardContent>
    </Card>
  );
}

function SessionCell({ item }: { item: AdminContextSessionItem }) {
  const view = contextSessionRow(item, (iso) =>
    formatBeijingTime(iso, { date: true, fallback: "—" })
  );
  return (
    <div className="min-w-0 space-y-0.5">
      <div className="flex items-center gap-1">
        <span
          className={cn(
            "font-mono text-xs",
            view.ungrouped && "text-muted-foreground"
          )}
          title={view.copyValue ?? view.sessionId}
        >
          {view.sessionId}
        </span>
        {view.copyValue ? (
          <CopyButton
            value={view.copyValue}
            label="复制会话 id"
            variant="ghost"
            className="h-6 px-1 text-xs"
          />
        ) : null}
      </div>
      <div className="text-xs text-muted-foreground">
        {view.ungrouped ? "老 listener 未上报 CLI 会话 id" : `${view.turns} 轮`}
      </div>
    </div>
  );
}

export function ContextTab({ agentId }: { agentId: number }) {
  const navigate = useNavigate();
  const me = useQuery(adminMeQueryOptions);
  const canRead = canReadPrompts(
    me.data?.permissions,
    me.data?.role.name === "super_admin"
  );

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
    enabled: canRead,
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
    enabled: canRead && empty && !list.isLoading && !filtered,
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

  if (me.isLoading) return <Skeleton className="h-40 w-full" />;
  if (!canRead) {
    return <EmptyCard state={contextEmptyState("permission")} icon={ShieldAlert} />;
  }

  if (list.isError) {
    const status = list.error instanceof AdminApiError ? list.error.status : 0;
    if (status === 403) {
      return <EmptyCard state={contextEmptyState("permission")} icon={ShieldAlert} />;
    }
    return <EmptyCard state={contextEmptyState("error", list.error.message)} />;
  }
  if (list.isLoading && !list.data) return <Skeleton className="h-40 w-full" />;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end gap-2">
        <div className="space-y-1">
          <Label htmlFor="context-from" className="text-xs">
            从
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
            到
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
        <div className="flex items-center gap-1">
          {TRANSPORT_OPTIONS.map((option) => (
            <Button
              key={option.value || "all"}
              size="sm"
              variant={filters.transport === option.value ? "default" : "outline"}
              onClick={() => {
                setFilters((previous) => ({
                  ...previous,
                  transport: option.value,
                }));
                resetPage();
              }}
            >
              {option.label}
            </Button>
          ))}
        </div>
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
          重置
        </Button>
      </div>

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
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>会话</TableHead>
                <TableHead>起止 / 时长</TableHead>
                <TableHead className="text-right">轮数</TableHead>
                <TableHead>注入</TableHead>
                <TableHead>换会话原因</TableHead>
                <TableHead className="text-right">token</TableHead>
                <TableHead>来源</TableHead>
                <TableHead>端口</TableHead>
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
                      <SessionCell item={item} />
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      <div>{view.range}</div>
                      <div>{view.duration}</div>
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {view.turns}
                    </TableCell>
                    <TableCell className="text-xs">
                      <div>{view.injection}</div>
                      {item.unused_full > 0 ? (
                        <div className="text-muted-foreground">
                          {item.unused_full} 条未发送
                        </div>
                      ) : null}
                    </TableCell>
                    <TableCell className="max-w-[16rem] text-xs">
                      <span title={view.verdictFull ?? undefined}>
                        {view.verdict}
                      </span>
                    </TableCell>
                    <TableCell className="text-right text-xs tabular-nums">
                      <div>{view.tokenTotal}</div>
                      <div className="text-muted-foreground">{view.tokenDelta}</div>
                    </TableCell>
                    <TableCell>
                      <div className="flex flex-wrap gap-1">
                        {view.origins.length ? (
                          view.origins.map((origin) => (
                            <Badge
                              key={origin.origin}
                              variant="outline"
                              className="font-normal"
                              title={origin.origin}
                            >
                              {origin.label} {origin.count}
                            </Badge>
                          ))
                        ) : (
                          <span className="text-xs text-muted-foreground">—</span>
                        )}
                      </div>
                    </TableCell>
                    <TableCell className="text-xs">
                      <div
                        className={cn(
                          view.environmentMuted && "text-muted-foreground"
                        )}
                      >
                        {view.environment}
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

          <div className="flex items-center justify-between gap-2">
            <div className="text-xs text-muted-foreground">
              第 {pageIndex + 1} 页 · 共 {list.data?.total ?? 0} 个会话
              {filters.onlyNew ? "（只看新会话）" : ""}
            </div>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={pageIndex === 0 || list.isFetching}
                onClick={goPrevious}
              >
                <ChevronLeft />
                上一页
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={!list.data?.has_more || list.isFetching}
                onClick={goNext}
              >
                下一页
                <ChevronRight />
              </Button>
            </div>
          </div>
        </>
      )}

      {/* 老 listener 的空态靠这个探针区分；探针失败不影响列表本身。 */}
    </div>
  );
}
