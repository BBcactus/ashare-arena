/**
 * P15 前端展示契约：龙虎榜四净额口径提示 + 个股详情席位居中空态。
 *
 * 为什么用 SSR 渲染而不是纯字面量断言：这两个分支都是「条件成立才渲染」的 JSX，
 * 只查常量会被「组件不再使用该常量」骗过。这里复用仓库已有的 Node 测试模式
 * （见 `account-breaker-banner.test.ts`）：registerHooks 把 `@/` 解析到源码、
 * 用 TypeScript 现场转译 .tsx、再 `renderToStaticMarkup` 出真实 HTML，
 * radix/cva 等浏览器向依赖与 ECharts 图表用最简桩替换（这里只关心文案与分支）。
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

import type { LhbDetailRow, LhbSeatRow } from "./types.ts";

Object.assign(globalThis, { __h: createElement });

/** 生成一个 data: 模块，导出若干渲染 children 的最简 DOM 组件。 */
function domStub(names: string[]): string {
  const body = names
    .map((name) => `export const ${name}=(p)=>globalThis.__h("div",null,p&&p.children);`)
    .join("");
  return `data:text/javascript,${body}`;
}

/** 生成一个 data: 模块，导出若干恒返回空查询态的 hook。 */
function hookStub(names: string[]): string {
  const body = names
    .map(
      (name) =>
        `export const ${name}=()=>({data:undefined,isLoading:false,isError:false,error:null,refetch:()=>{}});`,
    )
    .join("");
  return `data:text/javascript,${body}`;
}

const MOCKS: Record<string, string> = {
  // 页面只在浏览器里跑路由；SSR 下给最小可用的导航桩。
  "react-router-dom":
    'data:text/javascript,export const useNavigate=()=>()=>{};export const useLocation=()=>({pathname:"/market/dragon-tiger"});export const Link=(p)=>globalThis.__h("a",null,p&&p.children);',
  // 图标与图表不进断言范围，桩掉避免拉入 ECharts / 上千个图标模块。
  "lucide-react":
    "data:text/javascript,export const ChevronLeft=()=>null;export const ChevronRight=()=>null;export const RefreshCw=()=>null;",
  "@/components/charts/DepthChart": "data:text/javascript,export const DepthChart=()=>null;",
  "@/components/charts/KlineChart": "data:text/javascript,export const KlineChart=()=>null;",
  "@/components/charts/MinuteChart": "data:text/javascript,export const MinuteChart=()=>null;",
  "@/components/market/relative-strength-card":
    "data:text/javascript,export const RelativeStrengthCard=()=>null;",
  "@/components/market/stock-concepts":
    "data:text/javascript,export const StockConcepts=()=>null;",
  "@/lib/queries": hookStub([
    "useDepth",
    "useLimitUpDates",
    "useStockKline",
    "useStockMinute",
    "useStockFiveDayMinute",
    "useStockProfile",
    "useLhbDates",
    "useLhbDetail",
    "useLhbSeats",
    "useLhbProfiles",
  ]),
  // UI 组件用 DOM 桩：radix/cva 在 Node 测试环境下的互操作不值得引入。
  "@/components/ui/badge": domStub(["Badge"]),
  "@/components/ui/button": domStub(["Button"]),
  "@/components/ui/card": domStub([
    "Card",
    "CardHeader",
    "CardTitle",
    "CardContent",
    "CardDescription",
    "CardHeaderRow",
  ]),
  "@/components/ui/input": domStub(["Input"]),
  "@/components/ui/skeleton": domStub(["Skeleton"]),
  "@/components/ui/table": domStub([
    "Table",
    "TableHeader",
    "TableBody",
    "TableRow",
    "TableHead",
    "TableCell",
  ]),
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    const hit = MOCKS[specifier];
    if (hit) return nextResolve(hit, context);
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    // 源码里的相对导入常省略扩展名（如 "./data-state"），Node 不会自动补 .tsx。
    if (specifier.startsWith(".") && !/\.[a-z]+$/i.test(specifier) && context.parentURL) {
      const base = fileURLToPath(new URL(specifier, context.parentURL));
      const path = [`${base}.tsx`, `${base}.ts`, base].find(existsSync);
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

const { StocksTable } = await import("../pages/DragonTigerPage.tsx");
const { LhbCard } = await import("../components/market/stock-detail.tsx");

const seat: LhbSeatRow = {
  name: "某游资",
  side: "buy",
  buy: "500",
  sell: "0",
  net: "500",
  seat_type: "normal",
  seat_code: "A1",
  alias: null,
  grade: null,
  tags: [],
};

const baseRow: LhbDetailRow = {
  code: "002436",
  name: "兴森科技",
  trade_date: "2026-12-02",
  close_price: "10.00",
  change_pct: "0.05",
  turnover_rate: "0.02",
  accum_amount: "1000000",
  net_buy: "500",
  buy_inst: "0",
  sell_inst: "0",
  reason: "日涨幅偏离值达到7%的前5只证券",
  seats_buy: [],
  seats_sell: [],
  as_of: "2026-12-02T09:00:00+08:00",
  ingested_at: "2026-12-02T17:00:00+08:00",
  source: "eastmoney",
  trade_id: "T1",
  is_primary: true,
  inst_net: "0",
  north_net: null,
  active_net: null,
  normal_net: "500",
  net_ratio: "0.0005",
  top_buy: null,
  top_sell: null,
};

test("DragonTigerPage 上榜个股表渲染四净额口径提示", () => {
  const html = renderToStaticMarkup(
    createElement(StocksTable, { rows: [baseRow], isLoading: false }),
  );
  assert.match(html, /普通含活跃席位（游资），四列不可相加/);
});

test("stock-detail 两侧席位数组皆空时渲染「暂无可展示席位」", () => {
  const html = renderToStaticMarkup(
    createElement(LhbCard, { lhb: { ...baseRow, seats_buy: [], seats_sell: [] } }),
  );
  assert.match(html, /暂无可展示席位/);
});

test("stock-detail 单侧为空不渲染空态：只展示有席位的一侧", () => {
  const html = renderToStaticMarkup(
    createElement(LhbCard, { lhb: { ...baseRow, seats_buy: [seat], seats_sell: [] } }),
  );
  assert.doesNotMatch(html, /暂无可展示席位/);
  assert.match(html, /买入席位/);
  assert.doesNotMatch(html, /卖出席位/);
});
