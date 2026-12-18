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
import {
  buildQueueDisplay,
  buildServerQueueDisplay,
  mergeServerQueueDisplay,
  reconcileOutbox,
  type QueueDisplayItem,
  type ServerQueueItemFact,
} from "./chat-outbox.ts";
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
export const Label = ({ children, ...rest }) => h("label", rest, children);
export const Dialog = ({ open, children }) =>
  open ? h(React.Fragment, null, children) : null;
export const DialogContent = ({ children, ...rest }) =>
  h("div", { role: "dialog", ...rest }, children);
export const DialogHeader = ({ children }) => h("div", null, children);
export const DialogTitle = ({ children }) => h("h2", null, children);
export const DialogDescription = ({ children }) => h("p", null, children);
export const DialogFooter = ({ children }) => h("div", null, children);
export const DropdownMenu = ({ modal, children }) =>
  modal === undefined
    ? h("div", null, children)
    : h("div", { "data-dropdown-modal": String(modal) }, children);
export const DropdownMenuTrigger = ({ children }) => children;
export const DropdownMenuContent = ({ children, ...rest }) =>
  h("div", { role: "menu", ...rest }, children);
export const DropdownMenuItem = ({ children, disabled, ...rest }) =>
  h("button", { type: "button", role: "menuitem", disabled, ...rest }, children);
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
  "@/components/ui/label",
  "@/components/ui/dialog",
  "@/components/ui/dropdown-menu",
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
const {
  ChatQueuePanel,
  pickQueueFocusTarget,
  isVisibleFocusTarget,
  resolveQueueDialogFocus,
} = await import("../components/chat/chat-queue-panel.tsx");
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

test("ChatQueuePanel：超过 3 条默认只显示最新 3 条并折叠数量，错误条目可重试/删除", () => {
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
  assert.match(html, /aria-label="删除排队消息：第五条"/);
  assert.match(html, /group-hover:flex/);
  assert.match(html, /group-focus-within:flex/);
  assert.match(html, /aria-label="更多队列操作：第五条"/);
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
  assert.doesNotMatch(html, /aria-label="删除排队消息：第四条"/);
});

const SERVER_QUEUED_ITEMS: QueueDisplayItem[] = [
  {
    id: "server:queue:10",
    clientMessageId: "cm-10",
    content: "最早普通项",
    attachments: [],
    createdAt: 1,
    source: "server",
    status: "waiting",
    label: "已排队",
    serverState: "queued",
    version: 2,
    priorityOrder: null,
    isPriority: false,
    canEdit: true,
    canPromote: true,
    canRetry: false,
    canRemove: true,
    delivery: { deliverable: false, blocked_reason: "busy" },
  },
  {
    id: "server:queue:12",
    clientMessageId: "cm-12",
    content: "已提升优先项",
    attachments: [{ storage_key: "k", name: "研报.pdf", size_bytes: 12, mime: "application/pdf", kind: "file" }],
    attachmentNames: ["研报.pdf"],
    createdAt: 3,
    source: "server",
    status: "waiting",
    label: "已排队",
    serverState: "queued",
    version: 1,
    priorityOrder: 1,
    isPriority: true,
    canEdit: true,
    canPromote: false,
    canRetry: false,
    canRemove: true,
    delivery: { deliverable: false, blocked_reason: "busy" },
  },
  {
    id: "server:queue:11",
    clientMessageId: "cm-11",
    content: "第二普通项",
    attachments: [],
    createdAt: 2,
    source: "server",
    status: "waiting",
    label: "已排队",
    serverState: "queued",
    version: 0,
    priorityOrder: null,
    isPriority: false,
    canEdit: true,
    canPromote: true,
    canRetry: false,
    canRemove: true,
    delivery: { deliverable: false, blocked_reason: "busy" },
  },
];

