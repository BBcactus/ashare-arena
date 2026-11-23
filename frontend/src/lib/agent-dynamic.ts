/**
 * 「动态」的合流规则（纯函数，`node --test` 可单独跑）。
 *
 * 原子是一轮唤醒（run）：一行一轮。日记（note）不再单独成 tab，按时间混进
 * 同一条流水；run 的 outputs 里已经挂了这个 run 落库的 note，所以同一条 note
 * 不能再单独成行，否则一次判断会在列表里出现两遍。
 */
import type { DynamicFilter } from "@/lib/agent-tabs";
import type { AgentActionItem, AgentNoteItem } from "@/lib/user-auth";

export interface DynamicRunRow {
  kind: "run";
  at: string;
  run: AgentActionItem;
}

export interface DynamicNoteRow {
  kind: "note";
  at: string;
  note: AgentNoteItem;
}

export type DynamicRow = DynamicRunRow | DynamicNoteRow;

export interface DynamicDay {
  date: string;
  rows: DynamicRow[];
}

export interface OutputCounts {
  note: number;
  plan: number;
  agenda: number;
}

function outputNoteIds(runs: AgentActionItem[]): Set<string> {
  const ids = new Set<string>();
  for (const run of runs) {
    for (const output of run.outputs) {
      if (output.kind === "note") ids.add(String(output.id));
    }
  }
  return ids;
}

/** run 与 note 合成一条倒序流水；被 run 挂过的 note 不再单独出现。 */
export function mergeDynamicRows(
  runs: AgentActionItem[],
  notes: AgentNoteItem[]
): DynamicRow[] {
  const attached = outputNoteIds(runs);
  const rows: DynamicRow[] = [
    ...runs.map((run): DynamicRunRow => ({ kind: "run", at: run.at, run })),
    ...notes
      .filter((note) => !attached.has(String(note.note_id)))
      .map((note): DynamicNoteRow => ({ kind: "note", at: note.created_at, note })),
  ];
  return rows.sort((a, b) => (a.at === b.at ? 0 : a.at < b.at ? 1 : -1));
}

/** 这一轮为什么醒：后端 `history.py` 把触发事件的标题放在 `detail.trigger_title`。 */
export function runTriggerTitle(run: AgentActionItem): string | null {
  const value = run.detail?.trigger_title;
  return typeof value === "string" && value.trim() ? value : null;
}

/** 行标题：优先「为什么醒」，没有触发原因才退回后端的「执行 · 结果」。 */
export function runTitle(run: AgentActionItem): string {
  return runTriggerTitle(run) ?? run.title;
}

export function outputCounts(run: AgentActionItem): OutputCounts {
  const counts: OutputCounts = { note: 0, plan: 0, agenda: 0 };
  for (const output of run.outputs) counts[output.kind] += 1;
  return counts;
}

/** 一行能放下的产出摘要：`1 条日记 · 2 个议程`。 */
export function outputSummary(counts: OutputCounts): string {
  const parts: string[] = [];
  if (counts.note > 0) parts.push(`${counts.note} 条日记`);
  if (counts.plan > 0) parts.push(`${counts.plan} 个计划`);
  if (counts.agenda > 0) parts.push(`${counts.agenda} 个议程`);
  return parts.length > 0 ? parts.join(" · ") : "没有产出";
}

/**
 * 「异常」：运行失败/超时、被风控挡住，或这一轮由 P0/P1 事件触发。
 * severity 是 0..2（0 最紧急），不能按「大于」判。
 */
export function isAnomaly(run: AgentActionItem): boolean {
  const state = typeof run.detail?.state === "string" ? run.detail.state : "";
  const outcome =
    typeof run.detail?.outcome === "string" ? run.detail.outcome : "";
  return (
    state === "error" ||
    state === "failed" ||
    state === "timeout" ||
    outcome === "blocked" ||
    (run.severity !== null && run.severity !== undefined && run.severity <= 1)
  );
}

export function runMatchesFilter(
  run: AgentActionItem,
  filter: DynamicFilter
): boolean {
  switch (filter) {
    case "all":
      return true;
    case "notes":
      return run.outputs.some((output) => output.kind === "note");
    case "actions":
      return run.detail?.outcome === "acted";
    case "scheduled":
      return run.outputs.some(
        (output) => output.kind === "plan" || output.kind === "agenda"
      );
    case "error":
      return isAnomaly(run);
  }
}

export function filterDynamicRows(
  rows: DynamicRow[],
  filter: DynamicFilter
): DynamicRow[] {
  if (filter === "all") return rows;
  if (filter === "notes") {
    // 独立 note 行本身就是一条判断；run 行则要有判断才留下。
    return rows.filter(
      (row) => row.kind === "note" || runMatchesFilter(row.run, filter)
    );
  }
  return rows.filter(
    (row) => row.kind === "run" && runMatchesFilter(row.run, filter)
  );
}

const BEIJING_DATE = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

/** ISO → 北京时间 `YYYY-MM-DD`（后端时间已带 +08:00，这里兜住别的时区输入）。 */
export function beijingDateKey(iso: string): string {
  const date = new Date(iso);
  // 后端的时间都是合法 ISO；真拿到坏值就归到「未知日期」一组，不猜成今天。
  if (Number.isNaN(date.getTime())) return "未知日期";
  return BEIJING_DATE.format(date);
}

/** 按北京时间日期分组；调用方保证 rows 已倒序。 */
export function groupRowsByDate(rows: DynamicRow[]): DynamicDay[] {
  const days: DynamicDay[] = [];
  for (const row of rows) {
    const date = beijingDateKey(row.at);
    const last = days[days.length - 1];
    if (last && last.date === date) last.rows.push(row);
    else days.push({ date, rows: [row] });
  }
  return days;
}
