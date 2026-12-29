/**
 * 候选详情 LHB 维的渲染断言（Node 原生 `node:test` + type stripping + SSR，参照 P15 的
 * `positions-table-render.test.ts`）。
 *
 * 跑法：`cd frontend && node --test src/lib/candidates-lhb-render.test.ts`
 *
 * 钉住两件事：
 * 1. `DIM_MAX.lhb` 必须与后端 v6 的 10 分对齐——写死 0 时进度条整条是灰的、满分标注错；
 * 2. 「已上榜加分」与「15:35 未发布」两种理由都要真实渲染出来——LHB 维可解释、不静默。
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
import type { Candidate } from "./types.ts";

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

const { CandidateDetail, DIM_MAX } = await import("../pages/CandidatesPage.tsx");

const base: Candidate = {
  trade_date: "2026-12-04",
  code: "600001",
  name: "测试股",
  role: "真龙",
  score: "92.00",
  board_count: 3,
  sector: "AI",
  sector_zt: 5,
  concept: "机器人概念",
  concept_zt: 60,
  concepts: [],
  seal_pct: 0.06,
  seal_amount: "200000000.00",
  break_count: 0,
  turnover: 0.1,
  float_cap: "5000000000.00",
  first_seal: "09:31:00",
  uniboard: false,
  dims: { concept: 14, industry: 8, seal: 22, time: 15, height: 15, break: 12, turnover: 8, cap: 8, flow: 6, lhb: 10 },
  reasons: ["龙虎榜（单日榜）净买占成交额 8.30%（≥5%），加分 +10"],
  engine_version: "v6",
};

function render(item: Candidate): string {
  return renderToStaticMarkup(createElement(CandidateDetail, { item }));
}

test("龙虎榜维度满分是 10（与后端 v6 DIM_MAX 对齐）", () => {
  assert.equal(DIM_MAX.lhb, 10);
});

test("已上榜加分的候选：LHB 进度条渲染 10 / 10，理由可见", () => {
  const html = render(base);
  assert.match(html, /龙虎榜/); // 维度标签在 DIM_ORDER 里
  assert.match(html, /10\.0/); // 该维得分
  assert.match(html, /\/ 10/); // 满分标注不是 / 0
  assert.match(html, /加分 \+10/);
});

test("15:35 未发布态：LHB 为 0 但理由里写明未纳入，不静默", () => {
  const html = render({
    ...base,
    dims: { ...base.dims, lhb: 0 },
    reasons: ["龙虎榜未发布（截至评分时点），LHB 修正未纳入"],
  });
  assert.match(html, /龙虎榜未发布/);
  assert.match(html, /\/ 10/);
});