test("ChatQueuePanel：服务端 queued 项 hover/focus/触屏提供编辑、立即发送、删除且优先项标注当前轮结束后发送", () => {
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: SERVER_QUEUED_ITEMS,
      paused: false,
      busy: false,
      activeTurn: true,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
    }),
  );
  assert.match(html, /aria-label="编辑排队消息：已提升优先项"/);
  assert.match(html, /aria-label="立即发送排队消息：最早普通项"/);
  assert.match(html, /aria-label="删除排队消息：已提升优先项"/);
  assert.match(html, /aria-label="更多队列操作：已提升优先项"/);
  assert.match(html, /class="[^"]*group-hover:flex[^"]*group-focus-within:flex[^"]*"/);
  assert.match(html, /\[@media\(hover:hover\)\]:hidden/);
  assert.match(html, /data-priority="true"/);
  assert.match(html, /优先 · 当前轮结束后发送/);
  assert.match(html, /data-queue-item="server:queue:12" data-priority="true"/);
  assert.match(html, /等当前轮完成/);
  assert.doesNotMatch(html, /已打断|已暂停|steer|resume/);
  // 已提升项不再显示「立即发送」；附件计数保留
  assert.doesNotMatch(html, /aria-label="立即发送排队消息：已提升优先项"/);
  assert.match(html, /研报\.pdf/);
  // 服务端顺序优先项在前，普通项保持原 FIFO，不按 createdAt 重排
  const firstPriority = html.indexOf("已提升优先项");
  const ordinary = html.indexOf("最早普通项");
  assert.ok(firstPriority >= 0 && ordinary > firstPriority);
});

test("ChatQueuePanel：已 claim/不可操作项不提供编辑与立即发送，只保留可用动作", () => {
  const claimed: QueueDisplayItem[] = [
    {
      ...SERVER_QUEUED_ITEMS[0],
      id: "server:queue:20",
      clientMessageId: "cm-20",
      content: "派发中消息",
      status: "waiting",
      label: "派发中",
      serverState: "claimed",
      canEdit: false,
      canPromote: false,
      canRemove: false,
    },
  ];
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: claimed,
      paused: false,
      busy: false,
      activeTurn: true,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
    }),
  );
  assert.match(html, /正在投递指令/);
  assert.doesNotMatch(html, /aria-label="编辑排队消息：派发中消息"/);
  assert.doesNotMatch(html, /aria-label="立即发送排队消息：派发中消息"/);
  assert.doesNotMatch(html, /aria-label="删除排队消息：派发中消息"/);
  const claimedRow = html.match(/<li[^>]*data-queue-item="server:queue:20"[^>]*>/)?.[0] ?? "";
  assert.ok(claimedRow.length > 0);
  assert.doesNotMatch(claimedRow, /tabindex="0"/);
  assert.doesNotMatch(html, /aria-label="更多队列操作：派发中消息"/);
});

test("ChatQueuePanel：可操作行本身是键盘 Tab 入口，聚焦后仍只在 hover/focus-within 显出动作区", () => {
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: SERVER_QUEUED_ITEMS,
      paused: false,
      busy: false,
      activeTurn: true,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
    }),
  );
  const ordinaryRow =
    html.match(/<li[^>]*data-queue-item="server:queue:10"[\s\S]*?<\/li>/)?.[0] ?? "";
  assert.ok(ordinaryRow.length > 0);
  assert.match(ordinaryRow, /tabindex="0"/);
  assert.match(ordinaryRow, /aria-label="待发消息：最早普通项"/);
  assert.match(ordinaryRow, /focus-within:ring-2/);
  assert.match(
    ordinaryRow,
    /class="hidden [^"]*group-hover:flex[^"]*group-focus-within:flex[^"]*group-focus-within:opacity-100[^"]*"/,
  );
  const edit = ordinaryRow.indexOf('aria-label="编辑排队消息：最早普通项"');
  const promote = ordinaryRow.indexOf('aria-label="立即发送排队消息：最早普通项"');
  const remove = ordinaryRow.indexOf('aria-label="删除排队消息：最早普通项"');
  assert.ok(edit > 0 && promote > edit && remove > promote);
});

test("ChatQueuePanel：无操作行与 busy 期间不产生空 tab stop，触屏更多入口随之禁用", () => {
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: [SERVER_QUEUED_ITEMS[0]],
      paused: false,
      busy: true,
      activeTurn: false,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
    }),
  );
  const row = html.match(/<li[^>]*data-queue-item="server:queue:10"[^>]*>/)?.[0] ?? "";
  assert.ok(row.length > 0);
  assert.doesNotMatch(row, /tabindex="0"/);
  const moreButton =
    html.match(/<button[^>]*aria-label="更多队列操作：最早普通项"[^>]*>/)?.[0] ?? "";
  assert.ok(moreButton.length > 0);
  assert.match(moreButton, /\sdisabled=""/);
  assert.equal((html.match(/tabindex="0"/g) ?? []).length, 0);
});

