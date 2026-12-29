/**
 * turn 事件流的**状态归约**（纯函数，不碰 React / fetch，可直接单测）。
 *
 * 事件流是「一轮对话」的唯一实时来源：listener 把 CLI 输出翻成 `kind` 有序写库，
 * 服务端按 sequence 回放 + live tail（`docs/agent-bridge.md`）。这里只负责
 * 「一条事件进来，状态怎么变」，网络部分在 `turn-stream.ts`。
 *
 * 归约的硬口径（照调研报告 §3.2 的 schema，改字段先改那里）：
 * - `text` / 旧 `delta`：追加；
 * - `thinking`：`mode=delta` 拼接、`mode=snapshot` 整段替换；同一 `source_event_id`
 *   重复到达只算一次（断线重连续传会重放，不能拼两遍）；
 * - `tool_call` / `tool_result`：按 `call_id` 配成**一张卡**，后到的字段覆盖先到的，
 *   `tool_call` 允许二次补发 `input`（claude 先 start 再 delta）；
 * - `usage`：轮内累计值，整体替换不相加；`measured=false` 表示 CLI 没报数，
 *   展示时不能写成 0；
 * - 认不出的 `kind`：留一行原始摘要（`unknown`），不静默丢、不白屏。
 */
import type { MessageBlock } from "./agent-types.ts";
import { parseMessageBlocks } from "./agent-types.ts";
import { parseMessageFailure, type MessageFailure } from "./chat-failure.ts";

export type TurnEventKind =
  | "reset"
  | "delta"
  /** 新协议里的增量文本（与 `delta` 同义，两个都收） */
  | "text"
  | "thinking"
  | "tool_call"
  | "tool_result"
  | "usage"
  | "progress"
  /** 结构化消息块：`payload.block`（trade / quote 卡片，旧协议） */
  | "block"
  | "done"
  | "error"
  /** 用户请求中断（服务端写）：UI 立刻变「正在中断」，等 listener 落 error 终态 */
  | "cancel"
  | "end";

export interface TurnStreamEvent {
  kind: TurnEventKind | string;
  sequence: number | null;
  /** 服务端幂等键（`{run_id}:{kind}:{native_id}`）：重连重放时靠它去重 */
  sourceEventId: string | null;
  payload: Record<string, unknown>;
}

export type ToolCallStatus = "pending" | "running" | "ok" | "error";

/** 一张工具卡：`tool_call` 建卡，`tool_result` 填结果（按 `call_id` 配对）。 */
export interface TurnToolCard {
  callId: string;
  /** 工具名：`Read` / `order_place` / MCP 的 `server.tool` */
  name: string;
  provider: string | null;
  /** 适配器给的人话标题（ACP `title`），没有就退回 `name` */
  title: string | null;
  /** `read` / `write` / `exec` / `mcp` / `other`：只影响图标，不参与配对 */
  kind: string | null;
  input: unknown;
  status: ToolCallStatus;
  /** 结果正文（`tool_result.content` 收成纯文本；未到为 null → 显示「运行中」） */
  content: string | null;
  truncated: boolean;
  bytes: number | null;
  /** 结果里带的结构化卡片（trade / quote） */
  blocks: MessageBlock[];
  mcp: { server: string; tool: string } | null;
  /** 结论缺失：轮次结束时仍没等到结果（不是失败，是没回传） */
  unreported: boolean;
}

/** 一轮的用量（`usage` 事件 / `done.payload.usage`）。 */
export interface TurnUsage {
  inputTokens: number | null;
  outputTokens: number | null;
  cacheReadTokens: number | null;
  cacheWriteTokens: number | null;
  costUsd: number | null;
  /** `false` = CLI 没报用量，展示不能写成 0 */
  measured: boolean;
  source: string | null;
  model: string | null;
  /** 上下文额度（ACP `usage_update` 只给这个，分项在 `_meta.quota.token_count`） */
  quotaUsed: number | null;
  quotaSize: number | null;
}

/** 认不出的 kind：折一行原始摘要，展开看原文。 */
export interface UnknownTurnEvent {
  kind: string;
  sequence: number | null;
  payload: Record<string, unknown>;
}

