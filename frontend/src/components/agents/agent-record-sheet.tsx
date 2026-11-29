/**
 * 五个列表（事件 / 行动 / 日记 / 记忆 / 历史记录）共用的「点开看完整内容」抽屉。
 *
 * 列表一行只放得下摘要（`truncate` 是 CSS 截断，数据本身是完整的），
 * 所以详情统一收在这里：`RecordRow` 负责「整行可点 + 键盘可达」，
 * `AgentRecordSheet` 负责抽屉外壳，正文由各 tab 用 `RecordSection` / `RecordField` / `JsonBlock` 拼。
 *
 * 为什么不各写一个 Dialog：五个列表的行形态会一起演进（加字段、加跳转），
 * 复制五份后改一处漏四处；共用一份才能保证「点开的样子」到处一致。
 */
import type { KeyboardEvent, MouseEvent, ReactNode } from "react";
import { ChevronRight } from "lucide-react";

import { Badge, chipClass } from "@/components/ui/badge";
import { CopyButton } from "@/components/ui/copy-button";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { eventTypeLabel } from "@/lib/event-catalog";
import { formatDate, formatTime } from "@/lib/format";
import {
  ACCESS_LEVEL_LABEL,
  ACTIVITY_CATEGORY_LABEL,
  EVENT_SUBJECT_LABEL,
  RUN_STATE_LABEL,
  SEVERITY_LABEL,
  WAKE_OUTCOME_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import type { AgentHistoryItem } from "@/lib/user-auth";
import { cn } from "@/lib/utils";

/** 行内自带的交互元素：点它们是在用自己的行为，不该顺带弹详情。 */
const ROW_INTERACTIVE_SELECTOR = "a,button,input,select,textarea,[data-row-action]";

/**
 * 时间统一按北京时间展示。
 *
 * 后端的 ISO 已经带 `+08:00`，直接切字符串（`formatDate`/`formatTime` 的口径）
 * 就不会被浏览器本地时区再偏移一次；只有日期没有时刻的字段（如计划到期日）不补 `-`。
 */
export function formatRecordTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  return iso.length >= 16 ? `${formatDate(iso)} ${formatTime(iso)}` : formatDate(iso);
}

