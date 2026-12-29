/**
 * `/resume` 会话列表渲染体（`AcpSessionListBody`）的状态测试。
 *
 * 锁的是「服务端信封怎么来就怎么显示」：加载 / 网络失败 / `gap` / 缺 `fact` /
 * 不支持 ACP / 没有历史 / 有历史，六种状态不能互相伪装。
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
import type { AcpSessionListResult } from "./agent-types.ts";
import type { ToolResult } from "./types.ts";

registerHooks({
  resolve(specifier, context, nextResolve) {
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
          compilerOptions: {
            jsx: ts.JsxEmit.ReactJSX,
            module: ts.ModuleKind.ESNext,
          },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const { AcpSessionListBody } = await import(
  "../components/chat/acp-session-list.tsx"
);

function envelope<T>(fact: T | null, gap: string | null = null): ToolResult<T> {
  return { fact, gap, evidence: "test", as_of: null };
}

const listFact: AcpSessionListResult = {
  command: "resume",
  list: true,
  supported: true,
  enabled: true,
  cli: "claude",
  limit: 10,
  items: [],
  message: "",
};

function render(props: {
  data?: ToolResult<AcpSessionListResult> | null;
  loading?: boolean;
  error?: Error | null;
}): string {
  return renderToStaticMarkup(
    createElement(AcpSessionListBody, {
      data: props.data,
      loading: props.loading ?? false,
      error: props.error ?? null,
      onPick() {},
    })
  );
}

test("加载中只显示读取中，不显示空态或错误", () => {
  const html = render({ loading: true });
  assert.ok(html.includes("读取中…"));
  assert.ok(!html.includes("还没有可恢复的会话"));
});

test("网络失败显示错误文案，不吞成空列表", () => {
  const html = render({ error: new Error("读取会话失败：HTTP 500") });
  assert.ok(html.includes("读取会话失败：HTTP 500"));
  assert.ok(!html.includes("还没有可恢复的会话"));
});

test("工具信封的 gap / 缺 fact 如实显示，不当空态", () => {
  const gapHtml = render({
    data: envelope<AcpSessionListResult>(null, "会话记录暂时不可用"),
  });
  assert.ok(gapHtml.includes("会话记录暂时不可用"));
  assert.ok(!gapHtml.includes("还没有可恢复的会话"));
  assert.ok(!gapHtml.includes("当前执行端不支持会话复用"));

  const emptyHtml = render({ data: envelope<AcpSessionListResult>(null) });
  assert.ok(emptyHtml.includes("服务端没有返回会话列表"));
});

test("执行端不支持复用与确实没有历史分别显示", () => {
  const unsupported = render({
    data: envelope({
      ...listFact,
      supported: false,
      message: "当前执行端没有 ACP 会话（仅 claude / codex 支持）",
    }),
  });
  assert.ok(unsupported.includes("当前执行端没有 ACP 会话（仅 claude / codex 支持）"));

  const empty = render({ data: envelope(listFact) });
  assert.ok(empty.includes("还没有可恢复的会话"));
});

test("有历史时渲染时间/轮数/吞吐/首条消息与当前标记", () => {
  const html = render({
    data: envelope({
      ...listFact,
      items: [
        {
          index: 1,
          session_id: "sess-current",
          ended_at: "2026-12-17T10:00:00+08:00",
          turns: 4,
          total_tokens: 12_340,
          context_tokens: 300,
          summary: "先看今天的涨停池",
          current: true,
        },
        {
          index: 2,
          session_id: "sess-old",
          ended_at: "2026-12-16T09:05:00+08:00",
          turns: 2,
          total_tokens: 0,
          context_tokens: 0,
          summary: "",
          current: false,
        },
      ],
    }),
  });
  for (const text of [
    "2026-12-17 10:00",
    "12.3k",
    "先看今天的涨停池",
    "当前",
    "2026-12-16 09:05",
    "（没有记录首条消息）",
    "切回",
  ]) {
    assert.ok(html.includes(text), text);
  }
  assert.equal((html.match(/当前/g) ?? []).length, 1);
});
