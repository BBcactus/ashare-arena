/**
 * 「流式气泡 → 落库气泡」交接的接线用例（owner 2026-12-02 正文消失回归）。
 *
 * 单独测 `streamTail` 挡不住这类回归：`48ed504`（#123）就是组件没坏、只是调用点被改掉。
 * 所以这里用 SSR 直接渲染 `AgentChat`，只把气泡组件换成能看见内容的空壳，
 * 断言「结束那一刻正文还在」以及「落库之后不重复出现」。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const BATCH = "turn-run-6246";
const BODY = "30 看竞价，半导体先看分歧。";

// 气泡组件换成空壳：这里只关心「哪块被挂上了」，正文渲染细节由 message-bubble 自己的用例盯
const bubblesModule = "data:text/javascript," + encodeURIComponent(
  [
    // 空壳只回可见文本：data: 模块里拿不到 react 的裸说明符，字符串组件在 SSR 里同样可见
    "export const MessageBubble = ({ role, content }) => `[bubble:${role}]${content}`;",
    "export const StreamingBubble = ({ stream }) => `[stream:${stream.status}]${stream.text}`;",
    "export const TurnFailureRow = () => '[failed]';",
    "export const MessageBubbleSkeleton = () => null;",
  ].join("\n"),
);
const buttonModule =
  "data:text/javascript," +
  encodeURIComponent("export const Button = ({ children }) => children ?? null;");
const typesModule =
  "data:text/javascript," +
  encodeURIComponent("export const parseMessageBlocks = () => null;");

const mocked = new Map<string, string>([
  ["@/components/chat/message-bubble", bubblesModule],
  ["@/components/ui/button", buttonModule],
  ["@/lib/agent-types", typesModule],
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    const mockedUrl = mocked.get(specifier);
    if (mockedUrl) return nextResolve(mockedUrl, context);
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

const { AgentChat } = await import("../components/chat/agent-chat.tsx");
const { createTurnState } = await import("./turn-events.ts");

const NOW = Date.parse("2026-12-02T10:00:30+08:00");

function stream(overrides: Record<string, unknown> = {}) {
  return {
    ...createTurnState(BATCH, NOW - 60_000),
    text: BODY,
    lastEventAt: NOW,
    ...overrides,
  };
}

function render(props: Record<string, unknown>): string {
  return renderToStaticMarkup(
    createElement(AgentChat, {
      items: [],
      pending: [],
      stream: stream(),
      activeTurn: null,
      activeBatchId: BATCH,
      onRetry: () => {},
      ...props,
    } as never),
  );
}

test("AgentChat：done 但 agent 气泡还没落库，正文继续挂在页面上", () => {
  const html = render({ stream: stream({ status: "done" }) });
  assert.match(html, /\[stream:done\]/);
  assert.match(html, new RegExp(BODY));
});

test("AgentChat：done + partial 同样靠流式气泡顶住", () => {
  const html = render({ stream: stream({ status: "done", partial: true }) });
  assert.match(html, /\[stream:done\]/);
});

test("AgentChat：落库那一刻交棒，正文只出现一次", () => {
  const html = render({
    stream: stream({ status: "done" }),
    items: [
      { id: 1, role: "user", content: "看竞价", batch_id: BATCH, meta: null },
      { id: 2, role: "agent", content: BODY, batch_id: BATCH, meta: null },
    ],
  });
  assert.doesNotMatch(html, /\[stream:/);
  assert.equal(html.split(BODY).length - 1, 1);
});

test("AgentChat：规则唤醒轮 active-turn 已回 null，done 的正文仍不消失", () => {
  const html = render({ stream: stream({ status: "done" }), activeBatchId: null });
  assert.match(html, /\[stream:done\]/);
  assert.match(html, new RegExp(BODY));
});

test("AgentChat：失败轮仍然只留失败行，不在末尾再挂流式气泡", () => {
  const html = render({ stream: stream({ status: "error", error: "boom" }) });
  assert.doesNotMatch(html, /\[stream:/);
  assert.match(html, /\[failed\]/);
});

test("AgentChat：乐观 pending 按发送时刻插在后落库的回复前，流式气泡仍在末尾", () => {
  const html = render({
    items: [
      {
        id: 1,
        role: "user",
        content: "Q1",
        batch_id: "turn-a",
        created_at: "2026-12-20T10:00:00+08:00",
        meta: null,
      },
      {
        id: 2,
        role: "agent",
        content: "A1",
        batch_id: "turn-a",
        created_at: "2026-12-20T10:00:05+08:00",
        meta: null,
      },
    ],
    pending: [
      {
        clientMessageId: "p2",
        batchId: "turn-p2",
        agentId: null,
        content: "Q2",
        status: "sending",
        createdAt: Date.parse("2026-12-20T10:00:02+08:00"),
      },
    ],
    stream: stream({ batchId: "turn-next", status: "streaming", text: "A2" }),
    activeBatchId: "turn-next",
  });
  const q1 = html.indexOf("[bubble:user]Q1");
  const q2 = html.indexOf("[bubble:user]Q2");
  const a1 = html.indexOf("[bubble:agent]A1");
  const a2 = html.indexOf("[stream:streaming]A2");
  assert.ok(q1 >= 0 && q2 >= 0 && a1 >= 0 && a2 >= 0, html);
  assert.ok(q1 < q2, "Q1 在 Q2 之前");
  assert.ok(q2 < a1, "后落库的 A1 不能把 Q2 顶到自己前面");
  assert.ok(a1 < a2, "新一轮流式回答在历史之后");
});
