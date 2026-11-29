import type { AgentId } from "@/lib/identity-ids";
import { EmptyState } from "@/components/market/data-state";
import { useState, type ReactNode } from "react";
import { Bot, History, Zap } from "lucide-react";

import {
  AgentRecordSheet,
  RecordBadges,
  RecordRow,
  TimelineRecordDetail,
  durationText,
} from "@/components/agents/agent-record-sheet";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDate, formatTime } from "@/lib/format";
import { ACTIVITY_CATEGORY_LABEL, labelOf } from "@/lib/labels";
import { useAgentHistory } from "@/lib/user-queries";
import type { AgentHistoryItem } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

/**
 * 一条时间线（历史 / 事件 / 行动共用同一套形态，避免三处各写一份渲染）。
 *
 * 整行可点开详情（列表里的标题/详情是截断的摘要，完整内容在 `AgentRecordSheet` 里）。
 */
export function TimelineRow({
  item,
  last,
  extra,
  onOpen,
}: {
  item: AgentHistoryItem;
  last: boolean;
  extra?: ReactNode;
  onOpen: () => void;
}) {
  const Icon: ReactNode =
    item.kind === "run" ? <Bot className="size-3" /> : <Zap className="size-3" />;
  const duration = durationText(item.detail.duration_ms);
  return (
    <li>
      <RecordRow onOpen={onOpen} label={item.title}>
        <div className="flex flex-col items-center">
          <span
            className={cn(
              "mt-0.5 rounded-full p-1",
              item.kind === "run"
                ? "bg-secondary text-secondary-foreground"
                : "bg-muted text-muted-foreground",
            )}
          >
            {Icon}
          </span>
          {last ? null : <span className="w-px flex-1 bg-border" />}
        </div>
        <div className="min-w-0 flex-1 pb-2">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="text-sm">{item.title}</span>
            <Badge variant="outline" className="text-[10px] font-normal">
              {labelOf(ACTIVITY_CATEGORY_LABEL, item.category)}
            </Badge>
            {duration ? (
              <span className="text-[11px] tabular-nums text-muted-foreground">
                {duration}
              </span>
            ) : null}
            <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
              {formatDate(item.at)} {formatTime(item.at)}
            </span>
          </div>
          {item.related.length > 0 ? (
            <div className="mt-0.5 flex flex-wrap gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
              {item.related.map((related) => (
                <span key={`${related.type}-${related.value}`}>
                  {related.label} {related.value}
                </span>
              ))}
            </div>
          ) : null}
          {extra}
        </div>
      </RecordRow>
    </li>
  );
}

/** 历史时间线：运行账 + 相关事件，后端分页、时间倒序。 */
export function AgentHistory({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [selected, setSelected] = useState<AgentHistoryItem | null>(null);
  const query = useAgentHistory(agentId, page, pageSize);
  const items = query.data?.items ?? [];
  const pagination = query.data?.pagination;

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <History className="size-4 text-muted-foreground" />
          历史记录
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        {query.isLoading ? (
          <div className="space-y-2">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : query.error ? (
          <p className="py-3 text-sm text-destructive">
            {(query.error as Error).message}
          </p>
        ) : items.length === 0 ? (
          <EmptyState message="还没有记录" />
        ) : (
          <ol>
            {items.map((item, index) => (
              <TimelineRow
                key={`${item.kind}-${item.event_id ?? index}-${item.at}`}
                item={item}
                last={index === items.length - 1}
                onOpen={() => setSelected(item)}
              />
            ))}
          </ol>
        )}
        {pagination && pagination.total > 0 ? (
          <Pagination
            pagination={pagination}
            onChange={setPage}
            onPageSizeChange={(size) => {
              setPageSize(size);
              setPage(1);
            }}
          />
        ) : null}
      </CardContent>

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.title ?? ""}
        time={selected?.at}
        badges={selected ? <RecordBadges item={selected} /> : null}
      >
        {selected ? <TimelineRecordDetail item={selected} /> : null}
      </AgentRecordSheet>
    </Card>
  );
}
