import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { LeaderboardRow } from "./competition-types.ts";

// 复用仓库既有 render 测试的 .tsx 加载方式（positions-table-render.test.ts）。
registerHooks({
  resolve(specifier, context, nextResolve) {
    const base = specifier.startsWith("@/")
      ? resolve(import.meta.dirname, "..", specifier.slice(2))
      : specifier.startsWith(".") && context.parentURL?.includes("/frontend/src/")
        ? fileURLToPath(new URL(specifier, context.parentURL)) : null;
    if (base) {
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) return { format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
        compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
      }).outputText };
    return nextLoad(url, context);
  },
});

const { LeaderboardStaleBadge, STALE_TOOLTIP_CONTENT_CLASS, STALE_TOOLTIP_TEXT_CLASS } =
  await import("../components/arena/leaderboard-stale-badge.tsx");
const { LeaderboardTable } = await import("../components/arena/leaderboard-table.tsx");
const { ContestLeaderboard } = await import("../components/arena/contest-leaderboard.tsx");
const { TooltipProvider } = await import("../components/ui/tooltip.tsx");

function row(overrides: Partial<LeaderboardRow> = {}): LeaderboardRow {
  return {
    rank: 1,
    agent_id: "00000000-0000-0000-0000-000000000001" as LeaderboardRow["agent_id"],
    agent_name: "测试 agent",
    role: "trader",
    status: "active",
    equity: "100000.00",
    return_pct: "0.0000",
    bust: false,
    prize: "0.00",
    ...overrides,
  };
}

const staleRow = row({ stale: true, stale_codes: ["600000", "000001"] });
const normalRow = row({ agent_id: "00000000-0000-0000-0000-000000000002" as LeaderboardRow["agent_id"] });

function renderBadge(r: LeaderboardRow, defaultOpen = true): string {
  return renderToStaticMarkup(
    createElement(TooltipProvider, {
      children: createElement(LeaderboardStaleBadge, { row: r, defaultOpen }),
    }),
  );
}

test("SSR：徽标触发器可聚焦、可操作，aria-label 与浮层文案一致", () => {
  const html = renderBadge(staleRow);
  assert.match(html, /tabindex="0"/);
  assert.match(html, /role="button"/);
  assert.match(html, /aria-expanded="true"/);
  assert.match(html, /aria-label="以下标的当日无行情，估值按最近价计算：600000、000001"/);
  assert.ok(html.includes("估值降级"));
  assert.doesNotMatch(html, /行情降级/);
});

test("源码接线：限宽/断行类名与 pointer/click/键盘处理真的挂到组件上", () => {
  // SSR 的 Portal 不渲染浮层内容，只能从源码断言「常量确实被应用」；
  // 删掉 `className={STALE_TOOLTIP_CONTENT_CLASS}`（M10）或 pointer/click（M14）会让本用例红。
  const source = readFileSync(
    new URL("../components/arena/leaderboard-stale-badge.tsx", import.meta.url),
    "utf8",
  );
  assert.ok(source.includes("className={STALE_TOOLTIP_CONTENT_CLASS}"));
  assert.ok(source.includes("className={STALE_TOOLTIP_TEXT_CLASS}"));
  assert.ok(source.includes("onPointerDown={rememberPointerDown}"));
  assert.ok(source.includes("onClick={toggleFromPointer}"));
  assert.ok(source.includes("onKeyDown={toggleFromKeyboard}"));
});

test("SSR：浮层内容受视口宽度约束并允许断行（Portal 在 SSR 不渲染，类名按组件导出常量钉住）", () => {
  const html = renderBadge(staleRow);
  assert.match(html, /aria-describedby=/);
  assert.ok(STALE_TOOLTIP_CONTENT_CLASS.includes("max-w-[min(90vw,28rem)]"));
  assert.ok(STALE_TOOLTIP_CONTENT_CLASS.includes("whitespace-normal"));
  assert.ok(STALE_TOOLTIP_CONTENT_CLASS.includes("break-words"));
  assert.equal(STALE_TOOLTIP_TEXT_CLASS, "break-all");
});

test("SSR：盘中空代码给不含代码的通用文案", () => {
  const html = renderBadge(row({ stale: true, stale_codes: [] }));
  assert.ok(html.includes("具体标的暂不可见"));
  assert.doesNotMatch(html, /\d{6}/);
});

test("SSR：equity=null 的徽标不渲染", () => {
  const html = renderBadge(row({ stale: true, stale_codes: [], equity: null }));
  assert.equal(html, "");
});

test("徽标不自建 TooltipProvider（Provider 由榜单外层提供）", () => {
  assert.throws(
    () => renderToStaticMarkup(createElement(LeaderboardStaleBadge, { row: staleRow })),
    /must be used within `TooltipProvider`/,
  );
});

test("SSR：完整榜自带 Provider，降级行显示徽标、正常行不显示", () => {
  const html = renderToStaticMarkup(
    createElement(LeaderboardTable, { rows: [staleRow, normalRow], myAgentIds: [] }),
  );
  assert.ok(html.includes("估值降级"));
  assert.match(html, /tabindex="0"/);
  assert.equal((html.match(/role="tooltip"/g) ?? []).length, 0, "关闭态不渲染浮层");
});

test("SSR：用户端榜单盘中同样展示收益与持仓列", () => {
  const html = renderToStaticMarkup(
    createElement(ContestLeaderboard, {
      rows: [staleRow],
      myAgentIds: [],
    }),
  );
  assert.ok(html.includes("估值降级"));
  assert.match(html, /tabindex="0"/);
  assert.ok(html.includes("收益率"));
  assert.ok(html.includes("净值"));
  assert.ok(html.includes("持仓"));
});
