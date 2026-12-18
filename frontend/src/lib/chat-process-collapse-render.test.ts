/**
 * 「结束后隐藏过程」渲染门禁（fake fixture，不发任何真实消息 / 请求）。
 *
 * 用与 `chat-queue-render.test.ts` 相同的 registerHooks 方式加载真实组件：
 * 私聊 `MessageBubble` / `StreamingBubble` / `TurnFailureRow`、群聊 `RoomThread`
 * 与流式占位气泡，统一验证折叠口径与无障碍按钮。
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
  thinking: THINKING_TEXT,
  tools: [TOOL],
  usage: USAGE,
};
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
  display: Record<string, unknown>,
): string {
  setDisplay(display);
  return renderToStaticMarkup(createElement(TurnFailureRow, { stream }));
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

function collapseButton(html: string): string {
  return html.match(/<button[^>]*aria-expanded="(?:true|false)"[^>]*>/)?.[0] ?? "";
}

test("默认 off（字段缺失 / false）：结束消息照旧显示思考、工具、用量，不出折叠按钮", () => {
  for (const display of [
    { hideProcessOnEnd: false },
    { hideProcessOnEnd: undefined },
  ]) {
    setDisplay(display);
    const html = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
    assert.match(html, /思考（7 字）/);
    assert.match(html, /data-block="tool"/);
    assert.match(html, /查报价/);
    assert.match(html, /data-block="usage"/);
    assert.match(html, /答复正文/);
    assert.doesNotMatch(html, /查看过程|隐藏过程/);
  }
  setDisplay({ hideProcessOnEnd: false });
  const room = renderRoom(
    [roomUserMessage(), roomAgentMessage()],
    new Map([["turn-done-1", DONE_STATE]]),
  );
  assert.match(room, /思考（7 字）/);
  assert.match(room, /data-block="tool"/);
  assert.doesNotMatch(room, /查看过程|隐藏过程/);
});

test("开启 + 已完成私聊消息：折叠思考与工具，保留最终回答、用量与单轮查看过程按钮", () => {
  setDisplay();
  const html = renderDm({ blocks: META_BLOCKS, turnState: DONE_STATE, agentId: AGENT_ID });
  assert.match(html, /查看过程/);
  assert.doesNotMatch(html, /隐藏过程/);
  assert.doesNotMatch(html, /思考（7 字）/);
  assert.doesNotMatch(html, /data-block="tool"/);
  assert.doesNotMatch(html, /查报价/);
  assert.match(html, /思考 7 字 · 1 个工具调用/);
  assert.match(html, /答复正文/);
  assert.match(html, /data-block="usage"/);
  const button = collapseButton(html);
  assert.match(button, /type="button"/);
  assert.match(button, /aria-expanded="false"/);
  assert.doesNotMatch(button, /aria-controls=/);
  assert.equal(count(html, "查看过程"), 1);
});

test("开启 + 历史旧消息（仅 meta.blocks、无 turnState）：按当前偏好折叠思考", () => {
  setDisplay();
  const html = renderDm({ blocks: META_BLOCKS, turnState: null, agentId: AGENT_ID });
  assert.match(html, /查看过程/);
  assert.match(html, /思考 7 字/);
  assert.doesNotMatch(html, /思考（7 字）/);
  assert.match(html, /答复正文/);
});

test("运行中（streaming / cancelling）不折叠：思考与工具实时显示，无查看过程按钮", () => {
  for (const state of [
    STREAMING_STATE,
    { ...STREAMING_STATE, status: "cancelling" as const },
  ]) {
    setDisplay();
    const html = renderStream(state);
    assert.doesNotMatch(html, /查看过程|隐藏过程/);
    assert.match(html, /data-block="tool"/);
    assert.match(html, /查报价/);
    assert.match(html, /先查一下/);
  }
});

test("finalizing（流 status=done 但回复尚未落库）：折叠过程，最终回答仍显示", () => {
  setDisplay();
  const html = renderStream({ ...DONE_STATE, text: "最终回答" });
  assert.match(html, /查看过程/);
  assert.match(html, /思考 7 字 · 1 个工具调用/);
  assert.doesNotMatch(html, /data-block="tool"/);
  assert.doesNotMatch(html, /思考（7 字）/);
  assert.match(html, /最终回答/);
  assert.match(html, /data-block="usage"/);
});

test("done 且没有最终输出：仍折叠过程并给查看过程按钮，不伪装成回答", () => {
  setDisplay();
  const html = renderStream({ ...DONE_STATE, text: "" });
  assert.match(html, /查看过程/);
  assert.match(html, /思考 7 字 · 1 个工具调用/);
  assert.doesNotMatch(html, /data-block="tool"/);
  assert.doesNotMatch(html, /思考中…/);
  assert.doesNotMatch(html, /data-agent-text/);
});

test("失败 / 中断：状态与错误原因仍可见，过程默认折叠且可展开查看", () => {
  setDisplay();
  const failed = renderStream({ ...ERROR_STATE, cancelled: false });
  assert.match(failed, /失败/);
  assert.match(failed, /上游超时/);
  assert.match(failed, /查看过程/);
  assert.doesNotMatch(failed, /data-block="tool"/);

  setDisplay();
  const cancelled = renderStream(ERROR_STATE);
  assert.match(cancelled, /已中断/);
  assert.match(cancelled, /上游超时/);
  assert.match(cancelled, /查看过程/);
  assert.doesNotMatch(cancelled, /data-block="tool"/);
});

test("终态失败行：开启后保留错误标签并可查看过程；关闭时维持旧行为不露过程", () => {
  const withPref = renderMessageFailure(ERROR_STATE, { hideProcessOnEnd: true });
  assert.match(withPref, /已中断/);
  assert.match(withPref, /上游超时/);
  assert.match(withPref, /查看过程/);
  assert.match(withPref, /思考 7 字 · 1 个工具调用/);
  assert.doesNotMatch(withPref, /data-block="tool"/);

  const timedOut = renderMessageFailure(
    { ...ERROR_STATE, cancelled: false, timedOut: true, error: "轮次超时" },
    { hideProcessOnEnd: true },
  );
  assert.match(timedOut, /超时已中止/);
  assert.match(timedOut, /查看过程/);
  assert.doesNotMatch(timedOut, /data-block="tool"/);

  const old = renderMessageFailure(ERROR_STATE, { hideProcessOnEnd: false });
  assert.match(old, /已中断/);
  assert.doesNotMatch(old, /查看过程|data-block="tool"/);
});

test("用户消息不折叠：群聊与私聊都无查看过程按钮、正文原样可见", () => {
  setDisplay();
  const room = renderRoom([roomUserMessage()]);
  assert.match(room, /问个问题/);
  assert.doesNotMatch(room, /查看过程|隐藏过程/);

  const dm = renderDm({
    role: "user",
    content: "用户提问",
    blocks: META_BLOCKS,
    turnState: DONE_STATE,
  });
  assert.match(dm, /用户提问/);
  assert.doesNotMatch(dm, /查看过程|隐藏过程/);
});

test("群聊与私聊一致：已落库回复折叠；每个轮次各自一个查看过程按钮", () => {
  setDisplay();
  const one = renderRoom(
    [roomUserMessage(), roomAgentMessage()],
    new Map([["turn-done-1", DONE_STATE]]),
  );
  assert.match(one, /查看过程/);
  assert.match(one, /思考 7 字 · 1 个工具调用/);
  assert.doesNotMatch(one, /data-block="tool"/);
  assert.match(one, /答复正文/);

  const two = renderRoom(
    [
      roomUserMessage(),
      roomAgentMessage({ id: 2, batch_id: "turn-a" }),
      roomAgentMessage({ id: 3, batch_id: "turn-b" }),
    ],
    new Map([["turn-a", DONE_STATE], ["turn-b", DONE_STATE]]),
  );
  assert.equal(count(two, "查看过程"), 2);
  assert.equal(count(two, 'aria-expanded="false"'), 2);
  assert.doesNotMatch(two, /data-block="tool"/);
});

test("群聊流式占位：运行中不折叠；done 未物化占位折叠过程并保留最终回答", () => {
  setDisplay();
  const live = renderRoom(
    [roomUserMessage()],
    new Map([["turn-live-1", STREAMING_STATE]]),
    new Map([["turn-live-1", AGENT_ID]]),
  );
  assert.doesNotMatch(live, /查看过程|隐藏过程/);
  assert.match(live, /data-block="tool"/);
  assert.match(live, /先查一下/);

  setDisplay();
  const finalizing = renderRoom(
    [roomUserMessage()],
    new Map([["turn-done-1", { ...DONE_STATE, text: "最终回答" }]]),
    new Map([["turn-done-1", AGENT_ID]]),
  );
  assert.match(finalizing, /查看过程/);
  assert.match(finalizing, /思考 7 字 · 1 个工具调用/);
  assert.doesNotMatch(finalizing, /data-block="tool"/);
  assert.match(finalizing, /最终回答/);
});

test("跨刷新：同一份持久化偏好 JSON 解析后渲染结果一致（开=折叠、缺省=展开）", async () => {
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
  const collapsed = renderDm({
    blocks: META_BLOCKS,
    turnState: DONE_STATE,
    agentId: AGENT_ID,
  });
  assert.match(collapsed, /查看过程/);
  assert.doesNotMatch(collapsed, /data-block="tool"/);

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
  assert.doesNotMatch(old, /查看过程/);
  assert.match(old, /data-block="tool"/);
});


test("持久失败消息（刷新/历史）：私聊与群聊都渲染失败卡片、类别与结果不确定提示，不伪造成功回答", () => {
  setDisplay();
  const failure = parseMessageFailure({
    message: "Insufficient Balance: quota exceeded",
    code: "quota",
    retryable: false,
    prompt_submitted: true,
    uncertain: true,
    partial_text: "失败前半截",
  });
  assert.ok(failure);
  const dm = renderDm({
    content: "本轮执行失败：Insufficient Balance: quota exceeded",
    failure,
    onRetryFailure: () => {},
    turnState: null,
  });
  assert.match(dm, /本轮失败/);
  assert.match(dm, /额度不足/);
  assert.match(dm, /Insufficient Balance/);
  assert.match(dm, /不会自动重投/);
  assert.match(dm, /结果不确定/);
  assert.match(dm, /重新发送…/);
  assert.match(dm, /失败前半截/);
  assert.doesNotMatch(dm, /答复正文/);

  const live = renderStream({
    ...createTurnState("turn-quota", NOW),
    status: "error",
    error: "Insufficient Balance",
    failure,
  });
  assert.match(live, /额度不足/);
  assert.match(live, /不会自动重投/);

  const room = renderRoom([
    roomUserMessage(),
    roomAgentMessage({
      content: "本轮执行失败：Insufficient Balance",
      meta: {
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
  assert.match(room, /额度不足/);
  assert.match(room, /Insufficient Balance/);
  assert.match(room, /不会自动重投/);
  assert.match(room, /重新发送…/);
  assert.doesNotMatch(room, /答复正文/);
});

test("群聊流式失败（尚未物化）：错误卡显示类别与不确定提示，不伪装成正常回答", () => {
  setDisplay();
  const failure = parseMessageFailure({
    message: "Insufficient Balance",
    code: "quota",
    prompt_submitted: true,
    uncertain: true,
  });
  const liveRoom = renderRoom(
    [roomUserMessage()],
    new Map([
      [
        "turn-live-1",
        {
          ...STREAMING_STATE,
          status: "error" as const,
          error: "Insufficient Balance",
          failure,
        },
      ],
    ]),
    new Map([["turn-live-1", AGENT_ID]]),
  );
  assert.match(liveRoom, /额度不足/);
  assert.match(liveRoom, /不会自动重投/);
});
