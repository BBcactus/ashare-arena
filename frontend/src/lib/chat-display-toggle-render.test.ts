/**
 * 「显示设置」弹层的第四项开关：完成后隐藏过程。
 *
 * 直接渲染真实 `ChatDisplayProvider + ChatDisplayToggle`（只 stub shadcn 基础件），
 * 确认四项开关齐全且默认关闭，未破坏原有三项。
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

const reactUrl = pathToFileURL(createRequire(import.meta.url).resolve("react")).href;
const dataModule = (source: string) =>
  "data:text/javascript," + encodeURIComponent(source);

const uiModule = dataModule(`
import React from ${JSON.stringify(reactUrl)};
const h = React.createElement;
export const Button = ({ children, variant, size, asChild, ...rest }) =>
  h("button", { type: rest.type ?? "button", ...rest }, children);
export const Popover = ({ children }) => h(React.Fragment, null, children);
export const PopoverTrigger = ({ children }) => children;
export const PopoverContent = ({ children, ...rest }) => h("div", rest, children);
export const SegmentedControl = ({ options }) =>
  h("div", null, (options ?? []).map((option) => h("span", { key: option.value }, option.label)));
export const Switch = ({ checked, onCheckedChange, ...rest }) =>
  h("button", { type: "button", role: "switch", "aria-checked": checked, ...rest });
`);

const uiSpecifiers = new Set([
  "@/components/ui/button",
  "@/components/ui/popover",
  "@/components/ui/switch",
  "@/components/ui/segmented-control",
]);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (uiSpecifiers.has(specifier)) return nextResolve(uiModule, context);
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

const { ChatDisplayProvider, ChatDisplayToggle } = await import(
  "../components/chat/chat-display.tsx"
);

test("显示设置：第四项「完成后隐藏过程」默认关闭，原三项仍默认开启", () => {
  const html = renderToStaticMarkup(
    createElement(
      ChatDisplayProvider,
      null,
      createElement(ChatDisplayToggle, {}),
    ),
  );
  assert.match(html, /aria-label="显示设置"/);
  for (const label of ["显示工具调用", "显示思考过程", "显示 Token 用量", "完成后隐藏过程"]) {
    assert.match(html, new RegExp(`aria-label="${label}"`), `缺少开关：${label}`);
  }
  assert.match(html, /<span[^>]*>完成后隐藏过程<\/span>/);
  for (const label of ["显示工具调用", "显示思考过程", "显示 Token 用量"]) {
    const button = html.match(new RegExp(`<button[^>]*aria-label="${label}"[^>]*>`))?.[0] ?? "";
    assert.match(button, /aria-checked="true"/, `${label} 应默认开启`);
  }
  const hideButton =
    html.match(/<button[^>]*aria-label="完成后隐藏过程"[^>]*>/)![0];
  assert.match(hideButton, /aria-checked="false"/);
});