export type TurnStreamStatus =
  | "idle"
  | "streaming"
  | "cancelling"
  | "done"
  | "error";

export interface TurnStreamState {
  /** 这份状态属于哪个 batch：换 batch 的瞬间 effect 还没重跑，靠它挡住上一轮的终态 */
  batchId: string | null;
  text: string;
  /** 思考全文（delta 拼接 / snapshot 覆盖），默认折叠展示 */
  thinking: string;
  /** 思考内容已被服务端隐去（只有长度没有正文） */
  thinkingRedacted: boolean;
  progress: string | null;
  /** 旧 `block` 协议的结构化卡片（thinking 已归到 `thinking` 字段） */
  blocks: MessageBlock[];
  tools: TurnToolCard[];
  usage: TurnUsage | null;
  unknown: UnknownTurnEvent[];
  status: TurnStreamStatus;
  error: string | null;
  /** 当前错误的结构化口径（错误类别 / 是否已提交 / 结果是否不确定） */
  failure: MessageFailure | null;
  /** 用户已点中断、等 listener 收尾（UI 别让人重复点） */
  cancelRequested: boolean;
  /** 本轮开跑时间戳（ms）：状态条显示已等待多久 */
  startedAt: number | null;
  /** 最近一次收到事件的时刻（ms）：判定「卡住」用 */
  lastEventAt: number | null;
  /** listener 报的中断（cancelled 事件，不一定来自用户操作） */
  cancelled: boolean;
  /** listener 报的「CLI 无输出超时」：与中断分开，文案别混 */
  timedOut: boolean;
  /** done 事件标记：本轮被中断但已保留部分正文 */
  partial: boolean;
  /** 已消费的幂等键：thinking delta / 未知 kind 重复到达只算一次 */
  seen: ReadonlySet<string>;
}

export const IDLE_TURN: TurnStreamState = {
  batchId: null,
  text: "",
  thinking: "",
  thinkingRedacted: false,
  progress: null,
  blocks: [],
  tools: [],
  usage: null,
  unknown: [],
  status: "idle",
  error: null,
  failure: null,
  cancelRequested: false,
  startedAt: null,
  lastEventAt: null,
  cancelled: false,
  timedOut: false,
  partial: false,
  seen: new Set<string>(),
};

/** 一轮开始：订阅挂上来的那一刻（`startedAt` 从这算，等待时长才对得上）。 */
export function createTurnState(batchId: string, at: number): TurnStreamState {
  return {
    ...IDLE_TURN,
    batchId,
    status: "streaming",
    startedAt: at,
    lastEventAt: at,
  };
}

