import assert from "node:assert/strict";
import test from "node:test";
import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { commonRewrites, importTsx } from "../../lib/load-tsx.ts";

const tableModule = new URL("./table.tsx", import.meta.url);
const utilsModule = new URL("../../lib/utils.ts", import.meta.url);
const tableScrollModule = new URL("../../lib/table-scroll.ts", import.meta.url);

const tableRewrites = {
  ...commonRewrites(utilsModule),
  "@/lib/table-scroll": tableScrollModule.href,
};

type TableComponent = ComponentType<Record<string, unknown>>;
type TableExports = {
  Table: TableComponent;
  TableHeader: TableComponent;
  TableBody: TableComponent;
  TableRow: TableComponent;
  TableHead: TableComponent;
  TableCell: TableComponent;
};

function classOf(html: string, tag: string): string {
  const match = html.match(new RegExp(`<${tag}\\s[^>]*class="([^"]*)"`));
  assert.ok(match, `missing <${tag}> in ${html}`);
  return match[1];
}

test("TableHead 默认左对齐，数值列表头保留显式右对齐（I06）", async () => {
  const { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } =
    await importTsx<TableExports>(tableModule, tableRewrites);

  const html = renderToStaticMarkup(
    createElement(
      Table,
      { mobileLayout: "cards" },
      createElement(
        TableHeader,
        null,
        createElement(
          TableRow,
          null,
          createElement(TableHead, null, "名称"),
          createElement(TableHead, { className: "text-right" }, "市值"),
        ),
      ),
      createElement(
        TableBody,
        null,
        createElement(
          TableRow,
          null,
          createElement(TableCell, null, "贵州茅台"),
          createElement(TableCell, { className: "text-right tabular-nums" }, "1,234"),
        ),
      ),
    ),
  );

  const heads = [...html.matchAll(/<th\s[^>]*class="([^"]*)"/g)].map((m) => m[1]);
  assert.equal(heads.length, 2);
  assert.match(heads[0], /\btext-left\b/);
  assert.doesNotMatch(heads[0], /\btext-center\b/);
  assert.match(heads[1], /\btext-right\b/);
  assert.doesNotMatch(heads[1], /\btext-center\b/);

  const cells = [...html.matchAll(/<td[^>]*class="([^"]*)"/g)].map((m) => m[1]);
  assert.match(cells[0], /\btext-left\b/);
  assert.match(cells[1], /\btext-right\b/);
  assert.match(html, /data-mobile-layout="cards"/);
});

test("居中列仍然显式居中，不被默认对齐覆盖", async () => {
  const { Table, TableHeader, TableRow, TableHead } = await importTsx<TableExports>(
    tableModule,
    tableRewrites,
  );
  const html = renderToStaticMarkup(
    createElement(
      Table,
      null,
      createElement(
        TableHeader,
        null,
        createElement(TableRow, null, createElement(TableHead, { className: "w-16 text-center" }, "名次")),
      ),
    ),
  );
  const head = classOf(html, "th");
  assert.match(head, /\btext-center\b/);
  assert.doesNotMatch(head, /\btext-left\b/);
});