test("ChatQueuePanel：触屏更多菜单使用非模态层，菜单项覆盖编辑/立即发送/删除", () => {
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items: [SERVER_QUEUED_ITEMS[0]],
      paused: false,
      busy: false,
      activeTurn: false,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
    }),
  );
  assert.equal(
    (html.match(/data-dropdown-modal="false"/g) ?? []).length,
    1
  );
  assert.doesNotMatch(html, /data-dropdown-modal="true"/);
  const menuStart = html.indexOf('role="menu"');
  assert.ok(menuStart >= 0);
  const menu = html.slice(menuStart, html.indexOf("</div>", menuStart));
  const edit = menu.indexOf(">编辑<");
  const promote = menu.indexOf(">立即发送<");
  const remove = menu.indexOf(">删除<");
  assert.ok(edit >= 0 && promote > edit && remove > promote);
});

test("源码接线：三种菜单动作各自打开同一编辑/确认弹窗，关闭统一走焦点回退且不直接改 body.style", () => {
  const source = readFileSync(
    new URL("../components/chat/chat-queue-panel.tsx", import.meta.url),
    "utf8",
  );
  assert.match(source, /<DropdownMenu\s+modal=\{false\}/);
  assert.ok(source.includes("onSelect={() => selectMenuDialog(() => openEdit(item))}"));
  assert.ok(
    source.includes('selectMenuDialog(() => openConfirm("promote", item))'),
  );
  assert.ok(
    source.includes('selectMenuDialog(() => openConfirm("delete", item))'),
  );
  assert.equal(
    source.split("onCloseAutoFocus={handleDialogCloseAutoFocus}").length - 1,
    2,
  );
  assert.ok(source.includes("dialogOutcomeRef.current = { kind }"));
  assert.ok(source.includes("pickQueueFocusTarget(panel"));
  assert.ok(source.includes("resolveQueueDialogFocus({"));
  assert.ok(source.includes("document.activeElement !== target"));
  assert.ok(source.includes("export function isVisibleFocusTarget("));
  assert.ok(source.includes('panel.querySelector<HTMLElement>("button:not([disabled])")'));
  assert.ok(source.includes('document.querySelector<HTMLElement>("textarea:not([disabled])")'));
  assert.doesNotMatch(source, /if \(opener\?\.isConnected\) return;/);
  assert.doesNotMatch(source, /body\.style/);
});

function makeFocusPanel(
  rows: Array<{ id: string; tabindex: string | null }>,
) {
  const elements = rows.map(({ id, tabindex }) => ({
    id,
    getAttribute(name: string) {
      if (name === "data-queue-item") return id;
      if (name === "tabindex") return tabindex;
      return null;
    },
  }));
  const panel = {
    querySelectorAll(selector: string) {
      assert.equal(selector, "[data-queue-item]");
      return elements as unknown as NodeListOf<HTMLElement>;
    },
  } as unknown as Pick<HTMLElement, "querySelectorAll">;
  return { panel, elements };
}

