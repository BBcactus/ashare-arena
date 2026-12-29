import type { AgentId } from "@/lib/identity-ids";
/** 详情页后四个分区：事件 / 行动 / 日记 / 记忆。
 *
 * 和后端的四个只读视角一一对应（`docs/my-agent.md` §8）：
 * 事件 = 它被什么打扰；行动 = 每一轮干了什么；日记 = 它写下的判断；记忆 = 它现在记得什么。
 * 四块共用同一个「卡片 + 时间线 + 后端分页」外壳，避免各写一套分页和空态。
 * 列表里的摘要是截断的，点开走 `AgentRecordSheet` 看完整内容（五个列表同一套交互）。
 */
import { useState, type ReactNode } from "react";
import { Activity, BookOpen, Zap } from "lucide-react";

import {
  AgentRecordSheet,
  CopyableId,
  RecordBadges,
  RecordField,
  RecordRow,
  RecordSection,
  TimelineRecordDetail,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import { TimelineRow } from "@/components/agents/agent-history";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDate, formatRatioPct, formatTime } from "@/lib/format";
import { AGENT_OUTPUT_KIND_LABEL, labelOf } from "@/lib/labels";
import { useAgentActions, useAgentEvents, useAgentNotes } from "@/lib/user-queries";
import {
  AGENT_EVENT_CATEGORIES,
  type AgentActionItem,
  type AgentHistoryItem,
  type AgentNoteItem,
} from "@/lib/user-auth";
import type { PaginationMeta } from "@/lib/types";

const PAGE_SIZE = 20;

