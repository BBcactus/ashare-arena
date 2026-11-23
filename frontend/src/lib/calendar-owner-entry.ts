/**
 * 「给 agent 留一件事」的纯函数：时间换算 + 条目 id 拆解。
 *
 * 后端 `POST /my/agents/{id}/calendar/entries` 只认 `+08:00` 或 UTC 的 `due_at`
 * （见 `backend/app/agent/application/workspace.py` 的 `owner_due_at`）。表单里用的是
 * `<input type="datetime-local">`，它给的是**北京墙上时间**、不带偏移——所以这里补
 * `+08:00`，而不是 `new Date(local).toISOString()`：后者按浏览器系统时区换算，
 * 同一份输入在不同机器上会落成不同时刻（`docs/standards/time.md` §4.2）。
 */

/** 后端 `MAX_OWNER_TITLE_CHARS`。 */
export const OWNER_TITLE_MAX = 40;
/** 后端 `MAX_OWNER_BODY_CHARS`。 */
export const OWNER_BODY_MAX = 2000;

const LOCAL_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/;

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

/** `datetime-local` 的值（北京墙上时间）→ 后端认的 `2026-11-24T09:30:00+08:00`。 */
export function beijingIsoFromLocal(local: string): string {
  const trimmed = local.trim();
  if (!LOCAL_RE.test(trimmed)) throw new Error("时间格式不对");
  return `${trimmed}:00+08:00`;
}

/** `datetime-local` 值里的北京日期 `YYYY-MM-DD`（用于留完跳回那一天）。 */
export function localDay(local: string): string {
  const trimmed = local.trim();
  if (!LOCAL_RE.test(trimmed)) throw new Error("时间格式不对");
  return trimmed.slice(0, 10);
}

/** 北京日期 + 1 天（纯字符串/UTC 分量运算，不经过系统时区）。 */
export function nextDay(day: string): string {
  const [year, month, date] = day.split("-").map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, date + 1));
  return [
    shifted.getUTCFullYear(),
    pad(shifted.getUTCMonth() + 1),
    pad(shifted.getUTCDate()),
  ].join("-");
}

/**
 * 弹窗默认时间：选中的那天 09:30（开盘前）；没选就是明天 09:30。
 * 特意不默认「此刻 +1 小时」：留事项多半是留给下一个交易动作，09:30 才是常见意图。
 */
export function defaultOwnerLocal(day: string | null, today: string): string {
  return `${day ?? nextDay(today)}T09:30`;
}

/** 日历条目 id 是 `agenda:12` 这种「表:主键」；取不到数字返回 null。 */
export function agendaIdOf(entryId: string): number | null {
  const [table, raw] = entryId.split(":");
  if (table !== "agenda" || !raw) return null;
  const id = Number(raw);
  return Number.isInteger(id) && id > 0 ? id : null;
}

/** 这条是不是我自己留的（后端 `created_by` 形如 `owner:2` / `owner:2;nowake`）。 */
export function isOwnerEntry(createdBy: string | null | undefined): boolean {
  return Boolean(createdBy && createdBy.startsWith("owner:"));
}

/** `owner:2;nowake` → 到点不唤醒（agent 自己写的返回 null，交给调用方判断来源）。 */
export function isWakeMuted(createdBy: string | null | undefined): boolean | null {
  if (!isOwnerEntry(createdBy)) return null;
  return Boolean(createdBy && createdBy.endsWith(";nowake"));
}

/** 提交前的本地校验，返回给用户看的一句话；通过返回 null（后端仍会再校验一遍）。 */
export function validateOwnerEntry(input: {
  title: string;
  body?: string;
  local: string;
}): string | null {
  const title = input.title.trim();
  if (!title) return "写一句要它做什么";
  if (title.length > OWNER_TITLE_MAX) return `标题最多 ${OWNER_TITLE_MAX} 字`;
  if ((input.body ?? "").length > OWNER_BODY_MAX) return `正文最多 ${OWNER_BODY_MAX} 字`;
  if (!LOCAL_RE.test(input.local.trim())) return "时间格式不对";
  return null;
}