/* ---------------------------------------------------------------- 小工具 */

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function numberOrNull(value: unknown): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function stringOrNull(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function clampLine(text: string, max: number): string {
  const oneLine = text.replace(/\s+/g, " ").trim();
  return oneLine.length > max ? `${oneLine.slice(0, max - 1)}…` : oneLine;
}

/** 幂等键：优先服务端 `source_event_id`，没有就退回 sequence。 */
function dedupeKey(event: TurnStreamEvent): string | null {
  if (event.sourceEventId) return event.sourceEventId;
  return event.sequence != null ? `seq:${event.sequence}` : null;
}

function remember(
  seen: ReadonlySet<string>,
  key: string | null
): ReadonlySet<string> {
  // 一轮的事件条数有上限（listener 侧节流 + 服务端分页），整轮留一份不担心撑爆
  return key ? new Set(seen).add(key) : seen;
}

/** 工具卡的配对键：ACP `toolCallId` / 各家 `call_id` / `tool_use_id` 都收。 */
export function toolCallIdOf(payload: Record<string, unknown>): string | null {
  for (const key of ["call_id", "tool_call_id", "tool_use_id", "id"]) {
    const value = payload[key];
    if (typeof value === "string" && value) return value;
    if (typeof value === "number") return String(value);
  }
  return null;
}

function toolStatusOf(value: unknown): ToolCallStatus | null {
  if (typeof value !== "string") return null;
  switch (value.toLowerCase()) {
    case "pending":
    case "queued":
      return "pending";
    case "running":
    case "in_progress":
    case "in-progress":
    case "started":
      return "running";
    case "ok":
    case "completed":
    case "complete":
    case "success":
    case "done":
      return "ok";
    case "error":
    case "failed":
    case "failure":
      return "error";
    default:
      return null;
  }
}

function blankToolCard(callId: string): TurnToolCard {
  return {
    callId,
    name: "",
    provider: null,
    title: null,
    kind: null,
    input: undefined,
    status: "pending",
    content: null,
    truncated: false,
    bytes: null,
    blocks: [],
    mcp: null,
    unreported: false,
  };
}

/**
 * 轮次终态兜底：一轮结束了，还在转圈的工具卡一律收成「未回传」。
 *
 * 服务端会在 done/error 之前补一条 `tool_result(unreported: true)`（`turns.py`），正常链路
 * 到这里已经没有 pending；这里兜住两件事——刷新回来读到的是旧数据、或别的 adapter 又丢帧。
 * 状态给 `error` 而不是 `ok`：没见过结果就不能算成功。
 */
export function closeOpenToolCards(tools: TurnToolCard[]): TurnToolCard[] {
  if (!tools.some((item) => item.status === "pending" || item.status === "running")) {
    return tools;
  }
  return tools.map((item) =>
    item.status === "pending" || item.status === "running"
      ? { ...item, status: "error" as const, unreported: true }
      : item
  );
}

function mcpOf(value: unknown): { server: string; tool: string } | null {
  const record = recordOf(value);
  if (!record) return null;
  const server = stringOrNull(record.server);
  const tool = stringOrNull(record.tool);
  return server && tool ? { server, tool } : null;
}

/** 按 `call_id` 合并一张卡：新字段覆盖旧字段，没带的保留（`input` 二次补发）。 */
function mergeToolCard(
  tools: TurnToolCard[],
  callId: string,
  patch: Partial<TurnToolCard>
): TurnToolCard[] {
  const index = tools.findIndex((item) => item.callId === callId);
  const base = index >= 0 ? tools[index] : blankToolCard(callId);
  const merged: TurnToolCard = { ...base };
  for (const [key, value] of Object.entries(patch)) {
    if (value !== undefined) {
      (merged as unknown as Record<string, unknown>)[key] = value;
    }
  }
  if (index < 0) return [...tools, merged];
  const next = [...tools];
  next[index] = merged;
  return next;
}

/* ------------------------------------------------------------ 字段解析 */

/** 结果正文：ACP 的 `content` 是 content block 数组，收成纯文本。 */
export function toolResultText(payload: Record<string, unknown>): string | null {
  const content = payload.content;
  // 空串当「没结果」：卡片那边要能落到「无输出」，不能撑一个空 pre
  if (typeof content === "string") return content.trim() ? content : null;
  if (Array.isArray(content)) {
    const parts = content
      .map((item) => {
        if (typeof item === "string") return item;
        const record = recordOf(item);
        if (!record) return item == null ? "" : String(item);
        if (typeof record.text === "string") return record.text;
        if (typeof record.content === "string") return record.content;
        try {
          return JSON.stringify(record, null, 2);
        } catch {
          return "";
        }
      })
      .filter((part) => part.trim().length > 0);
    return parts.length ? parts.join("\n") : null;
  }
  const record = recordOf(content);
  if (record) {
    try {
      return JSON.stringify(record, null, 2);
    } catch {
      return null;
    }
  }
  return stringOrNull(payload.text);
}

/** 入参全文（展开后展示）：字符串原样，其余美化 JSON。 */
export function toolInputText(input: unknown): string | null {
  if (input == null) return null;
  if (typeof input === "string") return input;
  try {
    return JSON.stringify(input, null, 2);
  } catch {
    return null;
  }
}

/** 关键参数摘要：卡片标题那一行（`Read · src/lib/x.ts` 的后半截）。 */
const SUMMARY_KEYS = [
  "command",
  "file_path",
  "path",
  "pattern",
  "query",
  "url",
  "code",
  "symbol",
  "tool",
  "name",
  "prompt",
  "description",
  "order_id",
  "text",
];

export function toolCallSummary(input: unknown): string | null {
  if (input == null) return null;
  if (typeof input === "string") return clampLine(input, 120);
  if (typeof input === "number" || typeof input === "boolean") {
    return String(input);
  }
  const record = recordOf(input);
  if (!record) return null;
  for (const key of SUMMARY_KEYS) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) {
      return clampLine(value, 120);
    }
    if (typeof value === "number" || typeof value === "boolean") {
      return String(value);
    }
  }
  for (const [key, value] of Object.entries(record)) {
    if (
      typeof value === "string" ||
      typeof value === "number" ||
      typeof value === "boolean"
    ) {
      return clampLine(`${key}=${value}`, 120);
    }
  }
  return null;
}

