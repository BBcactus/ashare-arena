import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const nullComponentModule = "data:text/javascript," + encodeURIComponent(
  [
    "export const AttachmentList = () => null;",
    "export const AgentMessageContent = ({ content }) => content ?? null;",
    "export const PartialMessageMarker = () => null;",
    "export const CollapsibleContent = ({ children }) => children;",
    "export const Markdown = ({ children }) => children;",
    "export const Skeleton = () => null;",
    "export const Button = ({ children }) => children;",
  ].join("\n"),
);
const displayModule = "data:text/javascript," + encodeURIComponent(
  "export const useChatDisplay = () => ({ showTools: true, showThinking: true, hideProcessOnEnd: false });",
);
const blocksModule = "data:text/javascript," + encodeURIComponent([
  "export const BlockCards = () => null;",
  "export const splitBlocks = () => ({ thinking: null, cards: [] });",
  "export const ThinkingBlock = () => null;",
  "export const ToolCards = () => null;",
  "export const UnknownEventRows = () => null;",
  "export const UsageLine = () => null;",
].join("\n"));
const longTextModule = "data:text/javascript,export const summarizeLongToken = () => null;";
const utilsModule = "data:text/javascript,export const cn = (...values) => values.filter(Boolean).join(' ')";

const nullComponentSpecifiers = new Set([
  "@/components/ui/button",
  "@/components/ui/markdown",
  "@/components/ui/skeleton",
  "@/components/chat/attachments",
  "@/components/chat/agent-message-content",
  "@/components/chat/partial-message-marker",
  "@/components/chat/collapsible-content",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (nullComponentSpecifiers.has(specifier)) {
      return nextResolve(nullComponentModule, context);
    }
    if (specifier === "@/components/chat/chat-display") {
      return nextResolve(displayModule, context);
    }
    if (specifier === "@/components/chat/message-blocks") {
      return nextResolve(blocksModule, context);
    }
    if (specifier === "@/lib/long-text") return nextResolve(longTextModule, context);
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

const { StreamingBubble } = await import("../components/chat/message-bubble.tsx");
const { createTurnState } = await import("./turn-events.ts");

const NOW = Date.parse("2026-11-30T10:00:30+08:00");
const BATCH_ID = "turn-c-1";
const ACTIVE_TURN = {
  batch_id: BATCH_ID,
  session_id: "wake:88",
  origin: "human",
  started_at: "2026-11-30T10:00:00+08:00",
  turn_index: 1,
};

/** 老后端整个字段都不返回：真删键，不是置 undefined。 */
function withoutTurnIndex(turn: typeof ACTIVE_TURN) {
  const copy: Record<string, unknown> = { ...turn };
  Reflect.deleteProperty(copy, "turn_index");
  return copy as typeof ACTIVE_TURN;
}

function renderStatus(
  activeTurn: typeof ACTIVE_TURN | null,
  lastEventAt: number,
  progress: string | null = null,
): string {
  const originalNow = Date.now;
  Date.now = () => NOW;
  try {
    return renderToStaticMarkup(createElement(StreamingBubble, {
      stream: {
        ...createTurnState(BATCH_ID, NOW - 120_000),
        lastEventAt,
        progress,
      },
      activeTurn,
    }));
  } finally {
    Date.now = originalNow;
  }
}

test("StreamingBubble 组件：未认领只显示等待认领", () => {
  const html = renderStatus(null, NOW - 120_000, "已投递，等待 agent 认领");
  assert.match(html, /已投递，等待 agent 认领/);
  assert.doesNotMatch(html, /可能卡住/);
});

test("StreamingBubble 组件：已认领且事件流在动显示轮次、处理与耗时", () => {
  const html = renderStatus(ACTIVE_TURN, NOW - 1_000, "已投递，等待 agent 认领");
  assert.match(html, /agent 正在处理（第 1 轮，已跑 30 秒）/);
  assert.doesNotMatch(html, /等待 agent 认领|可能卡住/);
});

test("StreamingBubble 组件：轮次随服务端 turn_index 变化（第 7 轮）", () => {
  const html = renderStatus({ ...ACTIVE_TURN, turn_index: 7 }, NOW - 1_000);
  assert.match(html, /第 7 轮/);
});

test("StreamingBubble 组件：缺 turn_index 时不渲染任何轮次文案", () => {
  const html = renderStatus(withoutTurnIndex(ACTIVE_TURN), NOW - 1_000);
  assert.match(html, /agent 正在处理（已跑 30 秒）/);
  assert.doesNotMatch(html, /第/);
});

test("StreamingBubble 组件：已认领且静默满 60 秒才显示可能卡住（同样带轮次）", () => {
  const html = renderStatus(ACTIVE_TURN, NOW - 60_000);
  assert.match(html, /agent 正在处理（第 1 轮，已跑 30 秒）/);
  assert.match(html, /无新输出，可能卡住/);
});
