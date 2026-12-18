/**
 * turn 事件归约的口径测试（`node --test`，纯函数，不碰 React / fetch）。
 *
 * 覆盖的是**协议里写死的语义**，不是实现细节：thinking 的 delta 拼接与 snapshot
 * 替换、同一 `source_event_id` 重放只算一次、tool_call/tool_result 按 `call_id`
 * 配对、usage 整体替换、认不出的 kind 留一行摘要。
 *
 * 加字段先改 `docs/agent-bridge.md` 的 schema，再回来加断言。
 */
import assert from "node:assert/strict";
import test from "node:test";

import type {
  TurnStreamEvent,
  TurnStreamState,
  TurnToolCard,
} from "./turn-events.ts";
import {
  applyTurnEvent,
  createTurnState,
  hasUsage,
  IDLE_TURN,
  parseTurnUsage,
  progressLabel,
  summarizeToolCalls,
  thinkingSummary,
  toolCallSummary,
  toolResultText,
} from "./turn-events.ts";

const STARTED_AT = 1_700_000_000_000;

function started(batchId = "batch-1"): TurnStreamState {
  return createTurnState(batchId, STARTED_AT);
}

function event(
  kind: string,
  payload: Record<string, unknown> = {},
  extra: Partial<TurnStreamEvent> = {}
): TurnStreamEvent {
  return {
    kind,
    sequence: null,
    sourceEventId: null,
    payload,
    ...extra,
  };
}

/** 按顺序喂事件，返回最终状态。 */
function reduce(
  seed: TurnStreamState,
  events: TurnStreamEvent[]
): TurnStreamState {
  return events.reduce(
    (state, item, index) => applyTurnEvent(state, item, STARTED_AT + index),
    seed
  );
}

test("createTurnState：开跑即 streaming，batchId 与时间戳落位", () => {
  const state = started();
  assert.equal(state.batchId, "batch-1");
  assert.equal(state.status, "streaming");
  assert.equal(state.startedAt, STARTED_AT);
  assert.equal(state.text, "");
  assert.deepEqual(state.tools, []);
  assert.deepEqual(state.unknown, []);
});

test("text / 旧 delta 都是追加，reset 清空正文与思考", () => {
  const state = reduce(started(), [
    event("text", { text: "你好" }),
    event("delta", { text: "，世界" }),
    event("thinking", { text: "想一想", mode: "snapshot" }),
    event("reset", {}),
  ]);
  assert.equal(state.text, "");
  assert.equal(state.thinking, "");
  assert.equal(state.status, "streaming");
  // reset 不清 batchId / startedAt：等待时长与归属还属于这一轮
  assert.equal(state.batchId, "batch-1");
  assert.equal(state.startedAt, STARTED_AT);
});

test("thinking mode=delta 增量拼接", () => {
  const state = reduce(started(), [
    event("thinking", { text: "先看", mode: "delta" }, { sequence: 1 }),
    event("thinking", { text: "盘口", mode: "delta" }, { sequence: 2 }),
    event("thinking", { text: "再下单", mode: "delta" }, { sequence: 3 }),
  ]);
  assert.equal(state.thinking, "先看盘口再下单");
  assert.equal(thinkingSummary(state.thinking, true), "思考中…");
  assert.equal(thinkingSummary(state.thinking, false), "思考（7 字）");
});

test("thinking 同一 source_event_id 重放只算一次（delta 幂等）", () => {
  const first = event(
    "thinking",
    { text: "半句", mode: "delta" },
    { sourceEventId: "run-1:thinking:7" }
  );
  const state = reduce(started(), [first, first]);
  assert.equal(state.thinking, "半句");
});

test("thinking mode=snapshot 整段替换，重复到达结果不变", () => {
  const snapshot = event(
    "thinking",
    { text: "完整思考", mode: "snapshot" },
    { sourceEventId: "run-1:thinking:9" }
  );
  const once = reduce(started(), [
    event("thinking", { text: "旧", mode: "delta" }, { sequence: 1 }),
    snapshot,
  ]);
  const twice = reduce(once, [snapshot, snapshot]);
  assert.equal(once.thinking, "完整思考");
  assert.equal(twice.thinking, "完整思考");
});