test("焦点回退：优先原可操作行；删除/重新派发后跳过被排除行落到相邻可操作行", () => {
  const keep = makeFocusPanel([
    { id: "a", tabindex: "0" },
    { id: "b", tabindex: "0" },
    { id: "c", tabindex: null },
  ]);
  assert.equal(
    pickQueueFocusTarget(keep.panel, { preferredRowId: "b", preferredIndex: 1 }),
    keep.elements[1],
  );

  // 原行已从 DOM 移除：从原位置向后找最近可操作行
  const deleted = makeFocusPanel([
    { id: "a", tabindex: "0" },
    { id: "c", tabindex: null },
    { id: "d", tabindex: "0" },
  ]);
  assert.equal(
    pickQueueFocusTarget(deleted.panel, {
      preferredRowId: "b",
      preferredIndex: 1,
      excludeRowId: "b",
    }),
    deleted.elements[2],
  );

  // 原行仍在 DOM 但已不可操作/被排除：跳过它取后面的可操作行
  const promoted = makeFocusPanel([
    { id: "a", tabindex: "0" },
    { id: "b", tabindex: "0" },
    { id: "c", tabindex: "0" },
  ]);
  assert.equal(
    pickQueueFocusTarget(promoted.panel, {
      preferredRowId: "b",
      preferredIndex: 1,
      excludeRowId: "b",
    }),
    promoted.elements[2],
  );

  // 删除末行时回退到前面的可操作行
  const tail = makeFocusPanel([
    { id: "a", tabindex: "0" },
    { id: "c", tabindex: null },
  ]);
  assert.equal(
    pickQueueFocusTarget(tail.panel, {
      preferredRowId: "b",
      preferredIndex: 1,
      excludeRowId: "b",
    }),
    tail.elements[0],
  );

  // 全是无操作行时不制造空焦点目标
  const inert = makeFocusPanel([
    { id: "a", tabindex: null },
    { id: "b", tabindex: null },
  ]);
  assert.equal(
    pickQueueFocusTarget(inert.panel, { preferredRowId: "a", preferredIndex: 0 }),
    null,
  );
  assert.equal(
    pickQueueFocusTarget(null, { preferredRowId: "a", preferredIndex: 0 }),
    null,
  );
});

function makeFocusElement(options: {
  connected?: boolean;
  disabled?: boolean;
  hiddenAncestor?: boolean;
  rects?: number;
  visibility?: "visible" | "hidden";
} = {}) {
  return {
    isConnected: options.connected ?? true,
    disabled: options.disabled ?? false,
    ownerDocument: {
      defaultView: options.visibility
        ? {
            getComputedStyle: () => ({
              display: "inline-block",
              visibility: options.visibility,
            }),
          }
        : undefined,
    },
    closest: () => (options.hiddenAncestor ? {} : null),
    getClientRects: () =>
      Array.from({ length: options.rects ?? 1 }, () => ({})),
  } as unknown as HTMLElement;
}

test("焦点恢复：键盘关闭弹窗时原触发按钮已失焦 display:none，改落回仍可见的可操作行", () => {
  const hiddenOpener = makeFocusElement({ rects: 0 });
  const hiddenStyleOpener = makeFocusElement({ visibility: "hidden" });
  const visibleOpener = makeFocusElement();
  const row = makeFocusElement();

  assert.equal(isVisibleFocusTarget(hiddenOpener), false);
  assert.equal(isVisibleFocusTarget(hiddenStyleOpener), false);
  assert.equal(isVisibleFocusTarget(makeFocusElement({ connected: false })), false);
  assert.equal(isVisibleFocusTarget(makeFocusElement({ disabled: true })), false);
  assert.equal(isVisibleFocusTarget(makeFocusElement({ hiddenAncestor: true })), false);
  assert.equal(isVisibleFocusTarget(visibleOpener), true);
  assert.equal(isVisibleFocusTarget(null), false);

  // opener 仍 isConnected 但动作区已 display:none：不能直接交还给它，否则落回 body。
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: null,
      opener: hiddenOpener,
      fallback: row,
    }),
    row,
  );
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: "edit",
      opener: hiddenStyleOpener,
      fallback: row,
    }),
    row,
  );
  // 鼠标悬停/菜单触发按钮确实仍可见时，优先还给原触发项。
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: "edit",
      opener: visibleOpener,
      fallback: row,
    }),
    visibleOpener,
  );
  // 提升/删除成功后原触发项会被替换或移除，即便可见也落到相邻行。
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: "promote",
      opener: visibleOpener,
      fallback: row,
    }),
    row,
  );
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: "delete",
      opener: visibleOpener,
      fallback: row,
    }),
    row,
  );
  // 没有可用行/面板目标时只保留可见触发项；隐藏触发项返回 null。
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: null,
      opener: visibleOpener,
      fallback: null,
    }),
    visibleOpener,
  );
  assert.equal(
    resolveQueueDialogFocus({
      outcomeKind: null,
      opener: hiddenOpener,
      fallback: null,
    }),
    null,
  );
});

