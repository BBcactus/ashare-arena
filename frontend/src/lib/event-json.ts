/**
 * 消息正文里的「CLI 原始事件 JSON」识别（item 223）。
 *
 * 背景：老 listener 在 stream 为空时把 `claude -p --output-format stream-json` 的原始
 * stdout 当成了回复正文（4000 字截断后落库），气泡里就是一大段
 * `{"type":"system","subtype":"hook_started","hook_name":"SessionStart:resume",…`。
 * 源头已修（`backend/app/agent/application/content_guard.py` 在物化前折叠），这里是
 * **渲染层兜底**：老数据不删，折叠成一行摘要，点开仍能看原文。
 *
 * 判据（和后端 `cli_event_summary` 一致，别再各写一套）：
 * - 整段正文是单个 JSON 对象，且带 CLI 事件特征：`type=system` / 有 `hook_name` /
 *   是已知 CLI type 且带 `subtype`；
 * - 或者每行都是一个这样的对象（JSONL，一个 turn 里多次事件）；
 * - 或者被 4000 字上限截断的**单行** JSON（老数据形态），长度 ≥ 200 且开头是
 *   `{"type":"…"` —— 太短的半截 JSON 当普通文本，避免误伤。
 *
 * 正常回复里贴 JSON/代码块不能折叠：散文里的 JSON 不以 `{` 开头、或含多行散文，直接放行。
 */

/** CLI（claude / codex / acp）会输出的事件 `type`；普通业务 JSON 的 type 不在此列。 */
export const CLI_EVENT_TYPES = new Set([
  "system",
  "assistant",
  "user",
  "result",
  "stream_event",
  "progress",
  "control_request",
  "control_response",
  "rate_limit_event",
  "tool_use",
  "tool_result",
]);

/** 折叠后的展示信息：`label` 是一行摘要，`raw` 是原文（展开时看）。 */
export interface EventJsonSummary {
  label: string;
  raw: string;
  /** 原文被 4000 字上限截断（老 listener 落库形态） */
  truncated?: boolean;
  /** JSONL 里的事件条数（>1 时才有） */
  count?: number;
}

/** 截断兜底的最小长度：几百字以内不会是真被 4000 字上限截断的事件行。 */
const TRUNCATED_MIN_CHARS = 200;
/** 整行必须以 `{"type":"…"` 开头，避免把散文里的 JSON 当成事件行。 */
const TYPE_AT_START = /^\{\s*"type"\s*:\s*"([A-Za-z_]+)"/;
/** 超长且没有任何空白字符的正文：默认折叠成一行，别撑破气泡。 */
const LONG_TOKEN_MIN_CHARS = 200;

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function textField(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  return typeof value === "string" ? value : "";
}

/** 从截断的原文里抠一个字符串字段（JSON 不完整，parse 不了，只能正则）。 */
function stringField(text: string, key: string): string {
  const match = new RegExp(`"${key}"\\s*:\\s*"([^"\\\\]{0,200})`).exec(text);
  return match?.[1] ?? "";
}

/** 一个 JSON 对象是不是 CLI 事件（判据见文件头）。 */
export function isCliEventRecord(record: unknown): boolean {
  const item = recordOf(record);
  if (!item) return false;
  const type = textField(item, "type");
  if (!type) return false;
  if (type === "system" || textField(item, "hook_name")) return true;
  return CLI_EVENT_TYPES.has(type) && Boolean(textField(item, "subtype"));
}

function eventLabel(record: { type: string; subtype: string; hook_name: string }): string {
  if (record.hook_name) return `系统钩子 ${record.hook_name}`;
  if (record.subtype) return `系统事件 ${record.type}:${record.subtype}`;
  return `系统事件 ${record.type}`;
}

function recordLabel(record: Record<string, unknown>): string {
  return eventLabel({
    type: textField(record, "type"),
    subtype: textField(record, "subtype"),
    hook_name: textField(record, "hook_name"),
  });
}

function truncatedSummary(text: string): EventJsonSummary | null {
  if (text.length < TRUNCATED_MIN_CHARS || text.includes("\n")) return null;
  return truncatedLineSummary(text);
}

/** 单行被截断的事件：只要开头能认出 `{"type":"…"` 且带 subtype/hook_name。 */
function truncatedLineSummary(line: string): EventJsonSummary | null {
  const match = TYPE_AT_START.exec(line);
  if (!match) return null;
  const type = match[1] ?? "";
  const subtype = stringField(line, "subtype");
  const hookName = stringField(line, "hook_name");
  if (type !== "system" && !CLI_EVENT_TYPES.has(type)) return null;
  if (!subtype && !hookName) return null;
  return {
    label: `${eventLabel({ type, subtype, hook_name: hookName })}（原始事件已截断，正文不再展开）`,
    raw: line,
    truncated: true,
  };
}

/**
 * 多行 JSONL：每行一条事件，**只允许最后一行**被 4000 字上限截断——库里那条真实
 * 脏数据（chat_message id=455）就是这样，末行停在 `"mcp_`。
 */
function batchSummary(lines: string[]): EventJsonSummary | null {
  const raw = lines.join("\n");
  let truncatedTail = false;
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index] ?? "";
    const parsed = parseJson(line);
    if (parsed === undefined) {
      const tail = index === lines.length - 1 ? truncatedLineSummary(line) : null;
      if (!tail) return null;
      truncatedTail = true;
      continue;
    }
    if (!isCliEventRecord(parsed)) return null;
  }
  const count = lines.length;
  const label = truncatedTail
    ? `CLI 原始事件 ${count} 条，末条被截断（正文已省略）`
    : `CLI 原始事件 ${count} 条（正文已省略）`;
  return { label, raw, count, ...(truncatedTail ? { truncated: true } : {}) };
}

/**
 * 整段正文就是 CLI 原始事件时返回折叠信息；否则 `null`（照常渲染 markdown）。
 */
export function parseCliEventJson(content: string): EventJsonSummary | null {
  const text = content.trim();
  if (!text.startsWith("{")) return null;

  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  if (lines.length > 1) return batchSummary(lines);

  const single = parseJson(text);
  if (single !== undefined) {
    const record = recordOf(single);
    if (!record || !isCliEventRecord(record)) return null;
    return { label: `${recordLabel(record)}（原始事件已省略）`, raw: text };
  }
  return truncatedSummary(text);
}

/**
 * 超长且无空白的正文（典型的截断 JSON / 一长串 base64）：默认折叠成一行。
 * 混合文本里的长 URL / 长英文单词靠 `overflow-wrap:anywhere` 断行，不在这里折叠——
 * 那会把正常回复也变成折叠条。
 */
export function summarizeLongToken(content: string): EventJsonSummary | null {
  const text = content.trim();
  if (text.length < LONG_TOKEN_MIN_CHARS) return null;
  if (/\s/.test(text)) return null;
  return { label: `超长文本 · ${text.length} 字`, raw: text };
}
