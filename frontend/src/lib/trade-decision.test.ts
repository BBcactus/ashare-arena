import assert from "node:assert/strict";
import test from "node:test";
import { parseTradeDecision } from "./trade-decision.ts";

const decision = { 方向: "不参与（继续空仓）", 仓位: "0", 理由: "需要继续观察。", 止损: "无持仓", 证据: { 行情: "封板", 标的: ["002815", "002579"] }, 额外说明: false };

test("交易决策支持纯 JSON 与代码围栏，完整保留证据和扩展字段", () => {
  for (const content of [JSON.stringify(decision), `\`\`\`json\n${JSON.stringify(decision)}\n\`\`\``, `~~~json\n${JSON.stringify(decision)}\n~~~`]) {
    const parsed = parseTradeDecision(content);
    assert.equal(parsed?.direction, decision.方向);
    assert.equal(parsed?.position, "0");
    assert.deepEqual(parsed?.fields, Object.entries(decision).filter(([key]) => !["方向", "仓位"].includes(key)));
  }
});
test("数值仓位保持原值，不擅自换算百分比", () => {
  assert.equal(parseTradeDecision(JSON.stringify({ ...decision, 仓位: 0.2 }))?.position, 0.2);
});
test("理由支持分条输出，保留全部条目", () => {
  const parsed = parseTradeDecision(JSON.stringify({ ...decision, 理由: ["条件一未满足", "条件二待确认"] }));
  assert.deepEqual(parsed?.fields[0], ["理由", ["条件一未满足", "条件二待确认"]]);
});
test("普通 JSON、散文、截断流和错误类型不误转成卡片", () => {
  for (const content of [
    "普通文本", '{"方向":"买入"}', '{"type":"result","subtype":"success"}',
    JSON.stringify([decision]), JSON.stringify({ ...decision, 理由: {} }),
    JSON.stringify({ ...decision, 方向: "" }), JSON.stringify({ ...decision, 仓位: null }),
    `说明：${JSON.stringify(decision)}`, JSON.stringify(decision).slice(0, -1),
    `\`\`\`json\n${JSON.stringify(decision)}\n\`\`\`\n后续文字`,
  ]) assert.equal(parseTradeDecision(content), null, content);
});
