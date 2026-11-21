/** 详情页后四个分区：事件 / 行动 / 日记 / 记忆。
 *
 * 和后端的四个只读视角一一对应（`docs/my-agent.md` §8）：
 * 事件 = 它被什么打扰；行动 = 每一轮干了什么；日记 = 它写下的判断；记忆 = 它现在记得什么。
 * 四块共用同一个「卡片 + 时间线 + 后端分页」外壳，避免各写一套分页和空态。
 */
import { useState, type ReactNode } from "react";
import { Activity, BookOpen, Brain, Clock, Zap } from "lucide-react";

import { TimelineRow } from "@/components/agents/agent-history";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDate, formatTime } from "@/lib/format";
import {
  useAgentActions,
  useAgentEvents,
  useAgentMemory,
  useAgentNotes,
} from "@/lib/user-queries";
import {
  AGENT_EVENT_CATEGORIES,
  type AgentActionItem,
  type AgentHistoryItem,
  type AgentNoteItem,
} from "@/lib/user-auth";
import type { PaginationMeta } from "@/lib/types";

const PAGE_SIZE = 20;

const PLAN_STATUS_LABEL: Record<string, string> = {
  draft: "草稿",
  active: "生效中",
  triggered: "已触发",
};

const AGENDA_KIND_LABEL: Record<string, string> = {
  plan: "计划",
  risk: "风险",
  review: "复盘",
  research: "研究",
  opportunity: "机会",
};

const AGENDA_STATUS_LABEL: Record<string, string> = {
  pending: "待办",
  due: "到期",
};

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
      <CardHeader className="pb-2">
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
export function AgentEvents({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const [category, setCategory] = useState<string | null>(null);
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
          />
        )}
      />
    </div>
  );
}

/** 行动：一轮唤醒 = 一条；唤起原因、耗时、结果，以及这一轮的产出。 */
export function AgentActions({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const query = useAgentActions(agentId, page, PAGE_SIZE);
  const items: AgentActionItem[] = query.data?.items ?? [];

  return (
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
  );
}

/** 日记：`note` 时间倒序，一条 = 一次判断。 */
export function AgentNotes({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const query = useAgentNotes(agentId, page, PAGE_SIZE);
  const items: AgentNoteItem[] = query.data?.items ?? [];

  return (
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
          className={
            index === items.length - 1 ? "py-2" : "border-b py-2"
          }
        >
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="text-sm font-medium">{note.subject}</span>
            <Badge variant="outline" className="text-[10px] font-normal">
              置信 {(note.confidence * 100).toFixed(0)}%
            </Badge>
            <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
              {formatDate(note.created_at)} {formatTime(note.created_at)}
            </span>
          </div>
          <Markdown className="mt-1">{note.claim}</Markdown>
          {note.evidence ? (
            <p className="mt-1 text-[11px] text-muted-foreground">
              {note.evidence}
            </p>
          ) : null}
        </li>
      )}
    />
  );
}

/** 记忆：当前快照，不是历史——已收尾的计划 / 议程不在这里。 */
export function AgentMemory({ agentId }: { agentId: number }) {
  const query = useAgentMemory(agentId);
  const memory = query.data;

  if (query.isLoading) return <Skeleton className="h-32 w-full" />;
  if (query.error) {
    return (
      <Card>
        <CardContent className="p-4 text-sm text-destructive">
          {(query.error as Error).message}
        </CardContent>
      </Card>
    );
  }
  if (!memory) return null;

  const { desk, plans, agenda, notes } = memory;
  const empty =
    !desk.thesis &&
    desk.watchlist.length === 0 &&
    desk.open_questions.length === 0 &&
    plans.length === 0 &&
    agenda.length === 0 &&
    notes.count === 0;

  return (
    <div className="space-y-2">
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="flex items-center gap-1.5 text-sm">
            <Brain className="size-4 text-muted-foreground" />
            记忆
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          {empty ? (
            <p className="py-3 text-muted-foreground">还没留下任何东西。</p>
          ) : (
            <>
              {desk.thesis ? <Markdown>{desk.thesis}</Markdown> : null}
              {desk.watchlist.length > 0 ? (
                <div className="flex flex-wrap gap-1">
                  {desk.watchlist.map((code) => (
                    <Badge
                      key={code}
                      variant="secondary"
                      className="font-mono text-[10px] font-normal"
                    >
                      {code}
                    </Badge>
                  ))}
                </div>
              ) : null}
              {desk.open_questions.length > 0 ? (
                <ul className="list-disc space-y-0.5 pl-5 text-[13px] text-muted-foreground">
                  {desk.open_questions.map((question) => (
                    <li key={question}>{question}</li>
                  ))}
                </ul>
              ) : null}
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                <span className="flex items-center gap-1">
                  <Clock className="size-3" />
                  {desk.updated_at
                    ? `更新于 ${formatDate(desk.updated_at)} ${formatTime(desk.updated_at)}`
                    : "从未更新"}
                </span>
                <span>上次复盘 {desk.last_review ?? "无"}</span>
                <span>判断 {notes.count} 条</span>
              </div>
            </>
          )}
        </CardContent>
      </Card>

      {plans.length > 0 ? (
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm">活着的计划</CardTitle>
          </CardHeader>
          <CardContent className="space-y-1.5">
            {plans.map((plan) => (
              <div
                key={plan.plan_id}
                className="flex flex-wrap items-baseline gap-2 rounded-md border p-2 text-sm"
              >
                <span className="min-w-0 flex-1 truncate">{plan.thesis}</span>
                <Badge variant="outline" className="text-[10px] font-normal">
                  {PLAN_STATUS_LABEL[plan.status] ?? plan.status}
                </Badge>
                {plan.expiry ? (
                  <span className="text-[11px] tabular-nums text-muted-foreground">
                    {plan.expiry} 到期
                  </span>
                ) : null}
              </div>
            ))}
          </CardContent>
        </Card>
      ) : null}

      {agenda.length > 0 ? (
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-sm">惦记着的事</CardTitle>
          </CardHeader>
          <CardContent className="space-y-1.5">
            {agenda.map((item) => (
              <div
                key={item.agenda_id}
                className="flex flex-wrap items-baseline gap-2 rounded-md border p-2 text-sm"
              >
                <Badge variant="outline" className="text-[10px] font-normal">
                  {AGENDA_KIND_LABEL[item.kind] ?? item.kind}
                </Badge>
                <span className="min-w-0 flex-1 truncate">{item.question}</span>
                <span className="text-[11px] tabular-nums text-muted-foreground">
                  {AGENDA_STATUS_LABEL[item.status] ?? item.status}
                  {item.due_at ? ` · ${formatDate(item.due_at)} ${formatTime(item.due_at)}` : ""}
                </span>
              </div>
            ))}
          </CardContent>
        </Card>
      ) : null}
    </div>
  );
}