/** 耗时：毫秒 → 人读得懂的一小段；跑不完的运行没有 `ended_at`，显示为空。 */
export function durationText(ms: unknown): string | null {
  if (typeof ms !== "number" || ms < 0) return null;
  if (ms < 1000) return `${ms}ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  return `${Math.floor(seconds / 60)}m${Math.round(seconds % 60)}s`;
}

/** 可点的列表行：整行 `role="button"`，右侧常驻 chevron 提示「点得开」。 */
export function RecordRow({
  onOpen,
  label,
  actionLabel = "查看详情",
  className,
  trailing,
  expanded,
  children,
}: {
  onOpen: () => void;
  /** 读屏用的行标题（「<标题>，<动作>」）。 */
  label?: string;
  /** 读屏用的行动作；展开行传「展开明细」，默认「查看详情」。 */
  actionLabel?: string;
  className?: string;
  /** 行尾图标；默认 chevron-right。展开行传旋转的 chevron-down。 */
  trailing?: ReactNode;
  /** 展开行的 aria 状态；不传则不渲染 `aria-expanded`。 */
  expanded?: boolean;
  children: ReactNode;
}) {
  const handleClick = (event: MouseEvent<HTMLDivElement>) => {
    const target = event.target as Element | null;
    // 行内按钮/链接自己处理点击（`data-row-action` 给非原生控件的自定义动作留口）
    if (
      target &&
      target !== event.currentTarget &&
      target.closest(ROW_INTERACTIVE_SELECTOR)
    ) {
      return;
    }
    onOpen();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    onOpen();
  };

  return (
    <div
      role="button"
      tabIndex={0}
      aria-label={label ? `${label}，${actionLabel}` : actionLabel}
      aria-expanded={expanded}
      onClick={handleClick}
      onKeyDown={handleKeyDown}
      className={cn(
        "group flex cursor-pointer gap-2 rounded-md px-1.5 py-1 transition-colors",
        "hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
        className
      )}
    >
      {children}
      {trailing ?? (
        <ChevronRight
          aria-hidden
          className="size-3.5 shrink-0 self-start text-muted-foreground/50 transition-colors group-hover:text-foreground"
        />
      )}
    </div>
  );
}

/** 抽屉外壳：标题 = 条目标题，副标题 = 北京时间 + 类别/状态徽章，正文由调用方给。 */
export function AgentRecordSheet({
  open,
  onOpenChange,
  title,
  time,
  timeLabel,
  badges,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  time?: string | null;
  /** 时间前缀（如「到期 」），用来区分「发生时间」和「计划到期」。 */
  timeLabel?: string;
  badges?: ReactNode;
  children: ReactNode;
}) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col p-0 sm:max-w-lg">
        <SheetHeader className="border-b px-5 py-4 pr-12 text-left">
          <SheetTitle className="break-words text-base">{title}</SheetTitle>
          <SheetDescription className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
            <span className="tabular-nums text-muted-foreground">
              {timeLabel}
              {formatRecordTime(time)}
            </span>
            {badges}
          </SheetDescription>
        </SheetHeader>
        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-5 py-4">
          {children}
        </div>
      </SheetContent>
    </Sheet>
  );
}

/** 详情里的一段（小标题 + 若干字段/正文）。 */
export function RecordSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-1.5">
      <h4 className="text-xs font-medium text-muted-foreground">{title}</h4>
      {children}
    </section>
  );
}

/** 一行「标签 + 值」；值允许换行，长 id 不撑破抽屉。 */
export function RecordField({
  label,
  mono,
  children,
}: {
  label: string;
  /** id / code 用等宽字体，和中文正文区分开。 */
  mono?: boolean;
  children: ReactNode;
}) {
  return (
    <div className="flex gap-3 text-sm">
      <span className="w-20 shrink-0 text-xs leading-5 text-muted-foreground">
        {label}
      </span>
      <span
        className={cn(
          "min-w-0 whitespace-pre-wrap break-all leading-5",
          mono && "font-mono text-xs"
        )}
      >
        {children}
      </span>
    </div>
  );
}

/** 完整 JSON（payload / detail / triggers）：保留缩进，长行强制换行不漏字。 */
export function JsonBlock({ value }: { value: unknown }) {
  if (value === null || value === undefined) {
    return <span className="text-sm text-muted-foreground">—</span>;
  }
  return (
    <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-md bg-muted/50 p-3 text-[11px] leading-relaxed">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

/** 可复制的 id（event_id / trace_id / note_id…）：值本身也可选中，复制失败不打扰。 */
export function CopyableId({
  label,
  value,
}: {
  label: string;
  value: string | null | undefined;
}) {
  return (
    <div className="flex items-start gap-3 text-sm">
      <span className="w-20 shrink-0 text-xs leading-5 text-muted-foreground">
        {label}
      </span>
      {value ? (
        <span className="flex min-w-0 items-center gap-1">
          <code className="min-w-0 whitespace-pre-wrap break-all font-mono text-xs leading-5">
            {value}
          </code>
          <CopyButton
            value={value}
            label=""
            size="icon"
            variant="ghost"
            className="size-5 shrink-0"
          />
        </span>
      ) : (
        <span className="text-sm text-muted-foreground">—</span>
      )}
    </div>
  );
}

/** 列表行右侧的类别 / 严重度徽章（事件、行动、历史三条时间线同一口径）。 */
export function RecordBadges({ item }: { item: AgentHistoryItem }) {
  return (
    <>
      <Badge variant="outline" className="text-[10px] font-normal">
        {labelOf(ACTIVITY_CATEGORY_LABEL, item.category)}
      </Badge>
      {item.severity !== null && item.severity !== undefined ? (
        <Badge variant="secondary" className="text-[10px] font-normal">
          {labelOf(SEVERITY_LABEL, String(item.severity))}
        </Badge>
      ) : null}
    </>
  );
}

/**
 * 时间线条目（历史 / 事件 / 行动同构）的完整详情。
 *
 * 字段全部来自 `AgentHistoryItem`（后端 `event_item` / `run_item` 的输出），
 * 拿不到的就是 `—`，不猜、不补默认值。
 */
export function TimelineRecordDetail({
  item,
  extra,
}: {
  item: AgentHistoryItem;
  /** 各 tab 的额外产出（行动 tab 的 outputs）。 */
  extra?: ReactNode;
}) {
  const detail = item.detail ?? {};
  const payload = detail.payload;
  const duration = durationText(detail.duration_ms);
  const text = (key: string): string | null => {
    const value = detail[key];
    return typeof value === "string" && value ? value : null;
  };
  const state = text("state");
  const outcome = text("outcome");
  const access = text("access");
  const origin = text("origin");
  const trigger = text("trigger");
  const triggerTitle = text("trigger_title");
  const result = [
    state ? labelOf(RUN_STATE_LABEL, state) : null,
    outcome ? labelOf(WAKE_OUTCOME_LABEL, outcome) : null,
  ].filter(Boolean);

  return (
    <>
      <RecordSection title="基本信息">
        <RecordField label="时间">{formatRecordTime(item.at)}</RecordField>
        <RecordField label="类别">
          {labelOf(ACTIVITY_CATEGORY_LABEL, item.category)}
        </RecordField>
        {item.event_type ? (
          <RecordField label="事件类型">
            {eventTypeLabel(item.event_type)}
            <span className="ml-1 font-mono text-[11px] text-muted-foreground">
              {item.event_type}
            </span>
          </RecordField>
        ) : null}
        {item.severity !== null && item.severity !== undefined ? (
          <RecordField label="严重度">
            {labelOf(SEVERITY_LABEL, String(item.severity))}
          </RecordField>
        ) : null}
        {result.length > 0 ? (
          <RecordField label="结果">{result.join(" · ")}</RecordField>
        ) : null}
        {duration ? <RecordField label="耗时">{duration}</RecordField> : null}
        {access ? (
          <RecordField label="权限">
            {labelOf(ACCESS_LEVEL_LABEL, access)}
          </RecordField>
        ) : null}
        {origin ? (
          <RecordField label="触发来源">
            {formatOrigin(origin)}
            <span className="ml-1 font-mono text-[11px] text-muted-foreground">
              {origin}
            </span>
          </RecordField>
        ) : null}
        {trigger ? (
          <RecordField label="触发事件">
            {eventTypeLabel(trigger)}
            {triggerTitle ? ` · ${triggerTitle}` : ""}
          </RecordField>
        ) : null}
        <RecordField label="主体">
          {labelOf(EVENT_SUBJECT_LABEL, item.subject.type)}
          <span className="ml-1 font-mono text-[11px] text-muted-foreground">
            {item.subject.id}
          </span>
        </RecordField>
        <CopyableId
          label="event_id"
          value={item.event_id === null ? null : String(item.event_id)}
        />
        <CopyableId label="trace_id" value={item.trace_id} />
      </RecordSection>

      {item.related.length > 0 ? (
        <RecordSection title={`关联对象（${item.related.length}）`}>
          <div className="flex flex-wrap gap-1.5">
            {item.related.map((related) => (
              <span
                key={`${related.type}-${related.value}`}
                className={cn("rounded-full border", chipClass)}
              >
                <span className="text-muted-foreground">{related.label} </span>
                <span className="font-mono">{related.value}</span>
              </span>
            ))}
          </div>
        </RecordSection>
      ) : null}

      {extra}

      {payload !== null &&
      payload !== undefined &&
      typeof payload === "object" &&
      Object.keys(payload).length > 0 ? (
        <RecordSection title="payload">
          <JsonBlock value={payload} />
        </RecordSection>
      ) : null}

      <RecordSection title="完整 detail">
        <JsonBlock value={detail} />
      </RecordSection>
    </>
  );
}
