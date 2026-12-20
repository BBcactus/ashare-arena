/**
 * 「完成后隐藏过程」渲染门禁（fake fixture，不发任何真实消息 / 请求）。
 *
 * 用与 `chat-queue-render.test.ts` 相同的 registerHooks 方式加载真实组件：
 * 私聊 `MessageBubble` / `StreamingBubble` / `TurnFailureRow`、群聊 `RoomThread`
 * 与流式占位气泡，统一验证：仅成功 completed run 在偏好开启时彻底移除过程 DOM
 * 与展开入口；失败 / blocked / 取消 / 超时 / 空答 / 不确定 / 显式恢复永远显示过程。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createRequire, registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { MessageBlock } from "./agent-types";
import type { TurnStreamState, TurnToolCard, TurnUsage } from "./turn-events";
import type { RoomMessageItem } from "./room-types";
import { parseMessageFailure } from "./chat-failure.ts";

const reactUrl = pathToFileURL(createRequire(import.meta.url).resolve("react")).href;
const dataModule = (source: string) =>
  "data:text/javascript," + encodeURIComponent(source);

const uiModule = dataModule(`
import React from ${JSON.stringify(reactUrl)};
const h = React.createElement;
const omit = (props, keys) => {
  const out = {};
  for (const [key, value] of Object.entries(props)) {
    if (!keys.includes(key)) out[key] = value;
  }
  return out;
};
export const Button = ({ children, variant, size, asChild, ...rest }) =>
  h("button", { type: rest.type ?? "button", ...omit(rest, ["onClick"]) }, children);
export const Badge = ({ children, variant, ...rest }) =>
  h("span", rest, children);
export const chipClass = () => "chip";
export const Card = ({ children, ...rest }) => h("div", rest, children);
export const CardContent = ({ children, ...rest }) => h("div", rest, children);
export const Markdown = ({ children }) => h("div", null, children);
export const Skeleton = () => null;
export const Avatar = ({ children, ...rest }) => h("span", rest, children);
export const AvatarFallback = ({ children, ...rest }) => h("span", rest, children);
`);

const chatStubModule = dataModule(`
import React from ${JSON.stringify(reactUrl)};
const h = React.createElement;
export const AttachmentList = () => null;
export const AgentMessageContent = ({ content }) =>
  h("div", { "data-agent-text": "" }, content ?? null);
export const PartialMessageMarker = () => null;
export const CollapsibleContent = ({ children }) => h(React.Fragment, null, children);
export const ErrorState = () => null;
`);

const displayModule = dataModule(
  "export const useChatDisplay = () => globalThis.__chatDisplay;",
);
const utilsModule = dataModule(
  "export const cn = (...values) => values.filter(Boolean).join(' ');",
);

const chatStubSpecifiers = new Set([
  "@/components/chat/attachments",
  "@/components/chat/agent-message-content",
  "@/components/chat/partial-message-marker",
  "@/components/chat/collapsible-content",
  "@/components/market/data-state",
]);
const uiSpecifiers = new Set([
  "@/components/ui/button",
  "@/components/ui/badge",
  "@/components/ui/card",
  "@/components/ui/skeleton",
  "@/components/ui/avatar",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (uiSpecifiers.has(specifier)) return nextResolve(uiModule, context);
    if (chatStubSpecifiers.has(specifier)) return nextResolve(chatStubModule, context);
    if (specifier === "@/components/chat/chat-display") {
      return nextResolve(displayModule, context);
    }
    if (specifier === "@/lib/utils") return nextResolve(utilsModule, context);
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) {
      return {
        format: "module",
        shortCircuit: true,
        source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const { MessageBubble, StreamingBubble, TurnFailureRow } = await import(
  "../components/chat/message-bubble.tsx"
);
const { RoomThread } = await import("../components/chat/room-thread.tsx");
const { createTurnState } = await import("./turn-events.ts");

const NOW = Date.parse("2026-12-18T10:00:30+08:00");
const AGENT_ID = "11111111-1111-4111-8111-111111111111";
const USER_ID = "22222222-2222-4222-8222-222222222222";
const THINKING_TEXT = "先看行情再决定";

const USAGE: TurnUsage = {
  inputTokens: 120,
  outputTokens: 30,
  cacheReadTokens: null,
  cacheWriteTokens: null,
  costUsd: null,
  measured: true,
  source: "acp",
  model: "test-model",
  quotaUsed: null,
  quotaSize: null,
};
const TOOL: TurnToolCard = {
  callId: "c1",
  name: "quote_get",
  provider: "mcp",
  title: "查报价",
  kind: "mcp",
  input: {},
  status: "ok",
  content: "ok",
  truncated: false,
  bytes: 2,
  blocks: [],
  mcp: { server: "market", tool: "quote_get" },
  unreported: false,
};
const META_BLOCKS: MessageBlock[] = [{ type: "thinking", text: THINKING_TEXT }];
const DONE_STATE: TurnStreamState = {
  ...createTurnState("turn-done-1", NOW),
  status: "done",
  text: "最终回答",
  thinking: THINKING_TEXT,
  tools: [TOOL],
  usage: USAGE,
};
const EMPTY_ANSWER_STATE: TurnStreamState = { ...DONE_STATE, text: "" };
const STREAMING_STATE: TurnStreamState = {
  ...createTurnState("turn-live-1", NOW),
  status: "streaming",
  text: "先查一下",
  thinking: THINKING_TEXT,
  tools: [TOOL],
};
const ERROR_STATE: TurnStreamState = {
  ...createTurnState("turn-err-1", NOW),
  status: "error",
  thinking: THINKING_TEXT,
  tools: [TOOL],
  error: "上游超时",
  cancelled: true,
};
const QUOTA_FAILURE = parseMessageFailure({
  message: "Insufficient Balance",
  code: "quota",
  retryable: false,
  prompt_submitted: true,
  uncertain: true,
  partial_text: "失败前半截",
});
const UNEXECUTED_FAILURE = parseMessageFailure({
  message: "风控禁止本轮执行",
  code: "unexecuted",
  retryable: false,
  prompt_submitted: false,
  uncertain: false,
});

function setDisplay(overrides: object = {}) {
  (globalThis as Record<string, unknown>).__chatDisplay = {
    showTools: true,
    showThinking: true,
    showTokens: true,
    hideProcessOnEnd: true,
    queueMode: "one-by-one",
    setShowTools: () => {},
    setShowThinking: () => {},
    setShowTokens: () => {},
    setHideProcessOnEnd: () => {},
    setQueueMode: () => {},
    ...overrides,
  };
}

function renderDm(props: Record<string, unknown>): string {
  return renderToStaticMarkup(
    createElement(MessageBubble, {
      role: "agent",
      content: "答复正文",
      ...props,
    }),
  );
}

function renderStream(stream: TurnStreamState): string {
  return renderToStaticMarkup(
    createElement(StreamingBubble, { stream, activeTurn: null }),
  );
}

function renderMessageFailure(
  stream: TurnStreamState,
  display: Record<string, unknown> = {},
  extra: Record<string, unknown> = {},
): string {
  setDisplay(display);
  return renderToStaticMarkup(
    createElement(TurnFailureRow, { stream, onRetry: () => {}, ...extra }),
  );
}

function roomUserMessage(): RoomMessageItem {
  return {
    id: 1,
    room_id: 7,
    sender: "user",
    sender_id: USER_ID,
    content: "问个问题",
    batch_id: "room7-client-1-agent",
    meta: {},
    created_at: "2026-12-18T10:00:00+08:00",
    reply_to_id: null,
    reply_to: null,
    mentions: [],
    recalled_at: null,
  };
}

function roomAgentMessage(overrides: Partial<RoomMessageItem> = {}): RoomMessageItem {
  return {
    id: 2,
    room_id: 7,
    sender: "agent",
    sender_id: AGENT_ID,
    content: "答复正文",
    batch_id: "turn-done-1",
    meta: { blocks: META_BLOCKS },
    created_at: "2026-12-18T10:00:30+08:00",
    reply_to_id: null,
    reply_to: null,
    mentions: [],
    recalled_at: null,
    ...overrides,
  };
}

function renderRoom(
  messages: RoomMessageItem[],
  turnStates: ReadonlyMap<string, TurnStreamState> = new Map(),
  turnAgents: ReadonlyMap<string, string> = new Map(),
): string {
  return renderToStaticMarkup(
    createElement(RoomThread, {
      messages,
      names: new Map([[AGENT_ID, "小助"]]),
      lastReadSeq: 0,
      userId: USER_ID,
      turnStates,
      turnAgents,
      onRetryFailure: () => {},
    }),
  );
}

function count(html: string, needle: string): number {
  return html.split(needle).length - 1;
}

function assertProcessVisible(
  html: string,
  label: string,
  withTools = true,
): void {
  // 运行中思考块标题是「思考中…」，结束后是「思考（7 字）」
  assert.match(html, /思考（7 字）|思考中…/, `${label}: 应显示思考块`);
  if (withTools) {
    assert.match(html, /data-block="tool"/, `${label}: 应显示工具卡`);
    assert.match(html, /查报价/, `${label}: 应显示工具标题`);
  } else {
    assert.doesNotMatch(html, /data-block="tool"/, `${label}: 未提供工具时不应渲染工具卡`);
  }
}

function assertProcessHidden(html: string, label: string): void {
  assert.doesNotMatch(html, /思考（7 字）|思考中…/, `${label}: 不应挂载思考块`);
  assert.doesNotMatch(html, /data-block="tool"/, `${label}: 不应挂载工具卡`);
  assert.doesNotMatch(html, /查报价/, `${label}: 不应渲染工具内容`);
  assert.doesNotMatch(html, /思考 \d+ 字 · \d+ 个工具调用/, `${label}: 不留摘要`);
  assert.doesNotMatch(html, /查看过程|隐藏过程/, `${label}: 不留展开/折叠入口`);
  assert.doesNotMatch(html, /aria-controls=/, `${label}: 不留过程展开控制`);
}

test("默认 off（字段缺失 / false）：成功完成后照旧显示思考、工具、用量，无隐藏入口", () => {
  for (const display of [
    { hideProcessOnEnd: false },
    { hideProcessOnEnd: undefined },
  ]) {
    setDisplay(display);
    const html = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
    assertProcessVisible(html, "DM 默认 off");
    assert.match(html, /data-block="usage"/);
    assert.match(html, /答复正文/);
    assert.doesNotMatch(html, /查看过程|隐藏过程/);
  }
  setDisplay({ hideProcessOnEnd: false });
  const room = renderRoom(
    [roomUserMessage(), roomAgentMessage()],
    new Map([["turn-done-1", DONE_STATE]]),
  );
  assertProcessVisible(room, "群聊默认 off");
  assert.doesNotMatch(room, /查看过程|隐藏过程/);
});

test("开启 + 私聊成功 completed：移除全部过程 DOM 与展开入口，仅留最终回答与用量", () => {
  setDisplay();
  const html = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
  assertProcessHidden(html, "DM completed");
  assert.match(html, /data-agent-text[^>]*>答复正文/);
  assert.match(html, /data-block="usage"/);
  assert.doesNotMatch(html, /<button/, "正常成功回答不应再生出任何过程按钮");
});

test("开启 + 历史旧消息（仅 meta.blocks、无 turnState）：按非空正文判成功完成，思考隐藏", () => {
  setDisplay();
  const hidden = renderDm({ blocks: META_BLOCKS, turnState: null, agentId: AGENT_ID });
  assertProcessHidden(hidden, "历史消息");
  assert.match(hidden, /答复正文/);

  // 历史消息正文为空 = 空答，不是成功 completed：过程必须保留
  setDisplay();
  const empty = renderDm({
    content: "",
    blocks: META_BLOCKS,
    turnState: null,
    agentId: AGENT_ID,
  });
  assertProcessVisible(empty, "历史空答", false);
});

test("开启 + 运行中（streaming / cancelling）：思考与工具继续实时显示", () => {
  for (const state of [
    STREAMING_STATE,
    { ...STREAMING_STATE, status: "cancelling" as const },
  ]) {
    setDisplay();
    const html = renderStream(state);
    assertProcessVisible(html, "运行中");
    assert.match(html, /先查一下/);
    assert.doesNotMatch(html, /查看过程|隐藏过程/);
  }
});

test("开启 + finalizing（stream done 且已有最终回答）：隐藏过程，最终回答与用量保留", () => {
  setDisplay();
  const html = renderStream(DONE_STATE);
  assertProcessHidden(html, "finalizing");
  assert.match(html, /data-agent-text[^>]*>最终回答/);
  assert.match(html, /data-block="usage"/);
  assert.doesNotMatch(html, /<button/);
});

test("开启 + done 空答：不能隐藏过程、不伪装成回答、不挂等待占位", () => {
  setDisplay();
  const html = renderStream(EMPTY_ANSWER_STATE);
  assertProcessVisible(html, "done 空答");
  assert.doesNotMatch(html, /data-agent-text/);
  assert.doesNotMatch(html, /思考中…/);
  assert.doesNotMatch(html, /查看过程|隐藏过程/);
});

test("开启 + 失败 / 已中断：过程始终显示，错误原因与状态标签可见", () => {
  setDisplay();
  const failed = renderStream({ ...ERROR_STATE, cancelled: false });
  assertProcessVisible(failed, "失败流");
  assert.match(failed, /失败/);
  assert.match(failed, /上游超时/);
  assert.doesNotMatch(failed, /查看过程|隐藏过程/);

  setDisplay();
  const cancelled = renderStream(ERROR_STATE);
  assertProcessVisible(cancelled, "已中断流");
  assert.match(cancelled, /已中断/);
  assert.match(cancelled, /上游超时/);
  assert.doesNotMatch(cancelled, /查看过程|隐藏过程/);
});

test("开启 + 取消请求 / 部分输出 / 超时：即使有正文也不是成功 completed，过程保持显示", () => {
  setDisplay();
  const cancelRequested = renderStream({ ...DONE_STATE, cancelRequested: true });
  assertProcessVisible(cancelRequested, "取消请求后 done");
  assert.match(cancelRequested, /最终回答/);

  setDisplay();
  const partial = renderStream({ ...DONE_STATE, partial: true });
  assertProcessVisible(partial, "partial done");
  assert.match(partial, /最终回答/);

  setDisplay();
  const partialHistory = renderDm({
    blocks: META_BLOCKS,
    turnState: null,
    partial: true,
    content: "半截回答",
  });
  assertProcessVisible(partialHistory, "历史 partial", false);
  assert.match(partialHistory, /半截回答/);

  setDisplay();
  const timedOutHistory = renderDm({
    blocks: META_BLOCKS,
    turnState: null,
    partial: true,
    timedOut: true,
    content: "超时前的部分",
  });
  assertProcessVisible(timedOutHistory, "历史 timed_out", false);
});

test("终态失败行：偏好开关都不能掩盖过程；保留错误标签、类别、不确定提示、恢复入口与原始错误展开", () => {
  for (const pref of [true, false]) {
    const html = renderMessageFailure(ERROR_STATE, { hideProcessOnEnd: pref });
    assertProcessVisible(html, `失败行 pref=${pref}`);
    assert.match(html, /已中断/);
    assert.match(html, /上游超时/);
    assert.match(html, /重新发送…/);
    assert.doesNotMatch(html, /查看过程|隐藏过程|aria-controls=/);
    assert.match(html, /aria-expanded="false"/, "原始错误展开按钮保留键盘语义");
  }

  const timedOut = renderMessageFailure(
    { ...ERROR_STATE, cancelled: false, timedOut: true, error: "轮次超时" },
    { hideProcessOnEnd: true },
  );
  assertProcessVisible(timedOut, "错误行超时");
  assert.match(timedOut, /超时已中止/);

  // blocked / 未执行：failure 记录随流渲染，过程不能藏
  const blocked = renderMessageFailure(
    {
      ...createTurnState("turn-blocked", NOW),
      status: "error",
      thinking: THINKING_TEXT,
      tools: [TOOL],
      error: "风控禁止本轮执行",
      failure: UNEXECUTED_FAILURE,
    },
    { hideProcessOnEnd: true },
    { failure: UNEXECUTED_FAILURE, onRetry: undefined },
  );
  assertProcessVisible(blocked, "blocked 失败行");
  assert.match(blocked, /未执行/);
  assert.match(blocked, /风控禁止本轮执行/);

  // 结果不确定 / 显式恢复：即使有 partial_text 与思考，偏好开启也不隐藏
  const uncertain = renderMessageFailure(
    {
      ...createTurnState("turn-quota", NOW),
      status: "error",
      error: "Insufficient Balance",
      failure: QUOTA_FAILURE,
    },
    { hideProcessOnEnd: true },
    { failure: QUOTA_FAILURE, blocks: META_BLOCKS },
  );
  assertProcessVisible(uncertain, "结果不确定/显式恢复", false);
  assert.match(uncertain, /额度不足/);
  assert.match(uncertain, /不会自动重投/);
  assert.match(uncertain, /结果不确定/);
  assert.match(uncertain, /重新发送…/);
  assert.match(uncertain, /失败前半截/);
});

test("持久失败消息（无 turnState）：meta.blocks 里的过程仍从 failure 路径显示，不被偏好隐藏", () => {
  setDisplay();
  const dm = renderDm({
    content: "本轮执行失败：Insufficient Balance",
    blocks: META_BLOCKS,
    failure: QUOTA_FAILURE,
    onRetryFailure: () => {},
    turnState: null,
  });
  assertProcessVisible(dm, "DM 持久失败", false);
  assert.match(dm, /额度不足/);
  assert.match(dm, /不会自动重投/);
  assert.match(dm, /结果不确定/);
  assert.match(dm, /重新发送…/);
  assert.match(dm, /失败前半截/);
  assert.doesNotMatch(dm, /答复正文/);

  const room = renderRoom([
    roomUserMessage(),
    roomAgentMessage({
      content: "本轮执行失败：Insufficient Balance",
      meta: {
        blocks: META_BLOCKS,
        failure: {
          code: "quota",
          reason: "Insufficient Balance",
          prompt_submitted: true,
          uncertain: true,
          retryable: false,
        },
      },
    }),
  ]);
  assertProcessVisible(room, "群聊持久失败", false);
  assert.match(room, /额度不足/);
  assert.match(room, /不会自动重投/);
  assert.match(room, /重新发送…/);
});

test("用户消息不参与隐藏：DM / 群聊均原样显示正文，无过程入口", () => {
  setDisplay();
  const room = renderRoom([roomUserMessage()]);
  assert.match(room, /问个问题/);
  assert.doesNotMatch(room, /查看过程|隐藏过程|data-block="tool"/);

  const dm = renderDm({
    role: "user",
    content: "用户提问",
    blocks: META_BLOCKS,
    turnState: DONE_STATE,
  });
  assert.match(dm, /用户提问/);
  assert.doesNotMatch(dm, /查看过程|隐藏过程|data-block="tool"/);
});

test("群聊与私聊一致：成功 completed 隐藏过程；每个轮次独立判定", () => {
  setDisplay();
  const one = renderRoom(
    [roomUserMessage(), roomAgentMessage()],
    new Map([["turn-done-1", DONE_STATE]]),
  );
  assertProcessHidden(one, "群聊 completed");
  assert.match(one, /答复正文/);

  // 同一屏里：一轮成功隐藏、一轮失败显示过程、一轮空答显示过程
  const two = renderRoom(
    [
      roomUserMessage(),
      roomAgentMessage({ id: 2, batch_id: "turn-a" }),
      roomAgentMessage({
        id: 3,
        batch_id: "turn-b",
        content: "失败轮回答",
        meta: {
          blocks: META_BLOCKS,
          failure: {
            code: "quota",
            reason: "Insufficient Balance",
            prompt_submitted: true,
            uncertain: true,
            retryable: false,
          },
        },
      }),
      roomAgentMessage({
        id: 4,
        batch_id: "turn-c",
        content: "",
        meta: { blocks: META_BLOCKS },
      }),
    ],
    new Map([
      ["turn-a", DONE_STATE],
      ["turn-b", ERROR_STATE],
      ["turn-c", EMPTY_ANSWER_STATE],
    ]),
  );
  assert.equal(count(two, "思考（7 字）"), 2, "失败轮 + 空答轮的过程都保留");
  assert.equal(count(two, 'data-block="tool"'), 2, "失败轮与空答轮回放的工具都保留");
  assert.match(two, /答复正文/);
  assert.match(two, /额度不足/);
  assert.doesNotMatch(two, /查看过程|隐藏过程/);
});

test("群聊流式占位：运行中显示过程；finalizing done 隐藏；done 空答显示过程", () => {
  setDisplay();
  const live = renderRoom(
    [roomUserMessage()],
    new Map([["turn-live-1", STREAMING_STATE]]),
    new Map([["turn-live-1", AGENT_ID]]),
  );
  assertProcessVisible(live, "群聊运行中");
  assert.match(live, /先查一下/);
  assert.doesNotMatch(live, /查看过程|隐藏过程/);

  setDisplay();
  const finalizing = renderRoom(
    [roomUserMessage()],
    new Map([["turn-live-1", DONE_STATE]]),
    new Map([["turn-live-1", AGENT_ID]]),
  );
  assertProcessHidden(finalizing, "群聊 finalizing");
  assert.match(finalizing, /最终回答/);

  setDisplay();
  const empty = renderRoom(
    [roomUserMessage()],
    new Map([["turn-live-1", EMPTY_ANSWER_STATE]]),
    new Map([["turn-live-1", AGENT_ID]]),
  );
  assertProcessVisible(empty, "群聊 done 空答");
});

test("群聊流式失败（尚未物化）：过程显示 + 错误类别与不确定提示", () => {
  setDisplay();
  const liveRoom = renderRoom(
    [roomUserMessage()],
    new Map([
      [
        "turn-live-1",
        {
          ...STREAMING_STATE,
          status: "error" as const,
          error: "Insufficient Balance",
          failure: QUOTA_FAILURE,
        },
      ],
    ]),
    new Map([["turn-live-1", AGENT_ID]]),
  );
  assertProcessVisible(liveRoom, "群聊流式失败");
  assert.match(liveRoom, /额度不足/);
  assert.match(liveRoom, /不会自动重投/);
  assert.doesNotMatch(liveRoom, /查看过程|隐藏过程/);
});

test("batch 切换：隐藏只属于当前成功 completed 轮，下一轮 streaming / 失败 / 空答显示过程", () => {
  // 同一份偏好下按 batch 顺序渲染：状态全部由 props 派生，没有跨轮本地展开状态
  setDisplay();
  const a = renderStream({ ...DONE_STATE, batchId: "batch-a" });
  assertProcessHidden(a, "batch-a completed");

  setDisplay();
  const b = renderStream({ ...STREAMING_STATE, batchId: "batch-b" });
  assertProcessVisible(b, "batch-b streaming");
  assert.doesNotMatch(b, /思考 7 字/);

  setDisplay();
  const c = renderStream({ ...ERROR_STATE, batchId: "batch-c" });
  assertProcessVisible(c, "batch-c error");

  setDisplay();
  const d = renderStream({ ...DONE_STATE, batchId: "batch-d" });
  assertProcessHidden(d, "batch-d completed");
  assert.doesNotMatch(d, /<button/);
});

test("跨刷新：持久化偏好 JSON 往返后 DM/群聊渲染一致；旧数据缺键回默认显示过程", async () => {
  const { parseChatDisplayPrefs, serializeChatDisplayPrefs } = await import(
    "./chat-display.ts"
  );
  const saved = serializeChatDisplayPrefs({
    showTools: true,
    showThinking: true,
    showTokens: true,
    hideProcessOnEnd: true,
    queueMode: "one-by-one",
  });
  const restored = parseChatDisplayPrefs(saved);
  setDisplay(restored);
  const hidden = renderDm({
    blocks: META_BLOCKS,
    turnState: DONE_STATE,
    agentId: AGENT_ID,
  });
  assertProcessHidden(hidden, "跨刷新开启");
  assert.match(hidden, /答复正文/);

  const hiddenRoom = renderRoom(
    [roomUserMessage(), roomAgentMessage()],
    new Map([["turn-done-1", DONE_STATE]]),
  );
  assertProcessHidden(hiddenRoom, "跨刷新群聊开启");

  const legacy = parseChatDisplayPrefs(
    JSON.stringify({ showTools: true, showThinking: true, showTokens: true, queueMode: "one-by-one" }),
  );
  assert.equal(legacy.hideProcessOnEnd, false);
  setDisplay(legacy);
  const old = renderDm({
    blocks: META_BLOCKS,
    turnState: DONE_STATE,
    agentId: AGENT_ID,
  });
  assertProcessVisible(old, "跨刷新旧偏好");
});

test("键盘可达性：隐藏后不存在过程交互控件；失败行保留原生 button 的错误展开与重试", () => {
  setDisplay();
  const hidden = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
  assert.doesNotMatch(hidden, /<button/);
  assert.doesNotMatch(hidden, /aria-expanded|aria-controls|tabindex/);

  const failure = renderMessageFailure(ERROR_STATE, { hideProcessOnEnd: true });
  const buttons = failure.match(/<button[^>]*>/g) ?? [];
  assert.ok(buttons.length >= 2, "错误摘要、重试以及可见过程的块都走原生 button");
  for (const button of buttons) {
    assert.match(button, /type="button"/, "原生 button 可键盘聚焦/触发");
  }
  assert.ok(
    buttons.some(
      (button) =>
        /title="上游超时"/.test(button) && /aria-expanded="false"/.test(button)
    ),
    "错误摘要展开按钮保留 aria-expanded 与键盘语义",
  );
  assert.match(failure, /重新发送…/);
  assert.doesNotMatch(failure, /aria-controls=/);
});

test("移动端（375px）版面：成功隐藏不残留摘要行，可见过程仍在 min-w-0 伸缩列内", () => {
  setDisplay();
  const hidden = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
  assert.doesNotMatch(hidden, /truncate/);
  assert.doesNotMatch(hidden, /查看过程|隐藏过程/);
  assert.match(hidden, /max-w-\[85%\]/);

  setDisplay({ hideProcessOnEnd: false });
  const shown = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
  assertProcessVisible(shown, "移动端可见过程");
  assert.match(shown, /class="flex w-full min-w-0 flex-col gap-1"/);
});

test("历史消息按当前设置派生：回放停滞 streaming/error 不阻止隐藏，开关来回切换即时生效", () => {
  const staleStates = [
    { ...STREAMING_STATE, batchId: "turn-done-1" },
    { ...ERROR_STATE, batchId: "turn-done-1" },
  ];
  for (const stale of staleStates) {
    // 私聊历史消息：持久化正文 + meta.blocks + 不完整的回放状态
    setDisplay({ hideProcessOnEnd: true });
    const dmHidden = renderDm({
      content: "答复正文",
      blocks: META_BLOCKS,
      turnState: stale,
      agentId: AGENT_ID,
    });
    assertProcessHidden(dmHidden, `DM 历史（${stale.status}）`);
    assert.match(dmHidden, /答复正文/);

    // 群聊历史消息：同一口径
    const roomHidden = renderRoom(
      [roomUserMessage(), roomAgentMessage()],
      new Map([["turn-done-1", stale]])
    );
    assertProcessHidden(roomHidden, `群聊历史（${stale.status}）`);
    assert.match(roomHidden, /答复正文/);

    // 关闭「完成后隐藏过程」→ 历史消息的过程立即重新显示
    setDisplay({ hideProcessOnEnd: false });
    assertProcessVisible(
      renderDm({
        content: "答复正文",
        blocks: META_BLOCKS,
        turnState: stale,
        agentId: AGENT_ID,
      }),
      `DM 历史关闭隐藏（${stale.status}）`
    );
    assertProcessVisible(
      renderRoom(
        [roomUserMessage(), roomAgentMessage()],
        new Map([["turn-done-1", stale]])
      ),
      `群聊历史关闭隐藏（${stale.status}）`
    );

    // 再打开 → 历史消息再次隐藏（不能只对最新消息生效）
    setDisplay({ hideProcessOnEnd: true });
    assertProcessHidden(
      renderDm({
        content: "答复正文",
        blocks: META_BLOCKS,
        turnState: stale,
        agentId: AGENT_ID,
      }),
      `DM 历史重新隐藏（${stale.status}）`
    );
    assertProcessHidden(
      renderRoom(
        [roomUserMessage(), roomAgentMessage()],
        new Map([["turn-done-1", stale]])
      ),
      `群聊历史重新隐藏（${stale.status}）`
    );
  }
});

test("显示思考/工具开关对历史与最新消息即时一致：关思考仍保留工具和正文，重新打开恢复", () => {
  const stale = { ...STREAMING_STATE, batchId: "turn-done-1" };
  const props = {
    content: "答复正文",
    blocks: META_BLOCKS,
    turnState: stale,
    agentId: AGENT_ID,
  };
  setDisplay({ hideProcessOnEnd: false, showThinking: false });
  for (const [label, html] of [
    ["DM 历史", renderDm(props)],
    [
      "群聊历史",
      renderRoom(
        [roomUserMessage(), roomAgentMessage()],
        new Map([["turn-done-1", stale]])
      ),
    ],
  ] as const) {
    assert.doesNotMatch(html, /先看行情再决定/, `${label}: 思考正文隐藏`);
    assert.doesNotMatch(html, /思考（7 字）|思考中…/, `${label}: 思考标题隐藏`);
    assert.match(html, /查报价/, `${label}: 工具卡仍显示`);
    assert.match(html, /答复正文/, `${label}: 正文不能丢`);
  }

  // 再打开思考开关：历史消息即时恢复思考块
  setDisplay({ hideProcessOnEnd: false, showThinking: true });
  assert.match(
    renderDm(props),
    /思考（7 字）|思考中…/,
    "DM 历史重新打开思考"
  );
  assert.match(
    renderRoom(
      [roomUserMessage(), roomAgentMessage()],
      new Map([["turn-done-1", stale]])
    ),
    /思考（7 字）|思考中…/,
    "群聊历史重新打开思考"
  );
});

test("进行中关闭思考/工具：私聊与群聊都保留等待反馈，不暴露被关闭的过程", () => {
  const claimedTurn = {
    batch_id: "turn-live-1",
    started_at: new Date(NOW - 5_000).toISOString(),
    turn_index: 1,
  };
  // 只有思考、还没正文：关闭思考后不能空白干等
  const thinkingOnly: TurnStreamState = {
    ...STREAMING_STATE,
    text: "",
    thinking: THINKING_TEXT,
    tools: [],
    progress: null,
  };
  // 只有工具、还没正文：关闭工具后不能空白干等
  const toolsOnly: TurnStreamState = {
    ...STREAMING_STATE,
    text: "",
    thinking: "",
    tools: [TOOL],
    progress: null,
  };

  setDisplay({ hideProcessOnEnd: false, showThinking: false });
  const dmThinkingOff = renderToStaticMarkup(
    createElement(StreamingBubble, {
      stream: thinkingOnly,
      activeTurn: claimedTurn as never,
    })
  );
  assert.match(dmThinkingOff, /思考中…/, "DM 关思考等待占位");
  assert.doesNotMatch(dmThinkingOff, /先看行情再决定/);
  const dmThinkingOffToolsOff = renderToStaticMarkup(
    createElement(StreamingBubble, {
      stream: toolsOnly,
      activeTurn: claimedTurn as never,
    })
  );
  // showThinking=false 时工具仍开（showTools 默认 true），工具卡是可见过程，不重复占位
  assert.match(dmThinkingOffToolsOff, /查报价/);
  assert.doesNotMatch(dmThinkingOffToolsOff, /思考中…/);

  const roomThinkingOff = renderRoom(
    [roomUserMessage()],
    new Map([["turn-live-1", thinkingOnly]]),
    new Map([["turn-live-1", AGENT_ID]])
  );
  assert.match(roomThinkingOff, /思考中…/, "群聊关思考等待占位");
  assert.doesNotMatch(roomThinkingOff, /先看行情再决定/);

  setDisplay({
    hideProcessOnEnd: false,
    showThinking: false,
    showTools: false,
  });
  const dmAllOff = renderToStaticMarkup(
    createElement(StreamingBubble, {
      stream: toolsOnly,
      activeTurn: claimedTurn as never,
    })
  );
  assert.match(dmAllOff, /思考中…/, "DM 思考/工具都关等待占位");
  assert.doesNotMatch(dmAllOff, /查报价/);
  const roomAllOff = renderRoom(
    [roomUserMessage()],
    new Map([["turn-live-1", toolsOnly]]),
    new Map([["turn-live-1", AGENT_ID]])
  );
  assert.match(roomAllOff, /思考中…/, "群聊思考/工具都关等待占位");
  assert.doesNotMatch(roomAllOff, /查报价/);
});
