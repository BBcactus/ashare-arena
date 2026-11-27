import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { AgentMemoryFile } from "./user-auth.ts";

// Node 原生测试运行器保留；只给实际组件及其依赖补 TSX 与项目别名加载。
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
      return { format: "module", shortCircuit: true, source: ts.transpileModule(
        readFileSync(fileURLToPath(url), "utf8"),
        { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext } },
      ).outputText };
    }
    return nextLoad(url, context);
  },
});

const { PlanDetailFields, MemoryFilesCard } = await import("../components/agents/agent-memory-details.tsx");

test("计划详情实际渲染四小节、列表证据与结构化值，空字段整节隐藏", () => {
  const html = renderToStaticMarkup(createElement(PlanDetailFields, { plan: {
    evidence: ["成交量增加", "**资金流入**"], sizing: { max_pct: 0.2 },
    stop: { price: 10 }, invalidations: ["跌破支撑"],
  } }));
  for (const text of ["证据", "成交量增加", "<strong>资金流入</strong>", "仓位测算", "max_pct", "止损位", "price", "失效条件", "跌破支撑"]) assert.ok(html.includes(text), text);
  assert.equal(renderToStaticMarkup(createElement(PlanDetailFields, { plan: {
    evidence: "  ", sizing: {}, stop: {}, invalidations: [],
  } })), "");
  assert.ok(renderToStaticMarkup(createElement(PlanDetailFields, { plan: {
    evidence: "单条证据", sizing: {}, stop: {}, invalidations: [],
  } })).includes("单条证据"));
});

test("记忆文件实际渲染来源、元数据、冲突提示，以及空态/加载/错误", () => {
  const file: AgentMemoryFile = { path: "MEMORY.md", source: "server", sha256: "abcdef", size: 128, version: 2, updated_at: "2026-11-27T12:34:00+08:00" };
  const render = (props: Partial<Parameters<typeof MemoryFilesCard>[0]>) => renderToStaticMarkup(createElement(MemoryFilesCard, { onRetry() {}, ...props }));
  const html = render({ items: [file, { ...file, path: "memory/risk.server.md", source: "local" }, { ...file, path: "memory/watch.md", conflict: true }] });
  for (const text of ["MEMORY.md", "服务端快照", "本地文件", "128 字节", "版本 2", "abcdef", "2026-11-27 12:34", "冲突副本", "尚未上报"]) assert.ok(html.includes(text), text);
  assert.ok(render({}).includes("还没有已上传的记忆文件"));
  assert.ok(render({ loading: true }).includes("animate-pulse"));
  assert.ok(render({ error: new Error("读取失败") }).includes("读取失败"));
});
