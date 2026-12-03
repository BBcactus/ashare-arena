import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { AgentMemoryFile, AgentMemoryFileDetail } from "./user-auth.ts";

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

const { PlanDetailFields, MemoryFilesCard, MemoryFilePreviewContent, MemoryFileBody } = await import("../components/agents/agent-memory-details.tsx");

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
  for (const text of ["MEMORY.md", "服务端快照", "本地文件", "128 字节", "版本 2", "2026-11-27 12:34", "冲突副本", "尚未上报"]) assert.ok(html.includes(text), text);
  assert.ok(render({}).includes("还没有已上传的记忆文件"));
  assert.ok(render({ loading: true }).includes("animate-pulse"));
  assert.ok(render({ error: new Error("读取失败") }).includes("读取失败"));
});


test("工作区文件按用途分组，主题目录保留完整路径并提供预览入口", () => {
  const base: AgentMemoryFile = { path: "MEMORY.md", source: "server", sha256: "abc", size: 3, version: 1, updated_at: null };
  const html = renderToStaticMarkup(createElement(MemoryFilesCard, { onRetry() {}, onPreview() {}, items: [
    base, { ...base, path: "memory/行业/芯片.md" }, { ...base, path: "AGENTS.md" }, { ...base, path: "SOUL.md" },
  ] }));
  for (const text of ["工作区文件", "长期职责", "协作约定", "记忆索引", "主题记忆 · memory/", "memory/行业/芯片.md", "预览服务端快照"]) assert.ok(html.includes(text), text);
  assert.ok(html.indexOf("SOUL.md") < html.indexOf("AGENTS.md"));
  assert.ok(html.indexOf("AGENTS.md") < html.indexOf("MEMORY.md"));
  assert.equal((html.match(/role="button"/g) ?? []).length, 4);
  assert.ok(!html.includes("<details open"), "清单保持默认折叠");
});

test("服务端预览渲染完整 Markdown 与版本，原文保持完整且 HTML 不执行", () => {
  const file: AgentMemoryFileDetail = { path: "memory/主题.md", source: "server", content: "# 研究\n\n**完整正文**\n\n<script>alert(1)</script>", sha256: "abcdef", size: 128, version: 3, updated_at: "2026-12-03T14:00:00+08:00" };
  const html = renderToStaticMarkup(createElement(MemoryFilePreviewContent, { file, onRetry() {} }));
  for (const text of ["服务端快照 · 只读", "版本 3", "2026-12-03 14:00", "abcdef", "复制全文", "原文", "<strong>完整正文</strong>"]) assert.ok(html.includes(text), text);
  assert.ok(!html.includes("<script>"));
  const raw = renderToStaticMarkup(createElement(MemoryFileBody, { content: file.content, raw: true }));
  assert.ok(raw.includes("# 研究") && raw.includes("**完整正文**") && raw.includes("&lt;script&gt;"));
  assert.ok(renderToStaticMarkup(createElement(MemoryFileBody, { content: "" })).includes("文件内容为空"));
});

test("预览加载或读取失败时不显示缓存的旧正文，支持空态", () => {
  const file: AgentMemoryFileDetail = { path: "SOUL.md", source: "server", content: "旧正文不能串文件", sha256: "abc", size: 3, version: 1, updated_at: null };
  const render = (props: Partial<Parameters<typeof MemoryFilePreviewContent>[0]>) => renderToStaticMarkup(createElement(MemoryFilePreviewContent, { file, onRetry() {}, ...props }));
  const failed = render({ error: new Error("文件读取失败") });
  assert.ok(failed.includes("文件读取失败") && !failed.includes(file.content));
  const loading = render({ loading: true });
  assert.ok(loading.includes("animate-pulse") && !loading.includes(file.content));
  assert.ok(render({ file: undefined }).includes("尚无该文件的服务端快照"));
});


test("只有根文件时仍展示主题记忆区域，明确是未上传快照而不是不支持查看", () => {
  const html = renderToStaticMarkup(createElement(MemoryFilesCard, { onRetry() {}, onPreview() {}, items: [
    { path: "MEMORY.md", source: "server", sha256: "abc", size: 3, version: 1, updated_at: null },
  ] }));
  assert.ok(html.includes("主题记忆 · memory/"));
  assert.ok(html.includes("尚未上传 memory/ 下的主题文件"));
});
