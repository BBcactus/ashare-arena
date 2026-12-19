/**
 * 对话页头模型切换弹层渲染 + 接线（纯 SSR，不起真实服务/数据库）。
 *
 * 锁住：当前模型常显、多 provider 自定义模型可选项、失效/未知/不支持不漏成可选项、
 * 保存/读取错误如实显示；ChatHeader 真的挂了 ChatModelPicker。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { createRequire, registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { AgentMe, ModelChoice, ModelSelectionResult } from "./agent-types.ts";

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
export const Badge = ({ children, variant, ...rest }) => h("span", rest, children);
export const Popover = ({ children }) => h(React.Fragment, null, children);
export const PopoverTrigger = ({ children }) => children;
export const PopoverContent = ({ children, ...rest }) => h("div", rest, children);
export const Separator = () => h("hr", null);
`);

const pickerStub = dataModule(
  "export const ChatModelPicker = ({ agentId }) => globalThis.__picker(agentId);",
);
const displayStub = dataModule("export const ChatDisplayToggle = () => null;");

const stubs: Record<string, string> = {
  "@/components/ui/button": uiModule,
  "@/components/ui/badge": uiModule,
  "@/components/ui/popover": uiModule,
  "@/components/ui/separator": uiModule,
  "@/components/chat/chat-model-picker": pickerStub,
  "@/components/chat/chat-display": displayStub,
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (stubs[specifier]) return nextResolve(stubs[specifier], context);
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

const { ModelPickerPopover } = await import("../components/chat/chat-model-picker.tsx");
const { ChatHeader } = await import("../components/chat/chat-header.tsx");

const FLASH: ModelChoice = {
  value: '["deepseek-official","deepseek-v4-flash"]',
  name: "DeepSeek V4 Flash",
  description: "fast",
  advertised: true,
};
const PRO: ModelChoice = {
  value: '["deepseek-official","deepseek-v4-pro"]',
  name: "DeepSeek V4 Pro",
  advertised: true,
};
const CUSTOM: ModelChoice = {
  value: '["custom-gateway","my-custom-model"]',
  name: "My Custom Model",
  advertised: true,
};

function view(patch: Partial<ModelSelectionResult> = {}): ModelSelectionResult {
  return {
    source: "acp_config_options",
    supported: true,
    status: "supported",
    reason: "",
    mode: "follow_local",
    selected_value: null,
    selected: null,
    observed_current: FLASH,
    effective: FLASH,
    pending: false,
    selection_valid: true,
    override_error: null,
    groups: [
      { group: "deepseek-official", name: "DeepSeek", options: [FLASH, PRO] },
      { group: "custom-gateway", name: "Custom Gateway", options: [CUSTOM] },
    ],
    models: [FLASH, PRO, CUSTOM],
    observed_at: 1700000000,
    observed_transport: "acp",
    observed_cli: "dsh",
    observed_source: "turn_session",
    preflight_supported: false,
    refresh_pending: false,
    refresh_requested_at: null,
    ...patch,
  };
}

function render(patch: Partial<Parameters<typeof ModelPickerPopover>[0]> = {}): string {
  return renderToStaticMarkup(
    createElement(ModelPickerPopover, {
      view: view(),
      onSelect() {},
      ...patch,
    }),
  );
}

test("弹层：常显当前模型，多 provider 模型都可选，标出运行中/下一轮生效", () => {
  const html = render({
    view: view({
      selected_value: CUSTOM.value,
      selected: CUSTOM,
      effective: CUSTOM,
      pending: true,
    }),
  });
  assert.match(html, /aria-label="切换模型：My Custom Model"/);
  assert.match(html, /max-w-\[42vw\].*sm:max-w-52/);
  assert.match(html, /w-64 max-w-\[calc\(100vw-2rem\)\]/);
  const buttons = [...html.matchAll(/<button[^>]*>.*?<\/button>/gs)].map((m) => m[0]);
  for (const [name, selected, note] of [
    ["DeepSeek V4 Flash", false, "运行中"],
    ["DeepSeek V4 Pro", false, ""],
    ["My Custom Model", true, "下一轮生效"],
  ] as const) {
    const button = buttons.find((b) => b.includes(name) && b.includes("aria-pressed="));
    assert.ok(button, `缺选项按钮：${name}`);
    assert.ok(button.includes(`aria-pressed="${selected}"`), `${name} 选中态`);
    if (note) assert.ok(button.includes(note), `${name} 应标 ${note}`);
  }
  assert.match(html, /title="fast"/);
  assert.equal((html.match(/aria-pressed="true"/g) ?? []).length, 1);
});

test("未知/不支持：只显示原因，不把目录或残留值漏成可点选项", () => {
  for (const [status, reason] of [
    ["unknown", "尚无执行端 ACP 握手观测"],
    ["unsupported", "执行端未广告 select 模型选项"],
  ] as const) {
    const html = render({
      view: view({ status, supported: false, reason, effective: null, groups: [], models: [] }),
    });
    assert.match(html, /aria-label="切换模型：模型(未知|不可用)"/);
    assert.ok(html.includes(reason));
    assert.ok(!html.includes("DeepSeek V4 Flash"));
    assert.equal((html.match(/aria-pressed=/g) ?? []).length, 0);
    assert.match(html, /role="status"/);
  }
});

test("模式与清除：跟随本地默认无清除按钮；覆盖显示覆盖/本地当前并给恢复入口", () => {
  const follow = render();
  assert.ok(follow.includes("跟随本地默认"));
  assert.ok(follow.includes("本地当前 DeepSeek V4 Flash"));
  assert.ok(!follow.includes("恢复跟随本地默认"));

  const cleared: string[] = [];
  const override = render({
    view: view({
      mode: "override",
      selected_value: CUSTOM.value,
      selected: CUSTOM,
      effective: CUSTOM,
      pending: true,
    }),
    onClear: () => cleared.push("clear"),
  });
  assert.ok(override.includes("已覆盖本地默认"));
  assert.ok(
    override.includes("覆盖为 My Custom Model · 本地当前 DeepSeek V4 Flash"),
  );
  assert.match(override, /aria-label="恢复跟随本地默认"/);
  assert.equal(cleared.length, 0);
});

test("失效覆盖：显示可操作中文错误与重置入口，不显示原样重发式误导", () => {
  const html = render({
    view: view({
      mode: "override",
      selected_value: CUSTOM.value,
      selected: { ...CUSTOM, advertised: false },
      effective: CUSTOM,
      selection_valid: false,
      pending: true,
      override_error: {
        code: "model_override_invalid",
        message: "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认",
        action: "reselect_or_follow_local",
        selected_value: CUSTOM.value,
        observed_current_value: FLASH.value,
      },
      groups: [{ group: "deepseek-official", name: "DeepSeek", options: [FLASH] }],
      models: [FLASH],
    }),
    onClear() {},
  });
  assert.ok(
    html.includes("当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认"),
  );
  assert.match(html, /role="alert"[^>]*>.*恢复跟随本地默认/s);
  assert.ok(html.includes("已失效"));
  assert.ok(html.includes("已覆盖本地默认"));
});

test("失效选择明确提醒，保存中禁用选项，保存/读取失败如实显示", () => {
  const stale = render({
    view: view({
      mode: "override",
      selected_value: CUSTOM.value,
      selected: { ...CUSTOM, advertised: false },
      selection_valid: false,
      groups: [{ group: "deepseek-official", name: "DeepSeek", options: [FLASH] }],
      models: [FLASH],
    }),
    saving: true,
    saveError: "模型选择已失效",
    clearError: "清除模型覆盖失败",
  });
  assert.ok(
    stale.includes("当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认"),
  );
  assert.ok(stale.includes("保存中…"));
  assert.ok(stale.includes("模型选择已失效"));
  assert.ok(stale.includes("清除模型覆盖失败"));
  assert.match(stale, /<button[^>]*disabled=""/);

  const failed = render({ view: undefined, loadFailed: true, onRetry() {} });
  assert.ok(failed.includes("读取模型失败"));
  assert.ok(failed.includes("重试"));
  assert.ok(!failed.includes("DeepSeek V4 Flash"));

  const loading = render({ view: undefined, loading: true });
  assert.ok(loading.includes("读取中…"));
  assert.match(loading, /aria-label="切换模型：模型…"/);
});

test("预检能力与来源：仅支持预检时给刷新入口，待回执/提交中禁用并标预检中", () => {
  const refreshed: string[] = [];
  const ready = render({
    view: view({
      observed_source: "preflight_session_options",
      preflight_supported: true,
    }),
    onRefresh: () => refreshed.push("refresh"),
  });
  assert.ok(ready.includes("执行端预检"));
  assert.match(ready, /aria-label="刷新模型目录"/);
  assert.match(ready, />刷新<\/button>/);

  const pending = render({
    view: view({
      preflight_supported: true,
      refresh_pending: true,
      refresh_requested_at: 1700000001,
      status: "unknown",
      supported: false,
      reason: "尚无执行端 ACP 握手观测",
      observed_at: null,
      observed_source: "",
      effective: null,
      groups: [],
      models: [],
    }),
    onRefresh: () => refreshed.push("pending"),
  });
  assert.match(pending, /<button[^>]*disabled=""[^>]*aria-label="刷新模型目录"/);
  assert.match(pending, />预检中<\/button>/);
  assert.ok(pending.includes("尚无执行端 ACP 握手观测"));

  const submitting = render({
    view: view({ preflight_supported: true }),
    refreshing: true,
    onRefresh: () => refreshed.push("submitting"),
  });
  assert.match(submitting, /<button[^>]*disabled=""[^>]*aria-label="刷新模型目录"/);
  assert.match(submitting, />预检中<\/button>/);

  // 不支持预检（DSH）：只显示来源，不给假刷新按钮。
  const dsh = render({ view: view(), onRefresh: () => refreshed.push("dsh") });
  assert.ok(dsh.includes("对话握手"));
  assert.ok(!dsh.includes("刷新模型目录"));
  assert.ok(!dsh.includes("预检中"));

  const failed = render({
    view: view({ preflight_supported: true }),
    refreshError: "模型目录刷新过于频繁，请稍后再试",
    onRefresh() {},
  });
  assert.ok(failed.includes("模型目录刷新过于频繁，请稍后再试"));
  assert.equal(refreshed.length, 0);
});

test("ChatHeader 真的挂了 ChatModelPicker，并传当前 agent_id", () => {
  const seen: string[] = [];
  Object.assign(globalThis, {
    __picker: (agentId: string) => {
      seen.push(agentId);
      return createElement("div", { "data-model-picker": agentId }, null as ReactNode);
    },
  });
  const me: AgentMe = {
    agent_id: "11111111-1111-4111-8111-111111111111",
    principal_id: "22222222-2222-4222-8222-222222222222",
    name: "测试 agent",
    role: "稳健打板",
    status: "active",
    auto_level: "L0",
    can_write: true,
    autoexec_enabled: false,
    memory_namespace: "test",
    mandate: { max_position_pct: 0.2, max_gross_pct: 1, max_daily_loss_pct: 0.05, max_trades_per_day: 5 },
    dev_mode: true,
  };
  const html = renderToStaticMarkup(createElement(ChatHeader, { me, online: true }));
  assert.deepEqual(seen, [me.agent_id]);
  assert.ok(html.includes(`data-model-picker="${me.agent_id}"`));
  assert.match(html, /ml-auto flex min-w-0 items-center gap-1/);
});