/** 工具卡的一行摘要：同一轮的工具调用合并成组时，组头显示的就是这些。 */
export interface ToolCallGroupSummary {
  /** 这一轮一共几个工具调用 */
  count: number;
  /** 按首次出现顺序统计的工具名与次数 */
  byName: Array<{ name: string; count: number }>;
  /** `ToolSearch×6 Terminal×5 …`（超过 `maxNames` 截断，保留出现顺序） */
  names: string;
  /** 正在跑（含 pending）的工具名，多个取最后一个；全跑完为 null */
  runningTool: string | null;
  /** 组整体状态：有在跑 → running，否则有失败 → error，否则 ok */
  status: ToolCallStatus;
  errorCount: number;
}

/** 卡片上显示的工具名：适配器给的人话标题优先，再退回 name / MCP tool / 占位。 */
function toolDisplayName(card: TurnToolCard): string {
  return card.title || card.name || card.mcp?.tool || "工具调用";
}

/**
 * 把同一轮的工具卡压成一行摘要（纯函数）。
 *
 * 组头要同时回答三件事：一共几个、都是些什么、现在还在跑哪个——名字按首次出现排序，
 * 数量取前 `maxNames` 个，剩下的用「…」收掉（点开看明细）。
 */
export function summarizeToolCalls(
  tools: TurnToolCard[],
  maxNames = 3
): ToolCallGroupSummary {
  const counts = new Map<string, number>();
  for (const card of tools) {
    const name = toolDisplayName(card);
    counts.set(name, (counts.get(name) ?? 0) + 1);
  }
  const byName = Array.from(counts, ([name, count]) => ({ name, count }));
  const limit = Math.max(1, maxNames);
  const shown = byName.slice(0, limit);
  const names =
    shown.map((item) => `${item.name}×${item.count}`).join(" ") +
    (byName.length > shown.length ? " …" : "");

  let runningTool: string | null = null;
  let errorCount = 0;
  for (const card of tools) {
    if (card.status === "pending" || card.status === "running") {
      // 同一轮可能并发多个工具：组头只留最后一个开始跑的，够用来表示「还在动」
      runningTool = toolDisplayName(card);
    } else if (card.status === "error") {
      errorCount += 1;
    }
  }

  const status: ToolCallStatus =
    runningTool !== null ? "running" : errorCount > 0 ? "error" : "ok";
  return { count: tools.length, byName, names, runningTool, status, errorCount };
}

/** `usage` 事件：扁平字段优先，ACP 的 `_meta.quota` 兜底。 */
export function parseTurnUsage(payload: Record<string, unknown>): TurnUsage {
  const meta = recordOf(payload._meta) ?? recordOf(payload.meta);
  const quota =
    recordOf(payload.quota) ?? (meta ? recordOf(meta.quota) : null);
  const tokenCount = recordOf(quota?.token_count ?? quota?.tokenCount);
  return {
    inputTokens:
      numberOrNull(payload.input_tokens) ?? numberOrNull(tokenCount?.inputTokens),
    outputTokens:
      numberOrNull(payload.output_tokens) ??
      numberOrNull(tokenCount?.outputTokens),
    cacheReadTokens:
      numberOrNull(payload.cache_read_tokens) ??
      numberOrNull(tokenCount?.cachedInputTokens),
    cacheWriteTokens:
      numberOrNull(payload.cache_write_tokens) ??
      numberOrNull(tokenCount?.cachedWriteTokens),
    costUsd: numberOrNull(payload.cost_usd) ?? numberOrNull(quota?.cost),
    measured: payload.measured !== false,
    source: stringOrNull(payload.source),
    model: stringOrNull(payload.model),
    quotaUsed: numberOrNull(quota?.used),
    quotaSize: numberOrNull(quota?.size),
  };
}

