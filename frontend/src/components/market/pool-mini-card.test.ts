import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = await readFile(
  new URL("./pool-mini-card.tsx", import.meta.url),
  "utf8",
);

test("短线池卡片右簇可收缩：长提示文字截断，涨跌幅不换行", () => {
  assert.match(source, /className="flex min-w-0 shrink items-center gap-2"/);
  assert.match(source, /className="min-w-0 truncate text-\[11px\] text-muted-foreground"/);
  assert.match(source, /className=\{`shrink-0 tabular-nums/);
  assert.match(source, /className="min-w-0 truncate"/);
});
