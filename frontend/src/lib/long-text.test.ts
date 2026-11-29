import assert from "node:assert/strict";
import test from "node:test";
import { summarizeLongToken } from "./long-text.ts";

test("超长无空白正文折叠成一行，普通长句不折叠", () => {
  const longToken = `{"type":"system","subtype":"hook_started","mcp_${"x".repeat(300)}`;
  const summary = summarizeLongToken(longToken);
  assert.ok(summary);
  assert.match(summary.label, /超长文本/);

  assert.equal(summarizeLongToken("正常的一句话，带空格，也有标点。"), null);
  assert.equal(summarizeLongToken("x".repeat(199)), null);
});

test("用户发来的 JSON 保留为聊天正文", () => {
  assert.equal(summarizeLongToken('{"type":"system","subtype":"init"}'), null);
});
