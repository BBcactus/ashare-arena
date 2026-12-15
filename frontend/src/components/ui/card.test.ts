import assert from "node:assert/strict";
import test from "node:test";
import { createElement, type ComponentType } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { commonRewrites, importTsx } from "../../lib/load-tsx.ts";

const cardModule = new URL("./card.tsx", import.meta.url);
const utilsModule = new URL("../../lib/utils.ts", import.meta.url);

type CardComponent = ComponentType<Record<string, unknown>>;
type CardExports = {
  Card: CardComponent;
  CardHeader: CardComponent;
  CardTitle: CardComponent;
  CardDescription: CardComponent;
};

test("CardTitle 默认渲染 h2 且与页头 h1 有字号层级差（I16）", async () => {
  const { Card, CardHeader, CardTitle, CardDescription } = await importTsx<CardExports>(
    cardModule,
    commonRewrites(utilsModule),
  );

  const html = renderToStaticMarkup(
    createElement(
      Card,
      null,
      createElement(
        CardHeader,
        null,
        createElement(CardTitle, null, "候选池"),
        createElement(CardDescription, null, "按换手率排序"),
      ),
    ),
  );

  assert.match(html, /<h2[^>]*data-slot="card-title"[^>]*>候选池<\/h2>/);
  assert.match(html, /<h2[^>]*class="[^"]*\btext-sm\b[^"]*"/);
  // 卡片标题不再照搬页头字号，避免「页头 + 卡标题」两个同级标题
  assert.doesNotMatch(html, /<h2[^>]*class="[^"]*\btext-lg\b[^"]*"/);
  assert.match(html, /<div[^>]*text-muted-foreground[^>]*>按换手率排序<\/div>/);
});

test("CardTitle 支持 as 覆盖层级且保留自定义 className", async () => {
  const { CardTitle } = await importTsx<CardExports>(cardModule, commonRewrites(utilsModule));

  const html = renderToStaticMarkup(
    createElement(CardTitle, { as: "h3", className: "text-base" }, "资产总览"),
  );

  assert.match(html, /<h3[^>]*>资产总览<\/h3>/);
  assert.match(html, /<h3[^>]*class="[^"]*\btext-base\b[^"]*"/);
  assert.doesNotMatch(html, /<h2/);
});
