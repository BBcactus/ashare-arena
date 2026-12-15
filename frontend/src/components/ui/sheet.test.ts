import assert from "node:assert/strict";
import test from "node:test";
import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { commonRewrites, importTsx, moduleUrl } from "../../lib/load-tsx.ts";

const sheetModule = new URL("./sheet.tsx", import.meta.url);
const utilsModule = new URL("../../lib/utils.ts", import.meta.url);

type SheetComponent = ComponentType<Record<string, unknown>>;

function stubs(): Record<string, string> {
  const reactUrl = import.meta.resolve("react");
  const radix = moduleUrl(`
import React from ${JSON.stringify(reactUrl)};
const fragment = ({ children }) => React.createElement(React.Fragment, null, children);
const el = (tag) => ({ children, ...props }) => React.createElement(tag, props, children);
export const Root = fragment;
export const Trigger = el("button");
export const Close = el("button");
export const Portal = fragment;
export const Overlay = el("div");
export const Content = el("div");
export const Title = el("h2");
export const Description = el("p");
`);
  const icons = moduleUrl(`
import React from ${JSON.stringify(reactUrl)};
export const X = (props) => React.createElement("svg", props);
`);
  return {
    "@radix-ui/react-dialog": radix,
    "lucide-react": icons,
    "class-variance-authority": import.meta.resolve("class-variance-authority"),
  };
}

test("Sheet 关闭按钮的中文可访问名称与 Dialog 口径一致（I42）", async () => {
  const { Sheet, SheetContent } = await importTsx<Record<string, SheetComponent>>(
    sheetModule,
    { ...commonRewrites(utilsModule), ...stubs() },
  );

  const html = renderToStaticMarkup(
    createElement(Sheet, { open: true }, createElement(SheetContent, null, "面板内容")),
  );

  assert.match(html, /<span class="sr-only">关闭<\/span>/);
  assert.doesNotMatch(html, />\s*Close\s*</);
  // 关闭按钮的可访问名称来自可见（读屏）文字，而非只靠图标或 aria-label
  const closeButton = html.match(/<button(?:(?!<\/button>)[\s\S])*sr-only">关闭[\s\S]*?<\/button>/);
  assert.ok(closeButton, `close button missing in ${html}`);
  assert.doesNotMatch(closeButton[0], /aria-label=/);
  assert.match(html, /面板内容/);
});