test("thinking redacted：只有长度没有正文，标记出来不展示空块", () => {
  const state = reduce(started(), [
    event("thinking", { text: "", mode: "snapshot", redacted: true }),
  ]);
  assert.equal(state.thinking, "");
  assert.equal(state.thinkingRedacted, true);
});

test("tool_call / tool_result 按 call_id 配成一张卡", () => {
  const afterCall = reduce(started(), [
    event("tool_call", {
      call_id: "call-1",
      name: "order_place",
      provider: "claude",
      kind: "write",
      input: { code: "600519", side: "buy" },
      status: "running",
      mcp: { server: "arena", tool: "order_place" },
    }),
  ]);
  assert.equal(afterCall.tools.length, 1);
  const [pending] = afterCall.tools;
  assert.equal(pending.callId, "call-1");
  assert.equal(pending.name, "order_place");
  assert.equal(pending.status, "running");
  // 结果未到：没有正文，卡片显示「运行中」
  assert.equal(pending.content, null);
  assert.deepEqual(pending.mcp, { server: "arena", tool: "order_place" });
  assert.equal(toolCallSummary(pending.input), "600519");

  const afterResult = reduce(afterCall, [
    event("tool_result", {
      call_id: "call-1",
      status: "ok",
      content: [{ type: "text", text: "已报 600519 买入 100 股" }],
      bytes: 42,
    }),
  ]);
  assert.equal(afterResult.tools.length, 1, "结果不能新开一张卡");
  const [done] = afterResult.tools;
  assert.equal(done.status, "ok");
  assert.equal(done.content, "已报 600519 买入 100 股");
  assert.equal(done.bytes, 42);
  // 结果没带 name：保留 call 阶段的，不清空
  assert.equal(done.name, "order_place");
});

test("tool_call 二次补发 input 覆盖旧值（先 start 再 delta）", () => {
  const state = reduce(started(), [
    event("tool_call", { call_id: "call-2", name: "Read", status: "running" }),
    event("tool_call", {
      call_id: "call-2",
      input: { file_path: "/tmp/a.md" },
    }),
  ]);
  assert.equal(state.tools.length, 1);
  assert.equal(toolCallSummary(state.tools[0].input), "/tmp/a.md");
  assert.equal(state.tools[0].name, "Read");
});

test("tool_result 失败：status=error，且不把成功文案写进去", () => {
  const state = reduce(started(), [
    event("tool_call", { call_id: "call-3", name: "Bash", status: "running" }),
    event("tool_result", {
      call_id: "call-3",
      status: "error",
      content: "command not found",
    }),
  ]);
  assert.equal(state.tools[0].status, "error");
  assert.equal(state.tools[0].content, "command not found");
});

test("tool_result 自带 blocks：结构化卡片跟着结果走，重复到达替换不追加", () => {
  const call = event("tool_call", {
    call_id: "call-4",
    name: "order_place",
    status: "running",
  });
  const result = event("tool_result", {
    call_id: "call-4",
    status: "ok",
    content: "ok",
    blocks: [
      {
        type: "trade",
        order_id: "o-1",
        code: "600519",
        side: "buy",
        price: 1700,
        qty: 100,
        status: "submitted",
      },
    ],
  });
  const state = reduce(started(), [call, result, result]);
  assert.equal(state.tools.length, 1);
  assert.equal(state.tools[0].blocks.length, 1);
  assert.equal(state.tools[0].blocks[0].type, "trade");
});

test("usage 整体替换不相加，_meta.quota 兜底分项", () => {
  const first = reduce(started(), [
    event("usage", {
      input_tokens: 1200,
      output_tokens: 300,
      cache_read_tokens: 800,
      cache_write_tokens: 0,
      cost_usd: 0.0123,
    }),
  ]);
  assert.equal(first.usage?.inputTokens, 1200);
  assert.equal(first.usage?.outputTokens, 300);
  assert.equal(first.usage?.cacheReadTokens, 800);
  assert.equal(first.usage?.costUsd, 0.0123);
  assert.equal(first.usage?.measured, true);
  assert.ok(hasUsage(first.usage));

  const second = reduce(first, [
    event("usage", {
      _meta: {
        quota: {
          used: 4096,
          size: 200000,
          token_count: {
            inputTokens: 2000,
            outputTokens: 500,
            cachedInputTokens: 1024,
            cachedWriteTokens: 0,
          },
        },
      },
    }),
  ]);
  assert.equal(second.usage?.inputTokens, 2000, "整体替换，不是相加");
  assert.equal(second.usage?.outputTokens, 500);
  assert.equal(second.usage?.cacheReadTokens, 1024);
  assert.equal(second.usage?.quotaUsed, 4096);
  assert.equal(second.usage?.quotaSize, 200000);
});

