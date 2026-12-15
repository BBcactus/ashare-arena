import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const chatSource = await readFile(
  new URL("../pages/ChatPage.tsx", import.meta.url),
  "utf8",
);
const styles = await readFile(new URL("../index.css", import.meta.url), "utf8");

test("对话页高度跟随应用壳变量，不再自己写视口差值魔法数", () => {
  assert.match(chatSource, /h-\[var\(--app-content-h\)\]/);
  assert.doesNotMatch(chatSource, /100dvh/);
  assert.doesNotMatch(chatSource, /8\.5rem|5\.5rem/);
});

test("应用壳暴露顶栏/底栏/内容高度变量，桌面收起底栏占位", () => {
  assert.match(styles, /--app-header-h:\s*3\.5rem/);
  assert.match(styles, /--app-tabbar-h:\s*calc\(3\.5rem \+ env\(safe-area-inset-bottom\)\)/);
  assert.match(styles, /--app-content-h:\s*calc\(100dvh - var\(--app-header-h\) - 1rem - var\(--app-main-pad-b\)\)/);
  assert.match(styles, /@media \(min-width: 900px\)\s*\{\s*:root\s*\{[^}]*--app-tabbar-h:\s*0rem/);
});

test("切换会话仍按 key 强制重挂载", () => {
  assert.match(chatSource, /key=\{`dm-\$\{active\.agentId\}`\}/);
  assert.match(chatSource, /key=\{active\.roomId\}/);
});