/** 用量有没有东西可展示（没有就别占一行）。 */
export function hasUsage(usage: TurnUsage | null): usage is TurnUsage {
  if (!usage) return false;
  return (
    usage.inputTokens != null ||
    usage.outputTokens != null ||
    usage.cacheReadTokens != null ||
    usage.cacheWriteTokens != null ||
    usage.quotaSize != null
  );
}

/** 进度提示：`phase` 翻成人话，`message` 优先（listener 自己写的更贴切）。 */
const PHASE_LABEL: Record<string, string> = {
  queued: "排队中…",
  claimed: "已领取",
  thinking: "思考中…",
  tool: "调用工具…",
  waiting: "等待中…",
  retry: "重试中…",
};

export function progressLabel(payload: Record<string, unknown>): string | null {
  const message = stringOrNull(payload.message);
  if (message) return message;
  const phase = stringOrNull(payload.phase);
  if (!phase) return null;
  return PHASE_LABEL[phase] ?? phase;
}

/** 折叠时的标题：流式中「思考中…」，结束后「思考（N 字）」。 */
export function thinkingSummary(text: string, streaming: boolean): string {
  if (streaming) return "思考中…";
  return `思考（${text.length} 字）`;
}

/** 未知事件的一行摘要：压成一行、限长，展开才看全文。 */
export function unknownEventSummary(payload: Record<string, unknown>): string {
  try {
    const json = JSON.stringify(payload);
    return json && json !== "{}" ? clampLine(json, 100) : "";
  } catch {
    return "";
  }
}