test("usage measured=false：不把没报的数写成 0", () => {
  const usage = parseTurnUsage({ measured: false, source: "acp" });
  assert.equal(usage.measured, false);
  assert.equal(usage.inputTokens, null);
  assert.equal(usage.outputTokens, null);
  assert.equal(hasUsage(usage), false, "没有可展示的分项就别占一行");
});

test("done.payload.usage 收进用量，正文取 payload.text 兜底", () => {
  const state = reduce(started(), [
    event("text", { text: "半截" }),
    event("done", { text: "完整回复", usage: { input_tokens: 10, output_tokens: 20 } }),
  ]);
  assert.equal(state.text, "完整回复");
  assert.equal(state.usage?.inputTokens, 10);
  assert.equal(state.status, "done");
  assert.equal(state.progress, null);
});

test("done 不带 text 时保留已流出的正文", () => {
  const state = reduce(started(), [
    event("text", { text: "已流出" }),
    event("done", {}),
  ]);
  assert.equal(state.text, "已流出");
});

test("未知 kind 折成一行摘要，同一事件重放只留一行", () => {
  const weird = event(
    "rate_limit",
    { retry_after_s: 3 },
    { sourceEventId: "run-1:rate_limit:1" }
  );
  const state = reduce(started(), [weird, weird]);
  assert.equal(state.unknown.length, 1);
  assert.equal(state.unknown[0].kind, "rate_limit");
  assert.deepEqual(state.unknown[0].payload, { retry_after_s: 3 });
});

test("未知 kind 不污染正文、不改变状态（白屏兜底）", () => {
  const state = reduce(started(), [
    event("text", { text: "正文" }),
    event("brand_new_kind", { foo: "bar" }),
  ]);
  assert.equal(state.text, "正文");
  assert.equal(state.status, "streaming");
  assert.equal(state.unknown.length, 1);
});

test("progress：message 优先，phase 翻人话", () => {
  assert.equal(progressLabel({ message: "正在读盘口" }), "正在读盘口");
  assert.equal(progressLabel({ phase: "waiting" }), "等待中…");
  assert.equal(progressLabel({ phase: "unknown_phase" }), "unknown_phase");
  assert.equal(progressLabel({}), null);
  const state = reduce(started(), [event("progress", { phase: "tool" })]);
  assert.equal(state.progress, "调用工具…");
  // 终态清掉进度：完成后再挂着一句「调用工具…」就是骗人
  const done = reduce(state, [event("done", {})]);
  assert.equal(done.progress, null);
});

test("cancel 先变「正在中断」，error 带 cancelled 落终态", () => {
  const cancelling = reduce(started(), [event("cancel", {})]);
  assert.equal(cancelling.status, "cancelling");
  assert.equal(cancelling.cancelRequested, true);
  assert.equal(cancelling.progress, "正在中断…");

  const failed = reduce(cancelling, [
    event("error", { message: "已中断", cancelled: true }),
  ]);
  assert.equal(failed.status, "error");
  assert.equal(failed.error, "已中断");
  assert.equal(failed.cancelled, true);
  assert.equal(failed.timedOut, false);
});

test("error 的 timed_out 与 cancelled 分开，文案不混", () => {
  const state = reduce(started(), [
    event("error", { message: "无输出超时", timed_out: true }),
  ]);
  assert.equal(state.timedOut, true);
  assert.equal(state.cancelled, false);
});

test("旧 block 协议的 thinking 收进 thinking 字段，trade 卡片去重", () => {
  const trade = {
    type: "trade",
    order_id: "o-1",
    code: "600519",
    side: "buy",
    price: 1700,
    qty: 100,
    status: "submitted",
  };
  const state = reduce(started(), [
    event("block", { block: { type: "thinking", text: "旧思考" } }),
    event("block", { block: trade }),
    event("block", { block: trade }),
  ]);
  assert.equal(state.thinking, "旧思考");
  assert.equal(state.blocks.length, 1);
  assert.equal(state.blocks[0].type, "trade");
});