/** 卡片 + 时间线 + 分页：四块共用（加载 / 错误 / 空态一并收在这里）。 */
function FeedSection<T>({
  title,
  icon,
  items,
  pagination,
  loading,
  error,
  empty,
  renderItem,
  onPage,
}: {
  title: string;
  icon: ReactNode;
  items: T[];
  pagination?: PaginationMeta;
  loading: boolean;
  error: unknown;
  empty: string;
  renderItem: (item: T, index: number) => ReactNode;
  onPage: (next: number) => void;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          {icon}
          {title}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        {loading ? (
          <div className="space-y-2">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : error ? (
          <p className="py-3 text-sm text-destructive">{(error as Error).message}</p>
        ) : items.length === 0 ? (
          <p className="py-3 text-sm text-muted-foreground">{empty}</p>
        ) : (
          <ol>{items.map((item, index) => renderItem(item, index))}</ol>
        )}
        <Pagination pagination={pagination} onChange={onPage} className="mt-2" />
      </CardContent>
    </Card>
  );
}

/** 事件：关于它的 + 投递给它的，可按分类过滤。 */
export function AgentEvents({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [category, setCategory] = useState<string | null>(null);
  const [selected, setSelected] = useState<AgentHistoryItem | null>(null);
  const query = useAgentEvents(agentId, page, PAGE_SIZE, category);
  const items: AgentHistoryItem[] = query.data?.items ?? [];

  const pick = (next: string | null) => {
    setCategory(next);
    setPage(1);
  };

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-1">
        <Button
          size="sm"
          variant={category === null ? "secondary" : "ghost"}
          className="h-7 px-2 text-[11px]"
          onClick={() => pick(null)}
        >
          全部
        </Button>
        {AGENT_EVENT_CATEGORIES.map((item) => (
          <Button
            key={item.value}
            size="sm"
            variant={category === item.value ? "secondary" : "ghost"}
            className="h-7 px-2 text-[11px]"
            onClick={() => pick(item.value)}
          >
            {item.label}
          </Button>
        ))}
      </div>
      <FeedSection
        title="事件"
        icon={<Zap className="size-4 text-muted-foreground" />}
        items={items}
        pagination={query.data?.pagination}
        loading={query.isLoading}
        error={query.error}
        empty="还没有事件。"
        onPage={setPage}
        renderItem={(item, index) => (
          <TimelineRow
            key={`${item.event_id ?? index}-${item.at}`}
            item={item}
            last={index === items.length - 1}
            onOpen={() => setSelected(item)}
          />
        )}
      />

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
    </div>
  );
}

/** 行动：一轮唤醒 = 一条；唤起原因、耗时、结果，以及这一轮的产出。 */
export function AgentActions({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<AgentActionItem | null>(null);
  const query = useAgentActions(agentId, page, PAGE_SIZE);
  const items: AgentActionItem[] = query.data?.items ?? [];

  return (
    <div className="space-y-2">
      <FeedSection
        title="行动"
        icon={<Activity className="size-4 text-muted-foreground" />}
        items={items}
        pagination={query.data?.pagination}
        loading={query.isLoading}
        error={query.error}
        empty="还没有执行记录。"
        onPage={setPage}
        renderItem={(item, index) => (
          <TimelineRow
            key={`${index}-${item.at}`}
            item={item}
            last={index === items.length - 1}
            onOpen={() => setSelected(item)}
            extra={
              item.outputs.length === 0 ? null : (
                <div className="mt-1 flex flex-wrap gap-1">
                  {item.outputs.map((output) => (
                    <Badge
                      key={`${output.kind}-${output.id}`}
                      variant="outline"
                      className="max-w-full truncate text-[10px] font-normal"
                    >
                      {output.title}
                    </Badge>
                  ))}
                </div>
              )
            }
          />
        )}
      />

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.title ?? ""}
        time={selected?.at}
        badges={selected ? <RecordBadges item={selected} /> : null}
      >
        {selected ? (
          <TimelineRecordDetail
            item={selected}
            extra={
              selected.outputs.length === 0 ? null : (
                <RecordSection title={`产出（${selected.outputs.length}）`}>
                  <div className="flex flex-col gap-1">
                    {selected.outputs.map((output) => (
                      <div
                        key={`${output.kind}-${output.id}`}
                        className="flex flex-wrap items-baseline gap-2 rounded-md border px-2 py-1 text-xs"
                      >
                        <span className="text-muted-foreground">
                          {labelOf(AGENT_OUTPUT_KIND_LABEL, output.kind)}
                        </span>
                        <span className="min-w-0 break-words">
                          {output.title}
                        </span>
                        <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
                          {formatRecordTime(output.at)}
                        </span>
                      </div>
                    ))}
                  </div>
                </RecordSection>
              )
            }
          />
        ) : null}
      </AgentRecordSheet>
    </div>
  );
}

/** 日记：`note` 时间倒序，一条 = 一次判断。 */
export function AgentNotes({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<AgentNoteItem | null>(null);
  const query = useAgentNotes(agentId, page, PAGE_SIZE);
  const items: AgentNoteItem[] = query.data?.items ?? [];

  return (
    <div className="space-y-2">
      <FeedSection
        title="日记"
        icon={<BookOpen className="size-4 text-muted-foreground" />}
        items={items}
        pagination={query.data?.pagination}
        loading={query.isLoading}
        error={query.error}
        empty="它还没写下判断。"
        onPage={setPage}
        renderItem={(note, index) => (
          <li
            key={note.note_id}
            className={index === items.length - 1 ? "" : "border-b"}
          >
            <RecordRow
              onOpen={() => setSelected(note)}
              label={note.subject}
              className="py-2"
            >
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <span className="text-sm font-medium">{note.subject}</span>
                  <Badge variant="outline" className="text-[10px] font-normal">
                    置信 {formatRatioPct(note.confidence, 0, false)}
                  </Badge>
                  <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
                    {formatDate(note.created_at)} {formatTime(note.created_at)}
                  </span>
                </div>
                <Markdown className="mt-1 line-clamp-3">{note.claim}</Markdown>
                {note.evidence ? (
                  <p className="mt-1 truncate text-[11px] text-muted-foreground">
                    {note.evidence}
                  </p>
                ) : null}
              </div>
            </RecordRow>
          </li>
        )}
      />

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.subject ?? ""}
        time={selected?.created_at}
        badges={
          selected ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              置信 {formatRatioPct(selected.confidence, 0, false)}
            </Badge>
          ) : null
        }
      >
        {selected ? (
          <>
            <RecordSection title="正文">
              <Markdown>{selected.claim}</Markdown>
            </RecordSection>
            {selected.evidence ? (
              <RecordSection title="证据">
                <Markdown>{selected.evidence}</Markdown>
              </RecordSection>
            ) : null}
            <RecordSection title="基本信息">
              <RecordField label="时间">
                {formatRecordTime(selected.created_at)}
              </RecordField>
              <RecordField label="事实时点">
                {formatRecordTime(selected.as_of)}
              </RecordField>
              <RecordField label="主体">{selected.subject || "—"}</RecordField>
              <RecordField label="置信度">
                {formatRatioPct(selected.confidence, 0, false)}
              </RecordField>
              <CopyableId label="note_id" value={String(selected.note_id)} />
            </RecordSection>
          </>
        ) : null}
      </AgentRecordSheet>
    </div>
  );
}
