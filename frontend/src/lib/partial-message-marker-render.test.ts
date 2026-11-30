import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const badgeModule = "data:text/javascript," + encodeURIComponent(
  "export const Badge = ({ children }) => children; export const chipSmClass = '';",
);
const tooltipModule = "data:text/javascript," + encodeURIComponent(
  ["Tooltip", "TooltipContent", "TooltipTrigger"].map(
    (name) => `export const ${name} = ({ children }) => children;`,
  ).join("\n"),
);
const utilsModule = "data:text/javascript,export const cn = (...values) => values.filter(Boolean).join(' ')";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/components/ui/badge") return nextResolve(badgeModule, context);
    if (specifier === "@/components/ui/tooltip") return nextResolve(tooltipModule, context);
    if (specifier === "@/lib/utils") return nextResolve(utilsModule, context);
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

const { PartialMessageMarker } = await import("../components/chat/partial-message-marker.tsx");

test("partial message marker renders only when meta.partial is true", () => {
  const partial = renderToStaticMarkup(createElement(PartialMessageMarker, {
    meta: { partial: true, timed_out: true },
  }));
  const complete = renderToStaticMarkup(createElement(PartialMessageMarker, {
    meta: { partial: false, timed_out: false },
  }));

  assert.match(partial, /部分完成/);
  assert.match(partial, /本轮超出执行时限被中断，以下是已产出的部分/);
  assert.equal(complete, "");
});