/** 数字千分位（`18420` → `18,420`）：不依赖 locale，服务端渲染/浏览器一致。 */
export function formatTokenCount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "--";
  return String(Math.round(value)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/* ---------------------------------------------------------------- 归约 */

/** 旧 `block` 协议：thinking 收进 `thinking`（快照），其余按 tool_use_id 去重。 */
function mergeLegacyBlock(
  state: TurnStreamState,
  raw: unknown
): TurnStreamState {
  const [block] = parseMessageBlocks(raw);
  if (!block) return state;
  if (block.type === "thinking") {
    return { ...state, thinking: String(block.text ?? "") };
  }
  const key =
    block.tool_use_id ||
    `${block.type}:${"order_id" in block ? (block.order_id ?? "") : ""}:${
      block.code
    }:${block.as_of ?? ""}`;
  const exists = state.blocks.some((item) => {
    if (item.type !== block.type) return false;
    const itemKey =
      item.tool_use_id ||
      `${item.type}:${"order_id" in item ? (item.order_id ?? "") : ""}:${
        item.code
      }:${item.as_of ?? ""}`;
    return itemKey === key;
  });
  return exists ? state : { ...state, blocks: [...state.blocks, block] };
}

/**
 * 一条事件 → 新状态。纯函数：同一输入永远同一输出，`at` 由调用方给（测得出）。
 */
export function applyTurnEvent(
  prev: TurnStreamState,
  event: TurnStreamEvent,
  at: number
): TurnStreamState {
  const payload = event.payload ?? {};

  switch (event.kind) {
    case "reset":
      return {
        ...IDLE_TURN,
        batchId: prev.batchId,
        status: prev.cancelRequested ? "cancelling" : "streaming",
        startedAt: prev.startedAt,
        lastEventAt: at,
      };

    case "text":
    case "delta": {
      const chunk = typeof payload.text === "string" ? payload.text : "";
      return chunk
        ? { ...prev, text: prev.text + chunk, lastEventAt: at }
        : { ...prev, lastEventAt: at };
    }

    case "thinking": {
      const text = typeof payload.text === "string" ? payload.text : "";
      const redacted = payload.redacted === true;
      if (payload.mode === "snapshot") {
        // 快照整段替换：重复到达结果一致，天然幂等
        return {
          ...prev,
          thinking: text,
          thinkingRedacted: redacted,
          lastEventAt: at,
        };
      }
      const key = dedupeKey(event);
      if (key && prev.seen.has(key)) return prev;
      return {
        ...prev,
        thinking: prev.thinking + text,
        thinkingRedacted: redacted,
        lastEventAt: at,
        seen: remember(prev.seen, key),
      };
    }

    case "tool_call": {
      const callId = toolCallIdOf(payload);
      if (!callId) return { ...prev, lastEventAt: at };
      const tools = mergeToolCard(prev.tools, callId, {
        name: stringOrNull(payload.name) ?? undefined,
        provider: stringOrNull(payload.provider) ?? undefined,
        title: stringOrNull(payload.title) ?? undefined,
        kind: stringOrNull(payload.kind) ?? undefined,
        // 二次补发的 input 覆盖旧值；这次没带就保留
        input: payload.input,
        status: toolStatusOf(payload.status) ?? undefined,
        mcp: mcpOf(payload.mcp) ?? undefined,
      });
      // 终态之后才到的卡（乱序 / 迟到的 tool_call）：直接收尾，不能再转圈
      const closed = prev.status === "done" || prev.status === "error";
      return { ...prev, tools: closed ? closeOpenToolCards(tools) : tools, lastEventAt: at };
    }

    case "tool_result": {
      const callId = toolCallIdOf(payload);
      if (!callId) return { ...prev, lastEventAt: at };
      const blocks = parseMessageBlocks(payload.blocks);
      return {
        ...prev,
        tools: mergeToolCard(prev.tools, callId, {
          name: stringOrNull(payload.name) ?? undefined,
          status: toolStatusOf(payload.status) === "error" ? "error" : "ok",
          // 服务端收尾补的终态带这个标记：卡可以关，但不写成功
          unreported: payload.unreported === true,
          content: toolResultText(payload) ?? undefined,
          truncated: payload.truncated === true,
          bytes: numberOrNull(payload.bytes) ?? undefined,
          // 结果自带整份卡片：重复到达时替换而不是追加
          blocks: blocks.length ? blocks : undefined,
        }),
        lastEventAt: at,
      };
    }

    case "usage":
      return { ...prev, usage: parseTurnUsage(payload), lastEventAt: at };

    case "progress": {
      const label = progressLabel(payload);
      return { ...prev, progress: label, lastEventAt: at };
    }

    case "block":
      return { ...mergeLegacyBlock(prev, payload.block), lastEventAt: at };

    case "cancel":
      return {
        ...prev,
        progress: "正在中断…",
        status: "cancelling",
        cancelRequested: true,
        lastEventAt: at,
      };

    case "done": {
      const final =
        typeof payload.text === "string" && payload.text
          ? payload.text
          : prev.text;
      const usage = recordOf(payload.usage);
      return {
        ...prev,
        text: final,
        usage: usage ? parseTurnUsage(usage) : prev.usage,
        progress: null,
        status: "done",
        partial: payload.partial === true,
        tools: closeOpenToolCards(prev.tools),
        lastEventAt: at,
      };
    }

    case "error": {
      const failure = parseMessageFailure(payload) ?? {
        code: "error",
        reason: "执行失败",
        retryable: false,
        prompt_submitted: false,
        uncertain: false,
        cancelled: false,
        timed_out: false,
        stopped: false,
        token_cutoff: false,
      };
      return {
        ...prev,
        progress: null,
        status: "error",
        error: failure.reason,
        failure,
        cancelled: failure.cancelled,
        timedOut: failure.timed_out,
        tools: closeOpenToolCards(prev.tools),
        lastEventAt: at,
      };
    }

    case "end":
      return prev;

    default: {
      // 未知 kind：留一行原始摘要（可展开），不能白屏也不能静默丢
      const key = dedupeKey(event);
      if (key && prev.seen.has(key)) return prev;
      return {
        ...prev,
        unknown: [
          ...prev.unknown,
          {
            kind: String(event.kind),
            sequence: event.sequence,
            payload,
          },
        ],
        lastEventAt: at,
        seen: remember(prev.seen, key),
      };
    }
  }
}
