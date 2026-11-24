/**
 * turn 事件流客户端（`GET /api/v1/turns/{batch}/events`）。
 *
 * 为什么不用 EventSource：接口要带 `Authorization: Bearer`，原生 EventSource
 * 不能自定义请求头。这里用 fetch + ReadableStream 手解 SSE，断线用
 * `after_sequence`（Last-Event-ID）续传。
 */
import { API_PREFIX, authHeaders } from "@/lib/api";

export type TurnEventKind =
  | "reset"
  | "delta"
  | "progress"
  /** 结构化消息块：`payload.block`（thinking 是累计全文快照，trade/quote 是卡片） */
  | "block"
  | "done"
  | "error"
  /** 用户请求中断（服务端写）：UI 立刻变「正在中断」，等 listener 落 error 终态 */
  | "cancel"
  | "end";

export interface TurnStreamEvent {
  kind: TurnEventKind;
  sequence: number | null;
  payload: Record<string, unknown>;
}

export interface StreamTurnOptions {
  signal?: AbortSignal;
  /** 已消费到的序号：断线重连只补后面的 */
  afterSequence?: number | null;
  /** 这一轮属于哪个 agent（必填：`/turns/*` 是 agent 通道，没有全局兜底） */
  agentId: number | null;
  onEvent: (event: TurnStreamEvent) => void;
}

function parseChunk(chunk: string): TurnStreamEvent | null {
  let kind: TurnEventKind | null = null;
  let sequence: number | null = null;
  const data: string[] = [];

  for (const rawLine of chunk.split("\n")) {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (!line || line.startsWith(":")) continue; // 心跳 / 注释
    if (line.startsWith("event:")) {
      kind = line.slice(6).trim() as TurnEventKind;
    } else if (line.startsWith("id:")) {
      const parsed = Number(line.slice(3).trim());
      sequence = Number.isFinite(parsed) ? parsed : null;
    } else if (line.startsWith("data:")) {
      data.push(line.slice(5).trimStart());
    }
  }

  if (!kind) return null;
  let payload: Record<string, unknown> = {};
  if (data.length > 0) {
    try {
      const body = JSON.parse(data.join("\n")) as Record<string, unknown>;
      // 服务端 data 是信封 {sequence, kind, payload, source_event_id, created_at}，
      // 业务字段在 body.payload 里；信封缺 payload（如 `end` 的 `{}`）时退化成空对象。
      const inner = body.payload;
      payload =
        inner && typeof inner === "object"
          ? (inner as Record<string, unknown>)
          : body;
      if (sequence === null && typeof body.sequence === "number") {
        sequence = body.sequence;
      }
    } catch {
      payload = {};
    }
  }
  return { kind, sequence, payload };
}

/** 消费一整条 turn 流，直到收到 `end` 或连接断开。 */
export async function streamTurnEvents(
  batchId: string,
  options: StreamTurnOptions
): Promise<void> {
  const query = options.afterSequence
    ? `?after_sequence=${options.afterSequence}`
    : "";
  const response = await fetch(
    `${API_PREFIX}/turns/${encodeURIComponent(batchId)}/events${query}`,
    {
      headers: { Accept: "text/event-stream", ...authHeaders(options.agentId) },
      signal: options.signal,
    }
  );
  if (!response.ok || !response.body) {
    throw new Error(`turn 流连接失败：HTTP ${response.status}`);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let boundary = buffer.indexOf("\n\n");
    while (boundary >= 0) {
      const chunk = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const event = parseChunk(chunk);
      if (event) {
        options.onEvent(event);
        if (event.kind === "end") {
          await reader.cancel();
          return;
        }
      }
      boundary = buffer.indexOf("\n\n");
    }
  }
}