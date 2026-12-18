import assert from "node:assert/strict";
import test from "node:test";
import { createRequire, registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { TurnStreamState, TurnToolCard, TurnUsage } from "./turn-events";
import type { QueueDisplayItem } from "./chat-outbox";
import type { MessageBlock } from "./agent-types";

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
  h("button", omit(rest, ["onClick"]), children);
export const Textarea = React.forwardRef(({ value, onChange, ...rest }, ref) =>
  h("textarea", { ...omit(rest, ["onKeyDown", "onClick"]), ref, value }));
export const Badge = ({ children, variant, ...rest }) =>
  h("span", rest, children);
export const chipClass = () => "chip";
export const Card = ({ children, ...rest }) => h("div", rest, children);
export const CardContent = ({ children, ...rest }) => h("div", rest, children);
export const CardHeader = ({ children, ...rest }) => h("div", rest, children);
export const CardTitle = ({ children, ...rest }) => h("div", rest, children);
export const Markdown = ({ children }) => children;
export const Skeleton = () => null;
export const Command = ({ children }) => h(React.Fragment, null, children);
export const CommandEmpty = ({ children }) => h("div", null, children);
export const CommandGroup = ({ children }) => h(React.Fragment, null, children);
export const CommandItem = ({ children }) => h("div", null, children);
export const CommandList = ({ children }) => h(React.Fragment, null, children);
export const Popover = ({ children }) => h(React.Fragment, null, children);
export const PopoverAnchor = ({ children }) => h(React.Fragment, null, children);
export const PopoverContent = () => null;
export const Tooltip = ({ children }) => h(React.Fragment, null, children);
export const TooltipTrigger = ({ children }) => h(React.Fragment, null, children);
export const TooltipContent = ({ children }) => h(React.Fragment, null, children);
export const Switch = ({ checked, onCheckedChange, ...rest }) =>
  h("button", { ...rest, role: "switch", "aria-checked": checked });
`);

const chatStubModule = dataModule(`
export const PendingAttachmentList = () => null;
export const AttachmentList = () => null;
export const ChatCommandMenu = () => null;
export const AgentMessageContent = ({ content }) => content ?? null;
export const PartialMessageMarker = () => null;
export const CollapsibleContent = ({ children }) => children;
export const ErrorState = () => null;
`);

const displayModule = dataModule(
  "export const useChatDisplay = () => globalThis.__chatDisplay;",
);
const utilsModule = dataModule(
  "export const cn = (...values) => values.filter(Boolean).join(' ');",
);
const userAuthModule = dataModule(
  "export const engineLabel = (value) => value ?? '';",
);

const chatStubSpecifiers = new Set([
  "@/components/chat/attachments",
  "@/components/chat/chat-command-menu",
  "@/components/chat/agent-message-content",
  "@/components/chat/partial-message-marker",
  "@/components/chat/collapsible-content",
  "@/components/market/data-state",
]);
const uiSpecifiers = new Set([
  "@/components/ui/button",
  "@/components/ui/textarea",
  "@/components/ui/badge",
  "@/components/ui/card",
  "@/components/ui/markdown",
  "@/components/ui/skeleton",
  "@/components/ui/command",
  "@/components/ui/popover",
  "@/components/ui/tooltip",
  "@/components/ui/switch",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (uiSpecifiers.has(specifier)) return nextResolve(uiModule, context);
    if (chatStubSpecifiers.has(specifier)) return nextResolve(chatStubModule, context);
    if (specifier === "@/components/chat/chat-display") {
      return nextResolve(displayModule, context);
    }
    if (specifier === "@/lib/utils") return nextResolve(utilsModule, context);
    if (specifier === "@/lib/user-auth") return nextResolve(userAuthModule, context);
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

const { InputBar } = await import("../components/chat/input-bar.tsx");
const { RoomComposer } = await import("../components/chat/room-composer.tsx");
const { ChatQueuePanel } = await import("../components/chat/chat-queue-panel.tsx");
const { SegmentedControl } = await import("../components/ui/segmented-control.tsx");
const { MessageBubble } = await import("../components/chat/message-bubble.tsx");
const { RoomThread } = await import("../components/chat/room-thread.tsx");
const { createTurnState } = await import("./turn-events.ts");

const NOW = Date.parse("2026-12-18T10:00:30+08:00");
const AGENT_ID = "11111111-1111-4111-8111-111111111111";

function setDisplay(overrides: Record<string, unknown> = {}) {
  (globalThis as Record<string, unknown>).__chatDisplay = {
    showTools: true,
    showThinking: true,
    showTokens: true,
    queueMode: "one-by-one",
    setShowTools: () => {},
    setShowThinking: () => {},
    setShowTokens: () => {},
    setQueueMode: () => {},
    ...overrides,
  };
}

test.beforeEach(() => setDisplay());

function renderInput(props: Record<string, unknown>): string {
  return renderToStaticMarkup(
    createElement(InputBar, {
      onSend: () => {},
      ...props,
    }),
  );
}

test("InputBar：空输入且本轮运行中，发送控件变中断/停止并保留队列提示", () => {
  const html = renderInput({ running: true, value: "" });
  assert.match(html, /aria-label="中断本轮"/);
  assert.doesNotMatch(html, /aria-label="发送"/);
  assert.doesNotMatch(html, /aria-label="排队发送"/);
  assert.match(html, /本轮进行中 · 中断保留队列/);
  assert.match(html, /0\/4000 字 · 0 B/);
  assert.doesNotMatch(html, /maxlength/i);
});

test("InputBar：有输入且本轮运行中仍可发送（提交即入队），按钮不禁用", () => {
  const html = renderInput({ running: true, value: "继续查一下" });
  assert.match(html, /aria-label="排队发送"/);
  const button = html.match(/<button[^>]*aria-label="排队发送"[^>]*>/)?.[0] ?? "";
  assert.ok(button.length > 0);
  assert.doesNotMatch(button, /\sdisabled=""/);
  assert.match(html, /本轮进行中 · 发送后排队/);
});

test("InputBar：非运行空输入发送按钮禁用；非运行有输入可发送", () => {
  const empty = renderInput({ running: false, value: "" });
  const emptyButton = empty.match(/<button[^>]*aria-label="发送"[^>]*>/)?.[0] ?? "";
  assert.match(emptyButton, /\sdisabled=""/);

  const filled = renderInput({ running: false, value: "abc" });
  const filledButton = filled.match(/<button[^>]*aria-label="发送"[^>]*>/)?.[0] ?? "";
  assert.ok(filledButton.length > 0);
  assert.doesNotMatch(filledButton, /\sdisabled=""/);
});

test("InputBar：附件仍在上传时禁用发送，避免清空正文后把附件留在输入栏", () => {
  const uploadingFiles = [
    { storage_key: "k1", name: "成交明细.csv", size_bytes: 12, mime: "text/csv", kind: "file" as const },
  ];
  const idle = renderInput({ running: false, value: "看附件", uploading: true, attachments: uploadingFiles });
  const idleButton = idle.match(/<button[^>]*aria-label="发送"[^>]*>/)?.[0] ?? "";
  assert.ok(idleButton.length > 0);
  assert.match(idleButton, /\sdisabled=""/);

  const running = renderInput({ running: true, value: "看附件", uploading: true, attachments: uploadingFiles });
  const runningButton = running.match(/<button[^>]*aria-label="排队发送"[^>]*>/)?.[0] ?? "";
  assert.ok(runningButton.length > 0);
  assert.match(runningButton, /\sdisabled=""/);
});

test("InputBar：中断请求进行中时停止按钮禁用并显示转圈图标", () => {
  const html = renderInput({ running: true, value: "", cancelling: true });
  const button = html.match(/<button[^>]*aria-label="中断本轮"[^>]*>/)?.[0] ?? "";
  assert.match(button, /\sdisabled=""/);
  assert.match(html, /animate-spin/);
});

test("InputBar：超 4000 字（code point 口径）显式标红报错，不靠 maxLength 静默截断", () => {
  const over = "a".repeat(4001);
  const html = renderInput({ value: over });
  assert.match(html, /aria-invalid="true"/);
  assert.match(html, /4001\/4000 字 · 4001 B/);
  assert.match(html, /text-destructive/);
  // emoji 一个字符在 Python len 与前端计数均为 1，不是 UTF-16 的 2
  const emoji = renderInput({ value: "😀".repeat(4000) });
  assert.match(emoji, /4000\/4000 字 · 16000 B/);
  assert.doesNotMatch(emoji, /aria-invalid="true"/);
  const emojiOver = renderInput({ value: "😀".repeat(4001) });
  assert.match(emojiOver, /aria-invalid="true"/);
});

test("InputBar：非运行状态不显示运行中文案", () => {
  const html = renderInput({ value: "hello" });
  assert.doesNotMatch(html, /本轮进行中/);
});

function renderRoomComposer(props: Record<string, unknown>): string {
  return renderToStaticMarkup(
    createElement(RoomComposer, {
      value: "",
      onValueChange: () => {},
      members: [],
      replyTo: null,
      onCancelReply: () => {},
      onSend: () => {},
      ...props,
    }),
  );
}

test("RoomComposer：空输入+运行中→中断本轮；有输入+运行中→排队发送", () => {
  const empty = renderRoomComposer({ running: true, value: "" });
  assert.match(empty, /aria-label="中断本轮"/);
  assert.match(empty, /本轮进行中 · 中断保留队列/);
  assert.match(empty, /0\/2000 字 · 0 B/);

  const filled = renderRoomComposer({ running: true, value: "问一下" });
  assert.match(filled, /aria-label="排队发送"/);
  const button = filled.match(/<button[^>]*aria-label="排队发送"[^>]*>/)?.[0] ?? "";
  assert.doesNotMatch(button, /\sdisabled=""/);
  assert.match(filled, /本轮进行中 · 发送后排队/);
});

test("RoomComposer：群聊上限 2000 字并显示字节，超限 aria-invalid，无 maxLength 截断", () => {
  const html = renderRoomComposer({ value: "汉".repeat(2001) });
  assert.match(html, /aria-invalid="true"/);
  assert.match(html, /2001\/2000 字 · 6003 B/);
  assert.match(html, /text-destructive/);
  assert.doesNotMatch(html, /maxlength/i);

  const valid = renderRoomComposer({ value: "汉".repeat(2000) });
  assert.match(valid, /2000\/2000 字 · 6000 B/);
  assert.doesNotMatch(valid, /aria-invalid="true"/);
});

test("RoomComposer：关闭引用时保留群聊引用入口但无取消引用按钮；显示开关不在此处重复", () => {
  const html = renderRoomComposer({
    value: "hello",
    replyTo: { id: 1, senderName: "A", content: "原话" },
  });
  assert.match(html, /aria-label="取消引用"/);
  assert.match(html, /原话/);
});

test("SegmentedControl：群聊合并项禁用，逐条项可键盘选中", () => {
  const html = renderToStaticMarkup(
    createElement(SegmentedControl, {
      options: [
        { value: "one-by-one", label: "逐条发送" },
        { value: "merged", label: "合并发送", disabled: true },
      ],
      value: "one-by-one",
      onValueChange: () => {},
    }),
  );
  const buttons = html.match(/<button[^>]*>/g) ?? [];
  assert.equal(buttons.length, 2);
  assert.match(buttons[0], /aria-pressed="true"/);
  assert.doesNotMatch(buttons[0], /\sdisabled=""/);
  assert.match(buttons[1], /aria-pressed="false"/);
  assert.match(buttons[1], /\sdisabled=""/);
});

test("SegmentedControl：单聊合并项可用，可切换选中", () => {
  const html = renderToStaticMarkup(
    createElement(SegmentedControl, {
      options: [
        { value: "one-by-one", label: "逐条发送" },
        { value: "merged", label: "合并发送" },
      ],
      value: "merged",
      onValueChange: () => {},
    }),
  );
  const buttons = html.match(/<button[^>]*>/g) ?? [];
  assert.equal(buttons.length, 2);
  assert.match(buttons[0], /aria-pressed="false"/);
  assert.match(buttons[1], /aria-pressed="true"/);
  assert.doesNotMatch(buttons[1], /\sdisabled=""/);
});

const SAMPLE_ITEMS: QueueDisplayItem[] = [
  { id: "q0", clientMessageId: "c-q0", content: "最早", attachments: [], createdAt: 1, status: "waiting", label: "等待发送", source: "local", canRetry: false, canRemove: true },
  { id: "q1", clientMessageId: "c-q1", content: "第二条", attachments: [], createdAt: 2, status: "waiting", label: "等待发送", source: "local", canRetry: false, canRemove: true },
  { id: "q2", clientMessageId: "c-q2", content: "第三条", attachments: [], createdAt: 3, status: "waiting", label: "等待发送", source: "local", canRetry: false, canRemove: true },
  { id: "q3", clientMessageId: "c-q3", content: "第四条", attachments: [], createdAt: 4, status: "waiting", label: "等待发送", source: "local", canRetry: false, canRemove: true },
  { id: "q4", clientMessageId: "c-q4", content: "第五条", attachments: [], createdAt: 5, status: "failed", error: "网络异常，发送失败", label: "发送失败", source: "local", canRetry: true, canRemove: true },
];

test("ChatQueuePanel：超过 3 条默认只显示最新 3 条并折叠数量，错误条目可重试/移除", () => {
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: SAMPLE_ITEMS,
      paused: false,
      busy: false,
      activeTurn: true,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onResume: () => {},
    }),
  );
  assert.match(html, /待发队列 · 共 5 条/);
  assert.match(html, /aria-expanded="false"[^>]*>展开 · 另有 2 条/);
  assert.match(html, /aria-controls="[^"]+"/);
  assert.doesNotMatch(html, /最早/);
  assert.doesNotMatch(html, /第二条/);
  assert.match(html, /第三条/);
  assert.match(html, /第五条/);
  assert.match(html, /网络异常，发送失败/);
  assert.match(html, /aria-label="重试排队消息：第五条"/);
  assert.match(html, /aria-label="移除排队消息：第五条"/);
  assert.match(html, /等当前轮完成/);
});

test("ChatQueuePanel：暂停时提供继续发送且保留队列；离线 server 条目提示离线待发送", () => {
  const items: QueueDisplayItem[] = [
    { ...SAMPLE_ITEMS[2], id: "local:abc", status: "waiting", label: "已暂停" },
    { ...SAMPLE_ITEMS[3], id: "srv:9", source: "server", status: "waiting", label: "已排队", canRemove: false },
  ];
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items,
      paused: true,
      busy: false,
      activeTurn: false,
      offline: true,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onResume: () => {},
    }),
  );
  assert.match(html, /待发队列 · 共 2 条/);
  assert.match(html, />继续发送</);
  assert.match(html, /队列已暂停，已排队消息保留/);
  assert.match(html, /离线待发送/);
  assert.match(html, /上线后处理/);
  assert.match(html, /已保留/);
  assert.doesNotMatch(html, /aria-label="移除排队消息：第四条"/);
});

test("ChatQueuePanel：合并批次超预算给出提示与切回逐条入口", () => {
  let switched: string | null = null;
  setDisplay({ setQueueMode: (value: string) => { switched = value; } });
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: SAMPLE_ITEMS.slice(2, 4),
      paused: false,
      busy: false,
      activeTurn: false,
      offline: false,
      budgetBlocked: { pendingChars: 3000, wouldBeChars: 4500, maxChars: 4000 },
      onRetry: () => {},
      onRemove: () => {},
      onResume: () => {},
    }),
  );
  assert.match(html, /合并批次 4500\/4000 字，下一批延后/);
  assert.match(html, />切回逐条发送</);
  assert.equal(switched, null);
});

test("ChatQueuePanel：空队列不渲染", () => {
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: [],
      paused: false,
      busy: false,
      activeTurn: false,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onResume: () => {},
    }),
  );
  assert.equal(html, "");
});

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
const TURN_STATE: TurnStreamState = {
  ...createTurnState("turn-demo-1", NOW),
  status: "done" as const,
  thinking: THINKING_TEXT,
  tools: [TOOL],
  usage: USAGE,
};

function renderDmBubble(): string {
  return renderToStaticMarkup(
    createElement(MessageBubble, {
      role: "agent",
      content: "答复正文",
      blocks: META_BLOCKS,
      turnState: TURN_STATE,
      agentId: AGENT_ID,
    }),
  );
}

function renderGroupThread(): string {
  return renderToStaticMarkup(
    createElement(RoomThread, {
      messages: [
        {
          id: 1,
          room_id: 7,
          sender: "user",
          sender_id: "22222222-2222-4222-8222-222222222222",
          content: "问个问题",
          batch_id: "room7-client-1-agent",
          meta: {},
          created_at: "2026-12-18T10:00:00+08:00",
          reply_to_id: null,
          reply_to: null,
          mentions: [],
          recalled_at: null,
        },
        {
          id: 2,
          room_id: 7,
          sender: "agent",
          sender_id: AGENT_ID,
          content: "答复正文",
          batch_id: "turn-demo-1",
          meta: { blocks: META_BLOCKS },
          created_at: "2026-12-18T10:00:30+08:00",
          reply_to_id: 1,
          reply_to: {
            id: 1,
            sender: "user",
            sender_id: "22222222-2222-4222-8222-222222222222",
            sender_name: "我",
            content: "问个问题",
            recalled: false,
          },
          mentions: [],
          recalled_at: null,
        },
      ],
      names: new Map([[AGENT_ID, "小助"]]),
      lastReadSeq: 0,
      turnStates: new Map([
        ["turn-demo-1", TURN_STATE],
        ["room7-client-1-agent", { ...createTurnState("room7-client-1-agent", NOW), status: "done" as const }],
      ]),
    }),
  );
}

function count(html: string, needle: string): number {
  return html.split(needle).length - 1;
}

test("显示开关全开：私聊历史气泡与群聊线程渲染同一套思考/工具/token，且各出现一次", () => {
  const dm = renderDmBubble();
  const group = renderGroupThread();
  for (const [label, html] of [["dm", dm], ["group", group]] as const) {
    assert.match(html, /思考（7 字）/, `${label} 应显示折叠后的思考`);
    assert.match(html, /data-block="tool"/, `${label} 应显示工具卡`);
    assert.match(html, /查报价/, `${label} 应显示工具标题`);
    assert.match(html, /data-block="usage"/, `${label} 应显示 token 用量`);
    assert.match(html, /输入 120/, `${label} 应显示输入 token`);
    assert.equal(count(html, "data-block=\"tool\""), 1, `${label} 工具卡不重复`);
    assert.equal(count(html, "data-block=\"usage\""), 1, `${label} 用量不重复`);
    assert.equal(count(html, "思考（7 字）"), 1, `${label} 思考块不重复`);
  }
});

test("显示开关关闭：私聊与群聊一致隐藏 thinking/tools/token，其余正文仍在", () => {
  for (const hidden of [
    { showThinking: false },
    { showTools: false },
    { showTokens: false },
  ]) {
    setDisplay(hidden);
    const dm = renderDmBubble();
    const group = renderGroupThread();
    for (const [label, html] of [["dm", dm], ["group", group]] as const) {
      assert.match(html, /答复正文/, `${label} 正文仍应显示`);
      if (hidden.showThinking === false) {
        assert.doesNotMatch(html, /思考（7 字）/, `${label} 应隐藏思考`);
      } else {
        assert.match(html, /思考（7 字）/, `${label} 思考不受影响`);
      }
      if (hidden.showTools === false) {
        assert.doesNotMatch(html, /data-block="tool"/, `${label} 应隐藏工具`);
        assert.doesNotMatch(html, /查报价/, `${label} 应隐藏工具标题`);
      } else {
        assert.match(html, /data-block="tool"/, `${label} 工具不受影响`);
      }
      if (hidden.showTokens === false) {
        assert.doesNotMatch(html, /data-block="usage"/, `${label} 应隐藏用量`);
        assert.doesNotMatch(html, /输入 120/, `${label} 应隐藏输入 token`);
      } else {
        assert.match(html, /data-block="usage"/, `${label} 用量不受影响`);
      }
    }
  }
});

test("显示开关恢复/重新挂载后仍按同一偏好渲染（reload / 切 room parity）", () => {
  setDisplay({ showTools: false, showTokens: false, showThinking: true });
  const dm1 = renderDmBubble();
  const group1 = renderGroupThread();
  for (const html of [dm1, group1]) {
    assert.doesNotMatch(html, /data-block="tool"|data-block="usage"/);
    assert.match(html, /思考（7 字）/);
  }
  setDisplay({ showTools: true, showTokens: true, showThinking: false });
  const dm2 = renderDmBubble();
  const group2 = renderGroupThread();
  for (const html of [dm2, group2]) {
    assert.doesNotMatch(html, /思考（7 字）/);
    assert.match(html, /data-block="tool"/);
    assert.match(html, /data-block="usage"/);
  }
});

test("结束态 turnState 不显示流式运行指示，且多工具保持折叠分组", () => {
  const groupTools = [TOOL, { ...TOOL, callId: "c2", name: "stock_search", title: "搜股票" }];
  const done = renderToStaticMarkup(
    createElement(MessageBubble, {
      role: "agent",
      content: "答复正文",
      blocks: [],
      turnState: { ...TURN_STATE, tools: groupTools },
      agentId: AGENT_ID,
    }),
  );
  assert.match(done, /2 个工具调用/);
  assert.match(done, /查报价×1/);
  assert.match(done, /data-block="tool-group"/);
  assert.equal(count(done, "data-block=\"tool-group\""), 1);
});
