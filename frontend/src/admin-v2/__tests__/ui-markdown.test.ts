/**
 * T4.2 sweep 修复：admin-v2 页面渲染 markdown 时不再造出第二个 `<h1>`。
 *
 * - 通用 `Markdown` 默认行为不变（对话/旧页面 `#` 仍是 h1）；
 * - `AdminMarkdown` 统一降一级（h1→h2、h2→h3、h3→h4…），字号 class 同步映射到原层级，
 *   页面唯一的 h1 留给 PageHeader / StatePage。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync, statSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "../..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    if (
      (specifier.startsWith("./") || specifier.startsWith("../")) &&
      context.parentURL?.startsWith("file:") &&
      !/\.[A-Za-z0-9]+$/.test(specifier)
    ) {
      const base = resolve(dirname(fileURLToPath(context.parentURL)), specifier);
      const path = [
        base,
        `${base}.tsx`,
        `${base}.ts`,
        `${base}/index.tsx`,
        `${base}/index.ts`,
      ].find((candidate) => existsSync(candidate) && statSync(candidate).isFile());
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
            target: ts.ScriptTarget.ES2022,
          },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const { Markdown } = await import("../../components/ui/markdown.tsx");
const { AdminMarkdown } = await import("../ui/markdown.tsx");

const SAMPLE = "# 比赛提示词 · 订阅赛（v2）\n\n## 市场范围\n\n### 细则\n\n正文";

test("Markdown 默认不降级：`#` 仍是 h1（不影响对话/旧页面）", () => {
  const html = renderToStaticMarkup(createElement(Markdown, null, SAMPLE));
  assert.match(html, /<h1>比赛提示词 · 订阅赛（v2）<\/h1>/);
  assert.match(html, /<h2>市场范围<\/h2>/);
  assert.match(html, /<h3>细则<\/h3>/);
});

test("AdminMarkdown 降一级：正文不出 h1，层级与字号 class 同步映射", () => {
  const html = renderToStaticMarkup(createElement(AdminMarkdown, null, SAMPLE));
  assert.doesNotMatch(html, /<h1[\s>]/);
  assert.match(html, /<h2>比赛提示词 · 订阅赛（v2）<\/h2>/);
  assert.match(html, /<h3>市场范围<\/h3>/);
  assert.match(html, /<h4>细则<\/h4>/);
  assert.ok(html.includes("[&amp;_h2]:text-base"));
  assert.ok(html.includes("[&amp;_h3]:text-sm"));
  assert.ok(html.includes("[&amp;_h4]:text-sm"));
  assert.ok(!html.includes("[&amp;_h1]"));
  assert.ok(!html.includes("[&_h1]"));
});

test("AdminMarkdown 保留 GFM 表格与任务列表", () => {
  const gfm = "| 列 | 值 |\n| --- | --- |\n| a | 1 |\n\n- [x] 已做\n";
  const html = renderToStaticMarkup(createElement(AdminMarkdown, null, gfm));
  assert.match(html, /<table[^>]*>/);
  assert.match(html, /<td[^>]*>a<\/td>/);
  assert.match(html, /type="checkbox"/);
});
