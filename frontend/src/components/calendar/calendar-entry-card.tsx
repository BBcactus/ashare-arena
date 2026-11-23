import { useState } from "react";
import {
  BellRing,
  CalendarClock,
  ChevronDown,
  Megaphone,
  NotebookPen,
  StickyNote,
  Target,
  type LucideIcon,
} from "lucide-react";
import { Link } from "react-router-dom";

import type { CalendarEntry } from "@/lib/calendar-api";
import type { CalendarCardGroup, CalendarCardKey } from "@/lib/calendar-cards";
import { summarizeEntryText, truncateText } from "@/lib/calendar-cards";
import { agendaIdOf, isOwnerEntry, isWakeMuted } from "@/lib/calendar-owner-entry";
import { useDeleteOwnerEntry } from "@/lib/calendar-queries";
import {
  AGENDA_STATUS_LABEL,
  PLAN_STATUS_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ScrollArea } from "@/components/ui/scroll-area";

interface CardMeta {
  label: string;
  icon: LucideIcon;
  /** 图标色沿用月历小圆点，换卡片不换语义。 */
  iconClass: string;
  /** 跨两列（计划 / 唤醒这类需要横向空间的卡）。 */
  wide: boolean;
  /** 默认可见条数。 */
  limit: number;
  /** 唤醒量最大：默认只露一行「共 N 条，展开」。 */
  collapsedByDefault: boolean;
  /** 单行窄密度（唤醒不铺摘要）。 */
  dense: boolean;
}

const CARD_META: Record<CalendarCardKey, CardMeta> = {
  owner_agenda: {
    label: "我留的",
    icon: Megaphone,
    iconClass: "text-violet-500",
    wide: true,
    limit: 3,
    collapsedByDefault: false,
    dense: false,
  },
  plan: {
    label: "计划",
    icon: Target,
    iconClass: "text-primary",
    wide: true,
    limit: 3,
    collapsedByDefault: false,
    dense: false,
  },
  note: {
    label: "日记",
    icon: NotebookPen,
    iconClass: "text-muted-foreground",
    wide: false,
    limit: 3,
    collapsedByDefault: false,
    dense: false,
  },
  agenda: {
    label: "日程",
    icon: CalendarClock,
    iconClass: "text-sky-500",
    wide: false,
    limit: 3,
    collapsedByDefault: false,
    dense: false,
  },
  wake: {
    label: "唤醒",
    icon: BellRing,
    iconClass: "text-amber-500",
    wide: true,
    limit: 5,
    collapsedByDefault: true,
    dense: true,
  },
  memo: {
    label: "备忘",
    icon: StickyNote,
    iconClass: "text-muted-foreground",
    wide: true,
    limit: 3,
    collapsedByDefault: false,
    dense: false,
  },
};

interface CalendarEntryCardProps {
  group: CalendarCardGroup;
  showAgent: boolean;
}

/** 一类条目一张卡：标题 + 图标 + 计数，默认只看前几条，长文进弹窗。 */
export function CalendarEntryCard({ group, showAgent }: CalendarEntryCardProps) {
  const meta = CARD_META[group.key];
  const Icon = meta.icon;
  const [expanded, setExpanded] = useState(!meta.collapsedByDefault);
  const [showAll, setShowAll] = useState(false);
  const [selected, setSelected] = useState<CalendarEntry | null>(null);

  const visible = showAll
    ? group.entries
    : group.entries.slice(0, meta.limit);
  const remaining = group.entries.length - visible.length;

  const list = (
    <ul className={cn(meta.dense ? "space-y-1" : "space-y-2.5")}>
      {visible.map((entry) => (
        <EntryItem
          key={entry.id}
          entry={entry}
          showAgent={showAgent}
          dense={meta.dense}
          onOpen={() => setSelected(entry)}
        />
      ))}
    </ul>
  );

  return (
    <Card className={cn("flex flex-col", meta.wide && "md:col-span-2")}>
      <CardHeader className="flex flex-row items-center gap-2 space-y-0 p-3 pb-2">
        <CardTitle className="flex min-w-0 items-center gap-2 text-sm">
          <Icon className={cn("size-4 shrink-0", meta.iconClass)} />
          {meta.label}
        </CardTitle>
        <Badge
          variant="secondary"
          className="ml-auto px-1.5 py-0 text-[10px] font-medium tabular-nums"
        >
          {group.entries.length}
        </Badge>
      </CardHeader>
      <CardContent className="flex-1 p-3 pt-0">
        {!expanded ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-7 w-full justify-start px-1 text-xs font-normal text-muted-foreground"
            onClick={() => setExpanded(true)}
          >
            共 {group.entries.length} 条，展开
            <ChevronDown className="ml-auto size-3.5" />
          </Button>
        ) : (
          <>
            {showAll && group.entries.length > meta.limit ? (
              <ScrollArea className="max-h-64 pr-2">{list}</ScrollArea>
            ) : (
              list
            )}
            <div className="mt-1.5 flex items-center gap-2">
              {remaining > 0 ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-7 px-1 text-xs font-normal text-muted-foreground"
                  onClick={() => setShowAll(true)}
                >
                  更多 {remaining} 条
                  <ChevronDown className="ml-1 size-3.5" />
                </Button>
              ) : null}
              {meta.collapsedByDefault || showAll ? (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="ml-auto h-7 px-1 text-xs font-normal text-muted-foreground"
                  onClick={() => {
                    setShowAll(false);
                    if (meta.collapsedByDefault) setExpanded(false);
                  }}
                >
                  收起
                </Button>
              ) : null}
            </div>
          </>
        )}
      </CardContent>

      <EntryDetailDialog
        entry={selected}
        cardLabel={meta.label}
        showAgent={showAgent}
        onClose={() => setSelected(null)}
      />
    </Card>
  );
}

