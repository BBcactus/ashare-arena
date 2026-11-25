/**
 * CLI 原始事件 JSON 识别测试（item 223，`node --test`，纯函数）。
 *
 * 正例来自真实脏数据：老 listener 把 `claude -p --output-format stream-json` 的
 * `hook_started` 事件当成回复正文，按 4000 字截断后落库（chat_message id=455）。
 * 反例锁「别误伤正常回复」——正文里贴 JSON 代码块、业务 JSON、半截手打 JSON 都不折叠。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { parseCliEventJson, summarizeLongToken } from "./event-json.ts";

const HOOK_EVENT =
  '{"type":"system","subtype":"hook_started","hook_id":"df8a58c1-0e0e-4d1e-9a54-2bd4a1d0a1f7",' +
  '"hook_name":"SessionStart:resume","hook_event":"SessionStart",' +
  '"uuid":"13918fec-4bb6-4c01-b5d3-4a2d0a5f2a11"}';

/** 老 listener 按 4000 字截断后的真实形状：JSON 不完整，末尾停在 MCP 工具名中间。 */
const TRUNCATED_HOOK_EVENT =
  '{"type":"system","subtype":"hook_started","hook_id":"df8a58c1-0e0e-4d1e-9a54-2bd4a1d0a1f7",' +
  '"hook_name":"SessionStart:resume","hook_event":"SessionStart",' +
  '"uuid":"13918fec-4bb6-4c01-b5d3-4a2d0a5f2a11","session_id":"9e0d1c58-2d3b-4a1c-8e3f-5c7a1b2d3e4f",' +
  '"cwd":"D:/projects/ashare-arena","tool_name":"mcp__ashare-arena__playbook_update","mcp_';

test("完整 hook 事件折成一行人话", () => {
  const summary = parseCliEventJson(`  ${HOOK_EVENT}\n`);
  assert.ok(summary);
  assert.equal(summary.label, "系统钩子 SessionStart:resume（原始事件已省略）");
  assert.equal(summary.truncated, undefined);
});

test("被 4000 字截断的老数据也认得出（渲染层兜底的关键）", () => {
  assert.ok(TRUNCATED_HOOK_EVENT.length >= 200);
  const summary = parseCliEventJson(TRUNCATED_HOOK_EVENT);
  assert.ok(summary);
  assert.match(summary.label, /系统钩子 SessionStart:resume/);
  assert.match(summary.label, /截断/);
  assert.equal(summary.truncated, true);
  // 原文保留，展开时还能看
  assert.equal(summary.raw, TRUNCATED_HOOK_EVENT);
});

test("多行 JSONL（一拍多条事件）按条数折叠", () => {
  const summary = parseCliEventJson(`${HOOK_EVENT}\n${HOOK_EVENT}`);
  assert.ok(summary);
  assert.equal(summary.label, "CLI 原始事件 2 条（正文已省略）");
  assert.equal(summary.count, 2);
});

/** 库里那条真实脏数据的形状：JSONL 多行事件，末行被 [:4000] 从中间切断。 */
const TRUNCATED_HOOK_JSONL =
  `${HOOK_EVENT}\n${HOOK_EVENT}\n` +
  '{"type":"system","subtype":"init","session_id":"9e0d1c58-2d3b-4a1c-8e3f-5c7a1b2d3e4f",' +
  '"cwd":"D:/projects/ashare-arena","tools":["Read","Write","mcp_';

test("末行被截断的 JSONL 也要折叠（真实老数据就是这种）", () => {
  const summary = parseCliEventJson(TRUNCATED_HOOK_JSONL);
  assert.ok(summary);
  assert.equal(summary.label, "CLI 原始事件 3 条，末条被截断（正文已省略）");
  assert.equal(summary.count, 3);
  assert.equal(summary.truncated, true);
});

test("JSONL 尾巴是散文、或中间行就截断了，都不折叠", () => {
  assert.equal(parseCliEventJson(`${HOOK_EVENT}\n这就是我想说的`), null);
  assert.equal(parseCliEventJson(`${TRUNCATED_HOOK_EVENT}\n${HOOK_EVENT}`), null);
});

test("没有 hook_name 的 system 事件用 type:subtype 做摘要", () => {
  const summary = parseCliEventJson(
    '{"type":"system","subtype":"init","session_id":"s-1"}'
  );
  assert.ok(summary);
  assert.equal(summary.label, "系统事件 system:init（原始事件已省略）");
});

test("正常回复 / 业务 JSON / 太短的半截 JSON 都不折叠", () => {
  const cases = [
    '行情快照：\n```json\n{"type":"system","subtype":"init"}\n```\n如上。',
    '{"type":"order","subtype":"filled","symbol":"600000","qty":100}',
    '{"symbol":"600000","price":10.5}',
    '[{"type":"system","subtype":"init"}]',
    '{"type":"system","subtype":"hook_st',
    '{"type":"system","subtype":"init"}\n这里是我要说的话',
    "普通回复，什么都不含。",
  ];
  for (const content of cases) {
    assert.equal(parseCliEventJson(content), null, content);
  }
});

test("超长无空白正文折叠成一行，普通长句不折叠", () => {
  const longToken = `{"type":"system","subtype":"hook_started","mcp_${"x".repeat(300)}`;
  const summary = summarizeLongToken(longToken);
  assert.ok(summary);
  assert.match(summary.label, /超长文本/);

  assert.equal(summarizeLongToken("正常的一句话，带空格，也有标点。"), null);
  assert.equal(summarizeLongToken("x".repeat(199)), null);
});