test("end 事件不动状态（终态已由 done/error 定）", () => {
  const done = reduce(started(), [event("done", { text: "好了" })]);
  const ended = reduce(done, [event("end", {})]);
  assert.equal(ended.status, "done");
  assert.equal(ended.text, "好了");
});

test("done.partial 保留已输出正文并标记部分完成", () => {
  const state = reduce(started(), [
    event("text", { text: "已有正文" }),
    event("done", { partial: true }),
  ]);
  assert.equal(state.status, "done");
  assert.equal(state.partial, true);
  assert.equal(state.text, "已有正文");
  assert.equal(reduce(started(), [event("done", {})]).partial, false);
});

test("IDLE_TURN 不被归约污染（共享常量只读）", () => {
  reduce(IDLE_TURN, [
    event("text", { text: "x" }),
    event("thinking", { text: "y", mode: "delta" }, { sequence: 1 }),
  ]);
  assert.equal(IDLE_TURN.text, "");
  assert.equal(IDLE_TURN.thinking, "");
  assert.equal(IDLE_TURN.seen.size, 0);
});

test("toolResultText 把 ACP content block 数组收成纯文本", () => {
  assert.equal(
    toolResultText({
      content: [
        { type: "text", text: "第一段" },
        { type: "text", text: "第二段" },
      ],
    }),
    "第一段\n第二段"
  );
  assert.equal(toolResultText({ content: "" }), null);
  assert.equal(toolResultText({ text: "兜底" }), "兜底");
});

test("done 时仍没有结果的工具卡收成「未回传」，不再转圈", () => {
  const state = reduce(started(), [
    event("tool_call", {
      call_id: "mcp_startup.1",
      name: "mcp__ashare-arena__startup",
      kind: "mcp",
      status: "pending",
    }),
    event("tool_call", { call_id: "t2", name: "Read", status: "running" }),
    event("tool_result", { call_id: "t2", status: "ok", content: "读完" }),
    event("done", { text: "好了" }),
  ]);

  const [pending, finished] = state.tools;
  assert.equal(pending.status, "error", "没见过结果不能算成功");
  assert.equal(pending.unreported, true);
  assert.equal(finished.status, "ok");
  assert.equal(finished.unreported, false, "正常结果不许被打上未回传");
});

test("服务端补的终态 tool_result 走同一条配对路径，不重复开卡", () => {
  const state = reduce(started(), [
    event("tool_call", { call_id: "call-9", name: "quote", status: "pending" }),
    event("tool_result", {
      call_id: "call-9",
      status: "error",
      unreported: true,
      content: "本轮结束时仍未收到这个工具调用的结果（adapter 未回传）",
    }),
  ]);

  assert.equal(state.tools.length, 1);
  assert.equal(state.tools[0].unreported, true);
  assert.match(state.tools[0].content ?? "", /未收到这个工具调用的结果/);
});

test("迟到结果到达后清除 unreported 标记", () => {
  const closed = reduce(started(), [
    event("tool_call", { call_id: "late", name: "Read", status: "running" }),
    event("error", { message: "已中断（用户取消）" }),
  ]);
  assert.equal(closed.tools[0].unreported, true);

  const after = reduce(closed, [
    event("tool_result", { call_id: "late", status: "ok", content: "补到的结果" }),
  ]);
  assert.equal(after.tools[0].unreported, false);
  assert.equal(after.tools[0].status, "ok");
  assert.equal(after.tools[0].content, "补到的结果");
});

test("终态之后才到的 tool_call 也立即收尾（乱序兜底）", () => {
  const state = reduce(started(), [
    event("done", { text: "好了" }),
    event("tool_call", { call_id: "late-call", name: "quote", status: "pending" }),
  ]);

  assert.equal(state.tools.length, 1);
  assert.equal(state.tools[0].unreported, true);
  assert.equal(state.tools[0].status, "error");
});

/* ------------------------------------------------- 工具调用合并成组 */

