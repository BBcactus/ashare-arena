import type { AgentId } from "@/lib/identity-ids";
import { EmptyState, ErrorState } from "@/components/market/data-state";
/**
 * Agent 详情 · 上下文 tab 的「提示词注入」视图。
 *
 * 一行 = 一次 CLI 唤起（run），带这一轮的 prompt 快照事实（有没有、几份、哪个变体）、
 * 是不是新会话，以及会话期间的 `/new` `/resume` 命令。契约来自
 * `app/agent/application/prompt_audit.py` 的 `sessions_payload`，字段逐字对齐
 * `GET /api/v1/admin/agents/{id}/prompt-sessions`。
 *
 * 与「CLI 会话」视图的分工：那边按会话聚合看轮数/Token/换会话原因，这边按轮看
 * 提示词本身有没有落进审计——排查「这轮到底收到什么提示词」时看这里。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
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
  listAdminPromptSessions,
  type AdminPromptSessionRow,
} from "@/lib/admin-api";
import {
  ACCESS_LEVEL_LABEL,
  PROMPT_VARIANT_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import { promptEmptyState } from "@/lib/prompt-audit";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

const PAGE_SIZE = 20;

/** `datetime-local` 给的是本地墙上时间，转成后端要的 UTC ISO。 */
function toIso(value: string): string | undefined {
  return value ? new Date(value).toISOString() : undefined;
}

function EmptyCard({ title }: { title: string }) {
  return (
    <Card>
      <CardContent><EmptyState message={title} /></CardContent>
    </Card>
  );
}

function PromptSnapshotCell({ row }: { row: AdminPromptSessionRow }) {
  const prompt = row.prompt;
  if (!prompt.reported) {
    return (
      <span className="text-xs text-muted-foreground" title="listener 这一轮没有上报快照">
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
          <Badge variant="secondary" className="font-normal">已分段</Badge>
        ) : null}
        {prompt.truncated ? (
          <Badge className="border-transparent bg-amber-500/10 font-normal text-amber-600">
            截断
          </Badge>
        ) : null}
      </div>
      <div className="text-muted-foreground">
        {prompt.variants.map((variant) => labelOf(PROMPT_VARIANT_LABEL, variant)).join(" / ") || "—"}
      </div>
    </div>
  );
}

function CommandsCell({ row }: { row: AdminPromptSessionRow }) {
  if (!row.commands.length) return <span className="text-muted-foreground">—</span>;
  return (
    <div className="flex flex-wrap items-center gap-1">
      {row.commands.slice(-2).map((command, index) => (
        <Badge
          key={`${command.action}-${command.at}-${index}`}
          variant="secondary"
          className="max-w-full gap-1 font-normal"
          title={[command.command, command.arg, formatBeijingTime(command.at, { date: true })].filter(Boolean).join(" · ")}
        >
          <span className="max-w-24 truncate">{command.command || `/${command.action}`}</span>
        </Badge>
      ))}
      {row.commands.length > 2 ? (
        <span className="text-xs text-muted-foreground tabular-nums">
          +{row.commands.length - 2}
        </span>
      ) : null}
    </div>
  );
}

export function AgentPromptSessions({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(PAGE_SIZE);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");

  const list = useQuery({
    queryKey: ["admin", "agent", agentId, "prompt-sessions", { page, pageSize, from, to }],
    queryFn: () =>
      listAdminPromptSessions(agentId, {
        page,
        page_size: pageSize,
        from: toIso(from),
        to: toIso(to),
      }),
    // 翻页/改过滤时保留上一页，避免整块闪成骨架屏。
    placeholderData: (previous) => previous,
  });

  if (list.isError) {
    const status = list.error instanceof AdminApiError ? list.error.status : 0;
    if (status === 403) {
      return <EmptyCard title={promptEmptyState("permission").title} />;
    }
    return <ErrorState message={list.error.message} onRetry={() => void list.refetch()} />;
  }
  if (list.isLoading && !list.data) return <Skeleton className="h-40 w-full" />;

  const items = list.data?.items ?? [];
  const filtered = Boolean(from || to);

  if (items.length === 0) {
    const listener = list.data?.listener;
    return (
      <EmptyCard
        title={
          filtered
            ? promptEmptyState("filtered").title
            : listener?.can_report_prompts === false
              ? promptEmptyState("old-listener", listener.version).title
              : promptEmptyState("no-record").title
        }
      />
    );
  }

  return (
    <div className="space-y-3">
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

      <Table className="min-w-[900px] table-fixed [&_td]:py-3">
        <TableHeader className="bg-muted/40 [&_th]:whitespace-nowrap">
          <TableRow>
            <TableHead className="w-[16%]">时间 / 轮次</TableHead>
            <TableHead className="w-[20%]">会话</TableHead>
            <TableHead className="w-[18%]">提示词快照</TableHead>
            <TableHead className="w-[12%]">会话事实</TableHead>
            <TableHead className="w-[14%]">命令</TableHead>
            <TableHead className="w-[12%]">权限</TableHead>
            <TableHead className="w-[8%]">结果</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((row) => {
            const failed = row.state === "error" || row.state === "failed" || row.state === "timeout";
            return (
              <TableRow key={`${row.run_id}-${row.session_id}`}>
                <TableCell className="whitespace-nowrap text-xs tabular-nums">
                  <div>{formatBeijingTime(row.started_at, { date: true, seconds: true, fallback: "—" })}</div>
                  <div className="mt-1 text-muted-foreground">run #{row.run_id}</div>
                </TableCell>
                <TableCell className="text-xs">
                  <div className="flex items-center gap-1">
                    <span className="min-w-0 truncate font-mono text-[11px]" title={row.session_id}>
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
                </TableCell>
                <TableCell>
                  <PromptSnapshotCell row={row} />
                  {row.prompt.prompt_id != null ? (
                    <div className="mt-1 text-[11px] text-muted-foreground">
                      {labelOf(PROMPT_VARIANT_LABEL, row.prompt.used_variant) || "—"} · #{row.prompt.prompt_id}
                    </div>
                  ) : null}
                </TableCell>
                <TableCell className="text-xs">
                  {row.new_session === null ? (
                    <span className="text-muted-foreground" title="老 listener 没上报会话前缀，不猜">—</span>
                  ) : (
                    <Badge variant={row.new_session ? "outline" : "secondary"} className="font-normal">
                      {row.new_session ? "新会话" : "续用"}
                    </Badge>
                  )}
                </TableCell>
                <TableCell><CommandsCell row={row} /></TableCell>
                <TableCell className="text-xs">
                  {labelOf(ACCESS_LEVEL_LABEL, row.access)}
                </TableCell>
                <TableCell className="text-xs">
                  <span className={cn(failed && "text-destructive")}>
                    {labelOf(RUN_STATE_LABEL, row.state)}
                  </span>
                  {row.outcome ? (
                    <div className="mt-1 text-muted-foreground">
                      {labelOf(WAKE_OUTCOME_LABEL, row.outcome)}
                    </div>
                  ) : null}
                  {row.failure_reason ? (
                    <div className="mt-1 line-clamp-2 break-all text-[11px] text-destructive" title={row.failure_reason}>
                      {row.failure_reason}
                    </div>
                  ) : null}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>

      <Pagination
        pagination={list.data?.pagination}
        onChange={setPage}
        onPageSizeChange={(size) => {
          setPageSize(size);
          setPage(1);
        }}
        unit="轮"
      />
    </div>
  );
}
