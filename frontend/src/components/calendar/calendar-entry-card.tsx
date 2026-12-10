import { StructuredValue } from "@/components/ui/structured-value";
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
import {
  SUMMARY_MAX,
  summarizeEntryText,
  truncateText,
} from "@/lib/calendar-cards";
import {
  agendaIdOf,
  isOwnerEntry,
  isWakeMuted,
} from "@/lib/calendar-owner-entry";
import { useDeleteOwnerEntry } from "@/lib/calendar-queries";
import {
  AGENDA_STATUS_LABEL,
  PLAN_STATUS_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  labelOf,
  formatOrigin,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardTitle,
  CardHeaderRow,
} from "@/components/ui/card";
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
  /** 卡片挪出右栏（如宽屏下的日记）时，标题后面补一句日期，免得看不出是哪天。 */
  headingSuffix?: string;
  /** 外边距 / 断点显隐等，由调用方决定。 */
  className?: string;
}

/** 一类条目一张卡：标题 + 图标 + 计数，默认只看前几条，长文进弹窗。 */
export function CalendarEntryCard({
  group,
  showAgent,
  headingSuffix,
  className,
}: CalendarEntryCardProps) {
  const meta = CARD_META[group.key];
  const Icon = meta.icon;
  const [expanded, setExpanded] = useState(!meta.collapsedByDefault);
  const [showAll, setShowAll] = useState(false);
  const [selected, setSelected] = useState<CalendarEntry | null>(null);

  const visible = showAll ? group.entries : group.entries.slice(0, meta.limit);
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
    <Card
      className={cn(
        "flex flex-col",
        // 内容区到 1200px 封顶，右栏最宽也就 ~520px：lg 起一律单列，别把正文挤成窄条。
        meta.wide && "md:col-span-2 lg:col-span-1",
        className,
      )}
    >
      <CardHeaderRow>
        <CardTitle className="flex min-w-0 items-center gap-2 text-sm">
          <Icon className={cn("size-4 shrink-0", meta.iconClass)} />
          {meta.label}
          {headingSuffix ? (
            <span className="text-[11px] font-normal tabular-nums text-muted-foreground">
              {headingSuffix}
            </span>
          ) : null}
        </CardTitle>
        <Badge
          variant="secondary"
          className="ml-auto px-1.5 py-0 text-[10px] font-medium tabular-nums"
        >
          {group.entries.length}
        </Badge>
      </CardHeaderRow>
      <CardContent className="flex-1">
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
            {list}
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
  const ownerAgendaId =
    entry && isOwnerEntry(entry.created_by) ? agendaIdOf(entry.id) : null;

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
            <ScrollArea className="h-[60vh] pr-3">
              <EntryDetails entry={entry} />
            </ScrollArea>
            {ownerAgendaId ? (
              <div className="flex items-center gap-2">
                {isWakeMuted(entry.created_by) ? (
                  <span className="text-xs text-muted-foreground">
                    到点不唤醒
                  </span>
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

function DetailField({ label, value }: { label: string; value: unknown }) {
  if (value == null || value === "") return null;
  if (typeof value === "object" && Object.keys(value).length === 0) return null;
  return (
    <section className="space-y-1">
      <h4 className="text-xs font-medium text-muted-foreground">{label}</h4>
      <div className="text-sm leading-relaxed">
        <StructuredValue value={value} />
      </div>
    </section>
  );
}

function EntryDetails({ entry }: { entry: CalendarEntry }) {
  const details = entry.details;
  const isPlan = entry.source === "plan";
  const isWake = entry.kind === "wake";
  return (
    <div className="space-y-4">
      <p className="whitespace-pre-wrap break-words text-sm leading-relaxed">
        {entry.title}
      </p>
      {entry.body && entry.body !== entry.title ? (
        <DetailField label={isPlan ? "计划论点" : "正文"} value={entry.body} />
      ) : null}
      {isPlan ? (
        <>
          <DetailField label="状态原因" value={details?.reason} />
          <DetailField label="失效条件" value={details?.invalidations} />
          <DetailField label="依据" value={details?.evidence} />
          <DetailField label="触发条件" value={details?.triggers} />
          <DetailField label="仓位" value={details?.sizing} />
          <DetailField label="止损" value={details?.stop} />
        </>
      ) : null}
      {entry.source === "note" ? (
        <DetailField label="依据" value={details?.evidence} />
      ) : null}
      {entry.source === "agenda_item" ? (
        <DetailField label="结果" value={details?.result} />
      ) : null}
      {isWake ? (
        <>
          <DetailField
            label="结果"
            value={
              details?.outcome
                ? labelOf(WAKE_OUTCOME_LABEL, details.outcome)
                : null
            }
          />
          <DetailField
            label="触发来源"
            value={details?.origin ? formatOrigin(details.origin) : null}
          />
          <DetailField
            label="事件"
            value={details?.event_name || details?.event_type}
          />
          <DetailField label="事件摘要" value={details?.event_summary} />
          <DetailField label="原因" value={details?.reason} />
        </>
      ) : null}
    </div>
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
  /** 日记的标题是短主题、正文在 body 里：列表里标题一行 + 正文开头两行截断，全文点开看。 */
  const noteBody =
    entry.kind === "note" && entry.body && entry.body !== entry.title
      ? entry.body
      : null;
  const summary = noteBody ? truncateText(noteBody, SUMMARY_MAX) : text.summary;
  const hasMore = noteBody ? noteBody.length > SUMMARY_MAX : text.hasMore;
  const openProps = {
    role: "button" as const,
    tabIndex: 0,
    "aria-label": `查看详情：${text.headline || "（无标题）"}`,
    onClick: onOpen,
    onKeyDown: (event: React.KeyboardEvent<HTMLLIElement>) => {
      if (event.target !== event.currentTarget) return;
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        onOpen();
      }
    },
  };

  if (dense) {
    return (
      <li
        {...openProps}
        className="flex cursor-pointer items-center gap-2 rounded-sm hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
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
    <li
      {...openProps}
      className="flex cursor-pointer gap-2 rounded-sm hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <span className="mt-0.5 w-9 shrink-0 text-[11px] leading-5 tabular-nums text-muted-foreground">
        {formatBeijingTime(entry.at)}
      </span>
      <div className="min-w-0 flex-1">
        <p
          className={cn(
            "text-sm font-medium leading-snug",
            noteBody ? "truncate" : "break-words",
          )}
        >
          {text.headline || "（无标题）"}
        </p>
        {summary ? (
          <p className="mt-0.5 line-clamp-2 break-words text-xs leading-relaxed text-muted-foreground">
            {summary}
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
              onClick={(event) => event.stopPropagation()}
              className="max-w-32 truncate hover:underline"
            >
              {entry.agent_name}
            </Link>
          ) : null}
          {hasMore ? (
            <Button
              type="button"
              variant="link"
              size="sm"
              className="h-auto p-0 text-[11px] font-normal"
              onClick={(event) => {
                event.stopPropagation();
                onOpen();
              }}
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