test("ChatQueuePanel：本机失败项也可键盘进入且只提供重试/删除", () => {
  const html = renderQueuePanel([SAMPLE_ITEMS[4]]);
  const row = html.match(/<li[^>]*data-queue-item="q4"[^>]*>/)?.[0] ?? "";
  assert.ok(row.length > 0);
  assert.match(row, /tabindex="0"/);
  assert.match(html, /aria-label="重试排队消息：第五条"/);
  assert.match(html, /aria-label="删除排队消息：第五条"/);
  assert.doesNotMatch(html, /aria-label="编辑排队消息：第五条"/);
  assert.doesNotMatch(html, /aria-label="立即发送排队消息：第五条"/);
});

test("ChatQueuePanel：有优先项时默认 3 条仍保留优先项并按队列顺序展示", () => {
  const items: QueueDisplayItem[] = [
    { ...SERVER_QUEUED_ITEMS[1], id: "server:queue:31", clientMessageId: "cm-31", content: "优先一", priorityOrder: 1 },
    { ...SERVER_QUEUED_ITEMS[1], id: "server:queue:32", clientMessageId: "cm-32", content: "优先二", priorityOrder: 2 },
    { ...SERVER_QUEUED_ITEMS[0], id: "server:queue:33", clientMessageId: "cm-33", content: "普通一" },
    { ...SERVER_QUEUED_ITEMS[0], id: "server:queue:34", clientMessageId: "cm-34", content: "普通二" },
    { ...SERVER_QUEUED_ITEMS[0], id: "server:queue:35", clientMessageId: "cm-35", content: "普通三" },
  ];
  const html = renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items,
      paused: false,
      busy: false,
      activeTurn: false,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
    }),
  );
  assert.match(html, /待发队列 · 共 5 条/);
  assert.match(html, /展开 · 另有 2 条/);
  assert.match(html, /优先一/);
  assert.match(html, /优先二/);
  assert.match(html, /普通三/);
  assert.doesNotMatch(html, /普通一/);
  assert.doesNotMatch(html, /普通二/);
  assert.ok(html.indexOf("优先一") < html.indexOf("优先二"));
  assert.ok(html.indexOf("优先二") < html.indexOf("普通三"));
});

