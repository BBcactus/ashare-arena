/**
 * 群聊失败行模型覆盖恢复入口（渲染 + 接线回归）。
 *
 * 群聊失败行不能只在私聊里能恢复：历史失败消息按 `sender_id`、未物化流式失败占位按
 * `turnAgents` 的 agentId 显示「恢复跟随本地默认」，清除中/清除失败只回显给对应 agent；
 * 覆盖失效行不显示「重新发送…」或「不确定/重投」提示（保持 fail-closed）。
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
import type { TurnStreamState } from "./turn-events.ts";
import type { RoomMessageItem } from "./room-types.ts";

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

const { RoomThread } = await import("../components/chat/room-thread.tsx");
const { createTurnState } = await import("./turn-events.ts");

const NOW = Date.parse("2026-12-19T10:00:30+08:00");
const ALPHA = "11111111-1111-4111-8111-111111111111";
const BETA = "33333333-3333-4333-8333-333333333333";
const USER_ID = "22222222-2222-4222-8222-222222222222";
const OVERRIDE_REASON =
  "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认";
const OVERRIDE_FAILURE = {
  code: "model_override_invalid",
  reason: OVERRIDE_REASON,
  retryable: false,
  prompt_submitted: false,
  uncertain: false,
};
const QUOTA_FAILURE = {
  code: "quota",
  reason: "Insufficient Balance",
  retryable: false,
  prompt_submitted: true,
  uncertain: true,
};

(globalThis as Record<string, unknown>).__chatDisplay = {
  showTools: true,
  showThinking: true,
  showTokens: true,
  hideProcessOnEnd: false,
  queueMode: "one-by-one",
  setShowTools: () => {},
  setShowThinking: () => {},
  setShowTokens: () => {},
  setHideProcessOnEnd: () => {},
  setQueueMode: () => {},
};

function userMessage(): RoomMessageItem {
  return {
    id: 1,
    room_id: 7,
    sender: "user",
    sender_id: USER_ID,
    content: "问个问题",
    batch_id: "room7-client-1",
    meta: {},
    created_at: "2026-12-19T10:00:00+08:00",
    reply_to_id: null,
    reply_to: null,
    mentions: [],
    recalled_at: null,
  };
}

function agentFailure(
  id: number,
  senderId: string,
  failure: Record<string, unknown>,
): RoomMessageItem {
  return {
    id,
    room_id: 7,
    sender: "agent",
    sender_id: senderId,
    content: "本轮执行失败",
    batch_id: `room7-client-${id}-${senderId}`,
    meta: { blocks: [], failure },
    created_at: "2026-12-19T10:00:30+08:00",
    reply_to_id: null,
    reply_to: null,
    mentions: [],
    recalled_at: null,
  };
}

function renderRoom(
  messages: RoomMessageItem[],
  props: Record<string, unknown> = {},
  turnStates: ReadonlyMap<string, TurnStreamState> = new Map(),
  turnAgents: ReadonlyMap<string, string> = new Map(),
): string {
  return renderToStaticMarkup(
    createElement(RoomThread, {
      messages,
      names: new Map([
        [ALPHA, "小助"],
        [BETA, "小研"],
      ]),
      lastReadSeq: 0,
      userId: USER_ID,
      turnStates,
      turnAgents,
      onRetryFailure: () => {},
      ...props,
    }),
  );
}

function sliceRow(html: string, id: number): string {
  const start = html.indexOf(`id="msg-${id}"`);
  assert.ok(start >= 0, `找不到消息行 msg-${id}`);
  const next = html.indexOf('id="msg-', start + 1);
  return html.slice(start, next >= 0 ? next : undefined);
}

test("群聊历史失败行：覆盖失效显示可操作错误与「恢复跟随本地默认」，不给重新发送", () => {
  const calls: string[] = [];
  const html = renderRoom([userMessage(), agentFailure(2, ALPHA, OVERRIDE_FAILURE)], {
    onResetModelOverride: (agentId: string) => calls.push(agentId),
  });
  assert.match(html, /data-turn-failure="model_override_invalid"/);
  assert.ok(html.includes(OVERRIDE_REASON));
  assert.ok(html.includes("模型覆盖已失效"));
  assert.match(html, /<button[^>]*>.*恢复跟随本地默认.*<\/button>/s);
  assert.doesNotMatch(html, /重新发送…/);
  assert.doesNotMatch(html, /不会自动重投|结果不确定/);
  assert.deepEqual(calls, []);
});

test("多 agent 群聊：清除中与清除失败只回显给目标 agent 的失败行", () => {
  const html = renderRoom(
    [
      userMessage(),
      agentFailure(2, ALPHA, OVERRIDE_FAILURE),
      agentFailure(3, BETA, OVERRIDE_FAILURE),
    ],
    {
      onResetModelOverride: () => {},
      resettingModelOverrideAgentId: ALPHA,
      resetModelOverrideError: { agentId: ALPHA, message: "清除模型覆盖失败" },
    },
  );
  const alpha = sliceRow(html, 2);
  const beta = sliceRow(html, 3);
  assert.match(alpha, /清除中…/);
  assert.match(alpha, /清除中…<\/button>/);
  assert.match(alpha, /<button[^>]*disabled=""/);
  assert.match(alpha, /role="alert"[^>]*>清除模型覆盖失败/);
  assert.doesNotMatch(alpha, />恢复跟随本地默认<\/button>/);
  assert.match(beta, />恢复跟随本地默认<\/button>/);
  assert.doesNotMatch(beta, /清除中…|清除模型覆盖失败/);
});

test("群聊普通失败行保持原有「重新发送…」，不混入模型覆盖重置入口", () => {
  const html = renderRoom([userMessage(), agentFailure(2, ALPHA, QUOTA_FAILURE)], {
    onResetModelOverride: () => {},
    resetModelOverrideError: { agentId: ALPHA, message: "清除模型覆盖失败" },
  });
  assert.ok(html.includes("额度不足"));
  assert.match(html, /重新发送…/);
  assert.match(html, /不会自动重投/);
  assert.ok(!html.includes("恢复跟随本地默认"));
  assert.ok(!html.includes("清除模型覆盖失败"));
});

test("群聊未物化流式失败占位：覆盖失效同样可恢复，且不显示重投/不确定提示", () => {
  const stream: TurnStreamState = {
    ...createTurnState("live-1", NOW),
    status: "error",
    error: OVERRIDE_REASON,
    failure: {
      code: "model_override_invalid",
      reason: OVERRIDE_REASON,
      retryable: false,
      prompt_submitted: false,
      uncertain: false,
      cancelled: false,
      timed_out: false,
      stopped: false,
      token_cutoff: false,
    },
  };
  const html = renderRoom(
    [userMessage()],
    {
      onResetModelOverride: () => {},
      resettingModelOverrideAgentId: ALPHA,
      resetModelOverrideError: { agentId: ALPHA, message: "清除模型覆盖失败" },
    },
    new Map([["live-1", stream]]),
    new Map([["live-1", ALPHA]]),
  );
  assert.match(html, /data-turn-live="live-1"/);
  assert.ok(html.includes("错误类别：模型覆盖已失效"));
  assert.ok(html.includes(OVERRIDE_REASON));
  assert.match(html, /清除中…/);
  assert.match(html, /role="alert"[^>]*>清除模型覆盖失败/);
  assert.doesNotMatch(html, /重新发送…|不会自动重投|结果不确定/);

  const ready = renderRoom(
    [userMessage()],
    { onResetModelOverride: () => {} },
    new Map([["live-1", stream]]),
    new Map([["live-1", ALPHA]]),
  );
  assert.match(ready, /恢复跟随本地默认/);
  assert.doesNotMatch(ready, /清除中…|清除模型覆盖失败/);
});

test("群聊流式普通失败占位：仍显示恢复提示，不出现模型覆盖重置入口", () => {
  const stream: TurnStreamState = {
    ...createTurnState("live-2", NOW),
    status: "error",
    error: "Insufficient Balance",
    failure: {
      code: "quota",
      reason: "Insufficient Balance",
      retryable: false,
      prompt_submitted: true,
      uncertain: true,
      cancelled: false,
      timed_out: false,
      stopped: false,
      token_cutoff: false,
    },
  };
  const html = renderRoom(
    [userMessage()],
    { onResetModelOverride: () => {} },
    new Map([["live-2", stream]]),
    new Map([["live-2", ALPHA]]),
  );
  assert.ok(html.includes("错误类别：额度不足"));
  assert.match(html, /不会自动重投/);
  assert.ok(!html.includes("恢复跟随本地默认"));
});

test("接线：群聊 RoomView 按目标 agent 调清除覆盖 mutation 并传入 RoomThread", () => {
  const root = resolve(import.meta.dirname, "..");
  const roomView = readFileSync(resolve(root, "components/chat/room-view.tsx"), "utf8");
  const queries = readFileSync(resolve(root, "lib/agent-queries.ts"), "utf8");
  assert.match(roomView, /useClearAgentModelSelection\(\)/);
  assert.match(roomView, /clearRoomModelOverride\.mutate\(agentId\)/);
  assert.match(roomView, /onResetModelOverride=\{resetRoomModelOverride\}/);
  assert.match(roomView, /resettingModelOverrideAgentId=\{resettingModelOverrideAgentId\}/);
  assert.match(roomView, /resetModelOverrideError=\{resetModelOverrideError\}/);
  assert.match(
    queries,
    /export function useClearAgentModelSelection\(\)[\s\S]*?apiDelete<ToolResult<ModelSelectionResult>>\("\/agent\/model-selection", undefined, \{\s*agentId,\s*\}\)/,
  );
});
