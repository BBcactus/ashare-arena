import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import { RefreshCw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { CursorPagination, Pagination } from "@/components/ui/pagination";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { ContextTokenStats } from "@/components/agents/context-token-stats";
import {
  adminMeQueryOptions,
  listAdminAgentPrompts,
  listAdminContextSessions,
  listAdminPromptSessions,
  type AdminContextSessionItem,
  type AdminPromptSessionRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  contextEmptyState,
  contextSessionRow,
  environmentLabel,
  type ContextSessionListParams,
} from "@/lib/context-audit";
import {
  ACCESS_LEVEL_LABEL,
  PROMPT_VARIANT_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import { canReadPrompts, promptEmptyState } from "@/lib/prompt-audit";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { qk } from "../../../api/query-keys";
import { v2Path } from "../../../paths";
import { asyncErrorRequestId, asyncErrorStatus } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { ErrorState, ForbiddenInline, TableSkeleton, UpdatingNotice } from "../../../ui/states";
import { StatusBadge, statusToneOf } from "../../../ui/status-badge";

/** 一页 20 个会话：游标分页，翻页靠 `next_cursor`。 */
const PAGE_SIZE = 20;

const TRANSPORT_OPTIONS = [
  { value: "", label: "全部" },
  { value: "acp", label: "ACP" },
  { value: "cli", label: "CLI" },
];

type ContextView = "cli" | "prompt";

const VIEW_OPTIONS: ReadonlyArray<{ value: ContextView; label: string }> = [
  { value: "cli", label: "CLI 会话" },
  { value: "prompt", label: "提示词注入" },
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
    filters.from || filters.to || filters.cli || filters.transport || filters.onlyNew,
  );
}

function ForbiddenCard() {
  return (
    <Card>
      <CardContent>
        <ForbiddenInline permission="agent:prompt:read" />
      </CardContent>
    </Card>
  );
}

function SessionCell({
  item,
  href,
}: {
  readonly item: AdminContextSessionItem;
  readonly href: string;
}) {
  const view = contextSessionRow(item, (iso) =>
    formatBeijingTime(iso, { date: true, fallback: "—" }),
  );
  return (
    <div className="min-w-0 space-y-0.5">
      <div className="flex items-center gap-1">
        <Link
          to={href}
          className="font-mono text-xs font-medium underline-offset-4 hover:underline focus-visible:underline"
          title={view.copyValue ?? view.sessionId}
          onClick={(event) => event.stopPropagation()}
        >
          {view.sessionId}
        </Link>
        {view.copyValue ? (
          <span
            title="复制会话 id"
            aria-label="复制会话 id"
            onClick={(event) => event.stopPropagation()}
          >
            <CopyButton
              value={view.copyValue}
              label=""
              variant="ghost"
              className="h-5 w-5 p-1 [&_svg]:size-3"
            />
          </span>
        ) : null}
      </div>
      <div className="text-xs tabular-nums text-muted-foreground">
        {view.turns} 轮
      </div>
    </div>
  );
}

/** 长来源只在展开层展示，避免 UUID 撑开整张表。 */
function SessionOrigins({
  origins,
}: {
  readonly origins: ReturnType<typeof contextSessionRow>["origins"];
}) {
  if (!origins.length) return <span className="text-muted-foreground">—</span>;
  return (
    <div className="flex flex-wrap items-center gap-1">
      {origins.slice(0, 2).map((origin) => (
        <Badge
          key={origin.origin}
          variant="secondary"
          className="max-w-full gap-1 whitespace-nowrap font-normal"
          title={`${origin.label} · ${origin.count}`}
        >
          <span className="max-w-16 truncate">{origin.label}</span>
          <span className="tabular-nums text-muted-foreground">{origin.count}</span>
        </Badge>
      ))}
      <Popover>
        <PopoverTrigger asChild>
          <Button
            variant="ghost"
            size="sm"
            className="h-6 px-1 text-xs text-muted-foreground"
            aria-label="查看全部来源"
            onClick={(event) => event.stopPropagation()}
          >
            {origins.length > 2 ? `+${origins.length - 2}` : "详情"}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="end"
          className="w-80 max-w-[calc(100vw-2rem)] space-y-2"
          onClick={(event) => event.stopPropagation()}
        >
          <div className="text-xs font-medium">来源</div>
          {origins.map((origin) => (
            <div
              key={origin.origin}
              className="flex items-start justify-between gap-3 text-xs"
            >
              <span className="min-w-0 break-all" title={origin.origin}>
                {origin.label}
              </span>
              <span className="shrink-0 tabular-nums text-muted-foreground">
                {origin.count} 轮
              </span>
            </div>
          ))}
        </PopoverContent>
      </Popover>
    </div>
  );
}

/**
 * 上下文管理 tab（parity #8）：CLI 会话（按会话聚合）与提示词注入（按轮快照）两个视图。
 * 权限点与 Prompt 审计同源（`agent:prompt:read`）；无权限或接口 403 显示 `ForbiddenInline`，
 * 不再把它伪装成空态。
 */
export function ContextTab({ agentId }: { readonly agentId: string }) {
  const me = useQuery(adminMeQueryOptions);
  const [view, setView] = React.useState<ContextView>("cli");
  const canRead = canReadPrompts(
    me.data?.permissions,
    me.data?.role.name === "super_admin",
  );

  if (me.isLoading && !me.data) {
    return <Skeleton className="h-40 w-full" />;
  }
  if (me.isError && !me.data) {
    return (
      <Card>
        <CardContent>
          <ErrorState
            message={adminErrorMessage(me.error)}
            requestId={asyncErrorRequestId(me.error)}
            onRetry={() => {
              void me.refetch();
            }}
          />
        </CardContent>
      </Card>
    );
  }
  if (!canRead) {
    return (
      <div data-slot="agent-context-tab">
        <ForbiddenCard />
      </div>
    );
  }

  return (
    <div className="space-y-4" data-slot="agent-context-tab">
      <SegmentedControl
        options={VIEW_OPTIONS.map((option) => ({ ...option }))}
        value={view}
        onValueChange={(next) => setView(next === "prompt" ? "prompt" : "cli")}
      />
      {view === "cli" ? (
        <CliSessions agentId={agentId} />
      ) : (
        <PromptSessions agentId={agentId} />
      )}
    </div>
  );
}

/** 按 CLI 会话聚合：轮数、起止、注入、换会话原因、Token。 */
export function CliSessions({ agentId }: { readonly agentId: string }) {
  const navigate = useNavigate();

  const [filters, setFilters] = React.useState<ContextFilters>(EMPTY_FILTERS);
  /** 游标栈：`cursors[i]` 是第 i 页的起始游标，`null` = 第一页。 */
  const [cursors, setCursors] = React.useState<(string | null)[]>([null]);
  const [pageIndex, setPageIndex] = React.useState(0);

  const params: ContextSessionListParams = {
    from: toIso(filters.from),
    to: toIso(filters.to),
    cli: filters.cli || undefined,
    transport: filters.transport || undefined,
    cursor: cursors[pageIndex] ?? undefined,
    limit: PAGE_SIZE,
  };

  const list = useQuery({
    queryKey: qk.agents.contextSessions(agentId, {
      from: params.from,
      to: params.to,
      cli: params.cli,
      transport: params.transport,
      cursor: params.cursor ?? undefined,
      limit: params.limit,
    }),
    queryFn: () => listAdminContextSessions(agentId, params),
    // 翻页/改过滤时保留上一页，避免整块闪成骨架屏。
    placeholderData: (previous) => previous,
    retry: false,
    refetchOnWindowFocus: true,
  });

  const items = list.data?.items ?? [];
  const filtered = hasAnyFilter(filters);
  const visible = filters.onlyNew
    ? items.filter((item) => item.full_used > 0)
    : items;
  const empty = visible.length === 0;

  // 空态要区分「没跑过」与「老 listener 不上报」。上下文列表接口不自带
  // listener 能力位，只有空页时才额外读一次 prompt 列表的顶层 `listener`。
  const listener = useQuery({
    queryKey: qk.agents.contextProbe(agentId),
    queryFn: () => listAdminAgentPrompts(agentId, { page: 1, page_size: 1 }),
    enabled: empty && !list.isLoading && !list.isError && !filtered,
    retry: false,
  });

  const resetPage = () => {
    setCursors([null]);
    setPageIndex(0);
  };

  const goNext = () => {
    const next = list.data?.next_cursor;
    if (!next) return;
    setCursors((previous) => [...previous.slice(0, pageIndex + 1), next]);
    setPageIndex((index) => index + 1);
  };

  const goPrevious = () => setPageIndex((index) => Math.max(0, index - 1));

  const openSession = (item: AdminContextSessionItem) => {
    navigate(
      v2Path("context-session", {
        agentId,
        sessionKey: item.session_key,
      }),
    );
  };

  if (asyncErrorStatus(list.error) === 403) {
    return <ForbiddenCard />;
  }
  if (list.isError && !list.data) {
    return (
      <Card>
        <CardContent>
          <ErrorState
            message={adminErrorMessage(list.error)}
            requestId={asyncErrorRequestId(list.error)}
            onRetry={() => {
              void list.refetch();
            }}
          />
        </CardContent>
      </Card>
    );
  }
  if (list.isLoading && !list.data) return <TableSkeleton rows={4} />;

  const probe = listener.data;
  const emptyState = filtered
    ? contextEmptyState("filtered")
    : probe?.listener.can_report_prompts === false
      ? contextEmptyState("old-listener", probe.listener.version)
      : contextEmptyState("no-record");

  const columns: DataTableColumn<AdminContextSessionItem>[] = [
    {
      id: "session",
      header: "会话 / 轮数",
      cell: (item) => (
        <SessionCell
          item={item}
          href={v2Path("context-session", {
            agentId,
            sessionKey: item.session_key,
          })}
        />
      ),
    },
    {
      id: "range",
      header: "起止 / 时长",
      cell: (item) => {
        const view = contextSessionRow(item, (iso) =>
          formatBeijingTime(iso, { date: true, fallback: "—" }),
        );
        return (
          <div
            className="whitespace-nowrap text-xs tabular-nums"
            title={view.range}
          >
            <div>
              {formatBeijingTime(item.first_at, { date: true, fallback: "—" })}
            </div>
            <div className="text-muted-foreground">
              → {formatBeijingTime(item.last_at, { date: true, fallback: "—" })}
            </div>
            <div className="mt-1 text-muted-foreground">{view.duration}</div>
          </div>
        );
      },
    },
    {
      id: "injection",
      header: "注入",
      cell: (item) => {
        const view = contextSessionRow(item, (iso) =>
          formatBeijingTime(iso, { date: true, fallback: "—" }),
        );
        return (
          <div className="whitespace-nowrap text-xs" title={view.injection}>
            <div>
              新会话 <span className="tabular-nums">{item.full_used}</span>
            </div>
            <div className="mt-1 text-muted-foreground">
              续用 <span className="tabular-nums">{item.resume_used}</span>
            </div>
          </div>
        );
      },
    },
    {
      id: "action",
      header: "动作 / 换会话原因",
      cell: (item) => {
        const view = contextSessionRow(item, (iso) =>
          formatBeijingTime(iso, { date: true, fallback: "—" }),
        );
        return (
          <div className="text-xs leading-relaxed">
            <Badge
              variant={item.last_session_action === "resumed" ? "default" : "outline"}
              className="mb-1 whitespace-nowrap font-normal"
            >
              {view.lastAction}
            </Badge>
            <span
              className="line-clamp-2 break-all"
              title={view.verdictFull ?? undefined}
            >
              {view.verdict}
            </span>
          </div>
        );
      },
    },
    {
      id: "tokens",
      header: "Token",
      align: "right",
      cell: (item) => <ContextTokenStats usage={item.usage} compact />,
    },
    {
      id: "origins",
      header: "来源",
      cell: (item) => {
        const view = contextSessionRow(item, (iso) =>
          formatBeijingTime(iso, { date: true, fallback: "—" }),
        );
        return <SessionOrigins origins={view.origins} />;
      },
    },
    {
      id: "environment",
      header: "端口 / 恢复",
      cell: (item) => {
        const view = contextSessionRow(item, (iso) =>
          formatBeijingTime(iso, { date: true, fallback: "—" }),
        );
        return (
          <div className="text-xs">
            <div className={cn(view.environmentMuted && "text-muted-foreground")}>
              <div className="truncate" title={view.environment}>
                {environmentLabel(item.transport, item.cli)}
              </div>
              <div
                className="mt-1 truncate text-muted-foreground"
                title={view.listenerVersion}
              >
                {view.listenerVersion}
              </div>
              <div
                className="mt-1 truncate text-muted-foreground"
                title={`恢复：${view.resumeCapability}`}
              >
                恢复：{view.resumeCapability}
              </div>
            </div>
            {item.load_failed > 0 ? (
              <div className="text-destructive">
                {item.load_failed} 轮加载失败
              </div>
            ) : null}
          </div>
        );
      },
    },
  ];

  return (
    <div className="space-y-3" data-slot="context-cli-sessions">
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
        <SegmentedControl
          options={TRANSPORT_OPTIONS}
          value={filters.transport}
          onValueChange={(transport) => {
            setFilters((previous) => ({ ...previous, transport }));
            resetPage();
          }}
        />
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

      <Card>
        <CardContent className="space-y-3">
          {list.error ? (
            <>
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(list.error)}`}
                requestId={asyncErrorRequestId(list.error)}
                onRetry={() => {
                  void list.refetch();
                }}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </>
          ) : list.isFetching && list.data ? (
            <UpdatingNotice />
          ) : null}
          <DataTable<AdminContextSessionItem>
            columns={columns}
            rows={visible}
            rowKey={(item) => item.session_key}
            error={list.data ? undefined : (list.error ?? undefined)}
            isEmpty={empty}
            empty={{ message: emptyState.title }}
            onRowClick={openSession}
            getRowAriaLabel={(item) => `会话 ${item.session_key}，查看详情`}
            caption="CLI 会话列表"
          />
          {!empty ? (
            <CursorPagination
              total={list.data?.total ?? 0}
              hasPrevious={pageIndex > 0}
              hasMore={list.data?.has_more ?? false}
              isFetching={list.isFetching}
              onPrevious={goPrevious}
              onNext={goNext}
              description={filters.onlyNew ? "（只看新会话）" : undefined}
            />
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}

function PromptSnapshotCell({ row }: { readonly row: AdminPromptSessionRow }) {
  const prompt = row.prompt;
  if (!prompt.reported) {
    return (
      <span
        className="text-xs text-muted-foreground"
        title="listener 这一轮没有上报快照"
      >
        未上报
      </span>
    );
  }
  return (
    <div className="space-y-1 text-xs">
      <div className="flex flex-wrap items-center gap-1">
        <Badge variant="outline" className="font-normal">
          {prompt.count} 份
        </Badge>
        {prompt.has_sections ? (
          <Badge variant="secondary" className="font-normal">
            已分段
          </Badge>
        ) : null}
        {prompt.truncated ? <StatusBadge tone="warning">截断</StatusBadge> : null}
      </div>
      <div className="text-muted-foreground">
        {prompt.variants
          .map((variant) => labelOf(PROMPT_VARIANT_LABEL, variant))
          .join(" / ") || "—"}
      </div>
    </div>
  );
}

function CommandsCell({ row }: { readonly row: AdminPromptSessionRow }) {
  if (!row.commands.length) {
    return <span className="text-muted-foreground">—</span>;
  }
  return (
    <div className="flex flex-wrap items-center gap-1">
      {row.commands.slice(-2).map((command, index) => (
        <Badge
          key={`${command.action}-${command.at}-${index}`}
          variant="secondary"
          className="max-w-full gap-1 font-normal"
          title={[
            command.command,
            command.arg,
            formatBeijingTime(command.at, { date: true }),
          ]
            .filter(Boolean)
            .join(" · ")}
        >
          <span className="max-w-24 truncate">
            {command.command || `/${command.action}`}
          </span>
        </Badge>
      ))}
      {row.commands.length > 2 ? (
        <span className="text-xs tabular-nums text-muted-foreground">
          +{row.commands.length - 2}
        </span>
      ) : null}
    </div>
  );
}

export function PromptSessions({ agentId }: { readonly agentId: string }) {
  const [page, setPage] = React.useState(1);
  const [pageSize, setPageSize] = React.useState(PAGE_SIZE);
  const [from, setFrom] = React.useState("");
  const [to, setTo] = React.useState("");
  const fromIso = toIso(from);
  const toIsoValue = toIso(to);

  const list = useQuery({
    queryKey: qk.agents.promptSessions(agentId, {
      page,
      pageSize,
      from: fromIso,
      to: toIsoValue,
    }),
    queryFn: () =>
      listAdminPromptSessions(agentId, {
        page,
        page_size: pageSize,
        from: fromIso,
        to: toIsoValue,
      }),
    // 翻页/改过滤时保留上一页，避免整块闪成骨架屏。
    placeholderData: (previous) => previous,
    retry: false,
    refetchOnWindowFocus: true,
  });

  if (asyncErrorStatus(list.error) === 403) {
    return <ForbiddenCard />;
  }
  if (list.isError && !list.data) {
    return (
      <Card>
        <CardContent>
          <ErrorState
            message={adminErrorMessage(list.error)}
            requestId={asyncErrorRequestId(list.error)}
            onRetry={() => {
              void list.refetch();
            }}
          />
        </CardContent>
      </Card>
    );
  }
  if (list.isLoading && !list.data) return <TableSkeleton rows={4} />;

  const payload = list.data;
  const items = payload?.items ?? [];
  const filtered = Boolean(from || to);
  const listener = payload?.listener;
  const emptyTitle = filtered
    ? promptEmptyState("filtered").title
    : listener?.can_report_prompts === false
      ? promptEmptyState("old-listener", listener.version).title
      : promptEmptyState("no-record").title;

  const columns: DataTableColumn<AdminPromptSessionRow>[] = [
    {
      id: "started",
      header: "时间 / 轮次",
      cell: (row) => (
        <div className="whitespace-nowrap text-xs tabular-nums">
          <div>
            {formatBeijingTime(row.started_at, {
              date: true,
              seconds: true,
              fallback: "—",
            })}
          </div>
          <div className="mt-1 text-muted-foreground">run #{row.run_id}</div>
        </div>
      ),
    },
    {
      id: "session",
      header: "会话",
      cell: (row) => (
        <div className="text-xs">
          <div className="flex items-center gap-1">
            <span
              className="min-w-0 truncate font-mono text-xs"
              title={row.session_id}
            >
              {row.session_id}
            </span>
            <CopyButton
              value={row.session_id}
              label=""
              variant="ghost"
              className="h-5 w-5 p-1 [&_svg]:size-3"
            />
          </div>
          <div className="mt-1 truncate text-muted-foreground" title={row.origin}>
            {formatOrigin(row.origin)}
          </div>
        </div>
      ),
    },
    {
      id: "prompt",
      header: "提示词快照",
      cell: (row) => (
        <div>
          <PromptSnapshotCell row={row} />
          {row.prompt.prompt_id != null ? (
            <div className="mt-1 text-xs text-muted-foreground">
              {labelOf(PROMPT_VARIANT_LABEL, row.prompt.used_variant) || "—"} · #
              {row.prompt.prompt_id}
            </div>
          ) : null}
        </div>
      ),
    },
    {
      id: "sessionFact",
      header: "会话事实",
      cell: (row) =>
        row.new_session === null ? (
          <span
            className="text-muted-foreground"
            title="老 listener 没上报会话前缀，不猜"
          >
            —
          </span>
        ) : (
          <Badge
            variant={row.new_session ? "outline" : "secondary"}
            className="font-normal"
          >
            {row.new_session ? "新会话" : "续用"}
          </Badge>
        ),
    },
    {
      id: "commands",
      header: "命令",
      cell: (row) => <CommandsCell row={row} />,
    },
    {
      id: "access",
      header: "权限",
      cell: (row) => (
        <span className="text-xs">{labelOf(ACCESS_LEVEL_LABEL, row.access)}</span>
      ),
    },
    {
      id: "result",
      header: "结果",
      cell: (row) => {
        const failed =
          row.state === "error" || row.state === "failed" || row.state === "timeout";
        return (
          <div className="text-xs">
            <StatusBadge tone={failed ? "danger" : statusToneOf(row.state)}>
              {labelOf(RUN_STATE_LABEL, row.state)}
            </StatusBadge>
            {row.outcome ? (
              <div className="mt-1 text-muted-foreground">
                {labelOf(WAKE_OUTCOME_LABEL, row.outcome)}
              </div>
            ) : null}
            {row.failure_reason ? (
              <div
                className="mt-1 line-clamp-2 break-all text-xs text-destructive"
                title={row.failure_reason}
              >
                {row.failure_reason}
              </div>
            ) : null}
          </div>
        );
      },
    },
  ];

  return (
    <div className="space-y-3" data-slot="context-prompt-sessions">
      <div className="flex flex-wrap items-end gap-x-3 gap-y-2">
        <div className="space-y-1">
          <Label htmlFor="prompt-session-from" className="text-xs">
            开始时间
          </Label>
          <Input
            id="prompt-session-from"
            type="datetime-local"
            className="h-8 w-[11rem]"
            value={from}
            onChange={(event) => {
              setFrom(event.target.value);
              setPage(1);
            }}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="prompt-session-to" className="text-xs">
            结束时间
          </Label>
          <Input
            id="prompt-session-to"
            type="datetime-local"
            className="h-8 w-[11rem]"
            value={to}
            onChange={(event) => {
              setTo(event.target.value);
              setPage(1);
            }}
          />
        </div>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => {
            setFrom("");
            setTo("");
            setPage(1);
          }}
        >
          <RefreshCw />
          清除筛选
        </Button>
      </div>

      <Card>
        <CardContent className="space-y-3">
          {list.error ? (
            <>
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(list.error)}`}
                requestId={asyncErrorRequestId(list.error)}
                onRetry={() => {
                  void list.refetch();
                }}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </>
          ) : list.isFetching && payload ? (
            <UpdatingNotice />
          ) : null}
          <DataTable<AdminPromptSessionRow>
            columns={columns}
            rows={items}
            rowKey={(row) => `${row.run_id}-${row.session_id}`}
            error={payload ? undefined : (list.error ?? undefined)}
            isEmpty={Boolean(payload) && items.length === 0}
            empty={{ message: emptyTitle }}
            caption="提示词注入会话列表"
            unit="轮"
          />
          {items.length > 0 ? (
            <Pagination
              pagination={payload?.pagination}
              onChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(1);
              }}
              unit="轮"
            />
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