/** 长文在弹窗里铺完整原文；列表里只留标题 + 摘要。 */
function EntryDetailDialog({
  entry,
  cardLabel,
  showAgent,
  onClose,
}: {
  entry: CalendarEntry | null;
  cardLabel: string;
  showAgent: boolean;
  onClose: () => void;
}) {
  const remove = useDeleteOwnerEntry();
  // 只有我自己留的能撤：agent 自己写的不归我改（后端 403，这里直接不给按钮）
  const ownerAgendaId = entry && isOwnerEntry(entry.created_by) ? agendaIdOf(entry.id) : null;

  return (
    <Dialog open={entry !== null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-w-xl">
        {entry ? (
          <>
            <DialogHeader>
              <DialogTitle className="pr-6 text-base leading-snug">
                {truncateText(entry.title, 60)}
              </DialogTitle>
              <DialogDescription className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                <span>{cardLabel}</span>
                <span>{formatBeijingTime(entry.at, { date: true })}</span>
                {showAgent && entry.agent_name ? (
                  <span>{entry.agent_name}</span>
                ) : null}
                {statusText(entry) ? <span>{statusText(entry)}</span> : null}
              </DialogDescription>
            </DialogHeader>
            <ScrollArea className="max-h-[60vh] pr-3">
              <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">
                {entry.title}
              </p>
            </ScrollArea>
            {entry.body ? (
              <ScrollArea className="max-h-[40vh] pr-3">
                <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-muted-foreground">
                  {entry.body}
                </p>
              </ScrollArea>
            ) : null}
            {ownerAgendaId ? (
              <div className="flex items-center gap-2">
                {isWakeMuted(entry.created_by) ? (
                  <span className="text-xs text-muted-foreground">到点不唤醒</span>
                ) : null}
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  className="ml-auto"
                  disabled={remove.isPending}
                  onClick={() =>
                    remove.mutate(
                      { agentId: entry.agent_id, agendaId: ownerAgendaId },
                      { onSuccess: onClose },
                    )
                  }
                >
                  撤掉这条
                </Button>
              </div>
            ) : null}
            {remove.error ? (
              <p className="text-xs text-destructive">
                {(remove.error as Error).message}
              </p>
            ) : null}
          </>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}

function EntryItem({
  entry,
  showAgent,
  dense,
  onOpen,
}: {
  entry: CalendarEntry;
  showAgent: boolean;
  dense: boolean;
  onOpen: () => void;
}) {
  const text = summarizeEntryText(entry.title);
  const status = statusText(entry);

  if (dense) {
    return (
      <li className="flex items-center gap-2">
        <span className="w-9 shrink-0 text-[11px] tabular-nums text-muted-foreground">
          {formatBeijingTime(entry.at)}
        </span>
        <span className="min-w-0 flex-1 truncate text-xs">
          {text.headline || "（无标题）"}
        </span>
        {showAgent && entry.agent_name ? (
          <span className="hidden shrink-0 truncate text-[11px] text-muted-foreground sm:inline">
            {entry.agent_name}
          </span>
        ) : null}
      </li>
    );
  }

  return (
    <li className="flex gap-2">
      <span className="mt-0.5 w-9 shrink-0 text-[11px] leading-5 tabular-nums text-muted-foreground">
        {formatBeijingTime(entry.at)}
      </span>
      <div className="min-w-0 flex-1">
        <p className="break-words text-sm font-medium leading-snug">
          {text.headline || "（无标题）"}
        </p>
        {text.summary ? (
          <p className="mt-0.5 line-clamp-2 break-words text-xs leading-relaxed text-muted-foreground">
            {text.summary}
          </p>
        ) : null}
        <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
          {status ? (
            <Badge
              variant="outline"
              className="px-1 py-0 text-[10px] font-normal"
            >
              {status}
            </Badge>
          ) : null}
          {showAgent && entry.agent_name ? (
            <Link
              to={`/me/agents/${entry.agent_id}`}
              className="max-w-32 truncate hover:underline"
            >
              {entry.agent_name}
            </Link>
          ) : null}
          {text.hasMore ? (
            <Button
              type="button"
              variant="link"
              size="sm"
              className="h-auto p-0 text-[11px] font-normal"
              onClick={onOpen}
            >
              查看全文
            </Button>
          ) : null}
        </div>
      </div>
    </li>
  );
}

/** 状态文案：议程用中文状态，唤醒的 outcome/state 各自查表，查不到就原样。 */
function statusText(entry: CalendarEntry): string | null {
  if (!entry.status) return null;
  if (entry.source === "agenda_item") {
    return labelOf(AGENDA_STATUS_LABEL, entry.status);
  }
  if (entry.source === "plan") {
    return labelOf(PLAN_STATUS_LABEL, entry.status);
  }
  if (entry.status in WAKE_OUTCOME_LABEL) {
    return labelOf(WAKE_OUTCOME_LABEL, entry.status);
  }
  if (entry.status in RUN_STATE_LABEL) {
    return labelOf(RUN_STATE_LABEL, entry.status);
  }
  return entry.status;
}