function toolCard(
  name: string,
  status: TurnToolCard["status"],
  extra: Partial<TurnToolCard> = {}
): TurnToolCard {
  return {
    callId: `${name}-${status}-${Math.random()}`,
    name,
    provider: null,
    title: null,
    kind: null,
    input: undefined,
    status,
    content: null,
    truncated: false,
    bytes: null,
    blocks: [],
    mcp: null,
    unreported: false,
    ...extra,
  };
}

test("合组摘要：总数 + 按首次出现顺序的名字×次数", () => {
  const group = summarizeToolCalls([
    toolCard("ToolSearch", "ok"),
    toolCard("Terminal", "ok"),
    toolCard("ToolSearch", "ok"),
    toolCard("Load skill", "ok"),
    toolCard("ToolSearch", "ok"),
    toolCard("Terminal", "ok"),
  ]);

  assert.equal(group.count, 6);
  assert.deepEqual(group.byName, [
    { name: "ToolSearch", count: 3 },
    { name: "Terminal", count: 2 },
    { name: "Load skill", count: 1 },
  ]);
  assert.equal(group.names, "ToolSearch×3 Terminal×2 Load skill×1");
  assert.equal(group.runningTool, null);
  assert.equal(group.status, "ok");
});

test("合组摘要：名字超过上限用「…」收掉，但总数仍是全量", () => {
  const group = summarizeToolCalls(
    [
      toolCard("A", "ok"),
      toolCard("B", "ok"),
      toolCard("C", "ok"),
      toolCard("D", "ok"),
      toolCard("E", "ok"),
    ],
    2
  );

  assert.equal(group.count, 5);
  assert.equal(group.names, "A×1 B×1 …");
  assert.equal(group.byName.length, 5);
});

test("合组摘要：有工具在跑 → 组头露出正在跑的那个名字", () => {
  const group = summarizeToolCalls([
    toolCard("Read", "ok"),
    toolCard("Grep", "running"),
    toolCard("Bash", "pending"),
  ]);

  assert.equal(group.status, "running");
  // 并发时取最后一个开始的：Bash 才是最新的「现在在跑」
  assert.equal(group.runningTool, "Bash");
});

test("合组摘要：没在跑但有失败 → error；全完成 → ok", () => {
  const failed = summarizeToolCalls([
    toolCard("Read", "ok"),
    toolCard("Bash", "error"),
    toolCard("Bash", "error"),
  ]);
  assert.equal(failed.status, "error");
  assert.equal(failed.errorCount, 2);
  assert.equal(failed.runningTool, null);

  const done = summarizeToolCalls([toolCard("Read", "ok")]);
  assert.equal(done.status, "ok");
  assert.equal(done.errorCount, 0);
});

test("合组摘要：标题优先于 name（适配器给的人话）", () => {
  const group = summarizeToolCalls([
    toolCard("Read", "ok", { title: "读取文件" }),
    toolCard("Read", "ok", { title: "读取文件" }),
  ]);

  assert.equal(group.names, "读取文件×2");
});

test("合组摘要：空轮次返回零值（调用方据此不渲染）", () => {
  const group = summarizeToolCalls([]);
  assert.equal(group.count, 0);
  assert.equal(group.names, "");
  assert.equal(group.runningTool, null);
  assert.equal(group.status, "ok");
});

test("error 事件携带结构化 failure（类别 / 提交后不确定），旧 payload 仍可读", () => {
  const state = reduce(started(), [
    event("error", {
      message: "Insufficient Balance",
      code: "quota",
      retryable: false,
      prompt_submitted: true,
      uncertain: true,
    }),
  ]);
  assert.equal(state.status, "error");
  assert.equal(state.error, "Insufficient Balance");
  assert.equal(state.failure?.code, "quota");
  assert.equal(state.failure?.prompt_submitted, true);
  assert.equal(state.failure?.uncertain, true);
  assert.equal(state.failure?.retryable, false);

  const legacy = reduce(started(), [event("error", { message: "上游超时", cancelled: true })]);
  assert.equal(legacy.status, "error");
  assert.equal(legacy.failure?.code, "cancelled");
  assert.equal(legacy.failure?.reason, "上游超时");
  assert.equal(legacy.cancelled, true);
});