test("ChatQueuePanel：服务端 delivery 原因优先于 presence/activeTurn，暂停/离线/停用如实展示", () => {
  const items: QueueDisplayItem[] = [
    {
      ...SERVER_QUEUED_ITEMS[0],
      id: "server:queue:40",
      content: "暂停项",
      delivery: { deliverable: false, blocked_reason: "agent_paused" },
    },
    {
      ...SERVER_QUEUED_ITEMS[1],
      id: "server:queue:41",
      content: "离线优先项",
      delivery: { deliverable: false, blocked_reason: "listener_offline" },
    },
    {
      ...SERVER_QUEUED_ITEMS[0],
      id: "server:queue:42",
      content: "停用项",
      delivery: { deliverable: false, blocked_reason: "agent_disabled" },
    },
  ];
  const render = (offline: boolean) =>
    renderToStaticMarkup(
      createElement(ChatQueuePanel, {
        items,
        paused: false,
        busy: false,
        activeTurn: true,
        offline,
        budgetBlocked: null,
        onRetry: () => {},
        onRemove: () => {},
        onEdit: () => {},
        onPromote: () => {},
        onResume: () => {},
      })
    );
  // 浏览器 presence 仍显示在线时，也不能覆盖服务端 listener_offline 判定或把优先项说成
  // “当前轮结束后发送”；暂停/停用项必须显示真实阻断原因。
  const staleOnline = render(false);
  assert.match(staleOnline, /监听端离线，上线后发送/);
  assert.match(staleOnline, /离线待发送/);
  assert.match(staleOnline, /Agent 已暂停，恢复后发送/);
  assert.match(staleOnline, /Agent 已停用，不会发送/);
  assert.doesNotMatch(staleOnline, /优先 · 当前轮结束后发送/);
  assert.doesNotMatch(staleOnline, /等当前轮完成/);
  assert.doesNotMatch(staleOnline, /上线后处理/);

  // presence 离线时也只有服务端判定 listener_offline 的项显示“离线待发送”。
  const presenceOffline = render(true);
  assert.equal((presenceOffline.match(/离线待发送/g) ?? []).length, 1);
  assert.match(presenceOffline, /Agent 已暂停，恢复后发送/);
  assert.match(presenceOffline, /Agent 已停用，不会发送/);
  assert.doesNotMatch(presenceOffline, /上线后处理/);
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

function serverQueueFact(
  id: number,
  patch: Partial<ServerQueueItemFact> = {}
): ServerQueueItemFact {
  return {
    id,
    agent_id: AGENT_ID,
    scope: "dm",
    room_id: null,
    status: "queued",
    mode: "one-by-one",
    content: `队列消息 ${id}`,
    client_message_id: `cm-${id}`,
    chat_message_id: id,
    room_message_id: null,
    batch_id: `turn-cm-${id}`,
    dispatch_batch_id: null,
    event_id: null,
    origin: `human:${AGENT_ID}`,
    trace_id: null,
    attachments: [],
    error: null,
    attempts: 0,
    created_at: `2026-12-18T08:00:0${id}+08:00`,
    updated_at: `2026-12-18T08:00:0${id}+08:00`,
    sent_at: null,
    cancelled_at: null,
    claimed_at: null,
    can_cancel: true,
    can_retry: false,
    delivery: { deliverable: false, blocked_reason: "busy" },
    ...patch,
  };
}

function renderQueuePanel(
  items: QueueDisplayItem[],
  extra: Record<string, unknown> = {}
): string {
  return renderToStaticMarkup(
    createElement(ChatQueuePanel, {
      items,
      paused: false,
      busy: false,
      activeTurn: false,
      offline: false,
      budgetBlocked: null,
      onRetry: () => {},
      onRemove: () => {},
      onEdit: () => {},
      onPromote: () => {},
      onResume: () => {},
      ...extra,
    })
  );
}

test("回归：已投递（sent）且 run blocked 无回复的历史消息不进待发队列，刷新后本机残留也被对账", () => {
  // 协调者复现形状：history 有 cm-2164（20:42「嗨」，无回复），GET /chat/queue 为空，
  // active-turn origin=null。旧逻辑从「用户消息未被回复」反推 pending，面板显示
  // 已排队/等待处理却没有动作；修复后队列行只能来自真实服务端队列或本机未投递项。
  const historyIds = new Set(["cm-2164"]);
  const staleLocal = [
    {
      id: "cm-2164",
      content: "嗨",
      attachments: [],
      createdAt: 1,
      status: "waiting" as const,
    },
  ];
  const rows = mergeServerQueueDisplay(
    buildQueueDisplay(reconcileOutbox(staleLocal, historyIds)),
    []
  );
  assert.deepEqual(rows, []);
  const html = renderQueuePanel(rows);
  assert.equal(html, "");
  assert.doesNotMatch(html, /待发队列|已排队|等待处理|编辑排队消息|立即发送排队消息|删除排队消息/);

  // 有回复的普通历史同样不产生队列行；未回复与已回复在队列来源上没有区别
  const answeredRows = mergeServerQueueDisplay(
    buildQueueDisplay(reconcileOutbox([], new Set(["cm-2164", "cm-agent-reply"]))),
    []
  );
  assert.deepEqual(answeredRows, []);
});

test("回归：轮询/刷新状态切换——真实 queued 展示三动作，变为 sent/failed 后不伪装成待发", () => {
  const queuedRows = mergeServerQueueDisplay(buildQueueDisplay([]), [
    serverQueueFact(1, { content: "真实排队项", client_message_id: "cm-real" }),
  ]);
  const queuedHtml = renderQueuePanel(queuedRows);
  assert.match(queuedHtml, /待发队列 · 共 1 条/);
  assert.match(queuedHtml, /aria-label="编辑排队消息：真实排队项"/);
  assert.match(queuedHtml, /aria-label="立即发送排队消息：真实排队项"/);
  assert.match(queuedHtml, /aria-label="删除排队消息：真实排队项"/);
  assert.match(queuedHtml, /group-hover:flex/);
  assert.match(queuedHtml, /group-focus-within:flex/);
  assert.match(queuedHtml, /\[@media\(hover:none\)\]:!hidden/);
  assert.match(queuedHtml, /更多队列操作/);

  // 下一次轮询若后端已标 sent（活动列表不再返回）且历史出现同 client_message_id：
  // 面板消失，不残留「已排队 / 等待处理」
  const afterSent = mergeServerQueueDisplay(
    buildQueueDisplay(reconcileOutbox([], new Set(["cm-real"]))),
    []
  );
  assert.deepEqual(afterSent, []);
  assert.equal(renderQueuePanel(afterSent), "");
  // 即使轮询瞬时仍带 sent/cancelled 项，也被终态过滤
  const terminalFacts = [
    serverQueueFact(1, { status: "sent", can_cancel: false }),
    serverQueueFact(2, { status: "cancelled", can_cancel: false }),
  ];
  assert.deepEqual(buildServerQueueDisplay(terminalFacts), []);
  assert.deepEqual(
    mergeServerQueueDisplay(buildQueueDisplay([]), terminalFacts),
    []
  );

  // failed 是真实失败状态：保留错误与重试/删除，不能伪装成功或显示编辑/立即发送
  const failedRows = mergeServerQueueDisplay(buildQueueDisplay([]), [
    serverQueueFact(3, {
      status: "failed",
      content: "派发失败项",
      client_message_id: "cm-fail",
      can_retry: true,
      can_cancel: true,
      error: { code: "chat.queue_dispatch_failed", message: "监听端超时" },
    }),
  ]);
  const failedHtml = renderQueuePanel(failedRows);
  assert.match(failedHtml, /发送失败/);
  assert.match(failedHtml, /监听端超时/);
  assert.match(failedHtml, /aria-label="重试排队消息：派发失败项"/);
  assert.match(failedHtml, /aria-label="删除排队消息：派发失败项"/);
  assert.doesNotMatch(failedHtml, /aria-label="编辑排队消息：派发失败项"/);
  assert.doesNotMatch(failedHtml, /aria-label="立即发送排队消息：派发失败项"/);
});

test("ChatQueuePanel：已 claim 项收回编辑/立即发送，真实 queued 仍只有三动作", () => {
  const rows = mergeServerQueueDisplay(buildQueueDisplay([]), [
    serverQueueFact(1, { content: "排队中", client_message_id: "cm-1" }),
    serverQueueFact(2, {
      status: "claimed",
      content: "派发中",
      client_message_id: "cm-2",
      can_cancel: false,
      claimed_at: "2026-12-18T08:00:02+08:00",
    }),
  ]);
  const html = renderQueuePanel(rows);
  assert.match(html, /aria-label="编辑排队消息：排队中"/);
  assert.match(html, /aria-label="立即发送排队消息：排队中"/);
  assert.match(html, /aria-label="删除排队消息：排队中"/);
  assert.match(html, /派发中/);
  assert.match(html, /正在投递指令/);
  assert.doesNotMatch(html, /aria-label="编辑排队消息：派发中"/);
  assert.doesNotMatch(html, /aria-label="立即发送排队消息：派发中"/);
  assert.doesNotMatch(html, /aria-label="删除排队消息：派发中"/);
});

test("ChatQueuePanel：同文不同 client_message_id 的真实 queued 项各保留三动作", () => {
  const rows = mergeServerQueueDisplay(buildQueueDisplay([]), [
    serverQueueFact(1, { content: "同一句话", client_message_id: "cm-a" }),
    serverQueueFact(2, { content: "同一句话", client_message_id: "cm-b" }),
  ]);
  assert.equal(rows.length, 2);
  assert.deepEqual(
    rows.map((row) => [row.id, row.clientMessageId]),
    [
      ["server:queue:1", "cm-a"],
      ["server:queue:2", "cm-b"],
    ]
  );
  const html = renderQueuePanel(rows);
  assert.equal((html.match(/aria-label="编辑排队消息：同一句话"/g) ?? []).length, 2);
  assert.equal((html.match(/aria-label="立即发送排队消息：同一句话"/g) ?? []).length, 2);
  assert.equal((html.match(/aria-label="删除排队消息：同一句话"/g) ?? []).length, 2);
  assert.match(html, /data-queue-item="server:queue:1"/);
  assert.match(html, /data-queue-item="server:queue:2"/);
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
